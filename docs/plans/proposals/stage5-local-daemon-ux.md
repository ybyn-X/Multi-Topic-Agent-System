# 阶段五执行方案：单机常驻体验完善与 Obsidian Linear 视觉升级（V1.1）

**适用基准**：`16e4bd6`（`main`），登记日期 2026-12-09。

本专题按[变更方案模板](TEMPLATE.md)编写，依据[成品场景与自研边界](../../domains/product-scenarios.md)及阶段四（`V1-01`～`V1-08`）本机部署后的真实日常使用反馈，聚焦**单机常驻服务的默认体验细节**与**第一版正式视觉美化**：
1. **单机零负担直连**：本机 `127.0.0.1` 同源浏览器访问免反复输入 Bearer Token（强校验 `Host` + `Origin`/`Sec-Fetch-Site` 防跨站与 DNS Rebinding），打开网页即用、刷新不掉线且通过 URL Hash 留在原页面/任务；
2. **像本机正常使用 `pi` 一样的常驻终端**：刷新/关页不杀后台 `pi` 进程、自动热重连回放输出缓冲、支持历史会话列表原工作区一键冷恢复（`pi --continue`）、默认共享常驻工作区使 `pi` 原生 `/resume` 可见日常全部对话（同时保留可选隔离工作区），并支持多标签页平滑接管连接；
3. **日常操作闭环与 Obsidian Linear 视觉升级**：顶栏内置一键「重载配置」按钮，并将当前臃肿的三层头部与松散组件重构为精密深色开发者控制台（Obsidian Linear）。

---

## 1. 立项前置三问核验

1. **画面对齐**：直接服务于「日常在浏览器打开本机常驻服务 → 零配置进终端对话/恢复过往对话 → 切全景实时观察与四级排障 → 改配置一键热重载」的完整真实动线。
2. **拒绝造轮子**：不自建聊天输入框或消息气泡，继续完全复用内嵌 `pi` 终端与 `pi` 原生会话历史/分叉/恢复能力。
3. **守住自控权**：不改动 `agent_factory/` 白盒 `StepEngine`、`workflow_runtime/` 纯数据 `WorkSpec` 调度内核及 SQLite `PRAGMA user_version = 1` 契约。

## 2. 目标与非目标

- **目标**：
  - **单机同源零鉴权（`V1.1-01`，Issue #49）**：本机 `127.0.0.1` 同源浏览器请求免 Bearer Token，同时守住跨站（CSRF / DNS Rebinding）与外部非同源调用鉴权红线。
  - **常驻终端与双层恢复（`V1.1-02`，Issue #50）**：持久化终端会话清单、默认常驻工作区 + 可选隔离工作区、热重连与 `pi --continue` 冷恢复、取消 60 秒断线强杀、多标签页连接接管。
  - **前端零配置直连与工作台升级（`V1.1-03`，Issue #51）**：同源自动连接、顶栏状态胶囊、URL Hash 路由状态保持、一键「重载配置」按钮、刷新不杀进程与左侧可折叠「会话与历史」管理栏。
  - **Obsidian Linear 视觉美化（`V1.1-04`，Issue #52）**：单行一体化顶栏、紧凑指标条、L1 带连接线流水线步骤条与历史轮次折叠、L2 DAG 与 L3/L4 诊断视觉升级及一键复制、沉浸式终端双栏布局。
- **非目标**：
  - 不引入多用户/多租户账号登录、Cookie 登录页或 RBAC。
  - 不新增第三方 Python 或 npm 依赖，不修改 `pyproject.toml`、`constraints.txt`、`frontend/package.json`。
  - 不修改 SQLite `PRAGMA user_version = 1` 或新增数据库表。
  - 不在页面中自建聊天输入框或消息气泡组件。
  - 暂不支持浅色/深色双主题切换（本阶段先打磨统一高质量的 Obsidian Linear 深色主题）。

---

## 3. 架构约束与越界停止条件

