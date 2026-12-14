"""Use Forum events to control Bump workers during formalization. The command sets the phase order."""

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
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import MethodType as _MethodType

from rich.console import Console

from . import artifacts, library, bump_contract, bump_workspace as bump_jobs, bump_state
from . import bump_orchestrator as worktree
from . import bump_spec as bump_files, bump_representation
from .bump_spec import require_source_matches
from .forum import bump_server
from .bump_orchestrator import _preamble, load_prompt, stop_requested
from .bump_spawn import SpawnCleanupError, spawn
from .core import runtime as _runtime_core
from .core.workers import FormalWorkers
from .core.runtime import (_affected_tasks, _formal_task_assignments)


def _normalize_requirements_import():
    """Load the function that checks the requirements."""
    from .bump_spec import normalize_requirements, normalize_spec, normalize_informal_nodes
    return normalize_requirements, normalize_spec, normalize_informal_nodes


def _refs_import():
    """Get the function that reads the references."""
    from .bump_spec import _refs, PlanValidationError
    return _refs, PlanValidationError


_hooks = sys.modules[__name__]


_console = Console()
PIPELINE = "bump"


def configure_forum(paths, profile: str) -> None:
    bump_server.configure(paths.forum, paths.project_root, profile)


def forum_brief(paths, profile: str, author: str, task_id: str = "") -> str:
    if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
        return ""
    configure_forum(paths, profile)
    try:
        return bump_server.bump_brief(author, task_id=task_id)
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
    return await _runtime_core._cancel(_hooks, bump_jobs, agent, task, interrupt, reason, project_root)


def _agent_runtime_env(
    paths, state: dict, agent_name: str, *, task_id: str = "",
) -> dict[str, str]:
    """Give formalization workers isolated, disposable temporary space."""
    return _runtime_core._project_agent_runtime_env(
        'bump', paths, state, agent_name, task_id=task_id,
    )


def write_formalization_plan(paths, candidate: dict) -> Path:
    """Mechanically scaffold the source identities the semantic DAG must cover."""
    source_refs = candidate["source_refs"]
    plan = {
        "solution_candidate": candidate["candidate_id"],
        "solution_sha256": candidate["sha256"],
        "source_refs": source_refs,
    }
    state = bump_state.load_state(paths.forum)
    baseline = ((state["formalization"].get("contract") or {}).get("project_baseline")
                or state.get("project_baseline"))
    from .bump_migration import is_migration

    if baseline and is_migration(baseline):
        migration = baseline["migration"]
        plan["project_baseline"] = {
            key: deepcopy(baseline[key])
            for key in (
                "sha256", "version", "policy", "project_scope",
                "branch", "head", "target_scope", "scope",
            )
            if key in baseline
        }
        plan["project_baseline"]["migration"] = {
            **{
                key: deepcopy(migration[key])
                for key in (
                    "version", "policy", "run_id",
                    "source_root", "original_root", "target_root",
                    "original_commit", "target_version",
                    "dependency_pins", "scope", "selected_modules",
                    "excluded_files", "index_ref",
                )
                if key in migration
            },
            "original_index": deepcopy(migration["original_index"]),
        }
        plan["project_baseline"]["protected_modules"] = sorted(
            set(baseline["layout"]["modules"].values())
        )
    elif baseline:
        # Full expression/proof-body evidence remains in controller state. The
        # chunker needs the target signatures, not every existing proof AST.
        available = set(baseline["scope"]["existing_targets"])
        if not baseline["scope"].get("bound"):
            available = set(baseline["project_axioms"]) | set(baseline["project_sorries"])
        if "verification_scope" in baseline:
            editable = set(baseline["verification_scope"]["editable_modules"].values())
            available = {name for name in available
                         if baseline["declarations"][name]["module"] in editable}
        plan["project_baseline"] = {
            key: deepcopy(baseline[key]) for key in (
                "sha256", "version", "policy", "project_scope", "branch", "head",
                "target_scope", "scope", "verification_scope") if key in baseline}
        plan["project_baseline"]["existing_incomplete_declarations"] = {
            name: {key: deepcopy(baseline["declarations"][name].get(key))
                   for key in ("module", "target_kind", "type", "level_params")}
            for name in sorted(available)}
        plan["project_baseline"]["protected_modules"] = sorted(set(baseline["layout"]["modules"].values()))
        if baseline.get("policy") == "changes-v1":
            plan["project_baseline"]["preservation_policy"] = (
                "Original files/configuration/dependencies are frozen. No whole-project native inventory "
                "was taken: an empty existing_incomplete_declarations map is not evidence of no holes. "
                "Read relevant source files, propose exact existing targets and output modules, and let "
                "the controller inspect original target contexts on demand. Unrelated old holes and "
                "optional sibling libraries are not task obligations. New results must not rely on "
                "unproved assumptions. Preserve existing commands outside authorized edits."
            )
    replan = state.get("replan") or {}
    if replan:
        previous = replan.get("previous_formalization") or {}
        plan["replan"] = {
            "request": replan.get("request"), "previous_tasks": replan.get("previous_tasks", {}),
            "previous_formalization": {"spec": previous.get("spec"),
                                       "requirements": previous.get("requirements", [])},
        }
    plan["source_issues"] = {
        key: {field: row.get(field) for field in (
            "issue_id", "anchor_ids", "task_ids", "description", "status", "repair_ids",
            "source_candidate", "source_sha256", "reason",
        )}
        for key, row in state.get("source_issues", {}).items()
    }
    plan["source_repairs"] = state.get("source_repairs", {})
    path = paths.forum / "formalization-plan.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n")
    return path


