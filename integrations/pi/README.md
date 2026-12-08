# pi 工作流桥接

适配 pi 1.7.0 与 Node 22.19+。使用 pi 的会话和当前工作目录，连接本机 `task_service`，通过 `/topic` 选主题后直接对话。

安装、启动、取消、会话恢复及边界见唯一使用说明：[Agent 与工作流使用指南](../../docs/specs/agent-workflow-usage.md#6-通过-pi-运行多轮工作流)。

从仓库根目录验证：

```powershell
npm --prefix integrations/pi ci
npm --prefix integrations/pi run typecheck
npm --prefix integrations/pi test
```

`index.ts` 接入 pi 生命周期和分支历史；`client.ts` 实现鉴权 HTTP、SSE 游标续接和任务取消。凭据由 `TASK_API_TOKEN` 环境变量提供。此目录不包含 Python 代码。