- **分层与依赖**：遵守[分层清单](../../architecture/import-layers.toml)与[任务运行架构](../../architecture/task-runtime.md)。
- **文档映射**：改动源码须按[文档映射](../../architecture/documentation-map.json)同步复核并更新 `docs/specs/deployment.md`、`docs/specs/observatory-ui.md`。
- **越界停止条件**（实施中遇到以下情况必须暂停并请开发者决策，不得自行改动）：
  - 需要修改 `workflow_runtime/`、`agent_factory/` 或新增顶层生产包/跨层导入方向。
  - 需要新增第三方 Python 或 npm 依赖。
  - 需要升级 SQLite `PRAGMA user_version` 或破坏既有 `POST /tasks`、`/stream`、`/diagnostics` 公开接口兼容性。
  - 在任何接口、日志、URL 查询串或浏览器持久存储中泄露 `TASK_API_TOKEN` 或 `sensitive_values` 原文。
  - 放宽非回环来源或跨站 `Origin` 的鉴权校验。

---

## 4. 任务拆解与验收契约

### V1.1-01：单机同源零鉴权与安全边界（Issue #49）

- **建议分支**：`task/V1.1-01`
- **前置依赖**：无
- **职责**：服务接入与安全边界（`task_service`）
- **改动范围（写域）**：`task_service/__main__.py`、`task_service/terminal.py`（复用同源校验辅助函数）、对应鉴权单测（`tests/test_deployment.py` 等）、`docs/specs/deployment.md`。
- **外部契约**（不可擅改）：
  1. 服务端仍保持仅监听 `127.0.0.1`；对携带有效 `Authorization: Bearer <TASK_API_TOKEN>` 的请求行为保持 100% 兼容。
  2. 当请求无 `Authorization` 头但同时满足以下全部条件时，视为受信任本机同源浏览器访问并放行（不再返回 `401`）：
     - 传输层本地与对端地址均为 `127.0.0.1`；
     - `Host` 头精确匹配本机监听的 `127.0.0.1:<port>`（防 DNS Rebinding）；
     - 携带有效同源浏览器信号：对于 `GET`/`HEAD` 请求，要求 `Sec-Fetch-Site: same-origin` 或 `Origin` 精确匹配 `http(s)://127.0.0.1:<port>`；对于 `POST`/`PATCH`/`DELETE` 等写操作与终端票据签发，**强制要求** `Origin` 精确匹配 `http(s)://127.0.0.1:<port>`（若浏览器同时发送 `Sec-Fetch-Site`，其值必须为 `same-origin`）。
  3. 跨站 `Origin`（如 `http://evil.example`）、伪造 `Host`（如 `evil.example:8765`）或无同源浏览器头且无有效 Bearer Token 的请求，一律继续拒绝（`401 UNAUTHORIZED` 或 `403`）。
  4. 终端 WebSocket 握手继续沿用一次性票据子协议 `Sec-WebSocket-Protocol: terminal, <ticket>`，严禁任何凭据进入 URL。
- **验收例**：
  1. 模拟本机同源浏览器无 `Authorization` 头调用 `GET /status`、`GET /tasks`、`GET /stream`、`POST /admin/reload`、`POST /terminal/sessions` 均成功。
  2. 模拟跨站 `Origin`、伪造 `Host`、或普通 `curl`（无 `Origin`/`Sec-Fetch-Site` 且无 Bearer Token）访问受保护端点均被拒绝；携带正确 Bearer Token 的脚本调用依然成功。

---

### V1.1-02：常驻终端生命周期、原生 `pi` Resume 与多标签页接管（Issue #50）

