const { createApp, ref, computed, onMounted, onBeforeUnmount } = Vue;

const SAMPLE = "68 0E 00 00 00 00 01 01 03 00 0B 00 F3 03 00 01";
// 现场报文 PG-IOA-04：青浦变 CA=11，IOA=4044 超出本厂站合法量程 [1000,3999]。
const PG_IOA_04_HEX = "680e00000000010103000b00cc0f0001";

const KIND_TYPES = {
  yx: [1, 2, 30],
  yx2: [3, 4, 31],
  yc: [5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 32, 33, 34, 35, 36, 37],
  yk: [45, 46, 47, 48, 49, 50, 51, 58, 59, 60, 61, 62, 63, 64],
};

function kindAccepts(kind, typeId) {
  if (typeId === null || typeId === undefined || typeId === "") return true;
  return (KIND_TYPES[kind] || []).includes(Number(typeId));
}

function readDetail(payload) {
  if (!payload) return "请求失败";
  if (typeof payload.detail === "string") return payload.detail;
  return "请求格式不对";
}

createApp({
  setup() {
    const token = ref(sessionStorage.getItem("pulsegrid.token") || "");
    const badge = ref("grid01");
    const pin = ref("grid01");
    const me = ref(null);
    const stations = ref([]);
    const treeStations = ref([]);
    const inbox = ref([]);
    const telemetry = ref([]);
    const quarantine = ref([]);
    const links = ref([]);
    const guard = ref(null);
    const frames = ref([]);
    const batchNo = ref("");
    const hexBody = ref("");
    const note = ref("");
    const selected = ref("");
    const pointFilter = ref(null);
    const clock = ref("");
    const error = ref("");
    const toast = ref("");
    const toastKind = ref("ok");
    const busy = ref(false);
    const busyDraft = ref(0);
    const reviseTarget = ref({});
    const pendingDraftId = ref(null);
    const pendingTargetIoa = ref(null);
    let toastTimer = 0;
    let timer = 0;

    const signedIn = computed(() => Boolean(token.value && me.value));
    const selectedBay = computed(() => {
      for (const station of stations.value) {
        for (const bay of station.bays) {
          if (bay.code === selected.value) return { station, bay };
        }
      }
      return null;
    });
    const visibleTelemetry = computed(() => {
      if (pointFilter.value !== null && pointFilter.value !== undefined) {
        return telemetry.value.filter((row) => Number(row.ioa) === Number(pointFilter.value));
      }
      const bay = selected.value;
      if (!bay) return telemetry.value;
      return telemetry.value.filter((row) => row.bay_code === bay);
    });
    const linkHint = computed(() => {
      const found = selectedBay.value;
      if (!found) return "未选间隔时，启动帧记到链路广播";
      return `当前公共地址 ${found.station.common_addr} · ${found.station.link_phase}`;
    });
    const guardTotal = computed(() => (guard.value ? guard.value.reject_total : 0));
    const guardPending = computed(() => (guard.value ? guard.value.draft_pending : 0));
    const guardSealed = computed(() => (guard.value ? guard.value.draft_sealed : 0));

    function showToast(message, kind = "ok") {
      toast.value = message;
      toastKind.value = kind;
      window.clearTimeout(toastTimer);
      toastTimer = window.setTimeout(() => { toast.value = ""; }, 4200);
    }

    function tick() {
      const now = new Date();
      const pad = (n) => String(n).padStart(2, "0");
      clock.value = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
    }

    async function api(path, options) {
      const headers = Object.assign({ "Content-Type": "application/json" }, (options && options.headers) || {});
      if (token.value) headers.Authorization = `Bearer ${token.value}`;
      const response = await fetch(path, Object.assign({}, options, { headers }));
      const text = await response.text();
      let payload = {};
      if (text) {
        try { payload = JSON.parse(text); } catch (err) { payload = { detail: text }; }
      }
      if (response.status === 401) {
        logout();
        throw new Error(readDetail(payload));
      }
      if (!response.ok) {
        const err = new Error(readDetail(payload));
        err.status = response.status;
        throw err;
      }
      return payload;
    }

    async function refresh() {
      const [yard, box, tel, quar, board, guardBody, treeBody] = await Promise.all([
        api("/api/stream/yard"),
        api("/api/stream/inbox"),
        api("/api/ledger/telemetry"),
        api("/api/ledger/quarantine"),
        api("/api/ledger/link-board"),
        api("/api/ioa/guard"),
        api("/api/ioa/tree-status"),
      ]);
      stations.value = yard.stations || [];
      treeStations.value = treeBody.stations || [];
      inbox.value = box.rows || [];
      telemetry.value = tel.rows || [];
      quarantine.value = quar.rows || [];
      links.value = board.rows || [];
      guard.value = guardBody;
    }

    async function enter() {
      error.value = "";
      busy.value = true;
      try {
        const session = await api("/api/gate/login", {
          method: "POST",
          body: JSON.stringify({ badge: badge.value.trim(), pin: pin.value }),
        });
        token.value = session.token;
        sessionStorage.setItem("pulsegrid.token", session.token);
        me.value = await api("/api/gate/me");
        await refresh();
        showToast("当班就绪：IOA 越界口径已锁定为乙路径");
      } catch (err) {
        error.value = err.message || "登录失败";
      } finally {
        busy.value = false;
      }
    }

    function logout() {
      token.value = "";
      me.value = null;
      sessionStorage.removeItem("pulsegrid.token");
    }

    function chooseBay(station, bay) {
      selected.value = selected.value === bay.code ? "" : bay.code;
      pointFilter.value = null;
      if (!note.value.includes("公共地址")) {
        note.value = `公共地址${station.common_addr}`;
      }
    }

    function choosePoint(station, bay, point) {
      selected.value = bay.code;
      pointFilter.value = pointFilter.value === point.ioa ? null : point.ioa;
      if (!note.value.includes("公共地址")) {
        note.value = `公共地址${station.common_addr}`;
      }
    }

    function clearPointFilter() {
      pointFilter.value = null;
    }

    function fillSample() {
      hexBody.value = SAMPLE;
      if (!batchNo.value) batchNo.value = "手输-接地刀";
      const found = selectedBay.value;
      note.value = found ? `公共地址${found.station.common_addr}` : "公共地址11";
    }

    function fillOobSample() {
      hexBody.value = PG_IOA_04_HEX;
      batchNo.value = "PG-IOA-04";
      note.value = "公共地址11";
      pendingDraftId.value = null;
      pendingTargetIoa.value = null;
      showToast("已填入现场报文 PG-IOA-04（IOA 4044 越出青浦变量程），点「入册」观察拒译");
    }

    async function preview() {
      error.value = "";
      busy.value = true;
      try {
        const result = await api("/api/stream/preview", {
          method: "POST",
          body: JSON.stringify({ hex_body: hexBody.value, note: note.value }),
        });
        frames.value = result.frames || [];
      } catch (err) {
        error.value = err.message || "预览失败";
      } finally {
        busy.value = false;
      }
    }

    async function ingest() {
      error.value = "";
      busy.value = true;
      try {
        const payload = {
          batch_no: batchNo.value.trim(),
          hex_body: hexBody.value,
          note: note.value,
        };
        if (pendingDraftId.value !== null) {
          payload.source_draft_id = pendingDraftId.value;
          payload.revision_target_ioa = pendingTargetIoa.value;
        }
        const result = await api("/api/stream/ingest", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        frames.value = result.frames || [];
        if (pendingDraftId.value !== null) {
          if (result.draft_sealed) {
            showToast(`修订版本已写入，越界稿 #${pendingDraftId.value} 已永久封存`, "ok");
          } else {
            showToast("修订帧未通过译码校验，原越界稿保持待核", "warn");
          }
          pendingDraftId.value = null;
          pendingTargetIoa.value = null;
        }
        await refresh();
      } catch (err) {
        error.value = err.message || "入册失败";
        if (err.status === 409) {
          pendingDraftId.value = null;
          pendingTargetIoa.value = null;
          await refresh().catch(() => {});
        }
      } finally {
        busy.value = false;
      }
    }

    function showRow(row) {
      frames.value = [{
        index: row.frame_index ?? 0,
        kind: "I",
        disposition: row.reason_code ? "quarantine" : "ledger",
        summary: row.value_text || row.reason_text || "",
        reason_code: row.reason_code || "",
        reason_text: row.reason_text || "",
        type_name: row.type_name || "",
        cot_name: row.cot_name || "",
        ioa: row.ioa,
        hex_slice: row.hex_slice || "",
        lane_kind: row.lane_kind || "",
        draft_status: row.draft_status || "",
        objects: [],
      }];
    }

    function targetOptions(row) {
      const station = treeStations.value.find((st) => Number(st.common_addr) === Number(row.common_addr));
      if (!station) return [];
      return station.bays.flatMap((bay) => bay.points);
    }

    function chosenTarget(row) {
      const picked = reviseTarget.value[row.id];
      if (picked !== undefined && picked !== null && picked !== "") return Number(picked);
      const options = targetOptions(row);
      const compatible = options.filter((p) => kindAccepts(p.kind, row.type_id));
      const fallback = compatible[0] || options[0];
      return fallback ? fallback.ioa : null;
    }

    function draftTagClass(row) {
      if (row.lane_kind !== "ioa_draft") return "tag tag-reject";
      return row.draft_status === "已封存" ? "tag tag-sealed" : "tag tag-pending";
    }

    function pointDotClass(point) {
      if (!point.online) return "dot dot-unseen";
      const quality = (point.latest && point.latest.quality) || "";
      if (quality.includes("无效") || quality.includes("越")) return "dot dot-warn";
      return "dot dot-online";
    }

    async function deriveDraft(row) {
      error.value = "";
      const target = chosenTarget(row);
      if (target === null) {
        error.value = "该厂站没有可改派的合法测点";
        return;
      }
      try {
        const derived = await api("/api/ioa/derive", {
          method: "POST",
          body: JSON.stringify({ draft_id: row.id, target_ioa: target }),
        });
        hexBody.value = derived.hex_body;
        batchNo.value = derived.batch_no;
        note.value = derived.note;
        reviseTarget.value[row.id] = target;
        pendingDraftId.value = row.id;
        pendingTargetIoa.value = target;
        frames.value = [{
          index: 0, kind: "I", disposition: "link",
          summary: `已派生修订帧：IOA ${derived.original_ioa} → ${derived.target_ioa}（${derived.target_name}），序列号 NS=${derived.next_ns}，请核对后点「入册」`,
          reason_code: "", reason_text: "", ioa: target, hex_slice: derived.hex_body, objects: [],
        }];
        showToast("修订帧已派生到帧入册台，入册复审通过后原稿自动封存");
      } catch (err) {
        error.value = err.message || "派生失败";
      }
    }

    async function reviseDraft(row) {
      error.value = "";
      const target = chosenTarget(row);
      if (target === null) {
        error.value = "该厂站没有可改派的合法测点";
        return;
      }
      busyDraft.value = row.id;
      try {
        const result = await api(`/api/ioa/drafts/${row.id}/revise`, {
          method: "POST",
          body: JSON.stringify({ target_ioa: target }),
        });
        frames.value = result.frames || [];
        if (result.draft_sealed) {
          showToast(`改派 ${target}（${(result.revision && result.revision.target_name) || ""}）复审通过，新版本已入册，原稿 #${row.id} 永久封存`);
        } else {
          const bad = (result.frames || []).find((f) => f.reason_code);
          showToast(`修订未过校验：${bad ? bad.reason_text : "未知原因"}；越界稿仍待核`, "warn");
        }
        await refresh();
      } catch (err) {
        error.value = err.message || "改派复审失败";
        await refresh().catch(() => {});
      } finally {
        busyDraft.value = 0;
      }
    }

    onMounted(async () => {
      tick();
      timer = setInterval(tick, 1000);
      if (!token.value) return;
      try {
        me.value = await api("/api/gate/me");
        await refresh();
      } catch (err) {
        error.value = err.message || "";
      }
    });
    onBeforeUnmount(() => {
      clearInterval(timer);
      window.clearTimeout(toastTimer);
    });

    return {
      badge, pin, me, stations, treeStations, inbox, telemetry, quarantine, links, guard,
      frames, batchNo, hexBody, note, selected, pointFilter, clock, error, toast, toastKind,
      busy, busyDraft, reviseTarget, pendingDraftId, pendingTargetIoa, signedIn,
      visibleTelemetry, linkHint, selectedBay, guardTotal, guardPending, guardSealed,
      enter, logout, chooseBay, choosePoint, clearPointFilter, fillSample, fillOobSample,
      preview, ingest, showRow, targetOptions, chosenTarget, draftTagClass, pointDotClass,
      deriveDraft, reviseDraft,
    };
  },
  template: `
    <div v-if="!signedIn" class="login-layer">
      <form class="login-card" @submit.prevent="enter">
        <h1>脉冲网远动调度台</h1>
        <p>IEC 60870-5-104 · 工牌进入当班 · pulsegrid-04</p>
        <div class="caliber-line">主链路：IOA越界禁写入测点 · 口径乙：越界稿隔离待核 → 改派合法地址修订复审</div>
        <label>工牌<input v-model="badge" autocomplete="username"/></label>
        <label>口令<input v-model="pin" type="password" autocomplete="current-password"/></label>
        <button class="primary" :disabled="busy">进入调度台</button>
        <div class="error">{{ error }}</div>
        <div class="muted login-hint">验收工牌 grid01 / 口令 grid01（青浦变夜班）</div>
      </form>
    </div>
    <div v-else class="console">
      <header class="status">
        <div class="brand">
          <strong>脉冲网远动调度台 · 调度登录条</strong>
          <span>{{ me.display }} · {{ me.shift_name }} · 管辖 {{ me.bay_scope }} · {{ clock }}</span>
        </div>
        <div class="pills">
          <span class="pill pill-guard" :title="'IOA越界拒译次数（预算 ' + (guard ? guard.budget_ms : 100) + 'ms）'">IOA拒译 {{ guardTotal }}</span>
          <span class="pill" :class="guardPending ? 'pill-warn' : ''">待核稿 {{ guardPending }}</span>
          <span class="pill">已封存 {{ guardSealed }}</span>
          <span class="pill">遥测 {{ telemetry.length }}</span>
          <span class="pill">隔离 {{ quarantine.length }}</span>
          <span class="pill">链路 {{ links.length }}</span>
        </div>
        <button @click="logout">交班</button>
      </header>
      <aside class="bay">
        <h2>间隔树 · 状态同源</h2>
        <div v-for="station in treeStations" :key="station.code" class="tree-station-block">
          <div class="tree-station">
            {{ station.name }} · 公共地址 {{ station.common_addr }} · {{ station.link_phase }}
            <span v-if="guard" class="station-badge" :class="{hot: (guard.stations.find(s => s.common_addr === station.common_addr) || {}).reject_count > 0}">
              拒译 {{ (guard.stations.find(s => s.common_addr === station.common_addr) || {}).reject_count || 0 }}
            </span>
          </div>
          <div class="range-row">
            <span class="range-chip" v-for="r in station.ioa_ranges" :key="r.low + '-' + r.high" :title="r.label">量程 {{ r.low }}–{{ r.high }}</span>
          </div>
          <div v-for="bay in station.bays" :key="bay.code" class="tree-bay" :class="{active: selected===bay.code}" @click="chooseBay(station, bay)">
            <div class="bay-title">{{ bay.name }} · {{ bay.voltage_kv }}kV</div>
            <div v-for="point in bay.points" :key="point.ioa" class="tree-point" :class="{pointActive: pointFilter === point.ioa}" @click.stop="choosePoint(station, bay, point)">
              <span :class="pointDotClass(point)"></span>
              <span class="point-main">
                <span class="point-line">{{ point.ioa }} {{ point.name }}<em class="point-kind">{{ point.kind }}</em></span>
                <span class="point-value" v-if="point.latest">{{ point.latest.value_text }} · v{{ point.latest.version_no }}</span>
                <span class="point-value dim" v-else>未上送 · 无正式值</span>
              </span>
            </div>
          </div>
        </div>
        <div class="tree-legend">
          <span><i class="dot dot-online"></i>正式值在线</span>
          <span><i class="dot dot-unseen"></i>未上送</span>
          <span><i class="dot dot-warn"></i>品质异常/越限</span>
        </div>
      </aside>
      <section class="center">
        <div class="pane">
          <h2>帧入册台 · 字节入流</h2>
          <div class="guard-card" v-if="guard">
            <div class="guard-head">
              <span>🛡 {{ guard.main_link }}（{{ guard.caliber }} 口径）</span>
              <span class="budget">单次拒写预算 ≤ {{ guard.budget_ms }}ms</span>
            </div>
            <div class="guard-stations">
              <div v-for="s in guard.stations" :key="s.common_addr" class="guard-station">
                <span class="guard-name">{{ s.name }} CA{{ s.common_addr }}</span>
                <span class="range-chip" v-for="r in s.ioa_ranges" :key="s.common_addr + '-' + r.low">{{ r.low }}–{{ r.high }}</span>
                <span class="guard-count" :class="{hot: s.reject_count > 0}">越界拒译 {{ s.reject_count }} 次</span>
              </div>
            </div>
            <div class="rowline guard-actions">
              <button class="mini" @click="fillOobSample">填入 PG-IOA-04 越界样例</button>
              <button class="mini" @click="fillSample">填入合法接地刀样例</button>
              <span class="muted">越界帧只入隔离廊待核，不进遥测册、不亮树灯</span>
            </div>
          </div>
          <div class="form">
            <div class="rowline">
              <input class="grow" v-model="batchNo" placeholder="批次号"/>
            </div>
            <textarea v-model="hexBody" placeholder="68 开头的 104 十六进制"></textarea>
            <input v-model="note" placeholder="备注，可写公共地址11"/>
            <div class="pending-chip" v-if="pendingDraftId !== null">
              修订关联：越界稿 #{{ pendingDraftId }} → 合法 IOA {{ pendingTargetIoa }}
              <button class="mini" @click="pendingDraftId=null; pendingTargetIoa=null">取消关联</button>
            </div>
            <div class="muted">{{ linkHint }}</div>
            <div class="rowline">
              <button :disabled="busy" @click="preview">预览（不入库）</button>
              <button class="primary" :disabled="busy || !batchNo.trim()" @click="ingest">入册</button>
            </div>
            <div class="error">{{ error }}</div>
            <div class="muted">最近入箱 {{ inbox.length }} 批</div>
            <div v-for="row in inbox.slice(0, 8)" :key="row.id" class="inbox-line">
              <span class="inbox-batch">{{ row.batch_no }}</span> · {{ row.frame_count }} 帧 · {{ row.note }}
            </div>
          </div>
        </div>
        <div class="pane">
          <h2>即时译码 · 裁决</h2>
          <div class="decode">
            <div v-if="!frames.length" class="empty">预览或入册后，帧裁决显示在这里。</div>
            <article v-for="frame in frames" :key="frame.index + '-' + (frame.hex_slice || '')" class="frame" :class="frame.lane_kind === 'ioa_draft' ? 'frame-draft' : ''">
              <div :class="frame.disposition === 'quarantine' ? 'bad' : (frame.disposition === 'link' ? 'linkish' : 'ok')">
                #{{ frame.index }} {{ frame.kind }} · {{ frame.disposition === 'ledger' ? '入册正式测点' : (frame.disposition === 'link' ? '仅链路/派生' : '隔离') }}
                <span class="reason-code-tag" v-if="frame.reason_code">{{ frame.reason_code }}</span>
                <span class="tag tag-pending" v-if="frame.lane_kind === 'ioa_draft'">{{ frame.draft_status || 'IOA越界稿' }}</span>
              </div>
              <div>{{ frame.summary }}</div>
              <div class="muted" v-if="frame.type_name">{{ frame.type_name }} · {{ frame.cot_name }} · IOA {{ frame.ioa }}<span v-if="frame.guard_count !== null && frame.guard_count !== undefined"> · 本站累计拒译 {{ frame.guard_count }}</span></div>
              <div class="bad" v-if="frame.reason_text">{{ frame.reason_text }}</div>
              <div class="hex" v-if="frame.hex_slice">{{ frame.hex_slice }}</div>
            </article>
          </div>
        </div>
      </section>
      <section class="dock">
        <div class="dock-col">
          <h2>遥测册 · 正式值</h2>
          <div class="filter-bar" v-if="pointFilter !== null">
            只看 IOA {{ pointFilter }}
            <button class="mini" @click="clearPointFilter">清除过滤 ×</button>
          </div>
          <table>
            <thead><tr><th>间隔</th><th>点号</th><th>值（新版本）</th><th>v</th><th>品质</th><th>COT</th></tr></thead>
            <tbody>
              <tr v-for="row in visibleTelemetry" :key="row.id" @click="showRow(row)" :class="{revrow: row.source_draft_id}">
                <td>{{ row.bay_code }}</td>
                <td>{{ row.ioa }}<span class="src-mark" v-if="row.source_draft_id" :title="'修订自越界稿 #' + row.source_draft_id">稿{{ row.source_draft_id }}</span></td>
                <td>{{ row.value_text }}</td>
                <td>{{ row.version_no || 1 }}</td>
                <td>{{ row.quality }}</td>
                <td>{{ row.cot_name }}</td>
              </tr>
            </tbody>
          </table>
          <div v-if="!visibleTelemetry.length" class="empty">这一侧还没有入册正式值。</div>
        </div>
        <div class="dock-col dock-quar">
          <h2>隔离廊 · 越界稿待核/封存</h2>
          <table>
            <thead><tr><th>批次/记录</th><th>类别状态</th><th>说明与改派</th></tr></thead>
            <tbody>
              <tr v-for="row in quarantine" :key="row.id" :class="{sealed: row.draft_status === '已封存'}">
                <td class="cell-batch" @click="showRow(row)">
                  {{ row.batch_no }}
                  <div class="sub">#{{ row.id }} · {{ row.reason_code }}<span v-if="row.ioa !== null && row.ioa !== undefined"> · IOA{{ row.ioa }}</span></div>
                </td>
                <td><span :class="draftTagClass(row)">{{ row.lane_kind === 'ioa_draft' ? (row.draft_status || '越界稿') : '拒收' }}</span></td>
                <td class="cell-reason">
                  <div class="reason-text" @click="showRow(row)">{{ row.reason_text }}</div>
                  <div class="revise-box" v-if="row.lane_kind === 'ioa_draft' && row.draft_status !== '已封存'">
                    <select v-model="reviseTarget[row.id]" :disabled="busyDraft === row.id">
                      <option v-for="p in targetOptions(row)" :key="p.ioa" :value="p.ioa">{{ p.ioa }} {{ p.name }}</option>
                    </select>
                    <div class="revise-btns">
                      <button class="mini primary" :disabled="busyDraft === row.id" @click="reviseDraft(row)">
                        {{ busyDraft === row.id ? '复审中…' : '改派复审' }}
                      </button>
                      <button class="mini" :disabled="busyDraft === row.id" @click="deriveDraft(row)">派生帧</button>
                    </div>
                  </div>
                  <div class="sealed-note" v-else-if="row.draft_status === '已封存'">
                    🔒 原越界稿永久封存 · 修订批 {{ row.revised_batch_no }}
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-if="!quarantine.length" class="empty">隔离廊是空的。</div>
        </div>
        <div class="dock-col">
          <h2>链路窗</h2>
          <table>
            <thead><tr><th>对端</th><th>相位</th><th>待收</th><th>积压</th></tr></thead>
            <tbody>
              <tr v-for="row in links" :key="row.common_addr">
                <td>{{ row.peer_name }}</td>
                <td>{{ row.phase }}</td>
                <td>{{ row.expected_ns }}</td>
                <td>{{ row.unacked }}</td>
              </tr>
            </tbody>
          </table>
          <div class="muted link-note">越界帧在序列窗之前拦截，不消耗收发序号。</div>
        </div>
      </section>
      <div class="toast-float" :class="toastKind" v-if="toast">{{ toast }}</div>
    </div>
  `,
}).mount("#app");
