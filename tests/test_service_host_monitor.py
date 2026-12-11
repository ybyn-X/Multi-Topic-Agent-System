"""Real host stop, failed launch, recovery and inspection while the host is offline."""
import asyncio
from argparse import Namespace
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, Thread
import time

import pytest

from langchain_core.messages import AIMessage

from task_service import host_monitor
from workflow_runtime.evidence import EvidenceRedactor
from workflow_runtime.inspection import inspection_definition


ROOT = Path(__file__).resolve().parents[1]


def test_public_probe_material_is_bounded_and_pinned(tmp_path, monkeypatch):
    release = 'a' * 40
    revision = tmp_path / 'REVISION'
    revision.write_text(release, encoding='ascii')
    sample = tmp_path / 'sample.json'
    monkeypatch.setenv('TASK_API_TOKEN', 'local-private-token')
    data = dict(release=release, steps='local-private-token', observed='{"password":"private"}', expected='ready')
    sample.write_text(json.dumps(data), encoding='utf-8')
    assert host_monitor.read_release(revision) == release
    public = host_monitor.read_sample({release}, sample)
    assert 'private' not in json.dumps(public)
    data['steps'] = 'x' + ' ' * 2047
    sample.write_text(json.dumps(data), encoding='utf-8')
    assert host_monitor.read_sample({release}, sample)['steps'] == data['steps']
    data['steps'] += ' '
    sample.write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(ValueError):
        host_monitor.read_sample({release}, sample)
    data['steps'] = 'try startup'
    sample.write_text(json.dumps(data), encoding='utf-8')
    revision.write_text('b' * 40, encoding='ascii')
    with pytest.raises(ValueError, match='different release'):
        host_monitor.read_sample({host_monitor.read_release(revision)}, sample)
    revision.unlink()
    assert host_monitor.read_release(revision) is None


