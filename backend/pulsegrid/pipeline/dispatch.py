"""分阶段管道：入箱 → 校验 → 遥测册或隔离廊。链路帧只拨计数。

pulsegrid-04 起，IOA 越界在 ``_shape_objects`` 的同源闸门处硬拦：
裁决为 IOA_OOB 的帧只落隔离廊越界稿并累加拒译计数，绝不产生遥测写入。
"""

from __future__ import annotations

import threading

from pulsegrid.asdu.cot_book import cot_fits
from pulsegrid.asdu.decode import AsduView, build_asdu, decode_asdu
from pulsegrid.asdu.measurand import ENGINEERING_TYPES
from pulsegrid.asdu.type_catalog import TypeCatalog
from pulsegrid.link.apci import parse_apci
from pulsegrid.link.assemble import encode_i
from pulsegrid.link.seq_window import PeerSlot
from pulsegrid.pipeline.hexbody import FrameSlice, HexSyntax, ca_hint, parse_hex, split_apdu
from pulsegrid.pipeline.ioa_guard import (
    CALIBER,
    CALIBER_TITLE,
    DRAFT_PENDING,
    DRAFT_SEALED,
    LANE_IOA_DRAFT,
    MAIN_LINK,
    REJECT_BUDGET_MS,
    DraftConflict,
    IoaGuardError,
)
from pulsegrid.pipeline.reasons import explain
from pulsegrid.pipeline.verdict import FrameVerdict
from pulsegrid.store.sqlite_store import SqliteStore
from pulsegrid.yard.catalog import Point, YardBook, kind_accepts


def _blend_limit(point: Point, type_id: int, numeric: float | None, quality: str) -> str:
    if numeric is None or type_id not in ENGINEERING_TYPES:
        return quality
    extra = ""
    if point.low is not None and numeric < point.low:
        extra = "越下限"
    elif point.high is not None and numeric > point.high:
        extra = "越上限"
    if not extra:
        return quality
    if not quality or quality == "正常":
        return extra
    return f"{quality}、{extra}"


