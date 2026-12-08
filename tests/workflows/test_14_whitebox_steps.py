"""Stage-four contracts through real task scheduling and persistent whitebox evidence."""
import asyncio
import json
import sqlite3

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest

from examples.single_node_workflow import echo_definition
from workflow_runtime import RuntimeLimits, RuntimePolicies, WorkflowError, open_reader, open_runtime
from workflow_runtime.sqlite_store import DATABASE


SECRET = 'synthetic-whitebox-secret'


class QuotaError(RuntimeError):
    status_code = 429


class WhiteboxModel(BaseChatModel):
    @property
    def _llm_type(self):
        return 'whitebox-contract-probe'

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        request = next(message.content for message in messages if message.type == 'human')
        if request.startswith('quota'):
            raise QuotaError('429 insufficient_quota ' + SECRET)
        if request.startswith('timeout'):
            raise TimeoutError('model timed out ' + SECRET)
        calls = []
        feedback = [message for message in messages if isinstance(message, ToolMessage)]
        if request.startswith('correct') and len(feedback) < 2:
            calls = [{'name': 'shipping_fee', 'id': 'invalid' if not feedback else 'corrected',
                      'args': {'subtotal_yuan': 'not-a-number' if not feedback else 100}}]
        answer = AIMessage(content='done', tool_calls=calls,
                           usage_metadata={'input_tokens': 2, 'output_tokens': 1, 'total_tokens': 3})
        return ChatResult(generations=[ChatGeneration(message=answer)])


def test_work_spec_is_direct_json_and_has_no_executable_payload():
    from agent_factory.work import make_work
    spec = make_work('model', {'system': 'rules', 'messages': [], 'tools': []}, 1,
                     {'metadata': {'task_id': 'task', 'node_run_id': 'node'}, 'token_budget': 20})
    assert json.loads(json.dumps(spec)) == spec
    assert spec['kind'] == 'model' and spec['step_index'] == 1
    assert spec['task_id'] == 'task' and spec['node_run_id'] == 'node'
    with pytest.raises((TypeError, ValueError)):
        make_work('tool', {'operation': lambda: None}, 1, {})


@pytest.mark.parametrize(('failure_request', 'human_reason'), [('quota', '模型额度耗尽'), ('timeout', '模型响应超时')])
def test_failed_model_has_durable_coordinates_and_does_not_block_peer(tmp_path, failure_request, human_reason):
    async def scenario():
        policies = RuntimePolicies(model_factory=lambda _: WhiteboxModel(), sensitive_values=(SECRET,))
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(2, 2), policies) as runtime:
            failed, peer = await asyncio.gather(runtime.submit('echo', {'text': failure_request + ' ' + SECRET}),
                                               runtime.submit('echo', {'text': 'healthy peer'}))
            bad, good = await asyncio.gather(runtime.wait(failed.task_id), runtime.wait(peer.task_id))
            assert bad.status == 'failed' and good.status == 'succeeded'
            events = (await runtime.step_events(failed.task_id, bad.nodes[0].node_run_id)).events
            context, = [event for event in events if event.kind == 'step.context']
            assert context.payload['system'] and context.payload['tools'] and context.payload['messages']
            diagnostic, = [event.payload for event in events if event.kind == 'node.diagnostic']
            assert diagnostic['unit'] == 'model'
            assert diagnostic['human_reason'] == human_reason
            assert diagnostic['arch_layer'] == ['step_engine', 'io_scheduler', 'llm_adapter']
            assert ':' in diagnostic['code_location']
            assert diagnostic['queue_ns'] >= 0 and diagnostic['execution_ns'] > 0
            assert SECRET not in json.dumps([event.payload for event in events])
            assert '[REDACTED]' in json.dumps(context.payload)
            step = await runtime.step_events(failed.task_id, bad.nodes[0].node_run_id, step_index=1)
            assert step.events and all(event.round_id == 1 for event in step.events)
        async with open_reader(tmp_path) as reader:
            assert (await reader.step_events(failed.task_id, bad.nodes[0].node_run_id)).events == events
        with sqlite3.connect(tmp_path / DATABASE) as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == 1
    asyncio.run(scenario())


