"""Keep all original proof targets through continuation, review and final verification."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import asyncclick as click

from unity import prove
from unity.prove import prove_state as store


def graph(*names):
    return dict(source="kernel", chunks=[
        dict(id=name, lean_decl=name, lean_file="Test.lean", type_contract={"sha256": name})
        for name in names
    ])


class TargetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        """Use the Prove state transitions with local workers and simulated compiler output."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.unity = root / ".unity"
        self.forum = self.unity / "forum"
        self.forum.mkdir(parents=True)
        self.paths = SimpleNamespace(project_root=root, unity=self.unity, forum=self.forum,
                                     agents_yaml=self.unity / "agents.yaml")
        self.dag = self.unity / "dag.json"
        self.record = self.unity / "prove-targets.json"
        self.phase = None
        self.plan = graph("A", "B")
        self.edit = lambda phase: None
        roster = SimpleNamespace(primary=SimpleNamespace(name="primary", backend="codex"))
        self.enterContext(patch.dict(os.environ, MAX_ATTEMPTS="1"))
        for name, value in dict(load_paths=lambda: self.paths, load_roster=lambda *a, **k: roster,
                                build_mcp=lambda *a, **k: {}, resume_point=lambda p, c, cont: self.phase if cont else None,
                                architect=lambda *a: None, mark_phase=lambda *a: None,
                                load_prompt=lambda name: name, _retrospective_enabled=lambda: True).items():
            self.enterContext(patch.object(prove, name, value))
        self.discover = self.enterContext(patch.object(prove, "build_prove_dag", side_effect=self.discover_targets))
        self.runtime = self.enterContext(patch.object(prove, "run_prove_runtime", AsyncMock(side_effect=self.solve)))
        self.dispatch = self.enterContext(patch.object(prove, "dispatch", AsyncMock(side_effect=self.review)))
        self.final = self.enterContext(patch.object(prove.prove_contract, "verify_final"))
        self.done = self.enterContext(patch.object(prove, "mark_done"))

    def discover_targets(self, *args):
        self.dag.write_text(json.dumps(self.plan))
        return self.plan

    async def solve(self, *args, reset_state):
        store.initialize_from_dag(self.forum, self.dag, "same", reset=reset_state)
        with store.transaction(self.forum) as state:
            for row in state["declarations"].values():
                row["status"] = "solved"

    async def review(self, *args, **kwargs):
        if args[2] == "prove/CRITIC":
            (self.unity / "critic.json").write_text(json.dumps(dict(approved=True, verdict="proven", reopen=[])))
        self.edit(args[2])

    async def start(self, selection="All"):
        await prove.prove.callback(targets=selection, continue_=False)
        self.done.assert_called_once()
        for mock in (self.runtime, self.dispatch, self.done, self.final, self.discover):
            mock.reset_mock()
        self.phase = "proving"

    async def resume(self, selection="All"):
        await prove.prove.callback(targets=selection, continue_=True)

    async def test_reloading_a_reduced_graph_cannot_drop_an_unresolved_target(self):
        self.discover_targets()
        store.initialize_from_dag(self.forum, self.dag, "same")
        with store.transaction(self.forum) as state:
            state["declarations"]["A"]["status"] = "solved"
        before = store.state_path(self.forum).read_bytes()
        self.dag.write_text(json.dumps(graph("A")))
        with self.assertRaises(ValueError):
            store.initialize_from_dag(self.forum, self.dag, "same")
        self.assertEqual(store.state_path(self.forum).read_bytes(), before)
        self.assertFalse(store.all_solved(store.load_state(self.forum)))

    async def test_continue_refuses_a_removed_target_before_dispatch(self):
        await self.start()
        with store.transaction(self.forum) as state:
            state["declarations"]["B"]["status"] = "unresolved"
        self.dag.write_text(json.dumps(graph("A")))
        before = store.state_path(self.forum).read_bytes()
        for self.phase in ("chunking", "proving", "critic", None):
            with self.subTest(phase=self.phase), self.assertRaises(click.ClickException):
                await self.resume()
        self.assertEqual(store.state_path(self.forum).read_bytes(), before)
        self.discover.assert_not_called()
        self.runtime.assert_not_awaited()
        self.dispatch.assert_not_awaited()
        self.done.assert_not_called()

    async def test_restored_original_scope_permits_fresh_and_continued_checks(self):
        await self.start()
        before = self.record.read_bytes()
        for self.phase in ("chunking", "proving", "critic", "retrospective", None):
            await self.resume()
            self.assertEqual(set(self.final.call_args.args[1]), {"A", "B"})
            self.assertEqual(self.record.read_bytes(), before)
        self.discover.assert_not_called()
        self.assertEqual(self.done.call_count, 5)
        self.plan = graph("New")
        self.phase = None
        await prove.prove.callback(targets="New", continue_=False)
        self.assertEqual(set(self.final.call_args.args[1]), {"New"})
        self.assertNotEqual(self.record.read_bytes(), before)

    async def test_missing_or_damaged_original_cannot_use_current_graph(self):
        await self.start()
        self.phase = "retrospective"
        for data in (None, "{}", "{", '{"selection": "All", "selection": "A"}'):
            if data is None:
                self.record.unlink()
            else:
                self.record.write_text(data)
            with self.subTest(data=data), self.assertRaises(click.ClickException):
                await self.resume()
        self.final.assert_not_called()
        self.done.assert_not_called()

    async def test_missing_or_invalid_state_cannot_rebind_an_existing_run(self):
        await self.start()
        path = store.state_path(self.forum)
        state = json.loads(path.read_text())
        del state["targets_sha256"]
        for data in (None, "{", "{}", json.dumps(state)):
            if data is None:
                path.unlink()
            else:
                path.write_text(data)
            with self.subTest(data=data), self.assertRaises(click.ClickException):
                await self.resume()
        self.record.unlink()
        with self.assertRaises(click.ClickException):
            await self.resume()
        self.discover.assert_not_called()
        self.runtime.assert_not_awaited()
        self.done.assert_not_called()

    async def test_a_different_selection_cannot_reuse_the_same_targets(self):
        await self.start()
        self.record.write_text(json.dumps(prove._target_record(self.plan, "Test.lean")))
        with self.assertRaises(click.ClickException):
            await self.resume("Test.lean")
        self.runtime.assert_not_awaited()
        self.done.assert_not_called()

    async def test_initial_interruption_requires_the_original_graph_for_recovery(self):
        with patch.object(prove, "toposort", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            await prove.prove.callback(targets="All", continue_=False)
        self.phase = "chunking"
        self.dag.write_text(json.dumps(graph("A")))
        with self.assertRaises(click.ClickException):
            await self.resume()
        self.runtime.assert_not_awaited()
        self.dag.write_text(json.dumps(self.plan))
        await self.resume()
        self.done.assert_called_once()
        self.discover.assert_called_once()
        self.assertEqual(set(self.final.call_args.args[1]), {"A", "B"})

    async def test_failed_fresh_discovery_cannot_continue_the_previous_run(self):
        await self.start()
        original = json.loads(self.record.read_text())
        self.discover.side_effect = ValueError("Build failed")
        with self.assertRaisesRegex(click.ClickException, "Build failed"):
            await prove.prove.callback(targets="New", continue_=False)
        self.phase = "chunking"
        with self.assertRaises(click.ClickException):
            await self.resume()
        self.assertEqual(json.loads(self.record.read_text())["targets"], original["targets"])
        self.runtime.assert_not_awaited()
        self.done.assert_not_called()

    async def test_owner_or_contract_changes_do_not_replace_the_original(self):
        await self.start()
        for key, value in (("lean_file", "Wrong.lean"), ("type_contract", {"sha256": "changed"})):
            changed = graph("A", "B")
            changed["chunks"][0][key] = value
            self.dag.write_text(json.dumps(changed))
            with self.subTest(field=key), self.assertRaises(click.ClickException):
                await self.resume()
        self.runtime.assert_not_awaited()
        self.done.assert_not_called()

    async def test_replacement_of_both_working_copies_cannot_change_the_goal(self):
        await self.start()
        with store.transaction(self.forum) as state:
            state["declarations"].pop("B")
        self.dag.write_text(json.dumps(graph("A")))
        self.phase = "critic"
        with self.assertRaises(click.ClickException):
            await self.resume()
        self.dispatch.assert_not_awaited()
        self.done.assert_not_called()

    async def test_neither_reviewer_can_remove_an_original_target(self):
        def remove(phase):
            if phase == changed:
                with store.transaction(self.forum) as state:
                    state["declarations"].pop("B")

        self.edit = remove
        for changed in ("prove/CRITIC", "prove/RETROSPECTIVE"):
            with self.subTest(phase=changed), self.assertRaises(click.ClickException):
                await prove.prove.callback(targets="All", continue_=False)
        self.done.assert_not_called()

    async def test_changed_record_during_final_inspection_blocks_completion(self):
        self.final.side_effect = lambda *a: self.record.write_text("{}")
        with self.assertRaises(click.ClickException):
            await prove.prove.callback(targets="All", continue_=False)
        self.done.assert_not_called()

    async def test_ordinary_omission_keeps_the_original_selection(self):
        await self.start("Test.lean")
        ctx = await prove.prove.make_context("prove", ["--continue"])
        async with ctx:
            await self.resume()
        self.done.assert_called_once()
        self.assertEqual(json.loads(self.record.read_text())["selection"], "Test.lean")
        self.discover.assert_not_called()

    async def test_an_explicit_selection_or_a_prepared_mismatch_stops(self):
        await self.start("Test.lean")
        for planned, args in ((False, ["--targets", "All"]), (True, [])):
            ctx = await prove.prove.make_context("prove", ["--continue", *args])
            async with ctx:
                with patch.object(prove.trial, "planned", return_value=planned), self.assertRaises(click.ClickException):
                    await self.resume()
        self.runtime.assert_not_awaited()
        self.done.assert_not_called()
