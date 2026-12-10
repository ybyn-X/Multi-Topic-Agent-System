"""Exercise trusted program registration, admission, accounting and failure isolation."""
import asyncio
from dataclasses import replace
from threading import Event

import pytest
from aiohttp.test_utils import TestClient, TestServer

from examples.mixed_nodes import mixed_topic
from task_service.__main__ import RUNTIME, application
from tests.test_service_topics import AUTH, topic_config
from workflow_runtime import InputBinding, ProgramNode, RuntimeLimits, WorkflowDefinition, open_runtime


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
