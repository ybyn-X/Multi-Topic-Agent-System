# 任务执行规范

适用于已实现的 Python 工作流宿主及任务查询接口。本文维护任务的受理、结果、状态、失败和生命周期约定；Agent 配置见[组装规范](agent-contract.md)，资源容量见[资源限制](resource-limits.md)，事件字段与分页见[事件查询](event-query.md)。

## TASK-001 宿主与读取器

| 接口或参数 | 前提与行为 |
| --- | --- |
| `async with open_runtime(definitions, data_dir, limits=None, policies=None)` | 打开可提交任务的宿主，退出上下文时正常关闭 |
| definitions | WorkflowDefinition 集合；主题名称不重复，节点、边、输入绑定、Agent 声明及程序引用需有效；无效注册在接受新任务前失败 |
| data_dir | 本地数据目录，必要时由宿主创建；同一目录同时只允许一个写宿主 |
| limits | None 或 RuntimeLimits，省略时不启用该资源限额配置 |
| policies | None 或 RuntimePolicies，可提供 config_dir、model_factory、sensitive_values 及 TASK-004 的执行保护参数 |
| `async with open_reader(data_dir)` | 获取只读查询入口，提供 get、events、list_tasks、active_task_count 与 task_activities，不创建任务、不抢写锁、不触发恢复；存储可用性在实际查询时检查 |

正常关闭先停止新受理，等待已受理执行、评估和资源工作收尾，再释放宿主所有权。不应通过删除锁文件接管正在运行的宿主。

### 运行时刷新主题

`runtime.sync_topics(definitions, *, config_dir=None, before_publish=None)` 同步校验并替换整个主题集合，`runtime.topics` 返回当前名称的有序元组。完成全部图编译与 Agent 声明校验后，运行器在注册锁内调用可选的同步 `before_publish()`，随后替换集合。回调适合提交已经准备好的本机文件；校验或回调抛错时，新提交继续使用原注册。空集合表示暂停所有主题的新受理。关闭后的刷新抛出 `RUNTIME_CLOSED`。

刷新可从其他线程调用，提交与执行仍在宿主所属事件循环进行。一次提交捕获完整的主题版本；已经进入受理的任务及在途节点保留原图、Agent 声明和程序名称对应的实现，不受替换或删除影响。删除的主题对后续提交返回 `UNKNOWN_TOPIC`，原任务仍可正常查询和等待。

