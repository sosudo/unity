"""Independent, phase-scoped Forum MCP interface for ``unity bump``.

Supplied-source, strategy, candidate and review state lives in this pipeline's
own forum directory. Neither solve nor prove imports this interface.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import stat
import sys
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Annotated, Literal

from fastmcp import FastMCP
from pydantic import Field

from .. import artifacts, bump_contract, bump_state
from .. import bump_worktree as worktree
from ..bump_review import (
    SemanticReview, RepresentationRepairRequest, RepresentationReview, SourceDiagnosis,
)
from .. import bump_representation, bump_files
from ..bump_spec import normalize_outputs
from . import server as discussion
from ..core import server as _server_core

_hooks = sys.modules[__name__]


FORUM_DIR = Path("forum")
PROJECT_ROOT: Path | None = None
PROFILE = "chunking"
PROFILES = {"chunking", "formalizing", "critic", "retrospective", "source_repair", "representation_review", "preparing", "repairing", "assisting"}
_COMPILER_WORKFLOW = False


def configure(forum_dir: Path, project_root: Path, profile: str = "chunking") -> None:
    global FORUM_DIR, PROJECT_ROOT, PROFILE, _COMPILER_WORKFLOW
    if profile not in PROFILES:
        raise ValueError(f"unknown bump Forum profile '{profile}'")
    FORUM_DIR = Path(forum_dir)
    PROJECT_ROOT = Path(project_root).resolve()
    PROFILE = profile
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    from .. import bump_tasks
    _COMPILER_WORKFLOW = (FORUM_DIR / bump_tasks.STATE_FILE).exists()
    if _COMPILER_WORKFLOW:
        from . import bump_workflow_server
        bump_workflow_server.configure(FORUM_DIR, PROJECT_ROOT, profile)
    discussion.FORUM_DIR = FORUM_DIR
    discussion.PROJECT_ROOT = PROJECT_ROOT
    discussion.ICRL_ENABLED = False


def _root() -> Path:
    return _server_core._formal_root(_hooks, 'bump')


def _artifacts_dir() -> Path:
    return _root() / ".unity" / "artifacts"


def _author(author: str) -> str:
    return _server_core._author(author)


def _thread_id(thread_id: str) -> str:
    key = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(thread_id or "global")).strip("-")
    return "bump-" + (key or "global")


def _ensure_thread(thread_id: str) -> str:
    return _server_core._ensure_thread(_hooks, 'Bump', thread_id)


def _mirror(author: str, title: str, body: str, target: str = "") -> None:
    tid = _ensure_thread(target or "global")
    discussion.forum_post(tid, author, f"{title}\n\n{body}"[:8000])


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return _server_core._git(cwd, *args, check=check)


def _finalization_lock(author: str):
    return _server_core._finalization_lock(_hooks, 'bump', author)


def _merge_lock():
    """Serialize contract/source reopen with controller integration and final acceptance."""
    return _server_core._merge_lock(_hooks)


def _try_merge_lock():
    """Never wait for main while holding a worker's finalization lock."""
    return _server_core._try_merge_lock(_hooks)


def _submit_formal_commit(
    strategy_id: str,
    author: str,
    task_id: str,
    commit_sha: str,
    *,
    notes: str = "",
    supersedes: str = "",
    stage: str = "complete",
    outputs: list[dict] | None = None,
    obsolete_files: list[dict] | None = None,
    submission_context: dict | None = None,
) -> dict:
    from .. import bump_cache, bump_files
    return _server_core._submit_formal_commit(
        _hooks, bump_cache, bump_files, bump_contract, bump_state, strategy_id, author, task_id,
        commit_sha, notes=notes, supersedes=supersedes, stage=stage, outputs=outputs,
        obsolete_files=obsolete_files, submission_context=submission_context,
    )


def bump_status() -> dict:
    """Return exact authoritative state for the current bump run."""
    return bump_state.load_state(FORUM_DIR)


def read_metrics(forum_dir: Path, project_root: Path) -> dict:
    """Read telemetry; repair latency ends at diagnostic clearance, not acceptance."""
    return _server_core.read_metrics(bump_state, 'bump', forum_dir, project_root)


def bump_metrics() -> dict:
    """Return compact run-scoped timing, worker, token, and cost telemetry."""
    return read_metrics(FORUM_DIR, _root())


def _task_focus(state: dict, author: str, task_id: str = "") -> tuple[set[str], set[str]]:
    """Keep direct assignments distinct from their supporting prerequisites."""
    return _server_core._task_focus(_hooks, bump_state, 'BUMP', state, author, task_id)


def _related_tasks(state: dict, task_ids: set[str]) -> set[str]:
    """Include the prerequisite closure without broadening a focused view."""
    return _server_core._related_tasks(state, task_ids)


def _finding_view(state: dict, finding: dict) -> dict:
    """Annotate capture-context drift without modifying the durable evidence."""
    return _server_core._finding_view(state, finding)


def _relevant_findings(state: dict, related: set[str]) -> list[dict]:
    return _server_core._relevant_findings(_hooks, state, related)


def _verified_dependency_outputs(state: dict, task_ids: set[str]) -> list[dict]:
    """Advertise only current controller-verified outputs, never local claims."""
    return _server_core._verified_dependency_outputs(bump_state, state, task_ids)


def _spec(state: dict) -> dict:
    formal = state.get("formalization", {})
    return formal.get("spec") or (formal.get("contract") or {}).get("spec") or {}


def _detail(payload: dict, source: str) -> str:
    return _server_core._detail(_hooks, 'bump', payload, source)


def _requirement_spec(state: dict, requirements: list[dict]) -> dict:
    """Resolve only the immutable citations/prerequisites needed by these rows."""
    return _server_core._requirement_spec(_hooks, state, requirements)


def verification_blockers(state: dict, task_id: str = "") -> list[dict]:
    """Last checked candidate failures, never future global completion conditions."""
    return _server_core.verification_blockers(bump_state, state, task_id)


def global_completion_requirements(state: dict) -> list[dict]:
    return _server_core.global_completion_requirements(bump_contract, state)


def task_readiness(state: dict, task_id: str) -> dict:
    """Expose the actual graph without interpreting free-text obstacle reports."""
    task = state.get("formal_tasks", {}).get(task_id, {})
    def dependencies(kind):
        results = []
        for key in task.get(kind, task.get("dependencies", []) if kind == "statement_dependencies" else []):
            dependency = state.get("formal_tasks", {}).get(key, {})
            complete = dependency.get("status") == "complete"
            row = {"task_id": key, "interface_available": bump_state.interface_available(state, key)}
            if dependency.get("migration"):
                row.update(repair_integrated=complete,
                           native_preservation_accepted=state.get("formalization", {}).get("status") == "accepted")
            else:
                row["proof_complete"] = complete
            results.append(row)
        return results
    return {"runnable": bump_state.task_ready(state, task),
            "statement_dependencies": dependencies("statement_dependencies"),
            "proof_dependencies": dependencies("proof_dependencies")}


