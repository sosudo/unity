"""Check repeated study comparisons with local fixtures. Do not start a provider."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_bump_preservation as migration
import test_publication as publication
import test_stage13_benchmark as checks
import test_stage13_study as study
from unity import benchmark, publish
from unity.core import trial, validation


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        """Use the same initial commit and learning state for all test observations."""
        self.case = study.StudyTests()
        self.case.enterContext = self.enterContext
        self.case.setUp()

    def test_paired_prove_conditions_use_the_same_tasks_and_repetitions(self):
        """Keep a missing trial, a failed check and a human edit separate."""
        case = self.case
        labels = list("ABCDE")
        case.spec.update(conditions=labels, rosters={k: k + ".yaml" for k in labels})
        for label in labels:
            worker = dict(case.roster["agents"][0])
            if label == "A":
                worker["names"] = ["a"]
            study.save(case.base / (label + ".yaml"), dict(agents=[worker]))
        case.ref["items"] = case.ref["items"][:1]
        plan = case.prepare()
        original = case.root
        records = []
        for n, (_, _, repetition, label) in enumerate(plan["order"], 1):
            if (label, repetition) == ("A", 2):
                continue
            os.environ["UNITY_TRIAL"] = str(case.destination / f"trial-{n:05}.json")
            case.root = case.base / str(n)
            shutil.copytree(original, case.root)
            case.unity, case.source = case.root / ".unity", case.root / "Goal.lean"
            shutil.copyfile(case.base / (label + ".yaml"), case.unity / "agents.yaml")
            case.complete()
            status = "fail" if (label, repetition) == ("C", 1) else "pass"
            checked = dict(status=status, items=[dict(id="t", kind="theorem", status=status)])
            edits = int((label, repetition) == ("E", 2))
            with patch.object(validation, "validate", return_value=checked):
                row = publish.capture(case.root, "prove", plan=plan, reference=case.reference, human_edits=edits)
            self.assertEqual(row["outcome"], "completed")
            self.assertEqual(row["position"], n)
            records.append(row)
        report = publish.compare(plan, records)
        self.assertEqual(report, publish.compare(plan, reversed(records)))
        self.assertEqual(report["missing"], [("lib", "goal", 2, "A")])
        self.assertEqual([report["summary"][k]["confirmed"] for k in labels], [1, 2, 1, 2, 1])
        self.assertIsNone(report["summary"]["A"]["cost_per_theorem_usd"])
        self.assertEqual(float(report["summary"]["C"]["cost_per_theorem_usd"]), 2)
        self.assertEqual([a["reasons"] for a in report["alerts"]], [["independent_disagreement"]])
        pairs = {p["left"] + p["right"]: p for p in report["contrasts"]}
        self.assertEqual(len(pairs), 10)
        self.assertEqual(pairs["AB"]["confirmed"]["pairs"], 1)
        self.assertEqual(pairs["CD"]["confirmed"]["mean"], 0.5)
        self.assertEqual(pairs["DE"]["confirmed"]["mean"], -0.5)
        self.assertTrue(all(p["basis"] == "equal_calls" for p in pairs.values()))
        self.assertTrue(all(p["confirmed"]["interval_95"] is None for p in pairs.values()))
        expanded = publish.analyze(plan, reversed(records))
        self.assertEqual(expanded["summary"]["A"]["analysis"]["independent"], {"pass": 1, "missing": 1})
        for row in expanded["summary"].values():
            del row["analysis"]
        for pair in expanded["contrasts"]:
            del pair["analysis"]
        self.assertEqual(expanded, report)

    def test_optimize_pairs_are_separate_by_temperature_and_trial(self):
        """Use raw observations. A warm failure must not remove the cold observation."""
        case = self.case
        case.spec.update(command="optimize", trials=1)
        case.spec["tasks"].append(dict(case.spec["tasks"][0], task="untimed"))
        case.spec["tasks"][0]["timing"] = dict(pairs=2, program=[sys.executable])
        case.ref = dict(command="optimize", revision=case.initial, selection={},
                        items=[dict(checks.PROTECTED, module="Goal"), checks.SCORE])
        plan = case.prepare()
        records = []
        for n, (_, name, _, label) in enumerate(plan["order"], 1):
            os.environ["UNITY_TRIAL"] = str(case.destination / f"trial-{n:05}.json")
            with case.run_case():
                pass
            row = publish.capture(case.root, "optimize", plan=plan, reference=case.reference)
            if name == "untimed":
                records.append(row)
                continue
            samples = [dict(initial=dict(cold=8, warm=3), final=dict(cold=4 if label == "C" else 6, warm=1)),
                       dict(initial=dict(cold=8, warm=3), final=dict(cold=8, warm=None))]
            timing = dict(plan["tasks"][0]["timing"], samples=samples)
            records.append(study.seal(row, timing=timing))
        report = publish.analyze(plan, records)
        stats = report["summary"]["C"]["analysis"]["timing"]
        self.assertEqual(stats["cold"]["paired_seconds"], [-4, 0])
        self.assertEqual(stats["warm"], dict(planned=2, missing=1, paired_seconds=[-2]))
        effects = report["contrasts"][0]["analysis"]["measurements"]
        self.assertEqual(effects["cold_delta_seconds"]["mean"], 1)
        self.assertEqual(effects["warm_delta_seconds"]["pairs"], 1)
        self.assertEqual(report["contrasts"][0]["analysis"]["missing"]["warm_delta_seconds"], 0)
        self.assertEqual(report["summary"]["D"]["analysis"]["measurements"]["cold_delta_seconds"]["missing"], 0)
        self.assertEqual(publish.analyze(plan, [])["summary"]["D"]["analysis"]["timing"]["cold"]["missing"], 2)
        with self.assertRaises(ValueError):
            timed = next(r for r in records if r["timing"])
            publish.analyze(plan, [study.seal(timed, timing=dict(timing, samples=samples[:1]))])

    def test_bump_comparison_keeps_the_requested_migration_and_downstream_check(self):
        """Reject a different target version and a result from another reference."""
        case = self.case
        case.spec.update(command="bump", trials=1)
        case.ref = dict(command="bump", revision=case.initial, selection={"version": "4.34.1"},
                        items=[dict(id="module", kind="module", module="Goal"),
                               dict(id="consumer", kind="downstream")])
        plan = case.prepare()
        with self.assertRaises(trial.TrialError), case.run_case(version="4.28.0"):
            self.fail("The wrong migration started")
        records = []
        for n, _ in enumerate(plan["order"], 1):
            os.environ["UNITY_TRIAL"] = str(case.destination / f"trial-{n:05}.json")
            with case.run_case():
                pass
            row = publish.capture(case.root, "bump", plan=plan, reference=case.reference, human_edits=0)
            self.assertEqual(row["independent"]["status"], "unknown")
            records.append(row)
        report = publish.compare(plan, records)
        self.assertTrue(all(row["confirmed"] == 0 for row in report["summary"].values()))
        with self.assertRaises(ValueError):
            publish.compare(plan, [records[0], study.seal(records[1], reference_sha256="0" * 64)])


class AnalysisTests(unittest.TestCase):
    def test_call_dollar_and_mixed_team_estimates_remain_separate(self):
        """Keep the same allocation groups as the original comparison."""
        records = []
        for n in (1, 2, 3):
            for label in "CD":
                row = publication._record(label, trial=n, usage={"input_tokens": n if label == "D" else 0})
                settings = row["controls"]["settings"]
                if n > 1:
                    settings["worker_call_limit"] = 5
                if n == 3:
                    settings["roster"].append({"model": "second"})
                records.append(publication._seal(row))
        report = publish.analyze(publication._plan("CD", trials=3), records)
        means = {(p["basis"], p["mixed_team"]): p["analysis"]["measurements"]["input_tokens"]["mean"]
                 for p in report["contrasts"]}
        self.assertEqual(means, {("equal_dollars", False): 1, ("equal_calls", False): 2, ("equal_calls", True): 3})

    def test_resumption_uses_observed_peaks_and_keeps_failures_separate(self):
        """Preserve the difference between attempts, worker calls and invocations."""
        def invocation(total, controller, outcome):
            memory = dict(coverage="sampled", samples=2, peak_rss_bytes=total,
                          controller_peak_rss_bytes=controller, descendants_peak_rss_bytes=total-controller)
            return dict(outcome=outcome, resources=dict(process_memory=memory, build_seconds=2,
                        operation_counts={"build": 1}, peak_memory_bytes=9999, retained_work=1))

        a = publication._record("C", invocations=[invocation(100, 90, "interrupted"), invocation(150, 40, "completed")],
                                provider_calls={"success": 1}, provider_attempts={"timeout": 1, "success": 1},
                                failed_calls=0, failed_attempts=1, usage={"input_tokens": 10})
        b = publication._record("D", invocations=[invocation(180, 60, "completed")],
                                failed_calls=0, failed_attempts=0, usage={"input_tokens": 13})
        result = publish.analyze(publication._plan("CD"), [a, b])
        summary = result["summary"]["C"]["analysis"]
        self.assertEqual(summary["invocation_outcomes"], {"interrupted": 1, "completed": 1})
        self.assertEqual(summary["operation_counts"], {"build": 2})
        self.assertEqual(summary["provider_attempts"], {"timeout": 1, "success": 1})
        effects = result["contrasts"][0]["analysis"]["measurements"]
        for key, delta in dict(peak_rss_bytes=30, controller_peak_rss_bytes=-30, descendants_peak_rss_bytes=10,
                               retained_work=-1, build_seconds=-2, failed_calls=0, failed_attempts=-1,
                               input_tokens=3).items():
            self.assertEqual(effects[key]["mean"], delta, key)

    def test_partial_observations_are_missing_only_for_the_affected_measure(self):
        """Keep measured zeros. Exclude partial times and memory from paired estimates."""
        records = []
        for label in "CD":
            memory = dict(samples=1, coverage="sampled", peak_rss_bytes=20)
            inv = dict(outcome="completed", resources=dict(process_memory=memory))
            if label == "C":
                memory["coverage"] = "partial"
                inv["resources"]["incomplete_operations"] = {"build": 1}
            records.append(publication._record(label, observations=dict(build_seconds=4, recovery_seconds=0),
                invocations=[inv], failed_attempts=0, provider_attempts={"unknown" if label == "C" else "success": 1},
                known_cost_usd="0", status="unknown" if label == "C" else "pass"))
        report = publish.analyze(publication._plan("CD", trials=2), records)
        group = report["summary"]["C"]["analysis"]
        self.assertEqual(group["memory_coverage"], {"partial": 1, "missing": 1})
        self.assertEqual(group["measurements"]["recovery_seconds"], dict(observed=1, missing=1, median=0))
        contrast = report["contrasts"][0]
        self.assertEqual(contrast["excluded"][0]["reasons"], ["missing_trial"])
        self.assertEqual(contrast["analysis"]["matched"], 1)
        for key in ("peak_rss_bytes", "build_seconds", "cost_usd", "failed_attempts", "independent_pass"):
            self.assertEqual(contrast["analysis"]["missing"][key], 1, key)
        self.assertEqual(contrast["analysis"]["measurements"]["recovery_seconds"]["mean"], 0)

    def test_bump_uses_distinct_root_errors_and_the_existing_matching_rules(self):
        """Do not count a repeated diagnostic twice. Keep unequal budgets out of the estimate."""
        plan = dict(publication._plan("XY", trials=2), command="bump")
        rows = []
        for label in "XY":
            for n in (1, 2):
                row = publication._record(label, command="bump", trial=n, root_errors=1 if label == "X" else 3,
                    invocations=[dict(outcome="completed", resources={"root_errors": 100})] * 2)
                row["controls"]["settings"]["bump_inputs"] = "b" * 64
                if n == 2 and label == "Y":
                    row["controls"]["budget_usd"] = "5"
                rows.append(publication._seal(row))
        contrast, = publish.analyze(plan, rows)["contrasts"]
        self.assertEqual(contrast["excluded"][0]["reasons"], ["budget_usd"])
        effect = contrast["analysis"]["measurements"]["root_errors"]
        self.assertEqual((contrast["basis"], effect["pairs"], effect["mean"]), ("equal_dollars", 1, 2))

    def test_retained_rate_uses_checked_candidates_and_equal_repository_weights(self):
        """Check the pooled rate and the separate estimate of the paired difference."""
        tasks = [("a", "x"), ("a", "y"), ("b", "z")]
        rows = []
        for (repo, task), checked, passed, elapsed in zip(tasks, (1, 2, 7), (1, 2, 0), (2, 4, 9)):
            for label in "DE":
                values = dict(retained_checked=checked, retained_passed=passed, retained_unchecked=4,
                              synchronization_seconds=elapsed if label == "E" else 0)
                rows.append(publication._record(label, repo=repo, task=task, observations=values))
        result = publish.analyze(publication._plan("DE", tasks=tasks), rows)
        self.assertEqual(result["summary"]["D"]["analysis"]["retained"]["pass_rate"], 0.3)
        effect = result["contrasts"][0]["analysis"]["measurements"]["synchronization_seconds"]
        self.assertEqual((effect["mean"], effect["interval_95"]), (6, [3, 9]))
        self.assertEqual(result["contrasts"][0]["analysis"]["measurements"]["retained_pass_rate"]["pairs"], 3)

    def test_zero_checks_and_incomplete_history_do_not_supply_rates(self):
        """Keep missing evidence unknown. Reject impossible candidate counts."""
        row = publication._record("A", observations=dict(retained_passed=0, retained_checked=0, retained_pass_rate=1))
        result = publish.analyze(publication._plan(), [row])
        summary = result["summary"]["A"]["analysis"]
        self.assertIsNone(summary["retained"]["pass_rate"])
        self.assertEqual(summary["measurements"]["retained_pass_rate"]["observed"], 0)
        row["observations"].update(retained_passed=1)
        with self.assertRaises(ValueError):
            publish.analyze(publication._plan(), [publication._seal(row)])
        row["observations"].update(retained_checked=1)
        row["controls"]["issues"].append("incomplete_history")
        result = publish.analyze(publication._plan(), [publication._seal(row)])
        self.assertIsNone(result["summary"]["A"]["analysis"]["retained"]["checked"])

    def test_cli_reads_only_the_supplied_records_and_rejects_duplicates(self):
        """Do not execute a checker or write to the study directory."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        paths = [study.save(root / "plan", publication._plan()),
                 study.save(root / "A", publication._record("A")), study.save(root / "B", publication._record("B"))]
        initial = {p: p.read_bytes() for p in paths}
        cmd = [sys.executable, "-m", "unity.publish", "analyze", *paths]
        report = json.loads(subprocess.check_output(cmd))
        self.assertEqual(report["contrasts"][0]["analysis"]["matched"], 1)
        self.assertNotEqual(subprocess.run([*cmd, paths[1]], capture_output=True).returncode, 0)
        self.assertEqual(initial, {p: p.read_bytes() for p in root.iterdir()})


