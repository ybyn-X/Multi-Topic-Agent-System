# 阶段四执行方案：白盒步进底座、四级全景观测与外部 Harness 对接（V1 单人成品版）

**适用基准**：`310e982`（`main`），登记日期 2026-12-08。

本专题按[变更方案模板](TEMPLATE.md)编写，依据已锁定的[成品场景与自研边界](../../domains/product-scenarios.md)，面向**单人使用的 V1 成品形态**：
1. **彻底移除** LangChain `create_agent` 黑盒循环及历史代理壳，以唯一显式白盒步进引擎（`Step Engine`）与纯数据原子调度描述符（`WorkSpec`）重构最小 Agent 执行单元，为未来下沉 C++ 无锁高并发调度底座预留零耦合切口；
2. 建立「L1 全景观测 → Hover 悬停摘要 → L2 主题链路隔离 → L3 Agent 组装单元拆解 → L4 多层架构与精确代码段根因 + 白盒上下文」的四级 X 光观测与排障体验，直接替换旧版按 `task_id` 列表点选的排障页面；
3. 复用成熟开源 Agent Harness（以 `pi` 为锚点，通过 `pi` TypeScript Extension 桥接）承担多轮对话与工作区隔离，不自建重复的聊天外壳，且 V1 不引入多用户/多租户体系。

> **总工程原则（严禁保留死代码）**：本项目仅开发者单人使用，无外部历史调用方兼容包袱。已明确废弃的代码、旧 Builder、旧黑盒代理/回调壳、旧单任务列表观测组件及旧测试**必须直接移除或迁移重写，严禁为已废弃路径保留新旧双轨向后兼容层**。

---

## 1. 目标与非目标

- **目标**：
  - **彻底切换白盒步进与调度解耦（`V1-01`）**：保留 `config/agents/` 自由声明注册多种 Agent 的能力，`AgentFactory` 唯一且直接组装白盒 `StepEngine`（彻底删除 `LangChainBuilder`、`create_agent`、`EvidenceBuilder` 及 `IOMiddleware` 中递归拆解 `Runnable` 的代理壳）；复用 SQLite `events` 表白盒记录每步完整模型上下文与细粒度工具错误反馈，异常精确定位至组装单元、架构层、代码段与人话根因。
  - **四级 X 光观测聚合契约（`V1-02`）**：提供按 Topic 链路聚合的并发进度与节点异常摘要流，以及单节点四单元（`prompt` / `tools` / `middleware` / `model`）深度诊断接口（明确开放经 `sensitive_values` 脱敏后的完整白盒提示词、消息与工具上下文）。
  - **全景观测台直接替换升级（`V1-03`）**：将 `frontend/` 直接替换为多 Topic 并发全景观测面（移除旧版围绕单 `task_id` 列表点选的冗余视图代码，不做双模式并存），实现 L1 全景进度流 → Hover 悬停预判 → L2 主题链路视图 → L3/L4 组装单元与代码段根因穿透（先落实信息架构与交互，美术视觉另行定稿）。
  - **外部 Harness 协议对接（`V1-04`）**：通过轻量 `pi` TypeScript Extension 将 `pi` 的多轮会话与隔离工作区桥接至本机 `task_service`，用户在 `pi` 中选 Topic 发起对话即可在全景观测面实时观测。
- **非目标**：
  - V1 **不做**多用户、账号登录、RBAC 或多租户隔离/配额（仅服务单人本机使用）。
  - V1 **不保留**任何 `LangChainBuilder` / `create_agent` 兼容分支或旧版单任务列表观测模式。
  - V1 **不自建**完整聊天窗口、会话树分叉或工作区文件编辑器（交由 `pi` 复用）。
  - V1 **不直接实现** C++ 无锁调度器本体（由 `V1-01` 锁定纯数据 `WorkSpec` 与执行驱动分离接口、先以 Python 调度器落地，为后续无感切换 C++ 底座铺路）。
  - V1 **不锁定**最终美术风格与动效方案（交互与信息层级先行）。

---

## 2. 已锁定的跨模块关键架构决策（冷启动执行准则）

以下关键边界已由开发者拍板锁定，执行者直接按此实施，无需重复停机请示：

