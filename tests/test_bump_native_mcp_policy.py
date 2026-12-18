"""Offline transport authorization/environment regressions; no providers or proofs."""

import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from openai_codex.types import ReasoningEffort
from unity.bump import bump_spawn
from unity.forum import bump_server, bump_workflow_server
from unity.config import Agent


def servers_for(phase, *, workflow=False):
    return {
        "unity-forum": {"command": sys.executable, "args": [
            "-m", "unity.forum.bump_workflow_server" if workflow else "unity.forum.bump_server",
            "--forum-dir", "/fixture/.unity/forum/bump",
            "--project-root", "/fixture", "--profile", phase]},
        "lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
        "axle": {"command": "uvx", "args": ["--from", "axiom-axle-mcp", "axle-mcp-server"],
                 "env": {"AXLE_API_KEY": "fixture-only"}},
        "aristotle": {"command": sys.executable, "args": ["-m", "unity.aristotle"],
                      "env": {"ARISTOTLE_API_KEY": "fixture-only"}},
    }


def agent():
    return Agent("Luna1", "fixture", "openai", "codex", 1., None, None, None, None, True)


class BumpNativePolicyTests(unittest.TestCase):
    def test_workflow_transport_authorizes_exact_new_catalog(self):
        for phase, tools in bump_workflow_server.PROFILE_TOOLS.items():
            with self.subTest(phase=phase):
                policy = bump_spawn._bump_codex_tool_policy(servers_for(phase, workflow=True), phase)
                self.assertEqual(policy["unity-forum"], tuple(tool.__name__ for tool in tools))
                self.assertNotIn("finalize_formalization", policy["unity-forum"])
                self.assertNotIn("validate_chunks", policy["unity-forum"])
                self.assertEqual("request_review_repair" in policy["unity-forum"], phase == "critic")

    def test_legacy_facade_new_only_profiles_use_workflow_catalog(self):
        for phase in ("preparing", "repairing"):
            with self.subTest(phase=phase):
                policy = bump_spawn._bump_codex_tool_policy(servers_for(phase), phase)
                self.assertEqual(policy["unity-forum"], tuple(
                    tool.__name__ for tool in bump_workflow_server.PROFILE_TOOLS[phase]))

    def test_forum_authorization_matches_registered_phase_exactly(self):
        for phase, tools in bump_server.PROFILE_TOOLS.items():
            with self.subTest(phase=phase):
                config = servers_for(phase)
                before = deepcopy(config)
                policy = bump_spawn._bump_codex_tool_policy(config, phase)
                self.assertEqual(policy["unity-forum"], tuple(tool.__name__ for tool in tools))
                self.assertEqual(config, before)
                self.assertEqual("validate_chunks" in policy["unity-forum"], phase == "chunking")
                self.assertEqual("finalize_formalization" in policy["unity-forum"], phase == "formalizing")
                self.assertEqual("submit_formalization_verdict" in policy["unity-forum"], phase == "critic")

    def test_external_catalog_is_explicit_and_phase_scoped(self):
        prompt_dir = Path(bump_spawn.__file__).parent / "prompts"
        for phase in bump_server.PROFILES:
            policy = bump_spawn._bump_codex_tool_policy(servers_for(phase), phase)
            with self.subTest(phase=phase):
                self.assertIn("lean_diagnostic_messages", policy["lean-lsp"])
                self.assertNotIn("lean_build", policy["lean-lsp"])
                self.assertIn("list_environments", policy["axle"])
                repair = phase in {"formalizing", "repairing"}
                self.assertEqual("aristotle_submit" in policy["aristotle"], repair)
                self.assertEqual("aristotle_result" in policy["aristotle"], repair)
                self.assertEqual("repair_proofs" in policy["axle"], repair)
                self.assertEqual("lean_multi_attempt" in policy["lean-lsp"], repair)
                for name, filename in (("lean-lsp", "LEAN"), ("axle", "AXLE"), ("aristotle", "ARISTOTLE")):
                    prompt = (prompt_dir / f"BUMP_{filename}_TOOLS.md").read_text()
                    for tool in policy[name]:
                        self.assertRegex(prompt, r"\b" + re.escape(tool) + r"\b")

    def test_unknown_server_phase_command_module_or_profile_is_rejected(self):
        cases = []
        config = servers_for("chunking")
        config["unexpected"] = {"command": "uvx", "args": ["untrusted"]}
        cases.append(config)
        for name in servers_for("chunking"):
            config = servers_for("chunking")
            config[name]["command"] = "/untrusted/command"
            cases.append(config)
        config = servers_for("chunking")
        config["unity-forum"]["args"][1] = "unity.forum.server"
        cases.append(config)
        config = servers_for("critic")
        cases.append(config)
        config = servers_for("chunking")
        config["lean-lsp"]["url"] = "https://untrusted.invalid"
        cases.append(config)
        for config in cases:
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    bump_spawn._bump_codex_tool_policy(config, "chunking")
        with self.assertRaisesRegex(ValueError, "unknown bump MCP phase"):
            bump_spawn._bump_codex_tool_policy({}, "unrecognized")

    def test_existing_tool_restrictions_are_not_broadened(self):
        config = servers_for("formalizing")
        config["axle"]["enabled_tools"] = ["check", "list_environments", "unknown_new_tool"]
        config["axle"]["disabled_tools"] = ["check"]
        policy = bump_spawn._bump_codex_tool_policy(config, "formalizing")
        self.assertEqual(policy["axle"], ("list_environments",))

    def test_config_and_cli_only_preapprove_explicit_enabled_tools(self):
        for phase in bump_server.PROFILES:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                servers = servers_for(phase)
                with patch.object(Path, "home", return_value=home):
                    bump_spawn._write_codex_config(home / "isolated", agent(), servers,
                        writable_roots=(home / "worker",), bump_phase=phase)
                doc = tomllib.loads((home / "isolated/config.toml").read_text())
                policy = bump_spawn._bump_codex_tool_policy(servers, phase)
                overrides = bump_spawn._bump_codex_policy_overrides(policy, servers)
                cli = tomllib.loads("\n".join(overrides))
                for name, names in policy.items():
                    for layer in (doc, cli):
                        spec = layer["mcp_servers"][name]
                        self.assertEqual(spec["enabled_tools"], list(names))
                        self.assertEqual(spec["default_tools_approval_mode"], "prompt")
                        self.assertEqual(set(spec["tools"]), set(names))
                        self.assertTrue(all(value == {"approval_mode": "approve"}
                                            for value in spec["tools"].values()))
                        self.assertEqual(spec["command"], servers[name]["command"])
                        self.assertEqual(spec["args"], servers[name]["args"])
                self.assertEqual(doc["sandbox_workspace_write"]["writable_roots"], [str(home / "worker")])
                self.assertTrue(doc["sandbox_workspace_write"]["exclude_slash_tmp"])
                self.assertNotIn("approval_policy", cli)
                self.assertNotIn("sandbox_workspace_write", cli)

    def test_validation_precedes_auth_copy_or_config_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "not-created"
            with self.assertRaises(ValueError):
                bump_spawn._write_codex_config(dest, agent(), {"unknown": {}}, bump_phase="critic")
            self.assertFalse(dest.exists())

    def test_adapter_does_not_claim_subscription_native_tools_are_absent(self):
        for phase in bump_server.PROFILES:
            note = bump_spawn._codex_mcp_note("bump", phase)
            self.assertNotIn("does NOT receive MCP tools", note)
            self.assertIn("native", note)
        self.assertIn("configuration blocker", bump_spawn._BUMP_CODEX_MCP_NOTE)


