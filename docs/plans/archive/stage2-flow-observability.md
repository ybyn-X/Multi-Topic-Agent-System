# 阶段二执行方案：多主题 Agent 链路实时观测面

**适用基准**：`0123a05`（`main`），登记日期 2026-12-07。

> **归档状态：已结项（2026-12-08）**。本阶段 `UI-01`（PR #17）、`OBS-01`、`OBS-02`（PR #16）、`UI-02`（PR #25，`135f5d1`）及 `OBS-03`（PR #27，`52e05c2`）均已合入 `main`。后续四级全景 X 光观测演进由[阶段四 V1 单人成品版方案](../proposals/stage4-whitebox-panoramic-v1.md)承接。

本专题按[变更方案模板](../proposals/TEMPLATE.md)编写，面向未来多主题 Agent 链路与多并发任务运行场景，构建**流程进度监控与分层故障归因**实时观测面。任务按依赖与写域拆分为 **`UI-01`、`OBS-01`、`OBS-02`、`UI-02`**（核心闭环）与 **`OBS-03`**（可选独立扩展）。

---

## 1. 目标与非目标

- **目标**：
  - 实时呈现多主题（Topic）× 多并发任务的运行进度、资源水位与 DAG 节点执行态。
  - 当链路节点报错闪红时，提供足以区分**故障归因层**与**节点身份**的诊断粒度：
    1. `orchestration`（编排与数据流绑定：`BINDING_ERROR`、`WORKFLOW_FAILED`、条件选路 `workflow.edge`）；
    2. `resource`（并发与资源调度：`RESOURCE_BUSY`、`CPU_WORKER_LOST`、`CPU_UNAVAILABLE`、排队与执行纳秒计时）；
    3. `agent_runtime`（节点适配与 Agent 执行：`NODE_FAILED` 按 `stage=input|agent|output`、`tool.error`、`model.feedback`、`round_id`）；
    4. `storage_host`（持久化与宿主生命周期：`STORE_UNAVAILABLE`、宿主接管 `interrupted`）；
    5. `guardrail_eval`（执行保护与评估：`TASK_TIMEOUT`、`NODE_TIMEOUT`、`RECURSION_LIMIT_EXCEEDED`、`TOKEN_BUDGET_EXCEEDED`、`cancelled`、`EVALUATION_FAILED`）。
  - 保持单机只读部署体验：生产态由 `task_service`（`aiohttp`）直接托管构建好的前端静态资源，目标部署机无需安装 Node.js。
- **非目标**：
  - 本阶段不做面向终端用户的业务对话交互页、不提供大模型 Token 级逐字流式输出、不新增多轮会话（Session）管理、不提供工作区业务文件上传/预览。
  - 本阶段不引入多用户/多租户鉴权体系与在线配置编辑 API（沿用单机 Bearer 令牌与磁盘配置热重载）。

---

## 2. 架构约束与越界停止条件

- **分层与依赖**：遵守[分层清单](../../architecture/import-layers.toml)与[任务运行架构](../../architecture/task-runtime.md)。前端源码统一置于顶层 `frontend/` 目录且**不得包含生产 `.py` 文件**，不改变 Python 分层清单。
- **文档映射**：修改 `task_service/*` 或 `deploy/*` 须按[文档映射](../../architecture/documentation-map.json)复核[部署规范](../../specs/deployment.md)；修改 `workflow_runtime/*` 须复核[任务执行规范](../../specs/task-execution.md)、[事件查询规范](../../specs/event-query.md)或[资源限制规范](../../specs/resource-limits.md)。新增 Python 模块须登记归属并通过 `python scripts/check_doc_sync.py --source <新路径> --expect-doc <规范>` 验收。
- **兼容性**：不破坏既有 HTTP 契约（`GET /health`、`GET /agents`、`GET /topics`、`POST /tasks`、`GET /tasks`、`GET /tasks/{id}`、`GET /tasks/{id}/events`、`GET /tasks/{id}/stream`、`GET /status`、`POST /admin/reload`），新增字段只做向后兼容扩展。
- **越界停止条件**（遇到以下情况必须暂停并请开发者决策，不得自行改动）：
  - 需要新增 Python 跨层导入方向或新增顶层 Python 生产包。
  - 需要新增 Python 第三方依赖或修改 `constraints.txt` / `pyproject.toml`（`UI-02` 若需将静态产物纳入打包数据文件，须先确认打包与分发方案）。
  - 需要升级 SQLite `PRAGMA user_version` 或破坏现有只读查询兼容性。
  - 在任意观测接口或前端面板中泄露提示词正文、原始密钥、凭据字面值或未脱敏原始异常堆栈。
  - `OBS-03` 已确认采用**选项 A（受信 Python 模块导出 `WorkflowDefinition`）**；不得加载未在服务配置中显式声明的任意模块，也不得允许客户端通过 HTTP 请求参数指定模块路径。