def bump_requirements(offset: int = 0, limit: int = 20) -> str:
    """Read the complete global coverage ledger in stable-ID-sorted pages.

    Continue with next_offset until null. Task-filtered views never establish
    full source coverage. Large pages are stored as exact readable artifacts.
    """
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be from 1 through 100")
    state = bump_state.load_state(FORUM_DIR)
    formal = state["formalization"]
    rows = sorted(formal.get("requirements", []), key=lambda item: item["id"])
    end = min(len(rows), offset + limit)
    spec = _spec(state)
    scope = spec.get("scope", {})
    scope_ids = set(scope.get("targets", [])) | set(scope.get("references", []))
    scope_ids.update(key for item in scope.get("excluded", []) for key in item.get("anchor_ids", []))
    contract = formal.get("contract") or {}
    page_ids = {row["id"] for row in rows[offset:end]}
    migration_occurrences = {key: {"original_id": key, **value}
                            for key, value in contract.get("migration_correspondences", {}).items()
                            if "requirement-" + key in page_ids}
    migration_commands = {}
    if contract.get("migration_policy") == 1:
        from ..bump_planner import empty_module_commands
        commands = empty_module_commands(contract["project_baseline"]["migration"]["original_index"])
        migration_commands = {key: {"command_obligation": key, **value} for key, value in commands.items()
                              if "requirement-" + key in page_ids}
    return _detail({
        "run_id": state.get("run_id"), "revision": state.get("revision"),
        "formalization_revision": formal.get("revision"),
        "contract_sha256": (formal.get("contract") or {}).get("sha256"),
        "scope": scope if offset == 0 else None,
        "scope_anchors": [item for item in spec.get("anchors", []) if item["id"] in scope_ids]
                         if offset == 0 else [],
        "scope_details_at_offset": 0,
        "total": len(rows), "offset": offset,
        "next_offset": end if end < len(rows) else None,
        "requirements": rows[offset:end],
        **({"migration_occurrences": migration_occurrences} if migration_occurrences else {}),
        **({"migration_empty_module_commands": migration_commands} if migration_commands else {}),
        "remaining_global_requirements": global_completion_requirements(state) if offset == 0 else [],
        **_requirement_spec(state, rows[offset:end]),
    }, "requirements")


def bump_task(task_id: str) -> str:
    """Read one task's exact requirements, source citations and current evidence."""
    return _server_core.task_detail(
        _hooks, bump_state, bump_representation, bump_files, task_id,
    )


