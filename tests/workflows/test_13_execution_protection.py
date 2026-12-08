"""Check guardrails through real Agent, tool, SQLite and dispatch boundaries."""
import asyncio
from contextlib import closing
from dataclasses import replace
import sqlite3
from threading import Event as ThreadEvent

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest

from examples.single_node_workflow import GatedEchoModel, echo_definition
from workflow_runtime import EdgeSpec, InputBinding, RuntimeLimits, RuntimePolicies, WorkflowError, open_runtime
from workflow_runtime.sqlite_store import DATABASE


class UsageModel(BaseChatModel):
    @property
    def _llm_type(self):
        return 'metered-shipping'

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        last = messages[-1]
        calls = []
        loop = any(m.content == 'loop' for m in messages)
        if loop or (not isinstance(last, ToolMessage) and last.content == 'use tool'):
            calls = [{'name': 'shipping_fee', 'args': {'subtotal_yuan': 100}, 'id': f'fee-{len(messages)}'}]
        answer = AIMessage(content='done', tool_calls=calls,
                           usage_metadata={'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5})
        return ChatResult(generations=[ChatGeneration(message=answer)])


@pytest.mark.parametrize('limits', [None, RuntimeLimits(1, 2)], ids=['unlimited-io', 'sync-worker'])
@pytest.mark.parametrize(('budget', 'expected_totals', 'tool_calls', 'status'), [
    (4, [5], 0, 'failed'), (5, [5, 10], 1, 'failed'), (10, [5, 10], 1, 'succeeded'),
    (None, [5, 10], 1, 'succeeded'),
])
def test_usage_and_budget_before_tool_and_at_final_result(tmp_path, limits, budget, expected_totals, tool_calls, status):
    async def scenario():
        policies = RuntimePolicies(model_factory=lambda _: UsageModel(), max_tokens=budget)
        async with open_runtime([echo_definition()], tmp_path, limits, policies) as runtime:
            task = await runtime.submit('echo', {'text': 'use tool'})
            record = await runtime.wait(task.task_id)
            events = (await runtime.events(task.task_id, view='program')).events
            usage = [event for event in events if event.kind == 'model.usage']
            assert [e.payload['cumulative']['total_tokens'] for e in usage] == expected_totals
            assert [e.round_id for e in usage] == list(range(1, len(usage) + 1))
            for index, event in enumerate(usage, 1):
                assert event.node_run_id == record.nodes[0].node_run_id
                assert event.payload == {
                    'usage': {'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5},
                    'cumulative': {'input_tokens': 3 * index, 'output_tokens': 2 * index, 'total_tokens': 5 * index},
                    'max_tokens': budget, 'budget_exceeded': budget is not None and 5 * index > budget,
                }
            assert len([event for event in events if event.kind == 'tool.result']) == tool_calls
            assert record.status == status
            if status == 'failed':
                assert record.failure['code'] == 'TOKEN_BUDGET_EXCEEDED'
            if budget == 5:
                peer = await runtime.submit('echo', {'text': 'direct'})
                assert (await runtime.wait(peer.task_id)).status == 'succeeded'
    asyncio.run(scenario())


@pytest.mark.parametrize(('setting', 'code'), [('node_timeout_seconds', 'NODE_TIMEOUT'),
                                              ('task_timeout_seconds', 'TASK_TIMEOUT')])
def test_timeout_releases_slot_for_peer(tmp_path, single_topic, setting, code):
    topic, policies, gate = single_topic

    async def scenario():
        async with open_runtime([topic], tmp_path, RuntimeLimits(1, 1),
                                replace(policies, **{setting: 0.6})) as runtime:
            task = await runtime.submit('echo', {'text': 'blocked'})
            try:
                await asyncio.wait_for(gate.entered.wait(), 10)
                failed = await asyncio.wait_for(runtime.wait(task.task_id), 10)
                assert failed.status == 'failed' and failed.failure['code'] == code
                assert failed.nodes[0].status == 'failed'
            finally:
                gate.release.set()
            peer = await runtime.submit('echo', {'text': 'free slot'})
            assert (await runtime.wait(peer.task_id)).result == {'answer': 'free slot'}
    asyncio.run(scenario())


def test_agent_recursion_limit_contains_tool_loop(tmp_path):
    async def scenario():
        policies = RuntimePolicies(model_factory=lambda _: UsageModel(), recursion_limit=4)
        async with open_runtime([echo_definition()], tmp_path, policies=policies) as runtime:
            task = await runtime.submit('echo', {'text': 'loop'})
            assert (await runtime.wait(task.task_id)).failure['code'] == 'RECURSION_LIMIT_EXCEEDED'
            peer = await runtime.submit('echo', {'text': 'direct'})
            assert (await runtime.wait(peer.task_id)).status == 'succeeded'
    asyncio.run(scenario())


def test_task_budget_spans_nodes(tmp_path):
    first = replace(echo_definition().nodes[0], input_bindings=(InputBinding('text', 'text'),),
                    output_fields=('answer',))
    second = replace(first, node_key='second')
    topic = replace(echo_definition(), nodes=(first, second), edges=(EdgeSpec('reply', 'second'),))

    async def scenario():
        policies = RuntimePolicies(model_factory=lambda _: UsageModel(), max_tokens=7)
        async with open_runtime([topic], tmp_path, policies=policies) as runtime:
            task = await runtime.submit('echo', {'text': 'direct'})
            record = await runtime.wait(task.task_id)
            assert record.failure['code'] == 'TOKEN_BUDGET_EXCEEDED' and record.failure['node_key'] == 'second'
            usage = [e for e in (await runtime.events(task.task_id, view='program')).events if e.kind == 'model.usage']
            assert [e.node_run_id for e in usage] == [n.node_run_id for n in record.nodes]
            assert [e.payload['cumulative']['total_tokens'] for e in usage] == [5, 10]
    asyncio.run(scenario())


def test_cancel_queued_and_running_thread_preserves_real_capacity_and_late_evidence(tmp_path):
    entered, release = ThreadEvent(), ThreadEvent()

    class BlockingModel(UsageModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if messages[-1].content == 'hold':
                entered.set()
                assert release.wait(10)
            return super()._generate(messages)

    async def scenario():
        async with open_runtime([echo_definition()], tmp_path, RuntimeLimits(1, 1),
                                RuntimePolicies(model_factory=lambda _: BlockingModel())) as runtime:
            first = await runtime.submit('echo', {'text': 'hold'})
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                queued = await runtime.submit('echo', {'text': 'in queue'})
                async with asyncio.timeout(5):
                    while not any(e.kind == 'work.queued' for e in
                                  (await runtime.events(queued.task_id, view='program')).events):
                        await asyncio.sleep(0.01)
                assert (await runtime.cancel(queued.task_id)).status == 'cancelled'
                await runtime.wait(queued.task_id)
                assert (await runtime.cancel(first.task_id)).status == 'cancelled'
                peer = await runtime.submit('echo', {'text': 'peer'})
                async with asyncio.timeout(5):
                    while not any(e.kind == 'work.queued' for e in
                                  (await runtime.events(peer.task_id, view='program')).events):
                        await asyncio.sleep(0.01)
            finally:
                release.set()
            assert (await runtime.wait(peer.task_id)).status == 'succeeded'
            record = await runtime.wait(first.task_id)
            assert record.status == record.nodes[0].status == 'cancelled' and record.result is None
            events = (await runtime.events(first.task_id, view='program')).events
            assert next(e.seq for e in events if e.kind == 'work.finished') > next(
                e.seq for e in events if e.kind == 'task.cancelled')
    asyncio.run(scenario())


def test_competing_cancel_calls_commit_once_and_wait_drains_evaluation(tmp_path, single_topic):
    topic, policies, gate = single_topic

    class GatedFirstModel(GatedEchoModel):
        async def _agenerate(self, messages, **kwargs):
            if messages[-1].content == 'blocked':
                return await super()._agenerate(messages, **kwargs)
            return self._generate(messages)

    async def scenario():
        evaluations = []
        release_evaluation = asyncio.Event()

        async def evaluate(record):
            evaluations.append(record.status)
            await release_evaluation.wait()
            return 'checked'

        guarded = replace(policies, model_factory=lambda _: GatedFirstModel(gate=gate))
        async with open_runtime([replace(topic, evaluator=evaluate)], tmp_path, RuntimeLimits(1, 1), guarded) as runtime:
            task = await runtime.submit('echo', {'text': 'blocked'})
            try:
                await asyncio.wait_for(gate.entered.wait(), 3)
                waiter = asyncio.create_task(runtime.wait(task.task_id))
                cancelled = await asyncio.wait_for(asyncio.gather(runtime.cancel(task.task_id),
                                                                  runtime.cancel(task.task_id)), 3)
                assert all(r.status == r.nodes[0].status == 'cancelled' for r in cancelled)
                assert all(r.evaluation_status == 'pending' and r.result is None for r in cancelled)
                assert not waiter.done()
                peer = await runtime.submit('echo', {'text': 'peer'})
                release_evaluation.set()
                assert (await asyncio.wait_for(runtime.wait(peer.task_id), 3)).status == 'succeeded'
                assert (await waiter).evaluation_receipt == 'checked'
                assert sorted(evaluations) == ['cancelled', 'succeeded']
                events = (await runtime.events(task.task_id, view='program')).events
                assert [e.kind for e in events if e.kind in ('node.cancelled', 'task.cancelled')] == [
                    'node.cancelled', 'task.cancelled']
                assert (await runtime.cancel(peer.task_id)).status == 'succeeded'
            finally:
                gate.release.set()
                release_evaluation.set()
    asyncio.run(scenario())


def test_refused_cancel_transaction_leaves_execution_and_node_running(tmp_path, single_topic):
    topic, policies, gate = single_topic

    async def scenario():
        async with open_runtime([topic], tmp_path, policies=policies) as runtime:
            task = await runtime.submit('echo', {'text': 'keep running'})
            try:
                await asyncio.wait_for(gate.entered.wait(), 3)
                with closing(sqlite3.connect(tmp_path / DATABASE)) as db:
                    db.execute("""CREATE TRIGGER refuse_cancel BEFORE INSERT ON events WHEN NEW.kind='task.cancelled'
                                  BEGIN SELECT RAISE(ABORT,'refused'); END""")
                with pytest.raises(WorkflowError, match='STORE_UNAVAILABLE'):
                    await runtime.cancel(task.task_id)
                record = await runtime.get(task.task_id)
                assert record.status == record.nodes[0].status == 'running'
                assert not any(e.kind.endswith('.cancelled') for e in
                               (await runtime.events(task.task_id, view='program')).events)
            finally:
                gate.release.set()
            assert (await runtime.wait(task.task_id)).status == 'succeeded'
    asyncio.run(scenario())


@pytest.mark.parametrize('limits', [None, RuntimeLimits(1, 0)])
def test_refused_usage_evidence_never_confirms_a_budget_or_result(tmp_path, limits):
    async def scenario():
        policies = RuntimePolicies(model_factory=lambda _: UsageModel(), max_tokens=4)
        async with open_runtime([echo_definition()], tmp_path, limits, policies) as runtime:
            with closing(sqlite3.connect(tmp_path / DATABASE)) as db:
                db.execute("""CREATE TRIGGER refuse_usage BEFORE INSERT ON events WHEN NEW.kind='model.usage'
                              BEGIN SELECT RAISE(ABORT,'refused'); END""")
            task = await runtime.submit('echo', {'text': 'use tool'})
            with pytest.raises(WorkflowError, match='STORE_UNAVAILABLE'):
                await runtime.wait(task.task_id)
            assert (await runtime.get(task.task_id)).status == 'running'
            events = (await runtime.events(task.task_id, view='program')).events
            assert not any(e.kind in ('model.usage', 'tool.result', 'task.failed', 'task.succeeded') for e in events)
    asyncio.run(scenario())


@pytest.mark.parametrize(('name', 'value'), [
    ('task_timeout_seconds', True), ('node_timeout_seconds', 0), ('task_timeout_seconds', float('inf')),
    ('node_timeout_seconds', float('nan')), ('recursion_limit', 1.5), ('max_tokens', False), ('max_tokens', -1),
])
def test_reject_invalid_policy(name, value):
    with pytest.raises(ValueError, match=name):
        RuntimePolicies(**{name: value})
