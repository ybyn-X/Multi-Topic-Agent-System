"""Inspection findings belong to one committed source event and one Agent run."""
import asyncio
from collections.abc import Callable
from dataclasses import replace
import json
import shutil

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from agent_factory.factory import DEFAULT_CONFIG_DIR

from examples.inspect_failures import SampleModel, demonstrate
from examples.single_node_workflow import echo_definition
from workflow_runtime import RuntimePolicies, WorkflowError, open_runtime
from workflow_runtime.evidence import EvidenceRedactor
from workflow_runtime.inspection import open_inspector
from workflow_runtime.inspection_events import InspectionReader, reject_quality
from workflow_runtime.journal import Event, RunContext


def test_offline_reconnect_and_late_rejection(tmp_path):
    records = asyncio.run(demonstrate(tmp_path))
    for row in records:
        assert row['trigger']['task_id'] == row['conclusion']['trigger']['task_id']
        assert row['trigger']['snapshot_id'] == 'demo-v1'
        assert row['conclusion']['evidence_seqs']


class InspectorResponse(SampleModel):
    response: str

    def _generate(self, messages, **kwargs):
        reply = super()._generate(messages, **kwargs)
        reply.generations[0].message.content = self.response
        return reply


@pytest.mark.parametrize('mode', ['missing_snapshot', 'invalid_citation', 'missing_material'])
def test_non_repairable_and_inspector_failures_are_queryable_without_recursion(tmp_path, mode):
    async def run():
        source, audit = tmp_path / 'source', tmp_path / 'audit'
        async with open_runtime([echo_definition()], source,
                                policies=RuntimePolicies(model_factory=lambda _: SampleModel())) as business:
            task = await business.submit('echo', {'text': 'private business text'},
                                         admission_metadata={} if mode == 'missing_snapshot' else {'snapshot_id': 'v1'})
            assert (await business.wait(task.task_id)).status == 'succeeded'
            terminal = (await business.events(task.task_id, view='program')).events[-1]
            request = dict(request_id='review-1', origin='human', criterion='Required format',
                           observation='Observed mismatch. token=private-value', evidence_seqs=[terminal.seq])
            seq, duplicate = await asyncio.gather(*(reject_quality(business, task.task_id, **request) for _ in range(2)))
            assert seq == duplicate
            with pytest.raises(WorkflowError, match='REJECTION_CONFLICT'):
                await reject_quality(business, task.task_id, **{**request, 'criterion': 'changed'})
            with pytest.raises(WorkflowError, match='EVIDENCE_NOT_FOUND'):
                await reject_quality(business, task.task_id, **{**request, 'request_id': 'other', 'evidence_seqs': [900]})
        answer = dict(decision='needs_input' if mode == 'missing_material' else 'repairable',
                      reason='Need the expected format', expected_behavior='Required format',
                      evidence_seqs=[900 if mode == 'invalid_citation' else seq])
        policies = RuntimePolicies(model_factory=lambda _: InspectorResponse(response=json.dumps(answer)))
        async with open_inspector(source, audit, policies=policies) as inspector:
            left, right = await asyncio.gather(inspector.consume(), inspector.consume())
            inspection_id, = left + right
        ledger = InspectionReader(audit)
        row, = await ledger.investigations(task.task_id)
        assert row['investigation_id'] == inspection_id
        assert await ledger.investigations('unknown') == []
        if mode == 'invalid_citation':
            assert row['status'] == 'failed' and row['conclusion'] is None and row['failure']['node_key'] == 'inspect'
        else:
            assert row['status'] == 'succeeded' and row['conclusion']['decision'] == 'needs_input'
        events = (await ledger.events(inspection_id, view='program')).events
        prompt = next(item.payload for item in events if item.kind == 'step.context')
        assert prompt['tools'] == []
        assert 'private business text' not in str(prompt) and 'private-value' not in str(prompt)
        async with open_inspector(source, audit, policies=policies) as inspector:
            assert await inspector.consume() == []
        with pytest.raises(ValueError, match='separate'):
            async with open_inspector(source, source):
                pytest.fail('accepted source as an inspection database')
    asyncio.run(run())


