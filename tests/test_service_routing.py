"""HTTP routing compatibility, deterministic rules and transactional reload."""
import asyncio
from contextlib import ExitStack
import json
import logging
import shutil

from aiohttp.test_utils import TestClient, TestServer
import pytest

from agent_factory import AgentFactory
from task_service.__main__ import RUNTIME, application
from task_service.registry import prepare_snapshot
from task_service.routing import parse_rules
from tests.test_deployment import write_agent


@pytest.fixture
def service_files(tmp_path, monkeypatch):
    config = tmp_path / "config"
    write_agent(config, "shipping")
    write_agent(config, "general")
    settings = tmp_path / "service.toml"
    settings.write_text('agent="shipping"\nstate_dir="state"\nconfig_dir="config"\n', encoding="utf-8")
    monkeypatch.setenv("TASK_API_TOKEN", "private-token")
    return config, settings, {"Authorization": "Bearer private-token"}


async def submit(client, auth, body, expected):
    response = await client.post("/tasks", json=body, headers=auth)
    assert response.status == 202, await response.text()
    handle = await response.json()
    assert handle["route"] == expected
    assert handle["topic"] == expected["topic"]
    record = await client.server.app[RUNTIME].wait(handle["task_id"])
    assert record.status == "succeeded" and record.topic == expected["topic"]
    assert expected["topic"] + "-prompt-v1" in record.result["answer"]
    return handle


def test_explicit_routing_and_legacy_submission(service_files):
    config, settings, auth = service_files

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            await submit(client, auth, {"text": "hello"}, {"mode": "default", "topic": "shipping"})
            for fields in ({"agent": "general"}, {"topic": "general"}, {"agent": "general", "topic": "general"}):
                await submit(client, auth, {"text": "hello", **fields}, {"mode": "explicit", "topic": "general"})
            workspace = settings.parent / "state/workspaces"
            before = set(workspace.iterdir())
            cases = [({"agent": "missing"}, "UNKNOWN_TOPIC"), ({"topic": "missing"}, "UNKNOWN_TOPIC"),
                     ({"agent": "general", "topic": "shipping"}, "CONFLICTING_ROUTE"),
                     ({"agent": None}, "INVALID_ROUTE"), ({"topic": []}, "INVALID_ROUTE"),
                     ({"agent": ""}, "INVALID_ROUTE"), ({"extra": "value"}, "EXPECTED_TEXT")]
            for fields, code in cases:
                response = await client.post("/tasks", json={"text": "hello", **fields}, headers=auth)
                assert response.status == 400
                assert await response.json() == {"error": code}
            assert set(workspace.iterdir()) == before
            assert (await client.post("/tasks", json={"text": "hello", "agent": "general"})).status == 401

    asyncio.run(scenario())


def test_rule_reload_priority_matching_and_safe_logs(service_files, caplog):
    config, settings, auth = service_files
    caplog.set_level(logging.INFO, logger="task_service.__main__")
    rules = '''[[rules]]
id="prefix-first"
priority=10
agent="general"
prefix="ship"
[[rules]]
id="prefix-second"
priority=10
topic="shipping"
prefix="ship"
[[rules]]
id="keyword"
priority=20
topic="shipping"
keywords=["urgent", "priority"]
[[rules]]
id="private-token"
agent="general"
regex='order-[0-9]+'
'''

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            (config / "routes.toml").write_text(rules, encoding="utf-8")
            await submit(client, auth, {"text": "ship"}, {"mode": "default", "topic": "shipping"})
            response = await client.post("/admin/reload", headers=auth)
            assert response.status == 200 and (await response.json())["revision"] == 2
            for text, rule_id, topic in (("shipping", "prefix-first", "general"),
                                         ("ship urgent", "keyword", "shipping"),
                                         ("priority", "keyword", "shipping"),
                                         ("my order-123 private-input", "private-token", "general")):
                await submit(client, auth, {"text": text}, {"mode": "rule", "rule_id": rule_id, "topic": topic})
            await submit(client, auth, {"text": "SHIPPING"}, {"mode": "default", "topic": "shipping"})
            await submit(client, auth, {"text": "urgent", "agent": "general"}, {"mode": "explicit", "topic": "general"})
            (config / "routes.toml").unlink()
            assert (await client.post("/admin/reload", headers=auth)).status == 200
            await submit(client, auth, {"text": "shipping"}, {"mode": "default", "topic": "shipping"})

    asyncio.run(scenario())
    assert "mode=rule" in caplog.text and "target=general" in caplog.text
    assert "private-input" not in caplog.text and "private-token" not in caplog.text
    assert "rule_id=[REDACTED]" in caplog.text


