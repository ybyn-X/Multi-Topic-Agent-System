# Multi-Topic-Agent-System

项目从结构化知识管理开始搭建，具体业务主题与产品范围待补充。

- [AGENTS.md](AGENTS.md)：AI 阅读入口与知识导航。
- [知识生命周期](architecture/knowledge-lifecycle.md)：文档有效性、审核快照与迭代流程。
- [文档同步校验](architecture/documentation-sync.md)：变更影响检查及直接执行文档示例。
- [ADR 索引](architecture/adr/README.md)：架构决策及替代关系。
- [仓库与 CI 工作流](architecture/repository-workflow.md)：远端、提交方式及检查接入状态。

本地核验：

```powershell
python scripts/check_knowledge.py check
python scripts/check_doc_sync.py --base HEAD
python -m unittest discover -s tests -v
```
