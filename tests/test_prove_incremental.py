"""Check Prove worker preservation with local repositories and simulated worker calls."""

import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unity import blueprint, worktree
from unity.forum import server
from unity.prove import prove_runtime as runtime, prove_state as store


class PreservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", "/dev/null")
        self.unity = self.root / ".unity"
        self.forum = self.unity / "forum"
        self.forum.mkdir(parents=True)
        for name in ("A", "B", "C", "Helper"):
            (self.root / (name + ".lean")).write_text("theorem " + name + " : True := by sorry\n")
        self.git("add", "*.lean")
        self.git("commit", "-qm", "before")
        self.before = self.git("rev-parse", "HEAD")
        self.chunks = [
            dict(id="A", lean_file="A.lean", dependency_files=["A.lean"], dependencies=[]),
            dict(id="B", lean_file="B.lean", dependency_files=["B.lean", "Helper.lean"], dependencies=[]),
            dict(id="C", lean_file="C.lean", dependency_files=["A.lean", "C.lean"], dependencies=["A"]),
        ]
        self.dag = self.unity / "dag.json"
        self.dag.write_text(json.dumps(dict(chunks=self.chunks, dependency_base=self.before)))

    def git(self, *args, tree=None):
        return subprocess.check_output(["git", *args], cwd=tree or self.root, text=True).strip()

    def merge(self, *files):
        for file in files:
            (self.root / file).write_text("theorem solved : True := trivial\n")
        self.git("add", *files)
        self.git("commit", "-qm", "merge")
        return self.git("rev-parse", "HEAD")

    def private(self):
        return runtime._prove_worktree(self.root, self.unity, "worker", fresh=True)

    def test_automatic_sync_saves_every_version_and_excludes_shared_state(self):
        tree = self.private()
        worktree.ensure_git_excludes(tree, (".lake/",))
        path = tree / "A.lean"
        path.write_text("committed")
        self.git("commit", "-qam", "private", tree=tree)
        path.write_text("staged")
        self.git("add", "A.lean", tree=tree)
        path.write_text("unstaged")
        (tree / "draft.lean").write_text("new work")
        (tree / ".gitignore").write_text("ignored\n")
        (tree / "ignored").write_text("private")
        (tree / ".lake").mkdir(exist_ok=True)
        (tree / ".lake/cache").write_text("cache")
        after = self.merge("A.lean")
        record = worktree.sync_prove_worker(self.root, "worker")
        ref = record["recovery_ref"]
        self.assertEqual(self.git("show", ref + "^1:A.lean"), "committed")
        self.assertEqual(self.git("show", ref + "^2:A.lean"), "staged")
        self.assertEqual(self.git("show", ref + ":A.lean"), "unstaged")
        saved = self.unity / record["recovery_files"]
        self.assertEqual((saved / "draft.lean").read_text(), "new work")
        self.assertEqual((saved / "ignored").read_text(), "private")
        self.assertEqual((tree / ".lake/cache").read_text(), "cache")
        self.assertEqual((tree / ".unity").resolve(), self.unity)
        self.assertEqual(self.git("status", "--porcelain", tree=tree), "")
        self.assertEqual(self.git("rev-parse", "HEAD", tree=tree), after)

    def test_failure_to_save_never_discards_work(self):
        tree = self.private()
        path = tree / "A.lean"
        path.write_text("dirty")
        original = worktree._git

        def fail(root, *args, **kwargs):
            if "update-ref" in args:
                raise RuntimeError("write failed")
            return original(root, *args, **kwargs)

        self.merge("A.lean")
        with patch.object(worktree, "_git", side_effect=fail), self.assertRaisesRegex(RuntimeError, "write failed"):
            worktree.sync_prove_worker(self.root, "worker")
        self.assertEqual(path.read_text(), "dirty")
        self.assertEqual(self.git("rev-parse", "HEAD", tree=tree), self.before)

    def test_hidden_edit_and_unrelated_worktree_stop_synchronization(self):
        tree = self.private()
        self.merge("B.lean")
        self.git("update-index", "--assume-unchanged", "A.lean", tree=tree)
        (tree / "A.lean").write_text("hidden")
        with self.assertRaises(ValueError):
            worktree.sync_prove_worker(self.root, "worker")
        self.git("switch", "-qc", "unrelated", tree=tree)
        with self.assertRaises((RuntimeError, ValueError)):
            worktree.sync_prove_worker(self.root, "worker")
        self.assertEqual((tree / "A.lean").read_text(), "hidden")
        self.assertEqual(self.git("rev-parse", "HEAD", tree=tree), self.before)

    def test_archive_preserves_existing_files_and_refuses_redirected_parents(self):
        tree = self.private()
        self.merge("A.lean")
        (tree / "src").mkdir()
        private = tree / "src/draft"
        private.write_text("private")
        archive = self.unity / "prove-workspaces/archive"
        archive.mkdir(parents=True, exist_ok=True)
        external = self.unity / "external"
        external.mkdir()
        (archive / "src").symlink_to(external)
        with patch.object(worktree.tempfile, "mkdtemp", return_value=str(archive)):
            with self.assertRaises(ValueError):
                worktree.sync_prove_worker(self.root, "worker")
            self.assertFalse((external / "draft").exists())
            (archive / "src").unlink()
            (archive / "src").mkdir()
            existing = archive / "src/draft"
            existing.write_text("saved")
            with self.assertRaises(ValueError):
                worktree.sync_prove_worker(self.root, "worker")
        self.assertEqual(existing.read_text(), "saved")
        self.assertEqual(private.read_text(), "private")
        self.assertEqual(self.git("rev-parse", "HEAD", tree=tree), self.before)

    def test_missing_optional_scope_does_not_stop_verification(self):
        with patch.object(blueprint, "_project_lean_files", side_effect=OSError):
            self.assertEqual(blueprint._dependency_files(self.root, {}), {})

    def lean_project(self):
        lean = Path.home() / ".elan/toolchains/leanprover--lean4---v4.28.0/bin"
        if not (lean / "lake").is_file():
            self.skipTest("requires installed Lean 4.28.0")
        (self.root / "lean-toolchain").write_text("leanprover/lean4:v4.28.0\n")
        (self.root / "lakefile.toml").write_text('name = "DependencyTest"\n' + "".join(
            f'[[lean_lib]]\nname = "{name}"\n' for name in ("A","B","C","Helper")))
        (self.root / "Helper.lean").write_text("import A\n")
        (self.root / "C.lean").write_text("import Helper\ntheorem C : True := by sorry\n")
        self.enterContext(patch.dict(os.environ, {"PATH": str(lean)+os.pathsep+os.environ["PATH"]}))
        return blueprint.build_prove_dag(self.root, self.unity)

    def test_imports_are_transitive_and_separate_from_type_dependencies(self):
        dag = self.lean_project()
        chunks = {item["id"]: item for item in dag["chunks"]}
        self.assertEqual(chunks["B"]["dependency_files"], ["B.lean"])
        self.assertEqual(chunks["C"]["dependency_files"], ["A.lean", "C.lean", "Helper.lean"])

    def test_import_change_survives_recovery_and_invalidates_next_consumer(self):
        self.lean_project()
        self.git("add", "-f", "lean-toolchain", "lakefile.toml", "lake-manifest.json", "C.lean", "Helper.lean")
        self.git("commit", "-qm", "initial imports")
        before = self.git("rev-parse", "HEAD")
        blueprint.build_prove_dag(self.root, self.unity)
        store.initialize_from_dag(self.forum, self.dag, before)
        candidates = {}
        for name, imports in (("A", "import B\n"), ("B", "")):
            tree = runtime._prove_worktree(self.root, self.unity, name, fresh=True)
            strategy = store.register_strategy(self.forum, name, "direct", name)["strategy"]["strategy_id"]
            store.claim_strategy(self.forum, strategy, name, before)
            (tree / (name + ".lean")).write_text(imports + f"theorem {name} : True := trivial\n")
            self.git("commit", "-qam", name, tree=tree)
            candidates[name] = strategy, name, self.git("rev-parse", "HEAD", tree=tree)
        def submit(name):
            return store.emit_candidate(self.forum, *candidates[name])["candidate"]["candidate_id"]

        with patch.object(store, "finish_merge", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            store.integrate(self.root, self.forum, submit("A"), "Unity")
        first = self.git("rev-parse", "HEAD")
        self.assertNotEqual(first, before)

        def reject_change(field, value, decl=None):
            with store.transaction(self.forum) as state:
                row = state["declarations"][decl] if decl else state
                saved, row[field] = row[field], value
            with self.assertRaises(ValueError):
                store.recover_integration(self.root, self.forum)
            with store.transaction(self.forum) as state:
                row = state["declarations"][decl] if decl else state
                row[field] = saved

        reject_change("dependency_files", ["A.lean", "B.lean"], "A")
        publish = store.finish_merge

        def stop_after_publication(*args, **kwargs):
            publish(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(store, "finish_merge", stop_after_publication), self.assertRaises(KeyboardInterrupt):
            store.recover_integration(self.root, self.forum)
        reject_change("dependency_files", ["A.lean"], "A")
        reject_change("dependency_files", ["C.lean"], "C")
        reject_change("dependency_base", before)
        reject_change("statement", "changed", "A")
        store.recover_integration(self.root, self.forum)
        state = store.initialize_from_dag(self.forum, self.dag, first)
        self.assertEqual(sum(event["kind"] == "candidate_merged" for event in state["events"]), 1)
        self.assertEqual(state["dependency_base"], first)
        self.assertIn("B.lean", state["declarations"]["A"]["dependency_files"])
        self.assertIn("B.lean", state["declarations"]["C"]["dependency_files"])
        self.assertTrue(runtime._independent_worker(
            tree, "B", "B", state, lambda base: runtime._affected_declarations(self.root, state, "A", base)))
        result, merge = store.integrate(self.root, self.forum, submit("B"), "Unity")
        self.assertEqual(result["status"], "merged", merge)
        self.assertEqual(merge["verification"]["base_main_commit"], first)
        state = store.load_state(self.forum)
        self.assertEqual(state["dependency_base"], self.git("rev-parse", "HEAD"))
        self.assertIn("B.lean", state["declarations"]["A"]["dependency_files"])
        self.assertEqual(state["declarations"]["B"]["dependency_files"], ["B.lean"])
        self.assertIn("C", runtime._affected_declarations(self.root, state, "B", first))

    def test_earlier_solved_rows_do_not_inherit_new_revision_scope(self):
        store.initialize_from_dag(self.forum, self.dag, self.before)
        with store.transaction(self.forum) as state:
            state["declarations"]["A"]["status"] = "solved"
        after = self.merge("A.lean")
        self.dag.write_text(json.dumps(dict(chunks=self.chunks[1:], dependency_base=after)))
        state = store.initialize_from_dag(self.forum, self.dag, after)
        self.assertNotIn("dependency_files", state["declarations"]["A"])

    def test_worker_reassignment_checks_all_changes_since_its_own_base(self):
        tree = self.private()
        state = store.initialize_from_dag(self.forum, self.dag, self.before)
        first = self.merge("A.lean")
        state.update(main_sha=first, dependency_base=first)

        def affected(base):
            return runtime._affected_declarations(self.root, state, merged, base)

        merged = "A"
        self.assertTrue(runtime._independent_worker(tree, "worker", "B", state, affected))
        second = self.merge("B.lean")
        state.update(main_sha=second, dependency_base=second)
        merged = "B"
        self.assertNotIn("C", affected(first))
        self.assertFalse(runtime._independent_worker(tree, "worker", "C", state, affected))
        worktree.sync_prove_worker(self.root, "worker")
        self.assertTrue(runtime._independent_worker(tree, "worker", "C", state, affected))
        (tree / "New.lean").write_text("import B\n")
        self.assertFalse(runtime._independent_worker(tree, "worker", "C", state, affected))
        (tree / "New.lean").unlink()
        (tree / "C.lean").write_text("import B\ntheorem C : True := trivial\n")
        self.assertFalse(runtime._independent_worker(tree, "worker", "C", state, affected))

    def test_dependency_scope_uses_both_paths_and_indirect_consumers(self):
        self.chunks[2].update(dependencies=["B"], dependency_files=["C.lean"])
        self.dag.write_text(json.dumps(dict(chunks=self.chunks, dependency_base=self.before)))
        state = store.initialize_from_dag(self.forum, self.dag, self.before)
        state["main_sha"] = self.merge("Helper.lean")
        self.assertEqual(runtime._affected_declarations(self.root, state, "A"), {"A","B","C"})

    def test_uncertain_changes_refresh_all_workers(self):
        state = store.initialize_from_dag(self.forum, self.dag, self.before)
        state["main_sha"] = self.merge("A.lean")
        self.assertEqual(runtime._affected_declarations(self.root, state, "A"), {"A","C"})
        no_imports = state["declarations"]["B"].pop("dependency_files")
        self.assertIn("B", runtime._affected_declarations(self.root, state, "A"))
        state["declarations"]["B"]["dependency_files"] = no_imports
        state["main_sha"] = self.merge("lean-toolchain")
        self.assertIn("B", runtime._affected_declarations(self.root, state, "A"))

    async def test_live_merge_keeps_independent_claim_and_refreshes_consumer(self):
        paths = SimpleNamespace(project_root=self.root, unity=self.unity, forum=self.forum)
        agents = [SimpleNamespace(name=name, backend="claude_code") for name in "ABC"]
        roster = SimpleNamespace(agents=agents, primary=agents[0])
        for field in ("PROJECT_ROOT", "FORUM_DIR"):
            self.enterContext(patch.object(server, field))
        calls = []
        claimed = asyncio.Event()
        ready = asyncio.Event()
        kept = asyncio.Event()

        async def worker(agent, system, prompt, cwd, mcp, **kwargs):
            calls.append(agent.name)
            if agent.name == "B" and calls.count("B") == 1:
                strategy = store.register_strategy(self.forum, "B", "independent", "B")["strategy"]
                store.claim_strategy(self.forum, strategy["strategy_id"], "B", self.before)
                (cwd / "B.lean").write_text("independent work")
                claimed.set()
                await ready.wait()
                kept.set()
            elif agent.name == "A" and calls.count("A") == 1:
                await claimed.wait()
                after = self.merge("A.lean")
                with store.transaction(self.forum) as state:
                    state["main_sha"] = after
                    state["declarations"]["A"]["status"] = "solved"
                    store._event(state, "candidate_merged", decl="A", main_sha=after, candidate_id="c")
            elif agent.name == "C" and calls.count("C") == 1:
                (cwd / "C.lean").write_text("dependent work")
                await asyncio.Event().wait()
            elif agent.name == "C":
                ready.set()

        with ExitStack() as stack:
            for name in ("_preamble", "_workspace_brief", "_target_context", "load_prompt"):
                stack.enter_context(patch.object(runtime, name, return_value=""))
            stack.enter_context(patch.object(runtime.library, "library_context", return_value=""))
            stack.enter_context(patch.object(runtime.library, "library_subagents", return_value=[]))
            stack.enter_context(patch.object(runtime, "spawn", side_effect=worker))
            state = await asyncio.wait_for(runtime.run_prove_runtime(roster, paths, {}, "", reset_state=True), 10)
        self.assertTrue(kept.is_set())
        self.assertEqual(calls.count("B"), 1)
        self.assertEqual(calls.count("C"), 2)
        tree = worktree.agent_worktree(self.root, "B")
        self.assertEqual((tree / "B.lean").read_text(), "independent work")
        self.assertEqual(self.git("rev-parse", "HEAD", tree=tree), self.before)
        self.assertFalse(worktree.worktree_matches_main(self.root, "B"))
        self.assertEqual([event["author"] for event in state["events"] if event["kind"] == "worker_preserved"], ["B"])
        self.assertFalse(any(event.get("author") == "B" and event["kind"] == "worktree_synced"
                             for event in state["events"]))
