"""Check the optional Bump comparison. Use local Git commits and installed Lean tools."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from unity import check_bump, measure
from unity.core import validation, workflow


class BumpFixture:
    def migration(self, before, after, *, old="4.28.0", new="4.34.1"):
        """Save a simulated review for a migration between two real commits."""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.unity = self.root / ".unity"
        self.unity.mkdir()
        run = "bump-123456abcdef"
        self.target = self.unity / "bump" / run / "target"

        def git(root, *args):
            return subprocess.check_output(
                ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Unity", "-c", "user.email=test@localhost", *args],
                cwd=root, text=True, stderr=subprocess.DEVNULL,
            ).strip()

        def commit(root, source, version):
            (root / "lean-toolchain").write_text("leanprover/lean4:v" + version + "\n")
            (root / "Fixture.lean").write_text(source)
            git(root, "add", "lean-toolchain", "Fixture.lean")
            git(root, "commit", "-qm", version)
            return git(root, "rev-parse", "HEAD")

        git(self.root, "init", "-q")
        original = commit(self.root, before, old)
        with measure.record("bump", self.root, {"version": new}):
            git(self.root, "worktree", "add", "-q", "--detach", str(self.target), original)
            final = commit(self.target, after, new)
            unity = self.target / ".unity"
            owner = dict(run_id=run, source_root=str(self.root), project_root=str(self.root),
                         target_path=str(self.target))
            self.state = unity / "forum/bump/bump-workflow.json"
            candidates = {
                "first": dict(status="rejected", task_id="repair", feedback={"reason": "type mismatch"}),
                "second": dict(status="merged", task_id="repair", merged_sha=final, files=["Fixture.lean"]),
            }
            snapshot = dict(snapshot_id="snapshot", sha256="b" * 64)
            changes = dict(base_sha=original, main_sha=final, candidates=candidates,
                           scope={"selected_modules": {"Fixture": "Fixture.lean"}})
            report = dict(status="accepted", phase="complete", pipeline="bump", run_id=run,
                          snapshot_id="snapshot", snapshot_sha256=snapshot["sha256"],
                          project_changes=changes, workflow_changes=[])
            refs = workflow.store_report(self.target, report, "bump")["artifacts"]
            for path, record in (
                (self.unity / "state.json", dict(command="bump", phase="done")),
                (self.unity / "bump/active.json", dict(owner, status="ready")),
                (unity / "bump-origin.json", owner),
                (unity / "bump/migration.json", dict(owner, target_root=str(self.target), original_commit=original)),
                (self.state, dict(run_id=run, base_sha=original, main_sha=final, phase="complete",
                                  review={"snapshot": snapshot}, final_report=refs, candidates=candidates)),
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(record))
        self.request = measure.report(self.root, "bump")
        self.assertEqual(self.request["outcome"], "completed")

    def check(self):
        """Start the checker through the public measurement interface."""
        self.assertFalse(list(self.unity.rglob("preservation-*.json")))
        before = validation.snapshot(self.root, "bump")
        with patch.dict(os.environ, PYTHONPATH=str(Path(measure.__file__).resolve().parents[1])):
            report = measure.report(self.root, "bump", checker=[sys.executable, "-m", "unity.check_bump", "Fixture"])
        result = report["independent"]
        self.assertEqual(result["reason"], "checker_result")
        self.assertEqual(before, validation.snapshot(self.root, "bump"))
        self.assertEqual(report["outcome"], "completed")
        digest = result["scope"].split()[-1]
        path = self.unity / "logs/measure/bump" / report["run_id"] / f"preservation-{digest}.json"
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        detail = json.loads(path.read_bytes())
        self.assertEqual(detail["request_sha256"], result["request_sha256"])
        self.assertEqual(detail["status"], result["status"])
        self.assertEqual(detail["original"]["revision"], report["initial"]["revision"])
        self.assertEqual(detail["target"]["revision"], report["final"]["revision"])
        return detail


class BumpComparisonTests(BumpFixture, unittest.TestCase):
    def test_missing_toolchains_give_unknown_and_keep_merged_patch(self):
        self.migration("def x := 1\n", "def x := 2\n", old="0.0.1", new="0.0.2")
        with patch.dict(os.environ, ELAN_HOME=str(self.root / "no-elan")):
            result = self.check()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(set(result["modules"]["Fixture"]["checks"].values()), {"unknown"})
        example, = result["repairs"]
        self.assertEqual(example["candidate"], "second")
        self.assertEqual(example["parent"], result["original"]["revision"])
        self.assertIn("+def x := 2", example["patch"])
        self.assertNotIn("lean-toolchain", example["patch"])
        self.assertEqual(example["rejections"], {"first": "type mismatch"})

    def test_wrong_revision_and_changed_target_cannot_supply_evidence(self):
        self.migration("def x := 1\n", "def x := 2\n")
        with patch.object(check_bump, "_inspect") as inspect:
            for side in ("initial", "final"):
                request = dict(self.request)
                request[side] = dict(request[side], revision="a" * 40)
                with self.assertRaises(ValueError):
                    check_bump.compare(self.root, request, ["Fixture"])
            (self.target / "Fixture.lean").write_text("def x := 3\n")
            with self.assertRaises(ValueError):
                check_bump.compare(self.root, self.request, ["Fixture"])
            inspect.assert_not_called()

    def test_missing_module_differs_from_missing_inventory(self):
        checked = dict(status="checked", declarations={"old": "A"}, types={}, definitions={}, axioms={})
        removed = check_bump._compare(checked, {"status": "absent"})
        self.assertEqual(removed["removed"], ["old"])
        self.assertEqual(removed["checks"]["declarations"], "fail")
        unavailable = check_bump._compare(checked, {"status": "unknown"})
        self.assertEqual(set(unavailable["checks"].values()), {"unknown"})
        self.assertNotIn("removed", unavailable)


class InstalledPreservationTests(BumpFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan"))
        if not all((home / f"toolchains/leanprover--lean4---v{v}/bin/lean").is_file()
                   for v in ("4.28.0", "4.34.1")):
            raise unittest.SkipTest("requires installed Lean 4.28.0 and 4.34.1")

    def test_failed_original_compilation_keeps_target_evidence(self):
        self.migration("def x : Nat := True.intro\n", "def x : Nat := 2\n")
        detail = self.check()
        self.assertEqual(detail["status"], "unknown", detail)
        self.assertEqual(detail["original"]["modules"]["Fixture"]["status"], "unknown")
        self.assertIn("x", detail["target"]["modules"]["Fixture"]["definitions"])
        self.assertEqual(set(detail["modules"]["Fixture"]["checks"].values()), {"unknown"})

    def test_proof_edit_preserves_checked_fields_across_versions(self):
        self.migration("theorem demo : True := True.intro\n", "theorem demo : True := by trivial\n")
        detail = self.check()
        self.assertEqual(detail["status"], "pass", detail)
        self.assertEqual(detail["modules"]["Fixture"]["checks"],
                         dict.fromkeys(("declarations", "types", "definitions", "axioms"), "pass"))

    def test_compiling_change_can_lose_a_declaration_and_change_type_value_and_trust(self):
        common = "axiom ax : True\ntheorem helper : True := ax\n"
        self.migration(common + "def old := 0\ndef x := 1\ntheorem demo : True := trivial\ntheorem t : True := trivial\n",
                       common + "def x := 2\ntheorem demo : True := helper\ntheorem t : 1 = 1 := rfl\n")
        detail = self.check()
        self.assertEqual(detail["status"], "fail", detail)
        module = detail["modules"]["Fixture"]
        self.assertEqual(module["removed"], ["old"])
        self.assertIn("x", module["changed"]["definitions"])
        self.assertIn("t", module["changed"]["types"])
        self.assertIn("demo", module["changed"]["axioms"])
        self.assertEqual(detail["target"]["modules"]["Fixture"]["axioms"]["demo"]["names"], ["ax"])
        self.assertEqual(set(module["checks"].values()), {"fail"})
