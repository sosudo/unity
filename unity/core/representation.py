"""Check representation reviews and source repairs. Save the final report."""

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import subprocess
import time
import uuid
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .. import artifacts as review_artifacts
from . import integration
from .spawn import ProviderLimit


class Review(BaseModel):
    """Reject extra fields and values of the wrong type."""

    model_config = ConfigDict(extra="forbid", strict=True)


class RequirementReview(Review):
    """Record the evidence for one requirement."""

    requirement_id: str = Field(min_length=1)
    status: Literal["pass", "fail", "not_checked"]
    declarations: list[str]
    checked_anchor_ids: list[str]
    checked_prerequisite_ids: list[str] = Field(default_factory=list)
    rationale: str = Field(min_length=1)
    argument_rationale: str = Field(min_length=1)


class RequirementWithRepairs(RequirementReview):
    """Keep the repair steps optional for saved reviews."""

    # submit_critic_verdict checks the steps on new submissions.
    repair_steps: list[str] = Field(default_factory=list, description=(
        "For a new failed requirement review, provide 1-8 concrete repair steps, each nonblank "
        "and at most 1000 characters. Pass/not_checked reviews must leave this empty."
    ))


class RepairReview(Review):
    """Record the result of a source repair check."""

    repair_id: str = Field(min_length=1)
    status: Literal["pass", "fail", "not_checked"]
    rationale: str = Field(min_length=1)


class SemanticReview(Review):
    """Identify the snapshot and the scope of the review."""

    snapshot_id: str = Field(min_length=1)
    scope_rationale: str = Field(min_length=1)


class RepresentationRepairRequest(Review):
    """Identify the task and the reason for a repair."""

    task_id: str = Field(min_length=1)
    kind: Literal["output_manifest", "representation"]
    reason: str = Field(min_length=1, max_length=4000)


class RepresentationReview(Review):
    """Record the result of a check of the representation."""

    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verdict: Literal["aligned", "encoding_error", "source_issue", "uncertain"]
    checked_anchor_ids: list[str]
    rationale: str = Field(min_length=1, max_length=4000)
    evidence: str = Field(min_length=1, max_length=16000)


class SourceDiagnosis(Review):
    """Record the result of a check of the source."""

    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verdict: Literal["false_alarm", "encoding_error", "source_defect", "uncertain"]
    evidence: str = Field(min_length=1, max_length=16000)


def representation_review_input(hooks, state: 'dict', task_id: 'str') -> 'dict | None':
    """Build the review input for a task representation and its SHA-256."""
    formal = state.get("formalization", {})
    contract = formal.get("contract") or {}
    task = state.get("formal_tasks", {}).get(task_id, {})
    outputs = contract.get("bindings", {}).get(task_id, [])
    if (contract.get("representation_review_policy") != 1 or not outputs
            or task.get("representation", {}).get("status") != "adopted"):
        return None
    targets = {row["declaration"]: contract.get("targets", {}).get(row["declaration"], {}).get("fingerprint")
               for row in outputs}
    if not all(isinstance(value, str) and value for value in targets.values()):
        return None
    requirements = sorted(({key: value for key, value in row.items() if key != "tasks"}
                           for row in formal.get("requirements", []) if task_id in row.get("tasks", [])),
                          key=lambda row: row["id"])
    anchor_ids = {key for row in requirements for key in row.get("anchor_ids", [])}
    anchors = sorted((row for row in formal.get("spec", {}).get("anchors", []) if row["id"] in anchor_ids),
                     key=lambda row: row["id"])
    requirement_ids = {row["id"] for row in requirements}
    repair_ids = {key for row in formal.get("spec", {}).get("arguments", [])
                  if row["requirement_id"] in requirement_ids for key in row.get("repair_ids", [])}
    payload = {"task_id": task_id, "source_sha256": hooks._state().formal_source(state).get("sha256"),
               "requirements": requirements, "anchors": anchors,
               "informal_statement": task.get("informal_statement", ""),
               "outputs": sorted(outputs, key=lambda row: (row["declaration"], row["file"])),
               "targets": targets,
               "repairs": {key: state.get("source_repairs", {}).get(key, {}).get("sha256") for key in sorted(repair_ids)},
               "environment": contract.get("environment"), "policy_sha256": hooks._policy_hash()}
    return {**deepcopy(payload), "input_sha256": hooks._state().digest(payload)}


def current_representation_review(hooks, state: 'dict', task_id: 'str') -> 'dict | None':
    """Return a copy of the review record for the current task input."""
    payload = hooks.representation_review_input(state, task_id)
    if payload is None:
        return None
    record = state.get("representation_reviews", {}).get(payload["input_sha256"])
    return deepcopy(record) if record else None


def snapshot(hooks, state: 'dict') -> 'dict':
    """Return the review input hash and status for each task."""
    if (state.get("formalization", {}).get("contract") or {}).get("representation_review_policy") != 1:
        return {}
    result = {}
    for task_id in sorted(state.get("formal_tasks", {})):
        payload = hooks.representation_review_input(state, task_id)
        record = state.get("representation_reviews", {}).get((payload or {}).get("input_sha256"), {})
        result[task_id] = {"input_sha256": (payload or {}).get("input_sha256"),
                           "status": record.get("status", "missing")}
    return result


