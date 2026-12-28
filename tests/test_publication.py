"""Test the trial record and the comparison of planned trials. Use no model service."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unity import measure, publish
from unity.core.integration import digest


def _seal(row):
    """Set the digest after a deliberate change to a test record."""
    row.pop("sha256", None)
    row["sha256"] = digest(row)
    return row


def _plan(conditions="AB", tasks=(("repo", "goal"),), trials=1):
    return dict(study="local", command="prove", conditions=list(conditions), trials=trials,
                tasks=[dict(repository=repo, task=task) for repo, task in tasks])


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.spec = self.base / "trial.json"
        self.enterContext(patch.dict(os.environ, HOME=str(self.base), UNITY_TRIAL=str(self.spec)))
        self.source = self.base / "original"
        self.source.mkdir()
        (self.source / "lean-toolchain").write_text("leanprover/lean4:v4.28.0\n")
        (self.source / "Goal.lean").write_text("theorem goal : True := by sorry\n")
        self.git(self.source, "init", "-q")
        self.git(self.source, "add", "Goal.lean", "lean-toolchain")
        self.git(self.source, "commit", "-qm", "Original")
        self.script = self.base / "checker.py"
        self.script.write_text("""import json, sys, hashlib, pathlib
data = sys.stdin.buffer.read()
assert json.loads(data)['publication']['checker_sha256']
print(json.dumps(dict(request_sha256=hashlib.sha256(data).hexdigest(),
    status=pathlib.Path('.unity/verdict').read_text(), scope='Simulated reference check')))
""")
        self.checker = [sys.executable, str(self.script)]

    def git(self, root, *args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                                        "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=root, text=True).strip()

    def run_trial(self, condition, verdict="pass", stop=False):
        root = self.base / condition
        shutil.copytree(self.source, root)
        unity = root / ".unity"
        (unity / "forum").mkdir(parents=True)
        names = ["Ada"] if condition == "A" else ["Ada", "Bob", "Cal", "Dan"]
        self.spec.write_text(json.dumps(dict(study="local", repository="repo", task="goal",
                                             trial=1, condition=condition)))
        (unity / "agents.yaml").write_text(json.dumps(dict(agents=[
            dict(names=names, backend="claude_code", budget=4 / len(names), model="example", api_key="secret")])))
        agent = SimpleNamespace(name="Ada", model="example", backend="claude_code")
        with measure.record("prove", root, dict(targets="All")):
            with measure.call(agent):
                for status in ("interrupted", "failed", "success"):
                    attempt = measure.attempt(agent)
                    attempt.sample(cost="0.01", usage=dict(input_tokens=2))
                    attempt.finish(status)
            (root / "Goal.lean").write_text("theorem goal : True := trivial\n")
            self.git(root, "commit", "-qam", "Candidate")
            revision = self.git(root, "rev-parse", "HEAD")
            (unity / "critic.json").write_text(json.dumps(dict(approved=True, verdict="proven", reopen=[])))
            (unity / "forum/prove-state.json").write_text(json.dumps(
                dict(main_sha=revision, declarations={"goal": dict(status="solved")})))
            (unity / "state.json").write_text(json.dumps(dict(command="prove", phase="done")))
            if stop:
                (unity / "stop-requested").touch()
        (unity / "verdict").write_text(verdict)
        return root

    def test_all_five_conditions_record_costs_resources_and_disagreements(self):
        records = []
        for label in "ABCDE":
            root = self.run_trial(label, "fail" if label == "B" else "pass", stop=label == "C")
            row = publish.capture(root, "prove", checker=self.checker, human_edits=0)
            self.assertEqual(row["controls"]["issues"], [])
            self.assertEqual(row["controls"]["budget_usd"], "4")
            self.assertEqual(row["cost_usd"], "0.03")
            self.assertEqual(row["usage"], {"input_tokens": 6})
            self.assertEqual(row["failed_attempts"], 1)
            self.assertEqual(row["interrupted_attempts"], 1)
            self.assertIn("peak_memory_bytes", row["invocations"][0]["resources"])
            self.assertNotIn("secret", json.dumps(row))
            self.assertNotIn(str(self.base), json.dumps(row))
            self.assertEqual(row["independent"]["status"], {"B": "fail", "C": "unknown"}.get(label, "pass"))
            self.assertEqual(row["outcome"], "stopped" if label == "C" else "completed")
            records.append(row)
        report = publish.compare(_plan("ABCDE"), records)
        self.assertEqual([r["confirmed"] for r in report["summary"].values()], [1, 0, 0, 1, 1])
        self.assertEqual(len(report["contrasts"]), 10)
        self.assertTrue(all(pair["confirmed"]["pairs"] == 1 for pair in report["contrasts"]))
        self.assertEqual(report["alerts"], [dict(run_id=records[1]["run_id"], reasons=["independent_disagreement"])])

    def test_missing_or_changed_evidence_never_confirms_an_autonomous_result(self):
        root = self.run_trial("A")
        unchecked = publish.capture(root, "prove")
        self.assertEqual(unchecked, publish.capture(root, "prove"))
        self.assertIsNone(publish._confirmed(unchecked))
        self.assertIsNone(publish._confirmed(publish.capture(root, "prove", checker=self.checker)))
        self.assertEqual(publish._confirmed(publish.capture(root, "prove", checker=self.checker, human_edits=1)), 0)
        with self.assertRaises(ValueError):
            publish.capture(root, "prove", human_edits=-1)
        self.script.write_text(self.script.read_text() + "\npathlib.Path(__file__).write_text('')\n")
        changed = publish.capture(root, "prove", checker=self.checker, human_edits=0)
        self.assertEqual(changed["independent"]["reason"], "changed_checker")
        (root / "Goal.lean").write_text("axiom goal : True\n")
        with patch.object(publish.validation, "validate", side_effect=AssertionError):
            stale = publish.capture(root, "prove", checker=self.checker, human_edits=0)
        self.assertIn("stale_or_missing_evidence", stale["controls"]["issues"])
        self.assertIsNone(publish._confirmed(stale))

    def test_checker_cannot_change_history_during_capture(self):
        root = self.run_trial("A")
        self.script.write_text(self.script.read_text() + """
