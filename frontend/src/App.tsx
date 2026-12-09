import { useEffect, useMemo, useState } from 'react';
import { ServiceClient, type ServiceConfig } from './api/client';
import type { TaskSummary } from './api/types';
import { isTerminal } from './api/types';
import { CancelButton } from './components/CancelButton';
import { ConnectionBar } from './components/ConnectionBar';
import { DiagnosticsPanel } from './components/DiagnosticsPanel';
import { Panorama } from './components/Panorama';
import { StatusStrip } from './components/StatusStrip';
import { TaskDag } from './components/TaskDag';
import { WorkflowHealth } from './components/WorkflowHealth';
import { TerminalWorkbench, WorkspacePages } from './components/TerminalWorkbench';
import { useGlobalStream, usePolling, useNow, useTaskStream } from './hooks/useService';
import { mergeTaskSummaries, pickStatus } from './model/globalStream';
import { buildTaskGraph, durationMs, type StaticTopology, type TopologySource } from './model/graph';
import { groupByTopic, isAlarm } from './model/overview';
import { httpTopologySource } from './model/topology';
import { formatDuration, STATUS_TEXT } from './model/format';
import { createOverviewFetcher, workflowHealthy } from './model/taskOverview';

export function App({ topologySource }: { topologySource?: TopologySource }) {
  const [connection, setConnection] = useState({ config: { baseUrl: '', token: '' }, generation: 0 });
  // Changing the connection unmounts all evidence and aborts its requests.
  return <Observatory key={connection.generation} config={connection.config}
    onApply={(config) => setConnection((old) => ({ config, generation: old.generation + 1 }))}
    topologyOverride={topologySource} />;
}

function Observatory({ config, onApply, topologyOverride }: {
  config: ServiceConfig; onApply: (config: ServiceConfig) => void; topologyOverride?: TopologySource;
}) {
  const client = useMemo(() => config.token ? new ServiceClient(config) : null, [config]);
  const [page, setPage] = useState<'panorama' | 'terminal'>('panorama');
  const [selection, setSelection] = useState<{ taskId: string; nodeKey?: string } | null>(null);
  const [topicFilter, setTopicFilter] = useState('');
  const statusFetcher = useMemo(() => client ? (s: AbortSignal) => client.getStatus(s) : null, [client]);
  const tasksFetcher = useMemo(() => client ? createOverviewFetcher(client) : null, [client]);
  const topicsFetcher = useMemo(() => client ? (s: AbortSignal) => client.getTopics(s) : null, [client]);
  const polledStatus = usePolling(statusFetcher, 5000);
  const tasks = usePolling(tasksFetcher, 3000);
  const topics = usePolling(topicsFetcher, 30000);
  const global = useGlobalStream(client);
  const now = useNow(Boolean(client));
  const status = pickStatus(polledStatus.data, polledStatus.updatedAt, global.status, global.statusAt);
  const merged = useMemo(() => mergeTaskSummaries(tasks.data?.tasks ?? [], global.updates), [tasks.data, global.updates]);
  const lanes = useMemo(() => groupByTopic(merged, topics.data?.topics, status?.topics_summary)
    .filter((lane) => lane.topic.includes(topicFilter)), [merged, topics.data, status?.topics_summary, topicFilter]);
  const revision = status?.revision ?? topics.data?.revision;
  const topologySource = useMemo(() => topologyOverride ?? (client ? httpTopologySource(client) : null), [topologyOverride, client, revision]);
  const error = client ? polledStatus.error ?? tasks.error : null;
  return <div className="app">
    <header className="topbar"><h1>全景观测台</h1><ConnectionBar config={config} onApply={onApply} error={error} connected={Boolean(client && status && !error)} /></header>
    <nav className="page-tabs" aria-label="工作台页面">
      <button aria-pressed={page === 'panorama'} onClick={() => setPage('panorama')}>全景观测</button>
      <button aria-pressed={page === 'terminal'} onClick={() => setPage('terminal')}>工作台终端</button>
    </nav>
    <StatusStrip status={status} error={error} alarms={merged.filter((t) => isAlarm(t.status)).length} feed={client ? global.connection.state : undefined} />
    <WorkspacePages page={page} terminal={<TerminalWorkbench client={client} visible={page === 'terminal'} />} panorama={
    <main className="workspace">
      {selection && client && topologySource ? <TaskDetail key={selection.taskId} client={client} taskId={selection.taskId}
        initialNode={selection.nodeKey} summary={merged.find((t) => t.task_id === selection.taskId)}
        topologySource={topologySource} now={now} onBack={() => setSelection(null)} /> : <>
        <div className="panorama-head"><div><h2>L1 · 多主题并发全景</h2><p className="muted">悬停异常节点预判影响，展开链路逐层定位。</p></div>
          <label>筛选 Topic <input value={topicFilter} onChange={(e) => setTopicFilter(e.target.value)} placeholder="全部主题" /></label>
        </div>
        {client && global.connection.state !== 'open' && <p className="feed-notice" role="status">全景流{global.connection.state === 'failed' ? '不可用' : '连接中'}，任务状态继续轮询；节点摘要可能滞后。</p>}
        {client ? <Panorama lanes={lanes} configuredTopics={topics.error ? undefined : topics.data?.topics} now={now} live={global.connection.state === 'open'} onSelect={(taskId, nodeKey) => setSelection({ taskId, nodeKey })} />
          : <div className="empty">输入服务令牌后点击「连接」，即可查看各主题的并发链路。令牌仅保存在页面内存。</div>}
      </>}
    </main>
    } />
  </div>;
}