def bump_brief(author: str, task_id: str = "") -> str:
    """Return bounded task-focused state; global review uses the paged ledger."""
    author = _author(author)
    state = bump_state.load_state(FORUM_DIR)
    formal = state["formalization"]
    source = state.get("input_source") or {}
    focus, related = _task_focus(state, author, task_id)
    review_phase = PROFILE == "critic" or state.get("phase") == "critic"
    if review_phase:
        focus, related = set(), set()  # Critic coverage is never task-filtered.
    tasks = state.get("formal_tasks", {})
    issues = [item for item in state.get("source_issues", {}).values()
              if item.get("status") != "resolved"]
    requests = list(state.get("replan_requests", {}).values())
    queued = [item for item in requests if item.get("status") == "queued"]
    lines = [
        f"BUMP RUN {state.get('run_id') or 'uninitialized'}",
        f"Phase: {state.get('phase', 'chunking')}; state revision: {state.get('revision', 0)}",
        f"Problem SHA-256: {state.get('problem_sha256') or 'unavailable'}",
        f"Supplied source snapshot: {source.get('candidate_id')}; SHA-256: {source.get('sha256')}",
        f"Formalization gate: {formal.get('status')} (revision {formal.get('revision')})",
        f"Global source issues not resolved: {len(issues)}; "
        f"pending replan requests: {len(queued)}",
    ]
    from ..bump_migration import is_migration
    if is_migration(formal.get("contract") or {}):
        lines.extend([
            "Migration assignments are declaration repairs, including mutual declaration groups "
            "and separately identified command errors.",
            "Completed repair tasks have integrated patches. Native preservation and no-new-trust "
            "verification remain pending until the final selected-source review.",
            "Independent tasks can share a file in private worktrees; Unity serializes integration. "
            "Submit your declaration repair while unrelated declarations remain broken.",
            "The final critic reviews every original occurrence via bump_requirements, including "
            "those with no repair task. To reopen one, supply its original_id in reopen_tasks; "
            "the controller creates a declaration assignment without inventing a module task.",
        ])
    focus_id = next(iter(focus)) if len(focus) == 1 else ""
    blockers = verification_blockers(state, focus_id)
    preflight = bump_state.submission_blockers(state, focus_id) if focus_id else []
    blocker_lines = []
    if blockers:
        blocker_lines.extend(["", f"LAST CHECKED CANDIDATE REJECTIONS ({len(blockers)}; showing up to 6)",
                      "These apply to the identified candidate, not every task. "
                      "A provider named in a rejection is not an additional dependency for unrelated work."])
        for row in blockers[:6]:
            blocker_lines.append(f"- {row.get('code')}: {row.get('prerequisite_id') or ''} "
                         f"tasks={','.join(row.get('task_ids', []))}: {row.get('message', '')[:240]}")
            blocker_lines.append(f"  Next: {row.get('required_action', '')[:240]}")
        blocker_lines.append("Exact rejection and source-accounting records: bump_task / bump_requirements.")
    if preflight:
        blocker_lines.extend(["", "APPLICABLE FINAL-SUBMISSION PREFLIGHT",
                              "These conditions would block this task's complete submission, not independent proof research."])
        for row in preflight[:6]:
            blocker_lines.append(f"- {row.get('code')}: {row.get('prerequisite_id')}: {row.get('message', '')[:240]}")
            blocker_lines.append(f"  Next: {row.get('required_action', '')[:240]}")
    if focus_id:
        readiness = task_readiness(state, focus_id)
        blocker_lines.extend(["", "DECLARED TASK DEPENDENCIES",
            "Statement dependencies: " + (", ".join(row["task_id"] for row in readiness["statement_dependencies"]) or "none"),
            "Proof dependencies: " + (", ".join(row["task_id"] for row in readiness["proof_dependencies"]) or "none"),
            "An unfinished global obligation or agent-reported obstacle does not add a dependency."])
    if not review_phase:
        lines.extend(blocker_lines)
    snapshot = formal.get("review_snapshot")
    snapshot_lines = ([
        f"Machine snapshot: {snapshot.get('snapshot_id')} "
        f"({'passed' if snapshot.get('passed') else 'failed'}); main {snapshot.get('main_sha')}",
        f"Machine evidence artifact: {snapshot.get('artifact_id')}; "
        "scaffold axiom lists are historical, not current verification.",
    ] if snapshot else [])
    if review_phase and snapshot:
        lines.extend(["", "CURRENT MACHINE SNAPSHOT", *snapshot_lines])
        snapshot_tasks = snapshot.get("task_statuses", {})
        accepted = snapshot.get("accepted_candidates", {})
        lines.append(f"SNAPSHOT TASK EVIDENCE (showing {min(10, len(snapshot_tasks))} of {len(snapshot_tasks)})")
        for target, status in list(snapshot_tasks.items())[:10]:
            lines.append(f"- {target}: status={status}; accepted_candidate={accepted.get(target) or 'none'}")
        snapshot_issues = snapshot.get("issues", [])
        lines.append(f"SNAPSHOT ISSUES (showing {min(5, len(snapshot_issues))} of {len(snapshot_issues)})")
        for issue in snapshot_issues[:5]:
            lines.append(f"- {issue[:240]}")
        lines.append("Global snapshot failure does not mean every task failed. "
                     "Read the snapshot artifact and bump_task(task_id) for exact detail.")
    if review_phase:
        lines.extend(blocker_lines)  # Never truncate the critic's current snapshot behind repair prose.
    repairs = [row for row in bump_state.current_manifest_repairs(state)
               if not related or row.get("task_id") in related]
    if repairs:
        lines.extend(["", "CURRENT MANIFEST/REPRESENTATION REPAIR REQUESTS — not acceptance evidence"])
        for row in repairs[:6]:
            lines.append(f"- {row['task_id']}: {row['kind']}; {row['status']}; "
                         f"repair {row['repair_id']}; attempts={len(row.get('attempts', []))}")
            for blocker in row.get("blockers", [])[:2]:
                lines.append(f"  {blocker.get('code')}: {blocker.get('message', '')[:240]}")
        lines.append("Read bump_task(task_id).manifest_repairs for exact scope and blockers; "
                     "repair completion does not approve mathematical correspondence.")
    reviews = [(key, bump_representation.current_representation_review(state, key))
               for key in tasks if not related or key in related]
    reviews = [(key, row) for key, row in reviews if row]
    if reviews:
        lines.extend(["", "CURRENT REPRESENTATION REVIEWS — source correspondence, not proof completion"])
        for key, row in reviews[:6]:
            lines.append(f"- {key}: {row['status']}; input {row['input_sha256'][:12]}; "
                         f"bump_task('{key}') for exact evidence")
    if focus:
        lines.extend(["", "YOUR ASSIGNED/CLAIMED TASKS"])
        for target in sorted(focus):
            task = tasks[target]
            lines.append(f"- {target} [{task.get('status')}]: {task.get('title') or task.get('lean_decl')} "
                         f"{task.get('description', '')[:220]}")
        lines.append("Exact requirements, source citations and evidence: bump_task(task_id).")
        owned_files = [(path, row) for path, row in bump_files.reservations(state).items()
                       if focus.intersection({row["owner_task"], *row["shared_with"]})]
        if owned_files:
            lines.append("Reserved files: " + "; ".join(
                f"{path} (owner {row['owner_task']})" for path, row in owned_files[:6]))
    if review_phase and (last_round := formal.get("last_round")):
        lines.extend(["", "LAST FORMALIZATION ATTEMPT"])
        for owner, reason in list(last_round.get("blocked_launches", {}).items())[:5]:
            lines.append(f"- {owner}: {reason[:240]}")
    checkpoints = [record
                   for owner, records in state.get("worktree_checkpoints", {}).items()
                   for target, record in records.items()
                   if (review_phase or owner == bump_state.author_key(author))
                   and (not related or target in related)]
    if checkpoints:
        lines.extend(["", "SAVED PRIVATE WORK (not accepted candidates)"])
        for record in checkpoints[-5:]:
            lines.append(f"- {record['author']} / {record['task_id']} revision {record['task_revision']}: "
                         f"{record['ref']}; artifact {record['manifest_artifact']}")
    candidates = [
        item for item in state.get("formal_candidates", {}).values()
        if bump_state.candidate_is_current(state, item)
        and (not related or item.get("task_id") in related)
    ]
    candidates.sort(key=lambda item: (
        item.get("status") not in {"submitted", "merging"},
        item.get("status") != "failed", -(item.get("created_at") or 0),
    ))
    if candidates:
        lines.extend(["", "CURRENT FORMALIZATION CANDIDATES"])
        for item in candidates[:6]:
            lines.append(f"- {item['candidate_id']} [{item['status']}] stage={item.get('stage', 'complete')} task={item['task_id']} "
                         f"by {item['author']} at {item['commit_sha'][:12]}")
            if item.get("error"):
                lines.append(f"  failure: {item['error'][:240]}")
            for record in (item.get("build") or {}, item.get("verification") or {}):
                if record.get("artifact_id"):
                    lines.append(f"  artifact {record['artifact_id']}")
    if issues:
        lines.extend(["", "SOURCE ISSUES — RESOLVE WITH EVIDENCE, NEVER SILENTLY REWRITE"])
        relevant = sorted(issues, key=lambda item: bool(
            related and item.get("task_ids") and not related.intersection(item["task_ids"])
        ))
        for item in relevant[:5]:
            lines.append(f"- {item['issue_id']} [{item['status']}]: {item.get('description', '')[:220]}")
            for repair_id in item.get("repair_ids", [])[-2:]:
                repair = state.get("source_repairs", {}).get(repair_id, {})
                lines.append(f"  proposal {repair_id} by {repair.get('author')}: "
                             f"{repair.get('explanation', '')[:180]}; artifact {repair.get('artifact_id')}")
        lines.append("Reports require diagnosis: false alarm, encoding error, genuine source defect, or uncertain. "
                     "A proposed repair alone does not queue a replan; original documents stay unchanged.")
    for item in queued[:3]:
        lines.append(f"Queued replan: {item.get('reason', '')[:200]}")
    verified_dependencies = _verified_dependency_outputs(state, related - focus)
    if verified_dependencies:
        lines.extend(["", "MACHINE-VERIFIED DEPENDENCY OUTPUTS — not source-faithfulness approval"])
        for record in verified_dependencies[:6]:
            lines.append(f"- {record['task_id']}: current merged candidate {record['candidate_id']}; "
                         f"bump_task('{record['task_id']}')")
            for output in record["outputs"][:6]:
                lines.append(f"  {output['declaration']} — {output['file']}")
            if len(record["outputs"]) > 6:
                lines.append(f"  {len(record['outputs']) - 6} more outputs via bump_task.")
            if record.get("verification_artifact"):
                lines.append(f"  verification artifact {record['verification_artifact']}")
    findings = _relevant_findings(state, related)
    if findings:
        lines.extend(["", "LIVE FINDINGS — agent-reported, not Unity acceptance"])
        for item in findings[:6]:
            lines.append(f"- {item['finding_id']} by {item.get('author') or 'unknown'} "
                         f"task={item.get('target') or 'global'} "
                         f"(agent-reported confidence {item.get('confidence')}/100): "
                         f"{str(item.get('title') or '')[:160]}; read_finding('{item['finding_id']}')")
            if item.get("context_status"):
                lines.append(f"  capture context: {item['context_status']}; retained bytes are historical evidence.")
            if item.get("declarations"):
                declarations = item["declarations"]
                lines.append(f"  agent-reported declarations: {', '.join(declarations[:6])}"
                             + (f" (+{len(declarations) - 6} more)" if len(declarations) > 6 else ""))
            code = item.get("code_artifacts") or []
            for attachment in code[:3]:
                lines.append(f"  code {attachment['path']}: artifact {attachment['artifact_id']}")
            if len(code) > 3:
                lines.append(f"  {len(code) - 3} more code files via read_finding.")
            lines.append(f"  {item.get('content', '')[:220]}")
            if item.get("evidence"):
                lines.append(f"  agent-reported evidence: {item['evidence'][:180]}")
        lines.append("Read attached bytes with artifact_read; consume content and follow next_offset to null.")
    obstacles = [
        item for item in state.get("obstacles", {}).values()
        if item.get("status") == "open" and (not related or item.get("target") in related | {"", None})
    ]
    if obstacles:
        lines.extend(["", "AGENT-REPORTED OBSTACLES — not additional scheduling constraints"])
        for item in obstacles[-5:]:
            lines.append(f"- {item['obstacle_id']} task={item.get('target') or 'global'}: "
                         f"{item.get('goal_state', '')[:250]}")
    global_requirements = global_completion_requirements(state)
    if global_requirements:
        lines.extend(["", "REMAINING GLOBAL COMPLETION REQUIREMENTS — not local proof blockers",
                      "Independent work may continue. Missing helper proofs are work to develop or assign."])
        for row in global_requirements[:4]:
            lines.append(f"- {row.get('prerequisite_id')}: {row.get('message', '')[:200]}")
        lines.append("All source-accounting details: bump_requirements(offset=0).")
    if snapshot and not review_phase:
        lines.extend(snapshot_lines)
    requirements = formal.get("requirements", [])
    lines.extend([
        "", f"GLOBAL COVERAGE LEDGER: {len(requirements)} requirements",
        "Read bump_requirements(offset=0) and follow next_offset to null for ALL requirements. "
        "A focused task view or this bounded brief is not complete coverage.",
    ])
    selected_requirements = [
        item for item in requirements if not related or related.intersection(item["tasks"])
    ]
    if selected_requirements:
        lines.append("RELEVANT REQUIREMENT SUMMARIES" if related else "REQUIREMENT PREVIEW")
        for item in selected_requirements[:8]:
            lines.append(f"- {item['id']} → tasks {', '.join(item['tasks'])}: "
                         f"{item['statement'][:180]}")
        if len(selected_requirements) > 8:
            lines.append(f"- {len(selected_requirements) - 8} additional entries available through detail tools.")
    refs = source.get("source_refs") or []
    relevant_source_ids = {
        ref for item in selected_requirements for ref in item.get("source_components", [])
    }
    relevant_refs = [ref for ref in refs if not related or ref["ref_id"] in relevant_source_ids]
    lines.extend(["", "SUPPLIED SOURCE REFERENCES"])
    for ref in relevant_refs[:6]:
        lines.append(f"- {ref.get('ref_id')}: {str(ref.get('path', ''))[:140]} "
                     f"artifact {ref.get('artifact_id')} SHA-256 {ref.get('sha256')}")
    if len(relevant_refs) > 6:
        lines.append(f"- {len(relevant_refs) - 6} more references in the detail tools.")
    owned = [
        item for item in state.get("strategies", {}).values()
        if item.get("status") in {"claimed", "paused"}
        and bump_state.strategy_is_current(state, item)
        and bump_state.participates(item, author)
    ]
    if owned:
        lines.extend(["", "YOUR CLAIMED/ASSISTED STRATEGIES"])
        for item in owned[:6]:
            lines.append(f"- {item['strategy_id']} [{item['status']}] task={item.get('target')}: "
                         f"{item.get('description', '')[:200]}")
    yielded = [
        (owner, target, record)
        for owner, records in state.get("task_yields", {}).items()
        for target, record in records.items()
        if tasks.get(target, {}).get("status") == "pending"
        and (review_phase or owner == bump_state.author_key(author) or target in related)
    ]
    if yielded:
        yielded.sort(key=lambda row: (row[0] != bump_state.author_key(author), row[1], row[0]))
        lines.extend(["", "YIELDED ATTEMPTS (agent-local; independent approaches may continue)"])
        for owner, target, record in yielded[:8]:
            availability = "ready to reconsider" if bump_state.task_available_to(state, owner, target) else "deferred"
            lines.append(f"- {owner} / {target} [{availability}]: {record.get('reason', '')[:250]}; "
                         f"waiting for={','.join(record.get('waiting_for', [])) or 'new relevant work'}")
    visible_tasks = [tasks[target] for target in sorted(related) if target in tasks] if related else list(tasks.values())
    if visible_tasks:
        lines.extend(["", "RELEVANT TASK STATUS" if related else "TASK PREVIEW"])
        for task in visible_tasks[:10]:
            assignment = bump_state.assignment_view(state, task['task_id'])
            lines.append(f"- {task['task_id']} [{task['status']}]: {task.get('title') or task.get('lean_decl')}; "
                         f"representation={task.get('representation', {}).get('status', 'legacy')}, "
                         f"verification={task.get('verification', {}).get('status', 'pending')}, "
                         f"faithfulness={task.get('faithfulness', {}).get('status', 'unreviewed')}; "
                         f"owners={','.join(assignment['owners'])}; "
                         f"statement deps={','.join(task.get('statement_dependencies', []))}; "
                         f"proof deps={','.join(task.get('proof_dependencies', task.get('dependencies', [])))}")
    questions = [
        item for item in state.get("questions", {}).values()
        if item.get("status") == "open" and (
            not item.get("to") or bump_state.author_key(item.get("to"))
            == bump_state.author_key(author)
        ) and (not related or item.get("target") in related | {"", None})
    ]
    if questions:
        lines.extend(["", "OPEN QUESTIONS"])
        for item in questions[-5:]:
            lines.append(f"- {item['question_id']}: {item.get('body', '')[:250]}")
    attempts = [item for item in state.get("chunking_attempts", [])
                if item.get("candidate_id") == source.get("candidate_id")]
    if attempts and not related:
        lines.extend(["", "RECENT CHUNKING ATTEMPTS"])
        for item in attempts[-3:]:
            lines.append(f"- {item.get('author')} attempt {item.get('attempt')} "
                         f"[{item.get('status')}]: {item.get('reason', '')[:250]}")
    verdicts = state.get("critic_verdicts", [])
    if verdicts:
        verdict = verdicts[-1]
        if review_phase:
            lines.extend(["", "PRIOR CRITIC FEEDBACK — historical, not current task verification",
                          f"- snapshot={verdict.get('snapshot_id')}; main={verdict.get('main_sha')}"])
        else:
            lines.extend(["", "LATEST FORMALIZATION VERDICT"])
        lines.append(f"- {verdict.get('verdict')} by {verdict.get('author')}: "
                     f"{verdict.get('summary', '')[:350]}")
    if state.get("final_report"):
        lines.append(f"Run report: artifact {state['final_report'].get('artifact_id')}")
    text = "\n".join(lines)
    try:
        limit = max(2_000, min(32_000, int(os.getenv("UNITY_BUMP_BRIEF_CHARS", "12000"))))
    except ValueError:
        limit = 12_000
    suffix = "\n...[brief truncated] Use bump_task or bump_requirements."
    return text if len(text) <= limit else text[:limit - len(suffix)].rstrip() + suffix