- **建议分支**：`task/V1.1-02`
- **前置依赖**：#49（`V1.1-01`）
- **职责**：本机受控 PTY 托管与会话元数据持久化（`task_service`）
- **改动范围（写域）**：`task_service/terminal.py`、`task_service/__main__.py`、`tests/test_service_terminal.py`、`docs/specs/deployment.md`。
- **外部契约**（不可擅改）：
  1. **持久化会话清单**：在 `state_dir/terminals/sessions.json`（原子写入）持久化全部托管终端会话元数据，字段含：`id`、`title`、`workspace`（相对名称）、`mode`（`"default"` | `"isolated"`）、`status`（`"running"` | `"stopped"`）、`created_at`、`last_active_at`。服务重启时自动将上次遗留的 `running` 项校正为 `stopped`，保留历史记录与磁盘工作区。
  2. **默认常驻工作区 + 可选隔离工作区**：
     - `POST /terminal/sessions` 接受 `{}`（兼容既有调用）或可选字段 `mode`（默认 `"default"`，可选 `"isolated"`）与 `title`（可选非空字符串，限长 80）；非法字段或类型返回 `400 INVALID_TERMINAL_REQUEST`。
     - `mode="default"` 使用固定托管目录 `state_dir/terminals/default/`，使本机 `pi` 原生 `/resume` 可直接浏览全部日常历史会话；`mode="isolated"` 创建独立目录 `state_dir/terminals/<id>/`。
  3. **双层恢复与管理端点**：
     - `GET /terminal/sessions`：返回 `{"sessions": [...]}`，按 `running` 优先、`last_active_at` 倒序排列。
     - `POST /terminal/sessions/{id}/resume`：若该会话处于 `running`，返回新一次性票据；若处于 `stopped`，在同一原工作区目录启动 `pi -e <extension> --continue` 并返回一次性票据（会话不存在或工作区目录已缺失返回 `404 TERMINAL_NOT_FOUND`）。
     - `PATCH /terminal/sessions/{id}`：接受 `{"title": "<非空字符串，限长80>"}` 更新标题并返回更新后的会话摘要。
     - `POST /terminal/sessions/{id}/stop`：显式停止对应 PTY 进程并将状态更新为 `stopped`，保留历史记录与磁盘工作区（已停止时幂等返回当前摘要）。
     - `DELETE /terminal/sessions/{id}`：停止进程（如仍在运行）并从历史清单中移除该条目，**严禁递归删除磁盘工作区文件**。
  4. **常驻保活与多标签页接管**：
     - 取消 60 秒断线强杀；WebSocket 断开后进程在后台继续保活，仅在空闲超 24 小时、用户显式 `stop`、服务关闭或超出并发上限（LRU 休眠最久未活跃会话为 `stopped`）时终止进程。
     - 对已连接的 `running` 会话重新申请票据并完成 WebSocket 握手时，优雅关闭旧 WebSocket（关闭码 `4001`）并由新连接平滑接管，同时向新连接回放输出缓冲，不再返回 `409 TERMINAL_CONNECTED`。
- **验收例**：
  1. 创建默认模式终端后断开 WebSocket，超过原 60 秒阈值进程仍保持 `running`；调用 `GET /terminal/sessions` 可见该会话，重新连接可收到输出缓冲。
  2. 多标签页并发接管同一 `running` 会话：旧连接收到关闭码 `4001`，新连接正常读写与回放缓冲。
  3. 调用 `stop`（或模拟重启加载 `sessions.json`）后会话变为 `stopped`，调用 `POST /terminal/sessions/{id}/resume` 在原工作区拉起带 `--continue` 参数的进程并恢复为 `running`；`DELETE` 仅删记录不删工作区文件。

---

### V1.1-03：前端零配置直连、URL 状态保持、可恢复终端工作台与一键重载（Issue #51）

- **建议分支**：`task/V1.1-03`
- **前置依赖**：#49（`V1.1-01`）、#50（`V1.1-02`）
- **职责**：前端接入状态、导航路由与终端工作台交互（`frontend`）
- **改动范围（写域）**：`frontend/src/api/`、`frontend/src/App.tsx`、`frontend/src/components/ConnectionBar.tsx`、`frontend/src/components/TerminalWorkbench.tsx`、`frontend/src/model/terminal.ts` 及对应前端测试、`docs/specs/observatory-ui.md`。
- **外部契约**（不可擅改）：
  1. **零配置同源直连与折叠连接栏**：
     - 页面初始化即创建同源 `ServiceClient`（允许 `token` 为空字符串，空 `token` 时不发送 `Authorization` 请求头）自动连接本机服务。
     - 连接正常时顶部仅显示精简状态胶囊（如绿点「本机服务已连接」），点击可展开配置远程地址或手动输入 Bearer Token（令牌仍仅存页面内存，绝不写 `localStorage`/`sessionStorage`/Cookie/URL）；若遭遇 401/网络错误则自动展开并明确提示。
  2. **URL Hash 状态保持**：
     - 同步当前页面与 L2 详情至 URL hash（`#/panorama`、`#/terminal`、`#/tasks/<task_id>`），刷新页面保留原页面与任务视图，支持浏览器前进后退。
  3. **一键「重载配置」**：
     - 顶栏提供「重载配置」按钮，调用 `POST /admin/reload`，禁用防重复点击并在界面展示明确成功（含新 `revision`）/失败反馈，成功后刷新 Topic/Agent/状态摘要。
  4. **常驻终端工作台交互**：
     - 组件卸载/页面刷新**严禁调用 `DELETE /terminal/sessions/{id}`**（仅关闭本地 WebSocket，不终止后端常驻进程）。
     - 加载后调用 `GET /terminal/sessions` 自动热重连全部 `running` 会话并默认选中首个活跃会话；左侧可折叠「会话与历史」列表清晰区分运行中与历史会话，提供：一键冷恢复（`resume`）、重命名（`PATCH`）、显式停止（`stop`）、从历史列表移除（`DELETE`），以及「新建终端（默认工作区）」与「新建隔离工作区」入口。
     - 当 WebSocket 以 `4001`（被其他标签页接管）关闭时，展示清晰非报错提示与「切回本页」按钮，不进入红色失败态。
