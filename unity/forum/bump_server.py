"""Independent, phase-scoped Forum MCP interface for ``unity bump``.

Supplied-source, strategy, candidate and review state lives in this pipeline's
own forum directory. Neither solve nor prove imports this interface.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import stat
import sys
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Annotated, Literal

from fastmcp import FastMCP
from pydantic import Field

from .. import artifacts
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


def configure(forum_dir: Path, project_root: Path, profile: str = "chunking") -> None:
    global FORUM_DIR, PROJECT_ROOT, PROFILE, _COMPILER_WORKFLOW
    if profile not in PROFILES:
        raise ValueError(f"unknown bump Forum profile '{profile}'")
    FORUM_DIR = Path(forum_dir)
    PROJECT_ROOT = Path(project_root).resolve()
    PROFILE = profile
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    from ..bump import bump_tasks
    _COMPILER_WORKFLOW = (FORUM_DIR / bump_tasks.STATE_FILE).exists()
    if _COMPILER_WORKFLOW:
        from . import bump_workflow_server
        bump_workflow_server.configure(FORUM_DIR, PROJECT_ROOT, profile)
    discussion.FORUM_DIR = FORUM_DIR
    discussion.PROJECT_ROOT = PROJECT_ROOT
    discussion.ICRL_ENABLED = False


def _root() -> Path:
    return _server_core._formal_root(_hooks, 'bump')


def _artifacts_dir() -> Path:
    return _root() / ".unity" / "artifacts"


def _author(author: str) -> str:
    return _server_core._author(author)


def _thread_id(thread_id: str) -> str:
    key = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(thread_id or "global")).strip("-")
    return "bump-" + (key or "global")


def _ensure_thread(thread_id: str) -> str:
    return _server_core._ensure_thread(_hooks, 'Bump', thread_id)


def _mirror(author: str, title: str, body: str, target: str = "") -> None:
    tid = _ensure_thread(target or "global")
    discussion.forum_post(tid, author, f"{title}\n\n{body}"[:8000])


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return _server_core._git(cwd, *args, check=check)


def _finalization_lock(author: str):
    return _server_core._finalization_lock(_hooks, 'bump', author)


def _merge_lock():
    """Serialize contract/source reopen with controller integration and final acceptance."""
    return _server_core._merge_lock(_hooks)


def _try_merge_lock():
    """Never wait for main while holding a worker's finalization lock."""
    return _server_core._try_merge_lock(_hooks)


def _submit_formal_commit(
    strategy_id: str,
    author: str,
    task_id: str,
    commit_sha: str,
    *,
    notes: str = "",
    supersedes: str = "",
    stage: str = "complete",
    outputs: list[dict] | None = None,
    obsolete_files: list[dict] | None = None,
    submission_context: dict | None = None,
) -> dict:
    from ..bump import bump_workspace as bump_cache, bump_spec as bump_files
    return _server_core._submit_formal_commit(
        _hooks, bump_cache, bump_files, bump_contract, bump_state, strategy_id, author, task_id,
        commit_sha, notes=notes, supersedes=supersedes, stage=stage, outputs=outputs,
        obsolete_files=obsolete_files, submission_context=submission_context,
    )


def bump_status() -> dict:
    """Return exact authoritative state for the current bump run."""
    return bump_state.load_state(FORUM_DIR)


def read_metrics(forum_dir: Path, project_root: Path) -> dict:
    """Read telemetry; repair latency ends at diagnostic clearance, not acceptance."""
    return _server_core.read_metrics(bump_state, 'bump', forum_dir, project_root)


def bump_metrics() -> dict:
    """Return compact run-scoped timing, worker, token, and cost telemetry."""
    return read_metrics(FORUM_DIR, _root())


def _task_focus(state: dict, author: str, task_id: str = "") -> tuple[set[str], set[str]]:
    """Keep direct assignments distinct from their supporting prerequisites."""
    return _server_core._task_focus(_hooks, bump_state, 'BUMP', state, author, task_id)


def _related_tasks(state: dict, task_ids: set[str]) -> set[str]:
    """Include the prerequisite closure without broadening a focused view."""
    return _server_core._related_tasks(state, task_ids)


def _finding_view(state: dict, finding: dict) -> dict:
    """Annotate capture-context drift without modifying the durable evidence."""
    return _server_core._finding_view(state, finding)


def _relevant_findings(state: dict, related: set[str]) -> list[dict]:
    return _server_core._relevant_findings(_hooks, state, related)


