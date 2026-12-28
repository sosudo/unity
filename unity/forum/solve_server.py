"""Phase-scoped Forum for solve's informal and formal work.

Both phases share solve-state.json and discussion; formal tools are independent
solve-owned copies. Prove and standalone autoformalize use other interfaces.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from functools import wraps
from pathlib import Path
from typing import Literal

from fastmcp import FastMCP

from .. import artifacts, worktree
from .. import solve as _pipeline
from ..config import Paths
from ..solve import solve_contract, solve_state, solve_spec as solve_files, solve_representation
from . import server as discussion
from ..core import server as _server_core

SemanticReview = solve_files.SemanticReview
RepresentationRepairRequest = solve_files.RepresentationRepairRequest
RepresentationReview = solve_files.RepresentationReview
SourceDiagnosis = solve_files.SourceDiagnosis
normalize_outputs = solve_files.normalize_outputs

_hooks = sys.modules[__name__]

PIPELINE = "solve"
FORUM_DIR = Path("forum")
PROJECT_ROOT: Path | None = None
PROFILE = "solving"
PROFILES = {"solving", "solution_review", "chunking", "formalizing", "critic", "retrospective", "source_repair", "representation_review"}


def _pending_paper(state):
    """Use only the submitted paper during an independent review."""
    if PROFILE == "solution_review" and state["phase"] == "solution_review":
        return state["solution_candidates"].get(state["solution"]["current_candidate"], {})


def _paper_inputs(paper):
    """Keep the paper identity and the component references for a repair request."""
    keys = ("candidate_id", "author", "artifact_id", "sha256", "status", "solution_revision")
    return {**{key: paper[key] for key in keys if key in paper},
            "components": [{"result_id": part["result_id"], "task_id": part["task_id"]}
                           for part in paper.get("components", ())]}


def _after_review(tool):
    """Withhold discussion and unrelated artifacts while the decision is pending."""
    @wraps(tool)
    def call(*args, **kwargs):
        if PROFILE == "solution_review" and (paper := _pending_paper(solve_state.load_state(FORUM_DIR))) is not None:
            if tool.__name__ not in {"artifact_info", "artifact_read"}:
                raise ValueError("Wait for the paper decision before you use the discussion tools.")
            artifact_id = args[0] if args else kwargs.get("artifact_id")
            if not artifact_id or artifact_id != paper.get("artifact_id"):
                raise ValueError("Read only the current paper artifact during review.")
        return tool(*args, **kwargs)
    return call


_forum = _server_core.FormalForum(_hooks, _pipeline)
_root = _forum._root
_artifacts_dir = _forum._artifacts_dir
_author = _forum._author
_thread_id = _forum._thread_id
_ensure_thread = _forum._ensure_thread
_mirror = _forum._mirror
_git = _forum._git
_finalization_lock = _forum._finalization_lock
_merge_lock = _forum._merge_lock
_try_merge_lock = _forum._try_merge_lock
_submit_formal_commit = _forum._submit_formal_commit
read_metrics = _forum.read_metrics
_task_focus = _forum._task_focus
_related_tasks = _forum._related_tasks
_relevant_findings = _forum._relevant_findings
_verified_dependency_outputs = _forum._verified_dependency_outputs
_spec = _forum._spec
_detail = _forum._detail
_requirement_spec = _forum._requirement_spec
verification_blockers = _forum.verification_blockers
global_completion_requirements = _forum.global_completion_requirements
task_readiness = _forum.task_readiness
_read_finding_file = _forum._read_finding_file
_snapshot_finding_files = _forum._snapshot_finding_files
_current_formal_candidate = _forum._current_formal_candidate
has_pending_formal_candidate = _forum.has_pending_formal_candidate
unresolved_formal_tasks = _forum.unresolved_formal_tasks
_sync_blocked = _forum._sync_blocked
_accepted_formal_main = _forum._accepted_formal_main
ready_statement_prerequisites = _forum.ready_statement_prerequisites
_declared_prerequisite = _forum._declared_prerequisite
_worktree_assignment_path = _forum._worktree_assignment_path
_restore_private_files = _forum._restore_private_files
_restore_task_checkpoint_if_current = _forum._restore_task_checkpoint_if_current
_reset_formal_assignment = _forum._reset_formal_assignment
_finish_repair_handoff = _forum._finish_repair_handoff
prepare_formal_worktree = _forum.prepare_formal_worktree
run = _forum.run
main = _forum.main
forum_post = _after_review(_forum.forum_post)
forum_read = _after_review(_forum.forum_read)
artifact_info = _after_review(_forum.artifact_info)
artifact_read = _after_review(_forum.artifact_read)
read_finding = _forum.read_finding
register_strategy = _forum.register_strategy
claim_strategy = _forum.claim_strategy
reserve_files = _forum.reserve_files
assist_strategy = _forum.assist_strategy
unclaim_strategy = _forum.unclaim_strategy
yield_task = _forum.yield_task
mark_strategy_incorrect = _forum.mark_strategy_incorrect
publish_finding = _forum.publish_finding
report_obstacle = _forum.report_obstacle
ask_question = _after_review(_forum.ask_question)
answer_question = _after_review(_forum.answer_question)
emit_formalization_candidate = _forum.emit_formalization_candidate
finalize_formalization = _forum.finalize_formalization
sync_from_main = _forum.sync_from_main
report_source_issue = _forum.report_source_issue
request_rechunk = _forum.request_rechunk
validate_chunks = _forum.validate_chunks


def configure(forum_dir: Path, project_root: Path, profile: str = "solving") -> None:
    _forum.set_paths(forum_dir, project_root, profile)
    _forum.set_discussion()


def solve_status() -> dict:
    """Return the Solve state. Limit a pending paper review to its inputs."""
    state = solve_state.load_state(FORUM_DIR)
    paper = _pending_paper(state)
    if paper is None:
        return state
    current = state["solution"]["current_candidate"]
    return {
        **{key: state[key] for key in ("run_id", "phase", "problem_sha256")},
        "solution": {key: state["solution"][key] for key in ("current_candidate", "revision", "status")},
        "solution_candidates": {current: _paper_inputs(paper)},
    }


def solve_metrics() -> dict:
    """Return compact run-scoped timing, worker, token, and cost telemetry."""
    if PROFILE == "solution_review" and _pending_paper(solve_state.load_state(FORUM_DIR)) is not None:
        return {"status": "withheld"}
    if PROFILE in {"solving", "solution_review", "retrospective"}:
        return _informal_metrics()
    return read_metrics(FORUM_DIR, _root())


def _finding_view(state: dict, finding: dict) -> dict:
    """Annotate capture-context drift without modifying the durable evidence."""
    view = dict(finding)
    context = finding.get("code_context")
    if not isinstance(context, dict) or not context:
        return view  # Legacy findings have no observed code context to compare.
    source = solve_state.formal_source(state)
    task_id = context.get("task_id")
    task = state.get("formal_tasks", {}).get(task_id)
    current = {
        "run_id": state.get("run_id"), "source_candidate": source.get("candidate_id"),
        "source_sha256": source.get("sha256"), "task_id": finding.get("target") or "",
        "task_revision": task.get("revision") if task else None,
    }
    if ((task_id and not task)
            or any(value != current[key] for key, value in context.items() if key in current)):
        view["context_status"] = "potentially stale"
    return view


def solve_requirements(offset: int = 0, limit: int = 20) -> str:
    """Read the complete global coverage ledger in stable-ID-sorted pages.

    Continue with next_offset until null. Task-filtered views never establish
    full source coverage. Large pages are stored as exact readable artifacts.
    """
    return _server_core.requirements(_hooks, solve_state, offset, limit)


def solve_task(task_id: str) -> str:
    """Read one task's exact requirements, source citations and current evidence."""
    return _server_core.task_detail(
        _hooks, solve_state, solve_representation, solve_files, task_id,
    )


