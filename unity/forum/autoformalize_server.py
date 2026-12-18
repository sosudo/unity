"""Independent, phase-scoped Forum MCP interface for ``unity autoformalize``.

Supplied-source, strategy, candidate and review state lives in this pipeline's
own forum directory. Neither solve nor prove imports this interface.
"""

from __future__ import annotations

import argparse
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

from .. import artifacts, worktree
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


def configure(forum_dir: Path, project_root: Path, profile: str = "chunking") -> None:
    global FORUM_DIR, PROJECT_ROOT, PROFILE
    if profile not in PROFILES:
        raise ValueError(f"unknown autoformalize Forum profile '{profile}'")
    FORUM_DIR = Path(forum_dir)
    PROJECT_ROOT = Path(project_root).resolve()
    PROFILE = profile
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    discussion.FORUM_DIR = FORUM_DIR
    discussion.PROJECT_ROOT = PROJECT_ROOT
    discussion.ICRL_ENABLED = False


def _root() -> Path:
    return _server_core._formal_root(_hooks, 'autoformalize')


def _artifacts_dir() -> Path:
    return _root() / ".unity" / "artifacts"


def _author(author: str) -> str:
    return _server_core._author(author)


def _thread_id(thread_id: str) -> str:
    key = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(thread_id or "global")).strip("-")
    return "autoformalize-" + (key or "global")


def _ensure_thread(thread_id: str) -> str:
    return _server_core._ensure_thread(_hooks, 'Autoformalize', thread_id)


def _mirror(author: str, title: str, body: str, target: str = "") -> None:
    tid = _ensure_thread(target or "global")
    discussion.forum_post(tid, author, f"{title}\n\n{body}"[:8000])


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return _server_core._git(cwd, *args, check=check)


def _finalization_lock(author: str):
    return _server_core._finalization_lock(_hooks, 'autoformalize', author)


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
    from ..autoformalize import (
        autoformalize_workspace as autoformalize_cache, autoformalize_spec as autoformalize_files,
    )
    return _server_core._submit_formal_commit(
        _hooks, autoformalize_cache, autoformalize_files, autoformalize_contract, autoformalize_state,
        strategy_id, author, task_id, commit_sha, notes=notes, supersedes=supersedes, stage=stage,
        outputs=outputs, obsolete_files=obsolete_files, submission_context=submission_context,
    )


def autoformalize_status() -> dict:
    """Return exact authoritative state for the current autoformalize run."""
    return autoformalize_state.load_state(FORUM_DIR)


def read_metrics(forum_dir: Path, project_root: Path) -> dict:
    """Read telemetry; repair latency ends at diagnostic clearance, not acceptance."""
    return _server_core.read_metrics(autoformalize_state, 'autoformalize', forum_dir, project_root)


def autoformalize_metrics() -> dict:
    """Return compact run-scoped timing, worker, token, and cost telemetry."""
    return read_metrics(FORUM_DIR, _root())


def _task_focus(state: dict, author: str, task_id: str = "") -> tuple[set[str], set[str]]:
    """Keep direct assignments distinct from their supporting prerequisites."""
    return _server_core._task_focus(_hooks, autoformalize_state, 'AUTOFORMALIZE', state, author, task_id)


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
    return _server_core._verified_dependency_outputs(autoformalize_state, state, task_ids)


def _spec(state: dict) -> dict:
    formal = state.get("formalization", {})
    return formal.get("spec") or (formal.get("contract") or {}).get("spec") or {}


def _detail(payload: dict, source: str) -> str:
    return _server_core._detail(_hooks, 'autoformalize', payload, source)


def _requirement_spec(state: dict, requirements: list[dict]) -> dict:
    """Resolve only the immutable citations/prerequisites needed by these rows."""
    return _server_core._requirement_spec(_hooks, state, requirements)


def verification_blockers(state: dict, task_id: str = "") -> list[dict]:
    """Last checked candidate failures, never future global completion conditions."""
    return _server_core.verification_blockers(autoformalize_state, state, task_id)


def global_completion_requirements(state: dict) -> list[dict]:
    return _server_core.global_completion_requirements(autoformalize_contract, state)


def task_readiness(state: dict, task_id: str) -> dict:
    """Expose the actual graph without interpreting free-text obstacle reports."""
    return _server_core.task_readiness(autoformalize_state, state, task_id)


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
    return _server_core.formal_artifact_read(_hooks, 'autoformalize', artifact_id, offset, limit)


def read_finding(finding_id: str) -> str:
    """Read an exact finding and its immutable code references, including superseded work."""
    return _server_core.read_finding(_hooks, autoformalize_state, finding_id)


def register_strategy(
    author: str,
    description: str,
    target: str = "",
    strategy_family: str = "",
    central_claim: str = "",
) -> dict:
    """Register one distinct strategy for the current formalization target."""
    return _server_core.register_strategy(
        _hooks, autoformalize_state, author, description, target, strategy_family, central_claim,
    )


def claim_strategy(strategy_id: str, author: str) -> dict:
    """Atomically reserve a registered strategy."""
    return autoformalize_state.claim_strategy(FORUM_DIR, strategy_id, _author(author))


