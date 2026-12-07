import { useCallback, useEffect, useMemo, useState } from 'react';
import { ServiceClient, type ServiceConfig } from './api/client';
import type { AgentsResponse, StatusOverview, TaskPage, TopicsResponse } from './api/types';
import { isTerminal } from './api/types';
import { CancelButton } from './components/CancelButton';
import { ConnectionBar } from './components/ConnectionBar';
import { NodeDrawer } from './components/NodeDrawer';
import { StatusStrip } from './components/StatusStrip';
import { TaskDag } from './components/TaskDag';
import { TopicLanes } from './components/TopicLanes';
import { useGlobalStream, usePolling, useNow, useTaskStream } from './hooks/useService';
import { attributeTask, LAYER_LABELS } from './model/attribution';
import { mergeTaskSummaries, pickStatus } from './model/globalStream';
import { buildTaskGraph, type StaticTopology, type TopologySource } from './model/graph';
import { groupByTopic, isAlarm } from './model/overview';
import { httpTopologySource } from './model/topology';
import { formatDuration } from './model/timeline';
import { durationMs } from './model/graph';

const STATUS_POLL_MS = 5000;
const TASKS_POLL_MS = 3000;
const CATALOG_POLL_MS = 30000;

/** topologySource 仅供测试覆盖；默认按当前 revision 读取 GET /topics/{topic}/graph。 */
export function App({ topologySource: topologyOverride }: { topologySource?: TopologySource }) {
  const [config, setConfig] = useState<ServiceConfig>({ baseUrl: '', token: '' });
  const client = useMemo(() => (config.token ? new ServiceClient(config) : null), [config]);
  const [selectedTask, setSelectedTask] = useState<string | null>(null);
  const [selectedNode, setSelectedNode] = useState<string | null>(null);
  const [topicFilter, setTopicFilter] = useState('');

  const statusFetcher = useMemo(() => (client ? (s: AbortSignal) => client.getStatus(s) : null), [client]);
  const tasksFetcher = useMemo(() => (client ? (s: AbortSignal) => client.listTasks({ limit: 100 }, s) : null), [client]);
  const topicsFetcher = useMemo(() => (client ? (s: AbortSignal) => client.getTopics(s) : null), [client]);
  const agentsFetcher = useMemo(() => (client ? (s: AbortSignal) => client.getAgents(s) : null), [client]);

  const polledStatus = usePolling<StatusOverview>(statusFetcher, STATUS_POLL_MS);
  const tasks = usePolling<TaskPage>(tasksFetcher, TASKS_POLL_MS);
  const topics = usePolling<TopicsResponse>(topicsFetcher, CATALOG_POLL_MS);
  const agents = usePolling<AgentsResponse>(agentsFetcher, CATALOG_POLL_MS);
  const global = useGlobalStream(client);
  const statusData = pickStatus(polledStatus.data, polledStatus.updatedAt, global.status, global.statusAt);

  const stream = useTaskStream(client, selectedTask);
  const live = Boolean(stream.task && !isTerminal(stream.task.status));
  const now = useNow(true);

  // 静态拓扑按 revision 缓存：热重载后 revision 变化即重建来源并重新读取
  const revision = statusData?.revision ?? topics.data?.revision ?? null;
  const topologySource = useMemo<TopologySource | null>(
    () => topologyOverride ?? (client ? httpTopologySource(client) : null),
    [topologyOverride, client, revision],
  );
  const [topology, setTopology] = useState<StaticTopology | null>(null);
  const taskTopic = stream.task?.topic ?? null;
  useEffect(() => {
    setTopology(null);
    if (!taskTopic || !topologySource) return undefined;
    const controller = new AbortController();
    topologySource.load(taskTopic, controller.signal).then(
      (value) => { if (!controller.signal.aborted) setTopology(value); },
      () => { if (!controller.signal.aborted) setTopology(null); },
    );
    return () => controller.abort();
  }, [taskTopic, topologySource, stream.task?.task_id]);

  const mergedTasks = useMemo(() => mergeTaskSummaries(tasks.data?.tasks ?? [], global.updates), [tasks.data, global.updates]);
  const lanes = useMemo(() => {
    const all = groupByTopic(mergedTasks, topics.data?.topics ?? [], statusData?.topics_summary ?? null);
    return topicFilter ? all.filter((l) => l.topic.includes(topicFilter)) : all;
  }, [mergedTasks, topics.data, statusData?.topics_summary, topicFilter]);
  const alarms = mergedTasks.filter((t) => isAlarm(t.status)).length;

  const graph = useMemo(
    () => (stream.task ? buildTaskGraph(stream.task, stream.events, topology, now) : null),
    [stream.task, stream.events, topology, now],
  );
  const node = graph?.nodes.find((n) => n.key === selectedNode) ?? null;
  const agent = useMemo(() => {
    if (!node) return null;
    if (node.agentSummary) return node.agentSummary;
    const name = node.agentName ?? node.key;
    return agents.data?.agents.find((a) => a.name === name) ?? null;
  }, [agents.data, node]);
  const taskAttr = stream.task ? attributeTask(stream.task) : null;

  const selectTask = useCallback((id: string) => {
    setSelectedTask(id);
    setSelectedNode(null);
  }, []);

  const connectionError = client ? polledStatus.error ?? tasks.error : null;

  return (
    <div className="app">
      <header className="topbar">
        <h1>任务流观测台</h1>
        <ConnectionBar config={config} onApply={setConfig} error={connectionError} connected={Boolean(client && statusData && !polledStatus.error)} />
      </header>
      <StatusStrip status={statusData} error={client ? polledStatus.error : null} alarms={alarms} feed={client ? global.connection.state : undefined} />
      <main className="workspace">
        <aside className="sidebar">
          <div className="sidebar-head">
            <span>Topic × 并发任务</span>
            <input value={topicFilter} onChange={(e) => setTopicFilter(e.target.value)} placeholder="筛选 Topic" />
          </div>
          {client ? <TopicLanes lanes={lanes} selected={selectedTask} onSelect={selectTask} now={now} /> : (
            <div className="empty">输入服务令牌后点击「连接」。令牌只保存在本页内存，经 Authorization 头发送。</div>
          )}
        </aside>
        <section className="taskview">
          {stream.task ? (
            <>
              <div className={`task-head s-${stream.task.status}`}>
                <span className="task-head-id">{stream.task.task_id}</span>
                <span className="pill">{stream.task.topic}</span>
                <span className={`pill s-${stream.task.status}`}>{stream.task.status}</span>
                <span className="muted">耗时 {formatDuration(durationMs(stream.task.started_at ?? stream.task.accepted_at, stream.task.ended_at, now))}</span>
                <span className="muted">评估 {stream.task.evaluation_status}</span>
                {taskAttr && (
                  <span className={`layer-badge l-${taskAttr.layer}`}>{LAYER_LABELS[taskAttr.layer]} · {taskAttr.code}</span>
                )}
                <span className={`stream-state st-${stream.connection.state}`}>
                  SSE {stream.connection.state}{stream.connection.detail ? ` (${stream.connection.detail})` : ''} · seq {stream.lastSeq}
                  {live && stream.lastBeat ? ' · ♥' : ''}
                </span>
                {client && <CancelButton client={client} task={stream.task} />}
                {topology && <span className="muted" title="GET /topics/{topic}/graph">静态骨架 r{topology.revision ?? '—'}</span>}
              </div>
              {graph && <TaskDag model={graph} selectedKey={selectedNode} onSelect={setSelectedNode} />}
              {node && (
                <NodeDrawer node={node} events={stream.events} agent={agent} now={now} onClose={() => setSelectedNode(null)} />
              )}
            </>
          ) : (
            <div className="empty center">
              {selectedTask ? (stream.connection.state === 'failed' ? `无法订阅任务：${stream.connection.detail ?? ''}` : '正在订阅任务流…') : '从左侧选择任务查看实时 DAG 链路'}
            </div>
          )}
        </section>
      </main>
    </div>
  );
}
