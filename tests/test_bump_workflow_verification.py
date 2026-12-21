"""Offline compiler-workflow evidence tests; no Lean/model/provider invocation."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from unity.bump import bump_verification as v


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bump-verification-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "--quiet")
        self.git("config", "user.email", "test@localhost")
        self.git("config", "user.name", "Test")
        self.write(".gitignore", ".lake/\n.unity/\n.env\n")
        self.write("lean-toolchain", "leanprover/lean4:v4.34.1\n")
        self.write("lakefile.toml", 'name = "Example"\n')
        self.write("Example.lean", "theorem first : True := by sorry\ntheorem second : True := by trivial\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "baseline")
        self.base = self.git("rev-parse", "HEAD")
        self.scope = {"default_modules": {"Example": "Example.lean"},
                      "selected_modules": {"Example": "Example.lean"}, "excluded_files": {}, "build_dir": ".lake/build"}

    def git(self, *args):
        p = subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def run_tool(self, root, args, **kwargs):
        if args[-1] == "--version":
            return subprocess.CompletedProcess(args, 0, "Lean/Lake fixture 4.34.1\n", "")
        return subprocess.CompletedProcess(args, 0, "✔ Built Example\nBuild completed successfully.\n", "")

    def test_mask_nested_comments_strings_and_quoted_identifiers(self):
        text = '/- sorry /- axiom -/ admit -/\n-- sorry\ndef «sorry» := "axiom \\\" sorry"\ntheorem t : True := by sorry\n'
        rows, _ = v._source_tokens(text, "A.lean")
        self.assertEqual([(r["kind"], r["line"]) for r in rows], [("sorry", 4)])

    def test_unterminated_source_is_explicit_error(self):
        with self.assertRaisesRegex(ValueError, "unterminated"):
            v.mask_source("/- unfinished")

    def test_invalid_candidate_syntax_is_repairable_audit_result(self):
        self.write("Example.lean", "def broken := 1\n/- unfinished")
        audit = v.audit_sources(self.root, self.base, self.scope)
        self.assertFalse(audit["passed"])
        self.assertTrue(any(i["kind"] == "source_audit_parse_error" for i in audit["issues"]))

    def test_old_syntax_error_does_not_require_old_successful_build(self):
        self.write("Example.lean", "def old := 1\n/- unfinished")
        self.git("add", "Example.lean")
        self.git("commit", "--quiet", "-m", "old broken source")
        base = self.git("rev-parse", "HEAD")
        self.write("Example.lean", "def old := 1\n")
        audit = v.audit_sources(self.root, base, self.scope)
        self.assertTrue(audit["passed"])
        self.assertEqual(audit["limitations"][0]["snapshot"], "baseline")

    def test_inherited_hole_survives_line_moves(self):
        self.write("Example.lean", "-- new explanation\n\ntheorem first : True := by\n  sorry\ntheorem second : True := by trivial\n")
        audit = v.audit_sources(self.root, self.base, self.scope)
        self.assertTrue(audit["passed"])
        self.assertEqual(audit["inherited"][0]["line"], 4)

    def test_equal_counts_cannot_hide_hole_transfer(self):
        self.write("Example.lean", "theorem first : True := by trivial\ntheorem second : True := by sorry\n")
        audit = v.audit_sources(self.root, self.base, self.scope)
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["introduced"][0]["declaration"], "second")

    def test_anonymous_example_cannot_inherit_previous_theorems_hole(self):
        self.write("Example.lean", "theorem first : True := by trivial\nexample : True := by sorry\n")
        audit = v.audit_sources(self.root, self.base, self.scope)
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["introduced"][0]["declaration"], "<anonymous-example>")

    def test_constant_assumptions_are_reported_as_new_trust(self):
        self.write("Example.lean", "constant unchecked : False\n")
        audit = v.audit_sources(self.root, self.base, self.scope)
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["introduced"][0]["kind"], "constant")

    def test_new_axiom_and_admit_are_rejected(self):
        with (self.root / "Example.lean").open("a") as f:
            f.write("axiom invented : False\ntheorem bad : True := by admit\n")
        self.assertEqual({r["kind"] for r in v.audit_sources(self.root, self.base, self.scope)["introduced"]}, {"axiom", "admit"})

    def test_new_exit_is_not_success(self):
        self.write("Example.lean", "#exit\ntheorem first : True := by sorry\ntheorem second : True := by trivial\n")
        audit = v.audit_sources(self.root, self.base, self.scope)
        self.assertFalse(audit["passed"])
        self.assertTrue(any(i["kind"] == "newly_skipped_declaration" for i in audit["issues"]))

    def rename_fixture(self):
        self.write("Example.lean", "axiom inherited : True\ntheorem first : True := by sorry\ntheorem second : True := by trivial\n")
        self.git("add", "Example.lean")
        self.git("commit", "-qm", "baseline holes")
        base = self.git("rev-parse", "HEAD")
        self.git("mv", "Example.lean", "Renamed.lean")
        scope = {**self.scope, "default_modules": {"Renamed": "Renamed.lean"},
                 "selected_modules": {"Renamed": "Renamed.lean"}}
        return base, scope

    def test_git_rename_discloses_inherited_holes_for_staged_and_committed_move(self):
        base, scope = self.rename_fixture()
        for committed in (False, True):
            if committed:
                self.git("commit", "-qm", "move module")
            audit = v.audit_sources(self.root, base, scope)
            self.assertTrue(audit["passed"], audit["issues"])
            self.assertEqual(audit["renamed_files"], [{"from": "Example.lean", "to": "Renamed.lean"}])
            self.assertEqual({row["kind"] for row in audit["inherited"]}, {"axiom", "sorry"})
            self.assertTrue(all(row["baseline_path"] == "Example.lean" for row in audit["inherited"]))
            self.assertEqual(audit["removed_files"], [])

    def test_git_rename_does_not_hide_new_hole(self):
        base, scope = self.rename_fixture()
        with (self.root / "Renamed.lean").open("a") as file:
            file.write("theorem fresh : True := by sorry\n")
        self.git("add", "Renamed.lean")
        audit = v.audit_sources(self.root, base, scope)
        self.assertEqual(audit["renamed_files"], [{"from": "Example.lean", "to": "Renamed.lean"}])
        self.assertTrue(any(item["kind"] == "introduced_sorry" for item in audit["issues"]))

    def test_git_rename_does_not_hide_early_exit(self):
        base, scope = self.rename_fixture()
        target = self.root / "Renamed.lean"
        target.write_text("#exit\n" + target.read_text())
        self.git("add", "Renamed.lean")
        audit = v.audit_sources(self.root, base, scope)
        self.assertEqual(audit["renamed_files"], [{"from": "Example.lean", "to": "Renamed.lean"}])
        self.assertTrue(any(item["kind"] == "newly_skipped_declaration" for item in audit["issues"]))

    def test_existing_vendor_rename_cannot_hide_new_hole(self):
        self.write("vendor/Dep/Old.lean", "theorem inherited : True := by sorry\n"
                   "theorem safe : True := by trivial\n")
        self.git("add", "vendor/Dep/Old.lean")
        self.git("commit", "-qm", "baseline vendor")
        base = self.git("rev-parse", "HEAD")
        self.git("mv", "vendor/Dep/Old.lean", "vendor/Dep/New.lean")
        with (self.root / "vendor/Dep/New.lean").open("a") as file:
            file.write("theorem fresh : True := by sorry\n")
        self.git("add", "vendor/Dep/New.lean")
        audit = v.audit_sources(self.root, base, self.scope)
        self.assertEqual(audit["renamed_files"], [{"from": "vendor/Dep/Old.lean", "to": "vendor/Dep/New.lean"}])
        self.assertTrue(any(row["kind"] == "introduced_sorry" and row["path"] == "vendor/Dep/New.lean"
                            for row in audit["issues"]))
        self.assertTrue(any(row.get("baseline_path") == "vendor/Dep/Old.lean" for row in audit["inherited"]))

    def test_git_rename_still_requires_current_scope_coverage(self):
        base, _ = self.rename_fixture()
        audit = v.audit_sources(self.root, base, self.scope)
        self.assertTrue(any(item["kind"] == "unclassified_source_module" and item["path"] == "Renamed.lean"
                            for item in audit["issues"]))

    def test_copy_does_not_inherit_and_deletion_is_still_reported(self):
        self.write("Copy.lean", (self.root / "Example.lean").read_text())
        self.git("add", "Copy.lean")
        scope = {**self.scope, "selected_modules": {"Example": "Example.lean", "Copy": "Copy.lean"}}
        audit = v.audit_sources(self.root, self.base, scope)
        self.assertEqual(audit["renamed_files"], [])
        self.assertTrue(any(item["kind"] == "introduced_sorry" and item["path"] == "Copy.lean"
                            for item in audit["issues"]))
        self.git("rm", "--quiet", "-f", "Copy.lean")
        (self.root / "Example.lean").unlink()
        self.assertIn("Example.lean", v.audit_sources(self.root, self.base, scope)["removed_files"])

    def test_removed_source_not_silent(self):
        (self.root / "Example.lean").unlink()
        self.assertEqual(v.audit_sources(self.root, self.base, self.scope)["removed_files"], ["Example.lean"])

    def test_vendor_holes_reported_separately(self):
        self.write("vendor/dependency/Dep.lean", "theorem inherited : True := by sorry\n")
        audit = v.audit_sources(self.root, self.base, self.scope)
        self.assertTrue(audit["passed"])
        self.assertEqual(len(audit["dependency_holes"]), 1)

    def test_new_hole_in_existing_vendored_source_is_not_inherited(self):
        self.write("vendor/dependency/Dep.lean", "theorem existing : True := by trivial\n")
        self.git("add", "vendor")
        self.git("commit", "--quiet", "-m", "existing vendored dependency")
        base = self.git("rev-parse", "HEAD")
        self.write("vendor/dependency/Dep.lean", "theorem existing : True := by sorry\n")
        audit = v.audit_sources(self.root, base, self.scope)
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["introduced"][0]["path"], "vendor/dependency/Dep.lean")

    def test_unexplained_scope_exclusion_fails(self):
        scope = {**self.scope, "excluded_files": {"Old.lean": ""}}
        self.assertFalse(v.audit_sources(self.root, self.base, scope)["passed"])

    def test_ignored_credentials_do_not_enter_identity_or_patch(self):
        self.write(".env", "fixture-private\n")
        self.assertNotIn(".env", v._files(self.root))
        result = v._patch_replay(self.root, self.base, v._files(self.root), self.root / ".unity/artifacts")
        patch_text = v.artifacts.artifact_bytes(self.root / ".unity/artifacts", result["patch_ref"]["artifact_id"])
        self.assertNotIn(b"fixture-private", patch_text)

    def test_external_source_symlink_fails_closed(self):
        (self.root / "external.lean").symlink_to("/tmp/outside.lean")
        with self.assertRaisesRegex(ValueError, "escapes"):
            v._files(self.root)

    @patch.object(v.bump_jobs, "run")
    def test_identity_binds_actual_executables_config_scope_vendor(self, run):
        run.side_effect = self.run_tool
        one = v.source_identity(self.root, scope=self.scope)
        self.write("vendor/Dep.lean", "def value := 1\n")
        two = v.source_identity(self.root, scope=self.scope)
        self.assertNotEqual(one["sha256"], two["sha256"])
        self.assertIn("vendor/Dep.lean", two["vendor"])
        self.assertIn("lean-toolchain", two["config"])
        self.assertEqual(two["lean"]["returncode"], 0)

    @patch.object(v.bump_jobs, "run")
    def test_broken_executable_not_accepted_from_toolchain_text(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, "", "missing")
        with self.assertRaisesRegex(ValueError, "does not run"):
            v.source_identity(self.root)

    @patch.object(v.bump_jobs, "run")
    def test_default_success_covers_default_modules_only(self, run):
        run.side_effect = self.run_tool
        scope = deepcopy(self.scope)
        scope["selected_modules"]["Extra"] = "Extra.lean"
        result = v.build(self.root, scope=scope)
        self.assertTrue(result["completed"])
        self.assertEqual(result["checked_files"], ["Example.lean"])
        self.assertNotIn("Extra.lean", result["checked_files"])

    @patch.object(v.bump_jobs, "run")
    def test_build_failure_does_not_mark_unreached_files_clean(self, run):
        def execute(root, args, **kw):
            if args[-1] == "--version":
                return self.run_tool(root, args, **kw)
            return subprocess.CompletedProcess(args, 1, "Example.lean:1:1: error: unknown module 'Missing'\nerror: build failed\n", "")
        run.side_effect = execute
        result = v.build(self.root, scope=self.scope)
        self.assertFalse(result["completed"])
        self.assertEqual(result["checked_files"], [])
        self.assertEqual(result["blocked_files"], ["Example.lean"])

    @patch.object(v.bump_jobs, "run")
    def test_path_only_import_and_exact_missing_package_source_are_mapped(self, run):
        module = "Mathlib.CategoryTheory.Missing"
        missing = self.root / ".lake/packages/mathlib/Mathlib/CategoryTheory/Missing.lean"
        output = (f"error: no such file or directory (error code: 2)\n  file: {missing}\n"
                  f"error: Example.lean: bad import '{module}'\nerror: build failed\n")
        def execute(root, args, **kw):
            return self.run_tool(root, args, **kw) if args[-1] == "--version" else subprocess.CompletedProcess(args, 1, output, "")
        run.side_effect = execute
        result = v.build(self.root, scope=self.scope)
        self.assertFalse(result["passed"])
        self.assertEqual(result["unmapped"], [])
        self.assertEqual(result["blocked_files"], ["Example.lean"])
        diagnostic = result["errors"][0]
        self.assertEqual((diagnostic["path"], diagnostic["line"], diagnostic["kind"], diagnostic["module"]),
                         ("Example.lean", None, "import", module))
        self.assertEqual(diagnostic["related_missing_files"], [str(missing)])
        stored = v.artifacts.artifact_bytes(self.root / ".unity/artifacts", result["log_ref"]["artifact_id"])
        self.assertIn(output.encode(), stored)

    def test_shared_package_cache_requires_exact_symlink_target_and_module(self):
        with tempfile.TemporaryDirectory(prefix="bump-cache-") as tmp:
            outer = Path(tmp)
            cache = outer / "parent/.lake/packages"
            (cache / "mathlib").mkdir(parents=True)
            (self.root / ".lake").mkdir(exist_ok=True)
            (self.root / ".lake/packages").symlink_to(cache, target_is_directory=True)
            missing = cache / "mathlib/Mathlib/CategoryTheory/Missing.lean"
            output = (f"error: no such file or directory (error code: 2)\n  file: {missing}\n"
                      "error: Example.lean: bad import 'Mathlib.CategoryTheory.Missing'\n")
            rows = v._parse_diagnostics(output, self.root)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "import")
            self.assertEqual(rows[0]["related_missing_files"], [str(missing)])
            other = outer / "other/.lake/packages/mathlib/Mathlib/CategoryTheory/Missing.lean"
            wrong = cache / "mathlib/Mathlib/CategoryTheory/Other.lean"
            (outer / "escape").mkdir()
            (cache / "escape").symlink_to(outer / "escape", target_is_directory=True)
            symlink_escape = cache / "escape/Mathlib/CategoryTheory/Missing.lean"
            for path in (other, wrong, symlink_escape):
                with self.subTest(path=path):
                    rows = v._parse_diagnostics(output.replace(str(missing), str(path)), self.root)
                    self.assertTrue(any(row["path"] is None and str(path) in row["message"] for row in rows))
            (self.root / ".lake/packages").unlink()
            rows = v._parse_diagnostics(output, self.root)
            self.assertTrue(any(row["path"] is None and str(missing) in row["message"] for row in rows))

    def test_missing_local_source_is_mapped_only_to_exact_project_import(self):
        module = "Project.Old.Module"
        missing = self.root / "Project/Old/Module.lean"
        output = (f"error: no such file or directory (error code: 2)\n  file: {missing}\n"
                  f"error: Example.lean: bad import '{module}'\n")
        rows = v._parse_diagnostics(output, self.root)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "import")
        self.assertEqual(rows[0]["path"], "Example.lean")
        self.assertEqual(rows[0]["related_missing_files"], [str(missing)])
        for filename in (self.root / "Project/Old/Other.lean", self.root / ".unity/Project/Old/Module.lean",
                         self.root.parent / "Project/Old/Module.lean"):
            with self.subTest(filename=filename):
                unrelated = output.replace(str(missing), str(filename))
                result = v._parse_diagnostics(unrelated, self.root)
                unlocated = [row for row in result if row["path"] is None]
                self.assertEqual(len(unlocated), 1)
                self.assertIn("  file: " + str(filename), unlocated[0]["message"])

    def test_missing_configuration_path_is_not_correlated_as_import(self):
        missing = self.root / "lakefile.lean"
        output = (f"error: no such file or directory (error code: 2)\n  file: {missing}\n"
                  "error: Example.lean: bad import 'lakefile'\n")
        rows = v._parse_diagnostics(output, self.root)
        self.assertTrue(any(row["path"] is None and str(missing) in row["message"] for row in rows))

    def test_missing_source_and_import_can_use_an_alias_of_the_project_root(self):
        root = self.root.resolve()
        with tempfile.TemporaryDirectory() as tmp:
            alias = Path(tmp) / "linked"
            alias.symlink_to(root, target_is_directory=True)
            for prefix in ("", ".lake/packages/pkg"):
                missing = alias / prefix / "Project/Old/Module.lean"
                output = (f"error: no such file or directory (error code: 2)\n  file: {missing}\n"
                          f"error: {alias}/Example.lean: bad import 'Project.Old.Module'\n")
                with self.subTest(prefix=prefix):
                    rows = v._parse_diagnostics(output, root)
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["path"], "Example.lean")
                    self.assertEqual(rows[0]["related_missing_files"], [str(missing)])

    def test_missing_source_rejects_aliases_that_change_the_import_or_escape_the_cache(self):
        root = self.root.resolve()
        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp).resolve()
            alias = outer / "linked"
            alias.symlink_to(root, target_is_directory=True)
            (root / "Project").mkdir()
            (outer / "Project").symlink_to(root / "Project", target_is_directory=True)
            packages = root / ".lake/packages"
            packages.mkdir(parents=True)
            (packages / "pkg").symlink_to(outer, target_is_directory=True)
            for prefix in (outer, alias / ".unity", alias / "../linked", alias / ".lake/packages/pkg"):
                missing = prefix / "Project/Old/Module.lean"
                output = (f"error: no such file or directory (error code: 2)\n  file: {missing}\n"
                          "error: Example.lean: bad import 'Project.Old.Module'\n")
                with self.subTest(prefix=prefix):
                    rows = v._parse_diagnostics(output, root)
                    self.assertEqual([row["kind"] for row in rows], ["environment", "import"])
                    self.assertIn(str(missing), rows[0]["message"])

    def test_missing_local_source_does_not_follow_symlink_outside_project(self):
        (self.root / "Project").symlink_to(self.root.parent, target_is_directory=True)
        missing = self.root / "Project/Old/Module.lean"
        output = (f"error: no such file or directory (error code: 2)\n  file: {missing}\n"
                  "error: Example.lean: bad import 'Project.Old.Module'\n")
        rows = v._parse_diagnostics(output, self.root)
        self.assertTrue(any(row["path"] is None and str(missing) in row["message"] for row in rows))

    def test_missing_io_is_unmapped_unless_exact_local_import_matches(self):
        module = "Mathlib.CategoryTheory.Missing"
        valid = self.root / ".lake/packages/mathlib/Mathlib/CategoryTheory/Missing.lean"
        other = self.root / ".lake/packages/mathlib/Mathlib/CategoryTheory/Other.lean"
        outside = self.root.parent / ".lake/packages/mathlib/Mathlib/CategoryTheory/Missing.lean"
        for filename, local in ((other, "Example.lean"), (outside, "Example.lean"),
                                (valid, "Unknown.lean"), (valid, "../Example.lean")):
            with self.subTest(filename=filename, local=local):
                output = (f"error: no such file or directory (error code: 2)\n  file: {filename}\n"
                          f"error: {local}: bad import '{module}'\n")
                rows = v._parse_diagnostics(output, self.root)
                self.assertTrue(any(row["path"] is None and "no such file" in row["message"] for row in rows))
        rows = v._parse_diagnostics(f"error: Example.lean: bad import '{module}'\nerror: disk I/O failure\n", self.root)
        self.assertEqual([row["kind"] for row in rows], ["import", "environment"])

    @patch.object(v.bump_jobs, "run")
    def test_unlocated_failure_preserved(self, run):
        def execute(root, args, **kw):
            return self.run_tool(root, args, **kw) if args[-1] == "--version" else subprocess.CompletedProcess(args, 1, "", "")
        run.side_effect = execute
        self.assertEqual(len(v.build(self.root, scope=self.scope)["unmapped"]), 1)

    @patch.object(v.bump_jobs, "run")
    def test_source_rewrite_during_build_invalidates_receipt(self, run):
        def execute(root, args, **kw):
            if args[-1] != "--version":
                self.write("Example.lean", "def changed := 3\n")
            return self.run_tool(root, args, **kw)
        run.side_effect = execute
        self.assertFalse(v.build(self.root, scope=self.scope)["passed"])

    def supplemental_scope(self):
        self.write("Extra.lean", "def extra := 1\n")
        return {**self.scope, "selected_modules": {**self.scope["selected_modules"], "Extra": "Extra.lean"}}

    def test_scope_command_plan_preserves_default_targets_and_sorts_extras(self):
        scope = {"default_modules": {"Library": "Library.lean"},
                 "selected_modules": {"Tests": "Tests.lean", "Library": "Library.lean", "Example": "Example.lean"}}
        original = deepcopy(scope)
        with patch.object(v, "build") as build, patch.object(v.bump_jobs, "run") as run:
            self.assertEqual(v.scope_build_commands(scope, ("-Ksetting=value",)), [
                ["lake", "-Ksetting=value", "--rehash", "build"],
                ["lake", "-Ksetting=value", "--rehash", "build", "+Example", "+Tests"]])
            build.assert_not_called()
            run.assert_not_called()
        self.assertEqual(scope, original)

    @patch.object(v.bump_jobs, "run")
    def test_scope_build_runs_default_and_extras_with_exact_artifact_refs(self, run):
        scope = self.supplemental_scope()
        run.side_effect = self.run_tool
        output_callback = object()
        result = v.build_scope(self.root, scope=scope, lake_args=("-Ksetting=value",), on_output=output_callback)
        self.assertTrue(result["completed"])
        self.assertTrue(result["passed"])
        self.assertTrue(result["source_stable"])
        self.assertEqual(result["checked_files"], ["Example.lean", "Extra.lean"])
        self.assertEqual(result["covered_files"], result["checked_files"])
        self.assertEqual(result["commands"], v.scope_build_commands(scope, ("-Ksetting=value",)))
        builds = [call for call in run.call_args_list if "--rehash" in call.args[1]]
        self.assertEqual([call.args[1] for call in builds], result["commands"])
        self.assertTrue(all(call.kwargs["on_output"] is output_callback for call in builds))
        self.assertTrue(all(item["source_identity"] == result["source_identity"] for item in result["builds"]))
        artifacts_dir = self.root / ".unity/artifacts"
        summary = json.loads(v.artifacts.artifact_bytes(artifacts_dir, result["log_ref"]["artifact_id"]))
        self.assertEqual(summary["commands"], result["commands"])
        self.assertEqual(len(summary["builds"]), 2)
        for item, retained in zip(result["builds"], summary["builds"]):
            self.assertEqual(retained["log_ref"], item["log_ref"])
            self.assertEqual(retained["command"], item["command"])
            self.assertEqual(retained["source_sha256"], item["source_sha256"])
            self.assertEqual(v.artifacts.artifact_info(artifacts_dir, retained["log_ref"]["artifact_id"]), retained["log_ref"])
            self.assertIn(b"Built Example", v.artifacts.artifact_bytes(artifacts_dir, retained["log_ref"]["artifact_id"]))

    @patch.object(v.bump_jobs, "run")
    def test_scope_without_extras_runs_default_exactly_once(self, run):
        run.side_effect = self.run_tool
        result = v.build_scope(self.root, scope=self.scope)
        self.assertEqual(result["commands"], [["lake", "--rehash", "build"]])
        self.assertEqual(len(result["builds"]), 1)
        self.assertEqual(sum("--rehash" in call.args[1] for call in run.call_args_list), 1)
        self.assertEqual(result["checked_files"], ["Example.lean"])

    @patch.object(v.bump_jobs, "run")
    def test_scope_default_nonlean_failure_not_hidden_by_successful_extras(self, run):
        scope = self.supplemental_scope()
        def execute(root, args, **kwargs):
            if args[-1] == "--version":
                return self.run_tool(root, args, **kwargs)
            if "+Extra" in args:
                return subprocess.CompletedProcess(args, 0, "✔ Built Extra\n", "")
            return subprocess.CompletedProcess(args, 2, "✔ Built Example\nerror: native executable link failed\n", "")
        run.side_effect = execute
        result = v.build_scope(self.root, scope=scope)
        self.assertEqual(len(result["builds"]), 2)
        self.assertEqual(result["returncode"], 2)
        self.assertFalse(result["passed"])
        self.assertFalse(result["completed"])
        self.assertTrue(result["source_stable"])
        self.assertEqual(result["unmapped"][0]["message"], "error: native executable link failed")
        self.assertEqual(result["checked_files"], ["Example.lean", "Extra.lean"])

    @patch.object(v.bump_jobs, "run")
    def test_scope_regular_error_runs_extras_without_cleaning_error_or_blocked_files(self, run):
        scope = self.supplemental_scope()
        for message in ("tactic failed", "unknown module 'Missing'"):
            def execute(root, args, **kwargs):
                if args[-1] == "--version":
                    return self.run_tool(root, args, **kwargs)
                if "+Extra" in args:
                    return subprocess.CompletedProcess(args, 0, "✔ Built Example\n✔ Built Extra\n", "")
                return subprocess.CompletedProcess(args, 1, f"Example.lean:1:1: error: {message}\n", "")
            with self.subTest(message=message):
                run.side_effect = execute
                result = v.build_scope(self.root, scope=scope)
                self.assertEqual(len(result["builds"]), 2)
                self.assertEqual(result["returncode"], 1)
                self.assertFalse(result["completed"])
                self.assertEqual(result["checked_files"], ["Extra.lean"])
                self.assertEqual(result["attempted_files"], ["Example.lean", "Extra.lean"])
                self.assertEqual(result["blocked_files"], ["Example.lean"] if "unknown module" in message else [])
                self.assertEqual(result["errors"][0]["message"], message)

    @patch.object(v.bump_jobs, "run")
    def test_scope_deduplicates_repeated_diagnostics_and_retains_supplemental_failure(self, run):
        scope = self.supplemental_scope()
        def execute(root, args, **kwargs):
            if args[-1] == "--version":
                return self.run_tool(root, args, **kwargs)
            output = "Example.lean:1:1: warning: inherited warning\n"
            if "+Extra" in args:
                return subprocess.CompletedProcess(args, 3, output + "Extra.lean:1:1: error: tactic failed\n", "")
            return subprocess.CompletedProcess(args, 0, output + "✔ Built Example\n", "")
        run.side_effect = execute
        result = v.build_scope(self.root, scope=scope)
        self.assertEqual(len(result["diagnostics"]), 2)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["returncode"], 3)
        self.assertFalse(result["passed"])
        self.assertEqual(result["checked_files"], ["Example.lean"])

    @patch.object(v.bump_jobs, "run")
    def test_scope_repeated_error_is_deduplicated(self, run):
        scope = self.supplemental_scope()
        def execute(root, args, **kwargs):
            if args[-1] == "--version":
                return self.run_tool(root, args, **kwargs)
            return subprocess.CompletedProcess(args, 1, "Example.lean:1:1: error: tactic failed\n", "")
        run.side_effect = execute
        result = v.build_scope(self.root, scope=scope)
        self.assertEqual(len(result["builds"]), 2)
        self.assertEqual(len(result["diagnostics"]), 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["checked_files"], [])

    @patch.object(v.bump_jobs, "run")
    def test_scope_source_changes_between_components_are_not_accepted(self, run):
        scope = self.supplemental_scope()
        run.side_effect = self.run_tool
        original_build = v.build
        def execute(root, **kwargs):
            result = original_build(root, **kwargs)
            if not kwargs.get("modules"):
                self.write("Extra.lean", "def extra := 2\n")
            return result
        with patch.object(v, "build", side_effect=execute):
            result = v.build_scope(self.root, scope=scope)
        self.assertTrue(all(item["source_stable"] for item in result["builds"]))
        self.assertFalse(result["source_stable"])
        self.assertFalse(result["passed"])
        self.assertEqual(result["returncode"], 0)
        self.assertTrue(any(row["id"] == "source-changed" for row in result["errors"]))

    @patch.object(v.bump_jobs, "run")
    def test_scope_head_changes_during_last_component_are_not_accepted(self, run):
        scope = self.supplemental_scope()
        def execute(root, args, **kwargs):
            if "+Extra" in args:
                self.git("commit", "--quiet", "--allow-empty", "-m", "concurrent HEAD change")
            return self.run_tool(root, args, **kwargs)
        run.side_effect = execute
        result = v.build_scope(self.root, scope=scope)
        self.assertTrue(all(item["source_stable"] for item in result["builds"]))
        self.assertEqual(result["builds"][0]["source_identity"], result["builds"][1]["source_identity"])
        self.assertFalse(result["source_stable"])
        self.assertFalse(result["completed"])

    @patch.object(v.bump_jobs, "run")
    def test_scope_cancellation_propagates_without_running_next_component(self, run):
        scope = self.supplemental_scope()
        def execute(root, args, **kwargs):
            if args[-1] == "--version":
                return self.run_tool(root, args, **kwargs)
            raise v.bump_jobs.JobCancelled("cancelled fixture")
        run.side_effect = execute
        with self.assertRaises(v.bump_jobs.JobCancelled):
            v.build_scope(self.root, scope=scope)
        self.assertEqual(sum("--rehash" in call.args[1] for call in run.call_args_list), 1)
        self.assertEqual(list((self.root / ".unity/artifacts/records").glob("*.json")), [])

    @patch.object(v.bump_jobs, "run")
    def test_scope_existing_cancellation_is_checked_before_any_command(self, run):
        event = Event()
        event.set()
        with v.bump_jobs.cancellation_scope(event), self.assertRaises(v.bump_jobs.JobCancelled):
            v.build_scope(self.root, scope=self.scope)
        run.assert_not_called()

    @patch.object(v.bump_jobs, "run")
    def test_scope_keeps_one_reentrant_build_lock_across_both_components(self, run):
        scope = self.supplemental_scope()
        locks = []
        def execute(root, args, **kwargs):
            locks.append(v.bump_jobs._held_build_locks.get())
            return self.run_tool(root, args, **kwargs)
        run.side_effect = execute
        v.build_scope(self.root, scope=scope)
        self.assertTrue(locks)
        self.assertTrue(all(held == locks[0] and len(held) == 1 for held in locks))
        self.assertEqual(v.bump_jobs._held_build_locks.get(), ())

    @patch.object(v.bump_jobs, "run")
    def test_scope_operational_exception_does_not_return_partial_aggregate(self, run):
        scope = self.supplemental_scope()
        def execute(root, args, **kwargs):
            if "+Extra" in args:
                raise OSError("offline fixture tool failure")
            return self.run_tool(root, args, **kwargs)
        run.side_effect = execute
        with self.assertRaisesRegex(OSError, "fixture tool failure"):
            v.build_scope(self.root, scope=scope)
        records = [json.loads(path.read_text()) for path in (self.root / ".unity/artifacts/records").glob("*.json")]
        self.assertEqual([row["kind"] for row in records], ["bump_workflow_build"])

    @patch.object(v.bump_jobs, "run")
    def test_fresh_build_retains_only_project_outputs_dependencies_untouched(self, run):
        run.side_effect = self.run_tool
        self.write(".lake/build/lib/lean/Example.olean", "old-output")
        dep = self.write(".lake/packages/mathlib/.lake/build/lib/Mathlib.olean", "dependency-cache")
        result = v.build(self.root, scope=self.scope, fresh_project=True)
        self.assertEqual(dep.read_text(), "dependency-cache")
        retained = self.root / result["fresh_project"]["retained_outputs"]
        self.assertEqual((retained / "lib/lean/Example.olean").read_text(), "old-output")

    def test_unsafe_fresh_directory_rejected(self):
        for name in (".", ".lake", ".lake/packages", "vendor", "../out", "/tmp/out", ".unity"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                v._fresh_project_outputs(self.root, name)

    def test_fresh_directory_cannot_contain_tracked_source(self):
        self.write("build/Source.lean", "def x := 1")
        self.git("add", "build/Source.lean")
        with self.assertRaisesRegex(ValueError, "tracked"):
            v._fresh_project_outputs(self.root, "build")

    def test_binary_patch_checks_all_current_files(self):
        (self.root / "image.bin").write_bytes(bytes(range(256)))
        self.write("Example.lean", "theorem first : True := by trivial\ntheorem second : True := by trivial\n")
        result = v._patch_replay(self.root, self.base, v._files(self.root), self.root / ".unity/artifacts")
        self.assertTrue(result["passed"])
        self.assertEqual(result["checked_files"], 5)

    @patch.object(v.bump_jobs, "run")
    def test_final_builds_supplemental_modules_and_fresh_snapshot(self, run):
        run.side_effect = self.run_tool
        self.write("Extra.lean", "def extra := 1\n")
        self.scope["selected_modules"]["Extra"] = "Extra.lean"
        snapshot = v.verify_final(self.root, base_sha=self.base, scope=self.scope)
        self.assertTrue(snapshot["passed"])
        self.assertEqual(len(snapshot["builds"]), 2)
        self.assertIn("Extra.lean", snapshot["checked_files"])
        self.assertTrue(snapshot["builds"][0]["fresh_project"]["fresh"])

    def candidate(self):
        old = {"id": "a", "path": "Example.lean", "kind": "declaration", "severity": "error", "line": 1, "message": "first error"}
        task = {"files": ["Example.lean"], "chunk_ids": ["c"]}
        inventory = {"chunks": {"c": {"path": "Example.lean", "start_line": 1, "end_line": 2}},
                     "files": {"Example.lean": {"imports": []}, "Other.lean": {"imports": []}, "Dep.lean": {"imports": ["Example"]}}}
        return old, task, inventory

    def test_partial_same_file_progress_can_integrate(self):
        old, task, inventory = self.candidate()
        sibling = {**old, "id": "b", "line": 4, "message": "sibling error"}
        build = {"passed": False, "errors": [sibling], "checked_files": [], "unmapped": [], "source_stable": True}
        chunk = inventory["chunks"]["c"]
        chunk.update(kind="theorem", name="owned")
        self.assertTrue(v.candidate_progress([old, sibling], build, task, inventory,
                                             candidate_chunks=inventory["chunks"])["accepted"])

    def test_disappeared_diagnostic_behind_import_failure_not_progress(self):
        old, task, inventory = self.candidate()
        error = {**old, "kind": "import", "message": "unknown module"}
        build = {"passed": False, "errors": [error], "checked_files": [], "unmapped": []}
        self.assertFalse(v.candidate_progress([old], build, task, inventory)["accepted"])

    def test_resolved_import_with_reached_declaration_is_provisional_progress(self):
        old = {"id": "import-old", "path": "Example.lean", "kind": "import", "severity": "error",
               "line": None, "message": "bad import 'Old.Module'"}
        task = {"kind": "command", "files": ["Example.lean"], "chunk_ids": []}
        inventory = {"files": {"Example.lean": {"imports": []}},
                     "chunks": {"c": {"path": "Example.lean", "kind": "theorem", "name": "next",
                                        "start_line": 10, "end_line": 15}}}
        body = {"path": "Example.lean", "kind": "declaration", "severity": "error", "line": 12,
                "message": "newly exposed proof error"}
        build = {"passed": False, "errors": [body], "checked_files": [], "unmapped": [], "source_stable": True}
        result = v.candidate_progress([old], build, task, inventory, candidate_chunks=inventory["chunks"])
        self.assertTrue(result["accepted"])
        self.assertEqual(result["import_reach_evidence"]["Example.lean"]["error_line"], 12)
        self.assertEqual(result["resolved_diagnostic_ids"], ["import-old"])
        self.assertEqual(result["remaining_errors"], [body])
        self.assertFalse(build["passed"])
        # A main-checkout inventory alone cannot establish candidate reach.
        self.assertFalse(v.candidate_progress([old], build, task, inventory)["accepted"])

    def test_resolved_import_needs_real_reached_declaration_and_full_guards(self):
        old = {"id": "import-old", "path": "Example.lean", "kind": "import", "severity": "error",
               "line": None, "message": "bad import 'Old.Module'"}
        task = {"kind": "command", "files": ["Example.lean"], "chunk_ids": []}
        chunk = {"path": "Example.lean", "kind": "theorem", "name": "next", "start_line": 10, "end_line": 15}
        inventory = {"files": {"Example.lean": {"imports": []}}, "chunks": {"c": chunk}}
        body = {"path": "Example.lean", "kind": "declaration", "severity": "error", "line": 12,
                "message": "newly exposed proof error"}
        good = {"passed": False, "errors": [body], "checked_files": [], "unmapped": [], "source_stable": True}
        cases = {
            "disappeared_only": ({**good, "errors": []}, task, inventory, [old]),
            "before_declaration": ({**good, "errors": [{**body, "line": 9}]}, task, inventory, [old]),
            "after_declaration_range": ({**good, "errors": [{**body, "line": 16}]}, task, inventory, [old]),
            "not_located": ({**good, "errors": [{**body, "line": None}]}, task, inventory, [old]),
            "warning": ({**good, "errors": [{**body, "severity": "warning"}]}, task, inventory, [old]),
            "import_still_blocked": ({**good, "errors": [body, old]}, task, inventory, [old]),
            "unmapped": ({**good, "unmapped": [{"message": "I/O"}]}, task, inventory, [old]),
            "unstable": ({**good, "source_stable": False}, task, inventory, [old]),
            "stability_unknown": ({k:v for k,v in good.items() if k != "source_stable"}, task, inventory, [old]),
            "excluded": (good, task, {**inventory, "chunks": {"c": {**chunk, "scope_excluded": True}}}, [old]),
            "after_exit": (good, task, {**inventory, "chunks": {"c": {**chunk, "after_exit": True}}}, [old]),
            "no_declaration": (good, task, {**inventory, "chunks": {}}, [old]),
            "unrelated_regression": ({**good, "errors": [body, {**body, "path": "Other.lean"}]}, task, inventory, [old]),
            "not_import": (good, task, inventory, [{**old, "kind": "declaration"}]),
            "not_command": (good, {**task, "kind": "repair"}, inventory, [old]),
        }
        for label, (build, assignment, indexed, before) in cases.items():
            with self.subTest(label=label):
                self.assertFalse(v.candidate_progress(before, build, assignment, indexed, candidate_chunks=indexed["chunks"])["accepted"])

    def test_grouped_command_import_progress_uses_candidate_declaration_reach(self):
        imports = [
            {"id": "old-import-a", "path": "Example.lean", "kind": "import", "severity": "error",
             "line": None, "message": "bad import 'Old.A'"},
            {"id": "old-import-b", "path": "Example.lean", "kind": "import", "severity": "error",
             "line": None, "message": "bad import 'Old.B'"},
        ]
        task = {"kind": "command", "files": ["Example.lean"], "chunk_ids": ["c1", "c2"]}
        chunks = {
            "c1": {"path": "Example.lean", "kind": "theorem", "name": "first",
                   "start_line": 10, "end_line": 12},
            "c2": {"path": "Example.lean", "kind": "theorem", "name": "second",
                   "start_line": 14, "end_line": 17},
        }
        inventory = {"files": {"Example.lean": {"imports": []}}, "chunks": chunks}
        candidate_chunks = {key: dict(value) for key, value in chunks.items()}
        body_errors = [{"id": "body-2", "path": "Example.lean", "kind": "declaration", "severity": "error",
                        "line": 15, "message": "second proof still fails"}]
        build = {"passed": False, "source_stable": True, "errors": body_errors,
                 "checked_files": [], "unmapped": []}
        result = v.candidate_progress(imports, build, task, inventory, candidate_chunks=candidate_chunks)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(set(result["resolved_diagnostic_ids"]), {"old-import-a", "old-import-b"})
        self.assertEqual(result["import_reach_evidence"]["Example.lean"]["error_line"], 15)
        self.assertEqual(result["remaining_errors"], body_errors)

        # A clean assigned file is also positive reach when an unrelated
        # downstream file keeps the overall build from passing.
        downstream = {"path": "Dep.lean", "kind": "declaration", "severity": "error",
                      "line": 20, "message": "dependent proof still fails"}
        downstream_inventory = {"files": {"Example.lean": {"imports": []},
                                           "Dep.lean": {"imports": ["Example"]}},
                                "chunks": chunks}
        checked_build = {**build, "errors": [downstream], "checked_files": ["Example.lean"]}
        checked_result = v.candidate_progress(imports, checked_build, task, downstream_inventory)
        self.assertTrue(checked_result["accepted"], checked_result)
        self.assertEqual(set(checked_result["resolved_diagnostic_ids"]),
                         {"old-import-a", "old-import-b"})
        self.assertEqual(checked_result["import_reach_evidence"]["Example.lean"],
                         {"checked_file": True})

        # An entirely successful build is also valid partial-task completion.
        clean = {**build, "passed": True, "errors": [], "checked_files": ["Example.lean"]}
        self.assertTrue(v.candidate_progress(imports, clean, task, inventory,
                                             candidate_chunks=candidate_chunks)["accepted"])

        blocked_cases = {
            "still_bad_import": ({**build, "errors": [*body_errors, imports[0]]}, candidate_chunks),
            "stale_identity": ({**build, "source_stable": False}, candidate_chunks),
            "unknown_identity": ({key: value for key, value in build.items() if key != "source_stable"}, candidate_chunks),
            "missing_ranges": (build, {}),
            "other_file_error": ({**build, "errors": [{**body_errors[0], "path": "Other.lean"}]}, candidate_chunks),
            "unmapped": ({**build, "unmapped": [{"message": "compiler output was not located"}]}, candidate_chunks),
        }
        for label, (candidate_build, ranges) in blocked_cases.items():
            with self.subTest(label=label):
                self.assertFalse(v.candidate_progress(imports, candidate_build, task, inventory,
                                                      candidate_chunks=ranges)["accepted"])

        inherited_only = {**task, "chunk_ids": ["inherited-missing"]}
        self.assertFalse(v.candidate_progress(imports, build, inherited_only, inventory,
                                              candidate_chunks=candidate_chunks)["accepted"])

        # A changed message in a still-failing declaration is not declaration
        # progress when no prior import error was resolved.
        old_declaration = {"id": "old-body", "path": "Example.lean", "kind": "declaration",
                           "severity": "error", "line": 15, "message": "old goal"}
        changed_only = {**build, "errors": [{**body_errors[0], "message": "new goal"}]}
        result = v.candidate_progress([old_declaration], changed_only, task, inventory,
                                      candidate_chunks=candidate_chunks)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["resolved_diagnostic_ids"], [])

    def test_grouped_import_and_declaration_reach_cover_each_assigned_file(self):
        old_import = {"id": "old-import", "path": "A.lean", "kind": "import", "severity": "error",
                      "line": None, "message": "bad import 'Old.Module'"}
        old_declaration = {"id": "old-decl", "path": "B.lean", "kind": "declaration",
                           "severity": "error", "line": 2, "message": "old goal"}
        task = {"kind": "command", "files": ["A.lean", "B.lean"],
                "chunk_ids": ["a1", "a2", "b1"]}
        chunks = {
            "a1": {"path": "A.lean", "kind": "theorem", "name": "a1", "start_line": 1, "end_line": 3},
            "a2": {"path": "A.lean", "kind": "theorem", "name": "a2", "start_line": 6, "end_line": 8},
            "b1": {"path": "B.lean", "kind": "theorem", "name": "b1", "start_line": 1, "end_line": 4},
        }
        inventory = {"files": {"A.lean": {"imports": []}, "B.lean": {"imports": []}}, "chunks": chunks}
        candidate_chunks = {key: dict(value) for key, value in chunks.items()}
        a_error = {"id": "a-error", "path": "A.lean", "kind": "declaration", "severity": "error",
                   "line": 7, "message": "new A proof failure"}
        b_later = {"id": "b-later", "path": "B.lean", "kind": "declaration", "severity": "error",
                   "line": 10, "message": "later B proof failure"}
        build = {"passed": False, "source_stable": True, "errors": [a_error, b_later],
                 "checked_files": [], "unmapped": []}
        result = v.candidate_progress([old_import, old_declaration], build, task, inventory,
                                      candidate_chunks=candidate_chunks)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(set(result["resolved_diagnostic_ids"]), {"old-import", "old-decl"})
        self.assertEqual(result["import_reach_evidence"]["A.lean"]["error_line"], 7)
        self.assertEqual(result["declaration_reach_evidence"]["b1"]["path"], "B.lean")

        # A later error in B cannot stand in for current candidate reach in A.
        no_a_reach = {**build, "errors": [b_later]}
        rejected = v.candidate_progress([old_import, old_declaration], no_a_reach, task, inventory,
                                        candidate_chunks=candidate_chunks)
        self.assertFalse(rejected["accepted"])
        self.assertNotIn("A.lean", rejected["import_reach_evidence"])

    def test_same_message_in_later_declaration_does_not_mask_owned_fix(self):
        old = {"id": "old-goal", "path": "Example.lean", "kind": "declaration", "severity": "error",
               "line": 3, "message": "unsolved goals"}
        task = {"kind": "repair", "files": ["Example.lean"], "chunk_ids": ["c"]}
        original = {"path": "Example.lean", "kind": "theorem", "name": "owned", "start_line": 1, "end_line": 5}
        current = {**original, "end_line": 8}
        inventory = {"files": {"Example.lean": {"imports": []}}, "chunks": {"c": original}}
        later = {**old, "id": "later", "line": 12}
        build = {"passed": False, "errors": [later], "checked_files": [], "unmapped": [], "source_stable": True}
        result = v.candidate_progress([old], build, task, inventory, candidate_chunks={"c": current})
        self.assertTrue(result["accepted"])
        self.assertEqual(result["resolved_diagnostic_ids"], ["old-goal"])
        self.assertEqual(result["remaining_errors"], [later])
        self.assertFalse(build["passed"])

    def test_owned_resolution_requires_current_declaration_and_later_reach(self):
        old = {"id": "old-goal", "path": "Example.lean", "kind": "declaration", "severity": "error",
               "line": 3, "message": "unsolved goals"}
        task = {"kind": "repair", "files": ["Example.lean"], "chunk_ids": ["c"]}
        original = {"path": "Example.lean", "kind": "theorem", "name": "owned", "start_line": 1, "end_line": 5}
        current = {**original, "end_line": 8}
        inventory = {"files": {"Example.lean": {"imports": []}}, "chunks": {"c": original}}
        later = {**old, "id": "later", "line": 12}
        good = {"passed": False, "errors": [later], "checked_files": [], "unmapped": [], "source_stable": True}
        cases = {
            "missing_candidate": (good, None),
            "removed_declaration": (good, {}),
            "changed_kind": (good, {"c": {**current, "kind": "axiom"}}),
            "after_exit": (good, {"c": {**current, "after_exit": True}}),
            "excluded": (good, {"c": {**current, "scope_excluded": True}}),
            "still_inside_owned_range": ({**good, "errors": [{**later, "line": 7}]}, {"c": current}),
            "changed_error_inside_owned_range": ({**good, "errors": [later, {**later, "line": 7, "message": "new failure"}]}, {"c": current}),
            "unlocated_same_file": ({**good, "errors": [later, {**later, "line": None}]}, {"c": current}),
            "import_block": ({**good, "errors": [later, {**later, "kind": "import", "line": 1}]}, {"c": current}),
            "unmapped": ({**good, "unmapped": [{"message": "I/O"}]}, {"c": current}),
            "unstable": ({**good, "source_stable": False}, {"c": current}),
            "stability_unknown": ({k:v for k,v in good.items() if k != "source_stable"}, {"c": current}),
            "outside_regression": ({**good, "errors": [later, {**later, "path": "Other.lean", "message": "new error"}]}, {"c": current}),
        }
        for label, (build, indexed) in cases.items():
            with self.subTest(label=label):
                self.assertFalse(v.candidate_progress([old], build, task, inventory, candidate_chunks=indexed)["accepted"])

    def test_shifted_candidate_range_and_partial_multiple_chunks(self):
        first = {"id": "first", "path": "Example.lean", "kind": "declaration", "severity": "error",
                 "line": 3, "message": "unsolved goals"}
        second = {**first, "id": "second", "line": 9}
        task = {"kind": "repair", "files": ["Example.lean"], "chunk_ids": ["c1", "c2"]}
        original = {"c1": {"path": "Example.lean", "kind": "theorem", "name": "first", "start_line": 1, "end_line": 5},
                    "c2": {"path": "Example.lean", "kind": "theorem", "name": "second", "start_line": 7, "end_line": 10}}
        current = {"c1": {**original["c1"], "start_line": 4, "end_line": 8},
                   "c2": {**original["c2"], "start_line": 10, "end_line": 14}}
        inventory = {"files": {"Example.lean": {"imports": []}}, "chunks": original}
        remaining = {**second, "line": 12}
        build = {"passed": False, "errors": [remaining], "checked_files": [], "unmapped": [], "source_stable": True}
        result = v.candidate_progress([first, second], build, task, inventory, candidate_chunks=current)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["resolved_diagnostic_ids"], ["first"])
        self.assertEqual(set(result["declaration_reach_evidence"]), {"c1"})
        self.assertEqual(result["remaining_errors"], [remaining])
        # Baseline end was line 5, but a candidate failure at 7 is still inside
        # the shifted first declaration and must not count as reaching past it.
        blocked = {**build, "errors": [{**first, "line": 7}, remaining]}
        self.assertFalse(v.candidate_progress([first, second], blocked, task, inventory, candidate_chunks=current)["accepted"])
        self.assertFalse(v.candidate_progress([first, second], build, task, inventory, candidate_chunks={"c1": current["c1"]})["accepted"])

    def test_mixed_inherited_missing_chunks_do_not_mask_live_declaration_progress(self):
        old = {"id": "old-goal", "path": "Example.lean", "kind": "declaration", "severity": "error",
               "line": 3, "message": "unsolved goals"}
        task = {"kind": "command", "files": ["Example.lean"], "chunk_ids": ["live", "inherited-missing"]}
        original = {"path": "Example.lean", "kind": "theorem", "name": "owned", "start_line": 1, "end_line": 5}
        current = {**original, "end_line": 8}
        inventory = {"files": {"Example.lean": {"imports": []}}, "chunks": {"live": original}}
        later = {**old, "id": "later", "line": 12}
        build = {"passed": False, "errors": [later], "checked_files": [], "unmapped": [], "source_stable": True}
        result = v.candidate_progress([old], build, task, inventory, candidate_chunks={"live": current})
        self.assertTrue(result["accepted"])
        self.assertEqual(result["resolved_diagnostic_ids"], ["old-goal"])
        self.assertEqual(result["inherited_missing_chunk_ids"], ["inherited-missing"])
        self.assertFalse(v.candidate_progress([old], build, task, inventory, candidate_chunks={})["accepted"])
        self.assertFalse(v.candidate_progress([old], {**build, "passed": True}, task, inventory, candidate_chunks={})["accepted"])
        blocked = {**build, "errors": [{**later, "line": 7}]}
        self.assertFalse(v.candidate_progress([old], blocked, task, inventory, candidate_chunks={"live": current})["accepted"])
        changed_inside = {**build, "errors": [later, {**later, "line": 7, "message": "new failure"}]}
        self.assertFalse(v.candidate_progress([old], changed_inside, task, inventory, candidate_chunks={"live": current})["accepted"])

    def test_fallback_cannot_use_stale_range_for_another_owned_file(self):
        old = {"id": "old", "path": "A.lean", "kind": "declaration", "severity": "error", "line": 1,
               "message": "unsolved goals"}
        task = {"kind": "repair", "files": ["A.lean", "B.lean"], "chunk_ids": ["a", "b"]}
        a = {"path": "A.lean", "kind": "theorem", "name": "a", "start_line": 1, "end_line": 3}
        b = {"path": "B.lean", "kind": "theorem", "name": "b", "start_line": 1, "end_line": 3}
        inventory = {"files": {"A.lean": {"imports": []}, "B.lean": {"imports": []}}, "chunks": {"a": a, "b": b}}
        current = {"a": a, "b": {**b, "end_line": 10}}
        after = [{**old, "id": "later", "line": 12}, {**old, "path": "B.lean", "line": 5, "message": "still broken"}]
        build = {"passed": False, "errors": after, "checked_files": [], "unmapped": [], "source_stable": True}
        self.assertFalse(v.candidate_progress([old], build, task, inventory, candidate_chunks=current)["accepted"])

    def test_unreached_chunk_cannot_be_marked_repaired(self):
        old, task, inventory = self.candidate()
        build = {"passed": False, "errors": [], "checked_files": [], "unmapped": []}
        self.assertFalse(v.candidate_progress([old], build, task, inventory)["accepted"])

    def test_unrelated_regression_rejected(self):
        old, task, inventory = self.candidate()
        build = {"passed": False, "errors": [{**old, "path": "Other.lean"}], "checked_files": ["Example.lean"]}
        self.assertFalse(v.candidate_progress([old], build, task, inventory)["accepted"])

    def test_newly_exposed_dependent_error_allowed(self):
        old, task, inventory = self.candidate()
        build = {"passed": False, "errors": [{**old, "path": "Dep.lean"}], "checked_files": ["Example.lean"]}
        self.assertTrue(v.candidate_progress([old], build, task, inventory)["accepted"])
        before = {"diagnostics": [old], "checked_files": ["Dep.lean"]}
        self.assertFalse(v.candidate_progress(before, build, task, inventory)["accepted"])

    def report_fixture(self):
        identity = {"main_sha": "head", "scope": self.scope}
        identity["sha256"] = v.digest(identity)
        snapshot = {"snapshot_id": "s", "passed": True, "main_sha": "head", "scope": self.scope,
                    "authors": ["Writer"],
                    "source_identity": identity, "checked_files": ["Example.lean"], "hole_audit": {"passed": True, "issues": []},
                    "patch_replay": {"passed": True}, "issues": [], "builds": [{"fresh_project": {"fresh": True},
                        "passed": True, "completed": True, "returncode": 0, "source_stable": True, "errors": []}]}
        snapshot["sha256"] = v.digest(snapshot)
        state = {"phase": "complete", "main_sha": "head", "candidates": {"c": {"status": "merged", "author": "Writer"}},
                 "review": {"reviewer": "Writer"},
                 "workflow_changes": [{"problem": "race", "change": "serialize", "result": "passed"}]}
        verdict = {"verdict": "approved", "author": "Writer", "snapshot_id": "s", "snapshot_sha256": snapshot["sha256"]}
        return state, snapshot, verdict

    def test_primary_contributor_review_is_accepted_and_snapshot_bound(self):
        state, snapshot, verdict = self.report_fixture()
        self.assertEqual(v.completion_report(state, snapshot, verdict)["status"], "accepted")
        for key, value in (("author", "Other"), ("snapshot_id", "other"),
                           ("snapshot_sha256", "stale"), ("verdict", "rejected")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                v.completion_report(state, snapshot, {**verdict, key: value})

    def test_report_requires_controller_assigned_primary_not_verdict_author(self):
        for reviewer in (None, "", "Other"):
            state, snapshot, verdict = self.report_fixture()
            state["review"] = {} if reviewer is None else {"reviewer": reviewer}
            with self.subTest(reviewer=reviewer), self.assertRaisesRegex(ValueError, "primary review"):
                v.completion_report(state, snapshot, verdict)

    def test_primary_approval_does_not_bypass_reopened_tasks(self):
        for field in ("reopen_task_ids", "reopen_tasks"):
            state, snapshot, verdict = self.report_fixture()
            verdict[field] = ["task"]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "primary review"):
                v.completion_report(state, snapshot, verdict)

    def test_mutated_passed_snapshot_rejected(self):
        state, snapshot, verdict = self.report_fixture()
        snapshot["scope"] = {}
        with self.assertRaises(ValueError):
            v.completion_report(state, snapshot, verdict)

    def test_pass_flag_cannot_replace_build_audit_and_patch_receipts(self):
        for field in ("builds", "hole_audit", "patch_replay", "checked_files"):
            state, snapshot, verdict = self.report_fixture()
            snapshot[field] = [] if field in {"builds", "checked_files"} else {}
            snapshot["sha256"] = v.digest({k: value for k, value in snapshot.items() if k != "sha256"})
            verdict["snapshot_sha256"] = snapshot["sha256"]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "lacks complete"):
                v.completion_report(state, snapshot, verdict)

    def test_documented_excluded_removal_is_reviewable_not_frozen_bytes(self):
        self.write("Old.lean", "def old := 1\n")
        self.git("add", "Old.lean")
        self.git("commit", "--quiet", "-m", "archive")
        base = self.git("rev-parse", "HEAD")
        (self.root / "Old.lean").unlink()
        scope = {**self.scope, "excluded_files": {"Old.lean": "obsolete archive; deletion requires diff review"}}
        audit = v.audit_sources(self.root, base, scope)
        self.assertTrue(audit["passed"])
        self.assertEqual(audit["removed_files"], ["Old.lean"])

    def test_new_unclassified_module_requires_scope_review(self):
        self.write("Unknown.lean", "def newSource := 3\n")
        audit = v.audit_sources(self.root, self.base, self.scope)
        self.assertTrue(any(i["kind"] == "unclassified_source_module" for i in audit["issues"]))

    @patch.object(v.bump_jobs, "run")
    def test_final_failure_is_repairable_evidence_not_exception(self, run):
        def execute(root, args, **kw):
            if args[-1] == "--version":
                return self.run_tool(root, args, **kw)
            return subprocess.CompletedProcess(args, 1, "Example.lean:2:1: error: tactic failed\n", "")
        run.side_effect = execute
        snapshot = v.verify_final(self.root, base_sha=self.base, scope=self.scope, config_revision=3)
        self.assertFalse(snapshot["passed"])
        self.assertEqual(snapshot["config_revision"], 3)
        self.assertEqual(snapshot["diagnostics"][0]["message"], "tactic failed")

    def test_two_records_are_separate_unique_artifacts(self):
        state, snapshot, verdict = self.report_fixture()
        one = v.persist_report(self.root, state, snapshot, verdict)
        two = v.persist_report(self.root, state, snapshot, verdict)
        self.assertEqual(set(one["artifacts"]), {"project_changes", "workflow_changes", "final_report"})
        self.assertNotEqual(one["artifacts"]["project_changes"]["artifact_id"], two["artifacts"]["project_changes"]["artifact_id"])


    @patch.object(v.bump_jobs, "run")
    def test_required_checks_are_exact_and_bound_to_current_source(self, run):
        commands = [["lake", "build"], ["lake", "build", "Example"], ["lake", "test"]]
        run.side_effect = self.run_tool
        snapshot = v.verify_final(self.root, base_sha=self.base, scope=self.scope,
                                  config_revision=3, required_checks=commands, check_revision=2)
        self.assertTrue(snapshot["passed"])
        self.assertEqual([r["command"] for r in snapshot["project_checks"]], commands)
        self.assertTrue(all(r["before"] == snapshot["source_identity"] == r["after"] for r in snapshot["project_checks"]))
        state = {"required_project_checks": commands, "project_check_revision": 2}
        v.require_project_check_receipts(state, snapshot)
        for field, value in (("returncode", 1), ("command", ["lake", "test"]),
                             ("before", {}), ("after", {}), ("config_revision", 4), ("log_ref", {})):
            bad = deepcopy(snapshot)
            bad["project_checks"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                v.require_project_check_receipts(state, bad)
        for key, value in (("required_project_checks", [["lake", "test"]]), ("project_check_revision", 3)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                v.require_project_check_receipts({**state, key: value}, snapshot)

    @patch.object(v.bump_jobs, "run")
    def test_failed_or_source_mutating_check_is_never_passed(self, run):
        def execute(root, args, **kwargs):
            if args == ["lake", "test"]:
                self.write("Example.lean", "def changed := 1\n")
                return subprocess.CompletedProcess(args, 1, "test failed", "")
            return self.run_tool(root, args, **kwargs)
        run.side_effect = execute
        snapshot = v.verify_final(self.root, base_sha=self.base, scope=self.scope,
                                  required_checks=[["lake", "test"]])
        self.assertFalse(snapshot["passed"])
        self.assertTrue(any(i["kind"] == "required_project_check_failed" for i in snapshot["issues"]))
        with self.assertRaises(ValueError):
            v.require_project_check_receipts({"required_project_checks": [["lake", "test"]]}, snapshot)

    def test_required_check_argv_validation_is_bounded_and_idempotent(self):
        from unity.bump import bump_planner as checks
        state = {}
        commands = [["lake", "build", "Example"], ["lake", "test"]]
        # Exercise idempotence with a real initialized event list.
        state.update(events=[], revision=0)
        checks.add_to_state(state, commands, "user")
        before = deepcopy(state)
        checks.add_to_state(state, commands, "user")
        self.assertEqual(state, before)
        for bad in ([["lake", "build", "--help"]], [["sh", "-c", "true"]],
                    [["lake", "test", "--help"]], [["lake", "build", "x;rm"]],
                    [["lake", "build", "x" * 201]], [["lake", "test"]] * 33):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                checks.normalize(bad)


    def test_exact_project_checks_reject_ambiguous_lake_options(self):
        from unity.bump import bump_planner as checks
        with self.assertRaisesRegex(ValueError, "configured Lake options"):
            v.verify_final(self.root, base_sha=self.base, scope=self.scope,
                           lake_args=["-Kenv=dev"], required_checks=[["lake", "test"]])
        state = {"required_project_checks": [["lake", "test"]], "config": {"lake_args": ["-Kenv=dev"]}}
        with self.assertRaisesRegex(ValueError, "configured or pending Lake options"):
            checks.add_to_state(state, [["lake", "test"]], "user")
        pending = {"config_requests": {"p": {"status": "pending", "requested_config": {"lake_args": ["-Kx=y"]}}}}
        with self.assertRaisesRegex(ValueError, "pending Lake options"):
            checks.add_to_state(pending, [["lake", "test"]], "user")
        with self.assertRaisesRegex(ValueError, "configured Lake options"):
            v.require_project_check_receipts(state, {})
        with self.assertRaisesRegex(ValueError, "configured Lake options"):
            v.require_project_check_receipts({"required_project_checks": [["lake", "test"]]}, {"lake_args": ["-Kenv=dev"]})

    @patch.object(v.bump_jobs, "run")
    def test_cancelled_check_never_produces_a_passed_snapshot(self, run):
        def execute(root, args, **kwargs):
            if args == ["lake", "test"]:
                raise v.bump_jobs.JobCancelled("stopped")
            return self.run_tool(root, args, **kwargs)
        run.side_effect = execute
        with self.assertRaises(v.bump_jobs.JobCancelled):
            v.verify_final(self.root, base_sha=self.base, scope=self.scope,
                           required_checks=[["lake", "test"]])

    @unittest.skipUnless(os.environ.get("UNITY_BUMP_TEST_LAKE"), "set UNITY_BUMP_TEST_LAKE to an installed Lake")
    def test_real_lake_exact_required_build_and_missing_target(self):
        self.write("lakefile.toml", 'name = "Example"\n[[lean_lib]]\nname = "Example"\n')
        setup = subprocess.run([os.environ["UNITY_BUMP_TEST_LAKE"], "build"], cwd=self.root,
                               capture_output=True, text=True)
        self.assertEqual(setup.returncode, 0, setup.stderr)
        self.git("add", "lakefile.toml", "lake-manifest.json")
        self.git("commit", "--quiet", "-m", "fixture config")
        base = self.git("rev-parse", "HEAD")
        with patch.dict(os.environ, {"UNITY_REAL_LAKE": os.environ["UNITY_BUMP_TEST_LAKE"]}):
            good = v.verify_final(self.root, base_sha=base, scope=self.scope,
                                  required_checks=[["lake", "build", "Example"]])
            self.assertTrue(good["passed"], good["issues"])
            bad = v.verify_final(self.root, base_sha=base, scope=self.scope,
                                 required_checks=[["lake", "build", "MissingTarget"]])
            self.assertFalse(bad["passed"])
            self.assertNotEqual(bad["project_checks"][0]["returncode"], 0)


if __name__ == "__main__":
    unittest.main()
