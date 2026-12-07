// 本地模拟 task_service（无第三方依赖），用于离线开发和验收 UI-01。
// 覆盖：Bearer 鉴权、多 Topic 并发任务、SSE 增量推送与 Last-Event-ID 续传、
// 以及 RESOURCE_BUSY / BINDING_ERROR / NODE_FAILED(stage=agent) / interrupted 四类故障样例。
import http from 'node:http';

const PORT = Number(process.env.MOCK_PORT || 8765);
const TOKEN = process.env.TASK_API_TOKEN || 'dev-token';

const AGENTS = [
  { name: 'triage', model_ref: 'openai:gpt-4o-mini', tools: ['route_lookup'], deferred_tools: [], middleware: ['io_limit'], skills: ['routing'] },
  { name: 'shipping', model_ref: 'openai:gpt-4o-mini', tools: ['calc_freight'], deferred_tools: ['customs_rate'], middleware: ['io_limit', 'tool_error'], skills: ['freight'] },
  { name: 'reviewer', model_ref: 'openai:gpt-4o', tools: ['policy_check'], deferred_tools: [], middleware: ['io_limit'], skills: ['audit'] },
];

const nowIso = (offsetMs = 0) => new Date(Date.now() + offsetMs).toISOString();

function makeEvent(taskId, seq, kind, patch = {}, payload = {}) {
  return {
    task_id: taskId,
    seq,
    node_run_id: null,
    call_ref: null,
    work_id: null,
    round_id: null,
    source: 'program',
    layer: 'workflow',
    kind,
    at: nowIso(),
    program: true,
    model: false,
    payload,
    ...patch,
  };
}

// 预置多主题样例任务
const tasks = new Map();
const events = new Map();

function seedTask(record, taskEvents) {
  tasks.set(record.task_id, record);
  events.set(record.task_id, taskEvents);
}

// 1. 实时推进中的多节点条件分支任务（live）
const liveId = 'task-live-0001';
seedTask(
  {
    task_id: liveId,
    topic: 'shipping',
    status: 'running',
    accepted_at: nowIso(-4000),
    started_at: nowIso(-3500),
    ended_at: null,
    result: null,
    failure: null,
    evaluation_status: 'not_configured',
    evaluation_receipt: null,
    nodes: [
      { task_id: liveId, node_run_id: 'live-r1', node_key: 'triage', parent_run_ids: [], status: 'succeeded', started_at: nowIso(-3400), ended_at: nowIso(-2100), output: { lane: 'express' } },
      { task_id: liveId, node_run_id: 'live-r2', node_key: 'shipping', parent_run_ids: ['live-r1'], status: 'running', started_at: nowIso(-2000), ended_at: null, output: null },
    ],
  },
  [
    makeEvent(liveId, 1, 'task.accepted', { at: nowIso(-4000) }),
    makeEvent(liveId, 2, 'task.started', { at: nowIso(-3500) }),
    makeEvent(liveId, 3, 'node.started', { node_run_id: 'live-r1', at: nowIso(-3400) }, { node_key: 'triage', parent_run_ids: [], is_join: false }),
    makeEvent(liveId, 4, 'work.queued', { node_run_id: 'live-r1', work_id: 'w-live-1', round_id: 1, at: nowIso(-3350) }, { resource: 'io', stage: 'model', mode: 'async' }),
    makeEvent(liveId, 5, 'work.finished', { node_run_id: 'live-r1', work_id: 'w-live-1', round_id: 1, at: nowIso(-2200) }, { resource: 'io', stage: 'model', status: 'succeeded', queue_ns: 150_000_000, dispatch_ns: 1_000_000_000, execution_ns: 950_000_000 }),
    makeEvent(liveId, 6, 'node.succeeded', { node_run_id: 'live-r1', at: nowIso(-2100) }),
    makeEvent(liveId, 7, 'workflow.edge', { node_run_id: 'live-r1', at: nowIso(-2050) }, { source: 'triage', target: 'shipping', selected: true, basis: 'order_type=freight' }),
    makeEvent(liveId, 8, 'workflow.edge', { node_run_id: 'live-r1', at: nowIso(-2040) }, { source: 'triage', target: 'manual_desk', selected: false, basis: 'auto_routed' }),
    makeEvent(liveId, 9, 'node.started', { node_run_id: 'live-r2', at: nowIso(-2000) }, { node_key: 'shipping', parent_run_ids: ['live-r1'], is_join: false }),
    makeEvent(liveId, 10, 'work.admitted', { node_run_id: 'live-r2', work_id: 'w-live-2', call_ref: 'c-freight', round_id: 1, at: nowIso(-1800) }, { resource: 'io', stage: 'tool', queue_ns: 80_000_000 }),
  ],
);