def test_outage_cycle_and_offline_investigation(tmp_path):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    calls = []

    class ModelEndpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            case = json.loads(request['messages'][-1]['content'])
            calls.append(case)
            # Deliberately suggest repair for both cases to exercise the evidence gate.
            answer = dict(decision='repairable', reason='The service could not start.',
                          expected_behavior='The configured service should become ready.',
                          evidence_seqs=[e['seq'] for e in case['evidence']])
            reply = json.dumps(dict(id='local', object='chat.completion', created=1, model=request['model'],
                                    choices=[dict(index=0, finish_reason='stop', message=dict(
                                        role='assistant', content=json.dumps(answer)))])).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, format, *args):
            pass

    state = tmp_path / 'monitor'
    revision = tmp_path / 'REVISION'
    # Identify the host code under test even in exported source bundles.
    version = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True, text=True)
    release_a = version.stdout.strip() if version.returncode == 0 else 'a' * 40
    release_b = 'b' * 40
    revision.write_text(release_a, encoding='ascii')
    settings = tmp_path / 'service.toml'
    good = f'state_dir="host"\nport={port}\n'
    settings.write_text(good, encoding='utf-8')
    command = [sys.executable, '-m', 'task_service', '--config', str(settings)]

    def monitor(action, *options, error=None):
        result = subprocess.run([sys.executable, '-m', 'task_service.host_monitor', action,
                                 '--state', str(state), *options], cwd=ROOT, env=env, capture_output=True,
                                text=True, encoding='utf-8', timeout=45)
        if error is not None:
            assert result.returncode != 0 and error in result.stderr
            return
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def probe(*options):
        return monitor('probe', '--port', str(port), '--revision-file', str(revision), *options)

    @contextmanager
    def running_host():
        with (tmp_path / 'host.log').open('ab') as log:
            process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 35
                while host_monitor.probe_health(port) != 'ready':
                    assert process.poll() is None and time.monotonic() < deadline
                    time.sleep(0.1)
                yield
            finally:
                process.terminate()
                process.wait(timeout=15)

    with ThreadingHTTPServer(('127.0.0.1', 0), ModelEndpoint) as server:
        env = {**os.environ, 'OPENAI_API_KEY': 'local-test', 'TASK_API_TOKEN': 'local-test-token',
               'OPENAI_BASE_URL': f'http://127.0.0.1:{server.server_port}/v1', 'NO_PROXY': '127.0.0.1,localhost',
               'LANGCHAIN_TRACING_V2': 'false', 'LANGSMITH_TRACING': 'false', 'PYTHONIOENCODING': 'utf-8'}
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with running_host():
                assert probe()['health'] == 'ready'
            first = probe()
            assert first['changed'] and first['health'] in ('unreachable', 'timeout')
            # Read an existing outage in the previous on-disk format.
            path = state / 'outages.json'
            old = json.loads(path.read_text(encoding='utf-8'))
            old['outages'][0]['evidence'][0].pop('release')
            path.write_text(json.dumps(old), encoding='utf-8')
            duplicate = probe()
            assert not duplicate['changed'] and duplicate['outage_id'] == first['outage_id']
            first_id, = monitor('inspect')['investigations']
            row, = monitor('list')['outages']
            assert row['evidence'][0]['release'] == release_a
            assert row['recovered_at'] is None and row['investigation']['investigation_id'] == first_id
            assert row['investigation']['conclusion']['decision'] == 'needs_input'
            with running_host():
                recovered = probe()
                assert recovered == dict(health='ready', outage_id=first['outage_id'], changed=True)
            second = probe()
            assert second['outage_id'] != first['outage_id'] and second['changed']
            revision.write_text(release_b, encoding='ascii')
            settings.write_text(good + 'unknown_setting=true\n', encoding='utf-8')
            failed = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, timeout=30)
            assert failed.returncode and b'Unknown deployment settings' in failed.stderr
            sample = tmp_path / 'sample.json'
            sample.write_text(json.dumps(dict(release=revision.read_text(), steps='Start with unknown_setting=true.',
                                              observed='Unknown deployment settings', expected='Use a supported setting.')),
                              encoding='utf-8')
            changed = probe()
            assert changed['outage_id'] == second['outage_id'] and changed['changed']
            assert not probe()['changed']
            second_id, = monitor('inspect', '--outage', second['outage_id'], '--sample', str(sample))['investigations']
            revision.write_text('c' * 40, encoding='ascii')
            assert probe()['outage_id'] == second['outage_id']
            assert monitor('inspect', '--outage', second['outage_id'], '--sample', str(sample))['investigations'] == []
            monitor('inspect', '--outage', first['outage_id'], '--sample', str(sample), error='different release')
            assert monitor('inspect')['investigations'] == []
            one, two = monitor('list')['outages']
            assert one['recovered_at'] and one['investigation']['investigation_id'] == first_id
            assert two['recovered_at'] is None and two['investigation']['investigation_id'] == second_id
            assert two['investigation']['conclusion']['decision'] == 'repairable'
            facts = {e['seq']: e for e in two['evidence']}
            assert len(facts) == len(two['evidence']) == 4
            assert [e['release'] for e in two['evidence'] if e['kind'] == 'host.unavailable'] == [
                release_a, release_b, 'c' * 40]
            decision = two['investigation']['conclusion']
            cited = [facts[seq] for seq in decision['evidence_seqs']]
            assert [(e['kind'], e.get('release')) for e in cited] == [
                ('host.unavailable', release_b), ('host.reproduction', None)]
            assert cited[1]['sample']['observed'] == 'Unknown deployment settings'
            assert two['investigation']['trigger']['release'] == release_b
            assert two['investigation']['trigger']['seq'] == cited[0]['seq']
            assert two['release'] == 'c' * 40
            assert [c['trigger']['outage_id'] for c in calls] == [one['outage_id'], two['outage_id']]
            assert all('task_id' not in c['trigger'] for c in calls)
            assert [c['trigger']['release'] for c in calls] == [release_a, release_b]
            print(f"Offline host investigations: {first_id} (recovered), {second_id} (repairable)")
            with pytest.raises(ValueError, match='separate monitor'):
                host_monitor.observe(state, port + 1, revision)
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(('seqs', 'decision'), [([1], 'needs_input'), ([2], 'needs_input'), ([1, 2], 'repairable')])
def test_repair_requires_probe_and_sample(seqs, decision):
    release = 'a' * 40
    case = {'trigger': {'kind': 'host.unavailable', 'seq': 1, 'release': release},
            'evidence': [{'kind': 'host.unavailable', 'seq': 1, 'release': release},
                         {'kind': 'host.reproduction', 'seq': 2, 'sample': {'release': release}}]}
    message = AIMessage(content=json.dumps(dict(decision='repairable', reason='startup failed',
                                                expected_behavior='ready', evidence_seqs=seqs)))
    node, = inspection_definition(EvidenceRedactor(())).nodes
    assert node.output_adapter({'case': case, 'messages': [message]})['decision'] == decision


