"""Prepare worker sessions, access rules and draft plans for Formalize."""

import asyncio
import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console

from . import library
from . import worktree as _shared
from .core import orchestrator as _orchestrator_core
from .core.orchestrator import draft
from .formalize_spawn import formalize_mcp_with_runtime_env, spawn
from .orchestrator import load_prompt, mark_done, mark_phase, resume_point, stop_requested, toposort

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


def claude_worktree_options(cwd: Path, writable_roots: tuple[Path, ...]) -> dict:
    """Return SDK options without changing user settings or launching a model."""
    return _orchestrator_core.claude_worktree_options(
        'Formalize shell commands must stay inside the native sandbox.', cwd, writable_roots,
    )


main_commit = _shared.main_commit
link_runtime_state = _shared.link_runtime_state
symlink_lake_cache = _shared.symlink_lake_cache


def _name(name: str) -> str:
    """Give the agent name with the Formalize prefix."""
    return "formalize-" + name


def agent_branch(name: str) -> str:
    """Give the Git branch name for the Formalize agent."""
    return _shared.agent_branch(_name(name))


def agent_worktree(project_path: Path, name: str) -> Path:
    """Give the worktree path for the Formalize agent."""
    return _shared.agent_worktree(project_path, _name(name))


def create_worktree(name: str, project_path: Path) -> Path:
    """Make a new private worktree and branch for the Formalize agent. Start it at the Git default start point.

    Existing work causes ValueError. This function does not overwrite it.
    """
    return _orchestrator_core.create_worktree(_hooks, name, project_path, base=None,
                                 error="existing Formalize work must be recovered, not overwritten")


def verify_candidate_commit(project_path, name, commit_sha, *, allow_unchanged=False):
    """Verify the candidate commit of the Formalize agent with the shared Git mechanics."""
    return _shared.verify_candidate_commit(
        project_path, _name(name), commit_sha, allow_unchanged=allow_unchanged)


def force_sync_from_main(project_path, name):
    """Force the Formalize agent worktree to the main commit. Save the owned tree before you call this."""
    # Callers must checkpoint the exact owned tree before requesting this.
    return _shared.force_sync_from_main(project_path, _name(name))


def cleanup_worktree(name, worktree_path, project_path):
    """Keep completed and partial private work available for inspection and continuation."""
    if Path(worktree_path) != agent_worktree(project_path, name):
        raise ValueError("not a Formalize-owned worktree")


def role_view(project_path: Path, role: str) -> Path:
    """Give a fresh checkout to planning or review. Do not give write access to the source tree of the user.

    The caller gives trusted roles. Native backend restrictions and the final
    context check are still necessary. A worktree alone is not a security sandbox.
    """
    return _orchestrator_core.role_view(_hooks, project_path, role, error="unknown Formalize view role")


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
    from .formalize_orchestrator import build_formalize_mcp, role_view

    async with draft(paths, ChunkingWorkspace, build_formalize_mcp, "FORMALIZE", role_view=role_view) as workspace:
        yield workspace
