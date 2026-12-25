"""Interrupt Prove at the Git and state writes. Use a temporary repository and a local build fixture."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from unity import prove, worktree
from unity.core import integration
from unity.forum import server


class Interrupted(BaseException):
    """Simulate the loss of the controller."""


class ProveIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.forum = self.root / ".unity/forum"
        self.path = self.forum / "prove-integration.json"
        self.source = self.root / "Main.lean"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", "/dev/null")
        self.source.write_text("theorem target : True := by sorry\n")
        self.git("add", "Main.lean")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("switch", "-qc", "worker")
        self.source.write_text("theorem target : True := trivial\n")
        self.git("commit", "-qam", "candidate")
        self.commit = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        self.store = prove.prove_state
        with self.store.transaction(self.forum) as state:
            state["main_sha"] = self.base
            state["declarations"]["target"] = dict(decl="target", type_contract={"sha256": "original"},
                                                   status="candidate_pending")
            state["candidates"]["c"] = dict(candidate_id="c", author="worker", status="submitted",
                                              decl="target", strategy_id="s", commit_sha=self.commit,
                                              merge_attempts=0, endorsements=[], objections=[])
        self.enterContext(patch.object(server, "FORUM_DIR", self.forum))
        self.enterContext(patch.object(server, "PROJECT_ROOT", self.root))
        self.review = self.enterContext(patch.object(worktree.candidate_review, "review_candidate",
                                                     return_value={"status": "passed", "issues": []}))
        run = subprocess.run
        self.build = subprocess.CompletedProcess(["lake", "build"], 0, "build passed", "")

        def local(args, **kwargs):
            return self.build if args == ["lake", "build"] else run(args, **kwargs)

        self.enterContext(patch.object(subprocess, "run", side_effect=local))

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def sync(self):
        return server.sync_to_main("c", "reviewer")

    def recover(self):
        self.store.recover_integration(self.root, self.forum)

    def interrupt(self, phase, *, after=True):
        advance = integration.advance

        def stop(path, op, current, **kwargs):
            if current == phase and not after:
                raise Interrupted
            result = advance(path, op, current, **kwargs)
            if current == phase:
                raise Interrupted
            return result

        with patch.object(integration, "advance", side_effect=stop), self.assertRaises(Interrupted):
            self.sync()

    def test_reservation_not_saved_does_not_touch_dirty_main(self):
        self.source.write_text("user change")
        with patch.object(self.store, "_write_unlocked", side_effect=Interrupted), self.assertRaises(Interrupted):
            self.sync()
        self.recover()
        self.assertEqual(self.source.read_text(), "user change")
        self.assertEqual(self.store.load_state(self.forum)["candidates"]["c"]["status"], "submitted")
        self.assertEqual(self.sync()["status"], "merge_blocked")

    def test_active_reservation_still_returns_a_conflict(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            def review(*args, **kwargs):
                conflict = pool.submit(self.sync).result(timeout=5)
                self.assertTrue(conflict["conflict"])
                self.assertEqual(conflict["status"], "verifying")
                return {"status": "passed", "issues": []}

            self.review.side_effect = review
            self.assertEqual(self.sync()["status"], "merged")
            self.review.assert_called_once()

    def test_interrupted_application_restores_only_the_candidate(self):
        self.interrupt("applied")
        (self.root / "Notes.txt").write_text("keep")
        self.recover()
        self.assertEqual((self.root / "Notes.txt").read_text(), "keep")
        self.assertEqual(self.source.read_text(), self.git("show", "HEAD:Main.lean") + "\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.store.load_state(self.forum)["candidates"]["c"]["status"], "merge_blocked")
        self.assertEqual(self.sync()["status"], "merged")

    def test_interruption_before_applied_write_can_restore_a_known_tree(self):
        self.interrupt("applied", after=False)
        self.assertEqual(integration.load(self.path)["phase"], "prepared")
        self.assertEqual(self.git("write-tree"), self.git("rev-parse", "worker^{tree}"))
        self.recover()
        self.assertEqual(self.git("write-tree"), self.git("rev-parse", "HEAD^{tree}"))
        self.assertEqual(self.store.load_state(self.forum)["candidates"]["c"]["status"], "merge_blocked")

    def test_preview_preserves_a_new_main_commit_across_interrupted_application(self):
        (self.root / "Other.lean").write_text("other work")
        self.git("add", "Other.lean")
        self.git("commit", "-qm", "other task")
        before = self.git("rev-parse", "HEAD")
        self.interrupt("applied", after=False)
        self.recover()
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("write-tree"), self.git("rev-parse", "HEAD^{tree}"))
        self.assertEqual(self.sync()["status"], "merged")
        self.assertEqual((self.root / "Other.lean").read_text(), "other work")

    def test_conflict_leaves_the_original_checkout_clean(self):
        self.source.write_text("different main change")
        self.git("commit", "-qam", "other task")
        before = self.git("rev-parse", "HEAD")
        self.assertEqual(self.sync()["status"], "failed")
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("status", "--porcelain", "-uno"), "")
        self.assertEqual(self.source.read_text(), "different main change")
        self.assertIsNone(integration.load(self.path))
        self.review.assert_not_called()

    def test_ignored_file_blocks_a_candidate_with_the_same_path(self):
        path = self.root / "Extra.lean"
        self.git("switch", "-q", "worker")
        path.write_text("candidate")
        self.git("add", "Extra.lean")
        self.git("commit", "--amend", "--no-edit", "-q")
        with self.store.transaction(self.forum) as state:
            state["candidates"]["c"]["commit_sha"] = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        (self.root / ".gitignore").write_text("Extra.lean\n")
        path.write_text("local")
        self.assertFalse(self.sync()["sync"]["ok"])
        self.assertEqual(path.read_text(), "local")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.review.assert_not_called()

    def assert_preserved(self, phase):
        with self.assertRaises(ValueError):
            self.sync()
        with self.assertRaises(ValueError):
            self.recover()
        self.assertEqual(self.source.read_text(), "external work")
        self.assertEqual(integration.load(self.path)["phase"], phase)
        self.assertEqual(self.store.load_state(self.forum)["candidates"]["c"]["status"], "verifying")

    def test_failed_build_keeps_concurrent_edits(self):
        run = subprocess.run.side_effect

        def edit(args, **kwargs):
            if args == ["lake", "build"]:
                self.source.write_text("external work")
                self.build.returncode = 1
            return run(args, **kwargs)

        with patch.object(subprocess, "run", side_effect=edit):
            self.assert_preserved("applied")
        self.review.assert_not_called()

    def test_review_error_keeps_a_concurrent_commit(self):
        def edit(*args, **kwargs):
            self.source.write_text("external work")
            self.git("commit", "-qam", "user")
            raise RuntimeError("review failure")

        self.review.side_effect = edit
        self.assert_preserved("applied")
        self.assertEqual(self.git("log", "-1", "--format=%s"), "user")

    def test_staged_change_during_cherry_pick_is_never_adopted(self):
        git = worktree._git

        def edit(root, *args, **kwargs):
            result = git(root, *args, **kwargs)
            if args[0] == "cherry-pick":
                self.source.write_text("external work")
                self.git("add", "Main.lean")
            return result

        with patch.object(worktree, "_git", side_effect=edit):
            self.assert_preserved("prepared")
        self.assertEqual(self.git("show", ":Main.lean"), "external work")
        self.review.assert_not_called()

    def test_failed_commit_preserves_edits_from_a_hook(self):
        hooks = self.root / "hooks"
        hooks.mkdir()
        hook = hooks / "pre-commit"
        hook.write_text("#!/bin/sh\nprintf 'external work' >Main.lean\nexit 1\n")
        hook.chmod(0o755)
        self.git("config", "core.hooksPath", str(hooks))
        self.assert_preserved("verified")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_changed_reservation_or_artifact_preserves_the_index(self):
        self.interrupt("verified")
        staged = self.git("write-tree")
        with self.store.transaction(self.forum) as state:
            state["candidates"]["c"]["merging_by"] = "other"
        with self.assertRaises(ValueError):
            self.recover()
        self.assertEqual(self.git("write-tree"), staged)
        with self.store.transaction(self.forum) as state:
            state["candidates"]["c"]["merging_by"] = "reviewer"
        sha = integration.load(self.path)["build"]["sha256"]
        (self.root / ".unity/artifacts/blobs" / sha).write_bytes(b"stale")
        with self.assertRaises(ValueError):
            self.recover()
        self.assertEqual(self.git("write-tree"), staged)

    def test_changed_index_and_working_file_block_recovery(self):
        self.interrupt("verified")
        self.source.write_text("new change")
        for staged in (False, True):
            if staged:
                self.git("add", "Main.lean")
            with self.subTest(staged=staged), self.assertRaises(ValueError):
                self.recover()
            self.assertEqual(self.source.read_text(), "new change")
            self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
            self.assertEqual(integration.load(self.path)["phase"], "verified")

    def test_commit_before_receipt_is_published_once(self):
        self.interrupt("recorded", after=False)
        head = self.git("rev-parse", "HEAD")
        self.assertNotEqual(head, self.base)
        self.assertTrue(self.sync()["idempotent"])
        self.recover()
        state = self.store.load_state(self.forum)
        self.assertEqual(state["main_sha"], head)
        self.assertEqual(state["declarations"]["target"]["accepted_candidate"], "c")
        self.assertEqual(state["candidates"]["c"]["verification"]["status"], "passed")
        self.assertEqual([e["kind"] for e in state["events"]].count("candidate_merged"), 1)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertIsNone(integration.load(self.path))
        self.review.assert_called_once()

    def test_published_state_does_not_repeat_side_effects(self):
        self.interrupt("complete", after=False)
        state = self.store.state_path(self.forum)
        before = state.read_bytes()
        self.recover()
        self.assertEqual(state.read_bytes(), before)
        self.assertTrue(self.sync()["idempotent"])
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")
        self.review.assert_called_once()

    def test_new_commit_and_replaced_evidence_cannot_be_accepted(self):
        self.interrupt("recorded")
        op = integration.load(self.path)
        original = self.store.state_path(self.forum).read_bytes()
        directory = self.root / ".unity/artifacts"
        for key in ("build", "verification"):
            record = json.loads((directory / "records" / (op[key]["artifact_id"] + ".json")).read_bytes())
            blob = directory / "blobs" / record["sha256"]
            saved = blob.read_bytes()
            blob.write_text("replacement")
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.recover()
            blob.write_bytes(saved)
        self.git("commit", "--allow-empty", "-qm", "new work")
        head = self.git("rev-parse", "HEAD")
        with self.assertRaises(ValueError):
            self.recover()
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.store.state_path(self.forum).read_bytes(), original)

    def test_changed_goal_stops_the_command_before_initialization(self):
        self.interrupt("recorded")
        with self.store.transaction(self.forum) as state:
            state["declarations"]["target"]["type_contract"]["sha256"] = "changed"
        with chdir(self.root), patch.object(prove, "load_roster") as roster:
            for resume in (False, True):
                with self.subTest(resume=resume), self.assertRaisesRegex(prove.click.ClickException, "recover"):
                    asyncio.run(prove.prove.callback(targets="All", continue_=resume))
            roster.assert_not_called()

    def test_interrupted_failure_preserves_the_original_build_result(self):
        self.build.returncode = 1
        self.interrupt("rejected")
        self.recover()
        candidate = self.store.load_state(self.forum)["candidates"]["c"]
        self.assertEqual(candidate["status"], "failed")
        self.assertEqual(candidate["merge_build"]["returncode"], 1)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertIsNone(integration.load(self.path))
        self.review.assert_not_called()
