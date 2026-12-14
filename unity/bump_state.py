"""Store Bump tasks, proposed changes and review decisions. Use a lock for each transaction."""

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

from .bump_spec import RepresentationRepairRequest, SemanticReview
from .bump_spec import (
    digest, informal_interpretation_hash, normalize_informal_nodes, normalize_outputs,
    normalize_requirements, normalize_spec, task_spec_hash,
)
from .core import state as _state_core
from .core.state import (
    _adopt_repairs, _attempted, _clear_manifest_repairs, _dependent_closure, _event, _id,
    _invalidate_review, _key, _live_repair_ids, _reference_list, _report_digest, _source_obligations,
    _strategy_keys, _task_dependencies, _task_strategies, _text, _validate_new_repair_steps, _yield_record,
    assignment_view, author_key, chunking_attempt_count, events_after, failure_state_context,
    formal_source, has_yielded, open_source_issues, participates, pending_replan,
    source_issues_blocking_task, strategy_is_current,
)


def _source_diagnosis_current_import():
    """Load the function that checks the source diagnosis."""
    from .bump_representation import source_diagnosis_current
    return source_diagnosis_current


def _current_representation_review_import():
    """Get the function that reads the current representation review."""
    from .bump_representation import current_representation_review
    return current_representation_review


def _adopted_output_records_import():
    """Get the function that lists adopted outputs."""
    from .bump_contract import adopted_output_records
    return adopted_output_records


def _policy_hash_import():
    """Get the function that calculates the verification policy hash."""
    from .bump_contract import policy_hash
    return policy_hash


def _queue_representation_review_import():
    """Get the function that requests a representation review."""
    from .bump_representation import queue_representation_review
    return queue_representation_review


def _require_merge_identities(state: dict) -> None:
    """Check the task identities before the merge."""
    from .bump_migration import require_task_identities
    require_task_identities(state)


def _provisional_merge(current_contract: dict, verification: dict, candidate: dict) -> bool:
    """Check that a provisional repair still requires native verification."""
    from .bump_migration import is_migration
    provisional = is_migration(current_contract) and verification.get("mode") == "diagnostic_repair"
    if provisional and (verification.get("native_pending") is not True
                        or candidate.get("stage", "complete") != "complete"):
        raise ValueError("declaration repair must explicitly retain pending native verification")
    return provisional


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
    return Path(forum_dir) / "bump-state.json"


def _default_state() -> dict:
    return _state_core._default_state(_hooks, 'bump')


_read_unlocked = _MethodType(_state_core._read_unlocked, _hooks)


def load_state(forum_dir: Path) -> dict:
    return _read_unlocked(Path(forum_dir))


def _write_unlocked(forum_dir: Path, state: dict) -> None:
    return _state_core._write_unlocked(_hooks, 'bump', forum_dir, state)


def transaction(forum_dir: Path) -> Iterator[dict]:
    return _state_core.transaction(_hooks, 'bump', forum_dir)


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


report_source_issue = _MethodType(_state_core.report_source_issue, _hooks)


def ready_source_issues(state: dict) -> list[dict]:
    from .bump_representation import source_diagnosis_current
    return _state_core.ready_source_issues(source_diagnosis_current, state)


claim_source_issue = _MethodType(_state_core.claim_source_issue, _hooks)
finish_source_repair_attempt = _MethodType(_state_core.finish_source_repair_attempt, _hooks)
mark_source_issue_unresolved = _MethodType(_state_core.mark_source_issue_unresolved, _hooks)


recover_source_repairs = _MethodType(_state_core.recover_source_repairs, _hooks)


submit_source_repair = _MethodType(_state_core.submit_source_repair, _hooks)
repair_digest = _MethodType(_state_core.repair_digest, _hooks)


def initialize_source(forum_dir: Path, problem_sha256: str, main_sha: str,
                      source: dict, *, reset: bool = False, project_baseline: dict | None = None) -> dict:
    """Bind supplied documents and start at chunking, without an English review gate."""
    return _state_core.initialize_source(
        _hooks, 'bump', forum_dir, problem_sha256, main_sha, source, reset=reset,
        project_baseline=project_baseline,
    )


def set_phase(forum_dir: Path, phase: str, *, reason: str = "") -> dict:
    return _state_core.set_phase(_hooks, 'bump', forum_dir, phase, reason=reason)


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
    from .bump_contract import invalidate_bindings
    return _state_core._invalidate_informal_tasks(_hooks, invalidate_bindings, state, seeds, reason=reason)


def _migration_task_hints_and_reservations(state: dict, previous_tasks: dict) -> None:
    """Expose bound original files without promoting repair or trust evidence."""
    from . import bump_spec as bump_files

    by_file = {}
    for key, task in state["formal_tasks"].items():
        migration = task["migration"]
        if key not in previous_tasks:
            task["lean_file"] = migration["path"]
            task["migration_native_status"] = "pending"
        by_file.setdefault(migration["path"], set()).add(key)
    # Several independent declarations may share their original source file.
    # Retain existing ownership, supporting files and all reservation evidence;
    # the existing merge lock continues to serialize their integration.
    effective = bump_files.reservations(state)
    reservations = deepcopy(state.get("file_reservations", {}))
    for path, keys in by_file.items():
        row = deepcopy(effective.get(path, {"owner_task": min(keys), "shared_with": []}))
        row["shared_with"] = sorted((set(row["shared_with"]) | keys) - {row["owner_task"]})
        reservations[path] = row
    state["file_reservations"] = reservations


def _bind_migration_tasks(state: dict, *, previous_tasks: dict,
                          compiler_metadata: dict | None = None) -> None:
    """Bind the private prepared task table before any plan is published."""
    from .bump_migration import bind_task_identities

    formal = state["formalization"]
    identities = bind_task_identities(
        formal["contract"]["project_baseline"], formal["requirements"], state["formal_tasks"],
        previous_tasks=previous_tasks, compiler_metadata=compiler_metadata,
    )
    for key, migration in identities.items():
        state["formal_tasks"][key]["migration"] = migration
    _migration_task_hints_and_reservations(state, previous_tasks)


