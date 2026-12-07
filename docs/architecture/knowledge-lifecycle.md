# 知识生命周期与代码同步

## 当前适用范围

机制覆盖 Agent 与工作流运行代码、配置、提示词、测试和 docs 下的开发知识。当前验证范围与远端接入进度见[当前计划](../plans/current.md)，来源及首次验收见[接入验收归档](../plans/archive/migration-v1.md)，开发和 CI 操作规则见[仓库工作流](repository-workflow.md)。

ADR 解释为什么做出决策，代码、配置和实际运行结果说明当前实现。Accepted 表示决策被采纳，不自动表示已经实现。日期较新也不自动表示内容有效。

## 如何判断能否引用

1. 运行文件快照检查。失败意味着审核基线已经失效，需要先查看变化、核对代码和文档。
2. 对 ADR 检查状态；被替代的 ADR 沿 `superseded_by` 找到后继决策。
3. 对 Accepted 决策检查 `implementation` 和 `evidence`；planned 仍属未来方案。
4. 对业务文档和产品规范，检查相关实现及验收证据。计划、假设与设计目标不能当作现状。
5. 有冲突时明确报告差异：实现现状以当前代码和运行证据为依据，目标行为以确认过的需求为依据；不为迁就代码而悄悄更改需求。

检查通过只表示“文件与上次审核的内容一致，且 ADR 结构关系合法”。它不能证明审核本身正确，也不能证明外部服务、数据库或运行环境未变；这些内容仍需注明来源和实际核验结果。

另行运行[文档同步校验](documentation-sync.md)，检查 Git 变更是否处理了相关文档，以及文档示例是否符合真实 CLI 行为。单纯刷新本文件描述的快照不能替代这两项检查。

## ADR 生命周期

| 状态 | 含义 | 允许的后续状态 |
| --- | --- | --- |
| Proposed | 尚未接受的提案，可修改正文 | Accepted、Rejected |
| Accepted | 已接受的决策，正文冻结 | Superseded、Deprecated |
| Superseded | 被新 ADR 替代，必须指明后继 | 保持历史状态 |
| Deprecated | 已退出使用，没有后继决策 | 保持历史状态 |
| Rejected | 已否决的提案 | 保持历史状态 |

同一状态可保留。已接受和终结状态的正文、编号、日期及 `supersedes` 不再改写；状态、后继关系、实施状态及证据可按事实维护。新方案用新 ADR 表达，不覆盖旧决策。

新 ADR 接受并替代旧 ADR 时，新文件的 `supersedes` 列出旧编号，旧文件改为 Superseded 并填写 `superseded_by`。检查器拒绝缺失目标、单向替代和循环替代。Proposed 可提出替代目标，但接受前不改变旧决策。

目录迁移仅允许 `architecture/adr/<原文件名>` 单向搬到 `docs/architecture/adr/<原文件名>`，保持正文指纹、编号和日期不变；不允许借迁移改名或改写。证据路径可以随实际文件位置更新。Git 历史校验同时识别迁移前后的快照位置。

## 文件快照

[核验脚本](../../scripts/check_knowledge.py)只使用 Python 3.10+ 标准库。[审核快照](knowledge-baseline.json)记录文件路径、SHA-256、审核说明、时间以及审核时可获取的 Git HEAD。

- 有 Git 时，扫描仓库内受跟踪文件和未忽略的新文件；受跟踪文件即使后来加入忽略规则也会被检查。
- 无 Git 时，扫描整个项目，跳过 `.git`、`__pycache__`、`.venv`、`venv`、`node_modules` 目录。业务开发前应建立 Git 仓库，用版本化的忽略规则明确排除生成物。
- 快照自身不参与哈希，避免自引用。符号链接不在当前支持范围，遇到即报错。
- 文件新增、删除、移动、内容变化都会使旧快照失效，包括新增代码目录；当前采用全项目复核，避免未建立依赖映射时漏掉受影响文档。
- 文本按原始字节计算；换行变化也需要复核。项目的 `.gitattributes` 统一文本换行，避免跨平台检出产生无意义漂移。

## 每次迭代的操作顺序

1. 开始时执行 `python scripts/check_knowledge.py check`，知道当前基线是否可信。
2. 修改代码时同时检查业务文档、产品规范、执行计划；涉及架构决策变化时新增 ADR。
3. 跑与变化有关的验收，以及 `python scripts/check_doc_sync.py --base HEAD`；核对文档里的路径、行为和示例，将证据写入相关文档或 ADR。已提交变更应选择父提交或 PR 基准。
4. 运行下列命令记录已经完成的审核。`--note` 应写明本次核对了什么及其结果，不能仅写“更新快照”。若仓库存在 `main` / `origin/main` 分支，`record` 会自动清理 [复核记录](documentation-reviews.json) 中 `base` 已严格早于当前分支 `main` 水位的过期条目，并在清理后计算快照哈希。

```powershell
python scripts/check_knowledge.py record --note "填写本次实际核对的内容与验收结果"
python scripts/check_knowledge.py check
```

5. 在同一次提交中包含实现、相关文档、ADR 和审核快照。快照中的 Git HEAD 只是审核开始时的上下文；与提交内容的绑定由文件哈希和同提交保存实现，避免要求文件包含它自身所在提交的 SHA。
6. Git 和 CI 就绪后，在干净检出中运行强制检查，并将其设为合并所需检查；CI 禁止执行 `record` 自动认可变化。

```powershell
python scripts/check_knowledge.py check --require-git
```

`--require-git` 同时要求项目本身是 Git 根目录、工作区干净且快照已提交。普通 `check` 可用于审核中的工作区；无 Git 时只输出工作区级别结果。仓库已准备上述 CI 命令；必须在 GitHub 实际运行并设为必需检查后，才能称为平台级合并拦截。

## 验证机制自身

```powershell
python -m unittest tests.test_check_knowledge tests.test_doc_sync -v
```

用临时项目验证文件漂移、ADR 替代关系与冻结正文等失败场景，不修改真实业务文件。

[返回架构索引](README.md)
