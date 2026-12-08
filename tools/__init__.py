"""Configured tools and invocation-local tool state."""
from dataclasses import dataclass, field
from typing import Any

CONFIGURED_TOOL_TAG = "agent:configured"


@dataclass
class ToolRuntime:
    tools: list
    state: dict
    config: dict
    tool_call_id: str


@dataclass
class ToolUpdate:
    """Explicit state changes returned by a tool; never shared between invocations."""

    update: dict[str, Any] = field(default_factory=dict)
