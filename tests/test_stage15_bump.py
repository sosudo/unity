"""Interrupt local Git preparation. Do not contact a provider or run Lake."""
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_bump_workflow_setup as fixture
from unity import bump
from unity.bump import bump_dependencies as deps, bump_setup as setup, bump_tasks, bump_workflow


class Interrupted(RuntimeError):
    """Stop between two writes."""


class BumpPreparationRecovery(fixture.SetupFixture):
    """Test continuation from the first saved request to the first worker."""

    def setUp(self):
        super().setUp()
        self.active = self.paths.unity / "bump/active.json"
        self.pins = {"dep": fixture.A}
        self.options = {"project_scope": "all", "modules": ["Extra"], "lake_args": ["-Kenv=dev"]}
        for owner, name, result in (
            (setup, "verify_toolchain", {}),
            (deps, "resolve_dependencies", {"status": "resolved"}),
            (setup, "discover_scope", self.fake_scope(self.root)),
        ):
            mock = patch.object(owner, name, return_value=result)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def start(self):
        return setup.prepare(self.paths, fixture.VERSION, self.pins, **self.options)

    def interrupt(self, owner, method, match, operation=None):
        original = getattr(owner, method)

        def stop(*args, **kwargs):
            result = original(*args, **kwargs)
            if match(*args):
                raise Interrupted(method)
            return result

        with patch.object(owner, method, stop), self.assertRaises(Interrupted):
            (operation or self.resume)()

    def resume(self):
        return setup.resume(self.paths)

    def pending(self):
        self.interrupt(setup, "_json", lambda path, record: path == self.active, self.start)
        self.pointer = json.loads(self.active.read_text())
        self.target = Path(self.pointer["target_path"])
        self.assertFalse(self.target.parent.exists())

    def after_checkout(self):
        self.interrupt(setup, "_git", lambda root, *argv: argv[:2] == ("worktree", "add"), self.start)
        self.assertTrue(self.active.is_file())
        self.pointer = json.loads(self.active.read_text())
        self.target = Path(self.pointer["target_path"])

    def test_continue_after_each_step_uses_one_request_and_one_checkout(self):
        self.pending()
        request = setup.pending_request(self.paths, self.pointer)
        self.assertEqual(request["original_commit"], self.git("rev-parse", "HEAD"))
        self.assertEqual(request["dependency_pins"], self.pins)
        self.assertEqual(request["target_version"], fixture.VERSION)
        for key, value in self.options.items():
            self.assertEqual(request[key], value)
        self.assertNotIn("not-a-real-secret", self.active.read_text())
        self.interrupt(Path, "mkdir", lambda path, *_: path == self.target.parent)
        self.interrupt(setup, "_git", lambda root, *argv: argv[:2] == ("worktree", "add"))
        paths = setup._paths(self.target)
        for directory in (paths.unity, paths.forum, paths.logs, paths.artifacts, paths.unity / "bump"):
            self.interrupt(Path, "mkdir", lambda path, *_: path == directory)
        for name in ("UNITY.md", "agents.yaml", ".env"):
            copy = paths.unity / name
            self.interrupt(os, "link", lambda src, dest: dest == copy)
            self.assertEqual(copy.read_bytes(), (self.paths.unity / name).read_bytes())
            self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
        for record in (paths.unity / "bump-origin.json", paths.unity / "bump/migration.json", self.active):
            self.interrupt(setup, "_json", lambda path, data: path == record)
        self.assertEqual(json.loads((paths.unity / "bump/migration.json").read_text()), request)
        self.verify_toolchain.assert_not_called()
        self.assertEqual(self.resume(), paths)
        self.assertEqual(self.resume(), paths)
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 2)
        self.resolve_dependencies.assert_called_once_with(
            self.target, fixture.VERSION, self.pins, lake_args=self.options["lake_args"])
        self.discover_scope.assert_called_once_with(self.target, **self.options)
        self.assertEqual(json.loads(self.active.read_text())["status"], "ready")

    def test_resume_between_branch_creation_and_checkout(self):
        self.interrupt(setup, "_json", lambda path, record: path.name == "state.json", self.start)
        pointer = json.loads(self.active.read_text())
        branch = "unity/" + pointer["run_id"]
        self.git("branch", branch)
        paths = self.resume()
        self.assertEqual(paths.project_root, Path(pointer["target_path"]))
        self.assertEqual(self.git("branch", "--show-current", root=paths.project_root), branch)

    def test_mismatch_or_corruption_does_not_start_a_checkout(self):
        self.pending()
        for options in ({"version": "v4.33.1"}, {"pins": {"dep": fixture.B}}, {"project_scope": "build"},
                        {"modules": ["Other"]}, {"lake_args": ["-Kenv=prod"]}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                setup.resume(self.paths, **options)
        saved = self.active.read_bytes()
        self.pointer["request"]["modules"] = []
        self.active.write_text(json.dumps(self.pointer))
        with self.assertRaises(ValueError):
            self.resume()
        self.active.write_bytes(saved)
        for name in ("UNITY.md", "agents.yaml", ".env"):
            path = self.paths.unity / name
            data = path.read_bytes()
            path.write_text("changed")
            with self.assertRaises(ValueError):
                self.resume()
            path.write_bytes(data)
        self.git("commit", "--allow-empty", "-qm", "later source")
        with self.assertRaises(ValueError):
            self.resume()
        self.assertEqual(self.active.read_bytes(), saved)
        self.assertFalse(self.target.parent.exists())
        self.verify_toolchain.assert_not_called()

    def test_leave_unidentified_or_redirected_work_in_place(self):
        self.after_checkout()
        saved = self.active.read_bytes()
        for name in ("Fixture.lean", "Other.lean", ".lake/cache", ".unity/.env", ".unity/bump-origin.json",
                     ".unity/bump/migration.json", ".unity/bump/setup.json"):
            path = self.target / name
            path.parent.mkdir(exist_ok=True, parents=True)
            before = path.read_bytes() if path.exists() else None
            path.write_text('{"unidentified": true}')
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.resume()
            self.assertEqual(path.read_text(), '{"unidentified": true}')
            self.assertFalse((self.target / ".unity/agents.yaml").exists())
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before)
        private = self.target / ".unity/.env"
        private.symlink_to(self.paths.env)
        with self.assertRaises(ValueError):
            self.resume()
        self.assertTrue(private.is_symlink())
        private.unlink()
        self.git("checkout", "-qb", "unrelated", root=self.target)
        with self.assertRaises(ValueError):
            self.resume()
        self.assertEqual(self.git("branch", "--show-current", root=self.target), "unrelated")
        self.assertEqual(self.active.read_bytes(), saved)
        self.verify_toolchain.assert_not_called()

    def test_changed_work_after_checkout_survives_the_first_setup(self):
        self.interrupt(setup, "_json", lambda path, data: path == self.active and "request" not in data, self.start)
        target = Path(json.loads(self.active.read_text())["target_path"])
        toolchain = target / "lean-toolchain"
        previous = toolchain.read_bytes()
        toolchain.write_text("other work")
        with self.assertRaises(ValueError):
            self.resume()
        self.assertEqual(toolchain.read_text(), "other work")
        self.verify_toolchain.assert_not_called()
        toolchain.write_bytes(previous)

        def replace_pointer(*args):
            self.active.write_text('{"different": true}')
            return {}

        self.verify_toolchain.side_effect = replace_pointer
        with self.assertRaises(ValueError):
            self.resume()
        self.assertEqual(json.loads(self.active.read_text()), {"different": True})

    def test_resume_preserves_unexpected_changes_after_the_first_setup_record(self):
        self.resolve_dependencies.side_effect = Interrupted
        with self.assertRaises(Interrupted):
            self.start()
        self.resolve_dependencies.side_effect = None
        target = Path(json.loads(self.active.read_text())["target_path"])
        toolchain = target / "lean-toolchain"
        receipt = target / ".unity/bump/setup.json"
        for path, value in ((toolchain, "other work"),
                            (receipt, json.dumps({**json.loads(receipt.read_text()), "modules": []}))):
            original = path.read_bytes()
            path.write_text(value)
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                self.resume()
            self.assertEqual(path.read_text(), value)
            path.write_bytes(original)
        self.assertEqual(self.resume().project_root, target)

    def test_early_interruption_retains_exact_checks_and_initial_state(self):
        checks = [["lake", "build", "Fixture"], ["lake", "test"]]
        roster = SimpleNamespace(agents=[SimpleNamespace(name="Ada")])
        with patch.object(bump, "load_roster", return_value=roster):
            self.interrupt(setup, "_json", lambda path, data: path == self.active,
                           lambda: asyncio.run(bump._run_bump(self.paths, False, fixture.VERSION, required_checks=checks)))
        self.assertEqual(json.loads(self.active.read_text()).get("request", {}).get("required_checks"), checks)
        paths = self.resume()
        migration = paths.unity / "bump/migration.json"
        saved = migration.read_bytes()
        migration.write_text(json.dumps({**json.loads(saved), "required_checks": []}))
        with self.assertRaises(ValueError):
            self.resume()
        migration.write_bytes(saved)
        self.interrupt(bump_tasks, "initialize", lambda *_: True, lambda: asyncio.run(bump_workflow.run(paths, None)))
        with patch.object(bump_workflow, "Controller", side_effect=Interrupted), self.assertRaises(Interrupted):
            asyncio.run(bump_workflow.run(self.resume(), None, required_checks=[checks[0], ["lake", "build", "Extra"]]))
        state = bump_tasks.load(paths.forum)
        self.assertEqual(state["setup"], setup.read_setup(paths))
        self.assertEqual(state["main_sha"], self.git("rev-parse", "HEAD", root=paths.project_root))
        self.assertEqual(state["required_project_checks"], [*checks, ["lake", "build", "Extra"]])
        self.assertEqual(state["project_check_revision"], 1)

    def test_pending_stop_requests_reach_target_before_dispatch(self):
        self.pending()
        source = self.paths.unity / "stop-requested"
        target = self.target / ".unity/stop-requested"
        source.write_text("stale")
        roster = SimpleNamespace(agents=[SimpleNamespace(name="Ada")])

        def request_stop(*args):
            self.assertFalse(source.exists())
            source.write_text("new")
            return {}

        async def check(*args, **kwargs):
            self.assertTrue(target.exists())
            raise Interrupted

        self.verify_toolchain.side_effect = request_stop
        with patch.dict(os.environ), patch.object(bump, "load_roster", return_value=roster), \
             patch.object(bump_workflow, "run", side_effect=check), self.assertRaises(Interrupted):
            os.environ.pop("UNITY_WEB_ARGS", None)
            asyncio.run(bump._run_bump(self.paths, True))

    def test_dashboard_stop_during_checkout_does_not_replace_a_later_target_stop(self):
        self.pending()
        source = self.paths.unity / "stop-requested"
        target = self.target / ".unity/stop-requested"
        source.write_text("early")
        roster = SimpleNamespace(agents=[SimpleNamespace(name="Ada")])

        def request_stop(*args):
            self.assertEqual(source.read_text(), "early")
            target.write_text("later")
            return {}

        async def check(*args, **kwargs):
            self.assertEqual(target.read_text(), "later")
            raise Interrupted

        self.verify_toolchain.side_effect = request_stop
        with patch.dict(os.environ, UNITY_WEB_ARGS='["bump", "--continue"]'), \
             patch.object(bump, "load_roster", return_value=roster), \
             patch.object(bump_workflow, "run", side_effect=check), self.assertRaises(Interrupted):
            asyncio.run(bump._run_bump(self.paths, True))
