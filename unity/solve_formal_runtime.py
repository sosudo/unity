"""Use Forum events to control Solve workers during formalization. The command sets the phase
order.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import MethodType as _MethodType

from rich.console import Console

from . import artifacts, library, solve_contract, solve_workspace as solve_jobs, solve_state, worktree
from . import solve_spec as solve_files, solve_representation
from .solve_spec import require_source_matches
from .forum import solve_server
from .solve_formal_orchestrator import _preamble, load_prompt, stop_requested
from .solve_formal_spawn import spawn
from .core import runtime as _runtime_core
from .core.workers import FormalWorkers
from .core.runtime import (_affected_tasks, _formal_task_assignments)


def _normalize_requirements_import():
    """Load the function that checks the requirements."""
    from .solve_spec import normalize_requirements, normalize_spec, normalize_informal_nodes
    return normalize_requirements, normalize_spec, normalize_informal_nodes


_hooks = sys.modules[__name__]


_console = Console()
PIPELINE = "solve"


def configure_forum(paths, profile: str) -> None:
    solve_server.configure(paths.forum, paths.project_root, profile)


def forum_brief(paths, profile: str, author: str, task_id: str = "") -> str:
    if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
        return ""
    configure_forum(paths, profile)
    try:
        return solve_server.solve_brief(author, task_id=task_id)
    except Exception:
        return ""


_CANCEL_GRACE_SECONDS = 20.0
_CANCEL_HARD_SECONDS = 10.0


async def _cancel(
    agent,
    task: asyncio.Task,
    interrupt: asyncio.Event,
    reason: str,
    project_root: Path | None = None,
) -> None:
    return await _runtime_core._cancel(_hooks, solve_jobs, agent, task, interrupt, reason, project_root)


def _agent_runtime_env(
    paths, state: dict, agent_name: str, *, task_id: str = "",
) -> dict[str, str]:
    """Give autoformalization workers isolated, disposable temporary space."""
    return _runtime_core._source_agent_runtime_env(
        'solve', paths, state, agent_name, task_id=task_id,
    )


def write_formalization_plan(paths, candidate: dict) -> Path:
    """Mechanically scaffold the source identities the semantic DAG must cover."""
    return _runtime_core.write_formalization_plan(solve_state, paths, candidate)


def validate_formalization_dag(paths, expected_solution_sha: str) -> dict:
    """Validate the semantic chunker's DAG and its binding to supplied source bytes."""
    return _runtime_core.source_validate_formalization_dag(_hooks, paths, expected_solution_sha)


def _read_chunking_plan(paths) -> dict:
    try:
        return json.loads((paths.unity / "formalization-plan.json").read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("chunking requires a readable formalization-plan.json") from exc


def normalize_chunking_dag(dag: dict, *, plan: dict, expected_solution_sha: str) -> dict:
    """Normalize an in-memory snapshot; never reread an agent's editable draft."""
    return _runtime_core.source_normalize_chunking_dag(
        _hooks, dag, plan=plan, expected_solution_sha=expected_solution_sha,
    )


def seed_chunking_draft(state: dict) -> dict | None:
    """Replans contain only mutable fields; source obligations stay controller-owned."""
    return _runtime_core.seed_chunking_draft(solve_state, state)


def assemble_chunking_draft(state: dict, draft: dict) -> dict:
    from .solve_spec import PlanValidationError, _object
    return _runtime_core.source_assemble_chunking_draft(PlanValidationError, _object, state, draft)


MAX_CHUNKING_DRAFT_BYTES = 4 * 1024 * 1024


def read_chunking_draft(path: Path) -> bytes:
    """Read one bounded regular-file snapshot, never follow draft/parent symlinks."""
    from .solve_spec import PlanValidationError
    return _runtime_core.read_chunking_draft(_hooks, PlanValidationError, path)


def prepare_chunking_draft(paths, state: dict, payload: bytes) -> tuple[dict, dict]:
    """All editable-plan checks, using the bound environment as read-only context.

    Live environment validation remains a controller infrastructure check, not
    an instruction for the model to rewrite its DAG or run Lean builds.
    """
    from .solve_spec import PlanValidationError
    try:
        draft = json.loads(payload)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise PlanValidationError("draft", str(exc), code="invalid_json") from exc
    source = solve_state.formal_source(state)
    plan = {**source, "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"]}
    dag = normalize_chunking_dag(assemble_chunking_draft(state, draft), plan=plan,
                                 expected_solution_sha=source["sha256"])
    main_sha = state["formalization"]["main_sha"]
    environment = (state["formalization"].get("contract") or {}).get("environment", {})
    contract = solve_contract.prepare_source_contract(
        paths, dag, state=state, environment=environment, main_sha=main_sha)
    solve_state.prepare_informal_plan(state, dag, main_sha=main_sha, contract=contract)
    return dag, contract


