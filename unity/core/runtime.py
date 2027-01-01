"""Run formalization tasks and check their results before a merge."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from threading import Event

from asyncclick import ClickException

from . import contract as verification_contract
from . import integration, schedule, spec, trial
from .spawn import ProviderLimit


async def _cancel(
    hooks, jobs,
    agent,
    task: asyncio.Task,
    interrupt: asyncio.Event,
    reason: str,
    project_root: Path | None = None,
) -> None:
    """Interrupt a running agent task."""
    if task.done():
        return
    hooks._console.print(f"[yellow]interrupting {agent.name}: {reason}[/yellow]")
    try:
        if agent.backend == "codex":
            interrupt.set()
            try:
                await asyncio.wait_for(
                    asyncio.shield(task), timeout=hooks._CANCEL_GRACE_SECONDS,
                )
                return
            except asyncio.TimeoutError:
                pass
        task.cancel()
        try:
            await asyncio.wait_for(
                asyncio.shield(task), timeout=hooks._CANCEL_HARD_SECONDS,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
    finally:
        if project_root is not None:
            await asyncio.to_thread(
                jobs.terminate, project_root, owner=agent.name,
            )


def _worker_scratch(paths, state: dict, agent_name: str) -> Path:
    """Make a private directory for the worker and the current run."""
    run_id = re.sub(r"[^a-zA-Z0-9_-]", "_", str(state.get("run_id") or "unknown-run"))
    safe_agent = re.sub(r"[^a-zA-Z0-9_-]", "_", agent_name)
    scratch = paths.unity / "tmp" / run_id / safe_agent
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


def _scratch_env(scratch: Path) -> dict[str, str]:
    """Use the private directory for temporary files."""
    value = str(scratch.resolve())
    return {
        "TMPDIR": value,
        "TMP": value,
        "TEMP": value,
        "PIP_REQUIRE_VIRTUALENV": "true",
        "PIP_DISABLE_PIP_VERSION_CHECK": "true",
    }


def _source_agent_runtime_env(
    pipeline,
    paths, state: dict, agent_name: str, *, task_id: str = "",
) -> dict[str, str]:
    """Return environment variables with a private scratch directory for the worker."""
    scratch = _worker_scratch(paths, state, agent_name)
    result = _scratch_env(scratch)
    result[f'UNITY_{pipeline.upper()}_PROJECT_ROOT'] = str(paths.project_root.resolve())
    result[f'UNITY_{pipeline.upper()}_TASK_ID'] = task_id
    return _install_lake_guard(pipeline, paths, state, task_id, result, project=False)


def _install_lake_guard(pipeline, paths, state, task_id, result, *, project: bool):
    """Put the Lake wrapper first on the worker path during formalization."""
    if state.get("phase") == "formalizing":
        real_lake = shutil.which("lake")
        if real_lake:
            bin_dir = paths.unity / "bin" / pipeline
            bin_dir.mkdir(parents=True, exist_ok=True)
            wrapper = bin_dir / "lake"
            wrapper_source = (
                f"#!{sys.executable}\n"
                f"from unity.{pipeline}_lake_guard import main\n"
                "raise SystemExit(main())\n"
            )
            if not wrapper.exists() or wrapper.read_text() != wrapper_source:
                temporary = wrapper.with_name(f".{wrapper.name}.{os.getpid()}.tmp")
                temporary.write_text(wrapper_source)
                temporary.chmod(0o700)
                os.replace(temporary, wrapper)
            result.update({
                "PATH": str(bin_dir.resolve()) + os.pathsep + (result["PATH"] if project else os.environ.get("PATH", "")),
                "UNITY_REAL_LAKE": str(Path(real_lake).resolve()),
                f'UNITY_{pipeline.upper()}_PROJECT_ROOT': str(paths.project_root.resolve()),
                f'UNITY_{pipeline.upper()}_TASK_ID': task_id,
            })
    return result


def _migration_errors(state):
    """Use only the compiler tasks from the last plan for the current revision."""
    plan = next((event for event in reversed(state.get("events", []))
                 if event.get("kind") in {"migration_plan_initialized", "migration_diagnostics_refreshed"}), {})
    if not plan.get("main_sha") or plan["main_sha"] != state["formalization"].get("main_sha"):
        return {}
    errors = {}
    for key in plan.get("compiler_tasks", []):
        migration = state["formal_tasks"].get(key, {}).get("migration", {})
        for row in migration.get("diagnostics", []):
            if row.get("severity") == "error" and row.get("id") in migration.get("diagnostic_ids", []):
                errors[key] = row.get("message", "")
                break
    return errors


def _proof_failure(candidate):
    """Exclude cached rejections, merge conflicts and failures outside the proof."""
    build = candidate.get("build") or {}
    check = candidate.get("verification") or {}
    code = build.get("returncode")
    if (candidate.get("status") == "failed" and not candidate.get("failure_kind")
            and type(code) is int and (code > 0 or code == 0 and check.get("status") == "failed")):
        kind = schedule.failure_kind(candidate.get("error", ""))
        if kind != "provider":
            return kind


def _formal_evidence(state_api, state):
    """Count fresh build and verification results for the current source and task revisions."""
    results = {key: {"root": True} for key in _migration_errors(state)}
    samples = {}
    for candidate in state.get("formal_candidates", {}).values():
        check = candidate.get("verification") or {}
        verified = (candidate.get("status") == "merged" and check.get("status") == "passed"
                    and not check.get("native_pending"))
        if not (verified or _proof_failure(candidate)) or not state_api.candidate_is_current(state, candidate):
            continue
        row = results.setdefault(candidate["task_id"], {})
        outcome = "verified" if verified else "failed"
        row[outcome] = row.get(outcome, 0) + 1
        elapsed = [schedule._number(record.get("seconds")) for record in (candidate.get("build"), check) if record]
        if elapsed and None not in elapsed:
            samples.setdefault(candidate["task_id"], []).append(sum(elapsed))
    for key, values in samples.items():
        results[key]["seconds"] = sum(values) / len(values)
    return results


def _formal_task_assignments(
    ready: list[dict],
    idle_workers: list[str],
    active_targets: list[str],
    *,
    available_to=None,
) -> list[tuple[str, str]]:
    """Assign idle workers to ready tasks with the lowest current load."""
    if not ready:
        return []
    load = {formal_task["task_id"]: 0 for formal_task in ready}
    for target in active_targets:
        if target in load:
            load[target] += 1
    order = {
        formal_task["task_id"]: index
        for index, formal_task in enumerate(ready)
    }
    assignments = []
    for name in idle_workers:
        eligible = [target for target in load if available_to is None or available_to(name, target)]
        if not eligible:
            continue
        task_id = min(eligible, key=lambda target: (load[target], order[target]))
        assignments.append((name, task_id))
        load[task_id] += 1
    return assignments


def _plan_inputs(candidate: dict) -> dict:
    """Get the source references and the selected solution."""
    source_refs = candidate["source_refs"]
    return {
        "solution_candidate": candidate["candidate_id"],
        "solution_sha256": candidate["sha256"],
        "source_refs": source_refs,
    }


def _plan_history(plan: dict, state: dict) -> None:
    """Add the earlier plan, source issues and repairs."""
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


def write_formalization_plan(state_api, paths, candidate: dict) -> Path:
    """Write .unity/formalization-plan.json with source references, replan data, source issues and
    repairs.
    """
    plan = _plan_inputs(candidate)
    state = state_api.load_state(paths.forum)
    _plan_history(plan, state)
    path = paths.unity / "formalization-plan.json"
    path.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n")
    return path


def source_validate_formalization_dag(hooks, paths, expected_solution_sha: str) -> dict:
    """Read .unity/dag.json and normalize it against the plan."""
    dag_path = paths.unity / "dag.json"
    try:
        dag = json.loads(dag_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("chunking did not produce a readable .unity/dag.json") from exc
    return hooks.normalize_chunking_dag(dag, plan=hooks._read_chunking_plan(paths),
                                  expected_solution_sha=expected_solution_sha)


def source_normalize_chunking_dag(hooks, dag: dict, *, plan: dict, expected_solution_sha: str) -> dict:
    """Normalize a copy of the chunking DAG."""
    return _normalize_chunking_dag(hooks, dag, plan, expected_solution_sha, project=False)


def project_normalize_chunking_dag(hooks, dag: dict, *, plan: dict, expected_solution_sha: str) -> dict:
    """Normalize a copy of the chunking DAG for an existing project."""
    return _normalize_chunking_dag(hooks, dag, plan, expected_solution_sha, project=True)


def _normalize_chunking_dag(hooks, dag: dict, plan: dict, expected_solution_sha: str, *, project: bool) -> dict:
    """Check the plan and keep the initial target locations for an existing project."""
    dag = deepcopy(dag)
    if not isinstance(dag, dict):
        raise ValueError("formalization DAG must be a JSON object")
    recorded = str(dag.get("solution_sha256") or dag.get("source_sha256") or "")
    if recorded != expected_solution_sha:
        raise ValueError("formalization DAG is not bound to the formalization input SHA-256")
    chunks = dag.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        raise ValueError("formalization DAG requires a nonempty chunks list")
    if any(not isinstance(chunk, dict) for chunk in chunks):
        raise ValueError("each formalization chunk must be a JSON object")
    ids = [str(item.get("id") or "").strip() for item in chunks]
    if any(not item for item in ids) or len(ids) != len(set(ids)):
        raise ValueError("formalization chunks require unique nonempty ids")
    if not isinstance(plan, dict):
        raise ValueError("formalization plan must be a JSON object")
    required_refs: set[str] = set()
    if plan is not None:
        if plan.get("solution_sha256") != expected_solution_sha:
            raise ValueError("formalization plan is not bound to the formalization input SHA-256")
        if dag.get("solution_candidate") != plan.get("solution_candidate"):
            raise ValueError("formalization DAG names the wrong supplied-source snapshot")
        required_refs = {str(item.get("ref_id")) for item in plan.get("source_refs", [])}
        if not required_refs or "None" in required_refs:
            raise ValueError("formalization plan has invalid source references")
    normalize_requirements, normalize_spec, normalize_informal_nodes = hooks._normalize_requirements_import()
    source = {"candidate_id": plan["solution_candidate"], "sha256": plan["solution_sha256"],
              "source_refs": plan["source_refs"]}
    dag["requirements"] = normalize_requirements(dag.get("requirements"), chunks, required_refs)
    dag["spec"] = normalize_spec(dag.get("spec"), source=source,
                                 requirements=dag["requirements"], tasks=chunks,
                                 allow_unresolved=True)
    nodes = normalize_informal_nodes(chunks, dag["requirements"], dag["spec"], source)
    if project:
        # Informal nodes intentionally discard implementation manifests. Retain
        # only original locations needed for the *initial* existing-target binding;
        # these do not populate trusted contract bindings or machine-owned outputs.
        _refs, PlanValidationError = hooks._refs_import()
        selected = set(_refs(dag.get("existing_targets", []), "existing_targets", nonempty=False))
        locations = {}
        for chunk in chunks:
            rows = chunk.get("outputs", [])
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise PlanValidationError("outputs", "original target locations must be a list of objects")
            retained = []
            for row in [chunk, *rows]:
                name = row.get("declaration", row.get("lean_decl"))
                if not isinstance(name, str) or name not in selected:
                    continue
                filename = row.get("lean_file", row.get("file"))
                if not isinstance(filename, str) or not filename:
                    raise PlanValidationError("outputs", "selected existing targets require their original lean_file")
                if name in locations and locations[name] != filename:
                    raise PlanValidationError("outputs", "conflicting original locations for " + name)
                locations[name] = filename
                entry = {"declaration": name, "lean_file": filename}
                if entry not in retained:
                    retained.append(entry)
            if retained:
                nodes[chunk["id"].strip()]["outputs"] = retained
    dag["chunks"] = list(nodes.values())
    dag["solution_sha256"] = expected_solution_sha
    return dag


def seed_chunking_draft(state_api, state: dict) -> dict | None:
    """Build a replan draft with only the editable plan fields."""
    previous = state["formalization"]
    if not previous.get("source_obligations"):
        return None
    source = state_api.formal_source(state)
    return {"solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"],
            "base_revision": previous["revision"],
            "requirement_tasks": {row["id"]: deepcopy(row["tasks"]) for row in previous["requirements"]},
            "prerequisites": deepcopy(previous["spec"]["prerequisites"]),
            "arguments": deepcopy(previous["spec"]["arguments"]),
            "chunks": [{key: deepcopy(value) for key, value in row.items() if key in {
                "id", "title", "predicted_kind", "informal_statement", "informal_proof",
                "statement_dependencies", "proof_dependencies", "proposed_formal_statement",
                "proposed_formal_strategy", "source_components", "anchor_ids", "requirement_ids",
            }} for row in state["formal_tasks"].values()]}


def source_assemble_chunking_draft(PlanValidationError, _object, state: dict, draft: dict) -> dict:
    """Join a replan draft with the frozen source obligations into a full plan."""
    return _assemble_chunking_draft(PlanValidationError, _object, state, draft, project=False)


def project_assemble_chunking_draft(PlanValidationError, _object, state: dict, draft: dict) -> dict:
    """Join a replan draft with the frozen source obligations and existing targets."""
    return _assemble_chunking_draft(PlanValidationError, _object, state, draft, project=True)


def _assemble_chunking_draft(PlanValidationError, _object, state: dict, draft: dict, *, project: bool) -> dict:
    """Keep the source obligations and use the tasks from the new draft."""
    if not isinstance(draft, dict):
        raise PlanValidationError("draft", "must be a JSON object")
    previous = state["formalization"]
    frozen = previous.get("source_obligations")
    if not frozen:
        return deepcopy(draft)
    _object(draft, {"solution_candidate", "solution_sha256", "base_revision", "requirement_tasks",
                    "prerequisites", "arguments", "chunks"}, "replan")
    if type(draft["base_revision"]) is not int or draft["base_revision"] != previous["revision"]:
        raise PlanValidationError("base_revision", "draft targets an obsolete plan",
                                  code="stale_base", expected=previous["revision"], actual=draft["base_revision"])
    ids = {row["id"] for row in frozen["requirements"]}
    _object(draft["requirement_tasks"], ids, "requirement_tasks")
    plan = {"solution_candidate": draft["solution_candidate"], "solution_sha256": draft["solution_sha256"]}
    if project:
        plan["existing_targets"] = deepcopy((previous.get("contract") or {}).get("project_baseline", {})
                                            .get("scope", {}).get("existing_targets", []))
    return {**plan,
            "requirements": [{**deepcopy(row), "tasks": deepcopy(draft["requirement_tasks"][row["id"]])}
                             for row in frozen["requirements"]],
            "spec": {"version": 1, "anchors": deepcopy(frozen["anchors"]), "scope": deepcopy(frozen["scope"]),
                     "prerequisites": deepcopy(draft["prerequisites"]), "arguments": deepcopy(draft["arguments"])},
            "chunks": deepcopy(draft["chunks"])}


def read_chunking_draft(hooks, PlanValidationError, path: Path) -> bytes:
    """Read the draft file without following symlinks."""
    path = Path(path).absolute()
    if path.parent.resolve() != path.parent:
        raise PlanValidationError("draft", "draft directory must not redirect through symlinks")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise PlanValidationError("draft", "write the assigned draft file before validation") from exc
    except OSError as exc:
        if path.is_symlink():
            raise PlanValidationError("draft", "draft must not be a symlink") from exc
        raise
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise PlanValidationError("draft", "draft must be a private regular file, not a hardlink/device")
        data = handle.read(hooks.MAX_CHUNKING_DRAFT_BYTES + 1)
        after = os.fstat(handle.fileno())
        try:
            current = path.lstat()
        except FileNotFoundError as exc:
            raise PlanValidationError("draft", "draft was removed during validation; finish editing and retry") from exc
    if len(data) > hooks.MAX_CHUNKING_DRAFT_BYTES:
        raise PlanValidationError("draft", "draft exceeds the 4 MiB JSON limit")
    identity = lambda row: (row.st_dev, row.st_ino, row.st_size, row.st_mtime_ns, row.st_ctime_ns)
    if identity(before) != identity(after) or identity(after) != identity(current):
        raise PlanValidationError("draft", "draft changed during validation; retry after finishing the edit")
    return data


def chunking_diagnostic(PlanValidationError, exc: ValueError) -> dict:
    """Convert a validation error into a bounded diagnostic dictionary."""
    row = (exc.diagnostic if isinstance(exc, PlanValidationError)
           else {"path": "dag", "code": "invalid_plan", "message": str(exc)})
    # The exact draft is an artifact; feedback must remain bounded even if a
    # malformed draft has thousands of IDs or deeply nested unexpected values.
    def compact(value, depth=0):
        if isinstance(value, str):
            return value[:800]
        if depth >= 3:
            return str(value)[:200]
        if isinstance(value, dict):
            return {str(key)[:100]: compact(item, depth + 1)
                    for key, item in list(value.items())[:12]}
        if isinstance(value, (list, tuple)):
            return [compact(item, depth + 1) for item in value[:12]]
        return value
    return compact(row)


def validate_chunking_draft(hooks, state_api, paths, draft_path: Path) -> dict:
    """Check a chunking draft without accepting it or recording an attempt."""
    state = state_api.load_state(paths.forum)
    payload = None
    try:
        hooks.require_source_matches(paths, state)
        payload = hooks.read_chunking_draft(draft_path)
        dag, _ = hooks.prepare_chunking_draft(paths, state, payload)
    except (ValueError, RecursionError) as exc:
        return {"ok": False, "error": str(exc)[:2000], "errors": [hooks.chunking_diagnostic(exc)],
                "draft_sha256": hashlib.sha256(payload).hexdigest() if payload is not None else None}
    return {"ok": True, "chunk_count": len(dag["chunks"]), "draft_sha256": hashlib.sha256(payload).hexdigest(),
            "base_revision": state["formalization"]["revision"]}


def _git(jobs, project: Path, *args: str) -> subprocess.CompletedProcess:
    """Run a git command in the project as a Unity job and return the result."""
    return jobs.run(
        project, ["git", *args], cwd=project, owner="Unity", task_id="integration-git",
    )


def _formal_worktree(hooks, pipeline, project_root: Path, author: str) -> Path:
    """Return the registered worktree of the agent, or create it when it does not exist."""
    tree = hooks.worktree.agent_worktree(project_root, author)
    branch = hooks.worktree.agent_branch(author)
    if not tree.exists() and not tree.is_symlink():
        if hooks._git(project_root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
            raise ValueError(f"Preserved branch {branch} has no worktree; reconcile it before resuming {pipeline}")
        return hooks.worktree.create_worktree(author, project_root)

    registered = hooks._git(project_root, "worktree", "list", "--porcelain")
    top = hooks._git(tree, "rev-parse", "--show-toplevel") if tree.is_dir() else None
    head = hooks._git(tree, "symbolic-ref", "--short", "HEAD") if tree.is_dir() else None
    expected = f"worktree {tree.resolve()}\n"
    matching = any(record.startswith(expected) and f"branch refs/heads/{branch}" in record.splitlines()
                   for record in registered.stdout.split("\n\n"))
    root_common = hooks._git(project_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    tree_common = hooks._git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir") if tree.is_dir() else None
    if (tree.is_symlink() or registered.returncode or not matching or top is None or top.returncode
            or Path(top.stdout.strip()).resolve() != tree.resolve()
            or head is None or head.returncode or head.stdout.strip() != branch
            or root_common.returncode or tree_common is None or tree_common.returncode
            or root_common.stdout.strip() != tree_common.stdout.strip()):
        raise ValueError(f"Existing path {tree} is not the expected registered worktree for {author}; "
                         f"preserved unchanged. Reconcile it before resuming {pipeline}")
    return tree


@contextmanager
def _merge_lock(jobs, project_root: Path):
    """Hold the main merge lock and poll until it is free."""
    path = project_root / ".unity" / "forum" / "merge.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        while True:
            jobs.check_cancelled()
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _review_new_declaration(contract_api, project_root: Path, task: dict, diff: str, *,
                            contract: dict | None = None,
                            formal_tasks: list[dict] | None = None,
                            layout: dict | None = None, environment: dict | None = None,
                            timings: dict | None = None, candidate: dict | None = None) -> dict:
    """Check the formal contract for a candidate task and return a verification record."""
    issues = []
    expected = task.get("lean_decl", "")
    tasks = formal_tasks or [task]
    stage = (candidate or {}).get("stage", "complete")
    completed = {item["task_id"] for item in tasks
                 if item.get("status") == "complete"
                 or (item["task_id"] == task["task_id"] and stage == "complete")}
    incremental = {}
    if (contract or {}).get("version") == 3:
        incremental = {"task_id": task["task_id"], "stage": stage,
                       "proposed_outputs": (candidate or {}).get("outputs"),
                       "final": len(completed) == len(tasks)}
    try:
        check = contract_api.check_formal_contract(project_root, contract or {}, tasks,
                                                     completed=completed, layout=layout,
                                                     environment=environment, timings=timings,
                                                     **incremental)
    except (OSError, ValueError) as exc:
        check = {"passed": False, "issues": [f"formal contract verification unavailable: {exc}"]}
    issues.extend(check["issues"])
    return {
        "status": "passed" if not issues else "failed",
        "expected_decl": expected,
        "source_components": list(task.get("source_components", [])),
        "mode": "formal_contract",
        "contract_sha256": check.get("proposed_contract", contract or {}).get("sha256"),
        "policy_sha256": contract_api.policy_hash(),
        "stage": stage,
        "verified_tasks": check.get("verified_tasks", sorted(completed)),
        **{key: check[key] for key in ("proposed_contract", "verified_targets", "final", "project_declarations", "compiled_receipt") if key in check},
        "issues": issues,
        "blockers": check.get("blockers", []),
    }


def _candidate_preflight(state_api, state: dict, candidate: dict) -> list[dict]:
    """Return the submission blockers for the candidate task, stage and outputs."""
    return state_api.submission_blockers(
        state, candidate["task_id"], candidate.get("stage", "complete"),
        outputs=candidate.get("outputs"),
    )


def _checked_tree(hooks, root: Path, revision: str | None = None) -> str:
    """Return the tree ID of a revision, or of the index when no revision is given."""
    result = (hooks._git(root, "rev-parse", f"{revision}^{{tree}}") if revision is not None
              else hooks._git(root, "write-tree"))
    if result.returncode or not result.stdout.strip():
        raise ValueError(result.stderr.strip() or "could not read candidate source tree")
    return result.stdout.strip()


def _merge_branch(hooks, root):
    """Preserve a detached HEAD for source commands. Project commands require a named branch."""
    if hooks.PIPELINE in {"solve", "autoformalize"}:
        return hooks._git(root, "rev-parse", "--symbolic-full-name", "HEAD")
    return hooks._git(root, "symbolic-ref", "--quiet", "HEAD")


def _merge_binding(hooks, state):
    """Bind the operation to the run, the source and the verification code."""
    formal = state["formalization"]
    return {"run_id": state["run_id"], "solution_candidate": formal.get("solution_candidate"),
            "solution_sha256": formal.get("solution_sha256"), "policy_sha256": hooks.contract.policy_hash()}


def _merge_path(hooks, paths):
    """Keep one durable record per formalization controller."""
    return paths.forum / f"{hooks.PIPELINE}-integration.json"


def require_finished_merge(hooks, paths):
    """Protect the journal and the saved phase before a fresh run can clear them."""
    try:
        pending = integration.load(_merge_path(hooks, paths))
    except (OSError, ValueError) as exc:
        raise ClickException(f"Cannot read the {hooks.PIPELINE} merge record. Inspect it before a fresh run.") from exc
    if pending:
        raise ClickException(f"Unity has a pending merge. Use unity {hooks.PIPELINE} --continue with the original state file.")


def _apply_candidate(
    hooks, contract_api, file_api, jobs, state_api, pipeline, paths, candidate: dict, task: dict, *,
    timings: dict | None, project: bool = False, rollback_receipt: dict | None = None,
    use_provisional_review=None,
) -> dict:
    """Check a candidate against the current source. Commit only a verified change."""
    root = paths.project_root
    current = state_api.load_state(paths.forum)
    hooks.require_source_matches(paths, current)
    contract = current["formalization"].get("contract", {})
    if not contract:
        return {"ok": False, "error": "missing formal contract; request re-chunking before proving"}
    if not state_api.candidate_is_current(current, candidate):
        return {"ok": False, "error": "candidate belongs to a superseded formal contract"}
    # A previous merge can make this the last task. Check the submission again.
    blockers = hooks._candidate_preflight(current, candidate)
    if blockers:
        issues = [row["message"] for row in blockers]
        return {"ok": False, "error": "; ".join(issues), "blockers": blockers,
                "failure_context": state_api.failure_state_context(current),
                "verification": {"status": "failed", "mode": "preflight",
                                 "issues": issues, "blockers": blockers}}
    if project and contract.get("project_baseline") is not None:
        require_pinned_inputs = hooks._pinned_inputs_import()
        require_pinned_inputs(root, contract["project_baseline"],
                              allowed_new_paths=contract_api.adopted_output_paths(contract))
    try:
        resolved = hooks.worktree.verify_candidate_commit(
            root, candidate["author"], candidate["commit_sha"], allow_unchanged=True,
        )
    except Exception as exc:
        return {"ok": False, "error": f"candidate identity failed: {exc}"}
    diff_result = hooks._git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index",
        candidate["base_main_sha"], resolved,
    )
    if diff_result.returncode:
        return {"ok": False, "error": "could not read cumulative candidate diff"}
    exact_diff = diff_result.stdout
    if hashlib.sha256(exact_diff.encode()).hexdigest() != candidate["diff_sha256"]:
        return {"ok": False, "error": "candidate commit no longer matches its submitted diff hash"}
    actual_paths = file_api.immutable_git_paths(root, candidate["base_main_sha"], resolved)
    blockers = file_api.validate_candidate_files(current, candidate, **actual_paths)
    if blockers:
        return {"ok": False, "error": "; ".join(row["message"] for row in blockers), "blockers": blockers}
    dirty = hooks._git(root, "status", "--porcelain", "--untracked-files=no")
    if dirty.returncode or dirty.stdout.strip():
        return {"ok": False, "error": "main has tracked changes; refusing candidate merge"}
    before = hooks.worktree.main_commit(root)
    before_tree = hooks._checked_tree(root, before)
    receipt = rollback_receipt if rollback_receipt is not None else {}
    branch = _merge_branch(hooks, root)
    if branch.returncode or not branch.stdout.strip():
        raise ValueError("Candidate integration requires the original named project branch")
    if not hooks._tracked_tree_matches(root, before_tree):
        raise ValueError("Main contains tracked byte/mode changes hidden from Git status; preserving them")
    if exact_diff:
        preview = hooks._preview_candidate_tree(root, before, exact_diff, task["task_id"])
        if preview.returncode:
            return {"ok": False, "error": preview.stderr.strip() or "candidate conflicts with main",
                    "failure_kind": "merge_conflict", "failure_main_sha": before}
        expected_tree = preview.stdout.strip()
    else:
        expected_tree = before_tree
    latest_branch = _merge_branch(hooks, root)
    if (hooks.worktree.main_commit(root) != before or latest_branch.returncode
            or latest_branch.stdout.strip() != branch.stdout.strip()
            or hooks._checked_tree(root) != before_tree or not hooks._tracked_tree_matches(root, before_tree)):
        raise ValueError("Main changed while preparing candidate application; preserving unknown work")
    path = _merge_path(hooks, paths)
    op = None
    if exact_diff:
        integration.check_new_paths(root, before_tree, expected_tree)
    if candidate.get("status") == "merging":
        if current["formalization"]["main_sha"] != before:
            raise ValueError("Main changed before formal integration. Inspect main before resuming.")
        op = integration.prepare(root, path, pipeline, before, candidate, binding=_merge_binding(hooks, current),
                                 tree=expected_tree, contract_sha256=contract_api.digest(contract))
    receipt.update(before_tree=before_tree, applied_tree=expected_tree, branch=branch.stdout.strip())

    def rollback() -> None:
        """Restore only the exact controller application."""
        hooks._rollback(root, before, receipt=receipt)

    if exact_diff:
        applied = jobs.run(
            root,
            ["git", "apply", "--3way", "--index", "-"],
            cwd=root, input=exact_diff, owner="Unity", task_id=task["task_id"],
        )
        if applied.returncode:
            unmerged = hooks._git(root, "ls-files", "--unmerged", "-z")
            conflict = not unmerged.returncode and bool(unmerged.stdout)
            rollback()
            return {
                "ok": False, "error": applied.stderr.strip() or "candidate conflicts with main",
                **({"failure_kind": "merge_conflict", "failure_main_sha": before} if conflict else {}),
            }
    elif hooks._checked_tree(root, resolved) != before_tree:
        receipt.clear()
        return {"ok": False, "error": "Main differs from this empty candidate; sync_from_main and resubmit."}
    if not hooks._owned_application(root, before, receipt):
        raise ValueError("Main changed during candidate application; preserving unknown edits and commits")
    if op:
        integration.advance(path, op, "applied", tree=expected_tree)
    if project:
        if contract.get("project_baseline") is not None:
            try:
                require_pinned_inputs(root, contract["project_baseline"], allowed_new_paths={
                    *contract_api.adopted_output_paths(contract),
                    *[row["file"] for row in candidate.get("outputs", [])]})
            except ValueError as exc:
                rollback()
                return {"ok": False, "error": str(exc)}
    with contract_api.measure(timings, "workspace_seconds"):
        if project:
            try:
                layout = contract_api.workspace_layout(root)
                layout = contract_api.scoped_layout(root, layout, contract.get("project_baseline"))
            except (OSError, ValueError) as exc:
                rollback()
                return {"ok": False, "error": "project verification scope rejected candidate: " + str(exc)}
        else:
            layout = contract_api.workspace_layout(root)
    with contract_api.measure(timings, "initial_identity_seconds"):
        checked_source = contract_api.source_identity(root, layout=layout)
    checked_tree = hooks._checked_tree(root)
    no_tree_change = checked_tree == before_tree
    if not exact_diff and not no_tree_change:
        raise ValueError("source tree changed before empty candidate verification")
    if checked_source["main_sha"] != before:
        raise ValueError("main changed before candidate verification")
    build_started = time.monotonic()
    try:
        build = contract_api.build_sources(
            root, full=True, layout=layout, task_id=task["task_id"], timings=timings,
            **({"baseline": contract["project_baseline"], "tasks": [
                *contract_api.adopted_output_tasks(contract, root=root),
                *[{"lean_file": row["file"]} for row in candidate.get("outputs", [])],
            ]} if project and contract.get("project_baseline", {}).get("policy") == "changes-v1" else {}),
        )
    except OSError as exc:
        build_seconds = time.monotonic() - build_started
        rollback()
        return {
            "ok": False, "error": f"could not run lake build: {exc}",
            "build": {"returncode": None, "seconds": build_seconds},
        }
    build_seconds = time.monotonic() - build_started
    # Include the output and duration of both build passes.
    output = build["output"]
    provisional = use_provisional_review is not None and use_provisional_review(contract)
    build_record = {"returncode": build["returncode"], "seconds": build_seconds}
    if output:
        record = hooks.artifacts.store_text(
            paths.artifacts, output, kind=f"{pipeline}_formal_build",
            source="lake build + explicit source modules", producer="Unity",
            metadata={"candidate_id": candidate["candidate_id"], "task_id": task["task_id"]},
        )
        build_record.update({"artifact_id": record["artifact_id"], "sha256": record["sha256"]})
    if build["returncode"] and not provisional:
        rollback()
        return {
            "ok": False,
            "error": "lake build failed: " + hooks.artifacts.preview_text(output, 3000),
            "build": build_record,
        }
    if hooks._git(root, "diff", "--quiet").returncode:
        rollback()
        return {"ok": False, "error": "lake build changed tracked files", "build": build_record}
    staged = hooks._git(root, "diff", "--cached", "--no-ext-diff", before).stdout
    verification_started = time.monotonic()
    if provisional:
        verification = hooks._review_provisional_candidate(root, contract, task, candidate, current, build, layout)
    else:
        with verification_contract.study_revision(before, checked_tree):
            verification = hooks._review_new_declaration(
                root, task, staged, contract=contract,
                formal_tasks=list(current["formal_tasks"].values()),
                layout=layout, environment=checked_source["environment"], timings=timings,
                candidate=candidate,
            )
    verification["environment_sha256"] = contract_api.digest(checked_source["environment"])
    with contract_api.measure(timings, "postcheck_identity_seconds"):
        reviewed_source = contract_api.source_identity(root)
    if (reviewed_source != checked_source
            or hooks._checked_tree(root) != checked_tree):
        raise ValueError("source changed during candidate build or kernel inspection")
    verification["seconds"] = time.monotonic() - verification_started
    record = hooks.artifacts.store_text(
        paths.artifacts, json.dumps(verification, indent=2, sort_keys=True) + "\n",
        kind=f"{pipeline}_formal_verification", producer="Unity",
        source=f"formal task {task['task_id']}",
    )
    verification["artifact_id"] = record["artifact_id"]
    if verification.pop("project_declarations", None):
        verification["inventory_artifact"] = {"artifact_id": record["artifact_id"], "sha256": record["sha256"]}
    if verification["status"] != "passed":
        rollback()
        return {
            "ok": False,
            "error": "; ".join(verification["issues"]),
            "build": build_record,
            "verification": verification,
            "blockers": verification.get("blockers", []),
        }
    hooks.require_source_matches(paths, current)
    if not hooks._owned_application(root, before, receipt):
        raise ValueError("Main changed after verification; preserving edits/commits instead of committing an unknown tree")
    message = f"UNITY: merge {hooks.PIPELINE} task {task['task_id']}"
    if op:
        integration.advance(path, op, "verified", tree=checked_tree, message=message, build=build_record,
                            verification=verification, source=checked_source, no_tree_change=no_tree_change,
                            migration_build=build if provisional else None)
    if not no_tree_change:
        commit = hooks._git(root, "commit", "-m", message)
        if commit.returncode:
            rollback()
            return {"ok": False, "error": commit.stderr.strip() or "could not commit candidate"}
    with contract_api.measure(timings, "postcommit_identity_seconds"):
        committed_source = contract_api.source_identity(root)
    expected_source = (checked_source if no_tree_change
                       else {**checked_source, "main_sha": committed_source["main_sha"]})
    if (committed_source != expected_source
            or hooks._checked_tree(root, "HEAD") != checked_tree
            or hooks._checked_tree(root) != checked_tree):
        raise ValueError("commit changed the verified candidate source")
    verification["source_identity"] = committed_source
    return {
        "ok": True,
        "main_sha": committed_source["main_sha"],
        "build": build_record,
        "verification": verification,
        **(hooks._provisional_receipt(build) if provisional else {}),
    }


def _integrate_checked(hooks, contract_api, jobs, state_api, pipeline, paths, candidate: dict, task: dict) -> dict:
    """Integrate a candidate and collect timing data."""
    return _integrate_candidate(hooks, contract_api, jobs, state_api, pipeline, paths, candidate, task)


def _integrate_candidate(
    hooks, contract_api, jobs, state_api, pipeline, paths, candidate: dict, task: dict, *,
    project: bool = False, check_state=None,
) -> dict:
    """Check prior failures, apply the candidate and record the elapsed time."""
    if check_state is not None:
        current = state_api.load_state(paths.forum)
        check_state(current)
    root = paths.project_root
    # Keep all tracked changes that were present before this operation.
    dirty = hooks._git(root, "status", "--porcelain", "--untracked-files=no")
    if dirty.returncode or dirty.stdout.strip():
        return {"ok": False, "error": "main has tracked changes; refusing candidate merge"}
    before = hooks.worktree.main_commit(root)
    timings = {}
    started = time.monotonic()
    result = {}
    rollback_receipt = {"branch": _merge_branch(hooks, root).stdout.strip()}
    try:
        if check_state is None:
            current = state_api.load_state(paths.forum)
        if any(row.get("status") == "failed" and row.get("task_id") == candidate["task_id"]
               and (row.get("failure_context") or {}).get("cacheable")
               for row in current.get("formal_candidates", {}).values()):
            try:
                observation = contract_api.observe_failure_inputs(
                    root, current["formalization"].get("contract") or {},
                )
                previous = state_api.matching_failed_candidate(current, candidate, observation)
            except (OSError, ValueError):
                previous = None
            if previous:
                result = {"ok": False, "error": previous["error"],
                          "blockers": previous.get("blockers", []),
                          "failure_context": previous["failure_context"],
                          "verification": previous.get("verification"), "unchanged_failed": True}
                return result
        result = hooks._apply_formal_candidate(
            paths, candidate, task, timings=timings, rollback_receipt=rollback_receipt,
        )
        trial.formal_time(result)
        jobs.check_cancelled()
        blockers = result.get("blockers", [])
        if (not result.get("ok") and blockers
                and all(row.get("deterministic") is True for row in blockers)
                and (result.get("verification") or {}).get("mode") != "preflight"):
            # Main has been rolled back. Observe actual source/environment, not
            # the roster's claim or a receipt ID. A failed observation disables
            # reuse; it must not turn an IO failure into a permanent rejection.
            try:
                observation = contract_api.observe_failure_inputs(
                    root, state_api.load_state(paths.forum)["formalization"].get("contract") or {},
                )
                if observation["environment_sha256"] == (result.get("verification") or {}).get("environment_sha256"):
                    result["failure_context"] = {**observation, "cacheable": True}
            except (OSError, ValueError):
                pass
    except (OSError, ValueError, KeyError) as exc:
        hooks._rollback(root, before, receipt=rollback_receipt)
        result = {"ok": False, "error": f"candidate verification failed: {exc}",
                  "cancelled": isinstance(exc, jobs.JobCancelled)}
    finally:
        timings["total_seconds"] = time.monotonic() - started
        # Detailed profiling is telemetry, never prompt memory or acceptance
        # evidence. Failure to write it must not undo a verified commit.
        try:
            artifact = hooks.artifacts.store_text(
                paths.artifacts, json.dumps(timings, sort_keys=True) + "\n",
                kind=f"{pipeline}_formal_timings", producer="Unity",
                metadata={"candidate_id": candidate["candidate_id"], "task_id": task["task_id"]},
            )
            record = result.get("verification", result.get("build"))
            if isinstance(record, dict):
                record["timing_artifact_id"] = artifact["artifact_id"]
        except (OSError, ValueError):
            pass
    return result


def _integrate_and_record(hooks, jobs, state_api, paths, candidate: dict, task: dict, cancel_event: Event | None = None) -> dict:
    """Integrate a candidate and record the result under the merge lock."""
    return _record_merge(hooks, jobs, state_api, paths, candidate, task, cancel_event)


def _finish_operation(hooks, paths, path, op, after):
    """Finish the project update only after publication of the candidate."""
    integration.advance(path, op, "recorded", after=after)
    if hooks.PIPELINE == "bump":
        hooks._refresh_migration(paths, op.get("migration_build"))
    integration.advance(path, op, "complete")


def _record_merge(hooks, jobs, state_api, paths, candidate, task, cancel_event):
    """Keep the merge and its state update under the same lock."""
    path = _merge_path(hooks, paths)

    def record(result: dict, op=None) -> dict:
        result.pop("_migration_build", None)
        success = bool(result.get("ok"))
        if success:
            if not op or op["phase"] != "verified":
                raise ValueError("Missing verification record for the formal merge")
            integration.advance(path, op, "verified", after=result["main_sha"], verification=result["verification"])
            _check_operation(hooks, paths, state_api.load_state(paths.forum), op)
        elif op:
            if integration.position(paths.project_root, op) != "before":
                raise ValueError("Failed formal merge left unexpected changes. Inspect main before resuming.")
            integration.advance(path, op, "rejected")
        if result.get("cancelled") and state_api.pending_replan(state_api.load_state(paths.forum)):
            state_api.defer_formal_merge(paths.forum, candidate["candidate_id"], reason=result["error"])
            result = {**result, "deferred": True}
        else:
            published = state_api.finish_formal_merge(
                paths.forum, candidate["candidate_id"], success=success,
                main_sha=result.get("main_sha", ""), error=result.get("error", ""),
                build=result.get("build"), verification=result.get("verification"),
                failure_kind=result.get("failure_kind", ""),
                failure_main_sha=result.get("failure_main_sha", ""),
                blockers=result.get("blockers"), failure_context=result.get("failure_context"),
            )
            if success and published.get("stale"):
                raise ValueError("Formal merge became stale before publication. Inspect main before resuming.")
        if success:
            _finish_operation(hooks, paths, path, op, result["main_sha"])
        elif op:
            integration.advance(path, op, "restored")
        return result

    with jobs.cancellation_scope(cancel_event), ExitStack() as stack:
        try:
            stack.enter_context(hooks._merge_lock(paths.project_root))
        except jobs.JobCancelled as exc:
            # Cancellation before acquiring the lock made no source mutation.
            return record({"ok": False, "cancelled": True, "error": str(exc)})
        if integration.load(path):
            raise ValueError("Recover the interrupted formal merge before starting another merge")
        try:
            result = hooks._integrate_checked(paths, candidate, task)
        except jobs.JobCancelled as exc:
            result = {"ok": False, "cancelled": True, "error": str(exc)}
        # Leave an interrupted state write for recovery. Never reject an existing commit.
        return record(result, integration.load(path))


def _blocker_recovery_context(pipeline, blockers: list[dict]) -> str:
    """Return a short JSON preview of up to six blockers with a pointer to the full evidence."""
    preview = [{"code": str(row.get("code", ""))[:100],
                "prerequisite_id": str(row.get("prerequisite_id", ""))[:100],
                "task_ids": [str(key)[:100] for key in row.get("task_ids", [])[:6]],
                "message": str(row.get("message", ""))[:300],
                "required_action": str(row.get("required_action", ""))[:400]}
               for row in blockers[:6]]
    return (f"Showing {len(preview)} of {len(blockers)} blockers. Full evidence: "
            f"{pipeline}_task / {pipeline}_requirements.\n"
            + json.dumps(preview, ensure_ascii=False) + "\n")


def _manifest_repair_scope(hooks, state: dict, repair: dict) -> set[str]:
    """Return the repair task, the blocker tasks and all their dependents."""
    roots = {repair["task_id"]}
    roots.update(key for blocker in repair.get("blockers", []) for key in blocker.get("task_ids", []))
    return hooks._affected_tasks(state, list(roots)) & state.get("formal_tasks", {}).keys()


def _manifest_repair_pending_candidate(hooks, state_api, state: dict, repair: dict) -> bool:
    """Return True when a current candidate in the repair scope is submitted or merging."""
    scope = hooks._manifest_repair_scope(state, repair)
    return any(candidate.get("task_id") in scope
               and candidate.get("status") in {"submitted", "merging"}
               and state_api.candidate_is_current(state, candidate)
               for candidate in state.get("formal_candidates", {}).values())


def _select_manifest_repairs(hooks, state: dict, repairs: list[dict], active_inputs: set[tuple[str, str]]) -> list[dict]:
    """Select manifest repairs whose scopes do not overlap."""
    ordered = sorted(repairs, key=lambda row: (
        (row["repair_id"], row["input_sha256"]) not in active_inputs,
        row.get("status") != "open", -len(hooks._manifest_repair_scope(state, row)), row["repair_id"],
    ))
    selected, occupied = [], set()
    for repair in ordered:
        scope = hooks._manifest_repair_scope(state, repair)
        if not scope.intersection(occupied):
            selected.append(repair)
            occupied.update(scope)
    return selected


def _manifest_repair_prompt(hooks, pipeline, repair: dict) -> str:
    """Return the prompt for a focused manifest repair worker with its blockers."""
    return _manifest_prompt(hooks, pipeline, repair,
                            "correct Lean declarations or proofs when required, but do not rewrite supplied source ")


def _manifest_prompt(hooks, pipeline: str, repair: dict, instruction: str) -> str:
    """Give the worker the repair instructions for the selected source."""
    return (
        f"MANIFEST REPAIR {repair['repair_id']}: you are the focused repair worker for "
        f"task `{repair['task_id']}`. Preserve existing Lean declarations, dependent proofs, "
        f"and private work. Read {pipeline}_task and the exact blockers below. If the adopted "
        "output manifest must change, use refine_chunks with reopen_representations once; "
        "do not repeatedly submit the changed manifest against the old representation. "
        "After a refinement refresh the task and strategy generation before submitting. "
        "Reuse existing proof bytes and submit unchanged complete work when appropriate; "
        f"{instruction}"
        "or bypass fresh verification and review. "
        "If blocked, publish the precise blocker and yield_task.\n"
        + hooks._blocker_recovery_context(repair.get("blockers", []))
    )


def _critic_repair_prompt(hooks, state_api, pipeline, paths, state: dict, task_id: str, *, feedback: dict | None = None) -> str:
    """Build repair guidance from historical critic feedback for a task."""
    if feedback is None:
        feedback = state_api.critic_feedback_for_task(state, task_id)
    direct, upstream = feedback.get("direct", []), feedback.get("upstream", [])
    if not direct and not upstream:
        return ""
    sections = [
        "CRITIC REPAIR GUIDANCE — historical review evidence, not acceptance or a current machine failure. "
        "Each entry identifies its requirement, reviewed task mapping, verdict, snapshot and main commit. "
        "Compare it with the current source/task revision; the recorded failure is not proof that every "
        "current edit still has the defect. New edits and a successful build do not establish source faithfulness."
    ]
    if direct:
        sections.append(
            "DIRECT FAILED REQUIREMENTS FOR YOUR ASSIGNED TASK: read the full rationale, "
            "argument_rationale and repair_steps below. Address the identified gaps before resubmitting; "
            "do not just replay the previous proof or submit because it compiles. Explain how the current "
            "implementation addresses each applicable repair step. A shared task mapping is a diagnosis, "
            "not a claim that every mapped node independently has every defect. task_ids identify the "
            "explicit repair targets; requirement_task_ids identify the requirement's implementing nodes. "
            "An explicitly reopened dependency provider may need repair for another node's requirement. "
            "Preserve correct existing "
            "work and refine the task/representation explicitly if needed. Once the gaps are addressed, "
            "submit the candidate for normal verification and independent review; do not wait for a new "
            "critic approval before submitting."
        )
    if upstream:
        sections.append(
            "UPSTREAM FEEDBACK — NOT A NEW ASSIGNMENT: these failures concern dependencies of your task. "
            "Do not redo your already-correct result or take over a dependency's proof merely because "
            "it appears here. Keep working within your assigned task and actual readiness; if its progress "
            "depends on the upstream repair, record that precise dependency blocker and yield_task. "
            "Only an explicit assignment/refinement changes your work scope."
        )
    # artifact_read pages by byte offset. ASCII JSON escapes preserve exact
    # Unicode evidence without splitting a multibyte character between pages.
    payload = json.dumps({"task_id": task_id, "direct": direct, "upstream": upstream},
                         ensure_ascii=True, sort_keys=True, indent=2)
    compacted = hooks.artifacts.compact_text(
        paths.artifacts, payload, kind=f'{pipeline}_critic_feedback', producer="Unity", source=task_id,
        metadata={"run_id": state.get("run_id"), "task_id": task_id,
                  "direct_count": len(direct), "upstream_count": len(upstream)},
    )
    if isinstance(compacted, dict):
        sections.append(
            "The preview below is incomplete. Before editing or submitting, read the FULL feedback "
            f"artifact `{compacted['artifact_id']}` with artifact_read starting at offset 0, then follow "
            "next_offset until null. Read every rationale and repair step; do not treat the preview as "
            "the complete repair checklist."
        )
    sections.append(hooks.artifacts.format_compacted(compacted))
    return "\n\n".join(sections)


def _rejection_recovery_prompt(hooks, state_api, state: dict, author: str, task_id: str) -> str:
    """Build a recovery prompt for the latest failed candidate of the author on a task."""
    relevant = [
        item for item in state.get("formal_candidates", {}).values()
        if item.get("task_id") == task_id
        and state_api.candidate_is_current(state, item)
        and (item.get("status") == "merged" or (
            item.get("status") == "failed"
            and (state_api.author_key(item.get("author")) == state_api.author_key(author)
                 or state_api.participates(
                     state.get("strategies", {}).get(item.get("strategy_id"), {}), author))
        ))
    ]
    latest = max(relevant, key=lambda item: item.get("updated_at", item.get("created_at", 0)), default=None)
    if not latest or latest["status"] != "failed":
        return ""
    advice = ""
    if not latest.get("blockers") and (kind := _proof_failure(latest)):
        merged_at = max((row.get("updated_at", 0) for row in relevant if row["status"] == "merged"), default=0)
        failed = [row for row in relevant if row.get("updated_at", row.get("created_at", 0)) >= merged_at
                  and _proof_failure(row) == kind]
        families = {state.get("strategies", {}).get(row.get("strategy_id"), {}).get("family_key")
                    for row in failed if row.get("stage", "complete") == "complete"}
        advice = schedule.advice(latest["error"], repeats=len(failed), strategies=len(families - {None, ""}),
                                 task_id=task_id)
    evidence = " ".join(
        f"Read artifact {record['artifact_id']} for full evidence."
        for record in (latest.get("build") or {}, latest.get("verification") or {})
        if record.get("artifact_id")
    )
    return (
        f"RECOVER REJECTED CANDIDATE {latest['candidate_id']} at {latest['commit_sha']}: "
        f"{latest.get('error', '')[:2000]}\n{evidence}\n"
        + (advice + "\n" if advice else "")
        + ("EXACT BLOCKERS (may belong to other already-complete tasks):\n"
           + hooks._blocker_recovery_context(latest["blockers"])
           + "Follow each blocker's required_action. Prerequisite IDs need evidence-record/witness repairs; "
           "Lean signature or proof errors need the indicated code repair. Do not rewrite an unrelated "
           "proof or add an output merely to change the submission. Agent-reported findings do not "
           "override this checked failure. Preserve your candidate bytes.\n"
           if latest.get("blockers") else "")
        + "Fix the reported rejection before finalizing again; do not resubmit the unchanged failure. "
        "For merge conflicts, commit intended private edits, call sync_from_main, and resolve conflicts "
        "without removing accepted work. Preserve adopted declarations at their exact fully-qualified "
        "names, including namespace scope. A successful private build does not resolve an integration "
        "or declaration-identity failure. Inspect the rejected diff and evidence before new research.\n"
    )


def _formal_launch_retry_key(server, state_api, state: dict, author: str, task_id: str, previous_task: str) -> str:
    """Return a digest of the inputs that permit a new launch of preserved work."""
    identity = state_api.author_key(author)
    previous = state.get("worker_tasks", {}).get(identity, previous_task)
    return state_api.digest({
        "accepted_main": state["formalization"].get("main_sha"),
        "formalization_revision": state["formalization"].get("revision"),
        "intended_previous": previous_task,
        "actual_previous": previous,
        "tasks": {key: {
            "status": state["formal_tasks"][key].get("status"),
            "attempt": state_api.snapshot_attempt(state, author, key),
        } for key in {previous, task_id} if key in state["formal_tasks"]},
        "previous_lineage": state.get("retired_tasks", {}).get(previous, {}).get("replaced_by"),
        "previous_yielded": state_api.has_yielded(state, author, previous),
        "unresolved": server.unresolved_formal_tasks(state, author),
        "checkpoints": {key: state.get("worktree_checkpoints", {}).get(identity, {}).get(key)
                        for key in {previous, task_id} if key},
    })


def _check_operation(hooks, paths, state, op):
    """Check the original source, candidate, task, policy and actual Git state."""
    candidate = state["formal_candidates"].get(op["candidate_id"], {})
    integration.require(op, hooks.PIPELINE, candidate, _merge_binding(hooks, state))
    formal = state["formalization"]
    if (state["phase"] != "formalizing" or not hooks.state.candidate_is_current(state, candidate)
            or (candidate["status"] != "merged"
                and (formal["main_sha"] != op["before"]
                     or hooks.contract.digest(formal["contract"]) != op["contract_sha256"]))):
        raise ValueError("Formal integration no longer matches the saved task or contract")
    hooks.require_source_matches(paths, state)
    position = integration.position(paths.project_root, op)
    if op.get("after") and position != ("before" if op["no_tree_change"] else "after"):
        raise ValueError("Main no longer matches the verified formal merge")
    return candidate, position


def _recover_operation(hooks, paths, state, path, op):
    """Restore a staged patch or publish its exact verified commit once."""
    candidate, position = _check_operation(hooks, paths, state, op)
    root = paths.project_root
    if position != "after" and not (position == "before" and op.get("no_tree_change")
                                     and op["phase"] in {"verified", "recorded"}):
        if candidate["status"] == "merged" or op["phase"] == "recorded":
            raise ValueError("Published formal candidate does not match main")
        if position == "applied":
            integration.restore(root, op)
        integration.advance(path, op, "restored")
        return
    if op["phase"] not in {"verified", "recorded"} or candidate["status"] not in {"merging", "merged"}:
        raise ValueError("Missing verification for an interrupted formal merge")
    integration.verify_artifacts(root, op)
    after = hooks.worktree.main_commit(root)
    source = {**op["source"], "main_sha": after}
    if hooks.contract.source_identity(root) != source or integration.position(root, op) != position:
        raise ValueError("Formal source or build environment changed after verification")
    verification = {**op["verification"], "source_identity": source}
    if candidate["status"] == "merging":
        if op["phase"] != "verified":
            raise ValueError("Published formal merge is missing from the saved state")
        saved = hooks.state.finish_formal_merge(
            paths.forum, candidate["candidate_id"], success=True, main_sha=after,
            build=op["build"], verification=verification,
        )
        if saved.get("stale"):
            raise ValueError("Formal merge became stale during recovery")
    elif (candidate.get("main_sha") != after or state["formalization"]["main_sha"] != after
          or candidate.get("verification") != verification or candidate.get("build") != op["build"]):
        raise ValueError("Published formal evidence differs from the verified candidate")
    _finish_operation(hooks, paths, path, op, after)


def recover_interrupted_formal_merges(hooks, state_api, paths) -> None:
    """Reopen candidates whose merge was interrupted."""
    with hooks._merge_lock(paths.project_root):
        state = state_api.load_state(paths.forum)
        path = _merge_path(hooks, paths)
        op = integration.load(path)
        if op:
            with trial.observe("recovery"):
                _recover_operation(hooks, paths, state, path, op)
            state = state_api.load_state(paths.forum)
        formal = state["formalization"]
        interrupted = [
            candidate for candidate in state["formal_candidates"].values()
            if state["phase"] == "formalizing"
            and candidate.get("status") == "merging"
            and state_api.candidate_is_current(state, candidate)
        ]
        if not interrupted:
            return
        with trial.observe("recovery"):
            status = hooks._git(
                paths.project_root, "status", "--porcelain", "--untracked-files=no",
            )
            if (
                status.returncode
                or status.stdout.strip()
                or hooks.worktree.main_commit(paths.project_root) != formal["main_sha"]
            ):
                raise ValueError(
                    "Interrupted formal merge: main is dirty or differs from "
                    f"the last accepted commit {formal['main_sha']}. "
                    "Inspect and reconcile main before resuming. No changes were discarded."
                )
            for candidate in interrupted:
                state_api.finish_formal_merge(
                    paths.forum, candidate["candidate_id"], success=False,
                    error="Merge interrupted; task reopened for resubmission.",
                )


def _affected_tasks(state: dict, requested: list[str] | None) -> set[str]:
    """Return the requested tasks and all their dependents."""
    tasks = state.get("formal_tasks", {})
    affected = set(tasks) if not requested else set(requested)
    while True:
        expanded = affected | {task_id for task_id, task in tasks.items()
                               if affected.intersection(task.get("dependencies", []))}
        if expanded == affected:
            return affected
        affected = expanded


def checkpoint_replan_worktrees(hooks, server, pipeline, paths, assignments: dict, affected: set[str]) -> dict:
    """Commit unfinished work in affected worktrees before a replan and keep it with a ref."""
    from copy import deepcopy
    import uuid

    saved = deepcopy(assignments)
    with hooks._merge_lock(paths.project_root):
        for author, assignment in saved.items():
            if assignment.get("task_id") not in affected:
                continue
            with server._finalization_lock(author):
                tree = hooks._formal_worktree(paths.project_root, author)
                if assignment.get("worktree") != str(tree):
                    raise ValueError(f"Unknown worktree ownership for {author}; source preserved")
                status = hooks._git(tree, "status", "--porcelain")
                if status.returncode:
                    raise ValueError(f"Cannot checkpoint {author}'s worktree; source preserved")
                if status.stdout.strip():
                    added = hooks._git(tree, "add", "-A")
                    if added.returncode:
                        raise ValueError(added.stderr or "could not stage replan checkpoint")
                    committed = hooks._git(tree, "commit", "-m", f'UNITY: preserve obsolete {pipeline} work before replanning')
                    if committed.returncode:
                        raise ValueError(committed.stderr or "could not checkpoint replan work")
                head = hooks._git(tree, "rev-parse", "HEAD").stdout.strip()
                safe_author = re.sub(r"[^a-zA-Z0-9_-]", "_", author)
                reference = f"refs/unity/{pipeline}-checkpoints/{safe_author}/{uuid.uuid4().hex}"
                saved_ref = hooks._git(tree, "update-ref", reference, head)
                if saved_ref.returncode:
                    raise ValueError(saved_ref.stderr or "could not retain replan checkpoint")
                assignment["checkpoint"] = {"ref": reference, "commit_sha": head}
    return saved


def refresh_replanned_worktrees(hooks, server, state_api, paths, assignments: dict, state: dict) -> dict:
    """Save a checkpoint and then force sync the worktrees of assignments whose task revision
    changed.
    """
    affected = {
        assignment["task_id"] for assignment in assignments.values()
        if assignment.get("task_id") not in state.get("formal_tasks", {})
        or assignment.get("task_revision") != state["formal_tasks"][assignment["task_id"]].get("revision")
    }
    saved = hooks.checkpoint_replan_worktrees(paths, assignments, affected)
    with hooks._merge_lock(paths.project_root):
        for author, assignment in saved.items():
            if assignment.get("task_id") not in affected:
                continue
            with server._finalization_lock(author):
                current = state_api.load_state(paths.forum)
                if server.has_pending_formal_candidate(current, author):
                    raise ValueError(f"Candidate review still protects {author}'s branch; source preserved")
                if hooks.worktree.main_commit(paths.project_root) != current["formalization"]["main_sha"]:
                    raise ValueError("Main changed before replanned worktree refresh; source preserved")
                with trial.observe("synchronization"):
                    result = hooks.worktree.force_sync_from_main(paths.project_root, author)
                if not result.get("ok"):
                    raise ValueError(result.get("error") or "replanned worktree refresh failed")
    return saved


def _project_agent_runtime_env(
    pipeline,
    paths, state: dict, agent_name: str, *, task_id: str = "",
) -> dict[str, str]:
    """Return environment variables with private scratch, uv and Lake cache directories for the
    worker.
    """
    scratch = _worker_scratch(paths, state, agent_name)
    # uvx also creates transient tool environments outside its package cache.
    # Keep those writes in the already-permitted worker scratch, not the global
    # uv tools directory (which may contain Unity itself and is read-only here).
    uv_tools = scratch / "uv-tools"
    uv_bin = scratch / "uv-bin"
    lake_cache = scratch / "lake-cache"
    uv_tools.mkdir(exist_ok=True)
    uv_bin.mkdir(exist_ok=True)
    lake_cache.mkdir(exist_ok=True)
    value = str(scratch.resolve())
    # Preserve the active installation in every role, including chunking. Do
    # not resolve the Python executable itself: a venv Python may be a symlink
    # outside the venv while its sibling Unity console script is the right one.
    runtime_bin = Path(sys.executable).absolute().parent.resolve()
    result = {
        "TMPDIR": value,
        "TMP": value,
        "TEMP": value,
        "UV_TOOL_DIR": str(uv_tools.resolve()),
        "UV_TOOL_BIN_DIR": str(uv_bin.resolve()),
        # Lake 4.34 otherwise writes artifacts under the read-only elan
        # toolchain. Relocate its cache without changing artifact/build policy.
        "LAKE_CACHE_DIR": str(lake_cache.resolve()),
        "PATH": str(runtime_bin) + os.pathsep + os.environ.get("PATH", ""),
        "PIP_REQUIRE_VIRTUALENV": "true",
        "PIP_DISABLE_PIP_VERSION_CHECK": "true",
        f'UNITY_{pipeline.upper()}_PROJECT_ROOT': str(paths.project_root.resolve()),
        f'UNITY_{pipeline.upper()}_TASK_ID': task_id,
    }
    if phase := state.get("phase"):
        result[f'UNITY_{pipeline.upper()}_PROFILE'] = str(phase)
    return _install_lake_guard(pipeline, paths, state, task_id, result, project=True)


def project_prepare_chunking_draft(hooks, PlanValidationError, contract_api, state_api, paths, state: dict, payload: bytes) -> tuple[dict, dict]:
    """Parse, assemble and normalize a chunking draft."""
    try:
        draft = json.loads(payload)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise PlanValidationError("draft", str(exc), code="invalid_json") from exc
    source = state_api.formal_source(state)
    plan = {**source, "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"]}
    dag = hooks.normalize_chunking_dag(hooks.assemble_chunking_draft(state, draft), plan=plan,
                                 expected_solution_sha=source["sha256"])
    main_sha = state["formalization"]["main_sha"]
    environment = (state["formalization"].get("contract") or {}).get(
        "environment", (state.get("project_baseline") or {}).get("environment", {}))
    contract = contract_api.prepare_source_contract(
        paths, dag, state=state, environment=environment, main_sha=main_sha)
    state_api.prepare_informal_plan(state, dag, main_sha=main_sha, contract=contract)
    return dag, contract


def _tracked_tree_matches(hooks, root: Path, tree: str) -> bool:
    """Return True when the working files match every blob in the Git tree."""
    listing = hooks._git(root, "ls-tree", "-r", "-z", tree)
    object_format = hooks._git(root, "rev-parse", "--show-object-format")
    if listing.returncode or object_format.returncode:
        return False
    algorithm = object_format.stdout.strip()
    if algorithm not in {"sha1", "sha256"}:
        return False
    for entry in listing.stdout.split("\0"):
        if not entry:
            continue
        metadata, name = entry.split("\t", 1)
        mode, kind, oid = metadata.split()
        path = root / name
        if kind != "blob" or mode not in {"100644", "100755", "120000"}:
            return False  # No implicit handling of submodule work or other modes.
        if any(parent.is_symlink() for parent in path.parents if parent != root and parent.is_relative_to(root)):
            return False
        try:
            if mode == "120000":
                if not path.is_symlink():
                    return False
                payload = os.fsencode(os.readlink(path))
            else:
                if path.is_symlink() or not path.is_file():
                    return False
                executable = bool(path.stat().st_mode & 0o111)
                if executable != (mode == "100755"):
                    return False
                payload = path.read_bytes()
        except OSError:
            return False
        digest = hashlib.new(algorithm, f"blob {len(payload)}\0".encode() + payload).hexdigest()
        if digest != oid:
            return False
    return True


def _owned_application(hooks, root: Path, before: str, receipt: dict) -> bool:
    """Return True when main still holds the candidate that the controller applied."""
    head = hooks._git(root, "rev-parse", "HEAD")
    branch = _merge_branch(hooks, root)
    return (not head.returncode and head.stdout.strip() == before
            and not branch.returncode and branch.stdout.strip() == receipt.get("branch")
            and hooks._checked_tree(root) == receipt.get("applied_tree")
            and hooks._tracked_tree_matches(root, receipt["applied_tree"]))


def _project_rollback(hooks, jobs, root: Path, before: str, *, receipt: dict | None = None) -> subprocess.CompletedProcess:
    """Undo only the candidate that the controller applied to the index and working tree."""
    with jobs.cancellation_disabled():
        if not receipt or not receipt.get("applied_tree"):
            # A preflight/identity exception did not authorize changing main.
            head = hooks._git(root, "rev-parse", "HEAD")
            branch = _merge_branch(hooks, root)
            dirty = hooks._git(root, "status", "--porcelain", "--untracked-files=no")
            before_tree = hooks._checked_tree(root, before)
            if (head.returncode or head.stdout.strip() != before or dirty.returncode or dirty.stdout.strip()
                    or (receipt and receipt.get("branch") != branch.stdout.strip())
                    or hooks._checked_tree(root) != before_tree or not hooks._tracked_tree_matches(root, before_tree)):
                raise ValueError("Main changed before controller application; all edits/commits preserved. "
                                 "Stop and reconcile main before resuming.")
            return subprocess.CompletedProcess(["rollback-not-needed"], 0, "", "")
        if not hooks._owned_application(root, before, receipt):
            raise ValueError("Main no longer matches the controller-applied candidate; all edits/commits preserved. "
                             "Stop and reconcile main before resuming.")
        if receipt["applied_tree"] == receipt["before_tree"]:
            receipt.clear()
            return subprocess.CompletedProcess(["rollback-no-tree-change"], 0, "", "")
        # Git can overwrite an ignored file at a path that the patch deleted.
        integration.check_new_paths(root, receipt["applied_tree"], receipt["before_tree"])
        result = hooks._git(root, "read-tree", "-u", "-m", receipt["applied_tree"], receipt["before_tree"])
        if result.returncode:
            raise ValueError("Safe main rollback refused; all remaining work preserved. Reconcile before resuming: "
                             + (result.stderr.strip() or result.stdout.strip() or "git read-tree failed"))
        receipt.clear()
        if hooks.worktree.main_commit(root) != before:
            raise ValueError("Main HEAD changed during rollback; the commit was preserved. Reconcile before resuming.")
        return result


def _preview_candidate_tree(jobs, pipeline, root: Path, before: str, patch: str, task_id: str) -> subprocess.CompletedProcess:
    """Apply the patch to a temporary index with a three-way merge."""
    with tempfile.TemporaryDirectory(prefix=f'unity-{pipeline}-index-') as directory:
        index = str(Path(directory) / "index")
        prefix = ["env", f"GIT_INDEX_FILE={index}", "git"]
        for command, payload in ((["read-tree", before], None),
                                 (["apply", "--cached", "--3way", "-"], patch)):
            result = jobs.run(root, [*prefix, *command], cwd=root, input=payload,
                                         owner="Unity", task_id=task_id)
            if result.returncode:
                return result
        return jobs.run(root, [*prefix, "write-tree"], cwd=root,
                                  owner="Unity", task_id=task_id)


class Runtime:
    """Apply candidate changes and check worktrees."""

    _affected_tasks = staticmethod(_affected_tasks)
    _formal_task_assignments = staticmethod(_formal_task_assignments)
    _CANCEL_GRACE_SECONDS = 20.0
    _CANCEL_HARD_SECONDS = 10.0
    _checked_tree = _checked_tree
    _tracked_tree_matches = _tracked_tree_matches
    _owned_application = _owned_application
    _manifest_repair_scope = _manifest_repair_scope
    _select_manifest_repairs = _select_manifest_repairs

    def seed_chunking_draft(self, state: dict) -> dict | None:
        """Replans contain only mutable fields; source obligations stay controller-owned."""
        return seed_chunking_draft(self.state, state)

    def validate_chunking_draft(self, paths, draft_path: Path) -> dict:
        """Read-only preflight; neither acceptance nor attempt bookkeeping."""
        return validate_chunking_draft(self, self.state, paths, draft_path)

    def _git(self, project: Path, *args: str) -> subprocess.CompletedProcess:
        return _git(self.jobs, project, *args)

    def _formal_worktree(self, project_root: Path, author: str) -> Path:
        """Reuse an owned registered tree; never let generic creation erase old work."""
        return _formal_worktree(self, self.PIPELINE, project_root, author)

    def _merge_lock(self, project_root: Path):
        return _merge_lock(self.jobs, project_root)

    def _review_new_declaration(self, project_root: Path, task: dict, diff: str, *,
                                contract: dict | None = None,
                                formal_tasks: list[dict] | None = None,
                                layout: dict | None = None, environment: dict | None = None,
                                timings: dict | None = None, candidate: dict | None = None) -> dict:
        return _review_new_declaration(
            self.contract, project_root, task, diff, contract=contract, formal_tasks=formal_tasks,
            layout=layout, environment=environment, timings=timings, candidate=candidate,
        )

    def _candidate_preflight(self, state: dict, candidate: dict) -> list[dict]:
        return _candidate_preflight(self.state, state, candidate)

    def _rollback(self, root: Path, before: str, *, receipt: dict | None = None) -> subprocess.CompletedProcess:
        """Undo only the exact controller-applied index; never reset an unknown HEAD."""
        return _project_rollback(self, self.jobs, root, before, receipt=receipt)

    def _preview_candidate_tree(self, root: Path, before: str, patch: str, task_id: str) -> subprocess.CompletedProcess:
        """Resolve three-way conflicts against an isolated index, never main's files."""
        return _preview_candidate_tree(self.jobs, self.PIPELINE, root, before, patch, task_id)

    def _integrate_formal_candidate(self, paths, candidate: dict, task: dict) -> dict:
        """Apply one candidate under the merge lock (also useful for integration tests)."""
        with self._merge_lock(paths.project_root):
            return self._integrate_checked(paths, candidate, task)

    def _blocker_recovery_context(self, blockers: list[dict]) -> str:
        """Bound launch memory; full diagnostics live in the task/detail artifacts."""
        return _blocker_recovery_context(self.PIPELINE, blockers)

    def _manifest_repair_pending_candidate(self, state: dict, repair: dict) -> bool:
        return _manifest_repair_pending_candidate(self, self.state, state, repair)

    def _rejection_recovery_prompt(self, state: dict, author: str, task_id: str) -> str:
        """A current rejection takes priority over opportunistic submission nudges."""
        return _rejection_recovery_prompt(self, self.state, state, author, task_id)

    def recover_interrupted_formal_merges(self, paths) -> None:
        """Reopen clean interrupted merges; never discard ambiguous main changes."""
        return recover_interrupted_formal_merges(self, self.state, paths)

    def _normalize_requirements_import(self):
        """Load the function that checks the requirements."""
        normalize_requirements = self.inputs.normalize_requirements
        normalize_spec = self.inputs.normalize_spec
        normalize_informal_nodes = self.inputs.normalize_informal_nodes
        return normalize_requirements, normalize_spec, normalize_informal_nodes

    def read_chunking_draft(self, path: Path) -> bytes:
        """Read one bounded regular-file snapshot, never follow draft/parent symlinks."""
        PlanValidationError = self.inputs.PlanValidationError
        return read_chunking_draft(self, PlanValidationError, path)

    def chunking_diagnostic(self, exc: ValueError) -> dict:
        PlanValidationError = self.inputs.PlanValidationError
        return chunking_diagnostic(PlanValidationError, exc)

    def _integrate_and_record(self, paths, candidate: dict, task: dict, cancel_event: Event | None = None) -> dict:
        """Serialize Git integration AND state publication under the same lock."""
        return _integrate_and_record(
            self, self.jobs, self.state, paths, candidate, task, cancel_event,
        )

    def _manifest_repair_prompt(self, repair: dict) -> str:
        return _manifest_repair_prompt(self, self.PIPELINE, repair)

    def _compose_formal_task_prompt(self, *, recovery: str, resume: str, followup: str,
                                   normal: str, representation: str, repair: dict | None = None,
                                   critic_repair: str = "", direct_critic_repair: bool = False,
                                   work_context: str = "") -> str:
        # Direct semantic failures and mechanical rejection recovery take precedence
        # over opportunistic submission nudges; upstream guidance does not reassign work.
        recovering = bool(recovery) or direct_critic_repair
        return "\n".join(part for part in (
            self._manifest_repair_prompt(repair) if repair else "",
            recovery, critic_repair, work_context, "" if recovering else resume,
            normal if recovering else followup or normal, representation,
        ) if part)

    def _repair_tools(self):
        """Load the repair functions when a worker needs them."""
        repair_attempt_limit = self.reviews.repair_attempt_limit
        source_repair_turn = self.reviews.source_repair_turn
        return repair_attempt_limit, source_repair_turn

    MAX_CHUNKING_DRAFT_BYTES = 4 * 1024 * 1024

    @property
    def _server(self):
        """Get the Forum server for this pipeline."""
        return getattr(self, f"{self.PIPELINE}_server")

    def configure_forum(self, paths, profile: str) -> None:
        self._server.configure(paths.forum, paths.project_root, profile)

    def forum_brief(self, paths, profile: str, author: str, task_id: str = "") -> str:
        if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
            return ""
        self.configure_forum(paths, profile)
        try:
            brief = getattr(self._server, f"{self.PIPELINE}_brief")
            return brief(author, task_id=task_id)
        except Exception:
            return ""

    async def _cancel(
        self, agent, task: asyncio.Task, interrupt: asyncio.Event, reason: str,
        project_root: Path | None = None,
    ) -> None:
        return await _cancel(self, self.jobs, agent, task, interrupt, reason, project_root)

    def _formal_launch_retry_key(self, state: dict, author: str, task_id: str, previous_task: str) -> str:
        """Identify a retry by its task, assignment and accepted base."""
        return _formal_launch_retry_key(
            self._server, self.state, state, author, task_id, previous_task,
        )

    def checkpoint_replan_worktrees(self, paths, assignments: dict, affected: set[str]) -> dict:
        """Save the previous work before the controller updates the worktree."""
        return checkpoint_replan_worktrees(
            self, self._server, self.PIPELINE, paths, assignments, affected,
        )

    def refresh_replanned_worktrees(self, paths, assignments: dict, state: dict) -> dict:
        """Update the worktree of a stopped worker if its task revision changed."""
        return refresh_replanned_worktrees(
            self, self._server, self.state, paths, assignments, state,
        )

    def _critic_repair_prompt(self, paths, state: dict, task_id: str, *, feedback: dict | None = None) -> str:
        """Give the worker the complete review of the earlier task."""
        return _critic_repair_prompt(
            self, self.state, self.PIPELINE, paths, state, task_id, feedback=feedback,
        )

    async def _run_workers(self, worker_type, roster, paths, mcp, base_prompt, *,
                           migration=None, cleanup_error=()) -> dict:
        """Check the inputs. Start the workers and record their results."""
        if self.stop_requested(paths.project_root):
            return self.state.load_state(paths.forum)
        if migration is None:
            self.configure_forum(paths, "formalizing")
        state = self.state.load_state(paths.forum)
        if migration is not None:
            migration.require_task_identities(state)
        self.require_source_matches(paths, state)
        if migration is not None:
            self.configure_forum(paths, "formalizing")
        workers = worker_type(
            self, self.PIPELINE, self.state, self._server, self.reviews,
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
                except cleanup_error:
                    raise
                except ProviderLimit:
                    raise
                except Exception as exc:
                    self._console.print(f"[red]worker {name} failed: {exc!r}[/red]")
                workers.finish_worker(name, result, ended_normally)

        if migration is None:
            return await workers.run_round(collect_finished, self.jobs)

        def retire_siblings(finished: dict) -> None:
            """Stop work on other declarations that the same migration repair completed."""
            current = self.state.load_state(paths.forum)
            is_migration = migration.is_migration
            if is_migration(current["formalization"].get("contract") or {}):
                # A repair can also clear a sibling's diagnostic. Use
                # the same inherited stop-and-preserve handoff for its
                # worker; do not let it submit obsolete private work.
                for task_id, task in current["formal_tasks"].items():
                    if task_id != finished["task_id"] and task.get("status") == "complete":
                        workers.retire_completed_task(task_id)

        return await workers.run_round(
            collect_finished, self.jobs, retire_siblings=retire_siblings, cleanup_error_type=self.SpawnCleanupError,
        )


class SourceRuntime(Runtime):
    """Prepare tasks for the supplied source."""

    def _agent_runtime_env(self,
        paths, state: dict, agent_name: str, *, task_id: str = "",
    ) -> dict[str, str]:
        """Give autoformalization workers isolated, disposable temporary space."""
        return _source_agent_runtime_env(
            self.PIPELINE, paths, state, agent_name, task_id=task_id,
        )

    def write_formalization_plan(self, paths, candidate: dict) -> Path:
        """Mechanically scaffold the source identities the semantic DAG must cover."""
        return write_formalization_plan(self.state, paths, candidate)

    def validate_formalization_dag(self, paths, expected_solution_sha: str) -> dict:
        """Validate the semantic chunker's DAG and its binding to supplied source bytes."""
        return source_validate_formalization_dag(self, paths, expected_solution_sha)

    def _read_chunking_plan(self, paths) -> dict:
        try:
            return json.loads((paths.unity / "formalization-plan.json").read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("chunking requires a readable formalization-plan.json") from exc

    def normalize_chunking_dag(self, dag: dict, *, plan: dict, expected_solution_sha: str) -> dict:
        """Normalize an in-memory snapshot; never reread an agent's editable draft."""
        return source_normalize_chunking_dag(
            self, dag, plan=plan, expected_solution_sha=expected_solution_sha,
        )

    def assemble_chunking_draft(self, state: dict, draft: dict) -> dict:
        PlanValidationError = self.inputs.PlanValidationError
        _object = self.inputs._object
        return source_assemble_chunking_draft(PlanValidationError, _object, state, draft)

    def prepare_chunking_draft(self, paths, state: dict, payload: bytes) -> tuple[dict, dict]:
        """All editable-plan checks, using the bound environment as read-only context.

    Live environment validation remains a controller infrastructure check, not
    an instruction for the model to rewrite its DAG or run Lean builds.
    """
        PlanValidationError = self.inputs.PlanValidationError
        try:
            draft = json.loads(payload)
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise PlanValidationError("draft", str(exc), code="invalid_json") from exc
        source = self.state.formal_source(state)
        plan = {**source, "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"]}
        dag = self.normalize_chunking_dag(self.assemble_chunking_draft(state, draft), plan=plan,
                                     expected_solution_sha=source["sha256"])
        main_sha = state["formalization"]["main_sha"]
        environment = (state["formalization"].get("contract") or {}).get("environment", {})
        contract = self.contract.prepare_source_contract(
            paths, dag, state=state, environment=environment, main_sha=main_sha)
        self.state.prepare_informal_plan(state, dag, main_sha=main_sha, contract=contract)
        return dag, contract

    def _apply_formal_candidate(self, paths, candidate: dict, task: dict, *, timings: dict | None = None,
                                rollback_receipt: dict | None = None) -> dict:
        """Verify the immutable source candidate before publication."""
        return _apply_candidate(
            self, self.contract, self.inputs, self.jobs, self.state, self.PIPELINE,
            paths, candidate, task, timings=timings, rollback_receipt=rollback_receipt,
        )

    def _integrate_checked(self, paths, candidate: dict, task: dict) -> dict:
        return _integrate_checked(
            self, self.contract, self.jobs, self.state, self.PIPELINE, paths,
            candidate, task,
        )


class ProjectRuntime(Runtime):
    """Prepare tasks for the original project."""

    def _refs_import(self):
        """Get the function that reads the references."""
        _refs = self.inputs._refs
        PlanValidationError = self.inputs.PlanValidationError
        return _refs, PlanValidationError

    def _agent_runtime_env(self,
        paths, state: dict, agent_name: str, *, task_id: str = "",
    ) -> dict[str, str]:
        """Give formalization workers isolated, disposable temporary space."""
        return _project_agent_runtime_env(
            self.PIPELINE, paths, state, agent_name, task_id=task_id,
        )

    def _read_chunking_plan(self, paths) -> dict:
        try:
            return json.loads((paths.forum / "formalization-plan.json").read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("chunking requires a readable formalization-plan.json") from exc

    def normalize_chunking_dag(self, dag: dict, *, plan: dict, expected_solution_sha: str) -> dict:
        """Normalize an in-memory snapshot; never reread an agent's editable draft."""
        return project_normalize_chunking_dag(
            self, dag, plan=plan, expected_solution_sha=expected_solution_sha,
        )

    def assemble_chunking_draft(self, state: dict, draft: dict) -> dict:
        PlanValidationError = self.inputs.PlanValidationError
        _object = self.inputs._object
        return project_assemble_chunking_draft(PlanValidationError, _object, state, draft)

    def prepare_chunking_draft(self, paths, state: dict, payload: bytes) -> tuple[dict, dict]:
        """All editable-plan checks, using the bound environment as read-only context.

    Live environment validation remains a controller infrastructure check, not
    an instruction for the model to rewrite its DAG or run Lean builds.
    """
        PlanValidationError = self.inputs.PlanValidationError
        return project_prepare_chunking_draft(
            self, PlanValidationError, self.contract, self.state, paths, state, payload,
        )

    def _pinned_inputs_import(self):
        """Get the function that checks the original project inputs."""
        require_pinned_inputs = self.project.require_pinned_inputs
        return require_pinned_inputs

    def write_formalization_plan(self, paths, candidate: dict) -> Path:
        """Mechanically scaffold the source identities the semantic DAG must cover."""
        plan = _plan_inputs(candidate)
        state = self.state.load_state(paths.forum)
        baseline = ((state["formalization"].get("contract") or {}).get("project_baseline")
                    or state.get("project_baseline"))

        if baseline and self.PIPELINE == "bump" and self.migration.is_migration(baseline):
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
        _plan_history(plan, state)
        path = paths.forum / "formalization-plan.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n")
        return path

    def validate_formalization_dag(self, paths, expected_solution_sha: str) -> dict:
        """Check that the task graph refers to the correct source."""
        dag_path = paths.forum / "dag.json"
        try:
            dag = json.loads(dag_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"chunking did not produce a readable {self.PIPELINE.title()} dag.json") from exc
        return self.normalize_chunking_dag(dag, plan=self._read_chunking_plan(paths),
                                      expected_solution_sha=expected_solution_sha)

    _use_provisional_review = None
    _check_task_identities = None

    def _apply_formal_candidate(self, paths, candidate: dict, task: dict, *, timings: dict | None = None,
                                rollback_receipt: dict | None = None) -> dict:
        """Check the candidate before the commit."""
        return _apply_candidate(
            self, self.contract, self.inputs, self.jobs, self.state, self.PIPELINE, paths, candidate, task,
            timings=timings, project=True, rollback_receipt=rollback_receipt,
            use_provisional_review=self._use_provisional_review,
        )

    def _integrate_checked(self, paths, candidate: dict, task: dict) -> dict:
        """Apply the checked change and record the time."""
        return _integrate_candidate(
            self, self.contract, self.jobs, self.state, self.PIPELINE, paths, candidate, task,
            project=True, check_state=self._check_task_identities,
        )


def _worker_prompt(hooks, pipeline, roster, agent, brief, base_prompt, tools_prompt, context):
    """Add the Forum brief and the library context to the worker prompt."""
    system = hooks._preamble(agent, roster, icrl_enabled=False)
    if brief:
        system += f"\n{pipeline.capitalize()} workspace brief (refresh with {pipeline}_brief):\n{brief}\n"
    system += base_prompt + "\n\n" + tools_prompt
    if context:
        system += "\n\n" + context
    return system


class FormalWorkers:
    """Keep the workers and the pending checks for one formalization round."""

    def __init__(self, hooks, pipeline, state_api, server, reviews, roster, paths, mcp, base_prompt):
        """Restore pending work and prepare a separate worktree for each worker."""
        self.hooks = hooks
        self.pipeline = pipeline
        self.state_api = state_api
        self.server = server
        self.reviews = reviews
        self.roster = roster
        self.paths = paths
        self.mcp = mcp
        self.base_prompt = base_prompt
        self.tools_prompt = self.hooks.load_prompt(f"{self.hooks.PIPELINE.upper()}_FORMALIZING_TOOLS")
        self.context = self.hooks.library.library_context()
        self.subagents = self.hooks.library.library_subagents()
        self.agents = {agent.name: agent for agent in self.roster.agents}
        self.agent_names = {self.state_api.author_key(name): name for name in self.agents}
        self.worktrees: dict[str, Path] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.stopping: dict[str, asyncio.Task] = {}
        self.roles: dict[str, str] = {}
        self.repair_issues: dict[str, str] = {}
        self.repair_exhausted: dict[str, set[str]] = {}
        self.review_inputs: dict[str, tuple[str, str]] = {}
        self.integration: asyncio.Task | None = None
        self.integration_candidate: dict = {}
        self.integration_cancel: Event | None = None
        self.interrupts: dict[str, asyncio.Event] = {}
        self.worker_targets: dict[str, str] = {}
        self.worker_revisions: dict[str, tuple[str, int]] = {}
        self.worker_attempts: dict[str, dict] = {}
        self.interrupted_workers: set[str] = set()
        self.blocked_launches: dict[str, str] = {}
        self.blocked_launch_keys: dict[tuple[str, str], str] = {}
        self.submission_nudges: set[tuple[str, str, str]] = set()
        self.manifest_attempts: dict[str, dict] = {}
        self.activity = {"worker_launches": 0, "integrations": 0, "review_launches": 0, "source_repairs": 0}
        # Persisted states can predate merge-time rejection reconciliation. Repair
        # that bookkeeping before deciding whether any work is dispatchable.
        state = self.state_api.reconcile_rejected_representations(self.paths.forum)
        self.reviews.recover_representation_reviews(self.paths.forum)
        # A prior controller may have stopped between starting an attempt and
        # recording its end. Do not let restarts repeat that author/input forever.
        for repair in self.state_api.current_manifest_repairs(state):
            for attempt in repair.get("attempts", []):
                if attempt.get("status") == "started":
                    self.state_api.finish_manifest_repair_attempt(
                        self.paths.forum, repair["repair_id"], attempt["author"], "interrupted",
                    )
        # Target notifications may arrive while verification runs in another thread.
        # Consume them separately: refreshing assignments must not consume candidates.
        self.target_events_seen = {event["event_id"] for event in state.get("events", [])}
        self.worker_targets.update({
            self.agent_names[key]: target for key, target in state.get("worker_tasks", {}).items()
            if key in self.agent_names
        })

        for agent in self.roster.agents:
            tree = self.hooks._formal_worktree(self.paths.project_root, agent.name)
            self.hooks.worktree.symlink_lake_cache(tree, self.paths.project_root)
            self.hooks.worktree.link_runtime_state(tree, self.paths.project_root)
            self.worktrees[agent.name] = tree

    def participating_strategy(self, current: dict, name: str, task_id: str = "") -> dict | None:
        """Find a current strategy for the worker. Prefer a strategy that the worker owns."""
        matches = [
            strategy for strategy in current.get("strategies", {}).values()
            if strategy.get("phase") == "formalizing"
            and self.state_api.strategy_is_current(current, strategy)
            and strategy.get("status") == "claimed"
            and self.state_api.participates(strategy, name)
            and (not task_id or strategy.get("target") == task_id)
        ]
        return next((strategy for strategy in matches
                     if self.state_api.author_key(strategy.get("owner")) == self.state_api.author_key(name)),
                    matches[0] if matches else None)

    def active_target(self, name: str) -> str:
        # Keep the actual launch target through stop-job cleanup, even after
        # completion consumes the attempt snapshot or registration changes hints.
        """Return the task for the current attempt, including the time necessary for cleanup."""
        return self.worker_revisions.get(name, (self.worker_targets.get(name, ""), 0))[0]

    def refresh_worker_targets(self, current: dict) -> None:
        """Update the task assignments from new Forum events."""
        for event in self.state_api.events_after(current, self.target_events_seen):
            self.target_events_seen.add(event["event_id"])
            if event.get("kind") not in {"strategy_registered", "strategy_claimed", "strategy_assisted"}:
                continue
            strategy = current.get("strategies", {}).get(event.get("strategy_id"), {})
            author = self.agent_names.get(self.state_api.author_key(event.get("author")))
            if (author and event.get("phase") == "formalizing"
                    and self.state_api.strategy_is_current(current, strategy)):
                self.worker_targets[author] = event.get("target", "")
        for name in self.agents:
            # Registering an alternative is not abandoning an owned strategy.
            # Paused participation also pins workers while a candidate is queued.
            unresolved = self.server.unresolved_formal_tasks(current, name)
            if unresolved and self.worker_targets.get(name) not in unresolved:
                strategy = self.participating_strategy(current, name)
                self.worker_targets[name] = strategy["target"] if strategy else unresolved[0]

    def request_stop(self, name: str, reason: str) -> None:
        """Request a stop for a running worker. Keep only one stop request for each worker."""
        running = self.tasks.get(name)
        if running is not None and not running.done() and name not in self.stopping:
            self.interrupted_workers.add(name)
            self.stopping[name] = asyncio.create_task(
                self.hooks._cancel(self.agents[name], running, self.interrupts[name], reason, self.paths.project_root),
                name=f"{self.pipeline}:stop:{name}",
            )

    def manifest_repairs(self, current: dict) -> list[dict]:
        """Select the repairs that apply to the current manifest."""
        return self.hooks._select_manifest_repairs(current, self.state_api.current_manifest_repairs(current),
            {(row["repair_id"], row["input_sha256"]) for row in self.manifest_attempts.values()})

    def reconcile_manifest_workers(self, current: dict) -> None:
        """Stop workers if a repair changes their input or requires their worktree."""
        repairs = self.manifest_repairs(current)
        for key in list(self.blocked_launches):
            if key.startswith("manifest:"):
                self.blocked_launches.pop(key)
        live = {(row["repair_id"], row["input_sha256"]) for row in repairs}
        for name, repair in self.manifest_attempts.items():
            if (repair["repair_id"], repair["input_sha256"]) not in live:
                self.request_stop(name, "manifest repair input changed; refresh current task evidence")
        for repair in repairs:
            if self.hooks._manifest_repair_pending_candidate(current, repair):
                continue  # Exact queued work gets its normal integration first.
            scope = self.hooks._manifest_repair_scope(current, repair)
            for name in list(self.tasks):
                if self.roles.get(name) != "formalizing" or self.active_target(name) not in scope:
                    continue
                owned = self.manifest_attempts.get(name, {})
                if (owned.get("repair_id"), owned.get("input_sha256")) != (
                        repair["repair_id"], repair["input_sha256"]):
                    self.request_stop(name, "focused manifest repair; preserving competing proof work")
            tried = {self.state_api.author_key(row["author"]) for row in repair.get("attempts", [])}
            if (repair.get("status") == "open" and set(self.agent_names) <= tried
                    and not any(row.get("status") == "started" for row in repair.get("attempts", []))):
                self.state_api.mark_manifest_repair_exhausted(self.paths.forum, repair["repair_id"])
                repair["status"] = "exhausted"
            if repair.get("status") == "exhausted":
                self.blocked_launches[f"manifest:{repair['task_id']}"] = "All configured authors attempted the current manifest repair."

    def launch_manifest_repair(self, current: dict, name: str, task_id: str) -> tuple[bool, dict | None]:
        """Check whether the worker can start the repair. Return the decision and the selected
        repair.
        """
        relevant = [row for row in self.manifest_repairs(current)
                    if task_id in self.hooks._manifest_repair_scope(current, row)]
        if not relevant:
            return True, None
        repair = relevant[0]
        if (repair["task_id"] != task_id or repair.get("status") != "open"
                or self.hooks._manifest_repair_pending_candidate(current, repair)
                or any(self.state_api.author_key(row["author"]) == self.state_api.author_key(name)
                       for row in repair.get("attempts", []))):
            return False, None
        scope = self.hooks._manifest_repair_scope(current, repair)
        if any(self.active_target(owner) in scope for owner in self.stopping):
            return False, None
        if any(self.roles.get(owner) == "formalizing" and not running.done() and self.active_target(owner) in scope
               for owner, running in self.tasks.items()):
            return False, None
        return True, repair

    def worktree_changes(self, name: str) -> tuple[str, str]:
        """Return the Git status and a hash of the status and the changes."""
        status = self.hooks._git(
            self.worktrees[name], "status", "--porcelain", "--untracked-files=all"
        ).stdout.strip()
        diff = self.hooks._git(self.worktrees[name], "diff", "HEAD", "--binary").stdout
        return status, hashlib.sha256((status + "\n" + diff).encode()).hexdigest()

    def forget_blocked_launches(self, name: str) -> None:
        """Remove the previous reasons that prevented this worker from starting."""
        for pair in list(self.blocked_launch_keys):
            if pair[0] == name:
                self.blocked_launch_keys.pop(pair)

    def launch(self, name: str, task_id: str, followup: str = "", *, context_note: str = "") -> None:
        """Prepare the worktree and start one worker for the selected task."""
        if self.integration is not None or name in self.stopping:
            return  # Worktree preparation takes merge.lock; never block this event loop on a review.
        if name in self.tasks:
            return
        current = self.state_api.load_state(self.paths.forum)
        formal_task = current["formal_tasks"].get(task_id)
        allowed, repair = self.launch_manifest_repair(current, name, task_id)
        if not allowed:
            return
        eligible = (self.state_api.repair_available_to(
            current, name, task_id, repair["repair_id"], repair["input_sha256"],
        ) if repair else self.state_api.task_available_to(current, name, task_id))
        if (not formal_task or not eligible
                or self.server.has_pending_formal_candidate(current, name)
                or self.state_api.source_issues_blocking_task(current, task_id)):
            return
        # Prospective/global accounting is not a command to stop proof search.
        # Focus repair work only after a current candidate actually failed it.
        repair_blockers = [row for row in self.server.verification_blockers(current, task_id)
                           if row.get("candidate_id") and row.get("prerequisite_id")]
        if self.pipeline != "solve":
            source_evidence_repair = ""
        if repair_blockers:
            if any(not running.done() and self.roles.get(owner) == "formalizing" and self.active_target(owner) == task_id
                   for owner, running in self.tasks.items()):
                return  # One focused repair, not another full proof swarm.
            if self.pipeline == "solve":
                followup = (
                    "SOURCE EVIDENCE REPAIR: retain existing proof work. Resolve these exact prerequisite "
                    "records, including those belonging to other completed tasks. Use refine_chunks and "
                    "read their requirements; adding unrelated outputs or resubmitting unchanged bytes "
                    "cannot fix a prerequisite record. If you cannot repair it, yield_task with the blocker.\n"
                    + self.hooks._blocker_recovery_context(repair_blockers) + followup
                )
            else:
                source_evidence_repair = (
                    "SOURCE EVIDENCE REPAIR: retain existing proof work. Resolve these exact prerequisite "
                    "records, including those belonging to other completed tasks. Use refine_chunks and "
                    "read their requirements; adding unrelated outputs or resubmitting unchanged bytes "
                    "cannot fix a prerequisite record. If you cannot repair it, yield_task with the blocker.\n"
                    + self.hooks._blocker_recovery_context(repair_blockers)
                )
        pair = (name, task_id)
        retry_key = self.hooks._formal_launch_retry_key(current, name, task_id, self.worker_targets.get(name, ""))
        if self.blocked_launch_keys.get(pair) == retry_key:
            return
        prepared = self.server.prepare_formal_worktree(
            name, previous_task=self.worker_targets.get(name, ""), next_task=task_id,
            expected_revision=current["formalization"]["revision"],
            **({"repair_id": repair["repair_id"], "repair_input_sha256": repair["input_sha256"]}
               if repair else {}),
        )
        if not prepared["ok"]:
            # Preparation can publish a checkpoint before reporting a block;
            # do not mistake its own bookkeeping for a fresh retry trigger.
            self.blocked_launch_keys[pair] = self.hooks._formal_launch_retry_key(
                self.state_api.load_state(self.paths.forum), name, task_id, self.worker_targets.get(name, ""),
            )
            self.blocked_launches[name] = prepared.get("error", prepared.get("reason", "worktree unavailable"))
            self.hooks._console.print(f"[yellow]preserving {name}'s worktree: {prepared.get('reason', '')}[/yellow]")
            return
        self.forget_blocked_launches(name)
        self.blocked_launches.pop(name, None)
        # Preparation may synchronize source while Forum events arrive. Capture
        # the actual attempt, not the mutable target inferred from later claims.
        current = self.state_api.load_state(self.paths.forum)
        allowed, refreshed_repair = self.launch_manifest_repair(current, name, task_id)
        if not allowed or any((repair or {}).get(key) != (refreshed_repair or {}).get(key)
                              for key in ("repair_id", "input_sha256")):
            return  # Preparation can race with a corrected submission or refinement.
        repair = refreshed_repair
        eligible = (self.state_api.repair_available_to(
            current, name, task_id, repair["repair_id"], repair["input_sha256"],
        ) if repair else self.state_api.task_available_to(current, name, task_id))
        if not eligible:
            return
        if repair:
            started = self.state_api.begin_manifest_repair_attempt(
                self.paths.forum, repair["repair_id"], name, input_sha256=repair["input_sha256"],
            )
            if started.get("status") != "started":
                return
            repair = started["repair"]
            self.manifest_attempts[name] = repair
        formal_task = current["formal_tasks"][task_id]
        self.worker_targets[name] = task_id
        self.worker_revisions[name] = (task_id, formal_task.get("revision", 0))
        self.worker_attempts[name] = self.state_api.snapshot_attempt(current, name, task_id)
        self.worker_attempts[name]["candidate_ids"] = list(current.get("formal_candidates", {}))
        self.interrupted_workers.discard(name)
        agent = self.agents[name]
        brief = self.hooks.forum_brief(self.paths, "formalizing", name, task_id=task_id)
        system = _worker_prompt(
            self.hooks, self.hooks.PIPELINE, self.roster, agent, brief, self.base_prompt, self.tools_prompt, self.context,
        )
        strategy = self.participating_strategy(current, name, task_id)
        dirty, _ = self.worktree_changes(name)
        if self.pipeline != "solve":
            critic_feedback = self.state_api.critic_feedback_for_task(current, task_id)
            direct_critic_repair = bool(critic_feedback["direct"])
            critic_repair = self.hooks._critic_repair_prompt(self.paths, current, task_id, feedback=critic_feedback)
            # Checked prerequisite failures can belong to a different author's
            # candidate. Keep their mandatory repair instructions even when direct
            # semantic feedback suppresses the opportunistic followup prompt.
            recovery = "\n".join(part for part in (
                self.hooks._rejection_recovery_prompt(current, name, task_id), source_evidence_repair,
            ) if part)
            recovering = bool(recovery) or direct_critic_repair
        resume = ""
        if strategy:
            resume += (
                f"Resume your currently claimed strategy `{strategy['strategy_id']}`. Do not "
                "register or claim a replacement unless you explicitly abandon this strategy. "
            )
        if dirty:
            resume += (
                "Your worktree contains uncommitted or untracked files. Inspect the source diff "
                "and any new Lean files before new research; scratch notes alone are not a candidate. "
                "If the target is complete, call `finalize_formalization` immediately. "
            )
        if self.pipeline == "solve":
            if prepared.get("sync_warning"):
                resume += prepared["sync_warning"] + " "
            strategy_instruction = (
                "Continue the claimed strategy for this task. "
                if strategy else
                "Claim a suitable existing unclaimed strategy, or register one only when your approach "
                "is materially different. You may investigate or edit before registering, but claim a "
                "strategy before finalizing. "
            )
            recovery = self.hooks._rejection_recovery_prompt(current, name, task_id)
            if recovery and prepared.get("sync_warning"):
                recovery += prepared["sync_warning"] + " "
        else:
            # Recovery suppresses the old "resume/finalize immediately" nudges, not
            # the worker's ownership, preserved edits or synchronization warnings.
            work_context = [context_note] if context_note else []
            if recovering and strategy:
                work_context.append(
                    f"Your currently claimed strategy is `{strategy['strategy_id']}`. Preserve its work "
                    "and reassess the approach against the repair guidance. Explicitly abandon it before "
                    "claiming a replacement strategy."
                )
            if recovering and dirty:
                work_context.append(
                    "Your worktree contains uncommitted or untracked files. Inspect and preserve the source "
                    "diff and new Lean files before editing; scratch notes alone are not a candidate."
                )
            if prepared.get("sync_warning"):
                work_context.append(prepared["sync_warning"])
            strategy_instruction = (
                ("Reassess the claimed strategy against the repair guidance before continuing. "
                 if recovering else "Continue the claimed strategy for this task. ") if strategy else
                "Claim a suitable existing unclaimed strategy, or register one only when your approach "
                "is materially different. You may investigate or edit before registering, but claim a "
                "strategy before finalizing. "
            )
        if formal_task.get("representation", {}).get("status") == "adopted":
            representation_instruction = (
                "This task's Lean representation is already adopted. Work on its remaining "
                "proof/construction and unfinished prerequisites; do not resubmit the unchanged "
                "representation. Submit `stage='complete'` when the implementation and required "
                "proofs are ready. If the adopted encoding is incorrect, use `refine_chunks` with "
                "`reopen_representations` before revising it. If concretely blocked and ending "
                "the attempt, call `yield_task` with the precise blocker. An `already_adopted` "
                "response queues no candidate or review interrupt: continue useful proof work "
                "or yield, rather than submitting the same representation again. "
            )
        else:
            representation_instruction = (
                "Choose Lean representations as needed. Submit explicit outputs with "
                "`finalize_formalization`; stage='representation' shares checked statements/definitions "
                "before proofs, while stage='complete' implements the whole node "
                "(and can adopt its outputs directly). "
            )
        normal_task_prompt = (
            f"Your current formalization target is task `{task_id}`: "
            f"{formal_task.get('description', '')}. Current adopted outputs: "
            f"{formal_task.get('outputs', [])}. Its formalization source references are "
            f"{formal_task.get('source_components', [])}. Statement prerequisites are available; "
            "proof-only dependencies may still be unfinished. "
            f"Refresh {self.pipeline}_brief. " + strategy_instruction +
            "Edit in your worktree using MCP tools while iterating: prefer compatible Axle tools "
            "when enabled over equivalent Lean LSP tools, and Lean LSP for local goals and diagnostics. "
            "Use direct shell checks only as a fallback or when compiled artifacts are needed. "
            "Unity will commit the "
            "exact source and perform the sole authoritative full build in main. Publish useful Lean/API findings "
        )
        if self.pipeline == "solve":
            normal_task_prompt += (
                "as you work. The accepted PROOF.tex and original UNITY.md are read-only. "
                "Use report_source_issue for suspected paper defects. A corrected paper must go through "
                "propose_source_fix and independent solution review, or reopen_solving for further "
                "informal work. submit_source_repair records evidence, not permission to change the "
                "accepted mathematics. Use refine_chunks for graph/encoding revisions."
            )
            task_prompt = self.hooks._compose_formal_task_prompt(
                recovery=recovery, resume=resume, followup=followup, normal=normal_task_prompt,
                representation=representation_instruction, repair=repair,
            )
        else:
            normal_task_prompt += (
                "as you work. Supplied documents are read-only. Use report_source_issue for source defects, "
                "and submit_source_repair with evidence when you can repair the issue directly. "
                f"Do not change the source or silently {'bump' if self.pipeline == 'bump' else 'formalize'} a different result. "
                "Use refine_chunks for explicit graph/interpretation revisions; use source repair for source defects."
            )
            if self.pipeline == "bump":
                if formal_task.get("migration"):
                    migration = formal_task["migration"]
                    representation_instruction = (
                        "Preserve the original declaration's meaning and existing trust dependencies. "
                        "Submit this task's repair with `finalize_formalization`, stage='complete'. "
                        "The controller records an integrated repair provisionally; whole-scope native "
                        "verification and independent review determine migration acceptance. "
                    )
                    normal_task_prompt = (
                        f"Repair declaration task `{task_id}`: {formal_task.get('description', '')}. "
                        f"Original identities: {migration.get('original_ids', [])}; "
                        f"source file: {migration.get('path')}; module: {migration.get('module')}. "
                        f"Current outputs: {formal_task.get('outputs', [])}. "
                        "Refresh bump_brief and bump_task for exact compiler diagnostics, original "
                        "obligations and declared prerequisites. " + strategy_instruction +
                        "Edit in your own worktree. Independent declarations in the same file can be "
                        "assigned to other workers; keep your patch scoped to this task and its explicit "
                        "refinement. Submit a repaired declaration even when unrelated declarations in "
                        "the file still fail. Unity serializes integration and checks each exact patch. "
                        "Use enabled Axle or Lean tools for local goals and diagnostics and direct shell "
                        "checks when compiled artifacts are needed. Publish useful compatibility findings. "
                        "Use refine_chunks for explicit dependency or correspondence changes; preserve "
                        "all original obligations. If concretely blocked and ending the attempt, call "
                        "yield_task with the exact blocker."
                    )
            task_prompt = self.hooks._compose_formal_task_prompt(
                recovery=recovery, resume=resume, followup=followup, normal=normal_task_prompt,
                representation=representation_instruction, repair=repair,
                critic_repair=critic_repair, direct_critic_repair=direct_critic_repair,
                work_context="\n".join(work_context),
            )
        if not (repair or repair_blockers or recovery or followup or (self.pipeline != "solve" and direct_critic_repair)):
            parallel = not strategy and any(self.roles.get(owner) == "formalizing" and not running.done()
                                            and self.active_target(owner) == task_id
                                            for owner, running in self.tasks.items())
            hint = schedule.advice(_migration_errors(current).get(task_id, ""), parallel=parallel, task_id=task_id)
            if hint:
                task_prompt += "\n" + hint
        checkpoint = prepared.get("checkpoint") or prepared.get("parked_checkpoint")
        if checkpoint:
            task_prompt += (
                f"\nPreserved work for task `{checkpoint['task_id']}` is checkpointed at "
                f"`{checkpoint['ref']}` ({checkpoint['commit_sha']}). Read artifact "
                f"`{checkpoint['manifest_artifact']}` before reusing its source or ignored files. "
                "Reuse only work relevant to the current task."
            )
        event = asyncio.Event()
        self.interrupts[name] = event
        self.roles[name] = "formalizing"
        self.tasks[name] = asyncio.create_task(
            self.hooks.spawn(
                agent, system, task_prompt, self.worktrees[name], self.mcp,
                subagents=self.subagents, interrupt_event=event,
                log_context={
                    "command": self.hooks.PIPELINE, "run_id": current.get("run_id"), "phase": "formalizing",
                    "task_id": task_id, "role": "bumpr" if self.pipeline == "bump" else "formalizer",
                },
                env_overrides=self.hooks._agent_runtime_env(self.paths, current, name, task_id=task_id),
                own_process_group=True,
                mcp_profile=self.pipeline,
            ),
            name=f"{self.hooks.PIPELINE}:formalizing:{name}:{task_id}",
        )
        self.activity["worker_launches"] += 1

    def launch_idle(self) -> None:
        """Assign available work to idle workers in the order that the pipeline specifies."""
        if self.integration is not None:
            return
        # An unrelated merge changes dispatch context, not the rejected
        # semantic input's retry budget. Refresh that context before scheduling
        # or concluding that the round has no runnable work.
        current = self.state_api.reconcile_rejected_representations(self.paths.forum)
        if current.get("phase") != "formalizing" or self.state_api.pending_replan(current):
            return
        self.refresh_worker_targets(current)
        self.reconcile_manifest_workers(current)
        repair_attempt_limit, source_repair_turn = self.hooks._repair_tools()
        # Review the newly adopted interface before its dependent proof work.
        # Use idle configured capacity and an independent author when available.
        for review in self.reviews.pending_representation_reviews(current):
            if review["input_sha256"] in {key for _, key in self.review_inputs.values()}:
                continue
            tried = self.reviews.attempted_reviewers(review)
            available = [name for name in self.agents if name not in self.tasks and name not in self.stopping
                         and self.state_api.author_key(name) not in tried
                         and not self.server.has_pending_formal_candidate(current, name)]
            available.sort(key=lambda name: self.state_api.author_key(name)
                           == self.state_api.author_key(review.get("representation_author")))
            if not available:
                continue
            name = available[0]
            self.review_inputs[name] = (review["task_id"], review["input_sha256"])
            self.roles[name] = "representation_review"
            self.interrupts[name] = asyncio.Event()
            self.tasks[name] = asyncio.create_task(self.reviews.representation_review_turn(
                self.agents[name], self.roster, self.paths, review["task_id"], interrupt_event=self.interrupts[name],
            ), name=f"{self.pipeline}:representation_review:{name}:{review['task_id']}")
            self.activity["review_launches"] += 1
        issues = self.state_api.ready_source_issues(current)
        assigned_issues = set(self.repair_issues.values())
        for name in self.agents:
            if name in self.tasks or name in self.stopping or self.server.has_pending_formal_candidate(current, name):
                continue
            issue = next((item for item in issues if item["issue_id"] not in assigned_issues
                          and name not in self.repair_exhausted.get(item["issue_id"], set())), None)
            if issue is None:
                continue
            issue_id = issue["issue_id"]
            assigned_issues.add(issue_id)
            self.repair_issues[name] = issue_id
            self.roles[name] = "source_repair"
            self.interrupts[name] = asyncio.Event()
            self.tasks[name] = asyncio.create_task(source_repair_turn(
                self.agents[name], self.roster, self.paths, issue_id, repair_attempt_limit(),
                interrupt_event=self.interrupts[name],
            ), name=f"{self.pipeline}:source_repair:{name}:{issue_id}")
            self.activity["source_repairs"] += 1
        # Repair work is a focused target, not another general proof assignment.
        # Trying it here lets a later eligible author take over after a yield;
        # central launch/worktree guards still preserve unresolved private work.
        for repair in self.manifest_repairs(current):
            if repair.get("status") != "open":
                continue
            # Resume the root's private proof work before moving a dependent's
            # checkpointed worktree back to its rejected prerequisite.
            owners = sorted(self.agents, key=lambda name: (
                self.worker_targets.get(name) != repair["task_id"],
                self.participating_strategy(current, name, repair["task_id"]) is None,
            ))
            for name in owners:
                if name in self.tasks or name in self.stopping:
                    continue
                self.launch(name, repair["task_id"])
                if name in self.tasks:
                    break
        ready = self.state_api.ready_formal_tasks(current)
        if not ready:
            return
        idle = [name for name in self.agents if name not in self.tasks and name not in self.stopping]
        ready_ids = {formal_task["task_id"] for formal_task in ready}
        unassigned = []
        for name in idle:
            if self.server.has_pending_formal_candidate(current, name):
                continue
            previous = self.worker_targets.get(name, "")
            successors = current.get("retired_tasks", {}).get(previous, {}).get("replaced_by", [])
            successor = next((key for key in successors if key in ready_ids), None)
            if successor:
                if self.pipeline == "solve":
                    self.launch(name, successor, "Your prior informal node was replaced. Read solve_task "
                           "for this successor and its lineage. Your worktree was preserved; reuse relevant "
                           "work, then claim a strategy for this node before finalizing.")
                else:
                    self.launch(name, successor, context_note=f"Your prior informal node was replaced. Read {self.pipeline}_task "
                           "for this successor and its lineage. Your worktree was preserved; reuse relevant "
                           "work, then claim a strategy for this node before finalizing.")
                continue
            # Unregistered edits are work too. Keep their target rather than
            # assigning the worker to a different ready task and resetting it.
            if current["formal_tasks"].get(previous, {}).get("status") == "pending":
                if previous in ready_ids and self.state_api.task_available_to(current, name, previous):
                    self.launch(name, previous)
                    continue
                if not self.server.unresolved_formal_tasks(current, name):
                    prerequisites = self.server.ready_statement_prerequisites(current, previous)
                    if self.state_api.has_yielded(current, name, previous):
                        # The worker may help its declared proof prerequisites,
                        # even though their statements were already available.
                        dependencies = current["formal_tasks"][previous].get("dependencies", [])
                        prerequisites = sorted(ready, key=lambda task: task["task_id"] not in dependencies)
                    active = [self.active_target(owner) for owner, running in self.tasks.items()
                              if not running.done() and self.roles.get(owner) == "formalizing"]
                    for _, prerequisite in self.hooks._formal_task_assignments(
                        prerequisites, [name], active,
                        available_to=lambda owner, target: self.state_api.task_available_to(current, owner, target),
                    ):
                        # prepare_formal_worktree rechecks under locks and permits
                        # this move only with no private edits/commits to discard.
                        self.launch(name, prerequisite)
                continue
            strategy = self.participating_strategy(current, name)
            if strategy and strategy.get("target") in ready_ids:
                if not previous:
                    # Existing claims/assistance on runtime entry are resumes,
                    # not a request to abandon unresolved work for a new task.
                    self.worker_targets[name] = strategy["target"]
                self.launch(name, strategy["target"])
                continue
            if self.server.unresolved_formal_tasks(current, name):
                continue  # Includes assistants paused for somebody else's candidate.
            unassigned.append(name)
        active_targets = [
            self.active_target(name)
            for name, running in self.tasks.items()
            if not running.done() and self.roles.get(name) == "formalizing"
        ]
        if not unassigned:
            return
        evidence = _formal_evidence(self.state_api, current)
        for name in unassigned:
            eligible = [task["task_id"] for task in ready
                        if self.state_api.task_available_to(current, name, task["task_id"])]
            if not eligible:
                continue
            ranked = schedule.rank(eligible, current["formal_tasks"], active=active_targets, evidence=evidence)
            ordered = [current["formal_tasks"][key] for key in ranked]
            for _, task_id in self.hooks._formal_task_assignments(ordered, [name], active_targets):
                if (self.pipeline in {"autoformalize", "formalize"} and ranked[task_id]["unblocks"] > 1
                        and (current["formalization"].get("contract") or {}).get("representation_review_policy") == 1
                        and current["formal_tasks"][task_id].get("representation", {}).get("status") != "adopted"):
                    self.launch(name, task_id, context_note=(
                        f'{ranked[task_id]["unblocks"]} unfinished tasks depend on this statement. '
                        "Give priority to its review. Prefer stage='representation' before extensive proof work."
                    ))
                else:
                    self.launch(name, task_id)
                if name in self.tasks:
                    schedule.record(ranked, task_id, name)
                    active_targets.append(task_id)

    def candidate_workers(self, candidate: dict) -> list[str]:
        """List the active workers that match the task or the author of the candidate."""
        return [
            name for name, running in self.tasks.items()
            if not running.done() and self.roles.get(name) == "formalizing" and (
                self.active_target(name) == candidate["task_id"]
                or self.state_api.author_key(name) == self.state_api.author_key(candidate["author"])
            )
        ]

    def retire_completed_task(self, task_id: str) -> None:
        """Stop workers for the completed task. Keep their worktrees for reassignment."""
        for name, running in list(self.tasks.items()):
            current = self.state_api.load_state(self.paths.forum)
            self.refresh_worker_targets(current)
            if self.worker_targets.get(name) != task_id:
                continue
            if self.server.unresolved_formal_tasks(current, name):
                continue
            if self.roles.get(name) == "formalizing":
                self.request_stop(name, f"formal task {task_id} completed")

    def _stop_obsolete_workers(self, state: dict) -> None:
        """Stop workers if the task, review input or phase has changed."""
        for name in list(self.tasks):
            if self.roles.get(name) == "representation_review":
                target, input_sha256 = self.review_inputs[name]
                latest = self.reviews.representation_review_input(state, target)
                if not latest or latest["input_sha256"] != input_sha256:
                    self.request_stop(name, f"representation review input for {target} changed")
                continue
            if self.roles.get(name) != "formalizing":
                continue
            target, revision = self.worker_revisions.get(name, ("", 0))
            latest = state.get("formal_tasks", {}).get(target)
            if target and (latest is None or latest.get("revision", 0) != revision):
                self.request_stop(name, f"informal task {target} was refined; refresh its current interpretation")
        replan = self.state_api.pending_replan(state)
        if replan or state.get("phase") != "formalizing":
            if self.integration_cancel is not None:
                self.integration_cancel.set()
            for name in list(self.tasks):
                self.request_stop(name, "formalization replanning" if replan else "formalization phase changed")

        # Check the stop results without a wait for other workers.
        for name, stopper in list(self.stopping.items()):
            if stopper.done():
                stopper.result()
                self.stopping.pop(name)
                self.forget_blocked_launches(name)
                if name in self.tasks and not self.tasks[name].done():
                    raise ValueError(f"Worker {name} did not stop; source and pending candidates were preserved")

    def finish_worker(self, name: str, result, ended_normally: bool) -> None:
        """Record the worker result and release its assignment for the next check."""
        self.tasks.pop(name, None)
        # A worker can change files in its worktree before it stops.
        # Check the launch conditions again after this change.
        self.forget_blocked_launches(name)
        self.interrupts.pop(name, None)
        role = self.roles.pop(name, "")
        self.review_inputs.pop(name, None)
        attempt = self.worker_attempts.pop(name, None)
        interrupted = name in self.interrupted_workers
        self.interrupted_workers.discard(name)
        repair = self.manifest_attempts.pop(name, None)
        if repair:
            self.state_api.finish_manifest_repair_attempt(
                self.paths.forum, repair["repair_id"], name,
                "interrupted" if interrupted else "yielded" if ended_normally else "failed",
            )
        if role == "formalizing" and ended_normally and not interrupted and attempt:
            current = self.state_api.load_state(self.paths.forum)
            submitted = any(
                key not in attempt["candidate_ids"]
                and candidate.get("task_id") == attempt["task_id"]
                and self.state_api.author_key(candidate.get("author")) == self.state_api.author_key(name)
                for key, candidate in current.get("formal_candidates", {}).items()
            )
            if not submitted and not self.server.has_pending_formal_candidate(current, name):
                self.state_api.record_worker_yield(
                    self.paths.forum, name, attempt["task_id"],
                    "Worker ended without submitting a candidate or requesting further work.",
                    snapshot=attempt,
                )
        if role == "source_repair":
            issue_id = self.repair_issues.pop(name, "")
            if isinstance(result, dict) and result.get("status") == "exhausted":
                self.repair_exhausted.setdefault(issue_id, set()).add(name)
                if self.repair_exhausted[issue_id] == set(self.agents):
                    self.state_api.mark_source_issue_unresolved(
                        self.paths.forum, issue_id,
                        "Every configured agent exhausted its source-repair attempts",
                    )

    def _stop_candidate_workers(self) -> None:
        """Stop workers for all current submissions while one candidate uses the main branch."""
        state = self.state_api.load_state(self.paths.forum)
        self.refresh_worker_targets(state)
        for candidate in state.get("formal_candidates", {}).values():
            if (candidate.get("status") in {"submitted", "merging"}
                    and self.state_api.candidate_is_current(state, candidate)):
                for name in self.candidate_workers(candidate):
                    self.request_stop(
                        name, f"formal candidate {candidate['candidate_id']} submitted for {candidate['task_id']}",
                    )

    def _finish_integration(self, retire_siblings) -> None:
        """Read the result of the last integration. Stop work on completed tasks."""
        if self.integration is not None and self.integration.done():
            result = self.integration.result()
            finished = self.integration_candidate
            self.integration = None
            self.integration_candidate = {}
            self.integration_cancel = None
            if result.get("ok"):
                self.retire_completed_task(finished["task_id"])
                if retire_siblings is not None:
                    retire_siblings(finished)
            elif not result.get("deferred"):
                if self.pipeline == "solve":
                    latest = self.state_api.load_state(self.paths.forum)
                    if latest.get("phase") == "formalizing":
                        self.hooks.require_source_matches(self.paths, latest)
                else:
                    self.hooks.require_source_matches(self.paths, self.state_api.load_state(self.paths.forum))
                self.hooks._console.print(
                    f"[red]candidate {finished['candidate_id']} failed: {result.get('error', '')}[/red]"
                )

    def _begin_replan(self, state: dict, replan: dict) -> dict:
        """Save the affected worktrees before the controller changes the plan."""
        assignments = {
            name: {"task_id": task_id,
                   "task_revision": state.get("formal_tasks", {}).get(task_id, {}).get("revision"),
                   "worktree": str(self.worktrees[name])}
            for name, task_id in self.worker_targets.items() if task_id
        }
        roots = replan.get("task_ids")
        affected = self.hooks._affected_tasks(state, roots)
        assignments = self.hooks.checkpoint_replan_worktrees(self.paths, assignments, affected)
        with self.hooks._merge_lock(self.paths.project_root):
            return self.state_api.begin_replan(
                self.paths.forum, replan["request_id"], assignments=assignments,
            )

    def _start_integration(self, state: dict) -> None:
        """Start the oldest available submission after its workers stop."""
        candidates = sorted(
            (item for item in state.get("formal_candidates", {}).values()
             if item.get("status") == "submitted"
             and self.state_api.candidate_is_current(state, item)),
            key=lambda item: item.get("created_at", 0),
        )
        for candidate in candidates:
            if self.candidate_workers(candidate):
                continue
            # Wait until the worker and its jobs have stopped.
            if any(self.active_target(name) == candidate["task_id"]
                   or self.state_api.author_key(name) == self.state_api.author_key(candidate["author"])
                   for name in self.stopping):
                continue
            started = self.state_api.begin_formal_merge(self.paths.forum, candidate["candidate_id"])
            if started.get("idempotent") or started.get("conflict"):
                continue
            self.integration_candidate = started["candidate"]
            self.integration_cancel = Event()
            self.hooks._console.print(
                f"[cyan]mechanically reviewing {candidate['candidate_id']} for {candidate['task_id']}[/cyan]"
            )
            self.integration = asyncio.create_task(asyncio.to_thread(
                self.hooks._integrate_and_record, self.paths, self.integration_candidate,
                state["formal_tasks"][candidate["task_id"]], self.integration_cancel,
            ), name=f"{self.pipeline}:integration:{candidate['candidate_id']}")
            self.activity["integrations"] += 1
            break

    def _resume_workers(self) -> None:
        """Ask workers to check private changes before they start new work."""
        # Do not wait for the merge lock during these checks.
        for name in self.agents:
            if name in self.tasks or name in self.stopping:
                continue
            current = self.state_api.load_state(self.paths.forum)
            task_id = self.worker_targets.get(name, "")
            if (not self.state_api.task_available_to(current, name, task_id)
                    or self.server.has_pending_formal_candidate(current, name)):
                continue
            dirty, source_digest = self.worktree_changes(name)
            strategy = self.participating_strategy(current, name, task_id)
            nudge_key = (name, task_id, source_digest)
            if dirty and strategy and nudge_key not in self.submission_nudges:
                self.submission_nudges.add(nudge_key)
                self.launch(
                    name, task_id,
                    "Submission check only: inspect the existing worktree diff before new research. "
                    "Finalize a completed target, or publish a precise blocker and continue the "
                    "claimed strategy. Do not register a replacement or repeat unchanged searches.",
                )
        self.launch_idle()

    async def _shutdown(self, jobs, cleanup_error_type) -> None:
        """Stop the workers. Wait for rollback before you release any worktree."""
        for name in list(self.tasks):
            self.request_stop(name, "formalization runtime ending")
        # The thread can still change the main branch if you cancel only the asyncio task.
        # Send a stop signal to the subprocess and wait for the rollback.
        interrupted_during_drain = False
        if self.integration is not None:
            if self.integration_cancel is not None:
                self.integration_cancel.set()
            while not self.integration.done():
                try:
                    await asyncio.shield(self.integration)
                except asyncio.CancelledError:
                    interrupted_during_drain = True
                except Exception:
                    break  # Report the error below and continue with worker cleanup.
            try:
                self.integration.result()
            except Exception as exc:
                self.hooks._console.print(f"[red]integration ended with an error; worktrees preserved: {exc!r}[/red]")
        if cleanup_error_type is None:
            cleanup_error = None
            if self.stopping:
                await asyncio.gather(*self.stopping.values(), return_exceptions=True)
        else:
            cleanup_results = []
            if self.stopping:
                cleanup_results = await asyncio.gather(*self.stopping.values(), return_exceptions=True)
            cleanup_results.extend(running.exception() for running in self.tasks.values()
                                   if running.done() and not running.cancelled())
            cleanup_error = next((error for error in cleanup_results
                                  if isinstance(error, cleanup_error_type)), None)
        for name, repair in self.manifest_attempts.items():
            self.state_api.finish_manifest_repair_attempt(self.paths.forum, repair["repair_id"], name, "interrupted")
        await asyncio.to_thread(jobs.terminate, self.paths.project_root)
        final_state = self.state_api.load_state(self.paths.forum)
        for agent in self.roster.agents:
            running = self.tasks.get(agent.name)
            if running is not None and not running.done():
                self.hooks._console.print(f"[red]worker {agent.name} has not stopped; preserving its worktree[/red]")
                continue
            if (cleanup_error is not None
                    or not self.state_api.all_formal_tasks_complete(final_state)
                    or final_state.get("phase") == "chunking"
                    or self.state_api.pending_replan(final_state)
                    or self.state_api.open_source_issues(final_state)):
                continue
            self.state_api.release_author_claims(
                self.paths.forum, agent.name, "formalization runtime ended",
            )
            tree = self.worktrees.get(agent.name)
            if tree is not None:
                self.hooks.worktree.cleanup_worktree(agent.name, tree, self.paths.project_root)
        if cleanup_error is not None:
            raise cleanup_error
        if interrupted_during_drain:
            raise asyncio.CancelledError

    async def run_round(self, collect_finished, jobs, *, retire_siblings=None, cleanup_error_type=None) -> dict:
        """Check Forum events until the round ends or the controller requests a stop."""
        monitor = spec.IdleSourceMonitor() if self.pipeline in {"autoformalize", "formalize"} else None
        try:
            self.launch_idle()
            while not self.hooks.stop_requested(self.paths.project_root):
                await asyncio.sleep(0.1)
                state = self.state_api.load_state(self.paths.forum)
                self.refresh_worker_targets(state)
                if monitor is not None:
                    idle = (state.get("phase") == "formalizing" and not self.stopping
                            and self.integration is None and bool(self.tasks) and self.tasks.keys() == self.agents.keys()
                            and not any(task.done() for task in self.tasks.values()))
                    monitor.check(self.paths, state, self.hooks.require_source_matches, idle=idle)
                elif self.pipeline != "solve":
                    self.hooks.require_source_matches(self.paths, state)
                if state.get("phase") == "formalizing":
                    if self.pipeline == "solve":
                        self.hooks.require_source_matches(self.paths, state)
                    self.reconcile_manifest_workers(state)
                self._stop_obsolete_workers(state)
                collect_finished()
                self._stop_candidate_workers()
                self._finish_integration(retire_siblings)

                state = self.state_api.load_state(self.paths.forum)
                replan = self.state_api.pending_replan(state)
                if replan:
                    if self.integration is None and not self.tasks and not self.stopping:
                        return self._begin_replan(state, replan)
                    continue
                if state.get("phase") != "formalizing":
                    if self.integration is None and not self.tasks and not self.stopping:
                        return state
                    continue

                if self.integration is None:
                    self._start_integration(state)
                if self.integration is None:
                    self._resume_workers()

                state = self.state_api.load_state(self.paths.forum)
                if (self.integration is None and not self.tasks and not self.stopping
                        and self.state_api.all_formal_tasks_complete(state)):
                    if self.state_api.open_source_issues(state):
                        if self.pipeline == "solve":
                            raise ValueError(
                                "Formal declarations are complete, but source issues remain unresolved; "
                                "critic acceptance requires issue resolution or a reviewed paper correction"
                            )
                        else:
                            raise ValueError(
                                "Formal declarations are complete, but source issues remain unresolved; "
                                "critic acceptance is blocked until a repair is adopted"
                            )
                    return self.state_api.record_round_end(
                        self.paths.forum, blocked_launches=self.blocked_launches, activity=self.activity,
                    )
                if (self.integration is None and not self.tasks and not self.stopping
                        and not self.server.has_pending_formal_candidate(state)):
                    self.state_api.record_round_end(
                        self.paths.forum, blocked_launches=self.blocked_launches, activity=self.activity,
                    )
                    return self.state_api.load_state(self.paths.forum)
            return self.state_api.load_state(self.paths.forum)
        finally:
            await self._shutdown(jobs, cleanup_error_type)