def queue_representation_review(hooks, state: 'dict', task_id: 'str') -> 'dict | None':
    """Create a pending review for the current task input when none exists."""
    payload = hooks.representation_review_input(state, task_id)
    if payload is None:
        return None
    records = state.setdefault("representation_reviews", {})
    key = payload["input_sha256"]
    feedback = state["formal_tasks"][task_id].get("faithfulness", {}).get("feedback_sha256")
    if key not in records:
        task = state["formal_tasks"][task_id]
        candidate = state.get("formal_candidates", {}).get(task.get("representation", {}).get("candidate_id"), {})
        records[key] = {"task_id": task_id, "input_sha256": key, "input": payload,
                        "status": "pending", "owner": None, "attempts": [],
                        "feedback_sha256": feedback, "critic_feedback_sha256": feedback,
                        "representation_author": candidate.get("author", ""),
                        "main_sha": candidate.get("main_sha") or state["formalization"].get("main_sha"),
                        "created_at": time.time()}
        hooks._state()._event(state, "representation_review_queued", task_id=task_id, input_sha256=key)
    elif (records[key]["status"] in {"uncertain", "exhausted"} and feedback
          and feedback != records[key].get("critic_feedback_sha256", records[key].get("feedback_sha256"))):
        records[key].update(status="pending", owner=None, feedback_sha256=feedback, critic_feedback_sha256=feedback)
        hooks._state()._event(state, "representation_review_reopened", task_id=task_id,
                       input_sha256=key, feedback_sha256=feedback)
    elif records[key]["status"] == "source_issue" and records[key].get("issue_id"):
        diagnosis = hooks.source_diagnosis_current(state, records[key]["issue_id"])
        if diagnosis and diagnosis["verdict"] == "false_alarm":
            epoch = "diagnosis:" + hooks._state().digest({name: diagnosis[name] for name in ("input_sha256", "verdict", "evidence")})
            if epoch != records[key].get("feedback_sha256"):
                records[key].update(status="pending", owner=None, feedback_sha256=epoch,
                                    source_diagnosis=diagnosis)
                hooks._state()._event(state, "representation_review_reopened", task_id=task_id,
                               input_sha256=key, source_diagnosis_sha256=epoch)
    if records[key]["status"] == "encoding_error":
        # Proof-only re-adoption retains rejection and its semantic retry budget.
        hooks._state()._reconcile_rejected_representation(state, task_id, records[key])
    return deepcopy(records[key])


def attempted_reviewers(hooks, record: 'dict') -> 'set[str]':
    """Return the authors who tried the review under its current feedback."""
    return {hooks._state().author_key(item["author"]) for item in record.get("attempts", [])
            if item["status"] != "interrupted"
            and item.get("feedback_sha256") == record.get("feedback_sha256")}


def claim_representation_review(hooks, forum_dir: 'Path', task_id: 'str', author: 'str', *,
                                separate_copy=False) -> 'dict':
    """Claim a pending representation review for an author."""
    module = hooks._state()
    with module.transaction(forum_dir) as state:
        if state.get("phase") != "formalizing" or module.pending_replan(state):
            return {"status": "unavailable", "review": None}
        record = hooks.queue_representation_review(state, task_id)
        if record is None or record["status"] != "pending":
            return {"status": "unavailable", "review": record}
        row = state["representation_reviews"][record["input_sha256"]]
        if module.author_key(author) in hooks.attempted_reviewers(row):
            return {"status": "exhausted", "review": deepcopy(row)}
        row.update(status="reviewing", owner=module._text(author, "author", 100))
        row["attempts"].append({"author": author, "status": "active", "started_at": time.time(),
                                "feedback_sha256": row.get("feedback_sha256")})
        if separate_copy:
            row["attempts"][-1]["review_copy"] = {
                "name": f"{hooks.PIPELINE}-view-review-{uuid.uuid4().hex}", "revision": row["main_sha"]}
        return {"status": "claimed", "review": deepcopy(row)}


def _check_review_copy(root, record):
    """Check the saved commit, index and working files before a review or a decision."""
    from .. import worktree
    from .runtime import _tracked_tree_matches

    copy = record["attempts"][-1]["review_copy"]
    tree = worktree.agent_worktree(root, copy["name"])
    revision = record["main_sha"]
    git = SimpleNamespace(_git=lambda cwd, *args: worktree._git(cwd, "--no-replace-objects", *args))
    try:
        worktree._owned_tree(copy["name"], tree, root)
        if (revision == copy["revision"] and worktree.main_commit(tree) == revision
                and not integration._git(tree, "status", "--porcelain", "--untracked-files=no")
                and not integration._git(tree, "ls-files", "--others", "-z", "--", ".", ":!.unity", ":!.lake")
                and _tracked_tree_matches(git, tree, revision)):
            return
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Cannot verify the representation review copy") from exc
    raise ValueError("The representation review copy differs from the accepted revision")


@contextmanager
def _review_copy(root, record):
    """Start at the saved revision. Keep a changed or uncertain worktree for inspection."""
    from .. import worktree

    root = root.resolve()
    name = record["attempts"][-1]["review_copy"]["name"]
    tree = worktree.agent_worktree(root, name)
    branch = worktree.agent_branch(name)
    revision = record["main_sha"]
    if tree.parent.is_symlink() or tree.is_symlink() or tree.exists():
        raise ValueError("Check the location of the representation review copy")
    worktree.ensure_git_excludes(root, (".worktrees", ".unity/"))
    integration._git(root, "worktree", "add", "-b", branch, str(tree), revision)
    try:
        worktree.link_runtime_state(tree, root)
        worktree.record_worktree(root, tree)
        if not (tree / ".lake").is_symlink():
            worktree.symlink_lake_cache(tree, root)
        _check_review_copy(root, record)
        yield tree
    finally:
        ref = "refs/heads/" + branch
        expected = [f"worktree {tree}", f"HEAD {revision}", f"branch {ref}"]
        try:
            if worktree._clean_worker(root, tree, expected):
                integration._git(root, "worktree", "remove", str(tree))
                integration._git(root, "update-ref", "--no-deref", "-d", ref, revision)
            else:
                logging.warning("Inspect the representation review copy at %s", tree)
        except (OSError, RuntimeError, ValueError) as exc:
            logging.warning("Check the representation review copy at %s. %s", tree, exc)