def forum_post(thread_id: str, author: str, content: str, reply_to: list[str] | None = None) -> dict:
    """Post free-form discussion; this does not reserve work or submit results."""
    author = _author(author)
    return discussion.forum_post(_ensure_thread(thread_id), author, content, reply_to)


def forum_read(thread_id: str, sort: str = "hot") -> dict:
    """Read one raw discussion thread when the compact brief is insufficient."""
    return discussion.forum_read(_ensure_thread(thread_id), sort)


def artifact_info(artifact_id: str) -> dict:
    """Return immutable artifact metadata without loading its content."""
    return artifacts.artifact_info(_artifacts_dir(), artifact_id)


def artifact_read(artifact_id: str, offset: int = 0, limit: int = 12000) -> dict:
    """Read one bounded page of an immutable artifact."""
    return _server_core.formal_artifact_read(_hooks, 'bump', artifact_id, offset, limit)


def read_finding(finding_id: str) -> str:
    """Read an exact finding and its immutable code references, including superseded work."""
    return _server_core.read_finding(_hooks, bump_state, finding_id)


def register_strategy(
    author: str,
    description: str,
    target: str = "",
    strategy_family: str = "",
    central_claim: str = "",
) -> dict:
    """Register one distinct strategy for the current formalization target."""
    return _server_core.register_strategy(
        _hooks, bump_state, author, description, target, strategy_family, central_claim,
    )


def claim_strategy(strategy_id: str, author: str) -> dict:
    """Atomically reserve a registered strategy."""
    return bump_state.claim_strategy(FORUM_DIR, strategy_id, _author(author))


def reserve_files(author: str, task_id: str, paths: list[str],
                  share_with: list[str] | None = None) -> dict:
    """Reserve task files; only the owning task can explicitly grant other tasks sharing."""
    from .. import bump_files
    return _server_core.reserve_files(_hooks, bump_files, author, task_id, paths, share_with)


def assist_strategy(strategy_id: str, author: str, contribution: str = "") -> dict:
    """Join a claimed strategy with a distinct supporting contribution."""
    return bump_state.assist_strategy(FORUM_DIR, strategy_id, _author(author), contribution)


def unclaim_strategy(strategy_id: str, author: str, reason: str = "") -> dict:
    """Release an owned strategy that may remain viable."""
    return _server_core.unclaim_strategy(_hooks, bump_state, strategy_id, author, reason)


def yield_task(author: str, task_id: str, reason: str,
               waiting_for: list[str] | None = None) -> dict:
    """End this agent's attempt, preserving work and other agents' approaches."""
    return _server_core.yield_task(_hooks, bump_state, author, task_id, reason, waiting_for)


def mark_strategy_incorrect(strategy_id: str, author: str, reason: str) -> dict:
    """Close an owned strategy after establishing why it cannot work."""
    return _server_core.mark_strategy_incorrect(_hooks, bump_state, strategy_id, author, reason)


