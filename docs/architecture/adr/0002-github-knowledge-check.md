# ADR-0002：在 GitHub 提交与合并流程中检查知识快照

```adr
{
  "id": "ADR-0002",
  "date": "2026-12-05",
  "status": "Accepted",
  "implementation": "planned",
  "supersedes": [],
  "superseded_by": null,
  "evidence": [
    ".github/workflows/knowledge-check.yml",
    "docs/architecture/repository-workflow.md"
  ]
}
```

## 背景与问题

ADR-0001 建立了本地知识审核机制。用户已确定 GitHub 远端，需要把文档、实现和审核证据放入同一版本历史，并在协作入口执行检查。

## 决策

1. 使用指定的 `ybyn-X/Multi-Topic-Agent-System` 仓库，保留其现有历史，以 main 为默认分支。
2. 用 GitHub Actions 在 push、pull_request 和手动触发时执行严格快照检查及检查器测试。
3. 工作流只检查，不更新快照；审核责任保留在开发阶段。
4. 首次运行成功后，将固定任务 `Knowledge integrity` 设为 main 的必需检查，并通过 PR 合并。

## 备选方案与取舍

仅靠本地检查容易漏执行；引入 GitHub Actions 能让每次远端变更产生独立检查结果。工作流配置与分支保护需要分别完成，CI 成功本身不等于已启用强制合并拦截。

## 影响与验收方式

该决策补充 ADR-0001，不替代其知识审核规则。完整实施需确认提交已发布、GitHub Actions 实际通过、main 的必需检查规则已生效；完成前保持 planned，并在仓库工作流文档中记录进度。

