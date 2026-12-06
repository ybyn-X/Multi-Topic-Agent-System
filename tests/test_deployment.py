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

import httpx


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
    (site_packages / "test-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n", encoding="utf-8")
    (release / "REVISION").write_text(revision, encoding="ascii")
    shutil.copyfile(entry, release / "start.py")
    sample = (repository / "deploy" / "service.example.toml").read_text(encoding="utf-8")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (release / "service.example.toml").write_text(sample.replace("port = 8765", f"port = {port}"), encoding="utf-8")
    env = {**os.environ, "OPENAI_API_KEY": "test-only", "OPENAI_BASE_URL": "http://127.0.0.1:1/v1"}
    env.pop("TASK_API_TOKEN", None)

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
                assert [call["role"] for call in calls] == ["user", "tool"]
                print(f"Restart verified: task_id={handle['task_id']} result={record['result']}")
        finally:
            model.shutdown()
            thread.join()
