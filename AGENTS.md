# 项目开发指南

本项目是 Python Agent 组装与并发工作流运行库，核心要求是可观测性、并发隔离与组件可扩展性。`agent_factory/` 按配置组装模型、工具、中间件和技能并经 LangChain `create_agent` 创建 Agent；`workflow_runtime/` 负责节点调度、资源限额、状态持久化和执行证据。

## 新会话接手

1. 运行 `gh issue list --state open`（或访问[任务看板入口](docs/plans/current.md)）定位活跃任务 Issue（前置依赖、标签、方案链接）；未建 Issue 但收到明确新需求时直接建 Issue 或按需求开工。
2. 用 `git status --short --branch`、`git log -3 --oneline` 核对工作区。认领 `status:ready` Issue 从 `main` 切 `task/<任务编号>`（并行用独立 `git worktree`），按链接的 `proposals/` 契约、越界条件与门禁交付；不推进 `status:blocked` 项；多候选未指定时按依赖确认分工或问用户。
3. 边界已定的任务在独立分支（`task/<任务编号>` 或 `docs/<主题>`）自动走完「实施与门禁 → 刷新快照 → `commit` → 提交后校验 → `push` → 建 PR（正文写 `Closes #<Issue号>` 与完整执行回执）」后停机，不再停在本地未提交状态反复请示，也不在 Git 中手工维护动态进度表。
4. **红线**：严禁直接 `push main`、自行合并 PR 或自行关闭未合并任务的 Issue。三段式闭环与 PR 复审规则见[方案文档与并行交付规范](docs/plans/README.md#方案文档与并行交付规范)。

## 阅读入口

| 要做什么 | 阅读入口 |
| --- | --- |
| 安装、运行示例 | [项目 README](README.md) |
| 确认成品目标场景与不造轮子边界 | [成品场景与自研边界](docs/domains/product-scenarios.md) |
| 理解任务、主题、节点和产物 | [领域说明](docs/domains/README.md) |
| 了解调用链和模块职责 | [架构说明](docs/architecture/README.md) |
| 确认输入输出、行为边界和验收要求 | [产品规范](docs/specs/README.md) |
| 查询设计决定及原因 | [ADR 索引](docs/architecture/adr/README.md) |
| 查看当前任务、阻塞和验证结果 | [当前进度表](docs/plans/current.md) |
| 了解 CI 与提交要求 | [仓库工作流](docs/architecture/repository-workflow.md) |

## 开发约束

- 新需求或新阶段立项先对照[成品场景与自研边界](docs/domains/product-scenarios.md)核验真实使用画面与自研/复用红线，不重复自建外部成熟 Harness 能力。
- 本项目为单人自用、无外部历史调用方兼容包袱：已明确废弃或被新架构替代的旧实现、代理壳与旧测试直接移除或迁移重写，严禁保留新旧双轨死代码。
- 单任务交付一个可独立验收的结果；复杂任务开工按[任务边界与交付对照](docs/plans/README.md#任务边界与交付对照)写明职责、输入输出与验收例，引用[运行架构](docs/architecture/task-runtime.md#职责与范围)。
- 已定边界内自主实现；需新增职责、改变依赖方向或行为承诺时，先给选项与影响由开发者拍板，交付时对照原约定与验证结果。
- Agent 组装统一经 `AgentFactory`（当前 `main` 经 `LangChainBuilder`；按阶段四 `V1-01` 彻底替换为唯一白盒 `StepEngine`，移除 `LangChainBuilder` 与 `create_agent`，不留双轨兼容层）；工作流复用工厂，组装层不反向依赖工作流层。
- 新增顶层生产包或根模块须在[分层清单](docs/architecture/import-layers.toml)登记；新增跨层导入方向先请开发者决定再更新清单与架构说明。
- 保持节点输入输出显式、任务状态隔离、资源限额与事件关联，见[任务执行规范](docs/specs/task-execution.md)。
- `config/` 的 `SOUL.md`、`skills/` 的 `SKILL.md` 变更按实现变更处理；依赖通过项目虚拟环境与 `constraints.txt` 安装，升级须重验运行契约。

## 验证与文档同步

1. 开工运行 `python scripts/check_knowledge.py check` 与 `python scripts/check_doc_sync.py --base HEAD`（提交间核验改用父提交或 PR 基准）；失败先核差异，通过仍须核对文档语义。
2. 修改实现按[文档映射](docs/architecture/documentation-map.json)复核。拆分或移动职责须维护接收文件归属，并用 `python scripts/check_doc_sync.py --source <新路径> --expect-doc <承接的规范>` 逐项验收（共享目录仅命中通用规则会报错）；说明仍准时提供绑定本次内容的复核理由，详见[职责拆分与移交](docs/architecture/documentation-sync.md#职责拆分与移交)。
3. 代码、配置、提示词、技能或依赖变更运行 `python -m pytest -q` 并实跑端到端门禁；纯文档检查链接、事实与知识一致；可执行示例变化须验证实际输出。
4. 审核验证后按[知识生命周期](docs/architecture/knowledge-lifecycle.md)记录并检查快照，与实现、文档、证据一同提交；禁止仅为消错刷新快照。

## 文档质量

- 现行文档直答用途、行为、约束与验证；`AGENTS.md` 保持精简，细节放 `docs/`；历史细节入 ADR 或归档按需引用。
- 同一事实单一主源，其余链接引用；新增文档同步更新索引。
- 区分需求目标、当前实现与验证结果，冲突记录差异、未核实标待确认；历史任务卡仅作参考，不自动成为当前指令。
- ADR `Accepted` 表示决策已接受且正文冻结，描述现状仍须看 `implementation` 与证据；改变决定须新增 ADR 并维护替代关系。
