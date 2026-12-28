"""Independent, phase-scoped Forum MCP interface for ``unity autoformalize``.

Supplied-source, strategy, candidate and review state lives in this pipeline's
own forum directory. Neither solve nor prove imports this interface.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from fastmcp import FastMCP

from .. import artifacts, worktree
from .. import autoformalize as _pipeline
from ..autoformalize import (
    autoformalize_contract, autoformalize_state, autoformalize_spec as autoformalize_files,
    autoformalize_representation,
)
from . import server as discussion
from ..core import server as _server_core

SemanticReview = autoformalize_files.SemanticReview
RepresentationRepairRequest = autoformalize_files.RepresentationRepairRequest
RepresentationReview = autoformalize_files.RepresentationReview
SourceDiagnosis = autoformalize_files.SourceDiagnosis
normalize_outputs = autoformalize_files.normalize_outputs

_hooks = sys.modules[__name__]

PIPELINE = "autoformalize"
FORUM_DIR = Path("forum")
PROJECT_ROOT: Path | None = None
PROFILE = "chunking"
PROFILES = {"chunking", "formalizing", "critic", "retrospective", "source_repair", "representation_review"}

_forum = _server_core.FormalForum(_hooks, _pipeline)
_root = _forum._root
_artifacts_dir = _forum._artifacts_dir
_author = _forum._author
_thread_id = _forum._thread_id
_ensure_thread = _forum._ensure_thread
_mirror = _forum._mirror
_git = _forum._git
_finalization_lock = _forum._finalization_lock
_merge_lock = _forum._merge_lock
_try_merge_lock = _forum._try_merge_lock
_submit_formal_commit = _forum._submit_formal_commit
read_metrics = _forum.read_metrics
_task_focus = _forum._task_focus
_related_tasks = _forum._related_tasks
_finding_view = _forum._finding_view
_relevant_findings = _forum._relevant_findings
_verified_dependency_outputs = _forum._verified_dependency_outputs
_spec = _forum._spec
_detail = _forum._detail
_requirement_spec = _forum._requirement_spec
verification_blockers = _forum.verification_blockers
global_completion_requirements = _forum.global_completion_requirements
task_readiness = _forum.task_readiness
_read_finding_file = _forum._read_finding_file
_snapshot_finding_files = _forum._snapshot_finding_files
_current_formal_candidate = _forum._current_formal_candidate
has_pending_formal_candidate = _forum.has_pending_formal_candidate
unresolved_formal_tasks = _forum.unresolved_formal_tasks
_sync_blocked = _forum._sync_blocked
_accepted_formal_main = _forum._accepted_formal_main
ready_statement_prerequisites = _forum.ready_statement_prerequisites
_declared_prerequisite = _forum._declared_prerequisite
_checkpoint_manifest_path = _forum._checkpoint_manifest_path
_worktree_assignment_path = _forum._worktree_assignment_path
_record_worktree_assignment = _forum._record_worktree_assignment
_saved_task_checkpoint = _forum._saved_task_checkpoint
_checkpoint_task_worktree = _forum._checkpoint_task_worktree
_restore_private_files = _forum._restore_private_files
_restore_task_checkpoint_if_current = _forum._restore_task_checkpoint_if_current
_reset_formal_assignment = _forum._reset_formal_assignment
_finish_repair_handoff = _forum._finish_repair_handoff
prepare_formal_worktree = _forum.prepare_formal_worktree
run = _forum.run
main = _forum.main
forum_post = _forum.forum_post
forum_read = _forum.forum_read
artifact_info = _forum.artifact_info
artifact_read = _forum.artifact_read
read_finding = _forum.read_finding
register_strategy = _forum.register_strategy
claim_strategy = _forum.claim_strategy
reserve_files = _forum.reserve_files
assist_strategy = _forum.assist_strategy
unclaim_strategy = _forum.unclaim_strategy
yield_task = _forum.yield_task
mark_strategy_incorrect = _forum.mark_strategy_incorrect
publish_finding = _forum.publish_finding
report_obstacle = _forum.report_obstacle
ask_question = _forum.ask_question
answer_question = _forum.answer_question
emit_formalization_candidate = _forum.emit_formalization_candidate
finalize_formalization = _forum.finalize_formalization
sync_from_main = _forum.sync_from_main
report_source_issue = _forum.report_source_issue
submit_source_repair = _forum.submit_source_repair
request_rechunk = _forum.request_rechunk
validate_chunks = _forum.validate_chunks


def configure(forum_dir: Path, project_root: Path, profile: str = "chunking") -> None:
    _forum.set_paths(forum_dir, project_root, profile)
    _forum.set_discussion()


def autoformalize_status() -> dict:
    """Return exact authoritative state for the current autoformalize run."""
    return autoformalize_state.load_state(FORUM_DIR)


def autoformalize_metrics() -> dict:
    """Return compact run-scoped timing, worker, token, and cost telemetry."""
    return read_metrics(FORUM_DIR, _root())


def autoformalize_requirements(offset: int = 0, limit: int = 20) -> str:
    """Read the complete global coverage ledger in stable-ID-sorted pages.

    Continue with next_offset until null. Task-filtered views never establish
    full source coverage. Large pages are stored as exact readable artifacts.
    """
    return _server_core.requirements(_hooks, autoformalize_state, offset, limit)


def autoformalize_task(task_id: str) -> str:
    """Read one task's exact requirements, source citations and current evidence."""
    return _server_core.task_detail(
        _hooks, autoformalize_state, autoformalize_representation, autoformalize_files, task_id,
    )


