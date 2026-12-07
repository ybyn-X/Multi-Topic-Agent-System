# 当前进度表

本表为按状态分组的活跃任务看板，每个编号只占一行，仅保留精简元信息与方案/回执链接。历史已完成项与详细验收证据见[2026-12 已完成归档](archive/completed-2026-12.md)及[归档索引](archive/README.md)；更新规则见[计划说明](README.md)。

**基准**：2026-12-07，`main`（`d83a5db`，PR #7 已合入）。

## 待开始

| 职责 | 编号与目标 | 前置依赖 | 建议分支 | 方案与要点 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 管理资源、运行工作流、发布与 CI | SRV-04 执行保护（取消、超时、步数与 Token 预算熔断） | SRV-03（已合入） | `task/SRV-04` | [阶段一方案](proposals/stage1-service-upgrade.md#srv-04执行保护任务取消超时最大步数与-token-预算熔断)（已锁定：`cancelled` 终态、Token 采集 + 可选 `max_tokens` 熔断） | 从 `main` 切出 `task/SRV-04` 实施，跑全量测试与门禁后移入「待验证」并停止 |

## 进行中

（当前无）

## 待验证

| 职责 | 编号与目标 | 前置依赖 | 分支 / 基准 | 方案与验证证据 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 开发流程 | ENG-06 看板化 current.md 与计划文档 CI 快车道 | 无 | `task/ENG-06`（基准 `c4c4088`） | 看板化瘦身 + [2026-12 归档](archive/completed-2026-12.md) + `.github/workflows/test.yml` 纯计划文档 `paths-ignore` 快车道；文档同步与知识检查通过 | 推送建 PR，经复核合并入 `main` 后归档本行 |

## 待安排 / 阻塞

| 职责 | 编号与目标 | 前置依赖 / 阻塞条件 | 建议分支 | 说明 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 发布与 CI | 启用 `main` 分支保护与必需检查（REL-02 后续） | 待开发者在 GitHub 仓库设置安排 | — | 依据见[ADR-0002](../architecture/adr/0002-github-knowledge-check.md)；若启用 `Runtime contract tests` 为必需检查，需同步将 `test.yml` 的 `paths-ignore` 改为始终回报成功的路径判断 job | 开发者决定启用时一并调整 `test.yml` 与 GitHub 分支规则 |
