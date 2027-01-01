"""Check the original targets and the migration request at the dashboard and report interfaces."""

import json
import unittest
from unittest.mock import patch

import test_bump_workflow_setup as migration
import test_stage10_interfaces as dashboard
import test_stage10_support as support
from unity import cli
from unity.bump import bump_setup
from unity.core import integration, validation
from unity.forum import web


class TargetRecordTests(unittest.TestCase):
    def test_init_and_doctor_recognize_a_damaged_target_record(self):
        case = support.DoctorTests()
        case.enterContext = self.enterContext
        case.setUp()
        path = case.paths.unity / "prove-targets.json"
        path.write_text("{")
        with self.assertRaises(ValueError):
            cli._check_init(case.paths.unity)
        issues = cli._diagnostics(case.paths)["workspace_issues"]
        self.assertIn(path.name, " ".join(issues))
        self.assertEqual(path.read_text(), "{")


class ProveEvidenceTests(unittest.TestCase):
    def setUp(self):
        """Save two approved targets with their original contracts."""
        case = self.case = dashboard.DashboardTests()
        case.enterContext = self.enterContext
        case.setUp()
        targets = {key: dict(file="P.lean", type_contract={"sha256": key}) for key in ("A", "B")}
        body = dict(selection="All", targets=targets)
        digest = integration.digest(body)
        self.record = case.write("prove-targets.json", **body, sha256=digest)
        self.dag = case.write("dag.json", chunks=[
            dict(id=key, lean_decl=key, lean_file=row["file"], type_contract=row["type_contract"])
            for key, row in targets.items()])
        self.state = case.write("forum/prove-state.json", main_sha="rev", targets_sha256=digest, declarations={
            key: dict(decl=key, status="solved", **row) for key, row in targets.items()})
        self.marker = dict(command="prove", phase="done")
        case.write("state.json", **self.marker)
        case.write("critic.json", verdict="proven", approved=True, reopen=[])

    def result(self):
        return validation._result(self.case.root, "prove", dict(revision="rev"), self.marker)

    def test_evidence_cannot_approve_a_subset_of_the_original_targets(self):
        self.assertTrue(self.result()["approved"])
        state = json.loads(self.state.read_text())
        del state["declarations"]["B"]
        self.state.write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            self.result()

    def test_checkpoint_requires_the_original_targets_and_graph(self):
        saved = web._saved_run("prove")["id"]
        self.assertTrue(saved)
        for path in (self.record, self.dag):
            data = path.read_bytes()
            path.unlink()
            with self.subTest(path=path.name):
                self.assertEqual(web._saved_run("prove"), {"id": None})
                self.assertEqual(self.case.start_run("prove", checkpoint=saved).status_code, 409)
                with self.assertRaises(ValueError):
                    self.result()
            path.write_bytes(data)
        self.assertEqual(web._saved_run("prove")["id"], saved)
        self.case.launch.assert_not_called()


class BumpDashboardTests(migration.SetupFixture):
    def setUp(self):
        """Use local Git and stop before checkout. Do not start a worker."""
        super().setUp()
        self.enterContext(patch.multiple(web, ROOT_DIR=self.paths.unity, FORUM_DIR=self.paths.forum,
                                         _run_state={"proc": None}))
        git = bump_setup._git

        def interrupt(root, *args):
            if args[:2] == ("worktree", "add"):
                raise InterruptedError
            return git(root, *args)

        with patch.object(bump_setup, "_git", interrupt), self.assertRaises(InterruptedError):
            bump_setup.prepare(self.paths, migration.VERSION, {})

    def resume(self):
        """Publish the real preparation records. Simulate the compiler and dependency checks."""
        with patch.object(bump_setup, "verify_toolchain", return_value={}), \
                patch.object(migration.deps, "resolve_dependencies", return_value={"status": "resolved"}), \
                patch.object(bump_setup, "discover_scope", side_effect=self.fake_scope):
            return bump_setup.resume(self.paths)

    def test_prepare_checkpoint_rejects_a_changed_request(self):
        saved = web._saved_run("bump")
        self.assertTrue(saved and saved["id"])
        self.assertEqual(web.api_run_start(dict(command="bump", dry=True))["argv"], ["bump", "--continue"])
        active = self.paths.unity / "bump/active.json"
        pointer = json.loads(active.read_text())
        pointer["request"]["modules"] = ["Other"]
        active.write_text(json.dumps(pointer))
        self.assertEqual(web._saved_run("bump"), {"id": None})
        with patch.object(web.subprocess, "Popen") as launch:
            self.assertEqual(web.api_run_start(dict(command="bump", checkpoint=saved["id"])).status_code, 409)
        launch.assert_not_called()

    def test_snapshot_and_checkpoint_reject_a_changed_migration(self):
        with self.assertRaisesRegex(ValueError, "not yet available"):
            validation.snapshot(self.root, "bump")
        target = self.resume()
        self.assertTrue(validation.snapshot(self.root, "bump")["bump"])
        self.assertTrue(web._saved_run("bump")["id"])
        path = target.unity / "bump/migration.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "modules": ["Other"]}))
        self.assertEqual(web._saved_run("bump"), {"id": None})
        with self.assertRaises(ValueError):
            validation.snapshot(self.root, "bump")

    def test_preparation_only_accepts_a_native_stop_request(self):
        self.assertTrue(web._compiler_bump_workspace())
        with patch.object(web, "_current_run", return_value=dict(running=True, command="bump")), \
                patch("os.killpg", side_effect=AssertionError), patch("os.kill", side_effect=AssertionError):
            self.assertEqual(web.api_run_stop(dict(mode="force")).status_code, 409)
            self.assertEqual(web.api_run_stop(dict(mode="safe"))["mode"], "native_request")
        self.assertTrue((self.paths.unity / "stop-requested").is_file())

    def test_launch_clears_stale_markers_before_starting_the_controller(self):
        target = self.resume()
        markers = [p.unity / "stop-requested" for p in (self.paths, target)]
        for path in markers:
            path.touch()
        checkpoint = web._saved_run("bump")["id"]
        with patch.object(web.subprocess, "Popen") as launch:
            launch.return_value.pid = 1
            reply = web.api_run_start(dict(command="bump", checkpoint=checkpoint))
        self.assertEqual(reply["argv"], ["bump", "--continue"])
        launch.assert_called_once()
        self.assertFalse(any(p.exists() for p in markers))