class BumpShellEnvironmentTests(unittest.TestCase):
    def runtime(self, phase):
        return {"PATH": "/worker/lake-shim:/exact/runtime/bin:/usr/bin", "TMPDIR": "/worker/tmp",
                "TMP": "/worker/tmp", "TEMP": "/worker/tmp", "UV_TOOL_DIR": "/worker/uv-tools",
                "UV_TOOL_BIN_DIR": "/worker/uv-bin", "LAKE_CACHE_DIR": "/worker/lake-cache",
                "UNITY_BUMP_PROJECT_ROOT": "/fixture", "UNITY_BUMP_TASK_ID": "task-1",
                "UNITY_BUMP_PROFILE": phase, "UNITY_BUMP_DRAFT_PATH": "/worker/draft.json",
                "UNITY_AGENT_NAME": "Luna1"}

    def test_every_phase_pins_worker_runtime_without_secrets_or_lake_shim_requirement(self):
        for phase in bump_server.PROFILES:
            runtime = self.runtime(phase)
            with self.subTest(phase=phase):
                overrides = bump_spawn._bump_codex_shell_overrides({**runtime,
                    "CODEX_API_KEY": "secret-not-written", "AXLE_API_KEY": "secret-not-written"})
                config = tomllib.loads("\n".join(overrides))
                self.assertFalse(config["allow_login_shell"])
                self.assertFalse(config["features"]["shell_snapshot"])
                self.assertEqual(config["shell_environment_policy"]["set"], runtime)
                self.assertNotIn("secret-not-written", "\n".join(overrides))
                self.assertNotIn("UNITY_REAL_LAKE", config["shell_environment_policy"]["set"])

    def test_native_forum_and_lean_receive_profile_author_draft_and_cache(self):
        servers = servers_for("chunking")
        servers["lean-lsp"]["env"] = {"LAKE_CACHE_DIR": "/stale/cache"}
        before = deepcopy(servers)
        runtime = self.runtime("chunking")
        rebound = bump_spawn.bump_mcp_with_runtime_env(servers, {
            **runtime, "UNRELATED_SECRET": "not-forwarded", "CODEX_API_KEY": "not-forwarded"})
        self.assertEqual(servers, before)
        for name in ("unity-forum", "lean-lsp"):
            self.assertEqual(rebound[name]["env"], runtime)
        self.assertEqual(rebound["axle"]["env"]["AXLE_API_KEY"], "fixture-only")
        self.assertNotIn("LAKE_CACHE_DIR", rebound["axle"]["env"])
        cleared = bump_spawn.bump_mcp_with_runtime_env(rebound, {})
        self.assertEqual(cleared["unity-forum"]["env"], {})
        self.assertEqual(cleared["lean-lsp"]["env"], {})

    def test_actual_spawner_applies_all_phase_policy_without_requesting_a_turn(self):
        for phase in bump_server.PROFILES:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                worker = Path(directory) / "worker"
                home = Path(directory) / "isolated"
                client = SimpleNamespace(thread_start=AsyncMock(return_value=SimpleNamespace()),
                                         close=AsyncMock())
                config_ctor = Mock(side_effect=lambda **kwargs: SimpleNamespace(**kwargs))
                sdk = SimpleNamespace(AsyncCodex=Mock(return_value=client), CodexConfig=config_ctor,
                    Sandbox=SimpleNamespace(workspace_write="workspace-write", full_access="full-access"),
                    ApprovalMode=SimpleNamespace(deny_all="never"))
                with patch.dict(sys.modules, {"openai_codex": sdk}), \
                        patch.object(bump_spawn.tempfile, "mkdtemp", return_value=str(home)), \
                        patch.object(bump_spawn, "_worktree_write_roots", return_value=(worker,)), \
                        patch.object(bump_spawn, "_stop_requested", return_value=True), \
                        patch.object(Path, "home", return_value=Path(directory)):
                    result = asyncio.run(bump_spawn.codex_spawner(
                        agent(), "system", "task", worker, servers_for(phase),
                        env_overrides=self.runtime(phase)))
                self.assertIsNone(result)
                config = tomllib.loads("\n".join(config_ctor.call_args.kwargs["config_overrides"]))
                self.assertEqual(config["approval_policy"], "never")
                self.assertEqual(config["sandbox_mode"], "workspace-write")
                self.assertEqual(config["sandbox_workspace_write"]["writable_roots"], [str(worker)])
                self.assertEqual(config["shell_environment_policy"]["set"], self.runtime(phase))
                self.assertEqual(config["mcp_servers"]["unity-forum"]["enabled_tools"],
                    [tool.__name__ for tool in (bump_workflow_server.PROFILE_TOOLS[phase]
                     if phase in {"preparing", "repairing", "assisting"} else bump_server.PROFILE_TOOLS[phase])])
                self.assertEqual(client.thread_start.call_args.kwargs["approval_mode"], "never")
                client.close.assert_awaited_once()


