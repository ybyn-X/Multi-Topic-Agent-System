# 从提交任务到执行结束

## 职责与范围

一次提交涉及四项职责。调度决定哪个节点可以执行，资源管理决定其中一次具体调用何时可以开始。保存状态和记录证据贯穿整个过程。

| 职责 | 输入 → 交付 | 失败边界与扩展入口 |
| --- | --- | --- |
| 组装 Agent | Agent 声明及配置的组件 → 可调用的 Agent。工厂解析组件，直接创建唯一白盒 StepEngine。 | 配置或组件无效时报告组装错误。新增工具、技能和中间件从现有配置接入。[工厂](../../agent_factory/factory.py) · [StepEngine](../../agent_factory/step_engine.py) |
| 运行工作流 | 已注册的主题与任务输入 → 受理成功后交付任务号，按显式绑定执行节点，生成任务结果。 | 节点失败会阻止依赖它的后续执行。新增主题声明节点、连接与输入输出。[定义](../../workflow_runtime/definition.py) · [编译器](../../workflow_runtime/compiler.py) · [运行器](../../workflow_runtime/runtime.py) |
| 管理资源 | 启用限额后的模型或工具调用 → 获准执行、排队或拒绝。I/O 与 CPU 分别计量。 | 容量耗尽按约定报告过载。新工具接入相应调用路径，受信 CPU 核使用进程池。[调度](../../workflow_runtime/dispatch.py) · [白盒工作描述](../../agent_factory/work.py) · [CPU 工具](../../workflow_runtime/cpu_tools.py) |
| 保存与查询 | 状态变化、节点产物与调用事件 → 按任务号查询已提交状态和关联证据。 | 受理写入失败时调用方拿不到任务号。新增证据沿用任务、节点和调用标识，只读查询与宿主接管各有入口。[存储](../../workflow_runtime/sqlite_store.py) · [日志](../../workflow_runtime/journal.py) · [证据采集](../../workflow_runtime/evidence.py) · [写宿主所有权](../../workflow_runtime/ownership.py) |

Agent 节点在执行处调用 AgentFactory。程序节点按当前主题注册的名称取得函数，直接把绑定字段作为关键字参数交给 I/O 或 CPU 执行器；两类节点共用图调度、节点状态与产物记录。同步程序在线程交回结果前冻结声明的 JSON 字段，异步程序在返回后首次让出事件循环前完成同一处理。CPU 程序在进程边界序列化结果。工作流专用的资源与证据组件通过 scheduler、observer 注入接口接入，工厂也可独立用于单个 Agent。同步中间件等待下一层处理器时使用按嵌套位置分开的线程池，模型、工具和 SQLite 读取仍可获得自己的执行线程。取消会关闭中间件的后续调用入口。宿主持有仍在运行的工作，关闭前等待其结束。独立调用在后台线程退出后可释放本轮事件循环，复用同一 Agent 不会累积已关闭的循环。[节点执行注入](../../workflow_runtime/agent_binding.py)

公共接口和行为承诺见[任务执行规范](../specs/task-execution.md)，安装、配置和调用示例见[使用指南](../specs/agent-workflow-usage.md)。

## 一次任务的执行流程

[单机部署入口](../specs/deployment.md)位于 `task_service`，作为库的调用方运行一个长期存活的宿主。它发现并验证 Agent 组件，仅注册 `config_dir/topics/*.toml` 与 `workflow_modules` 显式声明的 Topic，将 HTTP 提交和查询交给现有运行器。`task_service/registry.py` 负责私有配置副本与完整组装校验，`reload_boundary.py` 明确热重载和启动配置边界；运行器的 `sync_topics` 只负责校验并原子替换主题集合。服务在同一事件循环内切换默认主题和查询摘要，已进入受理的任务持有旧版本。工厂与运行库均可继续独立使用。`task_service/observability.py` 将只读列表、事件和概览暴露给 HTTP，并以持久事件轮询实现 SSE；终态后排空事件尾页，客户端断开和宿主关闭时清理流请求。

[常驻服务启动器](../../deploy/start.py)属于部署层（`installer`）。它可以导入服务层来启动应用；服务层保持独立，不可反向导入部署层。

```text
调用方 submit(topic, inputs)
  → 校验输入，创建并保存任务，返回 task_id
  → 按 WorkflowDefinition 的依赖调度节点
  → 根据显式绑定构造节点输入
  → 程序节点：取受信注册的实现，进入 I/O 调用或 CPU 进程池
    Agent 节点：AgentFactory 加载组件并创建 StepEngine
              → StepEngine.ainvoke 生成模型 / 工具调用的 WorkSpec
              → 调度器准入，执行器调用模型或工具，观察器记录上下文与结果
              → 将工具反馈写入下一步模型消息，直到完成
  → 提取并保存节点产物，调度已选分支及汇合节点
  → 保存任务终态，执行可选终点评估
```

工厂只完成组装，`ainvoke` 才开始执行。每次模型和工具调用构造可直接 JSON 序列化的 WorkSpec；模型实例、工具对象和可调用函数留在执行器中，不进入工作描述。Agent 节点默认重新组装组件，输入适配器和输出提取器决定节点收到什么、保存什么。例如[报告主题](../../examples/release_topic.py)先确认标签，再并行写文件与计算 SHA-256 校验值，最后汇合结果。

## 数据与状态

服务层验证会话标识，通过 `runtime.submit(..., admission_metadata=...)` 交给运行器；运行器在受理前复制并脱敏 JSON 元数据，生命周期层将其与任务行一起写入 `task.accepted`。查询投影仍由服务层承担，运行层不管理 Session、轮次历史或跨任务上下文。此扩展沿用原有保存与查询职责及导入方向，避免事后补写关联事件造成全景拆链。

