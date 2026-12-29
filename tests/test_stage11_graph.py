"""Check the published Create and Verify graph against the project branch."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

from unity import orchestrator as controller
from unity.config import Paths
from unity.forum import server


def graph(*rows):
    return {"chunks": [{"id": key, "dependencies": parents} for key, parents in rows]}


class GraphTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = Paths.from_unity_dir(self.root / ".unity")
        self.paths.forum.mkdir(parents=True)
        self.dag = self.paths.unity / "dag.json"
        self.enterContext(patch.multiple(server, PROJECT_ROOT=self.root, FORUM_DIR=self.paths.forum))
        self.initial = graph(("root", []), ("other", []), ("helper", [{"chunk_id": "root"}]),
                             ("leaf", ["helper", "other"]))

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.root, text=True, stderr=subprocess.PIPE).strip()

    def commit(self, key, *, empty=False, message=None):
        if not empty:
            with (self.root / "Library.lean").open("a") as f:
                f.write(f"-- {key}\n")
            self.git("add", "Library.lean")
        self.git("commit", "--allow-empty", "-qm", message or "UNITY: merge chunk " + key)
        return self.git("rev-parse", "HEAD")

    def publish(self, command="create", *, data=None, fresh=True):
        if not (self.root / ".git").exists():
            self.git("init", "-qb", "main")
            self.commit("root")  # A matching message from an older run.
        (self.paths.unity / "state.json").write_text(json.dumps({
            "command": command, "phase": "formalizing" if command == "create" else "verifying"}))
        self.dag.write_text(json.dumps(self.initial if data is None else data))
        controller.toposort(self.paths)
        controller.start_graph(self.paths, command, fresh=fresh)

    def progress(self, command="create", *, final=False):
        return controller.graph_progress(self.paths, command, require_dependencies=final)

    def test_invalid_graph_cannot_replace_or_add_layers(self):
        for bad in (None, {}, [], graph(), {"chunks": [None]}, {"chunks": [1]},
                    graph(("a", []), ("a", [])), graph(("chunk-a", []), ("a", [])),
                    graph(("a", ["missing"])), graph(("a", [["a"]])), graph(("a", [{"wrong": "x"}])),
                    graph(("a", "b")), graph(("a", ["b", "b"]), ("b", [])),
                    graph(("a", ["a"])), graph(("a", ["b"]), ("b", ["a"]), ("free", [])),
                    graph((1, [])), graph(("   ", [])), graph(("bad/id", []))):
            with self.subTest(graph=bad):
                original = json.dumps(bad)
                self.dag.write_text(original)
                with self.assertRaises(ValueError):
                    controller.toposort(self.paths)
                self.assertEqual(self.dag.read_text(), original)
        self.dag.write_text('{"chunks":[{"id":"a","id":"b"}]}')
        with self.assertRaises(ValueError):
            controller.toposort(self.paths)

    def test_layers_accept_both_dependency_formats(self):
        layers = [["other", "root"], ["helper"], ["leaf"]]
        self.assertEqual(controller.graph_layers(self.initial), layers)
        self.publish()
        self.assertEqual(json.loads(self.dag.read_bytes())["layers"], layers)
        self.assertEqual(self.progress()["ready"], layers[0])

    def test_only_prove_keeps_cyclic_kernel_declarations(self):
        data = graph(("L.«x/y»", ["b"]), ("b", ["L.«x/y»"]))
        data["source"] = "kernel"
        self.dag.write_text(json.dumps(data))
        state = self.paths.unity / "state.json"
        state.write_text('{"command":"prove","phase":"chunking"}')
        controller.toposort(self.paths)
        self.assertEqual(json.loads(self.dag.read_bytes())["layers"], [["L.«x/y»", "b"]])
        state.write_text('{"command":"verify","phase":"semiformalization"}')
        with self.assertRaises(ValueError):
            controller.toposort(self.paths)

    def test_git_cannot_join_lines_to_create_a_receipt(self):
        self.publish()
        self.commit("root", message="UNITY: merge chunk\nroot")
        self.assertEqual(self.progress()["merged"], {})
        receipt = self.commit("root", message="UNITY: merge chunk root\n\nThis is a body.")
        self.assertEqual(self.progress()["merged"], {"root": receipt})

    def test_detached_history_cannot_release_a_prerequisite(self):
        self.publish()
        self.git("switch", "--detach", "-q")
        with self.assertRaisesRegex(ValueError, "branch"):
            self.publish()

    def test_only_current_exact_nonempty_squash_commits_release_consumers(self):
        self.initial["chunks"][0]["status"] = "merged"
        self.publish()
        for key in ("root-extra", "root extra", "Root"):
            self.commit(key)
        self.commit("root", empty=True)
        self.assertEqual(self.progress()["merged"], {})
        self.assertRaisesRegex(ValueError, "prerequisite", self.progress, final=True)
        root = self.commit("root")
        self.assertEqual(self.progress()["ready"], ["helper", "other"])
        helper = self.commit("helper")
        self.assertEqual(self.progress()["blocked"], ["leaf"])
        other = self.commit("other")
        result = self.progress(final=True)
        self.assertEqual(result["merged"], {"root": root, "helper": helper, "other": other})
        self.assertEqual(result["pending"], ["leaf"])
        self.publish(fresh=True)
        self.assertEqual(self.progress()["merged"], {})

    def test_reject_wrong_branch_side_branch_subject_and_changed_history(self):
        self.publish("verify")
        self.git("switch", "-qc", "elsewhere")
        side = self.commit("root")
        with self.assertRaisesRegex(ValueError, "branch"):
            self.progress("verify")
        self.git("switch", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "UNITY: merge chunk root", side)
        self.assertEqual(self.progress("verify")["merged"], {})
        self.publish("verify")
        self.git("reset", "--hard", "HEAD^")
        with self.assertRaisesRegex(ValueError, "history"):
            self.progress("verify")

    def test_out_of_order_merge_cannot_release_dependents(self):
        self.publish()
        self.commit("helper")
        self.commit("root")
        with self.assertRaisesRegex(ValueError, "before its dependencies"):
            self.progress()

    def test_publication_preserves_only_unchanged_prerequisites(self):
        self.publish()
        self.commit("root")
        self.commit("helper")
        other = self.commit("other")
        self.initial["chunks"][0]["summary"] = "Different definition"
        self.publish(fresh=False)
        self.assertEqual(self.progress()["merged"], {"other": other})
        self.assertEqual(self.progress()["ready"], ["root"])
        self.commit("root")
        self.assertEqual(self.progress()["ready"], ["helper"])
        self.commit("helper")
        self.assertEqual(self.progress(final=True)["ready"], ["leaf"])

    def test_a_changed_or_missing_publication_cannot_resume(self):
        self.publish()
        self.dag.write_text(json.dumps(graph(("leaf", []))))
        self.assertRaisesRegex(ValueError, "changed", self.progress)
        self.publish()
        record = self.paths.unity / "create-graph.json"
        saved = json.loads(record.read_bytes())
        saved["base"] = "a" * 40
        record.write_text(json.dumps(saved))
        self.assertRaises(ValueError, self.progress)
        record.unlink()
        self.assertRaises(ValueError, self.progress)

    def test_no_git_history_cannot_supply_a_prerequisite(self):
        self.dag.write_text(json.dumps(graph(("only", []))))
        controller.start_graph(self.paths, "create", fresh=True)
        self.assertEqual(self.progress(final=True)["ready"], ["only"])
        self.dag.write_text(json.dumps(self.initial))
        self.assertRaises(ValueError, controller.start_graph, self.paths, "create", fresh=True)

    async def test_forum_rechecks_claims_and_results_during_the_same_turn(self):
        for command in ("create", "verify"):
            self.publish(command)
            async with Client(server.mcp) as client:
                for tool, extra in (("forum_claim", {}), ("forum_result", {"status": "done", "build_ok": True})):
                    for key in ("helper", "absent"):
                        with self.assertRaisesRegex(ToolError, "blocked"):
                            await client.call_tool(tool, dict(author="Ada", chunk=key, **extra))
                self.commit("root")
                await client.call_tool("forum_claim", dict(author="Ada", chunk="helper"))
                await client.call_tool("forum_result", dict(author="Ada", chunk="helper", status="done", build_ok=True))
                self.assertNotIn("helper", self.progress(command)["merged"])

    async def test_dispatch_lists_only_released_ids_and_stops_on_a_changed_plan(self):
        agent = SimpleNamespace(name="Ada")
        roster = SimpleNamespace(agents=[agent], primary=agent)
        for command, verb in (("create", "Formalize"), ("verify", "Verify")):
            self.publish(command)
            self.commit("root")
            with patch.object(controller.worktree, "create_worktree", return_value=self.root), \
                    patch.object(controller.worktree, "symlink_lake_cache"), \
                    patch.object(controller.worktree, "cleanup_worktree") as cleanup, \
                    patch.object(controller.library, "update_strengths"), \
                    patch.object(controller, "dispatch", new_callable=AsyncMock) as dispatch:
                await controller.run_worktree_phase(roster, self.paths, {}, "test", verb)
                dispatch.assert_awaited_once()
                task = dispatch.await_args.args[3]
                self.assertIn('["helper", "other"]', task)
                self.assertNotIn('"leaf"', task)
                cleanup.assert_called_once()
                self.dag.write_text(json.dumps(graph(("leaf", []))))
                with self.assertRaisesRegex(ValueError, "changed"):
                    await controller.run_worktree_phase(roster, self.paths, {}, "test", verb)
                dispatch.assert_awaited_once()

    def test_other_commands_keep_their_own_claim_rules(self):
        self.publish()
        state = self.paths.unity / "state.json"
        state.write_text('{"command":"create","phase":"chunking"}')
        with self.assertRaisesRegex(ValueError, "work phase"):
            server.forum_claim("root", "Ada")
        state.write_text('{"command":"prove","phase":"proving"}')
        self.assertEqual(server.forum_claim("unrelated", "Ada")["act"], "claim")