def test_plain_failed_node_uses_only_its_attributed_task_failure(tmp_path):
    async def run():
        source = tmp_path / 'source'
        async with open_runtime([], source) as host:
            task = RunContext('plain-task')
            await host.lifecycle.accept(task, 'mixed', metadata={'snapshot_id': 'plain-v1'})
            await host.lifecycle.start_task(task)
            for key in ('origin', 'peer'):
                node = RunContext(task.task_id, key, key)
                await host.lifecycle.start_node(node, [], False)
                await host.lifecycle.end_node(node, 'failed')
            policies = RuntimePolicies(model_factory=lambda _: SampleModel())
            async with open_inspector(source, tmp_path / 'audit', policies=policies) as inspector:
                assert await inspector.consume() == []
                assert await inspector.consume() == []
                await host.lifecycle.end_task(task, 'failed', failure={
                    'node_run_id': 'origin', 'code': 'NODE_FAILED', 'stage': 'program', 'private': 'hidden',
                })
                assert len(await inspector.consume()) == 2
                assert await inspector.consume() == []
        (first, second), _ = await InspectionReader(source).cases_after(0)
        assert [item['kind'] for item in first[1]['evidence']] == ['node.failed', 'task.failed']
        assert first[1]['evidence'][-1]['stage'] == 'program' and 'hidden' not in str(first)
        assert [item['kind'] for item in second[1]['evidence']] == ['node.failed']
    asyncio.run(run())


class InspectCase(SampleModel):
    inspect: Callable

    def _generate(self, messages, **kwargs):
        answer = self.inspect(messages)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=json.dumps(answer)))])


async def successful_sample(source):
    async with open_runtime([echo_definition()], source,
                            policies=RuntimePolicies(model_factory=lambda _: SampleModel())) as runtime:
        task = await runtime.submit('echo', {'text': 'sample'}, admission_metadata={'snapshot_id': 'v1'})
        assert (await runtime.wait(task.task_id)).status == 'succeeded'
        terminal = (await runtime.events(task.task_id, view='program')).events[-1]
        return task.task_id, terminal.seq


@pytest.mark.parametrize('historical', [False, True], ids=['new-rejection', 'replayed-legacy-rejection'])
def test_structured_credentials_projected_in_rejection_model_request_and_conclusion(tmp_path, historical):
    source, audit = tmp_path / 'source', tmp_path / 'audit'
    secrets = ('private-criterion', 'private-observation', 'private-reason', 'private-expectation')

    def encoded(text):
        return json.dumps(json.dumps({'token': {'nested': [text]}, 'marker': 'keep'}))

    def embedded(text):
        return 'before ' + json.dumps({'password': [text, 'other'], 'marker': 'keep'}) + ' after'

    delivered = []

    def inspect(messages):
        case = json.loads(messages[-1].content)
        delivered.append(case)
        return dict(decision='repairable', reason=embedded(secrets[2]), expected_behavior=encoded(secrets[3]),
                    evidence_seqs=[case['trigger']['seq']])

    async def run():
        task_id, terminal = await successful_sample(source)
        async with open_runtime([], source) as runtime:
            request = dict(request_id='review', origin='human', criterion=encoded(secrets[0]),
                           observation=embedded(secrets[1]), evidence_seqs=[terminal])
            if historical:
                await runtime.journal.emit(RunContext(task_id), Event('quality.rejected', request, layer='quality'))
            else:
                seq = await reject_quality(runtime, task_id, **request)
                event, = (await runtime.events(task_id, view='program', after_seq=seq - 1)).events
                assert all(secret not in repr(event.payload) for secret in secrets)
                assert 'keep' in event.payload['criterion'] and '[REDACTED]' in event.payload['observation']
        policies = RuntimePolicies(model_factory=lambda _: InspectCase(inspect=inspect))
        async with open_inspector(source, audit, policies=policies) as worker:
            investigation, = await worker.consume()
        case, = delivered
        assert all(secret not in repr(case) for secret in secrets)
        fact, = [item for item in case['evidence'] if item['kind'] == 'quality.rejected']
        assert 'keep' in fact['observation'] and '[REDACTED]' in fact['criterion']
        reader = InspectionReader(audit)
        row, = await reader.investigations(task_id)
        assert row['investigation_id'] == investigation and row['status'] == 'succeeded'
        conclusion = row['conclusion']
        assert 'keep' in conclusion['reason'] and '[REDACTED]' in conclusion['expected_behavior']
        assert all(secret not in repr(conclusion) for secret in secrets)
        assert (await reader.get(investigation)).nodes[0].output == conclusion
        events = (await reader.events(investigation, view='program')).events
        output, = [event for event in events if event.kind == 'model.output']
        saved = json.loads(output.payload['message']['data']['content'])
        assert '[REDACTED]' in saved['reason'] and 'keep' in saved['expected_behavior']
        assert all(secret not in repr(events) for secret in secrets)
    asyncio.run(run())


