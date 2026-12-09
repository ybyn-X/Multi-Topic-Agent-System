import { describe, expect, it, vi } from 'vitest';
import { ApiError, ServiceClient, buildUrl } from '../api/client';
import type { StreamFrame } from '../api/types';
import { event, resetSeq, task } from './fixtures';

const TOKEN = 'secret-token-xyz';

function sseBody(chunks: string[], { close = true } = {}): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  let index = 0;
  return new ReadableStream({
    pull(controller) {
      if (index < chunks.length) {
        controller.enqueue(encoder.encode(chunks[index]));
        index += 1;
        return;
      }
      if (close) controller.close();
      else controller.error(new TypeError('network reset'));
    },
  });
}

const frame = (name: string, data: unknown, id?: number) => `${id !== undefined ? `id: ${id}\n` : ''}event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;

interface Call { url: string; headers: Record<string, string> }

describe('buildUrl', () => {
  it('joins base, path and query without trailing slashes', () => {
    expect(buildUrl('http://h:1/', '/tasks', { limit: 5, topic: 'a b', cursor: undefined })).toBe('http://h:1/tasks?limit=5&topic=a+b');
    expect(buildUrl('', '/status')).toBe('/status');
  });
});

describe('ServiceClient', () => {
  it('omits empty same-origin credentials for the list, status probe, and reload', async () => {
    const fetcher = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ revision: 2, reloaded: true }));
    const client = new ServiceClient({ baseUrl: '', token: '' }, fetcher);
    await client.listTerminals();
    await client.getStatus();
    await expect(client.reload()).resolves.toMatchObject({ revision: 2 });
    expect(fetcher.mock.calls.map(([url, init]) => [url, init?.method])).toEqual([
      ['/terminal/sessions', 'GET'], ['/status', 'GET'], ['/admin/reload', 'POST'],
    ]);
    for (const [, init] of fetcher.mock.calls) {
      expect(init?.headers).not.toHaveProperty('Authorization');
      expect(init?.body).toBeUndefined();
    }
  });

  it('sends the token only in the Authorization header', async () => {
    const calls: Call[] = [];
    const client = new ServiceClient({ baseUrl: '', token: TOKEN }, async (url, init) => {
      calls.push({ url, headers: init?.headers as Record<string, string> });
      return new Response(JSON.stringify({ tasks: [], next_cursor: null }), { status: 200 });
    });
    await client.listTasks({ limit: 100, status: 'failed' });
    expect(calls[0].url).toBe('/tasks?limit=100&status=failed');
    expect(calls[0].url).not.toContain(TOKEN);
    expect(calls[0].headers.Authorization).toBe(`Bearer ${TOKEN}`);
  });

  it('raises ApiError with the server error code', async () => {
    const client = new ServiceClient({ baseUrl: '', token: TOKEN }, async () => new Response(JSON.stringify({ error: 'STORE_UNAVAILABLE' }), { status: 503 }));
    await expect(client.getStatus()).rejects.toMatchObject({ status: 503, code: 'STORE_UNAVAILABLE' });
  });

  it('streams, resumes with Last-Event-ID after a drop, dedupes and stops on terminal', async () => {
    resetSeq();
    const e1 = event('task.started');
    const e2 = event('node.started', { node_run_id: 'r1' }, { node_key: 'a', parent_run_ids: [], is_join: false });
    const e3 = event('node.succeeded', { node_run_id: 'r1' });
    const calls: Call[] = [];
    let n = 0;
    const client = new ServiceClient({ baseUrl: 'http://svc', token: TOKEN }, async (url, init) => {
      calls.push({ url, headers: init?.headers as Record<string, string> });
      n += 1;
      if (n === 1) {
        return new Response(sseBody([frame('snapshot', { task: task(), next_after_seq: 0 }), frame('workflow', e1, 1), frame('workflow', e2, 2)], { close: false }), { status: 200 });
      }
      // 服务端从 Last-Event-ID 之后续传；这里故意重复 seq 2 以验证客户端去重
      return new Response(sseBody([
        frame('snapshot', { task: task(), next_after_seq: 2 }),
        frame('workflow', e2, 2),
        ': heartbeat\n\n',
        frame('workflow', e3, 3),
        frame('terminal', { task: task({ status: 'succeeded' }), next_after_seq: 3 }),
      ]), { status: 200 });
    });
    const frames: StreamFrame[] = [];
    const states: string[] = [];
    let beats = 0;
    await client.streamTask('t1', { onFrame: (f) => frames.push(f), onState: (s) => states.push(s), onHeartbeat: () => { beats += 1; } }, { retryBaseMs: 1 });

    expect(calls).toHaveLength(2);
    for (const call of calls) {
      expect(call.url).toBe('http://svc/tasks/t1/stream?view=program');
      expect(call.url).not.toContain(TOKEN);
      expect(call.headers.Authorization).toBe(`Bearer ${TOKEN}`);
    }
    expect(calls[0].headers['Last-Event-ID']).toBeUndefined();
    expect(calls[1].headers['Last-Event-ID']).toBe('2');
    const seqs = frames.filter((f) => f.event === 'workflow').map((f) => (f.event === 'workflow' ? f.data.seq : 0));
    expect(seqs).toEqual([1, 2, 3]);
    expect(frames[frames.length - 1].event).toBe('terminal');
    expect(states).toContain('reconnecting');
    expect(states[states.length - 1]).toBe('closed');
    expect(beats).toBe(1);
  });

  it('does not retry on 401', async () => {
    let n = 0;
    const client = new ServiceClient({ baseUrl: '', token: 'bad' }, async () => {
      n += 1;
      return new Response(JSON.stringify({ error: 'UNAUTHORIZED' }), { status: 401 });
    });
    await expect(client.streamTask('t1', { onFrame: () => {} }, { retryBaseMs: 1 })).rejects.toBeInstanceOf(ApiError);
    expect(n).toBe(1);
  });

  it('reconnects after an error frame and stops when aborted', async () => {
    const controller = new AbortController();
    let n = 0;
    const client = new ServiceClient({ baseUrl: '', token: TOKEN }, async () => {
      n += 1;
      if (n >= 2) controller.abort();
      return new Response(sseBody([frame('error', { error: 'STORE_UNAVAILABLE' })]), { status: 200 });
    });
    const errors: string[] = [];
    await client.streamTask('t1', { onFrame: (f) => { if (f.event === 'error') errors.push(f.data.error); } }, { retryBaseMs: 1, signal: controller.signal });
    expect(n).toBe(2);
    expect(errors[0]).toBe('STORE_UNAVAILABLE');
  });

  it('reads the static topic graph with an encoded topic and maps 404 to ApiError', async () => {
    const calls: Call[] = [];
    const graph = { topic: 'a b', revision: 3, requires_workspace: true, input_fields: { text: 'str' }, nodes: [], edges: [] };
    const client = new ServiceClient({ baseUrl: '', token: TOKEN }, async (url, init) => {
      calls.push({ url, headers: init?.headers as Record<string, string> });
      return url.includes('missing')
        ? new Response(JSON.stringify({ error: 'UNKNOWN_TOPIC' }), { status: 404 })
        : new Response(JSON.stringify(graph), { status: 200 });
    });
    await expect(client.getTopicGraph('a b')).resolves.toEqual(graph);
    expect(calls[0].url).toBe('/topics/a%20b/graph');
    expect(calls[0].headers.Authorization).toBe(`Bearer ${TOKEN}`);
    await expect(client.getTopicGraph('missing')).rejects.toMatchObject({ status: 404, code: 'UNKNOWN_TOPIC' });
  });

  it('cancels with POST, no body and the token only in the header', async () => {
    const calls: Array<Call & { method?: string; body?: unknown }> = [];
    const client = new ServiceClient({ baseUrl: 'http://svc', token: TOKEN }, async (url, init) => {
      calls.push({ url, headers: init?.headers as Record<string, string>, method: init?.method, body: init?.body });
      return url.includes('nope')
        ? new Response(JSON.stringify({ error: 'TASK_NOT_FOUND' }), { status: 404 })
        : new Response(JSON.stringify(task({ status: 'cancelled' })), { status: 200 });
    });
    const record = await client.cancelTask('t/1');
    expect(record.status).toBe('cancelled');
    expect(calls[0]).toMatchObject({ url: 'http://svc/tasks/t%2F1/cancel', method: 'POST' });
    expect(calls[0].body).toBeUndefined();
    expect(calls[0].url).not.toContain(TOKEN);
    expect(calls[0].headers.Authorization).toBe(`Bearer ${TOKEN}`);
    await expect(client.cancelTask('nope')).rejects.toMatchObject({ status: 404, code: 'TASK_NOT_FOUND' });
  });

  it('streams GET /stream frames and reconnects after EOF without Last-Event-ID', async () => {
    const controller = new AbortController();
    const calls: Call[] = [];
    const status = { active_tasks: 1, agent_count: 1, topic_count: 1, revision: 1, reload_at: null, last_reload: { at: null, status: 'not_requested' }, io_limits: { active: 4, queued: 8 } };
    const update = { task_id: 't1', topic: 'a', status: 'running', active_node_keys: ['n1'], failure_code: null, failure_category: null, updated_at: '2026-12-07T10:00:00Z' };
    let n = 0;
    const client = new ServiceClient({ baseUrl: '', token: TOKEN }, async (url, init) => {
      calls.push({ url, headers: init?.headers as Record<string, string> });
      n += 1;
      if (n >= 2) controller.abort();
      return new Response(sseBody([
        frame('snapshot', { tasks: [update], status }),
        ': heartbeat\n\n',
        frame('task_update', { ...update, status: 'failed', active_node_keys: [], failure_code: 'NODE_FAILED', failure_category: 'agent_runtime' }),
        frame('status_update', { ...status, active_tasks: 0 }),
        frame('unknown_kind', { ignored: true }),
      ]), { status: 200 });
    });
    const kinds: string[] = [];
    const states: string[] = [];
    let beats = 0;
    await client.streamGlobal({ onFrame: (f) => kinds.push(f.event), onState: (s) => states.push(s), onHeartbeat: () => { beats += 1; } }, { retryBaseMs: 1, signal: controller.signal });
    expect(calls.length).toBeGreaterThanOrEqual(1);
    for (const call of calls) {
      expect(call.url).toBe('/stream');
      expect(call.headers.Authorization).toBe(`Bearer ${TOKEN}`);
      expect(call.headers['Last-Event-ID']).toBeUndefined();
    }
    expect(kinds.slice(0, 3)).toEqual(['snapshot', 'task_update', 'status_update']);
    expect(beats).toBeGreaterThanOrEqual(1);
    expect(states).toContain('open');
  });

  it('does not retry the global stream on 401', async () => {
    let n = 0;
    const client = new ServiceClient({ baseUrl: '', token: 'bad' }, async () => {
      n += 1;
      return new Response(JSON.stringify({ error: 'UNAUTHORIZED' }), { status: 401 });
    });
    await expect(client.streamGlobal({ onFrame: () => {} }, { retryBaseMs: 1 })).rejects.toMatchObject({ status: 401 });
    expect(n).toBe(1);
  });
});
