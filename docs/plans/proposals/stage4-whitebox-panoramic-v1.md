# 阶段四执行方案：白盒步进底座、四级全景观测与外部 Harness 对接（V1 单人成品版）

**适用基准**：`52e05c2`（`main`），登记日期 2026-12-08。

本专题按[变更方案模板](TEMPLATE.md)编写，依据已锁定的[成品场景与自研边界](../../domains/product-scenarios.md)，面向**单人使用的 V1 成品形态**：
1. 剥离 LangChain `create_agent` 黑盒循环，以显式白盒步进引擎（`Step Engine`）与标准原子调度单元（`WorkItem`）重构最小 Agent 执行边界，为未来下沉 C++ 无锁高并发调度底座预留零耦合切口；
2. 建立「L1 全景观测 → Hover 悬停摘要 → L2 主题链路隔离 → L3 Agent 组装单元拆解 → L4 多层架构与精确代码段根因 + 白盒上下文」的四级 X 光观测与排障体验；
3. 复用成熟开源 Agent Harness（如 `pi`）承担多轮对话与工作区隔离，不自建重复的聊天外壳，且 V1 不引入多用户/多租户体系。

---

## 1. 目标与非目标

- **目标**：
  - **白盒步进与调度解耦（`V1-01`）**：保留 `config/agents/` 自由注册多种 Agent 的能力，以显式 `Step Engine` 与 `WorkItem`（`ModelWorkItem` / `ToolWorkItem`）取代对黑盒 `create_agent` 循环的强绑定；每步白盒记录完整模型上下文与细粒度工具错误反馈，异常精确定位至组装单元、架构层、代码段与人话根因。
  - **四级 X 光观测聚合契约（`V1-02`）**：扩展只读观测与全局流契约，支撑按 Topic 链路聚合的并发进度与节点异常摘要，并提供单节点四单元（`prompt` / `tools` / `middleware` / `model`）诊断、排队/执行耗时、架构层坐标、代码段标识、人话错误说明及白盒上下文快照查询。
  - **全景观测台升级（`V1-03`）**：将 `frontend/` 从单 `task_id` 列表排障器升级为多 Topic 并发全景观测面，实现 L1 全景进度流 → Hover 悬停预判 → L2 主题链路视图 → L3/L4 组装单元与代码段根因穿透（先落实信息架构与交互，美术视觉另行定稿）。
  - **外部 Harness 协议对接（`V1-04`）**：通过轻量适配层/扩展把外部 Harness（如 `pi`）的多轮会话与隔离工作区接入本机 `task_service`，用户在 Harness 中选 Topic 发起对话即可在全景观测面实时观测。
- **非目标**：
  - V1 **不做**多用户、账号登录、RBAC 或多租户隔离/配额（仅服务单人本机使用）。
  - V1 **不自建**完整聊天窗口、会话树分叉或工作区文件编辑器（交由外部 Harness 复用）。
  - V1 **不直接实现** C++ 无锁调度器本体（由 `V1-01` 锁定 `WorkItem` 调度接口、先以 Python 调度器落地，为后续无感切换 C++ 底座铺路）。
  - V1 **不锁定**最终美术风格与动效方案（交互与信息层级先行）。

---

## 2. 架构约束与越界停止条件

- **分层与依赖**：遵守[分层清单](../../architecture/import-layers.toml)与[任务运行架构](../../architecture/task-runtime.md)。
- **文档映射**：修改 `agent_factory/*`、`workflow_runtime/*`、`task_service/*`、`frontend/*` 须按[文档映射](../../architecture/documentation-map.json)同步复核对应规范，新增或拆分文件须维护映射归属。
- **ADR 要求**：`V1-01` 改变最小 Agent 执行单元与 `create_agent` 边界，须在实施前/实施中配套新增 ADR 记录架构取舍与替代关系。
- **安全与脱敏边界**：白盒上下文仅面向单机受鉴权观测接口开放，默认对配置声明的 `sensitive_values`（密钥、Bearer Token）执行脱敏，绝不将密钥写入 SQLite 或前端存储。
- **越界停止条件**（实施中遇到以下情况必须暂停并请开发者决策，不得自行改动）：
  - 需要新增顶层 Python 生产包或新增跨层导入方向（须先拍板并更新 `import-layers.toml`）。
  - 需要新增第三方依赖或修改 `constraints.txt` / `pyproject.toml`。
  - 需要升级 SQLite `PRAGMA user_version` 或破坏既有只读任务查询与端到端门禁兼容性。
  - 外部 Harness（`pi`）对接要求反向侵入 `workflow_runtime/` 核心层。

