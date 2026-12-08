"""Use the client, filesystem side effect and independent SQLite reader as distinct witnesses."""
import asyncio
from collections import Counter
from contextlib import closing
from dataclasses import replace
import sqlite3

import pytest

from examples.contain_node_failures import run_cases
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from workflow_runtime import (
    AGENT_FAILURE_REASONS, FAILURE_CATEGORIES, EdgeSpec, InputBinding, NodeSpec, RuntimeLimits, RuntimePolicies,
    WorkflowDefinition, WorkflowError, classify_failure, open_reader, open_runtime,
)
from workflow_runtime.sqlite_store import DATABASE


def test_tool_correction_fatal_node_and_late_sibling_are_session_local(tmp_path):
    async def scenario():
        single, failed, peer, gates = await run_cases(tmp_path)
        assert single.status == 'succeeded' and single.result == {'answer': 'Wrote note.txt (6 bytes)'}
        assert (failed.status, failed.result) == ('failed', None)
        assert peer.status == 'succeeded' and peer.result == {'answer': 'T2:save/T2:check'}
        assert Counter(gates.calls) == {('single', 'save'): 3, ('T1', 'save'): 3, ('T1', 'check'): 1,
                                        ('T2', 'save'): 1, ('T2', 'check'): 1, ('T2', 'join'): 1}
        async with open_reader(tmp_path / 'data') as reader:
            for session, record in [('single', single), ('T1', failed)]:
                assert await reader.get(record.task_id) == record
                events = (await reader.events(record.task_id, view='program')).events
                original, = [e for e in events if e.kind == 'tool.error']
                corrected, = [e for e in events if e.kind == 'tool.result']
                feedback = [seen for seen in gates.feedback if seen[0] == session]
                assert original.payload['error_type'] == 'ValueError' and original.call_ref == session + '-invalid'
                assert corrected.call_ref == session + '-corrected'
                assert [(ref, status) for _, ref, status, _ in feedback] == [(original.call_ref, 'error'),
                                                                              (corrected.call_ref, 'success')]
                assert original.payload['detail'] in feedback[0][3]
                assert 'Correct the input' in feedback[0][3] and 'Wrote note.txt' in feedback[1][3]
                assert (tmp_path / session / 'note.txt').read_text(encoding='utf-8') == session

            nodes = {n.node_key: n for n in failed.nodes}
            assert nodes.keys() == {'save', 'check'} and nodes['save'].status == 'failed'
            assert failed.failure == {'code': 'NODE_FAILED', 'node_key': 'save', 'node_run_id': nodes['save'].node_run_id,
                                      'stage': 'agent', 'reason': 'model_error'}
            assert failed.failure_category == 'agent_runtime'
            events = (await reader.events(failed.task_id, view='program')).events
            terminal, = [e for e in events if e.kind in ('task.failed', 'task.succeeded', 'task.interrupted')]
            assert terminal.kind == 'task.failed' and terminal.payload == failed.failure
            late, = [e for e in events if e.kind == 'work.finished' and e.node_run_id == nodes['check'].node_run_id]
            assert late.seq > terminal.seq and late.payload['status'] == 'succeeded'
            assert 'demo-only-value' not in repr((failed, events))
            peer_events = (await reader.events(peer.task_id, view='program')).events
            assert await reader.get(peer.task_id) == peer and all(e.task_id == peer.task_id for e in peer_events)
            assert failed.task_id != peer.task_id and failed.topic == peer.topic
            assert not any(marker in repr((peer, peer_events)) for marker in ('T1-invalid', 'T1-corrected', 'demo-only-value'))
            assert not any(e.kind.endswith(('.error', '.failed')) for e in peer_events)

    asyncio.run(scenario())


