"""Check prepared trials, independent results and paired measurements without model calls."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unity import measure, publish
from unity.core import trial, validation as v
from unity.core.integration import digest


def save(path, value):
    path.write_bytes(v._encode(value))
    return path


def seal(record, **fields):
    row = {k: val for k, val in record.items() if k != "sha256"}
    row.update(fields)
    return dict(row, sha256=digest(row))


class StudyTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = self.base / "home"
        home.mkdir()
        self.enterContext(patch.dict(os.environ, ELAN_HOME=str(Path.home() / ".elan"), HOME=str(home)))
        os.environ.pop("UNITY_TRIAL", None)
        self.root = self.base / "repo"
        self.unity = self.root / ".unity"
        (self.unity / "forum").mkdir(parents=True)
        (self.root / "lean-toolchain").write_text("leanprover/lean4:v4.28.0\n")
        self.source = self.root / "Goal.lean"
        self.source.write_text("theorem goal : True := by sorry\n")
        self.git("init", "-q")
        self.git("add", "Goal.lean", "lean-toolchain")
        self.git("commit", "-qm", "Original")
        self.initial = self.git("rev-parse", "HEAD")
        self.ref = dict(command="prove", revision=self.initial, selection={"targets": "All"}, items=[
            dict(id="t", kind="theorem", module="Goal", name="goal", type="True"),
            dict(id="good", kind="review", expected="pass"), dict(id="bad", kind="review", expected="fail")])
        self.reference = self.base / "reference.json"
        self.spec = dict(study="test", command="prove", seed=13, trials=2, worker_call_limit=4,
                         conditions=["C", "D"], rosters={"C": "C.yaml", "D": "D.yaml"},
                         tasks=[dict(repository="lib", task="goal", project="repo", reference="reference.json")])
        self.destination = self.base / "prepared"
        self.roster = dict(agents=[dict(names=list("abcd"), model="example", backend="codex", api_key="secret")])
        for name in ("C", "D"):
            save(self.base / f"{name}.yaml", self.roster)
        save(self.unity / "agents.yaml", self.roster)

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
            "-c", "user.name=Test", "-c", "user.email=local@example.invalid", *args], text=True, cwd=self.root).strip()

    def prepare(self, label="C", destination=None):
        dest = destination or self.destination
        save(self.reference, self.ref)
        plan = publish.prepare(save(self.base / "study.json", self.spec), dest)
        index = plan["order"].index(["lib", "goal", 1, label]) + 1
        os.environ["UNITY_TRIAL"] = str(dest / f"trial-{index:05}.json")
        return plan

    def run_case(self, **options):
        return measure.record(self.spec["command"], self.root, self.ref["selection"] | options)

    def complete(self):
        with self.run_case():
            agent = SimpleNamespace(name="a", backend="codex", model="example")
            with measure.call(agent):
                attempt = measure.attempt(agent)
                attempt.sample(cost="0.25")
                attempt.finish("unknown")
                attempt = measure.attempt(agent)
                attempt.sample(cost="0.75")
                attempt.finish("success", output="ok")
            self.source.write_text("theorem goal : True := trivial\n")
            self.git("commit", "-qam", "Proof")
            save(self.unity / "critic.json", dict(approved=True, verdict="proven", reopen=[]))
            save(self.unity / "forum/prove-state.json", dict(main_sha=self.git("rev-parse", "HEAD"),
                 declarations={"goal": dict(status="solved")}))
            save(self.unity / "state.json", dict(command="prove", phase="done"))

    def test_preparation_is_repeatable_private_and_does_not_replace_files(self):
        plan = self.prepare()
        self.assertEqual(plan, self.prepare(destination=self.base / "repeat"))
        self.assertNotIn("secret", str(plan))
        self.assertNotIn(str(self.root), str(plan))
        self.assertEqual(len(plan["order"]), 4)
        self.assertEqual(len(list(self.destination.glob("trial-*.json"))), 4)
        with self.assertRaises(FileExistsError):
            self.prepare()
        self.assertFalse((self.unity / "logs").exists())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.initial)

    def test_invalid_reference_budget_and_options_cannot_produce_a_plan(self):
        for update in [dict(budget_usd=1), dict(seed=True), dict(worker_call_limit=False), dict(trials=0),
                       dict(rosters={"C": "C.yaml"}), dict(extra=True), dict(provider_comparison="false")]:
            with self.subTest(update=update), patch.dict(self.spec, update), self.assertRaises(ValueError):
                self.prepare()
        for update in [dict(items=[]), dict(revision="0"*40), dict(command="solve")]:
            with self.subTest(update=update), patch.dict(self.ref, update), self.assertRaises(ValueError):
                self.prepare()

    def test_wrong_selection_project_and_roster_stop_before_dispatch(self):
        self.prepare()
        for change in ("selection", "source", "worker", "library", "toolchain", "revision"):
            with self.subTest(change=change):
                if change == "source":
                    self.source.write_text("changed")
                if change == "worker":
                    save(self.unity / "agents.yaml", dict(agents=[dict(self.roster["agents"][0], model="other")]))
                if change == "library":
                    lib = Path.home()/".unity/library"
                    lib.mkdir(parents=True)
                    (lib / "extra").touch()
                if change == "toolchain":
                    (self.root / "lean-toolchain").write_text("other")
                if change == "revision":
                    self.git("commit", "--allow-empty", "-qm", "Unplanned")
                with self.assertRaises(trial.TrialError), self.run_case(targets="Other" if change == "selection" else "All"):
                    self.fail("A worker could start")
                self.git("restore", "Goal.lean", "lean-toolchain")
                save(self.unity / "agents.yaml", self.roster)
                if change == "library":
                    (lib / "extra").unlink()

    def test_continuation_uses_original_inputs_and_rejects_trial_or_plan_changes(self):
        plan = self.prepare()
        with self.run_case():
            self.source.write_text("progress")
            self.assertTrue(trial.planned())
        with self.run_case(continue_=True):
            self.assertTrue(trial.planned())
        self.assertFalse(trial.planned())
        self.assertEqual(len(measure.report(self.root, "prove")["invocations"]), 2)
        path = Path(os.environ["UNITY_TRIAL"])
        saved = v._record(path)
        for update in (dict(worker_call_limit=10), dict(condition="D"), dict(trial=2)):
            save(path, saved | update)
            with self.assertRaises(trial.TrialError), self.run_case(continue_=True):
                self.fail("Changed trial")
        save(path, saved)
        save(self.destination / "plan.json", dict(plan, seed=27))
        with self.assertRaises(trial.TrialError), self.run_case(continue_=True):
            self.fail("Changed plan")

    def test_two_missing_observations_keep_the_declared_basis(self):
        plan = self.prepare()
        report = publish.compare(plan, [])
        self.assertEqual(report["contrasts"][0]["basis"], "equal_calls")
        self.assertEqual(len(report["missing"]), 4)
        self.assertEqual(report["summary"]["C"]["reviewers"]["unknown"], 4)
        self.assertIsNone(report["summary"]["C"]["cost_per_theorem_usd"])
        self.assertEqual(report["summary"]["D"]["bounds"], [0, 1])

    def test_dollar_allowance_requires_funded_workers(self):
        self.spec.pop("worker_call_limit")
        self.spec.update(budget_usd=4)
        with self.assertRaises(ValueError):
            self.prepare()
        roster = dict(agents=[dict(self.roster["agents"][0], backend="claude_code", budget=1)])
        for path in [self.unity / "agents.yaml", self.base / "C.yaml", self.base / "D.yaml"]:
            save(path, roster)
        plan = self.prepare()
        with self.run_case():
            pass
        row = publish.capture(self.root, "prove", plan=plan)
        self.assertEqual(row["controls"]["budget_usd"], "4")
        self.assertEqual(publish.compare(plan, [row])["contrasts"][0]["basis"], "equal_dollars")

    def test_no_checker_or_stale_reference_cannot_confirm(self):
        plan = self.prepare()
        self.complete()
        with self.assertRaises(ValueError):
            publish.capture(self.root, "prove")
        with self.assertRaises(ValueError):
            publish.capture(self.root, "prove", plan=plan, checker=["unplanned"])
        with patch.object(v, "validate", side_effect=AssertionError):
            result = publish.capture(self.root, "prove", plan=plan, human_edits=0)
            self.assertEqual(result["independent"]["status"], "unknown")
            self.assertEqual(result["provider_attempts"], {"success": 1, "invalid_response": 1})
            self.assertEqual(result["failed_attempts"], 1)
            save(self.reference, dict(self.ref, items=[]))
            result = publish.capture(self.root, "prove", plan=plan, reference=self.reference)
            self.assertEqual(result["independent"]["reason"], "changed_reference")
        summary = publish.compare(plan, [result])["summary"]["C"]
        self.assertEqual(summary["confirmed"], 0)
        self.assertEqual(summary["unknown"], 2)

    def test_installed_lean_full_check_and_reviewer_accuracy(self):
        if not (Path(os.environ["ELAN_HOME"]) / "toolchains/leanprover--lean4---v4.28.0/bin/lean").exists():
            self.skipTest("Requires local Lean 4.28.0")
        self.spec["trials"] = 1
        plan = self.prepare()
        self.complete()
        evidence = save(self.base / "reviews.json", dict(reference_sha256=plan["tasks"][0]["reference_sha256"],
            revision=self.git("rev-parse", "HEAD"), items=[dict(id=k, kind="review", status="fail") for k in ("good", "bad")]))
        result = publish.capture(self.root, "prove", plan=plan, reference=self.reference, evidence=evidence, human_edits=0)
        self.assertEqual(result["independent"]["status"], "pass", result["independent"])
        summary = publish.compare(plan, [result])["summary"]["C"]
        self.assertEqual(summary["confirmed"], 1)
        self.assertEqual(summary["confirmed_theorems"], 1)
        self.assertEqual(float(summary["cost_per_theorem_usd"]), 1.0)
        self.assertEqual(summary["reviewers"]["detection_rate"], 1)
        self.assertEqual(summary["reviewers"]["false_rejection_rate"], 1)
        for bad in [dict(position=50), dict(reference_sha256="0"*64), dict(condition="D"),
                    dict(independent=dict(result["independent"], items=[]))]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                publish.compare(plan, [seal(result, **bad)])
        with self.assertRaises(ValueError):
            publish.compare(dict(plan, trials=2), [result])

    def test_review_labels_are_auxiliary_and_items_must_match(self):
        required = [dict(id="x", kind="theorem"), dict(id="y", kind="review", expected="fail")]
        checked = [dict(required[0], status="pass"), dict(required[1], status="fail", actual="fail")]
        self.assertEqual(v.item_status(checked, required), "pass")
        self.assertEqual(v.item_status([dict(checked[0], status="unknown"), checked[1]], required), "unknown")
        for new in [checked[:1], checked[:1]*2, [dict(checked[0], kind="review"), checked[1]],
                    [checked[0], dict(checked[1], actual="pass")]]:
            with self.assertRaises((ValueError, KeyError)):
                v.item_status(new, required)

    def test_timing_pairs_use_new_sources_and_keep_cold_and_warm_separate(self):
        original = v.snapshot(self.root, "optimize")
        self.source.write_text("theorem goal : True := trivial\n")
        self.git("commit", "-qam", "Proof")
        report = dict(initial=original, final=v.snapshot(self.root, "optimize"), outcome="completed", evidence_status="current")
        trace = self.base / "trace"
        script = self.base / "time.py"
        script.write_text(f'''from pathlib import Path
source = 'A' if 'sorry' in Path("Goal.lean").read_text() else 'B'
cache = Path(".lake")
with Path({str(trace)!r}).open("a") as stream: stream.write(source + ("W" if cache.exists() else "C") + " ")
cache.mkdir(exist_ok=True)
''')
        program = [sys.executable, str(script)]
        task = {"timing": dict(pairs=2, program_sha256=publish._checker(self.root, program))}
        result = publish._timing(self.root, report, task, program)
        self.assertEqual(trace.read_text().split(), "AC AW BC BW BC BW AC AW".split())
        self.assertEqual(result["cold"]["missing"], 0)
        self.assertEqual(len(result["warm"]["paired_seconds"]), 2)
        self.assertFalse((self.root / ".lake").exists())
        script.write_text("raise SystemExit(1)")
        with self.assertRaises(ValueError):
            publish._timing(self.root, report, task, program)
        task["timing"]["program_sha256"] = publish._checker(self.root, program)
        failed = publish._timing(self.root, report, task, program)
        self.assertEqual(failed["cold"]["missing"], 2)
        self.assertIsNone(failed["warm"]["median_seconds"])

    def test_timing_never_runs_a_different_program_in_the_archive(self):
        """An earlier copy of the timer must not run under the current timer's identity."""
        script, trace = self.root / "timer.py", self.base / "unexpected"
        script.write_text(f"from pathlib import Path\nPath({str(trace)!r}).touch()\n")
        self.git("add", "timer.py")
        self.git("commit", "-qm", "Earlier timer")
        original = v.snapshot(self.root, "optimize")
        script.write_text("pass\n")
        self.git("commit", "-qam", "Planned timer")
        report = dict(initial=original, final=v.snapshot(self.root, "optimize"),
                      outcome="completed", evidence_status="current")
        self.enterContext(patch.dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]))
        program = [Path(sys.executable).name, "timer.py"]
        task = {"timing": dict(pairs=2, program_sha256=publish._checker(self.root, program))}
        result = publish._timing(self.root, report, task, program)
        self.assertFalse(trace.exists())
        self.assertEqual([result[mode]["missing"] for mode in ("cold", "warm")], [2, 2])

    def test_reuse_and_resource_observations_do_not_fill_gaps(self):
        report = dict(calls=[], attempts=[], invocations=[
            dict(resources=dict(retained_checked=2, retained_passed=1, build_seconds=2),
                 reuse=dict(comparisons=[dict(reused=4, matches=False)])),
            dict(resources=dict(retained_checked=1, retained_passed=1))])
        row = dict(alerts=[])
        publish._observations(report, row)
        self.assertIsNone(row["observations"]["build_seconds"])
        self.assertEqual(row["observations"]["retained_pass_rate"], 2/3)
        self.assertEqual(row["reuse"], dict(disagreed=4, missing_invocations=1))
        self.assertIn("reuse_disagreement", row["alerts"])

    def test_only_an_explicit_provider_comparison_allows_a_different_provider(self):
        other = dict(agents=[dict(self.roster["agents"][0], backend="claude_code", model="other")])
        save(self.base / "D.yaml", other)
        for permitted in (False, True):
            self.spec.update(provider_comparison=permitted, trials=1)
            dest = self.base / str(permitted)
            plan = self.prepare(destination=dest)
            rows = []
            for n, slot in enumerate(plan["order"], 1):
                save(self.unity / "agents.yaml", self.roster if slot[3] == "C" else other)
                os.environ["UNITY_TRIAL"] = str(dest / f"trial-{n:05}.json")
                with self.run_case():
                    pass
                row = publish.capture(self.root, "prove", reference=self.reference, plan=plan)
                rows.append(row)
            result, = publish.compare(plan, rows)["contrasts"]
            self.assertEqual(result["provider_comparison"], permitted)
            self.assertEqual(result["confirmed"]["pairs"], int(permitted))
            if not permitted:
                self.assertIn("settings", result["excluded"][0]["reasons"])
            with self.assertRaises(ValueError):
                publish.compare(plan, rows + rows)

    def test_all_eight_commands_check_the_plan_without_running_a_validator(self):
        theorem = self.ref["items"][0]
        protected = dict(id="p", kind="protected", module="Goal", name="helper")
        expert = dict(id="e", kind="expert")
        manifests = {
            "prove": [theorem],
            "bump": [dict(id="m", kind="module", module="Goal"), dict(id="d", kind="downstream")],
            "formalize": [theorem, protected],
            "solve": [theorem, expert],
            "autoformalize": [theorem, expert],
            "optimize": [protected, dict(id="s", kind="score", baseline=8, direction="lower")],
            "create": [dict(id="c", kind="consumer", path=str(self.base / "hidden.lean"), sha256="b"*64)],
            "verify": [dict(theorem, kind="property"), dict(id="r", kind="correspondence")],
        }
        for command, items in manifests.items():
            with self.subTest(command=command), patch.object(v, "validate", side_effect=AssertionError):
                self.spec["command"] = command
                self.ref = dict(command=command, revision=self.initial, items=items, selection={})
                if command == "create":
                    self.ref["modules"] = ["Goal"]
                plan = self.prepare(destination=self.base / command)
                with self.run_case():
                    self.assertTrue(trial.planned())
                row = publish.capture(self.root, command, plan=plan)
                self.assertEqual(row["independent"]["status"], "unknown")
                self.assertEqual(publish.compare(plan, [row])["summary"]["C"]["confirmed"], 0)
                self.assertNotIn("secret", str(row))

    def test_cli_preparation_and_comparison(self):
        save(self.reference, self.ref)
        spec = save(self.base / "study.json", self.spec)
        def command(*args):
            return json.loads(subprocess.check_output([sys.executable, "-m", "unity.publish", *args]))
        prepared = command("prepare", spec, self.destination)
        self.assertEqual(prepared, v._record(self.destination / "plan.json"))
        report = command("compare", self.destination / "plan.json")
        self.assertEqual(len(report["missing"]), 4)

    def test_replacing_a_trial_file_cannot_change_the_assigned_position(self):
        self.prepare()
        path = Path(os.environ["UNITY_TRIAL"])
        save(path, dict(v._record(path), trial=2))
        with self.assertRaises(trial.TrialError), self.run_case():
            self.fail("Changed start order")
