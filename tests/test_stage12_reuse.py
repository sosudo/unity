"""Check the scope, inputs and results of deterministic verification."""

import asyncio
import json
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from unity import candidate_review as review, measure
from unity.core import contract


def _node(name, *deps):
    return dict(name=name, module="Private", kind="theorem", sorried=False, deps=list(deps))


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / ".unity").mkdir()
        self.kernel = {"T": _node("T", "H"), "H": _node("H", "D"), "D": _node("D")}
        self.row = dict(name="T", target_kind="theorem", module="Private", level_params=[],
                        type=["const", "Yes"], meanings={"K": ["value", 2]},
                        proof_dependencies=["H"], axioms=["propext"])
        self.task = dict(lean_decl="T", lean_file="Private.lean", task_id="first")
        self.expected = contract.digest(contract._semantic_record(self.row))
        self.hooks = SimpleNamespace(
            AXIOMS={"propext"}, module_for_file=lambda *args: "Private",
            inspect_environment=Mock(return_value=dict(targets={"T": self.row}, external_declarations={},
                                     project_used_axioms=[], project_axioms=[], project_sorries=[])),
            _external_records=lambda *args, **kwargs: {}, _seal_contract=lambda value: value)

    def check(self, final=False):
        source = dict(targets={"T": {"fingerprint": self.expected}}, environment={}, obligation_ids=["first"],
                      bindings={"first": [dict(file="Private.lean", declaration="T")]}, spec={"prerequisites": []})
        return contract._check_incremental_contract(
            self.hooks, SimpleNamespace(JobCancelled=KeyboardInterrupt), self.root, source, [self.task],
            project=False, completed=set(), proposed_outputs=None, task_id="first", stage="complete",
            final=final, layout={"modules": {}}, environment={}, timings=None)

    def test_new_inspections_preserve_the_full_result_and_check_axioms_again(self):
        original = self.check()
        self.assertTrue(original["passed"])
        with measure.record("solve", self.root, {}):
            self.assertEqual(self.check(), original)
            self.assertEqual(self.check(), original)
            self.row.update(proof_dependencies=["Another"], axioms=[])
            result = self.check()
            self.assertEqual(result["proposed_contract"]["targets"]["T"]["verification_dependencies"], ["Another"])
            self.row["axioms"].append("sorryAx")
            self.assertEqual(self.check()["blockers"][0]["code"], "target_forbidden_axioms")
            self.row["axioms"].clear()
            with patch.object(contract.active_reuse(), "check", side_effect=AssertionError):
                self.assertTrue(self.check(final=True)["passed"])
                self.row["type"].append("sorryAx")
                self.assertFalse(self.check(final=True)["passed"])
        self.assertEqual(self.hooks.inspect_environment.call_count, 7)
        invocation = measure.report(self.root, "solve")["invocations"][0]
        record = invocation["reuse"]
        self.assertEqual(record["counts"]["_declaration_meaning"], {"fresh": 1, "reused": 3})
        self.assertTrue(record["comparisons"][0]["matches"])
        self.assertNotIn("Private", json.dumps(record))

    def test_modified_declarations_miss_and_repeated_failures_are_fresh(self):
        with measure.record("formalize", self.root, {}):
            self.assertTrue(self.check()["passed"])
            for field, value in (("meanings", {"K": ["value", 3]}), ("type", ["const", "Other"]),
                                 ("level_params", ["u"]), ("module", "Moved"),
                                 ("target_kind", "axiom"), ("type", ["const", "sorryAx"])):
                with self.subTest(field=field), patch.dict(self.row, {field: value}):
                    for _ in range(2):
                        self.assertFalse(self.check()["passed"])
            self.expected = "0" * 64
            self.assertFalse(self.check()["passed"])
            self.assertFalse(contract.active_reuse().comparisons()["comparisons"])

    def test_unknown_or_incomplete_records_bypass_reuse(self):
        cache = Mock()
        for field in list(self.row):
            row = self.row.copy()
            del row[field]
            contract._check_meaning(self.task, row, 2, self.expected, cache)
        contract._check_meaning(self.task, self.row, 2, None, cache)
        cache.check.assert_not_called()
        with patch.object(measure, "_implementation", return_value={"files_sha256": None}):
            with measure.record("autoformalize", self.root, {}):
                self.assertIsNone(contract.active_reuse())
                self.assertTrue(self.check()["passed"])

    def test_version_and_owner_are_part_of_the_inputs(self):
        cache = contract.Reuse()
        for version, owner in [(1, "first"), (2, "first"), (2, "second"), (1, "first")]:
            task = dict(self.task, task_id=owner)
            self.assertEqual(contract._check_meaning(task, self.row, version, self.expected, cache),
                             (self.expected, False))
        self.assertEqual(cache.comparisons()["counts"]["_declaration_meaning"], dict(fresh=3, reused=1))

    def test_proof_dependencies_follow_only_current_reachable_nodes(self):
        with measure.record("prove", self.root, {}):
            def inspect():
                return review._check_dependencies(self.kernel, "T")
            self.assertEqual(inspect(), [])
            self.kernel["Extra"] = _node("Extra")
            self.assertEqual(inspect(), [])
            self.kernel["D"]["module"] = "Different"
            self.assertEqual(inspect(), [])
            self.kernel["H"]["deps"] = ["Extra"]
            self.assertEqual(inspect(), [])
            self.kernel["Extra"]["sorried"] = True
            self.assertEqual(inspect(), [dict(name="Extra", kind="theorem", sorried=True)])
            self.assertTrue(inspect())
            self.kernel["Extra"].update(sorried=False, kind="axiom")
            self.assertEqual(inspect()[0]["kind"], "axiom")
            del self.kernel["Extra"]
            self.assertEqual(inspect()[0]["kind"], "missing")
        record = measure.report(self.root, "prove")["invocations"][0]["reuse"]
        self.assertEqual(record["counts"]["_proof_dependencies"], dict(fresh=6, reused=1))
        self.assertTrue(record["comparisons"][0]["matches"])

    def test_no_reuse_after_continuation_or_outside_the_run(self):
        for resume in (False, True):
            with measure.record("prove", self.root, {"continue_": resume}):
                self.assertEqual(review._check_dependencies(self.kernel, "T"), [])
            self.assertIsNone(contract.active_reuse())
        runs = measure.report(self.root, "prove")["invocations"]
        self.assertEqual(len(runs), 2)
        self.assertEqual([r["reuse"]["counts"]["_proof_dependencies"]["fresh"] for r in runs], [1, 1])

    def test_replay_reports_disagreement_and_errors_without_saving_inputs(self):
        for result, expected in [((False, "different"), False), (ValueError("secret"), None)]:
            cache = contract.Reuse()
            checker = Mock(side_effect=[(True, "good"), result])
            checker.__name__ = "example"
            for _ in range(2):
                self.assertEqual(cache.check(checker, ["secret"]), "good")
            report = cache.comparisons()
            self.assertIs(report["comparisons"][0]["matches"], expected)
            self.assertNotIn("secret", json.dumps(report))
            self.assertEqual(checker.call_count, 2)

    def test_full_cache_still_runs_the_check_and_never_uses_a_digest_for_equality(self):
        cache = contract.Reuse()
        cache._remaining = 4
        def checker(data):
            return True, str(data[0])
        with patch.object(contract.hashlib, "sha256", side_effect=AssertionError):
            for number in (1, 2, 2, 1):
                self.assertEqual(cache.check(checker, [number]), str(number))
        self.assertEqual(cache.comparisons()["counts"]["checker"], dict(fresh=3, reused=1))

    def test_worker_threads_use_the_same_invocation_only(self):
        async def exercise():
            await asyncio.gather(*(asyncio.to_thread(review._check_dependencies, self.kernel, "T")
                                   for _ in range(12)))
        with measure.record("prove", self.root, {}):
            review._check_dependencies(self.kernel, "T")
            asyncio.run(exercise())
        record = measure.report(self.root, "prove")["invocations"][0]["reuse"]
        self.assertEqual(record["comparisons"][0]["reused"], 12)

    def test_installed_lean_checks_the_reuse_proof_and_rejects_a_missing_guard(self):
        versions = sorted((Path.home() / ".elan/toolchains").glob("leanprover--lean4---v4.*/bin/lean"))
        if not versions:
            self.skipTest("No local Lean 4 compiler")
        source = (Path(__file__).resolve().parents[1] / "docs/Reuse.lean").read_text()
        def compile_lean(text):
            return subprocess.run([versions[-1], "-DwarningAsError=true", "--stdin"], input=text,
                                  text=True, capture_output=True, cwd=self.root, timeout=90)
        proof = compile_lean(source + "\n#print axioms Unity.Reuse.sameDecision\n")
        self.assertEqual(proof.returncode, 0, proof.stdout + proof.stderr)
        self.assertNotIn("sorryAx", proof.stdout)
        changed = source.replace("∧ inputs now task = some key", "∧ True")
        self.assertNotEqual(compile_lean(changed).returncode, 0)
