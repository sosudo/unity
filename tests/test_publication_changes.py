"""Check the response to ten changes. Run this file to get a JSON report."""

import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from unity import measure, prove
from unity.core import impact, validation


class Changes(unittest.TestCase):
    """Compare the prediction or recovery result with the specified result."""

    def fixture(self, cls):
        """Use the same files and cleanup procedure as the original test."""
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        return case

    def toolchain(self, version):
        """Use a local Lean installation. Do not download a toolchain."""
        tools = Path.home() / f".elan/toolchains/leanprover--lean4---v{version}/bin"
        if not all((tools / name).is_file() for name in ("lean", "lake")):
            self.skipTest(f"Lean {version} is not installed.")
        self.enterContext(patch.dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"]))

    def recheck(self, before, after, version="4.28.0"):
        """Run all original Prove checks on both revisions. Then read the prediction."""
        import test_independent_validation as original

        self.toolchain("4.28.0")
        case = self.fixture(original.ValidationTests)
        root = case.root
        (root / "lakefile.toml").write_text(
            'name = "Fixture"\n[[lean_lib]]\nname = "Target"\n[[lean_lib]]\nname = "Other"\n')
        other = root / "Other.lean"
        other.write_text(before)
        kernel, _ = prove.prove_contract.inspect(root)
        targets = {}
        for name in ("target", "other"):
            file = name.title() + ".lean"
            contract = prove.prove_contract.freeze_contract(kernel[name]["contract"], name)
            targets[name] = dict(file=file, dependencies=[], dependency_files=[file],
                                 type_contract=contract, status="solved")
        for changed, text in enumerate((before, after)):
            other.write_text(text)
            if changed and version != "4.28.0":
                self.toolchain(version)
                (root / "lean-toolchain").write_text(f"leanprover/lean4:v{version}\n")
                self.assertEqual(measure.report(root, "prove")["evidence_status"], "stale")
            targets["other"]["dependencies"] = ["target"] if text.startswith("import Target") else []
            case.git("add", "Other.lean", "lakefile.toml", "lake-manifest.json", "lean-toolchain")
            case.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "Proof")
            case.revision = validation.snapshot(root, "prove")["revision"]
            with measure.record("prove", root, {"continue_": bool(changed)}):
                case.request()
                original.save(case.unity / "forum/prove-state.json", dict(
                    main_sha=case.revision, dependency_base=case.revision, declarations=targets))
                prove.prove_contract.verify_final(root, targets)
        report = measure.report(root, "prove")
        delta, = report["impact"]["comparisons"]
        self.observations = {
            "prediction": {k: v for k, v in delta.items() if k != "invocation_id"},
            "checks": [dict(files_sha256=row["final"]["files_sha256"],
                            results=row["dependencies"]["observations"]) for row in report["invocations"]],
        }
        self.assertNotEqual(delta["comparison"], "disagreement", delta)
        for row in report["invocations"]:
            evidence = row["dependencies"]
            if not evidence["receipt"] or set(evidence["observations"]) != set(evidence["tasks"]):
                self.skipTest("Lean did not record all observations.")
        if delta.get("unaffected"):
            if delta.get("compared") != len(delta["unaffected"]):
                self.skipTest("The comparison lacks a full set of observations.")
            self.assertEqual(delta["comparison"], "match")
        return delta

    def test_unrelated_proof(self):
        """Change one proof. Check the result for the other target."""
        delta = self.recheck("theorem other : True := trivial\n",
                             "theorem other : True := by exact True.intro\n")
        self.assertEqual(delta["affected"], [impact.digest(["task", "other"])])
        self.assertEqual(delta["unaffected"], [impact.digest(["task", "target"])])

    def test_source_assumption(self):
        """Add a condition to the reviewed statement. Check the approval again."""
        import test_autoformalize_manifest_runtime as original

        case = self.fixture(original.ManifestRuntimePersistedIntegrationTests)
        case.adopt_alpha_fixture(align=True)
        reviews = original.runtime.autoformalize_representation
        state = case.current()
        approved = reviews.current_representation_review(state, "alpha")
        self.assertEqual(approved["status"], "aligned")
        original.runtime.require_source_matches(case.paths, state)
        changed = "If n is positive, Alpha holds."
        case.source_file.write_text(changed + " Beta follows from Alpha.\n")
        with self.assertRaisesRegex(ValueError, "sources or UNITY.md changed"):
            original.runtime.require_source_matches(case.paths, state)
        state["formalization"]["spec"]["anchors"][0]["excerpt"] = changed
        self.assertIsNone(reviews.current_representation_review(state, "alpha"))
        self.observations = dict(before=approved["input_sha256"],
                                 after=reviews.representation_review_input(state, "alpha")["input_sha256"])
        self.assertNotEqual(self.observations["before"], self.observations["after"])

    def test_toolchain(self):
        """Change the toolchain. Require a full check and compile each file again."""
        proof = "theorem other : True := trivial\n"
        delta = self.recheck(proof, proof, "4.34.1")
        self.assertEqual(delta["scope"], "full")
        self.assertIn("build", delta["reasons"])
        self.assertEqual(len(delta["affected"]), 2)

    def test_dependency_removed(self):
        """Remove an import. Check that the former consumer needs a new check."""
        delta = self.recheck("import Target\ntheorem other : True := target\n",
                             "theorem other : True := trivial\n")
        self.assertIn("requires", delta["reasons"])
        self.assertEqual(delta["affected"], [impact.digest(["task", "other"])])


