// 与 task_service 现行 HTTP 契约对应的类型（docs/specs/deployment.md DEPLOY-006、
// docs/specs/task-execution.md TASK-003、docs/specs/event-query.md EVENT-002）。
// 后端新增字段一律按可选处理，保持向后兼容。

export type TaskStatus = 'accepted' | 'running' | 'succeeded' | 'failed' | 'interrupted' | 'cancelled';
export type NodeStatus = 'running' | 'succeeded' | 'failed' | 'interrupted' | 'cancelled';
export type EvaluationStatus = 'not_configured' | 'waiting' | 'pending' | 'succeeded' | 'error' | 'interrupted';

export interface TaskFailure {
  code: string;
  node_run_id?: string;
  node_key?: string;
  stage?: string;
  reason?: string;
  resource?: string;
  work_id?: string;
  category?: string;
  failure_category?: string;
  [key: string]: unknown;
}

export interface NodeRecord {
  task_id: string;
  node_run_id: string;
  node_key: string;
  parent_run_ids: string[];
  status: NodeStatus | string;
  started_at: string | null;
  ended_at: string | null;
  output?: unknown;
}

export interface TaskRecord {
  task_id: string;
  topic: string;
  status: TaskStatus | string;
  accepted_at: string;
  started_at: string | null;
  ended_at: string | null;
  result?: unknown;
  failure: TaskFailure | null;
  evaluation_status: EvaluationStatus | string;
  evaluation_receipt?: string | null;
  nodes: NodeRecord[];
}

export interface TaskSummary {
  task_id: string;
  topic: string;
  status: TaskStatus | string;
  accepted_at: string;
  started_at: string | null;
  ended_at: string | null;
  evaluation_status: EvaluationStatus | string;
  failure_code?: string | null;
  failure_category?: string | null;
}

export interface TaskPage {
  tasks: TaskSummary[];
  next_cursor: string | null;
}

export interface EventRecord {
  task_id: string;
  seq: number;
  node_run_id: string | null;
  call_ref: string | null;
  work_id: string | null;
  round_id: number | null;
  source: string;
  layer: string;
  kind: string;
  at: string;
  program: boolean;
  model: boolean;
  payload: Record<string, unknown>;
}

export interface EventPage {
  events: EventRecord[];
  next_after_seq: number;
}

export interface ResourceGauge {
  active: number;
  queued: number;
  active_limit: number;
  queue_limit: number;
}

export interface StatusOverview {
  active_tasks: number;
  agent_count: number;
  topic_count: number;
  revision: number;
  reload_at: string | null;
  last_reload: { at: string | null; status: string };
  io_limits: { active: number; queued: number };
  // OBS-01 向后兼容扩展（合入前缺省）
  resources?: { io?: ResourceGauge; cpu?: ResourceGauge };
  topics_summary?: Record<string, Partial<Record<string, number>>>;
}

export interface AgentSummary {
  name: string;
  model_ref?: string | null;
  tools?: string[];
  deferred_tools?: string[];
  middleware?: string[];
  skills?: string[];
}

export interface AgentsResponse {
  agents: AgentSummary[];
  revision: number;
}

export interface TopicsResponse {
  topics: string[];
  default_topic: string | null;
  revision: number;
}

export type ViewName = 'program' | 'model';

/** SSE 帧（GET /tasks/{id}/stream） */
export type StreamFrame =
  | { event: 'snapshot'; data: { task: TaskRecord; next_after_seq: number } }
  | { event: 'workflow'; id: number | null; data: EventRecord }
  | { event: 'terminal'; data: { task: TaskRecord; next_after_seq: number } }
  | { event: 'error'; data: { error: string } };

export const TERMINAL_STATUSES: ReadonlySet<string> = new Set(['succeeded', 'failed', 'interrupted', 'cancelled']);

export function isTerminal(status: string): boolean {
  return TERMINAL_STATUSES.has(status);
}
