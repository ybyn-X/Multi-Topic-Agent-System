"""Check direct Python dependencies and prohibit black-box agent assembly."""

import ast
from fnmatch import fnmatchcase
import os
from pathlib import Path
import tomllib

import pytest
from scripts.check_knowledge import git


ROOT = Path(__file__).resolve().parents[1]
ASSEMBLY_FUNCTIONS = {"langchain.agents.create_agent", "langchain.agents.factory.create_agent"}
SCOPES = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
GUIDE = "docs/architecture/task-runtime.md"
POLICY = "docs/architecture/import-layers.toml"
DEVELOPMENT_DIRS = {"docs", "examples", "scripts", "tests"}


def production_files(root):
    with (root / "pyproject.toml").open("rb") as stream:
        packages = tomllib.load(stream)["tool"]["setuptools"]["packages"]["find"]["include"]
    excluded = {name for name in DEVELOPMENT_DIRS
                if not any(fnmatchcase(name, item.split(".")[0]) for item in packages)}
    # Inspect new source even when an author forgets to add it to package discovery.
    listed = None
    if (root / ".git").exists():
        listed = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.py")
    if listed is not None:
        listed.check_returncode()
        paths = sorted({Path(os.fsdecode(p)) for p in listed.stdout.split(b"\0") if p})
        for path in paths:
            if len(path.parts) > 1 and (not path.parts[0].isidentifier() or path.parts[0] in excluded):
                continue
            if (root / path).is_file():
                yield root / path
        return
    # Source archives have no Git inventory. Ignore generated trees in this layout.
    yield from sorted(root.glob("*.py"))
    for directory in sorted(root.iterdir()):
        if (directory.is_dir() and directory.name.isidentifier()
                and directory.name not in excluded | {"__pycache__", "venv", "build", "dist", "node_modules"}):
            yield from sorted(directory.rglob("*.py"))


def read_rules(root):
    with (root / POLICY).open("rb") as stream:
        rules = tomllib.load(stream)
    if set(rules) != {"modules", "allow"} or not all(isinstance(table, dict) for table in rules.values()):
        raise ValueError(f"{POLICY}: 须声明 modules 与 allow 两个表")
    modules, allow = rules["modules"], rules["allow"]
    if not all(isinstance(layer, str) and layer for layer in modules.values()):
        raise ValueError(f"{POLICY}: 每个模块须指定一个层名")
    if set(modules.values()) != set(allow):
        raise ValueError(f"{POLICY}: 每个有归属模块的层须有一行 allow，空列表表示没有对外许可")
    for layer, targets in allow.items():
        if not isinstance(targets, list) or not all(isinstance(t, str) and t in allow for t in targets):
            raise ValueError(f"{POLICY}: {layer} 的许可须逐项指向已登记的层")
    return rules


def module_root(path):
    return Path(path).parts[0].removesuffix(".py")


def scope_nodes(scope):
    """Nested functions and classes have their own import aliases."""
    for node in ast.iter_child_nodes(scope):
        yield node
        if not isinstance(node, SCOPES):
            yield from scope_nodes(node)


def import_names(node):
    """Yield the local binding and the qualified name a static import gives it."""
    if isinstance(node, ast.Import):
        for item in node.names:
            first = item.name.split(".")[0]
            yield item.asname or first, item.name if item.asname else first
    elif isinstance(node, ast.ImportFrom):
        prefix = "." * node.level + (node.module + "." if node.module else "")
        for item in node.names:
            yield item.asname or item.name, prefix + item.name


def call_target(func, aliases):
    parts = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name) and func.id in aliases:
        return ".".join([aliases[func.id], *reversed(parts)])
    return None