def chunking_diagnostic(exc: ValueError) -> dict:
    from .solve_spec import PlanValidationError
    return _runtime_core.chunking_diagnostic(PlanValidationError, exc)


def validate_chunking_draft(paths, draft_path: Path) -> dict:
    """Read-only preflight; neither acceptance nor attempt bookkeeping."""
    return _runtime_core.validate_chunking_draft(_hooks, solve_state, paths, draft_path)


def _git(project: Path, *args: str) -> subprocess.CompletedProcess:
    return _runtime_core._git(solve_jobs, project, *args)


def _rollback(root: Path, before: str) -> subprocess.CompletedProcess:
    return _runtime_core._source_rollback(_hooks, solve_jobs, root, before)


def _formal_worktree(project_root: Path, author: str) -> Path:
    """Reuse an owned registered tree; never let generic creation erase old work."""
    return _runtime_core._formal_worktree(_hooks, 'solve', project_root, author)


def _merge_lock(project_root: Path):
    return _runtime_core._merge_lock(solve_jobs, project_root)


def _review_new_declaration(project_root: Path, task: dict, diff: str, *,
                            contract: dict | None = None,
                            formal_tasks: list[dict] | None = None,
                            layout: dict | None = None, environment: dict | None = None,
                            timings: dict | None = None, candidate: dict | None = None) -> dict:
    return _runtime_core._review_new_declaration(
        solve_contract, project_root, task, diff, contract=contract, formal_tasks=formal_tasks,
        layout=layout, environment=environment, timings=timings, candidate=candidate,
    )


def _candidate_preflight(state: dict, candidate: dict) -> list[dict]:
    return _runtime_core._candidate_preflight(solve_state, state, candidate)


_checked_tree = _MethodType(_runtime_core._checked_tree, _hooks)


def _apply_formal_candidate(paths, candidate: dict, task: dict, *, timings: dict | None = None) -> dict:
    """Verify an immutable candidate; commit only if its integration changes main."""
    return _runtime_core._apply_formal_candidate(
        _hooks, solve_contract, solve_files, solve_jobs, solve_state, 'solve', paths, candidate, task,
        timings=timings,
    )


def _integrate_checked(paths, candidate: dict, task: dict) -> dict:
    return _runtime_core._integrate_checked(
        _hooks, solve_contract, solve_jobs, solve_state, 'solve', paths, candidate, task,
    )


def _integrate_formal_candidate(paths, candidate: dict, task: dict) -> dict:
    """Apply one candidate under the merge lock (also useful for integration tests)."""
    with _merge_lock(paths.project_root):
        return _integrate_checked(paths, candidate, task)


def _integrate_and_record(paths, candidate: dict, task: dict, cancel_event: Event | None = None) -> dict:
    """Serialize Git integration AND state publication under the same lock."""
    return _runtime_core._integrate_and_record(
        _hooks, solve_jobs, solve_state, paths, candidate, task, cancel_event,
    )


def _blocker_recovery_context(blockers: list[dict]) -> str:
    """Bound launch memory; full diagnostics live in the task/detail artifacts."""
    return _runtime_core._blocker_recovery_context('solve', blockers)


_manifest_repair_scope = _MethodType(_runtime_core._manifest_repair_scope, _hooks)


