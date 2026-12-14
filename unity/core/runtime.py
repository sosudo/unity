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
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from threading import Event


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


def _source_agent_runtime_env(
    pipeline,
    paths, state: dict, agent_name: str, *, task_id: str = "",
) -> dict[str, str]:
    """Return environment variables with a private scratch directory for the worker."""
    run_id = re.sub(r"[^a-zA-Z0-9_-]", "_", str(state.get("run_id") or "unknown-run"))
    safe_agent = re.sub(r"[^a-zA-Z0-9_-]", "_", agent_name)
    scratch = paths.unity / "tmp" / run_id / safe_agent
    scratch.mkdir(parents=True, exist_ok=True)
    value = str(scratch.resolve())
    result = {
        "TMPDIR": value,
        "TMP": value,
        "TEMP": value,
        "PIP_REQUIRE_VIRTUALENV": "true",
        "PIP_DISABLE_PIP_VERSION_CHECK": "true",
        f'UNITY_{pipeline.upper()}_PROJECT_ROOT': str(paths.project_root.resolve()),
        f'UNITY_{pipeline.upper()}_TASK_ID': task_id,
    }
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


def write_formalization_plan(state_api, paths, candidate: dict) -> Path:
    """Write .unity/formalization-plan.json with source references, replan data, source issues and
    repairs.
    """
    source_refs = candidate["source_refs"]
    plan = {
        "solution_candidate": candidate["candidate_id"],
        "solution_sha256": candidate["sha256"],
        "source_refs": source_refs,
    }
    state = state_api.load_state(paths.forum)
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


def _source_rollback(hooks, jobs, root: Path, before: str) -> subprocess.CompletedProcess:
    """Reset main hard to the given commit with cancellation disabled."""
    with jobs.cancellation_disabled():
        result = hooks._git(root, "reset", "--hard", before)
    if result.returncode:
        raise ValueError("Main rollback failed; inspect and reconcile main before resuming: "
                         + (result.stderr.strip() or result.stdout.strip() or "git reset failed"))
    return result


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


def _apply_formal_candidate(
    hooks, contract_api, file_api, jobs, state_api, pipeline, paths, candidate: dict, task: dict, *,
    timings: dict | None = None,
) -> dict:
    """Apply a submitted candidate to main and verify it."""
    return _apply_candidate(
        hooks, contract_api, file_api, jobs, state_api, pipeline, paths, candidate, task, timings=timings,
    )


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
    if project:
        receipt = rollback_receipt if rollback_receipt is not None else {}
        branch = hooks._git(root, "symbolic-ref", "--quiet", "HEAD")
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
        latest_branch = hooks._git(root, "symbolic-ref", "--quiet", "HEAD")
        if (hooks.worktree.main_commit(root) != before or latest_branch.returncode
                or latest_branch.stdout.strip() != branch.stdout.strip()
                or hooks._checked_tree(root) != before_tree or not hooks._tracked_tree_matches(root, before_tree)):
            raise ValueError("Main changed while preparing candidate application; preserving unknown work")
        receipt.update(before_tree=before_tree, applied_tree=expected_tree, branch=branch.stdout.strip())

    def rollback() -> None:
        """Undo the candidate changes. For a project, check the recorded tree first."""
        if project:
            hooks._rollback(root, before, receipt=receipt)
        else:
            hooks._rollback(root, before)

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
        if project:
            receipt.clear()
        return {"ok": False, "error": "Main differs from this empty candidate; sync_from_main and resubmit."}
    if project:
        if not hooks._owned_application(root, before, receipt):
            raise ValueError("Main changed during candidate application; preserving unknown edits and commits")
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
    if project and not hooks._owned_application(root, before, receipt):
        raise ValueError("Main changed after verification; preserving edits/commits instead of committing an unknown tree")
    if not no_tree_change:
        commit = hooks._git(root, "commit", "-m", f"UNITY: merge {hooks.PIPELINE} task {task['task_id']}")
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
    if project:
        rollback_receipt = {"branch": hooks._git(root, "symbolic-ref", "--quiet", "HEAD").stdout.strip()}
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
        if project:
            result = hooks._apply_formal_candidate(
                paths, candidate, task, timings=timings, rollback_receipt=rollback_receipt,
            )
        else:
            result = hooks._apply_formal_candidate(paths, candidate, task, timings=timings)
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
        if project:
            hooks._rollback(root, before, receipt=rollback_receipt)
        else:
            hooks._rollback(root, before)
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
    def record(result: dict) -> dict:
        if result.get("cancelled") and state_api.pending_replan(state_api.load_state(paths.forum)):
            state_api.defer_formal_merge(paths.forum, candidate["candidate_id"], reason=result["error"])
            return {**result, "deferred": True}
        state_api.finish_formal_merge(
            paths.forum, candidate["candidate_id"], success=bool(result.get("ok")),
            main_sha=result.get("main_sha", ""), error=result.get("error", ""),
            build=result.get("build"), verification=result.get("verification"),
            failure_kind=result.get("failure_kind", ""),
            failure_main_sha=result.get("failure_main_sha", ""),
            blockers=result.get("blockers"), failure_context=result.get("failure_context"),
        )
        return result

    with jobs.cancellation_scope(cancel_event):
        try:
            with hooks._merge_lock(paths.project_root):
                try:
                    result = hooks._integrate_checked(paths, candidate, task)
                except jobs.JobCancelled as exc:
                    result = {"ok": False, "cancelled": True, "error": str(exc)}
                return record(result)
        except jobs.JobCancelled as exc:
            # Cancellation before acquiring the lock made no source mutation.
            return record({"ok": False, "cancelled": True, "error": str(exc)})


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
    return (
        f"MANIFEST REPAIR {repair['repair_id']}: you are the focused repair worker for "
        f"task `{repair['task_id']}`. Preserve existing Lean declarations, dependent proofs, "
        f"and private work. Read {pipeline}_task and the exact blockers below. If the adopted "
        "output manifest must change, use refine_chunks with reopen_representations once; "
        "do not repeatedly submit the changed manifest against the old representation. "
        "After a refinement refresh the task and strategy generation before submitting. "
        "Reuse existing proof bytes and submit unchanged complete work when appropriate; "
        "correct Lean declarations or proofs when required, but do not rewrite supplied source "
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
    evidence = " ".join(
        f"Read artifact {record['artifact_id']} for full evidence."
        for record in (latest.get("build") or {}, latest.get("verification") or {})
        if record.get("artifact_id")
    )
    return (
        f"RECOVER REJECTED CANDIDATE {latest['candidate_id']} at {latest['commit_sha']}: "
        f"{latest.get('error', '')[:2000]}\n{evidence}\n"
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


def recover_interrupted_formal_merges(hooks, state_api, paths) -> None:
    """Reopen candidates whose merge was interrupted."""
    with hooks._merge_lock(paths.project_root):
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
    run_id = re.sub(r"[^a-zA-Z0-9_-]", "_", str(state.get("run_id") or "unknown-run"))
    safe_agent = re.sub(r"[^a-zA-Z0-9_-]", "_", agent_name)
    scratch = paths.unity / "tmp" / run_id / safe_agent
    scratch.mkdir(parents=True, exist_ok=True)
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
    branch = hooks._git(root, "symbolic-ref", "--quiet", "HEAD")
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
            branch = hooks._git(root, "symbolic-ref", "--quiet", "HEAD")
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
        # Two-tree read-tree updates only index/worktree and has Git's normal
        # dirty/untracked protections. Unlike reset --hard it never rewinds HEAD.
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
