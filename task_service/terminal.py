"""Loopback-only pi PTYs. Browser credentials never enter URLs or process arguments."""
import asyncio
import codecs
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web


TICKET_SECONDS = 30
DISCONNECT_SECONDS = 60
IDLE_SECONDS = 1800
MAX_SESSIONS = 8
BUFFER_CHARS = 256 * 1024


def windows_process_job(pid):
    """A kill-on-close job owns descendants even if pi exits before its children."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                    ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                    ("max_working_set", ctypes.c_size_t), ("active_limit", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                    ("scheduling", wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io", ctypes.c_uint64 * 6),
                    ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                    ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        process = kernel.OpenProcess(0x0101, False, pid)  # SET_QUOTA | TERMINATE
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(job, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(process)
    except BaseException:
        kernel.CloseHandle(job)
        raise
    return lambda: kernel.CloseHandle(job)


def pi_command():
    """Use the installed bridge and the trusted host's pi installation, never request data."""
    extension = Path(sys.prefix) / "share/session-agent-runtime/integrations/pi/index.ts"
    if not extension.is_file():
        raise FileNotFoundError("Installed pi bridge is missing")
    executable = shutil.which("pi.cmd" if os.name == "nt" else "pi")
    if executable is None:
        raise FileNotFoundError("pi is not installed")
    if os.name == "nt":
        # npm's Windows shim is a batch file. Execute its fixed JS entry directly,
        # so neither cmd.exe quoting nor the workspace's PATH can inject a command.
        entry = Path(executable).parent / "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
        node = shutil.which("node.exe")
        if node is None or not entry.is_file():
            raise FileNotFoundError("npm pi installation is incomplete")
        return [node, str(entry), "-e", str(extension)]
    return [executable, "-e", str(extension)]


class Pty:
    def __init__(self, command, cwd, env):
        self.closed = False
        if os.name == "nt":
            from winpty import PtyProcess
            self.process = PtyProcess.spawn(command, cwd=str(cwd), env=env, dimensions=(24, 80))
            self.pid = self.process.pid
            try:
                self.close_job = windows_process_job(self.pid)
            except BaseException:
                self.process.close(force=True)
                raise
        else:
            import pty
            self.master, slave = pty.openpty()
            try:
                self.process = subprocess.Popen(command, cwd=cwd, env=env, stdin=slave,
                    stdout=slave, stderr=slave, start_new_session=True)
            except BaseException:
                os.close(self.master)
                raise
            finally:
                os.close(slave)
            self.pid = self.process.pid
            self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
            self.resize(80, 24)

    def read(self):
        if os.name == "nt":
            try:
                while True:
                    data = self.process.read(4096)
                    if data:
                        return data
            except EOFError:
                return ""
        try:
            while True:
                raw = os.read(self.master, 4096)
                data = self.decoder.decode(raw, final=not raw)
                if data or not raw:
                    return data
        except OSError:
            return ""

    def write(self, data):
        if os.name == "nt":
            self.process.write(data)
        else:
            remaining = data.encode("utf-8")
            while remaining:
                remaining = remaining[os.write(self.master, remaining):]

    def resize(self, cols, rows):
        if os.name == "nt":
            self.process.setwinsize(rows, cols)
        else:
            import fcntl
            import struct
            import termios
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def alive(self):
        return not self.closed and (self.process.isalive() if os.name == "nt" else self.process.poll() is None)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if os.name == "nt":
            self.close_job()
            with suppress(OSError):
                self.process.fileobj.shutdown(socket.SHUT_RDWR)
            self.process.close(force=True)
        else:
            with suppress(ProcessLookupError):
                os.killpg(self.pid, signal.SIGKILL)
            self.process.wait(timeout=10)
            os.close(self.master)


@dataclass
class Session:
    id: str
    workspace: Path
    process: Pty
    ticket: str = ""
    ticket_until: float = 0
    detached_at: float | None = field(default_factory=time.monotonic)
    activity: float = field(default_factory=time.monotonic)
    socket: web.WebSocketResponse | None = None
    pump: asyncio.Task | None = None
    buffer: str = ""


