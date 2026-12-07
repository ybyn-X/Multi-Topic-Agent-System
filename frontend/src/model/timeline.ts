// 节点诊断甘特：按 work_id 归并调度事件（RESOURCE-004），区分排队 queue_ns 与执行 execution_ns；
// 并按 call_ref / round_id 关联工具与模型轮次。
import type { EventRecord } from '../api/types';

export type WorkState = 'queued' | 'running' | 'succeeded' | 'failed' | 'rejected';

export interface WorkSpan {
  workId: string;
  resource: string;
  stage: string;
  mode: string;
  callRef: string | null;
  roundId: number | null;
  toolName: string | null;
  state: WorkState;
  /** 墙钟毫秒 */
  startMs: number;
  queueMs: number | null;
  dispatchMs: number | null;
  executionMs: number | null;
  /** 墙钟结束；进行中为 null */
  endMs: number | null;
}

export interface NodeTimeline {
  spans: WorkSpan[];
  originMs: number | null;
  /** 最远时间点（含进行中按 now 计算） */
  extentMs: number;
  rounds: number[];
  toolCalls: Array<{ callRef: string; toolName: string | null; ok: boolean; seq: number }>;
}

const ns = (value: unknown): number | null => (typeof value === 'number' && Number.isFinite(value) ? value / 1e6 : null);

export function buildNodeTimeline(events: EventRecord[], now: number = Date.now()): NodeTimeline {
  const spans = new Map<string, WorkSpan>();
  const toolNames = new Map<string, string>();
  const rounds = new Set<number>();
  const toolCalls: NodeTimeline['toolCalls'] = [];

  for (const event of events) {
    if (event.round_id !== null && event.round_id !== undefined) rounds.add(event.round_id);
    const payload = event.payload ?? {};
    if ((event.kind === 'tool.result' || event.kind === 'tool.error') && event.call_ref) {
      const toolName = typeof payload.tool_name === 'string' ? payload.tool_name : null;
      if (toolName) toolNames.set(event.call_ref, toolName);
      toolCalls.push({ callRef: event.call_ref, toolName, ok: event.kind === 'tool.result', seq: event.seq });
    }
    if (!event.work_id || !event.kind.startsWith('work.')) continue;
    const at = Date.parse(event.at);
    if (Number.isNaN(at)) continue;
    let span = spans.get(event.work_id);
    if (!span) {
      span = {
        workId: event.work_id,
        resource: String(payload.resource ?? '?'),
        stage: String(payload.stage ?? '?'),
        mode: String(payload.mode ?? ''),
        callRef: event.call_ref,
        roundId: event.round_id,
        toolName: null,
        state: 'queued',
        startMs: at,
        queueMs: null,
        dispatchMs: null,
        executionMs: null,
        endMs: null,
      };
      spans.set(event.work_id, span);
    }
    span.startMs = Math.min(span.startMs, at);
    switch (event.kind) {
      case 'work.queued':
        span.state = 'queued';
        break;
      case 'work.admitted':
        span.state = 'running';
        span.queueMs = ns(payload.queue_ns);
        break;
      case 'work.rejected':
        span.state = 'rejected';
        span.endMs = at;
        break;
      case 'work.finished': {
        span.state = payload.status === 'succeeded' ? 'succeeded' : 'failed';
        span.queueMs = ns(payload.queue_ns);
        span.dispatchMs = ns(payload.dispatch_ns);
        span.executionMs = ns(payload.execution_ns);
        span.endMs = at;
        const total = (span.queueMs ?? 0) + (span.dispatchMs ?? 0);
        if (total > 0) span.startMs = Math.min(span.startMs, at - total);
        break;
      }
      default:
        break;
    }
  }

  const list = [...spans.values()].sort((a, b) => a.startMs - b.startMs);
  for (const span of list) if (span.callRef) span.toolName = toolNames.get(span.callRef) ?? null;
  const originMs = list.length ? list[0].startMs : null;
  const extentMs = list.reduce((max, span) => Math.max(max, span.endMs ?? now), originMs ?? 0);
  return { spans: list, originMs, extentMs, rounds: [...rounds].sort((a, b) => a - b), toolCalls };
}

export function formatDuration(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return '—';
  if (ms < 1) return `${(ms * 1000).toFixed(0)}µs`;
  if (ms < 1000) return `${ms.toFixed(ms < 10 ? 1 : 0)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)}s`;
  const m = Math.floor(ms / 60_000);
  const s = Math.round((ms % 60_000) / 1000);
  return `${m}m${s.toString().padStart(2, '0')}s`;
}
