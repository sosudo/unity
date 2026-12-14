"""Start Formalize agents with separate process environments. Give each agent only its own
credentials.
"""

import asyncio
import json
import os
import signal
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

from rich.console import Console

from .config import Agent
from .core import spawn as _spawn_core
from .core.spawn import (
    _agent_env, _idle_guard, _max_retries, _process_group_wrapper, _retry_sleep, _sum_usage, _ts,
    _worktree_prompt, _write_codex_agents,
)


def _claude_worktree_options_import():
    """Load the Claude worktree settings when the worker needs them."""
    from .formalize_orchestrator import claude_worktree_options
    return claude_worktree_options


_hooks = sys.modules[__name__]

_console = Console()

CompletionCallback = Callable[[str | None], Awaitable[str | None]]


class _UnsuccessfulTurnError(RuntimeError):
    """A terminal session failure, not a transient transport exception to retry."""


class _CompletionCallbackError(Exception):
    """Keep controller failures out of the backend's transient API retry loop."""

    def __init__(self, error: Exception):
        self.error = error
        super().__init__(str(error))


async def _completion_feedback(callback: CompletionCallback, final: str | None,
                               cwd: Path) -> str | None:
    return await _spawn_core._completion_feedback(_hooks, callback, final, cwd)


def _worktree_write_roots(cwd: Path) -> tuple[Path, ...]:
    """Grant worker source access, plus the shared paths used by existing tools.

    Main-checkout phases retain their existing permissions. Resolve .unity and
    package links: granting their parent would also grant writes to main source.
    This isolates source edits, not mutually distrustful agents' shared state.
    """
    return _spawn_core._worktree_write_roots('formalize', cwd)


# ── env (per-agent, never global) ──────────────────────────────────────────────

_FORMALIZE_MCP_ENV_KEYS = (
    "PATH",
    "UNITY_REAL_LAKE",
    "UNITY_FORMALIZE_PROJECT_ROOT",
    "UNITY_FORMALIZE_TASK_ID",
    "UNITY_FORMALIZE_PROFILE",
    "UNITY_FORMALIZE_DRAFT_PATH",
    "UNITY_AGENT_NAME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "UV_TOOL_DIR",
    "UV_TOOL_BIN_DIR",
    "LAKE_CACHE_DIR",
)

_FORMALIZE_UVX_ENV_KEYS = (
    "PATH", "TMPDIR", "TMP", "TEMP", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR",
)


def formalize_mcp_with_runtime_env(
    servers: dict, environ: Mapping[str, str],
) -> dict:
    """Bind formalize's local services to a worker's non-secret runtime.

    Stdio SDKs may inherit the guarded PATH without its companion variables.
    They also omit UV_TOOL_DIR, causing uvx to write to the read-only global
    tools install. Explicitly forward worker scratch paths to both uvx services.
    Never forward the whole worker environment (which contains credentials) or
    alter shared mappings; retain each service's explicitly configured keys.
    """
    return _spawn_core.formal_mcp_with_runtime_env(
        _FORMALIZE_MCP_ENV_KEYS, _FORMALIZE_UVX_ENV_KEYS, servers, environ,
    )


# Audited names from FORMALIZE_{LEAN,AXLE,ARISTOTLE}_TOOLS.md. A newly installed
# service tool is not automatically authorized. Forum names come from its actual
# phase registration below, rather than a second copy of that contract.
_FORMALIZE_LEAN_INSPECTION_TOOLS = (
    "lean_goal", "lean_term_goal", "lean_diagnostic_messages", "lean_file_outline",
    "lean_hover_info", "lean_completions", "lean_declaration_file", "lean_references",
    "lean_local_search", "lean_leansearch", "lean_loogle", "lean_leanfinder",
    "lean_state_search", "lean_hammer_premise", "lean_code_actions", "lean_run_code",
    "lean_verify", "lean_minimal_hypotheses", "lean_profile_proof", "lean_get_widgets",
    "lean_get_widget_source",
)
_FORMALIZE_AXLE_INSPECTION_TOOLS = (
    "check", "verify_proof", "highlight", "extract_decls", "list_environments",
    "read_share_url", "read_docs",
)
_FORMALIZE_AXLE_PROOF_TOOLS = (
    "repair_proofs", "simplify_theorems", "disprove", "merge", "rename", "normalize",
    "theorem2lemma", "theorem2sorry", "have2lemma", "have2sorry", "sorry2lemma",
    "share_url",
)
_FORMALIZE_ARISTOTLE_INSPECTION_TOOLS = (
    "aristotle_status", "aristotle_wait", "aristotle_list",
)


