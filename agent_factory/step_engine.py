"""Explicit agent state machine: one model step, its tools, then the next step."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from copy import deepcopy
from threading import Lock
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage, convert_to_messages, message_to_dict, messages_to_dict
from langchain_core.tools import BaseTool, ToolException
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError

from tools import ToolRuntime, ToolUpdate
from .middleware import AgentMiddleware, ModelRequest, ModelResponse, ToolCallRequest
from .work import ExecutionControlError, StepLimitError, WorkExecutor, WorkScheduler, make_work


_wrapper_depth = ContextVar("wrapper_depth", default=0)
_wrapper_pools = {}
_pool_lock = Lock()


def _submit_wrapper(method, request, handler):
    # Parent wrappers block until their handlers return. Only peers at the same
    # depth may share workers, including wrappers entered by another engine.
    depth = _wrapper_depth.get()
    key = asyncio.get_running_loop(), depth
    context = copy_context()
    context.run(_wrapper_depth.set, depth + 1)
    with _pool_lock:
        pool, users = _wrapper_pools.get(key, (None, 0))
        if pool is None:
            pool = ThreadPoolExecutor(thread_name_prefix=f"agent-wrapper-{depth}")
        future = pool.submit(context.run, method, request, handler)
        _wrapper_pools[key] = pool, users + 1

    def release(done):
        with _pool_lock:
            _, users = _wrapper_pools[key]
            if users > 1:
                _wrapper_pools[key] = pool, users - 1
                return
            del _wrapper_pools[key]
        pool.shutdown(wait=False)

    future.add_done_callback(release)
    return future


class StepEngine:
    """Assembled components with invocation-local messages, promotion and plan state."""

    def __init__(self, *, name, model, prompt, tools=(), middleware=(), metadata=None,
                 scheduler=None, observer=None):
        self._name = name
        self.model = model
        self.prompt = prompt
        self.middleware = tuple(middleware)
        self.tools = list(tools) + [tool for layer in middleware for tool in layer.tools]
        self._metadata = dict(metadata or {})
        self.scheduler = scheduler or WorkScheduler()
        self.observer = observer

    @property
    def name(self):
        return self._name

    def _prepare_config(self, config):
        merged = dict(config or {})
        merged["metadata"] = {**self._metadata, **(merged.get("metadata") or {})}
        merged["metadata"].setdefault("agent_name", self.name)
        return merged

    async def _observe(self, method, *args):
        callback = getattr(self.observer, method, None)
        if callback is not None:
            await callback(*args)

    async def _emit(self, kind, payload):
        await self._observe("emit", kind, payload)

    @staticmethod
    def _merge(state, update):
        if not update:
            return
        for key, value in update.items():
            if key == "messages":
                state["messages"].extend(convert_to_messages(value))
            elif key == "promoted_tools":
                state[key] = list(dict.fromkeys([*state.get(key, []), *value]))
            else:
                state[key] = deepcopy(value)

    async def _hooks(self, hook, state, runtime, step_index):
        layers = reversed(self.middleware) if hook == "after_model" else self.middleware
        for layer in layers:
            try:
                update = await getattr(layer, "a" + hook)(state, runtime)
                self._merge(state, update)
            except ExecutionControlError:
                raise
            except Exception as exc:
                await self._emit("agent.failure", {
                    "unit": "middleware", "step_index": step_index,
                    "code_location": f"{type(layer).__module__}:{type(layer).__qualname__}.{hook}",
                    "error_type": type(exc).__name__, "detail": str(exc),
                })
                raise

    async def _component_failure(self, unit, location, error, step_index):
        await self._emit("agent.failure", {
            "unit": unit, "step_index": step_index, "code_location": location,
            "error_type": type(error).__name__, "detail": str(error),
        })

    async def _sync_wrapper(self, method, request, handler):
        loop = asyncio.get_running_loop()
        gate = Lock()
        closed = False
        active = set()

        async def admitted(next_request):
            task = asyncio.current_task()
            with gate:
                if closed:
                    raise ExecutionControlError("Middleware handler is closed")
                active.add(task)
            try:
                return await handler(next_request)
            finally:
                with gate:
                    active.discard(task)

        def call(next_request):
            with gate:
                if closed:
                    raise ExecutionControlError("Middleware handler is closed")
                invocation = admitted(next_request)
                try:
                    future = asyncio.run_coroutine_threadsafe(invocation, loop)
                except BaseException:
                    invocation.close()
                    raise
            # Do not cancel this concurrent Future directly: its completion must
            # mean the handler's async cleanup has actually finished.
            return future.result()

        pending = _submit_wrapper(method, request, call)
        # The thread's future retains its asyncio bridge until completion; only
        # a draining host needs to keep its own reference to that loop's future.
        worker = asyncio.wrap_future(pending)

        def settled(done):
            if not done.cancelled():
                done.exception()

        worker.add_done_callback(settled)
        try:
            track = getattr(self.scheduler, "track_background", None)
            if track is not None:
                track(worker)
            return await asyncio.shield(worker)
        finally:
            with gate:
                closed = True
                entered = tuple(active)
            pending.cancel()  # Skip wrappers still queued; running threads remain tracked.
            # A node can time out immediately; the tracked real thread remains
            # owned by host drain until any entered handler finishes cleanup.
            for task in entered:
                task.cancel()

    async def _wrapped(self, kind, request, terminal, step_index):
        handler = terminal
        for layer in reversed(self.middleware):
            inner = handler
            async_method = getattr(layer, f"awrap_{kind}_call")
            sync_method = getattr(layer, f"wrap_{kind}_call")
            async_override = getattr(type(layer), f"awrap_{kind}_call") is not getattr(AgentMiddleware, f"awrap_{kind}_call")
            sync_override = getattr(type(layer), f"wrap_{kind}_call") is not getattr(AgentMiddleware, f"wrap_{kind}_call")

            async def wrapped(value, inner=inner, async_method=async_method, sync_method=sync_method,
                              async_override=async_override, sync_override=sync_override, layer=layer):
                downstream = []
                async def tracked(next_request):
                    try:
                        return await inner(next_request)
                    except BaseException as exc:
                        downstream.append(exc)
                        raise
                try:
                    if async_override:
                        return await async_method(value, tracked)
                    if sync_override:
                        return await self._sync_wrapper(sync_method, value, tracked)
                    return await tracked(value)
                except ExecutionControlError:
                    raise
                except Exception as exc:
                    current = exc
                    chain = set()
                    while current is not None and id(current) not in chain:
                        chain.add(id(current))
                        current = current.__cause__ or current.__context__
                    if not any(id(error) in chain for error in downstream):
                        await self._component_failure(
                            "middleware", f"{type(layer).__module__}:{type(layer).__qualname__}.wrap_{kind}_call",
                            exc, step_index)
                    raise
            handler = wrapped
        return await handler(request)

    async def _run_work(self, spec, executor):
        fields = {"step_index": spec["step_index"], "work_id": spec["work_id"]}
        if spec["kind"] == "tool":
            fields.update(call_ref=spec["request"]["call_id"], tool_name=spec["request"]["name"])
        if spec["kind"] == "model":
            await self._emit("step.context", {**spec["request"], **fields})
        await self._observe("before_work", spec)
        try:
            result = await self.scheduler.run(spec, executor)
        except BaseException as exc:
            if spec["kind"] == "model":
                await self._observe("delivery", spec, executor.was_generated(spec["work_id"]))
            await self._observe("failure", spec, exc)
            if isinstance(exc, Exception) and not isinstance(exc, ExecutionControlError):
                await self._emit(f"{spec['kind']}.error", {
                    **fields, "error_type": type(exc).__name__, "detail": str(exc),
                })
            raise
        if spec["kind"] == "model":
            await self._observe("delivery", spec, executor.was_generated(spec["work_id"]))
        await self._observe("after_work", spec, result)
        if spec["kind"] == "tool":
            if isinstance(result, ToolUpdate):
                payload = {"result_type": "command"}
            elif isinstance(result, ToolMessage) and isinstance(result.content, str):
                payload = {"result_type": "text", "line_count": len(result.content.splitlines())}
            else:
                payload = {"result_type": "blocks"}
            kind = "tool.error" if isinstance(result, ToolMessage) and result.status == "error" else "tool.result"
            await self._emit(kind, {**fields, **payload})
        return result

    @staticmethod
    def _feedback(request, error):
        tool = request.tool
        policy = False
        if isinstance(error, ValidationError):
            policy = getattr(tool, "handle_validation_error", False) or True
            details = []
            for issue in error.errors(include_input=False, include_context=False, include_url=False):
                location = ".".join(str(part) for part in issue["loc"])
                details.append(f"{location}: {issue['msg']}")
            content = "Invalid tool arguments: " + "; ".join(details)
        elif isinstance(error, ToolException):
            policy = getattr(tool, "handle_tool_error", False)
            content = str(error)
        elif tool is None and isinstance(error, ValueError):
            policy = True
            content = str(error)
        else:
            return None
        if not policy:
            return None
        if isinstance(policy, str):
            content = policy
        elif callable(policy):
            content = policy(error)
        return ToolMessage(content=str(content), status="error", name=request.tool_call["name"],
                           tool_call_id=request.tool_call["id"])

    async def _steps(self, input, config, *, sync_model=False):
        config = self._prepare_config(config)
        try:
            state = deepcopy(input)
            incoming = state.get("messages", [])
            if isinstance(incoming, BaseMessage):
                incoming = [incoming]
            state["messages"] = convert_to_messages(incoming)
        except Exception as exc:
            await self._component_failure("prompt", "agent_factory.step_engine:StepEngine._steps", exc, 1)
            raise
        state.setdefault("promoted_tools", [])
        runtime = ToolRuntime(self.tools, state, config, "")
        limit = config.get("recursion_limit", 50)
        if type(limit) is not int or limit < 1:
            raise ValueError("recursion_limit must be an integer >= 1")

        for step_index in range(1, limit + 1):
            await self._hooks("before_model", state, runtime, step_index)
            request = ModelRequest(
                model=self.model, messages=list(state["messages"]), tools=list(self.tools),
                system_message=SystemMessage(content=self.prompt), state=state, runtime=runtime,
            )

            async def model_call(current):
                system = current.system_message.content if current.system_message is not None else ""
                try:
                    executor = WorkExecutor(model=current.model, tools=current.tools, config=config, state=state,
                                            model_settings=current.model_settings, sync_model=sync_model)
                except Exception as exc:
                    await self._emit("agent.failure", {
                        "unit": "model", "step_index": step_index,
                        "code_location": "agent_factory.work:WorkExecutor.__init__",
                        "error_type": type(exc).__name__, "detail": str(exc),
                    })
                    raise
                try:
                    spec = make_work("model", {
                        "system": system, "messages": messages_to_dict(current.messages),
                        "tools": [convert_to_openai_tool(tool) for tool in current.tools],
                        "model_settings": executor.model_settings,
                    }, step_index, config)
                except Exception as exc:
                    await self._component_failure("prompt", "agent_factory.work:make_work", exc, step_index)
                    raise
                result = await self._run_work(spec, executor)
                if not isinstance(result, AIMessage):
                    error = TypeError("Model adapter must return AIMessage")
                    await self._component_failure("model", "agent_factory.step_engine:StepEngine.model_call",
                                                  error, step_index)
                    raise error
                await self._emit("model.output", {
                    "step_index": step_index, "work_id": spec["work_id"],
                    "message": message_to_dict(result),
                })
                return ModelResponse(result=[result])

            response = await self._wrapped("model", request, model_call, step_index)
            messages = response.result if isinstance(response, ModelResponse) else [response]
            if not messages or not all(isinstance(message, AIMessage) for message in messages):
                error = TypeError("Model middleware must return ModelResponse or AIMessage")
                await self._component_failure("middleware", "agent_factory.step_engine:StepEngine._wrapped",
                                              error, step_index)
                raise error
            state["messages"].extend(messages)
            await self._hooks("after_model", state, runtime, step_index)
            yield {"model": {"messages": messages}}, state
            calls = [call for message in messages for call in message.tool_calls]
            if not calls:
                return

            tasks = []
            try:
                async with asyncio.TaskGroup() as batch:
                    for call_index, call in enumerate(calls):
                        tasks.append(batch.create_task(
                            self._tool_step(call, call_index, state, config, step_index)))
            except BaseExceptionGroup as errors:
                # Each failed atomic work has already recorded its evidence. Preserve
                # its concrete control/error type at the public node boundary.
                first = errors
                while isinstance(first, BaseExceptionGroup):
                    first = first.exceptions[0]
                raise first from errors

            output = []
            for task in tasks:
                call, result = task.result()
                if isinstance(result, ToolUpdate):
                    prior = len(state["messages"])
                    self._merge(state, result.update)
                    messages = state["messages"][prior:]
                    if not messages:
                        messages = [ToolMessage(content="State updated", name=call["name"],
                                                tool_call_id=call["id"])]
                        state["messages"].extend(messages)
                else:
                    messages = [WorkExecutor().format_tool_result(
                        {"request": {"name": call["name"], "call_id": call["id"]}}, result)]
                    state["messages"].extend(messages)
                output.extend(messages)
                for message in messages:
                    await self._emit("tool.feedback", {
                        "step_index": step_index, "call_ref": call["id"], "tool_name": call["name"],
                        "status": getattr(message, "status", "success"), "content": message.content,
                    })
            yield {"tools": {"messages": output}}, state
        raise StepLimitError(f"Agent exceeded {limit} model steps")

    async def _tool_step(self, original_call, call_index, state, config, step_index):
        call = dict(original_call)
        call["id"] = str(call.get("id") or f"step-{step_index}-tool-{call_index}")
        tool = next((item for item in self.tools if isinstance(item, BaseTool) and item.name == call["name"]), None)
        # Parallel tools see one immutable-in-practice snapshot. Only explicit
        # ToolUpdate results are merged, in the model's declared call order.
        local_state = deepcopy(state)
        runtime = ToolRuntime(self.tools, local_state, config, call["id"])
        request = ToolCallRequest(tool_call=call, tool=tool, state=local_state, runtime=runtime)

        async def tool_call(current):
            try:
                spec = make_work("tool", {
                    "name": current.tool_call["name"], "arguments": current.tool_call["args"],
                    "call_id": current.tool_call["id"],
                }, step_index, config)
            except Exception as exc:
                await self._component_failure("tools", "agent_factory.work:make_work", exc, step_index)
                raise
            tools = [item for item in self.tools if item is not tool]
            if current.tool is not None:
                tools.append(current.tool)
            executor = WorkExecutor(tools=tools, config=config, state=local_state)
            try:
                return await self._run_work(spec, executor)
            except ExecutionControlError:
                raise
            except Exception as exc:
                feedback = self._feedback(current, exc)
                if feedback is not None:
                    return feedback
                raise

        result = await self._wrapped("tool", request, tool_call, step_index)
        return call, result

    async def _invoke(self, input, config, *, sync_model):
        final = None
        async for _, state in self._steps(input, config, sync_model=sync_model):
            final = state
        return final

    async def ainvoke(self, input: dict[str, Any], config=None):
        return await self._invoke(input, config, sync_model=False)

    def invoke(self, input, config=None):
        return asyncio.run(self._invoke(input, config, sync_model=True))

    async def astream(self, input, config=None):
        async for chunk, _ in self._steps(input, config):
            yield chunk

    def stream(self, input, config=None):
        # Advance one step at a time; closing the iterator closes the event loop.
        with asyncio.Runner() as runner:
            iterator = self._steps(input, config, sync_model=True)
            try:
                while True:
                    try:
                        chunk, _ = runner.run(anext(iterator))
                        yield chunk
                    except StopAsyncIteration:
                        return
            finally:
                runner.run(iterator.aclose())
