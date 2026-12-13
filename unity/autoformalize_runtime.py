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

from rich.console import Console

from . import artifacts, library, autoformalize_contract, autoformalize_jobs, autoformalize_state, worktree
from . import autoformalize_files, autoformalize_representation
from .autoformalize_input import require_source_matches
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


def _checked_tree(root: Path, revision: str | None = None) -> str:
    """Read a committed or index tree, failing closed on Git errors."""
    return _runtime_core._checked_tree(_hooks, root, revision)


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


def _manifest_repair_scope(state: dict, repair: dict) -> set[str]:
    """Pause only the repaired outputs and their declared dependent work."""
    return _runtime_core._manifest_repair_scope(_hooks, state, repair)


def _manifest_repair_pending_candidate(state: dict, repair: dict) -> bool:
    return _runtime_core._manifest_repair_pending_candidate(_hooks, autoformalize_state, state, repair)


def _select_manifest_repairs(state: dict, repairs: list[dict], active_inputs: set[tuple[str, str]]) -> list[dict]:
    """Serialize overlapping repair scopes without cancelling their current owner."""
    return _runtime_core._select_manifest_repairs(_hooks, state, repairs, active_inputs)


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
    from .autoformalize_repairs import repair_attempt_limit, source_repair_turn
    return repair_attempt_limit, source_repair_turn


