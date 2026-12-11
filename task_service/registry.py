"""Build private, validated file snapshots before publishing service registrations."""
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from importlib import import_module
from hashlib import sha256
import json
import os
from secrets import choice
from string import ascii_letters, digits, Formatter
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib

from agent_factory import AgentFactory
from agent_factory.factory import DEFAULT_CONFIG_DIR
from workflow_runtime import EdgeSpec, InputBinding, NodeSpec, WorkflowDefinition
from workflow_runtime.compiler import compile_workflow
from .reload_boundary import parse_workflow_module_ref
from .routing import RouteRule, parse_rules
from .replay import model_service


@dataclass(frozen=True)
class AgentSnapshot:
    config_dir: Path
    agents: tuple[dict, ...]
    default_topic: str | None
    revision: int
    reload_at: str
    snapshot_id: str
    routes: tuple[RouteRule, ...] = ()
    workflows: tuple[WorkflowDefinition, ...] = ()
    replay_versions: dict = field(default_factory=dict, repr=False)
    config_fingerprint: str = field(default='', repr=False)
    config_revision: str | None = None
    code_revision: str | None = None

    @property
    def names(self):
        return tuple(agent["name"] for agent in self.agents)

    @property
    def topics(self):
        return tuple(workflow.topic for workflow in self.workflows)


def _required_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _node_adapters(template, history_binding, fields):
    def inputs(bound):
        history = bound[history_binding] if history_binding is not None else []
        if not isinstance(history, list) or any(
            not isinstance(message, dict) or message.keys() != {"role", "content"}
            or message["role"] not in ("user", "assistant") or not isinstance(message["content"], str)
            for message in history
        ):
            raise ValueError("History binding must contain user/assistant messages")
        return {"messages": [*history, ("user", template.format_map(bound))]}

    def outputs(state):
        content = state["messages"][-1].content
        if len(fields) == 1:
            return {fields[0]: content}
        value = json.loads(content)
        if not isinstance(value, dict) or value.keys() != set(fields):
            raise ValueError("Model JSON output must contain exactly the declared output_fields")
        return value

    return inputs, outputs


def _load_topic(path):
    """Translate an explicit TOML graph into the existing runtime declarations."""
    return load_topic_declaration(path.stem, tomllib.loads(path.read_text(encoding="utf-8-sig")))


def load_topic_declaration(default_name, raw):
    """Compile a parsed declarative Topic without importing versions of user code."""
    required = {"input_fields", "result_node", "nodes", "edges"}
    if not required <= raw.keys() or raw.keys() - required - {"topic"}:
        raise ValueError("Topic requires input_fields, result_node, nodes and edges")
    topic = _required_text(raw.get("topic", default_name), "topic")
    type_names = {"str": str, "list": list, "dict": dict, "int": int, "float": float, "bool": bool}
    declared_inputs = raw["input_fields"]
    if not isinstance(declared_inputs, dict) or any(
        not key.isidentifier() or not isinstance(value, str) or value not in type_names
        for key, value in declared_inputs.items()
    ):
        raise ValueError("Invalid Topic input_fields")
    input_fields = {key: type_names[value] for key, value in declared_inputs.items()}
    nodes = []
    if not isinstance(raw["nodes"], list) or not raw["nodes"]:
        raise ValueError("Topic nodes must be a non-empty list")
    for node in raw["nodes"]:
        required_node = {"key", "agent", "input_bindings", "output_fields", "prompt_template"}
        if not isinstance(node, dict) or not required_node <= node.keys() or node.keys() - required_node - {"history_binding"}:
            raise ValueError("Node requires key, agent, input_bindings, output_fields and prompt_template")
        key = _required_text(node["key"], "node key")
        agent = _required_text(node["agent"], "Agent")
        if not isinstance(node["input_bindings"], list):
            raise ValueError("Node input_bindings must be an array")
        bindings = []
        for binding in node["input_bindings"]:
            if not isinstance(binding, dict) or not {"name", "field"} <= binding.keys() or binding.keys() - {"name", "field", "source_node"}:
                raise ValueError("Binding requires name and field with optional source_node")
            name = _required_text(binding["name"], "binding name")
            if not name.isidentifier():
                raise ValueError("Binding name must be an identifier")
            field = _required_text(binding["field"], "binding field")
            source = _required_text(binding["source_node"], "source_node") if "source_node" in binding else None
            bindings.append(InputBinding(name, field, source))
        binding_names = {binding.name for binding in bindings}
        if len(binding_names) != len(bindings):
            raise ValueError("Duplicate binding names are not supported in declarative Topics")
        fields = node["output_fields"]
        if not isinstance(fields, list) or not fields or any(not isinstance(field, str) or not field.strip() for field in fields) or len(set(fields)) != len(fields):
            raise ValueError("output_fields must contain unique non-empty strings")
        template = _required_text(node["prompt_template"], "prompt_template")
        used = set()
        for _, field, format_spec, conversion in Formatter().parse(template):
            if field is not None:
                if field not in binding_names or format_spec or conversion:
                    raise ValueError("Template placeholders must name declared bindings without formatting or attribute access")
                used.add(field)
        history_binding = node.get("history_binding")
        if "history_binding" in node:
            if not isinstance(history_binding, str) or history_binding not in binding_names:
                raise ValueError("history_binding must name a declared binding")
            history = next(binding for binding in bindings if binding.name == history_binding)
            if history.source_node is not None or input_fields.get(history.field) is not list:
                raise ValueError("history_binding must bind a list task input")
            used.add(history_binding)
        if used != binding_names:
            raise ValueError("Every input binding must be used by prompt_template or history_binding")
        input_adapter, output_adapter = _node_adapters(template, history_binding, tuple(fields))
        nodes.append(NodeSpec(key, agent, input_adapter, output_adapter, tuple(bindings), tuple(fields)))
    result = _required_text(raw["result_node"], "result_node")
    if result not in {node.node_key for node in nodes}:
        raise ValueError("Unknown result_node")
    if not isinstance(raw["edges"], list):
        raise ValueError("Topic edges must be an array (use edges=[] for a single node)")
    edges = []
    for edge in raw["edges"]:
        if not isinstance(edge, dict) or edge.keys() != {"source", "target"}:
            raise ValueError("Each edge must explicitly contain source and target")
        edges.append(EdgeSpec(_required_text(edge["source"], "edge source"), _required_text(edge["target"], "edge target")))
    return WorkflowDefinition(topic, input_fields, tuple(nodes), lambda outputs: outputs[result], edges=tuple(edges))