1. **`create_agent` 彻底移除（策略 B，零双轨死代码）**：
   - `AgentFactory` 唯一且直接构建白盒 `StepEngine`；彻底删除 `LangChainBuilder`、`create_agent` 调用，以及当初为绕开黑盒编写的 `EvidenceBuilder`、`IOMiddleware` 中拆解 LangChain `RunnableBinding`/`RunnableSequence`/`RunnableParallel` 的代理层与回调拼凑壳。
   - 同步将 `tests/test_architecture_boundaries.py` 规则收紧为：**全仓库生产代码严禁调用 `create_agent`**；将既有 `tests/test_agent*.py`、`tests/test_factory_composition.py`、`tests/test_extended_architecture.py` 等单测直接迁移重写为白盒 `StepEngine` 契约测试（不再兼容旧 `LangChainBuilder` 测试）。
   - **依赖精简授权**：若移除 `create_agent` 后可一并清理不再需要的 `langgraph` / `langchain` 重依赖，**明确授权在 `V1-01` 中直接移除并同步更新 `pyproject.toml`、`constraints.txt` 与对应规范文档**（删减废弃依赖不视为越界；仅**新增**未授权第三方包需请示）。
2. **前端观测台直接替换（零旧壳并存）**：
   - `V1-03` 直接用「L1 多 Topic 并发全景 → Hover → L2 主题链路 → L3/L4 穿透」替换旧版围绕单 `task_id` 侧栏列表点选的冗余视图与状态代码，不保留新旧双视图切换开关。
3. **存储策略（复用 SQLite `events` 表，保持 `PRAGMA user_version = 1` 零迁移）**：
   - 不新建 SQLite 表、不修改 `PRAGMA user_version = 1`。
   - 每步白盒上下文快照与结构化四维节点诊断统一作为标准 `EventRecord` 写入既有 `events` 表（例如 `step.context` 记录 `step_index` 与脱敏后的 `system`、`messages`、`tools` Schema；`node.diagnostic` 记录四单元状态、四维故障坐标与排队/执行耗时），按 `(task_id, node_run_id, step_index)` 关联检索。
4. **白盒提示词开放与脱敏分级边界（授权修订 `observatory-ui.md` 旧红线）**：
   - 高频全景流与静态拓扑接口（`GET /stream`、`GET /status`、`GET /topics/{topic}/graph`）不携带大体积提示词正文，保持传输轻量；
   - 单节点深度诊断接口（`GET /tasks/{id}/nodes/{node_run_id}/diagnostics`）与前端 L3/L4 穿透面板**明确授权返回并渲染经 `sensitive_values`（密钥、Bearer Token 等凭据字面值）脱敏后的完整白盒上下文（`system prompt`、`messages`、`tools` 声明与工具细粒度报错）**，同步修订 `docs/specs/observatory-ui.md` 旧限制条款。
5. **`WorkSpec` 纯数据分离（面向 C++ 无锁底座）与 `pi` Extension 桥接形态**：
   - **纯数据 `WorkSpec` + 独立 `WorkExecutor`**：严禁将调度工作项定义为包裹 Python 异步闭包（`Callable`）的黑盒对象；必须拆分为**可跨语言 JSON 序列化的纯数据描述符 `WorkSpec`**（仅含标量/字典：`work_id`、`kind="model"|"tool"`、`task_id`、`node_run_id`、`step_index`、超时/预算标量及标准化请求载荷描述）与**独立的执行驱动 `WorkExecutor` / `WorkScheduler`**。
   - **`pi` Extension 桥接（非 OpenAI 伪装网关）**：`V1-04` 在 `integrations/pi/`（零 `.py` 文件）提供轻量 `pi` TypeScript Extension，桥接本机 `task_service`。

---

## 3. 架构约束与越界停止条件

- **分层与依赖**：遵守[分层清单](../../architecture/import-layers.toml)与[任务运行架构](../../architecture/task-runtime.md)。
- **文档映射**：修改、拆分或删除源码文件须按[文档映射](../../architecture/documentation-map.json)同步更新映射与对应规范（移除旧模块时同步从 `documentation-map.json` 清理失效引用，新增模块须经 `python scripts/check_doc_sync.py --source <新路径> --expect-doc <承接规范>` 验收）。
- **ADR 要求**：`V1-01` 须新增 `ADR-0008` 记录「彻底移除 `create_agent` 与黑盒代理层，统一采用白盒 `StepEngine` 与纯数据 `WorkSpec`」的架构决策。
- **越界停止条件**（实施中遇到以下情况必须暂停并请开发者决策，不得自行改动）：
  - 需要新增顶层 Python 生产包或新增跨层导入方向（`import-layers.toml`）。
  - 需要**新增**未在 `constraints.txt` 中存在的新第三方依赖（注：`V1-01` 清理移除不再需要的 `langgraph`/`langchain` 废弃依赖已获明确授权，不属于越界）。
  - 需要升级 SQLite `PRAGMA user_version`（已锁定保持 `1`）。
  - 在任何接口、日志或前端存储中泄露未脱敏的密钥、`TASK_API_TOKEN` 或 `sensitive_values` 原文。

