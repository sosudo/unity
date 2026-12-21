"""Protect the inherited retry and worker lifecycle during Bump adaptation.

Bump and Formalize must use the same worker exit procedure after a transport error.
The migration planner and compiler checks can differ.
No providers, subprocesses, native tools, or evaluation runs are used.
"""

import ast
import asyncio
import inspect
import math
import os
from pathlib import Path
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from unity.bump import bump_runtime, bump_spawn, bump_tasks, bump_workflow
from unity.formalize import formalize_runtime, formalize_spawn


def normalized_tree(source):
    source = source.replace("BUMP", "FORMALIZE").replace("Bump", "Formalize").replace("bump", "formalize")
    return ast.parse(textwrap.dedent(source))


def semantic_source(function):
    return ast.dump(normalized_tree(inspect.getsource(function)), include_attributes=False)


def ordinary_worker_tree(tree):
    """Ignore only Bump's explicit fatal cleanup rethrow, not ordinary handling."""
    class RemoveFatalCleanupRethrow(ast.NodeTransformer):
        def visit_Try(self, node):
            self.generic_visit(node)
            node.handlers = [handler for handler in node.handlers if not (
                isinstance(handler.type, ast.Name)
                and handler.type.id == 'SpawnCleanupError'
                and handler.name is None
                and len(handler.body) == 1
                and isinstance(handler.body[0], ast.Raise)
                and handler.body[0].exc is None
                and handler.body[0].cause is None)]
            return node
    return RemoveFatalCleanupRethrow().visit(tree)


def worker_exit_blocks(module):
    tree = ordinary_worker_tree(normalized_tree(inspect.getsource(module._run_workers)))
    expected = ast.dump(ast.parse("for name, running in list(tasks.items()):\n    pass").body[0].target)
    blocks = [node for node in ast.walk(tree) if isinstance(node, ast.For)
              and ast.dump(node.target) == expected
              and ast.unparse(node.iter) == "list(tasks.items())"]
    if not blocks:
        raise AssertionError("expected worker lifecycle loops")
    return [ast.dump(node, include_attributes=False) for node in blocks]


