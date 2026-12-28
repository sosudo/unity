"""Check the provisional Lean inventory and the evidence from the compiler."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unity import blueprint
from unity.bump import bump_tasks, bump_verification
from unity.core import delta, workflow
from unity.forum import web
from unity.optimize import optimize_tasks, optimize_verification


class ScannerTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.file = self.root / "Main.lean"
        self.file.write_text(
            "module\npublic import Utils\nmeta import A.B\npublic meta import all X.«Y Z»\n"
            "namespace Sample\n@[simp] public theorem ok : True := by trivial\n"
            "public noncomputable def n : Nat := 42\nmeta def f := n\n"
            "end Sample\n#exit\npublic def late := 0\n"
        )
        self.enterContext(patch.object(web, "ROOT_DIR", self.root / ".unity"))

    def test_public_declarations_imports_and_boundaries(self):
        for controller in (bump_tasks, optimize_tasks):
            inventory = controller.scan_sources(self.root, ["Main.lean"])
            rows = list(inventory["chunks"].values())
            self.assertEqual([r["name"] for r in rows], ["Sample.ok", "Sample.n", "Sample.f", "late"])
            self.assertEqual([r["after_exit"] for r in rows], [False, False, False, True])
            self.assertEqual(rows[0]["end_line"], 6)
            self.assertEqual(inventory["files"]["Main.lean"]["imports"], ["A.B", "Utils", "X.«Y Z»"])
            self.assertIn("scheduling hints", inventory["limitations"][0])
            _, unknown = workflow.module_inputs(inventory["files"], {}, self.root)
            self.assertIn("Main.lean", unknown)

    def test_modifiers_in_the_verification_scans(self):
        text = self.file.read_text()
        for check in (bump_verification, optimize_verification, delta):
            regex = check.DECL if check is delta else check._DECL
            self.assertEqual([m[2] for m in regex.finditer(text)], ["ok", "n", "f", "late"])
        rows, _ = bump_verification._source_tokens("public theorem t : True := by sorry", "Main.lean")
        self.assertEqual(rows[0]["declaration"], "t")

    def test_provisional_scan_ignores_comments_and_strings(self):
        self.file.write_text('/-\npublic axiom fake : False\n-/\npublic def α := "sorry"\n'
                             'public def «a b» := 42 -- admit α\n')
        with patch.object(web, "_kernel_extract") as extract:
            result = web.api_blueprint()
        extract.assert_not_called()
        self.assertTrue(result["provisional"])
        self.assertEqual(result["sorries"], 0)
        rows = result["files"][0]["decls"]
        self.assertEqual([r["name"] for r in rows], ["α", "«a b»"])
        self.assertTrue(all(r["provisional"] and not r["deps"] for r in rows))

    def test_compiler_names_take_priority_and_cannot_borrow_a_location(self):
        self.file.write_text("public theorem t : True := by trivial\n")
        (self.root / "Other.lean").write_text("theorem t : True := by sorry\n")
        (self.root / "Extra.lean").write_text("generate_x\n")
        kernel = {n: dict(module=m, kind="theorem", sorried=n == "A.t",
                          deps=["A.t"] if n == "x" else [])
                  for n, m in (("A.t", "Main"), ("B.t", "Main"), ("C.t", "Other"), ("x", "Extra"))}
        with patch.object(web, "_kernel_data", return_value=(kernel, False)), patch.object(web, "_chunk_for_decl"):
            result = web.api_blueprint()
            self.assertFalse(result["provisional"])
            rows = {d["full_name"]: d for f in result["files"] for d in f["decls"]}
            self.assertEqual(rows.keys(), kernel.keys())
            self.assertIsNone(rows["A.t"]["line"])
            self.assertEqual(rows["C.t"]["line"], 1)
            self.assertEqual(rows["C.t"]["status"], "complete")
            self.assertEqual(rows["x"]["status"], "tainted")
            self.assertEqual(web.api_blueprint_decl("x", "Extra.lean")["source"], "")
            self.assertEqual(web.api_blueprint_decl(rows["C.t"]["name"], "Other.lean")["source"],
                             "theorem t : True := by sorry")
        kernel["x"]["sorried"] = True
        self.assertEqual(blueprint._kernel_targets(self.root, kernel)[-1]["file"], "Extra.lean")

    def test_missing_old_rebuilt_and_changed_during_extraction(self):
        self.assertIsNone(blueprint.source_stamp(self.root))
        build = self.root / ".lake/build/lib/lean/Main.olean"
        build.parent.mkdir(parents=True)
        build.touch()
        os.utime(build, (1, 1))
        self.assertIsNone(blueprint.source_stamp(self.root))
        build.touch()
        stamp = blueprint.source_stamp(self.root)
        self.assertTrue(stamp)
        build.write_bytes(b"second build")
        self.assertNotEqual(stamp, blueprint.source_stamp(self.root))
        with patch.object(web, "_KERNEL", {"running": True}), patch.object(web, "_kernel_extract", return_value={"old": {}}):
            web._kernel_refresh(stamp)
            self.assertIsNone(web._KERNEL["data"])
        os.utime(self.file, (build.stat().st_mtime + 5,) * 2)
        self.assertEqual(web._kernel_data(), (None, False))