@pytest.mark.parametrize('stage', ['input', 'output'])
def test_adapter_failure_reports_actual_stage_without_plugin_exception_data(tmp_path, single_topic, stage):
    definition, policies, model = single_topic
    model.release.set()
    private = 'private-adapter-detail'
    plugin_error = type(private, (Exception,), {})

    def broken(_):
        raise plugin_error(private)

    spec, = definition.nodes
    definition = replace(definition, nodes=(replace(spec, **{stage + '_adapter': broken}),))

    async def scenario():
        async with open_runtime([definition], tmp_path, policies=policies) as runtime:
            handle = await runtime.submit(definition.topic, {'text': 'check adapter'})
            record = await runtime.wait(handle.task_id)
        async with open_reader(tmp_path) as reader:
            assert await reader.get(handle.task_id) == record
            events = (await reader.events(handle.task_id, view='program')).events
        node, = record.nodes
        failure, = [e for e in events if e.kind == 'task.failed']
        assert record.status == node.status == 'failed' and record.result is node.output is None
        assert model.entered.is_set() == (stage == 'output')
        assert record.failure == failure.payload == {'code': 'NODE_FAILED', 'stage': stage, 'reason': 'UnhandledException',
                                                    'node_run_id': node.node_run_id, 'node_key': node.node_key}
        assert private not in repr((record, events))

    asyncio.run(scenario())


def test_refused_task_failure_event_rolls_back_terminal_state_without_reexecution(tmp_path, single_topic):
    definition, policies, model = single_topic
    model.release.set()
    calls = []

    def broken(_):
        calls.append('extract')
        raise ValueError('unpublished detail')

    spec, = definition.nodes
    definition = replace(definition, nodes=(replace(spec, output_adapter=broken),))

    async def scenario():
        async with open_runtime([definition], tmp_path, policies=policies) as runtime:
            with closing(sqlite3.connect(tmp_path / DATABASE)) as db:
                db.execute("""CREATE TRIGGER refuse_failure BEFORE INSERT ON events WHEN NEW.kind='task.failed'
                              BEGIN SELECT RAISE(ABORT,'refused'); END""")
            handle = await runtime.submit(definition.topic, {'text': 'only once'})
            with pytest.raises(WorkflowError, match='STORE_UNAVAILABLE'):
                await runtime.wait(handle.task_id)
        async with open_reader(tmp_path) as reader:
            record = await reader.get(handle.task_id)
            events = (await reader.events(handle.task_id, view='program')).events
        node, = record.nodes
        assert calls == ['extract'] and node.status == 'failed'
        assert record.status == 'running' and record.ended_at is record.failure is record.result is None
        assert [e.kind for e in events if e.kind.startswith('task.')] == ['task.accepted', 'task.started']

    asyncio.run(scenario())


def test_five_layer_failure_taxonomy_mapping():
    expected = {
        'BINDING_ERROR': 'orchestration',
        'WORKFLOW_FAILED': 'orchestration',
        'RESOURCE_BUSY': 'resource',
        'CPU_WORKER_LOST': 'resource',
        'CPU_UNAVAILABLE': 'resource',
        'NODE_FAILED': 'agent_runtime',
        'STORE_UNAVAILABLE': 'storage_host',
        'STORE_IN_USE': 'storage_host',
        'UNSUPPORTED_STORE_VERSION': 'storage_host',
        'TASK_TIMEOUT': 'guardrail_eval',
        'NODE_TIMEOUT': 'guardrail_eval',
        'RECURSION_LIMIT_EXCEEDED': 'guardrail_eval',
        'TOKEN_BUDGET_EXCEEDED': 'guardrail_eval',
        'TASK_CANCELLED': 'guardrail_eval',
        'EVALUATION_FAILED': 'guardrail_eval',
    }
    assert set(expected.values()) == set(FAILURE_CATEGORIES)
    for code, category in expected.items():
        assert classify_failure(code) == category
    assert classify_failure(status='interrupted') == 'storage_host'
    assert classify_failure(status='cancelled') == 'guardrail_eval'
    assert classify_failure(evaluation_status='error') == 'guardrail_eval'
    assert classify_failure(status='succeeded') is None


