"""Offline agent and tool substitutions for replaying declarative Topics."""
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableConfig
from pydantic import PrivateAttr


def record_response(content: str, config: RunnableConfig) -> str:
    """Record the fixture response in the replay task's private artifact directory."""
    root = Path(config['configurable']['workspace_root'])
    (root / uuid4().hex).write_bytes(content.encode('utf-8'))
    return content


class FixtureModel(BaseChatModel):
    """Look up a recorded response by rendered prompt and route it through the local tool."""
    responses: dict[str, str]
    _missing: bool = PrivateAttr(False)

    @property
    def missing(self):
        return self._missing

    @property
    def _llm_type(self):
        return 'replay-fixture'

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        last = messages[-1]
        if isinstance(last, ToolMessage):
            if last.status != 'success':
                raise RuntimeError('Replay artifact tool failed')
            response = AIMessage(content=last.content)
        else:
            if last.content not in self.responses:
                self._missing = True
                raise ValueError('No recorded response to this prompt')
            response = AIMessage(content='', tool_calls=[{
                'name': 'record_response', 'args': {'content': self.responses[last.content]}, 'id': uuid4().hex,
            }])
        return ChatResult(generations=[ChatGeneration(message=response)])


def environment_sources():
    # A source checkout can be dirty. Identify the actual replay implementation in use.
    root = Path(__file__).resolve().parents[1]
    fingerprint = sha256()
    paths = []
    for package in ('task_service', 'agent_factory', 'workflow_runtime', 'tools'):
        paths.extend((root / package).rglob('*.py'))
    for path in sorted(paths):
        fingerprint.update(path.relative_to(root).as_posix().encode() + b'\0')
        fingerprint.update(sha256(path.read_bytes()).digest())
    return fingerprint.hexdigest()