def violations(path, source, rules=None):
    if rules is None:
        rules = read_rules(ROOT)
    modules = rules["modules"]
    owner = modules[module_root(path)]
    problems = []

    def report(node, message):
        problems.append(f"{path}:{node.lineno}: {message} ({GUIDE})")

    def check_scope(scope, inherited):
        nodes = list(scope_nodes(scope))
        aliases = inherited.copy()
        for node in nodes:
            if isinstance(node, ast.arg):
                aliases.pop(node.arg, None)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                aliases.pop(node.id, None)
            elif isinstance(node, SCOPES) and hasattr(node, "name"):
                aliases.pop(node.name, None)
        for node in nodes:
            for local, qualified in import_names(node):
                package = qualified.split(".")[0]
                target = modules.get(package)
                if target is not None and target != owner and target not in rules["allow"][owner]:
                    report(node, f"直接导入 {package}，未许可跨层依赖 {owner} → {target}。"
                                 f"核对职责，新增方向需开发者决定后更新 {POLICY}。")
                if package in DEVELOPMENT_DIRS:
                    report(node, f"生产模块直接导入 {package}。请将运行所需逻辑放入所属生产模块。")
                if local == "*":
                    entry = qualified.removesuffix("*") + "create_agent"
                    if entry in ASSEMBLY_FUNCTIONS:
                        aliases["create_agent"] = entry
                else:
                    aliases[local] = qualified

        # An imported callable may be rebound before invocation. Keep this
        # simple alias chain visible rather than allowing a local rename to
        # reintroduce black-box assembly through the production gate.
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                qualified = call_target(node.value, aliases)
                if qualified in ASSEMBLY_FUNCTIONS:
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            aliases[target.id] = qualified

        for node in nodes:
            if isinstance(node, SCOPES):
                check_scope(node, aliases)
            elif isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
                if name == "create_agent" or call_target(node.func, aliases) in ASSEMBLY_FUNCTIONS:
                    report(node, "直接调用 create_agent 已禁止。请经 AgentFactory 组装白盒 StepEngine。")

    check_scope(ast.parse(source, filename=path), {})
    return sorted(problems)


def architecture_problems(root):
    rules = read_rules(root)
    files = list(production_files(root))
    present = {module_root(file.relative_to(root)) for file in files}
    declared = set(rules["modules"])
    problems = []
    for name in sorted(present - declared):
        problems.append(f"{name}: 未登记生产模块。请在 {POLICY} 指定所属层。")
    for name in sorted(declared - present):
        problems.append(f"{name}: {POLICY} 的登记缺少对应源码，请核对删除或改名。")
    for file in files:
        path = file.relative_to(root).as_posix()
        if module_root(path) in declared:
            problems.extend(violations(path, file.read_text(encoding="utf-8-sig"), rules))
    return problems


def test_production_architecture():
    problems = architecture_problems(ROOT)
    assert not problems, "\n" + "\n".join(problems)


@pytest.mark.parametrize(("path", "source", "line", "reason"), [
    ("agent_factory/plugin.py", "def load():\n    import workflow_runtime.host as host", 2, "assembly → runtime"),
    ("workflow_runtime/plugin.py", "from task_service import application as app", 1, "runtime → service"),
    ("task_service/plugin.py", "from deploy import start", 1, "service → installer"),
    ("tools/plugin.py", "from examples.release_topic import digest", 1, "直接导入 examples"),
    ("main.py", "import os, tests.conftest", 1, "直接导入 tests"),
    ("workflow_runtime/node.py", "from langchain.agents import create_agent as make\nmake()", 2, "直接调用"),
    ("config/plugin.py", "from langchain import agents as api\napi.create_agent()", 2, "直接调用"),
    ("agent_factory/builder.py", "import langchain.agents.factory as api\ndef alternate():\n    api.create_agent()", 3, "直接调用"),
    ("agent_factory/builder.py", "from langchain.agents import create_agent as make\n"
     "class LangChainBuilder:\n    def build(self):\n        return make()", 4, "直接调用"),
    ("agent_factory/plugin.py", "from langchain.agents import *\ncreate_agent()", 2, "直接调用"),
    ("agent_factory/plugin.py", "from langchain.agents import create_agent\nmake = create_agent\nmake()", 3, "直接调用"),
    ("agent_factory/plugin.py", "import langchain.agents as api\nmake = api.create_agent\nmake()", 3, "直接调用"),
    ("workflow_runtime/plugin.py", "def assemble(factory):\n    return factory.create_agent()", 2, "直接调用"),
])
def test_reports_boundary_crossing(path, source, line, reason):
    message, = violations(path, source)
    assert message.startswith(f"{path}:{line}:") and reason in message and GUIDE in message


