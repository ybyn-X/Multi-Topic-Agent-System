"""Exercise trusted program registration, admission, accounting and failure isolation."""
import asyncio
from dataclasses import replace
from threading import Event, local

import pytest
from aiohttp.test_utils import TestClient, TestServer

from examples.mixed_nodes import mixed_topic
from task_service.__main__ import RUNTIME, application
from tests.test_service_topics import AUTH, topic_config
from task_service.diagnostics import node_diagnostics
from task_service.observability import _activity_summary
from workflow_runtime.cpu_tools import cpu_tool
from workflow_runtime import EdgeSpec, InputBinding, ProgramNode, RuntimeLimits, RuntimePolicies, WorkflowDefinition, open_runtime


def test_registered_mixed_graph_through_http(tmp_path, monkeypatch):
    topic_config(tmp_path)
    settings = tmp_path / 'service.toml'
    settings.write_text('state_dir="state"\nconfig_dir="config"\ndefault_topic="sample-check"\n'
                        'workflow_modules=["examples.mixed_nodes:mixed_topic"]\n', encoding='utf-8')
    monkeypatch.setenv('TASK_API_TOKEN', 'topic-contract-token')

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app), headers=AUTH) as client:
            graph = await (await client.get('/topics/sample-check/graph')).json()
            assert [(n.get('program_name'), n.get('agent_name')) for n in graph['nodes']] == [
                ('read_sample', None), (None, 'shipping'), ('accept', None)]
            for node in (graph['nodes'][0], graph['nodes'][2]):
                assert 'agent_summary' not in node

            async def submit(text):
                response = await client.post('/tasks', json={'text': text})
                assert response.status == 202
                return (await response.json())['task_id']

            bad, good = await asyncio.gather(submit('broken JSON'), submit('{"sample":" amber "}'))
            runtime = app[RUNTIME]
            failure, success = await asyncio.gather(runtime.wait(bad), runtime.wait(good))
            assert failure.status == 'failed' and failure.failure_category == 'orchestration'
            node, = failure.nodes
            assert node.status == 'failed'
            assert failure.failure == {'code': 'PROGRAM_FAILED', 'node_key': 'read', 'node_run_id': node.node_run_id,
                                       'stage': 'program', 'reason': 'ValueError'}
            assert success.status == 'succeeded'
            assert [n.output for n in success.nodes] == [
                {'sample': 'amber'}, {'answer': 'amber'}, {'accepted': True, 'answer': 'amber'}]
            assert success.result == success.nodes[-1].output
            by_id = {n.node_run_id: n.node_key for n in success.nodes}
            events = (await runtime.events(good, view='program')).events
            assert [(by_id[e.node_run_id], e.payload['stage'], e.payload['mode']) for e in events
                    if e.kind == 'work.admitted'] == [
                        ('read', 'program', 'thread'), ('process', 'model', 'thread'), ('check', 'program', 'process')]
            assert [by_id[e.node_run_id] for e in events if e.kind == 'step.context'] == ['process']
            assert all(e.task_id == good for e in events)
            for event in events:
                if event.kind == 'work.finished' and event.payload['stage'] == 'program':
                    detail = await (await client.get(f'/tasks/{good}/nodes/{event.node_run_id}/diagnostics')).json()
                    assert detail['steps'] == []
                    assert (detail['queue_ns'], detail['execution_ns']) == (
                        event.payload['queue_ns'], event.payload['execution_ns'])

            def invalid():
                return replace(mixed_topic(), programs={})

            monkeypatch.setattr('examples.mixed_nodes.mixed_topic', invalid)
            rejected = await client.post('/admin/reload')
            assert rejected.status == 400 and (await rejected.json())['error'] == 'RELOAD_REJECTED'
            assert (await runtime.wait(await submit('{"sample":"old"}'))).result['answer'] == 'old'

            def replacement():
                original = mixed_topic()
                return replace(original, programs={**original.programs, 'read_sample': lambda text: {'sample': 'new'}})

            monkeypatch.setattr('examples.mixed_nodes.mixed_topic', replacement)
            assert (await client.post('/admin/reload')).status == 200
            assert (await runtime.wait(await submit('opaque task data'))).result['answer'] == 'new'
            assert (await client.post('/tasks', json={'text': 'data', 'program_name': 'other'})).status == 400

    asyncio.run(scenario())


