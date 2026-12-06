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

## AGENT-002 发现、创建与调用

| 接口 | 返回与行为 |
| --- | --- |
| `AgentFactory(*, config_dir=None, builder=None)` | 创建工厂；未提供 builder 时使用 LangChainBuilder |
| `list_agents()` | 返回含 config.toml 的 Agent 目录名称，排序后的字符串元组；不实例化模型 |
| `describe(agent_name)` | 返回 AgentCapabilities：名称、模型引用、工具、延迟工具、中间件、技能与元数据声明；不导入组件，不保证组件可构造 |
| `create(agent_name, *, model_name=None)` | 加载声明并返回可调用 Agent；`model_name` 在此接口实际接受 BaseChatModel 实例，省略时按模型配置构造 |
| `AgentFactory.create_by_name(agent_name, *, model_name=None, config_dir=None, builder=None)` | 便捷创建入口，可传配置根目录、builder 和模型实例 |
| `create_from_definition(definition, *, model_name=None)` | 按 AgentDefinition 创建组件，供显式组装或工作流节点复用 |
| `agent.invoke(input, config=None)` / `ainvoke(...)` | 同步／异步执行，返回 Agent 状态字典，通常从 messages 取得回复；不是 TaskRecord |
| `agent.stream(...)` / `astream(...)` | 同步／异步返回框架流式输出；不等同于工作流持久化事件查询 |

创建只组装 Agent，调用才执行模型和工具。输入采用框架状态字典，常用 `messages`；自定义中间件可能增加状态字段。声明非法、组件构造失败、实际工具重名或延迟工具不存在时，创建失败并抛出 AgentConfigurationError。运行期异常不承诺统一转换为该配置错误。

## AGENT-003 合并、顺序与隔离

配置根目录的 `defaults.toml` 只提供全局 middleware 和 metadata。Agent 以相同 `id` 原位替换默认中间件，或以 `id` 加 `disabled=true` 禁用它。禁用声明没有对应默认项、携带额外字段或写在 defaults.toml 中时，均报配置错误。同一份声明内不允许重复 id；未覆盖项保留，新增项排在后面，控制字段不传给组件构造器。

元数据同名键的优先级是调用配置高于 Agent 配置、高于全局默认值；缺失的 agent_name 由包装层补充。调用方传入的配置不被原地改写。不同 Agent 的运行状态与工具发现结果应保持隔离。

## AGENT-004 会话续接

默认不注入 checkpointer，新调用不自动保存并恢复上次会话。调用方可通过 LangChainBuilder 注入 checkpointer，并以 `configurable.thread_id` 选择会话。同一 ID 续接，不同 ID 隔离；共享 checkpointer 时由调用方保证 ID 不冲突。

InMemorySaver 仅保存进程内状态。该机制不改变[工作流宿主重启](task-execution.md)将未完成任务标记为 interrupted、且不重跑节点的约定。

## AGENT-005 内置文件与延迟发现组件

- `tools.filesystem` 要求调用方在 `configurable.workspace_root` 提供已存在目录。工具只接收目录内相对路径，拒绝父目录跳转、链接、junction 和 ADS；模型不能覆盖注入的工作区。
- 文本上限 1,000,000 字节，目录最多返回 200 项。写入默认不覆盖，精确替换必须唯一匹配，不自动创建目录。本地工具不提供恶意并发换路径防护或跨进程编辑冲突控制。
- DeferredMiddleware 隐藏指定工具 schema，工具仍由 Agent 持有；tool_research 的发现结果写入本次对话的 promoted_tools，后续模型请求可看到已发现工具。
- ToolErrorMiddleware 将其支持的文件和输入错误反馈给模型，不能将所有程序错误或框架中断一概视为可恢复错误。

本节的文件限制只适用于上述 filesystem 工具；CPU 工具的要求见[资源限制](resource-limits.md)，其他自定义工具需声明自己的契约。

## 验收依据

| 条款与场景 | 可观察结果 | 测试入口 |
| --- | --- | --- |
| AGENT-001 非法声明 | 创建阶段失败，不静默忽略字段 | [test_invalid_agent_config_fails_early](../../tests/test_agent_config.py) |
| AGENT-002 仅读取声明 | describe 不导入组件 | [test_describe_does_not_import_components](../../tests/test_factory_composition.py) |
| AGENT-002 创建后调用 | 创建完成后，invoke 执行模型—工具—模型 | [test_create_assembles_and_invoke_runs_model_tool_model](../../tests/test_agent_factory.py) |
| AGENT-003 覆盖默认项 | 替换位置不变、禁用项移除 | [test_middleware_disable_and_replace_in_place](../../tests/test_factory_composition.py) |
| AGENT-003、004 元数据及会话 | 调用配置优先，不同会话状态隔离 | [test_metadata_and_session_isolation](../../tests/test_factory_composition.py) |
| AGENT-005 工作区写入 | 越界与不允许的覆盖被拒绝 | [test_workspace_contract_and_write_safety](../../tests/test_general_agent.py) |
| AGENT-005 延迟发现 | 发现前不暴露 schema，发现后可调用 | [test_deferred_tools_hide_schema_until_tool_research_promotes_them](../../tests/test_extended_architecture.py) |

输入校验见[configuration](../../agent_factory/configuration.py)，创建与调用见[factory](../../agent_factory/factory.py)、[agent](../../agent_factory/agent.py)。表中场景不代表所有插件行为或流式输出形态都已覆盖。