def _formal_brief(author: str, task_id: str = "") -> str:
    """Return bounded task-focused state; global review uses the paged ledger."""
    return _server_core.brief(
        _hooks, solve_files, solve_representation, solve_state, 'solve', author, task_id,
    )


MAX_FINDING_FILES = 8
MAX_FINDING_FILE_BYTES = 256 * 1024
MAX_FINDING_TOTAL_BYTES = 1024 * 1024


def _worktree_source(state: dict) -> dict:
    source = solve_state.formal_source(state)
    return {"source_candidate": source.get("candidate_id"), "source_sha256": source.get("sha256")}


def _checkpoint_manifest_path(author: str, task_id: str, run_id: str, source: dict) -> Path:
    key = solve_state.digest([run_id, solve_state.author_key(author), task_id,
                              source.get("source_candidate"), source.get("source_sha256")])
    return FORUM_DIR / "worktree-checkpoints" / f"{key}.json"


def _record_worktree_assignment(author: str, task_id: str, revision: int | None,
                               state: dict, *, pending: bool = False,
                               repair_handoff: dict | None = None) -> dict:
    assignment = {"task_id": task_id, "task_revision": revision, "pending": pending,
                  **_worktree_source(state)}
    if repair_handoff:
        assignment["repair_handoff"] = repair_handoff
    path = _worktree_assignment_path(author, state)
    path.parent.mkdir(parents=True, exist_ok=True)
    artifacts._atomic_write(path, (json.dumps(assignment) + "\n").encode())
    if not pending:
        state.setdefault("worker_tasks", {})[solve_state.author_key(author)] = task_id
    return assignment


def _saved_task_checkpoint(author: str, task_id: str, state: dict) -> dict | None:
    identity = solve_state.author_key(author)
    checkpoint = state.get("worktree_checkpoints", {}).get(identity, {}).get(task_id)
    source = _worktree_source(state)
    path = _checkpoint_manifest_path(author, task_id, state.get("run_id", ""), source)
    if path.is_file():
        checkpoint = json.loads(path.read_text())
    if not checkpoint:
        return None
    if any(checkpoint.get(key) != value for key, value in source.items()):
        # An old paper's same-named task is not the current specification.
        # Legacy source-less checkpoints remain archived, never auto-restored.
        return None
    if (solve_state.author_key(checkpoint["author"]) != identity
            or checkpoint["task_id"] != task_id or checkpoint.get("run_id") != state.get("run_id", "")):
        raise ValueError("Checkpoint assignment identity changed; work preserved")
    manifest = json.loads(artifacts.artifact_bytes(_artifacts_dir(), checkpoint["manifest_artifact"]))
    if manifest != {key: value for key, value in checkpoint.items() if key != "manifest_artifact"}:
        raise ValueError("Checkpoint manifest changed; refusing restore")
    return checkpoint


