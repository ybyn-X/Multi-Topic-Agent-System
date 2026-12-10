"""Run historical replay queries through real loopback admissions, reload and restart."""
import asyncio
import json
from pathlib import Path
import subprocess

import pytest
from aiohttp.test_utils import TestClient, TestServer

from workflow_runtime import WorkflowError
from task_service import replay
from task_service.__main__ import RUNTIME, application
from tests.test_service_topics import AUTH, TOPIC, topic_config, write_topic


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def instance(tmp_path, monkeypatch):
    # A deterministic deployment pin also allows this acceptance to run during local edits.
    if replay.deployment_code() is None:
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
        monkeypatch.setattr(replay, 'deployment_code', lambda: {'kind': 'git', 'root': str(ROOT), 'revision': revision})
    monkeypatch.setenv('TASK_API_TOKEN', 'topic-contract-token')
    config = topic_config(tmp_path)
    write_topic(config)
    settings = tmp_path / 'service.toml'
    settings.write_text('state_dir="state"\nconfig_dir="config"\ndefault_topic="draft-review"\n'
                        'workflow_modules=["examples.mixed_nodes:mixed_topic"]\n', encoding='utf-8')
    return config, settings


async def admit(client, body):
    result = await client.post('/tasks', json=body, headers=AUTH)
    assert result.status == 202, await result.text()
    return (await result.json())['task_id']


async def receipt(client, task_id):
    result = await client.get(f'/tasks/{task_id}/replay', headers=AUTH)
    assert result.status == 200 and result.headers['Cache-Control'] == 'no-store'
    return await result.json()


def test_versions_survive_inflight_reload_restart_and_missing_material(instance, tmp_path, monkeypatch):
    config, settings = instance

    async def run():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            runtime = app[RUNTIME]
            accepted, release = asyncio.Event(), asyncio.Event()
            original = runtime._execute

            async def pause(*args, **kwargs):
                accepted.set()
                await release.wait()
                return await original(*args, **kwargs)

            monkeypatch.setattr(runtime, '_execute', pause)
            pending = asyncio.create_task(admit(client, {'text': 'first', 'retain_replay_input': True}))
            try:
                await asyncio.wait_for(accepted.wait(), 10)
                task_id = await pending
                first = await receipt(client, task_id)
                assert first['replayable'] and first['inputs'] == {'text': 'first'}
                definition = first['definition']
                old_source = definition['files'][definition['source']['ref']]
                assert old_source['nodes'][0]['prompt_template'] == 'draft:{text}'
                write_topic(config, TOPIC.replace('draft:{text}', 'changed:{text}'))
                assert (await client.post('/admin/reload', headers=AUTH)).status == 200
            finally:
                release.set()
                await pending
            assert (await runtime.wait(task_id)).result == {'answer': 'review:draft:first'}
            task2 = await admit(client, {'text': 'second', 'retain_replay_input': True})
            second = await receipt(client, task2)
            assert second['execution_version'] != first['execution_version']
            assert (await runtime.wait(task2)).result == {'answer': 'review:changed:second'}
            assert await receipt(client, task_id) == first

        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            task3 = await admit(client, {'text': 'third', 'retain_replay_input': True})
            assert (await receipt(client, task3))['execution_version'] == second['execution_version']
            assert await receipt(client, task_id) == first
            events = await app[RUNTIME].events(task_id, view='program', limit=1)
            refs = events.events[0].payload
            assert 'first' not in json.dumps(refs)
            archive = tmp_path / 'state/replay'
            (archive / 'samples' / refs['sample_ref']).write_text('{}', encoding='utf-8')
            assert (await receipt(client, task_id))['reason'] == 'sample_unavailable'
            assert (await receipt(client, task2))['replayable']
            (archive / 'versions' / refs['execution_version']).unlink()
            assert (await receipt(client, task_id))['reason'] == 'definition_unavailable'
            (archive / 'code' / refs['code_ref']).unlink()
            assert (await receipt(client, task2))['reason'] == 'deployment_unavailable'

    asyncio.run(run())


