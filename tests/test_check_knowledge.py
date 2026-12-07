import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_knowledge.py"
spec = importlib.util.spec_from_file_location("knowledge", SCRIPT)
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)


class KnowledgeChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.write("src/app.py", "print('initial')\n")
        self.write_adr(1)
        knowledge.record(self.root, "Reviewed the fixture source and initial decision.")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def write_adr(self, number, status="Accepted", supersedes=None, successor=None, body="Decision."):
        key = f"ADR-{number:04d}"
        meta = {
            "id": key, "date": "2026-12-05", "status": status,
            "implementation": "implemented", "evidence": ["src/app.py"],
            "supersedes": supersedes or [], "superseded_by": successor,
        }
        self.write(
            f"docs/architecture/adr/{number:04d}-decision.md",
            f"# {key}\n\n```adr\n{json.dumps(meta)}\n```\n\n{body}\n",
        )

    def test_reviewed_workspace_passes_without_claiming_git(self):
        self.assertIn("no Git version binding", knowledge.check(self.root))

    def test_modified_source_requires_review(self):
        self.write("src/app.py", "print('changed')\n")
        with self.assertRaisesRegex(knowledge.Invalid, "modified: src/app.py"):
            knowledge.check(self.root)
        knowledge.record(self.root, "Reconciled changed source behavior with documentation.")
        self.assertIn("PASS", knowledge.check(self.root))

    def test_new_source_directory_cannot_escape_snapshot(self):
        self.write("new-module/worker.py", "pass\n")
        with self.assertRaisesRegex(knowledge.Invalid, "added: new-module/worker.py"):
            knowledge.check(self.root)

    def test_deleted_and_renamed_files_are_detected(self):
        self.write("config.json", "{}")
        knowledge.record(self.root, "Reviewed configuration.")
        (self.root / "config.json").rename(self.root / "renamed.json")
        with self.assertRaisesRegex(knowledge.Invalid, "deleted: config.json"):
            knowledge.check(self.root)

    def test_document_edit_also_requires_review(self):
        self.write("docs/specs/feature.md", "Expected behavior")
        knowledge.record(self.root, "Reviewed specification.")
        self.write("docs/specs/feature.md", "Changed expected behavior")
        with self.assertRaisesRegex(knowledge.Invalid, "modified: docs/specs/feature.md"):
            knowledge.check(self.root)

    def test_accepted_body_cannot_be_rewritten_even_by_record(self):
        self.write_adr(1, body="Secretly replaced the old rationale.")
        for operation in (lambda: knowledge.check(self.root), lambda: knowledge.record(self.root, "Rebaseline")):
            with self.subTest(operation=operation):
                with self.assertRaisesRegex(knowledge.Invalid, "frozen body_sha256"):
                    operation()

    def test_accepted_history_cannot_be_deleted(self):
        (self.root / "docs/architecture/adr/0001-decision.md").unlink()
        with self.assertRaisesRegex(knowledge.Invalid, "cannot be deleted"):
            knowledge.record(self.root, "Attempt to delete history")

    def test_docs_relocation_preserves_frozen_body(self):
        previous = knowledge.baseline(self.root)
        previous["adrs"]["ADR-0001"]["path"] = "architecture/adr/0001-decision.md"
        current = knowledge.read_adrs(self.root, knowledge.snapshot(self.root, False))
        knowledge.protect_history(current, previous)
        self.write_adr(1, body="Changed during relocation.")
        changed = knowledge.read_adrs(self.root, knowledge.snapshot(self.root, False))
        with self.assertRaisesRegex(knowledge.Invalid, "frozen body_sha256"):
            knowledge.protect_history(changed, previous)

    def test_docs_relocation_does_not_allow_renaming_or_moving_back(self):
        previous = knowledge.baseline(self.root)
        current = knowledge.read_adrs(self.root, knowledge.snapshot(self.root, False))
        for path in ("docs/architecture/adr/0001-renamed.md", "architecture/adr/0001-decision.md"):
            with self.subTest(path=path):
                current["ADR-0001"]["path"] = path
                with self.assertRaisesRegex(knowledge.Invalid, "frozen path"):
                    knowledge.protect_history(current, previous)

    def test_valid_bidirectional_replacement_passes(self):
        self.write_adr(1, status="Superseded", successor="ADR-0002")
        self.write_adr(2, supersedes=["ADR-0001"])
        knowledge.record(self.root, "Reviewed replacement decision and both links.")
        self.assertIn("2 ADRs", knowledge.check(self.root))

    def test_one_way_replacement_is_rejected(self):
        self.write_adr(2, supersedes=["ADR-0001"])
        with self.assertRaisesRegex(knowledge.Invalid, "reciprocal"):
            knowledge.record(self.root, "Invalid replacement")

    def test_missing_successor_is_rejected(self):
        self.write_adr(1, status="Superseded", successor="ADR-0099")
        with self.assertRaisesRegex(knowledge.Invalid, "link back"):
            knowledge.record(self.root, "Missing replacement")

    def test_cycle_is_rejected(self):
        self.write_adr(1, status="Superseded", supersedes=["ADR-0002"], successor="ADR-0002")
        self.write_adr(2, status="Superseded", supersedes=["ADR-0001"], successor="ADR-0001")
        with self.assertRaisesRegex(knowledge.Invalid, "cyclic"):
            knowledge.record(self.root, "Invalid cycle")

    def test_invalid_status_rollback_is_rejected(self):
        self.write_adr(1, status="Proposed")
        with self.assertRaisesRegex(knowledge.Invalid, "invalid status transition"):
            knowledge.record(self.root, "Invalid rollback")

    def test_missing_implementation_evidence_is_rejected(self):
        (self.root / "src/app.py").unlink()
        with self.assertRaisesRegex(knowledge.Invalid, "evidence is missing"):
            knowledge.record(self.root, "Lost implementation")

    def test_strict_mode_rejects_no_git(self):
        with self.assertRaisesRegex(knowledge.Invalid, "requires a Git repository"):
            knowledge.check(self.root, require_git=True)

    @unittest.skipUnless(shutil.which("git"), "Git is not installed")
    def test_committed_git_gate_and_untracked_file_detection(self):
        def git(*args):
            result = subprocess.run(
                ["git", "-C", str(self.root), *args], capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        git("init", "--quiet")
        with self.assertRaisesRegex(knowledge.Invalid, "clean worktree"):
            knowledge.check(self.root, require_git=True)
        git("add", ".")
        git("-c", "user.name=Knowledge Test", "-c", "user.email=knowledge@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Reviewed fixture")
        self.assertIn("committed Git snapshot", knowledge.check(self.root, require_git=True))
        self.write("new.py", "pass\n")
        with self.assertRaisesRegex(knowledge.Invalid, "added: new.py"):
            knowledge.check(self.root, require_git=True)

    @unittest.skipUnless(shutil.which("git"), "Git is not installed")
    def test_record_prunes_expired_reviews_merged_into_main(self):
        def git(*args):
            result = subprocess.run(
                ["git", "-C", str(self.root), *args], capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        def commit(message):
            git("add", ".")
            git("-c", "user.name=Knowledge Test", "-c", "user.email=knowledge@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", message)
            return git("rev-parse", "HEAD")

        git("init", "--quiet", "-b", "main")
        old_base = commit("Initial main")
        self.write("README.md", "# Updated\n")
        current_main = commit("Second main")
        git("checkout", "--quiet", "-b", "task/feature")
        self.write(
            knowledge.REVIEWS,
            json.dumps(
                {
                    "schema_version": 1,
                    "reviews": [
                        {"rule": "old-rule", "base": old_base, "sources": {}, "documents": {}, "reason": "stale"},
                        {"rule": "active-rule", "base": current_main, "sources": {}, "documents": {}, "reason": "active"},
                        {"rule": "other-rule", "base": "deadbeef" * 5, "sources": {}, "documents": {}, "reason": "unmerged"},
                    ],
                },
                indent=2,
            ) + "\n",
        )
        output = knowledge.record(self.root, "Reviewed feature branch.")
        self.assertIn("Pruned 1 expired review(s).", output)
        remaining = json.loads((self.root / knowledge.REVIEWS).read_text(encoding="utf-8"))["reviews"]
        self.assertEqual([item["rule"] for item in remaining], ["active-rule", "other-rule"])
        self.assertIn("PASS", knowledge.check(self.root))


if __name__ == "__main__":
    unittest.main()
