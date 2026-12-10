"""Exercise authenticated observation over real HTTP and a live SQLite host."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
import json

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from task_service.__main__ import RUNTIME, application
from task_service import observability
from tests.test_deployment import write_agent_and_topic
from workflow_runtime.contracts import StoreUnavailable
from workflow_runtime.journal import Event, RunContext


AUTH = {'Authorization': 'Bearer local-observe-token'}


@pytest.fixture
def service(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    write_agent_and_topic(config, 'shipping')
    write_agent_and_topic(config, 'general')
    settings = tmp_path / 'service.toml'
    settings.write_text('default_topic="shipping"\nconfig_dir="config"\nstate_dir="state"\n', encoding='utf-8')
    monkeypatch.setenv('TASK_API_TOKEN', 'local-observe-token')
    monkeypatch.setattr(observability, 'POLL_SECONDS', 0.01)
    monkeypatch.setattr(observability, 'HEARTBEAT_SECONDS', 0.03)

    @asynccontextmanager
    async def start(extra_settings=''):
        if extra_settings:
            settings.write_text(settings.read_text(encoding='utf-8') + extra_settings, encoding='utf-8')
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            yield app, client, settings

    return start


async def frame(response):
    lines = []
    while True:
        line = await asyncio.wait_for(response.content.readline(), 5)
        if not line:
            return None
        if line == b'\n':
            if not lines:
                continue
            fields = dict(line.split(':', 1) for line in lines)
            if '' in fields:
                return {'comment': fields[''].strip()}
            result = {'event': fields['event'].strip(), 'data': json.loads(fields['data'])}
            if 'id' in fields:
                result['id'] = int(fields['id'])
            return result
        lines.append(line.decode().rstrip('\n'))


async def all_frames(response):
    frames = []
    while (item := await frame(response)) is not None:
        if 'event' in item:
            frames.append(item)
    return frames


async def accepted(runtime, task_id='probe', topic='shipping'):
    ctx = RunContext(task_id)
    await runtime.lifecycle.accept(ctx, topic)
    return ctx


async def wait_stream_cleanup(app):
    async with asyncio.timeout(2):
        while app[observability.STREAM_TASKS]:
            await asyncio.sleep(0.01)


def test_cancel_active_and_accepted_tasks_over_http(service, monkeypatch):
    from tests.test_deployment import SnapshotModel

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def generate(self, messages, **kwargs):
            if messages[-1].content == 'block':
                entered.set()
                await release.wait()
            return self._generate(messages)

        monkeypatch.setattr(SnapshotModel, '_agenerate', generate)
        async with service() as (app, client, _):
            runtime = app[RUNTIME]
            task = await (await client.post('/tasks', headers=AUTH, json={'text': 'block'})).json()
            path = '/tasks/' + task['task_id']
            try:
                await asyncio.wait_for(entered.wait(), 5)
                response = await client.get(path + '/stream', headers=AUTH)
                assert (await frame(response))['data']['task']['status'] == 'running'
                assert (await client.post(path + '/cancel')).status == 401
                missing = await client.post('/tasks/missing/cancel', headers=AUTH)
                assert missing.status == 404 and await missing.json() == {'error': 'TASK_NOT_FOUND'}
                cancelled = await (await client.post(path + '/cancel', headers=AUTH)).json()
                assert cancelled['status'] == cancelled['nodes'][0]['status'] == 'cancelled'
                assert await (await client.post(path + '/cancel', headers=AUTH)).json() == cancelled
                frames = await all_frames(response)
                assert frames[-1]['event'] == 'terminal' and frames[-1]['data']['task'] == cancelled
                await wait_stream_cleanup(app)
                # Pause a second task after durable admission but before the first start transaction.
                start = runtime.lifecycle.start_task

                async def paused(ctx):
                    await release.wait()
                    await start(ctx)

                monkeypatch.setattr(runtime.lifecycle, 'start_task', paused)
                queued = await (await client.post('/tasks', headers=AUTH, json={'text': 'early'})).json()
                early = await (await client.post('/tasks/' + queued['task_id'] + '/cancel', headers=AUTH)).json()
                assert early['status'] == 'cancelled' and early['started_at'] is None and early['nodes'] == []
                page = await (await client.get('/tasks?status=cancelled', headers=AUTH)).json()
                assert {item['task_id'] for item in page['tasks']} == {task['task_id'], queued['task_id']}
            finally:
                release.set()
    asyncio.run(scenario())


def test_startup_budget_exposed_in_events_and_reload_requires_restart(service, monkeypatch):
    from tests.test_deployment import SnapshotModel

    generate = SnapshotModel._generate

    def metered(self, messages, **kwargs):
        result = generate(self, messages, **kwargs)
        result.generations[0].message.usage_metadata = {'input_tokens': 2, 'output_tokens': 3, 'total_tokens': 5}
        return result

    monkeypatch.setattr(SnapshotModel, '_generate', metered)

    async def scenario():
        async with service('max_tokens=4\n') as (app, client, settings):
            settings.write_text(settings.read_text().replace('max_tokens=4', 'max_tokens=9'))
            reload = await (await client.post('/admin/reload', headers=AUTH)).json()
            assert reload['restart_required'] == ['max_tokens']
            handle = await (await client.post('/tasks', headers=AUTH, json={'text': 'metered'})).json()
            task_id = handle['task_id']
            record = await app[RUNTIME].wait(task_id)
            assert record.failure['code'] == 'TOKEN_BUDGET_EXCEEDED'
            events = await (await client.get(f'/tasks/{task_id}/events', headers=AUTH)).json()
            usage, = [e['payload'] for e in events['events'] if e['kind'] == 'model.usage']
            assert usage['max_tokens'] == 4 and usage['budget_exceeded'] and usage['cumulative']['total_tokens'] == 5
            after = await (await client.post(f'/tasks/{task_id}/cancel', headers=AUTH)).json()
            assert after['status'] == 'failed' and after['ended_at'] == record.ended_at
    asyncio.run(scenario())


def test_http_lists_events_and_status_preserve_reader_results(service):
    async def scenario():
        async with service() as (app, client, settings):
            runtime = app[RUNTIME]
            for path in ('/tasks', '/status', '/stream', '/tasks/missing/events', '/tasks/missing/stream'):
                assert (await client.get(path)).status == 401
            initial = await (await client.get('/status', headers=AUTH)).json()
            assert initial['active_tasks'] == 0 and initial['agent_count'] == initial['topic_count'] == 2
            assert initial['revision'] == 1 and initial['reload_at']
            assert initial['last_reload'] == {'at': None, 'status': 'not_requested'}
            assert initial['io_limits'] == {'active': 4, 'queued': 8}
            assert initial['resources'] == {
                'io': {'active': 0, 'queued': 0, 'active_limit': 4, 'queue_limit': 8},
                'cpu': {'active': 0, 'queued': 0, 'active_limit': 1, 'queue_limit': 0},
            }
            zero_bucket = {'accepted': 0, 'running': 0, 'succeeded': 0,
                           'failed': 0, 'interrupted': 0, 'cancelled': 0}
            assert initial['topics_summary'] == {'general': zero_bucket, 'shipping': zero_bucket}
            a = await accepted(runtime, 'a')
            b = await accepted(runtime, 'b', 'general')
            await runtime.lifecycle.start_task(b)
            c = await accepted(runtime, 'c')
            await runtime.lifecycle.start_task(c)
            await runtime.lifecycle.end_task(c, 'failed', failure={'code': 'TEST_FAILURE'})
            await runtime.journal.emit(a, Event('sample', {'answer': 'safe'}, model=True))
            listing = await (await client.get('/tasks?limit=2', headers=AUTH)).json()
            expected_listing = json.loads(json.dumps(asdict(await runtime.list_tasks(limit=2))))
            for item in expected_listing['tasks']:
                item.update(session_id=None, snapshot_id=None)
            assert listing == expected_listing
            assert listing['next_cursor']
            second = await (await client.get('/tasks', params={'limit': '2', 'cursor': listing['next_cursor']}, headers=AUTH)).json()
            assert [t['task_id'] for t in listing['tasks'] + second['tasks']] == ['c', 'b', 'a']
            for view in ('program', 'model'):
                for after_seq in (0, 1, 100):
                    query = {'view': view, 'after_seq': str(after_seq), 'limit': '1'}
                    response = await client.get('/tasks/a/events', params=query, headers=AUTH)
                    assert response.status == 200
                    expected = asdict(await runtime.events('a', view=view, after_seq=after_seq, limit=1))
                    assert await response.json() == json.loads(json.dumps(expected))
            filtered = await (await client.get('/tasks?topic=shipping&status=accepted&limit=2', headers=AUTH)).json()
            assert [t['task_id'] for t in filtered['tasks']] == ['a']
            current = await (await client.get('/status', headers=AUTH)).json()
            assert current['active_tasks'] == 2
            assert current['topics_summary'] == {
                'general': {'accepted': 0, 'running': 1, 'succeeded': 0,
                            'failed': 0, 'interrupted': 0, 'cancelled': 0},
                'shipping': {'accepted': 1, 'running': 0, 'succeeded': 0,
                             'failed': 1, 'interrupted': 0, 'cancelled': 0},
            }
            settings.write_text(settings.read_text() + 'io_active_limit=1\n', encoding='utf-8')
            assert (await client.post('/admin/reload', headers=AUTH)).status == 200
            reloaded = await (await client.get('/status', headers=AUTH)).json()
            assert reloaded['last_reload']['status'] == 'succeeded' and reloaded['last_reload']['at']
            assert reloaded['revision'] == 2 and reloaded['io_limits'] == initial['io_limits']
            settings.write_text('private-secret = [', encoding='utf-8')
            assert (await client.post('/admin/reload', headers=AUTH)).status == 400
            rejected = await (await client.get('/status', headers=AUTH)).json()
            assert rejected['last_reload']['status'] == 'failed' and rejected['last_reload']['at']
            assert rejected['reload_at'] == reloaded['reload_at'] and rejected['revision'] == 2
            assert 'private-secret' not in json.dumps(rejected)
            assert 'local-observe-token' not in json.dumps(rejected)
            for path in ('/tasks/missing/events', '/tasks/missing/stream'):
                assert (await client.get(path, headers=AUTH)).status == 404
            for path in ('/tasks?limit=0', '/tasks?limit=201', '/tasks?status=invalid', '/tasks?topic=',
                         '/tasks?cursor=broken', '/tasks?limit=2&limit=3', '/tasks?unexpected=1',
                         '/tasks/missing/events?view=bad', '/tasks/a/events?after_seq=-1',
                         '/tasks/a/events?after_seq=9223372036854775808', '/tasks/a/events?limit=501',
                         '/tasks/a/events?limit=1.5', '/tasks/a/stream?view=bad', '/tasks/a/stream?limit=0',
                         '/tasks/a/stream?after_seq=1&after_seq=2', '/status?unknown=1', '/stream?unknown=1'):
                response = await client.get(path, headers=AUTH)
                assert response.status == 400, path
                assert await response.json() == {'error': 'INVALID_PAGE'}
            assert (await client.get('/tasks/a/stream', headers={**AUTH, 'Last-Event-ID': 'bad'})).status == 400
    asyncio.run(scenario())


@pytest.mark.parametrize('view', ['program', 'model'])
def test_live_stream_incremental_events_terminal_and_resume(service, monkeypatch, view):
    async def scenario():
        async with service() as (app, client, _):
            runtime = app[RUNTIME]
            ready, release = asyncio.Event(), asyncio.Event()
            end_task = runtime.lifecycle.end_task

            async def pause_finish(*args, **kwargs):
                ready.set()
                await asyncio.wait_for(release.wait(), 10)
                return await end_task(*args, **kwargs)

            monkeypatch.setattr(runtime.lifecycle, 'end_task', pause_finish)
            response = await client.post('/tasks', json={'text': 'hello'}, headers=AUTH)
            handle = await response.json()
            task_id = handle['task_id']
            try:
                await asyncio.wait_for(ready.wait(), 5)
                response = await client.get(f'/tasks/{task_id}/stream?view={view}&limit=2', headers=AUTH)
                assert response.status == 200 and response.content_type == 'text/event-stream'
                snapshot = await frame(response)
                assert snapshot['event'] == 'snapshot' and snapshot['data']['task']['status'] == 'running'
                await runtime.journal.emit(RunContext(task_id), Event('probe.incremental', {'n': 1}, model=True))
                seen = []
                while True:
                    item = await frame(response)
                    if item.get('event') == 'workflow':
                        seen.append(item)
                        if item['data']['kind'] == 'probe.incremental':
                            break
                release.set()
                tail = await all_frames(response)
                seen.extend(item for item in tail if item['event'] == 'workflow')
                assert tail[-1]['event'] == 'terminal'
                assert tail[-1]['data']['task']['status'] == 'succeeded'
                record = await runtime.wait(task_id)
                expected = (await runtime.events(task_id, view=view, limit=500)).events
                assert [item['data'] for item in seen] == [asdict(event) for event in expected]
                assert [item['id'] for item in seen] == [event.seq for event in expected]
                assert tail[-1]['data']['next_after_seq'] == expected[-1].seq
                assert tail[-1]['data']['task']['result'] == record.result
                await wait_stream_cleanup(app)
                resumed = await client.get(f'/tasks/{task_id}/stream?view={view}&limit=1',
                                           headers={**AUTH, 'Last-Event-ID': str(expected[0].seq)})
                replay = await all_frames(resumed)
                assert replay[0]['event'] == 'snapshot' and replay[-1]['event'] == 'terminal'
                assert [item['data'] for item in replay if item['event'] == 'workflow'] == [asdict(e) for e in expected[1:]]
                override = await client.get(f'/tasks/{task_id}/stream?view={view}&after_seq={expected[-1].seq}',
                                           headers={**AUTH, 'Last-Event-ID': 'invalid-but-overridden'})
                assert [item['event'] for item in await all_frames(override)] == ['snapshot', 'terminal']
            finally:
                release.set()
    asyncio.run(scenario())


@pytest.mark.parametrize('terminal', ['succeeded', 'failed', 'interrupted', 'cancelled'])
def test_terminal_stream_drains_every_page(service, terminal):
    async def scenario():
        async with service() as (app, client, _):
            runtime = app[RUNTIME]
            ctx = await accepted(runtime)
            await runtime.lifecycle.start_task(ctx)
            await runtime.journal.emit(ctx, Event('sample'), *(Event('sample') for _ in range(505)))
            await runtime.journal.emit(ctx, Event('escaped-unicode', {'value': '\ud800'}))
            result = {'value': '\ud800'} if terminal == 'succeeded' else None
            await runtime.lifecycle.end_task(ctx, terminal, result=result)
            response = await client.get('/tasks/probe/stream?limit=200', headers=AUTH)
            frames = await all_frames(response)
            assert frames[0]['event'] == 'snapshot'
            assert frames[-1]['event'] == 'terminal' and frames[-1]['data']['task']['status'] == terminal
            seen = [item for item in frames if item['event'] == 'workflow']
            assert len(seen) == 510 and [item['id'] for item in seen] == list(range(1, 511))
            assert seen[-2]['data']['payload'] == {'value': '\ud800'}
            assert frames[-1]['data']['task']['result'] == result
            assert seen[-1]['data']['kind'] == 'task.' + terminal
            assert frames[-1]['data']['next_after_seq'] == 510
            await wait_stream_cleanup(app)
    asyncio.run(scenario())


def test_stream_heartbeat_disconnect_and_prepared_storage_error(service, monkeypatch):
    async def scenario():
        async with service() as (app, client, _):
            runtime = app[RUNTIME]
            await accepted(runtime)
            response = await client.get('/tasks/probe/stream?after_seq=1', headers=AUTH)
            assert (await frame(response))['event'] == 'snapshot'
            assert await frame(response) == {'comment': 'heartbeat'}
            response.close()
            await wait_stream_cleanup(app)
            read_events = runtime.events
            calls = 0

            async def failing_events(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls > 1:
                    raise StoreUnavailable() from RuntimeError('private-secret')
                return await read_events(*args, **kwargs)

            monkeypatch.setattr(runtime, 'events', failing_events)
            response = await client.get('/tasks/probe/stream', headers=AUTH)
            frames = await all_frames(response)
            assert response.status == 200
            assert frames[-1] == {'event': 'error', 'data': {'error': 'STORE_UNAVAILABLE'}}
            assert 'private-secret' not in json.dumps(frames)
            await wait_stream_cleanup(app)
            # A failure before headers are sent still uses the normal HTTP error.
            response = await client.get('/tasks/probe/stream', headers=AUTH)
            assert response.status == 503 and await response.json() == {'error': 'STORE_UNAVAILABLE'}
    asyncio.run(scenario())


def test_shutdown_cancels_stream_blocked_on_slow_client(service, monkeypatch):
    async def scenario():
        async with service() as (app, client, _):
            await accepted(app[RUNTIME])
            blocked = asyncio.Event()
            write = web.StreamResponse.write

            async def slow_write(self, data):
                if b'event: workflow' in data:
                    blocked.set()
                    await asyncio.Future()
                return await write(self, data)

            monkeypatch.setattr(web.StreamResponse, 'write', slow_write)
            response = await client.get('/tasks/probe/stream', headers=AUTH)
            assert (await frame(response))['event'] == 'snapshot'
            await asyncio.wait_for(blocked.wait(), 5)
            assert app[observability.STREAM_TASKS]
            await asyncio.wait_for(app.shutdown(), 2)
            assert not app[observability.STREAM_TASKS]
            response.close()
    asyncio.run(scenario())


def test_long_unicode_topic_cursor_roundtrips_in_reader_and_http(service):
    async def scenario():
        async with service() as (app, client, _):
            runtime = app[RUNTIME]
            topic = '中' * 500
            await accepted(runtime, 'long-a', topic)
            await accepted(runtime, 'long-b', topic)
            first = await runtime.list_tasks(topic=topic, limit=1)
            assert first.next_cursor
            second = await runtime.list_tasks(topic=topic, limit=1, cursor=first.next_cursor)
            assert [t.task_id for t in first.tasks + second.tasks] == ['long-b', 'long-a']
            assert second.next_cursor is None
            response = await client.get('/tasks', params={'topic': topic, 'limit': '1'}, headers=AUTH)
            assert response.status == 200
            page = await response.json()
            response = await client.get('/tasks', params={'topic': topic, 'limit': '1',
                'cursor': page['next_cursor']}, headers=AUTH)
            assert response.status == 200
            assert [t['task_id'] for t in (await response.json())['tasks']] == ['long-a']
    asyncio.run(scenario())


def test_status_reports_live_io_watermarks_without_blocking_execution(service, monkeypatch):
    from tests.test_deployment import SnapshotModel

    async def scenario():
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def generate(self, messages, **kwargs):
            if messages[-1].content == 'hold-slot':
                first_entered.set()
                await asyncio.wait_for(release_first.wait(), 5)
            return self._generate(messages)

        monkeypatch.setattr(SnapshotModel, '_agenerate', generate)

        async with service('io_active_limit=1\nio_queue_limit=1\n') as (app, client, _):
            runtime = app[RUNTIME]
            first = await (await client.post('/tasks', headers=AUTH, json={'text': 'hold-slot'})).json()
            try:
                await asyncio.wait_for(first_entered.wait(), 5)
                second = await (await client.post('/tasks', headers=AUTH, json={'text': 'wait-in-queue'})).json()

                # Wait until the second task has entered the I/O waiter queue.
                async with asyncio.timeout(5):
                    while True:
                        snapshot = await (await client.get('/status', headers=AUTH)).json()
                        if snapshot['resources']['io']['queued'] == 1:
                            break
                        await asyncio.sleep(0.01)

                assert snapshot['resources'] == {
                    'io': {'active': 1, 'queued': 1, 'active_limit': 1, 'queue_limit': 1},
                    'cpu': {'active': 0, 'queued': 0, 'active_limit': 1, 'queue_limit': 0},
                }
                assert snapshot['topics_summary']['shipping']['running'] == 2
                assert snapshot['active_tasks'] == 2

                # Concurrent /status reads must succeed immediately without blocking dispatch.
                probes = await asyncio.gather(*(client.get('/status', headers=AUTH) for _ in range(5)))
                for probe in probes:
                    assert probe.status == 200
                    data = await probe.json()
                    assert data['resources']['io']['active'] == 1
                    assert data['resources']['io']['queued'] == 1

                release_first.set()
                r1 = await runtime.wait(first['task_id'])
                r2 = await runtime.wait(second['task_id'])
                assert r1.status == 'succeeded' and r2.status == 'succeeded'

                drained = await (await client.get('/status', headers=AUTH)).json()
                assert drained['active_tasks'] == 0
                assert drained['resources']['io'] == {'active': 0, 'queued': 0, 'active_limit': 1, 'queue_limit': 1}
                assert drained['topics_summary']['shipping']['succeeded'] == 2
            finally:
                release_first.set()
    asyncio.run(scenario())


def test_global_stream_snapshot_multi_topic_updates_and_no_payload_leak(service, monkeypatch):
    from tests.test_deployment import SnapshotModel

    async def scenario():
        entered_cancel, release_cancel = asyncio.Event(), asyncio.Event()
        entered_ok, release_ok = asyncio.Event(), asyncio.Event()
        secret_input = 'top-secret-user-prompt-body'
        secret_error = 'private-upstream-stack-secret'

        async def controlled_generate(self, messages, **kwargs):
            text = messages[-1].content
            if 'fail-now' in text:
                class QuotaError(RuntimeError):
                    status_code = 429

                raise QuotaError('insufficient_quota ' + secret_error)
            if 'hold-cancel' in text:
                entered_cancel.set()
                await release_cancel.wait()
            if 'hold-ok' in text:
                entered_ok.set()
                await release_ok.wait()
            return self._generate(messages)

        monkeypatch.setattr(SnapshotModel, '_agenerate', controlled_generate)
        async with service() as (app, client, _):
            runtime = app[RUNTIME]
            # Seed a pre-existing active task before connecting to /stream
            pre = await accepted(runtime, 'pre-active', 'shipping')
            # Connect to GET /stream
            response = await client.get('/stream', headers=AUTH)
            assert response.status == 200 and response.content_type == 'text/event-stream'
            try:
                snap = await frame(response)
                assert snap['event'] == 'snapshot'
                assert [t['task_id'] for t in snap['data']['tasks']] == ['pre-active']
                assert snap['data']['status']['active_tasks'] == 1
                assert snap['data']['status']['revision'] == 1

                # Submit 3 concurrent tasks across different topics:
                # 1) shipping -> succeeds, 2) general -> fails (model_error / agent_runtime), 3) general -> cancelled (guardrail_eval)
                ok_res = await (await client.post('/tasks', headers=AUTH,
                                                  json={'text': f'hold-ok {secret_input}', 'topic': 'shipping'})).json()
                fail_res = await (await client.post('/tasks', headers=AUTH,
                                                    json={'text': f'fail-now {secret_input}', 'topic': 'general'})).json()
                can_res = await (await client.post('/tasks', headers=AUTH,
                                                   json={'text': f'hold-cancel {secret_input}', 'topic': 'general'})).json()
                ok_id, fail_id, can_id = ok_res['task_id'], fail_res['task_id'], can_res['task_id']

                await asyncio.wait_for(entered_ok.wait(), 5)
                await asyncio.wait_for(entered_cancel.wait(), 5)
                failed_node, = (await runtime.wait(fail_id)).nodes
                active_stream = await client.get('/stream', headers=AUTH)
                try:
                    current = await frame(active_stream)
                    active = next(t for t in current['data']['tasks'] if t['task_id'] == ok_id)
                    assert active['workflow_healthy'] and active['nodes'][0]['status'] == 'running'
                    assert active['nodes'][0]['node_key'] == 'reply'
                    assert secret_input not in json.dumps(current)
                finally:
                    active_stream.close()
                await client.post(f'/tasks/{can_id}/cancel', headers=AUTH)
                release_ok.set()
                await runtime.wait(ok_id)
                await runtime.lifecycle.start_task(pre)
                await runtime.lifecycle.end_task(pre, 'succeeded', result={'answer': 'pre-done'})

                # Trigger a reload so status_update also reflects revision change
                assert (await client.post('/admin/reload', headers=AUTH)).status == 200

                expected_keys = {'task_id', 'topic', 'status', 'active_node_keys',
                                 'failure_code', 'failure_category', 'updated_at', 'workflow_healthy', 'nodes',
                                 'session_id', 'snapshot_id', 'accepted_at', 'started_at', 'ended_at'}
                seen_updates: dict[str, list[dict]] = {}
                status_updates = []
                heartbeat_seen = False

                async with asyncio.timeout(5):
                    while not (
                        heartbeat_seen
                        and any(u['status'] == 'succeeded' for u in seen_updates.get(ok_id, ()))
                        and any(u['status'] == 'failed' for u in seen_updates.get(fail_id, ()))
                        and any(u['status'] == 'cancelled' for u in seen_updates.get(can_id, ()))
                        and any(u['status'] == 'succeeded' for u in seen_updates.get('pre-active', ()))
                        and any(s['revision'] == 2 for s in status_updates)
                    ):
                        item = await frame(response)
                        assert item is not None
                        serialized = json.dumps(item)
                        assert secret_input not in serialized
                        assert secret_error not in serialized
                        assert 'local-observe-token' not in serialized
                        if item == {'comment': 'heartbeat'}:
                            heartbeat_seen = True
                        elif item['event'] == 'task_update':
                            data = item['data']
                            assert set(data.keys()) == expected_keys
                            seen_updates.setdefault(data['task_id'], []).append(data)
                        elif item['event'] == 'status_update':
                            status_updates.append(item['data'])

                fail_terminal = [u for u in seen_updates[fail_id] if u['status'] == 'failed'][-1]
                assert fail_terminal['topic'] == 'general'
                assert fail_terminal['failure_code'] == 'NODE_FAILED'
                assert fail_terminal['failure_category'] == 'agent_runtime'
                assert fail_terminal['active_node_keys'] == []
                node, = fail_terminal['nodes']
                assert fail_terminal['workflow_healthy'] is True
                assert node['node_key'] == 'reply' and node['node_run_id'] == failed_node.node_run_id
                assert node['status'] == 'failed' and node['ended_at']
                assert node['failure'] == {'unit': 'model', 'human_reason': '模型额度耗尽', 'impact': 'task'}
                url = f'/tasks/{fail_id}/nodes/{failed_node.node_run_id}/diagnostics'
                detail = await (await client.get(url, headers=AUTH)).json()
                assert detail['workflow_healthy'] and detail['status'] == 'failed'
                assert detail['started_at'] == node['started_at'] and detail['ended_at'] == node['ended_at']
                assert detail['units']['model'] == {'status': 'failed', 'summary': '模型额度耗尽'}
                locator = detail['failure_locator']
                assert locator['upstream_status'] == 429 and locator['unit'] == 'model'
                assert locator['arch_layer'] == ['step_engine', 'io_scheduler', 'llm_adapter']
                assert 'controlled_generate' in locator['code_location']
                assert detail['queue_ns'] >= 0 and detail['execution_ns'] > 0

                can_terminal = [u for u in seen_updates[can_id] if u['status'] == 'cancelled'][-1]
                assert can_terminal['topic'] == 'general'
                assert can_terminal['failure_code'] is None
                assert can_terminal['failure_category'] == 'guardrail_eval'
                assert can_terminal['active_node_keys'] == []

                ok_terminal = [u for u in seen_updates[ok_id] if u['status'] == 'succeeded'][-1]
                assert ok_terminal['topic'] == 'shipping'
                assert ok_terminal['failure_code'] is None
                assert ok_terminal['failure_category'] is None

                # Verify GET /tasks/{id} exposes failure_category backward-compatibly
                fail_http = await (await client.get(f'/tasks/{fail_id}', headers=AUTH)).json()
                assert fail_http['failure']['code'] == 'NODE_FAILED'
                assert fail_http['failure']['stage'] == 'agent'
                assert fail_http['failure']['reason'] == 'model_error'
                assert fail_http['failure_category'] == 'agent_runtime'

                can_http = await (await client.get(f'/tasks/{can_id}', headers=AUTH)).json()
                assert can_http['status'] == 'cancelled' and can_http['failure_category'] == 'guardrail_eval'
            finally:
                release_ok.set()
                release_cancel.set()
                response.close()
            await wait_stream_cleanup(app)
    asyncio.run(scenario())


def test_diagnostics_authorization_paging_tool_recovery_and_redaction(service, tmp_path, monkeypatch):
    # Use the same self-correcting model as the runtime contract, through real HTTP.
    from tests.workflows.test_14_whitebox_steps import WhiteboxModel
    config = tmp_path / 'config' / 'agents' / 'shipping'
    provider_key = 'synthetic-provider-key'
    token = 'local-observe-token'
    monkeypatch.setenv('OPENAI_API_KEY', provider_key)
    (config / 'SOUL.md').write_text('Private system instructions ' + provider_key, encoding='utf-8')
    (config / 'config.toml').write_text(
        f'[model]\nref="{WhiteboxModel.__module__}:WhiteboxModel"\n'
        '[tools]\nshipping_fee="tools.shipping:shipping_fee"\n', encoding='utf-8')

    async def scenario():
        async with service() as (app, client, _):
            runtime = app[RUNTIME]
            handle = await (await client.post('/tasks', headers=AUTH, json={'text': 'correct ' + token})).json()
            task_id = handle['task_id']
            record = await runtime.wait(task_id)
            assert record.status == 'succeeded'
            node, = record.nodes
            ctx = RunContext(task_id, node.node_run_id, node.node_key)
            # A tail beyond the reader's largest page must still be returned. Include
            # raw credentials to exercise the read boundary as well as write redaction.
            await runtime.journal.emit(ctx, *(Event('padding') for _ in range(501)),
                                       Event('tool.feedback', {'content': provider_key, 'status': 'error'},
                                             round_id=3, call_ref=token))
            url = f'/tasks/{task_id}/nodes/{node.node_run_id}/diagnostics'
            assert (await client.get(url)).status == 401
            assert (await client.get(url + '?extra=1', headers=AUTH)).status == 400
            other = await accepted(runtime, 'another-task')
            for tid, nid, error in [('missing', node.node_run_id, 'TASK_NOT_FOUND'),
                                    (task_id, 'missing', 'NODE_NOT_FOUND'),
                                    (other.task_id, node.node_run_id, 'NODE_NOT_FOUND')]:
                response = await client.get(f'/tasks/{tid}/nodes/{nid}/diagnostics', headers=AUTH)
                assert response.status == 404 and await response.json() == {'error': error}
            response = await client.get(url, headers=AUTH)
            assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
            data = await response.json()
            assert provider_key not in json.dumps(data) and token not in json.dumps(data)
            assert data['failure_locator'] is None
            assert {k: v['status'] for k, v in data['units'].items()} == dict.fromkeys(
                ('prompt', 'middleware', 'tools', 'model'), 'healthy')
            steps = data['steps']
            assert [s['step_index'] for s in steps] == [1, 2, 3]
            for key in ('execution_ns', 'queue_ns'):
                assert sum(s[key] for s in steps) == data[key]
            def payloads(step, kind):
                return [e['payload'] for e in step['events'] if e['kind'] == kind]
            context, = payloads(steps[0], 'step.context')
            assert 'Private system instructions [REDACTED]' in context['system']
            assert 'correct [REDACTED]' in json.dumps(context['messages'])
            assert context['tools'][0]['function']['name'] == 'shipping_fee'
            output, = payloads(steps[0], 'model.output')
            assert output['message']['data']['tool_calls'][0]['name'] == 'shipping_fee'
            feedback, = payloads(steps[0], 'tool.feedback')
            assert feedback['status'] == 'error' and 'subtotal_yuan' in feedback['content']
            assert payloads(steps[0], 'tool.error')
            assert feedback['content'] in json.dumps(payloads(steps[1], 'step.context'))
            tail = steps[-1]['events'][-1]
            assert tail['call_ref'] == tail['payload']['content'] == '[REDACTED]'
            for path in ('/status', '/tasks', '/topics/shipping/graph'):
                body = await (await client.get(path, headers=AUTH)).text()
                assert 'Private system instructions' not in body and 'correct ' not in body
                assert provider_key not in body and token not in body
    asyncio.run(scenario())


def test_live_and_pre_agent_failure_diagnostics_do_not_invent_evidence(service):
    async def scenario():
        async with service() as (app, client, _):
            runtime = app[RUNTIME]
            ctx = await accepted(runtime)
            await runtime.lifecycle.start_task(ctx)
            node = RunContext(ctx.task_id, 'run', 'reply')
            await runtime.lifecycle.start_node(node, [], False)
            url = f'/tasks/{ctx.task_id}/nodes/run/diagnostics'
            live = await (await client.get(url, headers=AUTH)).json()
            assert live['workflow_healthy'] and live['status'] == 'running' and live['ended_at'] is None
            assert live['steps'] == [] and live['queue_ns'] is None and live['execution_ns'] is None
            assert all(unit['status'] == 'unused' for unit in live['units'].values())
            stream = await client.get('/stream', headers=AUTH)
            try:
                assert (await frame(stream))['data']['tasks'][0]['nodes'][0]['status'] == 'running'
                await runtime.lifecycle.end_node(node, 'failed')
                await runtime.lifecycle.end_task(ctx, 'failed', failure={'code': 'BINDING_ERROR'})
                async with asyncio.timeout(5):
                    while True:
                        item = await frame(stream)
                        if item.get('event') == 'task_update' and item['data']['status'] == 'failed':
                            break
                assert item['data']['nodes'][0]['failure']['impact'] == 'workflow'
                final = await (await client.get(url, headers=AUTH)).json()
                assert final['workflow_healthy'] is item['data']['workflow_healthy'] is False
                assert final['ended_at'] and final['failure_locator'] is None
            finally:
                stream.close()
    asyncio.run(scenario())


def test_global_stream_disconnect_storage_error_and_shutdown_cleanup(service, monkeypatch):
    async def scenario():
        async with service() as (app, client, _):
            runtime = app[RUNTIME]
            # 1. Idle heartbeat + client disconnect cleanup
            response = await client.get('/stream', headers=AUTH)
            assert (await frame(response))['event'] == 'snapshot'
            assert await frame(response) == {'comment': 'heartbeat'}
            response.close()
            await wait_stream_cleanup(app)

            # 2. Storage error after headers sent -> SSE error frame; before headers -> HTTP 503
            read_activities = runtime.task_activities
            calls = 0

            async def failing_activities(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls > 1:
                    raise StoreUnavailable() from RuntimeError('private-global-secret')
                return await read_activities(*args, **kwargs)

            monkeypatch.setattr(runtime, 'task_activities', failing_activities)
            response = await client.get('/stream', headers=AUTH)
            frames = await all_frames(response)
            assert response.status == 200
            assert frames[-1] == {'event': 'error', 'data': {'error': 'STORE_UNAVAILABLE'}}
            assert 'private-global-secret' not in json.dumps(frames)
            await wait_stream_cleanup(app)

            response = await client.get('/stream', headers=AUTH)
            assert response.status == 503 and await response.json() == {'error': 'STORE_UNAVAILABLE'}

            # 3. Shutdown cancels active global stream blocked on slow client
            monkeypatch.setattr(runtime, 'task_activities', read_activities)
            blocked = asyncio.Event()
            write = web.StreamResponse.write

            async def slow_write(self, data):
                if b'event: task_update' in data:
                    blocked.set()
                    await asyncio.Future()
                return await write(self, data)

            monkeypatch.setattr(web.StreamResponse, 'write', slow_write)
            response = await client.get('/stream', headers=AUTH)
            assert (await frame(response))['event'] == 'snapshot'
            await accepted(runtime, 'trigger-slow')
            await asyncio.wait_for(blocked.wait(), 5)
            assert app[observability.STREAM_TASKS]
            await asyncio.wait_for(app.shutdown(), 2)
            assert not app[observability.STREAM_TASKS]
            response.close()
    asyncio.run(scenario())


def test_quality_rejection_http_commits_once_after_success(service):
    async def scenario():
        async with service() as (app, client, _):
            task = await (await client.post('/tasks', headers=AUTH, json={'text': 'neutral sample'})).json()
            task_id = task['task_id']
            record = await app[RUNTIME].wait(task_id)
            assert record.status == 'succeeded'
            path = f'/tasks/{task_id}/rejections'
            terminal = (await app[RUNTIME].events(task_id, view='program')).events[-1]
            body = dict(request_id='review', origin='human', criterion='Return two items',
                        observation='Only one item was present.', evidence_seqs=[terminal.seq])
            assert (await client.post(path, json=body)).status == 401
            assert (await client.post(path, headers=AUTH, json={})).status == 400
            response = await client.post(path, headers=AUTH, json=body)
            assert response.status == 200
            receipt = await response.json()
            assert await (await client.post(path, headers=AUTH, json=body)).json() == receipt
            changed = dict(body, origin='validator')
            assert (await client.post(path, headers=AUTH, json=changed)).status == 409
            assert (await client.post('/tasks/missing/rejections', headers=AUTH, json=body)).status == 404
            assert await app[RUNTIME].get(task_id) == record
            page = await app[RUNTIME].events(task_id, view='program', after_seq=terminal.seq)
            event, = page.events
            assert (event.kind, event.seq) == ('quality.rejected', receipt['seq'])
    asyncio.run(scenario())
