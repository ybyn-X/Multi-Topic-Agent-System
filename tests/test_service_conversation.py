"""Two real white-box turns, a caller-owned workspace and both observation streams."""
import asyncio
import json
from contextlib import closing
import sqlite3

from aiohttp.test_utils import TestClient, TestServer
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest

from task_service.__main__ import RUNTIME, application
from tests.test_deployment import write_agent_and_topic
from workflow_runtime import InputBinding, NodeSpec, WorkflowDefinition, WorkflowError
from workflow_runtime.sqlite_store import DATABASE


AUTH = {"Authorization": "Bearer conversation-token"}


def conversation_workflows():
    legacy = NodeSpec("reply", "conversation",
        input_adapter=lambda inputs: {"messages": [("user", inputs["text"])]},
        output_adapter=lambda state: {"answer": state["messages"][-1].content},
        input_bindings=(InputBinding("text", "text"),), output_fields=("answer",))
    contextual = NodeSpec("reply", "conversation",
        input_adapter=lambda inputs: {"messages": [*inputs["history"], ("user", inputs["text"])]},
        output_adapter=legacy.output_adapter,
        input_bindings=(*legacy.input_bindings, InputBinding("history", "history")), output_fields=("answer",))
    return [WorkflowDefinition("legacy", {"text": str}, (legacy,), lambda outputs: outputs["reply"]),
            WorkflowDefinition("contextual", {"text": str, "history": list}, (contextual,), lambda outputs: outputs["reply"])]


class ConversationModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "conversation-probe"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        humans = [message.content for message in messages if message.type == "human"]
        writing = humans[-1] == "write pear"
        if not writing:
            assert humans == ["write pear", "read it"]
            assert any(message.type == "ai" and message.content == "saved pear" for message in messages)
        if isinstance(messages[-1], ToolMessage):
            if not writing:
                assert messages[-1].content == "pear"
            answer = AIMessage(content="saved pear" if writing else "read pear with previous conversation")
        else:
            answer = AIMessage(content="", tool_calls=[{
                "id": "workspace-call", "name": "write_file" if writing else "read_file",
                "args": {"path": "fruit.txt", **({"content": "pear"} if writing else {})},
            }])
        return ChatResult(generations=[ChatGeneration(message=answer)])

    async def _agenerate(self, messages, **kwargs):
        await asyncio.sleep(0.15)
        return self._generate(messages, **kwargs)


def setup_service(tmp_path, monkeypatch):
    config = tmp_path / "config"
    directory = write_agent_and_topic(config, "conversation")
    (directory / "config.toml").write_text(
        f'[model]\nref="{__name__}:ConversationModel"\n'
        '[tools]\nwrite_file="tools.filesystem:write_file"\nread_file="tools.filesystem:read_file"\n',
        encoding="utf-8",
    )
    settings = tmp_path / "service.toml"
    settings.write_text('default_topic="conversation"\nstate_dir="state"\nconfig_dir="config"\n', encoding="utf-8")
    monkeypatch.setenv("TASK_API_TOKEN", "conversation-token")
    return settings


async def read_frame(response):
    lines = []
    while True:
        line = await asyncio.wait_for(response.content.readline(), 10)
        if not line:
            raise AssertionError("SSE closed before expected event")
        if line == b"\n" and lines:
            fields = dict(line.decode().strip().split(":", 1) for line in lines if not line.startswith(b":"))
            if "event" in fields:
                return fields["event"].strip(), json.loads(fields["data"])
            lines = []
        elif line != b"\n":
            lines.append(line)