def test_archive_requires_explicit_authority_and_complete_material(instance, tmp_path):
    config, settings = instance

    async def run():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            runtime = app[RUNTIME]
            current = await admit(client, {'text': 'unretained input'})
            old = await runtime.submit('draft-review', {'text': 'legacy'})
            denied = await receipt(client, current)
            assert denied['reason'] == 'input_not_authorized' and 'inputs' not in denied
            assert 'definition' in denied and 'code' in denied
            assert (await receipt(client, old.task_id))['reason'] == 'legacy_admission'
            assert (await client.get('/tasks/missing/replay', headers=AUTH)).status == 404
            headers = {'Origin': str(client.make_url(''))}
            assert (await client.get(f'/tasks/{current}/replay', headers=headers)).status == 403
            assert (await client.post('/tasks', json={'text': 'x', 'retain_replay_input': True},
                                      headers=headers)).status == 403
            assert (await client.post('/tasks', json={'text': 'x', 'retain_replay_input': 1},
                                      headers=AUTH)).status == 400
            private = await admit(client, {'text': '{"password":"forbidden-literal"}', 'retain_replay_input': True})
            assert (await receipt(client, private))['reason'] == 'private_input'
            workspace = await admit(client, {'text': 'x', 'workspace': str(tmp_path), 'retain_replay_input': True})
            assert (await receipt(client, workspace))['reason'] == 'workspace_not_captured'
            path = config / 'agents/shipping/config.toml'
            with path.open('a', encoding='utf-8') as stream:
                stream.write('\n[metadata]\nopaque = "forbidden-literal"\n')
            assert (await client.post('/admin/reload', headers=AUTH)).status == 200
            blocked = await admit(client, {'text': 'private edit', 'retain_replay_input': True})
            protected = await receipt(client, blocked)
            assert protected['reason'] == 'private_definition' and protected['execution_version']
            files = (tmp_path / 'state/replay').rglob('*')
            assert all(b'forbidden-literal' not in path.read_bytes() for path in files if path.is_file())
            assert not list((tmp_path / 'state/replay/samples').glob('*'))

    asyncio.run(run())


def test_neutral_program_samples_keep_original_inputs_and_code(instance):
    _, settings = instance
    cases = json.loads((ROOT / 'examples/replay_samples.json').read_text(encoding='utf-8'))

    async def run():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            for case in cases:
                task_id = await admit(client, {'topic': case['topic'], **case['inputs'], 'retain_replay_input': True})
                result = await app[RUNTIME].wait(task_id)
                assert result.status == case['baseline_status']
                material = await receipt(client, task_id)
                assert material['replayable'] and material['inputs'] == case['inputs']
                assert material['definition']['programs'] == {
                    'read_sample': 'examples.mixed_nodes:read_sample', 'accept': 'examples.mixed_nodes:accept'}
                assert material['definition']['source']['ref'] == 'examples.mixed_nodes:mixed_topic'
                assert material['definition']['revision'] == material['code']['revision']
    asyncio.run(run())


def test_rejected_admission_never_saves_plaintext_and_failed_storage_is_explicit(instance, tmp_path, monkeypatch):
    _, settings = instance

    async def run():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            async def reject(*args, **kwargs):
                raise WorkflowError('STORE_UNAVAILABLE')

            body = {'text': 'only after acceptance', 'retain_replay_input': True}
            with monkeypatch.context() as patch:
                patch.setattr(app[RUNTIME], 'submit', reject)
                result = await client.post('/tasks', headers=AUTH, json=body)
                assert result.status == 503
                assert not list((tmp_path / 'state/replay/samples').glob('*'))

            def fail(*args):
                raise OSError('sample volume unavailable')

            monkeypatch.setattr(replay.ReplayArchive, 'save_sample', fail)
            task_id = await admit(client, body)
            assert (await app[RUNTIME].wait(task_id)).status == 'succeeded'
            assert (await receipt(client, task_id))['reason'] == 'sample_unavailable'
    asyncio.run(run())