def test_output_failure_waits_for_its_attributed_terminal_event(tmp_path, monkeypatch):
    source, audit = tmp_path / 'source', tmp_path / 'audit'
    waiting, release = asyncio.Event(), asyncio.Event()
    delivered = []

    def fail_output(state):
        raise ValueError('private output')

    def inspect(messages):
        case = json.loads(messages[-1].content)
        delivered.append(case)
        return dict(decision='needs_input', reason='Supply the output schema.', expected_behavior='',
                    evidence_seqs=[case['trigger']['seq']])

    async def run():
        topic = echo_definition()
        topic = replace(topic, nodes=(replace(topic.nodes[0], output_adapter=fail_output),))
        async with open_runtime([topic], source,
                                policies=RuntimePolicies(model_factory=lambda _: SampleModel())) as runtime:
            finish = runtime.lifecycle.end_task

            async def delay_task_failure(*args, **kwargs):
                waiting.set()
                await asyncio.wait_for(release.wait(), 10)
                return await finish(*args, **kwargs)

            monkeypatch.setattr(runtime.lifecycle, 'end_task', delay_task_failure)
            task = await runtime.submit('echo', {'text': 'valid'}, admission_metadata={'snapshot_id': 'v1'})
            policies = RuntimePolicies(model_factory=lambda _: InspectCase(inspect=inspect))
            async with open_inspector(source, audit, policies=policies) as worker:
                try:
                    await asyncio.wait_for(waiting.wait(), 10)
                    before = (await runtime.events(task.task_id, view='program')).events
                    assert 'node.failed' in {event.kind for event in before}
                    assert [event.payload['failure_locator'] for event in before if event.kind == 'node.diagnostic'] == [None]
                    assert await worker.consume() == []
                finally:
                    release.set()
                record = await runtime.wait(task.task_id)
                assert record.failure['stage'] == 'output' and record.failure['reason'] == 'ValueError'
                investigation, = await worker.consume()
                assert await worker.consume() == []
        case, = delivered
        failure, = [fact for fact in case['evidence'] if fact['kind'] == 'task.failed']
        assert failure['node_run_id'] == case['trigger']['node_run_id'] == record.failure['node_run_id']
        assert (failure['code'], failure['stage'], failure['reason']) == ('NODE_FAILED', 'output', 'ValueError')
        assert (await InspectionReader(audit).get(investigation)).status == 'succeeded'
    asyncio.run(run())


@pytest.mark.parametrize('change', ['tool', 'defaults', 'skill'])
def test_open_consumer_pins_the_validated_configuration(tmp_path, change):
    source, audit = tmp_path / 'source', tmp_path / 'audit'
    config = tmp_path / 'inspector-config'
    shutil.copytree(DEFAULT_CONFIG_DIR / 'inspection', config)
    folder = config / 'agents' / 'inspector'
    (folder / 'SOUL.md').write_text('verified prompt', encoding='utf-8')
    delivered = []

    def inspect(messages):
        delivered.append(messages[0].content)
        case = json.loads(messages[-1].content)
        return dict(decision='needs_input', reason='Request another artifact.', expected_behavior='',
                    evidence_seqs=[case['trigger']['seq']])

    async def run():
        task_id, terminal = await successful_sample(source)
        policies = RuntimePolicies(config_dir=config, model_factory=lambda _: InspectCase(inspect=inspect))
        async with open_inspector(source, audit, policies=policies) as worker:
            agent = folder / 'config.toml'
            if change == 'tool':
                with agent.open('a', encoding='utf-8') as out:
                    out.write('\n[tools]\nwrite="tools.filesystem:write"\n')
            elif change == 'defaults':
                (config / 'defaults.toml').write_text('[[middleware]]\nref="invalid:NewMiddleware"\n', encoding='utf-8')
            else:
                (folder / 'new-skill.md').write_text('new skill', encoding='utf-8')
                agent.write_text('skills=["new-skill.md"]\n' + agent.read_text(encoding='utf-8'), encoding='utf-8')
            (folder / 'SOUL.md').write_text('changed after validation', encoding='utf-8')
            async with open_runtime([], source) as runtime:
                await reject_quality(runtime, task_id, request_id='after-change', origin='validator',
                                     criterion='Complete output', observation='Incomplete.', evidence_seqs=[terminal])
            investigation, = await worker.consume()
        assert delivered == ['verified prompt']
        reader = InspectionReader(audit)
        assert (await reader.get(investigation)).status == 'succeeded'
        events = (await reader.events(investigation, view='program')).events
        assert [event.payload['tools'] for event in events if event.kind == 'step.context'] == [[]]
        with pytest.raises(ValueError, match='only its model and prompt'):
            async with open_inspector(source, audit, policies=policies):
                pytest.fail('restart admitted a configuration with additional capabilities')
    asyncio.run(run())


