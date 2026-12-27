"""Process Forum requests with the state and tools of the active pipeline."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field


def _formal_root(hooks, pipeline) -> Path:
    """Return the configured project root."""
    if hooks.PROJECT_ROOT is None:
        raise ValueError(f'{pipeline} Forum requires a configured project root')
    return hooks.PROJECT_ROOT


def _author(author: str) -> str:
    """Strip and validate the author name."""
    value = str(author or "").strip()
    if not value:
        raise ValueError("author is required")
    bound = os.getenv("UNITY_AGENT_NAME", "").strip()
    if bound and value.casefold() != bound.casefold():
        raise ValueError(f"this worker is bound to author '{bound}'")
    return bound or value


def _ensure_thread(hooks, pipeline_title, thread_id: str) -> str:
    """Create the Forum discussion thread for the given ID."""
    tid = hooks._thread_id(thread_id)
    hooks.discussion.forum_create_thread(tid, f"{pipeline_title}: {thread_id or 'Global'}")
    return tid


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run a git command in the given directory and return the completed process."""
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False,
    )
    if check and result.returncode:
        raise ValueError(
            result.stderr.strip() or result.stdout.strip()
            or f"git {' '.join(args)} failed with exit code {result.returncode}"
        )
    return result


@contextmanager
def _finalization_lock(hooks, pipeline, author: str):
    """Hold an exclusive file lock for one author during the context."""
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", author)
    path = hooks.FORUM_DIR / f"{pipeline}-finalize-{safe}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def _merge_lock(hooks):
    """Hold the exclusive main merge lock during the context."""
    path = hooks._root() / ".unity" / "forum" / "merge.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def _try_merge_lock(hooks):
    """Try to get the main merge lock without waiting."""
    path = hooks._root() / ".unity" / "forum" / "merge.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _submit_formal_commit(
    hooks, cache_api, file_api, contract_api, state_api,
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

    """Submit an agent commit as a formal candidate for a task."""
    if submission_context is None:
        preflight = state_api.preflight_formal_submission(
            hooks.FORUM_DIR, strategy_id, author, task_id, stage=stage, outputs=outputs,
        )
        if preflight["status"] == "ok":
            submission_context = preflight["context"]
        elif preflight["status"] != "conflict":
            return preflight
        # A committed retry has no worktree side effects. Let the state layer
        # identify its exact existing candidate before enforcing mutable gates.
    resolved = hooks.worktree.verify_candidate_commit(
        hooks._root(), author, commit_sha, allow_unchanged=True,
    )
    base = hooks._git(hooks._root(), "merge-base", resolved, hooks.worktree.main_commit(hooks._root())).stdout.strip()
    diff = hooks._git(
        hooks._root(), "diff", "--no-ext-diff", "--no-textconv",
        "--binary", "--full-index", base, resolved,
    ).stdout
    diff_sha = hashlib.sha256(diff.encode()).hexdigest()
    actual_paths = file_api.immutable_git_paths(hooks._root(), base, resolved)
    representation_observation = None
    if stage == "representation":
        state = state_api.load_state(hooks.FORUM_DIR)
        task = state.get("formal_tasks", {}).get(task_id, {})
        if task.get("representation", {}).get("status") == "adopted":
            observed = state_api._representation_submission_context(state, task_id)
            accepted_main = observed["main_sha"]
            if accepted_main and re.fullmatch(r"[0-9a-f]{40}", accepted_main):
                # Compare all tracked files, not only outputs: an unchanged
                # target file may import a helper that the candidate changed.
                candidate_tree = hooks._git(hooks._root(), "rev-parse", "--verify", f"{resolved}^{{tree}}").stdout.strip()
                accepted_tree = hooks._git(hooks._root(), "rev-parse", "--verify", f"{accepted_main}^{{tree}}").stdout.strip()
                if candidate_tree == accepted_tree:
                    representation_observation = observed
    # Normal submissions do not fingerprint dependencies just for a cache lookup.
    # Only a prior deterministic rejection justifies that read. Acquire main
    # nonblockingly: sync uses merge -> author locks, and this caller owns author.
    state = state_api.load_state(hooks.FORUM_DIR)
    retry = any(item.get("task_id") == task_id
                and item.get("status") == "failed"
                and item.get("failure_context", {}).get("cacheable")
                and state_api.candidate_is_current(state, item)
                for item in state.get("formal_candidates", {}).values())
    bindings = hooks.normalize_outputs(outputs) if outputs is not None else state.get("formal_tasks", {}).get(task_id, {}).get("outputs", [])
    receipt, inventory = None, []
    policy_sha = contract_api.policy_hash()
    for item in state.get("formal_candidates", {}).values():
        checked = item.get("verification") or {}
        if (checked.get("status") != "passed" or not checked.get("inventory_artifact")
                or checked.get("policy_sha256") != policy_sha
                or checked.get("source_identity", {}).get("main_sha")
                != state.get("formalization", {}).get("main_sha")):
            continue
        names = file_api.checked_inventory(hooks._artifacts_dir(), checked)
        if names and file_api.inventory_blockers(bindings, names):
            receipt, inventory = checked, names
            break
    with (hooks._try_merge_lock() if retry or receipt else nullcontext(False)) as locked:
        observation = None
        inventory_observation = None
        if locked:
            state = state_api.load_state(hooks.FORUM_DIR)
            try:
                if retry:
                    observation = contract_api.observe_failure_inputs(
                        hooks._root(), state["formalization"].get("contract") or {},
                    )
                if (receipt and receipt["source_identity"]["main_sha"] == state["formalization"].get("main_sha")
                        and hooks._git(hooks._root(), "rev-parse", f"{resolved}^{{tree}}").stdout.strip()
                        == hooks._git(hooks._root(), "rev-parse", f"{receipt['source_identity']['main_sha']}^{{tree}}").stdout.strip()
                        and contract_api.source_identity(hooks._root()) == receipt["source_identity"]
                        and cache_api.compiled_receipt_current(hooks._root(), receipt.get("compiled_receipt"))):
                    inventory_observation = {
                        "state_context": state_api.failure_state_context(state),
                        "project_declarations": inventory,
                    }
            except (OSError, ValueError):
                pass  # An unavailable cache observation never establishes rejection.
        result = state_api.submit_formal_candidate(
            hooks.FORUM_DIR, strategy_id, author, task_id, resolved, base, diff_sha,
            notes=notes, supersedes=supersedes, stage=stage, outputs=outputs,
            representation_observation=representation_observation,
            failure_observation=observation,
            inventory_observation=inventory_observation,
            submission_context=submission_context,
            obsolete_files=obsolete_files, **actual_paths,
        )
    if result["status"] == "submitted" and not result.get("idempotent"):
        candidate = result["candidate"]
        hooks._mirror(author, f"FORMAL CANDIDATE {candidate['candidate_id']}",
                f"task {task_id}, commit {resolved}, diff SHA-256 {diff_sha}", task_id)
    return result


def read_metrics(state_api, pipeline, forum_dir: Path, project_root: Path) -> dict:
    """Summarize run metrics from state events and the run log."""
    state = state_api.load_state(forum_dir)
    events = state.get("events", [])
    first_by_kind: dict[str, float] = {}
    counts: dict[str, int] = {}
    for event in events:
        kind = str(event.get("kind") or "")
        counts[kind] = counts.get(kind, 0) + 1
        if kind and kind not in first_by_kind:
            first_by_kind[kind] = float(event.get("timestamp") or 0)
    runs = []
    run_log = project_root / ".unity" / "logs" / "run.jsonl"
    if run_log.exists():
        for line in run_log.read_text(errors="replace").splitlines()[-5000:]:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            context = row.get("context") or {}
            if context.get("command") == pipeline and context.get("run_id") == state.get("run_id"):
                runs.append(row)
    by_phase: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    by_task: dict[str, dict] = {}
    for row in runs:
        context = row.get("context") or {}
        phase = context.get("phase") or "unknown"
        model = row.get("model") or "unknown"
        usage = row.get("usage") or {}
        task_key = context.get("task_id") or f"role:{context.get('role') or phase}"
        for key, bucket_key in ((phase, by_phase), (model, by_model), (task_key, by_task)):
            bucket = bucket_key.setdefault(key, {
                "turns": 0, "seconds": 0.0, "cost_usd": 0.0,
                "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
            })
            bucket["turns"] += 1
            bucket["seconds"] += float(row.get("seconds") or 0)
            bucket["cost_usd"] += float(row.get("cost_usd") or 0)
            for token_key in ("input_tokens", "output_tokens", "total_tokens"):
                bucket[token_key] += int(usage.get(token_key) or 0)
    started = first_by_kind.get("solve_initialized" if pipeline == "solve" else "supplied_source_bound", 0)
    submitted = first_by_kind.get("formal_candidate_submitted", 0)
    accepted = first_by_kind.get("formal_candidate_merged", 0)
    completed = max((
        float(event.get("timestamp") or 0) for event in events
        if event.get("kind") == "critic_review_completed"
    ), default=0)
    repair_records = list(state.get("manifest_repairs", {}).values())
    repair_counts: dict[str, int] = {}
    repair_attempt_counts: dict[str, int] = {}
    repair_timestamps = []
    current_repairs = {row["repair_id"] for row in state_api.current_manifest_repairs(state)}
    for repair in repair_records:
        status = str(repair.get("status") or "unknown")
        repair_counts[status] = repair_counts.get(status, 0) + 1
        attempts = repair.get("attempts", [])
        for attempt in attempts:
            outcome = str(attempt.get("status") or "unknown")
            repair_attempt_counts[outcome] = repair_attempt_counts.get(outcome, 0) + 1
        created = repair.get("created_at")
        finished = repair.get("resolved_at")
        if finished is None:
            finished = repair.get("exhausted_at")
        latency = (round(finished - created, 3)
                   if isinstance(created, (int, float)) and isinstance(finished, (int, float))
                   and finished >= created else None)
        repair_timestamps.append({
            "repair_id": repair.get("repair_id"), "task_id": repair.get("task_id"),
            "kind": repair.get("kind"), "status": repair.get("status"),
            "is_current": repair.get("repair_id") in current_repairs,
            "diagnostic_latency_seconds": latency,
            "created_at": repair.get("created_at"),
            "resolved_at": repair.get("resolved_at"),
            "exhausted_at": repair.get("exhausted_at"),
            "attempts": [{key: attempt.get(key) for key in
                          ("author", "status", "started_at", "finished_at")}
                         for attempt in attempts],
        })
    return {
        "run_id": state.get("run_id"),
        "phase": state.get("phase"),
        "event_counts": counts,
        "worker_turns": len(runs),
        "worker_seconds": round(sum(float(row.get("seconds") or 0) for row in runs), 1),
        "cost_usd": round(sum(float(row.get("cost_usd") or 0) for row in runs), 6),
        "time_to_first_candidate_seconds": round(submitted - started, 3) if submitted and started else None,
        "candidate_review_seconds": round(accepted - submitted, 3) if accepted and submitted else None,
        "post_candidate_seconds": round(completed - submitted, 3) if completed and submitted else None,
        "by_phase": by_phase,
        "by_model": by_model,
        "by_task": by_task,
        "manifest_repairs": {
            "total": len(repair_records), "by_status": repair_counts,
            "attempts_by_status": repair_attempt_counts,
            "records": repair_timestamps,
        },
    }


def _task_focus(hooks, state_api, pipeline_upper, state: dict, author: str, task_id: str = "") -> tuple[set[str], set[str]]:
    """Find the tasks that the author works on and their prerequisites."""
    tasks = state.get("formal_tasks", {})
    assigned = task_id or os.getenv(f'UNITY_{pipeline_upper}_TASK_ID', "")
    if assigned and assigned not in tasks:
        raise ValueError(f"unknown task '{assigned}'")
    focus = {assigned} if assigned else {
        item["target"] for item in state.get("strategies", {}).values()
        if item.get("target") in tasks and item.get("status") in {"claimed", "paused"}
        and state_api.participates(item, author)
        and state_api.strategy_is_current(state, item)
    }
    return focus, hooks._related_tasks(state, focus)


def _related_tasks(state: dict, task_ids: set[str]) -> set[str]:
    """Return the given tasks with all their transitive dependencies."""
    tasks = {**state.get("retired_tasks", {}), **state.get("formal_tasks", {})}
    related = set(task_ids)
    while True:
        dependencies = {
            dependency for target in related
            for dependency in tasks.get(target, {}).get("dependencies", [])
            if dependency in tasks
        }
        if dependencies <= related:
            return related
        related |= dependencies


def _finding_view(state: dict, finding: dict) -> dict:
    """Return a copy of the finding."""
    view = dict(finding)
    context = finding.get("code_context")
    if not isinstance(context, dict) or not context:
        return view  # Legacy findings have no observed code context to compare.
    source = state.get("input_source") or {}
    task_id = context.get("task_id")
    task = state.get("formal_tasks", {}).get(task_id)
    current = {
        "run_id": state.get("run_id"), "source_candidate": source.get("candidate_id"),
        "source_sha256": source.get("sha256"), "task_id": finding.get("target") or "",
        "task_revision": task.get("revision") if task else None,
    }
    if ((task_id and not task)
            or any(value != current[key] for key, value in context.items() if key in current)):
        view["context_status"] = "potentially stale"
    return view


def _relevant_findings(hooks, state: dict, related: set[str]) -> list[dict]:
    """Return active findings for the related tasks and global findings."""
    findings = [
        hooks._finding_view(state, item) for item in state.get("findings", {}).values()
        if item.get("status") == "active"
        and (not related or item.get("target") in related | {"", None})
    ]
    findings.sort(key=lambda item: (
        bool(item.get("code_artifacts")), item.get("target") in related,
        item.get("context_status") != "potentially stale", bool(item.get("declarations")),
        item.get("confidence") or 0, item.get("created_at") or 0,
    ), reverse=True)
    return findings


