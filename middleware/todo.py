"""A planning tool implemented with explicit invocation-local state updates."""
from typing import Annotated, Literal

from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolArg, tool
from pydantic import BaseModel

from agent_factory.middleware import AgentMiddleware
from tools import ToolRuntime, ToolUpdate


class Todo(BaseModel):
    content: str
    status: Literal["pending", "in_progress", "completed"]


@tool
def write_todos(todos: list[Todo], runtime: Annotated[ToolRuntime, InjectedToolArg]) -> ToolUpdate:
    """Replace the task plan with concise todo items and their current status."""
    values = [item.model_dump() if isinstance(item, Todo) else item for item in todos]
    return ToolUpdate(update={
        "todos": values,
        "messages": [ToolMessage(content=f"Updated todo list to {values}", name="write_todos",
                                 tool_call_id=runtime.tool_call_id)],
    })


class TodoListMiddleware(AgentMiddleware):
    tools = (write_todos,)