def _checkpoint_task_worktree(tree: Path, author: str, task_id: str, task_revision: int | None,
                             *, source: dict | None = None) -> dict:
    """Checkpoint a stopped, locked tree before reassignment; never accept it.

    The immutable ref/artifacts and small recovery manifest precede any reset.
    Ignored private files are not added to Git or mixed into future candidates.
    """
    return _server_core._save_checkpoint(
        _hooks, solve_state, PIPELINE, tree, author, task_id, task_revision, source,
    )


def _reset_for_new_paper(
    tree: Path, author: str, assignment: dict, state: dict, identity: str, next_task: str, target_task: dict,
) -> dict:
    """Save work for the previous paper before the worker changes tasks."""
    # Paper revision invalidates the task graph, not the agent's private
    # work. Save it before either the pending-reset or same-task path;
    # task names and revision numbers can be reused by the new graph.
    main_sha = _accepted_formal_main(state)
    if not main_sha:
        return _sync_blocked("main_changed", "Main differs from the accepted formalization revision.")
    checkpoint = _checkpoint_task_worktree(
        tree, author, assignment["task_id"], assignment.get("task_revision"), source=assignment,
    )
    for history in reversed(state.get("formalization_history", [])):
        if history.get("solution_candidate") == assignment.get("source_candidate"):
            history.setdefault("worktree_checkpoints", {}).setdefault(identity, {})[
                assignment["task_id"]] = checkpoint
            break
    result = _reset_formal_assignment(
        tree, author, next_task, target_task.get("revision"), state, main_sha,
    )
    # The immutable Git ref and artifact also survive a reset failure
    # or interrupted Forum transaction; the durable pointer is source-bound.
    result["parked_checkpoint"] = checkpoint
    return result


def refine_chunks(author: str, expected_revision: int,
                  changes: solve_state.ChunkRefinement) -> dict:
    """Revise informal nodes with an atomic state-revision check and explicit split/merge lineage.

    Upserts are complete informal node rows. Replacements name old_ids, new_ids,
    and a reason. Source obligations and machine-owned status cannot be edited.
    """
    return _server_core.source_refine_chunks(_hooks, solve_state, author, expected_revision, changes)


def submit_source_repair(
    author: str, issue_id: str, explanation: str, evidence: str, replacement: str = "",
) -> dict:
    """Propose an evidence-backed local repair; this is not an approval or source rewrite.

    Accepted paper bytes remain immutable. A proposal cannot amend them: use
    propose_source_fix for a corrected full draft and independent solution review,
    or reopen_solving for substantial new mathematics.
    """
    author = _author(author)
    state = solve_state.load_state(FORUM_DIR)
    if issue_id not in state.get("source_issues", {}):
        raise ValueError(f"unknown source issue '{issue_id}'")
    explanation = solve_state._text(explanation, "explanation", 16000)
    evidence = solve_state._text(evidence, "evidence", 16000)
    replacement = solve_state._text(replacement, "replacement", 16000, required=False)
    payload = {"author": author, "issue_id": issue_id, "explanation": explanation,
               "evidence": evidence, "replacement": replacement,
               "source_candidate": (solve_state.formal_source(state)).get("candidate_id"),
               "source_sha256": (solve_state.formal_source(state)).get("sha256")}
    record = artifacts.store_text(
        _artifacts_dir(), json.dumps(payload, sort_keys=True),
        kind="solve_source_repair", producer=author, source=issue_id,
    )
    repair = solve_state.submit_source_repair(
        FORUM_DIR, author, issue_id, explanation, evidence, replacement,
        artifact_id=record["artifact_id"],
    )
    _mirror(author, f"SOURCE REPAIR PROPOSAL {repair['repair_id']}", explanation)
    return repair


def submit_representation_review(author: str, task_id: str, review: RepresentationReview) -> dict:
    """Submit evidence for the exact input assigned to this fresh representation reviewer."""
    return _server_core.submit_representation_review(_hooks, solve_representation, author, task_id, review)


