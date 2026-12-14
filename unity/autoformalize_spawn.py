"""Start Autoformalize agents with separate process environments. Give each agent only its own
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
    from .autoformalize_orchestrator import claude_worktree_options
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
    return _spawn_core._worktree_write_roots('autoformalize', cwd)


# ── env (per-agent, never global) ──────────────────────────────────────────────

_AUTOFORMALIZE_MCP_ENV_KEYS = (
    "PATH",
    "UNITY_REAL_LAKE",
    "UNITY_AUTOFORMALIZE_PROJECT_ROOT",
    "UNITY_AUTOFORMALIZE_TASK_ID",
    "UNITY_AUTOFORMALIZE_PROFILE",
    "UNITY_AUTOFORMALIZE_DRAFT_PATH",
    "UNITY_AGENT_NAME",
    "TMPDIR",
    "TMP",
    "TEMP",
)


def autoformalize_mcp_with_runtime_env(
    servers: dict, environ: Mapping[str, str],
) -> dict:
    """Bind autoformalize's local Lean MCP server to a worker's non-secret runtime.

    Stdio SDKs may inherit the guarded PATH without its companion variables.
    Copy only the local server mapping and its env; never forward the whole
    worker environment (which contains credentials) or alter shared mappings.
    """
    lean = servers.get("lean-lsp")
    if not lean or not lean.get("command"):
        return servers
    server_env = {
        key: value for key, value in (lean.get("env") or {}).items()
        if key not in _AUTOFORMALIZE_MCP_ENV_KEYS
    }
    server_env.update({key: environ[key] for key in _AUTOFORMALIZE_MCP_ENV_KEYS if key in environ})
    return {**servers, "lean-lsp": {**lean, "env": server_env}}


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
                        writable_roots: tuple[Path, ...] = ()) -> str | None:
    """Seed CODEX_HOME/config.toml with a custom provider (if base_url), MCP servers,
    and workspace-write sandbox tuning. Returns the provider id to pass as
    model_provider, or None for the default openai provider."""
    return _spawn_core._source_write_codex_config(home, agent, mcp_servers, writable_roots)


# codex >=0.117 does not expose MCP tools to custom Responses-API providers
# (openai/codex#19871, #23186, #26977) — codex agents call them via `unity mcp` instead.
_AUTOFORMALIZE_CODEX_MCP_NOTE = (
    "\n\nIMPORTANT — autoformalize MCP tools on this backend: your model does NOT receive MCP tools "
    "natively. Every autoformalize Forum, Lean, Axle, and Aristotle tool in this prompt is called "
    "through the shell:\n"
    "    unity mcp <server> <tool> '<json-args>'\n"
    "Examples:\n"
    "    unity mcp unity-forum autoformalize_brief '{\"author\": \"<your agent name>\"}'\n"
    "    unity mcp unity-forum register_strategy '{\"target\": \"formal-task-id\", \"author\": \"<you>\", \"description\": \"...\", \"strategy_family\": \"core_method\"}'\n"
    "    unity mcp unity-forum claim_strategy '{\"strategy_id\": \"strategy-...\", \"author\": \"<you>\"}'\n"
    "    unity mcp unity-forum finalize_formalization '{\"strategy_id\": \"strategy-...\", \"task_id\": \"formal-task-id\", \"author\": \"<you>\"}'\n"
    "    unity mcp lean-lsp lean_goal '{\"file_path\": \"...\", \"line\": 12}'\n"
    "Servers: unity-forum (autoformalize tools), lean-lsp, axle and aristotle when configured. Read "
    "every tool instruction in this prompt as 'run it via unity mcp'. The autoformalize Forum contract "
    "is not optional on this backend. Use `target`, never prove's `decl` argument, when "
    "registering an autoformalize strategy. Only call tools exposed for your current phase.\n"
)


def _codex_mcp_note(profile: str, phase: str | None = None) -> str:
    return _spawn_core._codex_mcp_note(
        _AUTOFORMALIZE_CODEX_MCP_NOTE, 'autoformalize',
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
                        mcp_profile: str = "autoformalize",
                        on_normal_completion: CompletionCallback | None = None) -> str | None:
    return await _spawn_core.codex_spawner(
        _hooks, 'autoformalize', agent, system_prompt, prompt, cwd, mcp_servers,
        permission=permission, idle_timeout=idle_timeout, subagents=subagents,
        interrupt_event=interrupt_event, env_overrides=env_overrides, own_process_group=own_process_group,
        mcp_profile=mcp_profile, on_normal_completion=on_normal_completion,
    )


async def antigravity_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                              mcp_servers: dict, *, permission: str = "bypassPermissions",
                              idle_timeout: float = 600.0, subagents=(),
                              env_overrides: dict[str, str] | None = None,
                              own_process_group: bool = False,
                              mcp_profile: str = "autoformalize",
                              on_normal_completion: CompletionCallback | None = None) -> str | None:
    """Google Antigravity backend: drives the user's installed `agy` CLI in print mode
    (subscription auth; serves both the Gemini pool and the Claude/GPT pool). MCP tools
    reach the model through the `unity mcp` shell bridge, like codex."""
    return await _spawn_core.antigravity_spawner(
        _hooks, 'AUTOFORMALIZE', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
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


def _autoformalize_external_tools_prompt(mcp_servers: dict) -> str:
    """Describe configured formalizing tools without exposing credentials."""
    return _spawn_core._external_tools_prompt(_hooks, 'AUTOFORMALIZE', mcp_servers)


async def spawn(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                mcp_servers: dict, *, permission: str = "bypassPermissions",
                idle_timeout: float = 600.0, subagents=(),
                interrupt_event: asyncio.Event | None = None,
                log_context: dict | None = None,
                env_overrides: dict[str, str] | None = None,
                own_process_group: bool = False,
                mcp_profile: str = "autoformalize",
                on_normal_completion: CompletionCallback | None = None) -> str | None:
    return await _spawn_core.spawn(
        _hooks, _autoformalize_external_tools_prompt, autoformalize_mcp_with_runtime_env, 'autoformalize',
        agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
        idle_timeout=idle_timeout, subagents=subagents, interrupt_event=interrupt_event,
        log_context=log_context, env_overrides=env_overrides, own_process_group=own_process_group,
        mcp_profile=mcp_profile, on_normal_completion=on_normal_completion,
    )
