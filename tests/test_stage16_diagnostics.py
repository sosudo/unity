"""Separate observed Bump diagnostics from probable causes without executing Lake."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_bump_workflow_runtime as migration
from unity import measure, publish
from unity.bump import bump_verification
from unity.core import trial


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.case = migration.WorkflowRuntimeTests()
        self.case.addCleanup = self.addCleanup
        self.case.setUp()

    def parse(self, *messages):
        return bump_verification._parse_diagnostics("\n".join(messages), self.case.root)

    def collect(self, batches, resume=False):
        with self.case.trial(resume=resume):
            for errors in batches:
                result = self.case.authoritative_build_result(errors)
                self.case.controller.refresh(result, authoritative_full_build=True)
        return [row["resources"] for row in measure.report(self.case.root, "bump")["invocations"]]

    def test_many_locations_can_identify_one_missing_declaration(self):
        errors = self.parse(
            "A.lean:1:1: error: Unknown identifier `Private.goal`",
            "B.lean:1:1: error: unknown constant 'Private.goal'",
        )
        row, = self.collect([errors, errors, []])
        self.assertEqual(row["root_errors"], 2)
        self.assertEqual(row["distinct_diagnostics"], 2)
        self.assertEqual(row["probable_root_causes"], 1)
        self.assertEqual(row["ungrouped_diagnostics"], 0)
        self.assertNotIn("Private.goal", json.dumps(row))

    def test_continuation_deduplicates_causes_separately_from_diagnostics(self):
        first = self.parse("error: A.lean: bad import 'Lib.Name'")
        later = self.parse(
            "B.lean:1:1: error: unknown module 'Lib.Name'",
            "B.lean:1:2: error: unknown package 'Lib.Name'",
            "A.lean:1:3: error: unknown constant 'Lib.Name'",
            "A.lean:1:4: error: unknown identifier 'Lib.name'",
        )
        self.collect([first])
        rows = self.collect([first + later], resume=True)
        counts = trial.diagnostic_counts(rows)
        self.assertEqual(counts, dict(distinct_diagnostics=5, probable_root_causes=4, ungrouped_diagnostics=0))
        record = publish.capture(self.case.root, "bump", human_edits=0)
        self.assertEqual(record["root_errors"], 5)
        self.assertEqual({name: record[name] for name in counts}, counts)

    def test_ambiguous_names_and_unrelated_messages_do_not_establish_a_cause(self):
        errors = self.parse(
            "A.lean:1:1: error: unknown identifier 'foo'",
            "A.lean:1:2: error: failed to synthesize",
            "B.lean:1:1: error: unknown constant 'Lib.name'",
            "B.lean:1:2: error: unknown module 'Bad' and 'Other'",
            "B.lean:1:3: warning: unknown module 'Ignored'",
        )
        row, = self.collect([errors])
        self.assertEqual(row["distinct_diagnostics"], 4)
        self.assertEqual(row["ungrouped_diagnostics"], 3)
        self.assertIsNone(row["probable_root_causes"])

    def test_no_build_clean_build_and_incomplete_build_are_distinct(self):
        missing, = self.collect([])
        clean, = self.collect([[]])
        partial, = self.collect([self.parse(
            "A.lean:1:1: error: unknown constant 'Lib.name'", "error: external compiler failure")])
        self.assertIsNone(missing["distinct_diagnostics"])
        self.assertIsNone(missing["probable_root_causes"])
        self.assertEqual(clean["distinct_diagnostics"], 0)
        self.assertEqual(clean["probable_root_causes"], 0)
        self.assertEqual(partial["distinct_diagnostics"], 1)
        self.assertIsNone(partial["probable_root_causes"])
        self.assertIsNone(trial.diagnostic_counts([partial, clean])["probable_root_causes"])

    def test_only_the_current_source_can_supply_a_group(self):
        run = SimpleNamespace(command="bump", header={"trial": {}}, timings={})
        errors = self.parse("A.lean:1:1: error: unknown constant 'Lib.name'")
        build = self.case.authoritative_build_result(errors)
        build["source_identity"]["files"]["A.lean"] = "stale"
        with patch.object(trial, "_current", return_value=run):
            trial.bump_diagnostics(self.case.controller.state(), build)
        self.assertNotIn("root_diagnostics", run.timings)
        self.assertIsNone(run.timings["diagnostic_causes"])

    def test_old_missing_and_conflicting_evidence_cannot_produce_an_estimate(self):
        key = "a" * 64
        raw = {"root_diagnostics": [key]}
        first = dict(raw, diagnostic_causes={key: "b" * 64})
        for other in (raw, dict(raw, diagnostic_causes={}), dict(raw, diagnostic_causes={key: "c" * 64}),
                      dict(raw, diagnostic_causes={key: "invalid"})):
            with self.subTest(other=other):
                counts = trial.diagnostic_counts([first, other])
                self.assertEqual(counts["distinct_diagnostics"], 1)
                self.assertIsNone(counts["probable_root_causes"])
        self.assertIsNone(trial.diagnostic_counts([{"root_errors": 15}])["probable_root_causes"])
