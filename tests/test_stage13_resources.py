"""Check measurements for planned trials with local processes and Git repositories."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_prove_integration as project
from unity import measure
from unity.core import trial, workflow


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.forum = self.root / ".unity/forum"
        self.forum.mkdir(parents=True)
        self.run = SimpleNamespace(header={"trial": {"plan_sha256": "a" * 64}, "started_ns": 10**9},
                                   command="prove", timings={})
        self.addCleanup(measure._run.reset, measure._run.set(self.run))

    def test_sample_sums_only_visible_descendants_and_omits_sampler(self):
        rows = b"3 1 10\n2 1 15\n99 3 500\n5 4 30\n4 3 20\n"
        self.assertEqual(trial._process_rss(rows, 3, 99), dict(peak_rss_bytes=60*1024,
            controller_peak_rss_bytes=10*1024, descendants_peak_rss_bytes=50*1024, peak_processes=3))
        for invalid in (b"", b"3 1 8\n3 1 9", b"3 1 5\n4 3 -1", b"3 4 10\n4 3 10"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                trial._process_rss(invalid, 3, 99)

    def test_sampler_includes_a_local_child_and_stops_on_exit(self):
        with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
            try:
                trial.start_resources(self.run)
                trial.stop_resources(self.run)
            finally:
                child.communicate(b"\n", timeout=10)
        self.assertFalse(self.run.memory_sampler[1].is_alive())
        data = trial.resources(self.run, self.root)["process_memory"]
        self.assertEqual(data["coverage"], "sampled")
        self.assertGreaterEqual(data["peak_processes"], 2)
        self.assertGreater(data["descendants_peak_rss_bytes"], 0)
        self.assertGreater(data["peak_rss_bytes"], data["controller_peak_rss_bytes"])

    def test_unavailable_memory_remains_unknown_in_an_interrupted_run(self):
        def prepare(run, original, options):
            run.header["trial"] = self.run.header["trial"]
        with patch.dict(os.environ, UNITY_TRIAL="test"), patch.object(trial, "prepare", prepare), \
                patch.object(trial, "_sample_memory", side_effect=OSError("private")):
            with self.assertRaises(KeyboardInterrupt), measure.record("prove", self.root, {}):
                raise KeyboardInterrupt
        row = measure.report(self.root, "prove")["invocations"][0]
        self.assertEqual(row["outcome"], "interrupted")
        data = row["resources"]["process_memory"]
        self.assertEqual(data["coverage"], "unknown")
        self.assertIsNone(data["peak_rss_bytes"])
        self.assertGreater(data["failed_samples"], 0)
        self.assertNotIn("private", str(data))

    def test_legacy_trial_has_no_sampler_or_new_timers(self):
        self.run.header["trial"] = {}
        trial.start_resources(self.run)
        with trial.observe("synchronization"):
            pass
        self.assertFalse(hasattr(self.run, "memory_sampler"))
        row = trial.resources(self.run, self.root)
        self.assertNotIn("synchronization_seconds", row)
        self.assertNotIn("process_memory", row)

    def test_build_and_verification_times_are_separate_and_include_interruptions(self):
        self.run.command = "solve"
        with patch.object(trial, "monotonic", side_effect=[1, 2, 4, 6, 9, 12]):
            with trial.observe("verification"):
                with trial.build_time():
                    pass
            with self.assertRaises(KeyboardInterrupt), trial.build_time():
                raise KeyboardInterrupt
        trial.formal_time(dict(build={"seconds": 2}, verification={"seconds": 1}))
        data = trial.resources(self.run, self.root)
        self.assertEqual(data["build_seconds"], 5)
        self.assertEqual(data["verification_seconds"], 6)
        self.assertEqual(data["incomplete_operations"], {"verification": 0, "build": 1})
        self.assertIsNone(data["recovery_seconds"])

    def test_preserved_workers_count_a_checked_submission_only_once(self):
        def event(kind, **kw):
            return dict(kind=kind, author="x", decl="secret", timestamp=2, **kw)
        events = [event("worker_preserved"), event("worker_preserved"),
                  event("candidate_submitted", candidate_id="pass"),
                  event("worker_preserved"), event("worktree_synced"),
                  event("candidate_submitted", candidate_id="unrelated"),
                  event("worker_refreshed", interrupted=True, elapsed_seconds=14),
                  event("worker_refreshed", interrupted=False, elapsed_seconds=None),
                  event("worker_preserved"), event("candidate_submitted", candidate_id="fail")]
        state = {"events": events, "candidates": {"pass": {"verification": {"status": "passed"}},
                                                   "fail": {"verification": {"status": "failed"}}}}
        (self.forum / "prove-state.json").write_text(json.dumps(state))
        with patch.object(trial, "monotonic", side_effect=[10, 12]), trial.observe("synchronization"):
            pass
        data = trial.resources(self.run, self.root)
        self.assertEqual(data["retained_work"], 4)
        self.assertEqual(data["retained_checked"], 2)
        self.assertEqual(data["retained_passed"], 1)
        self.assertEqual(data["interrupted_worker_seconds"], 14)
        self.assertEqual(data["synchronization_seconds"], 2)
        self.assertNotIn("secret", str(data))

    def test_truncated_worker_history_is_unknown(self):
        row = dict(timestamp=2, kind="worker_preserved", decl="d", author="x")
        (self.forum / "prove-state.json").write_text(json.dumps(dict(events=[row]*1000)))
        data = trial.resources(self.run, self.root)
        for key in ("retained_work", "retained_checked", "retained_passed", "interrupted_worker_seconds"):
            self.assertIsNone(data[key])

    def test_replayed_candidates_keep_unchecked_results_separate(self):
        self.run.command = "optimize"
        folder = self.forum / "optimize"
        folder.mkdir()
        events = [dict(kind="candidate_replayed", candidate_id=key,
                       at=datetime.fromtimestamp(i, timezone.utc).isoformat())
                  for i, key in enumerate(("old", "pass", "fail", "missing"))]
        candidates = {"pass": {"verification": {"passed": True}}, "fail": {"verification": {"passed": False}},
                      "missing": {"verification": {}}}
        (folder / "optimize-workflow.json").write_text(json.dumps(dict(events=events, candidates=candidates)))
        data = trial.resources(self.run, self.root)
        self.assertEqual(data["retained_work"], 3)
        self.assertEqual(data["retained_checked"], 2)
        self.assertEqual(data["retained_passed"], 1)
        self.assertEqual(data["retained_unchecked"], 1)

    def test_only_interrupted_publication_counts_as_recovery(self):
        self.run.command = "optimize"
        ctrl = SimpleNamespace(paths=SimpleNamespace(forum=self.forum, project_root=self.root),
                               state=lambda: {"candidates": {}})
        with patch.object(workflow.integration, "load", return_value=None):
            workflow.recover(ctrl, None, "optimize", None)
        with patch.object(workflow.integration, "load", return_value={"candidate_id": "missing"}):
            with self.assertRaises(ValueError), trial.publication():
                workflow.recover(ctrl, None, "optimize", None)
            self.assertIsNone(trial.resources(self.run, self.root)["recovery_seconds"])
            with self.assertRaises(ValueError), patch.object(trial, "monotonic", side_effect=[1, 6]):
                workflow.recover(ctrl, None, "optimize", None)
        data = trial.resources(self.run, self.root)
        self.assertEqual(data["recovery_seconds"], 5)
        self.assertEqual(data["incomplete_operations"]["recovery"], 1)

    def test_git_recovery_is_measured_once_and_keeps_the_original_result(self):
        case = project.ProveIntegrationTests()
        case.enterContext = self.enterContext
        case.setUp()
        case.interrupt("applied")
        with patch.object(trial, "monotonic", side_effect=[3, 7]):
            case.recover()
            case.recover()
        self.assertEqual(case.git("rev-parse", "HEAD"), case.base)
        self.assertEqual(case.sync()["status"], "merged")
        row = trial.resources(self.run, case.root)
        self.assertEqual(row["recovery_seconds"], 4)
        self.assertEqual(row["operation_counts"]["build"], 1)