def _baseline_matches_import():
    """Get the function that checks the original project baseline."""
    from .bump_contract import _baseline_matches
    return _baseline_matches


def _bind_plan_tasks(state: dict, contract: dict, old: dict, compiler_metadata: dict | None) -> None:
    """Keep the original task identities when the migration plan changes."""
    from .bump_migration import is_migration
    if is_migration(contract):
        _bind_migration_tasks(state, previous_tasks=old, compiler_metadata=compiler_metadata)


def prepare_informal_plan(state: dict, dag: dict, *, main_sha: str, contract: dict,
                          attempt_id: str | None = None,
                          compiler_metadata: dict | None = None) -> dict:
    """Prepare the new plan without a change to the saved state."""
    return _state_core.prepare_informal_plan(
        _hooks, "bump", state, dag, main_sha=main_sha, contract=contract,
        attempt_id=attempt_id, compiler_metadata=compiler_metadata,
    )


initialize_informal_plan = _MethodType(_state_core.initialize_informal_plan, _hooks)


def _migration_plan(state: dict, dag: dict, *, main_sha: str, contract: dict,
                    refresh: bool) -> dict:
    """Bind compiler declarations to the inherited task and candidate lifecycle.

    A completed repair task is provisional until the final native review. The
    complete original obligation ledger stays in the contract and requirements.
    """
    from .bump_migration import is_migration
    if not is_migration(contract):
        raise ValueError("compiler plans require a migration contract")
    if refresh and state.get("phase") != "formalizing":
        raise ValueError("compiler refresh requires an active migration")
    rows = dag.get("chunks", [])
    metadata = {}
    plain = deepcopy(dag)
    for row in plain.get("chunks", []):
        key = row.get("id", row.get("task_id"))
        migration = row.pop("migration", None)
        if (not isinstance(migration, dict)
                or migration.get("kind") not in {"declaration", "mutual", "command"}
                or not isinstance(migration.get("original_ids"), list)
                or any(not isinstance(value, str) or not value for value in migration["original_ids"])
                or len(set(migration["original_ids"])) != len(migration["original_ids"])):
            raise ValueError("compiler task requires original declaration identities")
        if migration["kind"] != "command" and not migration["original_ids"]:
            raise ValueError("declaration repair cannot omit its original identities")
        from .bump_spec import normalize_paths
        path = normalize_paths([migration.get("path")])[0]
        if not path.endswith(".lean") or not isinstance(migration.get("module"), str):
            raise ValueError("compiler task requires its original Lean source module")
        metadata[key] = {"migration": migration,
                         **{field: row.pop(field) for field in
                            ("lean_file", "lean_decl", "outputs", "migration_native_status")
                            if field in row}}
    active = dag.get("compiler_tasks", [row.get("id", row.get("task_id")) for row in rows])
    if (not isinstance(active, list) or len(active) != len(set(active))
            or any(key not in metadata for key in active)):
        raise ValueError("compiler task list must name current declaration tasks")
    before = state.get("formal_tasks", {})
    staged = deepcopy(state)
    staged["phase"] = "chunking"
    prepared = prepare_informal_plan(staged, plain, main_sha=main_sha, contract=contract,
                                     compiler_metadata={key: row["migration"] for key, row in metadata.items()})
    active = set(active)
    active.update(key for key, task in before.items() if task.get("migration", {}).get("critic_reopen")
                  and task.get("status") != "complete")
    reopened, resolved = [], []
    for key, task in prepared["formal_tasks"].items():
        info = metadata[key]
        prior = before.get(key, {})
        task["migration_native_status"] = "pending"
        if not prior:
            task["outputs"] = normalize_outputs(info.get("outputs", []))
            task["lean_file"] = info.get("lean_file", info["migration"]["path"])
            task["lean_decl"] = info.get("lean_decl", "")
        if key in active and prior.get("status") == "complete":
            task.update(status="pending", accepted_candidate=None,
                        revision=prior.get("revision", 0) + 1,
                        verification={"status": "pending", "native_pending": True},
                        representation={"status": "missing", "candidate_id": None})
            reopened.append(key)
        elif key not in active and task.get("status") != "complete":
            # A prerequisite repair can remove another declaration's diagnostic.
            # This records repair progress, never a native verification receipt.
            task.update(status="complete", accepted_candidate=None,
                        verification={"status": "provisional", "mode": "diagnostic_clear",
                                      "native_pending": True, "main_sha": main_sha})
            resolved.append(key)
    for row in prepared.get("formal_candidates", {}).values():
        if (row.get("status") in {"submitted", "merging"}
                and (row.get("task_id") in resolved or not candidate_is_current(prepared, row))):
            row.update(status="superseded", supersession_reason="compiler diagnostics refreshed")
    for row in prepared.get("strategies", {}).values():
        if row.get("target") in {*reopened, *resolved} and row.get("status") in _ACTIVE_STRATEGIES:
            row.update(status="cancelled", cancellation_reason="compiler diagnostics refreshed")
    prepared["formalization"]["compiler_tasks"] = sorted(active)
    _event(prepared, "migration_diagnostics_refreshed" if refresh else "migration_plan_initialized",
           task_ids=sorted(prepared["formal_tasks"]), compiler_tasks=sorted(active),
           reopened_tasks=reopened, resolved_tasks=resolved, main_sha=main_sha)
    return prepared


def initialize_migration_plan(forum_dir: Path, dag: dict, *, main_sha: str, contract: dict) -> dict:
    """Publish actual declaration assignments, including a clean empty queue."""
    with transaction(forum_dir) as state:
        if state.get("phase") != "chunking":
            raise ValueError("initial compiler plan requires chunking phase")
        prepared = _migration_plan(state, dag, main_sha=main_sha, contract=contract, refresh=False)
        state.clear()
        state.update(prepared)
    return load_state(forum_dir)


