import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import dagre from '@dagrejs/dagre';
import type { StaticTopology, TopologySource } from '../model/graph';
import type { ProgressNode, TaskSummary } from '../api/types';
import { isAlarm, type TopicLane } from '../model/overview';
import { durationMs } from '../model/graph';
import { admittedTopology } from '../model/topology';
import { formatDuration, STATUS_TEXT } from '../model/format';

interface Props {
  lanes: TopicLane[];
  onSelect: (taskId: string, nodeKey?: string) => void;
  now: number;
  live: boolean;
  configuredTopics?: string[];
  topologySource?: TopologySource;
  updatedAt?: Record<string, string>;
}

export function FailureHover({ task, node, peers, live }: {
  task: TaskSummary; node: ProgressNode; peers: TaskSummary[]; live: boolean;
}) {
  const running = peers.filter((p) => p.task_id !== task.task_id && p.status === 'running'
    && p.workflow_healthy === true && p.nodes?.some((n) => n.status === 'running')
    && !p.nodes.some((n) => n.status === 'failed')).length;
  return <>
    <strong>{task.topic} · {node.node_key}</strong>
    <span>{node.failure?.human_reason ?? '节点执行失败'}</span>
    <span>{task.workflow_healthy === true ? '工作流程序正常运行' : task.workflow_healthy === false ? '工作流编排异常' : '工作流健康状态待确认'}</span>
    <span>{node.failure?.impact === 'task' ? '影响范围：当前任务，故障隔离在该节点' : node.failure?.impact === 'workflow' ? '影响范围：工作流' : '影响范围待确认'}</span>
    <span>{!live ? '全景流未连接，同伴进度待更新' : running ? `同主题 ${running} 条同伴任务正常推进` : '暂无正在推进的同主题同伴证据'}</span>
  </>;
}

