"""Use the compiler to identify and repair errors during the migration of a Lean project."""

import hashlib
import fcntl
import json
import os
import sys
from pathlib import Path
import tempfile

import asyncclick as click

from .. import library, bump_contract, bump_workspace as bump_jobs, bump_state, bump_project, bump_project as bump_scope
from .. import bump_orchestrator as worktree
from ..config import load_paths
from ..bump_spec import bump_paths, require_source_matches, snapshot_sources, scope_bytes
from ..bump_orchestrator import (
    build_bump_mcp, dispatch, load_prompt, mark_done, mark_phase,
    resume_point, stop_requested,
)
from ..config import load_roster
from ..bump_runtime import (
    configure_forum, forum_brief, recover_interrupted_formal_merges,
    run_formalizing_runtime, write_formalization_plan, _merge_lock,
    refresh_replanned_worktrees,
)
from ..bump_representation import run_source_repairs
from ..bump_representation import persist_report
from ..core import command as _command_core
from ..core.command import (
    _attempt_limit, _retrospective_enabled, _save_retrospective_result, _validate_retrospective_result,
)

_hooks = sys.modules[__name__]

PIPELINE = "bump"


def _formal_round_attempted(state: dict, previous_round: str | None) -> bool:
    """An empty scheduler pass is a blocker, not a spent proof attempt."""
    return _command_core._formal_round_attempted(
        'bump',
        state, previous_round,
    )


async def _run_retrospective(roster, paths) -> dict:
    """Run one retrospective and report its outcome independently of proof acceptance."""
    return await _command_core._run_retrospective(
        _hooks, build_bump_mcp, bump_state, 'bump', roster, paths,
    )


def _brief_provider(paths, profile: str):
    return lambda author: forum_brief(paths, profile, author)


def _prepare_bump_environment(
    root, *, validate_project: bool = True, baseline: dict | None = None,
) -> None:
    """Build the existing pinned project; never bootstrap or update its packages."""
    bump_jobs.terminate(root)
    if validate_project:
        click.echo("Validating Lean project...")
        scope_options = {"baseline": baseline} if baseline is not None else {}
        result = bump_contract.build_sources(
            root, full=True, task_id="resume-preflight", **scope_options)
        if result["returncode"]:
            raise ValueError("existing project failed validation: " + result["output"][-3000:])


async def _chunk_source(roster, paths, max_attempts: int | float) -> None:
    """Rotate failed executions; correct proposals inside their existing session."""
    from .. import artifacts
    from ..bump_orchestrator import chunking_workspace
    from ..bump_spec import store_bytes
    from ..bump_runtime import (
        read_chunking_draft, prepare_chunking_draft, seed_chunking_draft, chunking_diagnostic,
    )
    return await _command_core._chunk_source(
        _hooks, artifacts, chunking_workspace, store_bytes, read_chunking_draft, prepare_chunking_draft,
        seed_chunking_draft, chunking_diagnostic, bump_contract, bump_state, 'bump', roster, paths,
        max_attempts,
    )


def _prepare_critic_snapshot(paths) -> bool:
    """Cache exact mechanical evidence for final or diagnostic critic retries."""
    return _command_core._prepare_critic_snapshot(_hooks, bump_contract, bump_state, paths)


def _accept_current_critic(paths) -> bool:
    """An LLM verdict is not authority to accept stale or edited sources."""
    return _command_core._accept_current_critic(_hooks, bump_contract, bump_state, paths)


