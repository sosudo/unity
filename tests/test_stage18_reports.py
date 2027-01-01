"""Compare proposed decisions with fresh results. Keep the original trial outcome."""

import json
import os
import unittest
from copy import deepcopy
from unittest.mock import patch

import test_stage13_study as study
from unity import candidate_review, measure, publish
from unity.core import contract


def event(decision="reuse", **fields):
    """Use fixed times to separate measured work from potential savings."""
    return dict(decision=decision, fresh_passed=True, matches=True, projection_matches=True,
                cross_revision=False, cross_invocation=False, fresh_ns=100, lookup_ns=3,
                comparison_ns=7, private="secret-event") | fields


def invocation(*events):
    return dict(reuse_study=dict(schema=1, events=list(events)))


class DecisionTests(unittest.TestCase):
    def test_each_proposal_uses_its_own_result(self):
        report = publish._reuse_study([
            invocation(event(), event(matches=False), event(matches=False, fresh_passed=False)),
            invocation(event(cross_revision=True, cross_invocation=True, matches=None, fresh_passed=None),
                       event("invalidate", cross_revision=True), event("invalidate", matches=False),
                       event("invalidate", matches=False, fresh_passed=False), event("invalidate", matches=None)),
        ])
        self.assertEqual(report["events"], 8)
        self.assertEqual((report["cross_revision"], report["cross_invocation"]), (2, 1))
        self.assertEqual((report["matched_reuse"], report["changed_successes"]), (1, 1))
        self.assertEqual((report["disagreements"], report["false_acceptances"]), (2, 1))
        self.assertEqual((report["unnecessary_invalidations"], report["unavailable"]), (1, 2))
        for key in ("false_acceptance", "unnecessary_invalidation"):
            self.assertEqual(report["rates"][key], dict(numerator=1, denominator=3, rate=1/3))
        self.assertEqual(report["timing"]["estimated_gross_savings_ns"]["total_ns"], 100)
        self.assertNotIn("secret-event", json.dumps(report))

    def test_scope_and_projection_are_independent_of_the_historical_comparison(self):
        prior = event(cross_revision=None, cross_invocation=None)
        del prior["projection_matches"]
        report = publish._reuse_study([invocation(
            prior, event(projection_matches=False), event(cross_invocation=True),
            event("invalidate", matches=False, cross_revision=True, projection_matches=False))])
        self.assertEqual((report["unknown_revision"], report["unknown_invocation"]), (1, 1))
        self.assertEqual((report["projection_disagreements"], report["projection_unavailable"]), (2, 1))
        self.assertEqual((report["matched_reuse"], report["disagreements"]), (3, 0))
        self.assertEqual(report["timing"]["estimated_gross_savings_ns"]["total_ns"], 100)

    def test_fresh_cold_and_unknown_do_not_supply_a_comparison_or_savings(self):
        report = publish._reuse_study([invocation(event("fresh"), event("cold"), event("unknown"))])
        self.assertEqual(report["decisions"], dict(fresh=1, cold=1, unknown=1, reuse=0, invalidate=0))
        for rate in report["rates"].values():
            self.assertEqual(rate, dict(numerator=0, denominator=0, rate=None))
        self.assertEqual(report["timing"]["estimated_gross_savings_ns"]["observed"], 0)
        self.assertEqual(report["timing"]["fresh_ns"]["total_ns"], 300)
        self.assertEqual(report["timing"]["lookup_ns"]["total_ns"], 9)
        self.assertEqual(report["timing"]["comparison_ns"]["total_ns"], 21)

    def test_missing_and_invalid_records_cannot_supply_evidence_or_time(self):
        report = publish._reuse_study([
            {}, dict(reuse_study=None), dict(reuse_study=dict(schema=True, events=[])),
            invocation(event(fresh_ns=0), event(fresh_ns=None, comparison_ns=True, lookup_ns=-1),
                       event(matches=1, fresh_passed=False), event(matches=True, fresh_passed=False), None),
        ])
        self.assertEqual((report["invocations"], report["missing_invocations"]), (4, 3))
        self.assertEqual((report["compared_reuse"], report["unavailable"]), (2, 2))
        self.assertEqual(report["decisions"]["unknown"], 1)
        self.assertEqual(report["timing"]["estimated_gross_savings_ns"],
                         dict(observed=1, missing=1, observed_ns=0, total_ns=None))
        for key in ("fresh_ns", "lookup_ns", "comparison_ns"):
            self.assertEqual(report["timing"][key]["missing"], 2)
            self.assertIsNone(report["timing"][key]["total_ns"])


