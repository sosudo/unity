"""Check the provider limits with local SDK substitutes."""

import asyncio
from contextlib import chdir
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import claude_agent_sdk
from asyncclick.testing import CliRunner

from unity import cli, orchestrator, spawn
from unity.autoformalize import autoformalize_spawn
from unity.config import Agent
from unity.core import spawn as core


class ResultMessage:
    def __init__(self, cost, *, is_error=False, result=""):
        self.is_error = is_error
        self.result = result
        self.total_cost_usd = cost
        self.num_turns = 1


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        (self.root / ".unity").mkdir()
        self.agent = Agent("A", "fixture", "", "claude_code", 1, None, None, None, 1, True)
        self.limits = []
        self.messages = []
        self.enterContext(patch.object(spawn, "_log"))
        self.enterContext(patch.dict(spawn._last_run_stats, {}, clear=True))

        async def query(*, prompt, options):
            self.limits.append(options.max_budget_usd)
            yield self.messages.pop(0)

        self.enterContext(patch.object(claude_agent_sdk, "query", query))

    async def invoke(self, requests, *, resume=False, command="prove"):
        async def run(continue_):
            for name, cost in requests:
                self.agent.name = name
                self.messages.append(ResultMessage(cost))
                await spawn.claude_spawner(self.agent, "test", "task", self.root, {})
        await core.budgeted_command(command, run)(continue_=resume)

    async def test_charge_repeated_calls_and_resume_by_command_and_agent(self):
        await self.invoke([("A", 0.3), ("B", 0.8), ("A", 0.6)])
        await self.invoke([("A", 0.1), ("B", 0.2)], resume=True)
        with self.assertRaisesRegex(core.ProviderLimit, "budget"):
            await self.invoke([("A", 0)], resume=True)
        self.messages.clear()
        await self.invoke([("A", 0)], resume=True, command="solve")
        await self.invoke([("A", 0)])
        self.assertEqual(self.limits, [1, 1, 0.7, 0.1, 0.2, 1, 1])

    async def test_cli_preserves_the_allowance_across_ordinary_and_continued_runs(self):
        async def worker(*args, **kwargs):
            self.messages.append(ResultMessage(0.4))
            await spawn.claude_spawner(self.agent, "test", "task", self.root, {})

        with patch.object(cli, "_run", worker):
            for args in (["create"], ["create", "--continue"], ["verify", "--continue"], ["create"]):
                result = await CliRunner().invoke(cli.cli, args)
                self.assertEqual(result.exit_code, 0, (result.output, result.exception))
        self.assertEqual(self.limits, [1, 0.6, 1, 1])
        self.assertIsNone(core._budget.get())

    async def test_corrupt_or_negative_history_cannot_restore_the_allowance(self):
        await self.invoke([("A", 0.6)])
        ledger = self.root / ".unity/logs/prove-budget.json"
        for invalid in ('{"A":-1}', "[]", "{", '{"A":"NaN"}'):
            ledger.write_text(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(core.ProviderLimit):
                await self.invoke([("A", 0)], resume=True)
            self.assertEqual(ledger.read_text(), invalid)
        self.assertEqual(self.limits, [1])

    async def test_unknown_cost_blocks_resume_before_contacting_the_provider(self):
        with self.assertRaisesRegex(core.ProviderLimit, "cost"):
            await self.invoke([("A", None)])
        with self.assertRaisesRegex(core.ProviderLimit, "cost"):
            await self.invoke([("A", 0)], resume=True)
        self.assertEqual(self.limits, [1])

    async def test_a_retry_uses_only_the_unspent_amount(self):
        async def query(*, prompt, options):
            self.limits.append(options.max_budget_usd)
            yield ResultMessage(0.3)
            if len(self.limits) == 1:
                raise OSError("stream interrupted after the cost report")

        with patch.object(claude_agent_sdk, "query", query), \
                patch.object(spawn, "_retry_sleep", return_value=0), \
                patch.object(spawn, "_give_up", return_value=False):
            await self.invoke([("A", 0)])
        self.messages.clear()
        await self.invoke([("A", 0.4)], resume=True)
        self.assertEqual(self.limits, [1, 0.7, 0.4])

    async def test_unknown_cost_stops_before_the_first_retry(self):
        async def query(*, prompt, options):
            self.limits.append(options.max_budget_usd)
            raise OSError("connection lost")
            yield

        with patch.object(claude_agent_sdk, "query", query), \
                patch.object(spawn, "_give_up", return_value=True) as retry:
            with self.assertRaisesRegex(core.ProviderLimit, "cost"):
                await self.invoke([("A", 0)])
            retry.assert_not_called()
        self.assertEqual(self.limits, [1])

    async def test_unlimited_agent_needs_no_cost_record(self):
        self.agent.budget = None
        await self.invoke([("A", None), ("A", None)])
        self.assertEqual(self.limits, [None, None])
        self.assertEqual(list((self.root / ".unity").iterdir()), [])

    async def test_failed_result_consumes_its_reported_cost(self):
        self.messages.append(ResultMessage(0.75, is_error=True, result="partial"))

        async def failed(continue_):
            await spawn.claude_spawner(self.agent, "test", "task", self.root, {})

        with self.assertRaisesRegex(core.FailedTurn, "Claude"):
            await core.budgeted_command("prove", failed)(continue_=False)
        await self.invoke([("A", 0)], resume=True)
        self.assertEqual(self.limits, [1, 0.25])

    async def test_correction_turns_charge_only_the_cumulative_cost(self):
        client = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(), query=AsyncMock())
        totals = iter((0.25, 0.6))

        async def response():
            yield ResultMessage(next(totals))

        client.receive_response = response

        async def correct(continue_):
            await autoformalize_spawn.claude_spawner(
                self.agent, "test", "task", self.root, {},
                on_normal_completion=AsyncMock(side_effect=["repair", None]))

        await self.invoke([("A", 0.1)], command="autoformalize")
        with patch.object(claude_agent_sdk, "ClaudeSDKClient", return_value=client) as constructor:
            await core.budgeted_command("autoformalize", correct)(continue_=True)
        self.assertEqual(constructor.call_args.kwargs["options"].max_budget_usd, 0.9)
        self.assertEqual(client.query.await_count, 2)
        client.disconnect.assert_awaited_once()
        await self.invoke([("A", 0)], command="autoformalize", resume=True)
        self.assertEqual(self.limits, [1, 0.3])

    async def test_no_correction_after_exhaustion(self):
        async def response():
            yield ResultMessage(1)

        client = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(), query=AsyncMock(),
                                 receive_response=response)

        async def correct(continue_):
            await autoformalize_spawn.claude_spawner(
                self.agent, "test", "task", self.root, {},
                on_normal_completion=AsyncMock(side_effect=["repair", None]))

        with patch.object(claude_agent_sdk, "ClaudeSDKClient", return_value=client):
            with self.assertRaisesRegex(core.ProviderLimit, "budget"):
                await core.budgeted_command("autoformalize", correct)(continue_=False)
        client.query.assert_awaited_once()
        client.disconnect.assert_awaited_once()

    async def test_failed_billing_stops_without_a_transport_retry(self):
        self.messages.append(ResultMessage(0, is_error=True, result="insufficient_quota"))
        with patch.object(spawn, "_give_up", return_value=True) as retry:
            with self.assertRaisesRegex(core.ProviderLimit, "quota"):
                await self.invoke([("A", 0)])
        retry.assert_not_called()

    async def test_concurrent_calls_cannot_spend_the_same_budget(self):
        async def first(continue_):
            with self.assertRaisesRegex(core.ProviderLimit, "lock"):
                core._reserve(self.agent, SimpleNamespace())
        async def outer(continue_):
            core._reserve(self.agent, SimpleNamespace())
            await core.budgeted_command("prove", first)(continue_=True)
        await core.budgeted_command("prove", outer)(continue_=False)
        self.assertFalse(self.limits)

    async def test_interruption_keeps_the_reservation(self):
        start = asyncio.Event()

        async def blocked(*, prompt, options):
            start.set()
            await asyncio.Event().wait()
            yield ResultMessage(0)

        with patch.object(claude_agent_sdk, "query", blocked):
            task = asyncio.create_task(self.invoke([("A", 0)]))
            try:
                await asyncio.wait_for(start.wait(), 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        with self.assertRaisesRegex(core.ProviderLimit, "cost"):
            await self.invoke([("A", 0)], resume=True)
        self.assertFalse(self.limits)


class QuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_review_requires_a_successful_end_of_turn_from_each_provider(self):
        async def empty_stream(*args, **kwargs):
            for event in ():
                yield event

        async def run(continue_):
            return await spawn.spawn(agent, "test", "task", root, {})

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        (root / ".unity").mkdir()
        self.enterContext(patch.object(spawn, "_write_run_log"))
        self.enterContext(patch.object(spawn, "_give_up", return_value=True))
        self.enterContext(patch.object(claude_agent_sdk, "query", empty_stream))
        self.enterContext(patch.object(spawn, "_codex_notifications", empty_stream))
        self.enterContext(patch.object(spawn, "_write_codex_config", return_value=None))
        self.enterContext(patch.object(spawn, "_write_codex_agents"))
        client = SimpleNamespace(thread_start=AsyncMock(return_value=SimpleNamespace(turn=AsyncMock())),
                                 close=AsyncMock())
        self.enterContext(patch("openai_codex.AsyncCodex", return_value=client))
        self.enterContext(patch("shutil.which", return_value="/test/agy"))
        for command in ("create", "verify"):
            for backend, lines, rc in [
                ("claude_code", [], 0), ("codex", [], 0), ("antigravity", [b""], 0),
                ("antigravity", [b'{"event":"result","result":{"status":"SUCCESS","response":"ok"}}', b""], 1),
            ]:
                agent = Agent("critic", "fixture", "", backend, 1, None, None, None, None, True)
                proc = SimpleNamespace(stdout=SimpleNamespace(readline=AsyncMock(side_effect=lines)),
                                       returncode=rc, wait=AsyncMock(return_value=rc))
                with self.subTest(command=command, backend=backend, rc=rc), \
                        patch.object(asyncio, "create_subprocess_exec", return_value=proc), \
                        self.assertRaises(core.FailedTurn):
                    await core.budgeted_command(command, run)(continue_=False)

    async def test_quota_and_rate_limit_have_different_outcomes(self):
        for message, code in [
            ("Quota exceeded. Check your billing details.", ""),
            ("", "project_spend_limit_exceeded"), ("", "insufficient_quota"),
        ]:
            with self.subTest(code=code), self.assertRaises(core.ProviderLimit):
                core.check_quota(message, code)
        core.check_quota("Rate limit reached for tokens per minute.", "rate_limit_exceeded")
        core.check_quota("Quota exceeded for requests per minute.", "rate_limit_exceeded")
        with self.assertRaises(core.ProviderLimit):
            core.codex_outcome("error", SimpleNamespace(error=SimpleNamespace(
                message="Limit", codex_error_info=SimpleNamespace(root="sessionBudgetExceeded"))), "")
        success, failed, _ = core.codex_outcome("error", SimpleNamespace(will_retry=True), "")
        self.assertFalse(success or failed)
        success, failed, _ = core.codex_outcome("turn/completed", SimpleNamespace(
            turn=SimpleNamespace(status="completed")), "")
        self.assertTrue(success)
        self.assertFalse(failed)

    async def test_codex_billing_failure_does_not_retry_or_publish_partial_text(self):
        agent = Agent("worker", "test", "", "codex", 1, None, None, None, None, False)
        error = SimpleNamespace(code="insufficient_quota", message="quota exhausted")
        for method, payload in [
            ("error", SimpleNamespace(error=error)),
            ("turn/completed", SimpleNamespace(turn=SimpleNamespace(status="failed", error=error))),
        ]:
            async def notes(*args):
                yield SimpleNamespace(method="item/completed", payload=SimpleNamespace(
                    item=SimpleNamespace(root=SimpleNamespace(type="agentMessage", text="partial"))))
                yield SimpleNamespace(method=method, payload=payload)

            client = SimpleNamespace(thread_start=AsyncMock(return_value=SimpleNamespace(turn=AsyncMock())),
                                     close=AsyncMock())
            with self.subTest(method=method), tempfile.TemporaryDirectory() as directory, \
                    patch.object(spawn.tempfile, "mkdtemp", return_value=directory), \
                    patch("openai_codex.AsyncCodex", return_value=client), \
                    patch.object(spawn, "_write_codex_config", return_value=None), \
                    patch.object(spawn, "_write_codex_agents"), \
                    patch.object(spawn, "_codex_notifications", notes), \
                    patch.object(spawn, "_log"), \
                    patch.object(spawn, "_give_up", return_value=True) as retry:
                with self.assertRaisesRegex(core.ProviderLimit, "quota"):
                    await spawn.codex_spawner(agent, "test", "task", Path(directory), {})
                retry.assert_not_called()
                client.close.assert_awaited_once()

    async def test_primary_dispatch_propagates_provider_limit(self):
        agent = SimpleNamespace(name="critic")
        roster = SimpleNamespace(agents=[agent], primary=agent)
        with patch.object(orchestrator, "stop_requested", return_value=False), \
             patch.object(orchestrator, "load_prompt", return_value=""), \
             patch.object(orchestrator.library, "library_context", return_value=""), \
             patch.object(orchestrator.library, "library_subagents", return_value=[]), \
             patch("unity.config.find_unity_dir", return_value=None), \
             patch.object(orchestrator, "_preamble", return_value=""), \
             patch.object(orchestrator, "spawn", new_callable=AsyncMock,
                          side_effect=core.ProviderLimit("quota")) as launch:
            with self.assertRaises(core.ProviderLimit):
                await orchestrator.dispatch([agent], roster, "", "", Path("/unused"), {}, icrl_enabled=False)
        launch.assert_awaited_once()

    async def test_failed_critic_cannot_silently_end_a_dispatch(self):
        agent = SimpleNamespace(name="critic")
        roster = SimpleNamespace(agents=[agent], primary=agent)
        with patch.object(orchestrator, "_preamble", return_value=""), \
             patch.object(orchestrator.library, "library_context", return_value=""), \
             patch.object(orchestrator.library, "library_subagents", return_value=[]), \
             patch.object(orchestrator, "spawn", side_effect=core.FailedTurn("partial output")):
            with self.assertRaises(core.FailedTurn):
                await orchestrator.dispatch([agent], roster, "", "", Path("/unused"), {}, icrl_enabled=False)
