// UI-02：GET /stream 全局摘要流的状态归约，以及与 GET /tasks 轮询结果的合并。
// 全局流只推送活跃任务摘要与概览变化；终态历史仍以 GET /tasks 为准。
import type { GlobalStreamFrame, GlobalTaskUpdate, StatusOverview, TaskSummary } from '../api/types';
import { isTerminal } from '../api/types';

/** 保留的任务摘要上限，避免长时间运行时无界增长 */
export const MAX_TRACKED_UPDATES = 500;

type CachedUpdate = GlobalTaskUpdate & { polled?: Pick<TaskSummary, 'nodes' | 'workflow_healthy' | 'evaluation_status'> };

export interface GlobalStreamState {
  snapshotGeneration: number;
  page: TaskSummary[];
  status: StatusOverview | null;
  /** 收到最近一次 status 的本地时间（毫秒） */
  statusAt: number | null;
  updates: Record<string, CachedUpdate>;
  lastError: string | null;
}

export const initialGlobalState: GlobalStreamState = { snapshotGeneration: 0, page: [], status: null, statusAt: null, updates: {}, lastError: null };

function prune(updates: Record<string, CachedUpdate>, page: TaskSummary[]): Record<string, CachedUpdate> {
  const entries = Object.values(updates);
  if (entries.length <= MAX_TRACKED_UPDATES) return updates;
  const visible = new Set(page.map(task => task.task_id));
  entries.sort((a, b) => Number(visible.has(b.task_id)) - Number(visible.has(a.task_id))
    || b.updated_at.localeCompare(a.updated_at));
  return Object.fromEntries(entries.slice(0, MAX_TRACKED_UPDATES).map((u) => [u.task_id, u]));
}

function ahead(status: string, other: string): boolean {
  return !isTerminal(other) && (isTerminal(status) || (status === 'running' && other === 'accepted'));
}

function withPolledProgress(update: CachedUpdate, task: TaskSummary | undefined): CachedUpdate {
  if (!task) return update;
  const { nodes, workflow_healthy, evaluation_status, ...summary } = task;
  if (!ahead(task.status, update.status)) {
    if (task.status !== update.status || !isTerminal(task.status)) return update;
    return {
      ...update,
      polled: {
        evaluation_status,
        nodes: nodes ?? update.polled?.nodes,
        workflow_healthy: workflow_healthy ?? update.polled?.workflow_healthy,
      },
    };
  }
  return {
    ...summary, polled: { nodes, workflow_healthy, evaluation_status },
    snapshot_id: task.snapshot_id ?? update.snapshot_id,
    session_id: task.session_id ?? update.session_id,
    updated_at: task.ended_at ?? task.started_at ?? update.updated_at,
    failure_code: task.failure_code ?? null,
    failure_category: task.failure_category ?? null,
    active_node_keys: task.active_node_keys ?? [],
  };
}

function receiveUpdate(state: GlobalStreamState, update: GlobalTaskUpdate): CachedUpdate {
  const previous = state.updates[update.task_id];
  if (previous && ahead(previous.status, update.status)) return previous;
  const incoming = previous?.status === update.status && isTerminal(update.status)
    ? {
      ...previous, ...update,
      nodes: update.nodes ?? previous.nodes,
      workflow_healthy: update.workflow_healthy ?? previous.workflow_healthy,
    }
    : update;
  return withPolledProgress(incoming, state.page.find(task => task.task_id === update.task_id));
}

export function receiveTaskPage(state: GlobalStreamState, page: TaskSummary[], generation: number): GlobalStreamState {
  if (generation !== state.snapshotGeneration) return state;
  // Only SSE-tracked tasks retain progress outside the latest page; the same cache limit applies.
  const updates = { ...state.updates };
  for (const task of page) {
    const tracked = updates[task.task_id];
    if (tracked) updates[task.task_id] = withPolledProgress(tracked, task);
  }
  return { ...state, updates, page };
}