---

## 4. 任务拆解与验收契约

### V1-01：白盒 Step Engine 与 WorkSpec 调度契约（彻底移除 `create_agent`）

- **建议分支**：`task/V1-01`
- **前置依赖**：无
- **职责**：组装 Agent（`agent_factory`）、运行工作流与资源调度（`workflow_runtime`）、架构边界与决策（ADR）
- **改动范围（写域）**：`agent_factory/`（唯一白盒步进组装与执行，删除 `LangChainBuilder`）、`workflow_runtime/`（纯数据 `WorkSpec` + Python `WorkScheduler`/`WorkExecutor`、移除 `EvidenceBuilder` 与 `IOMiddleware` 黑盒 `Runnable` 拆解代理、`events` 表白盒上下文与四维诊断事件）、`main.py`、`tools/`、`middleware/`（迁移为显式白盒步进钩子/组件并清理死代码）、`pyproject.toml` 与 `constraints.txt`（如可一并移除废弃的 `langgraph`/`langchain` 重依赖）、`tests/test_architecture_boundaries.py` 及相关单测与端到端门禁迁移重写、`docs/architecture/documentation-map.json`、`docs/architecture/adr/0008-*.md`、`docs/architecture/adr/README.md`、`docs/architecture/task-runtime.md`、`docs/architecture/repository-workflow.md`、`docs/specs/agent-contract.md`、`docs/specs/task-execution.md`、`docs/specs/event-query.md`、`docs/specs/agent-workflow-usage.md`、`AGENTS.md`（代码落地后将现状描述同步为唯一 `StepEngine`）。
- **外部契约**（不可擅改）：
  1. 保留 `config/agents/<name>/config.toml` + `SOUL.md` 自由注册多种 Agent 的配置能力与 `WorkflowDefinition` 显式输入/输出绑定契约；`AgentFactory` 直接产出白盒 `StepEngine` 实例，全仓库生产代码零 `create_agent` 调用、零 `LangChainBuilder` 残留。
  2. 每次模型调用与工具调用均构造可 JSON 序列化的纯数据 `WorkSpec`（含 `work_id`、`kind="model"|"tool"`、`task_id`、`node_run_id`、`step_index`、超时/预算标量与标准化请求描述，**不含任何 Python `Callable` 闭包或重框架对象**），交由 `WorkScheduler` / `WorkExecutor` 执行（继承 I/O 并发限额与 `CPUKernelTool` 进程池隔离能力）。
  3. 保持 SQLite `PRAGMA user_version = 1`，通过既有 `events` 表记录每步经 `sensitive_values` 脱敏后的完整白盒上下文快照（`system`、`messages`、`tools` Schema）与细粒度工具错误反馈（包括延迟工具发现、细粒度参数/文件报错写回、Token 预算与步数上限控制），支持按 `(task_id, node_run_id, step_index)` 读取。
  4. 节点异常产出结构化四维诊断元数据：
     - `unit`：`prompt` | `tools` | `middleware` | `model`
     - `arch_layer`：有序架构层路径（如 `["step_engine", "io_scheduler", "llm_adapter"]`）
     - `code_location`：稳定的程序段标识（`module:qualname`，不含敏感入参）
     - `human_reason`：可读根因说明（覆盖典型异常：如 HTTP `429` / `insufficient_quota` → `模型额度耗尽`、响应超时 → `模型响应超时`、排队超时 → `调度排队超时`、工具参数错误 → 具体字段说明）与脱敏上游状态摘要。
