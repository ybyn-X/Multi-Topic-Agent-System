import { useMemo } from 'react';
import type { ServiceClient } from '../api/client';
import type { AgentUnit, NodeDiagnostics } from '../api/types';
import { usePolling } from '../hooks/useService';
import { formatNs, STATUS_TEXT } from '../model/format';
import { WorkflowHealth } from './WorkflowHealth';

const UNIT_LABELS: Record<AgentUnit, string> = { prompt: 'Prompt / 上下文', tools: 'Tools', middleware: 'Middleware / 保护门禁', model: 'Model' };
const UNIT_STATUS = { healthy: '正常', failed: '异常', unused: '暂无执行证据' };
const EVENT_LABELS: Record<string, string> = {
  'step.context': '模型输入 · system prompt / messages / tools', 'step.delivery': '上下文交付',
  'model.output': '模型输出', 'model.error': '模型错误', 'tool.result': '工具结果',
  'tool.error': '工具细粒度错误', 'tool.feedback': '工具反馈',
};

export function Timing({ queue, execution }: { queue: number | null; execution: number | null }) {
  return <dl className="timing"><div><dt>排队耗时</dt><dd>{formatNs(queue)}</dd></div><div><dt>执行耗时</dt><dd>{formatNs(execution)}</dd></div></dl>;
}

/** Render all authorized evidence as escaped text, never as HTML or storage. */
export function DiagnosticsContent({ data }: { data: NodeDiagnostics }) {
  const failure = data.failure_locator;
  return <>
    <section><WorkflowHealth healthy={data.workflow_healthy} agentFailed={Boolean(failure && data.workflow_healthy)} />
      <p className="muted">{data.node_key} · {STATUS_TEXT[data.status] ?? data.status}</p>
      <p className="muted">开始 {data.started_at ?? '未记录'} · 结束 {data.ended_at ?? '未结束'}</p>
      <Timing queue={data.queue_ns} execution={data.execution_ns} />
    </section>
    <section><h3>L3 · Agent 四组装单元</h3><div className="unit-grid">
      {(Object.keys(UNIT_LABELS) as AgentUnit[]).map((unit) => {
        const evidence = data.units[unit];
        return <details key={unit} className={`unit-card u-${evidence.status}`} open={evidence.status === 'failed'}>
          <summary><strong>{UNIT_LABELS[unit]}</strong><span>{UNIT_STATUS[evidence.status]}</span></summary>
          <p>{evidence.summary}</p>
        </details>;
      })}
    </div></section>
    <section><h3>L4 · 架构与代码根因</h3>{failure ? <div className="root-cause">
      <strong>{failure.human_reason}</strong>
      <dl><dt>异常单元</dt><dd>{UNIT_LABELS[failure.unit]}</dd>
        <dt>架构路径</dt><dd>{failure.arch_layer.join(' → ') || '未记录'}</dd>
        <dt>程序段</dt><dd><code>{failure.code_location || '未记录'}</code></dd>
        {failure.error_type && <><dt>错误类型</dt><dd>{failure.error_type}</dd></>}
        {failure.upstream_status !== undefined && <><dt>上游状态</dt><dd><pre>{JSON.stringify(failure.upstream_status, null, 2)}</pre></dd></>}
      </dl>
    </div> : <p className="muted">暂无故障定位记录。</p>}</section>
    <section><h3>白盒上下文与工具反馈时间轴</h3><p className="muted">按步展开查看服务端脱敏后的完整输入与反馈。</p>
      {!data.steps.length && <p className="muted">暂无白盒步进记录。</p>}
      {[...data.steps].sort((a, b) => a.step_index - b.step_index).map((step) => <details className="step-evidence" key={step.step_index}>
        <summary>第 {step.step_index} 步 · {step.events.length} 条证据</summary>
        <Timing queue={step.queue_ns} execution={step.execution_ns} />
        {[...step.events].sort((a, b) => a.seq - b.seq).map((event) => <div key={event.seq} className={`evidence-event ${event.kind.endsWith('.error') ? 'failed' : ''}`}>
          <h4>{EVENT_LABELS[event.kind] ?? event.kind} <small>#{event.seq}</small></h4>
          <pre>{JSON.stringify(event.payload, null, 2)}</pre>
        </div>)}
      </details>)}
    </section>
  </>;
}

export function DiagnosticsPanel({ client, taskId, nodeRunId, nodeKey, live, onClose }: {
  client: ServiceClient; taskId: string; nodeRunId: string; nodeKey: string; live: boolean; onClose: () => void;
}) {
  const fetcher = useMemo(() => (signal: AbortSignal) => client.getNodeDiagnostics(taskId, nodeRunId, signal), [client, taskId, nodeRunId]);
  const result = usePolling(fetcher, live ? 3000 : null);
  return <aside className="diagnostics-panel" aria-label={`${nodeKey} 节点诊断`}>
    <header><h2>{nodeKey} · 节点诊断</h2><button onClick={onClose} aria-label="关闭节点诊断">关闭</button></header>
    {result.error && <p className="error" role="alert">诊断读取失败：{result.error}。{result.data ? '下方为上次成功读取的证据。' : ''}</p>}
    {!result.data && !result.error && <p className="empty" role="status">正在读取节点诊断…</p>}
    {result.data && <DiagnosticsContent data={result.data} />}
  </aside>;
}