---

## 3. 任务拆解与验收契约

> 前置依赖已合入 `main` 且写域不冲突的任务，可在[当前进度表](../current.md)同时标为 `待开始` 并行实施。每个任务对应独立分支 `task/<任务编号>`。当前 **`UI-01`** 与阶段一 **`SRV-04`** 写域完全隔离，可立即并行推进。

### UI-01：任务流实时观测前端工作台（MVP）

- **建议分支**：`task/UI-01`
- **前置依赖**：`SRV-03`（已合入 `main`）
- **职责**：前端观测面（独立 `frontend/` 工程，无 Python 写域冲突）
- **改动范围（写域）**：`frontend/`（React + TypeScript + Vite + React Flow + 自动布局）、`frontend/README.md`、`.gitignore`（仅忽略 `frontend/node_modules` 与本地开发缓存，不触碰后端目录）。
- **外部契约**（不可擅改）：
  1. **技术栈与通信方式**：
     - 使用 React + TypeScript + Vite 构建单页观测控制台；DAG 拓扑渲染采用 React Flow（配合自动布局），聚焦执行态与故障归因视觉呈现（深色/高对比度监控风格），不展示业务对话正文。
     - 通过 `fetch` 流式客户端消费 `GET /tasks/{id}/stream`（支持 `Authorization: Bearer <token>` 请求头、断线基于 `Last-Event-ID`/`after_seq` 续传与 `terminal`/`error` 帧处理），严禁将令牌放入 URL Query。
     - 开发期通过 Vite Dev Server Proxy 代理到本机 `task_service`（默认 `http://127.0.0.1:8765`），支持在页面内存配置服务地址与 Bearer 令牌。
  2. **三层视觉视图**：
     - **L1 多主题 × 多并发全局态势**：顶部资源与配置概览条（I/O 限额与活跃任务、`revision`、`last_reload`）+ 按 Topic 分组的并发任务泳道/卡片；存在 `failed` / `interrupted` 任务时红闪置顶并展示故障归因角标。
     - **L2 任务级 DAG 实时链路图**：展示节点状态（`running` 流动边与呼吸高亮、`succeeded` 绿态与耗时徽章、`failed` 红框脉冲与归因标签、`interrupted` 琥珀斜纹、未命中分支灰态与 `workflow.edge` 选路依据）。
     - **L3 节点诊断抽屉**：点击节点侧滑展开，展示节点身份（`node_key`、`node_run_id`、`parent_run_ids`、匹配 Agent 摘要）、5 层故障归因卡、以及基于 `work_id`/`round_id`/`call_ref` 的精简执行甘特时间轴（区分排队 `queue_ns` 与执行 `execution_ns`）。
  3. **对后端增补接口的渐进兼容**：
     - 在 `OBS-01` / `OBS-02` 合入前，自动以 `GET /tasks` + `GET /status` 低频轮询驱动 L1，以 `TaskRecord.nodes` + `workflow.edge` 动态构图；预留标准化适配器接口以便 `UI-02` 无缝切换至静态图与全局流。
- **验收例**：
  1. 前端静态类型检查（`tsc --noEmit`）、生产构建（`vite build`）与核心解析/归因单元测试全部通过。
  2. 对接本地运行中的 `task_service`（或模拟 SSE/HTTP 服务）：能实时展示多个 Topic 下的并发任务列表，点选任务后实时渲染节点推进、耗时拆分与终态收敛。
  3. 注入 `RESOURCE_BUSY`、`BINDING_ERROR`、`NODE_FAILED(stage=agent)`、`interrupted` 样例记录时，对应节点闪红/琥珀标记并准确归入对应故障层，不暴露令牌于 URL 或控制台日志。

