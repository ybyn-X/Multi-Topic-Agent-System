import { describe, expect, it } from 'vitest';
import { ApiError } from '../api/client';
import type { GlobalTaskUpdate, StatusOverview, TaskSummary, TopicGraph } from '../api/types';
import { MAX_TRACKED_UPDATES, initialGlobalState, mergeTaskSummaries, pickStatus, receiveTaskPage, reduceGlobal } from '../model/globalStream';
import { buildTaskGraph } from '../model/graph';
import { groupByTopic } from '../model/overview';
import { admittedTopology, httpTopologySource, toStaticTopology } from '../model/topology';
import { task } from './fixtures';

const status = (patch: Partial<StatusOverview> = {}): StatusOverview => ({
  active_tasks: 1, agent_count: 2, topic_count: 2, revision: 1, reload_at: null,
  last_reload: { at: null, status: 'not_requested' }, io_limits: { active: 4, queued: 8 }, ...patch,
});

const update = (patch: Partial<GlobalTaskUpdate> = {}): GlobalTaskUpdate => ({
  task_id: 't1', topic: 'alpha', status: 'running', active_node_keys: ['n1'],
  failure_code: null, failure_category: null, updated_at: '2026-12-07T10:00:01Z', ...patch,
});

const summary = (patch: Partial<TaskSummary> = {}): TaskSummary => ({
  task_id: 't1', topic: 'alpha', status: 'running', accepted_at: '2026-12-07T10:00:00Z',
  started_at: '2026-12-07T10:00:00Z', ended_at: null, evaluation_status: 'not_configured', ...patch,
});

describe('reduceGlobal (GET /stream)', () => {
  it('applies snapshot, task_update, status_update and error frames', () => {
    let s = reduceGlobal(initialGlobalState, { event: 'snapshot', data: { tasks: [update()], status: status() } }, 100);
    expect(s.status?.active_tasks).toBe(1);
    expect(s.statusAt).toBe(100);
    expect(s.updates.t1.active_node_keys).toEqual(['n1']);

    s = reduceGlobal(s, { event: 'task_update', data: update({ status: 'failed', active_node_keys: [], failure_code: 'BINDING_ERROR', failure_category: 'orchestration' }) }, 200);
    expect(s.updates.t1.status).toBe('failed');

    s = reduceGlobal(s, { event: 'status_update', data: status({ active_tasks: 0, revision: 2 }) }, 300);
    expect(s.status?.revision).toBe(2);
    expect(s.statusAt).toBe(300);

    s = reduceGlobal(s, { event: 'error', data: { error: 'STORE_UNAVAILABLE' } }, 400);
    expect(s.lastError).toBe('STORE_UNAVAILABLE');
    expect(s.status?.revision).toBe(2);

    // 重连快照只含活跃任务：已知终态摘要保留
    s = reduceGlobal(s, { event: 'task_update', data: update({ task_id: 'ended-offline' }) });
    s = reduceGlobal(s, { event: 'snapshot', data: { tasks: [update({ task_id: 't2' })], status: status() } }, 500);
    expect(Object.keys(s.updates).sort()).toEqual(['t1', 't2']);
    expect(s.lastError).toBeNull();
  });

  it('bounds tracked updates', () => {
    let s = initialGlobalState;
    for (let i = 0; i < MAX_TRACKED_UPDATES + 20; i += 1) {
      s = reduceGlobal(s, { event: 'task_update', data: update({ task_id: `t${i}`, updated_at: `2026-12-07T10:${String(Math.floor(i / 60)).padStart(2, '0')}:${String(i % 60).padStart(2, '0')}Z` }) });
    }
    expect(Object.keys(s.updates)).toHaveLength(MAX_TRACKED_UPDATES);
    expect(s.updates.t0).toBeUndefined();
  });

  it('keeps final evidence for a visible stale page while evicting off-page updates', () => {
    let state = receiveTaskPage(initialGlobalState, [summary({ task_id: 'visible', status: 'accepted' })], 0);
    state = reduceGlobal(state, { event: 'task_update', data: update({ task_id: 'visible', status: 'succeeded', updated_at: '2026-12-06T00:00:00Z' }) });
    for (let i = 0; i < MAX_TRACKED_UPDATES; i++) {
      state = reduceGlobal(state, { event: 'task_update', data: update({ task_id: String(i) }) });
    }
    expect(mergeTaskSummaries(state.page, state.updates)[0].status).toBe('succeeded');
    expect(Object.keys(state.updates)).toHaveLength(MAX_TRACKED_UPDATES);
  });
});