class BumpRestartParityTests(unittest.TestCase):
    def test_migration_role_prompts_preserve_declaration_strategy_and_final_gate(self):
        """Check the instructions that the compiler controller sends to each role."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        paths = bump_workflow.paths_for(root)
        bump_tasks.initialize(paths.forum, root, run_id="test", base_sha="base", version="v4.34.1")
        primary = SimpleNamespace(name="Ada")
        controller = bump_workflow.Controller(paths, SimpleNamespace(agents=[primary], primary=primary))
        prompts = Path(bump_spawn.__file__).parent / "prompts"
        tools = (prompts / "BUMP_WORKFLOW_TOOLS.md").read_text()
        roles = {}
        for profile in ("preparing", "repairing", "critic"):
            with patch.object(bump_workflow, "spawn") as spawn:
                asyncio.run(controller.worker(primary, "fixture", root, profile, asyncio.Event()))
            spawn.assert_awaited_once()
            system = spawn.await_args.args[1]
            roles[profile] = (prompts / "bump" / (profile.upper() + ".md")).read_text()
            self.assertIn(roles[profile], system)
            self.assertIn(tools, system)
        for name in ("bump/CHUNKING.md", "bump/FORMALIZING.md", "BUMP_FORMALIZING_TOOLS.md"):
            roles[name] = (prompts / name).read_text()
        for name, text in {**roles, "tools": tools}.items():
            with self.subTest(prompt=name):
                self.assertNotIn("project_scope=changes", text)
                self.assertNotIn("Prefer one module per independent task", text)
                self.assertNotIn("proof holes are allowed", text)
                self.assertNotIn("may contain theorem proof holes", text)
        self.assertIn("compiler-driven", roles["preparing"])
        self.assertIn("Do not silently drop failing modules, introduce new holes/axioms, or weaken declarations",
                      roles["preparing"])
        self.assertIn("Every source declaration is tracked as a chunk, including declarations that already compile",
                      roles["repairing"])
        self.assertIn("Only chunks needing work consume repair assignments", roles["repairing"])
        self.assertIn("Do not replace claims by weaker statements, insert new `sorry`/`admit`/axioms", roles["repairing"])
        self.assertIn("a declaration error in the same file lies strictly after that range", roles["repairing"])
        self.assertIn("merged partial progress is not final acceptance", roles["repairing"])
        self.assertIn("request_repair_scope", tools)
        self.assertIn("Approval requires the identical current passed snapshot with no queued issues", tools)
        self.assertIn("required default and supplemental modules were built", roles["critic"])
        self.assertIn("new holes, unexplained new axioms, or omissions are not valid repairs", roles["critic"])
        self.assertIn("requires all required current builds and the current audit snapshot to pass", roles["critic"])
        self.assertIn("Do not approve stale snapshots, failed machine evidence, missing selected coverage", roles["critic"])

    def test_retry_decisions_and_backoff_remain_copied_from_formalize(self):
        self.assertEqual(bump_spawn._PERMANENT, formalize_spawn._PERMANENT)
        # Bump's process terminator now additionally observes bounded actual
        # closure before reporting/accounting; test_bump_spawn_cleanup exercises
        # that Bump-only guard. Transport retry decisions/backoff remain identical.
        for name in ("_max_retries", "_retry_sleep", "_give_up", "_idle_guard"):
            with self.subTest(function=name):
                self.assertEqual(semantic_source(getattr(bump_spawn, name)),
                                 semantic_source(getattr(formalize_spawn, name)))

    def test_worker_cleanup_and_failed_launch_recovery_remain_copied(self):
        for name in ("_cancel", "_formal_launch_retry_key"):
            with self.subTest(function=name):
                self.assertEqual(semantic_source(getattr(bump_runtime, name)),
                                 semantic_source(getattr(formalize_runtime, name)))

    def test_transport_exception_uses_the_same_worker_completion_path(self):
        self.assertEqual(worker_exit_blocks(bump_runtime), worker_exit_blocks(formalize_runtime))
        for runtime in (bump_runtime, formalize_runtime):
            with self.subTest(pipeline=runtime.PIPELINE), \
                    patch(f"unity.{runtime.PIPELINE}.FormalWorkers") as factory, \
                    patch.object(runtime, "stop_requested", return_value=False), \
                    patch.object(runtime, "configure_forum"), \
                    patch.object(runtime, "require_source_matches"), \
                    patch.object(runtime.state, "load_state", return_value={}), \
                    patch("unity.bump.bump_migration.require_task_identities"), \
                    patch.object(runtime._console, "print") as log:
                workers = factory.return_value
                failed, empty = Mock(), Mock()
                failed.result.side_effect = RuntimeError("transport")
                empty.result.return_value = None
                workers.tasks = {"failed": failed, "empty": empty}
                workers.stopping = set()

                async def run_round(collect, jobs, **options):
                    collect()

                workers.run_round = run_round
                asyncio.run(runtime.run_formalizing_runtime([], Mock(), {}, ""))
                log.assert_called_once()
                self.assertIn("transport", log.call_args.args[0])
                self.assertEqual(workers.finish_worker.call_args_list,
                                 [call("failed", None, False), call("empty", None, True)])

    def test_cleanup_abort_normalization_ignores_only_the_explicit_fatal_reraise(self):
        def normalized_handler(handler):
            tree = ast.parse('try:\n    work()\n' + handler + '\nexcept Exception:\n    ordinary_failure()')
            return ast.dump(ordinary_worker_tree(tree), include_attributes=False)
        self.assertNotIn('SpawnCleanupError', normalized_handler('except SpawnCleanupError:\n    raise'))
        for handler in ('except SpawnCleanupError as error:\n    raise',
                        'except SpawnCleanupError:\n    raise error',
                        'except SpawnCleanupError:\n    log()\n    raise',
                        'except OtherCleanupError:\n    raise'):
            with self.subTest(handler=handler):
                self.assertIn('CleanupError', normalized_handler(handler))

    def test_removed_transport_quarantine_cannot_reappear(self):
        source = Path(bump_runtime.__file__).read_text()
        for legacy in ("transport_blocked", "BumpTransportRetriesExhausted",
                       "transport_retries_exhausted"):
            self.assertNotIn(legacy, source)

    def test_rate_limits_keep_the_inherited_bounded_backend_retry_behavior(self):
        failure = RuntimeError("429 Too Many Requests")
        with patch.dict(os.environ, {"MAX_ATTEMPTS": "5"}):
            for module in (bump_spawn, formalize_spawn):
                with self.subTest(module=module.__name__):
                    self.assertEqual(module._retry_sleep(failure), 60.0)
                    self.assertFalse(module._give_up(failure, 4))
                    self.assertTrue(module._give_up(failure, 5))
        with patch.dict(os.environ, {"MAX_ATTEMPTS": ""}):
            self.assertTrue(math.isinf(bump_spawn._max_retries()))
            self.assertFalse(bump_spawn._give_up(failure, 1000))

    def test_non_rate_limit_retry_behavior_also_matches(self):
        with patch.dict(os.environ, {"MAX_ATTEMPTS": "5"}):
            transient = RuntimeError("server temporarily unavailable")
            permanent = RuntimeError("authentication failed")
            self.assertEqual(bump_spawn._retry_sleep(transient), 600.0)
            self.assertFalse(bump_spawn._give_up(transient, 4))
            self.assertTrue(bump_spawn._give_up(transient, 5))
            self.assertFalse(bump_spawn._give_up(permanent, 1))
            self.assertTrue(bump_spawn._give_up(permanent, 2))


if __name__ == "__main__":
    unittest.main()
