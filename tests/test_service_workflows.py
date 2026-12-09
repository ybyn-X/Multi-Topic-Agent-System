"""Tests for trusted multi-node workflow module registration in task_service (OBS-03)."""
import asyncio
import json

from aiohttp.test_utils import TestClient, TestServer
import pytest

from task_service.__main__ import application
from task_service.reload_boundary import SETTING_BOUNDARIES, read_settings
from tests.test_deployment import write_agent_and_topic
from workflow_runtime import EdgeSpec, InputBinding, NodeSpec, RouteDecision, WorkflowDefinition


AUTH = {"Authorization": "Bearer obs03-test-token"}


def _branch_join_workflow(topic="order-flow", *, suffix="v1"):
    triage = NodeSpec(
        "triage", "shipping",
        input_adapter=lambda inputs: {"messages": [("user", inputs["text"])]},
        output_adapter=lambda state: {"route": "express", "summary": state["messages"][-1].content},
        input_bindings=(InputBinding("text", "text"),),
        output_fields=("route", "summary"),
    )
    express = NodeSpec(
        "express", "general",
        input_adapter=lambda inputs: {"messages": [("user", f"express:{inputs['summary']}")]},
        output_adapter=lambda state: {"answer": f"express:{state['messages'][-1].content}"},
        input_bindings=(InputBinding("summary", "summary", source_node="triage"),),
        output_fields=("answer",),
    )
    standard = NodeSpec(
        "standard", "general",
        input_adapter=lambda inputs: {"messages": [("user", f"standard:{inputs['summary']}")]},
        output_adapter=lambda state: {"answer": f"standard:{state['messages'][-1].content}"},
        input_bindings=(InputBinding("summary", "summary", source_node="triage"),),
        output_fields=("answer",),
    )
    join = NodeSpec(
        "join", "shipping",
        input_adapter=lambda inputs: {"messages": [("user", f"{suffix}:{inputs['answer']}")]},
        output_adapter=lambda state: {"final": f"{suffix}:{state['messages'][-1].content}"},
        input_bindings=(
            InputBinding("answer", "answer", source_node="express"),
            InputBinding("answer", "answer", source_node="standard"),
        ),
        output_fields=("final",),
        merge_rules={"answer": lambda values: values[0]},
    )
    edges = (
        EdgeSpec("triage", "express", condition=lambda out: RouteDecision(out["route"] == "express", "express")),
        EdgeSpec("triage", "standard", condition=lambda out: RouteDecision(out["route"] == "standard", "standard")),
        EdgeSpec("express", "join"),
        EdgeSpec("standard", "join"),
    )
    return WorkflowDefinition(
        topic,
        {"text": str},
        (triage, express, standard, join),
        lambda outputs: outputs["join"],
        edges=edges,
    )


DIRECT_WORKFLOW = _branch_join_workflow("order-flow", suffix="direct")


def workflow_factory():
    return [_branch_join_workflow("factory-flow", suffix="factory")]


def conflict_with_topic_factory():
    return _branch_join_workflow("shipping")


def duplicate_topic_factory():
    return [_branch_join_workflow("dup-flow"), _branch_join_workflow("dup-flow")]


def unknown_agent_factory():
    bad = NodeSpec(
        "step", "nonexistent-agent",
        input_adapter=lambda inputs: {"messages": [("user", inputs["text"])]},
        output_adapter=lambda state: {"answer": state["messages"][-1].content},
        input_bindings=(InputBinding("text", "text"),),
        output_fields=("answer",),
    )
    return WorkflowDefinition("bad-agent-flow", {"text": str}, (bad,), lambda outputs: outputs["step"])


def cyclic_graph_factory():
    a = NodeSpec(
        "a", "shipping",
        input_adapter=lambda inputs: {"messages": [("user", inputs["text"])]},
        output_adapter=lambda state: {"x": state["messages"][-1].content},
        input_bindings=(InputBinding("text", "text"),),
        output_fields=("x",),
    )
    b = NodeSpec(
        "b", "general",
        input_adapter=lambda inputs: {"messages": [("user", inputs["x"])]},
        output_adapter=lambda state: {"y": state["messages"][-1].content},
        input_bindings=(InputBinding("x", "x", source_node="a"),),
        output_fields=("y",),
    )
    return WorkflowDefinition(
        "cyclic-flow",
        {"text": str},
        (a, b),
        lambda outputs: outputs["b"],
        edges=(EdgeSpec("a", "b"), EdgeSpec("b", "a")),
    )


