"""Loopback-only pi PTYs. Browser credentials never enter URLs or process arguments."""
import asyncio
import codecs
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web


TICKET_SECONDS = 30
IDLE_SECONDS = 24 * 60 * 60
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
    title: str
    mode: str
    created_at: float
    last_active_at: float
    process: Pty | None = None
    ticket: str = ""
    ticket_until: float = 0
    activity: float = field(default_factory=time.monotonic)
    socket: web.WebSocketResponse | None = None
    replaced: asyncio.Event | None = None
    pump: asyncio.Task | None = None
    buffer: str = ""
    output_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def summary(self):
        return {"id": self.id, "title": self.title, "workspace": self.workspace.name,
                "mode": self.mode, "status": "running" if self.process is not None else "stopped",
                "created_at": self.created_at, "last_active_at": self.last_active_at}


class TerminalManager:
    def __init__(self, root, token):
        self.root, self.token = Path(root).resolve(), token
        self.sessions = {}
        self.pending = set()
        self.lock = asyncio.Lock()
        self.dirty = False
        # Blocking PTY reads must never exhaust asyncio's shared executor used
        # by workflow work, terminal writes, or process termination.
        self.readers = ThreadPoolExecutor(max_workers=MAX_SESSIONS, thread_name_prefix="terminal-read")
        self.closing = False

    def load(self):
        # Called only after the runtime has acquired this state directory's host lease.
        path = self.root / "sessions.json"
        if not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or set(payload) != {"sessions"} or not isinstance(payload["sessions"], list):
                raise ValueError
            sessions = {}
            for item in payload["sessions"]:
                if (not isinstance(item, dict) or set(item) != {"id", "title", "workspace", "mode", "status", "created_at", "last_active_at"}
                        or not isinstance(item["id"], str) or re.fullmatch(r"[0-9a-f]{32}", item["id"]) is None
                        or item["id"] in sessions or not valid_title(item["title"])
                        or item["mode"] not in ("default", "isolated") or item["status"] not in ("running", "stopped")
                        or any(type(item[key]) not in (int, float) or not math.isfinite(item[key]) or item[key] < 0
                               for key in ("created_at", "last_active_at"))
                        or item["workspace"] != ("default" if item["mode"] == "default" else item["id"])):
                    raise ValueError
                sessions[item["id"]] = Session(item["id"], self.root / item["workspace"], item["title"],
                                               item["mode"], item["created_at"], item["last_active_at"])
        except (ValueError, TypeError, KeyError, RecursionError):
            raise RuntimeError("Invalid terminal session metadata") from None
        self.sessions = sessions
        self.save()  # A previous process cannot survive as a resumable PTY in this host.

    def save(self):
        self.dirty = True
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root,
                                             prefix="sessions-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({"sessions": [session.summary() for session in self.sessions.values()]}, stream,
                          allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.root / "sessions.json")
            self.dirty = False
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def touch(self, session):
        session.activity, session.last_active_at = time.monotonic(), time.time()
        self.dirty = True

    def get(self, identifier):
        session = self.sessions.get(identifier)
        if session is None:
            raise web.HTTPNotFound(text='{"error":"TERMINAL_NOT_FOUND"}', content_type="application/json")
        return session

    async def locked(self, action, *args):
        async with self.lock:
            return await action(*args)

    def schedule(self, action, *args):
        # HTTP cancellation must not abandon a spawn/stop with a live OS process.
        pending = asyncio.create_task(self.locked(action, *args))
        self.pending.add(pending)
        def completed(task):
            self.pending.discard(task)
            if not task.cancelled():
                task.exception()
        pending.add_done_callback(completed)
        return pending

    async def run(self, action, *args):
        if self.closing:
            raise web.HTTPServiceUnavailable(text='{"error":"TERMINAL_UNAVAILABLE"}', content_type="application/json")
        return await asyncio.shield(self.schedule(action, *args))

    def issue_ticket(self, session):
        session.ticket = secrets.token_urlsafe(32)
        session.ticket_until = time.monotonic() + TICKET_SECONDS
        return {**session.summary(), "ticket": session.ticket, "expires_in": TICKET_SECONDS}

    async def make_room(self):
        running = [session for session in self.sessions.values() if session.process is not None]
        if len(running) < MAX_SESSIONS:
            return
        detached = [session for session in running if session.socket is None or session.socket.closed]
        if not detached:
            raise web.HTTPServiceUnavailable(text='{"error":"TERMINAL_LIMIT"}', content_type="application/json")
        await self.stop_session(min(detached, key=lambda session: session.activity))

    async def create(self, port, mode="default", title=None):
        return await self.run(self.create_session, port, mode, title)

    async def create_session(self, port, mode, title):
        command = pi_command()  # Fail before creating any workspace/process or evicting a session.
        identifier = secrets.token_hex(16)
        workspace = self.root / ("default" if mode == "default" else identifier)
        self.check_workspace(workspace)
        await self.make_room()
        workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        now = time.time()
        session = Session(identifier, workspace, title or "pi", mode, now, now)
        await self.spawn(session, port, command)
        self.sessions[identifier] = session
        try:
            self.save()
        except OSError:
            await self.stop_session(session, persist=False)
            self.sessions.pop(identifier)
            raise
        return self.issue_ticket(session)

    def check_workspace(self, workspace, *, must_exist=False):
        if workspace.resolve().parent != self.root or (must_exist and not workspace.is_dir()):
            raise web.HTTPNotFound(text='{"error":"TERMINAL_NOT_FOUND"}', content_type="application/json")

    async def spawn(self, session, port, command):
        env = {**os.environ, "TASK_SERVICE_URL": f"http://127.0.0.1:{port}",
               "TASK_API_TOKEN": self.token, "TERM": "xterm-256color"}
        session.process = await asyncio.to_thread(Pty, command, session.workspace, env)
        session.buffer = ""
        self.touch(session)
        session.pump = asyncio.create_task(self.pump(session, session.process))

    async def resume(self, identifier, port):
        session = self.get(identifier)
        self.check_workspace(session.workspace, must_exist=True)
        if session.process is not None and not session.process.alive():
            await self.stop_session(session)
        if session.process is None:
            command = [*pi_command(), "--continue"]
            await self.make_room()
            await self.spawn(session, port, command)
            try:
                self.save()
            except OSError:
                await self.stop_session(session, persist=False)
                raise
        return self.issue_ticket(session)

    async def ticket(self, identifier):
        session = self.get(identifier)
        if session.process is None or not session.process.alive():
            raise web.HTTPNotFound(text='{"error":"TERMINAL_NOT_FOUND"}', content_type="application/json")
        return self.issue_ticket(session)

    async def rename(self, identifier, title):
        session = self.get(identifier)
        previous = session.title
        session.title = title
        try:
            self.save()
        except OSError:
            session.title = previous
            raise
        return session.summary()

    async def pump(self, session, process):
        try:
            while True:
                data = await asyncio.get_running_loop().run_in_executor(self.readers, process.read)
                if not data:
                    break
                self.touch(session)
                async with session.output_lock:
                    # Keep recent output even while connected, so a new tab can redraw.
                    session.buffer = (session.buffer + data)[-BUFFER_CHARS:]
                    socket = session.socket
                    if socket is not None and not socket.closed:
                        try:
                            await asyncio.wait_for(socket.send_json({"type": "output", "data": data}), 5)
                        except (ConnectionError, RuntimeError, asyncio.TimeoutError):
                            await socket.close()
        except (OSError, EOFError):
            pass
        finally:
            # Never await the lifecycle lock here: stop holds it while draining this pump.
            if not self.closing and not process.closed:
                self.schedule(self.stop_exited, session, process)

    async def stop_exited(self, session, process):
        if session.process is process:
            await self.stop_session(session)

    async def stop(self, identifier):
        session = self.get(identifier)
        await self.stop_session(session)
        return session.summary()

    async def stop_session(self, session, *, persist=True):
        if session.process is None:
            return
        session.ticket = ""
        socket, session.socket = session.socket, None
        session.replaced = None
        await asyncio.to_thread(session.process.close)
        if socket is not None:
            await socket.close()
        if session.pump is not None:
            await session.pump
        session.process, session.pump = None, None
        session.buffer = ""
        if persist:
            self.save()

    async def remove(self, identifier):
        session = self.sessions.get(identifier)
        if session is None:
            return
        await self.stop_session(session)
        del self.sessions[identifier]
        try:
            self.save()
        except OSError:
            self.sessions[identifier] = session
            raise
        # Preserve workspace artifacts; never recursively delete user/Agent files.

    async def sweep(self):
        now = time.monotonic()
        for session in list(self.sessions.values()):
            if session.process is not None and (not session.process.alive() or now - session.activity > IDLE_SECONDS):
                await self.stop_session(session)
        if self.dirty:
            self.save()

    async def reap(self):
        while not self.closing:
            await asyncio.sleep(1)
            if not self.closing:
                try:
                    await self.run(self.sweep)
                except OSError:
                    # Retry the checkpoint on the next tick without exposing paths/secrets.
                    logging.getLogger(__name__).warning("Terminal lifecycle checkpoint failed; will retry")

    async def close(self):
        self.closing = True
        await asyncio.gather(*self.pending, return_exceptions=True)
        try:
            async with self.lock:
                for session in self.sessions.values():
                    await self.stop_session(session, persist=False)
                if self.sessions or self.dirty:
                    self.save()
        finally:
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


