"""Prepare and save the results of a formalization review."""

from __future__ import annotations

import fcntl
import hashlib
import json
from contextlib import contextmanager
from copy import deepcopy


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


def persist_report(hooks, contract_api, state_api, pipeline, paths, *, accepted: bool = True) -> dict:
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


def completion_report(hooks, contract_api, state_api, pipeline, pipeline_title, state: dict, *, accepted: bool = True) -> dict:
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
