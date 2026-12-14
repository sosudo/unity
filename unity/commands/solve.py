"""Find an informal solution and review it before you verify it in Lean."""

import hashlib
import json
import os
import sys
from pathlib import Path
import tempfile

import asyncclick as click

from ..lake import architect
from .. import lake, library, solve_contract, solve_workspace as solve_jobs, solve_state, worktree
from ..config import load_paths
from ..orchestrator import (
    build_solve_mcp,
    dispatch,
    load_prompt,
    mark_done,
    mark_phase,
    resume_point,
    stop_requested,
)
from ..solve_formal_orchestrator import (
    dispatch as formal_dispatch, build_solve_formal_mcp,
)
from ..solve_spec import require_source_matches
from ..solve_representation import run_source_repairs
from ..solve_representation import persist_report
from ..config import load_roster
from ..solve_runtime import (
    configure_forum,
    forum_brief,
    materialize_solution,
    reset_solve_workspace,
    run_solving_runtime,
)
from ..solve_formal_runtime import (
    recover_interrupted_formal_merges, run_formalizing_runtime,
    write_formalization_plan, _merge_lock, refresh_replanned_worktrees,
)
from ..core import command as _command_core
from ..core.command import (
    _attempt_limit, _retrospective_enabled, _save_retrospective_result, _validate_retrospective_result,
)

_hooks = sys.modules[__name__]

PIPELINE = "solve"


def _formal_round_attempted(state: dict, previous_round: str | None) -> bool:
    """An empty scheduler pass is a blocker, not a spent proof attempt."""
    return _command_core._formal_round_attempted(
        'solve',
        state, previous_round,
    )


