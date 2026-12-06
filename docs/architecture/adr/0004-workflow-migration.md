# ADR-0004：迁入工作流 V1 并将知识文档集中到 docs

```adr
{
  "id": "ADR-0004",
  "date": "2026-12-05",
  "status": "Accepted",
  "implementation": "implemented",
  "supersedes": [],
  "superseded_by": null,
  "evidence": [
    "docs/plans/archive/migration-v1.md",
    "docs/plans/archive/migration-v1.json",
    "docs/architecture/documentation-map.json",
    "scripts/check_knowledge.py",
    "scripts/check_doc_sync.py",
    "tests/test_check_knowledge.py",
    "tests/test_doc_sync.py",
    "docs/plans/archive/migration-validation.json"
  ]
}
```

## 背景与问题

知识治理仓库与已收敛的 Agent 工作流此前分开。用户要求先复制一版工作流进入本仓库，不复制源 Git，并将知识文档集中到 docs。

## 决策

1. 保留本仓库的 Git 与远端。复制工作流代码、配置、示例、测试与 CI，保留原 Python 导入路径，不修改源项目；文本换行统一为本仓库的 LF。
2. 根目录只保留 README 与 AGENTS 作为开发文档入口。四类知识目录放入 docs；运行时 SOUL 和 SKILL 保留在组件目录。
3. 源任务卡归档为历史资料，当前执行记录单独维护，不将旧任务指令重新激活。
4. 文档映射覆盖迁入的实现与配置。知识检查 CI 与原跨平台运行测试 CI 并存，不降低端到端门禁；安装时使用从原已验收环境提取的依赖约束，避免间接依赖升级改变行为。
5. 旧 ADR 正文、编号、日期和替代关系不变；允许原文件名从 architecture/adr 单向迁入 docs/architecture/adr，并更新证据路径。历史映射与快照读取兼容旧位置，其他改名和正文修改仍被拒绝。

## 影响与验收方式

本决策补充前三项治理决策。复制阶段保留源文件 SHA-256，核对运行代码与原测试除了换行以外的内容一致性；在目标目录运行完整测试、离线端到端示例、知识和文档检查。验证路径迁移不会绕过 ADR 正文保护和旧映射。

迁移不会自动启用远端合并保护，也不会加入工作流自动恢复、业务能力或架构 Lint。实际完成范围与结果写入执行记录。
