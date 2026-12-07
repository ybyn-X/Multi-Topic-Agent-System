import { describe, expect, it } from 'vitest';
import { buildTaskGraph, type StaticTopology } from '../model/graph';
import { layoutGraph } from '../model/layout';
import { event, node, resetSeq, task } from './fixtures';

describe('buildTaskGraph', () => {
  it('builds dynamic DAG from nodes and workflow.edge decisions including skipped branches and join', () => {
    resetSeq();
    const t = task({
      status: 'running',
      nodes: [
        node('triage', 'r1', 'succeeded'),
        node('branch_a', 'r2', 'succeeded', ['r1']),
        node('merge', 'r3', 'running', ['r2']),
      ],
    });
    const events = [
      event('node.started', { node_run_id: 'r1' }, { node_key: 'triage', parent_run_ids: [], is_join: false }),
      event('workflow.edge', { node_run_id: 'r1' }, { source: 'triage', target: 'branch_a', selected: true, basis: 'priority=high' }),
      event('workflow.edge', { node_run_id: 'r1' }, { source: 'triage', target: 'branch_b', selected: false, basis: 'priority!=low' }),
      event('node.started', { node_run_id: 'r3' }, { node_key: 'merge', parent_run_ids: ['r2'], is_join: true }),
    ];

    const graph = buildTaskGraph(t, events, null, Date.parse('2026-12-07T10:00:05.000Z'));
    const byKey = new Map(graph.nodes.map((n) => [n.key, n]));
    expect(byKey.get('triage')?.status).toBe('succeeded');
    expect(byKey.get('branch_a')?.status).toBe('succeeded');
    expect(byKey.get('branch_b')?.status).toBe('skipped');
    expect(byKey.get('merge')?.status).toBe('running');
    expect(byKey.get('merge')?.isJoin).toBe(true);

    const byEdge = new Map(graph.edges.map((e) => [e.id, e]));
    expect(byEdge.get('triage->branch_a')).toMatchObject({ status: 'done', conditional: true, basis: 'priority=high' });
    expect(byEdge.get('triage->branch_b')).toMatchObject({ status: 'skipped', conditional: true });
    expect(byEdge.get('branch_a->merge')).toMatchObject({ status: 'active' });

    const positions = layoutGraph(graph);
    expect(positions.size).toBe(4);
    expect(positions.get('triage')!.x).toBeLessThan(positions.get('merge')!.x);
  });

  it('marks failing nodes with exact 5-layer attribution for RESOURCE_BUSY, BINDING_ERROR and NODE_FAILED(stage=agent)', () => {
    const cases: Array<{ code: string; layer: string; extra?: Record<string, unknown> }> = [
      { code: 'RESOURCE_BUSY', layer: 'resource', extra: { resource: 'io', work_id: 'w1' } },
      { code: 'BINDING_ERROR', layer: 'orchestration', extra: { input_name: 'summary', source_node: 'prev', field: 'text' } },
      { code: 'NODE_FAILED', layer: 'agent_runtime', extra: { stage: 'agent', reason: 'RuntimeError' } },
    ];
    for (const c of cases) {
      const t = task({
        status: 'failed',
        failure: { code: c.code, node_key: 'worker', node_run_id: 'r9', ...c.extra },
        nodes: [node('worker', 'r9', 'failed')],
      });
      const graph = buildTaskGraph(t, []);
      const worker = graph.nodes.find((n) => n.key === 'worker')!;
      expect(worker.status).toBe('failed');
      expect(worker.attribution).toMatchObject({ layer: c.layer, code: c.code, tone: 'failed' });
    }
  });

  it('treats historical running nodes under an interrupted task as interrupted (TASK-007)', () => {
    const t = task({
      status: 'interrupted',
      nodes: [node('shipping', 'r1', 'running')],
    });
    const graph = buildTaskGraph(t, []);
    expect(graph.nodes[0].status).toBe('interrupted');
    expect(graph.nodes[0].attribution).toMatchObject({ layer: 'storage_host', code: 'INTERRUPTED', tone: 'interrupted' });
  });

  it('merges static topology skeleton when provided (OBS-01 adapter readiness)', () => {
    const topology: StaticTopology = {
      topic: 'review',
      nodes: [{ node_key: 'start', agent_name: 'a1' }, { node_key: 'unused', agent_name: 'a2' }],
      edges: [{ source: 'start', target: 'unused', conditional: true }],
    };
    const t = task({ status: 'succeeded', nodes: [node('start', 'r1', 'succeeded')] });
    const graph = buildTaskGraph(t, [], topology);
    expect(graph.nodes.find((n) => n.key === 'start')?.agentName).toBe('a1');
    expect(graph.nodes.find((n) => n.key === 'unused')?.status).toBe('skipped');
  });
});
