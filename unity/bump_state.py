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
from typing import Iterator, TypedDict

from .bump_review import RepresentationRepairRequest, SemanticReview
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


def _read_unlocked(forum_dir: Path) -> dict:
    return _state_core._read_unlocked(_hooks, forum_dir)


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
    from .bump_representation import source_diagnosis_current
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
        _hooks, 'bump', forum_dir, problem_sha256, main_sha, source, reset=reset,
        project_baseline=project_baseline,
    )


def set_phase(forum_dir: Path, phase: str, *, reason: str = "") -> dict:
    return _state_core.set_phase(_hooks, 'bump', forum_dir, phase, reason=reason)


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
    from .bump_contract import invalidate_bindings
    return _state_core._invalidate_informal_tasks(_hooks, invalidate_bindings, state, seeds, reason=reason)


def _migration_task_hints_and_reservations(state: dict, previous_tasks: dict) -> None:
    """Expose bound original files without promoting repair or trust evidence."""
    from . import bump_files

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


def prepare_informal_plan(state: dict, dag: dict, *, main_sha: str, contract: dict,
                          attempt_id: str | None = None,
                          compiler_metadata: dict | None = None) -> dict:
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
        from .bump_contract import _baseline_matches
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
        from .bump_contract import adopted_output_records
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
    from .bump_migration import is_migration
    if is_migration(contract):
        _bind_migration_tasks(state, previous_tasks=old, compiler_metadata=compiler_metadata)
    if affected:
        affected = _invalidate_informal_tasks(state, affected, reason="informal interpretation changed")
    carried = [key for key, task in tasks.items() if task["status"] == "complete"]
    state["phase"] = "formalizing"
    from .bump_representation import queue_representation_review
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
        from .bump_files import normalize_paths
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


