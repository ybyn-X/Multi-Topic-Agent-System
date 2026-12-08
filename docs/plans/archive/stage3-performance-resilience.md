# 阶段三执行方案：基座性能实时遥测与生产韧性

**适用基准**：`e737d5a`（`main`），登记日期 2026-12-07。

本专题按[变更方案模板](../proposals/TEMPLATE.md)编写，原计划承接阶段二（`UI-02` 合入）之后的演进目标：优先为前端观测台补齐**基座性能实时遥测**（`PERF-01`），随后按优先级治理长期常驻运行的磁盘/快照生命周期（`OPS-01`）、高并发 SSE 读放大（`PERF-02`）及可选安全/真机基线（`SEC-01`）。

> **归档状态：已废弃 / 被替代（2026-12-08）**。因项目确立[成品场景与自研边界](../../domains/product-scenarios.md)并切换至[阶段四 V1 单人成品版方案](../proposals/stage4-whitebox-panoramic-v1.md)（100% 白盒上下文透视、单人本机使用边界、显式 `WorkItem` 调度契约及长期下沉 C++ 无锁高并发调度底座），本方案中基于旧版单任务观测面板与多客户端 Python 过渡优化拆分的 `PERF-01`（Issue #21）、`OPS-01`（Issue #22）、`PERF-02`（Issue #23）及 `SEC-01` 整体取消，归档保留历史决策脉络。

---

## 1. 目标与非目标

- **目标**：
  - **P0 基座性能实时监测（`PERF-01`）**：在服务端轻量化采集并暴露服务级运行性能指标（控制面接口延迟分位、任务/节点排队与执行耗时聚合、吞吐计数、进程内存与活跃 SSE 连接数），并在前端观测台新增基座性能监测视图。
  - **P1 长期运维韧性（`OPS-01`）**：为 SQLite 历史任务/事件与 `state_dir/workspaces/` 增加可配置的保留期自动清理策略；为热重载产生的临时配置快照增加引用计数回收，消除高频重载导致的临时磁盘累积。
  - **P2 高并发观测优化（`PERF-02`）**：用进程内事件通知（配合 SQLite 兜底与断点续传）替代单任务/全局 SSE 每 `0.25s` 固定轮询，消除多客户端并发观测造成的 SQLite 读放大。
  - **可选扩展（`SEC-01`）**：在需要脱离单机 `127.0.0.1` 单令牌场景时，补齐路由正则防 ReDoS 超时、CORS/多令牌访问控制与真实模型连通/延迟性能基线。
- **非目标**：
  - 本阶段不改变阶段二 `UI-02` 的契约边界（`UI-02` 仅消费既有 `OBS-01`/`OBS-02`/`SRV-04` 接口并完成 `aiohttp` 静态托管）。
  - 本阶段不引入外部时序数据库（如 Prometheus/Grafana 强依赖）或分布式集群调度；所有遥测与清理均保持单机零外部服务依赖。

---

## 2. 架构约束与越界停止条件

- **分层与依赖**：遵守[分层清单](../../architecture/import-layers.toml)与[任务运行架构](../../architecture/task-runtime.md)。
- **文档映射**：修改 `task_service/*`、`deploy/*` 须同步复核[部署规范](../../specs/deployment.md)；修改 `task_service/observability.py`、`task_service/topology.py` 或 `frontend/*` 须同步复核[观测前端规范](../../specs/observatory-ui.md)；修改 `workflow_runtime/*` 须按[文档映射](../../architecture/documentation-map.json)复核对应规范。
- **兼容性**：不破坏既有 HTTP/SSE 契约与 Bearer 鉴权；所有新增接口或响应字段仅做向后兼容扩展。
- **越界停止条件**（遇到以下情况必须暂停并请开发者决策，不得自行改动）：
  - 需要新增 Python 第三方依赖（如 `psutil`）或修改 `constraints.txt` / `pyproject.toml`。
  - 需要升级 SQLite `PRAGMA user_version` 或破坏只读查询兼容性。
  - 在任何遥测接口或前端性能面板中泄露输入正文、提示词、密钥或未脱敏路径。
  - 自动清理策略在未显式配置或未确认保留期时删除仍处于 `accepted`/`running` 状态或仍在评估中的任务数据。

---

## 3. 任务拆解与验收契约

### PERF-01（P0）：基座性能实时遥测接口与前端性能面板