def valid_title(title):
    return isinstance(title, str) and bool(title.strip()) and len(title) <= 80


def install_terminal(app, root, token):
    manager = TerminalManager(root, token)
    app[TERMINALS] = manager

    async def lifetime(app):
        manager.load()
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
        if (not isinstance(body, dict) or body.keys() - {"mode", "title"}
                or body.get("mode", "default") not in ("default", "isolated")
                or ("title" in body and not valid_title(body["title"]))):
            return error("INVALID_TERMINAL_REQUEST", 400)
        try:
            receipt = await manager.create(port, body.get("mode", "default"), body.get("title"))
        except (OSError, ImportError, RuntimeError):
            return error("TERMINAL_UNAVAILABLE", 503)
        return web.json_response(receipt, status=201, headers={"Cache-Control": "no-store"})

    async def ticket(request):
        require_loopback(request)
        receipt = await manager.run(manager.ticket, request.match_info["id"])
        return web.json_response(receipt, headers={"Cache-Control": "no-store"})

    async def listing(request):
        require_loopback(request)
        async with manager.lock:
            sessions = sorted((session.summary() for session in manager.sessions.values()),
                              key=lambda item: (item["status"] != "running", -item["last_active_at"], item["id"]))
        return web.json_response({"sessions": sessions}, headers={"Cache-Control": "no-store"})

    async def resume(request):
        port = require_loopback(request)
        try:
            receipt = await manager.run(manager.resume, request.match_info["id"], port)
        except (OSError, ImportError, RuntimeError):
            return error("TERMINAL_UNAVAILABLE", 503)
        return web.json_response(receipt, headers={"Cache-Control": "no-store"})

    async def rename(request):
        require_loopback(request)
        try:
            body = await request.json()
        except (ValueError, LookupError, RecursionError):
            return error("INVALID_TERMINAL_REQUEST", 400)
        if not isinstance(body, dict) or body.keys() != {"title"} or not valid_title(body["title"]):
            return error("INVALID_TERMINAL_REQUEST", 400)
        try:
            receipt = await manager.run(manager.rename, request.match_info["id"], body["title"])
        except OSError:
            return error("TERMINAL_UNAVAILABLE", 503)
        return web.json_response(receipt, headers={"Cache-Control": "no-store"})

    async def stop(request):
        require_loopback(request)
        try:
            receipt = await manager.run(manager.stop, request.match_info["id"])
        except OSError:
            return error("TERMINAL_UNAVAILABLE", 503)
        return web.json_response(receipt, headers={"Cache-Control": "no-store"})

    async def delete(request):
        require_loopback(request)
        try:
            await manager.run(manager.remove, request.match_info["id"])
        except OSError:
            return error("TERMINAL_UNAVAILABLE", 503)
        return web.Response(status=204)

    async def websocket(request):
        require_loopback(request)
        protocols = [part.strip() for part in request.headers.get("Sec-WebSocket-Protocol", "").split(",")]
        socket = web.WebSocketResponse(protocols=("terminal",), heartbeat=20, max_msg_size=32 * 1024)
        session = None
        replaced = asyncio.Event()
        replacement_wait = receive = None
        try:
            async with manager.lock:
                session = manager.sessions.get(request.match_info["id"])
                if (manager.closing or session is None or session.process is None or not session.process.alive()
                        or not session.ticket or time.monotonic() >= session.ticket_until
                        or len(protocols) != 2 or protocols[0] != "terminal" or not protocols[1].isascii()
                        or not secrets.compare_digest(protocols[1], session.ticket)):
                    return error("INVALID_TERMINAL_TICKET", 401)
                if not socket.can_prepare(request).ok:
                    return error("EXPECTED_WEBSOCKET", 400)
                session.ticket = ""  # Consumption and takeover share the lifecycle lock.
                async with session.output_lock:
                    await socket.prepare(request)
                    previous = session.replaced
                    session.socket = socket
                    session.replaced = replaced
                    if previous is not None:
                        previous.set()
                    if session.buffer:
                        await asyncio.wait_for(socket.send_json({"type": "output", "data": session.buffer}), 5)
                    manager.touch(session)
            replacement_wait = asyncio.create_task(replaced.wait())
            while True:
                receive = asyncio.create_task(socket.receive())
                await asyncio.wait((receive, replacement_wait), return_when=asyncio.FIRST_COMPLETED)
                if replaced.is_set():
                    # Close from this handler after draining receive. aiohttp's
                    # cross-task close interrupts receive and closes the transport
                    # before the peer can ACK, turning 4001 into client-side 1006.
                    receive.cancel()
                    await asyncio.gather(receive, return_exceptions=True)
                    await socket.close(code=4001, message=b"replaced")
                    break
                message = receive.result()
                if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
                    break
                if session.socket is not socket or session.process is None:
                    break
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
                    manager.touch(session)
                except (ValueError, RecursionError, OSError, EOFError):
                    await socket.close(code=1008, message=b"Invalid terminal frame")
                    break
        finally:
            # Detach before awaiting: disconnect cancellation can interrupt the
            # child-task drain. An old handler must not detach its new owner.
            if session is not None and session.socket is socket:
                session.socket = None
                session.replaced = None
            tasks = [task for task in (replacement_wait, receive) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return socket

    app.cleanup_ctx.append(lifetime)
    app.on_shutdown.append(shutdown)
    app.router.add_post("/terminal/sessions", create)
    app.router.add_get("/terminal/sessions", listing)
    app.router.add_post("/terminal/sessions/{id}/ticket", ticket)
    app.router.add_post("/terminal/sessions/{id}/resume", resume)
    app.router.add_patch("/terminal/sessions/{id}", rename)
    app.router.add_post("/terminal/sessions/{id}/stop", stop)
    app.router.add_delete("/terminal/sessions/{id}", delete)
    app.router.add_get("/ws/terminal/{id}", websocket, name="terminal-websocket")
