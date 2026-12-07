# 项目开发指南

本项目是 Python Agent 组装与并发工作流运行库，核心要求是可观测性、并发隔离和组件可扩展性。

`agent_factory/` 按配置组装模型、工具、中间件和技能，通过 LangChain `create_agent` 创建 Agent；`workflow_runtime/` 负责节点调度、资源限额、状态持久化和执行证据。

## 新会话从这里接手

1. 先看 `main` 上的[当前进度表](docs/plans/current.md)。按任务编号、状态或职责找到对应行，读取前置依赖、目标分支、最近证据和下一步。未找到时表示该职责尚无登记任务；收到明确的新需求时可直接登记开工。
2. 用 `git status --short --branch`、`git log -3 --oneline` 对照表中的工作区，再核对该行涉及的改动和证据。发现记录比工作区旧，先恢复实际进度。认领 `待开始` 任务时从 `main` 切出对应独立分支 `task/<任务编号>`（并行实施使用独立工作树）；若该行链接了 `docs/plans/proposals/` 方案，须按方案契约、越界停止条件和交付门禁独立交付该项，不得擅自推进前置依赖未满足的 `待安排` 任务。存在多个候选任务且未指定编号时，按任务依赖和范围确认分工或向用户确认。
3. 每完成一个可验证步骤、启动耗时验证、遇到阻塞或准备交接，就更新该任务原行。在办任务注明执行会话或工作树，交接写明下一位可执行的第一步。边界已定的规划与开发任务均须在独立分支（`task/<任务编号>` 或 `docs/<主题>`）上自动完成「实施与本地门禁 → 更新进度为 `待验证` 并记录知识快照 → commit → 提交后校验（`check_knowledge --require-git` 与 `check_doc_sync --base main`）→ push 独立分支 → 自动创建 PR（附门禁证据）」后停机，不再停在本地未提交状态反复请示；严禁直接 `push main`、自行合并 PR 或自行签发 `已完成`。具体分工与 PR 复审闭环见[方案文档与并行交付规范](docs/plans/README.md#方案文档与并行交付规范)。

## 阅读入口

按任务选择入口，再沿链接核对实现和测试。

| 要做什么 | 阅读入口 |
| --- | --- |
| 安装、运行示例 | [项目 README](README.md) |
| 理解任务、主题、节点和产物 | [领域说明](docs/domains/README.md) |
| 了解调用链和模块职责 | [架构说明](docs/architecture/README.md) |
| 确认输入输出、行为边界和验收要求 | [产品规范](docs/specs/README.md) |
| 查询设计决定及原因 | [ADR 索引](docs/architecture/adr/README.md) |
| 查看当前任务、阻塞和验证结果 | [当前进度表](docs/plans/current.md) |
| 了解 CI 与提交要求 | [仓库工作流](docs/architecture/repository-workflow.md) |

## 开发约束

- 一个开发任务交付一个可独立验收的结果。复杂任务开工时按[任务边界与交付对照](docs/plans/README.md#任务边界与交付对照)写明所属职责、输入输出和验收例，引用[运行架构](docs/architecture/task-runtime.md#职责与范围)。
- 在已定边界内自主实现。发现需要新增职责、改变依赖方向或行为承诺时，先给开发者具体选项及影响，获得决定后再实施该部分。交付时用原约定对照实际改动和验证结果。
- Agent 组装统一通过 AgentFactory 和 LangChainBuilder；工作流复用工厂，组装层不反向依赖工作流层。
- 新增顶层生产包或根模块时，在[分层清单](docs/architecture/import-layers.toml)登记归属。同层扩展继承现有规则；需要新的跨层导入方向时，先请开发者决定，再更新清单和架构说明。
- 保持节点输入输出显式、任务状态隔离、资源限额和事件关联，具体承诺见[任务执行规范](docs/specs/task-execution.md)。
- `config/` 中的 SOUL.md、`skills/` 中的 SKILL.md 会影响运行行为，修改时按实现变更处理。
- 使用项目虚拟环境和 `constraints.txt` 安装依赖。依赖升级需要重新验证运行契约。

## 验证与文档同步

1. 开始时运行以下检查，确认审核基线及未提交变化。失败后先核对差异，将受影响文档视为待复核。

   ```text
   python scripts/check_knowledge.py check
   python scripts/check_doc_sync.py --base HEAD
   ```

   `--base HEAD` 用于未提交工作；提交间核验使用父提交或 PR 基准。检查通过仍需核对文档含义与实际行为。
2. 修改实现时按[文档映射](docs/architecture/documentation-map.json)复核说明。拆分、移动职责的人负责在本次变更中维护接收文件的归属。查原文件承载的规范，再用 `python scripts/check_doc_sync.py --source <新路径> --expect-doc <承接的规范>` 逐项验收。共享目录仅命中通用复核规则时会报错。说明仍准确时，提供绑定本次内容的复核理由。[命令与示例](docs/architecture/documentation-sync.md#职责拆分与移交)
3. 代码、配置、提示词、技能或依赖变更后运行 `python -m pytest -q`；端到端门禁必须实际执行。纯文档修改检查链接、事实依据及知识一致性；可执行示例的变化还需验证实际输出。
4. 完成内容审核和验证后，按[知识生命周期](docs/architecture/knowledge-lifecycle.md)记录审核并检查快照。实现、说明、证据和快照一起提交，禁止仅为消除报错而刷新快照。

## 文档质量

- 现行文档先回答读者的问题，写清用途、行为、约束和验证方法；AGENTS.md 保持精简，详细说明放入 `docs/`。
- 历史信息只在解释当前设计理由、兼容限制或复现条件时保留。详细过程放在决策记录或计划归档中，由现行文档按需引用。
- 同一事实保留一处主要说明，其他位置链接引用；新增文档更新相应索引。
- 区分需求目标、当前实现和验证结果；冲突时记录差异，未核实的信息标记为待确认。
- ADR 的 Accepted 表示决定已接受；描述现状还需 implemented 和当前实现证据。已接受正文冻结，改变决定时新增 ADR 并维护替代关系。
- 执行计划记录待办、阻塞、适用版本和验证结果；历史任务卡作为参考，不自动成为当前指令。
