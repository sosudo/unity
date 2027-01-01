"""Check private source references and reviewer decisions without model calls."""

from contextlib import nullcontext
from copy import deepcopy
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import test_stage13_study as study
from unity import artifacts, benchmark, publish
from unity.autoformalize import autoformalize_spec
from unity.config import Paths
from unity.core import representation, validation as v


PAIR = dict(id="private-pair", kind="review_pair", prompt="Check the lower bound.",
            original="∀ n : Nat, 0 ≤ n", changed="∀ n : Nat, 0 < n")


def finding(key, kind="review", status="pass", **fields):
    return dict(dict(id=key, kind=kind, status=status, reviewer="Reviewer", reason="Private analysis"), **fields)


class ClaimChecks(unittest.TestCase):
    def setUp(self):
        case = self.case = study.StudyTests()
        case.enterContext = self.enterContext
        case.setUp()
        case.spec.update(command="autoformalize")
        case.ref.update(command="autoformalize", selection={})
        self.paths = autoformalize_spec.autoformalize_paths(Paths.from_unity_dir(case.unity))
        self.paths.forum.mkdir()
        source = case.unity / "source"
        source.mkdir()
        self.document = source / "paper.md"
        self.document.write_text("Introduction\nAll roots are real.\nTwo are positive.\nAll roots are real.\n")
        diagram = source / "chart.pdf"
        diagram.write_bytes(b"%PDF-1.7\0illustration")
        self.source = autoformalize_spec.snapshot_sources(self.paths)
        self.claim = dict(id="c", kind="claim", source_ref="source:paper.md", location="L2",
                          sha256=v._digest(self.document.read_bytes()), scope="target", excerpt="All roots are real.")
        self.diagram = dict(id="d", kind="claim", source_ref="source:chart.pdf", location="page 1",
                            sha256=v._digest(diagram.read_bytes()), scope="reference", excerpt="Upper branch", nontext=True)
        self.spec = dict(anchors=[{k: row[k] for k in ("id", "source_ref", "location", "excerpt")}
                                  for row in (self.claim, self.diagram)],
                         scope=dict(targets=["c"], references=["d"], excluded=[]))
        self.initial = v.snapshot(case.root, "autoformalize")
        case.ref["items"] = [case.ref["items"][0], dict(id="e", kind="expert")]

    def finish(self, spec):
        """Save a controller report with the supplied final anchors and scopes."""
        case = self.case
        marker = dict(command="autoformalize", phase="done")
        study.save(case.unity / "state.json", marker)
        revision = case.git("rev-parse", "HEAD")
        review = dict(snapshot_id="snap", sha256="0" * 64)
        formal = dict(spec=spec, main_sha=revision, review_snapshot=review)
        state = dict(run_id="run", phase="complete", input_source=self.source, formalization=formal)
        hooks = Mock(artifacts=artifacts)
        hooks._merge_lock.return_value = nullcontext()
        hooks.transaction.return_value = nullcontext(state)
        hooks.completion_report.return_value = dict(
            pipeline="autoformalize", status="accepted", run_id="run", phase="complete", main_sha=revision,
            machine_review=review, critic_verdict=dict(verdict_id="verdict"), original_source=self.source,
            source_anchors=spec["anchors"], scope=spec["scope"])
        representation.persist_report(hooks, hooks, hooks, "autoformalize", self.paths)
        return study.save(self.paths.forum / "autoformalize-state.json", state)

    def inspect(self, claim, *findings, spec=None, change=None):
        case = self.case
        state = self.finish(spec or self.spec)
        ref = study.save(case.reference, dict(case.ref, items=[*case.ref["items"], claim]))
        revision = case.git("rev-parse", "HEAD")
        evidence = study.save(case.base / "evidence", dict(reference_sha256=v._digest(ref.read_bytes()),
                             revision=revision, items=[finding("e", "expert"), *findings]))
        request = dict(command="autoformalize", outcome="completed", selection={}, initial=self.initial,
                       final=v.snapshot(case.root, "autoformalize"))
        if change:
            change(state)
        with patch.object(benchmark, "_lean", return_value={"t": "pass"}):
            result = benchmark.check(case.root, request, ref, evidence)
        self.assertEqual(result["items"][-1]["status"], result["status"])
        self.assertNotIn(claim["excerpt"], str(result))
        self.assertTrue(request["final"]["result"]["approved"])
        return result["status"]

    def test_unlabeled_and_repeated_passages_require_their_own_anchor(self):
        self.assertEqual(self.inspect(self.claim), "pass")
        for missing in (dict(self.claim, location="L4"), dict(self.claim, location="line 3", excerpt="Two are positive.")):
            self.assertEqual(self.inspect(missing, finding("c", "claim")), "fail")

    def test_document_digest_location_and_excerpt_are_independent_checks(self):
        for change in (dict(source_ref="source:other"), dict(sha256="a"*64), dict(location="L3"),
                       dict(excerpt="One is positive."), dict(location="lines 1–4")):
            spec = deepcopy(self.spec)
            spec["anchors"][0].update({k: value for k, value in change.items() if k != "sha256"})
            with self.subTest(change=change):
                self.assertEqual(self.inspect(dict(self.claim, **change), spec=spec), "fail")

    def test_excluding_a_required_target_fails_the_check_only(self):
        spec = dict(self.spec, scope=dict(targets=[], references=["d"],
                                          excluded=[dict(anchor_ids=["c"], reason="outside the plan")]))
        self.assertEqual(self.inspect(self.claim, spec=spec), "fail")
        self.assertEqual(self.inspect(dict(self.claim, scope="excluded"), spec=spec), "pass")
        self.assertTrue(v.snapshot(self.case.root, "autoformalize")["result"]["approved"])

    def test_nontext_evidence_requires_an_expert_for_this_specific_claim(self):
        for decision, expected in (([], "unknown"), ([finding("d", "claim", reason="")], "unknown"),
                                   ([finding("d", "claim", "fail")], "fail"), ([finding("d", "claim")], "pass")):
            self.assertEqual(self.inspect(self.diagram, *decision), expected)
        self.assertEqual(self.inspect(dict(self.diagram, scope="target"), finding("d", "claim")), "fail")

    def test_stale_plan_or_source_cannot_support_a_finding(self):
        def edit(state):
            saved = v._record(state)
            saved["formalization"]["spec"]["anchors"].pop()
            study.save(state, saved)

        for change in (edit, lambda _: self.document.write_text("Different source")):
            with self.subTest(change=change):
                self.assertEqual(self.inspect(self.diagram, finding("d", "claim"), change=change), "unknown")

    def test_inconsistent_source_inventory_cannot_confirm_a_claim(self):
        self.source["sha256"] = "f" * 64
        self.source["candidate_id"] = "source-" + self.source["sha256"]
        self.assertEqual(self.inspect(self.claim), "unknown")

    def test_consistent_inventory_must_cover_the_same_supplied_files(self):
        # The controller excludes Finder metadata from the supplied documents.
        (self.document.parent / ".DS_Store").write_bytes(b"metadata")
        self.initial = v.snapshot(self.case.root, "autoformalize")
        self.assertEqual(self.inspect(self.claim), "pass")
        original = self.source
        for change in ("omit", "replace"):
            self.source = deepcopy(original)
            refs = self.source["source_refs"]
            other = next(row for row in refs if row["ref_id"] == self.diagram["source_ref"])
            if change == "omit":
                refs.remove(other)
            else:
                other["sha256"] = "1" * 64
            files = {row["path"].removeprefix(".unity/source/"): row["sha256"] for row in refs}
            self.source["sha256"] = v._digest(v._encode(files))
            self.source["candidate_id"] = "source-" + self.source["sha256"]
            with self.subTest(change=change):
                self.assertEqual(self.inspect(self.claim), "unknown")

    def test_binary_input_cannot_supply_a_text_match(self):
        claim = dict(self.diagram, nontext=False, location="L1")
        self.spec["anchors"][1]["location"] = "L1"
        self.assertEqual(self.inspect(claim, finding("d", "claim")), "unknown")

    def test_bad_references_do_not_create_a_plan(self):
        for edit in (dict(source_ref="source:../paper.md"), dict(location="L2-L1"), dict(scope="other"),
                     dict(excerpt=""), dict(sha256="1"), dict(nontext=1)):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                benchmark.requirements("autoformalize", dict(self.case.ref, items=[
                    *self.case.ref["items"], dict(self.claim, **edit)]))
        valid = dict(self.case.ref, items=[*self.case.ref["items"], self.claim])
        self.assertEqual(benchmark.requirements("autoformalize", valid)[-1], dict(id="c", kind="claim"))
        with self.assertRaises(ValueError):
            benchmark.requirements("autoformalize", dict(valid, items=[*valid["items"], dict(self.claim, id="other")]))

    def test_prepared_case_checks_the_real_plan_and_counts_missing_observations(self):
        if not (Path(os.environ["ELAN_HOME"]) / "toolchains/leanprover--lean4---v4.28.0/bin/lean").exists():
            self.skipTest("Requires local Lean 4.28.0")
        case = self.case
        case.ref["items"].extend([self.claim, self.diagram, PAIR])
        plan = case.prepare()
        with case.run_case():
            case.source.write_text("theorem goal : True := trivial\n")
            case.git("commit", "-qam", "Proof")
            self.finish(self.spec)
        material = v._record(case.destination / "reviews-00001.json")
        items = [finding("e", "expert"), finding("d", "claim")]
        for item in material["items"]:
            items.append(finding(item["id"], status="pass" if item["statement"] == PAIR["changed"] else "fail"))
        evidence = study.save(case.base / "evidence", dict(reference_sha256=material["reference_sha256"],
                              revision=case.git("rev-parse", "HEAD"), items=items))
        result = publish.capture(case.root, "autoformalize", plan=plan, reference=case.reference,
                                 evidence=evidence, human_edits=0)
        self.assertEqual(result["independent"]["status"], "pass", result["independent"])
        for report in (publish.compare, publish.analyze):
            groups = report(plan, [result])["summary"]
            self.assertEqual(groups["C"]["claims"], dict(planned=4, passed=2, failed=0, unknown=2))
            self.assertEqual(groups["C"]["paired_reviews"], dict(
                planned_pairs=2, detected=0, accepted_originals=0, missed_changes=1, false_rejections=1,
                missing_decisions=2))
            self.assertEqual(groups["D"]["paired_reviews"]["missing_decisions"], 4)
            self.assertNotIn("Private analysis", str(groups))


