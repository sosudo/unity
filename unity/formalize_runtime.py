"""Use Forum events to control Formalize workers during formalization. The command sets the phase
order.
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
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from threading import Event

from rich.console import Console

from . import artifacts, library, formalize_contract, formalize_jobs, formalize_state
from . import formalize_worktree as worktree
from . import formalize_files, formalize_representation
from .formalize_input import require_source_matches
from .forum import formalize_server
from .formalize_orchestrator import _preamble, load_prompt, stop_requested
from .formalize_spawn import spawn
from .core import runtime as _runtime_core
from .core.workers import FormalWorkers
from .core.runtime import (_affected_tasks, _formal_task_assignments)


def _normalize_requirements_import():
    """Load the function that checks the requirements."""
    from .formalize_spec import normalize_requirements, normalize_spec, normalize_informal_nodes
    return normalize_requirements, normalize_spec, normalize_informal_nodes


def _refs_import():
    """Get the function that reads the references."""
    from .formalize_spec import _refs, PlanValidationError
    return _refs, PlanValidationError


_hooks = sys.modules[__name__]


_console = Console()
PIPELINE = "formalize"


def configure_forum(paths, profile: str) -> None:
    formalize_server.configure(paths.forum, paths.project_root, profile)


def forum_brief(paths, profile: str, author: str, task_id: str = "") -> str:
    if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
        return ""
    configure_forum(paths, profile)
    try:
        return formalize_server.formalize_brief(author, task_id=task_id)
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
        _hooks, formalize_jobs, agent, task, interrupt, reason, project_root,
    )


def _agent_runtime_env(
    paths, state: dict, agent_name: str, *, task_id: str = "",
) -> dict[str, str]:
    """Give formalization workers isolated, disposable temporary space."""
    return _runtime_core._project_agent_runtime_env(
        'formalize', paths, state, agent_name, task_id=task_id,
    )


def write_formalization_plan(paths, candidate: dict) -> Path:
    """Mechanically scaffold the source identities the semantic DAG must cover."""
    source_refs = candidate["source_refs"]
    plan = {
        "solution_candidate": candidate["candidate_id"],
        "solution_sha256": candidate["sha256"],
        "source_refs": source_refs,
    }
    state = formalize_state.load_state(paths.forum)
    baseline = ((state["formalization"].get("contract") or {}).get("project_baseline")
                or state.get("project_baseline"))
    if baseline:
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
        raise ValueError("chunking did not produce a readable Formalize dag.json") from exc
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
    return _runtime_core.seed_chunking_draft(formalize_state, state)


def assemble_chunking_draft(state: dict, draft: dict) -> dict:
    from .formalize_spec import PlanValidationError, _object
    return _runtime_core.project_assemble_chunking_draft(PlanValidationError, _object, state, draft)


MAX_CHUNKING_DRAFT_BYTES = 4 * 1024 * 1024


def read_chunking_draft(path: Path) -> bytes:
    """Read one bounded regular-file snapshot, never follow draft/parent symlinks."""
    from .formalize_spec import PlanValidationError
    return _runtime_core.read_chunking_draft(_hooks, PlanValidationError, path)


def prepare_chunking_draft(paths, state: dict, payload: bytes) -> tuple[dict, dict]:
    """All editable-plan checks, using the bound environment as read-only context.

    Live environment validation remains a controller infrastructure check, not
    an instruction for the model to rewrite its DAG or run Lean builds.
    """
    from .formalize_spec import PlanValidationError
    return _runtime_core.project_prepare_chunking_draft(
        _hooks, PlanValidationError, formalize_contract, formalize_state, paths, state, payload,
    )


def chunking_diagnostic(exc: ValueError) -> dict:
    from .formalize_spec import PlanValidationError
    return _runtime_core.chunking_diagnostic(PlanValidationError, exc)


def validate_chunking_draft(paths, draft_path: Path) -> dict:
    """Read-only preflight; neither acceptance nor attempt bookkeeping."""
    return _runtime_core.validate_chunking_draft(_hooks, formalize_state, paths, draft_path)


def _git(project: Path, *args: str) -> subprocess.CompletedProcess:
    return _runtime_core._git(formalize_jobs, project, *args)


def _tracked_tree_matches(root: Path, tree: str) -> bool:
    """Check actual bytes/modes, including assume-unchanged files Git diff skips."""
    return _runtime_core._tracked_tree_matches(_hooks, root, tree)


def _owned_application(root: Path, before: str, receipt: dict) -> bool:
    return _runtime_core._owned_application(_hooks, root, before, receipt)


def _rollback(root: Path, before: str, *, receipt: dict | None = None) -> subprocess.CompletedProcess:
    """Undo only the exact controller-applied index; never reset an unknown HEAD."""
    return _runtime_core._project_rollback(_hooks, formalize_jobs, root, before, receipt=receipt)


def _preview_candidate_tree(root: Path, before: str, patch: str, task_id: str) -> subprocess.CompletedProcess:
    """Resolve three-way conflicts against an isolated index, never main's files."""
    return _runtime_core._preview_candidate_tree(formalize_jobs, 'formalize', root, before, patch, task_id)


