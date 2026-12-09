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
NATIVE_START_SECONDS = 12
NATIVE_ID = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?")
TERMINAL_ID = re.compile(r"[0-9a-f]{32}")


def valid_native_id(value):
    return isinstance(value, str) and NATIVE_ID.fullmatch(value) is not None


def valid_native_record(record):
    return (isinstance(record, dict) and record.keys() == {"topic", "file"}
            and (record["topic"] is None or isinstance(record["topic"], str) and bool(record["topic"].strip()))
            and (record["file"] is None or isinstance(record["file"], str) and len(record["file"]) <= 32767
                 and "\0" not in record["file"] and Path(record["file"]).is_absolute()
                 and Path(record["file"]).suffix == ".jsonl"))


def terminal_workspace_mode(name):
    if name == "default":
        return "default"
    if TERMINAL_ID.fullmatch(name):
        return "isolated"
    return None


def native_file_path(filename):
    if os.name == "nt" and not filename.startswith("\\\\?\\"):
        # pi repeats the workspace path inside its session directory. The resulting
        # filename can exceed the Windows limit for ordinary Win32 paths.
        filename = os.path.abspath(filename)
        filename = "\\\\?\\UNC\\" + filename[2:] if filename.startswith("\\\\") else "\\\\?\\" + filename
    return Path(filename).resolve()


