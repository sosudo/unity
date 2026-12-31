"""Check the Claude allowance with simulated local sessions. Do not contact a provider."""

from contextlib import chdir
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import claude_agent_sdk

from unity import measure, spawn
from unity.config import Agent
from unity.core import spawn as core


class ResultMessage:
    def __init__(self, amount):
        self.is_error, self.result, self.total_cost_usd = False, "ok", amount


class CostRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        """Keep the charges, trial files and worker output inside one local project."""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.logs = self.root / ".unity/logs"
        self.logs.mkdir(parents=True)
        self.ledger = self.logs / "prove-budget.json"
        self.limits = []
        self.enterContext(patch.object(spawn, "_log"))
        self.enterContext(patch.dict(spawn._last_run_stats, {}, clear=True))

        async def query(*, prompt, options):
            self.limits.append(options.max_budget_usd)
            yield ResultMessage(self.charge)

        self.enterContext(patch.object(claude_agent_sdk, "query", query))

    async def invoke(self, *requests, resume=False, budget=10, command="prove"):
        """Use a separate measured call for each request."""
        async def run(continue_):
            for name, amount in requests:
                self.charge = amount
                agent = Agent(name, "test", "", "claude_code", 1, None, None, None, budget, True)
                with measure.call(agent):
                    await spawn.claude_spawner(agent, "test", "task", self.root, {})
        await core.budgeted_command(command, run)(continue_=resume)

    def directory(self):
        return measure._directory(self.root, "prove")

    async def test_deleted_ledger_restores_each_agent_across_continuations(self):
        """Use reported cumulative charges once for each session."""
        await self.invoke(("A", 2.5), ("B", 7))
        await self.invoke(("A", 3), resume=True)
        self.ledger.unlink()
        await self.invoke(("A", 1.5), ("B", 3), resume=True)
        self.assertEqual(self.limits, [10, 10, 7.5, 4.5, 3])
        self.ledger.unlink()
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("B", 1), resume=True)
        self.assertEqual(len(self.limits), 5)

    async def test_missing_entry_and_reduced_total_cannot_give_a_new_allowance(self):
        """Restore omitted agents and compare the charges before the next request."""
        await self.invoke(("A", 8), ("B", 5))
        self.ledger.write_text('{"B":"5"}')
        await self.invoke(("A", 1), resume=True)
        self.ledger.write_text('{"A":"1","B":"5"}')
        await self.invoke(("A", 1), resume=True)
        self.assertEqual(self.limits, [10, 10, 2, 1])

    async def test_original_cap_applies_after_an_increase_or_removal(self):
        """A roster change cannot increase the remaining allowance."""
        await self.invoke(("A", 7))
        await self.invoke(("A", 1), resume=True, budget=100)
        self.ledger.unlink()
        await self.invoke(("A", 1), resume=True, budget=None)
        await self.invoke(("A", 0.5), resume=True, budget=9.5)
        await self.invoke(("A", 0.5), resume=True, budget=None)
        self.assertEqual(self.limits, [10, 3, 2, 0.5, 0.5])
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("A", 1), resume=True, budget=None)
        await self.invoke(("A", 1), budget=20)
        self.assertEqual(self.limits[-1], 20)

    async def test_incomplete_history_cannot_restore_a_missing_ledger(self):
        """An incomplete invocation gives no evidence for the full charge."""
        await self.invoke(("A", 8))
        self.ledger.unlink()
        path = next(self.directory().glob("*.jsonl"))
        path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("A", 1), resume=True)
        self.assertEqual(self.limits, [10])

    async def test_lost_invocation_cannot_reduce_the_total(self):
        """A missing log can leave a series of complete but insufficient records."""
        await self.invoke(("A", 3))
        await self.invoke(("A", 5), resume=True)
        self.ledger.unlink()
        max(self.directory().glob("*.jsonl")).unlink()
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("A", 1), resume=True)
        self.assertEqual(self.limits, [10, 7])

    async def test_missing_ledger_and_unknown_last_charge_block_a_request(self):
        """Do not treat an unknown session charge as zero."""
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("A", None))
        self.ledger.unlink()
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("A", 1), resume=True)
        self.assertEqual(self.limits, [10])

    async def test_earlier_run_cannot_supply_the_receipt(self):
        """Keep the allowance specific to the original run."""
        await self.invoke(("A", 1))
        old = self.directory() / "claude-budget.json"
        await self.invoke(("A", 7))
        current = self.directory() / old.name
        current.write_bytes(old.read_bytes())
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("A", 1), resume=True)
        self.assertEqual(self.limits, [10, 10])

    async def test_lost_latest_log_cannot_resume_an_earlier_allowance(self):
        """Reject a valid earlier receipt if the newest invocation is missing."""
        await self.invoke(("A", 1))
        earlier = self.directory()
        await self.invoke(("A", 10))
        latest = self.directory()
        (latest / (latest.name + ".jsonl")).unlink()
        self.assertEqual(self.directory(), earlier)
        for budget in (10, None):
            with self.assertRaises(core.ProviderLimit):
                await self.invoke(("A", 1), resume=True, budget=budget)
        self.assertEqual(self.limits, [10, 10])
        self.assertEqual(json.loads(self.ledger.read_bytes()), {"A": "10"})

    async def test_missing_limit_record_blocks_a_higher_limit(self):
        """A prior charge alone cannot establish the original cap."""
        await self.invoke(("A", 5))
        (self.directory() / "claude-budget.json").unlink()
        for limit in (100, None):
            with self.assertRaises(core.ProviderLimit):
                await self.invoke(("A", 1), resume=True, budget=limit)
        self.assertEqual(self.limits, [10])

    async def test_loss_of_both_cost_files_cannot_remove_a_limit(self):
        """Use the lock to identify a run that had a limit."""
        await self.invoke(("A", 5))
        (self.directory() / "claude-budget.json").unlink()
        self.ledger.unlink()
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("A", 1), resume=True, budget=None)
        self.assertEqual(self.limits, [10])

    async def test_a_new_unlimited_run_can_continue_after_a_limited_run(self):
        """Ignore an earlier run's record when the current run has no limit."""
        await self.invoke(("A", 5))
        await self.invoke(("A", None), budget=None)
        await self.invoke(("A", None), resume=True, budget=None)
        self.assertEqual(self.limits, [10, None, None])
        self.assertFalse((self.directory() / "claude-budget.json").exists())

    async def test_damaged_receipt_cannot_increase_the_limit(self):
        """Reject an increase to the original recorded limit."""
        await self.invoke(("A", 5))
        path = self.directory() / "claude-budget.json"
        record = json.loads(path.read_bytes())
        record["limits"]["A"] = "100"
        path.write_text(json.dumps(record))
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("A", 1), resume=True, budget=100)
        self.assertEqual(self.limits, [10])

    async def test_old_saved_run_without_a_cost_history_cannot_spend(self):
        """Distinguish old saved work from a new project."""
        (self.root / ".unity/state.json").write_text('{"command":"prove","phase":"proving"}')
        with self.assertRaises(core.ProviderLimit):
            await self.invoke(("A", 1), resume=True)
        self.assertEqual(self.limits, [])

    async def test_an_ordinary_unlimited_agent_needs_no_receipt(self):
        """Keep the existing unlimited behavior for a separate agent."""
        await self.invoke(("A", 2))
        await self.invoke(("B", None), resume=True, budget=None)
        await self.invoke(("A", 1), resume=True)
        self.assertEqual(self.limits, [10, None, 8])
        self.assertEqual(json.loads(self.ledger.read_text()), {"A": "3"})
