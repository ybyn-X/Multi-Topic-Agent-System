# 文档与实现的程序性校验

## 当前范围

代码与文档映射已覆盖 Agent 组装、组件、工作流运行层、示例、配置和工程检查。可执行文档当前仍验证知识检查 CLI；工作流行为由映射关联的契约测试与端到端门禁验证。实现为[文档同步检查器](../../scripts/check_doc_sync.py)，回归场景见[测试文件](../../tests/test_doc_sync.py)。

当前有三种不同证据：文件快照说明审核后内容是否变化；Git 影响检查说明相关文档是否在本次变更中处理；可执行文档说明指定示例是否符合实际程序行为。它们都不能证明任意说明文字的语义正确。

## 变更影响检查

[依赖映射](documentation-map.json)将代码、测试和配置路径关联到需要复核的文档。检查器直接对比可信 Git 基准与当前工作区，包含已暂存、未暂存及未忽略的新文件，不以可刷新的知识快照作为差异来源。

- 每个实现、测试或配置文件至少命中一条规则的 `sources`，由这些规则确定职责归属。可选的 `also_review` 给匹配路径追加通用复核文档。来源模式使用大小写敏感的 `fnmatch` 匹配，`*` 可匹配路径分隔符。版本 2 映射里的确切来源路径必须存在。比较历史提交时继续读取版本 1 映射。
- 将 `docs/` 下的 Markdown、根 README 和 AGENTS 视为文档；旧四类根目录仅为比较迁移前的 Git 版本而兼容。config/SOUL.md、skills/SKILL.md 等运行文本仍按来源文件检查。
- 对本次变更同时使用基准版本和当前版本的映射。删除或改名时复核旧路径触发的说明。只改映射就使现有文件增减关联规则或文档时，受影响的新旧说明也要复核，复核指纹包含本次映射内容。
- 受影响规则关联的每份文档都应相对基准发生变化；否则需要一条与本次源文件内容绑定的复核说明。
- 快照文件及复核说明文件自身不作为来源，避免自引用；映射文件本身也受检查，改映射需要复核本文。
- 同时对比 Git 基准中的 ADR 快照，避免同时改写旧 ADR 和当前快照后绕过历史保护。读取历史映射和快照时先找 docs/architecture，再兼容迁移前的 architecture 路径；移动文件不能丢失旧规则。

未提交工作默认与 HEAD 比较：

```powershell
python scripts/check_doc_sync.py --base HEAD
```

提交后应与该提交的父版本或 PR 基准比较，例如 `--base HEAD^`。默认 HEAD 用于开发中的工作区，不能代替 CI 的提交间检查。

## 职责拆分与移交

拆出文件时，先查原文件有哪些职责和规范，再按新文件实际接手的行为选择归属。以从调度器拆出排队判断为例，可先运行第一条命令。第二条用于新文件已创建后的验收，示例路径表示假设的拆分。

```powershell
python scripts/check_doc_sync.py --source workflow_runtime/dispatch.py
python scripts/check_doc_sync.py --source workflow_runtime/quota_policy.py --expect-doc docs/specs/resource-limits.md
```

单文件查询读取当前映射，输出该路径的归属规则、全部命中规则和文档。每项承接的规范都可用一个 `--expect-doc` 断言。缺文件、缺归属或缺任一预期文档，命令返回 1。即使旧文件和规范在本次提交里也改过，单文件验收仍然只看接收路径。决定新文件承接哪些行为时，以任务约定、原条款和验收测试为依据。

| 新文件的位置或用途 | 当次改动怎样处理 |
| --- | --- |
| 规则已明确归属的目录 | 例如 `deploy/` 的新文件自动关联部署规范。在 `workflow_runtime/resources/`、`workflow_runtime/events/` 或 `tests/workflows/` 下同名的专项子目录中，新增文件自动关联对应专项与运行层通用文档。 |
| 运行库或工作流测试的共享目录 | 只命中 `workflow-runtime.also_review` 会阻止检查通过。把新路径加入承接职责的 `sources`。排队判断属于 `workflow-resources`，需复核资源规范。只承担通用运行职责的文件可明确登记在 `workflow-runtime.sources`。 |
| 一个文件承接多项职责 | 登记每项职责。`workflow_runtime/protection.py` 既执行预算限制，又生成累计用量证据，因此单文件查询须同时列出资源限制和事件查询规范。 |
| 文件移动或退出 | 清理已消失的确切路径，核对旧规范及实现引用。承接路径继续承担的行为用同一条单文件命令验收。 |

日常 CI 会独立检查全部来源文件的归属。单文件命令用于验证任务中约定的具体文档集合。持续依赖的路径约定可写进[单文件归属回归](../../tests/test_doc_sync.py)，现有用例在 CI 中单独核对调度器和运行器应触发的规范。职责归类是否符合业务含义仍由实现者和评审者核对。[决策依据](adr/0007-documentation-ownership.md)

## 无需修改说明文字的变更

纯重构可能不影响文档。此时不要为了通过检查修改一个标点，而应实际复核后写明原因：

```powershell
python scripts/check_doc_sync.py --base HEAD --show-impact
```

命令仅输出未处理项，不批准任何变更。将对应项写入[复核记录](documentation-reviews.json)的 `reviews` 数组：保留 `rule`、`base`、`sources`、`documents`，去掉提示用的 `unchanged_documents`，添加 `reason` 说明为什么文档仍然正确及核对了什么证据。