- **验收例**：
  1. `tests/test_architecture_boundaries.py` 强制校验全仓库生产代码任意位置调用 `create_agent` 均报错；全量 `pytest` 与端到端门禁 `tests/workflows/test_11_verify_workflows_end_to_end.py` 全部通过，无废弃 `LangChainBuilder` / `EvidenceBuilder` 死代码残留。
  2. 单测直接对 `WorkSpec` 执行 `json.dumps` 断言纯数据可跨语言序列化。
  3. 模拟模型返回 `429 insufficient_quota` 及响应超时：工作流宿主与同伴并发任务正常推进，故障节点诊断准确输出 `unit="model"`、完整 `arch_layer`、`code_location`、排队/执行耗时拆分及 `human_reason`（`模型额度耗尽` / `模型响应超时`），并可按步读出完整脱敏白盒上下文。
  4. 模拟工具参数错误后自我纠正：第 1 步记录细粒度工具报错，第 2 步白盒 `messages` 中包含该错误反馈且模型修正后节点成功。

---

### V1-02：四级 X 光诊断与全景观测聚合接口

- **建议分支**：`task/V1-02`
- **前置依赖**：`V1-01`（Issue #28 合入 `main` 后解锁）
- **职责**：服务宿主与观测接口（`task_service`）
- **改动范围（写域）**：`task_service/observability.py`、`task_service/topology.py`、`task_service/__main__.py`、对应契约测试（`tests/test_service_observability.py` 等）、`docs/specs/deployment.md`、`docs/specs/observatory-ui.md`。
- **外部契约**（不可擅改）：
  1. 全景摘要流（`GET /stream` 的 `snapshot` / `task_update`）直接输出多 Topic 并发任务链的实时节点进度与异常悬停摘要（含 `workflow_healthy: true|false`、异常 `node_key`、`node_run_id`、`unit`、`human_reason` 摘要及影响面说明），使前端首屏无需按 `task_id` 逐条拉取事件即可渲染 L1 全景进度条与 Hover 浮层；高频流与 `GET /topics/{topic}/graph` 不携带大体积提示词正文。
  2. 新增 Bearer 鉴权只读端点 `GET /tasks/{id}/nodes/{node_run_id}/diagnostics`（未知任务返回 404 `TASK_NOT_FOUND`，未知节点运行号返回 404 `NODE_NOT_FOUND`），一次性返回：
     - `workflow_healthy` 与节点基础状态、起止时间、总排队耗时 `queue_ns` 与执行耗时 `execution_ns`；
     - `units`：`prompt`、`tools`、`middleware`、`model` 四个组装单元各自的健康状态（`healthy` | `failed` | `unused`）与摘要；
     - `failure_locator`（若异常）：`unit`、`arch_layer`、`code_location`、`human_reason` 及安全上游状态字段；
     - `steps`：按 `step_index` 递增的白盒步进记录（含经 `sensitive_values` 脱敏后的完整 `system`、`messages`、`tools` Schema、模型输出、工具调用及细粒度错误反馈、单步 `queue_ns`/`execution_ns`）。
  3. 同步改写 `docs/specs/observatory-ui.md` 旧脱敏限制：明确 `/diagnostics` 端点专用于向单机授权观测者返回脱敏后的完整白盒上下文。
- **验收例**：
  1. 多 Topic 并发运行且某链路节点报 `429 insufficient_quota` 时，`GET /stream` 实时推送该链路的进度与 Hover 异常摘要（`workflow_healthy=true`、`unit="model"`、`human_reason="模型额度耗尽"`）。
  2. 请求 `GET /tasks/{id}/nodes/{node_run_id}/diagnostics` 返回完整四单元状态、`arch_layer`、`code_location`、`human_reason` 与各步白盒 `system + messages + tools`；注入 `sensitive_values` 的模拟密钥在返回体中被严格遮盖。

---

### V1-03：全景观测台前端直接替换升级（L1 全景 → Hover → L2 链路 → L3/L4 穿透）

