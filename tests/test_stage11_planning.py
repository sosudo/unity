"""Check publication, continuation and the terminal result for Create and Verify."""

import asyncio
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncclick as click

from test_command_integrity import CompletionFixture
from unity import cli
from unity.forum import web


class PlanningTests(CompletionFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.u = self.paths.unity
        self.approval = True

    def prepare(self, command):
        self.evidence = None
        if command == "verify":
            self.evidence = {"f": dict(kind="counterexample", assumptions="Integer inputs.",
                                               witness="f(0) = 0", rationale="Zero is not positive.")}

    def outcome(self, command, expected):
        self.assertEqual(json.loads((self.u / f"{command}-result.json").read_bytes()),
                         {"command": command, "outcome": expected})
        self.assertEqual(self.record()["phase"] == "done", expected == "accepted")

    async def test_only_an_accepted_run_can_finish(self):
        for command in ("create", "verify"):
            self.prepare(command)
            for outcome in ("exhausted", "rejected", "blocked", "failed", "stopped", "accepted"):
                async def decide(*args):
                    if self.record()["phase"] == "critic":
                        if outcome == "blocked":
                            return [cli.ProviderLimit("quota")]
                        if outcome == "failed":
                            return [RuntimeError("worker failure")]
                        if outcome == "stopped":
                            (self.u / "stop-requested").touch()
                        if outcome in ("exhausted", "rejected"):
                            verdict = "rejected" if outcome == "rejected" else "advanced"
                            (self.u / "critic.json").write_text(json.dumps(dict(approved=False, verdict=verdict)))
                            return []
                    return await self.worker(*args)

                with self.subTest(command=command, outcome=outcome), patch.object(cli, "dispatch", side_effect=decide):
                    self.phases.clear()
                    if outcome == "accepted":
                        await cli._run(command, False)
                    else:
                        with self.assertRaises(click.ClickException):
                            await cli._run(command, False)
                        self.assertNotIn("retrospective", self.phases)
                    self.outcome(command, outcome)

    async def test_missing_build_tool_and_cancelled_worker(self):
        self.build.side_effect = FileNotFoundError(2, "absent", "lake")
        with self.assertRaises(click.ClickException):
            await cli._run("create", False)
        self.outcome("create", "blocked")
        with patch.object(cli, "dispatch", return_value=[asyncio.CancelledError()]), self.assertRaises(asyncio.CancelledError):
            await cli._run("create", True)
        self.outcome("create", "stopped")

    async def test_original_goal_and_supplied_files_survive_continuation(self):
        for command in ("create", "verify"):
            self.prepare(command)
            goal = self.paths.unity_md
            goal.write_text("Check f\n## State\nFirst")
            self.stop = True
            with self.assertRaises(click.ClickException):
                await cli._run(command, False)
            self.stop = False
            scope = self.u / f"{command}-input.json"
            saved = scope.read_bytes()
            self.assertEqual(json.loads(saved)["requirements"], "Check f\n")
            for path in (goal, self.u / "source/program.py", scope):
                data = path.read_bytes()
                path.write_bytes(b"{}" if path == scope else b"Changed")
                with self.subTest(command=command, path=path), self.assertRaises(click.ClickException):
                    await cli._run(command, True)
                self.outcome(command, "failed")
                path.write_bytes(data)
            goal.write_text("Check f\n## State\nSecond")
            await cli._run(command, True)
            self.assertEqual(scope.read_bytes(), saved)
            self.outcome(command, "accepted")

    async def test_goal_change_during_planning_stops_before_work(self):
        async def change(*args):
            if self.record()["phase"] == "creation":
                self.paths.unity_md.write_text("Build something else")
            return await self.worker(*args)

        with patch.object(cli, "dispatch", side_effect=change), self.assertRaisesRegex(click.ClickException, "goals"):
            await cli._run("create", False)
        self.outcome("create", "failed")
        cli.run_worktree_phase.assert_not_called()

    async def test_separate_proposals_and_primary_publication_including_revision(self):
        os.environ["MAX_ATTEMPTS"] = "2"
        roster = cli.load_roster.return_value
        roster.agents.extend(SimpleNamespace(name=name) for name in ("B", "C"))
        for command in ("create", "verify"):
            self.prepare(command)
            seen = []
            copies = []

            async def plan(agents, _, prompt, task, cwd, mcp):
                phase = self.record()["phase"]
                if isinstance(cwd, dict):
                    self.assertEqual([a.name for a in agents], ["B", "C"])
                    self.assertEqual(set(cwd), {"B", "C"})
                    self.assertNotEqual(cwd["B"], cwd["C"])
                    name = "source/SPEC.md" if phase in ("creation", "recreation") else "dag.json"
                    for agent, root in cwd.items():
                        local = root / ".unity"
                        self.assertEqual((local / "source/program.py").read_bytes(), (self.u / "source/program.py").read_bytes())
                        (local / name).write_text(f"{agent} proposes {phase}")
                        copies.append(root)
                    seen.append(phase)
                    return [None, None]
                if phase in seen:
                    self.assertEqual(agents, [roster.primary])
                    self.assertEqual(cwd, self.paths.project_root)
                    for agent in ("B", "C"):
                        self.assertIn(f"{agent} proposes {phase}", task)
                if phase == "critic" and command == "create" and "recreation" not in seen:
                    (self.u / "finalized.json").write_text('{"finalized":false}')
                return await self.worker()

            with patch.object(cli, "dispatch", side_effect=plan):
                await cli._run(command, False)
            self.assertEqual(seen, ["creation", "chunking", "recreation", "rechunking"]
                             if command == "create" else ["semiformalization"])
            self.assertTrue(all(not path.exists() for path in copies))
            self.outcome(command, "accepted")

    async def test_contributor_cannot_replace_shared_plan(self):
        cli.load_roster.return_value.agents.append(SimpleNamespace(name="B"))

        async def tamper(*args):
            if isinstance(args[4], dict):
                (self.u / "source/SPEC.md").write_text("Unauthorized")
            return await self.worker(*args)

        with patch.object(cli, "dispatch", side_effect=tamper), self.assertRaisesRegex(click.ClickException, "primary"):
            await cli._run("create", False)
        self.outcome("create", "failed")
        cli.run_worktree_phase.assert_not_called()

    async def test_incomplete_revision_must_be_published_again(self):
        os.environ["MAX_ATTEMPTS"] = "2"

        async def interrupted(*args):
            phase = self.record()["phase"]
            if phase == "critic":
                (self.u / "finalized.json").write_text('{"finalized":false}')
            if phase == "recreation":
                (self.u / "source/SPEC.md").write_text("Partial")
                return [RuntimeError("interrupted")]
            return await self.worker(*args)

        with patch.object(cli, "dispatch", side_effect=interrupted), self.assertRaises(click.ClickException):
            await cli._run("create", False)
        self.phases.clear()
        await cli._run("create", True)
        self.assertEqual(self.phases[:2], ["recreation", "rechunking"])
        self.assertNotIn("Partial", (self.u / "create-input.json").read_text())
        self.outcome("create", "accepted")

    async def test_dashboard_and_review_bind_both_records(self):
        for command in ("create", "verify"):
            self.prepare(command)
            await cli._run(command, False)
            with patch.object(web, "ROOT_DIR", self.u):
                identity = cli.review_identity(self.paths, command, {})
                run = web._saved_run(command)
                self.assertTrue(run["id"])
                for name in ("input", "graph"):
                    path = self.u / f"{command}-{name}.json"
                    previous = path.read_bytes()
                    path.write_text('{"changed":true}')
                    self.assertNotEqual(identity, cli.review_identity(self.paths, command, {}))
                    self.assertNotEqual(run, web._saved_run(command))
                    path.write_bytes(previous)

    async def test_resume_during_rechunking_repeats_the_specification_review(self):
        os.environ["MAX_ATTEMPTS"] = "2"

        async def stop_after_revision(*args):
            phase = self.record()["phase"]
            if phase == "critic":
                (self.u / "finalized.json").write_text('{"finalized":false}')
            if phase == "rechunking":
                (self.u / "stop-requested").touch()
            return await self.worker(*args)

        with patch.object(cli, "dispatch", side_effect=stop_after_revision), self.assertRaises(click.ClickException) as exc:
            await cli._run("create", False)
        self.outcome("create", "stopped")
        self.assertEqual(self.record()["phase"], "rechunking")
        self.phases.clear()
        await cli._run("create", True)
        self.assertEqual(self.phases, ["recreation", "rechunking", "critic", "retrospective"])
        self.assertIs(type(exc.exception), click.ClickException)

    async def test_verify_requires_the_saved_property_list_before_work(self):
        self.prepare("verify")
        self.stop = True
        with self.assertRaises(click.ClickException):
            await cli._run("verify", False)
        scope = self.u / "verify-input.json"
        saved = json.loads(scope.read_bytes())
        del saved["properties"]
        scope.write_text(json.dumps(saved))
        cli.run_worktree_phase.reset_mock()
        with self.assertRaisesRegex(click.ClickException, "original property list"):
            await cli._run("verify", True)
        cli.run_worktree_phase.assert_not_called()
