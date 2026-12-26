"""Check Optimize submissions across a real Git merge with local scoring fixtures."""

import asyncio
import os
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from test_optimize_integration import OptimizeFixture
from unity import measure
from unity.forum import optimize_server as forum
from unity.optimize import optimize_tasks as tasks, optimize_workflow as workflow


class IncrementalTests(OptimizeFixture, unittest.IsolatedAsyncioTestCase):
    extra_files = {"Second.lean": "theorem second : True := by\n  have h : True := by trivial\n  exact h\n"}

    async def test_independent_tasks_start_before_competing_workers(self):
        with tasks.transaction(self.paths.forum) as state:
            state["config"]["agents"].append("Third")
        self.controller.writers = [*self.roster.agents, replace(self.roster.agents[-1], name="Third")]
        with patch.object(self.controller, "worker", new=AsyncMock()):
            self.controller.launch_ready()
            await asyncio.gather(*(row["task"] for row in self.controller.workers.values()))
            await self.controller.reap_workers()
        rounds = self.controller.state()["rounds"]
        dispatched = rounds["active"]["dispatched"]
        self.assertEqual(len(dispatched), 3)
        self.assertNotEqual(dispatched[0]["task_id"], dispatched[1]["task_id"])
        self.assertEqual(rounds["started"], 1)
        self.assertTrue(all(row["closed"] and row["base_main_sha"] == self.head for row in dispatched))

    async def test_checked_patch_keeps_its_selection_and_other_work_starts_first(self):
        candidate = self.submit("Peer")
        await self.controller.check_submissions()
        state = self.controller.state()
        self.assertEqual(state["candidates"][candidate["candidate_id"]]["status"], "checked")
        self.assertEqual(self.controller._candidate_evidence(state)[0][self.cid]["verified"], 1)
        other, = state["tasks"].keys() - {self.cid}
        with patch.object(self.controller, "worker", new=AsyncMock()):
            self.controller.launch_ready()
            active = self.controller.workers
            self.assertEqual(active["Primary"]["task_id"], other)
            self.assertEqual(active["Peer"]["task_id"], self.cid)
            await asyncio.gather(*(row["task"] for row in active.values()))
            await self.controller.reap_workers()
        self.assertEqual(self.controller.state()["candidates"][candidate["candidate_id"]]["status"], "checked")

    async def test_verified_metric_regression_guides_only_the_same_task_revision(self):
        candidate = self.submit()

        async def regression(request):
            result = await self.fake_evaluator(request)
            if Path(request["root"]) != self.root.resolve():
                result["measurements"][self.cid]["raw_value"] = 4
            return result

        with patch.object(self.controller, "evaluator", return_value=regression):
            await self.controller.check_submissions()
        state = self.controller.state()
        row = state["candidates"][candidate["candidate_id"]]
        self.assertEqual(row["status"], "rejected")
        self.assertIn({"kind": "metric_regression"}, row["verification"]["issues"])
        evidence, _ = self.controller._candidate_evidence(state)
        self.assertEqual(evidence[self.cid]["failed"], 1)
        with patch.object(workflow, "spawn", new=AsyncMock()) as spawn:
            await self.controller.worker(self.roster.primary, self.cid, Path(row["worktree"]),
                                         "optimizing", asyncio.Event())
        self.assertIn("different optimization", spawn.call_args.args[2])
        state["tasks"][self.cid]["revision"] += 1
        self.assertFalse(self.controller._candidate_evidence(state)[0])
        state["tasks"][self.cid]["revision"] -= 1
        row["verification"]["issues"] = []
        self.assertFalse(self.controller._candidate_evidence(state)[0])

    async def test_provider_failure_preserves_work_without_a_negative_score(self):
        agent, peer = self.roster.agents
        first = self.controller.state()["tasks"][self.cid]

        async def fail(author, system, instruction, tree, *_args, **options):
            self.write("draft.lean", "partial work", tree)
            with measure.call(author, options["log_context"]):
                raise TimeoutError("provider timeout")

        with measure.record("optimize", self.root.resolve(), {}), \
                patch.object(tasks, "ready_tasks", return_value=[first]):
            self.controller.writers = [agent]
            with patch.object(workflow, "spawn", side_effect=fail):
                self.controller.launch_ready()
                record = self.controller.workers[agent.name]
                with self.assertRaises(TimeoutError):
                    await record["task"]
                await self.controller.reap_workers()
            self.controller.writers = [peer]
            with patch.object(workflow, "spawn", new=AsyncMock()) as spawn:
                self.controller.launch_ready()
                await self.controller.workers[peer.name]["task"]
                await self.controller.reap_workers()
            self.assertIn("saved work", spawn.call_args.args[2])
        state = self.controller.state()
        self.assertEqual((record["tree"] / "draft.lean").read_text(), "partial work")
        self.assertEqual(state["rounds"]["started"], 1)
        self.assertEqual(len(state["rounds"]["active"]["dispatched"]), 2)
        self.assertFalse(self.controller._candidate_evidence(state)[0])
        self.assertEqual(state["tasks"][self.cid]["status"], first["status"])

    def start_second(self, *, claim=True):
        state = self.controller.state()
        self.second = next(cid for cid, chunk in state["chunks"].items() if chunk["path"] == "Second.lean")
        if claim:
            self.tree = workflow.task_worktree(self.paths, "Peer", self.second)
        else:
            self.controller.writers = [agent for agent in self.roster.agents if agent.name == "Peer"]
            async def worker(agent, task_id, tree, profile, interrupt):
                await interrupt.wait()

            with patch.object(self.controller, "worker", worker), \
                    patch.object(tasks, "ready_tasks", return_value=[state["tasks"][self.second]]):
                self.controller.launch_ready()
            self.tree = self.controller.workers["Peer"]["tree"]
            self.addAsyncCleanup(self.controller.drain)
        self.env = {"UNITY_OPTIMIZE_TASK_ID": self.second, "UNITY_OPTIMIZE_WORKTREE": str(self.tree),
                    "UNITY_OPTIMIZE_BASE_SHA": state["main_sha"], "UNITY_AGENT_NAME": "Peer"}
        if claim:
            self.claim_second()

    def claim_second(self):
        forum.configure(self.paths.forum, self.root, "optimizing", "Peer")
        with patch.dict(os.environ, self.env):
            strategy = forum.register_strategy("Peer", self.second, "shorter proof", "use trivial")
            self.assignment = forum.claim_strategy("Peer", strategy["strategy_id"])["assignment_id"]
        self.write("Second.lean", "theorem second : True := by trivial\n", self.tree)
        self.git(self.tree, "commit", "-qam", "private change")

    def finish_second(self):
        forum.configure(self.paths.forum, self.root, "optimizing", "Peer")
        with patch.dict(os.environ, self.env):
            proposal = forum.submit_candidate("Peer", self.assignment, "Shorter proof")
        self.original = proposal["candidate_id"]
        return self.original

    def replay(self):
        state = self.controller.state()
        rows = [row for row in state["candidates"].values() if row.get("replay_of") == self.original]
        self.assertEqual(len(rows), 1)
        self.assertEqual(state["candidates"][self.original]["status"], "stale")
        self.assertEqual(rows[0]["base_main_sha"], state["main_sha"])
        return rows[0]

    async def test_selected_patch_needs_new_scores_and_primary_selection(self):
        self.start_second()
        self.finish_second()
        first = self.submit()
        await self.controller.check_submissions()
        old = tasks.select_candidate(self.paths.forum, "Primary", self.original, "original decision")
        await self.select_and_merge(first)
        before = self.controller.state()
        self.assertFalse(await self.controller.integrate_selected(old))
        calls = []

        async def score(request):
            calls.append(self.git(Path(request["root"]), "rev-parse", "HEAD"))
            return await self.fake_evaluator(request)

        with patch.object(self.controller, "evaluator", return_value=score):
            await self.controller.check_submissions()
        fresh = self.replay()
        self.assertEqual(fresh["status"], "checked")
        self.assertEqual(calls, [before["main_sha"], fresh["commit_sha"]])
        self.assertNotIn("selection", fresh)
        self.assertEqual(fresh["endorsements"], [])
        self.assertEqual(fresh["objections"], [])
        self.assertNotEqual(fresh["worktree"], old["worktree"])
        self.assertEqual(self.git(self.tree, "rev-parse", "HEAD"), old["commit_sha"])
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), before["main_sha"])
        self.assertEqual(self.controller.state()["candidates"][self.original]["verification"], old["verification"])
        with self.assertRaises(ValueError):
            tasks.select_candidate(self.paths.forum, "Peer", fresh["candidate_id"], "self")
        await self.select_and_merge(fresh)
        after = self.controller.state()
        self.assertEqual(after["baseline"], self.baseline)
        self.assertEqual(after["rounds"], before["rounds"])
        self.assertEqual(after["candidates"][fresh["candidate_id"]]["status"], "merged")
        self.assertEqual(self.git(self.root, "rev-list", "--count", "HEAD"), "3")

    async def test_running_peer_can_submit_original_patch_after_an_independent_merge(self):
        self.start_second()
        await self.select_and_merge(self.submit())
        self.finish_second()
        await self.controller.check_submissions()
        self.assertEqual(self.replay()["status"], "checked")

    async def test_open_dispatch_can_claim_after_an_independent_merge_only_in_its_bound_tree(self):
        self.start_second(claim=False)
        await self.select_and_merge(self.submit())
        strategy = tasks.register_strategy(self.paths.forum, "Peer", self.second, "other tree", "alternate")
        tasks.claim_strategy(self.paths.forum, "Peer", strategy["strategy_id"])
        other = workflow.task_worktree(self.paths, "Peer", self.second)
        with self.assertRaisesRegex(ValueError, "base is stale"):
            tasks.configure_assignment(self.paths.forum, "Peer", strategy["strategy_id"], other, self.head)
        self.claim_second()
        self.finish_second()
        await self.controller.check_submissions()
        self.assertEqual(len(self.controller.state()["candidates"]), 2)
        worker = self.controller.workers["Peer"]
        worker["interrupt"].set()
        await worker["task"]
        await self.controller.reap_workers()
        with self.assertRaisesRegex(ValueError, "base is stale"):
            tasks.configure_assignment(self.paths.forum, "Peer", strategy["strategy_id"], self.tree, self.head)
        await self.controller.check_submissions()
        self.assertEqual(self.replay()["status"], "checked")

    async def test_automatic_round_requests_new_selection_before_launching_another_worker(self):
        first = self.submit()
        self.start_second()
        self.finish_second()
        await self.controller.check_submissions()
        for candidate_id in (first["candidate_id"], self.original):
            tasks.select_candidate(self.paths.forum, "Primary", candidate_id, "original decision")
        selections = []

        async def select(profile, *, primary, instruction):
            self.assertTrue(primary)
            self.assertEqual(profile, "optimizing")
            self.assertIn("Selection-only", instruction)
            fresh = self.replay()
            self.assertEqual(fresh["status"], "checked")
            self.assertNotIn("selection", fresh)
            selections.append(fresh["candidate_id"])
            tasks.select_candidate(self.paths.forum, "Primary", fresh["candidate_id"], "new decision")
            return [(None, None, self.root)]

        with patch.object(self.controller, "dispatch_phase", select), \
                patch.object(self.controller, "worker", side_effect=AssertionError("unexpected writer")):
            await asyncio.wait_for(self.controller.optimize_round(), 30)
        state = self.controller.state()
        self.assertEqual(len(selections), 1)
        fresh = state["candidates"][selections[0]]
        self.assertEqual(fresh["status"], "merged")
        self.assertEqual(fresh["selection"]["reason"], "new decision")
        self.assertTrue(all(task["status"] == "complete" for task in state["tasks"].values()))
        self.assertEqual(self.git(self.root, "rev-list", "--count", "HEAD"), "3")

    async def test_new_private_commit_before_the_first_check_cannot_replace_the_submission(self):
        self.start_second()
        self.finish_second()
        self.git(self.tree, "commit", "--allow-empty", "-qm", "replacement before review")
        await self.select_and_merge(self.submit())
        await self.controller.check_submissions()
        state = self.controller.state()
        self.assertEqual(len(state["candidates"]), 2)
        self.assertEqual(state["candidates"][self.original]["status"], "stale")
        self.assertNotIn("replay", state["candidates"][self.original])

    async def test_modified_private_branch_does_not_replace_a_pending_patch(self):
        self.start_second()
        self.finish_second()
        await self.select_and_merge(self.submit())
        self.git(self.tree, "commit", "--allow-empty", "-qm", "new work")
        current = self.git(self.tree, "rev-parse", "HEAD")
        await self.controller.check_submissions()
        self.assertEqual(self.git(self.tree, "rev-parse", "HEAD"), current)
        state = self.controller.state()
        self.assertEqual(state["candidates"][self.original]["status"], "stale")
        self.assertEqual(len(state["candidates"]), 2)

    async def test_changed_assignment_prevents_replay(self):
        self.start_second()
        self.finish_second()
        await self.select_and_merge(self.submit())
        with tasks.transaction(self.paths.forum) as state:
            state["tasks"][self.second]["dependencies"].append(self.cid)
        await self.controller.check_submissions()
        self.assertEqual(len(self.controller.state()["candidates"]), 2)

    async def test_changed_dependencies_prevent_carrying_an_old_assignment(self):
        self.start_second()
        before = self.controller.state()
        inventory = deepcopy({"files": before["files"], "chunks": before["chunks"]})
        for when in ("before", "after"):
            previous, current = deepcopy(before), deepcopy(inventory)
            with self.subTest(changed=when):
                changed = previous if when == "before" else current
                changed["files"]["Second.lean"]["imports"] = ["Middle"]
                for view in (previous, current):
                    view["files"]["Middle.lean"] = {"imports": ["Example"], "sha256": "1"*64}
                with tasks.transaction(self.paths.forum) as state:
                    state.update(previous)
                result = tasks.refresh_affected(self.paths.forum, ["Example.lean"], main_sha="a"*40,
                    inventory=current, verification={"passed": True, "build": {"selected_modules": {"Example.lean": "Example"}}})
                self.assertNotIn("replay", result["assignments"][self.assignment])

    def test_missing_ambiguous_or_incomplete_imports_prevent_replay(self):
        self.start_second()
        state = self.controller.state()
        check = {"passed": True, "build": {"selected_modules": {"Example.lean": "Example"}}}

        def eligible():
            deps = {tid: set(task["dependencies"]) for tid, task in state["tasks"].items()
                    if task["status"] != "grouped"}
            return tasks._independent_tasks(state, state, {"Example.lean"}, check, deps)

        self.assertIn(self.second, eligible())
        original = state["files"]["Second.lean"]
        self.assertEqual(set(original), {"sha256", "imports", "exit_line"})
        for header in ("public import Example", "meta import Example", "import\n  Example",
                       "import Second\n  Example", "import Missing"):
            with self.subTest(header=header):
                self.write("Second.lean", header + "\n" + self.extra_files["Second.lean"])
                record = tasks.scan_sources(self.root, ["Second.lean"])["files"]["Second.lean"]
                self.assertEqual(record.keys(), original.keys())
                state["files"]["Second.lean"] = record
                self.assertNotIn(self.second, eligible())
        self.write("Second.lean", "import Bridge\n" + self.extra_files["Second.lean"])
        self.write("Bridge.lean", "-- base module\n")
        self.write("Vendor/Bridge.lean", "-- different module\n")
        state["files"].update(tasks.scan_sources(self.root, ["Second.lean", "Bridge.lean"])["files"])
        self.assertIn(self.second, eligible())
        state["files"].update(tasks.scan_sources(self.root, ["Vendor/Bridge.lean"])["files"])
        self.assertNotIn(self.second, eligible())
        self.write("Second.lean", self.extra_files["Second.lean"])
        state["files"]["Second.lean"] = original
        self.assertIn(self.second, eligible())
        state["tasks"][self.second]["dependencies"] = ["missing"]
        self.assertNotIn(self.second, eligible())
        state["tasks"]["missing"] = {**state["tasks"][self.second], "dependencies": [], "status": "grouped"}
        self.assertNotIn(self.second, eligible())

    async def test_replay_rechecks_a_candidate_and_can_reject_the_old_score(self):
        self.start_second()
        self.finish_second()
        await self.select_and_merge(self.submit())

        async def score(request):
            result = await self.fake_evaluator(request)
            result["measurements"][self.second]["raw_value"] = 3
            return result

        with patch.object(self.controller, "evaluator", return_value=score):
            await self.controller.check_submissions()
        self.assertEqual(self.replay()["status"], "rejected")
        self.assertEqual(self.git(self.root, "rev-list", "--count", "HEAD"), "2")

    async def test_continue_after_interrupted_scoring_produces_one_new_candidate(self):
        self.start_second()
        self.finish_second()
        await self.select_and_merge(self.submit())
        async def interrupted(request):
            if Path(request["root"]).resolve() == self.root.resolve():
                return await self.fake_evaluator(request)
            raise OSError("interruption")

        with patch.object(self.controller, "evaluator", return_value=interrupted):
            with self.assertRaisesRegex(OSError, "interruption"):
                await self.controller.check_submissions()
        self.assertEqual(len(self.controller.state()["candidates"]), 2)
        self.assertIn("replay", self.controller.state()["candidates"][self.original])
        self.controller = workflow.Controller(self.paths, self.roster, max_attempts=5)
        self.controller.evaluator = lambda: self.fake_evaluator
        await self.controller.check_submissions()
        await self.controller.check_submissions()
        self.assertEqual(self.replay()["status"], "checked")
