# 阶段一执行方案：生产服务层升级（多 Agent、热重载、路由、观测与执行保护）

**适用基准**：`dc66ba1`（`main`），登记日期 2026-12-07。

本专题按[变更方案模板](../proposals/TEMPLATE.md)编写，将阶段一拆分为 **4 个可独立验收的任务（`SRV-01` ~ `SRV-04`）**。`SRV-01` 合入 `main` 后，`SRV-02`（`task/SRV-02`）与 `SRV-03`（`task/SRV-03`）写域互补，可同时标为 `待开始` 从 `main` 切出独立分支并行实施；`SRV-04`（`task/SRV-04`）依赖 `SRV-03`。

---

## 1. 交付约定与越界红线

- **交付方式**：遵循[方案文档与并行交付规范](../README.md#方案文档与并行交付规范)，每项任务单独交付、单独验证并合入 `main`。
- **越界停止条件**（遇到以下情况必须暂停并请开发者拍板，不得自行改动）：
- 需要修改 [分层清单](../../architecture/import-layers.toml) 新增跨层导入方向或新增顶层生产包。
- 需要新增第三方依赖或修改 `constraints.txt` / `pyproject.toml`。
- 需要升级 SQLite `PRAGMA user_version` 或破坏现有只读查询兼容性。
- 需要破坏既有 HTTP 契约（如 `GET /health`、带 Bearer 令牌的 `POST /tasks` 传 `{"text": "..."}`、`GET /tasks/{id}` 的既有字段与状态码）。
- `SRV-04` 开始前，若“取消终态”与“Token 预算熔断策略”尚未经开发者确认，须先确认再编码。

---

## 2. 总体架构约束

- **依赖方向**：保持 [import-layers.toml](../../architecture/import-layers.toml) 不变：`installer (deploy)` → `service (task_service)` → `runtime (workflow_runtime)` / `assembly (agent_factory)`；`runtime` 与 `assembly` 均不得反向导入 `service`。
- **文档映射**：修改 `task_service/*` 或 `deploy/*` 须同步复核 [deployment.md](../../specs/deployment.md)；修改 `workflow_runtime/*` 须按 [documentation-map.json](../../architecture/documentation-map.json) 复核 [task-execution.md](../../specs/task-execution.md)、[event-query.md](../../specs/event-query.md) 或 [resource-limits.md](../../specs/resource-limits.md)。拆分新文件时须登记归属并用 `python scripts/check_doc_sync.py --source <新路径> --expect-doc <规范>` 验收。
- **兼容性**：默认单 Agent 启动方式（`python deploy/start.py` 与旧版 `service.toml`）必须继续无缝可用。

---

## 3. 子任务拆解与验收契约

### SRV-01：多 Agent 动态注册与配置热重载边界

- **依赖**：无
- **职责**：发布与 CI（主责：`task_service`）、运行工作流（`workflow_runtime`）、组装 Agent（`agent_factory`）
- **目标与非目标**：消除服务启动写死单个 Agent 的限制，支持运行时动态发现与热重载 Agent 配置，并明确热重载与重启生效的配置边界。本次不含路由规则分发（见 `SRV-02`）与 SSE 推流（见 `SRV-03`）。
- **外部契约**：
  1. **动态主题注册**：
     - `WorkflowRuntime` 新增线程/协程安全的主题集合刷新入口（如 `sync_topics(...)` 或 `replace_topics(...)`），仅影响新提交任务，**不中断已受理或运行中的任务**；新主题注册前先完成图编译与 Agent 配置校验，校验失败时抛出异常且保持旧注册表不变。
     - `task_service` 启动时从 `config_dir` 通过 `AgentFactory.list_agents()` 发现全部可用 Agent（兼容旧 `service.toml` 的 `agent` 字段作为默认 Agent；若未配置 `default_agent`，则沿用 `agent` 字段）。
  2. **显式热重载边界模块**（参考 `reload_boundary` 模式，置于 `task_service` 内）：
     - **热重载生效（Per-run / Reloadable）**：`config_dir/agents/<name>/config.toml`、`SOUL.md`、引用的 `SKILL.md`、新增/移除 Agent 目录、路由规则配置（为 `SRV-02` 预留）。
     - **仅启动期生效（Startup-only）**：`port`、`state_dir`、`config_dir`、`io_active_limit`、`io_queue_limit`、写宿主锁、SQLite 路径。
     - 提供 `STARTUP_ONLY_SETTINGS` 注册表及对应单元测试，防止后续新增配置项漏标边界。
  3. **管理与查询端点**（均需 Bearer 鉴权）：
     - `GET /agents`：返回当前生效的 Agent 列表及能力摘要（来自 `AgentFactory.describe()`，不含敏感密钥）。
     - `GET /topics`：返回当前已注册主题列表及默认主题。
     - `POST /admin/reload`：重新扫描 `config_dir` 并校验所有 Agent 定义与（可选）配置更新；成功时原子切换新快照并返回 `{reloaded: true, agents: [...], reload_at, revision}`；若新配置有错，返回 HTTP 400/422 且**保留上一版可用快照**，并在响应中返回安全的错误摘要（不泄露密钥）。
- **改动范围**：`workflow_runtime/runtime.py`、`task_service/`（可拆分子模块，需在 `documentation-map.json` 覆盖下）、`tests/test_deployment.py` 及新增回归测试、`docs/specs/deployment.md`、`docs/specs/task-execution.md`。
- **验收例**：
  1. 启动服务时存在 `shipping`、`general` 两个 Agent，`GET /agents` 返回两者。
  2. 服务运行期间在 `config_dir/agents/` 新增一个合法 Agent，调用 `POST /admin/reload` 后无需重启即可在 `GET /agents` 看到并受理任务。
  3. 故意写入损坏的 `config.toml` 后调用 `POST /admin/reload`，接口报错且旧 Agent 仍可正常受理和执行任务。
  4. 修改 `service.toml` 中的 `port`（startup-only 字段）并重载时，明确提示该项需重启生效且不破坏当前进程状态。

#### SRV-01 执行回执（2026-12-07）

适用工作区：`feat/stage1-service-upgrade`，接手基准 `7762b23`；实现、规范与审核快照同提交保存，等待独立复核。

| 原约定 | 交付与验证 |
| --- | --- |
| 动态注册及在途隔离 | `WorkflowRuntime.sync_topics` 全量校验后加锁替换；跨线程刷新、重复主题／坏图／缺失 Agent 回退及受理中旧任务完成均通过 |
| 发现与完整配置热重载 | 服务发现全部 Agent，复制 config.toml、SOUL、引用技能和 defaults；新增 Agent 切为默认后直接执行，移除原 Agent 后已受理任务仍使用原模型参数、提示词和技能 |
| 管理端点与安全失败 | 三项端点鉴权、能力摘要、revision 递增及保留旧快照通过；损坏 TOML、组件、提示词、技能、缺失默认项和采集期间编辑都不替换可执行旧配置，错误不回显私密文本 |
| 启动边界与兼容 | 旧 agent 字段及 text 提交继续可用；port、目录和 I/O 设置提示需重启；原启动器常驻、重复启动和跨进程查询回归通过 |

实际验收使用项目 Python 3.12 虚拟环境：

- `python -m pip install -c constraints.txt --no-build-isolation --no-deps -e ".[production]"` 成功，`pip check` 通过。虚拟环境原缺 pip、setuptools 与 wheel，已补齐；项目依赖声明和约束未变。Windows 沙箱临时目录名称触发构建工具路径解析错误，安装时 TEMP/TMP 指向项目内 `build/tmp`。
- `python -m pytest -q --junitxml=build/srv01-contracts-final.xml`：264 项、12 个子测试通过，0 跳过，107.32 秒。JUnit 确认架构扫描和离线端到端门禁均执行。两条 Pydantic 序列化警告来自既有并发隔离测试。测试需允许本机回环连接；Windows 沙箱曾阻止 asyncio 的 socketpair，获准后执行完整门禁。
- 首轮全量 263 项通过、1 项失败，原因是部署测试临时解释器没有处理 editable 安装的 `.pth`；测试依赖桥改用 `site.addsitedir` 后全量通过。原始回执保存在本地 `build/srv01-pytest.log`，最终回执为 `build/srv01-pytest-final.log`。
- `check_doc_sync.py --base main` 与 `--base HEAD` 通过，两个服务新模块的部署规范归属断言、部署测试的任务规范归属断言均通过。事件和资源规范经内容复核后记录绑定源码指纹的理由。

验收未调用真实远端模型；成功配置副本保留到宿主排空退出，临时磁盘用量随重载次数增加。当前 HTTP 仍使用默认主题，显式／规则路由留在 SRV-02。没有新增依赖方向、顶层生产包或 SQLite schema 版本。

---

### SRV-02：服务入口路由机制（显式指定 + 可热重载规则路由）

- **依赖**：`SRV-01`
- **职责**：发布与 CI（主责：`task_service`）
- **目标与非目标**：支持客户端显式选择目标 Agent/主题，或在未显式指定时按可热重载的声明式规则自动分发请求，并记录路由依据。本次不含大模型意图分类路由。
- **外部契约**：
  1. **向后兼容的提交体**：
     - `POST /tasks` 接受 `{"text": "..."}`（兼容旧客户端）以及可选字段 `agent` / `topic`（两者不可同时冲突传入；若传入未知目标返回 HTTP 400 `UNKNOWN_TOPIC`）。
     - 响应除原有 `task_id`、`topic`、`workspace` 外，增加 `route` 对象（含 `mode`: `"explicit" | "rule" | "default"`、`rule_id`（命中规则时）及目标 `topic`）。
  2. **规则路由配置**（支持 `SRV-01` 热重载）：
     - 支持在配置目录或 `service.toml` 指定的路由文件（如 `routes.toml`）中按优先级声明规则：支持 `prefix`（前缀匹配）、`keywords`（关键词包含）、`regex`（正则匹配）指向目标 `agent`/`topic`，并校验目标存在性。
     - 无规则命中时回退至默认 Agent。
  3. **可观测性**：
     - 路由判定结果（`mode`、`rule_id`、`target`）在受理响应中返回，且可按安全脱敏规则记录到日志或任务元数据中，不泄露原始密钥。
- **改动范围**：`task_service/`、`tests/test_deployment.py` 或新增 `tests/test_service_routing.py`、`docs/specs/deployment.md`。
- **验收例**：
  1. 旧客户端只发 `{"text": "..."}`，无规则时走默认 Agent，行为与旧版完全一致。
  2. 发送 `{"text": "...", "agent": "general"}` 显式路由到 `general`。
  3. 配置前缀/关键词规则后调用 `POST /admin/reload`，不指定 `agent` 提交匹配文本时自动路由到目标 Agent，且响应 `route.mode == "rule"`。
  4. 规则指向不存在的 Agent 时，`POST /admin/reload` 拒绝加载并保留旧路由表。

---

#### SRV-02 执行回执（2026-12-07）

适用工作区：`task/SRV-02`，基准 `main` `b7b4d55`，执行代理 `/root/srv02`，独立工作树 `D:/Codex/home/worktrees/srv-02/Multi-Topic-Agent-System`。职责为服务入口选路，不修改运行库调度、数据库结构或依赖方向。

| 原约定 | 交付与验证 |
| --- | --- |
| 旧客户端与显式路由 | text-only 无规则继续走默认；agent/topic 同值可用，冲突、非法字段与未知目标返回明确 400；无效请求不创建工作区 |
| 声明式规则 | prefix、keywords 任一包含、Python regex search；高优先级先、同值按文件顺序；显式目标覆盖规则，未匹配回退默认 |
| 原子重载 | 规则和 Agent 一起校验发布；坏目标、正则、字段、重复 ID、移除引用目标、采集期间编辑及显式文件缺失均保留旧可执行快照；默认规则文件删除可回到无规则 |
| 可观测性与隔离 | 回执包含绑定受理时快照的 route；INFO 日志仅记录标识与判定结果并遮蔽已知密钥；受理暂停期间改规则并移除原 Agent，旧 route 和模型仍完成，新请求使用新规则 |

实际执行：

- 独立 Python 3.12 `.venv` 通过纯路径 `.pth` 复用现有锁定版本依赖，避免两个并行工作树修改同一 editable 安装；`python -m pip install -c constraints.txt --no-build-isolation --no-deps -e ".[production]"` 与 `pip check` 成功，`python -I` 确认服务导入本工作树。安装时 TEMP/TMP 指向 `build/tmp`，验证使用系统临时目录。
- 定向路由与既有快照/边界测试 32 项通过；全量 `python -m pytest -q --junitxml=build/srv02-contracts.xml` 通过 **287 项及 12 个子测试，0 跳过，111.10 秒**，本地日志 `build/srv02-pytest.log`。JUnit 核对架构扫描与离线端到端各执行 1 项。两条 Pydantic 警告来自既有并发隔离测试。
- `check_doc_sync.py --base main` 通过，10 个可执行文档示例通过；新增路由模块与路由测试对部署规范的单文件归属断言通过。审核实现、规范及回执后记录知识快照。

未调用真实远端模型。Python 正则规则由可信部署者维护，当前没有正则执行超时保障，已在部署规范明确。SRV-03 的观测与流接口由另一独立工作树交付；两项组合行为由主会话后续复核。没有新增第三方依赖、顶层包或 SQLite schema 版本。

---

### SRV-03：控制面观测 API 与 SSE 实时流式推送

- **依赖**：`SRV-01`（可与 `SRV-02` 独立或顺接）
- **职责**：保存与查询（`workflow_runtime`）、发布与 CI（`task_service`）
- **目标与非目标**：将运行库已有任务状态与事件证据完整暴露给 HTTP 调用方，补齐任务列表与 SSE 实时流，为阶段二 Web 工作台提供全部数据面。本次不含前端页面实现。
- **外部契约**：
  1. **只读列表查询（`workflow_runtime`）**：
     - `WorkflowReader` 新增 `list_tasks(*, status=None, topic=None, limit=50, cursor=None)`，按受理时间倒序（`accepted_at DESC, task_id DESC`）返回分页摘要（不破坏现有 `SQLite` schema 版本）。
  2. **HTTP 观测接口（`task_service`，需 Bearer 鉴权）**：
     - `GET /tasks`：支持 `status`、`topic`、`limit`（1..200）、`cursor` 查询参数，返回任务列表与下一页游标。
     - `GET /tasks/{id}/events`：直接代理 `runtime.events(task_id, view=..., after_seq=..., limit=...)`，支持 `view=program|model`、`after_seq`、`limit`。
     - `GET /tasks/{id}/stream`：SSE（`text/event-stream`）流式推送：连接建立后推送当前任务状态快照与增量事件（基于 `after_seq` 持续推送新事件及终态事件），任务进入终态（`succeeded` / `failed` / `interrupted`）后发送终止事件并正常关闭连接，支持心跳保活与客户端断开清理。
     - `GET /status`：返回服务运行概览（当前活跃任务数、已注册 Agent/Topic 数、上次重载时间与状态、I/O 限额配置）。
- **改动范围**：`workflow_runtime/sqlite_store.py`、`workflow_runtime/contracts.py`、`task_service/`、相关单测与部署/事件测试、`docs/specs/task-execution.md`、`docs/specs/event-query.md`、`docs/specs/deployment.md`。
- **验收例**：
  1. 提交多个不同主题与状态的任务，`GET /tasks?topic=...&status=...&limit=2` 正确分页且顺序稳定。
  2. `GET /tasks/{id}/events?view=program` 与 `view=model` 返回与 `WorkflowReader.events()` 一致的事件与游标；非法参数返回 400，未知任务返回 404。
  3. 订阅 `GET /tasks/{id}/stream` 在任务运行期间收到增量事件，任务完成后收到终态事件并关闭流，无悬挂协程泄漏。

#### SRV-03 执行回执（2026-12-07）

适用工作区：`task/SRV-03`，接手基准 `main` `b7b4d55`；执行代理 `/root/srv03`，独立工作树 `D:/Codex/home/worktrees/srv-03/Multi-Topic-Agent-System`。职责是保存与查询和服务发布，沿用[运行架构](../../architecture/task-runtime.md#职责与范围)的依赖方向。实现、规范、本回执与审核快照同提交保存；尚未合入 main。

| 原约定 | 交付与验证 |
| --- | --- |
| 只读任务列表 | WorkflowReader.list_tasks 返回 TaskPage/TaskSummary，按 accepted_at、task_id 倒序进行 keyset 分页；状态、历史主题筛选及游标筛选绑定通过。长中文主题使用固定长度筛选指纹，原样继续翻页成功；非法与 UTF-8 无效游标拒绝为 INVALID_PAGE |
| HTTP 列表及事件 | GET /tasks、/tasks/{id}/events 使用 Bearer 鉴权，分页结果与读取器逐字段一致；重复或非法参数 400、未知任务 404。只读测试验证未完成状态不被恢复且 SQLite user_version 仍为 1 |
| SSE 运行中与终态 | 两视图运行中收到新增事件；after_seq、Last-Event-ID 恢复及显式游标优先通过。succeeded/failed/interrupted 均先读完 510 条多页事件再发送 terminal 并关闭；model 视图以持久状态判终。JSON 代理字符在事件 payload 和终态结果中可逆保留 |
| 流生命周期与错误 | 心跳、断连清理、服务关闭取消被慢客户端阻塞的写入通过；响应头发送后的存储失败通过安全 error 帧结束，发送前仍返回 HTTP 503，不泄露底层异常 |
| 服务概览 | active_tasks 计已提交 accepted/running；注册数量、成功配置版本、最后重载尝试状态及启动 I/O 配置均正确。坏配置重载只更新失败尝试状态，保留成功版本和配置 |

实际验证使用独立 Python 3.12 虚拟环境，依赖只读复用已约束的项目环境；`-I` 导入路径确认指向本工作树。`python -m pip install -c constraints.txt --no-build-isolation --no-deps -e ".[production]"` 与 `pip check` 通过；构建时临时目录设为本树 build/tmp，测试前恢复原 TEMP/TMP。

- 最终 `python -m pytest -q --junitxml=build/srv03-contracts-delivery.xml`：**296 项、12 个子测试通过，0 跳过，109.35 秒**。日志为本地 `build/srv03-pytest-delivery.log`；JUnit 核实生产架构扫描和离线端到端各实际执行 1 项，0 失败。两条 Pydantic 序列化警告来自既有并发隔离测试。专项 31 项另行通过。
- `check_doc_sync.py --base main`、`--base HEAD` 及新服务模块、任务列表回归的承接规范断言通过；复核了部署、任务、事件、架构与领域说明。未新增依赖、顶层生产包、跨层导入方向或 SQLite 版本。
- 独立代理复核发现 SSE 代理字符编码和长中文主题游标两个边界，均先实际复现失败再修复；回归证据分别在 `build/srv03-sse-unicode-red.log` 与 `build/srv03-long-topic-red.log`，最终完整门禁包含修复。首轮安装 TEMP/TMP 误延续到测试时，22 项知识相关测试因样本位于父 Git 目录内失败，1 项启动器测试因实例目录在源码内失败；原始 23 失败、272 通过回执保存在 `build/srv03-pytest.log`，未修改测试契约规避。

验收使用本机模型替身，没有调用真实远端模型。SSE 是已提交事件的轮询流，不提供逐 Token 输出，也不等待执行终态后的可选评估；精确协议见[部署规范](../../specs/deployment.md#deploy-006-任务观测与-sse)。SRV-04 的取消终态与 Token 策略仍待开发者决定。

---

#### SRV-02 / SRV-03 集成回执（2026-12-07）

集成分支：`codex/stage1-routing-observability`，基准 `main` `b7b4d55`。两项分别由独立代理在 `task/SRV-02`（`5963ce8`）与 `task/SRV-03`（`dd64a94`）交付；主会话核对共享服务入口，保留完整的选路、原子重载、重载状态与观测注册语义，部署规范按 DEPLOY-005 / DEPLOY-006 并存。没有新增依赖、SQLite schema 版本或跨层导入方向。

- [组合 HTTP 验收](../../../tests/test_service_integration.py)在旧基线因缺少 GET /tasks 实际失败，在集成后通过。测试在受理暂停时建立 SSE，随后移除旧 Agent 并更新规则，核对旧路由回执、旧 Agent 结果与完整流式事件；再核对失败重载的状态、仍生效的新规则和被移除主题的历史查询。
- 最终项目虚拟环境 editable 安装及 `pip check` 通过。安装临时目录使用项目 `build/tmp`，测试在新的 shell 中使用系统临时目录。
- `python -m pytest -q --junitxml=build/srv02-srv03-contracts.xml`：319 项、12 个子测试通过，0 跳过，113.93 秒。日志为本地 `build/srv02-srv03-integration.log`；JUnit 确认架构扫描与离线端到端实际执行。两条 Pydantic 序列化警告来自既有并发隔离测试。
- 独立代理复核确认 Unicode SSE 与长主题游标两项缺陷已修复，最终合并没有遗漏；其余生产文件及独立测试与各自已验证工作树内容一致。文档影响检查、新文件承接归属及 143 个相对链接目标核验通过。
- 外部 `codex review` 未完成：CLI 工具遇到 Windows 进程身份错误，无法读取源码；后备的完整源码输入动作被自动审批拒绝，理由是未授权向该外部服务发送代码。本次审查证据是已明确授权的本聊天独立代理复核，不能记为 CLI 自动审查通过。

本地交付包含实现、规范、验收证据和合并后的知识快照；尚未推送或合入 main。SRV-04 保持待安排，其前置合并及两项行为决定仍未满足。

---

### SRV-04：执行保护（任务取消、超时、最大步数与 Token 预算熔断）

- **建议分支**：`task/SRV-04`
- **前置依赖**：`SRV-03`（已通过 PR #7 `d83a5db` 合入 `main`）
- **职责**：管理资源 & 运行工作流（`workflow_runtime`）、发布与 CI（`task_service`）
- **改动范围（写域）**：`workflow_runtime/`（`runtime.py`、`lifecycle.py`、`definition.py`、`sqlite_store.py`、`model_hooks.py`、`evidence.py` 等）、`task_service/`（`__main__.py`、`observability.py`、`reload_boundary.py`）、相关单元测试与回归测试、`docs/specs/task-execution.md`、`docs/specs/resource-limits.md`、`docs/specs/event-query.md`、`docs/specs/deployment.md`。
- **目标与非目标**：防止失控 Agent 死循环或无限消耗模型费用，并支持从服务端主动取消运行中的任务。本次不引入新的第三方依赖、不升级 SQLite `user_version`。
- **已确认设计决定（2026-12-07）**：
  1. **取消终态**：新增 `cancelled` 终态（`accepted | running → cancelled`）；同步更新 [task-execution.md](../../specs/task-execution.md#task-004-执行状态)、`WorkflowReader.list_tasks` 状态白名单与 `task_service/observability.py` 的 `TERMINAL_STATUSES`。`cancelled` 终态同样受“迟到回调不可覆盖已有终态”与“已发生外部副作用不自动回滚”约束，若配置了终点评估器仍按 `TASK-008` 触发。
  2. **Token 预算策略**：采集单次调用及任务累计 Token 用量写入既有事件证据；支持可选硬上限 `max_tokens`（默认 `None`/关闭），累计超限时停止继续执行并以 `status = "failed"`、`failure.code = "TOKEN_BUDGET_EXCEEDED"` 收尾。
- **外部契约**（已锁定）：
  1. **任务取消**：
     - `WorkflowRuntime.cancel(task_id) -> TaskRecord` 与 `POST /tasks/{id}/cancel`（需 Bearer 鉴权）：对 `accepted` / `running` 任务发起协作式取消并提交 `cancelled` 终态；对已处于终态（`succeeded` / `failed` / `interrupted` / `cancelled`）的任务幂等返回当前记录，不覆盖已有终态；未知任务返回 404 `TASK_NOT_FOUND`。
     - 取消后须尽快释放占用的 I/O 并发槽位与待办协程，SSE 流收到 `terminal`（`status = "cancelled"`）并正常关闭。
  2. **超时与最大步数保护**：
     - `RuntimePolicies` 支持可选 `task_timeout_seconds`（正数）、`node_timeout_seconds`（正数）、`recursion_limit`（正整数，传入 LangGraph/LangChain 执行配置）与 `max_tokens`（正整数，默认均 `None`）。
     - 超时或超步数时按明确失败码收尾（如 `TASK_TIMEOUT`、`NODE_TIMEOUT`、`RECURSION_LIMIT_EXCEEDED`），不阻塞或污染同伴任务。
     - 若在 `service.toml` 暴露对应可选配置项，须在 `task_service/reload_boundary.py` 登记边界归属并通过边界覆盖测试。
  3. **Token 用量采集与预算熔断**：
     - 模型返回 `usage_metadata`（input/output/total tokens）时，在既有事件证据中记录单次及累计用量，可通过 `GET /tasks/{id}/events` 查询。
     - 启用 `max_tokens` 且任务累计用量超过上限时，拒绝后续模型/工具推进并以 `failure.code = "TOKEN_BUDGET_EXCEEDED"` 收尾。
- **验收例**：
  1. 阻塞中的任务调用 `POST /tasks/{id}/cancel` 后快速进入 `cancelled` 终态并释放并发槽位，迟到结果不覆盖终态；对已完成/已取消任务再次调用 `cancel` 幂等返回原终态；`GET /tasks?status=cancelled` 可查询，SSE 流收到 `terminal` 后关闭。
  2. 超过 `task_timeout_seconds`、`node_timeout_seconds` 或 `recursion_limit` 的任务按约定失败码收尾，同伴任务不受影响。
  3. 模拟返回 `usage_metadata` 的模型执行后，事件证据中可查到单次与累计 Token 用量；配置 `max_tokens` 超限时以 `TOKEN_BUDGET_EXCEEDED` 终止任务。

#### SRV-04 执行回执

分支 `task/SRV-04` 从 `main` 的 `ffab989` 开发。验收使用 Windows 上的项目 Python 3.12 虚拟环境、本机 HTTP 服务与离线模型。任务状态和用量事件沿用 SQLite 版本 1。

| 方案契约 | 已验证的行为 |
| --- | --- |
| 受理和运行中取消 | Bearer 鉴权，未知任务 404，取消与重复取消均返回持久终态。状态筛选返回取消任务。已订阅 SSE 收到 cancelled 后关闭。并发取消只提交一次，评估可在请求返回后完成。拒绝取消事务时，节点和任务状态一起回滚，原任务继续完成。 |
| 资源释放和迟到结果 | 阻塞的异步模型退出后，同伴在原模型仍未放行时取得唯一槽位。排队取消腾出等待位，已启动的同步模型在线程返回前继续占用执行位。迟到的 work.finished 可查，任务和节点保持 cancelled。 |
| 时限与步数 | 任务超时、节点超时和 Agent 工具循环超步数分别写入约定的失败码，同配置下的短任务成功。四项可选设置均登记为启动时生效，HTTP 重载报告 max_tokens 需要重启。 |
| Token 计量与熔断 | 异步调用路径和同步线程路径均可按轮查询 input/output/total 与任务累计用量。跨节点计量连续，任务之间独立。恰好达到上限允许继续，超过上限的响应即使请求工具也会先熔断。用量写入失败按存储失败报告。 |

专项命令覆盖[执行保护回归](../../../tests/workflows/test_13_execution_protection.py)、[HTTP 取消与启动预算](../../../tests/test_service_observability.py)，以及[调度完成事务回滚](../../../tests/workflows/test_06_handle_io_overload.py)的四种组合，共 30 项通过。首轮全量检查发现调度存储异常丢失 work_id，导致关闭时重复报告。修复后保留调度器的原异常，仅在用量事件写入失败时阻止继续执行。两份本地回执分别为 `build/srv04-contracts.xml`（首轮）和 `build/srv04-targeted-delivery.xml`（修复后专项）。

最终使用 Python 3.12.6，按 constraints.txt 离线安装 editable 生产扩展，`pip check` 通过。`python -m pytest -q --junitxml=build/srv04-contracts-delivery.xml` 用时 131.37 秒，346 项测试和 12 个子测试通过，0 跳过。JUnit 中生产架构扫描与离线端到端各执行一次。两条 Pydantic 序列化警告来自既有并发隔离用例。`check_doc_sync.py --base main` 通过，包含 10 个可执行示例；对 protection.py 与新增测试逐文件验证了资源、事件及任务规范归属。

---

## 4. 每个子任务的统一交付门禁

Codex 完成任一子任务并准备交回复核前，必须在仓库根目录实际执行并记录结果：

```powershell
python -m pip install -c constraints.txt --no-build-isolation --no-deps -e ".[production]"
python -m pytest -q
python scripts/check_doc_sync.py --base main
python scripts/check_knowledge.py check
```

> 若修改了被映射的源码与文档，在完成语义核对后执行 `python scripts/check_knowledge.py record --note "<任务编号>: <核对内容与实际结果>"`，再确认 `check_knowledge.py check` 通过后一并提交。