// 2. RESOURCE_BUSY（resource 层）
const busyId = 'task-busy-0002';
seedTask(
  {
    task_id: busyId,
    topic: 'shipping',
    status: 'failed',
    accepted_at: nowIso(-12000),
    started_at: nowIso(-11800),
    ended_at: nowIso(-11200),
    result: null,
    failure: { code: 'RESOURCE_BUSY', node_key: 'shipping', node_run_id: 'busy-r1', resource: 'io', stage: 'model', work_id: 'w-busy-1', reason: 'queue_full', active_limit: 4, queue_limit: 8 },
    evaluation_status: 'not_configured',
    evaluation_receipt: null,
    nodes: [
      { task_id: busyId, node_run_id: 'busy-r1', node_key: 'shipping', parent_run_ids: [], status: 'failed', started_at: nowIso(-11700), ended_at: nowIso(-11200), output: null },
    ],
  },
  [
    makeEvent(busyId, 1, 'node.started', { node_run_id: 'busy-r1', at: nowIso(-11700) }, { node_key: 'shipping', parent_run_ids: [], is_join: false }),
    makeEvent(busyId, 2, 'work.rejected', { node_run_id: 'busy-r1', work_id: 'w-busy-1', at: nowIso(-11300) }, { resource: 'io', stage: 'model', code: 'RESOURCE_BUSY', reason: 'queue_full' }),
    makeEvent(busyId, 3, 'node.failed', { node_run_id: 'busy-r1', at: nowIso(-11200) }),
  ],
);

// 3. BINDING_ERROR（orchestration 层）
const bindId = 'task-bind-0003';
seedTask(
  {
    task_id: bindId,
    topic: 'audit',
    status: 'failed',
    accepted_at: nowIso(-20000),
    started_at: nowIso(-19800),
    ended_at: nowIso(-18900),
    result: null,
    failure: { code: 'BINDING_ERROR', node_key: 'reviewer', node_run_id: 'bind-r2', input_name: 'freight_quote', source_node: 'shipping', field: 'amount' },
    evaluation_status: 'not_configured',
    evaluation_receipt: null,
    nodes: [
      { task_id: bindId, node_run_id: 'bind-r1', node_key: 'shipping', parent_run_ids: [], status: 'succeeded', started_at: nowIso(-19700), ended_at: nowIso(-19100), output: {} },
      { task_id: bindId, node_run_id: 'bind-r2', node_key: 'reviewer', parent_run_ids: ['bind-r1'], status: 'failed', started_at: nowIso(-19050), ended_at: nowIso(-18900), output: null },
    ],
  },
  [
    makeEvent(bindId, 1, 'node.started', { node_run_id: 'bind-r1', at: nowIso(-19700) }, { node_key: 'shipping', parent_run_ids: [], is_join: false }),
    makeEvent(bindId, 2, 'node.succeeded', { node_run_id: 'bind-r1', at: nowIso(-19100) }),
    makeEvent(bindId, 3, 'node.started', { node_run_id: 'bind-r2', at: nowIso(-19050) }, { node_key: 'reviewer', parent_run_ids: ['bind-r1'], is_join: false }),
    makeEvent(bindId, 4, 'node.failed', { node_run_id: 'bind-r2', at: nowIso(-18900) }),
  ],
);

// 4. NODE_FAILED(stage=agent)（agent_runtime 层）
const nodeFailId = 'task-nodefail-0004';
seedTask(
  {
    task_id: nodeFailId,
    topic: 'audit',
    status: 'failed',
    accepted_at: nowIso(-25000),
    started_at: nowIso(-24800),
    ended_at: nowIso(-23500),
    result: null,
    failure: { code: 'NODE_FAILED', node_key: 'reviewer', node_run_id: 'nf-r1', stage: 'agent', reason: 'RuntimeError' },
    evaluation_status: 'not_configured',
    evaluation_receipt: null,
    nodes: [
      { task_id: nodeFailId, node_run_id: 'nf-r1', node_key: 'reviewer', parent_run_ids: [], status: 'failed', started_at: nowIso(-24700), ended_at: nowIso(-23500), output: null },
    ],
  },
  [
    makeEvent(nodeFailId, 1, 'node.started', { node_run_id: 'nf-r1', at: nowIso(-24700) }, { node_key: 'reviewer', parent_run_ids: [], is_join: false }),
    makeEvent(nodeFailId, 2, 'tool.error', { node_run_id: 'nf-r1', call_ref: 'c-pol', round_id: 1, at: nowIso(-23800) }, { tool_name: 'policy_check', error_type: 'RuntimeError' }),
    makeEvent(nodeFailId, 3, 'node.failed', { node_run_id: 'nf-r1', at: nowIso(-23500) }),
  ],
);