MAX_FINDING_FILES = 8
MAX_FINDING_FILE_BYTES = 256 * 1024
MAX_FINDING_TOTAL_BYTES = 1024 * 1024


def _read_finding_file(tree_fd: int, relative: Path) -> bytes:
    """Read a stable bounded source file, without following any path-component symlink."""
    return _server_core._read_finding_file(_hooks, tree_fd, relative)


def _snapshot_finding_files(author: str, files: list[str], target: str) -> tuple[list[dict], dict]:
    """Save explicitly shared source; never create/commit/reset an agent's worktree."""
    return _server_core._snapshot_finding_files(_hooks, bump_state, 'bump', author, files, target)


def publish_finding(
    author: str,
    kind: str,
    title: str,
    content: str,
    confidence: Annotated[int, Field(
        ge=0, le=100, strict=True,
        description="Integer confidence from 0 to 100; 95 means 95%, not 0.95.",
    )],
    target: str = "",
    strategy_id: str = "",
    evidence: str = "",
    supersedes: str = "",
    declarations: list[str] | None = None,
    files: list[str] | None = None,
) -> dict:
    """Publish live knowledge; optionally snapshot named private Lean files during formalizing.

    Declarations and checks are agent-reported, not verified by publication.
    Include any private imports needed for reuse; files are never auto-imported or merged.
    Attach up to eight files, 256 KiB per file and 1 MiB combined.
    """
    return _server_core.formal_publish_finding(
        _hooks, bump_state, 'bump', author, kind, title, content, confidence, target, strategy_id,
        evidence, supersedes, declarations, files,
    )


def report_obstacle(
    author: str,
    goal_state: str,
    target: str = "",
    tried: str = "",
    hypothesis: str = "",
) -> dict:
    """Report a concrete blocker visible to every bump worker."""
    author = _author(author)
    result = bump_state.report_obstacle(
        FORUM_DIR, author, goal_state, target=target, tried=tried, hypothesis=hypothesis,
    )
    _mirror(author, f"OBSTACLE {result['obstacle_id']}", goal_state, target)
    return result


def ask_question(author: str, body: str, to: str = "", target: str = "") -> dict:
    """Ask a targeted or global bump question."""
    return bump_state.ask_question(FORUM_DIR, _author(author), body, to=to, target=target)


def answer_question(question_id: str, author: str, body: str) -> dict:
    """Answer an open bump question."""
    return bump_state.answer_question(FORUM_DIR, question_id, _author(author), body)


def emit_formalization_candidate(
    strategy_id: str,
    author: str,
    task_id: str,
    commit_sha: str,
    notes: str = "",
    supersedes: str = "",
    stage: Literal["representation", "complete"] = "complete",
    outputs: list[dict] | None = None,
    obsolete_files: list[dict] | None = None,
) -> dict:
    """Compatibility API for submitting an already-committed implementation."""
    author = _author(author)
    with _finalization_lock(author):
        return _submit_formal_commit(
            strategy_id, author, task_id, commit_sha,
            notes=notes, supersedes=supersedes, stage=stage, outputs=outputs,
            obsolete_files=obsolete_files,
        )


def finalize_formalization(
    strategy_id: str,
    author: str,
    task_id: str,
    changed_paths: list[str] | None = None,
    notes: str = "",
    supersedes: str = "",
    stage: Literal["representation", "complete"] = "complete",
    outputs: list[dict] | None = None,
    obsolete_files: list[dict] | None = None,
) -> dict:
    """Commit current worktree bytes and submit one immutable formal candidate.

    Unchanged complete work submits the existing commit for re-verification.
    An unchanged, already-adopted representation returns its existing acceptance.

    The Bump controller checks and integrates the exact resulting commit.
    Declaration repairs may integrate provisionally while other errors remain;
    final migration acceptance requires native selected-source verification.
    """
    author = _author(author)
    if stage not in {"representation", "complete"}:
        raise ValueError("candidate stage must be representation or complete")
    outputs = normalize_outputs(outputs) if outputs is not None else None
    with _finalization_lock(author):
        preflight = bump_state.preflight_formal_submission(
            FORUM_DIR, strategy_id, author, task_id, stage=stage, outputs=outputs,
        )
        if preflight["status"] != "ok":
            return preflight
        state = bump_state.load_state(FORUM_DIR)
        task = state.get("formal_tasks", {}).get(task_id)
        if state.get("phase") != "formalizing" or not task:
            raise ValueError("formalization task is unavailable")
        if task.get("status") != "pending":
            raise ValueError(f"formalization task is {task.get('status')}, not finalizable")
        if ((state['formalization'].get('contract') or {}).get('version') == 3
                and not (outputs or task.get('outputs'))
                and task.get("migration", {}).get("kind") != "command"):
            raise ValueError("a first candidate requires its declaration/file outputs")
        strategy = state.get("strategies", {}).get(strategy_id)
        if (
            not strategy
            or strategy.get("phase") != "formalizing"
            or strategy.get("target") != task_id
            or not bump_state.strategy_is_current(state, strategy)
            or strategy.get("status") != "claimed"
            or not bump_state.participates(strategy, author)
        ):
            raise ValueError("author must own or assist a strategy for this formal task")

        tree = worktree.agent_worktree(_root(), author).resolve()
        if not tree.is_dir():
            raise ValueError(f"no active worktree for agent '{author}'")

        selected: list[str] = []
        for raw in changed_paths or []:
            relative = Path(str(raw))
            if relative.is_absolute():
                try:
                    relative = relative.resolve().relative_to(tree)
                except ValueError as exc:
                    raise ValueError("changed paths must be inside the agent worktree") from exc
            resolved = (tree / relative).resolve()
            try:
                normalized = resolved.relative_to(tree).as_posix()
            except ValueError as exc:
                raise ValueError("changed paths must be inside the agent worktree") from exc
            if not normalized or normalized.split("/", 1)[0] in {
                ".git", ".unity", ".lake", ".worktrees",
            }:
                raise ValueError(f"runtime/build path cannot be finalized: {normalized}")
            selected.append(normalized)

        if selected:
            _git(tree, "add", "--", *selected)
        else:
            _git(tree, "add", "--all")

        staged = [
            item for item in _git(
                tree, "diff", "--cached", "--name-only", "-z"
            ).stdout.split("\0") if item
        ]
        blocked = [
            path for path in staged
            if path.split("/", 1)[0] in {".git", ".unity", ".lake", ".worktrees"}
        ]
        if blocked:
            _git(tree, "reset", check=False)
            raise ValueError("candidate includes runtime/build paths: " + ", ".join(blocked))

        committed = False
        if staged:
            expected_file = str(task.get("lean_file") or "").strip().lstrip("./")
            # The proof may already be committed; the staged repair can live in
            # another file. Check the complete candidate, not just this commit.
            base = _git(tree, "merge-base", "HEAD", worktree.main_commit(_root())).stdout.strip()
            candidate_paths = _git(
                tree, "diff", "--cached", "--name-only", "-z", base,
            ).stdout.split("\0")
            if ((state['formalization'].get('contract') or {}).get('version') != 3
                    and expected_file and expected_file not in candidate_paths):
                _git(tree, "reset", check=False)
                raise ValueError(
                    f"candidate does not change the target file '{expected_file}'"
                )
            commit = _git(
                tree,
                "-c", f"user.name=Unity ({author})",
                "-c", "user.email=unity@localhost",
                "commit", "-m", f"UNITY: bump candidate for {task_id}",
                check=False,
            )
            if commit.returncode:
                raise ValueError(commit.stderr.strip() or "could not commit formalization")
            committed = True

        head = _git(tree, "rev-parse", "HEAD").stdout.strip()
        result = _submit_formal_commit(
            strategy_id, author, task_id, head,
            notes=notes, supersedes=supersedes, stage=stage, outputs=outputs,
            obsolete_files=obsolete_files,
            submission_context=preflight["context"],
        )
        return {
            **result,
            "committed": committed,
            "changed_paths": staged,
            "commit_sha": head,
        }


