"""Prepare worker sessions and run the shared command steps."""

import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

import asyncclick as click

from .. import orchestrator as shared


def _formal_round_attempted(pipeline, state: dict, previous_round: str | None) -> bool:
    """Check for new work in the last round. Report a blocked round before the attempt count
    changes.
    """
    summary = state.get("formalization", {}).get("last_round") or {}
    if not summary.get("round_id") or summary["round_id"] == previous_round:
        return False
    if summary.get("outcome") == "blocked":
        pending = ", ".join(row["task_id"] for row in summary.get("pending_tasks", [])) or "unknown"
        reasons = "; ".join(summary.get("blocked_launches", {}).values())
        raise click.ClickException(
            f"{pipeline} formalization blocked: no worker, review, repair or integration was dispatched; "
            f"pending tasks: {pending}. "
            + (reasons + ". " if reasons else "")
            + (
                'State and proof work were preserved. Inspect formalization.last_round in '
                f'{pipeline}-state.json; no proof attempt was charged and no unchanged critic '
                'snapshot was requested.'
            )
        )
    # Older recorded rounds lack activity metadata; retain their prior accounting.
    return "activity" not in summary or any(summary["activity"].values())


def _retrospective_enabled() -> bool:
    """Return True unless the RETROSPECTIVE environment variable is false."""
    return os.getenv("RETROSPECTIVE", "true").strip().lower() != "false"