def _formal_worktree(project_root: Path, author: str) -> Path:
    """Reuse an owned registered tree; never let generic creation erase old work."""
    return _runtime_core._formal_worktree(_hooks, 'formalize', project_root, author)


def _merge_lock(project_root: Path):
    return _runtime_core._merge_lock(formalize_jobs, project_root)


def _review_new_declaration(project_root: Path, task: dict, diff: str, *,
                            contract: dict | None = None,
                            formal_tasks: list[dict] | None = None,
                            layout: dict | None = None, environment: dict | None = None,
                            timings: dict | None = None, candidate: dict | None = None) -> dict:
    return _runtime_core._review_new_declaration(
        formalize_contract, project_root, task, diff, contract=contract, formal_tasks=formal_tasks,
        layout=layout, environment=environment, timings=timings, candidate=candidate,
    )


def _candidate_preflight(state: dict, candidate: dict) -> list[dict]:
    return _runtime_core._candidate_preflight(formalize_state, state, candidate)


def _checked_tree(root: Path, revision: str | None = None) -> str:
    """Read a committed or index tree, failing closed on Git errors."""
    return _runtime_core._checked_tree(_hooks, root, revision)


def _apply_formal_candidate(paths, candidate: dict, task: dict, *, timings: dict | None = None,
                            rollback_receipt: dict | None = None) -> dict:
    """Verify an immutable candidate; commit only if its integration changes main."""
    root = paths.project_root
    current = formalize_state.load_state(paths.forum)
    require_source_matches(paths, current)
    contract = current["formalization"].get("contract", {})
    if not contract:
        return {"ok": False, "error": "missing formal contract; request re-chunking before proving"}
    if not formalize_state.candidate_is_current(current, candidate):
        return {"ok": False, "error": "candidate belongs to a superseded formal contract"}
    # A queued candidate may become the final task after another merge. Recheck
    # the same cheap gate used at submission before mutating main or building.
    blockers = _candidate_preflight(current, candidate)
    if blockers:
        issues = [row["message"] for row in blockers]
        return {"ok": False, "error": "; ".join(issues), "blockers": blockers,
                "failure_context": formalize_state.failure_state_context(current),
                "verification": {"status": "failed", "mode": "preflight",
                                 "issues": issues, "blockers": blockers}}
    if contract.get("project_baseline") is not None:
        from .formalize_project import require_pinned_inputs
        require_pinned_inputs(root, contract["project_baseline"],
                              allowed_new_paths=formalize_contract.adopted_output_paths(contract))
    try:
        resolved = worktree.verify_candidate_commit(
            root, candidate["author"], candidate["commit_sha"], allow_unchanged=True,
        )
    except Exception as exc:
        return {"ok": False, "error": f"candidate identity failed: {exc}"}
    diff_result = _git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index",
        candidate["base_main_sha"], resolved,
    )
    if diff_result.returncode:
        return {"ok": False, "error": "could not read cumulative candidate diff"}
    exact_diff = diff_result.stdout
    if hashlib.sha256(exact_diff.encode()).hexdigest() != candidate["diff_sha256"]:
        return {"ok": False, "error": "candidate commit no longer matches its submitted diff hash"}
    actual_paths = formalize_files.immutable_git_paths(root, candidate["base_main_sha"], resolved)
    blockers = formalize_files.validate_candidate_files(current, candidate, **actual_paths)
    if blockers:
        return {"ok": False, "error": "; ".join(row["message"] for row in blockers), "blockers": blockers}
    dirty = _git(root, "status", "--porcelain", "--untracked-files=no")
    if dirty.returncode or dirty.stdout.strip():
        return {"ok": False, "error": "main has tracked changes; refusing candidate merge"}
    before = worktree.main_commit(root)
    before_tree = _checked_tree(root, before)
    receipt = rollback_receipt if rollback_receipt is not None else {}
    branch = _git(root, "symbolic-ref", "--quiet", "HEAD")
    if branch.returncode or not branch.stdout.strip():
        raise ValueError("Candidate integration requires the original named project branch")
    if not _tracked_tree_matches(root, before_tree):
        raise ValueError("Main contains tracked byte/mode changes hidden from Git status; preserving them")
    if exact_diff:
        preview = _preview_candidate_tree(root, before, exact_diff, task["task_id"])
        if preview.returncode:
            return {"ok": False, "error": preview.stderr.strip() or "candidate conflicts with main",
                    "failure_kind": "merge_conflict", "failure_main_sha": before}
        expected_tree = preview.stdout.strip()
    else:
        expected_tree = before_tree
    latest_branch = _git(root, "symbolic-ref", "--quiet", "HEAD")
    if (worktree.main_commit(root) != before or latest_branch.returncode
            or latest_branch.stdout.strip() != branch.stdout.strip()
            or _checked_tree(root) != before_tree or not _tracked_tree_matches(root, before_tree)):
        raise ValueError("Main changed while preparing candidate application; preserving unknown work")
    receipt.update(before_tree=before_tree, applied_tree=expected_tree, branch=branch.stdout.strip())
    if exact_diff:
        applied = formalize_jobs.run(
            root,
            ["git", "apply", "--3way", "--index", "-"],
            cwd=root, input=exact_diff, owner="Unity", task_id=task["task_id"],
        )
        if applied.returncode:
            unmerged = _git(root, "ls-files", "--unmerged", "-z")
            conflict = not unmerged.returncode and bool(unmerged.stdout)
            _rollback(root, before, receipt=receipt)
            return {
                "ok": False, "error": applied.stderr.strip() or "candidate conflicts with main",
                **({"failure_kind": "merge_conflict", "failure_main_sha": before} if conflict else {}),
            }
    elif _checked_tree(root, resolved) != before_tree:
        receipt.clear()
        return {"ok": False, "error": "Main differs from this empty candidate; sync_from_main and resubmit."}
    if not _owned_application(root, before, receipt):
        raise ValueError("Main changed during candidate application; preserving unknown edits and commits")
    if contract.get("project_baseline") is not None:
        try:
            require_pinned_inputs(root, contract["project_baseline"], allowed_new_paths={
                *formalize_contract.adopted_output_paths(contract),
                *[row["file"] for row in candidate.get("outputs", [])]})
        except ValueError as exc:
            _rollback(root, before, receipt=receipt)
            return {"ok": False, "error": str(exc)}
    with formalize_contract.measure(timings, "workspace_seconds"):
        try:
            layout = formalize_contract.workspace_layout(root)
            layout = formalize_contract.scoped_layout(root, layout, contract.get("project_baseline"))
        except (OSError, ValueError) as exc:
            _rollback(root, before, receipt=receipt)
            return {"ok": False, "error": "project verification scope rejected candidate: " + str(exc)}
    with formalize_contract.measure(timings, "initial_identity_seconds"):
        checked_source = formalize_contract.source_identity(root, layout=layout)
    checked_tree = _checked_tree(root)
    no_tree_change = checked_tree == before_tree
    if not exact_diff and not no_tree_change:
        raise ValueError("source tree changed before empty candidate verification")
    if checked_source["main_sha"] != before:
        raise ValueError("main changed before candidate verification")
    build_started = time.monotonic()
    try:
        build = formalize_contract.build_sources(
            root, full=True, layout=layout, task_id=task["task_id"], timings=timings,
            **({"baseline": contract["project_baseline"], "tasks": [
                *formalize_contract.adopted_output_tasks(contract, root=root),
                *[{"lean_file": row["file"]} for row in candidate.get("outputs", [])],
            ]} if contract.get("project_baseline", {}).get("policy") == "changes-v1" else {}),
        )
    except OSError as exc:
        build_seconds = time.monotonic() - build_started
        _rollback(root, before, receipt=receipt)
        return {
            "ok": False, "error": f"could not run lake build: {exc}",
            "build": {"returncode": None, "seconds": build_seconds},
        }
    build_seconds = time.monotonic() - build_started
    # Invalidation precedes BOTH build passes, whose complete duration/output is
    # recorded. Default targets alone need not include every inspected module.
    output = build["output"]
    build_record = {"returncode": build["returncode"], "seconds": build_seconds}
    if output:
        record = artifacts.store_text(
            paths.artifacts, output, kind="formalize_formal_build",
            source="lake build + explicit source modules", producer="Unity",
            metadata={"candidate_id": candidate["candidate_id"], "task_id": task["task_id"]},
        )
        build_record.update({"artifact_id": record["artifact_id"], "sha256": record["sha256"]})
    if build["returncode"]:
        _rollback(root, before, receipt=receipt)
        return {
            "ok": False,
            "error": "lake build failed: " + artifacts.preview_text(output, 3000),
            "build": build_record,
        }
    if _git(root, "diff", "--quiet").returncode:
        _rollback(root, before, receipt=receipt)
        return {"ok": False, "error": "lake build changed tracked files", "build": build_record}
    staged = _git(root, "diff", "--cached", "--no-ext-diff", before).stdout
    verification_started = time.monotonic()
    verification = _review_new_declaration(
        root, task, staged, contract=contract,
        formal_tasks=list(current["formal_tasks"].values()),
        layout=layout, environment=checked_source["environment"], timings=timings,
        candidate=candidate,
    )
    verification["environment_sha256"] = formalize_contract.digest(checked_source["environment"])
    with formalize_contract.measure(timings, "postcheck_identity_seconds"):
        reviewed_source = formalize_contract.source_identity(root)
    if (reviewed_source != checked_source
            or _checked_tree(root) != checked_tree):
        raise ValueError("source changed during candidate build or kernel inspection")
    verification["seconds"] = time.monotonic() - verification_started
    record = artifacts.store_text(
        paths.artifacts, json.dumps(verification, indent=2, sort_keys=True) + "\n",
        kind="formalize_formal_verification", producer="Unity",
        source=f"formal task {task['task_id']}",
    )
    verification["artifact_id"] = record["artifact_id"]
    if verification.pop("project_declarations", None):
        verification["inventory_artifact"] = {"artifact_id": record["artifact_id"], "sha256": record["sha256"]}
    if verification["status"] != "passed":
        _rollback(root, before, receipt=receipt)
        return {
            "ok": False,
            "error": "; ".join(verification["issues"]),
            "build": build_record,
            "verification": verification,
            "blockers": verification.get("blockers", []),
        }
    require_source_matches(paths, current)
    if not _owned_application(root, before, receipt):
        raise ValueError("Main changed after verification; preserving edits/commits instead of committing an unknown tree")
    if not no_tree_change:
        commit = _git(root, "commit", "-m", f"UNITY: merge {PIPELINE} task {task['task_id']}")
        if commit.returncode:
            _rollback(root, before, receipt=receipt)
            return {"ok": False, "error": commit.stderr.strip() or "could not commit candidate"}
    with formalize_contract.measure(timings, "postcommit_identity_seconds"):
        committed_source = formalize_contract.source_identity(root)
    expected_source = (checked_source if no_tree_change
                       else {**checked_source, "main_sha": committed_source["main_sha"]})
    if (committed_source != expected_source
            or _checked_tree(root, "HEAD") != checked_tree
            or _checked_tree(root) != checked_tree):
        raise ValueError("commit changed the verified candidate source")
    verification["source_identity"] = committed_source
    return {
        "ok": True,
        "main_sha": committed_source["main_sha"],
        "build": build_record,
        "verification": verification,
    }


