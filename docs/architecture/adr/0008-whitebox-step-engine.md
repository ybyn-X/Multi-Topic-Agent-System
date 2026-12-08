# ADR-0008 用白盒 StepEngine 与纯数据 WorkSpec 执行 Agent

```adr
{
  "id": "ADR-0008",
  "date": "2026-12-08",
  "status": "Accepted",
  "implementation": "implemented",
  "supersedes": [],
  "superseded_by": null,
  "evidence": ["agent_factory/step_engine.py", "agent_factory/work.py", "workflow_runtime/work.py", "workflow_runtime/evidence.py", "tests/test_step_engine.py", "tests/workflows/test_14_whitebox_steps.py", "tests/test_architecture_boundaries.py", "tests/workflows/test_11_verify_workflows_end_to_end.py"]
}
```

开发者在阶段四 V1-01 中确定：每步送入模型的 system、messages 与 tools，以及工具出错后的反馈，必须由项目直接掌控。原 Agent 循环依赖 create_agent，资源准入和证据采集需要递归拆解 Runnable、代理 Builder 和监听回调，执行边界与可观察边界难以一致。

AgentFactory 直接创建唯一 StepEngine。引擎显式推进模型与工具调用，通过 scheduler、executor、observer 协议分别处理调度、执行和证据。旧 LangChainBuilder、EvidenceBuilder 及递归代理退出；本项目没有外部历史调用方，不保留兼容分支或会话 checkpointer 壳。多轮调用显式传入历史消息。

每次调用生成纯数据 WorkSpec，包含 work_id、kind、task_id、node_run_id、step_index、超时与预算标量、JSON 请求载荷。实际模型、工具和 Python 可调用对象由独立执行器持有。该边界允许未来替换调度实现；本次仅使用 Python，不实现 C++ 调度器。工作流层依赖组装层并注入协议实现，组装层不反向导入工作流层。

资源管理继续复用 I/O 准入与受信 CPU 进程池。白盒上下文与四维异常诊断通过标准事件写入既有 SQLite events 表，保持 user_version=1；敏感字面值在写入前脱敏。高频摘要不携带提示词正文。深度 HTTP 诊断端点与前端下钻属于后续 V1-02、V1-03，本次不提前实现。

LangChain Core 继续提供模型、消息与工具接口，LangGraph 继续承载现有工作流 DAG；移除 langchain 聚合包和 Agent 黑盒路径不会同时重写 DAG。显式模型适配器在固定的 langchain-core 版本上使用 `_generate` / `_agenerate` 入口，将缓存查询、实际生成与输出归一化分开；升级时必须重验缓存输出一致性、绑定参数、异步 / 同步调用及真实投递证据。后续依赖删减仍以实际使用和契约验证为依据。

验收要求包括全生产源码禁止 create_agent 调用、WorkSpec 直接 JSON 序列化、脱敏白盒步骤读取、模型额度与超时根因、工具参数纠错、资源隔离与完整端到端运行。实现与验证入口列于 evidence；完整联合门禁和独立复审回执随 PR 保存。
