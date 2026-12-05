# 仓库与 CI 工作流

## 仓库信息

- 远端：[ybyn-X/Multi-Topic-Agent-System](https://github.com/ybyn-X/Multi-Topic-Agent-System)。
- Git URL：`https://github.com/ybyn-X/Multi-Topic-Agent-System.git`。
- 可见性：公开；默认分支：`main`；本地远端名：`origin`。
- 接入时保留远端初始提交 `f394913954bb6a5f9e38e4df1e52fe20102b5613`，其中原有 README 标题继续保留。

## 接入状态

| 项目 | 状态 |
| --- | --- |
| 本地 Git 与 origin | 已配置，本地 main 跟踪 origin/main |
| 知识管理文件与审核快照 | 在同一提交中维护 |
| GitHub Actions 配置 | 已准备，见[工作流文件](../.github/workflows/knowledge-check.yml) |
| 本次配置的远端发布与运行 | 待推送、等待实际运行结果 |
| main 的必需状态检查 | 待配置；接入时远端 main 尚未开启保护 |

## 自动检查

工作流 `Knowledge synchronization` 在 push、pull_request 和手动触发时执行。任务名固定为 `Knowledge integrity`，只读检出当前修订，使用 Python 3.12：

1. 执行 `python scripts/check_knowledge.py check --require-git`，检查提交文件与审核快照、ADR 状态及历史约束。
2. 执行 `python -m unittest discover -s tests -v`，验证检查器的成功与失败路径。

工作流只申请 `contents: read` 权限，不生成或自动刷新审核快照。当前检查以提交内的审核快照为依据，不能代替语义审核，也不能防止人为同时篡改校验器和快照；这些变更仍需审查。

## 提交与合并

修改前检查当前快照；完成实现与文档审核后，按[知识生命周期](knowledge-lifecycle.md)记录实际验收结果并刷新快照。实现、说明、ADR 和快照必须一并提交。

完成提交后运行严格检查，确保工作区干净。推送后以 GitHub Actions 的真实运行结果判断远端检查是否通过，不以“已有工作流文件”代替成功记录。

首次远端检查成功后，应为 main 配置分支保护或规则集，要求通过 PR 合并，并要求 `Knowledge integrity` 成功，才形成强制合并门禁。仅运行 CI 不会自动阻止拥有直接推送权限的人绕过检查。

[返回架构索引](README.md)
