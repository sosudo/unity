"""Independent, phase-scoped Forum MCP interface for ``unity bump``.

Supplied-source, strategy, candidate and review state lives in this pipeline's
own forum directory. Neither solve nor prove imports this interface.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from fastmcp import FastMCP

from .. import artifacts
from .. import bump as _pipeline
from ..bump import (
    bump_contract, bump_state, bump_orchestrator as worktree, bump_spec as bump_files,
    bump_representation,
)
from . import server as discussion
from ..core import server as _server_core

SemanticReview = bump_files.SemanticReview
RepresentationRepairRequest = bump_files.RepresentationRepairRequest
RepresentationReview = bump_files.RepresentationReview
SourceDiagnosis = bump_files.SourceDiagnosis
normalize_outputs = bump_files.normalize_outputs

_hooks = sys.modules[__name__]

PIPELINE = "bump"
FORUM_DIR = Path("forum")
PROJECT_ROOT: Path | None = None
PROFILE = "chunking"
PROFILES = {"chunking", "formalizing", "critic", "retrospective", "source_repair", "representation_review", "preparing", "repairing", "assisting"}
_COMPILER_WORKFLOW = False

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
    global _COMPILER_WORKFLOW
    _forum.set_paths(forum_dir, project_root, profile)
    from ..bump import bump_tasks
    _COMPILER_WORKFLOW = (FORUM_DIR / bump_tasks.STATE_FILE).exists()
    if _COMPILER_WORKFLOW:
        from . import bump_workflow_server
        bump_workflow_server.configure(FORUM_DIR, PROJECT_ROOT, profile)
    _forum.set_discussion()


def bump_status() -> dict:
    """Return exact authoritative state for the current bump run."""
    return bump_state.load_state(FORUM_DIR)


def bump_metrics() -> dict:
    """Return compact run-scoped timing, worker, token, and cost telemetry."""
    return read_metrics(FORUM_DIR, _root())


def task_readiness(state: dict, task_id: str) -> dict:
    """Expose the actual graph without interpreting free-text obstacle reports."""
    task = state.get("formal_tasks", {}).get(task_id, {})
    def dependencies(kind):
        results = []
        for key in task.get(kind, task.get("dependencies", []) if kind == "statement_dependencies" else []):
            dependency = state.get("formal_tasks", {}).get(key, {})
            complete = dependency.get("status") == "complete"
            row = {"task_id": key, "interface_available": bump_state.interface_available(state, key)}
            if dependency.get("migration"):
                row.update(repair_integrated=complete,
                           native_preservation_accepted=state.get("formalization", {}).get("status") == "accepted")
            else:
                row["proof_complete"] = complete
            results.append(row)
        return results
    return {"runnable": bump_state.task_ready(state, task),
            "statement_dependencies": dependencies("statement_dependencies"),
            "proof_dependencies": dependencies("proof_dependencies")}


def bump_requirements(offset: int = 0, limit: int = 20) -> str:
    """Read the complete global coverage ledger in stable-ID-sorted pages.

    Continue with next_offset until null. Task-filtered views never establish
    full source coverage. Large pages are stored as exact readable artifacts.
    """
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be from 1 through 100")
    state = bump_state.load_state(FORUM_DIR)
    formal = state["formalization"]
    rows = sorted(formal.get("requirements", []), key=lambda item: item["id"])
    end = min(len(rows), offset + limit)
    spec = _spec(state)
    scope = spec.get("scope", {})
    scope_ids = set(scope.get("targets", [])) | set(scope.get("references", []))
    scope_ids.update(key for item in scope.get("excluded", []) for key in item.get("anchor_ids", []))
    contract = formal.get("contract") or {}
    page_ids = {row["id"] for row in rows[offset:end]}
    migration_occurrences = {key: {"original_id": key, **value}
                            for key, value in contract.get("migration_correspondences", {}).items()
                            if "requirement-" + key in page_ids}
    migration_commands = {}
    if contract.get("migration_policy") == 1:
        from ..bump import bump_planner
        empty_module_commands = bump_planner.empty_module_commands
        commands = empty_module_commands(contract["project_baseline"]["migration"]["original_index"])
        migration_commands = {key: {"command_obligation": key, **value} for key, value in commands.items()
                              if "requirement-" + key in page_ids}
    return _detail({
        "run_id": state.get("run_id"), "revision": state.get("revision"),
        "formalization_revision": formal.get("revision"),
        "contract_sha256": (formal.get("contract") or {}).get("sha256"),
        "scope": scope if offset == 0 else None,
        "scope_anchors": [item for item in spec.get("anchors", []) if item["id"] in scope_ids]
                         if offset == 0 else [],
        "scope_details_at_offset": 0,
        "total": len(rows), "offset": offset,
        "next_offset": end if end < len(rows) else None,
        "requirements": rows[offset:end],
        **({"migration_occurrences": migration_occurrences} if migration_occurrences else {}),
        **({"migration_empty_module_commands": migration_commands} if migration_commands else {}),
        "remaining_global_requirements": global_completion_requirements(state) if offset == 0 else [],
        **_requirement_spec(state, rows[offset:end]),
    }, "requirements")


def bump_task(task_id: str) -> str:
    """Read one task's exact requirements, source citations and current evidence."""
    return _server_core.task_detail(
        _hooks, bump_state, bump_representation, bump_files, task_id,
    )