def test_tool_validation_feedback_is_visible_in_next_whitebox_step(tmp_path):
    async def scenario():
        policies = RuntimePolicies(model_factory=lambda _: WhiteboxModel(), sensitive_values=(SECRET,))
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(2, 2), policies) as runtime:
            task = await runtime.submit('echo', {'text': 'correct ' + SECRET})
            record = await runtime.wait(task.task_id)
            assert record.status == 'succeeded'
            events = (await runtime.step_events(task.task_id, record.nodes[0].node_run_id, limit=500)).events
            contexts = [event for event in events if event.kind == 'step.context']
            assert [event.round_id for event in contexts] == [1, 2, 3]
            error, = [event for event in events if event.kind == 'tool.error']
            assert error.call_ref == 'invalid' and error.round_id == 1
            second = json.dumps(contexts[1].payload, ensure_ascii=False)
            assert 'invalid' in second and 'subtotal_yuan' in second and 'valid integer' in second
            assert SECRET not in json.dumps([event.payload for event in events])
            calls = {event.work_id for event in events if event.kind == 'work.admitted'}
            assert len(calls) == 5  # Three models plus the rejected and corrected tool call.
            with pytest.raises(WorkflowError, match='NODE_NOT_FOUND'):
                await runtime.step_events(task.task_id, 'missing')
            with pytest.raises(WorkflowError, match='TASK_NOT_FOUND'):
                await runtime.step_events('missing', 'missing')
            with pytest.raises(WorkflowError, match='INVALID_PAGE'):
                await runtime.step_events(task.task_id, record.nodes[0].node_run_id, step_index=0)
    asyncio.run(scenario())


class DelayedWhiteboxModel(WhiteboxModel):
    entered: object | None = None

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        request = next(message.content for message in messages if message.type == 'human')
        if self.entered is not None:
            self.entered.set()
        await asyncio.sleep(10 if request == 'blocked' else 0.01)
        return self._generate(messages)


@pytest.mark.parametrize('setting', ['node_timeout_seconds', 'task_timeout_seconds'])
def test_real_deadline_records_model_diagnostic_and_releases_async_slot(tmp_path, setting):
    async def scenario():
        entered = asyncio.Event()
        policies = RuntimePolicies(model_factory=lambda _: DelayedWhiteboxModel(entered=entered), **{setting: 1.5})
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 1), policies) as runtime:
            task = await runtime.submit('echo', {'text': 'blocked'})
            await asyncio.wait_for(entered.wait(), 5)  # Prove this deadline interrupts actual model execution.
            failed = await runtime.wait(task.task_id)
            expected_code = 'NODE_TIMEOUT' if setting == 'node_timeout_seconds' else 'TASK_TIMEOUT'
            assert failed.failure['code'] == expected_code
            events = (await runtime.step_events(task.task_id, failed.nodes[0].node_run_id)).events
            diagnostic, = [event.payload for event in events if event.kind == 'node.diagnostic']
            assert diagnostic['unit'] == 'model'
            assert diagnostic['human_reason'] == '模型响应超时'
            assert diagnostic['arch_layer'] == ['step_engine', 'io_scheduler', 'llm_adapter']
            assert diagnostic['execution_ns'] is not None and diagnostic['execution_ns'] > 0
            peer = await runtime.submit('echo', {'text': 'peer'})
            assert (await runtime.wait(peer.task_id)).status == 'succeeded'
    asyncio.run(scenario())


