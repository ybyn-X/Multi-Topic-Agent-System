"""Check reviewed project bytes and ADR history; never infer semantic correctness."""

import argparse
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys


BASELINE = "docs/architecture/knowledge-baseline.json"
LEGACY_BASELINE = "architecture/knowledge-baseline.json"
REVIEWS = "docs/architecture/documentation-reviews.json"
ADR_DIR = "docs/architecture/adr"
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules"}
TRANSITIONS = {
    "Proposed": {"Proposed", "Accepted", "Rejected"},
    "Accepted": {"Accepted", "Superseded", "Deprecated"},
    "Superseded": {"Superseded"},
    "Deprecated": {"Deprecated"},
    "Rejected": {"Rejected"},
}
ADR_BLOCK = re.compile(r"```adr\n(.*?)\n```", re.DOTALL)
ADR_FIELDS = {
    "id", "date", "status", "implementation", "supersedes",
    "superseded_by", "evidence",
}


class Invalid(ValueError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(root, *args):
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, check=False
        )
    except FileNotFoundError:
        return None


def git_root(root):
    result = git(root, "rev-parse", "--show-toplevel")
    if result is None or result.returncode:
        return False
    found = Path(os.fsdecode(result.stdout).strip()).resolve()
    if found != root.resolve():
        raise Invalid("Project must be its own Git root, not part of a parent repository.")
    return True


def snapshot(root, versioned):
    if versioned:
        result = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
        if result.returncode:
            raise Invalid("Cannot enumerate Git files.")
        paths = {os.fsdecode(item) for item in result.stdout.split(b"\0") if item}
    else:
        paths = set()
        for folder, dirs, names in os.walk(root):
            for name in dirs:
                if name not in SKIP_DIRS and (Path(folder) / name).is_symlink():
                    raise Invalid(f"Symlink directories are unsupported: {name}")
            dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
            paths.update((Path(folder) / name).relative_to(root).as_posix() for name in names)
    files = {}
    for name in sorted(paths):
        if name == BASELINE:
            continue
        path = root / name
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != root):
            raise Invalid(f"Symlink paths are unsupported: {name}")
        if path.is_file():
            files[name] = digest(path.read_bytes())
        elif path.exists():
            raise Invalid(f"Expected a regular file: {name}")
    return files


def baseline(root, required=True):
    path = root / BASELINE
    if not path.exists():
        if required:
            raise Invalid("No review baseline. Review the project before using record.")
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise Invalid("Invalid baseline schema.")
    if not all(isinstance(value.get(key), dict) for key in ("files", "adrs", "review")):
        raise Invalid("Invalid baseline contents.")
    if not value["review"].get("note"):
        raise Invalid("Baseline must retain a review note.")
    return value


