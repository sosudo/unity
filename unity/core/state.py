"""Manage task claims, evidence and review records in the active pipeline."""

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
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Iterator


def _helpers(hooks, *pipelines):
    """Use the local callbacks only for the pipelines that supply them."""
    return hooks if hooks.PIPELINE in pipelines else sys.modules[__name__]


def _read_unlocked(hooks, forum_dir: Path) -> dict:
    """Load the state file and fill missing fields with defaults."""
    path = hooks.state_path(forum_dir)
    if not path.exists():
        return hooks._default_state()
    try:
        state = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return hooks._default_state()
    base = hooks._default_state()
    base.update(state)
    solving = hooks.PIPELINE == "solve"
    extra = ("informal_tasks", "informal_results", "review_issues") if solving else ()
    for key in (*extra,
        "strategies", "findings", "obstacles", "questions",
        "solution_candidates", "formal_tasks", "formal_candidates",
        "review_snapshots", "representation_reviews", "file_reservations",
        "source_issues", "source_repairs", "replan_requests",
        "retired_tasks", "task_yields", "worker_tasks", "worktree_checkpoints", "manifest_repairs",
    ):
        if not isinstance(base.get(key), dict):
            base[key] = {}
    if solving:
        # Early solve-runtime states called these records subgoals. They become
        # generalized informal tasks on first read without affecting prove state.
        for task_id, item in (state.get("subgoals") or {}).items():
            migrated = dict(item)
            migrated.setdefault("task_id", migrated.pop("subgoal_id", task_id))
            migrated.setdefault("kind", "subgoal")
            migrated.setdefault("status", "open")
            migrated.setdefault("resolved_result", None)
            base["informal_tasks"].setdefault(task_id, migrated)
    lists = ("events", "chunking_attempts", "critic_verdicts", "refinements")
    for key in lists + (("formalization_history",) if solving else ()):
        if not isinstance(base.get(key), list):
            base[key] = []
    base["task_yields"] = {
        author: {task_id: record for task_id, record in rows.items() if isinstance(record, dict)}
        for author, rows in base["task_yields"].items() if isinstance(rows, dict)
    }
    base["worktree_checkpoints"] = {
        hooks.author_key(author): {task_id: manifest for task_id, manifest in rows.items()
                             if isinstance(manifest, dict)}
        for author, rows in base["worktree_checkpoints"].items()
        if hooks.author_key(author) and isinstance(rows, dict)
    }
    solution = hooks._default_state()["solution"]
    solution.update(base.get("solution") or {})
    base["solution"] = solution
    formalization = hooks._default_state()["formalization"]
    formalization.update(base.get("formalization") or {})
    base["formalization"] = formalization
    # Old runs retain their scheduling and contract semantics. Expose honest,
    # independent statuses without manufacturing new verification evidence.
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


