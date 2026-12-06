# 当前进度表

按本次需求的职责或任务编号查表。每个编号只有一行，跨职责工作共用同一行。没有匹配行表示该职责没有已登记的工作。职责与代码目录的对应关系见[接手说明](README.md#跨会话接手)。

**登记范围**　2026-12-06，`main`。开发时的工作区基准为 `68ebac7dcdda5c78dce9d611657a350bbd1a8f08`，各项验收适用的版本见对应记录。

| 职责 | 编号与目标 | 状态 | 最近已核实的进展和证据 | 下一步或解除阻塞的条件 |
| --- | --- | --- | --- | --- |
| 发布与 CI | DEP-02 一条命令启动常驻服务 | 已完成 | 独立工作树 `codex/one-command-service`，基准 `d7a7d96`。使用同版启动器在 Windows 空实例从 Git 安装并启动，启动命令退出后健康检查通过，重复启动复用 PID，停止后重启成功，源码检出干净。全量 242 项测试和 4 个子测试通过。[启动契约](../specs/deployment.md#一条命令启动) · [回归测试](../../tests/test_deployment.py) | 本地交付完成。验收验证服务生命周期，真实模型凭据由部署环境提供。 |
| 发布与 CI | DEP-01 只读部署 | 待验证 | 本会话 `codex/read-only-deployment`，基准 `9a4ef29`。目标为从只读 Git 版本及外部配置启动单机服务，复用[运行架构](../architecture/task-runtime.md)。全量 241 项及 4 个子测试通过，部署测试从安装包受理任务、执行运费工具并在重启后查回同一结果。 | 从本分支的独立只读检出执行[按版本安装与验收](../specs/deployment.md)，核对源目录未写入。 |
| 开发流程 | ENG-02 跨会话接手 | 已完成 | 从开发入口查职责可定位 REL-01、REL-02，也能辨认尚无任务的职责。已用这条接手路径核对上次中断的验收。[接手规则](README.md#跨会话接手) | 本地交付已结束。下一项开发工作按所属职责登记。 |
| 开发流程 | ENG-01 架构边界 | 已完成 | 最终 240 项测试和 4 个子测试通过，离线端到端已执行。[本地验收记录](archive/architecture-boundaries-v1.md) | 本地验收已结束。发布工作另见 REL-01。 |
| 发布与 CI | REL-01 形成可发布版本 | 已完成 | [发布提交 9bb5113](https://github.com/ybyn-X/Multi-Topic-Agent-System/commit/9bb511380be1db38938446d8a7179d111ed5b5e7) 已快进合入远端 main。独立干净检出通过严格知识检查及完整 pytest，240 项和 4 个子测试通过，0 跳过，离线端到端已执行。 | 对应提交的远端检查见 REL-02。 |
| 发布与 CI | REL-02 核实 GitHub 合并检查 | 已完成 | 9bb5113 的[知识检查](https://github.com/ybyn-X/Multi-Topic-Agent-System/actions/runs/47615818365)及[Windows／Ubuntu 运行测试](https://github.com/ybyn-X/Multi-Topic-Agent-System/actions/runs/47615818344)均通过。两种系统均执行了离线端到端门禁。 | 核实时 GitHub 返回 main 未启用分支保护，适用规则为空。启用必需检查仍待安排，依据见 [ADR-0002](../architecture/adr/0002-github-knowledge-check.md)。 |

单项验收的具体版本、结果与限制见该行证据。较早的工作流接入记录可从[归档索引](archive/README.md)追溯。更新表格的方法见[计划规则](README.md)。
