// 任务级 DAG 模型：以 TaskRecord.nodes、node.started.parent_run_ids 与 workflow.edge
// 选路事件动态构图，并可叠加 TopologySource 提供的静态骨架（UI-02 默认注入
// GET /topics/{topic}/graph，见 model/topology.ts），用于呈现未命中分支对比。
import type { AgentSummary, EventRecord, NodeRecord, TaskRecord } from '../api/types';
import { attributeFailure, attributeTask, eventSignals, type Attribution, type EventSignal } from './attribution';

export interface StaticTopologyNode {
  node_key: string;
  agent_name?: string;
  agent_summary?: AgentSummary | null;
}

export interface StaticTopologyEdge {
  source: string;
  target: string;
  conditional: boolean;
}

export interface StaticTopology {
  snapshot_id?: string | null;
  topic: string;
  revision?: number;
  nodes: StaticTopologyNode[];
  edges: StaticTopologyEdge[];
}

/** 拓扑来源适配器。无静态骨架时返回 null（纯动态构图）。 */
export interface TopologySource {
  load(topic: string, signal?: AbortSignal): Promise<StaticTopology | null>;
}

export type GraphNodeStatus = 'pending' | 'running' | 'succeeded' | 'failed' | 'interrupted' | 'skipped' | 'blocked';
export type GraphEdgeStatus = 'pending' | 'active' | 'done' | 'skipped' | 'error' | 'blocked';

export interface GraphNode {
  key: string;
  status: GraphNodeStatus;
  nodeRunId: string | null;
  parentRunIds: string[];
  isJoin: boolean;
  startedAt: string | null;
  endedAt: string | null;
  durationMs: number | null;
  attribution: Attribution | null;
  signals: EventSignal[];
  agentName: string | null;
  /** 静态拓扑提供的 Agent 安全摘要 */
  agentSummary: AgentSummary | null;
}

export interface GraphEdge {
  id: string;
  source: string;
  target: string;
  status: GraphEdgeStatus;
  conditional: boolean;
  /** workflow.edge 选路依据（已在后端脱敏截断） */
  basis: string | null;
}