@pytest.mark.parametrize('historical', [False, True], ids=['new-tool-failure', 'replayed-legacy-diagnostic'])
def test_tool_failure_public_facts_reach_the_actual_inspector(tmp_path, monkeypatch, historical):
    source, audit = tmp_path / 'source', tmp_path / 'audit'
    baseline = '{"revision":1,"revision":2}' if historical else 'sample-v1'
    secret = 'diagnostic-canary'
    detail = 'visible failure from carrier ' + json.dumps({'token': ['first', secret], 'marker': 'public'})
    delivered = []

    def shipping_fee(subtotal_yuan: int) -> str:
        """Look up a sample shipping rate."""
        raise RuntimeError(detail)

    class CallShipping(SampleModel):
        def _generate(self, messages, **kwargs):
            call = dict(name='shipping_fee', id='sample-call', args={'subtotal_yuan': 100})
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content='', tool_calls=[call]))])

    def inspect(messages):
        case = json.loads(messages[-1].content)
        delivered.append(case)
        fact, = [item for item in case['evidence'] if item['kind'] == 'node.diagnostic']
        return dict(decision='needs_input', reason=fact['failure_locator']['human_reason'],
                    expected_behavior='', evidence_seqs=[fact['seq']])

    async def run():
        if historical:
            # Preserve the partial masking produced by the legacy diagnostic writer.
            old_reason = 'visible failure from carrier: ' + EvidenceRedactor(()).text(detail)
            assert secret in old_reason
            task, node = RunContext('source-task'), RunContext('source-task', 'source-node', 'reply')
            async with open_runtime([], source) as runtime:
                await runtime.lifecycle.accept(task, 'echo', metadata={'snapshot_id': baseline})
                await runtime.lifecycle.start_task(task)
                await runtime.lifecycle.start_node(node, [], False)
                diag = await runtime.journal.emit(node, Event('node.diagnostic',
                    {'failure_locator': {'unit': 'tools', 'human_reason': old_reason, 'raw_context': 'private-context'}}))
                await runtime.lifecycle.end_node(node, 'failed')
                await runtime.lifecycle.end_task(task, 'failed', failure={'code': 'NODE_FAILED', 'node_run_id': node.node_run_id})
            task_id, run_id = task.task_id, node.node_run_id
        else:
            monkeypatch.setattr('tools.shipping.shipping_fee', shipping_fee)
            async with open_runtime([echo_definition()], source,
                                    policies=RuntimePolicies(model_factory=lambda _: CallShipping())) as runtime:
                handle = await runtime.submit('echo', {'text': 'shipping'}, admission_metadata={'snapshot_id': baseline})
                task_id = handle.task_id
                record = await runtime.wait(task_id)
                assert record.status == 'failed' and record.failure['reason'] == 'tool_error'
                run_id = record.nodes[0].node_run_id
                events = (await runtime.events(task_id, view='program')).events
                diagnosis, = [item for item in events if item.kind == 'node.diagnostic']
                error, = [item for item in events if item.kind == 'tool.error']
                assert secret not in repr((diagnosis.payload, error.payload))
                diag = diagnosis.seq
        policies = RuntimePolicies(model_factory=lambda _: InspectCase(inspect=inspect))
        async with open_inspector(source, audit, policies=policies) as worker:
            investigation, = await worker.consume()
        case, = delivered
        assert secret not in repr(case) and 'private-context' not in repr(case) and 'visible failure' in repr(case)
        assert case['trigger']['task_id'] == task_id and case['trigger']['node_run_id'] == run_id
        assert case['trigger']['snapshot_id'] == baseline
        fact, = [item for item in case['evidence'] if item['seq'] == diag]
        assert fact['node_run_id'] == run_id and fact['failure_locator']['unit'] == 'tools'
        reader = InspectionReader(audit)
        row, = await reader.investigations(task_id)
        assert row['investigation_id'] == investigation and row['status'] == 'succeeded'
        assert row['conclusion']['evidence_seqs'] == [diag]
        assert row['trigger'] == row['conclusion']['trigger'] == case['trigger']
        events = (await reader.events(investigation, view='program')).events
        assert secret not in repr((row, events))
    asyncio.run(run())
