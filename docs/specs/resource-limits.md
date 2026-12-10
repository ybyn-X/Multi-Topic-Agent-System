# 工作流资源限制规范

适用于已实现的 RuntimeLimits、工作流 I/O 调度和受信 CPU 工具。任务接口与终态见[任务执行规范](task-execution.md)，执行事件的查询方式见[事件查询规范](event-query.md)。

## RESOURCE-001 容量配置

`open_runtime(..., limits=None)` 保留模型和普通工具原有调用行为，不启用这组调度限额；CPU 工具需要显式提供 RuntimeLimits。配置对象的字段如下：

| 字段 | 输入约束 | 默认值 |
| --- | --- | --- |
| io_active_limit | 正整数，同一宿主正在执行的 I/O 工作数上限 | 必填 |
| io_queue_limit | 非负整数，等待 I/O 执行位的工作数上限 | 必填 |
| cpu_active_limit | 正整数；Windows 不得超过 61 | 1 |
| cpu_queue_limit | 非负整数 | 0 |

布尔值不作为整数容量接受。非法容量在 RuntimeLimits 构造时抛出 ValueError。I/O 与 CPU 分别管理容量；这些值不表示可提交任务总数、Token 限额或服务商侧并发数。

## RESOURCE-002 准入、等待与过载

