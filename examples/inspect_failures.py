"""Exercise the committed-event consumer and inspector workflow with an offline model."""
import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from examples.single_node_workflow import echo_definition
from workflow_runtime import RuntimePolicies, open_runtime
from workflow_runtime.inspection import open_inspector
from workflow_runtime.inspection_events import InspectionReader, reject_quality


class SampleModel(BaseChatModel):
    @property
    def _llm_type(self):
        return 'offline-inspection-sample'

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, **kwargs):
        text = messages[-1].content
        if text == 'temporary outage':
            raise TimeoutError('sample model timed out')
        if text.startswith('{'):
            case = json.loads(text)
            evidence = case['evidence']
            if case['trigger']['kind'] == 'node.failed':
                diagnosis = next(item for item in evidence if item['kind'] == 'node.diagnostic')
                assert '超时' in diagnosis['failure_locator']['human_reason']
                answer = dict(decision='transient', reason='Model timeout in the diagnostic.',
                              expected_behavior='', evidence_seqs=[diagnosis['seq']])
            else:
                rejection = next(item for item in evidence if item['kind'] == 'quality.rejected')
                answer = dict(decision='repairable', reason=rejection['observation'],
                              expected_behavior=rejection['criterion'], evidence_seqs=[rejection['seq']])
            text = json.dumps(answer)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])


async def demonstrate(directory):
    policies = RuntimePolicies(model_factory=lambda _: SampleModel())
    source, audit = directory / 'source', directory / 'inspections'
    reader = InspectionReader(audit)
    async with open_runtime([echo_definition()], source, policies=policies) as runtime:
        handles = await asyncio.gather(*(runtime.submit('echo', {'text': text},
                                           admission_metadata={'snapshot_id': 'demo-v1'})
                                         for text in ('temporary outage', 'lowercase')))
        failed, successful = await asyncio.gather(*(runtime.wait(handle.task_id) for handle in handles))
        async with open_inspector(source, audit, policies=policies) as worker:
            first, = await worker.consume()
        terminal = (await runtime.events(successful.task_id, view='program')).events[-1]
        rejection = dict(request_id='sample-review', origin='validator', criterion='Return uppercase text.',
                         observation='Result was lowercase.', evidence_seqs=[terminal.seq])
        seq = await reject_quality(runtime, successful.task_id, **rejection)
        assert await reject_quality(runtime, successful.task_id, **rejection) == seq
        async with open_inspector(source, audit, policies=policies) as worker:
            second, = await worker.consume()
            assert await worker.consume() == []
        assert failed.status == 'failed' and successful.status == 'succeeded'
        assert await runtime.get(failed.task_id) == failed
        assert await runtime.get(successful.task_id) == successful
    investigations = await reader.investigations()
    assert [row['investigation_id'] for row in investigations] == [first, second]
    assert [row['conclusion']['decision'] for row in investigations] == ['transient', 'repairable']
    for row in investigations:
        events = (await reader.events(row['investigation_id'], view='program')).events
        assert any(event.kind == 'step.delivery' and event.payload['generated'] for event in events)
        print(json.dumps(row, ensure_ascii=False))
    return investigations


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, help='empty or new directory to retain the sample evidence')
    args = parser.parse_args()
    if args.directory:
        if args.directory.exists() and any(args.directory.iterdir()):
            parser.error('use an empty or new sample directory')
        asyncio.run(demonstrate(args.directory))
    else:
        with TemporaryDirectory() as temporary:
            asyncio.run(demonstrate(Path(temporary)))
