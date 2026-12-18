"""Offline Optimize coordination contracts: no model, Lean, Lake or evaluation."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from unity.optimize import (
    optimize_metrics as metrics, optimize_tasks as tasks, optimize_verification as verification,
)
from unity.forum import optimize_server as forum


def seal(value):
    return {**value, "sha256": tasks.digest(value)}


class OptimizeStateForumTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.root = self.temp / "project"
        self.root.mkdir()
        self.directory = self.root / ".unity" / "forum" / "optimize"
        self.metric = seal({"name": "length", "builtin": "length", "direction": "lower",
                            "units": "tactic invocations", "definition": "Count tactics"})
        self.identity = seal({"main_sha": "base", "files": {"A.lean": "initial"}, "config": {}})
        self.baseline = seal({"source_identity": self.identity, "metric": self.metric,
                              "measurements": {}, "build": {"passed": True}})
        tasks.initialize(self.directory, self.root, run_id="optimize-test", base_sha="base",
                         metric=self.metric, scope={"targets": "Universe"},
                         config={"primary": "Alice", "agents": ["Alice", "Bob", "Carol"]})
        (self.root / "A.lean").write_text("theorem one : True := by trivial\ntheorem two : True := by trivial\n")
        tasks.install_inventory(self.directory, tasks.scan_sources(self.root, ["A.lean"]))
        tasks.set_baseline(self.directory, self.baseline)
        with tasks.transaction(self.directory) as state: state["phase"] = "chunking"
        self.chunks = list(tasks.load(self.directory)["chunks"])
        self.method = {"description": "Explicit tactic invocation inventory"}
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        identities = patch.object(verification, "file_identity", side_effect=self.source_identity)
        identities.start()
        self.addCleanup(identities.stop)
        git = patch.object(verification, "_git", return_value="")
        git.start()
        self.addCleanup(git.stop)
        forum.configure(self.directory, self.root, "chunking")

    def source_identity(self, root, **kwargs):
        return deepcopy(self.identity)

    def plan(self, dependencies=False):
        rows = [{"chunk_ids": [cid]} for cid in self.chunks]
        if dependencies: rows[1]["dependencies"] = [self.chunks[0]]
        proposal = tasks.propose_plan(self.directory, "Alice", rows, "Declaration-first scope")
        tasks.accept_plan(self.directory, proposal["proposal_id"])
        return tasks.load(self.directory)

    def baseline_and_round(self, dependencies=False):
        self.plan(dependencies=dependencies)
        for cid in self.chunks:
            measurement = metrics.record_measurement(self.metric, subject=cid, raw_value=5,
                source_identity=self.identity, method=self.method, evidence={"tactics": 5})
            tasks.record_baseline_measurement(self.directory, "Bob", cid, measurement)
        tasks.seal_baseline(self.directory)
        with tasks.transaction(self.directory) as state:
            state["measurements"] = deepcopy(state["baseline"]["measurements"])
        tasks.begin_round(self.directory, max_rounds=2)
        forum.configure(self.directory, self.root, "optimizing")

    def assignment(self, author="Alice", chunk=None, strategy="replace long tactic chain", measured=True):
        chunk = chunk or self.chunks[0]
        row = tasks.register_strategy(self.directory, author, chunk, strategy, strategy)
        tasks.claim_strategy(self.directory, author, row["strategy_id"])
        tree = self.temp / (author + "-" + row["strategy_id"])
        tree.mkdir()
        assignment = tasks.configure_assignment(self.directory, author, row["strategy_id"], tree, "base")
        if measured:
            state = tasks.load(self.directory)
            for cid in state["tasks"][chunk]["chunk_ids"]:
                tasks.record_candidate_measurement(self.directory, author, assignment["assignment_id"], cid,
                    3, self.method, {"tactics": 3})
        return assignment

    def candidate(self, author="Alice", strategy="simplify"):
        assignment = self.assignment(author, strategy=strategy)
        return tasks.submit_candidate(self.directory, author, assignment["assignment_id"], "Retained statement; improved tactics")

    def test_initialization_rejects_old_or_duplicate_state(self):
        with self.assertRaisesRegex(ValueError, "already initialized"):
            tasks.initialize(self.directory, self.root, run_id="second", base_sha="other", metric="length")
        path = self.directory / tasks.STATE_FILE
        state = json.loads(path.read_text())
        state["schema"] = "legacy"
        path.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError, "legacy checkpoints"):
            tasks.load(self.directory)

    def test_transaction_rollback_and_revision_guard(self):
        before = tasks.load(self.directory)
        with self.assertRaises(RuntimeError):
            with tasks.transaction(self.directory) as state:
                state["phase"] = "complete"
                raise RuntimeError("do not publish")
        self.assertEqual(tasks.load(self.directory), before)
        with self.assertRaisesRegex(ValueError, "stale state"):
            with tasks.transaction(self.directory, expected_revision=-1): pass

    def test_transactions_serialize_concurrent_events(self):
        def post(index):
            with tasks.transaction(self.directory) as state:
                tasks._event(state, "finding", "Bob", index=index)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(post, range(16)))
        state = tasks.load(self.directory)
        self.assertEqual(len(state["events"]), 16)
        self.assertEqual(len({row["event_id"] for row in state["events"]}), 16)

    def grouped_assignment(self):
        (self.root / "A.lean").write_text("".join(
            f"theorem item{i} : True := by trivial\n" for i in range(23)))
        tasks.install_inventory(self.directory, tasks.scan_sources(self.root, ["A.lean"]))
        self.chunks = list(tasks.load(self.directory)["chunks"])
        proposal = tasks.propose_plan(self.directory, "Alice", [{"chunk_ids": self.chunks,
            "reason": "Shared proof helpers require one declaration group"}], "Grouped fixture")
        tasks.accept_plan(self.directory, proposal["proposal_id"])
        for cid in self.chunks:
            measurement = metrics.record_measurement(self.metric, subject=cid, raw_value=5,
                source_identity=self.identity, method=self.method, evidence={"tactics": 5})
            tasks.record_baseline_measurement(self.directory, "Bob", cid, measurement)
        tasks.seal_baseline(self.directory)
        with tasks.transaction(self.directory) as state:
            state["measurements"] = deepcopy(state["baseline"]["measurements"])
        tasks.begin_round(self.directory, max_rounds=5)
        task_id = next(iter(tasks.load(self.directory)["tasks"]))
        return self.assignment(chunk=task_id, measured=False)

    def assert_report_rejected_without_change(self, assignment, measurements=None, expected=None, **kwargs):
        path = self.directory / tasks.STATE_FILE
        before = path.read_bytes()
        with self.assertRaises(tasks.MeasurementValidationError) as caught:
            tasks.submit_candidate(self.directory, "Alice", assignment["assignment_id"],
                "Same statements with a shorter proof", measurements, **kwargs)
        self.assertEqual(path.read_bytes(), before)
        current = tasks.load(self.directory)["assignments"][assignment["assignment_id"]]
        self.assertEqual(current["status"], "running")
        if expected:
            self.assertIn(expected, {issue["code"] for issue in caught.exception.details["issues"]})
        return caught.exception.details

    def test_grouped_candidate_submission_needs_no_worker_scores(self):
        assignment = self.grouped_assignment()
        before = tasks.load(self.directory)
        candidate = tasks.submit_candidate(self.directory, "Alice", assignment["assignment_id"], "Committed source")
        after = tasks.load(self.directory)
        self.assertEqual(candidate["measurements"], {})
        self.assertEqual(candidate["advisory_measurements"], {})
        self.assertEqual(after["rounds"], before["rounds"])
        self.assertEqual(after["baseline"], before["baseline"])
        self.assertEqual(after["assignments"][assignment["assignment_id"]]["status"], "submitted")

    def test_worker_claims_cannot_become_authoritative_candidate_scores(self):
        assignment = self.grouped_assignment()
        self.assert_report_rejected_without_change(assignment, 3, expected="invalid_measurement_map")
        claims = {self.chunks[0]: {"raw_value": 1, "source_sha256": "stale", "sha256": "untrusted"}}
        candidate = tasks.submit_candidate(self.directory, "Alice", assignment["assignment_id"], "Optional claims", claims)
        self.assertEqual(candidate["advisory_measurements"], claims)
        self.assertEqual(candidate["measurements"], {})
        self.assertEqual(candidate["status"], "submitted")
        with self.assertRaises(ValueError):
            tasks.select_candidate(self.directory, "Alice", candidate["candidate_id"], "Not verified")

    def test_optional_advice_does_not_change_authoritative_method_or_scores(self):
        self.baseline_and_round()
        assignment = self.assignment()
        before = tasks.load(self.directory)
        result = tasks.record_candidate_measurement(self.directory, "Alice", assignment["assignment_id"],
            self.chunks[0], 2, {**self.method, "commit": "candidate-specific"}, {"tactics": 2})
        self.assertEqual(result["method"]["commit"], "candidate-specific")
        after = tasks.load(self.directory)
        self.assertEqual(after["baseline"], before["baseline"])
        self.assertEqual(after["measurements"], before["measurements"])

    def test_submission_rechecks_clean_source_and_current_assignment(self):
        self.baseline_and_round()
        assignment = self.assignment()
        with patch.object(verification, "_git", return_value=" M A.lean"):
            self.assert_report_rejected_without_change(assignment, expected="candidate_not_committed")
        with tasks.transaction(self.directory) as state:
            state["assignments"][assignment["assignment_id"]]["base_main_sha"] = "old"
        self.assert_report_rejected_without_change(assignment, expected="assignment_base_changed")

    def test_record_and_submission_detect_source_change_during_check(self):
        self.baseline_and_round()
        assignment = self.assignment()
        changed = seal({"main_sha": "base", "files": {"A.lean": "changed"}, "config": {}})
        identities = [self.identity, self.identity, self.identity, changed]
        before = (self.directory / tasks.STATE_FILE).read_bytes()
        with patch.object(verification, "file_identity", side_effect=deepcopy(identities)):
            self.assert_report_rejected_without_change(assignment, expected="source_changed_during_submission")
        with patch.object(verification, "file_identity", side_effect=deepcopy(identities)):
            with self.assertRaises(tasks.MeasurementValidationError) as caught:
                tasks.record_candidate_measurement(self.directory, "Alice", assignment["assignment_id"],
                    self.chunks[0], 2, self.method, {"tactics": 2})
        self.assertEqual(caught.exception.details["issues"], [{"code": "source_changed_during_measurement"}])
        self.assertEqual((self.directory / tasks.STATE_FILE).read_bytes(), before)

    def test_missing_current_measurements_do_not_block_source_submission(self):
        self.baseline_and_round()
        assignment = self.assignment()
        with tasks.transaction(self.directory) as state:
            state["measurements"].pop(self.chunks[0])
        baseline = tasks.load(self.directory)["baseline"]
        candidate = tasks.submit_candidate(self.directory, "Alice", assignment["assignment_id"], "Committed source")
        after = tasks.load(self.directory)
        self.assertEqual(candidate["status"], "submitted")
        self.assertNotIn(self.chunks[0], after["measurements"])
        self.assertEqual(after["baseline"], baseline)

    def test_valid_equal_or_worse_scores_are_not_new_submission_gates(self):
        for raw_value in (5, 6):
            with self.subTest(raw_value=raw_value):
                if not tasks.load(self.directory)["baseline_sealed"]:
                    self.baseline_and_round()
                assignment = self.assignment(strategy=f"Valid count {raw_value}")
                tasks.record_candidate_measurement(self.directory, "Alice", assignment["assignment_id"],
                    self.chunks[0], raw_value, self.method, {"tactics": raw_value})
                candidate = tasks.submit_candidate(self.directory, "Alice", assignment["assignment_id"], "Honest score report")
                self.assertEqual(candidate["advisory_measurements"][self.chunks[0]]["raw_value"], raw_value)
                self.assertEqual(candidate["measurements"], {})
                self.assertEqual(candidate["status"], "submitted")

    def test_numeric_report_keeps_judgment_ignored_by_existing_comparator(self):
        self.baseline_and_round()
        assignment = self.assignment()
        ignored = {"improved": "not used for numeric comparison", "reason": 0, "regressed": "not used"}
        tasks.record_candidate_measurement(self.directory, "Alice", assignment["assignment_id"],
            self.chunks[0], 3, self.method, {"tactics": 3}, comparison_judgment=ignored)
        candidate = tasks.submit_candidate(self.directory, "Alice", assignment["assignment_id"], "Numeric report")
        self.assertEqual(candidate["advisory_judgments"], {self.chunks[0]: ignored})
        comparison = metrics.compare_measurements(tasks.load(self.directory)["measurements"][self.chunks[0]],
            candidate["advisory_measurements"][self.chunks[0]], judgment=ignored)
        self.assertTrue(comparison["improved"])
        self.assertFalse(comparison["regressed"])

    def test_concurrent_recording_keeps_all_scores_without_global_revision_guard(self):
        assignment = self.grouped_assignment()
        def record(cid):
            return tasks.record_candidate_measurement(self.directory, "Alice", assignment["assignment_id"],
                cid, 3, self.method, {"tactics": 3})
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(record, self.chunks))
        with tasks.transaction(self.directory) as state:
            tasks._event(state, "finding", "Bob", content="Unrelated forum event")
        candidate = tasks.submit_candidate(self.directory, "Alice", assignment["assignment_id"], "Complete concurrent report")
        self.assertEqual(set(candidate["advisory_measurements"]), set(self.chunks))
        self.assertEqual(candidate["measurements"], {})

    def test_qualitative_advice_does_not_require_worker_comparison_judgment(self):
        self.directory = self.root / ".unity" / "forum" / "qualitative-fixture"
        self.metric = seal({"name": "clarity", "builtin": None, "definition": "Explain the clarity judgment"})
        self.method = {"description": "Fixture clarity review", "direction": "lower"}
        self.baseline = seal({"source_identity": self.identity, "metric": self.metric,
                              "measurements": {}, "build": {"passed": True}})
        tasks.initialize(self.directory, self.root, run_id="qualitative-fixture", base_sha="base",
            metric=self.metric, scope={"targets": "Universe"},
            config={"primary": "Alice", "agents": ["Alice", "Bob"]})
        tasks.install_inventory(self.directory, tasks.scan_sources(self.root, ["A.lean"]))
        tasks.set_baseline(self.directory, self.baseline)
        with tasks.transaction(self.directory) as state:
            state["phase"] = "chunking"
        self.baseline_and_round()
        assignment = self.assignment(measured=False)
        tasks.record_candidate_measurement(self.directory, "Alice", assignment["assignment_id"],
            self.chunks[0], "clearer", self.method, {"reason": "The repeated steps are removed"})
        candidate = tasks.submit_candidate(self.directory, "Alice", assignment["assignment_id"], "Committed qualitative candidate")
        self.assertEqual(candidate["advisory_judgments"], {})
        self.assertEqual(candidate["advisory_measurements"][self.chunks[0]]["raw_value"], "clearer")
        self.assertEqual(candidate["measurements"], {})

    def test_baseline_immutable_and_current_measurements_separate(self):
        self.baseline_and_round()
        sealed = tasks.load(self.directory)["baseline"]
        with self.assertRaisesRegex(ValueError, "baseline is immutable"):
            with tasks.transaction(self.directory) as state:
                state["baseline"]["measurements"][self.chunks[0]]["raw_value"] = 1
        with self.assertRaisesRegex(ValueError, "baseline is immutable"):
            with tasks.transaction(self.directory) as state:
                state["baseline"]["source_identity"] = {"main_sha": "new"}
        with tasks.transaction(self.directory) as state:
            state["measurements"] = {self.chunks[0]: {"raw_value": 1}}
        self.assertEqual(tasks.load(self.directory)["baseline"], sealed)
        self.assertEqual(sealed["sha256"], tasks.digest({k: v for k, v in sealed.items() if k != "sha256"}))

    def test_baseline_rejects_wrong_source_and_later_writes(self):
        measurement = metrics.record_measurement(self.metric, subject=self.chunks[0], raw_value=5,
            source_identity=seal({"main_sha": "wrong"}), method=self.method, evidence="counted five")
        with self.assertRaisesRegex(ValueError, "does not bind baseline"):
            tasks.record_baseline_measurement(self.directory, "Bob", self.chunks[0], measurement)
        self.baseline_and_round()
        with self.assertRaisesRegex(ValueError, "only collected"):
            tasks.record_baseline_measurement(self.directory, "Bob", self.chunks[0], measurement)

    def test_preseal_baseline_corrections_retain_evidence_history(self):
        self.plan()
        cid = self.chunks[0]
        first = metrics.record_measurement(self.metric, subject=cid, raw_value=7,
            source_identity=self.identity, method=self.method, evidence="Initial seven-tactic count")
        corrected = metrics.record_measurement(self.metric, subject=cid, raw_value=5,
            source_identity=self.identity, method=self.method,
            evidence="Recount: two earlier entries were term syntax rather than tactic invocations")
        tasks.record_baseline_measurement(self.directory, "Alice", cid, first)
        tasks.record_baseline_measurement(self.directory, "Bob", cid, corrected)
        state = tasks.load(self.directory)
        self.assertEqual(state["baseline_measurements"][cid], corrected)
        history = state["baseline_measurement_history"][cid]
        self.assertEqual([row["author"] for row in history], ["Alice", "Bob"])
        self.assertEqual([row["measurement"]["raw_value"] for row in history], [7, 5])
        tasks.seal_baseline(self.directory)
        with self.assertRaisesRegex(ValueError, "only collected"):
            tasks.record_baseline_measurement(self.directory, "Alice", cid, first)
        self.assertEqual(tasks.load(self.directory)["baseline"]["measurements"][cid], corrected)

    def test_clean_declarations_are_tasks_and_unknown_omissions_rejected(self):
        self.assertEqual(len(self.plan()["tasks"]), 2)
        with self.assertRaisesRegex(ValueError, "every in-scope"):
            tasks.propose_plan(self.directory, "Alice", [{"chunk_ids": [self.chunks[0]]}])
        with self.assertRaisesRegex(ValueError, "Universe scope"):
            tasks.propose_plan(self.directory, "Alice", [{"chunk_ids": [self.chunks[0]]}],
                               exclusions={self.chunks[1]: "compiles already"})

    def test_narrow_scope_exclusions_are_explicit(self):
        with tasks.transaction(self.directory) as state: state["config"]["targets"] = "one"
        proposal = tasks.propose_plan(self.directory, "Bob", [{"chunk_ids": [self.chunks[0]]}],
                                     exclusions={self.chunks[1]: "declaration two is outside requested one"})
        state = tasks.accept_plan(self.directory, proposal["proposal_id"])
        self.assertEqual(state["scope_decisions"], proposal["exclusions"])

    def test_cycle_rejected_instead_of_silently_appended(self):
        rows = [{"chunk_ids": [self.chunks[0]], "dependencies": [self.chunks[1]]},
                {"chunk_ids": [self.chunks[1]], "dependencies": [self.chunks[0]]}]
        with self.assertRaisesRegex(ValueError, "cyclic task graph"):
            tasks.propose_plan(self.directory, "Alice", rows)
        grouped = tasks.propose_plan(self.directory, "Alice", [
            {"chunk_ids": self.chunks, "reason": "Mutually dependent declarations; graph contains cycle"}])
        self.assertEqual(len(grouped["tasks"]), 1)

    def test_dependency_precedes_claim_but_compilation_not_filter(self):
        self.plan(dependencies=True)
        strategy = tasks.register_strategy(self.directory, "Bob", self.chunks[1], "one", "shorter proof")
        with self.assertRaisesRegex(ValueError, "unfinished dependencies"):
            tasks.claim_strategy(self.directory, "Bob", strategy["strategy_id"])
        with tasks.transaction(self.directory) as state:
            state["tasks"][self.chunks[0]]["status"] = "no_improvement"
        tasks.claim_strategy(self.directory, "Bob", strategy["strategy_id"])

    def test_mutual_scanner_and_comments_do_not_invent_declarations(self):
        (self.root / "A.lean").write_text('''/- theorem fake : True := by trivial /- nested -/ -/
mutual
def even := odd
def odd := even
end
def text := "theorem falseDecl : True"
#exit
def draft := sorry
''')
        inventory = tasks.scan_sources(self.root, ["A.lean"])
        rows = list(inventory["chunks"].values())
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["group_id"], rows[1]["group_id"])
        self.assertTrue(rows[-1]["after_exit"])
        tasks.install_inventory(self.directory, inventory)
        with self.assertRaisesRegex(ValueError, "mutual declarations"):
            tasks.propose_plan(self.directory, "Alice", [{"chunk_ids": [row["chunk_id"]]} for row in rows[:-1]])

    def test_competing_same_file_strategies_allowed_in_private_trees(self):
        self.baseline_and_round()
        first = self.assignment("Alice", strategy="shorten with simp")
        second = self.assignment("Bob", strategy="direct exact proof")
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertNotEqual(first["worktree"], second["worktree"])
        self.assertNotIn("leases", tasks.load(self.directory))
        with self.assertRaisesRegex(ValueError, "already exists"):
            tasks.register_strategy(self.directory, "Carol", self.chunks[0], "same", "shorten with simp")

    def test_author_task_and_tree_binding_and_profile_catalogs(self):
        self.baseline_and_round()
        forum.configure(self.directory, self.root, "optimizing", author="Bob")
        with self.assertRaisesRegex(ValueError, "bound worker"):
            forum.register_strategy("Alice", self.chunks[0], "x", "y")
        with patch.dict(os.environ, {"UNITY_OPTIMIZE_TASK_ID": self.chunks[1]}):
            with self.assertRaisesRegex(ValueError, "task does not match"):
                forum.register_strategy("Bob", self.chunks[0], "x", "y")
        critic = {function.__name__ for function in forum.PROFILE_TOOLS["critic"]}
        self.assertIn("submit_optimization_verdict", critic)
        self.assertNotIn("submit_candidate", critic)
        self.assertNotIn("select_candidate", critic)
        for profile in forum.PROFILES: forum.build_server(profile)

    def test_forum_claim_requires_bound_private_tree(self):
        self.baseline_and_round()
        strategy = forum.register_strategy("Alice", self.chunks[0], "one", "specific approach")
        with self.assertRaisesRegex(ValueError, "controller-bound private worktree"):
            forum.claim_strategy("Alice", strategy["strategy_id"])
        tree = self.temp / "private"
        tree.mkdir()
        with patch.dict(os.environ, {"UNITY_OPTIMIZE_WORKTREE": str(tree), "UNITY_OPTIMIZE_BASE_SHA": "base", "UNITY_OPTIMIZE_TASK_ID": self.chunks[0]}):
            row = forum.claim_strategy("Alice", strategy["strategy_id"])
        self.assertEqual(row["worktree"], str(tree.resolve()))

    def test_round_budget_persists_across_resume_without_reset(self):
        self.baseline_and_round()
        first = tasks.begin_round(self.directory, max_rounds=2)
        self.assertEqual(first["number"], 1)
        tasks.record_dispatch(self.directory, "Alice", self.chunks[0])
        with self.assertRaisesRegex(ValueError, "already dispatched"):
            tasks.record_dispatch(self.directory, "Alice", self.chunks[0])
        self.assertEqual(tasks.load(self.directory)["rounds"]["started"], 1)
        tasks.finish_round(self.directory, outcome="review_rejected")
        tasks.begin_round(self.directory, max_rounds=2)
        tasks.finish_round(self.directory, outcome="no_improvement")
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            tasks.begin_round(self.directory, max_rounds=2)
        state = tasks.load(self.directory)
        self.assertEqual(state["rounds"]["started"], state["rounds"]["completed"])
        self.assertNotEqual(state["phase"], "complete")

    def test_affected_task_can_redispatch_same_round_at_new_revision(self):
        self.baseline_and_round()
        first = tasks.record_dispatch(self.directory, "Alice", self.chunks[0])
        tasks.refresh_affected(self.directory, ["A.lean"], main_sha="changed")
        second = tasks.record_dispatch(self.directory, "Alice", self.chunks[0])
        self.assertEqual(first["task_revision"], 0)
        self.assertEqual(second["task_revision"], 1)
        self.assertEqual(tasks.load(self.directory)["rounds"]["started"], 1)

    def test_unrelated_merge_can_refresh_stale_candidate_in_same_round(self):
        (self.root / "A.lean").write_text("theorem one : True := by trivial\n")
        (self.root / "B.lean").write_text("theorem two : True := by trivial\n")
        tasks.install_inventory(self.directory, tasks.scan_sources(self.root, ["A.lean", "B.lean"]))
        self.chunks = list(tasks.load(self.directory)["chunks"])
        self.baseline_and_round()
        task_a, task_b = self.chunks
        first = tasks.record_dispatch(self.directory, "Bob", task_b)
        assignment = self.assignment("Bob", chunk=task_b, strategy="independent B proof")
        candidate_b = tasks.submit_candidate(self.directory, "Bob", assignment["assignment_id"], "B proposal")
        candidate_a = self.candidate("Alice", strategy="independent A proof")
        tasks.refresh_affected(self.directory, ["A.lean"], main_sha="merged-A",
            integrated_task_id=task_a, integrated_candidate_id=candidate_a["candidate_id"], verification={"passed": True})
        state = tasks.load(self.directory)
        self.assertEqual(state["tasks"][task_b]["revision"], 0)
        self.assertEqual(state["candidates"][candidate_b["candidate_id"]]["status"], "stale")
        second = tasks.record_dispatch(self.directory, "Bob", task_b)
        self.assertEqual(first["task_revision"], second["task_revision"])
        self.assertNotEqual(first["base_main_sha"], second["base_main_sha"])
        self.assertEqual(tasks.load(self.directory)["rounds"]["started"], 1)
        with self.assertRaisesRegex(ValueError, "already dispatched"):
            tasks.record_dispatch(self.directory, "Bob", task_b)

    def test_primary_can_author_but_other_agents_cannot_select(self):
        self.baseline_and_round()
        candidate = self.candidate("Alice")
        cid = candidate["candidate_id"]
        with self.assertRaisesRegex(ValueError, "controller-checked"):
            tasks.select_candidate(self.directory, "Alice", cid, "best")
        with tasks.transaction(self.directory) as state:
            state["candidates"][cid].update(status="checked", verification={"passed": True})
        with self.assertRaisesRegex(ValueError, "configured primary"):
            tasks.select_candidate(self.directory, "Bob", cid, "best")
        selected = tasks.select_candidate(self.directory, "Alice", cid, "best valid score from the candidates")
        self.assertEqual(selected["author"], selected["selection"]["author"])

    def test_no_improvement_is_evidenced_not_accepted_completion(self):
        self.baseline_and_round()
        row = self.assignment()
        with self.assertRaisesRegex(ValueError, "needs attempted approach"):
            tasks.record_no_improvement(self.directory, "Alice", row["assignment_id"], "already best", "")
        tasks.record_no_improvement(self.directory, "Alice", row["assignment_id"], "simp did not shorten", "5 tactics before and after")
        state = tasks.load(self.directory)
        self.assertEqual(state["assignments"][row["assignment_id"]]["status"], "no_improvement")
        self.assertNotEqual(state["phase"], "complete")

    def test_refresh_invalidates_dependent_revisions_scores_and_verdict(self):
        self.baseline_and_round(dependencies=True)
        candidate = self.candidate()
        with tasks.transaction(self.directory) as state:
            state["review"] = {"verdict": {"approved": True}}
        refreshed = tasks.refresh_affected(self.directory, ["A.lean"], main_sha="new",
                                          integrated_task_id=self.chunks[0])
        self.assertEqual(refreshed["tasks"][self.chunks[1]]["revision"], 1)
        self.assertEqual(refreshed["candidates"][candidate["candidate_id"]]["status"], "stale")
        self.assertEqual(refreshed["review"], {})
        self.assertEqual(refreshed["rounds"]["started"], 1)

    def test_integrated_candidate_and_refresh_are_atomic_and_replay_idempotent(self):
        self.baseline_and_round()
        candidate = self.candidate()
        kwargs = {"main_sha": "merged", "integrated_task_id": self.chunks[0],
                  "integrated_candidate_id": candidate["candidate_id"], "verification": {"passed": True}}
        state = tasks.refresh_affected(self.directory, ["A.lean"], **kwargs)
        self.assertEqual(state["candidates"][candidate["candidate_id"]]["status"], "merged")
        self.assertEqual(state["candidates"][candidate["candidate_id"]]["integrated_sha"], state["main_sha"])
        revisions = {tid: row["revision"] for tid, row in state["tasks"].items()}
        tasks.refresh_affected(self.directory, ["A.lean"], **kwargs)
        self.assertEqual(revisions, {tid: row["revision"] for tid, row in tasks.load(self.directory)["tasks"].items()})
        with self.assertRaisesRegex(ValueError, "conflicts with journal"):
            tasks.refresh_affected(self.directory, ["A.lean"], **{**kwargs, "main_sha": "different"})

    def test_group_request_preserves_history_and_requires_worker_closure(self):
        self.baseline_and_round()
        assignment = self.assignment()
        request = tasks.request_scope(self.directory, "Alice", self.chunks[0], [self.chunks[1]], [],
                                      "shared proof helper", "Both transformations touch the same helper")
        with self.assertRaisesRegex(ValueError, "close affected workers"):
            tasks.apply_scope_request(self.directory, request["request_id"])
        candidate = tasks.submit_candidate(self.directory, "Alice", assignment["assignment_id"], "partial proposal")
        tasks.apply_scope_request(self.directory, request["request_id"])
        state = tasks.load(self.directory)
        self.assertEqual(state["tasks"][self.chunks[1]]["status"], "grouped")
        self.assertEqual(state["tasks"][self.chunks[0]]["chunk_ids"], sorted(self.chunks))
        self.assertEqual(state["candidates"][candidate["candidate_id"]]["status"], "stale")
        self.assertEqual(state["rounds"]["started"], 1)
        tasks.refresh_affected(self.directory, ["A.lean"], main_sha="new")
        self.assertEqual(tasks.load(self.directory)["tasks"][self.chunks[1]]["status"], "grouped")

    def test_group_request_cannot_expand_selected_scope(self):
        self.baseline_and_round()
        request = tasks.request_scope(self.directory, "Alice", self.chunks[0], [], ["Unselected.lean"],
                                      "need edits", "requested outside known selected files")
        with self.assertRaisesRegex(ValueError, "widen the selected file scope"):
            tasks.apply_scope_request(self.directory, request["request_id"])

    def review_snapshot(self):
        snapshot = seal({"snapshot_id": "review-1", "main_sha": "base", "metric_sha256": self.metric["sha256"],
                         "passed": True, "config_revision": 0})
        with tasks.transaction(self.directory) as state:
            state["review"] = {"reviewer": "Alice", "snapshot": snapshot}
        forum.configure(self.directory, self.root, "critic")
        return snapshot

    def test_only_configured_primary_reviews_exact_snapshot(self):
        self.baseline_and_round()
        self.candidate("Alice")
        snapshot = self.review_snapshot()
        with self.assertRaisesRegex(ValueError, "configured primary"):
            forum.submit_optimization_verdict("Bob", snapshot["snapshot_id"], True, "looks good")
        result = forum.submit_optimization_verdict("Alice", snapshot["snapshot_id"], True, "same statement, current checked improvement")
        self.assertEqual(result["snapshot_sha256"], snapshot["sha256"])
        with tasks.transaction(self.directory) as state: state["main_sha"] = "different"
        with self.assertRaisesRegex(ValueError, "current source"):
            forum.submit_optimization_verdict("Alice", snapshot["snapshot_id"], True, "old review")

    def test_review_cannot_approve_after_requesting_fixes(self):
        self.baseline_and_round()
        snapshot = self.review_snapshot()
        forum.request_review_repair("Alice", snapshot["snapshot_id"], [self.chunks[0]], "statement explanation insufficient")
        with self.assertRaisesRegex(ValueError, "requested repairs"):
            forum.submit_optimization_verdict("Alice", snapshot["snapshot_id"], True, "ignore finding")
        verdict = forum.submit_optimization_verdict("Alice", snapshot["snapshot_id"], False,
                                                    "repair through normal path", [self.chunks[0]])
        self.assertEqual(verdict["reopen_tasks"], [self.chunks[0]])

    def test_tampered_or_failed_snapshot_cannot_be_approved(self):
        self.baseline_and_round()
        snapshot = self.review_snapshot()
        with tasks.transaction(self.directory) as state:
            state["review"]["snapshot"]["passed"] = False
        with self.assertRaisesRegex(ValueError, "not intact"):
            forum.submit_optimization_verdict("Alice", snapshot["snapshot_id"], True, "ignore tamper")

    def test_no_improvement_review_is_not_success(self):
        self.baseline_and_round()
        snapshot = self.review_snapshot()
        snapshot.update(passed=False, issues=[{"kind": "no_improvement_found"}],
                        comparisons={cid: {"improved": False, "regressed": False} for cid in self.chunks})
        snapshot["sha256"] = tasks.digest({k: v for k, v in snapshot.items() if k != "sha256"})
        with tasks.transaction(self.directory) as state:
            state["review"]["snapshot"] = snapshot
            for task in state["tasks"].values(): task["status"] = "no_improvement"
        result = forum.submit_optimization_verdict("Alice", snapshot["snapshot_id"], False,
            "Finite attempted strategies did not improve the recorded metric; not global optimality",
            no_improvement_found=True)
        self.assertFalse(result["approved"])
        self.assertEqual(result["verdict"], "no_improvement")
        self.assertNotEqual(tasks.load(self.directory)["phase"], "complete")

    def test_no_improvement_verdict_rejects_other_unresolved_failures(self):
        self.baseline_and_round()
        snapshot = self.review_snapshot()
        snapshot.update(passed=False, issues=[{"kind": "no_improvement_found"}, {"kind": "required_build_failed"}])
        snapshot["sha256"] = tasks.digest({k: v for k, v in snapshot.items() if k != "sha256"})
        with tasks.transaction(self.directory) as state:
            state["review"]["snapshot"] = snapshot
            for task in state["tasks"].values(): task["status"] = "no_improvement"
        with self.assertRaisesRegex(ValueError, "non-regressing evidence"):
            forum.submit_optimization_verdict("Alice", snapshot["snapshot_id"], False, "does not compile",
                                              no_improvement_found=True)

    def test_measurements_preserve_provenance_and_method(self):
        self.baseline_and_round()
        identity = seal({"main_sha": "base", "files": {"A.lean": "current"}, "config": {}})
        with patch("unity.optimize.optimize_verification.file_identity", return_value=identity):
            row = forum.record_current_measurement("Bob", self.chunks[0], 3, self.method, "three actual tactics")
            self.assertEqual(row["evidence_kind"], "agent_judged")
            self.assertEqual(row["source_sha256"], identity["sha256"])
            with self.assertRaisesRegex(ValueError, "original measurement method"):
                forum.record_current_measurement("Bob", self.chunks[0], 3,
                                                 {"description": "count lines instead"}, "three lines")

    def test_comparison_judgments_retained_separately_from_measurements(self):
        self.baseline_and_round()
        identity = seal({"main_sha": "base", "files": {"A.lean": "current"}, "config": {}})
        judgment = {"improved": True, "reason": "The user-defined qualitative rubric prefers direct structure"}
        with patch("unity.optimize.optimize_verification.file_identity", return_value=identity):
            forum.record_current_measurement("Bob", self.chunks[0], 3, self.method, "three actual tactics",
                                               comparison_judgment=judgment)
            with self.assertRaisesRegex(ValueError, "comparison judgment"):
                forum.record_current_measurement("Bob", self.chunks[0], 3, self.method, "evidence",
                                                   comparison_judgment={"improved": True})
        state = tasks.load(self.directory)
        self.assertEqual(state["advisory_current_measurements"][self.chunks[0]][-1]["comparison_judgment"], judgment)
        self.assertNotIn(self.chunks[0], state.get("judgments", {}))

    def scoring_request(self, methods=None):
        tree = self.temp / "score-view"
        tree.mkdir(exist_ok=True)
        return tasks.begin_scoring_request(self.directory, author="Bob", worktree=tree,
            source_identity=self.identity, subjects=self.chunks, original_methods=methods or {},
            metric_sha256=self.metric["sha256"], build_ref={"passed": True})

    def test_scoring_reports_are_bound_raw_judgments_not_authoritative_maps(self):
        self.baseline_and_round()
        before = tasks.load(self.directory)
        request = self.scoring_request({cid: self.method for cid in self.chunks})
        for cid in self.chunks:
            row = tasks.record_score_report(self.directory, "Bob", request["request_id"], cid,
                3, self.method, "Counted the exact source")
            self.assertEqual(row["evidence_kind"], "agent_judged")
            self.assertNotIn("sha256", row)
        closed = tasks.close_scoring_request(self.directory, request["request_id"], "complete")
        self.assertEqual(closed["status"], "complete")
        after = tasks.load(self.directory)
        for key in ("baseline", "baseline_measurements", "measurements", "phase", "rounds", "tasks"):
            self.assertEqual(after[key], before[key])

    def test_scoring_reports_reject_wrong_author_subject_method_and_source(self):
        request = self.scoring_request({cid: self.method for cid in self.chunks})
        args = (self.directory, "Bob", request["request_id"], self.chunks[0], 3, self.method, "Exact count")
        before = (self.directory / tasks.STATE_FILE).read_bytes()
        for replacement, message in (({1: "Alice"}, "owned"), ({3: "unknown"}, "outside"),
                                     ({5: {"description": "Different method"}}, "original measurement method")):
            changed = list(args)
            for index, value in replacement.items(): changed[index] = value
            with self.assertRaisesRegex(ValueError, message):
                tasks.record_score_report(*changed)
        changed_identity = seal({"main_sha": "base", "files": {"A.lean": "changed"}, "config": {}})
        for identities in ([changed_identity], [self.identity, changed_identity]):
            with patch.object(verification, "file_identity", side_effect=identities):
                with self.assertRaisesRegex(ValueError, "source changed"):
                    tasks.record_score_report(*args)
        self.assertEqual((self.directory / tasks.STATE_FILE).read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "missing subject reports"):
            tasks.close_scoring_request(self.directory, request["request_id"], "complete")
        tasks.close_scoring_request(self.directory, request["request_id"], "blocked", "No complete report")
        with self.assertRaisesRegex(ValueError, "live scoring request"):
            tasks.record_score_report(*args)

    def test_scoring_request_requires_private_bound_snapshot(self):
        with self.assertRaisesRegex(ValueError, "private source view"):
            tasks.begin_scoring_request(self.directory, author="Bob", worktree=self.root,
                source_identity=self.identity, subjects=self.chunks, original_methods={})
        request = self.scoring_request()
        with self.assertRaisesRegex(ValueError, "already has a running"):
            self.scoring_request()
        forum.configure(self.directory, self.root, "optimizing", author="Bob")
        with self.assertRaisesRegex(ValueError, "running bound request"):
            forum.scoring_request()
        with patch.dict(os.environ, {"UNITY_OPTIMIZE_SCORE_REQUEST_ID": request["request_id"],
                                    "UNITY_OPTIMIZE_WORKTREE": request["root"]}):
            self.assertEqual(forum.scoring_request()["request_id"], request["request_id"])
            for mutation in (lambda: forum.record_current_measurement("Bob", self.chunks[0], 3,
                                self.method, "Unauthorized publication"),
                             lambda: forum.register_strategy("Bob", self.chunks[0], "edit", "edit")):
                with self.assertRaisesRegex(ValueError, "read-only"):
                    mutation()
            names = {tool.__name__ for tool in forum.SCORE_TOOLS}
            self.assertTrue({"scoring_request", "submit_score_report", "report_obstacle"} <= names)
            self.assertFalse({"record_current_measurement", "submit_candidate", "measure_candidate",
                              "submit_baseline_measurement", "register_strategy"} & names)

    def test_worker_baseline_advice_cannot_publish_verified_baseline(self):
        self.plan()
        before = tasks.load(self.directory)
        forum.record_measurement("Bob", self.chunks[0], 3, self.method, "Optional count", baseline=True)
        after = tasks.load(self.directory)
        self.assertEqual(after["baseline_measurements"], before["baseline_measurements"])
        self.assertEqual(after["baseline"], before["baseline"])
        self.assertEqual(after["advisory_baseline_measurements"][self.chunks[0]][0]["author"], "Bob")
        records = {cid: metrics.record_measurement(self.metric, subject=cid, raw_value=3,
            source_identity=self.identity, method=self.method, evidence="Verified snapshot assessment")
            for cid in self.chunks}
        with self.assertRaisesRegex(ValueError, "every selected subject"):
            tasks.install_verified_baseline_measurements(self.directory, {})
        tasks.install_verified_baseline_measurements(self.directory, records)
        tasks.seal_baseline(self.directory)
        sealed_before = tasks.load(self.directory)["baseline"]
        with self.assertRaisesRegex(ValueError, "unsealed"):
            tasks.install_verified_baseline_measurements(self.directory, records)
        self.assertEqual(tasks.load(self.directory)["baseline"], sealed_before)


if __name__ == "__main__":
    unittest.main()
