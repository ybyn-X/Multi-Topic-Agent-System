"""Real host stop, failed launch, recovery and inspection while the host is offline."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Thread
import time

import pytest

from task_service import host_monitor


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
    public = host_monitor.read_sample(release, sample)
    assert 'private' not in json.dumps(public)
    revision.write_text('b' * 40, encoding='ascii')
    with pytest.raises(ValueError, match='different release'):
        host_monitor.read_sample(host_monitor.read_release(revision), sample)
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
    revision.write_text(version.stdout.strip() if version.returncode == 0 else 'a' * 40, encoding='ascii')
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
            duplicate = probe()
            assert not duplicate['changed'] and duplicate['outage_id'] == first['outage_id']
            first_id, = monitor('inspect')['investigations']
            row, = monitor('list')['outages']
            assert row['recovered_at'] is None and row['investigation']['investigation_id'] == first_id
            assert row['investigation']['conclusion']['decision'] == 'needs_input'
            with running_host():
                recovered = probe()
                assert recovered == dict(health='ready', outage_id=first['outage_id'], changed=True)
            settings.write_text(good + 'unknown_setting=true\n', encoding='utf-8')
            failed = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, timeout=30)
            assert failed.returncode and b'Unknown deployment settings' in failed.stderr
            sample = tmp_path / 'sample.json'
            sample.write_text(json.dumps(dict(release=revision.read_text(), steps='Start with unknown_setting=true.',
                                              observed='Unknown deployment settings', expected='Use a supported setting.')),
                              encoding='utf-8')
            second = probe()
            assert second['outage_id'] != first['outage_id'] and second['changed']
            second_id, = monitor('inspect', '--outage', second['outage_id'], '--sample', str(sample))['investigations']
            assert monitor('inspect', '--outage', second['outage_id'], '--sample', str(sample))['investigations'] == []
            monitor('inspect', '--outage', first['outage_id'], '--sample', str(sample), error='different evidence')
            assert monitor('inspect')['investigations'] == []
            one, two = monitor('list')['outages']
            assert one['recovered_at'] and one['investigation']['investigation_id'] == first_id
            assert two['recovered_at'] is None and two['investigation']['investigation_id'] == second_id
            assert two['investigation']['conclusion']['decision'] == 'repairable'
            assert two['evidence'][1]['sample']['observed'] == 'Unknown deployment settings'
            assert [c['trigger']['outage_id'] for c in calls] == [one['outage_id'], two['outage_id']]
            assert all('task_id' not in c['trigger'] and c['trigger']['release'] == revision.read_text() for c in calls)
            print(f"Offline host investigations: {first_id} (recovered), {second_id} (repairable)")
            with pytest.raises(ValueError, match='separate monitor'):
                host_monitor.observe(state, port + 1, revision)
        finally:
            server.shutdown()
            thread.join()
