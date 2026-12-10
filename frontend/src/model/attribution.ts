// 5 层故障归因（阶段二方案 §1）：把任务失败、终态与事件映射到稳定分类。
// OBS-02 合入后若后端直接给出 category，则优先采用后端分类。
import type { EventRecord, TaskFailure, TaskRecord } from '../api/types';

export type FailureLayer = 'orchestration' | 'resource' | 'agent_runtime' | 'storage_host' | 'guardrail_eval' | 'unknown';

export const LAYER_LABELS: Record<FailureLayer, string> = {
  orchestration: '编排与数据流',
  resource: '并发与资源调度',
  agent_runtime: '节点适配与 Agent 执行',
  storage_host: '持久化与宿主生命周期',
  guardrail_eval: '执行保护与评估',
  unknown: '未归类',
};

export const LAYER_ORDER: FailureLayer[] = ['orchestration', 'resource', 'agent_runtime', 'storage_host', 'guardrail_eval'];

const CODE_LAYERS: Record<string, FailureLayer> = {
  BINDING_ERROR: 'orchestration',
  WORKFLOW_FAILED: 'orchestration',
  RESOURCE_BUSY: 'resource',
  CPU_WORKER_LOST: 'resource',
  CPU_UNAVAILABLE: 'resource',
  NODE_FAILED: 'agent_runtime',
  PROGRAM_FAILED: 'orchestration',
  STORE_UNAVAILABLE: 'storage_host',
  TASK_TIMEOUT: 'guardrail_eval',
  NODE_TIMEOUT: 'guardrail_eval',
  RECURSION_LIMIT_EXCEEDED: 'guardrail_eval',
  TOKEN_BUDGET_EXCEEDED: 'guardrail_eval',
  TASK_CANCELLED: 'guardrail_eval',
  CANCELLED: 'guardrail_eval',
  EVALUATION_FAILED: 'guardrail_eval',
};

const EVENT_LAYERS: Record<string, FailureLayer> = {
  'workflow.edge_error': 'orchestration',
  'work.rejected': 'resource',
  'tool.error': 'agent_runtime',
  'task.interrupted': 'storage_host',
  'evaluation.interrupted': 'storage_host',
  'evaluation.error': 'guardrail_eval',
  'task.cancelled': 'guardrail_eval',
};

/** 只展示这些已知的安全定位字段，未声明字段不进入界面。 */
const SAFE_DETAIL_KEYS = [
  'node_key', 'node_run_id', 'stage', 'reason', 'resource', 'mode', 'work_id', 'input_name', 'source_node', 'field',
  'failure_phase', 'active_limit', 'queue_limit', 'limit', 'elapsed_ms', 'budget', 'used',
] as const;

export interface Attribution {
  layer: FailureLayer;
  code: string;
  nodeKey: string | null;
  nodeRunId: string | null;
  details: Array<[string, string]>;
  /** 节点视觉：failed 红色脉冲 / interrupted 琥珀斜纹 */
  tone: 'failed' | 'interrupted';
}

function isLayer(value: unknown): value is FailureLayer {
  return typeof value === 'string' && (LAYER_ORDER as string[]).includes(value);
}

export function layerForCode(code: string | null | undefined): FailureLayer {
  if (!code) return 'unknown';
  return CODE_LAYERS[code] ?? 'unknown';
}

export function layerForEvent(kind: string): FailureLayer | null {
  return EVENT_LAYERS[kind] ?? null;
}

function safeDetails(failure: TaskFailure | Record<string, unknown>): Array<[string, string]> {
  const out: Array<[string, string]> = [];
  for (const key of SAFE_DETAIL_KEYS) {
    const value = (failure as Record<string, unknown>)[key];
    if (value === undefined || value === null || value === '') continue;
    if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
      out.push([key, String(value).slice(0, 128)]);
    }
  }
  return out;
}

export function attributeFailure(failure: TaskFailure): Attribution {
  const declared = failure.failure_category ?? failure.category;
  const layer = isLayer(declared) ? declared : layerForCode(failure.code);
  return {
    layer,
    code: failure.code,
    nodeKey: typeof failure.node_key === 'string' ? failure.node_key : null,
    nodeRunId: typeof failure.node_run_id === 'string' ? failure.node_run_id : null,
    details: safeDetails(failure),
    tone: 'failed',
  };
}

/** 任务级归因：failed 用 failure.code；interrupted 归宿主接管；cancelled 归执行保护；评估失败单列。 */
export function attributeTask(task: Pick<TaskRecord, 'status' | 'failure' | 'evaluation_status'>): Attribution | null {
  if (task.status === 'failed') {
    return attributeFailure(task.failure ?? { code: 'UNKNOWN' });
  }
  if (task.status === 'interrupted') {
    return { layer: 'storage_host', code: 'INTERRUPTED', nodeKey: null, nodeRunId: null, details: [], tone: 'interrupted' };
  }
  if (task.status === 'cancelled') {
    const failure = task.failure ?? { code: 'CANCELLED' };
    return { ...attributeFailure(failure), layer: 'guardrail_eval', tone: 'interrupted' };
  }
  if (task.evaluation_status === 'error') {
    return { layer: 'guardrail_eval', code: 'EVALUATION_FAILED', nodeKey: null, nodeRunId: null, details: [], tone: 'failed' };
  }
  return null;
}

/** 摘要级归因（列表只有 status 和可选 failure_code/category）。 */
export function attributeSummary(summary: { status: string; failure_code?: string | null; failure_category?: string | null; evaluation_status?: string }): FailureLayer | null {
  if (isLayer(summary.failure_category)) return summary.failure_category;
  if (summary.status === 'failed') return layerForCode(summary.failure_code ?? null);
  if (summary.status === 'interrupted') return 'storage_host';
  if (summary.status === 'cancelled') return 'guardrail_eval';
  if (summary.evaluation_status === 'error') return 'guardrail_eval';
  return null;
}

/** 节点诊断用：汇总一个节点执行相关的异常事件（工具错误、资源拒绝、选路错误）。 */
export interface EventSignal {
  layer: FailureLayer;
  kind: string;
  seq: number;
  label: string;
}

export function eventSignals(events: EventRecord[]): EventSignal[] {
  const out: EventSignal[] = [];
  for (const event of events) {
    const layer = layerForEvent(event.kind);
    if (!layer) continue;
    const payload = event.payload ?? {};
    let label = event.kind;
    if (event.kind === 'tool.error') label = `工具 ${String(payload.tool_name ?? '?')} 报错（${String(payload.error_type ?? '未知类型')}）`;
    else if (event.kind === 'work.rejected') label = `${String(payload.resource ?? '?')} 执行位已满：${String(payload.reason ?? '')}`;
    else if (event.kind === 'workflow.edge_error') label = `选路 ${String(payload.source)} → ${String(payload.target)} 失败：${String(payload.reason_code ?? '')}`;
    out.push({ layer, kind: event.kind, seq: event.seq, label });
  }
  return out;
}