---

### OBS-01：静态拓扑与节点身份接口 + 实时资源水位

- **建议分支**：`task/OBS-01`
- **前置依赖**：`SRV-03`（已合入 `main`；建议与 `SRV-04` 错开合入或在其后 `rebase main` 以减少 `observability.py` 合并冲突）
- **职责**：发布与 CI（主责：`task_service`）、管理资源（`workflow_runtime`）
- **改动范围（写域）**：`workflow_runtime/dispatch.py`（只读水位快照）、`task_service/topology.py`（新模块）、`task_service/observability.py`、`task_service/__main__.py`、`tests/test_service_observability.py` 及新增拓扑单测、`docs/specs/deployment.md`、`docs/specs/resource-limits.md`。
- **外部契约**（不可擅改）：
  1. **静态拓扑与节点身份摘要（`GET /topics/{topic}/graph`，Bearer 鉴权）**：
     - 未知主题返回 HTTP 404 `UNKNOWN_TOPIC`；非法/多余查询参数返回 HTTP 400 `INVALID_PAGE`。
     - 成功返回 JSON：`{topic, revision, requires_workspace, input_fields, nodes, edges}`：
       - `nodes`：数组，每项包含 `node_key`、`agent_name`、`agent_summary`（复用 `AgentFactory.describe()` 安全摘要：`model_ref`、`tools`、`deferred_tools`、`middleware`、`skills`）、`input_bindings`（`[{name, field, source_node}]`）、`output_fields`。
       - `edges`：数组，每项包含 `source`、`target`、`conditional`（布尔值）。
     - 严禁返回 Python 可调用对象、提示词正文、原始 metadata 或凭据。
  2. **服务概览实时水位扩展（`GET /status`）**：
     - 保留既有全部字段（`active_tasks`、`agent_count`、`topic_count`、`revision`、`reload_at`、`last_reload`、`io_limits`），向后兼容新增：
       - `resources`：`{io: {active, queued, active_limit, queue_limit}, cpu: {active, queued, active_limit, queue_limit}}`（只读瞬时快照，不抢调度锁阻塞执行）；
       - `topics_summary`：按 `topic` 聚合的当前状态计数（至少包含 `accepted`、`running`、`failed`、`interrupted`）。
- **验收例**：
  1. `GET /topics/{topic}/graph` 返回完整的节点、边与安全 Agent 能力摘要；热重载新增/修改 Agent 后 `revision` 与摘要同步更新；未知主题返回 404。
  2. 并发任务占满 I/O 执行位并进入排队时，`GET /status` 的 `resources.io.active` 与 `resources.io.queued` 准确反映当前水位且不阻塞任务推进。
  3. 响应体断言不包含任何模型密钥、`SOUL.md` 正文或未声明字段。

---

### OBS-02：故障分层归因规范化 + 服务级全局摘要 SSE

- **建议分支**：`task/OBS-02`
- **前置依赖**：`SRV-04`（合入 `main` 后开工，以覆盖 `cancelled`、超时、步数与 Token 熔断终态）
- **职责**：运行工作流（`workflow_runtime`）、发布与 CI（`task_service`）
- **改动范围（写域）**：`workflow_runtime/`（失败分类与 `NODE_FAILED` 安全 `reason` 核对）、`task_service/observability.py`、相关回归测试、`docs/specs/task-execution.md`、`docs/specs/deployment.md`。
- **外部契约**（不可擅改）：
  1. **5 层故障归因规范**：
     - 在任务失败结构或观测响应中提供稳定的归因分类映射（`orchestration` | `resource` | `agent_runtime` | `storage_host` | `guardrail_eval`），覆盖既有失败码与 `SRV-04` 新增失败码。
     - 核对并细化 `NODE_FAILED (stage=agent)` 的公开安全 `reason` 枚举，使其在不泄露原始异常文本的前提下可区分模型上游调用失败、组件组装失败、工具未捕获异常与框架内部错误。
  2. **服务级全局摘要流（`GET /stream`，Bearer 鉴权，`text/event-stream`）**：
     - 连接建立后发送 `snapshot`（当前活跃任务摘要 + `GET /status` 概览）；随后按增量推送 `task_update`（`task_id`、`topic`、`status`、`active_node_keys`、`failure_code`、`failure_category`、`updated_at`）与 `status_update`（资源水位变化），空闲 15 秒发送 `: heartbeat`。
     - 严禁在全局流中推送完整事件正文、输入文本或大体积产物；复用既有客户端断连清理与服务关闭取消机制。