def _formalize_codex_tool_policy(mcp_servers: dict, phase: str) -> dict[str, tuple[str, ...]]:
    """Authorize only this phase's existing public tools on known transports.

    Codex MCP approval is independent of shell approval_policy. Preapproval here
    is scoped to the pipeline API already delegated to this worker, not to an
    arbitrary server or any tools it might advertise in a future release.
    """
    from .forum.formalize_server import PROFILE_TOOLS

    if phase not in PROFILE_TOOLS:
        raise ValueError(f"unknown formalize MCP phase {phase!r}")
    catalogs = {
        "unity-forum": tuple(tool.__name__ for tool in PROFILE_TOOLS[phase]),
        "lean-lsp": _FORMALIZE_LEAN_INSPECTION_TOOLS
            + (("lean_multi_attempt",) if phase == "formalizing" else ()),
        "axle": _FORMALIZE_AXLE_INSPECTION_TOOLS
            + (_FORMALIZE_AXLE_PROOF_TOOLS if phase == "formalizing" else ()),
        "aristotle": _FORMALIZE_ARISTOTLE_INSPECTION_TOOLS
            + (("aristotle_submit", "aristotle_result", "aristotle_cancel")
               if phase == "formalizing" else ()),
    }
    # lean_build is intentionally not authorized: workers must not initiate the
    # controller's project-wide build through either native MCP or the bridge.
    transports = {
        "lean-lsp": ("uvx", ["lean-lsp-mcp"]),
        "axle": ("uvx", ["--from", "axiom-axle-mcp", "axle-mcp-server"]),
        "aristotle": (sys.executable, ["-m", "unity.aristotle"]),
    }
    result = {}
    for name, cfg in mcp_servers.items():
        if name not in catalogs or cfg.get("url"):
            raise ValueError(f"unrecognized formalize MCP transport {name!r}")
        args = cfg.get("args", [])
        if name == "unity-forum":
            trusted = (
                cfg.get("command") == sys.executable
                and isinstance(args, list) and len(args) == 8
                and args[:3] == ["-m", "unity.forum.formalize_server", "--forum-dir"]
                and args[4] == "--project-root" and args[6:] == ["--profile", phase]
            )
        else:
            command, expected_args = transports[name]
            trusted = cfg.get("command") == command and args == expected_args
        if not trusted:
            raise ValueError(f"unexpected formalize MCP command/profile for {name!r}")
        allowed = catalogs[name]
        if "enabled_tools" in cfg:
            allowed = tuple(tool for tool in allowed if tool in cfg["enabled_tools"])
        disabled = cfg.get("disabled_tools", ())
        result[name] = tuple(tool for tool in allowed if tool not in disabled)
    return result


def _formalize_codex_policy_overrides(
    policy: dict[str, tuple[str, ...]], mcp_servers: dict,
) -> tuple[str, ...]:
    """Pin scoped approval above project config, without changing shell approvals."""
    return _spawn_core._codex_policy_overrides(policy, mcp_servers)


def _formalize_codex_shell_overrides(environ: Mapping[str, str]) -> tuple[str, ...]:
    """Keep every phase on its assigned runtime, including non-login shell calls."""
    return ("allow_login_shell=false", "features.shell_snapshot=false") + tuple(
        "shell_environment_policy.set." + key + "=" + json.dumps(environ[key])
        for key in _FORMALIZE_MCP_ENV_KEYS if key in environ
    )


async def _terminate_process_group(pid_file: Path | None) -> None:
    return await _spawn_core._formal_terminate_process_group(pid_file)


# ── stream helpers ──────────────────────────────────────────────────────────────


# Transient API failures are retried; the cap follows the MAX_ATTEMPTS env flag
# (blank/unset = retry indefinitely). Rate limits get a short backoff; other
# failures (overloads, dead providers) wait longer between attempts.


