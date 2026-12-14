"""Check Bump representations, repair source problems and write the report."""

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

from . import artifacts, bump_contract, bump_project as bump_scope, bump_state
from . import bump_orchestrator as worktree
from .bump_orchestrator import _preamble, build_bump_mcp, load_prompt, load_role_prompt, stop_requested
from .bump_spawn import SpawnCleanupError, spawn
from .bump_spec import RepresentationReview, SemanticReview, SourceDiagnosis, require_source_matches
from .core import representation as _representation_core
from .core.representation import _merge_lock, repair_attempt_limit

_hooks = sys.modules[__name__]


def _state():
    # State calls these helpers while holding its existing transaction.
    from . import bump_state
    return bump_state


@lru_cache(maxsize=1)
def _policy_hash() -> str:
    root = Path(__file__).parent
    files = (root / "core/representation.py",
             Path(__file__), root / "bump_spec.py",
             root / "prompts/bump/REPRESENTATION_REVIEW.md",
             root / "prompts/BUMP_REPRESENTATION_REVIEW_TOOLS.md",
             root / "prompts/bump/SOURCE_REPAIR.md")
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
    from . import bump_orchestrator as review_worktree
    from .bump_orchestrator import _preamble as review_preamble
    from .bump_orchestrator import build_bump_mcp as review_build_bump_mcp
    from .bump_orchestrator import stop_requested as review_stop_requested
    from .bump_runtime import _agent_runtime_env, _formal_worktree
    from .bump_spawn import SpawnCleanupError
    from .bump_spawn import spawn as review_spawn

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
            json.dumps(material, sort_keys=True), kind="bump_representation_review",
            producer="Unity", source=record["input_sha256"])
        prompt_dir = Path(__file__).parent / "prompts"
        system = (review_preamble(agent, roster, icrl_enabled=False)
                  + "\n" + (prompt_dir / "bump/REPRESENTATION_REVIEW.md").read_text()
                  + "\n" + (prompt_dir / "BUMP_REPRESENTATION_REVIEW_TOOLS.md").read_text())
        env = _agent_runtime_env(paths, state, agent.name, task_id=task_id)
        env["UNITY_BUMP_PROFILE"] = "representation_review"
        result = await review_spawn(agent, system,
            f"Review task {task_id}, input {record['input_sha256']}. Exact review artifact: {artifact['artifact_id']}. "
            "Read it with artifact_read. Your own worktree can contain unrelated private work; preserve it. "
            "Inspect the bound accepted revision, not your worktree's current files. Submit the structured review.",
            tree, review_build_bump_mcp(paths, "representation_review"),
            interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
            mcp_profile="bump", log_context={"command": "bump", "run_id": state.get("run_id"),
                "phase": "formalizing", "role": "representation_review", "task_id": task_id,
                "input_sha256": record["input_sha256"]})
        if isinstance(result, BaseException):
            error = f"{type(result).__name__}: {result}"
    except asyncio.CancelledError:
        error = "representation review interrupted"
        interrupted = True
        raise
    except SpawnCleanupError as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        record = finish_representation_attempt(paths.forum, record["input_sha256"], agent.name,
            [row.name for row in roster.agents], error,
            interrupted=interrupted or bool(interrupt_event and interrupt_event.is_set()))
    return {"status": "attempted", "review": record, "error": error}