export function reduceGlobal(state: GlobalStreamState, frame: GlobalStreamFrame, now: number = Date.now()): GlobalStreamState {
  switch (frame.event) {
    case 'snapshot': {
      // 重连后的快照只含活跃任务：保留此前已知的终态摘要，覆盖活跃项
      const updates = Object.fromEntries(Object.entries(state.updates).filter(([, task]) => isTerminal(task.status)));
      for (const task of frame.data.tasks ?? []) updates[task.task_id] = receiveUpdate(state, task);
      const retained = prune(updates, state.page);
      return {
        snapshotGeneration: state.snapshotGeneration + 1,
        page: state.page.filter(task => isTerminal(task.status) || retained[task.task_id]),
        status: frame.data.status ?? state.status, statusAt: frame.data.status ? now : state.statusAt,
        updates: retained, lastError: null,
      };
    }
    case 'task_update':
      return { ...state, updates: prune({ ...state.updates, [frame.data.task_id]: receiveUpdate(state, frame.data) }, state.page), lastError: null };
    case 'status_update':
      return { ...state, status: frame.data, statusAt: now, lastError: null };
    case 'error':
      return { ...state, lastError: frame.data.error };
    default:
      return state;
  }
}

/**
 * 把全局流摘要叠加到 GET /tasks 结果上：
 * - 列表中已是终态的任务以列表为准（终态不可回退）；
 * - 其余任务用全局流的 status / failure_code / failure_category / active_node_keys 覆盖；
 * - 全局流中出现而列表尚未刷新到的任务追加为最小摘要。
 */
export function mergeTaskSummaries(page: TaskSummary[], updates: Record<string, CachedUpdate>): TaskSummary[] {
  const seen = new Set<string>();
  const merged = page.map((task) => {
    seen.add(task.task_id);
    const update = updates[task.task_id];
    if (!update || (task.status === 'running' && update.status === 'accepted')) return task;
    // A terminal list record must not lose its final node evidence to polling,
    // nor inherit an older running snapshot's health or node states.
    if (isTerminal(task.status)) {
      if (update.status !== task.status) return task;
      return {
        ...task,
        session_id: task.session_id ?? update.session_id,
        nodes: update.nodes ?? task.nodes ?? update.polled?.nodes,
        workflow_healthy: update.workflow_healthy ?? task.workflow_healthy ?? update.polled?.workflow_healthy,
        active_node_keys: [],
      };
    }
    return {
      ...task,
      session_id: task.session_id ?? update.session_id,
      status: update.status,
      evaluation_status: update.polled?.evaluation_status ?? task.evaluation_status,
      failure_code: update.failure_code ?? task.failure_code ?? null,
      failure_category: update.failure_category ?? task.failure_category ?? null,
      active_node_keys: isTerminal(update.status) ? [] : update.active_node_keys ?? [],
      nodes: update.nodes ?? update.polled?.nodes,
      workflow_healthy: update.workflow_healthy ?? update.polled?.workflow_healthy,
      ended_at: isTerminal(update.status) ? task.ended_at ?? update.updated_at : task.ended_at,
    };
  });
  for (const update of Object.values(updates)) {
    if (seen.has(update.task_id)) continue;
    const terminal = isTerminal(update.status);
    merged.push({
      task_id: update.task_id,
      topic: update.topic,
      snapshot_id: update.snapshot_id,
      session_id: update.session_id,
      status: update.status,
      accepted_at: update.accepted_at ?? update.updated_at,
      started_at: update.started_at ?? (update.status === 'accepted' ? null : update.updated_at),
      ended_at: update.ended_at ?? (terminal ? update.updated_at : null),
      evaluation_status: update.polled?.evaluation_status ?? 'not_configured',
      failure_code: update.failure_code,
      failure_category: update.failure_category,
      active_node_keys: terminal ? [] : update.active_node_keys ?? [],
      nodes: update.nodes ?? update.polled?.nodes,
      workflow_healthy: update.workflow_healthy ?? update.polled?.workflow_healthy,
    });
  }
  return merged;
}

/** 选择较新的概览：全局流推送与轮询结果按本地接收时间比较 */
export function pickStatus(
  polled: StatusOverview | null, polledAt: number | null,
  streamed: StatusOverview | null, streamedAt: number | null,
): StatusOverview | null {
  if (!streamed) return polled;
  if (!polled) return streamed;
  return (streamedAt ?? 0) >= (polledAt ?? 0) ? streamed : polled;
}