/** The default view is the concurrent chain panorama; no task needs selecting. */
export function Panorama({ lanes, onSelect, now, live, configuredTopics, topologySource, updatedAt }: Props) {
  if (configuredTopics?.length === 0) return <><div className="empty" role="status">当前尚未配置 Topic 主题。请配置 config/topics/ 下的主题或 workflow_modules 后重载服务。</div>{lanes.length > 0 && <Panorama lanes={lanes} onSelect={onSelect} now={now} live={live} topologySource={topologySource} updatedAt={updatedAt} />}</>;
  if (!lanes.length) return <div className="empty">暂无任务或匹配的主题。</div>;
  return <div className="panorama">
    {lanes.map((lane) => <section key={lane.topic} className={`topic-lane ${lane.alarm ? 'alarm' : ''}`} aria-label={`${lane.topic} 主题链路`}>
      <header><h2>{lane.topic}</h2><div className="lane-counts" title={lane.totals ? '全量任务计数' : '当前已加载任务计数'}>
        {Object.entries(lane.totals ?? lane.counts).map(([status, count]) => <span key={status} className={`pill s-${status}`}>{STATUS_TEXT[status] ?? status} {count}</span>)}
      </div></header>
      {!lane.tasks.length && <p className="muted">{lane.totals && Object.keys(lane.totals).length === 0
        ? '该主题暂无任务' : '当前页未加载该主题的任务'}</p>}
      <LaneTopology topic={lane.topic} source={topologySource}>{lane.sessions.map((session, index) => <article key={session.key} className={`chain s-${session.latest.status} ${session.alarm ? 'alarm' : ''}`} aria-label={`${lane.topic} 会话链路 ${index + 1}`}>
        <div className="chain-head">
          <button className="chain-open" onClick={() => onSelect(session.latest.task_id)} aria-label={`展开 ${lane.topic} 链路 ${index + 1}`}>
            会话链路 {index + 1} · 已加载 {session.turns.length} 轮 <span className={`pill s-${session.latest.status}`}>最新轮：{STATUS_TEXT[session.latest.status] ?? session.latest.status}</span> <span aria-hidden="true">↗</span>
          </button>
          {session.alarm && <span className="pill s-failed">含异常轮次</span>}
        </div>
        {session.turns.map((task, turnIndex) => {
          const nodes = task.nodes ?? [];
          const completed = nodes.filter((n) => n.status === 'succeeded').length;
          const turn = <section key={task.task_id} aria-label={`第 ${turnIndex + 1} 轮`}>
            <div className="chain-head">
              <button className="chain-open" onClick={() => onSelect(task.task_id)} aria-label={`展开 ${lane.topic} 链路 ${index + 1} 第 ${turnIndex + 1} 轮`}>
                第 {turnIndex + 1} 轮 <span className={`pill s-${task.status}`}>{STATUS_TEXT[task.status] ?? task.status}</span> <span aria-hidden="true">↗</span>
              </button>
              <span className="muted">{new Date(task.accepted_at).toLocaleTimeString()} · 耗时 {formatDuration(durationMs(task.started_at ?? task.accepted_at, task.ended_at, now))}</span>
              <span className="muted">{nodes.length ? `已完成 ${completed} / 已启动 ${nodes.length} 个节点` : '尚无节点摘要，展开查看链路'}</span>
            </div>
            <TurnDiagram task={task} live={live} now={now} updated={updatedAt?.[task.task_id]} />
            {!live && updatedAt?.[task.task_id] && <small>最近更新 {new Date(updatedAt[task.task_id]).toLocaleTimeString()}</small>}
            <ol className="node-progress" aria-label={`${lane.topic} 第 ${turnIndex + 1} 轮节点进度`}>
              {nodes.map((node) => {
                const tooltipId = `hover-${encodeURIComponent(task.task_id)}-${encodeURIComponent(node.node_run_id)}`;
                return <li key={node.node_run_id} className={`progress-stage n-${node.status}`}>
                  <button onClick={() => onSelect(task.task_id, node.node_key)} aria-describedby={node.status === 'failed' ? tooltipId : undefined}>
                    <span>{['failed', 'interrupted'].includes(node.status) ? '×' : node.status === 'succeeded' ? '✓' : '●'}</span>
                    <strong>{node.node_key}</strong><small>{node.status === 'queued' ? '排队' : STATUS_TEXT[node.status] ?? node.status}</small>
                  </button>
                  {node.status === 'failed' && <div className="failure-hover" id={tooltipId} role="tooltip">
                    <FailureHover task={task} node={node} peers={lane.tasks} live={live} />
                  </div>}
                </li>;
              })}
            </ol>
            <TurnEvents nodes={nodes} />
          </section>;
          if (task === session.latest || isAlarm(task.status) || !task.ended_at) return turn;
          return <details className="past-turn" key={task.task_id}>
            <summary>历史 · 第 {turnIndex + 1} 轮 · {STATUS_TEXT[task.status] ?? task.status}</summary>
            {turn}
          </details>;
        })}
      </article>)}</LaneTopology>
    </section>)}
  </div>;
}

function layoutTopology(topology: StaticTopology) {
  const graph = new dagre.graphlib.Graph();
  graph.setGraph({ rankdir: 'LR', ranksep: 45, nodesep: 16, marginx: 8, marginy: 8 });
  graph.setDefaultEdgeLabel(() => ({}));
  for (const node of topology.nodes) graph.setNode(node.node_key, { width: 106, height: 34 });
  for (const edge of topology.edges) {
    if (graph.hasNode(edge.source) && graph.hasNode(edge.target)) graph.setEdge(edge.source, edge.target);
  }
  dagre.layout(graph);
  return { graph, topology };
}

const TopologyContext = createContext<ReturnType<typeof layoutTopology> | null>(null);