记录绑定基准提交、变动源文件的 SHA-256（删除为 null）和关联文档的 SHA-256。换一个基准或再次修改代码后，旧记录不能复用。理由是否充分仍需审查；填写理由不替代可执行示例的检验。运行 `python scripts/check_knowledge.py record` 刷新快照时，脚本会自动清理 `base` 已严格早于当前 `HEAD` 与 `main` 水位的过期记录，无需人工维护，完整历史仍保留于 Git 提交记录。

## 执行文档本身

映射中的 `executable_docs` 指定需要执行的文档。当前是[CLI 规范](../specs/knowledge-cli.md)，检查器提取其中的 `pycon` 代码块，通过标准库 doctest 比较实际结果和文档预期。

`run_cli` 启动真实的知识检查脚本，每份文档使用独立临时目录。示例覆盖 CLI 参数、退出码、创建审核快照及文件漂移，运行时不会写入真实项目的快照。错误预期、代码执行异常、子进程超时、整个示例块被删掉都会失败。

文档示例和测试一样属于会执行的项目代码，应审查其内容。示例不是安全沙箱；CI 保持只读权限且不注入发布凭据。

## 开发与 CI 顺序

1. 修改代码，按影响报告更新相关文档或提供有依据的复核记录。
2. 执行文档同步检查及测试，确认真实行为符合文档中的断言。
3. 完成其余说明文字的语义审核，最后刷新知识快照。
4. 将实现、文档、映射、复核记录及快照同提交保存。
5. CI 用 PR 的 base SHA 或 push 的 before SHA 再检查；首次推送没有基准时检查全部文件，手动触发检查最新提交相对父提交的变化。无法解析正常基准时直接失败。

CI 不生成复核记录，也不刷新快照。即使有人只刷新了全局快照，文档影响检查和示例执行仍独立进行。

## 工作流接入范围

`reviewed-release` 将本机发布入口、宿主激活、隔离演示与拒绝路径回归关联到[合并改进 PR 后启用配置](../specs/deployment.md#合并改进-pr-后启用配置)。

候选回放的 CLI、离线替身、双样本演示和回归测试共同归属[对照回放规范](../specs/deployment.md#候选与基线对照回放)。

阶段五的工作台 PNG 与实时链路 GIF 是[方案验收基准](../plans/proposals/stage5-local-daemon-ux.md)，按各自的确切路径映射到该方案。替换定稿时需复核对应任务的验收文字。

安装器、服务进程、生产依赖和跨进程验收共同映射到[部署指南](../specs/deployment.md)。服务接口或安装方式有变化时，应以安装后的包复核该指南。

`task_service/*` 中拆出的配置快照、重载边界和路由模块继续归属部署指南，`tests/test_service_*.py` 覆盖服务 HTTP 契约并映射同一规范；`tests/test_deployment.py` 同时验证运行器的动态主题刷新，因此也归属运行层通用规范，防止只修改该回归时漏复核任务契约。

`config/topics/*`、服务 Topic 加载与路由模块以及 `tests/test_service_topics.py` 另由 `declarative-topics` 规则明确归属部署规范和使用指南，避免把声明式 DAG 仅归为 Agent 组件配置。

只读任务列表回归 `tests/workflows/test_12_list_tasks.py` 归属任务执行及运行层通用说明。

前端观测工作台 `frontend/*` 独立归属[任务流观测前端规范](../specs/observatory-ui.md)，不含生产 Python 文件，不改变后端分层清单；同时将 `task_service/observability.py` 与 `task_service/topology.py` 登记为该规则的 `also_review`，确保后端观测接口与静态拓扑变化时同步触发前端规范复核。

外部 Harness 桥接 `integrations/pi/*` 与 `tests/test_service_conversation.py` 归属 [Agent 与工作流使用指南](../specs/agent-workflow-usage.md)；`task_service/__main__.py` 同时触发该指南的复核。桥接仅含 TypeScript 及配置/测试，不新增 Python 生产包，不改变分层清单；服务 HTTP 行为仍由部署指南维护。

受控 PTY 模块 `task_service/terminal.py` 与 `tests/test_service_terminal.py` 由 `embedded-pi-terminal` 明确映射至部署、观测台与 Agent 使用三份规范，覆盖一次性票据、终端生命周期及隔离工作区；前端面板仍由 `frontend-observatory` 归属。

白盒替换后，`agent_factory/step_engine.py`、`work.py` 与 `middleware.py` 归属组装规范；`workflow_runtime/work.py` 接收原 I/O 代理层的准入职责，并与显式 `evidence.py`、白盒验收共同关联资源与事件规范。已移除 `io_middleware.py` 和 `model_hooks.py` 的确切路径登记，避免旧壳仍被视为当前入口。

现有映射覆盖组装、工具与中间件、运行层、示例和工程配置，并将资源调度、事件采集与各自的规范关联。Agent 配置与组件变更需要复核[组装规范](../specs/agent-contract.md)；资源实现及测试关联[资源限制](../specs/resource-limits.md)，事件实现及测试关联[事件查询](../specs/event-query.md)。共享的任务契约仍由[任务执行规范](../specs/task-execution.md)维护。新模块、新配置和新测试必须登记；仅刷新快照不能豁免映射。

知识检查 CI 运行两个标准库测试模块。运行测试 CI 通过 pytest 执行架构结构测试、行为测试和离线端到端门禁。变更[分层清单](import-layers.toml)或结构测试时，文档映射要求复核[依赖规则和扩展方式](task-runtime.md#验证与依据)。Spec 条款编号与测试场景之间的对应关系仍由内容审查核实。

`isolated-repair` 将候选生成程序、私有状态权限与原子文件写入、pi 编辑权限适配、实跑示例与测试映射到[生成隔离修复候选](../specs/agent-workflow-usage.md#生成隔离修复候选)。

[返回架构索引](README.md)
