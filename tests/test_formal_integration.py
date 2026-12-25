"""Interrupt the shared formal merge in a real Git repository with scripted Lean checks."""

import asyncio
import hashlib
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import test_formalize_rollback as fixture
from asyncclick.testing import CliRunner
from unity import autoformalize, formalize, solve
from unity.autoformalize import autoformalize_runtime
from unity.config import Paths
from unity.core import integration
from unity.formalize import formalize_runtime
from unity.solve import solve_formal_runtime


class Interrupted(Exception):
    """Stop a test at one write boundary."""


@contextmanager
def merging(runtime, *, unchanged=False, delete=False):
    """Use real Git files, artifacts, state transitions and publication checks."""
    case = fixture.FormalizeRollbackTests()
    case.setUp()
    with ExitStack() as stack:
        stack.callback(case.doCleanups)
        source = {"candidate_id": "source", "sha256": "a" * 64, "kind": "supplied_sources"}
        contract = {"version": 2, "sha256": "c" * 64}
        if unchanged:
            case.candidate.update(commit_sha=case.before, diff_sha256=hashlib.sha256(b"").hexdigest())
        if delete:
            fixture.git(case.root, "switch", "worker/Ada")
            fixture.git(case.root, "rm", "Context.lean")
            fixture.git(case.root, "commit", "-qm", "remove old source")
            rev = fixture.git(case.root, "rev-parse", "HEAD")
            diff = fixture.git(case.root, "diff", "--binary", "--full-index", case.before, rev) + "\n"
            case.candidate.update(commit_sha=rev, diff_sha256=hashlib.sha256(diff.encode()).hexdigest())
            fixture.git(case.root, "switch", "main")
        case.candidate.update(status="submitted", solution_candidate="source", solution_sha256=source["sha256"],
                              task_revision=1, strategy_id="strategy-1")
        case.task.update(status="candidate_pending", revision=1)
        if runtime.PIPELINE != "solve":
            case.paths.forum /= runtime.PIPELINE
            case.paths.forum.mkdir()
        case.path = case.paths.forum / f"{runtime.PIPELINE}-integration.json"
        with runtime.state.transaction(case.paths.forum) as state:
            state.update(run_id="run", phase="formalizing", formal_tasks={"target": case.task},
                         formal_candidates={"candidate-1": case.candidate}, input_source=source)
            state["formalization"].update(main_sha=case.before, solution_candidate="source", spec={},
                                          solution_sha256=source["sha256"], contract=contract)
        stack.enter_context(patch.object(runtime.state, "formal_source", return_value=source))
        stack.enter_context(patch.object(runtime, "require_source_matches"))
        stack.enter_context(patch.object(runtime, "_candidate_preflight", return_value=[]))
        stack.enter_context(patch.object(runtime.worktree, "verify_candidate_commit",
                                         return_value=case.candidate["commit_sha"]))
        stack.enter_context(patch.object(runtime.inputs, "validate_candidate_files", return_value=[]))
        stack.enter_context(patch.object(runtime.contract, "workspace_layout", return_value={}))
        stack.enter_context(patch.object(runtime.contract, "source_identity", side_effect=case.identity))
        stack.enter_context(patch.object(runtime.contract, "build_sources",
                                         return_value={"returncode": 0, "output": "ok"}))
        stack.enter_context(patch.object(runtime, "_review_new_declaration", return_value={
            "status": "passed", "issues": [], "policy_sha256": runtime.contract.policy_hash(),
            "contract_sha256": contract["sha256"],
        }))
        case.candidate = runtime.state.begin_formal_merge(case.paths.forum, "candidate-1")["candidate"]
        case.merge = lambda: runtime._integrate_and_record(case.paths, case.candidate, case.task)
        case.recover = lambda: runtime.recover_interrupted_formal_merges(case.paths)
        case.load = lambda: runtime.state.load_state(case.paths.forum)
        yield case


