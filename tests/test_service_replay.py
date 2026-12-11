"""Run historical replay queries through real loopback admissions, reload and restart."""
import asyncio
from base64 import urlsafe_b64encode
from dataclasses import replace
from hashlib import sha256
from importlib import import_module
import os
import shutil
from site import getsitepackages
import sys
import json
from pathlib import Path
import subprocess

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from agent_factory import AgentFactory
from agent_factory.configuration import load_definition
from examples.mixed_nodes import mixed_topic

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


def external_final_topic():
    return replace(mixed_topic(), final_output=import_module('unversioned_formatter').finish)


def test_external_workflow_callback_changes_result_without_replay_claim(instance, tmp_path, monkeypatch):
    _, settings = instance
    settings.write_text(settings.read_text().replace('examples.mixed_nodes:mixed_topic',
                        f'{__name__}:external_final_topic'), encoding='utf-8')
    (tmp_path / 'unversioned_formatter.py').write_text(
        "def finish(outputs):\n    return outputs['check']['answer']\n"
        "def upper(outputs):\n    return outputs['check']['answer'].upper()\n", encoding='utf-8')
    monkeypatch.syspath_prepend(str(tmp_path))

    async def run():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            for expected in ('amber', 'AMBER'):
                task = await admit(client, {'topic': 'sample-check', 'text': '{"sample":"amber"}',
                                             'retain_replay_input': True})
                assert (await app[RUNTIME].wait(task)).result == expected
                result = await receipt(client, task)
                assert not result['replayable'] and result['reason'] == 'callback_unversioned'
                module = import_module('unversioned_formatter')
                monkeypatch.setattr(module, 'finish', module.upper)
                assert (await client.post('/admin/reload', headers=AUTH)).status == 200
    try:
        asyncio.run(run())
    finally:
        sys.modules.pop('unversioned_formatter', None)


