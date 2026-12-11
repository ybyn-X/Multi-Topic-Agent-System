"""Durable submission, background execution and a draining async host lifetime."""
import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from threading import RLock
from uuid import uuid4

from langgraph.errors import GraphRecursionError
from agent_factory.work import StepLimitError

from .agent_binding import AgentExecutionFailure, invoke_agent, load_node_definitions, needs_workspace
from .bindings import BindingError, ProgramOutputError, declared_output
from .compiler import GraphContext, compile_workflow
from .contracts import StoreUnavailable, TaskHandle, TaskRecord, WorkflowError, public_exception_reason
from .definition import ProgramNode, RuntimePolicies, WorkflowDefinition, encode_json, prepare_inputs
from .dispatch import CPUDispatch, DispatchFailure, DispatchStoreUnavailable, IODispatch, RuntimeLimits
from .evaluation import evaluate_terminal, recover_evaluations
from .evidence import EvidenceRedactor
from .host import open_host_store
from .journal import Event, Journal, RunContext
from .lifecycle import Lifecycle, TerminalAlreadyFixed
from .protection import ExecutionGuard, ProtectionFailure, deadline_after, time_limit
from .sqlite_store import WorkflowReader
from .work import ProgramDependencyCancelled, invoke_program


class NodeFailure(Exception):
    def __init__(self, context, code='NODE_FAILED', **details):
        self.failure = {'code': code, 'node_run_id': context.node_run_id, 'node_key': context.node_key, **details}
        super().__init__(code)