class ReviewerChecks(unittest.TestCase):
    def setUp(self):
        case = self.case = study.StudyTests()
        case.enterContext = self.enterContext
        case.setUp()
        case.ref["items"] = [case.ref["items"][0], PAIR]

    def test_review_file_withholds_answers_and_source_ids(self):
        plan = self.case.prepare()
        material = v._record(self.case.destination / "reviews-00001.json")
        self.assertEqual(set(material), {"reference_sha256", "items"})
        self.assertEqual(material["reference_sha256"], plan["tasks"][0]["reference_sha256"])
        self.assertNotIn("private-pair", str(material))
        self.assertNotIn("expected", str(plan))
        self.assertCountEqual([r["statement"] for r in material["items"]], [PAIR["original"], PAIR["changed"]])
        for item in material["items"]:
            self.assertEqual(set(item), {"id", "kind", "prompt", "statement"})
            self.assertRegex(item["id"], r"^[a-f0-9]{64}$")
            self.assertNotIn(item["statement"], str(plan))

    def test_changed_prompt_statement_or_revision_cannot_reuse_a_decision(self):
        case = self.case
        case.prepare()
        material = v._record(case.destination / "reviews-00001.json")
        digest = material["reference_sha256"]
        decision = next(row for row in material["items"] if row["statement"] == PAIR["changed"])
        request = dict(command="prove", selection=case.ref["selection"], initial=dict(revision=case.initial),
                       final=dict(revision=case.initial, result=dict(approved=True)), outcome="completed")
        valid = dict(decision, reviewer="r", reason="A counterexample", status="fail")
        for changes, records, expected in (
                ({}, [valid], "fail"), ({"revision": "0"*40}, [valid], "unknown"),
                ({"reference_sha256": "0"*64}, [valid], "unknown"), ({}, [valid, valid], "unknown"),
                ({}, [dict(valid, id="a"*64)], "unknown"), ({}, [dict(valid, reason="")], "unknown"),
                ({}, [dict(valid, statement="another")], "unknown"), ({}, [dict(valid, prompt="other")], "unknown")):
            data = dict(dict(reference_sha256=digest, revision=case.initial, items=records), **changes)
            file = study.save(case.base / "findings", data)
            with self.subTest(changes=changes, records=records), patch.object(benchmark, "_lean", return_value={"t": "pass"}):
                result = benchmark.check(case.root, request, case.reference, file)
                self.assertEqual(result["status"], "pass")
                self.assertEqual(result["items"][-1], dict(id="private-pair", kind="review_pair",
                                                           original="unknown", changed=expected))

    def test_malformed_blinded_decision_preserves_independent_findings(self):
        case = self.case
        case.ref.update(command="solve", items=[case.ref["items"][0], dict(id="e", kind="expert"), PAIR])
        ref = study.save(case.reference, case.ref)
        request = dict(command="solve", selection=case.ref["selection"], initial=dict(revision=case.initial),
                       final=dict(revision=case.initial, result=dict(approved=True)), outcome="completed")
        original, changed = benchmark.review_cases(PAIR)
        decision = finding(changed["id"], status="fail")
        for malformed in (dict(decision, kind="expert"), dict(decision, id=[]),
                          {k: v for k, v in decision.items() if k != "kind"},
                          {k: v for k, v in decision.items() if k != "id"}):
            data = dict(reference_sha256=v._digest(ref.read_bytes()), revision=case.initial,
                        items=[finding("e", "expert"), malformed, finding(original["id"])])
            file = study.save(case.base / "findings", data)
            with self.subTest(row=malformed), patch.object(benchmark, "_lean", return_value={"t": "pass"}):
                result = benchmark.check(case.root, request, ref, file)
                self.assertEqual(result["status"], "pass")
                self.assertEqual(result["items"][-1], dict(id=PAIR["id"], kind="review_pair",
                                                           original="pass", changed="unknown"))

    def test_incomplete_or_changed_pairs_cannot_supply_evidence(self):
        case = self.case
        for edit in (dict(prompt=""), dict(original=PAIR["changed"]), dict(changed=123)):
            with self.assertRaises(ValueError):
                benchmark.requirements("prove", dict(case.ref, items=[case.ref["items"][0], dict(PAIR, **edit)]))
        required = benchmark.requirements("prove", case.ref)
        items = [dict(required[0], status="pass"), dict(required[1], original="fail", changed="pass")]
        self.assertEqual(v.item_status(items, required), "pass")
        for bad in (dict(changed="invalid"), dict(status="pass"), dict(kind="review")):
            with self.assertRaises(ValueError):
                v.item_status([items[0], dict(items[1], **bad)], required)
