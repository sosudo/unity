"""Check proposals across staged project changes, completed records and interruptions."""

import asyncio
import json
import os
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_stage12_reuse as checks
import test_stage13_study as study
from unity import candidate_review as review, measure, publish
from unity.core import contract


class StudyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.case = case = study.StudyTests()
        case.enterContext = self.enterContext
        case.setUp()
        case.spec.update(comparison="reuse", conditions=["fresh", "reuse"], trials=1,
                         rosters={"fresh": "C.yaml", "reuse": "D.yaml"})
        self.kernel = {"T": checks._node("T", "H"), "H": checks._node("H")}
        self.tree = case.git("write-tree")
        self.target = "SecretTask"
        self.inputs = [self.kernel, "T"]

    def inspect(self):
        return review._check_dependencies(self.kernel, "T")

    def history(self):
        return measure.report(self.case.root, "prove")["invocations"]

    def proposal(self, fresh):
        return contract.active_study().check(review._proof_dependencies, self.target, self.inputs, fresh)

    def test_full_checks_govern_a_changed_tree_and_a_continuation(self):
        plan = self.case.prepare("reuse")
        with self.case.run_case():
            with contract.study_revision(self.case.initial, self.tree):
                self.assertEqual(self.inspect(), [])
            self.case.source.write_text("theorem goal : True := trivial\n")
            self.case.git("add", "Goal.lean")
            staged = self.case.git("write-tree")
            with contract.study_revision(self.case.initial, staged):
                self.assertEqual(self.inspect(), [])
            self.case.git("commit", "-qm", "Proof")
        with self.case.run_case(continue_=True):
            with contract.study_revision(self.case.git("rev-parse", "HEAD"), staged):
                self.assertEqual(self.inspect(), [])
                self.kernel["H"]["module"] = "Another"
                self.assertEqual(self.inspect(), [])
                self.kernel["H"]["sorried"] = True
                self.assertTrue(self.inspect())
        first, second = self.history()
        rows = [r for run in (first, second) for r in run["reuse_study"]["events"]]
        self.assertEqual([r["decision"] for r in rows], ["cold", "reuse", "reuse", "invalidate", "invalidate"])
        self.assertEqual([r["matches"] for r in rows], [None, True, True, True, False])
        self.assertEqual([r["cross_revision"] for r in rows], [None, True, True, False, False])
        self.assertEqual([r["cross_invocation"] for r in rows], [None, False, True, False, False])
        self.assertEqual(rows[1]["tree"], staged)
        self.assertEqual(rows[2]["producer"][0], first["invocation_id"])
        self.assertTrue(all(r["projection_matches"] for r in rows))
        self.assertEqual(second["reuse"]["counts"]["_proof_dependencies"], {"fresh": 3, "reused": 0})
        self.assertNotIn("Private", json.dumps(rows))
        record = publish.capture(self.case.root, "prove", plan=plan, reference=self.case.reference)
        summary = record["reuse_study"]
        self.assertEqual((summary["matched_reuse"], summary["unnecessary_invalidations"]), (2, 1))
        self.assertEqual(summary["cross_invocation"], 1)
        self.assertEqual(summary["timing"]["fresh_ns"]["observed_ns"], sum(r["fresh_ns"] for r in rows))
        self.assertEqual(summary["timing"]["estimated_gross_savings_ns"]["observed_ns"],
                         sum(r["fresh_ns"] for r in rows[1:3]))

    def test_control_arm_never_proposes_or_recovers_reuse(self):
        self.case.prepare("fresh")
        for continued in (False, True):
            with self.case.run_case(continue_=continued), contract.study_revision(self.case.initial, self.tree):
                self.assertEqual(self.inspect(), [])
                self.assertEqual(self.inspect(), [])
        rows = [e for r in self.history() for e in r["reuse_study"]["events"]]
        self.assertEqual([r["decision"] for r in rows], ["fresh"] * 4)
        self.assertTrue(all(r["matches"] is None and r["projection_matches"] for r in rows))

    def test_formal_trials_recheck_axioms_and_definition_values_after_continuation(self):
        fixture = checks.CheckTests()
        fixture.enterContext = self.enterContext
        fixture.setUp()
        case = self.case
        theorem = case.ref["items"][0]
        for command in ("solve", "formalize", "autoformalize"):
            with self.subTest(command=command):
                extra = (dict(id="p", kind="protected", module="Goal", name="helper")
                         if command == "formalize" else dict(id="e", kind="expert"))
                case.spec.update(command=command)
                case.ref.update(command=command, items=[theorem, extra], selection={})
                case.destination = case.base / command
                case.prepare("reuse")
                with case.run_case(), contract.study_revision(case.initial, self.tree):
                    self.assertTrue(fixture.check()["passed"])
                with case.run_case(continue_=True), contract.study_revision(case.initial, self.tree):
                    with patch.dict(fixture.row, axioms=["sorryAx"]):
                        self.assertFalse(fixture.check()["passed"])
                    with patch.dict(fixture.row, meanings={"K": ["value", 3]}):
                        self.assertFalse(fixture.check()["passed"])
                    self.assertTrue(fixture.check(final=True)["passed"])
                invocation = measure.report(case.root, command)["invocations"][-1]
                same, changed = invocation["reuse_study"]["events"]
                self.assertTrue(same["cross_invocation"] and same["matches"])
                self.assertEqual(changed["decision"], "invalidate")
                self.assertFalse(changed["fresh_passed"])

    def test_a_hash_collision_cannot_approve_an_unsafe_dependency(self):
        self.case.prepare("reuse")
        with self.case.run_case(), contract.study_revision(self.case.initial, self.tree):
            with patch.object(contract.validation, "_digest", return_value="0"*64):
                self.assertEqual(self.inspect(), [])
                self.kernel["H"]["sorried"] = True
                self.assertTrue(self.inspect())
        result = self.history()[0]["reuse_study"]["events"][-1]
        self.assertEqual(result["decision"], "reuse")
        self.assertFalse(result["matches"])
        self.assertFalse(result["fresh_passed"])

    def test_return_to_an_earlier_input_finds_the_matching_producer(self):
        self.case.prepare("reuse")
        with self.case.run_case(), contract.study_revision(self.case.initial, self.tree):
            self.inspect()
            with patch.dict(self.kernel["H"], module="Temporary"):
                self.inspect()
        with self.case.run_case(continue_=True), contract.study_revision(self.case.initial, self.tree):
            self.inspect()
        first, second = self.history()
        old, change = first["reuse_study"]["events"]
        restored, = second["reuse_study"]["events"]
        self.assertEqual((change["decision"], restored["decision"]), ("invalidate", "reuse"))
        self.assertTrue(restored["matches"] and restored["cross_invocation"])
        self.assertEqual(restored["producer"][3], old["inputs_sha256"])
        self.assertNotEqual(restored["producer"][3], change["inputs_sha256"])

    def test_inconsistent_comparison_or_missing_producer_invalidates_the_record(self):
        self.case.prepare("reuse")
        with self.case.run_case(), contract.study_revision(self.case.initial, self.tree):
            self.inspect()
            self.inspect()
        row, = self.history()
        for key, value in (("producer", None), ("decision", "invalidate"), ("cross_invocation", True),
                           ("cross_revision", True), ("fresh_ns", -1), ("matches", False)):
            with self.subTest(key=key):
                altered = deepcopy(row["reuse_study"])
                altered["events"][1][key] = value
                self.assertFalse(contract.ReuseStudy.valid(row, study.seal(altered)))

    def test_each_hit_is_measured_even_if_the_fresh_result_changes_or_raises(self):
        self.case.prepare("reuse")
        fresh = Mock(side_effect=[(True, ()), (True, ()), (True, ("different",)),
                                  (False, ("bad",)), RuntimeError("private error")])
        with self.case.run_case(), contract.study_revision(self.case.initial, self.tree):
            for value in ((), (), ("different",), ("bad",)):
                self.assertEqual(self.proposal(fresh), value)
            with self.assertRaisesRegex(RuntimeError, "private error"):
                self.proposal(fresh)
        self.assertEqual(fresh.call_count, 5)
        record = self.history()[0]["reuse_study"]
        self.assertNotIn("private error", json.dumps(record))
        self.assertNotIn(self.target, json.dumps(record))
        self.assertNotIn("different", json.dumps(record))
        self.assertEqual([r["matches"] for r in record["events"]], [None, True, False, False, None])
        self.assertEqual([r["fresh_passed"] for r in record["events"]], [True, True, True, False, None])
        self.assertEqual([r["projection_matches"] for r in record["events"]], [True, True, False, False, None])

    def test_unknown_inputs_and_unverified_producers_cannot_supply_results(self):
        self.case.prepare("reuse")
        with self.case.run_case():
            self.inspect()
            for bad in ("", "0"*39, None, "z"*40):
                with contract.study_revision(bad, self.tree):
                    self.inspect()
            with contract.study_revision(self.case.initial, self.tree):
                with patch.dict(self.kernel["H"], module=""):
                    self.inspect()
                with patch.dict(self.kernel["H"], sorried=True):
                    self.assertTrue(self.inspect())
                with patch.object(review, "_dependency_inputs", return_value=[{"T": self.kernel["T"]}, "T"]):
                    self.assertEqual(self.inspect(), [])
        with self.case.run_case(continue_=True), contract.study_revision(self.case.initial, self.tree):
            self.inspect()
        a, b = (r["reuse_study"]["events"] for r in self.history())
        self.assertEqual([r["decision"] for r in a], ["unknown"] * 6 + ["cold", "cold"])
        self.assertFalse(a[-1]["projection_matches"])
        self.assertEqual(b[0]["decision"], "cold")

    def test_cancellation_keeps_only_complete_successes(self):
        self.case.prepare("reuse")
        with self.assertRaises(asyncio.CancelledError), self.case.run_case(), contract.study_revision(
                self.case.initial, self.tree):
            with measure.call(SimpleNamespace(name="a", backend="codex", model="example")):
                self.inspect()
                self.proposal(Mock(side_effect=asyncio.CancelledError()))
        with self.case.run_case(continue_=True), contract.study_revision(self.case.initial, self.tree):
            self.inspect()
            self.proposal(lambda: (True, ()))
        prior, current = self.history()
        self.assertEqual(prior["outcome"], "cancelled")
        self.assertIsNone(prior["reuse_study"]["events"][1]["fresh_passed"])
        self.assertEqual([e["decision"] for e in current["reuse_study"]["events"]], ["reuse", "cold"])

    def test_unfinished_invocation_cannot_supply_a_result(self):
        self.case.prepare("reuse")
        with self.case.run_case(), contract.study_revision(self.case.initial, self.tree):
            path = measure._run.get().path
            self.inspect()
        path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
        with self.case.run_case(continue_=True), contract.study_revision(self.case.initial, self.tree):
            self.inspect()
        a, b = self.history()
        self.assertEqual(a["outcome"], "unfinished")
        self.assertIsNone(a["reuse_study"])
        self.assertEqual(b["reuse_study"]["events"][0]["decision"], "cold")

    def test_changed_receipt_is_missing_in_the_report_and_on_continuation(self):
        self.case.prepare("reuse")
        with self.case.run_case(), contract.study_revision(self.case.initial, self.tree):
            path = measure._run.get().path
            self.inspect()
        lines = path.read_bytes().splitlines(keepends=True)
        end = json.loads(lines[-1])
        end["reuse_study"]["events"][0]["result_sha256"] = "0"*64
        path.write_bytes(b"".join(lines[:-1]) + json.dumps(end).encode() + b"\n")
        with self.case.run_case(continue_=True), contract.study_revision(self.case.initial, self.tree):
            self.inspect()
        a, b = self.history()
        self.assertIsNone(a["reuse_study"])
        self.assertEqual(b["reuse_study"]["events"][0]["decision"], "cold")

    def test_receipts_bind_the_command_plan_project_implementation_and_invocation(self):
        self.case.prepare("reuse")
        with self.case.run_case(), contract.study_revision(self.case.initial, self.tree):
            self.inspect()
        row, = self.history()
        saved = row["reuse_study"]
        self.assertTrue(contract.ReuseStudy.valid(row, saved))
        for key in ("run_id", "command", "trial", "unity", "selection", "study_project_sha256", "invocation_id"):
            with self.subTest(key=key):
                self.assertFalse(contract.ReuseStudy.valid(dict(row, **{key: "foreign"}), saved))
        for key in ("inputs_sha256", "task_sha256", "check", "fresh_passed", "tree", "projection_matches"):
            with self.subTest(key=key):
                altered = deepcopy(saved)
                del altered["events"][0][key]
                self.assertFalse(contract.ReuseStudy.valid(row, study.seal(altered)))

    def test_threads_get_current_revisions_and_one_result_for_each_check(self):
        async def invoke():
            return await asyncio.gather(*(asyncio.to_thread(self.inspect) for _ in range(10)))
        self.case.prepare("reuse")
        with self.case.run_case(), contract.study_revision(self.case.initial, self.tree):
            self.inspect()
            self.assertEqual(asyncio.run(invoke()), [[]] * 10)
        rows = self.history()[0]["reuse_study"]["events"]
        self.assertEqual([r["decision"] for r in rows], ["cold"] + ["reuse"] * 10)
        self.assertTrue(all(r["tree"] == self.tree for r in rows))

    def test_ordinary_runs_do_not_change_their_continuation_behavior(self):
        for continued in (False, True):
            with self.case.run_case(continue_=continued), contract.study_revision(self.case.initial, self.tree):
                self.inspect()
                self.inspect()
        for run in self.history():
            self.assertNotIn("reuse_study", run)
            self.assertEqual(run["reuse"]["counts"]["_proof_dependencies"], {"fresh": 1, "reused": 1})


