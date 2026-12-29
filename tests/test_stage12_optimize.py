"""Check Optimize task identity and optional project limits with local Git copies."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_optimize_scoring as scoring
from test_optimize_integration import OptimizeFixture, forum
from unity.optimize import optimize_metrics as metrics, optimize_verification as verify


def seal(record, **fields):
    """Set a new digest after a change to a test record."""
    return verify._seal({**{k: v for k, v in record.items() if k != "sha256"}, **fields})


class MeasurementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.case = case = scoring.ScoringTests()
        case.addCleanup = self.addCleanup
        case.setUp()
        self.path = case.root / ".unity/metrics/length.md"
        self.original = self.path.read_text()
        self.identity = case.baseline["identity"]
        self.wrong = {"first": metrics.record_measurement(case.metric, subject="second", raw_value=1,
            source_identity=self.identity, method=case.method, evidence={"reason": "a different task"})}
        self.options = dict(subjects=["first"], evaluator=case.evaluate, run_checked=case.checked)

    async def test_cache_requires_the_requested_task(self):
        case = self.case
        options = dict(metric=case.metric, scope=case.scope, original_methods={"first": case.method}, **self.options)
        cached = await verify.score_source(case.root, **options)
        cached["measurements"] = self.wrong
        fresh = await verify.score_source(case.root, cache=cached, **options)
        self.assertFalse(fresh["reused_exact_snapshot"])
        self.assertEqual(fresh["measurements"]["first"]["subject"], "first")
        self.assertEqual(len(case.evaluations), 2)

    async def test_initial_and_retained_baselines_require_the_requested_task(self):
        case = self.case
        with self.assertRaises(ValueError):
            verify.capture_baseline(case.root, metric=case.metric, scope=case.scope, measurements=self.wrong)
        case.baseline = seal(case.baseline, measurements=self.wrong)
        with self.assertRaisesRegex(ValueError, "baseline measurements"):
            await verify.complete_baseline_scored(case.baseline, case.root, **self.options)
        with self.assertRaisesRegex(ValueError, "original measurements"):
            await case.check_candidate(case.candidate())
        self.assertFalse(case.evaluations)

    def test_comparison_checks_both_task_names(self):
        case = self.case
        good, bad = case.baseline, seal(case.baseline, measurements=self.wrong)
        for before, after, error in ((good, bad, "stale_current_measurement"),
                                     (bad, good, "invalid_baseline_measurement")):
            comparisons, issues = verify._comparisons(before, after["measurements"], case.metric, self.identity)
            self.assertFalse(comparisons)
            self.assertEqual(issues, [{"kind": error, "subject": "first"}])

    def test_limits_are_optional_and_preserve_each_builtin(self):
        for name in ("length", "modularity", "completion"):
            path = self.path.with_name(name + ".md")
            text = (Path(metrics.__file__).parent / "defaults/metrics" / path.name).read_text()
            path.write_text(text)
            old = metrics.load_metric(self.case.root, name)
            self.assertNotIn("secondary_limits", old)
            path.write_text(text + '\n## Secondary limits\n{"imports": 0}\n')
            new = metrics.load_metric(self.case.root, name)
            self.assertEqual(new["secondary_limits"], {"imports": 0})
            self.assertNotEqual(new["sha256"], old["sha256"])
            for field in ("builtin", "units", "direction", "helpers"):
                self.assertEqual(new[field], old[field])
            path.write_text(text)
            self.assertEqual(metrics.load_metric(self.case.root, name), old)
        self.path.write_text('# length\n## Prompt\nOther task\n## Secondary limits\n{"imports": 0}')
        self.assertIsNone(metrics.load_metric(self.case.root, "length")["builtin"])

    def test_invalid_limits_do_not_disable_a_check(self):
        for body in ("", "[]", "null", '{"source_bytes":-1}', '{"imports":1.0}', '{"imports":false}',
                     '{"declarations":"1"}', '{"other":1}', '{"imports":1,"imports":2}',
                     '{}\n## Secondary limits\n{}'):
            self.path.write_text(self.original + "\n## Secondary limits\n" + body)
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, "Secondary limits"):
                metrics.load_metric(self.case.root, "length")

    async def prepare(self, **limits):
        """Record the initial project. Change only the proof in the candidate."""
        case = self.case
        self.path.write_text(self.original + "\n## Secondary limits\n" + json.dumps(limits))
        case.metric = metrics.load_metric(case.root, "length")
        baseline = verify.capture_baseline(case.root, metric=case.metric, scope=case.scope)
        case.baseline = await verify.complete_baseline_scored(baseline, case.root, **self.options)
        candidate = case.candidate()
        (candidate / ".unity/metrics/length.md").write_bytes(self.path.read_bytes())
        return candidate

    async def test_unselected_helpers_and_old_and_new_imports(self):
        case = self.case
        for name, data in {"Old": "import Example\n", "New": "", "Consumer": "import Old New\n",
                           "Top": "import Consumer\n", "Unrelated": "", "lakefile": "def skip := 1\n"}.items():
            (case.root / (name + ".lean")).write_text(data)
        case.git(case.root, "add", ".")
        case.git(case.root, "commit", "-qm", "dependents")
        tree = await self.prepare(source_bytes=0, declarations=0, imports=0)
        (tree / "Old.lean").write_text("")
        (tree / "New.lean").write_text("public import Example\n")
        (tree / "Helper.lean").write_bytes(
            'import New Top\r\n/- def ignore := 0 -/\r\nprivate def δ := "import X"\r\n'.encode())
        snapshot = await case.check_candidate(tree)
        self.assertTrue(snapshot["comparisons"]["first"]["improved"])
        self.assertTrue(snapshot["build"]["passed"])
        self.assertFalse(snapshot["passed"])
        self.assertEqual({i["measure"] for i in snapshot["issues"]}, {"source_bytes", "declarations", "imports"})
        report = snapshot["secondary"]
        total = sum(p.stat().st_size for p in tree.glob("*.lean") if p.name != "lakefile.lean")
        self.assertEqual(report["after"], {"source_bytes": total, "declarations": 2, "imports": 6})
        self.assertEqual(report["downstream_modules"], ["Consumer", "Helper", "New", "Old", "Top"])
        self.assertNotIn("Unrelated.lean", report["downstream_files"])

    async def test_accepted_source_for_candidate_and_original_for_final(self):
        case = self.case
        tree = await self.prepare(declarations=1)
        (case.root / "Accepted.lean").write_text("def accepted := 1\n")
        case.git(case.root, "add", ".")
        case.git(case.root, "commit", "-qm", "earlier accepted work")
        (tree / "Accepted.lean").write_text("def accepted := 1\ndef extra := 1\n")
        result = await case.check_candidate(tree, before_cache=case.baseline)
        self.assertTrue(result["passed"], result["issues"])
        self.assertEqual(result["secondary"]["growth"]["declarations"], 1)
        final = await verify.verify_final_scored(tree, baseline=case.baseline, metric=case.metric,
            scope=case.scope, evaluator=case.evaluate, run_checked=case.checked)
        self.assertFalse(final["passed"])
        self.assertEqual(final["secondary"]["growth"]["declarations"], 2)
        self.assertEqual(final["issues"], [{"kind": "secondary_limit_exceeded",
                                           "measure": "declarations", "growth": 2, "limit": 1}])

    async def test_limits_cannot_replace_primary_improvement_or_build(self):
        case = self.case
        tree = await self.prepare(declarations=0)
        (tree / "Example.lean").write_bytes((case.root / "Example.lean").read_bytes())
        case.build_failure = True
        result = await case.check_candidate(tree)
        self.assertTrue(result["secondary"]["passed"])
        self.assertFalse(result["passed"])
        self.assertEqual({i["kind"] for i in result["issues"]}, {"required_build_failed", "no_improvement_found"})

    async def test_remeasure_cached_sources_and_reject_a_stale_baseline(self):
        case = self.case
        tree = await self.prepare(declarations=0)
        (tree / "More.lean").write_text("def more := 1\n")
        first = await case.check_candidate(tree)
        before = first["comparison"]
        before["secondary_source"] = first["secondary_source"]
        second = await case.check_candidate(tree, before_cache=before, after_cache=first)
        self.assertTrue(second["comparison"]["reused_exact_snapshot"])
        self.assertFalse(second["passed"])
        self.assertEqual(second["secondary"]["growth"]["declarations"], 1)
        stale = seal(case.baseline, secondary_source=first["secondary_source"])
        with self.assertRaisesRegex(ValueError, "stale secondary measurement"):
            await verify.verify_final_scored(tree, baseline=stale, metric=case.metric,
                scope=case.scope, evaluator=case.evaluate, run_checked=case.checked)

    async def test_unlimited_metric_keeps_the_original_checks(self):
        tree = self.case.candidate()
        (tree / "Helper.lean").write_text("def privateHelper := 1\n")
        with patch.object(verify, "_secondary_source", side_effect=AssertionError, create=True):
            result = await self.case.check_candidate(tree)
        self.assertTrue(result["passed"], result["issues"])
        for record in (self.case.baseline, result["comparison"], result):
            self.assertNotIn("secondary", record)
            self.assertNotIn("secondary_source", record)


class IntegrationTests(OptimizeFixture, unittest.IsolatedAsyncioTestCase):
    def write(self, name, text, root=None):
        if name == ".unity/metrics/length.md":
            text += '\n## Secondary limits\n{"declarations":0}\n'
        super().write(name, text, root)

    async def test_check_the_integrated_source_before_publication(self):
        candidate = self.submit()
        await self.controller.check_submissions()
        forum.configure(self.paths.forum, self.root, "optimizing", "Primary")
        selected = forum.select_candidate("Primary", candidate["candidate_id"], "Choose the shorter proof")
        selected = self.controller.state()["candidates"][selected["candidate_id"]]
        apply = self.controller._apply_patch

        def add_helper(task, diff):
            tree = apply(task, diff)
            self.write("Helper.lean", "def extra := 1\n", tree)
            return tree

        with patch.object(self.controller, "_apply_patch", side_effect=add_helper):
            self.assertFalse(await self.controller.integrate_selected(selected))
        row = self.controller.state()["candidates"][candidate["candidate_id"]]
        self.assertEqual(row["status"], "rejected")
        self.assertEqual(row["verification"]["issues"][0]["kind"], "secondary_limit_exceeded")
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.head)

    async def test_primary_review_keeps_the_limit_evidence(self):
        await self.select_and_merge(self.submit())
        with patch.object(self.controller, "dispatch_phase", side_effect=self.review_turns()):
            self.assertTrue(await self.controller.review())
        state = self.controller.state()
        review = state["review"]
        report = verify.completion_report(state)
        self.assertEqual(report["status"], "accepted")
        self.assertEqual(report["project_changes"]["secondary"], review["snapshot"]["secondary"])
        review["snapshot"].pop("secondary")
        review["snapshot"] = seal(review["snapshot"])
        review["verdict"]["snapshot_sha256"] = review["snapshot"]["sha256"]
        with self.assertRaisesRegex(ValueError, "secondary limits"):
            verify.completion_report(state)
