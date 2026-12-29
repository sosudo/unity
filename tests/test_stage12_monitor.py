"""Check source reads during worker polls and at the decisions that need all input bytes."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import test_formalize_rollback as fixture
from unity.autoformalize import autoformalize_spec
from unity.config import Paths
from unity.core import command, runtime, spec
from unity.formalize import formalize_spec


class SourceMonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = Paths.from_unity_dir(root / ".unity")
        self.source = self.paths.unity / "source" / "book" / "chapter.txt"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"one")
        self.paths.unity_md.write_bytes(b"Scope\n## State\nA\n")
        self.state = {"phase": "formalizing", "run_id": "test", "revision": 1,
                      "input_source": {"sha256": formalize_spec.source_digest(self.paths)}}
        self.now = 10.0
        self.enterContext(patch.object(spec, "time", monotonic=lambda: self.now))

    def hooks(self, api):
        scope = (self.paths.unity_md.read_bytes() if api is autoformalize_spec
                 else spec.scope_bytes(self.paths))
        self.state["problem_sha256"] = hashlib.sha256(scope).hexdigest()
        return SimpleNamespace(PIPELINE=api.PIPELINE, require_source_matches=Mock(wraps=api.require_source_matches))

    async def poll(self, hooks, *steps):
        tasks = {"Ada": Mock(done=Mock(return_value=False))}
        workers = SimpleNamespace(
            paths=self.paths, pipeline=hooks.PIPELINE, hooks=hooks, tasks=tasks, agents={"Ada": object()},
            stopping={}, integration=None, launch_idle=Mock(), refresh_worker_targets=Mock(),
            reconcile_manifest_workers=Mock(), _stop_obsolete_workers=Mock(), _stop_candidate_workers=Mock(),
            _finish_integration=Mock(), _start_integration=Mock(), _resume_workers=Mock(), _shutdown=AsyncMock(),
            state_api=SimpleNamespace(load_state=lambda _: self.state, pending_replan=lambda _: False),
        )
        remaining = list(steps)
        hooks.stop_requested = lambda _: not remaining

        async def tick(_):
            action = remaining.pop(0)
            if action:
                action(workers)

        with patch.object(runtime.asyncio, "sleep", tick):
            await runtime.FormalWorkers.run_round(workers, Mock(), None)

    async def test_idle_polls_share_one_read_until_the_next_full_check(self):
        for api in (autoformalize_spec, formalize_spec):
            with self.subTest(pipeline=api.PIPELINE):
                hooks = self.hooks(api)
                await self.poll(hooks, None, None, None, lambda _: setattr(self, "now", self.now + 1), None)
                self.assertEqual(hooks.require_source_matches.call_count, 2)
                await self.poll(hooks, None)
                self.assertEqual(hooks.require_source_matches.call_count, 3)

    async def test_multiple_file_changes_need_one_full_check_per_poll(self):
        def change(_):
            self.source.write_bytes(b"one")
            self.source.with_name(".DS_Store").write_bytes(b"ignored")
            self.paths.unity_md.write_bytes(b"Scope\n## State\nB\n")

        hooks = self.hooks(formalize_spec)
        await self.poll(hooks, None, None, change, None, None)
        self.assertEqual(hooks.require_source_matches.call_count, 2)
        hooks = self.hooks(autoformalize_spec)
        with self.assertRaisesRegex(ValueError, "UNITY.md changed"):
            await self.poll(hooks, None, None, lambda _: self.paths.unity_md.write_bytes(b"Scope\n## State\nC\n"))

    async def test_each_source_edit_uses_the_original_rejection(self):
        def replace():
            info = self.source.stat()
            other.write_bytes(b"two")
            os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
            other.replace(self.source)

        other = self.source.with_name("other")
        for edit in (replace, lambda: self.source.rename(other), self.source.unlink,
                     lambda: other.write_bytes(b"extra"), lambda: other.symlink_to(self.source),
                     lambda: self.paths.unity_md.write_bytes(b"New scope\n")):
            with self.subTest(edit=edit):
                self.source.write_bytes(b"one")
                other.unlink(missing_ok=True)
                hooks = self.hooks(formalize_spec)
                with self.assertRaisesRegex(ValueError, "immutable UNITY.md scope changed"):
                    await self.poll(hooks, None, None, lambda _: edit())
                self.assertEqual(hooks.require_source_matches.call_count, 2)

    async def test_unavailable_file_details_cannot_suppress_a_full_check(self):
        hooks = self.hooks(formalize_spec)
        with patch.object(Path, "iterdir", side_effect=PermissionError):
            await self.poll(hooks, None, None, None)
        self.assertEqual(hooks.require_source_matches.call_count, 3)

    async def test_unknown_revision_and_pending_work_require_full_checks(self):
        for change in (lambda _: self.state.pop("revision"),
                       lambda w: w.stopping.update(Ada=Mock()),
                       lambda w: setattr(w, "integration", Mock())):
            with self.subTest(change=change):
                self.state["revision"] = 1
                hooks = self.hooks(formalize_spec)
                await self.poll(hooks, None, change, None)
                self.assertEqual(hooks.require_source_matches.call_count, 3)

    async def test_a_change_during_a_read_cannot_supply_the_next_poll(self):
        hooks = self.hooks(formalize_spec)
        with patch.object(spec, "_source_stamp", side_effect=[1, 2, 2, 2, 2], create=True):
            await self.poll(hooks, None, None, None)
        self.assertEqual(hooks.require_source_matches.call_count, 2)

    async def test_hidden_edits_fail_on_timeout_or_transition(self):
        def edit(workers):
            self.source.write_bytes(b"two")
            transition(workers)

        for transition in (lambda _: setattr(self, "now", self.now + 1),
                           lambda _: self.state.update(revision=2),
                           lambda _: self.state.update(phase="critic"),
                           lambda w: w.tasks["Ada"].done.configure_mock(return_value=True),
                           lambda w: w.agents.update(Bert=object())):
            with self.subTest(transition=transition), patch.object(
                    spec, "_source_stamp", return_value=1, create=True):
                self.source.write_bytes(b"one")
                self.state.update(phase="formalizing", revision=1)
                hooks = self.hooks(formalize_spec)
                with self.assertRaisesRegex(ValueError, "sources or immutable"):
                    await self.poll(hooks, None, None, edit)
                self.assertEqual(hooks.require_source_matches.call_count, 2)

    async def test_startup_and_completion_check_the_bytes_even_after_an_idle_poll(self):
        for api in (formalize_spec, autoformalize_spec):
            with self.subTest(pipeline=api.PIPELINE):
                self.state.update(phase="formalizing")
                self.source.write_bytes(b"one")
                hooks = self.hooks(api)
                await self.poll(hooks, None, None)
                hooks.stop_requested = lambda _: False
                hooks.configure_forum = Mock()
                hooks.state = SimpleNamespace(load_state=lambda _: self.state)
                self.source.write_bytes(b"two")
                with self.assertRaisesRegex(ValueError, "sources or"):
                    await runtime.Runtime._run_workers(hooks, None, None, self.paths, None, None)
                self.state.update(phase="complete")
                with self.assertRaisesRegex(ValueError, "sources or"):
                    await command.run_source_phases(hooks, hooks.state, None, None, self.paths, None, 1)

    async def test_source_edit_during_build_blocks_the_commit(self):
        case = fixture.FormalizeRollbackTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        hooks = self.hooks(formalize_spec)
        await self.poll(hooks, None, None)

        def build(*args, **kwargs):
            self.source.write_bytes(b"two")
            return {"returncode": 0, "output": "ok"}

        result = case.integrate(build, preflight=lambda *_: hooks.require_source_matches(self.paths, self.state))
        self.assertFalse(result["ok"])
        self.assertIn("immutable UNITY.md scope changed", result["error"])
        self.assertEqual(fixture.git(case.root, "rev-parse", "HEAD"), case.before)

    async def test_solve_and_bump_retain_their_poll_rules(self):
        for pipeline, count in (("solve", 2), ("bump", 3)):
            self.state.update(phase="formalizing")
            hooks = SimpleNamespace(PIPELINE=pipeline, require_source_matches=Mock())
            await self.poll(hooks, None, None, lambda _: self.state.update(phase="critic"))
            self.assertEqual(hooks.require_source_matches.call_count, count)
