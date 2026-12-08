# 任务流实时观测前端工作台（`frontend/`）

本目录实现 V1-03 四级全景观测台，使用 React + TypeScript + Vite + React Flow（配合 `@dagrejs/dagre` 自动布局）。界面行为与通信边界以[观测台规范](../docs/specs/observatory-ui.md)为准。

本工程不包含任何生产 `.py` 文件，不改变 Python 后端分层清单。

## 视图结构

- **L1 全景**：默认展示多 Topic 并发链路和节点进度，悬停或键盘聚焦异常节点查看原因与影响面，不需预选任务 ID。
- **L2 链路**：点击链路或节点查看完整 DAG，区分成功、失败、受阻与未命中分支；支持返回全景和取消运行中任务。
- **L3 / L4 诊断**：选择已执行节点查看 Prompt、Tools、Middleware、Model 四单元，向下查看架构路径、程序段、人话根因和排队 / 执行耗时；按步展开完整脱敏上下文及工具错误反馈。

旧侧栏、旧节点抽屉与旧甘特模型已删除。全景流不携带白盒正文，诊断仅在选择节点后读取；刷新页面需重新输入令牌。

## 开发、构建与托管

开发与构建阶段需要 Node.js 20+；生产态由 `task_service`（`aiohttp`）直接托管构建好的 `frontend/dist/` 静态产物，**目标部署机无需安装 Node.js**（缺失产物时自动以纯 API 模式启动）。

```powershell
# 安装依赖
npm --prefix frontend ci

# 1. 启动开发服务器（默认代理 API 到 http://127.0.0.1:8765，可通过 TASK_SERVICE_URL 覆盖）
npm --prefix frontend run dev

# 可选：另一个终端启动离线模拟 task_service（开发令牌 dev-token）
npm --prefix frontend run mock

# 2. 门禁检查与生产构建（输出至 frontend/dist/）
npm --prefix frontend run typecheck
npm --prefix frontend run test
npm --prefix frontend run build
```

部署时可通过 `deploy/install.py --ui-dist frontend/dist`（或在仓库已存在 `frontend/dist/` 时直接运行 `python deploy/start.py`）打包静态产物，或在 `service.toml` 中设置 `ui_dist_dir` / 环境变量 `TASK_UI_DIST_DIR`。

离线验收：启动模拟服务及开发服务器后，在页面输入 `dev-token` 并连接。首屏出现 `review` 两条链路及 `shipping` 一条链路；约 1.5 秒后第一条 `review` 的 Model 节点模拟额度耗尽，其余链路继续运行。悬停失败节点查看隔离摘要，点击查看完整 DAG、受阻的 `publish`、四单元和 HTTP 429 根因，展开第 1 / 2 步核对工具错误如何进入下一步上下文。返回全景后可取消同伴链路。重启模拟服务可重放演示；本模拟器只用于离线 UI 验收，不实现生产调度器。

## 安全边界

- Bearer 令牌仅保存在页面内存，通过 `Authorization: Bearer <token>` 请求头发送（`fetch` 流式客户端消费 `GET /tasks/{id}/stream` 与 `GET /stream`，单任务流支持断线后通过 `Last-Event-ID` 续传），严禁写入 URL Query、浏览器持久存储或控制台日志。