def _verified_dependency_outputs(state_api, state: dict, task_ids: set[str]) -> list[dict]:
    """List outputs of complete tasks that the controller verified with a current merged candidate."""
    contract = state.get("formalization", {}).get("contract") or {}
    results = []
    for task_id in sorted(task_ids):
        task = state.get("formal_tasks", {}).get(task_id, {})
        verification = task.get("verification") or {}
        candidate_id = task.get("accepted_candidate")
        candidate = state.get("formal_candidates", {}).get(candidate_id, {})
        receipt = candidate.get("verification") or {}
        outputs = task.get("outputs") or ([
            {"declaration": task["lean_decl"], "file": task["lean_file"]}
        ] if task.get("lean_decl") and task.get("lean_file") else [])
        if (task.get("status") != "complete" or verification.get("status") != "verified"
                or not candidate_id or verification.get("candidate_id") != candidate_id
                or candidate.get("status") != "merged" or candidate.get("task_id") != task_id
                or candidate.get("stage", "complete") != "complete"
                or not state_api.candidate_is_current(state, candidate)
                or receipt.get("status") != "passed" or not outputs or not contract):
            continue
        if contract.get("version") == 3:
            targets = contract.get("targets", {})
            if (contract.get("bindings", {}).get(task_id) != outputs
                    or candidate.get("outputs") != outputs
                    or any(not targets.get(row["declaration"], {}).get("fingerprint")
                           or receipt.get("verified_targets", {}).get(row["declaration"])
                           != targets[row["declaration"]]["fingerprint"] for row in outputs)):
                continue
        elif receipt.get("contract_sha256") != contract.get("sha256"):
            revalidation = task.get("revalidation") or {}
            if (revalidation.get("status") != "passed"
                    or revalidation.get("contract_sha256") != contract.get("sha256")
                    or task_id not in revalidation.get("task_ids", [])):
                continue
        results.append({
            "task_id": task_id, "candidate_id": candidate_id, "outputs": outputs,
            "main_sha": candidate.get("main_sha"),
            "verification_artifact": receipt.get("artifact_id"),
            "build_artifact": (candidate.get("build") or {}).get("artifact_id"),
        })
    return results


def _detail(hooks, pipeline, payload: dict, source: str) -> str:
    """Store the payload as compacted JSON text in an artifact."""
    compacted = hooks.artifacts.compact_text(
        hooks._artifacts_dir(), json.dumps(payload, sort_keys=True),
        kind=f'{pipeline}_detail', producer="Unity", source=source,
    )
    return hooks.artifacts.format_compacted(compacted)


def _requirement_spec(hooks, state: dict, requirements: list[dict]) -> dict:
    """Select the spec anchors, arguments, prerequisites and source repairs that the given
    requirements need.
    """
    spec = hooks._spec(state)
    requirement_ids = {item["id"] for item in requirements}
    task_ids = {target for item in requirements for target in item.get("tasks", [])}
    arguments = [item for item in spec.get("arguments", [])
                 if item.get("requirement_id") in requirement_ids]
    prerequisite_ids = {key for item in arguments for key in item.get("prerequisites", [])}
    prerequisites = [item for item in spec.get("prerequisites", [])
                     if item.get("id") in prerequisite_ids
                     or task_ids.intersection(item.get("needed_by", []))]
    anchor_ids = {key for item in requirements + arguments + prerequisites
                  for key in item.get("anchor_ids", [])}
    repair_ids = {key for item in arguments for key in item.get("repair_ids", [])}
    return {
        "anchors": [item for item in spec.get("anchors", []) if item["id"] in anchor_ids],
        "arguments": arguments, "prerequisites": prerequisites,
        "source_repairs": [item for key, item in state.get("source_repairs", {}).items()
                           if key in repair_ids],
    }


def verification_blockers(state_api, state: dict, task_id: str = "") -> list[dict]:
    """Collect deterministic blockers from the latest failed current candidate of each task."""
    formal = state.get("formalization", {})
    contract = formal.get("contract") or {}
    if contract.get("version") != 3:
        return []
    rows = []
    # Keep exact rejection evidence only for the current task/contract/main.
    # Its repair can concern another task, but it is not a new dependency edge.
    latest = {}
    for candidate in state.get("formal_candidates", {}).values():
        if not state_api.candidate_is_current(state, candidate):
            continue
        target = candidate.get("task_id")
        if task_id and target != task_id:
            continue
        if candidate.get("updated_at", 0) >= latest.get(target, {}).get("updated_at", 0):
            latest[target] = candidate
    for candidate in latest.values():
        context = candidate.get("failure_context") or {}
        if (candidate.get("status") != "failed"
                or context.get("main_sha") != formal.get("main_sha")
                or context.get("contract_sha256") != contract.get("sha256")):
            continue
        rows.extend({**row, "candidate_id": candidate["candidate_id"]}
                    for row in candidate.get("blockers", []))
    seen, result = set(), []
    for row in rows:
        identity = (row.get("code"), row.get("prerequisite_id"),
                    tuple(row.get("task_ids", [])), row.get("message"))
        if identity not in seen:
            seen.add(identity)
            result.append(row)
    return result


def global_completion_requirements(contract_api, state: dict) -> list[dict]:
    """Return the final prerequisite blockers for the current completed tasks."""
    contract = state.get("formalization", {}).get("contract") or {}
    if contract.get("version") != 3:
        return []
    completed = {key for key, task in state.get("formal_tasks", {}).items()
                 if task.get("status") == "complete"}
    return [{**row, "scope": "global_completion"} for row in
            contract_api.prerequisite_blockers(contract, completed=completed, final=True)]


def task_readiness(state_api, state: dict, task_id: str) -> dict:
    """Report if a task is runnable and the status of its statement and proof dependencies."""
    task = state.get("formal_tasks", {}).get(task_id, {})
    def dependencies(kind):
        return [{"task_id": key,
                 "interface_available": state_api.interface_available(state, key),
                 "proof_complete": state.get("formal_tasks", {}).get(key, {}).get("status") == "complete"}
                for key in task.get(kind, task.get("dependencies", []) if kind == "statement_dependencies" else [])]
    return {"runnable": state_api.task_ready(state, task),
            "statement_dependencies": dependencies("statement_dependencies"),
            "proof_dependencies": dependencies("proof_dependencies")}


def requirements(hooks, state_api, offset: int = 0, limit: int = 20) -> str:
    """Return one page of the requirements ledger as compact detail text."""
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be from 1 through 100")
    state = state_api.load_state(hooks.FORUM_DIR)
    formal = state["formalization"]
    rows = sorted(formal.get("requirements", []), key=lambda item: item["id"])
    end = min(len(rows), offset + limit)
    spec = hooks._spec(state)
    scope = spec.get("scope", {})
    scope_ids = set(scope.get("targets", [])) | set(scope.get("references", []))
    scope_ids.update(key for item in scope.get("excluded", []) for key in item.get("anchor_ids", []))
    return hooks._detail({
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
        "remaining_global_requirements": hooks.global_completion_requirements(state) if offset == 0 else [],
        **hooks._requirement_spec(state, rows[offset:end]),
    }, "requirements")


def task_detail(hooks, state_api, review_api, file_api, task_id: str) -> str:
    """Return the requirements, references and evidence for an active or retired task."""
    state = state_api.load_state(hooks.FORUM_DIR)
    tasks = state.get("formal_tasks", {})
    task = tasks.get(task_id) or state.get("retired_tasks", {}).get(task_id)
    if task is None:
        raise ValueError(f"unknown task '{task_id}'")
    requirements = [
        item for item in state["formalization"].get("requirements", [])
        if task_id in item["tasks"]
    ]
    source_ids = {
        ref for item in requirements for ref in item.get("source_components", [])
    } | set(task.get("source_components", []))
    spec = hooks._requirement_spec(state, requirements)
    source_ids.update(item["source_ref"] for item in spec["anchors"])
    related = hooks._related_tasks(state, {task_id})
    return hooks._detail({
        "run_id": state.get("run_id"), "revision": state.get("revision"),
        "contract_sha256": (state["formalization"].get("contract") or {}).get("sha256"),
        "task": task, "assignment": state_api.assignment_view(state, task_id),
        "requirements": requirements,
        "verification_blockers": hooks.verification_blockers(state, task_id),
        "submission_blockers": state_api.submission_blockers(state, task_id)
            if task_id in tasks else [],
        "readiness": hooks.task_readiness(state, task_id),
        "remaining_global_requirements": hooks.global_completion_requirements(state),
        "representation_review": review_api.current_representation_review(state, task_id),
        "manifest_repairs": [row for row in state_api.current_manifest_repairs(state)
                             if row.get("task_id") == task_id],
        **({} if hooks.PIPELINE == "solve" else {
            "critic_feedback": state_api.critic_feedback_for_task(state, task_id),
        }),
        "file_reservations": {path: row for path, row in file_api.reservations(state).items()
                              if task_id in {row["owner_task"], *row["shared_with"]}},
        "source_refs": [
            ref for ref in (
                state_api.formal_source(state) if hooks.PIPELINE == "solve" else state.get("input_source") or {}
            ).get("source_refs", [])
            if ref["ref_id"] in source_ids
        ],
        **spec,
        "dependencies": [tasks.get(dep, state.get("retired_tasks", {}).get(dep, {"task_id": dep}))
                         for dep in task.get("dependencies", [])],
        "candidates": [
            item for item in state.get("formal_candidates", {}).values()
            if item.get("task_id") == task_id
        ],
        "yielded_attempts": [
            {"author": author, **records[task_id]}
            for author, records in state.get("task_yields", {}).items()
            if task_id in records
        ],
        "checkpoints": [
            record for records in state.get("worktree_checkpoints", {}).values()
            if (record := records.get(task_id))
        ],
        "source_issues": [
            item for item in state.get("source_issues", {}).values()
            if not item.get("task_ids") or task_id in item["task_ids"]
        ],
        "findings": hooks._relevant_findings(state, related),
        "verified_dependency_outputs": hooks._verified_dependency_outputs(state, related - {task_id}),
    }, task_id)


