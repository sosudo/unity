"""Store Formalize tasks, proposed changes and review decisions. Use a lock for each transaction."""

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
from typing import Iterator, TypedDict

from .formalize_review import RepresentationRepairRequest, SemanticReview
from .formalize_spec import (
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
    from .formalize_representation import source_diagnosis_current
    return source_diagnosis_current


def _queue_representation_review_import():
    """Load the function that requests a representation review."""
    from .formalize_representation import queue_representation_review
    return queue_representation_review


def _current_representation_review_import():
    """Get the function that reads the current representation review."""
    from .formalize_representation import current_representation_review
    return current_representation_review


def _adopted_output_records_import():
    """Get the function that lists adopted outputs."""
    from .formalize_contract import adopted_output_records
    return adopted_output_records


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
    return Path(forum_dir) / "formalize-state.json"


def _default_state() -> dict:
    return _state_core._default_state(_hooks, 'formalize')


def _read_unlocked(forum_dir: Path) -> dict:
    return _state_core._read_unlocked(_hooks, forum_dir)


def load_state(forum_dir: Path) -> dict:
    return _read_unlocked(Path(forum_dir))


def _write_unlocked(forum_dir: Path, state: dict) -> None:
    return _state_core._write_unlocked(_hooks, 'formalize', forum_dir, state)


def transaction(forum_dir: Path) -> Iterator[dict]:
    return _state_core.transaction(_hooks, 'formalize', forum_dir)


def source_refs(state: dict) -> set[str]:
    """The exact supplied documents a formalization must cover."""
    return {item["ref_id"] for item in formal_source(state).get("source_refs", [])}


def source_reference_ids(state: dict) -> set[str]:
    """Named accessor for source-reference identifiers used by worker routing."""
    return source_refs(state)


def candidate_is_current(state: dict, candidate: dict) -> bool:
    return _state_core.candidate_is_current(_hooks, state, candidate)


_FAILURE_OBSERVATION_FIELDS = (
    "main_sha", "contract_sha256", "environment_sha256", "source_sha256", "policy_sha256",
)


def candidate_failure_key(candidate: dict, observation: dict | None) -> str | None:
    """Identify checked bytes and policy, never a submission/receipt or timestamp.

    The controller observes source/environment under the merge lock. Agents do
    not provide this observation through MCP. Missing context disables reuse.
    """
    return _state_core.candidate_failure_key(_hooks, candidate, observation)


def matching_failed_candidate(state: dict, candidate: dict, observation: dict | None) -> dict | None:
    """Reuse only an exact deterministic failure with current accepted-state CAS."""
    return _state_core.matching_failed_candidate(_hooks, state, candidate, observation)


def _known_anchors(state: dict) -> set[str]:
    return source_refs(state) | {item["id"] for item in
        (state["formalization"].get("spec") or {}).get("anchors", [])}


def report_source_issue(forum_dir: Path, author: str, anchor_ids: list[str],
                        description: str, task_ids: list[str] | None = None) -> dict:
    return _state_core.report_source_issue(_hooks, forum_dir, author, anchor_ids, description, task_ids)


def ready_source_issues(state: dict) -> list[dict]:
    from .formalize_representation import source_diagnosis_current
    return _state_core.ready_source_issues(source_diagnosis_current, state)


def claim_source_issue(forum_dir: Path, issue_id: str, author: str,
                       max_attempts: int | float) -> dict:
    return _state_core.claim_source_issue(_hooks, forum_dir, issue_id, author, max_attempts)


def finish_source_repair_attempt(forum_dir: Path, issue_id: str, author: str,
                                 attempt_id: str, *, error: str = "") -> dict:
    return _state_core.finish_source_repair_attempt(
        _hooks, forum_dir, issue_id, author, attempt_id, error=error,
    )


def mark_source_issue_unresolved(forum_dir: Path, issue_id: str, reason: str) -> dict:
    return _state_core.mark_source_issue_unresolved(_hooks, forum_dir, issue_id, reason)


def recover_source_repairs(forum_dir: Path) -> None:
    """Controller startup recovery after terminating the previous run's workers."""
    return _state_core.recover_source_repairs(_hooks, forum_dir)


def submit_source_repair(forum_dir: Path, author: str, issue_id: str,
                         explanation: str, evidence: str, replacement: str = "",
                         artifact_id: str = "") -> dict:
    return _state_core.submit_source_repair(
        _hooks, forum_dir, author, issue_id, explanation, evidence, replacement, artifact_id,
    )


def repair_digest(state: dict) -> str:
    # Ownership/retry chatter is telemetry, not semantic evidence.
    return _state_core.repair_digest(_hooks, state)


def initialize_source(forum_dir: Path, problem_sha256: str, main_sha: str,
                      source: dict, *, reset: bool = False, project_baseline: dict | None = None) -> dict:
    """Bind supplied documents and start at chunking, without an English review gate."""
    return _state_core.initialize_source(
        _hooks, 'formalize', forum_dir, problem_sha256, main_sha, source, reset=reset,
        project_baseline=project_baseline,
    )


def set_phase(forum_dir: Path, phase: str, *, reason: str = "") -> dict:
    return _state_core.set_phase(_hooks, 'formalize', forum_dir, phase, reason=reason)


def register_strategy(
    forum_dir: Path,
    author: str,
    description: str,
    *,
    target: str = "",
    family: str = "",
    central_claim: str = "",
) -> dict:
    return _state_core.register_strategy(
        _hooks, forum_dir, author, description, target=target, family=family, central_claim=central_claim,
    )


def claim_strategy(forum_dir: Path, strategy_id: str, author: str) -> dict:
    return _state_core.claim_strategy(_hooks, forum_dir, strategy_id, author)


def assist_strategy(forum_dir: Path, strategy_id: str, author: str, contribution: str = "") -> dict:
    return _state_core.assist_strategy(_hooks, forum_dir, strategy_id, author, contribution)


def release_strategy(
    forum_dir: Path,
    strategy_id: str,
    author: str,
    *,
    reason: str = "",
    incorrect: bool = False,
) -> dict:
    return _state_core.release_strategy(
        _hooks, forum_dir, strategy_id, author, reason=reason, incorrect=incorrect,
    )


def release_author_claims(forum_dir: Path, author: str, reason: str) -> list[str]:
    return _state_core.release_author_claims(_hooks, forum_dir, author, reason)


def publish_finding(
    forum_dir: Path,
    author: str,
    kind: str,
    title: str,
    content: str,
    confidence: int,
    *,
    target: str = "",
    strategy_id: str = "",
    evidence: str = "",
    supersedes: str = "",
    declarations: list[str] | None = None,
    code_artifacts: list[dict] | None = None,
    code_context: dict | None = None,
) -> dict:
    return _state_core.publish_finding(
        _hooks, forum_dir, author, kind, title, content, confidence, target=target,
        strategy_id=strategy_id, evidence=evidence, supersedes=supersedes, declarations=declarations,
        code_artifacts=code_artifacts, code_context=code_context,
    )


def report_obstacle(
    forum_dir: Path,
    author: str,
    goal_state: str,
    *,
    target: str = "",
    tried: str = "",
    hypothesis: str = "",
) -> dict:
    return _state_core.report_obstacle(
        _hooks, forum_dir, author, goal_state, target=target, tried=tried, hypothesis=hypothesis,
    )


def ask_question(
    forum_dir: Path,
    author: str,
    body: str,
    *,
    to: str = "",
    target: str = "",
) -> dict:
    return _state_core.ask_question(_hooks, forum_dir, author, body, to=to, target=target)


def answer_question(forum_dir: Path, question_id: str, author: str, body: str) -> dict:
    return _state_core.answer_question(_hooks, forum_dir, question_id, author, body)


def begin_chunking_attempt(forum_dir: Path, candidate_id: str, author: str) -> dict:
    """Persist an attempt before dispatch so crashes and interrupted runs still count."""
    return _state_core.begin_chunking_attempt(_hooks, forum_dir, candidate_id, author)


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


def _record_chunking_outcome(state: dict, attempt_id: str, *, succeeded: bool,
                             reason: str = "", chunk_count: int = 0) -> dict:
    return _state_core._record_chunking_outcome(
        _hooks, state, attempt_id, succeeded=succeeded, reason=reason, chunk_count=chunk_count,
    )


def record_chunking_feedback(forum_dir: Path, attempt_id: str, diagnostic: dict,
                             *, artifact_id: str | None = None) -> None:
    """Telemetry for an editable proposal, not a failed execution or model memory."""
    return _state_core.record_chunking_feedback(
        _hooks, forum_dir, attempt_id, diagnostic, artifact_id=artifact_id,
    )


def record_chunking_exhausted(forum_dir: Path, reason: str) -> None:
    return _state_core.record_chunking_exhausted(_hooks, forum_dir, reason)


def save_chunking_draft(forum_dir: Path, attempt_id: str, artifact_id: str) -> None:
    """Preserve interrupted execution input without changing its outcome or correction count."""
    return _state_core.save_chunking_draft(_hooks, forum_dir, attempt_id, artifact_id)


def _replan_input(state: dict) -> str:
    """Meaningful plan inputs, excluding receipts, counters and event chatter."""
    return _state_core._replan_input(_hooks, state)


def _queue_replan(state: dict, author: str, reason: str, task_ids=None) -> dict:
    return _state_core._queue_replan(_hooks, state, author, reason, task_ids)


def request_rechunk(forum_dir: Path, author: str, reason: str,
                    task_ids: list[str] | None = None) -> dict:
    """Queue an encoding change; the controller drains integration before replanning."""
    return _state_core.request_rechunk(_hooks, forum_dir, author, reason, task_ids)


def begin_replan(forum_dir: Path, request_id: str, *, assignments: dict | None = None) -> dict:
    """Controller-only transition, after owned jobs and workers have been drained."""
    return _state_core.begin_replan(_hooks, forum_dir, request_id, assignments=assignments)


def _contract_digest(contract: dict) -> str:
    return digest({key: value for key, value in contract.items() if key not in {"sha256", "artifact_id"}})


def _invalidate_informal_tasks(state: dict, seeds: set[str], *, reason: str) -> set[str]:
    """Invalidate representations, including actual kernel meaning dependencies."""
    from .formalize_contract import invalidate_bindings
    return _state_core._invalidate_informal_tasks(_hooks, invalidate_bindings, state, seeds, reason=reason)


def prepare_informal_plan(state: dict, dag: dict, *, main_sha: str, contract: dict,
                          attempt_id: str | None = None) -> dict:
    """Compute publication on a private copy; no state, artifacts or source writes."""
    state = deepcopy(state)
    if state["phase"] != "chunking":
        raise ValueError("informal plans can only be initialized during chunking")
    source = formal_source(state)
    if not _FULL_SHA_RE.fullmatch(main_sha):
        raise ValueError("formalization requires a full main commit")
    requirements = normalize_requirements(dag["requirements"], dag["chunks"], source_refs(state))
    spec = normalize_spec(dag["spec"], source=source, requirements=requirements,
                          tasks=dag["chunks"], allow_unresolved=True)
    nodes = normalize_informal_nodes(dag["chunks"], requirements, spec, source)
    if (contract.get("version") != 3 or contract.get("sha256") != _contract_digest(contract)
            or contract.get("solution_candidate") != source.get("candidate_id")
            or contract.get("solution_sha256") != source.get("sha256")
            or contract.get("spec_sha256") != digest(spec)
            or contract.get("requirements") != requirements
            or not isinstance(contract.get("environment"), dict)):
        raise ValueError("informal plan requires a current controller-built source contract")
    previous = state["formalization"]
    if state.get("project_baseline") is not None:
        from .formalize_contract import _baseline_matches
        if not _baseline_matches(state, contract):
            raise ValueError("informal plan must preserve the original project baseline")
        previous_baseline = (previous.get("contract") or {}).get("project_baseline")
        if previous_baseline and contract.get("project_baseline") != previous_baseline:
            raise ValueError("replanning cannot change existing-project target scope")
    obligations = _source_obligations(requirements, spec)
    if previous.get("source_obligations") and previous["source_obligations"] != obligations:
        raise ValueError("replanning cannot rewrite original source obligations")
    old = state["formal_tasks"]
    if old.keys() - nodes.keys():
        raise ValueError("removing chunks requires explicit refine_chunks replacement history")
    _adopt_repairs(state, spec)
    tasks, affected = {}, set()
    for key, node in nodes.items():
        prior = old.get(key)
        tasks[key] = {**deepcopy(prior or {}), **node,
            "description": node["informal_statement"],
            "revision": (prior or {}).get("revision", 1),
            "interpretation_sha256": informal_interpretation_hash(node)}
        if prior and informal_interpretation_hash(prior) != informal_interpretation_hash(node):
            tasks[key].setdefault("interpretation_history", []).append({
                "timestamp": time.time(), "interpretation": {field: deepcopy(prior.get(field)) for field in node}})
            affected.add(key)
        if not prior:
            tasks[key].update(status="pending", accepted_candidate=None, outputs=[], lean_decl="", lean_file="",
                representation={"status": "missing", "candidate_id": None},
                verification={"status": "pending", "candidate_id": None},
                faithfulness={"status": "unreviewed", "verdict_id": None})
    # Carry existing exact target protections across unrelated metadata edits;
    # newly generated source contracts must not silently drop adopted targets.
    if (previous.get("contract") or {}).get("version") == 3:
        if contract.get("environment") != previous["contract"].get("environment"):
            raise ValueError("replanning cannot silently replace the protected Lean environment")
        contract = deepcopy(contract)
        # Existing protected fingerprints must retain their serialization policy.
        contract["fingerprint_version"] = previous["contract"].get("fingerprint_version", 1)
        if "representation_review_policy" in previous["contract"]:
            contract["representation_review_policy"] = previous["contract"]["representation_review_policy"]
        else:
            contract.pop("representation_review_policy", None)
        for field in ("targets", "bindings", "external_declarations", "prerequisite_declarations"):
            if field in previous["contract"] or field != "prerequisite_declarations":
                contract[field] = deepcopy(previous["contract"].get(field, {}))
        from .formalize_contract import adopted_output_records
        contract["adopted_outputs"] = adopted_output_records(previous["contract"])
        for field, kind in (("external_declarations", "library"), ("prerequisite_declarations", "declaration")):
            if field in contract:
                names = {row["resolution"]["declaration"] for row in spec["prerequisites"]
                         if row["resolution"]["kind"] == kind}
                contract[field] = {name: record for name, record in contract[field].items() if name in names}
    contract = deepcopy(contract)
    contract["obligation_ids"] = sorted(tasks)
    contract["sha256"] = _contract_digest(contract)
    state["formal_tasks"] = tasks
    revision = previous.get("revision", 0) + 1
    state["formalization"] = {"revision": revision, "status": "active",
        "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"],
        "main_sha": main_sha, "requirements": requirements, "spec": spec, "contract": contract,
        "source_obligations": obligations, "review_snapshot": None, "pending_verdict_id": None}
    if affected:
        affected = _invalidate_informal_tasks(state, affected, reason="informal interpretation changed")
    carried = [key for key, task in tasks.items() if task["status"] == "complete"]
    state["phase"] = "formalizing"
    from .formalize_representation import queue_representation_review
    for key in tasks:
        queue_representation_review(state, key)
    replan = state.get("replan") or {}
    if replan:
        replan.update(status="complete", affected_tasks=sorted(affected), carried_tasks=carried)
        request = state["replan_requests"][replan["request_id"]]
        request.update(status="complete", no_op=request.get("input_sha256") == _replan_input(state))
    _event(state, "formalization_initialized", formalization_revision=revision,
           tasks=list(tasks), solution_candidate=source["candidate_id"],
           affected_tasks=sorted(affected), carried_tasks=carried)
    if attempt_id is not None:
        _record_chunking_outcome(state, attempt_id, succeeded=True, chunk_count=len(tasks))
        state["formalization"]["chunking_attempt_id"] = attempt_id
    return state