def _manifest_repair_pending_candidate(state: dict, repair: dict) -> bool:
    return _runtime_core._manifest_repair_pending_candidate(_hooks, solve_state, state, repair)


_select_manifest_repairs = _MethodType(_runtime_core._select_manifest_repairs, _hooks)


def _manifest_repair_prompt(repair: dict) -> str:
    return (
        f"MANIFEST REPAIR {repair['repair_id']}: you are the focused repair worker for "
        f"task `{repair['task_id']}`. Preserve existing Lean declarations, dependent proofs, "
        "and private work. Read solve_task and the exact blockers below. If the adopted "
        "output manifest must change, use refine_chunks with reopen_representations once; "
        "do not repeatedly submit the changed manifest against the old representation. "
        "After a refinement refresh the task and strategy generation before submitting. "
        "Reuse existing proof bytes and submit unchanged complete work when appropriate; "
        "Correct Lean declarations or proofs when required, but do not rewrite accepted mathematics "
        "or bypass fresh verification and review. "
        "If blocked, publish the precise blocker and yield_task.\n"
        + _blocker_recovery_context(repair.get("blockers", []))
    )


def _compose_formal_task_prompt(*, recovery: str, resume: str, followup: str,
                               normal: str, representation: str, repair: dict | None = None) -> str:
    # Current rejection recovery suppresses opportunistic submission nudges.
    # Dedicated manifest instructions survive either path, without implying success.
    return "\n".join(part for part in (
        _manifest_repair_prompt(repair) if repair else "",
        recovery or resume, normal if recovery else followup or normal, representation,
    ) if part)


def _rejection_recovery_prompt(state: dict, author: str, task_id: str) -> str:
    """A current rejection takes priority over opportunistic submission nudges."""
    return _runtime_core._rejection_recovery_prompt(_hooks, solve_state, state, author, task_id)


def _formal_launch_retry_key(state: dict, author: str, task_id: str, previous_task: str) -> str:
    """Retry preserved work only when its task, assignment, or accepted base changes."""
    return _runtime_core._formal_launch_retry_key(
        solve_server, solve_state, state, author, task_id, previous_task,
    )


def recover_interrupted_formal_merges(paths) -> None:
    """Reopen clean interrupted merges; never discard ambiguous main changes."""
    return _runtime_core.recover_interrupted_formal_merges(_hooks, solve_state, paths)


def _repair_tools():
    """Load the repair functions when a worker needs them."""
    from .solve_representation import repair_attempt_limit, source_repair_turn
    return repair_attempt_limit, source_repair_turn


async def run_formalizing_runtime(roster, paths, mcp: dict, base_prompt: str) -> dict:
    """Start workers for available tasks. Use Forum events to check their submissions."""
    if stop_requested(paths.project_root):
        return solve_state.load_state(paths.forum)
    configure_forum(paths, "formalizing")
    state = solve_state.load_state(paths.forum)
    require_source_matches(paths, state)
    workers = FormalWorkers(
        _hooks, "solve", solve_state, solve_server, solve_representation,
        roster, paths, mcp, base_prompt,
    )
    tasks = workers.tasks

    def collect_finished() -> None:
        """Check each worker result and report its exit to the controller."""
        for name, running in list(tasks.items()):
            if not running.done() or name in workers.stopping:
                continue
            result = None
            ended_normally = False
            try:
                result = running.result()
                ended_normally = True
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                _console.print(f"[red]worker {name} failed: {exc!r}[/red]")
            workers.finish_worker(name, result, ended_normally)

    return await workers.run_round(collect_finished, solve_jobs)


def checkpoint_replan_worktrees(paths, assignments: dict, affected: set[str]) -> dict:
    """Preserve known obsolete work by commit/ref before a controller may refresh it."""
    return _runtime_core.checkpoint_replan_worktrees(
        _hooks, solve_server, 'solve', paths, assignments, affected,
    )


def refresh_replanned_worktrees(paths, assignments: dict, state: dict) -> dict:
    """Refresh only stopped, explicitly known assignments whose task revision changed."""
    return _runtime_core.refresh_replanned_worktrees(
        _hooks, solve_server, solve_state, paths, assignments, state,
    )