export interface GraphModel {
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export function durationMs(start: string | null, end: string | null, now: number = Date.now()): number | null {
  if (!start) return null;
  const s = Date.parse(start);
  if (Number.isNaN(s)) return null;
  const e = end ? Date.parse(end) : now;
  if (Number.isNaN(e)) return null;
  return Math.max(0, e - s);
}

function latestByKey(nodes: NodeRecord[]): Map<string, NodeRecord> {
  const map = new Map<string, NodeRecord>();
  for (const node of nodes) {
    const prev = map.get(node.node_key);
    if (!prev || (node.started_at ?? '') >= (prev.started_at ?? '')) map.set(node.node_key, node);
  }
  return map;
}

function nodeStatus(record: NodeRecord, taskStatus: string): GraphNodeStatus {
  if (record.status === 'running') {
    // TASK-007：节点历史仍为 running 不代表仍在执行，以任务终态为准
    if (taskStatus === 'interrupted' || taskStatus === 'cancelled') return 'interrupted';
    if (taskStatus === 'failed' || taskStatus === 'succeeded') return 'interrupted';
    return 'running';
  }
  if (record.status === 'succeeded') return 'succeeded';
  if (record.status === 'failed') return 'failed';
  if (record.status === 'interrupted' || record.status === 'cancelled') return 'interrupted';
  return 'pending';
}

export function buildTaskGraph(task: TaskRecord, events: EventRecord[], topology: StaticTopology | null = null, now: number = Date.now()): GraphModel {
  const terminal = ['succeeded', 'failed', 'interrupted', 'cancelled'].includes(task.status);
  const records = latestByKey(task.nodes ?? []);
  const runToKey = new Map<string, string>();
  for (const node of task.nodes ?? []) runToKey.set(node.node_run_id, node.node_key);

  const startedPayload = new Map<string, { parents: string[]; isJoin: boolean }>();
  const eventsByRun = new Map<string, EventRecord[]>();
  for (const event of events) {
    if (event.kind === 'node.started' && event.node_run_id) {
      const payload = event.payload as { node_key?: string; parent_run_ids?: string[]; is_join?: boolean };
      if (payload.node_key) runToKey.set(event.node_run_id, payload.node_key);
      startedPayload.set(event.node_run_id, { parents: payload.parent_run_ids ?? [], isJoin: Boolean(payload.is_join) });
    }
    if (event.node_run_id) {
      const list = eventsByRun.get(event.node_run_id) ?? [];
      list.push(event);
      eventsByRun.set(event.node_run_id, list);
    }
  }

  const taskAttribution = attributeTask(task);
  const nodes = new Map<string, GraphNode>();
  const ensure = (key: string, status: GraphNodeStatus): GraphNode => {
    let node = nodes.get(key);
    if (!node) {
      node = {
        key, status, nodeRunId: null, parentRunIds: [], isJoin: false, startedAt: null, endedAt: null,
        durationMs: null, attribution: null, signals: [], agentName: null, agentSummary: null,
      };
      nodes.set(key, node);
    }
    return node;
  };

  for (const staticNode of topology?.nodes ?? []) {
    const node = ensure(staticNode.node_key, terminal ? 'skipped' : 'pending');
    node.agentName = staticNode.agent_name ?? null;
    node.agentSummary = staticNode.agent_summary ?? null;
  }

  for (const [key, record] of records) {
    const node = ensure(key, 'pending');
    node.status = nodeStatus(record, task.status);
    node.nodeRunId = record.node_run_id;
    node.parentRunIds = record.parent_run_ids ?? [];
    node.isJoin = startedPayload.get(record.node_run_id)?.isJoin ?? node.parentRunIds.length > 1;
    node.startedAt = record.started_at;
    node.endedAt = record.ended_at;
    node.durationMs = durationMs(record.started_at, record.ended_at, now);
    node.signals = eventSignals(eventsByRun.get(record.node_run_id) ?? []);
    if (task.failure && task.status === 'failed' && (task.failure.node_run_id === record.node_run_id || (!task.failure.node_run_id && task.failure.node_key === key))) {
      node.attribution = attributeFailure(task.failure);
      node.status = 'failed';
    } else if (node.status === 'failed') {
      const signal = node.signals[node.signals.length - 1];
      node.attribution = signal
        ? { layer: signal.layer, code: signal.kind, nodeKey: key, nodeRunId: record.node_run_id, details: [], tone: 'failed' }
        : taskAttribution && { ...taskAttribution, nodeKey: key, nodeRunId: record.node_run_id };
    } else if (node.status === 'interrupted' && taskAttribution) {
      node.attribution = { ...taskAttribution, nodeKey: key, nodeRunId: record.node_run_id, tone: 'interrupted' };
    }
  }

  // 节点运行事件到达但 nodes 快照尚未刷新时，先以 running 呈现
  for (const [runId, info] of startedPayload) {
    const key = runToKey.get(runId);
    if (key && !records.has(key)) {
      const node = ensure(key, terminal ? 'interrupted' : 'running');
      if (node.status === 'pending' || node.status === 'skipped') node.status = terminal ? 'interrupted' : 'running';
      node.nodeRunId = runId;
      node.parentRunIds = info.parents;
      node.isJoin = info.isJoin;
    }
  }

  const edges = new Map<string, GraphEdge>();
  const putEdge = (source: string, target: string, patch: Partial<GraphEdge>) => {
    const id = `${source}->${target}`;
    const current = edges.get(id) ?? { id, source, target, status: 'pending' as GraphEdgeStatus, conditional: false, basis: null };
    edges.set(id, { ...current, ...patch });
  };

  for (const edge of topology?.edges ?? []) putEdge(edge.source, edge.target, { conditional: edge.conditional });

  for (const node of nodes.values()) {
    for (const parentRun of node.parentRunIds) {
      const parentKey = runToKey.get(parentRun);
      if (parentKey) putEdge(parentKey, node.key, {});
    }
  }

  for (const event of events) {
    const payload = event.payload as { source?: string; target?: string; selected?: boolean; basis?: string };
    if (!payload.source || !payload.target) continue;
    if (event.kind === 'workflow.edge') {
      ensure(payload.source, 'pending');
      const target = ensure(payload.target, payload.selected ? 'pending' : 'skipped');
      if (!payload.selected && target.status === 'pending') target.status = 'skipped';
      putEdge(payload.source, payload.target, {
        conditional: true,
        basis: typeof payload.basis === 'string' ? payload.basis : null,
        status: payload.selected ? 'done' : 'skipped',
      });
    } else if (event.kind === 'workflow.edge_error') {
      ensure(payload.source, 'pending');
      ensure(payload.target, terminal ? 'skipped' : 'pending');
      putEdge(payload.source, payload.target, { conditional: true, status: 'error' });
    }
  }

  // Failed ancestors block unexecuted descendants. Explicitly unselected
  // branches remain skipped, and cannot propagate a failure into a join.
  const blocked = new Set([...nodes.values()].filter((n) => n.status === 'failed' || n.status === 'interrupted').map((n) => n.key));
  for (const edge of edges.values()) if (edge.status === 'error') blocked.add(edge.target);
  let changed = true;
  while (changed) {
    changed = false;
    for (const edge of edges.values()) {
      if (edge.status === 'skipped' || !blocked.has(edge.source)) continue;
      const target = nodes.get(edge.target);
      if (target && !target.nodeRunId && !blocked.has(target.key)) {
        blocked.add(target.key);
        changed = true;
      }
    }
  }
  for (const key of blocked) {
    const node = nodes.get(key);
    if (node && !node.nodeRunId) node.status = 'blocked';
  }

  // 根据两端节点状态推导边状态
  for (const edge of edges.values()) {
    if (edge.status === 'skipped' || edge.status === 'error') continue;
    const target = nodes.get(edge.target);
    const source = nodes.get(edge.source);
    if (!target || !source) continue;
    if (target.status === 'running') edge.status = 'active';
    else if (target.status === 'succeeded' || target.status === 'failed' || target.status === 'interrupted') edge.status = 'done';
    else if (target.status === 'skipped') edge.status = 'skipped';
    else if (target.status === 'blocked') edge.status = 'blocked';
    else if (source.status === 'succeeded' && !terminal) edge.status = 'active';
    else edge.status = 'pending';
  }

  return { nodes: [...nodes.values()], edges: [...edges.values()] };
}