def initialize_informal_plan(forum_dir: Path, dag: dict, *, main_sha: str, contract: dict,
                             attempt_id: str | None = None,
                             expected_revision: int | None = None,
                             plan_artifact: str | None = None) -> dict:
    """Publish a checked plan and its attempt outcome in one transaction."""
    return _state_core.initialize_informal_plan(
        _hooks, forum_dir, dag, main_sha=main_sha, contract=contract, attempt_id=attempt_id,
        expected_revision=expected_revision, plan_artifact=plan_artifact,
    )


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


def initialize_formal_tasks(
    forum_dir: Path,
    chunks: list[dict],
    *,
    solution_candidate: str,
    solution_sha256: str,
    main_sha: str,
    requirements: list[dict],
    contract: dict,
    revalidation: dict | None = None,
) -> dict:
    return _state_core.initialize_formal_tasks(
        _hooks, forum_dir, chunks, solution_candidate=solution_candidate, solution_sha256=solution_sha256,
        main_sha=main_sha, requirements=requirements, contract=contract, revalidation=revalidation,
    )


def _validate_requirements(requirements, tasks: dict, source_refs: set[str]) -> list[dict]:
    return normalize_requirements(requirements, tasks, source_refs)


def submission_blockers(state: dict, task_id: str, stage: str = "complete", *,
                        outputs: list[dict] | None = None) -> list[dict]:
    """Prospective submission constraints, not general proof-search readiness.

    Inline obligations belonging to the candidate itself are satisfied only
    provisionally here; the subsequent kernel check still has to verify it.
    Whole-project accounting gates only the candidate that would finish it.
    """
    from .formalize_contract import output_manifest_blockers, prerequisite_blockers
    return _state_core.submission_blockers(
        output_manifest_blockers, prerequisite_blockers, state, task_id, stage, outputs=outputs,
    )