def reserve_files(author: str, task_id: str, paths: list[str],
                  share_with: list[str] | None = None) -> dict:
    """Reserve task files; only the owning task can explicitly grant other tasks sharing."""
    from ..autoformalize import autoformalize_spec as autoformalize_files
    return _server_core.reserve_files(_hooks, autoformalize_files, author, task_id, paths, share_with)


def assist_strategy(strategy_id: str, author: str, contribution: str = "") -> dict:
    """Join a claimed strategy with a distinct supporting contribution."""
    return autoformalize_state.assist_strategy(FORUM_DIR, strategy_id, _author(author), contribution)


def unclaim_strategy(strategy_id: str, author: str, reason: str = "") -> dict:
    """Release an owned strategy that may remain viable."""
    return _server_core.unclaim_strategy(_hooks, autoformalize_state, strategy_id, author, reason)


def yield_task(author: str, task_id: str, reason: str,
               waiting_for: list[str] | None = None) -> dict:
    """End this agent's attempt, preserving work and other agents' approaches."""
    return _server_core.yield_task(_hooks, autoformalize_state, author, task_id, reason, waiting_for)


def mark_strategy_incorrect(strategy_id: str, author: str, reason: str) -> dict:
    """Close an owned strategy after establishing why it cannot work."""
    return _server_core.mark_strategy_incorrect(_hooks, autoformalize_state, strategy_id, author, reason)


MAX_FINDING_FILES = 8
MAX_FINDING_FILE_BYTES = 256 * 1024
MAX_FINDING_TOTAL_BYTES = 1024 * 1024


def _read_finding_file(tree_fd: int, relative: Path) -> bytes:
    """Read a stable bounded source file, without following any path-component symlink."""
    return _server_core._read_finding_file(_hooks, tree_fd, relative)


def _snapshot_finding_files(author: str, files: list[str], target: str) -> tuple[list[dict], dict]:
    """Save explicitly shared source; never create/commit/reset an agent's worktree."""
    return _server_core._snapshot_finding_files(
        _hooks, autoformalize_state, 'autoformalize', author, files, target,
    )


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
        _hooks, autoformalize_state, 'autoformalize', author, kind, title, content, confidence, target,
        strategy_id, evidence, supersedes, declarations, files,
    )


def report_obstacle(
    author: str,
    goal_state: str,
    target: str = "",
    tried: str = "",
    hypothesis: str = "",
) -> dict:
    """Report a concrete blocker visible to every autoformalize worker."""
    author = _author(author)
    result = autoformalize_state.report_obstacle(
        FORUM_DIR, author, goal_state, target=target, tried=tried, hypothesis=hypothesis,
    )
    _mirror(author, f"OBSTACLE {result['obstacle_id']}", goal_state, target)
    return result


def ask_question(author: str, body: str, to: str = "", target: str = "") -> dict:
    """Ask a targeted or global autoformalize question."""
    return autoformalize_state.ask_question(FORUM_DIR, _author(author), body, to=to, target=target)


def answer_question(question_id: str, author: str, body: str) -> dict:
    """Answer an open autoformalize question."""
    return autoformalize_state.answer_question(FORUM_DIR, question_id, _author(author), body)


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

    This is deliberately not a build assertion.  The autoformalize controller applies
    the exact resulting commit to main and performs the sole authoritative full
    build and declaration review there.
    """
    return _server_core.finalize_formalization(
        _hooks, autoformalize_state, 'autoformalize', strategy_id, author, task_id, changed_paths, notes,
        supersedes, stage, outputs, obsolete_files,
    )


def _current_formal_candidate(state: dict, candidate: dict) -> bool:
    return autoformalize_state.candidate_is_current(state, candidate)


def has_pending_formal_candidate(state: dict, author: str = "") -> bool:
    """Whether current-revision candidate bytes must remain on an author's branch."""
    return _server_core.has_pending_formal_candidate(_hooks, autoformalize_state, state, author)


def unresolved_formal_tasks(state: dict, author: str) -> list[str]:
    """Current claimed/assisted work and queued candidate targets for an author."""
    return _server_core.unresolved_formal_tasks(_hooks, autoformalize_state, state, author)


def _sync_blocked(reason: str, error: str) -> dict:
    return {"ok": False, "blocked": True, "reason": reason, "error": error}


def _accepted_formal_main(state: dict) -> str:
    return _server_core._accepted_formal_main(_hooks, state)


def ready_statement_prerequisites(state: dict, task_id: str) -> list[dict]:
    """Ready missing interfaces upstream of a blocked informal assignment only."""
    return _server_core.ready_statement_prerequisites(autoformalize_state, state, task_id)


def _declared_prerequisite(state: dict, task_id: str, prerequisite_id: str) -> bool:
    """An exact repair may revisit an existing statement or proof prerequisite."""
    return _server_core._declared_prerequisite(state, task_id, prerequisite_id)


def _checkpoint_manifest_path(author: str, task_id: str, run_id: str) -> Path:
    key = autoformalize_state.digest([run_id, autoformalize_state.author_key(author), task_id])
    return FORUM_DIR / "worktree-checkpoints" / f"{key}.json"