---

## 3. 任务拆解与验收契约

### V1-01：白盒 Step Engine 与 WorkItem 调度契约（解耦 `create_agent`）

- **建议分支**：`task/V1-01`
- **前置依赖**：无
- **职责**：组装 Agent（`agent_factory`）、运行工作流与资源调度（`workflow_runtime`）、架构决策（ADR）
- **改动范围（写域）**：`agent_factory/`、`workflow_runtime/`（步进引擎、标准 `WorkItem` 调度接口、结构化四维异常诊断与白盒上下文采集）、对应单测与端到端门禁、`docs/architecture/adr/`、`docs/architecture/task-runtime.md`、`docs/specs/agent-contract.md`、`docs/specs/task-execution.md`、`docs/specs/event-query.md`。
- **外部契约**（不可擅改）：
  1. 保留 `config/agents/<name>/config.toml` + `SOUL.md` 自由注册多种 Agent 的配置契约与既有 `WorkflowDefinition` 显式输入/输出绑定契约。
  2. 显式步进执行器将每次模型调用与工具调用抽象为标准 `WorkItem`（至少包含 `kind=model|tool`、`context(task_id, node_run_id, step_index)`、取消/预算守卫与结构化返回），由统一调度接口执行（V1 为 Python 实现，不暴露 LangChain 内部 `Runnable` 类型给调度器）。
  3. 每步白盒记录发给模型的上下文快照（脱敏后的 `system`、`messages`、`tools` 声明）以及工具的细粒度结构化错误反馈，支持按 `(task_id, node_run_id, step_index)` 检索。
  4. 节点异常产出结构化四维诊断元数据：
     - `unit`：`prompt` | `tools` | `middleware` | `model`
     - `arch_layer`：故障所处架构层路径（如 `step_engine -> io_scheduler -> llm_adapter`）
     - `code_location`：稳定的程序段标识（模块/符号定位，不含敏感入参）
     - `human_reason`：可读根因说明（覆盖典型场景如 `HTTP 429 insufficient_quota` → 模型额度耗尽、超时、参数校验失败等）与上游脱敏摘要。
- **验收例**：
  1. 既有全量 `pytest` 与端到端门禁 `tests/workflows/test_11_verify_workflows_end_to_end.py` 全部通过。
  2. 模拟模型返回 `429 insufficient_quota` / 响应超时：工作流宿主与其他并发任务不受影响，故障节点的诊断记录准确标明 `unit="model"`、完整 `arch_layer`、`code_location` 与人话根因「模型额度耗尽 / 模型响应超时」，且能读取该步完整的白盒输入上下文。
  3. 模拟工具参数错误后自我纠正：第 1 步记录细粒度工具错误反馈，第 2 步白盒上下文中可见该错误反馈且最终节点成功。

---

### V1-02：四级 X 光诊断与全景观测聚合接口

- **建议分支**：`task/V1-02`
- **前置依赖**：`V1-01`
- **职责**：服务宿主与观测接口（`task_service`）
- **改动范围（写域）**：`task_service/observability.py`、`task_service/topology.py`、`task_service/__main__.py`、对应契约测试、`docs/specs/deployment.md`、`docs/specs/observatory-ui.md`。
- **外部契约**（不可擅改）：
  1. 向后兼容既有 `GET /status`、`GET /tasks`、`GET /stream`、`GET /topics/{topic}/graph` 与 Bearer 鉴权。
  2. 全景摘要流（`GET /stream` 及对应快照接口）补充各运行中 Topic 链路的并发进度与节点级异常摘要（含 `workflow_healthy` 标识、报错 `node_key`、Hover 所需的一句话摘要与影响面说明），使前端无需遍历 `task_id` 即可渲染 L1 全景与 Hover 提示。
  3. 新增节点深度诊断只读接口（例如 `GET /tasks/{id}/nodes/{node_run_id}/diagnostics`），返回：
     - Agent 四组装单元状态（`prompt` / `tools` / `middleware` / `model`）；
     - 调度排队耗时（`queue_ns`）与外部/本地执行耗时（`execution_ns`）；
     - 架构层调用路径（`arch_layer`）、精确程序段（`code_location`）、人话根因（`human_reason`）；
     - 可按步展开的脱敏白盒上下文与细粒度工具错误反馈列表。
