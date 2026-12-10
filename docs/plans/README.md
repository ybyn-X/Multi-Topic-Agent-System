# 执行计划

本目录回答「做什么、下一步、什么阻塞、凭什么算完成」。功能约定在 Spec，内部设计在架构，概念含义在 domains。

| 文档 | 内容 |
| --- | --- |
| [任务看板入口](current.md) | 指向 GitHub Issues 动态看板、标签约定与 `gh issue list` 接手入口（不再在 Git 中维护动态状态表） |
| [变更方案模板](proposals/TEMPLATE.md) | 跨模块与复杂任务的通用方案模板（契约、依赖、写域与验收门禁） |
| [阶段六执行方案（通用工作流与受控迭代）](proposals/stage6-workflow-iteration.md) | 混合程序与 Agent 节点、可追溯版本、事件监察、候选回放与一次人工确认后的生效；七项独立交付及其依赖 |
| [阶段五执行方案（V1.1 本机 Topic / Session 工作台与实时链路）](proposals/stage5-local-daemon-ux.md) | 单机同源零鉴权、常驻终端热/冷恢复与原生 `pi` Resume、URL 状态保持、一键重载、托管会话精确关联与金融监控式几何链路（`V1.1-01`～`V1.1-04`，含 `V1.1-02A`） |
| [阶段四执行方案（V1 单人成品版）](proposals/stage4-whitebox-panoramic-v1.md) | 已全量合入 `main`：白盒步进底座、四级全景观测、外部 Harness（`pi`）对接与零配置内嵌终端工作台（`V1-01`～`V1-08`） |
| [历史资料索引](archive/README.md) | 已结束工作的复现依据、结项/废弃方案（含[阶段一](archive/stage1-service-upgrade.md)、[阶段二](archive/stage2-flow-observability.md)与已废弃的[阶段三](archive/stage3-performance-resilience.md)）、冻结的 2026-12 归档与旧任务卡 |

## 跨会话接手

**定位任务。** 从 [AGENTS.md](../../AGENTS.md) 进入[任务看板入口](current.md)，运行 `gh issue list --state open` 或 `gh issue list --state open --label status:ready` 定位活跃任务 Issue；未建 Issue 但收到明确新需求时直接建 Issue 或按当前需求推进。

| 职责 | 覆盖范围 |
| --- | --- |
| 组装 Agent | AgentFactory、Builder、配置、工具、中间件与技能接入 |
| 运行工作流 | 提交任务、编排节点、绑定输入输出、分支与恢复 |
| 管理资源 | 并发限额、排队、过载与线程/进程执行 |
| 保存与查询 | 状态、SQLite、事件、执行证据与只读查询 |
| 开发流程 | 项目知识、架构约束、检查器与跨会话交接 |
| 发布与 CI | 可发布提交、远端运行、合并检查与独立环境部署 |

**核实真值。** 接手前用 `git status --short --branch`、`git log -3 --oneline`、`git diff HEAD -- <路径>` 及 `??` 新文件核对现状。真值优先级：**代码与行为以源码和测试为准，是否已合入 `main` 以 `git log main` 为准，仓库外配置未实时查询一律标「待核验」，GitHub Issues 仅作任务调度与状态跟踪**。`status:blocked` 项仅在依赖满足或开发者拍板后推进。

**过程落笔与并行协作。** 认领 `status:ready` Issue 时可将其标签切换为 `status:in-progress`（遇阻切回 `status:blocked` 并评论原因），不在 Git 的 `current.md` 中写动态流水，避免并行分支冲突；跨工作树接手依赖可见提交或显式移交的补丁与证据。

## 方案文档与并行交付规范

