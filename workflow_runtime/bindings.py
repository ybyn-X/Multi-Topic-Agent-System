"""Check static references and construct one Agent input from selected JSON fields."""
from copy import deepcopy
import json

from .contracts import public_exception_reason
from .definition import InputBinding, NodeSpec, ProgramNode, WorkflowDefinition, WorkflowNode, encode_json


class BindingError(Exception):
    def __init__(self, binding: InputBinding):
        self.binding = binding
        super().__init__(binding.name)


def validate_bindings(definition: WorkflowDefinition, ancestors: dict[str, set[str]]):
    fields_by_node = {n.node_key: n.output_fields for n in definition.nodes}
    for node in definition.nodes:
        if len(definition.nodes) > 1 and (node.input_bindings is None or node.output_fields is None):
            raise ValueError(f'{node.node_key}: graphs require explicit input_bindings and output_fields')
        if node.output_fields is not None and len(set(node.output_fields)) != len(node.output_fields):
            raise ValueError(f'{node.node_key}: duplicate output field in {node.output_fields}')
        names = set()
        duplicates = set()
        for binding in node.input_bindings or ():
            if binding.source_node is None:
                fields = definition.input_fields
            elif binding.source_node in ancestors[node.node_key]:
                fields = fields_by_node[binding.source_node]
                if fields is None:
                    raise ValueError(f'{binding.source_node}: graph nodes require explicit output_fields')
            else:
                raise ValueError(f'{node.node_key}.{binding.name}: not an upstream node: {binding.source_node}')
            if binding.field not in fields:
                raise ValueError(f'{node.node_key}.{binding.name}: unknown field {binding.field!r} '
                                 f'on {binding.source_node or "task"}')
            if binding.name in names:
                duplicates.add(binding.name)
            names.add(binding.name)
        for name in duplicates:
            if not callable(node.merge_rules.get(name)):
                raise ValueError(f'{node.node_key}.{name}: duplicate input needs a merge rule')
        for name in node.merge_rules.keys() - duplicates:
            raise ValueError(f'{node.node_key}.{name}: merge rule without duplicate input')


def bind_inputs(node: WorkflowNode, inputs: dict, outputs: dict[str, dict]) -> dict:
    if node.input_bindings is None:  # Legacy single-node definition: task fields only.
        return node.input_adapter(deepcopy(inputs))
    groups = {}
    for binding in node.input_bindings:
        if binding.source_node is not None and binding.source_node not in outputs:
            continue  # This statically valid ancestor did not participate on this path.
        source = inputs if binding.source_node is None else outputs[binding.source_node]
        if binding.field not in source:
            raise BindingError(binding)
        groups.setdefault(binding.name, []).append(deepcopy(source[binding.field]))
    selected = {name: node.merge_rules[name](tuple(values)) if name in node.merge_rules else values[0]
                for name, values in groups.items()}
    return selected if isinstance(node, ProgramNode) else node.input_adapter(selected)


class ProgramOutputError(Exception):
    """Projection or JSON validation failed after the program returned."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def encode_program_output(fields: tuple[str, ...], state: dict) -> str:
    if not isinstance(state, dict):
        raise ValueError('program output must be a JSON object')
    return encode_json({key: state[key] for key in fields})


def snapshot_program_output(node: ProgramNode, state: dict) -> dict:
    try:
        return json.loads(encode_program_output(node.output_fields, state))
    except Exception as error:
        raise ProgramOutputError(public_exception_reason(error)) from error


def declared_output(node: NodeSpec, state: dict) -> dict:
    output = node.output_adapter(state)
    if not isinstance(output, dict):
        raise ValueError('node output must be a JSON object')
    if node.output_fields is None:
        return output
    return {key: output[key] for key in node.output_fields if key in output}
