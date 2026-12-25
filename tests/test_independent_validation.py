"""Check identity collection and the separation of controller and checker decisions."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from unity import artifacts, measure
from unity.config import Paths
from unity.core import representation, workflow
from unity.core.validation import snapshot, validate
from unity.orchestrator import mark_done, review_identity


def save(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))


def checker(code=""):
    """Use a separate Python process to exercise the checker protocol."""
    return [sys.executable, "-c", """
import sys, hashlib, json
data = sys.stdin.buffer.read()
reply = dict(status="pass", scope="example declaration", request_sha256=hashlib.sha256(data).hexdigest())
""" + code + "\nprint(json.dumps(reply))"]


class ValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.unity = self.root / ".unity"
        (self.unity / "source").mkdir(parents=True)
        (self.unity / "UNITY.md").write_text("private-goal")
        (self.unity / "source/SPEC.md").write_text("private-source")
        (self.unity / ".env").write_text("private-key")
        (self.root / "Target.lean").write_text("theorem target : True := by trivial\n")
        (self.root / "lean-toolchain").write_text("leanprover/lean4:v4.28.0\n")
        (self.root / ".gitignore").write_text("Ignored.lean\n.unity/\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
        self.initial = snapshot(self.root, "prove")
        self.revision = self.initial["revision"]

    def git(self, *args):
        subprocess.check_call(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                               *args], cwd=self.root)

    def mark(self, command, phase="done"):
        if phase == "done":
            mark_done(Paths.from_unity_dir(self.unity), command)
        else:
            save(self.unity / "state.json", {"command": command, "phase": phase})

    def request(self):
        self.mark("prove")
        save(self.unity / "critic.json", {"approved": True, "verdict": "proven", "reopen": []})
        save(self.unity / "forum/prove-state.json", {"main_sha": self.revision,
             "declarations": {"target": {"status": "solved", "statement": "private-proof"}}})
        return {"command": "prove", "run_id": "run", "invocation_id": "invocation", "initial": self.initial,
                "final": snapshot(self.root, "prove"), "selection": {"targets": "target"}, "outcome": "completed"}

    def test_working_files_and_inputs_are_bound_without_disclosing_content(self):
        for relative, key in (("Target.lean", "files"), ("Ignored.lean", "files"), ("New.lean", "files"),
                              ("lakefile.lean", "files"), ("lakefile.toml", "files"), ("lake-manifest.json", "files"),
                              ("lean-toolchain", "toolchain"), (".unity/source/SPEC.md", "source"),
                              (".unity/UNITY.md", "goal")):
            with self.subTest(path=relative):
                before = snapshot(self.root, "prove")
                (self.root / relative).write_text("private-change")
                after = snapshot(self.root, "prove")
                self.assertNotEqual(before[key + "_sha256"], after[key + "_sha256"])
                self.assertEqual(before["revision"], after["revision"])
                self.assertNotIn("private-", json.dumps(after))
        old = snapshot(self.root, "optimize")
        save(self.unity / "metrics/check.json", {"key": "private-metric"})
        self.assertNotEqual(snapshot(self.root, "optimize"), old)

    def test_reviewed_commands_bind_their_own_receipt(self):
        save(self.unity / "dag.json", {"chunks": [{"id": "target"}]})
        save(self.unity / "finalized.json", {"finalized": True})
        save(self.unity / "verify-input.json", {"inputs": {}})
        for cmd, verdict in (("create", "created"), ("verify", "verified")):
            with self.subTest(cmd=cmd):
                with measure.record(cmd, self.root, {}):
                    self.mark(cmd)
                    critic = {"approved": True, "verdict": verdict}
                    save(self.unity / "critic.json", critic)
                    digest = review_identity(Paths.from_unity_dir(self.unity), cmd, critic)
                    save(self.unity / f"{cmd}-approval.json", {"identity": digest})
                self.assertTrue(snapshot(self.root, cmd)["result"]["approved"])
                evidence = self.current(cmd)
                self.assertIsNone(evidence["mechanical_sha256"])
                save(self.unity / f"{cmd}-approval.json", {"identity": "old"})
                self.assertFalse(snapshot(self.root, cmd)["result"]["approved"])
                self.assertEqual(measure.report(self.root, cmd)["evidence_status"], "stale")

    def current(self, cmd):
        report = measure.report(self.root, cmd)
        self.assertEqual(report["evidence_status"], "current")
        record = report["evidence"]
        self.assertEqual(record["measurements"], {k: report[k] for k in ("run_id", "invocation_id")})
        self.assertEqual(record["decision"], report["final"]["result"])
        self.assertEqual(record["outcome"], "completed")
        self.assertEqual(record["original_revision"], self.revision)
        self.assertEqual(record["candidate_revision"], report["final"]["revision"])
        self.assertNotIn("private-", json.dumps(record))
        for key in ("requirement", "dependencies", "review", "toolchain", "implementation",
                    "original_inputs", "candidate_inputs", "candidates"):
            self.assertRegex(record[key + "_sha256"], "^[0-9a-f]{64}$")
        return record

    def test_prove_evidence_keeps_original_inputs_across_continuation(self):
        with measure.record("prove", self.root, {"targets": "target"}):
            self.request()
        first = self.current("prove")
        with measure.record("prove", self.root, {"continue_": True}):
            (self.root / "lake-manifest.json").write_text("{}")
            self.git("add", ".")
            self.git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "candidate")
            record = artifacts.store_text(self.unity / "artifacts", "private-result", kind="verification", producer="Unity")
            path = self.unity / "forum/prove-state.json"
            state = json.loads(path.read_bytes())
            state.update(main_sha=snapshot(self.root, "prove")["revision"], candidates={
                "one": dict(status="merged", verification={"artifact_id": record["artifact_id"]})})
            save(path, state)
        result = self.current("prove")
        self.assertEqual(first["requirement_sha256"], result["requirement_sha256"])
        self.assertEqual(first["original_inputs_sha256"], result["original_inputs_sha256"])
        self.assertNotEqual(first["candidate_revision"], result["candidate_revision"])
        self.assertNotEqual(first["candidates_sha256"], result["candidates_sha256"])
        self.assertTrue(result["mechanical_sha256"])
        self.assertEqual(result["packages_sha256"], hashlib.sha256(b"{}").hexdigest())
        for file in (".unity/source/SPEC.md", ".unity/UNITY.md", "lake-manifest.json", "lean-toolchain",
                     "Target.lean", ".unity/artifacts/blobs/" + record["sha256"]):
            with self.subTest(file=file):
                original = (self.root / file).read_bytes()
                (self.root / file).write_bytes(b"changed")
                self.assertEqual(measure.report(self.root, "prove")["evidence_status"], "stale")
                (self.root / file).write_bytes(original)
        with patch.object(measure.validation, "implementation_sha256", return_value="a" * 64):
            self.assertEqual(measure.report(self.root, "prove")["evidence_status"], "stale")
        self.assertEqual(self.current("prove"), result)

    def test_missing_damaged_or_interrupted_evidence_cannot_claim_new_success(self):
        with measure.record("prove", self.root, {}):
            self.request()
        self.current("prove")
        with measure.record("prove", self.root, {"continue_": True}):
            (self.unity / "stop-requested").touch()
        report = measure.report(self.root, "prove")
        self.assertEqual(report["evidence"]["outcome"], "stopped")
        directory = self.unity / "logs/measure/prove" / report["run_id"]
        path = directory / (report["invocation_id"] + ".jsonl")
        rows = list(map(json.loads, path.read_text().splitlines()))
        rows[-1]["evidence"]["outcome"] = "completed"
        for expected in ("stale", "unknown"):
            if expected == "unknown":
                del rows[-1]["evidence"]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            report = measure.report(self.root, "prove")
            self.assertEqual(report["evidence_status"], expected)
            self.assertEqual(report["outcome"], "stopped")

    def report(self, root, cmd, run="run"):
        """Publish with the same artifact writers as the commands. Supply local review fixtures."""
        paths = Paths.from_unity_dir(root / ".unity")
        if cmd != "solve":
            paths.forum /= cmd
        uses_workflow = cmd in {"bump", "optimize"}
        self.mark(cmd, "complete" if cmd == "optimize" else "done")
        state = dict(run_id=run, phase="complete")
        report = dict(state, pipeline=cmd, status="accepted")
        review = {"snapshot_id": "snapshot", "sha256": "a" * 64}
        if uses_workflow:
            save(paths.unity / "state.json", {"command": cmd, "phase": "complete"})
            state.update(main_sha=self.revision, review={"snapshot": review})
            verdict = {"critic" if cmd == "bump" else "review": {"verdict": "approved"}}
            report.update(project_changes={"main_sha": self.revision, **verdict}, workflow_changes=[],
                          snapshot_id=review["snapshot_id"], snapshot_sha256=review["sha256"])
            state["final_report"] = workflow.store_report(paths, report, cmd)["artifacts"]
            record = state["final_report"]["final_report"]
        else:
            state["formalization"] = {"review_snapshot": review, "main_sha": self.revision}
            report.update(main_sha=self.revision, machine_review=review, critic_verdict={"verdict_id": "verdict"})
            hooks = Mock(artifacts=artifacts)
            hooks._merge_lock.return_value = nullcontext()
            hooks.transaction.return_value = nullcontext(state)
            hooks.completion_report.return_value = report
            record = representation.persist_report(hooks, hooks, hooks, cmd, paths)
        save(paths.forum / (cmd + ("-workflow.json" if uses_workflow else "-state.json")), state)
        return paths.artifacts / "blobs" / record["sha256"]

    def test_reports_require_the_original_artifact_bytes(self):
        for cmd in ("solve", "formalize", "autoformalize", "optimize"):
            with self.subTest(cmd=cmd):
                with measure.record(cmd, self.root, {}):
                    blob = self.report(self.root, cmd)
                evidence = self.current(cmd)
                self.assertEqual(evidence["report_sha256"], blob.name)
                self.assertTrue(evidence["mechanical_sha256"])
                self.assertTrue(snapshot(self.root, cmd)["result"]["approved"])
                blob.write_text("{}")
                self.assertIsNone(snapshot(self.root, cmd)["result"])
                self.assertEqual(measure.report(self.root, cmd)["evidence_status"], "stale")

    def test_a_report_cannot_approve_another_review_of_the_same_revision(self):
        for cmd in ("solve", "formalize", "autoformalize", "optimize"):
            with self.subTest(cmd=cmd):
                self.report(self.root, cmd)
                forum = self.unity / "forum" / ("" if cmd == "solve" else cmd)
                if cmd == "optimize":
                    path = forum / "optimize-workflow.json"
                    state = json.loads(path.read_bytes())
                    state["review"]["snapshot"]["sha256"] = "b" * 64
                else:
                    path = forum / f"{cmd}-state.json"
                    state = json.loads(path.read_bytes())
                    state["formalization"]["review_snapshot"]["snapshot_id"] = "other"
                save(path, state)
                self.assertIsNone(snapshot(self.root, cmd)["result"])

    def test_optimize_can_return_an_unchanged_accepted_result(self):
        with measure.record("optimize", self.root, {"metric": "length"}):
            self.report(self.root, "optimize")
        with measure.record("optimize", self.root, {"continue_": True}):
            pass
        report = measure.report(self.root, "optimize", checker=checker())
        self.assertEqual(report["outcome"], "completed")
        self.assertEqual(report["independent"]["status"], "pass")

    def test_bump_identifies_source_owner_and_target_without_resuming(self):
        run = "bump-abcdef123456"
        target = self.unity / "bump" / run / "target"
        with measure.record("bump", self.root, {"version": "4.28.0"}):
            self.git("worktree", "add", "-q", "--detach", str(target))
            owner = dict(run_id=run, project_root=str(self.root), source_root=str(self.root), target_path=str(target))
            save(self.unity / "bump/active.json", dict(owner, status="ready"))
            save(target / ".unity/bump-origin.json", owner)
            save(target / ".unity/bump/migration.json", dict(owner, target_root=str(target)))
            blob = self.report(target, "bump", run)
        self.assertEqual(self.current("bump")["report_sha256"], blob.name)
        measured = snapshot(self.root, "bump")
        self.assertTrue(measured["result"]["approved"])
        (self.unity / "stop-requested").touch()
        with measure.record("bump", self.root, {"continue_": True}):
            pass
        self.assertEqual(measure.report(self.root, "bump")["outcome"], "completed")
        (self.unity / "stop-requested").unlink()
        with measure.record("bump", self.root, {"continue_": True}):
            (target / ".unity/stop-requested").touch()
        self.assertEqual(measure.report(self.root, "bump")["outcome"], "stopped")
        (target / "Target.lean").write_text("modified")
        self.assertNotEqual(snapshot(self.root, "bump")["files_sha256"], measured["files_sha256"])
        self.assertEqual(snapshot(self.root, "bump")["bump"]["source"], measured["bump"]["source"])
        save(target / ".unity/bump-origin.json", dict(owner, run_id="other"))
        with self.assertRaises(ValueError):
            snapshot(self.root, "bump")

    def test_checker_receives_the_exact_request_and_can_disagree(self):
        request = self.request()
        self.assertNotIn("private-", json.dumps(request))
        encoded = json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
        for status in ("pass", "fail", "unknown"):
            result = validate(self.root, request, checker(f"reply['status'] = '{status}'"))
            self.assertEqual(result["status"], status)
            self.assertEqual(result["request_sha256"], hashlib.sha256(encoded).hexdigest())
            self.assertEqual(result["scope"], "example declaration")
        self.assertEqual(snapshot(self.root, "prove"), request["final"])

    def test_invalid_response_never_proves_success(self):
        request = self.request()
        for code in ("sys.exit(0)", "reply['scope']=' '", "reply['status']='accepted'",
                     "reply['request_sha256']='wrong'", "reply['extra']='private-detail'",
                     "print(json.dumps(reply)); sys.exit(1)",
                     """print('{"status":"pass","status":"pass",' + json.dumps(reply)[1:]);sys.exit(0)"""):
            with self.subTest(code=code):
                result = validate(self.root, request, checker(code))
                self.assertEqual(result["status"], "unknown")
                self.assertNotIn("private-", json.dumps(result))

    def test_replay_for_another_invocation_or_target_is_unknown(self):
        request = self.request()
        response = validate(self.root, request, checker())
        self.assertEqual(response["status"], "pass")
        replay = checker(f"reply['request_sha256'] = {response['request_sha256']!r}")
        for change in ({"run_id": "other"}, {"invocation_id": "other"}, {"selection": {"targets": "other"}}):
            self.assertEqual(validate(self.root, request | change, replay)["status"], "unknown")

    def test_stopped_or_changed_results_do_not_launch_checker(self):
        request = self.request()
        args = checker("open('ran', 'w').close()")
        for fields in ({"outcome": "stopped"}, {"initial": None}, {"invocation_id": ""}, {"final": None}):
            self.assertEqual(validate(self.root, dict(request, **fields), args)["status"], "unknown")
        self.mark("prove", "critic")
        self.assertFalse(snapshot(self.root, "prove")["result"]["approved"])
        self.assertEqual(validate(self.root, request, args)["status"], "unknown")
        self.assertFalse((self.root / "ran").exists())

    def test_checker_cannot_change_the_project_and_report_success(self):
        result = validate(self.root, self.request(), checker("open('New.lean', 'w').write('sorry')"))
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["reason"], "changed_snapshot")
