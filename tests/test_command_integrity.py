"""Check worktree recovery and the completion decisions of Create and Verify."""

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import asyncclick as click

from unity import cli, worktree
from unity.config import Paths


class WorktreeRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("commit", "--allow-empty", "-qm", "initial")
        self.tree = worktree.create_worktree("A", self.root)
        self.draft = self.tree / "draft"
        self.draft.write_text("work to retain")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def test_rejected_commit_preserves_files_and_branch_even_on_retry(self):
        hooks = self.root / "hooks"
        hooks.mkdir()
        self.git("config", "core.hooksPath", str(hooks))
        hook = hooks / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        worktree.cleanup_worktree("A", self.tree, self.root)
        self.assertTrue(self.draft.exists())
        with self.assertRaises(RuntimeError):
            worktree.create_worktree("A", self.root)
        self.assertEqual(self.draft.read_text(), "work to retain")
        self.assertEqual(self.git("rev-parse", "worktree/A"), self.git("rev-parse", "HEAD"))

    def test_status_or_stage_failure_keeps_the_worktree(self):
        git = worktree._git
        for operation in ("status", "add"):
            def fail(root, *args, **kwargs):
                if args[0] == operation:
                    raise RuntimeError("unavailable")
                return git(root, *args, **kwargs)

            with self.subTest(operation=operation), patch.object(worktree, "_git", side_effect=fail):
                with self.assertLogs(level="ERROR"):
                    worktree.cleanup_worktree("A", self.tree, self.root)
                self.assertEqual(self.draft.read_text(), "work to retain")
                self.assertEqual(self.git("rev-parse", "worktree/A"), self.git("rev-parse", "HEAD"))

    def test_rescue_is_reachable_after_branch_deletion(self):
        worktree.cleanup_worktree("A", self.tree, self.root)
        self.assertFalse(self.tree.exists())
        refs = self.git("for-each-ref", "--format=%(refname)", "refs/unity/recovery/").splitlines()
        self.assertEqual(len(refs), 1)
        self.assertEqual(self.git("show", refs[0] + ":draft"), "work to retain")

    def test_failed_reference_write_keeps_the_commit_for_retry(self):
        git = worktree._git

        def reject_ref(root, *args, **kwargs):
            if args[0] == "update-ref":
                raise RuntimeError("cannot save recovery reference")
            return git(root, *args, **kwargs)

        with patch.object(worktree, "_git", side_effect=reject_ref), self.assertLogs(level="ERROR"):
            worktree.cleanup_worktree("A", self.tree, self.root)
        self.assertEqual(self.draft.read_text(), "work to retain")
        self.assertEqual(self.git("show", "worktree/A:draft"), "work to retain")
        self.test_rescue_is_reachable_after_branch_deletion()

    def test_clean_worktree_has_no_recovery_commit(self):
        self.draft.unlink()
        worktree.cleanup_worktree("A", self.tree, self.root)
        self.assertFalse(self.tree.exists())
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/unity/recovery/"), "")

    def test_worktree_retains_two_versions_of_the_same_file(self):
        self.git("-C", str(self.tree), "add", "draft")
        self.draft.write_text("later edits")
        with self.assertLogs(level="ERROR"):
            worktree.cleanup_worktree("A", self.tree, self.root)
        self.assertEqual(self.git("-C", str(self.tree), "show", ":draft"), "work to retain")
        self.assertEqual(self.draft.read_text(), "later edits")


class CompletionFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = Paths.from_unity_dir(Path(temporary.name).resolve() / ".unity")
        self.enterContext(chdir(self.paths.project_root))
        (self.paths.unity / "source").mkdir(parents=True)
        (self.paths.unity / "source" / "program.py").write_text("def f(x): return x")
        self.paths.unity_md.write_text("Check f")
        (self.paths.project_root / "Project.lean").write_text("def f (n : Nat) := n")
        self.enterContext(patch.dict(os.environ, MAX_ATTEMPTS="1"))
        agent = SimpleNamespace(name="Ada")
        roster = SimpleNamespace(primary=agent, agents=[agent])
        self.enterContext(patch.object(cli, "load_roster", return_value=roster))
        self.enterContext(patch.object(cli, "build_mcp", return_value={}))
        self.build = self.enterContext(patch.object(cli.lake, "build"))
        self.enterContext(patch.object(cli, "dispatch", side_effect=self.worker))
        self.git("init", "-q")
        self.git("add", "Project.lean")
        self.git("commit", "-qm", "Initial project")
        self.enterContext(patch.object(cli, "run_worktree_phase", new=AsyncMock(side_effect=self.merge_tasks)))
        self.evidence = None
        self.approval = False
        self.failure = False
        self.stop = False
        self.phases = []

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                                        "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
                                       cwd=self.paths.project_root, text=True).strip()

    async def merge_tasks(self, *args):
        """Give the simulated primary a real nonempty commit for each task."""
        command = self.record()["command"]
        for layer in json.loads((self.paths.unity / "dag.json").read_bytes())["layers"]:
            progress = cli.reviewed.graph_progress(self.paths, command)
            for key in layer:
                if key in progress["ready"]:
                    with (self.paths.project_root / "Merged.txt").open("a") as stream:
                        stream.write(f"Completed {key}\n")
                    self.git("add", "Merged.txt")
                    self.git("commit", "-qm", "UNITY: merge chunk " + key, "--", "Merged.txt")
        return []

    def record(self):
        return json.loads((self.paths.unity / "state.json").read_text())

    async def worker(self, *args, **kwargs):
        phase = self.record()["phase"]
        self.phases.append(phase)
        if phase in {"creation", "recreation"}:
            (self.paths.unity / "source/SPEC.md").write_text("Define the identity function.")
        if phase in {"chunking", "rechunking", "semiformalization"}:
            row = {"id": "f", "dependencies": [], "type": "property",
                   "summary": "f preserves its argument", "source_files": ["program.py"]}
            if phase == "semiformalization":
                entry = (self.evidence or {}).get("f", {})
                row["operation"] = dict(file="program.py", line=1, name="f", model="model", pre="pre",
                                        post="post", semantics="impl",
                                        assumptions=entry.get("assumptions", "Integer inputs."))
            (self.paths.unity / "dag.json").write_text(json.dumps({"chunks": [row]}))
        if phase == "critic":
            data = {"approved": self.approval, "verdict": "created" if self.approval else "stalled"}
            if self.evidence is not None:
                data.update(verdict="verified", correspondence=self.evidence)
            (self.paths.unity / "critic.json").write_text(json.dumps(data))
            if self.stop:
                (self.paths.unity / "stop-requested").touch()
        return [RuntimeError("worker error")] if self.failure else [None]


