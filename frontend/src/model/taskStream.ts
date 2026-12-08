// 任务流状态归并：把 SSE 帧折叠为 {task, events, lastSeq}，按 seq 去重保持递增。
import type { EventRecord, StreamFrame, TaskRecord } from '../api/types';

export interface TaskStreamState {
  task: TaskRecord | null;
  events: EventRecord[];
  lastSeq: number;
  terminal: boolean;
  error: string | null;
}

export const initialStreamState: TaskStreamState = { task: null, events: [], lastSeq: 0, terminal: false, error: null };

/** 事件推进时轻量更新任务快照中的节点，使 DAG 在下一次快照前也能实时推进。 */
function applyEventToTask(task: TaskRecord | null, event: EventRecord): TaskRecord | null {
  if (!task) return task;
  const kind = event.kind;
  if (kind === 'task.started' && task.status === 'accepted') return { ...task, status: 'running', started_at: task.started_at ?? event.at };
  if (kind === 'node.started' && event.node_run_id) {
    if (task.nodes.some((n) => n.node_run_id === event.node_run_id)) return task;
    const payload = event.payload as { node_key?: string; parent_run_ids?: string[] };
    return {
      ...task,
      nodes: [...task.nodes, {
        task_id: task.task_id,
        node_run_id: event.node_run_id,
        node_key: payload.node_key ?? '?',
        parent_run_ids: payload.parent_run_ids ?? [],
        status: 'running',
        started_at: event.at,
        ended_at: null,
      }],
    };
  }
  if (['node.succeeded', 'node.failed', 'node.interrupted', 'node.cancelled'].includes(kind) && event.node_run_id) {
    const status = kind.slice('node.'.length);
    return {
      ...task,
      nodes: task.nodes.map((n) => (n.node_run_id === event.node_run_id && n.status === 'running' ? { ...n, status, ended_at: event.at } : n)),
    };
  }
  return task;
}

export function reduceStream(state: TaskStreamState, frame: StreamFrame): TaskStreamState {
  switch (frame.event) {
    case 'snapshot':
      return { ...state, task: frame.data.task, error: null, lastSeq: Math.max(state.lastSeq, frame.data.next_after_seq ?? 0) };
    case 'workflow': {
      const event = frame.data;
      if (event.seq <= state.lastSeq && state.events.some((e) => e.seq === event.seq)) return state;
      const events = state.events.length && state.events[state.events.length - 1].seq > event.seq
        ? [...state.events, event].sort((a, b) => a.seq - b.seq)
        : [...state.events, event];
      return { ...state, events, lastSeq: Math.max(state.lastSeq, event.seq), task: applyEventToTask(state.task, event) };
    }
    case 'terminal':
      return { ...state, task: frame.data.task, terminal: true, lastSeq: Math.max(state.lastSeq, frame.data.next_after_seq ?? 0) };
    case 'error':
      return { ...state, error: frame.data.error };
    default:
      return state;
  }
}