def validate_formalization_dag(paths, expected_solution_sha: str) -> dict:
    """Validate the semantic chunker's DAG and its binding to supplied source bytes."""
    dag_path = paths.forum / "dag.json"
    try:
        dag = json.loads(dag_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("chunking did not produce a readable Bump dag.json") from exc
    return normalize_chunking_dag(dag, plan=_read_chunking_plan(paths),
                                  expected_solution_sha=expected_solution_sha)


def _read_chunking_plan(paths) -> dict:
    try:
        return json.loads((paths.forum / "formalization-plan.json").read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("chunking requires a readable formalization-plan.json") from exc


def normalize_chunking_dag(dag: dict, *, plan: dict, expected_solution_sha: str) -> dict:
    """Normalize an in-memory snapshot; never reread an agent's editable draft."""
    return _runtime_core.project_normalize_chunking_dag(
        _hooks, dag, plan=plan, expected_solution_sha=expected_solution_sha,
    )


def seed_chunking_draft(state: dict) -> dict | None:
    """Replans contain only mutable fields; source obligations stay controller-owned."""
    return _runtime_core.seed_chunking_draft(bump_state, state)


def assemble_chunking_draft(state: dict, draft: dict) -> dict:
    from .bump_spec import PlanValidationError, _object
    return _runtime_core.project_assemble_chunking_draft(PlanValidationError, _object, state, draft)


MAX_CHUNKING_DRAFT_BYTES = 4 * 1024 * 1024


def read_chunking_draft(path: Path) -> bytes:
    """Read one bounded regular-file snapshot, never follow draft/parent symlinks."""
    from .bump_spec import PlanValidationError
    return _runtime_core.read_chunking_draft(_hooks, PlanValidationError, path)


def prepare_chunking_draft(paths, state: dict, payload: bytes) -> tuple[dict, dict]:
    """All editable-plan checks, using the bound environment as read-only context.

    Live environment validation remains a controller infrastructure check, not
    an instruction for the model to rewrite its DAG or run Lean builds.
    """
    from .bump_spec import PlanValidationError
    return _runtime_core.project_prepare_chunking_draft(
        _hooks, PlanValidationError, bump_contract, bump_state, paths, state, payload,
    )


def chunking_diagnostic(exc: ValueError) -> dict:
    from .bump_spec import PlanValidationError
    return _runtime_core.chunking_diagnostic(PlanValidationError, exc)


def validate_chunking_draft(paths, draft_path: Path) -> dict:
    """Read-only preflight; neither acceptance nor attempt bookkeeping."""
    return _runtime_core.validate_chunking_draft(_hooks, bump_state, paths, draft_path)


def _git(project: Path, *args: str) -> subprocess.CompletedProcess:
    return _runtime_core._git(bump_jobs, project, *args)


_tracked_tree_matches = _MethodType(_runtime_core._tracked_tree_matches, _hooks)


_owned_application = _MethodType(_runtime_core._owned_application, _hooks)


def _rollback(root: Path, before: str, *, receipt: dict | None = None) -> subprocess.CompletedProcess:
    """Undo only the exact controller-applied index; never reset an unknown HEAD."""
    return _runtime_core._project_rollback(_hooks, bump_jobs, root, before, receipt=receipt)


def _preview_candidate_tree(root: Path, before: str, patch: str, task_id: str) -> subprocess.CompletedProcess:
    """Resolve three-way conflicts against an isolated index, never main's files."""
    return _runtime_core._preview_candidate_tree(bump_jobs, 'bump', root, before, patch, task_id)


def _formal_worktree(project_root: Path, author: str) -> Path:
    """Reuse an owned registered tree; never let generic creation erase old work."""
    return _runtime_core._formal_worktree(_hooks, 'bump', project_root, author)


def _merge_lock(project_root: Path):
    return _runtime_core._merge_lock(bump_jobs, project_root)


def _review_new_declaration(project_root: Path, task: dict, diff: str, *,
                            contract: dict | None = None,
                            formal_tasks: list[dict] | None = None,
                            layout: dict | None = None, environment: dict | None = None,
                            timings: dict | None = None, candidate: dict | None = None) -> dict:
    return _runtime_core._review_new_declaration(
        bump_contract, project_root, task, diff, contract=contract, formal_tasks=formal_tasks,
        layout=layout, environment=environment, timings=timings, candidate=candidate,
    )


def _candidate_preflight(state: dict, candidate: dict) -> list[dict]:
    return _runtime_core._candidate_preflight(bump_state, state, candidate)


_checked_tree = _MethodType(_runtime_core._checked_tree, _hooks)


def _pinned_inputs_import():
    """Get the function that checks the original project inputs."""
    from .bump_project import require_pinned_inputs
    return require_pinned_inputs


def _use_provisional_review(contract: dict) -> bool:
    """Permit a provisional review only for a migration."""
    from .bump_migration import is_migration
    return is_migration(contract)


def _review_provisional_candidate(root, contract, task, candidate, current, build, layout) -> dict:
    """Check one repair while other declarations can still have errors."""
    from .bump_migration import verify_candidate
    return verify_candidate(
        root, contract, task, candidate,
        formal_tasks=list(current["formal_tasks"].values()), build=build, layout=layout,
    )


def _provisional_receipt(build: dict) -> dict:
    """Keep the build result for the next check of the migration."""
    return {"_migration_build": build}


def _check_task_identities(current: dict) -> None:
    """Check the task identities before Git access and outside the rollback handler."""
    from .bump_migration import require_task_identities
    require_task_identities(current)


def _apply_formal_candidate(paths, candidate: dict, task: dict, *, timings: dict | None = None,
                            rollback_receipt: dict | None = None) -> dict:
    """Check the candidate and commit only a verified change to the project."""
    return _runtime_core._apply_candidate(
        _hooks, bump_contract, bump_files, bump_jobs, bump_state,
        "bump", paths, candidate, task, timings=timings, project=True, rollback_receipt=rollback_receipt,
        use_provisional_review=_use_provisional_review,
    )


def _integrate_checked(paths, candidate: dict, task: dict) -> dict:
    """Integrate a candidate and record the elapsed time."""
    return _runtime_core._integrate_candidate(
        _hooks, bump_contract, bump_jobs, bump_state,
        "bump", paths, candidate, task, project=True, check_state=_check_task_identities,
    )


def _integrate_formal_candidate(paths, candidate: dict, task: dict) -> dict:
    """Apply one candidate under the merge lock (also useful for integration tests)."""
    with _merge_lock(paths.project_root):
        return _integrate_checked(paths, candidate, task)


def _integrate_and_record(paths, candidate: dict, task: dict, cancel_event: Event | None = None) -> dict:
    """Serialize Git integration AND state publication under the same lock."""
    def record(result: dict) -> dict:
        migration_build = result.pop("_migration_build", None)
        if result.get("cancelled") and bump_state.pending_replan(bump_state.load_state(paths.forum)):
            bump_state.defer_formal_merge(paths.forum, candidate["candidate_id"], reason=result["error"])
            return {**result, "deferred": True}
        bump_state.finish_formal_merge(
            paths.forum, candidate["candidate_id"], success=bool(result.get("ok")),
            main_sha=result.get("main_sha", ""), error=result.get("error", ""),
            build=result.get("build"), verification=result.get("verification"),
            failure_kind=result.get("failure_kind", ""),
            failure_main_sha=result.get("failure_main_sha", ""),
            blockers=result.get("blockers"), failure_context=result.get("failure_context"),
        )
        if result.get("ok"):
            from .bump_migration import is_migration
            current = bump_state.load_state(paths.forum)
            if is_migration(current["formalization"].get("contract") or {}):
                from .bump_bootstrap import refresh
                refresh(paths, build=migration_build)
        return result

    with bump_jobs.cancellation_scope(cancel_event):
        try:
            with _merge_lock(paths.project_root):
                try:
                    result = _integrate_checked(paths, candidate, task)
                except bump_jobs.JobCancelled as exc:
                    result = {"ok": False, "cancelled": True, "error": str(exc)}
                return record(result)
        except bump_jobs.JobCancelled as exc:
            # Cancellation before acquiring the lock made no source mutation.
            return record({"ok": False, "cancelled": True, "error": str(exc)})


def _blocker_recovery_context(blockers: list[dict]) -> str:
    """Bound launch memory; full diagnostics live in the task/detail artifacts."""
    return _runtime_core._blocker_recovery_context('bump', blockers)


_manifest_repair_scope = _MethodType(_runtime_core._manifest_repair_scope, _hooks)


def _manifest_repair_pending_candidate(state: dict, repair: dict) -> bool:
    return _runtime_core._manifest_repair_pending_candidate(_hooks, bump_state, state, repair)


_select_manifest_repairs = _MethodType(_runtime_core._select_manifest_repairs, _hooks)


def _manifest_repair_prompt(repair: dict) -> str:
    return _runtime_core._manifest_repair_prompt(_hooks, 'bump', repair)


def _critic_repair_prompt(paths, state: dict, task_id: str, *, feedback: dict | None = None) -> str:
    """Deliver exact historical semantic feedback independently of the bounded brief."""
    return _runtime_core._critic_repair_prompt(
        _hooks, bump_state, 'bump', paths, state, task_id, feedback=feedback,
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
    return _runtime_core._rejection_recovery_prompt(_hooks, bump_state, state, author, task_id)


def _formal_launch_retry_key(state: dict, author: str, task_id: str, previous_task: str) -> str:
    """Retry preserved work only when its task, assignment, or accepted base changes."""
    return _runtime_core._formal_launch_retry_key(
        bump_server, bump_state, state, author, task_id, previous_task,
    )


def recover_interrupted_formal_merges(paths) -> None:
    """Reopen clean interrupted merges; never discard ambiguous main changes."""
    return _runtime_core.recover_interrupted_formal_merges(_hooks, bump_state, paths)


def _repair_tools():
    """Load the repair functions when a worker needs them."""
    from .bump_representation import repair_attempt_limit, source_repair_turn
    return repair_attempt_limit, source_repair_turn


async def run_formalizing_runtime(roster, paths, mcp: dict, base_prompt: str) -> dict:
    """Start workers for available tasks. Use Forum events to check their submissions."""
    if stop_requested(paths.project_root):
        return bump_state.load_state(paths.forum)
    state = bump_state.load_state(paths.forum)
    from .bump_migration import require_task_identities
    require_task_identities(state)
    require_source_matches(paths, state)
    configure_forum(paths, "formalizing")
    workers = FormalWorkers(
        _hooks, "bump", bump_state, bump_server, bump_representation,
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
            except SpawnCleanupError:
                # Unclosed execution is infrastructure failure, not ordinary
                # provider exhaustion or a mathematical repair rejection.
                raise
            except Exception as exc:
                _console.print(f"[red]worker {name} failed: {exc!r}[/red]")
            workers.finish_worker(name, result, ended_normally)

    def retire_siblings(finished: dict) -> None:
        """Stop work on other declarations that the same migration repair completed."""
        current = bump_state.load_state(paths.forum)
        from .bump_migration import is_migration
        if is_migration(current["formalization"].get("contract") or {}):
            # A repair can also clear a sibling's diagnostic. Use
            # the same inherited stop-and-preserve handoff for its
            # worker; do not let it submit obsolete private work.
            for task_id, task in current["formal_tasks"].items():
                if task_id != finished["task_id"] and task.get("status") == "complete":
                    workers.retire_completed_task(task_id)

    return await workers.run_round(
        collect_finished, bump_jobs, retire_siblings=retire_siblings, cleanup_error_type=SpawnCleanupError,
    )


def checkpoint_replan_worktrees(paths, assignments: dict, affected: set[str]) -> dict:
    """Preserve known obsolete work by commit/ref before a controller may refresh it."""
    return _runtime_core.checkpoint_replan_worktrees(
        _hooks, bump_server, 'bump', paths, assignments, affected,
    )


def refresh_replanned_worktrees(paths, assignments: dict, state: dict) -> dict:
    """Refresh only stopped, explicitly known assignments whose task revision changed."""
    return _runtime_core.refresh_replanned_worktrees(
        _hooks, bump_server, bump_state, paths, assignments, state,
    )
