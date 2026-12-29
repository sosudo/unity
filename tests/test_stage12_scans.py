"""Check declaration ranges in Bump and Optimize with one split of the original text."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unity.bump import bump_tasks
from unity.optimize import optimize_tasks


class InventoryTests(unittest.TestCase):
    def test_split_original_lines_once_and_hash_exact_ranges(self):
        class Source(str):
            splits = 0

            def splitlines(self, *args, **kwargs):
                self.splits += 1
                return super().splitlines(*args, **kwargs)

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for scanner in (bump_tasks, optimize_tasks):
            data = Source("namespace N\npublic def x := 1 -- α\n\n"
                          "theorem y : x = 1 := by rfl\nend N\n#exit\ndef z := 2\n")
            with self.subTest(scanner=type(scanner).__module__), patch.object(Path, "read_text", return_value=data):
                report = scanner.scan_sources(root, ["Main.lean"])
                rows = list(report["chunks"].values())
                self.assertEqual([row["name"] for row in rows], ["N.x", "N.y", "z"])
                self.assertEqual([row["after_exit"] for row in rows], [False, False, True])
                for row, text in zip(rows, ["public def x := 1 -- α\n", "theorem y : x = 1 := by rfl", "def z := 2"]):
                    self.assertEqual(row["source_sha256"], hashlib.sha256(text.encode()).hexdigest())
                self.assertEqual(data.splits, 1)