describe('mergeTaskSummaries', () => {
  it('clears stale active rows on reconnect until a new task page supplies their final state', () => {
    let stream = reduceGlobal(initialGlobalState, { event: 'snapshot', data: { tasks: [], status: status() } });
    const pollGeneration = stream.snapshotGeneration;
    const accepted = summary({ status: 'accepted' });
    const historical = summary({ task_id: 'old', status: 'succeeded' });
    stream = receiveTaskPage(stream, [accepted, historical], pollGeneration);
    const visible = () => mergeTaskSummaries(stream.page, stream.updates);

    stream = reduceGlobal(stream, { event: 'task_update', data: update() });
    stream = reduceGlobal(stream, { event: 'task_update', data: update({ task_id: 'outside-page' }) });
    expect(visible()[0].status).toBe('running');
    stream = reduceGlobal(stream, { event: 'snapshot', data: { tasks: [], status: status({ active_tasks: 0 }) } });

    expect(visible()).toEqual([historical]);
    // A poll started before reconnect may deliver its active rows afterwards.
    stream = receiveTaskPage(stream, [summary({ status: 'running' }), historical], pollGeneration);
    expect(visible()).toEqual([historical]);
    const finalPage = [summary({ status: 'failed' }), historical, summary({ task_id: 'new' })];
    stream = receiveTaskPage(stream, finalPage, stream.snapshotGeneration);
    expect(visible()).toEqual(finalPage);
  });

  it('carries polled progress across page turnover and resists delayed lower states', () => {
    const accepted = update({ status: 'accepted', active_node_keys: [] });
    let state = reduceGlobal(initialGlobalState, { event: 'snapshot', data: { tasks: [accepted], status: status() } });
    const item = () => mergeTaskSummaries(state.page, state.updates).find(t => t.task_id === accepted.task_id);
    for (const task of [summary({ status: 'running' }), summary({ status: 'succeeded', evaluation_status: 'succeeded', ended_at: '2026-12-07T10:01:00Z' })]) {
      state = receiveTaskPage(state, [task], state.snapshotGeneration);
      expect(item()).toMatchObject({ status: task.status, ended_at: task.ended_at });
      state = receiveTaskPage(state, [summary({ task_id: 'newer' })], state.snapshotGeneration);
      expect(item()).toMatchObject({ status: task.status, ended_at: task.ended_at, evaluation_status: task.evaluation_status });
      state = reduceGlobal(state, { event: 'task_update', data: accepted });
      state = receiveTaskPage(state, [summary({ status: 'accepted' })], state.snapshotGeneration);
      expect(item()?.status).toBe(task.status);
    }
    expect(Object.keys(state.updates)).toEqual([accepted.task_id]);
  });

  it('retains polled terminal evidence off-page and prefers the matching SSE node detail', () => {
    const node = { node_key: 'n1', node_run_id: 'r1', status: 'failed', started_at: null, ended_at: null };
    const detail = { ...node, failure: { unit: 'model' as const, human_reason: 'quota', impact: 'task' as const } };
    const terminal = update({ status: 'failed', active_node_keys: [] });
    let state = reduceGlobal(initialGlobalState, { event: 'task_update', data: terminal });
    const page = [summary({ status: 'failed', evaluation_status: 'succeeded', nodes: [node], workflow_healthy: true })];
    state = receiveTaskPage(state, page, 0);
    state = receiveTaskPage(state, [], 0);
    expect(mergeTaskSummaries(state.page, state.updates)[0]).toMatchObject({ evaluation_status: 'succeeded', nodes: [node], workflow_healthy: true });
    state = reduceGlobal(state, { event: 'task_update', data: { ...terminal, nodes: [detail], workflow_healthy: false } });
    state = receiveTaskPage(state, page, 0);
    state = receiveTaskPage(state, [], 0);
    expect(mergeTaskSummaries(state.page, state.updates)[0]).toMatchObject({ evaluation_status: 'succeeded', nodes: [detail], workflow_healthy: false });
  });

  it('keeps the running poll when an older accepted frame remains cached', () => {
    const running = summary({ status: 'running' });
    expect(mergeTaskSummaries([running], { t1: update({ status: 'accepted' }) })).toEqual([running]);
  });

  it('overlays live updates, keeps terminal list entries and appends unseen tasks', () => {
    const merged = mergeTaskSummaries(
      [summary(), summary({ task_id: 'done', status: 'succeeded', ended_at: '2026-12-07T10:00:05Z' })],
      {
        t1: update({ status: 'failed', active_node_keys: [], failure_code: 'NODE_FAILED', failure_category: 'agent_runtime', updated_at: '2026-12-07T10:00:09Z' }),
        done: update({ task_id: 'done', status: 'running' }),
        fresh: update({ task_id: 'fresh', topic: 'beta', status: 'accepted', active_node_keys: [] }),
      },
    );
    const byId = Object.fromEntries(merged.map((t) => [t.task_id, t]));
    expect(byId.t1).toMatchObject({ status: 'failed', failure_category: 'agent_runtime', ended_at: '2026-12-07T10:00:09Z', active_node_keys: [] });
    expect(byId.done.status).toBe('succeeded');
    expect(byId.fresh).toMatchObject({ topic: 'beta', status: 'accepted', started_at: null, ended_at: null });
  });

  it('prefers the most recently received overview', () => {
    const polled = status({ revision: 1 });
    const streamed = status({ revision: 2 });
    expect(pickStatus(polled, 10, streamed, 20)?.revision).toBe(2);
    expect(pickStatus(polled, 30, streamed, 20)?.revision).toBe(1);
    expect(pickStatus(polled, 10, null, null)?.revision).toBe(1);
    expect(pickStatus(null, null, streamed, 5)?.revision).toBe(2);
  });
});