def _load_workflow_definitions(references: Iterable[str], agent_names: Iterable[str]) -> tuple[tuple[WorkflowDefinition, str], ...]:
    """Load and validate trusted workflow modules against registered agent names."""
    known_agents = set(agent_names)
    seen_topics = set()
    loaded = []
    for reference in references:
        module_name, export_name = parse_workflow_module_ref(reference)
        module = import_module(module_name)
        exported = getattr(module, export_name)
        if isinstance(exported, WorkflowDefinition):
            candidates = [exported]
        elif callable(exported):
            produced = exported()
            if isinstance(produced, WorkflowDefinition):
                candidates = [produced]
            elif isinstance(produced, Iterable) and not isinstance(produced, (str, bytes, bytearray, Mapping)):
                candidates = list(produced)
            else:
                raise ValueError(f"Workflow factory {reference!r} returned an invalid object")
            if not candidates:
                raise ValueError(f"Workflow factory {reference!r} returned no workflows")
        else:
            raise ValueError(f"Workflow export {reference!r} must be a WorkflowDefinition or factory")

        for definition in candidates:
            if not isinstance(definition, WorkflowDefinition):
                raise ValueError(f"Workflow export {reference!r} produced a non-WorkflowDefinition")
            if not isinstance(definition.topic, str) or not definition.topic.strip():
                raise ValueError("Workflow topic must be a non-empty string")
            if definition.topic in seen_topics:
                raise ValueError(f"Workflow topic conflicts with existing topic: {definition.topic}")
            for node in definition.nodes:
                if isinstance(node, NodeSpec) and node.agent_name not in known_agents:
                    raise ValueError(f"Workflow node references unknown agent: {node.agent_name}")
            compile_workflow(definition)
            seen_topics.add(definition.topic)
            loaded.append((definition, reference))
    return tuple(loaded)