# Signatures of permanent failures (dead CLI, bad/exhausted credentials): retrying
# these forever just burns wall-clock — give up after two attempts regardless of
# the MAX_ATTEMPTS-driven cap for transient errors.
_PERMANENT = ("exit code 1", "usage limit", "upgrade to", "authentication", "unauthorized",
              "401", "invalid api key", "login", "requires a newer version")


def _give_up(exc, attempt: int) -> bool:
    return _spawn_core._give_up(_hooks, exc, attempt)

# Last-run accounting per agent name, harvested by spawn() into .unity/logs/run.jsonl
# so benchmark runs can compare cost across rosters.
_last_run_stats: dict[str, dict] = {}

# Per-agent buffer assembling streamed token deltas into whole log lines.
_delta_buf: dict[str, str] = {}


def _emit_delta(name: str, delta: str) -> None:
    return _spawn_core._emit_delta(_hooks, name, delta)


def _flush_delta(name: str) -> None:
    return _spawn_core._flush_delta(_hooks, name)


def _stop_requested(cwd) -> bool:
    """Safe stop: .unity/stop-requested asks agents to end after the current stream item."""
    from .config import find_unity_dir
    u = find_unity_dir(Path(cwd))
    return u is not None and (u / "stop-requested").exists()


def _tool_log(cwd, name: str, tool: str, detail: str = "") -> None:
    """Per-call tool telemetry → .unity/logs/tools.jsonl (best-effort)."""
    from .config import find_unity_dir
    return _spawn_core._tool_log(find_unity_dir, cwd, name, tool, detail)


def _log(name: str, msg, cwd=None) -> None:
    return _spawn_core._formal_log(_hooks, name, msg, cwd)


# ── backends ────────────────────────────────────────────────────────────────────

async def claude_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                         mcp_servers: dict, *, permission: str = "bypassPermissions",
                         idle_timeout: float = 600.0, subagents=(),
                         env_overrides: dict[str, str] | None = None,
                         own_process_group: bool = False,
                         on_normal_completion: CompletionCallback | None = None) -> str | None:
    return await _spawn_core.claude_spawner(
        _hooks, agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
        idle_timeout=idle_timeout, subagents=subagents, env_overrides=env_overrides,
        own_process_group=own_process_group, on_normal_completion=on_normal_completion,
    )


async def _claude_continuation(agent, options, prompt, cwd,
                               callback, idle_timeout):
    """One connected SDK session; validation corrections are ordinary user turns."""
    return await _spawn_core._claude_continuation(
        _hooks, agent, options, prompt, cwd, callback, idle_timeout,
    )


def _write_codex_config(home: Path, agent: Agent, mcp_servers: dict,
                        writable_roots: tuple[Path, ...] = (), *,
                        formalize_phase: str | None = None) -> str | None:
    """Select the tools for this phase and write the Codex settings."""
    policy = (_formalize_codex_tool_policy(mcp_servers, formalize_phase)
              if formalize_phase is not None else {})
    return _spawn_core._write_codex_config(
        _hooks, home, agent, mcp_servers, writable_roots, project=True, policy=policy,
    )


# Some custom Responses providers do not expose native MCP. The documented
# shell bridge remains a transport fallback, not a way around a denied call.
_FORMALIZE_CODEX_MCP_NOTE = (
    "\n\nFORMALIZE MCP TOOLS: Use the native tools when exposed. If this backend does not "
    "expose native MCP tools (as with some custom providers), use the shell bridge:\n"
    "    unity mcp <server> <tool> '<json-args>'\n"
    "Examples:\n"
    "    unity mcp unity-forum formalize_brief '{\"author\": \"<your agent name>\"}'\n"
    "    unity mcp unity-forum register_strategy '{\"target\": \"formal-task-id\", \"author\": \"<you>\", \"description\": \"...\", \"strategy_family\": \"core_method\"}'\n"
    "    unity mcp unity-forum claim_strategy '{\"strategy_id\": \"strategy-...\", \"author\": \"<you>\"}'\n"
    "    unity mcp unity-forum finalize_formalization '{\"strategy_id\": \"strategy-...\", \"task_id\": \"formal-task-id\", \"author\": \"<you>\"}'\n"
    "    unity mcp lean-lsp lean_goal '{\"file_path\": \"...\", \"line\": 12}'\n"
    "Servers: unity-forum (formalize tools), lean-lsp, axle and aristotle when configured. "
    "An approval denial is a configuration blocker: report it, do not bypass it with another "
    "transport. The formalize Forum contract "
    "is not optional on this backend. Use `target`, never prove's `decl` argument, when "
    "registering an formalize strategy. Only call tools exposed for your current phase.\n"
)