class InstalledMigrationTests(migration.BumpFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """Use the same local toolchains as the migration checks."""
        migration.InstalledPreservationTests.setUpClass()

    def test_later_downstream_evidence_cannot_confirm_the_original_migration(self):
        """Check both Lean revisions. Supply a finding for a different result."""
        self.migration("def value := 1\n", "def value := 1\n")
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        ref = study.save(folder / "reference.json", dict(
            command="bump", revision=self.request["initial"]["revision"], selection=self.request["selection"],
            items=[dict(id="m", kind="module", module="Fixture"), dict(id="d", kind="downstream")]))
        evidence = study.save(folder / "consumer.json", dict(
            reference_sha256=validation._digest(ref.read_bytes()), revision="f" * 40,
            items=[dict(id="d", kind="downstream", reviewer="fixture", reason="Compiled", status="pass")]))
        before = validation.snapshot(self.root, "bump")
        result = benchmark.check(self.root, self.request, ref, evidence)
        self.assertEqual([row["status"] for row in result["items"]], ["pass", "unknown"])
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(validation.snapshot(self.root, "bump"), before)


@unittest.skipUnless(checks.fixture.LEAN, "Requires an installed Lean 4 compiler")
class InstalledEvaluationTests(unittest.TestCase):
    def setUp(self):
        """Use the local example with a checked theorem and a protected definition."""
        self.case = checks.InstalledBenchmarkTests()
        self.case.addCleanup = self.addCleanup
        self.case.setUp()

    def test_compiler_success_cannot_replace_a_required_finding(self):
        """Use the same proof with a negative finding about its meaning or use."""
        case = self.case
        for command, kind in (("solve", "expert"), ("autoformalize", "expert"), ("verify", "correspondence")):
            with self.subTest(command=command):
                target = checks.target("property" if command == "verify" else "theorem")
                item = dict(id="external", kind=kind)
                case.prepare(command, [target, item])
                case.external(dict(item, status="fail", reviewer="fixture", reason="Different assumption"))
                result = case.cli()
                self.assertEqual([row["status"] for row in result["items"]], ["pass", "fail"])
                self.assertEqual(result["status"], "fail")
                self.assertTrue(case.request["final"]["result"]["approved"])

    def test_protected_code_cannot_replace_an_independent_improvement(self):
        """A score equal to the baseline gives no improvement."""
        case = self.case
        case.prepare("optimize", [checks.PROTECTED, checks.SCORE])
        case.external(dict(id="S", kind="score", status="pass", candidate=checks.SCORE["baseline"]))
        result = case.cli()
        self.assertEqual([row["status"] for row in result["items"]], ["pass", "fail"])
        self.assertEqual(result["status"], "fail")

    def test_formalize_preservation_does_not_hide_a_changed_statement(self):
        """The reference requires a different proposition from the compiled theorem."""
        case = self.case
        case.prepare("formalize", [dict(checks.target(), type="True"), checks.PROTECTED])
        result = case.cli()
        self.assertEqual([row["status"] for row in result["items"]], ["fail", "pass"])
        self.assertEqual(result["status"], "fail")

    def test_create_rejects_a_hidden_consumer_that_assumes_its_result(self):
        """The consumer uses the project but introduces an unapproved axiom."""
        case = self.case
        path = case.root.parent / "consumer.lean"
        path.write_text("import Example\naxiom assumed : helper = 5\ntheorem answer : helper = 5 := assumed\n")
        item = dict(id="c", kind="consumer", path=str(path), sha256=validation._digest(path.read_bytes()))
        case.prepare("create", [item], modules=["Example"])
        self.assertEqual(case.cli()["status"], "fail")
