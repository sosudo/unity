"""Check the limits of software correspondence evidence without running the program."""

import hashlib
import json
import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from unity import cli, orchestrator as review
from unity.config import Paths


class CorrespondenceFixture:
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = Paths.from_unity_dir(self.root / ".unity")
        source = self.paths.unity / "source"
        source.mkdir(parents=True)
        self.files = {key: source / key for key in ("f.py", "tests.json")}
        self.files["f.py"].write_text("def f(x): return x")
        self.files["tests.json"].write_text("{}")
        self.op = dict(file="f.py", line=1, name="f", model="model", pre="pre", post="post",
                       semantics="impl", assumptions="Natural numbers")
        self.prop = dict(summary="The result is equal to the input.", source_files=["f.py"], operation=self.op)
        self.entry = dict(theorem="ok", assumptions="Natural numbers", rationale="The result is unchanged.",
                          kind="model_proof")
        self.cases = [{"input": 0, "program": 0, "model": 0, "category": "boundary"},
                      {"input": 1, "program": 1, "model": 1, "category": "typical"}]

    def graph(self, **changes):
        row = dict(id="p", dependencies=[], type="property", **self.prop)
        row["operation"] = {**self.op, **changes}
        (self.paths.unity / "dag.json").write_text(json.dumps({"chunks": [row]}))

    def trace(self, **changes):
        data = dict(program="f", model="model", assumptions=self.entry["assumptions"], cases=self.cases,
                    source_sha256=hashlib.sha256(self.files["f.py"].read_bytes()).hexdigest())
        self.files["tests.json"].write_text(json.dumps({**data, **changes}))


class VerificationLevels(CorrespondenceFixture, unittest.TestCase):
    def test_freeze_operation_identity_and_assumptions_on_continuation(self):
        self.graph()
        saved = review.verify_properties(self.paths, self.files)
        self.assertEqual(saved["p"]["operation"], self.op)
        for change in (dict(name="g"), dict(file="tests.json"), dict(line=True), dict(model="new"),
                       dict(post="weaker"), dict(assumptions="Only zero"), dict(semantics="model")):
            self.graph(**change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "properties changed"):
                review.verify_properties(self.paths, self.files, saved)

    def test_old_property_record_cannot_acquire_evidence_on_continuation(self):
        self.graph()
        saved = {"p": {key: value for key, value in self.prop.items() if key != "operation"}}
        for name in ("f", "g"):
            self.graph(name=name)
            actual = review.verify_properties(self.paths, self.files, saved)
            self.assertEqual(actual, saved)
            self.assertEqual(review._verify_level(self.files, actual["p"], self.entry, {})["level"], "V1")

    def test_counterexample_and_old_records_make_no_program_claim(self):
        self.assertIsNone(review._verify_level(self.files, self.prop,
            dict(self.entry, kind="counterexample", witness="f(0) = 1"), {})["level"])
        self.assertEqual(review._verify_level(self.files, {}, self.entry, {})["level"], "V1")

    def test_require_a_real_line_and_the_exact_name_and_assumptions(self):
        for change in (dict(file="../f.py"), dict(line=0), dict(line=True), dict(line=2), dict(name="ef"),
                       dict(name="absent"), dict(assumptions="Positive numbers")):
            result = review._verify_level(self.files, dict(self.prop, operation={**self.op, **change}),
                                          self.entry, {})
            self.assertEqual(result["level"], "V1")

    def test_recorded_inputs_must_match_the_supplied_trace(self):
        record = dict(self.entry, kind="tested", trace="tests.json", cases=self.cases)
        for change in (dict(program="g"), dict(model="alias"), dict(source_sha256="wrong"),
                       dict(assumptions="Positive numbers"), dict(cases=self.cases[:1]),
                       dict(cases=[dict(self.cases[0], input=False), self.cases[1]])):
            self.trace(**change)
            self.assertIsNone(review._trace(self.files, self.op, record))
        self.trace()
        self.assertIsNone(review._trace(self.files, self.op, dict(record, trace="../tests.json")))
        self.assertEqual(review._trace(self.files, self.op, record)["inputs"], 2)
        self.cases.append(dict(input=0, program=1, model=1))
        self.trace()
        self.assertIsNone(review._trace(self.files, self.op, record))

    def test_ambiguous_or_invalid_records_do_not_raise_the_level(self):
        self.trace()
        path = self.files["tests.json"]
        record = dict(self.entry, trace="tests.json", cases=self.cases)
        path.write_text('{"program":"other",' + path.read_text()[1:])
        self.assertIsNone(review._trace(self.files, self.op, record))
        self.cases[0]["input"] = float("nan")
        self.trace()
        self.assertIsNone(review._trace(self.files, self.op, record))

    def test_inconsistent_outputs_still_fail_before_lean(self):
        entry = dict(self.entry, kind="tested", cases=[dict(input=0, program=0, model=False)])
        with patch.object(cli.prove.prove_contract, "inspect") as inspect:
            with self.assertRaisesRegex(ValueError, "matching recorded"):
                review.verify_evidence(self.root, {"p": self.prop}, {"correspondence": {"p": entry}}, levels={})
            inspect.assert_not_called()


