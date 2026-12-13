"""Formalize the supplied documents in the scope that UNITY.md specifies."""

import hashlib
import json
import os
import sys
from pathlib import Path
import tempfile

import asyncclick as click

from ..Architect import architect
from .. import lake, library, autoformalize_contract, autoformalize_jobs, autoformalize_state, worktree
from ..config import load_paths
from ..autoformalize_input import autoformalize_paths, require_source_matches, snapshot_sources
from ..autoformalize_orchestrator import (
    build_autoformalize_mcp, dispatch, load_prompt, mark_done, mark_phase,
    resume_point, stop_requested,
)
from ..roster import load_roster
from ..autoformalize_runtime import (
    configure_forum, forum_brief, recover_interrupted_formal_merges,
    run_formalizing_runtime, write_formalization_plan, _merge_lock,
    refresh_replanned_worktrees,
)
from ..autoformalize_repairs import run_source_repairs
from ..autoformalize_report import persist_report
from ..core import command as _command_core
from ..core.command import (
    _attempt_limit, _retrospective_enabled, _save_retrospective_result, _validate_retrospective_result,
)

_hooks = sys.modules[__name__]

PIPELINE = "autoformalize"


def _formal_round_attempted(state: dict, previous_round: str | None) -> bool:
    """An empty scheduler pass is a blocker, not a spent proof attempt."""
    return _command_core._formal_round_attempted(
        'autoformalize',
        state, previous_round,
    )


async def _run_retrospective(roster, paths) -> dict:
    """Run one retrospective and report its outcome independently of proof acceptance."""
    run_id = autoformalize_state.load_state(paths.forum)["run_id"]
    report_path = paths.unity / "retrospective.json"
    result = {"run_id": run_id, "status": "incomplete", "reason": "no new retrospective result saved"}
    try:
        # Reset even on --continue: an earlier result from this run is not evidence
        # that the newly dispatched retrospective produced anything.
        _save_retrospective_result(report_path, result)
        library_root = library.ensure_library().resolve()
        configure_forum(paths, "retrospective")
        schemas = (
            {"run_id": run_id, "status": "written", "entries": [
                {"path": "tactics/example.md", "evidence": ["artifact-id or checked source reference"]}
            ]},
            {"run_id": run_id, "status": "no_changes", "reason": "why no reusable lesson is justified"},
        )
        results = await dispatch(
            [roster.primary], roster, load_prompt(f"{PIPELINE}/RETROSPECTIVE"),
            f"Distill reusable lessons from this completed {PIPELINE} run. Run ID: {run_id}. "
            f"Write library Markdown under {library_root}, using the existing tactics, lemmas, "
            "references, subagents, or skills directories. Preserve existing useful content. "
            f"Then write {report_path.resolve()} with exactly one of these JSON shapes:\n"
            + "\n".join(json.dumps(schema) for schema in schemas)
            + "\nEntry paths may be absolute or relative to the library root. Evidence must cite "
            "the actual checked run artifacts or source locations supporting each lesson. "
            "Do not compute file hashes; Unity records them after reading the saved files. "
            "Do not inspect Unity installation internals. Save the report and end the turn.",
            paths.project_root, build_autoformalize_mcp(paths, "retrospective"),
            tools_prompt=f"{PIPELINE.upper()}_RETROSPECTIVE_TOOLS", icrl_enabled=False,
            brief_provider=_brief_provider(paths, "retrospective"), mcp_profile="autoformalize",
            log_context={"command": PIPELINE, "run_id": run_id,
                         "phase": "retrospective", "role": "retrospective"},
        )
        failures = [type(item).__name__ for item in results if isinstance(item, BaseException)]
        if failures:
            raise ValueError("retrospective agent failed: " + ", ".join(failures))
        result = _validate_retrospective_result(report_path, run_id, library_root)
    except Exception as exc:
        result = {"run_id": run_id, "status": "incomplete",
                  "reason": f"{type(exc).__name__}: {exc}"}
    try:
        _save_retrospective_result(report_path, result)
    except OSError as exc:
        result = {"run_id": run_id, "status": "incomplete",
                  "reason": f"could not save retrospective outcome: {exc}"}
    if result["status"] == "incomplete":
        click.echo("Warning: proof accepted, but retrospective is incomplete: " + result["reason"])
    else:
        click.echo(f"retrospective {result['status']}: {report_path}")
    return result