- **场景锚定优先（防重复造轮子）**：新阶段立项前须先对照[成品场景与自研边界](../domains/product-scenarios.md)核验真实使用画面与自研/复用边界，再进入契约拆解。
- **规划落 `main`，实现走独立分支**：复杂或跨模块方案按[模板](proposals/TEMPLATE.md)写入 `proposals/`，为拆分出的可执行任务创建 GitHub Issue（标 `status:ready` 或 `status:blocked`），经 `docs/<主题>` PR 合入 `main`。执行者从 `main` 切 `task/<任务编号>` 实施（并行任务各用独立 `git worktree`）。
- **依赖与写域决定并行**：前置依赖已合入 `main` 且写域无冲突的任务可同时标为 `status:ready` 并行；否则保持 `status:blocked`，不得提前推进。
- **方案粒度**：写清目标与边界、适用版本（日期 + SHA 或工作区指纹）、依赖、写域、外部契约、越界停止条件与可观察验收例；不写死私有函数拆分，也不重复抄写现行 Spec 或架构说明。
- **共享文件收口**：单任务在 `task/<任务编号>` 直接建 PR；同批并行任务自检后可在集成分支合并、统一解决 `docs/architecture/knowledge-baseline.json` 冲突并跑联合门禁再建 PR。分批合入时，后合入者先 `git rebase main`，**刷新快照前必须复核本分支新增或修改的文档中是否存在已被上游合入改变的前置状态或接口描述**，再运行 `python scripts/check_knowledge.py record`（自动清理已合入 `main` 的过期 review 记录并刷新快照）。
- **三段式闭环（自动推 PR + 异步复审 + 人工终审）**：
  1. **执行者自动推 PR 停机**：边界已定任务在独立分支自动完成「实施与本地门禁 → 刷新快照（`check_knowledge.py record`）→ `commit` → 提交后校验（`check_knowledge.py check --require-git`、`check_doc_sync.py --base main`）→ `push` 远端同名分支 → 创建 PR（**PR 正文写明 `Closes #<Issue号>` 及唯一详细执行回执**，含契约对照、改动范围与实跑门禁证据；**不再向共享 `proposals/*.md` 文末追加回执**）」后停机。
  2. **远端 CI + 独立复审者 PR 异步把关（写回 PR 复审回执）**：代码、架构或跨模块 PR 由 CI 与独立复审者基于固定 commit SHA、PR diff、PR 执行回执与锁定契约核验；**复审完成后必须将复审回执（含复审结论、绑定的 commit SHA、契约/安全核验摘要与实跑门禁结果）通过 `gh pr review` 或 PR 评论写回远端 PR，不得仅停留在本地会话回复**。发现缺陷打回执行者在原分支重修重验，不代改业务代码自签；遇越界交开发者拍板。纯计划文档 PR（仅 `docs/plans/**` 与伴随快照）走 CI 快车道，不强制代码复审。
  3. **唯一人工终审红线、自动关单与合入后收尾**：严禁代理直接 `push main`、自行 `merge PR` 或自行关闭未合并任务的 Issue。开发者在 `CI 全绿 + 独立复审通过`（纯计划为 CI 通过）后合并 PR，由 GitHub 依据 `Closes #<Issue号>` 自动关单归档，不再手工搬运 `current.md` 与 `archive/completed-*.md`。PR 合入 `main` 或前置 Issue 正常关闭后，由 [Unlock downstream issues](../../.github/workflows/unlock-downstream-issues.yml) 自动扫描并解锁前置依赖已全部满足的 `status:blocked` 下游 Issue（切换为 `status:ready` 并附触发来源评论；未合入前不得提前解锁）；本地按需同步 `main` 并清理已合并任务的旧 `git worktree` 与本地分支。
- **结项沉淀**：专题全部任务合入 `main` 后，稳定对外契约沉淀至 `docs/specs/`，架构取舍记入 `docs/architecture/adr/`，结项方案文档移入 `archive/`。

## 任务边界与交付对照

按**一个可独立验收的结果**拆任务：包含两个可分别决定的行为则拆分；调用方无法观察结果则与相邻步骤合并。

| 时点 | 记录内容 |
| --- | --- |
| 开工 | 目标、所属职责、输入与预期输出、守住的行为与验收例，链接现行规范与架构并记适用版本；小改动一句话交代 |
| 实现中越界 | 说明原做法阻塞点及沿用/改变设计的代价；开发者拍板后在原约定旁记录选择、理由与新验收条件再继续 |
| 交付 | 保留开工约定，逐项列出实际结果、所属职责、改动位置与实跑证据；未对应中途决定的额外改动须移出 |

例：给已有 Agent 加字数统计工具，以「经配置加载后实际调用并返回预期字数」为一次验收；若增加失败自动重试，须另行决定重试范围与写入副作用。内部函数拆分由实现者决定，见[四项职责与实现](../architecture/task-runtime.md#职责与范围)。

## 状态与归档

| 状态 | 使用条件 |
| --- | --- |
| 待安排／待开始 | 未排期／已安排未实施，均不计为交付成果 |
| 进行中 | 正在实施，注明剩余步骤 |
| 阻塞／待验证 | 指明缺少的输入、依赖或验证证据，不只写「等待」 |
| 已完成 | 完成条件满足且附结果与版本依据；本地通过不等于已发布 |
| 取消／被替代 | 说明原因或替代计划，保留有价值结果 |

- 验收失败如实记录失败与后续处理，不改写原目标制造完成；写了测试、存在 CI 文件与实际跑过是不同状态。
- `current.md` 按四状态区块维护原行，不在文末追加冲突状态；合入 `main` 且签发完成后将完整版本与证据迁入 `archive/` 并更新索引，过程流水交 Git 历史。
- 归档须记日期与适用版本，旧卡片不直接作为当前指令；原始回执不覆盖，更正须补充依据并保留追溯。
- 计划状态与验收范围依赖内容审查，知识检查器不能自动判定任务是否真正完成。

[返回文档目录](../README.md)