def _source_issue(hooks, state: 'dict', author: 'str', task_id: 'str', anchors: 'list[str]', description: 'str',
                  input_sha256: 'str') -> 'str':
    """Return the ID of a matching source issue or create a new open issue for the task."""
    module = hooks._state()
    source = module.formal_source(state)
    for row in state["source_issues"].values():
        if (row["description"] == description and set(row["anchor_ids"]) == set(anchors)
                and row.get("task_ids") == [task_id] and row.get("source_sha256") == source["sha256"]
                and row.get("representation_input_sha256") == input_sha256):
            return row["issue_id"]
    key = module._id("source-issue")
    state["source_issues"][key] = {
        "issue_id": key, "author": author, "anchor_ids": anchors, "task_ids": [task_id],
        "description": description, "source_candidate": source["candidate_id"],
        "source_sha256": source["sha256"], "status": "open", "owner": None,
        "representation_input_sha256": input_sha256,
        "attempts": [], "repair_ids": [], "created_at": time.time(),
    }
    module._event(state, "source_issue_reported", issue_id=key, author=author, task_ids=[task_id])
    return key


def submit_representation_review(hooks, forum_dir: 'Path', author: 'str', task_id: 'str', review: 'dict') -> 'dict':
    """Record the reviewer verdict for a claimed representation review."""
    module = hooks._state()
    evidence = hooks.RepresentationReview.model_validate(review).model_dump()
    with module.transaction(forum_dir) as state:
        if state.get("phase") != "formalizing":
            raise ValueError("representation review requires the active formalizing runtime")
        payload = hooks.representation_review_input(state, task_id)
        if payload is None or payload["input_sha256"] != evidence["input_sha256"]:
            raise ValueError("representation review is stale; inspect the current exact input")
        record = state.get("representation_reviews", {}).get(evidence["input_sha256"])
        if (record and record.get("status") in {"aligned", "encoding_error", "source_issue", "uncertain"}
                and record.get("review") == evidence
                and module.author_key(record.get("reviewer")) == module.author_key(author)):
            return deepcopy(record)
        if (not record or record["status"] != "reviewing"
                or module.author_key(record.get("owner")) != module.author_key(author)):
            raise ValueError("representation review is not owned by this worker")
        anchors = {row["id"] for row in payload["anchors"]}
        if set(evidence["checked_anchor_ids"]) != anchors or len(evidence["checked_anchor_ids"]) != len(anchors):
            raise ValueError("representation review must cover the exact source anchors")
        if "review_copy" in record["attempts"][-1]:
            _check_review_copy(integration._project(forum_dir), record)
        record.update(status=evidence["verdict"], owner=None, review=evidence, reviewer=author,
                      finished_at=time.time())
        record["attempts"][-1].update(status="submitted", finished_at=time.time())
        if evidence["verdict"] == "encoding_error":
            invalidate = (module._invalidate_formal_tasks if hooks.PIPELINE == "solve"
                          else module._invalidate_informal_tasks)
            invalidate(state, {task_id}, reason="Encoding review: " + evidence["rationale"])
        elif evidence["verdict"] == "source_issue":
            record["issue_id"] = hooks._source_issue(state, author, task_id, sorted(anchors),
                evidence["rationale"] + "\nEvidence: " + evidence["evidence"], evidence["input_sha256"])
            diagnosis = hooks.source_diagnosis_current(state, record["issue_id"])
            if diagnosis and diagnosis["verdict"] == "false_alarm":
                # Repeating an already diagnosed report is inconclusive review,
                # not new source work. Only new critic guidance can retry it.
                record["status"] = "uncertain"
        module._invalidate_review(state)
        module._event(state, "representation_review_submitted", task_id=task_id,
                      input_sha256=evidence["input_sha256"], verdict=evidence["verdict"], author=author)
        return deepcopy(record)


def finish_representation_attempt(hooks, forum_dir: 'Path', input_sha256: 'str', author: 'str',
                                  reviewers: 'list[str]', error: 'str' = "", *, interrupted: 'bool' = False) -> 'dict':
    """Close the active review attempt as failed or interrupted."""
    module = hooks._state()
    with module.transaction(forum_dir) as state:
        row = state.get("representation_reviews", {}).get(input_sha256)
        if (row and row["status"] == "reviewing"
                and module.author_key(row.get("owner")) == module.author_key(author)):
            current = hooks.representation_review_input(state, row["task_id"])
            interrupted = interrupted or not current or current["input_sha256"] != input_sha256
            row["attempts"][-1].update(status="interrupted" if interrupted else "failed",
                                       error=error or "No structured review submitted",
                                       finished_at=time.time())
            tried = hooks.attempted_reviewers(row)
            row.update(status="exhausted" if set(map(module.author_key, reviewers)) <= tried else "pending", owner=None)
        return deepcopy(row or {})


def recover_representation_reviews(hooks, forum_dir: 'Path') -> 'None':
    """Reset interrupted reviews to pending after a controller restart."""
    module = hooks._state()
    with module.transaction(forum_dir) as state:
        for row in state.get("representation_reviews", {}).values():
            if row["status"] != "reviewing":
                continue
            for attempt in row.get("attempts", []):
                if attempt["status"] == "active":
                    attempt.update(status="interrupted", error="Controller resumed after interruption",
                                   finished_at=time.time())
            row.update(status="pending", owner=None)
            module._event(state, "representation_review_recovered", task_id=row["task_id"],
                          input_sha256=row["input_sha256"])
        for task_id in state.get("formal_tasks", {}):
            hooks.queue_representation_review(state, task_id)


