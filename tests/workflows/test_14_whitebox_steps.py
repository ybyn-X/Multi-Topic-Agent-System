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
    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        request = next(message.content for message in messages if message.type == 'human')
        await asyncio.sleep(2 if request == 'blocked' else 0.01)
        return self._generate(messages)


@pytest.mark.parametrize('setting', ['node_timeout_seconds', 'task_timeout_seconds'])
def test_real_deadline_records_model_diagnostic_and_releases_async_slot(tmp_path, setting):
    async def scenario():
        policies = RuntimePolicies(model_factory=lambda _: DelayedWhiteboxModel(), **{setting: 0.08})
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 1), policies) as runtime:
            task = await runtime.submit('echo', {'text': 'blocked'})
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
        policies = RuntimePolicies(model_factory=lambda _: DelayedWhiteboxModel(), node_timeout_seconds=1.0)
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 1), policies) as runtime:
            task = await runtime.submit('echo', {'text': 'correct'})
            assert (await runtime.wait(task.task_id)).status == 'succeeded'
        assert len(observed) == 5
        remaining = [spec['timeout_s'] for spec in observed]
        assert all(0 < value < 1.0 for value in remaining)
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
            assert self.release.wait(3)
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
        policies = RuntimePolicies(model_factory=lambda _: model, node_timeout_seconds=0.08)
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 1), policies) as runtime:
            task = await runtime.submit('echo', {'text': 'direct'})
            try:
                assert await asyncio.to_thread(limiter.entered.wait, 2)
                failed = await runtime.wait(task.task_id)
                assert failed.failure['code'] == 'NODE_TIMEOUT'
                assert model.calls == []
            finally:
                limiter.release.set()
        assert model.calls == []
    asyncio.run(scenario())
