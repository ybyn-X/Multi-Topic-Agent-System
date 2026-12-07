# 当前进度表

本表为按状态分组的活跃任务看板，每个编号只占一行，仅保留精简元信息与方案/回执链接。历史已完成项与详细验收证据见[2026-12 已完成归档](archive/completed-2026-12.md)及[归档索引](archive/README.md)；更新规则见[计划说明](README.md)。

**基准**：以 `git log main` 为准；本表仅维护活跃待办、写域与并行排期，不再手工硬编码 `main` 合并 SHA。

## 待开始

| 职责 | 编号与目标 | 前置依赖 | 建议分支 | 方案与要点 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 前端观测面 | UI-01 任务流实时观测前端工作台（MVP） | SRV-03（已合入） | `task/UI-01` | [阶段二方案](proposals/stage2-flow-observability.md#ui-01任务流实时观测前端工作台mvp)（React + Vite + React Flow，纯 `frontend/` 写域，与 `SRV-04` 零冲突并行；L1 全局并发大盘 + L2 DAG 实时图 + L3 节点诊断与耗时甘特） | 从 `main` 切出 `task/UI-01` 并行实施，跑通前端门禁与架构/知识检查后移入「待验证」，自动提交、校验、推送建 PR 后停机 |

## 进行中

（当前无）

## 待验证

| 职责 | 编号与目标 | 前置依赖 | 执行分支与位置 | 最近证据 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 管理资源、运行工作流、发布与 CI | SRV-04 执行保护 | SRV-03（已合入） | `task/SRV-04`，主工作区 | 基准 `2129e3e`。[执行回执](proposals/stage1-service-upgrade.md#srv-04-执行回执)。变基后 `python -m pytest -q --junitxml=build/srv04-rebase-contracts.xml` 通过 346 项及 12 个子测试，架构和端到端均执行 | 在 [PR #14](https://github.com/ybyn-X/Multi-Topic-Agent-System/pull/14) 核对取消事务、时限/步数与 Token 预算，查验远端 CI |
| 发布与 CI、管理资源 | OBS-01 静态拓扑与节点身份接口 + 实时资源水位 | `SRV-03`、`SRV-04`（均已合入） | `task/OBS-01`，独立工作树 `项目-OBS-01` | 基准 `4fbba0a`。[执行回执](proposals/stage2-flow-observability.md#obs-01-执行回执)。`python -m pytest -q` 通过 349 项及 12 个子测试，`check_doc_sync.py --source task_service/topology.py --expect-doc docs/specs/deployment.md`、`check_doc_sync.py --base main` 与 `check_knowledge.py check` 均通过 | 在 PR 中复核 `GET /topics/{topic}/graph` 拓扑脱敏、热重载同步、`GET /status` 实时资源水位与分 Topic 统计，查验远端 CI 后由开发者合并 |
| 运行工作流、发布与 CI | OBS-02 故障分层归因规范化 + 服务级全局摘要 SSE | `SRV-04`、`OBS-01`（均已合入） | `task/OBS-02`，独立 worktree（`项目-OBS-02`） | 基准 `f1eb03b`（已 rebase `main`）。[执行回执](proposals/stage2-flow-observability.md#obs-02-执行回执)。`pytest -q` 354 passed / 12 subtests，`check_doc_sync --base main` 与 `check_knowledge check --require-git` 均通过 | 复审 PR #16 中的 5 层故障归因、`stage=agent` 安全 `reason` 与 `GET /stream` 全局摘要流，查验远端 CI |

## 待安排 / 阻塞

| 职责 | 编号与目标 | 前置依赖 / 阻塞条件 | 建议分支 | 说明 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 前端观测面、发布与 CI | UI-02 全量观测契约接入与 `aiohttp` 静态托管集成 | `UI-01`、`OBS-01`、`OBS-02` | `task/UI-02` | [阶段二方案](proposals/stage2-flow-observability.md#ui-02全量观测契约接入与-aiohttp-静态托管集成)（接入静态图、全局流与取消控制，目标机只读部署无需 Node.js） | 前置三项合入 `main` 后移入「待开始」 |
| 发布与 CI、运行工作流 | OBS-03 服务层多节点工作流注册入口（可选扩展） | `SRV-01` 已合入；待确认多节点声明方式（Python 模块 vs 声明式 TOML） | `task/OBS-03` | [阶段二方案](proposals/stage2-flow-observability.md#obs-03可选独立扩展服务层多节点工作流注册入口)（使运行服务原生加载与热重载多节点 DAG） | 开发者确认声明方式后补齐契约并移入「待开始」 |
