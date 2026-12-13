"""Manage worktrees for Formalize only. Keep completed worktrees until the user removes them."""

from pathlib import Path
import uuid

from . import worktree as _shared
from .core import worktree as _core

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
    from . import formalize_worktree as owned
    return _core.create_worktree(owned, name, project_path, base=None,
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
    from . import formalize_worktree as owned
    return _core.role_view(owned, project_path, role, error="unknown Formalize view role")
