"""Serve one configured Agent through the workflow runtime on loopback."""
import argparse
from dataclasses import asdict
import hmac
import os
from pathlib import Path
import tempfile
import tomllib

from aiohttp import web

from agent_factory import AgentFactory
from workflow_runtime import (
    InputBinding, NodeSpec, RuntimeLimits, RuntimePolicies, WorkflowDefinition,
    WorkflowError, WorkflowRuntime, open_runtime,
)


RUNTIME = web.AppKey("runtime", WorkflowRuntime)


def agent_topic(name):
    node = NodeSpec(
        "reply", name,
        input_adapter=lambda inputs: {"messages": [("user", inputs["text"])]},
        output_adapter=lambda state: {"answer": state["messages"][-1].content},
        input_bindings=(InputBinding("text", "text"),), output_fields=("answer",),
    )
    return WorkflowDefinition(name, {"text": str}, (node,), lambda outputs: outputs["reply"])


def application(settings_path):
    settings_path = settings_path.resolve(strict=True)
    with settings_path.open("rb") as stream:
        settings = tomllib.load(stream)
    unknown = settings.keys() - {"agent", "state_dir", "config_dir", "port", "io_active_limit", "io_queue_limit"}
    if unknown:
        raise ValueError(f"Unknown deployment settings: {sorted(unknown)}")

    def directory(key):
        value = settings.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a non-empty path")
        return (settings_path.parent / value).resolve()

    name = settings["agent"]
    port = settings.get("port", 8765)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    state_dir = directory("state_dir")
    config_dir = directory("config_dir") if "config_dir" in settings else None
    token = os.environ.get("TASK_API_TOKEN", "")
    if not token or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
        raise ValueError("Set TASK_API_TOKEN to a non-empty printable ASCII token without spaces")
    authorization = f"Bearer {token}".encode()
    limits = RuntimeLimits(settings.get("io_active_limit", 4), settings.get("io_queue_limit", 8))
    policies = RuntimePolicies(config_dir=config_dir, sensitive_values=tuple(
        value for value in (token, os.environ.get("OPENAI_API_KEY")) if value
    ))
    # Detect missing model credentials, components or skills before accepting requests.
    AgentFactory(config_dir=config_dir).create(name)
    workspace_dir = state_dir / "workspaces"

    async def host(app):
        async with open_runtime([agent_topic(name)], state_dir / "data", limits, policies) as runtime:
            workspace_dir.mkdir(parents=True, exist_ok=True)
            app[RUNTIME] = runtime
            yield

    @web.middleware
    async def authenticate(request, handler):
        if request.path != "/health" and not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), authorization
        ):
            return web.json_response({"error": "UNAUTHORIZED"}, status=401,
                                     headers={"WWW-Authenticate": "Bearer"})
        try:
            return await handler(request)
        except WorkflowError as error:
            status = 404 if error.code == "TASK_NOT_FOUND" else 503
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
        if not isinstance(body, dict) or body.keys() != {"text"} or not isinstance(body["text"], str) or not body["text"].strip():
            return web.json_response({"error": "EXPECTED_TEXT"}, status=400)
        workspace = Path(tempfile.mkdtemp(dir=workspace_dir))
        try:
            handle = await request.app[RUNTIME].submit(name, body, workspace_root=workspace)
        except WorkflowError:
            workspace.rmdir()  # Failed admission has not launched any tools.
            raise
        return web.json_response({**asdict(handle), "workspace": workspace.name}, status=202,
                                 headers={"Location": f"/tasks/{handle.task_id}"})

    async def get_task(request):
        record = await request.app[RUNTIME].get(request.match_info["id"])
        return web.json_response(asdict(record))

    app = web.Application(middlewares=[authenticate], client_max_size=64 * 1024)
    app.cleanup_ctx.append(host)
    app.add_routes([web.get("/health", health), web.post("/tasks", submit), web.get("/tasks/{id}", get_task)])
    return app, port


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    app, port = application(args.config)
    web.run_app(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