def _current_formal_candidate(state: dict, candidate: dict) -> bool:
    return bump_state.candidate_is_current(state, candidate)


def has_pending_formal_candidate(state: dict, author: str = "") -> bool:
    """Whether current-revision candidate bytes must remain on an author's branch."""
    return _server_core.has_pending_formal_candidate(_hooks, bump_state, state, author)


def unresolved_formal_tasks(state: dict, author: str) -> list[str]:
    """Current claimed/assisted work and queued candidate targets for an author."""
    return _server_core.unresolved_formal_tasks(_hooks, bump_state, state, author)


def _sync_blocked(reason: str, error: str) -> dict:
    return {"ok": False, "blocked": True, "reason": reason, "error": error}


def _accepted_formal_main(state: dict) -> str:
    return _server_core._accepted_formal_main(_hooks, state)


def ready_statement_prerequisites(state: dict, task_id: str) -> list[dict]:
    """Ready missing interfaces upstream of a blocked informal assignment only."""
    return _server_core.ready_statement_prerequisites(bump_state, state, task_id)


def _declared_prerequisite(state: dict, task_id: str, prerequisite_id: str) -> bool:
    """An exact repair may revisit an existing statement or proof prerequisite."""
    return _server_core._declared_prerequisite(state, task_id, prerequisite_id)


def _checkpoint_manifest_path(author: str, task_id: str, run_id: str) -> Path:
    key = bump_state.digest([run_id, bump_state.author_key(author), task_id])
    return FORUM_DIR / "worktree-checkpoints" / f"{key}.json"


def _worktree_assignment_path(author: str, state: dict) -> Path:
    key = bump_state.digest([state.get("run_id", ""), bump_state.author_key(author)])
    return FORUM_DIR / "worktree-checkpoints" / f"{key}.assignment.json"


def _record_worktree_assignment(author: str, task_id: str, revision: int | None,
                               state: dict, *, pending: bool = False,
                               repair_handoff: dict | None = None) -> dict:
    return _server_core._record_worktree_assignment(
        _hooks, bump_state, author, task_id, revision, state, pending=pending,
        repair_handoff=repair_handoff,
    )


def _saved_task_checkpoint(author: str, task_id: str, state: dict) -> dict | None:
    return _server_core._saved_task_checkpoint(_hooks, bump_state, author, task_id, state)