path = next(pathlib.Path('.unity/logs/measure/prove').glob('*/*.jsonl'))
path.write_bytes(path.read_bytes().replace(b'"cost_usd":"0.01"', b'"cost_usd":"0.08"'))
""")
        with self.assertRaisesRegex(ValueError, "changed during"):
            publish.capture(root, "prove", checker=self.checker, human_edits=0)
        self.assertFalse(list(root.rglob("publication-*.json")))

    def test_cli_saves_and_reads_the_same_record(self):
        root = self.run_trial("A")
        plan = self.base / "plan.json"
        plan.write_text(json.dumps(_plan()))

        def run(*args):
            return json.loads(subprocess.check_output([sys.executable, "-m", "unity.publish", *args],
                              cwd=root, text=True, env={**os.environ, "PYTHONPATH": str(Path(publish.__file__).parents[1])}))

        row = run("capture", "prove", "--human-edits", "0", "--check", *self.checker)
        saved, = root.rglob("publication-*.json")
        self.assertEqual(json.loads(saved.read_bytes()), row)
        result = run("compare", plan, saved)
        self.assertEqual(result["summary"]["A"]["confirmed"], 1)
        self.assertEqual(result["missing"], [["repo", "goal", 1, "B"]])

    def test_continuation_drift_unpriced_workers_and_partial_comparisons(self):
        root = self.run_trial("A")
        report = measure.report(root, "prove")
        row = deepcopy(report["invocations"][0])
        row["continued"] = True
        row["trial"]["roster"][0].update(model="other", backend="codex")
        report["invocations"].insert(0, row)
        report["history_complete"] = False
        self.assertEqual(set(publish._controls(report)["issues"]),
                         {"changed_settings", "incomplete_history", "unknown_budget", "unexpected_worker"})
        report["impact"]["comparisons"] = [
            dict(comparison="match", compared=1, unaffected=["a", "b"]),
            dict(comparison="match", compared=1, unaffected=["a"]),
            dict(comparison="unavailable"), dict(comparison="disagreement")]
        with patch.object(measure, "report", return_value=report):
            row = publish.capture(root, "prove", human_edits=0)
        self.assertEqual(row["comparisons"], dict(match=1, partial=1, unavailable=1, disagreement=1))
        self.assertIn("dependency_disagreement", row["alerts"])
        self.assertIsNone(publish._confirmed(row))
        report["invocations"][0].pop("trial")
        with self.assertRaises(ValueError):
            publish._controls(report)


def _record(label, *, repo="repo", task="goal", trial=1, status="pass", **fields):
    controls = dict(issues=[], checker_sha256="check", unity="same", input_sha256="inputs",
                    budget_usd="4", settings=dict(roster=[{"model": "example"}], library_sha256="seed"))
    row = dict(command="prove", schema=1, study="local", repository=repo, task=task, condition=label, trial=trial,
               run_id=f"{repo}-{task}-{label}-{trial}", controls=controls, alerts=[], evidence_status="current",
               cost_usd=None, seconds=2, human_edits=0, outcome="completed", independent=dict(status=status))
    return _seal({**row, **fields})


class ComparisonTests(unittest.TestCase):
    def test_missing_and_unreported_results_stay_in_the_denominator(self):
        records = [_record("A", cost_usd="0"), _record("B", status="unknown"),
                   _record("B", trial=2, human_edits=None)]
        result = publish.compare(_plan(trials=2), records)
        self.assertEqual(result["summary"]["A"]["bounds"], [0.5, 1])
        self.assertEqual(result["summary"]["B"]["bounds"], [0, 1])
        effect, = result["contrasts"]
        self.assertEqual(effect["excluded"][0]["reasons"], ["missing_trial"])
        self.assertEqual(effect["seconds"]["pairs"], 1)
        self.assertIsNone(effect["confirmed"]["mean"])
        self.assertIsNone(effect["cost_usd"]["mean"])
        self.assertIsNone(effect["seconds"]["interval_95"])

    def test_task_then_repository_weighting_and_repeated_trials(self):
        tasks = [("big", "x"), ("big", "y"), ("small", "x")]
        records = []
        for repo, task, trial, seconds in (("big", "x", 1, 1), ("big", "x", 2, 3),
                                           ("big", "y", 1, 4), ("small", "x", 1, 7)):
            for label in "AB":
                records.append(_record(label, repo=repo, task=task, trial=trial,
                                       seconds=seconds if label == "B" else 0,
                                       cost_usd="0.3" if label == "B" else "0.2"))
        plan = _plan(tasks=tasks, trials=2)
        result = publish.compare(plan, records)
        self.assertEqual(result, publish.compare(plan, reversed(records)))
        effect, = result["contrasts"]
        self.assertEqual(effect["seconds"]["repositories"], {"big": 3, "small": 7})
        self.assertEqual(effect["seconds"]["mean"], 5)
        self.assertEqual(effect["seconds"]["interval_95"], [3, 7])
        self.assertAlmostEqual(effect["cost_usd"]["mean"], 0.1)

    def test_exclude_mismatched_inputs_checker_budget_model_and_library(self):
        for key in ("input_sha256", "checker_sha256", "budget_usd", "unity", "model", "library_sha256"):
            row = _record("B")
            dest = row["controls"]
            if key == "model":
                dest = dest["settings"]["roster"][0]
            if key == "library_sha256":
                dest = dest["settings"]
            dest[key] = "different"
            effect, = publish.compare(_plan(), [_record("A"), _seal(row)])["contrasts"]
            self.assertEqual(effect["confirmed"]["pairs"], 0, key)
            self.assertTrue(effect["excluded"], key)

    def test_reject_damaged_duplicate_unplanned_and_wrong_study_records(self):
        row = _record("A")
        for records in ([row, row], [row, _record("B", run_id=row["run_id"])], [_record("C")],
                        [_record("A", trial=True)], [dict(row, seconds=99)], [_record("A", study="other")]):
            with self.assertRaises(ValueError):
                publish.compare(_plan(), records)
        for plan in (_plan("AA"), _plan("AZ"), _plan(trials=False), _plan(tasks=[])):
            with self.assertRaises(ValueError):
                publish.compare(plan, [])

    def test_all_other_commands_support_named_conditions(self):
        for command in publish.validation._COMMANDS - {"prove"}:
            plan = dict(_plan(["first", "second"]), command=command)
            records = [_record(label, command=command) for label in plan["conditions"]]
            if command == "bump":
                for row in records:
                    row["controls"]["settings"]["bump_inputs"] = "a" * 64
                    _seal(row)
            effect, = publish.compare(plan, records)["contrasts"]
            self.assertEqual(effect["confirmed"]["pairs"], 1)