async def run_formalizing_runtime(roster, paths, mcp: dict, base_prompt: str) -> dict:
    """Swarm ready formal tasks and integrate immutable candidates using Forum events."""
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

    def retire_completed_task(task_id: str) -> None:
        for name, running in list(tasks.items()):
            current = autoformalize_state.load_state(paths.forum)
            workers.refresh_worker_targets(current)
            if workers.worker_targets.get(name) != task_id:
                continue
            if autoformalize_server.unresolved_formal_tasks(current, name):
                continue
            if workers.roles.get(name) == "formalizing":
                workers.request_stop(name, f"formal task {task_id} completed")
        # Retain assignments, claims, and source. Obsolete completed-task work
        # is reset only when a stopped worker is assigned its next task.

    try:
        workers.launch_idle()
        while not stop_requested(paths.project_root):
            await asyncio.sleep(0.1)
            state = autoformalize_state.load_state(paths.forum)
            workers.refresh_worker_targets(state)
            require_source_matches(paths, state)
            if state.get("phase") == "formalizing":
                workers.reconcile_manifest_workers(state)
            for name in list(tasks):
                if workers.roles.get(name) == "representation_review":
                    target, input_sha256 = workers.review_inputs[name]
                    latest = autoformalize_representation.representation_review_input(state, target)
                    if not latest or latest["input_sha256"] != input_sha256:
                        workers.request_stop(name, f"representation review input for {target} changed")
                    continue
                if workers.roles.get(name) != "formalizing":
                    continue
                target, revision = workers.worker_revisions.get(name, ("", 0))
                latest = state.get("formal_tasks", {}).get(target)
                if target and (latest is None or latest.get("revision", 0) != revision):
                    workers.request_stop(name, f"informal task {target} was refined; refresh its current interpretation")
            replan = autoformalize_state.pending_replan(state)
            if replan or state.get("phase") != "formalizing":
                if workers.integration_cancel is not None:
                    workers.integration_cancel.set()
                for name in list(tasks):
                    workers.request_stop(name, "formalization replanning" if replan else "formalization phase changed")

            # Cancelling one worker never delays observation of another candidate.
            for name, stopper in list(workers.stopping.items()):
                if stopper.done():
                    stopper.result()
                    workers.stopping.pop(name)
                    workers.forget_blocked_launches(name)
                    if name in tasks and not tasks[name].done():
                        raise ValueError(f"Worker {name} did not stop; source and pending candidates were preserved")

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
                tasks.pop(name, None)
                # A consumed worker/stop job may have changed private source.
                # Manual filesystem repairs require resuming the runtime or a
                # relevant state change; this is not a worktree watcher.
                workers.forget_blocked_launches(name)
                workers.interrupts.pop(name, None)
                role = workers.roles.pop(name, "")
                workers.review_inputs.pop(name, None)
                attempt = workers.worker_attempts.pop(name, None)
                interrupted = name in workers.interrupted_workers
                workers.interrupted_workers.discard(name)
                repair = workers.manifest_attempts.pop(name, None)
                if repair:
                    autoformalize_state.finish_manifest_repair_attempt(
                        paths.forum, repair["repair_id"], name,
                        "interrupted" if interrupted else "yielded" if ended_normally else "failed",
                    )
                if role == "formalizing" and ended_normally and not interrupted and attempt:
                    current = autoformalize_state.load_state(paths.forum)
                    submitted = any(
                        key not in attempt["candidate_ids"]
                        and candidate.get("task_id") == attempt["task_id"]
                        and autoformalize_state.author_key(candidate.get("author")) == autoformalize_state.author_key(name)
                        for key, candidate in current.get("formal_candidates", {}).items()
                    )
                    if not submitted and not autoformalize_server.has_pending_formal_candidate(current, name):
                        autoformalize_state.record_worker_yield(
                            paths.forum, name, attempt["task_id"],
                            "Worker ended without submitting a candidate or requesting further work.",
                            snapshot=attempt,
                        )
                if role == "source_repair":
                    issue_id = workers.repair_issues.pop(name, "")
                    if isinstance(result, dict) and result.get("status") == "exhausted":
                        workers.repair_exhausted.setdefault(issue_id, set()).add(name)
                        if workers.repair_exhausted[issue_id] == set(workers.agents):
                            autoformalize_state.mark_source_issue_unresolved(
                                paths.forum, issue_id,
                                "Every configured agent exhausted its source-repair attempts",
                            )

            # Consume all submissions while a separate serial integration owns main.
            state = autoformalize_state.load_state(paths.forum)
            workers.refresh_worker_targets(state)
            for candidate in state.get("formal_candidates", {}).values():
                if (candidate.get("status") in {"submitted", "merging"}
                        and autoformalize_state.candidate_is_current(state, candidate)):
                    for name in workers.candidate_workers(candidate):
                        workers.request_stop(name, f"formal candidate {candidate['candidate_id']} submitted for {candidate['task_id']}")

            if workers.integration is not None and workers.integration.done():
                result = workers.integration.result()
                finished = workers.integration_candidate
                workers.integration = None
                workers.integration_candidate = {}
                workers.integration_cancel = None
                if result.get("ok"):
                    retire_completed_task(finished["task_id"])
                elif not result.get("deferred"):
                    require_source_matches(paths, autoformalize_state.load_state(paths.forum))
                    _console.print(f"[red]candidate {finished['candidate_id']} failed: {result.get('error', '')}[/red]")

            state = autoformalize_state.load_state(paths.forum)
            replan = autoformalize_state.pending_replan(state)
            if replan:
                if workers.integration is None and not tasks and not workers.stopping:
                    assignments = {
                        name: {"task_id": task_id,
                               "task_revision": state.get("formal_tasks", {}).get(task_id, {}).get("revision"),
                               "worktree": str(workers.worktrees[name])}
                        for name, task_id in workers.worker_targets.items() if task_id
                    }
                    roots = replan.get("task_ids")
                    affected = _affected_tasks(state, roots)
                    assignments = checkpoint_replan_worktrees(paths, assignments, affected)
                    with _merge_lock(paths.project_root):
                        return autoformalize_state.begin_replan(
                            paths.forum, replan["request_id"], assignments=assignments,
                        )
                continue
            if state.get("phase") != "formalizing":
                if workers.integration is None and not tasks and not workers.stopping:
                    return state
                continue

            if workers.integration is None:
                candidates = sorted(
                    (item for item in state.get("formal_candidates", {}).values()
                     if item.get("status") == "submitted"
                     and autoformalize_state.candidate_is_current(state, item)),
                    key=lambda item: item.get("created_at", 0),
                )
                for candidate in candidates:
                    if workers.candidate_workers(candidate):
                        continue
                    # An old worker's stop job can still be reaping owner jobs.
                    if any(workers.active_target(name) == candidate["task_id"]
                           or autoformalize_state.author_key(name) == autoformalize_state.author_key(candidate["author"])
                           for name in workers.stopping):
                        continue
                    started = autoformalize_state.begin_formal_merge(paths.forum, candidate["candidate_id"])
                    if started.get("idempotent") or started.get("conflict"):
                        continue
                    workers.integration_candidate = started["candidate"]
                    workers.integration_cancel = Event()
                    _console.print(f"[cyan]mechanically reviewing {candidate['candidate_id']} for {candidate['task_id']}[/cyan]")
                    workers.integration = asyncio.create_task(asyncio.to_thread(
                        _integrate_and_record, paths, workers.integration_candidate,
                        state["formal_tasks"][candidate["task_id"]], workers.integration_cancel,
                    ), name=f"autoformalize:integration:{candidate['candidate_id']}")
                    workers.activity["integrations"] += 1
                    break

            if workers.integration is None:
                # These source checks/preparations must never wait on a build's merge lock.
                for name in workers.agents:
                    if name in tasks or name in workers.stopping:
                        continue
                    current = autoformalize_state.load_state(paths.forum)
                    task_id = workers.worker_targets.get(name, "")
                    if (not autoformalize_state.task_available_to(current, name, task_id)
                            or autoformalize_server.has_pending_formal_candidate(current, name)):
                        continue
                    dirty, source_digest = workers.worktree_changes(name)
                    strategy = workers.participating_strategy(current, name, task_id)
                    nudge_key = (name, task_id, source_digest)
                    if dirty and strategy and nudge_key not in workers.submission_nudges:
                        workers.submission_nudges.add(nudge_key)
                        workers.launch(name, task_id,
                               "Submission check only: inspect the existing worktree diff before new research. "
                               "Finalize a completed target, or publish a precise blocker and continue the "
                               "claimed strategy. Do not register a replacement or repeat unchanged searches.")
                workers.launch_idle()

            state = autoformalize_state.load_state(paths.forum)
            if (workers.integration is None and not tasks and not workers.stopping
                    and autoformalize_state.all_formal_tasks_complete(state)):
                if autoformalize_state.open_source_issues(state):
                    raise ValueError("Formal declarations are complete, but source issues remain unresolved; "
                                     "critic acceptance is blocked until a repair is adopted")
                return autoformalize_state.record_round_end(
                    paths.forum, blocked_launches=workers.blocked_launches, activity=workers.activity,
                )
            if (workers.integration is None and not tasks and not workers.stopping
                    and not autoformalize_server.has_pending_formal_candidate(state)):
                autoformalize_state.record_round_end(paths.forum, blocked_launches=workers.blocked_launches, activity=workers.activity)
                return autoformalize_state.load_state(paths.forum)
        return autoformalize_state.load_state(paths.forum)
    finally:
        for name in list(tasks):
            workers.request_stop(name, "formalization runtime ending")
        # Cancelling an asyncio wrapper would leave its thread mutating main.
        # Signal cooperative subprocess cancellation, then drain its rollback.
        interrupted_during_drain = False
        if workers.integration is not None:
            if workers.integration_cancel is not None:
                workers.integration_cancel.set()
            while not workers.integration.done():
                try:
                    await asyncio.shield(workers.integration)
                except asyncio.CancelledError:
                    interrupted_during_drain = True
                except Exception:
                    break  # Retrieve/report below; still finish worker cleanup.
            try:
                workers.integration.result()
            except Exception as exc:
                _console.print(f"[red]integration ended with an error; worktrees preserved: {exc!r}[/red]")
        if workers.stopping:
            await asyncio.gather(*workers.stopping.values(), return_exceptions=True)
        for name, repair in workers.manifest_attempts.items():
            autoformalize_state.finish_manifest_repair_attempt(paths.forum, repair["repair_id"], name, "interrupted")
        await asyncio.to_thread(autoformalize_jobs.terminate, paths.project_root)
        final_state = autoformalize_state.load_state(paths.forum)
        for agent in roster.agents:
            running = tasks.get(agent.name)
            if running is not None and not running.done():
                _console.print(f"[red]worker {agent.name} has not stopped; preserving its worktree[/red]")
                continue
            if (not autoformalize_state.all_formal_tasks_complete(final_state)
                    or final_state.get("phase") == "chunking"
                    or autoformalize_state.pending_replan(final_state)
                    or autoformalize_state.open_source_issues(final_state)):
                continue
            autoformalize_state.release_author_claims(
                paths.forum, agent.name, "formalization runtime ended",
            )
            tree = workers.worktrees.get(agent.name)
            if tree is not None:
                worktree.cleanup_worktree(agent.name, tree, paths.project_root)
        if interrupted_during_drain:
            raise asyncio.CancelledError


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
