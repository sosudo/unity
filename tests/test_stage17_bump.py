"""Interrupt Bump preparation before and after each publication. Use only local Git fixtures."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_bump_workflow_setup as fixture
from unity.bump import _Preparation, artifacts, bump_dependencies as deps, bump_setup as setup, bump_tasks, bump_workflow


class Stop(RuntimeError):
    """Interrupt the controller after a persistent change."""


class PreparationTests(fixture.SetupFixture):
    def setUp(self):
        super().setUp()
        self.requirement()
        self.manifest([self.package()])
        self.git("add", "lakefile.toml", "lake-manifest.json")
        self.git("commit", "-qm", "initial dependency")
        self.initial = self.git("rev-parse", "HEAD")
        self.active = self.paths.unity / "bump/active.json"
        self.enterContext(patch.object(setup, "verify_toolchain", return_value={}))
        self.scope = self.enterContext(patch.object(setup, "discover_scope", side_effect=self.fake_scope))
        self.update = self.enterContext(patch.object(deps, "_run", side_effect=self.resolve))

    def resolve(self, root, args, **kwargs):
        self.assertEqual(args, ["lake", "--keep-toolchain", "update"])
        self.manifest([self.package(revision=fixture.B)], root=root)
        return fixture.completed(args)

    def start(self):
        return setup.prepare(self.paths, fixture.VERSION, {"dep": fixture.B},
                             required_checks=[["lake", "build", "Fixture"]])

    def target(self):
        return Path(json.loads(self.active.read_text())["target_path"])

    def interrupt(self, owner, name, condition, action):
        original = getattr(owner, name)

        def cut(*args, **kwargs):
            value = original(*args, **kwargs)
            if condition(*args):
                raise Stop(name)
            return value

        with patch.object(owner, name, cut), self.assertRaises(Stop):
            action()

    def test_resume_after_pin_edit_does_not_accept_unidentified_inputs(self):
        self.interrupt(artifacts, "_atomic_write", lambda path, data: path.name == "lakefile.toml", self.start)
        root = self.target()
        self.assertIn(fixture.B, (root / "lakefile.toml").read_text())
        for name in ("lakefile.toml", "lake-manifest.json", "Fixture.lean", ".unity/bump/preparation.json"):
            path = root / name
            before = path.read_bytes()
            path.write_text("{}")
            with self.subTest(name=name), self.assertRaises(ValueError):
                setup.resume(self.paths)
            self.assertEqual(path.read_text(), "{}")
            path.write_bytes(before)
        self.update.assert_not_called()
        self.assertEqual(setup.resume(self.paths).project_root, root)
        self.update.assert_called_once()

    def test_interrupted_unconfirmed_manifest_is_never_replaced(self):
        def interrupted(*args, **kwargs):
            self.resolve(*args, **kwargs)
            raise Stop

        self.update.side_effect = interrupted
        with self.assertRaises(Stop):
            self.start()
        path = self.target() / "lake-manifest.json"
        before = path.read_bytes()
        self.update.side_effect = self.resolve
        with self.assertRaises(ValueError):
            setup.resume(self.paths)
        self.assertEqual(path.read_bytes(), before)
        self.update.assert_called_once()

    def test_update_without_a_saved_receipt_keeps_the_manifest(self):
        self.interrupt(_Preparation, "lake_result", lambda *_: True, self.start)
        path = self.target() / "lake-manifest.json"
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            setup.resume(self.paths)
        self.assertEqual(path.read_bytes(), before)
        self.update.assert_called_once()

    def test_missing_dependency_receipt_keeps_the_manifest(self):
        with patch.object(deps, "_write_json", side_effect=Stop), self.assertRaises(Stop):
            self.start()
        path = self.target() / "lake-manifest.json"
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            setup.resume(self.paths)
        self.assertEqual(path.read_bytes(), before)
        self.update.assert_called_once()

    def test_resume_just_before_ready_publication_uses_the_saved_result(self):
        publish = setup._json
        records = []

        def cut(path, record):
            if path.name == "setup.json" and record["phase"] == "ready":
                records.append(record)
                raise Stop
            publish(path, record)

        with patch.object(setup, "_json", cut), self.assertRaises(Stop):
            self.start()
        paths = setup.resume(self.paths)
        self.assertEqual(setup.read_setup(paths), records[0])
        self.scope.assert_called_once()
        self.update.assert_called_once()

    def test_published_dependency_update_and_scope_are_not_repeated(self):
        self.interrupt(deps, "_write_json", lambda p, data: p.name == "dependency-resolution.json", self.start)
        path = self.target() / ".unity/bump/dependency-resolution.json"
        saved = path.read_bytes()
        path.write_text("{}")
        with self.assertRaises(ValueError):
            setup.resume(self.paths)
        path.write_bytes(saved)
        self.interrupt(setup, "_json", lambda p, data: p.name == "setup.json" and data["phase"] == "ready",
                       lambda: setup.resume(self.paths))
        paths = setup.resume(self.paths)
        self.assertEqual(setup.read_setup(paths)["dependencies"], json.loads(saved))
        self.scope.assert_called_once()
        self.update.assert_called_once()

    def test_initial_publication_rejects_receipt_and_configuration_changes(self):
        def ready(path, data):
            return path.name == "setup.json" and data["phase"] == "ready"
        self.interrupt(setup, "_json", ready, self.start)
        root = self.target()
        for name in ("lakefile.toml", "lake-manifest.json", ".unity/bump/setup.json"):
            path = root / name
            data = path.read_bytes()
            path.write_bytes(data + b" ")
            with self.assertRaises(ValueError):
                setup.resume(self.paths)
            self.assertEqual(json.loads(self.active.read_text())["status"], "preparing")
            path.write_bytes(data)
        self.assertEqual(setup.resume(self.paths).project_root, root)

    def test_initial_plan_cannot_change_between_initialization_and_publication(self):
        paths = self.start()
        self.interrupt(bump_tasks, "initialize", lambda *_: True, lambda: asyncio.run(bump_workflow.run(paths, None)))
        path = paths.forum / bump_tasks.STATE_FILE
        original = path.read_bytes()
        for change in ({"run_id": "unrelated"}, {"setup": {}}, {"main_sha": "b" * 40},
                       {"required_project_checks": [["lake", "test"]]}, {"phase": "repairing"}):
            path.write_text(json.dumps(dict(json.loads(original), **change)))
            before = path.read_bytes()
            with patch.object(bump_workflow, "Controller", side_effect=AssertionError), self.assertRaises(ValueError):
                asyncio.run(bump_workflow.run(paths, None))
            self.assertEqual(path.read_bytes(), before)
        path.write_bytes(original)
        with patch.object(bump_workflow, "Controller", side_effect=Stop), self.assertRaises(Stop):
            asyncio.run(bump_workflow.run(paths, None))
        self.assertEqual(bump_tasks.load(paths.forum)["required_project_checks"], [["lake", "build", "Fixture"]])

    def test_plan_still_matches_after_required_checks_are_published(self):
        paths = self.controller().paths
        path = paths.forum / bump_tasks.STATE_FILE
        original = json.loads(path.read_bytes())
        self.assertEqual(original["revision"], 2)
        for change in ({"config": dict(original["config"], pins={})}, {"setup": {}},
                       {"required_project_checks": []}, {"required_project_checks": [["lake", "test"]]}):
            path.write_text(json.dumps(dict(original, **change)))
            before = path.read_bytes()
            with patch.object(bump_workflow, "Controller", side_effect=AssertionError), self.assertRaises(ValueError):
                asyncio.run(bump_workflow.run(paths, None))
            self.assertEqual(path.read_bytes(), before)
        path.write_text(json.dumps(original))
        with patch.object(bump_workflow, "Controller", side_effect=Stop), self.assertRaises(Stop):
            asyncio.run(bump_workflow.run(paths, None, required_checks=[["lake", "test"]]))
        self.assertEqual(bump_tasks.load(paths.forum)["required_project_checks"],
                         [["lake", "build", "Fixture"], ["lake", "test"]])

    def controller(self):
        paths = self.start()
        with patch.object(bump_workflow, "Controller", side_effect=Stop), self.assertRaises(Stop):
            asyncio.run(bump_workflow.run(paths, None))
        roster = SimpleNamespace(agents=[SimpleNamespace(name="primary")])
        roster.primary = roster.agents[0]
        return bump_workflow.Controller(paths, roster)

    def test_staged_edits_and_changed_configuration_are_not_committed(self):
        controller = self.controller()
        root = self.target()
        data = controller.state()["setup"]
        path = root / "Fixture.lean"
        path.write_text("private")
        self.git("add", path.name, root=root)
        with self.assertRaises(ValueError):
            controller.commit_setup(data)
        self.assertEqual(self.git("rev-parse", "HEAD", root=root), self.initial)
        self.assertEqual(self.git("show", ":Fixture.lean", root=root), "private")
        self.git("restore", "--staged", path.name, root=root)
        (root / "lakefile.toml").write_text("private configuration")
        with self.assertRaises(ValueError):
            controller.commit_setup(data)
        self.assertEqual(self.git("diff", "--cached", "--name-only", root=root), "")
        self.assertEqual(path.read_text(), "private")

    def test_same_commit_on_another_branch_is_not_a_migration_target(self):
        controller = self.controller()
        root = self.target()
        self.git("switch", "-qc", "other", root=root)
        with self.assertRaises(ValueError):
            setup.resume(self.paths)
        with self.assertRaises(ValueError):
            controller.commit_setup(controller.state()["setup"])
        self.assertFalse((controller.paths.forum / "setup-integration.json").exists())
        self.assertFalse(self.git("diff", "--cached", "--name-only", root=root))
        self.assertEqual(self.git("rev-parse", "HEAD", root=root), self.initial)

    def test_changed_state_stops_before_staging_or_moving_the_branch(self):
        controller = self.controller()
        root = self.target()
        path = controller.paths.forum / bump_tasks.STATE_FILE
        original = json.loads(path.read_bytes())
        for stage, action in (("staging", lambda: controller.commit_setup(original["setup"])),
                              ("prepared", controller.recover_setup)):
            self.interrupt(bump_workflow, "write_json", lambda p, record: record.get("status") == stage, action)
            tree = self.git("write-tree", root=root)
            for change in ({"config": dict(original["config"], revision=5)}, {"setup": {}}):
                path.write_text(json.dumps(dict(original, **change)))
                before = path.read_bytes()
                with self.subTest(stage=stage, change=change), self.assertRaises(ValueError):
                    controller.recover_setup()
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.git("write-tree", root=root), tree)
                self.assertEqual(self.git("rev-parse", "HEAD", root=root), self.initial)
            path.write_text(json.dumps(original))
        controller.recover_setup()
        self.assertEqual(self.git("rev-parse", "HEAD^", root=root), self.initial)

    def test_interruption_at_each_configuration_step_publishes_one_exact_commit(self):
        controller = self.controller()
        root = self.target()
        note = root / "vendor/private"
        note.parent.mkdir()
        note.write_text("private")
        data = controller.state()["setup"]
        journal = controller.paths.forum / "setup-integration.json"
        self.interrupt(bump_workflow, "write_json", lambda p, msg: p == journal and msg.get("status") == "staging",
                       lambda: controller.commit_setup(data))
        self.assertFalse(self.git("diff", "--cached", "--name-only", root=root))
        self.interrupt(bump_workflow, "git", lambda _, *args: args[0] == "add", controller.recover_setup)
        self.interrupt(bump_workflow, "write_json", lambda p, msg: p == journal and msg.get("status") == "prepared",
                       controller.recover_setup)
        self.interrupt(bump_workflow, "git", lambda _, *args: args[0] == "update-ref", controller.recover_setup)
        self.interrupt(bump_tasks, "_write", lambda *_: True, controller.recover_setup)
        self.interrupt(bump_workflow, "write_json", lambda p, msg: p.name == "setup.json", controller.recover_setup)
        controller.recover_setup()
        controller.recover_setup()
        state = controller.state()
        self.assertEqual(state["config"]["revision"], 1)
        self.assertEqual(state["main_sha"], self.git("rev-parse", "HEAD", root=root))
        self.assertEqual(self.git("rev-parse", "HEAD^", root=root), self.initial)
        self.assertEqual(self.git("ls-files", "vendor", root=root), "")
        self.assertEqual(note.read_text(), "private")
        self.assertEqual([e["kind"] for e in state["events"]].count("configuration"), 1)

    def test_changed_index_and_moved_branch_stop_recovery(self):
        controller = self.controller()
        root = self.target()
        data = controller.state()["setup"]
        self.interrupt(bump_workflow, "git", lambda _, *args: args[0] == "add", lambda: controller.commit_setup(data))
        path = root / "Notes.lean"
        path.write_text("other work")
        self.git("add", path.name, root=root)
        before = self.git("write-tree", root=root)
        with self.assertRaises(ValueError):
            controller.recover_setup()
        self.assertEqual(self.git("write-tree", root=root), before)
        self.git("restore", "--staged", path.name, root=root)
        self.git("switch", "-qc", "other", root=root)
        with self.assertRaises(ValueError):
            controller.recover_setup()
        self.assertEqual(self.git("rev-parse", "HEAD", root=root), self.initial)
        self.assertEqual(path.read_text(), "other work")