def source_diagnosis_input(hooks, state: 'dict', issue_id: 'str') -> 'dict':
    """Build the diagnosis input for a source issue and its SHA-256."""
    issue = state.get("source_issues", {}).get(issue_id)
    if not issue:
        raise ValueError("unknown source issue")
    targets = issue.get("task_ids") or sorted(state.get("formal_tasks", {}))
    formal = state.get("formalization", {})
    contract = formal.get("contract") or {}
    representations = {key: {
        "statement": state.get("formal_tasks", {}).get(key, {}).get("informal_statement"),
        "targets": {row["declaration"]: contract.get("targets", {}).get(row["declaration"], {}).get("fingerprint")
                    for row in contract.get("bindings", {}).get(key, [])},
    } for key in targets}
    payload = {"issue_id": issue_id, "source_sha256": hooks._state().formal_source(state).get("sha256"),
               "description": issue["description"], "anchor_ids": issue["anchor_ids"], "task_ids": targets,
               "representations": representations, "environment": contract.get("environment"),
               "policy_sha256": hooks._policy_hash()}
    return {**payload, "input_sha256": hooks._state().digest(payload)}


def submit_source_diagnosis(hooks, forum_dir: 'Path', author: 'str', issue_id: 'str', review: 'dict') -> 'dict':
    """Record a source diagnosis from the current repair owner."""
    module = hooks._state()
    evidence = hooks.SourceDiagnosis.model_validate(review).model_dump()
    with module.transaction(forum_dir) as state:
        issue = state.get("source_issues", {}).get(issue_id)
        if not issue:
            raise ValueError("source issue is unknown or already resolved")
        if issue.get("diagnosis", {}).get("input_sha256") == evidence["input_sha256"] and all(
                issue["diagnosis"].get(key) == value for key, value in evidence.items()):
            return deepcopy(issue)
        if issue["status"] == "resolved":
            raise ValueError("source issue is already resolved")
        if evidence["input_sha256"] != hooks.source_diagnosis_input(state, issue_id)["input_sha256"]:
            raise ValueError("source diagnosis is stale; inspect the current issue and encoding")
        if module.author_key(issue.get("owner")) != module.author_key(author):
            raise ValueError("source diagnosis requires the current source-repair owner")
        issue["diagnosis"] = {**evidence, "author": author, "created_at": time.time()}
        if evidence["verdict"] in {"false_alarm", "encoding_error"}:
            if evidence["verdict"] == "encoding_error":
                targets = set(issue.get("task_ids") or state["formal_tasks"])
                if targets:
                    invalidate = (module._invalidate_formal_tasks if hooks.PIPELINE == "solve"
                                  else module._invalidate_informal_tasks)
                    invalidate(state, targets, reason="Source diagnosis: " + evidence["evidence"])
            issue.update(status="resolved", owner=None, resolution=evidence["verdict"], resolved_at=time.time())
            if evidence["verdict"] == "false_alarm":
                for task_id in state.get("formal_tasks", {}):
                    record = hooks.current_representation_review(state, task_id)
                    if record and record.get("issue_id") == issue_id:
                        hooks.queue_representation_review(state, task_id)
        elif (hooks.PIPELINE != "solve" and evidence["verdict"] == "source_defect" and module._live_repair_ids(issue)
              and state["phase"] in {"formalizing", "critic"}):
            module._queue_replan(state, author, "Diagnosed source repair for " + issue_id, issue["task_ids"])
        module._invalidate_review(state)
        module._event(state, "source_issue_diagnosed", issue_id=issue_id, author=author, verdict=evidence["verdict"])
        return deepcopy(issue)


@contextmanager
def _merge_lock(paths):
    """Hold the project merge lock until the operation is complete."""
    path = paths.project_root / ".unity" / "forum" / "merge.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def persist_report(hooks, contract_api, state_api, pipeline, paths, *, accepted: 'bool' = True) -> 'dict':
    """Save the report once. For an accepted report, check the current inputs while the merge lock
    is set.
    """
    with hooks._merge_lock(paths), state_api.transaction(paths.forum) as state:
        report = hooks.completion_report(state, accepted=accepted)
        snapshot = state["formalization"].get("review_snapshot") or {}

        def require_current():
            if accepted:
                hooks.require_source_matches(paths, state)
                if not contract_api.snapshot_is_current(paths, state, snapshot):
                    raise ValueError("cannot publish an accepted report for a stale source revision")

        require_current()
        payload = json.dumps(report, indent=2, sort_keys=True) + "\n"
        sha256 = hashlib.sha256(payload.encode()).hexdigest()
        previous = state.get("final_report") or {}
        if previous.get("sha256") == sha256:
            try:
                existing = hooks.artifacts.artifact_bytes(paths.artifacts, previous["artifact_id"])
            except (OSError, ValueError, KeyError):
                pass
            else:
                if hashlib.sha256(existing).hexdigest() == sha256:
                    return dict(previous)
        record = hooks.artifacts.store_text(
            paths.artifacts, payload, kind=f'{pipeline}_completion_report', producer="Unity",
            source=str(state.get("run_id") or ""),
            metadata={"status": report["status"], "snapshot_id": snapshot.get("snapshot_id")},
        )
        stored = hooks.artifacts.artifact_bytes(paths.artifacts, record["artifact_id"])
        if hashlib.sha256(stored).hexdigest() != sha256:
            raise ValueError("completion report artifact does not contain its exact recorded bytes")
        require_current()  # Do not publish if inputs changed while the artifact was written.
        reference = {"artifact_id": record["artifact_id"], "sha256": record["sha256"],
                     "status": report["status"], "run_id": state.get("run_id"),
                     "snapshot_id": snapshot.get("snapshot_id"),
                     "verdict_id": (report.get("critic_verdict") or {}).get("verdict_id"),
                     "main_sha": report["main_sha"]}
        state["final_report"] = reference
        return dict(reference)