class TerminalManager:
    def __init__(self, root, token):
        self.root, self.token = root, token
        self.sessions = {}
        self.creating = set()
        self.removing = set()
        # Blocking PTY reads must never exhaust asyncio's shared executor used
        # by workflow work, terminal writes, or process termination.
        self.readers = ThreadPoolExecutor(max_workers=MAX_SESSIONS, thread_name_prefix="terminal-read")
        self.closing = False

    def issue_ticket(self, session):
        session.ticket = secrets.token_urlsafe(32)
        session.ticket_until = time.monotonic() + TICKET_SECONDS
        return {"id": session.id, "ticket": session.ticket, "expires_in": TICKET_SECONDS,
                "workspace": session.workspace.name}

    async def create(self, port):
        if self.closing or len(self.sessions) + len(self.creating) + len(self.removing) >= MAX_SESSIONS:
            raise web.HTTPServiceUnavailable(text='{"error":"TERMINAL_LIMIT"}', content_type="application/json")
        command = pi_command()  # Fail before creating any workspace/process.
        pending = asyncio.create_task(self.spawn(port, command))
        self.creating.add(pending)
        def completed(task):
            self.creating.discard(task)
            if not task.cancelled():
                task.exception()  # Retrieve failure even if the HTTP caller disconnected.
        pending.add_done_callback(completed)
        return await asyncio.shield(pending)

    async def spawn(self, port, command):
        identifier = secrets.token_hex(16)
        workspace = self.root / identifier
        workspace.mkdir(parents=True, mode=0o700)
        env = {**os.environ, "TASK_SERVICE_URL": f"http://127.0.0.1:{port}",
               "TASK_API_TOKEN": self.token, "TERM": "xterm-256color"}
        try:
            process = await asyncio.to_thread(Pty, command, workspace, env)
        except Exception:
            workspace.rmdir()
            raise
        session = Session(identifier, workspace, process)
        self.sessions[identifier] = session
        session.pump = asyncio.create_task(self.pump(session))
        return self.issue_ticket(session)

    async def pump(self, session):
        try:
            while True:
                data = await asyncio.get_running_loop().run_in_executor(self.readers, session.process.read)
                if not data:
                    break
                session.activity = time.monotonic()
                socket = session.socket
                if socket is None or not socket.prepared or socket.closed:
                    session.buffer = (session.buffer + data)[-BUFFER_CHARS:]
                else:
                    try:
                        await asyncio.wait_for(socket.send_json({"type": "output", "data": data}), 5)
                    except (ConnectionError, RuntimeError, asyncio.TimeoutError):
                        session.buffer = (session.buffer + data)[-BUFFER_CHARS:]
                        await socket.close()
        except (OSError, EOFError):
            pass
        finally:
            await self.remove(session.id, from_pump=True)

    async def remove(self, identifier, *, from_pump=False):
        session = self.sessions.pop(identifier, None)
        if session is None:
            return
        pending = asyncio.create_task(self.dispose(session, from_pump=from_pump))
        self.removing.add(pending)
        pending.add_done_callback(self.removing.discard)
        await asyncio.shield(pending)

    async def dispose(self, session, *, from_pump):
        await asyncio.to_thread(session.process.close)
        if session.socket is not None:
            await session.socket.close()
        if session.pump is not None and not from_pump:
            await session.pump
        # Preserve workspace artifacts; never recursively delete user/Agent files.

    async def reap(self):
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            for session in list(self.sessions.values()):
                if (not session.process.alive()
                        or (session.detached_at is not None and now - session.detached_at >= DISCONNECT_SECONDS)
                        or now - session.activity >= IDLE_SECONDS):
                    await self.remove(session.id)

    async def close(self):
        self.closing = True
        await asyncio.gather(*self.creating, return_exceptions=True)
        await asyncio.gather(*(self.remove(identifier) for identifier in list(self.sessions)))
        await asyncio.gather(*self.removing)
        self.readers.shutdown(wait=True)


TERMINALS = web.AppKey("terminals", TerminalManager)


def require_loopback(request):
    address = request.transport.get_extra_info("sockname") if request.transport is not None else None
    try:
        host = urlsplit("//" + request.host)
        origin = urlsplit(request.headers["Origin"]) if "Origin" in request.headers else None
        local = (address and address[0] == "127.0.0.1" and request.remote == "127.0.0.1"
                 and host.hostname == "127.0.0.1" and (origin is None or
                 (origin.hostname == "127.0.0.1" and origin.scheme in {"http", "https"})))
    except ValueError:
        local = False
    if not local:
        raise web.HTTPForbidden(text='{"error":"TERMINAL_LOOPBACK_ONLY"}', content_type="application/json")
    return address[1]


