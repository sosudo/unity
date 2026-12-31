"""Check trial call limits and matching rules. Use only local worker substitutes."""

import asyncio
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_publication import _plan, _record, _seal
from unity import measure, publish, spawn
from unity.core import spawn as core_spawn
from unity.core import trial, validation


class WorkerLimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "project"
        unity = self.root / ".unity"
        unity.mkdir(parents=True)
        self.agent = SimpleNamespace(name="Cal", model="local", backend="codex")
        (unity / "agents.yaml").write_text(json.dumps(dict(agents=[vars(self.agent)])))
        self.spec = base / "trial.json"
        self.enterContext(patch.dict(os.environ, UNITY_TRIAL=str(self.spec), HOME=str(base)))
        self.settings(worker_call_limit=1)

    def settings(self, **kwargs):
        self.spec.write_text(json.dumps(dict(study="local", repository="repo", task="goal",
                                             condition="A", trial=1, **kwargs)))

    def test_all_commands_count_retries_once_and_share_the_limit_across_continuation(self):
        for command in validation._COMMANDS:
            with self.subTest(command=command):
                with measure.record(command, self.root, {}), measure.call(self.agent):
                    for outcome in ("failed", "success"):
                        measure.attempt(self.agent).finish(outcome)
                with self.assertRaisesRegex(core_spawn.ProviderLimit, "worker call limit"), \
                        measure.record(command, self.root, dict(continue_=True)), measure.call(self.agent):
                    self.fail("The worker started after the last call")
                self.assertIsNone(measure._call.get())
                record = publish.capture(self.root, command)
                self.assertEqual(record["controls"]["settings"]["worker_call_limit"], 1)
                self.assertEqual(record["attempt_statuses"], {"failed": 1, "success": 1})
                self.assertEqual(record["call_statuses"], {"returned": 1})
                self.assertEqual(len(record["invocations"]), 2)
                self.assertEqual(record["outcome"], "allowance")
                self.assertIsNone(record["cost_usd"])

    async def test_both_dispatch_paths_compete_for_one_call_and_cancellation_counts(self):
        async def cancel(*args, **kwargs):
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        hooks = AsyncMock()
        hooks.SpawnCleanupError = RuntimeError
        hooks._stop_requested = lambda cwd: False
        hooks._write_run_log = lambda *args: None
        args = (self.agent, "", "", self.root, {})
        with measure.record("prove", self.root, {}), patch.object(spawn, "_write_run_log"), \
                patch.object(spawn, "codex_spawner", side_effect=cancel) as start:
            results = await asyncio.gather(spawn.spawn(*args),
                core_spawn.spawn(hooks, None, None, "bump", *args), return_exceptions=True)
            self.assertIsInstance(results[0], asyncio.CancelledError)
            self.assertIsInstance(results[1], core_spawn.ProviderLimit)
            start.assert_awaited_once()
            hooks.codex_spawner.assert_not_awaited()
            with self.assertRaises(core_spawn.ProviderLimit), measure.call(self.agent):
                self.fail("A cancelled call released the reservation")
        self.assertEqual(publish.capture(self.root, "prove")["call_statuses"], {"cancelled": 1})

    def test_simultaneous_invocations_share_one_reservation(self):
        ready = Barrier(2, timeout=10)

        def worker():
            ready.wait()
            try:
                with measure.call(self.agent):
                    return "launched"
            except core_spawn.ProviderLimit as exc:
                return str(exc)

        with measure.record("create", self.root, {}):
            first = copy_context()
            with measure.record("create", self.root, dict(continue_=True)), ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(ctx.run, worker) for ctx in (first, copy_context())]
                self.assertCountEqual([f.result() for f in futures],
                                      ["launched", "The trial worker call limit is exhausted."])
        report = measure.report(self.root, "create")
        self.assertTrue(report["history_complete"])
        self.assertEqual(len(report["calls"]), 1)

    def test_invalid_and_changed_limits_do_not_start_a_trial(self):
        for value in (True, None, 0, -1, 1.5, "2"):
            self.settings(worker_call_limit=value)
            with self.subTest(limit=value), self.assertRaises(trial.TrialError), \
                    measure.record("prove", self.root, {}):
                self.fail("Invalid call limit")
        self.settings(worker_call_limit=1)
        with measure.record("prove", self.root, {}):
            pass
        for settings in ({}, dict(worker_call_limit=2)):
            self.settings(**settings)
            with self.assertRaises(trial.TrialError), measure.record("prove", self.root, dict(continue_=True)):
                self.fail("The call limit changed during continuation")

    def test_unfinished_call_remains_charged_after_interruption(self):
        with measure.record("verify", self.root, {}), measure.call(self.agent):
            path = measure._run.get().path
        path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:2]))
        with self.assertRaisesRegex(core_spawn.ProviderLimit, "exhausted"), \
                measure.record("verify", self.root, dict(continue_=True)), measure.call(self.agent):
            self.fail("An unfinished call was omitted")
        report = measure.report(self.root, "verify")
        self.assertFalse(report["history_complete"])
        self.assertEqual(report["calls"][0]["status"], "unfinished")

    def test_lost_records_or_failed_reservation_block_dispatch(self):
        self.settings(worker_call_limit=2)
        for command, damage in (("create", "ledger"), ("solve", "call"), ("verify", "partial")):
            with measure.record(command, self.root, {}), measure.call(self.agent):
                path = measure._run.get().path
            if damage == "ledger":
                (path.parent / "worker-calls.json").write_text('{"ids":[]}')
                self.assertFalse(measure.report(self.root, command)["history_complete"])
            elif damage == "call":
                path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
            else:
                path.write_bytes(path.read_bytes() + b"{")
            with self.subTest(damage=damage), self.assertRaises(core_spawn.ProviderLimit), \
                    measure.record(command, self.root, dict(continue_=True)), measure.call(self.agent):
                self.fail("A broken reservation was ignored")
        for target in ("_append", "_atomic_write"):
            with measure.record("prove", self.root, {}), patch.object(measure, target, side_effect=OSError), \
                    self.assertRaises(core_spawn.ProviderLimit), measure.call(self.agent):
                self.fail("The worker started before the reservation was saved")
            self.assertIsNone(measure._call.get())

    def test_an_uncapped_run_keeps_its_behavior(self):
        self.settings()
        with measure.record("prove", self.root, {}):
            for _ in range(3):
                with measure.call(self.agent):
                    pass
        self.assertFalse(list(self.root.rglob("worker-calls.json")))
        self.assertEqual(len(measure.report(self.root, "prove")["calls"]), 3)