def test_agent_stage_failure_reasons_distinguish_origins_without_leaking_secrets(tmp_path, single_topic, monkeypatch):
    definition, policies, model = single_topic
    model.release.set()
    secret = 'secret-agent-stage-leak'
    policies = replace(policies, sensitive_values=(secret,))
    secret_error = type('SecretOriginError', (Exception,), {})

    class ToolCallingModel(BaseChatModel):
        @property
        def _llm_type(self):
            return 'tool-caller'

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            msg = AIMessage(content='', tool_calls=[{'id': 'call-boom', 'name': 'shipping_fee', 'args': {'subtotal_yuan': 10}}])
            return ChatResult(generations=[ChatGeneration(message=msg)])

    class FailingModel(BaseChatModel):
        @property
        def _llm_type(self):
            return 'failing-upstream'

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raise secret_error(secret)

    def broken_tool(subtotal_yuan: float) -> str:
        raise secret_error(secret)

    async def scenario():
        # 1. model_error: upstream model failure
        model_policies = replace(policies, model_factory=lambda _: FailingModel())
        async with open_runtime([definition], tmp_path / 'model', policies=model_policies) as runtime:
            h = await runtime.submit(definition.topic, {'text': 'go'})
            rec = await runtime.wait(h.task_id)
            ev = (await runtime.events(h.task_id, view='program')).events
            assert rec.failure['code'] == 'NODE_FAILED' and rec.failure['stage'] == 'agent'
            assert rec.failure['reason'] == 'model_error' and rec.failure_category == 'agent_runtime'
            assert secret not in repr((rec, ev))

        # 2. assembly_error: model_factory / AgentFactory assembly failure
        def bad_factory(_):
            raise secret_error(secret)

        asm_policies = replace(policies, model_factory=bad_factory)
        async with open_runtime([definition], tmp_path / 'assembly', policies=asm_policies) as runtime:
            h = await runtime.submit(definition.topic, {'text': 'go'})
            rec = await runtime.wait(h.task_id)
            ev = (await runtime.events(h.task_id, view='program')).events
            assert rec.failure['code'] == 'NODE_FAILED' and rec.failure['stage'] == 'agent'
            assert rec.failure['reason'] == 'assembly_error' and rec.failure_category == 'agent_runtime'
            assert secret not in repr((rec, ev))

        # 3. tool_error: uncaught tool exception
        import agent_factory.factory as factory_mod
        orig_load_tool = factory_mod.load_tool

        def patched_load_tool(name, spec):
            if name == 'shipping_fee':
                return StructuredTool.from_function(func=broken_tool, name='shipping_fee',
                                                    description='boom', handle_tool_error=False)
            return orig_load_tool(name, spec)

        monkeypatch.setattr(factory_mod, 'load_tool', patched_load_tool)
        tool_policies = replace(policies, model_factory=lambda _: ToolCallingModel(), sensitive_values=(secret,))
        async with open_runtime([definition], tmp_path / 'tool', policies=tool_policies) as runtime:
            h = await runtime.submit(definition.topic, {'text': 'go'})
            rec = await runtime.wait(h.task_id)
            ev = (await runtime.events(h.task_id, view='program')).events
            assert rec.failure['code'] == 'NODE_FAILED' and rec.failure['stage'] == 'agent'
            assert rec.failure['reason'] == 'tool_error' and rec.failure_category == 'agent_runtime'
            assert secret not in repr((rec, ev))
        monkeypatch.setattr(factory_mod, 'load_tool', orig_load_tool)

        # 4. framework_error: internal agent.ainvoke failure outside model/tool calls
        from agent_factory.factory import AgentFactory
        orig_create = AgentFactory.create_from_definition

        class BrokenAgent:
            async def ainvoke(self, inputs, config=None):
                raise secret_error(secret)

        monkeypatch.setattr(AgentFactory, 'create_from_definition', lambda self, *a, **kw: BrokenAgent())
        async with open_runtime([definition], tmp_path / 'framework', policies=policies) as runtime:
            h = await runtime.submit(definition.topic, {'text': 'go'})
            rec = await runtime.wait(h.task_id)
            ev = (await runtime.events(h.task_id, view='program')).events
            assert rec.failure['code'] == 'NODE_FAILED' and rec.failure['stage'] == 'agent'
            assert rec.failure['reason'] == 'framework_error' and rec.failure_category == 'agent_runtime'
            assert secret not in repr((rec, ev))
        monkeypatch.setattr(AgentFactory, 'create_from_definition', orig_create)

    assert set(AGENT_FAILURE_REASONS) == {'model_error', 'assembly_error', 'tool_error', 'framework_error'}
    asyncio.run(scenario())


