"""Check dashboard continuation and JSON input types without a live worker."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from asyncclick.testing import CliRunner
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.exceptions import ToolError

from unity import aristotle, artifacts, cli
from unity.config import Paths
from unity.forum import (autoformalize_server, bump_server, bump_workflow_server,
                         formalize_server, optimize_server, server, solve_server, web)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.unity = self.root / ".unity"
        self.forum = self.unity / "forum"
        self.forum.mkdir(parents=True)
        self.enterContext(patch.multiple(web, ROOT_DIR=self.unity, FORUM_DIR=self.forum, _run_state={"proc": None}))
        self.launch = self.enterContext(patch.object(web.subprocess, "Popen"))
        self.launch.return_value.pid = 12
        self.client = TestClient(web.app)

    def write(self, name, **data):
        path = self.unity / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return path

    def project(self):
        return self.client.get("/api/project").json()["continuations"]

    def start_run(self, command, **kwargs):
        return self.client.post("/api/run", json={"command": command, **kwargs})

    def test_general_posts_cannot_select_any_command(self):
        self.write("forum/global.json", posts=[{"content": "old discussion"}])
        self.assertTrue(web._forum_nonempty())
        self.assertEqual(self.project(), dict.fromkeys(web._COMMANDS))
        for command in web._COMMANDS:
            with self.subTest(command=command):
                reply = self.start_run(command, dry=True, metric="size")
                self.assertNotIn("--continue", reply.json()["argv"])
                self.assertEqual(self.start_run(command, **{"continue": True}).status_code, 409)
        self.launch.assert_not_called()

    def test_each_saved_run_selects_only_its_command_without_posts(self):
        for command, path, data in (
            ("create", "state.json", {"command": "create", "phase": "creation", "ts": 10}),
            ("verify", "state.json", {"command": "verify", "phase": "critic", "ts": 11}),
            ("prove", "forum/prove-state.json", {"declarations": {"lemma": {}}}),
            ("solve", "forum/solve-state.json", {"run_id": "s"}),
            ("autoformalize", "forum/autoformalize/autoformalize-state.json", {"run_id": "a"}),
            ("formalize", "forum/formalize/formalize-state.json", {"run_id": "f"}),
            ("bump", "forum/bump/bump-state.json", {"run_id": "b"}),
            ("optimize", "forum/optimize/optimize-workflow.json", {
                "run_id": "o", "metric": {"name": "size"}, "scope": {"targets": "A, B"}}),
        ):
            with self.subTest(command=command):
                record = self.write(path, **data)
                runs = self.project()
                self.assertEqual([cmd for cmd in runs if runs[cmd]], [command])
                self.assertTrue(runs[command]["id"])
                self.assertIn("--continue", self.start_run(command, dry=True).json()["argv"])
                record.unlink()
        self.launch.assert_not_called()

    def test_cross_command_replaced_or_missing_checkpoint_blocks_launch(self):
        self.write("forum/solve-state.json", run_id="same")
        self.write("forum/formalize/formalize-state.json", run_id="same")
        saved = self.project()["solve"]["id"]
        self.assertEqual(self.start_run("formalize", checkpoint=saved).status_code, 409)
        self.assertEqual(self.start_run("solve", **{"continue": True}).status_code, 409)
        path = self.write("forum/solve-state.json", run_id="new")
        self.assertEqual(self.start_run("solve", checkpoint=saved).status_code, 409)
        path.unlink()
        self.assertEqual(self.start_run("solve", checkpoint=saved).status_code, 409)
        self.launch.assert_not_called()

    def test_matching_checkpoint_starts_only_the_selected_command(self):
        self.write("state.json", command="verify", phase="done")
        self.write("forum/solve-state.json", run_id="solve-123")
        saved = self.project()["solve"]["id"]
        reply = self.start_run("solve", checkpoint=saved, **{"continue": True})
        self.assertEqual(reply.json()["argv"], ["solve", "--continue"])
        self.assertEqual(json.loads(self.launch.call_args.kwargs["env"]["UNITY_WEB_ARGS"]), reply.json()["argv"])
        self.assertEqual(json.loads(web._run_state_path().read_text())["checkpoint"], saved)
        self.assertIn("checkpoint: RUN_CHECKPOINT", web.APP_HTML)
        self.assertNotIn("PROJECT['continue']", web.APP_HTML)

    def test_corrupt_wrong_owner_or_redirected_records_cannot_authorize_continuation(self):
        path = self.write("forum/solve-state.json", pipeline="prove", run_id="x")
        for value in (path.read_text(), '{"run_id":', '{"run_id":false}', '{"root":"elsewhere","run_id":"a"}'):
            path.write_text(value)
            self.assertEqual(self.project()["solve"], {"id": None})
            self.assertEqual(self.start_run("solve", checkpoint=None).status_code, 409)
            self.assertEqual(path.read_text(), value)
        path.unlink()
        path.symlink_to(self.write("redirect", run_id="redirect"))
        self.assertEqual(self.start_run("solve", checkpoint=None).status_code, 409)
        self.launch.assert_not_called()

    def test_preserve_explicit_fresh_start_and_dry_previews(self):
        self.write("forum/solve-state.json", run_id="s")
        self.assertEqual(self.start_run("solve", dry=True, **{"continue": False}).json()["argv"], ["solve"])
        self.assertEqual(self.start_run("bump", dry=True, **{"continue": True}).json()["argv"], ["bump", "--continue"])
        self.launch.assert_not_called()
        self.assertEqual(self.start_run("solve", **{"continue": False}).json()["argv"], ["solve"])
        self.launch.assert_called_once()

    def test_invalid_types_and_positional_options_cannot_set_continuation(self):
        for command, data in (("create", {"continue": "false"}), ("solve", {"dry": 0}),
                              ("bump", {"version": "--continue"}), ("optimize", {"metric": "--continue.md"})):
            self.assertEqual(self.start_run(command, **data).status_code, 400)
        self.launch.assert_not_called()

    def test_optimize_uses_the_saved_metric_and_targets(self):
        self.write("forum/optimize/optimize-workflow.json", run_id="o", root=str(self.root),
                   metric={"name": "size"}, scope={"targets": "A, B"})
        saved = self.project()["optimize"]["id"]
        for changes in ({"targets": "A"}, {"metric": "speed"}):
            self.assertEqual(self.start_run("optimize", checkpoint=saved, **changes).status_code, 409)
        self.launch.assert_not_called()
        self.assertEqual(self.start_run("optimize", checkpoint=saved).json()["argv"],
                         ["optimize", "size", "--targets", "A, B", "--continue"])

    def test_bump_target_must_match_the_source_run(self):
        run_id = "bump-0123456789ab"
        target = f"bump/{run_id}/target"
        owner = {"run_id": run_id, "project_root": str(self.root), "target_path": str(self.unity / target)}
        self.write("bump/active.json", **owner)
        self.write(f"{target}/.unity/bump-origin.json", **owner)
        name = f"{target}/.unity/forum/bump/bump-workflow.json"
        self.write(name, run_id=run_id)
        saved = web._saved_run("bump")["id"]
        self.assertTrue(saved)
        self.write(name, run_id="bump-aaaaaaaaaaaa")
        self.assertEqual(self.start_run("bump", checkpoint=saved).status_code, 409)
        self.launch.assert_not_called()


class InputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = Paths.from_unity_dir(root / ".unity")
        self.paths.forum.mkdir(parents=True)
        self.enterContext(patch.multiple(server, FORUM_DIR=self.paths.forum, PROJECT_ROOT=root, ICRL_ENABLED=True))
        record = artifacts.store_text(self.paths.artifacts, "abc", kind="test")
        self.item = {"artifact_id": record["artifact_id"]}

    async def test_mcp_checks_integer_and_boolean_types_before_execution(self):
        async with Client(server.mcp) as client:
            for offset in (True, 1.0, "1", None):
                with self.subTest(offset=offset), self.assertRaisesRegex(ToolError, "offset"):
                    await client.call_tool("artifact_read", {**self.item, "offset": offset})
            for drain in (1, "true", "false"):
                with self.subTest(drain=drain), self.assertRaisesRegex(ToolError, "drain"):
                    await client.call_tool("forum_check_balance", {"author": "Ada", "drain": drain})
            result = await client.call_tool("artifact_read", {**self.item, "offset": 1})
            self.assertEqual(result.data["content"], "bc")

    async def test_all_profile_servers_check_arguments(self):
        with patch.object(bump_server, "_COMPILER_WORKFLOW", False):
            for service in (solve_server, autoformalize_server, formalize_server, bump_server,
                            bump_workflow_server, optimize_server):
                profile = next(iter(service.PROFILE_TOOLS))
                with self.subTest(service=service.__name__):
                    async with Client(service.build_server(profile)) as client:
                        with self.assertRaisesRegex(ToolError, "offset"):
                            await client.call_tool("artifact_read", {**self.item, "offset": "1"})

    async def test_prove_control_keeps_the_private_tool_list_and_checks_wrapped_arguments(self):
        with patch.dict(os.environ, UNITY_AGENT_NAME="Ada", UNITY_PROVE_CONDITION="A"), \
             patch.object(server.prove_store, "load_state", return_value={"condition": "A"}):
            async with Client(server.prove_server()) as client:
                self.assertNotIn("forum_post", {tool.name for tool in await client.list_tools()})
                with self.assertRaisesRegex(ToolError, "offset"):
                    await client.call_tool("artifact_read", {**self.item, "offset": "1"})

    async def test_aristotle_checks_arguments_without_a_provider_call(self):
        with patch.object(aristotle.Project, "list_projects", new_callable=AsyncMock) as mock:
            async with Client(aristotle.mcp) as client:
                with self.assertRaisesRegex(ToolError, "limit"):
                    await client.call_tool("aristotle_list", {"limit": True})
            mock.assert_not_called()

    async def test_cli_aliases_do_not_convert_numeric_strings_or_booleans(self):
        runner = CliRunner()
        with patch("unity.config.load_paths", return_value=self.paths):
            for alias in ("forum", "unity-forum"):
                invalid = await runner.invoke(cli.mcp, [alias, "artifact_read", "--args-file", "-"],
                                              input=json.dumps({**self.item, "offset": True}))
                self.assertIsInstance(invalid.exception, ToolError)
                valid = await runner.invoke(cli.mcp, [alias, "artifact_read", json.dumps({**self.item, "offset": 1})])
                self.assertEqual(valid.exit_code, 0, valid.exception)
                self.assertEqual(json.loads(valid.output)["content"], "bc")