def native_file_workspace(path, identifier):
    """Read pi's session ID and working directory from its header."""
    try:
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            header = json.loads(stream.readline(64 * 1024))
        if (isinstance(header, dict) and header.get("type") == "session" and header.get("id") == identifier
                and isinstance(header.get("cwd"), str) and Path(header["cwd"]).is_absolute()):
            return Path(header["cwd"]).resolve()
    except (OSError, ValueError, RuntimeError, RecursionError):
        pass
    return None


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
class Bridge:
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    started: asyncio.Event = field(default_factory=asyncio.Event)
    revision: int = 0
    expected: tuple[str, Path] | None = None
    ready: asyncio.Future | None = None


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
    bridge: Bridge | None = None
    native_id: str | None = None
    native_topic: str | None = None
    native_history: dict = field(default_factory=dict)
    ticket_native_id: str | None = None

    def metadata(self):
        return {"id": self.id, "title": self.title, "workspace": self.workspace.name,
                "mode": self.mode, "status": "running" if self.process is not None else "stopped",
                "created_at": self.created_at, "last_active_at": self.last_active_at}

    def summary(self):
        return {**self.metadata(), "native_session_id": self.native_id,
                "topic": self.native_topic,
                "native_history": [{"session_id": identifier, "topic": record["topic"]}
                                   for identifier, record in self.native_history.items()]}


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
            fields = {"id", "title", "workspace", "mode", "status", "created_at", "last_active_at"}
            for item in payload["sessions"]:
                if (not isinstance(item, dict) or item.keys() - {"native_sessions"} != fields
                        or not isinstance(item["id"], str) or TERMINAL_ID.fullmatch(item["id"]) is None
                        or item["id"] in sessions or not valid_title(item["title"])
                        or item["mode"] not in ("default", "isolated") or item["status"] not in ("running", "stopped")
                        or any(type(item[key]) not in (int, float) or not math.isfinite(item[key]) or item[key] < 0
                               for key in ("created_at", "last_active_at"))
                        or not isinstance(item["workspace"], str)
                        or terminal_workspace_mode(item["workspace"]) != item["mode"]):
                    raise ValueError
                history = item.get("native_sessions", {})
                if not isinstance(history, dict) or any(
                    not valid_native_id(identifier) or not valid_native_record(record) or record["file"] is None
                    for identifier, record in history.items()
                ):
                    raise ValueError
                sessions[item["id"]] = Session(item["id"], self.root / item["workspace"], item["title"],
                                               item["mode"], item["created_at"], item["last_active_at"],
                                               native_history=history)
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
                records = [dict(session.metadata(), native_sessions=session.native_history) if session.native_history
                           else session.metadata() for session in self.sessions.values()]
                json.dump({"sessions": records}, stream, allow_nan=False)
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

    def issue_ticket(self, session, native_id=None):
        session.ticket = secrets.token_urlsafe(32)
        session.ticket_native_id = native_id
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
        await self.start_record(session, port, command)
        return self.issue_ticket(session)

    async def start_record(self, session, port, command, expected=None):
        existed = session.id in self.sessions
        history = session.native_history.copy()
        self.sessions[session.id] = session
        try:
            await self.spawn(session, port, command, expected)
            self.save()
        except (OSError, RuntimeError, ImportError, web.HTTPException):
            await self.stop_session(session, persist=False)
            if existed:
                session.native_history = history
            else:
                self.sessions.pop(session.id)
            raise

    def check_workspace(self, workspace, *, must_exist=False):
        if workspace.resolve().parent != self.root or (must_exist and not workspace.is_dir()):
            raise web.HTTPNotFound(text='{"error":"TERMINAL_NOT_FOUND"}', content_type="application/json")

    async def spawn(self, session, port, command, expected):
        bridge = Bridge(expected=expected, ready=asyncio.get_running_loop().create_future() if expected else None)
        session.bridge = bridge
        env = {**os.environ, "TASK_SERVICE_URL": f"http://127.0.0.1:{port}",
               "TASK_API_TOKEN": self.token, "TERM": "xterm-256color",
               "TASK_TERMINAL_ID": session.id, "TASK_TERMINAL_TOKEN": bridge.token}
        try:
            session.process = await asyncio.to_thread(Pty, command, session.workspace, env)
        finally:
            bridge.started.set()
        session.buffer = ""
        self.touch(session)
        session.pump = asyncio.create_task(self.pump(session, session.process))
        if bridge.ready is not None:
            try:
                await asyncio.wait_for(bridge.ready, NATIVE_START_SECONDS)
            except TimeoutError:
                pass
            identifier, path = expected
            if (session.native_id != identifier or not session.process.alive()
                    or native_file_workspace(path, identifier) != session.workspace.resolve()):
                raise web.HTTPConflict(text='{"error":"NATIVE_SESSION_UNVERIFIED"}', content_type="application/json")
            bridge.ready = None
            bridge.expected = None

    async def report(self, identifier, token, pid, revision, native_id, record):
        session = self.sessions.get(identifier)
        bridge = session.bridge if session is not None else None
        if bridge is None or not token.isascii() or not secrets.compare_digest(bridge.token, token):
            return error("INVALID_TERMINAL_BRIDGE", 403)
        # Startup proof must arrive while the lifecycle lock is held by resume.
        await bridge.started.wait()
        if session.bridge is not bridge or session.process is None or session.process.pid != pid:
            return error("INVALID_TERMINAL_BRIDGE", 403)
        if revision <= bridge.revision:
            return error("STALE_TERMINAL_BRIDGE", 409)
        bridge.revision = revision
        if bridge.expected is not None:
            expected_id, path = bridge.expected
            if (native_id != expected_id or record["file"] is None or native_file_path(record["file"]) != path
                    or native_file_workspace(path, expected_id) != session.workspace.resolve()):
                session.native_id, session.native_topic = None, None
                if not bridge.ready.done():
                    bridge.ready.set_result(None)
                return error("NATIVE_SESSION_UNVERIFIED", 409)
        if session.ticket_native_id is not None and native_id != session.ticket_native_id:
            session.ticket = ""
        session.native_id, session.native_topic = native_id, record["topic"]
        if native_id is not None and record["file"] is not None:
            session.native_history[native_id] = record
            self.dirty = True
        if bridge.ready is not None and not bridge.ready.done():
            bridge.ready.set_result(None)
        return web.Response(status=204)

    async def resume(self, identifier, port):
        session = self.get(identifier)
        self.check_workspace(session.workspace, must_exist=True)
        if session.process is not None and not session.process.alive():
            await self.stop_session(session)
        if session.process is None:
            command = [*pi_command(), "--continue"]
            await self.make_room()
            await self.start_record(session, port, command)
        return self.issue_ticket(session)

    async def resume_native(self, identifier, port):
        live = [s for s in self.sessions.values() if s.native_id == identifier
                and s.process is not None and s.process.alive()]
        if len(live) > 1:
            return error("NATIVE_SESSION_AMBIGUOUS", 409)
        if live:
            return self.issue_ticket(live[0], identifier)
        sources = [s for s in self.sessions.values() if identifier in s.native_history]
        if not sources:
            return error("NATIVE_SESSION_NOT_MANAGED", 404)
        paths = {}
        for source in sources:
            try:
                path = native_file_path(source.native_history[identifier]["file"])
            except (OSError, RuntimeError):
                continue
            workspace = native_file_workspace(path, identifier)
            if (workspace is not None and workspace.parent == self.root
                    and terminal_workspace_mode(workspace.name) is not None and workspace.is_dir()):
                paths.setdefault((path, workspace), []).append(source)
        if not paths:
            return error("NATIVE_SESSION_MISSING", 404)
        if len(paths) > 1:
            return error("NATIVE_SESSION_AMBIGUOUS", 409)
        (path, workspace), candidates = next(iter(paths.items()))
        # pi parses a .jsonl suffix as a path even when it is part of an ID.
        argument = str(path) if identifier.endswith(".jsonl") else identifier
        command = [*pi_command(), "--session", argument]
        await self.make_room()
        session = max((s for s in candidates if s.process is None and s.workspace == workspace),
                      key=lambda s: s.last_active_at, default=None)
        if session is None:
            source = max(candidates, key=lambda s: s.last_active_at)
            now = time.time()
            session = Session(secrets.token_hex(16), workspace, source.title, terminal_workspace_mode(workspace.name), now, now)
        await self.start_record(session, port, command, (identifier, path))
        return self.issue_ticket(session, identifier)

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
            bridge = session.bridge
            if session.process is process and bridge and bridge.ready is not None and not bridge.ready.done():
                bridge.ready.set_result(None)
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
        session.bridge = None
        session.native_id, session.native_topic = None, None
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

    async def resume_native(request):
        port = require_loopback(request)
        identifier = request.match_info["session_id"]
        if not valid_native_id(identifier) or await request.read():
            return error("INVALID_NATIVE_SESSION_REQUEST", 400)
        try:
            receipt = await manager.run(manager.resume_native, identifier, port)
        except (OSError, ImportError, RuntimeError):
            return error("TERMINAL_UNAVAILABLE", 503)
        if isinstance(receipt, web.Response):
            return receipt
        return web.json_response(receipt, headers={"Cache-Control": "no-store"})

    async def bridge_report(request):
        require_loopback(request)
        tokens = request.headers.getall("X-Terminal-Bridge", [])
        if len(tokens) != 1:
            return error("INVALID_TERMINAL_BRIDGE", 403)
        try:
            body = await request.json()
        except (ValueError, LookupError, RecursionError):
            return error("INVALID_TERMINAL_BRIDGE_REPORT", 400)
        if (not isinstance(body, dict) or body.keys() != {"pid", "revision", "session_id", "topic", "file"}
                or any(type(body[key]) is not int or not 0 < body[key] < 2**53 for key in ("revision", "pid"))):
            return error("INVALID_TERMINAL_BRIDGE_REPORT", 400)
        native_id = body["session_id"]
        record = {"topic": body["topic"], "file": body["file"]}
        if (not valid_native_record(record) or (native_id is not None and not valid_native_id(native_id))
                or (native_id is None and any(value is not None for value in record.values()))):
            return error("INVALID_TERMINAL_BRIDGE_REPORT", 400)
        return await manager.report(request.match_info["id"], tokens[0], body["pid"], body["revision"], native_id, record)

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
                        or (session.ticket_native_id is not None and session.ticket_native_id != session.native_id)
                        or len(protocols) != 2 or protocols[0] != "terminal" or not protocols[1].isascii()
                        or not secrets.compare_digest(protocols[1], session.ticket)):
                    return error("INVALID_TERMINAL_TICKET", 401)
                if not socket.can_prepare(request).ok:
                    return error("EXPECTED_WEBSOCKET", 400)
                native_id = session.ticket_native_id
                session.ticket = ""  # Consumption and takeover share the lifecycle lock.
                async with session.output_lock:
                    if native_id is not None and native_id != session.native_id:
                        return error("INVALID_TERMINAL_TICKET", 401)
                    await socket.prepare(request)
                    if native_id is not None and native_id != session.native_id:
                        await socket.close(code=1008, message=b"Native session changed")
                        return socket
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
    app.router.add_post("/terminal/native-sessions/{session_id}/resume", resume_native)
    app.router.add_post("/terminal/sessions/{id}/bridge", bridge_report)
    app.router.add_post("/terminal/sessions/{id}/ticket", ticket)
    app.router.add_post("/terminal/sessions/{id}/resume", resume)
    app.router.add_patch("/terminal/sessions/{id}", rename)
    app.router.add_post("/terminal/sessions/{id}/stop", stop)
    app.router.add_delete("/terminal/sessions/{id}", delete)
    app.router.add_get("/ws/terminal/{id}", websocket, name="terminal-websocket")
