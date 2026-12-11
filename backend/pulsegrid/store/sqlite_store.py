"""本地文件库。表：duty_ops、apdu_inbox、telemetry_ledger、quarantine_lane、link_counters、type_catalog、ioa_guard_counters。"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from pulsegrid.security.pin_seal import seal_pin

SCHEMA = """
CREATE TABLE IF NOT EXISTS duty_ops (
    badge TEXT PRIMARY KEY,
    display TEXT NOT NULL,
    pin_hash TEXT NOT NULL,
    shift_name TEXT NOT NULL,
    bay_scope TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS apdu_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no TEXT NOT NULL,
    hex_body TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL,
    frame_count INTEGER NOT NULL,
    operator_badge TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telemetry_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inbox_id INTEGER NOT NULL,
    batch_no TEXT NOT NULL,
    frame_index INTEGER NOT NULL,
    type_id INTEGER NOT NULL,
    type_name TEXT NOT NULL,
    cot INTEGER NOT NULL,
    cot_name TEXT NOT NULL,
    common_addr INTEGER NOT NULL,
    ioa INTEGER NOT NULL,
    value_text TEXT NOT NULL,
    quality TEXT NOT NULL,
    time_tag TEXT NOT NULL,
    ns INTEGER NOT NULL,
    nr INTEGER NOT NULL,
    bay_code TEXT NOT NULL,
    version_no INTEGER NOT NULL DEFAULT 1,
    source_draft_id INTEGER,
    revision_target_ioa INTEGER,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (inbox_id) REFERENCES apdu_inbox(id)
);
CREATE TABLE IF NOT EXISTS quarantine_lane (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inbox_id INTEGER NOT NULL,
    batch_no TEXT NOT NULL,
    frame_index INTEGER NOT NULL,
    reason_code TEXT NOT NULL,
    reason_text TEXT NOT NULL,
    hex_slice TEXT NOT NULL,
    type_id INTEGER,
    common_addr INTEGER,
    ioa INTEGER,
    lane_kind TEXT NOT NULL DEFAULT 'reject',
    draft_status TEXT NOT NULL DEFAULT '',
    operator_badge TEXT NOT NULL DEFAULT '',
    revised_batch_no TEXT NOT NULL DEFAULT '',
    revised_hex TEXT NOT NULL DEFAULT '',
    sealed_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (inbox_id) REFERENCES apdu_inbox(id)
);
CREATE TABLE IF NOT EXISTS ioa_guard_counters (
    common_addr INTEGER PRIMARY KEY,
    station_name TEXT NOT NULL DEFAULT '',
    reject_count INTEGER NOT NULL DEFAULT 0,
    last_ioa INTEGER,
    last_batch_no TEXT NOT NULL DEFAULT '',
    last_detail TEXT NOT NULL DEFAULT '',
    last_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS link_counters (
    common_addr INTEGER PRIMARY KEY,
    peer_name TEXT NOT NULL,
    expected_ns INTEGER NOT NULL,
    unacked INTEGER NOT NULL,
    last_nr INTEGER NOT NULL,
    phase TEXT NOT NULL,
    k_max INTEGER NOT NULL,
    w_max INTEGER NOT NULL,
    u_startdt INTEGER NOT NULL,
    u_stopdt INTEGER NOT NULL,
    u_testfr INTEGER NOT NULL,
    s_frames INTEGER NOT NULL,
    i_frames INTEGER NOT NULL,
    holder_badge TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    window_state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS type_catalog (
    type_id INTEGER PRIMARY KEY,
    mnemonic TEXT NOT NULL,
    title_zh TEXT NOT NULL,
    group_name TEXT NOT NULL,
    info_width INTEGER NOT NULL,
    has_time INTEGER NOT NULL,
    direction TEXT NOT NULL,
    formal INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inbox_batch ON apdu_inbox(batch_no);
CREATE INDEX IF NOT EXISTS idx_tel_bay ON telemetry_ledger(bay_code, common_addr);
CREATE INDEX IF NOT EXISTS idx_tel_point ON telemetry_ledger(common_addr, ioa, id);
CREATE INDEX IF NOT EXISTS idx_quar_reason ON quarantine_lane(reason_code);
CREATE INDEX IF NOT EXISTS idx_quar_draft ON quarantine_lane(lane_kind, draft_status);
"""

# 旧库增量列：CREATE TABLE IF NOT EXISTS 不会改已存在的表，启动时幂等补齐。
_MIGRATIONS = {
    "telemetry_ledger": [
        ("version_no", "INTEGER NOT NULL DEFAULT 1"),
        ("source_draft_id", "INTEGER"),
        ("revision_target_ioa", "INTEGER"),
    ],
    "quarantine_lane": [
        ("lane_kind", "TEXT NOT NULL DEFAULT 'reject'"),
        ("draft_status", "TEXT NOT NULL DEFAULT ''"),
        ("operator_badge", "TEXT NOT NULL DEFAULT ''"),
        ("revised_batch_no", "TEXT NOT NULL DEFAULT ''"),
        ("revised_hex", "TEXT NOT NULL DEFAULT ''"),
        ("sealed_at", "TEXT NOT NULL DEFAULT ''"),
        ("updated_at", "TEXT NOT NULL DEFAULT ''"),
    ],
}


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SqliteStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None
        # 单连接跨线程共享：所有连接使用都经此可重入锁串行化，
        # 保证并发越界报文下计数、草稿状态与正式写入原子一致。
        self._lock = threading.RLock()

    def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        # WAL 下 NORMAL 只在 checkpoint 时 fsync，拒写热路径的提交不再每帧刷盘；
        # 配合 busy_timeout，并发写仍由进程内 RLock 与 SQLite 锁双重保证。
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("文件库尚未连接")
        return self._conn

    def ensure_schema(self) -> None:
        with self._lock:
            self.conn.executescript(SCHEMA)
            self._migrate_locked()
            self.conn.commit()

    def _migrate_locked(self) -> None:
        for table, columns in _MIGRATIONS.items():
            existing = {str(row["name"]) for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, decl in columns:
                if name not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    def _count(self, table: str) -> int:
        allowed = {
            "duty_ops",
            "apdu_inbox",
            "telemetry_ledger",
            "quarantine_lane",
            "link_counters",
            "type_catalog",
            "ioa_guard_counters",
        }
        if table not in allowed:
            raise ValueError("未知表")
        with self._lock:
            row = self.conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
            return int(row["n"])

    def count_inbox(self) -> int:
        return self._count("apdu_inbox")

    def seed_reference(self, duties: list[dict], type_rows: list[dict], peers: list[dict]) -> None:
        with self._lock:
            if self._count("type_catalog") == 0:
                self.conn.executemany(
                    """
                    INSERT INTO type_catalog (
                        type_id, mnemonic, title_zh, group_name, info_width, has_time, direction, formal
                    ) VALUES (
                        :type_id, :mnemonic, :title_zh, :group_name, :info_width, :has_time, :direction, :formal
                    )
                    """,
                    type_rows,
                )
            if self._count("duty_ops") == 0:
                for item in duties:
                    self.conn.execute(
                        """
                        INSERT INTO duty_ops (badge, display, pin_hash, shift_name, bay_scope)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            item["badge"],
                            item["display"],
                            seal_pin(item["badge"], item["pin"]),
                            item["shift_name"],
                            item["bay_scope"],
                        ),
                    )
            if self._count("link_counters") == 0:
                stamp = utc_stamp()
                for peer in peers:
                    self.save_link(
                        {
                            "common_addr": peer["common_addr"],
                            "peer_name": peer["peer_name"],
                            "expected_ns": 0,
                            "unacked": 0,
                            "last_nr": 0,
                            "phase": peer["phase"],
                            "k_max": peer["k_max"],
                            "w_max": peer["w_max"],
                            "u_startdt": 0,
                            "u_stopdt": 0,
                            "u_testfr": 0,
                            "s_frames": 0,
                            "i_frames": 0,
                            "holder_badge": "",
                            "last_seen": stamp,
                            "window_state": peer["phase"],
                        }
                    )
            self.conn.commit()

    def duty_by_badge(self, badge: str) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM duty_ops WHERE badge = ?", (badge,)).fetchone()
            return dict(row) if row else None

    def list_types(self) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self.conn.execute("SELECT * FROM type_catalog ORDER BY type_id")]

    def list_link_board(self) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self.conn.execute("SELECT * FROM link_counters ORDER BY common_addr")]

    def list_inbox(self, limit: int = 40) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT id, batch_no, hex_body, note, received_at, frame_count, operator_badge
                FROM apdu_inbox ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def list_telemetry(self, limit: int = 200, bay: str = "") -> list[dict]:
        with self._lock:
            if bay:
                rows = self.conn.execute(
                    "SELECT * FROM telemetry_ledger WHERE bay_code = ? ORDER BY id DESC LIMIT ?",
                    (bay, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM telemetry_ledger ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(row) for row in rows]

    def list_quarantine(self, limit: int = 200, reason_code: str = "") -> list[dict]:
        with self._lock:
            if reason_code:
                rows = self.conn.execute(
                    "SELECT * FROM quarantine_lane WHERE reason_code = ? ORDER BY id DESC LIMIT ?",
                    (reason_code, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM quarantine_lane ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(row) for row in rows]

    def get_quarantine(self, row_id: int) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM quarantine_lane WHERE id = ?", (row_id,)).fetchone()
            return dict(row) if row else None

    def latest_telemetry_by_point(self) -> list[dict]:
        """每个 (公共地址, IOA) 取最新一版正式值——间隔树状态面的唯一数据源。"""
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT t.* FROM telemetry_ledger t
                JOIN (
                    SELECT common_addr, ioa, MAX(id) AS mid
                    FROM telemetry_ledger GROUP BY common_addr, ioa
                ) m ON t.id = m.mid
                ORDER BY t.common_addr, t.ioa
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def next_version_for_point(self, common_addr: int, ioa: int) -> int:
        """同一测点的正式版本号单调递增（修订写入即新版本）。"""
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(version_no), 0) AS v FROM telemetry_ledger WHERE common_addr = ? AND ioa = ?",
                (common_addr, ioa),
            ).fetchone()
            return int(row["v"]) + 1

    def insert_inbox(self, batch_no: str, hex_body: str, note: str, frame_count: int, badge: str) -> int:
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO apdu_inbox (batch_no, hex_body, note, received_at, frame_count, operator_badge)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (batch_no, hex_body, note, utc_stamp(), frame_count, badge),
            )
            return int(cur.lastrowid)

    def insert_telemetry(self, row: dict) -> int:
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO telemetry_ledger (
                    inbox_id, batch_no, frame_index, type_id, type_name, cot, cot_name,
                    common_addr, ioa, value_text, quality, time_tag, ns, nr, bay_code,
                    version_no, source_draft_id, revision_target_ioa, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["inbox_id"],
                    row["batch_no"],
                    row["frame_index"],
                    row["type_id"],
                    row["type_name"],
                    row["cot"],
                    row["cot_name"],
                    row["common_addr"],
                    row["ioa"],
                    row["value_text"],
                    row["quality"],
                    row["time_tag"],
                    row["ns"],
                    row["nr"],
                    row["bay_code"],
                    int(row.get("version_no") or 1),
                    row.get("source_draft_id"),
                    row.get("revision_target_ioa"),
                    utc_stamp(),
                ),
            )
            return int(cur.lastrowid)

    def insert_quarantine(self, row: dict) -> int:
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO quarantine_lane (
                    inbox_id, batch_no, frame_index, reason_code, reason_text, hex_slice,
                    type_id, common_addr, ioa, lane_kind, draft_status, operator_badge,
                    revised_batch_no, revised_hex, sealed_at, updated_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["inbox_id"],
                    row["batch_no"],
                    row["frame_index"],
                    row["reason_code"],
                    row["reason_text"],
                    row["hex_slice"],
                    row.get("type_id"),
                    row.get("common_addr"),
                    row.get("ioa"),
                    row.get("lane_kind", "reject"),
                    row.get("draft_status", ""),
                    row.get("operator_badge", ""),
                    row.get("revised_batch_no", ""),
                    row.get("revised_hex", ""),
                    row.get("sealed_at", ""),
                    row.get("updated_at", ""),
                    utc_stamp(),
                ),
            )
            return int(cur.lastrowid)

    def record_ioa_rejection(
        self, *, common_addr: int, station_name: str, ioa: int | None, batch_no: str, detail: str
    ) -> int:
        """越界拒译计数：按公共地址原子 +1，返回该站最新计数。"""
        stamp = utc_stamp()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO ioa_guard_counters (
                    common_addr, station_name, reject_count, last_ioa, last_batch_no, last_detail, last_at
                ) VALUES (?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(common_addr) DO UPDATE SET
                    station_name = excluded.station_name,
                    reject_count = ioa_guard_counters.reject_count + 1,
                    last_ioa = excluded.last_ioa,
                    last_batch_no = excluded.last_batch_no,
                    last_detail = excluded.last_detail,
                    last_at = excluded.last_at
                """,
                (common_addr, station_name, ioa, batch_no, detail, stamp),
            )
            row = self.conn.execute(
                "SELECT reject_count FROM ioa_guard_counters WHERE common_addr = ?", (common_addr,)
            ).fetchone()
            return int(row["reject_count"])

    def get_ioa_guard_rows(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM ioa_guard_counters ORDER BY common_addr").fetchall()
            return [dict(row) for row in rows]

    def draft_status_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT draft_status, COUNT(*) AS n FROM quarantine_lane WHERE lane_kind = 'ioa_draft' GROUP BY draft_status"
            ).fetchall()
            return {str(row["draft_status"] or "待核"): int(row["n"]) for row in rows}

    def seal_ioa_draft(
        self, draft_id: int, *, batch_no: str, revised_hex: str, badge: str
    ) -> bool:
        """条件封存：只有仍处于「待核」的越界稿能被封存一次。并发下仅一路成功。"""
        stamp = utc_stamp()
        with self._lock:
            cur = self.conn.execute(
                """
                UPDATE quarantine_lane
                SET draft_status = '已封存',
                    sealed_at = ?,
                    updated_at = ?,
                    revised_batch_no = ?,
                    revised_hex = ?,
                    operator_badge = COALESCE(NULLIF(operator_badge, ''), ?)
                WHERE id = ? AND lane_kind = 'ioa_draft' AND draft_status = '待核'
                """,
                (stamp, stamp, batch_no, revised_hex, badge, draft_id),
            )
            return cur.rowcount == 1

    def save_link(self, row: dict) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO link_counters (
                    common_addr, peer_name, expected_ns, unacked, last_nr, phase,
                    k_max, w_max, u_startdt, u_stopdt, u_testfr, s_frames, i_frames,
                    holder_badge, last_seen, window_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(common_addr) DO UPDATE SET
                    peer_name = excluded.peer_name,
                    expected_ns = excluded.expected_ns,
                    unacked = excluded.unacked,
                    last_nr = excluded.last_nr,
                    phase = excluded.phase,
                    k_max = excluded.k_max,
                    w_max = excluded.w_max,
                    u_startdt = excluded.u_startdt,
                    u_stopdt = excluded.u_stopdt,
                    u_testfr = excluded.u_testfr,
                    s_frames = excluded.s_frames,
                    i_frames = excluded.i_frames,
                    holder_badge = excluded.holder_badge,
                    last_seen = excluded.last_seen,
                    window_state = excluded.window_state
                """,
                (
                    row["common_addr"],
                    row["peer_name"],
                    row["expected_ns"],
                    row["unacked"],
                    row["last_nr"],
                    row["phase"],
                    row["k_max"],
                    row["w_max"],
                    row["u_startdt"],
                    row["u_stopdt"],
                    row["u_testfr"],
                    row["s_frames"],
                    row["i_frames"],
                    row["holder_badge"],
                    row["last_seen"],
                    row["window_state"],
                ),
            )

    @contextmanager
    def transaction(self):
        # 整个入册事务持有同一把锁：并发两路越界报文在库层串行，
        # 计数自增、草稿落库、正式写入与封存不会交错。
        with self._lock:
            try:
                yield
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
