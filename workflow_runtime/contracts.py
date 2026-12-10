"""Values returned by the workflow submission and query APIs."""
from dataclasses import dataclass
from typing import Any

from agent_factory.work import ExecutionControlError


FAILURE_CATEGORIES = (
    'orchestration',
    'resource',
    'agent_runtime',
    'storage_host',
    'guardrail_eval',
)

FAILURE_CODE_CATEGORIES: dict[str, str] = {
    'BINDING_ERROR': 'orchestration',
    'WORKFLOW_FAILED': 'orchestration',
    'RESOURCE_BUSY': 'resource',
    'CPU_WORKER_LOST': 'resource',
    'CPU_UNAVAILABLE': 'resource',
    'NODE_FAILED': 'agent_runtime',
    'PROGRAM_FAILED': 'orchestration',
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

STATUS_FAILURE_CATEGORIES: dict[str, str] = {
    'interrupted': 'storage_host',
    'cancelled': 'guardrail_eval',
}

AGENT_FAILURE_REASONS = (
    'model_error',
    'assembly_error',
    'tool_error',
    'framework_error',
)


def public_exception_reason(error: BaseException | str) -> str:
    """Map a local exception or a remote category back onto the fixed public allowlist."""
    categories = (TimeoutError, OSError, ValueError, TypeError, LookupError, RuntimeError)
    for kind in categories:
        if isinstance(error, kind) or (type(error) is str and error == kind.__name__):
            return kind.__name__
    return 'UnhandledException'


def classify_failure(
    code: str | None = None,
    *,
    status: str | None = None,
    evaluation_status: str | None = None,
) -> str | None:
    """Map a known failure code or terminal status to one of the 5 attribution layers."""
    if code is not None and code in FAILURE_CODE_CATEGORIES:
        return FAILURE_CODE_CATEGORIES[code]
    if status is not None and status in STATUS_FAILURE_CATEGORIES:
        return STATUS_FAILURE_CATEGORIES[status]
    if evaluation_status == 'error':
        return 'guardrail_eval'
    if evaluation_status == 'interrupted':
        return 'storage_host'
    return None


class WorkflowError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class StoreUnavailable(WorkflowError, ExecutionControlError):
    """An uncommitted observation cannot be retried or converted into Agent feedback."""

    def __init__(self):
        super().__init__('STORE_UNAVAILABLE')


@dataclass(frozen=True)
class TaskHandle:
    task_id: str
    topic: str


@dataclass(frozen=True)
class NodeRecord:
    task_id: str
    node_run_id: str
    node_key: str
    parent_run_ids: list[str]
    status: str
    started_at: str
    ended_at: str | None
    output: dict | None


@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    topic: str
    status: str
    accepted_at: str
    started_at: str | None
    ended_at: str | None
    result: Any
    failure: dict | None
    evaluation_status: str
    evaluation_receipt: Any
    nodes: tuple[NodeRecord, ...]
    failure_category: str | None = None

    def __post_init__(self):
        if self.failure_category is None:
            code = self.failure.get('code') if isinstance(self.failure, dict) else None
            category = classify_failure(code, status=self.status)
            if category is not None:
                object.__setattr__(self, 'failure_category', category)


@dataclass(frozen=True)
class TaskActivity:
    task_id: str
    topic: str
    status: str
    accepted_at: str
    active_node_keys: tuple[str, ...]
    failure_code: str | None
    failure_category: str | None
    updated_at: str


@dataclass(frozen=True)
class TaskSummary:
    task_id: str
    topic: str
    status: str
    accepted_at: str
    started_at: str | None
    ended_at: str | None
    evaluation_status: str


@dataclass(frozen=True)
class TaskPage:
    tasks: tuple[TaskSummary, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class EventRecord:
    task_id: str
    seq: int
    node_run_id: str | None
    round_id: int | None
    work_id: str | None
    call_ref: str | None
    source: str
    layer: str
    program: bool
    model: bool
    kind: str
    at: str
    payload: dict


@dataclass(frozen=True)
class EventPage:
    events: tuple[EventRecord, ...]
    next_after_seq: int
