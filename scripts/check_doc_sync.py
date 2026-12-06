"""Check documentation impact against Git and execute documented CLI examples."""

import argparse
import doctest
from fnmatch import fnmatchcase
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile

import check_knowledge as knowledge


MAP = "docs/architecture/documentation-map.json"
REVIEWS = "docs/architecture/documentation-reviews.json"
LEGACY_PATHS = {
    MAP: "architecture/documentation-map.json",
    knowledge.BASELINE: knowledge.LEGACY_BASELINE,
}
# The old roots remain recognizable when checking a pre-migration Git base.
DOC_ROOTS = {"docs", "architecture", "domains", "plans", "specs"}


def relative_path(value):
    if not isinstance(value, str) or not value:
        raise knowledge.Invalid("Expected a nonempty repository-relative path.")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
        raise knowledge.Invalid(f"Invalid repository-relative path: {value}")
    return value


def load_map(value):
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise knowledge.Invalid("Invalid documentation map schema.")
    rules = value.get("rules")
    examples = value.get("executable_docs")
    if not isinstance(rules, list) or not rules or not isinstance(examples, list):
        raise knowledge.Invalid("Documentation map requires rules and executable_docs.")
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {"id", "sources", "documents"}:
            raise knowledge.Invalid("Invalid documentation rule fields.")
        key = rule["id"]
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", key) or key in seen:
            raise knowledge.Invalid("Invalid or duplicate documentation rule id.")
        seen.add(key)
        for field in ("sources", "documents"):
            paths = rule[field]
            if not isinstance(paths, list) or not paths:
                raise knowledge.Invalid(f"{key}: {field} cannot be empty.")
            for path in paths:
                relative_path(path)
    for path in examples:
        relative_path(path)
    if not examples:
        raise knowledge.Invalid("At least one executable document is required.")
    return value


def read_at(root, revision, name):
    if revision is None:
        return None
    result = knowledge.git(root, "show", f"{revision}:{name}")
    if result.returncode and name in LEGACY_PATHS:
        result = knowledge.git(root, "show", f"{revision}:{LEGACY_PATHS[name]}")
    if result.returncode:
        return None
    return json.loads(result.stdout.decode("utf-8"))


def changes_since(root, base, files):
    # The empty/zero base is reserved for the first push or a root commit.
    if not base or set(base) == {"0"}:
        return None, set(files)
    resolved = knowledge.git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
    if resolved.returncode:
        raise knowledge.Invalid(f"Cannot resolve comparison base: {base}")
    revision = resolved.stdout.decode().strip()
    changed = knowledge.git(root, "diff", "--name-only", "--no-renames", "-z", revision, "--")
    untracked = knowledge.git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if changed.returncode or untracked.returncode:
        raise knowledge.Invalid("Cannot enumerate changes against comparison base.")
    paths = {os.fsdecode(p) for output in (changed.stdout, untracked.stdout) for p in output.split(b"\0") if p}
    return revision, paths


def is_source(name):
    if name in {knowledge.BASELINE, knowledge.LEGACY_BASELINE, REVIEWS,
                "architecture/documentation-reviews.json", "AGENTS.md", "README.md"}:
        return False
    path = PurePosixPath(name)
    return not (path.parts[0] in DOC_ROOTS and path.suffix == ".md")


