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

from unity import artifacts, measure, prove
from unity.config import Paths
from unity.core import integration, representation, workflow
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
        self.assertEqual(report["invocations"][-1]["dependencies"]["evidence"], record["sha256"])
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

    def test_all_three_node_dependency_graphs_and_change_sets(self):
        # Compute the reference relation by matrix closure. Include cycles and self edges.
        for edges in range(512):
            graph = {n: {m for m in range(3) if edges & (1 << (n * 3 + m))} for n in range(3)}
            reaches = [[i == j or j in graph[i] for j in range(3)] for i in range(3)]
            for via in range(3):
                for i in range(3):
                    for j in range(3):
                        reaches[i][j] |= reaches[i][via] and reaches[via][j]
            for bits in range(8):
                changed = {i for i in graph if bits & (1 << i)}
                expected = {i for i in graph if any(reaches[i][j] for j in changed)}
                self.assertEqual(integration.affected(graph, changed), expected, (edges, bits))
        self.assertEqual(integration.affected({"a": {"removed"}}, {"removed"}), {"removed", "a"})

    def prove_inputs(self):
        with measure.record("prove", self.root, {}):
            self.request()
            path = self.unity / "forum/prove-state.json"
            state = json.loads(path.read_bytes())
            state["dependency_base"] = self.revision
            for name, deps in (("Target", []), ("Consumer", ["Target"]), ("Other", [])):
                file = name + ".lean"
                if not (self.root / file).exists():
                    (self.root / file).write_text("theorem " + name + " : True := trivial\n")
                state["declarations"][name] = dict(file=file, dependencies=deps, status="solved",
                                                   type_contract={"type": "private-type"}, dependency_files=[file])
            del state["declarations"]["target"]
            save(path, state)
        return path

    def test_prove_comparison_needs_a_new_complete_kernel_check(self):
        def verify(value, passed=True):
            with measure.record("prove", self.root, {"continue_": value != "first"}):
                self.request()
                path = self.unity / "forum/prove-state.json"
                state = json.loads(path.read_bytes())
                state["dependency_base"] = self.revision
                state["declarations"]["target"].update(file="Target.lean", dependencies=[],
                    type_contract={"type": "private-type"}, dependency_files=["Target.lean"])
                save(path, state)
                kernel = {"target": dict(name="target", module="Target", kind="theorem",
                                         sorried=False, deps=[], type_repr="private-" + value)}
                checks = {"target": {"passed": passed}}
                with patch.object(prove.prove_contract, "_inspect", return_value=(kernel, checks)):
                    prove.prove_contract.verify_final(self.root, state["declarations"])

        verify("first")
        verify("different")
        verify("different")
        with measure.record("prove", self.root, {"continue_": True}):
            pass
        with self.assertRaisesRegex(ValueError, "type changed"):
            verify("invalid", False)
        report = measure.report(self.root, "prove")
        self.assertEqual([row["comparison"] for row in report["impact"]["comparisons"]],
                         ["disagreement", "match", "unavailable", "unavailable"])
        self.assertNotEqual(report["outcome"], "completed")
        self.assertNotIn("private-", json.dumps(report))

    def test_stale_dependency_base_and_damaged_records_require_a_full_check(self):
        path = self.prove_inputs()
        state = json.loads(path.read_bytes())
        state["dependency_base"] = "0" * 40
        save(path, state)
        report = measure.report(self.root, "prove")
        self.assertIn("incomplete", report["impact"]["current"]["reasons"])
        state["dependency_base"] = self.revision
        save(path, state)
        directory = self.unity / "logs/measure/prove" / report["run_id"]
        log = directory / (report["invocation_id"] + ".jsonl")
        rows = list(map(json.loads, log.read_text().splitlines()))
        rows[-1]["dependencies"]["graph"].clear()
        log.write_text("".join(json.dumps(row) + "\n" for row in rows))
        report = measure.report(self.root, "prove")
        self.assertEqual(report["impact"]["current"]["scope"], "full")
        self.assertEqual(report["evidence_status"], "current")
        self.assertTrue(report["final"]["result"]["approved"])

    def test_transitive_changes_do_not_approve_or_interrupt_unrelated_proofs(self):
        self.prove_inputs()
        report = measure.report(self.root, "prove")
        self.assertEqual(report["impact"]["current"]["scope"], "unchanged")
        saved = report["invocations"][0]["dependencies"]
        self.assertNotIn("private-", json.dumps(saved))
        self.assertNotIn("Target.lean", json.dumps(saved))
        for file, text, expected in (
            ("Other.lean", "theorem Other : True := by trivial", ["Other"]),
            ("Target.lean", "def value := 42", ["Consumer", "Target"]),
            ("Target.lean", "instance : Inhabited Nat := ⟨0⟩", ["Consumer", "Target"]),
        ):
            with self.subTest(text=text):
                source = self.root / file
                original = source.read_bytes()
                source.write_text(text)
                report = measure.report(self.root, "prove", checker=checker("open('launched', 'w').close()"))
                self.assertEqual(report["evidence_status"], "stale")
                self.assertEqual(report["independent"]["status"], "unknown")
                self.assertFalse((self.root / "launched").exists())
                current = report["impact"]["current"]
                self.assertEqual(current["affected"], sorted(integration.digest(["task", x]) for x in expected))
                self.assertEqual(len(current["unaffected"]), 3 - len(expected))
                source.write_bytes(original)

    def test_missing_and_removed_dependencies_and_global_inputs(self):
        path = self.prove_inputs()
        for file, reason in ((".unity/source/SPEC.md", "source"), ("lean-toolchain", "build"),
                             ("lake-manifest.json", "build"), ("lakefile.lean", "build"), ("data.csv", "build")):
            target = self.root / file
            original = target.read_bytes() if target.exists() else None
            target.write_text("{}")
            change = measure.report(self.root, "prove")["impact"]["current"]
            self.assertEqual(change["scope"], "full")
            self.assertIn(reason, change["reasons"])
            target.unlink() if original is None else target.write_bytes(original)
        state = json.loads(path.read_bytes())
        state["declarations"]["Consumer"]["dependencies"] = []
        save(path, state)
        change = measure.report(self.root, "prove")["impact"]["current"]
        self.assertIn(integration.digest(["task", "Consumer"]), change["affected"])
        state["declarations"]["Consumer"]["dependencies"] = ["absent"]
        save(path, state)
        self.assertEqual(measure.report(self.root, "prove")["impact"]["current"]["scope"], "full")
        state["declarations"]["Consumer"]["dependencies"] = []
        del state["declarations"]["Other"]["dependency_files"]
        save(path, state)
        self.assertEqual(measure.report(self.root, "prove")["impact"]["current"]["scope"], "full")

    def test_old_and_damaged_dependency_records_leave_stage_four_results_intact(self):
        self.prove_inputs()
        path = next((self.unity / "logs/measure/prove").glob("*/*.jsonl"))
        rows = list(map(json.loads, path.read_text().splitlines()))
        rows[-1]["dependencies"]["graph"] = {}
        for old in (False, True):
            if old:
                del rows[-1]["dependencies"]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            report = measure.report(self.root, "prove")
            self.assertEqual(report["impact"]["current"]["scope"], "full")
            self.assertEqual(report["evidence_status"], "current")
            self.assertEqual(report["outcome"], "completed")

    def test_score_invalidated_even_when_target_inputs_match(self):
        with measure.record("optimize", self.root, {"metric": "length"}):
            self.report(self.root, "optimize")
            path = self.unity / "forum/optimize/optimize-workflow.json"
            state = json.loads(path.read_bytes())
            sha = hashlib.sha256((self.root / "Target.lean").read_bytes()).hexdigest()
            state.update(files={"Target.lean": {"sha256": sha, "imports": []}},
                         tasks={"t": {"dependencies": [], "files": ["Target.lean"]}})
            save(path, state)
        save(self.unity / "metrics/config.json", {"metric": "changed"})
        result = measure.report(self.root, "optimize")
        self.assertEqual(result["evidence_status"], "stale")
        self.assertIn("measurement", result["impact"]["current"]["reasons"])
        self.assertEqual(result["impact"]["current"]["scope"], "affected")

    def test_compare_only_current_final_scores_for_the_same_metric(self):
        for i, score in enumerate([3, 3, 4, 4]):
            with measure.record("optimize", self.root, {"continue_": bool(i)}):
                if i == 3:
                    save(self.unity / "metrics/metric.json", {"units": "changed"})
                review = dict(snapshot_id=f"check-{i}", sha256="a" * 64, passed=True, final=True,
                              measurements={"chunk": {"raw_value": score}})
                self.report(self.root, "optimize", machine=review)
                path = self.unity / "forum/optimize/optimize-workflow.json"
                state = json.loads(path.read_bytes())
                sha = hashlib.sha256((self.root / "Target.lean").read_bytes()).hexdigest()
                state.update(files={"Target.lean": {"sha256": sha, "imports": []}},
                             tasks={"t": {"dependencies": [], "files": ["Target.lean"], "chunk_ids": ["chunk"]}})
                save(path, state)
        result = measure.report(self.root, "optimize")
        self.assertEqual([row["comparison"] for row in result["impact"]["comparisons"]],
                         ["match", "disagreement", "unavailable"])
        self.assertEqual(result["evidence_status"], "current")

    def test_bump_compare_requires_diagnostics_for_the_task_files(self):
        from unity.core import impact

        task = {"files": ["Target.lean", "Other.lean"]}
        state = {"tasks": {"t": task}}
        review = dict(passed=True, checked_files=["Target.lean"], diagnostics=[])
        self.assertEqual(impact._observations("bump", self.root, review, state), {})
        review["checked_files"].append("Other.lean")
        result = impact._observations("bump", self.root, review, state)
        self.assertEqual(result, {integration.digest(["task", "t"]): integration.digest([])})
        review["diagnostics"].append({"path": "Target.lean", "message": "private-warning"})
        self.assertNotEqual(impact._observations("bump", self.root, review, state), result)
        review["passed"] = False
        self.assertEqual(impact._observations("bump", self.root, review, state), {})

    def test_compare_fresh_kernel_results_only_and_report_disagreement(self):
        def publish(number, value):
            with measure.record("solve", self.root, {"continue_": number > 1}):
                machine = {"snapshot_id": f"check-{number}", "passed": True, "declarations": {"t": "a"}}
                raw = dict(machine, targets={"t": {"type": "private-proof", "axioms": value}})
                record = artifacts.store_text(self.unity / "artifacts", json.dumps(raw),
                                              kind="solve_machine_review", producer="Unity")
                self.report(self.root, "solve", machine=dict(machine, artifact_id=record["artifact_id"]))
                path = self.unity / "forum/solve-state.json"
                state = json.loads(path.read_bytes())
                state["formal_tasks"] = {"a": {"dependencies": [], "revision": 1}}
                state["formalization"]["contract"] = {
                    "bindings": {"a": [{"file": "Target.lean", "declaration": "t"}]},
                    "targets": {"t": {"meaning_dependencies": [], "verification_dependencies": []}}}
                save(path, state)
            return self.unity / "artifacts/blobs" / record["sha256"]

        publish(1, [])
        publish(2, [])
        with measure.record("solve", self.root, {"continue_": True}):
            pass
        blob = publish(3, ["extra"])
        report = measure.report(self.root, "solve")
        self.assertEqual([row["comparison"] for row in report["impact"]["comparisons"]],
                         ["match", "unavailable", "disagreement"])
        self.assertTrue(report["evidence"]["decision"]["approved"])
        self.assertNotIn("private-proof", json.dumps(report))
        blob.write_bytes(b"damaged")
        self.assertEqual(measure.report(self.root, "solve")["impact"]["current"]["scope"], "full")

    def report(self, root, cmd, run="run", *, machine=None):
        """Publish with the same artifact writers as the commands. Supply local review fixtures."""
        paths = Paths.from_unity_dir(root / ".unity")
        if cmd != "solve":
            paths.forum /= cmd
        uses_workflow = cmd in {"bump", "optimize"}
        self.mark(cmd, "complete" if cmd == "optimize" else "done")
        state = dict(run_id=run, phase="complete")
        report = dict(state, pipeline=cmd, status="accepted")
        review = machine or {"snapshot_id": "snapshot", "sha256": "a" * 64}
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
