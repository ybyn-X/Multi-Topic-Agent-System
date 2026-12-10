"""Serialize static workflow topology and safe Agent capability summaries."""
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from typing import Any

from agent_factory import AgentFactory
from workflow_runtime import ProgramNode, WorkflowDefinition


SAFE_SUMMARY_FIELDS = ('model_ref', 'tools', 'deferred_tools', 'middleware', 'skills')


def safe_agent_summary(source: Mapping[str, Any] | Any) -> dict[str, Any]:
    """Extract only the safe, declarative Agent capability fields."""
    raw = asdict(source) if is_dataclass(source) else source
    return {
        'model_ref': str(raw['model_ref']),
        'tools': [str(item) for item in raw.get('tools', ())],
        'deferred_tools': [str(item) for item in raw.get('deferred_tools', ())],
        'middleware': [str(item) for item in raw.get('middleware', ())],
        'skills': [str(item) for item in raw.get('skills', ())],
    }


def describe_topic_graph(
    definition: WorkflowDefinition,
    *,
    revision: int,
    agent_summaries: Mapping[str, Mapping[str, Any]] | None = None,
    factory: AgentFactory | None = None,
) -> dict[str, Any]:
    """Return a JSON-serializable static DAG and node identity description.

    Never exposes Python callables, prompt contents, arbitrary metadata, or credentials.
    """
    summaries = agent_summaries or {}

    def resolve_summary(agent_name: str) -> dict[str, Any]:
        if agent_name in summaries:
            return safe_agent_summary(summaries[agent_name])
        if factory is not None:
            return safe_agent_summary(factory.describe(agent_name))
        raise KeyError(f'Unknown agent summary: {agent_name}')

    nodes = [
        {
            'node_key': node.node_key,
            **({'program_name': node.program_name} if isinstance(node, ProgramNode) else {
                'agent_name': node.agent_name, 'agent_summary': resolve_summary(node.agent_name),
            }),
            'input_bindings': [
                {
                    'name': binding.name,
                    'field': binding.field,
                    'source_node': binding.source_node,
                }
                for binding in (node.input_bindings or ())
            ],
            'output_fields': [str(field) for field in (node.output_fields or ())],
        }
        for node in definition.nodes
    ]
    edges = [
        {
            'source': edge.source,
            'target': edge.target,
            'conditional': edge.condition is not None,
        }
        for edge in definition.edges
    ]
    return {
        'topic': definition.topic,
        'revision': revision,
        'requires_workspace': bool(definition.requires_workspace),
        'input_fields': {str(name): field_type.__name__ for name, field_type in definition.input_fields.items()},
        'nodes': nodes,
        'edges': edges,
    }
