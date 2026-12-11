# PulseGrid（47）— 变电站远动调度台

**所属领域**：系统与存储
**子方向**：畸形字节流 · 电力远动
**帧机理**：IEC 60870-5-104 APCI/ASDU
**本次切口**：`pulsegrid-04` / `cuts/cut04_ioa_oob.py` —— **IOA 越界禁写入测点**

调度台是一整屏：顶上当班登录条，左侧间隔树（带状态灯），中间帧入册台与即时译码，
底下遥测册、隔离廊、链路窗。五个收工可见面：**间隔树、登录条、帧入册台、隔离廊、遥测册**。

## pulsegrid-04 选定口径（乙路径，已锁定不混用）

> 主链路：**IOA 越界禁写入测点**。厂站既定路线为乙口径：
> **越界帧原始载荷暂存隔离廊（待核越界稿）→ 值班改派合法登记地址派生修订帧 →
> 重过完整译码校验 → 新版本写入正式测点 → 原越界稿条件封存、永久只读。**

三道同源闸门（`YardBook.classify_ioa`，地址量程面 / 遥测册 / 间隔树状态面共用）：

1. 公共地址必须在厂站间隔树（否则 `CA_UNKNOWN`）；
2. IOA 必须落在该厂站 `fixtures/yard.json` 声明的合法地址量程 `ioa_ranges`
   （青浦变 CA=11：`[1000,3999]`；张江变 CA=12：`[11000,12999]`）；
3. IOA 必须已登记到具体间隔测点，且点表种类与 ASDU 类型匹配。

现场报文 **PG-IOA-04**（青浦变，IOA=4044 越出 `[1000,3999]`）：

```
680e00000000010103000b00cc0f0001
```

裁决结局（三面同源、只留一种）：

- 帧裁决 `disposition=quarantine / reason_code=IOA_OOB`，
  以 `quarantine_lane.lane_kind='ioa_draft'、draft_status='待核'` 入隔离廊，
  `hex_slice` 逐字节保留原始 APDU；
- `ioa_guard_counters` 按公共地址原子累加「越界拒译次数」（`GET /api/ioa/guard`）；
- **遥测册零新增、原有正式测点零增零改**；间隔树只渲染点表登记地址，
  灯态仅投影 `telemetry_ledger` 每个 (CA,IOA) 的最新正式版
  （`GET /api/ioa/tree-status`），越界地址不可能点亮在线灯；
- 改派闭环：`POST /api/ioa/derive` 派生修订帧（替换 IOA、沿用类型/原因/值元素、
  按接收窗口分配下一个 NS）→ `POST /api/ioa/drafts/{id}/revise`
  （或带 `source_draft_id` 的 `/api/stream/ingest`）重过完整管道；
  只有 `ledger_rows>0` 且目标地址确实写入，才在同一事务内条件封存原稿
  （`draft_status='已封存'`，记录修订批次与修订帧）；封存稿再改派返回 409；
  种类不匹配等校验失败不写入、不封存，稿件保持「待核」可恢复；
- 并发安全：Dispatcher 进程内 RLock + Store 可重入锁串行化入册事务，
  封存为 `WHERE draft_status='待核'` 条件更新；两路/八路并发越界各自精确计数，
  并发改派同一稿只有一路成功、其余 409 且回滚重复写入。

**延迟预算**：单次越界拒写（服务端裁决+落库）约定预算 **100ms**
（`pipeline/ioa_guard.py: REJECT_BUDGET_MS`，响应头 `X-PG04-Server-Ms` 可核）。
本机实测顺序 50 帧服务端最大约 3.5ms；16 并发 ×200 压测服务端 p99 约 54ms。

## 一键起（Docker）

```bash
docker compose up -d --build
```

浏览器 http://127.0.0.1:15114  工牌 `grid01` / 口令 `grid01`（值班员甲 · 青浦变夜班）。
容器内代码构建进镜像，SQLite 与 HMAC 密钥在命名卷 `pulsegrid_data:/data`。

## 本地起

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export PULSEGRID_DB=data/pulsegrid.sqlite   # 默认值
export PYTHONPATH=backend
uvicorn pulsegrid.app:app --host 0.0.0.0 --port 15111
pytest -q
python scripts/count_loc.py
```

## pulsegrid-04 验收与压测（真实起服务，非静态读源码）

```bash
# 自动拉起真实 uvicorn 子进程 + 全新 SQLite，跑完 30+ 项功能/三面一致/
# 并发争用/顺序预算/200 路压测/乙路径闭环，并产出报告：
python scripts/pg04_acceptance.py
# 对接已在运行的调度台（如 docker 的 15114）：
python scripts/pg04_acceptance.py --mode http --base-url http://127.0.0.1:15114
# 构造/打印 PG-IOA-04 与复现全套帧：
PYTHONPATH=backend python scripts/pg04_frames.py --all
# 浏览器真实走查 + 截图（需 playwright chromium）：
python scripts/pg04_browser_check.py
```

证据产物：`acceptance/pg04_report.md`、`acceptance/pg04_metrics.json`、
`acceptance/shots/`（登录/总览/越界拒译/改派封存截图）。

专项回归：`tests/test_pulsegrid04.py`（11 个用例，含三面同源、乙闭环、
失败可恢复、32 路并发计数、8 路并发改派单赢家、延迟预算）。

## 页面操作脚本（人工/验收可复现）

1. 登录 `grid01/grid01`；
2. 帧入册台点「填入 PG-IOA-04 越界样例」→「入册」：即时译码显示 `IOA_OOB`，
   顶栏 `IOA拒译 +1`、`待核稿 +1`；间隔树无 4044 节点，1011 等原测点值不变；
3. 隔离廊该越界稿行内选择合法测点（如 `3011 馈线断路器`）→「改派复审」：
   遥测册出现带「稿#id」溯源的新版本，稿件变 `已封存 🔒`，顶栏 `已封存 +1`；
4. 对封存稿再次改派 → 409；并发两路越界报文 → 计数与稿件一一对应、正式册零污染。

## 原种子说明

`cuts/cut*.py` 仍是按文件名扫描的空桩（`armed=False`，由
`tests/test_console.py::test_no_isomorphic_pair_and_loader` 锁定标题顺序与桩形态），
真实裁决逻辑在 `pulsegrid/pipeline`、`pulsegrid/yard`、`pulsegrid/store` 与
`pulsegrid/http/routes_ioa.py`；OpenAPI 中不出现任何 `/cut` 路由。
