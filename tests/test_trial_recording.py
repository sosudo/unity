"""Check trial setup, resource records and library isolation without provider calls."""

import asyncio
import json
import os
import subprocess
import sys
import time
import unittest
from contextlib import chdir
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from asyncclick.testing import CliRunner

from unity import cli, config, library, measure, spawn
from unity.core import runtime, schedule, trial, validation
from unity.core import spawn as core_spawn


class TrialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = root / "work"
        self.unity = self.root / ".unity"
        self.unity.mkdir(parents=True)
        self.enterContext(chdir(self.root))
        self.file = root / "trial.json"
        self.agents = self.unity / "agents.yaml"
        self.enterContext(patch.dict(os.environ, {"UNITY_TRIAL": str(self.file), "HOME": str(root / "home")}))
        self.source = library.library_dir()
        self.labels = dict(study="example", repository="sample", task="test", condition="A", trial=1)
        self.file.write_text(json.dumps(self.labels))
        self.roster(["one"])

    def roster(self, names, **options):
        row = dict(names=names, model="test-model", backend="codex", budget=2, **options)
        self.agents.write_text(json.dumps({"agents": [row]}))

    def run_trial(self, command="prove", **options):
        return measure.record(command, self.root, options)

    def records(self, command="prove"):
        return measure.report(self.root, command)["invocations"]

    async def test_all_commands_have_the_record_before_pipeline_work(self):
        def stop():
            run = measure._run.get()
            header = next(measure._rows(run.path))
            self.assertEqual(header["trial"]["condition"], "A" if run.command == "prove" else "my policy")
            self.assertEqual(trial.condition(), "A" if run.command == "prove" else None)
            self.assertTrue(library.library_dir().is_relative_to(run.path.parent))
            raise RuntimeError("No provider call")

        for command in sorted(validation._COMMANDS):
            name = "cli" if command in {"create", "verify"} else command
            value = "A" if command == "prove" else "my policy"
            self.file.write_text(json.dumps(dict(self.labels, condition=value)))
            with self.subTest(command=command), patch(f"unity.{name}.load_paths", side_effect=stop):
                args = [command, "length"] if command == "optimize" else [command]
                result = await CliRunner().invoke(cli.cli, args)
                self.assertIsInstance(result.exception, RuntimeError)
                self.assertEqual(str(result.exception), "No provider call")
                row, = self.records(command)
                self.assertEqual(row["outcome"], "failed")
                self.assertIsNone(row["resources"]["build_seconds"])
                self.assertIsNone(row["resources"]["verification_seconds"])
                self.assertIsNone(row["resources"]["mathlib"])
                self.assertIsNone(row["resources"]["lean"])
                self.assertIsNone(trial.condition())
                self.assertFalse(self.source.exists())

    def test_reject_missing_ambiguous_and_invalid_trial_before_work(self):
        bad = [None, dict(self.labels, trial=True), dict(self.labels, trial=0),
               dict(self.labels, trial=1.5), dict(self.labels, repository=" "),
               dict(self.labels, extra=5), dict(self.labels, condition="F"), {}]
        for value in [json.dumps(x) for x in bad] + ['{"trial":1,"trial":5}', "{"]:
            self.file.write_text(value)
            with self.subTest(value=value), self.assertRaises(trial.TrialError), self.run_trial():
                self.fail("invalid trial started")
        self.file.unlink()
        with self.assertRaises(trial.TrialError), self.run_trial():
            self.fail("missing trial started")
        self.assertFalse(list(self.unity.rglob("*.jsonl")))

    def test_distinct_prove_workers_and_primary(self):
        for condition in "ABCDE":
            self.file.write_text(json.dumps(dict(self.labels, condition=condition)))
            expected = 1 if condition == "A" else 4
            with self.subTest(condition=condition):
                for names in ([["a", "b"]] if expected == 1 else [["a"], ["a", "a", "b", "c"]]):
                    self.roster(names)
                    with self.assertRaises(trial.TrialError), self.run_trial():
                        self.fail("invalid roster started")
                self.roster(list("abcd")[:expected])
                with self.run_trial():
                    self.assertEqual(trial.condition(), condition)
                roster = self.records()[0]["trial"]["roster"]
                self.assertEqual(len(roster), expected)
                self.assertEqual(sum(r["is_primary"] for r in roster), 1)

    def test_effective_config_redaction_and_recorded_work(self):
        self.roster(["one"], base_url="https://secret:secret@host.invalid/api/secret", api_key="${KEY}")
        (self.unity / ".env").write_text("KEY=secret\n")
        os.environ.update(UNITY_PROVE_CODEX_REASONING_EFFORT='{"one":"high","*":"low"}',
                          AXLE_API_KEY="secret", UNITY_FORUM_BRIEF="off", MAX_ATTEMPTS="2")
        (self.root / "lean-toolchain").write_text("leanprover/lean4:v4.28.0\n")
        (self.root / "lake-manifest.json").write_text(json.dumps(
            {"packages": [{"name": "mathlib", "rev": "f" * 40}]}))
        with self.run_trial():
            with schedule.measure("example"):
                pass
            (self.unity / "forum").mkdir()
            (self.unity / "forum/prove-state.json").write_text(json.dumps({"events": [
                dict(timestamp=0, kind="worker_preserved"), dict(timestamp=time.time(), kind="worker_preserved"),
                dict(timestamp=time.time(), kind="worker_refreshed")]}))
            self.roster(["other"])
            with self.assertRaises(trial.TrialError):
                config.load_roster(self.agents)
        row, = self.records()
        self.assertNotIn("secret", str(row))
        self.assertNotIn("host.invalid", str(row))
        metadata = row["trial"]
        worker, = metadata["roster"]
        self.assertEqual(worker["effort"], "high")
        self.assertEqual(worker["budget"], 2)
        self.assertEqual(len(worker["endpoint_sha256"]), 64)
        self.assertFalse(metadata["settings"]["forum_brief"])
        self.assertEqual(metadata["settings"]["max_attempts"], 2)
        self.assertEqual(metadata["lean"], "leanprover/lean4:v4.28.0")
        self.assertEqual(metadata["mathlib"], "f" * 40)
        for key in ("library_sha256", "prompts_sha256", "tools_sha256"):
            self.assertEqual(len(metadata[key]), 64)
        usage = row["resources"]
        self.assertEqual(usage["retained_work"], 1)
        self.assertEqual(usage["peak_memory_scope"], "controller_process_lifetime")
        self.assertGreater(usage["peak_memory_bytes"], 0)
        self.assertEqual(usage["verification_seconds"], row["scheduling"][0]["seconds"])

    async def test_active_build_jobs_record_only_build_time(self):
        from unity.bump import bump_jobs
        from unity.optimize import optimize_workspace

        for command, runner in (("bump", bump_jobs), ("optimize", optimize_workspace)):
            with self.subTest(command=command), self.run_trial(command), \
                    patch.object(trial, "monotonic", side_effect=[2, 5, 10, 11]):
                for task_id in ("workflow-build", "unrelated", "workflow-build"):
                    result = await asyncio.to_thread(runner.run, self.root, [sys.executable, "-c", "pass"],
                                                     task_id=task_id, serialize_build=True)
                    self.assertEqual(result.returncode, 0)
            resources = self.records(command)[0]["resources"]
            self.assertEqual(resources["build_seconds"], 4)
            self.assertNotIn("build_samples", resources)

    def test_prove_records_a_failed_inspection_build_without_changing_the_error(self):
        from unity.prove import prove_contract

        (self.root / "Target.lean").write_text("theorem target : True := by sorry")
        failure = subprocess.CompletedProcess([], 1, "", "fixture error")
        with self.run_trial(), patch.object(trial, "monotonic", side_effect=[2, 5]), \
                patch.object(subprocess, "run", return_value=failure):
            with self.assertRaisesRegex(ValueError, "fixture error"):
                prove_contract.inspect(self.root)
        self.assertEqual(self.records()[0]["resources"]["build_seconds"], 3)

    def test_bump_trial_binds_normalized_pins_options_and_checks(self):
        from unity import publish

        def settings(**options):
            with self.run_trial("bump", **options):
                pass
            return publish._controls(measure.report(self.root, "bump"))["settings"]

        original = settings()
        for key, value, other in (
                ("dependency_values", ["a=v1.0.0", "b=v1.2.3"], ["a=v2.0.0"]),
                ("lake_options", ["-Kenv=private-value"], ["-Kenv=other"]),
                ("required_checks", ['["lake", "test"]'], ['["lake","build"]'])):
            with self.subTest(key=key):
                current = settings(**{key: value})
                self.assertNotEqual(original["bump_inputs"], current["bump_inputs"])
                self.assertNotIn("private-value", json.dumps(current))
                with self.run_trial("bump", continue_=True):
                    pass
                equivalent = ['["lake","test"]'] * 2 if key == "required_checks" else value[::-1]
                with self.run_trial("bump", continue_=True, **{key: equivalent}):
                    pass
                rows = self.records("bump")
                self.assertEqual(len(rows), 3)
                self.assertTrue(all(row["trial"]["bump_inputs"] == current["bump_inputs"] for row in rows))
                with self.assertRaises(trial.TrialError):
                    with self.run_trial("bump", continue_=True, **{key: other}):
                        self.fail("The trial accepted different inputs.")
                self.assertNotEqual(current["bump_inputs"], settings(**{key: other})["bump_inputs"])

    def test_bump_counts_current_plan_and_timed_preparation_only(self):
        with self.run_trial("bump"):
            folder = self.unity / "forum/bump"
            folder.mkdir(parents=True)
            (folder / "bump-workflow.json").write_text(json.dumps({
                "events": [dict(kind="migration_diagnostics_refreshed", main_sha="now", compiler_tasks=["x"])],
                "formalization": {"main_sha": "now"}, "formal_tasks": {"x": {"migration": {
                    "diagnostics": [dict(severity="error", id=1)], "diagnostic_ids": [1]}}}}))
            now = datetime.now(timezone.utc).isoformat()
            (self.unity / "logs/bump-preparation.jsonl").write_text("\n".join(json.dumps(
                dict(timestamp=ts, event=event, elapsed_seconds=2)) for ts, event in (
                    (now, "original_build_finished"), (now, "target_build_finished"),
                    (now, "original_index_finished"), ("2020-01-01T00:00:00Z", "target_build_finished"))))
        usage = self.records("bump")[0]["resources"]
        self.assertEqual(usage["root_errors"], 1)
        self.assertEqual(usage["build_seconds"], 4)

    def test_optimize_counts_replayed_candidates_from_this_invocation(self):
        with self.run_trial("optimize"):
            folder = self.unity / "forum/optimize"
            folder.mkdir(parents=True)
            now = datetime.now(timezone.utc).isoformat()
            (folder / "optimize-workflow.json").write_text(json.dumps({"events": [
                dict(kind="candidate_replayed", at="2020-01-01T00:00:00Z"),
                dict(kind="affected_refreshed", at=now), dict(kind="candidate_replayed", at=now)]}))
        self.assertEqual(self.records("optimize")[0]["resources"]["retained_work"], 1)

    async def test_formalization_times_exclude_cached_failures_and_previous_invocations(self):
        for command in ("solve", "autoformalize", "formalize"):
            hooks, state = Mock(PIPELINE=command), Mock()
            hooks._git.return_value = Mock(returncode=0, stdout="")
            hooks.artifacts.store_text.return_value = {"artifact_id": "test"}
            hooks._apply_formal_candidate.return_value = dict(ok=True, build={"seconds": 3},
                                                               verification={"seconds": 2})
            previous = dict(task_id="t", status="failed", failure_context={"cacheable": True},
                            error="failed", verification={"seconds": 10})
            state.load_state.side_effect = [{}, {"formalization": {}, "formal_candidates": {"a": previous}}]
            state.matching_failed_candidate.return_value = previous
            args = (hooks, Mock(), Mock(), state, command, config.Paths.from_unity_dir(self.unity),
                    {"task_id": "t", "candidate_id": "id"}, {"task_id": "t"})
            with self.subTest(command=command), self.run_trial(command):
                self.assertTrue((await asyncio.to_thread(runtime._integrate_candidate, *args))["ok"])
                self.assertTrue((await asyncio.to_thread(runtime._integrate_candidate, *args))["unchanged_failed"])
            with self.run_trial(command, continue_=True):
                pass
            first, second = self.records(command)
            self.assertEqual(first["resources"]["build_seconds"], 3)
            self.assertEqual(first["resources"]["verification_seconds"], 2)
            self.assertIsNone(second["resources"]["verification_seconds"])
            self.assertIsNone(second["resources"]["build_seconds"])

    def test_continuation_reuses_initial_learning_and_keeps_each_copy(self):
        self.source.mkdir(parents=True)
        strengths = self.source / "strengths.json"
        strengths.write_text('{"test-model": 6.0}')
        with self.run_trial("create"):
            first = library.ensure_library()
            roster = config.load_roster(self.agents)
            self.assertEqual(roster.primary.strength, 6.0)
            (self.unity / "balances.json").write_text('{"one":{"balance":30}}')
            library.update_strengths(roster, self.unity)
            self.assertGreater(library.learned_strength("test-model"), 6.0)
            (first / "skills/out.md").write_text("trial only")
        self.assertEqual(library.library_dir(), self.source)
        self.assertEqual(library.learned_strength("test-model"), 6.0)
        strengths.write_text('{"test-model": 8.0}')
        with self.run_trial("create", continue_=True):
            self.assertNotEqual(first, library.library_dir())
            self.assertEqual(config.load_roster(self.agents).primary.strength, 6.0)
            self.assertFalse((library.library_dir() / "skills/out.md").exists())
        a, b = self.records("create")
        self.assertEqual(a["trial"], b["trial"])
        self.assertEqual((first / "skills/out.md").read_text(), "trial only")
        with self.run_trial("create"):
            self.assertEqual(library.learned_strength("test-model"), 8.0)
            self.assertFalse((library.library_dir() / "skills/out.md").exists())
        self.assertNotEqual(a["trial"]["library_sha256"], self.records("create")[0]["trial"]["library_sha256"])

    def test_continuation_rejects_changed_or_missing_inputs(self):
        with self.run_trial():
            seed = library.library_dir().parent / "initial-library"
        del os.environ["UNITY_TRIAL"]
        with self.assertRaises(trial.TrialError), self.run_trial(continue_=True):
            self.fail("controlled run continued without configuration")
        os.environ["UNITY_TRIAL"] = str(self.file)
        self.file.write_text(json.dumps(dict(self.labels, task="other")))
        with self.assertRaises(trial.TrialError), self.run_trial(continue_=True):
            self.fail("changed labels accepted")
        self.file.write_text(json.dumps(self.labels))
        with patch.dict(os.environ, MAX_ATTEMPTS="71"), self.assertRaises(trial.TrialError), self.run_trial(continue_=True):
            self.fail("changed settings accepted")
        (seed / "tampered").write_text("")
        with self.assertRaises(trial.TrialError), self.run_trial(continue_=True):
            self.fail("changed seed accepted")
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(library.library_dir(), self.source)

    def test_no_conversion_of_an_ordinary_run_and_no_unrecorded_trial(self):
        del os.environ["UNITY_TRIAL"]
        with self.run_trial():
            self.assertIsNone(trial.condition())
            self.assertEqual(library.library_dir(), self.source)
            self.assertEqual(trial.prompt("~/.unity/library"), "~/.unity/library")
        os.environ["UNITY_TRIAL"] = str(self.file)
        with self.assertRaises(trial.TrialError), self.run_trial(continue_=True):
            self.fail("ordinary run acquired new trial settings")
        with patch.object(measure, "_append", side_effect=OSError), self.assertRaises(trial.TrialError), self.run_trial():
            self.fail("trial started without a header")
        self.assertNotIn("trial", self.records()[0])

    def test_redirected_library_files_cannot_enter_a_trial(self):
        self.source.mkdir(parents=True)
        (self.source / "redirect").symlink_to(self.agents)
        with self.assertRaises(trial.TrialError), self.run_trial():
            self.fail("redirected library entered a trial")

    async def test_worker_environment_prompts_and_subagents_use_private_copy(self):
        library.ensure_library()
        (self.source / "subagents/agent.md").write_text("---\nname: tool\n---\nUse ~/.unity/library")
        (self.source / "skills/test.md").write_text("# Read this")
        with self.run_trial():
            agent = config.load_roster(self.agents).primary
            expected = str(library.library_dir())
            self.assertIsNone(trial.prompt(None))
            self.assertIn(expected, library.library_context())
            self.assertIn(expected, library.library_subagents()[0]["prompt"])
            for backend in config.BACKENDS:
                agent.backend = backend
                env = {**os.environ, **core_spawn._agent_env(agent), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
                child = subprocess.check_output([sys.executable, "-c",
                    "from unity.library import library_dir; print(library_dir())"], env=env, text=True)
                self.assertEqual(child.strip(), expected)
            agent.backend = "codex"
            args = (agent, "~/.unity/library", str(self.source), self.root, {})
            with patch.object(spawn, "codex_spawner", new_callable=AsyncMock) as launch, \
                    patch.object(spawn, "_write_run_log"):
                await spawn.spawn(*args)
                self.assertEqual(launch.await_args.args[1:3], (expected, expected))
                hooks = AsyncMock()
                hooks._last_run_stats = {}
                hooks._stop_requested = lambda cwd: False
                hooks._write_run_log = lambda *args: None
                await core_spawn.spawn(hooks, None, None, "bump", *args)
                self.assertEqual(hooks.codex_spawner.await_args.args[1:3], (expected, expected))