- **验收例**：
  1. 多 Topic 并发运行且其中一条链路出现模型异常时，`GET /stream` 实时推送全景进度与节点异常摘要，明确标识工作流健康、单节点故障。
  2. 调用节点深度诊断接口可一次性取回四单元状态、架构层坐标、精确代码段、人话根因与脱敏白盒上下文，且不包含任何 `sensitive_values`。

---

### V1-03：全景观测台前端升级（L1 全景 → Hover → L2 链路 → L3/L4 穿透）

- **建议分支**：`task/V1-03`
- **前置依赖**：`V1-02`
- **职责**：前端观测面（`frontend`）
- **改动范围（写域）**：`frontend/src/`、前端单测、`docs/specs/observatory-ui.md`。
- **外部契约**（不可擅改）：
  1. **L1 全景观测面**（默认首屏）：不再要求按 `task_id` 搜索，直接以 Topic 链路为维度并发展示运行中的任务链与实时进度条，异常节点在进度条上醒目提醒。
  2. **Hover 悬停预判**：鼠标悬停于报错节点，浮层展示所属主题、节点名、异常摘要（如「模型响应超时 / 额度耗尽」）及影响范围（工作流正常 vs 单节点受阻）。
  3. **L2 主题链路详情**：点击进入后展示完整主题 DAG 链路、当前进度中断点与下游受阻节点，顶部明确区分「工作流程序正常运行」与「单节点 Agent 异常」。
  4. **L3/L4 组装单元与根因穿透面板**：点击标红节点，拆解展示 `Prompt / Tools / Middleware / Model` 四单元状态；展开异常单元后呈现多层架构定位路径、精确程序段标识、人话错误原因，以及可展开查看的白盒模型上下文与工具错误反馈时间轴。
  5. 保持静态托管兼容（`task_service/static_ui.py`），不引入前端密钥持久化。
- **验收例**：
  1. `npm --prefix frontend run typecheck`、`npm --prefix frontend run test`、`npm --prefix frontend run build` 全部通过。
  2. 通过内置模拟数据或联调服务验证完整 4 级交互路径：L1 多链路并发进度 → Hover 异常摘要 → 点击进 L2 主题链路 → 穿透 L3 四单元与 L4 架构层/代码段/人话根因及白盒上下文。

---

### V1-04：外部 Agent Harness（`pi`）多轮工作台协议对接

- **建议分支**：`task/V1-04`
- **前置依赖**：`V1-02`（可与 `V1-03` 并行实施）
- **职责**：服务接入边界（`task_service` 或独立轻量适配脚本/扩展）、使用文档（`docs/specs/`）
- **改动范围（写域）**：`task_service/`（若需补齐单人多轮上下文/工作区传参契约）、独立轻量 Harness 适配层或扩展目录（不侵入 `workflow_runtime/`）、对应集成测试、`docs/specs/deployment.md`、`docs/specs/agent-workflow-usage.md`。
- **外部契约**（不可擅改）：
  1. 允许外部 Harness（以 `pi` 为锚点）通过 HTTP/SSE 列出可用 Topic、携带会话上下文与隔离工作区路径提交任务、流式接收执行进度与最终输出，并支持取消。
  2. 终端用户在 `pi` 中仅需选择 Topic 并进行多轮对话，不暴露后台 `task_id`；每次提交在全景观测面（`V1-03`）自动实时可见。
  3. 仅支持单人本机接入，不引入多租户鉴权或复杂账户系统。
- **验收例**：
  1. 通过适配层模拟/实跑 `pi` 多轮对话向 `task_service` 提交多主题任务：返回流式结果且保留隔离工作区，同时全景观测面实时呈现该链路进度与诊断信息。

---

## 4. 交付门禁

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