def submit_source_diagnosis(author: str, issue_id: str, review: SourceDiagnosis) -> dict:
    """Diagnose paper versus encoding defects; changed paper bytes still need solution review."""
    return _server_core.submit_source_diagnosis(_hooks, solve_representation, author, issue_id, review)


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

    Read solve_status() for the current snapshot_id and immutable requirements.
    Free-text evidence is optional context, never a substitute for structured review.
    Approval remains pending until the controller verifies that source bytes are unchanged.
    Optional representation_repairs route focused v3 lean_reopen work; they never approve outputs.
    """
    return _server_core.submit_formalization_verdict(
        _hooks, solve_state, author, verdict, summary, review, reopen_tasks, evidence,
        representation_repairs,
    )


def _source_path(author: str, path: str, *, default: str) -> Path:
    raw = Path(path) if path else Path(default)
    if raw.is_absolute():
        candidate = raw.resolve()
    else:
        # Formalizers run in isolated worktrees. Prefer their local relative
        # path when it exists; informal solvers write shared .unity drafts in
        # the main checkout, which remains the fallback.
        tree_candidate = (worktree.agent_worktree(_root(), author) / raw).resolve()
        root_candidate = (_root() / raw).resolve()
        candidate = tree_candidate if tree_candidate.is_file() else root_candidate
    allowed = [_root().resolve()]
    tree = worktree.agent_worktree(_root(), author)
    if tree.exists():
        allowed.append(tree.resolve())
    if not any(candidate == base or base in candidate.parents for base in allowed):
        raise ValueError("source path must be inside the project or the author's worktree")
    if not candidate.is_file():
        raise ValueError(f"source file does not exist: {candidate}")
    return candidate


def _informal_metrics() -> dict:
    """Return compact solve-only timing, worker, token, and cost telemetry."""
    state = solve_state.load_state(FORUM_DIR)
    events = state.get("events", [])
    first_by_kind: dict[str, float] = {}
    counts: dict[str, int] = {}
    for event in events:
        kind = str(event.get("kind") or "")
        counts[kind] = counts.get(kind, 0) + 1
        if kind and kind not in first_by_kind:
            first_by_kind[kind] = float(event.get("timestamp") or 0)
    runs = []
    run_log = _root() / ".unity" / "logs" / "run.jsonl"
    if run_log.exists():
        for line in run_log.read_text(errors="replace").splitlines()[-5000:]:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            context = row.get("context") or {}
            if context.get("command") == "solve" and context.get("run_id") == state.get("run_id"):
                runs.append(row)
    by_phase: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    by_task: dict[str, dict] = {}
    for row in runs:
        context = row.get("context") or {}
        phase = context.get("phase") or "unknown"
        model = row.get("model") or "unknown"
        usage = row.get("usage") or {}
        task_key = context.get("task_id") or f"role:{context.get('role') or phase}"
        for key, bucket_key in ((phase, by_phase), (model, by_model), (task_key, by_task)):
            bucket = bucket_key.setdefault(key, {
                "turns": 0, "seconds": 0.0, "cost_usd": 0.0,
                "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
            })
            bucket["turns"] += 1
            bucket["seconds"] += float(row.get("seconds") or 0)
            bucket["cost_usd"] += float(row.get("cost_usd") or 0)
            for token_key in ("input_tokens", "output_tokens", "total_tokens"):
                bucket[token_key] += int(usage.get(token_key) or 0)
    started = first_by_kind.get("solve_initialized", 0)
    submitted = first_by_kind.get("solution_candidate_submitted", 0)
    accepted = first_by_kind.get("solution_candidate_accepted", 0)
    completed = max((
        float(event.get("timestamp") or 0) for event in events
        if event.get("kind") == "critic_review_completed"
    ), default=0)
    return {
        "run_id": state.get("run_id"),
        "phase": state.get("phase"),
        "event_counts": counts,
        "worker_turns": len(runs),
        "worker_seconds": round(sum(float(row.get("seconds") or 0) for row in runs), 1),
        "cost_usd": round(sum(float(row.get("cost_usd") or 0) for row in runs), 6),
        "time_to_first_candidate_seconds": round(submitted - started, 3) if submitted and started else None,
        "candidate_review_seconds": round(accepted - submitted, 3) if accepted and submitted else None,
        "post_candidate_seconds": round(completed - submitted, 3) if completed and submitted else None,
        "by_phase": by_phase,
        "by_model": by_model,
        "by_task": by_task,
    }


def _informal_brief(author: str) -> str:
    """Return a bounded, prioritized digest of the live solve state."""
    author = _author(author)
    state = solve_status()
    solution = state["solution"]
    if (paper := _pending_paper(state)) is not None:
        return (f"Problem SHA-256: {state['problem_sha256']}\n"
                f"Review paper {solution['current_candidate']} at artifact {paper['artifact_id']} "
                f"SHA-256 {paper['sha256']}. Read the original problem and this exact paper.")
    formal = state["formalization"]
    lines = [
        f"SOLVE RUN {state.get('run_id') or 'uninitialized'}",
        f"Phase: {state.get('phase', 'solving')}",
        f"Problem SHA-256: {state.get('problem_sha256') or 'unavailable'}",
        f"Solution gate: {solution.get('status')} (revision {solution.get('revision')})",
        f"Formalization gate: {formal.get('status')} (revision {formal.get('revision')})",
    ]
    snapshot = formal.get("review_snapshot")
    if snapshot:
        lines.extend([
            f"Review snapshot: {snapshot.get('snapshot_id')} (deterministic checks: "
            f"{'passed' if snapshot.get('passed') else 'failed'})",
            f"Reviewed main: {snapshot.get('main_sha')}; source SHA-256: {snapshot.get('source_sha256')}",
        ])
        if snapshot.get("artifact_id"):
            lines.append(f"Machine review artifact: {snapshot['artifact_id']} (artifact_read)")
    if formal.get("requirements"):
        lines.extend(["", f"REQUIRED SEMANTIC CHECKS ({len(formal['requirements'])})",
                      "Full immutable ledger and structured verdict evidence: solve_status() "
                      "(formalization and critic_verdicts), also .unity/forum/solve-state.json."])
        if (formal.get("contract") or {}).get("artifact_id"):
            lines.append(
                f"Frozen pre-proof specification artifact: {formal['contract']['artifact_id']} (artifact_read). "
                "Its scaffold proof-axiom lists are historical, not current verification."
            )
        for requirement in formal["requirements"]:
            lines.append(f"- {requirement['id']} → tasks {', '.join(requirement['tasks'])}: "
                         f"{requirement['statement'][:240]}")
        lines.append("Approve only after checking every requirement against actual Lean statements and definitions.")
    safe_author = re.sub(r"[^a-zA-Z0-9_-]", "_", author)
    draft = _root() / ".unity" / "source" / "drafts" / safe_author / "PROOF.tex"
    if draft.is_file() and draft.stat().st_size:
        payload = draft.read_bytes()
        lines.extend([
            "",
            "YOUR EXISTING DRAFT",
            f"- {draft.relative_to(_root())}",
            f"- {len(payload)} bytes; SHA-256 {hashlib.sha256(payload).hexdigest()}",
            "- Read these exact bytes before starting new research. If they already form a "
            "complete rigorous solution, emit the candidate immediately.",
        ])
    accepted_id = solution.get("accepted_candidate")
    current_id = solution.get("current_candidate")
    previous_id = solution.get("previous_candidate")
    if current_id:
        candidate = state["solution_candidates"].get(current_id, {})
        lines.extend([
            "",
            "CURRENT SOLUTION CANDIDATE",
            f"- {current_id}: {candidate.get('status')} by {candidate.get('author')}",
            f"- artifact {candidate.get('artifact_id')} SHA-256 {candidate.get('sha256')}",
        ])
        if candidate.get("components"):
            lines.append(
                "- incorporated component revisions: "
                + ", ".join(item["result_id"] for item in candidate["components"])
            )
        for review in candidate.get("reviews", []):
            lines.append(
                f"- review by {review.get('author')}: {review.get('verdict')} — "
                f"{review.get('review', '')[:500]}"
            )
    if accepted_id and accepted_id != current_id:
        candidate = state["solution_candidates"].get(accepted_id, {})
        lines.append(
            f"Accepted solution: {accepted_id}, artifact {candidate.get('artifact_id')}, "
            f"SHA-256 {candidate.get('sha256')}"
        )
    if previous_id and not accepted_id:
        candidate = state["solution_candidates"].get(previous_id, {})
        lines.append(
            f"Previous accepted solution now under revision: {previous_id}, artifact "
            f"{candidate.get('artifact_id')}, SHA-256 {candidate.get('sha256')}"
        )
        if candidate.get("components"):
            lines.append(
                "Reusable prior component revisions: "
                + ", ".join(item["result_id"] for item in candidate["components"])
            )
    if solution.get("reopen_reason"):
        lines.append(f"Solution blocker/reopen reason: {solution['reopen_reason']}")
    checks = [item for item in state.get("claim_checks", [])
              if item["solution_revision"] == solution["revision"] and item["problem_sha256"] == state["problem_sha256"]
              and state["strategies"].get(item["strategy_id"], {}).get("status") != "cancelled"
              and state["informal_tasks"].get(item["task_id"], {}).get("status") not in {"superseded", "cancelled"}]
    if checks:
        lines.append("EARLY LEAN CHECKS (reported by workers). Check the assumptions before you use a result.")
        for item in checks[-8:]:
            lines.append(f"- {item['outcome']} {item['task_id'] or 'global'} {item['strategy_id']} "
                         f"({item['artifact_id']}): {item['claim'][:200]}")
    chunking_attempts = [
        item for item in state.get("chunking_attempts", [])
        if item.get("candidate_id") == accepted_id
    ]
    if chunking_attempts:
        lines.extend(["", "CHUNKING ATTEMPTS"])
        for item in chunking_attempts[-10:]:
            detail = f" — {item.get('reason', '')[:700]}" if item.get("reason") else ""
            lines.append(
                f"- {item.get('author')} attempt {item.get('attempt')} "
                f"[{item.get('status')}]{detail}"
            )
    verdicts = state.get("critic_verdicts", [])
    if verdicts:
        verdict = verdicts[-1]
        lines.extend([
            "",
            "LATEST FORMALIZATION VERDICT",
            f"- {verdict.get('verdict')} by {verdict.get('author')}: "
            f"{verdict.get('summary', '')[:1000]}",
        ])
        if verdict.get("reopen_tasks"):
            lines.append("- reopened tasks: " + ", ".join(verdict["reopen_tasks"]))
        if verdict.get("evidence"):
            lines.append(f"- evidence: {verdict['evidence'][:500]}")
        if verdict.get("review"):
            lines.append(f"- semantic review snapshot: {verdict['review']['snapshot_id']}")
            for entry in verdict["review"]["requirements"]:
                lines.append(f"- {entry['requirement_id']}: {entry['status']} "
                             f"({', '.join(entry['declarations']) or 'no declaration checked'})")
            lines.append("- Full structured evidence and rationale: solve_status().critic_verdicts")

    owned_strategy = next((
        item for item in state["strategies"].values()
        if str(item.get("owner") or "").casefold() == author.casefold()
        and item.get("status") == "claimed"
    ), None)
    assigned_task = (owned_strategy or {}).get("target")
    all_informal_tasks = [
        item for item in state.get("informal_tasks", {}).values()
        if item.get("solution_revision") == solution.get("revision")
        and item.get("status") not in {"superseded", "cancelled"}
    ]
    if all_informal_tasks:
        resolved_count = sum(item.get("status") == "resolved" for item in all_informal_tasks)
        lines.append(
            f"Informal work: {resolved_count}/{len(all_informal_tasks)} tasks resolved; "
            f"{len(state.get('informal_results', {}))} component revisions recorded"
        )
    visible_task_ids: set[str] | None = None
    if assigned_task and assigned_task in state.get("informal_tasks", {}):
        item = state["informal_tasks"][assigned_task]
        visible_task_ids = {assigned_task, *item.get("dependencies", [])}
        visible_task_ids.update(
            task["task_id"] for task in all_informal_tasks
            if assigned_task in task.get("dependencies", [])
        )
        lines.extend([
            "", "YOUR INFORMAL TASK",
            f"- {item['task_id']} [{item['status']}; {item.get('kind')}]: {item['title']}",
            f"- {item['description'][:1000]}",
        ])
        if item.get("dependencies"):
            lines.append("- dependencies: " + ", ".join(item["dependencies"]))
    informal_tasks = (
        [item for item in all_informal_tasks if item["task_id"] in visible_task_ids]
        if visible_task_ids is not None else all_informal_tasks
    )
    if informal_tasks:
        lines.extend(["", "INFORMAL TASKS"])
        for item in informal_tasks[-20:]:
            deps = item.get("dependencies", [])
            lines.append(
                f"- {item['task_id']} [{item['status']}; {item.get('kind')}]: "
                f"{item['title']} — {item['description'][:400]}"
                + (f"; deps={','.join(deps)}" if deps else "")
            )
        omitted = len(all_informal_tasks) - len(informal_tasks)
        if omitted:
            lines.append(f"- ... {omitted} unrelated tasks omitted; use solve_status for full state")

    results = [
        item for item in state.get("informal_results", {}).values()
        if item.get("solution_revision") == solution.get("revision")
        and item.get("status") != "superseded"
    ]
    if visible_task_ids is not None:
        results = [item for item in results if item.get("task_id") in visible_task_ids]
    if results:
        lines.extend(["", "INFORMAL COMPONENT RESULTS"])
        for item in results[-16:]:
            lines.append(
                f"- {item['result_id']} [{item['status']}; {item.get('kind')}] "
                f"task={item['task_id']} by {item['author']}: {item['summary'][:600]}"
            )
            lines.append(f"  artifact {item['artifact_id']} SHA-256 {item['sha256']}")

    issues = [item for item in state.get("review_issues", {}).values()
              if item.get("status") == "open"]
    if issues:
        lines.extend(["", "ACTIONABLE PAPER REVIEW ISSUES"])
        for item in issues[-12:]:
            lines.append(
                f"- {item['issue_id']} ({item['kind']}): {item['description'][:700]} "
                f"→ repair task {item.get('repair_task')}"
            )

    tasks = list(state.get("formal_tasks", {}).values())
    if tasks:
        lines.extend(["", "FORMALIZATION TASKS"])
        for task in tasks[:40]:
            lines.append(
                f"- {task['task_id']} [{task['status']}]: {task.get('lean_decl')}"
                + (f"; deps={','.join(task.get('dependencies', []))}" if task.get("dependencies") else "")
            )

    formal_candidates = list(state.get("formal_candidates", {}).values())
    if formal_candidates:
        lines.extend(["", "RECENT FORMALIZATION CANDIDATES"])
        for item in formal_candidates[-12:]:
            lines.append(
                f"- {item['candidate_id']} [{item['status']}] task={item['task_id']} "
                f"by {item['author']} at {item['commit_sha'][:12]}"
            )
            if item.get("error"):
                lines.append(f"  failure: {item['error'][:800]}")
            build_artifact = (item.get("build") or {}).get("artifact_id")
            verification_artifact = (item.get("verification") or {}).get("artifact_id")
            if build_artifact or verification_artifact:
                lines.append(
                    "  artifacts: "
                    + ", ".join(filter(None, [build_artifact, verification_artifact]))
                )

    owned = [item for item in state["strategies"].values()
             if str(item.get("owner") or "").casefold() == author.casefold()
             and item.get("status") == "claimed"]
    if owned:
        lines.extend(["", "YOUR CLAIMED STRATEGIES"])
        for item in owned[:8]:
            lines.append(f"- {item['strategy_id']} target={item.get('target') or 'global'}: {item['description']}")

    active = [item for item in state["strategies"].values()
              if item.get("status") in {"registered", "claimed", "paused"}
              and item.get("phase") == state.get("phase")]
    if visible_task_ids is not None:
        active = [item for item in active if not item.get("target") or item.get("target") in visible_task_ids]
    if active:
        lines.extend(["", "ACTIVE STRATEGIES"])
        for item in active[-16:]:
            owner = item.get("owner") or "unclaimed"
            lines.append(
                f"- {item['strategy_id']} [{item['status']}; {owner}] "
                f"target={item.get('target') or 'global'}: {item['description'][:500]}"
            )

    findings = [item for item in state["findings"].values() if item.get("status") == "active"]
    if visible_task_ids is not None:
        findings = [item for item in findings if not item.get("target") or item.get("target") in visible_task_ids]
    if findings:
        lines.extend(["", "RECENT FINDINGS"])
        for item in findings[-16:]:
            lines.append(
                f"- {item['finding_id']} ({item['confidence']}%, {item['kind']}) "
                f"{item['title']}: {item['content'][:600]}"
            )

    obstacles = [item for item in state["obstacles"].values() if item.get("status") == "open"]
    if visible_task_ids is not None:
        obstacles = [item for item in obstacles if not item.get("target") or item.get("target") in visible_task_ids]
    if obstacles:
        lines.extend(["", "OPEN OBSTACLES"])
        for item in obstacles[-10:]:
            lines.append(f"- {item['obstacle_id']} by {item['author']}: {item['goal_state'][:600]}")

    questions = [item for item in state["questions"].values()
                 if item.get("status") == "open"
                 and (not item.get("to") or item.get("to", "").casefold() == author.casefold())]
    if questions:
        lines.extend(["", "OPEN QUESTIONS"])
        for item in questions[-10:]:
            lines.append(f"- {item['question_id']} from {item['author']}: {item['body'][:500]}")

    text = "\n".join(lines)
    limit = 12_000
    try:
        limit = max(2_000, min(32_000, int(os.getenv("UNITY_SOLVE_BRIEF_CHARS", "12000"))))
    except ValueError:
        pass
    return text if len(text) <= limit else text[:limit].rstrip() + "\n...[brief truncated]"


def create_subgoal(
    author: str,
    title: str,
    description: str,
    parent_id: str = "",
    dependencies: list[str] | None = None,
) -> dict:
    """Create a mathematical subgoal discovered during informal solving."""
    author = _author(author)
    result = solve_state.create_subgoal(
        FORUM_DIR, author, title, description,
        parent_id=parent_id, dependencies=dependencies,
    )
    _mirror(author, f"SUBGOAL {result['task_id']}: {title}", description, result["task_id"])
    return result


def create_informal_task(
    author: str,
    kind: str,
    title: str,
    description: str,
    dependencies: list[str] | None = None,
    parent_task: str = "",
) -> dict:
    """Create a dependency-aware mathematical, writing, synthesis, or repair task."""
    author = _author(author)
    result = solve_state.create_informal_task(
        FORUM_DIR, author, kind, title, description,
        parent_id=parent_task, dependencies=dependencies,
    )
    if result["status"] == "created":
        task = result["task"]
        _mirror(author, f"INFORMAL TASK {task['task_id']}: {title}", description, task["task_id"])
    return result


@_after_review
def _informal_publish_finding(
    author: str,
    kind: str,
    title: str,
    content: str,
    confidence: int,
    target: str = "",
    strategy_id: str = "",
    evidence: str = "",
    supersedes: str = "",
) -> dict:
    """Publish or correct concise live knowledge with agent-chosen kind/confidence."""
    author = _author(author)
    if len(evidence) > 4000:
        record = artifacts.store_text(
            _artifacts_dir(), evidence, kind="solve_finding_evidence",
            producer=author, source=title,
        )
        evidence = f"artifact {record['artifact_id']} SHA-256 {record['sha256']}"
    result = solve_state.publish_finding(
        FORUM_DIR, author, kind, title, content, confidence,
        target=target, strategy_id=strategy_id, evidence=evidence, supersedes=supersedes,
    )
    _mirror(author, f"FINDING {result['finding_id']}: {title}", content, target)
    return result


def record_claim_check(
    author: str, strategy_id: str, claim: str, assumptions: str, tool: str, lean: str,
    outcome: Literal["supported", "counterexample", "inconclusive"], evidence: str, limits: str,
) -> dict:
    """Save a worker's early Lean check. This report cannot approve or close a task."""
    author = _author(author)
    if outcome not in {"supported", "counterexample", "inconclusive"}:
        raise ValueError("Use supported, counterexample or inconclusive.")
    if not all(text.strip() for text in (claim, assumptions, tool, lean, evidence, limits)):
        raise ValueError("Supply the claim, assumptions, tool, Lean code, evidence and limits.")
    with solve_state.transaction(FORUM_DIR) as state:
        strategy = state["strategies"].get(strategy_id, {})
        if (state["phase"] != "solving" or strategy.get("phase") != "solving"
                or strategy.get("status") != "claimed" or not solve_state.strategy_is_current(state, strategy)
                or not solve_state.participates(strategy, author)):
            raise ValueError("Use a current solving strategy that you own or assist.")
        revision, target = state["solution"]["revision"], strategy["target"]
        task = state["informal_tasks"].get(target, {})
        if target and (task.get("solution_revision") != revision or task.get("status") in {"superseded", "cancelled"}):
            raise ValueError("The informal task must be current.")
        solve_files.require_problem_matches(Paths.from_unity_dir(_root() / ".unity"), state)
        context = dict(author=author, run_id=state["run_id"], problem_sha256=state["problem_sha256"],
                       solution_revision=revision, task_id=target, strategy_id=strategy_id,
                       claim=claim, tool=tool, outcome=outcome)
        report = dict(context, assumptions=assumptions, lean=lean, evidence=evidence, limits=limits)
        artifact = artifacts.store_text(_artifacts_dir(), json.dumps(report, ensure_ascii=False, sort_keys=True),
                                        kind="solve_claim_check", producer=author, source=strategy_id)
        item = dict(context, artifact_id=artifact["artifact_id"], sha256=artifact["sha256"])
        state.setdefault("claim_checks", []).append(item)
    return item