def test_current_extension_paths_are_allowed():
    assert not violations("deploy/start.py", "from task_service.__main__ import application")
    assert not violations("workflow_runtime/plugin.py", "from agent_factory import AgentFactory\n"
                          "def assemble(factory):\n    return factory.create('shipping')")
    assert not violations("agent_factory/plugin.py", "ref = 'workflow_runtime.cpu_tools:cpu_tool'\n"
                          "from .examples import local_example")


@pytest.mark.parametrize("use_git", [False, True], ids=["archive", "checkout"])
def test_architecture_expansion_requires_ownership_and_explicit_direction(tmp_path, use_git):
    if use_git:
        init = git(tmp_path, "init", "--quiet")
        if init is None:
            pytest.skip("Git is unavailable")
        init.check_returncode()
    (tmp_path / "pyproject.toml").write_text(
        '[tool.setuptools.packages.find]\ninclude = ["core"]\n', encoding="utf-8")
    policy = tmp_path / POLICY
    policy.parent.mkdir(parents=True)
    core = tmp_path / "core"
    core.mkdir()
    caller = core / "entry.py"
    caller.write_text("from . import worker\n", encoding="utf-8")
    (core / "worker.py").touch()
    policy.write_text('[modules]\ncore = "runtime"\n[allow]\nruntime = []\n', encoding="utf-8")
    assert not architecture_problems(tmp_path)

    # An unpackaged new namespace must be detected even before anything imports it.
    adapter = tmp_path / "new_adapter"
    adapter.mkdir()
    (adapter / "api.py").write_text("import core.entry as entry\n", encoding="utf-8")
    missing, = architecture_problems(tmp_path)
    assert "new_adapter: 未登记生产模块" in missing

    policy.write_text('[modules]\ncore = "runtime"\nnew_adapter = "runtime"\n'
                      '[allow]\nruntime = []\n', encoding="utf-8")
    assert not architecture_problems(tmp_path)  # Two packages within the same layer.
    separate = '[modules]\ncore = "runtime"\nnew_adapter = "service"\n[allow]\nruntime = []\n'
    policy.write_text(separate + 'service = []\n', encoding="utf-8")
    missing_permission, = architecture_problems(tmp_path)
    assert "new_adapter/api.py:1" in missing_permission and "service → runtime" in missing_permission
    policy.write_text(separate + 'service = ["runtime"]\n', encoding="utf-8")
    assert not architecture_problems(tmp_path)
    caller.write_text("def call():\n    from new_adapter import api\n", encoding="utf-8")
    denied, = architecture_problems(tmp_path)
    assert "core/entry.py:2" in denied and "runtime → service" in denied

    caller.write_text("from . import worker\n", encoding="utf-8")
    (adapter / "api.py").unlink()
    stale, = architecture_problems(tmp_path)
    assert "new_adapter" in stale and "缺少对应源码" in stale


@pytest.mark.parametrize("declarations", [
    'core = []',
    'core = ["*"]\nservice = []',
    'core = "service"\nservice = []',
    'core = ["servcie"]\nservice = []',
])
def test_incomplete_or_unknown_layer_permissions_fail(tmp_path, declarations):
    policy = tmp_path / POLICY
    policy.parent.mkdir(parents=True)
    policy.write_text('[modules]\na = "core"\nb = "service"\n[allow]\n' + declarations, encoding="utf-8")
    with pytest.raises(ValueError, match=POLICY):
        read_rules(tmp_path)
