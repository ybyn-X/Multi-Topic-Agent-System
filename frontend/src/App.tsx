import { useEffect, useMemo, useRef, useState } from 'react';
import { ApiError, ServiceClient, type ServiceConfig } from './api/client';
import type { TaskSummary } from './api/types';
import { isTerminal } from './api/types';
import { CancelButton } from './components/CancelButton';
import { ConnectionBar } from './components/ConnectionBar';
import { DiagnosticsPanel } from './components/DiagnosticsPanel';
import { Panorama } from './components/Panorama';
import { StatusStrip } from './components/StatusStrip';
import { TaskDag } from './components/TaskDag';
import { WorkflowHealth } from './components/WorkflowHealth';
import { TerminalWorkbench } from './components/TerminalWorkbench';
import { describeError, useGlobalStream, usePolling, useNow, useTaskStream } from './hooks/useService';
import { mergeTaskSummaries, pickStatus } from './model/globalStream';
import { buildTaskGraph, durationMs, type StaticTopology, type TopologySource } from './model/graph';
import { groupByTopic, isAlarm } from './model/overview';
import { admittedTopology, httpTopologySource } from './model/topology';
import { formatDuration, STATUS_TEXT } from './model/format';
import { createOverviewFetcher, workflowHealthy } from './model/taskOverview';
import { readRoute, routeHash, type ObservatoryRoute } from './model/navigation';
import { readWorkbenchSelection, saveWorkbenchSelection, type WorkbenchSelection } from './model/terminal';

export function App({ topologySource }: { topologySource?: TopologySource }) {
  const [connection, setConnection] = useState({ config: { baseUrl: '', token: '' }, generation: 0 });
  // Changing the connection unmounts all evidence and aborts its requests.
  return <Observatory key={connection.generation} config={connection.config}
    onApply={(config) => {
      if (config.baseUrl !== connection.config.baseUrl && readRoute(window.location.hash).page === 'task') {
        window.history.replaceState(null, '', '#/panorama');
      }
      setConnection((old) => ({ config, generation: old.generation + 1 }));
    }}
    topologyOverride={topologySource} />;
}

function Observatory({ config, onApply, topologyOverride }: {
  config: ServiceConfig; onApply: (config: ServiceConfig) => void; topologyOverride?: TopologySource;
}) {
  const client = useMemo(() => new ServiceClient(config), [config]);
  const [route, setRoute] = useState(() => readRoute(window.location.hash));
  const [session, setSession] = useState<WorkbenchSelection | null>(() => config.baseUrl ? null : readWorkbenchSelection());
  const [topicFilter, setTopicFilter] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [reloadMessage, setReloadMessage] = useState('');
  const [reloading, setReloading] = useState(false);
  const reload = useRef<AbortController | null>(null);
  const statusFetcher = useMemo(() => (s: AbortSignal) => client.getStatus(s), [client]);
  const tasksFetcher = useMemo(() => createOverviewFetcher(client), [client]);
  const topicsFetcher = useMemo(() => (s: AbortSignal) => client.getTopics(s), [client]);
  const polledStatus = usePolling(statusFetcher, 5000, refresh);
  const tasks = usePolling(tasksFetcher, 3000);
  const topics = usePolling(topicsFetcher, 30000, refresh);
  const global = useGlobalStream(client);
  const now = useNow(true);
  const status = pickStatus(polledStatus.data, polledStatus.updatedAt, global.status, global.statusAt);
  const merged = useMemo(() => mergeTaskSummaries(tasks.data?.tasks ?? [], global.updates), [tasks.data, global.updates]);
  const lanes = useMemo(() => groupByTopic(merged, topics.data?.topics, status?.topics_summary)
    .filter((lane) => lane.topic.includes(topicFilter)), [merged, topics.data, status?.topics_summary, topicFilter]);
  const revision = status?.revision ?? topics.data?.revision;
  const topologySource = useMemo(() => topologyOverride ?? httpTopologySource(client), [topologyOverride, client, revision, status?.snapshot_id]);
  const error = polledStatus.error ?? tasks.error;
  const connected = Boolean(status && !polledStatus.error);
  const terminalPage = route.page === 'terminal';
  useEffect(() => {
    const sync = () => setRoute(readRoute(window.location.hash));
    window.addEventListener('hashchange', sync);
    window.addEventListener('popstate', sync);
    return () => {
      window.removeEventListener('hashchange', sync);
      window.removeEventListener('popstate', sync);
    };
  }, []);
  useEffect(() => { if (!config.baseUrl) saveWorkbenchSelection(session); }, [config.baseUrl, session]);
  useEffect(() => () => reload.current?.abort(), []);

  function navigate(next: ObservatoryRoute) {
    const hash = routeHash(next);
    if (window.location.hash !== hash) window.history.pushState(null, '', hash);
    setRoute(next);
  }

  async function reloadConfig() {
    if (reload.current) return;
    const controller = new AbortController();
    reload.current = controller;
    setReloading(true);
    setReloadMessage('');
    try {
      const result = await client.reload(controller.signal);
      if (controller.signal.aborted) return;
      const restart = result.restart_required?.join('、');
      setReloadMessage(`已重载 · revision ${result.revision}${restart ? ` · 需重启：${restart}` : ''}`);
    } catch (err) {
      if (controller.signal.aborted) return;
      const reason = err instanceof ApiError && err.code === 'RELOAD_REJECTED'
        ? '服务、Agent、流程或路由配置无效' : describeError(err);
      setReloadMessage(`重载失败：${reason}`);
    } finally {
      if (!controller.signal.aborted) {
        reload.current = null;
        setReloading(false);
        setRefresh(value => value + 1);
      }
    }
  }

  return <div className={`app${terminalPage ? ' workbench-app' : ''}`}>
    <header className="topbar">
      <h1>工作流</h1>
      <nav className="page-tabs" aria-label="工作台页面">
        <button aria-pressed={!terminalPage} onClick={() => navigate({ page: 'panorama' })}>全景观测</button>
        <button aria-pressed={terminalPage} onClick={() => navigate({ page: 'terminal' })}>任务工作台</button>
      </nav>
      <div className="topbar-actions">
        {reloadMessage && <span role="status" className="reload-message">{reloadMessage}</span>}
        <ConnectionBar config={config} onApply={onApply} error={polledStatus.error} connected={connected} />
        <button disabled={!connected || reloading} onClick={() => void reloadConfig()}>{reloading ? '重载中…' : '重载配置'}</button>
      </div>
    </header>
    {terminalPage ? <TerminalWorkbench client={client} tasks={merged} now={now} selection={session} onSelect={setSession}
      onLocate={taskId => navigate({ page: 'task', taskId, fromTerminal: true })} topologySource={topologySource} />
    : <>
    <StatusStrip status={status} error={error} alarms={merged.filter((t) => isAlarm(t.status)).length} feed={global.connection.state} />
    <main className="workspace">
      {route.page === 'task' ? <TaskDetail key={routeHash(route)} client={client} taskId={route.taskId}
        initialNode={route.nodeKey} summary={merged.find((t) => t.task_id === route.taskId)}
        topologySource={topologySource} now={now}
        backLabel={route.fromTerminal ? '返回工作台' : '返回全景'}
        onBack={() => navigate({ page: route.fromTerminal ? 'terminal' : 'panorama' })} /> : <>
        <div className="panorama-head"><div><h2>L1 · 多主题并发全景</h2><p className="muted">悬停异常节点预判影响，展开链路逐层定位。</p></div>
          <label>筛选 Topic <input value={topicFilter} onChange={(e) => setTopicFilter(e.target.value)} placeholder="全部主题" /></label>
        </div>
        {global.connection.state !== 'open' && <p className="feed-notice" role="status">全景流{global.connection.state === 'failed' ? '不可用' : '连接中'}，任务状态继续轮询；节点摘要可能滞后。</p>}
        <Panorama topologySource={topologySource} updatedAt={Object.fromEntries(Object.values(global.updates).map(update => [update.task_id, update.updated_at]))} lanes={lanes} configuredTopics={topics.error ? undefined : topics.data?.topics} now={now}
          live={global.connection.state === 'open'} onSelect={(taskId, nodeKey) => navigate({ page: 'task', taskId, nodeKey })} />
      </>}
    </main>
    </>}
  </div>;
}

