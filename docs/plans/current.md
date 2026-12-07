# 当前进度表

按本次需求的职责或任务编号查表。每个编号只有一行，跨职责工作共用同一行。没有匹配行表示该职责没有已登记的工作。职责与代码目录的对应关系见[接手说明](README.md#跨会话接手)。

**登记范围**　2026-12-06，`main`。开发时的工作区基准为 `68ebac7dcdda5c78dce9d611657a350bbd1a8f08`，各项验收适用的版本见对应记录。

| 职责 | 编号与目标 | 状态 | 最近已核实的进展和证据 | 下一步或解除阻塞的条件 |
| --- | --- | --- | --- | --- |
| 开发流程 | ENG-05 变更方案目录与并行交付规范 | 已完成 | 分支 `docs/task-proposal-workflow`（基准 `0f9a328`）。新增[变更方案模板](proposals/TEMPLATE.md)，在[AGENTS.md](../../AGENTS.md)与[计划规则](README.md#方案文档与并行交付规范)固化“规划落 main、独立分支 `task/<ID>` 并行、依赖与写域约束、共享快照收口”通用规范。`test_check_knowledge` 与 `test_doc_sync` 39 项测试全通过。 | 合并入 `main` 后，按新规范在 `main` 登记阶段一方案（`SRV-01`~`SRV-04`）。 |
| 开发流程 | ENG-04 职责拆分后的文档复核 | 已完成 | 基准 `9ab7eb8`，交付分支 `codex/documentation-responsibilities`。在独立 Git 仓库复现拆分：遗漏归属时门禁失败，错归事件时单文件资源规范断言失败，正确登记后下一次仅改接收文件会触发资源规范和三份通用文档。[回归用例](../../tests/test_doc_sync.py) | 本地完整 pytest 通过 255 项及 10 个子测试。JUnit 确认架构扫描和离线端到端均执行，0 跳过。后续开发按[职责拆分与移交](../architecture/documentation-sync.md#职责拆分与移交)验收。 |
| 开发流程 | ENG-03 显式跨层依赖许可 | 已完成 | 集成基准 `13b4bdc`。未登记新包和运行库反向导入服务层均报错。同步 DEP-02 时门禁报出 `deploy/start.py:85`，开发者确认许可部署层 → 服务层，反向仍失败。[回归用例](../../tests/test_architecture_boundaries.py)及全量 250 项、4 个子测试通过，0 跳过；JUnit 检查会拒绝架构扫描缺失或跳过。 | [PR #3](https://github.com/ybyn-X/Multi-Topic-Agent-System/pull/3) 提供分支改动及远端检查。合并由开发者决定。 |
| 发布与 CI | DEP-02 一条命令启动常驻服务 | 已完成 | 独立工作树 `codex/one-command-service`，基准 `d7a7d96`。使用同版启动器在 Windows 空实例从 Git 安装并启动，启动命令退出后健康检查通过，重复启动复用 PID，停止后重启成功，源码检出干净。全量 242 项测试和 4 个子测试通过。[启动契约](../specs/deployment.md#一条命令启动) · [回归测试](../../tests/test_deployment.py) | 启动入口的交付与合并见 [PR #2](https://github.com/ybyn-X/Multi-Topic-Agent-System/pull/2)。验收覆盖服务生命周期，真实模型凭据由部署环境提供。 |
| 发布与 CI | DEP-01 只读部署 | 已完成 | 实现版 `d7a7d96`。Windows 只读检出拒绝写入探针，独立环境 `pip check` 通过。用本机模型替身调用真实运费工具，任务 `fc82216bfec04611aee2b6fa71942a03` 重启后仍返回「0 元」，包括 Git 元数据在内的 170 个文件内容一致。全量 241 项及 4 个子测试通过，Ubuntu systemd 单元通过静态校验。 | [部署指南](../specs/deployment.md)给出按版本安装与重启验收方法。[部署分支 CI](https://github.com/ybyn-X/Multi-Topic-Agent-System/actions?query=branch%3Acodex%2Fread-only-deployment)按提交展示 Windows、Ubuntu 运行结果及只读安装检查。 |
| 开发流程 | ENG-02 跨会话接手 | 已完成 | 从开发入口查职责可定位 REL-01、REL-02，也能辨认尚无任务的职责。已用这条接手路径核对上次中断的验收。[接手规则](README.md#跨会话接手) | 本地交付已结束。下一项开发工作按所属职责登记。 |
| 开发流程 | ENG-01 架构边界 | 已完成 | 最终 240 项测试和 4 个子测试通过，离线端到端已执行。[本地验收记录](archive/architecture-boundaries-v1.md) | 本地验收已结束。发布工作另见 REL-01。 |
| 发布与 CI | REL-01 形成可发布版本 | 已完成 | [发布提交 9bb5113](https://github.com/ybyn-X/Multi-Topic-Agent-System/commit/9bb511380be1db38938446d8a7179d111ed5b5e7) 已快进合入远端 main。独立干净检出通过严格知识检查及完整 pytest，240 项和 4 个子测试通过，0 跳过，离线端到端已执行。 | 对应提交的远端检查见 REL-02。 |
| 发布与 CI | REL-02 核实 GitHub 合并检查 | 已完成 | 9bb5113 的[知识检查](https://github.com/ybyn-X/Multi-Topic-Agent-System/actions/runs/47615818365)及[Windows／Ubuntu 运行测试](https://github.com/ybyn-X/Multi-Topic-Agent-System/actions/runs/47615818344)均通过。两种系统均执行了离线端到端门禁。 | 核实时 GitHub 返回 main 未启用分支保护，适用规则为空。启用必需检查仍待安排，依据见 [ADR-0002](../architecture/adr/0002-github-knowledge-check.md)。 |

单项验收的具体版本、结果与限制见该行证据。较早的工作流接入记录可从[归档索引](archive/README.md)追溯。更新表格的方法见[计划规则](README.md)。
