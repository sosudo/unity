"""Use fixed references, independent findings and local Lean builds. Do not contact a provider."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_bump_preservation as migration
import test_measure_lean as fixture
from unity import benchmark as b
from unity.core import validation as v


def target(kind="theorem"):
    return dict(id="T", kind=kind, module="Example", name="Example.target", type="∀ n : Nat, n = n")


PROTECTED = dict(id="P", kind="protected", module="Example", name="helper")
REVIEW = dict(id="R", kind="review", expected="fail")
SCORE = dict(id="S", kind="score", direction="lower", baseline=100)


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.directory / "project"
        self.root.mkdir()
        self.ref = self.directory / "reference"
        self.file = self.directory / "findings"
        self.original = "a" * 40
        self.final = "b" * 40

    def prepare(self, command, items, **extra):
        self.reference = dict(command=command, revision=self.original, selection={}, items=items, **extra)
        self.ref.write_text(json.dumps(self.reference))
        self.digest = v._digest(self.ref.read_bytes())
        self.request = dict(command=command, outcome="completed", selection={}, initial=dict(revision=self.original),
                            final=dict(revision=self.final, result=dict(approved=True)),
                            publication=dict(reference_sha256=self.digest))
        return self.reference

    def external(self, *items, **fields):
        self.file.write_text(json.dumps(dict(dict(reference_sha256=self.digest, revision=self.final,
                                                 items=items), **fields)))

    def result(self):
        return b.check(self.root, self.request, self.ref, self.file)

    def test_incomplete_or_ambiguous_references_are_rejected_without_starting_a_checker(self):
        ref = self.prepare("prove", [target()])
        with patch.object(b.subprocess, "check_output", side_effect=AssertionError):
            for change in (dict(command="solve"), dict(revision="main"), dict(selection=[]), dict(items=[]),
                           dict(items=[REVIEW]), dict(items=[target(), target()]),
                           dict(items=[target(), dict(target(), id="other")]), dict(items=[dict(target(), type="")]),
                           dict(modules=["../Other"]), dict(items=[dict(target(), name="n\nrun_meta")]),
                           dict(libraries=["unchecked"]), dict(items=[dict(target(), other=True)])):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    b.requirements("prove", dict(ref, **change))
            for command, incomplete in (("optimize", [SCORE]), ("bump", [dict(id="M", kind="module", module="Main")]),
                                        ("formalize", [target()]), ("verify", [target("property")]),
                                        ("autoformalize", [target()]), ("solve", [target()])):
                with self.subTest(command=command), self.assertRaises(ValueError):
                    b.requirements(command, dict(ref, command=command, items=incomplete))

    def test_the_selection_revision_and_exact_reference_bytes_must_match(self):
        self.prepare("prove", [target()])
        with patch.object(b, "_lean", side_effect=AssertionError):
            for change in (dict(selection={"targets": "All"}), dict(initial=dict(revision=self.final)),
                           dict(outcome="returned"), dict(final=dict(revision=self.final, result=dict(approved=False))),
                           dict(publication=dict(reference_sha256="0" * 64))):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    b.check(self.root, dict(self.request, **change), self.ref)
            self.ref.write_text(self.ref.read_text() + "\n")
            with self.assertRaises(ValueError):
                self.result()

    def test_machine_and_expert_evidence_are_both_required(self):
        for command, kind in (("solve", "expert"), ("autoformalize", "expert"), ("verify", "correspondence")):
            with self.subTest(command=command), patch.object(b, "_lean", return_value={"T": "pass"}):
                item = dict(id="E", kind=kind)
                self.prepare(command, [target("property" if command == "verify" else "theorem"), item])
                finding = dict(item, reviewer="reviewer", reason="Private details", status="pass")
                for changes in (dict(revision=self.original), dict(reference_sha256="f" * 64), dict(items=[]),
                                dict(items=[finding, finding]), dict(items=[dict(finding, reason="")]),
                                dict(items=[dict(finding, kind="score")]), dict(items=[dict(finding, id="T")])):
                    self.external(finding, **changes)
                    self.assertEqual(self.result()["status"], "unknown")
                self.external(finding)
                self.assertEqual(self.result()["status"], "pass")
                self.assertNotIn("Private details", str(self.result()))
                self.external(dict(finding, status="fail"))
                self.assertEqual(self.result()["status"], "fail")
                self.external(finding)
                with patch.object(b, "_lean", return_value={"T": "fail"}):
                    self.assertEqual(self.result()["status"], "fail")

    def test_calibration_does_not_change_the_result(self):
        self.prepare("prove", [target(), REVIEW])
        with patch.object(b, "_lean", return_value={"T": "pass"}):
            for actual in ("unknown", "pass", "fail"):
                self.external(dict(id="R", kind="review", status=actual))
                result = self.result()
                self.assertEqual(result["status"], "pass")
                self.assertEqual(result["items"][1], dict(REVIEW, actual=actual, status=actual))

    def test_changed_evidence_bytes_cannot_supply_a_pass(self):
        self.prepare("optimize", [PROTECTED, SCORE])
        self.external(dict(id="S", kind="score", candidate=1, status="pass"))
        self.request["publication"]["evidence_sha256"] = v._digest(self.file.read_bytes())
        with patch.object(b, "_lean", return_value={"P": "pass"}):
            self.assertEqual(self.result()["status"], "pass")
            self.file.write_text(self.file.read_text() + "\n")
            self.assertEqual(self.result()["status"], "unknown")

    def test_an_independent_score_must_improve_in_the_declared_direction(self):
        with patch.object(b, "_lean", return_value={"P": "pass"}):
            for direction, candidate, expected in (("lower", 99, "pass"), ("lower", 100, "fail"),
                    ("higher", 101, "pass"), ("higher", 99, "fail"), ("lower", True, "unknown"),
                    ("lower", float("nan"), "unknown"), ("lower", "10", "unknown")):
                self.prepare("optimize", [PROTECTED, dict(SCORE, direction=direction)])
                self.external(dict(id="S", kind="score", candidate=candidate, status="pass"))
                self.assertEqual(self.result()["status"], expected)

    def test_reference_and_libraries_must_come_from_outside_the_project(self):
        self.prepare("prove", [target()])
        path = self.root / "local"
        path.write_bytes(self.ref.read_bytes())
        with self.assertRaises(ValueError):
            b.check(self.root, self.request, path)
        lib = self.directory / "lib"
        lib.mkdir()
        ref = dict(libraries=[dict(path=str(lib), sha256=v._tree(lib))])
        self.assertEqual(b._libraries(ref, self.root), [str(lib)])
        (lib / "new.olean").write_bytes(b"new")
        with self.assertRaises(ValueError):
            b._libraries(ref, self.root)


@unittest.skipUnless(fixture.LEAN, "Requires a local Lean 4 toolchain")
class InstalledBenchmarkTests(unittest.TestCase):
    prepare = ReferenceTests.prepare
    external = ReferenceTests.external

    def setUp(self):
        self.case = fixture.LeanValidatorTests()
        self.case.addCleanup = self.addCleanup
        self.case.setUp()
        self.root = self.case.root.resolve()
        self.ref, self.file = self.root.parent / "ref", self.root.parent / "findings"
        self.original = self.case.commit("def helper := 4\ntheorem Example.target (n : Nat) : n = n := by sorry")
        self.final = self.case.commit("def helper := 4\ntheorem Example.target (n : Nat) : n = n := rfl")
        (self.root / ".unity").mkdir()
        (self.root / ".unity/UNITY.md").write_text("Test")

    def cli(self):
        raw = json.dumps(self.request).encode()
        result = json.loads(subprocess.check_output([sys.executable, "-I", b.__file__, self.ref,
                            "--evidence", self.file], cwd=self.root, input=raw, timeout=120))
        self.assertEqual(result["request_sha256"], v._digest(raw))
        return result

    def test_theorem_equality_trust_and_legacy_interface(self):
        self.prepare("prove", [target()])
        result = self.cli()
        self.assertEqual(result["items"], [dict(id="T", kind="theorem", status="pass")])
        self.request.pop("publication")
        self.assertEqual(set(self.cli()), {"status", "scope", "request_sha256"})
        self.prepare("prove", [dict(target(), type="True")])
        self.assertEqual(self.cli()["status"], "fail")
        self.final = self.case.commit("axiom A : False\ntheorem Example.target (n : Nat) : n = n := A.elim")
        self.prepare("prove", [target()])
        self.assertEqual(self.cli()["status"], "fail")
        self.case.source.write_text("uncommitted")
        self.assertEqual(self.cli()["status"], "unknown")

    def test_protected_declarations_are_checked_against_the_original_commit(self):
        self.prepare("formalize", [target(), PROTECTED])
        self.assertEqual(self.cli()["status"], "pass")
        self.final = self.case.commit("def helper := 5\ntheorem Example.target (n : Nat) : n = n := rfl")
        self.prepare("formalize", [target(), PROTECTED])
        result = self.cli()
        self.assertEqual([i["status"] for i in result["items"]], ["pass", "fail"])
        self.final = self.case.commit("theorem Example.target (n : Nat) : n = n := rfl")
        self.prepare("formalize", [target(), PROTECTED])
        self.assertEqual(self.cli()["status"], "fail")

    def test_the_hidden_consumer_must_use_the_project_and_have_the_recorded_bytes(self):
        path = self.root.parent / "consumer.lean"
        for content, expected in (("import Example\ndef answer := helper", "pass"),
                                  ("import Example\ndef answer := unrelated", "fail"),
                                  ("import Example\ndef answer := 4", "unknown")):
            path.write_text(content + "\n")
            self.prepare("create", [dict(id="C", kind="consumer", path=str(path),
                         sha256=v._digest(path.read_bytes()))], modules=["Example"])
            self.assertEqual(self.cli()["status"], expected)
        path.write_text("import Example\ndef got := helper")
        self.assertEqual(self.cli()["status"], "unknown")


class InstalledMigrationTests(migration.BumpFixture, unittest.TestCase):
    def test_bump_needs_both_preservation_and_a_downstream_result(self):
        self.migration("def x := 1\n", "def x := 1\n")
        reference = dict(command="bump", revision=self.request["initial"]["revision"], selection=self.request["selection"],
                         items=[dict(id="M", kind="module", module="Fixture"), dict(id="D", kind="downstream")])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "reference"
            path.write_text(json.dumps(reference))
            evidence = path.with_name("evidence")
            with patch.object(b.check_bump, "compare", return_value={
                    "modules": {"Fixture": {"checks": {"declarations": "pass", "types": "pass",
                                                      "definitions": "pass", "axioms": "pass"}}}}):
                self.assertEqual(b.check(self.root, self.request, path)["status"], "unknown")
                evidence.write_text(json.dumps(dict(reference_sha256=v._digest(path.read_bytes()),
                    revision=self.request["final"]["revision"],
                    items=[dict(id="D", kind="downstream", reviewer="checker", reason="verified", status="pass")])))
                self.assertEqual(b.check(self.root, self.request, path, evidence)["status"], "pass")