def prepare_snapshot(config_dir, default_topic, revision, lifetime, *, routes_file=None, workflow_modules=(),
                     sensitive_values=(), replay=None, topic_update=None, config_revision=None):
    """Copy only runtime configuration, preserving relative skill references.

    lifetime owns successful copies through host drain. Failed candidates are removed.
    Never copy arbitrary files from a config parent or follow a directory tree.
    """
    config_dir = Path(config_dir or DEFAULT_CONFIG_DIR).resolve()
    factory = AgentFactory(config_dir=config_dir)
    names = factory.list_agents()
    files = {}
    route_path = Path(routes_file) if routes_file is not None else config_dir / "routes.toml"
    route_present = route_path.exists()
    route_content = route_path.read_bytes() if routes_file is not None or route_present else None

    def capture(path):
        # Normalize lexical '..' without following symlinks: copied references keep
        # the same layout while read_bytes reads any source symlink's contents.
        path = Path(os.path.abspath(path))
        files[path] = path.read_bytes()
        return files[path]

    topic_paths = tuple(sorted((config_dir / "topics").glob("*.toml")))
    for path in topic_paths:
        capture(path)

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

    def fingerprint(contents):
        entries = [(str(path), sha256(data).hexdigest()) for path, data in sorted(contents.items())]
        entries.append((str(route_path), None if route_content is None else sha256(route_content).hexdigest()))
        return sha256(json.dumps(entries).encode()).hexdigest()

    effective = files
    if topic_update is not None:
        path, content, expected = topic_update
        if path not in topic_paths or expected != fingerprint(files):
            raise ValueError("Deployment configuration changed since admission")
        effective = {**files, path: content}
    temporary = TemporaryDirectory(prefix="agent-config-")
    try:
        # Resolve the temp root so Windows 8.3 short paths (e.g. RUNNER~1) and
        # symlinked temp dirs (e.g. /var -> /private/var) match .resolve() below.
        root = Path(temporary.name).resolve() / "files"
        common = Path(os.path.commonpath([*files, config_dir]))

        def destination(path):
            return root / path.relative_to(common)

        for path, content in effective.items():
            target = destination(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        copied_config = destination(config_dir)
        copied_config.mkdir(parents=True, exist_ok=True)
        copied = AgentFactory(config_dir=copied_config)
        agents = []
        services = {}
        for name in names:
            # References must stay inside this snapshot, including excessive '..'.
            directory = copied_config / "agents" / name
            raw = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8-sig"))
            if any(not (directory / skill).resolve().is_relative_to(root) for skill in raw.get("skills", [])):
                raise ValueError("Skill reference escapes snapshot")
            engine = copied.create(name)  # Full assembly validation; no model invocation.
            if replay is not None:
                services[name] = model_service(engine.model, replay.redactor)
            description = asdict(copied.describe(name))
            # Arbitrary metadata and component kwargs can contain credentials.
            description.pop("metadata")
            agents.append(description)
        declarations = [(_load_topic(path), path) for path in sorted((copied_config / "topics").glob("*.toml"))]
        declarations.extend(_load_workflow_definitions(workflow_modules, names))
        workflows = tuple(definition for definition, _ in declarations)
        all_topics = tuple(workflow.topic for workflow in workflows)
        if len(set(all_topics)) != len(all_topics):
            raise ValueError("Duplicate topic name")
        for workflow in workflows:
            if any(node.agent_name not in names for node in workflow.nodes if isinstance(node, NodeSpec)):
                raise ValueError("Topic references unknown Agent")
            compile_workflow(workflow)
        if default_topic is not None and default_topic not in all_topics:
            raise ValueError("Default topic is not registered")
        routes = parse_rules(route_content, all_topics) if route_content is not None else ()
        # Reject edits during collection/validation instead of publishing mixed files.
        if (names != factory.list_agents() or topic_paths != tuple(sorted((config_dir / "topics").glob("*.toml")))
                or defaults_present != defaults.is_file()
                or route_present != route_path.exists()
                or (route_content is not None and route_path.read_bytes() != route_content)
                or any(path.read_bytes() != content for path, content in files.items())):
            raise ValueError("Configuration changed during reload")
        # Exclude the first character of each configured credential so even a short
        # credential cannot trigger literal redaction of the immutable correlation ID.
        excluded = {value[0] for value in sensitive_values if value}
        alphabet = [char for char in ascii_letters + digits if char not in excluded]
        snapshot_id = ''.join(choice(alphabet) for _ in range(32))
        versions = {}
        if replay is not None:
            for workflow, source in declarations:
                paths = set()
                if defaults_present:
                    paths.add(copied_config / "defaults.toml")
                names_used = sorted({node.agent_name for node in workflow.nodes if isinstance(node, NodeSpec)})
                for name in names_used:
                    directory = copied_config / "agents" / name
                    config = directory / "config.toml"
                    paths.update((config, directory / "SOUL.md"))
                    for skill in tomllib.loads(config.read_text(encoding="utf-8-sig")).get("skills", ()):
                        paths.add((directory / skill).resolve())
                if isinstance(source, Path):
                    paths.add(source)
                base = Path(os.path.commonpath([copied_config, *paths]))
                source_ref = ({"kind": "toml", "ref": source.relative_to(base).as_posix()}
                              if isinstance(source, Path) else {"kind": "module", "ref": source})
                versions[workflow.topic] = replay.version(
                    config=copied_config.relative_to(base).as_posix(), workflow=workflow, source=source_ref,
                    config_revision=config_revision,
                    files={path.relative_to(base).as_posix(): path for path in paths},
                    services={name: services[name] for name in names_used if services[name] != {}})
        snapshot = AgentSnapshot(copied_config, tuple(agents), default_topic, revision,
                                 datetime.now(timezone.utc).isoformat(), snapshot_id, routes, workflows, versions,
                                 fingerprint(effective), config_revision,
                                 replay.code['revision'] if replay is not None and replay.code else None)
    except BaseException:
        temporary.cleanup()
        raise
    lifetime.enter_context(temporary)
    return snapshot