def brief(hooks, file_api, review_api, state_api, pipeline, author: str, task_id: str = "") -> str:
    """Build a text brief of the run state for an author."""
    author = hooks._author(author)
    state = state_api.load_state(hooks.FORUM_DIR)
    formal = state["formalization"]
    source = state_api.formal_source(state) if pipeline == "solve" else state.get("input_source") or {}
    focus, related = hooks._task_focus(state, author, task_id)
    review_phase = hooks.PROFILE == "critic" or state.get("phase") == "critic"
    if review_phase:
        focus, related = set(), set()  # Critic coverage is never task-filtered.
    tasks = state.get("formal_tasks", {})
    issues = [item for item in state.get("source_issues", {}).values()
              if item.get("status") != "resolved"]
    requests = list(state.get("replan_requests", {}).values())
    queued = [item for item in requests if item.get("status") == "queued"]
    lines = [
        f"{pipeline.upper()} RUN {state.get('run_id') or 'uninitialized'}",
        f"Phase: {state.get('phase', 'chunking')}; state revision: {state.get('revision', 0)}",
        f"Problem SHA-256: {state.get('problem_sha256') or 'unavailable'}",
    ]
    if pipeline == "solve":
        lines.extend([
            f"Accepted paper snapshot: {source.get('candidate_id')}; SHA-256: {source.get('sha256')}",
            f"Solution gate: {state.get('solution', {}).get('status')} "
            f"(revision {state.get('solution', {}).get('revision')}); original problem: .unity/UNITY.md",
        ])
    else:
        lines.append(f"Supplied source snapshot: {source.get('candidate_id')}; SHA-256: {source.get('sha256')}")
    lines.extend([
        f"Formalization gate: {formal.get('status')} (revision {formal.get('revision')})",
        f"Global source issues not resolved: {len(issues)}; "
        f"pending replan requests: {len(queued)}",
    ])
    if pipeline == "bump":
        hooks._append_migration_brief(formal, lines)
    focus_id = next(iter(focus)) if len(focus) == 1 else ""
    blockers = hooks.verification_blockers(state, focus_id)
    preflight = state_api.submission_blockers(state, focus_id) if focus_id else []
    blocker_lines = []
    if blockers:
        blocker_lines.extend(["", f"LAST CHECKED CANDIDATE REJECTIONS ({len(blockers)}; showing up to 6)",
                      "These apply to the identified candidate, not every task. "
                      "A provider named in a rejection is not an additional dependency for unrelated work."])
        for row in blockers[:6]:
            blocker_lines.append(f"- {row.get('code')}: {row.get('prerequisite_id') or ''} "
                         f"tasks={','.join(row.get('task_ids', []))}: {row.get('message', '')[:240]}")
            blocker_lines.append(f"  Next: {row.get('required_action', '')[:240]}")
        blocker_lines.append(f'Exact rejection and source-accounting records: {pipeline}_task / {pipeline}_requirements.')
    if preflight:
        blocker_lines.extend(["", "APPLICABLE FINAL-SUBMISSION PREFLIGHT",
                              "These conditions would block this task's complete submission, not independent proof research."])
        for row in preflight[:6]:
            blocker_lines.append(f"- {row.get('code')}: {row.get('prerequisite_id')}: {row.get('message', '')[:240]}")
            blocker_lines.append(f"  Next: {row.get('required_action', '')[:240]}")
    if focus_id:
        readiness = hooks.task_readiness(state, focus_id)
        blocker_lines.extend(["", "DECLARED TASK DEPENDENCIES",
            "Statement dependencies: " + (", ".join(row["task_id"] for row in readiness["statement_dependencies"]) or "none"),
            "Proof dependencies: " + (", ".join(row["task_id"] for row in readiness["proof_dependencies"]) or "none"),
            "An unfinished global obligation or agent-reported obstacle does not add a dependency."])
    if not review_phase:
        lines.extend(blocker_lines)
    snapshot = formal.get("review_snapshot")
    snapshot_lines = ([
        f"Machine snapshot: {snapshot.get('snapshot_id')} "
        f"({'passed' if snapshot.get('passed') else 'failed'}); main {snapshot.get('main_sha')}",
        f"Machine evidence artifact: {snapshot.get('artifact_id')}; "
        "scaffold axiom lists are historical, not current verification.",
    ] if snapshot else [])
    if review_phase and snapshot:
        lines.extend(["", "CURRENT MACHINE SNAPSHOT", *snapshot_lines])
        snapshot_tasks = snapshot.get("task_statuses", {})
        accepted = snapshot.get("accepted_candidates", {})
        lines.append(f"SNAPSHOT TASK EVIDENCE (showing {min(10, len(snapshot_tasks))} of {len(snapshot_tasks)})")
        for target, status in list(snapshot_tasks.items())[:10]:
            lines.append(f"- {target}: status={status}; accepted_candidate={accepted.get(target) or 'none'}")
        snapshot_issues = snapshot.get("issues", [])
        lines.append(f"SNAPSHOT ISSUES (showing {min(5, len(snapshot_issues))} of {len(snapshot_issues)})")
        for issue in snapshot_issues[:5]:
            lines.append(f"- {issue[:240]}")
        lines.append(f'Global snapshot failure does not mean every task failed. Read the snapshot artifact and {pipeline}_task(task_id) for exact detail.')
    if review_phase:
        lines.extend(blocker_lines)  # Never truncate the critic's current snapshot behind repair prose.
    repairs = [row for row in state_api.current_manifest_repairs(state)
               if not related or row.get("task_id") in related]
    if repairs:
        lines.extend(["", "CURRENT MANIFEST/REPRESENTATION REPAIR REQUESTS — not acceptance evidence"])
        for row in repairs[:6]:
            lines.append(f"- {row['task_id']}: {row['kind']}; {row['status']}; "
                         f"repair {row['repair_id']}; attempts={len(row.get('attempts', []))}")
            for blocker in row.get("blockers", [])[:2]:
                lines.append(f"  {blocker.get('code')}: {blocker.get('message', '')[:240]}")
        lines.append(
            f'Read {pipeline}_task(task_id).manifest_repairs for exact scope and blockers; '
            'repair completion does not approve mathematical correspondence.'
        )
    reviews = [(key, review_api.current_representation_review(state, key))
               for key in tasks if not related or key in related]
    reviews = [(key, row) for key, row in reviews if row]
    if reviews:
        lines.extend(["", "CURRENT REPRESENTATION REVIEWS — source correspondence, not proof completion"])
        for key, row in reviews[:6]:
            lines.append(f"- {key}: {row['status']}; input {row['input_sha256'][:12]}; "
                         f"{pipeline}_task('{key}') for exact evidence")
    if focus:
        lines.extend(["", "YOUR ASSIGNED/CLAIMED TASKS"])
        for target in sorted(focus):
            task = tasks[target]
            lines.append(f"- {target} [{task.get('status')}]: {task.get('title') or task.get('lean_decl')} "
                         f"{task.get('description', '')[:220]}")
        lines.append(f'Exact requirements, source citations and evidence: {pipeline}_task(task_id).')
        owned_files = [(path, row) for path, row in file_api.reservations(state).items()
                       if focus.intersection({row["owner_task"], *row["shared_with"]})]
        if owned_files:
            lines.append("Reserved files: " + "; ".join(
                f"{path} (owner {row['owner_task']})" for path, row in owned_files[:6]))
    if review_phase and (last_round := formal.get("last_round")):
        lines.extend(["", "LAST FORMALIZATION ATTEMPT"])
        for owner, reason in list(last_round.get("blocked_launches", {}).items())[:5]:
            lines.append(f"- {owner}: {reason[:240]}")
    checkpoints = [record
                   for owner, records in state.get("worktree_checkpoints", {}).items()
                   for target, record in records.items()
                   if (review_phase or owner == state_api.author_key(author))
                   and (not related or target in related)]
    if checkpoints:
        lines.extend(["", "SAVED PRIVATE WORK (not accepted candidates)"])
        for record in checkpoints[-5:]:
            lines.append(f"- {record['author']} / {record['task_id']} revision {record['task_revision']}: "
                         f"{record['ref']}; artifact {record['manifest_artifact']}")
    candidates = [
        item for item in state.get("formal_candidates", {}).values()
        if state_api.candidate_is_current(state, item)
        and (not related or item.get("task_id") in related)
    ]
    candidates.sort(key=lambda item: (
        item.get("status") not in {"submitted", "merging"},
        item.get("status") != "failed", -(item.get("created_at") or 0),
    ))
    if candidates:
        lines.extend(["", "CURRENT FORMALIZATION CANDIDATES"])
        for item in candidates[:6]:
            lines.append(f"- {item['candidate_id']} [{item['status']}] stage={item.get('stage', 'complete')} task={item['task_id']} "
                         f"by {item['author']} at {item['commit_sha'][:12]}")
            if item.get("error"):
                lines.append(f"  failure: {item['error'][:240]}")
            for record in (item.get("build") or {}, item.get("verification") or {}):
                if record.get("artifact_id"):
                    lines.append(f"  artifact {record['artifact_id']}")
    if issues:
        lines.extend(["", "SOURCE ISSUES — RESOLVE WITH EVIDENCE, NEVER SILENTLY REWRITE"])
        relevant = sorted(issues, key=lambda item: bool(
            related and item.get("task_ids") and not related.intersection(item["task_ids"])
        ))
        for item in relevant[:5]:
            lines.append(f"- {item['issue_id']} [{item['status']}]: {item.get('description', '')[:220]}")
            for repair_id in item.get("repair_ids", [])[-2:]:
                repair = state.get("source_repairs", {}).get(repair_id, {})
                lines.append(f"  proposal {repair_id} by {repair.get('author')}: "
                             f"{repair.get('explanation', '')[:180]}; artifact {repair.get('artifact_id')}")
        if pipeline == "solve":
            lines.append("Reports require diagnosis: false alarm, encoding error, genuine source defect, or uncertain. "
                         "A proposed repair alone does not queue a replan or amend the accepted paper. "
                         "Use propose_source_fix for independent solution review, or reopen_solving for missing mathematics.")
        else:
            lines.append("Reports require diagnosis: false alarm, encoding error, genuine source defect, or uncertain. "
                         "A proposed repair alone does not queue a replan; original documents stay unchanged.")
    for item in queued[:3]:
        lines.append(f"Queued replan: {item.get('reason', '')[:200]}")
    verified_dependencies = hooks._verified_dependency_outputs(state, related - focus)
    if verified_dependencies:
        lines.extend(["", "MACHINE-VERIFIED DEPENDENCY OUTPUTS — not source-faithfulness approval"])
        for record in verified_dependencies[:6]:
            lines.append(f"- {record['task_id']}: current merged candidate {record['candidate_id']}; "
                         f"{pipeline}_task('{record['task_id']}')")
            for output in record["outputs"][:6]:
                lines.append(f"  {output['declaration']} — {output['file']}")
            if len(record["outputs"]) > 6:
                lines.append(f"  {len(record['outputs']) - 6} more outputs via {pipeline}_task.")
            if record.get("verification_artifact"):
                lines.append(f"  verification artifact {record['verification_artifact']}")
    findings = hooks._relevant_findings(state, related)
    if findings:
        lines.extend(["", "LIVE FINDINGS — agent-reported, not Unity acceptance"])
        for item in findings[:6]:
            lines.append(f"- {item['finding_id']} by {item.get('author') or 'unknown'} "
                         f"task={item.get('target') or 'global'} "
                         f"(agent-reported confidence {item.get('confidence')}/100): "
                         f"{str(item.get('title') or '')[:160]}; read_finding('{item['finding_id']}')")
            if item.get("context_status"):
                lines.append(f"  capture context: {item['context_status']}; retained bytes are historical evidence.")
            if item.get("declarations"):
                declarations = item["declarations"]
                lines.append(f"  agent-reported declarations: {', '.join(declarations[:6])}"
                             + (f" (+{len(declarations) - 6} more)" if len(declarations) > 6 else ""))
            code = item.get("code_artifacts") or []
            for attachment in code[:3]:
                lines.append(f"  code {attachment['path']}: artifact {attachment['artifact_id']}")
            if len(code) > 3:
                lines.append(f"  {len(code) - 3} more code files via read_finding.")
            lines.append(f"  {item.get('content', '')[:220]}")
            if item.get("evidence"):
                lines.append(f"  agent-reported evidence: {item['evidence'][:180]}")
        lines.append("Read attached bytes with artifact_read; consume content and follow next_offset to null.")
    obstacles = [
        item for item in state.get("obstacles", {}).values()
        if item.get("status") == "open" and (not related or item.get("target") in related | {"", None})
    ]
    if obstacles:
        lines.extend(["", "AGENT-REPORTED OBSTACLES — not additional scheduling constraints"])
        for item in obstacles[-5:]:
            lines.append(f"- {item['obstacle_id']} task={item.get('target') or 'global'}: "
                         f"{item.get('goal_state', '')[:250]}")
    global_requirements = hooks.global_completion_requirements(state)
    if global_requirements:
        lines.extend(["", "REMAINING GLOBAL COMPLETION REQUIREMENTS — not local proof blockers",
                      "Independent work may continue. Missing helper proofs are work to develop or assign."])
        for row in global_requirements[:4]:
            lines.append(f"- {row.get('prerequisite_id')}: {row.get('message', '')[:200]}")
        lines.append(f'All source-accounting details: {pipeline}_requirements(offset=0).')
    if snapshot and not review_phase:
        lines.extend(snapshot_lines)
    requirements = formal.get("requirements", [])
    lines.extend([
        "", f"GLOBAL COVERAGE LEDGER: {len(requirements)} requirements",
        (
            f'Read {pipeline}_requirements(offset=0) and follow next_offset to null for ALL '
            'requirements. A focused task view or this bounded brief is not complete coverage.'
        ),
    ])
    selected_requirements = [
        item for item in requirements if not related or related.intersection(item["tasks"])
    ]
    if selected_requirements:
        lines.append("RELEVANT REQUIREMENT SUMMARIES" if related else "REQUIREMENT PREVIEW")
        for item in selected_requirements[:8]:
            lines.append(f"- {item['id']} → tasks {', '.join(item['tasks'])}: "
                         f"{item['statement'][:180]}")
        if len(selected_requirements) > 8:
            lines.append(f"- {len(selected_requirements) - 8} additional entries available through detail tools.")
    refs = source.get("source_refs") or []
    relevant_source_ids = {
        ref for item in selected_requirements for ref in item.get("source_components", [])
    }
    relevant_refs = [ref for ref in refs if not related or ref["ref_id"] in relevant_source_ids]
    lines.extend(["", "ACCEPTED PAPER AND SOURCE REFERENCES" if pipeline == "solve" else "SUPPLIED SOURCE REFERENCES"])
    for ref in relevant_refs[:6]:
        lines.append(f"- {ref.get('ref_id')}: {str(ref.get('path', ''))[:140]} "
                     f"artifact {ref.get('artifact_id')} SHA-256 {ref.get('sha256')}")
    if len(relevant_refs) > 6:
        lines.append(f"- {len(relevant_refs) - 6} more references in the detail tools.")
    owned = [
        item for item in state.get("strategies", {}).values()
        if item.get("status") in {"claimed", "paused"}
        and state_api.strategy_is_current(state, item)
        and state_api.participates(item, author)
    ]
    if owned:
        lines.extend(["", "YOUR CLAIMED/ASSISTED STRATEGIES"])
        for item in owned[:6]:
            lines.append(f"- {item['strategy_id']} [{item['status']}] task={item.get('target')}: "
                         f"{item.get('description', '')[:200]}")
    yielded = [
        (owner, target, record)
        for owner, records in state.get("task_yields", {}).items()
        for target, record in records.items()
        if tasks.get(target, {}).get("status") == "pending"
        and (review_phase or owner == state_api.author_key(author) or target in related)
    ]
    if yielded:
        yielded.sort(key=lambda row: (row[0] != state_api.author_key(author), row[1], row[0]))
        lines.extend(["", "YIELDED ATTEMPTS (agent-local; independent approaches may continue)"])
        for owner, target, record in yielded[:8]:
            availability = "ready to reconsider" if state_api.task_available_to(state, owner, target) else "deferred"
            lines.append(f"- {owner} / {target} [{availability}]: {record.get('reason', '')[:250]}; "
                         f"waiting for={','.join(record.get('waiting_for', [])) or 'new relevant work'}")
    visible_tasks = [tasks[target] for target in sorted(related) if target in tasks] if related else list(tasks.values())
    if visible_tasks:
        lines.extend(["", "RELEVANT TASK STATUS" if related else "TASK PREVIEW"])
        for task in visible_tasks[:10]:
            assignment = state_api.assignment_view(state, task['task_id'])
            lines.append(f"- {task['task_id']} [{task['status']}]: {task.get('title') or task.get('lean_decl')}; "
                         f"representation={task.get('representation', {}).get('status', 'legacy')}, "
                         f"verification={task.get('verification', {}).get('status', 'pending')}, "
                         f"faithfulness={task.get('faithfulness', {}).get('status', 'unreviewed')}; "
                         f"owners={','.join(assignment['owners'])}; "
                         f"statement deps={','.join(task.get('statement_dependencies', []))}; "
                         f"proof deps={','.join(task.get('proof_dependencies', task.get('dependencies', [])))}")
    questions = [
        item for item in state.get("questions", {}).values()
        if item.get("status") == "open" and (
            not item.get("to") or state_api.author_key(item.get("to"))
            == state_api.author_key(author)
        ) and (not related or item.get("target") in related | {"", None})
    ]
    if questions:
        lines.extend(["", "OPEN QUESTIONS"])
        for item in questions[-5:]:
            lines.append(f"- {item['question_id']}: {item.get('body', '')[:250]}")
    attempts = [item for item in state.get("chunking_attempts", [])
                if item.get("candidate_id") == source.get("candidate_id")]
    if attempts and not related:
        lines.extend(["", "RECENT CHUNKING ATTEMPTS"])
        for item in attempts[-3:]:
            lines.append(f"- {item.get('author')} attempt {item.get('attempt')} "
                         f"[{item.get('status')}]: {item.get('reason', '')[:250]}")
    verdicts = state.get("critic_verdicts", [])
    if verdicts:
        verdict = verdicts[-1]
        if review_phase:
            lines.extend(["", "PRIOR CRITIC FEEDBACK — historical, not current task verification",
                          f"- snapshot={verdict.get('snapshot_id')}; main={verdict.get('main_sha')}"])
        else:
            lines.extend(["", "LATEST FORMALIZATION VERDICT"])
        lines.append(f"- {verdict.get('verdict')} by {verdict.get('author')}: "
                     f"{verdict.get('summary', '')[:350]}")
    if state.get("final_report"):
        lines.append(f"Run report: artifact {state['final_report'].get('artifact_id')}")
    text = "\n".join(lines)
    try:
        limit = max(2_000, min(32_000, int(os.getenv(f'UNITY_{pipeline.upper()}_BRIEF_CHARS', "12000"))))
    except ValueError:
        limit = 12_000
    suffix = f'\n...[brief truncated] Use {pipeline}_task or {pipeline}_requirements.'
    return text if len(text) <= limit else text[:limit - len(suffix)].rstrip() + suffix


