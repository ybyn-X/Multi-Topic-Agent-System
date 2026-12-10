# 任务看板入口（GitHub Issues）

本仓库的活跃任务进度与认领状态已迁移至 **GitHub Issues**，不再在 Git 文本表中手工维护动态状态，以消除并行分支合并冲突与合入后手工归档。

- **在线看板**：[GitHub Issues](https://github.com/ybyn-X/Multi-Topic-Agent-System/issues)
- **新会话接手命令**：
  ```powershell
  gh issue list --state open
  gh issue list --state open --label status:ready
  ```

## 标签约定

| 标签 | 含义 |
| --- | --- |
| `status:ready` | 前置依赖已合入 `main`，契约已锁定，可直接认领切分支开工 |
| `status:in-progress` | 已有会话/独立 worktree 正在实施 |
| `status:blocked` | 前置依赖未满足，或存在待开发者拍板的越界/设计决策 |

## 闭环方式

1. 认领 `status:ready` 的 Issue，从 `main` 切出 `task/<任务编号>`（并行任务使用独立 `git worktree`）。
2. 按对应方案文档中的外部契约与门禁实施，跑通测试、文档同步检查与知识快照记录。
3. 提交、推送并创建 PR，**PR 正文写明 `Closes #<Issue号>` 及完整执行回执**；合并 PR 后由 GitHub 自动关闭 Issue，随即同步本地 `main`、将前置依赖已合入 `main` 的下游 Issue 从 `status:blocked` 解锁为 `status:ready`，并清理已合并任务的旧 `git worktree` 与本地分支。

## 方案与历史归档

- 下一阶段方案：[阶段六执行方案（通用工作流与受控迭代）](proposals/stage6-workflow-iteration.md)。依赖和任务契约见方案，认领状态以 GitHub Issues 为准。
- 工作台专题方案：[阶段五执行方案（V1.1 本机 Topic / Session 工作台与实时链路）](proposals/stage5-local-daemon-ux.md)（同源零鉴权、常驻终端双层恢复、一键重载、托管会话精确关联与金融监控式几何链路） · [变更方案模板](proposals/TEMPLATE.md)
- 已合入专题方案：[阶段四执行方案（V1 单人成品版）](proposals/stage4-whitebox-panoramic-v1.md)（`V1-01`～`V1-08` 均已合入 `main`）
- 历史归档（已冻结）：[阶段二执行方案（已结项）](archive/stage2-flow-observability.md) · [阶段三执行方案（已废弃）](archive/stage3-performance-resilience.md) · [2026-12 已完成归档](archive/completed-2026-12.md) · [归档索引](archive/README.md) · [计划规则](README.md)
