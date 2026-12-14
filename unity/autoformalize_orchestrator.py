"""Prepare worker sessions, access rules and draft plans for Autoformalize."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console

from . import library
from .autoformalize_spawn import autoformalize_mcp_with_runtime_env, spawn
from .core import orchestrator as _orchestrator_core
from .core.orchestrator import draft
from .orchestrator import load_prompt, mark_done, mark_phase, resume_point, stop_requested, toposort

_hooks = sys.modules[__name__]


_console = Console()


def load_role_prompt(name: str) -> str:
    """Optional work roles are not phase transitions (nor shell-MCP profile changes)."""
    return _orchestrator_core.load_role_prompt(_hooks, 'autoformalize', name)


def build_autoformalize_mcp(paths, profile: str) -> dict:
    """MCP servers for one ``unity autoformalize`` phase.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are autoformalize-only.
    """
    return _orchestrator_core.build_mcp(
        autoformalize_mcp_with_runtime_env, 'autoformalize', paths, profile,
    )


def _preamble(agent, roster, ranking=None, *, icrl_enabled=False) -> str:
    """Describe the roles of the workers."""
    return _orchestrator_core._preamble(agent, roster, ranking, icrl_enabled=icrl_enabled)


async def dispatch(
    agents, roster, base_prompt, task, cwd, mcp, *,
    tools_prompt="AUTOFORMALIZE_FORMALIZING_TOOLS", icrl_enabled=False,
    brief_provider=None, log_context=None, mcp_profile="autoformalize",
    on_normal_completion=None, env_overrides=None,
):
    """Launch autoformalize agents with its own backend and compact Forum state."""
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
                from .forum import autoformalize_server
                unity = find_unity_dir(Path(any_cwd))
                if unity is None:
                    return ""
                autoformalize_server.configure(
                    unity.resolve() / "forum" / "autoformalize", unity.resolve().parent,
                    (log_context or {}).get("phase", "chunking"),
                )
                text = autoformalize_server.autoformalize_brief(agent.name)
            return (
                f"\nWorkspace brief (live state — refresh anytime with autoformalize_brief):\n{text}\n"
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
        'Autoformalize shell commands must stay inside the native sandbox.', cwd, writable_roots,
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
    from .autoformalize_orchestrator import build_autoformalize_mcp

    async with draft(paths, ChunkingWorkspace, build_autoformalize_mcp, "AUTOFORMALIZE") as workspace:
        yield workspace
