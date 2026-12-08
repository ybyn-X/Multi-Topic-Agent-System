"""Explicit reload boundaries for deployment settings and derived host resources."""
from dataclasses import dataclass
from pathlib import Path
import re
import tomllib

from workflow_runtime import RuntimeLimits, RuntimePolicies


SETTING_BOUNDARIES = {
    "agent": "reloadable", "default_agent": "reloadable", "routes_file": "reloadable",
    "workflow_modules": "reloadable",
    "port": "startup", "state_dir": "startup", "config_dir": "startup", "ui_dist_dir": "startup",
    "io_active_limit": "startup", "io_queue_limit": "startup",
    "task_timeout_seconds": "startup", "node_timeout_seconds": "startup",
    "recursion_limit": "startup", "max_tokens": "startup",
}
STARTUP_ONLY_SETTINGS = frozenset(key for key, value in SETTING_BOUNDARIES.items() if value == "startup")
STARTUP_ONLY_RESOURCES = frozenset({"writer_lock", "sqlite_path"})
RELOADABLE_SOURCES = (
    "agents/*/config.toml", "agents/*/SOUL.md", "referenced SKILL.md", "defaults.toml",
    "routes.toml or routes_file", "workflow_modules",
)


@dataclass(frozen=True)
class ServiceSettings:
    state_dir: Path
    config_dir: Path | None = None
    routes_file: Path | None = None
    ui_dist_dir: Path | None = None
    agent: str | None = None
    default_agent: str | None = None
    workflow_modules: tuple[str, ...] = ()
    port: int = 8765
    io_active_limit: int = 4
    io_queue_limit: int = 8
    task_timeout_seconds: float | None = None
    node_timeout_seconds: float | None = None
    recursion_limit: int | None = None
    max_tokens: int | None = None

    @property
    def selected_agent(self):
        return self.default_agent if self.default_agent is not None else self.agent


def parse_workflow_module_ref(reference: str) -> tuple[str, str]:
    """Validate and split a trusted 'pkg.module:export_name' reference."""
    if not isinstance(reference, str) or not reference or any(ch.isspace() for ch in reference):
        raise ValueError("workflow_modules entries must be non-empty module:export strings")
    module_name, separator, export_name = reference.partition(":")
    if not separator or not module_name or not export_name:
        raise ValueError("workflow_modules entries must use 'module:export' format")
    if not all(part.isidentifier() for part in module_name.split(".")) or not export_name.isidentifier():
        raise ValueError("workflow_modules entries must reference valid Python identifiers")
    return module_name, export_name


def read_settings(path: Path) -> ServiceSettings:
    with path.open("rb") as stream:
        values = tomllib.load(stream)
    if values.keys() - SETTING_BOUNDARIES.keys():
        raise ValueError("Unknown deployment settings")
    for key in ("state_dir", "config_dir", "routes_file", "ui_dist_dir"):
        if key != "state_dir" and key not in values:
            continue
        value = values.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a non-empty path")
        values[key] = (path.parent / value).resolve()
    if "workflow_modules" in values:
        raw_modules = values["workflow_modules"]
        if not isinstance(raw_modules, list):
            raise ValueError("workflow_modules must be a list of module:export strings")
        for ref in raw_modules:
            parse_workflow_module_ref(ref)
        values["workflow_modules"] = tuple(raw_modules)
    settings = ServiceSettings(**values)
    for name in (settings.agent, settings.default_agent):
        if name is not None and (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name)):
            raise ValueError("Invalid default agent")
    if settings.selected_agent is None:
        raise ValueError("agent or default_agent is required")
    if type(settings.port) is not int or not 1 <= settings.port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    RuntimeLimits(settings.io_active_limit, settings.io_queue_limit)
    RuntimePolicies(task_timeout_seconds=settings.task_timeout_seconds,
                    node_timeout_seconds=settings.node_timeout_seconds,
                    recursion_limit=settings.recursion_limit, max_tokens=settings.max_tokens)
    return settings


def restart_required(startup: ServiceSettings, candidate: ServiceSettings) -> list[str]:
    return sorted(key for key in STARTUP_ONLY_SETTINGS if getattr(startup, key) != getattr(candidate, key))
