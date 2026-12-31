"""Compare assignment order and verification with the same eligible tasks and inputs."""

import asyncio
import unittest
from itertools import permutations, product
from types import SimpleNamespace
from unittest.mock import patch

import test_stage12_reuse as checks
from unity import candidate_review, measure
from unity.core import contract, schedule


def arm(comparison, condition, *, prepared=True):
    """Set the trial fields only while the controller makes the decision."""
    labels = dict(comparison=comparison, condition=condition)
    if prepared:
        labels["plan_sha256"] = "a" * 64
    return patch.dict(measure._run.get().header, trial=labels)


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.case = checks.CheckTests()
        self.case.enterContext = self.enterContext
        self.case.setUp()
        self.root = self.case.root
        self.tasks = dict(A={}, B={}, C={}, X={"dependencies": ["A"]}, Y={"dependencies": ["X"]})

    def test_fixed_order_ignores_scores_and_wait_times_but_keeps_review_counts(self):
        evidence = {"A": {"root": True, "verified": 8}, "B": {"failed": 5, "seconds": 9}}
        with measure.record("formalize", self.root, {}):
            ordinary = schedule.rank("BAC", self.tasks, evidence=evidence)
            self.assertEqual(list(ordinary), list("ACB"))
            for options in (arm("scheduling", "ranked"), arm("scheduling", "fixed", prepared=False),
                            arm("reuse", "fresh")):
                with options:
                    self.assertEqual(schedule.rank("BAC", self.tasks, evidence=evidence), ordinary)
            with arm("scheduling", "fixed"):
                for _ in range(2):
                    ranked = schedule.rank("BAC", self.tasks, evidence=evidence)
                    self.assertEqual(list(ranked), list("BAC"))
                    self.assertEqual(ranked["A"]["unblocks"], 2)
                    schedule.record(ranked, "B", "worker")
        events = measure.report(self.root, "formalize")["invocations"][0]["scheduling"]
        self.assertEqual([e["reasons"]["fixed_position"] for e in events], [1, 1])

    def test_fixed_order_preserves_load_tiers_and_the_eligible_set(self):
        with measure.record("prove", self.root, {}), arm("scheduling", "fixed"):
            for order in permutations("ABC"):
                for flags in product(range(2), repeat=6):
                    active = [k for k, on in zip(order, flags) if on]
                    tiers = dict(zip(order, flags[3:]))
                    ranked = schedule.rank(order, self.tasks, active=active, tier=tiers)
                    self.assertEqual(list(ranked), sorted(order, key=lambda k: (active.count(k), tiers[k])))
            self.assertEqual(schedule.rank([], self.tasks), {})

    def test_fresh_checks_ignore_and_do_not_fill_the_cache(self):
        calls = []

        def checker(inputs):
            calls.append(inputs)
            return True, len(calls)

        with measure.record("solve", self.root, {}):
            cache = contract.active_reuse()
            self.assertEqual(cache.check(checker, ["A"]), 1)
            with arm("reuse", "fresh"):
                self.assertEqual(cache.check(checker, ["A"]), 2)
                self.assertEqual(cache.check(checker, ["B"]), 3)
            self.assertEqual(cache.check(checker, ["B"]), 4)
            self.assertEqual(cache.comparisons()["counts"]["checker"], dict(fresh=4, reused=0))

    def test_both_arms_run_final_checks_and_reject_changed_declarations(self):
        baseline = self.case.check()
        for name, fresh in (("fresh", 2), ("reuse", 1)):
            for command in ("solve", "formalize", "autoformalize"):
                with self.subTest(name=name, command=command), measure.record(command, self.root, {}), arm("reuse", name):
                    for _ in range(2):
                        self.assertEqual(self.case.check(), baseline)
                    with patch.object(contract.active_reuse(), "check", side_effect=AssertionError):
                        self.assertTrue(self.case.check(final=True)["passed"])
                        with patch.dict(self.case.row, type=["const", "Other"]):
                            self.assertFalse(self.case.check(final=True)["passed"])
                report = measure.report(self.root, command)["invocations"][0]["reuse"]
                self.assertEqual(report["counts"]["_declaration_meaning"], dict(fresh=fresh, reused=2-fresh))
                self.assertEqual(len(report["comparisons"]), 2-fresh)

    def test_prove_checks_follow_the_selected_arm_in_a_worker_thread(self):
        for name, fresh in (("fresh", 3), ("reuse", 2)):
            with measure.record("prove", self.root, {}), arm("reuse", name):
                for _ in range(2):
                    self.assertEqual(asyncio.run(asyncio.to_thread(candidate_review._check_dependencies,
                                                                  self.case.kernel, "T")), [])
                with patch.dict(self.case.kernel["D"], sorried=True):
                    self.assertTrue(candidate_review._check_dependencies(self.case.kernel, "T"))
            report = measure.report(self.root, "prove")["invocations"][0]["reuse"]
            self.assertEqual(report["counts"]["_proof_dependencies"], dict(fresh=fresh, reused=3-fresh))

    def test_local_limits_and_missing_records_do_not_prompt_proof_repairs(self):
        agent = SimpleNamespace(name="worker", backend="test", model="local")
        with measure.record("prove", self.root, {}):
            for outcome in ("allowance", "accounting"):
                with measure.call(agent, {"task_id": outcome}):
                    measure.attempt(agent).finish(outcome)
        with measure.record("prove", self.root, {"continue_": True}):
            for outcome in ("allowance", "accounting"):
                note = schedule.advice("unsolved goals", task_id=outcome, strategies=2, repeats=3)
                self.assertIn(outcome, note)
                for word in ("provider", "proof", "strategy"):
                    self.assertNotIn(word, note)
            self.assertIn("different proof method", schedule.advice("unsolved goals", task_id="other", repeats=3))
