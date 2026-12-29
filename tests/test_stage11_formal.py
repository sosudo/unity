"""Test Formalize source positions and verifier changes. Use local Git and Lean only."""

import asyncio
import copy
import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_formalize_delta_native as native
from tests import test_formalize_project as fixture
from unity import formalize
from unity.formalize import (
    formalize_contract as contract, formalize_delta as delta, formalize_project as project,
    formalize_representation as reviews, formalize_state as state_api,
)


class FormalizeRefresh(unittest.TestCase):
    environment = fixture.ExistingProjectTests.environment

    def setUp(self):
        fixture.ExistingProjectTests.setUp(self)
        self.layout.update(default_modules={"Main.lean": "Main"}, unknown_default_targets=[])
        self.enterContext(patch.object(project, "_headers", side_effect=lambda root, files: {p: [] for p in files}))
        self.path = self.root / "Main.lean"
        self.paths = SimpleNamespace(project_root=self.root, unity=self.root / ".unity",
                                     forum=self.root / ".unity" / "forum")
        self.receipt = fixture.inventory({"target": fixture.record("target", hole=True)},
                                         sorries=["target"], used=["sorryAx"])
        self.receipt["source_ranges"] = {"target": self.location(1, self.path.read_text().rstrip())}

    @staticmethod
    def location(line, text):
        return {"line": line, "column": text.index("theorem") + len("theorem "),
                "end_line": line, "end_column": len(text)}

    def capture(self, names=("target",)):
        original = project.capture_baseline(self.root, ", ".join(names), project_scope="changes")
        bound = project.bind_scope(original, {"existing_targets": list(names), "chunks": [
            {"lean_decl": name, "lean_file": "Main.lean"} for name in names]}, root=self.root)
        return original, bound

    def prior_run(self, *, legacy=False):
        with patch.object(contract, "policy_hash", return_value="b" * 64):
            original, bound = self.capture()
            if legacy:
                original.pop("inspector_policy_sha256")
                original = project._seal(original)
                bound.pop("inspector_policy_sha256")
                bound["origin_sha256"] = original["sha256"]
                receipt = bound["original_contexts"]["Main"]
                receipt["inspection"].pop("source_ranges")
                bound["original_contexts"]["Main"] = project._seal(receipt)
                bound = project._seal(bound)
        self.path.write_text("theorem target : True := by trivial\n")
        fixture.git(self.root, "commit", "-qam", "finish proof")
        state = state_api._default_state()
        state.update(phase="complete", run_id="run", project_baseline=original)
        state["formalization"].update(
            status="accepted", main_sha=fixture.git(self.root, "rev-parse", "HEAD"),
            accepted_verdict_id="old", pending_verdict_id="pending",
            review_snapshot={"policy_sha256": "b" * 64, "snapshot_id": "snapshot"},
            contract=contract._seal_contract({"version": 3, "project_baseline": bound, "inspection_policy": 2,
                "representation_review_policy": 1, "targets": {"target": {"fingerprint": "target-id"}},
                "bindings": {"task": [{"declaration": "target", "file": "Main.lean"}]}}))
        state["formal_tasks"]["task"] = {
            "task_id": "task", "status": "complete", "representation": {"status": "adopted"},
            "faithfulness": {"status": "approved", "verdict_id": "old"}}
        state["critic_verdicts"] = [{"verdict_id": "old"}]
        state["representation_reviews"]["prior"] = {"status": "approved"}
        return state

    def test_verifier_refresh_reads_original_git_revision_and_preserves_live_work(self):
        prior = self.prior_run(legacy=True)
        before = copy.deepcopy(prior)
        self.assertFalse(contract._baseline_matches(prior, prior["formalization"]["contract"]))
        source = self.path.read_bytes()
        seen = []

        def inspect(root, *args, **options):
            seen.append((root / "Main.lean").read_text())
            return self.receipt

        with patch.object(contract, "inspect_environment", side_effect=inspect):
            new, bound = formalize._regenerate_baseline(self.root, prior, formalize._saved_checks(prior))
        self.assertEqual(seen, ["theorem target : True := by sorry\n"])
        self.assertEqual(new["head"], self.head)
        self.assertNotEqual(new["head"], prior["formalization"]["main_sha"])
        self.assertEqual(self.path.read_bytes(), source)
        self.assertEqual(before, prior)
        self.assertTrue(contract._baseline_matches({"project_baseline": new}, bound))
        self.assertEqual(bound["project_baseline"]["original_contexts"]["Main"]["inspector_policy_sha256"],
                         contract.policy_hash())
        project.require_pinned_inputs(self.root, bound["project_baseline"])

    def test_same_verifier_keeps_the_existing_baseline_and_reviews(self):
        original, bound = self.capture()
        current = {"project_baseline": original, "formalization": {"contract": {"project_baseline": bound}}}
        self.assertIs(formalize._saved_checks(current), contract)

    def test_damaged_seal_or_changed_config_stops_before_build(self):
        prior = self.prior_run()
        broken = copy.deepcopy(prior)
        broken["formalization"]["contract"]["project_baseline"]["original_contexts"]["Main"]["head"] = "d" * 40
        with patch.object(contract, "build_sources") as build:
            with self.assertRaisesRegex(ValueError, "damaged"):
                formalize._regenerate_baseline(self.root, broken, formalize._saved_checks(broken))
            (self.root / "lean-toolchain").write_text("changed\n")
            with self.assertRaisesRegex(ValueError, "configuration changed"):
                formalize._regenerate_baseline(self.root, prior, formalize._saved_checks(prior))
            build.assert_not_called()

    def test_conflicting_inspection_cannot_replace_historical_evidence(self):
        prior = self.prior_run()
        saved = copy.deepcopy(prior)
        self.receipt["source_ranges"]["target"]["column"] += 1
        with self.assertRaisesRegex(ValueError, "declaration evidence changed"):
            formalize._regenerate_baseline(self.root, prior, formalize._saved_checks(prior))
        self.assertEqual(saved, prior)

    def test_refresh_archives_evidence_and_requires_new_statement_and_critic_reviews(self):
        with state_api.transaction(self.paths.forum) as state:
            state.update(self.prior_run())
        prior = state_api.load_state(self.paths.forum)
        new, bound = formalize._regenerate_baseline(self.root, prior, formalize._saved_checks(prior))
        formalize._save_refresh(self.paths, prior, new, bound)
        saved = state_api.load_state(self.paths.forum)
        self.assertEqual(json.loads((self.paths.forum / saved["events"][-1]["previous"]).read_text()), prior)
        self.assertEqual(saved["phase"], "formalizing")
        self.assertEqual(saved["formal_tasks"]["task"]["status"], "complete")
        self.assertEqual(saved["formal_tasks"]["task"]["faithfulness"]["status"], "unreviewed")
        self.assertEqual(reviews.current_representation_review(saved, "task")["status"], "pending")
        self.assertEqual(saved["representation_reviews"]["prior"], {"status": "approved"})
        self.assertEqual(saved["critic_verdicts"], prior["critic_verdicts"])
        for field in ("review_snapshot", "accepted_verdict_id", "pending_verdict_id"):
            self.assertIsNone(saved["formalization"][field])
        self.assertIs(formalize._saved_checks(saved), contract)
        with self.assertRaisesRegex(ValueError, "changed during"):
            formalize._save_refresh(self.paths, prior, new, bound)

    def test_wrong_and_ambiguous_modules_cannot_bind_the_target(self):
        original, _ = self.capture()
        plan = {"existing_targets": ["target"], "chunks": [
            {"lean_decl": "target", "lean_file": path} for path in ("Other.lean", "Main.lean")]}
        with self.assertRaisesRegex(ValueError, "ambiguous original module"):
            project.bind_scope(original, plan, root=self.root)
        with self.assertRaisesRegex(ValueError, "escaped"):
            project.bind_scope(original, {**plan, "chunks": plan["chunks"][:1]}, root=self.root)

    def test_continue_checks_completed_tasks_before_any_new_dispatch(self):
        source = {"kind": "supplied_sources", "sha256": "a" * 64, "candidate_id": "source-" + "a" * 64,
                  "source_refs": [{"ref_id": "one", "path": "paper.md", "sha256": "a" * 64}]}
        with state_api.transaction(self.paths.forum) as state:
            state.update(self.prior_run(), input_source=source, pipeline="formalize",
                         problem_sha256=hashlib.sha256(b"scope").hexdigest())
        prior = state_api.load_state(self.paths.forum)
        commands = formalize._command_core
        for name in ("recover_sources", "command_roster", "finish_source_run"):
            self.enterContext(patch.object(commands, name))
        self.enterContext(patch.object(commands, "source_input", return_value=source))
        self.enterContext(patch.object(formalize, "scope_bytes", return_value=b"scope"))
        self.enterContext(patch.object(formalize, "_save_incomplete_report"))
        self.enterContext(patch.object(formalize, "_prepare_formalize_environment"))
        run = self.enterContext(patch.object(commands, "run_source_phases"))
        check = self.enterContext(patch.object(contract, "check_formal_contract"))
        check.return_value = {"passed": False, "issues": ["target changed"]}
        with self.assertRaisesRegex(formalize.click.ClickException, "target changed"):
            asyncio.run(formalize._run_formalize(self.paths, True, None))
        run.assert_not_called()
        self.assertEqual(check.call_args.kwargs["completed"], {"task"})
        self.assertEqual(state_api.load_state(self.paths.forum), prior)
        check.side_effect = lambda root, bound, tasks, **kw: {"passed": True, "proposed_contract": bound}
        asyncio.run(formalize._run_formalize(self.paths, True, None))
        run.assert_awaited_once()
        resumed = state_api.load_state(self.paths.forum)
        self.assertEqual(resumed["phase"], "formalizing")
        self.assertEqual(resumed["project_baseline"]["head"], self.head)
        self.assertEqual(resumed["formalization"]["main_sha"], prior["formalization"]["main_sha"])

    def test_invalid_position_cannot_grant_permission_to_change_a_neighbor(self):
        self.receipt["source_ranges"]["target"]["line"] = 20
        _, bound = self.capture()
        self.path.write_text("theorem target : True := by trivial\n")
        with self.assertRaisesRegex(ValueError, "Invalid original declaration location"):
            delta.require_source_edits(self.root, bound, allowed_new_paths={"Main.lean"})


