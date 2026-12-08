# Multi-Topic-Agent-System

一个使用显式白盒 StepEngine 的 Python Agent 组装与并发工作流项目。AgentFactory 装配模型、工具和中间件；每次模型与工具调用交给独立执行器，WorkflowRuntime 管理多任务、节点并行、资源限额、SQLite 状态与执行证据。

## 单机部署

已有 Git 和 Python 3.12 的机器，在检出的仓库根目录执行：

```sh
python deploy/start.py
```

首次运行按当前提交安装，默认使用运费助手。提供 `OPENAI_API_KEY` 或在提示时输入模型密钥即可。命令在服务就绪后打印地址并退出，后台进程继续接受任务。再次执行会显示运行中的实例。停止命令是 `python deploy/start.py stop`。

部署者可从只读 Git 仓库安装指定提交，启动本机任务服务，提交任务并在重启后查询结果。配置、密钥和任务数据放在仓库外。安装、接入模型、系统服务和升级步骤见[生产部署指南](docs/specs/deployment.md)。

## 开发安装与验证

需要 Python 3.12+。在仓库根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -c constraints.txt ".[production]" "pytest>=8,<10"
python -m pytest -q
python -m examples.verify_workflows_end_to_end
```

离线示例使用脚本模型，实际执行 Agent 组装、并行工具、子进程和独立数据库读取，无需模型密钥。调用真实模型时按[使用指南](docs/specs/agent-workflow-usage.md)安装可选的 `chat` 依赖并配置凭据。

## 文档入口

- [AGENTS.md](AGENTS.md)：开发 AI 的阅读和维护规则。
- [文档目录](docs/README.md)：领域、规范、架构与计划。
- [任务执行规范](docs/specs/task-execution.md)：输入输出和验收要求。
- [任务运行架构](docs/architecture/task-runtime.md)：从提交任务到白盒步进、原子调用调度和结果保存。
- [当前计划](docs/plans/current.md)：工作进度、未完成项和验证范围。

知识检查：

```powershell
python scripts/check_knowledge.py check
python scripts/check_doc_sync.py --base HEAD
```

`--base HEAD` 检查未提交工作；提交间核验使用父提交或 PR 基准。文件快照和文档映射不能代替文字内容的审核。