def is_same_origin_browser(request):
    """Authorize tokenless browsers only at the transport's exact local origin.

    The credentialed terminal boundary still allows loopback development proxies;
    they must not grant the same trust as the service's own browser origin.
    """
    try:
        port = require_loopback(request)
    except web.HTTPForbidden:
        return False
    authority = f"127.0.0.1:{port}"
    if request.headers.getall("Host", []) != [authority]:
        return False
    origins = request.headers.getall("Origin", [])
    sites = request.headers.getall("Sec-Fetch-Site", [])
    # Compare serialized origins, not just hostnames. Reject duplicates and
    # conflicting signals, including cross-site Origin + same-origin Fetch-Site.
    if origins and origins != [f"{request.scheme}://{authority}"]:
        return False
    if sites and sites != ["same-origin"]:
        return False
    if request.method in ("GET", "HEAD"):
        return bool(origins or sites)
    return bool(origins)  # Writes and terminal ticket issuance require Origin.


def error(code, status):
    return web.json_response({"error": code}, status=status, headers={"Cache-Control": "no-store"})


def install_terminal(app, root, token):
    manager = TerminalManager(root, token)
    app[TERMINALS] = manager

    async def lifetime(app):
        reaper = asyncio.create_task(manager.reap())
        try:
            yield
        finally:
            reaper.cancel()
            with suppress(asyncio.CancelledError):
                await reaper
            await manager.close()

    async def shutdown(app):
        # aiohttp waits for handlers after on_shutdown, so close WS before that wait.
        await manager.close()

    async def create(request):
        port = require_loopback(request)
        try:
            body = await request.json()
        except (ValueError, LookupError, RecursionError):
            return error("INVALID_TERMINAL_REQUEST", 400)
        if body != {}:
            return error("INVALID_TERMINAL_REQUEST", 400)
        try:
            receipt = await manager.create(port)
        except (OSError, ImportError, RuntimeError):
            return error("TERMINAL_UNAVAILABLE", 503)
        return web.json_response(receipt, status=201, headers={"Cache-Control": "no-store"})

    async def ticket(request):
        require_loopback(request)
        session = manager.sessions.get(request.match_info["id"])
        if session is None:
            return error("TERMINAL_NOT_FOUND", 404)
        if session.socket is not None:
            return error("TERMINAL_CONNECTED", 409)
        return web.json_response(manager.issue_ticket(session), headers={"Cache-Control": "no-store"})

    async def delete(request):
        require_loopback(request)
        await manager.remove(request.match_info["id"])
        return web.Response(status=204)

    async def websocket(request):
        require_loopback(request)
        session = manager.sessions.get(request.match_info["id"])
        protocols = [part.strip() for part in request.headers.get("Sec-WebSocket-Protocol", "").split(",")]
        if (session is None or not session.ticket or time.monotonic() >= session.ticket_until
                or len(protocols) != 2 or protocols[0] != "terminal" or not protocols[1].isascii()
                or not secrets.compare_digest(protocols[1], session.ticket)):
            return error("INVALID_TERMINAL_TICKET", 401)
        if session.socket is not None:
            return error("TERMINAL_CONNECTED", 409)
        socket = web.WebSocketResponse(protocols=("terminal",), heartbeat=20, max_msg_size=32 * 1024)
        if not socket.can_prepare(request).ok:
            return error("EXPECTED_WEBSOCKET", 400)
        session.ticket = ""  # Consume before the first await; concurrent replay cannot attach.
        session.socket = socket
        session.detached_at = None
        try:
            await socket.prepare(request)
            if session.buffer:
                await socket.send_json({"type": "output", "data": session.buffer})
                session.buffer = ""
            async for message in socket:
                if message.type != WSMsgType.TEXT:
                    await socket.close(code=1008, message=b"Invalid terminal frame")
                    break
                try:
                    frame = json.loads(message.data)
                    if not isinstance(frame, dict):
                        raise ValueError
                    if frame.keys() == {"type", "data"} and frame["type"] == "input" and isinstance(frame["data"], str):
                        await asyncio.to_thread(session.process.write, frame["data"])
                    elif (frame.keys() == {"type", "cols", "rows"} and frame["type"] == "resize"
                          and all(type(frame[key]) is int and 2 <= frame[key] <= 500 for key in ("cols", "rows"))):
                        session.process.resize(frame["cols"], frame["rows"])
                    else:
                        raise ValueError
                    session.activity = time.monotonic()
                except (ValueError, RecursionError, OSError, EOFError):
                    await socket.close(code=1008, message=b"Invalid terminal frame")
                    break
        finally:
            session.socket = None
            session.detached_at = time.monotonic()
        return socket

    app.cleanup_ctx.append(lifetime)
    app.on_shutdown.append(shutdown)
    app.router.add_post("/terminal/sessions", create)
    app.router.add_post("/terminal/sessions/{id}/ticket", ticket)
    app.router.add_delete("/terminal/sessions/{id}", delete)
    app.router.add_get("/ws/terminal/{id}", websocket, name="terminal-websocket")