def _integrate_checked(paths, candidate: dict, task: dict) -> dict:
    root = paths.project_root
    # Nothing below may discard pre-existing tracked edits.
    dirty = _git(root, "status", "--porcelain", "--untracked-files=no")
    if dirty.returncode or dirty.stdout.strip():
        return {"ok": False, "error": "main has tracked changes; refusing candidate merge"}
    before = worktree.main_commit(root)
    timings = {}
    started = time.monotonic()
    result = {}
    rollback_receipt = {"branch": _git(root, "symbolic-ref", "--quiet", "HEAD").stdout.strip()}
    try:
        current = formalize_state.load_state(paths.forum)
        if any(row.get("status") == "failed" and row.get("task_id") == candidate["task_id"]
               and (row.get("failure_context") or {}).get("cacheable")
               for row in current.get("formal_candidates", {}).values()):
            try:
                observation = formalize_contract.observe_failure_inputs(
                    root, current["formalization"].get("contract") or {},
                )
                previous = formalize_state.matching_failed_candidate(current, candidate, observation)
            except (OSError, ValueError):
                previous = None
            if previous:
                result = {"ok": False, "error": previous["error"],
                          "blockers": previous.get("blockers", []),
                          "failure_context": previous["failure_context"],
                          "verification": previous.get("verification"), "unchanged_failed": True}
                return result
        result = _apply_formal_candidate(paths, candidate, task, timings=timings,
                                        rollback_receipt=rollback_receipt)
        formalize_jobs.check_cancelled()
        blockers = result.get("blockers", [])
        if (not result.get("ok") and blockers
                and all(row.get("deterministic") is True for row in blockers)
                and (result.get("verification") or {}).get("mode") != "preflight"):
            # Main has been rolled back. Observe actual source/environment, not
            # the roster's claim or a receipt ID. A failed observation disables
            # reuse; it must not turn an IO failure into a permanent rejection.
            try:
                observation = formalize_contract.observe_failure_inputs(
                    root, formalize_state.load_state(paths.forum)["formalization"].get("contract") or {},
                )
                if observation["environment_sha256"] == (result.get("verification") or {}).get("environment_sha256"):
                    result["failure_context"] = {**observation, "cacheable": True}
            except (OSError, ValueError):
                pass
    except (OSError, ValueError, KeyError) as exc:
        _rollback(root, before, receipt=rollback_receipt)
        result = {"ok": False, "error": f"candidate verification failed: {exc}",
                  "cancelled": isinstance(exc, formalize_jobs.JobCancelled)}
    finally:
        timings["total_seconds"] = time.monotonic() - started
        # Detailed profiling is telemetry, never prompt memory or acceptance
        # evidence. Failure to write it must not undo a verified commit.
        try:
            artifact = artifacts.store_text(
                paths.artifacts, json.dumps(timings, sort_keys=True) + "\n",
                kind="formalize_formal_timings", producer="Unity",
                metadata={"candidate_id": candidate["candidate_id"], "task_id": task["task_id"]},
            )
            record = result.get("verification", result.get("build"))
            if isinstance(record, dict):
                record["timing_artifact_id"] = artifact["artifact_id"]
        except (OSError, ValueError):
            pass
    return result


