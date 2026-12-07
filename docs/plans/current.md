# 当前进度表

按本次需求的职责或任务编号查表。每个编号只有一行，跨职责工作共用同一行。没有匹配行表示该职责没有已登记的工作。职责与代码目录的对应关系见[接手说明](README.md#跨会话接手)。

**登记范围**　2026-12-07，接手基准 `main` `b7b4d55`；两项独立分支交付后由 Codex 主会话在 `codex/stage1-routing-observability` 集成复核。历史已完成项的验收适用版本见对应记录。

| 职责 | 编号与目标 | 状态 | 最近已核实的进展和证据 | 下一步或解除阻塞的条件 |
| --- | --- | --- | --- | --- |
| 发布与 CI、运行工作流、组装 Agent | SRV-01 多 Agent 动态注册与配置热重载边界 | 已完成 | `feat/stage1-service-upgrade`（基准 `dc66ba1`，实现提交 `cc45a6a`）已通过独立复核：核对 `WorkflowRuntime.sync_topics` 锁与在途隔离、`prepare_snapshot` 路径逃逸/TOCTOU 检测及 `metadata` 脱敏、`reload_boundary` 启动边界全覆盖、`POST /admin/reload` 失败回退与兼容旧配置，全量测试与架构/文档门禁均通过。[执行回执](proposals/stage1-service-upgrade.md#srv-01-执行回执2026-12-07)。 | 已通过 PR #6（`b7b4d55`）合入 `main`；已知权衡：成功配置临时快照保留至宿主退出清理，后续高频重载可按需加引用计数。 |
| 发布与 CI | SRV-02 服务入口路由机制（显式 + 规则热重载） | 已完成 | 基准 `main` `b7b4d55`，分支 `task/SRV-02`（集成至 `codex/stage1-routing-observability` `4628517`）。已通过独立复核：核对显式/规则/默认选路、冲突与未知目标 400、可重载规则校验与 TOCTOU 防护及脱敏日志，全量测试与门禁通过。[执行回执](proposals/stage1-service-upgrade.md#srv-02-执行回执2026-12-07) · [集成回执](proposals/stage1-service-upgrade.md#srv-02--srv-03-集成回执2026-12-07)。 | 已通过独立复核，待 `codex/stage1-routing-observability` 推送并合入 `main`。 |
| 保存与查询、发布与 CI | SRV-03 控制面观测 API 与 SSE 实时流 | 已完成 | 基准 `main` `b7b4d55`，分支 `task/SRV-03`（集成至 `codex/stage1-routing-observability` `83f1580`）。已通过独立复核：核对 `list_tasks` keyset 分页与游标过滤绑定、不升 SQLite schema、HTTP 事件与概览接口、SSE 断点续传/尾页排空/心跳与停机清理，全量测试与门禁通过。[执行回执](proposals/stage1-service-upgrade.md#srv-03-执行回执2026-12-07) · [集成回执](proposals/stage1-service-upgrade.md#srv-02--srv-03-集成回执2026-12-07)。 | 已通过独立复核，待 `codex/stage1-routing-observability` 推送并合入 `main`。 |
| 管理资源、运行工作流、发布与 CI | SRV-04 执行保护（取消、超时、步数与 Token 统计） | 待安排 | 方案草稿已写入专题，前置依赖：`SRV-03`，建议分支：`task/SRV-04`，含两项待确认契约。[阶段一方案](proposals/stage1-service-upgrade.md#srv-04执行保护任务取消超时最大步数与-token-用量采集) | `SRV-03` 合入 `main` 且开发者确认取消终态（`cancelled` vs `failed`）与 Token 预算熔断策略后改为 `待开始`。 |
| 开发流程 | ENG-05 变更方案目录与并行交付规范 | 已完成 | 已通过 PR #5（`dc66ba1`）合入 `main`。新增[变更方案模板](proposals/TEMPLATE.md)，在[AGENTS.md](../../AGENTS.md)与[计划规则](README.md#方案文档与并行交付规范)固化“规划落 main、独立分支 `task/<ID>` 并行、依赖与写域约束、共享快照收口”通用规范。`test_check_knowledge` 与 `test_doc_sync` 39 项测试全通过。 | 已合入 `main`，后续任务按新规范执行。 |
| 开发流程 | ENG-04 职责拆分后的文档复核 | 已完成 | 基准 `9ab7eb8`，交付分支 `codex/documentation-responsibilities`。在独立 Git 仓库复现拆分：遗漏归属时门禁失败，错归事件时单文件资源规范断言失败，正确登记后下一次仅改接收文件会触发资源规范和三份通用文档。[回归用例](../../tests/test_doc_sync.py) | 本地完整 pytest 通过 255 项及 10 个子测试。JUnit 确认架构扫描和离线端到端均执行，0 跳过。后续开发按[职责拆分与移交](../architecture/documentation-sync.md#职责拆分与移交)验收。 |
| 开发流程 | ENG-03 显式跨层依赖许可 | 已完成 | 集成基准 `13b4bdc`。未登记新包和运行库反向导入服务层均报错。同步 DEP-02 时门禁报出 `deploy/start.py:85`，开发者确认许可部署层 → 服务层，反向仍失败。[回归用例](../../tests/test_architecture_boundaries.py)及全量 250 项、4 个子测试通过，0 跳过；JUnit 检查会拒绝架构扫描缺失或跳过。 | [PR #3](https://github.com/ybyn-X/Multi-Topic-Agent-System/pull/3) 提供分支改动及远端检查。合并由开发者决定。 |
| 发布与 CI | DEP-02 一条命令启动常驻服务 | 已完成 | 独立工作树 `codex/one-command-service`，基准 `d7a7d96`。使用同版启动器在 Windows 空实例从 Git 安装并启动，启动命令退出后健康检查通过，重复启动复用 PID，停止后重启成功，源码检出干净。全量 242 项测试和 4 个子测试通过。[启动契约](../specs/deployment.md#一条命令启动) · [回归测试](../../tests/test_deployment.py) | 启动入口的交付与合并见 [PR #2](https://github.com/ybyn-X/Multi-Topic-Agent-System/pull/2)。验收覆盖服务生命周期，真实模型凭据由部署环境提供。 |
| 发布与 CI | DEP-01 只读部署 | 已完成 | 实现版 `d7a7d96`。Windows 只读检出拒绝写入探针，独立环境 `pip check` 通过。用本机模型替身调用真实运费工具，任务 `fc82216bfec04611aee2b6fa71942a03` 重启后仍返回「0 元」，包括 Git 元数据在内的 170 个文件内容一致。全量 241 项及 4 个子测试通过，Ubuntu systemd 单元通过静态校验。 | [部署指南](../specs/deployment.md)给出按版本安装与重启验收方法。[部署分支 CI](https://github.com/ybyn-X/Multi-Topic-Agent-System/actions?query=branch%3Acodex%2Fread-only-deployment)按提交展示 Windows、Ubuntu 运行结果及只读安装检查。 |
| 开发流程 | ENG-02 跨会话接手 | 已完成 | 从开发入口查职责可定位 REL-01、REL-02，也能辨认尚无任务的职责。已用这条接手路径核对上次中断的验收。[接手规则](README.md#跨会话接手) | 本地交付已结束。下一项开发工作按所属职责登记。 |
| 开发流程 | ENG-01 架构边界 | 已完成 | 最终 240 项测试和 4 个子测试通过，离线端到端已执行。[本地验收记录](archive/architecture-boundaries-v1.md) | 本地验收已结束。发布工作另见 REL-01。 |
| 发布与 CI | REL-01 形成可发布版本 | 已完成 | [发布提交 9bb5113](https://github.com/ybyn-X/Multi-Topic-Agent-System/commit/9bb511380be1db38938446d8a7179d111ed5b5e7) 已快进合入远端 main。独立干净检出通过严格知识检查及完整 pytest，240 项和 4 个子测试通过，0 跳过，离线端到端已执行。 | 对应提交的远端检查见 REL-02。 |
| 发布与 CI | REL-02 核实 GitHub 合并检查 | 已完成 | 9bb5113 的[知识检查](https://github.com/ybyn-X/Multi-Topic-Agent-System/actions/runs/47615818365)及[Windows／Ubuntu 运行测试](https://github.com/ybyn-X/Multi-Topic-Agent-System/actions/runs/47615818344)均通过。两种系统均执行了离线端到端门禁。 | 核实时 GitHub 返回 main 未启用分支保护，适用规则为空。启用必需检查仍待安排，依据见 [ADR-0002](../architecture/adr/0002-github-knowledge-check.md)。 |

单项验收的具体版本、结果与限制见该行证据。较早的工作流接入记录可从[归档索引](archive/README.md)追溯。更新表格的方法见[计划规则](README.md)。
