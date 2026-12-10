# 全景观测台规范

适用于 `frontend/` 的四级观测界面与 V1-08 内嵌终端工作台。后端 HTTP 与 SSE 契约见[单机生产部署](deployment.md#deploy-006-任务观测与-sse)，任务状态与失败码见[任务执行规范](task-execution.md)，事件与调度计时见[事件查询规范](event-query.md)与[资源限制规范](resource-limits.md)。


服务未注册任何 Topic 时，L1 明确显示“当前尚未配置 Topic 主题”，提示配置 `config/topics/` 或 `workflow_modules` 后重载。此状态依据已成功读取的 `GET /topics`，与尚未加载、筛选无匹配以及已配置主题暂无任务分别展示。移除全部 Topic 不删除历史任务，既有历史链路仍可查看。新增 Agent 本身不生成主题链路。

## UI-001 通信与安全边界

- 页面默认请求同源服务。令牌留空时省略 `Authorization`，由服务核验本机浏览器请求。连接成功后用顶栏状态按钮打开连接设置，探测失败自动展开并说明原因。
- 服务地址与 Bearer 令牌保存在页面内存。手动连接的 HTTP 请求和 SSE 通过 `fetch` 发送 `Authorization: Bearer <token>`。重新应用连接会中止旧请求并重新加载观测数据。单任务流断线后使用 `Last-Event-ID` 续传并按 `seq` 去重。全局流重连后读取新 `snapshot`。
- 顶栏「重载配置」调用 `POST /admin/reload`，请求完成前禁用按钮。成功时显示新 revision 和需重启生效的设置，失败时显示原因。状态摘要（含 Agent 数量）和 Topic 立即重新读取，拓扑按新 revision 更新。
- `terminal` 结束单任务订阅；HTTP `400` / `401` / `403` / `404` 停止重试并展示安全错误码；网络、5xx 或服务端 `error` 帧触发退避重连。诊断请求使用 `cache: no-store`，切换节点或返回全景时中止请求。
- 开发期由 [vite.config.ts](../../frontend/vite.config.ts) 将 API 及终端 WebSocket 代理至本机 `task_service`（默认 `http://127.0.0.1:8765`，可用 `TASK_SERVICE_URL` 覆盖）。生产态继续兼容[可选前端静态托管](deployment.md#可选前端静态托管)；只查看观测台无需 Node.js，内嵌 pi 终端需要服务主机安装 Node 与 pi。
- `frontend/` 不包含生产 `.py` 文件，不改变 Python 分层清单。

## UI-002 四级观测与下钻

### L1：多 Topic 并发全景

连接后的默认首屏按 Topic → Session 会话链路 → Turn 轮次展示节点进度，无需搜索或预选 `task_id`。同一 `(topic, session_id)` 只显示一条链路，不同 Topic 或 Session 分开；无标识时按 task_id 独立成链，二者使用不同键空间避免碰撞。组内按 accepted_at 正序排列，同时间戳以 task_id 决定顺序；流更新保留原受理时间，不因节点推进改变轮次顺序。

链路显示已加载轮数和最新轮状态，各轮显示序号、受理时间、耗时与「已完成 / 已启动」节点数；节点数不冒充静态 DAG 的总数。轮次序号表示当前已加载范围内的顺序，不宣称是会话全历史编号。任一轮异常时保留链路告警，即使最新轮已成功；异常 Topic 和链路置顶。点击链路进入最新轮，点击轮次或节点始终下钻到对应任务的 L2–L4。可筛选 Topic、查看注册但尚无任务的主题。

顶部保留活跃任务、Agent / Topic 数、配置版本和重载信息、实时 I/O / CPU 水位与告警数。Topic 全量状态计数来自 `topics_summary`，链路列表由最新 100 条任务页和有界全局摘要缓存合并。

- `GET /stream` 的 `snapshot.tasks[]` / `task_update` 提供 session_id、原始受理时间、`nodes[]`、`workflow_healthy` 与失败节点摘要；`GET /tasks` 轮询同样保留持久化的 Session 关联，重开页面后不会拆为独立链路。首屏不逐任务订阅事件，不请求白盒上下文。
- `GET /tasks` 每 3 秒刷新状态。全局流仅在初始快照中包含活跃任务，重开页面后的近期终态任务通过 `GET /tasks/{id}` 补读节点身份与状态，最多 4 个并发请求，成功结果只在当前任务页范围内缓存。只保留白名单身份字段，不保留任务结果或节点输出。
- 当前连接已收到的终态节点与异常摘要优先于列表补读结果，轮询不会清除最终进度或使终态回退。没有收到精确 Hover 摘要的历史失败节点显示「节点执行失败，展开查看根因」，不从原始异常拼接猜测原因。
- 全局流断开后继续轮询。列表已确认的 running 或终态，在任务掉出当前页后也不能被较早的 accepted 摘要覆盖。重连快照重建活跃清单并保留已知终态。快照中已消失的任务不能因缓存页或在途请求迟到而重新显示为活跃，列表读到其终态后正常展示。主题有历史任务但本页未加载时，显示当前页的范围提示。

### Hover：异常预判

鼠标悬停或键盘聚焦异常节点即可展开浮层，显示 Topic、节点名、分类异常摘要、工作流健康及影响范围。`workflow_healthy=true` 显示「工作流程序正常运行」，并据 `failure.impact` 区分当前任务和工作流影响。

最新轮、异常轮和未结束的轮次直接可见，已结束的普通历史轮可展开。展开节点事件流水可按时间查看本轮摘要已记录的启动与结束。全景仅在轮次的 `snapshot_id` 与同主题拓扑标识一致时绘制依赖。相同主题的各轮共享该拓扑的布局坐标，各自叠加节点状态。重载前的轮次和缺少标识的历史任务保留已观察节点清单。入口和出口使用方形，故障摘要明确归因到工具或模型时分别使用菱形或六边形。节点中断和失败以叉号及状态文字表示。只有无条件的唯一路径、上游成功、下游正在运行，且全景流在线、本轮摘要更新时间距现在不超过 10 秒时，才沿边显示移动光段。减少动态偏好下光段静止。断流后保留最近一次摘要更新时间。资源区的队列读数仅表示全局水位。

只有全景流已连接、同主题其他任务明确为运行中、其工作流健康且有运行节点而无失败节点时，才显示对应数量的「同伴任务正常推进」。没有证据或连接中断时说明待确认，不把当前节点隔离等同于所有同伴健康。

### L2：完整主题链路与取消

点击链路或节点进入独立详情，可返回 L1。通过按 `revision` 缓存的 `GET /topics/{topic}/graph` 读取静态骨架。详情与工作台均核对主题和受理时的 `snapshot_id`；仅在二者匹配时叠加骨架。直接打开历史详情可从 `task.accepted` 读取标识。缺少匹配骨架时仅显示本轮证据。匹配的骨架与单任务 SSE 的 `TaskRecord.nodes`、`node.started` 和 `workflow.edge` 合并；骨架或诊断布局变化时重新适配 DAG 视野。

节点区分成功、执行中、失败、中断、未命中和受阻：失败祖先的未执行下游为 `blocked`，明确未选中的分支仍为 `skipped`，不通过未选分支传播受阻状态。任务终态下的历史 `running` 记录不再显示为仍在运行。`node.diagnostic` 只增加证据，不修改节点生命周期状态。

顶部区分「工作流程序正常运行」与「单节点 Agent 异常」；编排或宿主故障单独提示。静态图接口中程序节点以 `program_name` 标识，执行进度与产物使用相同的节点键。`PROGRAM_FAILED` 的归因层为编排与数据流。若失败发生在 `program` 阶段，服务端实时摘要和终态补读都显示「程序节点执行失败」，并将影响范围定位到当前任务。输入绑定、输入输出适配和宿主故障仍按工作流异常展示。静态骨架不可用时明确说明仅显示已观察到的节点，不宣称链路完整。选择未执行节点时说明暂无诊断证据。

`accepted` / `running` 任务保留确认式取消入口，调用 `POST /tasks/{id}/cancel`；终态任务不显示取消按钮。

### L3 / L4：四单元与白盒诊断

选择任意已执行节点，以当前页面令牌请求 `GET /tasks/{id}/nodes/{node_run_id}/diagnostics`。运行中的任务每 3 秒刷新已选节点，任务结束时补读最终证据并停止轮询；关闭详情中止请求。

- **L3 四组装单元**：`Prompt / 上下文`、`Tools`、`Middleware / 保护门禁`、`Model` 分别展示 `healthy` / `failed` / `unused`，异常单元红色并默认展开摘要；`unused` 明确显示「暂无执行证据」。
- **L4 根因**：展示 `human_reason`、有序 `arch_layer`、稳定 `code_location`、错误类型与安全上游状态；总耗时分别展示 `queue_ns` 与 `execution_ns`，空值为「未记录」，与 0 耗时不同。
- **逐步上下文**：按 `step_index` 递增展开，步内按事件 `seq` 展示完整脱敏 `system prompt`、`messages`、`tools` Schema、模型输出、工具结果及细粒度错误反馈，并展示单步排队 / 执行耗时。内容只作为转义文本渲染，不作为 HTML 执行、不写入持久存储。
- 404 / 鉴权 / 网络失败显示安全错误提示；已有数据遇刷新失败时明确标记为上次成功读取的证据。

旧 `task_id` 侧栏、旧节点抽屉和旧甘特推导路径已移除。全应用只有这一套四级观测路径；DAG 的故障分类标签继续复用下述归因规则。

## UI-003 故障分类与脱敏展示

任务失败码与异常事件映射为以下类别，后端 `failure_category` 优先：

| 归因层 | 覆盖失败码与事件 |
| --- | --- |
| `orchestration` | `BINDING_ERROR`、`WORKFLOW_FAILED`、`workflow.edge_error` |
| `resource` | `RESOURCE_BUSY`、`CPU_WORKER_LOST`、`CPU_UNAVAILABLE`、`work.rejected` |
| `agent_runtime` | `NODE_FAILED`（结合 `stage=input\|agent\|output`）、`tool.error` |
| `storage_host` | `STORE_UNAVAILABLE`、`interrupted`、`task.interrupted`、`evaluation.interrupted` |
| `guardrail_eval` | 超时、步数 / Token 预算耗尽、取消及评估异常 |

全景、拓扑与 Hover 只渲染状态、节点标识和分类摘要，不渲染提示词、输入正文、工具参数或原始异常。仅节点诊断面板开放服务端经 `sensitive_values` 脱敏后的完整白盒证据。响应字段与错误码以[单节点白盒诊断](deployment.md#单节点白盒诊断)为准。

## UI-004 内嵌 pi 工作台

顶栏在「全景观测」和「任务工作台」之间切换。URL hash 保存页面和 L2 任务，支持刷新、前进与后退。`#/panorama` 为默认入口，`#/terminal` 打开工作台，`#/tasks/<task_id>` 打开任务详情。「在全景定位」打开所选轮次的详情，返回时保留 Session 与轮次。

工作台读 `GET /terminal/sessions`，将原生 Session 与任务摘要按 ID 关联，按 Topic 显示当前、历史和外部会话。同源工作台的选择和显式暂停状态写入 `sessionStorage`，由标签页自身的浏览上下文标记确认归属。新打开或复制的标签页先显示未选中的清单。刷新时只恢复本页仍有效的选择。新终端刚绑定原生 Session 时，使用清单中同一运行中 PTY 的已核实绑定恢复选择。会话标题下显示可选轮次、节点摘要与耗时，终端占据余下高度。没有可定位轮次时显示原因。

- 「新建」可选择默认或隔离工作区，随后直接通过 xterm 操作 pi。键盘、粘贴、中文输入、菜单和取消交给同一个原生编辑器。终端建连时保留用户已移到配置表单等其他控件的焦点。轮次状态更新期间，终端继续显示与交互。侧栏可收起，终端按可见区域调整行列数。
- 选中已绑定的 Session 后，按原生 ID 调用 `POST /terminal/native-sessions/{session_id}/resume`，核对回执中的原生身份，使用回执中的终端 ID 建立 WebSocket。未绑定的运行中记录可打开其当前终端并在 pi 中使用 `/topic`，外部 Session 仅提供轮次观测。精确恢复失败显示具体原因。
- 票据仅通过 `Sec-WebSocket-Protocol: terminal, <ticket>` 发送。轮询清单无需票据。切换、刷新、离开工作台只断开当前 WebSocket，托管进程继续运行。切换后旧连接的输入、迟到票据及回放失效。收到 `4001` 时显示「已在其他标签页接管」，由用户主动点击「切回本页」取票。一般断线可手动重连。
- 管理菜单提供重命名、停止与移除终端记录。停止保留历史记录，移除终端记录保留工作区文件。票据、会话上限、空闲期限和原生身份的权威来源见[终端 API](deployment.md#deploy-008-内嵌-pi-终端)。

前端 [terminal.test.ts](../../frontend/src/test/terminal.test.ts) 验证精确恢复路径、输出与输入、接管、迟到取票和会话归属。[后端契约测试](../../tests/test_service_terminal.py) 验证真实 PTY 回显、工作区隔离、尺寸、票据拒绝和宿主回收。浏览器实拍和真实 pi 双标签页验收按[阶段五执行方案](../plans/proposals/stage5-local-daemon-ux.md)执行。

## 验收依据

| 场景 | 验收内容 | 测试入口 |
| --- | --- | --- |
| SSE / 鉴权 | 分块解析、续传去重、全局重连、401 不重试、令牌不进入 URL | [sse.test.ts](../../frontend/src/test/sse.test.ts)、[client.test.ts](../../frontend/src/test/client.test.ts) |
| 四级下钻 | 多 Topic → 浮层 → 节点点击回调 → 服务流 / DAG → 四单元、429 根因、完整上下文及工具反馈渲染；文本转义与缺失证据 | [panorama.test.ts](../../frontend/src/test/panorama.test.ts) |
| 历史全景 | 终态节点补读并发上限、缓存范围、取消连接、结果 / 输出不保留 | [taskOverview.test.ts](../../frontend/src/test/taskOverview.test.ts) |
| 全景归并 | Topic 分组、水位、全量计数、终态摘要与轮询合并 | [overview.test.ts](../../frontend/src/test/overview.test.ts)、[observatory.test.ts](../../frontend/src/test/observatory.test.ts) |
| DAG / 分类 | 分支选路、静态骨架、历史运行态修正、故障分类 | [graph.test.ts](../../frontend/src/test/graph.test.ts)、[attribution.test.ts](../../frontend/src/test/attribution.test.ts) |
| 后端分级证据 | 并发任务隔离、四单元、上下文脱敏与工具纠错 | [服务观测契约](../../tests/test_service_observability.py) |
| 静态托管 | API 鉴权、SPA 回退、路径穿越防护、无产物时纯 API 启动 | [test_deployment.py](../../tests/test_deployment.py) |

完整前端门禁：`npm --prefix frontend run typecheck`、`npm --prefix frontend run test`、`npm --prefix frontend run build`。浏览器离线联调使用模拟服务的并发链路、订阅后 429 故障和脱敏逐步证据，操作见 [frontend/README.md](../../frontend/README.md)。
