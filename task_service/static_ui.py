"""Optional static asset hosting for the prebuilt observatory frontend."""
import os
from pathlib import Path
import sys

from aiohttp import web


API_PREFIXES = ("/health", "/tasks", "/agents", "/topics", "/status", "/stream", "/admin", "/terminal", "/ws")
STATIC_EXTENSIONS = frozenset({
    ".js", ".mjs", ".css", ".map", ".json", ".svg", ".png", ".jpg", ".jpeg", ".gif",
    ".webp", ".ico", ".woff", ".woff2", ".ttf", ".eot", ".txt", ".xml", ".wasm",
})


def is_api_path(path: str) -> bool:
    """Return True for reserved service API routes that must never fall back to the SPA."""
    return any(path == prefix or path.startswith(prefix + "/") for prefix in API_PREFIXES)


def resolve_ui_dist(configured: Path | None = None, *, default_ui_dist: Path | None = None) -> Path | None:
    """Resolve an existing prebuilt frontend dist directory containing index.html, or None."""
    env_dir = os.environ.get("TASK_UI_DIST_DIR", "").strip()
    environment = Path(sys.prefix)
    if default_ui_dist is None and environment.name == "venv" and (environment.parent / "REVISION").is_file():
        default_ui_dist = environment.parent / "ui_dist"
    candidates = [
        configured,
        Path(env_dir).expanduser().resolve() if env_dir else None,
        default_ui_dist,
    ]
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            root = candidate.resolve(strict=True)
        except OSError:
            continue
        if root.is_dir() and (root / "index.html").is_file():
            return root
    return None


def _safe_file(root: Path, relative: str) -> Path | None:
    if not relative or "\x00" in relative or "\\" in relative:
        return None
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    try:
        candidate = (root / Path(*parts)).resolve(strict=True)
    except OSError:
        return None
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return candidate


def _looks_like_asset(relative: str) -> bool:
    if relative.startswith("assets/"):
        return True
    suffix = Path(relative).suffix.lower()
    return suffix in STATIC_EXTENSIONS


def install_static_ui(app: web.Application, ui_root: Path) -> None:
    """Mount prebuilt frontend assets at / and SPA fallback routes without touching API routes."""
    root = ui_root.resolve(strict=True)
    index_file = root / "index.html"

    def _index_response() -> web.StreamResponse:
        return web.FileResponse(
            index_file,
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    async def serve_index(request: web.Request) -> web.StreamResponse:
        return _index_response()

    async def serve_tail(request: web.Request) -> web.StreamResponse:
        if is_api_path(request.path):
            raise web.HTTPNotFound()
        tail = request.match_info.get("tail", "").lstrip("/")
        if not tail:
            return _index_response()
        target = _safe_file(root, tail)
        if target is not None:
            cache = "public, max-age=31536000, immutable" if tail.startswith("assets/") else "no-cache"
            return web.FileResponse(
                target,
                headers={"Cache-Control": cache, "X-Content-Type-Options": "nosniff"},
            )
        if _looks_like_asset(tail) or ".." in tail.split("/") or "\\" in tail:
            raise web.HTTPNotFound()
        return _index_response()

    app.router.add_get("/", serve_index)
    app.router.add_get("/{tail:.*}", serve_tail)