def _append_migration_brief(formal: dict, lines: list[str]) -> None:
    """Add instructions for declaration repairs to the migration brief."""
    from ..bump import bump_migration
    is_migration = bump_migration.is_migration
    if is_migration(formal.get("contract") or {}):
        lines.extend([
            "Migration assignments are declaration repairs, including mutual declaration groups "
            "and separately identified command errors.",
            "Completed repair tasks have integrated patches. Native preservation and no-new-trust "
            "verification remain pending until the final selected-source review.",
            "Independent tasks can share a file in private worktrees; Unity serializes integration. "
            "Submit your declaration repair while unrelated declarations remain broken.",
            "The final critic reviews every original occurrence via bump_requirements, including "
            "those with no repair task. To reopen one, supply its original_id in reopen_tasks; "
            "the controller creates a declaration assignment without inventing a module task.",
        ])


def bump_brief(author: str, task_id: str = "") -> str:
    """Return bounded task-focused state; global review uses the paged ledger."""
    return _server_core.brief(
        _hooks, bump_files, bump_representation, bump_state, 'bump', author, task_id,
    )


MAX_FINDING_FILES = 8
MAX_FINDING_FILE_BYTES = 256 * 1024
MAX_FINDING_TOTAL_BYTES = 1024 * 1024


def _stage_checkpoint(tree: Path) -> None:
    """Stage tracked files and new files in separate steps."""
    # Tracked files can live below ignored parents. Updating those tracked
    # paths is valid, while adding the same explicit paths as new files is not.
    # Keep nonignored new files separate so no force-add exposes private state.
    for listing, staging in (("--cached", "--update"), ("--others", "--all")):
        names = _git(tree, "ls-files", listing, "--exclude-standard", "-z",
                     "--", ".", ":(exclude).unity", ":(exclude).lake").stdout.split("\0")
        names = sorted({name for name in names if name})
        for start in range(0, len(names), 256):
            _git(tree, "--literal-pathspecs", "add", staging, "--", *names[start:start + 256])


def refine_chunks(author: str, expected_revision: int,
                  changes: bump_state.ChunkRefinement) -> dict:
    """Revise informal nodes with an atomic state-revision check and explicit split/merge lineage.

    Upserts are complete informal node rows. Replacements name old_ids, new_ids,
    and a reason. Source obligations and machine-owned status cannot be edited.
    """
    return _server_core.project_refine_chunks(_hooks, bump_state, author, expected_revision, changes)


def submit_representation_review(author: str, task_id: str, review: RepresentationReview) -> dict:
    """Submit evidence for the exact input assigned to this fresh representation reviewer."""
    return _server_core.submit_representation_review(_hooks, bump_representation, author, task_id, review)


def submit_source_diagnosis(author: str, issue_id: str, review: SourceDiagnosis) -> dict:
    """Classify a reported source problem before repair adoption or encoding invalidation."""
    return _server_core.submit_source_diagnosis(_hooks, bump_representation, author, issue_id, review)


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

    Read bump_status() for the current snapshot_id and immutable requirements.
    Free-text evidence is optional context, never a substitute for structured review.
    Approval remains pending until the controller verifies that source bytes are unchanged.
    Optional representation_repairs route focused v3 lean_reopen work; they never approve outputs.
    """
    return _server_core.submit_formalization_verdict(
        _hooks, bump_state, author, verdict, summary, review, reopen_tasks, evidence,
        representation_repairs,
    )


COMMON, COORDINATION, SOURCE_FEEDBACK = _forum.groups(
    bump_status, bump_metrics, bump_brief, bump_task, bump_requirements,
)
PROFILE_TOOLS = _forum.profiles(COMMON, COORDINATION, SOURCE_FEEDBACK)


def build_server(profile: str) -> FastMCP:
    """Expose only the independent bump tools required by this phase."""
    if profile not in PROFILES:
        raise ValueError(f"Unknown bump MCP profile: {profile}")
    if _COMPILER_WORKFLOW:
        from . import bump_workflow_server
        return bump_workflow_server.build_server(profile)
    if profile not in PROFILE_TOOLS:
        raise ValueError("compiler Bump profile requires compiler-migration-v2 state")
    server = FastMCP(f"unity-bump-forum-{profile}", strict_input_validation=True)
    for tool in PROFILE_TOOLS[profile]:
        server.tool(tool)
    return server


if __name__ == "__main__":
    main()
