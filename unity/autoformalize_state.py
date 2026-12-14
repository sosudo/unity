"""Store Autoformalize tasks, proposed changes and review decisions. Use a lock for each
transaction.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
from copy import deepcopy
from pathlib import Path
from types import MethodType as _MethodType
from typing import Iterator, TypedDict

from .autoformalize_spec import RepresentationRepairRequest, SemanticReview
from .autoformalize_spec import (
    digest, informal_interpretation_hash, normalize_informal_nodes, normalize_outputs,
    normalize_requirements, normalize_spec, task_spec_hash,
)
from .core import state as _state_core
from .core.state import (
    _adopt_repairs, _attempted, _clear_manifest_repairs, _dependent_closure, _event, _id,
    _invalidate_review, _key, _live_repair_ids, _reference_list, _report_digest, _source_obligations,
    _strategy_keys, _task_dependencies, _task_strategies, _text, _validate_new_repair_steps,
    _validate_semantic_review, _yield_record, all_formal_tasks_complete, assignment_view, author_key,
    chunking_attempt_count, events_after, failure_state_context, formal_source, has_yielded,
    open_source_issues, participates, pending_replan, source_issues_blocking_task, strategy_is_current,
)


def _source_diagnosis_current_import():
    """Load the function that checks the source diagnosis."""
    from .autoformalize_representation import source_diagnosis_current
    return source_diagnosis_current


def _queue_representation_review_import():
    """Load the function that requests a representation review."""
    from .autoformalize_representation import queue_representation_review
    return queue_representation_review


def _current_representation_review_import():
    """Get the function that reads the current representation review."""
    from .autoformalize_representation import current_representation_review
    return current_representation_review


def _policy_hash_import():
    """Get the function that calculates the verification policy hash."""
    from .autoformalize_contract import policy_hash
    return policy_hash


_hooks = sys.modules[__name__]


SCHEMA_VERSION = 7
PHASES = {"chunking", "formalizing", "critic", "complete"}
STRATEGY_PHASES = {"formalizing"}
STRATEGY_STATUSES = {"registered", "claimed", "paused", "incorrect", "succeeded", "cancelled"}
FORMAL_STATUSES = {"waiting", "active", "review", "approval_pending", "accepted"}
_ACTIVE_STRATEGIES = {"registered", "claimed", "paused"}
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_ARTIFACT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def state_path(forum_dir: Path) -> Path:
    return Path(forum_dir) / "autoformalize-state.json"


def _default_state() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "run_id": "",
        "pipeline": "autoformalize",
        "phase": "chunking",
        "input_source": None,
        "problem_sha256": "",
        "solution": {
            "revision": 1,
            "status": "not_required",
            "current_candidate": None,
            "accepted_candidate": None,
            "previous_candidate": None,
            "reopen_reason": "",
        },
        "formalization": {
            "revision": 0,
            "status": "waiting",
            "solution_candidate": None,
            "solution_sha256": "",
            "main_sha": "",
            "contract": None,
            "requirements": [],
            "review_snapshot": None,
            "pending_verdict_id": None,
            "last_round": None,
        },
        "strategies": {},
        "findings": {},
        "obstacles": {},
        "questions": {},
        "solution_candidates": {},
        "formal_tasks": {},
        "task_yields": {},
        "worker_tasks": {},
        "worktree_checkpoints": {},
        "manifest_repairs": {},
        "retired_tasks": {},
        "refinements": [],
        "formal_candidates": {},
        "representation_reviews": {},
        "file_reservations": {},
        "source_issues": {},
        "source_repairs": {},
        "replan_requests": {},
        "replan": None,
        "chunking_attempts": [],
        "critic_verdicts": [],
        "review_snapshots": {},
        "events": [],
    }


_read_unlocked = _MethodType(_state_core._read_unlocked, _hooks)


def load_state(forum_dir: Path) -> dict:
    return _read_unlocked(Path(forum_dir))


def _write_unlocked(forum_dir: Path, state: dict) -> None:
    return _state_core._write_unlocked(_hooks, 'autoformalize', forum_dir, state)


def transaction(forum_dir: Path) -> Iterator[dict]:
    return _state_core.transaction(_hooks, 'autoformalize', forum_dir)


def source_refs(state: dict) -> set[str]:
    """The exact supplied documents a formalization must cover."""
    return {item["ref_id"] for item in formal_source(state).get("source_refs", [])}


def source_reference_ids(state: dict) -> set[str]:
    """Named accessor for source-reference identifiers used by worker routing."""
    return source_refs(state)


candidate_is_current = _MethodType(_state_core.candidate_is_current, _hooks)


_FAILURE_OBSERVATION_FIELDS = (
    "main_sha", "contract_sha256", "environment_sha256", "source_sha256", "policy_sha256",
)


def candidate_failure_key(candidate: dict, observation: dict | None) -> str | None:
    """Identify checked bytes and policy, never a submission/receipt or timestamp.

    The controller observes source/environment under the merge lock. Agents do
    not provide this observation through MCP. Missing context disables reuse.
    """
    return _state_core.candidate_failure_key(_hooks, candidate, observation)


matching_failed_candidate = _MethodType(_state_core.matching_failed_candidate, _hooks)


def _known_anchors(state: dict) -> set[str]:
    return source_refs(state) | {item["id"] for item in
        (state["formalization"].get("spec") or {}).get("anchors", [])}


def report_source_issue(forum_dir: Path, author: str, anchor_ids: list[str],
                        description: str, task_ids: list[str] | None = None) -> dict:
    anchors = _reference_list(anchor_ids, "anchor_ids")
    description = _text(description, "description")
    with transaction(forum_dir) as state:
        if state["phase"] not in {"chunking", "formalizing", "critic"}:
            raise ValueError("source issues require an active autoformalization")
        if set(anchors) - _known_anchors(state):
            raise ValueError("unknown source anchors; before freezing use supplied source reference IDs")
        targets = list(dict.fromkeys(task_ids or []))
        if set(targets) - state["formal_tasks"].keys():
            raise ValueError("source issue has unknown formal tasks")
        for issue in state["source_issues"].values():
            if (set(issue["anchor_ids"]) == set(anchors)
                    and issue["description"].casefold() == description.casefold()):
                return deepcopy(issue)
        source = formal_source(state)
        identifier = _id("source-issue")
        issue = {"issue_id": identifier, "author": _text(author, "author", 100),
                 "anchor_ids": anchors, "task_ids": targets, "description": description,
                 "source_candidate": source["candidate_id"], "source_sha256": source["sha256"],
                 "status": "open", "owner": None, "attempts": [], "repair_ids": [],
                 "created_at": time.time()}
        state["source_issues"][identifier] = issue
        _invalidate_review(state)
        _event(state, "source_issue_reported", issue_id=identifier, author=author, task_ids=targets)
    return deepcopy(issue)


def ready_source_issues(state: dict) -> list[dict]:
    from .autoformalize_representation import source_diagnosis_current
    return _state_core.ready_source_issues(source_diagnosis_current, state)


claim_source_issue = _MethodType(_state_core.claim_source_issue, _hooks)
finish_source_repair_attempt = _MethodType(_state_core.finish_source_repair_attempt, _hooks)
mark_source_issue_unresolved = _MethodType(_state_core.mark_source_issue_unresolved, _hooks)


recover_source_repairs = _MethodType(_state_core.recover_source_repairs, _hooks)


submit_source_repair = _MethodType(_state_core.submit_source_repair, _hooks)
repair_digest = _MethodType(_state_core.repair_digest, _hooks)


def initialize_source(forum_dir: Path, problem_sha256: str, main_sha: str,
                      source: dict, *, reset: bool = False) -> dict:
    """Bind supplied documents and start at chunking, without an English review gate."""
    if not _ARTIFACT_SHA_RE.fullmatch(problem_sha256):
        raise ValueError("problem_sha256 must be a full SHA-256")
    if not _FULL_SHA_RE.fullmatch(main_sha):
        raise ValueError("formalization requires a full main commit")
    if (not isinstance(source, dict) or source.get("kind") != "supplied_sources"
            or not _ARTIFACT_SHA_RE.fullmatch(str(source.get("sha256") or ""))
            or source.get("candidate_id") != "source-" + source["sha256"]):
        raise ValueError("autoformalize requires an immutable supplied-source identity")
    refs = source.get("source_refs")
    if (not isinstance(refs, list) or not refs
            or any(not isinstance(item, dict)
                   or not isinstance(item.get("ref_id"), str) or not item["ref_id"].strip()
                   or not isinstance(item.get("path"), str) or not item["path"].strip()
                   or not _ARTIFACT_SHA_RE.fullmatch(str(item.get("sha256") or ""))
                   for item in refs)
            or len({item["ref_id"] for item in refs}) != len(refs)):
        raise ValueError("supplied source requires unique, byte-bound source references")

    def identity(record: dict) -> dict:
        return {"kind": record.get("kind"), "candidate_id": record.get("candidate_id"),
                "sha256": record.get("sha256"),
                "source_refs": sorted(
                    ({key: item.get(key) for key in ("ref_id", "path", "sha256")}
                     for item in record.get("source_refs", [])), key=lambda item: item["ref_id"],
                )}

    with transaction(forum_dir) as state:
        if reset or not state.get("run_id"):
            state.clear()
            state.update(_default_state())
            state.update(pipeline="autoformalize", run_id=_id("autoformalize"),
                         phase="chunking", problem_sha256=problem_sha256,
                         input_source=deepcopy(source))
            state["solution"]["status"] = "not_required"
            state["formalization"]["main_sha"] = main_sha
            _event(state, "supplied_source_bound", source_id=source["candidate_id"],
                   sha256=source["sha256"], problem_sha256=problem_sha256, main_sha=main_sha)
        elif state.get("pipeline") != "autoformalize":
            raise ValueError("this state does not belong to autoformalize")
        elif state.get("problem_sha256") != problem_sha256:
            raise ValueError("UNITY.md changed since this autoformalize run began; start a fresh run")
        elif identity(state.get("input_source") or {}) != identity(source):
            raise ValueError("supplied source changed since this autoformalize run began; start a fresh run")
    return load_state(forum_dir)


def set_phase(forum_dir: Path, phase: str, *, reason: str = "") -> dict:
    return _state_core.set_phase(_hooks, 'autoformalize', forum_dir, phase, reason=reason)


register_strategy = _MethodType(_state_core.register_strategy, _hooks)
claim_strategy = _MethodType(_state_core.claim_strategy, _hooks)
assist_strategy = _MethodType(_state_core.assist_strategy, _hooks)
release_strategy = _MethodType(_state_core.release_strategy, _hooks)
release_author_claims = _MethodType(_state_core.release_author_claims, _hooks)
publish_finding = _MethodType(_state_core.publish_finding, _hooks)
report_obstacle = _MethodType(_state_core.report_obstacle, _hooks)
ask_question = _MethodType(_state_core.ask_question, _hooks)
answer_question = _MethodType(_state_core.answer_question, _hooks)


begin_chunking_attempt = _MethodType(_state_core.begin_chunking_attempt, _hooks)


def finish_chunking_attempt(
    forum_dir: Path,
    attempt_id: str,
    *,
    succeeded: bool,
    reason: str = "",
    chunk_count: int = 0,
) -> dict:
    """Record an execution failure; success belongs to atomic plan publication."""
    if succeeded:
        raise ValueError("chunking success is recorded only by plan publication")
    with transaction(forum_dir) as state:
        return _record_chunking_outcome(state, attempt_id, succeeded=False,
                                        reason=reason, chunk_count=chunk_count)


_record_chunking_outcome = _MethodType(_state_core._record_chunking_outcome, _hooks)


record_chunking_feedback = _MethodType(_state_core.record_chunking_feedback, _hooks)


record_chunking_exhausted = _MethodType(_state_core.record_chunking_exhausted, _hooks)


save_chunking_draft = _MethodType(_state_core.save_chunking_draft, _hooks)
_replan_input = _MethodType(_state_core._replan_input, _hooks)


_queue_replan = _MethodType(_state_core._queue_replan, _hooks)


request_rechunk = _MethodType(_state_core.request_rechunk, _hooks)
begin_replan = _MethodType(_state_core.begin_replan, _hooks)


def _contract_digest(contract: dict) -> str:
    return digest({key: value for key, value in contract.items() if key not in {"sha256", "artifact_id"}})


def _invalidate_informal_tasks(state: dict, seeds: set[str], *, reason: str) -> set[str]:
    """Invalidate representations, including actual kernel meaning dependencies."""
    from .autoformalize_contract import invalidate_bindings
    return _state_core._invalidate_informal_tasks(_hooks, invalidate_bindings, state, seeds, reason=reason)


def prepare_informal_plan(state: dict, dag: dict, *, main_sha: str, contract: dict,
                          attempt_id: str | None = None) -> dict:
    """Prepare the new plan without a change to the saved state."""
    return _state_core.prepare_informal_plan(
        _hooks, "autoformalize", state, dag, main_sha=main_sha, contract=contract,
        attempt_id=attempt_id,
    )


initialize_informal_plan = _MethodType(_state_core.initialize_informal_plan, _hooks)


class ChunkReplacement(TypedDict):
    old_ids: list[str]
    new_ids: list[str]
    reason: str


class ChunkRefinement(TypedDict, total=False):
    upserts: list[dict]
    replacements: list[ChunkReplacement]
    reopen_representations: list[dict]
    prerequisite_resolutions: list[dict]


def refine_chunks(forum_dir: Path, author: str, expected_revision: int, changes: ChunkRefinement) -> dict:
    """Atomic graph edits, never model-written proof/faithfulness statuses."""
    return _state_core.refine_chunks(_hooks, forum_dir, author, expected_revision, changes)


initialize_formal_tasks = _MethodType(_state_core.initialize_formal_tasks, _hooks)


def _validate_requirements(requirements, tasks: dict, source_refs: set[str]) -> list[dict]:
    return normalize_requirements(requirements, tasks, source_refs)


def submission_blockers(state: dict, task_id: str, stage: str = "complete", *,
                        outputs: list[dict] | None = None) -> list[dict]:
    """Prospective submission constraints, not general proof-search readiness.

    Inline obligations belonging to the candidate itself are satisfied only
    provisionally here; the subsequent kernel check still has to verify it.
    Whole-project accounting gates only the candidate that would finish it.
    """
    from .autoformalize_contract import output_manifest_blockers, prerequisite_blockers
    return _state_core.submission_blockers(
        output_manifest_blockers, prerequisite_blockers, state, task_id, stage, outputs=outputs,
    )


def _manifest_repair_context(state: dict, task_id: str) -> dict:
    """Bind coordination to supplied-source provenance, not an informal approval.

    Compatibility field names match the formal contract; formal_source always
    reads input_source here. This is not an observation of compiled proof bytes.
    """
    return _state_core._manifest_repair_context(_hooks, state, task_id)


current_manifest_repairs = _MethodType(_state_core.current_manifest_repairs, _hooks)


_record_manifest_repair = _MethodType(_state_core._record_manifest_repair, _hooks)


_record_encoding_repair = _MethodType(_state_core._record_encoding_repair, _hooks)
_reconcile_rejected_representation = _MethodType(_state_core._reconcile_rejected_representation, _hooks)


def reconcile_rejected_representations(forum_dir: Path) -> dict:
    """Controller-only recovery of persisted rejection; no proof or review rerun."""
    from .autoformalize_representation import current_representation_review
    return _state_core.reconcile_rejected_representations(_hooks, current_representation_review, forum_dir)


begin_manifest_repair_attempt = _MethodType(_state_core.begin_manifest_repair_attempt, _hooks)
finish_manifest_repair_attempt = _MethodType(_state_core.finish_manifest_repair_attempt, _hooks)
mark_manifest_repair_exhausted = _MethodType(_state_core.mark_manifest_repair_exhausted, _hooks)


preflight_formal_submission = _MethodType(_state_core.preflight_formal_submission, _hooks)


def ready_formal_tasks(state: dict) -> list[dict]:
    tasks = state.get("formal_tasks", {})
    return [task for task in tasks.values() if task_ready(state, task)]


interface_available = _MethodType(_state_core.interface_available, _hooks)
task_ready = _MethodType(_state_core.task_ready, _hooks)


repair_available_to = _MethodType(_state_core.repair_available_to, _hooks)


_rejection_identity = _MethodType(_state_core._rejection_identity, _hooks)


def _attempt_progress(state: dict, author: str, task_id: str) -> str:
    from .autoformalize_spec import reservations
    from .autoformalize_representation import snapshot as representation_snapshot
    return _state_core._attempt_progress(
        _hooks, reservations, representation_snapshot, state, author, task_id,
    )


_failure_progress = _MethodType(_state_core._failure_progress, _hooks)


snapshot_attempt = _MethodType(_state_core.snapshot_attempt, _hooks)
task_available_to = _MethodType(_state_core.task_available_to, _hooks)


_record_yield = _MethodType(_state_core._record_yield, _hooks)


yield_task = _MethodType(_state_core.yield_task, _hooks)
record_worker_yield = _MethodType(_state_core.record_worker_yield, _hooks)
_representation_submission_context = _MethodType(_state_core._representation_submission_context, _hooks)


def submit_formal_candidate(
    forum_dir: Path,
    strategy_id: str,
    author: str,
    task_id: str,
    commit_sha: str,
    base_main_sha: str,
    diff_sha256: str,
    *,
    notes: str = "",
    supersedes: str = "",
    stage: str = "complete",
    outputs: list[dict] | None = None,
    representation_observation: dict | None = None,
    failure_observation: dict | None = None,
    changed_paths: list[str] | None = None,
    deleted_paths: list[str] | None = None,
    obsolete_files: list[dict] | None = None,
    inventory_observation: dict | None = None,
    submission_context: dict | None = None,
) -> dict:
    from . import autoformalize_spec as autoformalize_files
    return _state_core.submit_formal_candidate(
        _hooks, autoformalize_files, 'autoformalize',
        forum_dir, strategy_id, author, task_id, commit_sha, base_main_sha, diff_sha256, notes=notes,
        supersedes=supersedes, stage=stage, outputs=outputs,
        representation_observation=representation_observation, failure_observation=failure_observation,
        changed_paths=changed_paths, deleted_paths=deleted_paths, obsolete_files=obsolete_files,
        inventory_observation=inventory_observation, submission_context=submission_context,
    )


begin_formal_merge = _MethodType(_state_core.begin_formal_merge, _hooks)


def finish_formal_merge(
    forum_dir: Path,
    candidate_id: str,
    *,
    success: bool,
    main_sha: str = "",
    error: str = "",
    build: dict | None = None,
    verification: dict | None = None,
    proposed_contract: dict | None = None,
    failure_kind: str = "",
    failure_main_sha: str = "",
    blockers: list[dict] | None = None,
    failure_context: dict | None = None,
) -> dict:
    """Check the evidence and record the result of a merge."""
    return _state_core.finish_formal_merge(
        _hooks, forum_dir, candidate_id, success=success,
        main_sha=main_sha, error=error, build=build, verification=verification,
        proposed_contract=proposed_contract, failure_kind=failure_kind, failure_main_sha=failure_main_sha,
        blockers=blockers, failure_context=failure_context,
    )


defer_formal_merge = _MethodType(_state_core.defer_formal_merge, _hooks)
record_round_end = _MethodType(_state_core.record_round_end, _hooks)


def _validate_snapshot_binding(state: dict, report: dict, *, require_passed: bool) -> None:
    from .autoformalize_contract import policy_hash
    from .autoformalize_representation import snapshot as representation_snapshot
    return _state_core._validate_snapshot_binding(
        _hooks, policy_hash, representation_snapshot, state, report, require_passed=require_passed,
    )


def record_review_snapshot(forum_dir: Path, report: dict) -> dict:
    """Record controller checks; this internal API is not exposed to workers via MCP."""
    return _state_core.source_record_review_snapshot(_hooks, forum_dir, report)


reopen_after_machine_failure = _MethodType(_state_core.reopen_after_machine_failure, _hooks)


_current_snapshot = _MethodType(_state_core._current_snapshot, _hooks)
begin_critic = _MethodType(_state_core.begin_critic, _hooks)
submit_critic_verdict = _MethodType(_state_core.submit_critic_verdict, _hooks)


def critic_feedback_for_task(state: dict, task_id: str) -> dict:
    """Return historical repair guidance, never a live failure or acceptance gate.

    A mechanical merge/refinement clears task faithfulness pointers, not the
    critic's advice. Recover it from immutable verdict/snapshot pairs instead.
    Source identity and the plan epoch prevent feedback leaking across rechunks;
    ordinary proof, manifest and graph refinements remain in the same epoch.
    """
    return _state_core.critic_feedback_for_task(_hooks, state, task_id)


complete_critic_review = _MethodType(_state_core.complete_critic_review, _hooks)
