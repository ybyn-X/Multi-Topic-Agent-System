"""Declarative Topic admission, graph validation and atomic reload contracts."""
import asyncio
from contextlib import ExitStack

import pytest
from aiohttp.test_utils import TestClient, TestServer
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from task_service.__main__ import RUNTIME, application
from task_service.registry import _load_topic, prepare_snapshot
from tests.test_deployment import SnapshotModel, write_agent


class EchoModel(SnapshotModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=messages[-1].content))])


TOPIC = '''topic = "draft-review"
result_node = "review"
[input_fields]
text = "str"
[[nodes]]
key = "draft"
agent = "shipping"
input_bindings = [{name="text", field="text"}]
output_fields = ["draft"]
prompt_template = "draft:{text}"
[[nodes]]
key = "review"
agent = "shipping"
input_bindings = [{name="draft", field="draft", source_node="draft"}]
output_fields = ["answer"]
prompt_template = "review:{draft}"
[[edges]]
source = "draft"
target = "review"
'''
AUTH = {"Authorization": "Bearer topic-contract-token"}


def topic_config(tmp_path):
    config = tmp_path / "config"
    directory = write_agent(config, "shipping")
    (directory / "config.toml").write_text(f'[model]\nref = "{__name__}:EchoModel"\n', encoding="utf-8")
    (config / "topics").mkdir()
    return config


def write_topic(config, content=TOPIC):
    path = config / "topics" / "draft-review.toml"
    path.write_text(content, encoding="utf-8")
    return path


def test_agents_without_topics_and_atomic_topic_reload(tmp_path, monkeypatch):
    config = topic_config(tmp_path)
    settings = tmp_path / "service.toml"
    settings.write_text('state_dir="state"\nconfig_dir="config"\n', encoding="utf-8")
    monkeypatch.setenv("TASK_API_TOKEN", "topic-contract-token")

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            assert len((await (await client.get("/agents", headers=AUTH)).json())["agents"]) == 1
            assert await (await client.get("/topics", headers=AUTH)).json() == {
                "topics": [], "default_topic": None, "revision": 1,
            }
            response = await client.post("/tasks", headers=AUTH, json={"text": "hello"})
            assert response.status == 400
            assert await response.json() == {"error": "NO_TOPICS_CONFIGURED"}
            path = write_topic(config)
            settings.write_text('state_dir="state"\nconfig_dir="config"\ndefault_topic="draft-review"\n', encoding="utf-8")
            response = await client.post("/admin/reload", headers=AUTH)
            assert response.status == 200
            assert (await response.json())["revision"] == 2
            graph = await (await client.get("/topics/draft-review/graph", headers=AUTH)).json()
            assert [n["node_key"] for n in graph["nodes"]] == ["draft", "review"]
            assert graph["edges"] == [{"source": "draft", "target": "review", "conditional": False}]
            accepted = await (await client.post("/tasks", headers=AUTH, json={"text": "hello"})).json()
            result = await app[RUNTIME].wait(accepted["task_id"])
            assert result.status == "succeeded"
            assert result.result == {"answer": "review:draft:hello"}
            path.write_text(TOPIC.replace("review:{draft}", "updated:{draft}"), encoding="utf-8")
            assert (await client.post("/admin/reload", headers=AUTH)).status == 200
            accepted = await (await client.post("/tasks", headers=AUTH, json={"text": "next"})).json()
            assert (await app[RUNTIME].wait(accepted["task_id"])).result == {"answer": "updated:draft:next"}
            path.write_text("invalid toml = [", encoding="utf-8")
            rejected = await client.post("/admin/reload", headers=AUTH)
            assert rejected.status == 400
            assert (await rejected.json())["error"] == "RELOAD_REJECTED"
            assert (await (await client.get("/topics", headers=AUTH)).json())["revision"] == 3
            accepted = await (await client.post("/tasks", headers=AUTH, json={"text": "retained"})).json()
            assert (await app[RUNTIME].wait(accepted["task_id"])).result == {"answer": "updated:draft:retained"}
    asyncio.run(scenario())