def _verified_dependency_outputs(state: dict, task_ids: set[str]) -> list[dict]:
    """Advertise only current controller-verified outputs, never local claims."""
    return _server_core._verified_dependency_outputs(bump_state, state, task_ids)


def _spec(state: dict) -> dict:
    formal = state.get("formalization", {})
    return formal.get("spec") or (formal.get("contract") or {}).get("spec") or {}


def _detail(payload: dict, source: str) -> str:
    return _server_core._detail(_hooks, 'bump', payload, source)


def _requirement_spec(state: dict, requirements: list[dict]) -> dict:
    """Resolve only the immutable citations/prerequisites needed by these rows."""
    return _server_core._requirement_spec(_hooks, state, requirements)


def verification_blockers(state: dict, task_id: str = "") -> list[dict]:
    """Last checked candidate failures, never future global completion conditions."""
    return _server_core.verification_blockers(bump_state, state, task_id)


def global_completion_requirements(state: dict) -> list[dict]:
    return _server_core.global_completion_requirements(bump_contract, state)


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


def forum_post(thread_id: str, author: str, content: str, reply_to: list[str] | None = None) -> dict:
    """Post free-form discussion; this does not reserve work or submit results."""
    author = _author(author)
    return discussion.forum_post(_ensure_thread(thread_id), author, content, reply_to)


def forum_read(thread_id: str, sort: str = "hot") -> dict:
    """Read one raw discussion thread when the compact brief is insufficient."""
    return discussion.forum_read(_ensure_thread(thread_id), sort)


def artifact_info(artifact_id: str) -> dict:
    """Return immutable artifact metadata without loading its content."""
    return artifacts.artifact_info(_artifacts_dir(), artifact_id)


def artifact_read(artifact_id: str, offset: int = 0, limit: int = 12000) -> dict:
    """Read one bounded page of an immutable artifact."""
    return _server_core.formal_artifact_read(_hooks, 'bump', artifact_id, offset, limit)


def read_finding(finding_id: str) -> str:
    """Read an exact finding and its immutable code references, including superseded work."""
    return _server_core.read_finding(_hooks, bump_state, finding_id)


def register_strategy(
    author: str,
    description: str,
    target: str = "",
    strategy_family: str = "",
    central_claim: str = "",
) -> dict:
    """Register one distinct strategy for the current formalization target."""
    return _server_core.register_strategy(
        _hooks, bump_state, author, description, target, strategy_family, central_claim,
    )


def claim_strategy(strategy_id: str, author: str) -> dict:
    """Atomically reserve a registered strategy."""
    return bump_state.claim_strategy(FORUM_DIR, strategy_id, _author(author))


def reserve_files(author: str, task_id: str, paths: list[str],
                  share_with: list[str] | None = None) -> dict:
    """Reserve task files; only the owning task can explicitly grant other tasks sharing."""
    from ..bump import bump_spec as bump_files
    return _server_core.reserve_files(_hooks, bump_files, author, task_id, paths, share_with)


def assist_strategy(strategy_id: str, author: str, contribution: str = "") -> dict:
    """Join a claimed strategy with a distinct supporting contribution."""
    return bump_state.assist_strategy(FORUM_DIR, strategy_id, _author(author), contribution)


def unclaim_strategy(strategy_id: str, author: str, reason: str = "") -> dict:
    """Release an owned strategy that may remain viable."""
    return _server_core.unclaim_strategy(_hooks, bump_state, strategy_id, author, reason)


def yield_task(author: str, task_id: str, reason: str,
               waiting_for: list[str] | None = None) -> dict:
    """End this agent's attempt, preserving work and other agents' approaches."""
    return _server_core.yield_task(_hooks, bump_state, author, task_id, reason, waiting_for)


def mark_strategy_incorrect(strategy_id: str, author: str, reason: str) -> dict:
    """Close an owned strategy after establishing why it cannot work."""
    return _server_core.mark_strategy_incorrect(_hooks, bump_state, strategy_id, author, reason)


MAX_FINDING_FILES = 8
MAX_FINDING_FILE_BYTES = 256 * 1024
MAX_FINDING_TOTAL_BYTES = 1024 * 1024


def _read_finding_file(tree_fd: int, relative: Path) -> bytes:
    """Read a stable bounded source file, without following any path-component symlink."""
    return _server_core._read_finding_file(_hooks, tree_fd, relative)


