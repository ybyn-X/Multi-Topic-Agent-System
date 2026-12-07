import type { ReactNode } from 'react';
import type { AgentSummary, EventRecord } from '../api/types';
import { LAYER_LABELS, LAYER_ORDER } from '../model/attribution';
import type { GraphNode } from '../model/graph';
import { buildNodeTimeline, formatDuration, type WorkSpan } from '../model/timeline';

interface Props {
  node: GraphNode;
  events: EventRecord[];
  agent: AgentSummary | null;
  now: number;
  onClose: () => void;
}

function Row({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="kv"><span>{label}</span><code>{value}</code></div>
  );
}

function List({ items }: { items?: string[] }) {
  return <>{items && items.length ? items.join(', ') : '—'}</>;
}

function Gantt({ spans, origin, extent }: { spans: WorkSpan[]; origin: number; extent: number }) {
  const total = Math.max(1, extent - origin);
  const pct = (ms: number) => `${Math.max(0, Math.min(100, (ms / total) * 100))}%`;
  return (
    <div className="gantt">
      <div className="gantt-axis"><span>0</span><span>{formatDuration(total)}</span></div>
      {spans.map((span) => {
        const start = span.startMs - origin;
        const queue = span.queueMs ?? 0;
        const end = (span.endMs ?? extent) - origin;
        const execStart = start + queue;
        const label = `${span.resource}/${span.stage}${span.toolName ? ` · ${span.toolName}` : ''}${span.roundId !== null ? ` · r${span.roundId}` : ''}`;
        return (
          <div key={span.workId} className={`gantt-row w-${span.state}`}>
            <div className="gantt-label" title={`work_id ${span.workId}${span.callRef ? `\ncall_ref ${span.callRef}` : ''}`}>{label}</div>
            <div className="gantt-track">
              {queue > 0 && <div className="seg queue" style={{ left: pct(start), width: pct(queue) }} title={`排队 ${formatDuration(queue)}`} />}
              <div className="seg exec" style={{ left: pct(execStart), width: pct(Math.max(end - execStart, total * 0.004)) }} title={`执行 ${formatDuration(span.executionMs)} / 调度 ${formatDuration(span.dispatchMs)}`} />
            </div>
            <div className="gantt-nums">
              <span title="queue_ns">Q {formatDuration(span.queueMs)}</span>
              <span title="execution_ns">E {formatDuration(span.executionMs)}</span>
            </div>
          </div>
        );
      })}
    </div>
  );
}

export function NodeDrawer({ node, events, agent, now, onClose }: Props) {
  const nodeEvents = node.nodeRunId ? events.filter((e) => e.node_run_id === node.nodeRunId) : [];
  const timeline = buildNodeTimeline(nodeEvents, now);
  const edgeEvents = events.filter((e) => (e.kind === 'workflow.edge' || e.kind === 'workflow.edge_error') && (e.payload.source === node.key || e.payload.target === node.key));
  const active = node.attribution?.layer;

  return (
    <aside className="drawer" aria-label="节点诊断">
      <header>
        <h3>{node.key}</h3>
        <button type="button" onClick={onClose} aria-label="关闭">×</button>
      </header>

      <section>
        <h4>节点身份</h4>
        <Row label="node_key" value={node.key} />
        <Row label="node_run_id" value={node.nodeRunId ?? '（未执行）'} />
        <Row label="parent_run_ids" value={node.parentRunIds.length ? node.parentRunIds.join(', ') : '—'} />
        <Row label="状态" value={node.status} />
        <Row label="耗时" value={formatDuration(node.durationMs)} />
        {agent ? (
          <>
            <Row label="agent" value={agent.name} />
            <Row label="model_ref" value={agent.model_ref ?? '—'} />
            <Row label="tools" value={<List items={agent.tools} />} />
            <Row label="deferred_tools" value={<List items={agent.deferred_tools} />} />
            <Row label="middleware" value={<List items={agent.middleware} />} />
            <Row label="skills" value={<List items={agent.skills} />} />
          </>
        ) : (
          <Row label="agent" value="无匹配摘要（静态拓扑待 OBS-01）" />
        )}
      </section>

      <section>
        <h4>故障归因</h4>
        <div className="layers">
          {LAYER_ORDER.map((layer) => (
            <div key={layer} className={`layer-cell l-${layer} ${active === layer ? 'hit' : ''}`}>
              {LAYER_LABELS[layer]}
            </div>
          ))}
        </div>
        {node.attribution ? (
          <div className={`attr-card l-${node.attribution.layer}`}>
            <div className="attr-code">{node.attribution.code}</div>
            {node.attribution.details.map(([k, v]) => <Row key={k} label={k} value={v} />)}
          </div>
        ) : (
          <div className="muted">该节点无故障归因。</div>
        )}
        {node.signals.length > 0 && (
          <ul className="signals">
            {node.signals.map((s) => (
              <li key={s.seq} className={`l-${s.layer}`}>#{s.seq} {s.label}</li>
            ))}
          </ul>
        )}
      </section>

      {edgeEvents.length > 0 && (
        <section>
          <h4>选路依据</h4>
          <ul className="edges">
            {edgeEvents.map((e) => (
              <li key={e.seq} className={e.kind === 'workflow.edge_error' ? 'bad' : e.payload.selected ? 'ok' : 'skip'}>
                {String(e.payload.source)} → {String(e.payload.target)}：
                {e.kind === 'workflow.edge_error' ? `错误 ${String(e.payload.reason_code ?? '')}` : e.payload.selected ? '命中' : '未命中'}
                {typeof e.payload.basis === 'string' && e.payload.basis && <span className="muted">（{e.payload.basis}）</span>}
              </li>
            ))}
          </ul>
        </section>
      )}

      <section>
        <h4>执行甘特 <span className="muted">排队 ▒ / 执行 █</span></h4>
        {timeline.spans.length && timeline.originMs !== null ? (
          <Gantt spans={timeline.spans} origin={timeline.originMs} extent={timeline.extentMs} />
        ) : (
          <div className="muted">暂无调度记录（未启用资源限额或尚未调用模型/工具）。</div>
        )}
        <div className="muted small">
          模型轮次 {timeline.rounds.length ? timeline.rounds.join(', ') : '—'} · 工具调用 {timeline.toolCalls.length}
          {timeline.toolCalls.some((c) => !c.ok) && ` · 出错 ${timeline.toolCalls.filter((c) => !c.ok).length}`}
        </div>
      </section>
    </aside>
  );
}