class CompletionTests(CompletionFixture, unittest.IsolatedAsyncioTestCase):
    async def test_exhaustion_and_malformed_approval_cannot_finish(self):
        for command in ("create", "verify"):
            for value in (False, "false", 1, [], None):
                with self.subTest(command=command, value=value):
                    self.approval = value
                    with self.assertRaises(click.ClickException):
                        await cli._run(command, False, "All")
                    self.assertNotEqual(self.record()["phase"], "done")
                    self.assertNotIn("retrospective", self.phases)

    async def test_interruption_cannot_finish_even_after_approval(self):
        self.approval = self.stop = True
        with self.assertRaises(click.ClickException):
            await cli._run("create", False)
        self.assertNotEqual(self.record()["phase"], "done")
        self.assertNotIn("retrospective", self.phases)

    async def test_worker_failure_cannot_advance(self):
        self.failure = self.approval = True
        with self.assertRaisesRegex(click.ClickException, "worker error"):
            await cli._run("create", False)
        self.assertEqual(self.phases, ["architect"])

    async def test_worktree_failure_prevents_critic_review(self):
        self.approval = True
        with patch.object(cli, "run_worktree_phase", return_value=[RuntimeError("worktree error")]):
            with self.assertRaisesRegex(click.ClickException, "worktree error"):
                await cli._run("create", False)
        self.assertNotIn("critic", self.phases)
        self.assertEqual(self.record()["phase"], "formalizing")

    async def test_approved_run_retains_the_phase_order(self):
        self.approval = True
        await cli._run("create", False)
        self.assertEqual(self.phases, ["architect", "exploration", "creation", "chunking", "critic", "retrospective"])
        self.assertEqual(self.record()["phase"], "done")

    async def test_rejected_specification_requires_revision_after_restart(self):
        self.approval = True
        original = self.worker

        async def reject(*args):
            if self.record()["phase"] == "critic":
                (self.paths.unity / "finalized.json").write_text('{"finalized":"false"}')
            return await original(*args)

        with patch.object(cli, "dispatch", side_effect=reject), self.assertRaises(click.ClickException):
            await cli._run("create", False)
        self.phases.clear()
        await cli._run("create", True)
        self.assertEqual(self.phases, ["recreation", "rechunking", "critic", "retrospective"])
        self.assertEqual(self.record()["phase"], "done")

    async def test_retrospective_cannot_replace_the_approval(self):
        self.approval = True
        original = self.worker

        async def replace(*args):
            if self.record()["phase"] == "retrospective":
                (self.paths.unity / "create-approval.json").write_text("{}")
            return await original(*args)

        with patch.object(cli, "dispatch", side_effect=replace), self.assertRaisesRegex(
                click.ClickException, "changed during the retrospective"):
            await cli._run("create", False)
        self.assertNotEqual(self.record()["phase"], "done")

    async def test_rejected_retrospective_resume_cannot_override_critic(self):
        for command in ("create", "verify"):
            with self.subTest(command=command):
                (self.paths.unity / "state.json").write_text(json.dumps({
                    "phase": "retrospective", "command": command}))
                (self.paths.unity / "critic.json").write_text('{"approved": false}')
                with self.assertRaises(click.ClickException):
                    await cli._run(command, True, "All")
                self.assertNotEqual(self.record()["phase"], "done")

    async def test_later_approval_can_finish(self):
        os.environ["MAX_ATTEMPTS"] = "2"
        previous = self.worker

        async def retry(*args, **kwargs):
            self.approval = "critic" in self.phases
            return await previous(*args, **kwargs)

        with patch.object(cli, "dispatch", side_effect=retry):
            await cli._run("create", False)
        self.assertEqual(self.phases.count("critic"), 2)
        self.assertEqual(self.phases.count("retrospective"), 1)
        self.assertEqual(self.record()["phase"], "done")


    async def test_build_or_retrospective_failure_cannot_finish(self):
        self.approval = True
        self.build.side_effect = click.ClickException("failed build")
        with self.assertRaisesRegex(click.ClickException, "failed build"):
            await cli._run("create", False)
        self.assertNotIn("retrospective", self.phases)
        self.build.side_effect = None
        original = self.worker

        async def modify(*args):
            if self.record()["phase"] == "retrospective":
                (self.paths.project_root / "Changed.lean").write_text("def x := 1")
            return await original(*args)

        with patch.object(cli, "dispatch", side_effect=modify), self.assertRaisesRegex(
                click.ClickException, "changed during the retrospective"):
            await cli._run("create", False)
        self.assertEqual(self.record()["phase"], "retrospective")
        with self.assertRaisesRegex(click.ClickException, "no longer matches"):
            await cli._run("create", True)

    async def test_verify_rejects_unsupported_and_incomplete_claims(self):
        self.approval = True
        row = {"kind": "model_proof", "rationale": "Checked identity", "assumptions": "Pure function"}
        for value in ({}, {"f": {}}, {"other": row}, {"f": row},
                      {"f": {**row, "kind": "counterexample"}},
                      {"f": {**row, "kind": "proved", "theorem": "t", "bridge": "t"}},
                      {"f": {**row, "kind": "tested", "theorem": "t", "cases": []}},
                      {"f": {**row, "kind": "tested", "theorem": "t",
                             "cases": [{"input": 1, "program": 1, "model": True}]}}):
            with self.subTest(evidence=value):
                self.evidence = value
                with self.assertRaises(click.ClickException):
                    await cli._run("verify", False, "f")
                self.assertNotIn("retrospective", self.phases)
                self.assertNotEqual(self.record()["phase"], "done")

    async def test_verify_rechecks_targets_and_sources_before_continuation(self):
        with self.assertRaisesRegex(click.ClickException, "without critic approval"):
            await cli._run("verify", False, "f")
        self.phases.clear()
        with self.assertRaisesRegex(click.ClickException, "targets changed"):
            await cli._run("verify", True, "g")
        (self.paths.unity / "source" / "program.py").write_text("def f(x): return 0")
        with self.assertRaisesRegex(click.ClickException, "sources"):
            await cli._run("verify", True, "f")
        self.assertEqual(self.phases, [])

    async def test_verify_continuation_cannot_replace_the_original_properties(self):
        self.approval = True
        self.evidence = {"f": {"kind": "counterexample", "witness": "f(0) = 1",
                               "rationale": "The result differs.", "assumptions": "Integer inputs."}}
        await cli._run("verify", False, "f")
        scope = self.paths.unity / "verify-input.json"
        before = scope.read_bytes()
        original = self.worker

        async def replace(*args):
            result = await original(*args)
            if self.record()["phase"] == "semiformalization":
                path = self.paths.unity / "dag.json"
                plan = json.loads(path.read_bytes())
                plan["chunks"][0]["summary"] = "f returns a value"
                path.write_text(json.dumps(plan))
            return result

        with patch.object(cli, "dispatch", side_effect=replace), self.assertRaisesRegex(
                click.ClickException, "properties changed"):
            await cli._run("verify", True)
        self.assertEqual(scope.read_bytes(), before)
        self.assertEqual(self.record()["phase"], "semiformalization")
        await cli._run("verify", True)
        self.assertEqual(self.record()["phase"], "done")

    async def test_verify_rejects_removed_targets_after_planning(self):
        self.approval = True
        self.evidence = {"g": {"kind": "counterexample", "witness": "g(0) = 1",
                               "rationale": "g(0) differs.", "assumptions": "Integer inputs."}}
        original = self.worker

        async def modify(*args):
            if self.record()["phase"] == "critic":
                path = self.paths.unity / "dag.json"
                dag = json.loads(path.read_text())
                dag["chunks"][0]["id"] = "g"
                path.write_text(json.dumps(dag))
            return await original(*args)

        with patch.object(cli, "dispatch", side_effect=modify), self.assertRaisesRegex(
                click.ClickException, "properties changed"):
            await cli._run("verify", False, "f")

    async def test_unchanged_summary_cannot_hide_a_changed_lean_statement(self):
        original = self.worker
        self.evidence = {"f": {"kind": "counterexample", "witness": "witness",
                               "rationale": "example", "assumptions": "none"}}
        self.approval = True

        async def revise(*args):
            result = await original(*args)
            phase = self.record()["phase"]
            if phase in {"semiformalization", "critic"}:
                path = self.paths.unity / "dag.json"
                plan = json.loads(path.read_bytes())
                plan["chunks"][0]["statement"] = "∀ x, f x = x" if phase == "semiformalization" else "True"
                path.write_text(json.dumps(plan))
            return result

        with patch.object(cli, "dispatch", side_effect=revise), self.assertRaisesRegex(
                click.ClickException, "properties changed"):
            await cli._run("verify", False, "f")

    async def test_verify_retains_narrow_scope_and_reports_counterexample(self):
        from asyncclick.testing import CliRunner

        (self.paths.unity / "source" / "program.py").write_text("def f(x): return 0")
        runner = CliRunner()
        result = await runner.invoke(cli.cli, ["verify", "--targets", "f"])
        self.assertNotEqual(result.exit_code, 0)
        self.approval = True
        self.evidence = {"f": {"kind": "counterexample", "witness": "f(1) = 0",
                               "rationale": "0 differs from 1.", "assumptions": "Integer inputs."}}
        result = await runner.invoke(cli.cli, ["verify", "--continue"])
        self.assertEqual(result.exit_code, 0, (result.exception, result.output))
        report = json.loads((self.paths.unity / "verify-approval.json").read_bytes())
        self.assertEqual(report["inputs"]["targets"], "f")
        self.assertEqual(report["correspondence"], self.evidence)
        self.assertIn("counterexample", result.output)

    async def test_verified_lean_evidence_needs_a_clean_theorem(self):
        tools = Path.home() / ".elan/toolchains/leanprover--lean4---v4.34.1/bin"
        if not (tools / "lake").is_file():
            self.skipTest("Lean 4.34.1 is not installed")
        root = self.paths.project_root
        (root / "Project.lean").unlink()
        (root / "lean-toolchain").write_text("leanprover/lean4:v4.34.1\n")
        (root / "lakefile.toml").write_text('name = "Example"\n[[lean_lib]]\nname = "Example"\n')
        (root / "Example.lean").write_text("def model (x : Nat) := x\n"
            "def pre (_ : Nat) := True\ndef post (x y : Nat) := x = y\ndef impl (n : Nat) := n\n"
            "theorem model_ok : (∀ n, pre n → post n (model n)) ∧ pre 0 ∧ ¬ post 0 1 :=\n"
            "  ⟨fun _ _ => rfl, trivial, by unfold post; decide⟩\n"
            "theorem bridge (n : Nat) : model n = impl n := rfl\n"
            "theorem incomplete : True := by sorry\n")
        self.approval = True
        valid = {"theorem": "model_ok", "rationale": "Identity on Nat", "assumptions": "Natural inputs"}
        self.evidence = {"f": {**valid, "kind": "proved", "bridge": "bridge"}}
        with patch.dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"]):
            # Initialize the manifest as Unity does before workers review a project.
            subprocess.run(["lake", "build"], cwd=root, check=True, capture_output=True)
            await cli._run("verify", False, "f")
            self.assertEqual(self.record()["phase"], "done")
            self.evidence["f"]["bridge"] = "incomplete"
            with self.assertRaisesRegex(click.ClickException, "incomplete"):
                await cli._run("verify", False, "f")
            self.assertNotEqual(self.record()["phase"], "done")

    async def test_model_and_tested_results_remain_distinct(self):
        entry = {"kind": "model_proof", "theorem": "model_ok",
                 "rationale": "The property holds for all model inputs.", "assumptions": "Pure function"}
        self.approval = True
        from unity.orchestrator import _application as app
        x = ["bvar", 1]
        formula = ["forallE", "", "Nat", ["forallE", "", app("pre", ["bvar", 0]),
                                            app("post", x, app("model", x))]]
        guard = app("And", app("pre", "0"), app("Not", app("post", "0", "1")))
        kernel = {name: {"kind": "def"} for name in ("model", "pre", "post")}
        kernel["model_ok"] = {"contract": {"decl": "model_ok", "type": app("And", formula, guard)},
                               "kind": "theorem"}
        source = self.paths.unity / "source"
        cases = [{"input": 1, "program": 1, "model": 1}]
        (source / "trace.json").write_text(json.dumps(dict(
            program="f", model="model", cases=cases, assumptions="Pure function",
            source_sha256=hashlib.sha256((source / "program.py").read_bytes()).hexdigest())))
        api = cli.prove.prove_contract
        with patch.object(api, "inspect", return_value=(kernel, None)), \
                patch.object(api, "freeze_contract", return_value={}), patch.object(api, "verify_final") as check:
            for row in (entry, {**entry, "kind": "tested", "cases": cases, "trace": "trace.json"}):
                self.evidence = {"f": row}
                await cli._run("verify", False, "f")
                report = json.loads((self.paths.unity / "verify-approval.json").read_bytes())
                self.assertEqual(report["correspondence"], self.evidence)
            self.assertEqual(check.call_count, 2)


class BooleanTests(unittest.TestCase):
    def test_invalid_records_are_not_approval(self):
        from unity.orchestrator import read_approved

        temporary = self.enterContext(tempfile.TemporaryDirectory())
        paths = Paths.from_unity_dir(Path(temporary))
        record = paths.unity / "critic.json"
        for value in (True, False, None, 1, "false", [True], {"approved": True}):
            with self.subTest(value=value):
                record.write_text(json.dumps({"approved": value}))
                self.assertIs(read_approved(paths), value is True)
        for data in (b"true", b"[]", b"null", b"\xff", b"{"):
            with self.subTest(data=data):
                record.write_bytes(data)
                self.assertFalse(read_approved(paths))
