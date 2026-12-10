"""Authenticated read-only HTTP queries and bounded, disconnect-aware SSE polling."""
import asyncio
from dataclasses import asdict
import json

from aiohttp import web

from agent_factory import AgentFactory
from workflow_runtime import WorkflowError
from workflow_runtime.evidence import EvidenceRedactor
from workflow_runtime.sqlite_store import TASK_STATUSES
from .diagnostics import hover_failure, node_diagnostics, node_identity, workflow_healthy
from .topology import describe_topic_graph


POLL_SECONDS = 0.25
HEARTBEAT_SECONDS = 15.0
TERMINAL_STATUSES = frozenset({'succeeded', 'failed', 'interrupted', 'cancelled'})
STREAM_TASKS = web.AppKey('observation_stream_tasks', set)


def _parameters(request, allowed):
    if any(key not in allowed or len(request.query.getall(key)) != 1 for key in request.query):
        raise WorkflowError('INVALID_PAGE')
    return request.query


def _integer(value):
    # Accept unsigned decimal query syntax only, including for Last-Event-ID.
    if not value or not value.isascii() or not value.isdecimal():
        raise WorkflowError('INVALID_PAGE')
    try:
        return int(value)
    except ValueError as exc:
        raise WorkflowError('INVALID_PAGE') from exc


def _event_parameters(request, *, stream=False):
    query = _parameters(request, {'view', 'after_seq', 'limit'})
    view = query.get('view', 'program')
    after_seq = _integer(query.get('after_seq', request.headers.get('Last-Event-ID', '0') if stream else '0'))
    limit = _integer(query.get('limit', '100'))
    if view not in ('program', 'model') or not 0 <= after_seq < 2**63 or not 1 <= limit <= 500:
        raise WorkflowError('INVALID_PAGE')
    return view, after_seq, limit


def _frame(kind, data, seq=None):
    identifier = f'id: {seq}\n' if seq is not None else ''
    return (identifier + f'event: {kind}\ndata: ' + json.dumps(data, separators=(',', ':'))
            + '\n\n').encode('utf-8')


async def _activity_summary(runtime, activity):
    task = await runtime.get(activity.task_id)
    nodes = []
    updated = task.ended_at or task.started_at or task.accepted_at
    for node in task.nodes:
        item = node_identity(task, node)
        if item['status'] == 'failed':
            item['failure'] = await hover_failure(runtime, task, node)
        updated = max(updated, node.ended_at or node.started_at)
        nodes.append(item)
    summary = {
        'task_id': task.task_id, 'topic': task.topic, 'status': task.status,
        **await _admission_ids(runtime, task.task_id),
        'accepted_at': task.accepted_at, 'started_at': task.started_at, 'ended_at': task.ended_at,
        'active_node_keys': sorted(n['node_key'] for n in nodes if n['status'] == 'running'),
        'failure_code': (task.failure or {}).get('code'), 'failure_category': task.failure_category,
        'updated_at': updated, 'workflow_healthy': workflow_healthy(task), 'nodes': nodes,
    }
    return EvidenceRedactor(runtime.policies.sensitive_values).value(summary)


async def _admission_ids(runtime, task_id):
    # Acceptance is the first program event and is immutable. Old tasks have no ID.
    page = await runtime.events(task_id, view='program', limit=1)
    payload = page.events[0].payload if page.events and page.events[0].kind == 'task.accepted' else {}
    return EvidenceRedactor(runtime.policies.sensitive_values).value({
        key: payload[key] if isinstance(payload.get(key), str) else None
        for key in ('session_id', 'snapshot_id')
    })


async def _task_summary(runtime, task):
    return {**asdict(task), **await _admission_ids(runtime, task.task_id)}


