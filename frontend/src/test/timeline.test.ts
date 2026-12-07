import { describe, expect, it } from 'vitest';
import { buildNodeTimeline, formatDuration } from '../model/timeline';
import { event, resetSeq } from './fixtures';

describe('buildNodeTimeline', () => {
  it('merges work events by work_id with queue_ns and execution_ns separation', () => {
    resetSeq();
    const events = [
      event('work.queued', { node_run_id: 'r1', work_id: 'w1', round_id: 1, at: '2026-12-07T10:00:00.000Z' }, { resource: 'io', stage: 'model', mode: 'async' }),
      event('work.admitted', { node_run_id: 'r1', work_id: 'w1', round_id: 1, at: '2026-12-07T10:00:00.120Z' }, { resource: 'io', stage: 'model', queue_ns: 120_000_000 }),
      event('work.finished', { node_run_id: 'r1', work_id: 'w1', round_id: 1, at: '2026-12-07T10:00:00.420Z' }, {
        resource: 'io', stage: 'model', status: 'succeeded', queue_ns: 120_000_000, dispatch_ns: 300_000_000, execution_ns: 280_000_000,
      }),
      event('work.admitted', { node_run_id: 'r1', work_id: 'w2', call_ref: 'c1', round_id: 1, at: '2026-12-07T10:00:00.430Z' }, { resource: 'cpu', stage: 'tool', queue_ns: 0 }),
      event('tool.error', { node_run_id: 'r1', call_ref: 'c1', round_id: 1, at: '2026-12-07T10:00:00.500Z' }, { tool_name: 'calc', error_type: 'ValueError' }),
      event('work.rejected', { node_run_id: 'r1', work_id: 'w3', call_ref: 'c2', round_id: 2, at: '2026-12-07T10:00:00.600Z' }, { resource: 'io', stage: 'tool', code: 'RESOURCE_BUSY' }),
    ];

    const tl = buildNodeTimeline(events, Date.parse('2026-12-07T10:00:01.000Z'));
    expect(tl.rounds).toEqual([1, 2]);
    expect(tl.toolCalls).toHaveLength(1);
    expect(tl.toolCalls[0]).toMatchObject({ callRef: 'c1', toolName: 'calc', ok: false });
    expect(tl.spans).toHaveLength(3);
    expect(tl.spans[0]).toMatchObject({ workId: 'w1', state: 'succeeded', queueMs: 120, executionMs: 280, dispatchMs: 300 });
    expect(tl.spans[1]).toMatchObject({ workId: 'w2', state: 'running', toolName: 'calc' });
    expect(tl.spans[2]).toMatchObject({ workId: 'w3', state: 'rejected' });
  });

  it('formats durations across units cleanly', () => {
    expect(formatDuration(null)).toBe('—');
    expect(formatDuration(0.4)).toBe('400µs');
    expect(formatDuration(8.5)).toBe('8.5ms');
    expect(formatDuration(240)).toBe('240ms');
    expect(formatDuration(3500)).toBe('3.50s');
    expect(formatDuration(75000)).toBe('1m15s');
  });
});
