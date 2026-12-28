"""Check local session selection and worker outcomes with simulated provider streams."""

import asyncio
import io
import json
import tempfile
import unittest
from contextlib import ExitStack, chdir, redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import asyncclick as click
import claude_agent_sdk
import openai_codex

from unity import interactive, measure, spawn
from unity.autoformalize import autoformalize_spawn
from unity.config import Agent
from unity.core import schedule, spawn as core


def agent(backend):
    return Agent("worker", "model", "", backend, 1, None, None, None, None, True)


class ResultMessage(NS):
    """Give the simulated result the name that the Claude SDK uses."""


class InteractiveTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_selected_provider_can_start(self):
        with patch.object(interactive, "_claude_session") as claude, \
                patch.object(interactive, "_codex_session") as codex, redirect_stdout(io.StringIO()):
            for backend in ("antigravity", "unknown"):
                with self.assertRaisesRegex(click.ClickException, "Unsupported interactive backend"):
                    await interactive.run_interactive(agent(backend), "system", Path.cwd(), {})
            for backend, session in (("claude_code", claude), ("codex", codex)):
                worker = agent(backend)
                await interactive.run_interactive(worker, "system", Path.cwd(), {})
                session.assert_awaited_once_with(worker, "system", Path.cwd(), {}, ())

    async def test_custom_endpoint_never_receives_an_official_login(self):
        worker = agent("codex")
        worker.api_key = "private"
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(interactive, "_write_codex_config", return_value="fixture"), \
                patch.object(interactive, "_write_codex_agents"), \
                patch.object(interactive, "_read_user", return_value="exit"), \
                patch.object(tempfile, "mkdtemp", return_value=directory):
            for endpoint in ("https://example.invalid", None):
                worker.base_url = endpoint
                client = NS(thread_start=AsyncMock(), login_api_key=AsyncMock(), close=AsyncMock())
                with patch.object(openai_codex, "AsyncCodex", return_value=client):
                    await interactive._codex_session(worker, "system", Path(directory), {}, ())
                self.assertEqual(client.login_api_key.await_count, int(endpoint is None))
                client.close.assert_awaited_once()


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(directory))
        self.root = Path.cwd()
        (self.root / ".unity").mkdir()
        self.enterContext(redirect_stdout(io.StringIO()))

    async def call(self, hooks, backend, mode, *, budget=None):
        worker = agent(backend)
        worker.budget = budget
        text = "" if mode == "empty_success" else "response"
        if mode == "malformed":
            text = ["bad"]
        if mode == "quoted":
            text = "insufficient_quota"
        client = NS(thread_start=AsyncMock(return_value=NS(turn=AsyncMock())), close=AsyncMock())
        errors = {"timeout": TimeoutError, "interrupted": asyncio.CancelledError,
                  "worker_crash": OSError}

        def begin():
            if mode in errors:
                raise errors[mode]("private diagnostic")

        async def query(**kwargs):
            begin()
            if mode != "incomplete":
                yield ResultMessage(is_error=mode in {"quota", "rejected"}, result=text,
                                    errors=["insufficient_quota"] if mode == "quota" else [],
                                    num_turns=1, total_cost_usd=0.25)

        async def notes(*args):
            begin()
            yield NS(method="item/completed", payload=NS(item=NS(root=NS(type="agentMessage", text=text))))
            if mode == "quota":
                yield NS(method="error", payload=NS(error=NS(code="insufficient_quota")))
            if mode == "contradiction":
                yield NS(method="error", payload=NS(will_retry=False))
            if mode != "incomplete":
                status = "failed" if mode == "rejected" else "completed"
                yield NS(method="turn/completed", payload=NS(turn=NS(status=status)))

        async def process(*args, **kwargs):
            result = {"response": text}
            if mode != "incomplete":
                result["status"] = "FAILURE" if mode in {"rejected", "quota"} else "SUCCESS"
            if mode == "quota":
                result["error"] = {"code": "QUOTA_EXHAUSTED"}
            rc = 9 if mode in {"exit", "stderr"} else 0
            stderr = asyncio.StreamReader()
            if mode == "stderr":
                stderr.feed_data(b"insufficient_quota")
            stderr.feed_eof()

            async def lines():
                begin()
                if mode == "error_event":
                    yield b'{"event":"error","error":{"code":"billing_hard_limit"}}'
                yield json.dumps({"event": "result", "result": result}).encode()
                yield b""

            return NS(stdout=NS(readline=lines().__anext__), stderr=stderr,
                      returncode=rc, wait=AsyncMock(return_value=rc))

        with ExitStack() as stack:
            for obj, key, value in (
                (tempfile, "mkdtemp", lambda **kw: str(self.root)),
                (hooks, "_write_codex_config", lambda *a, **kw: None),
                (hooks, "_write_codex_agents", lambda *a: None),
                (hooks, "_codex_notifications", notes),
                (hooks, "_log", lambda *a: None),
                (claude_agent_sdk, "query", query),
                (openai_codex, "AsyncCodex", lambda **kw: client),
                (asyncio, "create_subprocess_exec", process),
            ):
                stack.enter_context(patch.object(obj, key, value))
            stack.enter_context(patch("shutil.which", return_value="/fixture/agy"))
            retry = stack.enter_context(patch.object(hooks, "_give_up", return_value=True))
            result = None
            try:
                result = await hooks.spawn(worker, "system", "private task", self.root, {},
                                           log_context={"task_id": mode})
            except (Exception, asyncio.CancelledError) as exc:
                result = exc
            if mode in {"quota", "stderr", "error_event"}:
                self.assertIsInstance(result, core.ProviderLimit)
                retry.assert_not_called()
            if backend == "codex":
                args = client.thread_start.await_args.kwargs
                self.assertEqual(args["approval_mode"], openai_codex.ApprovalMode.deny_all)
                self.assertEqual(args["sandbox"], openai_codex.Sandbox.full_access)
                client.close.assert_awaited_once()
            return result

    async def test_both_dispatchers_record_the_eight_outcomes_without_response_text(self):
        modes = {"success": "success", "empty_success": "empty_success", "rejected": "rejected",
                 "quota": "quota", "timeout": "timeout", "incomplete": "invalid_response",
                 "malformed": "invalid_response", "interrupted": "interrupted", "worker_crash": "worker_crash",
                 "quoted": "success"}
        expected = []

        async def run(continue_):
            for hooks in (spawn, autoformalize_spawn):
                for backend in ("claude_code", "codex", "antigravity"):
                    cases = modes.copy()
                    if backend == "codex":
                        cases["contradiction"] = "rejected"
                    if backend == "antigravity":
                        cases.update(exit="worker_crash", stderr="quota", error_event="quota")
                    for mode, outcome in cases.items():
                        with self.subTest(hooks=hooks, backend=backend, mode=mode):
                            expected.append(outcome)
                            result = await self.call(hooks, backend, mode)
                            if outcome == "success":
                                self.assertEqual(result, "insufficient_quota" if mode == "quoted" else "response")
                            elif outcome == "empty_success":
                                self.assertIn(result, ("", None))
                            else:
                                self.assertIsInstance(result, BaseException)
                                if outcome != "interrupted":
                                    self.assertIn("saved work", schedule.advice(task_id=mode))

        await core.budgeted_command("prove", run)(continue_=False)
        report = measure.report(self.root, "prove")
        rows = (self.root / ".unity/logs/run.jsonl").read_text().splitlines()
        for records in (report["calls"], report["attempts"], [json.loads(line) for line in rows]):
            self.assertEqual([row["provider_outcome"] for row in records], expected)
            for private in ("private task", "private diagnostic", "insufficient_quota"):
                self.assertNotIn(private, json.dumps(records))

    async def test_unknown_claude_cost_stops_the_run_but_preserves_the_timeout(self):
        async def run(continue_):
            error = await self.call(spawn, "claude_code", "timeout", budget=1)
            self.assertIsInstance(error, core.ProviderLimit)

        await core.budgeted_command("prove", run)(continue_=False)
        report = measure.report(self.root, "prove")
        self.assertEqual(report["attempts"][0]["provider_outcome"], "timeout")
        self.assertIsNone(report["cost_usd"])
