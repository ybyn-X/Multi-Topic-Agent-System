// Offline V1-03 demonstration. Only fabricated data; no model/API credentials.
import http from 'node:http';

const PORT = Number(process.env.MOCK_PORT || 8765);
const TOKEN = process.env.TASK_API_TOKEN || 'dev-token';
const terminal = (task) => ['failed', 'succeeded', 'cancelled', 'interrupted'].includes(task.status);
const now = () => new Date().toISOString();
const snapshotId = 'offline-demo';
const topics = ['review', 'shipping'];
const tasks = new Map();
const listeners = new Set();
let seq = 0;
for (const [id, topic] of [['quota-demo', 'review'], ['peer-demo', 'review'], ['shipping-demo', 'shipping']]) {
  tasks.set(id, {
    snapshot_id: snapshotId, task_id: id, topic, status: 'running', accepted_at: now(), started_at: now(), ended_at: null,
    evaluation_status: 'not_configured', failure: null, failure_category: null,
    nodes: [
      { task_id: id, node_key: 'prepare', node_run_id: `${id}-prepare`, parent_run_ids: [], status: 'succeeded', started_at: now(), ended_at: now() },
      { task_id: id, node_key: 'model', node_run_id: `${id}-model`, parent_run_ids: [`${id}-prepare`], status: 'running', started_at: now(), ended_at: null },
    ],
  });
}
const healthy = (task) => !['orchestration', 'storage_host'].includes(task.failure_category);
const identity = (node) => Object.fromEntries(['node_key', 'node_run_id', 'status', 'started_at', 'ended_at'].map((key) => [key, node[key]]));
const activity = (task) => ({
  snapshot_id: snapshotId, task_id: task.task_id, topic: task.topic, status: task.status, updated_at: task.ended_at || now(),
  active_node_keys: task.nodes.filter((n) => n.status === 'running').map((n) => n.node_key),
  workflow_healthy: healthy(task), failure_code: task.failure?.code ?? null, failure_category: task.failure_category,
  nodes: task.nodes.map((n) => ({ ...identity(n), ...(n.status === 'failed' ? { failure: { unit: 'model', human_reason: '模型额度耗尽', impact: 'task' } } : {}) })),
});
function status() {
  const states = ['accepted', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted'];
  return {
    active_tasks: [...tasks.values()].filter((t) => !terminal(t)).length, agent_count: 3, topic_count: topics.length,
    snapshot_id: snapshotId, revision: 1, reload_at: null, last_reload: { at: null, status: 'not_requested' }, io_limits: { active: 4, queued: 8 },
    resources: { io: { active: 2, queued: 0, active_limit: 4, queue_limit: 8 }, cpu: { active: 0, queued: 0, active_limit: 2, queue_limit: 4 } },
    topics_summary: Object.fromEntries(topics.map((topic) => [topic, Object.fromEntries(states.map((s) => [s, [...tasks.values()].filter((t) => t.topic === topic && t.status === s).length]))])),
  };
}
function diagnostics(task, node) {
  const failed = node.status === 'failed';
  const event = (kind, payload, seq) => ({ seq, kind, work_id: `w${seq}`, call_ref: null, payload });
  return {
    ...identity(node), task_id: task.task_id, topic: task.topic, workflow_healthy: healthy(task), queue_ns: 2_000_000, execution_ns: 120_000_000,
    units: Object.fromEntries(['prompt', 'tools', 'middleware', 'model'].map((unit) => [unit, { status: failed && unit === 'model' ? 'failed' : 'healthy', summary: failed && unit === 'model' ? '模型额度耗尽' : '运行正常' }])),
    failure_locator: failed ? { unit: 'model', arch_layer: ['step_engine', 'io_scheduler', 'llm_adapter'], code_location: 'agent_factory.step_engine:StepEngine.ainvoke', human_reason: '模型额度耗尽', error_type: 'RateLimitError', upstream_status: 429 } : null,
    steps: [
      { step_index: 1, queue_ns: 1_000_000, execution_ns: 60_000_000, events: [
        event('step.context', { system: '请读取报告。模拟凭据 [REDACTED]', messages: [{ role: 'user', content: '读取报告并总结' }], tools: [{ name: 'read_file', args_schema: { type: 'object', properties: { path: { type: 'string' } } } }] }, 1),
        event('model.output', { message: { content: '', tool_calls: [{ name: 'read_file', args: { path: '' }, id: 'c1' }] } }, 2),
        event('tool.error', { tool_name: 'read_file', error_type: 'ValueError', detail: 'path 字段不能为空' }, 3),
        event('tool.feedback', { tool_name: 'read_file', status: 'error', content: 'path 字段不能为空' }, 4),
      ] },
      { step_index: 2, queue_ns: 1_000_000, execution_ns: 60_000_000, events: [
        event('step.context', { system: '请读取报告。模拟凭据 [REDACTED]', messages: [{ role: 'tool', content: 'path 字段不能为空', tool_call_id: 'c1' }], tools: [{ name: 'read_file' }] }, 5),
        event(failed ? 'model.error' : 'model.output', failed ? { error_type: 'RateLimitError', detail: 'insufficient_quota' } : { message: { content: '报告已整理' } }, 6),
      ] },
    ],
  };
}
function finish(task, cancelled = false) {
  task.status = cancelled ? 'cancelled' : 'failed'; task.ended_at = now();
  const node = task.nodes[1]; node.status = task.status; node.ended_at = task.ended_at;
  task.failure = cancelled ? null : { code: 'NODE_FAILED', stage: 'agent', node_key: node.node_key, node_run_id: node.node_run_id };
  task.failure_category = cancelled ? 'guardrail_eval' : 'agent_runtime';
  for (const listener of listeners) listener(task);
}
const json = (res, code, data) => { res.writeHead(code, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' }); res.end(JSON.stringify(data)); };
function sse(req, res) {
  res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' });
  const beat = setInterval(() => res.write(': heartbeat\n\n'), 5000);
  req.on('close', () => clearInterval(beat));
  return (event, data) => res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
}
http.createServer((req, res) => {
  const url = new URL(req.url, `http://127.0.0.1:${PORT}`);
  if (url.pathname === '/health') return json(res, 200, { status: 'ready' });
  if (req.headers.authorization !== `Bearer ${TOKEN}`) return json(res, 401, { error: 'UNAUTHORIZED' });
  if (url.pathname === '/status') return json(res, 200, status());
  if (url.pathname === '/topics') return json(res, 200, { topics, revision: 1, default_topic: 'review' });
  if (url.pathname === '/tasks') return json(res, 200, { tasks: [...tasks.values()].map(({ nodes, failure, ...task }) => ({ ...task, failure_code: failure?.code ?? null })), next_cursor: null });
  const graph = url.pathname.match(/^\/topics\/([^/]+)\/graph$/);
  if (graph) {
    const topic = decodeURIComponent(graph[1]);
    if (!topics.includes(topic)) return json(res, 404, { error: 'UNKNOWN_TOPIC' });
    return json(res, 200, { topic, snapshot_id: snapshotId, revision: 1, nodes: ['prepare', 'model', 'publish'].map((node_key) => ({ node_key, agent_name: node_key })), edges: [{ source: 'prepare', target: 'model', conditional: false }, { source: 'model', target: 'publish', conditional: false }] });
  }
  if (url.pathname === '/stream') {
    const send = sse(req, res);
    send('snapshot', { tasks: [...tasks.values()].filter((t) => !terminal(t)).map(activity), status: status() });
    const listener = (task) => { send('task_update', activity(task)); send('status_update', status()); };
    listeners.add(listener); req.on('close', () => listeners.delete(listener));
    // Fail only after the browser has subscribed, matching production's active-only snapshot.
    const quotaTimer = setTimeout(() => { const task = tasks.get('quota-demo'); if (!terminal(task)) finish(task); }, 1500);
    req.on('close', () => clearTimeout(quotaTimer));
    return;
  }
  const match = url.pathname.match(/^\/tasks\/([^/]+)(.*)$/);
  if (match) {
    const task = tasks.get(decodeURIComponent(match[1]));
    if (!task) return json(res, 404, { error: 'TASK_NOT_FOUND' });
    const rest = match[2];
    if (!rest) return json(res, 200, task);
    const diag = rest.match(/^\/nodes\/([^/]+)\/diagnostics$/);
    if (diag) {
      const node = task.nodes.find((n) => n.node_run_id === decodeURIComponent(diag[1]));
      return node ? json(res, 200, diagnostics(task, node)) : json(res, 404, { error: 'NODE_NOT_FOUND' });
    }
    if (rest === '/cancel' && req.method === 'POST') { if (!terminal(task)) finish(task, true); return json(res, 200, task); }
    if (rest === '/stream') {
      const send = sse(req, res);
      send('snapshot', { task, next_after_seq: seq });
      if (terminal(task)) { send('terminal', { task, next_after_seq: seq }); return res.end(); }
      const listener = (changed) => { if (changed.task_id === task.task_id) { send('terminal', { task, next_after_seq: ++seq }); res.end(); } };
      listeners.add(listener); req.on('close', () => listeners.delete(listener));
      return;
    }
  }
  return json(res, 404, { error: 'NOT_FOUND' });
}).listen(PORT, '127.0.0.1', () => console.log(`Mock listening on http://127.0.0.1:${PORT}`));
