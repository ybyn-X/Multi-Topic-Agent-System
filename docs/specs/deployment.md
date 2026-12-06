# 从只读仓库部署单机任务服务

适合一台机器、一个可信调用方和一个由部署者指定的 Agent。进程监听 `127.0.0.1`，受理任务后立即返回任务号。自带样例使用 `shipping` 运费助手。部署需要 Git 读取权限、Python 3.12（含 venv 和 pip）、安装依赖的网络或内部包索引，以及模型服务凭据。程序以普通服务账号运行。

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

样例中的 `agent` 选择服务端 Agent，默认使用安装包内的配置。使用自定义 Agent 时，将其 `agents/<名称>/config.toml`、`SOUL.md`、引用的技能文件和受信组件准备好，再把 `config_dir` 指向包含 `agents/` 的目录。相对路径从服务 TOML 所在目录解析。只有部署者能修改配置；例如启用带 shell 工具的 Agent 会赋予任务执行服务账号命令的能力。

| 位置 | 内容与写入者 |
| --- | --- |
| 发布目录 | 安装器写入程序、虚拟环境、配置样例和版本号。服务可在源码仓库不可访问时启动 |
| 实例下的 `service.toml` | 由部署者维护 Agent、端口、I/O 活跃数和排队上限。部署配置独立于版本切换 |
| 进程环境 | `TASK_API_TOKEN` 用于调用本机服务，取独立生成的随机令牌。`OPENAI_API_KEY` 用于样例模型；兼容服务可另设 `OPENAI_BASE_URL` 并在 Agent 配置指定对应模型 |
| `state_dir/data/` | SQLite 任务记录与写宿主锁，服务账号可写。一个目录同时只运行一个写宿主 |
| `state_dir/workspaces/` | 每次提交分配独立工作目录，受理回执中的 `workspace` 对应该目录名 |

首次安装后从凭据管理器取值，在启用服务的终端中执行。API 令牌限可打印、无空格的 ASCII 字符。

```powershell
$env:TASK_API_TOKEN = Read-Host '输入部署者生成的服务令牌' -MaskInput
$env:OPENAI_API_KEY = Read-Host '输入模型 API 密钥' -MaskInput
Set-Location $instance
& $servicePython -Im task_service --config (Join-Path $instance 'service.toml')
```

启动时检查 Agent 是否能组装、是否取得写宿主锁。访问 `GET /health` 返回 `{"status":"ready"}` 表示本机服务已就绪。首个实际任务用于验证远端模型凭据、访问权限和可用性。

## DEPLOY-003 提交、查询和重启验收

在同机第二个 PowerShell 终端运行以下命令，输入刚配置的服务令牌。客户端只提交任务文本；模型凭据、Agent 和文件路径由服务端决定。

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

成功受理返回 HTTP 202、`task_id`、`topic`、`workspace`，响应头 `Location` 指向查询地址。无有效令牌返回 401，非 JSON 请求返回 415，正文超过 64 KiB 时返回 413。文本须为非空字符串且只接受 `text` 字段，格式错误返回 400，任务号不存在返回 404。每次有效提交都创建新任务，等待超时后沿用原任务号查询。样例订单在成功时应得到免运费的回答，执行异常时查看 `status` 和 `failure`。[状态及失败含义](task-execution.md)

记下成功任务号与结果。用 Ctrl+C 正常停止前台进程，保持 `service.toml` 和数据目录，使用相同启动命令重开，在第二个终端再次查询原任务。验收条件是任务号、成功状态和结果均与重启前一致。强制中断时已经完成的任务仍可查询，尚未完成的任务由新宿主标为 `interrupted`。本仓库的[部署回归测试](../../tests/test_deployment.py)用本机模型接口替身调用真实运费工具，涵盖鉴权、提交及跨进程读回。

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

服务日志通过 `journalctl -u agent-workflow` 查看。监听范围为本机，令牌持有者可提交任务并查询已知任务号。对公网开放或按用户划分访问权限需要另设接入策略。

升级时先将新提交安装到另一个发布目录，检查 `REVISION`，停旧服务后备份完整的 `state_dir` 与部署配置。切换启动路径（systemd 使用 `current`），用相同配置启动并查询升级前的一个成功任务。回退前确认新旧版本的数据兼容性；如需恢复备份，先停服务并保留切换后新产生的数据。任务记录和工作文件应按业务保留期处理。
