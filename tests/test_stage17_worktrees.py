"""Check ownership and recovery at each durable step of worker creation."""

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_stage9_worktrees as previous
from unity import artifacts, worktree
from unity.core import trial, validation
from unity.optimize import optimize_worktree


class Stop(Exception):
    """Interrupt the worker after a successful operation."""


class WorkerTests(unittest.TestCase):
    def setUp(self):
        fixture = previous.CompleteTests()
        fixture.enterContext = self.enterContext
        fixture.setUp()
        self.root, self.git = fixture.root, fixture.git
        self.head = self.git("rev-parse", "HEAD")
        self.run = SimpleNamespace(command="prove")
        self.enterContext(patch.object(trial, "_current", return_value=self.run))

    def interrupt(self, step, name, create=None):
        original_git, original_checkout = worktree._git, worktree.lake.run
        original_write = artifacts._atomic_write

        def git(root, *args, **kwargs):
            result = original_git(root, *args, **kwargs)
            if (step == "branch" and args[0] == "update-ref"
                    or step == "unlock" and args[:2] == ("worktree", "unlock")):
                raise Stop
            return result

        def checkout(*args, **kwargs):
            result = original_checkout(*args, **kwargs)
            if step == "checkout":
                raise Stop
            return result

        def write(path, data):
            original_write(path, data)
            if path.parent.name == "worktree-requests":
                event = "bound" if "binding" in json.loads(data) else "request"
            elif path.name == "unity-worktree.json":
                event = "ownership"
            elif path.parent.name == "prove-workspaces":
                event = "prove"
            else:
                return
            if step == event:
                raise Stop

        with patch.object(worktree, "_git", git), patch.object(worktree.lake, "run", checkout), \
                patch.object(artifacts, "_atomic_write", write), self.assertRaises(Stop):
            if create:
                create()
            else:
                worktree.create_worktree(name, self.root, preserve_existing=True, prove=True)
        return worktree.agent_worktree(self.root, name)

    def test_each_interruption_finishes_one_exact_worker(self):
        for index, step in enumerate(("request", "branch", "checkout", "bound", "ownership", "prove", "unlock")):
            name = f"Agent{index}"
            with self.subTest(step=step):
                tree = self.interrupt(step, name)
                record = self.root / ".unity/worktree-requests" / f"{name}.json"
                self.assertEqual(validation._record(record)["start"], self.head)
                worktree.recover_worktrees(self.root, "prove")
                self.assertFalse(record.exists())
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=tree), self.head)
                self.assertEqual(self.git("symbolic-ref", "--short", "HEAD", cwd=tree), "worktree/" + name)
                self.assertEqual((tree / ".unity").resolve(), self.root / ".unity")
                marker, expected = worktree._binding(self.root, tree)
                self.assertEqual(validation._record(marker), expected)
                self.assertFalse((marker.parent / "locked").exists())
                proof = validation._record(self.root / ".unity/prove-workspaces" / f"{name}.json")
                self.assertEqual(proof["path"], str(tree))
                worktree.recover_worktrees(self.root, "prove")
                self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), index + 2)

    def test_another_command_or_a_changed_revision_cannot_adopt_the_checkout(self):
        tree = self.interrupt("checkout", "A")
        worktree.recover_worktrees(self.root, "verify")
        self.assertFalse((tree / ".unity").exists())
        self.git("commit", "--allow-empty", "-qm", "changed")
        with self.assertRaises(ValueError):
            worktree.recover_worktrees(self.root, "prove")
        self.assertFalse((tree / ".unity").exists())
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=tree), self.head)

    def test_staged_ignored_and_hidden_changes_survive(self):
        tree = self.interrupt("checkout", "A")
        tracked = tree / "Data.lean"
        original = tracked.read_bytes()
        for kind in ("ignored", "hidden", "staged"):
            with self.subTest(kind=kind):
                target = tree / "note.saved" if kind == "ignored" else tracked
                if kind == "hidden":
                    self.git("update-index", "--assume-unchanged", target.name, cwd=tree)
                target.write_text(kind)
                if kind == "staged":
                    self.git("add", target.name, cwd=tree)
                with self.assertRaises(ValueError):
                    worktree.recover_worktrees(self.root, "prove")
                self.assertEqual(target.read_text(), kind)
                self.assertFalse((tree / ".unity").exists())
                if kind == "ignored":
                    target.unlink()
                elif kind == "hidden":
                    self.git("update-index", "--no-assume-unchanged", target.name, cwd=tree)
                    target.write_bytes(original)

    def test_preexisting_branch_at_the_right_commit_is_not_a_receipt(self):
        self.interrupt("request", "A")
        self.git("branch", "worktree/A", self.head)
        with self.assertRaisesRegex(ValueError, "branch changed"):
            worktree.recover_worktrees(self.root, "prove")
        self.assertFalse((self.root / ".worktrees/A").exists())
        self.assertEqual(self.git("rev-parse", "worktree/A"), self.head)

    def test_an_unrelated_git_lock_is_not_removed(self):
        tree = self.interrupt("checkout", "A")
        self.git("worktree", "unlock", str(tree))
        self.git("worktree", "lock", "--reason", "manual", str(tree))
        with self.assertRaisesRegex(ValueError, "lock"):
            worktree.recover_worktrees(self.root, "prove")
        self.assertIn("locked manual", self.git("worktree", "list", "--porcelain"))
        self.assertFalse((tree / ".unity").exists())

    def test_changed_or_redirected_requests_cannot_create_a_branch(self):
        self.interrupt("request", "A")
        path = self.root / ".unity/worktree-requests/A.json"
        original = path.read_bytes()
        path.write_bytes(original.replace(b'"prove"', b'"other"'))
        with self.assertRaises(ValueError):
            worktree.recover_worktrees(self.root, "prove")
        path.unlink()
        alternate = self.root / "request"
        alternate.write_bytes(original)
        path.symlink_to(alternate)
        with self.assertRaises(ValueError):
            worktree.recover_worktrees(self.root, "prove")
        self.assertEqual(alternate.read_bytes(), original)
        self.assertFalse(self.git("branch", "--list", "worktree/A"))

    def test_private_configuration_changes_block_optimize_recovery(self):
        self.run.command = "optimize"
        tree = self.interrupt("bound", "optimize-A", lambda: optimize_worktree.create_worktree("A", self.root))
        config = tree / ".unity/agents.yaml"
        original = config.read_bytes()
        config.write_text("operator edit")
        with self.assertRaisesRegex(ValueError, "runtime"):
            worktree.recover_worktrees(self.root, "optimize")
        self.assertEqual(config.read_text(), "operator edit")
        config.write_bytes(original)
        worktree.recover_worktrees(self.root, "optimize")
        self.assertFalse((tree / ".unity").is_symlink())
        marker, expected = worktree._binding(self.root, tree)
        self.assertEqual(validation._record(marker), expected)

    def test_formalize_recovery_keeps_the_command_prefix(self):
        self.run.command = "formalize"
        api = previous.formalize_orchestrator
        tree = self.interrupt("branch", "formalize-A", lambda: api.create_worktree("A", self.root))
        worktree.recover_worktrees(self.root, "formalize")
        self.assertEqual(api.agent_worktree(self.root, "A"), tree)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD", cwd=tree), "worktree/formalize-A")
        self.assertFalse(os.path.lexists(self.root / ".worktrees/A"))