def _checkpoint_task_worktree(tree: Path, author: str, task_id: str, task_revision: int | None) -> dict:
    """Checkpoint a stopped, locked tree before reassignment; never accept it.

    The immutable ref/artifacts and small recovery manifest precede any reset.
    Ignored private files are not added to Git or mixed into future candidates.
    """
    files = []
    ignored = _git(tree, "ls-files", "--others", "--ignored", "--exclude-standard", "-z",
                   "--", ".", ":(exclude).unity", ":(exclude).lake").stdout
    for relative in ignored.split("\0"):
        if not relative:
            continue
        path = tree / relative
        info = path.lstat()
        entry = {"path": relative, "mode": stat.S_IMODE(info.st_mode)}
        if stat.S_ISLNK(info.st_mode):
            entry["symlink"] = os.readlink(path)
        elif stat.S_ISREG(info.st_mode):
            entry["data"] = base64.b64encode(path.read_bytes()).decode("ascii")
        else:
            raise ValueError(f"Cannot checkpoint private special file {relative}; work preserved")
        files.append(entry)
    state = bump_state.load_state(FORUM_DIR)
    archived = artifacts.store_text(
        _artifacts_dir(), json.dumps({"files": files}), kind="bump_private_files",
        producer=author, metadata={"task_id": task_id, "task_revision": task_revision},
    ) if files else None
    # Tracked files can live below ignored parents. Updating those tracked
    # paths is valid, while adding the same explicit paths as new files is not.
    # Keep nonignored new files separate so no force-add exposes private state.
    for listing, staging in (("--cached", "--update"), ("--others", "--all")):
        names = _git(tree, "ls-files", listing, "--exclude-standard", "-z",
                     "--", ".", ":(exclude).unity", ":(exclude).lake").stdout.split("\0")
        names = sorted({name for name in names if name})
        for start in range(0, len(names), 256):
            _git(tree, "--literal-pathspecs", "add", staging, "--", *names[start:start + 256])
    staged = _git(tree, "diff", "--cached", "--quiet", check=False)
    if staged.returncode not in {0, 1}:
        raise ValueError("Cannot inspect checkpoint index; work preserved")
    if staged.returncode or _git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0:
        _git(tree, "commit", "-m", "UNITY: checkpoint private bump attempt")
    head = _git(tree, "rev-parse", "HEAD").stdout.strip()
    reference = f"refs/unity/bump-checkpoints/{uuid.uuid4().hex}"
    _git(tree, "update-ref", reference, head)
    run_id = state.get("run_id", "")
    checkpoint = {"author": author, "task_id": task_id, "task_revision": task_revision,
                  "run_id": run_id, "ref": reference, "commit_sha": head,
                  "ignored_artifact": archived["artifact_id"] if archived else None}
    manifest = artifacts.store_text(
        _artifacts_dir(), json.dumps(checkpoint), kind="bump_task_checkpoint",
        producer=author, metadata={"task_id": task_id, "run_id": run_id},
    )
    checkpoint["manifest_artifact"] = manifest["artifact_id"]
    path = _checkpoint_manifest_path(author, task_id, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    # This small durable pointer recovers the checkpoint if the process exits
    # after reset but before its Forum transaction is committed.
    artifacts._atomic_write(path, (json.dumps(checkpoint) + "\n").encode())
    return checkpoint


def _restore_private_files(tree: Path, artifact_id: str) -> list[str]:
    """Restore only private paths; never follow a parent symlink out of the tree."""
    return _server_core._restore_private_files(_hooks, tree, artifact_id)


def _restore_task_checkpoint_if_current(
    tree: Path, author: str, task_id: str, task_revision: int | None, state: dict, main_sha: str,
) -> dict:
    return _server_core._restore_task_checkpoint_if_current(
        _hooks, bump_state, tree, author, task_id, task_revision, state, main_sha,
    )


def _reset_formal_assignment(tree: Path, author: str, task_id: str, revision: int | None,
                             state: dict, main_sha: str, *, repair_handoff: dict | None = None) -> dict:
    # The previous task is already checkpointed (or complete/clean). Persist
    # the intended assignment BEFORE changing Git, so an interrupted restore
    # cannot subsequently checkpoint the target bytes under the previous task.
    return _server_core._reset_formal_assignment(
        _hooks, tree, author, task_id, revision, state, main_sha, repair_handoff=repair_handoff,
    )


def _finish_repair_handoff(state: dict, author: str, handoff: dict) -> None:
    """Release only the checkpointed related claim, after successful reset."""
    return _server_core._finish_repair_handoff(bump_state, state, author, handoff)


def prepare_formal_worktree(
    author: str,
    previous_task: str = "",
    next_task: str = "",
    *,
    expected_revision: int | None = None,
    repair_id: str = "",
    repair_input_sha256: str = "",
) -> dict:
    """Prepare a stopped worker for another task without erasing unresolved work.

    Completed work may be refreshed; yielded/prerequisite work is checkpointed
    before reassignment, including ignored private files. This is
    controller-only, not an agent tool. The state lock
    serializes the final guard with new claims; the author lock protects both
    candidate submission APIs and their immutable commit ancestry.
    """
    author = _author(author)
    with _merge_lock(), _finalization_lock(author), bump_state.transaction(FORUM_DIR) as state:
        assignments = state.setdefault("worker_tasks", {})
        identity = bump_state.author_key(author)
        # Forum registration can change an intended target, but cannot change
        # which task's private source this worktree actually contains.
        previous_task = assignments.get(identity, previous_task)
        formal = state["formalization"]
        if state.get("phase") != "formalizing" or (
            expected_revision is not None and formal.get("revision") != expected_revision
        ):
            return _sync_blocked("phase_changed", "Formalization phase/revision changed; work preserved.")
        target_task = state.get("formal_tasks", {}).get(next_task, {})
        if target_task.get("status") != "pending":
            return _sync_blocked("task_unavailable", "The next formal task is no longer pending.")
        repair_allowed = bool(repair_id and repair_input_sha256 and bump_state.repair_available_to(
            state, author, next_task, repair_id, repair_input_sha256,
        ))
        if (repair_id or repair_input_sha256) and not repair_allowed:
            return _sync_blocked("repair_changed", "The exact repair permission is no longer current; work preserved.")
        if not repair_allowed and not bump_state.task_ready(state, target_task):
            return _sync_blocked("dependencies_pending", "The next formal task has unresolved dependencies.")
        if has_pending_formal_candidate(state, author):
            return _sync_blocked("candidate_pending", "Candidate review is pending; its branch is preserved.")
        tree = worktree.agent_worktree(_root(), author)
        if not tree.is_dir():
            return _sync_blocked("missing_worktree", "The agent has no active worktree.")
        assignment_path = _worktree_assignment_path(author, state)
        assignment = json.loads(assignment_path.read_text()) if assignment_path.is_file() else {}
        handoff = assignment.get("repair_handoff") or {}
        handoff_finished = bool(handoff and state.get("task_yields", {}).get(identity, {}).get(
            handoff["previous_task"], {}).get("repair_handoff_sha256") == bump_state.digest(handoff))
        if handoff and not handoff_finished:
            # A durable assignment can advance before the Forum claim release
            # commits. Revalidate its exact source-bound repair before retrying
            # the reset or completing that interrupted release.
            previous = state["formal_tasks"].get(handoff["previous_task"], {})
            checkpoint = _saved_task_checkpoint(author, handoff["previous_task"], state)
            if (not repair_allowed or handoff.get("repair_id") != repair_id
                    or handoff.get("repair_input_sha256") != repair_input_sha256
                    or handoff.get("source_identity_sha256") != bump_state.digest(state.get("input_source") or {})
                    or handoff.get("next_task") != next_task
                    or handoff.get("next_task_revision") != target_task.get("revision")
                    or handoff.get("previous_task_revision") != previous.get("revision")
                    or not _declared_prerequisite(state, handoff["previous_task"], next_task)
                    or not checkpoint
                    or checkpoint.get("manifest_artifact") != handoff.get("checkpoint_manifest_artifact")):
                return _sync_blocked("repair_changed", "Checkpointed repair handoff changed; claims and work preserved.")
            if set(unresolved_formal_tasks(state, author)) - {handoff["previous_task"], next_task}:
                return _sync_blocked("unresolved_work", "Unrelated unfinished task work is preserved.")
            state.setdefault("worktree_checkpoints", {}).setdefault(identity, {})[handoff["previous_task"]] = checkpoint
        recovered = {}
        if assignment.get("pending"):
            main_sha = _accepted_formal_main(state)
            if not main_sha:
                return _sync_blocked("main_changed", "Main differs from the accepted formalization revision.")
            recovered = _reset_formal_assignment(
                tree, author, assignment["task_id"], assignment["task_revision"], state, main_sha,
                repair_handoff=handoff if not handoff_finished else None,
            )
            if not recovered.get("ok"):
                return recovered
            assignment["pending"] = False
        if handoff and not handoff_finished:
            _finish_repair_handoff(state, author, handoff)
            recovered["parked_checkpoint"] = checkpoint
        if assignment:
            previous_task = assignment["task_id"]
            assignments[identity] = previous_task
        # A legacy assignment has no reliable revision binding; save it for
        # selective reuse, never relabel its bytes with today's task revision.
        previous_revision = assignment.get("task_revision")
        retired = state.get("retired_tasks", {}).get(previous_task, {})
        continuing_refinement = next_task in retired.get("replaced_by", [])
        if previous_task == next_task or continuing_refinement:
            result = {"ok": True, "preserved": True, "worktree": str(tree), **recovered}
            # Representation-only adoption keeps this task alive. Bring a clean
            # stopped tree onto accepted main so later candidates do not submit
            # its already-integrated representation again. Never erase edits.
            main_sha = _accepted_formal_main(state)
            if (not result.get("checkpoint_restored")
                    and (formal.get("contract") or {}).get("version") == 3 and main_sha
                    and not _git(tree, "status", "--porcelain", "--untracked-files=no").stdout.strip()):
                merged = _git(tree, "merge", "--no-edit", "--no-autostash", "--no-overwrite-ignore",
                              main_sha, check=False)
                if merged.returncode:
                    result["sync_warning"] = "Resolve the preserved worktree merge conflict before finalizing."
            # Keep recovery provenance until a later transaction observes the
            # committed yield. A crash after this durable write must not orphan
            # the dependent claim even when the Git reset already succeeded.
            _record_worktree_assignment(author, next_task, target_task.get("revision"), state,
                                       repair_handoff=handoff if not handoff_finished else None)
            return result
        previous = state.get("formal_tasks", {}).get(previous_task, {})
        # A refinement can introduce a missing interface and block every former
        # assignment. An unclaimed attempt can help that prerequisite after its
        # private work has been saved.
        prerequisite_reassignment = next_task in {
            item["task_id"] for item in ready_statement_prerequisites(state, previous_task)
        }
        repair_reassignment = repair_allowed and _declared_prerequisite(state, previous_task, next_task)
        yielded_reassignment = bump_state.has_yielded(state, author, previous_task)
        unresolved = set(unresolved_formal_tasks(state, author))
        if yielded_reassignment or repair_reassignment:
            unresolved.discard(next_task)  # The agent may already have claimed its chosen next task.
        if repair_reassignment:
            # The stopped worker's related dependent claim can be parked only
            # after its source is checkpointed below. Unrelated claims remain
            # a hard blocker; other authors' participation is never released.
            unresolved.discard(previous_task)
        if unresolved or (
            previous_task and previous.get("status") != "complete"
            and not prerequisite_reassignment and not yielded_reassignment and not repair_reassignment
        ):
            return _sync_blocked("unresolved_work", "Unfinished task work is preserved; resume it first.")
        main_sha = _accepted_formal_main(state)
        if not main_sha:
            return _sync_blocked("main_changed", "Main differs from the accepted formalization revision.")
        if previous.get("status") == "complete":
            checkpoint = None
            if previous.get("migration"):
                # Another declaration's merge can clear this task's diagnostics
                # while its stopped worker still has useful private edits.
                checkpoint = _checkpoint_task_worktree(
                    tree, author, previous_task, previous_revision,
                )
                state.setdefault("worktree_checkpoints", {}).setdefault(identity, {})[previous_task] = checkpoint
            result = _reset_formal_assignment(
                tree, author, next_task, target_task.get("revision"), state, main_sha,
            )
            if checkpoint:
                result["parked_checkpoint"] = checkpoint
            return result

        private_status = _git(tree, "status", "--porcelain", "--", ".",
                              ":(exclude).unity", ":(exclude).lake").stdout.strip()
        ignored = _git(tree, "ls-files", "--others", "--ignored", "--exclude-standard", "-z",
                       "--", ".", ":(exclude).unity", ":(exclude).lake").stdout
        private_commits = _git(tree, "merge-base", "--is-ancestor", "HEAD", main_sha, check=False).returncode != 0
        if repair_reassignment or ((prerequisite_reassignment or yielded_reassignment) and (
                private_status or ignored or private_commits)):
            checkpoint = _checkpoint_task_worktree(
                tree, author, previous_task, previous_revision,
            )
            state.setdefault("worktree_checkpoints", {}).setdefault(identity, {})[previous_task] = checkpoint
            handoff = {"previous_task": previous_task, "previous_task_revision": previous.get("revision"),
                       "next_task": next_task, "next_task_revision": target_task.get("revision"),
                       "repair_id": repair_id, "repair_input_sha256": repair_input_sha256,
                       "source_identity_sha256": bump_state.digest(state.get("input_source") or {}),
                       "checkpoint_manifest_artifact": checkpoint["manifest_artifact"]} if repair_reassignment else None
            result = _reset_formal_assignment(
                tree, author, next_task, target_task.get("revision"), state, main_sha,
                repair_handoff=handoff,
            )
            if result.get("ok"):
                result["parked_checkpoint"] = checkpoint
                if repair_reassignment:
                    _finish_repair_handoff(state, author, handoff)
            return result

        # A fresh/unassigned tree has no known obsolete task. Never reset it:
        # accept a clean ancestor of main, but preserve unexplained local work.
        if private_status:
            return _sync_blocked("dirty_worktree", "Local edits are preserved; reconcile them before changing tasks.")
        if ignored:
            return _sync_blocked("ignored_work", "Ignored private files are preserved; reconcile them before changing tasks.")
        if private_commits:
            return _sync_blocked("local_commits", "Private commits are preserved; reconcile them before changing tasks.")
        merged = _git(tree, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", main_sha, check=False)
        if merged.returncode:
            return _sync_blocked("local_commits", merged.stderr.strip() or "Unassigned commits are preserved.")
        worktree.link_runtime_state(tree, _root())
        worktree.symlink_lake_cache(tree, _root())
        if _saved_task_checkpoint(author, next_task, state):
            return _reset_formal_assignment(
                tree, author, next_task, target_task.get("revision"), state, main_sha,
            )
        _record_worktree_assignment(author, next_task, target_task.get("revision"), state)
        return {"ok": True, "main_sha": main_sha, "worktree": str(tree)}


def sync_from_main(author: str, reason: str = "") -> dict:
    """Merge accepted main without discarding edits, candidate commits, or claims."""
    return _server_core.sync_from_main(_hooks, bump_state, author, reason)


def refine_chunks(author: str, expected_revision: int,
                  changes: bump_state.ChunkRefinement) -> dict:
    """Revise informal nodes with an atomic state-revision check and explicit split/merge lineage.

    Upserts are complete informal node rows. Replacements name old_ids, new_ids,
    and a reason. Source obligations and machine-owned status cannot be edited.
    """
    return _server_core.project_refine_chunks(_hooks, bump_state, author, expected_revision, changes)


def report_source_issue(
    author: str, anchor_ids: list[str], description: str,
    task_ids: list[str] | None = None,
) -> dict:
    """Report an exact source gap for investigation, without editing supplied bytes.

    Cite frozen anchor IDs, or original source-reference IDs before chunking has
    registered anchors; in that case put the precise location in description.
    """
    return _server_core.report_source_issue(_hooks, bump_state, author, anchor_ids, description, task_ids)


def submit_source_repair(
    author: str, issue_id: str, explanation: str, evidence: str, replacement: str = "",
) -> dict:
    """Propose an evidence-backed local repair; this is not an approval or source rewrite.

    Original files remain immutable. Unity binds the proposal to the source issue
    and requires explicit argument/critic review before accepting the repaired proof.
    """
    return _server_core.submit_source_repair(
        _hooks, bump_state, 'bump', author, issue_id, explanation, evidence, replacement,
    )


def request_rechunk(author: str, reason: str, task_ids: list[str] | None = None) -> dict:
    """Queue a contract repair, naming affected tasks when known.

    This does not acquire the merge lock or interrupt verification in progress.
    Unity applies the request safely, preserving unaffected accepted work.
    """
    return _server_core.request_rechunk(_hooks, bump_state, author, reason, task_ids)


def submit_representation_review(author: str, task_id: str, review: RepresentationReview) -> dict:
    """Submit evidence for the exact input assigned to this fresh representation reviewer."""
    return _server_core.submit_representation_review(_hooks, bump_representation, author, task_id, review)


def submit_source_diagnosis(author: str, issue_id: str, review: SourceDiagnosis) -> dict:
    """Classify a reported source problem before repair adoption or encoding invalidation."""
    return _server_core.submit_source_diagnosis(_hooks, bump_representation, author, issue_id, review)


def submit_formalization_verdict(
    author: str,
    verdict: str,
    summary: str,
    review: SemanticReview,
    reopen_tasks: list[str] | None = None,
    evidence: str = "",
    representation_repairs: list[RepresentationRepairRequest] | None = None,
) -> dict:
    """Submit snapshot-bound semantic evidence. Approval requires every requirement to pass.

    Read bump_status() for the current snapshot_id and immutable requirements.
    Free-text evidence is optional context, never a substitute for structured review.
    Approval remains pending until the controller verifies that source bytes are unchanged.
    Optional representation_repairs route focused v3 lean_reopen work; they never approve outputs.
    """
    return _server_core.submit_formalization_verdict(
        _hooks, bump_state, author, verdict, summary, review, reopen_tasks, evidence,
        representation_repairs,
    )


COMMON = (
    bump_status, bump_metrics, bump_brief,
    bump_task, bump_requirements, read_finding,
    forum_post, forum_read, artifact_info, artifact_read,
)
COORDINATION = (
    register_strategy, claim_strategy, assist_strategy, unclaim_strategy,
    mark_strategy_incorrect, yield_task, publish_finding, report_obstacle,
    ask_question, answer_question,
)
SOURCE_FEEDBACK = (publish_finding, report_obstacle, ask_question, answer_question,
                   report_source_issue, submit_source_repair)


def validate_chunks() -> dict:
    """Read and validate this attempt's draft DAG; do not accept it or change state."""
    draft_path = os.getenv("UNITY_BUMP_DRAFT_PATH", "")
    if not draft_path:
        raise ValueError("validate_chunks requires an assigned chunking draft path")
    from ..bump_input import bump_paths
    from ..bump_runtime import validate_chunking_draft
    from ..config import Paths

    paths = bump_paths(Paths.from_unity_dir(_root() / ".unity"))
    return validate_chunking_draft(paths, Path(draft_path))


PROFILE_TOOLS = {
    "chunking": COMMON + SOURCE_FEEDBACK + (validate_chunks,),
    "formalizing": COMMON + COORDINATION + (
        finalize_formalization, emit_formalization_candidate, sync_from_main, request_rechunk,
        report_source_issue, submit_source_repair, refine_chunks,
        reserve_files,
    ),
    "critic": COMMON + SOURCE_FEEDBACK + (request_rechunk, submit_formalization_verdict),
    "retrospective": COMMON,
    "source_repair": COMMON + SOURCE_FEEDBACK + (submit_source_diagnosis,),
    "representation_review": COMMON + (submit_representation_review,),
}


def build_server(profile: str) -> FastMCP:
    """Expose only the independent bump tools required by this phase."""
    if profile not in PROFILES:
        raise ValueError(f"Unknown bump MCP profile: {profile}")
    if _COMPILER_WORKFLOW:
        from . import bump_workflow_server
        return bump_workflow_server.build_server(profile)
    if profile not in PROFILE_TOOLS:
        raise ValueError("compiler Bump profile requires compiler-migration-v2 state")
    server = FastMCP(f"unity-bump-forum-{profile}")
    for tool in PROFILE_TOOLS[profile]:
        server.tool(tool)
    return server


def run(forum_dir: Path, project_root: Path, profile: str) -> None:
    configure(forum_dir, project_root, profile)
    build_server(profile).run()


def main() -> None:
    """Read the command arguments and start the Forum server for the selected profile."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forum-dir", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--profile", choices=sorted(PROFILES), required=True)
    args = parser.parse_args()
    run(args.forum_dir, args.project_root, args.profile)


if __name__ == "__main__":
    main()