// 5. interrupted（storage_host 层）
const intrId = 'task-intr-0005';
seedTask(
  {
    task_id: intrId,
    topic: 'general',
    status: 'interrupted',
    accepted_at: nowIso(-40000),
    started_at: nowIso(-39800),
    ended_at: nowIso(-35000),
    result: null,
    failure: null,
    evaluation_status: 'not_configured',
    evaluation_receipt: null,
    nodes: [
      { task_id: intrId, node_run_id: 'intr-r1', node_key: 'triage', parent_run_ids: [], status: 'running', started_at: nowIso(-39700), ended_at: null, output: null },
    ],
  },
  [
    makeEvent(intrId, 1, 'node.started', { node_run_id: 'intr-r1', at: nowIso(-39700) }, { node_key: 'triage', parent_run_ids: [], is_join: false }),
    makeEvent(intrId, 2, 'task.interrupted', { at: nowIso(-35000) }),
  ],
);

// 6. 已成功任务
const okId = 'task-ok-0006';
seedTask(
  {
    task_id: okId,
    topic: 'general',
    status: 'succeeded',
    accepted_at: nowIso(-50000),
    started_at: nowIso(-49900),
    ended_at: nowIso(-47500),
    result: { answer: '免运费' },
    failure: null,
    evaluation_status: 'succeeded',
    evaluation_receipt: 'ok',
    nodes: [
      { task_id: okId, node_run_id: 'ok-r1', node_key: 'triage', parent_run_ids: [], status: 'succeeded', started_at: nowIso(-49800), ended_at: nowIso(-47600), output: { ok: true } },
    ],
  },
  [
    makeEvent(okId, 1, 'node.started', { node_run_id: 'ok-r1', at: nowIso(-49800) }, { node_key: 'triage', parent_run_ids: [], is_join: false }),
    makeEvent(okId, 2, 'work.finished', { node_run_id: 'ok-r1', work_id: 'w-ok-1', round_id: 1, at: nowIso(-47700) }, { resource: 'io', stage: 'model', status: 'succeeded', queue_ns: 20_000_000, dispatch_ns: 1_900_000_000, execution_ns: 1_850_000_000 }),
    makeEvent(okId, 3, 'node.succeeded', { node_run_id: 'ok-r1', at: nowIso(-47600) }),
  ],
);

const subscribers = new Set();
let livePhase = 0;

function appendLiveEvent(ev) {
  events.get(liveId).push(ev);
  for (const fn of subscribers) fn(liveId, ev);
}

// 周期性推进 live 任务至终态，便于观察实时 DAG 与时间轴收敛
const timer = setInterval(() => {
  const t = tasks.get(liveId);
  if (!t || t.status !== 'running') return;
  livePhase += 1;
  const list = events.get(liveId);
  const nextSeq = list.length + 1;
  if (livePhase === 1) {
    appendLiveEvent(makeEvent(liveId, nextSeq, 'work.finished', { node_run_id: 'live-r2', work_id: 'w-live-2', call_ref: 'c-freight', round_id: 1 }, { resource: 'io', stage: 'tool', status: 'succeeded', queue_ns: 80_000_000, dispatch_ns: 650_000_000, execution_ns: 610_000_000 }));
  } else if (livePhase === 2) {
    appendLiveEvent(makeEvent(liveId, nextSeq, 'tool.result', { node_run_id: 'live-r2', call_ref: 'c-freight', round_id: 1 }, { tool_name: 'calc_freight', result_type: 'text', line_count: 1 }));
    t.nodes[1].status = 'succeeded';
    t.nodes[1].ended_at = nowIso();
    appendLiveEvent(makeEvent(liveId, nextSeq + 1, 'node.succeeded', { node_run_id: 'live-r2' }));
    t.nodes.push({ task_id: liveId, node_run_id: 'live-r3', node_key: 'reviewer', parent_run_ids: ['live-r2'], status: 'running', started_at: nowIso(), ended_at: null, output: null });
    appendLiveEvent(makeEvent(liveId, nextSeq + 2, 'node.started', { node_run_id: 'live-r3' }, { node_key: 'reviewer', parent_run_ids: ['live-r2'], is_join: false }));
  } else if (livePhase >= 3) {
    t.nodes[2].status = 'succeeded';
    t.nodes[2].ended_at = nowIso();
    t.status = 'succeeded';
    t.ended_at = nowIso();
    appendLiveEvent(makeEvent(liveId, nextSeq, 'node.succeeded', { node_run_id: 'live-r3' }));
    appendLiveEvent(makeEvent(liveId, nextSeq + 1, 'task.succeeded'));
    clearInterval(timer);
  }
}, 2500);

