"""Check the formal worker controller without model calls or changes to a project."""

import asyncio
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from unity.autoformalize import autoformalize_runtime
from unity.bump import bump_runtime
from unity.core import runtime, schedule
from unity.formalize import formalize_runtime
from unity.solve import solve_formal_runtime


class FormalSchedulingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tasks = {key: dict(task_id=key, status="pending", revision=1, dependencies=deps)
                      for key, deps in (("leaf", []), ("root", []), ("next", ["root"]), ("end", ["next"]))}
        self.state = dict(phase="formalizing", formal_tasks=self.tasks, formal_candidates={}, events=[],
                          formalization=dict(main_sha="main", revision=2), strategies={}, worker_tasks={},
                          input_source=dict(kind="supplied_sources", candidate_id="s", sha256="sha"))

    async def launch(self, hooks, names=("Ada",), *, prepared=True, exclude=()):
        """Exercise the real eligibility, task ordering and prompt generation paths."""
        api = hooks.state
        server = hooks._server
        roster = SimpleNamespace(agents=[SimpleNamespace(name=n) for n in names])
        paths = SimpleNamespace(project_root=Path("/unused"), forum=Path("/unused"))
        with ExitStack() as stack:
            def use(obj, name, **kw):
                return stack.enter_context(patch.object(obj, name, **kw))

            use(api, "reconcile_rejected_representations", return_value=self.state)
            use(api, "load_state", return_value=self.state)
            use(api, "snapshot_attempt", return_value={})
            if exclude:
                available = api.task_available_to
                use(api, "task_available_to", side_effect=lambda s, a, t: (a, t) not in exclude and available(s, a, t))
            use(server, "prepare_formal_worktree", return_value={"ok": prepared})
            use(server, "verification_blockers", return_value=[])
            use(hooks, "_formal_launch_retry_key", return_value="key")
            use(hooks, "_agent_runtime_env", return_value={})
            use(hooks, "_formal_worktree", return_value=paths.project_root)
            use(hooks.worktree, "symlink_lake_cache")
            use(hooks.worktree, "link_runtime_state")
            use(hooks.reviews, "recover_representation_reviews")
            use(hooks.reviews, "pending_representation_reviews", return_value=[])
            use(hooks.library, "library_context", return_value="")
            use(hooks.library, "library_subagents", return_value=[])
            for attr in ("load_prompt", "forum_brief", "_preamble"):
                use(hooks, attr, return_value="")
            use(hooks, "_git", return_value=SimpleNamespace(stdout=""))
            spawn = use(hooks, "spawn", new=AsyncMock())
            record = use(schedule, "record")
            workers = runtime.FormalWorkers(hooks, hooks.PIPELINE, api, server, hooks.reviews, roster, paths, {}, "")
            workers.launch_idle()
            await asyncio.gather(*workers.tasks.values())
            self.records = [call.args for call in record.call_args_list]
            self.prompts = [call.args[2] for call in spawn.call_args_list]
            return [call.kwargs["log_context"]["task_id"] for call in spawn.call_args_list]

    async def test_rank_ready_work_and_keep_the_lowest_active_load(self):
        for hooks in (solve_formal_runtime, formalize_runtime, autoformalize_runtime, bump_runtime):
            with self.subTest(pipeline=hooks.PIPELINE):
                self.assertEqual(await self.launch(hooks, ("Ada", "Ben", "Cam")), ["root", "leaf", "root"])
                self.assertEqual(self.records[0][0]["root"]["unblocks"], 2)
                self.assertEqual(self.records[2][0]["root"]["active"], 1)
                self.assertIn("independent method", self.prompts[2])
                self.assertNotIn("independent method", self.prompts[0])

    async def test_no_new_assignment_for_preserved_work_or_an_unsuccessful_launch(self):
        self.state["worker_tasks"]["ada"] = "leaf"
        self.assertEqual(await self.launch(formalize_runtime), ["leaf"])
        self.assertEqual(self.records, [])
        self.state["worker_tasks"].clear()
        self.assertEqual(await self.launch(formalize_runtime, prepared=False), [])
        self.assertEqual(self.records, [])
        self.assertEqual(await self.launch(formalize_runtime, exclude={("Ada", "root")}), ["leaf"])
        self.assertEqual(list(self.records[0][0]), ["leaf"])

    async def test_only_a_current_migration_error_gets_a_repair_instruction(self):
        self.tasks.pop("next")
        self.tasks.pop("end")
        self.tasks["root"]["migration"] = dict(diagnostic_ids=["d"], diagnostics=[
            dict(id="d", severity="error", message="unknown identifier Example")])
        self.state["events"].append(dict(kind="migration_diagnostics_refreshed", event_id="e",
                                         main_sha="main", compiler_tasks=["root"]))
        self.assertEqual(await self.launch(bump_runtime), ["root"])
        self.assertTrue(self.records[0][0]["root"]["root"])
        self.assertIn("Search the local environment", self.prompts[0])
        self.state["formalization"]["main_sha"] = "new"
        self.assertEqual(await self.launch(bump_runtime), ["leaf"])
        self.assertFalse(self.records[0][0]["root"]["root"])
        self.assertNotIn("Search the local environment", self.prompts[0])

    def candidate(self, number, **fields):
        key = f"c{number}"
        row = dict(task_id="root", candidate_id=key, commit_sha=key, status="failed", author="Ada",
                   task_revision=1, solution_candidate="s", solution_sha256="sha", updated_at=number,
                   error="unsolved goals", build=dict(returncode=1, seconds=3), strategy_id=key)
        self.state["formal_candidates"][key] = {**row, **fields}
        self.state["strategies"][key] = dict(family_key=key)

    def test_evidence_excludes_old_cached_and_execution_failures(self):
        self.candidate(1)
        self.candidate(2, task_revision=0)
        self.candidate(3, solution_sha256="old")
        self.candidate(4, error="provider failure")
        self.candidate(5, build={}, verification=dict(status="failed", seconds=15))
        self.candidate(6, build=dict(returncode=None, seconds=22))
        self.candidate(7, status="merged", verification=dict(status="passed", native_pending=True))
        self.candidate(8, status="merged", verification=dict(status="passed", seconds=4),
                       build=dict(returncode=0, seconds=1))
        self.assertEqual(runtime._formal_evidence(formalize_runtime.state, self.state),
                         {"root": dict(failed=1, verified=1, seconds=4)})

    def test_change_method_only_after_similar_current_failures_for_this_worker(self):
        self.candidate(1, task_revision=0)
        self.candidate(2, author="Bob")
        self.candidate(3)
        def prompt():
            return formalize_runtime._rejection_recovery_prompt(self.state, "Ada", "root")
        self.assertIn("first failed tactic", prompt())
        self.assertNotIn("different proof method", prompt())
        self.candidate(4)
        self.assertIn("different proof method", prompt())
        self.assertIn("different strategy family", prompt())
        self.candidate(5, status="merged")
        self.assertEqual(prompt(), "")
        self.candidate(6)
        self.assertNotIn("different proof method", prompt())