def test_each_work_spec_carries_remaining_node_timeout(tmp_path, monkeypatch):
    from workflow_runtime.work import WorkScheduler
    original = WorkScheduler.run
    observed = []

    async def record(self, spec, executor):
        try:
            return await original(self, spec, executor)
        finally:
            observed.append(json.loads(json.dumps(spec)))

    monkeypatch.setattr(WorkScheduler, 'run', record)

    async def scenario():
        policies = RuntimePolicies(model_factory=lambda _: DelayedWhiteboxModel(), node_timeout_seconds=5.0)
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 1), policies) as runtime:
            task = await runtime.submit('echo', {'text': 'correct'})
            assert (await runtime.wait(task.task_id)).status == 'succeeded'
        assert len(observed) == 5
        remaining = [spec['timeout_s'] for spec in observed]
        assert all(0 < value <= 5.0 for value in remaining)
        assert remaining == sorted(remaining, reverse=True)
        assert remaining[-1] < remaining[0] - 0.02
    asyncio.run(scenario())



def test_sync_rate_limiter_cannot_start_generation_after_node_deadline(tmp_path):
    from threading import Event
    from langchain_core.rate_limiters import BaseRateLimiter
    from pydantic import Field

    class BlockingLimiter(BaseRateLimiter):
        def __init__(self):
            self.entered = Event()
            self.release = Event()

        def acquire(self, *, blocking=True):
            self.entered.set()
            assert self.release.wait(10)
            return True

        async def aacquire(self, *, blocking=True):
            return await asyncio.to_thread(self.acquire, blocking=blocking)

    class TrackedModel(WhiteboxModel):
        calls: list[str] = Field(default_factory=list)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.calls.append('generated')
            return super()._generate(messages, stop, run_manager, **kwargs)

    async def scenario():
        limiter = BlockingLimiter()
        model = TrackedModel(rate_limiter=limiter)
        policies = RuntimePolicies(model_factory=lambda _: model, node_timeout_seconds=0.8)
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 1), policies) as runtime:
            task = await runtime.submit('echo', {'text': 'direct'})
            try:
                assert await asyncio.to_thread(limiter.entered.wait, 5)
                failed = await runtime.wait(task.task_id)
                assert failed.failure['code'] == 'NODE_TIMEOUT'
                assert model.calls == []
            finally:
                limiter.release.set()
        assert model.calls == []
    asyncio.run(scenario())


from agent_factory.middleware import AgentMiddleware


class SleepingSyncWrapper(AgentMiddleware):
    entered = None
    release = None
    finished = None

    def wrap_model_call(self, request, handler):
        try:
            type(self).entered.set()
            type(self).release.wait(10)
            return handler(request)
        finally:
            type(self).finished.set()


def test_host_close_drains_cancelled_sync_wrapper_without_late_journal_writes(tmp_path, monkeypatch):
    from threading import Event
    from workflow_runtime.journal import Journal
    from workflow_runtime.sqlite_store import SQLiteStore

    SleepingSyncWrapper.entered = Event()
    SleepingSyncWrapper.release = Event()
    SleepingSyncWrapper.finished = Event()
    closed_stores = set()
    late_writes = []
    original_emit = Journal.emit
    original_close = SQLiteStore.close

    async def emit(self, context, event, *related, **kwargs):
        if id(self.store) in closed_stores:
            late_writes.append(event.kind)
        return await original_emit(self, context, event, *related, **kwargs)

    async def close(self):
        await original_close(self)
        closed_stores.add(id(self))

    monkeypatch.setattr(Journal, 'emit', emit)
    monkeypatch.setattr(SQLiteStore, 'close', close)
    configuration = tmp_path / 'config'
    agent = configuration / 'agents' / 'shipping'
    agent.mkdir(parents=True)
    (agent / 'SOUL.md').write_text('Reply briefly.', encoding='utf-8')
    (agent / 'config.toml').write_text(
        f'[model]\nref="{__name__}:WhiteboxModel"\n'
        f'[[middleware]]\nref="{__name__}:SleepingSyncWrapper"\n', encoding='utf-8')

    async def scenario():
        policies = RuntimePolicies(config_dir=configuration, node_timeout_seconds=0.8)
        loop = asyncio.get_running_loop()
        try:
            async with open_runtime([echo_definition()], tmp_path / 'data', RuntimeLimits(1, 1), policies) as runtime:
                task = await runtime.submit('echo', {'text': 'direct'})
                assert await asyncio.to_thread(SleepingSyncWrapper.entered.wait, 5)
                record = await runtime.wait(task.task_id)
                assert record.failure['code'] == 'NODE_TIMEOUT'
                assert not SleepingSyncWrapper.finished.is_set(), 'node timeout must not wait for a sleeping wrapper'
                loop.call_later(0.15, SleepingSyncWrapper.release.set)
            drained_at_close = SleepingSyncWrapper.finished.is_set()
        finally:
            SleepingSyncWrapper.release.set()
        await asyncio.sleep(0.2)
        assert late_writes == [], f'journal was used after close: {late_writes}'
        assert drained_at_close, 'host close must drain the actual synchronous wrapper thread'
    asyncio.run(scenario())