默认沿用宿主的 config_dir，并保留每次提交加载 Agent 声明的行为；可选 config_dir 只绑定本次注册集合的配置读取位置，不更改宿主资源限额、存储和其他策略。需要提示词与技能的完整版本隔离时，调用方须提供不可变目录，并将文件保留至所有已受理任务排空。服务层在此基础上完成完整组装校验、文件快照和原子重载，见[部署规范](deployment.md#deploy-004-agent-查询与热重载)。运行库自身的刷新不会调用远端模型或重新打开写存储。

## TASK-002 提交与受理

`await runtime.submit(topic, inputs, *, workspace_root=None, admission_metadata=None)` 返回 TaskHandle。

| 输入 | 约束 |
| --- | --- |
| topic | 已注册主题的字符串名称 |
| inputs | dict，键集合必须与主题 input_fields 完全相同，不能缺项或多项 |
| 字段值 | Python 类型必须与声明完全一致，例如 bool 不按 int 接受；值须可编码为 JSON，不接受 NaN、Infinity 等非有限数字 |
| workspace_root | 使用内置文件／shell 工具或主题声明 requires_workspace 时必填；提供时必须指向已存在目录，不能是空字符串或文件 |
| admission_metadata | 可选 JSON 字典，在首个 await 前复制并按 sensitive_values 脱敏，写入 task.accepted 负载；不参与主题输入、模型上下文或调度。非法类型、非字符串键、非有限数等返回 INVALID_ADMISSION_METADATA，受理前拒绝 |

受理成功先持久化任务与对应事件，再返回句柄，不等待模型完成。TaskHandle 只有 task_id 和 topic 两个字符串字段；调用方不能据此判断任务已经成功。

受理元数据与任务行在同一事务提交；提交失败时两者一起回滚，不出现任务已受理但关联标识尚未补写的窗口。省略时 task.accepted 负载仍为 `{}`。HTTP Session 标识的校验与投影由[服务层](deployment.md#deploy-003-提交查询和重启验收)负责，运行库只保存 JSON 证据；SQLite schema 和 user_version 保持为 1。

服务层通过这份受理元数据记录原执行版本和经授权的样本引用。下游对照执行使用[冻结的输入与基线](deployment.md#受理版本与回放材料)和[中性样本判据](../../examples/replay_samples.json)。

相同主题和输入提交两次会创建不同 task_id，不提供按输入自动去重。未知主题、输入非法或工作区非法时，在受理前拒绝，不创建该任务及其事件。受理事务不能提交时，不返回表示成功受理的句柄。

## TASK-003 查询、等待与返回字段

| 接口 | 返回与等待范围 |
| --- | --- |
| `await runtime.get(task_id)` / `await reader.get(task_id)` | 返回已提交的 TaskRecord 快照，不等待执行或评估完成 |
| `await runtime.wait(task_id)` | 等待该宿主仍在执行的任务及已配置评估收尾，再读取 TaskRecord；对没有当前执行工作的已有记录直接读取，不启动重跑 |
| `await runtime.cancel(task_id)` | 协作式取消已受理或运行中的任务，返回持久化的 TaskRecord。重复调用返回当前终态，未知任务报 TASK_NOT_FOUND |
| `await runtime.events(...)` / `await reader.events(...)` | 返回 EventPage，参数、字段和错误见事件查询规范 |
| `await reader.list_tasks(*, status=None, topic=None, limit=50, cursor=None)` | 返回 TaskPage；宿主继承同一只读接口，分页规则见下文 |
| `await reader.active_task_count()` | 返回同一只读快照中 accepted 与 running 任务总数；不包含终态后仍在进行的评估 |
| `await reader.task_activities(*, tracked_ids=(), since_accepted_at=None)` | 返回轻量活跃/增量任务活动摘要（`TaskActivity`），供服务级全局摘要流增量推送，不读取任务产物、节点输出或事件正文 |

TaskRecord 的字段如下：

| 字段 | 类型与语义 |
| --- | --- |
| task_id、topic | 字符串；任务标识与主题名 |
| status | 执行状态，取值见 TASK-004 |
| accepted_at | 已受理时间字符串 |
| started_at、ended_at | 开始／结束时间字符串，尚未发生时为 None |
| result | 成功时的主题 final_output 产物，可为任意受支持的 JSON 值；不能仅靠 result 是否为 None 判断成功 |
| failure | 失败详情 dict 或 None；使用 code 判断失败类别 |
| failure_category | 5 层故障归因字符串或 None（派生自 `failure.code` 或 `interrupted`/`cancelled` 终态，见 TASK-006）；不改变 SQLite schema |
| evaluation_status | 独立的评估状态，取值见 TASK-008 |
| evaluation_receipt | 脱敏后的评估文本或 None |
| nodes | NodeRecord 元组，包含已经开始过的节点记录，不把未执行节点伪造为成功 |

NodeRecord 包含 task_id、node_run_id、node_key、parent_run_ids、status、started_at、ended_at 和 output。parent_run_ids 表示实际父节点执行标识；output 为声明的 JSON 对象或 None。节点运行记录不能代替任务终态。

### 任务列表

`list_tasks` 按 `accepted_at DESC, task_id DESC` 返回已提交任务摘要。同一受理时间使用任务号倒序打破并列；`status` 可按 TASK-004 的单个状态精确筛选，`topic` 为非空 UTF-8 字符串，按保存的主题精确筛选，不要求该主题当前仍已注册。省略筛选条件表示全部；未知主题返回空页。

`limit` 是 1..200 的整数（不接受 bool），默认 50。TaskPage 包含 `tasks: tuple[TaskSummary, ...]` 和 `next_cursor: str | None`。TaskSummary 只含 task_id、topic、status、accepted_at、started_at、ended_at、evaluation_status，不含任务结果、节点输出或输入正文。需要详情时再调用 get。

有后续记录时返回不透明游标，下页传原游标及相同的 status/topic；页长可变。无后续记录时 next_cursor 为 None。游标绑定筛选条件与最后一条记录的排序位置；损坏游标、筛选不一致、无效状态或页长均报 INVALID_PAGE。每一页单独读取当前已提交快照；翻页期间新受理且排在游标之前的任务不会挤入后续页，状态变化仍可能使记录加入或离开筛选结果。分页不承诺跨请求冻结整个任务集合。

这些查询只打开 SQLite 只读连接，不获取写宿主锁、不恢复旧任务、不升级 schema；当前仍使用 user_version=1。HTTP 列表与服务概览见[部署规范](deployment.md#deploy-006-任务观测与-sse)。

## TASK-004 执行状态

```text
accepted → running → succeeded | failed
accepted | running → cancelled（主动取消）
accepted | running → interrupted（宿主接管时）
```

| 状态 | 调用者可以据此判断什么 |
| --- | --- |
| accepted | 已提交受理记录，不代表节点完成 |
| running | 已开始执行，尚无已提交的任务终态 |
| succeeded | 声明的执行过程和最终产物已成功提交 |
| failed | 已提交执行失败；读取 failure，不把已有中间产物视为最终成功 |
| interrupted | 新宿主确认旧任务未完成；已有记录保留，但不会自动重跑 |
| cancelled | 调用方取消了任务。result 和 failure 均为空，之前已完成的节点保留产物，取消时仍在运行的节点记为 cancelled |

终态不能被迟到的分支结果覆盖。状态变化与对应事件一起提交；存储失败时，读取器只能看到最后一次已提交状态，不能把最后一条日志、部分产物或一次评估回执当作执行成功。

取消与正常完成竞争时，以先提交的事务为准。取消方在同一事务中记录节点取消和任务取消，然后通知执行协程退出。调用方可立即查询终态，终点评估仍按 TASK-008 运行。已发生的外部操作保留，已启动的线程和进程按[资源限制](resource-limits.md#resource-002-准入等待与过载)收尾。

以下 RuntimePolicies 参数默认均为 None。时限接受有限正秒数，步数与预算接受正整数，布尔值无效。

| 参数 | 范围 | 触发后的 failure.code |
| --- | --- | --- |
| task_timeout_seconds | 自成功受理起，覆盖图调度、节点排队、执行和最终产物计算，终点评估在此时限之外运行 | TASK_TIMEOUT |
| node_timeout_seconds | 单个节点自开始记录提交后，覆盖输入适配、等待资源、Agent 执行和产物提取 | NODE_TIMEOUT |
| recursion_limit | 工作流图使用 LangGraph recursion_limit；节点 StepEngine 独立限制模型步数，各自计算，不跨节点累计 | RECURSION_LIMIT_EXCEEDED |
| max_tokens | 同一任务各节点实际生成并上报的 total_tokens 之和，严格大于上限时停止后续调用 | TOKEN_BUDGET_EXCEEDED |

时限在异步等待点执行取消。同步适配器占用宿主线程期间，宿主须等它返回才能处理超时。外部模型请求已发送后仍可能发生费用。Token 用量的来源与缺失行为见[事件规范](event-query.md#event-003-两种视图的含义)。

## TASK-005 节点、分支与隔离

- 支持单节点、顺序链与静态条件 DAG。主题声明节点、依赖及最终产物，不接受环形依赖。
- 节点只接收任务字段及显式绑定的上游声明产物；不自动继承其他节点的完整聊天状态。Agent 的输入和输出由适配器转换。ProgramNode 按绑定名接收参数，返回含所有声明字段的 JSON 对象；线程和 CPU 程序均先投影声明字段。缺字段或声明值无法编码为 JSON（如 NaN）时，节点回执为 `PROGRAM_FAILED / output`。核函数本身抛错仍归为 `stage=program`。执行器在返回边界对声明字段取独立 JSON 快照。即使程序复用嵌套列表等缓冲区，每个任务的持久化节点产物、下游绑定和最终结果也只读取自己的快照。
- 条件边返回 RouteDecision(selected, basis)。未选分支不执行，也不交付字段；已参与的上游缺少必需字段时，原任务失败并报告 BINDING_ERROR。
- 已选分支可以并行；汇合应等待本次实际依赖完成，不能因为某个分支先完成就提前执行。
- 同主题或不同主题的任务共享宿主资源时，消息、工具发现状态、产物和事件仍按任务隔离。一个任务失败不应使另一个任务失败。

## TASK-006 错误与副作用

调用错误以 WorkflowError.code 识别；执行失败通常保存在 TaskRecord.failure.code 中，二者不能混为一类。

| 观察位置 | code 或异常 | 含义 |
| --- | --- | --- |
| submit 抛错 | RUNTIME_CLOSED | 宿主已关闭受理 |
| submit 抛错 | UNKNOWN_TOPIC / INVALID_INPUT / INVALID_WORKSPACE / INVALID_ADMISSION_METADATA | 受理前校验失败，不创建该任务 |
| get、wait、events 抛错 | TASK_NOT_FOUND | 查询不到该任务；events 的分页参数还须先合法 |
| events、list_tasks 抛错 | INVALID_PAGE | 视图、筛选、游标或页长非法 |
| 打开写宿主时抛错 | STORE_IN_USE | 同目录已有写宿主 |
| 打开写存储时抛错 | UNSUPPORTED_STORE_VERSION | 数据库版本不受支持，不自动降级或重建 |
| 提交、执行收尾或查询抛错 | STORE_UNAVAILABLE | 存储操作未可靠完成，不确认未提交的受理或终态 |
| failure.code | RESOURCE_BUSY | 已受理任务的具体工作被资源调度拒绝 |
| failure.code | BINDING_ERROR | 节点所需的声明产物或绑定不满足要求 |
| failure.code | PROGRAM_FAILED | 程序节点运行或输入输出处理失败，包含 node_key、node_run_id、stage（input、program 或 output）与公开的异常类别 |
| failure.code | NODE_FAILED | 节点输入适配、Agent 执行或输出提取发生未处理异常 |
| failure.code | WORKFLOW_FAILED | 条件选路、最终产物生成等工作流执行失败 |
| failure.code | CPU_WORKER_LOST / CPU_UNAVAILABLE | CPU 执行基础设施不可用，细节见资源限制规范 |

无效主题定义、资源容量或 Agent 组件声明可能分别抛出 ValueError、AgentConfigurationError；它们不是任务已受理后的失败记录。

普通 NODE_FAILED 包含 node_run_id、node_key、stage（input、agent 或 output）及公开的 reason 类别，不直接保存原异常文本。当 `stage=agent` 时，`reason` 统一收敛为公开安全枚举：

| `NODE_FAILED (stage=agent)` 的 `reason` | 含义 |
| --- | --- |
| `model_error` | 模型上游调用或工具绑定失败 |
| `assembly_error` | 节点内 `model_factory` 或 `AgentFactory` 组件组装失败 |
| `tool_error` | 工具执行期间未被 `handle_tool_error` 捕获的异常 |
| `framework_error` | Agent 图执行期除模型与工具调用之外的框架内部错误 |

`stage=input` 与 `stage=output` 继续保留受限的内置异常类名映射（`TimeoutError`、`OSError`、`ValueError`、`TypeError`、`LookupError`、`RuntimeError` 或 `UnhandledException`）。BINDING_ERROR 提供绑定定位，资源错误提供对应工作信息；不要假定所有 failure 都有相同字段。

程序等待已取消的上游 Future 时，回执记录 `PROGRAM_FAILED / program / dependency_cancelled` 和失败节点。宿主主动取消仍记录 cancelled，任务和节点截止仍按各自的超时代码处理。

### 5 层故障归因分类

运行库导出 `classify_failure(code=None, *, status=None, evaluation_status=None)` 与 `FAILURE_CATEGORIES`，并在 `TaskRecord.failure_category` 及全局观测摘要中向后兼容暴露稳定归因层：

| `failure_category` | 覆盖的失败码与终态 |
| --- | --- |
| `orchestration` | `BINDING_ERROR`、`PROGRAM_FAILED`、`WORKFLOW_FAILED` |
| `resource` | `RESOURCE_BUSY`、`CPU_WORKER_LOST`、`CPU_UNAVAILABLE` |
| `agent_runtime` | `NODE_FAILED` |
| `storage_host` | `STORE_UNAVAILABLE`、`STORE_IN_USE`、`UNSUPPORTED_STORE_VERSION`、宿主接管终态 `interrupted` |
| `guardrail_eval` | `TASK_TIMEOUT`、`NODE_TIMEOUT`、`RECURSION_LIMIT_EXCEEDED`、`TOKEN_BUDGET_EXCEEDED`、`TASK_CANCELLED`、主动取消终态 `cancelled`、`EVALUATION_FAILED` |

成功任务若仅独立终点评估失败（`evaluation_status=error`），其执行终态仍保持 `succeeded` 且 `TaskRecord.failure_category` 保持 `None`；调用 `classify_failure('EVALUATION_FAILED')` 或显式传入 `evaluation_status='error'` 返回 `guardrail_eval`。

工具可恢复错误经过对应中间件反馈后，Agent 可以继续执行并成功；未处理的节点失败阻止依赖它的后续执行。已发生的文件写入等副作用不自动回滚，也不通过自动重试重复执行。任务失败不等于此前没有发生外部操作。

## TASK-007 重启后的行为

取得写所有权的新宿主将旧 accepted 或 running 任务标为 interrupted，保留已有事件、节点记录和产物，不重跑节点。只读查询不会触发这一处理。

节点历史记录可能仍显示 running，不能据此判断原进程仍在执行；任务终态以 TaskRecord.status 为准。单 Agent 注入 checkpointer 的会话续接能力不等于工作流任务的重启续跑。

## TASK-008 可选终点评估

主题可声明异步 evaluator，接收已提交的执行终态 TaskRecord 快照，返回可公开的字符串回执。成功、失败和主动取消都由赢得终态提交的一方调用一次，评估状态独立保存。

| evaluation_status | 含义 |
| --- | --- |
| not_configured | 未配置评估器 |
| waiting | 执行尚未提交终态 |
| pending | 执行终态已提交，评估尚未收尾 |
| succeeded | 评估回执已提交 |
| error | 评估异常或返回非字符串，记录 evaluation.error，code 为 EVALUATION_FAILED |
| interrupted | 宿主接管了尚未完成的旧评估，不补调、不虚构回执 |

get 可以在评估 pending 时返回执行终态；wait 等待本宿主的评估收尾。评估失败不把执行成功改为失败，也不重跑节点。回执在保存前按凭据标签和 sensitive_values 脱敏。

在隔离环境中验收候选时，调用方分别记录执行终态和产物判定。已成功结束的任务也能因产物与固定预期不同而构成回归。[候选与基线对照回放](deployment.md#候选与基线对照回放)

## 验收依据

| 条款与条件 | 操作与预期结果 | 测试入口 |
| --- | --- | --- |
| TASK-001 正常退出 | 排空已受理工作后才释放所有权 | [test_normal_exit_drains_before_unlock](../../tests/workflows/test_02_recover_without_resume.py) |
| TASK-001 动态主题刷新 | 跨线程原子替换；无效注册保留旧集合；已进入受理的旧主题任务完成，新提交使用新集合 | [test_runtime_topic_refresh_is_atomic_across_threads](../../tests/test_deployment.py) |
| TASK-002 模型被阻塞 | submit 已返回 task_id，独立读者可查运行状态；放行后重开读取器取得同一结果 | [test_submit_before_model_release_and_read_after_reopen](../../tests/workflows/test_01_submit_and_read_task.py) |
| TASK-002 主题、输入或工作区无效 | 抛出对应错误，任务和事件表没有该次记录 | [test_rejects_before_acceptance](../../tests/workflows/test_01_submit_and_read_task.py) |
| TASK-002 相同输入再次提交 | 两个不同任务号，记录互不串用 | [test_distinct_ids_and_scoped_exclusive_pagination](../../tests/workflows/test_01_submit_and_read_task.py) |
| TASK-003 任务列表 | 同时刻排序稳定、过滤及游标绑定正确；翻页间插入新任务不重复旧页，只读查询保留未完成状态且 schema 不变 | [test_readonly_task_pages_filters_ties_and_concurrent_insert](../../tests/workflows/test_12_list_tasks.py) |
| TASK-004 受理／成功事务无法提交 | 不返回虚假受理，不暴露未提交成功 | [test_refused_acceptance_commit_has_no_handle_or_rows](../../tests/workflows/test_01_submit_and_read_task.py)、[test_refused_success_commit_readers_see_previous_state_and_events](../../tests/workflows/test_01_submit_and_read_task.py) |
| TASK-004 并发取消和保护策略 | 取消提交一次，wait 等待评估，超时、超步数与超预算各有对应失败码，同伴按自身策略执行 | [执行保护回归](../../tests/workflows/test_13_execution_protection.py) |
| TASK-005 输入绑定 | 模型只收到声明的上游产物，关联留在本任务 | [test_actual_model_receives_only_bound_summary_and_lineage_is_task_local](../../tests/workflows/test_04_bind_declared_outputs.py) |
| TASK-005 多分支 | 仅选中的分支执行，最后一个依赖完成后汇合一次 | [test_only_selected_models_enter_and_join_once_after_last_commit](../../tests/workflows/test_05_join_selected_branches.py) |
| TASK-006 工具纠错、节点失败和迟到分支 | 可恢复错误可继续；致命错误不污染同伴任务或重写终态 | [test_tool_correction_fatal_node_and_late_sibling_are_session_local](../../tests/workflows/test_09_contain_node_failures.py) |
| TASK-006 5 层故障归因与 `stage=agent` 安全枚举 | 5 类层级归因准确，可区分模型、组装、工具与框架故障且不泄露敏感异常 | [test_five_layer_runtime_scenarios_assign_failure_category](../../tests/workflows/test_09_contain_node_failures.py)、[test_agent_stage_failure_reasons_distinguish_origins_without_leaking_secrets](../../tests/workflows/test_09_contain_node_failures.py) |
| TASK-007 崩溃与接管 | 只读不恢复，写宿主标记中断且不重放 | [test_crash_read_only_then_takeover_without_replay](../../tests/workflows/test_02_recover_without_resume.py) |
| TASK-008 评估尚未结束 | get 返回已提交执行结果，wait 等回执，评估只执行一次 | [test_committed_snapshot_only_winner_evaluates_and_wait_drains](../../tests/workflows/test_10_record_terminal_evaluation.py) |
| TASK-008 插件抛错或返回错误类型 | 评估 error，原执行终态保持 | [test_plugin_errors_preserve_execution_and_do_not_log_private_details](../../tests/workflows/test_10_record_terminal_evaluation.py) |

实现依据：[公开返回类型](../../workflow_runtime/contracts.py)、[主题与输入声明](../../workflow_runtime/definition.py)、[运行入口](../../workflow_runtime/runtime.py)、[读取器](../../workflow_runtime/sqlite_store.py)。

完整门禁为 `python -m pytest -q`。其中[端到端检查](../../tests/workflows/test_11_verify_workflows_end_to_end.py)重复运行实际 Agent、工具、进程、持久化和独立读取路径，并拒绝错配的任务与工具证据。离线模型的工程验证不代表真实模型在任意业务上的质量；测试链接表示验收入口，实际运行结果以带版本依据的回执为准。
