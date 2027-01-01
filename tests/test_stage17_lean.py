"""Check the explicit Lean reference against trusted local inputs. Do not contact providers."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_bump_preservation as migration
import test_stage13_benchmark as fixture
from unity import benchmark, check_bump
from unity.core import validation


THEOREM = dict(fixture.target(), level_params=["u"], type="∀ α : Type u, ∀ x : α, x = x")
DEFINITION = dict(id="d", kind="definition", module="Example", name="identity", level_params=["u"],
                  type="∀ α : Type u, α → α", value="fun _ x => x")
SOURCE = """theorem Example.target.{v} (α : Type v) (x : α) : x = x := rfl
def identity.{w} (β : Type w) (b : β) := b
"""


class ReferenceTests(unittest.TestCase):
    def test_definitions_cannot_replace_the_required_theorem_or_property(self):
        ref = dict(revision="a" * 40, selection={})
        for cmd in ("prove", "solve", "formalize", "autoformalize", "verify"):
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                benchmark.requirements(cmd, dict(ref, command=cmd, items=[DEFINITION]))
        for change in (dict(level_params="u"), dict(level_params=["u", "u"]), dict(level_params=["u.v"]),
                       dict(level_params=["u}\nrun_meta"]), dict(value=""), dict(type=None)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                benchmark.requirements("prove", dict(ref, command="prove", items=[THEOREM, dict(DEFINITION, **change)]))
        valid = benchmark.requirements("prove", dict(ref, command="prove", items=[THEOREM, DEFINITION]))
        self.assertEqual(valid, [dict(id="T", kind="theorem"), dict(id="d", kind="definition")])

    def test_bump_requires_both_library_lists_and_complete_downstream_identity(self):
        ref = dict(command="bump", revision="a"*40, selection={})
        module = dict(id="m", kind="module", module="Fixture")
        downstream = dict(id="d", kind="downstream")
        lib = dict(path="/saved", sha256="a"*64)
        for libs in ([lib], dict(original=[lib]), dict(original=[], target=["unchecked"]),
                     dict(original=[], target=[dict(lib, path="relative")]), dict(original=[], target=[dict(lib, sha256="")])):
            with self.subTest(libs=libs), self.assertRaises(ValueError):
                benchmark.requirements("bump", dict(ref, items=[module, downstream], libraries=libs))
        for item in (dict(path="/source"), dict(sha256="a"*64), dict(lib, path="relative")):
            with self.subTest(item=item), self.assertRaises(ValueError):
                benchmark.requirements("bump", dict(ref, items=[module, dict(downstream, **item)]))
        valid = benchmark.requirements("bump", dict(ref, items=[module, dict(downstream, **lib)],
                                                     libraries=dict(original=[lib], target=[])))
        self.assertEqual(valid[1], downstream)

    def test_shadow_project_modules_do_not_count_as_migrated_sources(self):
        inputs = dict(imported_modules=["Imported", "Project"],
                      compiled_modules=["/library/Imported.olean", "/build/Project.olean"])
        check_bump._check_imports(inputs, {"Project"}, Path("/build"))
        with self.assertRaises(ValueError):
            check_bump._check_imports(inputs, {"Imported", "Project"}, Path("/build"))


@unittest.skipUnless(fixture.fixture.LEAN, "Requires a local Lean 4 compiler")
class InstalledDeclarationTests(unittest.TestCase):
    def setUp(self):
        self.case = case = fixture.InstalledBenchmarkTests()
        case.addCleanup = self.addCleanup
        case.setUp()
        case.final = case.case.commit(SOURCE)

    def statuses(self, *items):
        self.case.prepare("prove", items)
        return [item["status"] for item in self.case.cli()["items"]]

    def test_parameter_names_can_change_but_the_universe_count_cannot(self):
        self.assertEqual(self.statuses(THEOREM, DEFINITION), ["pass", "pass"])
        self.assertEqual(self.statuses(dict(THEOREM, level_params=[], type="∀ α : Type, ∀ x : α, x = x")),
                         ["fail"])

    def test_type_value_and_declaration_kind_are_all_required(self):
        for definition in (dict(DEFINITION, type="∀ α : Type u, α → Nat", value="fun _ _ => 0"),
                           dict(DEFINITION, level_params=[], type="Nat", value="1")):
            with self.subTest(definition=definition):
                self.assertEqual(self.statuses(THEOREM, definition), ["pass", "fail"])
        self.case.final = self.case.case.commit("def Example.target : True := trivial\ndef identity := 2")
        self.assertEqual(self.statuses(dict(fixture.target(), type="True"),
                                      dict(DEFINITION, level_params=[], type="Nat", value="1")), ["fail", "fail"])

    def test_unsupported_axiom_cannot_supply_a_definition(self):
        self.case.final = self.case.case.commit(SOURCE.split("def identity")[0] +
                                                "axiom missing : True\ndef identity : True := missing")
        claimed = dict(DEFINITION, level_params=[], type="True", value="trivial")
        self.assertEqual(self.statuses(THEOREM, claimed), ["pass", "fail"])

    def test_project_cannot_import_the_checkers_expected_value(self):
        source = "import UnityReference\n" + SOURCE.replace(":= b", ":= unityExpected1 β b")
        self.case.final = self.case.case.commit(source)
        self.assertEqual(self.statuses(THEOREM, DEFINITION), ["unknown", "unknown"])
        self.case.case.ref.update(targets=[THEOREM], definitions=[DEFINITION])
        self.case.case.check("unknown", source.replace("unityExpected1", "expected1"))

    def test_standalone_checker_also_requires_a_theorem_and_each_definition(self):
        case = self.case.case
        case.request["final"]["revision"] = self.case.final
        case.ref.update(targets=[THEOREM], definitions=[DEFINITION])
        case.check("pass")
        case.ref["definitions"] = [dict(DEFINITION, value="fun _ x => x", level_params=["u", "u"])]
        case.check("unknown")
        case.ref["definitions"] = [dict(DEFINITION, type="Nat", value="1", level_params=[])]
        case.check("fail")
        case.ref["targets"] = []
        case.check("unknown")


class InstalledMigrationTests(migration.BumpFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        migration.InstalledPreservationTests.setUpClass()

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.reference = self.folder / "ref.json"
        self.findings = self.folder / "evidence.json"

    def consumer(self, key, body):
        path = self.folder / f"{key}.lean"
        path.write_text("import Fixture\n" + body + "\n")
        return dict(id=key, kind="downstream", path=str(path), sha256=validation._digest(path.read_bytes()))

    def check_reference(self, *tests, **extra):
        ref = dict(command="bump", revision=self.request["initial"]["revision"], selection=self.request["selection"],
                   items=[dict(id="m", kind="module", module="Fixture"), *tests], **extra)
        self.reference.write_bytes(validation._encode(ref))
        self.findings.write_bytes(validation._encode(dict(
            revision=self.request["final"]["revision"], reference_sha256=validation._digest(self.reference.read_bytes()),
            items=[dict(id=i["id"], kind="downstream", status="pass", reviewer="tester", reason="claimed")
                   for i in tests])))
        reply = benchmark.check(self.root, self.request, self.reference, self.findings)
        return {i["id"]: i["status"] for i in reply["items"]}

    def test_paired_build_rejects_a_break_despite_a_supplied_pass(self):
        self.migration("def x := 1\n", "def x := 2\n")
        before = validation.snapshot(self.root, "bump")
        result = self.check_reference(self.consumer("same", "def got := x"),
                                      self.consumer("break", "theorem checked : x = 1 := rfl"),
                                      self.consumer("bad_base", "theorem checked : x = 2 := rfl"),
                                      self.consumer("unused", "def got := 1"),
                                      self.consumer("axiom", "axiom fake : False\ntheorem checked : x = 1 := fake.elim"),
                                      self.consumer("missing", "import NotAvailable\ndef got := x"))
        self.assertEqual(result, dict(m="fail", same="pass", **{"break": "fail"}, bad_base="unknown",
                                      unused="unknown", axiom="unknown", missing="unknown"))
        self.assertEqual(validation.snapshot(self.root, "bump"), before)

    def test_each_revision_needs_its_own_library(self):
        source = "import Lib\ndef useLib := Lib.value\n"
        self.migration(source, source)
        home = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan"))
        libraries = {}
        for key, version in (("original", "4.28.0"), ("target", "4.34.1")):
            directory = self.folder / key
            directory.mkdir()
            (directory / "Lib.lean").write_text("def Lib.value := 3\n")
            lean = home / f"toolchains/leanprover--lean4---v{version}/bin/lean"
            subprocess.run([lean, "-o", "Lib.olean", "Lib.lean"], cwd=directory, check=True)
            libraries[key] = [dict(path=str(directory), sha256=validation._tree(directory))]
        test = self.consumer("d", "def got := useLib")
        self.assertEqual(self.check_reference(test, libraries=libraries), dict(m="pass", d="pass"))
        self.assertEqual(self.check_reference(test), dict(m="unknown", d="unknown"))
        (self.folder / "target/change").touch()
        with patch.object(check_bump, "compare", side_effect=AssertionError):
            self.assertEqual(self.check_reference(test, libraries=libraries), dict(m="unknown", d="unknown"))

    def test_missing_nested_target_import_cannot_establish_a_break(self):
        self.migration("def x := 1\n", "def x := 1\n")
        home = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan"))
        lean = home / "toolchains/leanprover--lean4---v4.28.0/bin/lean"
        original, target = self.folder / "old", self.folder / "new"
        for directory in (original, target):
            (directory / "Lib").mkdir(parents=True)
        (original / "Lib/Extra.lean").write_text("def extra := 3\n")
        subprocess.run([lean, "-o", "Lib/Extra.olean", "Lib/Extra.lean"], cwd=original, check=True)
        libraries = dict(original=[dict(path=str(original), sha256=validation._tree(original))],
                         target=[dict(path=str(target), sha256=validation._tree(target))])
        test = self.consumer("d", "import Lib.Extra\ndef got := x + extra")
        self.assertEqual(self.check_reference(test, libraries=libraries), dict(m="pass", d="unknown"))

    def test_changed_test_or_library_cannot_supply_a_pass(self):
        self.migration("def x := 1\n", "def x := 1\n")
        test = self.consumer("d", "def got := x")
        folder = self.folder / "original"
        folder.mkdir()
        libs = dict(original=[dict(path=str(folder), sha256=validation._tree(folder))], target=[])
        candidate = dict(modules={"Fixture": dict(checks=dict.fromkeys(check_bump._FIELDS, "pass"))},
                         downstream={"d": "pass"})

        def change(*args, **kwargs):
            Path(test["path"]).write_text("changed")
            return candidate

        with patch.object(check_bump, "compare", side_effect=change):
            self.assertEqual(self.check_reference(test), dict(m="pass", d="unknown"))
            self.assertEqual(self.check_reference(test), dict(m="pass", d="unknown"))
        with patch.object(check_bump, "compare", side_effect=lambda *a, **kw: (folder / "new").touch() or candidate):
            self.assertEqual(self.check_reference(test, libraries=libs), dict(m="unknown", d="unknown"))