def refresh_migration_plan(forum_dir: Path, dag: dict, *, main_sha: str, contract: dict) -> dict:
    """Refresh declaration diagnostics after a serialized controller integration."""
    with transaction(forum_dir) as state:
        if state.get("formalization", {}).get("main_sha") != main_sha:
            raise ValueError("compiler refresh no longer matches integrated main")
        prepared = _migration_plan(state, dag, main_sha=main_sha, contract=contract, refresh=True)
        state.clear()
        state.update(prepared)
    return load_state(forum_dir)


class ChunkReplacement(TypedDict):
    old_ids: list[str]
    new_ids: list[str]
    reason: str


class ChunkRefinement(TypedDict, total=False):
    upserts: list[dict]
    replacements: list[ChunkReplacement]
    reopen_representations: list[dict]
    prerequisite_resolutions: list[dict]


def _refine_migration_tasks(state: dict, formal: dict, changes: dict, previous_tasks: dict) -> None:
    """Update the migration tasks and their file reservations after a change."""
    from .bump_migration import is_migration, refine
    if is_migration(formal["contract"]):
        refine(state, changes, previous_tasks=previous_tasks)
        _migration_task_hints_and_reservations(state, previous_tasks)


def refine_chunks(forum_dir: Path, author: str, expected_revision: int, changes: ChunkRefinement) -> dict:
    """Check and apply all changes to the informal graph in one transaction."""
    return _state_core._refine_chunks(
        _hooks, forum_dir, author, expected_revision, changes, bump=True,
    )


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
    from .bump_contract import output_manifest_blockers, prerequisite_blockers

    contract = state.get("formalization", {}).get("contract") or {}
    if contract.get("version") != 3:
        return []
    tasks = state.get("formal_tasks", {})
    if task_id not in tasks or stage not in {"representation", "complete"}:
        raise ValueError("submission preflight requires a known task and candidate stage")
    completed = {key for key, task in tasks.items() if task.get("status") == "complete"}
    if stage == "complete":
        completed.add(task_id)
    proposed = outputs if outputs is not None else tasks[task_id].get("outputs", [])
    from .bump_migration import is_migration
    command_only = (is_migration(contract) and tasks[task_id].get("migration", {}).get("kind") == "command"
                    and not proposed and not contract.get("bindings", {}).get(task_id))
    return (([] if command_only else output_manifest_blockers(
                contract, task_ids=set(tasks), task_id=task_id, proposed_outputs=proposed))
            + prerequisite_blockers(contract, completed=completed,
                                    final=bool(tasks) and completed == set(tasks)))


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
    from .bump_representation import current_representation_review
    return _state_core.reconcile_rejected_representations(_hooks, current_representation_review, forum_dir)


begin_manifest_repair_attempt = _MethodType(_state_core.begin_manifest_repair_attempt, _hooks)
finish_manifest_repair_attempt = _MethodType(_state_core.finish_manifest_repair_attempt, _hooks)
mark_manifest_repair_exhausted = _MethodType(_state_core.mark_manifest_repair_exhausted, _hooks)


preflight_formal_submission = _MethodType(_state_core.preflight_formal_submission, _hooks)


def ready_formal_tasks(state: dict) -> list[dict]:
    tasks = state.get("formal_tasks", {})
    return [task for task in tasks.values() if task_ready(state, task)]


interface_available = _MethodType(_state_core.interface_available, _hooks)


def task_ready(state: dict, task: dict | str) -> bool:
    task = state.get("formal_tasks", {}).get(task, {}) if isinstance(task, str) else task
    if (not task or task.get("status") != "pending"
            or source_issues_blocking_task(state, task["task_id"])):
        return False
    if task.get("migration"):
        # Original declarations already have an interface; dependency readiness
        # here means their required repairs have integrated into current main.
        dependencies = (set(task.get("dependencies", []))
                        | set(task.get("statement_dependencies", []))
                        | set(task.get("proof_dependencies", [])))
        return all(state["formal_tasks"].get(key, {}).get("status") == "complete"
                   for key in dependencies)
    if task.get("representation", {}).get("status") == "adopted" and not interface_available(state, task):
        return False
    if "statement_dependencies" in task:
        dependencies = set(task["statement_dependencies"])
        if (task.get("representation", {}).get("status") == "adopted"
                and (state.get("formalization", {}).get("contract") or {}).get("representation_review_policy") == 1):
            dependencies.update(task.get("proof_dependencies", []))
        return all(interface_available(state, dep) for dep in dependencies)
    return all(state["formal_tasks"].get(dep, {}).get("status") == "complete"
               for dep in task.get("dependencies", []))


repair_available_to = _MethodType(_state_core.repair_available_to, _hooks)


_rejection_identity = _MethodType(_state_core._rejection_identity, _hooks)


def _attempt_progress(state: dict, author: str, task_id: str) -> str:
    from .bump_spec import reservations
    from .bump_representation import snapshot as representation_snapshot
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


def _requires_outputs(task: dict) -> bool:
    """Require declaration outputs unless the task repairs a command."""
    return task.get("migration", {}).get("kind") != "command"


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
    """Check and record the candidate for a Bump task."""
    from . import bump_spec as bump_files
    return _state_core.submit_formal_candidate(
        _hooks, bump_files, 'bump',
        forum_dir, strategy_id, author, task_id, commit_sha, base_main_sha, diff_sha256, notes=notes,
        supersedes=supersedes, stage=stage, outputs=outputs,
        representation_observation=representation_observation, failure_observation=failure_observation,
        changed_paths=changed_paths, deleted_paths=deleted_paths, obsolete_files=obsolete_files,
        inventory_observation=inventory_observation, submission_context=submission_context,
    )