class FormalizeRangeNative(unittest.TestCase):
    """Use the same installed compiler and temporary Git fixture as the delta checks."""

    setUpClass = classmethod(native.InstalledLeanDeltaTests.setUpClass.__func__)
    setUp = native.InstalledLeanDeltaTests.setUp
    write = native.InstalledLeanDeltaTests.write
    command = native.InstalledLeanDeltaTests.command
    recommit_fixture = native.InstalledLeanDeltaTests.recommit_fixture
    baseline = native.InstalledLeanDeltaTests.baseline

    def test_same_short_name_in_one_module_and_two_namespaces(self):
        source = self.base + ("namespace Left\n  theorem same : True := by sorry\nend Left\n"
                             "namespace Right\n  theorem same : True := by sorry\nend Right\n")
        path = "Fixture/Base.lean"
        self.write(path, source)
        self.recommit_fixture()
        outputs = [{"declaration": "Right.same", "file": path}]
        baseline = self.baseline(existing=["Right.same"], outputs=outputs)
        ranges = baseline["original_contexts"]["Fixture.Base"]["inspection"]["source_ranges"]
        self.assertNotEqual(ranges["Right.same"]["line"], ranges["Left.same"]["line"])
        self.write(path, source.replace("Right\n  theorem same : True := by sorry",
                                        "Right\n  theorem same : True := by trivial"))
        project.require_pinned_inputs(self.root, baseline)
        self.write(path, source.replace("Left\n  theorem same : True := by sorry",
                                        "Left\n  theorem same : True := by trivial"))
        with self.assertRaisesRegex(ValueError, "protected existing source command"):
            project.require_pinned_inputs(self.root, baseline)

    def test_native_regeneration_keeps_the_original_proof_hole_in_the_baseline(self):
        with patch.object(contract, "policy_hash", return_value="c" * 64):
            original = project.capture_baseline(self.root, "selectedHole", project_scope="changes")
            bound = project.bind_scope(original, {"existing_targets": ["selectedHole"], "chunks": [
                {"lean_decl": "selectedHole", "lean_file": "Fixture/Base.lean"}]}, root=self.root)
        self.write("Fixture/Base.lean", self.base.replace("n = n := by sorry", "n = n := by rfl"))
        self.recommit_fixture()
        prior = {"project_baseline": original, "formalization": {"contract": contract._seal_contract(
            {"version": 3, "project_baseline": bound, "inspection_policy": 2})}}
        baseline, updated = formalize._regenerate_baseline(self.root, prior, formalize._saved_checks(prior))
        self.assertEqual(baseline["head"], original["head"])
        self.assertEqual(updated["project_baseline"]["project_sorries"], ["selectedHole"])
        project.require_pinned_inputs(self.root, updated["project_baseline"])
