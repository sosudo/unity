"""Birth/closure receipt checks with local dummy subprocesses, never providers."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from unity.bump import bump_spawn


@unittest.skipUnless(os.name == "posix", "owned sessions require POSIX")
class ProcessReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bump-process-receipt-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.directory = self.root / "receipts"
        self.wrapper, self.pid_file = bump_spawn._process_group_wrapper(Path(sys.executable), self.root, "fixture")
        self.procs = []

    async def asyncTearDown(self):
        for proc in self.procs:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await proc.wait()

    async def launch(self, code="import time; time.sleep(30)"):
        proc = await asyncio.create_subprocess_exec(str(self.wrapper), "-c", code,
            cwd=self.root, env={**os.environ, "UNITY_BUMP_PROCESS_RECEIPTS": str(self.directory),
                                "UNITY_BUMP_WORKER_SESSION": "session-fixture",
                                "PRIVATE_PROVIDER_KEY": "fixture-sensitive-value"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        async with asyncio.timeout(3):
            while True:
                if self.pid_file.exists() and self.pid_file.with_suffix(".receipt").exists():
                    _, receipt = self.receipt()
                    if receipt["pid"] == proc.pid and self.pid_file.read_text() == str(proc.pid):
                        break
                if proc.returncode is not None:
                    self.fail("fixture wrapper exited before recording birth")
                await asyncio.sleep(0.01)
        return proc

    def receipt(self):
        path = Path(self.pid_file.with_suffix(".receipt").read_text())
        return path, json.loads(path.read_text())

    async def test_birth_receipt_records_owned_identity_not_env_or_argv(self):
        proc = await self.launch()
        path, record = self.receipt()
        self.assertEqual(record["pid"], proc.pid)
        self.assertEqual(record["pgid"], proc.pid)
        self.assertEqual(record["sid"], proc.pid)
        self.assertEqual(record["cwd"], str(self.root))
        self.assertEqual(record["executable"], sys.executable)
        self.assertEqual(record["worker_session"], "session-fixture")
        self.assertNotIn("argv", record)
        self.assertNotIn("env", record)
        self.assertNotIn("fixture-sensitive-value", path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(record["start_ticks"] or record["birth"])
        await bump_spawn._terminate_process_group(self.pid_file)

    async def test_verified_closure_retains_original_birth(self):
        await self.launch()
        path, _ = self.receipt()
        original = path.read_bytes()
        await bump_spawn._terminate_process_group(self.pid_file)
        self.assertEqual(path.read_bytes(), original)
        closed = json.loads(path.with_suffix(".closed.json").read_text())
        self.assertTrue(closed["group_empty"])
        self.assertEqual(closed["receipt_sha256"], hashlib.sha256(original).hexdigest())
        self.assertFalse(self.pid_file.exists())

    async def test_failure_to_verify_closure_never_certifies_receipt(self):
        proc = await self.launch()
        path, _ = self.receipt()
        with patch.object(bump_spawn, "_process_group_births", return_value=None), \
             patch.object(bump_spawn, "_process_group_alive", return_value=True), \
             patch.object(bump_spawn.os, "killpg"), \
             patch.object(bump_spawn, "_PROCESS_GROUP_CLOSE_TIMEOUT", 0.01):
            with self.assertRaises(bump_spawn.SpawnCleanupError):
                await bump_spawn._terminate_process_group(self.pid_file)
        self.assertFalse(path.with_suffix(".closed.json").exists())
        self.assertTrue(self.pid_file.exists())
        self.assertIsNone(proc.returncode)
        await bump_spawn._terminate_process_group(self.pid_file)

    async def test_normal_child_exit_still_gets_observed_closure(self):
        proc = await self.launch("pass")
        path, _ = self.receipt()
        await proc.wait()
        await bump_spawn._terminate_process_group(self.pid_file)
        self.assertTrue(path.with_suffix(".closed.json").is_file())

    async def test_retry_gets_distinct_immutable_birth_record(self):
        await self.launch()
        first, _ = self.receipt()
        await bump_spawn._terminate_process_group(self.pid_file)
        await self.launch()
        second, _ = self.receipt()
        self.assertNotEqual(first, second)
        self.assertTrue(first.exists())
        await bump_spawn._terminate_process_group(self.pid_file)

    async def test_mismatched_receipt_not_certified(self):
        await self.launch()
        path, record = self.receipt()
        original = path.read_bytes()
        path.write_text(json.dumps({**record, "pid": record["pid"] + 1}))
        with self.assertRaises(bump_spawn.SpawnCleanupError):
            await bump_spawn._terminate_process_group(self.pid_file)
        self.assertFalse(path.with_suffix(".closed.json").exists())
        path.write_bytes(original)
        await bump_spawn._terminate_process_group(self.pid_file)

    def test_mcp_children_keep_workflow_and_lake_arguments_not_credentials(self):
        servers = {"lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
                   "unity-forum": {"command": sys.executable, "args": []}}
        rebound = bump_spawn.bump_mcp_with_runtime_env(servers, {
            "UNITY_BUMP_WORKFLOW": "compiler-migration-v2", "UNITY_BUMP_LAKE_ARGS": '["-Kenv=dev"]',
            "UNITY_BUMP_WORKER_SESSION": "session-fixture",
            "PRIVATE_PROVIDER_KEY": "must-not-forward"})
        for name in servers:
            self.assertEqual(rebound[name]["env"]["UNITY_BUMP_WORKFLOW"], "compiler-migration-v2")
            self.assertEqual(rebound[name]["env"]["UNITY_BUMP_LAKE_ARGS"], '["-Kenv=dev"]')
            self.assertEqual(rebound[name]["env"]["UNITY_BUMP_WORKER_SESSION"], "session-fixture")
            self.assertNotIn("PRIVATE_PROVIDER_KEY", rebound[name]["env"])


if __name__ == "__main__":
    unittest.main()