def test_watch_records_recovery_after_overlapping_probe(tmp_path):
    held = Event()
    release_request = Event()

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            if not held.is_set():
                held.set()
                release_request.wait(5)
                self.send_error(503)
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ready"}')

        def log_message(self, format, *args):
            pass

    async def overlap(port):
        args = Namespace(command='probe', state=tmp_path, revision_file=tmp_path / 'REVISION', watch=True, port=port)
        first = asyncio.create_task(asyncio.to_thread(host_monitor.observe, tmp_path, port, args.revision_file))
        assert await asyncio.to_thread(held.wait, 5)
        watch = asyncio.create_task(host_monitor.run(args))
        try:
            await asyncio.sleep(0)
            if watch.done():
                watch.result()
            release_request.set()
            assert (await first)['changed']
            async with asyncio.timeout(6):
                while not host_monitor.load_history(tmp_path)['outages'][0]['recovered_at']:
                    await asyncio.sleep(.05)
            assert not watch.done()
        finally:
            release_request.set()
            watch.cancel()
            await asyncio.gather(first, watch, return_exceptions=True)

    with ThreadingHTTPServer(('127.0.0.1', 0), Health) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            asyncio.run(overlap(server.server_port))
        finally:
            server.shutdown()
            thread.join()


def test_report_includes_probe_committed_before_its_investigation(tmp_path, monkeypatch):
    from workflow_runtime import open_runtime
    from workflow_runtime.journal import RunContext

    monkeypatch.setattr(host_monitor, 'probe_health', lambda port: 'unreachable')
    revision = tmp_path / 'REVISION'
    revision.write_text('a' * 40, encoding='ascii')
    outage_id = host_monitor.observe(tmp_path, 8765, revision)['outage_id']
    ledger_read = host_monitor.InspectionReader.investigations

    async def run():
        async with open_runtime([], tmp_path / 'inspections') as runtime:
            async def read_after_new_admission(reader):
                revision.write_text('b' * 40, encoding='ascii')
                assert host_monitor.observe(tmp_path, 8765, revision)['outage_id'] == outage_id
                trigger = dict(kind='host.unavailable', outage_id=outage_id, seq=3, release='b' * 40)
                sample = dict(release='b' * 40, steps='Start B', observed='Startup failed', expected='Ready')
                ctx = RunContext('investigation-b')
                await runtime.lifecycle.accept(ctx, 'inspect-evidence', metadata={
                    'trigger': trigger, 'host_reproduction': sample})
                await runtime.lifecycle.start_task(ctx)
                await runtime.lifecycle.end_task(ctx, 'succeeded', result={
                    'trigger': trigger, 'decision': 'repairable', 'evidence_seqs': [3, 4]})
                return await ledger_read(reader)

            monkeypatch.setattr(host_monitor.InspectionReader, 'investigations', read_after_new_admission)
            row, = (await host_monitor.report(tmp_path))['outages']
            assert row['release'] == 'b' * 40
            assert [fact['seq'] for fact in row['evidence']] == [1, 3, 4]
            probe, sample = row['evidence'][1:]
            assert probe['release'] == sample['sample']['release'] == row['investigation']['trigger']['release']
            assert row['investigation']['conclusion']['evidence_seqs'] == [probe['seq'], sample['seq']]

    asyncio.run(run())
