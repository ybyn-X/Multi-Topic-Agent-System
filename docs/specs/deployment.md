# 从只读仓库部署单机任务服务

适合一台机器、一个可信调用方和由部署者配置的一个或多个 Agent。进程监听 `127.0.0.1`，受理任务后立即返回任务号。自带 `shipping` Topic 通过 `quote → explain` 两个节点复用 `shipping` 运费助手。部署需要 Git 读取权限、Python 3.12（含 venv 和 pip）、安装依赖的网络或内部包索引，以及模型服务凭据。程序以普通服务账号运行。

## DEPLOY-001 安装指定提交

### 一条命令启动

在检出的仓库根目录运行 `python deploy/start.py`（Linux 也可以用 `python3.12`）。启动器取当前提交，将程序安装到用户目录的 `.agent-workflow/releases/`，首次复制配置并生成本机服务令牌，随后启动与终端分离的进程，等待健康检查通过，再输出监听地址、PID、版本和日志位置。启动命令本身不会提交任务或消耗模型调用。两个平台都可通过 `--instance 路径` 指定仓库外的实例目录。

默认运费助手需要模型 API 密钥。已由环境提供的 `OPENAI_API_KEY` 在启动时传给服务；终端里首次手动输入的密钥保存在实例的 `private/credentials.json`，下次可复用。此文件也包含客户端请求所需的 `TASK_API_TOKEN`，请使用服务账号自己的实例目录。兼容模型服务通过部署环境设置 `OPENAI_BASE_URL`。无交互部署请事先提供所需模型凭据。

