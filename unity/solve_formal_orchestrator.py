"""Prepare worker sessions, access rules and draft plans for Solve."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console

from . import library
from .core import orchestrator as _orchestrator_core
from .core.orchestrator import draft
from .orchestrator import load_prompt, mark_done, mark_phase, resume_point, stop_requested, toposort
from .solve_formal_spawn import solve_mcp_with_runtime_env, spawn

_hooks = sys.modules[__name__]


_console = Console()


def load_role_prompt(name: str) -> str:
    """Optional work roles are not phase transitions (nor shell-MCP profile changes)."""
    return _orchestrator_core.load_role_prompt(_hooks, 'solve', name)


def build_solve_formal_mcp(paths, profile: str) -> dict:
    """MCP servers for one formalization role within ``unity solve``.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are solve-only.
    """
    servers = {
        "lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
        "unity-forum": {
            "command": sys.executable,
            "args": [
                "-m", "unity.forum.solve_server",
                "--forum-dir", str(paths.forum),
                "--project-root", str(paths.project_root),
                "--profile", profile,
            ],
        },
    }
    axle_key = os.getenv("AXLE_API_KEY")
    if axle_key:
        servers["axle"] = {
            "command": "uvx",
            "args": ["--from", "axiom-axle-mcp", "axle-mcp-server"],
            "env": {"AXLE_API_KEY": axle_key},
        }
    aristotle_key = os.getenv("ARISTOTLE_API_KEY")
    if aristotle_key:
        servers["aristotle"] = {
            "command": sys.executable,
            "args": ["-m", "unity.aristotle"],
            "env": {"ARISTOTLE_API_KEY": aristotle_key},
        }
    # Shell bridges run inside the worker. Native backends rebind this mapping
    # in spawn() using their own runtime overrides instead of controller values.
    return solve_mcp_with_runtime_env(servers, os.environ)


def _preamble(agent, roster, ranking=None, *, icrl_enabled=False) -> str:
    """Describe the roles of the workers."""
    return _orchestrator_core._preamble(agent, roster, ranking, icrl_enabled=icrl_enabled)


async def dispatch(
    agents, roster, base_prompt, task, cwd, mcp, *,
    tools_prompt="SOLVE_FORMALIZING_TOOLS", icrl_enabled=False,
    brief_provider=None, log_context=None, mcp_profile="solve",
    on_normal_completion=None, env_overrides=None,
):
    """Launch solve agents with its own backend and compact Forum state."""
    def agent_cwd(agent):
        return cwd[agent.name] if isinstance(cwd, dict) else cwd

    any_cwd = next(iter(cwd.values())) if isinstance(cwd, dict) else cwd
    if stop_requested(any_cwd):
        _console.print("[yellow]stop requested — skipping phase[/yellow]")
        return []

    context = library.library_context()
    full = base_prompt + "\n\n" + load_prompt(tools_prompt)
    if context:
        full += "\n\n" + context
    subagents = library.library_subagents()

    def brief(agent):
        if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
            return ""
        try:
            if brief_provider is not None:
                text = brief_provider(agent.name)
            else:
                from .config import find_unity_dir
                from .forum import solve_server
                unity = find_unity_dir(Path(any_cwd))
                if unity is None:
                    return ""
                solve_server.configure(
                    unity.resolve() / "forum", unity.resolve().parent,
                    (env_overrides or {}).get("UNITY_SOLVE_PROFILE")
                    or (log_context or {}).get("phase", "chunking"),
                )
                text = solve_server.solve_brief(agent.name)
            return (
                f"\nWorkspace brief (live state — refresh anytime with solve_brief):\n{text}\n"
                if text else ""
            )
        except Exception:
            return ""

    async def spawn_one(agent):
        return await spawn(
            agent, _preamble(agent, roster) + brief(agent) + full, task,
            agent_cwd(agent), mcp, subagents=subagents,
            log_context=log_context, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
            env_overrides=env_overrides,
        )

    results = await asyncio.gather(*(spawn_one(agent) for agent in agents), return_exceptions=True)
    for agent, result in zip(agents, results):
        if isinstance(result, Exception):
            _console.print(f"[red]agent {agent.name} failed: {result!r}[/red]")
    return results


def claude_worktree_options(cwd: Path, writable_roots: tuple[Path, ...]) -> dict:
    """Return SDK options without changing user settings or launching a model."""
    return _orchestrator_core.claude_worktree_options(
        'Solve formalization shell commands must stay inside the native sandbox.', cwd, writable_roots,
    )


@dataclass
class ChunkingWorkspace:
    cwd: 'Path'
    draft_path: 'Path'
    env: 'dict[str, str]' = field(repr=False)
    mcp: 'dict' = field(repr=False)
    preserve: 'bool' = False


@asynccontextmanager
async def chunking_workspace(paths, author: 'str', attempt: 'dict'):
    """Keep a draft until acceptance/archival without starting a separate service."""
    from .solve_formal_orchestrator import build_solve_formal_mcp

    async with draft(paths, ChunkingWorkspace, build_solve_formal_mcp, "SOLVE") as workspace:
        yield workspace
