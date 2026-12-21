"""Check the public measurement command and its effect on pipeline commands."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from asyncclick.testing import CliRunner

from unity import cli, measure
from unity.core.spawn import budgeted_command


class MeasurementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.unity = self.root / ".unity"
        self.unity.mkdir()
        self.enterContext(chdir(self.root))
        self.agent = SimpleNamespace(name="worker", model="model", backend="claude_code", api_key="secret")

    def sample(self, cost, **usage):
        meter = measure.attempt(self.agent)
        meter.sample(cost=cost, usage=usage)
        meter.finish("success")

    async def test_all_eight_commands_keep_the_original_exception(self):
        for command in ("prove", "bump", "autoformalize", "formalize", "solve", "optimize", "create", "verify"):
            module = "cli" if command in {"create", "verify"} else command
            args = [command, "length"] if command == "optimize" else [command]
            error = RuntimeError("secret")
            with self.subTest(command=command), patch(f"unity.{module}.load_paths", side_effect=error):
                result = await CliRunner().invoke(cli.cli, args)
                self.assertIs(result.exception, error)
                self.assertIsNone(measure._run.get())
                report = measure.report(self.root, command)
                self.assertEqual(report["outcome"], "failed")
                self.assertIsNone(report["cost_usd"])
                self.assertIsNone(report["final"])
                self.assertNotIn("secret", str(report))
                self.assertEqual(len(report["invocations"][0]["unity"]["files_sha256"]), 64)

    async def test_measurement_failure_cannot_change_the_command_result(self):
        marker = object()

        async def worker(continue_):
            with measure.call(self.agent):
                self.sample(1)
                if continue_:
                    raise TimeoutError("original")
                return marker

        command = budgeted_command("prove", worker)
        for target in ("_append", "_Run", "validation.snapshot"):
            with self.subTest(target=target), patch("unity.measure." + target, side_effect=OSError("full")):
                self.assertIs(await command(continue_=False), marker)
                with self.assertRaisesRegex(TimeoutError, "original"):
                    await command(continue_=True)
                self.assertIsNone(measure._run.get())
                self.assertIsNone(measure._call.get())

    async def test_concurrent_calls_keep_separate_attempts_and_exact_totals(self):
        async def worker(task):
            with measure.call(self.agent, {"task_id": task, "prompt": "secret"}):
                meter = measure.attempt(self.agent)
                await asyncio.sleep(0)
                meter.sample(cost="0.1", usage={"inputTokens": 2, "api_key": "secret"}, turns="secret")
                meter.finish("failed")
                self.sample(0.2, input_tokens=3, output_tokens=7)

        with measure.record("solve", self.root, {}):
            await asyncio.gather(worker("a"), worker("b"))
        result = measure.report(self.root, "solve")
        self.assertNotIn("secret", str(result))
        self.assertEqual(result["cost_usd"], "0.6")
        self.assertEqual(result["agents"]["worker"]["cost_usd"], "0.6")
        self.assertEqual(result["usage"], {"input_tokens": 10, "output_tokens": None})
        self.assertEqual({c["context"]["task_id"] for c in result["calls"]}, {"a", "b"})
        self.assertEqual(len({c["call_id"] for c in result["calls"]}), 2)
        for call in result["calls"]:
            attempts = [a for a in result["attempts"] if a["call_id"] == call["call_id"]]
            self.assertEqual([a["status"] for a in attempts], ["failed", "success"])
            self.assertLessEqual(sum(a["seconds"] for a in attempts), call["seconds"])
            self.assertLessEqual(call["seconds"], result["seconds"])

    def test_fresh_and_continued_runs_keep_distinct_histories(self):
        with measure.record("prove", self.root, {"targets": "Example"}):
            self.sample(1)
        with measure.record("prove", self.root, {"continue_": True, "targets": "All"}):
            self.sample(2)
        previous = measure.report(self.root, "prove")
        self.assertEqual(previous["selection"], {"targets": "Example"})
        self.assertEqual(previous["cost_usd"], "3")
        self.assertEqual(previous["seconds"], sum(row["seconds"] for row in previous["invocations"]))
        with measure.record("prove", self.root, {}):
            self.sample(0)
        self.assertEqual(measure.report(self.root, "prove")["cost_usd"], "0")
        self.assertEqual(measure.report(self.root, "prove", previous["run_id"]), previous)
        with measure.record("create", self.root, {"continue_": True}):
            self.sample(4)
        legacy = measure.report(self.root, "create")
        self.assertFalse(legacy["history_complete"])
        self.assertIsNone(legacy["initial"])
        self.assertIsNone(legacy["cost_usd"])
        self.assertEqual(legacy["known_cost_usd"], "4")

    async def test_rejected_fresh_command_cannot_take_over_a_previous_run(self):
        with measure.record("formalize", self.root, {"targets": "A"}):
            self.sample(1)
        original = measure.report(self.root, "formalize")
        state = self.unity / "forum/formalize/formalize-state.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"run_id": "saved-run"}))
        rejected = await CliRunner().invoke(cli.cli, ["formalize", "--targets", "B"])
        self.assertIn("Formalize history already exists", rejected.output)
        failed = measure.report(self.root, "formalize")
        self.assertEqual(failed["outcome"], "failed")
        with measure.record("formalize", self.root, {"continue_": True}):
            self.sample(2)
        resumed = measure.report(self.root, "formalize")
        self.assertEqual(resumed["run_id"], original["run_id"])
        self.assertEqual(resumed["selection"], {"targets": "A"})
        self.assertEqual(resumed["cost_usd"], "3")
        self.assertEqual(measure.report(self.root, "formalize", failed["run_id"]), failed)

    def test_bad_samples_do_not_turn_into_zero_charges(self):
        with measure.record("optimize", self.root, {}):
            for value in (False, -1, "NaN", "Inf", None, "bad"):
                self.sample(value, input_tokens=False, output_tokens=-1)
        report = measure.report(self.root, "optimize")
        self.assertIsNone(report["cost_usd"])
        self.assertIsNone(report["usage"])
        self.assertTrue(all(a["cost_usd"] is None for a in report["attempts"]))

    def test_missing_end_and_missing_event_cannot_give_a_complete_total(self):
        with measure.record("verify", self.root, {}):
            self.sample(1)
            current = measure.report(self.root, "verify")
            self.assertEqual(current["outcome"], "unfinished")
            self.assertIsNone(current["cost_usd"])
            self.assertEqual(current["known_cost_usd"], "1")
        path = next(self.unity.rglob("*.jsonl"))
        lines = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(b"".join(lines[:1] + lines[2:]))
        with self.assertRaises(ValueError):
            measure.report(self.root, "verify")
        with measure.record("verify", self.root, {}):
            self.sample(5)
        self.assertEqual(measure.report(self.root, "verify")["cost_usd"], "5")

    def test_redirected_logs_and_invalid_selectors_do_not_write(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.unity / "logs").symlink_to(outside)
        with measure.record("prove", self.root, {}):
            self.sample(1)
        self.assertEqual(list(outside.iterdir()), [])
        (self.unity / "logs").unlink()
        with self.assertRaises(ValueError):
            measure.report(self.root, "prove", "../outside")
        with self.assertRaises(ValueError):
            measure.report(self.root, "../outside")

    def test_explicit_checks_bind_to_the_correct_run_and_never_change_acceptance(self):
        def git(*args):
            return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null",
                "-c", "commit.gpgsign=false", "-c", "user.name=example", "-c", "user.email=a@example.org",
                *args], text=True).strip()

        def report(*args, code=0):
            env = dict(os.environ, PYTHONPATH=str(Path(measure.__file__).resolve().parents[1]))
            proc = subprocess.run([sys.executable, "-m", "unity.measure", "prove", *args],
                                  cwd=self.unity, env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, code, proc.stderr)
            return json.loads(proc.stdout)

        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "initial")
        original = git("rev-parse", "HEAD")
        with measure.record("prove", self.root, {"targets": "test"}):
            (self.unity / "stop-requested").touch()
        self.assertEqual(measure.report(self.root, "prove")["outcome"], "stopped")
        with measure.record("prove", self.root, {"continue_": True, "targets": "All"}):
            (self.unity / "stop-requested").unlink()
            (self.root / "Example.lean").write_text("theorem test : True := trivial\n")
            git("add", "Example.lean")
            git("commit", "-qm", "proof")
            (self.unity / "forum").mkdir()
            (self.unity / "state.json").write_text(json.dumps(dict(command="prove", phase="done")))
            (self.unity / "critic.json").write_text(json.dumps(dict(approved=True, verdict="proven", reopen=[])))
            (self.unity / "forum/prove-state.json").write_text(json.dumps(dict(
                main_sha=git("rev-parse", "HEAD"), declarations={"test": {"status": "solved"}})))
        check = ["--check", sys.executable, "-c", """
