"""Interrupt Create and Verify while they publish plans, approvals and results."""

import json
import os
import subprocess
import unittest
from unittest.mock import patch

from test_command_integrity import CompletionFixture
from unity import artifacts, cli, orchestrator as controller


class Interrupted(RuntimeError):
    """Simulate a stop immediately after a durable write."""


class PublicationTests(CompletionFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.approval = True
        self.unity = self.paths.unity
        if not (self.paths.project_root / ".git").exists():
            self.git("init", "-q")
            self.git("add", "Project.lean")
            self.git("commit", "-qm", "Initial")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=a@example.invalid",
                                        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                                       cwd=self.paths.project_root, text=True).strip()

    def select(self, command):
        self.phases.clear()
        self.evidence = None
        if command == "verify":
            self.evidence = {"f": dict(kind="counterexample", assumptions="Integer inputs.",
                                       witness="f(0) = 0", rationale="Zero is not positive.")}

    def interrupt(self, command, phase, filename):
        write = artifacts._atomic_write
        fired = False

        def save(path, data):
            nonlocal fired
            write(path, data)
            transition = self.unity / f"{command}-transition.json"
            if (not fired and path.name == filename and transition.is_file()
                    and json.loads(transition.read_bytes())["phase"] == phase):
                fired = True
                raise Interrupted

        return patch.object(artifacts, "_atomic_write", side_effect=save)

    async def test_single_ready_task_without_a_commit_cannot_finish(self):
        for command in ("create", "verify"):
            self.select(command)
            with self.subTest(command=command), patch.object(cli, "run_worktree_phase", return_value=[]):
                with self.assertRaisesRegex(cli.click.ClickException, "Missing task merges for f"):
                    await cli._run(command, False)
                self.assertFalse((self.unity / f"{command}-approval.json").exists())
                self.assertNotIn("retrospective", self.phases)

    async def test_empty_and_unrelated_commits_do_not_satisfy_a_task(self):
        async def empty(*args):
            self.git("commit", "-qm", "UNITY: merge chunk f", "--allow-empty")
            (self.paths.project_root / "note").write_text("unrelated")
            self.git("add", "note")
            self.git("commit", "-qm", "other")
        with patch.object(cli, "run_worktree_phase", side_effect=empty), self.assertRaisesRegex(
                cli.click.ClickException, "Missing task merges"):
            await cli._run("create", False)

    async def test_publication_recovers_every_completed_write_without_repeating_primary_work(self):
        for command, phase, files in [
            ("create", "chunking", ["create-transition.json", "create-input.json", "state.json"]),
            ("create", "formalizing", ["dag.json", "create-graph.json", "finalized.json", "state.json"]),
            ("verify", "exploration", ["verify-transition.json", "dag.json", "verify-input.json",
                                        "verify-graph.json", "state.json"])]:
            for name in files:
                self.select(command)
                if name == "finalized.json":
                    # An unchanged file does not need another write.
                    (self.unity / name).write_text('{"finalized":false}')
                with self.subTest(command=command, name=name, phase=phase):
                    with self.interrupt(command, phase, name), self.assertRaises(Interrupted):
                        await cli._run(command, False)
                    await cli._run(command, True)
                    for step in (("creation", "chunking") if command == "create" else ("semiformalization",)):
                        self.assertEqual(self.phases.count(step), 1)
                    self.assertEqual(self.record()["phase"], "done")
                    self.assertFalse((self.unity / f"{command}-transition.json").exists())

    async def test_approval_and_done_recover_without_repeating_confirmed_work(self):
        for command in ("create", "verify"):
            for phase, name in [("retrospective", f"{command}-transition.json"),
                                ("retrospective", f"{command}-approval.json"),
                                ("retrospective", "state.json"), ("done", f"{command}-transition.json"),
                                ("done", "state.json"), ("done", f"{command}-result.json")]:
                self.select(command)
                with self.subTest(command=command, name=name, phase=phase):
                    with self.interrupt(command, phase, name), self.assertRaises(Interrupted):
                        await cli._run(command, False)
                    before = self.git("rev-parse", "HEAD")
                    await cli._run(command, True)
                    self.assertEqual(self.phases.count("critic"), 1)
                    self.assertEqual(self.phases.count("retrospective"), 1)
                    self.assertEqual(self.git("rev-parse", "HEAD"), before)
                    receipt = json.loads((self.unity / f"{command}-approval.json").read_bytes())
                    self.assertEqual(receipt["history"]["merged"], {"f": before})
                    self.assertEqual(json.loads((self.unity / f"{command}-result.json").read_bytes())["outcome"],
                                     "accepted")
                    self.assertFalse((self.unity / f"{command}-transition.json").exists())

    async def test_recovery_preserves_changed_work_and_rejects_a_different_revision(self):
        with self.interrupt("create", "formalizing", "create-transition.json"), self.assertRaises(Interrupted):
            await cli._run("create", False)
        dag = self.unity / "dag.json"
        original = dag.read_bytes()
        dag.write_text("private edit")
        with self.assertRaisesRegex(cli.click.ClickException, "Inspect dag"):
            await cli._run("create", True)
        self.assertEqual(dag.read_text(), "private edit")
        dag.write_bytes(original)
        self.git("commit", "--allow-empty", "-qm", "later")
        with self.assertRaisesRegex(cli.click.ClickException, "revision"):
            await cli._run("create", True)
        self.assertEqual(dag.read_bytes(), original)
        self.assertFalse((self.unity / "create-graph.json").exists())

    async def test_two_tasks_need_the_last_merge_even_after_the_first_task_releases_it(self):
        async def plan(*args):
            result = await self.worker(*args)
            if self.record()["phase"] == "chunking":
                (self.unity / "dag.json").write_text(json.dumps(
                    dict(chunks=[dict(id="base", dependencies=[]), dict(id="last", dependencies=["base"])])))
            return result

        async def merge_one(*args):
            self.git("commit", "-qam", "UNITY: merge chunk base")
        (self.paths.project_root / "Project.lean").write_text("def f := 1")
        with patch.object(cli, "dispatch", side_effect=plan), patch.object(
                cli, "run_worktree_phase", side_effect=merge_one), self.assertRaisesRegex(
                    cli.click.ClickException, "Missing task merges for last"):
            await cli._run("create", False)

    async def test_retrospective_cannot_change_the_git_revision_even_with_identical_files(self):
        async def move(*args):
            result = await self.worker(*args)
            if self.record()["phase"] == "retrospective":
                self.git("commit", "-qm", "later", "--allow-empty")
            return result
        with patch.object(cli, "dispatch", side_effect=move), self.assertRaisesRegex(
                cli.click.ClickException, "changed during the retrospective"):
            await cli._run("create", False)
        self.assertNotEqual(self.record()["phase"], "done")
        with self.assertRaisesRegex(cli.click.ClickException, "original review"):
            await cli._run("create", True)

    async def test_interrupted_done_rechecks_build_and_cannot_override_rejection(self):
        with self.interrupt("create", "done", "create-transition.json"), self.assertRaises(Interrupted):
            await cli._run("create", False)
        self.build.side_effect = cli.click.ClickException("bad build")
        with self.assertRaisesRegex(cli.click.ClickException, "bad build"):
            await cli._run("create", True)
        self.build.side_effect = None
        (self.unity / "critic.json").write_text('{"approved":false}')
        with self.assertRaisesRegex(cli.click.ClickException, "critic"):
            await cli._run("create", True)
        self.assertEqual(self.phases.count("retrospective"), 1)

    def test_phase_and_completion_replacement_leave_the_previous_record_on_failure(self):
        for command in ("prove", "create", "verify"):
            controller.mark_phase(command, "critic")
            before = (self.unity / "state.json").read_bytes()
            with patch.object(os, "replace", side_effect=OSError):
                controller.mark_phase(command, "retrospective")
                if command == "prove":
                    controller.mark_done(self.paths, command)
                else:
                    with self.assertRaises(OSError):
                        controller.mark_done(self.paths, command)
            self.assertEqual((self.unity / "state.json").read_bytes(), before)

    async def test_interrupted_done_state_cannot_supply_approval_after_failed_recheck(self):
        from unity.core import validation
        with self.interrupt("create", "done", "state.json"), self.assertRaises(Interrupted):
            await cli._run("create", False)
        snapshot = validation.snapshot(self.paths.project_root, "create")
        self.assertFalse((snapshot.get("result") or {}).get("approved"))
        self.build.side_effect = cli.click.ClickException("bad build")
        with self.assertRaisesRegex(cli.click.ClickException, "bad build"):
            await cli._run("create", True)
        self.assertNotEqual(self.record()["phase"], "done")
        self.build.side_effect = None
        await cli._run("create", True)
        self.assertEqual(self.phases.count("retrospective"), 1)
        self.assertEqual(self.record()["phase"], "done")

    async def test_stripped_merge_evidence_cannot_approve_another_commit(self):
        async def change(*args):
            result = await self.worker(*args)
            if self.record()["phase"] == "retrospective":
                path = self.unity / "create-approval.json"
                data = json.loads(path.read_bytes())
                data.pop("history", None)
                path.write_text(json.dumps(data, indent=2))
                self.git("commit", "-qm", "another", "--allow-empty")
            return result
        with patch.object(cli, "dispatch", side_effect=change), self.assertRaises(cli.click.ClickException):
            await cli._run("create", False)
        with self.assertRaisesRegex(cli.click.ClickException, "original review"):
            await cli._run("create", True)

    async def test_publication_blocks_competing_commands_that_use_the_same_files(self):
        with self.interrupt("create", "chunking", "create-transition.json"), self.assertRaises(Interrupted):
            await cli._run("create", False)
        saved = self.record()
        with self.assertRaisesRegex(cli.click.ClickException, "interrupted create"):
            await cli._run("verify", False)
        self.assertEqual(self.record(), saved)
        await cli._run("create", True)
        self.assertEqual(self.record()["phase"], "done")

    async def test_a_saved_revised_specification_does_not_require_another_revision(self):
        os.environ["MAX_ATTEMPTS"] = "2"
        async def revise(*args):
            result = await self.worker(*args)
            if self.record()["phase"] == "critic" and "recreation" not in self.phases:
                (self.unity / "finalized.json").write_text('{"finalized":false}')
            if self.record()["phase"] == "recreation":
                (self.unity / "source/SPEC.md").write_text("The revised specification.")
            return result
        with patch.object(cli, "dispatch", side_effect=revise), self.interrupt(
                "create", "rechunking", "create-transition.json"), self.assertRaises(Interrupted):
            await cli._run("create", False)
        await cli._run("create", True)
        self.assertEqual(self.phases.count("recreation"), 1)
        self.assertEqual((self.unity / "source/SPEC.md").read_text(), "The revised specification.")