def _brief_provider(paths, profile: str):
    return lambda author: forum_brief(paths, profile, author)


def _prepare_autoformalize_environment(
    root, *, run_architect: bool, validate_project: bool = True,
) -> None:
    """Refresh deterministic Lean state before any autoformalization worker is launched."""
    # Reap registered work left by an interrupted autoformalization before touching the
    # controller-owned shared package cache.
    autoformalize_jobs.terminate(root)
    if run_architect:
        architect(root)
    click.echo("Refreshing Mathlib build cache...")
    lake.cache_get(root)
    if validate_project:
        click.echo("Validating Lean project...")
        lake.build(root)


async def _chunk_source(roster, paths, max_attempts: int | float) -> None:
    """Rotate failed executions; correct proposals inside their existing session."""
    from .. import artifacts
    from ..autoformalize_chunking import chunking_workspace
    from ..autoformalize_input import store_bytes
    from ..autoformalize_runtime import (
        read_chunking_draft, prepare_chunking_draft, seed_chunking_draft, chunking_diagnostic,
    )

    state = autoformalize_state.load_state(paths.forum)
    candidate = autoformalize_state.formal_source(state)
    if not candidate:
        raise click.ClickException("chunking requires a bound formalization source")
    require_source_matches(paths, state)
    chunkers = [roster.primary] + [a for a in roster.agents if a.name != roster.primary.name]
    failures = []
    # The last submitted bytes survive genuine session failures without requiring
    # another agent to recreate the proposal. Interrupted runs also retain this artifact.
    resume_draft = None
    for row in reversed(state["chunking_attempts"]):
        if not row.get("obsolete") and row.get("draft_artifact"):
            try:
                resume_draft = artifacts.artifact_bytes(paths.artifacts, row["draft_artifact"])
            except (OSError, ValueError):
                continue
            break

    for chunker in chunkers:
        while not stop_requested(paths.project_root):
            current = autoformalize_state.load_state(paths.forum)
            if autoformalize_state.chunking_attempt_count(current, candidate["candidate_id"], chunker.name) >= max_attempts:
                break
            attempt = autoformalize_state.begin_chunking_attempt(paths.forum, candidate["candidate_id"], chunker.name)
            plan_path = write_formalization_plan(paths, candidate)
            installed = None
            assignments = {}
            last_feedback = None
            execution_started = False
            try:
                async with chunking_workspace(paths, chunker.name, attempt) as workspace:
                    seed = seed_chunking_draft(current)
                    if resume_draft is not None:
                        workspace.draft_path.write_bytes(resume_draft)
                    elif seed is not None:
                        workspace.draft_path.write_text(json.dumps(seed, indent=2) + "\n")

                    async def complete_draft(_final):
                        nonlocal installed, assignments, resume_draft, last_feedback
                        if stop_requested(paths.project_root):
                            return None
                        current = autoformalize_state.load_state(paths.forum)
                        try:
                            require_source_matches(paths, current)
                        except ValueError as exc:
                            raise click.ClickException(str(exc)) from exc
                        repaired = await run_source_repairs(roster, paths, max_attempts)
                        if stop_requested(paths.project_root):
                            return None
                        if any(row.get("status") == "unresolved"
                               for row in autoformalize_state.open_source_issues(repaired)):
                            raise click.ClickException("Source-repair attempts exhausted; original input and evidence preserved")
                        write_formalization_plan(paths, candidate)
                        current = autoformalize_state.load_state(paths.forum)
                        payload = None
                        try:
                            payload = read_chunking_draft(workspace.draft_path)
                            resume_draft = payload
                            dag, _ = prepare_chunking_draft(paths, current, payload)
                        except (ValueError, RecursionError) as exc:
                            diagnostic = chunking_diagnostic(exc)
                            signature = (hashlib.sha256(payload).hexdigest() if payload is not None else None,
                                         json.dumps(diagnostic, sort_keys=True))
                            artifact_id = None
                            if payload is not None and signature != last_feedback:
                                record = store_bytes(paths.artifacts, payload, kind="autoformalize_chunking_draft",
                                                     producer=chunker.name, source=attempt["attempt_id"])
                                artifact_id = record["artifact_id"]
                            autoformalize_state.record_chunking_feedback(
                                paths.forum, attempt["attempt_id"], diagnostic, artifact_id=artifact_id,
                            )
                            last_feedback = signature
                            return ("Unity rejected this draft, not this execution. Correct the fields below in "
                                    "the same draft; call validate_chunks() before finishing. Do not rewrite frozen "
                                    "source obligations or call Unity internals.\n"
                                    + json.dumps(diagnostic, ensure_ascii=False)
                                    + "\nRead updated source-repair context at " + str(plan_path))

                        # A plan preflight never approves itself. Refresh live environment
                        # once here, outside the model/API retry machinery.
                        try:
                            contract = autoformalize_contract.prepare_source_contract(paths, dag, state=current)
                        except (OSError, ValueError) as exc:
                            raise click.ClickException("Contract environment check failed: " + str(exc)) from exc
                        old_environment = (current["formalization"].get("contract") or {}).get("environment")
                        if old_environment is not None and old_environment != contract["environment"]:
                            raise click.ClickException("Protected Lean environment changed; not retrying chunking")
                        with _merge_lock(paths.project_root):
                            latest = autoformalize_state.load_state(paths.forum)
                            try:
                                unchanged = read_chunking_draft(workspace.draft_path) == payload
                            except ValueError as exc:
                                return json.dumps(chunking_diagnostic(exc), ensure_ascii=False)
                            if latest["revision"] != current["revision"] or not unchanged:
                                return "The draft or shared state changed during acceptance. Refresh validate_chunks() and finish again."
                            require_source_matches(paths, latest)
                            main_sha = worktree.main_commit(paths.project_root)
                            if main_sha != contract["source_main_sha"]:
                                return "Accepted main changed during validation. Refresh validate_chunks() and finish again."
                            record = artifacts.store_text(
                                paths.artifacts, json.dumps(dag, sort_keys=True, ensure_ascii=False),
                                kind="autoformalize_accepted_plan", producer="Unity", source=attempt["attempt_id"],
                            )
                            try:
                                installed = autoformalize_state.initialize_informal_plan(
                                    paths.forum, dag, main_sha=main_sha, contract=contract,
                                    attempt_id=attempt["attempt_id"], expected_revision=latest["revision"],
                                    plan_artifact=record["artifact_id"],
                                )
                            except ValueError as exc:
                                return ("Publication did not change state. Refresh validate_chunks() and correct: "
                                        + json.dumps(chunking_diagnostic(exc), ensure_ascii=False))
                            assignments = (latest.get("replan") or {}).get("assignments", {})
                            # State and its immutable artifact are authoritative if the process
                            # exits before this convenience JSON mirror is replaced.
                            artifacts._atomic_write(paths.unity / "dag.json",
                                                    (json.dumps(dag, indent=2) + "\n").encode())
                        return None

                    async def completed(final):
                        try:
                            return await complete_draft(final)
                        except click.ClickException:
                            raise
                        except Exception as exc:
                            # Unexpected controller/IO failures are not agent/API
                            # failures: stop rather than spending the whole roster.
                            raise click.ClickException("Chunking controller failed: " + str(exc)) from exc

                    try:
                        execution_started = True
                        results = await dispatch(
                            [chunker], roster, load_prompt(f"{PIPELINE}/CHUNKING"),
                            f"You are the chunker for execution {attempt['attempt']} ({chunker.name}). "
                            f"Read scope at {paths.unity_md} and the source/repair plan at {plan_path}. "
                            f"Write only the draft at {workspace.draft_path}. "
                            + ("This is a replan: edit the seeded mutable-only draft; Unity supplies frozen obligations. "
                               if seed is not None else
                               "This is initial chunking: use the full informal DAG schema in your instructions. ")
                            + "Keep one initial node per source definition/result, with its statement and supplied proof. "
                              "Use separate statement/proof dependencies. Do not write Lean or build anything. "
                              "Correct validation feedback in this session; ordinary corrections do not consume attempts. "
                            + ("Previous execution failures: " + " | ".join(failures[-3:]) if failures else ""),
                            workspace.cwd, workspace.mcp,
                            tools_prompt=f"{PIPELINE.upper()}_CHUNKING_TOOLS", icrl_enabled=False,
                            brief_provider=_brief_provider(paths, "chunking"),
                            log_context={"command": PIPELINE, "run_id": state["run_id"], "phase": "chunking",
                                         "role": "chunker", "candidate_id": candidate["candidate_id"],
                                         "attempt": attempt["attempt"], "attempt_id": attempt["attempt_id"]},
                            on_normal_completion=completed, env_overrides=workspace.env,
                        )
                    finally:
                        # Archive before the scratch workspace is removed, including
                        # a transport failure/cancellation before a completed turn.
                        if installed is None:
                            try:
                                resume_draft = read_chunking_draft(workspace.draft_path)
                            except ValueError:
                                pass
                            except OSError as exc:
                                workspace.preserve = True
                                raise click.ClickException(
                                    f"Cannot read chunking draft; retained at {workspace.draft_path}: {exc}"
                                ) from exc
                            else:
                                try:
                                    record = store_bytes(paths.artifacts, resume_draft,
                                        kind="autoformalize_chunking_draft", producer=chunker.name,
                                        source=attempt["attempt_id"])
                                    autoformalize_state.save_chunking_draft(
                                        paths.forum, attempt["attempt_id"], record["artifact_id"],
                                    )
                                except Exception as exc:
                                    workspace.preserve = True
                                    raise click.ClickException(
                                        f"Cannot archive chunking draft; retained at {workspace.draft_path}: {exc}"
                                    ) from exc
                    if stop_requested(paths.project_root):
                        return
                    error = next((result for result in results if isinstance(result, Exception)), None)
                    if error is not None:
                        raise error
                    if installed is None:
                        raise RuntimeError("chunker execution ended without controller plan publication")
            except click.ClickException:
                if installed is None:
                    autoformalize_state.finish_chunking_attempt(paths.forum, attempt["attempt_id"],
                        succeeded=False, reason="controller/source/environment failure; see terminal diagnostic")
                raise
            except Exception as exc:
                if installed is not None:
                    raise click.ClickException("Plan accepted but chunker cleanup failed: " + str(exc)) from exc
                if not execution_started:
                    raise click.ClickException("Cannot start chunker workspace: " + str(exc)) from exc
                # Only genuinely failed executions reach here, never schema corrections.
                reason = f"{type(exc).__name__}: {exc}"[:2000]
                autoformalize_state.finish_chunking_attempt(paths.forum, attempt["attempt_id"],
                                                            succeeded=False, reason=reason)
                failures.append(f"{chunker.name} attempt {attempt['attempt']}: {reason}")
                click.echo(f"chunker {failures[-1]}")
                continue
            if assignments:
                refresh_replanned_worktrees(paths, assignments, installed)
            click.echo(f"created {len(installed['formal_tasks'])} formalization task(s) "
                       f"using {chunker.name} on execution {attempt['attempt']}")
            return

    if stop_requested(paths.project_root):
        return
    summary = " | ".join(failures[-10:]) or "attempt limits were already exhausted"
    autoformalize_state.record_chunking_exhausted(paths.forum, summary)
    raise click.ClickException("every configured agent exhausted its chunking executions: " + summary)


