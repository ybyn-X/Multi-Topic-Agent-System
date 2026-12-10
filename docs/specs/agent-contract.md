# Agent 组装与调用规范

适用于已实现的 AgentFactory、Agent 调用接口和下列内置组件。工作流任务的生命周期另见[任务执行规范](task-execution.md)；配置与运行步骤见[使用指南](agent-workflow-usage.md)。

## AGENT-001 配置输入

默认读取仓库 `config/agents/<name>/`。`config_dir` 指向包含 `agents/` 的配置根目录；名称只接受字母、数字、下划线和连字符。每个 Agent 提供 `config.toml` 和非空 `SOUL.md`。

| 配置项 | 输入与约束 | 缺省行为 |
| --- | --- | --- |
| `[model]` | 必填表，`ref` 为非空 Python 组件引用，其余参数用于构造模型 | 无默认模型声明 |
| `[tools]` | 工具名映射到 Python 引用字符串，或含 `ref` 的表；`kind="factory"` 显式调用工具工厂 | 空工具集合 |
| `[[middleware]]` | 按顺序声明中间件及构造参数 | 无 Agent 自定义中间件 |
| `skills` | 非空相对路径字符串的数组，路径相对于 Agent 配置目录，解析后不得重复 | 不附加技能 |
| `[metadata]` | 运行元数据表 | 空表 |

不接受其他顶层配置字段。SOUL 提供系统提示词，所选技能正文在组装时附加；是否能读取文件、导入组件和完成构造在创建时验证。默认配置及合并规则见 AGENT-003。