class StudyTests(unittest.TestCase):
    def setUp(self):
        self.case = study.StudyTests()
        self.case.enterContext = self.enterContext
        self.case.setUp()
        self.case.spec.update(comparison="reuse", conditions=["fresh", "reuse"],
                              rosters={"fresh": "C.yaml", "reuse": "D.yaml"})
        self.plan = self.case.prepare("reuse")

    def capture(self, repeat, *rows, label="reuse"):
        slot = self.plan["order"].index(["lib", "goal", repeat, label]) + 1
        os.environ["UNITY_TRIAL"] = str(self.case.destination / f"trial-{slot:05}.json")
        for index in range(len(rows)):
            with self.case.run_case(continue_=bool(index)):
                pass
        report = measure.report(self.case.root, "prove")
        for saved, change in zip(report["invocations"], rows, strict=True):
            saved.pop("reuse_study", None)
            saved.update(change)
        with patch.object(measure, "report", return_value=report):
            return publish.capture(self.case.root, "prove", plan=self.plan)

    def test_capture_and_analysis_pool_events_and_preserve_original_fields(self):
        first = self.capture(1, invocation(event(matches=False, fresh_passed=False)),
                             invocation(event("invalidate", cross_invocation=True)))
        second = self.capture(2, invocation(event(), event(), event()))
        forced = self.capture(1, invocation(event("fresh", matches=None)), label="fresh")
        self.assertNotIn("secret-event", json.dumps(first))
        self.assertEqual(first["reuse_study"]["invocations"], 2)
        self.assertEqual(first["reuse"].get("reused", 0), 0)
        rows = [first, second, forced]
        report = publish.analyze(self.plan, rows)
        summary = report["summary"]["reuse"]["analysis"]["reuse_study"]
        self.assertEqual((summary["events"], summary["invocations"], summary["cross_invocation"]), (5, 3, 1))
        self.assertEqual(summary["rates"]["false_acceptance"], dict(numerator=1, denominator=4, rate=0.25))
        self.assertEqual(summary["timing"]["estimated_gross_savings_ns"]["total_ns"], 300)
        self.assertEqual(summary["timing"]["fresh_ns"]["total_ns"], 500)
        fresh = report["summary"]["fresh"]["analysis"]["reuse_study"]
        self.assertEqual(fresh["missing_trials"], 1)
        self.assertIsNone(fresh["timing"]["fresh_ns"]["total_ns"])
        self.assertEqual(fresh["timing"]["fresh_ns"]["observed_ns"], 100)
        legacy = deepcopy(rows)
        for row in legacy:
            del row["reuse_study"]
        old = publish.analyze(self.plan, [study.seal(row) for row in legacy])
        for key in ("fresh", "reuse"):
            del report["summary"][key]["analysis"]["reuse_study"]
        self.assertEqual(report["summary"], old["summary"])
        self.assertEqual(report["contrasts"], old["contrasts"])

    def test_project_revision_and_continuation_keep_fresh_checks_in_the_report(self):
        kernel = {"goal": dict(name="goal", module="Goal", kind="theorem", sorried=False, deps=[])}
        with self.case.run_case(), contract.study_revision(self.case.initial, self.case.git("write-tree")):
            self.assertEqual(candidate_review._check_dependencies(kernel, "goal"), [])
        self.case.source.write_text("theorem goal : True := by trivial\n")
        self.case.git("commit", "-qam", "Complete the proof")
        with self.case.run_case(continue_=True), contract.study_revision(
                self.case.git("rev-parse", "HEAD"), self.case.git("write-tree")):
            self.assertEqual(candidate_review._check_dependencies(kernel, "goal"), [])
            kernel["goal"]["module"] = "Other"
            self.assertEqual(candidate_review._check_dependencies(kernel, "goal"), [])
        row = publish.capture(self.case.root, "prove", plan=self.plan)
        self.assertEqual((row["reuse"]["fresh"], row["reuse"]["reused"]), (3, 0))
        report = row["reuse_study"]
        self.assertEqual(report["decisions"], dict(cold=1, fresh=0, reuse=1, invalidate=1, unknown=0))
        self.assertEqual((report["cross_revision"], report["cross_invocation"]), (1, 1))
        self.assertEqual((report["matched_reuse"], report["unnecessary_invalidations"]), (1, 1))
        self.assertEqual(report["timing"]["estimated_gross_savings_ns"]["observed"], 1)
        self.assertNotIn("Other", json.dumps(report))

    def test_legacy_rows_remain_readable_and_interrupted_rows_are_missing(self):
        first = self.capture(1, {})
        self.assertNotIn("reuse_study", first)
        before = publish.analyze(self.plan, [first])
        self.assertNotIn("reuse_study", before["summary"]["reuse"]["analysis"])
        second = self.capture(2, dict(reuse_study=None))
        self.assertEqual(second["reuse_study"]["missing_invocations"], 1)
        after = publish.analyze(self.plan, [first, second])
        self.assertEqual(after["summary"]["reuse"]["analysis"]["reuse_study"]["missing_invocations"], 2)
        self.assertEqual(after["summary"]["fresh"]["analysis"]["reuse_study"]["missing_trials"], 2)

    def test_damaged_measurement_cannot_supply_a_rate_or_change_a_decision(self):
        row = self.capture(1, invocation(event()))
        damaged = deepcopy(row)
        damaged["reuse_study"]["false_acceptances"] = -1
        report = publish.analyze(self.plan, [study.seal(damaged)])
        summary = report["summary"]["reuse"]
        self.assertEqual(summary["confirmed"], publish.compare(self.plan, [row])["summary"]["reuse"]["confirmed"])
        self.assertEqual(summary["analysis"]["reuse_study"]["missing_invocations"], 1)
        self.assertIsNone(summary["analysis"]["reuse_study"]["rates"]["false_acceptance"]["rate"])

    def test_impossible_coverage_cannot_supply_a_comparison(self):
        row = self.capture(1, invocation(event()))
        for key in ("cross_revision", "cross_invocation", "projection_unavailable", "timing"):
            with self.subTest(key=key):
                damaged = deepcopy(row)
                if key == "timing":
                    damaged["reuse_study"][key]["estimated_gross_savings_ns"]["observed"] = 2
                else:
                    damaged["reuse_study"][key] = 2
                report = publish.analyze(self.plan, [study.seal(damaged)])
                counts = report["summary"]["reuse"]["analysis"]["reuse_study"]
                self.assertEqual(counts["missing_invocations"], 1)
                self.assertIsNone(counts["timing"]["estimated_gross_savings_ns"]["total_ns"])
