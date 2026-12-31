"""Compare prepared D and E with the same local workers and proof targets."""

import asyncio
import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

import test_stage13_conditions as discussion
from unity import cli, config, orchestrator, prove
from unity.core import trial
from unity.forum import server
from unity.prove import prove_runtime as runtime, prove_state as store


class PreservationComparison(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = discussion.DiscussionTests()
        self.fixture.enterContext = self.enterContext
        self.fixture.setUp()

    def test_proof_review_retro_and_tool_instructions_are_equal(self):
        self.fixture.project()
        prompts = self.fixture.prompts
        self.assertEqual(prompts("D"), prompts("E"))
        self.assertNotIn("endorse_candidate", prompts("E")[3])
        self.assertIn("publish_finding", prompts("E")[3])
        self.assertEqual(prompts("E", False), prompts(None))
        self.assertIn("endorse_candidate", prompts("E", False)[3])

    async def test_tool_schemas_briefs_and_agent_checks_match_in_all_phases(self):
        case = self.fixture.project()
        server.forum_question(author="x", body="check this argument", to="y", chunk="A")
        observations = {}
        for condition in ("D", "E"):
            with patch.object(trial, "condition", return_value=condition):
                store.initialize_from_dag(case.paths.forum, case.repo.dag, case.repo.before, reset=True)
                native, env = prove._trial_config(orchestrator.build_mcp(case.paths, forum_icrl=False), "y", None)
                self.assertEqual(native["unity-forum"]["env"], env)
                brief = runtime._workspace_brief(case.paths, "y")
                self.assertIn("check this argument", brief)
                self.assertNotIn("Proof goals", brief)
            with patch.dict(os.environ, env), patch.object(trial, "planned", return_value=False):
                for phase in ("proving", "critic", "retrospective"):
                    case.phase(phase)
                    async with Client(server.prove_server()) as client:
                        tools = {t.name: (t.description, t.input_schema) for t in await client.list_tools()}
                        self.assertIn("publish_finding", tools)
                        self.assertNotIn("endorse_candidate", tools)
                        with self.assertRaises(ToolError):
                            await client.call_tool("register_strategy", {"description": "foreign", "author": "x"})
                        observations[condition, phase] = (tools, brief)
                async with Client({"mcpServers": {"unity-forum": native["unity-forum"]}}) as client:
                    self.assertEqual({t.name for t in await client.list_tools()}, tools.keys())
                with patch.object(config, "load_paths", return_value=case.paths), redirect_stdout(io.StringIO()):
                    await cli.mcp.callback("forum", "forum_brief", '{"author":"y"}', None)
                    with self.assertRaises(ToolError):
                        await cli.mcp.callback("forum", "forum_stats", "{}", None)
                other = "E" if condition == "D" else "D"
                with patch.dict(os.environ, UNITY_PROVE_CONDITION=other + ":planned"), self.assertRaises(ValueError):
                    server.prove_server()
                with patch.dict(os.environ, UNITY_PROVE_CONDITION=condition):
                    self.assertIs(server.prove_server(), server.mcp)
        for phase in ("proving", "critic", "retrospective"):
            self.assertEqual(observations["D", phase], observations["E", phase])

    async def run_team(self, condition):
        """Merge A while the worker on B has a private edit."""
        case = self.fixture.project()
        agents = [SimpleNamespace(name=n, model="test", backend="claude_code", is_primary=n == "x") for n in "xyzw"]
        roster = SimpleNamespace(agents=agents, primary=agents[0])
        first = {}
        ready, restarted = asyncio.Event(), asyncio.Event()

        async def worker(agent, system, task, cwd, mcp, **kwargs):
            name = agent.name
            if name in first:
                restarted.set()
                return
            first[name] = system, task.replace(str(case.repo.root), "ROOT").replace(case.repo.before, "BASE")
            if name == "y":
                (cwd / "B.lean").write_text("private y")
            if len(first) == 4:
                ready.set()
            if name != "x":
                await restarted.wait()
                return
            await ready.wait()
            after = case.repo.merge("A.lean")
            with store.transaction(case.paths.forum) as state:
                state["main_sha"] = after
                state["declarations"]["A"]["status"] = "solved"
                store._event(state, "candidate_merged", decl="A", main_sha=after, candidate_id="c")

        run = SimpleNamespace(command="prove", timings={}, path=case.paths.unity / "trial.jsonl",
                              header={"trial": {"condition": condition, "plan_sha256": "a" * 64}})
        with patch.object(trial, "_current", return_value=run), patch.object(runtime, "spawn", new=worker):
            result = await asyncio.wait_for(runtime.run_prove_runtime(
                roster, case.paths, orchestrator.build_mcp(case.paths, forum_icrl=False),
                prove.load_prompt("prove/PROVING"), reset_state=True), 30)
        refreshed = {e["author"]: e.get("recovery_ref") for e in result["events"] if e["kind"] == "worker_refreshed"}
        kept = {e["author"] for e in result["events"] if e["kind"] == "worker_preserved"}
        self.assertEqual(kept, {"y"} if condition == "E" else set())
        self.assertEqual(set(refreshed), set("xyzw") - kept)
        if kept:
            self.assertEqual((case.repo.root / ".worktrees/y/B.lean").read_text(), "private y")
        else:
            self.assertEqual(case.repo.git("show", refreshed["y"] + ":B.lean"), "private y")
        return first

    async def test_only_preservation_changes_after_the_same_assignment(self):
        self.assertEqual(await self.run_team("D"), await self.run_team("E"))
