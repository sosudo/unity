"""Check command output, storage limits and diagnostic records."""

import hashlib
import json
import os
import sys
import tempfile
import tracemalloc
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from asyncclick.testing import CliRunner

from unity import artifacts, cli


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, UNITY_ARTIFACT_THRESHOLD_BYTES="512",
                                    UNITY_ARTIFACT_PREVIEW_BYTES="96"))
        Path(".unity").mkdir()
        Path(".unity/agents.yaml").write_text("agents: []")
        self.store = Path(".unity/artifacts")

    async def capture(self, *args):
        return await CliRunner().invoke(cli.cli, ["capture", "--", *args])

    async def test_diagnostic_record_omits_arguments(self):
        marker = "private-argument"
        result = await self.capture(sys.executable, "-c", "print('x'*513)", marker)
        self.assertEqual(result.exit_code, 0, result.output)
        record, = (self.store / "records").glob("*.json")
        self.assertNotIn(marker, record.read_text() + result.output)
        self.assertEqual(json.loads(record.read_text())["metadata"], {"exit_code": 0})
        failed = await self.capture("./" + marker, marker)
        self.assertEqual(failed.exit_code, 127)
        self.assertNotIn(marker, failed.output)

    async def test_inline_limit_and_line_endings(self):
        result = await self.capture(sys.executable, "-c", "print('a'*512)")
        self.assertEqual(result.output, "a"*512 + "\n")
        self.assertFalse((self.store / "records").exists())
        result = await self.capture(sys.executable, "-c",
                                    "import sys; print('one\\r\\n'); print('two',file=sys.stderr); sys.exit(7)")
        self.assertEqual(result.output, "one\ntwo\n")
        self.assertEqual(result.exit_code, 7)

    def test_streams_keep_utf8_and_line_counts_at_block_boundaries(self):
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            value = "a" * 65535 + "字\r\nΩ\u2028end"
            out.write(value.encode() + b"\n" * 150000)
            err.write(b"error\r\n")
            record = artifacts.compact_capture(self.store, out, err, 2)
        text = value.replace("\r\n", "\n") + "\nerror"
        self.assertEqual(artifacts.artifact_bytes(self.store, record["artifact_id"]), text.encode())
        self.assertEqual(record["lines"], len(text.splitlines()))
        self.assertLessEqual(len(record["preview"].encode()), 96)
        self.assertTrue(record["preview"].endswith("end\nerror"))

    def test_large_output_uses_bounded_memory(self):
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            block = b"01234567" * 8192
            digest = hashlib.sha256()
            for _ in range(128):
                digest.update(block)
                out.write(block)
            tracing = tracemalloc.is_tracing()
            if not tracing:
                tracemalloc.start()
            try:
                before = tracemalloc.get_traced_memory()[0]
                tracemalloc.reset_peak()
                record = artifacts.compact_capture(self.store, out, err, 0)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                if not tracing:
                    tracemalloc.stop()
            self.assertEqual(record["sha256"], digest.hexdigest())
            self.assertLess(peak - before, 4 * 1024 * 1024)
