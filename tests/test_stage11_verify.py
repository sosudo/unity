"""Check target coverage and the evidence that permits a Verify decision."""

import json
import unittest

from test_verify_levels import CorrespondenceFixture
from unity import orchestrator as review


class VerifyTargets(CorrespondenceFixture, unittest.TestCase):
    def plan(self, targets, *rows, original=None):
        graph = {"chunks": [dict(self.prop, type="property", id=str(i), **row) for i, row in enumerate(rows)]}
        (self.paths.unity / "dag.json").write_text(json.dumps(graph))
        return review.verify_properties(self.paths, self.files, original, targets=targets)

    def test_named_targets_require_matching_operations_and_files(self):
        for target in ("f", "f.py", "./f.py:f", "All"):
            with self.subTest(target=target):
                self.assertEqual(self.plan(target, {})["0"]["operation"], self.op)
        for target in ("other", "other.py", "other.py:f", "f.py:g", "tests.json"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.plan(target, {"targets": [target]})

    def test_file_selector_with_spaces_is_not_an_instruction(self):
        self.files["my file.py"] = self.files["f.py"]
        for target in ("my file.py", "my file.py:g", "./my file.py:f"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.plan(target, {"targets": [target]})

    def test_matching_file_takes_priority_over_a_method_name(self):
        self.files["module.py"] = self.files["f.py"]
        for target in ("module.py", "./module.py"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.plan(target, {"operation": dict(self.op, name="module.py")})

    def test_lean_namespace_and_location_identify_the_declaration(self):
        source = "namespace A\nsection\ndef f := 1\nend\nend A\ndef f := 2\n"
        for line, name in ((3, "A.f"), (6, "f")):
            self.assertTrue(review._source_operation(source, "F.lean", line, name))
            self.assertFalse(review._source_operation(source, "F.lean", 9 - line, name))

    def test_a_helper_that_discards_the_supplied_source_cannot_support_v5(self):
        def binding(name, body):
            for _ in range(3):
                body = ["lam", "default", [], body]
            return dict(name=review._application(name)[1], value=body)

        args = [["bvar", i] for i in (2, 1, 0)]
        outer = binding("semantics", review._application("helper", *args))
        for used in (args, args[1:], args[::2], args[2:]):
            helper = binding("helper", review._application("external", *used))
            contract = dict(bindings=[outer, helper])
            self.assertEqual(review._uses_artifact(contract, "semantics"), used == args)

    def test_control_flow_cannot_identify_an_operation(self):
        for suffix, source, call in (("go", "func f(x int) bool { return true }", "if f(1) { return }"),
                                     ("rs", "pub fn f(x: i32) -> bool { true }", "while f(2) { break; }"),
                                     ("js", "async function f(x) { return x; }", "if f(x) { return; }")):
            with self.subTest(language=suffix):
                self.assertTrue(review._source_operation(source, "file." + suffix, 1, "f"))
                self.assertFalse(review._source_operation(call, "file." + suffix, 1, "f"))

    def test_duplicate_approval_or_evidence_is_not_a_decision(self):
        for body in ('{"approved":false,"approved":true}',
                     '{"approved":true,"correspondence":{"p":{},"p":{}}}'):
            (self.paths.unity / "critic.json").write_text(body)
            self.assertFalse(review.read_approved(self.paths))
        (self.paths.unity / "finalized.json").write_text('{"finalized":false,"finalized":true}')
        self.assertFalse(review.read_finalized(self.paths))

    def test_each_requested_target_must_have_a_property(self):
        with self.assertRaisesRegex(ValueError, "Missing Verify targets"):
            self.plan("f, g", {})
        other = {"operation": dict(self.op, name="g")}
        self.assertEqual(len(self.plan("f\ng", {}, other)), 2)
        with self.assertRaises(ValueError):
            self.plan("f", {}, other)

    def test_prose_requires_an_explicit_and_unchanged_target(self):
        text = "Check identity for all natural inputs"
        with self.assertRaises(ValueError):
            self.plan(text, {})
        original = self.plan(text, {"targets": [text]})
        with self.assertRaisesRegex(ValueError, "properties changed"):
            self.plan(text, {"targets": ["Check identity"]}, original=original)

    def test_added_property_and_changed_statement_type_invalidate_the_plan(self):
        row = {"statement": 1}
        original = self.plan("f", row)
        for changes in ((row, {}), ({"statement": True},)):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "properties changed"):
                self.plan("f", *changes, original=original)

    def test_older_plan_requires_fresh_planning(self):
        old = {"0": {k: v for k, v in self.prop.items() if k != "operation"}}
        with self.assertRaisesRegex(ValueError, "fresh run"):
            self.plan("f", {}, original=old)
        for change in (dict(line=False), dict(line=-1), dict(file="new"), dict(assumptions=" ")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.plan("f", {"operation": {**self.op, **change}})

    def test_source_definition_must_match_without_execution(self):
        source = ('raise RuntimeError("do not execute")\n# def f(x): return x\n'
                  'text = "def f(x): return x"\nasync def f(x): return x\nf(0)\n')
        for line in range(1, 6):
            self.assertEqual(review._source_operation(source, "f.py", line, "f"), line == 4)
        self.assertFalse(review._source_operation(source + "def f(x): return 0", "f.py", 4, "f"))
        self.assertFalse(review._source_operation(source + "invalid {", "f.py", 4, "f"))
        method = "class A:\n    def f(self): return 1\n"
        self.assertTrue(review._source_operation(method, "f.py", 2, "A.f"))
        self.assertFalse(review._source_operation(method, "f.py", 2, "f"))

    def test_named_declarations_exclude_comments_prototypes_and_calls(self):
        source = ("/*\nint f(int x) { return 1; }\n*/\nint f(int x);\n"
                  "int f(int x) { return x; }\nreturn f(0);\n")
        for line in range(1, 7):
            self.assertEqual(review._source_operation(source, "src/f.c", line, "f"), line == 5)
        self.assertFalse(review._source_operation("int f(int x) {}", "notes.txt", 1, "f"))
        self.assertFalse(review._source_operation("-- def f := 1", "F.lean", 1, "f"))
        self.assertTrue(review._source_operation("public def f := 1", "F.lean", 1, "f"))

    def test_recorded_cases_cannot_claim_a_different_file_or_line(self):
        record = dict(self.entry, kind="tested", trace="tests.json", cases=self.cases)
        for change in (dict(file="different.py"), dict(line=2), dict(line=True)):
            with self.subTest(change=change):
                self.trace(**change)
                self.assertIsNone(review._trace(self.files, self.op, record))
        self.trace(file="f.py", line=1)
        self.assertEqual(review._trace(self.files, self.op, record)["inputs"], 2)

    def test_counterexample_retains_source_and_assumption_requirements(self):
        entry = dict(kind="counterexample", assumptions=self.op["assumptions"], witness="f(0) is 1")
        result = review._verify_level(self.files, self.prop, entry, {})
        self.assertIsNone(result["level"])
        review.require_verify_levels({"f": entry}, {"f": result})
        for change in (dict(name="other"), dict(assumptions="Only positive inputs")):
            prop = dict(self.prop, operation={**self.op, **change})
            with self.subTest(change=change), self.assertRaises(ValueError):
                review.require_verify_levels({"f": entry}, {"f": review._verify_level(self.files, prop, entry, {})})

    def test_require_both_witnesses_for_each_positive_result(self):
        for kind, level in (("model_proof", "V2"), ("tested", "V3"), ("proved", "V4"), ("proved", "V5")):
            evidence = {"p": dict(self.entry, kind=kind)}
            row = dict(source_anchor=True, assumptions_match=True, level=level, nonvacuous=True, rejects_fault=True)
            review.require_verify_levels(evidence, {"p": row})
            for key in ("source_anchor", "assumptions_match", "nonvacuous", "rejects_fault"):
                with self.subTest(kind=kind, key=key), self.assertRaises(ValueError):
                    review.require_verify_levels(evidence, {"p": dict(row, **{key: False})})
            with self.subTest(kind=kind, level=level), self.assertRaises(ValueError):
                review.require_verify_levels(evidence, {"p": dict(row, level="V1" if level == "V2" else "V2")})

    def test_directory_alias_preserves_approval_but_redirected_records_do_not(self):
        alias = self.root / "alias"
        alias.symlink_to(self.paths.unity, target_is_directory=True)
        paths = type(self.paths).from_unity_dir(alias)
        for name, field, read in (("critic.json", "approved", review.read_approved),
                                  ("finalized.json", "finalized", review.read_finalized)):
            with self.subTest(name=name):
                record = self.paths.unity / name
                record.write_text(json.dumps({field: True}))
                self.assertTrue(read(paths))
                stored = record.with_suffix(".saved")
                record.rename(stored)
                record.symlink_to(stored)
                self.assertFalse(read(paths))