describe('topics_summary lane totals', () => {
  it('uses non-zero topics_summary counts and adds registered idle topics', () => {
    const lanes = groupByTopic([summary()], [], {
      alpha: { accepted: 0, running: 1, succeeded: 7, failed: 2, interrupted: 0, cancelled: 0 },
      idle: { accepted: 0, running: 0, succeeded: 0, failed: 0, interrupted: 0, cancelled: 0 },
    });
    const alpha = lanes.find((l) => l.topic === 'alpha');
    expect(alpha?.totals).toEqual({ running: 1, succeeded: 7, failed: 2 });
    expect(alpha?.counts).toEqual({ running: 1 });
    expect(lanes.find((l) => l.topic === 'idle')?.totals).toEqual({});
    expect(groupByTopic([summary()])[0].totals).toBeNull();
  });
});

describe('httpTopologySource (GET /topics/{topic}/graph)', () => {
  const graph: TopicGraph = {
    topic: 'flow', revision: 4, requires_workspace: false, input_fields: { text: 'str' },
    nodes: [
      { node_key: 'triage', agent_name: 'triage', agent_summary: { name: 'triage', model_ref: 'm', tools: ['t'] }, input_bindings: [], output_fields: ['lane'] },
      { node_key: 'express', agent_name: 'shipping', agent_summary: { name: 'shipping', tools: [] }, input_bindings: [], output_fields: [] },
      { node_key: 'manual', agent_name: 'desk', agent_summary: null, input_bindings: [], output_fields: [] },
    ],
    edges: [
      { source: 'triage', target: 'express', conditional: true },
      { source: 'triage', target: 'manual', conditional: true },
    ],
  };

  it('caches per topic, caches 404 as null and retries other failures', async () => {
    const calls: string[] = [];
    let flaky = true;
    const source = httpTopologySource({
      async getTopicGraph(topic) {
        calls.push(topic);
        if (topic === 'gone') throw new ApiError(404, 'UNKNOWN_TOPIC');
        if (topic === 'flaky' && flaky) { flaky = false; throw new ApiError(503, 'STORE_UNAVAILABLE'); }
        return { ...graph, topic };
      },
    });
    expect((await source.load('flow'))?.nodes.map((n) => n.node_key)).toEqual(['triage', 'express', 'manual']);
    await source.load('flow');
    expect(await source.load('gone')).toBeNull();
    expect(await source.load('gone')).toBeNull();
    expect(await source.load('flaky')).toBeNull();
    expect((await source.load('flaky'))?.topic).toBe('flaky');
    expect(calls).toEqual(['flow', 'gone', 'flaky', 'flaky']);
  });

  it('merges the static skeleton: unexecuted branches become skipped and nodes carry agent summaries', () => {
    const record = task({
      topic: 'flow', status: 'succeeded',
      nodes: [
        { task_id: 't', node_run_id: 'r1', node_key: 'triage', parent_run_ids: [], status: 'succeeded', started_at: '2026-12-07T10:00:00Z', ended_at: '2026-12-07T10:00:01Z' },
        { task_id: 't', node_run_id: 'r2', node_key: 'express', parent_run_ids: ['r1'], status: 'succeeded', started_at: '2026-12-07T10:00:01Z', ended_at: '2026-12-07T10:00:02Z' },
      ],
    });
    const topology = toStaticTopology({ ...graph, snapshot_id: 'revision-4' });
    for (const id of ['revision-3', undefined]) {
      const historical = buildTaskGraph(record, [], admittedTopology(topology, record.topic, id));
      expect(historical.nodes.map(node => node.key)).toEqual(['triage', 'express']);
      expect(historical.nodes.every(node => node.agentSummary === null)).toBe(true);
    }
    const model = buildTaskGraph(record, [], admittedTopology(topology, record.topic, 'revision-4'), Date.parse('2026-12-07T10:00:03Z'));
    const byKey = Object.fromEntries(model.nodes.map((n) => [n.key, n]));
    expect(byKey.manual.status).toBe('skipped');
    expect(byKey.express.agentName).toBe('shipping');
    expect(byKey.triage.agentSummary?.tools).toEqual(['t']);
    const manualEdge = model.edges.find((e) => e.target === 'manual');
    expect(manualEdge).toMatchObject({ conditional: true, status: 'skipped' });
    expect(model.edges.find((e) => e.target === 'express')?.status).toBe('done');
  });
});