def _snapshot_finding_files(author: str, files: list[str], target: str) -> tuple[list[dict], dict]:
    """Save explicitly shared source; never create/commit/reset an agent's worktree."""
    return _server_core._snapshot_finding_files(_hooks, bump_state, 'bump', author, files, target)


def publish_finding(
    author: str,
    kind: str,
    title: str,
    content: str,
    confidence: Annotated[int, Field(
        ge=0, le=100, strict=True,
        description="Integer confidence from 0 to 100; 95 means 95%, not 0.95.",
    )],
    target: str = "",
    strategy_id: str = "",
    evidence: str = "",
    supersedes: str = "",
    declarations: list[str] | None = None,
    files: list[str] | None = None,
) -> dict:
    """Publish live knowledge; optionally snapshot named private Lean files during formalizing.

    Declarations and checks are agent-reported, not verified by publication.
    Include any private imports needed for reuse; files are never auto-imported or merged.
    Attach up to eight files, 256 KiB per file and 1 MiB combined.
    """
    return _server_core.formal_publish_finding(
        _hooks, bump_state, 'bump', author, kind, title, content, confidence, target, strategy_id,
        evidence, supersedes, declarations, files,
    )


def report_obstacle(
    author: str,
    goal_state: str,
    target: str = "",
    tried: str = "",
    hypothesis: str = "",
) -> dict:
    """Report a concrete blocker visible to every bump worker."""
    author = _author(author)
    result = bump_state.report_obstacle(
        FORUM_DIR, author, goal_state, target=target, tried=tried, hypothesis=hypothesis,
    )
    _mirror(author, f"OBSTACLE {result['obstacle_id']}", goal_state, target)
    return result


def ask_question(author: str, body: str, to: str = "", target: str = "") -> dict:
    """Ask a targeted or global bump question."""
    return bump_state.ask_question(FORUM_DIR, _author(author), body, to=to, target=target)


def answer_question(question_id: str, author: str, body: str) -> dict:
    """Answer an open bump question."""
    return bump_state.answer_question(FORUM_DIR, question_id, _author(author), body)


def emit_formalization_candidate(
    strategy_id: str,
    author: str,
    task_id: str,
    commit_sha: str,
    notes: str = "",
    supersedes: str = "",
    stage: Literal["representation", "complete"] = "complete",
    outputs: list[dict] | None = None,
    obsolete_files: list[dict] | None = None,
) -> dict:
    """Compatibility API for submitting an already-committed implementation."""
    author = _author(author)
    with _finalization_lock(author):
        return _submit_formal_commit(
            strategy_id, author, task_id, commit_sha,
            notes=notes, supersedes=supersedes, stage=stage, outputs=outputs,
            obsolete_files=obsolete_files,
        )


def finalize_formalization(
    strategy_id: str,
    author: str,
    task_id: str,
    changed_paths: list[str] | None = None,
    notes: str = "",
    supersedes: str = "",
    stage: Literal["representation", "complete"] = "complete",
    outputs: list[dict] | None = None,
    obsolete_files: list[dict] | None = None,
) -> dict:
    """Commit current worktree bytes and submit one immutable formal candidate.

    Unchanged complete work submits the existing commit for re-verification.
    An unchanged, already-adopted representation returns its existing acceptance.

    The Bump controller checks and integrates the exact resulting commit.
    Declaration repairs may integrate provisionally while other errors remain;
    final migration acceptance requires native selected-source verification.
    """
    return _server_core.finalize_formalization(
        _hooks, bump_state, 'bump', strategy_id, author, task_id, changed_paths, notes,
        supersedes, stage, outputs, obsolete_files,
    )


def _current_formal_candidate(state: dict, candidate: dict) -> bool:
    return bump_state.candidate_is_current(state, candidate)


def has_pending_formal_candidate(state: dict, author: str = "") -> bool:
    """Whether current-revision candidate bytes must remain on an author's branch."""
    return _server_core.has_pending_formal_candidate(_hooks, bump_state, state, author)


def unresolved_formal_tasks(state: dict, author: str) -> list[str]:
    """Current claimed/assisted work and queued candidate targets for an author."""
    return _server_core.unresolved_formal_tasks(_hooks, bump_state, state, author)


def _sync_blocked(reason: str, error: str) -> dict:
    return {"ok": False, "blocked": True, "reason": reason, "error": error}


def _accepted_formal_main(state: dict) -> str:
    return _server_core._accepted_formal_main(_hooks, state)


