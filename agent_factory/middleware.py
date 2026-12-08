"""Explicit hooks around one white-box model or tool step."""
from dataclasses import dataclass, field, replace
from typing import Any

from langchain_core.messages import AIMessage, SystemMessage
from tools import ToolRuntime, ToolUpdate


@dataclass(frozen=True, kw_only=True)
class ModelRequest:
    model: Any
    messages: list
    tools: list
    system_message: SystemMessage | None = None
    state: dict = field(default_factory=dict)
    runtime: Any = None
    model_settings: dict = field(default_factory=dict)

    def override(self, **changes):
        return replace(self, **changes)


@dataclass(frozen=True)
class ModelResponse:
    result: list[AIMessage]


ModelCallResult = ModelResponse | AIMessage


@dataclass(frozen=True, kw_only=True)
class ToolCallRequest:
    tool_call: dict
    tool: Any
    state: dict
    runtime: Any

    def override(self, **changes):
        return replace(self, **changes)


class AgentMiddleware:
    """Hooks receive invocation-local state. Wrappers must call their handler explicitly."""

    tools = ()

    def before_model(self, state, runtime):
        return None

    async def abefore_model(self, state, runtime):
        return self.before_model(state, runtime)

    def after_model(self, state, runtime):
        return None

    async def aafter_model(self, state, runtime):
        return self.after_model(state, runtime)

    def wrap_model_call(self, request, handler):
        return handler(request)

    async def awrap_model_call(self, request, handler):
        return await handler(request)

    def wrap_tool_call(self, request, handler):
        return handler(request)

    async def awrap_tool_call(self, request, handler):
        return await handler(request)
