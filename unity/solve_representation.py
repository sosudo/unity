"""Check Solve representations, repair source problems and write the report."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import sys
import time
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

from . import artifacts, solve_contract, solve_state, worktree
from .core import representation as _representation_core
from .core.representation import _merge_lock, repair_attempt_limit
from .solve_formal_orchestrator import (
    _preamble,
    build_solve_formal_mcp,
    load_prompt,
    load_role_prompt,
    stop_requested,
)
from .solve_formal_spawn import spawn
from .solve_spec import RepresentationReview, SemanticReview, SourceDiagnosis, require_source_matches

_hooks = sys.modules[__name__]


def _state():
    # State calls these helpers while holding its existing transaction.
    from . import solve_state
    return solve_state


@lru_cache(maxsize=1)
def _policy_hash() -> str:
    root = Path(__file__).parent
    files = (root / "core/representation.py",
             Path(__file__), root / "solve_spec.py",
             root / "prompts/solve/REPRESENTATION_REVIEW.md",
             root / "prompts/SOLVE_REPRESENTATION_REVIEW_TOOLS.md",
             root / "prompts/solve/SOURCE_REPAIR.md")
    return _state().digest({path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files})


def representation_review_input(state: dict, task_id: str) -> dict | None:
    """Identity excludes proof bytes, receipt IDs and unrelated main commits."""
    return _representation_core.representation_review_input(_hooks, state, task_id)


def current_representation_review(state: dict, task_id: str) -> dict | None:
    return _representation_core.current_representation_review(_hooks, state, task_id)


def snapshot(state: dict) -> dict:
    """Compact current semantic evidence for final snapshots, never historical IDs."""
    return _representation_core.snapshot(_hooks, state)


def queue_representation_review(state: dict, task_id: str) -> dict | None:
    """Called inside the merge transaction; matching reviews are never reset."""
    return _representation_core.queue_representation_review(_hooks, state, task_id)


def attempted_reviewers(record: dict) -> set[str]:
    """New diagnostic guidance, not tool chatter, permits another outer attempt."""
    return _representation_core.attempted_reviewers(_hooks, record)


def pending_representation_reviews(state: dict) -> list[dict]:
    return [record for key in state.get("formal_tasks", {})
            if (record := current_representation_review(state, key)) and record["status"] == "pending"]


def claim_representation_review(forum_dir: Path, task_id: str, author: str) -> dict:
    return _representation_core.claim_representation_review(_hooks, forum_dir, task_id, author)


def _source_issue(state: dict, author: str, task_id: str, anchors: list[str], description: str,
                  input_sha256: str) -> str:
    return _representation_core._source_issue(
        _hooks, state, author, task_id, anchors, description, input_sha256,
    )


def submit_representation_review(forum_dir: Path, author: str, task_id: str, review: dict) -> dict:
    module = _state()
    evidence = RepresentationReview.model_validate(review).model_dump()
    with module.transaction(forum_dir) as state:
        if state.get("phase") != "formalizing":
            raise ValueError("representation review requires the active formalizing runtime")
        payload = representation_review_input(state, task_id)
        if payload is None or payload["input_sha256"] != evidence["input_sha256"]:
            raise ValueError("representation review is stale; inspect the current exact input")
        record = state.get("representation_reviews", {}).get(evidence["input_sha256"])
        if (record and record.get("status") in {"aligned", "encoding_error", "source_issue", "uncertain"}
                and record.get("review") == evidence
                and module.author_key(record.get("reviewer")) == module.author_key(author)):
            return deepcopy(record)
        if (not record or record["status"] != "reviewing"
                or module.author_key(record.get("owner")) != module.author_key(author)):
            raise ValueError("representation review is not owned by this worker")
        anchors = {row["id"] for row in payload["anchors"]}
        if set(evidence["checked_anchor_ids"]) != anchors or len(evidence["checked_anchor_ids"]) != len(anchors):
            raise ValueError("representation review must cover the exact source anchors")
        record.update(status=evidence["verdict"], owner=None, review=evidence, reviewer=author,
                      finished_at=time.time())
        record["attempts"][-1].update(status="submitted", finished_at=time.time())
        if evidence["verdict"] == "encoding_error":
            module._invalidate_formal_tasks(state, {task_id}, reason="Encoding review: " + evidence["rationale"])
        elif evidence["verdict"] == "source_issue":
            record["issue_id"] = _source_issue(state, author, task_id, sorted(anchors),
                evidence["rationale"] + "\nEvidence: " + evidence["evidence"], evidence["input_sha256"])
            diagnosis = source_diagnosis_current(state, record["issue_id"])
            if diagnosis and diagnosis["verdict"] == "false_alarm":
                # Repeating an already diagnosed report is inconclusive review,
                # not new source work. Only new critic guidance can retry it.
                record["status"] = "uncertain"
        module._invalidate_review(state)
        module._event(state, "representation_review_submitted", task_id=task_id,
                      input_sha256=evidence["input_sha256"], verdict=evidence["verdict"], author=author)
        return deepcopy(record)


def finish_representation_attempt(forum_dir: Path, input_sha256: str, author: str,
                                  reviewers: list[str], error: str = "", *, interrupted: bool = False) -> dict:
    return _representation_core.finish_representation_attempt(
        _hooks, forum_dir, input_sha256, author, reviewers, error, interrupted=interrupted,
    )


def recover_representation_reviews(forum_dir: Path) -> None:
    """Controller-only, after terminating prior workers on resume."""
    return _representation_core.recover_representation_reviews(_hooks, forum_dir)


def source_diagnosis_input(state: dict, issue_id: str) -> dict:
    return _representation_core.source_diagnosis_input(_hooks, state, issue_id)


def source_diagnosis_current(state: dict, issue_id: str) -> dict | None:
    row = state.get("source_issues", {}).get(issue_id, {}).get("diagnosis")
    return deepcopy(row) if row and row["input_sha256"] == source_diagnosis_input(state, issue_id)["input_sha256"] else None


def submit_source_diagnosis(forum_dir: Path, author: str, issue_id: str, review: dict) -> dict:
    module = _state()
    evidence = SourceDiagnosis.model_validate(review).model_dump()
    with module.transaction(forum_dir) as state:
        issue = state.get("source_issues", {}).get(issue_id)
        if not issue:
            raise ValueError("source issue is unknown or already resolved")
        if issue.get("diagnosis", {}).get("input_sha256") == evidence["input_sha256"] and all(
                issue["diagnosis"].get(key) == value for key, value in evidence.items()):
            return deepcopy(issue)
        if issue["status"] == "resolved":
            raise ValueError("source issue is already resolved")
        if evidence["input_sha256"] != source_diagnosis_input(state, issue_id)["input_sha256"]:
            raise ValueError("source diagnosis is stale; inspect the current issue and encoding")
        if module.author_key(issue.get("owner")) != module.author_key(author):
            raise ValueError("source diagnosis requires the current source-repair owner")
        issue["diagnosis"] = {**evidence, "author": author, "created_at": time.time()}
        if evidence["verdict"] in {"false_alarm", "encoding_error"}:
            if evidence["verdict"] == "encoding_error":
                targets = set(issue.get("task_ids") or state["formal_tasks"])
                if targets:
                    module._invalidate_formal_tasks(state, targets, reason="Source diagnosis: " + evidence["evidence"])
            issue.update(status="resolved", owner=None, resolution=evidence["verdict"], resolved_at=time.time())
            if evidence["verdict"] == "false_alarm":
                for task_id in state.get("formal_tasks", {}):
                    record = current_representation_review(state, task_id)
                    if record and record.get("issue_id") == issue_id:
                        queue_representation_review(state, task_id)
        # A paper defect is not permission to change the formalization's source.
        # The repair worker must propose corrected paper bytes through the
        # independent solution gate, or explicitly reopen informal solving.
        module._invalidate_review(state)
        module._event(state, "source_issue_diagnosed", issue_id=issue_id, author=author, verdict=evidence["verdict"])
        return deepcopy(issue)


async def representation_review_turn(agent, roster, paths, task_id: str,
                                     *, interrupt_event: asyncio.Event | None = None) -> dict:
    """One fresh review context using existing workers, worktrees and telemetry."""
    from . import artifacts as review_artifacts
    from . import worktree as review_worktree
    from .solve_formal_orchestrator import _preamble as review_preamble
    from .solve_formal_orchestrator import build_solve_formal_mcp
    from .solve_formal_orchestrator import stop_requested as review_stop_requested
    from .solve_formal_runtime import _agent_runtime_env, _formal_worktree
    from .solve_formal_spawn import spawn as review_spawn

    if review_stop_requested(paths.project_root):
        return {"status": "stopped"}
    claim = claim_representation_review(paths.forum, task_id, agent.name)
    if claim["status"] != "claimed":
        return claim
    record = claim["review"]
    error = ""
    interrupted = False
    try:
        state = _state().load_state(paths.forum)
        current = representation_review_input(state, task_id)
        if not current or current["input_sha256"] != record["input_sha256"]:
            return {"status": "stale"}
        tree = _formal_worktree(paths.project_root, agent.name)
        review_worktree.link_runtime_state(tree, paths.project_root)
        review_worktree.symlink_lake_cache(tree, paths.project_root)
        contract = state["formalization"]["contract"]
        material = {"input": record["input"], "main_sha": record["main_sha"],
                    "declarations": {name: contract["targets"][name] for name in record["input"]["targets"]},
                    "repairs": {key: state["source_repairs"][key] for key in record["input"]["repairs"]},
                    "source_diagnosis": record.get("source_diagnosis")}
        artifact = review_artifacts.store_text(paths.project_root / ".unity" / "artifacts",
            json.dumps(material, sort_keys=True), kind="solve_representation_review",
            producer="Unity", source=record["input_sha256"])
        prompt_dir = Path(__file__).parent / "prompts"
        system = (review_preamble(agent, roster, icrl_enabled=False)
                  + "\n" + (prompt_dir / "solve/REPRESENTATION_REVIEW.md").read_text()
                  + "\n" + (prompt_dir / "SOLVE_REPRESENTATION_REVIEW_TOOLS.md").read_text())
        env = _agent_runtime_env(paths, state, agent.name, task_id=task_id)
        env["UNITY_SOLVE_PROFILE"] = "representation_review"
        result = await review_spawn(agent, system,
            f"Review task {task_id}, input {record['input_sha256']}. Exact review artifact: {artifact['artifact_id']}. "
            "Read it with artifact_read. Your own worktree can contain unrelated private work; preserve it. "
            "Inspect the bound accepted revision, not your worktree's current files. Submit the structured review.",
            tree, build_solve_formal_mcp(paths, "representation_review"),
            interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
            mcp_profile="solve", log_context={"command": "solve", "run_id": state.get("run_id"),
                "phase": "formalizing", "role": "representation_review", "task_id": task_id,
                "input_sha256": record["input_sha256"]})
        if isinstance(result, BaseException):
            error = f"{type(result).__name__}: {result}"
    except asyncio.CancelledError:
        error = "representation review interrupted"
        interrupted = True
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        record = finish_representation_attempt(paths.forum, record["input_sha256"], agent.name,
            [row.name for row in roster.agents], error,
            interrupted=interrupted or bool(interrupt_event and interrupt_event.is_set()))
    return {"status": "attempted", "review": record, "error": error}


def completion_report(state: dict, *, accepted: bool = True) -> dict:
    """Describe exact recorded coverage; accepted reports require valid gate evidence."""
    formal, snapshot, verdict, spec, coverage, repairs = _representation_core.report_data(
        _hooks, solve_state, state, accepted=accepted,
    )
    return deepcopy({
        "schema_version": 1, "pipeline": "solve", "run_id": state.get("run_id"),
        "status": "accepted" if accepted else "incomplete", "phase": state.get("phase"),
        "original_source": solve_state.formal_source(state),
        "solution_gate": state.get("solution"),
        "scope_sha256": state.get("problem_sha256"),
        "formalization_revision": formal.get("revision"), "main_sha": formal.get("main_sha"),
        "contract_sha256": (formal.get("contract") or {}).get("sha256"),
        "scope": spec.get("scope", {}), "source_anchors": spec.get("anchors", []),
        "prerequisites": spec.get("prerequisites", []),
        "source_issues": list(state.get("source_issues", {}).values()),
        "source_repairs": repairs, "source_repairs_sha256": solve_state.repair_digest(state),
        "machine_review": snapshot, "critic_verdict": verdict,
        "machine_review_scope": "accepted exact revision" if accepted else "historical recorded evidence only",
        "coverage": coverage,
        "qualification": (
            "Machine checks validate the recorded Lean revision. Faithfulness and source-repair "
            "justification are the recorded critic's semantic judgments, not mechanically proven "
            "equivalence to natural language. The original documents are identified by the "
            "accepted immutable paper; source repairs are proposals requiring independent paper review."
        ),
    })


def persist_report(paths, *, accepted: bool = True) -> dict:
    """Publish an idempotent immutable report without recompiling or changing acceptance.

    Incomplete reports describe observed recorded state, not a currently verified
    or accepted source revision. Accepted reports are rechecked against current
    inputs under the same merge lock used by candidate integration.
    """
    return _representation_core.persist_report(
        _hooks, solve_contract, solve_state, 'solve', paths, accepted=accepted,
    )


async def source_repair_turn(
    agent, roster, paths, issue_id: str, max_attempts: int | float,
    *, interrupt_event: asyncio.Event | None = None,
) -> dict:
    """Atomically claim one issue and run exactly one outer repair attempt."""
    from .solve_formal_runtime import _agent_runtime_env, _formal_worktree, forum_brief

    if stop_requested(paths.project_root):
        return {"status": "stopped"}
    claim = solve_state.claim_source_issue(paths.forum, issue_id, agent.name, max_attempts)
    if claim["status"] != "claimed":
        return claim
    error = ""
    try:
        state = solve_state.load_state(paths.forum)
        diagnosis = source_diagnosis_input(state, issue_id)
        tree = _formal_worktree(paths.project_root, agent.name)
        worktree.link_runtime_state(tree, paths.project_root)
        worktree.symlink_lake_cache(tree, paths.project_root)
        env = _agent_runtime_env(paths, state, agent.name)
        env["UNITY_SOLVE_PROFILE"] = "source_repair"
        system = (
            _preamble(agent, roster, icrl_enabled=False)
            + "\n" + load_role_prompt("SOURCE_REPAIR")
            + "\n" + load_prompt("SOLVE_SOURCE_REPAIR_TOOLS")
            + "\n" + forum_brief(paths, "source_repair", agent.name)
        )
        result = await spawn(
            agent, system,
            "Diagnose this exact reported issue before assuming the source is defective:\n"
            + json.dumps(claim["issue"], sort_keys=True)
            + "\nExact diagnosis input: " + json.dumps(diagnosis, sort_keys=True)
            + "\nSubmit source diagnosis first: false alarm, encoding error, actual source defect, or uncertain. "
              "For a confirmed paper defect, write a corrected complete paper to a private scratch "
              "artifact and call propose_source_fix, or call reopen_solving if more informal work is needed. "
              "Corrections require independent solution review. Never edit accepted PROOF.tex or Lean "
              "project files during this repair turn. Preserve unfinished formalization work.",
            tree, build_solve_formal_mcp(paths, "source_repair"),
            interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
            mcp_profile="solve",
            log_context={"command": "solve", "run_id": state.get("run_id"),
                         "phase": state["phase"], "role": "source_repair", "issue_id": issue_id,
                         "attempt_id": claim["attempt_id"]},
        )
        if isinstance(result, BaseException):
            error = f"{type(result).__name__}: {result}"
    except asyncio.CancelledError:
        error = "source repair interrupted"
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        current = solve_state.load_state(paths.forum)
        if issue_id in current.get("source_issues", {}):
            issue = solve_state.finish_source_repair_attempt(
                paths.forum, issue_id, agent.name, claim["attempt_id"], error=error,
            )
        else:
            # Reopening the paper archives old formalization issues atomically.
            issue = {**claim["issue"], "status": "superseded"}
    current = solve_state.load_state(paths.forum)
    if (current.get("phase") in {"chunking", "formalizing", "critic"}
            and issue_id in current.get("source_issues", {})
            and (source_diagnosis_current(current, issue_id) or {}).get("verdict") == "source_defect"):
        # The worker had an opportunity to submit a complete local paper fix.
        # If it only diagnosed/proposed a repair, return that evidence to the
        # existing informal loop rather than adopting different mathematics.
        def reopen():
            from .solve_formal_runtime import _merge_lock
            with _merge_lock(paths.project_root):
                latest = solve_state.load_state(paths.forum)
                if (latest.get("phase") in {"chunking", "formalizing", "critic"}
                        and issue_id in latest.get("source_issues", {})
                        and (source_diagnosis_current(latest, issue_id) or {}).get("verdict") == "source_defect"):
                    solve_state.reopen_solution(
                        paths.forum, agent.name,
                        f"Confirmed source issue {issue_id}: {issue.get('description', '')}. "
                        "Review the archived diagnosis/repair evidence and submit a corrected paper.",
                    )
        await asyncio.to_thread(reopen)
        issue = {**issue, "status": "superseded"}
    return {"status": "attempted", "issue": issue, "error": error}


async def run_source_repairs(roster, paths, max_attempts, issue_ids=None) -> dict:
    """Rotate the existing roster over requested open issues; never run model rounds."""
    allowed = set(issue_ids) if issue_ids is not None else None
    agents = [roster.primary] + [a for a in roster.agents if a.name != roster.primary.name]
    processed = set()
    while not stop_requested(paths.project_root):
        state = solve_state.load_state(paths.forum)
        if state.get("phase") not in {"chunking", "formalizing", "critic"}:
            break
        issue = next((issue for issue in solve_state.ready_source_issues(state)
                      if issue["issue_id"] not in processed
                      and (allowed is None or issue["issue_id"] in allowed)), None)
        if issue is None:
            break
        issue_id = issue["issue_id"]
        processed.add(issue_id)
        exhausted = set()
        for agent in agents:
            while not stop_requested(paths.project_root):
                result = await source_repair_turn(agent, roster, paths, issue_id, max_attempts)
                status = result["status"]
                if status == "exhausted":
                    exhausted.add(agent.name)
                    break
                if status != "attempted" or result["issue"].get("status") != "open":
                    break
            state = solve_state.load_state(paths.forum)
            if not any(item["issue_id"] == issue_id for item in solve_state.ready_source_issues(state)):
                break
        if len(exhausted) == len(agents):
            solve_state.mark_source_issue_unresolved(
                paths.forum, issue_id, "Every configured agent exhausted its source-repair attempts",
            )
        if stop_requested(paths.project_root):
            break
    return solve_state.load_state(paths.forum)
