"""White-box data boundary and model adapter behavior, without an external provider."""
import asyncio
import json
from threading import current_thread

import pytest
from langchain_core.caches import InMemoryCache
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

from agent_factory import ExecutionControlError, StepEngine, StepLimitError, WorkScheduler
from agent_factory.middleware import AgentMiddleware
from middleware.tool_errors import ToolErrorMiddleware


class EchoModel(BaseChatModel):
    calls: list = Field(default_factory=list)
    answers: list[AIMessage] = Field(default_factory=list)

    @property
    def _llm_type(self):
        return "whitebox-test"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=[convert_to_openai_tool(item) for item in tools], tool_choice="auto")

    def _generate(self, messages, stop=None, **kwargs):
        index = len(self.calls)
        self.calls.append((messages, kwargs, current_thread().name))
        message = self.answers[index] if index < len(self.answers) else AIMessage(content="done")
        return ChatResult(generations=[ChatGeneration(message=message)])


class Observer:
    def __init__(self):
        self.events = []
        self.deliveries = []

    async def emit(self, kind, payload):
        self.events.append((kind, payload))

    async def delivery(self, spec, generated):
        self.deliveries.append((spec["work_id"], generated))


class RecordingScheduler(WorkScheduler):
    def __init__(self):
        self.specs = []
        self.blocking = []

    async def run(self, spec, executor):
        self.specs.append(json.loads(json.dumps(spec, allow_nan=False)))
        self.blocking.append(executor.is_blocking(spec))
        return await super().run(spec, executor)


@tool
def quantity(amount: int) -> str:
    """Return a validated integer quantity."""
    return str(amount)


def test_json_boundary_and_binding_kwargs_reach_physical_provider():
    model = EchoModel(answers=[
        AIMessage(content="", tool_calls=[{"name": "quantity", "args": {"amount": 4}, "id": "q"}]),
        AIMessage(content="done"),
    ])
    scheduler = RecordingScheduler()
    observer = Observer()
    engine = StepEngine(name="test", model=model, prompt="system", tools=[quantity],
                        scheduler=scheduler, observer=observer)
    result = engine.invoke({"messages": [("user", "hello")]},
                           {"metadata": {"task_id": "t", "node_run_id": "n"}})
    assert result["messages"][-1].content == "done"
    assert [spec["kind"] for spec in scheduler.specs] == ["model", "tool", "model"]
    first = scheduler.specs[0]
    assert first["task_id"] == "t" and first["node_run_id"] == "n" and first["step_index"] == 1
    assert first["request"]["system"] == "system"
    assert first["request"]["model_settings"]["tool_choice"] == "auto"
    assert model.calls[0][1]["tools"] == first["request"]["tools"]
    assert scheduler.blocking == [True, True, True]
    assert model.calls[0][2] != current_thread().name
    assert all(generated for _, generated in observer.deliveries)


def test_explicit_cache_does_not_claim_a_second_provider_call():
    model = EchoModel(cache=InMemoryCache())
    observer = Observer()
    engine = StepEngine(name="cached", model=model, prompt="system", observer=observer)
    first = engine.invoke({"messages": [("user", "same")]})
    second = engine.invoke({"messages": [("user", "same")]})
    assert first["messages"][-1].content == second["messages"][-1].content == "done"
    assert len(model.calls) == 1
    assert [generated for _, generated in observer.deliveries] == [True, False]
    first["messages"][-1].content = "caller mutation"
    assert engine.invoke({"messages": [("user", "same")]})["messages"][-1].content == "done"


def test_tool_validation_is_visible_to_the_next_model_step():
    model = EchoModel(answers=[
        AIMessage(content="", tool_calls=[{"name": "quantity", "args": {"amount": "invalid"}, "id": "q1"}]),
        AIMessage(content="", tool_calls=[{"name": "quantity", "args": {"amount": 7}, "id": "q2"}]),
        AIMessage(content="done"),
    ])
    observer = Observer()
    engine = StepEngine(name="recover", model=model, prompt="system", tools=[quantity], observer=observer)
    result = engine.invoke({"messages": [("user", "quantity")]})
    feedback = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert [message.status for message in feedback] == ["error", "success"]
    assert "amount" in feedback[0].content and feedback[1].content == "7"
    second_context = [payload for kind, payload in observer.events if kind == "step.context"][1]
    assert any(item["type"] == "tool" and "amount" in item["data"]["content"]
               for item in second_context["messages"])
    assert any(kind == "tool.error" for kind, _ in observer.events)


class BrokenMiddleware(AgentMiddleware):
    async def awrap_model_call(self, request, handler):
        raise RuntimeError("middleware broke")


class PassThrough(AgentMiddleware):
    async def awrap_model_call(self, request, handler):
        return await handler(request)