def report_data(hooks, state_api, state, *, accepted, contract_api=None, pipeline_title=None):
    """Check acceptance evidence and collect the results for each requirement."""
    formal = state.get("formalization", {})
    snapshot = formal.get("review_snapshot") or {}
    verdict = None
    if accepted:
        if state.get("phase") != "complete" or formal.get("status") != "accepted":
            raise ValueError("formalization has not been accepted")
        if contract_api is not None and not contract_api._baseline_matches(state, formal.get("contract") or {}):
            raise ValueError(f'accepted {pipeline_title} report requires the original project baseline')
        state_api._validate_snapshot_binding(state, snapshot, require_passed=True)
        verdict = next((item for item in state.get("critic_verdicts", [])
                        if item.get("verdict_id") == formal.get("accepted_verdict_id")), None)
        if (not verdict or verdict.get("verdict") != "approved"
                or verdict.get("snapshot_id") != snapshot.get("snapshot_id")
                or verdict.get("snapshot_sha256") != state_api._report_digest(snapshot)
                or verdict.get("requirements_sha256")
                != state_api._report_digest(formal.get("requirements", []))):
            raise ValueError("accepted critic evidence does not match the recorded snapshot")
        review = hooks.SemanticReview.model_validate(verdict["review"]).model_dump()
        if review["snapshot_id"] != snapshot["snapshot_id"] or verdict.get("reopen_tasks"):
            raise ValueError("accepted semantic evidence refers to another snapshot or reopens work")
        state_api._validate_semantic_review(
            state, review, approved=True, author=verdict["author"],
        )
    elif snapshot:
        # Historical evidence may explain an incomplete run, but never grants acceptance.
        verdict = next((item for item in reversed(state.get("critic_verdicts", []))
                        if item.get("snapshot_id") == snapshot.get("snapshot_id")), None)

    spec = formal.get("spec") or (formal.get("contract") or {}).get("spec") or {}
    anchors = {item["id"]: item for item in spec.get("anchors", [])}
    arguments = {item["requirement_id"]: item for item in spec.get("arguments", [])}
    reviews = {item["requirement_id"]: item
               for item in (verdict or {}).get("review", {}).get("requirements", [])}
    tasks = state.get("formal_tasks", {})
    candidates = state.get("formal_candidates", {})
    coverage = []
    for requirement in formal.get("requirements", []):
        implementation = []
        for task_id in requirement.get("tasks", []):
            task = tasks.get(task_id, {})
            candidate = candidates.get(task.get("accepted_candidate"), {})
            implementation.append({
                "task_id": task_id, "status": task.get("status", "missing"),
                "lean_file": task.get("lean_file"), "lean_decl": task.get("lean_decl"),
                "outputs": task.get("outputs", []),
                "representation": task.get("representation"),
                "implementation_verification": task.get("verification"),
                "faithfulness": task.get("faithfulness"),
                "candidate_id": task.get("accepted_candidate"),
                "candidate_commit_sha": candidate.get("commit_sha"),
                "candidate_diff_sha256": candidate.get("diff_sha256"),
                "verification": candidate.get("verification"), "build": candidate.get("build"),
            })
        coverage.append({
            **requirement,
            "source_citations": [anchors[key] for key in requirement.get("anchor_ids", [])
                                 if key in anchors],
            "source_argument": arguments.get(requirement["id"]),
            "implementation": implementation,
            "critic_evidence": reviews.get(requirement["id"]),
        })
    adopted = {key for item in spec.get("arguments", []) for key in item.get("repair_ids", [])}
    repairs = [{**item, "adopted_in_argument": key in adopted}
               for key, item in state.get("source_repairs", {}).items()]
    return formal, snapshot, verdict, spec, coverage, repairs


def completion_report(hooks, contract_api, state_api, pipeline, pipeline_title, state: 'dict', *, accepted: 'bool' = True) -> 'dict':
    """Report the recorded results. Check the acceptance evidence for a final report."""
    formal, snapshot, verdict, spec, coverage, repairs = report_data(
        hooks, state_api, state, accepted=accepted, contract_api=contract_api, pipeline_title=pipeline_title,
    )
    return deepcopy({
        "schema_version": 1, "pipeline": pipeline, "run_id": state.get("run_id"),
        "status": "accepted" if accepted else "incomplete", "phase": state.get("phase"),
        "original_source": state.get("input_source"),
        "scope_sha256": state.get("problem_sha256"),
        "project_baseline_sha256": (state.get("project_baseline") or {}).get("sha256"),
        "project_scope": (formal.get("contract") or {}).get("project_baseline", {}).get("scope"),
        "project_verification": hooks._project_verification(state, snapshot, accepted=accepted),
        "formalization_revision": formal.get("revision"), "main_sha": formal.get("main_sha"),
        "contract_sha256": (formal.get("contract") or {}).get("sha256"),
        "scope": spec.get("scope", {}), "source_anchors": spec.get("anchors", []),
        "prerequisites": spec.get("prerequisites", []),
        "source_issues": list(state.get("source_issues", {}).values()),
        "source_repairs": repairs, "source_repairs_sha256": state_api.repair_digest(state),
        "machine_review": snapshot, "critic_verdict": verdict,
        "machine_review_scope": "accepted exact revision" if accepted else "historical recorded evidence only",
        "coverage": coverage,
        "qualification": (
            "Machine checks validate the recorded Lean revision. Faithfulness and source-repair "
            "justification are the recorded critic's semantic judgments, not mechanically proven "
            "equivalence to natural language. The original documents are identified by the "
            "immutable input snapshot; repairs are explicit proposals or argument amendments."
        ),
    })


def repair_attempt_limit() -> 'int | float':
    """Read the limit for repair attempts. If MAX_ATTEMPTS is empty, use no limit."""
    value = os.getenv("MAX_ATTEMPTS", "").strip()
    return int(value) if value else float("inf")


