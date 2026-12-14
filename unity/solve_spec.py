"""Check the Solve input, task plans, file reservations and review data."""

import hashlib
import json
import sys
import time
import uuid
from pathlib import Path

from pydantic import Field

from . import artifacts
from .core import representation as review
from .core import spec
from .core.spec import (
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
    task_spec_hash,
)

_hooks = sys.modules[__name__]


class PlanValidationError(spec.PlanValidationError):
    """Report an error in the solve plan."""


_validator = spec.SpecValidator("solve", PlanValidationError)
_refs = _validator._refs
_object = _validator._object
normalize_requirements = _validator.normalize_requirements
normalize_spec = _validator.normalize_spec
normalize_outputs = _validator.normalize_outputs
normalize_informal_nodes = _validator.normalize_informal_nodes


class RequirementReview(review.RequirementReview):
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
    """Reserve files in the solve task record."""
    from . import solve_state

    return spec.reserve_files(
        solve_state, None, forum_dir, author, task_id, paths, share_with=share_with,
    )


def validate_candidate_files(state: 'dict', candidate: 'dict', *, changed_paths: 'list[str] | None' = None,
                             deleted_paths: 'list[str] | None' = None) -> 'list[dict]':
    """Check the files that the solve candidate changes or deletes."""
    from . import solve_state

    return spec.validate_candidate_files(
        solve_state, None, "Solve", state, candidate,
        changed_paths=changed_paths, deleted_paths=deleted_paths,
    )


def solve_paths(paths):
    """Solving and formalizing share solve's existing Forum and source tree."""
    return paths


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


def source_digest(paths) -> 'str':
    """Digest only canonical accepted paper bytes, not changing agent drafts."""
    return hashlib.sha256((paths.unity / "source" / "PROOF.tex").read_bytes()).hexdigest()


def snapshot_sources(paths) -> 'dict':
    """Return exact accepted provenance; never bless supplied drafts as a paper."""
    from .solve_state import formal_source, load_state

    state = load_state(paths.forum)
    require_source_matches(paths, state)
    return formal_source(state)


def source_matches(paths, state: 'dict') -> 'bool':
    """Check accepted immutable artifact/components and canonical paper bytes."""
    from .solve_state import formal_source

    try:
        source = formal_source(state)
        if not source or source_digest(paths) != source["sha256"]:
            return False
        for item in source["source_refs"]:
            payload = artifacts.artifact_bytes(paths.artifacts, item["artifact_id"])
            if hashlib.sha256(payload).hexdigest() != item["sha256"]:
                return False
        return True
    except (KeyError, OSError, ValueError):
        return False


def require_source_matches(paths, state: 'dict') -> 'None':
    """Formalization requires the same problem and independently accepted paper."""
    try:
        problem = paths.unity_md.read_bytes()
    except OSError as exc:
        raise ValueError("solve requires the original UNITY.md problem") from exc
    if hashlib.sha256(problem).hexdigest() != state.get("problem_sha256"):
        raise ValueError("solve UNITY.md changed; start a fresh run without --continue")
    if not source_matches(paths, state):
        raise ValueError("solve formalization requires exact accepted PROOF.tex and artifacts; "
                         "restore the accepted paper or use propose_source_fix/reopen_solving")