def autoformalize_brief(author: str, task_id: str = "") -> str:
    """Return bounded task-focused state; global review uses the paged ledger."""
    return _server_core.brief(
        _hooks, autoformalize_files, autoformalize_representation, autoformalize_state, 'autoformalize',
        author, task_id,
    )


MAX_FINDING_FILES = 8
MAX_FINDING_FILE_BYTES = 256 * 1024
MAX_FINDING_TOTAL_BYTES = 1024 * 1024


def refine_chunks(author: str, expected_revision: int,
                  changes: autoformalize_state.ChunkRefinement) -> dict:
    """Revise informal nodes with an atomic state-revision check and explicit split/merge lineage.

    Upserts are complete informal node rows. Replacements name old_ids, new_ids,
    and a reason. Source obligations and machine-owned status cannot be edited.
    """
    return _server_core.source_refine_chunks(
        _hooks, autoformalize_state, author, expected_revision, changes,
    )


def submit_representation_review(author: str, task_id: str, review: RepresentationReview) -> dict:
    """Submit evidence for the exact input assigned to this fresh representation reviewer."""
    return _server_core.submit_representation_review(
        _hooks, autoformalize_representation, author, task_id, review,
    )


def submit_source_diagnosis(author: str, issue_id: str, review: SourceDiagnosis) -> dict:
    """Classify a reported source problem before repair adoption or encoding invalidation."""
    return _server_core.submit_source_diagnosis(
        _hooks, autoformalize_representation, author, issue_id, review,
    )


def submit_formalization_verdict(
    author: str,
    verdict: str,
    summary: str,
    review: SemanticReview,
    reopen_tasks: list[str] | None = None,
    evidence: str = "",
    representation_repairs: list[RepresentationRepairRequest] | None = None,
) -> dict:
    """Submit snapshot-bound semantic evidence. Approval requires every requirement to pass.

    Read autoformalize_status() for the current snapshot_id and immutable requirements.
    Free-text evidence is optional context, never a substitute for structured review.
    Approval remains pending until the controller verifies that source bytes are unchanged.
    Optional representation_repairs route focused v3 lean_reopen work; they never approve outputs.
    """
    return _server_core.submit_formalization_verdict(
        _hooks, autoformalize_state, author, verdict, summary, review, reopen_tasks, evidence,
        representation_repairs,
    )


COMMON, COORDINATION, SOURCE_FEEDBACK = _forum.groups(
    autoformalize_status, autoformalize_metrics, autoformalize_brief, autoformalize_task, autoformalize_requirements,
)
PROFILE_TOOLS = _forum.profiles(COMMON, COORDINATION, SOURCE_FEEDBACK)


def build_server(profile: str) -> FastMCP:
    """Expose only the independent autoformalize tools required by this phase."""
    if profile not in PROFILES:
        raise ValueError(f"Unknown autoformalize MCP profile: {profile}")
    server = FastMCP(f"unity-autoformalize-forum-{profile}", strict_input_validation=True)
    for tool in PROFILE_TOOLS[profile]:
        server.tool(tool)
    return server


if __name__ == "__main__":
    main()