class FormalIntegrationTests(unittest.TestCase):
    def test_source_commands_keep_a_detached_checkout_detached(self):
        for runtime in (autoformalize_runtime, solve_formal_runtime):
            with self.subTest(runtime=runtime.PIPELINE), merging(runtime) as case:
                fixture.git(case.root, "switch", "--detach", case.before)
                with patch.object(runtime.state, "finish_formal_merge", side_effect=Interrupted):
                    with self.assertRaises(Interrupted):
                        case.merge()
                case.recover()
                self.assertEqual(fixture.git(case.root, "rev-parse", "main"), case.before)
                self.assertEqual(fixture.git(case.root, "rev-parse", "--symbolic-full-name", "HEAD"), "HEAD")
                self.assertEqual(case.load()["formal_candidates"]["candidate-1"]["status"], "merged")

    def test_fresh_command_keeps_an_orphaned_journal_until_restoration(self):
        for command, runtime in ((autoformalize, autoformalize_runtime), (solve, solve_formal_runtime),
                                 (formalize, formalize_runtime)):
            with self.subTest(runtime=runtime.PIPELINE), merging(runtime) as case, ExitStack() as stack:
                op = integration.prepare(case.root, case.path, runtime.PIPELINE, case.before, case.candidate)
                runtime.state.state_path(case.paths.forum).unlink()
                paths = Paths.from_unity_dir(case.root / ".unity")
                stack.enter_context(patch.object(command, "load_paths", return_value=paths))
                stack.enter_context(patch.object(command._command_core, "source_input"))
                stack.enter_context(patch.object(command._command_core, "command_roster", side_effect=Interrupted))
                denied = asyncio.run(CliRunner().invoke(command.command, []))
                self.assertIn("pending", denied.output, denied.exception)
                self.assertEqual(integration.load(case.path), op)
                integration.advance(case.path, op, "restored")
                permitted = asyncio.run(CliRunner().invoke(command.command, []))
                self.assertIsInstance(permitted.exception, Interrupted, permitted.output)

    def test_fresh_command_preserves_pending_work_and_continue_recovers_it(self):
        for command, runtime in ((autoformalize, autoformalize_runtime), (solve, solve_formal_runtime),
                                 (formalize, formalize_runtime)):
            for committed in (False, True):
                with self.subTest(runtime=runtime.PIPELINE, committed=committed), merging(runtime) as case, ExitStack() as stack:
                    if committed:
                        with patch.object(runtime.state, "finish_formal_merge", side_effect=Interrupted):
                            with self.assertRaises(Interrupted):
                                case.merge()
                    else:
                        runtime.contract.build_sources.side_effect = Interrupted
                        with self.assertRaises(Interrupted):
                            case.merge()
                    paths = Paths.from_unity_dir(case.root / ".unity")
                    marker = paths.unity / "state.json"
                    marker.write_text('{"command":"' + runtime.PIPELINE + '","phase":"formalizing"}')
                    original = marker.read_bytes(), case.path.read_bytes(), case.load()
                    stack.enter_context(patch.object(command, "load_paths", return_value=paths))
                    stack.enter_context(patch.object(command, "mark_phase"))
                    stack.enter_context(patch.object(command._command_core, "command_roster"))
                    stack.enter_context(patch.object(command._command_core, "source_input"))
                    stack.enter_context(patch.object(runtime.jobs, "terminate"))
                    if command == formalize:
                        stack.enter_context(patch.object(command.formalize_project, "baseline_is_valid", return_value=True))
                        stack.enter_context(patch.object(runtime.contract, "_baseline_matches", return_value=True))
                        stack.enter_context(patch.object(command.formalize_scope, "mode", return_value="all"))
                        stop = patch.object(command.formalize_project, "require_original_branch", side_effect=Interrupted)
                    else:
                        if command == autoformalize:
                            stack.enter_context(patch.object(command, "_check_anchors"))
                        stop = patch.object(command, f"_prepare_{runtime.PIPELINE}_environment", side_effect=Interrupted)
                    stack.enter_context(stop)
                    denied = asyncio.run(CliRunner().invoke(command.command, []))
                    self.assertIn("--continue", denied.output, denied.exception)
                    self.assertEqual((marker.read_bytes(), case.path.read_bytes(), case.load()), original)
                    resumed = asyncio.run(CliRunner().invoke(command.command, ["--continue"]))
                    self.assertIsInstance(resumed.exception, Interrupted, resumed.output)
                    self.assertIsNone(integration.load(case.path))
                    self.assertEqual(case.load()["formalization"]["main_sha"], fixture.git(case.root, "rev-parse", "HEAD"))
                    self.assertEqual(case.load()["formal_tasks"]["target"]["status"], "complete" if committed else "pending")

    def test_rollback_preserves_a_recreated_ignored_file(self):
        runtime = autoformalize_runtime
        with merging(runtime, delete=True) as case:
            context = case.root / "Context.lean"
            (case.root / ".git/info/exclude").write_text("Context.lean\n")

            def fail(*args, **kwargs):
                self.assertFalse(context.exists())
                context.write_text("local work")
                return {"returncode": 1, "output": "failed build"}

            runtime.contract.build_sources.side_effect = fail
            with self.assertRaises(ValueError):
                case.merge()
            self.assertEqual(context.read_text(), "local work")
            self.assertEqual(integration.load(case.path)["phase"], "applied")
            with self.assertRaises(ValueError):
                case.recover()
            self.assertEqual(context.read_text(), "local work")

    def test_cancellation_after_commit_leaves_a_recoverable_candidate(self):
        runtime = formalize_runtime
        with merging(runtime) as case:
            def interrupt(paths, state):
                if fixture.git(case.root, "rev-parse", "HEAD") != case.before:
                    raise runtime.jobs.JobCancelled("publication interrupted")

            runtime.require_source_matches.side_effect = interrupt
            with self.assertRaises(runtime.jobs.JobCancelled):
                case.merge()
            runtime.require_source_matches.side_effect = None
            self.assertEqual(case.load()["formal_candidates"]["candidate-1"]["status"], "merging")
            after = fixture.git(case.root, "rev-parse", "HEAD")
            case.recover()
            self.assertEqual(case.load()["formalization"]["main_sha"], after)
            self.assertEqual(case.load()["formal_candidates"]["candidate-1"]["status"], "merged")

    def test_verified_empty_change_resumes_after_the_state_write(self):
        runtime = solve_formal_runtime
        with merging(runtime, unchanged=True) as case:
            publish = integration.advance

            def interrupt(path, op, phase, **fields):
                if phase == "recorded":
                    raise Interrupted
                return publish(path, op, phase, **fields)

            with patch.object(integration, "advance", side_effect=interrupt):
                with self.assertRaises(Interrupted):
                    case.merge()
            published = case.load()
            self.assertEqual(published["formal_tasks"]["target"]["status"], "complete")
            case.recover()
            self.assertEqual(case.load(), published)
            self.assertEqual(fixture.git(case.root, "rev-parse", "HEAD"), case.before)
            self.assertIsNone(integration.load(case.path))

    def test_restore_staged_patch_and_reopen_before_commit(self):
        for runtime in (formalize_runtime, autoformalize_runtime, solve_formal_runtime):
            with self.subTest(runtime=runtime.PIPELINE), merging(runtime) as case:
                runtime.contract.build_sources.side_effect = Interrupted
                with self.assertRaises(Interrupted):
                    case.merge()
                self.assertEqual(integration.load(case.path)["phase"], "applied")
                user_file = case.root / "notes"
                user_file.write_text("keep")
                case.recover()
                case.recover()
                self.assertEqual(user_file.read_text(), "keep")
                self.assertEqual(fixture.git(case.root, "rev-parse", "HEAD"), case.before)
                self.assertIn("sorry", (case.root / "Target.lean").read_text())
                self.assertEqual(case.load()["formal_tasks"]["target"]["status"], "pending")
                self.assertIsNone(integration.load(case.path))

    def test_publish_exact_commit_once_before_state_write(self):
        for runtime in (formalize_runtime, autoformalize_runtime, solve_formal_runtime):
            with self.subTest(runtime=runtime.PIPELINE), merging(runtime) as case:
                def interrupt_after_commit(root, **kwargs):
                    if fixture.git(root, "rev-parse", "HEAD") != case.before:
                        raise Interrupted
                    return case.identity(root)
                runtime.contract.source_identity.side_effect = interrupt_after_commit
                with self.assertRaises(Interrupted):
                    case.merge()
                self.assertNotIn("after", integration.load(case.path))
                runtime.contract.source_identity.side_effect = case.identity
                after = fixture.git(case.root, "rev-parse", "HEAD")
                self.assertNotEqual(after, case.before)
                with patch.object(runtime.state, "finish_formal_merge", wraps=runtime.state.finish_formal_merge) as save:
                    case.recover()
                    case.recover()
                    save.assert_called_once()
                self.assertEqual(fixture.git(case.root, "rev-parse", "HEAD"), after)
                self.assertEqual(case.load()["formalization"]["main_sha"], after)
                self.assertEqual(case.load()["formal_tasks"]["target"]["status"], "complete")
                self.assertIsNone(integration.load(case.path))
                runtime.contract.build_sources.assert_called_once()