def refine_chunks(forum_dir: Path, author: str, expected_revision: int, changes: ChunkRefinement) -> dict:
    """Atomic graph edits, never model-written proof/faithfulness statuses."""
    author = _text(author, "author", 100)
    if not isinstance(changes, dict) or set(changes) - {"upserts", "replacements", "reopen_representations", "prerequisite_resolutions"}:
        raise ValueError("refinement requires upserts, replacements or reopen_representations")
    upserts, replacements = changes.get("upserts", []), changes.get("replacements", [])
    reopens = changes.get("reopen_representations", [])
    resolutions = changes.get("prerequisite_resolutions", [])
    if (not isinstance(upserts, list) or not isinstance(replacements, list) or not isinstance(reopens, list)
            or not isinstance(resolutions, list) or not (upserts or replacements or reopens or resolutions)):
        raise ValueError("refinement requires nonempty changes")
    with transaction(forum_dir) as state:
        if type(expected_revision) is not int or expected_revision != state["revision"]:
            return {"status": "conflict", "revision": state["revision"]}
        if state["phase"] != "formalizing" or (state["formalization"].get("contract") or {}).get("version") != 3:
            raise ValueError("refinement requires an active informal formalization plan")
        from .bump_migration import require_task_identities
        require_task_identities(state)
        formal, tasks = state["formalization"], state["formal_tasks"]
        previous_tasks = deepcopy(tasks)
        if any(row.get("status") == "merging" for row in state["formal_candidates"].values()):
            raise ValueError("cannot refine while an exact candidate is integrating")
        node_fields = {"id", "task_id", "title", "predicted_kind", "informal_statement", "informal_proof",
                       "statement_dependencies", "proof_dependencies", "dependencies", "source_components",
                       "anchor_ids", "requirement_ids", "proposed_formal_statement", "proposed_formal_strategy"}
        rows = {key: {field: deepcopy(task[field]) for field in node_fields if field in task}
                for key, task in tasks.items()}
        reopen_ids = set()
        for row in reopens:
            if not isinstance(row, dict) or set(row) != {"task_id", "reason"}:
                raise ValueError("representation reopening requires task_id and reason")
            key = _text(row["task_id"], "task_id")
            _text(row["reason"], "representation correction reason")
            if key not in tasks or key in reopen_ids:
                raise ValueError("representation reopening has unknown or duplicate task ids")
            reopen_ids.add(key)
        changed_ids = set()
        for row in upserts:
            if not isinstance(row, dict) or set(row) - node_fields:
                raise ValueError("node updates may only contain informal metadata, not runtime status or outputs")
            key = _text(row.get("id", row.get("task_id")), "node id")
            if key in changed_ids:
                raise ValueError("duplicate upsert id")
            if key in state["retired_tasks"] and key not in tasks:
                raise ValueError("retired node ids cannot be reused; choose a fresh stable id")
            changed_ids.add(key)
            rows[key] = {**rows.get(key, {}), **deepcopy(row), "id": key, "task_id": key}
        removed, replacement_map = set(), {}
        for row in replacements:
            if not isinstance(row, dict) or set(row) != {"old_ids", "new_ids", "reason"}:
                raise ValueError("replacement requires old_ids, new_ids and reason")
            old_ids = _reference_list(row["old_ids"], "old_ids")
            new_ids = _reference_list(row["new_ids"], "new_ids")
            _text(row["reason"], "replacement reason")
            if (set(old_ids) - tasks.keys() or set(new_ids) - rows.keys()
                    or set(old_ids) & set(new_ids) or removed & set(old_ids)):
                raise ValueError("replacement references unknown, overlapping or repeated nodes")
            removed.update(old_ids)
            replacement_map.update({key: new_ids for key in old_ids})
        if removed & {key for values in replacement_map.values() for key in values}:
            raise ValueError("replacement cannot refer to another removed node")
        for key in removed:
            rows.pop(key)
        def remap(ids):
            return sorted({new for key in ids for new in replacement_map.get(key, [key])})
        requirements = deepcopy(formal["requirements"])
        for requirement in requirements:
            requirement["tasks"] = remap(requirement["tasks"])
        # Adding a supporting node is an explicit additional implementation of its
        # cited obligations. It cannot remove another node's coverage implicitly.
        for key in changed_ids - tasks.keys():
            for requirement in requirements:
                if requirement["id"] in rows[key].get("requirement_ids", []):
                    requirement["tasks"] = sorted(set(requirement["tasks"]) | {key})
        spec = deepcopy(formal["spec"])
        prerequisites = {row["id"]: row for row in spec["prerequisites"]}
        resolved_ids, correspondence_affected = set(), set()
        for row in resolutions:
            if not isinstance(row, dict) or set(row) != {"id", "resolution"}:
                raise ValueError("prerequisite resolution edit requires id and resolution")
            key = _text(row["id"], "prerequisite id")
            if key not in prerequisites or key in resolved_ids:
                raise ValueError("prerequisite resolution has unknown or duplicate ids")
            resolved_ids.add(key)
            if prerequisites[key]["resolution"] != row["resolution"]:
                correspondence_affected.update(prerequisites[key]["needed_by"])
            prerequisites[key]["resolution"] = deepcopy(row["resolution"])
        for prerequisite in spec["prerequisites"]:
            prerequisite["needed_by"] = remap(prerequisite["needed_by"])
            resolution = prerequisite["resolution"]
            if resolution.get("kind") == "task" and resolution["task_id"] in replacement_map:
                replacement = replacement_map[resolution["task_id"]]
                if len(replacement) != 1:
                    raise ValueError("split a referenced prerequisite only after refining its explicit resolution")
                resolution["task_id"] = replacement[0]
        for row in rows.values():
            for field in ("statement_dependencies", "proof_dependencies"):
                row[field] = remap(row.get(field, []))
            row["dependencies"] = sorted(set(row["statement_dependencies"]) | set(row["proof_dependencies"]))
            row["requirement_ids"] = sorted(req["id"] for req in requirements if row["id"] in req["tasks"])
        requirements = normalize_requirements(requirements, rows, source_refs(state))
        spec = normalize_spec(spec, source=formal_source(state), requirements=requirements, tasks=rows, allow_unresolved=True)
        nodes = normalize_informal_nodes(rows, requirements, spec, formal_source(state))
        if (not removed and not reopen_ids and requirements == formal["requirements"]
                and spec == formal["spec"] and nodes.keys() == tasks.keys()
                and all(all(task.get(field) == value for field, value in nodes[key].items())
                        for key, task in tasks.items())):
            return {"status": "noop", "revision": expected_revision, "affected_tasks": []}
        # Adding/correcting a proof-only graph edge does not change the adopted
        # Lean statement or its kernel proof. Re-review its correspondence, but
        # retain exact machine evidence; statement/meaning changes still reopen.
        def representation_meaning(task):
            return informal_interpretation_hash({**task, "proof_dependencies": []})
        proof_edges_changed = {key for key in nodes.keys() & tasks.keys()
                               if nodes[key].get("proof_dependencies") != tasks[key].get("proof_dependencies")}
        correspondence_affected.update(proof_edges_changed)
        affected = removed | reopen_ids | {key for key in nodes.keys() & tasks.keys()
                              if representation_meaning(nodes[key]) != representation_meaning(tasks[key])}
        affected = _invalidate_informal_tasks(state, affected, reason="informal graph refined") if affected else set()
        for key in removed:
            retired = tasks.pop(key)
            retired.update(status="superseded", replaced_by=replacement_map[key])
            state["retired_tasks"][key] = retired
        for key, node in nodes.items():
            previous = deepcopy(tasks.get(key, {}))
            tasks[key] = {**previous, **node, "description": node["informal_statement"],
                          "interpretation_sha256": informal_interpretation_hash(node)}
            if previous and any(previous.get(field) != node.get(field) for field in node):
                tasks[key].setdefault("interpretation_history", []).append({"author": author, "timestamp": time.time(),
                    "interpretation": {field: previous.get(field) for field in node_fields}})
            if not previous:
                tasks[key].update(revision=1, status="pending", accepted_candidate=None, outputs=[], lean_decl="", lean_file="",
                    representation={"status": "missing", "candidate_id": None},
                    verification={"status": "pending", "candidate_id": None},
                    faithfulness={"status": "unreviewed", "verdict_id": None})
        formal.update(requirements=requirements, spec=spec)
        formal["contract"].update(requirements=deepcopy(requirements), spec=deepcopy(spec),
                                  spec_sha256=digest(spec), obligation_ids=sorted(tasks))
        from .bump_migration import is_migration, refine
        if is_migration(formal["contract"]):
            refine(state, changes, previous_tasks=previous_tasks)
            _migration_task_hints_and_reservations(state, previous_tasks)
        for evidence_field, kind in (("external_declarations", "library"),
                                     ("prerequisite_declarations", "declaration")):
            names = {row["resolution"]["declaration"] for row in spec["prerequisites"]
                     if row["resolution"]["kind"] == kind}
            if evidence_field in formal["contract"] or names:
                formal["contract"][evidence_field] = {key: row for key, row in
                    formal["contract"].get(evidence_field, {}).items() if key in names}
        for task_id in _dependent_closure(tasks, correspondence_affected) & tasks.keys():
            task = tasks[task_id]
            task.setdefault("history", []).append({"timestamp": time.time(), "reason": "prerequisite resolution refined",
                                                    "faithfulness": deepcopy(task["faithfulness"])})
            task["faithfulness"] = {"status": "stale", "verdict_id": None}
        formal["contract"]["sha256"] = _contract_digest(formal["contract"])
        from .bump_representation import queue_representation_review
        for key in tasks:
            queue_representation_review(state, key)
        _invalidate_review(state)
        record = {"author": author, "timestamp": time.time(), "previous_revision": expected_revision,
                  "changes": deepcopy(changes), "affected_tasks": sorted(affected)}
        state["refinements"].append(record)
        _event(state, "chunks_refined", author=author, affected_tasks=sorted(affected),
               task_ids=sorted(changed_ids), replacements=deepcopy(replacements))
    return {"status": "refined", "revision": expected_revision + 1, "affected_tasks": sorted(affected)}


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
    from .bump_representation import current_representation_review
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


