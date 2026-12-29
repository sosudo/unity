"""Check the reasons for each task. Keep the machine observations separate."""

import json
import tempfile
import unittest
from pathlib import Path

from unity.core import impact, validation


def task(name):
    return impact.digest(["task", name])


class ImpactTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.dag = self.root / ".unity/dag.json"
        self.dag.parent.mkdir()
        self.rows = [dict(id="a", dependencies=[]), dict(id="b", dependencies=[{"chunk_id": "a"}])]
        self.dag.write_text(json.dumps({"chunks": self.rows}))
        (self.root / "lean-toolchain").write_text("toolchain")
        self.path = self.root / "A.lean"
        self.path.write_text("theorem a : True := by\n  trivial\n")
        (self.root / "B.lean").write_text("theorem b : True := trivial\n")
        self.state = dict(dependency_base="original", declarations={
            name: dict(file=name.upper() + ".lean", dependency_files=[name.upper() + ".lean"],
                       type_contract={"type": "private-contract"}, dependencies=[])
            for name in ("a", "b")})
        self.evidence = dict(implementation_sha256="version", requirement_sha256="goal",
                             review_sha256="review", sha256="evidence")

    def capture(self, command="prove", *, state=None, **inputs):
        fields = dict(command=command, files_sha256=validation._tree(self.root, project=True),
                      revision="original", toolchain_sha256="toolchain", source_sha256="source",
                      goal_sha256="goal", bump=None)
        fields.update(inputs)
        return impact.capture(fields, self.evidence, state=self.state if state is None else state,
                              target=self.root)

    def workflow(self, command, **options):
        files = {path.name: dict(sha256=validation._digest(path.read_bytes()), imports=[
            line[7:] for line in path.read_text().splitlines() if line.startswith("import ")])
            for path in self.root.glob("*.lean")}
        tasks = {name: dict(files=[name.upper() + ".lean"], dependencies=[]) for name in ("a", "b")}
        return self.capture(command, state=dict(files=files, tasks=tasks, **options))

    def formal(self):
        bindings = {k: [dict(declaration=k, file=k.upper() + ".lean")] for k in ("a", "b")}
        targets = {k: dict(fingerprint=k, meaning_dependencies=[], verification_dependencies=[])
                   for k in bindings}
        return dict(formal_tasks={k: dict(dependencies=[]) for k in bindings},
                    formalization=dict(contract=dict(bindings=bindings, targets=targets),
                                       requirements=[dict(id="r", tasks=["a"], text="original")],
                                       review_snapshot=dict(representation_reviews={
                                           k: dict(input_sha256=k) for k in bindings})),
                    representation_reviews={k: dict(status="aligned") for k in bindings})

    def test_lean_edits_distinguish_proof_statement_definition_and_context(self):
        original = self.capture()
        self.assertEqual(impact.predict(original, self.capture())["checks"], {task("a"): {}, task("b"): {}})
        for edit, reason in [
            ("theorem a : True := by\n  exact True.intro\n", "proof"),
            ("theorem a : False := by\n  trivial\n", "statement"),
            ("def a := 23\n", "computation"),
            ("@[simp] theorem a : True := trivial\n", "elaboration"),
            ("instance : Inhabited Nat := ⟨0⟩\n", "elaboration"),
            ("set_option autoImplicit false\n", "elaboration"),
            ('notation "private-name" => True\n', "elaboration"),
        ]:
            with self.subTest(edit=edit):
                self.path.write_text(edit)
                current = self.capture()
                report = impact.predict(original, current)
                self.assertIn("dependency." + reason, report["checks"][task("a")][reason])
                self.assertEqual(report["checks"][task("b")], {})
                self.assertNotIn("private-", json.dumps([current, report]))
                self.assertNotIn("A.lean", json.dumps(current))
                if reason == "proof":
                    self.assertEqual(set(report["checks"][task("a")]), {"proof", "review", "build"})

    def test_previous_and_new_edges_propagate_each_reason_to_indirect_consumers(self):
        tasks = self.state["declarations"]
        for name in ("c", "d", "e"):
            tasks[name] = dict(tasks["b"])
        tasks["b"]["dependencies"] = ["a"]
        tasks["d"]["dependencies"] = ["b", "c"]
        before = self.capture()
        tasks["a"]["accepted_candidate"] = "new"
        tasks["b"]["dependencies"] = []
        tasks["c"]["dependencies"] = ["a"]
        report = impact.predict(before, self.capture())
        checks = report["checks"]
        self.assertEqual(checks[task("a")]["proof"], ["proof"])
        self.assertEqual(checks[task("e")], {})
        for name in ("b", "c", "d"):
            self.assertIn("dependency.proof", checks[task(name)]["proof"])
        for name in ("b", "c"):
            self.assertIn("requires", checks[task(name)]["elaboration"])

    def test_binder_defaults_and_duplicate_reasons(self):
        self.path.write_text("theorem a (n : Nat := 1)\n  : True := trivial\n")
        before = self.capture()
        self.path.write_text("theorem a (n : Nat := 2)\n  : True := trivial\n")
        report = impact.predict(before, self.capture())
        self.assertIn("dependency.elaboration", report["checks"][task("a")]["statement"])
        state = self.formal()
        before = self.capture("solve", state=state)
        state["representation_reviews"]["a"]["status"] = "rejected"
        self.evidence["review_sha256"] = "changed"
        report = impact.predict(before, self.capture("solve", state=state))
        self.assertEqual(report["checks"][task("a")]["review"], ["review"])

    def test_workflows_follow_imports_through_files_without_tasks(self):
        self.path.write_text("import Middle\ntheorem a : True := trivial\n")
        (self.root / "Middle.lean").write_text("import Helper\n")
        helper = self.root / "Helper.lean"
        for command in ("bump", "optimize"):
            with self.subTest(command=command):
                helper.write_text("def value := 1\n")
                before = self.workflow(command)
                helper.write_text("def value := 2\n")
                report = impact.predict(before, self.workflow(command))
                self.assertIn("dependency.computation", report["checks"][task("a")]["proof"])
                self.assertNotIn("proof", report["checks"][task("b")])
                self.assertEqual(report["affected"], [task("a")])
        helper.write_text("import Unknown\n")
        report = impact.predict(before, self.workflow("optimize"))
        self.assertEqual(report["scope"], "full")
        self.assertIn("incomplete", report["checks"][task("b")]["measurement"])

    def test_formal_tasks_bind_meaning_requirements_review_and_proof(self):
        for command in ("solve", "autoformalize", "formalize"):
            for field in ("source", "statement", "proof", "computation", "review"):
                with self.subTest(command=command, field=field):
                    state = self.formal()
                    formal = state["formalization"]
                    before = self.capture(command, state=state)
                    target = formal["contract"]["targets"]["a"]
                    if field == "source":
                        formal["requirements"][0]["text"] = "revised"
                    elif field == "review":
                        state["representation_reviews"]["a"]["status"] = "rejected"
                    elif field == "statement":
                        target["fingerprint"] = "revised"
                    elif field == "proof":
                        state["formal_tasks"]["a"]["informal_proof"] = "revised"
                    else:
                        target["meaning_dependencies"] = ["external"]
                    report = impact.predict(before, self.capture(command, state=state))
                    self.assertEqual(report["checks"][task("a")][field], [field])
                    self.assertEqual(report["checks"][task("b")], {})

    def test_primary_reviews_retain_full_checks_and_follow_chunk_references(self):
        for command in ("create", "verify"):
            with self.subTest(command=command):
                before = self.capture(command, state={})
                self.rows[0]["statement"] = command
                self.dag.write_text(json.dumps({"chunks": self.rows}))
                report = impact.predict(before, self.capture(command, state={}))
                self.assertEqual(report["scope"], "full")
                self.assertIn("incomplete", report["checks"][task("a")]["review"])
                self.assertIn("dependency.statement", report["checks"][task("b")]["review"])

    def test_global_inputs_and_comparison_scope(self):
        before = self.capture()
        for key in ("source", "build"):
            with self.subTest(key=key):
                current = self.capture(source_sha256="new") if key == "source" else None
                if key == "build":
                    (self.root / "lean-toolchain").write_text("changed")
                    current = self.capture()
                report = impact.predict(before, current)
                self.assertEqual(report["scope"], "full")
                for checks in report["checks"].values():
                    self.assertIn(key, checks["statement"])
                    self.assertNotIn("measurement", checks)
        before = self.workflow("optimize", metric="length")
        current = self.workflow("optimize", metric="time")
        report = impact.predict(before, current)
        self.assertEqual(report["affected"], [])
        self.assertEqual(report["checks"][task("a")], {"measurement": ["measurement"], "review": ["measurement"]})
        self.evidence["review_sha256"] = "new"
        report = impact.predict(current, self.workflow("optimize", metric="time"))
        self.assertEqual(report["checks"][task("a")], {"review": ["review"]})

    def test_inventory_changes_and_uncertain_inputs_require_full_checks(self):
        before = self.capture()
        (self.root / "Unused.lean").write_text("")
        report = impact.predict(before, self.capture())
        self.assertEqual(report["scope"], "full")
        self.assertIn("inventory", report["checks"][task("b")]["source"])
        self.state["declarations"]["a"]["dependencies"] = ["missing"]
        incomplete = self.capture()
        report = impact.predict(incomplete, incomplete)
        self.assertEqual(report["scope"], "full")
        self.assertEqual(report["checks"][task("b")]["proof"], ["incomplete"])