def _write_unlocked(hooks, pipeline, forum_dir: Path, state: dict) -> None:
    """Write the state atomically through a temporary file."""
    forum_dir = Path(forum_dir)
    forum_dir.mkdir(parents=True, exist_ok=True)
    state["schema_version"] = hooks.SCHEMA_VERSION
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f'.{pipeline}-state-', suffix=".json", dir=forum_dir)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
            handle.flush()
        Path(temporary).replace(hooks.state_path(forum_dir))
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def transaction(hooks, pipeline, forum_dir: Path) -> Iterator[dict]:
    """Lock the state file and yield the loaded state."""
    forum_dir = Path(forum_dir)
    forum_dir.mkdir(parents=True, exist_ok=True)
    with (forum_dir / f'{pipeline}-state.lock').open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = hooks._read_unlocked(forum_dir)
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                state["revision"] = int(state.get("revision", 0)) + 1
                hooks._write_unlocked(forum_dir, state)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _id(prefix: str) -> str:
    """Return a new ID with the given prefix and 12 random hex characters."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _text(value: str, field: str, limit: int = 4000, *, required: bool = True) -> str:
    """Strip a text value and check its length."""
    result = str(value or "").strip()
    if required and not result:
        raise ValueError(f"{field} is required")
    if len(result) > limit:
        raise ValueError(f"{field} must be at most {limit} characters")
    return result


def _key(value: str) -> str:
    """Return a lowercase key with each run of other characters replaced by one underscore."""
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").casefold()).strip("_")


def author_key(value) -> str:
    """Return the author name stripped and case folded for comparison."""
    return str(value or "").strip().casefold()


def participates(strategy: dict, author: str) -> bool:
    """Return True when the author owns or assists the strategy."""
    identity = author_key(author)
    return bool(identity) and identity in {
        author_key(strategy.get("owner")),
        *(author_key(item) for item in strategy.get("assistants", [])),
    }


def _event(state: dict, kind: str, **fields) -> dict:
    """Append an event with an ID and a time to the state."""
    event = {"event_id": _id("event"), "kind": kind, "timestamp": time.time(), **fields}
    state.setdefault("events", []).append(event)
    state["events"] = state["events"][-1000:]
    return event


def formal_source(state: dict) -> dict:
    """Return a copy of the supplied source record."""
    source = state.get("input_source") or {}
    return deepcopy(source) if source.get("kind") == "supplied_sources" else {}


def candidate_is_current(hooks, state: dict, candidate: dict) -> bool:
    """Return True when the candidate matches the current task revision and source."""
    task = state.get("formal_tasks", {}).get(candidate.get("task_id"), {})
    source = hooks.formal_source(state)
    return bool(task and type(task.get("revision")) is int and task["revision"] > 0
                and candidate.get("task_revision") == task["revision"]
                and candidate.get("solution_candidate") == source.get("candidate_id")
                and candidate.get("solution_sha256") == source.get("sha256"))


def failure_state_context(state: dict) -> dict:
    """Return the main SHA and the contract SHA-256 from the state."""
    formal = state.get("formalization", {})
    return {"main_sha": formal.get("main_sha"),
            "contract_sha256": (formal.get("contract") or {}).get("sha256")}


def candidate_failure_key(hooks, candidate: dict, observation: dict | None) -> str | None:
    """Return a digest of the candidate inputs and the observed environment."""
    if not isinstance(observation, dict) or any(
        not isinstance(observation.get(key), str)
        or not (hooks._FULL_SHA_RE if key == "main_sha" else hooks._ARTIFACT_SHA_RE).fullmatch(observation[key])
        for key in hooks._FAILURE_OBSERVATION_FIELDS
    ):
        return None
    return hooks.digest({
        "observation": {key: observation[key] for key in hooks._FAILURE_OBSERVATION_FIELDS},
        "candidate": {key: candidate.get(key) for key in (
            "task_id", "task_revision", "solution_sha256", "base_main_sha", "diff_sha256",
        )},
        "stage": candidate.get("stage", "complete"),
        "outputs": sorted(candidate.get("outputs", []), key=lambda row: (row["declaration"], row["file"])),
        "obsolete_files": sorted(candidate.get("obsolete_files", []), key=lambda row: row["path"]),
    })


def matching_failed_candidate(hooks, state: dict, candidate: dict, observation: dict | None) -> dict | None:
    """Return the latest current failed candidate with the same deterministic failure key."""
    key = hooks.candidate_failure_key(candidate, observation)
    if not key or any(observation.get(field) != value for field, value in failure_state_context(state).items()):
        return None
    matches = [row for row in state.get("formal_candidates", {}).values()
               if row.get("status") == "failed" and hooks.candidate_is_current(state, row)
               and row.get("blockers") and all(item.get("deterministic") is True for item in row["blockers"])
               and row.get("failure_context", {}).get("cacheable") is True
               and row["failure_context"].get("input_sha256") == key]
    return max(matches, key=lambda row: row.get("updated_at", row.get("created_at", 0)), default=None)


def strategy_is_current(state: dict, strategy: dict) -> bool:
    """Return True when the strategy matches the current source and task revision."""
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


def _dependent_closure(tasks: dict, seeds) -> set[str]:
    """Return the seed tasks and all tasks that depend on them."""
    result = set(seeds)
    while True:
        expanded = {key for key, task in tasks.items()
                    if set(task.get("dependencies", [])) & result}
        if expanded <= result:
            return result
        result |= expanded


def open_source_issues(state: dict) -> list[dict]:
    """Return all source issues that are not resolved."""
    return [item for item in state.get("source_issues", {}).values()
            if item.get("status") != "resolved"]


def ready_source_issues(source_diagnosis_current, state: dict) -> list[dict]:

    """Return open issues and proposed issues whose current diagnosis is not a source defect."""
    return [item for item in open_source_issues(state) if item.get("status") == "open"
            or (item.get("status") == "proposed"
                and (source_diagnosis_current(state, item["issue_id"]) or {}).get("verdict") != "source_defect")]


def _live_repair_ids(issue: dict) -> set[str]:
    """Return the repair IDs of the issue that the critic did not reject."""
    return set(issue["repair_ids"]) - set(issue.get("rejected_repair_ids", []))


def source_issues_blocking_task(state: dict, task_id: str) -> list[dict]:
    """Return open source issues that are global or that affect the task through its dependencies."""
    return [issue for issue in open_source_issues(state)
            if not issue.get("task_ids") or task_id in _dependent_closure(
                state.get("formal_tasks", {}), issue["task_ids"])]


def claim_source_issue(hooks, forum_dir: Path, issue_id: str, author: str,
                       max_attempts: int | float) -> dict:
    """Start a repair attempt on a ready source issue for the author."""
    with hooks.transaction(forum_dir) as state:
        issue = state["source_issues"].get(issue_id)
        if not issue:
            raise ValueError("unknown source issue")
        used = sum(author_key(row["author"]) == author_key(author) for row in issue["attempts"])
        if not any(row["issue_id"] == issue_id for row in hooks.ready_source_issues(state)):
            return {"status": "conflict", "issue": deepcopy(issue)}
        if used >= max_attempts:
            return {"status": "exhausted", "issue": deepcopy(issue)}
        attempt = {"attempt_id": _id("repair-attempt"), "author": _text(author, "author", 100),
                   "status": "active", "started_at": time.time()}
        issue["attempts"].append(attempt)
        issue.update(status="repairing", owner=author)
        _event(state, "source_repair_started", issue_id=issue_id, **attempt)
    return {"status": "claimed", "issue": deepcopy(issue), "attempt_id": attempt["attempt_id"]}


def finish_source_repair_attempt(hooks, forum_dir: Path, issue_id: str, author: str,
                                 attempt_id: str, *, error: str = "") -> dict:
    """Close the active repair attempt of the author with its result."""
    helpers = _helpers(hooks, "solve")
    with hooks.transaction(forum_dir) as state:
        issue = state["source_issues"].get(issue_id)
        if not issue and hooks.PIPELINE == "solve":
            # A correction can move this attempt into the history before the worker stops.
            for previous in reversed(state.get("formalization_history", [])):
                archived = (previous.get("source_issues") or {}).get(issue_id)
                if archived and any(
                    row.get("attempt_id") == attempt_id
                    and helpers.author_key(row.get("author")) == helpers.author_key(author)
                    for row in archived.get("attempts", [])
                ):
                    return {**deepcopy(archived), "status": "superseded", "owner": None}
        if not issue:
            raise ValueError("unknown source issue")
        attempt = next((row for row in issue["attempts"] if row["attempt_id"] == attempt_id), None)
        if not attempt or helpers.author_key(attempt["author"]) != helpers.author_key(author):
            raise ValueError("unknown source repair attempt/owner")
        if attempt["status"] != "active":
            return deepcopy(issue)
        attempt.update(status="resolved" if issue.get("status") == "resolved" else
                       "proposed" if helpers._live_repair_ids(issue) else "failed",
                       error=helpers._text(error, "error", required=False), finished_at=time.time())
        if issue.get("status") not in {"resolved", "unresolved"} and helpers.author_key(issue.get("owner")) == helpers.author_key(author):
            issue.update(status="proposed" if helpers._live_repair_ids(issue) else "open", owner=None)
        helpers._event(state, "source_repair_attempt_finished", issue_id=issue_id, attempt_id=attempt_id,
               status=attempt["status"])
    return deepcopy(issue)


def mark_source_issue_unresolved(hooks, forum_dir: Path, issue_id: str, reason: str) -> dict:
    """Mark a ready source issue unresolved with a reason."""
    with hooks.transaction(forum_dir) as state:
        issue = state["source_issues"].get(issue_id)
        if not issue:
            raise ValueError("unknown source issue")
        if issue in hooks.ready_source_issues(state):
            issue.update(status="unresolved", reason=_text(reason, "reason"), owner=None)
            _event(state, "source_issue_unresolved", issue_id=issue_id, reason=reason)
    return deepcopy(issue)


def recover_source_repairs(hooks, forum_dir: Path) -> None:
    """Mark active repair attempts as interrupted after a controller restart."""
    with hooks.transaction(forum_dir) as state:
        for issue in state["source_issues"].values():
            active = [row for row in issue["attempts"] if row.get("status") == "active"]
            if not active:
                continue
            for row in active:
                row.update(status="interrupted", error="controller resumed after interruption",
                           finished_at=time.time())
            if issue.get("status") not in {"resolved", "unresolved"}:
                issue.update(owner=None, status="proposed" if _live_repair_ids(issue) else "open")
            _event(state, "source_repair_recovered", issue_id=issue["issue_id"])


def submit_source_repair(hooks, forum_dir: Path, author: str, issue_id: str,
                         explanation: str, evidence: str, replacement: str = "",
                         artifact_id: str = "") -> dict:
    """Record a source repair proposal for an issue."""
    helpers = _helpers(hooks, "solve")
    with hooks.transaction(forum_dir) as state:
        issue = state["source_issues"].get(issue_id)
        if not issue or issue["status"] == "resolved":
            raise ValueError("source issue is unknown or already resolved")
        if issue.get("owner") and helpers.author_key(issue["owner"]) != helpers.author_key(author):
            raise ValueError(f"source issue is owned by {issue['owner']}")
        source = hooks.formal_source(state)
        body = {"issue_id": issue_id, "author": helpers._text(author, "author", 100),
                "explanation": helpers._text(explanation, "explanation", 16000),
                "evidence": helpers._text(evidence, "evidence", 16000),
                "replacement": helpers._text(replacement, "replacement", 16000, required=False),
                "source_candidate": source["candidate_id"], "source_sha256": source["sha256"]}
        sha = hooks.digest(body)
        existing = next((item for item in state["source_repairs"].values() if item["sha256"] == sha), None)
        if existing:
            if existing["repair_id"] in issue.get("rejected_repair_ids", []):
                raise ValueError("critic rejected this repair; submit revised evidence or a corrected proposal")
            return deepcopy(existing)
        repair = {**body, "repair_id": helpers._id("source-repair"), "sha256": sha,
                  "artifact_id": artifact_id, "created_at": time.time()}
        state["source_repairs"][repair["repair_id"]] = repair
        issue["repair_ids"].append(repair["repair_id"])
        issue["status"] = "proposed"
        hooks._invalidate_review(state)
        helpers._event(state, "source_repair_proposed", issue_id=issue_id, repair_id=repair["repair_id"], author=author)
        if hooks.PIPELINE == "solve":
            # Only a reviewed solution can change the accepted paper.
            repair["status"] = "proposal_only"
        else:
            source_diagnosis_current = hooks._source_diagnosis_current_import()

            diagnosis = source_diagnosis_current(state, issue_id)
            if (diagnosis and diagnosis["verdict"] == "source_defect"
                    and state["phase"] in {"formalizing", "critic"}):
                hooks._queue_replan(state, author, "Adopt/review source repair " + repair["repair_id"], issue["task_ids"])
    return deepcopy(repair)


def repair_digest(hooks, state: dict) -> str:
    # Ownership/retry chatter is telemetry, not semantic evidence.
    """Return a digest of source repairs and the meaning fields of source issues."""
    return hooks.digest({"repairs": state.get("source_repairs", {}), "issues": {
        key: {**{field: row.get(field) for field in ("anchor_ids", "task_ids", "description",
              "source_candidate", "source_sha256", "repair_ids", "rejected_repair_ids", "review_feedback")},
              "status": "open" if row.get("status") == "repairing" else row.get("status")}
        for key, row in state.get("source_issues", {}).items()}})


def set_phase(hooks, pipeline, forum_dir: Path, phase: str, *, reason: str = "") -> dict:
    """Set the run phase and record an event."""
    if phase not in hooks.PHASES:
        raise ValueError(f"unknown {pipeline} phase '{phase}'")
    with hooks.transaction(forum_dir) as state:
        previous = state.get("phase")
        state["phase"] = phase
        _event(state, "phase_changed", previous=previous, phase=phase, reason=reason)
    return hooks.load_state(forum_dir)


def register_strategy(
    hooks,
    forum_dir: Path,
    author: str,
    description: str,
    *,
    target: str = "",
    family: str = "",
    central_claim: str = "",
) -> dict:
    """Register a new strategy in the formalizing phase."""
    description = _text(description, "description")
    family_key = _key(family)
    claim_key = _key(central_claim)
    with hooks.transaction(forum_dir) as state:
        phase = state["phase"]
        if phase not in hooks.STRATEGY_PHASES:
            raise ValueError("strategies can only be registered during formalizing")
        revision = state["formalization"]["revision"]
        if target:
            collection = state["formal_tasks"]
            if target not in collection:
                raise ValueError(f"unknown {phase} target '{target}'")
            expected_status = "pending"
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
                and existing.get("status") in hooks._ACTIVE_STRATEGIES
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
            "task_revision": state["formal_tasks"].get(target, {}).get("revision"),
            "solution_candidate": hooks.formal_source(state).get("candidate_id"),
            "solution_sha256": hooks.formal_source(state).get("sha256"),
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


def claim_strategy(hooks, forum_dir: Path, strategy_id: str, author: str) -> dict:
    """Claim a registered strategy for the author."""
    with hooks.transaction(forum_dir) as state:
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
        strategy["status"] = "claimed"
        strategy["owner"] = _text(author, "author", 100)
        strategy["attempted_by"] = sorted(set(strategy.get("attempted_by", [])) | {author_key(author)})
        strategy["updated_at"] = time.time()
        _event(state, "strategy_claimed", strategy_id=strategy_id, author=author,
               phase=strategy["phase"], target=strategy["target"])
    return {"status": "claimed", "strategy": strategy}


def assist_strategy(hooks, forum_dir: Path, strategy_id: str, author: str, contribution: str = "") -> dict:
    """Add the author as an assistant to a claimed current strategy."""
    with hooks.transaction(forum_dir) as state:
        strategy = state["strategies"].get(strategy_id)
        if (not strategy or strategy.get("status") != "claimed"
                or state["phase"] != "formalizing" or not strategy_is_current(state, strategy)):
            raise ValueError("strategy is not actively claimed")
        if not participates(strategy, author):
            strategy["assistants"].append(_text(author, "author", 100))
        strategy["attempted_by"] = sorted(set(strategy.get("attempted_by", [])) | {author_key(author)})
        strategy["updated_at"] = time.time()
        _event(state, "strategy_assisted", strategy_id=strategy_id, author=author,
               phase=strategy["phase"], target=strategy["target"],
               contribution=_text(contribution, "contribution", 1000, required=False))
    return {"status": "assisting", "strategy": strategy}


def release_strategy(
    hooks,
    forum_dir: Path,
    strategy_id: str,
    author: str,
    *,
    reason: str = "",
    incorrect: bool = False,
) -> dict:
    """Release the claim of the owner on a strategy."""
    with hooks.transaction(forum_dir) as state:
        strategy = state["strategies"].get(strategy_id)
        if not strategy:
            raise ValueError(f"unknown strategy '{strategy_id}'")
        if author_key(strategy.get("owner")) != author_key(author):
            raise ValueError("only the strategy owner can release it")
        strategy["attempted_by"] = sorted(set(strategy.get("attempted_by", [])) | {author_key(author)})
        strategy["status"] = "incorrect" if incorrect else "registered"
        strategy["owner"] = None
        strategy["updated_at"] = time.time()
        _event(state, "strategy_incorrect" if incorrect else "strategy_released",
               strategy_id=strategy_id, author=author,
               reason=_text(reason, "reason", 2000, required=incorrect))
    return {"status": strategy["status"], "strategy": strategy}


def release_author_claims(hooks, forum_dir: Path, author: str, reason: str) -> list[str]:
    """Release all strategies that the author claimed."""
    released: list[str] = []
    with hooks.transaction(forum_dir) as state:
        for strategy in state["strategies"].values():
            if (
                author_key(strategy.get("owner")) != author_key(author)
                or strategy.get("status") != "claimed"
            ):
                continue
            strategy["owner"] = None
            strategy["status"] = "registered"
            strategy["updated_at"] = time.time()
            released.append(strategy["strategy_id"])
        if released:
            _event(state, "claims_released", author=author, strategies=released, reason=reason)
    return released


def publish_finding(
    hooks,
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
    """Publish a new finding and supersede an old finding when asked."""
    if type(confidence) is not int or not 0 <= confidence <= 100:
        raise ValueError("confidence must be an integer from 0 through 100")
    if declarations is not None and (not isinstance(declarations, list)
                                    or len(declarations) > 64
                                    or any(not isinstance(name, str) for name in declarations)):
        raise ValueError("declarations must be a list of at most 64 exact names")
    declarations = list(dict.fromkeys(_text(name, "declaration", 300) for name in declarations or []))
    with hooks.transaction(forum_dir) as state:
        if strategy_id and strategy_id not in state["strategies"]:
            raise ValueError(f"unknown strategy '{strategy_id}'")
        old_finding = None
        if supersedes:
            old_finding = state["findings"].get(supersedes)
            if old_finding is None:
                raise ValueError(f"unknown superseded finding '{supersedes}'")
            if old_finding.get("status") != "active":
                raise ValueError("only an active finding can be superseded")
        finding_id = _id("finding")
        finding = {
            "finding_id": finding_id,
            "phase": state["phase"],
            "target": target,
            "strategy_id": strategy_id or None,
            "author": _text(author, "author", 100),
            "kind": _text(kind, "kind", 80),
            "title": _text(title, "title", 200),
            "content": _text(content, "content"),
            "confidence": confidence,
            "evidence": _text(evidence, "evidence", 4000, required=False),
            # Names/check evidence are reported knowledge, never verification.
            # Code descriptors/context are supplied only by the file-snapshot server.
            "declarations": declarations,
            "code_artifacts": deepcopy(code_artifacts or []),
            "code_context": deepcopy(code_context),
            "supersedes": supersedes or None,
            "status": "active",
            "created_at": time.time(),
        }
        if old_finding is not None:
            old_finding["status"] = "superseded"
            old_finding["superseded_by"] = finding_id
            old_finding["updated_at"] = time.time()
        state["findings"][finding_id] = finding
        _event(state, "finding_published", finding_id=finding_id, author=author,
               phase=state["phase"], target=target, supersedes=supersedes or None)
    return finding


def report_obstacle(
    hooks,
    forum_dir: Path,
    author: str,
    goal_state: str,
    *,
    target: str = "",
    tried: str = "",
    hypothesis: str = "",
) -> dict:
    """Record an open obstacle for the author and return it."""
    with hooks.transaction(forum_dir) as state:
        obstacle_id = _id("obstacle")
        obstacle = {
            "obstacle_id": obstacle_id,
            "phase": state["phase"],
            "target": target,
            "author": _text(author, "author", 100),
            "goal_state": _text(goal_state, "goal_state"),
            "tried": _text(tried, "tried", 3000, required=False),
            "hypothesis": _text(hypothesis, "hypothesis", 2000, required=False),
            "status": "open",
            "created_at": time.time(),
        }
        state["obstacles"][obstacle_id] = obstacle
        _event(state, "obstacle_reported", obstacle_id=obstacle_id, author=author,
               phase=state["phase"], target=target)
    return obstacle


def ask_question(
    hooks,
    forum_dir: Path,
    author: str,
    body: str,
    *,
    to: str = "",
    target: str = "",
) -> dict:
    """Record an open question from the author and return it."""
    with hooks.transaction(forum_dir) as state:
        question_id = _id("question")
        question = {
            "question_id": question_id,
            "phase": state["phase"],
            "target": target,
            "author": _text(author, "author", 100),
            "to": _text(to, "to", 100, required=False),
            "body": _text(body, "body"),
            "status": "open",
            "answers": [],
            "created_at": time.time(),
        }
        state["questions"][question_id] = question
        _event(state, "question_asked", question_id=question_id, author=author, to=to,
               target=target)
    return question


def answer_question(hooks, forum_dir: Path, question_id: str, author: str, body: str) -> dict:
    """Add an answer to a question and mark it answered."""
    with hooks.transaction(forum_dir) as state:
        question = state["questions"].get(question_id)
        if not question:
            raise ValueError(f"unknown question '{question_id}'")
        question["answers"].append({
            "author": _text(author, "author", 100),
            "body": _text(body, "body"),
            "timestamp": time.time(),
        })
        question["status"] = "answered"
        _event(state, "question_answered", question_id=question_id, author=author)
    return question


def chunking_attempt_count(state: dict, candidate_id: str, author: str) -> int:
    """Count the attempts of the author for a source candidate that are not obsolete."""
    return sum(
        item.get("candidate_id") == candidate_id
        and not item.get("obsolete")
        and str(item.get("author", "")).casefold() == str(author).casefold()
        for item in state.get("chunking_attempts", [])
    )


def begin_chunking_attempt(hooks, forum_dir: Path, candidate_id: str, author: str) -> dict:
    """Record a new active chunking attempt before dispatch."""
    with hooks.transaction(forum_dir) as state:
        if state.get("phase") != "chunking":
            raise ValueError("chunking attempt can only start during chunking")
        if hooks.formal_source(state).get("candidate_id") != candidate_id:
            raise ValueError("chunking attempt does not target the bound formalization source")

        now = time.time()
        for previous in state.get("chunking_attempts", []):
            if previous.get("candidate_id") == candidate_id and previous.get("status") == "active":
                previous.update({
                    "status": "failed",
                    "reason": "chunking process ended before recording an outcome",
                    "completed_at": now,
                })
                _event(
                    state,
                    "chunking_attempt_failed",
                    attempt_id=previous.get("attempt_id"),
                    candidate_id=candidate_id,
                    author=previous.get("author"),
                    reason=previous["reason"],
                )

        ordinal = chunking_attempt_count(state, candidate_id, author) + 1
        attempt = {
            "attempt_id": _id("chunking-attempt"),
            "candidate_id": candidate_id,
            "author": _text(author, "author", 200),
            "attempt": ordinal,
            "status": "active",
            "reason": "",
            "started_at": now,
            "completed_at": None,
        }
        state["chunking_attempts"].append(attempt)
        state["chunking_attempts"] = state["chunking_attempts"][-500:]
        _event(
            state,
            "chunking_attempt_started",
            attempt_id=attempt["attempt_id"],
            candidate_id=candidate_id,
            author=attempt["author"],
            attempt=ordinal,
        )
    return dict(attempt)


def _record_chunking_outcome(hooks, state: dict, attempt_id: str, *, succeeded: bool,
                             reason: str = "", chunk_count: int = 0) -> dict:
    """Record success or failure for an active chunking attempt."""
    attempt = next((row for row in state["chunking_attempts"]
                    if row["attempt_id"] == attempt_id), None)
    if attempt is None:
        raise ValueError("unknown chunking attempt")
    if attempt.get("status") != "active":
        if not succeeded and attempt.get("status") == "failed":
            return dict(attempt)
        raise ValueError("chunking attempt already finished; cannot replace its outcome")
    if attempt["candidate_id"] != hooks.formal_source(state).get("candidate_id"):
        raise ValueError("chunking attempt targets a stale source")
    failure = _text(reason, "reason", required=not succeeded)
    attempt.update(status="succeeded" if succeeded else "failed", reason=failure,
                   chunk_count=max(0, int(chunk_count)), completed_at=time.time())
    _event(state, "chunking_attempt_succeeded" if succeeded else "chunking_attempt_failed",
           attempt_id=attempt_id, candidate_id=attempt["candidate_id"], author=attempt["author"],
           attempt=attempt["attempt"], reason=failure, chunk_count=attempt["chunk_count"])
    return dict(attempt)


def record_chunking_feedback(hooks, forum_dir: Path, attempt_id: str, diagnostic: dict,
                             *, artifact_id: str | None = None) -> None:
    """Count a draft correction and save its diagnostic and draft artifact."""
    with hooks.transaction(forum_dir) as state:
        attempt = next(row for row in state["chunking_attempts"] if row["attempt_id"] == attempt_id)
        if attempt["status"] != "active":
            raise ValueError("cannot revise a finished chunking attempt")
        attempt["corrections"] = attempt.get("corrections", 0) + 1
        attempt["last_validation"] = deepcopy(diagnostic)
        if artifact_id is not None:
            attempt["draft_artifact"] = artifact_id
        _event(state, "chunking_draft_rejected", attempt_id=attempt_id,
               diagnostic=diagnostic, artifact_id=artifact_id)


def record_chunking_exhausted(hooks, forum_dir: Path, reason: str) -> None:
    """Record that all chunking attempts failed."""
    with hooks.transaction(forum_dir) as state:
        state["chunking_failure"] = {"reason": reason, "timestamp": time.time()}
        if state.get("replan"):
            state["replan"].update(status="failed", reason=reason)
        _event(state, "chunking_exhausted", reason=reason)


def save_chunking_draft(hooks, forum_dir: Path, attempt_id: str, artifact_id: str) -> None:
    """Save the draft artifact ID on an active chunking attempt."""
    with hooks.transaction(forum_dir) as state:
        attempt = next(row for row in state["chunking_attempts"] if row["attempt_id"] == attempt_id)
        if attempt["status"] == "active":
            attempt["draft_artifact"] = artifact_id


def pending_replan(state: dict) -> dict | None:
    """Return the first queued replan request."""
    return next((row for row in state.get("replan_requests", {}).values()
                 if row.get("status") == "queued"), None)


def _replan_input(hooks, state: dict) -> str:
    """Return a digest of the plan inputs that a replan uses."""
    formal = state["formalization"]
    contract = formal.get("contract") or {}
    return hooks.digest({
        "source": hooks.formal_source(state).get("sha256"),
        "spec": formal.get("spec"), "requirements": formal.get("requirements"),
        "tasks": {key: hooks.informal_interpretation_hash(task)
                  for key, task in state["formal_tasks"].items()},
        "bindings": contract.get("bindings"),
        "targets": {key: row.get("fingerprint") for key, row in contract.get("targets", {}).items()},
        "repairs": hooks.repair_digest(state),
    })


def _queue_replan(hooks, state: dict, author: str, reason: str, task_ids=None) -> dict:
    """Queue a replan request or merge it into the pending request."""
    targets = list(dict.fromkeys(task_ids or []))
    if set(targets) - state["formal_tasks"].keys():
        raise ValueError("re-chunk request has unknown tasks")
    existing = pending_replan(state)
    if existing:
        # Empty scope means global. Multiple requests conservatively union scope.
        existing["task_ids"] = sorted(set(existing["task_ids"]) | set(targets)) if existing["task_ids"] and targets else []
        if reason != existing["reason"] and reason not in existing.setdefault("additional_reasons", []):
            existing["additional_reasons"].append(reason)
        return existing
    input_sha256 = hooks._replan_input(state)
    for previous in state["replan_requests"].values():
        if (previous.get("status") == "complete" and previous.get("no_op")
                and previous.get("input_sha256") == input_sha256
                and set(previous["task_ids"]) == set(targets)
                and " ".join(previous["reason"].split()) == " ".join(str(reason).split())):
            return {**previous, "idempotent": True, "unchanged_plan": True}
    request = {"request_id": _id("replan"), "author": _text(author, "author", 100),
               "reason": _text(reason, "reason"), "task_ids": targets,
               "status": "queued", "created_at": time.time(), "input_sha256": input_sha256}
    state["replan_requests"][request["request_id"]] = request
    hooks._invalidate_review(state)
    _event(state, "rechunk_requested", **request)
    return request


def request_rechunk(hooks, forum_dir: Path, author: str, reason: str,
                    task_ids: list[str] | None = None) -> dict:
    """Queue a replan request during formalizing or critic."""
    with hooks.transaction(forum_dir) as state:
        if state["phase"] not in {"formalizing", "critic"}:
            raise ValueError("re-chunking can only be requested during formalizing or critic")
        if hooks.formal_source(state).get("candidate_id") != state["formalization"].get("solution_candidate"):
            raise ValueError("re-chunking requires the current bound formalization source")
        request = hooks._queue_replan(state, author, reason, task_ids)
    return deepcopy(request)


def begin_replan(hooks, forum_dir: Path, request_id: str, *, assignments: dict | None = None) -> dict:
    """Start a queued replan and go back to the chunking phase."""
    with hooks.transaction(forum_dir) as state:
        request = state["replan_requests"].get(request_id)
        if not request or request["status"] != "queued":
            if (state.get("replan") or {}).get("request_id") == request_id:
                return deepcopy(state)
            raise ValueError("unknown or already consumed replan request")
        if state["phase"] not in {"formalizing", "critic"}:
            raise ValueError("replanning requires an active formalization")
        state["replan"] = {"request_id": request_id, "request": deepcopy(request),
                           "previous_formalization": deepcopy(state["formalization"]),
                           "previous_tasks": deepcopy(state["formal_tasks"]),
                           "assignments": deepcopy(assignments or {}), "status": "chunking"}
        request["status"] = "processing"
        hooks._invalidate_review(state)
        state["formalization"]["status"] = "waiting"
        state["formalization"]["rechunk_reason"] = request["reason"]
        for attempt in state["chunking_attempts"]:
            if attempt.get("candidate_id") == state["formalization"].get("solution_candidate"):
                attempt["obsolete"] = True
        state["phase"] = "chunking"
        _event(state, "contract_reopened", request_id=request_id, task_ids=request["task_ids"],
               reason=request["reason"])
    return hooks.load_state(forum_dir)


def _source_obligations(requirements, spec) -> dict:
    """Return the requirements without tasks, the anchors and the scope as frozen obligations."""
    return {"requirements": [{key: value for key, value in row.items() if key != "tasks"}
                             for row in requirements], "anchors": deepcopy(spec["anchors"]),
            "scope": deepcopy(spec["scope"])}


def _invalidate_informal_tasks(hooks, invalidate_bindings, state: dict, seeds: set[str], *, reason: str) -> set[str]:
    """Reset the seed tasks, their dependents and their kernel meaning dependents to pending."""
    helpers = _helpers(hooks, "solve")

    tasks = state["formal_tasks"]
    affected = helpers._dependent_closure(tasks, seeds)
    contract = state["formalization"]["contract"]
    while True:
        contract, kernel_affected = invalidate_bindings(contract, affected)
        expanded = helpers._dependent_closure(tasks, affected | set(kernel_affected))
        if expanded == affected:
            break
        affected = expanded
    state["formalization"]["contract"] = contract
    for task_id in affected & tasks.keys():
        task = tasks[task_id]
        hooks._clear_manifest_repairs(state, task_id, status="superseded")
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
        if hooks.PIPELINE == "solve" and strategy.get("phase") != "formalizing":
            continue
        if strategy.get("target") in affected and strategy.get("status") in hooks._ACTIVE_STRATEGIES:
            strategy.update(status="cancelled", cancellation_reason=reason)
    hooks._invalidate_review(state)
    return affected


def _adopt_repairs(state, spec) -> None:
    """Resolve source issues with the repairs that the spec adopts."""
    adopted = {key for row in spec["arguments"] for key in row["repair_ids"]}
    source = formal_source(state)
    for key in adopted:
        repair = state["source_repairs"].get(key)
        if (not repair or repair.get("source_candidate") != source["candidate_id"]
                or repair.get("source_sha256") != source["sha256"]):
            raise ValueError("spec references unknown or stale source repair")
    for issue in state["source_issues"].values():
        if issue.get("status") == "resolved":
            continue
        if (not adopted.intersection(_live_repair_ids(issue))
                or adopted.intersection(issue.get("rejected_repair_ids", []))):
            raise ValueError("source issue needs an explicit adopted repair before replanning")
        issue.update(status="resolved", owner=None, adopted_repairs=sorted(adopted.intersection(issue["repair_ids"])))


def prepare_informal_plan(
    hooks, pipeline: str, state: dict, dag: dict, *, main_sha: str, contract: dict,
    attempt_id: str | None = None, compiler_metadata: dict | None = None,
) -> dict:
    """Prepare a copy of the plan. Keep the source requirements and all valid results."""
    state = deepcopy(state)
    if state["phase"] != "chunking":
        raise ValueError("informal plans can only be initialized during chunking")
    source = hooks.formal_source(state)
    if not hooks._FULL_SHA_RE.fullmatch(main_sha):
        raise ValueError("formalization requires a full main commit")
    requirements = hooks.normalize_requirements(dag["requirements"], dag["chunks"], hooks.source_refs(state))
    spec = hooks.normalize_spec(
        dag["spec"], source=source, requirements=requirements, tasks=dag["chunks"], allow_unresolved=True,
    )
    nodes = hooks.normalize_informal_nodes(dag["chunks"], requirements, spec, source)
    if (contract.get("version") != 3 or contract.get("sha256") != hooks._contract_digest(contract)
            or contract.get("solution_candidate") != source.get("candidate_id")
            or contract.get("solution_sha256") != source.get("sha256")
            or contract.get("spec_sha256") != hooks.digest(spec)
            or contract.get("requirements") != requirements
            or not isinstance(contract.get("environment"), dict)):
        raise ValueError("informal plan requires a current controller-built source contract")
    previous = state["formalization"]
    if pipeline in ("formalize", "bump") and state.get("project_baseline") is not None:
        _baseline_matches = hooks._baseline_matches_import()
        if not _baseline_matches(state, contract):
            raise ValueError("informal plan must preserve the original project baseline")
        previous_baseline = (previous.get("contract") or {}).get("project_baseline")
        if previous_baseline and contract.get("project_baseline") != previous_baseline:
            raise ValueError("replanning cannot change existing-project target scope")
    obligations = hooks._source_obligations(requirements, spec)
    if previous.get("source_obligations") and previous["source_obligations"] != obligations:
        raise ValueError("replanning cannot rewrite original source obligations")
    old = state["formal_tasks"]
    if old.keys() - nodes.keys():
        raise ValueError("removing chunks requires explicit refine_chunks replacement history")
    hooks._adopt_repairs(state, spec)
    tasks, affected = {}, set()
    for key, node in nodes.items():
        prior = old.get(key)
        tasks[key] = {**deepcopy(prior or {}), **node,
            "description": node["informal_statement"],
            "revision": (prior or {}).get("revision", 1),
            "interpretation_sha256": hooks.informal_interpretation_hash(node)}
        if prior and hooks.informal_interpretation_hash(prior) != hooks.informal_interpretation_hash(node):
            tasks[key].setdefault("interpretation_history", []).append({
                "timestamp": time.time(), "interpretation": {field: deepcopy(prior.get(field)) for field in node}})
            affected.add(key)
        if not prior:
            tasks[key].update(status="pending", accepted_candidate=None, outputs=[], lean_decl="", lean_file="",
                representation={"status": "missing", "candidate_id": None},
                verification={"status": "pending", "candidate_id": None},
                faithfulness={"status": "unreviewed", "verdict_id": None})
    # Keep the adopted targets when only the plan metadata changes.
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
        if pipeline in ("formalize", "bump"):
            adopted_output_records = hooks._adopted_output_records_import()
            contract["adopted_outputs"] = adopted_output_records(previous["contract"])
        for field, kind in (("external_declarations", "library"), ("prerequisite_declarations", "declaration")):
            if field in contract:
                names = {row["resolution"]["declaration"] for row in spec["prerequisites"]
                         if row["resolution"]["kind"] == kind}
                contract[field] = {name: record for name, record in contract[field].items() if name in names}
    contract = deepcopy(contract)
    contract["obligation_ids"] = sorted(tasks)
    contract["sha256"] = hooks._contract_digest(contract)
    state["formal_tasks"] = tasks
    revision = previous.get("revision", 0) + 1
    state["formalization"] = {"revision": revision, "status": "active",
        "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"],
        "main_sha": main_sha, "requirements": requirements, "spec": spec, "contract": contract,
        "source_obligations": obligations, "review_snapshot": None, "pending_verdict_id": None}
    if pipeline == "bump":
        hooks._bind_plan_tasks(state, contract, old, compiler_metadata)
    if affected:
        if pipeline == "solve":
            affected = hooks._invalidate_formal_tasks(state, affected, reason="informal interpretation changed")
        else:
            affected = hooks._invalidate_informal_tasks(state, affected, reason="informal interpretation changed")
    carried = [key for key, task in tasks.items() if task["status"] == "complete"]
    state["phase"] = "formalizing"
    queue_representation_review = hooks._queue_representation_review_import()
    for key in tasks:
        queue_representation_review(state, key)
    replan = state.get("replan") or {}
    if replan:
        replan.update(status="complete", affected_tasks=sorted(affected), carried_tasks=carried)
        request = state["replan_requests"][replan["request_id"]]
        request.update(status="complete", no_op=request.get("input_sha256") == hooks._replan_input(state))
    hooks._event(
        state, "formalization_initialized", formalization_revision=revision, tasks=list(tasks),
        solution_candidate=source["candidate_id"], affected_tasks=sorted(affected), carried_tasks=carried,
    )
    if attempt_id is not None:
        hooks._record_chunking_outcome(state, attempt_id, succeeded=True, chunk_count=len(tasks))
        state["formalization"]["chunking_attempt_id"] = attempt_id
    return state


def initialize_informal_plan(hooks, forum_dir: Path, dag: dict, *, main_sha: str, contract: dict,
                             attempt_id: str | None = None,
                             expected_revision: int | None = None,
                             plan_artifact: str | None = None) -> dict:
    """Publish a prepared informal plan in one transaction."""
    with hooks.transaction(forum_dir) as state:
        if expected_revision is not None and state["revision"] != expected_revision:
            raise ValueError("chunking state changed; refresh the draft against the current plan")
        prepared = hooks.prepare_informal_plan(
            state, dag, main_sha=main_sha, contract=contract, attempt_id=attempt_id,
        )
        if plan_artifact is not None:
            prepared["formalization"]["plan_artifact"] = plan_artifact
        prepared.pop("chunking_failure", None)
        state.clear()
        state.update(prepared)
    return hooks.load_state(forum_dir)


def refine_chunks(hooks, forum_dir: Path, author: str, expected_revision: int, changes: dict) -> dict:
    """Apply informal graph edits atomically."""
    return _refine_chunks(hooks, forum_dir, author, expected_revision, changes)


def _refine_chunks(
    hooks, forum_dir: Path, author: str, expected_revision: int, changes: dict, *,
    solve: bool = False, bump: bool = False,
) -> dict:
    """Check and apply all changes to the informal graph in one transaction."""
    author = _text(author, "author", 100)
    if not isinstance(changes, dict) or set(changes) - {"upserts", "replacements", "reopen_representations", "prerequisite_resolutions"}:
        raise ValueError("refinement requires upserts, replacements or reopen_representations")
    upserts, replacements = changes.get("upserts", []), changes.get("replacements", [])
    reopens = changes.get("reopen_representations", [])
    resolutions = changes.get("prerequisite_resolutions", [])
    if (not isinstance(upserts, list) or not isinstance(replacements, list) or not isinstance(reopens, list)
            or not isinstance(resolutions, list) or not (upserts or replacements or reopens or resolutions)):
        raise ValueError("refinement requires nonempty changes")
    with hooks.transaction(forum_dir) as state:
        if type(expected_revision) is not int or expected_revision != state["revision"]:
            return {"status": "conflict", "revision": state["revision"]}
        if state["phase"] != "formalizing" or (state["formalization"].get("contract") or {}).get("version") != 3:
            raise ValueError("refinement requires an active informal formalization plan")
        if bump:
            hooks._require_merge_identities(state)
        formal, tasks = state["formalization"], state["formal_tasks"]
        if bump:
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
            old_ids = hooks._reference_list(row["old_ids"], "old_ids")
            new_ids = hooks._reference_list(row["new_ids"], "new_ids")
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
        requirements = hooks.normalize_requirements(requirements, rows, hooks.source_refs(state))
        spec = hooks.normalize_spec(spec, source=hooks.formal_source(state), requirements=requirements, tasks=rows, allow_unresolved=True)
        if solve:
            hooks._check_refinement_repairs(spec)
        nodes = hooks.normalize_informal_nodes(rows, requirements, spec, hooks.formal_source(state))
        if (not removed and not reopen_ids and requirements == formal["requirements"]
                and spec == formal["spec"] and nodes.keys() == tasks.keys()
                and all(all(task.get(field) == value for field, value in nodes[key].items())
                        for key, task in tasks.items())):
            return {"status": "noop", "revision": expected_revision, "affected_tasks": []}
        # Adding/correcting a proof-only graph edge does not change the adopted
        # Lean statement or its kernel proof. Re-review its correspondence, but
        # retain exact machine evidence; statement/meaning changes still reopen.
        def representation_meaning(task):
            return hooks.informal_interpretation_hash({**task, "proof_dependencies": []})
        proof_edges_changed = {key for key in nodes.keys() & tasks.keys()
                               if nodes[key].get("proof_dependencies") != tasks[key].get("proof_dependencies")}
        correspondence_affected.update(proof_edges_changed)
        affected = removed | reopen_ids | {key for key in nodes.keys() & tasks.keys()
                              if representation_meaning(nodes[key]) != representation_meaning(tasks[key])}
        if solve:
            affected = hooks._invalidate_formal_tasks(state, affected, reason="informal graph refined") if affected else set()
        else:
            affected = hooks._invalidate_informal_tasks(state, affected, reason="informal graph refined") if affected else set()
        for key in removed:
            retired = tasks.pop(key)
            retired.update(status="superseded", replaced_by=replacement_map[key])
            state["retired_tasks"][key] = retired
        for key, node in nodes.items():
            previous = deepcopy(tasks.get(key, {}))
            tasks[key] = {**previous, **node, "description": node["informal_statement"],
                          "interpretation_sha256": hooks.informal_interpretation_hash(node)}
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
                                  spec_sha256=hooks.digest(spec), obligation_ids=sorted(tasks))
        if bump:
            hooks._refine_migration_tasks(state, formal, changes, previous_tasks)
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
        formal["contract"]["sha256"] = hooks._contract_digest(formal["contract"])
        queue_representation_review = hooks._queue_representation_review_import()
        for key in tasks:
            queue_representation_review(state, key)
        hooks._invalidate_review(state)
        record = {"author": author, "timestamp": time.time(), "previous_revision": expected_revision,
                  "changes": deepcopy(changes), "affected_tasks": sorted(affected)}
        state["refinements"].append(record)
        _event(state, "chunks_refined", author=author, affected_tasks=sorted(affected),
               task_ids=sorted(changed_ids), replacements=deepcopy(replacements))
    return {"status": "refined", "revision": expected_revision + 1, "affected_tasks": sorted(affected)}


def initialize_formal_tasks(
    hooks,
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
    """Create formal tasks from chunks and a frozen contract during chunking."""
    helpers = _helpers(hooks, "solve")
    with hooks.transaction(forum_dir) as state:
        if state["phase"] != "chunking":
            raise ValueError("formal tasks can only be initialized during chunking")
        source = hooks.formal_source(state)
        if source.get("candidate_id") != solution_candidate:
            raise ValueError("formal task graph does not target the bound formalization source")
        if source.get("sha256") != solution_sha256:
            raise ValueError("formal task graph does not match the bound source SHA-256")
        if not hooks._FULL_SHA_RE.fullmatch(main_sha):
            raise ValueError("formalization requires a full main commit")
        if not chunks:
            raise ValueError("formalization DAG contains no chunks")
        ids = [str(chunk.get("id") or "").strip() for chunk in chunks]
        if any(not item for item in ids) or len(set(ids)) != len(ids):
            raise ValueError("formalization chunks require unique nonempty ids")
        tasks = {}
        declarations = set()
        refs = hooks.source_refs(state)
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
            sources = hooks._reference_list(chunk.get("source_components"), "source_components")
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
        requirements = hooks._validate_requirements(requirements, tasks, refs)
        if not isinstance(contract, dict) or not hooks._ARTIFACT_SHA_RE.fullmatch(str(contract.get("sha256") or "")):
            raise ValueError("formalization requires a controller-built contract SHA-256")
        if (contract.get("solution_candidate") != source["candidate_id"]
                or contract.get("solution_sha256") != source["sha256"]):
            raise ValueError("formalization contract does not match the bound supplied source")
        if not isinstance(contract.get("targets"), dict) or set(contract["targets"]) != declarations:
            raise ValueError("formalization contract targets must exactly match chunk declarations")
        if not isinstance(contract.get("environment"), dict):
            raise ValueError("formalization contract requires its build environment")
        if "requirements" in contract and hooks._validate_requirements(contract["requirements"], tasks, refs) != requirements:
            raise ValueError("requirements ledger differs from the frozen formalization contract")
        spec = hooks.normalize_spec(contract.get("spec"), source=source, requirements=requirements, tasks=tasks)
        if contract.get("spec_sha256") != hooks.digest(spec):
            raise ValueError("source specification differs from its frozen digest")
        if hooks.PIPELINE == "solve":
            hooks._adopt_repairs(state, spec)
        else:
            adopted_repairs = {key for row in spec["arguments"] for key in row["repair_ids"]}
            for key in adopted_repairs:
                repair = state["source_repairs"].get(key)
                if (not repair or repair.get("source_candidate") != solution_candidate
                        or repair.get("source_sha256") != solution_sha256):
                    raise ValueError("spec references unknown or stale source repair")
            for issue in state["source_issues"].values():
                if (not adopted_repairs.intersection(_live_repair_ids(issue))
                        or adopted_repairs.intersection(issue.get("rejected_repair_ids", []))):
                    raise ValueError("source issue needs an explicit adopted repair before freezing")
                issue.update(status="resolved", owner=None, adopted_repairs=sorted(
                    adopted_repairs.intersection(issue["repair_ids"])))
        old_tasks = state["formal_tasks"]
        replan = state.get("replan") or {}
        affected = set(replan.get("request", {}).get("task_ids", []))
        if replan and not affected:
            affected = set(old_tasks) | set(tasks)
        for task_id, task in tasks.items():
            task["spec_sha256"] = hooks.task_spec_hash(task, requirements, spec, contract)
            if task["spec_sha256"] != old_tasks.get(task_id, {}).get("spec_sha256"):
                affected.add(task_id)
        affected |= old_tasks.keys() - tasks.keys()
        while True:
            expanded = helpers._dependent_closure(tasks, affected) | helpers._dependent_closure(old_tasks, affected)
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
        affected = helpers._dependent_closure(tasks, affected)
        for task_id in affected & tasks.keys():
            task = tasks[task_id]
            task.update(revision=int(old_tasks.get(task_id, {}).get("revision", 0)) + 1,
                        status="pending", accepted_candidate=None)
            task.pop("revalidation", None)
        carried = [task_id for task_id in carried if task_id not in affected]
        revision = int(state["formalization"].get("revision", 0)) + 1
        state["formal_tasks"] = tasks
        for candidate in state["formal_candidates"].values():
            if not hooks.candidate_is_current(state, candidate) and candidate.get("status") in {"submitted", "merging"}:
                candidate.update(status="superseded", supersession_reason="formal task revision changed")
        for strategy in state["strategies"].values():
            if hooks.PIPELINE == "solve" and strategy.get("phase") != "formalizing":
                continue
            if (strategy.get("target") in affected or not strategy.get("target")) and strategy.get("status") in hooks._ACTIVE_STRATEGIES:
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
        helpers._event(state, "formalization_initialized", formalization_revision=revision,
               tasks=ids, solution_candidate=solution_candidate, affected_tasks=sorted(affected), carried_tasks=carried)
    return hooks.load_state(forum_dir)


def _reference_list(value, field: str) -> list[str]:
    """Return the list when it holds unique nonempty stripped strings."""
    if not isinstance(value, list) or not value or any(
        not isinstance(item, str) or not item.strip() or item != item.strip() for item in value
    ):
        raise ValueError(f"{field} requires a nonempty list of nonempty references")
    if len(value) != len(set(value)):
        raise ValueError(f"{field} contains duplicate references")
    return list(value)


def submission_blockers(output_manifest_blockers, prerequisite_blockers, state: dict, task_id: str, stage: str = "complete", *,
                        outputs: list[dict] | None = None) -> list[dict]:
    """Return output manifest and prerequisite blockers for a proposed submission."""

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
    return (output_manifest_blockers(contract, task_ids=set(tasks), task_id=task_id,
                                     proposed_outputs=proposed)
            + prerequisite_blockers(contract, completed=completed,
                                    final=bool(tasks) and completed == set(tasks)))


def _manifest_repair_context(hooks, state: dict, task_id: str) -> dict:
    """Return the run, source, task, main and contract identity for a manifest repair."""
    formal = state.get("formalization", {})
    task = state.get("formal_tasks", {}).get(task_id, {})
    source = hooks.formal_source(state)
    return {"run_id": state.get("run_id"), "solution_candidate": source.get("candidate_id"),
            "solution_sha256": source.get("sha256"), "task_revision": task.get("revision"),
            "interpretation_sha256": task.get("interpretation_sha256"),
            "main_sha": formal.get("main_sha"),
            "contract_sha256": (formal.get("contract") or {}).get("sha256"),
            "outputs": deepcopy(task.get("outputs", []))}


def current_manifest_repairs(hooks, state: dict, task_id: str = "") -> list[dict]:
    """Return open or exhausted manifest repairs for pending tasks with the current context."""
    if state.get("phase") != "formalizing":
        return []
    result = []
    for repair in state.get("manifest_repairs", {}).values():
        target = repair.get("task_id")
        task = state.get("formal_tasks", {}).get(target, {})
        if (repair.get("status") in {"open", "exhausted"}
                and (not task_id or target == task_id)
                and task.get("status") == "pending"
                and repair.get("context") == hooks._manifest_repair_context(state, target)):
            result.append(deepcopy(repair))
    return sorted(result, key=lambda row: (row.get("created_at", 0), row["repair_id"]))


def _record_manifest_repair(hooks, state: dict, task_id: str, blockers: list[dict], *,
                            origin: str, kind: str = "output_manifest", evidence: dict | None = None) -> dict | None:
    """Record a manifest repair for output or critic representation blockers."""
    selected = [deepcopy(row) for row in blockers if row.get("code") in {
        "output_manifest_changed", "critic_representation_repair"}]
    if not selected:
        return None
    context = hooks._manifest_repair_context(state, task_id)
    current_representation_review = hooks._current_representation_review_import()
    rejected = current_representation_review(state, task_id)
    if rejected and rejected.get("status") == "encoding_error":
        return hooks._record_encoding_repair(state, task_id, rejected, context=context)
    input_sha = hooks.digest({"context": context, "kind": kind, "blockers": selected})
    repairs = state.setdefault("manifest_repairs", {})
    for existing in repairs.values():
        if existing.get("input_sha256") == input_sha:
            # Clearing a diagnostic on a valid submission is not proof success.
            # If that candidate fails and the same mismatch returns, retain the
            # attempt budget but make the repair visible to scheduling again.
            if existing.get("status") == "cleared":
                existing.update(status="open")
                existing.pop("resolved_at", None)
                _event(state, "manifest_repair_reopened", repair_id=existing["repair_id"], task_id=task_id)
            return deepcopy(existing)
    for existing in repairs.values():
        if (existing.get("task_id") == task_id and existing.get("status") in {"open", "exhausted"}
                and existing.get("context") != context):
            existing.update(status="superseded", resolved_at=time.time())
    repair = {"repair_id": _id("manifest-repair"), "input_sha256": input_sha,
              "task_id": task_id, "origin": origin, "kind": kind, "context": context,
              "blockers": selected, "status": "open", "attempts": [], "created_at": time.time(),
              "evidence": deepcopy(evidence or {})}
    repairs[repair["repair_id"]] = repair
    _event(state, "manifest_repair_requested", repair_id=repair["repair_id"], task_id=task_id,
           input_sha256=input_sha, origin=origin)
    return deepcopy(repair)


def _record_encoding_repair(hooks, state: dict, task_id: str, review: dict, *, context: dict) -> dict:
    """Record one repair budget for a rejected representation."""
    budget_sha = hooks.digest({"run_id": state.get("run_id"), "task_id": task_id,
                         "representation_input_sha256": review["input_sha256"]})
    repairs = state.setdefault("manifest_repairs", {})
    matching = [row for row in repairs.values() if row.get("task_id") == task_id and (
        row.get("budget_sha256") == budget_sha
        # Migrate current pre-fix diagnostics without granting their authors
        # another try just because the old code recorded several rationales.
        or (not row.get("budget_sha256") and row.get("context") == context))]
    # Preserve an already-dispatched owner's record ID when coalescing legacy
    # diagnostics, so its normal finish call closes the retained attempt.
    matching.sort(key=lambda row: (not any(attempt.get("status") == "started"
                                           for attempt in row.get("attempts", [])),
                                   row.get("created_at", 0), row["repair_id"]))
    repair = matching[0] if matching else {
        "repair_id": _id("manifest-repair"), "task_id": task_id,
        "created_at": time.time(), "attempts": [], "status": "open",
    }
    attempts = []
    for row in matching:
        for attempt in row.get("attempts", []):
            if attempt not in attempts:
                attempts.append(deepcopy(attempt))
    exhausted = any(row.get("status") == "exhausted" or row.get("exhausted_at") for row in matching)
    blockers = [{"code": "critic_representation_repair", "task_ids": [task_id],
                 "deterministic": False, "prerequisite_id": "",
                 "message": review.get("review", {}).get("rationale", "Current representation was rejected."),
                 "required_action": "Explicitly refine the rejected representation, preserving useful proof work; "
                                    "resubmit for normal kernel and representation checks."}]
    identity = hooks.digest({"context": context, "budget_sha256": budget_sha})
    changed = repair.get("input_sha256") != identity or repair.get("status") not in {"open", "exhausted"}
    repair.update(context=deepcopy(context), input_sha256=identity, budget_sha256=budget_sha,
                  origin="representation_review", kind="rejected_encoding", blockers=blockers,
                  evidence={"representation_input_sha256": review["input_sha256"]},
                  status="exhausted" if exhausted else "open", attempts=attempts)
    repair.pop("resolved_at", None)
    repairs[repair["repair_id"]] = repair
    for row in repairs.values():
        if (row is not repair and row.get("task_id") == task_id
                and row.get("status") in {"open", "exhausted"}):
            row.update(status="superseded", resolved_at=time.time())
    if changed:
        _event(state, "manifest_repair_requested", repair_id=repair["repair_id"], task_id=task_id,
               input_sha256=identity, budget_sha256=budget_sha, origin="representation_review")
    return deepcopy(repair)


def _reconcile_rejected_representation(hooks, state: dict, task_id: str, review: dict) -> None:
    """Set a task with a rejected representation back to pending."""
    task = state["formal_tasks"][task_id]
    changed = task.get("status") != "pending" or task.get("accepted_candidate") is not None
    task.update(status="pending", accepted_candidate=None)
    # Keep the adopted binding and its kernel receipt as diagnostics. Making
    # either available to dependents still requires an aligned exact review.
    faithfulness = {**task.get("faithfulness", {}), "status": "changes_requested",
                    "representation_input_sha256": review["input_sha256"]}
    changed = changed or task.get("faithfulness") != faithfulness
    task["faithfulness"] = faithfulness
    hooks._record_encoding_repair(state, task_id, review, context=hooks._manifest_repair_context(state, task_id))
    if changed:
        hooks._invalidate_review(state)
        _event(state, "rejected_representation_reconciled", task_id=task_id,
               input_sha256=review["input_sha256"])


def reconcile_rejected_representations(hooks, current_representation_review, forum_dir: Path) -> dict:
    """Reconcile all tasks that have encoding error reviews after a restart."""
    with hooks.transaction(forum_dir) as state:
        if state.get("phase") == "formalizing":
            for task_id in state.get("formal_tasks", {}):
                review = current_representation_review(state, task_id)
                if review and review.get("status") == "encoding_error":
                    hooks._reconcile_rejected_representation(state, task_id, review)
    return hooks.load_state(forum_dir)


def _clear_manifest_repairs(state: dict, task_id: str, *, status: str = "cleared") -> None:
    """Set the open or exhausted manifest repairs of the task to the given status."""
    for repair in state.get("manifest_repairs", {}).values():
        if repair.get("task_id") == task_id and repair.get("status") in {"open", "exhausted"}:
            repair.update(status=status, resolved_at=time.time())
            _event(state, "manifest_repair_" + status, repair_id=repair["repair_id"], task_id=task_id)


def begin_manifest_repair_attempt(hooks, forum_dir: Path, repair_id: str, author: str, *,
                                  input_sha256: str | None = None) -> dict:
    """Start an attempt of the author on an open current manifest repair."""
    author = author_key(_text(author, "author", 100))
    with hooks.transaction(forum_dir) as state:
        repair = state.get("manifest_repairs", {}).get(repair_id)
        current = {row["repair_id"] for row in hooks.current_manifest_repairs(state)}
        if not repair or repair_id not in current or repair["status"] != "open":
            return {"status": "stale"}
        if input_sha256 is not None and not hooks.repair_available_to(
                state, author, repair["task_id"], repair_id, input_sha256):
            return {"status": "unavailable", "repair": deepcopy(repair)}
        if any(author_key(row["author"]) == author for row in repair["attempts"]):
            return {"status": "attempted", "repair": deepcopy(repair)}
        scope = _dependent_closure(state["formal_tasks"], {repair["task_id"]})
        if any(candidate.get("task_id") in scope and hooks.candidate_is_current(state, candidate)
               and candidate.get("status") in {"submitted", "merging"}
               for candidate in state["formal_candidates"].values()):
            return {"status": "conflict", "repair": deepcopy(repair)}
        for row in hooks.current_manifest_repairs(state):
            other_scope = _dependent_closure(state["formal_tasks"], {row["task_id"]})
            if scope & other_scope and any(attempt["status"] == "started" for attempt in row["attempts"]):
                return {"status": "conflict", "repair": deepcopy(repair)}
        repair["attempts"].append({"author": author, "status": "started", "started_at": time.time()})
        _event(state, "manifest_repair_attempt_started", repair_id=repair_id, author=author)
        return {"status": "started", "repair": deepcopy(repair)}


def finish_manifest_repair_attempt(hooks, forum_dir: Path, repair_id: str, author: str, outcome: str) -> None:
    """Close the started repair attempt of the author with the given outcome."""
    if outcome not in {"yielded", "interrupted", "failed"}:
        raise ValueError("unknown manifest repair attempt outcome")
    with hooks.transaction(forum_dir) as state:
        repair = state.get("manifest_repairs", {}).get(repair_id, {})
        for attempt in repair.get("attempts", []):
            if author_key(attempt["author"]) == author_key(author) and attempt["status"] == "started":
                attempt.update(status=outcome, finished_at=time.time())
                _event(state, "manifest_repair_attempt_finished", repair_id=repair_id,
                       author=author_key(author), outcome=outcome)


def mark_manifest_repair_exhausted(hooks, forum_dir: Path, repair_id: str) -> None:
    """Mark an open current repair exhausted when no attempt is running."""
    with hooks.transaction(forum_dir) as state:
        current = {row["repair_id"] for row in hooks.current_manifest_repairs(state)}
        repair = state.get("manifest_repairs", {}).get(repair_id, {})
        if (repair_id in current and repair.get("status") == "open"
                and not any(row["status"] == "started" for row in repair.get("attempts", []))):
            repair.update(status="exhausted", exhausted_at=time.time())
            _event(state, "manifest_repair_exhausted", repair_id=repair_id, task_id=repair["task_id"])


def preflight_formal_submission(hooks, forum_dir: Path, strategy_id: str, author: str, task_id: str, *,
                                stage: str = "complete", outputs: list[dict] | None = None) -> dict:
    """Check a submission before staging."""
    with hooks.transaction(forum_dir) as state:
        task = state.get("formal_tasks", {}).get(task_id)
        strategy = state.get("strategies", {}).get(strategy_id)
        if state.get("phase") != "formalizing" or not task or task.get("status") == "complete":
            raise ValueError("formalization task is unavailable")
        if (not strategy or strategy.get("phase") != "formalizing" or strategy.get("target") != task_id
                or not hooks.strategy_is_current(state, strategy) or not participates(strategy, author)
                or strategy.get("status") not in {"claimed", "paused"}):
            raise ValueError("author must own or assist a current strategy for this formal task")
        for candidate in state["formal_candidates"].values():
            if (candidate.get("task_id") == task_id and hooks.candidate_is_current(state, candidate)
                    and candidate.get("status") in {"submitted", "merging"}):
                return {"status": "conflict", "candidate": deepcopy(candidate)}
        if strategy.get("status") != "claimed" or task.get("status") != "pending":
            raise ValueError("formal strategy/task is not accepting a new candidate")
        blockers = hooks.submission_blockers(state, task_id, stage, outputs=outputs)
        if blockers:
            repair = hooks._record_manifest_repair(state, task_id, blockers, origin="preflight")
            return {"status": "blocked", "task_id": task_id, "blockers": blockers, "repair": repair,
                    "error": "; ".join(row["message"] for row in blockers),
                    "next_action": "Resolve the listed records; explicitly refine adopted representations before changing outputs. "
                                   "Preserve existing proof work. No candidate, build or review interrupt was queued."}
        return {"status": "ok", "context": hooks._manifest_repair_context(state, task_id)}


def interface_available(hooks, state: dict, task: dict | str) -> bool:
    """Return True when the task is complete or its representation is adopted."""
    task = state.get("formal_tasks", {}).get(task, {}) if isinstance(task, str) else task
    adopted = bool(task and (task.get("status") == "complete"
                            or task.get("representation", {}).get("status") == "adopted"))
    if not adopted or (state.get("formalization", {}).get("contract") or {}).get("representation_review_policy") != 1:
        return adopted
    current_representation_review = hooks._current_representation_review_import()
    return (current_representation_review(state, task["task_id"]) or {}).get("status") == "aligned"


def task_ready(hooks, state: dict, task: dict | str) -> bool:
    """Return True when a pending task has no blocking source issue and all its dependencies are
    available.
    """
    task = state.get("formal_tasks", {}).get(task, {}) if isinstance(task, str) else task
    if (not task or task.get("status") != "pending"
            or source_issues_blocking_task(state, task["task_id"])):
        return False
    if task.get("representation", {}).get("status") == "adopted" and not hooks.interface_available(state, task):
        return False
    if "statement_dependencies" in task:
        dependencies = set(task["statement_dependencies"])
        if (task.get("representation", {}).get("status") == "adopted"
                and (state.get("formalization", {}).get("contract") or {}).get("representation_review_policy") == 1):
            dependencies.update(task.get("proof_dependencies", []))
        return all(hooks.interface_available(state, dep) for dep in dependencies)
    return all(state["formal_tasks"].get(dep, {}).get("status") == "complete"
               for dep in task.get("dependencies", []))


def repair_available_to(hooks, state: dict, author: str, task_id: str,
                        repair_id: str, input_sha256: str) -> bool:
    """Return True when the author may work on the current repair input."""
    author = author_key(author)
    repair = next((row for row in hooks.current_manifest_repairs(state, task_id)
                   if row["repair_id"] == repair_id), None)
    if (not author or not repair or repair.get("status") != "open"
            or repair.get("input_sha256") != input_sha256 or pending_replan(state)
            or source_issues_blocking_task(state, task_id)
            or any(author_key(row.get("author")) == author for row in repair.get("attempts", []))):
        return False
    if not hooks.task_available_to(state, author, task_id):
        current_representation_review = hooks._current_representation_review_import()
        task = state["formal_tasks"][task_id]
        review = current_representation_review(state, task_id)
        if (repair.get("kind") != "rejected_encoding" or not review
                or review.get("status") != "encoding_error"
                or repair.get("evidence", {}).get("representation_input_sha256") != review["input_sha256"]):
            return False
        # Relax only the target's own rejected interface gate. Its upstream
        # statement/proof interfaces and source diagnoses remain hard gates.
        if "statement_dependencies" in task:
            dependencies = set(task["statement_dependencies"]) | set(task.get("proof_dependencies", []))
            if not all(hooks.interface_available(state, dependency) for dependency in dependencies):
                return False
        elif not all(state["formal_tasks"].get(key, {}).get("status") == "complete"
                     for key in task.get("dependencies", [])):
            return False
    scope = _dependent_closure(state["formal_tasks"], {task_id})
    if any(candidate.get("task_id") in scope and hooks.candidate_is_current(state, candidate)
           and candidate.get("status") in {"submitted", "merging"}
           for candidate in state.get("formal_candidates", {}).values()):
        return False
    for row in hooks.current_manifest_repairs(state):
        if (scope & _dependent_closure(state["formal_tasks"], {row["task_id"]})
                and any(attempt.get("status") == "started" for attempt in row.get("attempts", []))):
            return False
    return True


def _task_dependencies(state: dict, task_id: str) -> set[str]:
    """Return all transitive statement, proof and general dependencies of a task."""
    tasks, pending, seen = state.get("formal_tasks", {}), [task_id], set()
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        row = tasks.get(key, {})
        pending.extend(set(row.get("dependencies", []))
                       | set(row.get("statement_dependencies", []))
                       | set(row.get("proof_dependencies", [])))
    return seen - {task_id}


def _rejection_identity(hooks, state: dict, author: str, task_id: str) -> str | None:
    # Retain a participant's observed rejection after yielding releases its claim.
    # Otherwise detaching an assistant would itself appear to be new progress.
    """Return the ID of the latest failed candidate that the author saw for the task."""
    remembered = hooks._yield_record(state, author, task_id).get("rejection_candidate_id")
    relevant = [row for row in state.get("formal_candidates", {}).values()
        if row.get("task_id") == task_id and hooks.candidate_is_current(state, row)
        and (row.get("status") == "merged" or (row.get("status") == "failed" and (
            author_key(row.get("author")) == author_key(author)
            or participates(state.get("strategies", {}).get(row.get("strategy_id"), {}), author)
            or row.get("candidate_id") == remembered)))]
    latest = max(relevant, key=lambda row: row.get("updated_at", row.get("created_at", 0)), default={})
    return latest.get("candidate_id") if latest.get("status") == "failed" else None


def _attempt_progress(hooks, reservations, representation_snapshot, state: dict, author: str, task_id: str) -> str:
    """Return a digest of the inputs that count as progress for a task attempt."""
    tasks = state.get("formal_tasks", {})
    targets = (state.get("formalization", {}).get("contract") or {}).get("targets", {})
    relevant = _task_dependencies(state, task_id) | {task_id}
    source = hooks.formal_source(state)
    rejection = state.get("formal_candidates", {}).get(hooks._rejection_identity(state, author, task_id), {})
    blocker_prerequisites = {key for row in rejection.get("blockers", [])
                            for key in row.get("prerequisite_ids", [])}
    blocker_prerequisites.update(row["prerequisite_id"] for row in rejection.get("blockers", [])
                                 if row.get("prerequisite_id"))
    spec = state.get("formalization", {}).get("spec") or {}
    # A final candidate can be blocked by prerequisite metadata belonging to a
    # different completed task. Its actual correction must wake this attempt.
    final_scope = all(key == task_id or row.get("status") == "complete" for key, row in tasks.items())
    prerequisites = {row["id"]: row for row in spec.get("prerequisites", [])
                     if final_scope or row["id"] in blocker_prerequisites
                     or relevant.intersection(row.get("needed_by", []))}
    return hooks.digest({
        "source": [source.get("candidate_id"), source.get("sha256")],
        "manifest_repair_inputs": sorted(row["input_sha256"] for row in hooks.current_manifest_repairs(state)
                                         if row["task_id"] in relevant),
        "rejection": hooks._failure_progress(rejection),
        "prerequisites": prerequisites,
        "writable_files": sorted(path for path, row in reservations(state).items()
                                 if task_id in {row["owner_task"], *row["shared_with"]}),
        "representation_reviews": {key: row for key, row in representation_snapshot(state).items()
                                   if key in relevant},
        "tasks": {key: {
            "revision": tasks.get(key, {}).get("revision"),
            "interpretation": hooks.informal_interpretation_hash(tasks.get(key, {})),
            "dependencies": sorted(set(tasks.get(key, {}).get("dependencies", []))),
            "outputs": tasks.get(key, {}).get("outputs", []),
            # A new receipt ID is not new mathematics or source. Use the
            # adopted task-local semantic identities, not candidate metadata.
            "representation": {
                "status": tasks.get(key, {}).get("representation", {}).get("status"),
                "targets": {
                    output["declaration"]: targets.get(output["declaration"], {}).get("fingerprint")
                    for output in tasks.get(key, {}).get("outputs", [])
                },
            },
            "complete": tasks.get(key, {}).get("status") == "complete",
            "critic_feedback": tasks.get(key, {}).get("faithfulness", {}).get("feedback_sha256"),
        } for key in sorted(relevant)},
    })


def _failure_progress(hooks, candidate: dict) -> str | None:
    """Return a digest of the causal failure details of a candidate."""
    if not candidate:
        return None
    def causal(value):
        if isinstance(value, dict):
            return {key: causal(item) for key, item in value.items() if key not in {
                "candidate_id", "artifact_id", "snapshot_id", "timestamp", "created_at", "updated_at",
            }}
        if isinstance(value, list):
            return [causal(item) for item in value]
        if isinstance(value, str):
            # Artifact references are telemetry even when an older verifier
            # embedded them in its message instead of a structured field.
            return re.sub(r"\bartifact-[0-9a-f]{12}\b", "artifact-<reference>", value)
        return value
    return hooks.digest({
        "input_sha256": candidate.get("failure_context", {}).get("input_sha256"),
        "diff_sha256": candidate.get("diff_sha256"), "outputs": candidate.get("outputs", []),
        "stage": candidate.get("stage", "complete"), "failure_kind": candidate.get("failure_kind"),
        "blockers": causal(candidate.get("blockers", [])),
        "error": causal(candidate.get("error")) if not candidate.get("blockers") else None,
    })


def _task_strategies(state: dict, task_id: str) -> list[dict]:
    """Return the current strategies that target the task."""
    return [row for row in state.get("strategies", {}).values()
            if row.get("target") == task_id and strategy_is_current(state, row)]


def _strategy_keys(strategy: dict) -> set[str]:
    """Return the family, claim and description keys of a strategy."""
    return {f"{field}:{strategy[field]}" for field in
            ("family_key", "central_claim_key", "description_key") if strategy.get(field)}


def _attempted(strategy: dict, author: str) -> bool:
    """Return True when the author takes part in or attempted the strategy."""
    return participates(strategy, author) or author_key(author) in strategy.get("attempted_by", [])


def _yield_record(state: dict, author: str, task_id: str) -> dict:
    """Return the yield record of the author for the task."""
    return state.get("task_yields", {}).get(author_key(author), {}).get(task_id, {})


def has_yielded(state: dict, author: str, task_id: str) -> bool:
    """Return True when the author yielded the task."""
    return bool(_yield_record(state, author, task_id))


def snapshot_attempt(hooks, state: dict, author: str, task_id: str) -> dict:
    """Return the launch identity of an attempt by the author on a task."""
    task = state.get("formal_tasks", {}).get(task_id)
    if not task:
        raise ValueError(f"unknown formal task '{task_id}'")
    strategies = hooks._task_strategies(state, task_id)
    previous = _yield_record(state, author, task_id)
    source = hooks.formal_source(state)
    return {
        "task_id": task_id, "author_key": author_key(author),
        "task_revision": task.get("revision"),
        "source_id": source.get("candidate_id"), "source_sha256": source.get("sha256"),
        "progress_key": hooks._attempt_progress(state, author, task_id),
        "seen_strategy_keys": sorted({key for row in strategies for key in _strategy_keys(row)}),
        "attempted_strategy_keys": sorted(set(previous.get("attempted_strategy_keys", []))
            | {key for row in strategies if _attempted(row, author) for key in _strategy_keys(row)}),
        "prior_yield_id": previous.get("yield_id"),
    }


def task_available_to(hooks, state: dict, author: str, task_id: str) -> bool:
    """Return True when a ready task is a fresh attempt for the author."""
    if not hooks.task_ready(state, task_id):
        return False
    record = _yield_record(state, author, task_id)
    if not record or record.get("progress_key") != hooks._attempt_progress(state, author, task_id):
        return True
    seen = set(record.get("seen_strategy_keys", []))
    attempted = set(record.get("attempted_strategy_keys", []))
    for strategy in hooks._task_strategies(state, task_id):
        if strategy.get("status") not in {"registered", "claimed"}:
            continue
        keys = _strategy_keys(strategy)
        if keys and not keys & seen:
            return True
        if participates(strategy, author) and keys and not keys & attempted:
            return True
    return False


def _record_yield(hooks, state: dict, author: str, task_id: str, reason: str,
                  waiting_for: list[str], snapshot: dict) -> dict:
    """Record a yield for the author on a task."""
    strategies = hooks._task_strategies(state, task_id)
    own = [row for row in strategies if participates(row, author)
           and row.get("status") in hooks._ACTIVE_STRATEGIES]
    # An approach the worker just created/tried is not a new opportunity merely
    # because it was absent at launch. Other workers' newly proposed routes are.
    own_keys = {key for row in strategies
                if _attempted(row, author) or author_key(row.get("creator")) == author_key(author)
                for key in _strategy_keys(row)}
    record = {**{key: value for key, value in snapshot.items() if key != "candidate_ids"},
              "yield_id": _id("yield"), "reason": reason,
              "waiting_for": waiting_for, "timestamp": time.time(),
              "rejection_candidate_id": hooks._rejection_identity(state, author, task_id),
              "seen_strategy_keys": sorted(set(snapshot.get("seen_strategy_keys", [])) | own_keys),
              "attempted_strategy_keys": sorted(set(snapshot.get("attempted_strategy_keys", []))
                  | {key for row in strategies if _attempted(row, author) for key in _strategy_keys(row)})}
    for strategy in own:
        assistants = [name for name in strategy.get("assistants", [])
                      if author_key(name) and author_key(name) != author_key(author)]
        if author_key(strategy.get("owner")) == author_key(author):
            # An owner's blocked attempt must not invalidate peers still working
            # on this strategy, including their ability to submit its candidate.
            successor = assistants.pop(0) if assistants else None
            strategy.update(owner=successor, status="claimed" if successor else "registered",
                            updated_at=time.time())
            strategy.pop("paused_from", None)
        strategy["assistants"] = assistants
    state.setdefault("task_yields", {}).setdefault(author_key(author), {})[task_id] = record
    _event(state, "task_yielded", author=author, task_id=task_id,
           reason=reason, waiting_for=waiting_for, yield_id=record["yield_id"])
    return {"status": "yielded", "yield": deepcopy(record)}


def yield_task(hooks, forum_dir: Path, author: str, task_id: str, reason: str,
               waiting_for: list[str] | None = None) -> dict:
    """Yield the attempt of the author on a task without blocking other workers."""
    author, reason = _text(author, "author", 100), _text(reason, "reason", 2000)
    if waiting_for is not None and (not isinstance(waiting_for, list)
            or any(not isinstance(key, str) or not key.strip() for key in waiting_for)
            or len(waiting_for) != len(set(waiting_for))):
        raise ValueError("waiting_for requires distinct task IDs")
    waiting_for = list(waiting_for or [])
    with hooks.transaction(forum_dir) as state:
        task = state["formal_tasks"].get(task_id)
        if state["phase"] != "formalizing" or not task:
            raise ValueError("yield_task requires a current formalizing task")
        if (set(waiting_for) - state["formal_tasks"].keys()
                or set(waiting_for) - _task_dependencies(state, task_id)):
            raise ValueError("waiting_for must name task prerequisites; refine the dependency edges first")
        if any(row.get("task_id") == task_id and row.get("status") in {"submitted", "merging"}
               and hooks.candidate_is_current(state, row) for row in state["formal_candidates"].values()):
            return {"status": "candidate_pending", "task_id": task_id}
        if task.get("status") != "pending":
            return {"status": "stale", "task_id": task_id}
        if waiting_for and all(state["formal_tasks"].get(key, {}).get("status") == "complete"
                               for key in waiting_for):
            return {"status": "ready", "task_id": task_id,
                    "next_action": "The requested helpers are already complete; refresh the task and continue."}
        return hooks._record_yield(state, author, task_id, reason, waiting_for,
                             hooks.snapshot_attempt(state, author, task_id))


def record_worker_yield(hooks, forum_dir: Path, author: str, task_id: str, reason: str,
                        *, snapshot: dict) -> dict:
    """Record a fallback yield when a worker exits normally."""
    author, reason = _text(author, "author", 100), _text(reason, "reason", 2000)
    with hooks.transaction(forum_dir) as state:
        task = state["formal_tasks"].get(task_id, {})
        source = hooks.formal_source(state)
        if any(row.get("task_id") == task_id and row.get("status") in {"submitted", "merging"}
               and hooks.candidate_is_current(state, row) for row in state["formal_candidates"].values()):
            return {"status": "candidate_pending", "task_id": task_id}
        if (state["phase"] != "formalizing" or task.get("status") != "pending"
                or snapshot.get("author_key") != author_key(author)
                or snapshot.get("task_id") != task_id
                or snapshot.get("task_revision") != task.get("revision")
                or snapshot.get("source_id") != source.get("candidate_id")
                or snapshot.get("source_sha256") != source.get("sha256")
                or snapshot.get("prior_yield_id") != _yield_record(state, author, task_id).get("yield_id")):
            return {"status": "stale", "task_id": task_id}
        return hooks._record_yield(state, author, task_id, reason, [], snapshot)


def assignment_view(state: dict, task_id: str) -> dict:
    """Return the owners, assistants and strategy IDs of the current claims on a task."""
    strategies = [row for row in state.get("strategies", {}).values()
                  if row.get("target") == task_id and row.get("status") in {"claimed", "paused"}
                  and strategy_is_current(state, row) and row.get("owner")]
    return {"status": "assigned" if strategies else "unassigned",
            "owners": sorted({row["owner"] for row in strategies}),
            "assistants": sorted({name for row in strategies for name in row.get("assistants", [])}),
            "strategy_ids": [row["strategy_id"] for row in strategies]}


def _representation_submission_context(hooks, state: dict, task_id: str) -> dict:
    """Return the accepted main, source, task revision, representation, outputs and contract hash
    for a task.
    """
    task = state.get("formal_tasks", {}).get(task_id, {})
    formal = state.get("formalization", {})
    source = hooks.formal_source(state)
    return {
        "main_sha": formal.get("main_sha"),
        "source": [source.get("candidate_id"), source.get("sha256")],
        "task_revision": task.get("revision"),
        "representation": deepcopy(task.get("representation")),
        "outputs": deepcopy(task.get("outputs", [])),
        "contract_sha256": (formal.get("contract") or {}).get("sha256"),
    }


def submit_formal_candidate(
    hooks, file_api, pipeline, forum_dir: Path,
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

    """Validate and record a new formal candidate for a task."""
    cleanup = file_api.normalize_cleanup(obsolete_files)
    paths = file_api.normalize_paths(changed_paths or [])
    deletions = file_api.normalize_paths(deleted_paths or [])
    if stage not in {"representation", "complete"}:
        raise ValueError("candidate stage must be representation or complete")
    normalized_outputs = hooks.normalize_outputs(outputs) if outputs is not None else None
    commit_sha = commit_sha.casefold()
    if not hooks._FULL_SHA_RE.fullmatch(commit_sha):
        raise ValueError("commit_sha must be a full 40-character commit")
    if not hooks._FULL_SHA_RE.fullmatch(base_main_sha.casefold()):
        raise ValueError("base_main_sha must be a full 40-character commit")
    if not hooks._ARTIFACT_SHA_RE.fullmatch(diff_sha256):
        raise ValueError("diff_sha256 must be a full SHA-256")
    with hooks.transaction(forum_dir) as state:
        if state["phase"] != "formalizing":
            raise ValueError("formal candidates can only be submitted during formalizing")
        task = state["formal_tasks"].get(task_id)
        if not task or task.get("status") == "complete":
            raise ValueError("formal task is unknown or already complete")
        bindings = normalized_outputs if normalized_outputs is not None else deepcopy(task.get("outputs", []))
        contract = state["formalization"].get("contract") or {}
        if (contract.get("version") == 3 and not bindings
                and (pipeline != "bump" or hooks._requires_outputs(task))):
            raise ValueError("a first candidate requires its declaration/file outputs")
        strategy = state["strategies"].get(strategy_id)
        if (
            not strategy
            or strategy.get("phase") != "formalizing"
            or strategy.get("target") != task_id
            or not hooks.strategy_is_current(state, strategy)
        ):
            raise ValueError("candidate strategy does not target this formal task/revision")
        if strategy.get("status") not in {"claimed", "paused"}:
            raise ValueError("candidate strategy is no longer active")
        if not participates(strategy, author):
            raise ValueError("candidate author does not own or assist the strategy")
        for existing in state["formal_candidates"].values():
            if (
                existing.get("task_id") == task_id
                and hooks.candidate_is_current(state, existing)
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
        if submission_context is not None and submission_context != hooks._manifest_repair_context(state, task_id):
            return {"status": "retry", "task_id": task_id,
                    "next_action": "Accepted state changed after preflight; refresh and retry the preserved source."}
        if supersedes and supersedes not in state["formal_candidates"]:
            raise ValueError(f"unknown superseded candidate '{supersedes}'")
        if contract.get("version") == 3:
            blockers = hooks.submission_blockers(state, task_id, stage, outputs=bindings)
            if blockers:
                repair = hooks._record_manifest_repair(state, task_id, blockers, origin="preflight")
                return {"status": "blocked", "task_id": task_id, "commit_sha": commit_sha,
                        "blockers": blockers, "repair": repair, "error": "; ".join(row["message"] for row in blockers),
                        "next_action": "Correct the listed evidence or explicitly refine changed representations; preserve "
                                       "the existing proof. No candidate, build, or review interrupt was queued."}
        files = {"task_id": task_id, "outputs": bindings, "changed_paths": paths, "deleted_paths": deletions,
                 "obsolete_files": cleanup}
        blockers = file_api.validate_candidate_files(state, files)
        if blockers:
            return {"status": "blocked", "task_id": task_id, "commit_sha": commit_sha,
                    "blockers": blockers, "error": "; ".join(row["message"] for row in blockers)}
        if inventory_observation is not None:
            if inventory_observation.get("state_context") != failure_state_context(state):
                return {"status": "retry", "task_id": task_id,
                        "next_action": "Accepted state changed during submission; refresh and retry."}
            blockers = file_api.inventory_blockers(bindings, inventory_observation["project_declarations"])
            if blockers:
                for blocker in blockers:
                    blocker["task_ids"] = [task_id]
                return {"status": "blocked", "task_id": task_id, "commit_sha": commit_sha,
                        "blockers": blockers, "error": "; ".join(row["message"] for row in blockers)}
        proposal = {"task_id": task_id, "task_revision": task["revision"],
                    "solution_sha256": hooks.formal_source(state).get("sha256"),
                    "base_main_sha": base_main_sha.casefold(), "diff_sha256": diff_sha256,
                    "stage": stage, "outputs": bindings, "obsolete_files": cleanup}
        if failure_observation is not None:
            if any(failure_observation.get(key) != value for key, value in failure_state_context(state).items()):
                return {"status": "retry", "task_id": task_id,
                        "next_action": "Accepted state changed during submission; refresh the brief and retry."}
            existing = hooks.matching_failed_candidate(state, proposal, failure_observation)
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
            if representation_observation != hooks._representation_submission_context(state, task_id):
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
                    and hooks.candidate_is_current(state, adopted)):
                return {
                    "status": "already_adopted", "task_id": task_id,
                    "candidate_id": adopted["candidate_id"],
                    "next_action": (
                        'This representation is adopted but its targeted review is not aligned yet. '
                        f'Refresh {pipeline}_task; do not resubmit unchanged statements or begin '
                        'dependent work.'
                        if not hooks.interface_available(state, task) else
                        "This representation is already adopted. Continue the proof and submit "
                        "stage='complete', or yield_task if blocked. Do not resubmit unchanged "
                        "statements; explicitly refine the node if its representation is incorrect."
                    ),
                }
        for existing in state["formal_candidates"].values():
            if (
                existing.get("status") == "failed"
                and existing.get("failure_kind") == "merge_conflict"
                and hooks.candidate_is_current(state, existing)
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
        file_api.record_candidate_reservations(state, candidate)
        task["status"] = "candidate_pending"
        for item in state["strategies"].values():
            if item.get("phase") == "formalizing" and item.get("target") == task_id and item.get("status") in hooks._ACTIVE_STRATEGIES:
                item["paused_from"] = item["status"]
                item["status"] = "paused"
        _event(state, "formal_candidate_submitted", candidate_id=candidate_id,
               task_id=task_id, author=author)
    return {"status": "submitted", "candidate": candidate}


def begin_formal_merge(hooks, forum_dir: Path, candidate_id: str) -> dict:
    """Mark a submitted current candidate as merging."""
    with hooks.transaction(forum_dir) as state:
        candidate = state["formal_candidates"].get(candidate_id)
        if not candidate:
            raise ValueError(f"unknown formal candidate '{candidate_id}'")
        if (state["phase"] != "formalizing"
                or not hooks.candidate_is_current(state, candidate)):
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
    hooks, forum_dir: Path,
    candidate_id: str,
    *,
    project: bool = False,
    bump: bool = False,
    formal_obstacles_only: bool = False,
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
    """Record the merge result and check the evidence for a successful merge."""
    with hooks.transaction(forum_dir) as state:
        if bump:
            hooks._require_merge_identities(state)
        candidate = state["formal_candidates"].get(candidate_id)
        if (state["phase"] != "formalizing" or not candidate
                or not hooks.candidate_is_current(state, candidate)):
            return {"candidate": candidate, "stale": True}
        if not candidate or candidate.get("status") != "merging":
            raise ValueError("formal candidate is not being merged")
        task = state["formal_tasks"][candidate["task_id"]]
        candidate["build"] = build or {}
        candidate["verification"] = verification or {}
        candidate["updated_at"] = time.time()
        if success:
            if not hooks._FULL_SHA_RE.fullmatch(main_sha.casefold()):
                raise ValueError("successful merge requires a full main commit")
            current_contract = state["formalization"].get("contract") or {}
            proposed = proposed_contract or (verification or {}).get("proposed_contract")
            contract = proposed or current_contract
            if (not verification or verification.get("status") != "passed"
                    or verification.get("contract_sha256") != contract.get("sha256") or not contract):
                raise ValueError("successful merge requires verification against the current formal contract")
            policy_hash = hooks._policy_hash_import()
            if verification.get("policy_sha256") != policy_hash():
                raise ValueError("successful merge requires verification under the current policy")
            incremental = current_contract.get("version") == 3
            provisional = bump and hooks._provisional_merge(current_contract, verification, candidate)
            if incremental:
                if project:
                    adopted_output_records = hooks._adopted_output_records_import()
                    if adopted_output_records(contract) != adopted_output_records(
                            current_contract, task_id=task["task_id"], outputs=candidate["outputs"]):
                        raise ValueError("candidate contract changed controller-adopted output provenance")
                if (contract.get("sha256") != hooks._contract_digest(contract)
                        or contract.get("solution_candidate") != current_contract["solution_candidate"]
                        or contract.get("solution_sha256") != current_contract["solution_sha256"]
                        or contract.get("spec_sha256") != current_contract["spec_sha256"]
                        or contract.get("requirements") != current_contract["requirements"]
                        or contract.get("environment") != current_contract["environment"]
                        or (project and contract.get("project_baseline") != current_contract.get("project_baseline"))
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
                bindings = hooks.normalize_outputs(contract.get("bindings", {}).get(task["task_id"], []))
                if ((not bindings and (not bump or task.get("migration", {}).get("kind") != "command"))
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
            queue_representation_review = hooks._queue_representation_review_import()
            queue_representation_review(state, task["task_id"])
            hooks._invalidate_review(state)
            for obstacle in state["obstacles"].values():
                if (task["status"] == "complete"
                        and (not formal_obstacles_only or obstacle.get("phase") == "formalizing")
                        and obstacle.get("status") == "open" and obstacle.get("target") == task["task_id"]):
                    obstacle["status"] = "resolved"
                    obstacle["resolved_by"] = candidate_id
            for strategy in state["strategies"].values():
                if strategy.get("phase") == "formalizing" and strategy.get("target") == task["task_id"] and strategy.get("status") in hooks._ACTIVE_STRATEGIES:
                    if task["status"] != "complete":
                        strategy["status"] = strategy.pop("paused_from", "registered")
                    else:
                        strategy["status"] = "succeeded" if strategy["strategy_id"] == candidate["strategy_id"] else "cancelled"
                        strategy.pop("paused_from", None)
            hooks._event(state, "formal_candidate_merged", candidate_id=candidate_id,
                   task_id=task["task_id"], main_sha=main_sha.casefold(), stage=candidate.get("stage", "complete"))
        else:
            if failure_kind == "merge_conflict" or failure_main_sha:
                if not hooks._FULL_SHA_RE.fullmatch(failure_main_sha.casefold()):
                    raise ValueError("merge failure context requires a full main commit")
            candidate["status"] = "failed"
            candidate["error"] = hooks._text(error, "error", 4000, required=False)
            candidate["blockers"] = deepcopy(blockers if blockers is not None else (verification or {}).get("blockers", []))
            if candidate["blockers"]:
                candidate["failure_context"] = hooks.failure_state_context(state)
            if (failure_context and failure_context.get("cacheable") is True
                    and candidate["blockers"] and all(row.get("deterministic") is True for row in candidate["blockers"])):
                failure_key = hooks.candidate_failure_key(candidate, failure_context)
                if failure_key:
                    candidate["failure_context"] = {
                        **{key: failure_context[key] for key in hooks._FAILURE_OBSERVATION_FIELDS},
                        "cacheable": True, "input_sha256": failure_key,
                    }
            if failure_kind:
                candidate["failure_kind"] = hooks._text(failure_kind, "failure_kind", 100)
            if failure_main_sha:
                candidate["failure_main_sha"] = failure_main_sha.casefold()
            task["status"] = "pending"
            hooks._record_manifest_repair(state, task["task_id"], candidate["blockers"],
                                    origin="candidate_check", evidence={"candidate_id": candidate_id})
            for strategy in state["strategies"].values():
                if strategy.get("phase") == "formalizing" and strategy.get("target") == task["task_id"] and strategy.get("status") == "paused":
                    strategy["status"] = strategy.pop("paused_from", "registered")
            hooks._event(state, "formal_candidate_failed", candidate_id=candidate_id,
                   task_id=task["task_id"], error=error[:1000])
    return {"candidate": candidate, "task": task}


def defer_formal_merge(hooks, forum_dir: Path, candidate_id: str, reason: str = "") -> dict:
    """Set a merging candidate back to submitted with a reason."""
    with hooks.transaction(forum_dir) as state:
        candidate = state["formal_candidates"].get(candidate_id)
        if not candidate or not hooks.candidate_is_current(state, candidate):
            return {"candidate": candidate, "stale": True}
        if candidate.get("status") == "merging":
            candidate["status"] = "submitted"
            candidate["deferred_reason"] = _text(reason, "reason", required=False)
            _event(state, "formal_candidate_deferred", candidate_id=candidate_id, reason=reason)
    return {"candidate": deepcopy(candidate)}


def all_formal_tasks_complete(state: dict) -> bool:
    """Return True when tasks exist and all tasks are complete."""
    tasks = state.get("formal_tasks", {})
    return bool(tasks) and all(task.get("status") == "complete" for task in tasks.values())


def record_round_end(hooks, forum_dir: Path, *, blocked_launches: dict,
                     activity: dict | None = None) -> dict:
    """Record a summary of the ended formalization round."""
    with hooks.transaction(forum_dir) as state:
        if state["phase"] != "formalizing":
            raise ValueError("a formalization round can only end during formalizing")
        tasks = state["formal_tasks"]
        summary = {
            "round_id": _id("round"), "timestamp": time.time(),
            "main_sha": state["formalization"].get("main_sha"),
            "formalization_revision": state["formalization"].get("revision"),
            "complete_tasks": sum(task.get("status") == "complete" for task in tasks.values()),
            "total_tasks": len(tasks),
            "blocked_launches": {str(name)[:100]: str(reason)[:1000]
                                 for name, reason in list(blocked_launches.items())[:64]},
        }
        if activity is not None:
            counters = {key: max(0, int(activity.get(key, 0))) for key in (
                "worker_launches", "integrations", "review_launches", "source_repairs")}
            summary["activity"] = counters
            summary["outcome"] = ("complete" if hooks.all_formal_tasks_complete(state) else
                                  "attempted" if any(counters.values()) else "blocked")
            # Diagnostics describe why a drained round could not dispatch; they
            # do not make a rejected interface available or create proof evidence.
            current_representation_review = hooks._current_representation_review_import()
            repairs = hooks.current_manifest_repairs(state)
            summary["pending_tasks"] = [{
                "task_id": task_id,
                "representation_status": (current_representation_review(state, task_id) or {}).get("status"),
                "unavailable_dependencies": sorted(dep for dep in (
                    set(task.get("statement_dependencies", []))
                    | set(task.get("proof_dependencies", []))
                    | set(task.get("dependencies", []))) if not hooks.interface_available(state, dep)),
                "repairs": [{"repair_id": row["repair_id"], "status": row["status"]}
                            for row in repairs if row["task_id"] == task_id],
            } for task_id, task in tasks.items() if task.get("status") == "pending"]
        state["formalization"]["last_round"] = summary
        _event(state, "formalization_round_ended", **summary)
    return hooks.load_state(forum_dir)


def _invalidate_review(state: dict) -> None:
    """Clear the review snapshot and the pending verdict."""
    formal = state["formalization"]
    formal["review_snapshot"] = None
    formal["pending_verdict_id"] = None
    if formal.get("status") == "approval_pending":
        formal["status"] = "review"


def _report_digest(report: dict | list) -> str:
    """Return the SHA-256 of the report as compact sorted JSON."""
    return hashlib.sha256(json.dumps(report, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _validate_snapshot_binding(hooks, policy_hash, representation_snapshot, state: dict, report: dict, *, require_passed: bool) -> None:
    """Check that a review report matches the current formalization exactly."""
    return _validate_snapshot(
        hooks, policy_hash, representation_snapshot, state, report, require_passed=require_passed,
    )


def _validate_snapshot(
    hooks, policy_hash, representation_snapshot, state: dict, report: dict, *,
    require_passed: bool, project: bool = False, bump: bool = False,
) -> None:
    """Check the review against the current source, contract and accepted declarations."""
    formal = state["formalization"]
    contract = formal.get("contract")
    if bump:
        is_migration, validate_native_snapshot = hooks._migration_snapshot_import()
        migration = is_migration(contract or {})
    else:
        migration = False
    if not isinstance(contract, dict) or not formal.get("requirements"):
        raise ValueError("formalization is missing its immutable contract or requirements; re-chunk it")
    if project and (require_passed or state.get("project_baseline") is not None):
        _baseline_matches = hooks._baseline_matches_import()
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
        if hooks._validate_requirements(contract["requirements"], state["formal_tasks"], hooks.source_refs(state)) != formal["requirements"]:
            raise ValueError("requirements ledger differs from the frozen formalization contract")
    if not isinstance(report, dict) or not isinstance(report.get("snapshot_id"), str) or not report["snapshot_id"].strip():
        raise ValueError("review requires a controller-verified snapshot_id")
    if type(report.get("passed")) is not bool:
        raise ValueError("review snapshot requires a boolean passed result")
    if require_passed and report["passed"] is not True:
        raise ValueError("review snapshot did not pass the deterministic checks")
    for field, pattern in (("main_sha", hooks._FULL_SHA_RE), ("source_sha256", hooks._ARTIFACT_SHA_RE),
                           ("solution_sha256", hooks._ARTIFACT_SHA_RE), ("contract_sha256", hooks._ARTIFACT_SHA_RE)):
        if not isinstance(report.get(field), str) or not pattern.fullmatch(report[field]):
            raise ValueError(f"review snapshot requires a full {field}")
    expected = {"main_sha": formal.get("main_sha"),
                "policy_sha256": policy_hash(),
                "solution_candidate": formal.get("solution_candidate"),
                "solution_sha256": formal.get("solution_sha256"),
                "formalization_revision": formal.get("revision"),
                "contract_sha256": contract.get("sha256"),
                "spec_sha256": hooks.digest(formal.get("spec")),
                "repairs_sha256": hooks.repair_digest(state)}
    if any(report.get(key) != value for key, value in expected.items()):
        raise ValueError("review snapshot is stale for the current formalization")
    if report.get("representation_reviews", {}) != representation_snapshot(state):
        raise ValueError("review snapshot has stale representation evidence")
    if (formal.get("spec") != contract.get("spec")
            or contract.get("spec_sha256") != hooks.digest(formal.get("spec"))):
        raise ValueError("source specification differs from its frozen contract")
    for field in ("external_declarations", "prerequisite_declarations"):
        expected_evidence = {name: {key: row.get(key) for key in ("fingerprint", "module", "signature", "axioms")}
                             for name, row in contract.get(field, {}).items()}
        if report.get(field, {}) != expected_evidence:
            raise ValueError(f"{field} prerequisite evidence differs from the frozen contract")
    if require_passed and (pending_replan(state) or open_source_issues(state)):
        raise ValueError("review cannot approve pending replanning or unresolved source issues")
    if require_passed and not migration and any(not hooks.interface_available(state, task) for task in state["formal_tasks"].values()):
        raise ValueError("review cannot approve unreviewed or rejected representations")
    solution_id = formal.get("solution_candidate")
    source = hooks.formal_source(state)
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
    if require_passed and not hooks.all_formal_tasks_complete(state):
        raise ValueError("review requires all formal tasks to be complete")
    if migration:
        # A provisional repair still needs an independent check of all original declarations.
        if require_passed:
            validate_native_snapshot(state, report)
        return
    for task_id, candidate_id in accepted.items():
        if candidate_id is None and not require_passed:
            continue
        candidate = state["formal_candidates"].get(candidate_id, {})
        if (candidate.get("status") != "merged" or candidate.get("task_id") != task_id
                or not hooks.candidate_is_current(state, candidate)):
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


def source_record_review_snapshot(hooks, forum_dir: Path, report: dict) -> dict:
    """Record a controller review snapshot."""
    return _record_review_snapshot(hooks, forum_dir, report, project=False)


def project_record_review_snapshot(hooks, forum_dir: Path, report: dict) -> dict:
    """Record a controller review snapshot for an existing project."""
    return _record_review_snapshot(hooks, forum_dir, report, project=True)


def _record_review_snapshot(hooks, forum_dir: Path, report: dict, *, project: bool) -> dict:
    """Check the contract and save the review in the same transaction."""
    report = deepcopy(report)
    proposed = report.pop("proposed_contract", None)
    base_contract_sha256 = report.pop("base_contract_sha256", None)
    with hooks.transaction(forum_dir) as state:
        if state["phase"] not in {"formalizing", "critic"}:
            raise ValueError("review snapshots can only be recorded for an active formalization")
        current = state["formalization"].get("contract") or {}
        recorded_extension = (proposed is not None and current == proposed
                              and state["review_snapshots"].get(report.get("snapshot_id")) == report)
        if proposed is not None and not recorded_extension:
            if (report.get("passed") is not True or current.get("version") != 3
                    or not isinstance(proposed, dict) or proposed.get("version") != 3
                    or base_contract_sha256 != current.get("sha256")
                    or proposed.get("sha256") != hooks._contract_digest(proposed)
                    or report.get("contract_sha256") != proposed.get("sha256")):
                raise ValueError("final contract evidence has a stale or invalid controller binding")
            fields = ("solution_candidate", "solution_sha256", "environment", "requirements",
                      "spec", "spec_sha256", "bindings", "obligation_ids")
            if project:
                fields += ("project_baseline",)
            for field in fields:
                if proposed.get(field) != current.get(field):
                    raise ValueError("final evidence cannot change source, environment or adopted bindings")
            if project:
                adopted_output_records = hooks._adopted_output_records_import()
                if adopted_output_records(proposed) != adopted_output_records(current):
                    raise ValueError("final evidence cannot change controller-adopted output provenance")
            if (set(proposed.get("targets", {})) != set(current.get("targets", {}))
                    or any(proposed["targets"][name].get("fingerprint") != row.get("fingerprint")
                           for name, row in current.get("targets", {}).items())):
                raise ValueError("final evidence cannot change protected target meanings")
            # Only the controller can call this function. Remaining snapshot
            # checks bind its exact source/main and receipts inside this same CAS.
            state["formalization"]["contract"] = deepcopy(proposed)
        hooks._validate_snapshot_binding(state, report, require_passed=report.get("passed") is True)
        existing = state["review_snapshots"].get(report["snapshot_id"])
        if existing is not None and existing != report:
            raise ValueError("snapshot_id already identifies a different immutable report")
        previous = state["formalization"].get("review_snapshot")
        if previous != report:
            _invalidate_review(state)
            if state["formalization"].get("status") == "approval_pending":
                state["formalization"]["status"] = "review"
        state["review_snapshots"][report["snapshot_id"]] = report
        state["formalization"]["review_snapshot"] = report
        _event(state, "review_snapshot_recorded", snapshot_id=report["snapshot_id"], passed=report["passed"])
    return hooks.load_state(forum_dir)


def reopen_after_machine_failure(hooks, forum_dir: Path, report: dict) -> dict:
    """Record a failed machine review and reopen all tasks."""
    report = deepcopy(report)
    with hooks.transaction(forum_dir) as state:
        if state["phase"] not in {"formalizing", "critic"}:
            raise ValueError("machine failure can only reopen an active formalization")
        hooks._validate_snapshot_binding(state, report, require_passed=False)
        if report.get("passed") is not False:
            raise ValueError("machine failure reopening requires a failed report")
        existing = state["review_snapshots"].get(report["snapshot_id"])
        if existing is not None and existing != report:
            raise ValueError("snapshot_id already identifies a different immutable report")
        state["review_snapshots"][report["snapshot_id"]] = report
        for task in state["formal_tasks"].values():
            candidate_id = task.get("accepted_candidate")
            if candidate_id in state["formal_candidates"]:
                state["formal_candidates"][candidate_id]["status"] = "superseded"
            task["status"] = "pending"
            task["accepted_candidate"] = None
            task["verification"] = {"status": "stale", "candidate_id": candidate_id}
            task["faithfulness"] = {"status": "stale", "verdict_id": None}
        for strategy in state["strategies"].values():
            if strategy.get("phase") == "formalizing" and strategy.get("status") in hooks._ACTIVE_STRATEGIES:
                strategy["status"] = "cancelled"
        _invalidate_review(state)
        state["formalization"]["status"] = "active"
        state["formalization"]["machine_review_failure"] = report["snapshot_id"]
        state["phase"] = "formalizing"
        obstacle_id = _id("obstacle")
        state["obstacles"][obstacle_id] = {
            "obstacle_id": obstacle_id, "phase": "formalizing", "target": "", "author": "Unity",
            "goal_state": "Deterministic final review failed: " + json.dumps(report.get("issues", [])),
            "tried": "controller preflight", "hypothesis": "Repair against the frozen contract, or request_rechunk for an encoding correction.",
            "status": "open", "created_at": time.time(), "snapshot_id": report["snapshot_id"],
        }
        _event(state, "machine_review_failed", snapshot_id=report["snapshot_id"],
               issues=report.get("issues", []), reopened_tasks=list(state["formal_tasks"]))
    return hooks.load_state(forum_dir)


def _current_snapshot(hooks, state: dict, snapshot_id: str, *, require_passed: bool = True) -> dict:
    """Return the current review snapshot when the ID and the stored report match."""
    report = state["formalization"].get("review_snapshot")
    if not isinstance(report, dict) or report.get("snapshot_id") != snapshot_id:
        raise ValueError("semantic review refers to a stale or unknown snapshot")
    if state.get("review_snapshots", {}).get(snapshot_id) != report:
        raise ValueError("review snapshot differs from its immutable controller report")
    hooks._validate_snapshot_binding(state, report, require_passed=require_passed)
    return report


def begin_critic(hooks, forum_dir: Path, *, diagnostic: bool = False) -> dict:
    """Enter the critic phase with the current snapshot."""
    with hooks.transaction(forum_dir) as state:
        if state["phase"] not in {"formalizing", "critic"}:
            raise ValueError("critic can only start for an active formalization")
        if not diagnostic and not hooks.all_formal_tasks_complete(state):
            raise ValueError("critic cannot start before all formal tasks are complete")
        report = state["formalization"].get("review_snapshot") or {}
        hooks._current_snapshot(state, report.get("snapshot_id", ""), require_passed=not diagnostic)
        if state["formalization"].get("status") == "approval_pending":
            raise ValueError("critic approval is awaiting controller finalization")
        state["formalization"]["status"] = "review"
        state["phase"] = "critic"
        _event(state, "critic_started", main_sha=state["formalization"].get("main_sha", ""),
               diagnostic=diagnostic)
    return hooks.load_state(forum_dir)


def _validate_new_repair_steps(review: dict) -> None:
    """Require one to eight short repair steps for failed requirements."""
    for entry in review["requirements"]:
        steps = entry["repair_steps"]
        if entry["status"] == "fail":
            if not 1 <= len(steps) <= 8 or any(not step.strip() or len(step) > 1000 for step in steps):
                raise ValueError("failed requirement reviews require 1-8 nonblank repair_steps, each at most 1000 characters")
            entry["repair_steps"] = [step.strip() for step in steps]
        elif steps:
            raise ValueError("only failed requirement reviews may supply repair_steps")


def submit_critic_verdict(
    hooks,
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
    """Check the verdict and update the tasks that the critic identified."""
    helpers = _helpers(hooks, "bump", "solve")
    solving = hooks.PIPELINE == "solve"
    bump = hooks.PIPELINE == "bump"
    verdict = verdict.strip().casefold()
    if solving:
        if verdict not in {"approved", "lean_reopen", "reopen_solving"}:
            raise ValueError("verdict must be approved, lean_reopen, or reopen_solving")
    elif verdict not in {"approved", "lean_reopen"}:
        raise ValueError("verdict must be approved or lean_reopen")
    review = hooks.SemanticReview.model_validate(review).model_dump()
    if not solving:
        helpers._validate_new_repair_steps(review)
    if representation_repairs is not None and not isinstance(representation_repairs, list):
        raise ValueError("representation_repairs must be a list")
    repairs = [hooks.RepresentationRepairRequest.model_validate(row).model_dump()
               for row in representation_repairs or []]
    for repair in repairs:
        repair["task_id"] = helpers._text(repair["task_id"], "repair task_id")
        repair["reason"] = helpers._text(repair["reason"], "representation repair reason")
    repairs.sort(key=lambda row: row["task_id"])
    with hooks.transaction(forum_dir) as state:
        if state["phase"] != "critic" or state["formalization"].get("status") != "review":
            raise ValueError("critic verdicts are only accepted during critic")
        report = hooks._current_snapshot(state, review["snapshot_id"], require_passed=verdict == "approved")
        hooks._validate_semantic_review(state, review, approved=verdict == "approved", author=author)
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
            if bump:
                original, commands, unknown = hooks._reopen_sources(state, task_ids)
            else:
                unknown = [item for item in task_ids if item not in state["formal_tasks"]]
            if unknown:
                raise ValueError("unknown reopen tasks: " + ", ".join(unknown))
        item = {
            "verdict_id": helpers._id("verdict"),
            "author": helpers._text(author, "author", 100),
            "verdict": verdict,
            "summary": helpers._text(summary, "summary"),
            "reopen_tasks": task_ids,
            "evidence": helpers._text(evidence, "evidence", 4000, required=False),
            "review": review,
            "snapshot_id": report["snapshot_id"],
            "snapshot_sha256": helpers._report_digest(report),
            "requirements_sha256": helpers._report_digest(state["formalization"]["requirements"]),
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
            if bump:
                task_ids, repairs = hooks._reopen_migration(state, task_ids, item, repairs, original, commands)
            for entry in review["repair_reviews"]:
                if entry["status"] != "fail":
                    continue
                repair = state["source_repairs"][entry["repair_id"]]
                issue = state["source_issues"][repair["issue_id"]]
                issue.update(status="open", owner=None, review_feedback=entry["rationale"])
                issue["rejected_repair_ids"] = sorted(set(issue.get("rejected_repair_ids", [])) | {entry["repair_id"]})
                helpers._event(state, "source_repair_rejected", issue_id=issue["issue_id"],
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
            feedback_sha256 = hooks.digest(feedback)
            for task_id in reopened:
                task = state["formal_tasks"][task_id]
                accepted = task.get("accepted_candidate")
                incremental = state["formalization"]["contract"].get("version") == 3
                if accepted in state["formal_candidates"] and not incremental:
                    state["formal_candidates"][accepted]["status"] = "superseded"
                task["status"] = "pending"
                if bump and task.get("migration"):
                    task["migration"]["critic_reopen"] = True
                if not incremental:
                    task["accepted_candidate"] = None
                task["faithfulness"] = {"status": "changes_requested", "verdict_id": item["verdict_id"],
                                        "feedback_sha256": feedback_sha256}
            for strategy in state["strategies"].values():
                if (strategy.get("phase") == "formalizing" and strategy.get("target") in reopened
                        and strategy.get("status") in hooks._ACTIVE_STRATEGIES):
                    strategy["status"] = "cancelled"
            helpers._invalidate_review(state)
            state["formalization"]["status"] = "active"
            state["phase"] = "formalizing"
            for repair in repairs:
                hooks._record_manifest_repair(state, repair["task_id"], [{
                    "code": "critic_representation_repair", "task_ids": [repair["task_id"]],
                    "prerequisite_id": "", "deterministic": False, "message": repair["reason"],
                    "required_action": "Inspect the cited representation; explicitly refine it if necessary, "
                                       "then submit retained or corrected proof code for normal verification.",
                }], origin="critic", kind=repair["kind"], evidence={
                    "snapshot_id": report["snapshot_id"], "snapshot_sha256": item["snapshot_sha256"],
                    "verdict_id": item["verdict_id"],
                })
        else:
            hooks._reopen_solution_in_tx(state, author, summary)
        helpers._event(state, "critic_verdict", verdict_id=item["verdict_id"], author=author,
               verdict=verdict, reopen_tasks=task_ids)
    return {"verdict": item, "state": hooks.load_state(forum_dir)}


def critic_feedback_for_task(hooks, state: dict, task_id: str) -> dict:
    """Return historical critic feedback for a task as direct or upstream entries."""
    helpers = _helpers(hooks, "bump")
    result = {"direct": [], "upstream": []}
    tasks = state.get("formal_tasks", {})
    formal = state.get("formalization", {})
    source = hooks.formal_source(state)
    if (task_id not in tasks or state.get("phase") == "chunking" or helpers.pending_replan(state)
            or (state.get("replan") or {}).get("status") == "chunking"
            or not source or formal.get("solution_candidate") != source.get("candidate_id")
            or formal.get("solution_sha256") != source.get("sha256")):
        return result
    requirements = {row["id"]: row for row in formal.get("requirements", [])}
    spec = formal.get("spec") or {}
    frozen = formal.get("source_obligations")
    if frozen and helpers._source_obligations(list(requirements.values()), spec) != frozen:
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
                or verdict.get("snapshot_sha256") != helpers._report_digest(snapshot)
                or verdict.get("main_sha") != snapshot.get("main_sha")
                or snapshot.get("solution_candidate") != source["candidate_id"]
                or snapshot.get("solution_sha256") != source["sha256"]
                or snapshot.get("formalization_revision") != formal.get("revision")
                or verdict.get("verdict") not in {"approved", "lean_reopen"}):
            continue
        try:
            review = hooks.SemanticReview.model_validate(verdict.get("review")).model_dump()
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
                new_original_task = False
                if hooks.PIPELINE == "bump":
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
                "mapping_changed": (verdict.get("requirements_sha256") != helpers._report_digest(formal.get("requirements", []))
                                    or snapshot.get("spec_sha256") != hooks.digest(spec)),
                "shared_guidance": len(requirement_tasks) > 1 or len(repair_targets) > 1,
                "lineage_inherited": bool(repair_targets - original_targets),
                "dependency_provider_task_ids": sorted(repair_targets - requirement_tasks),
            })
    for rows in result.values():
        rows.sort(key=lambda row: row["requirement_id"])
    return deepcopy(result)


def _validate_semantic_review(state: dict, review: dict, *, approved: bool, author: str = "") -> None:
    """Check the review against all requirements of the formalization."""
    _check_review(state, review, approved, author, None, author_key)


def _check_review(state, review, approved, author, migration_outputs, key_for):
    """Check each requirement against the declarations for this project."""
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
        original_outputs = (migration_outputs(state, ledger[requirement_id])
                            if migration_outputs is not None else None)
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
        if approved and key_for(state["source_repairs"][key]["author"]) == key_for(author):
            raise ValueError("source repairs require an independent critic, not their proposal author")
        if approved and entry["status"] != "pass":
            raise ValueError("approval requires every adopted source repair to pass independent review")
    if approved and reviewed != adopted:
        raise ValueError("approval requires exact coverage of every adopted source repair")


def complete_critic_review(hooks, forum_dir: Path, snapshot_id: str, verdict_id: str) -> dict:
    """Accept a pending critic approval after the controller check."""
    with hooks.transaction(forum_dir) as state:
        formal = state["formalization"]
        if (state["phase"] != "critic" or formal.get("status") != "approval_pending"
                or formal.get("pending_verdict_id") != verdict_id):
            raise ValueError("critic approval is no longer pending for this verdict")
        report = hooks._current_snapshot(state, snapshot_id)
        verdict = next((item for item in state["critic_verdicts"] if item.get("verdict_id") == verdict_id), None)
        if (not verdict or verdict.get("verdict") != "approved"
                or verdict.get("snapshot_id") != snapshot_id
                or verdict.get("snapshot_sha256") != _report_digest(report)
                or verdict.get("requirements_sha256") != _report_digest(formal["requirements"])):
            raise ValueError("critic approval evidence no longer matches the current snapshot")
        review = hooks.SemanticReview.model_validate(verdict["review"]).model_dump()
        if review["snapshot_id"] != snapshot_id or verdict.get("reopen_tasks"):
            raise ValueError("critic approval does not target this snapshot")
        hooks._validate_semantic_review(state, review, approved=True, author=verdict["author"])
        formal["status"] = "accepted"
        formal["pending_verdict_id"] = None
        formal["accepted_verdict_id"] = verdict_id
        state["phase"] = "complete"
        for task in state["formal_tasks"].values():
            task["faithfulness"] = {"status": "approved", "verdict_id": verdict_id}
        for obstacle in state["obstacles"].values():
            if obstacle.get("status") == "open":
                obstacle["status"] = "resolved"
                obstacle["resolved_by"] = verdict_id
        _event(state, "critic_review_completed", snapshot_id=snapshot_id, verdict_id=verdict_id)
    return hooks.load_state(forum_dir)


def events_after(state: dict, seen: set[str]) -> list[dict]:
    """Return the events whose IDs are not in the given set."""
    return [event for event in state.get("events", []) if event.get("event_id") not in seen]


def _default_state(hooks, pipeline) -> dict:
    """Return a new default state for the pipeline."""
    solving = pipeline == "solve"
    return {
        "schema_version": hooks.SCHEMA_VERSION,
        "revision": 0,
        "run_id": "",
        "pipeline": pipeline,
        "phase": "solving" if solving else "chunking",
        **({} if solving else {"input_source": None}),
        **({"project_baseline": None} if pipeline in {"formalize", "bump"} else {}),
        "problem_sha256": "",
        "solution": {
            "revision": 1,
            "status": "open" if solving else "not_required",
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
        **({"informal_tasks": {}, "informal_results": {}, "review_issues": {}} if solving else {}),
        "strategies": {},
        "findings": {},
        "obstacles": {},
        "questions": {},
        "solution_candidates": {},
        "formal_tasks": {},
        "task_yields": {},
        "worker_tasks": {},
        "worktree_checkpoints": {},
        **({} if solving else {"manifest_repairs": {}}),
        "retired_tasks": {},
        "refinements": [],
        **({} if solving else {"formal_candidates": {}}),
        "representation_reviews": {},
        "file_reservations": {},
        "source_issues": {},
        "source_repairs": {},
        "replan_requests": {},
        "replan": None,
        **({"formalization_history": [], "formal_candidates": {}, "manifest_repairs": {}} if solving else {}),
        "chunking_attempts": [],
        "critic_verdicts": [],
        "review_snapshots": {},
        "events": [],
    }


def report_source_issue(hooks, forum_dir: Path, author: str, anchor_ids: list[str],
                        description: str, task_ids: list[str] | None = None) -> dict:
    """Record a source issue with anchors and optional tasks."""
    helpers = _helpers(hooks, "autoformalize", "solve")
    anchors = helpers._reference_list(anchor_ids, "anchor_ids")
    description = helpers._text(description, "description")
    with hooks.transaction(forum_dir) as state:
        if state["phase"] not in {"chunking", "formalizing", "critic"}:
            activity = {"solve": "solve formalization", "autoformalize": "autoformalization"}
            raise ValueError("source issues require an active " + activity.get(hooks.PIPELINE, "formalization"))
        if set(anchors) - hooks._known_anchors(state):
            raise ValueError("unknown source anchors; before freezing use supplied source reference IDs")
        targets = list(dict.fromkeys(task_ids or []))
        if set(targets) - state["formal_tasks"].keys():
            raise ValueError("source issue has unknown formal tasks")
        for issue in state["source_issues"].values():
            if (set(issue["anchor_ids"]) == set(anchors)
                    and issue["description"].casefold() == description.casefold()):
                return deepcopy(issue)
        source = hooks.formal_source(state)
        identifier = helpers._id("source-issue")
        issue = {"issue_id": identifier, "author": helpers._text(author, "author", 100),
                 "anchor_ids": anchors, "task_ids": targets, "description": description,
                 "source_candidate": source["candidate_id"], "source_sha256": source["sha256"],
                 "status": "open", "owner": None, "attempts": [], "repair_ids": [],
                 "created_at": time.time()}
        state["source_issues"][identifier] = issue
        helpers._invalidate_review(state)
        helpers._event(state, "source_issue_reported", issue_id=identifier, author=author, task_ids=targets)
    return deepcopy(issue)


def initialize_source(hooks, pipeline, forum_dir: Path, problem_sha256: str, main_sha: str,
                      source: dict, *, reset: bool = False, project_baseline: dict | None = None) -> dict:
    """Bind the supplied source and start a new run at chunking."""
    if not hooks._ARTIFACT_SHA_RE.fullmatch(problem_sha256):
        raise ValueError("problem_sha256 must be a full SHA-256")
    if not hooks._FULL_SHA_RE.fullmatch(main_sha):
        raise ValueError("formalization requires a full main commit")
    if (not isinstance(source, dict) or source.get("kind") != "supplied_sources"
            or not hooks._ARTIFACT_SHA_RE.fullmatch(str(source.get("sha256") or ""))
            or source.get("candidate_id") != "source-" + source["sha256"]):
        raise ValueError(f'{pipeline} requires an immutable supplied-source identity')
    refs = source.get("source_refs")
    if (not isinstance(refs, list) or not refs
            or any(not isinstance(item, dict)
                   or not isinstance(item.get("ref_id"), str) or not item["ref_id"].strip()
                   or not isinstance(item.get("path"), str) or not item["path"].strip()
                   or not hooks._ARTIFACT_SHA_RE.fullmatch(str(item.get("sha256") or ""))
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

    with hooks.transaction(forum_dir) as state:
        if reset or not state.get("run_id"):
            state.clear()
            state.update(hooks._default_state())
            state.update(pipeline=pipeline, run_id=_id(pipeline),
                         phase="chunking", problem_sha256=problem_sha256,
                         input_source=deepcopy(source), project_baseline=deepcopy(project_baseline))
            state["solution"]["status"] = "not_required"
            state["formalization"]["main_sha"] = main_sha
            _event(state, "supplied_source_bound", source_id=source["candidate_id"],
                   sha256=source["sha256"], problem_sha256=problem_sha256, main_sha=main_sha)
        elif state.get("pipeline") != pipeline:
            raise ValueError(f'this state does not belong to {pipeline}')
        elif state.get("problem_sha256") != problem_sha256:
            raise ValueError(f'UNITY.md changed since this {pipeline} run began; start a fresh run')
        elif identity(state.get("input_source") or {}) != identity(source):
            raise ValueError(f'supplied source changed since this {pipeline} run began; start a fresh run')
        elif project_baseline is not None and state.get("project_baseline") != project_baseline:
            raise ValueError("continuation cannot replace the original project baseline")
    return hooks.load_state(forum_dir)


class State:
    """Store task progress and record decisions for the active pipeline."""

    _attempted = staticmethod(_attempted)
    _clear_manifest_repairs = staticmethod(_clear_manifest_repairs)
    _dependent_closure = staticmethod(_dependent_closure)
    _event = staticmethod(_event)
    _id = staticmethod(_id)
    _invalidate_review = staticmethod(_invalidate_review)
    _key = staticmethod(_key)
    _live_repair_ids = staticmethod(_live_repair_ids)
    _reference_list = staticmethod(_reference_list)
    _report_digest = staticmethod(_report_digest)
    _source_obligations = staticmethod(_source_obligations)
    _strategy_keys = staticmethod(_strategy_keys)
    _task_dependencies = staticmethod(_task_dependencies)
    _text = staticmethod(_text)
    _yield_record = staticmethod(_yield_record)
    author_key = staticmethod(author_key)
    chunking_attempt_count = staticmethod(chunking_attempt_count)
    events_after = staticmethod(events_after)
    failure_state_context = staticmethod(failure_state_context)
    has_yielded = staticmethod(has_yielded)
    open_source_issues = staticmethod(open_source_issues)
    participates = staticmethod(participates)
    pending_replan = staticmethod(pending_replan)
    source_issues_blocking_task = staticmethod(source_issues_blocking_task)
    candidate_is_current = candidate_is_current
    _FAILURE_OBSERVATION_FIELDS = (
        "main_sha", "contract_sha256", "environment_sha256", "source_sha256", "policy_sha256",
    )
    matching_failed_candidate = matching_failed_candidate
    claim_source_issue = claim_source_issue
    mark_source_issue_unresolved = mark_source_issue_unresolved
    recover_source_repairs = recover_source_repairs
    repair_digest = repair_digest
    release_author_claims = release_author_claims
    publish_finding = publish_finding
    report_obstacle = report_obstacle
    ask_question = ask_question
    answer_question = answer_question
    begin_chunking_attempt = begin_chunking_attempt
    _record_chunking_outcome = _record_chunking_outcome
    record_chunking_feedback = record_chunking_feedback
    record_chunking_exhausted = record_chunking_exhausted
    save_chunking_draft = save_chunking_draft
    _replan_input = _replan_input
    _queue_replan = _queue_replan
    request_rechunk = request_rechunk
    begin_replan = begin_replan
    initialize_informal_plan = initialize_informal_plan
    current_manifest_repairs = current_manifest_repairs
    _record_manifest_repair = _record_manifest_repair
    _record_encoding_repair = _record_encoding_repair
    _reconcile_rejected_representation = _reconcile_rejected_representation
    begin_manifest_repair_attempt = begin_manifest_repair_attempt
    finish_manifest_repair_attempt = finish_manifest_repair_attempt
    mark_manifest_repair_exhausted = mark_manifest_repair_exhausted
    preflight_formal_submission = preflight_formal_submission
    interface_available = interface_available
    repair_available_to = repair_available_to
    _rejection_identity = _rejection_identity
    _failure_progress = _failure_progress
    snapshot_attempt = snapshot_attempt
    task_available_to = task_available_to
    _record_yield = _record_yield
    yield_task = yield_task
    record_worker_yield = record_worker_yield
    _representation_submission_context = _representation_submission_context
    defer_formal_merge = defer_formal_merge
    record_round_end = record_round_end
    reopen_after_machine_failure = reopen_after_machine_failure
    _current_snapshot = _current_snapshot
    begin_critic = begin_critic
    complete_critic_review = complete_critic_review

    def _write_unlocked(self, forum_dir: Path, state: dict) -> None:
        return _write_unlocked(self, self.PIPELINE, forum_dir, state)

    def transaction(self, forum_dir: Path) -> Iterator[dict]:
        return transaction(self, self.PIPELINE, forum_dir)

    def source_reference_ids(self, state: dict) -> set[str]:
        """Named accessor for source-reference identifiers used by worker routing."""
        return self.source_refs(state)

    candidate_failure_key = candidate_failure_key

    def _known_anchors(self, state: dict) -> set[str]:
        return self.source_refs(state) | {item["id"] for item in
            (state["formalization"].get("spec") or {}).get("anchors", [])}

    def set_phase(self, forum_dir: Path, phase: str, *, reason: str = "") -> dict:
        return set_phase(self, self.PIPELINE, forum_dir, phase, reason=reason)

    def finish_chunking_attempt(self,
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
        with self.transaction(forum_dir) as state:
            return self._record_chunking_outcome(state, attempt_id, succeeded=False,
                                            reason=reason, chunk_count=chunk_count)

    def _contract_digest(self, contract: dict) -> str:
        return self.digest({key: value for key, value in contract.items() if key not in {"sha256", "artifact_id"}})

    def _validate_requirements(self, requirements, tasks: dict, source_refs: set[str]) -> list[dict]:
        return self.normalize_requirements(requirements, tasks, source_refs)

    def ready_formal_tasks(self, state: dict) -> list[dict]:
        tasks = state.get("formal_tasks", {})
        return [task for task in tasks.values() if self.task_ready(state, task)]

    def source_refs(self, state: dict) -> set[str]:
        """The exact supplied documents a formalization must cover."""
        return {item["ref_id"] for item in self.formal_source(state).get("source_refs", [])}

    def prepare_informal_plan(self, state: dict, dag: dict, *, main_sha: str, contract: dict,
                              attempt_id: str | None = None) -> dict:
        """Prepare the new plan without a change to the saved state."""
        return prepare_informal_plan(
            self, self.PIPELINE, state, dag, main_sha=main_sha, contract=contract,
            attempt_id=attempt_id,
        )

    report_source_issue = report_source_issue
    finish_source_repair_attempt = finish_source_repair_attempt
    submit_source_repair = submit_source_repair
    is_project = False
    _read_unlocked = _read_unlocked
    time = time
    uuid = uuid
    _FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
    _ARTIFACT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
    _manifest_repair_context = _manifest_repair_context
    _validate_semantic_review = staticmethod(_validate_semantic_review)
    all_formal_tasks_complete = staticmethod(all_formal_tasks_complete)
    task_ready = task_ready
    begin_formal_merge = begin_formal_merge

    def _default_state(self) -> dict:
        """Return the initial state of this pipeline."""
        return _default_state(self, self.PIPELINE)

    def state_path(self, forum_dir: Path) -> Path:
        return Path(forum_dir) / f"{self.PIPELINE}-state.json"

    def _current_representation_review_import(self):
        """Get the function that reads the current representation review."""
        return self.reviews.current_representation_review

    def _policy_hash_import(self):
        """Get the function that calculates the verification policy hash."""
        return self.contract.policy_hash

    def _queue_representation_review_import(self):
        """Load the function that requests a representation review."""
        return self.reviews.queue_representation_review

    def ready_source_issues(self, state: dict) -> list[dict]:
        source_diagnosis_current = self.reviews.source_diagnosis_current
        return ready_source_issues(source_diagnosis_current, state)

    def _attempt_progress(self, state: dict, author: str, task_id: str) -> str:
        reservations = self.inputs.reservations
        representation_snapshot = self.reviews.snapshot
        return _attempt_progress(
            self, reservations, representation_snapshot, state, author, task_id,
        )

    def submit_formal_candidate(
        self, forum_dir: Path,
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
        """Check the candidate and record it for the selected task."""
        return submit_formal_candidate(
            self, self.inputs, self.PIPELINE,
            forum_dir, strategy_id, author, task_id, commit_sha, base_main_sha, diff_sha256, notes=notes,
            supersedes=supersedes, stage=stage, outputs=outputs,
            representation_observation=representation_observation, failure_observation=failure_observation,
            changed_paths=changed_paths, deleted_paths=deleted_paths, obsolete_files=obsolete_files,
            inventory_observation=inventory_observation, submission_context=submission_context,
        )

    def finish_formal_merge(
        self, forum_dir: Path,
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
        return finish_formal_merge(
            self, forum_dir, candidate_id, project=self.is_project, bump=self.PIPELINE == "bump",
            formal_obstacles_only=self.PIPELINE == "solve", success=success,
            main_sha=main_sha, error=error, build=build, verification=verification,
            proposed_contract=proposed_contract, failure_kind=failure_kind, failure_main_sha=failure_main_sha,
            blockers=blockers, failure_context=failure_context,
        )

    def record_review_snapshot(self, forum_dir: Path, report: dict) -> dict:
        """Save the checks that the controller completed for this review."""
        record = project_record_review_snapshot if self.is_project else source_record_review_snapshot
        return record(self, forum_dir, report)

    def reconcile_rejected_representations(self, forum_dir: Path) -> dict:
        """Controller-only recovery of persisted rejection; no proof or review rerun."""
        current_representation_review = self.reviews.current_representation_review
        return reconcile_rejected_representations(self, current_representation_review, forum_dir)

    def submission_blockers(self, state: dict, task_id: str, stage: str = "complete", *,
                            outputs: list[dict] | None = None) -> list[dict]:
        """Check the candidate for missing outputs and prerequisites before submission."""
        output_manifest_blockers = self.contract.output_manifest_blockers
        prerequisite_blockers = self.contract.prerequisite_blockers
        return submission_blockers(
            output_manifest_blockers, prerequisite_blockers, state, task_id, stage, outputs=outputs,
        )

    def _validate_snapshot_binding(self, state: dict, report: dict, *, require_passed: bool) -> None:
        policy_hash = self.contract.policy_hash
        representation_snapshot = self.reviews.snapshot
        return _validate_snapshot(
            self, policy_hash, representation_snapshot, state, report,
            require_passed=require_passed, project=self.is_project, bump=self.PIPELINE == "bump",
        )


class DocumentState(State):
    """Store formal tasks for a project or a supplied document."""

    _adopt_repairs = staticmethod(_adopt_repairs)
    _task_strategies = staticmethod(_task_strategies)
    _validate_new_repair_steps = staticmethod(_validate_new_repair_steps)
    assignment_view = staticmethod(assignment_view)
    formal_source = staticmethod(formal_source)
    strategy_is_current = staticmethod(strategy_is_current)
    SCHEMA_VERSION = 7
    register_strategy = register_strategy
    claim_strategy = claim_strategy
    assist_strategy = assist_strategy
    release_strategy = release_strategy
    initialize_formal_tasks = initialize_formal_tasks
    submit_critic_verdict = submit_critic_verdict
    critic_feedback_for_task = critic_feedback_for_task

    def _source_diagnosis_current_import(self):
        """Load the function that checks the source diagnosis."""
        return self.reviews.source_diagnosis_current

    def _invalidate_informal_tasks(self, state: dict, seeds: set[str], *, reason: str) -> set[str]:
        """Invalidate representations, including actual kernel meaning dependencies."""
        invalidate_bindings = self.contract.invalidate_bindings
        return _invalidate_informal_tasks(self, invalidate_bindings, state, seeds, reason=reason)


class ProjectState(DocumentState):
    """Keep the original project and its verification scope with each task."""

    is_project = True

    def _baseline_matches_import(self):
        """Get the function that checks the original project baseline."""
        return self.contract._baseline_matches

    def _adopted_output_records_import(self):
        """Get the function that lists adopted outputs."""
        return self.contract.adopted_output_records

    def initialize_source(self, forum_dir: Path, problem_sha256: str, main_sha: str,
                          source: dict, *, reset: bool = False, project_baseline: dict | None = None) -> dict:
        """Bind supplied documents and start at chunking, without an English review gate."""
        return initialize_source(
            self, self.PIPELINE, forum_dir, problem_sha256, main_sha, source, reset=reset,
            project_baseline=project_baseline,
        )
