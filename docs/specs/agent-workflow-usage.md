# Agent 与工作流使用指南

本文提供配置与操作路径。Agent 的参数和组件规则见[组装规范](agent-contract.md)，任务状态和错误见[任务执行规范](task-execution.md)，并发容量见[资源限制](resource-limits.md)，日志查询见[事件规范](event-query.md)。所有命令从仓库根目录执行。

## 1. 准备环境

按[项目 README](../../README.md)创建并激活 Python 3.12+ 虚拟环境，使用 constraints.txt 安装依赖。离线示例不需要模型密钥。

如需运行配置中的 OpenAI 模型，安装可选依赖，并在运行环境设置 OPENAI_API_KEY：

```powershell
python -m pip install -c constraints.txt -e ".[chat]"
```

凭据由运行环境提供，不写入 Agent 配置或文档。

## 2. 先运行一个工作流任务

```powershell
python -m examples.single_node_workflow
```

示例使用本地脚本模型，通过真实 Agent 和工作流执行，展示先取得任务号、在模型放行前查询状态、完成后重开读取器取得结果。用它确认提交、等待和持久化读取的基本路径。

再运行完整示例：

```powershell
python -m examples.verify_workflows_end_to_end
```

示例打印不同任务的结果与事件数量，包含并行写文件、SHA-256 校验、独立读取，以及一个预期的失败任务。故障任务显示 failed 是该场景的预期结果；是否通过以整个命令的退出结果和断言为准。

## 3. 定义并运行 Agent

每个 Agent 在 `config/agents/<name>/` 提供 config.toml 和 SOUL.md。以下是 general 的配置示例，字段约束及默认值统一见组装规范 AGENT-001 至 AGENT-003：

```toml
[model]
ref = "langchain_openai:ChatOpenAI"
model = "gpt-4.1-mini"
temperature = 0.2

[tools]
list_directory = "tools.filesystem:list_directory"
read_file = "tools.filesystem:read_file"
write_file = "tools.filesystem:write_file"
str_replace = "tools.filesystem:str_replace"
tool_research = "tools.tool_research:tool_research"

[[middleware]]
ref = "middleware.tool_errors:ToolErrorMiddleware"

[[middleware]]
ref = "middleware.deferred_middleware:DeferredMiddleware"
deferred_names = ["write_file", "str_replace"]

[[middleware]]
ref = "langchain.agents.middleware:TodoListMiddleware"
```

SOUL.md 写入该 Agent 的系统提示词。需要 skills 时，顶层数组写在第一个 TOML 表之前；中间件覆盖和元数据优先级按组装规范处理。

运行内置 Agent 前，准备已存在的工作目录和输入文件：

```powershell
python main.py --workspace C:/work/my-task "读取 notes.txt，整理为 summary.md 并回读验证"
```

也可从 Python 调用：

```python
from agent_factory import AgentFactory

agent = AgentFactory.create_by_name("general")
result = agent.invoke(
    {"messages": [("user", "读取 notes.txt，整理摘要到 summary.md")]},
    config={
        "configurable": {"workspace_root": "C:/work/my-task"},
        "recursion_limit": 50,
    },
)
print(result["messages"][-1].content)
```

更换配置根目录使用 config_dir；离线模型实例通过 model_name 传入。创建 Agent 与提交工作流任务的返回类型不同，分别见组装规范 AGENT-002 和任务规范 TASK-002、TASK-003。

## 4. 按场景选择示例

| 想验证什么 | 运行命令 | 对应规则 |
| --- | --- | --- |
| 条件分支与汇合 | `python -m examples.selected_branches` | 任务规范 TASK-005 |
| 模型和工具过载 | `python -m examples.io_overload` | 资源规范 RESOURCE-001、002 |
| CPU 工具进程隔离 | `python -m examples.cpu_isolation` | 资源规范 RESOURCE-003、004 |
| 工具纠错、节点失败及同伴任务隔离 | `python -m examples.contain_node_failures` | 任务规范 TASK-006 |
| 独立的终点评估与接管 | `python -m examples.terminal_evaluation` | 任务规范 TASK-007、008 |

新增主题时，参考[单节点示例](../../examples/single_node_workflow.py)声明 WorkflowDefinition、NodeSpec、输入输出适配器，再通过 open_runtime 注册。执行顺序和模块职责见[任务运行架构](../architecture/task-runtime.md)。自定义启动脚本使用 CPU 进程池时，以 `if __name__ == '__main__':` 保护入口。

接入查询界面时，先用 task_id 调 get 取得当前快照，需要等待完成时用 wait；读取事件时按事件规范 EVENT-001 传入视图和游标。字段、错误以及 pending 评估的含义以规范为准。

## 5. 为单 Agent 注入会话存储

以下示例在同一进程内用同一个 thread_id 续接会话，适用范围与隔离责任见组装规范 AGENT-004：

```python
from agent_factory import AgentFactory, LangChainBuilder
from langgraph.checkpoint.memory import InMemorySaver

agent = AgentFactory(builder=LangChainBuilder(checkpointer=InMemorySaver())).create("shipping")
config = {"configurable": {"thread_id": "order-42"}}
agent.invoke({"messages": [("user", "商品小计 120 元")]}, config=config)
agent.invoke({"messages": [("user", "再解释一下规则")]}, config=config)
```

该示例需要模型依赖和凭据。工作流任务重启后的行为另由任务规范 TASK-007 定义。

## 验证入口

修改实现后运行 `python -m pytest -q`。端到端门禁为 `python -m pytest -q tests/workflows/test_11_verify_workflows_end_to_end.py`，跨平台 CI 要求它被实际收集且未跳过。

本指南的普通 Python、TOML 和命令行代码块用于使用说明，不由文档检查器自动执行。直接执行的文档断言目前见[知识检查 CLI](knowledge-cli.md)，运行库行为由各规范关联的测试验证。