def _prepare_critic_snapshot(paths) -> bool:
    """Cache exact mechanical evidence for final or diagnostic critic retries."""
    with _merge_lock(paths.project_root):
        state = autoformalize_state.load_state(paths.forum)
        if not state["formalization"].get("contract"):
            raise click.ClickException(
                "this autoformalization run has no protected formal specification; request_rechunk before resuming review"
            )
        snapshot = state["formalization"].get("review_snapshot") or {}
        if not autoformalize_contract.snapshot_is_current(paths, state, snapshot, require_complete=False):
            try:
                report = autoformalize_contract.verify_final_project(paths, state)
            except (OSError, ValueError) as exc:
                raise click.ClickException(f"mechanical critic gate could not verify this revision: {exc}") from exc
            if report["main_sha"] != state["formalization"]["main_sha"]:
                raise click.ClickException(
                    "main changed outside candidate integration; request_rechunk to establish a new reviewed specification"
                )
            autoformalize_state.record_review_snapshot(paths.forum, report)
            snapshot = report
        if state["phase"] != "critic":
            autoformalize_state.begin_critic(paths.forum, diagnostic=not snapshot["passed"])
    return True


def _accept_current_critic(paths) -> bool:
    """An LLM verdict is not authority to accept stale or edited sources."""
    return _command_core._accept_current_critic(_hooks, autoformalize_contract, autoformalize_state, paths)