def emit_informal_result(
    author: str,
    task_id: str,
    strategy_id: str,
    path: str,
    summary: str,
    kind: str = "",
    supersedes: str = "",
) -> dict:
    """Snapshot a reusable argument or paper component produced for an informal task."""
    author = _author(author)
    source = _source_path(author, path, default="")
    content = source.read_text(errors="replace")
    record = artifacts.store_text(
        _artifacts_dir(), content, kind="solve_informal_component",
        producer=author, source=str(source),
        metadata={"task_id": task_id, "strategy_id": strategy_id},
    )
    result = solve_state.submit_informal_result(
        FORUM_DIR, author, task_id, strategy_id,
        record["artifact_id"], record["sha256"], str(source), summary,
        kind=kind, supersedes=supersedes,
    )
    if result["status"] == "submitted":
        item = result["result"]
        _mirror(author, f"INFORMAL RESULT {item['result_id']}", summary, task_id)
    return result


def review_informal_result(
    result_id: str,
    author: str,
    verdict: str,
    review: str,
) -> dict:
    """Support or object to one exact immutable informal component."""
    author = _author(author)
    result = solve_state.review_informal_result(
        FORUM_DIR, result_id, author, verdict, review,
    )
    _mirror(author, f"INFORMAL RESULT REVIEW {result_id}: {verdict}", review,
            result["result"]["task_id"])
    return result


