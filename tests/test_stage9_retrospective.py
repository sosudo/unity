"""Check the two source commands after a retrospective in a temporary Git project."""

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from asyncclick.testing import CliRunner

from unity import artifacts, autoformalize, solve
from unity.config import Paths
from unity.core import command


class RetrospectiveTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, hooks, change=""):
        """Resume an accepted result. Simulate the worker and the Lean review."""
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            home = Path(directory).resolve()
            stack.enter_context(patch.dict(os.environ, HOME=str(home),
                                          RETROSPECTIVE="false" if change == "disabled" else "true"))
            root = home / "project"
            paths = Paths.from_unity_dir(root / ".unity")
            paths.forum.mkdir(parents=True)
            paths.unity_md.write_text("Prove True.")
            source = paths.unity / "source" / "PROOF.tex"
            source.parent.mkdir()
            source.write_text("By definition.")
            lean = root / "Main.lean"
            lean.write_text("example : True := by trivial\n")
            commit = ("-c", "user.name=Unity", "-c", "user.email=test@localhost", "commit", "-qm", "test")
            for args in (("init", "-q"), ("add", "Main.lean"), commit):
                subprocess.run(["git", *args], cwd=root, check=True)
            name = hooks.PIPELINE
            state_api = getattr(hooks, name + "_state")
            contract = getattr(hooks, name + "_contract")
            representation = getattr(hooks, name + "_representation")
            agent = SimpleNamespace(name="Ada")
            roster = SimpleNamespace(agents=[agent], primary=agent)
            main = hooks.worktree.main_commit(root)
            inputs = contract._file_hashes(root)
            state = dict(run_id="run", phase="complete", problem_sha256=hashlib.sha256(paths.unity_md.read_bytes()).hexdigest(),
                         formalization=dict(contract=dict(version=3), spec={}, accepted_verdict_id="ok"),
                         critic_verdicts=[dict(verdict_id="ok", review=dict(source_coverage=["complete"]))])
            if hooks is solve:
                paper = artifacts.store_text(paths.artifacts, source.read_text(), kind="paper")
                paper.update(status="accepted", candidate_id="paper")
                state.update(solution=dict(status="accepted", accepted_candidate="paper"), solution_candidates=dict(paper=paper))
            else:
                state.update(input_source=hooks.snapshot_sources(paths))
                stack.enter_context(patch.object(hooks, "_check_anchors"))
                stack.enter_context(patch.object(hooks._runtime_core, "require_finished_merge"))

            report = paths.unity / "retrospective.json"
            library = home / ".unity" / "library"
            lesson = library / "tactics" / "lesson.md"
            views = []
            damaged = change in {"lean", "extra", "source", "scope", "report", "commit", "blob", "failed_edit"}

            async def worker(agents, team, prompt, task, cwd, mcp, **kwargs):
                views.append(cwd)
                self.assertEqual(agents, [agent])
                self.assertEqual(kwargs["log_context"]["phase"], "retrospective")
                if change in {"source", "lean", "scope", "extra"}:
                    {"source": source, "lean": lean, "scope": paths.unity_md,
                     "extra": root / "input.txt"}[change].write_text("changed")
                elif change == "report":
                    state["final_report"]["artifact_id"] = "artifact-000000000000"
                elif change == "blob":
                    artifacts._blob_path(paths.artifacts, state["final_report"]["sha256"]).write_text("changed")
                elif change == "commit":
                    subprocess.run(["git", *commit, "--allow-empty"], cwd=root, check=True)
                elif change == "failed_edit":
                    source.write_text("changed")
                self.assertEqual((cwd / ".unity").resolve(), paths.unity)
                self.assertEqual(cwd.parent, root / ".worktrees")
                self.assertEqual(hooks.worktree.main_commit(cwd), main)
                (cwd / "Main.lean").write_text("private edit")
                if hooks is autoformalize:
                    roots = hooks.autoformalize_spawn._worktree_write_roots(cwd)
                    self.assertIn(library, roots)
                    self.assertNotIn(root, roots)
                    settings = hooks.autoformalize_orchestrator.claude_worktree_options(cwd, roots)
                    check = settings["hooks"]["PreToolUse"][0].hooks[0]
                    for target in (lesson, report, lean, source):
                        result = await check(dict(tool_name="Write", tool_input=dict(file_path=str(target))), None, None)
                        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"],
                                         "allow" if target in (lesson, report) else "deny")
                if change in {"failed", "failed_edit"}:
                    return [RuntimeError("optional failure")]
                lesson.write_text("Use trivial.")
                report.write_text(json.dumps(dict(run_id="run", status="written",
                    entries=[dict(path="tactics/lesson.md", evidence=["Main.lean"])])))
                return [None]

            for key, value in (("load_paths", paths), ("load_roster", roster), ("resume_point", "complete"),
                               ("_prepare_" + name + "_environment", None), ("configure_forum", None),
                               ("build_" + name + "_mcp", {})):
                stack.enter_context(patch.object(hooks, key, return_value=value))
            stack.enter_context(patch.object(command, "recover_sources"))
            stack.enter_context(patch.object(state_api, "load_state", return_value=state))
            stack.enter_context(patch.object(state_api, "initialize" if hooks is solve else "initialize_source",
                                             return_value=state))
            stack.enter_context(patch.object(state_api, "transaction", side_effect=lambda _: nullcontext(state)))
            stack.enter_context(patch.object(representation, "completion_report", side_effect=lambda _, accepted:
                dict(main_sha=main, status="accepted" if accepted else "incomplete")))
            stack.enter_context(patch.object(contract, "snapshot_is_current", side_effect=lambda *_:
                contract._file_hashes(root) == inputs and hooks.worktree.main_commit(root) == main))
            save = stack.enter_context(patch.object(hooks, "persist_report", wraps=hooks.persist_report))
            stack.enter_context(patch.object(hooks, "dispatch", side_effect=worker))
            done = stack.enter_context(patch.object(hooks, "mark_done"))
            result = await CliRunner().invoke(hooks.command, ["--continue"])
            self.assertEqual(result.exit_code, int(damaged), (result.output, result.exception))
            self.assertEqual(done.call_count, int(not damaged))
            self.assertEqual(state["final_report"]["status"], "incomplete" if damaged else "accepted")
            self.assertEqual([item.kwargs["accepted"] for item in save.call_args_list],
                             [True] if change == "disabled" else [True, True] + ([False] if damaged else []))
            if change == "disabled":
                self.assertEqual(views, [])
                self.assertFalse(report.exists())
                return
            self.assertEqual(len(views), 1)
            self.assertEqual(command.retrospective_outputs(views[0]), ())
            if hooks is autoformalize:
                self.assertNotIn(library, hooks.autoformalize_spawn._worktree_write_roots(views[0]))
            self.assertEqual(lean.read_text(), "changed" if change == "lean" else "example : True := by trivial\n")
            if change in {"source", "failed_edit"}:
                self.assertEqual(source.read_text(), "changed")
            saved = json.loads(report.read_bytes())
            failed = change in {"failed", "failed_edit"}
            self.assertEqual(saved["status"], "incomplete" if failed else "written", saved)
            if failed:
                self.assertIn("retrospective agent failed", saved["reason"])
            else:
                self.assertEqual(saved["entries"][0]["sha256"], hashlib.sha256(lesson.read_bytes()).hexdigest())
            if damaged:
                self.assertIn("Project changed after acceptance", result.output)

    async def test_private_work_and_library_access(self):
        for hooks in (solve, autoformalize):
            with self.subTest(command=hooks.PIPELINE):
                await self.exercise(hooks)

    async def test_project_source_scope_and_report_changes_prevent_completion(self):
        for hooks in (solve, autoformalize):
            for change in ("lean", "extra", "source", "scope", "report", "commit", "blob", "failed_edit"):
                with self.subTest(command=hooks.PIPELINE, change=change):
                    await self.exercise(hooks, change)

    async def test_optional_failure_and_disabled_retrospective(self):
        for hooks in (solve, autoformalize):
            for change in ("failed", "disabled"):
                with self.subTest(command=hooks.PIPELINE, change=change):
                    await self.exercise(hooks, change)
