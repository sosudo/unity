"""Manage worktrees for Bump only. Keep completed worktrees until the user removes them."""

from pathlib import Path
import uuid

from . import worktree as _shared
from .core import worktree as _core

main_commit = _shared.main_commit
link_runtime_state = _shared.link_runtime_state
symlink_lake_cache = _shared.symlink_lake_cache


def _name(name: str) -> str:
    """Give the agent name with the Bump prefix."""
    return "bump-" + name


def agent_branch(name: str) -> str:
    """Give the Git branch name for the Bump agent."""
    return _shared.agent_branch(_name(name))


def agent_worktree(project_path: Path, name: str) -> Path:
    """Give the worktree path for the Bump agent."""
    return _shared.agent_worktree(project_path, _name(name))


def create_worktree(name: str, project_path: Path, *, base: str | None = None) -> Path:
    """Make a new private worktree and branch for the Bump agent. Start it at base, if base is given.

    Existing work causes ValueError. This function does not overwrite it.
    """
    from . import bump_worktree as owned
    return _core.create_worktree(owned, name, project_path, base=base,
                                 error="existing Bump work must be recovered, not overwritten")


def verify_candidate_commit(project_path, name, commit_sha, *, allow_unchanged=False):
    """Verify the candidate commit of the Bump agent with the shared Git mechanics."""
    return _shared.verify_candidate_commit(
        project_path, _name(name), commit_sha, allow_unchanged=allow_unchanged)


def force_sync_from_main(project_path, name):
    """Force the Bump agent worktree to the main commit. Save the owned tree before you call this."""
    # Callers must checkpoint the exact owned tree before requesting this.
    return _shared.force_sync_from_main(project_path, _name(name))


def cleanup_worktree(name, worktree_path, project_path):
    """Keep completed and partial private work available for inspection and continuation."""
    if Path(worktree_path) != agent_worktree(project_path, name):
        raise ValueError("not a Bump-owned worktree")


def role_view(project_path: Path, role: str) -> Path:
    """Give a fresh checkout to planning or review. Do not give write access to the source tree of the user.

    The caller gives trusted roles. Native backend restrictions and the final
    context check are still necessary. A worktree alone is not a security sandbox.
    """
    from . import bump_worktree as owned
    return _core.role_view(owned, project_path, role, error="unknown Bump view role")
