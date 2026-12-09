"""Run the real platform PTY behind the HTTP ticket/WS boundary, without a model."""
import asyncio
import json
import os
from pathlib import Path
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
from tests.test_deployment import write_agent_and_topic


TOKEN = "terminal-contract-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ECHO = '''import os, sys, subprocess
print("READY", flush=True)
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


async def create(client):
    response = await client.post("/terminal/sessions", headers=AUTH, json={})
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
            assert (await client.post(f'/terminal/sessions/{receipt["id"]}/ticket', headers=AUTH)).status == 409
            await socket.close()
        assert not service[terminal.TERMINALS].sessions
    asyncio.run(scenario())
    assert TOKEN not in caplog.text


def test_real_pty_echo_resize_isolated_workspaces_reconnect_and_shutdown(service):
    async def scenario():
        # Two idle readers would otherwise starve writes and cleanup on this pool.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
        async with TestClient(TestServer(service)) as client:
            receipts = [await create(client), await create(client)]
            assert receipts[0]["workspace"] != receipts[1]["workspace"]
            manager = service[terminal.TERMINALS]
            sessions = [manager.sessions[receipt["id"]] for receipt in receipts]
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
            assert sessions[1].process.closed
            assert sessions[1].workspace.is_dir()
        assert all(session.process.closed for session in sessions)
        assert not manager.sessions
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
            assert (await client.delete(f'/terminal/sessions/{receipt["id"]}', headers=headers)).status == 204
            assert session.process.closed and session.workspace.is_dir()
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


def test_expired_rotated_tickets_invalid_frames_and_reaping(service, monkeypatch):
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
            await socket.receive()
            assert socket.closed and socket.close_code == 1008
            await asyncio.sleep(0.05)
            session.detached_at = time.monotonic() - terminal.DISCONNECT_SECONDS - 1
            async with asyncio.timeout(5):
                while manager.sessions or manager.removing:
                    await asyncio.sleep(0.05)
            assert session.process.closed
            assert (await client.post(ticket_path, headers=AUTH)).status == 404
            receipt = await create(client)
            session = manager.sessions[receipt["id"]]
            socket = await attach(client, receipt)
            await until(socket, "READY")
            monkeypatch.setattr(terminal, "IDLE_SECONDS", 0)
            async with asyncio.timeout(5):
                while manager.sessions or manager.removing:
                    await asyncio.sleep(0.05)
            assert session.process.closed
    asyncio.run(scenario())


def test_missing_pi_and_capacity_fail_explicitly(service, monkeypatch):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            monkeypatch.setattr(terminal, "MAX_SESSIONS", 1)
            await create(client)
            response = await client.post("/terminal/sessions", json={}, headers=AUTH)
            assert response.status == 503 and (await response.json())["error"] == "TERMINAL_LIMIT"
            await service[terminal.TERMINALS].close()
            service[terminal.TERMINALS].closing = False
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
        assert not manager.sessions and not manager.creating and not manager.removing
        assert spawned[0].closed and not spawned[0].alive()
    asyncio.run(scenario())


def test_process_exit_reaps_descendants(service):
    async def scenario():
        async with TestClient(TestServer(service)) as client:
            receipt = await create(client)
            manager = service[terminal.TERMINALS]
            session = manager.sessions[receipt["id"]]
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
                    while not session.process.closed:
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