- **验收例**：
  1. 触发不同层级的故障场景（资源过载、绑定失败、节点三阶段失败、超时/熔断、宿主中断）均能获得准确且脱敏的归因分类与 `reason`。
  2. 订阅 `GET /stream` 时，并行提交多个不同 Topic 的任务可实时收到任务状态跃迁与闪红摘要，断开连接或服务关闭时无悬挂协程泄漏。

---

### UI-02：全量观测契约接入与 `aiohttp` 静态托管集成

> **阶段二收口边界**：`UI-02`（Issue #20）为阶段二核心闭环的最终交付项，**严格仅对接既有 `OBS-01` / `OBS-02` / `SRV-04` 公开契约并完成 `aiohttp` 静态托管**；不在本任务中新增服务端延迟/吞吐/内存遥测接口（相关基座性能遥测已单列至[阶段三执行方案](stage3-performance-resilience.md#perf-01p0基座性能实时遥测接口与前端性能面板) `PERF-01`）。

- **建议分支**：`task/UI-02`
- **前置依赖**：`UI-01`、`OBS-01`、`OBS-02`（均合入 `main` 后开工）
- **职责**：前端观测面、发布与 CI（`task_service`、`deploy`）
- **改动范围（写域）**：`frontend/`、`task_service/`（新增可选静态资源托管模块，不侵入 API 路由与 Bearer 鉴权）、`deploy/`（只读部署集成）、`tests/test_deployment.py`、`docs/specs/deployment.md`。
- **外部契约**（不可擅改）：
  1. 前端接入 `GET /topics/{topic}/graph`（静态骨架与未命中分支对比）、`GET /status` 实时资源水位、`GET /stream` 全局摘要流以及 `SRV-04` 的 `POST /tasks/{id}/cancel` 取消控制。
  2. `task_service` 在存在预构建静态产物（或显式启用配置）时，于根路径 `/` 及 SPA 路由托管前端静态页面；所有 API 路径继续保持严格 Bearer 鉴权与既有错误码不变。
  3. 通过 `deploy/start.py` / `deploy/install.py` 安装与启动常驻服务时，**目标部署机不依赖 Node.js**；缺失静态产物时服务仍可纯 API 模式正常启动，不影响既有部署回归测试。
- **验收例**：
  1. `python deploy/start.py` 启动后，浏览器访问本机地址可打开观测台，输入令牌后实时监控多主题并发任务流并支持取消运行中任务。
  2. 无静态产物目录时纯 API 模式启动与全部既有 `test_deployment.py` 用例零回归。

---

### OBS-03（可选独立扩展）：服务层多节点工作流注册入口

- **建议分支**：`task/OBS-03`
- **前置依赖**：`SRV-01`、`OBS-01`（均已合入 `main`）；**已锁定采用选项 A**（配置指向受信 Python 模块导出 `WorkflowDefinition`）。
- **职责**：发布与 CI（主责：`task_service`）、运行工作流（`workflow_runtime`）
- **改动范围（写域）**：`task_service/registry.py`、`task_service/reload_boundary.py`、`task_service/__main__.py`、`task_service/topology.py`（核对多节点拓扑兼容）、`tests/test_deployment.py` 及新增多节点注册单测、`docs/specs/deployment.md`。
- **外部契约**（不可擅改）：
  1. **受信 Python 模块声明**：`service.toml` 新增可选配置字段（如 `workflow_modules = ["pkg.module:export_name", ...]`，须在 `reload_boundary.py` 登记其热重载或启动边界），由可信部署者指定导出 `WorkflowDefinition`（或返回 `Iterable[WorkflowDefinition]` 的无参工厂）的模块引用；客户端请求严禁传入模块路径。
  2. **校验与冲突隔离**：启动及重载时校验所有导出对象为合法 `WorkflowDefinition`，校验图编译与节点引用的 Agent 均可组装；多节点主题名与自动发现的单节点 Agent 主题名冲突或重复时，拒绝启动或拒绝本次重载并保留旧快照。
  3. **观测与热重载兼容**：成功注册的多节点主题自动纳入 `GET /topics`、`POST /tasks`（显式/规则选路）及 `GET /topics/{topic}/graph`（呈现完整多节点、条件边与 Agent 安全摘要）；配置非法时返回统一安全错误摘要，不泄露底层异常文本。