def impact(root, base="HEAD"):
    if not knowledge.git_root(root):
        raise knowledge.Invalid("Documentation impact checks require Git history.")
    files = knowledge.snapshot(root, True)
    config = load_map(json.loads((root / MAP).read_text(encoding="utf-8")))
    revision, changed = changes_since(root, base, files)
    old = read_at(root, revision, MAP)
    old_rules = load_map(old)["rules"] if old is not None else []
    current_sources = {name for name in files if is_source(name)}
    uncovered = [name for name in sorted(current_sources) if not any(
        fnmatchcase(name, pattern) for rule in config["rules"] for pattern in rule["sources"]
    )]
    if uncovered:
        raise knowledge.Invalid("Unmapped implementation/configuration files:\n" + "\n".join(uncovered))
    for rule in config["rules"]:
        for name in rule["documents"]:
            if name not in files:
                raise knowledge.Invalid(f"{rule['id']}: missing documentation: {name}")
    areas = {}
    # Old rules still apply to deleted/renamed sources and cannot disappear silently.
    for rule in old_rules + config["rules"]:
        sources = {name for name in changed if is_source(name) and any(
            fnmatchcase(name, pattern) for pattern in rule["sources"]
        )}
        if sources:
            area = areas.setdefault(rule["id"], {"sources": set(), "documents": set()})
            area["sources"].update(sources)
            area["documents"].update(rule["documents"])
    candidates = []
    for key, area in sorted(areas.items()):
        unchanged = sorted(area["documents"] - changed)
        if unchanged:
            candidates.append({
                "rule": key,
                "base": revision,
                "sources": {name: files.get(name) for name in sorted(area["sources"])},
                "documents": {name: files.get(name) for name in sorted(area["documents"])},
                "unchanged_documents": unchanged,
            })
    return config, files, revision, changed, areas, candidates


def run_examples(root, documents):
    attempted = 0
    for name in documents:
        text = (root / name).read_text(encoding="utf-8")
        blocks = re.findall(r"^```pycon\s*\n(.*?)^```\s*$", text, re.MULTILINE | re.DOTALL)
        if not blocks:
            raise knowledge.Invalid(f"{name}: no executable pycon examples found.")
        with tempfile.TemporaryDirectory(prefix="doc-example-") as folder:
            example_root = Path(folder)
            (example_root / "README.md").write_text("Example project.\n", encoding="utf-8", newline="\n")

            def run_cli(*args):
                return subprocess.run(
                    [sys.executable, str(root / "scripts/check_knowledge.py"), "--root", str(example_root), *args],
                    cwd=example_root, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=20,
                )

            suite = doctest.DocTestParser().get_doctest(
                "\n\n".join(blocks), {"run_cli": run_cli, "example_root": example_root}, name, name, 0
            )
            if not suite.examples:
                raise knowledge.Invalid(f"{name}: pycon blocks contain no assertions.")
            output = io.StringIO()
            runner = doctest.DocTestRunner()
            result = runner.run(suite, out=output.write)
            if result.failed:
                raise knowledge.Invalid(f"Executable documentation failed: {name}\n{output.getvalue()}")
            attempted += result.attempted
    return attempted


def check(root, base="HEAD"):
    config, files, revision, changed, areas, candidates = impact(root, base)
    value = json.loads((root / REVIEWS).read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("reviews"), list):
        raise knowledge.Invalid("Invalid documentation review schema.")
    for review in value["reviews"]:
        if not isinstance(review, dict) or set(review) != {"rule", "base", "sources", "documents", "reason"}:
            raise knowledge.Invalid("Invalid scoped review fields.")
        if not isinstance(review["reason"], str) or not review["reason"].strip():
            raise knowledge.Invalid("A no-document-change review must explain the reason.")
    missing = []
    for candidate in candidates:
        if not any(all(review[field] == candidate[field] for field in ("rule", "base", "sources", "documents"))
                   for review in value["reviews"]):
            missing.append(f"{candidate['rule']}: unchanged documentation: {', '.join(candidate['unchanged_documents'])}")
    if missing:
        raise knowledge.Invalid("Documentation review required:\n" + "\n".join(missing)
                                + "\nUpdate the documents or use --show-impact to prepare a scoped review with a reason.")
    previous = read_at(root, revision, knowledge.BASELINE)
    if previous is not None:
        knowledge.protect_history(knowledge.read_adrs(root, files), previous)
    count = run_examples(root, config["executable_docs"])
    return f"PASS: {len(changed)} changed paths; {len(areas)} affected documentation areas; {count} executable examples."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--base", default="HEAD", help="Trusted Git base; default HEAD for uncommitted work, empty for first push")
    parser.add_argument("--show-impact", action="store_true", help="Show review fingerprints without approving anything")
    args = parser.parse_args()
    try:
        root = args.root.resolve()
        if args.show_impact:
            *_, candidates = impact(root, args.base)
            print(json.dumps(candidates, ensure_ascii=False, indent=2))
        else:
            print(check(root, args.base))
        return 0
    except (knowledge.Invalid, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