function TaskDetail({ client, taskId, initialNode, summary, topologySource, now, onBack, backLabel }: {
  client: ServiceClient; taskId: string; initialNode?: string; summary?: TaskSummary;
  topologySource: TopologySource; now: number; onBack: () => void; backLabel: string;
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
  const snapshotId = summary?.snapshot_id ?? stream.events.find(event => event.kind === 'task.accepted')?.payload.snapshot_id;
  const skeleton = admittedTopology(topology, topic, snapshotId);
  const graph = useMemo(() => task ? buildTaskGraph(task, stream.events, skeleton, now) : null, [task, stream.events, skeleton, now]);
  const node = graph?.nodes.find((n) => n.key === selectedNode);
  const healthy = (summary?.status === task?.status ? summary?.workflow_healthy : undefined) ?? (task ? workflowHealthy(task) : undefined);
  return <section className="task-detail" aria-label="L2 主题链路详情">
    <div className="task-head"><button className="back" onClick={onBack}>← {backLabel}</button><h2>L2 · {topic ?? summary?.topic ?? '主题链路'}</h2>
      {task && <><span className={`pill s-${task.status}`}>{STATUS_TEXT[task.status] ?? task.status}</span>
        <span className="muted">耗时 {formatDuration(durationMs(task.started_at ?? task.accepted_at, task.ended_at, now))}</span><CancelButton client={client} task={task} /></>}
      <span className={`stream-state st-${stream.connection.state}`}>链路流 {stream.connection.state}</span>
    </div>
    {task && <WorkflowHealth healthy={healthy} agentFailed={healthy === true && task.status === 'failed' && task.failure?.stage === 'agent'} />}
    {topologyLoaded && !skeleton && <p className="feed-notice">缺少与本轮匹配的静态拓扑，仅显示已观察到的节点。</p>}
    {graph ? <div className={`detail-body ${node?.nodeRunId ? 'with-diagnostics' : ''}`}>
      <div className="dag-wrap"><TaskDag model={graph} selectedKey={selectedNode} onSelect={setSelectedNode} />
        {node && !node.nodeRunId && <p className="feed-notice">{node.key} · {STATUS_TEXT[node.status]}，尚未执行，无节点诊断证据。</p>}
      </div>
      {node?.nodeRunId && <DiagnosticsPanel key={node.nodeRunId} client={client} taskId={taskId} nodeRunId={node.nodeRunId}
        nodeKey={node.key} live={!isTerminal(task!.status)} onClose={() => setSelectedNode(null)} />}
    </div> : <p className="empty" role="status">{stream.connection.state === 'failed' ? `链路读取失败：${stream.connection.detail ?? '无法连接服务'}` : '正在读取主题链路…'}</p>}
  </section>;
}