class BumpCodexReasoningTests(unittest.TestCase):
    def test_resolves_scalar_and_agent_map_with_optional_default(self):
        resolve = bump_spawn._bump_codex_reasoning_effort
        self.assertIsNone(resolve("Terra", None))
        self.assertIsNone(resolve("Terra", "  "))
        self.assertEqual(resolve("Terra", "high"), "high")
        self.assertEqual(resolve("Terra", '{"Terra":"high","*":"medium"}'), "high")
        self.assertEqual(resolve("Luna", '{"Terra":"high","*":"medium"}'), "medium")
        self.assertIsNone(resolve("Luna", '{"Terra":"high"}'))
        for effort in ReasoningEffort:
            self.assertEqual(resolve("Terra", effort.value), effort.value)

    def test_invalid_scalar_or_any_invalid_mapping_entry_fails(self):
        for value in ('bogus', '["high"]', '{', '{"Terra":"high","Luna":"bogus"}',
                      '{"Terra":null}', '{"":"high"}'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "UNITY_BUMP_CODEX_REASONING_EFFORT"):
                bump_spawn._bump_codex_reasoning_effort("Terra", value)

    def test_spawner_sets_override_only_for_bump_and_only_when_selected(self):
        cases = [
            ("bump", None, None, None),
            ("bump", "high", None, "high"),
            ("bump", '{"Luna1":"high","*":"medium"}', None, "high"),
            ("bump", '{"*":"medium"}', None, "medium"),
            ("bump", '{"Other":"high"}', None, None),
            ("bump", None, "medium", "medium"),
            ("bump", "high", "medium", "high"),
            ("solve", "bogus", None, None),
        ]
        for profile, value, inherited, expected in cases:
            with self.subTest(profile=profile, value=value, inherited=inherited), tempfile.TemporaryDirectory() as directory:
                worker = Path(directory) / "worker"
                home = Path(directory) / "isolated"
                client = SimpleNamespace(thread_start=AsyncMock(return_value=SimpleNamespace()), close=AsyncMock())
                config_ctor = Mock(side_effect=lambda **kwargs: SimpleNamespace(**kwargs))
                sdk = SimpleNamespace(AsyncCodex=Mock(return_value=client), CodexConfig=config_ctor,
                    Sandbox=SimpleNamespace(workspace_write="workspace-write", full_access="full-access"),
                    ApprovalMode=SimpleNamespace(deny_all="never"))
                env = {"UNITY_BUMP_PROFILE": "repairing"}
                if value is not None:
                    env["UNITY_BUMP_CODEX_REASONING_EFFORT"] = value
                inherited_env = {} if inherited is None else {"UNITY_BUMP_CODEX_REASONING_EFFORT": inherited}
                with patch.dict(os.environ, inherited_env, clear=True), patch.dict(sys.modules, {"openai_codex": sdk}), \
                        patch.object(bump_spawn.tempfile, "mkdtemp", return_value=str(home)), \
                        patch.object(bump_spawn, "_worktree_write_roots", return_value=(worker,)), \
                        patch.object(bump_spawn, "_stop_requested", return_value=True), \
                        patch.object(Path, "home", return_value=Path(directory)):
                    asyncio.run(bump_spawn.codex_spawner(agent(), "system", "task", worker,
                        servers_for("repairing"), env_overrides=env, mcp_profile=profile))
                config = tomllib.loads("\n".join(config_ctor.call_args.kwargs["config_overrides"]))
                self.assertEqual(config.get("model_reasoning_effort"), expected)

    def test_invalid_bump_configuration_fails_before_launch(self):
        with patch.dict(os.environ, {"UNITY_BUMP_CODEX_REASONING_EFFORT": "invalid"}):
            with self.assertRaisesRegex(ValueError, "UNITY_BUMP_CODEX_REASONING_EFFORT"):
                asyncio.run(bump_spawn.codex_spawner(agent(), "system", "task", Path("/fixture"),
                    servers_for("repairing"), env_overrides={"UNITY_BUMP_PROFILE": "repairing"}))

    def test_non_codex_backend_does_not_validate_or_use_setting(self):
        worker = Agent("Terra", "fixture", "anthropic", "claude_code", 1., None, None, None, None, True)
        backend = AsyncMock(return_value="done")
        with patch.dict(os.environ, {"UNITY_BUMP_CODEX_REASONING_EFFORT": "invalid"}), \
                patch.object(bump_spawn, "claude_spawner", backend), \
                patch.object(bump_spawn, "_stop_requested", return_value=False), \
                patch.object(bump_spawn, "_write_run_log"):
            result = asyncio.run(bump_spawn.spawn(worker, "system", "task", Path("/fixture"), {},
                env_overrides={"UNITY_BUMP_PROFILE": "repairing"}))
        self.assertEqual(result, "done")
        backend.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
