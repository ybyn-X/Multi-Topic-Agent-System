"""Install and start the local task service, or stop an existing instance."""
import argparse
import asyncio
from contextlib import closing, contextmanager
import csv
import getpass
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time


@contextmanager
def lock(path):
    # SQLite releases its OS lock even if the launcher or worker is terminated.
    with closing(sqlite3.connect(path, timeout=0)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            raise BlockingIOError(str(path)) from exc
        yield


def running(instance):
    try:
        with lock(instance / "worker.lock"):
            return False
    except BlockingIOError:
        return True


def credentials(instance):
    private = instance / "private"
    private.mkdir(mode=0o700, exist_ok=True)
    if os.name == "nt":
        identity = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], encoding="ascii", errors="replace")
        sid = next(csv.reader([identity.strip()]))[-1]
        subprocess.run(["icacls", str(private), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"],
                       check=True, stdout=subprocess.DEVNULL)
    else:
        private.chmod(0o700)
    path = private / "credentials.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    saved.setdefault("TASK_API_TOKEN", os.environ.get("TASK_API_TOKEN") or secrets.token_urlsafe(32))
    if not saved.get("OPENAI_API_KEY") and not os.environ.get("OPENAI_API_KEY") and sys.stdin.isatty():
        key = getpass.getpass("Model API key (saved for this user; Enter for another provider): ")
        if key:
            saved["OPENAI_API_KEY"] = key
    pending = path.with_suffix(".tmp")
    with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as stream:
        json.dump(saved, stream)
    pending.replace(path)
    env = {**os.environ, "TASK_API_TOKEN": saved["TASK_API_TOKEN"]}
    if saved.get("OPENAI_API_KEY") and not env.get("OPENAI_API_KEY"):
        env["OPENAI_API_KEY"] = saved["OPENAI_API_KEY"]
    return env


def installed_release(repository, instance):
    revision = subprocess.check_output(["git", "-C", str(repository), "rev-parse", "--verify", "HEAD^{commit}"],
                                       text=True).strip()
    releases = instance / "releases"
    for candidate in sorted(releases.glob(revision + "*")):
        receipt = candidate / "REVISION"
        if receipt.is_file() and receipt.read_text(encoding="ascii").strip() == revision:
            return candidate
    release = releases / revision
    if release.exists():  # Keep an incomplete install for inspection. Venv paths cannot be renamed.
        release = releases / (revision + "-" + secrets.token_hex(4))
    subprocess.run([sys.executable, "-IB", str(repository / "deploy/install.py"),
                    "--revision", revision, "--target", str(release)], check=True)
    return release


async def serve(instance):
    from aiohttp import web
    from task_service.__main__ import application

    app, port = application(instance / "service.toml")
    runner = web.AppRunner(app, handle_signals=True)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", port).start()
        info = {"port": port, "pid": os.getpid(), "revision": Path(__file__).with_name("REVISION").read_text().strip()}
        pending = instance / "ready.tmp"
        pending.write_text(json.dumps(info), encoding="utf-8")
        pending.replace(instance / "ready.json")
        while not (instance / "stop.request").exists():
            await asyncio.sleep(0.25)
    finally:
        (instance / "ready.json").unlink(missing_ok=True)
        await runner.cleanup()


def ready(instance):
    receipt = instance / "ready.json"
    # The child publishes this receipt while holding worker.lock. Probing the
    # lock before publication could win the race against that child's startup.
    if not receipt.exists() or not running(instance):
        return None
    try:
        info = json.loads(receipt.read_text(encoding="utf-8"))
        with closing(HTTPConnection("127.0.0.1", info["port"], timeout=1)) as connection:
            connection.request("GET", "/health")
            response = connection.getresponse()
            if response.status == 200 and json.load(response) == {"status": "ready"}:
                return info
    except (OSError, HTTPException, ValueError):
        pass
    return None


def start(instance, repository):
    child = None
    log = instance / "service.log"
    if not running(instance):
        release = installed_release(repository, instance)
        config = instance / "service.toml"
        if not config.exists():
            pending = instance / "service.tmp"
            shutil.copyfile(release / "service.example.toml", pending)
            pending.replace(config)
        env = credentials(instance)
        (instance / "ready.json").unlink(missing_ok=True)
        (instance / "stop.request").unlink(missing_ok=True)
        python = release / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        detach = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                  if os.name == "nt" else {"start_new_session": True})
        with log.open("ab") as stream:
            child = subprocess.Popen([str(python), "-Iu", str(release / "start.py"), "_serve", "--instance", str(instance)],
                                     cwd=instance, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, **detach)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if child is not None and child.poll() is not None and not running(instance):
            raise RuntimeError(f"Service exited ({child.returncode}); see {log}")
        info = ready(instance)
        if info:
            print(f"Service ready: http://127.0.0.1:{info['port']}  PID={info['pid']}  revision={info['revision']}")
            print(f"Config: {instance / 'service.toml'}\nToken: {instance / 'private' / 'credentials.json'}\nLog: {log}")
            return
        time.sleep(0.25)
    raise RuntimeError(f"Readiness not confirmed; see {log}")


def stop(instance):
    if running(instance):
        (instance / "stop.request").touch()
        deadline = time.monotonic() + 60
        while running(instance):
            if time.monotonic() >= deadline:
                raise RuntimeError("Stop requested; the service is still draining")
            time.sleep(0.25)
    print("Service stopped")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop", "_serve"), default="start", nargs="?")
    parser.add_argument("--instance", type=Path, default=Path.home() / ".agent-workflow")
    args = parser.parse_args()
    instance = args.instance.resolve()
    if args.action == "_serve":
        with lock(instance / "worker.lock"):
            asyncio.run(serve(instance))
        return
    repository = Path(__file__).resolve().parents[1]
    if instance.is_relative_to(repository):
        parser.error("Choose an instance directory outside the source checkout")
    if args.action == "stop" and not instance.exists():
        print("Service stopped")
        return
    instance.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with lock(instance / "launcher.lock"):
            if args.action == "stop":
                stop(instance)
            else:
                start(instance, repository)
    except BlockingIOError as exc:
        raise SystemExit("Another launcher is operating on this instance") from exc


if __name__ == "__main__":
    main()
