"""Check each controlled comparison from preparation to the final report."""

import os
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import test_publication as publication
import test_stage13_study as study
from unity import measure, publish
from unity.core import contract, schedule, trial, validation


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.case = study.StudyTests()
        self.case.enterContext = self.enterContext
        self.case.setUp()

    def select(self, comparison, labels):
        self.case.spec.update(comparison=comparison, conditions=labels, trials=1,
                              rosters=dict(zip(labels, ["C.yaml", "D.yaml"], strict=True)))

    def libraries(self):
        self.select("learning", ["frozen", "learned"])
        self.case.spec["learned_library"] = "history"
        paths = [Path.home() / ".unity/library", self.case.base / "history"]
        for folder, value in zip(paths, ("initial", "later")):
            folder.mkdir(parents=True)
            (folder / "notes").write_text(value)
        return paths

    def pairs(self, plan, action):
        rows = []
        for n, (_, _, _, label) in enumerate(plan["order"], 1):
            os.environ["UNITY_TRIAL"] = str(self.case.destination / f"trial-{n:05}.json")
            with self.case.run_case():
                self.assertEqual(trial.condition(), "E")
                self.assertEqual(trial.factor(plan["comparison"]), label)
                action(label)
            row = publish.capture(self.case.root, "prove", reference=self.case.reference, plan=plan)
            rows.append(row)
        for report in (publish.compare, publish.analyze):
            effect, = report(plan, rows)["contrasts"]
            self.assertEqual(effect["comparison"], plan["comparison"])
            self.assertEqual(effect["basis"], "equal_calls")
            self.assertEqual(effect["excluded"], [])
            self.assertEqual(effect["seconds"]["pairs"], 1)
        return rows

    def test_fixed_and_ranked_use_the_same_team_and_merge_rule(self):
        self.select("scheduling", ["fixed", "ranked"])
        plan = self.case.prepare("fixed")

        def check(label):
            tasks = {"A": {}, "B": {}, "X": {"dependencies": ["A"]}}
            order = schedule.rank("BA", tasks)
            self.assertEqual(list(order), list("BA" if label == "fixed" else "AB"))
            self.assertIsNone(trial.factor("reuse"))

        self.pairs(plan, check)

    def test_check_counts_reach_the_report(self):
        self.select("reuse", ["fresh", "reuse"])
        plan = self.case.prepare("fresh")

        def check(label):
            def checker(value):
                return True, value
            for _ in range(2):
                self.assertEqual(contract.active_reuse().check(checker, "goal"), "goal")

        rows = self.pairs(plan, check)
        report = publish.analyze(plan, rows)
        for name, fresh in (("fresh", 2), ("reuse", 1)):
            counts = report["summary"][name]["analysis"]["reuse"]
            self.assertEqual((counts["fresh"], counts["reused"]), (fresh, 2 - fresh))

    def test_learning_uses_only_the_prepared_private_libraries(self):
        sources = self.libraries()
        plan = self.case.prepare("frozen")
        self.assertNotIn(str(self.case.base), str(plan))
        for path in sources:
            (path / "notes").write_text("after preparation")
        expected = dict(frozen="initial", learned="later")

        def check(label):
            folder = trial.library()
            self.assertEqual(validation._tree(folder), plan["libraries"][label])
            self.assertEqual((folder / "notes").read_text(), expected[label])
            (folder / "notes").write_text("private")

        rows = self.pairs(plan, check)
        with self.case.run_case(continue_=True):
            check(rows[-1]["condition"])
        for name in expected:
            self.assertEqual((self.case.destination / name / "notes").read_text(), expected[name])
        for path in sources:
            self.assertEqual((path / "notes").read_text(), "after preparation")
        changed = deepcopy(rows[0])
        changed["controls"]["settings"]["library_sha256"] = rows[1]["controls"]["settings"]["library_sha256"]
        with self.assertRaises(ValueError):
            publish.compare(plan, [study.seal(changed), rows[1]])

    def test_both_saved_copies_are_required_at_start_and_continuation(self):
        self.libraries()
        self.case.prepare("frozen")
        other = self.case.destination / "learned/notes"
        other.write_text("changed")
        with self.assertRaises(trial.TrialError), self.case.run_case():
            self.fail("The second library changed.")
        other.write_text("later")
        with self.case.run_case():
            pass
        for name in ("learned", "frozen"):
            with self.subTest(name=name):
                path = self.case.destination / name / "notes"
                value = path.read_text()
                path.unlink()
                with self.assertRaises(trial.TrialError), self.case.run_case(continue_=True):
                    self.fail("A library file is missing.")
                path.write_text(value)

    def test_empty_original_library_and_invalid_learning_sources(self):
        self.select("learning", ["frozen", "learned"])
        history = self.case.base / "history"
        with self.assertRaises(ValueError):
            self.case.prepare("frozen")
        self.case.spec["learned_library"] = "history"
        with self.assertRaises(ValueError):
            self.case.prepare("frozen")
        history.mkdir()
        with self.assertRaises(ValueError):
            self.case.prepare("frozen")
        link = history / "notes"
        link.symlink_to(self.case.source)
        with self.assertRaises(ValueError):
            self.case.prepare("frozen")
        link.unlink()
        link.write_text("later")
        plan = self.case.prepare("frozen")
        with self.case.run_case():
            self.assertEqual(list(trial.library().iterdir()), [])
            self.assertEqual(validation._tree(trial.library()), plan["libraries"]["frozen"])

    def test_cannot_combine_factors_or_change_the_worker_roster(self):
        self.select("reuse", ["fresh", "reuse"])
        for update in (dict(provider_comparison=True), dict(conditions=["fixed", "reuse"]),
                       dict(learned_library="history"), dict(command="bump"), dict(comparison="other")):
            with self.subTest(update=update), patch.dict(self.case.spec, update), self.assertRaises(ValueError):
                self.case.prepare("fresh")
        other = dict(self.case.roster["agents"][0], model="different")
        study.save(self.case.base / "D.yaml", dict(agents=[other]))
        with self.assertRaisesRegex(ValueError, "same roster"):
            self.case.prepare("fresh")

    def test_learning_cannot_change_effective_worker_strength(self):
        _, saved = self.libraries()
        case = self.case
        case.spec.update(command="verify")
        case.ref = dict(command="verify", revision=case.initial, selection={},
                        items=[dict(case.ref["items"][0], kind="property"), dict(id="r", kind="correspondence")])
        study.save(saved / "strengths.json", {"example": 8.0})
        with self.assertRaisesRegex(ValueError, "same roster"):
            case.prepare("learned")
        for path in (case.base / "C.yaml", case.base / "D.yaml", case.unity / "agents.yaml"):
            study.save(path, dict(agents=[dict(case.roster["agents"][0], strength=5)]))
        case.prepare("learned")
        with case.run_case():
            self.assertIsNone(trial.condition())
            self.assertEqual(trial.factor("learning"), "learned")
            self.assertEqual(validation._record(trial.library() / "strengths.json"), {"example": 8.0})

    def test_only_commands_with_the_control_accept_the_comparison(self):
        proof = {"prove", "formalize", "autoformalize", "solve"}
        ranked = proof | {"bump", "optimize"}
        all_commands = ranked | {"create", "verify"}
        for name, labels, supported in (("reuse", ["fresh", "reuse"], proof),
                                        ("scheduling", ["fixed", "ranked"], ranked),
                                        ("learning", ["frozen", "learned"], all_commands)):
            self.select(name, labels)
            for command in all_commands:
                spec = dict(self.case.spec, command=command)
                with self.subTest(name=name, command=command):
                    if command in supported:
                        self.assertEqual([s[-1] for s in publish._slots(spec)], labels)
                    else:
                        with self.assertRaises(ValueError):
                            publish._slots(spec)

    def test_trial_must_match_the_prepared_factor(self):
        self.select("reuse", ["fresh", "reuse"])
        self.case.prepare("fresh")
        path = Path(os.environ["UNITY_TRIAL"])
        label = validation._record(path)
        for change in (dict(comparison="scheduling", condition="fixed"), dict(plan_sha256=None)):
            study.save(path, dict(label, **change))
            with self.assertRaises(trial.TrialError), self.case.run_case():
                self.fail("The comparison changed.")
        with self.assertRaises(ValueError):
            publish.compare(dict(publication._plan(["fresh", "reuse"]), comparison="reuse"), [])

    def test_verify_decision_survives_capture_and_analysis(self):
        case = self.case
        case.spec.update(command="verify")
        case.ref = dict(command="verify", revision=case.initial, selection={},
                        items=[dict(case.ref["items"][0], kind="property"), dict(id="r", kind="correspondence")])
        plan = case.prepare()
        with self.assertRaises(RuntimeError), case.run_case():
            measure.record_terminal("verify", "rejected")
            raise RuntimeError
        row = publish.capture(case.root, "verify", plan=plan)
        self.assertEqual(row["terminal_outcome"], "rejected")
        result = publish.analyze(plan, [row])["summary"]["C"]
        self.assertEqual(result["analysis"]["terminal_outcomes"], {"rejected": 1})
        self.assertEqual(result["unsuccessful"], 1)


