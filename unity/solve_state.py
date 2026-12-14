"""Store the Solve state. Keep the review of the informal solution separate from the review of its
Lean proof.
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

from .solve_spec import RepresentationRepairRequest, SemanticReview
from .solve_spec import (
    digest, informal_interpretation_hash, normalize_informal_nodes, normalize_outputs,
    normalize_requirements, normalize_spec, task_spec_hash,
)
from .core import state as _state_core
from .core.state import (
    _attempted, _clear_manifest_repairs, _dependent_closure, _event, _id, _invalidate_review, _key,
    _live_repair_ids, _reference_list, _report_digest, _source_obligations, _strategy_keys,
    _task_dependencies, _text, _validate_semantic_review, _yield_record, all_formal_tasks_complete,
    author_key, chunking_attempt_count, events_after, failure_state_context, has_yielded,
    open_source_issues, participates, pending_replan, source_issues_blocking_task,
)


def _current_representation_review_import():
    """Get the function that reads the current representation review."""
    from .solve_representation import current_representation_review
    return current_representation_review


def _policy_hash_import():
    """Get the function that calculates the verification policy hash."""
    from .solve_contract import policy_hash
    return policy_hash


def _queue_representation_review_import():
    """Get the function that requests a representation review."""
    from .solve_representation import queue_representation_review
    return queue_representation_review


_hooks = sys.modules[__name__]


SCHEMA_VERSION = 6
PHASES = {"solving", "solution_review", "chunking", "formalizing", "critic", "complete"}
STRATEGY_PHASES = {"solving", "formalizing"}
STRATEGY_STATUSES = {"registered", "claimed", "paused", "incorrect", "succeeded", "cancelled"}
INFORMAL_TASK_STATUSES = {"open", "result_available", "resolved", "blocked", "superseded", "cancelled"}
INFORMAL_RESULT_STATUSES = {"submitted", "supported", "objected", "incorporated", "superseded"}
SOLUTION_STATUSES = {"open", "review", "accepted"}
FORMAL_STATUSES = {"waiting", "active", "review", "approval_pending", "accepted"}
_ACTIVE_STRATEGIES = {"registered", "claimed", "paused"}
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_ARTIFACT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def state_path(forum_dir: Path) -> Path:
    return Path(forum_dir) / "solve-state.json"


def _default_state() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "run_id": "",
        "pipeline": "solve",
        "phase": "solving",
        "problem_sha256": "",
        "solution": {
            "revision": 1,
            "status": "open",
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
        "informal_tasks": {},
        "informal_results": {},
        "review_issues": {},
        "strategies": {},
        "findings": {},
        "obstacles": {},
        "questions": {},
        "solution_candidates": {},
        "formal_tasks": {},
        "task_yields": {},
        "worker_tasks": {},
        "worktree_checkpoints": {},
        "retired_tasks": {},
        "refinements": [],
        "representation_reviews": {},
        "file_reservations": {},
        "source_issues": {},
        "source_repairs": {},
        "replan_requests": {},
        "replan": None,
        "formalization_history": [],
        "formal_candidates": {},
        "manifest_repairs": {},
        "chunking_attempts": [],
        "critic_verdicts": [],
        "review_snapshots": {},
        "events": [],
    }


def _read_unlocked(forum_dir: Path) -> dict:
    path = state_path(forum_dir)
    if not path.exists():
        return _default_state()
    try:
        state = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return _default_state()
    base = _default_state()
    base.update(state)
    for key in (
        "informal_tasks", "informal_results", "review_issues",
        "strategies", "findings", "obstacles", "questions",
        "solution_candidates", "formal_tasks", "formal_candidates",
        "review_snapshots", "representation_reviews", "file_reservations",
        "source_issues", "source_repairs", "replan_requests", "retired_tasks",
        "task_yields", "worker_tasks", "worktree_checkpoints", "manifest_repairs",
    ):
        if not isinstance(base.get(key), dict):
            base[key] = {}
    # Early solve-runtime states called these records subgoals. They become
    # generalized informal tasks on first read without affecting prove state.
    for task_id, item in (state.get("subgoals") or {}).items():
        migrated = dict(item)
        migrated.setdefault("task_id", migrated.pop("subgoal_id", task_id))
        migrated.setdefault("kind", "subgoal")
        migrated.setdefault("status", "open")
        migrated.setdefault("resolved_result", None)
        base["informal_tasks"].setdefault(task_id, migrated)
    if not isinstance(base.get("events"), list):
        base["events"] = []
    if not isinstance(base.get("chunking_attempts"), list):
        base["chunking_attempts"] = []
    if not isinstance(base.get("critic_verdicts"), list):
        base["critic_verdicts"] = []
    for key in ("refinements", "formalization_history"):
        if not isinstance(base.get(key), list):
            base[key] = []
    base["task_yields"] = {
        author: {task_id: record for task_id, record in rows.items() if isinstance(record, dict)}
        for author, rows in base["task_yields"].items() if isinstance(rows, dict)
    }
    base["worktree_checkpoints"] = {
        author_key(author): {task_id: manifest for task_id, manifest in rows.items()
                             if isinstance(manifest, dict)}
        for author, rows in base["worktree_checkpoints"].items()
        if author_key(author) and isinstance(rows, dict)
    }
    solution = _default_state()["solution"]
    solution.update(base.get("solution") or {})
    base["solution"] = solution
    formalization = _default_state()["formalization"]
    formalization.update(base.get("formalization") or {})
    base["formalization"] = formalization
    for task in base["formal_tasks"].values():
        candidate_id = task.get("accepted_candidate")
        candidate = base["formal_candidates"].get(candidate_id, {})
        merged = candidate.get("status") == "merged"
        task.setdefault("outputs", ([{"declaration": task["lean_decl"], "file": task["lean_file"]}]
                                    if task.get("lean_decl") and task.get("lean_file") else []))
        task.setdefault("representation", {"status": "adopted" if task.get("lean_decl") else "missing",
                                            "candidate_id": candidate_id if merged else None})
        task.setdefault("verification", {"status": "verified" if merged and task.get("status") == "complete" else "pending",
                                          "candidate_id": candidate_id if merged else None})
        task.setdefault("faithfulness", {"status": "unreviewed", "verdict_id": None})
    return base


def load_state(forum_dir: Path) -> dict:
    return _read_unlocked(Path(forum_dir))


def _write_unlocked(forum_dir: Path, state: dict) -> None:
    return _state_core._write_unlocked(_hooks, 'solve', forum_dir, state)


def transaction(forum_dir: Path) -> Iterator[dict]:
    return _state_core.transaction(_hooks, 'solve', forum_dir)


def independent_reviewers(record: dict, verdict: str) -> set[str]:
    producer = author_key(record.get("author"))
    return {
        author_key(review.get("author"))
        for review in record.get("reviews", [])
        if review.get("verdict") == verdict
        and author_key(review.get("author"))
        and author_key(review.get("author")) != producer
    }


_FAILURE_OBSERVATION_FIELDS = (
    "main_sha", "contract_sha256", "environment_sha256", "source_sha256", "policy_sha256",
)


def formal_source(state: dict) -> dict:
    """Bind formalization to independently accepted paper bytes, never drafts."""
    solution = state.get("solution", {})
    candidate = state.get("solution_candidates", {}).get(solution.get("accepted_candidate"), {})
    if solution.get("status") != "accepted" or candidate.get("status") != "accepted":
        return {}
    return {
        "kind": "accepted_solution",
        "candidate_id": candidate["candidate_id"],
        "sha256": candidate["sha256"],
        "artifact_id": candidate["artifact_id"],
        "source_refs": [{"ref_id": f"paper:{candidate['candidate_id']}",
                         "kind": "complete_paper", "path": ".unity/source/PROOF.tex",
                         "artifact_id": candidate["artifact_id"], "sha256": candidate["sha256"]},
                        *[{"ref_id": part["result_id"], "kind": part.get("kind", "component"),
                           "artifact_id": part["artifact_id"], "sha256": part["sha256"]}
                          for part in candidate.get("components", [])]],
    }


def source_refs(state: dict) -> set[str]:
    """The accepted paper and incorporated components formalization must cover."""
    return {item["ref_id"] for item in formal_source(state).get("source_refs", [])}


def source_reference_ids(state: dict) -> set[str]:
    """Named accessor for source-reference identifiers used by worker routing."""
    return source_refs(state)


candidate_is_current = _MethodType(_state_core.candidate_is_current, _hooks)


def candidate_failure_key(candidate: dict, observation: dict | None) -> str | None:
    """Identify checked bytes and policy, never a submission/receipt or timestamp.

    The controller observes source/environment under the merge lock. Agents do
    not provide this observation through MCP. Missing context disables reuse.
    """
    return _state_core.candidate_failure_key(_hooks, candidate, observation)


matching_failed_candidate = _MethodType(_state_core.matching_failed_candidate, _hooks)


def strategy_is_current(state: dict, strategy: dict) -> bool:
    if strategy.get("phase") == "solving":
        return strategy.get("phase_revision") == state["solution"].get("revision")
    if strategy.get("phase") != "formalizing":
        return False
    source = formal_source(state)
    if (strategy.get("solution_candidate") != source.get("candidate_id")
            or strategy.get("solution_sha256") != source.get("sha256")):
        return False
    target = strategy.get("target")
    if not target:
        return strategy.get("phase_revision") == state["formalization"].get("revision")
    task = state.get("formal_tasks", {}).get(target, {})
    return bool(task and type(task.get("revision")) is int and task["revision"] > 0
                and strategy.get("task_revision") == task["revision"])


def _known_anchors(state: dict) -> set[str]:
    return source_refs(state) | {item["id"] for item in
        (state["formalization"].get("spec") or {}).get("anchors", [])}


def report_source_issue(forum_dir: Path, author: str, anchor_ids: list[str],
                        description: str, task_ids: list[str] | None = None) -> dict:
    anchors = _reference_list(anchor_ids, "anchor_ids")
    description = _text(description, "description")
    with transaction(forum_dir) as state:
        if state["phase"] not in {"chunking", "formalizing", "critic"}:
            raise ValueError("source issues require an active solve formalization")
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
    from .solve_representation import source_diagnosis_current
    return _state_core.ready_source_issues(source_diagnosis_current, state)


claim_source_issue = _MethodType(_state_core.claim_source_issue, _hooks)


def finish_source_repair_attempt(forum_dir: Path, issue_id: str, author: str,
                                 attempt_id: str, *, error: str = "") -> dict:
    with transaction(forum_dir) as state:
        issue = state["source_issues"].get(issue_id)
        if not issue:
            # A concurrent corrected-paper submission can retire this exact
            # worker between its final existence check and this transaction.
            # Preserve the archived evidence; never resurrect the old issue.
            for previous in reversed(state.get("formalization_history", [])):
                archived = (previous.get("source_issues") or {}).get(issue_id)
                if archived and any(
                    row.get("attempt_id") == attempt_id
                    and author_key(row.get("author")) == author_key(author)
                    for row in archived.get("attempts", [])
                ):
                    return {**deepcopy(archived), "status": "superseded", "owner": None}
            raise ValueError("unknown source issue")
        attempt = next((row for row in issue["attempts"] if row["attempt_id"] == attempt_id), None)
        if not attempt or author_key(attempt["author"]) != author_key(author):
            raise ValueError("unknown source repair attempt/owner")
        if attempt["status"] != "active":
            return deepcopy(issue)
        attempt.update(status="resolved" if issue.get("status") == "resolved" else
                       "proposed" if _live_repair_ids(issue) else "failed",
                       error=_text(error, "error", required=False), finished_at=time.time())
        if issue.get("status") not in {"resolved", "unresolved"} and author_key(issue.get("owner")) == author_key(author):
            issue.update(status="proposed" if _live_repair_ids(issue) else "open", owner=None)
        _event(state, "source_repair_attempt_finished", issue_id=issue_id, attempt_id=attempt_id,
               status=attempt["status"])
    return deepcopy(issue)


mark_source_issue_unresolved = _MethodType(_state_core.mark_source_issue_unresolved, _hooks)


recover_source_repairs = _MethodType(_state_core.recover_source_repairs, _hooks)


def submit_source_repair(forum_dir: Path, author: str, issue_id: str,
                         explanation: str, evidence: str, replacement: str = "",
                         artifact_id: str = "") -> dict:
    with transaction(forum_dir) as state:
        issue = state["source_issues"].get(issue_id)
        if not issue or issue["status"] == "resolved":
            raise ValueError("source issue is unknown or already resolved")
        if issue.get("owner") and author_key(issue["owner"]) != author_key(author):
            raise ValueError(f"source issue is owned by {issue['owner']}")
        source = formal_source(state)
        body = {"issue_id": issue_id, "author": _text(author, "author", 100),
                "explanation": _text(explanation, "explanation", 16000),
                "evidence": _text(evidence, "evidence", 16000),
                "replacement": _text(replacement, "replacement", 16000, required=False),
                "source_candidate": source["candidate_id"], "source_sha256": source["sha256"]}
        sha = digest(body)
        existing = next((item for item in state["source_repairs"].values() if item["sha256"] == sha), None)
        if existing:
            if existing["repair_id"] in issue.get("rejected_repair_ids", []):
                raise ValueError("critic rejected this repair; submit revised evidence or a corrected proposal")
            return deepcopy(existing)
        repair = {**body, "repair_id": _id("source-repair"), "sha256": sha,
                  "artifact_id": artifact_id, "created_at": time.time()}
        state["source_repairs"][repair["repair_id"]] = repair
        issue["repair_ids"].append(repair["repair_id"])
        issue["status"] = "proposed"
        _invalidate_review(state)
        _event(state, "source_repair_proposed", issue_id=issue_id, repair_id=repair["repair_id"], author=author)
        # Evidence is not authority to amend accepted mathematics. A corrected
        # paper must enter propose_source_fix and the independent solution gate.
        repair["status"] = "proposal_only"
    return deepcopy(repair)


repair_digest = _MethodType(_state_core.repair_digest, _hooks)


def initialize(forum_dir: Path, problem_sha256: str, main_sha: str, *, reset: bool = False) -> dict:
    if not _ARTIFACT_SHA_RE.fullmatch(problem_sha256):
        raise ValueError("problem_sha256 must be a full SHA-256")
    with transaction(forum_dir) as state:
        if reset or not state.get("run_id"):
            state.clear()
            state.update(_default_state())
            state["run_id"] = _id("solve")
            state["problem_sha256"] = problem_sha256
            state["formalization"]["main_sha"] = main_sha
            _event(state, "solve_initialized", problem_sha256=problem_sha256, main_sha=main_sha)
        elif state.get("problem_sha256") != problem_sha256:
            raise ValueError(
                "UNITY.md changed since this solve run began; start a fresh run without --continue"
            )
    return load_state(forum_dir)


def set_phase(forum_dir: Path, phase: str, *, reason: str = "") -> dict:
    return _state_core.set_phase(_hooks, 'solve', forum_dir, phase, reason=reason)


def create_informal_task(
    forum_dir: Path,
    author: str,
    kind: str,
    title: str,
    description: str,
    *,
    parent_id: str = "",
    dependencies: list[str] | None = None,
) -> dict:
    kind = _key(_text(kind, "kind", 80))
    title = _text(title, "title", 200)
    description = _text(description, "description")
    with transaction(forum_dir) as state:
        if state["phase"] != "solving":
            raise ValueError("informal tasks can only be created during solving")
        if parent_id and parent_id not in state["informal_tasks"]:
            raise ValueError(f"unknown parent task '{parent_id}'")
        dependencies = list(dict.fromkeys(dependencies or []))
        unknown = [item for item in dependencies if item not in state["informal_tasks"]]
        if unknown:
            raise ValueError("unknown informal-task dependencies: " + ", ".join(unknown))
        title_key = _key(title)
        for existing in state["informal_tasks"].values():
            if (
                existing.get("solution_revision") == state["solution"]["revision"]
                and existing.get("kind") == kind
                and existing.get("title_key") == title_key
                and existing.get("parent_id") == (parent_id or None)
                and existing.get("status") not in {"superseded", "cancelled"}
            ):
                return {"status": "duplicate", "task": existing}
        task_id = _id("task")
        item = {
            "task_id": task_id,
            "kind": kind,
            "author": _text(author, "author", 100),
            "title": title,
            "title_key": title_key,
            "description": description,
            "parent_id": parent_id or None,
            "dependencies": dependencies,
            "status": "open",
            "resolved_result": None,
            "solution_revision": state["solution"]["revision"],
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        state["informal_tasks"][task_id] = item
        _event(state, "informal_task_created", task_id=task_id, task_kind=kind,
               author=author, dependencies=dependencies)
    return {"status": "created", "task": item}


def create_subgoal(
    forum_dir: Path,
    author: str,
    title: str,
    description: str,
    *,
    parent_id: str = "",
    dependencies: list[str] | None = None,
) -> dict:
    """Compatibility alias for the initial solve-specific Forum API."""
    return create_informal_task(
        forum_dir, author, "subgoal", title, description,
        parent_id=parent_id, dependencies=dependencies,
    )["task"]


def ready_informal_tasks(state: dict) -> list[dict]:
    tasks = state.get("informal_tasks", {})
    revision = state.get("solution", {}).get("revision")
    return [
        task for task in tasks.values()
        if task.get("solution_revision") == revision
        and task.get("status") == "open"
        and all(tasks.get(dep, {}).get("status") == "resolved"
                for dep in task.get("dependencies", []))
    ]


def register_strategy(
    forum_dir: Path,
    author: str,
    description: str,
    *,
    target: str = "",
    family: str = "",
    central_claim: str = "",
) -> dict:
    description = _text(description, "description")
    family_key = _key(family)
    claim_key = _key(central_claim)
    with transaction(forum_dir) as state:
        phase = state["phase"]
        if phase not in STRATEGY_PHASES:
            raise ValueError("strategies can only be registered during solving or formalizing")
        revision = (
            state["solution"]["revision"] if phase == "solving"
            else state["formalization"]["revision"]
        )
        if target:
            collection = state["informal_tasks"] if phase == "solving" else state["formal_tasks"]
            if target not in collection:
                raise ValueError(f"unknown {phase} target '{target}'")
            expected_status = "open" if phase == "solving" else "pending"
            if collection[target].get("status") != expected_status:
                raise ValueError(
                    f"{phase} target '{target}' is {collection[target].get('status')}, "
                    "not accepting new strategies"
                )
        description_key = re.sub(r"\s+", " ", description.casefold()).strip()
        for existing in state["strategies"].values():
            if (
                existing.get("phase") == phase
                and strategy_is_current(state, existing)
                and existing.get("target", "") == target
                and existing.get("status") in _ACTIVE_STRATEGIES
                and (
                    (family_key and existing.get("family_key") == family_key)
                    or (claim_key and existing.get("central_claim_key") == claim_key)
                    or existing.get("description_key") == description_key
                )
            ):
                return {"status": "duplicate", "strategy": existing}
        strategy_id = _id("strategy")
        strategy = {
            "strategy_id": strategy_id,
            "phase": phase,
            "phase_revision": revision,
            "task_revision": state["formal_tasks"].get(target, {}).get("revision") if phase == "formalizing" else None,
            "solution_candidate": formal_source(state).get("candidate_id") if phase == "formalizing" else None,
            "solution_sha256": formal_source(state).get("sha256") if phase == "formalizing" else None,
            "target": target,
            "description": description,
            "description_key": description_key,
            "family": _text(family, "family", 120, required=False),
            "family_key": family_key,
            "central_claim": _text(central_claim, "central_claim", 300, required=False),
            "central_claim_key": claim_key,
            "creator": _text(author, "author", 100),
            "owner": None,
            "assistants": [],
            "status": "registered",
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        state["strategies"][strategy_id] = strategy
        _event(state, "strategy_registered", strategy_id=strategy_id, author=author,
               phase=phase, target=target)
    return {"status": "registered", "strategy": strategy}


def claim_strategy(forum_dir: Path, strategy_id: str, author: str) -> dict:
    with transaction(forum_dir) as state:
        strategy = state["strategies"].get(strategy_id)
        if not strategy:
            raise ValueError(f"unknown strategy '{strategy_id}'")
        if strategy["phase"] != state["phase"]:
            raise ValueError("strategy belongs to a different phase")
        if not strategy_is_current(state, strategy):
            raise ValueError("strategy belongs to an obsolete revision")
        active_owned = next((
            item for item in state["strategies"].values()
            if item.get("strategy_id") != strategy_id
            and item.get("phase") == strategy["phase"]
            and author_key(item.get("owner")) == author_key(author)
            and item.get("status") == "claimed"
        ), None)
        if active_owned is not None:
            return {
                "status": "agent_busy",
                "strategy": strategy,
                "active_strategy": active_owned,
            }
        if strategy["status"] == "claimed":
            if author_key(strategy["owner"]) == author_key(author):
                return {"status": "claimed", "strategy": strategy, "idempotent": True}
            return {"status": "conflict", "strategy": strategy, "owner": strategy["owner"]}
        if strategy["status"] != "registered":
            raise ValueError(f"strategy is {strategy['status']}, not claimable")
        target_task = state["informal_tasks"].get(strategy.get("target", ""), {})
        if strategy["phase"] == "solving" and target_task.get("kind") == "synthesis":
            active_synthesis = next((
                item for item in state["strategies"].values()
                if item.get("strategy_id") != strategy_id
                and item.get("phase") == "solving"
                and item.get("target") == strategy.get("target")
                and item.get("status") == "claimed"
            ), None)
            if active_synthesis is not None:
                return {
                    "status": "task_conflict",
                    "strategy": strategy,
                    "task": target_task,
                    "active_strategy": active_synthesis,
                    "owner": active_synthesis.get("owner"),
                }
        strategy["status"] = "claimed"
        strategy["owner"] = _text(author, "author", 100)
        if strategy["phase"] == "formalizing":
            strategy["attempted_by"] = sorted(set(strategy.get("attempted_by", [])) | {author_key(author)})
        strategy["updated_at"] = time.time()
        _event(state, "strategy_claimed", strategy_id=strategy_id, author=author,
               phase=strategy["phase"], target=strategy["target"])
        if (
            strategy["phase"] == "solving"
            and state["informal_tasks"].get(strategy["target"], {}).get("kind") == "synthesis"
        ):
            _event(state, "synthesis_started", strategy_id=strategy_id,
                   task_id=strategy["target"], author=author)
    return {"status": "claimed", "strategy": strategy}


def assist_strategy(forum_dir: Path, strategy_id: str, author: str, contribution: str = "") -> dict:
    with transaction(forum_dir) as state:
        strategy = state["strategies"].get(strategy_id)
        if (not strategy or strategy.get("status") != "claimed"
                or (strategy.get("phase") == "formalizing" and
                    (state["phase"] != "formalizing" or not strategy_is_current(state, strategy)))):
            raise ValueError("strategy is not actively claimed")
        if not participates(strategy, author):
            strategy["assistants"].append(_text(author, "author", 100))
        if strategy.get("phase") == "formalizing":
            strategy["attempted_by"] = sorted(set(strategy.get("attempted_by", [])) | {author_key(author)})
        strategy["updated_at"] = time.time()
        _event(state, "strategy_assisted", strategy_id=strategy_id, author=author,
               phase=strategy["phase"], target=strategy["target"],
               contribution=_text(contribution, "contribution", 1000, required=False))
    return {"status": "assisting", "strategy": strategy}


def release_strategy(
    forum_dir: Path,
    strategy_id: str,
    author: str,
    *,
    reason: str = "",
    incorrect: bool = False,
) -> dict:
    with transaction(forum_dir) as state:
        strategy = state["strategies"].get(strategy_id)
        if not strategy:
            raise ValueError(f"unknown strategy '{strategy_id}'")
        if author_key(strategy.get("owner")) != author_key(author):
            raise ValueError("only the strategy owner can release it")
        if strategy.get("phase") == "formalizing":
            strategy["attempted_by"] = sorted(set(strategy.get("attempted_by", [])) | {author_key(author)})
        strategy["status"] = "incorrect" if incorrect else "registered"
        strategy["owner"] = None
        strategy["updated_at"] = time.time()
        _event(state, "strategy_incorrect" if incorrect else "strategy_released",
               strategy_id=strategy_id, author=author,
               reason=_text(reason, "reason", 2000, required=incorrect))
    return {"status": strategy["status"], "strategy": strategy}


release_author_claims = _MethodType(_state_core.release_author_claims, _hooks)


def submit_informal_result(
    forum_dir: Path,
    author: str,
    task_id: str,
    strategy_id: str,
    artifact_id: str,
    sha256: str,
    source_path: str,
    summary: str,
    *,
    kind: str = "",
    supersedes: str = "",
) -> dict:
    """Publish one immutable mathematical or paper component."""
    if not _ARTIFACT_SHA_RE.fullmatch(sha256):
        raise ValueError("sha256 must be a full SHA-256")
    with transaction(forum_dir) as state:
        if state["phase"] != "solving":
            raise ValueError("informal results can only be submitted during solving")
        task = state["informal_tasks"].get(task_id)
        if not task or task.get("solution_revision") != state["solution"]["revision"]:
            raise ValueError("informal result targets an unknown or stale task")
        if task.get("status") in {"superseded", "cancelled"}:
            raise ValueError(f"informal task is {task['status']}")
        strategy = state["strategies"].get(strategy_id)
        if (
            not strategy
            or strategy.get("phase") != "solving"
            or strategy.get("target") != task_id
            or strategy.get("phase_revision") != state["solution"]["revision"]
        ):
            raise ValueError("result strategy does not target this informal task")
        if not participates(strategy, author):
            raise ValueError("result author does not own or assist the strategy")
        if supersedes:
            old = state["informal_results"].get(supersedes)
            if not old or old.get("task_id") != task_id:
                raise ValueError("superseded result must belong to the same task")
        for existing in state["informal_results"].values():
            if existing.get("task_id") != task_id:
                continue
            if (
                existing.get("sha256") == sha256
                and existing.get("status") in {"submitted", "supported", "incorporated"}
            ):
                return {"status": "duplicate", "result": existing}
            if existing.get("status") in {"submitted", "supported", "incorporated"}:
                return {"status": "conflict", "result": existing}
        if strategy.get("status") != "claimed":
            raise ValueError("result strategy is no longer actively claimed")
        _require_dependencies(state, task)
        result_id = _id("result")
        result = {
            "result_id": result_id,
            "task_id": task_id,
            "strategy_id": strategy_id,
            "author": _text(author, "author", 100),
            "kind": _key(kind) or task.get("kind", "component"),
            "artifact_id": _text(artifact_id, "artifact_id", 100),
            "sha256": sha256,
            "source_path": _text(source_path, "source_path", 1000),
            "summary": _text(summary, "summary", 3000),
            "solution_revision": state["solution"]["revision"],
            "supersedes": supersedes or None,
            "status": "submitted",
            "reviews": [],
            "created_at": time.time(),
        }
        if supersedes:
            state["informal_results"][supersedes]["status"] = "superseded"
        state["informal_results"][result_id] = result
        task["status"] = "result_available"
        task["updated_at"] = time.time()
        for item in state["strategies"].values():
            if (
                item.get("phase") == "solving"
                and item.get("target") == task_id
                and item.get("status") in _ACTIVE_STRATEGIES
            ):
                item["paused_from"] = item["status"]
                item["status"] = "paused"
        _event(state, "informal_result_submitted", result_id=result_id,
               task_id=task_id, author=author, strategy_id=strategy_id)
    return {"status": "submitted", "result": result}


def review_informal_result(
    forum_dir: Path,
    result_id: str,
    author: str,
    verdict: str,
    review: str,
) -> dict:
    verdict = verdict.strip().casefold()
    if verdict not in {"support", "object"}:
        raise ValueError("verdict must be support or object")
    with transaction(forum_dir) as state:
        if state["phase"] != "solving":
            raise ValueError("component review is closed; review the submitted paper instead")
        result = state["informal_results"].get(result_id)
        if not result or result.get("status") not in {"submitted", "supported"}:
            raise ValueError("informal result is not reviewable")
        task = state["informal_tasks"][result["task_id"]]
        if (
            task.get("solution_revision") != state["solution"]["revision"]
            or task.get("status") in {"superseded", "cancelled"}
        ):
            raise ValueError("informal result targets a stale or closed task")
        if author_key(result.get("author")) == author_key(author):
            raise ValueError("authors cannot review their own informal result")
        if any(
            author_key(item.get("author")) == author_key(author)
            for item in result.get("reviews", [])
        ):
            raise ValueError("reviewer already reviewed this informal result")
        if verdict == "support":
            _require_dependencies(state, task)
        item = {
            "review_id": _id("result-review"),
            "author": _text(author, "author", 100),
            "verdict": verdict,
            "review": _text(review, "review", 3000),
            "timestamp": time.time(),
        }
        result["reviews"].append(item)
        if verdict == "support":
            result["status"] = "supported"
            task["status"] = "resolved"
            task["resolved_result"] = result_id
            for strategy in state["strategies"].values():
                if (
                    strategy.get("phase") == "solving"
                    and strategy.get("target") == task["task_id"]
                    and strategy.get("status") in _ACTIVE_STRATEGIES
                ):
                    strategy["status"] = (
                        "succeeded" if strategy["strategy_id"] == result["strategy_id"]
                        else "cancelled"
                    )
                    strategy.pop("paused_from", None)
            for obstacle in state["obstacles"].values():
                if obstacle.get("status") == "open" and obstacle.get("target") == task["task_id"]:
                    obstacle["status"] = "resolved"
                    obstacle["resolved_by"] = result_id
            if task.get("kind") == "counterexample_check" and task.get("parent_id"):
                parent = state["informal_tasks"].get(task["parent_id"])
                if parent and parent.get("status") not in {"resolved", "superseded", "cancelled"}:
                    parent["status"] = "superseded"
                    parent["superseded_by"] = result_id
                    parent["supersession_reason"] = (
                        f"supported counterexample check {task['task_id']}"
                    )
                    parent["updated_at"] = time.time()
                    for strategy in state["strategies"].values():
                        if (
                            strategy.get("phase") == "solving"
                            and strategy.get("target") == parent["task_id"]
                            and strategy.get("status") in _ACTIVE_STRATEGIES
                        ):
                            strategy["status"] = "cancelled"
                            strategy["cancellation_reason"] = parent["supersession_reason"]
                            strategy["updated_at"] = time.time()
                    _event(
                        state,
                        "informal_task_superseded",
                        task_id=parent["task_id"],
                        superseded_by=result_id,
                        reason=parent["supersession_reason"],
                    )
            _event(state, "informal_task_resolved", task_id=task["task_id"],
                   result_id=result_id, author=author)
        else:
            result["status"] = "objected"
            task["status"] = "open"
            task["resolved_result"] = None
            for strategy in state["strategies"].values():
                if (
                    strategy.get("phase") == "solving"
                    and strategy.get("target") == task["task_id"]
                    and strategy.get("status") == "paused"
                ):
                    strategy["status"] = strategy.pop("paused_from", "registered")
            _event(state, "informal_task_reopened", task_id=task["task_id"],
                   result_id=result_id, author=author, reason=review[:1000])
            _invalidate_dependents(
                state, task["task_id"], f"dependency result {result_id} was objected to",
            )
        task["updated_at"] = time.time()
        _event(state, f"informal_result_{'supported' if verdict == 'support' else 'objected'}",
               result_id=result_id, task_id=task["task_id"], author=author,
               review=review[:1000])
    return {"result": result, "review": item, "task": task}


def _require_component(
    state: dict, result_id: str, ancestors: frozenset[str] = frozenset(),
) -> dict:
    result = state["informal_results"].get(result_id)
    if (
        not result
        or result.get("status") not in {"supported", "incorporated"}
        or any(review.get("verdict") == "object" for review in result.get("reviews", []))
        or not independent_reviewers(result, "support")
    ):
        raise ValueError(f"component '{result_id}' is unavailable")
    if result_id in ancestors:
        raise ValueError("component dependencies contain a cycle")
    task = state["informal_tasks"].get(result["task_id"])
    if not task:
        raise ValueError(f"component '{result_id}' has no producer task")
    # Earlier incorporated components remain usable in an accepted-paper spot fix.
    # Their producer tasks belong to the previous revision and may be superseded.
    for dependency in task.get("dependencies", []):
        dependency_result = state["informal_tasks"].get(dependency, {}).get("resolved_result")
        if not dependency_result:
            raise ValueError(f"unresolved component dependency '{dependency}'")
        _require_component(state, dependency_result, ancestors | {result_id})
    return result


def _require_dependencies(state: dict, task: dict) -> None:
    for dependency in task.get("dependencies", []):
        prerequisite = state["informal_tasks"].get(dependency, {})
        if prerequisite.get("status") != "resolved":
            raise ValueError(f"dependency '{dependency}' is not resolved")
        _require_component(state, prerequisite.get("resolved_result", ""))


def _invalidate_dependents(state: dict, source_task: str, reason: str) -> None:
    tasks = state["informal_tasks"]
    affected = {source_task}
    while True:
        more = {
            task_id for task_id, task in tasks.items()
            if task_id not in affected
            and task.get("solution_revision") == state["solution"]["revision"]
            and task.get("status") not in {"superseded", "cancelled"}
            and affected.intersection(task.get("dependencies", []))
        }
        if not more:
            break
        affected |= more
    for task_id in affected - {source_task}:
        tasks[task_id].update(
            status="open", resolved_result=None,
            invalidation_reason=reason, updated_at=time.time(),
        )
        for result in state["informal_results"].values():
            if (
                result.get("task_id") == task_id
                and result.get("status") in {"submitted", "supported", "incorporated"}
            ):
                result.update(status="superseded", supersession_reason=reason)
        for strategy in state["strategies"].values():
            if (
                strategy.get("phase") == "solving"
                and strategy.get("target") == task_id
                and strategy.get("status") in _ACTIVE_STRATEGIES
            ):
                strategy.update(status="cancelled", cancellation_reason=reason)
        _event(state, "informal_task_invalidated", task_id=task_id, reason=reason)


publish_finding = _MethodType(_state_core.publish_finding, _hooks)
report_obstacle = _MethodType(_state_core.report_obstacle, _hooks)
ask_question = _MethodType(_state_core.ask_question, _hooks)
answer_question = _MethodType(_state_core.answer_question, _hooks)


def submit_solution_candidate(
    forum_dir: Path,
    author: str,
    artifact_id: str,
    sha256: str,
    source_path: str,
    *,
    strategy_id: str = "",
    notes: str = "",
    supersedes: str = "",
    replace_accepted: bool = False,
    component_ids: list[str] | None = None,
) -> dict:
    if not _ARTIFACT_SHA_RE.fullmatch(sha256):
        raise ValueError("sha256 must be a full SHA-256")
    with transaction(forum_dir) as state:
        phase = state["phase"]
        if phase != "solving" and not replace_accepted:
            raise ValueError("solution candidates can only be submitted during solving")
        if replace_accepted:
            previous_accepted = state["solution"].get("accepted_candidate")
            if not previous_accepted:
                raise ValueError("there is no accepted solution to replace")
            supersedes = supersedes or previous_accepted
            previous_components = list(
                state["solution_candidates"].get(previous_accepted, {}).get("components", [])
            )
            _reopen_solution_in_tx(state, author, notes or "source correction proposed")
            if component_ids is None:
                component_ids = [item["result_id"] for item in previous_components]
        if not supersedes:
            rejected = [
                item for item in state["solution_candidates"].values()
                if item.get("status") == "rejected"
                and item.get("solution_revision") == state["solution"]["revision"]
            ]
            if rejected:
                supersedes = max(rejected, key=lambda item: item.get("created_at", 0))["candidate_id"]
        current_id = state["solution"].get("current_candidate")
        if current_id:
            current = state["solution_candidates"].get(current_id, {})
            if current.get("status") in {"submitted", "review"}:
                if (
                    current.get("sha256") == sha256
                    and author_key(current.get("author")) == author_key(author)
                ):
                    return {"status": "submitted", "candidate": current, "idempotent": True}
                return {"status": "conflict", "candidate": current}
        if strategy_id:
            strategy = state["strategies"].get(strategy_id)
            if not strategy or strategy.get("phase") != "solving":
                raise ValueError("candidate strategy is not a solving strategy")
            if not participates(strategy, author):
                raise ValueError("candidate author does not own or assist the strategy")
        if supersedes and supersedes not in state["solution_candidates"]:
            raise ValueError(f"unknown superseded candidate '{supersedes}'")
        if component_ids is None:
            component_ids = [
                result_id for result_id, result in state["informal_results"].items()
                if result.get("solution_revision") == state["solution"]["revision"]
                and result.get("status") in {"supported", "incorporated"}
            ]
        component_ids = list(dict.fromkeys(component_ids))
        components = []
        for result_id in component_ids:
            result = _require_component(state, result_id)
            components.append({
                "result_id": result_id,
                "task_id": result["task_id"],
                "artifact_id": result["artifact_id"],
                "sha256": result["sha256"],
                "kind": result.get("kind", "component"),
                "summary": result.get("summary", ""),
            })
        candidate_id = _id("solution")
        candidate = {
            "candidate_id": candidate_id,
            "author": _text(author, "author", 100),
            "artifact_id": _text(artifact_id, "artifact_id", 100),
            "sha256": sha256,
            "source_path": source_path,
            "strategy_id": strategy_id or None,
            "notes": _text(notes, "notes", 2000, required=False),
            "supersedes": supersedes or None,
            "components": components,
            "solution_revision": state["solution"]["revision"],
            "status": "review",
            "reviews": [],
            "created_at": time.time(),
        }
        state["solution_candidates"][candidate_id] = candidate
        state["solution"]["current_candidate"] = candidate_id
        state["solution"]["status"] = "review"
        state["phase"] = "solution_review"
        for strategy in state["strategies"].values():
            if strategy.get("phase") == "solving" and strategy.get("status") in _ACTIVE_STRATEGIES:
                strategy["paused_from"] = strategy["status"]
                strategy["status"] = "paused"
        _event(state, "solution_candidate_submitted", candidate_id=candidate_id,
               author=author, sha256=sha256)
    return {"status": "submitted", "candidate": candidate}


def review_solution_candidate(
    forum_dir: Path,
    candidate_id: str,
    author: str,
    verdict: str,
    review: str,
    *,
    evidence: str = "",
    issues: list[dict] | None = None,
) -> dict:
    verdict = verdict.strip().casefold()
    if verdict not in {"approve", "object"}:
        raise ValueError("verdict must be approve or object")
    with transaction(forum_dir) as state:
        candidate = state["solution_candidates"].get(candidate_id)
        if not candidate or candidate.get("status") != "review":
            raise ValueError("candidate is not under review")
        if author_key(candidate["author"]) == author_key(author):
            raise ValueError("candidate authors cannot review their own candidate")
        if any(
            author_key(item["author"]) == author_key(author)
            for item in candidate["reviews"]
        ):
            raise ValueError("reviewer already submitted a verdict for this candidate")
        item = {
            "review_id": _id("review"),
            "author": _text(author, "author", 100),
            "verdict": verdict,
            "review": _text(review, "review"),
            "evidence": _text(evidence, "evidence", 4000, required=False),
            "timestamp": time.time(),
            "issues": [],
        }
        if verdict == "object":
            raw_issues = issues or [{"kind": "general", "description": review}]
            for raw in raw_issues:
                if not isinstance(raw, dict):
                    raise ValueError("each review issue must be an object")
                issue_id = _id("issue")
                component_ids = list(dict.fromkeys(raw.get("component_ids") or []))
                candidate_components = {part["result_id"] for part in candidate.get("components", [])}
                unknown = [part for part in component_ids if part not in candidate_components]
                if unknown:
                    raise ValueError("review issue names unknown candidate components: " + ", ".join(unknown))
                issue = {
                    "issue_id": issue_id,
                    "candidate_id": candidate_id,
                    "kind": _key(raw.get("kind") or "general"),
                    "description": _text(raw.get("description") or review, "issue description", 3000),
                    "component_ids": component_ids,
                    "author": _text(author, "author", 100),
                    "status": "open",
                    "solution_revision": state["solution"]["revision"],
                    "repair_task": None,
                    "created_at": time.time(),
                }
                component_task_by_result = {
                    part["result_id"]: part["task_id"]
                    for part in candidate.get("components", [])
                }
                repair_dependencies = list(dict.fromkeys(
                    component_task_by_result[result_id]
                    for result_id in component_ids
                    if result_id in component_task_by_result
                ))
                task_id = _id("task")
                task = {
                    "task_id": task_id,
                    "kind": "paper_edit" if issue["kind"] == "exposition" else "review_fix",
                    "author": author,
                    "title": f"Repair {issue['kind']} in {candidate_id}",
                    "title_key": _key(f"repair {issue['kind']} {candidate_id}"),
                    "description": issue["description"],
                    "parent_id": None,
                    "dependencies": repair_dependencies,
                    "status": "open",
                    "resolved_result": None,
                    "solution_revision": state["solution"]["revision"],
                    "candidate_id": candidate_id,
                    "review_issue_id": issue_id,
                    "created_at": time.time(),
                    "updated_at": time.time(),
                }
                issue["repair_task"] = task_id
                state["review_issues"][issue_id] = issue
                state["informal_tasks"][task_id] = task
                item["issues"].append(issue_id)
                _event(state, "review_issue_created", issue_id=issue_id,
                       candidate_id=candidate_id, task_id=task_id, issue_kind=issue["kind"])
        candidate["reviews"].append(item)
        _event(state, "solution_candidate_reviewed", candidate_id=candidate_id,
               author=author, verdict=verdict)
    return {"candidate": candidate, "review": item}


def accept_solution_candidate(forum_dir: Path, candidate_id: str, author: str) -> dict:
    with transaction(forum_dir) as state:
        candidate = state["solution_candidates"].get(candidate_id)
        if not candidate or candidate.get("status") != "review":
            raise ValueError("candidate is not reviewable")
        if (
            state["phase"] != "solution_review"
            or state["solution"].get("current_candidate") != candidate_id
        ):
            raise ValueError("candidate is no longer the current paper under review")
        if not independent_reviewers(candidate, "approve"):
            raise ValueError("candidate has no independent approval")
        if any(item.get("verdict") == "object" for item in candidate["reviews"]):
            raise ValueError("candidate has an unresolved objection")
        for part in candidate.get("components", []):
            result = _require_component(state, part["result_id"])
            if (
                result["sha256"] != part["sha256"]
                or result["artifact_id"] != part["artifact_id"]
            ):
                raise ValueError(f"component '{part['result_id']}' changed")
        candidate["status"] = "accepted"
        candidate["accepted_at"] = time.time()
        state["solution"].update({
            "status": "accepted",
            "accepted_candidate": candidate_id,
            "current_candidate": candidate_id,
            "previous_candidate": state["solution"].get("previous_candidate"),
            "reopen_reason": "",
        })
        state["phase"] = "chunking"
        included = {item["result_id"] for item in candidate.get("components", [])}
        for result_id in included:
            result = state["informal_results"].get(result_id)
            if result:
                result["status"] = "incorporated"
                task = state["informal_tasks"].get(result.get("task_id"), {})
                task["status"] = "resolved"
                task["resolved_result"] = result_id
                task["updated_at"] = time.time()
        for obstacle in state["obstacles"].values():
            if obstacle.get("status") == "open" and obstacle.get("phase") == "solving":
                obstacle["status"] = "resolved"
                obstacle["resolved_by"] = candidate_id
        lineage: set[str] = set()
        ancestor = candidate.get("supersedes")
        while ancestor and ancestor not in lineage:
            lineage.add(ancestor)
            ancestor = state["solution_candidates"].get(ancestor, {}).get("supersedes")
        for issue in state["review_issues"].values():
            if issue.get("status") == "open" and issue.get("candidate_id") in lineage:
                issue["status"] = "resolved"
                issue["resolved_by"] = candidate_id
                repair = state["informal_tasks"].get(issue.get("repair_task"), {})
                if repair and repair.get("status") not in {"superseded", "cancelled"}:
                    repair["status"] = "resolved"
                    repair["updated_at"] = time.time()
        for task in state["informal_tasks"].values():
            if (
                task.get("solution_revision") == state["solution"]["revision"]
                and task.get("status") in {"open", "result_available", "blocked"}
            ):
                task.update(
                    status="superseded",
                    superseded_by=candidate_id,
                    cancellation_reason="accepted complete informal solution",
                    updated_at=time.time(),
                )
                _event(state, "informal_task_superseded",
                       task_id=task["task_id"], superseded_by=candidate_id,
                       reason=task["cancellation_reason"])
        for strategy in state["strategies"].values():
            if strategy.get("phase") == "solving" and strategy.get("status") in _ACTIVE_STRATEGIES:
                strategy["status"] = "succeeded" if strategy.get("strategy_id") == candidate.get("strategy_id") else "cancelled"
                strategy.pop("paused_from", None)
        _event(state, "solution_candidate_accepted", candidate_id=candidate_id, author=author,
               sha256=candidate["sha256"])
    return candidate


def reject_solution_candidate(forum_dir: Path, candidate_id: str, author: str, reason: str) -> dict:
    with transaction(forum_dir) as state:
        candidate = state["solution_candidates"].get(candidate_id)
        if not candidate or candidate.get("status") != "review":
            raise ValueError("candidate is not reviewable")
        candidate["status"] = "rejected"
        candidate["rejection_reason"] = _text(reason, "reason")
        state["solution"].update({"status": "open", "current_candidate": None,
                                  "accepted_candidate": None, "reopen_reason": reason})
        state["phase"] = "solving"
        for strategy in state["strategies"].values():
            if strategy.get("phase") == "solving" and strategy.get("status") == "paused":
                strategy["status"] = strategy.pop("paused_from", "registered")
        _event(state, "solution_candidate_rejected", candidate_id=candidate_id,
               author=author, reason=reason)
    return candidate


def _reopen_solution_in_tx(state: dict, author: str, reason: str) -> None:
    accepted = state["solution"].get("accepted_candidate")
    live_records = (
        "formal_tasks", "task_yields", "worker_tasks", "worktree_checkpoints",
        "retired_tasks", "refinements", "representation_reviews", "file_reservations",
        "source_issues", "source_repairs", "replan_requests", "replan",
    )
    state.setdefault("formalization_history", []).append({
        "solution_candidate": accepted,
        "reason": reason,
        "author": author,
        "timestamp": time.time(),
        "formalization": deepcopy(state["formalization"]),
        **{key: deepcopy(state.get(key)) for key in live_records},
    })
    _invalidate_review(state)
    for candidate in state["formal_candidates"].values():
        if candidate.get("status") in {"submitted", "merging"}:
            candidate.update(status="superseded", supersession_reason="accepted paper reopened")
    for attempt in state["chunking_attempts"]:
        if attempt.get("candidate_id") == accepted:
            attempt["obsolete"] = True
            if attempt.get("status") == "active":
                attempt.update(status="superseded", reason="accepted paper reopened", completed_at=time.time())
    defaults = _default_state()
    for key in live_records:
        state[key] = defaults[key]
    state.pop("chunking_failure", None)
    state["solution"] = {
        "revision": int(state["solution"].get("revision", 0)) + 1,
        "status": "open",
        "current_candidate": None,
        "accepted_candidate": None,
        "previous_candidate": accepted,
        "reopen_reason": _text(reason, "reason"),
    }
    state["formalization"] = {
        "revision": int(state["formalization"].get("revision", 0)) + 1,
        "status": "waiting",
        "solution_candidate": None,
        "solution_sha256": "",
        "main_sha": state["formalization"].get("main_sha", ""),
        "contract": None,
        "requirements": [],
        "review_snapshot": None,
        "pending_verdict_id": None,
    }
    # The new paper has a fresh live DAG. Historical accepted candidates,
    # Lean commits, artifacts and archived graph evidence remain retrievable.
    for task in state["informal_tasks"].values():
        if task.get("status") not in {"superseded", "cancelled"}:
            task["status"] = "superseded"
    for issue in state["review_issues"].values():
        if issue.get("status") == "open":
            issue["status"] = "superseded"
    for strategy in state["strategies"].values():
        if strategy.get("status") in _ACTIVE_STRATEGIES:
            strategy["status"] = "cancelled"
    state["phase"] = "solving"
    _event(state, "solution_reopened", author=author, reason=reason,
           previous_candidate=accepted, solution_revision=state["solution"]["revision"])


def reopen_solution(forum_dir: Path, author: str, reason: str) -> dict:
    with transaction(forum_dir) as state:
        _reopen_solution_in_tx(state, author, reason)
    return load_state(forum_dir)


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


def _invalidate_formal_tasks(state: dict, seeds: set[str], *, reason: str) -> set[str]:
    """Invalidate representations, including actual kernel meaning dependencies."""
    from .solve_contract import invalidate_bindings

    tasks = state["formal_tasks"]
    affected = _dependent_closure(tasks, seeds)
    contract = state["formalization"]["contract"]
    while True:
        contract, kernel_affected = invalidate_bindings(contract, affected)
        expanded = _dependent_closure(tasks, affected | set(kernel_affected))
        if expanded == affected:
            break
        affected = expanded
    state["formalization"]["contract"] = contract
    for task_id in affected & tasks.keys():
        task = tasks[task_id]
        _clear_manifest_repairs(state, task_id, status="superseded")
        task.setdefault("history", []).append({"revision": task.get("revision", 1),
            "reason": reason, "timestamp": time.time(), "outputs": deepcopy(task.get("outputs", [])),
            "representation": deepcopy(task.get("representation")),
            "verification": deepcopy(task.get("verification")), "faithfulness": deepcopy(task.get("faithfulness")),
            "accepted_candidate": task.get("accepted_candidate")})
        task.update(revision=task.get("revision", 1) + 1, status="pending", accepted_candidate=None,
                    outputs=[], lean_decl="", lean_file="")
        task["representation"] = {"status": "stale", "candidate_id": None}
        task["verification"] = {"status": "stale", "candidate_id": None}
        task["faithfulness"] = {"status": "stale", "verdict_id": None}
    for candidate in state["formal_candidates"].values():
        if candidate.get("task_id") in affected and candidate.get("status") in {"submitted", "merging"}:
            candidate.update(status="superseded", supersession_reason=reason)
    for strategy in state["strategies"].values():
        if (strategy.get("phase") == "formalizing" and strategy.get("target") in affected
                and strategy.get("status") in _ACTIVE_STRATEGIES):
            strategy.update(status="cancelled", cancellation_reason=reason)
    _invalidate_review(state)
    return affected


def _adopt_repairs(state, spec) -> None:
    adopted = {key for row in spec["arguments"] for key in row["repair_ids"]}
    if adopted:
        raise ValueError("source repairs cannot amend accepted mathematics; use propose_source_fix "
                         "and obtain independent paper approval, or reopen_solving")
    if open_source_issues(state):
        raise ValueError("resolve source diagnosis before replanning; source defects require "
                         "a corrected, independently accepted paper")


def prepare_informal_plan(state: dict, dag: dict, *, main_sha: str, contract: dict,
                          attempt_id: str | None = None) -> dict:
    """Prepare the new plan without a change to the saved state."""
    return _state_core.prepare_informal_plan(
        _hooks, "solve", state, dag, main_sha=main_sha, contract=contract,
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


def _check_refinement_repairs(spec: dict) -> None:
    """Reject a change that applies a source repair to accepted mathematics."""
    if any(row["repair_ids"] for row in spec["arguments"]):
        raise ValueError("source repairs cannot amend accepted mathematics; use propose_source_fix")


def refine_chunks(forum_dir: Path, author: str, expected_revision: int, changes: ChunkRefinement) -> dict:
    """Check and apply all changes to the informal graph in one transaction."""
    return _state_core._refine_chunks(
        _hooks, forum_dir, author, expected_revision, changes, solve=True,
    )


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
    with transaction(forum_dir) as state:
        if state["phase"] != "chunking":
            raise ValueError("formal tasks can only be initialized during chunking")
        source = formal_source(state)
        if source.get("candidate_id") != solution_candidate:
            raise ValueError("formal task graph does not target the bound formalization source")
        if source.get("sha256") != solution_sha256:
            raise ValueError("formal task graph does not match the bound source SHA-256")
        if not _FULL_SHA_RE.fullmatch(main_sha):
            raise ValueError("formalization requires a full main commit")
        if not chunks:
            raise ValueError("formalization DAG contains no chunks")
        ids = [str(chunk.get("id") or "").strip() for chunk in chunks]
        if any(not item for item in ids) or len(set(ids)) != len(ids):
            raise ValueError("formalization chunks require unique nonempty ids")
        tasks = {}
        declarations = set()
        refs = source_refs(state)
        for chunk in chunks:
            task_id = str(chunk["id"])
            dependencies = [str(item) for item in chunk.get("dependencies", [])]
            unknown = [item for item in dependencies if item not in ids]
            if unknown:
                raise ValueError(f"task {task_id} has unknown dependencies: {', '.join(unknown)}")
            lean_decl = str(chunk.get("lean_decl") or "").strip()
            if not lean_decl:
                raise ValueError(f"task {task_id} is missing lean_decl")
            if lean_decl in declarations:
                raise ValueError("formalization chunks require unique lean_decl values")
            declarations.add(lean_decl)
            sources = _reference_list(chunk.get("source_components"), "source_components")
            if set(sources) - refs:
                raise ValueError(f"task {task_id} has unknown source components")
            tasks[task_id] = {
                "task_id": task_id,
                "title": str(chunk.get("title") or task_id),
                "description": str(chunk.get("summary") or chunk.get("description") or ""),
                "lean_decl": lean_decl,
                "lean_file": str(chunk.get("lean_file") or ""),
                "dependencies": dependencies,
                "source_components": sources,
                "status": "pending",
                "accepted_candidate": None,
            }
        remaining = set(tasks)
        while remaining:
            ready = {task_id for task_id in remaining
                     if not (set(tasks[task_id]["dependencies"]) & remaining)}
            if not ready:
                raise ValueError("formalization DAG contains a dependency cycle")
            remaining -= ready
        requirements = _validate_requirements(requirements, tasks, refs)
        if not isinstance(contract, dict) or not _ARTIFACT_SHA_RE.fullmatch(str(contract.get("sha256") or "")):
            raise ValueError("formalization requires a controller-built contract SHA-256")
        if (contract.get("solution_candidate") != source["candidate_id"]
                or contract.get("solution_sha256") != source["sha256"]):
            raise ValueError("formalization contract does not match the bound supplied source")
        if not isinstance(contract.get("targets"), dict) or set(contract["targets"]) != declarations:
            raise ValueError("formalization contract targets must exactly match chunk declarations")
        if not isinstance(contract.get("environment"), dict):
            raise ValueError("formalization contract requires its build environment")
        if "requirements" in contract and _validate_requirements(contract["requirements"], tasks, refs) != requirements:
            raise ValueError("requirements ledger differs from the frozen formalization contract")
        spec = normalize_spec(contract.get("spec"), source=source, requirements=requirements, tasks=tasks)
        if contract.get("spec_sha256") != digest(spec):
            raise ValueError("source specification differs from its frozen digest")
        _adopt_repairs(state, spec)
        old_tasks = state["formal_tasks"]
        replan = state.get("replan") or {}
        affected = set(replan.get("request", {}).get("task_ids", []))
        if replan and not affected:
            affected = set(old_tasks) | set(tasks)
        for task_id, task in tasks.items():
            task["spec_sha256"] = task_spec_hash(task, requirements, spec, contract)
            if task["spec_sha256"] != old_tasks.get(task_id, {}).get("spec_sha256"):
                affected.add(task_id)
        affected |= old_tasks.keys() - tasks.keys()
        while True:
            expanded = _dependent_closure(tasks, affected) | _dependent_closure(old_tasks, affected)
            if expanded == affected:
                break
            affected = expanded
        receipt = revalidation or {}
        carried = []
        for task_id, task in tasks.items():
            old = old_tasks.get(task_id)
            unchanged = old and task_id not in affected
            if unchanged and old.get("status") == "complete":
                unchanged = (receipt.get("status") == "passed"
                             and receipt.get("contract_sha256") == contract["sha256"]
                             and receipt.get("main_sha") == main_sha
                             and task_id in receipt.get("task_ids", []))
            if unchanged:
                for field in ("revision", "status", "accepted_candidate"):
                    task[field] = old[field]
                if old.get("status") == "complete":
                    task["revalidation"] = deepcopy(receipt)
                    carried.append(task_id)
            else:
                affected.add(task_id)
                task["revision"] = int((old or {}).get("revision", 0)) + 1
        # A failed carry-forward invalidates dependents too; no old active branch
        # may remain current merely because its own declaration text is unchanged.
        affected = _dependent_closure(tasks, affected)
        for task_id in affected & tasks.keys():
            task = tasks[task_id]
            task.update(revision=int(old_tasks.get(task_id, {}).get("revision", 0)) + 1,
                        status="pending", accepted_candidate=None)
            task.pop("revalidation", None)
        carried = [task_id for task_id in carried if task_id not in affected]
        revision = int(state["formalization"].get("revision", 0)) + 1
        state["formal_tasks"] = tasks
        for candidate in state["formal_candidates"].values():
            if not candidate_is_current(state, candidate) and candidate.get("status") in {"submitted", "merging"}:
                candidate.update(status="superseded", supersession_reason="formal task revision changed")
        for strategy in state["strategies"].values():
            if (strategy.get("phase") == "formalizing"
                    and (strategy.get("target") in affected or not strategy.get("target"))
                    and strategy.get("status") in _ACTIVE_STRATEGIES):
                strategy.update(status="cancelled", cancellation_reason="formal task revision changed")
        state["formalization"] = {
            "revision": revision,
            "status": "active",
            "solution_candidate": solution_candidate,
            "solution_sha256": solution_sha256,
            "main_sha": main_sha,
            "requirements": deepcopy(requirements),
            "contract": deepcopy(contract),
            "spec": spec,
            "review_snapshot": None,
            "pending_verdict_id": None,
        }
        state["phase"] = "formalizing"
        if replan:
            replan.update(status="complete", affected_tasks=sorted(affected), carried_tasks=carried)
            state["replan_requests"][replan["request_id"]]["status"] = "complete"
        _event(state, "formalization_initialized", formalization_revision=revision,
               tasks=ids, solution_candidate=solution_candidate, affected_tasks=sorted(affected), carried_tasks=carried)
    return load_state(forum_dir)


def _validate_requirements(requirements, tasks: dict, source_refs: set[str]) -> list[dict]:
    return normalize_requirements(requirements, tasks, source_refs)


def submission_blockers(state: dict, task_id: str, stage: str = "complete", *,
                        outputs: list[dict] | None = None) -> list[dict]:
    """Prospective submission constraints, not general proof-search readiness.

    Inline obligations belonging to the candidate itself are satisfied only
    provisionally here; the subsequent kernel check still has to verify it.
    Whole-project accounting gates only the candidate that would finish it.
    """
    from .solve_contract import output_manifest_blockers, prerequisite_blockers
    return _state_core.submission_blockers(
        output_manifest_blockers, prerequisite_blockers, state, task_id, stage, outputs=outputs,
    )


_manifest_repair_context = _MethodType(_state_core._manifest_repair_context, _hooks)
current_manifest_repairs = _MethodType(_state_core.current_manifest_repairs, _hooks)


_record_manifest_repair = _MethodType(_state_core._record_manifest_repair, _hooks)


_record_encoding_repair = _MethodType(_state_core._record_encoding_repair, _hooks)
_reconcile_rejected_representation = _MethodType(_state_core._reconcile_rejected_representation, _hooks)


def reconcile_rejected_representations(forum_dir: Path) -> dict:
    """Controller-only recovery of persisted rejection; no proof or review rerun."""
    from .solve_representation import current_representation_review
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
    from .solve_spec import reservations
    from .solve_representation import snapshot as representation_snapshot
    return _state_core._attempt_progress(
        _hooks, reservations, representation_snapshot, state, author, task_id,
    )


_failure_progress = _MethodType(_state_core._failure_progress, _hooks)


def _task_strategies(state: dict, task_id: str) -> list[dict]:
    return [row for row in state.get("strategies", {}).values()
            if row.get("phase") == "formalizing" and row.get("target") == task_id
            and strategy_is_current(state, row)]


snapshot_attempt = _MethodType(_state_core.snapshot_attempt, _hooks)
task_available_to = _MethodType(_state_core.task_available_to, _hooks)


_record_yield = _MethodType(_state_core._record_yield, _hooks)


yield_task = _MethodType(_state_core.yield_task, _hooks)
record_worker_yield = _MethodType(_state_core.record_worker_yield, _hooks)


def assignment_view(state: dict, task_id: str) -> dict:
    strategies = [row for row in state.get("strategies", {}).values()
                  if row.get("phase") == "formalizing" and row.get("target") == task_id
                  and row.get("status") in {"claimed", "paused"}
                  and strategy_is_current(state, row) and row.get("owner")]
    return {"status": "assigned" if strategies else "unassigned",
            "owners": sorted({row["owner"] for row in strategies}),
            "assistants": sorted({name for row in strategies for name in row.get("assistants", [])}),
            "strategy_ids": [row["strategy_id"] for row in strategies]}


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
    from . import solve_spec as solve_files
    return _state_core.submit_formal_candidate(
        _hooks, solve_files, 'solve',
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
        _hooks, forum_dir, candidate_id, formal_obstacles_only=True, success=success,
        main_sha=main_sha, error=error, build=build, verification=verification,
        proposed_contract=proposed_contract, failure_kind=failure_kind, failure_main_sha=failure_main_sha,
        blockers=blockers, failure_context=failure_context,
    )


defer_formal_merge = _MethodType(_state_core.defer_formal_merge, _hooks)
record_round_end = _MethodType(_state_core.record_round_end, _hooks)


def _validate_snapshot_binding(state: dict, report: dict, *, require_passed: bool) -> None:
    from .solve_contract import policy_hash
    from .solve_representation import snapshot as representation_snapshot
    return _state_core._validate_snapshot_binding(
        _hooks, policy_hash, representation_snapshot, state, report, require_passed=require_passed,
    )


def record_review_snapshot(forum_dir: Path, report: dict) -> dict:
    """Record controller checks; this internal API is not exposed to workers via MCP."""
    return _state_core.source_record_review_snapshot(_hooks, forum_dir, report)


reopen_after_machine_failure = _MethodType(_state_core.reopen_after_machine_failure, _hooks)


_current_snapshot = _MethodType(_state_core._current_snapshot, _hooks)
begin_critic = _MethodType(_state_core.begin_critic, _hooks)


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
    if verdict not in {"approved", "lean_reopen", "reopen_solving"}:
        raise ValueError("verdict must be approved, lean_reopen, or reopen_solving")
    review = SemanticReview.model_validate(review).model_dump()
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
            unknown = [item for item in task_ids if item not in state["formal_tasks"]]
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
        else:
            _reopen_solution_in_tx(state, author, summary)
        _event(state, "critic_verdict", verdict_id=item["verdict_id"], author=author,
               verdict=verdict, reopen_tasks=task_ids)
    return {"verdict": item, "state": load_state(forum_dir)}


complete_critic_review = _MethodType(_state_core.complete_critic_review, _hooks)