class Dispatcher:
    def __init__(self, store: SqliteStore, yard: YardBook, catalog: TypeCatalog):
        self.store = store
        self.yard = yard
        self.catalog = catalog
        # 进程内入册串行锁：与 store 的 RLock 构成固定加锁顺序
        # （op_lock → store._lock），保证并发越界/改派的 check-then-write 原子。
        self._op_lock = threading.RLock()

    def preview(self, hex_body: str, note: str, badge: str) -> dict:
        slices = self._slices(hex_body)
        slots = self._load_slots()
        verdicts = self._walk(slices, slots, badge, note)
        return {"frames": [item.to_dict() for item in verdicts]}

    def ingest(
        self,
        *,
        badge: str,
        batch_no: str,
        hex_body: str,
        note: str,
        source_draft_id: int | None = None,
        revision_target_ioa: int | None = None,
    ) -> dict:
        with self._op_lock:
            slices = self._slices(hex_body)
            source_draft = None
            if source_draft_id is not None:
                source_draft = self.store.get_quarantine(int(source_draft_id))
                if source_draft is None or source_draft.get("lane_kind") != LANE_IOA_DRAFT:
                    raise IoaGuardError("关联的 IOA 越界稿不存在或不是越界稿")
                if source_draft.get("draft_status") == DRAFT_SEALED:
                    raise DraftConflict()
            draft_sealed = False
            with self.store.transaction():
                slots = self._load_slots()
                verdicts = self._walk(slices, slots, badge, note)
                inbox_id = self.store.insert_inbox(batch_no, hex_body.strip(), note, len(verdicts), badge)
                ledger_rows = 0
                quarantine_rows = 0
                quarantine_ids: list[int] = []
                written_ioas: set[int] = set()
                for item in verdicts:
                    if item.disposition == "ledger":
                        for obj in item.objects:
                            version_no = self.store.next_version_for_point(item.common_addr or 0, obj["ioa"])
                            self.store.insert_telemetry(
                                {
                                    "inbox_id": inbox_id,
                                    "batch_no": batch_no,
                                    "frame_index": item.index,
                                    "type_id": item.type_id,
                                    "type_name": item.type_name,
                                    "cot": item.cot,
                                    "cot_name": item.cot_name,
                                    "common_addr": item.common_addr,
                                    "ioa": obj["ioa"],
                                    "value_text": obj["value_text"],
                                    "quality": obj["quality"],
                                    "time_tag": obj["time_tag"],
                                    "ns": item.ns if item.ns is not None else 0,
                                    "nr": item.nr if item.nr is not None else 0,
                                    "bay_code": obj.get("bay_code") or item.bay_code,
                                    "version_no": version_no,
                                    "source_draft_id": source_draft_id,
                                    "revision_target_ioa": revision_target_ioa,
                                }
                            )
                            ledger_rows += 1
                            written_ioas.add(int(obj["ioa"]))
                    elif item.disposition == "quarantine":
                        qid = self.store.insert_quarantine(
                            {
                                "inbox_id": inbox_id,
                                "batch_no": batch_no,
                                "frame_index": item.index,
                                "reason_code": item.reason_code,
                                "reason_text": item.reason_text,
                                "hex_slice": item.hex_slice,
                                "type_id": item.type_id,
                                "common_addr": item.common_addr,
                                "ioa": item.ioa,
                                "lane_kind": item.lane_kind,
                                "draft_status": item.draft_status,
                                "operator_badge": badge if item.lane_kind == LANE_IOA_DRAFT else "",
                            }
                        )
                        quarantine_ids.append(qid)
                        quarantine_rows += 1
                        if item.reason_code == "IOA_OOB" and item.common_addr is not None:
                            station = self.yard.by_ca.get(int(item.common_addr))
                            item.guard_count = self.store.record_ioa_rejection(
                                common_addr=int(item.common_addr),
                                station_name=station.name if station else f"公共地址{item.common_addr}",
                                ioa=item.ioa,
                                batch_no=batch_no,
                                detail=item.reason_text,
                            )
                for slot in slots.values():
                    if slot.dirty:
                        self.store.save_link(slot.to_row())
                if source_draft_id is not None and source_draft is not None:
                    target_ok = revision_target_ioa is None or int(revision_target_ioa) in written_ioas
                    if ledger_rows > 0 and target_ok:
                        draft_sealed = self.store.seal_ioa_draft(
                            int(source_draft_id),
                            batch_no=batch_no,
                            revised_hex=hex_body.strip(),
                            badge=badge,
                        )
                        if not draft_sealed:
                            # 并发下另一路已封存：回滚本次修订写入，拒绝重复改写。
                            raise DraftConflict()
            return {
                "inbox_id": inbox_id,
                "batch_no": batch_no,
                "frame_count": len(verdicts),
                "ledger_rows": ledger_rows,
                "quarantine_rows": quarantine_rows,
                "quarantine_ids": quarantine_ids,
                "source_draft_id": source_draft_id,
                "draft_sealed": draft_sealed,
                "frames": [item.to_dict() for item in verdicts],
            }

    def _slices(self, hex_body: str) -> list[FrameSlice]:
        buf = parse_hex(hex_body)
        slices = split_apdu(buf)
        if not slices:
            raise HexSyntax("没有可切的字节")
        if len(slices) > 64:
            raise HexSyntax("单批帧数超过64")
        return slices

    def _load_slots(self) -> dict[int, PeerSlot]:
        return {int(row["common_addr"]): PeerSlot.from_row(row) for row in self.store.list_link_board()}

    def _slot_for(self, slots: dict[int, PeerSlot], common_addr: int) -> PeerSlot | None:
        if common_addr != 0 and not self.yard.has_ca(common_addr):
            return None
        if common_addr not in slots:
            if common_addr == 0:
                slots[0] = PeerSlot.fresh(0, "链路广播")
            else:
                k_max, w_max = self.yard.window_of(common_addr)
                slots[common_addr] = PeerSlot.fresh(
                    common_addr,
                    self.yard.peer_name(common_addr),
                    self.yard.phase_of(common_addr),
                    k_max,
                    w_max,
                )
        return slots[common_addr]

    def _walk(self, slices, slots, badge: str, note: str) -> list[FrameVerdict]:
        hinted = ca_hint(note)
        focus: int | None = None
        verdicts: list[FrameVerdict] = []
        for index, piece in enumerate(slices):
            hx = piece.raw.hex()
            if piece.garbage:
                verdicts.append(self._bad(index, hx, "BAD", "APCI_START", "出现无法对齐的字节"))
                continue
            if piece.broken:
                detail = "声明长度超出剩余缓冲" if piece.declared is not None else "长度字节缺失"
                verdicts.append(self._bad(index, hx, "BAD", "APCI_LEN", detail))
                continue
            apci = parse_apci(piece.raw)
            if apci.error:
                verdicts.append(self._bad(index, hx, "BAD", apci.error, ""))
                continue
            if apci.kind == "U":
                verdicts.append(self._on_u(index, hx, apci, slots, hinted, focus))
                continue
            if apci.kind == "S":
                verdicts.append(self._on_s(index, hx, apci, slots, hinted, focus))
                continue
            verdict, focus_ca = self._on_i(index, hx, apci, slots, badge)
            if focus_ca is not None:
                focus = focus_ca
            verdicts.append(verdict)
        return verdicts

    def _pick_ca(self, hinted: int | None, focus: int | None) -> int:
        if hinted is not None:
            return hinted
        if focus is not None:
            return focus
        return 0

    def _on_u(self, index, hx, apci, slots, hinted, focus) -> FrameVerdict:
        common = self._pick_ca(hinted, focus)
        slot = self._slot_for(slots, common)
        if slot is None:
            return self._bad(index, hx, "U", "CA_UNKNOWN", f"公共地址{common}", common_addr=common)
        slot.note_u(apci.u_name)
        return FrameVerdict(index, "U", "link", f"{apci.u_label} · {slot.peer_name}", common_addr=common, hex_slice=hx)

    def _on_s(self, index, hx, apci, slots, hinted, focus) -> FrameVerdict:
        common = self._pick_ca(hinted, focus)
        slot = self._slot_for(slots, common)
        if slot is None:
            return self._bad(index, hx, "S", "CA_UNKNOWN", f"公共地址{common}", common_addr=common, nr=apci.nr)
        slot.note_s(apci.nr or 0)
        return FrameVerdict(
            index, "S", "link", f"监视确认 N(R)={apci.nr} · {slot.peer_name}", common_addr=common, nr=apci.nr, hex_slice=hx
        )

    def _on_i(self, index, hx, apci, slots, badge) -> tuple[FrameVerdict, int | None]:
        if not apci.asdu:
            return self._bad(index, hx, "I", "ASDU_SHORT", "", ns=apci.ns, nr=apci.nr), None
        view = decode_asdu(apci.asdu, self.catalog)
        if view.error_code:
            return self._from_view(index, hx, view, "quarantine", view.error_code, view.error_text, apci.ns, apci.nr), view.common_addr or None
        if not cot_fits(view.direction, view.cot):
            return self._from_view(index, hx, view, "quarantine", "COT_MISMATCH", "", apci.ns, apci.nr), view.common_addr
        shaped, clash = self._shape_objects(view)
        if clash is not None:
            code, detail, ioa, bay = clash
            verdict = self._from_view(index, hx, view, "quarantine", code, detail, apci.ns, apci.nr)
            verdict.ioa = ioa
            verdict.bay_code = bay
            verdict.objects = []
            if code == "IOA_OOB":
                # 乙口径：越界帧作为「待核越界稿」进隔离廊，绝不进遥测册。
                verdict.lane_kind = LANE_IOA_DRAFT
                verdict.draft_status = DRAFT_PENDING
            return verdict, view.common_addr
        slot = self._slot_for(slots, view.common_addr)
        if slot is None:
            return self._from_view(index, hx, view, "quarantine", "CA_UNKNOWN", "", apci.ns, apci.nr), None
        decision = slot.accept_i(apci.ns or 0, apci.nr or 0, badge)
        if not decision.ok:
            verdict = self._from_view(index, hx, view, "quarantine", decision.reason, decision.detail, apci.ns, apci.nr)
            verdict.objects = []
            return verdict, view.common_addr
        if view.formal == 0:
            slot.u_testfr += 1
            summary = "、".join(obj["value_text"] for obj in shaped) or view.type_name
            verdict = self._from_view(index, hx, view, "link", "", "", apci.ns, apci.nr)
            verdict.summary = f"测试不入册 · {summary}"
            verdict.objects = shaped
            return verdict, view.common_addr
        verdict = self._from_view(index, hx, view, "ledger", "", "", apci.ns, apci.nr)
        verdict.objects = shaped
        verdict.summary = "、".join(obj["value_text"] for obj in shaped) or view.type_name
        if shaped:
            verdict.ioa = shaped[0]["ioa"]
            verdict.bay_code = shaped[0]["bay_code"]
        return verdict, view.common_addr

    def _shape_objects(self, view: AsduView):
        shaped: list[dict] = []
        for obj in view.objects:
            check = self.yard.classify_ioa(view.common_addr, obj.ioa)
            if not check.ok:
                # clash = (reason_code, 面向值班员的明细, 越界IOA, 厂站码)
                return [], (check.code, check.detail, obj.ioa, check.bay_code)
            point = check.point
            if point is not None and not kind_accepts(point.kind, view.type_id):
                return [], ("KIND_CLASH", f"{point.name}是{point.kind}，类型{view.type_id}不匹配", obj.ioa, check.bay_code)
            text = obj.value_text
            quality = obj.quality
            if point is not None:
                text = f"{point.name} {obj.value_text}"
                if obj.numeric is not None and point.unit and view.type_id in ENGINEERING_TYPES:
                    text = f"{text} {point.unit}"
                quality = _blend_limit(point, view.type_id, obj.numeric, quality)
            shaped.append(
                {
                    "ioa": obj.ioa,
                    "value_text": text,
                    "quality": quality,
                    "time_tag": obj.time_tag,
                    "bay_code": check.bay_code,
                    "raw_hex": obj.raw_hex,
                }
            )
        return shaped, None

    # ------------------------------------------------------------------ #
    # pulsegrid-04：IOA 越界守卫的三个同源观测面与乙口径改派闭环
    # ------------------------------------------------------------------ #

    def guard_summary(self) -> dict:
        """地址量程面 + 拒译计数 + 隔离稿状态，全部来自库内同源记录。"""
        counters = {int(row["common_addr"]): row for row in self.store.get_ioa_guard_rows()}
        status_counts = self.store.draft_status_counts()
        stations: list[dict] = []
        reject_total = 0
        for station in self.yard.stations:
            row = counters.get(station.common_addr)
            reject_count = int(row["reject_count"]) if row else 0
            reject_total += reject_count
            stations.append(
                {
                    "code": station.code,
                    "name": station.name,
                    "common_addr": station.common_addr,
                    "link_phase": station.link_phase,
                    "ioa_ranges": [item.public() for item in station.ioa_ranges],
                    "reject_count": reject_count,
                    "last_ioa": row["last_ioa"] if row else None,
                    "last_batch_no": row["last_batch_no"] if row else "",
                    "last_detail": row["last_detail"] if row else "",
                    "last_at": row["last_at"] if row else "",
                }
            )
        return {
            "caliber": CALIBER,
            "caliber_title": CALIBER_TITLE,
            "main_link": MAIN_LINK,
            "budget_ms": REJECT_BUDGET_MS,
            "reject_total": reject_total,
            "draft_pending": int(status_counts.get(DRAFT_PENDING, 0)),
            "draft_sealed": int(status_counts.get(DRAFT_SEALED, 0)),
            "stations": stations,
        }

    def tree_status(self) -> dict:
        """间隔树状态面：测点清单来自厂站点表，灯态只投影遥测册最新正式版。

        越界地址不在点表里，因此永远不会出现在树中、更不可能点亮在线灯。
        """
        latest = {
            (int(row["common_addr"]), int(row["ioa"])): row
            for row in self.store.latest_telemetry_by_point()
        }
        stations: list[dict] = []
        for station in self.yard.stations:
            bays: list[dict] = []
            for bay in station.bays:
                points: list[dict] = []
                for point in sorted(bay.points.values(), key=lambda item: item.ioa):
                    row = latest.get((station.common_addr, point.ioa))
                    item = point.public()
                    if row is None:
                        item.update({"state": "unseen", "online": False, "latest": None})
                    else:
                        item.update(
                            {
                                "state": "online",
                                "online": True,
                                "latest": {
                                    "id": row["id"],
                                    "batch_no": row["batch_no"],
                                    "value_text": row["value_text"],
                                    "quality": row["quality"],
                                    "recorded_at": row["recorded_at"],
                                    "version_no": int(row.get("version_no") or 1),
                                    "cot_name": row["cot_name"],
                                    "source_draft_id": row.get("source_draft_id"),
                                },
                            }
                        )
                    points.append(item)
                bays.append(
                    {
                        "code": bay.code,
                        "name": bay.name,
                        "voltage_kv": bay.voltage_kv,
                        "points": points,
                    }
                )
            stations.append(
                {
                    "code": station.code,
                    "name": station.name,
                    "region": station.region,
                    "common_addr": station.common_addr,
                    "link_phase": station.link_phase,
                    "ioa_ranges": [item.public() for item in station.ioa_ranges],
                    "bays": bays,
                }
            )
        return {"caliber": CALIBER, "stations": stations}

    def _require_ioa_draft(self, draft_id: int) -> dict:
        draft = self.store.get_quarantine(int(draft_id))
        if draft is None:
            raise IoaGuardError(f"隔离廊中没有 #{draft_id} 号记录")
        if draft.get("lane_kind") != LANE_IOA_DRAFT:
            raise IoaGuardError("该隔离记录不是 IOA 越界稿，不能走改派修订")
        return draft

    def _derive_revision_locked(self, draft_id: int, target_ioa: int) -> dict:
        """从待核越界稿的原始载荷派生改派修订帧（不写库）。

        替换越界 IOA 为值班指定的合法登记地址，保留原类型/原因/值元素，
        并用接收窗口的下一个期望序列号组 I 帧，使其能重过完整译码校验。
        """
        draft = self._require_ioa_draft(draft_id)
        if draft.get("draft_status") == DRAFT_SEALED:
            raise DraftConflict()
        try:
            target = int(target_ioa)
        except (TypeError, ValueError) as exc:
            raise IoaGuardError("改派目标地址必须是整数 IOA") from exc
        ca = int(draft.get("common_addr") or 0)
        check = self.yard.classify_ioa(ca, target)
        if not check.ok or check.point is None:
            raise IoaGuardError(f"改派目标地址非法，拒绝派生：{check.detail}")
        try:
            raw = bytes.fromhex(str(draft["hex_slice"]))
        except ValueError as exc:
            raise IoaGuardError("越界稿原始载荷不是合法十六进制，无法派生") from exc
        apci = parse_apci(raw)
        if apci.error or apci.kind != "I" or not apci.asdu:
            raise IoaGuardError(f"越界稿载荷不是可重派的 I 帧：{apci.error or '缺少ASDU'}")
        view = decode_asdu(apci.asdu, self.catalog)
        if view.error_code:
            raise IoaGuardError(f"原越界稿 ASDU 译码失败：{view.error_text}")
        bad_ioa = draft.get("ioa")
        rebuilt: list[tuple[int, bytes]] = []
        for obj in view.objects:
            if bad_ioa is not None and int(obj.ioa) == int(bad_ioa):
                new_ioa = target
            else:
                new_ioa = int(obj.ioa)
            try:
                element = bytes.fromhex(obj.raw_hex)
            except ValueError as exc:
                raise IoaGuardError("原信息体元素字节缺失，无法派生") from exc
            rebuilt.append((new_ioa, element))
        try:
            revised_asdu = build_asdu(view.type_id, view.cot, view.common_addr, rebuilt)
        except ValueError as exc:
            raise IoaGuardError(f"派生修订 ASDU 失败：{exc}") from exc
        slots = self._load_slots()
        slot = self._slot_for(slots, ca)
        if slot is None:
            raise IoaGuardError(f"公共地址 {ca} 不在厂站间隔树，无法改派")
        next_ns = int(slot.window.expected_ns)
        revised = encode_i(next_ns, int(slot.window.last_nr), revised_asdu)
        point = check.point
        base_batch = str(draft["batch_no"])
        batch_no = f"{base_batch}-R1"[:40]
        note = f"值班改派IOA{target}→{point.name}，修订自{base_batch}"[:200]
        return {
            "draft_id": draft_id,
            "batch_no": batch_no,
            "note": note,
            "common_addr": ca,
            "original_ioa": int(bad_ioa) if bad_ioa is not None else None,
            "target_ioa": target,
            "target_name": point.name,
            "target_kind": point.kind,
            "next_ns": next_ns,
            "hex_body": revised.hex(),
            "original_hex": str(draft["hex_slice"]),
        }

    def derive_revision(self, draft_id: int, target_ioa: int) -> dict:
        """供「派生修订帧」按钮/外部验收使用：只派生，不入册。"""
        with self._op_lock:
            return self._derive_revision_locked(draft_id, target_ioa)

    def revise_draft(
        self,
        draft_id: int,
        target_ioa: int,
        badge: str,
        batch_no: str = "",
        note: str = "",
    ) -> dict:
        """乙口径闭环：派生修订帧 → 重过完整入册校验 → 写新版本 → 封存原稿。

        派生与入册在同一把进程锁内完成，杜绝两路改派并发双写。
        """
        with self._op_lock:
            derived = self._derive_revision_locked(draft_id, target_ioa)
            result = self.ingest(
                badge=badge,
                batch_no=(batch_no.strip() if batch_no else derived["batch_no"]),
                hex_body=derived["hex_body"],
                note=(note.strip() if note else derived["note"]),
                source_draft_id=draft_id,
                revision_target_ioa=target_ioa,
            )
            result["revision"] = {
                "draft_id": draft_id,
                "original_ioa": derived["original_ioa"],
                "target_ioa": target_ioa,
                "target_name": derived["target_name"],
                "derived_hex": derived["hex_body"],
            }
            return result

    def _bad(self, index, hx, kind, code, detail, common_addr=None, ns=None, nr=None) -> FrameVerdict:
        return FrameVerdict(
            index=index,
            kind=kind,
            disposition="quarantine",
            summary=explain(code, detail),
            reason_code=code,
            reason_text=explain(code, detail),
            common_addr=common_addr,
            ns=ns,
            nr=nr,
            hex_slice=hx,
        )

    def _from_view(self, index, hx, view: AsduView, disposition, code, detail, ns, nr) -> FrameVerdict:
        reason = explain(code, detail) if code else ""
        ioa = view.objects[0].ioa if view.objects else None
        return FrameVerdict(
            index=index,
            kind="I",
            disposition=disposition,
            summary=reason or view.type_name,
            reason_code=code,
            reason_text=reason,
            type_id=view.type_id,
            type_name=view.type_name,
            cot=view.cot,
            cot_name=view.cot_name,
            common_addr=view.common_addr,
            ioa=ioa,
            ns=ns,
            nr=nr,
            hex_slice=hx,
        )
