"""Bump's modules, files and advertised tools stay workflow-owned; no providers or Lean."""

import ast
import asyncio
import importlib
import inspect
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from unity.formalize import (
    formalize_spec as formalize_input, formalize_workspace as formalize_jobs, formalize_state,
)
from unity.bump import (
    bump_spec as bump_input, bump_workspace as bump_jobs, bump_orchestrator, bump_spawn, bump_state, bump_tasks,
)
from unity.config import Paths
from unity.forum import formalize_server, bump_server, bump_workflow_server


SOURCE = Path(__file__).resolve().parents[1] / "unity"


class BumpForkIsolationTests(unittest.TestCase):
    def test_workflow_modules_do_not_import_other_structured_workflows(self):
        pipeline = importlib.import_module("unity.bump")
        files = [SOURCE / "bump.py", SOURCE / "bump_lake_guard.py", SOURCE / "forum/bump_server.py"]
        files.append(SOURCE / "forum/bump_workflow_server.py")
        self.assertTrue(all(path.is_file() for path in files))
        required = {
            "advisory_cache", "bootstrap", "contract", "delta", "dependencies", "inventory",
            "migration", "orchestrator", "planner", "preparation", "project", "recursive",
            "representation", "runtime", "setup", "spawn", "spec", "state", "tasks", "verification",
            "workflow", "workspace",
        }
        for unit in required:
            with self.subTest(unit=unit):
                component = getattr(pipeline, f"bump_{unit}")
                self.assertEqual(Path(inspect.getfile(type(component))).resolve(), (SOURCE / "bump.py").resolve())
        forbidden = ("formalize", "autoformalize", "solve", "prove")
        for path in files:
            with self.subTest(module=path.name):
                for node in ast.walk(ast.parse(path.read_text())):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        names = [node.module or "", *(alias.name for alias in node.names)]
                    else:
                        continue
                    for name in names:
                        self.assertFalse(any(part.startswith(forbidden) for part in name.split(".")), name)

    def test_owned_functions_are_not_aliases_to_formalize(self):
        pipeline = importlib.import_module("unity.bump")
        comparison = importlib.import_module("unity.formalize")
        for suffix, function in (("state", "load_state"), ("runtime", "run_formalizing_runtime"),
                                 ("spawn", "spawn"), ("contract", "build_sources"),
                                 ("workspace", "run"), ("representation", "current_representation_review"),
                                 ("representation", "completion_report")):
            with self.subTest(module=suffix):
                owned = getattr(pipeline, "bump_" + suffix)
                original = getattr(comparison, "formalize_" + suffix)
                self.assertIsNot(owned, original)
                method = getattr(owned, function)
                other = getattr(original, function)
                self.assertIsNot(method, other)
                self.assertIsNot(getattr(method, "__func__", method), getattr(other, "__func__", other))
                self.assertEqual(method.__module__, "unity.bump")

    def test_forum_paths_and_state_files_are_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = Paths.from_unity_dir(Path(directory) / ".unity")
            own = bump_input.bump_paths(paths)
            original = formalize_input.formalize_paths(paths)
            self.assertEqual(own.forum, paths.forum / "bump")
            self.assertEqual(original.forum, paths.forum / "formalize")
            self.assertNotEqual(bump_state.state_path(own.forum), formalize_state.state_path(original.forum))
            self.assertEqual(own.project_root, paths.project_root)
            self.assertEqual(own.artifacts, paths.artifacts)
            with bump_state.transaction(own.forum) as state:
                state["run_id"] = "bump-only"
            self.assertEqual(bump_state.load_state(own.forum)["run_id"], "bump-only")
            self.assertFalse(formalize_state.state_path(original.forum).exists())
            self.assertEqual(formalize_state.load_state(original.forum)["run_id"], "")

    def test_registered_job_directories_and_cancellation_tokens_are_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(bump_jobs._jobs_dir(root), root / ".unity/jobs/bump")
            self.assertEqual(formalize_jobs._jobs_dir(root), root / ".unity/jobs/formalize")
            self.assertIsNot(bump_jobs._cancellation, formalize_jobs._cancellation)

    def isolate_forums(self):
        """Restore both Bump servers and their shared discussion settings after the test."""
        for service in (bump_server, bump_workflow_server):
            self.enterContext(patch.multiple(service, FORUM_DIR=Path("forum"), PROJECT_ROOT=None,
                                             PROFILE=service.PROFILE))
        self.enterContext(patch.object(bump_server, "_COMPILER_WORKFLOW", False))
        self.enterContext(patch.multiple(bump_server.discussion, FORUM_DIR=Path("forum"),
                                         PROJECT_ROOT=None, ICRL_ENABLED=False))

    def test_phase_tools_are_bump_owned_without_cross_workflow_tools(self):
        self.isolate_forums()
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        forum = root / ".unity/forum/bump"
        self.assertEqual(bump_server.PROFILES, bump_server.PROFILE_TOOLS.keys() | bump_workflow_server.PROFILES)
        for service in (bump_server, bump_workflow_server):
            compiler = service is bump_workflow_server
            if compiler:
                bump_tasks.initialize(forum, root, run_id="bump-test", base_sha="base", version="v4.34.1")
            for profile in sorted(bump_server.PROFILES):
                with self.subTest(service=service.__name__, profile=profile):
                    if profile not in service.PROFILE_TOOLS:
                        with self.assertRaises(ValueError):
                            bump_server.configure(forum, root, profile)
                            bump_server.build_server(profile)
                        continue
                    bump_server.configure(forum, root, profile)
                    self.assertEqual(bump_server._COMPILER_WORKFLOW, compiler)
                    self.check_phase_tools(service, profile)

    def check_phase_tools(self, service, profile):
        """Check the tools that the Bump server actually advertises."""
        server = bump_server.build_server(profile)
        names = {tool.name for tool in asyncio.run(server.list_tools())}
        self.assertEqual(names, {tool.__name__ for tool in service.PROFILE_TOOLS[profile]})
        self.assertTrue({"bump_task", "bump_brief"}.issubset(names))
        self.assertFalse(any(name.startswith(("formalize_", "autoformalize_", "solve_", "prove_")) for name in names))
        self.assertNotIn("submit_solution_candidate", names)
        self.assertNotIn("prepare_formal_worktree", names)
        self.assertEqual("submit_formalization_verdict" in names, service is bump_server and profile == "critic")
        self.assertEqual("finalize_formalization" in names, profile == "formalizing")
        self.assertEqual("submit_migration_verdict" in names, service is bump_workflow_server and profile == "critic")
        self.assertEqual("submit_repair" in names, profile in {"preparing", "repairing"})
        self.assertEqual("answer_assistance" in names, profile == "assisting")
        self.assertEqual("request_assistance" in names, profile == "repairing")
        for tool in service.PROFILE_TOOLS[profile]:
            self.assertEqual(tool.__module__, service.__name__)

    def test_bump_server_configuration_does_not_mutate_formalize(self):
        self.isolate_forums()
        before = (formalize_server.FORUM_DIR, formalize_server.PROJECT_ROOT,
                  formalize_server.PROFILE)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bump_server.configure(root / ".unity/forum/bump", root, "critic")
            self.assertEqual(bump_server.PROFILE, "critic")
            self.assertEqual(before, (formalize_server.FORUM_DIR, formalize_server.PROJECT_ROOT,
                                      formalize_server.PROFILE))

    def test_mcp_configuration_uses_own_server_and_runtime_environment(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {}, clear=True):
            paths = bump_input.bump_paths(Paths.from_unity_dir(Path(directory) / ".unity"))
            config = bump_orchestrator.build_bump_mcp(paths, "formalizing")
            self.assertEqual(set(config), {"lean-lsp", "unity-forum"})
            args = config["unity-forum"]["args"]
            self.assertIn("unity.forum.bump_server", args)
            self.assertIn(str(paths.forum), args)
            self.assertNotIn("unity.forum.formalize_server", args)
            runtime = {"UNITY_BUMP_TASK_ID": "own-task", "UNITY_FORMALIZE_TASK_ID": "other-task",
                       "API_KEY": "test-secret"}
            rebound = bump_spawn.bump_mcp_with_runtime_env(config, runtime)
            env = rebound["lean-lsp"]["env"]
            self.assertEqual(env["UNITY_BUMP_TASK_ID"], "own-task")
            self.assertNotIn("UNITY_FORMALIZE_TASK_ID", env)
            self.assertNotIn("API_KEY", env)
            self.assertEqual(config["lean-lsp"]["env"], {})

    def test_prompts_and_catalogs_do_not_advertise_other_workflows_tools(self):
        prompts = [*SOURCE.glob("prompts/BUMP_*_TOOLS.md"),
                   *SOURCE.glob("prompts/bump/*.md")]
        self.assertGreater(len(prompts), 10)
        for path in prompts:
            with self.subTest(prompt=path.name):
                text = path.read_text()
                for name in ("formalize_task(", "formalize_brief(", "autoformalize_task(", "autoformalize_brief(", "solve_task(",
                             "solve_brief(", "submit_solution_candidate(", "reopen_solving("):
                    self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()