def _manifest_repair_context(state: dict, task_id: str) -> dict:
    """Bind coordination to supplied-source provenance, not an informal approval.

    Compatibility field names match the formal contract; formal_source always
    reads input_source here. This is not an observation of compiled proof bytes.
    """
    return _state_core._manifest_repair_context(_hooks, state, task_id)


def current_manifest_repairs(state: dict, task_id: str = "") -> list[dict]:
    """Current scheduling diagnostics, including exhausted ones; never receipts."""
    return _state_core.current_manifest_repairs(_hooks, state, task_id)


def _record_manifest_repair(state: dict, task_id: str, blockers: list[dict], *,
                            origin: str, kind: str = "output_manifest", evidence: dict | None = None) -> dict | None:
    return _state_core._record_manifest_repair(
        _hooks, state, task_id, blockers, origin=origin, kind=kind, evidence=evidence,
    )


def _record_encoding_repair(state: dict, task_id: str, review: dict, *, context: dict) -> dict:
    """One semantic retry budget, with a separately refreshed dispatch identity."""
    return _state_core._record_encoding_repair(_hooks, state, task_id, review, context=context)


def _reconcile_rejected_representation(state: dict, task_id: str, review: dict) -> None:
    """A proof of the same rejected statement is useful work, not acceptance."""
    return _state_core._reconcile_rejected_representation(_hooks, state, task_id, review)


