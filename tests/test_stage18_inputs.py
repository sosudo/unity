"""Check the study inputs against the current inspection and the actual Git index."""

import unittest
from copy import deepcopy
from itertools import product
from unittest.mock import patch

import test_formal_integration as formal
import test_prove_integration as prove
import test_prove_review_diagnostics as diagnostics
import test_stage12_reuse as previous
from unity import candidate_review as review, measure
from unity.core import contract


class InputTests(unittest.TestCase):
    def setUp(self):
        self.fixture = previous.CheckTests()
        self.fixture.enterContext = self.enterContext
        self.fixture.setUp()
        self.rows = []
        self.change = None

    def study(self, command):
        """Compare the proposed input with a new check. Refuse any ordinary cache hit."""
        self.enterContext(measure.record(command, self.fixture.root, {}))
        self.cache = contract.active_reuse()
        self.enterContext(patch.object(self.cache, "check", side_effect=AssertionError))
        self.enterContext(patch.object(self.cache, "study", self, create=True))

    def check(self, checker, task, inputs, fresh):
        if self.change:
            self.change(inputs)
        actual = fresh()
        self.rows.append((task, deepcopy(inputs), actual))
        if inputs is not None:
            self.assertEqual(checker(inputs) == actual, self.change is None)
        return actual[1]

    def test_resolved_kernel_keeps_every_reachable_edge_owner_and_trust_flag(self):
        self.study("prove")
        kernel = self.fixture.kernel
        kernel["Other:D"] = dict(kernel["D"], module="Other", sorried=True)
        kernel["D"]["deps"] = ["T"]
        self.assertEqual(review._check_dependencies(kernel, "T"), [])
        target, (records, key), _ = self.rows[-1]
        self.assertEqual((target, key), ("T", "T"))
        self.assertEqual(records, {k: kernel[k] for k in ("T", "H", "D")})
        kernel["H"]["deps"] = ["Other:D"]
        self.assertEqual(review._check_dependencies(kernel, "T"),
                         [dict(name="Other:D", kind="theorem", sorried=True)])
        self.assertEqual(self.rows[-1][1][0]["Other:D"]["module"], "Other")

    def test_every_three_node_graph_preserves_the_full_dependency_result(self):
        names = "THD"
        for edges in product((False, True), repeat=9):
            kernel = {key: previous._node(key, *(k for j, k in enumerate(names) if edges[3 * i + j]))
                      for i, key in enumerate(names)}
            # On three nodes, each reachable node has a path of at most two edges.
            first = kernel["T"]["deps"]
            reached = {"T", *first} | {k for name in first for k in kernel[name]["deps"]}
            for states in product(("theorem", "axiom", "sorry"), repeat=2):
                for name, state in zip("HD", states):
                    kernel[name].update(kind="axiom" if state == "axiom" else "theorem", sorried=state == "sorry")
                inputs = review._dependency_inputs(kernel, "T")
                self.assertEqual(set(inputs[0]), reached)
                result = review._proof_dependencies(inputs)
                self.assertEqual(result, review._proof_dependencies([kernel, "T"]))
                unsafe = {k for k, state in zip("HD", states) if state != "theorem"}
                self.assertEqual(result[0], reached.isdisjoint(unsafe))

    def test_incomplete_closure_has_no_key_and_still_checks_for_missing_dependencies(self):
        self.study("prove")
        kernel = self.fixture.kernel
        for key in ("module", "kind", "name", "sorried"):
            with self.subTest(key=key), patch.dict(kernel["H"]):
                del kernel["H"][key]
                self.assertEqual(review._check_dependencies(kernel, "T"), [])
                self.assertIsNone(self.rows[-1][1])
        del kernel["D"]
        self.assertEqual(review._check_dependencies(kernel, "T")[0]["kind"], "missing")
        self.assertIsNone(self.rows[-1][1])

    def test_stale_projection_cannot_approve_an_unsafe_candidate(self):
        self.study("prove")
        case = diagnostics.ProveReviewDiagnosticTests()
        kernel = {"Fixture.target": dict(previous._node("Fixture.target", "H"), module="Fixture"),
                  "H": dict(previous._node("H"), kind="axiom")}
        self.change = lambda inputs: inputs[0]["H"].update(kind="theorem")
        result = case.review(result=(kernel, {"passed": True}))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["unsafe_dependencies"][0]["kind"], "axiom")
        self.assertFalse(self.rows[0][2][0])
        case.review(result=(kernel, {"passed": False}))
        self.assertEqual(len(self.rows), 1)

    def test_semantic_key_covers_the_adopted_output_and_all_meaning_fields(self):
        self.study("solve")
        f = self.fixture
        self.assertTrue(f.check()["passed"])
        identity, inputs, _ = self.rows[0]
        self.assertEqual(identity, ["first", "T"])
        semantic = {k: f.row[k] for k in ("name", "module", "type", "level_params", "meanings", "target_kind")}
        self.assertEqual(inputs, [f.task, 1, f.expected, semantic])
        f.row.update(axioms=["sorryAx"], proof_dependencies=["changed"])
        self.assertEqual(f.check()["blockers"][0]["code"], "target_forbidden_axioms")
        self.assertEqual(self.rows[1][1], inputs)

    def test_fresh_inspection_rejects_a_definition_hidden_by_a_stale_key(self):
        self.study("formalize")
        f = self.fixture
        self.change = lambda inputs: inputs[3].update(meanings={"K": ["value", 2]})
        f.row["meanings"]["K"] = ["value", 3]
        self.assertEqual(f.check()["blockers"][0]["code"], "target_meaning_changed")
        self.assertFalse(self.rows[0][2][0])

    def test_incomplete_declaration_inputs_cannot_seed_the_study(self):
        self.study("autoformalize")
        f = self.fixture
        for source in (f.task, f.row):
            for key in list(source):
                with self.subTest(key=key), patch.dict(source):
                    del source[key]
                    contract._check_meaning(f.task, f.row, 1, f.expected, self.cache)
                    self.assertIsNone(self.rows[-1][1])
        contract._check_meaning(f.task, f.row, 1, None, self.cache)
        self.assertIsNone(self.rows[-1][1])

    def test_missing_task_and_declaration_names_cannot_match(self):
        f = self.fixture
        del f.task["lean_decl"], f.row["name"]
        with self.assertRaises(KeyError):
            contract._check_meaning(f.task, f.row, 1, f.expected, contract.Reuse())
        self.study("solve")
        contract._check_meaning(f.task, f.row, 1, f.expected, self.cache)
        self.assertIsNone(self.rows[0][1])

    def test_final_and_already_invalid_inspections_cannot_supply_study_evidence(self):
        self.study("autoformalize")
        f = self.fixture
        self.assertTrue(f.check(final=True)["passed"])
        f.hooks.inspect_environment.return_value["project_used_axioms"] = ["Lean.trustCompiler"]
        self.assertFalse(f.check()["passed"])
        self.assertEqual(self.rows, [])


