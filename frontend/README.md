# 任务流实时观测前端工作台（`frontend/`）

本目录是阶段二（`UI-01` + `UI-02`）的前端工程，使用 React + TypeScript + Vite + React Flow（配合 `@dagrejs/dagre` 自动布局），面向多主题 × 多并发任务运行态势、实时 DAG 链路、取消控制与 5 层故障归因诊断。

本工程不包含任何生产 `.py` 文件，不改变 Python 后端分层清单。

## 视图结构

- **L1 多主题 × 多并发全局态势**：顶部展示全局摘要流状态、`active_tasks`、`revision`、`reload_at`、`last_reload`、实时 I/O 与 CPU 水位条（`GET /status` / `GET /stream`）+ 按 Topic 分组的并发任务泳道（优先采用 `topics_summary` 全量计数，卡片展示活跃节点）；`failed` / `interrupted` 任务红闪/琥珀置顶并展示故障归因角标。
- **L2 任务级 DAG 实时链路图与取消控制**：通过 `GET /topics/{topic}/graph` 加载静态拓扑骨架（按 `revision` 缓存），结合 `GET /tasks/{id}/stream` 实时渲染节点状态与未命中分支对比；支持对运行中/已受理任务调用 `POST /tasks/{id}/cancel` 协作式取消。
- **L3 节点诊断抽屉**：点击节点侧滑展开，展示节点身份（`node_key`、`node_run_id`、`parent_run_ids`、安全 Agent 摘要）、5 层故障归因卡（`orchestration` / `resource` / `agent_runtime` / `storage_host` / `guardrail_eval`）与按 `work_id`/`round_id`/`call_ref` 归并的精简执行甘特（区分 `queue_ns` 排队与 `execution_ns` 执行）。

## 开发、构建与托管

开发与构建阶段需要 Node.js 20+；生产态由 `task_service`（`aiohttp`）直接托管构建好的 `frontend/dist/` 静态产物，**目标部署机无需安装 Node.js**（缺失产物时自动以纯 API 模式启动）。

```powershell
# 安装依赖
npm --prefix frontend ci

# 1. 启动开发服务器（默认代理 API 到 http://127.0.0.1:8765，可通过 TASK_SERVICE_URL 覆盖）
npm --prefix frontend run dev

# 可选：离线启动内置模拟 task_service（覆盖 /status、/topics/{topic}/graph、/stream、/tasks/{id}/cancel 等全部契约）
npm --prefix frontend run mock

# 2. 门禁检查与生产构建（输出至 frontend/dist/）
npm --prefix frontend run typecheck
npm --prefix frontend run test
npm --prefix frontend run build
```

部署时可通过 `deploy/install.py --ui-dist frontend/dist`（或在仓库已存在 `frontend/dist/` 时直接运行 `python deploy/start.py`）打包静态产物，或在 `service.toml` 中设置 `ui_dist_dir` / 环境变量 `TASK_UI_DIST_DIR`。

## 安全边界

- Bearer 令牌仅保存在页面内存，通过 `Authorization: Bearer <token>` 请求头发送（`fetch` 流式客户端消费 `GET /tasks/{id}/stream` 与 `GET /stream`，单任务流支持断线后通过 `Last-Event-ID` 续传），严禁写入 URL Query、浏览器持久存储或控制台日志。
