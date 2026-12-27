"""Check early Lean reports and the independent review of a Solve paper."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastmcp import Client

from unity import artifacts, solve
from unity.config import Paths
from unity.forum import solve_server as forum
from unity.solve import solve_state


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paths = Paths.from_unity_dir(Path(directory.name) / ".unity")
        self.paths.forum.mkdir(parents=True)
        self.paths.unity_md.write_text("Is every natural number positive?")
        self.source = self.paths.unity / "source"
        self.source.mkdir()
        self.problem = solve.solve_spec.problem_digest(self.paths)
        self.state = solve_state.initialize(self.paths.forum, self.problem, "a" * 40)
        for module, names in ((forum, ("FORUM_DIR", "PROJECT_ROOT", "PROFILE")),
                              (forum.discussion, ("FORUM_DIR", "PROJECT_ROOT", "ICRL_ENABLED"))):
            for name in names:
                self.addCleanup(setattr, module, name, getattr(module, name))
        env = patch.dict(os.environ, UNITY_AGENT_NAME="", UNITY_FORUM_BRIEF="on")
        env.start()
        self.addCleanup(env.stop)
        forum.configure(self.paths.forum, self.paths.project_root)

    def strategy(self, *, global_task=False):
        self.task = "" if global_task else solve_state.create_informal_task(
            self.paths.forum, "Ada", "lemma", "Test zero", "Check the lower boundary."
        )["task"]["task_id"]
        row = solve_state.register_strategy(self.paths.forum, "Ada", "Check zero", target=self.task)
        self.strategy_id = row["strategy"]["strategy_id"]
        solve_state.claim_strategy(self.paths.forum, self.strategy_id, "Ada")
        return dict(author="Ada", strategy_id=self.strategy_id, claim="Every natural number is positive.",
                    assumptions="Zero is a natural number.", tool="lean_run_code",
                    lean="example : ¬ (0 : Nat) > 0 := by decide\n", outcome="counterexample",
                    evidence="Lean accepted the witness 0.", limits="One boundary case.")

    def paper(self):
        record = artifacts.store_text(self.paths.artifacts, "Zero is a counterexample.\n", kind="paper")
        self.candidate = solve_state.submit_solution_candidate(
            self.paths.forum, "Ada", record["artifact_id"], record["sha256"], "draft.tex"
        )["candidate"]
        self.cid = self.candidate["candidate_id"]
        forum.configure(self.paths.forum, self.paths.project_root, "solution_review")

    async def test_lean_report_records_exact_context_and_does_not_resolve_a_task(self):
        args = self.strategy()
        async with Client(forum.build_server("solving")) as client:
            with patch("subprocess.Popen", side_effect=AssertionError("automatic execution")):
                await client.call_tool("record_claim_check", args)
        current = forum.solve_status()
        report, = current["claim_checks"]
        self.assertEqual(report["problem_sha256"], self.problem)
        self.assertEqual(report["solution_revision"], current["solution"]["revision"])
        self.assertEqual(report["task_id"], self.task)
        self.assertEqual(report["run_id"], current["run_id"])
        data = artifacts.artifact_bytes(self.paths.artifacts, report["artifact_id"])
        self.assertEqual(hashlib.sha256(data).hexdigest(), report["sha256"])
        for key, value in args.items():
            self.assertEqual(json.loads(data)[key], value)
        self.assertEqual(current["informal_tasks"][self.task]["status"], "open")
        self.assertEqual(current["strategies"][self.strategy_id]["status"], "claimed")
        self.assertEqual(current["formal_candidates"], {})
        brief = forum.solve_brief("Bert")
        self.assertIn(report["artifact_id"], brief)
        self.assertIn("counterexample", brief)
        self.assertIn("reported", brief)

    def test_inconclusive_and_positive_checks_cannot_accept_a_paper(self):
        args = self.strategy(global_task=True)
        for outcome in ("inconclusive", "supported"):
            forum.record_claim_check(**dict(args, outcome=outcome))
        self.paper()
        with self.assertRaisesRegex(ValueError, "independent approval"):
            solve_state.accept_solution_candidate(self.paths.forum, self.cid, "Unity")
        with self.assertRaises(ValueError):
            forum.record_claim_check(**args)
        self.assertEqual(len(solve_state.load_state(self.paths.forum)["claim_checks"]), 2)

    def test_claim_check_requires_a_current_problem_strategy_and_task(self):
        args = self.strategy()
        for invalid in ({"author": "Bert"}, {"strategy_id": "unknown"}, {"outcome": "verified"},
                        {"limits": " "}, {"lean": ""}, {"evidence": ""}, {"assumptions": ""}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                forum.record_claim_check(**dict(args, **invalid))
        changed = self.source / "input.md"
        changed.write_text("Use positive integers only.")
        with self.assertRaises(ValueError):
            forum.record_claim_check(**args)
        changed.unlink()
        with solve_state.transaction(self.paths.forum) as state:
            state["informal_tasks"][self.task]["status"] = "superseded"
        with self.assertRaises(ValueError):
            forum.record_claim_check(**args)
        self.assertFalse(forum.solve_status().get("claim_checks"))

    def test_reopened_solution_keeps_previous_reports_out_of_the_current_brief(self):
        args = self.strategy(global_task=True)
        report = forum.record_claim_check(**args)
        self.paper()
        solve_state.review_solution_candidate(self.paths.forum, self.cid, "Bert", "approve", "Valid.")
        solve_state.accept_solution_candidate(self.paths.forum, self.cid, "Unity")
        solve_state.reopen_solution(self.paths.forum, "Unity", "Recheck the domain.")
        forum.configure(self.paths.forum, self.paths.project_root)
        self.assertNotIn(report["artifact_id"], forum.solve_brief("Bert"))
        self.assertIn(report, forum.solve_status()["claim_checks"])
        with self.assertRaises(ValueError):
            forum.record_claim_check(**args)

    async def test_no_review_tool_discloses_peer_decisions_before_the_gate_closes(self):
        self.paper()
        private = "Private assessment from Bert"
        unrelated = artifacts.store_text(self.paths.artifacts, private, kind="other")["artifact_id"]
        forum._mirror("Bert", "Earlier discussion", private)
        forum.review_solution_candidate(self.cid, "Bert", "object", private, evidence=private)
        with patch.dict(os.environ, UNITY_AGENT_NAME="Cyd"):
            async with Client(forum.build_server("solution_review")) as client:
                seen = set()
                for tool, args in (
                    ("solve_brief", {"author": "Cyd"}), ("solve_status", {}), ("solve_metrics", {}),
                    ("artifact_info", {"artifact_id": self.candidate["artifact_id"]}),
                    ("artifact_read", {"artifact_id": self.candidate["artifact_id"]}),
                    ("review_solution_candidate", dict(candidate_id=self.cid, author="Cyd",
                                                       verdict="approve", review="Checked.")),
                ):
                    seen.add(tool)
                    response = str((await client.call_tool(tool, args)).content)
                    for marker in ("Bert", private, "review_issue_created", "solution_candidate_reviewed"):
                        self.assertNotIn(marker, response)
                    if tool in {"solve_status", "solve_brief", "artifact_info"}:
                        self.assertIn(self.candidate["sha256"], response)
                for tool, args in (
                    ("forum_read", {"thread_id": "global"}),
                    ("forum_post", dict(thread_id="global", author="Cyd", content="Hi")),
                    ("ask_question", dict(author="Cyd", body="Is this valid?")),
                    ("answer_question", dict(author="Cyd", question_id="issue", body="Yes")),
                    ("publish_finding", dict(author="Cyd", kind="claim", title="Fact", content="Hi", confidence=70)),
                    ("artifact_info", {"artifact_id": unrelated}), ("artifact_read", {"artifact_id": unrelated}),
                ):
                    seen.add(tool)
                    result = await client.call_tool(tool, args, raise_on_error=False)
                    self.assertTrue(result.is_error, tool)
                    self.assertNotIn(private, str(result.content))
                self.assertEqual({tool.name for tool in await client.list_tools()}, seen)
        candidate = solve_state.load_state(self.paths.forum)["solution_candidates"][self.cid]
        self.assertEqual(len(candidate["reviews"]), 2)
        with self.assertRaisesRegex(ValueError, "objection"):
            solve_state.accept_solution_candidate(self.paths.forum, self.cid, "Unity")
        solve_state.reject_solution_candidate(self.paths.forum, self.cid, "Unity", private)
        self.assertIn(private, json.dumps(forum.solve_status()))
        self.assertIn(private, str(forum.forum_read("global")))
        self.assertIn(private, forum.solve_brief("Ada"))

    async def test_review_continuation_keeps_quorum_and_releases_verdicts_after_acceptance(self):
        self.paper()
        roster = SimpleNamespace(agents=[SimpleNamespace(name=name, strength=i)
                                         for i, name in enumerate(("Cyd", "Bert", "Ada"))])
        calls = []

        async def review(agents, roster, prompt, task, *args, **kwargs):
            name = agents[0].name
            calls.append(name)
            self.assertIn("counterexample", (prompt + task).lower())
            self.assertIn("reconstruct", (prompt + task).lower())
            self.assertIn("counterexample first" if name == "Bert" else "argument first", task)
            self.assertNotIn("Private assessment", kwargs["brief_provider"](name))
            forum.review_solution_candidate(self.cid, name, "approve", f"Private assessment by {name}")
            if name == "Bert":
                (self.paths.unity / "stop-requested").touch()

        with patch.object(solve, "dispatch", side_effect=review), patch.object(solve, "_review_quorum", return_value=2), \
             patch.object(solve._shared_orchestrator, "mark_phase"):
            self.assertFalse(await solve._review_current_solution(roster, self.paths, 1))
            self.assertEqual(calls, ["Bert"])
            self.assertFalse((self.source / "PROOF.tex").exists())
            self.assertNotIn("Private assessment", str(forum._forum.forum_read("global")))
            (self.paths.unity / "stop-requested").unlink()
            self.assertTrue(await solve._review_current_solution(roster, self.paths, 1))
        self.assertEqual(calls, ["Bert", "Cyd"])
        self.assertEqual((self.source / "PROOF.tex").read_text(), "Zero is a counterexample.\n")
        posts = forum.forum_read("global")["posts"]
        self.assertEqual({post["author"] for post in posts}, {"Bert", "Cyd"})
        self.assertEqual(forum.solve_status()["phase"], "chunking")

    async def test_objection_ends_review_and_exposes_repairs_without_repeating_old_posts(self):
        self.paper()
        solve_state.review_solution_candidate(self.paths.forum, self.cid, "Bert", "approve", "Approved.")
        forum._mirror("Bert", f"SOLUTION REVIEW {self.cid}: approve", "Approved.")
        roster = SimpleNamespace(agents=[SimpleNamespace(name=name, strength=i)
                                         for i, name in enumerate(("Dan", "Cyd", "Bert", "Ada"))])

        async def object_to_paper(agents, *args, **kwargs):
            name = agents[0].name
            self.assertEqual(name, "Cyd")
            self.assertNotIn("Approved.", kwargs["brief_provider"](name))
            forum.review_solution_candidate(self.cid, name, "object", "The premise excludes zero.")

        with patch.object(solve, "dispatch", side_effect=object_to_paper) as dispatch, \
             patch.object(solve, "_review_quorum", return_value=2), patch.object(solve._shared_orchestrator, "mark_phase"):
            self.assertFalse(await solve._review_current_solution(roster, self.paths, 2))
        dispatch.assert_awaited_once()
        current = forum.solve_status()
        self.assertEqual(current["phase"], "solving")
        issue, = current["review_issues"].values()
        self.assertEqual(current["informal_tasks"][issue["repair_task"]]["status"], "open")
        self.assertIn("The premise excludes zero.", forum.solve_brief("Ada"))
        self.assertEqual(len(forum.forum_read("global")["posts"]), 2)
        self.assertFalse((self.source / "PROOF.tex").exists())
