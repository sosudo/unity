"""Test the five Prove conditions with local worktrees and simulated workers."""

import asyncio
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

import test_prove_incremental as project
from unity import artifacts, cli, config, orchestrator, prove
from unity.core import trial
from unity.forum import server
from unity.prove import prove_runtime as runtime, prove_state as store


class Conditions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = project.PreservationTests()
        self.repo.enterContext = self.enterContext
        self.repo.setUp()
        self.paths = config.Paths.from_unity_dir(self.repo.unity)
        self.phase("proving")
        self.enterContext(patch.object(server, "FORUM_DIR", self.paths.forum))
        self.enterContext(patch.object(server, "PROJECT_ROOT", self.repo.root))
        self.enterContext(patch.object(server, "ICRL_ENABLED", False))
        self.enterContext(patch.object(orchestrator, "mark_phase"))
        self.enterContext(patch.object(runtime.library, "library_context", return_value=""))
        self.enterContext(patch.object(runtime.library, "library_subagents", return_value=[]))
        self.enterContext(patch.dict(os.environ, UNITY_FORUM_BRIEF="on"))

    def phase(self, phase):
        (self.paths.unity / "state.json").write_text(json.dumps({"command": "prove", "phase": phase}))

    async def simulate(self, condition):
        """Merge A while a worker has private changes to B. Check each new assignment."""
        self.enterContext(patch.object(trial, "condition", return_value=condition))
        names = "x" if condition == "A" else "xyzw"
        agents = [SimpleNamespace(name=name, model="test", backend="claude_code", is_primary=name == "x")
                  for name in names]
        roster = SimpleNamespace(agents=agents, primary=agents[0])
        servers = orchestrator.build_mcp(self.paths, forum_icrl=False)
        turns = {name: [] for name in names}
        ready, restarted = asyncio.Event(), asyncio.Event()
        server.forum_question(author="other", body="discussion-marker", to="x", chunk="A")

        async def worker(agent, system, task, cwd, mcp, **kwargs):
            name = agent.name
            turns[name].append((system, task, mcp, kwargs["env_overrides"]))
            if len(turns[name]) > 1:
                restarted.set()
                return
            if name in "xy":
                (cwd / "B.lean").write_text("private " + name)
            if all(turns.values()):
                ready.set()
            if name == "x":
                await ready.wait()
                after = self.repo.merge("A.lean")
                with store.transaction(self.paths.forum) as state:
                    state["main_sha"] = after
                    state["declarations"]["A"]["status"] = "solved"
                    store._event(state, "candidate_merged", decl="A", main_sha=after, candidate_id="c")
            else:
                await restarted.wait()

        with patch.object(runtime, "spawn", new=worker):
            result = await asyncio.wait_for(runtime.run_prove_runtime(
                roster, self.paths, servers, prove.load_prompt("prove/PROVING"), reset_state=True
            ), 20)
        self.assertEqual(result["condition"], condition)
        self.assertNotIn("env", servers["unity-forum"])
        quiet = condition in "ABC"
        for name, calls in turns.items():
            system, task, mcp, env = calls[0]
            self.assertIn("emit_candidate", system)
            self.assertIn("unity capture -- lake build", system)
            self.assertEqual("publish_finding" in system, not quiet)
            self.assertEqual("forum_question" in system, not quiet)
            self.assertEqual("discussion-marker" in system, not quiet and name == "x")
            self.assertEqual("synchronizes all workers" in system + task, condition != "E")
            self.assertEqual("assist_strategy" in task + system, condition in "CDE")
            self.assertEqual(env, {"UNITY_PROVE_CONDITION": condition, "UNITY_AGENT_NAME": name})
            self.assertEqual(mcp["unity-forum"]["env"], env)
        self.assertIn("current target declaration is `A`", turns["x"][0][1])
        if condition == "B":
            self.assertTrue(all("current target declaration is `A`" in calls[0][1] for calls in turns.values()))
            self.assertNotIn("active strategies", turns["y"][0][1])
        if condition in "CDE":
            self.assertIn("current target declaration is `B`", turns["y"][0][1])
            self.assertIn("current target declaration is `C`", turns["z"][0][1])
            self.assertIn("current target declaration is `A`", turns["w"][0][1])
        refreshed = {row["author"]: row for row in result["events"] if row["kind"] == "worker_refreshed"}
        kept = {row["author"] for row in result["events"] if row["kind"] == "worker_preserved"}
        self.assertEqual(kept, {"y"} if condition == "E" else set())
        self.assertEqual(set(refreshed), set(names) - kept)
        for name in set("xy") & refreshed.keys():
            ref = refreshed[name]["recovery_ref"]
            self.assertEqual(self.repo.git("show", ref + ":B.lean"), "private " + name)
            self.assertIn(ref, turns[name][1][1])
        if condition == "E":
            for text in turns["y"][0][:2]:
                self.assertIn("continue independent work on your active claim", text.lower())
            self.assertEqual(len(turns["y"]), 1)
            self.assertEqual((self.repo.root / ".worktrees/y/B.lean").read_text(), "private y")

    async def test_a_one_worker_without_discussion(self):
        await self.simulate("A")

    async def test_b_independent_assignments(self):
        await self.simulate("B")

    async def test_b_failed_submission_gives_repair_details_only_to_the_author(self):
        """Submit one attempt. Resume each independent worker after a failed check."""
        self.enterContext(patch.object(trial, "condition", return_value="B"))
        calls = {name: [] for name in "xyzw"}
        ready = asyncio.Event()

        async def worker(agent, system, prompt, cwd, mcp, **kwargs):
            name = agent.name
            calls[name].append(prompt)
            if len(calls[name]) > 1:
                return
            row = store.register_strategy(self.paths.forum, name, "rewrite", "A")["strategy"]
            store.claim_strategy(self.paths.forum, row["strategy_id"], name, self.repo.before)
            if all(calls.values()):
                ready.set()
            if name == "x":
                await ready.wait()
                store.emit_candidate(self.paths.forum, row["strategy_id"], name, self.repo.before)
            await asyncio.Event().wait()

        def reject(candidate_id, author):
            store.begin_merge(self.paths.forum, candidate_id, author)
            store.finish_merge(self.paths.forum, candidate_id, success=False, author=author,
                               error="private build error", verification={"status": "failed", "stage": "build"})

        with patch.object(server, "sync_to_main", side_effect=reject) as check:
            state = await self.repo.run_workers("xyzw", worker)
        check.assert_called_once_with(next(iter(state["candidates"])), "Unity")
        self.assertEqual(state["declarations"]["A"]["status"], "unresolved")
        for name, turns in calls.items():
            self.assertEqual(len(turns), 2)
            self.assertEqual("private build error" in turns[1], name == "x")
            self.assertEqual("supersedes" in turns[1], name == "x")

    async def test_c_shared_assignments_without_discussion(self):
        await self.simulate("C")

    async def test_d_discussion_with_full_synchronization(self):
        await self.simulate("D")

    async def test_e_discussion_with_selective_preservation(self):
        await self.simulate("E")

    def prepare(self, condition):
        self.enterContext(patch.object(trial, "condition", return_value=condition))
        self.enterContext(patch.dict(os.environ, UNITY_AGENT_NAME="y", UNITY_PROVE_CONDITION=condition))
        store.initialize_from_dag(self.paths.forum, self.repo.dag, self.repo.before)
        prior = store.register_strategy(self.paths.forum, "x", "peer method", "A", "same")
        with store.transaction(self.paths.forum) as state:
            state["findings"]["hidden"] = {"decl": "A", "content": "private discussion"}
            state["candidates"]["candidate-x"] = {"author": "x", "decl": "A", "notes": "peer attempt",
                                                   "status": "submitted"}
        return prior["strategy"]["strategy_id"]

    async def test_b_proof_controls_reject_peer_calls_and_hide_peer_work(self):
        peer = self.prepare("B")
        artifact = artifacts.store_text(self.paths.artifacts, "peer output", kind="mcp_output", producer="x")
        async with Client(server.prove_server()) as client:
            tools = {tool.name for tool in await client.list_tools()}
            self.assertTrue({"emit_candidate", "claim_strategy", "sync_from_main", "sync_to_main"} <= tools)
            self.assertFalse({"forum_question", "forum_post", "publish_finding", "assist_strategy",
                              "forum_read", "ledger_get", "forum_answer"} & tools)
            for tool, args in [
                ("forum_brief", {"author": "x"}),
                ("claim_strategy", {"author": "y", "strategy_id": peer}),
                ("mark_strategy_incorrect", {"author": "y", "strategy_id": peer, "reason": "attempt"}),
                ("register_strategy", {"author": "x", "description": "attempt"}),
                ("sync_to_main", {"author": "y", "candidate_id": "candidate-x"}),
                ("artifact_read", {"artifact_id": artifact["artifact_id"]}),
                ("artifact_snapshot_file", {"path": ".unity/forum/prove-state.json"}),
            ]:
                with self.subTest(tool=tool), self.assertRaises(ToolError):
                    await client.call_tool(tool, args)
            for tool, args in [("forum_brief", {"author": "y"}), ("prove_status", {}), ("prove_status", {"decl": "A"})]:
                view = (await client.call_tool(tool, args)).data
                for hidden in ("private discussion", "peer method", "peer attempt", peer):
                    self.assertNotIn(hidden, str(view))
            args = dict(author="y", description="peer method", decl="A", strategy_family="same")
            result = (await client.call_tool("register_strategy", args)).data
            self.assertEqual(result["status"], "registered")
            self.assertEqual((await client.call_tool("register_strategy", args)).data["status"], "duplicate")
            with store.transaction(self.paths.forum) as state:
                state["declarations"]["A"].update(status="candidate_pending", accepted_candidate="candidate-x")
            self.assertEqual((await client.call_tool("register_strategy", args)).data["candidates"], [])
            self.assertNotIn("candidate-x", str((await client.call_tool("prove_status", {})).data))
        self.phase("critic")
        async with Client(server.prove_server()) as client:
            view = (await client.call_tool("prove_status", {})).data
            self.assertIn("candidate-x", view["candidates"])
            self.assertIn(peer, view["strategies"])
            self.assertFalse(view["findings"])

    async def test_native_server_gets_its_own_worker_identity(self):
        peer = self.prepare("B")
        server_config = orchestrator.build_mcp(self.paths, forum_icrl=False)
        native, _ = prove._trial_config(server_config, "y", None)
        with patch.dict(os.environ, UNITY_AGENT_NAME="x"):
            async with Client({"mcpServers": {"unity-forum": native["unity-forum"]}}) as client:
                self.assertNotIn("forum_post", {tool.name for tool in await client.list_tools()})
                self.assertNotIn(peer, (await client.call_tool("forum_brief", {"author": "y"})).data)

    async def test_c_shares_allocation_without_discussion_on_both_interfaces(self):
        peer = self.prepare("C")
        async with Client(server.prove_server()) as client:
            tools = {tool.name for tool in await client.list_tools()}
            self.assertIn("assist_strategy", tools)
            self.assertNotIn("forum_read", tools)
            result = await client.call_tool("register_strategy", dict(
                author="y", description="different", decl="A", strategy_family="same"))
            self.assertEqual(result.data["status"], "duplicate")
        with patch.object(config, "load_paths", return_value=self.paths), redirect_stdout(io.StringIO()) as output:
            await cli.mcp.callback("unity-forum", "forum_brief", '{"author":"y"}', None)
            self.assertIn(peer, output.getvalue())
            self.assertNotIn("private discussion", output.getvalue())
            with self.assertRaises(ToolError):
                await cli.mcp.callback("forum", "forum_post", '{"thread_id":"foo","author":"y","content":"x"}', None)

    def test_ordinary_run_keeps_the_original_tools_and_settings(self):
        store.initialize_from_dag(self.paths.forum, self.repo.dag, self.repo.before)
        self.assertNotIn("condition", store.load_state(self.paths.forum))
        self.assertIs(server.prove_server(), server.mcp)
        self.assertIn("publish_finding", prove.load_prompt("prove/PROVING"))
        mcp = orchestrator.build_mcp(self.paths, forum_icrl=False)
        self.assertEqual(prove._trial_config(mcp, "x", None), (mcp, None))

    def test_condition_mismatch_does_not_restore_the_discussion_tools(self):
        self.prepare("B")
        with patch.dict(os.environ, UNITY_PROVE_CONDITION="D"), self.assertRaises(ValueError):
            server.prove_server()
        with patch.object(trial, "condition", return_value="D"), self.assertRaises(ValueError):
            store.initialize_from_dag(self.paths.forum, self.repo.dag, self.repo.before)
