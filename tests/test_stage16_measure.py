"""Check stop reasons and controller decisions with local workers."""

import asyncio
import json
import unittest
from unittest.mock import patch

import asyncclick as click
import claude_agent_sdk

import test_stage15_budget as budget
import test_provider_limits as provider
import test_trial_limits as limits
from unity import cli, measure
from unity.core import spawn


def fixture(test, case):
    """Use a temporary project. Keep the original local substitutes."""
    example = case()
    example.enterContext = test.enterContext
    example.setUp()
    return example


class LimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.case = fixture(self, budget.CostRecoveryTests)

    def report(self):
        return measure.report(self.case.root, "prove")

    async def test_provider_quota_and_session_allowance_are_distinct(self):
        case = self.case
        for code, expected in (("insufficient_quota", "quota"), ("usageLimitExceeded", "quota"),
                               ("error_max_budget_usd", "allowance"), ("sessionBudgetExceeded", "allowance")):
            with self.subTest(code=code), self.assertRaises(spawn.ProviderLimit), \
                    measure.record("prove", case.root, {}), measure.call(None):
                measure.attempt(None)
                spawn.check_quota("private response", code)
            report = self.report()
            self.assertEqual(report["outcome"], expected)
            for key in ("calls", "attempts"):
                self.assertEqual(report[key][0]["status"], expected)
                self.assertEqual(report[key][0]["provider_outcome"], expected)
            self.assertNotIn("private response", str(report))

    async def test_exhausted_budget_stops_before_another_attempt(self):
        await self.case.invoke(("A", 10))
        with self.assertRaises(spawn.ProviderLimit):
            await self.case.invoke(("A", 0), resume=True)
        report = self.report()
        self.assertEqual(report["outcome"], "allowance")
        self.assertEqual(report["calls"][-1]["status"], "allowance")
        self.assertEqual(len(report["attempts"]), 1)
        self.assertEqual(self.case.limits, [10])

    async def test_unknown_charge_and_lost_receipt_are_accounting_errors(self):
        with self.assertRaises(spawn.ProviderLimit):
            await self.case.invoke(("A", None))
        report = self.report()
        self.assertEqual(report["outcome"], "accounting")
        self.assertEqual(report["attempts"][0]["status"], "accounting")
        self.assertIsNone(report["cost_usd"])
        (self.case.directory() / "claude-budget.json").unlink()
        with self.assertRaises(spawn.ProviderLimit):
            await self.case.invoke(("A", 0), resume=True)
        self.assertEqual(self.report()["outcome"], "accounting")
        self.assertEqual(self.case.limits, [10])

    async def test_charge_write_failure_blocks_a_call_without_provider_quota(self):
        with patch.object(spawn, "_atomic_write", side_effect=OSError), self.assertRaises(spawn.ProviderLimit):
            await self.case.invoke(("A", 0))
        self.assertEqual(self.report()["outcome"], "accounting")
        self.assertEqual(self.case.limits, [])

    async def test_timeout_and_missing_response_keep_the_provider_detail(self):
        for code, expected in (("timeout", "timeout"), ("none", "invalid_response")):
            async def query(**options):
                if code == "timeout":
                    raise TimeoutError
                if code != "none":
                    yield budget.ResultMessage(1)

            with self.subTest(code=code), patch.object(claude_agent_sdk, "query", query), \
                    self.assertRaises(spawn.ProviderLimit):
                await self.case.invoke(("A", 0))
            report = self.report()
            self.assertEqual(report["outcome"], "accounting")
            for key in ("calls", "attempts"):
                self.assertEqual(report[key][0]["status"], "accounting")
                self.assertEqual(report[key][0]["provider_outcome"], expected)

    async def test_quota_and_missing_cost_keep_both_causes(self):
        async def query(**options):
            yield provider.ResultMessage(None, is_error=True, result="insufficient_quota")

        with patch.object(claude_agent_sdk, "query", query), self.assertRaises(spawn.ProviderLimit):
            await self.case.invoke(("A", 0))
        report = self.report()
        self.assertEqual(report["outcome"], "accounting")
        for key in ("calls", "attempts"):
            self.assertEqual(report[key][0]["status"], "accounting")
            self.assertEqual(report[key][0]["provider_outcome"], "quota")
        with self.assertRaises(spawn.ProviderLimit):
            await self.case.invoke(("A", 0), resume=True)
        self.assertEqual(self.case.limits, [])

    async def test_direct_provider_session_keeps_the_attempt_detail(self):
        async def run(continue_):
            measure.attempt(None)
            spawn._require_claude_result(None, 0)

        with self.assertRaises(spawn.ProviderLimit):
            await spawn.budgeted_command("prove", run)(continue_=False)
        report = self.report()
        self.assertEqual(report["outcome"], "accounting")
        self.assertEqual(report["calls"], [])
        self.assertEqual(report["attempts"][0]["provider_outcome"], "invalid_response")


