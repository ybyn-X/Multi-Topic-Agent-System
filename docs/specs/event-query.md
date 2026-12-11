# 事件查询与证据规范

适用于运行库已实现的 program 和 model 两种事件视图。任务状态与结果由[任务执行规范](task-execution.md)定义，调度计时由[资源限制规范](resource-limits.md)定义。

## EVENT-001 查询与分页

运行宿主和只读读取器都提供 `await events(task_id, *, view, after_seq=0, limit=100)`。

| 参数 | 约束 |
| --- | --- |
| task_id | 已存在任务的标识；合法查询参数下，未知任务报 TASK_NOT_FOUND |
| view | 必填，仅接受 program 或 model |
| after_seq | 整数，默认 0，满足 `0 <= after_seq < 2**63`；布尔值不接受 |
| limit | 整数，默认 100，范围 1 至 500；布尔值不接受 |

分页参数无效时抛出 WorkflowError，code 为 INVALID_PAGE。返回 EventPage：events 是事件元组，next_after_seq 是最后一个返回事件的 seq；空页保留输入游标。结果只含本任务、所选视图中 seq 严格大于游标的事件，并按 seq 递增。序号属于任务，不按视图重新编号，视图中的序号可以不连续。

HTTP 服务通过 `GET /tasks/{id}/events` 原样返回 EventPage，并通过 `GET /tasks/{id}/stream` 按同一任务序号增量发送完整事件。流先发送任务快照；观察到已提交执行终态后再读取并排空尾页，最后发送 terminal 并关闭。model 视图缺少生命周期事件时同样以持久状态判断终止，不据事件种类推测终态。服务级全局摘要流 `GET /stream` 通过只读 `task_activities` 推送轻量任务状态与归因摘要，不推送完整 EventRecord 正文。协议、恢复请求头和错误处理见[部署规范](deployment.md#deploy-006-任务观测与-sse)。

`await step_events(task_id, node_run_id, *, step_index=None, after_seq=0, limit=100)` 在同一 events 表中按节点和可选模型步编号过滤，返回 EventPage。未知任务报 TASK_NOT_FOUND，未知节点报 NODE_NOT_FOUND；游标和页长沿用 events 的约束。不提供 step_index 时读取该节点全部关联事件，提供时按记录的 round_id / step_index 读取该步事件；不创建新表，也不升级 SQLite user_version。

## EVENT-002 返回字段与关联

`task.accepted` 是每个任务的首个 program 事件，其负载可包含调用方提交的脱敏 `admission_metadata`，与任务行原子持久化。服务层用其中的 `session_id` 关联多轮任务；旧任务或未传标识的任务不含该键。字段不进入模型输入，也不增加数据库表，提交契约见[任务受理](task-execution.md#task-002-提交与受理)。

| EventRecord 字段 | 类型与用途 |
| --- | --- |
| task_id、seq | 字符串任务号、整数序号，定位同一任务中的事件 |
| node_run_id、call_ref、work_id | 字符串或 null，分别关联节点执行、工具调用和调度工作 |
| round_id | 整数或 null，关联模型调用轮次 |
| source、layer、kind、at | 字符串，分别描述来源、层次、事件类型和时间 |
| program、model | 布尔值，表示事件是否属于相应视图 |
| payload | 事件内容字典，结构由 kind 决定 |

工具结果与反馈在同一任务内按 node_run_id 和 call_ref 对照；同一次工具反馈可能在多个 round_id 再次送入模型。分支选路看 workflow.edge，实际父节点关系看 node.started 的 parent_run_ids；不能用相邻 seq 推断调用关系。

## EVENT-003 两种视图的含义

- 程序节点沿用 node.started 和节点终态事件；启用限额时按同一 node_run_id 查询 stage 为 program 的 work.* 调度记录，程序执行本身不产生模型轮次。CPU 程序返回值投影或编码失败时，work.finished 的 failure_phase 为 encode_result，对应任务回执的 output 阶段。节点诊断按工作标识合计已测得的排队和执行时间，`steps` 保持空数组。
- program 描述程序执行。tool.result 保存工具结果的类型或规模等信息，不承诺保存完整原始产物；tool.error 说明程序出错，不自动证明模型收到了错误。
- model.feedback 记录实际进入模型客户端调用的文本工具反馈，经脱敏后保存；同一条反馈也属于 program，两个视图中的 seq 相同。
- 反馈被中间件裁剪后，只记录实际投递文本，不用原工具输出代替；工具执行后未继续调用客户端时，不伪造投递证据。命中模型缓存的请求不产生客户端投递证据。
- model.plan 只记录显式 Plan／计划文本或 write_todos；model.tool_choice 记录显式工具选择。不采集隐藏推理、工具附件或完整私有状态，也不证明服务商内部已经处理请求。
- 实际生成结束或报错后，同一轮反馈在一个事务中写入；读取器不能看到只提交一半的该轮反馈。
- 实际生成的 AIMessage 带有完整非负整数 usage_metadata 时，两个视图均可查询 `model.usage`。payload.usage 含 input_tokens、output_tokens、total_tokens，payload.cumulative 是该任务截至本条事件的三项累计值，max_tokens 是配置上限或 null，budget_exceeded 表示累计 total_tokens 已严格超过上限。按 node_run_id 与 round_id 定位该次调用。缓存回放、缺失或无效的用量均跳过计量。
- 主动取消时，尚在运行的节点和任务分别生成 `node.cancelled`、`task.cancelled` 程序事件，节点事件先于任务终态。不可强停的工作仍可在终态后提交完成和用量证据，按游标继续查询即可读取。

## EVENT-004 敏感内容

已识别的凭据键值和 Bearer 标记会脱敏。调用方可通过 RuntimePolicies.sensitive_values 提供额外需要遮盖的字面值；无标签、未声明的任意敏感文本不在自动识别保证内。原始异常的程序记录与模型实际收到的安全反馈分别保存，不能混用。

## EVENT-005 白盒上下文与故障坐标

`step.context` 在执行边界保存脱敏后的完整 `system`、`messages`、`tools` 声明，并附 `step_index` 和 `work_id`。此快照的 `delivery=pending` 表示已进入执行器、尚未确认物理调用。结束后的 `step.delivery.generated` 明确是否发生实际生成；只有 true 时按 EVENT-003 记录投递和用量证据。缓存命中保留白盒输入，但不产生物理调用或用量证据。

`node.diagnostic` 汇总 `prompt`、`tools`、`middleware`、`model` 四个单元的状态以及节点工作累计 `queue_ns` / `execution_ns`。若仍有不可强停工作未返回或执行时长无法取得，`execution_ns` 为 null，`timing_complete=false`；不把未知耗时伪装为零。异常的 `failure_locator` 包含：

| 字段 | 含义 |
| --- | --- |
| unit | prompt / tools / middleware / model 之一 |
| arch_layer | 从步进引擎到调度器、客户端或工具的有序架构路径 |
| code_location | 稳定 `module:qualname` 标识，不带调用入参 |
| human_reason | 可读原因，如「模型额度耗尽」「模型响应超时」及工具参数纠错提示 |

工具参数和文件错误在程序事件中记录细粒度原因，经中间件处理后作为下一步模型反馈；原错误记录不自动代表模型已看到反馈。白盒正文同样遵守 sensitive_values 和凭据字段脱敏规则，不记录未遮盖的密钥、Bearer Token。

这些事件沿用既有鉴权单任务事件查询与流接口。`GET /stream`、`GET /status`、`GET /tasks` 和静态 Topic 图只返回轻量摘要，不夹带白盒正文。服务已支持按运行号读取[单节点白盒诊断](deployment.md#单节点白盒诊断)，前端下钻面板由 V1-03 接入。

## EVENT-006 失败与质量退回的监察

监察消费者从业务库读取已提交的 `node.failed` 和 `quality.rejected`。后者是对成功任务的显式退回，记录提交者类型、验收判据、观察到的偏差及本任务内的 program 事件序号。终点评估回执只说明评估执行结果。人工和自动验收器使用同一退回接口，任务终态、节点输出及原回执均保留。

业务宿主可调用 `await reject_quality(runtime, task_id, **body)`，函数位于 `workflow_runtime.inspection_events`。HTTP 使用现有服务鉴权，向 `POST /tasks/{id}/rejections` 提交以下 JSON。将示例中的 `9` 换成该任务实际的证据序号。

```json
{"request_id":"review-1","origin":"human","criterion":"输出应含两项","observation":"只收到一项","evidence_seqs":[9]}
```

`origin` 可取 `human` 或 `validator`。同一任务内重试须沿用原请求号与内容，服务返回首次提交的 `{"task_id": "...", "seq": 10}`。改变内容返回 409 `REJECTION_CONFLICT`，退回尚未成功的任务返回 409 `TASK_NOT_SUCCEEDED`，未知任务返回 404。缺失、越界或非本任务 program 事件的引用返回 400。判据和观察各限 2048 字符，引用 1 至 16 条。请求号支持 1 至 128 个 ASCII 字母、数字、点、下划线或连字符。

使用已安装 production 依赖的环境运行以下命令，`--source` 指向业务宿主的 data 目录。为该业务库保留同一个专用 `--state` 目录。首次启动会处理历史触发，`--watch` 继续轮询，省略时排空后退出。默认监察 Agent 使用服务端配置的 OpenAI 模型凭据。开发环境可通过 `open_inspector(..., policies=...)` 注入模型。默认监察配置与业务 Agent 注册目录分别加载。每次打开监察宿主，先复制监察 Agent 声明、SOUL 和当前的可选 defaults.toml，再核验该副本的能力。后续调查均使用这份副本；重启消费者时重新读取配置，含工具、中间件或技能的配置会被拒绝。

```powershell
python -m workflow_runtime.inspection consume --source ./state/data --state ./state/inspections --watch
python -m workflow_runtime.inspection list --state ./state/inspections --task <原任务号>
```

每个调查是独立状态目录中的一个 `inspect-evidence` 工作流任务。受理时持久化来源任务、Topic、原受理快照、触发事件种类与序号，节点失败另带节点标识。消费者恢复时按原任务号和原事件序号识别已经受理的调查，也可补读任务终态后到达的退回。监察宿主中断时，已受理且未完成的调查沿用宿主恢复规则记为 `interrupted`。查询返回调查任务号、执行状态、结论和失败信息；可用普通只读读取器按调查任务号打开监察库，核对实际模型输入和 `step.delivery` 的 `generated` 字段。

监察 Agent 无工具、工作区或业务库写权限。输入限于同任务内的事件类别、引用和可公开事实。节点缺少带故障归因的诊断（含 Agent 步骤成功、随后输出适配器失败）且任务仍在运行时，消费者暂缓该条触发并继续处理其他任务，下次消费时再判断。失败附同一节点已提交的诊断坐标和归属该节点的任务错误；引用成功评估事件时可读取它的公开回执。引用白盒上下文仅交付事件标识。退回判据、观察、结论理由与预期行为使用公开评估回执的文本投影，覆盖嵌套及内嵌 JSON 中已识别的凭据字段。工具故障坐标在截取异常摘要前先投影全文，模型与工具错误事件也对详情应用该投影。每次调查在构造实际模型消息前对每条证据的公开载荷递归投影，覆盖历史诊断、任务故障、质量退回和引用的评估回执。诊断只传递公开故障坐标字段，触发身份与受理记录一致，原任务号、节点运行号及事件序号供查询。白盒模型上下文与模型输出事件在持久化文本时识别这些结构化凭据，仍可查询模型步号和公开数据。人工退回时请在观察字段内描述可公开的偏差。

| 结论 | 下游处理 |
| --- | --- |
| `repairable` | 取 `trigger.snapshot_id`、`expected_behavior`、`reason` 和已校验的 `evidence_seqs`，交给后续修复流程。快照是受理标识，回放材料另行授权。 |
| `transient` | 记录暂态原因及依据。 |
| `needs_input` | 按 `reason` 补充基线、判据或故障材料。缺失受理快照或只有孤立节点失败事实时，消费者会收紧模型提出的可修复判定。 |

每个结论必须引用已交付给模型的证据。越界引用、格式无效及模型错误均形成可查询的失败调查。监察自身的失败只记录在专用状态目录。用 `python -m examples.inspect_failures` 可在临时目录复跑一次节点超时和一次终态后退回；加 `--directory <空目录>` 可保留两份 SQLite 数据库并用上述命令查询。[样例](../../examples/inspect_failures.py) · [回归](../../tests/workflows/test_15_inspections.py)

宿主健康探针使用同一 `inspect-evidence` 工作流处理 `host.unavailable`。此类触发以 `outage_id` 和宿主发行版本 `release` 定位，证据序号只在该周期有效。公开复现样本作为 `host.reproduction` 证据随周期保存。调查绑定具体非就绪探针的序号及发行版本，后续版本变化保留在同一周期的证据历史中。缺少基线，或回复未同时引用该探针和公开复现样本时，可修复判定降为需补充材料。业务事件和宿主故障各有专用监察目录。[运行和读取宿主调查](deployment.md#宿主停机时的进程外监察)

## 验收依据

| 条款与场景 | 可观察结果 | 测试入口 |
| --- | --- | --- |
| EVENT-001 跨页查询两个任务 | 游标排他、不串任务、分页不丢不重 | [test_distinct_ids_and_scoped_exclusive_pagination](../../tests/workflows/test_01_submit_and_read_task.py) |
| EVENT-001 HTTP 查询与 SSE | 两视图结果与读取器一致，实时增量、恢复游标与跨页终态不丢事件；断连和服务关闭清理流 | [观测接口回归](../../tests/test_service_observability.py) |
| EVENT-002、003 工具返回全文、模型多轮只见裁剪文本 | 记录按节点、调用和轮次对应实际客户端输入 | [test_full_result_and_repeated_trimmed_requests_by_task_and_call](../../tests/workflows/test_08_compare_program_model_views.py) |
| EVENT-003 工具完成但未投递 | 有工具结果，不虚构 model.feedback | [test_tool_completion_is_not_delivery](../../tests/workflows/test_08_compare_program_model_views.py) |
| EVENT-003 缓存命中 | 保留任务关联，不声称发生客户端投递 | [test_cached_adapter_calls_keep_complete_logical_step_evidence](../../tests/workflows/test_08_compare_program_model_views.py) |
| EVENT-003 同轮第二条反馈写入失败 | 整轮反馈不可见，不能部分提交 | [test_second_feedback_write_failure_never_exposes_partial_round](../../tests/workflows/test_08_compare_program_model_views.py) |
| EVENT-005 配额、超时与工具纠错 | 失败节点四维坐标可读、同伴任务继续，下一步含脱敏工具反馈 | [白盒运行门禁](../../tests/workflows/test_14_whitebox_steps.py) |
| EVENT-004 工具抛错 | 程序错误与模型收到的脱敏反馈可区分 | [test_original_exception_is_program_only](../../tests/workflows/test_08_compare_program_model_views.py) |

分页实现见[读取器](../../workflow_runtime/sqlite_store.py)，证据采集见[evidence](../../workflow_runtime/evidence.py)。测试场景覆盖具体断言，不能据此推断所有自然语言敏感信息都会被识别。
