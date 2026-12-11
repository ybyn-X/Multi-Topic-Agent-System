"""Exercise the installed service across process restart with a local model endpoint."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import sysconfig
import shutil
import venv
from threading import Thread
import time
import asyncio
from dataclasses import fields, replace

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from task_service.__main__ import RUNTIME, application
from task_service.reload_boundary import (
    ServiceSettings, SETTING_BOUNDARIES, STARTUP_ONLY_SETTINGS, STARTUP_ONLY_RESOURCES, read_settings,
)
from workflow_runtime import InputBinding, NodeSpec, RuntimePolicies, WorkflowDefinition, WorkflowError, open_runtime


class SnapshotModel(BaseChatModel):
    version: str = "model-v1"

    @property
    def _llm_type(self):
        return "snapshot-probe"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(
            content=self.version + ":" + messages[0].content))])


def write_agent(config, name, version="v1"):
    directory = config / "agents" / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.toml").write_text(
        f'skills = ["../../../skills/{name}/SKILL.md"]\n'
        f'[model]\nref = "{__name__}:SnapshotModel"\nversion = "model-{version}"\n'
        '[metadata]\nsecret = "private-metadata"\n', encoding="utf-8")
    (directory / "SOUL.md").write_text(f"{name}-prompt-{version}", encoding="utf-8")
    skill = config.parent / "skills" / name / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(f"# {name}-skill-{version}", encoding="utf-8")
    return directory


def reply_workflow(name):
    node = NodeSpec("reply", name,
        input_adapter=lambda inputs: {"messages": [*inputs["history"], ("user", inputs["text"])]},
        output_adapter=lambda state: {"answer": state["messages"][-1].content},
        input_bindings=(InputBinding("text", "text"), InputBinding("history", "history")),
        output_fields=("answer",))
    return WorkflowDefinition(name, {"text": str, "history": list}, (node,), lambda outputs: outputs["reply"])


def write_reply_topic(config, name):
    directory = config / "topics"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.toml"
    path.write_text(f'''topic = "{name}"
result_node = "reply"
edges = []
[input_fields]
text = "str"
history = "list"
[[nodes]]
key = "reply"
agent = "{name}"
input_bindings = [{{name="text", field="text"}}, {{name="history", field="history"}}]
output_fields = ["answer"]
prompt_template = "{{text}}"
history_binding = "history"
''', encoding="utf-8")
    return path


def write_agent_and_topic(config, name, version="v1"):
    directory = write_agent(config, name, version)
    write_reply_topic(config, name)
    return directory


def test_reload_boundaries_cover_every_setting(tmp_path):
    assert {field.name for field in fields(ServiceSettings)} == SETTING_BOUNDARIES.keys()
    assert STARTUP_ONLY_SETTINGS == {"port", "state_dir", "config_dir", "release_config_root", "ui_dist_dir", "io_active_limit", "io_queue_limit",
                                     "task_timeout_seconds", "node_timeout_seconds", "recursion_limit", "max_tokens"}
    assert STARTUP_ONLY_RESOURCES == {"writer_lock", "sqlite_path"}
    settings = tmp_path / "service.toml"
    settings.write_text('state_dir="state"', encoding="utf-8")
    assert read_settings(settings).default_topic is None
    settings.write_text('default_topic="general"\nstate_dir="state"', encoding="utf-8")
    assert read_settings(settings).default_topic == "general"
    for old_key in ("agent", "default_agent"):
        settings.write_text(f'{old_key}="shipping"\nstate_dir="state"', encoding="utf-8")
        with pytest.raises(ValueError, match="Unknown deployment settings"):
            read_settings(settings)


def test_prepare_snapshot_handles_unresolved_temp_root(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from task_service import registry

    config = tmp_path / "config"
    write_agent_and_topic(config, "shipping")
    real_temp = tmp_path / "temp-target"
    real_temp.mkdir()

    class UnresolvedTempDir:
        def __init__(self, prefix=""):
            self.name = str(real_temp / "sub" / "..")
            (real_temp / "sub").mkdir(exist_ok=True)

        def cleanup(self):
            pass

        def __enter__(self):
            return self.name

        def __exit__(self, *args):
            self.cleanup()

    monkeypatch.setattr(registry, "TemporaryDirectory", UnresolvedTempDir)
    with ExitStack() as lifetime:
        snapshot = registry.prepare_snapshot(config, "shipping", 1, lifetime)
        assert snapshot.names == ("shipping",)
        assert snapshot.config_dir.is_dir()


def test_service_reload_preserves_inflight_and_last_good_snapshot(tmp_path, monkeypatch):
    config = tmp_path / "config"
    shipping = write_agent_and_topic(config, "shipping")
    general = write_agent_and_topic(config, "general")
    settings = tmp_path / "service.toml"
    base = 'default_topic="shipping"\nstate_dir="state"\nconfig_dir="config"\n'
    settings.write_text(base, encoding="utf-8")
    monkeypatch.setenv("TASK_API_TOKEN", "private-token")
    auth = {"Authorization": "Bearer private-token"}

    async def scenario():
        app, port = application(settings)
        assert port == 8765
        async with TestClient(TestServer(app)) as client:
            for method, path in (("get", "/agents"), ("get", "/topics"), ("post", "/admin/reload")):
                assert (await getattr(client, method)(path)).status == 401
            agents = await (await client.get("/agents", headers=auth)).json()
            assert [a["name"] for a in agents["agents"]] == ["general", "shipping"]
            assert "private-metadata" not in json.dumps(agents)
            assert agents["agents"][0]["model_ref"].endswith(":SnapshotModel")
            assert agents["agents"][0]["skills"] == ["general"]
            runtime = app[RUNTIME]
            accepted, release = asyncio.Event(), asyncio.Event()
            accept = runtime.lifecycle.accept

            async def pause_accept(*args, **kwargs):
                await accept(*args, **kwargs)
                accepted.set()
                await asyncio.wait_for(release.wait(), 10)

            monkeypatch.setattr(runtime.lifecycle, "accept", pause_accept)
            pending = asyncio.create_task(client.post("/tasks", json={"text": "old"}, headers=auth))
            try:
                await asyncio.wait_for(accepted.wait(), 5)
                newcomer = write_agent_and_topic(config, "newcomer", "v2")
                write_agent_and_topic(config, "shipping", "v2")
                settings.write_text(base.replace('default_topic="shipping"', 'default_topic="newcomer"'), encoding="utf-8")
                response = await client.post("/admin/reload", headers=auth)
                reload = await response.json()
                assert response.status == 200 and reload["reloaded"]
                assert reload["revision"] == 2 and reload["reload_at"] and reload["restart_required"] == []
                assert reload["agents"] == ["general", "newcomer", "shipping"]
                # Remove the old Agent before its accepted task has assembled any component.
                shutil.rmtree(shipping)
                (config / "topics/shipping.toml").unlink()
                settings.write_text(base.replace('default_topic="shipping"', 'default_topic="newcomer"') + 'port=9999\nio_active_limit=1\n'
                                    'io_queue_limit=0\n', encoding="utf-8")
                reload = await (await client.post("/admin/reload", headers=auth)).json()
                assert reload["revision"] == 3
                assert reload["restart_required"] == ["io_active_limit", "io_queue_limit", "port"]
                topics = await (await client.get("/topics", headers=auth)).json()
                assert topics == {"topics": ["general", "newcomer"], "default_topic": "newcomer", "revision": 3}
            finally:
                release.set()
            old = await (await pending).json()
            old_record = await runtime.wait(old["task_id"])
            assert old_record.status == "succeeded" and old_record.topic == "shipping"
            assert "shipping-prompt-v1" in old_record.result["answer"]
            assert "shipping-skill-v1" in old_record.result["answer"]
            assert old_record.result["answer"].startswith("model-v1:")
            assert runtime.topics == ("general", "newcomer")
            with pytest.raises(WorkflowError, match="UNKNOWN_TOPIC"):
                await runtime.submit("shipping", {"text": "removed"})

            async def submit_new():
                response = await client.post("/tasks", json={"text": "new"}, headers=auth)
                assert response.status == 202
                handle = await response.json()
                record = await runtime.wait(handle["task_id"])
                assert record.status == "succeeded" and record.topic == "newcomer"
                assert "newcomer-prompt-v2" in record.result["answer"]
                assert "newcomer-skill-v2" in record.result["answer"]
                assert record.result["answer"].startswith("model-v2:")

            await submit_new()
            # A broken non-default Agent rejects the entire candidate too.
            (general / "config.toml").write_text('secret="private-token"\n[broken', encoding="utf-8")
            (newcomer / "SOUL.md").unlink()
            rejected = await client.post("/admin/reload", headers=auth)
            assert rejected.status == 400
            error = await rejected.json()
            assert error["revision"] == 3 and not error["reloaded"]
            assert "private-token" not in json.dumps(error) and "private-metadata" not in json.dumps(error)
            await submit_new()
            assert await (await client.get("/topics", headers=auth)).json() == topics
            # All startup-only settings remain tied to the original host.
            write_agent_and_topic(config, "general")
            write_agent_and_topic(config, "newcomer", "v2")
            settings.write_text('default_topic="newcomer"\nstate_dir="elsewhere"\nconfig_dir="missing"\n',
                                encoding="utf-8")
            reload = await (await client.post("/admin/reload", headers=auth)).json()
            assert reload["restart_required"] == ["config_dir", "state_dir"]
            assert not (tmp_path / "elsewhere").exists()
            assert (await client.get("/health")).status == 200
            await submit_new()

    asyncio.run(scenario())


def test_runtime_topic_refresh_is_atomic_across_threads(tmp_path):
    config = tmp_path / "config"
    write_agent_and_topic(config, "shipping")
    write_agent_and_topic(config, "general")

    async def scenario():
        async with open_runtime([reply_workflow("shipping")], tmp_path / "data",
                                policies=RuntimePolicies(config_dir=config)) as runtime:
            shipping = reply_workflow("shipping")
            general = reply_workflow("general")
            ready, release = asyncio.Event(), asyncio.Event()
            accept = runtime.lifecycle.accept

            async def pause(*args, **kwargs):
                await accept(*args, **kwargs)
                ready.set()
                await asyncio.wait_for(release.wait(), 10)

            runtime.lifecycle.accept = pause
            pending = asyncio.create_task(runtime.submit("shipping", {"text": "inflight", "history": []}))
            try:
                await asyncio.wait_for(ready.wait(), 5)
                await asyncio.to_thread(runtime.sync_topics, [general])
                assert runtime.topics == ("general",)
                for invalid in ([general, general], [shipping, replace(general, nodes=())],
                                [shipping, reply_workflow("missing")]):
                    with pytest.raises(ValueError):
                        await asyncio.to_thread(runtime.sync_topics, invalid)
                    assert runtime.topics == ("general",)
            finally:
                release.set()
            old = await pending
            assert (await runtime.wait(old.task_id)).topic == "shipping"
            new = await runtime.submit("general", {"text": "new", "history": []})
            assert (await runtime.wait(new.task_id)).status == "succeeded"
            await asyncio.gather(*(asyncio.to_thread(runtime.sync_topics, [general, shipping]) for _ in range(4)))
            assert runtime.topics == ("general", "shipping")
        with pytest.raises(WorkflowError, match="RUNTIME_CLOSED"):
            runtime.sync_topics([shipping])

    asyncio.run(scenario())


@pytest.mark.parametrize("broken", ["component", "prompt", "skill", "default", "service", "changed_during_reload"])
def test_invalid_reload_keeps_executable_config(tmp_path, monkeypatch, broken):
    from agent_factory import AgentFactory

    config = tmp_path / "config"
    directory = write_agent_and_topic(config, "shipping")
    settings = tmp_path / "service.toml"
    settings.write_text('default_topic="shipping"\nstate_dir="state"\nconfig_dir="config"\n', encoding="utf-8")
    monkeypatch.setenv("TASK_API_TOKEN", "local-token")
    auth = {"Authorization": "Bearer local-token"}

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            if broken == "component":
                (directory / "config.toml").write_text('[model]\nref="private-secret:Missing"', encoding="utf-8")
            elif broken == "prompt":
                (directory / "SOUL.md").write_text("", encoding="utf-8")
            elif broken == "skill":
                (tmp_path / "skills/shipping/SKILL.md").write_text('---\nprivate-secret = [\n---\n', encoding="utf-8")
            elif broken == "default":
                (directory / "config.toml").unlink()
            elif broken == "service":
                settings.write_text('private-secret = [', encoding="utf-8")
            else:
                create = AgentFactory.create

                def edit_while_validating(self, *args, **kwargs):
                    agent = create(self, *args, **kwargs)
                    (directory / "SOUL.md").write_text("private-secret", encoding="utf-8")
                    return agent

                monkeypatch.setattr(AgentFactory, "create", edit_while_validating)
            response = await client.post("/admin/reload", headers=auth)
            assert response.status == 400
            body = await response.json()
            assert body["revision"] == 1 and not body["reloaded"]
            assert "private-secret" not in json.dumps(body)
            handle = await (await client.post("/tasks", json={"text": "old snapshot"}, headers=auth)).json()
            record = await app[RUNTIME].wait(handle["task_id"])
            assert record.status == "succeeded"
            assert "shipping-prompt-v1" in record.result["answer"]
            assert "shipping-skill-v1" in record.result["answer"]

    asyncio.run(scenario())


def test_readiness_probe_leaves_worker_lock_free_until_receipt(tmp_path):
    from deploy.start import ready

    assert ready(tmp_path) is None
    assert not (tmp_path / "worker.lock").exists()


def test_start_command_keeps_an_installed_service_running(tmp_path):
    """The deployment command returns before any tasks and reuses the same live instance."""
    repository = Path(__file__).resolve().parents[1]
    entry = repository / "deploy" / "start.py"
    revision = subprocess.check_output(["git", "-C", str(repository), "rev-parse", "HEAD"], text=True).strip()
    instance = tmp_path / "instance"
    release = instance / "releases" / revision
    # Supply a ready release with the installed CI dependencies, without another package download.
    environment = venv.EnvBuilder(with_pip=False)
    environment.create(release / "venv")
    context = environment.ensure_directories(str(release / "venv"))
    site_packages = Path(subprocess.check_output([context.env_exe, "-Ic",
                         "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip())
    # Process dependency .pth files too, so the required editable install is
    # discoverable from this isolated interpreter just like a wheel installation.
    (site_packages / "test-dependencies.pth").write_text(
        f'import site; site.addsitedir({sysconfig.get_path("purelib")!r})\n', encoding="utf-8")
    (release / "REVISION").write_text(revision, encoding="ascii")
    (release / "ui_dist").mkdir()
    (release / "ui_dist" / "index.html").write_text("installed dashboard", encoding="utf-8")
    shutil.copyfile(entry, release / "start.py")
    sample = (repository / "deploy" / "service.example.toml").read_text(encoding="utf-8")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (release / "service.example.toml").write_text(sample.replace("port = 8765", f"port = {port}"), encoding="utf-8")
    env = {**os.environ, "OPENAI_API_KEY": "test-only", "OPENAI_BASE_URL": "http://127.0.0.1:1/v1"}
    env.pop("TASK_API_TOKEN", None)
    env.pop("TASK_UI_DIST_DIR", None)

    def launch(*args):
        return subprocess.check_output([sys.executable, "-IB", str(entry), *args, "--instance", str(instance)],
                                       cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, text=True, timeout=85)

    try:
        launch()
        ready = instance / "ready.json"
        first = json.loads(ready.read_text(encoding="utf-8"))
        assert first["revision"] == revision and first["port"] == port
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            assert client.get("/health").json() == {"status": "ready"}
            assert client.get("/").text == "installed dashboard"
            secrets_file = instance / "private" / "credentials.json"
            token = json.loads(secrets_file.read_text(encoding="utf-8"))["TASK_API_TOKEN"]
            auth = {"Authorization": "Bearer " + token}
            assert client.get("/tasks/missing", headers=auth).status_code == 404
            assert "PID=" + str(first["pid"]) in launch()
            assert json.loads(ready.read_text(encoding="utf-8")) == first
            launch("stop")
            assert not ready.exists()
            launch()
            assert client.get("/tasks/missing", headers=auth).status_code == 404
    finally:
        launch("stop")


def test_installed_task_service_survives_restart(tmp_path):
    calls = []

    class ModelEndpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            last = body["messages"][-1]
            calls.append(last)
            if last["role"] == "tool":
                message = {"role": "assistant", "content": last["content"]}
            else:
                assert any(tool["function"]["name"] == "shipping_fee" for tool in body["tools"])
                message = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "fee", "type": "function",
                    "function": {"name": "shipping_fee", "arguments": '{"subtotal_yuan":120}'},
                }]}
            payload = json.dumps({
                "id": "local", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "message": message,
                             "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = tmp_path / "service.toml"
    sample = Path(__file__).resolve().parents[1] / "deploy" / "service.example.toml"
    settings.write_text(sample.read_text(encoding="utf-8").replace("port = 8765", f"port = {port}"), encoding="utf-8")
    python = os.environ.get("DEPLOY_TEST_PYTHON", sys.executable)

    @contextmanager
    def service(env, client):
        log = tmp_path / "service.log"
        with log.open("ab") as stream:
            process = subprocess.Popen([python, "-Im", "task_service", "--config", str(settings)],
                                       cwd=tmp_path, env=env, stdout=stream, stderr=stream)
            try:
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        if client.get("/health").json() == {"status": "ready"}:
                            break
                    except httpx.ConnectError:
                        pass
                    time.sleep(0.1)
                else:
                    raise AssertionError(log.read_text(encoding="utf-8", errors="replace"))
                yield
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelEndpoint) as model:
        thread = Thread(target=model.serve_forever)
        thread.start()
        env = {**os.environ, "OPENAI_API_KEY": "local-test", "TASK_API_TOKEN": "local-test-token",
               "OPENAI_BASE_URL": f"http://127.0.0.1:{model.server_port}/v1", "NO_PROXY": "127.0.0.1,localhost",
               "LANGCHAIN_TRACING_V2": "false", "LANGSMITH_TRACING": "false"}
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                auth = {"Authorization": "Bearer local-test-token"}
                with service(env, client):
                    assert client.post("/tasks", json={"text": "test"}).status_code == 401
                    assert client.get("/tasks/missing", headers=auth).status_code == 404
                    assert client.post("/tasks", json={"text": ""}, headers=auth).status_code == 400
                    response = client.post("/tasks", json={"text": "120 元订单运费多少？"}, headers=auth)
                    assert response.status_code == 202, response.text
                    handle = response.json()
                    location = response.headers["Location"]
                    assert location == f"/tasks/{handle['task_id']}" and handle["topic"] == "shipping"
                    assert (tmp_path / "state" / "workspaces" / handle["workspace"]).is_dir()
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        record = client.get(location, headers=auth).json()
                        if record["status"] not in {"accepted", "running"}:
                            break
                        time.sleep(0.1)
                    assert record["status"] == "succeeded" and record["result"] == {"answer": "0 元"}, record
                with service(env, client):
                    assert client.get(location, headers=auth).json() == record
                assert [call["role"] for call in calls] == ["user", "tool", "user", "tool"]
                assert [node["node_key"] for node in record["nodes"]] == ["quote", "explain"]
                print(f"Restart verified: task_id={handle['task_id']} result={record['result']}")
        finally:
            model.shutdown()
            thread.join()


@pytest.mark.parametrize("installed", [False, True], ids=["configured-ui", "release-ui"])
def test_static_ui_hosting_and_api_auth_isolation(tmp_path, monkeypatch, installed):
    config = tmp_path / "config"
    write_agent_and_topic(config, "shipping")
    ui_dist = tmp_path / "ui_dist"
    (ui_dist / "assets").mkdir(parents=True)
    (ui_dist / "index.html").write_text("<!doctype html><div id='root'>observatory</div>", encoding="utf-8")
    (ui_dist / "assets" / "app-abc123.js").write_text("console.log('ui');", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("outside-ui-root", encoding="utf-8")
    settings = tmp_path / "service.toml"
    if installed:
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
        (tmp_path / "REVISION").write_text("installed", encoding="ascii")
    settings.write_text(
        'default_topic="shipping"\nstate_dir="state"\nconfig_dir="config"\n'
        + ('' if installed else 'ui_dist_dir="ui_dist"\n'),
        encoding="utf-8",
    )
    monkeypatch.setenv("TASK_API_TOKEN", "ui-test-token")
    monkeypatch.delenv("TASK_UI_DIST_DIR", raising=False)
    auth = {"Authorization": "Bearer ui-test-token"}

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            # Public static UI & SPA fallback work without Bearer token
            root_resp = await client.get("/")
            assert root_resp.status == 200
            assert "observatory" in await root_resp.text()
            assert root_resp.headers["X-Content-Type-Options"] == "nosniff"
            assert root_resp.headers["Cache-Control"] == "no-cache"

            asset_resp = await client.get("/assets/app-abc123.js")
            assert asset_resp.status == 200
            assert "console.log('ui');" in await asset_resp.text()
            assert "immutable" in asset_resp.headers["Cache-Control"]

            spa_resp = await client.get("/observatory/view")
            assert spa_resp.status == 200
            assert "observatory" in await spa_resp.text()

            assert (await client.get("/assets/missing.js")).status == 404
            for traversal in ("/../secret.txt", "/%2e%2e/secret.txt", "/assets/../../secret.txt"):
                resp = await client.get(traversal)
                assert "outside-ui-root" not in await resp.text()

            # /health remains public; all API paths keep strict Bearer auth
            assert await (await client.get("/health")).json() == {"status": "ready"}
            for method, path in (
                ("get", "/tasks"),
                ("get", "/tasks/missing"),
                ("get", "/agents"),
                ("get", "/topics"),
                ("get", "/topics/shipping/graph"),
                ("get", "/status"),
                ("get", "/stream"),
                ("post", "/tasks"),
                ("post", "/tasks/missing/cancel"),
                ("post", "/admin/reload"),
                ("post", "/"),
            ):
                resp = await getattr(client, method)(path)
                assert resp.status == 401, (method, path, resp.status)
                assert await resp.json() == {"error": "UNAUTHORIZED"}

            # Authenticated requests to unknown API subpaths return 404, never SPA HTML
            assert (await client.get("/tasks/missing/unknown", headers=auth)).status == 404
            assert (await client.get("/admin/unknown", headers=auth)).status == 404
            assert (await client.get("/status", headers=auth)).status == 200

            # Modifying startup-only ui_dist_dir is reported in restart_required on reload
            settings.write_text(
                'default_topic="shipping"\nstate_dir="state"\nconfig_dir="config"\nui_dist_dir="ui_dist_v2"\n',
                encoding="utf-8",
            )
            reloaded = await (await client.post("/admin/reload", headers=auth)).json()
            assert reloaded["reloaded"] is True
            assert "ui_dist_dir" in reloaded["restart_required"]

    asyncio.run(scenario())


def test_missing_static_ui_falls_back_to_api_only_mode(tmp_path, monkeypatch):
    config = tmp_path / "config"
    write_agent_and_topic(config, "shipping")
    settings = tmp_path / "service.toml"
    settings.write_text(
        'default_topic="shipping"\nstate_dir="state"\nconfig_dir="config"\nui_dist_dir="missing_dist"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("TASK_API_TOKEN", "api-only-token")
    monkeypatch.delenv("TASK_UI_DIST_DIR", raising=False)
    auth = {"Authorization": "Bearer api-only-token"}

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            assert await (await client.get("/health")).json() == {"status": "ready"}
            assert (await client.get("/")).status == 401
            assert (await client.get("/status", headers=auth)).status == 200

    asyncio.run(scenario())
