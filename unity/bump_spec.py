"""Check the Bump input, task plans, file reservations and review data."""

import hashlib
import json
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path

from pydantic import Field

from . import artifacts
from .core import representation as review
from .core import spec
from .core.spec import (
    _digest,
    _known,
    _rows,
    _task_map,
    _text,
    checked_inventory,
    digest,
    immutable_git_paths,
    informal_interpretation_hash,
    inventory_blockers,
    library_declarations,
    normalize_cleanup,
    normalize_paths,
    prerequisite_declarations,
    record_candidate_reservations,
    reservations,
    scope_bytes,
    task_spec_hash,
)

_hooks = sys.modules[__name__]


class PlanValidationError(spec.PlanValidationError):
    """Report an error in the bump plan."""


_validator = spec.SpecValidator("bump", PlanValidationError, allow_empty_tasks=True)
_refs = _validator._refs
_object = _validator._object
normalize_requirements = _validator.normalize_requirements
normalize_spec = _validator.normalize_spec
normalize_outputs = _validator.normalize_outputs
normalize_informal_nodes = _validator.normalize_informal_nodes


class RequirementReview(review.RequirementWithRepairs):
    """A critic's check of one immutable requirement against actual declarations."""


class RepairReview(review.RepairReview):
    """Independent evidence about one explicitly recorded source repair."""


class SemanticReview(review.SemanticReview):
    """Evidence bound to one controller-verified source and kernel snapshot."""

    requirements: list[RequirementReview]
    repair_reviews: list[RepairReview] = Field(default_factory=list)


class RepresentationRepairRequest(review.RepresentationRepairRequest):
    """Focused repair intent, never verification or acceptance evidence."""


class RepresentationReview(review.RepresentationReview):
    """A scoped model judgment, not a kernel or final faithfulness receipt."""


class SourceDiagnosis(review.SourceDiagnosis):
    """Distinguish source defects from encodings and false alarms before replan."""


def reserve_files(forum_dir: 'Path', author: 'str', task_id: 'str', paths: 'list[str]',
                  *, share_with: 'list[str] | None' = None) -> 'dict':
    """Reserve files in the bump task record."""
    from . import bump_project as bump_scope, bump_state

    return spec.reserve_files(
        bump_state, bump_scope, forum_dir, author, task_id, paths, share_with=share_with,
    )


def validate_candidate_files(state: 'dict', candidate: 'dict', *, changed_paths: 'list[str] | None' = None,
                             deleted_paths: 'list[str] | None' = None) -> 'list[dict]':
    """Check the files that the bump candidate changes or deletes."""
    from . import bump_project as bump_scope, bump_state

    return spec.validate_candidate_files(
        bump_state, bump_scope, "Bump", state, candidate,
        changed_paths=changed_paths, deleted_paths=deleted_paths,
    )


def bump_paths(paths):
    """Isolate bump coordination while preserving the source tree."""
    return replace(paths, forum=paths.unity / "forum" / "bump")


def store_bytes(
    artifacts_dir: 'Path',
    payload: 'bytes',
    *,
    kind: 'str',
    producer: 'str' = "",
    source: 'str' = "",
    metadata: 'dict | None' = None,
) -> 'dict':
    """Store supplied binary bytes using the generic immutable artifact layout.

    This workflow owns binary ingestion; the shared text-artifact API is unchanged.
    """
    return spec.store_bytes(
        _hooks, artifacts_dir, payload, kind=kind, producer=producer, source=source, metadata=metadata,
    )


def _source_files(paths) -> 'list[Path]':
    root = paths.unity / "source"
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Bump requires the original source bundle written by migration preparation")
    files = []
    for path in sorted(root.rglob("*")):
        # Do not snapshot arbitrary external files through source symlinks.
        if path.is_symlink():
            raise ValueError(f"source symlinks are not supported: {path.relative_to(root)}")
        if path.is_file() and path.name != ".DS_Store":
            files.append(path)
    if not files or not any(path.stat().st_size for path in files):
        raise ValueError("Bump original source bundle is missing or empty")
    return files


def source_digest(paths) -> 'str':
    """Hash paths and exact bytes, detecting additions, removals and renames too."""
    return _digest({
        path.relative_to(paths.unity / "source").as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in _source_files(paths)
    })


def snapshot_sources(paths) -> 'dict':
    """Record a byte-preserving document bundle without changing the source tree."""
    return spec.snapshot_sources(_hooks, 'bump', paths)


def source_matches(paths, state: 'dict') -> 'bool':
    """Check the current input bytes against the source bound to this run."""
    try:
        return source_digest(paths) == (state.get("input_source") or {}).get("sha256")
    except (OSError, ValueError):
        return False


def require_source_matches(paths, state: 'dict') -> 'None':
    """Input edits need a fresh run, not more attempts at an obsolete source."""
    return spec.require_source_matches(_hooks, 'bump', paths, state)