class ReservationTests(unittest.TestCase):
    def test_damaged_worker_count_stops_before_dispatch(self):
        case = fixture(self, limits.WorkerLimitTests)
        with measure.record("solve", case.root, {}), measure.call(case.agent):
            path = measure._run.get().path
        (path.parent / "worker-calls.json").write_text('{"ids":[]}')
        with self.assertRaises(spawn.ProviderLimit), measure.record("solve", case.root, dict(continue_=True)), \
                measure.call(case.agent):
            self.fail("A broken count must stop the worker")
        report = measure.report(case.root, "solve")
        self.assertEqual(report["outcome"], "accounting")
        self.assertEqual(len(report["calls"]), 1)
        self.assertFalse(report["history_complete"])

    def test_failed_reservation_write_keeps_the_terminal_record_readable(self):
        case = fixture(self, limits.WorkerLimitTests)
        with self.assertRaises(spawn.ProviderLimit), measure.record("solve", case.root, {}), \
                patch.object(measure, "_append", side_effect=OSError), measure.call(case.agent):
            self.fail("The call record was not saved")
        report = measure.report(case.root, "solve")
        self.assertEqual(report["outcome"], "accounting")
        self.assertEqual(report["calls"], [])


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = fixture(self, budget.CostRecoveryTests).root

    async def test_all_six_decisions_survive_in_the_common_measurements(self):
        for command in ("create", "verify"):
            for terminal, error, outcome in (
                ("accepted", None, "completed"),
                ("rejected", cli._ReviewExit("rejected", "private"), "rejected"),
                ("blocked", FileNotFoundError(2, "private", "lake"), "blocked"),
                ("exhausted", cli._ReviewExit("exhausted", "private"), "exhausted"),
                ("stopped", cli._ReviewExit("stopped", "private"), "stopped"),
                ("failed", ValueError("private"), "failed"),
                ("blocked", spawn.ProviderLimit("private"), "quota"),
                ("stopped", asyncio.CancelledError(), "cancelled"),
            ):
                with self.subTest(command=command, terminal=terminal, outcome=outcome), \
                        patch.object(cli, "_run_reviewed", side_effect=error), \
                        patch.object(measure, "_snapshot", return_value=dict(result=dict(approved=not error))):
                    async def run():
                        with measure.record(command, self.root, {}):
                            await cli._run(command, False)
                    if error is not None:
                        with self.assertRaises((click.ClickException, asyncio.CancelledError)):
                            await run()
                    else:
                        await run()
                    record = self.root / ".unity" / f"{command}-result.json"
                    self.assertEqual(json.loads(record.read_text())["outcome"], terminal)
                    report = measure.report(self.root, command)
                    for row in (report, report["invocations"][-1]):
                        self.assertEqual(row["terminal_outcome"], terminal)
                        self.assertEqual(row["outcome"], outcome)
                    self.assertNotIn("private", str(report))

    async def test_missing_approval_never_becomes_success_or_a_stale_continuation(self):
        with patch.object(cli, "_run_reviewed"), measure.record("create", self.root, {}):
            await cli._run("create", False)
        with self.assertRaises(ValueError), measure.record("create", self.root, dict(continue_=True)):
            raise ValueError
        report = measure.report(self.root, "create")
        earlier, current = report["invocations"]
        self.assertEqual(earlier["terminal_outcome"], "accepted")
        self.assertEqual(earlier["outcome"], "returned")
        self.assertEqual(report["outcome"], "failed")
        self.assertNotIn("terminal_outcome", current)
        self.assertNotIn("terminal_outcome", report)
