"""Schedule pure WorkSpec descriptors through separate, bounded execution drivers."""
import asyncio
from inspect import iscoroutinefunction
from time import perf_counter_ns

from .bindings import snapshot_program_output
from .cpu_tools import CPUKernelTool
from .protection import ProtectionFailure, time_limit


def track_background(task, pending):
    """Retain real worker lifetimes across cancellation of their callers."""
    if task in pending:
        return
    pending.add(task)

    def settled(done):
        pending.discard(done)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(settled)


class ProgramDependencyCancelled(Exception):
    """A program awaited a cancelled dependency while its invocation was live."""


async def invoke_program(spec, program, arguments, context, io, cpu, guard, pending, deadline, node_deadline):
    """Run a registered program on the same FIFO lanes used by Agent work."""
    loop = asyncio.get_running_loop()
    expires, code = min(((t, code) for t, code in ((deadline, 'TASK_TIMEOUT'),
                                                    (node_deadline, 'NODE_TIMEOUT')) if t is not None),
                        default=(None, None))

    def check():
        guard.check()
        if expires is not None and loop.time() >= expires:
            raise ProtectionFailure(code)

    if isinstance(program, CPUKernelTool):
        if cpu is None:
            raise ValueError('CPU programs require RuntimeLimits')

        async def before_submit():
            check()

        value = await cpu.run(context, None, program, arguments, stage='program', on_start=before_submit)
        # The CPU worker already serialized its result across the process boundary.
        return snapshot_program_output(spec, value)

    blocking = not (iscoroutinefunction(program) or iscoroutinefunction(getattr(program, '__call__', None)))

    def run_sync():
        check()
        return snapshot_program_output(spec, program(**arguments))

    async def run_async():
        check()
        try:
            value = await program(**arguments)
        except asyncio.CancelledError as error:
            if asyncio.current_task().cancelling():
                raise
            raise ProgramDependencyCancelled from error
        return snapshot_program_output(spec, value)

    if io is not None:
        return await io.run(context, 'program', run_sync if blocking else run_async, blocking=blocking)
    if not blocking:
        return await run_async()
    worker = asyncio.create_task(asyncio.to_thread(run_sync))
    track_background(worker, pending)
    return await asyncio.shield(worker)


class WorkScheduler:
    """The descriptor is transport data; model/tool objects stay in WorkExecutor."""

    def __init__(self, context, evidence, io=None, cpu=None, guard=None, pending=None,
                 deadline=None, node_deadline=None, *, task_timer=None, node_timer=None):
        self.context = context
        self.evidence = evidence
        self.io = io
        self.cpu = cpu
        self.guard = guard
        self.pending = pending if pending is not None else set()
        self._loop = asyncio.get_running_loop()
        self.deadline = deadline
        self.node_deadline = node_deadline
        self.timers = ((task_timer, 'TASK_TIMEOUT'), (node_timer, 'NODE_TIMEOUT'))

    def _host(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result()

    def track_background(self, task):
        """Keep real synchronous wrapper/driver work alive until host shutdown drains it."""
        track_background(task, self.pending)

    async def run(self, spec, executor):
        # The transport carries the remaining shared budget, never a reset node budget.
        now = self._loop.time()
        candidates = [(value, code) for value, code in ((self.deadline, 'TASK_TIMEOUT'),
                                                       (self.node_deadline, 'NODE_TIMEOUT')) if value is not None]
        if spec.get('timeout_s') is not None:
            candidates.append((now + spec['timeout_s'], 'NODE_TIMEOUT'))
        work_deadline, deadline_code = min(candidates, default=(None, 'NODE_TIMEOUT'))
        spec['timeout_s'] = max(0.0, work_deadline - now) if work_deadline is not None else None
        # Validate the actual transport boundary, including NaN and non-JSON objects.
        from .definition import encode_json
        encode_json(spec)
        if spec['task_id'] != self.context.task_id or spec['node_run_id'] != self.context.node_run_id:
            raise ValueError('work descriptor belongs to a different node')
        def before_generate():
            if self.guard is not None:
                self.guard.check()
            for timer, code in self.timers:
                if timer is not None and timer.expired():
                    raise ProtectionFailure(code)
            if work_deadline is not None and self._loop.time() >= work_deadline:
                raise ProtectionFailure(deadline_code)

        executor.before_generate = before_generate
        measurement = {'queue_ns': 0, 'execution_ns': None}
        tool = executor.get_tool(spec['request']['name']) if spec['kind'] == 'tool' else None
        resource = 'cpu' if isinstance(tool, CPUKernelTool) else 'io'
        self.evidence.measured(spec, measurement, resource)
        call_ref = self.evidence.redactor.call_ref(spec['request'].get('call_id'))

        async def async_call():
            await self.evidence.start_work(spec)
            try:
                result = await executor.execute(spec)
            finally:
                await self.evidence.delivery(spec, executor.was_generated(spec['work_id']))
            await self.evidence.after_work(spec, result)
            return result

        def sync_call():
            self._host(self.evidence.start_work(spec))
            try:
                result = executor.execute_sync(spec)
            except Exception as error:
                self._host(self.evidence.failure(spec, error))
                raise
            finally:
                self._host(self.evidence.delivery(spec, executor.was_generated(spec['work_id'])))
            self._host(self.evidence.after_work(spec, result))
            return result

        async def cpu_result(value):
            result = executor.format_tool_result(spec, value)
            await self.evidence.after_work(spec, result)
            return result

        async def unlimited(blocking):
            async def execute():
                started = perf_counter_ns()
                try:
                    return await asyncio.to_thread(sync_call) if blocking else await async_call()
                finally:
                    measurement['execution_ns'] = perf_counter_ns() - started
            if not blocking:
                return await execute()
            # A cancelled waiter cannot stop a real thread. The host drains this set
            # before closing SQLite, so late usage and failure writes remain durable.
            task = asyncio.create_task(execute())
            self.track_background(task)
            return await asyncio.shield(task)

        try:
            async with time_limit(work_deadline, deadline_code):
                if isinstance(tool, CPUKernelTool):
                    if self.cpu is None:
                        raise RuntimeError('CPU tools require a workflow host with RuntimeLimits')
                    return await self.cpu.run(self.context, call_ref, tool, spec['request']['arguments'],
                                              guard=self.guard, work_id=spec['work_id'],
                                              step_index=spec['step_index'], measurement=measurement,
                                              on_result=cpu_result, on_start=lambda: self.evidence.start_work(spec))
                blocking = executor.is_blocking(spec)
                if self.io is None:
                    return await unlimited(blocking)
                return await self.io.run(self.context, spec['kind'], sync_call if blocking else async_call,
                                         blocking=blocking, call_ref=call_ref, work_id=spec['work_id'],
                                         step_index=spec['step_index'], measurement=measurement)
        except Exception as error:
            await self.evidence.failure(spec, error)
            raise