- 主题声明输入字段、节点、依赖与最终产物。节点接收任务输入和显式绑定的上游产物，不隐式继承整个聊天状态。
- [bindings](../../workflow_runtime/bindings.py)负责输入绑定；[agent_binding](../../workflow_runtime/agent_binding.py)复制传入的消息对象，防止运行状态和消息变更写回可复用模板。
- SQLite 保存任务、节点声明产物和有序事件；读取器按 task_id 查询已提交状态，也支持按状态和主题读取任务摘要分页及活跃任务计数，不获取写宿主所有权或触发恢复。任务列表使用受理时间与任务号的倒序游标，每页独立读取当前快照。
- 程序事件、白盒上下文与模型反馈证据通过任务、节点、工具调用和轮次关联。显式观察器将每步输入、结果与四维诊断写入现有 events 表，读取器按 task_id / node_run_id / step_index 检索。模型反馈表示文本进入客户端调用，不代表服务商内部处理或隐藏推理。
- 运行输入包括配置、SOUL、技能和任务数据。`docs/` 用于开发知识导航，不自动注入模型。

## 并发与失败

- 编译器按拓扑层组织静态条件图，只有已选分支参与执行和数据绑定；汇合依赖由实际选路确定。
- 启用资源限额后，在实际模型与工具调用处准入。I/O 使用异步调用或共享线程池；受信 CPU 核通过 spawn 进程池执行，进程池不作为安全沙箱。
- 节点失败按依赖关系阻止后续执行；其他任务独立推进，迟到结果不能覆盖已有终态，已发生的文件等副作用不自动回滚。
- 主动取消把任务与仍在运行的节点一起提交为 cancelled，后台协程随后收尾。每次受理各自持有执行保护状态，各节点共享本任务的 Token 计数。工作流图与节点 Agent 都接收配置的步数上限。详见[执行保护](../specs/task-execution.md#task-004-执行状态)。
- 同一数据目录只允许一个写宿主。[宿主接管](../../workflow_runtime/host.py)将旧的未完成任务标记为 interrupted，不重跑节点。终点评估有独立状态，其失败不改变执行终态。

## 扩展方式

- 新增 Agent：声明模型、提示词、工具、中间件和技能，由现有工厂组装。
- 新增工具或中间件：实现组件并通过配置与显式步进钩子接入，保持资源调度与事件采集有效。
- 新增主题：声明节点、输入输出适配器和依赖绑定，复用工作流运行层。涉及新的调度、状态或恢复语义时，同步更新架构、规范和相关决策。

一项职责内部增长时，先在该职责下拆分实现。需要新职责、改变依赖方向或行为承诺时，在实施前由开发者决定，重要取舍记入 ADR。例如让中断的任务重跑，会改变恢复约定及外部写入次数，属于需要单独决定的能力。[任务边界与交付对照](../plans/README.md#任务边界与交付对照)

## 验证与依据

运行 `python -m pytest -q tests/test_architecture_boundaries.py` 可检查当前工作区。[分层清单](import-layers.toml)的 `modules` 给出顶层 Python 名称的归属，`allow` 给出每层可以直接导入的其他层。反向关系由同一份清单推得。这里的层用于约束源码导入。调度、资源管理和保存证据在业务上有不同职责，目前同属运行库层。

1. 新增顶层生产包或根模块须登记所属层。结构检查在 Git 检出中枚举已跟踪和未忽略的新 Python 源码，覆盖尚未加入打包配置的目录，以及独立部署脚本。普通子模块继承顶层归属。在当前平铺布局中，开发用的 docs、examples、scripts 和 tests 目录默认排除。删除或改名时，清单中失去源码的登记也会报错。
2. 同层可以直接导入。跨层仅允许清单列出的方向，许可不会沿调用链传递。例如服务层可以直接调用运行库；运行库反向导入服务层会报出文件、行号及两端层名。新增方向前，先给开发者说明原边界、替代方案及影响。决定复用已有层时登记归属即可；决定新增一层时还需写出该层的许可，空列表表示没有对外直接导入。[决策依据](adr/0006-explicit-layer-dependencies.md)
3. 全仓库生产代码禁止调用 `create_agent`，不再为 Builder 保留例外。Agent 节点通过 AgentFactory 创建 StepEngine；组装层仅声明调度、执行和观察协议，工作流层注入具体实现。
4. 生产代码不得直接导入开发用目录。示例与测试可以导入生产组件。

结构测试识别 Python 的静态导入，以及通过导入名、别名或模块属性直接调用组装函数的代码。配置中的 `workflow_runtime.cpu_tools:cpu_tool` 由插件加载器解释，沿用现有扩展机制。动态加载、包内职责变化及修改许可的理由由开发者审查。任务隔离、资源准入和反馈证据通过运行任务验证。[结构测试](../../tests/test_architecture_boundaries.py) · [并发隔离](../../tests/workflows/test_03_isolate_concurrent_sessions.py) · [资源准入](../../tests/workflows/test_06_handle_io_overload.py) · [反馈证据](../../tests/workflows/test_08_compare_program_model_views.py)

各行为对应的测试入口集中在[任务执行规范](../specs/task-execution.md)。[端到端门禁](../../tests/workflows/test_11_verify_workflows_end_to_end.py)串联真实 Agent 组装、工具、子进程、故障隔离与独立读取，并验证错配证据不会被当作成功。

本篇描述可从实现与测试核对的当前结构。重要设计取舍按 [ADR 规则](adr/README.md)记录，缺少明确依据的选型原因保持待确认。
