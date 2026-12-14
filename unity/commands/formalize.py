"""Complete selected declarations in an existing Lean project and check the original project
requirements.
"""

import hashlib
import fcntl
import json
import os
import sys
from pathlib import Path
import tempfile

import asyncclick as click

from .. import (
    library, formalize_contract, formalize_workspace as formalize_jobs, formalize_state, formalize_project,
    formalize_project as formalize_scope,
)
from .. import formalize_orchestrator as worktree
from ..config import load_paths
from ..formalize_spec import formalize_paths, require_source_matches, snapshot_sources, scope_bytes
from ..formalize_orchestrator import (
    build_formalize_mcp, dispatch, load_prompt, mark_done, mark_phase,
    resume_point, stop_requested,
)
from ..config import load_roster
from ..formalize_runtime import (
    configure_forum, forum_brief, recover_interrupted_formal_merges,
    run_formalizing_runtime, write_formalization_plan, _merge_lock,
    refresh_replanned_worktrees,
)
from ..formalize_representation import run_source_repairs
from ..formalize_representation import persist_report
from ..core import command as _command_core
from ..core.command import (
    _attempt_limit, _retrospective_enabled, _save_retrospective_result, _validate_retrospective_result,
)

_hooks = sys.modules[__name__]

PIPELINE = "formalize"


def _formal_round_attempted(state: dict, previous_round: str | None) -> bool:
    """An empty scheduler pass is a blocker, not a spent proof attempt."""
    return _command_core._formal_round_attempted(
        'formalize',
        state, previous_round,
    )


async def _run_retrospective(roster, paths) -> dict:
    """Run one retrospective and report its outcome independently of proof acceptance."""
    return await _command_core._run_retrospective(
        _hooks, build_formalize_mcp, formalize_state, 'formalize', roster, paths,
    )


def _brief_provider(paths, profile: str):
    return lambda author: forum_brief(paths, profile, author)


def _prepare_formalize_environment(
    root, *, validate_project: bool = True, baseline: dict | None = None,
) -> None:
    """Build the existing pinned project; never bootstrap or update its packages."""
    formalize_jobs.terminate(root)
    if validate_project:
        click.echo("Validating Lean project...")
        scope_options = {"baseline": baseline} if baseline is not None else {}
        result = formalize_contract.build_sources(
            root, full=True, task_id="resume-preflight", **scope_options)
        if result["returncode"]:
            raise ValueError("existing project failed validation: " + result["output"][-3000:])


async def _chunk_source(roster, paths, max_attempts: int | float) -> None:
    """Rotate failed executions; correct proposals inside their existing session."""
    from .. import artifacts
    from ..formalize_orchestrator import chunking_workspace
    from ..formalize_spec import store_bytes
    from ..formalize_runtime import (
        read_chunking_draft, prepare_chunking_draft, seed_chunking_draft, chunking_diagnostic,
    )
    return await _command_core._chunk_source(
        _hooks, artifacts, chunking_workspace, store_bytes, read_chunking_draft, prepare_chunking_draft,
        seed_chunking_draft, chunking_diagnostic, formalize_contract, formalize_state, 'formalize', roster,
        paths, max_attempts,
    )


def _prepare_critic_snapshot(paths) -> bool:
    """Cache exact mechanical evidence for final or diagnostic critic retries."""
    return _command_core._prepare_critic_snapshot(_hooks, formalize_contract, formalize_state, paths)


def _accept_current_critic(paths) -> bool:
    """An LLM verdict is not authority to accept stale or edited sources."""
    return _command_core._accept_current_critic(_hooks, formalize_contract, formalize_state, paths)