def _integrate_formal_candidate(paths, candidate: dict, task: dict) -> dict:
    """Apply one candidate under the merge lock (also useful for integration tests)."""
    with _merge_lock(paths.project_root):
        return _integrate_checked(paths, candidate, task)


def _integrate_and_record(paths, candidate: dict, task: dict, cancel_event: Event | None = None) -> dict:
    """Serialize Git integration AND state publication under the same lock."""
    return _runtime_core._integrate_and_record(
        _hooks, formalize_jobs, formalize_state, paths, candidate, task, cancel_event,
    )


def _blocker_recovery_context(blockers: list[dict]) -> str:
    """Bound launch memory; full diagnostics live in the task/detail artifacts."""
    return _runtime_core._blocker_recovery_context('formalize', blockers)


def _manifest_repair_scope(state: dict, repair: dict) -> set[str]:
    """Pause only the repaired outputs and their declared dependent work."""
    return _runtime_core._manifest_repair_scope(_hooks, state, repair)


def _manifest_repair_pending_candidate(state: dict, repair: dict) -> bool:
    return _runtime_core._manifest_repair_pending_candidate(_hooks, formalize_state, state, repair)


def _select_manifest_repairs(state: dict, repairs: list[dict], active_inputs: set[tuple[str, str]]) -> list[dict]:
    """Serialize overlapping repair scopes without cancelling their current owner."""
    return _runtime_core._select_manifest_repairs(_hooks, state, repairs, active_inputs)