- 程序节点复用相同的资源容量。同步函数在线程中执行，异步函数在事件循环执行，注册为 `cpu_tool` 的函数使用受信 CPU 进程池并要求 RuntimeLimits。
- 模型和普通工具的实际调用共享宿主 I/O 容量，不在整个 Agent.ainvoke 外面占用一个名额。原生异步调用保持异步，标准同步回退使用共享线程池。
- 无空闲执行位时按 FIFO 排队；等待容量为零表示不等待。执行位和等待位均满时，该工作在提交到执行器前被拒绝。
- 过载发生在已受理任务内部：原 task_id 最终可查到 failed，failure.code 为 RESOURCE_BUSY，并包含资源、阶段和 work_id 等定位字段；不能把它改写成另一个任务或工具成功反馈。资源调度失败码（`RESOURCE_BUSY`、`CPU_WORKER_LOST`、`CPU_UNAVAILABLE`）统一归入 `resource` 归因层，见[5 层故障归因分类](task-execution.md#5-层故障归因分类)。
- 取消排队工作可释放等待位；已经启动的同步线程或 CPU 核必须执行结束才释放相应执行位。取消等待方不等于停止实际工作。同步中间件的 handler 在取消后关闭；宿主关闭时仍等待实际 wrapper 线程及已进入的 handler 清理完成，再关闭事件存储。
- 任务主动取消、任务或节点超时会通知异步工作退出，调度器在异步调用退出时把执行位交给下一位等待者。Token 预算按任务在所有节点间累计，超限后阻止后续模型和工具开始，已在执行的外部调用可能继续产生用量。配置和失败码见[执行保护](task-execution.md#task-004-执行状态)。
- StepEngine 为每次模型与工具调用生成纯数据 WorkSpec，工作流 WorkScheduler 依据描述选择 I/O 或 CPU 执行通道。WorkSpec 的 `timeout_s` 携带实际剩余时限，取单步时限与任务 / 节点绝对截止时间中的最短值，不会在每一步重置整段任务预算。实际模型与工具保存在独立执行器中；不递归拆解 Runnable 组合容器，也不把整个 Agent 循环当作单次资源工作。

## RESOURCE-003 CPU 工具输入与失败

CPU 工具通过配置指定 `workflow_runtime.cpu_tools:cpu_tool` 和受信 kernel 引用。模型只能提供已注册工具的参数，不能选择新的 Python 导入路径。

kernel 必须是可导入的同步顶层函数，参数有名称和类型注解，接受并返回 JSON 值。禁止保留参数名 runtime；额外字段、类型不匹配以及不能生成完整参数 schema 的声明应被拒绝。工具在宿主完成准入后才进入 spawn 进程池。

CPU 程序节点在子进程内只编码声明的输出字段，成功后由宿主解码。返回值缺字段或含非有限数值时，完成事件记录 `failure_phase=encode_result`，节点记录输出契约失败。核函数抛错记录 `failure_phase=kernel`。Agent 调用 CPU 工具时继续编码完整工具结果。

进程失联时保留结构化失败和 failure_phase，不自动重放工作；宿主需关闭并重新打开才能使用新的进程池。无法确认核函数执行时长时，execution_ns 为 null，并给出 execution_missing_reason。进程池执行的是受信代码，不提供安全沙箱隔离。

## RESOURCE-004 可观察计时

按 work_id 关联 work.queued（如发生等待）、work.admitted、work.finished 或 work.rejected。完成事件中的计时单位为纳秒：

| 字段 | 含义 |
| --- | --- |
| queue_ns | 到达调度器至取得执行位的等待时间 |
| dispatch_ns | 取得执行位至宿主收回结果的时间，可能包含线程／进程调度及传输 |
| execution_ns | 实际客户端或工具入口至返回；CPU 工作为核函数入口至返回，无法测得时为 null |
| step_index | 白盒模型步编号；同一步中的工具工作沿用该编号，并通过各自 work_id 区分 |

程序节点的 `work.finished` 带独立工作标识，即使没有模型轮次也计入节点累计值。没有排队时 `queue_ns` 为 0，未启用限额且没有测量时返回 null。

这些值不表示模型服务商内部推理耗时；每次模型或工具工作有独立 work_id。SQLite 写入不占用上述 I/O 名额，写入失败仍遵守任务规范中的持久化约定。

调度器提供只读瞬时容量快照（`IODispatch.snapshot()`、`CPUDispatch.snapshot()` 及 `WorkflowRuntime.resource_snapshot()`），返回当前 `active`、`queued`、`active_limit`、`queue_limit`；读取仅访问宿主事件循环内的瞬时计数，不抢调度锁、不阻塞准入或执行推进。未启用限额时 `resource_snapshot()` 对应项为 `None`。

## 验收依据

| 条款与场景 | 可观察结果 | 测试入口 |
| --- | --- | --- |
| RESOURCE-001 非法容量 | 构造失败，不能悄悄转换浮点数或布尔值 | [test_runtime_limits_require_integer_capacities](../../tests/workflows/test_06_handle_io_overload.py)、[test_cpu_active_limit_honors_platform_process_pool_maximum](../../tests/workflows/test_07_isolate_cpu_work.py) |
| RESOURCE-002 一个执行位、一个等待位 | A 执行、B 等待、C 原任务过载失败 | [test_three_sessions_rejected_before_submission_on_original_task](../../tests/workflows/test_06_handle_io_overload.py) |
| RESOURCE-002 取消已启动线程 | 调用方取消后实际工作仍占位，直到返回 | [test_cancel_waiter_recovers_queue_but_cancel_started_thread_does_not_recover_active_slot](../../tests/workflows/test_06_handle_io_overload.py) |
| RESOURCE-003 I/O 与 CPU 相互占满 | 另一类资源仍能执行，结果来自子进程 | [test_agent_in_both_saturation_orders_and_model_receives_child_result](../../tests/workflows/test_07_isolate_cpu_work.py) |
| RESOURCE-003 进程失联 | 不重放，未知核耗时不伪装成零 | [test_lost_worker_has_unknown_kernel_timing_and_is_never_replayed](../../tests/workflows/test_07_isolate_cpu_work.py) |
| RESOURCE-004 排队与执行计时 | 人为排队延迟不被算作实际执行耗时 | [test_fifo_handoffs_exclude_controlled_queue_delay_from_execution](../../tests/workflows/test_06_handle_io_overload.py) |
| RESOURCE-004 实时水位快照 | 占满 I/O 执行位并排队时准确反映 `active`/`queued` 且不阻塞任务推进 | [test_status_reports_live_io_watermarks_without_blocking_execution](../../tests/test_service_observability.py) |

实现入口：[WorkScheduler](../../workflow_runtime/work.py)、[dispatch](../../workflow_runtime/dispatch.py)、[CPU 工具注册](../../workflow_runtime/cpu_tools.py)。
