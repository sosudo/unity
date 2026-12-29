"""Check the Git copies for Formalize and Autoformalize representation reviews."""

import asyncio
import unittest
from unittest.mock import patch

import test_autoformalize_manifest_runtime as auto
import test_formalize_manifest_runtime as project
from unity.autoformalize import autoformalize_spawn
from unity.formalize import formalize_spawn


COMMANDS = ((auto, autoformalize_spawn), (project, formalize_spawn))


class ReviewCopyTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, module):
        """Use real commits and save one pending review."""
        case = module.ManifestRuntimePersistedIntegrationTests()
        case.addCleanup = self.addCleanup
        case.setUp()
        case.adopt_alpha_fixture()
        return case

    async def turn(self, module, workers, case, provider):
        """Replace only the model call."""
        with patch.object(workers, "spawn", side_effect=provider):
            return await module.runtime.reviews.representation_review_turn(
                case.roster.agents[1], case.roster, case.paths, "alpha")

    async def test_saved_commit_and_clean_copy_after_unrelated_merge(self):
        for module, workers in COMMANDS:
            with self.subTest(command=module.runtime.PIPELINE):
                case = self.fixture(module)
                expected = (case.root / "Beta.lean").read_bytes()
                (case.root / "Beta.lean").write_text("-- later merge\n")
                case.git("commit", "-qam", "unrelated change")
                with module.runtime.state.transaction(case.paths.forum) as state:
                    state["formalization"]["main_sha"] = case.git("rev-parse", "HEAD")
                draft = module.runtime._formal_worktree(case.root, "Bert")
                (draft / "Alpha.lean").write_text("-- private edit\n")
                (draft / "Private.lean").write_text("-- new file\n")
                registered = case.git("worktree", "list", "--porcelain")
                branches = case.git("branch", "--list")
                seen = []

                async def provider(agent, system, prompt, tree, *args, **kwargs):
                    seen.append(tree)
                    self.assertNotIn(tree, (draft, case.root))
                    self.assertEqual(case.git("-C", str(tree), "rev-parse", "HEAD"), case.base)
                    self.assertEqual(case.git("-C", str(tree), "status", "--porcelain"), "")
                    self.assertEqual((tree / "Beta.lean").read_bytes(), expected)
                    self.assertFalse((tree / "Private.lean").exists())
                    self.assertTrue((tree / ".unity").samefile(case.paths.unity))
                    self.assertEqual(kwargs["log_context"]["role"], "representation_review")
                    case.submit_review(agent.name, "alpha", "aligned")

                result = await self.turn(module, workers, case, provider)
                self.assertEqual(result["error"], "")
                self.assertEqual(result["review"]["status"], "aligned")
                [tree] = seen
                self.assertFalse(tree.exists())
                self.assertEqual(case.git("worktree", "list", "--porcelain"), registered)
                self.assertEqual(case.git("branch", "--list"), branches)
                self.assertEqual((draft / "Alpha.lean").read_text(), "-- private edit\n")
                self.assertEqual((draft / "Private.lean").read_text(), "-- new file\n")
                self.assertEqual((case.root / "Beta.lean").read_text(), "-- later merge\n")
                self.assertEqual(case.submit_review("Bert", "alpha", "aligned"), result["review"])

    async def test_changed_copy_cannot_supply_a_verdict_or_lose_edits(self):
        for module, workers in COMMANDS:
            for change in ("hidden_edit", "staged_only", "new_commit", "untracked"):
                with self.subTest(command=module.runtime.PIPELINE, change=change):
                    case = self.fixture(module)
                    seen = []

                    async def provider(agent, system, prompt, tree, *args, **kwargs):
                        seen.append(tree)
                        if change == "new_commit":
                            case.git("-C", str(tree), "commit", "--allow-empty", "-qm", "another commit")
                        elif change == "hidden_edit":
                            case.git("-C", str(tree), "update-index", "--assume-unchanged", "Alpha.lean")
                            (tree / "Alpha.lean").write_text("-- changed claim\n")
                        elif change == "staged_only":
                            path = tree / "Beta.lean"
                            saved = path.read_bytes()
                            path.write_text("-- staged claim\n")
                            case.git("-C", str(tree), "add", "Beta.lean")
                            path.write_bytes(saved)
                        else:
                            (tree / "Other.lean").write_text("-- new input\n")
                        case.submit_review(agent.name, "alpha", "aligned")

                    with self.assertLogs(level="WARNING"):
                        result = await self.turn(module, workers, case, provider)
                    self.assertIn("review copy differs", result["error"])
                    self.assertEqual(result["review"]["status"], "pending")
                    self.assertNotIn("review", result["review"])
                    [tree] = seen
                    self.assertTrue(tree.is_dir())
                    if change == "hidden_edit":
                        self.assertEqual((tree / "Alpha.lean").read_text(), "-- changed claim\n")
                    elif change == "staged_only":
                        self.assertEqual(case.git("-C", str(tree), "show", ":Beta.lean"), "-- staged claim")
                    self.assertEqual(case.git("rev-parse", "HEAD"), case.base)

    async def test_interruption_removes_clean_copy_and_retry_uses_a_fresh_copy(self):
        for module, workers in COMMANDS:
            with self.subTest(command=module.runtime.PIPELINE):
                case = self.fixture(module)
                seen = []

                async def provider(agent, system, prompt, tree, *args, **kwargs):
                    seen.append(tree)
                    if len(seen) == 1:
                        raise asyncio.CancelledError()
                    case.submit_review(agent.name, "alpha", "uncertain")

                with self.assertRaises(asyncio.CancelledError):
                    await self.turn(module, workers, case, provider)
                self.assertFalse(seen[0].exists())
                result = await self.turn(module, workers, case, provider)
                self.assertEqual(result["error"], "")
                self.assertEqual([item["status"] for item in result["review"]["attempts"]],
                                 ["interrupted", "submitted"])
                self.assertNotEqual(seen[0], seen[1])
                self.assertFalse(seen[1].exists())