function LaneTopology({ topic, source, children }: {
  topic: string; source?: TopologySource; children: ReactNode;
}) {
  const [loaded, setLoaded] = useState<{ source: TopologySource; topology: StaticTopology } | null>(null);
  useEffect(() => {
    if (!source) return;
    const controller = new AbortController();
    source.load(topic, controller.signal).then(topology => {
      if (!controller.signal.aborted && topology) setLoaded({ source, topology });
    });
    return () => controller.abort();
  }, [source, topic]);
  const topology = loaded?.source === source && loaded?.topology.topic === topic ? loaded.topology : null;
  return <TopicDiagramLayout topology={topology}>{children}</TopicDiagramLayout>;
}

export function TopicDiagramLayout({ topology, children }: { topology: StaticTopology | null; children: ReactNode }) {
  const layout = useMemo(() => topology?.snapshot_id && topology.nodes.length ? layoutTopology(topology) : null, [topology]);
  return <TopologyContext.Provider value={layout}>{children}</TopologyContext.Provider>;
}

function TurnDiagram({ task, live, now, updated }: {
  task: TaskSummary; live: boolean; now: number; updated?: string;
}) {
  const layout = useContext(TopologyContext);
  if (!layout || !admittedTopology(layout.topology, task.topic, task.snapshot_id)) return null;
  const { graph, topology } = layout;
  const states = new Map(task.nodes?.map(node => [node.node_key, node]));
  const age = updated ? now - Date.parse(updated) : NaN;
  const fresh = live && age >= 0 && age <= 10000 && task.status === 'running';
  return <div className="turn-diagram">
    <svg width={graph.graph().width} height={graph.graph().height} role="img" aria-label="本轮工作流依赖图">
      {topology.edges.map(edge => {
        const path = graph.edge(edge.source, edge.target);
        if (!path) return null;
        const active = fresh && !edge.conditional && states.get(edge.source)?.status === 'succeeded'
          && states.get(edge.target)?.status === 'running' && graph.predecessors(edge.target)?.length === 1;
        const points = [graph.node(edge.source), ...path.points, graph.node(edge.target)]
          .map(point => point.x + ',' + point.y).join(' ');
        return <g key={JSON.stringify([edge.source, edge.target])}>
          <polyline points={points} className="dependency" />
          {active && <polyline points={points} className="flow-pulse" />}
        </g>;
      })}
      {graph.nodes().map(key => {
        const { x, y } = graph.node(key);
        const node = states.get(key);
        const unit = node?.failure?.unit;
        return <g key={key} transform={'translate(' + x + ' ' + y + ')'} className={'diagram-node n-' + (node?.status ?? 'pending')}>
          <title>{key + ' · ' + (STATUS_TEXT[node?.status ?? 'pending'] ?? node?.status)}</title>
          {unit === 'model' ? <polygon points="-12,0 -6,-10 6,-10 12,0 6,10 -6,10" /> :
            unit === 'tools' ? <polygon points="0,-11 11,0 0,11 -11,0" /> : !graph.predecessors(key)?.length || !graph.successors(key)?.length
              ? <rect x="-9" y="-9" width="18" height="18" /> : <circle r="9" />}
          {['failed','interrupted'].includes(node?.status ?? '') && <text y="4">×</text>}
          <text y="23">{key.length > 13 ? key.slice(0,12) + '…' : key}</text>
        </g>;
      })}
    </svg>

  </div>;
}
function TurnEvents({ nodes }: { nodes: ProgressNode[] }) {
  const entries = nodes.flatMap(node => [
    { at: node.started_at, key: node.node_run_id + '-start', label: node.node_key + ' · 启动' },
    { at: node.ended_at, key: node.node_run_id + '-end', label: node.node_key + ' · ' + (STATUS_TEXT[node.status] ?? node.status) },
  ]).filter(entry => entry.at).sort((a, b) => Date.parse(a.at!) - Date.parse(b.at!));
  if (!entries.length) return null;
  return <details className="turn-events">
    <summary>节点事件流水（{entries.length}）</summary>
    <ol>{entries.map(entry => <li key={entry.key}><time dateTime={entry.at!}>{new Date(entry.at!).toLocaleTimeString()}</time> {entry.label}</li>)}</ol>
  </details>;
}