def reconcile_rejected_representations(forum_dir: Path) -> dict:
    """Controller-only recovery of persisted rejection; no proof or review rerun."""
    from .formalize_representation import current_representation_review
    return _state_core.reconcile_rejected_representations(_hooks, current_representation_review, forum_dir)


def begin_manifest_repair_attempt(forum_dir: Path, repair_id: str, author: str, *,
                                  input_sha256: str | None = None) -> dict:
    return _state_core.begin_manifest_repair_attempt(
        _hooks, forum_dir, repair_id, author, input_sha256=input_sha256,
    )


def finish_manifest_repair_attempt(forum_dir: Path, repair_id: str, author: str, outcome: str) -> None:
    return _state_core.finish_manifest_repair_attempt(_hooks, forum_dir, repair_id, author, outcome)


def mark_manifest_repair_exhausted(forum_dir: Path, repair_id: str) -> None:
    return _state_core.mark_manifest_repair_exhausted(_hooks, forum_dir, repair_id)


def preflight_formal_submission(forum_dir: Path, strategy_id: str, author: str, task_id: str, *,
                                stage: str = "complete", outputs: list[dict] | None = None) -> dict:
    """Reject known metadata errors before staging, without queueing a candidate."""
    return _state_core.preflight_formal_submission(
        _hooks, forum_dir, strategy_id, author, task_id, stage=stage, outputs=outputs,
    )


