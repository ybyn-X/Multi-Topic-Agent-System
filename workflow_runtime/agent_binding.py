"""Node-local assembly; AgentFactory remains the sole component loader."""
import asyncio
from typing import Any

from langchain_core.messages import BaseMessage
from agent_factory.work import ExecutionControlError, StepLimitError

from agent_factory import AgentDefinition, AgentFactory
from agent_factory.configuration import load_definition
from agent_factory.factory import DEFAULT_CONFIG_DIR

from .contracts import StoreUnavailable
from .definition import RuntimePolicies, WorkflowDefinition
from .dispatch import DispatchFailure
from .evidence import EvidenceRedactor, NodeEvidence
from .work import WorkScheduler
from .protection import ProtectionFailure


class AgentExecutionFailure(Exception):
    """Sanitized failure origin within a node's agent stage."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def load_node_definitions(workflow: WorkflowDefinition, policies: RuntimePolicies) -> dict[str, AgentDefinition]:
    directory = policies.config_dir or DEFAULT_CONFIG_DIR
    return {node.node_key: load_definition(directory, node.agent_name) for node in workflow.nodes}


def needs_workspace(agent: AgentDefinition) -> bool:
    for spec in agent.tools.values():
        ref = spec if isinstance(spec, str) else spec['ref']
        if ref.partition(':')[0] in ('tools.filesystem', 'tools.shell'):
            return True
    return False


def _node_local_messages(inputs: dict[str, Any]) -> dict[str, Any]:
    # Adapters can reuse message templates; every invocation owns fresh objects.
    messages = inputs.get('messages')
    if isinstance(messages, BaseMessage):
        return {**inputs, 'messages': messages.model_copy()}
    if isinstance(messages, list):
        return {**inputs, 'messages': [m.model_copy() if isinstance(m, BaseMessage) else m for m in messages]}
    return inputs


async def invoke_agent(definition: AgentDefinition, inputs, context, journal, policies, workspace, io=None, cpu=None,
                       guard=None, pending=None, *, deadline=None, node_deadline=None, task_timer=None, node_timer=None):
    evidence = NodeEvidence(context, journal, EvidenceRedactor(policies.sensitive_values), guard)
    scheduler = WorkScheduler(context, evidence, io, cpu, guard, pending, deadline, node_deadline,
                              task_timer=task_timer, node_timer=node_timer)
    config = {'metadata': {'task_id': context.task_id, 'node_run_id': context.node_run_id,
                           'node_key': context.node_key}}
    if workspace is not None:
        config['configurable'] = {'workspace_root': str(workspace)}
    if policies.recursion_limit is not None:
        config['recursion_limit'] = policies.recursion_limit
    if policies.max_tokens is not None:
        config['token_budget'] = policies.max_tokens
    try:
        model = policies.model_factory(definition.name) if policies.model_factory else None
    except (StoreUnavailable, ExecutionControlError):
        raise
    except Exception as exc:
        await evidence.finish(exc, unit='model')
        raise AgentExecutionFailure('assembly_error') from exc
    try:
        agent = AgentFactory(scheduler=scheduler, observer=evidence).create_from_definition(definition, model_name=model)
    except (StoreUnavailable, ExecutionControlError):
        raise
    except Exception as exc:
        unit = getattr(exc, 'unit', None)
        if unit not in ('prompt', 'tools', 'middleware', 'model'):
            unit = 'middleware'
        await evidence.finish(exc, unit=unit)
        raise AgentExecutionFailure('assembly_error') from exc
    try:
        result = await agent.ainvoke(_node_local_messages(inputs), config=config)
    except asyncio.CancelledError as exc:
        reason = ProtectionFailure('TASK_CANCELLED')
        try:
            if guard is not None:
                guard.check()
        except (ProtectionFailure, StoreUnavailable) as stopped:
            reason = stopped
        else:
            expired = [(timer.when(), code) for timer, code in ((task_timer, 'TASK_TIMEOUT'),
                                                                 (node_timer, 'NODE_TIMEOUT'))
                       if timer is not None and timer.expired()]
            if expired:
                reason = ProtectionFailure(min(expired)[1])
        if isinstance(reason, StoreUnavailable):
            raise reason from exc
        await evidence.cancelled(reason, exc)
        raise
    except StoreUnavailable:
        raise
    except Exception as exc:
        locator = await evidence.finish(exc)
        if isinstance(exc, (ExecutionControlError, StepLimitError)):
            raise
        reason = {'model': 'model_error', 'tools': 'tool_error'}.get(locator['unit'], 'framework_error')
        raise AgentExecutionFailure(reason) from exc
    await evidence.finish()
    return result
