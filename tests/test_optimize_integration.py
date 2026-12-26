"""Real temporary Git/forum integration with fake compiler and zero inference."""
from copy import deepcopy
import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from unity.optimize import (
    optimize_workspace as jobs, optimize_metrics as metrics, optimize_tasks as tasks,
    optimize_verification as verification, optimize_workflow as workflow,
)
from unity.forum import optimize_server as forum
from unity.config import Agent, Roster


class OptimizeFixture:
    extra_files = {}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="optimize-integration-offline-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git(self.root, "init", "--quiet")
        self.git(self.root, "config", "user.name", "Fixture")
        self.git(self.root, "config", "user.email", "fixture@localhost")
        self.write(".gitignore", ".unity/\n.worktrees/\n.lake/\n.env\n")
        self.write("Example.lean", "theorem first : True := by\n  have h : True := by trivial\n  exact h\n")
        for path, body in self.extra_files.items():
            self.write(path, body)
        self.write("lean-toolchain", "leanprover/lean4:v4.34.1\n")
        self.write("lakefile.toml", 'name = "Example"\n')
        self.git(self.root, "add", ".")
        self.git(self.root, "commit", "--quiet", "-m", "fixture baseline")
        metric_text = (Path(metrics.__file__).parent / "defaults" / "metrics" / "length.md").read_text()
        self.write(".unity/metrics/length.md", metric_text)
        self.metric = metrics.load_metric(self.root, "length")
        modules = {name: Path(name).stem for name in ["Example.lean", *self.extra_files]}
        self.scope = {"files": list(modules), "modules": list(modules.values()), "targets": "Universe"}
        self.paths = workflow.paths_for(self.root)
        self.roster = Roster([Agent(name, "offline-fixture", "openai", "codex", 5, None, None, None, None, name == "Primary")
                              for name in ("Primary", "Peer")])
        self.method = {"description": "Explicit fixture tactic count", "direction": "lower"}
        self.real_job = jobs.run
        self.build_calls = []
        mock = patch.object(jobs, "run", side_effect=self.fake_job)
        mock.start()
        self.addCleanup(mock.stop)
        discover = patch("unity.optimize.optimize_workspace.discover", return_value={"modules": modules, "unmatched": [], "issues": []})
        discover.start()
        self.addCleanup(discover.stop)
        self.addCleanup(patch.stopall)
        self.head = self.git(self.root, "rev-parse", "HEAD")
        tasks.initialize(self.paths.forum, self.root, run_id="optimize-offline-fixture", base_sha=self.head,
                         metric=self.metric, scope=self.scope,
                         config={"primary": "Primary", "agents": ["Primary", "Peer"], "targets": "Universe", "lake_args": []})
        tasks.set_baseline(self.paths.forum, verification.capture_baseline(self.root, metric=self.metric, scope=self.scope))
        inventory = tasks.scan_sources(self.root, self.scope["files"])
        tasks.install_inventory(self.paths.forum, inventory)
        self.cid = next(iter(inventory["chunks"]))
        workflow.phase(self.paths, "chunking")
        forum.configure(self.paths.forum, self.root, "chunking", "Primary")
        plan = forum.propose_chunk_plan("Primary", [{"chunk_ids": [cid]} for cid in inventory["chunks"]], "Declaration fixture")
        tasks.accept_plan(self.paths.forum, plan["proposal_id"])
        for cid in inventory["chunks"]:
            self.seed_measurement(cid)
        tasks.seal_baseline(self.paths.forum)
        with tasks.transaction(self.paths.forum) as state:
            state["measurements"] = deepcopy(state["baseline"]["measurements"])
        self.baseline = deepcopy(tasks.load(self.paths.forum)["baseline"])
        tasks.begin_round(self.paths.forum, max_rounds=5)
        self.controller = workflow.Controller(self.paths, self.roster, max_attempts=5)
        self.controller.evaluator = lambda: self.fake_evaluator

    def seed_measurement(self, cid):
        baseline = tasks.load(self.paths.forum)["baseline"]
        tasks.record_baseline_measurement(self.paths.forum, "Primary", cid,
            metrics.record_measurement(self.metric, subject=cid, raw_value=3,
                source_identity=baseline["identity"], method=self.method,
                evidence={"fixture": "known original proof"}))

    async def fake_evaluator(self, request):
        # Fixture answers only. This is not a production tactic counter.
        root = Path(request["root"])
        inventory = tasks.scan_sources(root, self.scope["files"])["chunks"]
        rows = {}
        for cid in request["subjects"]:
            chunk = inventory[cid]
            lines = (root / chunk["path"]).read_text().splitlines()
            body = "\n".join(lines[chunk["start_line"] - 1:chunk["end_line"]])
            value = 3 if "have h : True := by trivial" in body else 2 if "have h := True.intro" in body else 1
            rows[cid] = {"raw_value": value, "method": request["original_methods"].get(cid) or self.method,
                         "evidence": {"fixture": "known proof value"}}
        return {"measurements": rows}

    def write(self, name, text, root=None):
        path = (root or self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def git(self, root, *args):
        result = subprocess.run(["git", *args], cwd=root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def fake_job(self, root, command, **kwargs):
        if command[0] == "lake":
            self.build_calls.append(command)
            self.assertNotIn("--version", command)
            return subprocess.CompletedProcess(command, 0, "✔ Built Example\n", "")
        return self.real_job(root, command, **kwargs)

    def submit(self, author="Primary", *, value=1, text="theorem first : True := by trivial\n"):
        tree = workflow.task_worktree(self.paths, author, self.cid)
        state = tasks.load(self.paths.forum)
        forum.configure(self.paths.forum, self.root, "optimizing", author)
        with patch.dict(os.environ, {"UNITY_OPTIMIZE_TASK_ID": self.cid, "UNITY_OPTIMIZE_WORKTREE": str(tree),
                                     "UNITY_OPTIMIZE_BASE_SHA": state["main_sha"], "UNITY_AGENT_NAME": author}):
            strategy = forum.register_strategy(author, self.cid, author + " simplification", author + " fixture proof simplification")
            assignment = forum.claim_strategy(author, strategy["strategy_id"])
            self.write("Example.lean", text, tree)
            self.git(tree, "add", "Example.lean")
            self.git(tree, "commit", "--quiet", "-m", "fixture candidate")
            candidate = forum.submit_candidate(author, assignment["assignment_id"], "Same statement; direct proof, fewer tactics")
        return candidate

    async def select_and_merge(self, candidate):
        await self.controller.check_submissions()
        state = tasks.load(self.paths.forum)
        checked = state["candidates"][candidate["candidate_id"]]
        self.assertEqual(checked["status"], "checked", checked.get("verification"))
        forum.configure(self.paths.forum, self.root, "optimizing", "Primary")
        selected = forum.select_candidate("Primary", candidate["candidate_id"], "Best checked fixture improvement")
        selected = tasks.load(self.paths.forum)["candidates"][selected["candidate_id"]]
        integrated = await self.controller.integrate_selected(selected)
        row = tasks.load(self.paths.forum)["candidates"][candidate["candidate_id"]]
        self.assertTrue(integrated, {"status": row["status"], "feedback": row.get("feedback"),
                                     "issues": row.get("verification", {}).get("issues")})

    def review_turns(self, *, value=1, no_improvement=False, change_during_review=False):
        async def dispatch(profile, *, primary=False, instruction=""):
            workflow.phase(self.paths, profile)
            tree = workflow.task_worktree(self.paths, "offline-" + profile, profile)
            forum.configure(self.paths.forum, self.root, profile, "Primary")
            if profile == "critic":
                snapshot = tasks.load(self.paths.forum)["review"]["snapshot"]
                if change_during_review:
                    self.write("Example.lean", "theorem first : True := by trivial\n-- changed after snapshot\n")
                forum.submit_optimization_verdict("Primary", snapshot["snapshot_id"], not no_improvement,
                                                  "Fixture source and metric evidence reviewed", no_improvement_found=no_improvement)
            else:
                self.fail("Unexpected fake phase " + profile)
            return [(None, None, tree)]
        return dispatch

class OptimizeIntegrationTests(OptimizeFixture, unittest.IsolatedAsyncioTestCase):
    async def test_submit_select_integrate_refresh_primary_review_accepts(self):
        candidate = self.submit("Primary")
        await self.select_and_merge(candidate)
        state = tasks.load(self.paths.forum)
        self.assertEqual(state["candidates"][candidate["candidate_id"]]["status"], "merged")
        self.assertEqual(state["tasks"][self.cid]["status"], "complete")
        self.assertNotEqual(state["main_sha"], self.head)
        self.assertEqual(state["baseline"], self.baseline)
        self.assertTrue(metrics.validate_measurement_binding(state["measurements"][self.cid], self.metric,
                         verification.file_identity(self.root, self.scope)))

        # Real forum, verification and publication; deterministic model turns.
        with patch.object(self.controller, "dispatch_phase", side_effect=self.review_turns()):
            self.assertTrue(await self.controller.review())
        final = tasks.load(self.paths.forum)
        self.assertEqual(verification.completion_report(final)["status"], "accepted")
        self.assertEqual(final["review"]["verdict"]["author"], candidate["author"])
        self.assertEqual(final["rounds"]["completed"], 1)
        self.assertIsNone(final["rounds"]["active"])
        self.assertIn("final_report", final["final_report"])
        self.assertTrue(self.build_calls)

    async def test_competing_checked_candidate_becomes_stale_after_selected_merge(self):
        first = self.submit("Primary", value=1)
        second = self.submit("Peer", value=2, text="theorem first : True := by\n  have h := True.intro\n  exact h\n")
        await self.controller.check_submissions()
        state = tasks.load(self.paths.forum)
        self.assertTrue(all(row["status"] == "checked" for row in state["candidates"].values()))
        await self.select_and_merge(first)
        state = tasks.load(self.paths.forum)
        self.assertEqual(state["candidates"][second["candidate_id"]]["status"], "stale")
        self.assertFalse((await self.controller.check_candidate(state["candidates"][second["candidate_id"]]))["passed"])

    async def test_publication_crash_recovers_once_without_second_merge(self):
        candidate = self.submit()
        await self.controller.check_submissions()
        forum.configure(self.paths.forum, self.root, "optimizing", "Primary")
        selected = forum.select_candidate("Primary", candidate["candidate_id"], "Choose checked improvement")
        selected = tasks.load(self.paths.forum)["candidates"][selected["candidate_id"]]
        with patch.object(self.controller, "recover_integration", side_effect=OSError("offline interruption after fast-forward")):
            with self.assertRaises(OSError):
                await self.controller.integrate_selected(selected)
        published = self.git(self.root, "rev-parse", "HEAD")
        self.assertNotEqual(published, self.head)
        self.controller.recover_integration()
        first = tasks.load(self.paths.forum)
        self.controller.recover_integration()
        second = tasks.load(self.paths.forum)
        self.assertEqual(first, second)
        self.assertEqual(second["candidates"][candidate["candidate_id"]]["status"], "merged")
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), published)

    async def test_changed_selection_or_dirty_files_cannot_reuse_a_checked_merge(self):
        candidate = self.submit()
        cid = candidate["candidate_id"]
        with patch.object(self.controller, "recover_integration", side_effect=OSError("after publication")):
            with self.assertRaisesRegex(OSError, "after publication"):
                await self.select_and_merge(candidate)
        path = self.paths.forum / "integration.json"
        saved = path.read_bytes()
        head = self.git(self.root, "rev-parse", "HEAD")
        source = self.root / "Example.lean"
        original = source.read_bytes()
        source.write_bytes(original + b"-- local work\n")
        with self.assertRaises(ValueError):
            self.controller.recover_integration()
        self.assertEqual(source.read_bytes(), original + b"-- local work\n")
        source.write_bytes(original)
        with tasks.transaction(self.paths.forum) as state:
            selection = deepcopy(state["candidates"][cid]["selection"])
            state["candidates"][cid]["selection"]["author"] = "Peer"
        with self.assertRaises(ValueError):
            self.controller.recover_integration()
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.controller.state()["main_sha"], self.head)
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), head)
        with tasks.transaction(self.paths.forum) as state:
            state["candidates"][cid]["selection"] = selection
        self.controller.recover_integration()
        journal = json.loads(path.read_bytes())
        self.assertEqual(journal["phase"], "complete")
        row = self.controller.state()["candidates"][cid]
        self.assertEqual(row["integrated_sha"], head)
        self.assertEqual(row["integrated_verification"], journal["verification"])

    async def test_changed_selection_before_publication_keeps_the_original_commit(self):
        candidate = self.submit()
        path = self.paths.forum / "integration.json"
        write = workflow.write_json

        def change(file, value):
            write(file, value)
            if file == path and value.get("phase") == "verified":
                with tasks.transaction(self.paths.forum) as state:
                    state["candidates"][candidate["candidate_id"]]["selection"]["author"] = "Peer"

        with patch.object(workflow, "write_json", side_effect=change):
            with self.assertRaises(ValueError):
                await self.select_and_merge(candidate)
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.head)
        self.assertEqual(self.controller.state()["main_sha"], self.head)

    async def test_failure_after_recording_does_not_refresh_affected_tasks_twice(self):
        candidate = self.submit()
        path = self.paths.forum / "integration.json"
        write = workflow.write_json

        def interrupt(file, value):
            if file == path and value.get("phase") == "complete":
                raise OSError("final journal write interrupted")
            return write(file, value)

        with patch.object(workflow, "write_json", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "final journal"):
                await self.select_and_merge(candidate)
        state = self.controller.state()
        self.assertEqual(json.loads(path.read_bytes())["phase"], "recorded")
        self.assertEqual(state["candidates"][candidate["candidate_id"]]["status"], "merged")
        with patch.object(tasks, "refresh_affected", side_effect=AssertionError("duplicate publication")):
            self.controller.recover_integration()
            self.controller.recover_integration()
        self.assertEqual(state, self.controller.state())
        self.assertEqual(json.loads(path.read_bytes())["phase"], "complete")

    async def test_continue_restores_only_the_exact_staged_candidate_before_clean_check(self):
        candidate = self.submit()
        path = self.paths.forum / "integration.json"
        git = workflow.git

        def interrupt(root, *args, **options):
            if args[:2] == ("merge", "--ff-only"):
                self.git(root, "read-tree", "-u", "-m", self.head, args[2])
                raise OSError("index published before branch update")
            return git(root, *args, **options)

        with patch.object(workflow, "git", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "index published"):
                await self.select_and_merge(candidate)
        record = json.loads(path.read_bytes())
        self.assertEqual(self.git(self.root, "write-tree"), record["tree"])
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.head)
        with self.assertRaises(ValueError):
            await workflow.run(self.paths, self.roster, metric="length", targets="other",
                               continue_=True, retrospective=False)
        self.assertEqual(self.git(self.root, "write-tree"), record["tree"])
        self.write("Example.lean", "-- local work\n")
        with self.assertRaises(ValueError):
            await workflow.run(self.paths, self.roster, metric="length", continue_=True, retrospective=False)
        self.assertEqual((self.root / "Example.lean").read_text(), "-- local work\n")
        self.git(self.root, "restore", "--worktree", "--", "Example.lean")
        with patch.object(workflow.Controller, "run", return_value=False) as run:
            await workflow.run(self.paths, self.roster, metric="length", continue_=True, retrospective=False)
        run.assert_awaited_once()
        self.assertEqual(self.git(self.root, "write-tree"), self.git(self.root, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.head)
        self.assertEqual(json.loads(path.read_bytes())["phase"], "restored")
        self.assertEqual(self.controller.state()["candidates"][candidate["candidate_id"]]["status"], "selected")

    async def test_unassigned_file_patch_is_not_integrated(self):
        candidate = self.submit()
        tree = Path(tasks.load(self.paths.forum)["candidates"][candidate["candidate_id"]]["worktree"])
        self.write("Other.lean", "def unrelated := 1\n", tree)
        self.git(tree, "add", "Other.lean")
        self.git(tree, "commit", "--quiet", "-m", "unassigned change")
        await self.controller.check_submissions()
        state = tasks.load(self.paths.forum)
        rejected = state["candidates"][candidate["candidate_id"]]
        self.assertEqual(rejected["status"], "rejected")
        self.assertIn("unassigned", rejected["verification"]["reason"])
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.head)

    async def test_no_improvement_is_honest_nonaccepted_terminal_outcome(self):
        tree = workflow.task_worktree(self.paths, "Primary-noop", self.cid)
        forum.configure(self.paths.forum, self.root, "optimizing", "Primary")
        with patch.dict(os.environ, {"UNITY_OPTIMIZE_TASK_ID": self.cid, "UNITY_OPTIMIZE_WORKTREE": str(tree),
                                     "UNITY_OPTIMIZE_BASE_SHA": self.head, "UNITY_AGENT_NAME": "Primary"}):
            strategy = forum.register_strategy("Primary", self.cid, "Noop fixture", "Try an approach without a valid improvement")
            assignment = forum.claim_strategy("Primary", strategy["strategy_id"])
            forum.record_no_improvement("Primary", assignment["assignment_id"], "No better checked candidate found", "Retained baseline score 3")
        async def exited():
            return None
        worker = asyncio.create_task(exited())
        await worker
        self.controller.workers["Primary"] = {"task": worker, "interrupt": asyncio.Event(), "task_id": self.cid, "tree": tree}
        await self.controller.reap_workers()
        self.controller.close_unsuccessful_tasks()
        with patch.object(self.controller, "dispatch_phase", side_effect=self.review_turns(value=3, no_improvement=True)):
            self.assertFalse(await self.controller.review())
        state = tasks.load(self.paths.forum)
        self.assertEqual(state["phase"], "no_improvement")
        self.assertEqual(verification.completion_report(state)["status"], "no_improvement_found")
        self.assertFalse(state["review"]["verdict"]["approved"])
        self.assertEqual(state["baseline"], self.baseline)

    async def test_source_change_during_primary_review_blocks_acceptance(self):
        candidate = self.submit()
        await self.select_and_merge(candidate)
        with patch.object(self.controller, "dispatch_phase", side_effect=self.review_turns(change_during_review=True)):
            with self.assertRaisesRegex(ValueError, "Source or metric changed"):
                await self.controller.review()
        self.assertNotEqual(tasks.load(self.paths.forum)["phase"], "complete")

    async def test_grouped_candidate_submits_without_measurements_then_verification_scores_all(self):
        # A separate real repository keeps the existing single-chunk fixtures
        # unchanged while exercising a group the size of the observed failure.
        real_job = self.real_job
        def git_only(root, command, **kwargs):
            self.assertEqual(command[0], "git", "no model or native probes in the offline grouped regression")
            return real_job(root, command, **kwargs)
        self.real_job = git_only
        self.root = self.root / "grouped-project"
        self.root.mkdir()
        self.git(self.root, "init", "--quiet")
        self.git(self.root, "config", "user.name", "Fixture")
        self.git(self.root, "config", "user.email", "fixture@localhost")
        self.write(".gitignore", ".unity/\n.worktrees/\n.lake/\n.env\n")
        source = "".join(f"theorem grouped_{index:02d} : True := by\n  have h : True := by trivial\n  exact h\n"
                         for index in range(23))
        self.write("Example.lean", source)
        self.write("lean-toolchain", "leanprover/lean4:v4.34.1\n")
        self.write("lakefile.toml", 'name = "Example"\n')
        self.git(self.root, "add", ".")
        self.git(self.root, "commit", "--quiet", "-m", "grouped fixture baseline")
        self.write(".unity/metrics/length.md", self.metric["definition"])
        self.head = self.git(self.root, "rev-parse", "HEAD")
        self.paths = workflow.paths_for(self.root)
        tasks.initialize(self.paths.forum, self.root, run_id="optimize-grouped-offline-fixture", base_sha=self.head,
                         metric=self.metric, scope=self.scope,
                         config={"primary": "Primary", "agents": ["Primary", "Peer"], "targets": "Universe", "lake_args": []})
        tasks.set_baseline(self.paths.forum, verification.capture_baseline(self.root, metric=self.metric, scope=self.scope))
        inventory = tasks.scan_sources(self.root, self.scope["files"])
        tasks.install_inventory(self.paths.forum, inventory)
        chunk_ids = sorted(inventory["chunks"])
        self.assertEqual(len(chunk_ids), 23)
        changed_chunk = next(cid for cid, row in inventory["chunks"].items() if row["name"] == "grouped_00")
        workflow.phase(self.paths, "chunking")
        forum.configure(self.paths.forum, self.root, "chunking", "Primary")
        plan = forum.propose_chunk_plan("Primary", [{"chunk_ids": chunk_ids,
            "reason": "These 23 declarations share Example.lean; group their overlapping file edit scope"}],
            "Same-file grouped declaration fixture")
        tasks.accept_plan(self.paths.forum, plan["proposal_id"])
        for chunk_id in chunk_ids:
            self.seed_measurement(chunk_id)
        tasks.seal_baseline(self.paths.forum)
        with tasks.transaction(self.paths.forum) as state:
            state["measurements"] = deepcopy(state["baseline"]["measurements"])
        self.baseline = deepcopy(tasks.load(self.paths.forum)["baseline"])
        tasks.begin_round(self.paths.forum, max_rounds=5)
        self.controller = workflow.Controller(self.paths, self.roster, max_attempts=5)
        self.controller.evaluator = lambda: self.fake_evaluator
        task_id = next(iter(tasks.load(self.paths.forum)["tasks"]))
        tree = workflow.task_worktree(self.paths, "Primary-grouped", task_id)
        forum.configure(self.paths.forum, self.root, "optimizing", "Primary")
        env = {"UNITY_OPTIMIZE_TASK_ID": task_id, "UNITY_OPTIMIZE_WORKTREE": str(tree),
               "UNITY_OPTIMIZE_BASE_SHA": self.head, "UNITY_AGENT_NAME": "Primary"}
        with patch.dict(os.environ, env):
            strategy = forum.register_strategy("Primary", task_id, "Shorten one grouped proof",
                                               "Optimize one declaration and retain the other 22")
            assignment = forum.claim_strategy("Primary", strategy["strategy_id"])
            self.write("Example.lean", source.replace("by\n  have h : True := by trivial\n  exact h", "by trivial", 1), tree)
            self.git(tree, "add", "Example.lean")
            self.git(tree, "commit", "--quiet", "-m", "shorter grouped fixture proof")
            before = tasks.load(self.paths.forum)
            build_count = len(self.build_calls)
            candidate = forum.submit_candidate("Primary", assignment["assignment_id"],
                                               "One shorter proof; other 22 unchanged")
            submitted = tasks.load(self.paths.forum)
            self.assertEqual(submitted["rounds"], before["rounds"])
            self.assertEqual(submitted["baseline"], self.baseline)
            self.assertEqual(len(self.build_calls), build_count)
        await self.controller.check_submissions()
        checked = tasks.load(self.paths.forum)["candidates"][candidate["candidate_id"]]
        self.assertEqual(checked["status"], "checked", checked.get("verification"))
        self.assertEqual(len(checked["verification"]["comparisons"]), 23)
        self.assertEqual(sum(row["improved"] for row in checked["verification"]["comparisons"].values()), 1)
        self.assertTrue(all(row["passed"] for row in checked["verification"]["builds"]))
        selected = forum.select_candidate("Primary", candidate["candidate_id"], "All grouped measurements checked; one proof shorter")
        selected = tasks.load(self.paths.forum)["candidates"][selected["candidate_id"]]
        self.assertTrue(await self.controller.integrate_selected(selected))
        final = tasks.load(self.paths.forum)
        self.assertEqual(final["candidates"][candidate["candidate_id"]]["status"], "merged")
        self.assertEqual(final["tasks"][task_id]["status"], "complete")
        self.assertNotEqual(final["main_sha"], self.head)
        self.assertEqual(final["baseline"], self.baseline)
        integrated = verification.file_identity(self.root, self.scope)
        self.assertTrue(all(metrics.validate_measurement_binding(final["measurements"][cid], self.metric, integrated)
                            for cid in chunk_ids))


if __name__ == "__main__":
    unittest.main()