def emit_solution_candidate(
    author: str,
    path: str = "",
    strategy_id: str = "",
    notes: str = "",
    supersedes: str = "",
    component_ids: list[str] | None = None,
) -> dict:
    """Snapshot and submit an exact natural-language solution for independent review."""
    author = _author(author)
    source = _source_path(
        author, path,
        default=f".unity/source/drafts/{re.sub(r'[^a-zA-Z0-9_-]', '_', author)}/PROOF.tex",
    )
    content = source.read_text(errors="replace")
    record = artifacts.store_text(
        _artifacts_dir(), content, kind="solve_solution_candidate",
        producer=author, source=str(source),
    )
    result = solve_state.submit_solution_candidate(
        FORUM_DIR, author, record["artifact_id"], record["sha256"], str(source),
        strategy_id=strategy_id, notes=notes, supersedes=supersedes,
        component_ids=component_ids,
    )
    if result["status"] == "submitted":
        candidate = result["candidate"]
        _mirror(author, f"SOLUTION CANDIDATE {candidate['candidate_id']}",
                f"artifact {candidate['artifact_id']} SHA-256 {candidate['sha256']}")
    return result


def review_solution_candidate(
    candidate_id: str,
    author: str,
    verdict: str,
    review: str,
    evidence: str = "",
    issues: list[dict] | None = None,
) -> dict:
    """Approve or object to the exact immutable solution candidate under review."""
    author = _author(author)
    result = solve_state.review_solution_candidate(
        FORUM_DIR, candidate_id, author, verdict, review,
        evidence=evidence, issues=issues,
    )
    paper = _paper_inputs(result["candidate"])
    return {"candidate": dict(paper, reviews=[result["review"]]), "review": result["review"]}


