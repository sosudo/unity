"""Compare prepared Prove conditions C and D with local workers and Forum tools."""

import asyncio
import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

import test_prove_conditions as fixtures
from unity import cli, config, orchestrator, prove
from unity.core import trial
from unity.forum import server
from unity.prove import prove_runtime as runtime, prove_state as store


class DiscussionTests(unittest.IsolatedAsyncioTestCase):
    def project(self):
        """Use an independent local project for each condition."""
        fixture = fixtures.Conditions()
        fixture.enterContext = self.enterContext
        fixture.setUp()
        return fixture

    def setUp(self):
        self.enterContext(patch.object(trial, "planned", return_value=True, create=True))

    def prompts(self, condition, prepared=True):
        with patch.object(trial, "condition", return_value=condition), patch.object(
                trial, "planned", return_value=prepared):
            return [prove.load_prompt(name) for name in (
                "prove/PROVING", "prove/CRITIC", "prove/RETROSPECTIVE", "PROVE_TOOLS")]

    def test_proof_instructions_and_reviews_match(self):
        self.project()
        control, discussion = self.prompts("C"), self.prompts("D")
        self.assertEqual(control[:3], discussion[:3])
        self.assertEqual(control[3], discussion[3].split("\n## Discussion\n")[0])
        for word in ("assist_strategy", "sync_to_main", "emit_candidate", "artifact_snapshot_file"):
            self.assertIn(word, control[3])
        for word in ("forum_question", "publish_finding", "ledger_get"):
            self.assertNotIn(word, control[3])
            self.assertIn(word, discussion[3])
        for word in ("unity capture -- lake build", "supersedes", "Do not change or weaken"):
            self.assertIn(word, control[0])

    def test_unrelated_and_legacy_conditions_keep_their_prompts(self):
        self.project()
        for label in ("A", "B", "E", None):
            self.assertEqual(self.prompts(label), self.prompts(label, False))
        self.assertNotIn("publish_finding", self.prompts("C", False)[3])
        self.assertIn("endorse_candidate", self.prompts("D", False)[3])

    async def run_team(self, condition):
        """Compare the assignments. Check saved work after a simulated merge."""
        case = self.project()
        agents = [SimpleNamespace(name=name, model="test", backend="claude_code", is_primary=name == "x")
                  for name in "xyzw"]
        roster = SimpleNamespace(agents=agents, primary=agents[0])
        calls = {agent.name: [] for agent in agents}
        ready = asyncio.Event()

        async def worker(agent, system, task, cwd, mcp, **kwargs):
            name = agent.name
            calls[name].append((system, task))
            if len(calls[name]) != 1:
                return
            (cwd / "B.lean").write_text("private " + name)
            if all(calls.values()):
                ready.set()
            if name != "x":
                await asyncio.Event().wait()
            await ready.wait()
            after = case.repo.merge("A.lean")
            with store.transaction(case.paths.forum) as state:
                state["main_sha"] = after
                state["declarations"]["A"]["status"] = "solved"
                store._event(state, "candidate_merged", decl="A", main_sha=after, candidate_id="c")

        run = SimpleNamespace(timings={}, command="prove", header={"trial": {"condition": condition,
                              "plan_sha256": "a" * 64}}, path=case.paths.unity / "trial.jsonl")
        with patch.object(trial, "_current", return_value=run), patch.object(runtime, "spawn", new=worker):
            result = await asyncio.wait_for(runtime.run_prove_runtime(
                roster, case.paths, orchestrator.build_mcp(case.paths, forum_icrl=False),
                prove.load_prompt("prove/PROVING"), reset_state=True), 25)
        refreshed = {event["author"]: event["recovery_ref"] for event in result["events"]
                     if event["kind"] == "worker_refreshed"}
        self.assertEqual(set(refreshed), set(calls))
        normal = {}
        for name, turns in calls.items():
            self.assertEqual(len(turns), 2)
            self.assertEqual(case.repo.git("show", refreshed[name] + ":B.lean"), "private " + name)
            self.assertIn(refreshed[name], turns[1][1])
            system, task = turns[0]
            self.assertIn("synchronizes all workers", task)
            self.assertEqual("Discussion is on" in system, condition == "D")
            self.assertEqual("publish_finding" in system, condition == "D")
            # Remove the two discussion sections and local Git identities.
            proof, marker, servers = system.partition("\n\nEnabled MCP servers")
            self.assertTrue(marker)
            common = proof.split("\n## Discussion\n")[0].split("\n", 2)[-1] + marker + servers
            normal[name] = (common, task.replace(str(case.repo.root), "ROOT").replace(case.repo.before, "BASE"))
        return normal

    async def test_assignment_recovery_and_initial_worker_prompts(self):
        self.assertEqual(await self.run_team("C"), await self.run_team("D"))

    async def test_both_worker_interfaces_add_only_discussion(self):
        case = self.project()
        tools = {}
        for label in ("C", "D"):
            with patch.object(trial, "condition", return_value=label):
                store.initialize_from_dag(case.paths.forum, case.repo.dag, case.repo.before, reset=True)
                servers = orchestrator.build_mcp(case.paths, forum_icrl=False)
                native, env = prove._trial_config(servers, "x", None)
                self.assertEqual(native["unity-forum"]["env"], env)
            # Neither interface has the controller's trial context.
            with patch.dict(os.environ, env), patch.object(trial, "planned", return_value=False):
                async with Client(server.prove_server()) as client:
                    tools[label] = {t.name for t in await client.list_tools()}
                    with self.assertRaises(ToolError):
                        await client.call_tool("register_strategy", {"author": "y", "description": "foreign"})
                if label == "D":
                    async with Client({"mcpServers": {"unity-forum": native["unity-forum"]}}) as client:
                        self.assertEqual({t.name for t in await client.list_tools()}, tools[label])
                with patch.object(config, "load_paths", return_value=case.paths), redirect_stdout(io.StringIO()):
                    with self.assertRaises(ToolError):
                        await cli.mcp.callback("forum", "forum_stats", "{}", None)
                    args = '{"author":"x","body":"discussion-only","to":"y","chunk":"A"}'
                    if label == "C":
                        with self.assertRaises(ToolError):
                            await cli.mcp.callback("forum", "forum_question", args, None)
                    else:
                        await cli.mcp.callback("forum", "forum_question", args, None)
            with patch.object(trial, "condition", return_value=label):
                if label == "D":
                    brief = runtime._workspace_brief(case.paths, "y")
                    self.assertIn("discussion-only", brief)
                    self.assertNotIn("Proof goals", brief)
        self.assertTrue({"emit_candidate", "assist_strategy", "sync_from_main", "sync_to_main"} <= tools["C"])
        self.assertFalse(tools["C"] - tools["D"])
        self.assertEqual(tools["D"] - tools["C"], {
            "publish_finding", "supersede_finding", "forum_post", "forum_obstacle", "forum_question",
            "forum_answer", "forum_decision", "ledger_add", "ledger_get", "forum_read", "forum_list"})

    async def test_planned_mode_does_not_persist_after_a_run(self):
        case = self.project()
        with patch.object(trial, "condition", return_value="D"):
            store.initialize_from_dag(case.paths.forum, case.repo.dag, case.repo.before)
            _, planned = prove._trial_config({}, "x", None)
            with patch.object(trial, "planned", return_value=False):
                _, legacy = prove._trial_config({}, "x", None)
        with patch.dict(os.environ, planned):
            self.assertIsNot(server.prove_server(), server.mcp)
        with patch.dict(os.environ, legacy):
            self.assertIs(server.prove_server(), server.mcp)
        with patch.dict(os.environ, {}, clear=True):
            self.assertIs(server.prove_server(), server.mcp)
        with patch.object(trial, "condition", return_value="C"):
            store.initialize_from_dag(case.paths.forum, case.repo.dag, case.repo.before, reset=True)
        with patch.dict(os.environ, planned), self.assertRaises(ValueError):
            server.prove_server()
