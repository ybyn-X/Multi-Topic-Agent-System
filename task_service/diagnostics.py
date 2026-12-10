"""Project committed node evidence for the authorized observatory."""
from workflow_runtime import WorkflowError
from workflow_runtime.evidence import EvidenceRedactor


UNITS = ('prompt', 'tools', 'middleware', 'model')
LOCATOR_FIELDS = ('unit', 'arch_layer', 'code_location', 'human_reason', 'error_type', 'upstream_status')
STEP_FIELDS = {
    'step.context': ('system', 'messages', 'tools', 'model_settings', 'delivery'),
    'step.delivery': ('generated',),
    'model.output': ('message',),
    'model.error': ('error_type', 'detail'),
    'tool.result': ('tool_name', 'result_type', 'line_count'),
    'tool.error': ('tool_name', 'error_type', 'detail', 'result_type', 'line_count'),
    'tool.feedback': ('tool_name', 'status', 'content'),
}


def _program_failed(task):
    failure = task.failure or {}
    return failure.get('code') == 'PROGRAM_FAILED' and failure.get('stage') == 'program'


def workflow_healthy(task):
    # A program can reject one sample while the scheduler and host remain healthy.
    if _program_failed(task):
        return True
    return (task.failure_category not in ('orchestration', 'storage_host')
            and (task.failure or {}).get('stage') not in ('input', 'output'))


def node_identity(task, node):
    status = node.status
    if status == 'running' and task.status in ('failed', 'cancelled', 'interrupted'):
        status = task.status
    return {'node_key': node.node_key, 'node_run_id': node.node_run_id, 'status': status,
            'started_at': node.started_at, 'ended_at': node.ended_at}


async def _node_events(runtime, task_id, node_run_id):
    after = 0
    while True:
        page = await runtime.step_events(task_id, node_run_id, after_seq=after, limit=500)
        for event in page.events:
            yield event
        if len(page.events) < 500:
            return
        after = page.next_after_seq


async def hover_failure(runtime, task, node):
    locator = {}
    async for event in _node_events(runtime, task.task_id, node.node_run_id):
        if event.kind == 'node.diagnostic':
            locator = event.payload.get('failure_locator') or {}
    # Tool reasons may append an exception containing arguments or input text.
    # Only categorical explanations may travel on the global stream.
    reason = locator.get('human_reason')
    if reason not in ('模型额度耗尽', '模型响应超时', '模型请求限流', '调度排队超时', '调度队列已满',
                      '模型 Token 预算已耗尽', '节点执行超时', '任务执行超时', '工具执行超时', '任务已取消'):
        reason = {'prompt': '提示词组装失败', 'tools': '工具调用失败', 'middleware': '中间件执行失败',
                  'model': '模型调用失败'}.get(locator.get('unit'), '节点执行失败')
    if _program_failed(task) and task.failure.get('node_run_id') == node.node_run_id:
        reason = '程序节点执行失败'
    unit = locator.get('unit')
    return {'unit': unit if unit in UNITS else None, 'human_reason': reason,
            'impact': 'task' if workflow_healthy(task) else 'workflow'}


def _sum_known(values):
    values = list(values)
    return sum(values) if values and None not in values else None


async def node_diagnostics(runtime, task_id, node_run_id):
    task = await runtime.get(task_id)
    node = next((n for n in task.nodes if n.node_run_id == node_run_id), None)
    if node is None:
        raise WorkflowError('NODE_NOT_FOUND')
    steps, work_times = {}, {}
    states = dict.fromkeys(UNITS, 'unused')
    final = {}
    async for event in _node_events(runtime, task_id, node_run_id):
        kind, data, index = event.kind, event.payload, event.round_id
        if kind == 'node.diagnostic':
            final = data
        if kind not in STEP_FIELDS and not kind.startswith('work.'):
            continue
        if event.work_id:
            times = work_times.setdefault(index, {}).setdefault(event.work_id, {})
            if kind in ('work.admitted', 'work.finished'):
                times.update({k: data[k] for k in ('queue_ns', 'execution_ns') if k in data})
        if index is None:
            continue
        step = steps.setdefault(index, {'step_index': index, 'events': []})
        if kind in STEP_FIELDS:
            step['events'].append({'seq': event.seq, 'kind': kind, 'work_id': event.work_id,
                                   'call_ref': event.call_ref,
                                   'payload': {k: data[k] for k in STEP_FIELDS[kind] if k in data}})
        if kind == 'step.context':
            states['prompt'] = 'healthy'
        elif kind in ('model.output', 'model.error'):
            states['model'] = 'failed' if kind == 'model.error' else 'healthy'
        elif kind in ('tool.result', 'tool.error'):
            states['tools'] = 'failed' if kind == 'tool.error' else 'healthy'

    ordered = [steps[i] for i in sorted(steps)]
    totals = {}
    for key in ('queue_ns', 'execution_ns'):
        for step in ordered:
            times = work_times.get(step['step_index'], {}).values()
            step[key] = _sum_known(t.get(key) for t in times)
        unnumbered = [times.get(key) for times in work_times.get(None, {}).values()]
        totals[key] = final.get(key, _sum_known([*unnumbered, *(s[key] for s in ordered)]))
        # A queue timeout can end before work.admitted. If just one step lacks
        # a measurement, its contribution is known from the final node total.
        missing = [s for s in ordered if s[key] is None]
        if len(missing) == 1 and totals[key] is not None and None not in unnumbered:
            missing[0][key] = totals[key] - sum(unnumbered) - sum(s[key] for s in ordered if s[key] is not None)
    failure = final.get('failure_locator')
    locator = {k: failure[k] for k in LOCATOR_FIELDS if k in failure} if failure else None
    units = {}
    for name in UNITS:
        state = final.get('units', {}).get(name, {}).get('status', states[name])
        summary = {'healthy': '运行正常', 'failed': '执行失败', 'unused': '暂无执行证据'}[state]
        if locator and locator.get('unit') == name:
            summary = locator.get('human_reason', summary)
        units[name] = {'status': state, 'summary': summary}
    response = {'task_id': task_id, 'topic': task.topic, **node_identity(task, node),
                'workflow_healthy': workflow_healthy(task), **totals, 'units': units,
                'failure_locator': locator, 'steps': ordered}
    return EvidenceRedactor(runtime.policies.sensitive_values).value(response)