def propose_source_fix(
    author: str,
    path: str,
    reason: str,
    supersedes: str = "",
) -> dict:
    """Submit corrected paper bytes and return the pipeline to independent solution review."""
    author = _author(author)
    source = _source_path(author, path, default=".unity/source/PROOF.tex")
    content = source.read_text(errors="replace")
    record = artifacts.store_text(
        _artifacts_dir(), content, kind="solve_solution_candidate",
        producer=author, source=str(source), metadata={"reason": reason},
    )
    with _merge_lock():
        result = solve_state.submit_solution_candidate(
            FORUM_DIR, author, record["artifact_id"], record["sha256"], str(source),
            notes=reason, supersedes=supersedes, replace_accepted=True,
        )
    _mirror(author, "SOURCE FIX PROPOSED", reason)
    return result


def reopen_solving(author: str, reason: str) -> dict:
    """Return to informal solving because the accepted mathematics is substantively wrong."""
    author = _author(author)
    with _merge_lock():
        result = solve_state.reopen_solution(FORUM_DIR, author, reason)
    _mirror(author, "SOLVING REOPENED", reason)
    return result


def solve_brief(author: str, task_id: str = "") -> str:
    """Return the current phase's bounded solve memory without changing forums."""
    if PROFILE in {"solving", "solution_review", "retrospective"}:
        return _informal_brief(author)
    return _formal_brief(author, task_id=task_id)