def secret_raising_factory():
    raise RuntimeError("secret-dsn=postgres://user:pass@db.local/prod")


def test_workflow_modules_settings_validation(tmp_path):
    assert SETTING_BOUNDARIES["workflow_modules"] == "reloadable"
    cfg = tmp_path / "service.toml"
    cfg.write_text(
        'default_topic = "shipping"\n'
        'state_dir = "state"\n'
        f'workflow_modules = ["{__name__}:DIRECT_WORKFLOW", "{__name__}:workflow_factory"]\n',
        encoding="utf-8",
    )
    settings = read_settings(cfg)
    assert settings.workflow_modules == (f"{__name__}:DIRECT_WORKFLOW", f"{__name__}:workflow_factory")

    for bad_line in (
        'workflow_modules = "pkg.mod:fn"',
        'workflow_modules = ["missing_colon"]',
        'workflow_modules = ["pkg.mod:not valid"]',
        'workflow_modules = ["123bad:fn"]',
    ):
        cfg.write_text(f'default_topic = "shipping"\nstate_dir = "state"\n{bad_line}\n', encoding="utf-8")
        with pytest.raises(ValueError):
            read_settings(cfg)


def test_multi_node_workflow_registration_topology_execution_and_reload(tmp_path, monkeypatch):
    monkeypatch.setenv("TASK_API_TOKEN", "obs03-test-token")
    config = tmp_path / "config"
    write_agent_and_topic(config, "shipping", version="v1")
    write_agent_and_topic(config, "general", version="v1")
    (config / "routes.toml").write_text(
        '[[rules]]\nid = "route-order"\npriority = 10\ntopic = "order-flow"\nprefix = "订单:"\n',
        encoding="utf-8",
    )
    service_toml = tmp_path / "service.toml"
    service_toml.write_text(
        'default_topic = "shipping"\n'
        'config_dir = "config"\n'
        'state_dir = "state"\n'
        f'workflow_modules = ["{__name__}:DIRECT_WORKFLOW"]\n',
        encoding="utf-8",
    )

    async def exercise():
        app, _ = application(service_toml)
        async with TestClient(TestServer(app)) as client:
            topics = await (await client.get("/topics", headers=AUTH)).json()
            assert set(topics["topics"]) == {"shipping", "general", "order-flow"}
            assert topics["default_topic"] == "shipping"
            assert topics["revision"] == 1

            agents = await (await client.get("/agents", headers=AUTH)).json()
            assert {a["name"] for a in agents["agents"]} == {"shipping", "general"}

            status_data = await (await client.get("/status", headers=AUTH)).json()
            assert status_data["agent_count"] == 2
            assert status_data["topic_count"] == 3
            assert "order-flow" in status_data["topics_summary"]

            graph_resp = await client.get("/topics/order-flow/graph", headers=AUTH)
            assert graph_resp.status == 200
            graph = await graph_resp.json()
            assert graph["topic"] == "order-flow"
            assert [node["node_key"] for node in graph["nodes"]] == ["triage", "express", "standard", "join"]
            assert len(graph["edges"]) == 4
            assert sum(1 for edge in graph["edges"] if edge["conditional"]) == 2
            assert "api_key" not in json.dumps(graph)

            # Client cannot specify module paths in POST /tasks.
            bad_req = await client.post("/tasks", headers=AUTH, json={"text": "hi", "workflow_modules": ["x:y"]})
            assert bad_req.status == 400
            assert (await bad_req.json())["error"] == "EXPECTED_TEXT"

            # Rule-routed multi-node execution to terminal succeeded state.
            submit_resp = await client.post("/tasks", headers=AUTH, json={"text": "订单:加急发货"})
            assert submit_resp.status == 202
            submitted = await submit_resp.json()
            assert submitted["topic"] == "order-flow"
            assert submitted["route"] == {"mode": "rule", "rule_id": "route-order", "topic": "order-flow"}

            record = None
            for _ in range(100):
                record = await (await client.get(f"/tasks/{submitted['task_id']}", headers=AUTH)).json()
                if record["status"] in ("succeeded", "failed", "interrupted"):
                    break
                await asyncio.sleep(0.05)
            assert record["status"] == "succeeded"
            assert record["result"]["final"].startswith("direct:")
            assert {node["node_key"] for node in record["nodes"]} == {"triage", "express", "join"}

            # Invalid reload (secret-raising factory, conflict, cycle, unknown agent) rejects cleanly without leaking.
            for bad_ref in (
                f"{__name__}:secret_raising_factory",
                f"{__name__}:conflict_with_topic_factory",
                f"{__name__}:duplicate_topic_factory",
                f"{__name__}:unknown_agent_factory",
                f"{__name__}:cyclic_graph_factory",
                "nonexistent_pkg_xyz:missing",
            ):
                service_toml.write_text(
                    'default_topic = "shipping"\n'
                    'config_dir = "config"\n'
                    'state_dir = "state"\n'
                    f'workflow_modules = ["{bad_ref}"]\n',
                    encoding="utf-8",
                )
                reload_resp = await client.post("/admin/reload", headers=AUTH)
                assert reload_resp.status == 400
                reload_body = await reload_resp.json()
                assert reload_body["reloaded"] is False
                assert reload_body["error"] == "RELOAD_REJECTED"
                assert reload_body["revision"] == 1
                serialized = json.dumps(reload_body)
                assert "postgres://" not in serialized
                assert "secret-dsn" not in serialized
                assert "Traceback" not in serialized

                # Previous snapshot remains intact and executable.
                still_topics = await (await client.get("/topics", headers=AUTH)).json()
                assert "order-flow" in still_topics["topics"]
                still_graph = await client.get("/topics/order-flow/graph", headers=AUTH)
                assert still_graph.status == 200

            # Valid reload adding factory-produced multi-node workflow succeeds.
            (config / "routes.toml").unlink()
            service_toml.write_text(
                'default_topic = "shipping"\n'
                'config_dir = "config"\n'
                'state_dir = "state"\n'
                f'workflow_modules = ["{__name__}:DIRECT_WORKFLOW", "{__name__}:workflow_factory"]\n',
                encoding="utf-8",
            )
            ok_reload = await client.post("/admin/reload", headers=AUTH)
            assert ok_reload.status == 200
            ok_body = await ok_reload.json()
            assert ok_body["reloaded"] is True
            assert ok_body["revision"] == 2
            assert ok_body["restart_required"] == []
            assert set(ok_body["agents"]) == {"shipping", "general"}

            new_topics = await (await client.get("/topics", headers=AUTH)).json()
            assert set(new_topics["topics"]) == {"shipping", "general", "order-flow", "factory-flow"}

            explicit_resp = await client.post("/tasks", headers=AUTH, json={"text": "普通件", "topic": "factory-flow"})
            assert explicit_resp.status == 202
            explicit_job = await explicit_resp.json()
            assert explicit_job["topic"] == "factory-flow"

    asyncio.run(exercise())


def test_startup_fails_on_invalid_workflow_module(tmp_path, monkeypatch):
    monkeypatch.setenv("TASK_API_TOKEN", "obs03-test-token")
    config = tmp_path / "config"
    write_agent_and_topic(config, "shipping", version="v1")
    write_agent_and_topic(config, "general", version="v1")
    service_toml = tmp_path / "service.toml"
    service_toml.write_text(
        'default_topic = "shipping"\n'
        'config_dir = "config"\n'
        'state_dir = "state"\n'
        f'workflow_modules = ["{__name__}:conflict_with_topic_factory"]\n',
        encoding="utf-8",
    )

    async def start_and_fail():
        app, _ = application(service_toml)
        with pytest.raises(ValueError, match="Duplicate topic"):
            async with TestClient(TestServer(app)):
                pass

    asyncio.run(start_and_fail())