- **建议分支**：`task/V1-03`
- **前置依赖**：`V1-02`（Issue #29 合入 `main` 后解锁）
- **职责**：前端观测面（`frontend`）
- **改动范围（写域）**：`frontend/src/`（直接替换旧单任务侧栏点选主视图与冗余旧组件/旧测试，不留新旧双轨死代码）、`docs/specs/observatory-ui.md`。
- **外部契约**（不可擅改）：
  1. **彻底替换旧主界面**：删除旧版“左侧按 `task_id` 列表点选、右侧单任务视图”的冗余旧组件与死代码，不做新旧双模式切换，全应用统一为四级全景下钻交互。
  2. **L1 全景观测面（默认首屏）**：直接以 Topic 主题链路为维度并发展示正在运行/近期完成的任务链与节点级进度条，清晰呈现各链路所属 Agent 主题，异常节点在进度条上醒目提醒。
  3. **Hover 悬停预判**：鼠标移至进度条上的报错节点时，无需点击跳转即浮层显示：所属 Topic、节点名、异常摘要（如「模型响应超时 / 模型额度耗尽」）及影响面判定（工作流正常、同伴任务正常推进）。
  4. **L2 主题链路详情**：点击任务链或报错节点进入该任务所属主题的完整 DAG 链路视图，清晰标出已完成上游节点、中途当前进度处的标红异常节点及下游受阻节点，顶部明确区分「工作流程序正常运行」与「单节点 Agent 异常」（支持返回 L1 全景面，并对运行中任务提供取消操作）。
  5. **L3/L4 组装单元与根因穿透面板**：点击报错（或任意已执行）节点，对接 `GET /tasks/{id}/nodes/{node_run_id}/diagnostics` 渲染：
     - **L3 四组装单元拆解**：清晰展示 `Prompt`、`Tools`、`Middleware`、`Model` 四单元状态，直指故障单元（如 `Model` 异常）；
     - **L4 多层架构与代码根因**：显示异常在多层架构中的精确位置 `arch_layer`、`queue_ns` vs `execution_ns` 耗时对比、精确程序段标识 `code_location` 与可读根因 `human_reason`（如明确指出「模型额度耗尽」）；
     - **白盒上下文透视**：支持按步展开查看脱敏后的完整 `system prompt`、`messages`、`tools` 与细粒度工具错误反馈。
  6. 保持 `frontend/` 零 `.py` 文件、Bearer 令牌仅存页面内存及 `task_service/static_ui.py` 静态托管兼容。
- **验收例**：
  1. `npm --prefix frontend run typecheck`、`npm --prefix frontend run test`、`npm --prefix frontend run build` 全部通过，且源码中无未被引用的旧版死组件残留。
  2. 单测覆盖完整 4 级下钻链路（L1 多 Topic 并发进度 → Hover 浮层断言 → 点击进入 L2 主题 DAG 与工作流健康标识 → 点开节点渲染 L3 四单元、`Model` 标红、L4 `arch_layer` + `code_location` + `模型额度耗尽` 及白盒上下文展开）。

---

### V1-04：外部 Agent Harness（`pi`）多轮工作台协议对接

- **建议分支**：`task/V1-04`
- **前置依赖**：`V1-02`（Issue #29 合入 `main` 后解锁，与 `V1-03` 写域隔离可并行）
- **职责**：服务接入契约（`task_service`）与外部 `pi` Extension 桥接层、使用文档（`docs/specs/`）
- **改动范围（写域）**：`task_service/__main__.py`（扩展 `POST /tasks` 支持多轮会话上下文与工作区绑定）、`integrations/pi/`（轻量 TypeScript `pi` Extension 及测试，**严禁包含任何 `.py` 文件**，并在 `docs/architecture/documentation-map.json` 登记映射至 `docs/specs/agent-workflow-usage.md`）、服务集成单测、`docs/specs/deployment.md`、`docs/specs/agent-workflow-usage.md`。
- **外部契约**（不可擅改）：
  1. `task_service` 的 `POST /tasks` 支持携带多轮会话上下文（如 `history`）与本机已存在隔离工作区目录绑定（单机 Bearer Token 鉴权下校验目录存在并规范化路径），使多轮对话在同一隔离工作区连续推进。
  2. 在 `integrations/pi/` 提供基于 `pi` Extension 机制的轻量桥接扩展（绝不自建独立 Web 聊天前端）：支持查询 `GET /topics` 选择/锁定当前会话的 Topic 主题，把用户每轮输入、多轮上下文及当前会话工作区提交至 `POST /tasks`，流式消费 `GET /tasks/{id}/stream` 将阶段进展与最终回复输出到 `pi` 对话窗口，并在用户中断时调用 `POST /tasks/{id}/cancel`；全程对用户隐藏后台 `task_id`。
  3. 仅面向单人本机（`127.0.0.1` + Bearer Token）设计，不引入多用户/多租户体系，不反向修改 `workflow_runtime/`。
- **验收例**：
  1. 后端集成测试验证：模拟 `pi` Extension 连续两轮携带同一隔离工作区与首轮历史上下文调用 `POST /tasks` + `GET /tasks/{id}/stream`，第 2 轮可读取第 1 轮在工作区生成的文件与对话上下文，且全景观测流 `GET /stream` 实时收到两次执行的链路进度。
  2. `integrations/pi/` 内无 `.py` 文件，扩展自身测试/类型检查、后端全量 `pytest`、`check_doc_sync.py` 与 `check_knowledge.py` 全部通过。