function json(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(body));
}

function authorized(req) {
  return req.headers.authorization === `Bearer ${TOKEN}`;
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url || '/', `http://127.0.0.1:${PORT}`);
  if (url.pathname === '/health') return json(res, 200, { status: 'ready' });
  if (!authorized(req)) return json(res, 401, { error: 'UNAUTHORIZED' });

  if (url.pathname === '/status') {
    const active = [...tasks.values()].filter((t) => t.status === 'accepted' || t.status === 'running').length;
    return json(res, 200, {
      active_tasks: active,
      agent_count: AGENTS.length,
      topic_count: 3,
      revision: 1,
      reload_at: nowIso(-60000),
      last_reload: { at: null, status: 'not_requested' },
      io_limits: { active: 4, queued: 8 },
    });
  }

  if (url.pathname === '/agents') return json(res, 200, { agents: AGENTS, revision: 1 });
  if (url.pathname === '/topics') return json(res, 200, { topics: ['shipping', 'audit', 'general'], default_topic: 'shipping', revision: 1 });

  if (url.pathname === '/tasks') {
    const statusFilter = url.searchParams.get('status');
    const topicFilter = url.searchParams.get('topic');
    const list = [...tasks.values()]
      .filter((t) => (!statusFilter || t.status === statusFilter) && (!topicFilter || t.topic === topicFilter))
      .sort((a, b) => b.accepted_at.localeCompare(a.accepted_at))
      .map((t) => ({
        task_id: t.task_id,
        topic: t.topic,
        status: t.status,
        accepted_at: t.accepted_at,
        started_at: t.started_at,
        ended_at: t.ended_at,
        evaluation_status: t.evaluation_status,
        failure_code: t.failure?.code ?? null,
      }));
    return json(res, 200, { tasks: list, next_cursor: null });
  }

  const streamMatch = url.pathname.match(/^\/tasks\/([^/]+)\/stream$/);
  if (streamMatch) {
    const id = decodeURIComponent(streamMatch[1]);
    const record = tasks.get(id);
    if (!record) return json(res, 404, { error: 'TASK_NOT_FOUND' });
    const afterParam = url.searchParams.get('after_seq');
    const lastId = req.headers['last-event-id'];
    let cursor = Number(afterParam ?? lastId ?? 0) || 0;

    res.writeHead(200, {
      'Content-Type': 'text/event-stream; charset=utf-8',
      'Cache-Control': 'no-cache',
      Connection: 'keep-alive',
    });
    const send = (eventName, data, evId) => {
      if (evId !== undefined) res.write(`id: ${evId}\n`);
      res.write(`event: ${eventName}\ndata: ${JSON.stringify(data)}\n\n`);
    };
    send('snapshot', { task: record, next_after_seq: cursor });
    for (const ev of events.get(id) || []) {
      if (ev.seq > cursor) {
        send('workflow', ev, ev.seq);
        cursor = ev.seq;
      }
    }
    const isDone = ['succeeded', 'failed', 'interrupted', 'cancelled'].includes(record.status);
    if (isDone) {
      send('terminal', { task: record, next_after_seq: cursor });
      return res.end();
    }
    const onEvent = (evTaskId, ev) => {
      if (evTaskId !== id || ev.seq <= cursor) return;
      send('workflow', ev, ev.seq);
      cursor = ev.seq;
      if (['succeeded', 'failed', 'interrupted', 'cancelled'].includes(record.status)) {
        send('terminal', { task: record, next_after_seq: cursor });
        cleanup();
        res.end();
      }
    };
    const beat = setInterval(() => res.write(': heartbeat\n\n'), 15000);
    const cleanup = () => {
      clearInterval(beat);
      subscribers.delete(onEvent);
    };
    subscribers.add(onEvent);
    req.on('close', cleanup);
    return;
  }

  const taskMatch = url.pathname.match(/^\/tasks\/([^/]+)$/);
  if (taskMatch) {
    const id = decodeURIComponent(taskMatch[1]);
    const record = tasks.get(id);
    return record ? json(res, 200, record) : json(res, 404, { error: 'TASK_NOT_FOUND' });
  }

  json(res, 404, { error: 'NOT_FOUND' });
});

server.listen(PORT, '127.0.0.1', () => {
  console.log(`mock task_service listening on http://127.0.0.1:${PORT} (Bearer token configured via TASK_API_TOKEN)`);
});