# Each row names one change, its scope, and one complete test.
CASES = {
    "unrelated_proof": (
        "Prove checks both targets with Lean. The other target keeps the same result.",
        "test_publication_changes.Changes.test_unrelated_proof"),
    "referenced_definition": (
        "Prove checks the original type with Lean and rejects the new definition.",
        "test_prove_module_identity.ProveModuleIdentityTests."
        "test_same_module_definition_cannot_change_the_original_goal"),
    "instance": (
        "Formalize builds the project with Lean. The final check detects a change in a dependent module.",
        "test_formalize_delta_native.InstalledLeanDeltaTests."
        "test_append_instance_rechecks_unchanged_downstream_elaboration"),
    "source_assumption": (
        "Autoformalize cancels the prior approval for the statement. The review uses test data.",
        "test_publication_changes.Changes.test_source_assumption"),
    "toolchain": (
        "Prove requests a full check. The test compiles all files with Lean 4.28.0 and 4.34.1.",
        "test_publication_changes.Changes.test_toolchain"),
    "metric": (
        "Optimize rejects a comparison with the previous metric. The test simulates the compiler.",
        "test_optimize_metrics_verification.MetricsAndVerificationTests."
        "test_changed_metric_helpers_or_definition_block_verification"),
    "removed_dependency": (
        "Prove identifies the former consumer in the recorded dependency graph.",
        "test_publication_changes.Changes.test_dependency_removed"),
    "merge": (
        "Formalize restores the actual Git revision after an interruption. The test simulates Lean.",
        "test_formal_integration.FormalIntegrationTests."
        "test_cancellation_after_commit_leaves_a_recoverable_candidate"),
    "preparation": (
        "Bump completes preparation in the same Git target. The test simulates dependency and tool checks.",
        "test_bump_workflow_setup.PreparationTests.test_resume_finishes_interrupted_preparation_in_same_target"),
    "artifact": (
        "Solve, Formalize, Autoformalize and Optimize reject the changed artifact in a test record.",
        "test_independent_validation.ValidationTests.test_reports_require_the_original_artifact_bytes"),
}


