"""Observe admission before pool submission; do not estimate ordering from elapsed time."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import ContextVar
import sqlite3
import threading

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from examples.io_overload import demo_case
from agent_factory import ExecutionControlError
from agent_factory.middleware import AgentMiddleware
from examples.single_node_workflow import echo_definition
from workflow_runtime import RuntimeLimits, RuntimePolicies, open_reader, open_runtime
from workflow_runtime import dispatch
from workflow_runtime.agent_binding import invoke_agent, load_node_definitions
from workflow_runtime.contracts import StoreUnavailable
from workflow_runtime.dispatch import IODispatch, ResourceBusy
from workflow_runtime.host import open_host_store
from workflow_runtime.journal import Event, Journal, RunContext
from workflow_runtime.lifecycle import Lifecycle
from workflow_runtime.sqlite_store import SQLiteStore


@pytest.mark.parametrize(('stage', 'mode'), [('model', 'async'), ('tool', 'thread')])
def test_three_sessions_rejected_before_submission_on_original_task(tmp_path, monkeypatch, stage, mode):
    submissions, at_rejection = [], []
    class ObservedPool(ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            submissions.append(True)
            return super().submit(fn, *args, **kwargs)

    monkeypatch.setattr(dispatch, 'ThreadPoolExecutor', ObservedPool)
    emit = Journal.emit
    async def observe(self, ctx, event, *args, **kwargs):
        if event.kind == 'work.rejected':
            at_rejection.append(len(submissions))
        return await emit(self, ctx, event, *args, **kwargs)
    monkeypatch.setattr(Journal, 'emit', observe)

    async def scenario():
        data, handles, gate = await demo_case(tmp_path, stage)
        assert at_rejection == [1 if stage == 'tool' else 0]
        assert len(submissions) == (2 if stage == 'tool' else 0)
        assert sorted(gate.feedback) == ([('A', 'A', 'success'), ('B', 'B', 'success')] if stage == 'tool' else [])
        assert all(name.startswith('workflow-io') for name in gate.threads)
        async with open_reader(data) as reader:
            for label in 'ABC':
                task_id = handles[label].task_id
                record = await reader.get(task_id)
                node, = record.nodes
                program = (await reader.events(task_id, view='program')).events
                model = (await reader.events(task_id, view='model')).events
                work = [e for e in program if e.layer == 'dispatch' and e.payload['stage'] == stage]
                assert all(e.node_run_id == node.node_run_id and e.task_id == task_id and e.work_id for e in work)
                assert len({e.work_id for e in work}) == 1
                assert all(e.payload['resource'] == 'io' and e.payload['mode'] == mode for e in work)
                assert all(e.call_ref == ('call-1' if stage == 'tool' else None) for e in work)
                if label == 'C':
                    denied, = work
                    assert denied.kind == 'work.rejected'
                    assert record.failure == {**denied.payload, 'work_id': denied.work_id,
                                              'node_run_id': node.node_run_id, 'node_key': node.node_key}
                    assert denied.payload == {'stage': stage, 'resource': 'io', 'mode': mode, 'reason': 'queue_full',
                                              'code': 'RESOURCE_BUSY', 'active_limit': 1, 'queue_limit': 1, 'step_index': 1}
                    assert not any(e.kind == 'model.feedback' or e.layer == 'dispatch' for e in model)
                else:
                    assert [e.kind for e in work] == (['work.queued'] if label == 'B' else []) + ['work.admitted', 'work.finished']
                    times = work[-1].payload
                    assert (times['queue_ns'] > 0) == (label == 'B')
                    assert times['dispatch_ns'] >= times['execution_ns'] > 0
    asyncio.run(scenario())


class EventProbe:
    def __init__(self):
        self.events = asyncio.Queue()

    async def emit(self, context, *events):
        for event in events:
            if event.kind.startswith('work.'):
                self.events.put_nowait((context.task_id, event))

    async def next(self, task, kind):
        found, event = await asyncio.wait_for(self.events.get(), 5)
        assert (found, event.kind) == (task, kind)
        return event.payload


def test_fifo_handoffs_exclude_controlled_queue_delay_from_execution(monkeypatch):
    now = 0
    monkeypatch.setattr(dispatch, 'perf_counter_ns', lambda: now)
    async def scenario():
        nonlocal now
        probe = EventProbe()
        io = IODispatch(RuntimeLimits(1, 2), probe)
        order = []
        entered, release = {x: asyncio.Event() for x in 'ABC'}, {x: asyncio.Event() for x in 'ABC'}
        def start(label):
            async def work():
                order.append(label)
                entered[label].set()
                await release[label].wait()
            return asyncio.create_task(io.run(RunContext(label), 'model', work, blocking=False))
        a = start('A')
        await entered['A'].wait()
        await probe.next('A', 'work.admitted')
        now = 10
        b = start('B')
        await probe.next('B', 'work.queued')
        now = 20
        c = start('C')
        await probe.next('C', 'work.queued')
        now = 100
        release['A'].set()
        await entered['B'].wait()
        a_times = await probe.next('A', 'work.finished')
        await probe.next('B', 'work.admitted')
        now = 110
        release['B'].set()
        await entered['C'].wait()
        b_times = await probe.next('B', 'work.finished')
        await probe.next('C', 'work.admitted')
        now = 150
        release['C'].set()
        await asyncio.gather(a, b, c)
        assert order == list('ABC')
        c_times = await probe.next('C', 'work.finished')
        for times, queue, run in [(a_times, 0, 100), (b_times, 90, 10), (c_times, 90, 40)]:
            assert (times['queue_ns'], times['dispatch_ns'], times['execution_ns']) == (queue, run, run)
        await io.close()
    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_cancel_waiter_recovers_queue_but_cancel_started_thread_does_not_recover_active_slot():
    async def scenario():
        probe = EventProbe()
        io = IODispatch(RuntimeLimits(1, 1), probe)
        entered, release = threading.Event(), threading.Event()
        arrivals = []
        def block():
            arrivals.append('A')
            entered.set()
            assert release.wait(10)
            arrivals.append('A-end')

        def start(label, op):
            return asyncio.create_task(io.run(RunContext(label), 'tool', op, blocking=True))
        try:
            a = start('A', block)
            assert await asyncio.to_thread(entered.wait, 5)
            await probe.next('A', 'work.admitted')
            b = start('B', lambda: arrivals.append('B'))
            await probe.next('B', 'work.queued')
            b.cancel()
            with pytest.raises(asyncio.CancelledError):
                await b
            c = start('C', lambda: arrivals.append('C'))
            await probe.next('C', 'work.queued')
            a.cancel()
            with pytest.raises(asyncio.CancelledError):
                await a
            with pytest.raises(ResourceBusy):
                await start('D', lambda: arrivals.append('D'))
            await probe.next('D', 'work.rejected')
            assert arrivals == ['A']
            release.set()
            await c
            assert arrivals == ['A', 'A-end', 'C']
        finally:
            release.set()
            await io.close()
    asyncio.run(asyncio.wait_for(scenario(), 15))


# Use an async tool rather than LangChain's implicit thread fallback. Hold it
# across a new sync-only model request to prove both adapters use the same slot.
native_read_gates = ContextVar('native_read_gates')


@tool
async def native_read(label: str) -> str:
    """Read using the host event loop."""
    entered, release = native_read_gates.get()
    entered.set()
    await asyncio.wait_for(release.wait(), 10)
    return label


class SyncClient(BaseChatModel):
    @property
    def _llm_type(self):
        return 'sync-io-probe'

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        assert threading.current_thread().name.startswith('workflow-io')
        if messages[-1].type == 'tool':
            reply = AIMessage(content=messages[-1].content)
        else:
            assert messages[-1].content == 'A', 'rejected model reached its client'
            reply = AIMessage(content='', tool_calls=[{'name': 'native_read', 'id': 'one', 'args': {'label': 'A'}}])
        return ChatResult(generations=[ChatGeneration(message=reply)])


def test_zero_wait_native_tool_blocks_thread_model_and_releases_for_next_turn(tmp_path):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        native_read_gates.set((entered, release))
        agent = tmp_path / 'agents' / 'shipping'
        agent.mkdir(parents=True)
        (agent / 'config.toml').write_text(f'[model]\nref="{__name__}:SyncClient"\n[tools]\nnative_read="{__name__}:native_read"')
        (agent / 'SOUL.md').write_text('Use the tool.')
        policies = RuntimePolicies(config_dir=tmp_path, model_factory=lambda _: SyncClient())
        async with open_runtime([echo_definition()], tmp_path / 'data', RuntimeLimits(1, 0), policies) as rt:
            a = await rt.submit('echo', {'text': 'A'})
            try:
                await asyncio.wait_for(entered.wait(), 5)
                b = await rt.submit('echo', {'text': 'B'})
                denied = await asyncio.wait_for(rt.wait(b.task_id), 5)
                assert denied.failure['code'] == 'RESOURCE_BUSY' and denied.failure['queue_limit'] == 0
                assert denied.failure['mode'] == 'thread' and denied.failure['stage'] == 'model'
            finally:
                release.set()
            assert (await rt.wait(a.task_id)).result == {'answer': 'A'}
            events = (await rt.events(a.task_id, view='program')).events
            assert [(e.payload['stage'], e.payload['mode']) for e in events if e.kind == 'work.finished'] == [
                ('model', 'thread'), ('tool', 'async'), ('model', 'thread')]
            feedback, = [e for e in events if e.kind == 'model.feedback']
            assert feedback.call_ref == 'one' and feedback.payload['text'] == 'A'
    asyncio.run(scenario())


@pytest.mark.parametrize(('active', 'queue'), [(0, 1), (True, 1), (1, -1), (1, False), (1.5, 2)])
def test_runtime_limits_require_integer_capacities(active, queue):
    with pytest.raises(ValueError):
        RuntimeLimits(active, queue)


def test_thread_entry_excludes_executor_handoff_and_failure_returns_slot(monkeypatch):
    now = 0
    class MeteredPool(ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            nonlocal now
            now += 13  # Substitute a deterministic handoff cost before worker entry.
            return super().submit(fn, *args, **kwargs)

    monkeypatch.setattr(dispatch, 'ThreadPoolExecutor', MeteredPool)
    monkeypatch.setattr(dispatch, 'perf_counter_ns', lambda: now)
    def broken():
        nonlocal now
        now += 21
        raise OSError('offline')

    async def scenario():
        probe = EventProbe()
        io = IODispatch(RuntimeLimits(1, 0), probe)
        try:
            with pytest.raises(OSError, match='offline'):
                await io.run(RunContext('A'), 'tool', broken, blocking=True)
            await probe.next('A', 'work.admitted')
            times = await probe.next('A', 'work.finished')
            assert times['status'] == 'failed'
            assert (times['queue_ns'], times['dispatch_ns'], times['execution_ns']) == (0, 34, 21)
            assert await io.run(RunContext('B'), 'tool', lambda: 'ok', blocking=True) == 'ok'
        finally:
            await io.close()
    asyncio.run(scenario())


class RetryMiddleware(AgentMiddleware):
    """An extension can retry business failures but must propagate control failures."""

    def __init__(self, max_retries=1):
        self.max_retries = max_retries

    async def _call(self, request, handler):
        for attempt in range(self.max_retries + 1):
            try:
                return await handler(request)
            except ExecutionControlError:
                raise
            except Exception:
                if attempt == self.max_retries:
                    raise

    awrap_model_call = _call
    awrap_tool_call = _call


@pytest.mark.parametrize(('stage', 'model_retries'), [('model', 0), ('model', 1), ('tool', 0)])
def test_retry_middleware_cannot_convert_admission_denial(tmp_path, stage, model_retries):
    (tmp_path / 'defaults.toml').write_text(
        f'[[middleware]]\nref="{__name__}:RetryMiddleware"\nmax_retries={model_retries}\n',
        encoding='utf-8')

    async def scenario():
        data, handles, gate = await demo_case(tmp_path, stage)
        async with open_reader(data) as reader:
            task_id = handles['C'].task_id
            denied = await reader.get(task_id)
            assert denied.status == 'failed' and denied.result is None and denied.nodes[0].output is None
            assert denied.failure['code'] == 'RESOURCE_BUSY' and denied.failure['stage'] == stage
            events = (await reader.events(task_id, view='program')).events
            rejection, = [e for e in events if e.kind == 'work.rejected']
            assert rejection.work_id == denied.failure['work_id']
            assert not any(e.kind == 'model.feedback' for e in events)
            assert not any(label == 'C' for label, _, _ in gate.feedback)
    asyncio.run(scenario())


def test_cancel_sync_model_keeps_slot_until_worker_returns():
    entered, release = threading.Event(), threading.Event()
    entries = []

    class GatedClient(SyncClient):
        def _generate(self, messages, **kwargs):
            label = messages[-1].content
            entries.append((label, threading.current_thread().name))
            if label == 'A':
                entered.set()
                assert release.wait(10)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=label))])

    async def scenario():
        probe = EventProbe()
        io = IODispatch(RuntimeLimits(1, 0), probe)
        policies = RuntimePolicies(model_factory=lambda _: GatedClient())
        agent = load_node_definitions(echo_definition(), policies)['reply']

        def call(label):
            return invoke_agent(agent, {'messages': [('user', label)]}, RunContext(label), probe, policies, None, io)

        caller = asyncio.create_task(call('A'))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            admitted = await probe.next('A', 'work.admitted')
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            with pytest.raises(ResourceBusy):
                await call('B')
            await probe.next('B', 'work.rejected')
            assert admitted['mode'] == 'thread' and len(entries) == 1
            release.set()
            assert (await probe.next('A', 'work.finished'))['status'] == 'succeeded'
            assert (await call('C'))['messages'][-1].content == 'C'
            assert [label for label, _ in entries] == ['A', 'C']
            assert all(name.startswith('workflow-io') for _, name in entries)
        finally:
            release.set()
            await io.close()
    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_native_async_model_keeps_host_loop(tmp_path):
    # The offline model asserts it runs on its original loop and refuses sync calls.
    async def scenario():
        data, handles, _ = await demo_case(tmp_path, 'model')
        async with open_reader(data) as reader:
            for label in 'AB':
                events = (await reader.events(handles[label].task_id, view='program')).events
                steps = [e.payload for e in events if e.kind == 'work.finished']
                assert [(s['stage'], s['mode'], s['status']) for s in steps] == [
                    ('model', 'async', 'succeeded')]
    asyncio.run(scenario())


def refuse_sqlite_commit(db):
    def authorize(action, op, *_):
        if (action, op) == (sqlite3.SQLITE_TRANSACTION, 'COMMIT'):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    db.set_authorizer(authorize)
    try:
        db.commit()
    finally:
        db.set_authorizer(None)


@pytest.mark.parametrize('refuse_last', [False, True], ids=['committed', 'rollback'])
def test_close_drains_detached_worker_and_last_journal_write(refuse_last):
    async def scenario():
        entered, release = threading.Event(), threading.Event()
        writing, allow_commit = asyncio.Event(), asyncio.Event()
        settlement = []

        class JournalProbe:
            async def emit(self, ctx, event):
                if event.kind == 'work.finished':
                    writing.set()
                    await allow_commit.wait()
                    if refuse_last:
                        settlement.append('rollback')
                        raise StoreUnavailable()
                    settlement.append('commit')

        io = IODispatch(RuntimeLimits(1, 0), JournalProbe())
        def work():
            entered.set()
            assert release.wait(10)
            return 'completed'
        caller = asyncio.create_task(io.run(RunContext('survivor'), 'model', work, blocking=True))
        assert await asyncio.to_thread(entered.wait, 5)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        close = asyncio.create_task(io.close())
        try:
            await asyncio.sleep(0)
            assert not close.done(), 'close must drain admitted physical work'
            release.set()
            await asyncio.wait_for(writing.wait(), 5)
            assert not close.done(), 'close must await the final journal transaction'
        finally:
            release.set()
            allow_commit.set()
            with pytest.raises(StoreUnavailable) if refuse_last else nullcontext():
                await asyncio.wait_for(close, 5)
        assert settlement == ['rollback' if refuse_last else 'commit']
    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize('mode', ['async', 'thread'])
def test_refused_model_plan_never_confirms_node_result(tmp_path, monkeypatch, mode):
    calls, refused = [], []
    commit = SQLiteStore._commit
    def refuse_model_plan(store, db):
        plan = db.execute("SELECT task_id FROM events WHERE kind='model.plan'").fetchone()
        if plan is not None and not refused:
            refused.append(plan[0])
            refuse_sqlite_commit(db)
        commit(store, db)

    class PlanClient(SyncClient):
        def _generate(self, messages, **kwargs):
            calls.append('model')
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content='Plan: check rate'))])

    class NativePlanClient(PlanClient):
        async def _agenerate(self, messages, **kwargs):
            return self._generate(messages, **kwargs)

    monkeypatch.setattr(SQLiteStore, '_commit', refuse_model_plan)
    async def scenario():
        client = NativePlanClient if mode == 'async' else PlanClient
        policies = RuntimePolicies(model_factory=lambda _: client())
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 0), policies) as rt:
            handle = await rt.submit('echo', {'text': 'read plan'})
            for _ in range(2):
                with pytest.raises(StoreUnavailable, match='STORE_UNAVAILABLE'):
                    await rt.wait(handle.task_id)
        assert calls == ['model'] and refused == [handle.task_id]
        async with open_reader(tmp_path) as reader:
            record = await reader.get(handle.task_id)
            assert record.status == 'running' and record.result is None
            events = (await reader.events(handle.task_id, view='program')).events
            assert not any(e.kind in ('model.plan', 'node.succeeded', 'task.succeeded') for e in events)
    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize('stage', ['model', 'tool'])
@pytest.mark.parametrize('retries', [0, 1])
def test_refused_dispatch_completion_commit_bypasses_retry_on_original_task(tmp_path, monkeypatch, stage, retries):
    model_calls, tool_calls, refused = [], [], []
    commit = SQLiteStore._commit

    def deny_completion(self, db):
        row = db.execute("SELECT work_id FROM events WHERE kind='work.finished' AND json_extract(payload,'$.stage')=?",
                         (stage,)).fetchone()
        if refused or row is None:
            return commit(self, db)
        refused.append(row[0])
        refuse_sqlite_commit(db)

    def shipping_fee(subtotal_yuan: int) -> str:
        """Read the offline rate."""
        tool_calls.append(subtotal_yuan)
        return 'real tool result'

    class CountingClient(SyncClient):
        def _generate(self, messages, **kwargs):
            model_calls.append(messages[-1].type)
            answer = AIMessage(content='real model answer')
            if stage == 'tool' and messages[-1].type == 'human':
                answer = AIMessage(content='', tool_calls=[{'name': 'shipping_fee', 'id': 'fee-1',
                                                            'args': {'subtotal_yuan': 7}}])
            return ChatResult(generations=[ChatGeneration(message=answer)])

    directory = tmp_path / 'agents' / 'shipping'
    directory.mkdir(parents=True)
    (directory / 'SOUL.md').write_text('Read the rate.')
    (directory / 'config.toml').write_text(
        f'[model]\nref="{__name__}:SyncClient"\n[tools]\nshipping_fee="tools.shipping:shipping_fee"\n'
        + f'[[middleware]]\nref="{__name__}:RetryMiddleware"\nmax_retries={retries}\n')
    monkeypatch.setattr('tools.shipping.shipping_fee', shipping_fee)
    monkeypatch.setattr(SQLiteStore, '_commit', deny_completion)

    async def scenario():
        policies = RuntimePolicies(config_dir=tmp_path, model_factory=lambda _: CountingClient())
        data = tmp_path / 'data'
        async with open_runtime([echo_definition()], data, RuntimeLimits(1, 0), policies) as rt:
            handle = await rt.submit('echo', {'text': 'read'})
            for _ in range(2):
                with pytest.raises(StoreUnavailable, match='STORE_UNAVAILABLE'):
                    await rt.wait(handle.task_id)
        assert model_calls == ['human'] and tool_calls == ([7] if stage == 'tool' else [])
        work_id, = refused
        async with open_reader(data) as reader:
            record = await reader.get(handle.task_id)
            assert record.status == 'running' and record.result is None and record.nodes[0].output is None
            events = (await reader.events(handle.task_id, view='program')).events
            assert [e.kind for e in events if e.work_id == work_id and e.kind.startswith('work.')] == ['work.admitted']
            assert not any(e.kind in ('task.succeeded', 'node.succeeded', 'model.feedback') for e in events)
    asyncio.run(scenario())


@pytest.mark.parametrize('cancel_inside', [False, True], ids=['returned', 'cancelled-in-operation'])
def test_cancelling_native_caller_cannot_cancel_queued_finish_transaction(tmp_path, monkeypatch, cancel_inside):
    async def scenario():
        ctx = RunContext('queued-finish', 'native-run', 'native')
        entered, return_now = asyncio.Event(), asyncio.Event()
        occupied, free_writer = threading.Event(), threading.Event()
        queued = asyncio.Queue()

        async def native():
            entered.set()
            await return_now.wait()
            return 'result'

        def occupy_writer(db):
            occupied.set()
            assert free_writer.wait(10)

        async with open_host_store(tmp_path) as (store, epoch):
            journal = Journal(store)
            lifecycle = Lifecycle(journal, epoch)
            task = RunContext(ctx.task_id)
            await lifecycle.accept(task, 'offline')
            await lifecycle.start_task(task)
            await lifecycle.start_node(ctx, [], is_join=False)
            io = IODispatch(RuntimeLimits(1, 0), journal)
            caller = asyncio.create_task(io.run(ctx, 'tool', native, blocking=False, call_ref='A'))
            await asyncio.wait_for(entered.wait(), 5)
            barrier = asyncio.create_task(store.write(occupy_writer))
            try:
                assert await asyncio.to_thread(occupied.wait, 5)
                submit = store._writer.submit

                def observe_submit(*args, **kwargs):
                    future = submit(*args, **kwargs)
                    queued.put_nowait(future)
                    return future

                monkeypatch.setattr(store._writer, 'submit', observe_submit)
                if cancel_inside:
                    caller.cancel()  # The native operation itself must remain cancellable.
                else:
                    return_now.set()
                finish = await asyncio.wait_for(queued.get(), 5)
                assert not finish.running() and not finish.done()
                return_now.set()
                # B attempts admission before A's caller cancels and before A's commit.
                other = asyncio.create_task(io.run(ctx, 'tool', native, blocking=False, call_ref='B'))
                await asyncio.wait_for(queued.get(), 5)
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
            finally:
                free_writer.set()
                await barrier
            assert await other == 'result', 'finishing a journal write must not hold an I/O slot'
            await journal.emit(task, Event('control.committed'))
            await io.close()
        async with open_reader(tmp_path) as reader:
            events = (await reader.events(ctx.task_id, view='program')).events
            assert any(e.kind == 'control.committed' for e in events)
            for ref in ['A', 'B']:
                admission, completion = [e for e in events if e.call_ref == ref]
                assert (admission.kind, completion.kind) == ('work.admitted', 'work.finished')
                assert completion.work_id == admission.work_id
                assert completion.payload['status'] == ('failed' if ref == 'A' and cancel_inside else 'succeeded')
                assert completion.payload['dispatch_ns'] >= completion.payload['execution_ns'] >= 0
            assert not finish.cancelled()
    asyncio.run(asyncio.wait_for(scenario(), 15))