@pytest.mark.parametrize('limited', [True, False])
def test_cancel_blocking_program_and_drain_worker(tmp_path, limited):
    entered, release, finished = Event(), Event(), Event()
    seen = []

    def blocking(text):
        seen.append(text)
        entered.set()
        assert release.wait(15)
        finished.set()
        return {'answer': text}

    node = ProgramNode('read', 'reader', (InputBinding('text', 'text'),), ('answer',))
    topic = WorkflowDefinition('read', {'text': str}, (node,), lambda results: results['read'],
                               programs={'reader': blocking})

    async def scenario():
        limits = RuntimeLimits(1, 1) if limited else None
        async with open_runtime([topic], tmp_path, limits) as runtime:
            first = await runtime.submit('read', {'text': 'first'})
            try:
                assert await asyncio.to_thread(entered.wait, 10)
                if limited:
                    second = await runtime.submit('read', {'text': 'second'})
                    async with asyncio.timeout(10):
                        while runtime.io.snapshot()['queued'] != 1:
                            await asyncio.sleep(.01)
                    assert (await runtime.cancel(second.task_id)).status == 'cancelled'
                    await runtime.wait(second.task_id)
                await runtime.cancel(first.task_id)
                cancelled = await runtime.wait(first.task_id)
                assert cancelled.nodes[0].status == 'cancelled' and cancelled.result is None
                if limited:
                    assert runtime.io.snapshot()['active'] == 1
            finally:
                release.set()
        assert finished.is_set() and seen == ['first']

    asyncio.run(scenario())


def program_topic(program):
    node = ProgramNode('read', 'read', (InputBinding('text', 'text'),), ('items',))
    return WorkflowDefinition('sample', {'text': str}, (node,), lambda results: results['read'],
                              programs={'read': program})


@pytest.mark.parametrize('limited', [True, False])
@pytest.mark.parametrize('async_program', [True, False])
def test_reused_program_buffer_is_snapshotted_before_downstream_reads(tmp_path, limited, async_program):
    shared = {'items': []}

    def read(text):
        shared['items'][:] = [text]
        return shared

    async def read_async(text):
        return read(text)

    async def scenario():
        first_committed, resume = asyncio.Event(), asyncio.Event()

        async def pause(text):
            if text == 'A':
                first_committed.set()
                await resume.wait()
            return {}

        topic = program_topic(read_async if async_program else read)
        gate = ProgramNode('gate', 'pause', (InputBinding('text', 'text'),), ())
        tail = ProgramNode('tail', 'copy', (InputBinding('items', 'items', 'read'),), ('items',))
        topic = replace(topic, nodes=(*topic.nodes, gate, tail), edges=(EdgeSpec('read', 'gate'), EdgeSpec('gate', 'tail')),
                        final_output=lambda results: results['tail'],
                        programs={**topic.programs, 'pause': pause, 'copy': lambda items: {'items': items}})
        async with open_runtime([topic], tmp_path, RuntimeLimits(3, 3) if limited else None) as runtime:
            a = await runtime.submit('sample', {'text': 'A'})
            try:
                await asyncio.wait_for(first_committed.wait(), 5)
                assert (await runtime.get(a.task_id)).nodes[0].output == {'items': ['A']}
                b = await runtime.submit('sample', {'text': 'B'})
                other = await runtime.wait(b.task_id)
                assert other.result == {'items': ['B']} and shared['items'] == ['B']
            finally:
                resume.set()
            first = await runtime.wait(a.task_id)
            assert first.status == 'succeeded'
            assert first.nodes[0].output == first.nodes[-1].output == first.result == {'items': ['A']}

    asyncio.run(scenario())


@pytest.mark.parametrize('limited', [True, False])
def test_worker_result_is_frozen_before_executor_returns_to_loop(tmp_path, monkeypatch, limited):
    shared = []
    marker, release = local(), Event()

    def read(text):
        shared[:] = [text]
        marker.hold = text == 'A'
        return {'items': shared}

    async def scenario():
        loop = asyncio.get_running_loop()
        original = loop.run_in_executor
        held = asyncio.Event()

        def submit(pool, function, *args):
            def worker():
                result = function(*args)
                if getattr(marker, 'hold', False):
                    marker.hold = False
                    loop.call_soon_threadsafe(held.set)
                    assert release.wait(10)
                return result
            return original(pool, worker)

        monkeypatch.setattr(loop, 'run_in_executor', submit)
        limits = RuntimeLimits(2, 0) if limited else None
        async with open_runtime([program_topic(read)], tmp_path, limits) as runtime:
            first = await runtime.submit('sample', {'text': 'A'})
            try:
                await asyncio.wait_for(held.wait(), 5)
                other = await runtime.wait((await runtime.submit('sample', {'text': 'B'})).task_id)
                assert other.result == {'items': ['B']}
            finally:
                release.set()
            task = await runtime.wait(first.task_id)
            assert task.result == task.nodes[0].output == {'items': ['A']}

    asyncio.run(scenario())


def return_sample(text: str) -> dict:
    if text == 'raise':
        raise ValueError('private sample detail')
    if text == 'nan':
        return {'items': [float('nan')]}
    if text == 'missing':
        return {}
    return {'items': [text], 'private': object()}