def install_observability(app, runtime_key, status_details, snapshot_provider):
    """Register read handlers; caller owns the runtime and in-memory reload state."""
    streams = app[STREAM_TASKS] = set()
    closing = False

    async def build_status(runtime):
        counts = await runtime.topic_status_counts()
        active_tasks = sum(bucket['accepted'] + bucket['running'] for bucket in counts.values())
        current_snapshot = snapshot_provider()
        topics_summary = {}
        for topic in sorted(set(getattr(current_snapshot, "topics", current_snapshot.names)) | set(counts)):
            bucket = counts.get(topic)
            topics_summary[topic] = (
                dict(bucket) if bucket is not None
                else {state: 0 for state in TASK_STATUSES}
            )
        return {
            'active_tasks': active_tasks,
            **status_details(),
            'resources': runtime.resource_snapshot(),
            'topics_summary': topics_summary,
        }

    async def list_tasks(request):
        query = _parameters(request, {'status', 'topic', 'limit', 'cursor'})
        page = await request.app[runtime_key].list_tasks(
            status=query.get('status'), topic=query.get('topic'),
            limit=_integer(query.get('limit', '50')), cursor=query.get('cursor'))
        runtime = request.app[runtime_key]
        return web.json_response({'tasks': [await _task_summary(runtime, task) for task in page.tasks],
                                  'next_cursor': page.next_cursor})

    async def events(request):
        view, after_seq, limit = _event_parameters(request)
        page = await request.app[runtime_key].events(request.match_info['id'], view=view,
                                                     after_seq=after_seq, limit=limit)
        return web.json_response(asdict(page))

    async def topic_graph(request):
        _parameters(request, set())
        topic = request.match_info['topic']
        runtime = request.app[runtime_key]
        try:
            definition = runtime.topic_definition(topic)
        except WorkflowError as error:
            if error.code == 'UNKNOWN_TOPIC':
                return web.json_response({'error': 'UNKNOWN_TOPIC'}, status=404)
            raise
        current_snapshot = snapshot_provider()
        agent_summaries = {agent['name']: agent for agent in current_snapshot.agents}
        graph = describe_topic_graph(
            definition,
            revision=current_snapshot.revision,
            agent_summaries=agent_summaries,
            factory=AgentFactory(config_dir=current_snapshot.config_dir),
        )
        return web.json_response({**graph, 'snapshot_id': current_snapshot.snapshot_id})

    async def status(request):
        _parameters(request, set())
        runtime = request.app[runtime_key]
        page = await runtime.list_tasks(limit=100)
        return web.json_response({**await build_status(runtime),
            'tasks': [await _task_summary(runtime, task) for task in page.tasks], 'next_cursor': page.next_cursor})

    async def diagnostics(request):
        _parameters(request, set())
        result = await node_diagnostics(
            request.app[runtime_key], request.match_info['id'], request.match_info['node_run_id'])
        return web.json_response(result, headers={'Cache-Control': 'no-store'})

    async def global_stream(request):
        _parameters(request, set())
        runtime = request.app[runtime_key]
        _, latest, boundary_ids, activities = await runtime.task_activities()
        initial_status = await build_status(runtime)
        initial_tasks = [await _activity_summary(runtime, activity) for activity in activities]
        if closing:
            raise WorkflowError('RUNTIME_CLOSED')
        response = web.StreamResponse(headers={'Content-Type': 'text/event-stream',
                                               'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
        handler = asyncio.current_task()
        streams.add(handler)
        try:
            await response.prepare(request)
            last_status = initial_status
            tracked_active = set()
            last_sent = {}
            for activity, summary in zip(activities, initial_tasks):
                if activity.status not in TERMINAL_STATUSES:
                    tracked_active.add(activity.task_id)
                    last_sent[activity.task_id] = (activity, summary)
            boundary_at = latest
            boundary_seen = set(boundary_ids)
            await response.write(_frame('snapshot', {'tasks': initial_tasks, 'status': last_status}))
            last_write = asyncio.get_running_loop().time()
            while request.transport is not None and not request.transport.is_closing():
                await asyncio.sleep(POLL_SECONDS)
                _, latest, _, activities = await runtime.task_activities(
                    tracked_ids=tuple(sorted(tracked_active)),
                    since_accepted_at=boundary_at if boundary_at is not None else '',
                )
                wrote = False
                for activity in activities:
                    if (activity.task_id in boundary_seen and activity.task_id not in tracked_active
                            and activity.status in TERMINAL_STATUSES):
                        continue
                    previous, last_summary = last_sent.get(activity.task_id, (None, None))
                    if activity == previous:
                        continue
                    summary = await _activity_summary(runtime, activity)
                    if last_summary != summary:
                        await response.write(_frame('task_update', summary))
                        last_write = asyncio.get_running_loop().time()
                        wrote = True
                    if activity.status in TERMINAL_STATUSES:
                        tracked_active.discard(activity.task_id)
                        last_sent.pop(activity.task_id, None)
                    else:
                        tracked_active.add(activity.task_id)
                        last_sent[activity.task_id] = (activity, summary)
                if latest is not None and (boundary_at is None or latest > boundary_at):
                    boundary_at = latest
                    boundary_seen = {a.task_id for a in activities if a.accepted_at == boundary_at}
                elif boundary_at is not None:
                    boundary_seen.update(a.task_id for a in activities if a.accepted_at == boundary_at)
                next_status = await build_status(runtime)
                if next_status != last_status:
                    await response.write(_frame('status_update', next_status))
                    last_status = next_status
                    last_write = asyncio.get_running_loop().time()
                    wrote = True
                if not wrote:
                    now = asyncio.get_running_loop().time()
                    if now - last_write >= HEARTBEAT_SECONDS:
                        await response.write(b': heartbeat\n\n')
                        last_write = now
            await response.write_eof()
        except WorkflowError as error:
            try:
                await response.write(_frame('error', {'error': error.code}))
                await response.write_eof()
            except ConnectionError:
                pass
        except ConnectionError:
            pass
        finally:
            streams.discard(handler)
        return response

    async def stream(request):
        view, after_seq, limit = _event_parameters(request, stream=True)
        runtime = request.app[runtime_key]
        task_id = request.match_info['id']
        # Before preparing: malformed queries, missing tasks and unavailable storage
        # retain ordinary HTTP errors. Always read state before the following page.
        record = await runtime.get(task_id)
        page = await runtime.events(task_id, view=view, after_seq=after_seq, limit=limit)
        if closing:
            raise WorkflowError('RUNTIME_CLOSED')
        response = web.StreamResponse(headers={'Content-Type': 'text/event-stream',
                                               'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
        handler = asyncio.current_task()
        streams.add(handler)
        try:
            await response.prepare(request)
            await response.write(_frame('snapshot', {'task': asdict(record), 'next_after_seq': after_seq}))
            last_write = asyncio.get_running_loop().time()
            while request.transport is not None and not request.transport.is_closing():
                for event in page.events:
                    await response.write(_frame('workflow', asdict(event), event.seq))
                    last_write = asyncio.get_running_loop().time()
                after_seq = page.next_after_seq
                # Drain even a full terminal page before announcing EOF. A model
                # view may contain no lifecycle events, so the committed state is
                # the terminal authority, never the last event's kind.
                if record.status in TERMINAL_STATUSES and len(page.events) < limit:
                    await response.write(_frame('terminal', {'task': asdict(record), 'next_after_seq': after_seq}))
                    break
                if len(page.events) < limit:
                    now = asyncio.get_running_loop().time()
                    if now - last_write >= HEARTBEAT_SECONDS:
                        await response.write(b': heartbeat\n\n')
                        last_write = now
                    await asyncio.sleep(POLL_SECONDS)
                record = await runtime.get(task_id)
                page = await runtime.events(task_id, view=view, after_seq=after_seq, limit=limit)
            await response.write_eof()
        except WorkflowError as error:
            # Headers have already been sent; do not let the outer middleware
            # attempt a second JSON HTTP response or disclose exception text.
            try:
                await response.write(_frame('error', {'error': error.code}))
                await response.write_eof()
            except ConnectionError:
                pass
        except ConnectionError:
            pass
        finally:
            streams.discard(handler)
        return response

    async def shutdown(app):
        nonlocal closing
        closing = True
        tasks = tuple(streams)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    app.on_shutdown.append(shutdown)
    app.add_routes([web.get('/tasks', list_tasks), web.get('/tasks/{id}/events', events),
                    web.get('/tasks/{id}/nodes/{node_run_id}/diagnostics', diagnostics),
                    web.get('/tasks/{id}/stream', stream), web.get('/stream', global_stream),
                    web.get('/status', status), web.get('/topics/{topic}/graph', topic_graph)])