TOOLS = Path.home() / ".elan/toolchains/leanprover--lean4---v4.28.0/bin"


@unittest.skipUnless((TOOLS / "lake").is_file(), "Requires local Lean 4.28.0")
class InstalledRevisionTests(unittest.TestCase):
    def test_inspect_real_changes_and_a_new_axiom_after_continuation(self):
        """Check the full Lean graph of each staged candidate. Use only local imports."""
        from unity.prove import prove_contract

        case = study.StudyTests()
        case.enterContext = self.enterContext
        case.setUp()
        self.enterContext(patch.dict(os.environ, PATH=str(TOOLS) + os.pathsep + os.environ["PATH"]))
        (case.root / "lakefile.toml").write_text('name = "Example"\n[[lean_lib]]\nname = "Goal"\n')
        case.git("add", "lakefile.toml")
        case.git("commit", "-qm", "Local library")
        case.initial = case.ref["revision"] = case.git("rev-parse", "HEAD")
        case.spec.update(comparison="reuse", conditions=["fresh", "reuse"], trials=1,
                         rosters={"fresh": "C.yaml", "reuse": "D.yaml"})
        case.prepare("reuse")

        def inspect(helper, unused):
            case.source.write_text(f"{helper}\ntheorem goal : True := helper\ndef unrelated := {unused}\n")
            case.git("add", "Goal.lean")
            kernel, _ = prove_contract.inspect(case.root)
            target, = [key for key, row in kernel.items() if row["name"] == "goal"]
            with contract.study_revision(case.git("rev-parse", "HEAD"), case.git("write-tree")):
                return review._check_dependencies(kernel, target)

        helper = "theorem helper : True := trivial"
        with case.run_case():
            self.assertEqual(inspect(helper, 1), [])
            case.git("commit", "-qm", "Initial proof")
        with case.run_case(continue_=True):
            self.assertEqual(inspect(helper, 2), [])
            self.assertEqual(inspect("axiom helper : True", 2),
                             [dict(name="helper", kind="axiom", sorried=False)])
        runs = measure.report(case.root, "prove")["invocations"]
        first, repeat, changed = [e for r in runs for e in r["reuse_study"]["events"]]
        self.assertEqual((first["decision"], repeat["decision"], changed["decision"]),
                         ("cold", "reuse", "invalidate"))
        self.assertTrue(repeat["cross_invocation"] and repeat["cross_revision"] and repeat["matches"])
        self.assertTrue(all(r["projection_matches"] for r in (first, repeat, changed)))
        self.assertFalse(changed["fresh_passed"])