@pytest.mark.parametrize('resource', ['io', 'cpu'])
def test_program_return_contract_has_same_failure_scope_on_both_lanes(tmp_path, resource):
    async def scenario():
        program = cpu_tool(f'{__name__}:return_sample') if resource == 'cpu' else return_sample
        async with open_runtime([program_topic(program)], tmp_path, RuntimeLimits(2, 1)) as runtime:
            for text, stage, reason in [('nan', 'output', 'ValueError'), ('missing', 'output', 'LookupError'),
                                        ('raise', 'program', 'ValueError')]:
                task = await runtime.wait((await runtime.submit('sample', {'text': text})).task_id)
                node, = task.nodes
                assert task.failure == {'code': 'PROGRAM_FAILED', 'stage': stage, 'reason': reason,
                                        'node_key': node.node_key, 'node_run_id': node.node_run_id}
                summary = await _activity_summary(runtime, task)
                assert summary['workflow_healthy'] is (stage == 'program')
                assert summary['nodes'][0]['failure']['impact'] == ('task' if stage == 'program' else 'workflow')
                finished, = [e for e in (await runtime.events(task.task_id, view='program')).events
                             if e.kind == 'work.finished']
                assert finished.payload['status'] == 'failed'
                if resource == 'cpu':
                    assert finished.payload['failure_phase'] == ('kernel' if stage == 'program' else 'encode_result')
            task = await runtime.wait((await runtime.submit('sample', {'text': 'valid'})).task_id)
            assert task.status == 'succeeded' and task.result == {'items': ['valid']}

    asyncio.run(scenario())


def test_program_failure_summary_distinguishes_sample_and_output_contract(tmp_path):
    def read(text):
        if text == 'bad':
            raise ValueError('private sample detail')
        return {}

    async def scenario():
        async with open_runtime([program_topic(read)], tmp_path, RuntimeLimits(2, 1)) as runtime:
            for text, stage, impact in [('bad', 'program', 'task'), ('missing field', 'output', 'workflow')]:
                handle = await runtime.submit('sample', {'text': text})
                task = await runtime.wait(handle.task_id)
                summary = await _activity_summary(runtime, task)
                assert task.failure['stage'] == stage
                assert summary['workflow_healthy'] is (impact == 'task')
                alarm = summary['nodes'][0]['failure']
                assert alarm['impact'] == impact and alarm['unit'] is None
                if stage == 'program':
                    assert alarm['human_reason'] == '程序节点执行失败'

    asyncio.run(scenario())


@pytest.mark.parametrize('limited', [True, False])
def test_roundless_work_diagnostics_report_measured_totals(tmp_path, limited):
    async def scenario():
        topic = program_topic(lambda text: {'items': [text]})
        async with open_runtime([topic], tmp_path, RuntimeLimits(2, 1) if limited else None) as runtime:
            task = await runtime.wait((await runtime.submit('sample', {'text': 'ok'})).task_id)
            node, = task.nodes
            detail = await node_diagnostics(runtime, task.task_id, node.node_run_id)
            assert detail['steps'] == []
            if limited:
                finished, = [e for e in (await runtime.events(task.task_id, view='program')).events
                             if e.kind == 'work.finished']
                assert finished.round_id is None and finished.payload['queue_ns'] == 0
                assert detail['queue_ns'] == 0
                assert detail['execution_ns'] == finished.payload['execution_ns']
            else:
                assert detail['queue_ns'] is detail['execution_ns'] is None

    asyncio.run(scenario())


@pytest.mark.parametrize('limited', [True, False])
def test_cancelled_dependency_is_a_program_failure(tmp_path, limited):
    async def read(text):
        dependency = asyncio.get_running_loop().create_future()
        dependency.cancel()
        return await dependency

    async def scenario():
        async with open_runtime([program_topic(read)], tmp_path, RuntimeLimits(2, 1) if limited else None) as runtime:
            task = await runtime.wait((await runtime.submit('sample', {'text': 'A'})).task_id)
            node, = task.nodes
            assert task.status == node.status == 'failed'
            assert task.failure == {'code': 'PROGRAM_FAILED', 'stage': 'program', 'reason': 'dependency_cancelled',
                                    'node_key': node.node_key, 'node_run_id': node.node_run_id}

    asyncio.run(scenario())


@pytest.mark.parametrize('limited', [True, False])
@pytest.mark.parametrize('action', ['cancel', 'node_timeout', 'task_timeout'])
def test_host_can_still_cancel_or_expire_async_program(tmp_path, limited, action):
    async def scenario():
        entered, stopped = asyncio.Event(), asyncio.Event()

        async def read(text):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        policies = RuntimePolicies(**({f'{action}_seconds': 1} if action != 'cancel' else {}))
        async with open_runtime([program_topic(read)], tmp_path, RuntimeLimits(1, 0) if limited else None, policies) as runtime:
            handle = await runtime.submit('sample', {'text': 'A'})
            await asyncio.wait_for(entered.wait(), 5)
            if action == 'cancel':
                await runtime.cancel(handle.task_id)
            task = await runtime.wait(handle.task_id)
            assert stopped.is_set()
            if action == 'cancel':
                assert task.status == task.nodes[0].status == 'cancelled'
            else:
                assert task.status == 'failed' and task.failure['code'] == action.upper()

    asyncio.run(scenario())