def _worktree_assignment_path(author: str, state: dict) -> Path:
    key = autoformalize_state.digest([state.get("run_id", ""), autoformalize_state.author_key(author)])
    return FORUM_DIR / "worktree-checkpoints" / f"{key}.assignment.json"


def _record_worktree_assignment(author: str, task_id: str, revision: int | None,
                               state: dict, *, pending: bool = False,
                               repair_handoff: dict | None = None) -> dict:
    return _server_core._record_worktree_assignment(
        _hooks, autoformalize_state, author, task_id, revision, state, pending=pending,
        repair_handoff=repair_handoff,
    )


def _saved_task_checkpoint(author: str, task_id: str, state: dict) -> dict | None:
    return _server_core._saved_task_checkpoint(_hooks, autoformalize_state, author, task_id, state)


def _checkpoint_task_worktree(tree: Path, author: str, task_id: str, task_revision: int | None) -> dict:
    """Checkpoint a stopped, locked tree before reassignment; never accept it.

    The immutable ref/artifacts and small recovery manifest precede any reset.
    Ignored private files are not added to Git or mixed into future candidates.
    """
    return _server_core._checkpoint_task_worktree(
        _hooks, autoformalize_state, 'autoformalize', tree, author, task_id, task_revision,
    )


def _restore_private_files(tree: Path, artifact_id: str) -> list[str]:
    """Restore only private paths; never follow a parent symlink out of the tree."""
    return _server_core._restore_private_files(_hooks, tree, artifact_id)


def _restore_task_checkpoint_if_current(
    tree: Path, author: str, task_id: str, task_revision: int | None, state: dict, main_sha: str,
) -> dict:
    return _server_core._restore_task_checkpoint_if_current(
        _hooks, autoformalize_state, tree, author, task_id, task_revision, state, main_sha,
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
    return _server_core._finish_repair_handoff(autoformalize_state, state, author, handoff)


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
        _hooks, autoformalize_state, author, previous_task, next_task, expected_revision=expected_revision,
        repair_id=repair_id, repair_input_sha256=repair_input_sha256,
    )


def sync_from_main(author: str, reason: str = "") -> dict:
    """Merge accepted main without discarding edits, candidate commits, or claims."""
    return _server_core.sync_from_main(_hooks, autoformalize_state, author, reason)


def refine_chunks(author: str, expected_revision: int,
                  changes: autoformalize_state.ChunkRefinement) -> dict:
    """Revise informal nodes with an atomic state-revision check and explicit split/merge lineage.

    Upserts are complete informal node rows. Replacements name old_ids, new_ids,
    and a reason. Source obligations and machine-owned status cannot be edited.
    """
    return _server_core.source_refine_chunks(
        _hooks, autoformalize_state, author, expected_revision, changes,
    )


def report_source_issue(
    author: str, anchor_ids: list[str], description: str,
    task_ids: list[str] | None = None,
) -> dict:
    """Report an exact source gap for investigation, without editing supplied bytes.

    Cite frozen anchor IDs, or original source-reference IDs before chunking has
    registered anchors; in that case put the precise location in description.
    """
    return _server_core.report_source_issue(
        _hooks, autoformalize_state, author, anchor_ids, description, task_ids,
    )


def submit_source_repair(
    author: str, issue_id: str, explanation: str, evidence: str, replacement: str = "",
) -> dict:
    """Propose an evidence-backed local repair; this is not an approval or source rewrite.

    Original files remain immutable. Unity binds the proposal to the source issue
    and requires explicit argument/critic review before accepting the repaired proof.
    """
    return _server_core.submit_source_repair(
        _hooks, autoformalize_state, 'autoformalize', author, issue_id, explanation, evidence, replacement,
    )


def request_rechunk(author: str, reason: str, task_ids: list[str] | None = None) -> dict:
    """Queue a contract repair, naming affected tasks when known.

    This does not acquire the merge lock or interrupt verification in progress.
    Unity applies the request safely, preserving unaffected accepted work.
    """
    return _server_core.request_rechunk(_hooks, autoformalize_state, author, reason, task_ids)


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


COMMON = (
    autoformalize_status, autoformalize_metrics, autoformalize_brief,
    autoformalize_task, autoformalize_requirements, read_finding,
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
    draft_path = os.getenv("UNITY_AUTOFORMALIZE_DRAFT_PATH", "")
    if not draft_path:
        raise ValueError("validate_chunks requires an assigned chunking draft path")
    from ..autoformalize import autoformalize_spec, autoformalize_runtime
    autoformalize_paths = autoformalize_spec.autoformalize_paths
    validate_chunking_draft = autoformalize_runtime.validate_chunking_draft
    from ..config import Paths

    paths = autoformalize_paths(Paths.from_unity_dir(_root() / ".unity"))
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
    """Expose only the independent autoformalize tools required by this phase."""
    if profile not in PROFILES:
        raise ValueError(f"Unknown autoformalize MCP profile: {profile}")
    server = FastMCP(f"unity-autoformalize-forum-{profile}")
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
