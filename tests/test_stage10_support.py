"""Check local diagnostics and support commands without an installation change."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from asyncclick.testing import CliRunner

from unity import cli, measure
from unity.config import Paths


class DoctorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = Paths.from_unity_dir(self.root / ".unity")
        self.paths.unity.mkdir()
        self.paths.agents_yaml.write_text(
            "agents:\n"
            "  - {name: A, backend: codex, model: test, api_key: private}\n"
            "  - {name: B, backend: claude_code, model: test}\n"
            "  - {name: C, backend: antigravity, model: test}\n"
        )
        (self.root / "lakefile.toml").touch()
        self.toolchain = self.root / "lean-toolchain"
        self.toolchain.write_text("leanprover/lean4:v4.29.0\n")
        self.enterContext(patch.dict(os.environ, ELAN_TOOLCHAIN=""))
        self.enterContext(patch.object(cli, "load_paths", return_value=self.paths))
        self.enterContext(patch.object(cli, "_version_record", return_value={"version": "test"}))
        self.session = self.enterContext(patch.object(cli, "_run_session", new_callable=AsyncMock))
        self.enterContext(patch.object(cli.shutil, "which", side_effect=lambda t: f"/local/{t}" if t in {"git", "lean", "codex"} else None))
        self.executable = self.enterContext(patch.object(cli.bump.bump_setup, "_actual_executable",
                                                        side_effect=lambda name, version: Path("/tools") / name))
        self.output = {"git": f"worktree {self.root}\0", "/tools/lean": "Lean (version 4.29.0)",
                       "/tools/lake": "Lake version 5.0.0 (Lean version 4.29.0)"}
        self.local = self.enterContext(patch.object(cli.subprocess, "run", side_effect=lambda args, **kwargs:
            subprocess.CompletedProcess(args, 0, self.output[args[0]])))

    async def check(self):
        result = await CliRunner().invoke(cli.doctor, ["--check-only"], catch_exceptions=False)
        self.assertEqual(result.exit_code, 0, result.output)
        self.session.assert_not_awaited()
        self.assertNotIn("private", result.output)
        return json.loads(result.output)

    async def test_check_only_shows_local_tools_and_interactive_support(self):
        report = await self.check()
        self.assertFalse(report["providers_contacted"])
        self.assertEqual(report["workspace_issues"], [])
        self.assertEqual([agent["interactive"] for agent in report["agents"]], [True, True, False])
        self.assertTrue(report["tools"]["codex"])
        self.assertFalse(report["tools"]["claude"])
        self.assertTrue(report["inspectors"]["prove_contract.lean"])
        self.assertEqual(report["toolchain"]["status"], "match")
        self.assertEqual([call.args[0] for call in self.local.call_args_list], [
            ["git", "worktree", "list", "--porcelain", "-z"], ["/tools/lean", "--version"],
            ["/tools/lake", "--version"],
        ])

    async def test_ordinary_doctor_starts_the_primary_after_the_checks(self):
        result = await CliRunner().invoke(cli.doctor, [], catch_exceptions=False)
        self.assertEqual(json.loads(result.output)["toolchain"]["status"], "match")
        self.session.assert_awaited_once_with(cli._DOCTOR_SYSTEM)

    async def test_bad_roster_and_workspace_records_still_give_diagnostics(self):
        (self.paths.unity / "state.json").write_text("[]")
        (self.root / "lakefile.toml").unlink()
        (self.root / ".worktrees/Ada").mkdir(parents=True)
        for roster in ("agents: [private", "agents: [null]", "agents: []"):
            self.paths.agents_yaml.write_text(roster)
            report = await self.check()
            self.assertEqual(report["agents"], [])
            issues = " ".join(report["workspace_issues"])
            for expected in ("agents.yaml", "state.json", "Lake", "Ada"):
                self.assertIn(expected, issues)

    async def test_invalid_model_types_do_not_break_the_json_report(self):
        for model in ("2026-01-01", "true", "{key: private}"):
            self.paths.agents_yaml.write_text(
                "agents:\n  - {name: Ada, backend: codex, model: test}\n"
                f"  - {{name: Bob, backend: codex, model: {model}}}\n")
            with self.subTest(model=model):
                report = await self.check()
                self.assertEqual(report["agents"], [])
                self.assertIn("agents.yaml", " ".join(report["workspace_issues"]))

    async def test_missing_or_unavailable_toolchain_is_unknown(self):
        self.toolchain.unlink()
        self.assertEqual((await self.check())["toolchain"]["status"], "unknown")
        self.executable.assert_not_called()
        self.toolchain.write_text("v4.29.0")
        self.executable.side_effect = ValueError("missing")
        self.assertEqual((await self.check())["toolchain"]["status"], "unknown")
        self.assertTrue(all(call.args[0][0] == "git" for call in self.local.call_args_list))

    async def test_project_tool_does_not_run(self):
        self.executable.side_effect = lambda name, version: self.root / name
        self.assertEqual((await self.check())["toolchain"]["status"], "unknown")
        self.assertEqual(self.local.call_count, 1)

    async def test_override_and_mismatched_release_are_distinct(self):
        with patch.dict(os.environ, ELAN_TOOLCHAIN="v4.28.0"):
            result = (await self.check())["toolchain"]
            self.assertEqual(result["selected"], "leanprover/lean4:v4.28.0")
            self.assertEqual(result["status"], "override differs from project")
        for tool, version in (("/tools/lean", "4.29.0-rc1"), ("/tools/lake", "4.29.01")):
            with patch.dict(self.output, {tool: version}):
                self.assertEqual((await self.check())["toolchain"]["status"], "version mismatch")

    async def test_missing_compiler_does_not_hide_an_incompatible_override(self):
        self.executable.side_effect = ValueError("missing")
        with patch.dict(os.environ, ELAN_TOOLCHAIN="v4.28.0"):
            result = (await self.check())["toolchain"]
        self.assertEqual(result["status"], "override differs from project")
        self.assertEqual(result["selected"], "leanprover/lean4:v4.28.0")
        self.assertNotIn("lean", result)


class SupportTests(unittest.IsolatedAsyncioTestCase):
    async def test_version_json_includes_verification_formats_and_unknown_identity(self):
        identity = {"revision": None, "files_sha256": None}
        with patch.object(measure, "_implementation", return_value=identity), \
             patch.object(cli.metadata, "distribution", side_effect=cli.metadata.PackageNotFoundError):
            result = await CliRunner().invoke(cli.version, ["--json"], catch_exceptions=False)
            plain = await CliRunner().invoke(cli.version, [], catch_exceptions=False)
        record = json.loads(result.output)
        self.assertEqual(record["version"], cli.__version__)
        self.assertIsNone(record["revision"])
        self.assertIsNone(record["files_sha256"])
        self.assertIn("Git revision  unknown", plain.output)
        self.assertIn("Implementation SHA-256  unknown", plain.output)
        formats = record["verification"]
        self.assertEqual(formats["prove_state"], cli.prove.prove_state.SCHEMA_VERSION)
        self.assertEqual(formats["source_contracts"], [2, 3])
        self.assertEqual(formats["fingerprints"], [1, 2])
        self.assertEqual(set(formats["policies"]), {"autoformalize", "formalize", "solve", "bump"})
        self.assertTrue(all(formats["policies"].values()))

    def test_version_uses_only_the_installed_packages_own_release_and_revision(self):
        dist = Mock(version="1.2")
        revision = "a" * 40
        dist.read_text.return_value = json.dumps({"vcs_info": {"commit_id": revision}})
        with patch.object(cli.metadata, "distribution", return_value=dist), \
             patch.object(measure, "_implementation", side_effect=lambda: {"revision": None, "files_sha256": "b"}), \
             patch.object(cli, "_verification_versions", return_value={}):
            dist.locate_file.return_value = Path(cli.__file__).parent
            self.assertEqual(cli._version_record()["revision"], revision)
            self.assertEqual(cli._version_record()["version"], "1.2")
            dist.locate_file.return_value = Path("/other/unity")
            self.assertIsNone(cli._version_record()["revision"])
            self.assertEqual(cli._version_record()["version"], cli.__version__)

    async def test_update_compares_the_new_interpreter_with_the_previous_installation(self):
        formats = {"evidence": 1, "policies": {"bump": "b"}}
        before = {"version": "1", "files_sha256": "a", "verification": formats}
        after = {**before, "version": "2"}
        for data, expected in (
            (json.dumps(after), "unchanged"),
            (json.dumps({**after, "files_sha256": "b"}), "files_sha256"),
            (json.dumps({**after, "verification": {**formats, "evidence": 2}}), "Changed verification inputs (verification)"),
            ("invalid", "Compatibility is unknown"),
        ):
            with self.subTest(expected=expected), patch.object(cli, "_version_record", return_value=before), \
                 patch.object(cli.subprocess, "run", side_effect=[Mock(returncode=0), Mock(stdout=data)]) as run:
                result = await CliRunner().invoke(cli.update, [], catch_exceptions=False)
                self.assertEqual(result.exit_code, 0)
                self.assertIn(expected, result.output)
                self.assertEqual(run.call_args_list[0].args[0], ["uv", "tool", "upgrade", "unity"])
                args = run.call_args_list[1].args[0]
                self.assertEqual(args[:3], [sys.executable, "-I", "-c"])
                self.assertIn("_version_record()", args[3])

    async def test_missing_policy_hashes_cannot_establish_compatibility(self):
        for policies in ({"bump": None}, {"bump": "b", "solve": None}, {}):
            record = {"version": "1", "files_sha256": "a", "verification": {"policies": policies}}
            with self.subTest(policies=policies), patch.object(cli, "_version_record", return_value=record), \
                 patch.object(cli.subprocess, "run", side_effect=[Mock(returncode=0), Mock(stdout=json.dumps(record))]):
                result = await CliRunner().invoke(cli.update, [], catch_exceptions=False)
                self.assertIn("Compatibility is unknown", result.output)
                self.assertNotIn("unchanged", result.output)

    async def test_missing_uv_produces_a_command_error(self):
        for command in (cli.update, cli.uninstall):
            with self.subTest(command=command.name), patch.object(cli, "_version_record", return_value={}), \
                 patch.object(cli.subprocess, "run", side_effect=FileNotFoundError("missing")) as run:
                result = await CliRunner().invoke(command, [], input="y\n", catch_exceptions=False)
                self.assertNotEqual(result.exit_code, 0)
                self.assertIn("uv", result.output.splitlines()[-1])
                run.assert_called_once()

    async def test_failed_update_does_not_claim_a_new_version(self):
        with patch.object(cli, "_version_record", return_value={}), \
             patch.object(cli.subprocess, "run", return_value=Mock(returncode=1)) as run:
            result = await CliRunner().invoke(cli.update, [])
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("update failed", result.output)
            run.assert_called_once()

    async def test_uninstall_describes_retained_files_before_confirmation(self):
        with patch.object(cli.subprocess, "run", return_value=Mock(returncode=0)) as run:
            cancel = await CliRunner().invoke(cli.uninstall, [], input="n\n")
            run.assert_not_called()
            for name in ("project files", ".unity", ".worktrees", "library", "backups"):
                self.assertLess(cancel.output.index(name), cancel.output.index("Uninstall unity"))
            confirm = await CliRunner().invoke(cli.uninstall, [], input="y\n")
            self.assertEqual(confirm.exit_code, 0)
            run.assert_called_once_with(["uv", "tool", "uninstall", "unity"])

    async def test_help_describes_acceptance_and_recovery(self):
        result = await CliRunner().invoke(cli.cli, ["help"], catch_exceptions=False)
        self.assertEqual(result.exit_code, 0)
        acceptance = result.output.split("Acceptance and limits")[1].split("Recovery")[0]
        for command in ("prove", "bump", "solve", "formalize", "autoformalize", "optimize", "create", "verify"):
            self.assertRegex(acceptance, rf"\n  {command}\s")
        for step in ("--continue", "refs/unity/recovery/", "doctor --check-only", "reset --restore"):
            self.assertIn(step, result.output)