def repair_available_to(state: dict, author: str, task_id: str,
                        repair_id: str, input_sha256: str) -> bool:
    """Permission to repair one current input, never permission to accept it."""
    return _state_core.repair_available_to(_hooks, state, author, task_id, repair_id, input_sha256)


def _rejection_identity(state: dict, author: str, task_id: str) -> str | None:
    # Retain a participant's observed rejection after yielding releases its claim.
    # Otherwise detaching an assistant would itself appear to be new progress.
    return _state_core._rejection_identity(_hooks, state, author, task_id)


def _attempt_progress(state: dict, author: str, task_id: str) -> str:
    from .bump_files import reservations
    from .bump_representation import snapshot as representation_snapshot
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
    from . import bump_files

    cleanup = bump_files.normalize_cleanup(obsolete_files)
    paths = bump_files.normalize_paths(changed_paths or [])
    deletions = bump_files.normalize_paths(deleted_paths or [])
    if stage not in {"representation", "complete"}:
        raise ValueError("candidate stage must be representation or complete")
    normalized_outputs = normalize_outputs(outputs) if outputs is not None else None
    commit_sha = commit_sha.casefold()
    if not _FULL_SHA_RE.fullmatch(commit_sha):
        raise ValueError("commit_sha must be a full 40-character commit")
    if not _FULL_SHA_RE.fullmatch(base_main_sha.casefold()):
        raise ValueError("base_main_sha must be a full 40-character commit")
    if not _ARTIFACT_SHA_RE.fullmatch(diff_sha256):
        raise ValueError("diff_sha256 must be a full SHA-256")
    with transaction(forum_dir) as state:
        if state["phase"] != "formalizing":
            raise ValueError("formal candidates can only be submitted during formalizing")
        task = state["formal_tasks"].get(task_id)
        if not task or task.get("status") == "complete":
            raise ValueError("formal task is unknown or already complete")
        bindings = normalized_outputs if normalized_outputs is not None else deepcopy(task.get("outputs", []))
        contract = state["formalization"].get("contract") or {}
        if (contract.get("version") == 3 and not bindings
                and task.get("migration", {}).get("kind") != "command"):
            raise ValueError("a first candidate requires its declaration/file outputs")
        strategy = state["strategies"].get(strategy_id)
        if (
            not strategy
            or strategy.get("phase") != "formalizing"
            or strategy.get("target") != task_id
            or not strategy_is_current(state, strategy)
        ):
            raise ValueError("candidate strategy does not target this formal task/revision")
        if strategy.get("status") not in {"claimed", "paused"}:
            raise ValueError("candidate strategy is no longer active")
        if not participates(strategy, author):
            raise ValueError("candidate author does not own or assist the strategy")
        for existing in state["formal_candidates"].values():
            if (
                existing.get("task_id") == task_id
                and candidate_is_current(state, existing)
                and existing.get("status") in {"submitted", "merging"}
            ):
                if (
                    existing.get("strategy_id") == strategy_id
                    and author_key(existing.get("author")) == author_key(author)
                    and existing.get("commit_sha") == commit_sha
                    and existing.get("base_main_sha") == base_main_sha.casefold()
                    and existing.get("diff_sha256") == diff_sha256
                    and existing.get("stage", "complete") == stage
                    and existing.get("outputs", []) == bindings
                    and existing.get("obsolete_files", []) == cleanup
                ):
                    return {"status": "submitted", "candidate": existing, "idempotent": True}
                return {"status": "conflict", "candidate": existing}
        if strategy.get("status") != "claimed" or task.get("status") != "pending":
            raise ValueError("formal strategy/task is not accepting a new candidate")
        if submission_context is not None and submission_context != _manifest_repair_context(state, task_id):
            return {"status": "retry", "task_id": task_id,
                    "next_action": "Accepted state changed after preflight; refresh and retry the preserved source."}
        if supersedes and supersedes not in state["formal_candidates"]:
            raise ValueError(f"unknown superseded candidate '{supersedes}'")
        if contract.get("version") == 3:
            blockers = submission_blockers(state, task_id, stage, outputs=bindings)
            if blockers:
                repair = _record_manifest_repair(state, task_id, blockers, origin="preflight")
                return {"status": "blocked", "task_id": task_id, "commit_sha": commit_sha,
                        "blockers": blockers, "repair": repair, "error": "; ".join(row["message"] for row in blockers),
                        "next_action": "Correct the listed evidence or explicitly refine changed representations; preserve "
                                       "the existing proof. No candidate, build, or review interrupt was queued."}
        files = {"task_id": task_id, "outputs": bindings, "changed_paths": paths, "deleted_paths": deletions,
                 "obsolete_files": cleanup}
        blockers = bump_files.validate_candidate_files(state, files)
        if blockers:
            return {"status": "blocked", "task_id": task_id, "commit_sha": commit_sha,
                    "blockers": blockers, "error": "; ".join(row["message"] for row in blockers)}
        if inventory_observation is not None:
            if inventory_observation.get("state_context") != failure_state_context(state):
                return {"status": "retry", "task_id": task_id,
                        "next_action": "Accepted state changed during submission; refresh and retry."}
            blockers = bump_files.inventory_blockers(bindings, inventory_observation["project_declarations"])
            if blockers:
                for blocker in blockers:
                    blocker["task_ids"] = [task_id]
                return {"status": "blocked", "task_id": task_id, "commit_sha": commit_sha,
                        "blockers": blockers, "error": "; ".join(row["message"] for row in blockers)}
        proposal = {"task_id": task_id, "task_revision": task["revision"],
                    "solution_sha256": formal_source(state).get("sha256"),
                    "base_main_sha": base_main_sha.casefold(), "diff_sha256": diff_sha256,
                    "stage": stage, "outputs": bindings, "obsolete_files": cleanup}
        if failure_observation is not None:
            if any(failure_observation.get(key) != value for key, value in failure_state_context(state).items()):
                return {"status": "retry", "task_id": task_id,
                        "next_action": "Accepted state changed during submission; refresh the brief and retry."}
            existing = matching_failed_candidate(state, proposal, failure_observation)
            if existing is not None:
                return {"status": "unchanged_failed", "candidate": deepcopy(existing),
                        "blockers": deepcopy(existing["blockers"]), "error": existing.get("error", ""),
                        "next_action": "Resolve the listed blockers before resubmitting these unchanged inputs. "
                                       "Publish a precise blocker and yield the attempt when no repair is available."}
        # This observation is computed by the server from immutable Git trees,
        # never supplied by an MCP caller. Recheck it under the existing state
        # lock before suppressing a submission; do not acquire the merge lock
        # here (finalization already owns the author lock).
        if stage == "representation" and representation_observation is not None:
            if representation_observation != _representation_submission_context(state, task_id):
                return {
                    "status": "retry", "task_id": task_id,
                    "next_action": "Accepted state changed during submission; refresh the brief and retry.",
                }
            representation = task.get("representation", {})
            adopted = state["formal_candidates"].get(representation.get("candidate_id"), {})
            if (representation.get("status") == "adopted"
                    and bindings == task.get("outputs", [])
                    and adopted.get("task_id") == task_id
                    and adopted.get("status") == "merged"
                    and candidate_is_current(state, adopted)):
                return {
                    "status": "already_adopted", "task_id": task_id,
                    "candidate_id": adopted["candidate_id"],
                    "next_action": (
                        "This representation is adopted but its targeted review is not aligned yet. "
                        "Refresh bump_task; do not resubmit unchanged statements or begin dependent work."
                        if not interface_available(state, task) else
                        "This representation is already adopted. Continue the proof and submit "
                        "stage='complete', or yield_task if blocked. Do not resubmit unchanged "
                        "statements; explicitly refine the node if its representation is incorrect."
                    ),
                }
        for existing in state["formal_candidates"].values():
            if (
                existing.get("status") == "failed"
                and existing.get("failure_kind") == "merge_conflict"
                and candidate_is_current(state, existing)
                and existing.get("task_id") == task_id
                and existing.get("failure_main_sha")
                and existing["failure_main_sha"] == state["formalization"]["main_sha"]
                and existing.get("base_main_sha") == base_main_sha.casefold()
                and existing.get("diff_sha256") == diff_sha256
                and existing.get("stage", "complete") == stage
                and existing.get("outputs", []) == bindings
                and existing.get("obsolete_files", []) == cleanup
            ):
                return {
                    "status": "unchanged_failed",
                    "candidate": existing,
                    "error": existing.get("error", ""),
                    "next_action": "Synchronize accepted main and resolve the conflict before resubmitting.",
                }
        candidate_id = _id("formal")
        candidate = {
            "candidate_id": candidate_id,
            "task_id": task_id,
            "strategy_id": strategy_id,
            "author": author,
            "commit_sha": commit_sha,
            "base_main_sha": base_main_sha.casefold(),
            "diff_sha256": diff_sha256,
            "solution_candidate": state["formalization"]["solution_candidate"],
            "solution_sha256": state["formalization"]["solution_sha256"],
            "formalization_revision": state["formalization"]["revision"],
            "task_revision": task["revision"],
            "stage": stage,
            "outputs": bindings,
            "changed_paths": paths,
            "deleted_paths": deletions,
            "obsolete_files": cleanup,
            "source_components": list(task.get("source_components", [])),
            "notes": _text(notes, "notes", 2000, required=False),
            "supersedes": supersedes or None,
            "status": "submitted",
            "created_at": time.time(),
        }
        state["formal_candidates"][candidate_id] = candidate
        _clear_manifest_repairs(state, task_id)
        bump_files.record_candidate_reservations(state, candidate)
        task["status"] = "candidate_pending"
        for item in state["strategies"].values():
            if item.get("phase") == "formalizing" and item.get("target") == task_id and item.get("status") in _ACTIVE_STRATEGIES:
                item["paused_from"] = item["status"]
                item["status"] = "paused"
        _event(state, "formal_candidate_submitted", candidate_id=candidate_id,
               task_id=task_id, author=author)
    return {"status": "submitted", "candidate": candidate}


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
    with transaction(forum_dir) as state:
        from .bump_migration import require_task_identities
        require_task_identities(state)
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
            from .bump_contract import policy_hash
            if verification.get("policy_sha256") != policy_hash():
                raise ValueError("successful merge requires verification under the current policy")
            incremental = current_contract.get("version") == 3
            from .bump_migration import is_migration
            provisional = is_migration(current_contract) and verification.get("mode") == "diagnostic_repair"
            if provisional and (verification.get("native_pending") is not True
                                or candidate.get("stage", "complete") != "complete"):
                raise ValueError("declaration repair must explicitly retain pending native verification")
            if incremental:
                from .bump_contract import adopted_output_records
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
                if ((not bindings and task.get("migration", {}).get("kind") != "command")
                        or bindings != candidate["outputs"]):
                    raise ValueError("candidate outputs differ from the verified task binding")
                if candidate.get("stage", "complete") == "complete" and not provisional:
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
            task["verification"] = {"status": "provisional" if provisional else "pending" if representation_only else "verified",
                                    "candidate_id": None if representation_only else candidate_id,
                                    "verified_targets": deepcopy(verification.get("verified_targets", {}))}
            if provisional:
                task["verification"].update(mode="diagnostic_repair", native_pending=True)
                task["migration_native_status"] = "pending"
                task["migration"].pop("critic_reopen", None)
            task["faithfulness"] = {"status": "unreviewed", "verdict_id": None}
            state["formalization"]["main_sha"] = main_sha.casefold()
            from .bump_representation import queue_representation_review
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


