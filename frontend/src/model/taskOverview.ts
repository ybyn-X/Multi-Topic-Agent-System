import type { ServiceClient } from '../api/client';
import { isTerminal, type TaskRecord, type TaskSummary } from '../api/types';

function programFailed(task: TaskRecord): boolean {
  return task.failure?.code === 'PROGRAM_FAILED' && task.failure.stage === 'program';
}

export function workflowHealthy(task: TaskRecord): boolean {
  if (programFailed(task)) return true;
  return !['orchestration', 'storage_host'].includes(task.failure_category ?? '')
    && !['input', 'output'].includes(task.failure?.stage ?? '');
}

/** Reopening the page has no terminal SSE history. Read node identities once,
 * with bounded concurrency, without fetching events or white-box contexts. */
export function createOverviewFetcher(client: Pick<ServiceClient, 'listTasks' | 'getTask'>) {
  const cache = new Map<string, Pick<TaskSummary, 'nodes' | 'workflow_healthy'>>();
  return async (signal: AbortSignal) => {
    const page = await client.listTasks({ limit: 100 }, signal);
    const retained = new Set(page.tasks.filter((t) => isTerminal(t.status)).map((t) => t.task_id));
    for (const key of cache.keys()) if (!retained.has(key)) cache.delete(key);
    const missing = page.tasks.filter((t) => isTerminal(t.status) && !cache.has(t.task_id));
    let cursor = 0;
    await Promise.all(Array.from({ length: Math.min(4, missing.length) }, async () => {
      while (!signal.aborted && cursor < missing.length) {
        const summary = missing[cursor++];
        try {
          const task = await client.getTask(summary.task_id, signal);
          if (signal.aborted || task.status !== summary.status) continue;
          const healthy = workflowHealthy(task);
          cache.set(task.task_id, {
            workflow_healthy: healthy,
            nodes: task.nodes.map((node) => {
              const status = node.status === 'running' ? task.status : node.status;
              const reason = programFailed(task) && task.failure?.node_run_id === node.node_run_id
                ? '程序节点执行失败' : '节点执行失败，展开查看根因';
              return {
                node_key: node.node_key, node_run_id: node.node_run_id, status,
                started_at: node.started_at, ended_at: node.ended_at,
                ...(status === 'failed' ? { failure: { unit: null, human_reason: reason, impact: healthy ? 'task' as const : 'workflow' as const } } : {}),
              };
            }),
          });
        } catch {
          // Keep the list usable; retry missing terminal identities on the next poll.
        }
      }
    }));
    signal.throwIfAborted();
    return { ...page, tasks: page.tasks.map((task) => ({ ...task, ...cache.get(task.task_id) })) };
  };
}