FORMAL_COMMON, FORMAL_COORDINATION, SOURCE_FEEDBACK = _forum.groups(
    solve_status, solve_metrics, solve_brief, solve_task, solve_requirements,
)
INFORMAL_COMMON = (
    solve_status, solve_metrics, _informal_brief, forum_post, forum_read,
    artifact_info, artifact_read,
)
INFORMAL_COORDINATION = (
    register_strategy, claim_strategy, assist_strategy, unclaim_strategy,
    mark_strategy_incorrect, _informal_publish_finding, report_obstacle,
    ask_question, answer_question,
)
PROFILE_TOOLS = {
    "solving": INFORMAL_COMMON + INFORMAL_COORDINATION + (
        create_subgoal, create_informal_task, record_claim_check, emit_informal_result,
        review_informal_result, emit_solution_candidate,
    ),
    "solution_review": INFORMAL_COMMON + (
        _informal_publish_finding, ask_question, answer_question, review_solution_candidate,
    ),
    **_forum.profiles(
        FORMAL_COMMON, FORMAL_COORDINATION, SOURCE_FEEDBACK,
        extra=(propose_source_fix, reopen_solving), retrospective=INFORMAL_COMMON,
    ),
}

def build_server(profile: str) -> FastMCP:
    """Expose only the independent solve tools required by this phase."""
    if profile not in PROFILES:
        raise ValueError(f"Unknown solve MCP profile: {profile}")
    server = FastMCP(f"unity-solve-forum-{profile}", strict_input_validation=True)
    for tool in PROFILE_TOOLS[profile]:
        name = {"_informal_brief": "solve_brief", "_informal_publish_finding": "publish_finding"}.get(tool.__name__, tool.__name__)
        server.tool(name=name)(tool)
    return server


if __name__ == "__main__":
    main()