def ready_formal_tasks(state: dict) -> list[dict]:
    tasks = state.get("formal_tasks", {})
    return [task for task in tasks.values() if task_ready(state, task)]


def interface_available(state: dict, task: dict | str) -> bool:
    return _state_core.interface_available(_hooks, state, task)


def task_ready(state: dict, task: dict | str) -> bool:
    return _state_core.task_ready(_hooks, state, task)


def repair_available_to(state: dict, author: str, task_id: str,
                        repair_id: str, input_sha256: str) -> bool:
    """Permission to repair one current input, never permission to accept it."""
    return _state_core.repair_available_to(_hooks, state, author, task_id, repair_id, input_sha256)


def _rejection_identity(state: dict, author: str, task_id: str) -> str | None:
    # Retain a participant's observed rejection after yielding releases its claim.
    # Otherwise detaching an assistant would itself appear to be new progress.
    return _state_core._rejection_identity(_hooks, state, author, task_id)


def _attempt_progress(state: dict, author: str, task_id: str) -> str:
    from .formalize_files import reservations
    from .formalize_representation import snapshot as representation_snapshot
    return _state_core._attempt_progress(
        _hooks, reservations, representation_snapshot, state, author, task_id,
    )


def _failure_progress(candidate: dict) -> str | None:
    return _state_core._failure_progress(_hooks, candidate)


def snapshot_attempt(state: dict, author: str, task_id: str) -> dict:
    """Serializable launch identity; telemetry and global revisions are not memory."""
    return _state_core.snapshot_attempt(_hooks, state, author, task_id)


def task_available_to(state: dict, author: str, task_id: str) -> bool:
    """A globally ready task is not automatically a fresh attempt for every agent."""
    return _state_core.task_available_to(_hooks, state, author, task_id)


def _record_yield(state: dict, author: str, task_id: str, reason: str,
                  waiting_for: list[str], snapshot: dict) -> dict:
    return _state_core._record_yield(_hooks, state, author, task_id, reason, waiting_for, snapshot)


def yield_task(forum_dir: Path, author: str, task_id: str, reason: str,
               waiting_for: list[str] | None = None) -> dict:
    """Atomically defer this agent's attempt, without blocking peers or deleting work."""
    return _state_core.yield_task(_hooks, forum_dir, author, task_id, reason, waiting_for)


def record_worker_yield(forum_dir: Path, author: str, task_id: str, reason: str,
                        *, snapshot: dict) -> dict:
    """Normal worker exit fallback; never overwrite a newer explicit yield."""
    return _state_core.record_worker_yield(_hooks, forum_dir, author, task_id, reason, snapshot=snapshot)


def _representation_submission_context(state: dict, task_id: str) -> dict:
    """Identity of accepted state observed by the server's immutable Git check."""
    return _state_core._representation_submission_context(_hooks, state, task_id)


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
    from . import formalize_files
    return _state_core.submit_formal_candidate(
        _hooks, formalize_files, 'formalize',
        forum_dir, strategy_id, author, task_id, commit_sha, base_main_sha, diff_sha256, notes=notes,
        supersedes=supersedes, stage=stage, outputs=outputs,
        representation_observation=representation_observation, failure_observation=failure_observation,
        changed_paths=changed_paths, deleted_paths=deleted_paths, obsolete_files=obsolete_files,
        inventory_observation=inventory_observation, submission_context=submission_context,
    )


