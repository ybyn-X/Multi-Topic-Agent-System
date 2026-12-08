# 历史资料

本目录保留能解释设计背景、复现验证或追溯来源的资料。当前目标与待办见[当前计划](../current.md)；运行约定以[现行 Spec](../../specs/README.md)为准。

## 接入与验证依据

| 资料 | 日期与用途 |
| --- | --- |
| [2026-12 已完成任务归档](completed-2026-12.md) | 2026-12-07，归档 `REL-01`~`02`、`ENG-01`~`06`、`DEP-01`~`02`、`SRV-01`~`04`、`OBS-01`~`02`、`UI-01` 的完成版本与验收证据 |
| [阶段三执行方案（已废弃／被替代）](stage3-performance-resilience.md) | 2026-12-08 归档；原 `PERF-01`、`OPS-01`、`PERF-02`、`SEC-01` 因架构确立单人 V1 白盒步进底座与未来 C++ 无锁调度方向而整体取消，由阶段四替代 |
| [阶段二执行方案（已结项）](stage2-flow-observability.md) | 2026-12-08 结项归档；多主题实时观测面（`UI-01`、`OBS-01`、`OBS-02`、`UI-02` PR #25、`OBS-03` PR #27）均已合入 `main` |
| [阶段一执行方案（已结项）](stage1-service-upgrade.md) | 2026-12-07，生产服务层升级（`SRV-01` ~ `SRV-04`）的原始契约、写域与验收回执 |
| [架构边界第一版验收](architecture-boundaries-v1.md) | 2026-12-06，开工约定、违规样例、最终全量与端到端复验结果 |
| [接入验收说明](migration-v1.md) | 2026-12-05；复制范围、依赖约束由来、验证结果和当时的限制 |
| [原始验收回执](migration-validation.json) | 2026-12-05；实际命令、运行环境、依赖版本、输出及被测文件指纹 |
| [来源文件清单](migration-v1.json) | 2026-12-05；源提交、排除项及逐文件来源与目标 SHA-256 |

来源清单用于说明文件从哪里来，不要求后续开发保持不变。引用验收结果时比较被测文件指纹，并说明环境及验证范围；历史通过不能代替变化后的重新验证。原始 JSON 回执保持原样，新验证另行记录。

## 原工作流任务卡

以下 11 张卡片保留原文、旧路径、旧规范编号及复选框，反映当时的任务拆解。它们的未勾选项不表示当前工作尚未完成，开工指令也不自动生效。

| 关注的问题 | 历史卡片 |
| --- | --- |
| 提交、读取与接管 | [01 提交与读取](concurrent-agent-workflows/01-submit-and-read-task.md)、[02 接管但不续跑](concurrent-agent-workflows/02-recover-without-resume.md) |
| 任务隔离与节点关系 | [03 并发隔离](concurrent-agent-workflows/03-isolate-concurrent-sessions.md)、[04 产物绑定](concurrent-agent-workflows/04-bind-declared-outputs.md)、[05 条件汇合](concurrent-agent-workflows/05-join-selected-branches.md) |
| 资源与证据 | [06 I/O 过载](concurrent-agent-workflows/06-handle-io-overload.md)、[07 CPU 隔离](concurrent-agent-workflows/07-isolate-cpu-work.md)、[08 双视图证据](concurrent-agent-workflows/08-compare-program-model-views.md) |
| 失败、评估与完整验收 | [09 节点失败](concurrent-agent-workflows/09-contain-node-failures.md)、[10 终点评估](concurrent-agent-workflows/10-record-terminal-evaluation.md)、[11 端到端验收](concurrent-agent-workflows/11-verify-workflows-end-to-end.md) |

外部开发日志、graph 归档、恢复备份和旧 SPEC 未在本目录完整收录；需要追溯时核实来源，不能假定旧编号直接对应当前 Spec 条款。

[返回计划索引](../README.md)