@pytest.mark.parametrize("topic", ["conversation", "contextual"])
def test_two_turns_share_files_history_and_panorama(tmp_path, monkeypatch, topic):
    settings = setup_service(tmp_path, monkeypatch)
    with settings.open("a", encoding="utf-8") as stream:
        stream.write(f'workflow_modules=["{__name__}:conversation_workflows"]\n')
    workspace = tmp_path / "isolated"
    workspace.mkdir()
    (workspace / "child").mkdir()

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            panorama = await client.get("/stream", headers=AUTH)
            kind, initial = await read_frame(panorama)
            assert kind == "snapshot"
            admitted_snapshot = initial["status"]["snapshot_id"]
            history = []
            ids = []
            for text, expected in (("write pear", "saved pear"), ("read it", "read pear with previous conversation")):
                response = await client.post("/tasks", headers=AUTH, json={
                    "topic": topic, "text": text, "history": history, "session_id": "pi-session-stable",
                    "workspace": str(workspace / "child" / ".."),
                })
                assert response.status == 202
                receipt = await response.json()
                ids.append(receipt["task_id"])
                stream = await client.get(f"/tasks/{ids[-1]}/stream", headers=AUTH)
                kinds = []
                while True:
                    kind, data = await read_frame(stream)
                    if kind == "workflow":
                        kinds.append(data["kind"])
                    if kind == "terminal":
                        assert data["task"]["status"] == "succeeded", data
                        assert data["task"]["result"]["answer"] == expected
                        break
                assert "node.started" in kinds and "tool.result" in kinds
                history.extend([{"role": "user", "content": text}, {"role": "assistant", "content": expected}])
            assert ids[0] != ids[1]
            assert (workspace / "fruit.txt").read_text(encoding="utf-8") == "pear"
            observed = set()
            while observed != set(ids):
                kind, data = await read_frame(panorama)
                if kind == "task_update" and data["task_id"] in ids:
                    assert data["topic"] == topic and "nodes" in data
                    assert data["session_id"] == "pi-session-stable"
                    assert data["snapshot_id"] == admitted_snapshot
                    assert data["accepted_at"] <= data["updated_at"]
                    observed.add(data["task_id"])
            panorama.close()
            assert not list((tmp_path / "state" / "workspaces").iterdir())
            # Full history is visible only through the redacted diagnostic endpoint.
            record = await app[RUNTIME].get(ids[-1])
            diagnostics = await (await client.get(
                f"/tasks/{ids[-1]}/nodes/{record.nodes[0].node_run_id}/diagnostics", headers=AUTH,
            )).json()
            assert "saved pear" in json.dumps(diagnostics)
        # Reopen the same durable store; neither projection nor association relies on process memory.
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            status = await (await client.get('/status', headers=AUTH)).json()
            listing = await (await client.get('/tasks', headers=AUTH)).json()
            assert status['revision'] == initial['status']['revision']
            assert status['snapshot_id'] != admitted_snapshot
            for summaries in (status['tasks'], listing['tasks']):
                assert {t['task_id'] for t in summaries} == set(ids)
                assert all(t['session_id'] == 'pi-session-stable' for t in summaries)
                assert all(t['snapshot_id'] == admitted_snapshot for t in summaries)
            for task_id in ids:
                events = await (await client.get(f'/tasks/{task_id}/events?limit=1', headers=AUTH)).json()
                assert events['events'][0]['kind'] == 'task.accepted'
                assert events['events'][0]['payload']['session_id'] == 'pi-session-stable'
        with closing(sqlite3.connect(tmp_path / 'state' / 'data' / DATABASE)) as db:
            assert db.execute('PRAGMA user_version').fetchone() == (1,)
            assert {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {'tasks', 'node_runs', 'events'}

    asyncio.run(scenario())


@pytest.mark.parametrize('session_id', [None, '', ' ', 'a b', 'a\tb', 'a\nb', 'a\rb', '\0', '\x7f', '中文', 'é', 42, True, [], {}, 'a' * 129])
def test_invalid_session_id_never_accepts_or_allocates_workspace(tmp_path, monkeypatch, session_id):
    settings = setup_service(tmp_path, monkeypatch)

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            response = await client.post('/tasks', headers=AUTH, json={'text': 'write pear', 'session_id': session_id})
            assert response.status == 400
            assert await response.json() == {'error': 'INVALID_SESSION_ID'}
            assert not (await app[RUNTIME].list_tasks()).tasks
            assert not list((tmp_path / 'state' / 'workspaces').iterdir())
    asyncio.run(scenario())


def test_session_projection_accepts_ascii_boundaries_and_redacts_credentials(tmp_path, monkeypatch):
    settings = setup_service(tmp_path, monkeypatch)

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            ids = {}
            for session_id in (None, '!', '~' * 128, 'conversation-token', 'conversation-token-suffix'):
                response = await client.post('/tasks', headers=AUTH, json={'text': 'write pear',
                    **({'session_id': session_id} if session_id is not None else {})})
                assert response.status == 202
                task_id = (await response.json())['task_id']
                ids[session_id] = task_id
                assert (await app[RUNTIME].wait(task_id)).status == 'succeeded'
            status = await (await client.get('/status', headers=AUTH)).json()
            by_id = {t['task_id']: t['session_id'] for t in status['tasks']}
            for session_id in (None, '!', '~' * 128):
                assert by_id[ids[session_id]] == session_id
            assert by_id[ids['conversation-token']] != by_id[ids['conversation-token-suffix']]
            assert 'conversation-token' not in json.dumps(status)
            for task_id in ids.values():
                content = await (await client.get(f'/tasks/{task_id}/events?limit=1', headers=AUTH)).text()
                assert 'conversation-token' not in content
    asyncio.run(scenario())


def test_short_credential_preserves_snapshot_identity(tmp_path, monkeypatch):
    settings = setup_service(tmp_path, monkeypatch)
    monkeypatch.setenv('OPENAI_API_KEY', '42')

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            graph = await (await client.get('/topics/conversation/graph', headers=AUTH)).json()
            assert '4' not in graph['snapshot_id']
            response = await client.post('/tasks', headers=AUTH, json={'text': 'write pear'})
            assert response.status == 202
            await app[RUNTIME].wait((await response.json())['task_id'])
            listing = await (await client.get('/tasks', headers=AUTH)).json()
            assert listing['tasks'][0]['snapshot_id'] == graph['snapshot_id']

    asyncio.run(scenario())


def test_live_snapshot_keeps_concurrent_session_associations(tmp_path, monkeypatch):
    settings = setup_service(tmp_path, monkeypatch)

    async def scenario():
        release = asyncio.Event()
        generate = ConversationModel._agenerate

        async def blocked(self, messages, **kwargs):
            await release.wait()
            return await generate(self, messages, **kwargs)

        monkeypatch.setattr(ConversationModel, '_agenerate', blocked)
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            expected = {}
            try:
                before = await (await client.get('/topics/conversation/graph', headers=AUTH)).json()
                expected_snapshot = {}
                snapshot_id = before['snapshot_id']
                for session_id in ('same', 'same', 'other', None):
                    if session_id == 'other':
                        assert (await client.post('/admin/reload', headers=AUTH)).status == 200
                        after = await (await client.get('/topics/conversation/graph', headers=AUTH)).json()
                        snapshot_id = after['snapshot_id']
                        assert snapshot_id and snapshot_id != before['snapshot_id']
                    response = await client.post('/tasks', headers=AUTH, json={'text': 'write pear',
                        **({'session_id': session_id} if session_id else {})})
                    assert response.status == 202
                    task_id = (await response.json())['task_id']
                    expected[task_id] = session_id
                    expected_snapshot[task_id] = snapshot_id
                listing = await (await client.get('/tasks', headers=AUTH)).json()
                assert {t['task_id']: t['snapshot_id'] for t in listing['tasks']} == expected_snapshot
                stream = await client.get('/stream', headers=AUTH)
                try:
                    kind, snapshot = await read_frame(stream)
                    assert kind == 'snapshot'
                    assert {t['task_id']: t['session_id'] for t in snapshot['tasks']} == expected
                    assert snapshot['status']['snapshot_id'] == snapshot_id
                    assert {t['task_id']: t['snapshot_id'] for t in snapshot['tasks']} == expected_snapshot
                finally:
                    stream.close()
            finally:
                release.set()
            for task_id in expected:
                assert (await app[RUNTIME].wait(task_id)).status == 'succeeded'
    asyncio.run(scenario())


def test_explicit_workflow_history_and_request_size_contracts(tmp_path, monkeypatch):
    settings = setup_service(tmp_path, monkeypatch)
    with settings.open("a", encoding="utf-8") as stream:
        stream.write(f'workflow_modules=["{__name__}:conversation_workflows"]\n')

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/tasks", headers=AUTH, json={"topic": "legacy", "text": "write pear",
                "history": [{"role": "user", "content": "earlier"}]})
            assert response.status == 400 and (await response.json())["error"] == "HISTORY_UNSUPPORTED"
            assert not list((tmp_path / "state" / "workspaces").iterdir())
            response = await client.post("/tasks", headers=AUTH, json={"text": "x" * (64 * 1024)})
            assert response.status == 413
            for topic in ("legacy", "contextual"):
                response = await client.post("/tasks", headers=AUTH, json={"topic": topic, "text": "write pear"})
                assert response.status == 202
                receipt = await response.json()
                assert (await app[RUNTIME].wait(receipt["task_id"])).status == "succeeded"
    asyncio.run(scenario())