class CandidateRevisionTests(unittest.TestCase):
    def test_prove_records_the_staged_tree_and_restores_the_outer_context(self):
        case = prove.ProveIntegrationTests()
        case.enterContext = self.enterContext
        case.setUp()
        (case.root / "other").write_text("independent")
        case.git("add", "other")
        case.git("commit", "-qm", "another task")
        before = case.git("rev-parse", "HEAD")
        observed = []

        def review_index(*args, **kwargs):
            observed.append(contract._revision.get())
            return {"status": "passed", "issues": []}

        case.review.side_effect = review_index
        self.assertEqual(case.sync()["status"], "merged")
        tree = case.git("rev-parse", "HEAD^{tree}")
        self.assertNotEqual(tree, case.git("rev-parse", "worker^{tree}"))
        self.assertEqual(observed, [(before, tree)])
        self.assertIsNone(contract._revision.get())

    def test_formal_reviews_use_the_staged_tree_in_each_command(self):
        for runtime in (formal.solve_formal_runtime, formal.formalize_runtime, formal.autoformalize_runtime):
            with self.subTest(command=runtime.PIPELINE), formal.merging(runtime) as case:
                observed = []
                check = runtime._review_new_declaration

                def review_index(*args, **kwargs):
                    observed.append(contract._revision.get())
                    return check.return_value

                check.side_effect = review_index
                case.merge()
                tree = formal.fixture.git(case.root, "rev-parse", "HEAD^{tree}")
                self.assertEqual(observed, [(case.before, tree)])
                self.assertIsNone(contract._revision.get())