- **验收例**：
  1. 前端单测验证：无 Token 初始化即自动请求同源 API 并渲染 L1；刷新（重新挂载）依据 URL hash 停留在 `#/terminal` 或 `#/tasks/<id>`；点击「重载配置」发出 `POST /admin/reload` 并展示反馈。
  2. 前端终端单测验证：卸载组件不触发 `DELETE`；初始化通过 `GET /terminal/sessions` 自动恢复存活终端；点击历史会话触发 `POST .../resume`；收到关闭码 `4001` 显示接管提示与「切回本页」。

---

### V1.1-04：Obsidian Linear 视觉美化与布局重构（Issue #52）

- **建议分支**：`task/V1.1-04`
- **前置依赖**：#51（`V1.1-03`）
- **职责**：前端视觉体系与交互布局升级（`frontend`）
- **改动范围（写域）**：`frontend/src/styles.css`、前端展示组件结构微调（`App.tsx`、`StatusStrip.tsx`、`Panorama.tsx`、`TaskDag.tsx`、`DiagnosticsPanel.tsx`、`TerminalWorkbench.tsx`）与前端测试、`docs/specs/observatory-ui.md`。
- **外部契约与视觉验收要点**：
  1. **Obsidian Linear 色彩与排版体系**：深炭黑画布（`#090B10`）→ 抬升面板（`#11151D`）→ 卡片表面（`#171C27`）+ 极细微透边框（`rgba(255,255,255,0.08)`）；克制语义强调色（运行 `#38BDF8`、成功 `#34D399`、失败 `#F43F5E`、警示 `#FBBF24`）；数值统计统一等宽数字（`tabular-nums`）。
  2. **结构瘦身**：单行一体化顶栏（约 `52px`，整合标题、胶囊 Tab 切换、状态胶囊与重载配置）+ 紧凑单行状态指标条，显著提高主工作区可视面积。
  3. **L1 全景流水线与多轮折叠**：节点进度升级为带方向连接线的水平步骤条，运行中带微脉冲点、失败节点醒目高亮与精致分层 Hover 浮层；多轮会话默认展开最新轮及异常轮次，其余历史成功轮次可折叠展开。
  4. **L2/L3/L4 与终端沉浸体验**：美化 DAG 节点与连线、L3 四组装单元卡片与 L4 根因/白盒代码块（增加一键复制按钮）；终端页采用左侧可折叠 `240px` 会话/历史栏 + 右侧贴边全高 `xterm.js` 终端区，配色与控制台无缝一致。
- **验收例**：
  1. `npm --prefix frontend run typecheck`、`npm --prefix frontend run test`、`npm --prefix frontend run build` 全部通过，既有四级下钻、终端与可访问性契约测试全部保持绿灯。
  2. 新增/更新前端测试覆盖多轮历史折叠展开与白盒代码块一键复制交互。

---

## 5. 交付门禁

每个任务交付前须在独立分支实际执行门禁，并将完整执行回执写入 PR 正文（附 `Closes #<Issue号>`）：

```powershell
python -m pytest -q
python scripts/check_doc_sync.py --base main
python scripts/check_knowledge.py check
```

涉及 `frontend/` 的任务（`V1.1-03`、`V1.1-04`）须额外执行：

```powershell
npm --prefix frontend run typecheck
npm --prefix frontend run test
npm --prefix frontend run build
```

完成语义复核后执行 `python scripts/check_knowledge.py record --note "<任务编号>: <核对内容与实际结果>"`，确认 `check_knowledge.py check --require-git` 通过后再提交。