def begin_formal_merge(forum_dir: Path, candidate_id: str) -> dict:
    with transaction(forum_dir) as state:
        from .bump_migration import require_task_identities
        require_task_identities(state)
        candidate = state["formal_candidates"].get(candidate_id)
        if not candidate:
            raise ValueError(f"unknown formal candidate '{candidate_id}'")
        if (state["phase"] != "formalizing"
                or not candidate_is_current(state, candidate)):
            return {"candidate": candidate, "conflict": True}
        if candidate.get("status") == "merged":
            return {"candidate": candidate, "idempotent": True}
        if candidate.get("status") != "submitted":
            return {"candidate": candidate, "conflict": True}
        candidate["status"] = "merging"
        _event(state, "formal_candidate_merging", candidate_id=candidate_id,
               task_id=candidate["task_id"])
    return {"candidate": candidate}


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
        _hooks, forum_dir, candidate_id, project=True, bump=True, success=success,
        main_sha=main_sha, error=error, build=build, verification=verification,
        proposed_contract=proposed_contract, failure_kind=failure_kind, failure_main_sha=failure_main_sha,
        blockers=blockers, failure_context=failure_context,
    )


defer_formal_merge = _MethodType(_state_core.defer_formal_merge, _hooks)


def all_formal_tasks_complete(state: dict) -> bool:
    tasks = state.get("formal_tasks", {})
    from .bump_migration import is_migration
    return (bool(tasks) or is_migration(state.get("formalization", {}).get("contract") or {})) and all(
        task.get("status") == "complete" for task in tasks.values())


record_round_end = _MethodType(_state_core.record_round_end, _hooks)


def _migration_snapshot_import():
    """Get the functions that identify a migration and check its final evidence."""
    from .bump_migration import is_migration, validate_native_snapshot
    return is_migration, validate_native_snapshot


def _validate_snapshot_binding(state: dict, report: dict, *, require_passed: bool) -> None:
    """Check the review against the original project and the current declarations."""
    from .bump_contract import policy_hash
    from .bump_representation import snapshot as representation_snapshot
    return _state_core._validate_snapshot(
        _hooks, policy_hash, representation_snapshot, state, report,
        require_passed=require_passed, project=True, bump=True,
    )


def record_review_snapshot(forum_dir: Path, report: dict) -> dict:
    """Record controller checks; this internal API is not exposed to workers via MCP."""
    return _state_core.project_record_review_snapshot(_hooks, forum_dir, report)


reopen_after_machine_failure = _MethodType(_state_core.reopen_after_machine_failure, _hooks)


_current_snapshot = _MethodType(_state_core._current_snapshot, _hooks)
begin_critic = _MethodType(_state_core.begin_critic, _hooks)


def _migration_requirement_outputs(state: dict, requirement: dict) -> set[str] | None:
    """Resolve a review row against original occurrences, not repair-queue size."""
    from .bump_migration import is_migration
    contract = state["formalization"]["contract"]
    if not is_migration(contract):
        return None
    original_index = contract["project_baseline"]["migration"]["original_index"]
    index = original_index["occurrences"]
    ids = [key for key in index if requirement["id"] == "requirement-" + key]
    if not ids:
        from .bump_planner import empty_module_commands
        from .bump_migration import validate_native_snapshot
        commands = empty_module_commands(original_index)
        matches = [key for key in commands if requirement["id"] == "requirement-" + key]
        if len(matches) != 1:
            raise ValueError("migration requirement lacks its exact original occurrence or empty-module command")
        key, command = matches[0], commands[matches[0]]
        # This exception is only for an original module whose native inventory
        # contains zero declarations, not a way to waive declaration coverage.
        if any(row["module"] == command["module"] for row in index.values()):
            raise ValueError("empty-module command requirement contains original declarations")
        source_refs = [row["ref_id"] for row in formal_source(state)["source_refs"]
                       if row.get("path") == ".unity/source/project/" + command["path"]
                       and row.get("sha256") == command["source_sha256"]]
        anchors = [row for row in state["formalization"]["spec"]["anchors"]
                   if row["id"] == "anchor-" + key]
        if (len(source_refs) != 1 or requirement.get("source_components") != source_refs
                or requirement.get("anchor_ids") != ["anchor-" + key]
                or len(anchors) != 1 or anchors[0].get("source_ref") != source_refs[0]):
            raise ValueError("empty-module command requirement changed its sealed source anchor")
        snapshot = state["formalization"]["review_snapshot"]
        review = snapshot.get("migration_review", {})
        if (snapshot.get("passed") is not True or review.get("native_complete") is not True
                or review.get("empty_module_commands") != commands):
            raise ValueError("empty-module command review requires complete native module coverage")
        validate_native_snapshot(state, snapshot)
        return set()
    if len(ids) != 1:
        raise ValueError("migration requirement lacks its exact original occurrence")
    review = state["formalization"]["review_snapshot"].get("migration_review", {})
    declarations = review.get("occurrence_declarations", {})
    expected = {key: row["declaration"] for key, row in contract["migration_correspondences"].items()}
    if declarations != expected:
        raise ValueError("migration snapshot declarations differ from original correspondences")
    return {declarations[key] for key in ids}