---

## 4.1 V1 续篇任务（`V1-05`～`V1-08`，基于真机联调反馈锁定）

> **适用基准**：`4491184`（`main`，`V1-01`～`V1-04` 均已合入），登记日期 2026-12-08。
>
> **执行者硬性约束（防防御性编程与越界探索）**：
> - 本批任务（`V1-05`～`V1-08`）契约、写域、错误码与依赖授权已由开发者全部拍板锁定。执行者**严禁**添加未声明的向后兼容开关、静默回退逻辑、自动探测/降级重试或探索性重构；遇到缺失配置或非法输入一律按约定错误码显式拒绝。
> - **明确非目标（本批严禁擅自实现）**：不打通运行中途插话纠偏（Steering），不打通多轮上下文自动压缩（Compaction），不自建 Web 聊天输入组件，不修改 SQLite `PRAGMA user_version = 1`。
> - **明确依赖授权**：仅授权 `V1-08` 在前端新增 `@xterm/xterm` + `@xterm/addon-fit`、在后端新增 Windows PTY 依赖 `pywinpty`（写入 `pyproject.toml` 与 `constraints.txt`，POSIX 使用标准库 `pty`）；其余任务严禁新增第三方依赖。

### V1-05：模型网络与代理纯配置驱动（Issue #41）

- **建议分支**：`task/V1-05`
- **前置依赖**：无（与 `V1-06` 写域隔离，可并行）
- **职责**：组装 Agent（`agent_factory`）
- **改动范围（写域）**：`agent_factory/_loading.py`（模型客户端构造）、`tests/test_component_loading.py`（或新增模型代理契约单测）、`docs/specs/agent-contract.md`、`docs/specs/deployment.md`。严禁修改 `workflow_runtime/`、`task_service/`、`frontend/`。
- **外部契约**（不可擅改）：
  1. 构造支持 `http_client` / `http_async_client` 参数的 `BaseChatModel`（如 `langchain_openai:ChatOpenAI`）时，若配置未显式注入自定义客户端，工厂必须固定构造并注入 `httpx.Client(trust_env=False, ...)` 与 `httpx.AsyncClient(trust_env=False, ...)`。
  2. Agent `[model]` 配置了代理（`openai_proxy`）时，仅使用该代理并透传到自建 `httpx` 客户端；未配置代理时严格直连本机网络，**彻底忽略进程环境变量 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY`**。
  3. 禁止静默回退环境变量代理、禁止自动探测本地端口、禁止新增第三方依赖。
- **验收例**：
  1. 单测在进程环境注入 `HTTP_PROXY=http://127.0.0.1:7897` 与 `HTTPS_PROXY=http://127.0.0.1:7897`：未配 `openai_proxy` 的 Agent 构造出的同步/异步 `httpx` 客户端均为 `trust_env=False` 且无任何代理挂载；配置了 `openai_proxy="http://127.0.0.1:11081"` 的 Agent 仅挂载 `11081` 代理，不被 `7897` 覆盖。

### V1-06：剥离 Agent 与 Topic 自动注册及声明式主题编排（Issue #42）

