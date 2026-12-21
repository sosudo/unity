"""Check that Solve preserves the supplied problem and the accepted paper."""

import hashlib
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from asyncclick.testing import CliRunner

from unity import artifacts, solve
from unity.config import Paths
from unity.solve import solve_state


class SolveInputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paths = Paths.from_unity_dir(Path(directory.name) / ".unity")
        self.paths.forum.mkdir(parents=True)
        self.paths.unity_md.write_text("Prove the result.")
        self.source = self.paths.unity / "source"
        self.source.mkdir()
        self.paper = self.source / "PROOF.tex"
        self.stop = self.paths.unity / "stop-requested"
        self.paper_text = "An independently accepted solution.\n"

    async def invoke(self, *, resume=False):
        async def stop_run(*args):
            self.stop.touch()

        roster = SimpleNamespace(agents=[SimpleNamespace(name="Ada"), SimpleNamespace(name="Bert")])
        with ExitStack() as stack:
            for name, value in {"load_paths": self.paths, "load_roster": roster,
                                "resume_point": "solving" if resume else None,
                                "build_solve_mcp": {}, "load_prompt": "", "mark_phase": None,
                                "_prepare_solve_environment": None, "_save_incomplete_report": None}.items():
                stack.enter_context(patch.object(solve, name, return_value=value))
            stack.enter_context(patch.object(solve.worktree, "main_commit", return_value="a" * 40))
            stack.enter_context(patch.object(solve._command_core, "recover_sources"))
            self.solving = stack.enter_context(patch.object(solve, "run_solving_runtime", side_effect=stop_run))
            self.chunking = stack.enter_context(patch.object(solve, "_chunk_accepted_solution", side_effect=stop_run))
            return await CliRunner().invoke(solve.command, ["--continue"] if resume else [])

    async def start(self):
        result = await self.invoke()
        self.assertEqual(result.exit_code, 0, (result.output, result.exception))
        self.solving.assert_awaited_once()
        self.stop.unlink()
        return solve_state.load_state(self.paths.forum)

    def approve_paper(self, replacement=None):
        record = artifacts.store_text(self.paths.artifacts, replacement or self.paper_text, kind="paper")
        candidate = solve_state.submit_solution_candidate(
            self.paths.forum, "Ada", record["artifact_id"], record["sha256"], "draft.tex",
            replace_accepted=replacement is not None,
        )["candidate"]
        solve_state.review_solution_candidate(
            self.paths.forum, candidate["candidate_id"], "Bert", "approve", "Proof checked."
        )
        return candidate["candidate_id"]

    def accept_paper(self):
        return solve_state.accept_solution_candidate(self.paths.forum, self.approve_paper(), "Unity")

    async def test_fresh_run_preserves_supplied_paper_and_drafts(self):
        supplied = self.source / "drafts/Ada/PROOF.tex"
        supplied.parent.mkdir(parents=True)
        supplied.write_text("Original problem draft")
        self.paper.write_text("Supplied reference")
        result = await self.invoke()
        self.assertEqual(self.paper.read_text(), "Supplied reference")
        self.assertEqual(supplied.read_text(), "Original problem draft")
        self.assertNotEqual(result.exit_code, 0)
        self.solving.assert_not_awaited()

    async def test_fresh_run_preserves_unrelated_draft_directory(self):
        extra = self.source / "drafts/notes.txt"
        extra.parent.mkdir()
        extra.write_text("Supplied notes")
        await self.start()
        self.assertEqual(extra.read_text(), "Supplied notes")

    async def test_agent_draft_cannot_displace_an_unrecorded_file(self):
        await self.start()
        draft = self.source / "drafts/Ada/PROOF.tex"
        draft.parent.mkdir(parents=True)
        draft.write_text("An input")
        for resume in (True, False):
            result = await self.invoke(resume=resume)
            self.assertNotEqual(result.exit_code, 0)
            self.assertEqual(draft.read_text(), "An input")
            self.solving.assert_not_awaited()

    async def test_unchanged_worker_draft_survives_stop_and_continue_but_user_edits_are_protected(self):
        await self.start()
        draft = self.source / "drafts/Ada/PROOF.tex"
        runtime = solve.solve_runtime
        roster = SimpleNamespace(agents=[SimpleNamespace(name="Ada")])

        async def worker(*args, **kwargs):
            draft.write_text("Work in progress")

        with patch.object(runtime, "spawn", side_effect=worker), \
             patch.object(runtime, "configure_forum"), \
             patch.object(runtime, "_shared_prompt", return_value=""), \
             patch.object(runtime, "_agent_runtime_env", return_value={}), \
             patch.object(runtime.library, "library_subagents", return_value=[]):
            await runtime.run_solving_runtime(roster, self.paths, {}, "")
        result = await self.invoke(resume=True)
        self.assertEqual(result.exit_code, 0, (result.output, result.exception))
        self.assertEqual(draft.read_text(), "Work in progress")
        draft.write_text("User edit")
        result = await self.invoke(resume=True)
        self.assertNotEqual(result.exit_code, 0)
        self.solving.assert_not_awaited()
        self.assertEqual(draft.read_text(), "User edit")

    async def test_new_run_clears_only_the_exact_submitted_draft(self):
        extra = self.source / "drafts/notes"
        extra.parent.mkdir()
        extra.write_text("An input")
        state = await self.start()
        draft = solve.solve_runtime._draft_path(self.paths, "Ada")
        draft.write_text(self.paper_text)
        solve.solve_spec.require_problem_matches(self.paths, state)
        record = artifacts.store_text(self.paths.artifacts, self.paper_text, kind="paper")
        solve_state.submit_solution_candidate(
            self.paths.forum, "Ada", record["artifact_id"], record["sha256"], str(draft.resolve())
        )
        await self.start()
        self.assertFalse(draft.exists())
        self.assertEqual(extra.read_text(), "An input")
        extra.write_text("Changed input")
        self.assertFalse(solve.solve_contract._problem_matches(self.paths, state))

    async def test_documents_change_the_problem_identity(self):
        notes = self.source / "given.pdf"
        notes.write_bytes(b"\x00A")
        state = await self.start()
        self.assertNotEqual(state["problem_sha256"], hashlib.sha256(self.paths.unity_md.read_bytes()).hexdigest())
        notes.write_bytes(b"\x00B")
        result = await self.invoke(resume=True)
        self.assertNotEqual(result.exit_code, 0)
        self.solving.assert_not_awaited()
        self.assertEqual(solve_state.load_state(self.paths.forum)["run_id"], state["run_id"])

    async def test_changed_input_blocks_acceptance_even_after_an_independent_review(self):
        document = self.source / "instructions.tex"
        document.write_text("Initial")
        await self.start()
        self.approve_paper()
        document.write_text("Changed")
        with patch.object(solve, "_review_quorum", return_value=1), self.assertRaises(ValueError):
            await solve._review_current_solution(SimpleNamespace(agents=[]), self.paths, 1)
        self.assertEqual(solve_state.load_state(self.paths.forum)["phase"], "solution_review")
        self.assertFalse(self.paper.exists())

    async def test_problem_identity_checks_paths_and_contents_during_formalization(self):
        notes = self.source / "notes"
        notes.write_text("Given conditions")
        await self.start()
        solve.materialize_solution(self.paths, self.accept_paper())
        state = solve_state.load_state(self.paths.forum)
        solve.require_source_matches(self.paths, state)
        self.assertTrue(solve.solve_contract._problem_matches(self.paths, state))
        for name, text in [("notes", "Edited conditions"), ("other", "Given conditions"), ("notes", None)]:
            with self.subTest(name=name, text=text):
                notes.unlink(missing_ok=True)
                if text is not None:
                    (self.source / name).write_text(text)
                self.assertFalse(solve.solve_contract._problem_matches(self.paths, state))
                with self.assertRaises(ValueError):
                    solve.require_source_matches(self.paths, state)
                (self.source / name).unlink(missing_ok=True)
                notes.write_text("Given conditions")
        (self.source / "added").write_bytes(b"")
        self.assertFalse(solve.solve_contract._problem_matches(self.paths, state))

    async def test_resume_restores_missing_paper_after_acceptance_and_checks_artifacts(self):
        previous = await self.start()
        self.assertEqual(previous["problem_sha256"], hashlib.sha256(self.paths.unity_md.read_bytes()).hexdigest())
        accepted = self.accept_paper()
        result = await self.invoke(resume=True)
        self.assertEqual(result.exit_code, 0, (result.output, result.exception))
        self.chunking.assert_awaited_once()
        self.assertEqual(self.paper.read_text(), self.paper_text)
        self.paper.unlink()
        (self.paths.artifacts / "blobs" / accepted["sha256"]).write_text("Different!")
        result = await self.invoke(resume=True)
        self.assertNotEqual(result.exit_code, 0)
        self.chunking.assert_not_awaited()
        self.assertFalse(self.paper.exists())

    async def test_restore_requires_independent_approval_and_all_components(self):
        await self.start()
        accepted = self.accept_paper()
        for change in ({"reviews": []}, {"reviews": [{"author": "Ada", "verdict": "approve"}]},
                       {"reviews": [*accepted["reviews"], {"author": "Eva", "verdict": "object"}]},
                       {"components": [{"artifact_id": accepted["artifact_id"], "result_id": "missing",
                                        "sha256": "0" * 64}]}):
            with self.subTest(change=change):
                with solve_state.transaction(self.paths.forum) as state:
                    state["solution_candidates"][accepted["candidate_id"]] = {**accepted, **change}
                result = await self.invoke(resume=True)
                self.assertNotEqual(result.exit_code, 0)
                self.chunking.assert_not_awaited()
                self.assertFalse(self.paper.exists())

    async def test_first_publication_preserves_a_concurrent_edit(self):
        await self.start()
        accepted = self.accept_paper()
        check = solve.solve_runtime._owned_outputs

        def conflict(*args, **kwargs):
            owned = check(*args, **kwargs)
            self.paper.write_text("Concurrent edit")
            return owned

        with patch.object(solve.solve_runtime, "_owned_outputs", side_effect=conflict):
            with self.assertRaises(FileExistsError):
                solve.materialize_solution(self.paths, accepted)
        self.assertEqual(self.paper.read_text(), "Concurrent edit")

    async def test_restore_never_replaces_a_concurrent_edit(self):
        await self.start()
        self.accept_paper()
        link = solve.os.link

        def conflict(source, destination):
            self.paper.write_text("Concurrent edit")
            link(source, destination)

        with patch.object(solve.os, "link", side_effect=conflict):
            result = await self.invoke(resume=True)
        self.assertNotEqual(result.exit_code, 0)
        self.chunking.assert_not_awaited()
        self.assertEqual(self.paper.read_text(), "Concurrent edit")

    async def test_fresh_run_and_recovery_preserve_edited_accepted_paper(self):
        await self.start()
        solve.materialize_solution(self.paths, self.accept_paper())
        self.paper.write_text("A local edit")
        for resume in (True, False):
            with self.subTest(resume=resume):
                result = await self.invoke(resume=resume)
                self.assertNotEqual(result.exit_code, 0)
                self.solving.assert_not_awaited()
                self.chunking.assert_not_awaited()
                self.assertEqual(self.paper.read_text(), "A local edit")

    async def test_fresh_run_can_clear_exact_previous_output(self):
        previous = await self.start()
        solve.materialize_solution(self.paths, self.accept_paper())
        current = await self.start()
        self.assertNotEqual(current["run_id"], previous["run_id"])
        self.assertFalse(self.paper.exists())

    async def test_new_review_can_replace_unchanged_generated_paper(self):
        await self.start()
        solve.materialize_solution(self.paths, self.accept_paper())
        replacement = "Corrected solution.\n"
        self.approve_paper(replacement)
        with patch.object(solve, "_review_quorum", return_value=1):
            await solve._review_current_solution(SimpleNamespace(agents=[]), self.paths, 1)
        self.assertEqual(self.paper.read_text(), replacement)

    async def test_paper_publication_preserves_conflicts_and_dangling_links(self):
        await self.start()
        accepted = self.accept_paper()
        self.paper.write_text("An added document")
        with self.assertRaises(ValueError):
            solve.materialize_solution(self.paths, accepted)
        self.assertEqual(self.paper.read_text(), "An added document")
        self.paper.unlink()
        destination = self.paths.project_root / "other.tex"
        self.paper.symlink_to(destination)
        with self.assertRaises(ValueError):
            solve.materialize_solution(self.paths, accepted)
        self.assertFalse(destination.exists())