def formal_artifact_read(hooks, pipeline, artifact_id: str, offset: int = 0, limit: int = 12000) -> dict:
    """Read one page of an artifact."""
    page = hooks.artifacts.read_artifact(hooks._artifacts_dir(), artifact_id, offset=offset, limit=limit)
    review = pipeline in {"autoformalize", "formalize"} and page["kind"] == f"{pipeline}_representation_source"
    if not review and page["kind"] != f'{pipeline}_finding_code':
        return page
    # Shared byte previews may split a UTF-8 character. Code must roundtrip
    # exactly; retain byte offsets, but return only whole characters.
    payload = hooks.artifacts.artifact_bytes(hooks._artifacts_dir(), artifact_id)
    if hashlib.sha256(payload).hexdigest() != page["sha256"]:
        if review:
            raise ValueError("The review source changed")
        raise ValueError("Finding code artifact changed; refusing retrieval")
    start, end = page["offset"], page["offset"] + page["returned_bytes"]
    if start < len(payload) and payload[start] & 0xC0 == 0x80:
        raise ValueError("offset must be a UTF-8 boundary; follow next_offset")
    while end > start and end < len(payload) and payload[end] & 0xC0 == 0x80:
        end -= 1
    if end == start and start < len(payload):
        # A limit smaller than one character returns that character (<=4 bytes).
        end += 1
        while end < len(payload) and payload[end] & 0xC0 == 0x80:
            end += 1
    return {**page, "content": payload[start:end].decode("utf-8"),
            "returned_bytes": end - start, "next_offset": end if end < len(payload) else None}


def read_finding(hooks, state_api, finding_id: str) -> str:
    """Return detail text for one finding with its staleness view."""
    state = state_api.load_state(hooks.FORUM_DIR)
    finding = state.get("findings", {}).get(finding_id)
    if finding is None:
        raise ValueError(f"unknown finding '{finding_id}'")
    return hooks._detail({"finding": hooks._finding_view(state, finding)}, finding_id)


def register_strategy(
    hooks, state_api,
    author: str,
    description: str,
    target: str = "",
    strategy_family: str = "",
    central_claim: str = "",
) -> dict:
    """Register a strategy for the bound author."""
    author = hooks._author(author)
    result = state_api.register_strategy(
        hooks.FORUM_DIR, author, description, target=target, family=strategy_family,
        central_claim=central_claim,
    )
    if result["status"] != "duplicate":
        item = result["strategy"]
        hooks._mirror(author, f"STRATEGY {item['strategy_id']}", description, target)
    return result


def reserve_files(hooks, file_api, author: str, task_id: str, paths: list[str],
                  share_with: list[str] | None = None) -> dict:

    """Reserve files in the agent worktree for a task."""
    author = hooks._author(author)
    paths = file_api.normalize_paths(paths)
    tree = hooks.worktree.agent_worktree(hooks._root(), author).resolve()
    for path in paths:
        if not (tree / path).resolve().is_relative_to(tree):
            raise ValueError("reserved files must stay inside the agent worktree")
    return file_api.reserve_files(hooks.FORUM_DIR, author, task_id, paths, share_with=share_with)


def unclaim_strategy(hooks, state_api, strategy_id: str, author: str, reason: str = "") -> dict:
    """Release the claim of the bound author on a strategy."""
    return state_api.release_strategy(
        hooks.FORUM_DIR, strategy_id, hooks._author(author), reason=reason, incorrect=False,
    )


def yield_task(hooks, state_api, author: str, task_id: str, reason: str,
               waiting_for: list[str] | None = None) -> dict:
    """Record that the bound author yields a task."""
    return state_api.yield_task(
        hooks.FORUM_DIR, hooks._author(author), task_id, reason, waiting_for=waiting_for,
    )


def mark_strategy_incorrect(hooks, state_api, strategy_id: str, author: str, reason: str) -> dict:
    """Release the strategy of the bound author and mark it incorrect with the given reason."""
    return state_api.release_strategy(
        hooks.FORUM_DIR, strategy_id, hooks._author(author), reason=reason, incorrect=True,
    )