import hashlib, sys, json, pathlib
data = sys.stdin.buffer.read()
pathlib.Path("request.json").write_bytes(data)
print(json.dumps(dict(status=sys.argv[1], scope="test", request_sha256=hashlib.sha256(data).hexdigest())))
"""]
        before = report()
        self.assertEqual(before["outcome"], "completed")
        self.assertEqual(before["independent"]["status"], "unknown")
        path = self.root / "request.json"
        self.assertFalse(path.exists())
        result = report(*check, "pass")
        self.assertEqual(result["independent"]["status"], "pass")
        request = json.loads(path.read_bytes())
        self.assertEqual(request["initial"]["revision"], original)
        self.assertEqual(request["selection"], {"targets": "test"})
        self.assertEqual(request["final"]["revision"], git("rev-parse", "HEAD"))
        path.unlink()
        self.assertEqual(report("--run-id", before["run_id"])["independent"]["status"], "pass")
        self.assertFalse(path.exists())
        result = report(*check, "fail", code=1)
        self.assertEqual(result["independent"]["status"], "fail")
        self.assertEqual(result["final"], before["final"])
        self.assertEqual(result["outcome"], "completed")
        path.unlink()
        (self.root / "Example.lean").write_text("theorem test : True := by sorry\n")
        self.assertEqual(report()["independent"]["reason"], "stale_snapshot")
        self.assertEqual(report(*check, "pass", code=1)["independent"]["status"], "unknown")
        self.assertFalse(path.exists())