def begin_formal_merge(forum_dir: Path, candidate_id: str) -> dict:
    return _state_core.begin_formal_merge(_hooks, forum_dir, candidate_id)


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
    with transaction(forum_dir) as state:
        candidate = state["formal_candidates"].get(candidate_id)
        if (state["phase"] != "formalizing" or not candidate
                or not candidate_is_current(state, candidate)):
            return {"candidate": candidate, "stale": True}
        if not candidate or candidate.get("status") != "merging":
            raise ValueError("formal candidate is not being merged")
        task = state["formal_tasks"][candidate["task_id"]]
        candidate["build"] = build or {}
        candidate["verification"] = verification or {}
        candidate["updated_at"] = time.time()
        if success:
            if not _FULL_SHA_RE.fullmatch(main_sha.casefold()):
                raise ValueError("successful merge requires a full main commit")
            current_contract = state["formalization"].get("contract") or {}
            proposed = proposed_contract or (verification or {}).get("proposed_contract")
            contract = proposed or current_contract
            if (not verification or verification.get("status") != "passed"
                    or verification.get("contract_sha256") != contract.get("sha256") or not contract):
                raise ValueError("successful merge requires verification against the current formal contract")
            from .formalize_contract import policy_hash
            if verification.get("policy_sha256") != policy_hash():
                raise ValueError("successful merge requires verification under the current policy")
            incremental = current_contract.get("version") == 3
            if incremental:
                from .formalize_contract import adopted_output_records
                if adopted_output_records(contract) != adopted_output_records(
                        current_contract, task_id=task["task_id"], outputs=candidate["outputs"]):
                    raise ValueError("candidate contract changed controller-adopted output provenance")
                if (contract.get("sha256") != _contract_digest(contract)
                        or contract.get("solution_candidate") != current_contract["solution_candidate"]
                        or contract.get("solution_sha256") != current_contract["solution_sha256"]
                        or contract.get("spec_sha256") != current_contract["spec_sha256"]
                        or contract.get("requirements") != current_contract["requirements"]
                        or contract.get("environment") != current_contract["environment"]
                        or contract.get("project_baseline") != current_contract.get("project_baseline")
                        or contract.get("fingerprint_version", 1) != current_contract.get("fingerprint_version", 1)
                        or contract.get("representation_review_policy") != current_contract.get("representation_review_policy")
                        or contract.get("obligation_ids") != current_contract.get("obligation_ids")):
                    raise ValueError("candidate contract extension changed the bound source plan or environment")
                for name, target in current_contract.get("targets", {}).items():
                    # Proof-only dependency receipts may refresh after a proof is
                    # filled. The protected semantic fingerprint must not change.
                    if contract.get("targets", {}).get(name, {}).get("fingerprint") != target.get("fingerprint"):
                        raise ValueError("candidate contract extension changed an adopted target")
                for key, bindings in current_contract.get("bindings", {}).items():
                    if contract.get("bindings", {}).get(key) != bindings:
                        raise ValueError("candidate contract extension changed an adopted binding")
                bindings = normalize_outputs(contract.get("bindings", {}).get(task["task_id"], []))
                if not bindings or bindings != candidate["outputs"]:
                    raise ValueError("candidate outputs differ from the verified task binding")
                if candidate.get("stage", "complete") == "complete":
                    expected = {row["declaration"]: contract["targets"][row["declaration"]]["fingerprint"] for row in bindings}
                    if any(verification.get("verified_targets", {}).get(key) != value for key, value in expected.items()):
                        raise ValueError("complete candidate requires exact task-local kernel receipts")
                state["formalization"]["contract"] = deepcopy(contract)
            candidate["status"] = "merged"
            candidate["main_sha"] = main_sha.casefold()
            representation_only = candidate.get("stage", "complete") == "representation"
            task["status"] = "pending" if representation_only else "complete"
            task["accepted_candidate"] = None if representation_only else candidate_id
            task["outputs"] = deepcopy(candidate.get("outputs", task.get("outputs", [])))
            if task["outputs"]:
                task["lean_decl"] = task["outputs"][0]["declaration"]
                task["lean_file"] = task["outputs"][0]["file"]
            task["representation"] = {"status": "adopted", "candidate_id": candidate_id}
            task["verification"] = {"status": "pending" if representation_only else "verified",
                                    "candidate_id": None if representation_only else candidate_id,
                                    "verified_targets": deepcopy(verification.get("verified_targets", {}))}
            task["faithfulness"] = {"status": "unreviewed", "verdict_id": None}
            state["formalization"]["main_sha"] = main_sha.casefold()
            from .formalize_representation import queue_representation_review
            queue_representation_review(state, task["task_id"])
            _invalidate_review(state)
            for obstacle in state["obstacles"].values():
                if task["status"] == "complete" and obstacle.get("status") == "open" and obstacle.get("target") == task["task_id"]:
                    obstacle["status"] = "resolved"
                    obstacle["resolved_by"] = candidate_id
            for strategy in state["strategies"].values():
                if strategy.get("phase") == "formalizing" and strategy.get("target") == task["task_id"] and strategy.get("status") in _ACTIVE_STRATEGIES:
                    if task["status"] != "complete":
                        strategy["status"] = strategy.pop("paused_from", "registered")
                    else:
                        strategy["status"] = "succeeded" if strategy["strategy_id"] == candidate["strategy_id"] else "cancelled"
                        strategy.pop("paused_from", None)
            _event(state, "formal_candidate_merged", candidate_id=candidate_id,
                   task_id=task["task_id"], main_sha=main_sha.casefold(), stage=candidate.get("stage", "complete"))
        else:
            if failure_kind == "merge_conflict" or failure_main_sha:
                if not _FULL_SHA_RE.fullmatch(failure_main_sha.casefold()):
                    raise ValueError("merge failure context requires a full main commit")
            candidate["status"] = "failed"
            candidate["error"] = _text(error, "error", 4000, required=False)
            candidate["blockers"] = deepcopy(blockers if blockers is not None else (verification or {}).get("blockers", []))
            if candidate["blockers"]:
                candidate["failure_context"] = failure_state_context(state)
            if (failure_context and failure_context.get("cacheable") is True
                    and candidate["blockers"] and all(row.get("deterministic") is True for row in candidate["blockers"])):
                failure_key = candidate_failure_key(candidate, failure_context)
                if failure_key:
                    candidate["failure_context"] = {
                        **{key: failure_context[key] for key in _FAILURE_OBSERVATION_FIELDS},
                        "cacheable": True, "input_sha256": failure_key,
                    }
            if failure_kind:
                candidate["failure_kind"] = _text(failure_kind, "failure_kind", 100)
            if failure_main_sha:
                candidate["failure_main_sha"] = failure_main_sha.casefold()
            task["status"] = "pending"
            _record_manifest_repair(state, task["task_id"], candidate["blockers"],
                                    origin="candidate_check", evidence={"candidate_id": candidate_id})
            for strategy in state["strategies"].values():
                if strategy.get("phase") == "formalizing" and strategy.get("target") == task["task_id"] and strategy.get("status") == "paused":
                    strategy["status"] = strategy.pop("paused_from", "registered")
            _event(state, "formal_candidate_failed", candidate_id=candidate_id,
                   task_id=task["task_id"], error=error[:1000])
    return {"candidate": candidate, "task": task}