class ReportTests(unittest.TestCase):
    def setUp(self):
        import test_independent_validation as existing

        self.fixture = existing.ValidationTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.save = existing.save
        self.root, self.unity = self.fixture.root, self.fixture.unity

    def test_public_report_retains_known_tasks_on_unavailable_or_changed_inputs(self):
        from unittest.mock import patch
        from unity import measure

        path = self.fixture.prove_inputs()
        with patch.object(measure, "_implementation", return_value={"files_sha256": "other"}):
            result = measure.report(self.root, "prove")
        self.assertEqual(result["evidence_status"], "stale")
        report = result["impact"]["current"]
        self.assertEqual(report["scope"], "full")
        self.assertEqual(report["checks"][task("Target")]["proof"], ["build"])
        (self.root / "Target.lean").write_text("theorem target : True := True.intro\n")
        report = measure.report(self.root, "prove")["impact"]["current"]
        self.assertIn("dependency.proof", report["checks"][task("Consumer")]["proof"])
        self.assertEqual(report["checks"][task("Other")], {})
        path.unlink()
        report = measure.report(self.root, "prove")["impact"]["current"]
        self.assertEqual(report["checks"][task("Consumer")]["proof"], ["unknown"])
        self.assertEqual(impact.full({}, "unknown")["checks"], {})

    def test_public_review_reports_keep_full_checks_for_both_primary_commands(self):
        from unity import measure
        from unity.config import Paths
        from unity.orchestrator import review_identity

        self.save(self.unity / "dag.json", {"chunks": [{"id": "t", "dependencies": []}]})
        self.save(self.unity / "finalized.json", {"finalized": True})
        self.save(self.unity / "verify-input.json", {"inputs": {}})
        for command, verdict in (("create", "created"), ("verify", "verified")):
            with self.subTest(command=command):
                with measure.record(command, self.root, {}):
                    self.fixture.mark(command)
                    critic = dict(approved=True, verdict=verdict)
                    self.save(self.unity / "critic.json", critic)
                    identity = review_identity(Paths.from_unity_dir(self.unity), command, critic)
                    self.save(self.unity / f"{command}-approval.json", dict(identity=identity))
                result = measure.report(self.root, command)
                self.assertEqual(result["evidence_status"], "current")
                self.assertEqual(result["impact"]["current"]["checks"][task("t")]["review"], ["incomplete"])

    def test_public_formal_reports_capture_proof_changes(self):
        from unity import measure

        for command in ("solve", "formalize", "autoformalize"):
            with self.subTest(command=command):
                forum = self.unity / "forum" / ("" if command == "solve" else command)
                path = forum / f"{command}-state.json"
                with measure.record(command, self.root, {}):
                    self.fixture.report(self.root, command)
                    state = json.loads(path.read_bytes())
                    state["formal_tasks"] = {"t": {"dependencies": []}}
                    state["formalization"]["contract"] = {
                        "bindings": {"t": [{"file": "Target.lean", "declaration": "target"}]},
                        "targets": {"target": {"meaning_dependencies": [], "verification_dependencies": []}}}
                    self.save(path, state)
                state["formal_tasks"]["t"]["informal_proof"] = "private-proof"
                self.save(path, state)
                report = measure.report(self.root, command)
                self.assertEqual(report["impact"]["current"]["checks"][task("t")]["proof"], ["proof"])
                self.assertNotIn("private-proof", json.dumps(report))

    def test_public_workflow_reports_use_the_selected_project(self):
        from unity import measure

        for command in ("optimize", "bump"):
            with self.subTest(command=command):
                run = command + "-abcdef123456"
                target = self.root
                with measure.record(command, self.root, {}):
                    if command == "bump":
                        target = self.unity / "bump" / run / "target"
                        self.fixture.git("worktree", "add", "-q", "--detach", str(target))
                        owner = dict(run_id=run, project_root=str(self.root), source_root=str(self.root),
                                     target_path=str(target))
                        self.save(self.unity / "bump/active.json", dict(owner, status="ready"))
                        self.save(target / ".unity/bump-origin.json", owner)
                        self.save(target / ".unity/bump/migration.json", dict(owner, target_root=str(target)))
                    self.fixture.report(target, command, run)
                    path = target / f".unity/forum/{command}/{command}-workflow.json"
                    state = json.loads(path.read_bytes())
                    sha = validation._digest((target / "Target.lean").read_bytes())
                    state.update(files={"Target.lean": {"sha256": sha, "imports": []}},
                                 tasks={"t": {"dependencies": [], "files": ["Target.lean"]}})
                    self.save(path, state)
                (target / "lean-toolchain").write_text("changed")
                report = measure.report(self.root, command)["impact"]["current"]
                self.assertIn("build", report["checks"][task("t")]["proof"])