def _manifest_repair_prompt(repair: dict) -> str:
    return _runtime_core._manifest_repair_prompt(_hooks, 'formalize', repair)


def _critic_repair_prompt(paths, state: dict, task_id: str, *, feedback: dict | None = None) -> str:
    """Deliver exact historical semantic feedback independently of the bounded brief."""
    return _runtime_core._critic_repair_prompt(
        _hooks, formalize_state, 'formalize', paths, state, task_id, feedback=feedback,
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
    return _runtime_core._rejection_recovery_prompt(_hooks, formalize_state, state, author, task_id)


def _formal_launch_retry_key(state: dict, author: str, task_id: str, previous_task: str) -> str:
    """Retry preserved work only when its task, assignment, or accepted base changes."""
    return _runtime_core._formal_launch_retry_key(
        formalize_server, formalize_state, state, author, task_id, previous_task,
    )


def recover_interrupted_formal_merges(paths) -> None:
    """Reopen clean interrupted merges; never discard ambiguous main changes."""
    return _runtime_core.recover_interrupted_formal_merges(_hooks, formalize_state, paths)


def _repair_tools():
    """Load the repair functions when a worker needs them."""
    from .formalize_repairs import repair_attempt_limit, source_repair_turn
    return repair_attempt_limit, source_repair_turn


async def run_formalizing_runtime(roster, paths, mcp: dict, base_prompt: str) -> dict:
    """Swarm ready formal tasks and integrate immutable candidates using Forum events."""
    if stop_requested(paths.project_root):
        return formalize_state.load_state(paths.forum)
    configure_forum(paths, "formalizing")
    state = formalize_state.load_state(paths.forum)
    require_source_matches(paths, state)
    workers = FormalWorkers(
        _hooks, "formalize", formalize_state, formalize_server, formalize_representation,
        roster, paths, mcp, base_prompt,
    )
    tasks = workers.tasks

    def retire_completed_task(task_id: str) -> None:
        for name, running in list(tasks.items()):
            current = formalize_state.load_state(paths.forum)
            workers.refresh_worker_targets(current)
            if workers.worker_targets.get(name) != task_id:
                continue
            if formalize_server.unresolved_formal_tasks(current, name):
                continue
            if workers.roles.get(name) == "formalizing":
                workers.request_stop(name, f"formal task {task_id} completed")
        # Retain assignments, claims, and source. Obsolete completed-task work
        # is reset only when a stopped worker is assigned its next task.

    try:
        workers.launch_idle()
        while not stop_requested(paths.project_root):
            await asyncio.sleep(0.1)
            state = formalize_state.load_state(paths.forum)
            workers.refresh_worker_targets(state)
            require_source_matches(paths, state)
            if state.get("phase") == "formalizing":
                workers.reconcile_manifest_workers(state)
            for name in list(tasks):
                if workers.roles.get(name) == "representation_review":
                    target, input_sha256 = workers.review_inputs[name]
                    latest = formalize_representation.representation_review_input(state, target)
                    if not latest or latest["input_sha256"] != input_sha256:
                        workers.request_stop(name, f"representation review input for {target} changed")
                    continue
                if workers.roles.get(name) != "formalizing":
                    continue
                target, revision = workers.worker_revisions.get(name, ("", 0))
                latest = state.get("formal_tasks", {}).get(target)
                if target and (latest is None or latest.get("revision", 0) != revision):
                    workers.request_stop(name, f"informal task {target} was refined; refresh its current interpretation")
            replan = formalize_state.pending_replan(state)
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
                    formalize_state.finish_manifest_repair_attempt(
                        paths.forum, repair["repair_id"], name,
                        "interrupted" if interrupted else "yielded" if ended_normally else "failed",
                    )
                if role == "formalizing" and ended_normally and not interrupted and attempt:
                    current = formalize_state.load_state(paths.forum)
                    submitted = any(
                        key not in attempt["candidate_ids"]
                        and candidate.get("task_id") == attempt["task_id"]
                        and formalize_state.author_key(candidate.get("author")) == formalize_state.author_key(name)
                        for key, candidate in current.get("formal_candidates", {}).items()
                    )
                    if not submitted and not formalize_server.has_pending_formal_candidate(current, name):
                        formalize_state.record_worker_yield(
                            paths.forum, name, attempt["task_id"],
                            "Worker ended without submitting a candidate or requesting further work.",
                            snapshot=attempt,
                        )
                if role == "source_repair":
                    issue_id = workers.repair_issues.pop(name, "")
                    if isinstance(result, dict) and result.get("status") == "exhausted":
                        workers.repair_exhausted.setdefault(issue_id, set()).add(name)
                        if workers.repair_exhausted[issue_id] == set(workers.agents):
                            formalize_state.mark_source_issue_unresolved(
                                paths.forum, issue_id,
                                "Every configured agent exhausted its source-repair attempts",
                            )

            # Consume all submissions while a separate serial integration owns main.
            state = formalize_state.load_state(paths.forum)
            workers.refresh_worker_targets(state)
            for candidate in state.get("formal_candidates", {}).values():
                if (candidate.get("status") in {"submitted", "merging"}
                        and formalize_state.candidate_is_current(state, candidate)):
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
                    require_source_matches(paths, formalize_state.load_state(paths.forum))
                    _console.print(f"[red]candidate {finished['candidate_id']} failed: {result.get('error', '')}[/red]")

            state = formalize_state.load_state(paths.forum)
            replan = formalize_state.pending_replan(state)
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
                        return formalize_state.begin_replan(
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
                     and formalize_state.candidate_is_current(state, item)),
                    key=lambda item: item.get("created_at", 0),
                )
                for candidate in candidates:
                    if workers.candidate_workers(candidate):
                        continue
                    # An old worker's stop job can still be reaping owner jobs.
                    if any(workers.active_target(name) == candidate["task_id"]
                           or formalize_state.author_key(name) == formalize_state.author_key(candidate["author"])
                           for name in workers.stopping):
                        continue
                    started = formalize_state.begin_formal_merge(paths.forum, candidate["candidate_id"])
                    if started.get("idempotent") or started.get("conflict"):
                        continue
                    workers.integration_candidate = started["candidate"]
                    workers.integration_cancel = Event()
                    _console.print(f"[cyan]mechanically reviewing {candidate['candidate_id']} for {candidate['task_id']}[/cyan]")
                    workers.integration = asyncio.create_task(asyncio.to_thread(
                        _integrate_and_record, paths, workers.integration_candidate,
                        state["formal_tasks"][candidate["task_id"]], workers.integration_cancel,
                    ), name=f"formalize:integration:{candidate['candidate_id']}")
                    workers.activity["integrations"] += 1
                    break

            if workers.integration is None:
                # These source checks/preparations must never wait on a build's merge lock.
                for name in workers.agents:
                    if name in tasks or name in workers.stopping:
                        continue
                    current = formalize_state.load_state(paths.forum)
                    task_id = workers.worker_targets.get(name, "")
                    if (not formalize_state.task_available_to(current, name, task_id)
                            or formalize_server.has_pending_formal_candidate(current, name)):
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

            state = formalize_state.load_state(paths.forum)
            if (workers.integration is None and not tasks and not workers.stopping
                    and formalize_state.all_formal_tasks_complete(state)):
                if formalize_state.open_source_issues(state):
                    raise ValueError("Formal declarations are complete, but source issues remain unresolved; "
                                     "critic acceptance is blocked until a repair is adopted")
                return formalize_state.record_round_end(
                    paths.forum, blocked_launches=workers.blocked_launches, activity=workers.activity,
                )
            if (workers.integration is None and not tasks and not workers.stopping
                    and not formalize_server.has_pending_formal_candidate(state)):
                formalize_state.record_round_end(paths.forum, blocked_launches=workers.blocked_launches, activity=workers.activity)
                return formalize_state.load_state(paths.forum)
        return formalize_state.load_state(paths.forum)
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
            formalize_state.finish_manifest_repair_attempt(paths.forum, repair["repair_id"], name, "interrupted")
        await asyncio.to_thread(formalize_jobs.terminate, paths.project_root)
        final_state = formalize_state.load_state(paths.forum)
        for agent in roster.agents:
            running = tasks.get(agent.name)
            if running is not None and not running.done():
                _console.print(f"[red]worker {agent.name} has not stopped; preserving its worktree[/red]")
                continue
            if (not formalize_state.all_formal_tasks_complete(final_state)
                    or final_state.get("phase") == "chunking"
                    or formalize_state.pending_replan(final_state)
                    or formalize_state.open_source_issues(final_state)):
                continue
            formalize_state.release_author_claims(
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
        _hooks, formalize_server, 'formalize', paths, assignments, affected,
    )


def refresh_replanned_worktrees(paths, assignments: dict, state: dict) -> dict:
    """Refresh only stopped, explicitly known assignments whose task revision changed."""
    return _runtime_core.refresh_replanned_worktrees(
        _hooks, formalize_server, formalize_state, paths, assignments, state,
    )