def defer_formal_merge(forum_dir: Path, candidate_id: str, reason: str = "") -> dict:
    """Controller rollback completed: retain exact submitted bytes during replan."""
    return _state_core.defer_formal_merge(_hooks, forum_dir, candidate_id, reason)


def record_round_end(forum_dir: Path, *, blocked_launches: dict,
                     activity: dict | None = None) -> dict:
    """Controller-only record after workers and candidate integration have drained."""
    return _state_core.record_round_end(
        _hooks, forum_dir, blocked_launches=blocked_launches, activity=activity,
    )


def _validate_snapshot_binding(state: dict, report: dict, *, require_passed: bool) -> None:
    from .formalize_contract import policy_hash
    from .formalize_representation import snapshot as representation_snapshot
    formal = state["formalization"]
    contract = formal.get("contract")
    if not isinstance(contract, dict) or not formal.get("requirements"):
        raise ValueError("formalization is missing its immutable contract or requirements; re-chunk it")
    if require_passed or state.get("project_baseline") is not None:
        from .formalize_contract import _baseline_matches
        if (not _baseline_matches(state, contract)
                or report.get("project_baseline_sha256") != contract["project_baseline"]["sha256"]):
            raise ValueError("review snapshot must bind the original existing-project baseline")
        if contract["project_baseline"].get("policy") == "changes-v1":
            coverage = report.get("project_verification")
            if (not isinstance(coverage, dict) or coverage.get("mode") != "changes"
                    or coverage.get("policy") != "changes-v1"
                    or coverage.get("inspection_policy") != 2
                    or coverage.get("baseline_sha256") != contract["project_baseline"]["sha256"]
                    or coverage.get("normal_default_build") is not True
                    or not isinstance(coverage.get("verification_modules"), dict)
                    or not isinstance(coverage.get("byte_only_modules"), dict)
                    or any(not isinstance(path, str) or not isinstance(module, str)
                           for path, module in coverage["verification_modules"].items())
                    or coverage.get("contexts") != sorted(set(coverage["verification_modules"].values()))):
                raise ValueError("review snapshot must bind current change-focused module contexts")
    if "requirements" in contract:
        if _validate_requirements(contract["requirements"], state["formal_tasks"], source_refs(state)) != formal["requirements"]:
            raise ValueError("requirements ledger differs from the frozen formalization contract")
    if not isinstance(report, dict) or not isinstance(report.get("snapshot_id"), str) or not report["snapshot_id"].strip():
        raise ValueError("review requires a controller-verified snapshot_id")
    if type(report.get("passed")) is not bool:
        raise ValueError("review snapshot requires a boolean passed result")
    if require_passed and report["passed"] is not True:
        raise ValueError("review snapshot did not pass the deterministic checks")
    for field, pattern in (("main_sha", _FULL_SHA_RE), ("source_sha256", _ARTIFACT_SHA_RE),
                           ("solution_sha256", _ARTIFACT_SHA_RE), ("contract_sha256", _ARTIFACT_SHA_RE)):
        if not isinstance(report.get(field), str) or not pattern.fullmatch(report[field]):
            raise ValueError(f"review snapshot requires a full {field}")
    expected = {"main_sha": formal.get("main_sha"),
                "policy_sha256": policy_hash(),
                "solution_candidate": formal.get("solution_candidate"),
                "solution_sha256": formal.get("solution_sha256"),
                "formalization_revision": formal.get("revision"),
                "contract_sha256": contract.get("sha256"),
                "spec_sha256": digest(formal.get("spec")),
                "repairs_sha256": repair_digest(state)}
    if any(report.get(key) != value for key, value in expected.items()):
        raise ValueError("review snapshot is stale for the current formalization")
    if report.get("representation_reviews", {}) != representation_snapshot(state):
        raise ValueError("review snapshot has stale representation evidence")
    if (formal.get("spec") != contract.get("spec")
            or contract.get("spec_sha256") != digest(formal.get("spec"))):
        raise ValueError("source specification differs from its frozen contract")
    for field in ("external_declarations", "prerequisite_declarations"):
        expected_evidence = {name: {key: row.get(key) for key in ("fingerprint", "module", "signature", "axioms")}
                             for name, row in contract.get(field, {}).items()}
        if report.get(field, {}) != expected_evidence:
            raise ValueError(f"{field} prerequisite evidence differs from the frozen contract")
    if require_passed and (pending_replan(state) or open_source_issues(state)):
        raise ValueError("review cannot approve pending replanning or unresolved source issues")
    if require_passed and any(not interface_available(state, task) for task in state["formal_tasks"].values()):
        raise ValueError("review cannot approve unreviewed or rejected representations")
    solution_id = formal.get("solution_candidate")
    source = formal_source(state)
    if not source or source.get("candidate_id") != solution_id:
        raise ValueError("review snapshot no longer targets the bound formalization source")
    if source.get("sha256") != formal.get("solution_sha256"):
        raise ValueError("review snapshot has stale bound source bytes")
    if (contract.get("solution_candidate") != source["candidate_id"]
            or contract.get("solution_sha256") != source["sha256"]):
        raise ValueError("review contract does not match the bound supplied source")
    tasks = state["formal_tasks"]
    if report.get("task_statuses") != {key: task.get("status") for key, task in tasks.items()}:
        raise ValueError("review snapshot has stale or missing formal task statuses")
    accepted = {task_id: task.get("accepted_candidate") for task_id, task in tasks.items()}
    if report.get("accepted_candidates") != accepted:
        raise ValueError("review snapshot has stale accepted candidates")
    expected_declarations = ({row["declaration"]: task_id for task_id, task in tasks.items()
                              for row in task.get("outputs", [])} if contract.get("version") == 3 else
                             {task["lean_decl"]: task_id for task_id, task in tasks.items()})
    if report.get("declarations") != expected_declarations:
        raise ValueError("review snapshot declarations do not match the formal tasks")
    if set(contract.get("targets", {})) != set(expected_declarations):
        raise ValueError("formalization contract does not match the formal tasks")
    if require_passed and not all_formal_tasks_complete(state):
        raise ValueError("review requires all formal tasks to be complete")
    for task_id, candidate_id in accepted.items():
        if candidate_id is None and not require_passed:
            continue
        candidate = state["formal_candidates"].get(candidate_id, {})
        if (candidate.get("status") != "merged" or candidate.get("task_id") != task_id
                or not candidate_is_current(state, candidate)):
            raise ValueError("review snapshot requires current merged candidates for every task")
        if contract.get("version") == 3:
            expected = {row["declaration"]: contract["targets"][row["declaration"]]["fingerprint"]
                        for row in tasks[task_id].get("outputs", [])}
            receipt = candidate.get("verification", {})
            if (not expected or receipt.get("status") != "passed"
                    or candidate.get("stage", "complete") != "complete"
                    or any(receipt.get("verified_targets", {}).get(key) != value for key, value in expected.items())):
                raise ValueError("review requires exact task-local kernel verification receipts")
        elif candidate.get("verification", {}).get("contract_sha256") != contract["sha256"]:
            receipt = tasks[task_id].get("revalidation", {})
            if (receipt.get("status") != "passed" or receipt.get("contract_sha256") != contract["sha256"]
                    or task_id not in receipt.get("task_ids", [])):
                raise ValueError("carried candidate requires fresh contract revalidation")