async def _run_critic(roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one attempt with the selected critic."""
    return await _command_core._run_critic(
        _hooks, build_bump_mcp, bump_state, 'bump', roster, paths, critic=critic, attempt=attempt,
    )


async def _run_critics(roster, paths, max_attempts: int | float) -> None:
    """Rotate critics, each with its own attempt budget for the current gate."""
    return await _command_core._run_critics(_hooks, bump_state, roster, paths, max_attempts)


@click.command(name="bump")
@click.argument("version", required=False)
@click.option("--dependency", "dependency_values", multiple=True, help="Exact target dependency NAME=COMMIT or NAME=VERSION.")
@click.option("--continue", "continue_", is_flag=True, default=False, help="Resume this saved declaration migration.")
@click.option("--project-scope", type=click.Choice(["build", "all"]), default=None,
              help="Current default targets/import closure (build), or all current project modules.")
@click.option("--module", "modules", multiple=True, help="Also check this current project module (repeatable).")
@click.option("--lake-option", "lake_options", multiple=True, help="Consistent Lake configuration, e.g. --lake-option=-Kenv=dev.")
@click.option("--required-check", "required_checks", multiple=True, help="Required exact Lake argv as a JSON array; repeatable.")
@click.option("--architect", type=click.Choice(["auto", "off"]), default="off", hidden=True,
              help="Compatibility option; automatic dependency installation is no longer supported.")
async def bump(version=None, dependency_values=(), continue_=False, project_scope=None,
               architect="off", modules=(), lake_options=(), required_checks=()):
    """Migrate an existing Lean project using declaration-level compiler repairs."""
    from .. import bump_dependencies
    if architect != "off":
        raise click.ClickException("Bump no longer automatically installs LeanArchitect; use explicit project dependencies.")
    paths = bump_paths(load_paths())
    paths.forum.mkdir(parents=True, exist_ok=True)
    with (paths.forum / "controller.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise click.ClickException("another Bump controller is already running in this project") from exc
        try:
            from .. import bump_planner as bump_project_checks
            checks = bump_project_checks.normalize([json.loads(value) for value in required_checks])
            pins = bump_dependencies.parse_dependency_pins(dependency_values)
            lake_args = bump_dependencies.checked_lake_args(lake_options)
            if checks and lake_args:
                raise ValueError("exact required project checks cannot be combined with configured Lake options")
            await _run_bump(paths, continue_, version, pins, project_scope=project_scope,
                            architect=architect, modules=modules or None, lake_args=lake_args or None, required_checks=checks)
        except (OSError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _assert_resume_jobs_closed(root: Path) -> None:
    from ..bump_spawn import assert_closed
    assert_closed(root)


async def _run_bump(source_paths, continue_, version=None, dependency_pins=None, *, project_scope=None,
                    architect=None, modules=None, lake_args=None, required_checks=None):
    from .. import bump_setup, bump_tasks, bump_workflow
    if architect not in {None, "off"}:
        raise click.ClickException("Bump no longer automatically installs LeanArchitect")
    max_attempts = _attempt_limit()
    saved_cwd = Path.cwd()
    paths = None
    try:
        if not continue_ and not version:
            raise click.ClickException("Fresh Bump requires an exact target Lean version.")
        # A configured team exists before dependency preparation starts. This
        # does not dispatch any model by itself.
        roster = load_roster(source_paths.agents_yaml, use_learned_strength=False)
        names = [agent.name.strip().casefold() for agent in roster.agents]
        if not names or any(not name for name in names) or len(names) != len(set(names)):
            raise click.ClickException("bump agent names must be nonempty and unique ignoring case")
        if continue_:
            paths = bump_setup.resume(source_paths, version, dependency_pins,
                                      project_scope=project_scope, modules=modules, lake_args=lake_args)
            _assert_resume_jobs_closed(paths.project_root)
        else:
            bump_setup._json(source_paths.unity / "state.json",
                                 {"command": "bump", "phase": "preparing"})
            (source_paths.unity / "stop-requested").unlink(missing_ok=True)
            paths = bump_setup.prepare(source_paths, version, dependency_pins or {},
                                      project_scope=project_scope or "build", modules=modules or (), lake_args=lake_args or ())
        root = paths.project_root
        os.chdir(root)
        if continue_:
            (paths.unity / "stop-requested").unlink(missing_ok=True)
        elif (source_paths.unity / "stop-requested").exists():
            (paths.unity / "stop-requested").touch()
        await bump_workflow.run(paths, roster, max_attempts=max_attempts, **({"required_checks": required_checks} if required_checks else {}))
        final_state = bump_tasks.load(paths.forum)
        bump_setup._json(source_paths.unity / "state.json",
                             {"command": "bump", "phase": "done" if final_state["phase"] == "complete" else final_state["phase"]})
        if final_state["phase"] == "complete":
            click.echo("bump complete: required target builds and primary migration review passed")
        else:
            click.echo("bump stopped: partial work and exact verification evidence retained")
    except BaseException:
        bump_setup._json(source_paths.unity / "state.json", {"command": "bump", "phase": "stopped"})
        raise
    finally:
        os.chdir(saved_cwd)


async def _run_migration_loop(roster, paths, max_attempts):
    """Keep the copied Formalize phase/retry loop after compiler task discovery."""
    root = paths.project_root
    try:
        attempts = 0
        while not stop_requested(root):
            state = bump_state.load_state(paths.forum)
            require_source_matches(paths, state)
            phase = state["phase"]
            if phase == "complete":
                break
            # Critic tools only queue changes. No integration workers remain here,
            # so the command can safely dispatch repairs or enter replanning.
            if phase == "critic":
                if bump_state.ready_source_issues(state):
                    state = await run_source_repairs(roster, paths, max_attempts)
                request = bump_state.pending_replan(state)
                if request:
                    with _merge_lock(root):
                        bump_state.begin_replan(paths.forum, request["request_id"])
                    continue
                if bump_state.open_source_issues(state):
                    raise click.ClickException("Source issues remain unresolved after repair attempts; review is incomplete")
            if phase == "chunking":
                await _chunk_source(roster, paths, max_attempts)
            elif phase == "formalizing":
                if attempts >= max_attempts:
                    raise click.ClickException(
                        f"bump exhausted MAX_ATTEMPTS={max_attempts} before formalization acceptance"
                    )
                before_round = (state["formalization"].get("last_round") or {}).get("round_id")
                state = await run_formalizing_runtime(
                    roster, paths, build_bump_mcp(paths, "formalizing"),
                    load_prompt("bump/FORMALIZING"),
                )
                # Replans/cancellation interrupt a round; they do not complete
                # one. The drained runtime is the authority on round endings.
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and _formal_round_attempted(state, before_round)):
                    attempts += 1
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and not bump_state.pending_replan(state)
                        and not bump_state.open_source_issues(state)):
                    _prepare_critic_snapshot(paths)
            elif phase == "critic":
                await _run_critics(roster, paths, max_attempts)
            else:
                raise click.ClickException(f"unknown bump phase '{phase}'")
    except (OSError, ValueError, click.ClickException) as exc:
        _save_incomplete_report(paths)
        if isinstance(exc, click.ClickException):
            raise
        raise click.ClickException(str(exc)) from exc

    if stop_requested(root):
        _save_incomplete_report(paths)
        click.echo("bump stopped safely; rerun with --continue to resume")
        return
    try:
        persist_report(paths, accepted=True)
    except (OSError, ValueError) as exc:
        _save_incomplete_report(paths)
        raise click.ClickException(f"Could not publish the accepted snapshot report: {exc}") from exc
    if _retrospective_enabled():
        await _run_retrospective(roster, paths)
        # A retrospective is not permission to change the verified project.
        # Rebind the final handoff after that optional worker has finished.
        try:
            persist_report(paths, accepted=True)
        except (OSError, ValueError) as exc:
            _save_incomplete_report(paths)
            raise click.ClickException(f"Project changed after acceptance; evidence preserved: {exc}") from exc
    mark_done(paths, "bump")
    click.echo("bump complete: selected original Lean declarations preserved and migration accepted")
command = bump


def _save_incomplete_report(paths) -> None:
    try:
        persist_report(paths, accepted=False)
    except (OSError, ValueError) as exc:
        click.echo(f"Warning: could not persist incomplete formalization report: {exc}")
