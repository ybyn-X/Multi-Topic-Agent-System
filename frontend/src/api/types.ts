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
  /** OBS-02 向后兼容派生字段 */
  failure_category?: string | null;
}

export interface TaskSummary {
  snapshot_id?: string | null;
  task_id: string;
  topic: string;
  session_id?: string | null;
  status: TaskStatus | string;
  accepted_at: string;
  started_at: string | null;
  ended_at: string | null;
  evaluation_status: EvaluationStatus | string;
  failure_code?: string | null;
  failure_category?: string | null;
  /** 来自全景流或详情补读的节点进度 */
  active_node_keys?: string[];
  nodes?: ProgressNode[];
  workflow_healthy?: boolean;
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
  snapshot_id?: string | null;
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
  tasks?: TaskSummary[];
  next_cursor?: string | null;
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

/** GET /topics/{topic}/graph（OBS-01，DEPLOY-006） */
export interface TopicGraphNode {
  node_key: string;
  agent_name?: string;
  program_name?: string;
  agent_summary?: AgentSummary | null;
  input_bindings?: Array<{ name: string; field: string; source_node: string | null }>;
  output_fields?: string[];
}

export interface TopicGraph {
  snapshot_id?: string | null;
  topic: string;
  revision: number;
  requires_workspace?: boolean;
  input_fields?: Record<string, string>;
  nodes: TopicGraphNode[];
  edges: Array<{ source: string; target: string; conditional: boolean }>;
}

/** GET /stream 的任务摘要（OBS-02） */
export interface GlobalTaskUpdate {
  snapshot_id?: string | null;
  task_id: string;
  topic: string;
  session_id?: string | null;
  accepted_at?: string;
  started_at?: string | null;
  ended_at?: string | null;
  status: TaskStatus | string;
  active_node_keys: string[];
  failure_code: string | null;
  failure_category: string | null;
  updated_at: string;
  nodes?: ProgressNode[];
  workflow_healthy?: boolean;
}

export type AgentUnit = 'prompt' | 'tools' | 'middleware' | 'model';

export interface ProgressNode {
  node_key: string;
  node_run_id: string;
  status: string;
  started_at: string | null;
  ended_at: string | null;
  failure?: { unit: AgentUnit | null; human_reason: string; impact: 'task' | 'workflow' };
}

export interface DiagnosticStep {
  step_index: number;
  queue_ns: number | null;
  execution_ns: number | null;
  events: Array<{
    seq: number;
    kind: string;
    work_id: string | null;
    call_ref: string | null;
    payload: Record<string, unknown>;
  }>;
}

export interface NodeDiagnostics extends ProgressNode {
  task_id: string;
  topic: string;
  workflow_healthy: boolean;
  queue_ns: number | null;
  execution_ns: number | null;
  units: Record<AgentUnit, { status: 'healthy' | 'failed' | 'unused'; summary: string }>;
  failure_locator: {
    unit: AgentUnit;
    arch_layer: string[];
    code_location: string;
    human_reason: string;
    error_type?: string;
    upstream_status?: unknown;
  } | null;
  steps: DiagnosticStep[];
}

/** SSE 帧（GET /stream） */
export type GlobalStreamFrame =
  | { event: 'snapshot'; data: { tasks: GlobalTaskUpdate[]; status: StatusOverview } }
  | { event: 'task_update'; data: GlobalTaskUpdate }
  | { event: 'status_update'; data: StatusOverview }
  | { event: 'error'; data: { error: string } };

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