def ready_statement_prerequisites(state: dict, task_id: str) -> list[dict]:
    """Ready missing interfaces upstream of a blocked informal assignment only."""
    return _server_core.ready_statement_prerequisites(bump_state, state, task_id)


def _declared_prerequisite(state: dict, task_id: str, prerequisite_id: str) -> bool:
    """An exact repair may revisit an existing statement or proof prerequisite."""
    return _server_core._declared_prerequisite(state, task_id, prerequisite_id)


def _checkpoint_manifest_path(author: str, task_id: str, run_id: str) -> Path:
    key = bump_state.digest([run_id, bump_state.author_key(author), task_id])
    return FORUM_DIR / "worktree-checkpoints" / f"{key}.json"


def _worktree_assignment_path(author: str, state: dict) -> Path:
    key = bump_state.digest([state.get("run_id", ""), bump_state.author_key(author)])
    return FORUM_DIR / "worktree-checkpoints" / f"{key}.assignment.json"


def _record_worktree_assignment(author: str, task_id: str, revision: int | None,
                               state: dict, *, pending: bool = False,
                               repair_handoff: dict | None = None) -> dict:
    return _server_core._record_worktree_assignment(
        _hooks, bump_state, author, task_id, revision, state, pending=pending,
        repair_handoff=repair_handoff,
    )


def _saved_task_checkpoint(author: str, task_id: str, state: dict) -> dict | None:
    return _server_core._saved_task_checkpoint(_hooks, bump_state, author, task_id, state)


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


def _checkpoint_task_worktree(tree: Path, author: str, task_id: str, task_revision: int | None) -> dict:
    """Checkpoint a stopped, locked tree before reassignment; never accept it.

    The immutable ref/artifacts and small recovery manifest precede any reset.
    Ignored private files are not added to Git or mixed into future candidates.
    """
    return _server_core._checkpoint_task_worktree(
        _hooks, bump_state, PIPELINE, tree, author, task_id, task_revision,
    )


def _restore_private_files(tree: Path, artifact_id: str) -> list[str]:
    """Restore only private paths; never follow a parent symlink out of the tree."""
    return _server_core._restore_private_files(_hooks, tree, artifact_id)


def _restore_task_checkpoint_if_current(
    tree: Path, author: str, task_id: str, task_revision: int | None, state: dict, main_sha: str,
) -> dict:
    return _server_core._restore_task_checkpoint_if_current(
        _hooks, bump_state, tree, author, task_id, task_revision, state, main_sha,
    )


def _reset_formal_assignment(tree: Path, author: str, task_id: str, revision: int | None,
                             state: dict, main_sha: str, *, repair_handoff: dict | None = None) -> dict:
    # The previous task is already checkpointed (or complete/clean). Persist
    # the intended assignment BEFORE changing Git, so an interrupted restore
    # cannot subsequently checkpoint the target bytes under the previous task.
    return _server_core._reset_formal_assignment(
        _hooks, tree, author, task_id, revision, state, main_sha, repair_handoff=repair_handoff,
    )


def _finish_repair_handoff(state: dict, author: str, handoff: dict) -> None:
    """Release only the checkpointed related claim, after successful reset."""
    return _server_core._finish_repair_handoff(bump_state, state, author, handoff)


def prepare_formal_worktree(
    author: str,
    previous_task: str = "",
    next_task: str = "",
    *,
    expected_revision: int | None = None,
    repair_id: str = "",
    repair_input_sha256: str = "",
) -> dict:
    """Prepare a stopped worker for another task without erasing unresolved work.

    Completed work may be refreshed; yielded/prerequisite work is checkpointed
    before reassignment, including ignored private files. This is
    controller-only, not an agent tool. The state lock
    serializes the final guard with new claims; the author lock protects both
    candidate submission APIs and their immutable commit ancestry.
    """
    return _server_core.prepare_formal_worktree(
        _hooks, bump_state, author, previous_task, next_task, expected_revision=expected_revision,
        repair_id=repair_id, repair_input_sha256=repair_input_sha256,
    )


def sync_from_main(author: str, reason: str = "") -> dict:
    """Merge accepted main without discarding edits, candidate commits, or claims."""
    return _server_core.sync_from_main(_hooks, bump_state, author, reason)