class InstalledCorrespondence(CorrespondenceFixture, unittest.IsolatedAsyncioTestCase):
    async def test_report_only_the_level_supported_by_the_checked_lean_types(self):
        tools = Path.home() / ".elan/toolchains/leanprover--lean4---v4.34.1/bin"
        if not (tools / "lake").is_file():
            self.skipTest("Lean 4.34.1 is not installed")
        self.trace()
        root, paths = self.root, self.paths
        self.enterContext(chdir(root))
        self.enterContext(patch.dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"]))
        paths.unity_md.write_text("Check the identity function.")
        (root / "lean-toolchain").write_text("leanprover/lean4:v4.34.1\n")
        (root / "lakefile.toml").write_text('name = "Example"\n[[lean_lib]]\nname = "Example"\n')
        (root / "Example.lean").write_text("""
def model (x : Nat) := x
def pre (x : Nat) := x ≤ 255
def post (x y : Nat) := x = y
def impl (x : Nat) := x
def alias (x : Nat) := model x
def copy (x : Nat) := alias x
def semantics (file assumptions : String) (x : Nat) :=
  if file = "def f(x): return x" ∧ assumptions = "Natural numbers" then x else 0
def ignored (_file _assumptions : String) (x : Nat) := x
def discard (file assumptions : String) (x : Nat) :=
  let _ := file
  let _ := assumptions
  x
theorem ok : (∀ x, pre x → post x (model x)) ∧ pre 1 ∧ ¬ post 1 2 :=
  ⟨fun _ _ => rfl, by unfold pre; decide, by unfold post; decide⟩
theorem plain (x : Nat) (_h : pre x) : post x (model x) := rfl
theorem unrelated : True := trivial
theorem weak : (∀ x, pre x → post x (model x)) ∧ pre 1 ∧ ¬ post 3 2 :=
  ⟨fun _ _ => rfl, by unfold pre; decide, by unfold post; decide⟩
theorem bridge (x : Nat) : model x = impl x := rfl
theorem circular (x : Nat) : model x = copy x := rfl
theorem narrow (x : Nat) (_h : x = 0) : model x = impl x := rfl
theorem full (x : Nat) (_h : pre x) :
    model x = semantics "def f(x): return x" "Natural numbers" x := by rfl
theorem unused (x : Nat) :
    model x = ignored "def f(x): return x" "Natural numbers" x := by rfl
theorem dead (x : Nat) :
    model x = discard "def f(x): return x" "Natural numbers" x := by rfl
""")
        cli.lake.build(root)  # Initialize the manifest before review.
        cases = dict(kind="tested", cases=self.cases, trace="tests.json")
        rows = [
            ("ok", {}, "V2"),
            ("ok", cases, "V3"),
            ("ok", dict(cases, trace="absent"), "V2"),
            ("plain", cases, "V2"),
            ("weak", cases, "V2"),
            ("unrelated", {}, "V1"),
            ("ok", dict(kind="proved", bridge="unrelated"), "V2"),
            ("ok", dict(kind="proved", bridge="narrow"), "V2"),
            ("ok", dict(kind="proved", bridge="circular"), "V2"),
            ("ok", dict(kind="proved", bridge="bridge"), "V4"),
            ("ok", dict(kind="proved", bridge="full"), "V5"),
            ("ok", dict(kind="proved", bridge="unused"), "V2"),
            ("ok", dict(kind="proved", bridge="dead"), "V2"),
        ]
        graph, evidence = [], {}
        for index, (name, extra, _) in enumerate(rows):
            key = str(index)
            implementations = {"full": "semantics", "unused": "ignored", "circular": "copy", "dead": "discard"}
            op = dict(self.op, semantics=implementations.get(extra.get("bridge"), "impl"))
            graph.append({**self.prop, "id": key, "dependencies": [], "type": "property", "operation": op})
            evidence[key] = {**self.entry, "theorem": name, **extra}

        async def worker(*args):
            phase = json.loads((paths.unity / "state.json").read_bytes())["phase"]
            if phase == "semiformalization":
                (paths.unity / "dag.json").write_text(json.dumps({"chunks": graph}))
            if phase == "critic":
                decision = dict(approved=True, verdict="verified", correspondence=evidence)
                (paths.unity / "critic.json").write_text(json.dumps(decision))
            return []

        agent = SimpleNamespace(name="Ada")
        roster = SimpleNamespace(agents=[agent], primary=agent)
        with patch.object(cli, "load_roster", return_value=roster), patch.object(cli, "build_mcp", return_value={}), \
                patch.object(cli, "dispatch", side_effect=worker), \
                patch.object(cli, "run_worktree_phase", new=AsyncMock(return_value=[])):
            with self.assertRaisesRegex(cli.click.ClickException, "Verify evidence is insufficient"):
                await cli._run("verify", False, "f")
        self.assertFalse((paths.unity / "verify-approval.json").exists())
        result = json.loads((paths.unity / "verify-diagnostics.json").read_bytes())
        self.assertEqual(result["correspondence"], evidence)
        levels = list(result["levels"].values())
        self.assertEqual([row["level"] for row in levels], [row[-1] for row in rows])
        self.assertEqual(levels[1]["trace"]["categories"], ["boundary", "typical"])
        self.assertFalse(levels[3]["nonvacuous"])
        self.assertFalse(levels[4]["rejects_fault"])
        self.assertFalse(any(row["program_executed"] for row in levels))