function TaskDetail({ client, taskId, initialNode, summary, topologySource, now, onBack }: {
  client: ServiceClient; taskId: string; initialNode?: string; summary?: TaskSummary;
  topologySource: TopologySource; now: number; onBack: () => void;
}) {
  const stream = useTaskStream(client, taskId);
  const [selectedNode, setSelectedNode] = useState<string | null>(initialNode ?? null);
  const [topology, setTopology] = useState<StaticTopology | null>(null);
  const [topologyLoaded, setTopologyLoaded] = useState(false);
  const task = stream.task;
  const topic = task?.topic;
  useEffect(() => {
    setTopology(null);
    setTopologyLoaded(false);
    if (!topic) return;
    const controller = new AbortController();
    topologySource.load(topic, controller.signal).then((value) => {
      if (!controller.signal.aborted) { setTopology(value); setTopologyLoaded(true); }
    }, () => { if (!controller.signal.aborted) setTopologyLoaded(true); });
    return () => controller.abort();
  }, [topic, topologySource]);
  const graph = useMemo(() => task ? buildTaskGraph(task, stream.events, topology, now) : null, [task, stream.events, topology, now]);
  const node = graph?.nodes.find((n) => n.key === selectedNode);
  const healthy = (summary?.status === task?.status ? summary?.workflow_healthy : undefined) ?? (task ? workflowHealthy(task) : undefined);
  return <section className="task-detail" aria-label="L2 主题链路详情">
    <div className="task-head"><button className="back" onClick={onBack}>← 返回全景</button><h2>L2 · {topic ?? summary?.topic ?? '主题链路'}</h2>
      {task && <><span className={`pill s-${task.status}`}>{STATUS_TEXT[task.status] ?? task.status}</span>
        <span className="muted">耗时 {formatDuration(durationMs(task.started_at ?? task.accepted_at, task.ended_at, now))}</span><CancelButton client={client} task={task} /></>}
      <span className={`stream-state st-${stream.connection.state}`}>链路流 {stream.connection.state}</span>
    </div>
    {task && <WorkflowHealth healthy={healthy} agentFailed={healthy === true && task.status === 'failed' && task.failure?.stage === 'agent'} />}
    {topologyLoaded && !topology && <p className="feed-notice">静态拓扑暂不可用，仅显示已观察到的节点；未执行的下游范围待确认。</p>}
    {graph ? <div className={`detail-body ${node?.nodeRunId ? 'with-diagnostics' : ''}`}>
      <div className="dag-wrap"><TaskDag model={graph} selectedKey={selectedNode} onSelect={setSelectedNode} />
        {node && !node.nodeRunId && <p className="feed-notice">{node.key} · {STATUS_TEXT[node.status]}，尚未执行，无节点诊断证据。</p>}
      </div>
      {node?.nodeRunId && <DiagnosticsPanel key={node.nodeRunId} client={client} taskId={taskId} nodeRunId={node.nodeRunId}
        nodeKey={node.key} live={!isTerminal(task!.status)} onClose={() => setSelectedNode(null)} />}
    </div> : <p className="empty" role="status">{stream.connection.state === 'failed' ? `链路读取失败：${stream.connection.detail ?? '无法连接服务'}` : '正在读取主题链路…'}</p>}
  </section>;
}