- **建议分支**：`task/PERF-01`
- **前置依赖**：`UI-02`（Issue #20 合入 `main` 后解锁）
- **职责**：发布与 CI（`task_service`）、管理资源（`workflow_runtime`）、前端观测面（`frontend`）
- **改动范围（写域）**：`task_service/`（新增轻量化内存滑动窗口指标采集与 `GET /metrics` 或 `GET /status` 扩展，开工前锁定路径）、`frontend/`（新增基座性能监测卡片/趋势视图）、对应单测、`docs/specs/deployment.md`、`docs/specs/observatory-ui.md`。
- **外部契约**（开工前在对应 Issue 中最后确认细节）：
  1. 服务端仅使用 Python 标准库（无新第三方依赖），以有界环形缓冲采集：
     - 控制面 HTTP 延迟分位（P50 / P95 / P99）与请求计数；
     - 近期任务/节点 `queue_ns` 与 `execution_ns` 耗时聚合及完成吞吐；
     - 当前活跃 SSE 连接数（单任务流 + 全局流）与进程内存占用（可用时提供，跨平台安全降级）。
  2. 接口沿用 Bearer 鉴权，采集与查询不得阻塞任务调度锁。
  3. 前端观测台新增基座性能实时监测区，支持阈值高亮（如排队延迟或接口 P95 异常抬升）。
- **验收例**：
  1. 并发提交多任务并开启多条 SSE 流时，遥测接口准确回报延迟分位、活跃流数与吞吐，且不阻塞任务推进。
  2. 前端类型检查、单测、生产构建与后端全量 `pytest` 通过。

---

### OPS-01（P1）：存储保留期清理与热重载快照引用计数回收

- **建议分支**：`task/OPS-01`
- **前置依赖**：`SRV-01`（已合入）；排期上位于 `PERF-01` 之后（若与 `PERF-01` 无写域冲突可并行）
- **职责**：保存与查询（`workflow_runtime`）、发布与 CI（`task_service`、`deploy`）
- **改动范围（写域）**：`workflow_runtime/sqlite_store.py`、`task_service/registry.py`、`task_service/reload_boundary.py`、`task_service/__main__.py`、对应回归测试、`docs/specs/deployment.md`、`docs/specs/task-execution.md`。
- **外部契约**：
  1. 支持在 `service.toml` 配置终态任务与工作目录的保留策略（默认关闭或采用安全显式阈值，绝不清理 `accepted`/`running`/待评估任务）。
  2. 为热重载配置快照引入引用计数：当某旧 `revision` 上所有在途任务排空且不再是当前生效快照时，自动回收其私有临时目录，不再等待进程退出。
- **验收例**：
  1. 模拟超期终态任务与工作目录被安全清理，在途任务与未超期记录完整保留。
  2. 连续执行多次热重载并在旧任务排空后，确认旧临时快照目录已自动删除且新任务不受影响。

---

### PERF-02（P2）：SSE 进程内事件通知与 SQLite 兜底优化

- **建议分支**：`task/PERF-02`
- **前置依赖**：`OBS-02`（已合入）；排期上位于 `PERF-01` 之后
- **职责**：发布与 CI（`task_service`）、保存与查询（`workflow_runtime`）
- **改动范围（写域）**：`task_service/observability.py`、`workflow_runtime/journal.py`（可选只读提交广播钩子）、`tests/test_service_observability.py`、`docs/specs/deployment.md`。
- **外部契约**：
  1. 保持 `GET /tasks/{id}/stream` 与 `GET /stream` 全部既有 SSE 帧格式、`Last-Event-ID` 断点续传、心跳与关闭取消语义完全不变。
  2. 同进程内写入新事件或任务状态变化时主动唤醒等待中的 SSE 流，将空闲期 SQLite 轮询降频为低频兜底，显著降低多并发 SSE 连接的数据库读次数。
- **验收例**：
  1. 同时挂起多个 SSE 客户端时，事件推送延迟不劣化且 SQLite 查询次数显著下降；断连与服务停机零协程泄漏。

---

### SEC-01（可选扩展）：公网安全边界加固与真实模型性能基线

- **建议分支**：`task/SEC-01`
- **前置依赖**：待部署形态确认（仅在需要脱离本机 `127.0.0.1` 单令牌场景时启用）
- **范围**：`routes.toml` 正则复杂度/防 ReDoS 保护、显式 CORS 与多令牌策略、以及独立的真实模型连通性与延迟基准脚本（不纳入离线 CI 必跑）。

---

## 4. 交付门禁

每个任务交付前须在独立分支实际执行门禁，并将完整执行回执与 `Closes #<Issue号>` 写入 PR 正文：

```powershell
python -m pytest -q
npm --prefix frontend run typecheck
npm --prefix frontend run test
npm --prefix frontend run build
python scripts/check_doc_sync.py --base main
python scripts/check_knowledge.py record --note "<任务编号>: <核对内容与实际结果>"
python scripts/check_knowledge.py check --require-git
```
