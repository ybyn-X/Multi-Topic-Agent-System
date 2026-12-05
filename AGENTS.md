# 项目知识导航

## 当前状态

- 项目处于从 0 到 1 的初始化阶段，主题尚未提供。
- 已建立知识导航、ADR、文件快照、文档影响检查与可执行示例；业务内容待补充。
- 本地 Git 已关联指定 GitHub 远端；CI 配置及接入状态见[仓库与 CI 工作流](architecture/repository-workflow.md)。
- 本文件作为精简导航，保持在约 100 行以内，详细内容放入对应目录。

## 目录导航

| 知识类别 | 入口 | 内容范围 |
| --- | --- | --- |
| 整体架构设计 | [architecture/README.md](architecture/README.md) | 系统边界、模块关系、技术方案与架构决策 |
| 业务文档 | [domains/README.md](domains/README.md) | 业务背景、领域概念、业务流程与规则 |
| 执行计划 | [plans/README.md](plans/README.md) | 阶段目标、任务拆解、依赖与执行进度 |
| 产品规范 | [specs/README.md](specs/README.md) | 用户需求、功能行为、交互约定与验收标准 |

## 按需阅读

1. 先运行 `python scripts/check_knowledge.py check` 和 `python scripts/check_doc_sync.py --base HEAD`；后者默认检查未提交变化，提交间复核须指定父提交或 PR 基准。
2. 若失败，相关文档均视为待复核；先查当前代码、配置和测试，不引用其为当前事实。
3. 打开对应目录的 README，再按索引读取相关文档，无需一次加载全部文档。
4. 涉及决策时，检查 [ADR 索引](architecture/adr/README.md)及其替代链。
5. 只有 Accepted 且标记为 implemented、有当前实现证据的 ADR 才能描述现状。
6. Proposed、计划及未实现的规范仅描述意图；Superseded、Deprecated、Rejected 仅作历史参考。
7. 没有 Git 时检查仅证明工作区快照一致，不宣称已与某个代码版本绑定。

## 文档维护

- 新增文档放入对应目录，并更新该目录 README 的文档索引。
- 同一事实保留一处主要说明，其他文档通过链接引用。
- 未确认的信息标记为“待确认”，不将假设写成已确定事实。
- 需求、设计或计划发生变化时，同步更新相关文档及链接。
- 已接受 ADR 的决策正文冻结；改变决策时新增 ADR，维护双向替代关系。
- 修改完成后先核对实现和验收证据，再更新快照；禁止为消除报错直接刷新快照。
- 新代码/配置必须登记文档映射；无需改文档时提交绑定本次内容的复核说明，执行规则见[文档同步校验](architecture/documentation-sync.md)。
- 具体状态、核验命令和迭代流程见 [知识生命周期](architecture/knowledge-lifecycle.md)。