class WorkflowRuntime(WorkflowReader):
    def __init__(self, definitions, data_dir, store, epoch, policies, limits):
        super().__init__(data_dir)
        self.policies = policies
        self.journal = Journal(store)
        self.lifecycle = Lifecycle(self.journal, epoch)
        self._topics_lock = RLock()
        self._closed = False
        self._topics = {}
        self.sync_topics(definitions)
        self._pending: dict[str, asyncio.Task] = {}
        self._controls = {}
        self._cancellations: dict[str, tuple[asyncio.Task, asyncio.Event]] = {}
        self._uncommitted: dict[str, str | None] = {}
        self._admissions: set[asyncio.Task] = set()
        self._atomic_work: set[asyncio.Task] = set()
        self.cpu = CPUDispatch(limits, self.journal) if limits is not None else None
        self.io = IODispatch(limits, self.journal) if limits is not None else None

    def sync_topics(self, definitions: Iterable[WorkflowDefinition], *, config_dir: Path | None = None,
                    before_publish: Callable[[], None] | None = None):
        """Validate then replace registrations; existing admissions keep their captured version.

        config_dir optionally pins these registrations to a caller-owned config snapshot.
        The caller must retain its files until all admitted tasks have drained.
        before_publish is a synchronous commit step after all validations and before
        admissions see the new registrations. Raising retains the old registrations.
        """
        policies = self.policies if config_dir is None else replace(self.policies, config_dir=Path(config_dir))
        topics = {}
        for definition in definitions:
            if definition.topic in topics:
                raise ValueError(f'duplicate topic: {definition.topic}')
            graph = compile_workflow(definition)
            load_node_definitions(definition, policies)
            topics[definition.topic] = definition, graph, policies
        with self._topics_lock:
            if self._closed:
                raise WorkflowError('RUNTIME_CLOSED')
            if before_publish is not None:
                before_publish()
            self._topics = topics

    @property
    def topics(self) -> tuple[str, ...]:
        with self._topics_lock:
            return tuple(sorted(self._topics))

    def topic_definition(self, topic: str) -> WorkflowDefinition:
        with self._topics_lock:
            if self._closed:
                raise WorkflowError('RUNTIME_CLOSED')
            entry = self._topics.get(topic)
        if entry is None:
            raise WorkflowError('UNKNOWN_TOPIC')
        return entry[0]

    def resource_snapshot(self) -> dict[str, dict[str, int] | None]:
        return {
            'io': self.io.snapshot() if self.io is not None else None,
            'cpu': self.cpu.snapshot() if self.cpu is not None else None,
        }

    async def submit(self, topic: str, inputs: dict, *, workspace_root: Path | str | None = None,
                     admission_metadata: dict | None = None) -> TaskHandle:
        with self._topics_lock:
            if self._closed:
                raise WorkflowError('RUNTIME_CLOSED')
            if topic not in self._topics:
                raise WorkflowError('UNKNOWN_TOPIC')
            definition, graph, policies = self._topics[topic]
        inputs = prepare_inputs(definition, inputs)
        # Copy and redact caller metadata before the first await. It is evidence,
        # never a workflow input, and commits atomically with task acceptance.
        try:
            if admission_metadata is not None and type(admission_metadata) is not dict:
                raise ValueError
            metadata = json.loads(encode_json(admission_metadata if admission_metadata is not None else {}))
            metadata = EvidenceRedactor(policies.sensitive_values).value(metadata)
        except (ValueError, TypeError, RecursionError) as exc:
            raise WorkflowError('INVALID_ADMISSION_METADATA') from exc
        agents = load_node_definitions(definition, policies)
        required = definition.requires_workspace or any(needs_workspace(agent) for agent in agents.values())
        workspace = None
        try:
            if workspace_root is not None:
                if workspace_root == '':
                    raise ValueError
                workspace = Path(workspace_root).resolve(strict=True)
            if (required and workspace is None) or (workspace is not None and not workspace.is_dir()):
                raise ValueError
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            raise WorkflowError('INVALID_WORKSPACE') from exc

        async def admit():
            ctx = RunContext(uuid4().hex)
            guard = ExecutionGuard(policies.max_tokens)
            self._controls[ctx.task_id] = guard, definition
            try:
                await self.lifecycle.accept(ctx, topic, evaluate=definition.evaluator is not None, metadata=metadata)
            except BaseException:
                self._controls.pop(ctx.task_id, None)
                raise
            deadline = deadline_after(policies.task_timeout_seconds)
            job = asyncio.create_task(self._execute(ctx, definition, graph, agents, inputs, workspace,
                                                   policies, guard, deadline))
            self._pending[ctx.task_id] = job
            job.add_done_callback(lambda completed: self._finished(ctx.task_id, completed))
            return TaskHandle(ctx.task_id, topic)

        # Cancellation of the submitter must not strand a committed acceptance.
        admission = asyncio.create_task(admit())
        self._admissions.add(admission)
        admission.add_done_callback(self._admissions.discard)
        return await asyncio.shield(admission)

    def _finished(self, task_id, job):
        self._pending.pop(task_id)
        self._controls.pop(task_id, None)
        if job.cancelled():
            return
        error = job.exception()
        if error is not None:
            self._uncommitted[task_id] = error.work_id if isinstance(error, DispatchStoreUnavailable) else None

    async def cancel(self, task_id: str) -> TaskRecord:
        record = await self.get(task_id)
        if record.status not in ('accepted', 'running'):
            return record
        if task_id not in self._cancellations:
            committed = asyncio.Event()
            job = asyncio.create_task(self._cancel(task_id, committed))
            self._cancellations[task_id] = job, committed
            job.add_done_callback(lambda done: self._cancel_finished(task_id, done, committed))
        job, committed = self._cancellations[task_id]
        await committed.wait()
        if job.done():
            job.result()
        return await self.get(task_id)

    def _cancel_finished(self, task_id, job, committed):
        self._cancellations.pop(task_id, None)
        if not job.cancelled():
            error = job.exception()
            if committed.is_set() and error is not None:
                self._uncommitted[task_id] = None  # Preserve a failed evaluation write for wait().
        committed.set()

    async def _cancel(self, task_id, committed):
        control = self._controls.get(task_id)
        ctx = RunContext(task_id)
        won = await self.lifecycle.end_task(ctx, 'cancelled')
        if won:
            if control is not None:
                control[0].stop()
            job = self._pending.get(task_id)
            if job is not None and not job.done():
                job.cancel()
            committed.set()  # wait() and close() also drain cleanup and optional evaluation.
            if job is not None:
                await asyncio.gather(job, return_exceptions=True)
            if control is not None:
                await self._evaluate(ctx, control[1])

    async def _execute(self, ctx, definition, graph, agents, inputs, workspace, policies, guard, deadline):
        async def run_node(spec, prepare_input, parents, is_join):
            node = RunContext(ctx.task_id, uuid4().hex, spec.node_key)
            try:
                return await execute_node(node, spec, prepare_input, parents, is_join)
            except asyncio.CancelledError:
                # Let the graph owner commit cleanup outside the cancelled branch, before task finalization.
                cancelled_nodes.push_async_callback(self.lifecycle.end_node, node, 'failed')
                raise

        async def execute_node(node, spec, prepare_input, parents, is_join):
            await self.lifecycle.start_node(node, parents, is_join)
            node_deadline = deadline_after(policies.node_timeout_seconds)
            try:
                async with time_limit(node_deadline, 'NODE_TIMEOUT') as node_timer:
                    guard.check()
                    stage = 'input'
                    bound = prepare_input()
                    if isinstance(spec, ProgramNode):
                        stage = 'program'
                        output = await invoke_program(spec, definition.programs[spec.program_name], bound, node,
                                                      self.io, self.cpu, guard, self._atomic_work, deadline, node_deadline)
                    else:
                        stage = 'agent'
                        state = await invoke_agent(agents[spec.node_key], bound, node, self.journal, policies,
                                                   workspace, self.io, self.cpu, guard, self._atomic_work,
                                                   deadline=deadline, node_deadline=node_deadline,
                                                   task_timer=task_timer, node_timer=node_timer)
                        guard.check()
                        stage = 'output'
                        output = declared_output(spec, state)
                        encode_json(output)
                    guard.check()
            except StoreUnavailable:
                raise
            except Exception as exc:
                await self.lifecycle.end_node(node, 'failed')
                if isinstance(exc, (GraphRecursionError, StepLimitError)):
                    raise NodeFailure(node, 'RECURSION_LIMIT_EXCEEDED') from exc
                if isinstance(exc, ProtectionFailure):
                    raise NodeFailure(node, exc.code) from exc
                if isinstance(exc, DispatchFailure):
                    raise NodeFailure(node, exc.code, **exc.details) from exc
                if isinstance(exc, BindingError):
                    raise NodeFailure(node, 'BINDING_ERROR', input_name=exc.binding.name,
                                      source_node=exc.binding.source_node, field=exc.binding.field) from exc
                if isinstance(exc, AgentExecutionFailure):
                    raise NodeFailure(node, stage='agent', reason=exc.reason) from exc
                if isinstance(exc, ProgramDependencyCancelled):
                    raise NodeFailure(node, 'PROGRAM_FAILED', stage='program', reason='dependency_cancelled') from exc
                if isinstance(exc, ProgramOutputError):
                    raise NodeFailure(node, 'PROGRAM_FAILED', stage='output', reason=public_exception_reason(exc.reason)) from exc
                code = 'PROGRAM_FAILED' if isinstance(spec, ProgramNode) else 'NODE_FAILED'
                raise NodeFailure(node, code, stage=stage, reason=public_exception_reason(exc)) from exc
            await self.lifecycle.end_node(node, 'succeeded', output)
            return node.node_run_id, output

        redactor = EvidenceRedactor(self.policies.sensitive_values)

        async def record_edge(run_id, edge, decision):
            await self.journal.emit(RunContext(ctx.task_id, run_id, edge.source), Event('workflow.edge', {
                'source': edge.source, 'target': edge.target, 'selected': decision.selected,
                'basis': redactor.text(decision.basis)[:256],
            }))

        async def record_edge_error(run_id, edge, reason_code):
            await self.journal.emit(RunContext(ctx.task_id, run_id, edge.source), Event('workflow.edge_error', {
                'source': edge.source, 'target': edge.target, 'reason_code': reason_code,
            }))

        try:
            await self.lifecycle.start_task(ctx)
            async with time_limit(deadline, 'TASK_TIMEOUT') as task_timer:
                async with AsyncExitStack() as cancelled_nodes:
                    context = GraphContext(run_node, record_edge, record_edge_error)
                    config = {'recursion_limit': policies.recursion_limit} if policies.recursion_limit else None
                    state = await graph.ainvoke({'inputs': inputs}, config=config, context=context)
                guard.check()
                result = definition.final_output({key: node.output for key, node in state['completed'].items()})
                encode_json(result)
        except TerminalAlreadyFixed:
            return  # The cancel transaction won before this task or node could start.
        except StoreUnavailable:
            raise
        except NodeFailure as exc:
            await self._finish_task(ctx, definition, 'failed', failure=exc.failure)
        except ProtectionFailure as exc:
            await self._finish_task(ctx, definition, 'failed', failure={'code': exc.code})
        except (GraphRecursionError, StepLimitError):
            await self._finish_task(ctx, definition, 'failed', failure={'code': 'RECURSION_LIMIT_EXCEEDED'})
        except Exception:
            await self._finish_task(ctx, definition, 'failed', failure={'code': 'WORKFLOW_FAILED'})
        else:
            await self._finish_task(ctx, definition, 'succeeded', result=result)

    async def _finish_task(self, ctx, definition, status, *, result=None, failure=None):
        won = await self.lifecycle.end_task(ctx, status, result=result, failure=failure)
        if won:
            await self._evaluate(ctx, definition)

    async def _evaluate(self, ctx, definition):
        if definition.evaluator is not None:
            await evaluate_terminal(definition.evaluator, await self.get(ctx.task_id), self.journal,
                                    EvidenceRedactor(self.policies.sensitive_values))

    async def wait(self, task_id: str) -> TaskRecord:
        job = self._pending.get(task_id)
        if job is not None:
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() or not job.cancelled():
                    raise  # Cancellation of the waiter never cancels the execution.
            except DispatchStoreUnavailable as exc:
                self.io.write_error_reported(exc.work_id)
                self.cpu.write_error_reported(exc.work_id)
                raise
        cancellation = self._cancellations.get(task_id)
        if cancellation is not None:
            await asyncio.shield(cancellation[0])
        if task_id in self._uncommitted:
            work_id = self._uncommitted[task_id]
            if work_id is not None:
                self.io.write_error_reported(work_id)
                self.cpu.write_error_reported(work_id)
            raise StoreUnavailable()
        return await self.get(task_id)

    async def close(self):
        with self._topics_lock:
            self._closed = True
        await asyncio.gather(*self._admissions, return_exceptions=True)
        await asyncio.gather(*self._pending.values(), return_exceptions=True)
        await asyncio.gather(*(job for job, _ in self._cancellations.values()), return_exceptions=True)
        while self._atomic_work:
            await asyncio.wait(tuple(self._atomic_work))
        if self.io is not None:
            try:
                await self.io.close()
            finally:
                await self.cpu.close()


@asynccontextmanager
async def open_runtime(
    definitions: Iterable[WorkflowDefinition], data_dir: Path | str, limits: RuntimeLimits | None = None,
    policies: RuntimePolicies | None = None,
) -> AsyncIterator[WorkflowRuntime]:
    if limits is not None and not isinstance(limits, RuntimeLimits):
        raise ValueError('limits must be RuntimeLimits')
    async with open_host_store(Path(data_dir), recover_evaluations=recover_evaluations) as (store, epoch):
        runtime = WorkflowRuntime(definitions, data_dir, store, epoch, policies or RuntimePolicies(), limits)
        try:
            yield runtime
        finally:
            await runtime.close()
