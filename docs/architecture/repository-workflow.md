# 仓库与 CI 工作流

## 仓库与迁移

- 本仓库远端沿用 [ybyn-X/Multi-Topic-Agent-System](https://github.com/ybyn-X/Multi-Topic-Agent-System)，保留已有 Git 历史。
- Agent 工作流从相邻仓库的 `6b32d1dbb7a0257c8c1c8751b172c17d868706c5` 复制；不导入其 .git 或改变源仓库。
- 源码和原测试保持路径；知识文档集中于 docs。来源指纹与首次验证见[接入验收归档](../plans/archive/migration-v1.md)。

## 当前发布状态

发布进度、待验证事项及已有证据统一维护在[当前计划](../plans/current.md)。本地存在工作流配置不代表目标仓库已执行成功或启用必需检查；源仓库的历史成功记录不能替代目标仓库的新验收。

## 两类自动检查

运行测试 CI 核对每个操作系统的 JUnit 结果，要求生产源码的架构扫描和离线端到端验收都实际执行。新增生产包未归层、跨层导入未经许可或架构扫描被跳过时，作业失败。[分层规则](task-runtime.md#验证与依据)

| 工作流 | 检查范围 |
| --- | --- |
| [Knowledge synchronization](../../.github/workflows/knowledge-check.yml) | 每次 push／PR 均执行：干净提交快照、ADR 历史、Git 文档影响和 CLI 示例，以及两个知识检查器测试模块 |
| [Runtime contract tests](../../.github/workflows/test.yml) | Python 3.12 + Node 22，先由 `changes` 路径判断 job 检查改动范围：当提交仅改动 `docs/plans/**` 与伴随刷新的 `docs/architecture/knowledge-baseline.json` 时，Ubuntu 与 Windows 矩阵作业直接跳过耗时的安装与全量测试并回报成功（兼顾快车道与 GitHub 分支保护的必需状态检查）；只要包含任何代码、配置、非计划文档、工作流改动或 `workflow_dispatch` 手动触发，仍执行完整 pytest、[源码边界检查](task-runtime.md#验证与依据)、离线端到端门禁与只读安装重启验收。另设条件化 `frontend` job：仅当改动触及 `frontend/**`、`.github/workflows/test.yml` 或 `workflow_dispatch` 时执行 `frontend/` 无 `.py` 检查、`npm ci`、`typecheck`、`test` 与 `build`，其余提交跳过并回报成功 |
| [Unlock downstream issues](../../.github/workflows/unlock-downstream-issues.yml) | 仅授予 `issues: write` 最小权限。在 PR 合入 `main`、Issue 正常关闭（不含 `not_planned`）或 `workflow_dispatch` 手动触发时，扫描 `open` 且带 `status:blocked` 标签的 Issue，解析正文 `前置依赖：`／`Depends on:` 行的 `#<编号>` 引用；仅当声明了显式前置依赖且全部已完成关闭时，自动将标签切换为 `status:ready` 并附触发来源评论（未声明显式依赖的阻塞项保持不动） |

知识检查只依赖 Python 标准库和 Git；使用 `python -m unittest tests.test_check_knowledge tests.test_doc_sync -v`，避免通过 unittest 发现运行库测试而隐式要求未安装的运行依赖。运行测试安装 pyproject 中声明的依赖和 pytest，也会执行知识检查器测试。

运行测试 CI 另设 `pi` 矩阵作业（Ubuntu、Windows + Node 22）：改动涉及 `integrations/pi/**`、`task_service/**`、运行测试工作流或手动触发时，检查桥接目录不含 `.py` 文件，并执行 `npm ci`、扩展类型检查和协议/真实 pi 加载器测试。宿主版本由扩展的 peer dependency 与 lockfile 固定，服务的历史输入、工作区绑定和全景流仍由 Python 全量集成测试验收。

安装统一使用根目录 [constraints.txt](../../constraints.txt)，固定从原已验收环境提取的运行与测试依赖版本。白盒 Agent 使用 langchain-core 的模型、消息和工具接口，工作流 DAG 继续使用 LangGraph；不再依赖 langchain 聚合包的 Agent 循环。历史发行回放用 `packaging` 解析生产依赖声明，其版本也由同一约束文件固定。固定底层依赖版本仍影响消息 ID、工具参数和缓存行为。删除依赖后应从当前分支重新安装生产扩展，升级约束文件须重新运行契约与端到端验证。

内嵌终端的生产扩展在 Windows 安装固定 `pywinpty==3.0.2`，POSIX 使用标准库 PTY；前端增加固定版本的 `@xterm/xterm` 与 `@xterm/addon-fit`。Python wheel 同时交付 `integrations/pi` 的两个 TypeScript 文件及包元数据，安装到虚拟环境的 `share/session-agent-runtime/integrations/pi/`。后端终端测试以真实平台 PTY 运行离线回显子进程，核验票据、尺寸与回收，无需 CI 安装全局 pi 或调用模型；使用真实 pi 的准备条件见[部署规范](../specs/deployment.md#deploy-008-内嵌-pi-终端)。

## 本地开发顺序

维护者执行完整测试前安装生产扩展，即 `python -m pip install -c constraints.txt ".[production]" "pytest>=8,<10"`。部署测试从安装后的包启动两个先后运行的宿主进程，使用本机模型接口替身验证真实工具结果。修改服务源码后须先重新安装项目。部署者按[部署指南](../specs/deployment.md)从指定提交安装独立副本。

Ubuntu CI 另将当前提交检出到独立目录并移除写权限，实际运行安装器，在新发布目录核对提交号，并从新安装的 Python 执行同一套任务重启验收。

1. 修改实现，按影响更新说明或提交有依据的复核记录。
2. 运行 `python -m pytest -q` 和 `python scripts/check_doc_sync.py --base HEAD`；用真正的任务示例检查相关行为。
3. 完成语义审核后运行 `python scripts/check_knowledge.py record --note "本次核对的内容及实际结果"`，再执行普通 check。
4. 实现、文档、证据和快照一同提交。提交后在干净工作区执行 `check --require-git`，文档影响基准使用父提交或 PR base，不能继续用 HEAD 检查刚完成的提交。

CI 用 PR base SHA 或 push before SHA 比较；当 push before SHA 为空、全零或在 `rebase` 强推后不可达，以及手动触发时，自动回退比较父提交（`HEAD^` / `HEAD~1`），首次推送无父提交时检查全部文件并运行完整测试。CI 只检查，不刷新快照、不生成批准记录。工作流、映射和检查器自身的变化也需要审查。

发布后需要实际运行成功，再配置 PR 合并与必需状态检查，才形成平台级合并拦截；完成状态应附对应提交的运行与配置证据。

[返回架构索引](README.md)
