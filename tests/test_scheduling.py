"""Check assignment order and the separation of verification and execution evidence."""

import asyncio
import itertools
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unity import measure
from unity.core import schedule
from unity.core.integration import digest


class SchedulingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / ".unity").mkdir()
        self.agent = SimpleNamespace(name="worker", backend="test", model="local")
        self.tasks = {key: dict(status="pending", dependencies=[]) for key in "ABC"}

    def rank(self, **options):
        return schedule.rank(["A", "B", "C"], self.tasks, **options)

    def sample(self, task, costs, *, seconds=1, outcome="success"):
        with (
            patch.object(measure, "_duration", return_value=seconds),
            measure.call(self.agent, {"task_id": task}),
        ):
            for i, amount in enumerate(costs):
                meter = measure.attempt(self.agent)
                meter.sample(cost=0.25)
                meter.sample(cost=amount)
                meter.finish(outcome if i == len(costs) - 1 else "failed")

    def test_closure_ignores_finished_work_and_counts_each_consumer_once(self):
        self.tasks.update(
            X=dict(dependencies=["C", "B"]),
            Y=dict(dependencies=["C", "X"]),
            Z=dict(dependencies=["Y"], status="complete"),
        )
        self.tasks["C"]["dependencies"].append("Y")
        ranked = self.rank()
        self.assertEqual(ranked["C"]["unblocks"], 2)
        self.assertEqual(ranked["B"]["unblocks"], 3)
        self.assertEqual(list(ranked), ["B", "C", "A"])
        self.assertEqual(self.rank(active=["B"], tier={"C": 1})["A"]["score"], 0.5)
        self.assertEqual(list(self.rank(active=["B"], tier={"C": 1})), ["A", "C", "B"])

    def test_load_tier_eligibility_and_stable_ties_across_all_small_queues(self):
        tasks = {key: dict(dependencies=[]) for key in "ABCD"}
        for order in itertools.permutations("ABC"):
            for loads in itertools.product(range(3), repeat=3):
                active = [n for n, count in zip(order, loads) for _ in range(count)]
                for levels in itertools.product(range(2), repeat=3):
                    tiers = dict(zip(order, levels))
                    ranked = schedule.rank(order, tasks, active=active, tier=tiers)
                    self.assertEqual(list(ranked), sorted(order, key=lambda n: (active.count(n), tiers[n])))
        self.assertEqual(schedule.rank([], tasks), {})

    def test_confirmed_progress_root_and_missing_evidence(self):
        self.assertEqual(list(self.rank(evidence={"A": {"failed": 2}, "C": {"verified": 1}})), ["C", "B", "A"])
        self.assertEqual(list(self.rank(evidence={"B": {"root": True}})), ["B", "A", "C"])
        unknown = [None, float("nan"), "inf", True, -1, {}, "unknown"]
        for bad in unknown:
            rows = self.rank(evidence={"B": {"verified": bad, "seconds": bad, "failed": bad}})
            self.assertEqual(rows, self.rank())

    def test_time_and_cost_use_separate_units_and_unknown_is_neutral(self):
        ranked = self.rank(evidence={"A": {"seconds": 8}, "C": {"seconds": 2}})
        self.assertEqual(list(ranked), ["C", "B", "A"])
        self.assertIsNone(ranked["B"]["check_seconds"])
        with measure.record("optimize", self.root, {}):
            self.sample("A", [3, 1])
            self.sample("C", [0])
            self.sample("B", [2, None])
            rows = self.rank()
            self.assertEqual(list(rows), ["C", "B", "A"])
            self.assertEqual(rows["A"]["cost_usd"], 4)
            self.assertEqual(rows["C"]["cost_usd"], 0)
            self.assertIsNone(rows["B"]["cost_usd"])
            self.assertEqual(rows["B"]["relative_cost"], 1)
            schedule.record(rows, "C", "worker")
        report = measure.report(self.root, "optimize")
        self.assertIsNone(report["cost_usd"])
        # The partial charge remains in the ledger. It cannot price the whole call.
        self.assertEqual(report["known_cost_usd"], "6.25")
        (record,) = report["invocations"][0]["scheduling"]
        self.assertEqual(record["reasons"], rows["C"])
        self.assertEqual(record["task_sha256"], digest(["task", "C"]))
        with measure.record("optimize", self.root, {"continue_": True}):
            self.assertEqual(self.rank()["A"]["cost_usd"], 4)
            self.assertEqual(self.rank()["C"]["cost_usd"], 0)

    def test_expensive_work_cannot_wait_indefinitely_at_equal_load_and_tier(self):
        evidence = {"A": {"verified": 1000, "root": True}, "B": {"failed": 1000}, "C": {"failed": 1000}}
        with measure.record("solve", self.root, {}):
            for _ in range(3):
                rows = self.rank(evidence=evidence)
                self.assertEqual(next(iter(rows)), "A")
                schedule.record(rows, "A", "worker")
        with measure.record("solve", self.root, {"continue_": True}):
            self.assertEqual(self.rank()["B"]["waited"], 3)
            chosen = set()
            for _ in range(12):
                rows = self.rank(evidence=evidence)
                key = next(iter(rows))
                chosen.add(key)
                schedule.record(rows, key, "worker")
            self.assertEqual(chosen, set("ABC"))
        with measure.record("solve", self.root, {}):
            self.assertEqual(self.rank()["C"]["waited"], 0)

    async def test_concurrent_prove_calls_and_verification_time_survive_continuation(self):
        async def run(name, seconds):
            await asyncio.sleep(0)
            self.sample(None, [None], seconds=seconds)

        with measure.record("prove", self.root, {}):
            jobs = []
            for name, seconds in [("A", 9), ("C", 1)]:
                with schedule.task(name):
                    jobs.append(asyncio.create_task(run(name, seconds)))
            await asyncio.gather(*jobs)
            with patch.object(schedule, "monotonic", side_effect=[1, 6]), schedule.measure("A"):
                pass
            with self.assertRaises(TimeoutError), schedule.measure("A"):
                raise TimeoutError
            rows = self.rank()
            self.assertEqual(list(rows), ["C", "B", "A"])
            self.assertEqual(rows["A"]["check_seconds"], 5)
            self.assertEqual(rows["C"]["model_seconds"], 1)
        with measure.record("prove", self.root, {"continue_": True}):
            self.assertEqual(rows, self.rank())

    def test_provider_error_does_not_count_as_a_proof_failure(self):
        with measure.record("prove", self.root, {}):
            self.sample("B", [9], outcome="quota")
            self.assertEqual(self.rank()["A"], self.rank()["B"])
            self.assertIn("saved work", schedule.advice(task_id="B"))
            self.assertEqual(schedule.advice(task_id="A"), "")
        with measure.record("prove", self.root, {"continue_": True}):
            self.assertIn("saved work", schedule.advice(task_id="B"))
            self.sample("B", [0])
            self.assertEqual(schedule.advice(task_id="B"), "")

    def test_interrupted_log_and_unavailable_log_cannot_block_work(self):
        with measure.record("formalize", self.root, {}):
            schedule.record(self.rank(), "A", "one")
        path = next(self.root.rglob("*.jsonl"))
        path.write_bytes(path.read_bytes() + b"{")
        with measure.record("formalize", self.root, {"continue_": True}):
            self.assertEqual(list(self.rank()), list("ABC"))
            self.assertEqual(self.rank()["B"]["waited"], 0)
        with patch.object(measure, "_append", side_effect=OSError), measure.record("prove", self.root, {}):
            schedule.record(self.rank(), "A", "one")
            self.assertEqual(list(self.rank()), list("BCA"))

    def test_repair_guidance_is_static_and_specific(self):
        for problem, kind, action in [
            ("unknown identifier", "identifier", "Search"),
            ("application type mismatch", "type", "types"),
            ("tactic 'rewrite' failed", "tactic", "goals"),
            ("false intermediate lemma", "lemma", "parent plan"),
            ("insufficient assumptions", "assumptions", "specification"),
            ("maximum number of heartbeats", "elaboration", "expensive"),
            ("provider failure", "provider", "saved work"),
            ("metric_regression", "metric", "baseline"),
            ("strategy failed", "strategy", "strategy"),
        ]:
            diagnostic = {"message": problem + " private-text"}
            with self.subTest(kind=kind):
                self.assertEqual(schedule.failure_kind(diagnostic), kind)
                self.assertIn(action, schedule.advice(diagnostic))
                self.assertNotIn("private-text", schedule.advice(diagnostic))
        self.assertEqual(schedule.advice("unknown infrastructure event"), "")
        self.assertIn("different proof method", schedule.advice("unsolved goals", repeats=2))
        self.assertIn("different strategy family", schedule.advice(strategies=2))
        self.assertIn("independent", schedule.advice(parallel=True))
        self.assertNotIn("strategy", schedule.advice("provider rejection", repeats=3, strategies=2))
