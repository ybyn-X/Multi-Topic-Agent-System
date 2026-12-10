"""JSON work descriptions and independent model/tool execution drivers."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from inspect import signature
import json
from typing import Any, Literal, TypedDict
from uuid import uuid4

from langchain_core.language_models import BaseChatModel, SimpleChatModel
from langchain_core.caches import BaseCache
from langchain_core.globals import get_llm_cache
from langchain_core.load import dumps
from langchain_core.language_models.chat_models import _update_message_content_to_blocks
from langchain_core.messages import SystemMessage, ToolMessage, messages_from_dict
from langchain_core.runnables import RunnableBinding
from langchain_core.tools import BaseTool, StructuredTool, Tool

from tools import ToolRuntime, ToolUpdate


# A synchronous entry point closes its own event loop. A timed model request
# can outlive that loop; this pool bounds and reuses those workers across calls.
_timed_model_workers = ThreadPoolExecutor(thread_name_prefix="agent-timed-model")


class ExecutionControlError(Exception):
    """Infrastructure cancellation, storage and resource failures are never tool feedback."""


class StepLimitError(ExecutionControlError):
    """The configured maximum number of model steps has been reached."""


class WorkSpec(TypedDict):
    work_id: str
    kind: Literal["model", "tool"]
    task_id: str | None
    node_run_id: str | None
    step_index: int
    timeout_s: float | None
    token_budget: int | None
    request: dict[str, Any]


def make_work(kind, request, step_index, config) -> WorkSpec:
    metadata = config.get("metadata") or {}
    spec = WorkSpec(
        work_id=uuid4().hex, kind=kind, task_id=metadata.get("task_id"),
        node_run_id=metadata.get("node_run_id"), step_index=step_index,
        timeout_s=config.get("timeout_s"), token_budget=config.get("token_budget"),
        request=request,
    )
    # Validate and detach from all live state; NaN is not cross-language JSON.
    return json.loads(json.dumps(spec, ensure_ascii=False, allow_nan=False))


class WorkExecutor:
    """Own live clients separately from the JSON transport boundary."""

    def __init__(self, *, model=None, tools=(), config=None, state=None, model_settings=None, sync_model=False):
        self.model = model
        self.sync_model = sync_model
        self.tools = list(tools)
        self.config = dict(config or {})
        self.state = state if state is not None else {}
        self.model_settings = dict(model_settings or {})
        self.client = model.bind_tools(self.tools) if model is not None and self.tools else model
        self._generated = set()
        self.before_generate = None
        if model is not None:
            if isinstance(self.client, RunnableBinding) and isinstance(self.client.bound, BaseChatModel):
                self.model = self.client.bound
                self.model_settings = {**self.client.kwargs, **self.model_settings}
            elif isinstance(self.client, BaseChatModel):
                self.model = self.client
            else:
                raise TypeError("Model binding must return BaseChatModel or its standard RunnableBinding")
            json.dumps(self.model_settings, ensure_ascii=False, allow_nan=False)

    def was_generated(self, work_id):
        return work_id in self._generated

    def get_tool(self, name):
        return next((tool for tool in self.tools if isinstance(tool, BaseTool) and tool.name == name), None)

    def is_blocking(self, spec: WorkSpec) -> bool:
        if spec["kind"] == "model":
            model_type = type(self.model)
            if model_type._agenerate in (BaseChatModel._agenerate, SimpleChatModel._agenerate):
                return True
            if self.sync_model:
                # The supported OpenAI adapter owns separate reusable HTTP clients.
                # Custom models may implement only the async side in practice.
                try:
                    from langchain_openai import ChatOpenAI
                except ModuleNotFoundError as exc:
                    if exc.name != "langchain_openai":
                        raise
                else:
                    return (model_type._generate is ChatOpenAI._generate
                            and model_type._agenerate is ChatOpenAI._agenerate)
            return False
        tool = self.get_tool(spec["request"]["name"])
        if tool is None:
            return False
        if isinstance(tool, (StructuredTool, Tool)):
            return tool.coroutine is None
        return type(tool)._arun is BaseTool._arun

    def _messages(self, spec):
        request = spec["request"]
        messages = messages_from_dict(request["messages"])
        return ([SystemMessage(content=request["system"])] if request["system"] else []) + messages

    def _tool_arguments(self, spec, tool):
        request = spec["request"]
        arguments = dict(request["arguments"])
        function = getattr(tool, "func", None) or getattr(tool, "coroutine", None)
        if function is not None and "runtime" in signature(function).parameters:
            arguments["runtime"] = ToolRuntime(self.tools, self.state, self.config, request["call_id"])
        return arguments

    def format_tool_result(self, spec, value):
        request = spec["request"]
        if isinstance(value, ToolUpdate):
            return value
        if isinstance(value, ToolMessage):
            return value.model_copy(update={"tool_call_id": request["call_id"], "name": request["name"]})
        content = value if isinstance(value, (str, list)) else json.dumps(value, ensure_ascii=False, default=str)
        return ToolMessage(content=content, name=request["name"], tool_call_id=request["call_id"])

    def _tool(self, spec):
        tool = self.get_tool(spec["request"]["name"])
        if tool is None:
            raise ValueError(f"Unknown tool: {spec['request']['name']}")
        # The engine observes original failures before applying the configured policy.
        return tool.model_copy(update={"handle_tool_error": False, "handle_validation_error": False})

    def _cache(self, messages, kwargs):
        model = self.model
        cache = model.cache if isinstance(model.cache, BaseCache) else get_llm_cache()
        if model.cache is False:
            cache = None
        elif model.cache is True and cache is None:
            raise ValueError("Model cache=True requires a configured cache")
        if cache is None:
            return None, None, None
        normalized = [message.model_copy(update={"id": None}) for message in messages]
        return cache, dumps(normalized), model._get_llm_string(**kwargs)

    def _result_generations(self, result):
        if not result.generations:
            raise ValueError("Model returned no generations")
        generations = []
        for generation in result.generations:
            message = generation.message.model_copy(deep=True)
            message.response_metadata = {
                **(result.llm_output or {}), **(generation.generation_info or {}), **message.response_metadata,
            }
            if self.model.output_version == "v1":
                message = _update_message_content_to_blocks(message, "v1")
            generations.append(generation.model_copy(update={"message": message}, deep=True))
        return generations

    def _cached_message(self, generations):
        return generations[0].message.model_copy(deep=True)

    def _generate_sync(self, spec):
        messages = self._messages(spec)
        kwargs = {"stop": None, **spec["request"].get("model_settings", {})}
        cache, prompt, key = self._cache(messages, kwargs)
        if cache is not None:
            hit = cache.lookup(prompt, key)
            if isinstance(hit, list) and hit:
                return self._cached_message(hit)
        if self.model.rate_limiter is not None:
            self.model.rate_limiter.acquire(blocking=True)
        if self.before_generate is not None:
            self.before_generate()
        self._generated.add(spec["work_id"])
        result = self.model._generate(messages, **kwargs)
        generations = self._result_generations(result)
        if cache is not None:
            cache.update(prompt, key, generations)
        return self._cached_message(generations)

    async def _generate_async(self, spec):
        messages = self._messages(spec)
        kwargs = {"stop": None, **spec["request"].get("model_settings", {})}
        cache, prompt, key = self._cache(messages, kwargs)
        if cache is not None:
            hit = await cache.alookup(prompt, key)
            if isinstance(hit, list) and hit:
                return self._cached_message(hit)
        if self.model.rate_limiter is not None:
            await self.model.rate_limiter.aacquire(blocking=True)
        if self.before_generate is not None:
            self.before_generate()
        self._generated.add(spec["work_id"])
        result = await self.model._agenerate(messages, **kwargs)
        generations = self._result_generations(result)
        if cache is not None:
            await cache.aupdate(prompt, key, generations)
        return self._cached_message(generations)

    def execute_sync(self, spec: WorkSpec):
        if spec["kind"] == "model":
            return self._generate_sync(spec)
        tool = self._tool(spec)
        value = tool.invoke(self._tool_arguments(spec, tool), config=self.config)
        return self.format_tool_result(spec, value)

    async def execute(self, spec: WorkSpec):
        if self.is_blocking(spec):
            if self.sync_model and spec["kind"] == "model" and spec["timeout_s"] is not None:
                return await asyncio.get_running_loop().run_in_executor(
                    _timed_model_workers, copy_context().run, self.execute_sync, spec,
                )
            return await asyncio.to_thread(self.execute_sync, spec)
        if spec["kind"] == "model":
            return await self._generate_async(spec)
        tool = self._tool(spec)
        value = await tool.ainvoke(self._tool_arguments(spec, tool), config=self.config)
        return self.format_tool_result(spec, value)


class WorkScheduler:
    """Standalone execution; workflow hosts replace this with bounded scheduling."""

    async def run(self, spec: WorkSpec, executor: WorkExecutor):
        if spec["timeout_s"] is None:
            return await executor.execute(spec)
        async with asyncio.timeout(spec["timeout_s"]):
            return await executor.execute(spec)