async def run_source_repairs(hooks, state_api, roster, paths, max_attempts, issue_ids=None) -> 'dict':
    """Assign open source problems to the agents in turn. Keep the current round count."""
    allowed = set(issue_ids) if issue_ids is not None else None
    agents = [roster.primary] + [a for a in roster.agents if a.name != roster.primary.name]
    processed = set()
    while not hooks.stop_requested(paths.project_root):
        state = state_api.load_state(paths.forum)
        issue = next((issue for issue in state_api.ready_source_issues(state)
                      if issue["issue_id"] not in processed
                      and (allowed is None or issue["issue_id"] in allowed)), None)
        if issue is None:
            break
        issue_id = issue["issue_id"]
        processed.add(issue_id)
        exhausted = set()
        for agent in agents:
            while not hooks.stop_requested(paths.project_root):
                result = await hooks.source_repair_turn(agent, roster, paths, issue_id, max_attempts)
                status = result["status"]
                if status == "exhausted":
                    exhausted.add(agent.name)
                    break
                if status != "attempted" or result["issue"].get("status") != "open":
                    break
            state = state_api.load_state(paths.forum)
            if not any(item["issue_id"] == issue_id for item in state_api.ready_source_issues(state)):
                break
        if len(exhausted) == len(agents):
            state_api.mark_source_issue_unresolved(
                paths.forum, issue_id, "Every configured agent exhausted its source-repair attempts",
            )
        if hooks.stop_requested(paths.project_root):
            break
    return state_api.load_state(paths.forum)


async def source_repair_turn(
    hooks, state_api, runtime, build_mcp, pipeline, agent, roster, paths, issue_id: 'str', max_attempts: 'int | float',
    *, interrupt_event: 'asyncio.Event | None' = None, cleanup_error=(),
) -> 'dict':
    """Claim one source problem and make one repair attempt."""
    _agent_runtime_env = runtime._agent_runtime_env
    _formal_worktree = runtime._formal_worktree
    forum_brief = runtime.forum_brief

    if hooks.stop_requested(paths.project_root):
        return {"status": "stopped"}
    claim = state_api.claim_source_issue(paths.forum, issue_id, agent.name, max_attempts)
    if claim["status"] != "claimed":
        return claim
    error = ""
    try:
        state = state_api.load_state(paths.forum)
        diagnosis = hooks.source_diagnosis_input(state, issue_id)
        tree = _formal_worktree(paths.project_root, agent.name)
        hooks.worktree.link_runtime_state(tree, paths.project_root)
        hooks.worktree.symlink_lake_cache(tree, paths.project_root)
        env = _agent_runtime_env(paths, state, agent.name)
        env[f"UNITY_{pipeline.upper()}_PROFILE"] = "source_repair"
        system = (
            hooks._preamble(agent, roster, icrl_enabled=False)
            + "\n" + hooks.load_role_prompt("SOURCE_REPAIR")
            + "\n" + hooks.load_prompt(f"{pipeline.upper()}_SOURCE_REPAIR_TOOLS")
            + "\n" + forum_brief(paths, "source_repair", agent.name)
        )
        result = await hooks.spawn(
            agent, system,
            "Diagnose this exact reported issue before assuming the source is defective:\n"
            + json.dumps(claim["issue"], sort_keys=True)
            + "\nExact diagnosis input: " + json.dumps(diagnosis, sort_keys=True)
            + "\nSubmit source diagnosis first: false alarm, encoding error, actual source defect, or uncertain. "
              "Only a confirmed source defect calls for an evidence-backed source-repair proposal. "
              "Never edit supplied source files or Lean project files during this repair turn. "
              "Your worktree may contain an unfinished formalization; preserve it unchanged.",
            tree, build_mcp(paths, "source_repair"),
            interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
            mcp_profile=pipeline,
            log_context={"command": pipeline, "run_id": state.get("run_id"),
                         "phase": state["phase"], "role": "source_repair", "issue_id": issue_id,
                         "attempt_id": claim["attempt_id"]},
        )
        if isinstance(result, BaseException):
            error = f"{type(result).__name__}: {result}"
    except asyncio.CancelledError:
        error = "source repair interrupted"
        raise
    except cleanup_error as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, ProviderLimit):
            raise
    finally:
        issue = state_api.finish_source_repair_attempt(
            paths.forum, issue_id, agent.name, claim["attempt_id"], error=error,
        )
    return {"status": "attempted", "issue": issue, "error": error}


