# ADR 架构决策索引

每个 ADR 记录一个决策。文件顶部的 `adr` JSON 代码块是状态的唯一来源；此索引仅导航，避免复制状态后再次过期。

| 编号 | 决策 |
| --- | --- |
| [ADR-0001](0001-knowledge-versioning.md) | 用 ADR 与审核快照管理知识有效性 |
| [ADR-0002](0002-github-knowledge-check.md) | 在 GitHub 提交与合并流程中检查知识快照 |
| [ADR-0003](0003-executable-documentation.md) | 用 Git 影响检查和可执行文档补充审核快照 |
| [ADR-0004](0004-workflow-migration.md) | 迁入工作流 V1 并将知识文档集中到 docs |
| [ADR-0005](0005-read-only-deployment.md) | 从只读 Git 版本安装程序，部署环境独立保存配置与数据 |
| [ADR-0006](0006-explicit-layer-dependencies.md) | 显式登记生产包归属和允许的跨层直接导入 |
| [ADR-0007](0007-documentation-ownership.md) | 职责拆分时验证接收文件独立触发对应规范 |
| [ADR-0008](0008-whitebox-step-engine.md) | 用唯一白盒 StepEngine 和纯数据 WorkSpec 替换 Agent 黑盒循环与代理层 |

新增时复制 [ADR 模板](template.md)，使用下一个四位编号，并更新本索引。

Accepted 不等于已实现。只有状态仍有效、`implementation` 为 implemented、有当前证据且快照检查通过时，才能用它描述当前实现。历史决策保留用于解释来龙去脉。

状态转换、替代关系和审核步骤见[知识生命周期](../knowledge-lifecycle.md)。

[返回架构索引](../README.md)