def refine_chunks(author: str, expected_revision: int,
                  changes: bump_state.ChunkRefinement) -> dict:
    """Revise informal nodes with an atomic state-revision check and explicit split/merge lineage.

    Upserts are complete informal node rows. Replacements name old_ids, new_ids,
    and a reason. Source obligations and machine-owned status cannot be edited.
    """
    return _server_core.project_refine_chunks(_hooks, bump_state, author, expected_revision, changes)


def report_source_issue(
    author: str, anchor_ids: list[str], description: str,
    task_ids: list[str] | None = None,
) -> dict:
    """Report an exact source gap for investigation, without editing supplied bytes.

    Cite frozen anchor IDs, or original source-reference IDs before chunking has
    registered anchors; in that case put the precise location in description.
    """
    return _server_core.report_source_issue(_hooks, bump_state, author, anchor_ids, description, task_ids)


def submit_source_repair(
    author: str, issue_id: str, explanation: str, evidence: str, replacement: str = "",
) -> dict:
    """Propose an evidence-backed local repair; this is not an approval or source rewrite.

    Original files remain immutable. Unity binds the proposal to the source issue
    and requires explicit argument/critic review before accepting the repaired proof.
    """
    return _server_core.submit_source_repair(
        _hooks, bump_state, 'bump', author, issue_id, explanation, evidence, replacement,
    )


def request_rechunk(author: str, reason: str, task_ids: list[str] | None = None) -> dict:
    """Queue a contract repair, naming affected tasks when known.

    This does not acquire the merge lock or interrupt verification in progress.
    Unity applies the request safely, preserving unaffected accepted work.
    """
    return _server_core.request_rechunk(_hooks, bump_state, author, reason, task_ids)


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


COMMON = (
    bump_status, bump_metrics, bump_brief,
    bump_task, bump_requirements, read_finding,
    forum_post, forum_read, artifact_info, artifact_read,
)
COORDINATION = (
    register_strategy, claim_strategy, assist_strategy, unclaim_strategy,
    mark_strategy_incorrect, yield_task, publish_finding, report_obstacle,
    ask_question, answer_question,
)
SOURCE_FEEDBACK = (publish_finding, report_obstacle, ask_question, answer_question,
                   report_source_issue, submit_source_repair)


def validate_chunks() -> dict:
    """Read and validate this attempt's draft DAG; do not accept it or change state."""
    draft_path = os.getenv("UNITY_BUMP_DRAFT_PATH", "")
    if not draft_path:
        raise ValueError("validate_chunks requires an assigned chunking draft path")
    from ..bump import bump_spec, bump_runtime
    bump_paths = bump_spec.bump_paths
    validate_chunking_draft = bump_runtime.validate_chunking_draft
    from ..config import Paths

    paths = bump_paths(Paths.from_unity_dir(_root() / ".unity"))
    return validate_chunking_draft(paths, Path(draft_path))


PROFILE_TOOLS = {
    "chunking": COMMON + SOURCE_FEEDBACK + (validate_chunks,),
    "formalizing": COMMON + COORDINATION + (
        finalize_formalization, emit_formalization_candidate, sync_from_main, request_rechunk,
        report_source_issue, submit_source_repair, refine_chunks,
        reserve_files,
    ),
    "critic": COMMON + SOURCE_FEEDBACK + (request_rechunk, submit_formalization_verdict),
    "retrospective": COMMON,
    "source_repair": COMMON + SOURCE_FEEDBACK + (submit_source_diagnosis,),
    "representation_review": COMMON + (submit_representation_review,),
}


def build_server(profile: str) -> FastMCP:
    """Expose only the independent bump tools required by this phase."""
    if profile not in PROFILES:
        raise ValueError(f"Unknown bump MCP profile: {profile}")
    if _COMPILER_WORKFLOW:
        from . import bump_workflow_server
        return bump_workflow_server.build_server(profile)
    if profile not in PROFILE_TOOLS:
        raise ValueError("compiler Bump profile requires compiler-migration-v2 state")
    server = FastMCP(f"unity-bump-forum-{profile}")
    for tool in PROFILE_TOOLS[profile]:
        server.tool(tool)
    return server


def run(forum_dir: Path, project_root: Path, profile: str) -> None:
    configure(forum_dir, project_root, profile)
    build_server(profile).run()


def main() -> None:
    """Read the command arguments and start the Forum server for the selected profile."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forum-dir", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--profile", choices=sorted(PROFILES), required=True)
    args = parser.parse_args()
    run(args.forum_dir, args.project_root, args.profile)


if __name__ == "__main__":
    main()
