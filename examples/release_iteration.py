"""Exercise two reviewed Topic releases in a disposable repository with the installed pi editing harness."""
import argparse
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from deploy.release import prepare, review_text
from examples.compare_replays import TOPIC, TOPIC_PATH
from examples.mixed_nodes import mixed_topic, read_sample
from task_service.__main__ import application, RUNTIME
from task_service.release import locked_record, read_record
from task_service.repair import git, run as repair
from workflow_runtime import RuntimeLimits, RuntimePolicies, open_runtime
from workflow_runtime.inspection import open_inspector
from workflow_runtime.inspection_events import InspectionReader


def answer(prompt):
    mode, text = prompt.split(' ', 1)
    try:
        value = read_sample(text)['sample']
    except (KeyError, ValueError) as exc:
        if mode == 'strict' or isinstance(exc, ValueError) and mode != 'normalize':
            return {}
        value = 'unknown'
    return {'sample': value, 'accepted': True}


IN_FLIGHT = Event()
FINISH_TASK = Event()


class SampleReader(BaseChatModel):
    previous: str = 'strict'
    replacement: str = 'fallback'

    @property
    def _llm_type(self):
        return 'neutral-sample'

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, **kwargs):
        text = messages[-1].content
        if text == 'strict {"hold":true}':
            IN_FLIGHT.set()
            if not FINISH_TASK.wait(60):
                raise TimeoutError('test did not release the old task')
        if text.startswith('{'):
            case = json.loads(text)
            result = dict(decision='repairable', reason='Sample did not meet the output contract.',
                          expected_behavior=f'Change {self.previous} {{text}} to {self.replacement} {{text}}.',
                          evidence_seqs=[case['trigger']['seq']])
        else:
            result = answer(text)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=json.dumps(result)))])


