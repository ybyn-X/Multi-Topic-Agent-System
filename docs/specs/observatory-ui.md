# 任务流实时观测前端工作台规范

适用于 `frontend/` 工程实现的任务流观测控制台（阶段二 `UI-01` + `UI-02`）。后端 HTTP 与 SSE 契约见[单机生产部署](deployment.md#deploy-006-任务观测与-sse)，任务状态与失败码见[任务执行规范](task-execution.md)，事件与调度计时见[事件查询规范](event-query.md)与[资源限制规范](resource-limits.md)。

> **实施状态**：`UI-01` MVP、`OBS-01` 静态拓扑与实时水位、`OBS-02` 5 层归因与全局摘要流，以及 `UI-02` 全量观测契约接入（静态拓扑骨架、全局流、实时水位/分 Topic 聚合、任务取消控制与 `task_service` 可选 `aiohttp` 静态托管）均已实现。

## UI-001 通信与安全边界

V1-02 已提供全景节点摘要和授权白盒诊断。下文 UI-002 的三层视图仍描述现有前端；V1-03 接入新接口后再更新界面行为。

- 服务地址与 Bearer 令牌仅保存在页面内存，不写入 `localStorage`、`sessionStorage`、Cookie 或 URL Query，也不输出至控制台日志。
- 所有受保护请求（含 `GET /topics/{topic}/graph`、`POST /tasks/{id}/cancel`）与 SSE 连接（`GET /tasks/{id}/stream`、`GET /stream`）均通过 `fetch` 流式客户端携带 `Authorization: Bearer <token>` 请求头发送；单任务流断线后使用 `Last-Event-ID` 携带已收到的最大 `workflow` 事件序号续传，并对重复 `seq` 去重；全局流断线后按退避重连并以服务端新 `snapshot` 同步状态。
- 收到 `terminal` 帧时正常关闭单任务流；收到 HTTP `400` / `401` / `403` / `404` 时停止重试并展示安全错误提示；网络抖动、5xx 或服务端 `error` 帧按指数退避重连。
- 开发期通过 [vite.config.ts](../../frontend/vite.config.ts) 将 `/health`、`/agents`、`/topics`、`/tasks`、`/status`、`/stream`、`/admin` 代理至本机 `task_service`（默认 `http://127.0.0.1:8765`，可用环境变量 `TASK_SERVICE_URL` 覆盖）；生产态可由 `task_service` 直接托管预构建静态产物（见[可选前端静态托管](deployment.md#可选前端静态托管)），目标部署机无需安装 Node.js。
- `frontend/` 不得包含任何生产 `.py` 文件，不改变 Python 分层清单。

## UI-002 三层观测视图

- **L1 多主题 × 多并发全局态势**：
  - 顶部展示全局流状态、`active_tasks`、`agent_count`、`topic_count`、`revision`、`reload_at`、`last_reload`、实时 I/O 与 CPU 水位条（来自 `GET /status` / `GET /stream` 的 `StatusOverview.resources`，缺失时回退为 `io_limits`）及告警任务计数。
  - 订阅 `GET /stream` 实时接收 `snapshot`、`task_update` 与 `status_update` 并与 `GET /tasks` 列表合并（全局流断开时无缝回退至低频轮询）；左侧按 Topic 分组展示并发任务泳道（优先使用 `topics_summary` 展示全量状态计数，任务卡片展示活跃节点 `active_node_keys`）；存在 `failed` / `interrupted` 任务时红闪/琥珀标记并置顶泳道与卡片，同时展示故障归因角标。
- **L2 任务级 DAG 实时链路图与取消控制**：
  - 使用 React Flow 与 `@dagrejs/dagre` 自动布局渲染任务节点与依赖边；默认通过 `httpTopologySource` 按 `revision` 缓存并加载 `GET /topics/{topic}/graph` 静态骨架，与 `TaskRecord.nodes`、`node.started.parent_run_ids`、`workflow.edge` 合并呈现未命中分支对比（主题不存在或读取失败时回退纯动态构图）。
  - 节点按状态区分：`running` 流动边与呼吸高亮、`succeeded` 绿态与耗时徽章、`failed` 红框脉冲与归因标签、`interrupted` 琥珀斜纹、`skipped` 灰态虚线与 `workflow.edge` 选路依据。依据 `TASK-007`，任务终态为 `interrupted` / `cancelled` / `failed` 时，历史仍为 `running` 的节点不显示为仍在执行。
  - 任务标题栏对 `accepted` / `running` 任务提供确认式「取消任务」操作，调用 `POST /tasks/{id}/cancel`（无请求体、Bearer 鉴权），已结束任务不展示取消按钮且重复取消安全。
- **L3 节点诊断抽屉**：
  - 点击节点侧滑展开，展示节点身份（`node_key`、`node_run_id`、`parent_run_ids`、状态、耗时及来自静态拓扑或 `GET /agents` 的安全摘要）、5 层故障归因卡、选路依据及按 `work_id` / `round_id` / `call_ref` 归并的执行甘特（区分 `queue_ns` 排队与 `execution_ns` 执行）。

## UI-003 5 层故障归因与脱敏展示

前端将任务失败码、终态与异常事件映射为稳定 5 层归因（若后端在 `OBS-02` 提供 `failure_category` 则优先采用）：

| 归因层 | 覆盖失败码与事件 |
| --- | --- |
| `orchestration` | `BINDING_ERROR`、`WORKFLOW_FAILED`、`workflow.edge_error` |
| `resource` | `RESOURCE_BUSY`、`CPU_WORKER_LOST`、`CPU_UNAVAILABLE`、`work.rejected` |
| `agent_runtime` | `NODE_FAILED`（按 `stage=input\|agent\|output` 与 `reason`）、`tool.error` |
| `storage_host` | `STORE_UNAVAILABLE`、`interrupted`、`task.interrupted`、`evaluation.interrupted` |
| `guardrail_eval` | `TASK_TIMEOUT`、`NODE_TIMEOUT`、`RECURSION_LIMIT_EXCEEDED`、`TOKEN_BUDGET_EXCEEDED`、`cancelled`、`EVALUATION_FAILED`、`evaluation.error` |

全景列表、拓扑与 Hover 只展示白名单内的状态、节点标识和分类摘要。`GET /stream` 的 `snapshot.tasks[]` 与 `task_update` 均含 `nodes[]`；按 Topic 分组即可还原并发任务各自的节点进度。失败节点的 `failure` 提供 `unit`、`human_reason` 与影响范围，任务上的 `workflow_healthy` 区分编排异常与单节点 Agent 异常。这些高频视图不得携带完整提示词、输入、工具参数或原始异常。

授权观测者展开特定节点时，可以用当前内存中的 Bearer 令牌读取 `GET /tasks/{id}/nodes/{node_run_id}/diagnostics`，展示四单元健康状态、故障定位与排队、执行耗时，以及按步组织的完整脱敏系统提示词、消息、工具声明、模型输出和细粒度工具反馈。仅在节点详情中按文本渲染这些内容，不持久化凭据或诊断正文。字段与错误码以[单节点白盒诊断](deployment.md#单节点白盒诊断)为准。

## 验收依据

| 条款与场景 | 操作与预期结果 | 测试入口 |
| --- | --- | --- |
| UI-001 SSE 解析与断点续传 | 任意分块切分、`Last-Event-ID` 续传、重复 `seq` 去重、`GET /stream` 全局流重连、`POST /tasks/{id}/cancel` 与 `GET /topics/{topic}/graph` 鉴权、`401` 不重试、令牌不进 URL | [sse.test.ts](../../frontend/src/test/sse.test.ts)、[client.test.ts](../../frontend/src/test/client.test.ts) |
| UI-002 L1 分组置顶与渐进兼容 | 异常 Topic 与 `failed`/`interrupted` 任务置顶，兼容 `io_limits` 与 `OBS-01` 实时水位、`topics_summary` 聚合与 `GET /stream` 摘要合并 | [overview.test.ts](../../frontend/src/test/overview.test.ts)、[observatory.test.ts](../../frontend/src/test/observatory.test.ts) |
| UI-002 L2 动态 DAG 与静态骨架 | `workflow.edge` 选路与未命中分支、`interrupted` 历史节点修正、`httpTopologySource` 静态骨架缓存与合并 | [graph.test.ts](../../frontend/src/test/graph.test.ts)、[observatory.test.ts](../../frontend/src/test/observatory.test.ts) |
| UI-002 L3 调度甘特时间轴 | 按 `work_id`/`call_ref`/`round_id` 拆分 `queue_ns` 与 `execution_ns` | [timeline.test.ts](../../frontend/src/test/timeline.test.ts) |
| UI-003 5 层归因与脱敏 | 覆盖 `RESOURCE_BUSY`、`BINDING_ERROR`、`NODE_FAILED(stage=agent)`、`interrupted` 并过滤未声明敏感字段 | [attribution.test.ts](../../frontend/src/test/attribution.test.ts) |
| V1-02 后端分级观测 | 并发 Topic 中的 429 节点产生固定 Hover 摘要；授权读取具体节点可见四单元、逐步上下文与工具纠错证据，敏感值已遮盖 | [服务观测契约](../../tests/test_service_observability.py) |
| UI-02 静态托管与纯 API 回退 | `aiohttp` 托管静态产物与 SPA 回退、API 严格 Bearer 鉴权隔离、路径穿越防护、无产物时纯 API 启动 | [test_deployment.py](../../tests/test_deployment.py) |

完整前端门禁：`npm --prefix frontend run typecheck`、`npm --prefix frontend run test`、`npm --prefix frontend run build`。离线联调可使用内置模拟服务 `npm --prefix frontend run mock`（见 [frontend/README.md](../../frontend/README.md)）。