def _capped(label, *, mixed=True, trial=1):
    row = _record(label, trial=trial)
    team = [dict(name=name, model=("Terra" if mixed and i < 2 else "Luna"), backend="codex",
                 strength=5, effort="high", endpoint_sha256=None, budget=None, is_primary=i == 0)
            for i, name in enumerate(["one", "two", "three", "four"])]
    roster = [dict(team[2], is_primary=True)] if label == "A" else team
    controls = row["controls"]
    controls.update(issues=["unknown_budget"], budget_usd=None)
    controls["settings"].update(worker_call_limit=12, roster=roster)
    return _seal(row)


class LimitComparisonTests(unittest.TestCase):
    def test_mixed_member_comparison_is_symmetric_and_preserves_worker_settings(self):
        for labels in ("AE", "EA"):
            effect, = publish.compare(_plan(labels), [_capped(label) for label in labels])["contrasts"]
            self.assertEqual(effect["basis"], "equal_calls")
            self.assertTrue(effect["mixed_team"])
            self.assertEqual(effect["confirmed"]["pairs"], 1)
            self.assertIsNone(effect["cost_usd"]["mean"])
        for key, value in (("name", "other"), ("model", "Terra"), ("strength", 2), ("effort", "low"),
                           ("backend", "other"), ("endpoint_sha256", "other"), ("budget", 4)):
            row = _capped("A")
            row["controls"]["settings"]["roster"][0][key] = value
            effect, = publish.compare(_plan(), [_seal(row), _capped("B")])["contrasts"]
            self.assertEqual(effect["confirmed"]["pairs"], 0, key)

    def test_call_limits_cannot_override_unmatched_controls(self):
        for key in ("missing", "unequal", "invalid", "checker", "unknown", "roster", "history"):
            left, right = _capped("B"), _capped("E")
            controls = right["controls"]
            settings = controls["settings"]
            if key == "missing":
                settings.pop("worker_call_limit")
            elif key == "unequal":
                settings["worker_call_limit"] += 1
            elif key == "invalid":
                settings["worker_call_limit"] = True
            elif key == "checker":
                controls["checker_sha256"] = None
            elif key == "roster":
                settings["roster"][0]["name"] = "other"
            elif key == "history":
                controls["issues"].append("incomplete_history")
            else:
                settings.pop("worker_call_limit")
                left["controls"]["settings"].pop("worker_call_limit")
            effect, = publish.compare(_plan("BE"), [_seal(left), _seal(right)])["contrasts"]
            self.assertEqual(effect["confirmed"]["pairs"], 0, key)
            self.assertTrue(effect["excluded"], key)

    def test_different_allowances_and_team_types_have_separate_estimates(self):
        records = []
        for label in "AB":
            records.extend([_record(label), _capped(label, trial=2), _capped(label, trial=3, mixed=False)])
        effects = publish.compare(_plan(trials=3), records)["contrasts"]
        self.assertEqual({(r["basis"], r["mixed_team"], r["confirmed"]["pairs"]) for r in effects},
                         {("equal_dollars", False, 1), ("equal_calls", True, 1), ("equal_calls", False, 1)})

    def test_bump_requires_current_matching_inputs_even_for_two_legacy_records(self):
        plan = dict(_plan(), command="bump")
        for first, second in ((None, None), (None, "a"), ("a", "b")):
            records = []
            for label, value in zip("AB", (first, second)):
                row = _record(label, command="bump")
                if value:
                    row["controls"]["settings"]["bump_inputs"] = value * 64
                records.append(_seal(row))
            effect, = publish.compare(plan, records)["contrasts"]
            self.assertEqual(effect["confirmed"]["pairs"], 0)
            self.assertTrue(effect["excluded"])
