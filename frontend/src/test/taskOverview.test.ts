import { describe, expect, it } from 'vitest';
import type { TaskSummary } from '../api/types';
import { createOverviewFetcher, workflowHealthy } from '../model/taskOverview';
import { node, task } from './fixtures';

describe('terminal overview hydration', () => {
  it('bounds concurrent reads, caches only current-page terminal node identities, and never retains results', async () => {
    let page: TaskSummary[] = Array.from({ length: 12 }, (_, i) => ({ ...task({ task_id: `t${i}`, status: 'failed' }), nodes: undefined }));
    page.push({ ...task({ task_id: 'active' }), nodes: undefined });
    let active = 0, peak = 0, reads = 0;
    const fetcher = createOverviewFetcher({
      async listTasks() { return { tasks: page, next_cursor: null }; },
      async getTask(id, signal) {
        expect(signal?.aborted).toBe(false); active++; peak = Math.max(peak, active); reads++;
        await new Promise((resolve) => setTimeout(resolve, 1)); active--;
        return task({ task_id: id, status: 'failed', failure: { code: 'NODE_FAILED', stage: 'agent' }, failure_category: 'agent_runtime',
          result: 'private result', nodes: [node('model', 'r1', 'failed', [], { output: 'private output' })] });
      },
    });
    const signal = new AbortController().signal;
    const first = await fetcher(signal);
    expect(peak).toBe(4); expect(reads).toBe(12);
    expect(first.tasks[0].nodes?.[0]).toMatchObject({ node_key: 'model', failure: { human_reason: '节点执行失败，展开查看根因', impact: 'task' } });
    expect(JSON.stringify(first)).not.toContain('private');
    await fetcher(signal); expect(reads).toBe(12);
    page = []; await fetcher(signal);
    page = [{ ...task({ task_id: 't0', status: 'failed' }), nodes: undefined }];
    await fetcher(signal); expect(reads).toBe(13);
  });

  it('attributes a program exception to its task on terminal hydration', async () => {
    const record = task({ status: 'failed', failure_category: 'orchestration',
      failure: { code: 'PROGRAM_FAILED', stage: 'program', node_run_id: 'r1' }, nodes: [node('read', 'r1', 'failed')] });
    const fetcher = createOverviewFetcher({
      async listTasks() { return { tasks: [record], next_cursor: null }; },
      async getTask() { return record; },
    });
    const result = await fetcher(new AbortController().signal);
    expect(result.tasks[0]).toMatchObject({ workflow_healthy: true,
      nodes: [{ failure: { impact: 'task', human_reason: '程序节点执行失败' } }] });
    expect(workflowHealthy({ ...record, failure: { code: 'PROGRAM_FAILED', stage: 'output' } })).toBe(false);
  });

  it('retries failed identity reads and respects aborted connections', async () => {
    let calls = 0;
    const summary = { ...task({ status: 'failed' }), nodes: undefined };
    const controller = new AbortController();
    const fetcher = createOverviewFetcher({
      async listTasks() { return { tasks: [summary], next_cursor: null }; },
      async getTask() { if (++calls === 1) throw new Error('offline'); controller.abort(); return task({ status: 'failed' }); },
    });
    expect((await fetcher(controller.signal)).tasks[0].nodes).toBeUndefined();
    await expect(fetcher(controller.signal)).rejects.toThrow();
    expect(calls).toBe(2);
  });

  it('matches service health semantics for binding, host and isolated Agent failures', () => {
    expect(workflowHealthy(task({ failure_category: 'orchestration' }))).toBe(false);
    expect(workflowHealthy(task({ failure_category: 'storage_host' }))).toBe(false);
    expect(workflowHealthy(task({ failure_category: 'agent_runtime', failure: { code: 'NODE_FAILED', stage: 'input' } }))).toBe(false);
    expect(workflowHealthy(task({ failure_category: 'agent_runtime', failure: { code: 'NODE_FAILED', stage: 'agent' } }))).toBe(true);
  });
});