- **建议分支**：`task/V1-06`
- **前置依赖**：无（与 `V1-05` 写域隔离，可并行）
- **职责**：服务配置注册与编排入口（`task_service`）、声明式主题配置（`config/topics/`）、前端空态提示（`frontend`）
- **改动范围（写域）**：`task_service/__main__.py`、`task_service/registry.py`、`task_service/reload_boundary.py`、`task_service/routing.py`、`config/topics/`（新增多节点样例 Topic）、相关后端服务/部署/路由/拓扑测试、`frontend/src/components/Panorama.tsx`（空 Topic 明确提示）及对应前端单测、`docs/specs/deployment.md`、`docs/specs/agent-workflow-usage.md`、`docs/specs/observatory-ui.md`。严禁修改 `workflow_runtime/` 既有 DAG 编译内核或 SQLite schema。
- **外部契约**（不可擅改）：
  1. **彻底删除隐式单 Agent → Topic 包装**：删除 `task_service/__main__.py` 的 `agent_topic()` 与自动将 `snapshot.names` 注册为 Topic 的逻辑；**严禁保留兼容开关或隐式回退**。`GET /agents` 返回已发现 Agent 列表；`GET /topics` 仅返回显式注册的 Topic（来自 `config_dir/topics/*.toml` 与 `workflow_modules`）。
  2. **声明式 `config_dir/topics/<topic>.toml` 强校验契约**：
     - 显式声明：`topic`（默认同文件名，非空）、`input_fields`（如 `text = "str"`、`history = "list"`）、`result_node`、`[[nodes]]`（`key`、`agent`、`input_bindings`、`output_fields`、`prompt_template`）与 `[[edges]]`（`source`、`target`）。
     - 缺失必填字段、节点引用未知 Agent、重复节点/主题名、或图编译失败时，启动与 `POST /admin/reload` 直接拒绝并保留旧快照；**禁止自动猜默认值、禁止隐式补边**。
     - 与 `workflow_modules` 并列加载，均支持 `POST /admin/reload` 原子热重载。
  3. **空主题态**：当 `config_dir/topics/` 与 `workflow_modules` 均无任何 Topic 时，允许服务正常启动，`GET /topics` 返回 `{"topics": [], "default_topic": null, ...}`，`POST /tasks` 返回 HTTP 400 `NO_TOPICS_CONFIGURED`；前端 L1 明确提示“当前尚未配置 Topic 主题”，不再把单 Agent 渲染成主题链路。
  4. **路由与默认主题**：`service.toml` 的 `default_topic`（显式指定已注册 Topic，不再隐式回退为 `default_agent`）用于无规则命中时的默认路由；仓库 `config/topics/` 提供至少 1 个可直接运行与热重载的多节点样例 Topic。
- **验收例**：
  1. 仅配置 `config/agents/` 而无任何 Topic 时，服务正常启动，`GET /agents` 列出 Agent，`GET /topics` 为空，`POST /tasks` 返回 400 `NO_TOPICS_CONFIGURED`，前端渲染明确空态提示。
  2. 新增/修改 `config/topics/<topic>.toml` 后调用 `POST /admin/reload`，无需重启即可在 `GET /topics`、`GET /topics/{topic}/graph` 看到完整多节点 DAG 并成功执行多节点任务；坏 TOML 主题配置触发 `RELOAD_REJECTED` 且保留旧快照。

### V1-07：按 Session 聚合多轮会话链路（Issue #43）

- **建议分支**：`task/V1-07`
- **前置依赖**：`V1-06`（Issue #42 合入 `main` 后自动解锁）
- **职责**：服务接入与全景流投影（`task_service`）、`pi` 桥接扩展（`integrations/pi/`）、全景观测台 L1（`frontend`）
- **改动范围（写域）**：`task_service/__main__.py`、`task_service/observability.py`、`integrations/pi/index.ts`、`integrations/pi/client.ts`、`frontend/src/api/types.ts`、`frontend/src/model/overview.ts`、`frontend/src/components/Panorama.tsx`、对应前后端及 `pi` 测试、`docs/specs/deployment.md`、`docs/specs/observatory-ui.md`、`docs/specs/agent-workflow-usage.md`。严禁修改 SQLite `PRAGMA user_version = 1` 或新增数据库表。
- **外部契约**（不可擅改）：
  1. `POST /tasks` 新增可选字符串字段 `session_id`：必须为非空、无空白与控制字符的可打印 ASCII 标识符（长度上限 128）；非法值返回 HTTP 400 `INVALID_SESSION_ID`，不受理任务。
  2. `session_id` 通过既有事件/记录机制持久化（如记录于 `task.accepted` 事件负载并在只读查询中投影），**不新增 SQLite 表、不升级 `user_version`**；重启后查询与全景快照仍保留 `session_id`。
  3. `integrations/pi/index.ts` 自动读取当前会话稳定 ID 并作为 `session_id` 随每轮 `POST /tasks` 透传（用户无感、零手动配置；不暴露后台 `task_id`）。
  4. `GET /stream`、`GET /status` 的任务摘要附带 `session_id`（未传时为 `null`）；前端 L1 `Panorama` 按 `(topic, session_id)` 将同一会话的多轮任务聚合为**单条会话链路**（展示轮次序号与最新/各轮节点进度，无 `session_id` 的独立请求按 `task_id` 兜底成链），报错节点仍支持 Hover 预判与点击下钻 L2→L4。