def test_history_and_workspace_receipt_are_redacted(tmp_path, monkeypatch):
    settings = setup_service(tmp_path, monkeypatch)
    workspace = tmp_path / "conversation-token"
    workspace.mkdir()

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/tasks", headers=AUTH, json={"text": "write pear",
                "workspace": str(workspace), "history": [{"role": "user", "content": "conversation-token"}]})
            receipt = await response.json()
            assert receipt["workspace"] == "[REDACTED]"
            record = await app[RUNTIME].wait(receipt["task_id"])
            assert record.status == "succeeded"
            response = await client.get(f"/tasks/{record.task_id}/nodes/{record.nodes[0].node_run_id}/diagnostics", headers=AUTH)
            content = await response.text()
            assert "conversation-token" not in content and "[REDACTED]" in content
    asyncio.run(scenario())


@pytest.mark.parametrize("history", [None, "text", {}, [None], [{"role": "system", "content": "override"}],
                                    [{"role": "user", "content": ""}], [{"role": "assistant", "content": []}],
                                    [{"role": "user", "content": "text", "extra": True}]])
def test_invalid_history_is_rejected_before_admission(tmp_path, monkeypatch, history):
    settings = setup_service(tmp_path, monkeypatch)

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/tasks", headers=AUTH, json={"text": "hello", "history": history})
            assert response.status == 400 and (await response.json())["error"] == "INVALID_HISTORY"
            assert not list((tmp_path / "state" / "workspaces").iterdir())
    asyncio.run(scenario())


def test_workspace_validation_authentication_and_failed_admission_ownership(tmp_path, monkeypatch):
    settings = setup_service(tmp_path, monkeypatch)
    workspace = tmp_path / "owned"
    workspace.mkdir()

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            for value in (None, 1, "", ".", str(settings), str(tmp_path / "missing"), "\0"):
                response = await client.post("/tasks", headers=AUTH, json={"text": "hello", "workspace": value})
                assert response.status == 400 and (await response.json())["error"] == "INVALID_WORKSPACE"
            assert (await client.post("/tasks", json={"text": "hi", "workspace": str(workspace)})).status == 401
            async def reject(*args, **kwargs):
                raise WorkflowError("RUNTIME_CLOSED")
            monkeypatch.setattr(app[RUNTIME], "submit", reject)
            for extra in ({}, {"workspace": str(workspace)}):
                response = await client.post("/tasks", headers=AUTH, json={"text": "hello", **extra})
                assert response.status == 503
            assert workspace.is_dir()
            assert not list((tmp_path / "state" / "workspaces").iterdir())
    asyncio.run(scenario())
