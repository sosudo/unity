"""Check Autoformalize representations, repair source problems and write the report."""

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

from . import artifacts, autoformalize_contract, autoformalize_state, worktree
from .autoformalize_orchestrator import (
    _preamble,
    build_autoformalize_mcp,
    load_prompt,
    load_role_prompt,
    stop_requested,
)
from .autoformalize_spawn import spawn
from .autoformalize_spec import RepresentationReview, SemanticReview, SourceDiagnosis, require_source_matches
from .core import representation as _representation_core
from .core.representation import _merge_lock, repair_attempt_limit

_hooks = sys.modules[__name__]


def _state():
    # State calls these helpers while holding its existing transaction.
    from . import autoformalize_state
    return autoformalize_state


@lru_cache(maxsize=1)
def _policy_hash() -> str:
    root = Path(__file__).parent
    files = (root / "core/representation.py",
             Path(__file__), root / "autoformalize_spec.py",
             root / "prompts/autoformalize/REPRESENTATION_REVIEW.md",
             root / "prompts/AUTOFORMALIZE_REPRESENTATION_REVIEW_TOOLS.md",
             root / "prompts/autoformalize/SOURCE_REPAIR.md")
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
    return _representation_core.submit_representation_review(_hooks, forum_dir, author, task_id, review)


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
    return _representation_core.submit_source_diagnosis(_hooks, forum_dir, author, issue_id, review)


async def representation_review_turn(agent, roster, paths, task_id: str,
                                     *, interrupt_event: asyncio.Event | None = None) -> dict:
    """One fresh review context using existing workers, worktrees and telemetry."""
    from . import artifacts as review_artifacts
    from . import worktree as review_worktree
    from .autoformalize_orchestrator import _preamble as review_preamble
    from .autoformalize_orchestrator import build_autoformalize_mcp as review_build_autoformalize_mcp
    from .autoformalize_orchestrator import stop_requested as review_stop_requested
    from .autoformalize_runtime import _agent_runtime_env, _formal_worktree
    from .autoformalize_spawn import spawn as review_spawn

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
            json.dumps(material, sort_keys=True), kind="autoformalize_representation_review",
            producer="Unity", source=record["input_sha256"])
        prompt_dir = Path(__file__).parent / "prompts"
        system = (review_preamble(agent, roster, icrl_enabled=False)
                  + "\n" + (prompt_dir / "autoformalize/REPRESENTATION_REVIEW.md").read_text()
                  + "\n" + (prompt_dir / "AUTOFORMALIZE_REPRESENTATION_REVIEW_TOOLS.md").read_text())
        env = _agent_runtime_env(paths, state, agent.name, task_id=task_id)
        env["UNITY_AUTOFORMALIZE_PROFILE"] = "representation_review"
        result = await review_spawn(agent, system,
            f"Review task {task_id}, input {record['input_sha256']}. Exact review artifact: {artifact['artifact_id']}. "
            "Read it with artifact_read. Your own worktree can contain unrelated private work; preserve it. "
            "Inspect the bound accepted revision, not your worktree's current files. Submit the structured review.",
            tree, review_build_autoformalize_mcp(paths, "representation_review"),
            interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
            mcp_profile="autoformalize", log_context={"command": "autoformalize", "run_id": state.get("run_id"),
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
        _hooks, autoformalize_state, state, accepted=accepted,
    )
    return deepcopy({
        "schema_version": 1, "pipeline": "autoformalize", "run_id": state.get("run_id"),
        "status": "accepted" if accepted else "incomplete", "phase": state.get("phase"),
        "original_source": state.get("input_source"),
        "scope_sha256": state.get("problem_sha256"),
        "formalization_revision": formal.get("revision"), "main_sha": formal.get("main_sha"),
        "contract_sha256": (formal.get("contract") or {}).get("sha256"),
        "scope": spec.get("scope", {}), "source_anchors": spec.get("anchors", []),
        "prerequisites": spec.get("prerequisites", []),
        "source_issues": list(state.get("source_issues", {}).values()),
        "source_repairs": repairs, "source_repairs_sha256": autoformalize_state.repair_digest(state),
        "machine_review": snapshot, "critic_verdict": verdict,
        "machine_review_scope": "accepted exact revision" if accepted else "historical recorded evidence only",
        "coverage": coverage,
        "qualification": (
            "Machine checks validate the recorded Lean revision. Faithfulness and source-repair "
            "justification are the recorded critic's semantic judgments, not mechanically proven "
            "equivalence to natural language. The original documents are identified by the "
            "immutable input snapshot; repairs are explicit proposals or argument amendments."
        ),
    })


def persist_report(paths, *, accepted: bool = True) -> dict:
    """Publish an idempotent immutable report without recompiling or changing acceptance.

    Incomplete reports describe observed recorded state, not a currently verified
    or accepted source revision. Accepted reports are rechecked against current
    inputs under the same merge lock used by candidate integration.
    """
    return _representation_core.persist_report(
        _hooks, autoformalize_contract, autoformalize_state, 'autoformalize', paths, accepted=accepted,
    )


async def source_repair_turn(
    agent, roster, paths, issue_id: str, max_attempts: int | float,
    *, interrupt_event: asyncio.Event | None = None,
) -> dict:
    """Atomically claim one issue and run exactly one outer repair attempt."""
    from . import autoformalize_runtime

    return await _representation_core.source_repair_turn(
        _hooks, autoformalize_state, autoformalize_runtime, build_autoformalize_mcp, "autoformalize",
        agent, roster, paths, issue_id, max_attempts, interrupt_event=interrupt_event,
    )


async def run_source_repairs(roster, paths, max_attempts, issue_ids=None) -> dict:
    """Rotate the existing roster over requested open issues; never run model rounds."""
    return await _representation_core.run_source_repairs(
        _hooks, autoformalize_state, roster, paths, max_attempts, issue_ids,
    )