class FailingModel(EchoModel):
    def _generate(self, messages, stop=None, **kwargs):
        raise TimeoutError("provider timeout")


def test_middleware_failure_is_located_without_relabeling_provider_failure():
    observer = Observer()
    engine = StepEngine(name="bad", model=EchoModel(), prompt="system",
                        middleware=[BrokenMiddleware()], observer=observer)
    with pytest.raises(RuntimeError):
        engine.invoke({"messages": [("user", "hello")]})
    diagnostics = [payload for kind, payload in observer.events if kind == "agent.failure"]
    assert diagnostics[0]["unit"] == "middleware"
    assert diagnostics[0]["code_location"].endswith("BrokenMiddleware.wrap_model_call")

    observer = Observer()
    engine = StepEngine(name="timeout", model=FailingModel(), prompt="system",
                        middleware=[PassThrough()], observer=observer)
    with pytest.raises(TimeoutError):
        engine.invoke({"messages": [("user", "hello")]})
    assert not any(kind == "agent.failure" and payload["unit"] == "middleware"
                   for kind, payload in observer.events)
    assert any(kind == "model.error" for kind, _ in observer.events)


class CompositeBinding(EchoModel):
    def bind_tools(self, tools, **kwargs):
        return RunnableLambda(lambda messages: AIMessage(content="hidden"))


def test_unsupported_binding_fails_before_admission_with_model_location():
    scheduler = RecordingScheduler()
    observer = Observer()
    engine = StepEngine(name="unsupported", model=CompositeBinding(), prompt="system",
                        tools=[quantity], scheduler=scheduler, observer=observer)
    with pytest.raises(TypeError, match="standard RunnableBinding"):
        engine.invoke({"messages": [("user", "hello")]})
    assert scheduler.specs == []
    assert any(kind == "agent.failure" and payload["unit"] == "model"
               for kind, payload in observer.events)


def test_control_failure_is_never_converted_to_tool_feedback():
    @tool
    def cancelled() -> str:
        """Fail with a host cancellation signal."""
        raise ExecutionControlError("cancelled")

    model = EchoModel(answers=[
        AIMessage(content="", tool_calls=[{"name": "cancelled", "args": {}, "id": "stop"}]),
    ])
    engine = StepEngine(name="cancel", model=model, prompt="system", tools=[cancelled],
                        middleware=[ToolErrorMiddleware()])
    with pytest.raises(ExecutionControlError):
        engine.invoke({"messages": [("user", "hello")]})
    assert len(model.calls) == 1


def test_stream_emits_each_completed_model_and_tool_step():
    model = EchoModel(answers=[
        AIMessage(content="", tool_calls=[{"name": "quantity", "args": {"amount": 5}, "id": "q"}]),
        AIMessage(content="done"),
    ])
    engine = StepEngine(name="stream", model=model, prompt="system", tools=[quantity])
    iterator = engine.stream({"messages": [("user", "hello")]})
    assert list(next(iterator)) == ["model"]
    assert len(model.calls) == 1
    assert list(next(iterator)) == ["tools"]
    assert len(model.calls) == 1
    assert list(next(iterator)) == ["model"]
    with pytest.raises(StopIteration):
        next(iterator)


def test_step_limit_stops_before_the_next_model_request():
    model = EchoModel(answers=[
        AIMessage(content="", tool_calls=[{"name": "quantity", "args": {"amount": 5}, "id": "q"}]),
    ])
    engine = StepEngine(name="bounded", model=model, prompt="system", tools=[quantity])
    with pytest.raises(StepLimitError):
        engine.invoke({"messages": [("user", "hello")]}, {"recursion_limit": 1})
    assert len(model.calls) == 1

def test_tools_run_concurrently_but_merge_updates_in_declared_order():
    from typing import Annotated
    from langchain_core.tools import InjectedToolArg
    from tools import ToolRuntime, ToolUpdate

    async def scenario():
        entered = set()
        together = asyncio.Event()
        snapshots = {}

        async def rendezvous(name, runtime):
            entered.add(name)
            if len(entered) == 2:
                together.set()
            await asyncio.wait_for(together.wait(), 1)
            runtime.state["marker"].append(name)
            snapshots[name] = list(runtime.state["marker"])

        @tool
        async def first(runtime: Annotated[ToolRuntime, InjectedToolArg]) -> ToolUpdate:
            """First concurrent state update."""
            await rendezvous("first", runtime)
            await asyncio.sleep(0.01)
            return ToolUpdate({"promoted_tools": ["first"], "winner": "first", "messages": [
                ToolMessage(content="one", name="first", tool_call_id=runtime.tool_call_id),
            ]})

        @tool
        async def second(runtime: Annotated[ToolRuntime, InjectedToolArg]) -> ToolUpdate:
            """Second concurrent state update."""
            await rendezvous("second", runtime)
            return ToolUpdate({"promoted_tools": ["second"], "winner": "second", "messages": [
                ToolMessage(content="two", name="second", tool_call_id=runtime.tool_call_id),
            ]})

        model = EchoModel(answers=[AIMessage(content="", tool_calls=[
            {"name": "first", "args": {}, "id": "first"},
            {"name": "second", "args": {}, "id": "second"},
        ])])
        engine = StepEngine(name="parallel", model=model, prompt="system", tools=[first, second])
        state = await engine.ainvoke({"messages": [("user", "hello")], "marker": ["base"]})
        assert state["winner"] == "second"
        assert state["promoted_tools"] == ["first", "second"]
        assert state["marker"] == ["base"]
        assert snapshots == {"first": ["base", "first"], "second": ["base", "second"]}
        assert [message.content for message in state["messages"] if isinstance(message, ToolMessage)] == ["one", "two"]

    asyncio.run(scenario())

