"""Serve explicitly configured Topics through the workflow runtime on loopback."""
import argparse
import asyncio
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
import hmac
import logging
import os
from pathlib import Path
import tempfile

from aiohttp import web

from workflow_runtime import (
    RuntimeLimits, RuntimePolicies,
    WorkflowError, WorkflowRuntime, open_runtime,
)
from workflow_runtime.evidence import EvidenceRedactor
from workflow_runtime.inspection_events import reject_quality
from .observability import install_observability
from .registry import prepare_snapshot
from .replay import ReplayArchive
from .release import ReleaseError, activate, config_revision, locked_record, public_receipt, read_record, save_json
from .reload_boundary import read_settings, restart_required
from .routing import RouteError, select_route
from .static_ui import install_static_ui, is_api_path, resolve_ui_dist
from .terminal import install_terminal, is_same_origin_browser


RUNTIME = web.AppKey("runtime", WorkflowRuntime)
LOGGER = logging.getLogger(__name__)
BEARER = web.RequestKey("replay_bearer", bool)


def application(settings_path, *, default_ui_dist=None):
    settings_path = settings_path.resolve(strict=True)
    settings = read_settings(settings_path)
    loaded_settings = settings
    state_dir = settings.state_dir
    ui_root = resolve_ui_dist(settings.ui_dist_dir, default_ui_dist=default_ui_dist)
    if settings.ui_dist_dir is not None and ui_root is None:
        LOGGER.warning("Configured ui_dist_dir has no index.html; starting in API-only mode")
    token = os.environ.get("TASK_API_TOKEN", "")
    if not token or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
        raise ValueError("Set TASK_API_TOKEN to a non-empty printable ASCII token without spaces")
    authorization = f"Bearer {token}".encode()
    limits = RuntimeLimits(settings.io_active_limit, settings.io_queue_limit)
    policies = RuntimePolicies(
        task_timeout_seconds=settings.task_timeout_seconds, node_timeout_seconds=settings.node_timeout_seconds,
        recursion_limit=settings.recursion_limit, max_tokens=settings.max_tokens,
        sensitive_values=tuple(value for value in (token, os.environ.get("OPENAI_API_KEY")) if value),
    )
    workspace_dir = state_dir / "workspaces"
    snapshot = None
    last_reload = {"at": None, "status": "not_requested"}
    authorized_admissions = set()
    lifetime = ExitStack()
    replay = ReplayArchive(state_dir / "replay", settings, policies.sensitive_values)

    async def host(app):
        nonlocal snapshot
        # Retain old files until runtime.close drains every accepted task.
        with lifetime:
            snapshot = prepare_snapshot(
                settings.config_dir, settings.default_topic, 1, lifetime,
                routes_file=settings.routes_file, workflow_modules=settings.workflow_modules,
                sensitive_values=policies.sensitive_values, replay=replay,
                config_revision=config_revision(settings, replay.code),
            )
            async with open_runtime([], state_dir / "data", limits, policies) as runtime:
                runtime.sync_topics(
                    snapshot.workflows,
                    config_dir=snapshot.config_dir,
                )
                workspace_dir.mkdir(parents=True, exist_ok=True)
                app[RUNTIME] = runtime
                try:
                    yield
                finally:
                    await asyncio.gather(*authorized_admissions, return_exceptions=True)

    @web.middleware
    async def authenticate(request, handler):
        is_public_ui = (
            ui_root is not None
            and request.method in ("GET", "HEAD")
            and not is_api_path(request.path)
        )
        ticket_route = request.match_info.route.name == "terminal-websocket"
        credentials = request.headers.getall("Authorization", [])
        bearer = len(credentials) == 1 and hmac.compare_digest(credentials[0].encode(), authorization)
        request[BEARER] = bearer
        authenticated = bearer or (not credentials and is_same_origin_browser(request))
        if request.path != "/health" and not is_public_ui and not ticket_route and not authenticated:
            return web.json_response({"error": "UNAUTHORIZED"}, status=401,
                                     headers={"WWW-Authenticate": "Bearer"})
        try:
            return await handler(request)
        except WorkflowError as error:
            status = {"INVALID_PAGE": 400, "TASK_NOT_FOUND": 404, "NODE_NOT_FOUND": 404}.get(error.code, 503)
            return web.json_response({"error": error.code}, status=status)

    async def health(request):
        return web.json_response({"status": "ready"})

    async def submit(request):
        if request.content_type != "application/json":
            return web.json_response({"error": "EXPECTED_JSON"}, status=415)
        try:
            body = await request.json()
        except (ValueError, LookupError, RecursionError):
            body = None
        if (not isinstance(body, dict) or body.keys() - {"text", "topic", "history", "workspace", "session_id", "retain_replay_input"}
                or not isinstance(body.get("text"), str) or not body["text"].strip()):
            return web.json_response({"error": "EXPECTED_TEXT"}, status=400)
        retain = body.get("retain_replay_input", False)
        if type(retain) is not bool:
            return web.json_response({"error": "INVALID_REPLAY_CONSENT"}, status=400)
        if retain and not request[BEARER]:
            return web.json_response({"error": "REPLAY_BEARER_REQUIRED"}, status=403)
        if not retain:
            return await admit(request, body, retain)
        # The submitter can disconnect while the runtime commits acceptance. Finish
        # saving the authorized sample in that case and drain it on orderly shutdown.
        pending = asyncio.create_task(admit(request, body, retain))
        authorized_admissions.add(pending)
        pending.add_done_callback(authorized_admissions.discard)
        return await asyncio.shield(pending)

    async def admit(request, body, retain):
        session_id = body.get("session_id")
        if "session_id" in body and (not isinstance(session_id, str) or not 1 <= len(session_id) <= 128
                or not session_id.isascii() or not session_id.isprintable()
                or any(c.isspace() for c in session_id)):
            return web.json_response({"error": "INVALID_SESSION_ID"}, status=400)
        selected_snapshot = snapshot
        try:
            route = select_route(body, selected_snapshot)
        except RouteError as error:
            return web.json_response({"error": error.code}, status=400)
        history = body.get("history", [])
        if (not isinstance(history, list) or any(
            not isinstance(message, dict) or message.keys() != {"role", "content"}
            or message.get("role") not in ("user", "assistant")
            or not isinstance(message.get("content"), str) or not message["content"].strip()
            for message in history
        )):
            return web.json_response({"error": "INVALID_HISTORY"}, status=400)
        inputs = {"text": body["text"]}
        definition = request.app[RUNTIME].topic_definition(route["topic"])
        if definition.input_fields.get("history") is list:
            inputs["history"] = history
        elif history:
            return web.json_response({"error": "HISTORY_UNSUPPORTED"}, status=400)
        owned_workspace = "workspace" not in body
        if owned_workspace:
            workspace = Path(tempfile.mkdtemp(dir=workspace_dir))
        else:
            try:
                value = body["workspace"]
                if not isinstance(value, str) or not value.strip() or not Path(value).is_absolute():
                    raise ValueError
                workspace = Path(value).resolve(strict=True)
                if not workspace.is_dir():
                    raise ValueError
            except (OSError, ValueError, RuntimeError):
                return web.json_response({"error": "INVALID_WORKSPACE"}, status=400)
        metadata = {"snapshot_id": selected_snapshot.snapshot_id, **selected_snapshot.replay_versions[route["topic"]]}
        sample = None
        if not retain or "version_reason" not in metadata:
            locator, sample = replay.prepare_sample(inputs, authorized=retain,
                uses_workspace=not owned_workspace or definition.requires_workspace)
            metadata.update(locator)
        if session_id is not None:
            metadata["session_id"] = EvidenceRedactor(policies.sensitive_values).call_ref(session_id)
        try:
            handle = await request.app[RUNTIME].submit(route["topic"], inputs, workspace_root=workspace,
                admission_metadata=metadata)
        except WorkflowError:
            if owned_workspace:
                workspace.rmdir()  # Never remove a caller-owned workspace on failed admission.
            raise
        if sample is not None:
            try:
                await asyncio.to_thread(replay.save_sample, sample)
            except OSError:
                # The task is already committed. Queries report sample_unavailable.
                LOGGER.warning("Could not save authorized replay sample")
        # Log identifiers only; never input text, matcher contents or credentials.
        def safe(value):
            for secret in policies.sensitive_values:
                value = value.replace(secret, "[REDACTED]")
            return value

        LOGGER.info("Task routed task_id=%s mode=%s rule_id=%s target=%s revision=%d",
                    safe(handle.task_id), route["mode"], safe(route.get("rule_id", "-")),
                    safe(route["topic"]), selected_snapshot.revision)
        return web.json_response({**asdict(handle), "workspace": safe(workspace.name), "route": route}, status=202,
                                 headers={"Location": f"/tasks/{handle.task_id}"})

    async def get_task(request):
        record = await request.app[RUNTIME].get(request.match_info["id"])
        return web.json_response(asdict(record))

    async def get_replay(request):
        if not request[BEARER]:
            return web.json_response({"error": "REPLAY_BEARER_REQUIRED"}, status=403)
        runtime = request.app[RUNTIME]
        task = await runtime.get(request.match_info["id"])
        page = await runtime.events(task.task_id, view="program", limit=1)
        event = next(iter(page.events), None)
        metadata = event.payload if event and event.kind == "task.accepted" else {}
        receipt = await asyncio.to_thread(replay.retrieve, task.task_id, task.topic, metadata)
        return web.json_response(receipt, headers={"Cache-Control": "no-store"})

    async def cancel_task(request):
        record = await request.app[RUNTIME].cancel(request.match_info['id'])
        return web.json_response(asdict(record))

    async def reject(request):
        if request.content_type != "application/json":
            return web.json_response({"error": "EXPECTED_JSON"}, status=415)
        try:
            body = await request.json()
        except (ValueError, LookupError, RecursionError):
            body = None
        if not isinstance(body, dict) or body.keys() != {"request_id", "origin", "criterion", "observation", "evidence_seqs"}:
            return web.json_response({"error": "INVALID_REJECTION"}, status=400)
        try:
            seq = await reject_quality(request.app[RUNTIME], request.match_info["id"], **body)
        except WorkflowError as error:
            if error.code in ("REJECTION_CONFLICT", "TASK_NOT_SUCCEEDED"):
                return web.json_response({"error": error.code}, status=409)
            if error.code in ("INVALID_REJECTION", "EVIDENCE_NOT_FOUND"):
                return web.json_response({"error": error.code}, status=400)
            raise
        return web.json_response({"task_id": request.match_info["id"], "seq": seq})

    async def get_agents(request):
        return web.json_response({"agents": snapshot.agents, "revision": snapshot.revision})

    async def get_topics(request):
        return web.json_response({"topics": snapshot.topics, "default_topic": snapshot.default_topic,
                                  "revision": snapshot.revision})

    async def reload_agents(request):
        nonlocal snapshot, last_reload, loaded_settings
        attempted_at = datetime.now(timezone.utc).isoformat()
        # No await between preparing, validating and publishing the pair. Requests
        # on this app's loop see either complete version; failures publish nothing.
        with ExitStack() as candidate_lifetime:
            try:
                candidate_settings = read_settings(settings_path)
                replay.reload_code()
                candidate = prepare_snapshot(
                    settings.config_dir, candidate_settings.default_topic,
                    snapshot.revision + 1, candidate_lifetime,
                    routes_file=candidate_settings.routes_file,
                    workflow_modules=candidate_settings.workflow_modules,
                    sensitive_values=policies.sensitive_values, replay=replay,
                    config_revision=config_revision(settings, replay.code),
                )
                request.app[RUNTIME].sync_topics(
                    candidate.workflows,
                    config_dir=candidate.config_dir,
                )
            except Exception:
                last_reload = {"at": attempted_at, "status": "failed"}
                # Parser and plugin exceptions may contain credentials or file contents.
                return web.json_response({"reloaded": False, "error": "RELOAD_REJECTED",
                                          "detail": "Invalid service, Agent, workflow or route configuration; previous revision retained.",
                                          "revision": snapshot.revision}, status=400)
            lifetime.enter_context(candidate_lifetime.pop_all())
            snapshot = candidate
            loaded_settings = candidate_settings
            last_reload = {"at": attempted_at, "status": "succeeded"}
        return web.json_response({"reloaded": True, "agents": snapshot.names, "reload_at": snapshot.reload_at,
                                  "revision": snapshot.revision,
                                  "restart_required": restart_required(settings, candidate_settings)})

    async def apply_release(request):
        nonlocal snapshot, last_reload
        if not request[BEARER]:
            return web.json_response({"error": "RELEASE_BEARER_REQUIRED"}, status=403)
        try:
            with locked_record(state_dir, request.match_info['release_id']) as path:
                record = read_record(path)
                with ExitStack() as candidate_lifetime:
                    def build(update):
                        if read_settings(settings_path) != loaded_settings:
                            raise ReleaseError('service_settings_changed')
                        if restart_required(settings, loaded_settings):
                            raise ReleaseError('service_restart_required')
                        replay.reload_code()
                        return prepare_snapshot(
                            settings.config_dir, loaded_settings.default_topic, snapshot.revision + 1,
                            candidate_lifetime, routes_file=loaded_settings.routes_file,
                            workflow_modules=loaded_settings.workflow_modules,
                            sensitive_values=policies.sensitive_values, replay=replay, topic_update=update,
                            config_revision=record['merged_revision'])

                    try:
                        candidate = activate(path, record, snapshot=snapshot, settings=settings,
                                             runtime=request.app[RUNTIME], build=build)
                    except Exception as exc:
                        record['reason'] = str(exc) if isinstance(exc, ReleaseError) else 'reload_failed'
                        save_json(path, record)
                        return web.json_response(public_receipt(record), status=409)
                    if candidate is not snapshot:
                        lifetime.enter_context(candidate_lifetime.pop_all())
                        snapshot = candidate
                        last_reload = {"at": candidate.reload_at, "status": "succeeded"}
                    save_json(path, record)
                    return web.json_response(public_receipt(record), status=200 if record['status'] == 'active' else 409)
        except (OSError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, ReleaseError) else 'release_storage_unavailable'
            return web.json_response({"error": reason}, status=404 if reason == 'unknown_release' else 400)

    def status_details():
        return {"agent_count": len(snapshot.agents), "topic_count": len(snapshot.topics),
                "revision": snapshot.revision, "reload_at": snapshot.reload_at, "snapshot_id": snapshot.snapshot_id,
                "last_reload": last_reload,
                "io_limits": {"active": settings.io_active_limit, "queued": settings.io_queue_limit}}

    app = web.Application(middlewares=[authenticate], client_max_size=64 * 1024)
    app.cleanup_ctx.append(host)
    app.add_routes([web.get("/health", health), web.post("/tasks", submit), web.get("/tasks/{id}", get_task),
                    web.post("/tasks/{id}/cancel", cancel_task),
                    web.get("/tasks/{id}/replay", get_replay),
                    web.post("/tasks/{id}/rejections", reject),
                    web.get("/agents", get_agents), web.get("/topics", get_topics),
                    web.post("/admin/reload", reload_agents),
                    web.post("/admin/releases/{release_id}/apply", apply_release)])
    install_observability(app, RUNTIME, status_details, lambda: snapshot)
    install_terminal(app, state_dir / "terminals", token)
    if ui_root is not None:
        install_static_ui(app, ui_root)
    return app, settings.port


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    app, port = application(args.config)
    web.run_app(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