- **验收例**：
  1. 配置导出多节点条件分支/汇合 `WorkflowDefinition` 的受信模块后，启动服务可通过 `GET /topics/{topic}/graph` 查到完整多节点拓扑与边，并通过 `POST /tasks` 提交执行至终态。
  2. 主题名冲突、模块缺失或图校验失败时，启动失败或 `POST /admin/reload` 返回 400 `RELOAD_REJECTED` 且旧主题快照保持可用，错误响应不泄露堆栈或凭据。

---

## 4. 交付门禁

每个任务交付前须在独立分支实际执行并将结果写回[当前进度表](../current.md)：

- **Python / 后端任务（`OBS-01`、`OBS-02`、`OBS-03`、`UI-02`）**：
  ```powershell
  python -m pytest -q
  python scripts/check_doc_sync.py --base main
  python scripts/check_knowledge.py check
  ```
  完成语义复核后执行 `python scripts/check_knowledge.py record --note "<任务编号>: <核对内容与实际结果>"`，确认 `check_knowledge.py check` 通过后再提交。
- **纯前端任务（`UI-01`）**：
  ```powershell
  npm --prefix frontend run typecheck
  npm --prefix frontend run test
  npm --prefix frontend run build
  python scripts/check_doc_sync.py --base main
  python scripts/check_knowledge.py check
  ```
  同时确认 `frontend/` 内无生产 `.py` 文件、`pytest -q tests/test_architecture_boundaries.py` 通过。并行分支合入 `main` 时，后合入者先 `rebase main` 并重新刷新知识快照。

---

## OBS-01 执行回执

- **执行分支与工作树**：`task/OBS-01`（独立工作树 `项目-OBS-01`，基于 `main` `4fbba0a`）。
- **核心改动**：
  - `task_service/topology.py`（新模块）：实现 `safe_agent_summary()` 与 `describe_topic_graph()`，白名单输出 `AgentFactory.describe()` 安全摘要（`model_ref`、`tools`、`deferred_tools`、`middleware`、`skills`）与静态节点/边拓扑，严禁返回 Python 可调用对象、提示词正文、原始 `metadata` 或凭据。
  - `workflow_runtime/dispatch.py`、`workflow_runtime/runtime.py`、`workflow_runtime/sqlite_store.py`：新增 `_BoundedDispatch.snapshot()`、`WorkflowRuntime.resource_snapshot()`、`WorkflowRuntime.topic_definition()` 及 `WorkflowReader.topic_status_counts()`，提供只读瞬时容量水位（不抢调度锁阻塞执行）与单次只读快照的分 Topic 状态聚合。
  - `task_service/observability.py`、`task_service/__main__.py`：新增 Bearer 鉴权路由 `GET /topics/{topic}/graph`（未知主题 404 `UNKNOWN_TOPIC`、非法/多余参数 400 `INVALID_PAGE`，随热重载同步更新 `revision` 与摘要），并在 `GET /status` 中向后兼容新增 `resources` 与 `topics_summary`。
  - 测试与文档：新增 `tests/test_service_topology.py`，扩充 `tests/test_service_observability.py`；同步更新 `docs/specs/deployment.md`、`docs/specs/resource-limits.md` 与 `docs/architecture/documentation-reviews.json`。
