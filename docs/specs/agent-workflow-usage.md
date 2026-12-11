# Agent 与工作流使用指南

本文提供配置与操作路径。Agent 的参数和组件规则见[组装规范](agent-contract.md)，任务状态和错误见[任务执行规范](task-execution.md)，并发容量见[资源限制](resource-limits.md)，日志查询见[事件规范](event-query.md)。所有命令从仓库根目录执行。

节点失败和显式质量退回可触发无工具监察 Agent。运行 `python -m examples.inspect_failures` 可复核一次断开重连及调查结论。生产消费者及证据查询见[事件监察](event-query.md#event-006-失败与质量退回的监察)。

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
ref = "middleware.todo:TodoListMiddleware"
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

同步调用 ChatOpenAI 时，可在上述 `config` 中设置 `timeout_s`（秒）限制每次模型调用的等待时间。用 `stream` 时应在迭代更新的代码处处理 `TimeoutError`。模型调用行为见[组装规范 AGENT-002](agent-contract.md#agent-002-发现创建与调用)。

更换配置根目录使用 config_dir；离线模型实例通过 model_name 传入。创建 Agent 与提交工作流任务的返回类型不同，分别见组装规范 AGENT-002 和任务规范 TASK-002、TASK-003。

## 4. 按场景选择示例

| 想验证什么 | 运行命令 | 对应规则 |
| --- | --- | --- |
| 条件分支与汇合 | `python -m examples.selected_branches` | 任务规范 TASK-005 |
| 模型和工具过载 | `python -m examples.io_overload` | 资源规范 RESOURCE-001、002 |
| CPU 工具进程隔离 | `python -m examples.cpu_isolation` | 资源规范 RESOURCE-003、004 |
| 工具纠错、节点失败及同伴任务隔离 | `python -m examples.contain_node_failures` | 任务规范 TASK-006 |
| 独立的终点评估与接管 | `python -m examples.terminal_evaluation` | 任务规范 TASK-007、008 |

受信 Python 主题可组合确定性程序与 Agent。运行 `python -m examples.mixed_nodes` 可查看 `read → process → check` 各节点的持久化输出。第一次读取样本 `amber`，第二次将同名读取函数替换成大写转换，验收程序分别收到 `amber` 与 `AMBER`。示例使用离线回声模型，验收函数在子进程中执行。[完整示例](../../examples/mixed_nodes.py)

用 `ProgramNode(node_key, program_name, input_bindings, output_fields)` 声明程序节点。在 `WorkflowDefinition.programs` 中将该名称绑定到受信同步函数、异步函数，或 `cpu_tool("模块:顶层函数")`。绑定按名称作为关键字参数传入；函数返回含声明字段的 JSON 对象。可将产物引用作为普通 JSON 字段交给下一节点。图编译时拒绝未知程序。服务从 `workflow_modules` 加载这类主题。例如在仓库检出运行服务时配置 `workflow_modules = ["examples.mixed_nodes:mixed_topic"]`，提供 `shipping` Agent 后向 `POST /tasks` 提交 `{"topic":"sample-check","text":"{\"sample\":\"amber\"}"}`。HTTP 调用使用配置的 Agent 模型，客户端只提交样本数据。

通过 HTTP 服务新增主题时，可先复制并修改 [TOML 多节点样例](../../config/topics/shipping.toml)，再重载服务；字段契约以[部署规范](deployment.md#声明式-topic-文件)为准。直接使用 Python 运行库时，参考[单节点示例](../../examples/single_node_workflow.py)声明 WorkflowDefinition、NodeSpec、输入输出适配器，再通过 open_runtime 注册。执行顺序和模块职责见[任务运行架构](../architecture/task-runtime.md)。自定义启动脚本使用 CPU 进程池时，以 `if __name__ == '__main__':` 保护入口。

接入查询界面时，先用 task_id 调 get 取得当前快照，需要等待完成时用 wait；读取事件时按事件规范 EVENT-001 传入视图和游标。字段、错误以及 pending 评估的含义以规范为准。

运行 `python -m examples.compare_replays` 可看到同一组授权样本如何检出修复和回归，并核对参照实例的任务、产物与外部写次数。自有候选的命令、判据和退出码见[候选与基线对照回放](deployment.md#候选与基线对照回放)。

## 5. 显式续接单 Agent 的消息

多轮调用由调用方保存上一轮状态，再显式传入；不依赖框架 checkpointer 或隐式 thread_id 缓存。适用范围与隔离责任见组装规范 AGENT-004：

```python
from agent_factory import AgentFactory

agent = AgentFactory.create_by_name("shipping")
first = agent.invoke({"messages": [("user", "商品小计 120 元")]})
second = agent.invoke({
    **first,
    "messages": [*first["messages"], ("user", "再解释一下规则")],
})
print(second["messages"][-1].content)
```

该示例需要模型依赖和凭据。工作流节点仍只接收显式输入绑定，重启行为由任务规范 TASK-007 定义。

## 6. 通过 pi 运行多轮工作流

[桥接扩展](../../integrations/pi/index.ts)适配 `@earendil-works/pi-coding-agent` **1.7.0**，使用 Node **22.19+**。它在 pi 原生会话中选择 Topic、提交文本、显示节点进展与最终回复。扩展注册 `workflow-service/topic` 原生流式适配器，让 pi 正常保存用户和助手消息并处理取消；适配器直接调用任务 HTTP/SSE 协议，不创建 OpenAI 兼容网关，也不调用另一套模型或工具循环。服务的请求体、错误与工作区权限边界以[部署规范](deployment.md#deploy-003-提交查询和重启验收)为准。

### 在观测台中打开终端

服务主机按[内嵌终端部署条件](deployment.md#deploy-008-内嵌-pi-终端)安装 pi 与生产扩展后，打开观测台并连接本机服务，切到「任务工作台」，展开「＋ 新建」并选择工作区。服务自动注入地址、令牌、已安装的桥接扩展和默认常驻工作区，无需在终端手填环境变量。输入 `/topic` 选择主题即可对话；切回全景查看该 Session 各轮进度。默认新终端共享 `state_dir/terminals/default/`，原生 `/resume` 可见该工作区的日常历史；后端创建接口也支持 `mode="isolated"`。切换终端页签不会中断原会话。

刷新或关闭页面会断开终端连接，已启动的 pi 进程继续运行。在工作台重新选择会话可以恢复连接。「停止终端」结束进程并保留历史，「移除终端记录」移除记录并保留工作区文件。在途工作流任务由全景观测台单独查询和取消。会话恢复与接管规则见[观测台规范](observatory-ui.md)。

### 在外部终端启动 pi

先启动本机服务，准备一个已存在的独立工作目录。在仓库根目录安装扩展验证环境（pi 宿主是 peer dependency）：

```powershell
npm --prefix integrations/pi ci
$extension = (Resolve-Path integrations/pi/index.ts).Path
$env:TASK_SERVICE_URL = 'http://127.0.0.1:8765'
$env:TASK_API_TOKEN = Read-Host '输入服务令牌' -MaskInput
Set-Location C:/work/my-task
pi -e $extension
```

`TASK_SERVICE_URL` 省略时使用上述默认值，扩展只接受 HTTP `127.0.0.1`，拒绝带凭据、路径、查询串或片段的地址，不跟随 HTTP 重定向。令牌只从进程环境读取、经 Authorization 头发送，不写入会话记录或 URL。源码目录可供 pi 直接加载；需要完整验证环境时执行 `npm ci`。

在 pi 中输入 `/topic` 选择 `GET /topics` 中的主题；无选择 UI 时使用 `/topic shipping`。随后直接输入每轮文本。选定目录来自 pi 当前 `cwd` 的规范路径，成功对话后锁定主题；改变 Topic 或工作区请新建会话。服务只注册显式 Topic，Agent 目录本身不会生成主题。内置 `shipping` 两节点样例使用 `history_binding` 传递历史；自定义 DAG 须声明并绑定 `history: list`，未声明的主题不能携带非空历史。创建、默认选路及热重载方式见[声明式 Topic](deployment.md#声明式-topic-文件)。

每轮经 `POST /tasks` 受理后，扩展消费带鉴权的 `GET /tasks/{id}/stream`，显示节点开始/完成/异常；终态从 `result.answer`、`result.final` 或完整 JSON 取得回复。后台任务号仅在内存中用于查询和取消，既不显示也不存入 pi 会话。进展不是模型逐 Token 输出，故障详情在全景观测台查看。

扩展自动将 `ctx.sessionManager.getSessionId()` 作为 `session_id` 随每轮提交：重开同一会话和会话内 `/tree` 导航沿用宿主 ID，新建或 fork 到新会话使用宿主的新 ID。无需额外配置。全景台按 Topic → Session → 已加载轮次展示进度，每轮仍生成独立 task_id，点击某轮节点下钻到该轮的 DAG 与诊断。服务在受理时记录当时的配置快照标识，全景用它匹配该轮的主题拓扑。[受理与观测字段](deployment.md#deploy-006-任务观测与-sse)。Session 关联不代替显式 history，也不启用中途 Steering 或自动压缩。

由服务启动的 pi 会报告当前原生 Session ID 与 Topic，可与同一对话发出的任务对照。共用默认目录的终端各自保持当前绑定。打开一条已知历史对话时，调用[终端精确恢复接口](deployment.md#deploy-008-内嵌-pi-终端)可得到经 pi 确认的连接票据。若在 pi 中切换到另一托管目录并分叉，分叉会话会在该目录恢复。原文件缺失或身份无法确认时，接口返回明确错误。自行在服务外启动的 pi 仍可提交和查询任务。

TUI 中按 Esc / Ctrl+C，或执行 `/workflow-cancel`，会停止本地读取并调用服务取消接口。提交回执尚未返回时先等待回执再取消，避免丢失已受理任务。会话退出、切换和跳转会话树前也会取消在途任务。断流最多连接三次，按事件游标续接且不重复显示已有进展；持续失败会尝试取消。若受理响应丢失或取消未得到确认，按提示在全景观测台检查状态，不自动重发任务。

历史使用 pi 当前 `getBranch()` 中成功回合的用户文本和最终回复重建，因此重启/恢复可续接，切换分支不会带入被放弃分支。失败或中断回合保留在 pi 对话中供查看，但不作为成功历史；它们可能已修改工作区文件，取消和分支切换不回滚文件。扩展不创建或复制工作区，同一目录的多个 pi 会话会共享文件。单会话同时只运行一轮。V1 只支持文本，附件明确拒绝；请求超过 64 KiB 时需开启新会话，不静默截断历史。此扩展的成功历史独立于 pi 模型上下文压缩，不把工具内部消息或其他 pi 原生模型回合混入工作流历史。树跳转使用不生成摘要的方式；`/compact` 等需要额外模型调用的操作不会提交新任务。每轮自动选择工作流适配器并禁用 pi 本地工具，模型及工具由选中的服务 Topic 决定。pi 中的 Token/费用为零占位，实际执行信息在观测台查看。

使用已注册的 `examples.mixed_nodes:mixed_topic` 时，[双样本](../../examples/replay_samples.json) 分别触发样本缺少必填字段和正常产出。可从 `inputs` 取提交文本，按 [HTTP 回放接口](deployment.md#受理版本与回放材料)逐任务授权，在另一轮执行中复用原输入与受理版本。程序注册、节点适配器、字段合并、边条件、最终输出和评估回调都需来自可取回的发行代码。回放时按归档配置中的工具声明顺序重新组装 Agent。

## 验证入口

修改实现后运行 `python -m pytest -q`。端到端门禁为 `python -m pytest -q tests/workflows/test_11_verify_workflows_end_to_end.py`，跨平台 CI 要求它被实际收集且未跳过。

pi 扩展运行 `npm --prefix integrations/pi run typecheck` 与 `npm --prefix integrations/pi test`。测试包含真实 pi 加载器和完整 AgentSession 的消息落盘、重开后的稳定 Session ID、新会话隔离、分支及原生取消，以及本机 HTTP SSE 的分块 UTF-8、重连去重、提交中取消与终态处理；后端两轮文件、历史和服务重启后的 Session 关联验证见 [test_service_conversation.py](../../tests/test_service_conversation.py)。`integrations/pi/` 不含 Python 文件，只调用服务协议；运行器的通用受理元数据契约见[任务受理](task-execution.md#task-002-提交与受理)。

本指南的普通 Python、TOML 和命令行代码块用于使用说明，不由文档检查器自动执行。直接执行的文档断言目前见[知识检查 CLI](knowledge-cli.md)，运行库行为由各规范关联的测试验证。

## 生成隔离修复候选

运维人员从 `InspectionReader.investigations()` 选择一份已成功完成且结论为 `repairable` 的调查，保存为单个 JSON 对象。任务调查还需要同一任务的 Bearer 授权回放导出，含实际输入、版本及原始定义。宿主调查可直接导出 `task_service.host_monitor list` 返回的单条 `outages[]` 对象，或使用随监察账本记录保存的 `host_reproduction`。修复使用调查触发时的发行版本和样本，故障周期中后来观测到的发行版本可继续变化。本机调用者选择可以向修复模型提供的样本、源库和 UTF-8 文件，修复入口使用独立私有目录保存样本、回执和候选库。[受理版本与回放材料](deployment.md#受理版本与回放材料)

```powershell
$piCli = Join-Path (npm root -g) '@earendil-works/pi-coding-agent/dist/bundle/cli.js'
python -m task_service.repair --investigation inspection.json --replay authorized-replay.json --repo D:/src/sample --archive-prefix config --allow config/topics/sample-check.toml --state D:/repair-state --pi-cli $piCli --endpoint $env:REPAIR_MODEL_URL --model $env:REPAIR_MODEL --max-attempts 2 --timeout 120
```

`--repo` 指向受信的本地 Git 库。`--archive-prefix` 指定回放归档根在基线树中的位置，默认为仓库根。例如归档键为 `topics/sample-check.toml`，Git 中为 `config/topics/sample-check.toml`，则填 `config`。入口逐项读取固定提交中的归档文件，TOML 逐层核对类型和值，文本逐字核对。路径可以含中文和空格。授权文件及归档键均须是安全的仓库相对路径。缺少材料或热载配置与 Git 基线存在差异时转人工。对于宿主样本省略 `--replay`，使用匹配的调查发行提交。每个 `--allow` 授权一个已跟踪的普通文本文件。

连续修复时，将 `--repo` 指向含上轮合并提交的受信库，例如已同步主线的发布裸库。使用热载后新任务的调查与授权导出，入口从 `definition.config_revision` 选取基线，并用 `code.revision` 核对归档的代码身份。查询旧任务仍返回其受理时的定义与版本。配置根映射和发布重送见[合并改进 PR 后启用配置](deployment.md#合并改进-pr-后启用配置)。

`generate-candidate` 工作流通过受信程序节点调用 Node 与 pi 1.7.0。每次尝试只把授权文件的原始 Git blob 导出到临时目录，pi 的编辑工具只接受这些路径。模型输入包含这些文件、修复目标、原因与已授权样本。运行开关禁用项目配置发现、其他扩展、MCP、内置工具和会话写盘。模型使用独立的 OpenAI 兼容地址和可选 `REPAIR_MODEL_API_KEY`。Git 对象保存在单独的 bare 仓库，文件导出及写入使用 Git 对象接口。安装包携带范围受限的编辑扩展，Node 与 pi 由本机提供。

`--state` 应位于受控的父目录内。POSIX 使用仅账户本人可进入的目录（0700），以 0600 的独占临时文件原子替换样本和回执。Windows 使用可继承的私有 DACL，新目录在创建时授予当前用户访问权限。复用时检查所有者与现有访问规则，允许本机管理员、SYSTEM 和被核对的所有者。已有状态目录、调查目录、样本或回执权限过宽时，命令会在写入前拒绝继续。管理员可先收紧旧位置的权限，再重送同一调查。

命令输出一份私有 JSON 回执。`status=candidate` 时，使用 `git -C <repository> diff <baseline> <candidate>` 复查完整差异，`changed_paths` 标出文件范围，`sample_file` 与 `sample_ref` 标明原样本及其规范 JSON 的 SHA-256。相同调查和授权重复送达会读回同一份回执。修复进程退出失败或没有改动可在本次预算内重新尝试。达到上限、超时、越界、基线不匹配或上次派发意外中断时保留 `manual` 回执，命令返回 1。输入不符或同一调查的材料冲突时返回非零退出状态。并发进程争用同一工作流状态目录时，调用方可在现有运行结束后重送。

用中性样本验证两种调查（演示目录须为空）。先设置专用模型的地址、标识与所需密钥，再运行下列命令。演示生成两份可检出的候选，检查目标值、重复派发结果与源树状态。[可复跑示例](../../examples/repair_candidate.py)

```powershell
python -m examples.repair_candidate --directory D:/repair-demo --pi-cli $piCli --endpoint $env:REPAIR_MODEL_URL --model $env:REPAIR_MODEL
```

候选进入发布评审时，发布者用原调查和受权样本重跑对照回放，将结论与候选差异放入同一份改进 PR。开发者合并后，可按发布号查询新任务生效的执行版本。[本机发布与重载](deployment.md#合并改进-pr-后启用配置)