对于声明 `http_client` / `http_async_client` 构造参数的 BaseChatModel，工厂为未提供的客户端分别创建 `httpx.Client(trust_env=False)` / `httpx.AsyncClient(trust_env=False)`。`[model].openai_proxy` 仅用于设置这些客户端的代理；省略时直连，忽略 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` 及其小写形式，也不从 `OPENAI_PROXY` 读取代理。配置代理由工厂消费，不再交给模型重复创建客户端；非法代理直接报组装错误，不探测或回退。

通过 Python `AgentDefinition` 显式提供的客户端对象按原对象保留，其网络行为由调用方负责；只提供同步或异步一侧时，另一侧仍按上述配置创建。直接传入 `model_name` 模型实例不经过配置构造；没有 HTTP 客户端参数的模型和中间件按原声明组装。

## AGENT-002 发现、创建与调用

| 接口 | 返回与行为 |
| --- | --- |
| `AgentFactory(*, config_dir=None, scheduler=None, observer=None)` | 创建工厂；调度与观察对象可由工作流注入，组装结果统一为 StepEngine |
| `list_agents()` | 返回含 config.toml 的 Agent 目录名称，排序后的字符串元组；不实例化模型 |
| `describe(agent_name)` | 返回 AgentCapabilities：名称、模型引用、工具、延迟工具、中间件、技能与元数据声明；不导入组件，不保证组件可构造 |
| `create(agent_name, *, model_name=None)` | 加载声明并返回可调用 Agent；`model_name` 在此接口实际接受 BaseChatModel 实例，省略时按模型配置构造 |
| `AgentFactory.create_by_name(agent_name, *, model_name=None, config_dir=None, scheduler=None, observer=None)` | 便捷创建入口，可传配置根目录、模型实例及执行钩子 |
| `create_from_definition(definition, *, model_name=None)` | 按 AgentDefinition 创建组件，供显式组装或工作流节点复用 |
| `agent.invoke(input, config=None)` / `ainvoke(...)` | 同步／异步执行，返回 Agent 状态字典，通常从 messages 取得回复；不是 TaskRecord |
| `agent.stream(...)` / `astream(...)` | 同步／异步逐步返回模型和工具的状态更新；不等同于工作流持久化事件查询 |

对内置支持的 ChatOpenAI 驱动，同步 invoke 和 stream 使用同步 HTTP 客户端，可连续复用连接；ainvoke 和 astream 使用异步客户端。自定义模型仍按其原生驱动执行。配置引用的异步工具函数经协程驱动执行，等待其完成后才产生工具反馈。

独立调用 ChatOpenAI 时，`timeout_s` 到期后，`invoke` 或推进 `stream` 的调用方收到 `TimeoutError`。已发出的同步 HTTP 请求可以在后台收尾，其迟到响应不会成为该次调用的结果。

创建只组装 Agent，调用才执行模型和工具。输入采用状态字典，常用 `messages`；自定义中间件可能增加状态字段。声明非法、组件构造失败、实际工具重名或延迟工具不存在时，创建失败并抛出 AgentConfigurationError。组件组装异常附带结构化 `unit`（prompt / tools / middleware / model）和 `stage`，不根据异常消息里的关键词推断失败单元；配置解析等未进入组件组装的错误可不带这两个字段。运行期异常不承诺统一转换为该配置错误。

## AGENT-003 合并、顺序与隔离

配置根目录的 `defaults.toml` 只提供全局 middleware 和 metadata。Agent 以相同 `id` 原位替换默认中间件，或以 `id` 加 `disabled=true` 禁用它。禁用声明没有对应默认项、携带额外字段或写在 defaults.toml 中时，均报配置错误。同一份声明内不允许重复 id；未覆盖项保留，新增项排在后面，控制字段不传给组件构造器。

元数据同名键的优先级是调用配置高于 Agent 配置、高于全局默认值；缺失的 agent_name 由 StepEngine 补充。调用方传入的配置不被原地改写。不同 Agent 的运行状态与工具发现结果应保持隔离。

## AGENT-004 会话续接

每次调用使用独立状态，不维护按 `thread_id` 隐式恢复的会话缓存。多轮调用由调用方显式传入上一轮返回的 `messages` 与需要保留的状态字段；延迟工具发现状态同样由本次输入决定。引擎复制调用输入，不回写可复用消息模板。

会话历史的保存与工作区管理由外部调用方承担；[工作流宿主重启](task-execution.md)仍将未完成任务标记为 interrupted，不重跑节点。

## AGENT-005 内置文件与延迟发现组件

- `tools.filesystem` 要求调用方在 `configurable.workspace_root` 提供已存在目录。工具只接收目录内相对路径，拒绝父目录跳转、链接、junction 和 ADS；模型不能覆盖注入的工作区。
- 文本上限 1,000,000 字节，目录最多返回 200 项。写入默认不覆盖，精确替换必须唯一匹配，不自动创建目录。本地工具不提供恶意并发换路径防护或跨进程编辑冲突控制。
- DeferredMiddleware 隐藏指定工具 schema，工具仍由 Agent 持有；tool_research 的发现结果写入本次对话的 promoted_tools，后续模型请求可看到已发现工具。
- ToolErrorMiddleware 将其支持的文件和输入错误反馈给模型，不能将所有程序错误或框架中断一概视为可恢复错误。

本节的文件限制只适用于上述 filesystem 工具；CPU 工具的要求见[资源限制](resource-limits.md)，其他自定义工具需声明自己的契约。

## AGENT-006 白盒步进与执行边界

StepEngine 为每次模型与工具调用生成 WorkSpec。它是可直接 `json.dumps` 的纯数据字典，含 `work_id`、`kind`（model / tool）、`task_id`、`node_run_id`、`step_index`、`timeout_s`、`token_budget` 和 `request`。模型输入描述包括 system、序列化 messages 与 tools；工具输入描述包括工具名、调用号与参数。活的模型、工具、可调用函数和线程对象不进入描述。独立执行器负责解析描述与实际调用，工作流可注入具有 I/O 和 CPU 限额的调度器。

模型适配器支持 BaseChatModel 及其标准工具绑定，显式处理缓存和实际生成；不再递归拆解任意 RunnableSequence / RunnableParallel。配置中间件实现 `agent_factory.middleware.AgentMiddleware` 的显式模型、工具钩子，状态更新由引擎合并。内置待办工具使用 `middleware.todo:TodoListMiddleware`，工具运行上下文与状态更新分别由 `tools.ToolRuntime`、`tools.ToolUpdate` 表示。

每次调用的 `recursion_limit` 限制模型步数。同一步的多个工具可并行执行，各自拿到独立状态快照，状态更新按模型声明的调用顺序合并。工具反馈进入下一步 messages；工具完成与后续模型实际收到反馈分别记录。未处理异常及执行控制失败保持失败语义，不得被错误处理中间件伪装为成功。持久化白盒上下文、敏感信息和故障坐标由[事件规范](event-query.md)定义。

## 验收依据

| 条款与场景 | 可观察结果 | 测试入口 |
| --- | --- | --- |
| AGENT-001 模型网络 | 环境代理不影响工厂客户端，显式代理供同步与异步实际请求使用，自定义客户端保持不变 | [模型代理契约与本机 HTTP 验收](../../tests/test_component_loading.py) |
| AGENT-001 非法声明 | 创建阶段失败，不静默忽略字段 | [test_invalid_agent_config_fails_early](../../tests/test_agent_config.py) |
| AGENT-002 仅读取声明 | describe 不导入组件 | [test_describe_does_not_import_components](../../tests/test_factory_composition.py) |
| AGENT-002 创建后调用 | 创建完成后，invoke 执行模型—工具—模型 | [test_create_assembles_and_invoke_runs_model_tool_model](../../tests/test_agent_factory.py) |
| AGENT-003 覆盖默认项 | 替换位置不变、禁用项移除 | [test_middleware_disable_and_replace_in_place](../../tests/test_factory_composition.py) |
| AGENT-003、004 元数据及会话 | 调用配置优先，不同会话状态隔离 | [test_metadata_and_session_isolation](../../tests/test_factory_composition.py) |
| AGENT-006 JSON 工作边界与工具并行 | 请求可序列化，实际调用与缓存区分，同批工具独立状态并稳定合并 | [白盒引擎门禁](../../tests/test_step_engine.py) |
| AGENT-005 工作区写入 | 越界与不允许的覆盖被拒绝 | [test_workspace_contract_and_write_safety](../../tests/test_general_agent.py) |
| AGENT-005 延迟发现 | 发现前不暴露 schema，发现后可调用 | [test_deferred_tools_hide_schema_until_tool_research_promotes_them](../../tests/test_extended_architecture.py) |

输入校验见[configuration](../../agent_factory/configuration.py)，创建与调用见[factory](../../agent_factory/factory.py)、[StepEngine](../../agent_factory/step_engine.py)。表中场景不代表所有插件行为或流式输出形态都已覆盖。