async def _run_critic(roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one attempt with the selected critic."""
    if not _prepare_critic_snapshot(paths):
        return
    if _accept_current_critic(paths):
        return
    state = autoformalize_state.load_state(paths.forum)
    diagnostic = not state["formalization"]["review_snapshot"]["passed"]
    before = len(autoformalize_state.load_state(paths.forum).get("critic_verdicts", []))
    retry_context = (
        f"This is critic attempt {attempt}. The gate is still open. Reading files or ending a turn "
        "without submitting a verdict does not complete the review. Refresh the current brief, "
        "check any remaining concerns, and submit the structured verdict before finishing. "
        if attempt > 1 else ""
    )
    await dispatch(
        [critic],
        roster,
        load_prompt(f"{PIPELINE}/CRITIC"),
        retry_context
        + ("DIAGNOSTIC REVIEW: this formalization round ended without passing final checks. "
           "Review completed and pending tasks, yielded attempts, last-round launch blockers, "
           "and preserved work. Give exact task IDs and concrete next steps in a lean_reopen verdict, "
           "or request a justified replan/source repair. Mark unchecked requirements not_checked. "
           "Do not approve incomplete proofs or reopen unaffected work. "
           if diagnostic else
           "Audit the complete Lean project against the supplied source documents and UNITY.md scope. ")
        + "Use the exact recorded "
        "machine snapshot for build, contract, and axiom status. Independently check requirement "
        "completeness and the mathematical meaning of statements and definitions against the source. "
        "Submit one structured verdict with submit_formalization_verdict and mandatory snapshot-bound "
        "per-requirement review evidence. Reopen only the exact Lean tasks that "
        "need repair. "
        + "Do not rewrite supplied documents or reopen solving. Report source defects with evidence; "
        "do not approve a changed or weakened result.",
        paths.project_root,
        build_autoformalize_mcp(paths, "critic"),
        tools_prompt=f"{PIPELINE.upper()}_CRITIC_TOOLS",
        icrl_enabled=False,
        brief_provider=_brief_provider(paths, "critic"),
        mcp_profile="autoformalize",
        log_context={"command": PIPELINE, "run_id": state.get("run_id"),
                     "phase": "critic", "role": "critic", "attempt": attempt},
    )
    after_state = autoformalize_state.load_state(paths.forum)
    if autoformalize_state.pending_replan(after_state) or autoformalize_state.open_source_issues(after_state):
        return
    if after_state["formalization"].get("status") == "approval_pending":
        _accept_current_critic(paths)
    if len(after_state.get("critic_verdicts", [])) == before and after_state["phase"] == "critic":
        # Leave the gate open. Returning lets the existing outer loop count this
        # attempt, honor stop requests, and retry only while its budget remains.
        click.echo(
            f"critic attempt {attempt} ended without submitting a structured verdict; "
            "review remains incomplete"
        )


async def _run_critics(roster, paths, max_attempts: int | float) -> None:
    """Rotate critics, each with its own attempt budget for the current gate."""
    return await _command_core._run_critics(_hooks, autoformalize_state, roster, paths, max_attempts)


@click.command(name="autoformalize")
@click.option("--continue", "continue_", is_flag=True, default=False,
              help="Resume the existing supplied-source formalization state.")
async def autoformalize(continue_):
    """Formalize documents added with `unity source add`; UNITY.md specifies scope."""
    paths = autoformalize_paths(load_paths())
    root = paths.project_root
    (paths.unity / "stop-requested").unlink(missing_ok=True)
    max_attempts = _attempt_limit()
    previous = autoformalize_state.load_state(paths.forum)
    resume = resume_point(paths, "autoformalize", continue_)
    if continue_ and (resume or autoformalize_state.state_path(paths.forum).exists()) and not previous.get("run_id"):
        raise click.ClickException(
            "legacy or unreadable autoformalize state cannot resume in the new runtime; rerun without --continue. "
            "Supplied source documents will be preserved."
        )
    fresh = not continue_ or not previous.get("run_id")
    if (not fresh and previous.get("phase") != "chunking"
            and (previous.get("formalization", {}).get("contract") or {}).get("version") not in {2, 3}):
        raise click.ClickException(
            "This autoformalize run predates the source-evidence contract; rerun without --continue. "
            "Original sources and historical artifacts are preserved."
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
    names = [autoformalize_state.author_key(agent.name) for agent in roster.agents]
    if len(names) != len(set(names)):
        raise click.ClickException("autoformalize agent names must be unique ignoring case")
    if not fresh:
        autoformalize_jobs.terminate(root)
        try:
            recover_interrupted_formal_merges(paths)
            autoformalize_state.recover_source_repairs(paths.forum)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    if fresh:
        mark_phase("autoformalize", "architect")
    _prepare_autoformalize_environment(
        root, run_architect=fresh,
        validate_project=fresh or previous.get("phase") != "chunking",
    )
    scope = paths.unity_md.read_bytes() if paths.unity_md.exists() else b""
    try:
        autoformalize_state.initialize_source(
            paths.forum, hashlib.sha256(scope).hexdigest(), worktree.main_commit(root),
            source, reset=fresh,
        )
        if fresh:
            # Only generated planning files. In particular, never delete supplied
            # PROOF.tex, source/drafts, or other files imported by `source add`.
            for name in ("dag.json", "formalization-plan.json"):
                (paths.unity / name).unlink(missing_ok=True)
            for path in paths.forum.glob("autoformalize-*.json"):
                if path.name != "autoformalize-state.json":
                    path.unlink()

        attempts = 0
        while not stop_requested(root):
            state = autoformalize_state.load_state(paths.forum)
            require_source_matches(paths, state)
            phase = state["phase"]
            if phase == "complete":
                break
            # Critic tools only queue changes. No integration workers remain here,
            # so the command can safely dispatch repairs or enter replanning.
            if phase == "critic":
                if autoformalize_state.ready_source_issues(state):
                    state = await run_source_repairs(roster, paths, max_attempts)
                request = autoformalize_state.pending_replan(state)
                if request:
                    with _merge_lock(root):
                        autoformalize_state.begin_replan(paths.forum, request["request_id"])
                    continue
                if autoformalize_state.open_source_issues(state):
                    raise click.ClickException("Source issues remain unresolved after repair attempts; review is incomplete")
            if phase == "chunking":
                await _chunk_source(roster, paths, max_attempts)
            elif phase == "formalizing":
                if attempts >= max_attempts:
                    raise click.ClickException(
                        f"autoformalize exhausted MAX_ATTEMPTS={max_attempts} before formalization acceptance"
                    )
                before_round = (state["formalization"].get("last_round") or {}).get("round_id")
                state = await run_formalizing_runtime(
                    roster, paths, build_autoformalize_mcp(paths, "formalizing"),
                    load_prompt("autoformalize/FORMALIZING"),
                )
                # Replans/cancellation interrupt a round; they do not complete
                # one. The drained runtime is the authority on round endings.
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and _formal_round_attempted(state, before_round)):
                    attempts += 1
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and not autoformalize_state.pending_replan(state)
                        and not autoformalize_state.open_source_issues(state)):
                    _prepare_critic_snapshot(paths)
            elif phase == "critic":
                await _run_critics(roster, paths, max_attempts)
            else:
                raise click.ClickException(f"unknown autoformalize phase '{phase}'")
    except (OSError, ValueError, click.ClickException) as exc:
        _save_incomplete_report(paths)
        if isinstance(exc, click.ClickException):
            raise
        raise click.ClickException(str(exc)) from exc

    if stop_requested(root):
        _save_incomplete_report(paths)
        click.echo("autoformalize stopped safely; rerun with --continue to resume")
        return
    try:
        persist_report(paths, accepted=True)
    except (OSError, ValueError) as exc:
        _save_incomplete_report(paths)
        raise click.ClickException(f"Could not publish the accepted snapshot report: {exc}") from exc
    if _retrospective_enabled():
        await _run_retrospective(roster, paths)
    mark_done(paths, "autoformalize")
    click.echo("autoformalize complete: supplied-source Lean formalization accepted")
command = autoformalize


def _save_incomplete_report(paths) -> None:
    try:
        persist_report(paths, accepted=False)
    except (OSError, ValueError) as exc:
        click.echo(f"Warning: could not persist incomplete autoformalization report: {exc}")