def test_queued_model_timeout_records_elapsed_queue_without_starting_provider(tmp_path):
    from threading import Event
    from pydantic import Field

    class SlowModel(WhiteboxModel):
        calls: list[str] = Field(default_factory=list)
        entered: object
        release: object

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            request = next(message.content for message in messages if message.type == 'human')
            self.calls.append(request)
            self.entered.set()
            if request == 'hold':
                self.release.wait(10)
            return super()._generate(messages, stop, run_manager, **kwargs)

    async def scenario():
        release = Event()
        model = SlowModel(entered=Event(), release=release)
        policies = RuntimePolicies(model_factory=lambda _: model, node_timeout_seconds=0.6)
        try:
            async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 1), policies) as runtime:
                first = await runtime.submit('echo', {'text': 'hold'})
                assert await asyncio.to_thread(model.entered.wait, 5)
                second = await runtime.submit('echo', {'text': 'queued'})
                record = await runtime.wait(second.task_id)
                assert record.failure['code'] == 'NODE_TIMEOUT'
                events = (await runtime.step_events(second.task_id, record.nodes[0].node_run_id)).events
                diagnostic, = [event.payload for event in events if event.kind == 'node.diagnostic']
                assert any(event.kind == 'work.queued' for event in events)
                assert diagnostic['human_reason'] == '调度排队超时'
                assert diagnostic['queue_ns'] >= 50_000_000
                assert model.calls == ['hold']
                assert (await runtime.wait(first.task_id)).failure['code'] == 'NODE_TIMEOUT'
                release.set()
        finally:
            release.set()
        assert model.calls == ['hold']
    asyncio.run(scenario())



def test_model_factory_failure_is_classified_by_boundary_not_exception_text(tmp_path):
    def broken_model_factory(_):
        raise ValueError('invalid prompt')

    async def scenario():
        async with open_runtime([echo_definition()], tmp_path,
                                policies=RuntimePolicies(model_factory=broken_model_factory)) as runtime:
            task = await runtime.submit('echo', {'text': 'direct'})
            record = await runtime.wait(task.task_id)
            events = (await runtime.step_events(task.task_id, record.nodes[0].node_run_id)).events
            diagnostic, = [event.payload for event in events if event.kind == 'node.diagnostic']
            assert record.failure['reason'] == 'assembly_error'
            assert diagnostic['unit'] == 'model'
            assert 'broken_model_factory' in diagnostic['code_location']
    asyncio.run(scenario())


