"""Task-scoped execution gates and serialized, cross-thread token accounting."""
import asyncio
from contextlib import asynccontextmanager
from threading import Lock

from langchain.agents.middleware import AgentMiddleware
from langgraph.errors import GraphBubbleUp

from .contracts import StoreUnavailable, WorkflowError
from .journal import Event


class ProtectionFailure(WorkflowError, GraphBubbleUp):
    """Cross framework tool-error/retry handling without becoming model feedback."""


def deadline_after(seconds):
    return None if seconds is None else asyncio.get_running_loop().time() + seconds


@asynccontextmanager
async def time_limit(deadline, code):
    if deadline is None:
        yield
        return
    loop = asyncio.get_running_loop()
    timer = asyncio.timeout_at(deadline)
    if loop.time() >= deadline:
        raise ProtectionFailure(code)
    try:
        async with timer:
            yield
    except TimeoutError as exc:
        if timer.expired():
            raise ProtectionFailure(code) from exc
        raise  # A client may raise its own TimeoutError before our deadline.
    if loop.time() >= deadline:
        # A synchronous adapter or a client suppressing cancellation can return late.
        raise ProtectionFailure(code)


class ExecutionGuard:
    def __init__(self, max_tokens):
        self.max_tokens = max_tokens
        self._loop = asyncio.get_running_loop()
        self._usage_lock = asyncio.Lock()
        self._lock = Lock()
        self._failure = None
        self._total = dict(input_tokens=0, output_tokens=0, total_tokens=0)

    def stop(self):
        with self._lock:
            self._failure = self._failure or 'TASK_CANCELLED'

    def check(self):
        with self._lock:
            code = self._failure
        if code == 'STORE_UNAVAILABLE':
            raise StoreUnavailable()
        if code is not None:
            raise ProtectionFailure(code)

    async def record_usage(self, context, journal, usage, round_id):
        if not isinstance(usage, dict):
            return
        # Callback handlers may run on a sync client's private event loop. All
        # increments and durable events use the host loop, in the same order.
        if asyncio.get_running_loop() is not self._loop:
            future = asyncio.run_coroutine_threadsafe(
                self.record_usage(context, journal, usage, round_id), self._loop)
            return await asyncio.wrap_future(future)
        values = {key: usage.get(key) for key in self._total}
        if any(type(value) is not int or value < 0 for value in values.values()):
            return
        async with self._usage_lock:
            with self._lock:
                total = {key: self._total[key] + value for key, value in values.items()}
                self._total = total
                exceeded = self.max_tokens is not None and total['total_tokens'] > self.max_tokens
                if exceeded:
                    self._failure = self._failure or 'TOKEN_BUDGET_EXCEEDED'
            event = Event('model.usage', {
                'usage': values, 'cumulative': total, 'max_tokens': self.max_tokens,
                'budget_exceeded': exceeded,
            }, source='middleware', layer='model', model=True, round_id=round_id)
            try:
                await journal.emit(context, event)
            except StoreUnavailable:
                # Some clients swallow callback errors. Never confirm execution
                # using a cumulative count that the reader cannot reproduce.
                with self._lock:
                    self._failure = 'STORE_UNAVAILABLE'
                raise


class ProtectionMiddleware(AgentMiddleware):
    def __init__(self, guard):
        self.guard = guard

    async def awrap_model_call(self, request, handler):
        self.guard.check()
        result = await handler(request)
        # Enforce outside callbacks too: client wrappers can swallow callback errors.
        self.guard.check()
        return result

    async def awrap_tool_call(self, request, handler):
        self.guard.check()
        result = await handler(request)
        self.guard.check()
        return result
