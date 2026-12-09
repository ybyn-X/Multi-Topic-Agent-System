import { describe, expect, it } from 'vitest';
import { groupByTopic, resourceViews } from '../model/overview';
import { initialStreamState, reduceStream } from '../model/taskStream';
import { event, resetSeq, task } from './fixtures';

describe('overview grouping & resources', () => {
  it('groups Session turns chronologically, isolates Topics and falls back to task IDs without collisions', () => {
    const inputs = [
      { ...task({ task_id: 'two', status: 'running', accepted_at: '2026-12-09T10:01:00Z' }), session_id: 'shared' },
      { ...task({ task_id: 'one', status: 'succeeded', accepted_at: '2026-12-09T10:00:00Z' }), session_id: 'shared' },
      { ...task({ task_id: 'another' }), session_id: 'different' },
      task({ task_id: 'shared' }),
      { ...task({ task_id: 'standalone' }), session_id: null },
      { ...task({ task_id: 'other-topic', topic: 'other' }), session_id: 'shared' },
    ];
    const lanes = groupByTopic(inputs);
    const lane = lanes.find(l => l.topic === inputs[0].topic)!;
    expect(lane.sessions).toHaveLength(4);
    const session = lane.sessions.find(s => s.turns.length === 2)!;
    expect(session.turns.map(t => t.task_id)).toEqual(['one', 'two']);
    expect(session.latest.task_id).toBe('two');
    expect(lanes.find(l => l.topic === 'other')?.sessions).toHaveLength(1);
    expect(groupByTopic([...inputs].reverse())).toEqual(lanes);
  });

  it('groups by topic and pins alarming lanes & failed/interrupted tasks to the top', () => {
    const lanes = groupByTopic(
      [
        { task_id: 'a1', topic: 'alpha', status: 'succeeded', accepted_at: '2026-12-07T10:00:05Z', started_at: null, ended_at: null, evaluation_status: 'not_configured' },
        { task_id: 'z1', topic: 'zeta', status: 'running', accepted_at: '2026-12-07T10:00:06Z', started_at: null, ended_at: null, evaluation_status: 'not_configured' },
        { task_id: 'z2', topic: 'zeta', status: 'failed', accepted_at: '2026-12-07T10:00:01Z', started_at: null, ended_at: null, evaluation_status: 'not_configured', failure_code: 'RESOURCE_BUSY' },
        { task_id: 'z3', topic: 'zeta', status: 'interrupted', accepted_at: '2026-12-07T10:00:02Z', started_at: null, ended_at: null, evaluation_status: 'not_configured' },
      ],
      ['idle_topic'],
    );
    expect(lanes.map((l) => l.topic)).toEqual(['zeta', 'alpha', 'idle_topic']);
    expect(lanes[0].alarm).toBe(true);
    expect(lanes[0].tasks.map((t) => t.task_id)).toEqual(['z2', 'z3', 'z1']);
    expect(lanes[0].tasks[0].layer).toBe('resource');
    expect(lanes[0].tasks[1].layer).toBe('storage_host');
  });

  it('supports both MVP io_limits fallback and OBS-01 live resources', () => {
    const mvp = resourceViews({
      active_tasks: 2, agent_count: 2, topic_count: 2, revision: 1,
      reload_at: null, last_reload: { at: null, status: 'not_requested' },
      io_limits: { active: 4, queued: 8 },
    });
    expect(mvp).toEqual([{ name: 'io', active: null, queued: null, activeLimit: 4, queueLimit: 8, live: false }]);

    const live = resourceViews({
      active_tasks: 2, agent_count: 2, topic_count: 2, revision: 1,
      reload_at: null, last_reload: { at: null, status: 'succeeded' },
      io_limits: { active: 4, queued: 8 },
      resources: {
        io: { active: 3, queued: 2, active_limit: 4, queue_limit: 8 },
        cpu: { active: 1, queued: 0, active_limit: 2, queue_limit: 1 },
      },
    });
    expect(live).toHaveLength(2);
    expect(live[0]).toMatchObject({ name: 'io', active: 3, queued: 2, live: true });
    expect(live[1]).toMatchObject({ name: 'cpu', active: 1, queued: 0, live: true });
  });
});

describe('reduceStream', () => {
  it('advances node states incrementally from workflow events and deduplicates seq', () => {
    resetSeq();
    let s = reduceStream(initialStreamState, { event: 'snapshot', data: { task: task({ status: 'accepted', nodes: [] }), next_after_seq: 0 } });
    const e1 = event('task.started');
    const e2 = event('node.started', { node_run_id: 'r1' }, { node_key: 'step1', parent_run_ids: [] });
    const e3 = event('node.succeeded', { node_run_id: 'r1' });
    s = reduceStream(s, { event: 'workflow', id: e1.seq, data: e1 });
    s = reduceStream(s, { event: 'workflow', id: e2.seq, data: e2 });
    s = reduceStream(s, { event: 'workflow', id: e2.seq, data: e2 }); // duplicate
    expect(s.task?.status).toBe('running');
    expect(s.task?.nodes).toHaveLength(1);
    expect(s.task?.nodes[0].status).toBe('running');
    expect(s.events).toHaveLength(2);

    s = reduceStream(s, { event: 'workflow', id: e3.seq, data: e3 });
    expect(s.task?.nodes[0].status).toBe('succeeded');

    s = reduceStream(s, { event: 'terminal', data: { task: task({ status: 'succeeded' }), next_after_seq: e3.seq } });
    expect(s.terminal).toBe(true);
    expect(s.task?.status).toBe('succeeded');
  });
});