def _project_verification(state: dict, snapshot: dict, *, accepted: bool = False) -> dict:
    """State the frozen boundary without turning byte preservation into proof."""
    baseline = ((state.get("formalization", {}).get("contract") or {}).get("project_baseline")
                or state.get("project_baseline") or {})
    mode = bump_scope.mode(baseline)
    if baseline.get("policy") == "migration-v1":
        from . import bump_migration
        if accepted:
            bump_migration.validate_native_snapshot(state, snapshot)
        return {**bump_migration.coverage(baseline),
            "current_snapshot_coverage": snapshot.get("project_verification"),
            "native_review": snapshot.get("migration_review"),
            "qualification": (
                "All selected original declaration occurrences are checked against the immutable original "
                "Lean project, with explicit refinement correspondences and per-declaration no-new-trust. "
                "Compatible upgraded imports are assumed, not recursively proven equivalent. Excluded "
                "original files are byte-preserved, not claimed compiled or migrated. Individual compiler "
                "repairs are provisional; final native evidence and independent semantic review are separate."
            )}
    if mode == "changes":
        current = snapshot.get("project_verification")
        if accepted and (
                not isinstance(current, dict) or current.get("mode") != "changes"
                or current.get("policy") != "changes-v1"
                or current.get("inspection_policy") != 2
                or current.get("baseline_sha256") != baseline.get("sha256")
                or current.get("normal_default_build") is not True):
            raise ValueError("accepted change-focused report requires matching current preservation coverage")
        return {
            "mode": mode, "policy": "changes-v1", "baseline_sha256": baseline.get("sha256"),
            "original_files": sorted(baseline.get("files", {})),
            "current_snapshot_coverage": current,
            "qualification": (
                "Change-focused preservation, not whole-project kernel verification. Original files, "
                "configuration and dependencies are frozen; submitted outputs and affected existing "
                "modules in the normal build or submitted import closure are inspected in their actual "
                "import contexts. Original declaration evidence "
                "is captured on demand from the immutable baseline. Untouched unrelated modules are "
                "preserved byte-for-byte, not claimed semantically audited. The normal project build "
                "and exact merged changes are checked separately from the critic's faithfulness judgment."
            ),
        }
    policy = baseline.get("verification_scope") or {}
    original = policy.get("original_modules", baseline.get("layout", {}).get("modules", {}))
    verified = policy.get("verification_modules", original)
    editable = policy.get("editable_modules", verified)
    readonly_verified = {path: module for path, module in verified.items() if path not in editable}
    byte_only = {path: module for path, module in original.items() if path not in verified}
    byte_only_files = sorted(path for path in baseline.get("files", {})
                             if path.endswith(".lean") and path not in verified)
    current = snapshot.get("project_verification")
    if accepted and mode == "libraries" and (
            not isinstance(current, dict) or current.get("mode") != mode
            or current.get("scope_sha256") != policy.get("sha256")
            or current.get("selected_libraries") != policy.get("selected_libraries")):
        raise ValueError("accepted library report requires matching current project verification coverage")
    return {
        "mode": mode,
        "policy_sha256": policy.get("sha256"),
        "selected_libraries": policy.get("selected_libraries", []),
        "original_verification_modules": verified,
        "original_editable_modules": editable,
        "original_readonly_verified_modules": readonly_verified,
        "original_byte_only_auxiliary_modules": byte_only,
        "original_byte_only_auxiliary_files": byte_only_files,
        "current_snapshot_coverage": current,
        "qualification": (
            "Library-scoped verification, not whole-project verification. Machine-check coverage "
            "is limited to the selected libraries and their recorded project import closure; imported auxiliary "
            "modules remain read-only. Excluded auxiliary sources are preserved byte-for-byte, "
            "not claimed compiled or kernel-verified. New modules must remain inside the selected "
            "libraries; imports cannot expand the frozen original verification boundary. The "
            "recorded machine review separately states the checked revision and outcome."
            if mode == "libraries" else
            "All-project verification scope. Original modules are listed here; the exact current "
            "revision and verification outcome are recorded separately in machine_review."
        ),
    }


def completion_report(state: dict, *, accepted: bool = True) -> dict:
    """Describe exact recorded coverage; accepted reports require valid gate evidence."""
    return _representation_core.completion_report(
        _hooks, bump_contract, bump_state, 'bump', 'Bump', state, accepted=accepted,
    )


def persist_report(paths, *, accepted: bool = True) -> dict:
    """Publish an idempotent immutable report without recompiling or changing acceptance.

    Incomplete reports describe observed recorded state, not a currently verified
    or accepted source revision. Accepted reports are rechecked against current
    inputs under the same merge lock used by candidate integration.
    """
    return _representation_core.persist_report(_hooks, bump_contract, bump_state, 'bump', paths, accepted=accepted)


async def source_repair_turn(
    agent, roster, paths, issue_id: str, max_attempts: int | float,
    *, interrupt_event: asyncio.Event | None = None,
) -> dict:
    """Atomically claim one issue and run exactly one outer repair attempt."""
    from . import bump_runtime

    return await _representation_core.source_repair_turn(
        _hooks, bump_state, bump_runtime, build_bump_mcp, "bump",
        agent, roster, paths, issue_id, max_attempts, interrupt_event=interrupt_event, cleanup_error=SpawnCleanupError,
    )


async def run_source_repairs(roster, paths, max_attempts, issue_ids=None) -> dict:
    """Rotate the existing roster over requested open issues; never run model rounds."""
    return await _representation_core.run_source_repairs(
        _hooks, bump_state, roster, paths, max_attempts, issue_ids,
    )