class ReportTests(unittest.TestCase):
    def test_count_provider_failures_separately_from_local_stops(self):
        calls = [dict(provider_outcome=name) for name in ("allowance", "accounting", "quota", "timeout")]
        result = {}
        publish._observations(dict(calls=calls, attempts=calls, invocations=[{}]), result)
        self.assertEqual((result["failed_calls"], result["failed_attempts"]), (2, 2))
        for name in ("quota", "allowance", "accounting", "blocked", "exhausted"):
            self.assertEqual(publish._confirmed(dict(outcome=name)), 0)

    def test_task_interval_uses_paired_means_and_preserves_missing_values(self):
        plan = publication._plan("DE", tasks=[("lib", "x"), ("lib", "y")], trials=2)
        rows = []
        for task, n, delta in (("x", 1, 1), ("x", 2, 3), ("y", 1, 8)):
            for label in "DE":
                value = delta if label == "E" else 0
                rows.append(publication._record(label, repo="lib", task=task, trial=n,
                                                seconds=value, human_edits=value))
        expected = dict(pairs=3, repositories={"lib": 5}, tasks=2, interval_unit="task", mean=5, interval_95=[2, 8])
        for report in (publish.compare, publish.analyze):
            result, = report(plan, reversed(rows))["contrasts"]
            self.assertEqual(result["seconds"], expected)
            self.assertIsNone(result["cost_usd"]["interval_95"])
            if report == publish.analyze:
                self.assertEqual(result["analysis"]["measurements"]["human_edits"], expected)
            one, = report(plan, rows[:4])["contrasts"]
            self.assertIsNone(one["seconds"]["interval_95"])
        plan["tasks"].append(dict(repository="absent", task="z"))
        self.assertIsNone(publish.compare(plan, rows)["contrasts"][0]["seconds"]["interval_95"])

    def test_old_bump_counts_do_not_supply_cause_estimates(self):
        plan = dict(publication._plan("XY"), command="bump")
        records = [publication._record(label, command="bump", root_errors=3) for label in "XY"]
        for row in records:
            row["controls"]["settings"]["bump_inputs"] = "a" * 64
            publication._seal(row)
        values = publish.analyze(plan, records)["summary"]["X"]["analysis"]["measurements"]
        self.assertEqual(values["root_errors"]["median"], 3)
        self.assertEqual(values["probable_root_causes"]["missing"], 1)
