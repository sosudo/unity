"""Use Forum events to control Autoformalize workers during formalization. The command sets the
phase order.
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

from . import (
    artifacts, library, autoformalize_contract, autoformalize_workspace as autoformalize_jobs,
    autoformalize_state, worktree,
)
from . import autoformalize_spec as autoformalize_files, autoformalize_representation
from .autoformalize_spec import require_source_matches
from .forum import autoformalize_server
from .autoformalize_orchestrator import _preamble, load_prompt, stop_requested
from .autoformalize_spawn import spawn
from .core import runtime as _runtime_core
from .core.workers import FormalWorkers
from .core.runtime import (_affected_tasks, _formal_task_assignments)


def _normalize_requirements_import():
    """Load the function that checks the requirements."""
    from .autoformalize_spec import normalize_requirements, normalize_spec, normalize_informal_nodes
    return normalize_requirements, normalize_spec, normalize_informal_nodes


_hooks = sys.modules[__name__]


_console = Console()
PIPELINE = "autoformalize"


def configure_forum(paths, profile: str) -> None:
    autoformalize_server.configure(paths.forum, paths.project_root, profile)


def forum_brief(paths, profile: str, author: str, task_id: str = "") -> str:
    if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
        return ""
    configure_forum(paths, profile)
    try:
        return autoformalize_server.autoformalize_brief(author, task_id=task_id)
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
    return await _runtime_core._cancel(
        _hooks, autoformalize_jobs, agent, task, interrupt, reason, project_root,
    )


def _agent_runtime_env(
    paths, state: dict, agent_name: str, *, task_id: str = "",
) -> dict[str, str]:
    """Give autoformalization workers isolated, disposable temporary space."""
    return _runtime_core._source_agent_runtime_env(
        'autoformalize', paths, state, agent_name, task_id=task_id,
    )


def write_formalization_plan(paths, candidate: dict) -> Path:
    """Mechanically scaffold the source identities the semantic DAG must cover."""
    return _runtime_core.write_formalization_plan(autoformalize_state, paths, candidate)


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
    return _runtime_core.seed_chunking_draft(autoformalize_state, state)


def assemble_chunking_draft(state: dict, draft: dict) -> dict:
    from .autoformalize_spec import PlanValidationError, _object
    return _runtime_core.source_assemble_chunking_draft(PlanValidationError, _object, state, draft)


MAX_CHUNKING_DRAFT_BYTES = 4 * 1024 * 1024


def read_chunking_draft(path: Path) -> bytes:
    """Read one bounded regular-file snapshot, never follow draft/parent symlinks."""
    from .autoformalize_spec import PlanValidationError
    return _runtime_core.read_chunking_draft(_hooks, PlanValidationError, path)


def prepare_chunking_draft(paths, state: dict, payload: bytes) -> tuple[dict, dict]:
    """All editable-plan checks, using the bound environment as read-only context.

    Live environment validation remains a controller infrastructure check, not
    an instruction for the model to rewrite its DAG or run Lean builds.
    """
    from .autoformalize_spec import PlanValidationError
    try:
        draft = json.loads(payload)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise PlanValidationError("draft", str(exc), code="invalid_json") from exc
    source = autoformalize_state.formal_source(state)
    plan = {**source, "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"]}
    dag = normalize_chunking_dag(assemble_chunking_draft(state, draft), plan=plan,
                                 expected_solution_sha=source["sha256"])
    main_sha = state["formalization"]["main_sha"]
    environment = (state["formalization"].get("contract") or {}).get("environment", {})
    contract = autoformalize_contract.prepare_source_contract(
        paths, dag, state=state, environment=environment, main_sha=main_sha)
    autoformalize_state.prepare_informal_plan(state, dag, main_sha=main_sha, contract=contract)
    return dag, contract


def chunking_diagnostic(exc: ValueError) -> dict:
    from .autoformalize_spec import PlanValidationError
    return _runtime_core.chunking_diagnostic(PlanValidationError, exc)


def validate_chunking_draft(paths, draft_path: Path) -> dict:
    """Read-only preflight; neither acceptance nor attempt bookkeeping."""
    return _runtime_core.validate_chunking_draft(_hooks, autoformalize_state, paths, draft_path)


def _git(project: Path, *args: str) -> subprocess.CompletedProcess:
    return _runtime_core._git(autoformalize_jobs, project, *args)


def _rollback(root: Path, before: str) -> subprocess.CompletedProcess:
    return _runtime_core._source_rollback(_hooks, autoformalize_jobs, root, before)


def _formal_worktree(project_root: Path, author: str) -> Path:
    """Reuse an owned registered tree; never let generic creation erase old work."""
    return _runtime_core._formal_worktree(_hooks, 'autoformalize', project_root, author)


def _merge_lock(project_root: Path):
    return _runtime_core._merge_lock(autoformalize_jobs, project_root)


def _review_new_declaration(project_root: Path, task: dict, diff: str, *,
                            contract: dict | None = None,
                            formal_tasks: list[dict] | None = None,
                            layout: dict | None = None, environment: dict | None = None,
                            timings: dict | None = None, candidate: dict | None = None) -> dict:
    return _runtime_core._review_new_declaration(
        autoformalize_contract, project_root, task, diff, contract=contract, formal_tasks=formal_tasks,
        layout=layout, environment=environment, timings=timings, candidate=candidate,
    )


def _candidate_preflight(state: dict, candidate: dict) -> list[dict]:
    return _runtime_core._candidate_preflight(autoformalize_state, state, candidate)


_checked_tree = _MethodType(_runtime_core._checked_tree, _hooks)


def _apply_formal_candidate(paths, candidate: dict, task: dict, *, timings: dict | None = None) -> dict:
    """Verify an immutable candidate; commit only if its integration changes main."""
    return _runtime_core._apply_formal_candidate(
        _hooks, autoformalize_contract, autoformalize_files, autoformalize_jobs, autoformalize_state,
        'autoformalize', paths, candidate, task, timings=timings,
    )


def _integrate_checked(paths, candidate: dict, task: dict) -> dict:
    return _runtime_core._integrate_checked(
        _hooks, autoformalize_contract, autoformalize_jobs, autoformalize_state, 'autoformalize', paths,
        candidate, task,
    )


def _integrate_formal_candidate(paths, candidate: dict, task: dict) -> dict:
    """Apply one candidate under the merge lock (also useful for integration tests)."""
    with _merge_lock(paths.project_root):
        return _integrate_checked(paths, candidate, task)


def _integrate_and_record(paths, candidate: dict, task: dict, cancel_event: Event | None = None) -> dict:
    """Serialize Git integration AND state publication under the same lock."""
    return _runtime_core._integrate_and_record(
        _hooks, autoformalize_jobs, autoformalize_state, paths, candidate, task, cancel_event,
    )


def _blocker_recovery_context(blockers: list[dict]) -> str:
    """Bound launch memory; full diagnostics live in the task/detail artifacts."""
    return _runtime_core._blocker_recovery_context('autoformalize', blockers)


_manifest_repair_scope = _MethodType(_runtime_core._manifest_repair_scope, _hooks)


def _manifest_repair_pending_candidate(state: dict, repair: dict) -> bool:
    return _runtime_core._manifest_repair_pending_candidate(_hooks, autoformalize_state, state, repair)


_select_manifest_repairs = _MethodType(_runtime_core._select_manifest_repairs, _hooks)


def _manifest_repair_prompt(repair: dict) -> str:
    return _runtime_core._manifest_repair_prompt(_hooks, 'autoformalize', repair)


def _critic_repair_prompt(paths, state: dict, task_id: str, *, feedback: dict | None = None) -> str:
    """Deliver exact historical semantic feedback independently of the bounded brief."""
    return _runtime_core._critic_repair_prompt(
        _hooks, autoformalize_state, 'autoformalize', paths, state, task_id, feedback=feedback,
    )


def _compose_formal_task_prompt(*, recovery: str, resume: str, followup: str,
                               normal: str, representation: str, repair: dict | None = None,
                               critic_repair: str = "", direct_critic_repair: bool = False,
                               work_context: str = "") -> str:
    # Direct semantic failures and mechanical rejection recovery take precedence
    # over opportunistic submission nudges; upstream guidance does not reassign work.
    recovering = bool(recovery) or direct_critic_repair
    return "\n".join(part for part in (
        _manifest_repair_prompt(repair) if repair else "",
        recovery, critic_repair, work_context, "" if recovering else resume,
        normal if recovering else followup or normal, representation,
    ) if part)


def _rejection_recovery_prompt(state: dict, author: str, task_id: str) -> str:
    """A current rejection takes priority over opportunistic submission nudges."""
    return _runtime_core._rejection_recovery_prompt(_hooks, autoformalize_state, state, author, task_id)


def _formal_launch_retry_key(state: dict, author: str, task_id: str, previous_task: str) -> str:
    """Retry preserved work only when its task, assignment, or accepted base changes."""
    return _runtime_core._formal_launch_retry_key(
        autoformalize_server, autoformalize_state, state, author, task_id, previous_task,
    )


def recover_interrupted_formal_merges(paths) -> None:
    """Reopen clean interrupted merges; never discard ambiguous main changes."""
    return _runtime_core.recover_interrupted_formal_merges(_hooks, autoformalize_state, paths)


def _repair_tools():
    """Load the repair functions when a worker needs them."""
    from .autoformalize_representation import repair_attempt_limit, source_repair_turn
    return repair_attempt_limit, source_repair_turn


async def run_formalizing_runtime(roster, paths, mcp: dict, base_prompt: str) -> dict:
    """Start workers for available tasks. Use Forum events to check their submissions."""
    if stop_requested(paths.project_root):
        return autoformalize_state.load_state(paths.forum)
    configure_forum(paths, "formalizing")
    state = autoformalize_state.load_state(paths.forum)
    require_source_matches(paths, state)
    workers = FormalWorkers(
        _hooks, "autoformalize", autoformalize_state, autoformalize_server, autoformalize_representation,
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

    return await workers.run_round(collect_finished, autoformalize_jobs)


def checkpoint_replan_worktrees(paths, assignments: dict, affected: set[str]) -> dict:
    """Preserve known obsolete work by commit/ref before a controller may refresh it."""
    return _runtime_core.checkpoint_replan_worktrees(
        _hooks, autoformalize_server, 'autoformalize', paths, assignments, affected,
    )


def refresh_replanned_worktrees(paths, assignments: dict, state: dict) -> dict:
    """Refresh only stopped, explicitly known assignments whose task revision changed."""
    return _runtime_core.refresh_replanned_worktrees(
        _hooks, autoformalize_server, autoformalize_state, paths, assignments, state,
    )
