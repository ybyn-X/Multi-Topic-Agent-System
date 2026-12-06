# 架构边界第一版验收

2026-12-06，Windows，项目虚拟环境 Python 3.12.6。验收对象为 `main` 的未提交工作区，Git 基准 `68ebac7dcdda5c78dce9d611657a350bbd1a8f08`。开工时 133 个文件的知识检查通过，开工快照文件的 SHA-256 为 `40ca11cb271a86500ee24ed566e4de85f871abd45f542eca44c21e1b8812a18f`。

| 开工约定 | 交付与核验 |
| --- | --- |
| 开发者能判断一次修改属于哪项职责，决定是否改变边界 | 运行架构给出四项职责的输入、输出和失败边界。计划保留开工范围、中途决定与交付对照。[运行架构](../../architecture/task-runtime.md) · [计划写法](../README.md#任务边界与交付对照) |
| pytest 能发现组装层反向依赖、绕过 Builder 和生产代码引用示例或测试 | 临时项目引入三类违规后，仓库扫描指出三个文件和行号。修正后同一检查通过。配置引用和 Builder 内部拆分方法均有合法用例。[结构测试](../../../tests/test_architecture_boundaries.py) |

最终全量复验命令为 `python -B -m pytest -q --junitxml=.pytest_cache/architecture-v1-results.xml`。退出码为 0，pytest 报告 **240 项通过，另有 4 个子测试通过，2 条 Pydantic 序列化警告**。JUnit 中有 240 个 testcase，0 失败、0 错误、0 跳过。核对了其中 8 个结构用例及实际执行的离线端到端用例 `test_two_offline_runs_and_mismatched_evidence`。[端到端测试](../../../tests/workflows/test_11_verify_workflows_end_to_end.py)

结构测试源码 SHA-256 为 `64d2338a4daa49eff64a5ad7504e89823f02725123766853fe66d5c0dd6bd718`。上述命令产生的本地 JUnit 文件 SHA-256 为 `72a1ae530179385d4ae274b8cf029c00b7f46fea622c4c880081f159bb4fab30`，缓存可被后续运行覆盖。此记录保留当次结果。变更相应源码、测试或依赖后，重新执行验收。

[返回归档索引](README.md)