def inputs():
    """Identify the source and test files. An archive can have no Git data."""
    root = Path(__file__).resolve().parents[1]
    tests = {p.name: validation._digest(p.read_bytes()) for p in (root / "tests").glob("*.py")}
    identity = dict(implementation_sha256=validation.implementation_sha256(), tests_sha256=impact.digest(tests))
    identity["input_sha256"] = impact.digest(identity)
    if (root / ".git").exists():
        git = subprocess.run(["git", "rev-parse", "HEAD", "HEAD^{tree}"], cwd=root, capture_output=True, text=True)
        if git.returncode == 0:
            identity["head"], identity["head_tree"] = git.stdout.splitlines()
    return identity, tests


def check(name, row=None):
    """Report a match only if one complete test ran without an error or a skip."""
    result = unittest.TestResult()
    suite = unittest.TestLoader().loadTestsFromName(name)
    test = next(iter(suite), None)
    suite.run(result)
    if row is not None and hasattr(test, "observations"):
        row["observations"] = test.observations
    if result.failures or result.unexpectedSuccesses:
        return "disagreement", result.failures[0][1].strip().splitlines()[-1] if result.failures else "Unexpected success."
    if result.errors or result.expectedFailures:
        return "unknown", (result.errors or result.expectedFailures)[0][1].strip().splitlines()[-1]
    if result.skipped:
        return "unknown", result.skipped[0][1]
    if result.testsRun != 1:
        return "unknown", "The test count differs from one."
    return "match", None


def report():
    """Run every check. Keep a disagreement visible if another check has no result."""
    before, tests = inputs()
    results = {}
    for change, (scope, name) in CASES.items():
        digest = tests.get(name.split(".")[0] + ".py")
        row = dict(scope=scope, test=name, test_file_sha256=digest)
        row["status"], row["reason"] = check(name, row) if digest else ("unknown", "The test file is missing.")
        results[change] = row
    after, _ = inputs()
    if before != after:
        for row in results.values():
            if row["status"] == "match":
                row.update(status="unknown", reason="The input files changed during the checks.")
    counts = {key: sum(row["status"] == key for row in results.values())
              for key in ("match", "disagreement", "unknown")}
    return dict(schema=1, inputs=before, final_inputs=after, counts=counts, changes=results)


class ChangeReportTests(unittest.TestCase):
    def test_all_ten_checks_are_distinct(self):
        self.assertEqual(len({name for scope, name in CASES.values()}), 10)
        for scope, name in CASES.values():
            loader = unittest.TestLoader()
            self.assertEqual(loader.loadTestsFromName(name).countTestCases(), 1)
            self.assertFalse(loader.errors)

    def test_missing_skipped_and_partial_checks_are_unknown(self):
        class Examples(unittest.TestCase):
            @unittest.skip("No compiler.")
            def test_skipped(self):
                pass

            def test_partial(self):
                with self.subTest():
                    self.skipTest("One check is missing.")

            def test_wrong(self):
                self.fail("The prediction is wrong.")

        self.assertEqual(check("absent_check.Absent.test_missing")[0], "unknown")
        for method, status in (("test_skipped", "unknown"), ("test_partial", "unknown"),
                               ("test_wrong", "disagreement")):
            suite = unittest.TestSuite([Examples(method)])
            with patch.object(unittest.TestLoader, "loadTestsFromName", return_value=suite):
                self.assertEqual(check(method)[0], status)

    def test_changed_inputs_cancel_matches_and_keep_disagreements(self):
        outcomes = [("disagreement", "Different results.")] + [("match", None)] * 9
        with patch(__name__ + ".inputs", side_effect=[inputs(), ({}, {})]), \
             patch(__name__ + ".check", side_effect=outcomes):
            self.assertEqual(report()["counts"], {"match": 0, "unknown": 9, "disagreement": 1})


if __name__ == "__main__":
    # Send output from Git, Lean and the tests to the error stream.
    with os.fdopen(os.dup(1), "w") as output:
        os.dup2(2, 1)
        data = report()
        print(json.dumps(data, indent=2), file=output)
        raise SystemExit(0 if data["counts"]["match"] == 10 else 1)