def _read_finding_file(hooks, tree_fd: int, relative: Path) -> bytes:
    """Read one file under an open directory without following symlinks."""
    directory = os.dup(tree_fd)
    fd = None
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(relative.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("finding code must be a regular file, not a hardlink or special file")
        if before.st_size > hooks.MAX_FINDING_FILE_BYTES:
            raise ValueError(f"finding code exceeds {hooks.MAX_FINDING_FILE_BYTES} bytes per file")
        chunks, size = [], 0
        while size <= hooks.MAX_FINDING_FILE_BYTES:
            chunk = os.read(fd, min(65536, hooks.MAX_FINDING_FILE_BYTES + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        after = os.fstat(fd)
        current = os.stat(relative.name, dir_fd=directory, follow_symlinks=False)
        identity = lambda row: (row.st_dev, row.st_ino, row.st_size, row.st_mtime_ns, row.st_ctime_ns, row.st_nlink)
        if identity(before) != identity(after) or identity(after) != identity(current):
            raise ValueError("finding code changed during capture; finish editing and retry")
        if size > hooks.MAX_FINDING_FILE_BYTES:
            raise ValueError(f"finding code exceeds {hooks.MAX_FINDING_FILE_BYTES} bytes per file")
        return b"".join(chunks)
    except OSError as exc:
        raise ValueError(f"cannot snapshot {relative}: use an existing private file without symlinks") from exc
    finally:
        if fd is not None:
            os.close(fd)
        os.close(directory)


def _snapshot_finding_files(hooks, state_api, pipeline, author: str, files: list[str], target: str) -> tuple[list[dict], dict]:
    """Save the given private Lean files from the author worktree as artifacts."""
    if not isinstance(files, list) or len(files) > hooks.MAX_FINDING_FILES:
        raise ValueError(f"files must be a list of at most {hooks.MAX_FINDING_FILES} private Lean paths")
    names = []
    for name in files:
        if not isinstance(name, str):
            raise ValueError("finding file paths must be strings")
        path = Path(name)
        if (path.is_absolute() or ".." in path.parts or path.suffix != ".lean"
                or any(part in {".git", ".unity", ".lake", ".worktrees"} for part in path.parts)):
            raise ValueError("finding files must be relative .lean paths outside runtime/build directories")
        if path not in names:
            names.append(path)
    state = state_api.load_state(hooks.FORUM_DIR)
    if hooks.PROFILE != "formalizing" or state.get("phase") != "formalizing":
        raise ValueError("private code attachments are only available during formalizing")
    if target and target not in state.get("formal_tasks", {}):
        raise ValueError(f"unknown finding task '{target}'")
    source = state_api.formal_source(state)
    context = {"run_id": state.get("run_id"), "source_candidate": source.get("candidate_id"),
               "source_sha256": source.get("sha256"), "task_id": target,
               "task_revision": state.get("formal_tasks", {}).get(target, {}).get("revision")}
    tree = hooks.worktree.agent_worktree(hooks._root(), author)
    expected = f"worktree {tree}\0"
    registered = hooks._git(hooks._root(), "worktree", "list", "--porcelain", "-z").stdout
    if not any(record.startswith(expected)
               and f"branch refs/heads/{hooks.worktree.agent_branch(author)}" in record.split("\0")
               for record in registered.split("\0\0")):
        raise ValueError(f"no registered private worktree for '{author}'")
    # Anchor traversal at the trusted main root. Even swapping a parent for a
    # symlink cannot redirect a file read to another worker or outside the repo.
    directory = os.open(hooks._root(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    contents, total = [], 0
    try:
        for part in (".worktrees", tree.name):
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        for path in names:
            data = hooks._read_finding_file(directory, path)
            total += len(data)
            if total > hooks.MAX_FINDING_TOTAL_BYTES:
                raise ValueError(f"finding files exceed {hooks.MAX_FINDING_TOTAL_BYTES} combined bytes")
            contents.append((path.as_posix(), data.decode("utf-8")))
    except (OSError, UnicodeError) as exc:
        raise ValueError("finding files must be private UTF-8 Lean source without symlinks") from exc
    finally:
        os.close(directory)
    # Validate every file before storing anything. No source bytes go in state.
    records = []
    for name, content in contents:
        record = hooks.artifacts.store_text(hooks._artifacts_dir(), content, kind=f'{pipeline}_finding_code',
                                      producer=author, source=name, metadata=context)
        records.append({"path": name, **{key: record[key] for key in ("artifact_id", "sha256", "bytes")}})
    return records, context


def formal_publish_finding(
    hooks, state_api, pipeline,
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
    """Publish a finding for the bound author."""
    author = hooks._author(author)
    if files is not None and not isinstance(files, list):
        raise ValueError("files must be a list of private Lean paths")
    if len(evidence) > 4000:
        record = hooks.artifacts.store_text(
            hooks._artifacts_dir(), evidence, kind=f'{pipeline}_finding_evidence',
            producer=author, source=title,
        )
        evidence = f"artifact {record['artifact_id']} SHA-256 {record['sha256']}"
    with hooks._finalization_lock(author) if files else nullcontext():
        code_artifacts, code_context = hooks._snapshot_finding_files(author, files, target) if files else ([], None)
        result = state_api.publish_finding(
            hooks.FORUM_DIR, author, kind, title, content, confidence,
            target=target, strategy_id=strategy_id, evidence=evidence, supersedes=supersedes,
            declarations=declarations, code_artifacts=code_artifacts, code_context=code_context,
        )
    hooks._mirror(author, f"FINDING {result['finding_id']}: {title}", content, target)
    return result


def finalize_formalization(
    hooks, state_api, pipeline,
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
    """Stage, commit and submit the worktree changes of the author as a formal candidate."""
    author = hooks._author(author)
    if stage not in {"representation", "complete"}:
        raise ValueError("candidate stage must be representation or complete")
    outputs = hooks.normalize_outputs(outputs) if outputs is not None else None
    with hooks._finalization_lock(author):
        preflight = state_api.preflight_formal_submission(
            hooks.FORUM_DIR, strategy_id, author, task_id, stage=stage, outputs=outputs,
        )
        if preflight["status"] != "ok":
            return preflight
        state = state_api.load_state(hooks.FORUM_DIR)
        task = state.get("formal_tasks", {}).get(task_id)
        if state.get("phase") != "formalizing" or not task:
            raise ValueError("formalization task is unavailable")
        if task.get("status") != "pending":
            raise ValueError(f"formalization task is {task.get('status')}, not finalizable")
        if ((state['formalization'].get('contract') or {}).get('version') == 3
                and not (outputs or task.get("outputs"))
                and (pipeline != "bump" or task.get("migration", {}).get("kind") != "command")):
            raise ValueError("a first candidate requires its declaration/file outputs")
        strategy = state.get("strategies", {}).get(strategy_id)
        if (
            not strategy
            or strategy.get("phase") != "formalizing"
            or strategy.get("target") != task_id
            or not state_api.strategy_is_current(state, strategy)
            or strategy.get("status") != "claimed"
            or not state_api.participates(strategy, author)
        ):
            raise ValueError("author must own or assist a strategy for this formal task")

        tree = hooks.worktree.agent_worktree(hooks._root(), author).resolve()
        if not tree.is_dir():
            raise ValueError(f"no active worktree for agent '{author}'")

        selected: list[str] = []
        for raw in changed_paths or []:
            relative = Path(str(raw))
            if relative.is_absolute():
                try:
                    relative = relative.resolve().relative_to(tree)
                except ValueError as exc:
                    raise ValueError("changed paths must be inside the agent worktree") from exc
            resolved = (tree / relative).resolve()
            try:
                normalized = resolved.relative_to(tree).as_posix()
            except ValueError as exc:
                raise ValueError("changed paths must be inside the agent worktree") from exc
            if not normalized or normalized.split("/", 1)[0] in {
                ".git", ".unity", ".lake", ".worktrees",
            }:
                raise ValueError(f"runtime/build path cannot be finalized: {normalized}")
            selected.append(normalized)

        if selected:
            hooks._git(tree, "add", "--", *selected)
        else:
            hooks._git(tree, "add", "--all")

        staged = [
            item for item in hooks._git(
                tree, "diff", "--cached", "--name-only", "-z"
            ).stdout.split("\0") if item
        ]
        blocked = [
            path for path in staged
            if path.split("/", 1)[0] in {".git", ".unity", ".lake", ".worktrees"}
        ]
        if blocked:
            hooks._git(tree, "reset", check=False)
            raise ValueError("candidate includes runtime/build paths: " + ", ".join(blocked))

        committed = False
        if staged:
            expected_file = str(task.get("lean_file") or "").strip().lstrip("./")
            # The proof may already be committed; the staged repair can live in
            # another file. Check the complete candidate, not just this commit.
            base = hooks._git(tree, "merge-base", "HEAD", hooks.worktree.main_commit(hooks._root())).stdout.strip()
            candidate_paths = hooks._git(
                tree, "diff", "--cached", "--name-only", "-z", base,
            ).stdout.split("\0")
            if ((state['formalization'].get('contract') or {}).get('version') != 3
                    and expected_file and expected_file not in candidate_paths):
                hooks._git(tree, "reset", check=False)
                raise ValueError(
                    f"candidate does not change the target file '{expected_file}'"
                )
            commit = hooks._git(
                tree,
                "-c", f"user.name=Unity ({author})",
                "-c", "user.email=unity@localhost",
                "commit", "-m", f"UNITY: {pipeline} candidate for {task_id}",
                check=False,
            )
            if commit.returncode:
                raise ValueError(commit.stderr.strip() or "could not commit formalization")
            committed = True

        head = hooks._git(tree, "rev-parse", "HEAD").stdout.strip()
        result = hooks._submit_formal_commit(
            strategy_id, author, task_id, head,
            notes=notes, supersedes=supersedes, stage=stage, outputs=outputs,
            obsolete_files=obsolete_files,
            submission_context=preflight["context"],
        )
        return {
            **result,
            "committed": committed,
            "changed_paths": staged,
            "commit_sha": head,
        }


def has_pending_formal_candidate(hooks, state_api, state: dict, author: str = "") -> bool:
    """Return True when a current candidate is submitted or merging."""
    return any(
        hooks._current_formal_candidate(state, candidate)
        and candidate.get("status") in {"submitted", "merging"}
        and (not author or state_api.author_key(candidate.get("author"))
             == state_api.author_key(author))
        for candidate in state.get("formal_candidates", {}).values()
    )


def unresolved_formal_tasks(hooks, state_api, state: dict, author: str) -> list[str]:
    """List pending tasks that the author claims or has a pending candidate for."""
    targets = {
        strategy.get("target", "")
        for strategy in state.get("strategies", {}).values()
        if strategy.get("phase") == "formalizing"
        and state_api.strategy_is_current(state, strategy)
        and strategy.get("status") in {"claimed", "paused"}
        and state_api.participates(strategy, author)
    }
    targets.update(
        candidate.get("task_id", "")
        for candidate in state.get("formal_candidates", {}).values()
        if hooks._current_formal_candidate(state, candidate)
        and candidate.get("status") in {"submitted", "merging"}
        and state_api.author_key(candidate.get("author")) == state_api.author_key(author)
    )
    return sorted(
        target for target in targets
        if target and state.get("formal_tasks", {}).get(target, {}).get("status")
        in {"pending", "candidate_pending"}
    )


def _accepted_formal_main(hooks, state: dict) -> str:
    """Return the accepted main commit when it is a full SHA and equals the real main."""
    target = str(state.get("formalization", {}).get("main_sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", target) or hooks.worktree.main_commit(hooks._root()) != target:
        return ""
    return target


def ready_statement_prerequisites(state_api, state: dict, task_id: str) -> list[dict]:
    """Find ready statement prerequisites that block a pending task."""
    tasks = state.get("formal_tasks", {})
    task = tasks.get(task_id, {})
    if ((state.get("formalization", {}).get("contract") or {}).get("version") != 3
            or task.get("status") != "pending" or state_api.task_ready(state, task)
            or state_api.source_issues_blocking_task(state, task_id)):
        return []
    pending = list(task.get("statement_dependencies", []))
    seen, ready = {task_id}, []
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        dependency = tasks.get(key, {})
        if state_api.interface_available(state, dependency):
            continue
        if state_api.task_ready(state, dependency):
            ready.append(dependency)
        else:
            pending.extend(dependency.get("statement_dependencies", []))
    return sorted(ready, key=lambda item: item["task_id"])


def _declared_prerequisite(state: dict, task_id: str, prerequisite_id: str) -> bool:
    """Return True when the prerequisite is a transitive dependency of the task."""
    tasks, seen, pending = state.get("formal_tasks", {}), {task_id}, [task_id]
    while pending:
        task = tasks.get(pending.pop(), {})
        for key in set(task.get("dependencies", [])) | set(task.get("statement_dependencies", [])) | set(
                task.get("proof_dependencies", [])):
            if key == prerequisite_id and key != task_id:
                return True
            if key not in seen:
                seen.add(key)
                pending.append(key)
    return False


def _record_worktree_assignment(hooks, state_api, author: str, task_id: str, revision: int | None,
                               state: dict, *, pending: bool = False,
                               repair_handoff: dict | None = None) -> dict:
    """Write the worktree assignment file atomically."""
    assignment = {"task_id": task_id, "task_revision": revision, "pending": pending}
    if repair_handoff:
        assignment["repair_handoff"] = repair_handoff
    path = hooks._worktree_assignment_path(author, state)
    path.parent.mkdir(parents=True, exist_ok=True)
    hooks.artifacts._atomic_write(path, (json.dumps(assignment) + "\n").encode())
    if not pending:
        state.setdefault("worker_tasks", {})[state_api.author_key(author)] = task_id
    return assignment


def _saved_task_checkpoint(hooks, state_api, author: str, task_id: str, state: dict) -> dict | None:
    """Load the saved checkpoint for an author and task from a file or from state."""
    identity = state_api.author_key(author)
    checkpoint = state.get("worktree_checkpoints", {}).get(identity, {}).get(task_id)
    path = hooks._checkpoint_manifest_path(author, task_id, state.get("run_id", ""))
    if path.is_file():
        checkpoint = json.loads(path.read_text())
    if not checkpoint:
        return None
    if (state_api.author_key(checkpoint["author"]) != identity
            or checkpoint["task_id"] != task_id or checkpoint.get("run_id") != state.get("run_id", "")):
        raise ValueError("Checkpoint assignment identity changed; work preserved")
    manifest = json.loads(hooks.artifacts.artifact_bytes(hooks._artifacts_dir(), checkpoint["manifest_artifact"]))
    if manifest != {key: value for key, value in checkpoint.items() if key != "manifest_artifact"}:
        raise ValueError("Checkpoint manifest changed; refusing restore")
    return checkpoint


def _checkpoint_task_worktree(hooks, state_api, pipeline, tree: Path, author: str, task_id: str, task_revision: int | None) -> dict:
    """Save all work in a stopped worktree before reassignment."""
    return _save_checkpoint(hooks, state_api, pipeline, tree, author, task_id, task_revision, None)


def _save_checkpoint(
    hooks, state_api, pipeline, tree: Path, author: str, task_id: str, task_revision: int | None,
    source: dict | None,
) -> dict:
    """Save the commit and private files. Keep the paper identity for Solve."""
    files = []
    ignored = hooks._git(tree, "ls-files", "--others", "--ignored", "--exclude-standard", "-z",
                   "--", ".", ":(exclude).unity", ":(exclude).lake").stdout
    for relative in ignored.split("\0"):
        if not relative:
            continue
        path = tree / relative
        info = path.lstat()
        entry = {"path": relative, "mode": stat.S_IMODE(info.st_mode)}
        if stat.S_ISLNK(info.st_mode):
            entry["symlink"] = os.readlink(path)
        elif stat.S_ISREG(info.st_mode):
            entry["data"] = base64.b64encode(path.read_bytes()).decode("ascii")
        else:
            raise ValueError(f"Cannot checkpoint private special file {relative}; work preserved")
        files.append(entry)
    state = state_api.load_state(hooks.FORUM_DIR)
    if pipeline == "solve":
        source = hooks._worktree_source(state) if source is None else source
    archived = hooks.artifacts.store_text(
        hooks._artifacts_dir(), json.dumps({"files": files}), kind=f'{pipeline}_private_files',
        producer=author, metadata={"task_id": task_id, "task_revision": task_revision},
    ) if files else None
    if pipeline == "bump":
        hooks._stage_checkpoint(tree)
    else:
        # Enumerate before staging: explicit ignored exclusion pathspecs make
        # `git add` fail, and forcing them would accidentally track shared state.
        names = hooks._git(tree, "ls-files", "--cached", "--others", "--exclude-standard", "-z",
                     "--", ".", ":(exclude).unity", ":(exclude).lake").stdout.split("\0")
        names = sorted({name for name in names if name})
        for start in range(0, len(names), 256):
            hooks._git(tree, "--literal-pathspecs", "add", "-A", "--", *names[start:start + 256])
    staged = hooks._git(tree, "diff", "--cached", "--quiet", check=False)
    if staged.returncode not in {0, 1}:
        raise ValueError("Cannot inspect checkpoint index; work preserved")
    if staged.returncode or hooks._git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0:
        hooks._git(tree, "commit", "-m", f'UNITY: checkpoint private {pipeline} attempt')
    head = hooks._git(tree, "rev-parse", "HEAD").stdout.strip()
    reference = f"refs/unity/{pipeline}-checkpoints/{uuid.uuid4().hex}"
    hooks._git(tree, "update-ref", reference, head)
    run_id = state.get("run_id", "")
    checkpoint = {"author": author, "task_id": task_id, "task_revision": task_revision,
                  "run_id": run_id, "ref": reference, "commit_sha": head,
                  **({"source_candidate": source.get("source_candidate"),
                      "source_sha256": source.get("source_sha256")} if pipeline == "solve" else {}),
                  "ignored_artifact": archived["artifact_id"] if archived else None}
    manifest = hooks.artifacts.store_text(
        hooks._artifacts_dir(), json.dumps(checkpoint), kind=f'{pipeline}_task_checkpoint',
        producer=author, metadata={"task_id": task_id, "run_id": run_id},
    )
    checkpoint["manifest_artifact"] = manifest["artifact_id"]
    if pipeline == "solve":
        path = hooks._checkpoint_manifest_path(author, task_id, run_id, source)
    else:
        path = hooks._checkpoint_manifest_path(author, task_id, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    # This small durable pointer recovers the checkpoint if the process exits
    # after reset but before its Forum transaction is committed.
    hooks.artifacts._atomic_write(path, (json.dumps(checkpoint) + "\n").encode())
    return checkpoint


def _restore_private_files(hooks, tree: Path, artifact_id: str) -> list[str]:
    """Restore archived private files into the worktree."""
    record = hooks.artifacts.artifact_info(hooks._artifacts_dir(), artifact_id)
    payload = hooks.artifacts.artifact_bytes(hooks._artifacts_dir(), artifact_id)
    if hashlib.sha256(payload).hexdigest() != record["sha256"]:
        raise ValueError("Private checkpoint artifact changed; refusing restore")
    entries = json.loads(payload)["files"]
    conflicts = []
    for entry in entries:
        relative = Path(entry["path"])
        if (relative.is_absolute() or not relative.parts or ".." in relative.parts
                or relative.parts[0] in {".git", ".unity", ".lake"}):
            raise ValueError("Private checkpoint contains an unsafe path")
        path = tree / relative
        if (not path.parent.resolve().is_relative_to(tree.resolve())
                or path.exists() or path.is_symlink()):
            conflicts.append(str(relative))
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if "symlink" in entry:
            path.symlink_to(entry["symlink"])
        else:
            # Exclusive creation also protects newly appeared files.
            with path.open("xb") as handle:
                handle.write(base64.b64decode(entry["data"], validate=True))
            path.chmod(entry["mode"] & 0o777)
    return conflicts


def _restore_task_checkpoint_if_current(
    hooks, state_api,
    tree: Path, author: str, task_id: str, task_revision: int | None, state: dict, main_sha: str,
) -> dict:
    """Restore a saved checkpoint when it matches the current task revision."""
    identity = state_api.author_key(author)
    checkpoint = hooks._saved_task_checkpoint(author, task_id, state)
    if not checkpoint:
        return {}
    state.setdefault("worktree_checkpoints", {}).setdefault(identity, {})[task_id] = checkpoint
    if (task_revision is None or checkpoint["task_revision"] != task_revision
            or state.get("formal_tasks", {}).get(task_id, {}).get("revision") != task_revision):
        return {"checkpoint": checkpoint, "sync_warning":
                "Saved checkpoint is not bound to the current task revision; reuse it selectively, not as the current specification."}
    if hooks._git(tree, "rev-parse", checkpoint["ref"]).stdout.strip() != checkpoint["commit_sha"]:
        raise ValueError("Checkpoint ref changed; refusing restore")
    hooks._git(tree, "reset", "--hard", checkpoint["commit_sha"])
    merged = hooks._git(tree, "merge", "--no-edit", "--no-autostash", "--no-overwrite-ignore", main_sha, check=False)
    conflicts = (hooks._restore_private_files(tree, checkpoint["ignored_artifact"])
                 if checkpoint.get("ignored_artifact") else [])
    result = {"checkpoint": checkpoint, "checkpoint_restored": True}
    if merged.returncode or conflicts:
        result["sync_warning"] = (
            "Saved work was restored; resolve preserved merge conflicts or private-file collisions "
            "before finalizing. Unrestored private files remain in checkpoint artifact "
            f"{checkpoint.get('ignored_artifact') or checkpoint['manifest_artifact']}."
        )
    return result


def _reset_formal_assignment(hooks, tree: Path, author: str, task_id: str, revision: int | None,
                             state: dict, main_sha: str, *, repair_handoff: dict | None = None) -> dict:
    # The previous task is already checkpointed (or complete/clean). Persist
    # the intended assignment BEFORE changing Git, so an interrupted restore
    # cannot subsequently checkpoint the target bytes under the previous task.
    """Record a pending assignment, then force sync the worktree from main."""
    hooks._record_worktree_assignment(author, task_id, revision, state, pending=True,
                               repair_handoff=repair_handoff)
    result = hooks.worktree.force_sync_from_main(hooks._root(), author)
    if result.get("ok"):
        result.update(hooks._restore_task_checkpoint_if_current(
            tree, author, task_id, revision, state, main_sha,
        ))
        hooks._record_worktree_assignment(author, task_id, revision, state, repair_handoff=repair_handoff)
    return result


def _finish_repair_handoff(state_api, state: dict, author: str, handoff: dict) -> None:
    """Record a yield of the previous task for a repair handoff."""
    previous_task = handoff["previous_task"]
    state_api._record_yield(
        state, author, previous_task,
        "Controller checkpointed this stopped dependent to repair its rejected prerequisite.",
        [handoff["next_task"]], state_api.snapshot_attempt(state, author, previous_task),
    )
    state["task_yields"][state_api.author_key(author)][previous_task]["repair_handoff_sha256"] = (
        state_api.digest(handoff)
    )


def prepare_formal_worktree(
    hooks, state_api,
    author: str,
    previous_task: str = "",
    next_task: str = "",
    *,
    expected_revision: int | None = None,
    repair_id: str = "",
    repair_input_sha256: str = "",
) -> dict:
    """Prepare the author worktree for the next formal task."""
    author = hooks._author(author)
    with hooks._merge_lock(), hooks._finalization_lock(author), state_api.transaction(hooks.FORUM_DIR) as state:
        assignments = state.setdefault("worker_tasks", {})
        identity = state_api.author_key(author)
        # Forum registration can change an intended target, but cannot change
        # which task's private source this worktree actually contains.
        previous_task = assignments.get(identity, previous_task)
        formal = state["formalization"]
        if state.get("phase") != "formalizing" or (
            expected_revision is not None and formal.get("revision") != expected_revision
        ):
            return hooks._sync_blocked("phase_changed", "Formalization phase/revision changed; work preserved.")
        target_task = state.get("formal_tasks", {}).get(next_task, {})
        if target_task.get("status") != "pending":
            return hooks._sync_blocked("task_unavailable", "The next formal task is no longer pending.")
        repair_allowed = bool(repair_id and repair_input_sha256 and state_api.repair_available_to(
            state, author, next_task, repair_id, repair_input_sha256,
        ))
        if (repair_id or repair_input_sha256) and not repair_allowed:
            return hooks._sync_blocked("repair_changed", "The exact repair permission is no longer current; work preserved.")
        if not repair_allowed and not state_api.task_ready(state, target_task):
            return hooks._sync_blocked("dependencies_pending", "The next formal task has unresolved dependencies.")
        if hooks.has_pending_formal_candidate(state, author):
            return hooks._sync_blocked("candidate_pending", "Candidate review is pending; its branch is preserved.")
        tree = hooks.worktree.agent_worktree(hooks._root(), author)
        if not tree.is_dir():
            return hooks._sync_blocked("missing_worktree", "The agent has no active worktree.")
        assignment_path = hooks._worktree_assignment_path(author, state)
        assignment = json.loads(assignment_path.read_text()) if assignment_path.is_file() else {}
        if hooks.PIPELINE == "solve":
            source = hooks._worktree_source(state)
            if assignment and any(assignment.get(key) != value for key, value in source.items()):
                return hooks._reset_for_new_paper(
                    tree, author, assignment, state, identity, next_task, target_task,
                )
        handoff = assignment.get("repair_handoff") or {}
        handoff_finished = bool(handoff and state.get("task_yields", {}).get(identity, {}).get(
            handoff["previous_task"], {}).get("repair_handoff_sha256") == state_api.digest(handoff))
        if handoff and not handoff_finished:
            # A durable assignment can advance before the Forum claim release
            # commits. Revalidate its exact source-bound repair before retrying
            # the reset or completing that interrupted release.
            previous = state["formal_tasks"].get(handoff["previous_task"], {})
            checkpoint = hooks._saved_task_checkpoint(author, handoff["previous_task"], state)
            if (not repair_allowed or handoff.get("repair_id") != repair_id
                    or handoff.get("repair_input_sha256") != repair_input_sha256
                    or (hooks.PIPELINE != "solve"
                        and handoff.get("source_identity_sha256") != state_api.digest(state.get("input_source") or {}))
                    or handoff.get("next_task") != next_task
                    or handoff.get("next_task_revision") != target_task.get("revision")
                    or handoff.get("previous_task_revision") != previous.get("revision")
                    or not hooks._declared_prerequisite(state, handoff["previous_task"], next_task)
                    or not checkpoint
                    or checkpoint.get("manifest_artifact") != handoff.get("checkpoint_manifest_artifact")):
                return hooks._sync_blocked("repair_changed", "Checkpointed repair handoff changed; claims and work preserved.")
            if set(hooks.unresolved_formal_tasks(state, author)) - {handoff["previous_task"], next_task}:
                return hooks._sync_blocked("unresolved_work", "Unrelated unfinished task work is preserved.")
            state.setdefault("worktree_checkpoints", {}).setdefault(identity, {})[handoff["previous_task"]] = checkpoint
        recovered = {}
        if assignment.get("pending"):
            main_sha = hooks._accepted_formal_main(state)
            if not main_sha:
                return hooks._sync_blocked("main_changed", "Main differs from the accepted formalization revision.")
            recovered = hooks._reset_formal_assignment(
                tree, author, assignment["task_id"], assignment["task_revision"], state, main_sha,
                repair_handoff=handoff if not handoff_finished else None,
            )
            if not recovered.get("ok"):
                return recovered
            assignment["pending"] = False
        if handoff and not handoff_finished:
            hooks._finish_repair_handoff(state, author, handoff)
            recovered["parked_checkpoint"] = checkpoint
        if assignment:
            previous_task = assignment["task_id"]
            assignments[identity] = previous_task
        # A legacy assignment has no reliable revision binding; save it for
        # selective reuse, never relabel its bytes with today's task revision.
        previous_revision = assignment.get("task_revision")
        retired = state.get("retired_tasks", {}).get(previous_task, {})
        continuing_refinement = next_task in retired.get("replaced_by", [])
        if previous_task == next_task or continuing_refinement:
            result = {"ok": True, "preserved": True, "worktree": str(tree), **recovered}
            # Representation-only adoption keeps this task alive. Bring a clean
            # stopped tree onto accepted main so later candidates do not submit
            # its already-integrated representation again. Never erase edits.
            main_sha = hooks._accepted_formal_main(state)
            if (not result.get("checkpoint_restored")
                    and (formal.get("contract") or {}).get("version") == 3 and main_sha
                    and not hooks._git(tree, "status", "--porcelain", "--untracked-files=no").stdout.strip()):
                merged = hooks._git(tree, "merge", "--no-edit", "--no-autostash", "--no-overwrite-ignore",
                              main_sha, check=False)
                if merged.returncode:
                    result["sync_warning"] = "Resolve the preserved worktree merge conflict before finalizing."
            # Keep recovery provenance until a later transaction observes the
            # committed yield. A crash after this durable write must not orphan
            # the dependent claim even when the Git reset already succeeded.
            hooks._record_worktree_assignment(author, next_task, target_task.get("revision"), state,
                                       repair_handoff=handoff if not handoff_finished else None)
            return result
        previous = state.get("formal_tasks", {}).get(previous_task, {})
        # A refinement can introduce a missing interface and block every former
        # assignment. An unclaimed attempt can help that prerequisite after its
        # private work has been saved.
        prerequisite_reassignment = next_task in {
            item["task_id"] for item in hooks.ready_statement_prerequisites(state, previous_task)
        }
        repair_reassignment = repair_allowed and hooks._declared_prerequisite(state, previous_task, next_task)
        yielded_reassignment = state_api.has_yielded(state, author, previous_task)
        unresolved = set(hooks.unresolved_formal_tasks(state, author))
        if yielded_reassignment or repair_reassignment:
            unresolved.discard(next_task)  # The agent may already have claimed its chosen next task.
        if repair_reassignment:
            # The stopped worker's related dependent claim can be parked only
            # after its source is checkpointed below. Unrelated claims remain
            # a hard blocker; other authors' participation is never released.
            unresolved.discard(previous_task)
        if unresolved or (
            previous_task and previous.get("status") != "complete"
            and not prerequisite_reassignment and not yielded_reassignment and not repair_reassignment
        ):
            return hooks._sync_blocked("unresolved_work", "Unfinished task work is preserved; resume it first.")
        main_sha = hooks._accepted_formal_main(state)
        if not main_sha:
            return hooks._sync_blocked("main_changed", "Main differs from the accepted formalization revision.")
        if previous.get("status") == "complete":
            checkpoint = None
            if hooks.PIPELINE == "bump" and previous.get("migration"):
                # Another declaration's merge can clear this task's diagnostics
                # while its stopped worker still has useful private edits.
                checkpoint = hooks._checkpoint_task_worktree(
                    tree, author, previous_task, previous_revision,
                )
                state.setdefault("worktree_checkpoints", {}).setdefault(identity, {})[previous_task] = checkpoint
            result = hooks._reset_formal_assignment(
                tree, author, next_task, target_task.get("revision"), state, main_sha,
            )
            if checkpoint:
                result["parked_checkpoint"] = checkpoint
            return result

        private_status = hooks._git(tree, "status", "--porcelain", "--", ".",
                              ":(exclude).unity", ":(exclude).lake").stdout.strip()
        ignored = hooks._git(tree, "ls-files", "--others", "--ignored", "--exclude-standard", "-z",
                       "--", ".", ":(exclude).unity", ":(exclude).lake").stdout
        private_commits = hooks._git(tree, "merge-base", "--is-ancestor", "HEAD", main_sha, check=False).returncode != 0
        if repair_reassignment or ((prerequisite_reassignment or yielded_reassignment) and (
                private_status or ignored or private_commits)):
            checkpoint = hooks._checkpoint_task_worktree(
                tree, author, previous_task, previous_revision,
            )
            state.setdefault("worktree_checkpoints", {}).setdefault(identity, {})[previous_task] = checkpoint
            handoff = {"previous_task": previous_task, "previous_task_revision": previous.get("revision"),
                       "next_task": next_task, "next_task_revision": target_task.get("revision"),
                       "repair_id": repair_id, "repair_input_sha256": repair_input_sha256,
                       **({} if hooks.PIPELINE == "solve" else {
                           "source_identity_sha256": state_api.digest(state.get("input_source") or {}),
                       }),
                       "checkpoint_manifest_artifact": checkpoint["manifest_artifact"]} if repair_reassignment else None
            result = hooks._reset_formal_assignment(
                tree, author, next_task, target_task.get("revision"), state, main_sha,
                repair_handoff=handoff,
            )
            if result.get("ok"):
                result["parked_checkpoint"] = checkpoint
                if repair_reassignment:
                    hooks._finish_repair_handoff(state, author, handoff)
            return result

        # A fresh/unassigned tree has no known obsolete task. Never reset it:
        # accept a clean ancestor of main, but preserve unexplained local work.
        if private_status:
            return hooks._sync_blocked("dirty_worktree", "Local edits are preserved; reconcile them before changing tasks.")
        if ignored:
            return hooks._sync_blocked("ignored_work", "Ignored private files are preserved; reconcile them before changing tasks.")
        if private_commits:
            return hooks._sync_blocked("local_commits", "Private commits are preserved; reconcile them before changing tasks.")
        merged = hooks._git(tree, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", main_sha, check=False)
        if merged.returncode:
            return hooks._sync_blocked("local_commits", merged.stderr.strip() or "Unassigned commits are preserved.")
        hooks.worktree.link_runtime_state(tree, hooks._root())
        hooks.worktree.symlink_lake_cache(tree, hooks._root())
        if hooks._saved_task_checkpoint(author, next_task, state):
            return hooks._reset_formal_assignment(
                tree, author, next_task, target_task.get("revision"), state, main_sha,
            )
        hooks._record_worktree_assignment(author, next_task, target_task.get("revision"), state)
        return {"ok": True, "main_sha": main_sha, "worktree": str(tree)}


def sync_from_main(hooks, state_api, author: str, reason: str = "") -> dict:
    """Merge accepted main into the clean worktree of the author."""
    author = hooks._author(author)
    with hooks._merge_lock(), hooks._finalization_lock(author), state_api.transaction(hooks.FORUM_DIR) as state:
        if state.get("phase") != "formalizing":
            return hooks._sync_blocked("phase_changed", "Synchronization is only available during formalizing.")
        if hooks.has_pending_formal_candidate(state, author):
            return hooks._sync_blocked("candidate_pending", "Candidate review is pending; its branch is preserved.")
        tree = hooks.worktree.agent_worktree(hooks._root(), author)
        if not tree.is_dir():
            return hooks._sync_blocked("missing_worktree", "The agent has no active worktree.")
        if hooks._git(tree, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            return hooks._sync_blocked("dirty_worktree", "Tracked changes preserved. Commit or resolve them before syncing.")
        main_sha = hooks._accepted_formal_main(state)
        if not main_sha:
            return hooks._sync_blocked("main_changed", "Main differs from the accepted formalization revision.")
        merged = hooks._git(tree, "merge", "--no-edit", "--no-autostash", "--no-overwrite-ignore", main_sha, check=False)
        if merged.returncode:
            return {
                **hooks._sync_blocked("merge_conflict", merged.stderr.strip() or merged.stdout.strip()),
                "main_sha": main_sha,
                "worktree": str(tree),
            }
        hooks.worktree.link_runtime_state(tree, hooks._root())
        hooks.worktree.symlink_lake_cache(tree, hooks._root())
        return {"ok": True, "main_sha": main_sha, "worktree": str(tree)}


def source_refine_chunks(hooks, state_api, author: str, expected_revision: int,
                  changes) -> dict:
    """Apply a chunk refinement under the merge lock."""
    author = hooks._author(author)
    with hooks._merge_lock():
        result = state_api.refine_chunks(hooks.FORUM_DIR, author, expected_revision, changes)
        if result.get("status") in {"conflict", "noop"}:
            return result
        state = state_api.load_state(hooks.FORUM_DIR)
        formal = state["formalization"]
        dag = {key: formal[key] for key in ("solution_candidate", "solution_sha256", "requirements", "spec")}
        dag["chunks"] = list(state["formal_tasks"].values())
        # This is a recoverable materialized view, not a second source of truth.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=hooks._root() / ".unity", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(dag, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(temporary, hooks._root() / ".unity" / "dag.json")
        except OSError as exc:
            result["view_warning"] = f"State saved; dag.json view could not be refreshed: {exc}"
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return result


def report_source_issue(
    hooks, state_api,
    author: str, anchor_ids: list[str], description: str,
    task_ids: list[str] | None = None,
) -> dict:
    """Report a source issue for the bound author."""
    author = hooks._author(author)
    issue = state_api.report_source_issue(
        hooks.FORUM_DIR, author, anchor_ids, description, task_ids=task_ids,
    )
    hooks._mirror(author, f"SOURCE ISSUE {issue['issue_id']}", description)
    return issue


def submit_source_repair(
    hooks, state_api, pipeline,
    author: str, issue_id: str, explanation: str, evidence: str, replacement: str = "",
) -> dict:
    """Store a source repair proposal as an artifact and record it in state."""
    author = hooks._author(author)
    state = state_api.load_state(hooks.FORUM_DIR)
    if issue_id not in state.get("source_issues", {}):
        raise ValueError(f"unknown source issue '{issue_id}'")
    explanation = state_api._text(explanation, "explanation", 16000)
    evidence = state_api._text(evidence, "evidence", 16000)
    replacement = state_api._text(replacement, "replacement", 16000, required=False)
    payload = {"author": author, "issue_id": issue_id, "explanation": explanation,
               "evidence": evidence, "replacement": replacement,
               "source_candidate": (state.get("input_source") or {}).get("candidate_id"),
               "source_sha256": (state.get("input_source") or {}).get("sha256")}
    record = hooks.artifacts.store_text(
        hooks._artifacts_dir(), json.dumps(payload, sort_keys=True),
        kind=f'{pipeline}_source_repair', producer=author, source=issue_id,
    )
    repair = state_api.submit_source_repair(
        hooks.FORUM_DIR, author, issue_id, explanation, evidence, replacement,
        artifact_id=record["artifact_id"],
    )
    hooks._mirror(author, f"SOURCE REPAIR PROPOSAL {repair['repair_id']}", explanation)
    return repair


def request_rechunk(hooks, state_api, author: str, reason: str, task_ids: list[str] | None = None) -> dict:
    """Request a replan for the bound author."""
    author = hooks._author(author)
    result = state_api.request_rechunk(hooks.FORUM_DIR, author, reason, task_ids=task_ids)
    if not result.get("idempotent"):
        hooks._mirror(author, "FORMALIZATION REPLAN REQUESTED", reason)
    return result


def submit_representation_review(hooks, review_api, author: str, task_id: str, review) -> dict:
    """Validate and submit a representation review under the merge lock."""
    with hooks._merge_lock():
        return review_api.submit_representation_review(
            hooks.FORUM_DIR, hooks._author(author), task_id, hooks.RepresentationReview.model_validate(review).model_dump(),
        )


def submit_source_diagnosis(hooks, review_api, author: str, issue_id: str, review) -> dict:
    """Validate and submit a source diagnosis under the merge lock."""
    with hooks._merge_lock():
        return review_api.submit_source_diagnosis(
            hooks.FORUM_DIR, hooks._author(author), issue_id, hooks.SourceDiagnosis.model_validate(review).model_dump(),
        )


def submit_formalization_verdict(
    hooks, state_api,
    author: str,
    verdict: str,
    summary: str,
    review,
    reopen_tasks: list[str] | None = None,
    evidence: str = "",
    representation_repairs = None,
) -> dict:
    """Validate and submit a critic verdict with its semantic review and representation repairs."""
    author = hooks._author(author)
    if representation_repairs is not None and not isinstance(representation_repairs, list):
        raise ValueError("representation_repairs must be a list")
    repairs = ([hooks.RepresentationRepairRequest.model_validate(row).model_dump()
                for row in representation_repairs] if representation_repairs is not None else None)
    result = state_api.submit_critic_verdict(
        hooks.FORUM_DIR, author, verdict, summary,
        review=hooks.SemanticReview.model_validate(review).model_dump(),
        reopen_tasks=reopen_tasks, evidence=evidence,
        representation_repairs=repairs,
    )
    hooks._mirror(author, f"FORMALIZATION VERDICT: {verdict}", summary)
    return result


def project_refine_chunks(hooks, state_api, author: str, expected_revision: int,
                  changes) -> dict:
    """Apply a chunk refinement under the merge lock."""
    author = hooks._author(author)
    with hooks._merge_lock():
        result = state_api.refine_chunks(hooks.FORUM_DIR, author, expected_revision, changes)
        if result.get("status") in {"conflict", "noop"}:
            return result
        state = state_api.load_state(hooks.FORUM_DIR)
        formal = state["formalization"]
        dag = {key: formal[key] for key in ("solution_candidate", "solution_sha256", "requirements", "spec")}
        dag["chunks"] = list(state["formal_tasks"].values())
        dag["existing_targets"] = (formal.get("contract") or {}).get("project_baseline", {}).get("scope", {}).get("existing_targets", [])
        # This is a recoverable materialized view, not a second source of truth.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=hooks.FORUM_DIR, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(dag, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(temporary, hooks.FORUM_DIR / "dag.json")
        except OSError as exc:
            result["view_warning"] = f"State saved; dag.json view could not be refreshed: {exc}"
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return result


class FormalForum:
    """Use the state and settings of one Forum server for each request."""

    def __init__(self, hooks, module):
        self.hooks = hooks
        self.module = module
        self.pipeline = hooks.PIPELINE
        self._bind_tools()

    @property
    def state(self):
        """Get the current state interface of this server."""
        return getattr(self.hooks, self.pipeline + "_state")

    @property
    def contract(self):
        """Get the current contract interface of this server."""
        return getattr(self.hooks, self.pipeline + "_contract")

    @property
    def files(self):
        """Get the current file checks from the pipeline."""
        return getattr(self.module, self.pipeline + "_spec")

    def set_paths(self, forum_dir: Path, project_root: Path, profile: str) -> None:
        """Check the profile before you set the paths and create the Forum directory."""
        hooks = self.hooks
        if profile not in hooks.PROFILES:
            raise ValueError(f"unknown {self.pipeline} Forum profile '{profile}'")
        hooks.FORUM_DIR = Path(forum_dir)
        hooks.PROJECT_ROOT = Path(project_root).resolve()
        hooks.PROFILE = profile
        hooks.FORUM_DIR.mkdir(parents=True, exist_ok=True)

    def set_discussion(self) -> None:
        """Use the selected Forum directory and project for discussion."""
        hooks = self.hooks
        hooks.discussion.FORUM_DIR = hooks.FORUM_DIR
        hooks.discussion.PROJECT_ROOT = hooks.PROJECT_ROOT
        hooks.discussion.ICRL_ENABLED = False

    def _root(self) -> Path:
        return _formal_root(self.hooks, self.pipeline)

    def _artifacts_dir(self) -> Path:
        return self.hooks._root() / ".unity" / "artifacts"

    @staticmethod
    def _author(author: str) -> str:
        return _author(author)

    def _thread_id(self, thread_id: str) -> str:
        key = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(thread_id or "global")).strip("-")
        return self.pipeline + "-" + (key or "global")

    def _ensure_thread(self, thread_id: str) -> str:
        return _ensure_thread(self.hooks, self.pipeline.capitalize(), thread_id)

    def _mirror(self, author: str, title: str, body: str, target: str = "") -> None:
        tid = self.hooks._ensure_thread(target or "global")
        self.hooks.discussion.forum_post(tid, author, f"{title}\n\n{body}"[:8000])

    @staticmethod
    def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return _git(cwd, *args, check=check)

    def _finalization_lock(self, author: str):
        return _finalization_lock(self.hooks, self.pipeline, author)

    def _merge_lock(self):
        """Serialize contract/source reopen with controller integration and final acceptance."""
        return _merge_lock(self.hooks)

    def _try_merge_lock(self):
        """Never wait for main while holding a worker's finalization lock."""
        return _try_merge_lock(self.hooks)

    def _submit_formal_commit(
        self,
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
        cache = getattr(self.module, self.pipeline + "_workspace")
        return _submit_formal_commit(
            self.hooks, cache, self.files, self.contract, self.state,
            strategy_id, author, task_id, commit_sha, notes=notes, supersedes=supersedes, stage=stage,
            outputs=outputs, obsolete_files=obsolete_files, submission_context=submission_context,
        )

    def read_metrics(self, forum_dir: Path, project_root: Path) -> dict:
        """Read telemetry; repair latency ends at diagnostic clearance, not acceptance."""
        return read_metrics(self.state, self.pipeline, forum_dir, project_root)

    def _task_focus(self, state: dict, author: str, task_id: str = "") -> tuple[set[str], set[str]]:
        """Keep direct assignments distinct from their supporting prerequisites."""
        return _task_focus(self.hooks, self.state, self.pipeline.upper(), state, author, task_id)

    @staticmethod
    def _related_tasks(state: dict, task_ids: set[str]) -> set[str]:
        """Include the prerequisite closure without broadening a focused view."""
        return _related_tasks(state, task_ids)

    @staticmethod
    def _finding_view(state: dict, finding: dict) -> dict:
        """Annotate capture-context drift without modifying the durable evidence."""
        return _finding_view(state, finding)

    def _relevant_findings(self, state: dict, related: set[str]) -> list[dict]:
        return _relevant_findings(self.hooks, state, related)

    def _verified_dependency_outputs(self, state: dict, task_ids: set[str]) -> list[dict]:
        """Advertise only current controller-verified outputs, never local claims."""
        return _verified_dependency_outputs(self.state, state, task_ids)

    @staticmethod
    def _spec(state: dict) -> dict:
        formal = state.get("formalization", {})
        return formal.get("spec") or (formal.get("contract") or {}).get("spec") or {}

    def _detail(self, payload: dict, source: str) -> str:
        return _detail(self.hooks, self.pipeline, payload, source)

    def _requirement_spec(self, state: dict, requirements: list[dict]) -> dict:
        """Resolve only the immutable citations/prerequisites needed by these rows."""
        return _requirement_spec(self.hooks, state, requirements)

    def verification_blockers(self, state: dict, task_id: str = "") -> list[dict]:
        """Last checked candidate failures, never future global completion conditions."""
        return verification_blockers(self.state, state, task_id)

    def global_completion_requirements(self, state: dict) -> list[dict]:
        return global_completion_requirements(self.contract, state)

    def task_readiness(self, state: dict, task_id: str) -> dict:
        """Expose the actual graph without interpreting free-text obstacle reports."""
        return task_readiness(self.state, state, task_id)

    def _read_finding_file(self, tree_fd: int, relative: Path) -> bytes:
        """Read a stable bounded source file, without following any path-component symlink."""
        return _read_finding_file(self.hooks, tree_fd, relative)

    def _snapshot_finding_files(self, author: str, files: list[str], target: str) -> tuple[list[dict], dict]:
        """Save explicitly shared source; never create/commit/reset an agent's worktree."""
        return _snapshot_finding_files(
            self.hooks, self.state, self.pipeline, author, files, target,
        )

    def _current_formal_candidate(self, state: dict, candidate: dict) -> bool:
        return self.state.candidate_is_current(state, candidate)

    def has_pending_formal_candidate(self, state: dict, author: str = "") -> bool:
        """Whether current-revision candidate bytes must remain on an author's branch."""
        return has_pending_formal_candidate(self.hooks, self.state, state, author)

    def unresolved_formal_tasks(self, state: dict, author: str) -> list[str]:
        """Current claimed/assisted work and queued candidate targets for an author."""
        return unresolved_formal_tasks(self.hooks, self.state, state, author)

    @staticmethod
    def _sync_blocked(reason: str, error: str) -> dict:
        return {"ok": False, "blocked": True, "reason": reason, "error": error}

    def _accepted_formal_main(self, state: dict) -> str:
        return _accepted_formal_main(self.hooks, state)

    def ready_statement_prerequisites(self, state: dict, task_id: str) -> list[dict]:
        """Ready missing interfaces upstream of a blocked informal assignment only."""
        return ready_statement_prerequisites(self.state, state, task_id)

    @staticmethod
    def _declared_prerequisite(state: dict, task_id: str, prerequisite_id: str) -> bool:
        """An exact repair may revisit an existing statement or proof prerequisite."""
        return _declared_prerequisite(state, task_id, prerequisite_id)

    def _checkpoint_manifest_path(self, author: str, task_id: str, run_id: str) -> Path:
        key = self.state.digest([run_id, self.state.author_key(author), task_id])
        return self.hooks.FORUM_DIR / "worktree-checkpoints" / f"{key}.json"

    def _worktree_assignment_path(self, author: str, state: dict) -> Path:
        key = self.state.digest([state.get("run_id", ""), self.state.author_key(author)])
        return self.hooks.FORUM_DIR / "worktree-checkpoints" / f"{key}.assignment.json"

    def _record_worktree_assignment(self, author: str, task_id: str, revision: int | None,
                                   state: dict, *, pending: bool = False,
                                   repair_handoff: dict | None = None) -> dict:
        return _record_worktree_assignment(
            self.hooks, self.state, author, task_id, revision, state, pending=pending,
            repair_handoff=repair_handoff,
        )

    def _saved_task_checkpoint(self, author: str, task_id: str, state: dict) -> dict | None:
        return _saved_task_checkpoint(self.hooks, self.state, author, task_id, state)

    def _checkpoint_task_worktree(self, tree: Path, author: str, task_id: str, task_revision: int | None) -> dict:
        """Checkpoint a stopped, locked tree before reassignment; never accept it.

        The immutable ref/artifacts and small recovery manifest precede any reset.
        Ignored private files are not added to Git or mixed into future candidates.
        """
        pipeline = self.hooks.PIPELINE if self.pipeline == "bump" else self.pipeline
        return _checkpoint_task_worktree(
            self.hooks, self.state, pipeline, tree, author, task_id, task_revision,
        )

    def _restore_private_files(self, tree: Path, artifact_id: str) -> list[str]:
        """Restore only private paths; never follow a parent symlink out of the tree."""
        return _restore_private_files(self.hooks, tree, artifact_id)

    def _restore_task_checkpoint_if_current(
        self,
        tree: Path, author: str, task_id: str, task_revision: int | None, state: dict, main_sha: str,
    ) -> dict:
        return _restore_task_checkpoint_if_current(
            self.hooks, self.state, tree, author, task_id, task_revision, state, main_sha,
        )

    def _reset_formal_assignment(self, tree: Path, author: str, task_id: str, revision: int | None,
                                 state: dict, main_sha: str, *, repair_handoff: dict | None = None) -> dict:
        # The previous task is already checkpointed (or complete/clean). Persist
        # the intended assignment BEFORE changing Git, so an interrupted restore
        # cannot subsequently checkpoint the target bytes under the previous task.
        return _reset_formal_assignment(
            self.hooks, tree, author, task_id, revision, state, main_sha, repair_handoff=repair_handoff,
        )

    def _finish_repair_handoff(self, state: dict, author: str, handoff: dict) -> None:
        """Release only the checkpointed related claim, after successful reset."""
        return _finish_repair_handoff(self.state, state, author, handoff)

    def prepare_formal_worktree(
        self,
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
        return prepare_formal_worktree(
            self.hooks, self.state, author, previous_task, next_task, expected_revision=expected_revision,
            repair_id=repair_id, repair_input_sha256=repair_input_sha256,
        )

    def run(self, forum_dir: Path, project_root: Path, profile: str) -> None:
        self.hooks.configure(forum_dir, project_root, profile)
        self.hooks.build_server(profile).run()

    def main(self) -> None:
        """Read the command arguments and start the Forum server for the selected profile."""
        parser = self.hooks.argparse.ArgumentParser(description=self.hooks.__doc__)
        parser.add_argument("--forum-dir", type=Path, required=True)
        parser.add_argument("--project-root", type=Path, required=True)
        parser.add_argument("--profile", choices=sorted(self.hooks.PROFILES), required=True)
        args = parser.parse_args()
        self.hooks.run(args.forum_dir, args.project_root, args.profile)

    def _bind_tools(self):
        """Bind a separate set of tools to each server. Read its current settings on each call."""
        hooks = self.hooks

        def tool(function):
            """Keep the name and description that the server publishes."""
            function.__module__ = hooks.__name__
            function.__qualname__ = function.__name__
            if function.__doc__:
                function.__doc__ = function.__doc__.replace("{pipeline}", self.pipeline)
            setattr(self, function.__name__, function)
            return function

        @tool
        def forum_post(thread_id: str, author: str, content: str, reply_to: list[str] | None = None) -> dict:
            """Post free-form discussion; this does not reserve work or submit results."""
            author = hooks._author(author)
            return hooks.discussion.forum_post(hooks._ensure_thread(thread_id), author, content, reply_to)

        @tool
        def forum_read(thread_id: str, sort: str = "hot") -> dict:
            """Read one raw discussion thread when the compact brief is insufficient."""
            return hooks.discussion.forum_read(hooks._ensure_thread(thread_id), sort)

        @tool
        def artifact_info(artifact_id: str) -> dict:
            """Return immutable artifact metadata without loading its content."""
            return hooks.artifacts.artifact_info(hooks._artifacts_dir(), artifact_id)

        @tool
        def artifact_read(artifact_id: str, offset: int = 0, limit: int = 12000) -> dict:
            """Read one bounded page of an immutable artifact."""
            return hooks._server_core.formal_artifact_read(hooks, self.pipeline, artifact_id, offset, limit)

        @tool
        def read_finding(finding_id: str) -> str:
            """Read an exact finding and its immutable code references, including superseded work."""
            return hooks._server_core.read_finding(hooks, self.state, finding_id)

        @tool
        def register_strategy(
            author: str,
            description: str,
            target: str = "",
            strategy_family: str = "",
            central_claim: str = "",
        ) -> dict:
            """Register one distinct strategy for the current formalization target."""
            return hooks._server_core.register_strategy(
                hooks, self.state, author, description, target, strategy_family, central_claim,
            )

        if self.pipeline == "solve" and register_strategy.__doc__:
            register_strategy.__doc__ = 'Register one distinct strategy for the current solving or formalization target.'

        @tool
        def claim_strategy(strategy_id: str, author: str) -> dict:
            """Atomically reserve a registered strategy."""
            return self.state.claim_strategy(hooks.FORUM_DIR, strategy_id, hooks._author(author))

        @tool
        def reserve_files(author: str, task_id: str, paths: list[str],
                          share_with: list[str] | None = None) -> dict:
            """Reserve task files; only the owning task can explicitly grant other tasks sharing."""
            return hooks._server_core.reserve_files(hooks, self.files, author, task_id, paths, share_with)

        @tool
        def assist_strategy(strategy_id: str, author: str, contribution: str = "") -> dict:
            """Join a claimed strategy with a distinct supporting contribution."""
            return self.state.assist_strategy(hooks.FORUM_DIR, strategy_id, hooks._author(author), contribution)

        @tool
        def unclaim_strategy(strategy_id: str, author: str, reason: str = "") -> dict:
            """Release an owned strategy that may remain viable."""
            return hooks._server_core.unclaim_strategy(hooks, self.state, strategy_id, author, reason)

        @tool
        def yield_task(author: str, task_id: str, reason: str,
                       waiting_for: list[str] | None = None) -> dict:
            """End this agent's attempt, preserving work and other agents' approaches."""
            return hooks._server_core.yield_task(hooks, self.state, author, task_id, reason, waiting_for)

        @tool
        def mark_strategy_incorrect(strategy_id: str, author: str, reason: str) -> dict:
            """Close an owned strategy after establishing why it cannot work."""
            return hooks._server_core.mark_strategy_incorrect(hooks, self.state, strategy_id, author, reason)

        @tool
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
            return hooks._server_core.formal_publish_finding(
                hooks, self.state, self.pipeline, author, kind, title, content, confidence, target,
                strategy_id, evidence, supersedes, declarations, files,
            )

        @tool
        def report_obstacle(
            author: str,
            goal_state: str,
            target: str = "",
            tried: str = "",
            hypothesis: str = "",
        ) -> dict:
            """Report a concrete blocker visible to every {pipeline} worker."""
            author = hooks._author(author)
            result = self.state.report_obstacle(
                hooks.FORUM_DIR, author, goal_state, target=target, tried=tried, hypothesis=hypothesis,
            )
            hooks._mirror(author, f"OBSTACLE {result['obstacle_id']}", goal_state, target)
            return result

        @tool
        def ask_question(author: str, body: str, to: str = "", target: str = "") -> dict:
            """Ask a targeted or global {pipeline} question."""
            return self.state.ask_question(hooks.FORUM_DIR, hooks._author(author), body, to=to, target=target)

        @tool
        def answer_question(question_id: str, author: str, body: str) -> dict:
            """Answer an open {pipeline} question."""
            return self.state.answer_question(hooks.FORUM_DIR, question_id, hooks._author(author), body)

        @tool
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
            author = hooks._author(author)
            with hooks._finalization_lock(author):
                return hooks._submit_formal_commit(
                    strategy_id, author, task_id, commit_sha,
                    notes=notes, supersedes=supersedes, stage=stage, outputs=outputs,
                    obsolete_files=obsolete_files,
                )

        @tool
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

            This is deliberately not a build assertion.  The {pipeline} controller applies
            the exact resulting commit to main and performs the sole authoritative full
            build and declaration review there.
            """
            return hooks._server_core.finalize_formalization(
                hooks, self.state, self.pipeline, strategy_id, author, task_id, changed_paths, notes,
                supersedes, stage, outputs, obsolete_files,
            )

        if self.pipeline == "bump" and finalize_formalization.__doc__:
            finalize_formalization.__doc__ = (
                'Commit current worktree bytes and submit one immutable formal candidate.\n'
                '\n'
                'Unchanged complete work submits the existing commit for re-verification.\n'
                'An unchanged, already-adopted representation returns its existing acceptance.\n'
                '\n'
                'The Bump controller checks and integrates the exact resulting commit.\n'
                'Declaration repairs may integrate provisionally while other errors remain;\n'
                'final migration acceptance requires native selected-source verification.\n'
            )

        @tool
        def sync_from_main(author: str, reason: str = "") -> dict:
            """Merge accepted main without discarding edits, candidate commits, or claims."""
            return hooks._server_core.sync_from_main(hooks, self.state, author, reason)

        @tool
        def report_source_issue(
            author: str, anchor_ids: list[str], description: str,
            task_ids: list[str] | None = None,
        ) -> dict:
            """Report an exact source gap for investigation, without editing supplied bytes.

            Cite frozen anchor IDs, or original source-reference IDs before chunking has
            registered anchors; in that case put the precise location in description.
            """
            return hooks._server_core.report_source_issue(
                hooks, self.state, author, anchor_ids, description, task_ids,
            )

        @tool
        def submit_source_repair(
            author: str, issue_id: str, explanation: str, evidence: str, replacement: str = "",
        ) -> dict:
            """Propose an evidence-backed local repair; this is not an approval or source rewrite.

            Original files remain immutable. Unity binds the proposal to the source issue
            and requires explicit argument/critic review before accepting the repaired proof.
            """
            return hooks._server_core.submit_source_repair(
                hooks, self.state, self.pipeline, author, issue_id, explanation, evidence, replacement,
            )

        @tool
        def request_rechunk(author: str, reason: str, task_ids: list[str] | None = None) -> dict:
            """Queue a contract repair, naming affected tasks when known.

            This does not acquire the merge lock or interrupt verification in progress.
            Unity applies the request safely, preserving unaffected accepted work.
            """
            return hooks._server_core.request_rechunk(hooks, self.state, author, reason, task_ids)

        @tool
        def validate_chunks() -> dict:
            """Read and validate this attempt's draft DAG; do not accept it or change state."""
            draft_path = os.getenv(f"UNITY_{self.pipeline.upper()}_DRAFT_PATH", "")
            if not draft_path:
                raise ValueError("validate_chunks requires an assigned chunking draft path")
            if self.pipeline == "solve":
                project_paths = None
                runtime = self.module.solve_formal_runtime
            else:
                project_paths = getattr(self.files, self.pipeline + "_paths")
                runtime = getattr(self.module, self.pipeline + "_runtime")
            validate = runtime.validate_chunking_draft
            from ..config import Paths

            paths = Paths.from_unity_dir(hooks._root() / ".unity")
            if project_paths is not None:
                paths = project_paths(paths)
            return validate(paths, Path(draft_path))

    def groups(self, status, metrics, brief, task, requirements):
        """Collect the tools for this server in their original order."""
        h = self.hooks
        common = (status, metrics, brief, task, requirements, h.read_finding,
                  h.forum_post, h.forum_read, h.artifact_info, h.artifact_read)
        coordination = (
            h.register_strategy, h.claim_strategy, h.assist_strategy, h.unclaim_strategy,
            h.mark_strategy_incorrect, h.yield_task, h.publish_finding, h.report_obstacle,
            h.ask_question, h.answer_question,
        )
        feedback = (h.publish_finding, h.report_obstacle, h.ask_question, h.answer_question,
                    h.report_source_issue, h.submit_source_repair)
        return common, coordination, feedback

    def profiles(self, common, coordination, feedback, *, extra=(), retrospective=None):
        """Select the permitted tools for each formal phase."""
        h = self.hooks
        return {
            "chunking": common + feedback + (h.validate_chunks,) + extra,
            "formalizing": common + coordination + (
                h.finalize_formalization, h.emit_formalization_candidate, h.sync_from_main,
                h.request_rechunk, h.report_source_issue, h.submit_source_repair, h.refine_chunks,
                h.reserve_files,
            ) + extra,
            "critic": common + feedback + (h.request_rechunk, h.submit_formalization_verdict) + extra,
            "retrospective": common if retrospective is None else retrospective,
            "source_repair": common + feedback + (h.submit_source_diagnosis,) + extra,
            "representation_review": common + (h.submit_representation_review,),
        }