@pytest.mark.parametrize("content", [
    TOPIC.replace('result_node = "review"\n', ""),
    TOPIC.replace('result_node = "review"', 'result_node = "missing"'),
    TOPIC.replace('input_bindings = [{name="text", field="text"}]\n', ""),
    TOPIC.replace('output_fields = ["draft"]\n', ""),
    TOPIC.replace('prompt_template = "draft:{text}"\n', ""),
    TOPIC.replace('agent = "shipping"', 'agent = "missing"'),
    TOPIC.replace('key = "review"', 'key = "draft"'),
    TOPIC.replace('[[edges]]\nsource = "draft"\ntarget = "review"\n', ""),
    TOPIC.replace('source = "draft"\ntarget = "review"', 'source = "review"\ntarget = "draft"'),
    TOPIC.replace('draft:{text}', 'draft:{unknown}'),
    TOPIC.replace('draft:{text}', 'draft:{text.__class__}'),
    TOPIC.replace('text = "str"', 'text = "unknown_type"'),
    TOPIC.replace('output_fields = ["draft"]', 'output_fields = []'),
    TOPIC.replace('output_fields = ["draft"]', 'output_fields = ["draft", "draft"]'),
    TOPIC.replace('draft:{text}', 'draft without input'),
    TOPIC.replace('draft:{text}', 'draft:{text!r}'),
    TOPIC.replace('prompt_template = "draft:{text}"', 'prompt_template = "draft:{text}"\nhistory_binding = "missing"'),
    TOPIC.replace('prompt_template = "draft:{text}"', 'prompt_template = "draft:{text}"\nhistory_binding = "text"'),
])
def test_invalid_topic_rejected_during_snapshot(tmp_path, content):
    config = topic_config(tmp_path)
    write_topic(config, content)
    with ExitStack() as lifetime, pytest.raises(ValueError):
        prepare_snapshot(config, "draft-review", 1, lifetime)


def test_duplicate_topics_and_unknown_default_rejected(tmp_path):
    config = topic_config(tmp_path)
    write_topic(config)
    with ExitStack() as lifetime, pytest.raises(ValueError, match="Default topic"):
        prepare_snapshot(config, "shipping", 1, lifetime)
    (config / "topics" / "duplicate.toml").write_text(TOPIC, encoding="utf-8")
    with ExitStack() as lifetime, pytest.raises(ValueError, match="topic"):
        prepare_snapshot(config, "draft-review", 1, lifetime)


def test_no_default_topic_requires_explicit_selection(tmp_path, monkeypatch):
    config = topic_config(tmp_path)
    write_topic(config)
    settings = tmp_path / "service.toml"
    settings.write_text('state_dir="state"\nconfig_dir="config"\n', encoding="utf-8")
    monkeypatch.setenv("TASK_API_TOKEN", "topic-contract-token")

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/tasks", headers=AUTH, json={"text": "hello"})
            assert response.status == 400
            assert await response.json() == {"error": "NO_DEFAULT_TOPIC"}
            assert not list((tmp_path / "state/workspaces").iterdir())
            response = await client.post("/tasks", headers=AUTH, json={"text": "hello", "topic": "draft-review"})
            assert response.status == 202
    asyncio.run(scenario())


def test_multiple_output_fields_require_exact_json_keys(tmp_path):
    config = topic_config(tmp_path)
    path = write_topic(config, TOPIC.replace('output_fields = ["answer"]', 'output_fields = ["answer", "notes"]'))
    node = _load_topic(path).nodes[-1]
    assert node.output_adapter({"messages": [AIMessage(content='{ "answer": "ok", "notes": [1] }')]}) == {"answer": "ok", "notes": [1]}
    for content in ('not json', '[1]', '{"answer":"missing notes"}', '{"answer":"ok","notes":[],"extra":1}'):
        with pytest.raises(ValueError):
            node.output_adapter({"messages": [AIMessage(content=content)]})


@pytest.mark.parametrize("change", ["add", "delete", "edit"])
def test_topic_edits_during_validation_reject_snapshot(tmp_path, monkeypatch, change):
    from agent_factory import AgentFactory
    config = topic_config(tmp_path)
    path = write_topic(config)
    original = AgentFactory.create

    def mutate(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if change == "add":
            (path.parent / "added.toml").write_text(TOPIC.replace('"draft-review"', '"added"'), encoding="utf-8")
        elif change == "delete":
            path.unlink()
        else:
            path.write_text(TOPIC.replace('review:{draft}', 'changed:{draft}'), encoding="utf-8")
        return result

    monkeypatch.setattr(AgentFactory, "create", mutate)
    with ExitStack() as lifetime, pytest.raises(ValueError, match="changed during reload"):
        prepare_snapshot(config, "draft-review", 1, lifetime)


def test_topic_may_share_agent_name_and_default_to_filename(tmp_path):
    config = topic_config(tmp_path)
    path = config / "topics/shipping.toml"
    path.write_text(TOPIC.replace('topic = "draft-review"\n', ''), encoding="utf-8")
    with ExitStack() as lifetime:
        snapshot = prepare_snapshot(config, "shipping", 1, lifetime)
        assert snapshot.names == snapshot.topics == ("shipping",)


def test_entirely_empty_configuration_can_start(tmp_path):
    with ExitStack() as lifetime:
        snapshot = prepare_snapshot(tmp_path / "empty", None, 1, lifetime)
        assert snapshot.names == snapshot.topics == ()
        assert snapshot.default_topic is None