def test_stored_release_verifies_actual_installed_files(instance, tmp_path, monkeypatch):
    _, settings = instance
    root = tmp_path / 'release'
    env = root / 'venv'
    python = env / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    python.parent.mkdir(parents=True)
    # Actual interpreter and installed source files, with an isolated wheel RECORD.
    shutil.copy2(sys.executable, python)
    packages = next(Path(p) for p in getsitepackages([str(env)]) if p.endswith('site-packages'))
    packages.mkdir(parents=True)
    dist = packages / 'session_agent_runtime-0.1.0.dist-info'
    dist.mkdir()
    names = ['task_service/__main__.py', 'workflow_runtime/runtime.py', 'agent_factory/factory.py']
    for name in names:
        path = packages / name
        path.parent.mkdir()
        path.write_bytes((ROOT / name).read_bytes())
    program = packages / 'installed_reader.py'
    program.write_text(
        "from workflow_runtime import WorkflowDefinition, ProgramNode, InputBinding\n"
        "def read(text):\n    return {'answer': text}\n"
        "def result(nodes):\n    return nodes['read']\n"
        "def topic():\n    node = ProgramNode('read', 'read', (InputBinding('text', 'text'),), ('answer',))\n"
        "    return WorkflowDefinition('scan', {'text': str}, (node,), result, programs={'read': read})\n",
        encoding='utf-8')

    def record_wheel(directory, members, metadata):
        directory.mkdir(exist_ok=True)
        (directory / 'METADATA').write_text(metadata, encoding='ascii')
        records = []
        for name in [*members, directory.name + '/METADATA']:
            content = (packages / name).read_bytes()
            digest = urlsafe_b64encode(sha256(content).digest()).rstrip(b'=').decode('ascii')
            records.append(f'{name},sha256={digest},{len(content)}')
        (directory / 'RECORD').write_text('\n'.join([*records, directory.name + '/RECORD,,']), encoding='ascii')

    record_wheel(dist, names, 'Name: session-agent-runtime\nVersion: 0.1.0\n'
                 'Provides-Extra: production\nRequires-Dist: langgraph[backend]==1; extra == "production"\n'
                 'Requires-Dist: dev-only; extra == "dev"\n')
    graph = packages / 'langgraph' / 'runner.py'
    graph.parent.mkdir()
    graph.write_bytes(b'ENABLED = True\n')
    record_wheel(packages / 'langgraph-1.dist-info', ['langgraph/runner.py'], 'Name: langgraph\nVersion: 1\n'
                 'Provides-Extra: backend\nRequires-Dist: graph-backend>=2; extra == "backend"\n'
                 'Requires-Dist: future-python; python_version > "8"\n')
    backend = packages / 'graph_backend.py'
    backend.write_bytes(b'VERSION = 2\n')
    record_wheel(packages / 'graph_backend-2.dist-info', [backend.name], 'Name: graph-backend\nVersion: 2\n')
    record_wheel(packages / 'reader_plugin-1.dist-info', [program.name], 'Name: reader-plugin\nVersion: 1\n'
                 'Requires-Dist: tiktoken\n')
    support = packages / 'tiktoken.py'
    support.write_bytes(b'READY = True\n')
    record_wheel(packages / 'tiktoken-1.dist-info', [support.name], 'Name: tiktoken\nVersion: 1\n')
    revision = '2' * 40
    (root / 'REVISION').write_text(revision, encoding='ascii')
    monkeypatch.syspath_prepend(str(packages))
    monkeypatch.setattr(replay, 'deployment_code', lambda: {'kind': 'release', 'root': str(root), 'revision': revision})
    settings.write_text('state_dir="state"\nconfig_dir="config"\nworkflow_modules=["installed_reader:topic"]\n',
                        encoding='utf-8')

    async def run():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            task = await admit(client, {'topic': 'scan', 'text': 'amber', 'retain_replay_input': True})
            assert (await app[RUNTIME].wait(task)).result == {'answer': 'amber'}
            evidence = await receipt(client, task)
            assert evidence['replayable']
            refs = (await app[RUNTIME].events(task, view='program', limit=1)).events[0].payload
            stored = json.loads((tmp_path / 'state/replay/code' / refs['code_ref']).read_bytes())
            stored['records'] = stored.pop('production_records')
            assert not replay._code_available(stored)
            assert set(evidence['definition']['packages']) == {
                'session_agent_runtime-0.1.0.dist-info', 'langgraph-1.dist-info', 'graph_backend-2.dist-info',
                'reader_plugin-1.dist-info', 'tiktoken-1.dist-info'}
            for required_file in (graph, backend, support):
                original = required_file.read_bytes()
                required_file.unlink()
                assert (await receipt(client, task))['reason'] == 'deployment_unavailable'
                required_file.write_bytes(original.lower())
                assert (await receipt(client, task))['reason'] == 'deployment_unavailable'
                required_file.write_bytes(original)
                assert (await receipt(client, task))['replayable']
            original = program.read_bytes()
            program.write_bytes(original.replace(b'answer', b'ANSWER'))
            assert (await receipt(client, task))['reason'] == 'deployment_unavailable'
            program.write_bytes(original)
            assert (await receipt(client, task))['replayable']
            (packages / 'workflow_runtime/runtime.py').unlink()
            assert (await receipt(client, task))['reason'] == 'deployment_unavailable'
            assert python.is_file() and (root / 'REVISION').read_text() == revision
    try:
        asyncio.run(run())
    finally:
        sys.modules.pop('installed_reader', None)


