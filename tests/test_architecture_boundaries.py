"""Check direct Python dependencies and the LangChain assembly entry point."""

import ast
from fnmatch import fnmatchcase
from pathlib import Path
import tomllib

import pytest


ROOT = Path(__file__).resolve().parents[1]
BUILDER = "agent_factory/builder.py"
ASSEMBLY_FUNCTIONS = {"langchain.agents.create_agent", "langchain.agents.factory.create_agent"}
SCOPES = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
GUIDE = "docs/architecture/task-runtime.md"


def production_files(root):
    with (root / "pyproject.toml").open("rb") as stream:
        packages = tomllib.load(stream)["tool"]["setuptools"]["packages"]["find"]["include"]
    yield from sorted(root.glob("*.py"))
    for directory in sorted(root.iterdir()):
        if directory.is_dir() and any(fnmatchcase(directory.name, item.split(".")[0]) for item in packages):
            yield from sorted(directory.rglob("*.py"))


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


def violations(path, source):
    problems = []

    def report(node, message):
        problems.append(f"{path}:{node.lineno}: {message} ({GUIDE})")

    def check_scope(scope, inherited, in_builder=False):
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
                if path.startswith("agent_factory/") and package == "workflow_runtime":
                    report(node, "Agent 组装层直接导入工作流。请通过 Builder 从工作流侧接入。")
                if package in {"examples", "tests"}:
                    report(node, f"生产模块直接导入 {package}。请将运行所需逻辑放入所属生产模块。")
                if local == "*":
                    entry = qualified.removesuffix("*") + "create_agent"
                    if entry in ASSEMBLY_FUNCTIONS:
                        aliases["create_agent"] = entry
                else:
                    aliases[local] = qualified

        for node in nodes:
            if isinstance(node, SCOPES):
                builder_class = (path == BUILDER and isinstance(scope, ast.Module)
                                 and isinstance(node, ast.ClassDef) and node.name == "LangChainBuilder")
                check_scope(node, aliases, in_builder or builder_class)
            elif isinstance(node, ast.Call) and not in_builder:
                if call_target(node.func, aliases) in ASSEMBLY_FUNCTIONS:
                    report(node, "直接调用 LangChain create_agent。请经 AgentFactory 和 LangChainBuilder.build 组装。")

    check_scope(ast.parse(source, filename=path), {})
    return sorted(problems)


def test_production_architecture():
    problems = []
    for file in production_files(ROOT):
        problems.extend(violations(file.relative_to(ROOT).as_posix(), file.read_text(encoding="utf-8-sig")))
    assert not problems, "\n" + "\n".join(problems)


@pytest.mark.parametrize(("path", "source", "line", "reason"), [
    ("agent_factory/plugin.py", "def load():\n    import workflow_runtime.host as host", 2, "直接导入工作流"),
    ("tools/plugin.py", "from examples.release_topic import digest", 1, "直接导入 examples"),
    ("main.py", "import os, tests.conftest", 1, "直接导入 tests"),
    ("workflow_runtime/node.py", "from langchain.agents import create_agent as make\nmake()", 2, "直接调用"),
    ("config/plugin.py", "from langchain import agents as api\napi.create_agent()", 2, "直接调用"),
    (BUILDER, "import langchain.agents.factory as api\ndef alternate():\n    api.create_agent()", 3, "直接调用"),
])
def test_reports_boundary_crossing(path, source, line, reason):
    message, = violations(path, source)
    assert message.startswith(f"{path}:{line}:") and reason in message and GUIDE in message


def test_current_extension_paths_are_allowed():
    assert not violations(BUILDER, "from langchain.agents import create_agent as make\n"
                          "class LangChainBuilder:\n    def build(self):\n        return self._compile()\n"
                          "    def _compile(self):\n        return make()")
    assert not violations("workflow_runtime/plugin.py", "from agent_factory import AgentFactory\n"
                          "def assemble(factory):\n    return factory.create_agent()")
    assert not violations("agent_factory/plugin.py", "ref = 'workflow_runtime.cpu_tools:cpu_tool'\n"
                          "from .examples import local_example")