@pytest.mark.parametrize('setting', ['node_timeout_seconds', 'task_timeout_seconds'])
def test_expired_timer_is_authoritative_when_loop_wakes_before_deadline(tmp_path, monkeypatch, setting):
    async def scenario():
        loop = asyncio.get_running_loop()
        original_call_at = loop.call_at
        observed_lead = []
        scheduled = []

        def early_call_at(when, callback, *args, context=None):
            timer = getattr(callback, '__self__', None)
            handle = original_call_at(when, callback, *args, context=context)
            if isinstance(timer, asyncio.Timeout) and when - loop.time() > 0.5:
                scheduled.append((when, handle, callback, args, context))
            return handle

        monkeypatch.setattr(loop, 'call_at', early_call_at)
        entered = asyncio.Event()
        policies = RuntimePolicies(model_factory=lambda _: DelayedWhiteboxModel(entered=entered),
                                   **{setting: 5.0})
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 1), policies) as runtime:
            task = await runtime.submit('echo', {'text': 'blocked'})
            await asyncio.wait_for(entered.wait(), 5)
            assert scheduled, 'expected an active asyncio.Timeout handle'
            for when, handle, callback, args, context in scheduled:
                if not handle.cancelled():
                    handle.cancel()

                    def wake_early(deadline=when, fn=callback, cb_args=args):
                        observed_lead.append(deadline - loop.time())
                        fn(*cb_args)

                    # Model the timer rounding permitted by event-loop clock resolution
                    # only after the provider has entered, avoiding startup-I/O races.
                    original_call_at(loop.time() + 0.01, wake_early, context=context)
            record = await asyncio.wait_for(runtime.wait(task.task_id), 5)
            expected_code = 'NODE_TIMEOUT' if setting == 'node_timeout_seconds' else 'TASK_TIMEOUT'
            assert record.failure['code'] == expected_code
            assert observed_lead and observed_lead[0] > 0.5
            events = (await runtime.step_events(task.task_id, record.nodes[0].node_run_id)).events
            diagnostic, = [event.payload for event in events if event.kind == 'node.diagnostic']
            assert diagnostic['unit'] == 'model'
            assert diagnostic['human_reason'] == '模型响应超时'
    asyncio.run(scenario())



def test_host_close_yields_to_callbacks_of_already_done_background_tasks(tmp_path):
    class PendingWithSpinWatchdog(set):
        checks = 0

        def __bool__(self):
            if len(self):
                self.checks += 1
                if self.checks > 64:
                    raise AssertionError('host close busy-spun without letting done callbacks drain')
            return len(self) != 0

    async def scenario():
        async with open_runtime([echo_definition()], tmp_path) as runtime:
            completed = asyncio.create_task(asyncio.sleep(0))
            await completed
            pending = runtime._atomic_work = PendingWithSpinWatchdog({completed})
            completed.add_done_callback(pending.discard)
            assert completed.done() and len(pending) == 1
            await runtime.close()
            assert len(pending) == 0
    asyncio.run(scenario())



class MisleadingModelConstructor(WhiteboxModel):
    def __init__(self, **kwargs):
        raise ValueError('invalid prompt')


def test_factory_diagnostic_preserves_structured_unit_and_original_constructor(tmp_path):
    configuration = tmp_path / 'config'
    agent = configuration / 'agents' / 'shipping'
    agent.mkdir(parents=True)
    (agent / 'SOUL.md').write_text('Reply briefly.', encoding='utf-8')
    (agent / 'config.toml').write_text(
        f'[model]\nref="{__name__}:MisleadingModelConstructor"\n', encoding='utf-8')

    async def scenario():
        policies = RuntimePolicies(config_dir=configuration)
        async with open_runtime([echo_definition()], tmp_path / 'data', policies=policies) as runtime:
            task = await runtime.submit('echo', {'text': 'direct'})
            record = await runtime.wait(task.task_id)
            events = (await runtime.step_events(task.task_id, record.nodes[0].node_run_id)).events
            diagnostic, = [event.payload for event in events if event.kind == 'node.diagnostic']
            assert diagnostic['unit'] == 'model'
            assert diagnostic['code_location'] == f'{__name__}:MisleadingModelConstructor.__init__'
    asyncio.run(scenario())
