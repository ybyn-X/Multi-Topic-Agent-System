# 任务流实时观测前端工作台（`frontend/`）

本目录是阶段二 `UI-01`（MVP）的前端工程，使用 React + TypeScript + Vite + React Flow（配合 `@dagrejs/dagre` 自动布局），面向多主题 × 多并发任务运行态势、实时 DAG 链路与 5 层故障归因诊断。

本工程不包含任何生产 `.py` 文件，不改变 Python 后端分层清单。

## 视图结构

- **L1 多主题 × 多并发全局态势**：顶部资源与配置概览条（`active_tasks`、`revision`、`reload_at`、`last_reload`、I/O 限额及 `OBS-01` 实时水位兼容）+ 按 Topic 分组的并发任务泳道；`failed` / `interrupted` 任务红闪/琥珀置顶并展示故障归因角标。
- **L2 任务级 DAG 实时链路图**：基于 `GET /tasks/{id}/stream` 实时渲染节点状态（`running` 流动边与呼吸高亮、`succeeded` 绿态与耗时徽章、`failed` 红框脉冲与归因标签、`interrupted` 琥珀斜纹、未命中分支灰态与 `workflow.edge` 选路依据）。
- **L3 节点诊断抽屉**：点击节点侧滑展开，展示节点身份（`node_key`、`node_run_id`、`parent_run_ids`、匹配 Agent 摘要）、5 层故障归因卡（`orchestration` / `resource` / `agent_runtime` / `storage_host` / `guardrail_eval`）与按 `work_id`/`round_id`/`call_ref` 归并的精简执行甘特（区分 `queue_ns` 排队与 `execution_ns` 执行）。

## 开发与验证

需要 Node.js 20+（生产态目标部署机由 `UI-02` 托管静态产物，无需 Node.js）。

```powershell
# 安装依赖
npm --prefix frontend install

# 1. 启动开发服务器（默认代理 API 到 http://127.0.0.1:8765，可通过 TASK_SERVICE_URL 覆盖）
npm --prefix frontend run dev

# 可选：离线启动内置模拟 task_service（默认端口 8765，默认令牌 dev-token）
npm --prefix frontend run mock

# 2. 门禁检查
npm --prefix frontend run typecheck
npm --prefix frontend run test
npm --prefix frontend run build
```

## 安全与渐进兼容

- Bearer 令牌仅保存在页面内存，通过 `Authorization: Bearer <token>` 请求头发送（`fetch` 流式客户端消费 SSE，支持断线后通过 `Last-Event-ID` 续传），严禁写入 URL Query、浏览器持久存储或控制台日志。
- 在 `OBS-01` / `OBS-02` 合入前，L1 以 `GET /tasks` + `GET /status` 低频轮询驱动，L2 以 `TaskRecord.nodes` + `workflow.edge` 动态构图；已预留 `TopologySource` 与 `StatusOverview.resources` / `failure_category` 适配器接口供 `UI-02` 无缝切换。