class MetadataModel(EchoModel):
    def _generate(self, messages, stop=None, **kwargs):
        self.calls.append((messages, kwargs, current_thread().name))
        return ChatResult(
            generations=[ChatGeneration(
                message=AIMessage(
                    content="hello",
                    usage_metadata={"input_tokens": 2, "output_tokens": 3, "total_tokens": 5},
                    response_metadata={"provider": "test"},
                ),
                generation_info={"finish_reason": "stop"},
            )],
            llm_output={"model_name": "metadata-model"},
        )


class AsyncMetadataModel(MetadataModel):
    async def _agenerate(self, messages, stop=None, **kwargs):
        await asyncio.sleep(0)
        return self._generate(messages, stop=stop, **kwargs)


@pytest.mark.parametrize("model_type", [MetadataModel, AsyncMetadataModel], ids=["sync", "async"])
def test_cache_preserves_normalized_content_metadata_and_generation_evidence(model_type):
    async def scenario():
        model = model_type(output_version="v1", cache=InMemoryCache())
        observer = Observer()
        engine = StepEngine(name="cached-metadata", model=model, prompt="system", observer=observer)
        first = (await engine.ainvoke({"messages": [("user", "same")]}))["messages"][-1]
        second = (await engine.ainvoke({"messages": [("user", "same")]}))["messages"][-1]
        assert first.content == [{"type": "text", "text": "hello"}]
        assert first.response_metadata == {
            "model_name": "metadata-model", "finish_reason": "stop",
            "provider": "test", "output_version": "v1",
        }
        assert second.model_dump() == first.model_dump()
        assert len(model.calls) == 1
        assert [generated for _, generated in observer.deliveries] == [True, False]
        first.content[0]["text"] = "caller changed first result"
        second.response_metadata["model_name"] = "caller changed cache result"
        third = (await engine.ainvoke({"messages": [("user", "same")]}))["messages"][-1]
        assert third.content == [{"type": "text", "text": "hello"}]
        assert third.response_metadata["model_name"] == "metadata-model"
        assert third.usage_metadata["total_tokens"] == 5
        assert [generated for _, generated in observer.deliveries] == [True, False, False]

    asyncio.run(scenario())

def test_sync_entries_preserve_native_async_only_model():
    class AsyncOnly(EchoModel):
        def _generate(self, messages, **kwargs):
            raise AssertionError("This model has no synchronous backend")

        async def _agenerate(self, messages, **kwargs):
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="async"))])

    engine = StepEngine(name="async-only", model=AsyncOnly(), prompt="system")
    inputs = {"messages": [("user", "hello")]}
    assert engine.invoke(inputs)["messages"][-1].content == "async"
    assert list(engine.stream(inputs))[-1]["model"]["messages"][-1].content == "async"


