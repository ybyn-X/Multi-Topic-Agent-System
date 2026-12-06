import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "scripts"))
import check_doc_sync as sync


@unittest.skipUnless(shutil.which("git"), "Git is required")
class DocumentationSyncChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.write("scripts/check_knowledge.py", (PROJECT / "scripts/check_knowledge.py").read_text(encoding="utf-8"))
        self.write("docs/specs/tool.md", (PROJECT / "docs/specs/knowledge-cli.md").read_text(encoding="utf-8"))
        self.write("docs/architecture/mapping.md", "The tool and policy have explicit documentation owners.\n")
        self.write(".gitattributes", "* text=auto eol=lf\n")
        self.write(".gitignore", "__pycache__/\n")
        self.config = {
            "schema_version": 1,
            "rules": [
                {"id": "tool", "sources": ["scripts/check_knowledge.py"], "documents": ["docs/specs/tool.md"]},
                {"id": "policy", "sources": [sync.MAP, ".gitattributes", ".gitignore"],
                 "documents": ["docs/architecture/mapping.md"]},
            ],
            "executable_docs": ["docs/specs/tool.md"],
        }
        self.write_json(sync.MAP, self.config)
        self.write_json(sync.REVIEWS, {"schema_version": 1, "reviews": []})
        self.git("init", "--quiet")
        sync.knowledge.record(self.root, "Reviewed fixture CLI and documentation.")
        self.commit()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def write_json(self, name, value):
        self.write(name, json.dumps(value, indent=2) + "\n")

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self):
        self.git("add", ".")
        self.git("-c", "user.name=Documentation Test", "-c", "user.email=docs@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Reviewed fixture")

    def change_tool(self, comment="Internal refactor"):
        path = self.root / "scripts/check_knowledge.py"
        self.write("scripts/check_knowledge.py", path.read_text(encoding="utf-8") + f"\n# {comment}\n")

    def acknowledge(self):
        *_, candidates = sync.impact(self.root)
        reviews = []
        for candidate in candidates:
            candidate.pop("unchanged_documents")
            candidate["reason"] = "Only an internal comment changed; CLI behavior and executable examples remain valid."
            reviews.append(candidate)
        self.write_json(sync.REVIEWS, {"schema_version": 1, "reviews": reviews})

    def test_current_docs_and_real_cli_examples_pass(self):
        self.assertIn("10 executable examples", sync.check(self.root))

    def test_split_requires_ownership_even_when_the_donor_and_docs_change(self):
        donor = "workflow_runtime/dispatch.py"
        child = "workflow_runtime/quota_policy.py"
        spec = "docs/specs/resource-limits.md"
        shared = "docs/architecture/task-runtime.md"
        self.config["schema_version"] = 2
        resource_rule = {"id": "workflow-resources", "sources": [donor], "documents": [spec]}
        self.config["rules"].extend([
            {"id": "workflow-runtime", "sources": ["workflow_runtime/core.py"],
             "also_review": ["workflow_runtime/*"], "documents": [shared]},
            resource_rule,
        ])
        self.write("workflow_runtime/core.py", "# general runtime\n")
        self.write(spec, "One work item may wait.\n")
        self.write(shared, "Admission runs inside the runtime.\n")
        self.write(donor, "def admit(free):\n    return bool(free)\n")
        self.write_json(sync.MAP, self.config)
        self.commit()
        base = self.git("rev-parse", "HEAD")
        self.write(child, "def admit(free):\n    return bool(free)\n")
        self.write(donor, "from .quota_policy import admit\n")
        self.write(shared, "Admission now delegates to the extracted policy.\n")
        self.write(spec, "One work item may wait in the extracted policy.\n")

        with self.assertRaisesRegex(sync.knowledge.Invalid, "quota_policy"):
            sync.check(self.root, base)

        resource_rule["sources"].append(child)
        self.write_json(sync.MAP, self.config)
        self.write("docs/architecture/mapping.md", "Registered the extracted admission policy.\n")
        self.assertIn("PASS", sync.check(self.root, base))
        self.commit()
        self.assertIn("PASS", sync.check(self.root, base))

        self.write(child, "def admit(free):\n    return free > 0\n")
        *_, areas, candidates = sync.impact(self.root)
        self.assertEqual(set(areas), {"workflow-runtime", "workflow-resources"})
        self.assertTrue({shared, spec} <= {doc for row in candidates for doc in row["unchanged_documents"]})
        with self.assertRaisesRegex(sync.knowledge.Invalid, "resource-limits"):
            sync.check(self.root)

    def test_project_mixed_directories_and_inherited_specialties(self):
        config = sync.load_map(json.loads((PROJECT / sync.MAP).read_text(encoding="utf-8")))
        resource_spec = "docs/specs/resource-limits.md"
        event_spec = "docs/specs/event-query.md"
        for name, expected in [("dispatch.py", [resource_spec]), ("runtime.py", [resource_spec, event_spec])]:
            with self.subTest(name=name):
                owners, rules = sync.source_rules(f"workflow_runtime/{name}", config["rules"])
                self.assertTrue(owners)
                docs = {doc for rule in rules for doc in rule["documents"]}
                self.assertTrue(set(expected) | {"docs/architecture/task-runtime.md"} <= docs)
        # Probe matching rules without creating files in the developer's checkout.
        for parent in ("workflow_runtime", "tests/workflows"):
            for directory, owners, specs in [("", [], []), ("resources/", ["workflow-resources"], [resource_spec]),
                                             ("events/", ["workflow-events"], [event_spec])]:
                path = f"{parent}/{directory}new_example_for_coverage.py"
                with self.subTest(path=path):
                    actual, rules = sync.source_rules(path, config["rules"])
                    self.assertEqual(actual, owners)
                    self.assertIn("workflow-runtime", [rule["id"] for rule in rules])
                    self.assertTrue(set(specs) <= {doc for rule in rules for doc in rule["documents"]})

    def test_source_cli_checks_the_selected_file_in_isolation(self):
        new = "scripts/new.py"
        self.write(new, "# new file without an owner\n")
        command = [sys.executable, str(PROJECT / "scripts/check_doc_sync.py"), "--root", str(self.root), "--source"]
        def query(*args):
            return subprocess.run(command + list(args), capture_output=True, text=True)

        donor = "scripts/check_knowledge.py"
        result = query(donor, "--expect-doc", "docs/specs/tool.md")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["documents"], ["docs/specs/tool.md"])
        wrong = query(donor, "--expect-doc", "docs/specs/tool.md", "--expect-doc", "docs/architecture/mapping.md")
        self.assertEqual(wrong.returncode, 1)
        self.assertIn("missing expected documentation: docs/architecture/mapping.md", wrong.stderr)
        self.assertNotEqual(query(new).returncode, 0)
        self.assertNotEqual(query("scripts/missing.py").returncode, 0)

    def test_removing_one_owner_requires_review_even_if_only_the_map_changed(self):
        donor = "scripts/check_knowledge.py"
        self.config["rules"][1]["sources"].append(donor)
        self.write_json(sync.MAP, self.config)
        self.commit()
        self.config["rules"] = self.config["rules"][1:]
        self.write_json(sync.MAP, self.config)
        self.write("docs/architecture/mapping.md", "The shared policy still owns the file.\n")
        *_, areas, _ = sync.impact(self.root)
        self.assertEqual(areas["tool"]["sources"], {donor, sync.MAP})
        self.assertNotIn(donor, areas["policy"]["sources"])
        with self.assertRaisesRegex(sync.knowledge.Invalid, "tool: unchanged documentation"):
            sync.check(self.root)

    def test_rename_requires_retiring_stale_literal_and_reviewing_old_docs(self):
        old_path, new_path = "scripts/original.py", "scripts/renamed.py"
        self.config["schema_version"] = 2
        rule = self.config["rules"][0]
        rule["sources"].append(old_path)
        self.write(old_path, "old_name = 1\n")
        self.write_json(sync.MAP, self.config)
        self.commit()
        (self.root / old_path).rename(self.root / new_path)
        rule["sources"].append(new_path)
        self.write_json(sync.MAP, self.config)
        with self.assertRaisesRegex(sync.knowledge.Invalid, "missing registered source: scripts/original.py"):
            sync.impact(self.root)
        rule["sources"].remove(old_path)
        self.write_json(sync.MAP, self.config)
        *_, areas, _ = sync.impact(self.root)
        self.assertTrue({old_path, new_path} <= areas["tool"]["sources"])

    def test_refreshing_snapshot_cannot_waive_unchanged_docs(self):
        self.change_tool()
        sync.knowledge.record(self.root, "Blindly refreshed the global snapshot for regression test.")
        self.assertIn("PASS", sync.knowledge.check(self.root))
        with self.assertRaisesRegex(sync.knowledge.Invalid, "tool: unchanged documentation"):
            sync.check(self.root)

    def test_updating_affected_document_allows_the_change(self):
        self.change_tool()
        path = self.root / "docs/specs/tool.md"
        self.write("docs/specs/tool.md", path.read_text(encoding="utf-8") + "\nReviewed the internal refactor; behavior is unchanged.\n")
        self.assertIn("PASS", sync.check(self.root))

    def test_wrong_documented_result_fails_despite_snapshot_refresh(self):
        path = self.root / "docs/specs/tool.md"
        text = path.read_text(encoding="utf-8").replace('>>> run_cli("record").returncode\n2', '>>> run_cli("record").returncode\n0')
        self.write("docs/specs/tool.md", text)
        sync.knowledge.record(self.root, "Snapshot contains the intentionally incorrect example.")
        self.assertIn("PASS", sync.knowledge.check(self.root))
        with self.assertRaisesRegex(sync.knowledge.Invalid, "Executable documentation failed"):
            sync.check(self.root)

    def test_removing_executable_examples_fails(self):
        self.write("docs/specs/tool.md", "Examples accidentally removed.\n")
        with self.assertRaisesRegex(sync.knowledge.Invalid, "no executable pycon"):
            sync.check(self.root)

    def test_untracked_source_requires_a_mapping(self):
        self.write("new-module/entry.js", "export const value = 1;\n")
        with self.assertRaisesRegex(sync.knowledge.Invalid, "Unmapped implementation"):
            sync.check(self.root)

    def test_runtime_prompt_requires_a_source_mapping(self):
        self.write("config/agents/example/SOUL.md", "Change the agent behavior.\n")
        with self.assertRaisesRegex(sync.knowledge.Invalid, "Unmapped implementation"):
            sync.check(self.root)

    def test_legacy_mapping_still_protects_deleted_source(self):
        legacy = sync.LEGACY_PATHS[sync.MAP]
        self.write_json(legacy, self.config)
        (self.root / sync.MAP).unlink()
        self.commit()
        (self.root / legacy).unlink()
        (self.root / "scripts/check_knowledge.py").unlink()
        self.config["rules"] = self.config["rules"][1:]
        self.write_json(sync.MAP, self.config)
        self.write("docs/architecture/mapping.md", "Moved the map and retired the tool.\n")
        with self.assertRaisesRegex(sync.knowledge.Invalid, "tool: unchanged documentation"):
            sync.check(self.root)

    def test_legacy_baseline_rejects_rewritten_adr_during_relocation(self):
        meta = {"id": "ADR-0001", "date": "2026-12-05", "status": "Accepted",
                "implementation": "implemented", "supersedes": [], "superseded_by": None,
                "evidence": ["scripts/check_knowledge.py"]}
        name = "docs/architecture/adr/0001-example.md"
        self.write(name, f"# Decision\n```adr\n{json.dumps(meta)}\n```\nOriginal rationale.\n")
        sync.knowledge.record(self.root, "Reviewed original ADR.")
        saved = sync.knowledge.baseline(self.root)
        saved["adrs"]["ADR-0001"]["path"] = name.removeprefix("docs/")
        self.write_json(sync.knowledge.LEGACY_BASELINE, saved)
        (self.root / sync.knowledge.BASELINE).unlink()
        self.commit()
        (self.root / sync.knowledge.LEGACY_BASELINE).unlink()
        self.write(name, (self.root / name).read_text(encoding="utf-8").replace("Original", "Rewritten"))
        sync.knowledge.record(self.root, "A new snapshot cannot replace the Git history check.")
        self.assertIn("PASS", sync.knowledge.check(self.root))
        with self.assertRaisesRegex(sync.knowledge.Invalid, "frozen body_sha256"):
            sync.check(self.root)

    def test_removing_a_rule_cannot_hide_an_existing_source(self):
        self.config["rules"] = self.config["rules"][1:]
        self.write_json(sync.MAP, self.config)
        with self.assertRaisesRegex(sync.knowledge.Invalid, "Unmapped implementation"):
            sync.check(self.root)

    def test_deleted_source_still_uses_old_mapping(self):
        (self.root / "scripts/check_knowledge.py").unlink()
        self.config["rules"] = self.config["rules"][1:]
        self.write_json(sync.MAP, self.config)
        self.write("docs/architecture/mapping.md", "Removed the tool mapping after retirement.\n")
        with self.assertRaisesRegex(sync.knowledge.Invalid, "tool: unchanged documentation"):
            sync.check(self.root)

    def test_scoped_review_accepts_no_behavior_change(self):
        self.change_tool()
        self.acknowledge()
        self.assertIn("PASS", sync.check(self.root))

    def test_scoped_review_cannot_cover_a_later_source_change(self):
        self.change_tool()
        self.acknowledge()
        self.change_tool("A second distinct change")
        with self.assertRaisesRegex(sync.knowledge.Invalid, "unchanged documentation"):
            sync.check(self.root)

    def test_scoped_review_requires_a_reason(self):
        self.change_tool()
        self.acknowledge()
        value = json.loads((self.root / sync.REVIEWS).read_text(encoding="utf-8"))
        value["reviews"][0]["reason"] = "  "
        self.write_json(sync.REVIEWS, value)
        with self.assertRaisesRegex(sync.knowledge.Invalid, "explain the reason"):
            sync.check(self.root)

    def test_unknown_git_base_fails_closed(self):
        with self.assertRaisesRegex(sync.knowledge.Invalid, "Cannot resolve comparison base"):
            sync.check(self.root, "missing-branch")

    def test_first_push_compares_all_files(self):
        self.assertIn("PASS", sync.check(self.root, "0" * 40))

    def test_adr_history_is_checked_against_git_not_edited_lock(self):
        meta = {"id": "ADR-0001", "date": "2026-12-05", "status": "Accepted",
                "implementation": "implemented", "supersedes": [], "superseded_by": None,
                "evidence": ["scripts/check_knowledge.py"]}
        name = "docs/architecture/adr/0001-example.md"
        self.write(name, f"# Decision\n```adr\n{json.dumps(meta)}\n```\nOriginal rationale.\n")
        sync.knowledge.record(self.root, "Reviewed and accepted the fixture ADR.")
        self.commit()
        self.write(name, (self.root / name).read_text(encoding="utf-8").replace("Original", "Rewritten"))
        value = sync.knowledge.baseline(self.root)
        value["files"] = sync.knowledge.snapshot(self.root, True)
        value["adrs"] = sync.knowledge.read_adrs(self.root, value["files"])
        self.write_json(sync.knowledge.BASELINE, value)
        self.assertIn("PASS", sync.knowledge.check(self.root))
        with self.assertRaisesRegex(sync.knowledge.Invalid, "frozen body_sha256"):
            sync.check(self.root)


if __name__ == "__main__":
    unittest.main()