@contextmanager
def edit_model(previous, replacement):
    """Serve one deterministic edit request over the actual OpenAI streaming protocol."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if body['messages'][-1]['role'] == 'tool':
                delta, finish = {'content': 'Edited the authorized topic.'}, 'stop'
            else:
                edit = {'oldText': previous + ' {text}', 'newText': replacement + ' {text}'}
                schema = body['tools'][0]['function']['parameters']['properties']
                args = {'path': TOPIC_PATH, **({'edits': [edit]} if 'edits' in schema else edit)}
                call = {'index': 0, 'id': 'edit-1', 'type': 'function',
                        'function': {'name': 'repair_edit', 'arguments': json.dumps(args)}}
                delta, finish = {'tool_calls': [call]}, 'tool_calls'
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            for value, reason in [({'role': 'assistant', **delta}, None), ({}, finish)]:
                chunk = {'id': 'completion', 'object': 'chat.completion.chunk', 'model': 'fixture',
                         'created': 1, 'choices': [{'index': 0, 'delta': value, 'finish_reason': reason}]}
                self.wfile.write(('data: ' + json.dumps(chunk) + '\n\n').encode())
            self.wfile.write(b'data: [DONE]\n\n')

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/v1'
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def write_json(directory, name, value):
    path = directory / name
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


async def demonstrate(directory, cli):
    source = Path.cwd()
    protected = directory / 'review.git'
    git(source, 'clone', '--bare', '--no-local', '.', str(protected))
    live = directory / 'instance'
    shutil.copytree(source / 'config/agents/reader', live / 'config/agents/reader')
    target = live / TOPIC_PATH
    target.parent.mkdir(parents=True)
    shutil.copyfile(source / TOPIC_PATH, target)
    settings = live / 'service.toml'
    settings.write_text('state_dir="state"\nconfig_dir="config"\n', encoding='utf-8')
    os.environ['TASK_API_TOKEN'] = 'local-publisher-example'
    os.environ['REPAIR_MODEL_API_KEY'] = 'fixture-only'
    headers = {'Authorization': 'Bearer ' + os.environ['TASK_API_TOKEN']}
    state = live / 'state'
    samples = json.loads(Path('examples/replay_samples.json').read_bytes())

    async def submit(client, app, row):
        response = await client.post('/tasks', json={**row['inputs'], 'topic': row['topic'],
                                                     'retain_replay_input': True}, headers=headers)
        assert response.status == 202, await response.text()
        task = (await response.json())['task_id']
        observed = await app[RUNTIME].wait(task)
        archive = await (await client.get(f'/tasks/{task}/replay', headers=headers)).json()
        assert archive['replayable'], archive.get('reason')
        return observed, archive

    async def submit_mixed(client, app, sample):
        # The original DAG's Agent calls the deployed child. Its actual admitted
        # task supplies the investigation and replay archive when the node fails.
        children = []

        class ChildModel(SampleReader):
            async def _agenerate(self, messages, **kwargs):
                child, archive = await submit(client, app, {**sample, 'inputs': {'text': messages[-1].content}})
                children.append((child, archive))
                if child.status != 'succeeded':
                    raise ValueError('child sample failed')
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content=json.dumps(child.result)))])

        policies = RuntimePolicies(config_dir=source / 'config', model_factory=lambda _: ChildModel())
        async with open_runtime([mixed_topic()], directory / 'mixed-state', RuntimeLimits(2, 2), policies) as runtime:
            handle = await runtime.submit('sample-check', {'text': json.dumps({'sample': sample['inputs']['text']})})
            outer = await runtime.wait(handle.task_id)
        (child, archive), = children
        assert outer.status == child.status
        if child.status == 'succeeded':
            assert outer.result == {'accepted': True, 'answer': json.dumps(child.result)}
        else:
            assert outer.failure['node_key'] == 'process'
        return child, archive, outer.task_id

    async def prepare_round(client, app, cases, previous, replacement):
        rows, responses, criteria = [], {}, {}
        mixed_ids = []
        for sample in cases:
            observed, archive, outer_id = await submit_mixed(client, app, sample)
            mixed_ids.append(outer_id)
            assert observed.status == sample['baseline_status']
            rows.append(dict(case=sample['case'], baseline_status=observed.status, archive=archive))
            for mode in (previous, replacement):
                prompt = mode + ' ' + sample['inputs']['text']
                responses[prompt] = json.dumps(answer(prompt))
            criteria[sample['case']] = answer(replacement + ' ' + sample['inputs']['text'])
        failed = rows[0]['archive']
        audit = directory / 'inspections'
        async with open_inspector(state / 'data', audit,
                                  policies=RuntimePolicies(model_factory=lambda _: SampleReader(
                                      previous=previous, replacement=replacement))) as inspector:
            await inspector.consume()
        investigation, = await InspectionReader(audit).investigations(failed['task_id'])
        assert investigation['trigger']['task_id'] == failed['task_id']
        evidence = directory / replacement
        evidence.mkdir()
        with edit_model(previous, replacement) as endpoint:
            args = SimpleNamespace(investigation=write_json(evidence, 'investigation.json', investigation),
                                   replay=write_json(evidence, 'authorized.json', failed), repo=protected,
                                   state=directory / 'repair-state', pi_cli=cli, endpoint=endpoint, model='fixture',
                                   allow=[TOPIC_PATH], archive_prefix='config', timeout=120, max_attempts=1)
            receipt = await repair(args)
        assert receipt['status'] == 'candidate', receipt.get('reason')
        git(protected, 'fetch', receipt['repository'], 'refs/heads/candidate:refs/heads/' + replacement)
        publication = await prepare(SimpleNamespace(
            state_dir=state, repo=protected, repair=write_json(evidence, 'repair.json', receipt),
            investigation=args.investigation, topic_path=TOPIC_PATH,
            samples=write_json(evidence, 'samples.json', rows), criteria=write_json(evidence, 'criteria.json', criteria),
            responses=write_json(evidence, 'responses.json', {'reader': responses})))
        assert publication['status'] == 'awaiting_merge', publication
        release_id = publication['release_id']
        with locked_record(state, release_id) as path:
            record = read_record(path)
            (evidence / 'review.md').write_text(review_text(record), encoding='utf-8')
        return record, failed, criteria, mixed_ids

    def merge(record):
        tip = git(protected, 'commit-tree', record['candidate_tree'], '-p', record['baseline'],
                  '-m', 'Review accepted in isolated repository').decode().strip()
        git(protected, 'update-ref', 'refs/heads/main', tip, record['baseline'])
        return tip

    app, _ = application(settings)
    async with TestClient(TestServer(app)) as client:
        record, failed, criteria, mixed_ids = await prepare_round(client, app, samples, 'strict', 'fallback')
        release_id = record['release_id']
        route = '/admin/releases/' + release_id + '/apply'
        pending = await (await client.post(route, headers=headers)).json()
        assert pending['reason'] == 'awaiting_merge'
        before, previous = await submit(client, app, samples[0])
        assert before.status == 'failed' and previous['execution_version'] == failed['execution_version']
        # Simulate the developer's squash merge only in the example's private protected repo.
        tip = merge(record)
        # Inject a real reload failure without damaging the last accepted config on disk.
        settings.write_text(settings.read_text(encoding='utf-8') + 'port=8766\n', encoding='utf-8')
        denied = await (await client.post(route, headers=headers)).json()
        assert denied['status'] == 'merged' and denied['reason'] == 'service_settings_changed', denied
    app, _ = application(settings)
    async with TestClient(TestServer(app)) as client:
        old, recovered = await submit(client, app, samples[0])
        assert old.status == 'failed' and recovered['execution_version'] == failed['execution_version']
        from examples import release_iteration as model_module
        inflight = await client.post('/tasks', json={'topic': 'sample-check', 'text': '{"hold":true}',
                                     'retain_replay_input': True}, headers=headers)
        inflight_id = (await inflight.json())['task_id']
        try:
            assert await asyncio.to_thread(model_module.IN_FLIGHT.wait, 10)
            applied = await (await client.post(route, headers=headers)).json()
            assert applied['status'] == 'active', applied
            first, new = await submit(client, app, samples[0])
        finally:
            model_module.FINISH_TASK.set()
        assert (await app[RUNTIME].wait(inflight_id)).status == 'failed'
        prior = await (await client.get(f'/tasks/{inflight_id}/replay', headers=headers)).json()
        assert prior['execution_version'] == failed['execution_version']
        assert first.result == criteria[samples[0]['case']]
        assert new['execution_version'] == applied['activated_version'] != failed['execution_version']
        control, _ = await submit(client, app, samples[1])
        assert control.result == criteria[samples[1]['case']]
        assert await (await client.post(route, headers=headers)).json() == applied
        historical = await (await client.get(f"/tasks/{old.task_id}/replay", headers=headers)).json()
        assert historical == recovered
    app, _ = application(settings)
    async with TestClient(TestServer(app)) as client:
        fresh, restored, fixed_mixed_id = await submit_mixed(client, app, samples[0])
        assert fresh.result == first.result and restored['execution_version'] == new['execution_version']
        assert restored['definition']['config_revision'] == tip and restored['code'] == failed['code']
        blank = {**samples[0], 'case': 'blank-sample', 'inputs': {'text': '{"sample":" "}'}}
        second, _, expected, _ = await prepare_round(client, app, [blank, samples[1]], 'fallback', 'normalize')
        assert second['baseline'] == tip
        tip2 = merge(second)
        second_route = '/admin/releases/' + second['release_id'] + '/apply'
        applied2 = await (await client.post(second_route, headers=headers)).json()
        assert applied2['status'] == 'active', applied2
    app, _ = application(settings)
    async with TestClient(TestServer(app)) as client:
        last, final_archive, _ = await submit_mixed(client, app, blank)
        assert last.result == expected['blank-sample'] and final_archive['definition']['config_revision'] == tip2
        assert final_archive['code'] == failed['code']
        assert await (await client.get(f"/tasks/{first.task_id}/replay", headers=headers)).json() == new
    print(json.dumps(dict(**applied, original_task=failed['task_id'], first_new_task=first.task_id,
                          cases=[(r['case'], r['baseline']['passed'], r['candidate']['passed'])
                                 for r in record['replay']['samples']], failed_reload=denied['reason'],
                          mixed_original=mixed_ids[0], mixed_fixed=fixed_mixed_id,
                          second_release=applied2, restart_verified=True, duplicate_verified=True), indent=2))


def run(directory, cli):
    source = directory / 'source'
    source.mkdir()
    project = Path(__file__).resolve().parents[1]
    # Pin the actual running source (including local changes) in this demonstration's own Git history.
    files = [Path('examples') / name for name in ('compare_replays.py', 'release_iteration.py', 'replay_samples.json',
                                                  'mixed_nodes.py', 'single_node_workflow.py')]
    files += [Path('deploy/release.py'), Path('task_service/repair_pi.mjs')]
    for package in ('agent_factory', 'middleware', 'task_service', 'tools', 'workflow_runtime'):
        files.extend(path.relative_to(project) for path in (project / package).rglob('*.py'))
    for relative in files:
        (source / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(project / relative, source / relative)
    shutil.copyfile(project / 'constraints.txt', source / 'constraints.txt')
    agent = source / 'config/agents/reader'
    agent.mkdir(parents=True)
    (agent / 'config.toml').write_text('[model]\nref="examples.release_iteration:SampleReader"\n', encoding='utf-8')
    (agent / 'SOUL.md').write_text('Read a neutral sample.', encoding='utf-8')
    shutil.copytree(agent, source / 'config/agents/shipping')
    inspector = source / 'config/inspection/agents/inspector'
    inspector.mkdir(parents=True)
    shutil.copyfile(agent / 'config.toml', inspector / 'config.toml')
    (inspector / 'SOUL.md').write_text('Inspect the supplied failure evidence.', encoding='utf-8')
    (source / TOPIC_PATH).parent.mkdir()
    (source / TOPIC_PATH).write_bytes(TOPIC.replace('MODE', 'strict').encode())
    git(source, 'init', '--template=', '-b', 'main')
    git(source, 'add', '.')
    git(source, 'commit', '-m', 'Pin the neutral sample deployment')
    subprocess.run([sys.executable, '-B', '-m', 'examples.release_iteration', '--inside', str(directory),
                    '--pi-cli', str(cli)], cwd=source, check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pi-cli', type=Path, required=True)
    parser.add_argument('--inside', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--directory', type=Path, help='new directory for private materials and the review body')
    args = parser.parse_args()
    if args.inside:
        asyncio.run(demonstrate(args.inside, args.pi_cli))
    elif args.directory:
        args.directory.mkdir()
        run(args.directory.resolve(), args.pi_cli.resolve(strict=True))
    else:
        with TemporaryDirectory(prefix='release-example-') as temporary:
            run(Path(temporary), args.pi_cli.resolve(strict=True))