def _codex_mcp_note(profile: str, phase: str | None = None) -> str:
    return _spawn_core._codex_mcp_note(
        _FORMALIZE_CODEX_MCP_NOTE, 'formalize',
        profile, phase,
    )


_CODEX_INTERRUPT_REQUEST_TIMEOUT = 10.0
_CODEX_INTERRUPT_DRAIN_TIMEOUT = 20.0
_CODEX_CLOSE_TIMEOUT = 15.0


_codex_notifications = _spawn_core.codex_notifications(_hooks)


async def codex_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                        mcp_servers: dict, *, permission: str = "bypassPermissions",
                        idle_timeout: float = 600.0, subagents=(),
                        interrupt_event: asyncio.Event | None = None,
                        env_overrides: dict[str, str] | None = None,
                        own_process_group: bool = False,
                        mcp_profile: str = "formalize",
                        on_normal_completion: CompletionCallback | None = None) -> str | None:
    """Run a Formalize agent with Codex."""
    return await _spawn_core._run_codex(
        _hooks, _hooks, "formalize", agent, system_prompt, prompt, cwd, mcp_servers,
        project=True, permission=permission, idle_timeout=idle_timeout, subagents=subagents,
        interrupt_event=interrupt_event, env_overrides=env_overrides, own_process_group=own_process_group,
        mcp_profile=mcp_profile, on_normal_completion=on_normal_completion,
    )


async def antigravity_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                              mcp_servers: dict, *, permission: str = "bypassPermissions",
                              idle_timeout: float = 600.0, subagents=(),
                              env_overrides: dict[str, str] | None = None,
                              own_process_group: bool = False,
                              mcp_profile: str = "formalize",
                              on_normal_completion: CompletionCallback | None = None) -> str | None:
    """Google Antigravity backend: drives the user's installed `agy` CLI in print mode
    (subscription auth; serves both the Gemini pool and the Claude/GPT pool). MCP tools
    reach the model through the `unity mcp` shell bridge, like codex."""
    return await _spawn_core.antigravity_spawner(
        _hooks, 'FORMALIZE', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
        idle_timeout=idle_timeout, subagents=subagents, env_overrides=env_overrides,
        own_process_group=own_process_group, mcp_profile=mcp_profile,
        on_normal_completion=on_normal_completion,
    )


# ── dispatch ──────────────────────────────────────────────────────────────────

def _write_run_log(
    agent: Agent,
    cwd: Path,
    seconds: float,
    log_context: dict | None = None,
) -> None:
    """Append per-agent run accounting to .unity/logs/run.jsonl (best-effort)."""
    from .config import find_unity_dir
    return _spawn_core._write_run_log(_hooks, find_unity_dir, agent, cwd, seconds, log_context)


def _formalize_external_tools_prompt(mcp_servers: dict) -> str:
    """Describe configured formalizing tools without exposing credentials."""
    return _spawn_core._external_tools_prompt(_hooks, 'FORMALIZE', mcp_servers)


async def spawn(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                mcp_servers: dict, *, permission: str = "bypassPermissions",
                idle_timeout: float = 600.0, subagents=(),
                interrupt_event: asyncio.Event | None = None,
                log_context: dict | None = None,
                env_overrides: dict[str, str] | None = None,
                own_process_group: bool = False,
                mcp_profile: str = "formalize",
                on_normal_completion: CompletionCallback | None = None) -> str | None:
    return await _spawn_core.spawn(
        _hooks, _formalize_external_tools_prompt, formalize_mcp_with_runtime_env, 'formalize', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission, idle_timeout=idle_timeout,
        subagents=subagents, interrupt_event=interrupt_event, log_context=log_context,
        env_overrides=env_overrides, own_process_group=own_process_group, mcp_profile=mcp_profile,
        on_normal_completion=on_normal_completion,
    )