@pytest.mark.parametrize("invalid", [
    '[[rules]]\nid="bad"\nagent="missing"\nprefix="x"',
    '[[rules]]\nid="bad"\nagent="general"\nregex="["',
    '[[rules]]\nid="bad"\nagent="general"\nprefix=""',
    '[[rules]]\nid="bad"\nagent="general"\nkeywords=[]',
    '[[rules]]\nid="bad"\nagent="general"\nkeywords=[1]',
    '[[rules]]\nid="bad"\nagent="general"\nprefix="x"\nregex="x"',
    '[[rules]]\nid="bad"\nagent="general"\nprefix="x"\npriority=true',
    '[[rules]]\nid="bad"\nagent="general"\ntopic="shipping"\nprefix="x"',
    '[[rules]]\nid="bad"\nagent="general"\nprefix="x"\nunknown=1',
    '[[rules]]\nid="bad"\nagent="general"',
    '[[rules]]\nid="bad"\nprefix="x"',
    '[[rules]]\nid="bad"\nagent="general"\nprefix="x"\n[[rules]]\nid="bad"\nagent="general"\nprefix="y"',
    'rules="bad"', 'unknown="private-secret"', '[private-secret',
])
def test_invalid_rules_reject_reload_and_keep_agent_and_route_snapshot(service_files, invalid):
    config, settings, auth = service_files
    (config / "routes.toml").write_text('[[rules]]\nid="original"\nagent="general"\nprefix="x"', encoding="utf-8")

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            (config / "routes.toml").write_text(invalid, encoding="utf-8")
            write_agent(config, "general", "v2")
            response = await client.post("/admin/reload", headers=auth)
            body = await response.json()
            assert response.status == 400 and body["revision"] == 1 and not body["reloaded"]
            assert "private-secret" not in json.dumps(body)
            await submit(client, auth, {"text": "x"}, {"mode": "rule", "rule_id": "original", "topic": "general"})

    asyncio.run(scenario())


def test_explicit_route_file_and_startup_config_dir_boundary(service_files):
    config, settings, auth = service_files
    custom = settings.parent / "custom.toml"
    custom.write_text('[[rules]]\nid="custom"\nagent="general"\nprefix="x"', encoding="utf-8")
    original = settings.read_text(encoding="utf-8")

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            settings.write_text(original + 'routes_file="custom.toml"\n', encoding="utf-8")
            response = await client.post("/admin/reload", headers=auth)
            assert response.status == 200 and (await response.json())["restart_required"] == []
            await submit(client, auth, {"text": "x"}, {"mode": "rule", "rule_id": "custom", "topic": "general"})
            custom.unlink()
            assert (await client.post("/admin/reload", headers=auth)).status == 400
            await submit(client, auth, {"text": "x"}, {"mode": "rule", "rule_id": "custom", "topic": "general"})
            (config / "routes.toml").write_text('[[rules]]\nid="original-dir"\nagent="general"\nprefix="y"', encoding="utf-8")
            settings.write_text(original.replace('config_dir="config"', 'config_dir="missing"'), encoding="utf-8")
            response = await client.post("/admin/reload", headers=auth)
            assert response.status == 200 and (await response.json())["restart_required"] == ["config_dir"]
            await submit(client, auth, {"text": "y"}, {"mode": "rule", "rule_id": "original-dir", "topic": "general"})

    asyncio.run(scenario())
    with ExitStack() as lifetime, pytest.raises(FileNotFoundError):
        prepare_snapshot(config, "shipping", 1, lifetime, routes_file=custom)


@pytest.mark.parametrize("initial_rules", [False, True])
def test_route_edits_during_snapshot_validation_are_rejected(service_files, monkeypatch, initial_rules):
    config, settings, auth = service_files
    path = config / "routes.toml"
    if initial_rules:
        path.write_text('rules=[]', encoding="utf-8")
    original = AgentFactory.create

    def edit_during_validation(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        path.write_text('[[rules]]\nid="changed"\nagent="general"\nprefix="x"', encoding="utf-8")
        return result

    monkeypatch.setattr(AgentFactory, "create", edit_during_validation)
    with ExitStack() as lifetime, pytest.raises(ValueError, match="changed during reload"):
        prepare_snapshot(config, "shipping", 1, lifetime)


def test_inflight_route_survives_target_removal_and_rule_replacement(service_files, monkeypatch):
    config, settings, auth = service_files
    path = config / "routes.toml"
    path.write_text('[[rules]]\nid="old"\nagent="general"\nprefix="x"', encoding="utf-8")

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            runtime = app[RUNTIME]
            accept = runtime.lifecycle.accept
            accepted, release = asyncio.Event(), asyncio.Event()

            async def pause(*args, **kwargs):
                await accept(*args, **kwargs)
                accepted.set()
                await asyncio.wait_for(release.wait(), 10)

            monkeypatch.setattr(runtime.lifecycle, "accept", pause)
            pending = asyncio.create_task(client.post("/tasks", json={"text": "x"}, headers=auth))
            try:
                await asyncio.wait_for(accepted.wait(), 5)
                shutil.rmtree(config / "agents/general")
                # Removing a referenced Agent cannot publish a partial registry.
                assert (await client.post("/admin/reload", headers=auth)).status == 400
                path.write_text('[[rules]]\nid="new"\nagent="shipping"\nprefix="x"', encoding="utf-8")
                response = await client.post("/admin/reload", headers=auth)
                assert response.status == 200 and (await response.json())["revision"] == 2
            finally:
                release.set()
            response = await pending
            assert response.status == 202
            old = await response.json()
            assert old["route"] == {"mode": "rule", "rule_id": "old", "topic": "general"}
            record = await runtime.wait(old["task_id"])
            assert record.status == "succeeded" and "general-prompt-v1" in record.result["answer"]
            await submit(client, auth, {"text": "x"}, {"mode": "rule", "rule_id": "new", "topic": "shipping"})

    asyncio.run(scenario())


def test_empty_rules_are_compatible():
    assert parse_rules(b"", ("shipping",)) == ()
    assert parse_rules(b"rules=[]", ("shipping",)) == ()
