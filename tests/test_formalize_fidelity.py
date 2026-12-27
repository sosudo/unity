"""Check statement priority and the source evidence that reviewers receive."""

import hashlib
import json
import os
import re
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_autoformalize_manifest_runtime as auto
import test_formal_scheduling as scheduling
import test_formalize_manifest_runtime as project
from unity import artifacts
from unity.autoformalize import _check_anchors, autoformalize_spawn, autoformalize_spec
from unity.core.server import formal_artifact_read
from unity.formalize import formalize_spawn


class StatementReviewTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, module):
        """Use the existing Git project and Forum fixtures for each command."""
        case = module.ManifestRuntimePersistedIntegrationTests()
        case.addCleanup = self.addCleanup
        case.setUp()
        return case

    def test_review_priority_counts_distinct_unfinished_dependents_and_preserves_ties(self):
        tasks = {key: {"dependencies": deps, "status": "pending"} for key, deps in (
            ("leaf", []), ("peer", []), ("left", ["root"]), ("right", ["root"]),
            ("last", ["left", "right"]), ("root", []), ("done", ["leaf"]))}
        tasks["done"]["status"] = "complete"
        status = dict(last="aligned", done="exhausted")

        def review(state, key):
            return {"task_id": key, "status": status.get(key, "pending")}

        for hooks in (auto.runtime, project.runtime, scheduling.solve_formal_runtime, scheduling.bump_runtime):
            with self.subTest(command=hooks.PIPELINE), patch.object(
                    hooks.reviews, "current_representation_review", side_effect=review):
                pending = hooks.reviews.pending_representation_reviews({"formal_tasks": tasks})
                expected = (["root", "left", "right", "leaf", "peer"] if hooks in (auto.runtime, project.runtime)
                            else ["leaf", "peer", "left", "right", "root"])
                self.assertEqual([row["task_id"] for row in pending], expected)

    async def test_writer_uses_early_review_for_shared_statements_without_an_extra_turn(self):
        for hooks in (auto.runtime, project.runtime, scheduling.solve_formal_runtime, scheduling.bump_runtime):
            with self.subTest(command=hooks.PIPELINE):
                case = scheduling.FormalSchedulingTests()
                case.setUp()
                case.state["formalization"]["contract"] = {"representation_review_policy": 1}
                self.assertEqual(await case.launch(hooks, ("Ada", "Bert")), ["root", "leaf"])
                self.assertEqual("2 unfinished tasks" in case.prompts[0], hooks in (auto.runtime, project.runtime))
                self.assertNotIn("unfinished tasks", case.prompts[1])
                self.assertIn("stage='complete'", case.prompts[0])

    async def test_review_gets_saved_revision_after_head_moves_and_keeps_private_work(self):
        for module, workers in ((auto, autoformalize_spawn), (project, formalize_spawn)):
            with self.subTest(command=module.runtime.PIPELINE):
                case = self.fixture(module)
                case.adopt_alpha_fixture()
                review = module.runtime.reviews
                original = review.current_representation_review(case.current(), "alpha")
                lean = case.root / "Alpha.lean"
                expected = lean.read_bytes()
                (case.root / "Beta.lean").write_text("-- unrelated change\n")
                case.git("commit", "-qam", "unrelated change")
                with module.runtime.state.transaction(case.paths.forum) as state:
                    state["formalization"]["main_sha"] = case.git("rev-parse", "HEAD")
                self.assertEqual(review.current_representation_review(case.current(), "alpha"), original)
                lean.write_text("theorem alpha : False := by sorry\n")
                case.git("commit", "-qam", "later change")
                tree = module.runtime._formal_worktree(case.root, "Bert")
                private = tree / "Alpha.lean"
                private.write_text("-- unfinished work\n")
                calls = []

                async def provider(agent, system, prompt, *args, **kwargs):
                    calls.append((system, prompt))
                    case.submit_review(agent.name, "alpha", "uncertain")

                with patch.object(workers, "spawn", side_effect=provider):
                    result = await review.representation_review_turn(case.roster.agents[1], case.roster,
                                                                     case.paths, "alpha")
                self.assertEqual(result["error"], "")
                [(system, prompt)] = calls
                for term in ("quantifier", "assumption", "implication", "strict", "domain", "definition", "omitted"):
                    self.assertIn(term, system.lower())
                ident = re.search(r"Exact review artifact: (artifact-[0-9a-f]+)", prompt)[1]
                material = json.loads(artifacts.artifact_bytes(case.paths.artifacts, ident))
                self.assertEqual(material["main_sha"], case.base)
                self.assertEqual(material["input"]["input_sha256"], original["input_sha256"])
                saved = material["lean_files"]["Alpha.lean"]
                self.assertEqual(saved["sha256"], hashlib.sha256(expected).hexdigest())
                self.assertEqual(artifacts.artifact_bytes(case.paths.artifacts, saved["artifact_id"]), expected)
                self.assertEqual(private.read_text(), "-- unfinished work\n")
                self.assertEqual(result["review"]["status"], "uncertain")
                self.assertEqual(len(result["review"]["attempts"]), 1)

    def test_exact_unicode_and_corrupt_evidence(self):
        case = self.fixture(auto)
        lean = case.root / "Alpha.lean"
        lean.write_bytes("∀ α\r\n".encode())
        case.git("commit", "-qam", "Unicode")
        record = {"main_sha": case.git("rev-parse", "HEAD"), "input": {"outputs": [{"file": lean.name}]}}
        entry = auto.runtime.reviews._review_files(case.root, record)[lean.name]
        api = SimpleNamespace(artifacts=artifacts, _artifacts_dir=lambda: case.paths.artifacts)
        args = (api, "autoformalize", entry["artifact_id"])
        first = formal_artifact_read(*args, limit=1)
        self.assertEqual(first["content"], "∀")
        self.assertEqual(formal_artifact_read(*args, offset=first["next_offset"])["content"], " α\r\n")
        (case.paths.artifacts / "blobs" / entry["sha256"]).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            formal_artifact_read(*args)
        with self.assertRaises(ValueError):
            auto.runtime.reviews._review_files(case.root, {**record, "main_sha": "HEAD"})

    def test_installed_lean_distinguishes_mutations_in_saved_evidence_and_unchanged_controls(self):
        """Check the examples mechanically. This test does not measure model accuracy."""
        elan = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan"))
        lean = elan / "toolchains/leanprover--lean4---v4.28.0/bin/lean"
        if not lean.is_file():
            self.skipTest("requires installed Lean 4.28.0")
        pairs = [
            ("∀ x : Bool, ∃ y : Bool, x = y", "∃ y : Bool, ∀ x : Bool, x = y"),
            ("∀ x : Bool, x = true → x ≠ false", "∀ x : Bool, x ≠ false"),
            ("∀ x : Bool, x = true", "∀ x : Bool, x ≠ false → x = true"),
            ("False → True", "True → False"),
            ("0 < 0", "0 ≤ 0"),
            ("∀ n : Fin 2, n.val = 0", "∀ n : Fin 1, n.val = 0"),
            ("id (0 : Nat) = 0", "Nat.succ 0 = 0"),
        ]
        case = self.fixture(project)
        path = case.root / "Alpha.lean"
        claims = [value for pair in pairs for value in pair]
        path.write_text("".join(f"def claim{i} : Prop := {claim}\n" for i, claim in enumerate(claims)))
        case.git("commit", "-qam", "altered and unchanged statements")
        outputs = [dict(declaration=f"claim{i}", file=path.name) for i in range(len(claims))]
        record = {"main_sha": case.git("rev-parse", "HEAD"), "input": {"outputs": outputs}}
        path.write_text("-- later draft\n")
        files = project.runtime.reviews._review_files(case.root, record)
        saved = artifacts.artifact_bytes(case.paths.artifacts, files[path.name]["artifact_id"]).decode()
        checks = []
        for i, (original, _) in enumerate(pairs):
            checks += [f"example : ({original}) ↔ claim{2*i} := by unfold claim{2*i}; decide",
                       f"example : ¬ (({original}) ↔ claim{2*i+1}) := by unfold claim{2*i+1}; decide"]
        result = subprocess.run([lean, "--stdin"], input=saved + "\n".join(checks), cwd=case.root,
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_omitted_theorem_requires_an_anchor(self):
        case = self.fixture(auto)
        case.source_file.write_text("Theorem 1. A\nTheorem 2. B\n")
        source = autoformalize_spec.snapshot_sources(case.paths)
        anchors = [dict(id=f"a{i}", source_ref=source["source_refs"][0]["ref_id"], location=f"L{i}",
                        excerpt=f"Theorem {i}. {letter}") for i, letter in enumerate("AB", 1)]
        _check_anchors(case.paths, source, {"anchors": anchors})
        with self.assertRaisesRegex(ValueError, "Theorem 2"):
            _check_anchors(case.paths, source, {"anchors": anchors[:1]})
