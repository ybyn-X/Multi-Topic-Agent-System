import { createElement, isValidElement, type ReactElement, type ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import dagre from '@dagrejs/dagre';
import { describe, expect, it, vi } from 'vitest';
import { ServiceClient } from '../api/client';
import type { GlobalTaskUpdate, NodeDiagnostics, ProgressNode, TopicGraph } from '../api/types';
import { DiagnosticsContent, Timing } from '../components/DiagnosticsPanel';
import { FailureHover, Panorama, TopicDiagramLayout } from '../components/Panorama';
import { WorkflowHealth } from '../components/WorkflowHealth';
import { buildTaskGraph } from '../model/graph';
import { initialGlobalState, mergeTaskSummaries, reduceGlobal } from '../model/globalStream';
import { groupByTopic } from '../model/overview';
import { initialStreamState, reduceStream } from '../model/taskStream';
import { toStaticTopology } from '../model/topology';
import { formatDuration } from '../model/format';
import { event, node, task } from './fixtures';

const failedNode: ProgressNode = {
  node_key: 'model', node_run_id: 'run/model', status: 'failed', started_at: '2026-12-08T10:00:00Z', ended_at: '2026-12-08T10:00:01Z',
  failure: { unit: 'model', human_reason: '模型额度耗尽', impact: 'task' },
};
const update: GlobalTaskUpdate = {
  task_id: 'private/task', topic: 'review', status: 'failed', active_node_keys: [],
  session_id: 'shared-session', accepted_at: '2026-12-08T10:00:00Z',
  failure_code: 'NODE_FAILED', failure_category: 'agent_runtime', updated_at: '2026-12-08T10:00:01Z',
  workflow_healthy: true, nodes: [{ ...failedNode, node_key: 'prepare', node_run_id: 'r1', status: 'succeeded', failure: undefined }, failedNode],
};
const graph: TopicGraph = {
  topic: 'review', revision: 1,
  nodes: ['prepare', 'model', 'publish', 'archive'].map((key) => ({ node_key: key, agent_name: key })),
  edges: [['prepare', 'model'], ['model', 'publish'], ['publish', 'archive']].map(([source, target]) => ({ source, target, conditional: false })),
};
const diagnostic: NodeDiagnostics = {
  ...failedNode, task_id: update.task_id, topic: 'review', workflow_healthy: true, queue_ns: 2_000_000, execution_ns: 50_000_000,
  units: {
    prompt: { status: 'healthy', summary: '上下文已组装' }, tools: { status: 'healthy', summary: '工具已恢复' },
    middleware: { status: 'unused', summary: '暂无执行证据' }, model: { status: 'failed', summary: '模型额度耗尽' },
  },
  failure_locator: { unit: 'model', arch_layer: ['step_engine', 'io_scheduler', 'llm_adapter'], code_location: 'agent_factory.step_engine:StepEngine.ainvoke', human_reason: '模型额度耗尽', upstream_status: 429 },
  steps: [
    { step_index: 1, queue_ns: 0, execution_ns: 10_000_000, events: [
      { seq: 1, kind: 'step.context', work_id: 'w1', call_ref: null, payload: { system: '凭据 [REDACTED] <script>alert(1)</script>', messages: [{ role: 'user', content: '读取报告' }], tools: [{ name: 'read_file', args_schema: { path: 'string' } }] } },
      { seq: 2, kind: 'tool.error', work_id: 'w2', call_ref: 'c1', payload: { tool_name: 'read_file', detail: 'path 字段不能为空' } },
      { seq: 3, kind: 'tool.feedback', work_id: 'w2', call_ref: 'c1', payload: { status: 'error', content: 'path 字段不能为空' } },
    ] },
    { step_index: 2, queue_ns: 2_000_000, execution_ns: 40_000_000, events: [
      { seq: 4, kind: 'step.context', work_id: 'w3', call_ref: null, payload: { system: '完整上下文', messages: [{ role: 'tool', content: 'path 字段不能为空' }], tools: [{ name: 'read_file' }] } },
      { seq: 5, kind: 'model.error', work_id: 'w3', call_ref: null, payload: { error_type: 'RateLimitError', detail: 'insufficient_quota' } },
    ] },
  ],
};

// Exercise the real presentational button callbacks without adding a DOM framework.
function elements(value: ReactNode): ReactElement<Record<string, unknown>>[] {
  if (Array.isArray(value)) return value.flatMap(elements);
  if (!isValidElement<Record<string, unknown>>(value)) return [];
  return [value, ...elements(value.props.children as ReactNode)];
}

describe('V1-03 four-level drilldown', () => {
  it('renders one chain per Session and binds every turn button to its own task', () => {
    const summaries = [
      { ...task({ task_id: 'first', accepted_at: '2026-12-09T10:00:00Z' }), session_id: 's1' },
      { ...task({ task_id: 'second', accepted_at: '2026-12-09T10:01:00Z' }), session_id: 's1' },
    ];
    const selected: string[] = [];
    const render = (tasks: typeof summaries) => Panorama({ lanes: groupByTopic(tasks), now: 0, live: true,
      onSelect: id => selected.push(id) });
    const tree = render(summaries);
    const html = renderToStaticMarkup(tree);
    expect(html.match(/<article/g)).toHaveLength(1);
    expect(html).toContain('第 1 轮'); expect(html).toContain('第 2 轮');
    const buttons = elements(tree).filter(el => el.type === 'button');
    for (const button of buttons) (button.props.onClick as () => void)();
    expect(selected).toEqual(['second', 'first', 'second']);
    const separate = render([summaries[0], { ...summaries[1], session_id: 's2' }]);
    expect(renderToStaticMarkup(separate).match(/<article/g)).toHaveLength(2);
  });

  it('shares one layout across turns and draws dependencies only for the admitted snapshot', () => {
    const now = Date.parse(update.updated_at);
    const turns = ['prior', undefined, 'current', 'current'].map((snapshot_id, i) => ({
      ...update, snapshot_id, task_id: String(i), status: 'running',
      nodes: [update.nodes![0], { ...failedNode, status: 'running', failure: undefined }],
    }));
    const summaries = mergeTaskSummaries([], Object.fromEntries(turns.map(t => [t.task_id, t])));
    const tree = Panorama({ lanes: groupByTopic(summaries), now, live: true, onSelect: () => {},
      updatedAt: Object.fromEntries(turns.map(t => [t.task_id, t.updated_at])) });
    const lane = elements(tree).find(el => el.props.topic === 'review')!;
    const topology = toStaticTopology({ ...graph, snapshot_id: 'current' });
    const render = (id: string | undefined) => renderToStaticMarkup(createElement(TopicDiagramLayout, {
      topology: { ...topology, snapshot_id: id }, children: lane.props.children as ReactNode,
    }));
    const layout = vi.spyOn(dagre, 'layout');
    try {
      const html = render('current');
      const sections = html.split(/<section aria-label="第 [0-9]+ 轮">/).slice(1);
      expect(sections).toHaveLength(4);
      for (const [i, section] of sections.entries()) {
        expect(section).toContain('node-progress');
        expect(section.includes('class="dependency"')).toBe(i >= 2);
        expect(section.includes('class="flow-pulse"')).toBe(i >= 2);
      }
      expect(layout).toHaveBeenCalledTimes(1);
      expect(render(undefined)).not.toContain('class="dependency"');
      expect(layout).toHaveBeenCalledTimes(1);
    } finally {
      layout.mockRestore();
    }
  });

  it('collapses completed history while preserving interrupted and latest turns during stream loss', () => {
    const turns = ['succeeded', 'interrupted', 'running'].map((status, i) => ({
      ...task({ task_id: String(i), accepted_at: new Date(i * 1000).toISOString(),
        ended_at: i < 2 ? new Date(i * 1000 + 500).toISOString() : null }),
      status, session_id: 'one-session',
    }));
    const html = renderToStaticMarkup(createElement(Panorama, { lanes: groupByTopic(turns), now: 3000,
      live: false, updatedAt: { '2': new Date(2000).toISOString() }, onSelect: () => {} }));
    expect(html.match(/<details/g)).toHaveLength(1);
    expect(html).toContain('历史 · 第 1 轮');
    expect(html).toContain('含异常轮次');
    expect(html).toContain('最近更新');
  });
  it('keeps Session identity and acceptance ordering across stream updates and list polls', () => {
    const first = { ...update, status: 'running', updated_at: '2026-12-09T10:00:00Z' };
    const later = { ...first, updated_at: '2026-12-09T10:01:00Z' };
    expect(mergeTaskSummaries([], { t: first })[0].accepted_at).toBe(update.accepted_at);
    expect(mergeTaskSummaries([], { t: later })[0].accepted_at).toBe(update.accepted_at);
    const summary = { ...task({ task_id: update.task_id, status: 'failed' }), session_id: update.session_id };
    expect(mergeTaskSummaries([summary], { [update.task_id]: first })[0]).toEqual(summary);
    expect(mergeTaskSummaries([summary], { [update.task_id]: update })[0].session_id).toBe(update.session_id);
  });

  it('connects concurrent panorama → hover → chain DAG → node diagnostics and white-box steps', async () => {
    const peer = { ...update, task_id: 'peer', session_id: 'peer-session', status: 'running', nodes: [{ ...failedNode, status: 'running', failure: undefined }] };
    let global = reduceGlobal(initialGlobalState, { event: 'task_update', data: peer });
    global = reduceGlobal(global, { event: 'task_update', data: { ...peer, task_id: 'other', topic: 'shipping' } });
    global = reduceGlobal(global, { event: 'task_update', data: update });
    global = reduceGlobal(global, { event: 'task_update', data: { ...update, task_id: 'later-turn', status: 'succeeded', accepted_at: '2026-12-08T10:01:00Z', nodes: [] } });
    const lanes = groupByTopic(mergeTaskSummaries([], global.updates));
    let selection: { id: string; key?: string } | undefined;
    const panorama = Panorama({ lanes, now: Date.parse(update.updated_at), live: true, onSelect: (id, key) => { selection = { id, key }; } });
    const html = renderToStaticMarkup(panorama);
    expect(html).toContain('review 主题链路'); expect(html).toContain('shipping 主题链路');
    expect(html).toContain('已完成 1 / 已启动 2 个节点');
    expect(html).toContain('已加载 2 轮'); expect(html).toContain('含异常轮次');
    expect(html).toContain('role="tooltip"'); expect(html).toContain('aria-describedby=');
    expect(html).toContain('模型额度耗尽'); expect(html).toContain('同主题 1 条同伴任务正常推进');
    expect(html).not.toContain('task-card'); expect(html).not.toContain('system prompt');
    const failureButton = elements(panorama).find((el) => el.type === 'button' && typeof el.props['aria-describedby'] === 'string');
    (failureButton!.props.onClick as () => void)();
    expect(selection).toEqual({ id: 'private/task', key: 'model' });

    const record = task({ task_id: update.task_id, status: 'failed', topic: 'review', failure: { code: 'NODE_FAILED', node_run_id: failedNode.node_run_id, stage: 'agent' },
      nodes: [node('prepare', 'r1', 'succeeded'), node('model', failedNode.node_run_id, 'failed', ['r1'])] });
    const requests: Array<{ url: string; init?: RequestInit }> = [];
    const client = new ServiceClient({ baseUrl: '', token: 'unit-test-token' }, async (url, init) => {
      requests.push({ url, init });
      if (url.endsWith('/stream?view=program')) return new Response(`event: snapshot\ndata: ${JSON.stringify({ task: record, next_after_seq: 0 })}\n\nevent: terminal\ndata: ${JSON.stringify({ task: record, next_after_seq: 0 })}\n\n`);
      if (url.endsWith('/graph')) return Response.json(graph);
      if (url.endsWith('/diagnostics')) return Response.json(diagnostic);
      throw new Error('Unexpected route');
    });
    let stream = initialStreamState;
    await client.streamTask(selection!.id, { onFrame: (frame) => { stream = reduceStream(stream, frame); } });
    const model = buildTaskGraph(stream.task!, stream.events, toStaticTopology(await client.getTopicGraph(record.topic)));
    expect(model.nodes.map((n) => n.status)).toEqual(['succeeded', 'failed', 'blocked', 'blocked']);
    expect(renderToStaticMarkup(createElement(WorkflowHealth, { healthy: update.workflow_healthy, agentFailed: true }))).toContain('工作流程序正常运行');
    const selected = model.nodes.find((n) => n.key === selection!.key)!;
    const content = renderToStaticMarkup(createElement(DiagnosticsContent, { data: await client.getNodeDiagnostics(selection!.id, selected.nodeRunId!) }));
    for (const text of ['L3', 'Prompt', 'Tools', 'Middleware', 'Model', 'u-failed', 'L4', 'step_engine → io_scheduler → llm_adapter', 'agent_factory.step_engine:StepEngine.ainvoke', '模型额度耗尽', '429', '排队耗时', '执行耗时', '第 1 步', '第 2 步', 'messages', 'tools', 'path 字段不能为空', '[REDACTED]']) expect(content).toContain(text);
    expect(content).toContain('<details class="step-evidence">');
    expect(content).not.toContain('<script>'); expect(content).toContain('&lt;script&gt;');
    expect(requests.at(-1)?.url).toBe('/tasks/private%2Ftask/nodes/run%2Fmodel/diagnostics');
    for (const { url, init } of requests) {
      expect(url).not.toContain('unit-test-token');
      expect((init?.headers as Record<string, string>).Authorization).toBe('Bearer unit-test-token');
      expect(init?.cache).toBe('no-store');
    }
  });

  it('does not claim healthy peers without evidence or while the stream is disconnected', () => {
    const taskSummary = mergeTaskSummaries([], { t: update })[0];
    const disconnected = renderToStaticMarkup(createElement(FailureHover, { task: taskSummary, node: failedNode, peers: [], live: false }));
    expect(disconnected).toContain('同伴进度待更新'); expect(disconnected).not.toContain('同伴任务正常推进');
    const unknown = renderToStaticMarkup(createElement(FailureHover, { task: { ...taskSummary, workflow_healthy: undefined }, node: failedNode, peers: [], live: true }));
    expect(unknown).toContain('健康状态待确认');
  });

  it('retains terminal panorama evidence after polling and rejects stale running evidence', () => {
    const summary = { ...task({ task_id: update.task_id, status: 'failed' }), nodes: undefined };
    const merged = mergeTaskSummaries([summary], { [update.task_id]: update });
    expect(merged[0].nodes?.[1].failure?.human_reason).toBe('模型额度耗尽');
    expect(mergeTaskSummaries([summary], { [update.task_id]: { ...update, status: 'running' } })[0].nodes).toBeUndefined();
  });

  it('diagnostic events never replace lifecycle status', () => {
    let state = reduceStream(initialStreamState, { event: 'snapshot', data: { task: task({ nodes: [node('model', 'r1', 'running')] }), next_after_seq: 0 } });
    const diagnosticEvent = event('node.diagnostic', { node_run_id: 'r1' });
    state = reduceStream(state, { event: 'workflow', data: diagnosticEvent, id: diagnosticEvent.seq });
    expect(state.task?.nodes[0].status).toBe('running');
    const finished = event('node.failed', { node_run_id: 'r1' });
    state = reduceStream(state, { event: 'workflow', data: finished, id: finished.seq });
    expect(state.task?.nodes[0].status).toBe('failed');
  });

  it('keeps unselected branches skipped instead of propagating failure through them', () => {
    const record = task({ status: 'failed', nodes: [node('prepare', 'r1', 'failed')] });
    const skipped = event('workflow.edge', {}, { source: 'prepare', target: 'model', selected: false });
    const model = buildTaskGraph(record, [skipped], toStaticTopology(graph));
    expect(model.nodes.map((n) => n.status)).toEqual(['failed', 'skipped', 'skipped', 'skipped']);
  });

  it('distinguishes unmeasured timing from zero and preserves explicit unused unit states', () => {
    const markup = renderToStaticMarkup(createElement(Timing, { queue: null, execution: 0 }));
    expect(markup).toContain('未记录'); expect(markup).toContain('0µs');
    expect(formatDuration(119_999)).toBe('2m00s');
    const markup2 = renderToStaticMarkup(createElement(DiagnosticsContent, { data: { ...diagnostic, failure_locator: null, steps: [] } }));
    expect(markup2).toContain('暂无执行证据'); expect(markup2).toContain('暂无白盒步进记录');
  });

  it.each(['TASK_NOT_FOUND', 'NODE_NOT_FOUND'])('surfaces %s without retrying or exposing the response body', async (error) => {
    let calls = 0;
    const controller = new AbortController();
    const client = new ServiceClient({ baseUrl: '', token: 'token' }, async (_, init) => {
      calls++; expect(init?.signal).toBe(controller.signal);
      return Response.json({ error, detail: 'secret' }, { status: 404 });
    });
    await expect(client.getNodeDiagnostics('t', 'r', controller.signal)).rejects.toThrow(`HTTP 404 ${error}`);
    expect(calls).toBe(1);
  });
});


describe('V1-06 explicit Topic empty state', () => {
  it('distinguishes no configured Topics from loading, empty tasks and filtering', () => {
    const props = { lanes: [], now: 0, live: true, onSelect: () => {} };
    expect(renderToStaticMarkup(createElement(Panorama, { ...props, configuredTopics: [] }))).toContain('当前尚未配置 Topic 主题');
    expect(renderToStaticMarkup(createElement(Panorama, props))).not.toContain('尚未配置');
    expect(renderToStaticMarkup(createElement(Panorama, { ...props, configuredTopics: ['shipping'] }))).toContain('暂无任务或匹配的主题');
    const lanes = groupByTopic([], ['shipping'], { shipping: { succeeded: 0 } });
    expect(renderToStaticMarkup(createElement(Panorama, { ...props, lanes, configuredTopics: ['shipping'] }))).toContain('该主题暂无任务');
    const historical = groupByTopic([], ['shipping'], { shipping: { succeeded: 2 } });
    expect(renderToStaticMarkup(createElement(Panorama, { ...props, lanes: historical }))).toContain('当前页未加载该主题的任务');
  });

  it('preserves historical chains when the last configured Topic is removed', () => {
    const lanes = groupByTopic([task({ topic: 'retired', status: 'succeeded' })]);
    const markup = renderToStaticMarkup(createElement(Panorama, { lanes, configuredTopics: [], now: 0, live: true, onSelect: () => {} }));
    expect(markup).toContain('当前尚未配置 Topic 主题');
    expect(markup).toContain('retired 主题链路');
  });
});
