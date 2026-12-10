"""Inspection findings belong to one committed source event and one Agent run."""
import asyncio
import json

import pytest

from examples.inspect_failures import SampleModel, demonstrate
from examples.single_node_workflow import echo_definition
from workflow_runtime import RuntimePolicies, WorkflowError, open_runtime
from workflow_runtime.inspection import open_inspector
from workflow_runtime.inspection_events import InspectionReader, reject_quality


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
    from workflow_runtime.journal import RunContext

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