def _materialize_migration_reopen(state: dict, requested: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """Give a critic an assignment for any original declaration, including clean ones.

    Only controller-owned original IDs and the existing explicit refinement
    ownership are used. This creates declaration/SCC tasks, never module tasks.
    """
    from .bump_migration import is_migration
    formal, tasks = state["formalization"], state["formal_tasks"]
    contract = formal["contract"]
    if not is_migration(contract):
        return requested, {key: [key] for key in requested}
    from .bump_planner import _components, empty_module_commands
    original_index = contract["project_baseline"]["migration"]["original_index"]
    index = original_index["occurrences"]
    commands = empty_module_commands(original_index)
    groups = {key: group for group in _components(index) for key in group}
    requirements = deepcopy(formal["requirements"])
    original_obligations = _source_obligations(requirements, formal["spec"])
    mapping, created = {}, set()
    for key in requested:
        if key in tasks:
            mapping[key] = [key]
            continue
        if key in commands:
            command = commands[key]
            line_lengths = original_index["modules"][command["module"]]["line_lengths"]
            owned = sorted(task_id for task_id, task in tasks.items()
                           if (task.get("migration", {}).get("command_obligation") == key
                               and task["migration"].get("kind") == "command"
                               and task["migration"].get("original_ids") == []
                               and task["migration"].get("module") == command["module"]
                               and task["migration"].get("path") == command["path"]
                               and type(task["migration"].get("command_line")) is int
                               and 1 <= task["migration"]["command_line"] <= len(line_lengths)))
            if not owned:
                raise ValueError("empty-module command reopen requires an existing bounded command task; "
                                 "explicit source location/refinement is required")
            mapping[key] = owned
            continue
        if key not in index:
            raise ValueError("unknown reopen tasks: " + key)
        owned = sorted(task_id for task_id, task in tasks.items()
                       if key in task.get("migration", {}).get("original_ids", []))
        if owned:
            mapping[key] = owned
            continue
        ids = groups[key]
        task_id = ids[0] if len(ids) == 1 else "decl-" + digest(ids)
        if task_id in state.get("retired_tasks", {}):
            task_id = "critic-" + digest([ids, formal["review_snapshot"]["snapshot_id"]])
        related = [row for row in requirements if row["id"] in {"requirement-" + item for item in ids}]
        if len(related) != len(ids):
            raise ValueError("critic reopen cannot omit original declaration requirements")
        for row in related:
            row["tasks"] = sorted(set(row["tasks"]) | {task_id})
        modules = {index[item]["module"] for item in ids}
        paths = {index[item]["path"] for item in ids}
        if len(modules) != 1 or len(paths) != 1:
            raise ValueError("a mutual declaration group cannot cross source modules")
        path, module = next(iter(paths)), next(iter(modules))
        outputs = []
        for item in ids:
            correspondence = contract["migration_correspondences"][item]
            locations = [name for name, owner in contract["project_baseline"]["layout"]["modules"].items()
                         if owner == correspondence["module"]]
            if len(locations) != 1:
                raise ValueError("critic reopen requires an exact current declaration source")
            output = {"declaration": correspondence["declaration"], "file": locations[0]}
            if output not in outputs:
                outputs.append(output)
        node = {"id": task_id, "task_id": task_id,
                "title": "Review original " + ", ".join(index[item]["display_name"] for item in ids),
                "predicted_kind": index[ids[0]]["kind"] if len(ids) == 1 else "mutual",
                "informal_statement": "Preserve the original declaration meanings and trust in this migration.",
                "informal_proof": None, "statement_dependencies": [], "proof_dependencies": [],
                "source_components": sorted({ref for row in related for ref in row["source_components"]}),
                "anchor_ids": sorted({anchor for row in related for anchor in row["anchor_ids"]}),
                "requirement_ids": sorted(row["id"] for row in related),
                "proposed_formal_statement": None, "proposed_formal_strategy": None}
        task = normalize_informal_nodes({**tasks, task_id: node}, requirements, formal["spec"], formal_source(state))[task_id]
        task.update(description=task["informal_statement"], revision=1, status="pending", accepted_candidate=None,
                    outputs=outputs, lean_file=path, lean_decl=outputs[0]["declaration"] if len(outputs) == 1 else "",
                    representation={"status": "missing", "candidate_id": None},
                    verification={"status": "pending", "native_pending": True},
                    faithfulness={"status": "unreviewed", "verdict_id": None}, migration_native_status="pending",
                    migration={"original_ids": ids, "path": path, "module": module,
                               "kind": "declaration" if len(ids) == 1 else "mutual", "critic_reopen": True,
                               "original_ranges": [index[item].get("range") for item in ids], "diagnostic_ids": []})
        task["interpretation_sha256"] = informal_interpretation_hash(task)
        tasks[task_id] = task
        created.add(task_id)
        owner = state.setdefault("file_reservations", {}).setdefault(path, {"owner_task": task_id, "shared_with": []})
        if owner["owner_task"] != task_id:
            owner["shared_with"] = sorted(set(owner["shared_with"]) | {task_id})
        mapping[key] = [task_id]
    owners = {}
    for key, task in tasks.items():
        for original in task.get("migration", {}).get("original_ids", []):
            owners.setdefault(original, set()).add(key)
    for key, task in tasks.items():
        ids = set(task.get("migration", {}).get("original_ids", []))
        pending = [dependency for item in ids for dependency in index[item].get("dependencies", [])]
        seen, dependencies = set(ids), set(task.get("proof_dependencies", []))
        while pending:
            original = pending.pop()
            if original in seen:
                continue
            seen.add(original)
            relevant = owners.get(original, set()) - {key}
            dependencies.update(relevant if key in created else relevant & created)
            pending.extend(index[original].get("dependencies", []))
        task["proof_dependencies"] = sorted(dependencies)
        task["dependencies"] = sorted(set(task.get("statement_dependencies", [])) | dependencies)
        task["interpretation_sha256"] = informal_interpretation_hash(task)
    if _source_obligations(requirements, formal["spec"]) != original_obligations:
        raise ValueError("critic reopen changed immutable original requirements")
    formal["requirements"] = requirements
    contract.update(requirements=deepcopy(requirements), obligation_ids=sorted(tasks))
    contract["sha256"] = _contract_digest(contract)
    return sorted({item for values in mapping.values() for item in values}), mapping


def submit_critic_verdict(
    forum_dir: Path,
    author: str,
    verdict: str,
    summary: str,
    *,
    review: dict,
    reopen_tasks: list[str] | None = None,
    evidence: str = "",
    representation_repairs: list[dict] | None = None,
) -> dict:
    verdict = verdict.strip().casefold()
    if verdict not in {"approved", "lean_reopen"}:
        raise ValueError("verdict must be approved or lean_reopen")
    review = SemanticReview.model_validate(review).model_dump()
    _validate_new_repair_steps(review)
    if representation_repairs is not None and not isinstance(representation_repairs, list):
        raise ValueError("representation_repairs must be a list")
    repairs = [RepresentationRepairRequest.model_validate(row).model_dump()
               for row in representation_repairs or []]
    for repair in repairs:
        repair["task_id"] = _text(repair["task_id"], "repair task_id")
        repair["reason"] = _text(repair["reason"], "representation repair reason")
    repairs.sort(key=lambda row: row["task_id"])
    with transaction(forum_dir) as state:
        if state["phase"] != "critic" or state["formalization"].get("status") != "review":
            raise ValueError("critic verdicts are only accepted during critic")
        report = _current_snapshot(state, review["snapshot_id"], require_passed=verdict == "approved")
        _validate_semantic_review(state, review, approved=verdict == "approved", author=author)
        task_ids = list(dict.fromkeys(reopen_tasks or []))
        if repairs:
            if verdict != "lean_reopen" or (state["formalization"].get("contract") or {}).get("version") != 3:
                raise ValueError("representation repairs require lean_reopen with a version 3 source contract")
            repair_tasks = [row["task_id"] for row in repairs]
            if len(set(repair_tasks)) != len(repair_tasks) or set(repair_tasks) - set(task_ids):
                raise ValueError("representation repairs require unique tasks explicitly listed in reopen_tasks")
        if verdict == "approved" and task_ids:
            raise ValueError("approved verdict cannot reopen formal tasks")
        if verdict == "lean_reopen":
            if not task_ids:
                raise ValueError("lean_reopen requires at least one formal task")
            from .bump_migration import is_migration
            migration = is_migration(state["formalization"].get("contract"))
            original = (state["formalization"]["contract"]["project_baseline"]["migration"]["original_index"]["occurrences"]
                        if migration else {})
            from .bump_planner import empty_module_commands
            commands = (empty_module_commands(state["formalization"]["contract"]["project_baseline"]["migration"]["original_index"])
                        if migration else {})
            unknown = [item for item in task_ids if item not in state["formal_tasks"]
                       and item not in original and item not in commands]
            if unknown:
                raise ValueError("unknown reopen tasks: " + ", ".join(unknown))
        item = {
            "verdict_id": _id("verdict"),
            "author": _text(author, "author", 100),
            "verdict": verdict,
            "summary": _text(summary, "summary"),
            "reopen_tasks": task_ids,
            "evidence": _text(evidence, "evidence", 4000, required=False),
            "review": review,
            "snapshot_id": report["snapshot_id"],
            "snapshot_sha256": _report_digest(report),
            "requirements_sha256": _report_digest(state["formalization"]["requirements"]),
            "main_sha": state["formalization"].get("main_sha", ""),
            "timestamp": time.time(),
        }
        state["critic_verdicts"].append(item)
        if repairs:
            item["representation_repairs"] = repairs
        if verdict == "approved":
            state["formalization"]["status"] = "approval_pending"
            state["formalization"]["pending_verdict_id"] = item["verdict_id"]
        elif verdict == "lean_reopen":
            original_requests = [key for key in task_ids if key in original]
            command_requests = [key for key in task_ids if key in commands]
            task_ids, reopen_mapping = _materialize_migration_reopen(state, task_ids)
            item["reopen_tasks"] = task_ids
            if original_requests:
                item["original_reopen_occurrences"] = original_requests
            if command_requests:
                item["original_reopen_commands"] = command_requests
            if repairs:
                repairs = [{**row, "task_id": key} for row in repairs for key in reopen_mapping[row["task_id"]]]
                item["representation_repairs"] = repairs
            for entry in review["repair_reviews"]:
                if entry["status"] != "fail":
                    continue
                repair = state["source_repairs"][entry["repair_id"]]
                issue = state["source_issues"][repair["issue_id"]]
                issue.update(status="open", owner=None, review_feedback=entry["rationale"])
                issue["rejected_repair_ids"] = sorted(set(issue.get("rejected_repair_ids", [])) | {entry["repair_id"]})
                _event(state, "source_repair_rejected", issue_id=issue["issue_id"],
                       repair_id=entry["repair_id"], verdict_id=item["verdict_id"])
            reopened = set(task_ids)
            while True:
                dependents = {task_id for task_id, task in state["formal_tasks"].items()
                              if set(task.get("dependencies", [])) & reopened}
                if dependents <= reopened:
                    break
                reopened |= dependents
            item["reopened_tasks"] = sorted(reopened)
            # Identical feedback on a new snapshot is not a fresh approach.
            # Bind only substantive review content, never verdict IDs or time.
            feedback = {
                "summary": item["summary"], "evidence": item["evidence"],
                "reopen_tasks": sorted(task_ids), "scope_rationale": review["scope_rationale"],
                "requirements": sorted(review["requirements"], key=lambda row: row["requirement_id"]),
                "repair_reviews": sorted(review["repair_reviews"], key=lambda row: row["repair_id"]),
            }
            if repairs:
                feedback["representation_repairs"] = repairs
            feedback_sha256 = digest(feedback)
            for task_id in reopened:
                task = state["formal_tasks"][task_id]
                accepted = task.get("accepted_candidate")
                incremental = state["formalization"]["contract"].get("version") == 3
                if accepted in state["formal_candidates"] and not incremental:
                    state["formal_candidates"][accepted]["status"] = "superseded"
                task["status"] = "pending"
                if task.get("migration"):
                    task["migration"]["critic_reopen"] = True
                if not incremental:
                    task["accepted_candidate"] = None
                task["faithfulness"] = {"status": "changes_requested", "verdict_id": item["verdict_id"],
                                        "feedback_sha256": feedback_sha256}
            for strategy in state["strategies"].values():
                if (strategy.get("phase") == "formalizing" and strategy.get("target") in reopened
                        and strategy.get("status") in _ACTIVE_STRATEGIES):
                    strategy["status"] = "cancelled"
            _invalidate_review(state)
            state["formalization"]["status"] = "active"
            state["phase"] = "formalizing"
            for repair in repairs:
                _record_manifest_repair(state, repair["task_id"], [{
                    "code": "critic_representation_repair", "task_ids": [repair["task_id"]],
                    "prerequisite_id": "", "deterministic": False, "message": repair["reason"],
                    "required_action": "Inspect the cited representation; explicitly refine it if necessary, "
                                       "then submit retained or corrected proof code for normal verification.",
                }], origin="critic", kind=repair["kind"], evidence={
                    "snapshot_id": report["snapshot_id"], "snapshot_sha256": item["snapshot_sha256"],
                    "verdict_id": item["verdict_id"],
                })
        _event(state, "critic_verdict", verdict_id=item["verdict_id"], author=author,
               verdict=verdict, reopen_tasks=task_ids)
    return {"verdict": item, "state": load_state(forum_dir)}


def critic_feedback_for_task(state: dict, task_id: str) -> dict:
    """Return historical repair guidance, never a live failure or acceptance gate.

    A mechanical merge/refinement clears task faithfulness pointers, not the
    critic's advice. Recover it from immutable verdict/snapshot pairs instead.
    Source identity and the plan epoch prevent feedback leaking across rechunks;
    ordinary proof, manifest and graph refinements remain in the same epoch.
    """
    result = {"direct": [], "upstream": []}
    tasks = state.get("formal_tasks", {})
    formal = state.get("formalization", {})
    source = formal_source(state)
    if (task_id not in tasks or state.get("phase") == "chunking" or pending_replan(state)
            or (state.get("replan") or {}).get("status") == "chunking"
            or not source or formal.get("solution_candidate") != source.get("candidate_id")
            or formal.get("solution_sha256") != source.get("sha256")):
        return result
    requirements = {row["id"]: row for row in formal.get("requirements", [])}
    spec = formal.get("spec") or {}
    frozen = formal.get("source_obligations")
    if frozen and _source_obligations(list(requirements.values()), spec) != frozen:
        return result
    retired = state.get("retired_tasks", {})

    def successors(origin: str, visiting: frozenset[str] = frozenset()) -> set[str]:
        if origin in visiting:
            return set()
        if origin in tasks:
            return {origin}
        row = retired.get(origin, {})
        children = row.get("replaced_by", [])
        if not isinstance(children, list) or any(not isinstance(key, str) for key in children):
            return set()
        return {key for child in children for key in successors(child, visiting | {origin})}

    dependency_cache = {}

    def dependencies_of(target: str) -> set[str]:
        if target not in dependency_cache:
            dependencies, pending = set(), list(tasks[target].get("dependencies", []))
            while pending:
                key = pending.pop()
                if key in dependencies or key not in tasks or key == target:
                    continue
                dependencies.add(key)
                pending.extend(tasks[key].get("dependencies", []))
            dependency_cache[target] = dependencies
        return dependency_cache[target]

    latest_status, decided = {}, set()
    for verdict in reversed(state.get("critic_verdicts", [])):
        snapshot_id = verdict.get("snapshot_id")
        snapshot = state.get("review_snapshots", {}).get(snapshot_id)
        if (not isinstance(snapshot, dict) or snapshot.get("snapshot_id") != snapshot_id
                or verdict.get("snapshot_sha256") != _report_digest(snapshot)
                or verdict.get("main_sha") != snapshot.get("main_sha")
                or snapshot.get("solution_candidate") != source["candidate_id"]
                or snapshot.get("solution_sha256") != source["sha256"]
                or snapshot.get("formalization_revision") != formal.get("revision")
                or verdict.get("verdict") not in {"approved", "lean_reopen"}):
            continue
        try:
            review = SemanticReview.model_validate(verdict.get("review")).model_dump()
        except (TypeError, ValueError):
            continue
        if review["snapshot_id"] != snapshot_id:
            continue
        for entry in review["requirements"]:
            requirement_id = entry["requirement_id"]
            if requirement_id in decided or requirement_id not in requirements:
                continue
            latest_status.setdefault(requirement_id, entry["status"])
            if entry["status"] == "not_checked":
                continue  # Neither a partial review nor its omission resolves a prior failure.
            decided.add(requirement_id)
            if entry["status"] == "pass" or verdict["verdict"] != "lean_reopen":
                continue
            requirement_tasks = set(requirements[requirement_id].get("tasks", []))
            if not requirement_tasks or requirement_tasks - tasks.keys():
                continue
            # A critic may explicitly reopen a provider to repair its consumer's
            # failed requirement. Dependency reachability explains that mapping;
            # it does not authorize assigning any non-reopened provider.
            supporting_tasks = requirement_tasks | {
                key for consumer in requirement_tasks for key in dependencies_of(consumer)
            }
            original_targets, repair_targets = set(), set()
            for origin in verdict.get("reopen_tasks", []):
                mapped = successors(origin) & supporting_tasks
                original_reopened = set(verdict.get("original_reopen_occurrences", []))
                native_originals = set(snapshot.get("migration_review", {}).get("original_occurrences", []))
                new_original_task = bool(original_reopened <= native_originals and any(
                    original_reopened.intersection(tasks[key].get("migration", {}).get("original_ids", []))
                    for key in mapped))
                if (origin in snapshot.get("task_statuses", {}) or new_original_task) and mapped:
                    original_targets.add(origin)
                    repair_targets.update(mapped)
            if task_id in repair_targets:
                scope = "direct"
            elif dependencies_of(task_id) & repair_targets:
                scope = "upstream"
            else:
                continue  # Shared requirements alone do not reassign another task's repair.
            result[scope].append({
                "task_ids": sorted(repair_targets), "origin_task_ids": sorted(original_targets),
                "requirement_task_ids": sorted(requirement_tasks), "requirement_id": requirement_id,
                "rationale": entry["rationale"], "argument_rationale": entry["argument_rationale"],
                "declarations": list(entry["declarations"]),
                "checked_anchor_ids": list(entry["checked_anchor_ids"]),
                "checked_prerequisite_ids": list(entry["checked_prerequisite_ids"]),
                "repair_steps": list(entry["repair_steps"]), "verdict_id": verdict.get("verdict_id"),
                "snapshot_id": snapshot_id, "reviewed_main_sha": snapshot.get("main_sha"),
                "latest_review_status": latest_status[requirement_id],
                "summary": verdict.get("summary", ""), "evidence": verdict.get("evidence", ""),
                "scope_rationale": review["scope_rationale"], "scope": scope, "historical": True,
                "mapping_changed": (verdict.get("requirements_sha256") != _report_digest(formal.get("requirements", []))
                                    or snapshot.get("spec_sha256") != digest(spec)),
                "shared_guidance": len(requirement_tasks) > 1 or len(repair_targets) > 1,
                "lineage_inherited": bool(repair_targets - original_targets),
                "dependency_provider_task_ids": sorted(repair_targets - requirement_tasks),
            })
    for rows in result.values():
        rows.sort(key=lambda row: row["requirement_id"])
    return deepcopy(result)


def _validate_semantic_review(state: dict, review: dict, *, approved: bool, author: str = "") -> None:
    ledger = {item["id"]: item for item in state["formalization"]["requirements"]}
    seen = set()
    declarations = state["formalization"]["review_snapshot"]["declarations"]
    for entry in review["requirements"]:
        requirement_id = entry["requirement_id"]
        if requirement_id not in ledger:
            raise ValueError(f"unknown reviewed requirement '{requirement_id}'")
        if requirement_id in seen:
            raise ValueError(f"duplicate reviewed requirement '{requirement_id}'")
        seen.add(requirement_id)
        if not entry["rationale"].strip() or not entry["argument_rationale"].strip():
            raise ValueError("requirement statement and argument review rationales are required")
        anchors = entry["checked_anchor_ids"]
        expected_anchors = set(ledger[requirement_id]["anchor_ids"])
        if len(anchors) != len(set(anchors)) or set(anchors) - expected_anchors:
            raise ValueError(
                f"requirement {requirement_id}: checked_anchor_ids must be unique "
                f"and drawn from {sorted(expected_anchors)}; received {anchors}"
            )
        if approved and set(anchors) != expected_anchors:
            raise ValueError("approval requires checking every requirement source anchor")
        spec = state["formalization"]["spec"]
        expected_prerequisites = {
            key for argument in spec.get("arguments", [])
            if argument.get("requirement_id") == requirement_id
            for key in argument.get("prerequisites", [])
        } | {row["id"] for row in spec.get("prerequisites", [])
             if set(row.get("needed_by", [])) & set(ledger[requirement_id]["tasks"])}
        checked_prerequisites = entry.get("checked_prerequisite_ids", [])
        if (len(checked_prerequisites) != len(set(checked_prerequisites))
                or set(checked_prerequisites) - expected_prerequisites):
            raise ValueError(f"requirement {requirement_id}: checked_prerequisite_ids must be unique "
                             f"and drawn from {sorted(expected_prerequisites)}")
        if (approved or entry["status"] == "pass") and set(checked_prerequisites) != expected_prerequisites:
            raise ValueError(f"requirement {requirement_id}: a passing review must check every source "
                             f"prerequisite {sorted(expected_prerequisites)} and explain their use "
                             "in argument_rationale")
        refs = entry["declarations"]
        if len(refs) != len(set(refs)):
            raise ValueError("requirement review has duplicate declaration references")
        original_outputs = _migration_requirement_outputs(state, ledger[requirement_id])
        for declaration in refs:
            if original_outputs is not None:
                if declaration not in original_outputs:
                    raise ValueError(f"declaration '{declaration}' is unrelated to original requirement '{requirement_id}'")
                continue
            if declaration not in declarations:
                raise ValueError(f"unknown reviewed declaration '{declaration}'")
            if declarations[declaration] not in ledger[requirement_id]["tasks"]:
                raise ValueError(f"declaration '{declaration}' is unrelated to requirement '{requirement_id}'")
        if approved and (entry["status"] != "pass" or (not refs and original_outputs != set())):
            raise ValueError("approval requires every requirement to pass with declaration references")
        if approved and state["formalization"]["contract"].get("version") == 3:
            expected_outputs = (original_outputs if original_outputs is not None else
                                {row["declaration"] for task_id in ledger[requirement_id]["tasks"]
                                 for row in state["formal_tasks"][task_id].get("outputs", [])})
            if set(refs) != expected_outputs:
                raise ValueError("approval must review every adopted output, including definitions, for the requirement")
    if approved and seen != set(ledger):
        raise ValueError("approval requires exact coverage of every requirement")
    if not review["scope_rationale"].strip():
        raise ValueError("review requires a rationale for source scope and exclusions")
    adopted = {key for row in state["formalization"]["spec"]["arguments"] for key in row["repair_ids"]}
    reviewed = set()
    for entry in review["repair_reviews"]:
        key = entry["repair_id"]
        if key not in adopted or key in reviewed or not entry["rationale"].strip():
            raise ValueError("repair review has unknown/duplicate repair or missing rationale")
        reviewed.add(key)
        if approved and author_key(state["source_repairs"][key]["author"]) == author_key(author):
            raise ValueError("source repairs require an independent critic, not their proposal author")
        if approved and entry["status"] != "pass":
            raise ValueError("approval requires every adopted source repair to pass independent review")
    if approved and reviewed != adopted:
        raise ValueError("approval requires exact coverage of every adopted source repair")


complete_critic_review = _MethodType(_state_core.complete_critic_review, _hooks)