async def _run_retrospective(roster, paths) -> dict:
    """Run one retrospective and report its outcome independently of proof acceptance."""
    run_id = solve_state.load_state(paths.forum)["run_id"]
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
            [roster.primary], roster, load_prompt("solve/RETROSPECTIVE"),
            f"Distill reusable lessons from this completed solve run. Run ID: {run_id}. "
            f"Write library Markdown under {library_root}, using the existing tactics, lemmas, "
            "references, subagents, or skills directories. Preserve existing useful content. "
            f"Then write {report_path.resolve()} with exactly one of these JSON shapes:\n"
            + "\n".join(json.dumps(schema) for schema in schemas)
            + "\nEntry paths may be absolute or relative to the library root. Evidence must cite "
            "the actual checked run artifacts or source locations supporting each lesson. "
            "Do not compute file hashes; Unity records them after reading the saved files. "
            "Do not inspect Unity installation internals. Save the report and end the turn.",
            paths.project_root, build_solve_mcp(paths, "retrospective"),
            tools_prompt="SOLVE_RETROSPECTIVE_TOOLS", icrl_enabled=False,
            brief_provider=_brief_provider(paths, "retrospective"), mcp_profile="solve",
            log_context={"command": "solve", "run_id": run_id,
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


def _review_quorum() -> int:
    try:
        return max(1, int(os.getenv("UNITY_SOLVE_REVIEW_QUORUM", "1")))
    except ValueError:
        return 1


def _brief_provider(paths, profile: str):
    return lambda author: forum_brief(paths, profile, author)


def _prepare_solve_environment(
    root, *, run_architect: bool, validate_project: bool = True,
) -> None:
    """Refresh deterministic Lean state before any solve worker is launched."""
    # Reap registered work left by an interrupted solve before touching the
    # controller-owned shared package cache.
    solve_jobs.terminate(root)
    if run_architect:
        architect(root)
    click.echo("Refreshing Mathlib build cache...")
    lake.cache_get(root)
    if validate_project:
        click.echo("Validating Lean project...")
        lake.build(root)


async def _review_current_solution(roster, paths, max_attempts: int | float) -> bool:
    """Run the independent semantic gate for the exact submitted paper."""
    state = solve_state.load_state(paths.forum)
    candidate_id = state["solution"].get("current_candidate")
    candidate = state["solution_candidates"].get(candidate_id or "")
    if not candidate or candidate.get("status") != "review":
        raise click.ClickException("solution-review phase has no reviewable candidate")

    quorum = _review_quorum()
    existing = {solve_state.author_key(review["author"])
                for review in candidate.get("reviews", [])}
    approvals = len(solve_state.independent_reviewers(candidate, "approve"))
    reviewers = sorted(
        (
            agent for agent in roster.agents
            if solve_state.author_key(agent.name) != solve_state.author_key(candidate["author"])
            and solve_state.author_key(agent.name) not in existing
        ),
        key=lambda agent: -agent.strength,
    )
    needed = max(0, quorum - approvals)
    objected = any(review.get("verdict") == "object" for review in candidate.get("reviews", []))
    if needed and not objected and len(reviewers) < needed:
        raise click.ClickException(
            f"solution candidate needs {quorum} independent review(s), but the roster has "
            f"only {len(reviewers) + approvals} available"
        )

    for reviewer in reviewers:
        attempt = 0
        while attempt < max_attempts:
            if stop_requested(paths.project_root):
                return False
            state = solve_state.load_state(paths.forum)
            if (state["phase"] != "solution_review"
                    or state["solution"].get("current_candidate") != candidate_id):
                return False
            candidate = state["solution_candidates"][candidate_id]
            reviews = candidate.get("reviews", [])
            if (any(review.get("verdict") == "object" for review in reviews)
                    or len(solve_state.independent_reviewers(candidate, "approve")) >= quorum
                    or any(solve_state.author_key(review["author"])
                           == solve_state.author_key(reviewer.name) for review in reviews)):
                break
            attempt += 1
            await dispatch(
                [reviewer],
                roster,
                load_prompt("solve/SOLUTION_REVIEW"),
                f"Independently review solution candidate `{candidate_id}` at immutable artifact "
                f"`{candidate['artifact_id']}` with SHA-256 `{candidate['sha256']}` against the original "
                "problem. Submit exactly one approve or object verdict through review_solution_candidate. "
                "Do not edit the paper.",
                paths.project_root,
                build_solve_mcp(paths, "solution_review"),
                tools_prompt="SOLVE_REVIEW_TOOLS",
                icrl_enabled=False,
                brief_provider=_brief_provider(paths, "solution_review"),
                mcp_profile="solve",
                log_context={"command": "solve", "run_id": state.get("run_id"),
                             "phase": "solution_review", "role": "reviewer", "attempt": attempt},
            )

    if stop_requested(paths.project_root):
        return False
    state = solve_state.load_state(paths.forum)
    if (state["phase"] != "solution_review"
            or state["solution"].get("current_candidate") != candidate_id):
        return False
    candidate = state["solution_candidates"][candidate_id]
    objections = [review for review in candidate.get("reviews", []) if review.get("verdict") == "object"]
    approvals = solve_state.independent_reviewers(candidate, "approve")
    if objections:
        reason = " | ".join(review.get("review", "") for review in objections)
        solve_state.reject_solution_candidate(paths.forum, candidate_id, "Unity", reason)
        click.echo(f"solution candidate {candidate_id} rejected: {reason[:500]}")
        return False
    if len(approvals) < quorum:
        raise click.ClickException(
            "every eligible reviewer exhausted its solution-review attempts "
            "before the required verdicts were submitted"
        )

    accepted = solve_state.accept_solution_candidate(paths.forum, candidate_id, "Unity")
    materialize_solution(paths, accepted)
    click.echo(f"accepted informal solution {candidate_id} ({accepted['sha256']})")
    return True


async def _chunk_accepted_solution(roster, paths, max_attempts: int | float) -> None:
    """Rotate failed executions; correct proposals inside their existing session."""
    from .. import artifacts
    from ..solve_formal_orchestrator import chunking_workspace
    from ..solve_spec import store_bytes
    from ..solve_formal_runtime import (
        read_chunking_draft, prepare_chunking_draft, seed_chunking_draft, chunking_diagnostic,
    )
    return await _command_core._chunk_source(
        _hooks, artifacts, chunking_workspace, store_bytes, read_chunking_draft, prepare_chunking_draft,
        seed_chunking_draft, chunking_diagnostic, solve_contract, solve_state, 'solve', roster,
        paths, max_attempts,
    )


def _prepare_critic_snapshot(paths) -> bool:
    """Cache exact mechanical evidence for final or diagnostic critic retries."""
    with _merge_lock(paths.project_root):
        state = solve_state.load_state(paths.forum)
        if not state["formalization"].get("contract"):
            raise click.ClickException(
                "this solve run has no protected formal specification; request_rechunk before resuming review"
            )
        snapshot = state["formalization"].get("review_snapshot") or {}
        if not solve_contract.snapshot_is_current(paths, state, snapshot, require_complete=False):
            try:
                report = solve_contract.verify_final_project(paths, state)
            except (OSError, ValueError) as exc:
                raise click.ClickException(f"mechanical critic gate could not verify this revision: {exc}") from exc
            if report["main_sha"] != state["formalization"]["main_sha"]:
                raise click.ClickException(
                    "main changed outside candidate integration; request_rechunk to establish a new reviewed specification"
                )
            solve_state.record_review_snapshot(paths.forum, report)
            snapshot = report
        if state["phase"] != "critic":
            solve_state.begin_critic(paths.forum, diagnostic=not snapshot["passed"])
    return True


def _accept_current_critic(paths) -> bool:
    """An LLM verdict is not authority to accept stale or edited sources."""
    return _command_core._accept_current_critic(_hooks, solve_contract, solve_state, paths)


async def _run_critic(roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one attempt with the selected critic."""
    if not _prepare_critic_snapshot(paths):
        return
    if _accept_current_critic(paths):
        return
    state = solve_state.load_state(paths.forum)
    diagnostic = not state["formalization"]["review_snapshot"]["passed"]
    before = len(solve_state.load_state(paths.forum).get("critic_verdicts", []))
    retry_context = (
        f"This is critic attempt {attempt}. The gate is still open. Reading files or ending a turn "
        "without submitting a verdict does not complete the review. Refresh the current brief, "
        "check any remaining concerns, and submit the structured verdict before finishing. "
        if attempt > 1 else ""
    )
    await formal_dispatch(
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
        + "Do not edit accepted PROOF.tex directly. Use lean_reopen for encoding/proof defects, "
        "propose_source_fix for a corrected paper requiring independent paper review, or reopen_solving "
        "when the accepted mathematics needs further informal work. UNITY.md remains the original problem; "
        "do not approve a changed or weakened result.",
        paths.project_root,
        build_solve_formal_mcp(paths, "critic"),
        tools_prompt=f"{PIPELINE.upper()}_CRITIC_TOOLS",
        icrl_enabled=False,
        brief_provider=_brief_provider(paths, "critic"),
        mcp_profile="solve",
        log_context={"command": PIPELINE, "run_id": state.get("run_id"),
                     "phase": "critic", "role": "critic", "attempt": attempt},
    )
    after_state = solve_state.load_state(paths.forum)
    if solve_state.pending_replan(after_state) or solve_state.open_source_issues(after_state):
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
    critics = [roster.primary] + [
        agent for agent in roster.agents
        if agent.name != roster.primary.name
    ]
    for critic in critics:
        attempt = 0
        while attempt < max_attempts:
            if stop_requested(paths.project_root):
                return
            current = solve_state.load_state(paths.forum)
            if solve_state.pending_replan(current) or solve_state.open_source_issues(current):
                return

            attempt += 1
            await _run_critic(
                roster, paths, critic=critic, attempt=attempt,
            )

            if stop_requested(paths.project_root):
                return
            after = solve_state.load_state(paths.forum)
            if (after["phase"] != "critic" or solve_state.pending_replan(after)
                    or solve_state.open_source_issues(after)):
                return

    raise click.ClickException(
        "every configured agent exhausted its critic attempts "
        "without completing the review"
    )


@click.command(name="solve")
@click.option("--continue", "continue_", is_flag=True, default=False,
              help="Resume the existing solving/formalization state.")
async def solve(continue_):
    """Solve a problem in natural language and verify the solution in Lean."""
    paths = load_paths()
    (paths.unity / "stop-requested").unlink(missing_ok=True)
    roster = load_roster(paths.agents_yaml, use_learned_strength=False)
    names = [solve_state.author_key(agent.name) for agent in roster.agents]
    if len(names) != len(set(names)):
        raise click.ClickException("solve agent names must be unique ignoring case")
    resume = resume_point(paths, "solve", continue_)
    if resume:
        click.echo(f"resuming from phase: {resume}")
    root = paths.project_root
    max_attempts = _attempt_limit()

    fresh = resume is None and not continue_
    if not fresh:
        solve_jobs.terminate(root)
        try:
            recover_interrupted_formal_merges(paths)
            solve_state.recover_source_repairs(paths.forum)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    if fresh:
        mark_phase("solve", "architect")
    persisted = solve_state.load_state(paths.forum) if not fresh else {}
    persisted_phase = persisted.get("phase")
    if (persisted_phase in {"formalizing", "critic", "complete"}
            and (persisted.get("formalization", {}).get("contract") or {}).get("version") not in {2, 3}):
        raise click.ClickException(
            "This older solve formalization has no source-bound specification for the new verifier. "
            "Its paper, proofs and state were preserved. Start a fresh solve run without --continue; "
            "legacy verification cannot be reused as new acceptance evidence."
        )
    _prepare_solve_environment(
        root, run_architect=fresh, validate_project=persisted_phase != "chunking",
    )

    problem = paths.unity_md.read_bytes() if paths.unity_md.exists() else b""
    problem_sha = hashlib.sha256(problem).hexdigest()
    reset = resume is None and not continue_
    if reset:
        reset_solve_workspace(paths)
    try:
        solve_state.initialize(
            paths.forum,
            problem_sha,
            worktree.main_commit(root),
            reset=reset,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    # Count solving/formalizing outer loops here. Chunking and critic helpers
    # enforce their own per-agent retry budgets, so MAX_ATTEMPTS=1 still permits
    # one complete happy-path solve run.
    attempts = {"solving": 0, "formalizing": 0}
    try:
        while not stop_requested(root):
            state = solve_state.load_state(paths.forum)
            phase = state.get("phase", "solving")
            if phase == "complete":
                break
            if phase in {"chunking", "formalizing", "critic"}:
                require_source_matches(paths, state)
            if phase in attempts and attempts[phase] >= max_attempts:
                raise click.ClickException(
                    f"solve exhausted MAX_ATTEMPTS={max_attempts} in the {phase} loop "
                    "before both gates were accepted"
                )

            if phase == "solving":
                await run_solving_runtime(
                    roster,
                    paths,
                    build_solve_mcp(paths, "solving"),
                    load_prompt("solve/SOLVING"),
                )
                attempts["solving"] += 1
                continue

            if phase == "solution_review":
                await _review_current_solution(roster, paths, max_attempts)
                continue

            if phase == "chunking":
                await _chunk_accepted_solution(roster, paths, max_attempts)
                continue

            if phase == "formalizing":
                before_round = (state["formalization"].get("last_round") or {}).get("round_id")
                state = await run_formalizing_runtime(
                    roster,
                    paths,
                    build_solve_formal_mcp(paths, "formalizing"),
                    load_prompt("solve/FORMALIZING"),
                )
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and _formal_round_attempted(state, before_round)):
                    attempts["formalizing"] += 1
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and not solve_state.pending_replan(state)
                        and not solve_state.open_source_issues(state)):
                    _prepare_critic_snapshot(paths)
                continue

            if phase == "critic":
                if solve_state.ready_source_issues(state):
                    state = await run_source_repairs(roster, paths, max_attempts)
                    if state.get("phase") != "critic":
                        continue
                request = solve_state.pending_replan(state)
                if request:
                    with _merge_lock(root):
                        solve_state.begin_replan(paths.forum, request["request_id"])
                    continue
                if solve_state.open_source_issues(state):
                    raise click.ClickException("Source issues remain unresolved; repair or reopen the accepted paper")
                await _run_critics(roster, paths, max_attempts)
                continue

            raise click.ClickException(f"unknown solve phase '{phase}'")

    except Exception:
        _save_incomplete_report(paths)
        raise

    if stop_requested(root):
        _save_incomplete_report(paths)
        click.echo("solve stopped safely; rerun with --continue to resume")
        return

    persist_report(paths, accepted=True)
    if _retrospective_enabled():
        await _run_retrospective(roster, paths)
    mark_done(paths, "solve")
    click.echo("solve complete: informal solution and Lean formalization accepted")


command = solve


def _save_incomplete_report(paths) -> None:
    try:
        persist_report(paths, accepted=False)
    except (OSError, ValueError) as exc:
        click.echo(f"Warning: could not persist incomplete solve formalization report: {exc}")
