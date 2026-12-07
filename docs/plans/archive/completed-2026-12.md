# 2026-12 已完成任务归档

**归档日期**：2026-12-07（归档基准 `main` `0123a05`）。本页保存从[当前进度表](../current.md)迁出的已完成任务记录与验收证据，供追溯版本与回执；现行契约以[产品规范](../../specs/README.md)与[架构说明](../../architecture/README.md)为准。

| 职责 | 编号与目标 | 完成与合入版本 | 核心交付与验收证据 | 遗留备注 |
| --- | --- | --- | --- | --- |
| 开发流程 | ENG-06 看板化 current.md 与计划文档 CI 快车道 | PR #8（`0123a05`），实现 `3078da7` | 看板化瘦身 `current.md`、建立 2026-12 归档表并在 `.github/workflows/test.yml` 加入纯计划文档快车道；文档同步与知识检查通过 | 后续已按分支保护要求将 `paths-ignore` 升级为始终回报成功的路径判断 job |
| 保存与查询、发布与 CI | SRV-03 控制面观测 API 与 SSE 实时流 | PR #7（`d83a5db`），实现 `83f1580` | `WorkflowReader.list_tasks` keyset 分页与游标过滤绑定（不升 SQLite schema）、`GET /tasks`、`/tasks/{id}/events`、`/tasks/{id}/stream`（SSE 断点续传/尾页排空/心跳/停机清理）、`/status`；联合全量 pytest **319 项、12 子测试通过，0 跳过**。[执行回执](../proposals/stage1-service-upgrade.md#srv-03-执行回执2026-12-07) · [集成回执](../proposals/stage1-service-upgrade.md#srv-02--srv-03-集成回执2026-12-07) | 无 |
| 发布与 CI | SRV-02 服务入口路由机制（显式 + 规则热重载） | PR #7（`d83a5db`），实现 `4628517` | 显式 / 规则 / 默认选路、冲突与未知目标 400、可重载 `routes.toml` / `routes_file` 校验与 TOCTOU 防护、脱敏路由日志、旧客户端兼容；联合全量 pytest **319 项、12 子测试通过，0 跳过**。[执行回执](../proposals/stage1-service-upgrade.md#srv-02-执行回执2026-12-07) · [集成回执](../proposals/stage1-service-upgrade.md#srv-02--srv-03-集成回执2026-12-07) | 无 |
| 发布与 CI、运行工作流、组装 Agent | SRV-01 多 Agent 动态注册与配置热重载边界 | PR #6（`b7b4d55`），实现 `cc45a6a`、`a39fd53` | `WorkflowRuntime.sync_topics` 锁与在途隔离、`prepare_snapshot` 路径规范解析/逃逸与 TOCTOU 防护、`reload_boundary` 启动边界全覆盖、`GET /agents`、`/topics`、`POST /admin/reload`；全量 pytest **264+ 项、12 子测试通过，0 跳过**。[执行回执](../proposals/stage1-service-upgrade.md#srv-01-执行回执2026-12-07) | 已知权衡：成功配置临时快照保留至宿主退出清理，后续高频重载可按需加引用计数 |
| 开发流程 | ENG-05 变更方案目录与并行交付规范 | PR #5（`dc66ba1`），实现 `bf190e4` | 新增[变更方案模板](../proposals/TEMPLATE.md)，在[AGENTS.md](../../../AGENTS.md)与[计划规则](../README.md#方案文档与并行交付规范)固化“规划落 main、独立分支 `task/<ID>` 并行、依赖与写域约束、共享快照收口”规范；知识与文档同步 39 项测试全通过 | 后续在 PR #7 补充集成分支一次合入与终审停机门规则 |
| 开发流程 | ENG-04 职责拆分后的文档复核 | PR #4（`0f9a328`），实现 `cb5cdc0` | 独立 Git 仓库复现拆分归属断言；全量 pytest 255 项及 10 子测试通过，0 跳过。[回归用例](../../../tests/test_doc_sync.py) · [职责拆分与移交](../../architecture/documentation-sync.md#职责拆分与移交) | 无 |
| 开发流程 | ENG-03 显式跨层依赖许可 | PR #3（`9ab7eb8`），实现 `0206629` | 许可部署层 → 服务层，拒绝未登记新包和反向导入；全量 pytest 250 项及 4 子测试通过，0 跳过。[回归用例](../../../tests/test_architecture_boundaries.py) | 无 |
| 发布与 CI | DEP-02 一条命令启动常驻服务 | PR #2，基准 `d7a7d96` | Windows 空实例从 Git 安装并启动，健康检查、PID 复用、停止重启通过；全量 242 项及 4 子测试通过。[启动契约](../../specs/deployment.md#一条命令启动) · [回归测试](../../../tests/test_deployment.py) | 真实模型凭据由部署环境提供 |
| 发布与 CI | DEP-01 只读部署 | 基准 `d7a7d96` | Windows 只读检出拒绝写入、`pip check` 通过、本机模型替身重启回读一致、Ubuntu systemd 静态校验通过；全量 241 项及 4 子测试通过。[部署指南](../../specs/deployment.md) | 无 |
| 开发流程 | ENG-02 跨会话接手 | 本地交付完成 | 验证从入口按职责定位已有任务与未登记职责。[接手规则](../README.md#跨会话接手) | 无 |
| 开发流程 | ENG-01 架构边界 | 本地交付完成 | 最终 240 项及 4 子测试通过，离线端到端已执行。[本地验收记录](architecture-boundaries-v1.md) | 无 |
| 发布与 CI | REL-01 形成可发布版本 | `9bb5113` 合入 `main` | 独立干净检出通过严格知识检查及完整 pytest（240 项及 4 子测试，0 跳过） | 无 |
| 发布与 CI | REL-02 核实 GitHub 合并检查 | `9bb5113` 远端检查通过 | 知识检查与 Windows／Ubuntu 运行测试均通过，双系统执行离线端到端门禁 | `main` 尚未启用 GitHub 分支保护与必需检查，待安排（见[ADR-0002](../../architecture/adr/0002-github-knowledge-check.md)） |

[返回当前进度表](../current.md) · [返回历史资料索引](README.md)
