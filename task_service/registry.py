"""Build private, validated file snapshots before publishing service registrations."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib

from agent_factory import AgentFactory
from agent_factory.factory import DEFAULT_CONFIG_DIR
from .routing import RouteRule, parse_rules


@dataclass(frozen=True)
class AgentSnapshot:
    config_dir: Path
    agents: tuple[dict, ...]
    default_agent: str
    revision: int
    reload_at: str
    routes: tuple[RouteRule, ...] = ()

    @property
    def names(self):
        return tuple(agent["name"] for agent in self.agents)


def prepare_snapshot(config_dir, default_agent, revision, lifetime, *, routes_file=None):
    """Copy only runtime configuration, preserving relative skill references.

    lifetime owns successful copies through host drain. Failed candidates are removed.
    Never copy arbitrary files from a config parent or follow a directory tree.
    """
    config_dir = Path(config_dir or DEFAULT_CONFIG_DIR).resolve()
    factory = AgentFactory(config_dir=config_dir)
    names = factory.list_agents()
    if default_agent not in names:
        raise ValueError("Default agent is not registered")
    files = {}
    route_path = Path(routes_file) if routes_file is not None else config_dir / "routes.toml"
    route_present = route_path.exists()
    route_content = route_path.read_bytes() if routes_file is not None or route_present else None
    routes = parse_rules(route_content, names) if route_content is not None else ()

    def capture(path):
        # Normalize lexical '..' without following symlinks: copied references keep
        # the same layout while read_bytes reads any source symlink's contents.
        path = Path(os.path.abspath(path))
        files[path] = path.read_bytes()
        return files[path]

    defaults = config_dir / "defaults.toml"
    defaults_present = defaults.is_file()
    if defaults_present:
        capture(defaults)
    for name in names:
        directory = config_dir / "agents" / name
        raw = tomllib.loads(capture(directory / "config.toml").decode("utf-8-sig"))
        capture(directory / "SOUL.md")
        skills = raw.get("skills", [])
        if not isinstance(skills, list):
            raise ValueError("Invalid skill paths")
        for skill in skills:
            if not isinstance(skill, str) or not skill.strip() or Path(skill).anchor:
                raise ValueError("Invalid skill path")
            capture(directory / skill)

    temporary = TemporaryDirectory(prefix="agent-config-")
    try:
        # Resolve the temp root so Windows 8.3 short paths (e.g. RUNNER~1) and
        # symlinked temp dirs (e.g. /var -> /private/var) match .resolve() below.
        root = Path(temporary.name).resolve() / "files"
        common = Path(os.path.commonpath([*files, config_dir]))

        def destination(path):
            return root / path.relative_to(common)

        for path, content in files.items():
            target = destination(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        copied_config = destination(config_dir)
        copied = AgentFactory(config_dir=copied_config)
        agents = []
        for name in names:
            # References must stay inside this snapshot, including excessive '..'.
            directory = copied_config / "agents" / name
            raw = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8-sig"))
            if any(not (directory / skill).resolve().is_relative_to(root) for skill in raw.get("skills", [])):
                raise ValueError("Skill reference escapes snapshot")
            copied.create(name)  # Full assembly validation; no model invocation.
            description = asdict(copied.describe(name))
            # Arbitrary metadata and component kwargs can contain credentials.
            description.pop("metadata")
            agents.append(description)
        # Reject edits during collection/validation instead of publishing mixed files.
        if (names != factory.list_agents() or defaults_present != defaults.is_file()
                or route_present != route_path.exists()
                or (route_content is not None and route_path.read_bytes() != route_content)
                or any(path.read_bytes() != content for path, content in files.items())):
            raise ValueError("Configuration changed during reload")
        snapshot = AgentSnapshot(copied_config, tuple(agents), default_agent, revision,
                                 datetime.now(timezone.utc).isoformat(), routes)
    except BaseException:
        temporary.cleanup()
        raise
    lifetime.enter_context(temporary)
    return snapshot
