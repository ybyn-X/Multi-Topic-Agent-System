"""Offline sample -> Agent -> acceptance. Run python -m examples.mixed_nodes."""
import asyncio
from dataclasses import replace
import json
from tempfile import TemporaryDirectory

from examples.single_node_workflow import GatedEchoModel, ModelGate
from workflow_runtime import (
    EdgeSpec, InputBinding, NodeSpec, ProgramNode, RuntimeLimits, RuntimePolicies, WorkflowDefinition, open_runtime,
)
from workflow_runtime.cpu_tools import cpu_tool


def read_sample(text: str) -> dict:
    sample = json.loads(text)['sample']
    if not isinstance(sample, str) or not sample.strip():
        raise ValueError('Expected nonempty sample text')
    return {'sample': sample.strip()}


def accept(answer: str) -> dict:
    return {'accepted': bool(answer.strip()), 'answer': answer}


def mixed_topic():
    read = ProgramNode('read', 'read_sample', (InputBinding('text', 'text'),), ('sample',))
    process = NodeSpec('process', 'shipping', lambda bound: {'messages': [('user', bound['sample'])]},
                       lambda state: {'answer': state['messages'][-1].content},
                       (InputBinding('sample', 'sample', 'read'),), ('answer',))
    check = ProgramNode('check', 'accept', (InputBinding('answer', 'answer', 'process'),), ('accepted', 'answer'))
    return WorkflowDefinition(
        'sample-check', {'text': str}, (read, process, check), lambda outputs: outputs['check'],
        edges=(EdgeSpec('read', 'process'), EdgeSpec('process', 'check')),
        programs={'read_sample': read_sample, 'accept': cpu_tool('examples.mixed_nodes:accept')},
    )


async def demo():
    gate = ModelGate()
    gate.release.set()
    policies = RuntimePolicies(model_factory=lambda name: GatedEchoModel(gate=gate))
    topic = mixed_topic()
    with TemporaryDirectory() as directory:
        async with open_runtime([topic], directory, RuntimeLimits(2, 2), policies) as runtime:
            inputs = {'text': json.dumps({'sample': ' amber '})}
            def uppercase(text):
                return {'sample': read_sample(text)['sample'].upper()}

            updated = replace(topic, programs={**topic.programs, 'read_sample': uppercase})
            for definition in (topic, updated):
                runtime.sync_topics([definition])
                handle = await runtime.submit(topic.topic, inputs)
                record = await runtime.wait(handle.task_id)
                assert record.status == 'succeeded', record.failure
                print({node.node_key: node.output for node in record.nodes})


if __name__ == '__main__':
    asyncio.run(demo())
