"""Keep routing receipts and observation APIs consistent across a live reload."""
import asyncio
import json
import shutil

from aiohttp.test_utils import TestClient, TestServer

from task_service.__main__ import RUNTIME, application
from tests.test_deployment import write_agent_and_topic


def test_routed_admission_remains_observable_after_target_is_removed(tmp_path, monkeypatch):
    config = tmp_path / "config"
    write_agent_and_topic(config, "shipping")
    general = write_agent_and_topic(config, "general")
    rules = config / "routes.toml"

    def route(target):
        rules.write_text(
            f'[[rules]]\nid="{target}-prefix"\ntopic="{target}"\nprefix="route:"\n',
            encoding="utf-8",
        )

    route("general")
    settings = tmp_path / "service.toml"
    settings.write_text('default_topic="shipping"\nstate_dir="state"\nconfig_dir="config"\n', encoding="utf-8")
    monkeypatch.setenv("TASK_API_TOKEN", "integration-token")
    auth = {"Authorization": "Bearer integration-token"}

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            runtime = app[RUNTIME]
            accepted, release = asyncio.Event(), asyncio.Event()
            accept = runtime.lifecycle.accept

            async def pause_accept(*args, **kwargs):
                await accept(*args, **kwargs)
                accepted.set()
                await asyncio.wait_for(release.wait(), 10)

            monkeypatch.setattr(runtime.lifecycle, "accept", pause_accept)
            pending = asyncio.create_task(client.post("/tasks", json={"text": "route: old"}, headers=auth))
            try:
                await asyncio.wait_for(accepted.wait(), 5)
                listed = await client.get("/tasks?topic=general&status=accepted", headers=auth)
                assert listed.status == 200
                listing = await listed.json()
                assert len(listing["tasks"]) == 1
                task_id = listing["tasks"][0]["task_id"]
                status = await (await client.get("/status", headers=auth)).json()
                assert status["active_tasks"] == 1 and status["revision"] == 1
                stream = await client.get(f"/tasks/{task_id}/stream?limit=1", headers=auth)
                assert stream.status == 200 and stream.content_type == "text/event-stream"
                first = b""
                while not first.endswith(b"\n\n"):
                    line = await asyncio.wait_for(stream.content.readline(), 5)
                    assert line, "SSE closed before its initial snapshot"
                    first += line
                assert b"event: snapshot" in first

                route("shipping")
                shutil.rmtree(general)
                (config / "topics/general.toml").unlink()
                reloaded = await (await client.post("/admin/reload", headers=auth)).json()
                assert reloaded["reloaded"] and reloaded["revision"] == 2
                assert reloaded["agents"] == ["shipping"]
            finally:
                release.set()
                await asyncio.gather(pending, return_exceptions=True)

            response = await pending
            assert response.status == 202
            receipt = await response.json()
            assert receipt["task_id"] == task_id and receipt["topic"] == "general"
            assert receipt["route"] == {"mode": "rule", "rule_id": "general-prefix", "topic": "general"}
            raw = first + await asyncio.wait_for(stream.read(), 10)
            frames = []
            for block in raw.decode().split("\n\n"):
                fields = dict(line.split(":", 1) for line in block.splitlines() if line and not line.startswith(":"))
                if "event" in fields:
                    frames.append((fields["event"].strip(), json.loads(fields["data"])))
            assert frames[0][0] == "snapshot" and frames[0][1]["task"]["status"] == "accepted"
            assert frames[-1][0] == "terminal"
            terminal = frames[-1][1]["task"]
            assert terminal["status"] == "succeeded" and terminal["topic"] == "general"
            assert "general-prompt-v1" in terminal["result"]["answer"]
            observed = [data for event, data in frames if event == "workflow"]
            events = await (await client.get(f"/tasks/{task_id}/events?view=program", headers=auth)).json()
            assert observed == events["events"]
            assert observed[-1]["kind"] == "task.succeeded"
            assert frames[-1][1]["next_after_seq"] == events["next_after_seq"]

            route("missing")
            failed = await client.post("/admin/reload", headers=auth)
            assert failed.status == 400
            status = await (await client.get("/status", headers=auth)).json()
            assert status["revision"] == 2 and status["last_reload"]["status"] == "failed"
            assert status["agent_count"] == status["topic_count"] == 1
            fresh = await (await client.post("/tasks", json={"text": "route: new"}, headers=auth)).json()
            assert fresh["route"] == {"mode": "rule", "rule_id": "shipping-prefix", "topic": "shipping"}
            assert (await runtime.wait(fresh["task_id"])).status == "succeeded"
            listing = await (await client.get("/tasks?topic=general&status=succeeded", headers=auth)).json()
            assert [task["task_id"] for task in listing["tasks"]] == [task_id]
            assert listing["next_cursor"] is None

    asyncio.run(scenario())