def record_review_snapshot(forum_dir: Path, report: dict) -> dict:
    """Record controller checks; this internal API is not exposed to workers via MCP."""
    return _state_core.project_record_review_snapshot(_hooks, forum_dir, report)


def reopen_after_machine_failure(forum_dir: Path, report: dict) -> dict:
    """Atomically retain failed controller evidence and require all tasks to be repaired."""
    return _state_core.reopen_after_machine_failure(_hooks, forum_dir, report)


def _current_snapshot(state: dict, snapshot_id: str, *, require_passed: bool = True) -> dict:
    return _state_core._current_snapshot(_hooks, state, snapshot_id, require_passed=require_passed)


def begin_critic(forum_dir: Path, *, diagnostic: bool = False) -> dict:
    return _state_core.begin_critic(_hooks, forum_dir, diagnostic=diagnostic)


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
    return _state_core.submit_critic_verdict(
        _hooks, forum_dir, author, verdict, summary, review=review, reopen_tasks=reopen_tasks,
        evidence=evidence, representation_repairs=representation_repairs,
    )


def critic_feedback_for_task(state: dict, task_id: str) -> dict:
    """Return historical repair guidance, never a live failure or acceptance gate.

    A mechanical merge/refinement clears task faithfulness pointers, not the
    critic's advice. Recover it from immutable verdict/snapshot pairs instead.
    Source identity and the plan epoch prevent feedback leaking across rechunks;
    ordinary proof, manifest and graph refinements remain in the same epoch.
    """
    return _state_core.critic_feedback_for_task(_hooks, state, task_id)


def complete_critic_review(forum_dir: Path, snapshot_id: str, verdict_id: str) -> dict:
    """CAS approval after the controller rechecks source bytes under the merge lock."""
    return _state_core.complete_critic_review(_hooks, forum_dir, snapshot_id, verdict_id)
