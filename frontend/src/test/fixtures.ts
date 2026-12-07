// 测试共用样例：贴合 task_service 实际 TaskRecord / EventRecord 结构。
import type { EventRecord, NodeRecord, TaskRecord } from '../api/types';

let seq = 0;
export function resetSeq() {
  seq = 0;
}

export function event(kind: string, patch: Partial<EventRecord> = {}, payload: Record<string, unknown> = {}): EventRecord {
  seq += 1;
  return {
    task_id: 't1',
    seq,
    node_run_id: null,
    call_ref: null,
    work_id: null,
    round_id: null,
    source: 'program',
    layer: 'workflow',
    kind,
    at: new Date(Date.UTC(2026, 11, 7, 10, 0, 0, seq * 100)).toISOString(),
    program: true,
    model: false,
    payload,
    ...patch,
  };
}

export function node(key: string, runId: string, status: string, parents: string[] = [], patch: Partial<NodeRecord> = {}): NodeRecord {
  return {
    task_id: 't1',
    node_run_id: runId,
    node_key: key,
    parent_run_ids: parents,
    status,
    started_at: '2026-12-07T10:00:00.000Z',
    ended_at: status === 'running' ? null : '2026-12-07T10:00:02.500Z',
    output: null,
    ...patch,
  };
}

export function task(patch: Partial<TaskRecord> = {}): TaskRecord {
  return {
    task_id: 't1',
    topic: 'review',
    status: 'running',
    accepted_at: '2026-12-07T09:59:59.000Z',
    started_at: '2026-12-07T10:00:00.000Z',
    ended_at: null,
    result: null,
    failure: null,
    evaluation_status: 'not_configured',
    evaluation_receipt: null,
    nodes: [],
    ...patch,
  };
}