- **越界核对**：未新增 Python 跨层导入或顶层包，未修改 `constraints.txt` / `pyproject.toml` / `import-layers.toml`，未升级 SQLite `user_version`，未触碰 `frontend/`。
- **实跑门禁结果**：
  - `python -m pytest -q`：349 passed, 12 subtests passed（含架构边界、部署、端到端与新增拓扑/水位测试）。
  - `python scripts/check_doc_sync.py --source task_service/topology.py --expect-doc docs/specs/deployment.md`：PASS（归属 `single-host-deployment` -> `docs/specs/deployment.md`）。
  - `python scripts/check_doc_sync.py --base main`：PASS。
  - `python scripts/check_knowledge.py check --require-git`：PASS（刷新快照并提交后复验通过）。

---

## OBS-02 执行回执

- **执行分支与工作树**：`task/OBS-02`（独立 worktree `项目-OBS-02`，已 rebase 至 `main` `f1eb03b`）
- **交付摘要**：
  1. **5 层故障归因规范与 `NODE_FAILED(stage=agent)` 安全 `reason` 细化**：
     - 在 [contracts.py](../../../workflow_runtime/contracts.py) 与 [workflow_runtime/__init__.py](../../../workflow_runtime/__init__.py) 新增 `FAILURE_CATEGORIES`、`AGENT_FAILURE_REASONS` 与 `classify_failure(code=None, *, status=None, evaluation_status=None)`，完整覆盖 `orchestration`、`resource`、`agent_runtime`、`storage_host`、`guardrail_eval` 五层及 `SRV-04` 新增失败码/终态；在 `TaskRecord` 向后兼容派生暴露 `failure_category`（不改变既有 `failure` 字典与 SQLite `user_version=1`）。
     - 在 [evidence.py](../../../workflow_runtime/evidence.py)、[agent_binding.py](../../../workflow_runtime/agent_binding.py) 与 [runtime.py](../../../workflow_runtime/runtime.py) 细化 `NODE_FAILED (stage=agent)` 的公开安全 `reason` 为 `model_error`、`assembly_error`、`tool_error`、`framework_error`，不泄露原始异常文本或敏感凭据。
  2. **服务级全局摘要 SSE（`GET /stream`）**：
     - 在 [sqlite_store.py](../../../workflow_runtime/sqlite_store.py) 新增只读 `task_activities` 轻量摘要查询（不读取产物、节点输出或完整事件正文）；在 [observability.py](../../../task_service/observability.py) 注册 Bearer 鉴权的 `GET /stream`，建连发送 `snapshot`（活跃任务摘要 + `GET /status` 概览，含 `OBS-01` 的 `resources` 与 `topics_summary`），增量推送 `task_update` 与 `status_update`，空闲 15 秒发送 `: heartbeat`，复用既有 `STREAM_TASKS` 断连清理与服务关闭取消机制。
  3. **测试与文档同步**：
     - [test_09_contain_node_failures.py](../../../tests/workflows/test_09_contain_node_failures.py) 覆盖 5 层故障归因映射、5 类运行态故障场景与 `stage=agent` 四类安全 `reason` 脱敏验证；[test_service_observability.py](../../../tests/test_service_observability.py) 覆盖 `GET /stream` 鉴权、参数校验、多 Topic 并发实时推送、无正文/密钥泄露、心跳、存储错误与断连/关闭零协程泄漏；同步更新 [verify_workflows_end_to_end.py](../../../examples/verify_workflows_end_to_end.py)。
     - 同步更新 [task-execution.md](../../specs/task-execution.md)、[deployment.md](../../specs/deployment.md)、[event-query.md](../../specs/event-query.md)、[resource-limits.md](../../specs/resource-limits.md) 并在 [documentation-reviews.json](../../architecture/documentation-reviews.json) 登记 scoped review。
- **实跑门禁结果**：
  - `python -m pytest -q`：**354 passed, 12 subtests passed**（变基至 `f1eb03b` 后与 `OBS-01` 联合门禁全通过）
  - `python -m unittest tests.test_check_knowledge tests.test_doc_sync -v`：**39 tests OK**
  - `python scripts/check_doc_sync.py --base main`：**PASS**
  - `python scripts/check_knowledge.py record` + `check --require-git`：**PASS**
