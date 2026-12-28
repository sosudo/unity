"""Check agent identity and the data that must survive project cleanup."""

import json
import subprocess
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path

from asyncclick.testing import CliRunner

from unity import cli, config, worktree
from unity.formalize import formalize_orchestrator
from unity.optimize import optimize_worktree


class RosterTests(unittest.TestCase):
    def roster(self, *groups):
        with tempfile.TemporaryDirectory() as base:
            path = Path(base) / "agents.yaml"
            path.write_text(json.dumps({"agents": [
                dict(group, model="local", backend="codex") for group in groups]}))
            return config.load_roster(path, use_learned_strength=False)

    def test_worktree_collisions_within_and_across_groups(self):
        for a, b in (("a.b", "a_b"), ("A.B", "a_b"), ("a/b", "a b"), ("Ada", " Ada "), ("A", "a")):
            with self.subTest(a=a, b=b):
                with self.assertRaisesRegex(ValueError, "shares"):
                    self.roster(dict(names=[a, b]))
                with self.assertRaisesRegex(ValueError, "shares"):
                    self.roster(dict(name=a), dict(name=b))

    def test_invalid_and_distinct_names(self):
        for name in (" ", "", None, 7):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.roster(dict(names=[name]))
        agents = self.roster(dict(names=["a.b", "a-b"]), dict(name="C", primary=True)).agents
        self.assertEqual([(a.name, a.is_primary) for a in agents], [("a.b", False), ("a-b", False), ("C", True)])


class CompleteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.unity = self.root / ".unity"
        self.workers = self.root / ".worktrees"
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        (self.root / "Data.lean").write_text("def x := 1\n")
        self.ignore = self.root / ".gitignore"
        self.ignore.write_bytes(b".unity/\r\n.worktrees/\r\n.lake/\r\n*.saved")
        self.git("add", ".gitignore", "Data.lean")
        self.git("commit", "-qm", "initial")
        self.unity.mkdir()
        (self.unity / "agents.yaml").write_text("agents: []")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    async def complete(self, answer="y", cwd=None):
        with chdir(cwd or self.root):
            return await CliRunner().invoke(cli.cli, ["complete"], input=answer + "\n")

    async def test_cleanup_requires_confirmation_and_preserves_gitignore(self):
        trees = [api.create_worktree("Ada", self.root)
                 for api in (worktree, formalize_orchestrator, optimize_worktree)]
        (self.root / ".lake/packages").mkdir(parents=True)
        worktree.symlink_lake_cache(trees[0], self.root)
        before = self.ignore.read_bytes()
        self.assertNotEqual((await self.complete("n")).exit_code, 0)
        self.assertTrue(all(t.exists() for t in trees))
        result = await self.complete()
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.ignore.read_bytes(), before)
        self.assertFalse(self.unity.exists())
        self.assertFalse(self.workers.exists())
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    async def test_completion_does_not_follow_gitignore(self):
        other = self.root / "other"
        self.ignore.rename(other)
        self.ignore.symlink_to(other)
        before = other.read_bytes()
        self.assertEqual((await self.complete()).exit_code, 0)
        self.assertTrue(self.ignore.is_symlink())
        self.assertEqual(other.read_bytes(), before)

    async def test_non_git_cleanup_preserves_files_and_allows_an_empty_directory(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base).resolve()
            unity = root / ".unity"
            unity.mkdir()
            workers = root / ".worktrees"
            workers.mkdir()
            draft = workers / "draft"
            draft.write_text("private")
            self.assertNotEqual((await self.complete(cwd=root)).exit_code, 0)
            self.assertTrue(unity.exists())
            self.assertEqual(draft.read_text(), "private")
            draft.unlink()
            self.assertEqual((await self.complete(cwd=root)).exit_code, 0)
            self.assertFalse(unity.exists())

    async def test_unrelated_directory_and_similar_git_worktree_survive(self):
        owned = worktree.create_worktree("Ada", self.root)
        foreign = self.workers / "other"
        self.git("worktree", "add", "-b", "worktree/other", str(foreign))
        worktree.link_runtime_state(foreign, self.root)
        unrelated = self.workers / "notes"
        unrelated.write_text("preserve this")
        result = await self.complete()
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("Inspect", result.output)
        self.assertFalse(owned.exists())
        self.assertTrue(self.unity.is_dir())
        self.assertEqual(unrelated.read_text(), "preserve this")
        self.assertTrue((foreign / ".git").is_file())
        self.assertIn(str(foreign), self.git("worktree", "list", "--porcelain"))

    async def test_replaced_branch_unmarked_tree_and_locked_tree_survive(self):
        replaced, unmarked, locked = [worktree.create_worktree(n, self.root)
                                      for n in ("replaced", "unmarked", "locked")]
        self.git("switch", "-qc", "foreign", cwd=replaced)
        admin = Path(self.git("rev-parse", "--absolute-git-dir", cwd=unmarked))
        (admin / "unity-worktree.json").unlink()
        self.git("worktree", "lock", str(locked))
        self.assertNotEqual((await self.complete()).exit_code, 0)
        self.assertTrue(all((t / "Data.lean").exists() for t in (replaced, unmarked, locked)))

    async def test_independent_file_versions_and_private_commits_survive(self):
        dirty, hidden, ignored, extra, private = [worktree.create_worktree(n, self.root)
                                                  for n in ("dirty", "hidden", "ignored", "extra", "private")]
        (dirty / "Data.lean").write_text("staged")
        self.git("add", "Data.lean", cwd=dirty)
        (dirty / "Data.lean").write_text("newer")
        self.git("update-index", "--assume-unchanged", "Data.lean", cwd=hidden)
        (hidden / "Data.lean").write_text("hidden")
        (ignored / "note.saved").write_text("ignored")
        (extra / "new").write_text("extra")
        (private / "Data.lean").write_text("private")
        self.git("commit", "-qam", "private", cwd=private)
        head = self.git("rev-parse", "HEAD", cwd=private)
        self.assertNotEqual((await self.complete()).exit_code, 0)
        self.assertEqual((dirty / "Data.lean").read_text(), "newer")
        self.assertEqual(self.git("show", ":Data.lean", cwd=dirty), "staged")
        self.assertEqual((hidden / "Data.lean").read_text(), "hidden")
        self.assertEqual((ignored / "note.saved").read_text(), "ignored")
        self.assertEqual((extra / "new").read_text(), "extra")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=private), head)

    async def test_changed_private_runtime_survives(self):
        tree = optimize_worktree.create_worktree("Ada", self.root)
        config = tree / ".unity/agents.yaml"
        config.write_text("private changes")
        self.assertNotEqual((await self.complete(cwd=tree)).exit_code, 0)
        self.assertNotEqual((await self.complete()).exit_code, 0)
        self.assertEqual(config.read_text(), "private changes")

    async def test_redirected_directories_survive(self):
        foreign = self.root / "foreign"
        foreign.mkdir()
        (foreign / "note").write_text("private")
        self.workers.symlink_to(foreign)
        self.assertNotEqual((await self.complete()).exit_code, 0)
        self.assertTrue(self.workers.is_symlink())
        self.assertTrue(self.unity.is_dir())
        self.workers.unlink()
        self.unity.rename(self.root / "runtime")
        self.unity.symlink_to(foreign)
        self.assertNotEqual((await self.complete()).exit_code, 0)
        self.assertEqual((foreign / "note").read_text(), "private")

    async def test_prove_recovery_files_survive(self):
        saved = self.unity / "prove-workspaces/Ada-backup/private"
        saved.parent.mkdir(parents=True)
        saved.write_text("ignored draft")
        self.assertNotEqual((await self.complete()).exit_code, 0)
        self.assertEqual(saved.read_text(), "ignored draft")

    async def test_unknown_prove_record_survives(self):
        saved = self.unity / "prove-workspaces/notes.json"
        saved.parent.mkdir()
        saved.write_text('{"draft": "keep this"}')
        self.assertNotEqual((await self.complete()).exit_code, 0)
        self.assertEqual(json.loads(saved.read_text()), dict(draft="keep this"))

    async def test_nested_git_registration_and_stale_pointer_survive(self):
        tree = self.unity / "migration/work"
        tree.parent.mkdir()
        self.git("worktree", "add", "--detach", str(tree))
        self.assertNotEqual((await self.complete()).exit_code, 0)
        (tree / ".git").unlink()
        self.assertNotEqual((await self.complete()).exit_code, 0)
        self.assertTrue((tree / "Data.lean").is_file())
        self.assertIn(str(tree), self.git("worktree", "list", "--porcelain"))

    async def test_interrupted_bump_before_active_pointer_survives(self):
        target = self.unity / "bump/bump-local/target"
        target.parent.mkdir(parents=True)
        self.git("worktree", "add", "--detach", str(target))
        (target / "Data.lean").write_text("migration")
        self.assertNotEqual((await self.complete()).exit_code, 0)
        self.assertEqual((target / "Data.lean").read_text(), "migration")
        self.assertIn(str(target), self.git("worktree", "list", "--porcelain"))