async def _run_critic(roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one attempt with the selected critic."""
    return await _command_core._run_critic(
        _hooks, build_formalize_mcp, formalize_state, 'formalize', roster, paths, critic=critic,
        attempt=attempt,
    )


async def _run_critics(roster, paths, max_attempts: int | float) -> None:
    """Rotate critics, each with its own attempt budget for the current gate."""
    return await _command_core._run_critics(_hooks, formalize_state, roster, paths, max_attempts)


@click.command(name="formalize")
@click.option("--continue", "continue_", is_flag=True, default=False,
              help="Resume the existing supplied-source formalization state.")
@click.option("--targets", default=None,
              help="Existing declaration names or target description; fresh default: formalize the supplied sources in this project.")
@click.option("--project-scope", type=click.Choice(["changes", "all", "libraries"]), default=None,
              help="Verification policy: agent changes and affected modules (fresh default), or legacy all/library auditing. Continuation reuses the saved mode.")
async def formalize(continue_, targets=None, project_scope=None):
    """Fill selected gaps in an existing Lean project without replacing its context."""
    paths = formalize_paths(load_paths())
    paths.forum.mkdir(parents=True, exist_ok=True)
    with (paths.forum / "controller.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise click.ClickException("another Formalize controller is already running in this project") from exc
        try:
            await _run_formalize(paths, continue_, targets, project_scope)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


async def _run_formalize(paths, continue_, targets, project_scope=None):
    root = paths.project_root
    max_attempts = _attempt_limit()
    previous = formalize_state.load_state(paths.forum)
    if formalize_state.state_path(paths.forum).exists() and not previous.get("run_id"):
        raise click.ClickException("Legacy or unreadable Formalize history was preserved. Use a separate project copy for migration; this state cannot be overwritten or continued.")
    if continue_ and not previous.get("run_id"):
        raise click.ClickException(
            "legacy or unreadable formalize state cannot resume in the new runtime; rerun without --continue. "
            "No saved run is available. Supplied source documents will be preserved."
        )
    if previous.get("run_id") and not continue_:
        raise click.ClickException("Formalize history already exists; use --continue. Existing evidence was not overwritten.")
    fresh = not previous.get("run_id")
    if not fresh and not formalize_project.baseline_is_valid(previous.get("project_baseline")):
        raise click.ClickException(
            "This Formalize run has no valid existing-project baseline; legacy state cannot be continued. "
            "Original sources and historical artifacts are preserved; use a separate project copy for migration."
        )
    if not fresh and targets is not None and targets.strip() != previous["project_baseline"]["target_scope"]:
        raise click.ClickException("--continue cannot change the original --targets scope")
    saved_project_scope = "changes" if fresh else formalize_scope.mode(previous["project_baseline"])
    if not fresh and project_scope is not None and project_scope != saved_project_scope:
        raise click.ClickException("--continue cannot change the original --project-scope mode")
    selected_project_scope = project_scope or saved_project_scope
    saved_contract = previous.get("formalization", {}).get("contract") or {}
    if not fresh and saved_contract and not formalize_contract._baseline_matches(previous, saved_contract):
        raise click.ClickException(
            "saved Formalize contract does not match the original project baseline; "
            "refusing continuation before project execution"
        )
    if not paths.unity_md.is_file():
        raise click.ClickException("Missing .unity/UNITY.md; initialize the project or restore its scope/instructions file")
    try:
        if fresh:
            source = snapshot_sources(paths)
        else:
            require_source_matches(paths, previous)
            source = previous["input_source"]
    except (OSError, ValueError, KeyError) as exc:
        raise click.ClickException(str(exc)) from exc

    roster = load_roster(paths.agents_yaml, use_learned_strength=False)
    names = [formalize_state.author_key(agent.name) for agent in roster.agents]
    if len(names) != len(set(names)):
        raise click.ClickException("formalize agent names must be unique ignoring case")
    if not fresh:
        formalize_jobs.terminate(root)
        try:
            recover_interrupted_formal_merges(paths)
            formalize_state.recover_source_repairs(paths.forum)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    try:
        if fresh:
            # Clear only the prior invocation's stop before owned checks begin.
            # A stop posted during the build/inventory must survive to the loop.
            (paths.unity / "stop-requested").unlink(missing_ok=True)
            click.echo("Recording the original project and checking its normal build..."
                       if selected_project_scope == "changes" else
                       "Capturing and validating the existing Lean project...")
            scope_options = {"project_scope": selected_project_scope} if selected_project_scope != "all" else {}
            default_targets = ("Formalize the supplied sources within this existing project."
                               if selected_project_scope == "changes" else "All")
            baseline = formalize_project.capture_baseline(
                root, target_scope=targets or default_targets, **scope_options)
        else:
            baseline = previous["project_baseline"]
            formalize_project.require_original_branch(root, baseline)
            formalize_project._require_clean(root)
            if worktree.main_commit(root) != previous["formalization"]["main_sha"]:
                raise ValueError("project HEAD changed outside this Formalize run; refusing continuation")
            contract = previous["formalization"].get("contract") or {}
            formalize_project.require_pinned_inputs(
                root, contract.get("project_baseline") or baseline,
                allowed_new_paths={row["lean_file"] for row in formalize_contract._binding_tasks(contract)})
            (paths.unity / "stop-requested").unlink(missing_ok=True)
            verification_baseline = contract.get("project_baseline") or baseline
            if formalize_scope.mode(verification_baseline) in {"changes", "libraries"}:
                _prepare_formalize_environment(root, baseline=verification_baseline)
            else:
                _prepare_formalize_environment(root)
            if contract:
                issues = formalize_contract._project_context_issues(
                    root, contract, formalize_contract._binding_tasks(contract),
                    completed={key for key, row in previous["formal_tasks"].items() if row["status"] == "complete"},
                    final=False)
            else:
                issues = formalize_project.validate_baseline(root, baseline)
            if issues:
                raise ValueError("existing project context changed: " + "; ".join(issues))
        scope = scope_bytes(paths)
        formalize_state.initialize_source(
            paths.forum, hashlib.sha256(scope).hexdigest(), worktree.main_commit(root),
            source, reset=fresh, project_baseline=baseline,
        )
        attempts = 0
        while not stop_requested(root):
            state = formalize_state.load_state(paths.forum)
            require_source_matches(paths, state)
            phase = state["phase"]
            if phase == "complete":
                break
            # Critic tools only queue changes. No integration workers remain here,
            # so the command can safely dispatch repairs or enter replanning.
            if phase == "critic":
                if formalize_state.ready_source_issues(state):
                    state = await run_source_repairs(roster, paths, max_attempts)
                request = formalize_state.pending_replan(state)
                if request:
                    with _merge_lock(root):
                        formalize_state.begin_replan(paths.forum, request["request_id"])
                    continue
                if formalize_state.open_source_issues(state):
                    raise click.ClickException("Source issues remain unresolved after repair attempts; review is incomplete")
            if phase == "chunking":
                await _chunk_source(roster, paths, max_attempts)
            elif phase == "formalizing":
                if attempts >= max_attempts:
                    raise click.ClickException(
                        f"formalize exhausted MAX_ATTEMPTS={max_attempts} before formalization acceptance"
                    )
                before_round = (state["formalization"].get("last_round") or {}).get("round_id")
                state = await run_formalizing_runtime(
                    roster, paths, build_formalize_mcp(paths, "formalizing"),
                    load_prompt("formalize/FORMALIZING"),
                )
                # Replans/cancellation interrupt a round; they do not complete
                # one. The drained runtime is the authority on round endings.
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and _formal_round_attempted(state, before_round)):
                    attempts += 1
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and not formalize_state.pending_replan(state)
                        and not formalize_state.open_source_issues(state)):
                    _prepare_critic_snapshot(paths)
            elif phase == "critic":
                await _run_critics(roster, paths, max_attempts)
            else:
                raise click.ClickException(f"unknown formalize phase '{phase}'")
    except (OSError, ValueError, click.ClickException) as exc:
        _save_incomplete_report(paths)
        if isinstance(exc, click.ClickException):
            raise
        raise click.ClickException(str(exc)) from exc

    if stop_requested(root):
        _save_incomplete_report(paths)
        click.echo("formalize stopped safely; rerun with --continue to resume")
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
    mark_done(paths, "formalize")
    click.echo("formalize complete: supplied-source Lean formalization accepted")
command = formalize


def _save_incomplete_report(paths) -> None:
    try:
        persist_report(paths, accepted=False)
    except (OSError, ValueError) as exc:
        click.echo(f"Warning: could not persist incomplete formalization report: {exc}")