class Representation:
    """Record reviews of formal statements and their source material."""

    _merge_lock = staticmethod(_merge_lock)
    repair_attempt_limit = staticmethod(repair_attempt_limit)
    representation_review_input = representation_review_input
    snapshot = snapshot
    queue_representation_review = queue_representation_review
    attempted_reviewers = attempted_reviewers

    def pending_representation_reviews(self, state: 'dict') -> 'list[dict]':
        """Review statements with more unfinished dependents first. Keep the order for ties."""
        tasks = state.get("formal_tasks", {})
        pending = [record for key in tasks
                   if (record := self.current_representation_review(state, key)) and record["status"] == "pending"]
        if self.PIPELINE in {"autoformalize", "formalize"} and len(pending) > 1:
            consumers = integration.consumers_of({key: task.get("dependencies", []) for key, task in tasks.items()
                                                   if task.get("status") != "complete"})
            pending.sort(key=lambda row: -len(integration.downstream(consumers, [row["task_id"]])))
        return pending

    claim_representation_review = claim_representation_review
    _source_issue = _source_issue
    finish_representation_attempt = finish_representation_attempt
    recover_representation_reviews = recover_representation_reviews
    source_diagnosis_input = source_diagnosis_input

    def source_diagnosis_current(self, state: 'dict', issue_id: 'str') -> 'dict | None':
        row = state.get("source_issues", {}).get(issue_id, {}).get("diagnosis")
        return deepcopy(row) if row and row["input_sha256"] == self.source_diagnosis_input(state, issue_id)["input_sha256"] else None

    def persist_report(self, paths, *, accepted: 'bool' = True) -> 'dict':
        """Publish an idempotent immutable report without recompiling or changing acceptance.

    Incomplete reports describe observed recorded state, not a currently verified
    or accepted source revision. Accepted reports are rechecked against current
    inputs under the same merge lock used by candidate integration.
    """
        return persist_report(
            self, self.contract, self.state, self.PIPELINE, paths, accepted=accepted,
        )

    def _state(self):
        # State calls these helpers while holding its existing transaction.

        return self.state

    submit_representation_review = submit_representation_review
    submit_source_diagnosis = submit_source_diagnosis

    async def run_source_repairs(self, roster, paths, max_attempts, issue_ids=None) -> 'dict':
        """Rotate the existing roster over requested open issues; never run model rounds."""
        return await run_source_repairs(
            self, self.state, roster, paths, max_attempts, issue_ids,
        )

    def _review_hash(self, module: Path) -> str:
        """Include all sources and prompts that can change the review."""
        root = module.parent
        prompts = root / "prompts"
        files = (root / "core/representation.py", root / "core/spec.py", module,
                 prompts / self.PIPELINE / "REPRESENTATION_REVIEW.md",
                 prompts / f"{self.PIPELINE.upper()}_REPRESENTATION_REVIEW_TOOLS.md",
                 prompts / self.PIPELINE / "SOURCE_REPAIR.md")
        return self._state().digest({path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files})

    def _review_files(self, root, record):
        """Save each output file from the accepted commit. Keep the exact UTF-8 bytes."""
        revision = record["main_sha"]
        if not self._state()._FULL_SHA_RE.fullmatch(revision):
            raise ValueError("Representation review requires a full commit ID")
        files = {}
        for path in sorted({output["file"] for output in record["input"]["outputs"]}):
            data = subprocess.check_output(
                ["git", "--no-replace-objects", "cat-file", "blob", f"{revision}^{{commit}}:{path}"],
                cwd=root, stderr=subprocess.PIPE,
            )
            files[path] = review_artifacts.store_text(
                root / ".unity" / "artifacts", data.decode("utf-8"), kind=f"{self.PIPELINE}_representation_source",
                producer="Unity", source=f"{revision}:{path}",
            )
        return files

    async def _review_turn(self, agent, roster, paths, task_id, interrupt_event, *,
                           orchestrator, build_mcp, runtime, workers, worktree, cleanup_error=()):
        """Claim one review and save the result of the attempt."""
        pipeline = self.PIPELINE
        review_preamble = orchestrator._preamble
        review_stop_requested = orchestrator.stop_requested
        _agent_runtime_env = runtime._agent_runtime_env
        _formal_worktree = runtime._formal_worktree
        review_spawn = workers.spawn

        if review_stop_requested(paths.project_root):
            return {"status": "stopped"}
        separate = pipeline in {"autoformalize", "formalize"}
        claim = self.claim_representation_review(paths.forum, task_id, agent.name, separate_copy=separate)
        if claim["status"] != "claimed":
            return claim
        record = claim["review"]
        error = ""
        interrupted = False
        copies = ExitStack()
        try:
            state = self._state().load_state(paths.forum)
            current = self.representation_review_input(state, task_id)
            if not current or current["input_sha256"] != record["input_sha256"]:
                return {"status": "stale"}
            contract = state["formalization"]["contract"]
            material = {"input": record["input"], "main_sha": record["main_sha"],
                        "declarations": {name: contract["targets"][name] for name in record["input"]["targets"]},
                        "repairs": {key: state["source_repairs"][key] for key in record["input"]["repairs"]},
                        "source_diagnosis": record.get("source_diagnosis")}
            if separate:
                material["lean_files"] = await asyncio.to_thread(self._review_files, paths.project_root, record)
                tree = copies.enter_context(_review_copy(paths.project_root, record))
                instructions = "Use this separate copy of the accepted revision. Keep the files unchanged. "
            else:
                tree = _formal_worktree(paths.project_root, agent.name)
                worktree.link_runtime_state(tree, paths.project_root)
                worktree.symlink_lake_cache(tree, paths.project_root)
                instructions = ("Your own worktree can contain unrelated private work; preserve it. "
                                "Inspect the bound accepted revision, not your worktree's current files. ")
            artifact = review_artifacts.store_text(paths.project_root / ".unity" / "artifacts",
                json.dumps(material, sort_keys=True), kind=f"{pipeline}_representation_review",
                producer="Unity", source=record["input_sha256"])
            prompt_dir = Path(__file__).parent.parent / "prompts"
            system = (review_preamble(agent, roster, icrl_enabled=False)
                      + "\n" + (prompt_dir / pipeline / "REPRESENTATION_REVIEW.md").read_text()
                      + "\n" + (prompt_dir / f"{pipeline.upper()}_REPRESENTATION_REVIEW_TOOLS.md").read_text())
            env = _agent_runtime_env(paths, state, agent.name, task_id=task_id)
            env[f"UNITY_{pipeline.upper()}_PROFILE"] = "representation_review"
            if separate:
                env["GIT_NO_REPLACE_OBJECTS"] = "1"
            result = await review_spawn(agent, system,
                f"Review task {task_id}, input {record['input_sha256']}. Exact review artifact: {artifact['artifact_id']}. "
                f"Read it with artifact_read. {instructions}Submit the structured review.",
                tree, build_mcp(paths, "representation_review"),
                interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
                mcp_profile=pipeline, log_context={"command": pipeline, "run_id": state.get("run_id"),
                    "phase": "formalizing", "role": "representation_review", "task_id": task_id,
                    "input_sha256": record["input_sha256"]})
            if isinstance(result, BaseException):
                error = f"{type(result).__name__}: {result}"
        except asyncio.CancelledError:
            error = "representation review interrupted"
            interrupted = True
            raise
        except cleanup_error as exc:
            error = f"{type(exc).__name__}: {exc}"
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if isinstance(exc, ProviderLimit):
                raise
        finally:
            copies.close()
            record = self.finish_representation_attempt(paths.forum, record["input_sha256"], agent.name,
                [row.name for row in roster.agents], error,
                interrupted=interrupted or bool(interrupt_event and interrupt_event.is_set()))
        return {"status": "attempted", "review": record, "error": error}

    def _project_coverage(self, scope, migration, state: 'dict', snapshot: 'dict', *, accepted: 'bool' = False) -> 'dict':
        """State the frozen boundary without turning byte preservation into proof."""
        baseline = ((state.get("formalization", {}).get("contract") or {}).get("project_baseline")
                    or state.get("project_baseline") or {})
        mode = scope.mode(baseline)
        if migration is not None and baseline.get("policy") == "migration-v1":
            if accepted:
                migration.validate_native_snapshot(state, snapshot)
            return {**migration.coverage(baseline),
                "current_snapshot_coverage": snapshot.get("project_verification"),
                "native_review": snapshot.get("migration_review"),
                "qualification": (
                    "All selected original declaration occurrences are checked against the immutable original "
                    "Lean project, with explicit refinement correspondences and per-declaration no-new-trust. "
                    "Compatible upgraded imports are assumed, not recursively proven equivalent. Excluded "
                    "original files are byte-preserved, not claimed compiled or migrated. Individual compiler "
                    "repairs are provisional; final native evidence and independent semantic review are separate."
                )}
        if mode == "changes":
            current = snapshot.get("project_verification")
            if accepted and (
                    not isinstance(current, dict) or current.get("mode") != "changes"
                    or current.get("policy") != "changes-v1"
                    or current.get("inspection_policy") != 2
                    or current.get("baseline_sha256") != baseline.get("sha256")
                    or current.get("normal_default_build") is not True):
                raise ValueError("accepted change-focused report requires matching current preservation coverage")
            return {
                "mode": mode, "policy": "changes-v1", "baseline_sha256": baseline.get("sha256"),
                "original_files": sorted(baseline.get("files", {})),
                "current_snapshot_coverage": current,
                "qualification": (
                    "Change-focused preservation, not whole-project kernel verification. Original files, "
                    "configuration and dependencies are frozen; submitted outputs and affected existing "
                    "modules in the normal build or submitted import closure are inspected in their actual "
                    "import contexts. Original declaration evidence "
                    "is captured on demand from the immutable baseline. Untouched unrelated modules are "
                    "preserved byte-for-byte, not claimed semantically audited. The normal project build "
                    "and exact merged changes are checked separately from the critic's faithfulness judgment."
                ),
            }
        policy = baseline.get("verification_scope") or {}
        original = policy.get("original_modules", baseline.get("layout", {}).get("modules", {}))
        verified = policy.get("verification_modules", original)
        editable = policy.get("editable_modules", verified)
        readonly_verified = {path: module for path, module in verified.items() if path not in editable}
        byte_only = {path: module for path, module in original.items() if path not in verified}
        byte_only_files = sorted(path for path in baseline.get("files", {})
                                 if path.endswith(".lean") and path not in verified)
        current = snapshot.get("project_verification")
        if accepted and mode == "libraries" and (
                not isinstance(current, dict) or current.get("mode") != mode
                or current.get("scope_sha256") != policy.get("sha256")
                or current.get("selected_libraries") != policy.get("selected_libraries")):
            raise ValueError("accepted library report requires matching current project verification coverage")
        return {
            "mode": mode,
            "policy_sha256": policy.get("sha256"),
            "selected_libraries": policy.get("selected_libraries", []),
            "original_verification_modules": verified,
            "original_editable_modules": editable,
            "original_readonly_verified_modules": readonly_verified,
            "original_byte_only_auxiliary_modules": byte_only,
            "original_byte_only_auxiliary_files": byte_only_files,
            "current_snapshot_coverage": current,
            "qualification": (
                "Library-scoped verification, not whole-project verification. Machine-check coverage "
                "is limited to the selected libraries and their recorded project import closure; imported auxiliary "
                "modules remain read-only. Excluded auxiliary sources are preserved byte-for-byte, "
                "not claimed compiled or kernel-verified. New modules must remain inside the selected "
                "libraries; imports cannot expand the frozen original verification boundary. The "
                "recorded machine review separately states the checked revision and outcome."
                if mode == "libraries" else
                "All-project verification scope. Original modules are listed here; the exact current "
                "revision and verification outcome are recorded separately in machine_review."
            ),
        }

    def _source_report(self, state: 'dict', *, accepted: 'bool' = True) -> 'dict':
        """Describe exact recorded coverage; accepted reports require valid gate evidence."""
        formal, snapshot, verdict, spec, coverage, repairs = report_data(
            self, self.state, state, accepted=accepted,
        )
        solving = self.PIPELINE == "solve"
        return deepcopy({
            "schema_version": 1, "pipeline": self.PIPELINE, "run_id": state.get("run_id"),
            "status": "accepted" if accepted else "incomplete", "phase": state.get("phase"),
            "original_source": self.state.formal_source(state) if solving else state.get("input_source"),
            **({"solution_gate": state.get("solution")} if solving else {}),
            "scope_sha256": state.get("problem_sha256"),
            "formalization_revision": formal.get("revision"), "main_sha": formal.get("main_sha"),
            "contract_sha256": (formal.get("contract") or {}).get("sha256"),
            "scope": spec.get("scope", {}), "source_anchors": spec.get("anchors", []),
            "prerequisites": spec.get("prerequisites", []),
            "source_issues": list(state.get("source_issues", {}).values()),
            "source_repairs": repairs, "source_repairs_sha256": self.state.repair_digest(state),
            "machine_review": snapshot, "critic_verdict": verdict,
            "machine_review_scope": "accepted exact revision" if accepted else "historical recorded evidence only",
            "coverage": coverage,
            "qualification": (
                "Machine checks validate the recorded Lean revision. Faithfulness and source-repair "
                "justification are the recorded critic's semantic judgments, not mechanically proven "
                "equivalence to natural language. The original documents are identified by the "
                + ("accepted immutable paper; source repairs are proposals requiring independent paper review."
                   if solving else "immutable input snapshot; repairs are explicit proposals or argument amendments.")
            ),
        })
