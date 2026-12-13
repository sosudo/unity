"""Reserve project files for Bump tasks and check the paths that Git reports. Keep private source
files intact.
"""

from __future__ import annotations

from pathlib import Path

from .core import files
from .core.files import (
    checked_inventory, immutable_git_paths, inventory_blockers, normalize_cleanup,
    normalize_paths, record_candidate_reservations, reservations,
)


def reserve_files(forum_dir: Path, author: str, task_id: str, paths: list[str],
                  *, share_with: list[str] | None = None) -> dict:
    """Reserve files in the bump task record."""
    from . import bump_scope, bump_state

    return files.reserve_files(
        bump_state, bump_scope, forum_dir, author, task_id, paths, share_with=share_with,
    )


def validate_candidate_files(state: dict, candidate: dict, *, changed_paths: list[str] | None = None,
                             deleted_paths: list[str] | None = None) -> list[dict]:
    """Check the files that the bump candidate changes or deletes."""
    from . import bump_scope, bump_state

    return files.validate_candidate_files(
        bump_state, bump_scope, "Bump", state, candidate,
        changed_paths=changed_paths, deleted_paths=deleted_paths,
    )