| 操作 | 命令或行为 |
| --- | --- |
| 重复启动 | 同一命令显示现有服务的版本和 PID，保留配置、令牌和任务数据 |
| 停止 | `python deploy/start.py stop` 请求服务停止受理，等待已受理工作收尾 |
| 切换版本或应用配置改动 | 先停止，检出指定版本或编辑实例内的 `service.toml`，再执行同一启动命令 |
| 主机重启 | 重新执行启动命令；需要随系统自动启动的 Linux 主机见[系统服务](#linux-常驻运行和升级) |

以下为需要自行安排安装路径、凭据注入或系统服务管理时的分步操作。使用一条命令启动后，可直接跳到[任务接口](#deploy-003-提交查询和重启验收)。

取得包含 [安装器](../../deploy/install.py) 的版本，检出运维选定的提交。以 Windows PowerShell 7 为例，在源码根目录运行下面的命令。首次操作前在仓库所在磁盘之外或仓库的同级目录选好实例位置。下面使用用户目录中的 `agent-instance`。

```powershell
$instance = Join-Path $HOME 'agent-instance'
$revision = git rev-parse HEAD
$release = Join-Path $instance "releases/$revision"
python -B deploy/install.py --revision $revision --target $release
if ($LASTEXITCODE -ne 0) { throw '安装失败，请查看 pip 或 Git 输出' }
[IO.File]::Copy((Join-Path $release 'service.example.toml'), (Join-Path $instance 'service.toml'), $false)
$servicePython = Join-Path $release 'venv/Scripts/python.exe'
```

POSIX 系统使用 `python3.12 -B deploy/install.py --revision "$(git rev-parse HEAD)" --target "$release"`，解释器位于 `$release/venv/bin/python`。安装器读取 Git 对象，将源码导出到发布目录内临时构建，按该版本的 `constraints.txt` 安装生产扩展。成功后 `REVISION` 记录完整 SHA。每个版本使用全新的目录；中途失败时换一个新目录重试，仅启用带成功标记的版本。虚拟环境含绝对路径，保留其安装位置。

## DEPLOY-002 配置并启动

服务安装使用该提交的依赖集合：Agent 由 StepEngine 执行，LangGraph 仅用于工作流 DAG。现有自定义配置若引用旧 `langchain.agents.middleware`，需迁移为项目的显式步进中间件；内置 Todo 配置引用 `middleware.todo:TodoListMiddleware`。

服务启动时通过 `AgentFactory.list_agents()` 发现并逐一验证 Agent 组件。Agent 不自动成为 Topic；可受理主题只来自 `config_dir/topics/*.toml` 和显式 `workflow_modules`。`service.toml` 的可选 `default_topic` 必须指向已注册主题；省略时不猜默认值。旧 `agent`、`default_agent` 服务设置已移除，遇到时拒绝配置。没有 Topic 且未指定默认主题仍可正常启动，`GET /topics` 返回 `{"topics":[],"default_topic":null,"revision":1}`；提交返回 HTTP 400 `NO_TOPICS_CONFIGURED`。

省略 `config_dir` 时使用安装包内的配置（包含多节点 `shipping` Topic）。使用自定义配置时，将 `agents/<名称>/config.toml`、`SOUL.md`、技能与受信组件，以及显式 `topics/<主题>.toml` 准备好，再把 `config_dir` 指向该目录。相对路径从服务 TOML 所在目录解析。只有部署者能修改配置；例如启用带 shell 工具的 Agent 会赋予任务执行服务账号命令的能力。

### 声明式 Topic 文件

完整可运行样例见 [config/topics/shipping.toml](../../config/topics/shipping.toml)。每个文件显式声明 `input_fields`、`result_node`、`nodes`、`edges`；`topic` 可省略并取文件名，显式值必须为非空字符串。单节点也须写 `edges = []`。Topic 与 Agent 属于独立名称空间，可以同名。

```toml
topic = "shipping-review"
result_node = "review"
[input_fields]
text = "str"
history = "list"

[[nodes]]
key = "quote"
agent = "shipping"
input_bindings = [{name="text", field="text"}, {name="history", field="history"}]
output_fields = ["quote"]
prompt_template = "{text}"
history_binding = "history"

[[nodes]]
key = "review"
agent = "shipping"
input_bindings = [{name="quote", field="quote", source_node="quote"}]
output_fields = ["answer"]
prompt_template = "请解释这份运费结果：{quote}"

[[edges]]
source = "quote"
target = "review"
```

`input_fields` 支持 `str`、`list`、`dict`、`int`、`float`、`bool`；HTTP 提交目前提供 `text` 和主题声明了的 `history`。节点的 `key`、`agent`、`input_bindings`、`output_fields`、`prompt_template` 均必填，不允许未知字段。绑定 `{name, field}` 读取任务输入，增加 `source_node` 则读取指定祖先节点的已声明输出。每个绑定名唯一且为标识符，必须用于模板或 `history_binding`。模板仅支持 `{绑定名}`，字面花括号写 `{{` / `}}`；缺失绑定、属性/索引访问、格式修饰与转换均拒绝。

可选 `history_binding` 显式指定一个来自任务 `list` 字段的绑定，按原 user/assistant 角色组成历史消息，再追加模板格式化后的 user 消息。未指定时节点仅接收该模板消息，系统提示词仍来自 Agent。`output_fields` 必须是非空、无重复的字段名数组：单字段保存最后一条模型消息正文；多字段要求正文是 JSON 对象且键集合恰好匹配，解析或键不符按既有节点输出适配失败处理。`result_node` 必须引用已声明节点，最终结果是该节点的输出字典。

边只接受显式 `source`、`target`，不补边；未知 Agent、重复节点/主题、坏绑定、断开的图或环均由加载器和现有 DAG 编译器拒绝。绑定受信程序的节点、条件分支、合并规则、评估器等声明继续通过受信 `workflow_modules` 提供，不增加另一套 DAG 内核。TOML 与模块之间的同名 Topic 也会拒绝。

保存新增/修改的 Topic 后调用 `POST /admin/reload`，成功后通过 `GET /topics` 与 `GET /topics/{topic}/graph` 查看注册和图结构。删除被引用的 Agent 时须同时更新相关 Topic；删除默认 Topic 时须同步更改或移除 `default_topic` 和相关路由。采集期间 Topic 文件新增、删除或内容变化均拒绝候选版本，旧任务和旧配置继续工作。[声明式契约测试](../../tests/test_service_topics.py)验证两节点实际输出、热重载、拒绝坏配置、空态与文件集合竞态。

| 位置 | 内容与写入者 |
| --- | --- |
| 发布目录 | 安装器写入程序、虚拟环境、配置样例和版本号。服务可在源码仓库不可访问时启动 |
| 实例下的 `service.toml` | 由部署者维护 Agent、端口、I/O 活跃数和排队上限。部署配置独立于版本切换 |
| 进程环境 | `TASK_API_TOKEN` 用于调用本机服务，取独立生成的随机令牌。`OPENAI_API_KEY` 用于样例模型；兼容服务可另设 `OPENAI_BASE_URL` 并在 Agent 配置指定对应模型 |
| `state_dir/data/` | SQLite 任务记录与写宿主锁，服务账号可写。一个目录同时只运行一个写宿主 |
| `state_dir/workspaces/` | 未绑定工作区的提交在此分配独立目录，受理回执中的 `workspace` 对应该目录名；绑定已有目录时使用调用方目录 |

首次安装后从凭据管理器取值，在启用服务的终端中执行。API 令牌限可打印、无空格的 ASCII 字符。

```powershell
$env:TASK_API_TOKEN = Read-Host '输入部署者生成的服务令牌' -MaskInput
$env:OPENAI_API_KEY = Read-Host '输入模型 API 密钥' -MaskInput
Set-Location $instance
& $servicePython -Im task_service --config (Join-Path $instance 'service.toml')
```

启动时检查所有已发现的 Agent 是否能组装、是否取得写宿主锁；任一配置失败则不开放服务。访问 `GET /health` 返回 `{"status":"ready"}` 表示本机服务已就绪。组装检查不会调用远端模型，首个实际任务用于验证远端模型凭据、访问权限和可用性。

### 配置模型网络代理

OpenAI 模型默认直连，不继承启动终端或系统服务中的代理变量。需要代理时，在对应 Agent 的 `config.toml` 中显式配置：

```toml
[model]
ref = "langchain_openai:ChatOpenAI"
model = "gpt-4.1-mini"
openai_proxy = "http://127.0.0.1:11081"
```

删除 `openai_proxy` 即恢复直连；修改后按 Agent 配置热重载规则应用。同步和异步模型请求使用同一配置，环境中的 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`（含小写形式）及 `OPENAI_PROXY` 均不改变此选择。无效代理会使组装失败，不会尝试环境代理或其他本机端口。凭据和模型服务地址仍按原有配置读取。自定义模型及显式客户端的适用范围见[组装规范 AGENT-001](agent-contract.md#agent-001-配置输入)。

## DEPLOY-009 本机同源访问与鉴权

服务仍只监听 `127.0.0.1`，启动时仍须配置 `TASK_API_TOKEN`。任务、状态、查询、SSE、配置重载及终端 HTTP 接口共用以下鉴权规则；`/health`、公开静态资源和使用一次性票据的终端 WebSocket 保持各自入口规则。

- **Bearer 调用**：脚本、CLI 与 pi 扩展继续发送 `Authorization: Bearer <TASK_API_TOKEN>`。显式提供空、错误或重复的 Authorization 头会返回 `401 UNAUTHORIZED`，不会回退至浏览器免令牌通道。
- **浏览器免令牌调用**：仅当请求没有 Authorization 头、传输层本地与对端地址均为 `127.0.0.1`，且唯一的 Host 头精确等于实际监听的 `127.0.0.1:<port>` 时，才进一步验证同源信号。不信任 `Forwarded` 或 `X-Forwarded-*` 头。

| 无令牌请求 | 额外要求 |
| --- | --- |
| `GET` / `HEAD`（含状态、任务、诊断和 SSE） | 至少携带 `Sec-Fetch-Site: same-origin` 或精确匹配服务协议、地址及实际端口的 Origin |
| 其他方法（含任务提交、重载、终端创建、票据签发和删除） | 必须携带精确匹配的 Origin；只有 `Sec-Fetch-Site` 不足以放行 |

Origin 存在时必须是精确的 `http(s)://127.0.0.1:<port>`，协议取实际连接；不接受其他端口、`localhost`、`null`、用户信息、路径、查询串或重复头。Sec-Fetch-Site 存在时只能是单个 `same-origin`，两种信号冲突时拒绝。跨站 Origin、伪造 Host、无浏览器信号的普通无令牌请求均返回 `401 UNAUTHORIZED`，响应保留 `WWW-Authenticate: Bearer`。

该通道适用于直接访问服务同源地址。不同端口的 Vite 开发代理仍使用既有 Bearer 与终端票据方式。通过服务同源地址打开观测台时，页面直接连接；显式填写令牌后才发送 Bearer。[鉴权契约测试](../../tests/test_service_auth.py)覆盖真实 HTTP/SSE、无令牌提交与重载、跨站与伪造请求拒绝、传输层约束及 Bearer 兼容性。

保留或读取回放输入需要有效 Bearer。已通过同源鉴权的浏览器单凭同源信号执行这两项操作会收到 403 `REPLAY_BEARER_REQUIRED`。普通任务提交沿用上表。[回放材料](#受理版本与回放材料)

## DEPLOY-008 内嵌 pi 终端

「工作台终端」仅服务本机可信使用者。服务仍只监听 `127.0.0.1`，终端端点另外校验连接两端地址、Host 与浏览器 Origin（存在时必须为 HTTP(S) `127.0.0.1`）；不接受其他主机名。开发期通过 Vite 的同源 HTTP/WebSocket 代理访问。令牌意味着可在服务账号权限下操作 pi 及工作区，不提供操作系统沙箱或多用户隔离。

部署者先安装 Node 22.19+ 与固定宿主 `npm install -g @earendil-works/pi-coding-agent@1.7.0`，确保服务进程 PATH 可找到 `pi`（Windows 为 npm 的 `pi.cmd`）和 Node，再按 `constraints.txt` 安装本项目生产扩展。Windows 使用 `pywinpty==3.0.2`，POSIX 使用标准库 `pty`。Python wheel 将桥接文件安装到 `<虚拟环境>/share/session-agent-runtime/integrations/pi/`，服务固定启动 `pi -e <已安装的 index.ts>`；Windows 直接通过 Node 执行该 npm 宿主的固定 CLI 文件，避免批处理 shell。没有 pi 或桥接文件时，新建返回 503 `TERMINAL_UNAVAILABLE`，不探测替代命令、不影响只读观测功能。

新建会话默认使用固定托管目录 `state_dir/terminals/default/` 作为子进程 cwd，使 pi 原生 `/resume` 可见该目录的日常对话；指定 `mode="isolated"` 时使用 `state_dir/terminals/<随机终端标识>/`。服务自动注入 `TASK_SERVICE_URL=http://127.0.0.1:<实际监听端口>`、当前 `TASK_API_TOKEN` 和 `TERM=xterm-256color`。令牌不放入命令行、URL 或日志。端点不接受可执行命令、附加参数、环境变量或自选目录；工作区不是任意文件系统访问权限边界。工作区产物在进程退出、停止或删除记录后均保留，由使用者管理。

会话清单在 `state_dir/terminals/sessions.json` 以 `{"sessions": [...]}` 原子替换写入。每项包含 `id`、`title`、相对工作区名 `workspace`、`mode`（`default` / `isolated`）、`status`（`running` / `stopped`）、`created_at` 和 `last_active_at`（UTC Unix 秒数）。托管终端关联过原生 Session 后另存 `native_sessions`，按原生 ID 记录最后确认的 Topic 和 pi 会话文件位置。pi 负责保存对话内容。清单不保存凭据、输出缓冲、PID 或活动绑定。生命周期与标题变化立即写回，关联和输入输出活动约每秒检查写回。旧清单可直接加载。加载发生在取得数据目录的宿主所有权之后，重启将遗留 `running` 项校正为 `stopped`。损坏清单会阻止启动且保留原文件。历史记录数不占 PTY 并发额度。

| 接口 | 鉴权与行为 |
| --- | --- |
| `POST /terminal/sessions` | [统一鉴权](#deploy-009-本机同源访问与鉴权) + JSON `{}` 或可选 `mode`、`title`；模式默认 `default`，仅允许 `default` / `isolated`；标题默认 `pi`，显式标题须为非空白字符串且不超过 80 字符。未知字段、非法类型或值返回 400 `INVALID_TERMINAL_REQUEST`。成功返回 201：会话摘要加 `{ticket, expires_in: 30}` |
| `GET /terminal/sessions` | 统一鉴权；返回 `{"sessions": [...]}` 全部会话摘要，按运行中优先、`last_active_at` 倒序排列，不包含票据 |
| `POST /terminal/sessions/{id}/resume` | 统一鉴权。运行中只签发新一次性票据。已停止则在原工作区以 `--continue` 打开该目录最近的 pi 对话。成功返回 200，会话摘要加票据。终端 ID 不存在或原工作区缺失返回 404 `TERMINAL_NOT_FOUND` |
| `POST /terminal/native-sessions/{session_id}/resume` | 统一鉴权，路径传完整原生 ID，请求体为空。已由唯一活跃 PTY 承载时直接换票。否则服务核对托管历史和原生文件头，在文件头确认的托管工作区启动 pi，收到匹配的 ID 与文件回报后返回 200，会话摘要加票据。原生 `/resume` 跨工作区后产生的会话按自己的工作区恢复。若没有可复用的停止终端，响应会返回新终端 ID |
| `POST /terminal/sessions/{id}/ticket` | 统一鉴权；保留现有热重连入口，为运行中的会话签发新票据，使旧票据立即失效；连接中也可申请。不存在或已停止返回 404 `TERMINAL_NOT_FOUND` |
| `PATCH /terminal/sessions/{id}` | 统一鉴权 + `{"title":"非空标题"}`，仅接受 title 且沿用创建时的校验；返回 200 更新后摘要。不存在返回 404 `TERMINAL_NOT_FOUND` |
| `POST /terminal/sessions/{id}/stop` | 统一鉴权；停止进程树并关闭 WebSocket，置为 `stopped`，保留历史与工作区，返回 200 摘要；已停止时幂等，不存在返回 404 `TERMINAL_NOT_FOUND` |
| `GET /ws/terminal/{id}` | WebSocket 握手通过 `Sec-WebSocket-Protocol: terminal, <ticket>` 传递票据，服务选择 `terminal`。不需要浏览器设置 Authorization；无票据、过期、重放、串用返回 401 `INVALID_TERMINAL_TICKET`。握手成功后接管已有连接，旧连接关闭码为 `4001`（`replaced`），新连接回放输出缓冲 |
| `DELETE /terminal/sessions/{id}` | 统一鉴权；停止进程树、关闭 WebSocket 并移除清单记录，返回 204；不存在也返回 204。绝不递归删除工作区文件，即使默认工作区由多条记录共用 |

终端摘要包含活跃的 `native_session_id` 和 `topic`，尚未确认身份或未选 Topic 时对应字段为 `null`。`native_history` 列出该终端报告过的 `{session_id, topic}`，供工作台与任务里的原生 `session_id` 对照。原生文件位置仅由受控桥接回报并留在本机清单。桥接在启动、原生恢复或分叉、会话树切换、选题和关闭时上报。上报需要该次启动专属的凭据、宿主 PID 和递增序号。停止进程清除活动绑定，迟到报告无法覆盖新进程或较新身份。

精确冷恢复要求文件头中的工作区属于当前宿主的默认目录或隔离目录。错误包括 404 `NATIVE_SESSION_NOT_MANAGED`（无托管关联）、404 `NATIVE_SESSION_MISSING`（原文件缺失、文件头不匹配，或工作区缺失或处于托管范围外）、409 `NATIVE_SESSION_UNVERIFIED`（新进程在启动窗口内未确认）和 409 `NATIVE_SESSION_AMBIGUOUS`（多个活跃 PTY 或多个可用原记录同时声称同一 ID）。失败时不会签发输入票据，也不会退回目录级 `--continue`。外部 pi 会话的任务仍可按 `session_id` 查询。

成功的摘要、列表与票据响应均发送 `Cache-Control: no-store`。票据绑定一个终端、有效期 30 秒、原子消费一次，通过请求头传递。精确恢复签发的票据同时绑定当前原生 ID，会话切换时失效。停止进程使尚未消费的票据失效。浏览器 API 令牌仅用于 HTTP Authorization。`/terminal` 与 `/ws` 是保留 API 前缀。非回环请求返回 403 `TERMINAL_LOOPBACK_ONLY`。HTTP 请求体上限沿用 64 KiB，WebSocket 帧上限为 32 KiB。

WebSocket 只接受 JSON `{"type":"input","data":"..."}` 或 `{"type":"resize","cols":80,"rows":24}`，尺寸为 2～500 的整数，不接受额外字段。输出为 `{"type":"output","data":"..."}`，保留终端控制序列；非法帧以 1008 关闭。每宿主最多 8 个运行中 PTY；创建、恢复和回收串行化，超过额度时先停止未连接会话中最久未活跃的一项，保留历史；若所有运行会话均有连接，返回 503 `TERMINAL_LIMIT`。阻塞 PTY 读取使用独立有界线程池，避免占满工作流及终端写入、关闭所用的共享线程池。

WebSocket 断开不终止进程；运行期间始终缓冲最近 256 Ki 字符输出，换票重连或接管时回放，缓冲在冷恢复或服务重启后重新开始。连接处理器被取消时仍须清除自身的连接归属，旧连接的迟到清理不得影响已经接管的新连接。输入、输出、尺寸调整与新连接更新活跃时间，心跳不更新；空闲超过 24 小时停止进程，计时按约一秒周期检查。用户显式停止、容量淘汰、进程自行退出或服务关闭同样将记录转为 `stopped`。服务退出先关闭终端 WebSocket，再排空运行库；强制杀死整个服务不属于正常关闭保障。进程终止不代表后台任务已取消，须在全景观测台核对在途任务。持久化只使用 JSON 清单，不增加 SQLite 表，保持 `PRAGMA user_version = 1`。

工作台提供会话列表、精确恢复、停止和移除操作。刷新或关闭页面仅断开 WebSocket，托管进程继续运行。页面重连与标签页接管见[观测台规范](observatory-ui.md)。

[终端契约测试](../../tests/test_service_terminal.py)用真实 PTY 验证连接、生命周期和清单，并用锁定版本 pi 1.7.0 与服务内本地模型替身验证同目录双会话交错提交、跨隔离目录分叉后恢复、长 Topic 关联及原文件缺失。安装桥接目录的 npm 依赖后可运行 `python -m pytest -q tests/test_service_terminal.py -k real_pi_pty`。完整使用入口见[pi 多轮工作流](agent-workflow-usage.md#6-通过-pi-运行多轮工作流)。

## DEPLOY-004 Agent 查询与热重载

以下接口与任务接口使用相同的[统一鉴权](#deploy-009-本机同源访问与鉴权)，不满足条件时返回 401。

| 接口 | 响应与行为 |
| --- | --- |
| `GET /agents` | 返回 `agents` 能力摘要数组和 `revision`。摘要来自已生效快照的 `AgentFactory.describe()`，包含 name、model_ref、tools、deferred_tools、middleware、skills；不返回任意 metadata、模型参数、提示词内容或凭据 |
| `GET /topics` | 返回 `topics` 名称数组、`default_topic` 及 `revision` |
| `POST /admin/reload` | 无需正文；重读 service.toml 并扫描启动时的 config_dir。成功返回 `reloaded: true`、Agent 名称数组 `agents`、UTC 时间 `reload_at`、`revision` 和需重启的字段名数组 `restart_required` |

`revision` 是当前进程内从 1 开始的递增版本号，每次成功重载加一；失败保持不变，进程重启后重新计数。校验所有 Agent 的配置、提示词、技能、组件组装、主题图及路由规则之后，才一次切换主题、默认 Topic、路由表和查询摘要。解析、组件或配置校验失败返回 HTTP 400、`reloaded: false`、`error: RELOAD_REJECTED`、固定的安全摘要及旧版本号，不返回底层异常文本。配置在采集或校验过程中继续变化也会拒绝本次重载；应完成文件编辑后再调用。

| 配置边界 | 生效方式 |
| --- | --- |
| Agent config.toml、SOUL.md、引用的 SKILL.md、defaults.toml；新增或移除 Agent 目录 | 成功重载后供新任务使用；删除被 Topic 引用的 Agent 时须同步更新该 Topic，否则拒绝重载 |
| service.toml 的 default_topic；config_dir/topics/*.toml | 成功重载后更换默认主题和声明式 DAG；坏 Topic 或未知默认主题拒绝整次重载 |
| port、state_dir、config_dir、ui_dist_dir、io_active_limit、io_queue_limit | 仅启动时生效；合法修改会在成功重载响应的 restart_required 中列出，当前监听、路径、静态目录与限额保持原值，config_dir 仍扫描启动时的目录 |
| release_config_root | 仓库中与实例 `config_dir` 对应的 Git 相对目录，默认 `config`。若仓库根目录直接包含 `topics/`，填写 `.`。修改后需重启 |
| task_timeout_seconds、node_timeout_seconds、recursion_limit、max_tokens | 可选，仅启动时生效。两项超时填写有限正秒数，步数和 Token 上限填写正整数。省略时使用框架默认步数，关闭自定义时限和预算。成功重载会在 restart_required 中列出发生变化的字段 |
| 写宿主锁与 SQLite 路径 | 由启动时的 state_dir 派生，不在重载中迁移或重开 |
| config_dir/routes.toml 或 service.toml 的 routes_file 指定文件 | 成功重载后切换规则；routes_file 本身可热重载，省略时仍使用启动 config_dir 下的 routes.toml |
| service.toml 的 workflow_modules | 可选受信模块数组（`["pkg.module:export_name", ...]`），导出 `WorkflowDefinition` 或返回 `WorkflowDefinition`（及其可迭代对象）的无参工厂；支持热重载，主题冲突、模块缺失、节点引用未知 Agent／程序或图编译失败时拒绝启动或重载并保留旧快照 |

边界登记位于 [reload_boundary.py](../../task_service/reload_boundary.py)，测试要求每个服务设置字段都有归属。接口不会修改 service.toml。出现 startup-only 字段变更时，重启服务才会应用这些值；非法值仍会使整次重载失败。

服务把配置及所引用的提示词、技能复制到进程私有临时目录，查询和执行都使用已校验快照。快照根目录在解析规范路径后按公共前缀映射并校验技能引用不越界，兼容 Windows 短路径及符号链接临时目录。原文件损坏或移除后，旧快照仍能接受和执行任务。在途任务保留受理时的版本，组件依旧按节点独立组装。为保证尚未执行的节点可读取原文件，成功版本的副本保留至宿主排空退出后清理；频繁重载会增加进程存活期间的临时磁盘用量，强制终止可能留下临时目录。副本可能含部署凭据，应使用服务账号的私有临时目录。只复制配置和引用文件，不复制配置父目录中的其他内容。

添加 Agent 组件及引用它的显式 Topic，并将该 Topic 设为默认后，可验证无需重启即可执行。沿用下文定义的 `$base` 和 `$headers`：

```powershell
Invoke-RestMethod "$base/agents" -Headers $headers
Invoke-RestMethod "$base/admin/reload" -Method Post -Headers $headers
Invoke-RestMethod "$base/topics" -Headers $headers
```

`POST /tasks` 支持下文的显式与规则路由。Python 宿主可通过 `runtime.submit(topic, ...)` 提交任意已注册主题。[部署回归测试](../../tests/test_deployment.py)覆盖发现、新增和移除 Agent、在途版本隔离、坏配置保留旧版本、启动字段提示及错误响应不泄露配置内容。

多节点工作流可通过 `service.toml` 的 `workflow_modules`（受信 Python 模块声明）注册；成功注册的多节点主题自动纳入 `GET /topics`、`GET /status`、`POST /tasks`（显式与规则路由）与 `GET /topics/{topic}/graph`，严禁客户端请求传入模块路径。[多节点工作流注册回归测试](../../tests/test_service_workflows.py)覆盖模块配置校验、多节点条件分支执行、热重载与启动冲突/异常隔离。

### 合并改进 PR 后启用配置

发布者使用实例的服务账号，在受信源码目录中运行 `python -m deploy.release`。宿主使用显式指定的实例 `config_dir`，与软件包、Git 检出目录分开。发布者维护一个本机裸仓库，其 `refs/heads/main` 只从经过开发者合并门禁的远端主线快进。修复进程只交出隔离候选，发布用的 Git 库、实例状态目录和服务令牌由发布者控制。准备回放和发送合并通知均可由部署作业执行。

下例中的 `$publisherRepo` 是该裸库，`$state` 是运行实例的 `state_dir`。先从受保护远端同步主线，再把修复端的候选导入独立分支。若本地已有仓库，核实其 `origin` 指向预期项目。首次准备时主线必须仍在调查基线。

```powershell
$repair = Get-Content -Raw repair.json | ConvertFrom-Json
$branch = "improve/$($repair.candidate)"
git -C $publisherRepo fetch origin 'refs/heads/main:refs/heads/main'
if ($LASTEXITCODE) { throw '同步发布主线失败' }
git -C $publisherRepo fetch --no-tags $repair.repository "$($repair.candidate):refs/heads/$branch"
if ($LASTEXITCODE) { throw '读取修复候选失败' }
$release = python -m deploy.release prepare --state-dir $state --repo $publisherRepo --repair repair.json --investigation inspection.json --samples samples.json --criteria criteria.json --responses responses.json | ConvertFrom-Json
if ($LASTEXITCODE -or $release.status -ne 'awaiting_merge') { throw '请查阅回放结果或升级交接' }
$id = $release.release_id
python -m deploy.release review --state-dir $state --id $id --output review.md
if ($LASTEXITCODE) { throw '生成评审正文失败' }
git -C $publisherRepo push origin "refs/heads/$branch"
if ($LASTEXITCODE) { throw '推送改进分支失败' }
$pr = gh pr create --repo $githubRepo --base main --head $branch --title '修复样本缺失时的处理' --body-file review.md
if ($LASTEXITCODE) { throw '创建改进 PR 失败' }
python -m deploy.release follow --state-dir $state --id $id --pr $pr --port 8765
```

`$githubRepo` 为该项目的 `OWNER/REPO`。PR 正文包含原调查结论与证据序号、两个提交、真实 Git 差异及逐例回放结论。请以适合该仓库读者查阅的调查与差异生成正文。发布者自行重跑[对照回放](#候选与基线对照回放)；其中原失败或被退回的一行须在 `archive` 中提供同一任务的受权导出。判据、样本或调查错配会阻止复用已有审核。可热载范围为现有普通声明式 Topic TOML 的单文件内容修改。软件包、程序、需重启的设置及其他范围返回 `upgrade_required`，交给[安装](#deploy-001-安装指定提交)与重启流程。

`prepare` 从唯一变更推导 Topic 的完整 Git 路径，并与原任务归档的 `git_topic_path` 核对。旧归档按默认仓内根 `config` 解析。可用 `--topic-path` 显式核对路径，填错可更正重试。宿主独立核对 `release_config_root/topics/<文件名>.toml`，只将对应文件映射到实例的 `config_dir/topics/`。

`follow` 在本机使用已登录的 GitHub CLI 每 15 秒读取指定 PR。它核对受信裸库的 GitHub `origin` 所属仓库和 GitHub 返回的 PR URL，再记录开发者决定。关闭未合并的 PR 会记录拒绝。合并后发布者拉取受保护主线，核对候选提交、目标分支和合并提交，向指定端口投递发布号。环境提供接收实例的 `TASK_API_TOKEN`。进程中断或暂时无法连接时可重跑同一命令。宿主另行核对固定基线的后继提交与整棵 Git 树，因此支持 squash 合并。

已有受信合并事件作业也可使用下列一次性投递命令。未使用 `follow` 的部署以受保护主线为合并依据，作业应只在目标 PR 合并时投递；拒绝事件可调用 `python -m deploy.release reject --state-dir $state --id $id`。使用了 `follow` 的记录还须带有该 PR 的合并确认。

```powershell
git -C $publisherRepo fetch origin 'refs/heads/main:refs/heads/main'
if ($LASTEXITCODE) { throw '同步发布主线失败' }
python -m deploy.release apply --port 8765 --id $id
python -m deploy.release status --state-dir $state --id $id
```

`apply` 调用 `POST /admin/releases/{release_id}/apply`，需要显式 Bearer。宿主按发布号取得私有记录，核对主线内容、在用 Topic 执行版本、磁盘配置与启动设置。有未加载的部署设置时返回 `service_settings_changed`。普通重载已提示待重启字段时，发布返回 `service_restart_required`。完成重启并核实实例基线后可重送。整份候选配置通过注册校验后，宿主将新旧配置提交与目标文件摘要记入 `state_dir/releases/config-source.json`，原子替换单个 TOML，并让随后受理的任务捕获新版本。重启或普通重载时按磁盘文件恢复配置来源。

| 回执 | 含义与处理 |
| --- | --- |
| `awaiting_merge` | 发布者已生成评审材料。主线仍在基线时继续等待；`reason=main_content_mismatch` 时核对主线差异 |
| `rejected`、`replay_failed`、`upgrade_required` | 分别记录人工拒绝、回放失败或交给安装流程；实例继续使用当前版本 |
| `stale` | 已审 PR 改推或更换目标分支时记录 `review_pr_changed`。首次投递前主线已越过合并提交时记录 `review_merge_is_not_main_tip`。已观察到的合并提交保存在 `observed_merge`。以新基线重新准备评审 |
| `merged` | 已核实 `merged_revision`。工厂重建或文件替换抛出异常时，接口返回 HTTP 409 并保存脱敏的 `reload_failed`。可按 `reason` 排查后重送。如果文件已生效而最终回执丢失，宿主核对原合并提交、当前执行版本与实际文件字节后补齐回执，主线随后前移也可恢复 |
| `active` | 发布成功；`execution_version` 为原版本，`activated_version` 为发布时生效的新版本。重复通知返回历史回执，不增加重载次数 |

隔离验收运行 S6-01 的 `read → process → check` 混合工作流。中间 Agent 调用实例的声明式子 Topic，子任务失败时可用其任务号关联监察调查和授权回放。真实 pi 通过回环固定模型编辑候选，在临时 Git 库模拟开发者的 squash 合并。首轮修复缺少字段的样本，重启后用新任务的调查修复空白样本，两轮均对照正常样本。验收还核对在途任务、失败重送和重启后的历史归档。可加 `--directory` 指定新目录，分别从 `fallback/review.md` 和 `normalize/review.md` 查阅两轮评审材料。[可复跑示例](../../examples/release_iteration.py) · [拒绝及漂移回归](../../tests/test_service_release.py)

```powershell
$piCli = Join-Path (npm root -g) '@earendil-works/pi-coding-agent/dist/bundle/cli.js'
python -m examples.release_iteration --pi-cli $piCli
```

## DEPLOY-003 提交、查询和重启验收

在同机第二个 PowerShell 终端运行以下命令，输入刚配置的服务令牌。客户端提交任务文本并可选择已注册的 Agent；模型凭据、可用 Agent 和文件路径由服务端配置。

```powershell
$base = 'http://127.0.0.1:8765'
$headers = @{ Authorization = 'Bearer ' + (Read-Host '输入服务令牌' -MaskInput) }
$job = Invoke-RestMethod "$base/tasks" -Method Post -Headers $headers -ContentType 'application/json; charset=utf-8' -Body '{"text":"订单小计120元，运费多少？"}'
$job.task_id
$until = (Get-Date).AddMinutes(2)
do {
    $record = Invoke-RestMethod "$base/tasks/$($job.task_id)" -Headers $headers
    if ($record.status -notin @('accepted','running')) { break }
    Start-Sleep -Seconds 1
} while ((Get-Date) -lt $until)
$record | Select-Object task_id,status,result,failure
```

成功受理返回 HTTP 202、`task_id`、`topic`、`workspace` 和 `route`，响应头 `Location` 指向查询地址。不满足[统一鉴权](#deploy-009-本机同源访问与鉴权)返回 401，非 JSON 请求返回 415，正文超过 64 KiB 时返回 413。文本须为非空字符串，正文接受 `text`、可选 `topic`、`history`、`workspace`、`session_id`；格式错误返回 400，任务号不存在返回 404。每次有效提交都创建新任务，等待超时后沿用原任务号查询。样例订单在成功时应得到免运费的回答，执行异常时查看 `status` 和 `failure`。[状态及失败含义](task-execution.md)

多轮入口沿用相同鉴权和 64 KiB 总正文上限：

- `session_id` 可省略；提供时必须是 1–128 字符的可打印 ASCII 字符串，不得含空白或控制字符。显式 null、空串、非字符串及超长值返回 HTTP 400 `INVALID_SESSION_ID`，不受理任务或分配工作目录。相同标识不去重提交、不改变任务隔离，也不隐式继承上下文。
- 服务通过受理元数据将标识与 `task.accepted` 原子写入现有 events 表，SQLite user_version 仍为 1，无新表。读回时从首个受理事件投影，重启后关联仍在；旧记录和省略标识的任务返回 null。若标识含已知凭据或被识别为凭据文本，保存为稳定 `redacted:<sha256>` 关联标识，避免泄密和遮盖后的串链；日志不增加 Session 标识。

- `history` 省略时为 `[]`，仅接受由 `{"role":"user"|"assistant","content":"非空文本"}` 组成的数组；不接受 system/tool 角色、额外键或附件，非法值返回 `INVALID_HISTORY`。声明式 Topic 通过 `history_binding` 显式传入历史；模块工作流使用自己的输入适配器，不覆盖部署的系统提示词。
- 自定义工作流通过 `input_fields={"text": str, "history": list}` 与节点的 `InputBinding("history", "history")` 显式接入上下文；服务为此类主题补齐省略的空历史。未声明 `history: list` 的旧主题继续接受原请求和空历史；非空历史返回 `HISTORY_UNSUPPORTED`，不受理任务。服务不隐式改写工作流节点的输入适配器。
- `workspace` 必须是本机已存在目录的绝对路径。服务在鉴权之后解析 `..` 和符号链接、校验目录存在，再绑定规范路径；无效值返回 `INVALID_WORKSPACE`。省略时仍分配独立目录。回执 `workspace` 保持仅返回目录名，绑定路径由调用方持有。失败受理只清理服务新建的空目录，不删除调用方目录。
- 目录绑定表示允许任务在服务账号权限下使用该目录，范围由调用方安排；不会创建沙箱、复制文件或隔离两个指向同一路径的会话。pi 应在预先准备的独立工作区启动。文件工具继续校验目录内路径，shell 能力仍以受信 Agent 配置为准。

[pi 使用入口](agent-workflow-usage.md#6-通过-pi-运行多轮工作流)自动保存当前分支的成功对话并复用工作区，不需要用户处理后台任务号。[多轮集成测试](../../tests/test_service_conversation.py)通过真实文件工具验证首轮写入、次轮读取和历史消息、两轮 SSE 与全景进展，以及非法输入和失败受理的目录所有权。

记下成功任务号与结果。用 Ctrl+C 正常停止前台进程，保持 `service.toml` 和数据目录，使用相同启动命令重开，在第二个终端再次查询原任务。验收条件是任务号、成功状态和结果均与重启前一致。强制中断时已经完成的任务仍可查询，尚未完成的任务由新宿主标为 `interrupted`。本仓库的[部署回归测试](../../tests/test_deployment.py)用本机模型接口替身调用真实运费工具，涵盖鉴权、提交及跨进程读回。

### 受理版本与回放材料

声明式 Topic 的新归档在 `definition.git_topic_path` 记录完整的仓内路径。热发布后，`definition.config_revision` 标识配置来源的合并提交，`definition.revision` 和 `code.revision` 标识运行任务的代码提交。后续调查以配置提交为修复与对照回放的基线。无单独配置提交的归档使用 `definition.revision`。历史任务按受理时的归档读取。

每个 HTTP 任务的第一条 `task.accepted` 记录在受理时可确定的 `execution_version` 和材料引用。版本标识取自发行提交、所选 Topic 的声明、其使用的 Agent 配置、SOUL 与技能内容、工具声明顺序、程序与回调绑定、受支持的模型服务地址及执行限额。重启或重载相同内容可得到相同标识。`snapshot_id` 继续关联单次注册，供全景图匹配。

提交者用 Bearer 在 `POST /tasks` 请求中加入布尔值 `"retain_replay_input": true`，授权为该次任务保存实际传入工作流的 `text` 和已声明的 `history`。省略或设为 false 只保留版本引用。其他类型返回 400 `INVALID_REPLAY_CONSENT`。服务在任务受理后将获准样本写入 `state_dir/replay/`，受理事件和对应 SSE 帧仅携带回放引用。使用服务账号的私有实例目录保管这些材料。

用 Bearer 查询 `GET /tasks/{id}/replay`。已有任务返回 200 和禁止缓存的 JSON，含 `task_id`、`topic`、`execution_version`、`replayable`。可回放时，`inputs` 是原样本，`definition` 中的 `source` 指向归档的声明式 Topic 或受信模块导出，`files` 以相对路径保存 TOML 的解析结果与原提示词、技能文本。`config_dir` 标明归档内的配置目录。`programs` 列出注册名与程序引用。`code.root` 和 `code.revision` 定位原安装发布目录，或定位本地 Git 仓库及其中仍可检出的原提交。`callbacks` 记录回调在节点、边或终点评估中的用途与代码位置。`model_services` 记录组装出的 ChatOpenAI 客户端实际使用的服务地址。安装模式的 `packages` 保存项目生产扩展、绑定组件及其运行依赖的可移植内容指纹，键为含版本的 `.dist-info` 目录名。受理时按已安装 wheel 的 `Requires-Dist`、版本范围、平台条件与所选扩展递归确定依赖。历史查询在原安装目录核对固定的 RECORD 和其中带摘要的文件内容。必需包或文件缺失、内容改变，或旧记录缺少完整依赖清单时返回 `deployment_unavailable`；恢复原文件后可重新查询。未知任务返回 404 `TASK_NOT_FOUND`。

| `reason` | 缺少的材料 |
| --- | --- |
| `legacy_admission`、`legacy_definition` | 受理记录没有版本元数据，或旧格式缺少工具顺序、回调和服务绑定证据 |
| `input_not_authorized`、`private_input` | 没有逐任务授权，或样本包含需脱敏内容。仍可读取已保留的版本定义 |
| `workspace_not_captured` | 显式绑定的目录或 Topic 所需的工作区内容未被授权归档 |
| `deployment_unversioned`、`program_unversioned`、`component_unversioned`、`callback_unversioned` | 无可确认的部署基线、程序引用或组件来源 |
| `model_binding_unavailable` | 模型端点含用户信息、查询参数、敏感值、非标准路径，或同步和异步客户端无法定位到同一服务 |
| `private_definition` | 定义含敏感值、任意 metadata 或无法确认可归档的组件构造参数 |
| `deployment_unavailable`、`definition_unavailable`、`sample_unavailable` | 原发行、定义或样本缺失、校验失败，或受理后样本写入中断 |

安装发布须保留版本目录及其虚拟环境。源码运行须使用有可读 Git 对象的干净代码基线和项目约束文件固定的依赖。Python 工作流工厂须从固定模块和声明确定性构建。最终输出、输入输出适配、字段合并、边条件和终点评估的函数均需有可定位的源码。声明式 TOML 的闭包从归档声明重建。无法从声明重建的 Python 闭包及未固定的回调来源有专门的缺料原因。服务保存配置声明，模型凭据仍由运行环境解析。ChatOpenAI 的服务地址只接受无凭据的 HTTP(S) 根地址或 `/v1`，包含认证信息或其他路径时只返回缺料原因。常用 model/ref、温度、token 上限、工具引用、CPU kernel 与中间件引用可归档；不透明插件参数及含私有信息的定义只报告材料不足。归档输入覆盖 JSON，外部文件和在线服务响应由回放执行方另行提供。

在已启动的实例上，可对任一中性文本 Topic 执行以下 PowerShell 示例；将主题名和文本替换为该实例的样本。双样本及其基线判据见[混合节点样本](../../examples/replay_samples.json)。

```powershell
$headers = @{ Authorization = "Bearer $env:TASK_API_TOKEN" }
$body = @{ topic = "sample-check"; text = '{"sample":"amber"}'; retain_replay_input = $true } | ConvertTo-Json
$task = Invoke-RestMethod http://127.0.0.1:8765/tasks -Method Post -Headers $headers -ContentType application/json -Body $body
Invoke-RestMethod "http://127.0.0.1:8765/tasks/$($task.task_id)/replay" -Headers $headers
```

[服务回放验收](../../tests/test_service_replay.py)通过 HTTP 核对在途重载、重启后取回原定义和样本，以及无授权、失效材料和旧记录的响应。

### 候选与基线对照回放

在项目虚拟环境中运行下面的 PowerShell 命令。第一条在新目录中创建候选裸仓库、判据和离线响应，分别验收修复和回归版本，并输出活动参照实例前后的任务 ID、产物摘要和外部写次数。临时回放进程从 Git 读取指定提交的声明式 Topic，使用本机受信的 Topic 编译器、StepEngine 和调度器。每个样本在每个版本下都有独立状态库和产物目录。[双样本演示](../../examples/compare_replays.py)

```powershell
$reports = python -m examples.compare_replays --directory replay-demo | ConvertFrom-Json
$refs = $reports.fixed.references
python -m task_service.replay_compare --repo replay-demo/candidates.git --baseline $refs.baseline --candidate $refs.candidate --topic-path $refs.topic_path --samples examples/replay_samples.json --criteria replay-demo/criteria.json --responses replay-demo/responses.json
```

`--repo` 接受裸仓库和普通仓库。回放只读取本地已有的 Git 对象，部分克隆缺少提交、树或所需 blob 时返回 `revision_or_blob_unavailable`，保留源对象库原状。`--topic-path` 指定仓内 TOML 文件。基线与候选的差异须完全落在该文件，Git 引用会固定为完整提交 ID。Python 模块或其他文件有差异时返回 `change_outside_isolated_topic`。替身只覆盖按最后一条用户提示查询的模型响应，使用 `history_binding` 的主题返回 `history_fixture_unavailable`。宿主程序、真实模型和在线服务的行为需要各自的隔离适配器。

- `--samples` 读取获准使用的 [JSON 样本数组](../../examples/replay_samples.json)。每例给出唯一 `case`、`topic`、`inputs` 与原执行终态 `baseline_status`。成功结束但质量退回的原样本可设 `baseline_passed: false`。可用 `baseline_failure` 固定原失败的 `code`、`node_key`、`stage` 或 `reason`。至少包含一例原失败与一例原通过。样本和逐例摘要保留 JSON 对象的键顺序，以对应 `dict` 输入实际渲染出的提示。也可把 Bearer 查询所得完整 JSON 放在样本的 `archive` 字段，替代 `inputs` 和 `topic`。回放核对可回放授权、归档版本摘要、提交和归档 Topic 内容。
- `--criteria` 是按 `case` 索引的预期结果 JSON，对字段值及其 JSON 类型作精确比较。成功执行且结果匹配才算样本通过。
- `--responses` 按 Agent 名、渲染后的提示文本两级索引固定响应字符串。模型和生产工具均由离线替身提供，每次命中都通过本地工具把响应写入本次任务的私有产物目录。未命中夹具返回 `recorded_response_unavailable`。样本、响应及回执按私有材料保管。

CLI 在标准输出写 JSON。退出码 0 表示原基线已重现且候选样本全部通过。退出码 1 表示候选未通过，其中 `regression: true` 标明原通过的样本退化。候选输入契约拒绝原样本时，该例记录 `status: rejected`、`failure.stage: admission`、`failure.code: INVALID_INPUT` 和空任务号，随后继续对照其余样本。基线拒绝样本则无法重现原执行。退出码 2 的 `reason` 标明缺少样本、无法隔离或 `baseline_not_reproduced` 等不可验证情形。逐例记录任务号、节点终态、失败字段、预期与实际结果摘要和工具产物摘要。每次调用重新执行；`comparison_id` 绑定提交对、Topic 路径、样本、判据、离线响应及环境引用。环境引用包括受信回放源码摘要、Python 和平台版本、已安装包名称与版本摘要。运行结束后删除私有临时目录，调用者可将标准输出留作发布审核证据。[对照回放验收](../../tests/test_service_replay_compare.py)

## DEPLOY-005 显式选路与规则路由

每次 `POST /tasks` 按以下顺序选路，目标始终是 `GET /topics` 列出的已注册主题：

1. 正文含 `topic` 时直接使用该目标，例如 `{"text":"你好","topic":"shipping"}`。类型或空值错误返回 HTTP 400 `INVALID_ROUTE`，未知目标返回 `UNKNOWN_TOPIC`。旧 `agent` 请求字段已移除，作为未知字段返回 `EXPECTED_TEXT`。
2. 未显式指定时，依次匹配已生效的规则，首次匹配即确定目标。
3. 没有规则命中时使用 `default_topic`；没有默认值时返回 HTTP 400 `NO_DEFAULT_TOPIC`。完全没有 Topic 时统一返回 `NO_TOPICS_CONFIGURED`。上述无效选路均不受理任务、不创建工作目录。

受理响应的 `route` 为 `{"mode":"explicit","topic":"general"}`、`{"mode":"default","topic":"shipping"}` 或 `{"mode":"rule","rule_id":"shipping-prefix","topic":"shipping"}`。路由依据绑定受理时的快照，受理期间重载或移除旧 Agent 不改变回执和在途执行版本。服务 INFO 日志记录任务号、mode、rule_id、target 和 revision，忽略输入文本、规则内容及底层异常；已知服务令牌和模型密钥在标识符中出现时也会遮蔽。

默认读取启动配置目录的 `routes.toml`；文件不存在或规则为空表示无规则。也可在 `service.toml` 设置 `routes_file = "routing/custom.toml"`，路径相对 service.toml 所在目录解析，显式指定的文件必须可读。规则路径和内容可通过 `POST /admin/reload` 一起更新，无需重启。规则文件示例：

```toml
[[rules]]
id = "urgent"
priority = 20
topic = "shipping"
keywords = ["加急", "优先处理"]

[[rules]]
id = "shipping-prefix"
priority = 10
topic = "shipping"
prefix = "运费"

[[rules]]
id = "order-number"
priority = 0
topic = "shipping"
regex = '订单[0-9]+'
```

每条规则要求唯一 `id`（1..128 位 ASCII 字母、数字、下划线或连字符），目标 `topic` 必填且必须已注册（不接受 `agent`）。`priority` 为整数、缺省 0，数值越大越先匹配，同值按文件声明顺序匹配。`prefix`、`keywords`、`regex` 恰选一种：前缀与关键词区分大小写，关键词列表中任一非空字符串包含于文本即命中；regex 使用预编译的 Python `re.search`，可用 Python 内联标志控制匹配，表达式必须为非空字符串。文件只接受 `rules` 数组，规则不接受未知字段。

路由文件由可信部署者维护。当前正则匹配没有执行超时保障，部署者应避免对长文本产生大量回溯的表达式。服务正文仍受 64 KiB 限制。

未知目标、重复 ID、无效表达式、非法字段或文件在采集校验期间继续变化会拒绝整次启动或重载。重载返回统一的安全错误摘要，保留旧路由表、Agent 配置和 revision；删除被规则引用的 Topic 时必须同步修改相关规则。默认 routes.toml 删除后成功重载会恢复无规则状态；显式 routes_file 缺失会拒绝重载。[路由回归测试](../../tests/test_service_routing.py)覆盖匹配顺序、显式优先、错误回退、规则文件变化与在途版本隔离。

已成功任务接受经鉴权的质量退回，使用 `POST /tasks/{id}/rejections` 写入持久事件。专用监察消费者可在线或离线读取业务库。请求体、冲突响应、消费者启动和查询命令见[失败与质量退回的监察](event-query.md#event-006-失败与质量退回的监察)。

## DEPLOY-006 任务观测与 SSE

以下接口均使用[统一鉴权](#deploy-009-本机同源访问与鉴权)，不满足条件时返回 401；未知任务返回 404。查询参数非法、重复或包含未知字段返回 HTTP 400 `INVALID_PAGE`；读取存储失败返回 503 `STORE_UNAVAILABLE`。参数中的整数使用非负十进制字符串。

| 接口 | 参数与响应 |
| --- | --- |
| `GET /tasks` | 可选 status、topic、limit（默认 50，1..200）、cursor。返回 `{tasks: [...], next_cursor: string或null}`。在运行库摘要上增加 `session_id` 和 `snapshot_id` 投影；其余摘要字段、倒序、筛选和游标约束见[任务列表](task-execution.md#任务列表) |
| `GET /tasks/{id}/events` | 可选 view（默认 program，可选 model）、after_seq（默认 0）、limit（默认 100，1..500）。直接返回读取器的 `{events: [...], next_after_seq: 整数}`，不改变事件内容及序号；[事件分页约束](event-query.md#event-001-查询与分页) |
| `GET /tasks/{id}/stream` | 接受与 events 相同的查询参数，以 `text/event-stream` 推送下表事件。未传 after_seq 时可用 Last-Event-ID 请求头恢复；显式 after_seq 优先 |
| `GET /tasks/{id}/nodes/{node_run_id}/diagnostics` | 无查询参数。返回该任务中一次节点运行的脱敏诊断，结构见下文。任务不存在返回 404 `TASK_NOT_FOUND`，节点运行号不属于该任务返回 404 `NODE_NOT_FOUND` |
| `GET /topics/{topic}/graph` | 无查询参数。未知主题返回 404 `UNKNOWN_TOPIC`；非法或多余查询参数返回 400 `INVALID_PAGE`。返回静态拓扑与节点身份摘要 `{topic, revision, snapshot_id, requires_workspace, input_fields, nodes, edges}`，含义见下文 |
| `GET /stream` | 无查询参数，统一鉴权，以 `text/event-stream` 推送服务级全局任务摘要与概览变化（见下文）；不推送完整事件正文、输入文本、提示词或大体积产物 |
| `GET /status` | 无查询参数。返回 active_tasks、agent_count、topic_count、revision、snapshot_id、reload_at、last_reload、io_limits、resources、topics_summary，以及带 session_id 的最近 100 条任务摘要 tasks 和 next_cursor，含义见下文 |

SSE 使用 UTF-8，每帧以空行分隔，JSON 位于单行 `data:`。它是已提交事件的增量流；需要逐 Token 内容时不能据此假定模型支持该能力。

| SSE event | data 与含义 |
| --- | --- |
| `snapshot` | `{task: TaskRecord, next_after_seq: 请求游标}`，连接建立后首先返回当前状态快照；TaskRecord 与 GET /tasks/{id} 相同 |
| `workflow` | 一条完整 EventRecord；`id:` 为其 seq，按选定视图逐页递增；不重写事件类型 kind |
| `terminal` | `{task: TaskRecord, next_after_seq: 已发送的最后游标}`；确认 succeeded、failed、interrupted 或 cancelled 后，读完该视图的已提交尾页再发送并关闭连接。model 视图没有任务生命周期事件时仍会正常结束 |
| `error` | `{error: 安全错误码}`；已发送响应头后存储读取失败以此结束，不再改写 HTTP 状态或输出底层异常 |

服务级全局摘要流 `GET /stream` 的事件帧如下：

| 全局 SSE event | data 与含义 |
| --- | --- |
| `snapshot` | `{tasks: [...], status: {...}}`；连接建立后立即发送当前活跃任务（`accepted`/`running`）摘要数组与服务概览；status 不重复携带 HTTP 历史任务页 |
| `task_update` | 任务或节点状态变化时推送一条完整任务摘要，字段与 `snapshot.tasks[]` 相同。以 `task_id` 替换旧摘要，前端按 `(topic, session_id)` 聚合各轮；无 Session 时独立成链 |
| `status_update` | 服务概览对象；当活跃任务数、重载版本或概览字段变化时按增量推送，不重复携带 HTTP 历史任务页 |
| `error` | `{error: 安全错误码}`；已发送响应头后存储读取失败以此结束 |

`GET /tasks/{id}`、`POST /tasks/{id}/cancel` 与任务 SSE 中的 `TaskRecord` 同样向后兼容包含 `failure_category` 字段。

全景任务摘要保留 `task_id`、`topic`、`status`、`active_node_keys`、`failure_code`、`failure_category` 和 `updated_at`，并提供下列信息。

- `snapshot_id` 标识任务受理时选定的配置快照，由服务生成并随 `task.accepted` 持久化。任务列表、状态页任务摘要及全景流均投影该标识，旧任务缺失时返回 null。状态概览和主题拓扑返回当前配置的标识；每次启动或成功重载都会生成新标识。
- `session_id` 为持久化会话标识或 null；`accepted_at`、`started_at`、`ended_at` 为原始生命周期时间，前端以受理时间固定轮次顺序，不用会随进度变化的 updated_at 排轮次。
- `GET /status` 在服务概览外提供 `tasks` 和 `next_cursor`：最近 100 条任务摘要（含终态、session_id），更多历史沿用 `GET /tasks?limit=100&cursor=...` 分页。它不是完整会话历史，任务页与统计分别读取当前快照。高频 SSE 的 status 对象只包含概览，Session 信息放在 snapshot.tasks 与 task_update 中。

- `nodes[]` 按节点开始顺序列出实际启动的节点，每项含 `node_key`、`node_run_id`、`status`、`started_at`、`ended_at`。尚未执行的条件分支不计入进度。已中断任务中遗留的 running 节点随任务显示终态。
- 失败节点另带 `failure`，其中 `unit` 指向故障组装单元，缺少该证据时为 null。`human_reason` 只给出固定类别摘要，例如「模型额度耗尽」。`impact=task` 表示故障限于该任务，`workflow` 表示观察到宿主或编排异常。程序处理当前样本失败（`PROGRAM_FAILED`、`stage=program`）时，已失败的节点显示「程序节点执行失败」，影响范围为 `task`。程序输出字段缺失或声明值无法编码（`stage=output`，含 CPU 程序）关联工作流契约，影响范围为 `workflow`。其他任务的进度由它们各自的摘要给出。
- `workflow_healthy` 表示这条链路是否未观察到宿主、编排或节点输入输出适配故障。单个模型报 429 时该值为 true，链路仍可有失败节点。该字段不代替服务存活探针。

服务每 0.25 秒检查新状态和事件，空闲 15 秒发送 `: heartbeat` 注释保活。客户端断开会结束该连接的轮询；服务关闭会取消所有活动流（含单任务流与全局摘要流），包括等慢客户端写出的请求，无悬挂协程泄漏。每个流直接读取持久事件或轻量任务活动快照，没有另建事件缓存或常驻订阅任务。单任务流客户端重连须保留任务、视图和最后收到的 workflow id；终态连接可以直接恢复读到 terminal。执行终态之后的可选评估不属于本流等待范围；声明式 TOML Topic 未配置评估器。

`active_tasks` 是某次只读快照中 accepted/running 的任务总数；不计终态后的评估。`agent_count`、`topic_count`、`revision` 来自当前生效配置；`reload_at` 为最近成功快照的 UTC 时间（含启动快照）。`last_reload` 为 `{at, status}`：启动时是 `{at: null, status: "not_requested"}`，每次管理重载后记录尝试时间和 succeeded/failed；失败不改变 revision、reload_at 或注册表。`io_limits` 为 `{active, queued}`，报告启动时实际采用的 I/O 配置，重载中修改这两项仍需重启。`resources` 为 `{io, cpu}` 只读瞬时容量水位，每项含 `active`、`queued`、`active_limit`、`queue_limit`，读取不抢调度锁、不阻塞任务推进。`topics_summary` 在同一次 SQLite 只读快照中按 `topic` 聚合当前状态计数（含 `accepted`、`running`、`succeeded`、`failed`、`interrupted`、`cancelled`，已注册但尚无任务的主题计为全 0）。概览不返回配置路径、提示词、输入正文或凭据。

`GET /topics/{topic}/graph` 返回已注册主题的静态拓扑与节点身份摘要：`input_fields` 为输入字段名到类型名字符串的映射；`nodes` 每项含 `node_key`、`input_bindings`（`[{name, field, source_node}]`）与 `output_fields`。程序节点另含 `program_name`。Agent 节点另含 `agent_name` 和 `agent_summary`，摘要仅公开 `model_ref`、`tools`、`deferred_tools`、`middleware`、`skills`。`edges` 每项含 `source`、`target` 与布尔值 `conditional`。接口由 [topology.py](../../task_service/topology.py) 序列化，不返回 Python 可调用对象、提示词正文、原始 metadata 或凭据；热重载后 `revision` 与摘要同步更新。

沿用上文的 `$base` 与 `$headers`，列表调用可用 `Invoke-RestMethod "$base/tasks?status=running&limit=20" -Headers $headers`；事件调用可用 `Invoke-RestMethod "$base/tasks/$($job.task_id)/events?view=program" -Headers $headers`。浏览器原生 EventSource 无法直接设置本接口所需的 Authorization 头，应用应使用支持请求头的流式 HTTP 客户端。

[观测回归测试](../../tests/test_service_observability.py)验证 HTTP 与读取器结果一致、鉴权及参数错误、实时 I/O 水位与分 Topic 统计、两视图增量与断点恢复、四终态跨页排空、全局摘要流多主题实时推送与脱敏、心跳断连、存储失败及关闭时的清理；[拓扑回归测试](../../tests/test_service_topology.py)验证静态拓扑序列化、多节点 DAG 与条件边、热重载同步、404/400 及敏感字段脱敏。

[组合验收](../../tests/test_service_integration.py)覆盖受理期间移除路由目标并重载：旧任务的路由回执、状态与完整 SSE 事件保持一致，新提交使用新规则；重载失败后服务概览和旧规则继续可用。

### 单节点白盒诊断

`GET /tasks/{id}/nodes/{node_run_id}/diagnostics` 供通过[统一鉴权](#deploy-009-本机同源访问与鉴权)的观测者按需读取。响应含任务号、Topic、节点身份与起止时间、状态和 `workflow_healthy`，还包括下列证据。

| 字段 | 如何使用 |
| --- | --- |
| `units` | `prompt`、`tools`、`middleware`、`model` 均含 `status` 与 `summary`。执行中显示已观察到的证据，尚无证据时为 `unused`。节点结束后以 `node.diagnostic` 的四单元状态为准 |
| `failure_locator` | 有 Agent 故障证据时含 `unit`、`arch_layer`、`code_location`、`human_reason` 和已记录的安全上游字段 `error_type`、`upstream_status`。成功、尚未归因或没有 Agent 故障证据时为 null |
| `steps[]` | 依 `step_index` 递增，每步的 `events[]` 依节点事件的 `seq` 排序，以 `work_id`、`call_ref` 关联。读 `step.context.payload` 获得完整脱敏的 `system`、`messages`、`tools`，用 `step.delivery` 核对是否实际生成。`model.output` 含模型消息与工具调用参数，`model.error`、`tool.error` 和 `tool.feedback` 保留细粒度错误与纠错反馈 |
| `queue_ns`、`execution_ns` | 节点和每步分别报告各工作项的累计排队与执行纳秒数。并行工具的耗时各自计入，不等同于墙钟耗时。没有完整测量时返回 null，已知没有排队时可为 0 |

服务在写入白盒事件时脱敏，并在诊断响应处再次应用当前 `sensitive_values`，包括服务令牌与配置的模型密钥。诊断响应发送 `Cache-Control: no-store`。提示词和业务消息仍可能涉及私密内容，请勿把诊断响应写入全景日志或浏览器持久存储。

### 可选前端静态托管

`task_service` 可通过 [static_ui.py](../../task_service/static_ui.py) 在根路径 `/` 及非 API 的 SPA 路由上托管预构建的观测台静态产物（含 `index.html`）。仅托管和查看观测台无需 Node.js；使用内嵌终端时需要上述 pi 宿主运行环境：

- **产物发现顺序**：依次检查 `service.toml` 的可选 `ui_dist_dir`（相对配置文件目录解析，仅启动时生效）、环境变量 `TASK_UI_DIST_DIR`，以及已安装发布目录内与 `venv/` 同级的 `ui_dist/`。启动器、前台和 systemd 使用相同的发现顺序。安装器从 `--ui-dist <目录>` 或源码检出目录已有的 `frontend/dist/` 复制产物。
- **纯 API 回退**：未配置且未找到含 `index.html` 的静态目录时，服务正常以纯 API 模式启动，不影响既有部署与接口行为。
- **鉴权与路由隔离**：仅在静态托管启用时对非保留 API 前缀（`/health`、`/tasks`、`/agents`、`/topics`、`/status`、`/stream`、`/admin`、`/terminal`、`/ws`）的 `GET` / `HEAD` 请求开放静态资源与 SPA 回退；`/health` 保持公开，指定终端 WebSocket 握手使用一次性票据，其余 API 路径及非 `GET` / `HEAD` 请求使用[统一鉴权](#deploy-009-本机同源访问与鉴权)与既有错误码，已鉴权的未知 API 子路径返回 404，绝不回退至 `index.html`；静态文件读取校验规范路径归属 `ui_dist` 根目录以阻止路径穿越。[部署回归测试](../../tests/test_deployment.py)覆盖静态托管、SPA 回退、路径穿越防护、API 鉴权隔离及缺失产物纯 API 回退。

## DEPLOY-007 取消任务与执行保护

调用 `POST /tasks/{id}/cancel` 时使用与提交任务相同的[统一鉴权](#deploy-009-本机同源访问与鉴权)，无需请求体。成功返回 HTTP 200 及当前 TaskRecord，未知任务返回 404 TASK_NOT_FOUND，鉴权失败返回 401。取消已受理或运行中的任务会产生 cancelled 终态。已结束的任务保留原终态，重复请求可以安全重试。可用 `GET /tasks?status=cancelled` 筛选，或通过任务 SSE 读取 terminal 帧。

在 service.toml 中设置的保护参数应用于随后启动的宿主。例如 `max_tokens = 8000` 在任务累计上报用量超过 8000 后触发 TOKEN_BUDGET_EXCEEDED。每次及累计用量可从 `GET /tasks/{id}/events` 的 model.usage 事件读取。完整参数语义、失败码及协作式取消边界见[任务规范](task-execution.md#task-004-执行状态)。

## Linux 常驻运行和升级

仓库附带 [systemd 单元](../../deploy/agent-workflow.service)。下面是 Ubuntu 首次部署的完整路径。从包含安装器的检出根目录以部署者账号执行。系统需具备 Python 3.12 的 venv 模块。

```sh
set -e
getent passwd agent-workflow >/dev/null || sudo useradd --system --user-group --home-dir /var/lib/agent-workflow --shell /usr/sbin/nologin agent-workflow
sudo install -d -m 0755 -o "$(id -un)" -g "$(id -gn)" /opt/agent-workflow/releases
revision=$(git rev-parse --verify HEAD)
release="/opt/agent-workflow/releases/$revision"
umask 022
python3.12 -B deploy/install.py --revision "$revision" --target "$release"
sudo ln -s "$release" /opt/agent-workflow/current
sudo install -d -m 0750 -o root -g agent-workflow /etc/agent-workflow
sudo install -m 0640 -o root -g agent-workflow "$release/service.example.toml" /etc/agent-workflow/service.toml
sudoedit /etc/agent-workflow/service.toml
```

在配置中设置 `state_dir = "/var/lib/agent-workflow"`。systemd 会创建该目录并将其交给服务账号。每次将新版本安装到全新的目录，配置只在首次安装时复制。

由管理员创建凭据文件，写入两行 `TASK_API_TOKEN=实际令牌` 和 `OPENAI_API_KEY=实际密钥`。使用兼容模型服务时在此配置对应地址。安装单元后启动服务并检查状态。

```sh
sudo install -m 0600 /dev/null /etc/agent-workflow/service.env
sudoedit /etc/agent-workflow/service.env
sudo install -m 0644 "$release/agent-workflow.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now agent-workflow
systemctl status agent-workflow
curl --fail http://127.0.0.1:8765/health
```

服务日志通过 `journalctl -u agent-workflow` 查看。监听范围为本机，令牌持有者可提交任务、列出已有任务并查询其状态与事件。对公网开放或按用户划分访问权限需要另设接入策略。

升级时先将新提交安装到另一个发布目录，检查 `REVISION`，停旧服务后备份完整的 `state_dir` 与部署配置。切换启动路径（systemd 使用 `current`），用相同配置启动并查询升级前的一个成功任务。回退前确认新旧版本的数据兼容性；如需恢复备份，先停服务并保留切换后新产生的数据。任务记录和工作文件应按业务保留期处理。

### 宿主停机时的进程外监察

在宿主外启动探针，访问本机指定端口的公开 `GET /health`。探测之间等待一秒，每次连接与读取超时为两秒。为每个宿主使用专用的可写状态目录，安装 production 依赖。

```sh
python -m task_service.host_monitor probe --port 8765 --revision-file /opt/agent-workflow/current/REVISION --state ./host-watch --watch
```

首次非就绪探测在 `outages.json` 中生成 `outage_id`，保存 UTC 开始时间、端口、公开症状和当时读取的 Git 发行版本。连续失败沿用同一周期，首次恢复就绪时填入 `recovered_at`。只有实际探测到就绪才能分开两次故障。探针仅保存 HTTP 状态或固定症状。版本文件缺失或格式无效时 `release` 为 null。每次探测读取发行版本。若服务持续不可用而发行版本发生变化，探针在同一周期追加含时间、版本和症状的证据；最外层 `release` 表示最近一次非就绪探测记录的版本。旧格式的首条证据沿用原周期记录的版本。同一版本连续失败共用该条证据。省略 `--watch` 只探测一次；常驻模式遇到其他探针持有写锁时等待下一轮再探测。

从第二个终端受理调查。消费进程使用监察模型凭据及专用的 `host-watch/inspections` 目录，运行[只读监察工作流](event-query.md#event-006-失败与质量退回的监察)。宿主停机期间也可运行以下两条命令。常规值守可给 `inspect` 加上 `--watch`，持续接受已记录的故障。

```sh
python -m task_service.host_monitor inspect --state ./host-watch
python -m task_service.host_monitor list --state ./host-watch
```

已受理调查以持久化的周期号去重，包括中断后状态为 `interrupted` 的调查。消费前就已恢复的周期也能调查。`list` 返回每个周期的证据、调查任务号、结论或失败信息、恢复时间；尚未受理时 `investigation` 为 null。`list` 先读取监察账本，再读取保留历史探针的故障周期。并发加入的探针可能先于它的调查看到；已返回的调查所引用的探针和样本可在同一结果中查到。

**带样本的启动故障。** 复现期间让探针继续运行，将调查进程设为按需受理。准备可公开的最小 JSON 样本，将示例中的 `release` 替换为该周期某条非就绪探针证据记录的完整 Git 提交号。其他三项分别描述复现步骤、实际结果和期望行为。样本上限为 16 KiB，各字段的原文与公开投影均最长 2048 字符，首尾空白计入长度。

```json
{"release":"<完整 Git 提交号>","steps":"在最小 service.toml 中加入 unknown_setting=true 后启动。","observed":"启动报 Unknown deployment settings。","expected":"移除过期设置后宿主应通过 /health 检查。"}
```

```sh
python -m task_service.host_monitor list --state ./host-watch
python -m task_service.host_monitor inspect --state ./host-watch --outage <上一步的周期号> --sample public-startup.json
python -m task_service.host_monitor list --state ./host-watch
```

首次受理选取样本所属发行版本的最后一条非就绪证据；省略样本则选取周期内最新非就绪证据。调查的 `trigger.release`、`trigger.seq` 固定该次观测。已知凭据和结构化凭据字段经过投影。周期内从未观察到的版本或试图变更已受理调查的样本会报错。即使后续又观测到新版，原调查仍可按周期号读回，重送原样本会返回空的新增调查列表。可修复结论须同时引用本次探针和对应的公开复现样本，其序号在同一周期内保持稳定。[停机与恢复回归](../../tests/test_service_host_monitor.py)

可将上述 `list` 的单条故障周期导出给本机修复工作流。它使用单独的状态目录、模型绑定和只读基线源库，根据已调查的特定发行版本生成独立 Git 候选。部署时由修复进程创建私有状态目录。复用已有位置须确认其权限仅允许该账户访问，Windows 可保留 SYSTEM 和本机管理员的权限。调用方法见[生成隔离修复候选](agent-workflow-usage.md#生成隔离修复候选)。