def test_nested_sync_wrappers_and_blocking_model_progress_with_one_default_worker():
    from concurrent.futures import ThreadPoolExecutor

    workers = []

    class Forward(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            workers.append(current_thread())
            return handler(request)

    async def scenario():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        model = EchoModel()
        engine = StepEngine(name="nested", model=model, prompt="system", middleware=[Forward(), Forward()])
        calls = [engine.ainvoke({"messages": [("user", "hello")]}) for _ in range(2)]
        results = await asyncio.wait_for(asyncio.gather(*calls), 3)
        assert [result["messages"][-1].content for result in results] == ["done", "done"]
        assert len(model.calls) == 2

    asyncio.run(scenario())
    assert len(workers) == 4
    for worker in set(workers):
        worker.join(timeout=2)
        assert not worker.is_alive()


def test_cancelled_sync_wrapper_rejects_late_handler_and_keeps_real_worker_tracked():
    from threading import Event

    class TrackingScheduler(RecordingScheduler):
        def __init__(self):
            super().__init__()
            self.pending = set()

        def track_background(self, task):
            self.pending.add(task)
            def settled(done):
                self.pending.discard(done)
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(settled)

    class SleepingWrapper(AgentMiddleware):
        def __init__(self):
            self.entered = Event()
            self.release = Event()
            self.finished = Event()
            self.rejections = []

        def wrap_model_call(self, request, handler):
            self.entered.set()
            self.release.wait(2)
            try:
                for _ in range(2):
                    try:
                        handler(request)
                    except ExecutionControlError as error:
                        self.rejections.append(error)
            finally:
                self.finished.set()

    async def scenario():
        wrapper = SleepingWrapper()
        scheduler = TrackingScheduler()
        observer = Observer()
        model = EchoModel()
        engine = StepEngine(name="cancelled-wrapper", model=model, prompt="system",
                            middleware=[wrapper], scheduler=scheduler, observer=observer)
        invocation = asyncio.create_task(engine.ainvoke({"messages": [("user", "hello")]}))
        assert await asyncio.to_thread(wrapper.entered.wait, 1)
        invocation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await invocation
        try:
            assert scheduler.pending, "Real wrapper thread must remain tracked after node cancellation"
        finally:
            wrapper.release.set()
            await asyncio.to_thread(wrapper.finished.wait, 1)
        while scheduler.pending:
            await asyncio.wait(tuple(scheduler.pending))
        assert len(wrapper.rejections) == 2
        assert model.calls == []
        assert observer.events == []
        assert observer.deliveries == []

    asyncio.run(scenario())


def test_reused_engine_releases_cancelled_wrappers_after_their_loops_close():
    import gc
    import weakref
    from threading import Event

    entered, release = Event(), Event()
    workers = []

    class PausedWrapper(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            workers.append(current_thread())
            entered.set()
            assert release.wait(5)
            return handler(request)

    engine = StepEngine(name="standalone", model=EchoModel(), prompt="system",
                        middleware=[PausedWrapper()])

    async def cancel_invocation():
        task = asyncio.create_task(engine.ainvoke({"messages": [("user", "hello")]}))
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return weakref.ref(asyncio.get_running_loop())

    closed_loops = []
    for _ in range(3):
        entered.clear()
        release.clear()
        try:
            closed_loops.append(asyncio.run(cancel_invocation()))
        finally:
            release.set()
        workers[-1].join(timeout=2)
        assert not workers[-1].is_alive()

    gc.collect()
    assert all(loop() is None for loop in closed_loops)


def test_sync_wrapper_cancellation_waits_for_entered_handler_cleanup_before_drain():
    from threading import Event

    class BlockingScheduler(RecordingScheduler):
        def __init__(self):
            super().__init__()
            self.pending = set()
            self.entered = asyncio.Event()
            self.cancelled = asyncio.Event()
            self.release_cleanup = asyncio.Event()

        def track_background(self, task):
            self.pending.add(task)
            def settled(done):
                self.pending.discard(done)
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(settled)

        async def run(self, spec, executor):
            self.entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.cancelled.set()
                await self.release_cleanup.wait()

    class ImmediateWrapper(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            return handler(request)

    async def scenario():
        scheduler = BlockingScheduler()
        engine = StepEngine(name="entered-handler", model=EchoModel(), prompt="system",
                            middleware=[ImmediateWrapper()], scheduler=scheduler, observer=Observer())
        invocation = asyncio.create_task(engine.ainvoke({"messages": [("user", "hello")]}))
        await asyncio.wait_for(scheduler.entered.wait(), 1)
        invocation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await invocation
        try:
            await asyncio.wait_for(scheduler.cancelled.wait(), 1)
            assert scheduler.pending, "Host must retain the thread until handler cleanup completes"
        finally:
            scheduler.release_cleanup.set()
        while scheduler.pending:
            await asyncio.wait(tuple(scheduler.pending))

    asyncio.run(scenario())

def misleading_model_constructor():
    raise ValueError("invalid prompt")


def test_factory_model_constructor_error_uses_structured_unit_not_error_text(tmp_path):
    from agent_factory import AgentConfigurationError, AgentFactory

    directory = tmp_path / "agents" / "misleading"
    directory.mkdir(parents=True)
    (directory / "SOUL.md").write_text("valid system prompt", encoding="utf-8")
    (directory / "config.toml").write_text(
        '[model]\nref = "tests.test_step_engine:misleading_model_constructor"\n', encoding="utf-8",
    )
    with pytest.raises(AgentConfigurationError) as caught:
        AgentFactory(config_dir=tmp_path).create("misleading")
    assert str(caught.value.__cause__) == "invalid prompt"
    assert caught.value.unit == "model"
    assert caught.value.stage == "model configuration"