def read_adrs(root, files):
    adrs = {}
    for path in sorted((root / ADR_DIR).glob("*.md")):
        if path.name in {"README.md", "template.md"}:
            continue
        relative = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        blocks = list(ADR_BLOCK.finditer(text))
        if len(blocks) != 1:
            raise Invalid(f"{relative}: expected one adr JSON block.")
        block = blocks[0]
        meta = json.loads(block.group(1))
        if not isinstance(meta, dict) or set(meta) != ADR_FIELDS:
            raise Invalid(f"{relative}: incorrect ADR metadata fields.")
        key = meta["id"]
        if not isinstance(key, str) or not re.fullmatch(r"ADR-\d{4}", key):
            raise Invalid(f"{relative}: invalid ADR id.")
        if not re.fullmatch(rf"{key[4:]}-[\w-]+\.md", path.name) or key in adrs:
            raise Invalid(f"{relative}: duplicate id or filename does not match id.")
        if relative not in files:
            raise Invalid(f"{relative}: ADR must be included in the project snapshot.")
        if not isinstance(meta["date"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", meta["date"]):
            raise Invalid(f"{relative}: date must use YYYY-MM-DD.")
        date.fromisoformat(meta["date"])
        if not isinstance(meta["status"], str) or meta["status"] not in TRANSITIONS:
            raise Invalid(f"{key}: invalid status.")
        if meta["implementation"] not in ("planned", "implemented", "retired"):
            raise Invalid(f"{key}: invalid implementation state.")
        for field in ("supersedes", "evidence"):
            values = meta[field]
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise Invalid(f"{key}: {field} must be a list of strings.")
            if len(set(values)) != len(values):
                raise Invalid(f"{key}: duplicate {field} entries.")
        successor = meta["superseded_by"]
        if successor is not None and not isinstance(successor, str):
            raise Invalid(f"{key}: invalid superseded_by.")
        if (meta["status"] == "Superseded") != (successor is not None):
            raise Invalid(f"{key}: only Superseded ADRs must have a successor.")
        if meta["implementation"] == "implemented" and not meta["evidence"]:
            raise Invalid(f"{key}: implemented requires evidence paths.")
        for evidence in meta["evidence"]:
            ref = PurePosixPath(evidence)
            if ref.is_absolute() or ".." in ref.parts or "\\" in evidence or evidence not in files:
                raise Invalid(f"{key}: evidence is missing or outside snapshot: {evidence}")
        adrs[key] = {
            **meta, "path": relative,
            "body_sha256": digest((text[:block.start()] + text[block.end():]).encode("utf-8")),
        }
    for key, item in adrs.items():
        successor = item["superseded_by"]
        if successor:
            target = adrs.get(successor)
            if not target or key not in target["supersedes"]:
                raise Invalid(f"{key}: successor must link back via supersedes.")
            if target["status"] not in {"Accepted", "Superseded", "Deprecated"}:
                raise Invalid(f"{key}: successor is not an accepted decision.")
        for old_id in item["supersedes"]:
            old = adrs.get(old_id)
            if not old or old_id == key:
                raise Invalid(f"{key}: invalid supersedes target: {old_id}")
            if item["status"] in {"Accepted", "Superseded", "Deprecated"}:
                if old["status"] != "Superseded" or old["superseded_by"] != key:
                    raise Invalid(f"{key}: supersedes requires a reciprocal Superseded record.")
        seen = {key}
        while successor:
            if successor in seen:
                raise Invalid(f"{key}: cyclic supersession chain.")
            seen.add(successor)
            if successor not in adrs:
                raise Invalid(f"{key}: missing successor {successor}.")
            successor = adrs[successor]["superseded_by"]
    return adrs


def protect_history(current, previous):
    if previous is None:
        return
    for key, old in previous["adrs"].items():
        new = current.get(key)
        if new is None:
            if old["status"] != "Proposed":
                raise Invalid(f"{key}: historical ADR cannot be deleted.")
            continue
        if new["status"] not in TRANSITIONS[old["status"]]:
            raise Invalid(f"{key}: invalid status transition {old['status']} -> {new['status']}.")
        if old["status"] != "Proposed":
            for field in ("body_sha256", "id", "date", "supersedes"):
                if new[field] != old[field]:
                    raise Invalid(f"{key}: frozen {field} changed; create a new ADR.")
            # Only the approved root -> docs/ relocation is compatible with history.
            # Renaming a decision or reversing the migration remains forbidden.
            relocated = old["path"].startswith("architecture/adr/") and new["path"] == "docs/" + old["path"]
            if new["path"] != old["path"] and not relocated:
                raise Invalid(f"{key}: frozen path changed; create a new ADR.")


def check(root, require_git=False):
    versioned = git_root(root)
    if require_git and not versioned:
        raise Invalid("Version gate requires a Git repository; only workspace checks are available.")
    saved = baseline(root)
    files = snapshot(root, versioned)
    adrs = read_adrs(root, files)
    protect_history(adrs, saved)
    changes = []
    for name in sorted(files.keys() | saved["files"].keys()):
        if name not in saved["files"]:
            changes.append(f"added: {name}")
        elif name not in files:
            changes.append(f"deleted: {name}")
        elif files[name] != saved["files"][name]:
            changes.append(f"modified: {name}")
    if changes:
        raise Invalid("Review baseline is stale. Reconcile documentation and implementation:\n" + "\n".join(changes))
    if adrs != saved["adrs"]:
        raise Invalid("ADR baseline differs from current metadata.")
    if require_git:
        tracked = git(root, "ls-files", "--error-unmatch", BASELINE)
        status = git(root, "status", "--porcelain", "--untracked-files=all")
        if tracked.returncode or status.returncode or status.stdout.strip():
            raise Invalid("Version gate requires a clean worktree and a committed baseline.")
    mode = "committed Git snapshot" if require_git else "workspace snapshot"
    context = "" if versioned else " (no Git version binding)"
    return f"PASS: {mode}{context}; {len(files)} files, {len(adrs)} ADRs. Semantic review remains required."


def _main_watermark(root):
    bases = []
    for ref in ("refs/heads/main", "refs/remotes/origin/main"):
        resolved = git(root, "rev-parse", "--verify", "--quiet", ref)
        if not resolved or resolved.returncode:
            continue
        merged = git(root, "merge-base", "HEAD", ref)
        if merged and not merged.returncode:
            sha = merged.stdout.decode().strip()
            if sha and sha not in bases:
                bases.append(sha)
    if not bases:
        return None
    watermark = bases[0]
    for candidate in bases[1:]:
        is_anc = git(root, "merge-base", "--is-ancestor", watermark, candidate)
        if is_anc and not is_anc.returncode:
            watermark = candidate
    return watermark


def prune_expired_reviews(root, versioned):
    """Drop review entries whose base is a strict ancestor of HEAD's main watermark."""
    if not versioned:
        return 0
    path = root / REVIEWS
    if not path.is_file():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return 0
    reviews = data.get("reviews")
    if not isinstance(reviews, list) or not reviews:
        return 0
    watermark = _main_watermark(root)
    if not watermark:
        return 0
    kept = []
    pruned = 0
    for item in reviews:
        base = item.get("base") if isinstance(item, dict) else None
        if isinstance(base, str) and base and base != watermark:
            is_anc = git(root, "merge-base", "--is-ancestor", base, watermark)
            if is_anc and not is_anc.returncode:
                pruned += 1
                continue
        kept.append(item)
    if pruned:
        data["reviews"] = kept
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return pruned


def record(root, note):
    if not note.strip():
        raise Invalid("A substantive review note is required.")
    versioned = git_root(root)
    saved = baseline(root, required=False)
    pruned = prune_expired_reviews(root, versioned)
    files = snapshot(root, versioned)
    adrs = read_adrs(root, files)
    protect_history(adrs, saved)
    head = git(root, "rev-parse", "--verify", "HEAD") if versioned else None
    value = {
        "schema_version": 1,
        "review": {
            "at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "note": note.strip(),
            "git_head_at_review": head.stdout.decode().strip() if head and not head.returncode else None,
        },
        "files": files,
        "adrs": adrs,
    }
    path = root / BASELINE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    suffix = f" Pruned {pruned} expired review(s)." if pruned else ""
    return f"RECORDED: {len(files)} files, {len(adrs)} ADRs.{suffix} Run check before committing."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    commands = parser.add_subparsers(dest="command", required=True)
    checking = commands.add_parser("check", help="Read-only drift and ADR validation")
    checking.add_argument("--require-git", action="store_true", help="Require a clean, committed Git snapshot")
    recording = commands.add_parser("record", help="Record a completed semantic review; never run in CI")
    recording.add_argument("--note", required=True)
    args = parser.parse_args()
    try:
        root = args.root.resolve()
        if not root.is_dir():
            raise Invalid("Project root does not exist.")
        result = check(root, args.require_git) if args.command == "check" else record(root, args.note)
        print(result)
        return 0
    except (Invalid, OSError, ValueError, KeyError, TypeError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