def _validate_retrospective_result(report_path: Path, run_id: str, library_root: Path) -> dict:
    """Load the retrospective report and check its run ID and status."""
    report = json.loads(report_path.read_text())
    if not isinstance(report, dict) or report.get("run_id") != run_id:
        raise ValueError("retrospective report has a missing or stale run_id")
    status = report.get("status")
    if status == "no_changes":
        reason = report.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("no_changes requires a concrete reason")
        return {"run_id": run_id, "status": status, "reason": reason.strip()}
    if status != "written" or not isinstance(report.get("entries"), list) or not report["entries"]:
        raise ValueError("retrospective must report written entries or no_changes with a reason")

    root = library_root.resolve(strict=True)
    entries = []
    for entry in report["entries"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError("each retrospective entry requires a library Markdown path")
        path = Path(entry["path"]).expanduser()
        path = (path if path.is_absolute() else root / path).resolve(strict=True)
        if not path.is_relative_to(root) or path.suffix.lower() != ".md" or not path.is_file():
            raise ValueError("retrospective entries must be Markdown files inside the library")
        content = path.read_bytes()
        if not content.decode("utf-8").strip():
            raise ValueError("retrospective library entries must not be empty")
        evidence = entry.get("evidence")
        if (not isinstance(evidence, list) or not evidence
                or any(not isinstance(item, str) or not item.strip() for item in evidence)):
            raise ValueError("each retrospective entry requires nonempty evidence references")
        entries.append({
            "path": str(path),
            "evidence": [item.strip() for item in evidence],
            "sha256": hashlib.sha256(content).hexdigest(),
        })
    return {"run_id": run_id, "status": status, "entries": entries}


def _save_retrospective_result(path: Path, result: dict) -> None:
    """Write the result as JSON to a temporary file in the same directory."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as file:
            temporary = Path(file.name)
            json.dump(result, file, indent=2)
            file.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _attempt_limit() -> int | float:
    """Read MAX_ATTEMPTS from the environment."""
    raw = os.getenv("MAX_ATTEMPTS", "").strip()
    if not raw:
        return float("inf")
    try:
        value = int(raw)
    except ValueError as exc:
        raise click.ClickException("MAX_ATTEMPTS must be a positive integer or blank") from exc
    if value < 1:
        raise click.ClickException("MAX_ATTEMPTS must be a positive integer or blank")
    return value


def _accept_current_critic(hooks, contract_api, state_api, paths) -> bool:
    """Accept a pending critic approval only when it still matches the current sources."""
    if hooks.stop_requested(paths.project_root):
        return False
    with hooks._merge_lock(paths.project_root):
        state = state_api.load_state(paths.forum)
        formal = state["formalization"]
        if (formal.get("status") != "approval_pending" or state_api.pending_replan(state)
                or state_api.open_source_issues(state)):
            return False
        snapshot = formal.get("review_snapshot") or {}
        if not contract_api.snapshot_is_current(paths, state, snapshot):
            # Recompute and require a new semantic review even when the new bytes
            # still pass machine checks. Never stamp old evidence with a new SHA.
            report = contract_api.verify_final_project(paths, state)
            if report["main_sha"] != formal["main_sha"]:
                raise click.ClickException(
                    "main changed during critic review; request_rechunk before acceptance"
                )
            state_api.record_review_snapshot(paths.forum, report)
            click.echo("critic approval became stale; the changed revision needs a new review")
            return False
        state_api.complete_critic_review(
            paths.forum, snapshot["snapshot_id"], formal["pending_verdict_id"],
        )
        return True


async def _run_critics(hooks, state_api, roster, paths, max_attempts: int | float) -> None:
    """Run critic attempts with each eligible agent in turn, primary agent first."""
    critics = [roster.primary] + [
        agent for agent in roster.agents
        if agent.name != roster.primary.name
    ]
    if hooks.PIPELINE != "solve":
        state = state_api.load_state(paths.forum)
        adopted = {key for row in (state["formalization"].get("spec") or {}).get("arguments", [])
                   for key in row["repair_ids"]}
        repair_authors = {state_api.author_key(state["source_repairs"][key]["author"])
                          for key in adopted}
        critics = [critic for critic in critics if state_api.author_key(critic.name) not in repair_authors]
        if not critics:
            raise click.ClickException("No independent critic remains to review the adopted source repairs")

    for critic in critics:
        attempt = 0
        while attempt < max_attempts:
            if hooks.stop_requested(paths.project_root):
                return
            current = state_api.load_state(paths.forum)
            if state_api.pending_replan(current) or state_api.open_source_issues(current):
                return

            attempt += 1
            await hooks._run_critic(
                roster, paths, critic=critic, attempt=attempt,
            )

            if hooks.stop_requested(paths.project_root):
                return
            after = state_api.load_state(paths.forum)
            if (after["phase"] != "critic" or state_api.pending_replan(after)
                    or state_api.open_source_issues(after)):
                return

    raise click.ClickException(
        "every configured agent exhausted its critic attempts "
        "without completing the review"
    )


_retrospective_outputs = ContextVar("retrospective_outputs", default=None)


def retrospective_outputs(cwd):
    """Give the library and report paths only to the assigned retrospective worktree."""
    outputs = _retrospective_outputs.get()
    return outputs[1:] if outputs and outputs[0] == cwd.resolve() else ()


async def _run_retrospective(hooks, build_pipeline_mcp, state_api, pipeline, roster, paths) -> dict:
    """Run one retrospective agent and validate its saved report."""
    from .workflow import task_worktree

    run_id = state_api.load_state(paths.forum)["run_id"]
    project = pipeline in {"bump", "formalize"}
    report_path = (paths.forum if project else paths.unity) / "retrospective.json"
    result = {"run_id": run_id, "status": "incomplete", "reason": "no new retrospective result saved"}
    token = None
    try:
        # Reset even on --continue: an earlier result from this run is not evidence
        # that the newly dispatched retrospective produced anything.
        hooks._save_retrospective_result(report_path, result)
        library_root = hooks.library.ensure_library().resolve()
        hooks.configure_forum(paths, "retrospective")
        if not project:
            view = task_worktree(hooks.worktree, paths, "view-retrospective")
        if pipeline == "autoformalize":
            root = paths.project_root.resolve()
            if root.is_relative_to(library_root) or (library_root.is_relative_to(root)
                    and not library_root.is_relative_to(paths.unity.resolve())):
                raise ValueError("The retrospective library overlaps the source checkout.")
            token = _retrospective_outputs.set((view.resolve(), library_root, report_path.resolve()))
        schemas = (
            {"run_id": run_id, "status": "written", "entries": [
                {"path": "tactics/example.md", "evidence": ["artifact-id or checked source reference"]}
            ]},
            {"run_id": run_id, "status": "no_changes", "reason": "why no reusable lesson is justified"},
        )
        results = await hooks.dispatch(
            [roster.primary], roster, hooks.load_prompt(f"{hooks.PIPELINE}/RETROSPECTIVE"),
            f"Distill reusable lessons from this completed {hooks.PIPELINE} run. Run ID: {run_id}. "
            f"Write library Markdown under {library_root}, using the existing tactics, lemmas, "
            "references, subagents, or skills directories. Preserve existing useful content. "
            f"Then write {report_path.resolve()} with exactly one of these JSON shapes:\n"
            + "\n".join(json.dumps(schema) for schema in schemas)
            + "\nEntry paths may be absolute or relative to the library root. Evidence must cite "
            "the actual checked run artifacts or source locations supporting each lesson. "
            "Do not compute file hashes; Unity records them after reading the saved files. "
            "Do not inspect Unity installation internals. Save the report and end the turn.",
            hooks.worktree.role_view(paths.project_root, "retrospective") if project else view,
            build_pipeline_mcp(paths, "retrospective"),
            tools_prompt=f"{hooks.PIPELINE.upper()}_RETROSPECTIVE_TOOLS", icrl_enabled=False,
            brief_provider=hooks._brief_provider(paths, "retrospective"), mcp_profile=pipeline,
            log_context={"command": hooks.PIPELINE, "run_id": run_id,
                         "phase": "retrospective", "role": "retrospective"},
        )
        failures = [type(item).__name__ for item in results if isinstance(item, BaseException)]
        if failures:
            raise ValueError("retrospective agent failed: " + ", ".join(failures))
        result = hooks._validate_retrospective_result(report_path, run_id, library_root)
    except Exception as exc:
        result = {"run_id": run_id, "status": "incomplete",
                  "reason": f"{type(exc).__name__}: {exc}"}
    finally:
        if token is not None:
            _retrospective_outputs.reset(token)
    try:
        hooks._save_retrospective_result(report_path, result)
    except OSError as exc:
        result = {"run_id": run_id, "status": "incomplete",
                  "reason": f"could not save retrospective outcome: {exc}"}
    if result["status"] == "incomplete":
        click.echo("Warning: proof accepted, but retrospective is incomplete: " + result["reason"])
    else:
        click.echo(f"retrospective {result['status']}: {report_path}")
    return result


def prepare_sources(hooks, jobs, root, run_architect, validate_project):
    """Stop active jobs before you refresh the shared build cache."""
    jobs.terminate(root)
    if run_architect:
        hooks.architect(root)
    click.echo("Refreshing Mathlib build cache...")
    hooks.lake.cache_get(root)
    if validate_project:
        click.echo("Validating Lean project...")
        hooks.lake.build(root)


def prepare_project(jobs, contract, root, validate_project, baseline):
    """Stop active jobs. Check the original project if the caller requests a build."""
    jobs.terminate(root)
    if validate_project:
        click.echo("Validating Lean project...")
        options = {"baseline": baseline} if baseline is not None else {}
        result = contract.build_sources(root, full=True, task_id="resume-preflight", **options)
        if result["returncode"]:
            raise ValueError("existing project failed validation: " + result["output"][-3000:])


def command_roster(hooks, state_api, paths):
    """Load the agents and check for duplicate names."""
    roster = hooks.load_roster(paths.agents_yaml, use_learned_strength=False)
    names = [state_api.author_key(agent.name) for agent in roster.agents]
    if len(names) != len(set(names)):
        raise click.ClickException(f"{hooks.PIPELINE} agent names must be unique ignoring case")
    return roster


def recover_sources(hooks, jobs, state_api, paths, root):
    """Stop active jobs and recover interrupted merges and source repairs."""
    jobs.terminate(root)
    try:
        hooks.recover_interrupted_formal_merges(paths)
        state_api.recover_source_repairs(paths.forum)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def source_input(hooks, paths, previous, fresh):
    """Save the source files for a new run. Check the original files for a continued run."""
    if not paths.unity_md.is_file():
        raise click.ClickException("Missing .unity/UNITY.md; initialize the project or restore its scope/instructions file")
    try:
        if fresh:
            return hooks.snapshot_sources(paths)
        hooks.require_source_matches(paths, previous)
        return previous["input_source"]
    except (OSError, ValueError, KeyError) as exc:
        raise click.ClickException(str(exc)) from exc


async def chunk_sources(hooks, orchestrator, spec, runtime, contract, state_api, roster, paths, max_attempts):
    """Use the workspace and draft checks of the current pipeline."""
    from .. import artifacts
    return await _chunk_source(
        hooks, artifacts, orchestrator.chunking_workspace, spec.store_bytes, runtime.read_chunking_draft,
        runtime.prepare_chunking_draft, runtime.seed_chunking_draft, runtime.chunking_diagnostic,
        contract, state_api, hooks.PIPELINE, roster, paths, max_attempts,
    )


async def _chunk_source(
    hooks, artifacts, chunking_workspace, store_bytes, read_chunking_draft, prepare_chunking_draft,
    seed_chunking_draft, chunking_diagnostic, contract_api, state_api, pipeline, roster, paths,
    max_attempts: int | float,
) -> None:
    """Run chunking agents in turn until one publishes a valid plan."""

    solve = pipeline == "solve"
    state = state_api.load_state(paths.forum)
    candidate = state_api.formal_source(state)
    if not candidate:
        raise click.ClickException("chunking requires a bound formalization source")
    hooks.require_source_matches(paths, state)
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
        while not hooks.stop_requested(paths.project_root):
            current = state_api.load_state(paths.forum)
            if solve and (current.get("phase") != "chunking"
                          or state_api.formal_source(current).get("candidate_id") != candidate["candidate_id"]):
                return
            if state_api.chunking_attempt_count(current, candidate["candidate_id"], chunker.name) >= max_attempts:
                break
            attempt = state_api.begin_chunking_attempt(paths.forum, candidate["candidate_id"], chunker.name)
            plan_path = hooks.write_formalization_plan(paths, candidate)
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
                        if hooks.stop_requested(paths.project_root):
                            return None
                        current = state_api.load_state(paths.forum)
                        if solve and current.get("phase") != "chunking":
                            return None
                        try:
                            hooks.require_source_matches(paths, current)
                        except ValueError as exc:
                            raise click.ClickException(str(exc)) from exc
                        repaired = await hooks.run_source_repairs(roster, paths, max_attempts)
                        if solve and repaired.get("phase") != "chunking":
                            return None
                        if hooks.stop_requested(paths.project_root):
                            return None
                        if any(row.get("status") == "unresolved"
                               for row in state_api.open_source_issues(repaired)):
                            raise click.ClickException("Source-repair attempts exhausted; original input and evidence preserved")
                        hooks.write_formalization_plan(paths, candidate)
                        current = state_api.load_state(paths.forum)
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
                                record = store_bytes(paths.artifacts, payload, kind=f'{pipeline}_chunking_draft',
                                                     producer=chunker.name, source=attempt["attempt_id"])
                                artifact_id = record["artifact_id"]
                            state_api.record_chunking_feedback(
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
                            contract = contract_api.prepare_source_contract(paths, dag, state=current)
                        except (OSError, ValueError) as exc:
                            raise click.ClickException("Contract environment check failed: " + str(exc)) from exc
                        old_environment = (current["formalization"].get("contract") or {}).get("environment")
                        if old_environment is not None and old_environment != contract["environment"]:
                            raise click.ClickException("Protected Lean environment changed; not retrying chunking")
                        with hooks._merge_lock(paths.project_root):
                            latest = state_api.load_state(paths.forum)
                            if solve and (latest.get("phase") != "chunking"
                                          or state_api.formal_source(latest).get("candidate_id") != candidate["candidate_id"]):
                                return None
                            try:
                                unchanged = read_chunking_draft(workspace.draft_path) == payload
                            except ValueError as exc:
                                return json.dumps(chunking_diagnostic(exc), ensure_ascii=False)
                            if latest["revision"] != current["revision"] or not unchanged:
                                return "The draft or shared state changed during acceptance. Refresh validate_chunks() and finish again."
                            hooks.require_source_matches(paths, latest)
                            main_sha = hooks.worktree.main_commit(paths.project_root)
                            if main_sha != contract["source_main_sha"]:
                                return "Accepted main changed during validation. Refresh validate_chunks() and finish again."
                            record = artifacts.store_text(
                                paths.artifacts, json.dumps(dag, sort_keys=True, ensure_ascii=False),
                                kind=f'{pipeline}_accepted_plan', producer="Unity", source=attempt["attempt_id"],
                            )
                            try:
                                installed = state_api.initialize_informal_plan(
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
                            artifacts._atomic_write((paths.unity if pipeline in {"autoformalize", "solve"} else paths.forum) / "dag.json",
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
                        results = await (hooks.formal_dispatch if solve else hooks.dispatch)(
                            [chunker], roster, hooks.load_prompt(f"{hooks.PIPELINE}/CHUNKING"),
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
                            tools_prompt=f"{hooks.PIPELINE.upper()}_CHUNKING_TOOLS", icrl_enabled=False,
                            brief_provider=hooks._brief_provider(paths, "chunking"),
                            log_context={"command": hooks.PIPELINE, "run_id": state["run_id"], "phase": "chunking",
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
                                        kind=f'{pipeline}_chunking_draft', producer=chunker.name,
                                        source=attempt["attempt_id"])
                                    if not solve or state_api.load_state(paths.forum).get("phase") == "chunking":
                                        state_api.save_chunking_draft(
                                            paths.forum, attempt["attempt_id"], record["artifact_id"],
                                        )
                                except Exception as exc:
                                    workspace.preserve = True
                                    raise click.ClickException(
                                        f"Cannot archive chunking draft; retained at {workspace.draft_path}: {exc}"
                                    ) from exc
                    if hooks.stop_requested(paths.project_root):
                        return
                    if solve and installed is None and state_api.load_state(paths.forum).get("phase") != "chunking":
                        return
                    error = next((result for result in results if isinstance(result, Exception)), None)
                    if error is not None:
                        raise error
                    if installed is None:
                        raise RuntimeError("chunker execution ended without controller plan publication")
            except click.ClickException:
                if installed is None and (not solve or state_api.load_state(paths.forum).get("phase") == "chunking"):
                    state_api.finish_chunking_attempt(paths.forum, attempt["attempt_id"],
                        succeeded=False, reason="controller/source/environment failure; see terminal diagnostic")
                raise
            except Exception as exc:
                if installed is not None:
                    raise click.ClickException("Plan accepted but chunker cleanup failed: " + str(exc)) from exc
                if not execution_started:
                    raise click.ClickException("Cannot start chunker workspace: " + str(exc)) from exc
                # Only genuinely failed executions reach here, never schema corrections.
                reason = f"{type(exc).__name__}: {exc}"[:2000]
                state_api.finish_chunking_attempt(paths.forum, attempt["attempt_id"],
                                                            succeeded=False, reason=reason)
                failures.append(f"{chunker.name} attempt {attempt['attempt']}: {reason}")
                click.echo(f"chunker {failures[-1]}")
                continue
            if assignments:
                hooks.refresh_replanned_worktrees(paths, assignments, installed)
            click.echo(f"created {len(installed['formal_tasks'])} formalization task(s) "
                       f"using {chunker.name} on execution {attempt['attempt']}")
            return

    if hooks.stop_requested(paths.project_root):
        return
    summary = " | ".join(failures[-10:]) or "attempt limits were already exhausted"
    state_api.record_chunking_exhausted(paths.forum, summary)
    raise click.ClickException("every configured agent exhausted its chunking executions: " + summary)


def _prepare_critic_snapshot(hooks, contract_api, state_api, paths) -> bool:
    """Check the current verification record before the critic starts."""
    with hooks._merge_lock(paths.project_root):
        state = state_api.load_state(paths.forum)
        if not state["formalization"].get("contract"):
            kind = {"solve": "solve", "autoformalize": "autoformalization"}.get(hooks.PIPELINE, "formalization")
            raise click.ClickException(
                f"this {kind} run has no protected formal specification; request_rechunk before resuming review"
            )
        snapshot = state["formalization"].get("review_snapshot") or {}
        if not contract_api.snapshot_is_current(paths, state, snapshot, require_complete=False):
            try:
                report = contract_api.verify_final_project(paths, state)
            except (OSError, ValueError) as exc:
                raise click.ClickException(f"mechanical critic gate could not verify this revision: {exc}") from exc
            if report["main_sha"] != state["formalization"]["main_sha"]:
                raise click.ClickException(
                    "main changed outside candidate integration; request_rechunk to establish a new reviewed specification"
                )
            state_api.record_review_snapshot(paths.forum, report)
            snapshot = report
        if state["phase"] != "critic":
            state_api.begin_critic(paths.forum, diagnostic=not snapshot["passed"])
    return True


async def _run_critic(hooks, build_pipeline_mcp, state_api, pipeline, roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one critic attempt with the given agent."""
    if not hooks._prepare_critic_snapshot(paths):
        return
    if hooks._accept_current_critic(paths):
        return
    state = state_api.load_state(paths.forum)
    diagnostic = not state["formalization"]["review_snapshot"]["passed"]
    before = len(state_api.load_state(paths.forum).get("critic_verdicts", []))
    retry_context = (
        f"This is critic attempt {attempt}. The gate is still open. Reading files or ending a turn "
        "without submitting a verdict does not complete the review. Refresh the current brief, "
        "check any remaining concerns, and submit the structured verdict before finishing. "
        if attempt > 1 else ""
    )
    dispatch = hooks.formal_dispatch if pipeline == "solve" else hooks.dispatch
    await dispatch(
        [critic],
        roster,
        hooks.load_prompt(f"{hooks.PIPELINE}/CRITIC"),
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
        + ("Do not edit accepted PROOF.tex directly. Use lean_reopen for encoding/proof defects, "
           "propose_source_fix for a corrected paper requiring independent paper review, or reopen_solving "
           "when the accepted mathematics needs further informal work. UNITY.md remains the original problem; "
           if pipeline == "solve" else
           "Do not rewrite supplied documents or reopen solving. Report source defects with evidence; ")
        + "do not approve a changed or weakened result.",
        (hooks.worktree.role_view(paths.project_root, "critic") if pipeline in {"bump", "formalize"}
         else paths.project_root),
        build_pipeline_mcp(paths, "critic"),
        tools_prompt=f"{hooks.PIPELINE.upper()}_CRITIC_TOOLS",
        icrl_enabled=False,
        brief_provider=hooks._brief_provider(paths, "critic"),
        mcp_profile=pipeline,
        log_context={"command": hooks.PIPELINE, "run_id": state.get("run_id"),
                     "phase": "critic", "role": "critic", "attempt": attempt},
    )
    after_state = state_api.load_state(paths.forum)
    if state_api.pending_replan(after_state) or state_api.open_source_issues(after_state):
        return
    if after_state["formalization"].get("status") == "approval_pending":
        hooks._accept_current_critic(paths)
    if len(after_state.get("critic_verdicts", [])) == before and after_state["phase"] == "critic":
        # Leave the gate open. Returning lets the existing outer loop count this
        # attempt, honor stop requests, and retry only while its budget remains.
        click.echo(
            f"critic attempt {attempt} ended without submitting a structured verdict; "
            "review remains incomplete"
        )


async def _review_requests(hooks, state_api, state, roster, paths, max_attempts) -> bool:
    """Repair open issues before review. Return True if the phase must start again."""
    solving = hooks.PIPELINE == "solve"
    if state_api.ready_source_issues(state):
        state = await hooks.run_source_repairs(roster, paths, max_attempts)
        if solving and state.get("phase") != "critic":
            return True
    request = state_api.pending_replan(state)
    if request:
        with hooks._merge_lock(paths.project_root):
            state_api.begin_replan(paths.forum, request["request_id"])
        return True
    if state_api.open_source_issues(state):
        if solving:
            raise click.ClickException("Source issues remain unresolved; repair or reopen the accepted paper")
        raise click.ClickException("Source issues remain unresolved after repair attempts; review is incomplete")
    return False


async def _formal_round(hooks, state_api, build_mcp, state, roster, paths, root):
    """Count a completed round. Check the result before the next review."""
    previous = (state["formalization"].get("last_round") or {}).get("round_id")
    state = await hooks.run_formalizing_runtime(
        roster, paths, build_mcp(paths, "formalizing"), hooks.load_prompt(f"{hooks.PIPELINE}/FORMALIZING"),
    )
    attempted = (not hooks.stop_requested(root) and state.get("phase") == "formalizing"
                 and hooks._formal_round_attempted(state, previous))
    if (not hooks.stop_requested(root) and state.get("phase") == "formalizing"
            and not state_api.pending_replan(state) and not state_api.open_source_issues(state)):
        hooks._prepare_critic_snapshot(paths)
    return 1 if attempted else 0


async def run_source_phases(hooks, state_api, build_mcp, roster, paths, root, max_attempts):
    """Run planning, formalization and review until acceptance or a stop request."""
    pipeline = hooks.PIPELINE
    attempts = 0
    while not hooks.stop_requested(root):
        state = state_api.load_state(paths.forum)
        hooks.require_source_matches(paths, state)
        phase = state["phase"]
        if phase == "complete":
            break
        if phase == "chunking":
            await hooks._chunk_source(roster, paths, max_attempts)
        elif phase == "formalizing":
            if attempts >= max_attempts:
                raise click.ClickException(
                    f"{pipeline} exhausted MAX_ATTEMPTS={max_attempts} before formalization acceptance"
                )
            attempts += await _formal_round(hooks, state_api, build_mcp, state, roster, paths, root)
        elif phase == "critic":
            if not await _review_requests(hooks, state_api, state, roster, paths, max_attempts):
                await hooks._run_critics(roster, paths, max_attempts)
        else:
            raise click.ClickException(f"unknown {pipeline} phase '{phase}'")


def save_incomplete_report(hooks, paths, name):
    """Save the incomplete report. Keep the original error if the save fails."""
    try:
        hooks.persist_report(paths, accepted=False)
    except (OSError, ValueError) as exc:
        hooks.click.echo(f"Warning: could not persist incomplete {name} report: {exc}")


async def finish_retrospective(hooks, roster, paths, accepted):
    """Check the accepted inputs and report again after the optional retrospective."""
    if not hooks._retrospective_enabled():
        return
    await hooks._run_retrospective(roster, paths)
    try:
        checked = hooks.persist_report(paths, accepted=True)
        if hooks.PIPELINE in {"solve", "autoformalize"} and checked != accepted:
            raise ValueError("The accepted report changed during the retrospective.")
    except (OSError, ValueError) as exc:
        hooks._save_incomplete_report(paths)
        raise click.ClickException(f"Project changed after acceptance; evidence preserved: {exc}") from exc


async def finish_source_run(hooks, roster, paths, root):
    """Publish the report. Check an existing project again after the retrospective."""
    pipeline = hooks.PIPELINE
    if hooks.stop_requested(root):
        hooks._save_incomplete_report(paths)
        click.echo(f"{pipeline} stopped safely; rerun with --continue to resume")
        return
    try:
        accepted = hooks.persist_report(paths, accepted=True)
    except (OSError, ValueError) as exc:
        hooks._save_incomplete_report(paths)
        raise click.ClickException(f"Could not publish the accepted snapshot report: {exc}") from exc
    await finish_retrospective(hooks, roster, paths, accepted)
    hooks.mark_done(paths, pipeline)
    if pipeline == "bump":
        click.echo("bump complete: selected original Lean declarations preserved and migration accepted")
    else:
        click.echo(f"{pipeline} complete: supplied-source Lean formalization accepted")


async def call_stdio(paths, server, spec, tool, kwargs):
    """Call one MCP tool. Save the server diagnostics separately."""
    import tempfile
    import traceback
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport
    from .. import artifacts

    error = None
    with tempfile.TemporaryFile(
        mode="w+", encoding="utf-8", errors="replace",
    ) as stderr:
        transport = StdioTransport(
            command=spec["command"],
            args=spec.get("args", []),
            env=spec.get("env"),
            cwd=spec.get("cwd"),
            keep_alive=False,
            log_file=stderr,
        )
        try:
            async with Client(transport) as client:
                result = await client.call_tool(tool, kwargs)
        except Exception as exc:
            error = exc

        stderr.seek(0)
        diagnostics = stderr.read()

    if error is not None:
        diagnostics += "\n" + "".join(traceback.format_exception(error))

    note = ""
    if diagnostics:
        try:
            record = artifacts.store_text(
                paths.artifacts,
                diagnostics,
                kind="mcp_diagnostics",
                producer=os.getenv("UNITY_AGENT_NAME", ""),
                source=f"{server}.{tool}",
            )
        except OSError as exc:
            # Diagnostic persistence must not replace the actual tool outcome.
            note = f"Server diagnostics could not be saved: {artifacts.preview_text(str(exc))}"
        else:
            note = f"Server diagnostics: {record['artifact_id']}"

    if error is not None:
        message = artifacts.preview_text(f"{type(error).__name__}: {error}")
        raise click.ClickException(
            f"{server}.{tool} failed: {message}\n{note}"
        ) from error

    return result, note


def load_role_prompt(hooks, pipeline, name: 'str') -> 'str':
    """Read the source repair instructions for this pipeline. Keep the current phase."""
    if name != "SOURCE_REPAIR":
        raise ValueError(f"unknown {pipeline} work role {name!r}")
    return (Path(hooks.__file__).with_name("prompts") / pipeline / f"{name}.md").read_text()


def build_mcp(bind_runtime_env, pipeline, paths, profile: 'str') -> 'dict':
    """Configure the MCP servers for the specified pipeline and profile. Use the name unity-forum
    for the Forum server.
    """
    servers = {
        "lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
        "unity-forum": {
            "command": sys.executable,
            "args": [
                "-m", f'unity.forum.{pipeline}_server',
                "--forum-dir", str(paths.forum),
                "--project-root", str(paths.project_root),
                "--profile", profile,
            ],
        },
    }
    axle_key = os.getenv("AXLE_API_KEY")
    if axle_key:
        servers["axle"] = {
            "command": "uvx",
            "args": ["--from", "axiom-axle-mcp", "axle-mcp-server"],
            "env": {"AXLE_API_KEY": axle_key},
        }
    aristotle_key = os.getenv("ARISTOTLE_API_KEY")
    if aristotle_key:
        servers["aristotle"] = {
            "command": sys.executable,
            "args": ["-m", "unity.aristotle"],
            "env": {"ARISTOTLE_API_KEY": aristotle_key},
        }
    # Shell bridges run inside the worker. Native backends rebind this mapping
    # in spawn() using their own runtime overrides instead of controller values.
    return bind_runtime_env(servers, os.environ)


def _preamble(agent, roster, ranking=None, *, icrl_enabled=False) -> 'str':
    """List the agents, models and backends. Identify the primary agent."""
    team = "\n".join(
        f"- {a.name}: {a.model} ({a.backend})"
        f"{' [primary]' if a.is_primary else ''}"
        for a in roster.agents
    )
    return (
        f"You are agent '{agent.name}', running model '{agent.model}' "
        f"(backend: {agent.backend}).\n"
        f"You are collaborating with this team via the forum:\n{team}\n"
        f"The primary agent is '{roster.primary.name}'.\n"
        "Follow the current role's completion instructions. When formalizing, continue until your "
        "current task work is complete or concretely blocked. Before ending a blocked formalizing "
        "attempt, call yield_task with your task ID and reason; do not merely unclaim and repeat "
        "the same blocker. Other roles follow their own reporting tools.\n\n"
    )


def claude_worktree_options(message, cwd: 'Path', writable_roots: 'tuple[Path, ...]') -> 'dict':
    """Return SDK options without changing user settings or launching a model."""
    from claude_agent_sdk import HookMatcher

    source_root = cwd.resolve()
    outputs = retrospective_outputs(cwd)
    shared = tuple(dict.fromkeys(path.resolve() for path in writable_roots))
    if any(path != source_root and source_root.is_relative_to(path) for path in shared):
        raise ValueError("Claude worktree access cannot include an ancestor of its source tree")

    async def restrict_tool(data, tool_use_id, context):
        name = data.get("tool_name", "")
        arguments = data.get("tool_input") or {}
        reason = ""
        if name in {"Write", "Edit", "MultiEdit", "NotebookEdit"}:
            value = arguments.get("notebook_path" if name == "NotebookEdit" else "file_path")
            try:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("missing file path")
                path = Path(value).expanduser()
                if not path.is_absolute():
                    path = Path(data.get("cwd") or source_root) / path
                path = path.resolve()
                if not path.is_relative_to(source_root) and not (
                        outputs and (path.is_relative_to(outputs[0]) or path == outputs[1])):
                    reason = f"Edit only your private worktree: {source_root}. Use Unity MCP for shared state."
            except (OSError, ValueError, RuntimeError):
                reason = "Cannot resolve this write safely; provide a path inside your private worktree."
        elif name == "Bash" and arguments.get("dangerouslyDisableSandbox"):
            reason = message
        elif name in {"ExitPlanMode", "EnterWorktree", "ExitWorktree"}:
            reason = "Unity manages permissions and worktrees; continue in your assigned worktree."
        else:
            return {}
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny" if reason else "allow",
            **({"permissionDecisionReason": reason} if reason else {}),
        }}

    return {
        "permission_mode": "dontAsk",
        "allowed_tools": [
            "Bash", "Read", "Glob", "Grep", "WebFetch", "WebSearch", "Agent", "Task", "TodoWrite",
            "mcp__unity-forum__*", "mcp__lean-lsp__*", "mcp__axle__*", "mcp__aristotle__*",
        ],
        # SDK 0.1.59 omits --setting-sources when setting_sources=[]. Pass the
        # empty CLI value explicitly so inherited settings cannot widen writes.
        "extra_args": {"setting-sources": ""},
        "settings": json.dumps({"sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "excludedCommands": [],
            "filesystem": {"allowWrite": [str(path) for path in shared]},
            # Claude 2.1.105 rejects '*'. Keep package downloads available;
            # other research URLs use WebFetch, and MCP networking is separate.
            "network": {"allowedDomains": [
                "github.com", "*.github.com", "*.githubusercontent.com",
                "pypi.org", "files.pythonhosted.org", "releases.lean-lang.org",
                "lakecache.blob.core.windows.net", "mathlib4.lean-cache.cloud", "cache.mathlib.org",
            ]},
        }}),
        "hooks": {"PreToolUse": [HookMatcher(
            matcher="^(Write|Edit|MultiEdit|NotebookEdit|Bash|ExitPlanMode|EnterWorktree|ExitWorktree)$",
            hooks=[restrict_tool],
        )]},
    }