def test_tool_order_round_trips_through_admission_and_archived_agent(instance):
    config, settings = instance
    tool_refs = {'shipping_fee': 'tools.shipping:shipping_fee', 'read_file': 'tools.filesystem:read_file'}
    config_file = config / 'agents/shipping/config.toml'
    base = '[model]\nref="tests.test_agent_factory:ScriptedModel"\n'

    def configure(names):
        config_file.write_text(base + '\n[tools]\n' + ''.join(f'{n}="{tool_refs[n]}"\n' for n in names),
                               encoding='utf-8')

    def names(engine):
        return [tool.name for tool in engine.tools]

    async def run():
        first, second = list(tool_refs), list(reversed(tool_refs))
        configure(first)
        app, _ = application(settings)
        factory = AgentFactory(config_dir=config)
        async with TestClient(TestServer(app)) as client:
            tasks = []
            for expected in (first, second):
                configure(expected)
                assert (await client.post('/admin/reload', headers=AUTH)).status == 200
                assert names(factory.create('shipping')) == expected
                task = await admit(client, {'text': 'amber', 'retain_replay_input': True})
                tasks.append(task)
                assert (await app[RUNTIME].wait(task)).status == 'succeeded'
                events = (await app[RUNTIME].events(task, view='program')).events
                contexts = [e.payload['tools'] for e in events if e.kind == 'step.context']
                assert contexts and all([t['function']['name'] for t in tools] == expected for tools in contexts)
            versions = set()
            for task, expected in zip(tasks, (first, second), strict=True):
                material = await receipt(client, task)
                assert material['replayable']
                definition = material['definition']
                name = (Path(definition['config_dir']) / 'agents/shipping/config.toml').as_posix()
                declarations = definition['files'][name]['tools']
                restored = replace(load_definition(config, 'shipping'), tools=declarations)
                assert names(factory.create_from_definition(restored)) == expected
                versions.add(material['execution_version'])
            assert len(versions) == 2
    asyncio.run(run())


def test_model_service_follows_actual_client_without_archiving_credentials(instance, tmp_path, monkeypatch):
    config, settings = instance
    path = config / 'agents/shipping/config.toml'
    path.write_text('[model]\nref="langchain_openai:ChatOpenAI"\nmodel="same-alias"\n', encoding='utf-8')
    monkeypatch.setenv('OPENAI_API_KEY', 'synthetic-replay-key')
    monkeypatch.delenv('OPENAI_API_BASE', raising=False)

    def endpoint(label):
        async def completions(request):
            assert (await request.json())['model'] == 'same-alias'
            return web.json_response({'id': 'local', 'model': 'same-alias', 'created': 1, 'object': 'chat.completion',
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': label}, 'finish_reason': 'stop'}]})
        server = web.Application()
        server.router.add_post('/v1/chat/completions', completions)
        return TestServer(server)

    async def run():
        history = []
        async with endpoint('first') as one, endpoint('second') as two:
            for server, label in [(one, 'first'), (two, 'second')]:
                base = str(server.make_url('/v1/'))
                monkeypatch.setenv('OPENAI_BASE_URL', base)
                app, _ = application(settings)
                async with TestClient(TestServer(app)) as client:
                    task = await admit(client, {'text': 'amber', 'retain_replay_input': True})
                    assert (await app[RUNTIME].wait(task)).result == {'answer': label}
                    material = await receipt(client, task)
                    assert material['replayable']
                    assert material['definition']['model_services'] == {'shipping': {'base_url': base}}
                    if history:
                        assert (await receipt(client, history[0][0])) == history[0][1]
                        assert material['execution_version'] != history[0][1]['execution_version']
                    history.append((task, material))
            monkeypatch.setenv('OPENAI_BASE_URL', str(two.make_url('/v1/')).replace('://', '://user:secret-marker@'))
            app, _ = application(settings)
            async with TestClient(TestServer(app)) as client:
                task = await admit(client, {'text': 'amber', 'retain_replay_input': True})
                assert (await app[RUNTIME].wait(task)).result == {'answer': 'second'}
                assert (await receipt(client, task))['reason'] == 'model_binding_unavailable'
        for path in (tmp_path / 'state/replay').rglob('*'):
            if path.is_file():
                data = path.read_bytes()
                assert b'secret-marker' not in data and b'synthetic-replay-key' not in data
    asyncio.run(run())
