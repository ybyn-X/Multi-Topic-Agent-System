export function WorkflowHealth({ healthy, agentFailed }: { healthy: boolean | undefined; agentFailed: boolean }) {
  return <div className={`workflow-health ${healthy === true ? 'healthy' : healthy === false ? 'failed' : 'unknown'}`} role="status">
    <strong>{healthy === true ? '工作流程序正常运行' : healthy === false ? '工作流编排或宿主异常' : '工作流健康状态待确认'}</strong>
    {agentFailed && <span>单节点 Agent 异常 · 下游受阻节点见链路</span>}
  </div>;
}