@asynccontextmanager
async def draft(paths, workspace_type, build_mcp, prefix: str, *, role_view=None):
    """Create a draft and connect its worker to the Forum. Keep the draft if the worker requests it."""
    drafts = (paths.forum if role_view is not None else paths.unity) / "chunking-drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="draft-", dir=drafts)).resolve()
    draft_path = directory / "dag.json"
    env = {
        f"UNITY_{prefix}_PROFILE": "chunking",
        f"UNITY_{prefix}_DRAFT_PATH": str(draft_path),
    }
    cwd = paths.project_root if role_view is None else role_view(paths.project_root, "chunking")
    workspace = workspace_type(cwd, draft_path, env, {})
    try:
        forum = build_mcp(paths, "chunking")["unity-forum"]
        forum["env"] = {**forum.get("env", {}), **env}
        workspace.mcp = {"unity-forum": forum}
        yield workspace
    finally:
        if not workspace.preserve:
            shutil.rmtree(directory)


def create_worktree(owned, name, project_path, *, base, error):
    """Make a new private worktree and branch for the agent name. Give the worktree path.

    If the worktree or the branch exists, the function raises ValueError(error).
    It does not overwrite existing work. If base is empty, Git uses its default start point.
    """
    path = owned.agent_worktree(project_path, name)
    branch = owned.agent_branch(name)
    if path.exists() or path.is_symlink() or owned._shared._git(
        project_path, "show-ref", "--verify", "--quiet", "refs/heads/" + branch,
    ).returncode == 0:
        raise ValueError(error)
    owned._shared.ensure_git_excludes(project_path, (".worktrees", ".unity/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    owned._shared._git(project_path, "worktree", "add", "-b", branch, str(path), *([base] if base else []), check=True)
    owned.link_runtime_state(path, project_path)
    owned._shared.record_worktree(project_path, path)
    return path


def role_view(owned, project_path, role, *, error):
    """Make a fresh worktree for a trusted role and link the Lake cache. Give the worktree path.

    If the role is not known, the function raises ValueError(error).
    """
    if role not in {"chunking", "critic", "retrospective"}:
        raise ValueError(error)
    tree = owned.create_worktree("view-" + role + "-" + owned.uuid.uuid4().hex[:12], project_path)
    owned.symlink_lake_cache(tree, project_path)
    return tree


def codex_reasoning_effort(setting: 'str', agent_name: 'str', value: 'str | None') -> 'str | None':
    """Check all entries. Use the default entry if the map omits the agent."""
    if value is None or not value.strip():
        return None
    from openai_codex.types import ReasoningEffort

    allowed = {effort.value for effort in ReasoningEffort}
    value = value.strip()
    if value.startswith("{"):
        try:
            mapping = json.loads(value)
        except ValueError as exc:
            raise ValueError(f"{setting} must be an effort or JSON map") from exc
        if not isinstance(mapping, dict) or any(
            not isinstance(name, str) or not name or not isinstance(effort, str)
            or effort not in allowed for name, effort in mapping.items()
        ):
            raise ValueError(f"{setting} contains an invalid agent or effort")
        return mapping.get(agent_name, mapping.get("*"))
    if value not in allowed:
        raise ValueError(f"{setting} contains an invalid effort")
    return value


class Orchestrator:
    """Prepare the prompt and the environment for each worker."""

    draft = staticmethod(draft)
    load_prompt = staticmethod(shared.load_prompt)
    mark_done = staticmethod(shared.mark_done)
    mark_phase = staticmethod(shared.mark_phase)
    resume_point = staticmethod(shared.resume_point)
    stop_requested = staticmethod(shared.stop_requested)
    toposort = staticmethod(shared.toposort)

    def load_role_prompt(self, name: str) -> str:
        """Read the prompt for the selected role."""
        return load_role_prompt(self, self.PIPELINE, name)

    def _preamble(self, agent, roster, ranking=None, *, icrl_enabled=False) -> str:
        """Describe the roles of the workers."""
        return _preamble(agent, roster, ranking, icrl_enabled=icrl_enabled)

    async def _dispatch(self, agents, roster, base_prompt, task, cwd, mcp, tools_prompt, brief_provider,
                        log_context, mcp_profile, on_normal_completion, env_overrides, cleanup_error=()):
        """Start one worker for each agent. Wait for all workers to stop."""
        pipeline = self.PIPELINE

        def agent_cwd(agent):
            return cwd[agent.name] if isinstance(cwd, dict) else cwd

        any_cwd = next(iter(cwd.values())) if isinstance(cwd, dict) else cwd
        if self.stop_requested(any_cwd):
            self._console.print("[yellow]stop requested — skipping phase[/yellow]")
            return []

        context = self.library.library_context()
        full = base_prompt + "\n\n" + self.load_prompt(tools_prompt)
        if context:
            full += "\n\n" + context
        subagents = self.library.library_subagents()

        def brief(agent):
            if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
                return ""
            try:
                if brief_provider is not None:
                    text = brief_provider(agent.name)
                else:
                    from ..config import find_unity_dir
                    server = self._forum_server()
                    unity = find_unity_dir(Path(any_cwd))
                    if unity is None:
                        return ""
                    forum = unity.resolve() / "forum"
                    profile = None
                    if pipeline == "solve":
                        profile = (env_overrides or {}).get("UNITY_SOLVE_PROFILE")
                    else:
                        forum /= pipeline
                    server.configure(forum, unity.resolve().parent,
                                     profile or (log_context or {}).get("phase", "chunking"))
                    text = getattr(server, f"{pipeline}_brief")(agent.name)
                return (
                    f"\nWorkspace brief (live state — refresh anytime with {pipeline}_brief):\n{text}\n"
                    if text else ""
                )
            except Exception:
                return ""

        dispatch_tasks = []

        async def spawn_one(agent):
            runtime_env = env_overrides
            if pipeline in {"formalize", "bump"}:
                from ..config import Paths, find_unity_dir
                _agent_runtime_env = self.runtime._agent_runtime_env
                unity = find_unity_dir(Path(agent_cwd(agent)))
                runtime_env = {}
                if unity is not None:
                    runtime_env = _agent_runtime_env(
                        Paths.from_unity_dir(unity.resolve()), log_context or {}, agent.name,
                    )
                runtime_env.update(env_overrides or {})
            try:
                return await self.spawn(
                    agent, self._preamble(agent, roster) + brief(agent) + full, task,
                    agent_cwd(agent), mcp, subagents=subagents,
                    log_context=log_context, mcp_profile=mcp_profile,
                    on_normal_completion=on_normal_completion,
                    env_overrides=runtime_env,
                )
            except cleanup_error:
                # A retained execution is fatal, not an ordinary model failure.
                # Cancel only this dispatch's peers; gather below still drains all
                # their owned cleanup before propagating the original failure.
                current = asyncio.current_task()
                for peer in dispatch_tasks:
                    if peer is not current and not peer.done():
                        peer.cancel()
                raise

        if pipeline == "bump":
            # Create all peer references before the first await can expose a failure.
            dispatch_tasks = [asyncio.create_task(spawn_one(agent)) for agent in agents]
            results = await asyncio.gather(*dispatch_tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, self.SpawnCleanupError):
                    raise result
        else:
            results = await asyncio.gather(*(spawn_one(agent) for agent in agents), return_exceptions=True)
        for agent, result in zip(agents, results):
            if isinstance(result, (shared.ProviderLimit, shared.FailedTurn)):
                raise result
            if isinstance(result, Exception):
                self._console.print(f"[red]agent {agent.name} failed: {result!r}[/red]")
        return results


class ProjectOrchestrator(Orchestrator):
    """Keep each project worker in its own Git worktree."""

    def _name(self, name: str) -> str:
        return self.PIPELINE + "-" + name

    def agent_branch(self, name: str) -> str:
        return self._shared.agent_branch(self._name(name))

    def agent_worktree(self, project_path: Path, name: str) -> Path:
        return self._shared.agent_worktree(project_path, self._name(name))

    def verify_candidate_commit(self, project_path, name, commit_sha, *, allow_unchanged=False):
        return self._shared.verify_candidate_commit(
            project_path, self._name(name), commit_sha, allow_unchanged=allow_unchanged)

    def force_sync_from_main(self, project_path, name):
        """Save the changes in the worktree before you call this function."""
        return self._shared.force_sync_from_main(project_path, self._name(name))

    def cleanup_worktree(self, name, worktree_path, project_path):
        """Check the path. Keep the worktree available for the next run."""
        if Path(worktree_path) != self.agent_worktree(project_path, name):
            raise ValueError(f"not a {self.PIPELINE.title()}-owned worktree")

    def role_view(self, project_path: Path, role: str) -> Path:
        """Prepare a checkout for a planning or review task."""
        return role_view(self, project_path, role, error=f"unknown {self.PIPELINE.title()} view role")
