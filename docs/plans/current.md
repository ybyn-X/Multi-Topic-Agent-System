# 当前进度表

本表为按状态分组的活跃任务看板，每个编号只占一行，仅保留精简元信息与方案/回执链接。历史已完成项与详细验收证据见[2026-12 已完成归档](archive/completed-2026-12.md)及[归档索引](archive/README.md)；更新规则见[计划说明](README.md)。

**基准**：2026-12-07，`main`（`0123a05`，PR #8 已合入）。

## 待开始

| 职责 | 编号与目标 | 前置依赖 | 建议分支 | 方案与要点 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 管理资源、运行工作流、发布与 CI | SRV-04 执行保护（取消、超时、步数与 Token 预算熔断） | SRV-03（已合入） | `task/SRV-04` | [阶段一方案](proposals/stage1-service-upgrade.md#srv-04执行保护任务取消超时最大步数与-token-预算熔断)（已锁定：`cancelled` 终态、Token 采集 + 可选 `max_tokens` 熔断） | 从 `main` 切出 `task/SRV-04` 实施，跑全量测试与门禁后移入「待验证」并停止 |
| 前端观测面 | UI-01 任务流实时观测前端工作台（MVP） | SRV-03（已合入） | `task/UI-01` | [阶段二方案](proposals/stage2-flow-observability.md#ui-01任务流实时观测前端工作台mvp)（React + Vite + React Flow，纯 `frontend/` 写域，与 `SRV-04` 零冲突并行；L1 全局并发大盘 + L2 DAG 实时图 + L3 节点诊断与耗时甘特） | 从 `main` 切出 `task/UI-01` 并行实施，跑通前端门禁与架构/知识检查后移入「待验证」并停止 |

## 进行中

（当前无）

## 待验证

| 职责 | 编号与目标 | 前置依赖 | 分支 / 基准 | 方案与验证证据 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 开发流程 | ENG-06 看板化 current.md 与计划文档 CI 快车道 | 无 | `task/ENG-06`（基准 `c4c4088`） | 看板化瘦身 + [2026-12 归档](archive/completed-2026-12.md) + `.github/workflows/test.yml` 纯计划文档 `paths-ignore` 快车道；文档同步与知识检查通过 | 推送建 PR，经复核合并入 `main` 后归档本行 |

## 待安排 / 阻塞

| 职责 | 编号与目标 | 前置依赖 / 阻塞条件 | 建议分支 | 说明 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 发布与 CI、管理资源 | OBS-01 静态拓扑与节点身份接口 + 实时资源水位 | `SRV-03` 已合入；建议待 `SRV-04` 合入后开工以避免 `observability.py` 写域冲突 | `task/OBS-01` | [阶段二方案](proposals/stage2-flow-observability.md#obs-01静态拓扑与节点身份接口--实时资源水位)（`GET /topics/{topic}/graph` + `GET /status` 实时 I/O & CPU 水位与分 Topic 统计） | `SRV-04` 合入 `main` 后移入「待开始」 |
| 运行工作流、发布与 CI | OBS-02 故障分层归因规范化 + 服务级全局摘要 SSE | `SRV-04` | `task/OBS-02` | [阶段二方案](proposals/stage2-flow-observability.md#obs-02故障分层归因规范化--服务级全局摘要-sse)（5 层故障归因 + `NODE_FAILED(stage=agent)` 安全 reason 细化 + `GET /stream`） | `SRV-04` 合入 `main` 后与 `OBS-01` 衔接推进 |
| 前端观测面、发布与 CI | UI-02 全量观测契约接入与 `aiohttp` 静态托管集成 | `UI-01`、`OBS-01`、`OBS-02` | `task/UI-02` | [阶段二方案](proposals/stage2-flow-observability.md#ui-02全量观测契约接入与-aiohttp-静态托管集成)（接入静态图、全局流与取消控制，目标机只读部署无需 Node.js） | 前置三项合入 `main` 后移入「待开始」 |
| 发布与 CI、运行工作流 | OBS-03 服务层多节点工作流注册入口（可选扩展） | `SRV-01` 已合入；待确认多节点声明方式（Python 模块 vs 声明式 TOML） | `task/OBS-03` | [阶段二方案](proposals/stage2-flow-observability.md#obs-03可选独立扩展服务层多节点工作流注册入口)（使运行服务原生加载与热重载多节点 DAG） | 开发者确认声明方式后补齐契约并移入「待开始」 |
| 发布与 CI | 启用 `main` 分支保护与必需检查（REL-02 后续） | 待开发者在 GitHub 仓库设置安排 | — | 依据见[ADR-0002](../architecture/adr/0002-github-knowledge-check.md)；若启用 `Runtime contract tests` 为必需检查，需同步将 `test.yml` 的 `paths-ignore` 改为始终回报成功的路径判断 job | 开发者决定启用时一并调整 `test.yml` 与 GitHub 分支规则 |
