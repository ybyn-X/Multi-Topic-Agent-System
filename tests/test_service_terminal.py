"""Run the real platform PTY behind the HTTP ticket/WS boundary, without a model."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import time
import re
from threading import Event
from contextlib import suppress
from concurrent.futures import ThreadPoolExecutor

from aiohttp import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer
import pytest

from task_service.__main__ import application
from task_service import terminal
from tests.test_deployment import SnapshotModel, write_agent_and_topic


TOKEN = "terminal-contract-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ECHO = '''import os, sys, subprocess
print("READY", flush=True)
print("CONTINUE:" + str("--continue" in sys.argv), flush=True)
for line in sys.stdin:
    value = line.strip()
    if value == "details":
        print("DETAILS:" + os.getcwd() + "|" + os.environ["TASK_SERVICE_URL"] + "|" + str(bool(os.environ["TASK_API_TOKEN"])), flush=True)
    elif value == "size":
        size = os.get_terminal_size()
        print("SIZE:%d:%d" % (size.columns, size.lines), flush=True)
    elif value == "child":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        print("CHILD:%d:END" % child.pid, flush=True)
    elif value == "exit":
        break
    else:
        print("REPLY:" + value, flush=True)
'''


class TerminalEchoModel(SnapshotModel):
    def _generate(self, messages, **kwargs):
        return super()._generate(messages[-1:], **kwargs)


@pytest.fixture
def service(tmp_path, monkeypatch):
    write_agent_and_topic(tmp_path / "config", "shipping")
    settings = tmp_path / "service.toml"
    settings.write_text('config_dir="config"\nstate_dir="state"\ndefault_topic="shipping"\n', encoding="utf-8")
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "index.html").write_text("<!doctype html><title>Terminal test</title>", encoding="utf-8")
    monkeypatch.setenv("TASK_API_TOKEN", TOKEN)
    monkeypatch.setattr(terminal, "pi_command", lambda: [sys.executable, "-u", "-c", ECHO])
    app, _ = application(settings, default_ui_dist=ui)
    return app


async def create(client, **options):
    response = await client.post("/terminal/sessions", headers=AUTH, json=options)
    assert response.status == 201, await response.text()
    assert response.headers["Cache-Control"] == "no-store"
    receipt = await response.json()
    assert TOKEN not in json.dumps(receipt)
    return receipt


async def attach(client, receipt):
    return await client.ws_connect(f'/ws/terminal/{receipt["id"]}', protocols=["terminal", receipt["ticket"]])


async def until(socket, expected):
    output = ""
    async with asyncio.timeout(10):
        while expected not in output:
            message = await socket.receive_json()
            assert message["type"] == "output"
            output += message["data"]
    return output


def test_ticket_boundary_rejects_replay_command_injection_and_foreign_origin(service, caplog):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            assert (await client.get("/")).status == 200
            for route in ("/terminal/sessions", "/terminal/sessions/unknown/ticket"):
                assert (await client.post(route, json={})).status == 401
            for body in ({"command": "whoami"}, {"args": ["-c", "exit"]}, {"env": {}}, {"cwd": "/"}, [], None):
                rejected = await client.post("/terminal/sessions", headers=AUTH, json=body)
                assert rejected.status == 400
            for headers in ({**AUTH, "Origin": "https://evil.example"}, {**AUTH, "Host": "evil.example"},
                            {**AUTH, "Origin": "http://[invalid"}):
                assert (await client.post("/terminal/sessions", headers=headers, json={})).status == 403
            assert (await client.get("/terminal/unknown")).status == 401
            assert (await client.get("/ws/unknown")).status == 401
            assert (await client.get("/terminal/unknown", headers=AUTH)).status == 404
            assert (await client.get("/ws/unknown", headers=AUTH)).status == 404
            receipt = await create(client)
            route = f'/ws/terminal/{receipt["id"]}'
            for protocols in ([], ["terminal", "wrong"], ["terminal", "é"]):
                with pytest.raises(WSServerHandshakeError) as failure:
                    await client.ws_connect(route, protocols=protocols)
                assert failure.value.status == 401
            with pytest.raises(WSServerHandshakeError) as failure:
                await client.ws_connect(route, protocols=["terminal", receipt["ticket"]], origin="https://evil.example")
            assert failure.value.status == 403
            attempts = await asyncio.gather(attach(client, receipt), attach(client, receipt), return_exceptions=True)
            sockets = [result for result in attempts if not isinstance(result, Exception)]
            failures = [result for result in attempts if isinstance(result, WSServerHandshakeError)]
            assert len(sockets) == len(failures) == 1 and failures[0].status == 401
            socket = sockets[0]
            await until(socket, "READY")
            with pytest.raises(WSServerHandshakeError) as failure:
                await attach(client, receipt)
            assert failure.value.status == 401
            assert (await client.post(f'/terminal/sessions/{receipt["id"]}/ticket', headers=AUTH)).status == 200
            await socket.close()
        assert all(session.process is None for session in service[terminal.TERMINALS].sessions.values())
    asyncio.run(scenario())
    assert TOKEN not in caplog.text


def test_real_pty_echo_resize_isolated_workspaces_reconnect_and_shutdown(service):
    async def scenario():
        # Two idle readers would otherwise starve writes and cleanup on this pool.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
        async with TestClient(TestServer(service)) as client:
            receipts = [await create(client, mode="isolated"), await create(client, mode="isolated")]
            assert receipts[0]["workspace"] != receipts[1]["workspace"]
            manager = service[terminal.TERMINALS]
            sessions = [manager.sessions[receipt["id"]] for receipt in receipts]
            processes = [session.process for session in sessions]
            sockets = [await attach(client, receipt) for receipt in receipts]
            for socket, session in zip(sockets, sessions):
                await until(socket, "READY")
                await socket.send_json({"type": "input", "data": "details\r"})
                output = await until(socket, "|True")
                assert str(session.workspace) in output
                assert str(client.make_url("")).rstrip("/") in output
                assert TOKEN not in output
            await sockets[0].send_json({"type": "resize", "cols": 112, "rows": 37})
            await sockets[0].send_json({"type": "input", "data": "size\r"})
            await until(sockets[0], "SIZE:112:37")
            await sockets[0].send_json({"type": "input", "data": "隔离回显\r"})
            await until(sockets[0], "REPLY:隔离回显")
            await sockets[0].close()
            await asyncio.sleep(0.05)
            fresh = await (await client.post(f'/terminal/sessions/{receipts[0]["id"]}/ticket', headers=AUTH)).json()
            again = await attach(client, fresh)
            assert manager.sessions[fresh["id"]].process.pid == sessions[0].process.pid
            await again.send_json({"type": "input", "data": "reconnected\r"})
            await until(again, "REPLY:reconnected")
            assert (await client.delete(f'/terminal/sessions/{receipts[1]["id"]}', headers=AUTH)).status == 204
            assert processes[1].closed and sessions[1].process is None
            assert sessions[1].workspace.is_dir()
        assert all(process.closed for process in processes)
        assert all(session.process is None for session in manager.sessions.values())
    asyncio.run(scenario())


def test_same_origin_browser_can_create_reconnect_and_delete_without_bearer(service, caplog):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            origin = str(client.make_url(""))
            headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin"}
            response = await client.post("/terminal/sessions", headers=headers, json={})
            assert response.status == 201, await response.text()
            assert response.headers["Cache-Control"] == "no-store"
            receipt = await response.json()
            assert TOKEN not in json.dumps(receipt)
            session_route = f'/terminal/sessions/{receipt["id"]}'
            listed = await client.get("/terminal/sessions", headers={"Sec-Fetch-Site": "same-origin"})
            assert listed.status == 200 and (await listed.json())["sessions"][0]["id"] == receipt["id"]
            renamed = await client.patch(session_route, headers=headers, json={"title": "同源恢复"})
            assert renamed.status == 200 and (await renamed.json())["title"] == "同源恢复"
            route = f'/ws/terminal/{receipt["id"]}'
            with pytest.raises(WSServerHandshakeError) as failure:
                await client.ws_connect(route, origin=origin, protocols=["terminal", "wrong"])
            assert failure.value.status == 401
            socket = await client.ws_connect(route, origin=origin, protocols=["terminal", receipt["ticket"]])
            await until(socket, "READY")
            await socket.send_json({"type": "input", "data": "same-origin\r"})
            await until(socket, "REPLY:same-origin")
            await socket.close()
            session = service[terminal.TERMINALS].sessions[receipt["id"]]
            async with asyncio.timeout(5):
                while session.socket is not None:
                    await asyncio.sleep(0.01)
            response = await client.post(f'/terminal/sessions/{receipt["id"]}/ticket', headers=headers)
            assert response.status == 200
            fresh = await response.json()
            assert fresh["ticket"] != receipt["ticket"]
            socket = await client.ws_connect(route, origin=origin, protocols=["terminal", fresh["ticket"]])
            await socket.send_json({"type": "input", "data": "reconnected\r"})
            await until(socket, "REPLY:reconnected")
            stopped = await client.post(session_route + "/stop", headers=headers)
            assert stopped.status == 200 and (await stopped.json())["status"] == "stopped"
            resumed = await client.post(session_route + "/resume", headers=headers)
            assert resumed.status == 200
            fresh = await resumed.json()
            socket = await client.ws_connect(route, origin=origin, protocols=["terminal", fresh["ticket"]])
            await until(socket, "CONTINUE:True")
            assert (await client.delete(f'/terminal/sessions/{receipt["id"]}', headers=headers)).status == 204
            assert session.process is None and session.workspace.is_dir()
            await socket.close()
    asyncio.run(scenario())
    assert TOKEN not in caplog.text


def test_bearer_and_ticket_keep_loopback_development_proxy_compatibility(service):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            proxy = {"Host": "127.0.0.1:5173", "Origin": "http://127.0.0.1:5173"}
            assert (await client.post("/terminal/sessions", headers=proxy, json={})).status == 401
            response = await client.post("/terminal/sessions", headers={**AUTH, **proxy}, json={})
            assert response.status == 201
            receipt = await response.json()
            socket = await client.ws_connect(f'/ws/terminal/{receipt["id"]}', headers=proxy,
                                            protocols=["terminal", receipt["ticket"]])
            await until(socket, "READY")
            await socket.close()
    asyncio.run(scenario())


def test_expired_rotated_tickets_invalid_frames_and_idle_reaping(service, monkeypatch):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            manager = service[terminal.TERMINALS]
            receipt = await create(client)
            session = manager.sessions[receipt["id"]]
            session.ticket_until = 0
            with pytest.raises(WSServerHandshakeError) as failure:
                await attach(client, receipt)
            assert failure.value.status == 401
            ticket_path = f'/terminal/sessions/{receipt["id"]}/ticket'
            first = await (await client.post(ticket_path, headers=AUTH)).json()
            second = await (await client.post(ticket_path, headers=AUTH)).json()
            with pytest.raises(WSServerHandshakeError):
                await attach(client, first)
            socket = await attach(client, second)
            await until(socket, "READY")
            await socket.send_json({"type": "resize", "cols": True, "rows": 24})
            async with asyncio.timeout(5):
                while not socket.closed:
                    await socket.receive()
            assert socket.close_code == 1008
            await asyncio.sleep(0.05)
            session.activity = time.monotonic() - terminal.IDLE_SECONDS - 1
            async with asyncio.timeout(5):
                while session.process is not None:
                    await asyncio.sleep(0.05)
            assert session.summary()["status"] == "stopped"
            assert (await client.post(ticket_path, headers=AUTH)).status == 404
            receipt = await create(client)
            session = manager.sessions[receipt["id"]]
            socket = await attach(client, receipt)
            await until(socket, "READY")
            monkeypatch.setattr(terminal, "IDLE_SECONDS", 0)
            async with asyncio.timeout(5):
                while session.process is not None:
                    await asyncio.sleep(0.05)
            assert session.summary()["status"] == "stopped"
    asyncio.run(scenario())


def test_missing_pi_and_capacity_fail_explicitly(service, monkeypatch):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            monkeypatch.setattr(terminal, "MAX_SESSIONS", 1)
            receipt = await create(client)
            socket = await attach(client, receipt)
            await until(socket, "READY")
            response = await client.post("/terminal/sessions", json={}, headers=AUTH)
            assert response.status == 503 and (await response.json())["error"] == "TERMINAL_LIMIT"
            def unavailable():
                raise FileNotFoundError(TOKEN)
            monkeypatch.setattr(terminal, "pi_command", unavailable)
            response = await client.post("/terminal/sessions", json={}, headers=AUTH)
            assert response.status == 503
            assert await response.json() == {"error": "TERMINAL_UNAVAILABLE"}
    asyncio.run(scenario())


def test_installed_bridge_is_packaged():
    root = Path(sys.prefix) / "share/session-agent-runtime/integrations/pi"
    assert {"index.ts", "client.ts", "package.json"} <= {path.name for path in root.iterdir()}


def test_shutdown_drains_cancelled_inflight_creation(tmp_path, monkeypatch):
    original = terminal.Pty
    entered, release = Event(), Event()
    spawned = []
    def slow_spawn(*args):
        entered.set()
        assert release.wait(5)
        process = original(*args)
        spawned.append(process)
        return process
    monkeypatch.setattr(terminal, "Pty", slow_spawn)
    monkeypatch.setattr(terminal, "pi_command", lambda: [sys.executable, "-u", "-c", ECHO])
    async def scenario():
        manager = terminal.TerminalManager(tmp_path, TOKEN)
        creation = asyncio.create_task(manager.create(8765))
        assert await asyncio.to_thread(entered.wait, 5)
        creation.cancel()
        with suppress(asyncio.CancelledError):
            await creation
        closing = asyncio.create_task(manager.close())
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        await asyncio.wait_for(closing, 10)
        assert all(session.process is None for session in manager.sessions.values())
        assert not manager.pending
        assert spawned[0].closed and not spawned[0].alive()
    asyncio.run(scenario())


def test_process_exit_reaps_descendants(service):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            receipt = await create(client)
            manager = service[terminal.TERMINALS]
            session = manager.sessions[receipt["id"]]
            process = session.process
            socket = await attach(client, receipt)
            await until(socket, "READY")
            await socket.send_json({"type": "input", "data": "child\r"})
            output = await until(socket, ":END")
            pid = int(re.search(r"CHILD:(\d+):END", output)[1])
            if os.name == "nt":
                import ctypes
                from ctypes import wintypes
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                kernel.OpenProcess.restype = wintypes.HANDLE
                kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
                kernel.CloseHandle.argtypes = [wintypes.HANDLE]
                handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
                assert handle and kernel.WaitForSingleObject(handle, 0) == 258
            try:
                await socket.send_json({"type": "input", "data": "exit\r"})
                async with asyncio.timeout(10):
                    while not process.closed:
                        await asyncio.sleep(0.05)
                if os.name == "nt":
                    assert await asyncio.to_thread(kernel.WaitForSingleObject, handle, 5000) == 0
                else:
                    # The group is killed; an orphan may briefly remain a zombie
                    # until init reaps it, so /proc's state is the Linux proof.
                    async with asyncio.timeout(5):
                        while Path(f"/proc/{pid}/stat").exists():
                            if Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z":
                                break
                            await asyncio.sleep(0.05)
            finally:
                if os.name == "nt":
                    kernel.CloseHandle(handle)
    asyncio.run(scenario())


def test_default_workspace_metadata_stop_resume_and_delete(service):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            manager = service[terminal.TERMINALS]
            first = await create(client, title="日常开发")
            second = await create(client)
            isolated = await create(client, mode="isolated", title="隔离")
            assert first["workspace"] == second["workspace"] == "default"
            assert isolated["workspace"] == isolated["id"]
            assert first["mode"] == "default" and isolated["mode"] == "isolated"
            assert first["status"] == "running" and first["title"] == "日常开发"
            route = f'/terminal/sessions/{first["id"]}'
            session = manager.sessions[first["id"]]
            original = session.process
            artifact = session.workspace / "keep.txt"
            artifact.write_text("preserved history", encoding="utf-8")
            socket = await attach(client, first)
            await until(socket, "CONTINUE:False")
            hot = await (await client.post(route + "/resume", headers=AUTH)).json()
            assert hot["ticket"] != first["ticket"] and session.process is original
            renamed = await client.patch(route, headers=AUTH, json={"title": "新标题"})
            assert renamed.status == 200 and (await renamed.json())["title"] == "新标题"
            stopped = await client.post(route + "/stop", headers=AUTH)
            assert stopped.status == 200 and (await stopped.json())["status"] == "stopped"
            assert original.closed and session.process is None
            assert (await (await client.post(route + "/stop", headers=AUTH)).json())["status"] == "stopped"
            with pytest.raises(WSServerHandshakeError):
                await attach(client, hot)
            response = await client.get("/terminal/sessions", headers=AUTH)
            assert response.headers["Cache-Control"] == "no-store"
            listed = (await response.json())["sessions"]
            assert [item["status"] for item in listed] == ["running", "running", "stopped"]
            assert listed[0]["last_active_at"] >= listed[1]["last_active_at"]
            assert listed[-1]["title"] == "新标题"
            persisted = json.loads((manager.root / "sessions.json").read_text(encoding="utf-8"))
            assert TOKEN not in json.dumps(persisted)
            assert "ticket" not in json.dumps(persisted)
            assert set(persisted["sessions"][0]) == {"id", "title", "workspace", "mode", "status", "created_at", "last_active_at"}
            cold = await (await client.post(route + "/resume", headers=AUTH)).json()
            assert cold["status"] == "running" and cold["id"] == first["id"]
            assert cold["created_at"] == first["created_at"] and session.process is not original
            socket = await attach(client, cold)
            await until(socket, "CONTINUE:True")
            assert artifact.read_text(encoding="utf-8") == "preserved history"
            assert (await client.delete(route, headers=AUTH)).status == 204
            assert first["id"] not in manager.sessions and second["id"] in manager.sessions
            assert artifact.is_file()
            assert (await client.delete(route, headers=AUTH)).status == 204
    asyncio.run(scenario())


def test_disconnected_terminal_survives_old_timeout_and_replays_output(service):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            receipt = await create(client)
            manager = service[terminal.TERMINALS]
            session = manager.sessions[receipt["id"]]
            process = session.process
            socket = await attach(client, receipt)
            await until(socket, "READY")
            await socket.send_json({"type": "input", "data": "before-detach\r"})
            await until(socket, "REPLY:before-detach")
            await socket.close()
            async with asyncio.timeout(5):
                while session.socket is not None:
                    await asyncio.sleep(0.01)
            session.activity = time.monotonic() - 61
            await manager.run(manager.sweep)
            assert terminal.IDLE_SECONDS == 86400 and process.alive()
            # Produce output without a browser, then recover both attached and detached output.
            await asyncio.to_thread(process.write, "after-detach\r")
            async with asyncio.timeout(5):
                while "REPLY:after-detach" not in session.buffer:
                    await asyncio.sleep(0.01)
            fresh = await (await client.post(f'/terminal/sessions/{receipt["id"]}/resume', headers=AUTH)).json()
            again = await attach(client, fresh)
            replay = await until(again, "REPLY:after-detach")
            assert "REPLY:before-detach" in replay and session.process is process
            await again.send_json({"type": "input", "data": "live\r"})
            await until(again, "REPLY:live")
    asyncio.run(scenario())


def test_takeover_closes_old_socket_and_retains_new_owner(service):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            receipt = await create(client)
            session = service[terminal.TERMINALS].sessions[receipt["id"]]
            process = session.process
            socket = await attach(client, receipt)
            await until(socket, "READY")
            await socket.send_json({"type": "input", "data": "takeover-history\r"})
            await until(socket, "REPLY:takeover-history")
            for endpoint in ("ticket", "resume", "ticket"):
                response = await client.post(f'/terminal/sessions/{receipt["id"]}/{endpoint}', headers=AUTH)
                assert response.status == 200
                fresh = await response.json()
                attempts = await asyncio.gather(attach(client, fresh), attach(client, fresh), return_exceptions=True)
                replacements = [result for result in attempts if not isinstance(result, Exception)]
                failures = [result for result in attempts if isinstance(result, WSServerHandshakeError)]
                assert len(replacements) == len(failures) == 1 and failures[0].status == 401
                replacement = replacements[0]
                await until(replacement, "REPLY:takeover-history")
                async with asyncio.timeout(5):
                    while not socket.closed:
                        await socket.receive()
                assert socket.close_code == 4001
                assert session.socket is not None and not session.socket.closed
                await replacement.send_json({"type": "input", "data": f"new-owner-{endpoint}\r"})
                await until(replacement, f"REPLY:new-owner-{endpoint}")
                assert session.process is process
                socket = replacement
    asyncio.run(scenario())


def test_restart_preserves_history_and_normalizes_running_metadata(service):
    async def scenario():
        manager = service[terminal.TERMINALS]
        async with TestClient(TestServer(service)) as client:
            receipt = await create(client, mode="isolated", title="重启恢复")
            session = manager.sessions[receipt["id"]]
            socket = await attach(client, receipt)
            await until(socket, "READY")
            (session.workspace / "history.txt").write_text("saved", encoding="utf-8")
        path = manager.root / "sessions.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["sessions"][0]["status"] == "stopped"
        data["sessions"][0]["status"] = "running"  # Simulate an abrupt previous shutdown.
        path.write_text(json.dumps(data), encoding="utf-8")
        restarted, _ = application(manager.root.parent.parent / "service.toml")
        async with TestClient(TestServer(restarted)) as client:
            listed = (await (await client.get("/terminal/sessions", headers=AUTH)).json())["sessions"]
            assert len(listed) == 1 and listed[0]["id"] == receipt["id"]
            assert listed[0]["status"] == "stopped" and listed[0]["title"] == "重启恢复"
            assert json.loads(path.read_text(encoding="utf-8"))["sessions"][0]["status"] == "stopped"
            response = await client.post(f'/terminal/sessions/{receipt["id"]}/resume', headers=AUTH)
            assert response.status == 200
            fresh = await response.json()
            socket = await attach(client, fresh)
            await until(socket, "CONTINUE:True")
            assert fresh["workspace"] == receipt["workspace"]
            assert (session.workspace / "history.txt").read_text(encoding="utf-8") == "saved"
    asyncio.run(scenario())


def test_disconnect_cancellation_during_cleanup_detaches_socket(service, monkeypatch):
    async def scenario():
        handler = replacement = None
        cancelled_cleanup = asyncio.Event()
        original_wait = asyncio.Event.wait

        async def prepared(request, response):
            nonlocal handler
            if isinstance(response, terminal.web.WebSocketResponse):
                handler = asyncio.current_task()

        async def wait(event):
            try:
                return await original_wait(event)
            except asyncio.CancelledError:
                if event is replacement:
                    # A disconnect may cancel the request while its finally
                    # block is draining the cancelled replacement waiter.
                    handler.cancel()
                    cancelled_cleanup.set()
                raise

        service.on_response_prepare.append(prepared)
        monkeypatch.setattr(asyncio.Event, "wait", wait)
        async with TestClient(TestServer(service)) as client:
            receipt = await create(client)
            session = service[terminal.TERMINALS].sessions[receipt["id"]]
            process = session.process
            socket = await attach(client, receipt)
            await until(socket, "READY")
            replacement = session.replaced
            await socket.close()
            await asyncio.wait_for(cancelled_cleanup.wait(), 5)
            await asyncio.gather(handler, return_exceptions=True)
            assert session.socket is None and session.replaced is None
            assert session.process is process and process.alive()
    asyncio.run(scenario())


def test_capacity_evicts_only_disconnected_lru_and_keeps_history(service, monkeypatch):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            monkeypatch.setattr(terminal, "MAX_SESSIONS", 2)
            manager = service[terminal.TERMINALS]
            first, second = await create(client), await create(client)
            for receipt in (first, second):
                socket = await attach(client, receipt)
                await until(socket, "READY")
                await socket.close()
            async with asyncio.timeout(5):
                while any(session.socket is not None for session in manager.sessions.values()):
                    await asyncio.sleep(0.01)
            manager.sessions[first["id"]].activity = time.monotonic() - 120
            manager.sessions[second["id"]].activity = time.monotonic() - 60
            third = await create(client)
            assert manager.sessions[first["id"]].process is None
            assert manager.sessions[second["id"]].process.alive()
            for receipt in (second, third):
                fresh = await (await client.post(f'/terminal/sessions/{receipt["id"]}/ticket', headers=AUTH)).json()
                socket = await attach(client, fresh)
                await until(socket, "READY")
            assert (await client.post("/terminal/sessions", headers=AUTH, json={})).status == 503
            assert (await client.post(f'/terminal/sessions/{first["id"]}/resume', headers=AUTH)).status == 503
            assert len(manager.sessions) == 3
            assert sum(session.process is not None for session in manager.sessions.values()) == 2
    asyncio.run(scenario())


def test_concurrent_cold_resume_spawns_once(service, monkeypatch):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            receipt = await create(client)
            route = f'/terminal/sessions/{receipt["id"]}'
            assert (await client.post(route + "/stop", headers=AUTH)).status == 200
            spawned = []
            original = terminal.Pty
            def spawn(*args):
                process = original(*args)
                spawned.append(process)
                return process
            monkeypatch.setattr(terminal, "Pty", spawn)
            responses = await asyncio.gather(*(client.post(route + "/resume", headers=AUTH) for _ in range(4)))
            assert all(response.status == 200 for response in responses)
            receipts = [await response.json() for response in responses]
            assert len(spawned) == 1 and len({item["ticket"] for item in receipts}) == 4
            session = service[terminal.TERMINALS].sessions[receipt["id"]]
            fresh = next(item for item in receipts if item["ticket"] == session.ticket)
            socket = await attach(client, fresh)
            await until(socket, "CONTINUE:True")
    asyncio.run(scenario())


def test_management_validation_missing_workspace_and_auth(service):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            for body in ({"mode": "arbitrary"}, {"mode": []}, {"title": ""}, {"title": "  "},
                         {"title": "x" * 81}, {"title": None}, {"title": True}, {"mode": "default", "cwd": "/"}):
                response = await client.post("/terminal/sessions", headers=AUTH, json=body)
                assert response.status == 400 and (await response.json())["error"] == "INVALID_TERMINAL_REQUEST"
            receipt = await create(client, mode="isolated", title="x" * 80)
            route = f'/terminal/sessions/{receipt["id"]}'
            for body in ({}, {"title": ""}, {"title": 1}, {"title": "x" * 81}, {"title": "ok", "mode": "default"}, []):
                assert (await client.patch(route, headers=AUTH, json=body)).status == 400
            assert (await client.get("/terminal/sessions")).status == 401
            assert (await client.patch(route, json={"title": "new"})).status == 401
            for action in ("resume", "stop"):
                assert (await client.post(route + "/" + action)).status == 401
                response = await client.post(f"/terminal/sessions/missing/{action}", headers=AUTH)
                assert response.status == 404 and (await response.json())["error"] == "TERMINAL_NOT_FOUND"
            assert (await client.patch("/terminal/sessions/missing", headers=AUTH, json={"title": "new"})).status == 404
            await client.post(route + "/stop", headers=AUTH)
            workspace = service[terminal.TERMINALS].sessions[receipt["id"]].workspace
            workspace.rename(workspace.with_name("moved-workspace"))
            response = await client.post(route + "/resume", headers=AUTH)
            assert response.status == 404 and (await response.json())["error"] == "TERMINAL_NOT_FOUND"
    asyncio.run(scenario())


def test_failed_atomic_checkpoint_preserves_previous_metadata_and_closes_spawn(service, monkeypatch, caplog):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            first = await create(client)
            manager = service[terminal.TERMINALS]
            path = manager.root / "sessions.json"
            original_bytes = path.read_bytes()
            original = terminal.Pty
            spawned = []
            def spawn(*args):
                process = original(*args)
                spawned.append(process)
                return process
            def fail_replace(*args):
                raise OSError(TOKEN)
            with monkeypatch.context() as patch:
                patch.setattr(terminal, "Pty", spawn)
                patch.setattr(terminal.os, "replace", fail_replace)
                response = await client.patch(f'/terminal/sessions/{first["id"]}', headers=AUTH, json={"title": "lost"})
                assert response.status == 503 and (await response.json())["error"] == "TERMINAL_UNAVAILABLE"
                response = await client.post("/terminal/sessions", headers=AUTH, json={})
                assert response.status == 503 and spawned[0].closed
                assert path.read_bytes() == original_bytes
                assert list(manager.sessions) == [first["id"]] and manager.sessions[first["id"]].title == "pi"
                assert not list(manager.root.glob("sessions-*.tmp"))
    asyncio.run(scenario())
    assert TOKEN not in caplog.text


def test_corrupt_metadata_is_not_overwritten(tmp_path):
    path = tmp_path / "sessions.json"
    path.write_text('{"sessions": [{"workspace": "../../outside"}]}', encoding="utf-8")
    original = path.read_bytes()
    manager = terminal.TerminalManager(tmp_path, TOKEN)
    try:
        with pytest.raises(RuntimeError, match="Invalid terminal session metadata"):
            manager.load()
        assert path.read_bytes() == original
    finally:
        manager.readers.shutdown(wait=True)


def test_native_reports_are_scoped_to_current_process_and_invalidate_exact_tickets(service, tmp_path, monkeypatch):
    async def scenario():
        manager = service[terminal.TERMINALS]
        async with TestClient(TestServer(service)) as client:
            receipt = await create(client)
            terminal_id = receipt["id"]
            session = manager.sessions[terminal_id]
            route = f"/terminal/sessions/{terminal_id}"
            process = session.process
            bridge_token = session.bridge.token
            headers = {**AUTH, "X-Terminal-Bridge": bridge_token}
            file = tmp_path / "native.jsonl"
            file.write_text(json.dumps({"type": "session", "id": "native-a", "cwd": str(session.workspace)}) + "\n",
                            encoding="utf-8")
            identity = {"pid": process.pid, "revision": 2, "session_id": "native-a", "topic": "shipping", "file": str(file)}
            response = await client.post(route + "/bridge", headers=AUTH, json=identity)
            assert response.status == 403
            response = await client.post(route + "/bridge", headers=headers, json={**identity, "pid": process.pid + 1})
            assert response.status == 403
            response = await client.post(route + "/bridge", headers=headers, json=identity)
            assert response.status == 204
            exact_route = "/terminal/native-sessions/native-a/resume"
            response = await client.post(exact_route, headers=AUTH, json={"file": str(file)})
            assert response.status == 400
            exact = await (await client.post(exact_route, headers=AUTH)).json()
            assert exact["native_session_id"] == "native-a" and exact["id"] == terminal_id
            assert str(file) not in json.dumps(exact) and bridge_token not in json.dumps(exact)
            clear = {"pid": process.pid, "revision": 3, "session_id": None, "topic": None, "file": None}
            assert (await client.post(route + "/bridge", headers=headers, json=clear)).status == 204
            assert (await client.post(route + "/bridge", headers=headers, json=identity)).status == 409
            with pytest.raises(WSServerHandshakeError) as refused:
                await attach(client, exact)
            assert refused.value.status == 401
            stopped = await (await client.post(route + "/stop", headers=AUTH)).json()
            assert stopped["native_session_id"] is None
            assert stopped["native_history"] == [{"session_id": "native-a", "topic": "shipping"}]
            fresh = await (await client.post(route + "/resume", headers=AUTH)).json()
            assert fresh["native_session_id"] is None
            response = await client.post(route + "/bridge", headers=headers,
                                         json={**identity, "pid": session.process.pid, "revision": 99})
            assert response.status == 403
            assert session.native_id is None
            await client.post(route + "/stop", headers=AUTH)
            # The fixture's echo process never attests to a native identity.
            monkeypatch.setattr(terminal, "NATIVE_START_SECONDS", 0.1)
            response = await client.post(exact_route, headers=AUTH)
            assert response.status == 409 and (await response.json())["error"] == "NATIVE_SESSION_UNVERIFIED"
            assert session.process is None and not session.ticket and session.native_id is None
            file.write_text(json.dumps({"type": "session", "id": "native-a", "cwd": str(tmp_path)}) + "\n",
                            encoding="utf-8")
            response = await client.post(exact_route, headers=AUTH)
            assert response.status == 404 and (await response.json())["error"] == "NATIVE_SESSION_MISSING"
            response = await client.post("/terminal/native-sessions/unmanaged/resume", headers=AUTH)
            assert response.status == 404 and (await response.json())["error"] == "NATIVE_SESSION_NOT_MANAGED"
    asyncio.run(scenario())


@pytest.fixture
def pi_service(service, tmp_path, monkeypatch):
    bridge = Path(__file__).resolve().parents[1] / "integrations" / "pi"
    package = bridge / "node_modules" / "@earendil-works" / "pi-coding-agent"
    cli = package / "dist" / "bundle" / "cli.js"
    node = shutil.which("node")
    if not node or not cli.is_file():
        pytest.skip("Install the bridge's pinned npm dependencies for the offline native pi PTY proof")
    version = json.loads((package / "package.json").read_text(encoding="utf-8"))["version"]
    assert version == "1.7.0"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi-home"))
    monkeypatch.delenv("PI_CODING_AGENT_SESSION_DIR", raising=False)
    monkeypatch.setattr(terminal, "pi_command", lambda: [node, str(cli),
                        "--offline", "--no-extensions", "--no-skills", "--no-context-files", "-e", str(bridge / "index.ts")])
    config = tmp_path / "config" / "agents" / "shipping" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace(
        "tests.test_deployment:SnapshotModel", f"{__name__}:TerminalEchoModel"), encoding="utf-8")
    return service


async def wait_binding(client, terminal_id, predicate):
    async with asyncio.timeout(20):
        while True:
            data = await (await client.get("/terminal/sessions", headers=AUTH)).json()
            row = next(item for item in data["sessions"] if item["id"] == terminal_id)
            if predicate(row):
                return row
            await asyncio.sleep(0.05)


async def send(socket, text):
    await socket.send_json({"type": "input", "data": text})


def test_real_pi_pty_tracks_interleaved_sessions_and_recovers_exact_history(pi_service, tmp_path):
    async def scenario():
        manager = pi_service[terminal.TERMINALS]
        async with TestClient(TestServer(pi_service)) as client:
            first = await create(client)
            second = await create(client)
            a, b = first["id"], second["id"]
            assert first["workspace"] == second["workspace"] == "default"
            ws_a, ws_b = await attach(client, first), await attach(client, second)
            initial = await asyncio.gather(*(wait_binding(client, identifier, lambda row: row["native_session_id"])
                                             for identifier in (a, b)))
            native_a, native_b = (row["native_session_id"] for row in initial)
            assert native_a != native_b and all(row["topic"] is None for row in initial)
            await asyncio.gather(*(send(socket, "/topic shipping\r") for socket in (ws_a, ws_b)))
            await asyncio.gather(*(wait_binding(client, identifier, lambda row: row["topic"] == "shipping")
                                   for identifier in (a, b)))
            for socket, marker in ((ws_a, "alpha-one"), (ws_b, "bravo-one"), (ws_a, "alpha-two")):
                await send(socket, marker + "\r")
                await until(socket, "model-v1:" + marker)
            stopped = await (await client.post(f"/terminal/sessions/{a}/stop", headers=AUTH)).json()
            assert stopped["native_session_id"] is None and stopped["native_history"][0]["session_id"] == native_a
            await send(ws_b, "bravo-two\r")
            await until(ws_b, "model-v1:bravo-two")
            await send(ws_b, "/name workbench-bravo\r")
            await until(ws_b, "Session name set: workbench-bravo")
            tasks = (await (await client.get("/tasks", headers=AUTH)).json())["tasks"]
            assert [item["session_id"] for item in reversed(tasks)] == [native_a, native_b, native_a, native_b]
            assert all(item["topic"] == "shipping" for item in tasks)

            exact = f"/terminal/native-sessions/{native_a}/resume"
            response = await client.post(exact, headers=AUTH)
            assert response.status == 200, await response.text()
            restored = await response.json()
            assert (restored["id"], restored["native_session_id"], restored["topic"]) == (a, native_a, "shipping")
            ws_a = await attach(client, restored)
            previous = await until(ws_a, "alpha-two")
            assert "bravo-two" not in previous
            await send(ws_a, "alpha-three\r")
            await until(ws_a, "model-v1:alpha-three")
            await send(ws_b, "/clone\r")
            fork = await wait_binding(client, b, lambda row: row["native_session_id"] not in (None, native_b))
            assert fork["topic"] == "shipping"
            fork_id = fork["native_session_id"]
            assert {item["session_id"] for item in fork["native_history"]} == {native_b, fork_id}
            await send(ws_b, "bravo-fork\r")
            await until(ws_b, "model-v1:bravo-fork")
            latest = (await (await client.get("/tasks", headers=AUTH)).json())["tasks"][0]
            assert latest["session_id"] == fork_id
            await send(ws_b, "/name workbench-fork\r")
            await until(ws_b, "Session name set: workbench-fork")
            await ws_b.send_json({"type": "resize", "cols": 120, "rows": 28})
            await send(ws_b, "/resume\r")
            selector = await until(ws_b, "Resume Session (Current Folder)")
            if "workbench-bravo" not in selector:
                await until(ws_b, "workbench-bravo")
            await send(ws_b, "workbench-bravo\r")
            resumed = await wait_binding(client, b, lambda row: row["native_session_id"] == native_b)
            assert resumed["topic"] == "shipping"

            await client.post(f"/terminal/sessions/{a}/stop", headers=AUTH)
            history = Path(manager.sessions[a].native_history[native_a]["file"])
            assert history.resolve().is_relative_to(tmp_path.resolve())
            original = history.read_bytes()
            history.unlink()
            response = await client.post(exact, headers=AUTH)
            assert response.status == 404 and (await response.json())["error"] == "NATIVE_SESSION_MISSING"
            assert not history.exists() and manager.sessions[a].process is None
            assert manager.sessions[b].native_id == native_b
            await send(ws_b, "/quit\r")
            exited = await wait_binding(client, b, lambda row: row["status"] == "stopped")
            assert exited["native_session_id"] is None and exited["topic"] is None
            # A restart must recover by the persisted association, with no active binding carried over.
            history.write_bytes(original)
        restarted, _ = application(tmp_path / "service.toml")
        async with TestClient(TestServer(restarted)) as client:
            manager = restarted[terminal.TERMINALS]
            assert manager.sessions[a].native_id is None
            response = await client.post(exact, headers=AUTH)
            assert response.status == 200, await response.text()
            assert (await response.json())["native_session_id"] == native_a
    asyncio.run(scenario())


def test_real_pi_pty_cold_recovers_fork_in_its_actual_isolated_workspace(pi_service):
    async def scenario():
        manager = pi_service[terminal.TERMINALS]
        async with TestClient(TestServer(pi_service)) as client:
            first = await create(client, mode="isolated")
            a = first["id"]
            ws_a = await attach(client, first)
            initial = await wait_binding(client, a, lambda row: row["native_session_id"])
            native_a = initial["native_session_id"]
            await send(ws_a, "/topic shipping\r")
            await wait_binding(client, a, lambda row: row["topic"] == "shipping")
            await send(ws_a, "isolated-original\r")
            await until(ws_a, "model-v1:isolated-original")
            await send(ws_a, "/name isolated-origin\r")
            await until(ws_a, "Session name set: isolated-origin")
            await client.post(f"/terminal/sessions/{a}/stop", headers=AUTH)

            second = await create(client, mode="isolated")
            b = second["id"]
            ws_b = await attach(client, second)
            await wait_binding(client, b, lambda row: row["native_session_id"])
            await ws_b.send_json({"type": "resize", "cols": 240, "rows": 28})
            await send(ws_b, "/resume\r")
            await until(ws_b, "Resume Session (Current Folder)")
            await send(ws_b, "\t")
            selector = await until(ws_b, "Resume Session (All)")
            if "isolated-origin" not in selector:
                await until(ws_b, "isolated-origin")
            await send(ws_b, "isolated-origin\r")
            await wait_binding(client, b, lambda row: row["native_session_id"] == native_a)
            await send(ws_b, "/clone\r")
            fork = await wait_binding(client, b, lambda row: row["native_session_id"] not in (None, native_a))
            fork_id = fork["native_session_id"]
            await send(ws_b, "isolated-fork\r")
            await until(ws_b, "model-v1:isolated-fork")
            source = manager.sessions[b]
            fork_file = Path(source.native_history[fork_id]["file"])
            if os.name == "nt":
                fork_file = Path("\\\\?\\" + str(fork_file))
            with fork_file.open(encoding="utf-8") as stream:
                assert Path(json.loads(stream.readline())["cwd"]) == manager.sessions[a].workspace
            await client.post(f"/terminal/sessions/{b}/stop", headers=AUTH)

            response = await client.post(f"/terminal/native-sessions/{fork_id}/resume", headers=AUTH)
            assert response.status == 200, await response.text()
            restored = await response.json()
            assert (restored["native_session_id"], restored["topic"]) == (fork_id, "shipping")
            assert restored["mode"] == "isolated" and restored["workspace"] == first["workspace"]
            assert source.process is None and source.workspace.name == second["workspace"]
            socket = await attach(client, restored)
            await until(socket, "isolated-fork")
    asyncio.run(scenario())


def test_real_pi_pty_reports_long_registered_topic(pi_service, tmp_path):
    topic = "shipping-" + "x" * 120
    config = tmp_path / "config" / "topics" / "shipping.toml"
    config.write_text(config.read_text(encoding="utf-8").replace('topic = "shipping"', f'topic = "{topic}"'),
                      encoding="utf-8")
    settings = tmp_path / "service.toml"
    settings.write_text(settings.read_text(encoding="utf-8").replace('default_topic="shipping"', f'default_topic="{topic}"'),
                        encoding="utf-8")
    app, _ = application(settings)

    async def scenario():
        async with TestClient(TestServer(app)) as client:
            receipt = await create(client)
            identifier = receipt["id"]
            socket = await attach(client, receipt)
            initial = await wait_binding(client, identifier, lambda row: row["native_session_id"])
            await send(socket, f"/topic {topic}\r")
            await send(socket, "long-topic-turn\r")
            await until(socket, "model-v1:long-topic-turn")
            native_id = initial["native_session_id"]
            task = (await (await client.get("/tasks", headers=AUTH)).json())["tasks"][0]
            assert (task["session_id"], task["topic"]) == (native_id, topic)
            rows = (await (await client.get("/terminal/sessions", headers=AUTH)).json())["sessions"]
            assert (rows[0]["native_session_id"], rows[0]["topic"]) == (native_id, topic)
    asyncio.run(scenario())