- **验收例**：
  1. 后端与 `pi` 集成测试：同一 `pi` 会话连续提交 2 轮任务，携带相同 `session_id` 生成 2 个不同 `task_id`，全景流 `GET /stream` 均携带同一 `session_id`，服务重启后 `GET /status` 仍保留该关联。
  2. 前端单测：同一 `(topic, session_id)` 下的多轮任务在 L1 聚合渲染为 1 条会话链路（而非多条独立链路），不同 `session_id` 展示为多条并发链路，点击具体轮次节点可正常进入 L2 DAG 与 L3/L4 诊断面板。

### V1-08：观测台并行第二页——零配置内嵌 `pi` 终端工作台（Issue #44）

- **建议分支**：`task/V1-08`
- **前置依赖**：`V1-07`（Issue #43 合入 `main` 后自动解锁）
- **职责**：本机受控 PTY 托管（`task_service`）、前端双页工作台（`frontend`）
- **改动范围（写域）**：`task_service/terminal.py`（新增，须登记 `docs/architecture/documentation-map.json`）、`task_service/__main__.py`、`pyproject.toml`、`constraints.txt`（仅授权新增 Windows PTY 依赖 `pywinpty`）、`frontend/package.json`、`frontend/package-lock.json`（仅授权新增 `@xterm/xterm`、`@xterm/addon-fit`）、`frontend/src/App.tsx`、`frontend/src/components/TerminalWorkbench.tsx`（新增）及对应前后端测试、`docs/specs/observatory-ui.md`、`docs/specs/deployment.md`、`docs/specs/agent-workflow-usage.md`。严禁修改 `workflow_runtime/`、`import-layers.toml` 或 SQLite schema。
- **外部契约**（不可擅改）：
  1. **本机受控 PTY 安全契约**：
     - 仅限 `127.0.0.1` 单机使用；新增 `POST /terminal/sessions`（Bearer 鉴权）创建隔离工作区并返回短期一次性 WebSocket 票据与终端会话标识，再经 `GET /ws/terminal/{id}`（携带一次性票据，**严禁把 `TASK_API_TOKEN` 放进 URL 查询串或日志**）升级 WebSocket。
     - 后端仅允许派生固定受控的 `pi -e <integrations/pi/index.ts>` 子进程，自动注入 `TASK_SERVICE_URL=http://127.0.0.1:<port>`、`TASK_API_TOKEN=<本机令牌>` 与隔离工作区 `cwd`；**严禁接收前端传入的任意可执行命令、额外参数或环境变量**。
     - 支持 JSON 控制帧调整终端尺寸（`resize`）、断线重连/空闲回收以及宿主关闭时终止全部托管子进程。
  2. **前端并行双页交互**：
     - 观测台顶部提供 **「全景观测」** 与 **「工作台终端」** 双页切换；切换页面时保持终端 DOM/WebSocket 连接存活不销毁。
     - 工作台终端页支持「新建终端会话」（自动分配隔离工作区，零手动配置），页内用 `xterm.js` 直接交互操作 `pi`（`/topic` 选主题并对话）；切回「全景观测」页即可看到该终端对应的单条 Session 链路实时推进。
     - **禁止自建聊天输入框或消息气泡组件**，完全复用内嵌 `pi` 终端。
- **验收例**：
  1. 后端契约测试（可用可配置/桩命令在测试中替代真实 `pi` 二进制）：验证 Bearer 换票据、无票据/重放票据拒绝、拒绝非法命令注入、PTY 输入输出回显、`resize` 生效及宿主关闭自动清理子进程。
  2. 前端单测与构建：`npm --prefix frontend run typecheck`、`test`、`build` 全绿；验证双页切换不销毁终端连接、新建终端走票据建连且 URL 不含 `TASK_API_TOKEN`。

---

## 5. 交付门禁

每个任务交付前须在独立分支实际执行门禁，并将完整执行回执写入 PR 正文（附 `Closes #<Issue号>`）：

```powershell
python -m pytest -q
python scripts/check_doc_sync.py --base main
python scripts/check_knowledge.py check
```

涉及 `frontend/` 的任务（`V1-03`）须额外执行：

```powershell
npm --prefix frontend run typecheck
npm --prefix frontend run test
npm --prefix frontend run build
```

完成语义复核后执行 `python scripts/check_knowledge.py record --note "<任务编号>: <核对内容与实际结果>"`，确认 `check_knowledge.py check --require-git` 通过后再提交。详细执行回执统一写入 **PR 正文**，不再追加至本方案文件末尾。