def all_formal_tasks_complete(state: dict) -> bool:
    tasks = state.get("formal_tasks", {})
    from .bump_migration import is_migration
    return (bool(tasks) or is_migration(state.get("formalization", {}).get("contract") or {})) and all(
        task.get("status") == "complete" for task in tasks.values())


def record_round_end(forum_dir: Path, *, blocked_launches: dict,
                     activity: dict | None = None) -> dict:
    """Controller-only record after workers and candidate integration have drained."""
    return _state_core.record_round_end(
        _hooks, forum_dir, blocked_launches=blocked_launches, activity=activity,
    )


def _validate_snapshot_binding(state: dict, report: dict, *, require_passed: bool) -> None:
    from .bump_contract import policy_hash
    from .bump_representation import snapshot as representation_snapshot
    formal = state["formalization"]
    contract = formal.get("contract")
    from .bump_migration import is_migration, validate_native_snapshot
    migration = is_migration(contract or {})
    if not isinstance(contract, dict) or not formal.get("requirements"):
        raise ValueError("formalization is missing its immutable contract or requirements; re-chunk it")
    if require_passed or state.get("project_baseline") is not None:
        from .bump_contract import _baseline_matches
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
    if require_passed and not migration and any(not interface_available(state, task) for task in state["formal_tasks"].values()):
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
    if not migration and set(contract.get("targets", {})) != set(expected_declarations):
        raise ValueError("formalization contract does not match the formal tasks")
    if require_passed and not all_formal_tasks_complete(state):
        raise ValueError("review requires all formal tasks to be complete")
    if migration:
        # Provisional declaration merges are never final native evidence. The
        # final review must independently cover every original obligation.
        if require_passed:
            validate_native_snapshot(state, report)
        return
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


def complete_critic_review(forum_dir: Path, snapshot_id: str, verdict_id: str) -> dict:
    """CAS approval after the controller rechecks source bytes under the merge lock."""
    return _state_core.complete_critic_review(_hooks, forum_dir, snapshot_id, verdict_id)
