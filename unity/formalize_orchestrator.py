"""Assign Formalize workers and configure their MCP tools for the current phase."""

import asyncio
import os
import sys
from pathlib import Path

from rich.console import Console

from . import library
from .formalize_spawn import formalize_mcp_with_runtime_env, spawn
from .orchestrator import load_prompt, mark_done, mark_phase, resume_point, stop_requested, toposort
from .core import orchestrator as _orchestrator_core

_hooks = sys.modules[__name__]

_console = Console()


def load_role_prompt(name: str) -> str:
    """Optional work roles are not phase transitions (nor shell-MCP profile changes)."""
    return _orchestrator_core.load_role_prompt(_hooks, 'formalize', name)


def build_formalize_mcp(paths, profile: str) -> dict:
    """MCP servers for one ``unity formalize`` phase.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are formalize-only.
    """
    return _orchestrator_core.build_mcp(formalize_mcp_with_runtime_env, 'formalize', paths, profile)


def _preamble(agent, roster, ranking=None, *, icrl_enabled=False) -> str:
    """Describe the roles of the workers."""
    return _orchestrator_core._preamble(agent, roster, ranking, icrl_enabled=icrl_enabled)


async def dispatch(
    agents, roster, base_prompt, task, cwd, mcp, *,
    tools_prompt="FORMALIZE_FORMALIZING_TOOLS", icrl_enabled=False,
    brief_provider=None, log_context=None, mcp_profile="formalize",
    on_normal_completion=None, env_overrides=None,
):
    """Launch formalize agents with its own backend and compact Forum state."""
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
                from .forum import formalize_server
                unity = find_unity_dir(Path(any_cwd))
                if unity is None:
                    return ""
                formalize_server.configure(
                    unity.resolve() / "forum" / "formalize", unity.resolve().parent,
                    (log_context or {}).get("phase", "chunking"),
                )
                text = formalize_server.formalize_brief(agent.name)
            return (
                f"\nWorkspace brief (live state — refresh anytime with formalize_brief):\n{text}\n"
                if text else ""
            )
        except Exception:
            return ""

    async def spawn_one(agent):
        # Chunking/critic/retrospective workers use this dispatcher rather than
        # the formalizing scheduler. Their uvx children need the same scoped
        # writable tool environment; never fall back to the global tools install.
        from .config import Paths, find_unity_dir
        from .formalize_runtime import _agent_runtime_env
        unity = find_unity_dir(Path(agent_cwd(agent)))
        runtime_env = {}
        if unity is not None:
            runtime_env = _agent_runtime_env(
                Paths.from_unity_dir(unity.resolve()), log_context or {}, agent.name,
            )
        runtime_env.update(env_overrides or {})
        return await spawn(
            agent, _preamble(agent, roster) + brief(agent) + full, task,
            agent_cwd(agent), mcp, subagents=subagents,
            log_context=log_context, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
            env_overrides=runtime_env,
        )

    results = await asyncio.gather(*(spawn_one(agent) for agent in agents), return_exceptions=True)
    for agent, result in zip(agents, results):
        if isinstance(result, Exception):
            _console.print(f"[red]agent {agent.name} failed: {result!r}[/red]")
    return results