def test_five_layer_runtime_scenarios_assign_failure_category(tmp_path, single_topic):
    definition, policies, gate = single_topic

    async def scenario():
        # 1. orchestration: BINDING_ERROR (upstream omits a declared field at runtime)
        first = replace(definition.nodes[0], input_bindings=(InputBinding('text', 'text'),),
                        output_adapter=lambda _: {'other': 'x'}, output_fields=('answer',))
        second = NodeSpec('second', first.agent_name,
                          input_adapter=lambda inputs: {'messages': [('user', inputs['missing'])]},
                          output_adapter=lambda state: {'answer': state['messages'][-1].content},
                          input_bindings=(InputBinding('missing', 'answer', first.node_key),),
                          output_fields=('answer',))
        binding_def = WorkflowDefinition('bind', {'text': str}, (first, second), lambda out: out['second'],
                                         edges=(EdgeSpec(first.node_key, 'second'),))
        gate.release.set()
        async with open_runtime([binding_def], tmp_path / 'orch', policies=policies) as runtime:
            h = await runtime.submit('bind', {'text': 'ok'})
            rec = await runtime.wait(h.task_id)
            assert rec.failure['code'] == 'BINDING_ERROR' and rec.failure_category == 'orchestration'

        # 2. resource: RESOURCE_BUSY
        gate.entered.clear()
        gate.release.clear()
        async with open_runtime([definition], tmp_path / 'res', RuntimeLimits(1, 0), policies) as runtime:
            h1 = await runtime.submit(definition.topic, {'text': 'hold'})
            try:
                await asyncio.wait_for(gate.entered.wait(), 5)
                h2 = await runtime.submit(definition.topic, {'text': 'reject'})
                rec2 = await runtime.wait(h2.task_id)
                assert rec2.failure['code'] == 'RESOURCE_BUSY' and rec2.failure_category == 'resource'
            finally:
                gate.release.set()
            await runtime.wait(h1.task_id)

        # 3. guardrail_eval: NODE_TIMEOUT and cancelled
        gate.entered.clear()
        gate.release.clear()
        async with open_runtime([definition], tmp_path / 'guard', RuntimeLimits(2, 2),
                                replace(policies, node_timeout_seconds=0.3)) as runtime:
            h_to = await runtime.submit(definition.topic, {'text': 'slow'})
            try:
                await asyncio.wait_for(gate.entered.wait(), 5)
                rec_to = await runtime.wait(h_to.task_id)
                assert rec_to.failure['code'] == 'NODE_TIMEOUT' and rec_to.failure_category == 'guardrail_eval'
            finally:
                gate.release.set()

        gate.entered.clear()
        gate.release.clear()
        async with open_runtime([definition], tmp_path / 'cancel', RuntimeLimits(2, 2), policies) as runtime:
            h_can = await runtime.submit(definition.topic, {'text': 'cancel-me'})
            try:
                await asyncio.wait_for(gate.entered.wait(), 5)
                rec_can = await runtime.cancel(h_can.task_id)
                assert rec_can.status == 'cancelled' and rec_can.failure is None
                assert rec_can.failure_category == 'guardrail_eval'
            finally:
                gate.release.set()

        # 4. storage_host: interrupted after host takeover
        host_dir = tmp_path / 'host'
        async with open_runtime([definition], host_dir, policies=policies) as runtime:
            from workflow_runtime.journal import RunContext
            await runtime.lifecycle.accept(RunContext('orphan-task'), definition.topic)
        async with open_runtime([definition], host_dir, policies=policies) as runtime:
            rec_int = await runtime.get('orphan-task')
            assert rec_int.status == 'interrupted' and rec_int.failure is None
            assert rec_int.failure_category == 'storage_host'

    asyncio.run(scenario())
