"""Formalize the supplied documents in the scope that UNITY.md specifies."""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from threading import Event
from typing import Iterator, TypedDict

import asyncclick as click
from pydantic import Field
from rich.console import Console

from . import artifacts, lake, library, worktree
from . import orchestrator as _shared_orchestrator
from .config import Agent, load_paths, load_roster
from .core import command as _command_core
from .core import contract as _contract_core
from .core import representation as _representation_core
from .core import runtime as _runtime_core
from .core import spawn as _spawn_core
from .core import spec, workspace
from .core import state as _state_core
from .core.command import (
    _attempt_limit,
    _retrospective_enabled,
    _save_retrospective_result,
    _validate_retrospective_result,
)
from .core.runtime import FormalWorkers
from .lake import architect


class PlanValidationError(spec.PlanValidationError):
    """Report an error in the autoformalize plan."""


class RequirementReview(_representation_core.RequirementWithRepairs):
    """A critic's check of one immutable requirement against actual declarations."""


class RepairReview(_representation_core.RepairReview):
    """Independent evidence about one explicitly recorded source repair."""


class SemanticReview(_representation_core.SemanticReview):
    """Evidence bound to one controller-verified source and kernel snapshot."""

    requirements: list[RequirementReview]
    repair_reviews: list[RepairReview] = Field(default_factory=list)


class RepresentationRepairRequest(_representation_core.RepresentationRepairRequest):
    """Focused repair intent, never verification or acceptance evidence."""


class RepresentationReview(_representation_core.RepresentationReview):
    """A scoped model judgment, not a kernel or final faithfulness receipt."""


class SourceDiagnosis(_representation_core.SourceDiagnosis):
    """Distinguish source defects from encodings and false alarms before replan."""


class Spec(spec.Spec):
    """Check the Autoformalize input, task plans, file reservations and review data."""

    PIPELINE = "autoformalize"
    artifacts = artifacts
    spec = spec
    _digest = staticmethod(spec._digest)
    _source_files = staticmethod(spec._source_files)
    PlanValidationError = PlanValidationError
    RequirementReview = RequirementReview
    RepairReview = RepairReview
    SemanticReview = SemanticReview
    RepresentationRepairRequest = RepresentationRepairRequest
    RepresentationReview = RepresentationReview
    SourceDiagnosis = SourceDiagnosis
    _validator = spec.SpecValidator("autoformalize", PlanValidationError)
    _refs = _validator._refs
    _object = _validator._object
    normalize_requirements = _validator.normalize_requirements
    normalize_spec = _validator.normalize_spec
    normalize_outputs = _validator.normalize_outputs
    normalize_informal_nodes = _validator.normalize_informal_nodes

    def reserve_files(self, forum_dir: 'Path', author: 'str', task_id: 'str', paths: 'list[str]',
                      *, share_with: 'list[str] | None' = None) -> 'dict':
        """Reserve files in the autoformalize task record."""

        return self.spec.reserve_files(
            autoformalize_state, None, forum_dir, author, task_id, paths, share_with=share_with,
        )

    def validate_candidate_files(self, state: 'dict', candidate: 'dict', *, changed_paths: 'list[str] | None' = None,
                                 deleted_paths: 'list[str] | None' = None) -> 'list[dict]':
        """Check the files that the autoformalize candidate changes or deletes."""

        return self.spec.validate_candidate_files(
            autoformalize_state, None, "Autoformalize", state, candidate,
            changed_paths=changed_paths, deleted_paths=deleted_paths,
        )

    def autoformalize_paths(self, paths):
        """Isolate autoformalize coordination while preserving the source tree."""
        return replace(paths, forum=paths.unity / "forum" / "autoformalize")

    def require_source_matches(self, paths, state: 'dict') -> 'None':
        """Input edits need a fresh run, not more attempts at an obsolete source."""
        try:
            scope = paths.unity_md.read_bytes()
        except OSError as exc:
            raise ValueError("autoformalize requires the original UNITY.md scope") from exc
        if (not self.source_matches(paths, state)
                or hashlib.sha256(scope).hexdigest() != state.get("problem_sha256")):
            raise ValueError("autoformalize sources or UNITY.md changed; start a fresh run without --continue")


autoformalize_spec = Spec()


class ChunkReplacement(TypedDict):
    old_ids: 'list[str]'
    new_ids: 'list[str]'
    reason: 'str'


class ChunkRefinement(TypedDict, total=False):
    upserts: 'list[dict]'
    replacements: 'list[ChunkReplacement]'
    reopen_representations: 'list[dict]'
    prerequisite_resolutions: 'list[dict]'


class State(_state_core.State):
    """Store Autoformalize tasks, proposed changes and review decisions. Use a lock for each
transaction."""

    PIPELINE = "autoformalize"
    time = time
    uuid = uuid
    RepresentationRepairRequest = autoformalize_spec.RepresentationRepairRequest
    SemanticReview = autoformalize_spec.SemanticReview
    digest = staticmethod(autoformalize_spec.digest)
    informal_interpretation_hash = staticmethod(autoformalize_spec.informal_interpretation_hash)
    normalize_informal_nodes = autoformalize_spec.normalize_informal_nodes
    normalize_outputs = autoformalize_spec.normalize_outputs
    normalize_requirements = autoformalize_spec.normalize_requirements
    normalize_spec = autoformalize_spec.normalize_spec
    task_spec_hash = staticmethod(autoformalize_spec.task_spec_hash)
    _adopt_repairs = staticmethod(_state_core._adopt_repairs)
    _task_strategies = staticmethod(_state_core._task_strategies)
    _validate_new_repair_steps = staticmethod(_state_core._validate_new_repair_steps)
    _validate_semantic_review = staticmethod(_state_core._validate_semantic_review)
    all_formal_tasks_complete = staticmethod(_state_core.all_formal_tasks_complete)
    assignment_view = staticmethod(_state_core.assignment_view)
    formal_source = staticmethod(_state_core.formal_source)
    strategy_is_current = staticmethod(_state_core.strategy_is_current)
    ChunkReplacement = ChunkReplacement
    ChunkRefinement = ChunkRefinement

    def _source_diagnosis_current_import(self):
        """Load the function that checks the source diagnosis."""
        return autoformalize_representation.source_diagnosis_current

    def _queue_representation_review_import(self):
        """Load the function that requests a representation review."""
        return autoformalize_representation.queue_representation_review

    def _current_representation_review_import(self):
        """Get the function that reads the current representation review."""
        return autoformalize_representation.current_representation_review

    def _policy_hash_import(self):
        """Get the function that calculates the verification policy hash."""
        return autoformalize_contract.policy_hash

    SCHEMA_VERSION = 7
    PHASES = {"chunking", "formalizing", "critic", "complete"}
    STRATEGY_PHASES = {"formalizing"}
    STRATEGY_STATUSES = {"registered", "claimed", "paused", "incorrect", "succeeded", "cancelled"}
    FORMAL_STATUSES = {"waiting", "active", "review", "approval_pending", "accepted"}
    _ACTIVE_STRATEGIES = {"registered", "claimed", "paused"}
    _FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
    _ARTIFACT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

    def state_path(self, forum_dir: 'Path') -> 'Path':
        return Path(forum_dir) / "autoformalize-state.json"

    def _default_state(self) -> 'dict':
        return {
            "schema_version": self.SCHEMA_VERSION,
            "revision": 0,
            "run_id": "",
            "pipeline": "autoformalize",
            "phase": "chunking",
            "input_source": None,
            "problem_sha256": "",
            "solution": {
                "revision": 1,
                "status": "not_required",
                "current_candidate": None,
                "accepted_candidate": None,
                "previous_candidate": None,
                "reopen_reason": "",
            },
            "formalization": {
                "revision": 0,
                "status": "waiting",
                "solution_candidate": None,
                "solution_sha256": "",
                "main_sha": "",
                "contract": None,
                "requirements": [],
                "review_snapshot": None,
                "pending_verdict_id": None,
                "last_round": None,
            },
            "strategies": {},
            "findings": {},
            "obstacles": {},
            "questions": {},
            "solution_candidates": {},
            "formal_tasks": {},
            "task_yields": {},
            "worker_tasks": {},
            "worktree_checkpoints": {},
            "manifest_repairs": {},
            "retired_tasks": {},
            "refinements": [],
            "formal_candidates": {},
            "representation_reviews": {},
            "file_reservations": {},
            "source_issues": {},
            "source_repairs": {},
            "replan_requests": {},
            "replan": None,
            "chunking_attempts": [],
            "critic_verdicts": [],
            "review_snapshots": {},
            "events": [],
        }

    _read_unlocked = _state_core._read_unlocked

    def load_state(self, forum_dir: 'Path') -> 'dict':
        return self._read_unlocked(Path(forum_dir))

    def report_source_issue(self, forum_dir: 'Path', author: 'str', anchor_ids: 'list[str]',
                            description: 'str', task_ids: 'list[str] | None' = None) -> 'dict':
        anchors = self._reference_list(anchor_ids, "anchor_ids")
        description = self._text(description, "description")
        with self.transaction(forum_dir) as state:
            if state["phase"] not in {"chunking", "formalizing", "critic"}:
                raise ValueError("source issues require an active autoformalization")
            if set(anchors) - self._known_anchors(state):
                raise ValueError("unknown source anchors; before freezing use supplied source reference IDs")
            targets = list(dict.fromkeys(task_ids or []))
            if set(targets) - state["formal_tasks"].keys():
                raise ValueError("source issue has unknown formal tasks")
            for issue in state["source_issues"].values():
                if (set(issue["anchor_ids"]) == set(anchors)
                        and issue["description"].casefold() == description.casefold()):
                    return deepcopy(issue)
            source = self.formal_source(state)
            identifier = self._id("source-issue")
            issue = {"issue_id": identifier, "author": self._text(author, "author", 100),
                     "anchor_ids": anchors, "task_ids": targets, "description": description,
                     "source_candidate": source["candidate_id"], "source_sha256": source["sha256"],
                     "status": "open", "owner": None, "attempts": [], "repair_ids": [],
                     "created_at": time.time()}
            state["source_issues"][identifier] = issue
            self._invalidate_review(state)
            self._event(state, "source_issue_reported", issue_id=identifier, author=author, task_ids=targets)
        return deepcopy(issue)

    def ready_source_issues(self, state: 'dict') -> 'list[dict]':
        source_diagnosis_current = autoformalize_representation.source_diagnosis_current
        return _state_core.ready_source_issues(source_diagnosis_current, state)

    finish_source_repair_attempt = _state_core.finish_source_repair_attempt
    submit_source_repair = _state_core.submit_source_repair

    def initialize_source(self, forum_dir: 'Path', problem_sha256: 'str', main_sha: 'str',
                          source: 'dict', *, reset: 'bool' = False) -> 'dict':
        """Bind supplied documents and start at chunking, without an English review gate."""
        if not self._ARTIFACT_SHA_RE.fullmatch(problem_sha256):
            raise ValueError("problem_sha256 must be a full SHA-256")
        if not self._FULL_SHA_RE.fullmatch(main_sha):
            raise ValueError("formalization requires a full main commit")
        if (not isinstance(source, dict) or source.get("kind") != "supplied_sources"
                or not self._ARTIFACT_SHA_RE.fullmatch(str(source.get("sha256") or ""))
                or source.get("candidate_id") != "source-" + source["sha256"]):
            raise ValueError("autoformalize requires an immutable supplied-source identity")
        refs = source.get("source_refs")
        if (not isinstance(refs, list) or not refs
                or any(not isinstance(item, dict)
                       or not isinstance(item.get("ref_id"), str) or not item["ref_id"].strip()
                       or not isinstance(item.get("path"), str) or not item["path"].strip()
                       or not self._ARTIFACT_SHA_RE.fullmatch(str(item.get("sha256") or ""))
                       for item in refs)
                or len({item["ref_id"] for item in refs}) != len(refs)):
            raise ValueError("supplied source requires unique, byte-bound source references")

        def identity(record: 'dict') -> 'dict':
            return {"kind": record.get("kind"), "candidate_id": record.get("candidate_id"),
                    "sha256": record.get("sha256"),
                    "source_refs": sorted(
                        ({key: item.get(key) for key in ("ref_id", "path", "sha256")}
                         for item in record.get("source_refs", [])), key=lambda item: item["ref_id"],
                    )}

        with self.transaction(forum_dir) as state:
            if reset or not state.get("run_id"):
                state.clear()
                state.update(self._default_state())
                state.update(pipeline="autoformalize", run_id=self._id("autoformalize"),
                             phase="chunking", problem_sha256=problem_sha256,
                             input_source=deepcopy(source))
                state["solution"]["status"] = "not_required"
                state["formalization"]["main_sha"] = main_sha
                self._event(state, "supplied_source_bound", source_id=source["candidate_id"],
                       sha256=source["sha256"], problem_sha256=problem_sha256, main_sha=main_sha)
            elif state.get("pipeline") != "autoformalize":
                raise ValueError("this state does not belong to autoformalize")
            elif state.get("problem_sha256") != problem_sha256:
                raise ValueError("UNITY.md changed since this autoformalize run began; start a fresh run")
            elif identity(state.get("input_source") or {}) != identity(source):
                raise ValueError("supplied source changed since this autoformalize run began; start a fresh run")
        return self.load_state(forum_dir)

    register_strategy = _state_core.register_strategy
    claim_strategy = _state_core.claim_strategy
    assist_strategy = _state_core.assist_strategy
    release_strategy = _state_core.release_strategy

    def _invalidate_informal_tasks(self, state: 'dict', seeds: 'set[str]', *, reason: 'str') -> 'set[str]':
        """Invalidate representations, including actual kernel meaning dependencies."""
        invalidate_bindings = autoformalize_contract.invalidate_bindings
        return _state_core._invalidate_informal_tasks(self, invalidate_bindings, state, seeds, reason=reason)

    def refine_chunks(self, forum_dir: 'Path', author: 'str', expected_revision: 'int', changes: 'ChunkRefinement') -> 'dict':
        """Atomic graph edits, never model-written proof/faithfulness statuses."""
        return _state_core.refine_chunks(self, forum_dir, author, expected_revision, changes)

    initialize_formal_tasks = _state_core.initialize_formal_tasks

    def submission_blockers(self, state: 'dict', task_id: 'str', stage: 'str' = "complete", *,
                            outputs: 'list[dict] | None' = None) -> 'list[dict]':
        """Prospective submission constraints, not general proof-search readiness.

    Inline obligations belonging to the candidate itself are satisfied only
    provisionally here; the subsequent kernel check still has to verify it.
    Whole-project accounting gates only the candidate that would finish it.
    """
        output_manifest_blockers = autoformalize_contract.output_manifest_blockers
        prerequisite_blockers = autoformalize_contract.prerequisite_blockers
        return _state_core.submission_blockers(
            output_manifest_blockers, prerequisite_blockers, state, task_id, stage, outputs=outputs,
        )

    _manifest_repair_context = _state_core._manifest_repair_context

    def reconcile_rejected_representations(self, forum_dir: 'Path') -> 'dict':
        """Controller-only recovery of persisted rejection; no proof or review rerun."""
        current_representation_review = autoformalize_representation.current_representation_review
        return _state_core.reconcile_rejected_representations(self, current_representation_review, forum_dir)

    task_ready = _state_core.task_ready

    def _attempt_progress(self, state: 'dict', author: 'str', task_id: 'str') -> 'str':
        reservations = autoformalize_spec.reservations
        representation_snapshot = autoformalize_representation.snapshot
        return _state_core._attempt_progress(
            self, reservations, representation_snapshot, state, author, task_id,
        )

    def submit_formal_candidate(
        self, forum_dir: 'Path',
        strategy_id: 'str',
        author: 'str',
        task_id: 'str',
        commit_sha: 'str',
        base_main_sha: 'str',
        diff_sha256: 'str',
        *,
        notes: 'str' = "",
        supersedes: 'str' = "",
        stage: 'str' = "complete",
        outputs: 'list[dict] | None' = None,
        representation_observation: 'dict | None' = None,
        failure_observation: 'dict | None' = None,
        changed_paths: 'list[str] | None' = None,
        deleted_paths: 'list[str] | None' = None,
        obsolete_files: 'list[dict] | None' = None,
        inventory_observation: 'dict | None' = None,
        submission_context: 'dict | None' = None,
    ) -> 'dict':
        autoformalize_files = autoformalize_spec
        return _state_core.submit_formal_candidate(
            self, autoformalize_files, 'autoformalize',
            forum_dir, strategy_id, author, task_id, commit_sha, base_main_sha, diff_sha256, notes=notes,
            supersedes=supersedes, stage=stage, outputs=outputs,
            representation_observation=representation_observation, failure_observation=failure_observation,
            changed_paths=changed_paths, deleted_paths=deleted_paths, obsolete_files=obsolete_files,
            inventory_observation=inventory_observation, submission_context=submission_context,
        )

    begin_formal_merge = _state_core.begin_formal_merge

    def finish_formal_merge(
        self, forum_dir: 'Path',
        candidate_id: 'str',
        *,
        success: 'bool',
        main_sha: 'str' = "",
        error: 'str' = "",
        build: 'dict | None' = None,
        verification: 'dict | None' = None,
        proposed_contract: 'dict | None' = None,
        failure_kind: 'str' = "",
        failure_main_sha: 'str' = "",
        blockers: 'list[dict] | None' = None,
        failure_context: 'dict | None' = None,
    ) -> 'dict':
        """Check the evidence and record the result of a merge."""
        return _state_core.finish_formal_merge(
            self, forum_dir, candidate_id, success=success,
            main_sha=main_sha, error=error, build=build, verification=verification,
            proposed_contract=proposed_contract, failure_kind=failure_kind, failure_main_sha=failure_main_sha,
            blockers=blockers, failure_context=failure_context,
        )

    def _validate_snapshot_binding(self, state: 'dict', report: 'dict', *, require_passed: 'bool') -> 'None':
        policy_hash = autoformalize_contract.policy_hash
        representation_snapshot = autoformalize_representation.snapshot
        return _state_core._validate_snapshot_binding(
            self, policy_hash, representation_snapshot, state, report, require_passed=require_passed,
        )

    def record_review_snapshot(self, forum_dir: 'Path', report: 'dict') -> 'dict':
        """Record controller checks; this internal API is not exposed to workers via MCP."""
        return _state_core.source_record_review_snapshot(self, forum_dir, report)

    submit_critic_verdict = _state_core.submit_critic_verdict
    critic_feedback_for_task = _state_core.critic_feedback_for_task


autoformalize_state = State()


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


class CacheUnavailable(workspace.CacheUnavailable):
    """Report a failure to store the autoformalize import data."""


class Workspace(workspace.Workspace):
    """Run project jobs and inspect the Lean workspace for Autoformalize."""

    PIPELINE = "autoformalize"
    __file__ = __file__
    subprocess = subprocess
    workspace = workspace
    _directory = staticmethod(workspace._directory)
    _read = staticmethod(workspace._read)
    _write = staticmethod(workspace._write)
    compiled_identity = staticmethod(workspace.compiled_identity)
    compiled_receipt_current = staticmethod(workspace.compiled_receipt_current)
    lookup = staticmethod(workspace.lookup)
    JobCancelled = JobCancelled
    CacheUnavailable = CacheUnavailable

    _cancellation: 'ContextVar[Event | None]' = ContextVar("autoformalize_job_cancellation", default=None)

    def run(
        self, project_root: 'Path',
        args: 'list[str]',
        *,
        cwd: 'Path | None' = None,
        owner: 'str' = "Unity",
        task_id: 'str' = "",
        serialize_build: 'bool' = False,
        timings: 'dict | None' = None,
        passthrough_stdio: 'bool' = False,
        input: 'str | None' = None,
    ) -> 'subprocess.CompletedProcess':
        """Run one registered job with the cancellation state of this pipeline."""
        return self.workspace.run(
            self, project_root, args, cwd=cwd, owner=owner, task_id=task_id,
            serialize_build=serialize_build, timings=timings, passthrough_stdio=passthrough_stdio, input=input,
        )

    def publish(self, root: 'Path', key: 'str', report: 'dict', before: 'dict | None') -> 'dict | None':
        """Save the autoformalize report if the input hashes agree."""
        return self.workspace.publish("autoformalize", CacheUnavailable, root, key, report, before)

    def compiled_receipt(self, root: 'Path', identity: 'dict | None') -> 'dict | None':
        """Store the list of compiled inputs for autoformalize."""
        return self.workspace.compiled_receipt("autoformalize", root, identity)

    def _executable(self, root: 'Path', *, timings: 'dict | None' = None) -> 'Path':
        """Get the native inspector for the local Lean source file."""
        return self.executable(
            root, Path(__file__).with_name("autoformalize_workspace.lean"), name="workspace",
            link_args=("-lLake",), timings=timings,
        )

    def discover(self, root: 'Path', files: 'list[str]', *, executable: 'Path | None' = None) -> 'dict':
        """Use the Lake configuration to map Lean files to module names."""
        root = Path(root).resolve()
        executable = executable if executable is not None else self._executable(root)
        return self.workspace.discover(self._run, root, files, executable)


autoformalize_workspace = Workspace()


class ContractEnvironmentError(ValueError):
    """Dependency inspection failed; another chunking attempt cannot repair it."""


class ContractInspectionError(ValueError):
    """Kernel diagnostic with exact failed witness names, not parsed prose."""

    def __init__(self, message: 'str', declaration_errors: 'list[dict] | None' = None,
                 project_declarations: 'list[dict] | None' = None):
        super().__init__(message)
        self.declaration_errors = declaration_errors or []
        self.project_declarations = project_declarations or []


class Contract(_contract_core.SourceContract):
    """Check declarations against the formal specification.

    The critic checks the meaning of the specification. Use trusted Lean tools
    and dependencies. These checks do not restrict input or output in Lean.
    """

    uuid = uuid
    json = json
    state = autoformalize_state
    PIPELINE = "autoformalize"
    __file__ = __file__
    inspector = Path(__file__).with_name("autoformalize_contract.lean")
    artifacts = artifacts
    autoformalize_cache = autoformalize_workspace
    jobs = autoformalize_jobs = autoformalize_workspace
    autoformalize_native = autoformalize_workspace
    autoformalize_workspace = autoformalize_workspace
    library_declarations = staticmethod(autoformalize_spec.library_declarations)
    normalize_outputs = autoformalize_spec.normalize_outputs
    normalize_requirements = autoformalize_spec.normalize_requirements
    normalize_spec = autoformalize_spec.normalize_spec
    task_spec_hash = staticmethod(autoformalize_spec.task_spec_hash)
    ContractEnvironmentError = ContractEnvironmentError
    ContractInspectionError = ContractInspectionError
    AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
    _EXCLUDED = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
    _CONFIGS = {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}

    def policy_hash(self) -> 'str':
        """Bind reuse to the current autoformalize checking implementation."""
        directory = Path(__file__).parent
        policy = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in (
            "autoformalize.py", "autoformalize_contract.lean", "autoformalize_workspace.lean",
            "core/contract.py", "core/spec.py", "core/runtime.py", "core/state.py",
            "core/workspace.py",
        )}
        return self.digest(policy)

    def build_sources(self, root: 'Path', *, full: 'bool' = False, layout: 'dict | None' = None,
                      task_id: 'str' = "contract", timings: 'dict | None' = None) -> 'dict':
        return _contract_core.source_build_sources(
            self, self.autoformalize_jobs, 'autoformalize', root, full=full, layout=layout, task_id=task_id,
            timings=timings,
        )

    def snapshot_is_current(self, paths, state: 'dict', snapshot: 'dict', *, require_complete: 'bool' = True) -> 'bool':
        """Check the review snapshot against the current project."""
        source_matches = autoformalize_spec.source_matches
        representation_snapshot = autoformalize_representation.snapshot
        repair_digest = autoformalize_state.repair_digest
        return _contract_core.snapshot_is_current(
            self, self.autoformalize_cache, source_matches, representation_snapshot, repair_digest,
            paths, state, snapshot, require_complete=require_complete,
        )

    def verify_final_project(self, paths, state: 'dict') -> 'dict':
        source_matches = autoformalize_spec.source_matches
        representation_snapshot = autoformalize_representation.snapshot
        interface_available = autoformalize_state.interface_available
        repair_digest = autoformalize_state.repair_digest
        return _contract_core.verify_final_project(
            self, source_matches, representation_snapshot, interface_available, repair_digest,
            self.autoformalize_cache, 'autoformalize', paths, state,
        )


autoformalize_contract = Contract()


class _UnsuccessfulTurnError(RuntimeError):
    """A terminal session failure, not a transient transport exception to retry."""


class _CompletionCallbackError(Exception):
    """Keep controller failures out of the backend's transient API retry loop."""

    def __init__(self, error: Exception):
        self.error = error
        super().__init__(str(error))


class Spawn(_spawn_core.FormalSpawn):
    """Start Autoformalize agents with separate process environments. Give each agent only its own
credentials."""

    json = json
    PIPELINE = "autoformalize"
    __file__ = __file__
    __name__ = __name__
    asyncio = asyncio
    os = os
    sys = sys
    tempfile = tempfile
    Path = Path
    _idle_guard = staticmethod(_spawn_core._idle_guard)
    _max_retries = staticmethod(_spawn_core._max_retries)
    _process_group_wrapper = staticmethod(_spawn_core._process_group_wrapper)
    _retry_sleep = staticmethod(_spawn_core._retry_sleep)
    _worktree_prompt = staticmethod(_spawn_core._worktree_prompt)
    _UnsuccessfulTurnError = _UnsuccessfulTurnError
    _CompletionCallbackError = _CompletionCallbackError

    def _claude_worktree_options_import(self):
        """Load the Claude worktree settings when the worker needs them."""
        return autoformalize_orchestrator.claude_worktree_options

    _console = Console()
    CompletionCallback = Callable[[str | None], Awaitable[str | None]]

    # ── env (per-agent, never global) ──────────────────────────────────────────────

    _AUTOFORMALIZE_MCP_ENV_KEYS = (
        "PATH",
        "UNITY_REAL_LAKE",
        "UNITY_AUTOFORMALIZE_PROJECT_ROOT",
        "UNITY_AUTOFORMALIZE_TASK_ID",
        "UNITY_AUTOFORMALIZE_PROFILE",
        "UNITY_AUTOFORMALIZE_DRAFT_PATH",
        "UNITY_AGENT_NAME",
        "TMPDIR",
        "TMP",
        "TEMP",
    )

    def autoformalize_mcp_with_runtime_env(
        self, servers: dict, environ: Mapping[str, str],
    ) -> dict:
        """Bind autoformalize's local Lean MCP server to a worker's non-secret runtime.

    Stdio SDKs may inherit the guarded PATH without its companion variables.
    Copy only the local server mapping and its env; never forward the whole
    worker environment (which contains credentials) or alter shared mappings.
    """
        lean = servers.get("lean-lsp")
        if not lean or not lean.get("command"):
            return servers
        server_env = {
            key: value for key, value in (lean.get("env") or {}).items()
            if key not in self._AUTOFORMALIZE_MCP_ENV_KEYS
        }
        server_env.update({key: environ[key] for key in self._AUTOFORMALIZE_MCP_ENV_KEYS if key in environ})
        return {**servers, "lean-lsp": {**lean, "env": server_env}}

    # ── stream helpers ──────────────────────────────────────────────────────────────

    # Transient API failures are retried; the cap follows the MAX_ATTEMPTS env flag
    # (blank/unset = retry indefinitely). Rate limits get a short backoff; other
    # failures (overloads, dead providers) wait longer between attempts.

    # Signatures of permanent failures (dead CLI, bad/exhausted credentials): retrying
    # these forever just burns wall-clock — give up after two attempts regardless of
    # the MAX_ATTEMPTS-driven cap for transient errors.

    def _give_up(self, exc, attempt: int) -> bool:
        return _spawn_core._give_up(self, exc, attempt)

    # Last-run accounting per agent name, harvested by spawn() into .unity/logs/run.jsonl
    # so benchmark runs can compare cost across rosters.
    _last_run_stats: dict[str, dict] = {}

    # Per-agent buffer assembling streamed token deltas into whole log lines.
    _delta_buf: dict[str, str] = {}

    def _stop_requested(self, cwd) -> bool:
        """Safe stop: .unity/stop-requested asks agents to end after the current stream item."""
        from .config import find_unity_dir
        u = find_unity_dir(Path(cwd))
        return u is not None and (u / "stop-requested").exists()

    # ── backends ────────────────────────────────────────────────────────────────────

    def _write_codex_config(self, home: Path, agent: Agent, mcp_servers: dict,
                            writable_roots: tuple[Path, ...] = ()) -> str | None:
        """Seed CODEX_HOME/config.toml with a custom provider (if base_url), MCP servers,
    and workspace-write sandbox tuning. Returns the provider id to pass as
    model_provider, or None for the default openai provider."""
        return _spawn_core._source_write_codex_config(home, agent, mcp_servers, writable_roots)

    # codex >=0.117 does not expose MCP tools to custom Responses-API providers
    # (openai/codex#19871, #23186, #26977) — codex agents call them via `unity mcp` instead.
    _AUTOFORMALIZE_CODEX_MCP_NOTE = (
        "\n\nIMPORTANT — autoformalize MCP tools on this backend: your model does NOT receive MCP tools "
        "natively. Every autoformalize Forum, Lean, Axle, and Aristotle tool in this prompt is called "
        "through the shell:\n"
        "    unity mcp <server> <tool> '<json-args>'\n"
        "Examples:\n"
        "    unity mcp unity-forum autoformalize_brief '{\"author\": \"<your agent name>\"}'\n"
        "    unity mcp unity-forum register_strategy '{\"target\": \"formal-task-id\", \"author\": \"<you>\", \"description\": \"...\", \"strategy_family\": \"core_method\"}'\n"
        "    unity mcp unity-forum claim_strategy '{\"strategy_id\": \"strategy-...\", \"author\": \"<you>\"}'\n"
        "    unity mcp unity-forum finalize_formalization '{\"strategy_id\": \"strategy-...\", \"task_id\": \"formal-task-id\", \"author\": \"<you>\"}'\n"
        "    unity mcp lean-lsp lean_goal '{\"file_path\": \"...\", \"line\": 12}'\n"
        "Servers: unity-forum (autoformalize tools), lean-lsp, axle and aristotle when configured. Read "
        "every tool instruction in this prompt as 'run it via unity mcp'. The autoformalize Forum contract "
        "is not optional on this backend. Use `target`, never prove's `decl` argument, when "
        "registering an autoformalize strategy. Only call tools exposed for your current phase.\n"
    )

    def _codex_mcp_note(self, profile: str, phase: str | None = None) -> str:
        return _spawn_core._codex_mcp_note(
            self._AUTOFORMALIZE_CODEX_MCP_NOTE, 'autoformalize',
            profile, phase,
        )

    async def codex_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                            mcp_servers: dict, *, permission: str = "bypassPermissions",
                            idle_timeout: float = 600.0, subagents=(),
                            interrupt_event: asyncio.Event | None = None,
                            env_overrides: dict[str, str] | None = None,
                            own_process_group: bool = False,
                            mcp_profile: str = "autoformalize",
                            on_normal_completion: CompletionCallback | None = None) -> str | None:
        return await _spawn_core.codex_spawner(
            self, 'autoformalize', agent, system_prompt, prompt, cwd, mcp_servers,
            permission=permission, idle_timeout=idle_timeout, subagents=subagents,
            interrupt_event=interrupt_event, env_overrides=env_overrides, own_process_group=own_process_group,
            mcp_profile=mcp_profile, on_normal_completion=on_normal_completion,
        )

    async def antigravity_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                                  mcp_servers: dict, *, permission: str = "bypassPermissions",
                                  idle_timeout: float = 600.0, subagents=(),
                                  env_overrides: dict[str, str] | None = None,
                                  own_process_group: bool = False,
                                  mcp_profile: str = "autoformalize",
                                  on_normal_completion: CompletionCallback | None = None) -> str | None:
        """Google Antigravity backend: drives the user's installed `agy` CLI in print mode
    (subscription auth; serves both the Gemini pool and the Claude/GPT pool). MCP tools
    reach the model through the `unity mcp` shell bridge, like codex."""
        return await _spawn_core.antigravity_spawner(
            self, 'AUTOFORMALIZE', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
            idle_timeout=idle_timeout, subagents=subagents, env_overrides=env_overrides,
            own_process_group=own_process_group, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
        )

    # ── dispatch ──────────────────────────────────────────────────────────────────

    def _autoformalize_external_tools_prompt(self, mcp_servers: dict) -> str:
        """Describe configured formalizing tools without exposing credentials."""
        return _spawn_core._external_tools_prompt(self, 'AUTOFORMALIZE', mcp_servers)

    async def spawn(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                    mcp_servers: dict, *, permission: str = "bypassPermissions",
                    idle_timeout: float = 600.0, subagents=(),
                    interrupt_event: asyncio.Event | None = None,
                    log_context: dict | None = None,
                    env_overrides: dict[str, str] | None = None,
                    own_process_group: bool = False,
                    mcp_profile: str = "autoformalize",
                    on_normal_completion: CompletionCallback | None = None) -> str | None:
        return await _spawn_core.spawn(
            self, self._autoformalize_external_tools_prompt, self.autoformalize_mcp_with_runtime_env, 'autoformalize',
            agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
            idle_timeout=idle_timeout, subagents=subagents, interrupt_event=interrupt_event,
            log_context=log_context, env_overrides=env_overrides, own_process_group=own_process_group,
            mcp_profile=mcp_profile, on_normal_completion=on_normal_completion,
        )


autoformalize_spawn = Spawn()
autoformalize_spawn._codex_notifications = _spawn_core.codex_notifications(autoformalize_spawn)


@dataclass
class ChunkingWorkspace:
    cwd: 'Path'
    draft_path: 'Path'
    env: 'dict[str, str]' = field(repr=False)
    mcp: 'dict' = field(repr=False)
    preserve: 'bool' = False


class Orchestrator:
    """Prepare worker sessions, access rules and draft plans for Autoformalize."""

    uuid = uuid
    __file__ = __file__
    library = library
    autoformalize_mcp_with_runtime_env = autoformalize_spawn.autoformalize_mcp_with_runtime_env
    spawn = autoformalize_spawn.spawn
    draft = staticmethod(_command_core.draft)
    load_prompt = staticmethod(_shared_orchestrator.load_prompt)
    mark_done = staticmethod(_shared_orchestrator.mark_done)
    mark_phase = staticmethod(_shared_orchestrator.mark_phase)
    resume_point = staticmethod(_shared_orchestrator.resume_point)
    stop_requested = staticmethod(_shared_orchestrator.stop_requested)
    toposort = staticmethod(_shared_orchestrator.toposort)
    ChunkingWorkspace = ChunkingWorkspace
    _console = Console()

    def load_role_prompt(self, name: str) -> str:
        """Optional work roles are not phase transitions (nor shell-MCP profile changes)."""
        return _command_core.load_role_prompt(self, 'autoformalize', name)

    def build_autoformalize_mcp(self, paths, profile: str) -> dict:
        """MCP servers for one ``unity autoformalize`` phase.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are autoformalize-only.
    """
        return _command_core.build_mcp(
            self.autoformalize_mcp_with_runtime_env, 'autoformalize', paths, profile,
        )

    def _preamble(self, agent, roster, ranking=None, *, icrl_enabled=False) -> str:
        """Describe the roles of the workers."""
        return _command_core._preamble(agent, roster, ranking, icrl_enabled=icrl_enabled)

    async def dispatch(
        self, agents, roster, base_prompt, task, cwd, mcp, *,
        tools_prompt="AUTOFORMALIZE_FORMALIZING_TOOLS", icrl_enabled=False,
        brief_provider=None, log_context=None, mcp_profile="autoformalize",
        on_normal_completion=None, env_overrides=None,
    ):
        """Launch autoformalize agents with its own backend and compact Forum state."""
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
                    from .config import find_unity_dir
                    from .forum import autoformalize_server
                    unity = find_unity_dir(Path(any_cwd))
                    if unity is None:
                        return ""
                    autoformalize_server.configure(
                        unity.resolve() / "forum" / "autoformalize", unity.resolve().parent,
                        (log_context or {}).get("phase", "chunking"),
                    )
                    text = autoformalize_server.autoformalize_brief(agent.name)
                return (
                    f"\nWorkspace brief (live state — refresh anytime with autoformalize_brief):\n{text}\n"
                    if text else ""
                )
            except Exception:
                return ""

        async def spawn_one(agent):
            return await self.spawn(
                agent, self._preamble(agent, roster) + brief(agent) + full, task,
                agent_cwd(agent), mcp, subagents=subagents,
                log_context=log_context, mcp_profile=mcp_profile,
                on_normal_completion=on_normal_completion,
                env_overrides=env_overrides,
            )

        results = await asyncio.gather(*(spawn_one(agent) for agent in agents), return_exceptions=True)
        for agent, result in zip(agents, results):
            if isinstance(result, Exception):
                self._console.print(f"[red]agent {agent.name} failed: {result!r}[/red]")
        return results

    def claude_worktree_options(self, cwd: Path, writable_roots: tuple[Path, ...]) -> dict:
        """Return SDK options without changing user settings or launching a model."""
        return _command_core.claude_worktree_options(
            'Autoformalize shell commands must stay inside the native sandbox.', cwd, writable_roots,
        )

    @asynccontextmanager
    async def chunking_workspace(self, paths, author: 'str', attempt: 'dict'):
        """Keep a draft until acceptance/archival without starting a separate service."""
        build_autoformalize_mcp = autoformalize_orchestrator.build_autoformalize_mcp

        async with self.draft(paths, ChunkingWorkspace, build_autoformalize_mcp, "AUTOFORMALIZE") as workspace:
            yield workspace


autoformalize_orchestrator = Orchestrator()


class Representation(_representation_core.Representation):
    """Check Autoformalize representations, repair source problems and write the report."""

    PIPELINE = "autoformalize"
    artifacts = artifacts
    contract = autoformalize_contract
    autoformalize_contract = contract
    state = autoformalize_state
    autoformalize_state = state
    worktree = worktree
    _preamble = autoformalize_orchestrator._preamble
    build_autoformalize_mcp = autoformalize_orchestrator.build_autoformalize_mcp
    load_prompt = staticmethod(autoformalize_orchestrator.load_prompt)
    load_role_prompt = autoformalize_orchestrator.load_role_prompt
    stop_requested = staticmethod(autoformalize_orchestrator.stop_requested)
    spawn = autoformalize_spawn.spawn
    RepresentationReview = autoformalize_spec.RepresentationReview
    SemanticReview = autoformalize_spec.SemanticReview
    SourceDiagnosis = autoformalize_spec.SourceDiagnosis
    require_source_matches = autoformalize_spec.require_source_matches

    @lru_cache(maxsize=1)
    def _policy_hash(self) -> 'str':
        root = Path(__file__).parent
        files = (root / "core/representation.py", root / "core/spec.py",
                 Path(__file__),
                 root / "prompts/autoformalize/REPRESENTATION_REVIEW.md",
                 root / "prompts/AUTOFORMALIZE_REPRESENTATION_REVIEW_TOOLS.md",
                 root / "prompts/autoformalize/SOURCE_REPAIR.md")
        return self._state().digest({path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files})

    def current_representation_review(self, state: 'dict', task_id: 'str') -> 'dict | None':
        return _representation_core.current_representation_review(self, state, task_id)

    async def representation_review_turn(self, agent, roster, paths, task_id: 'str',
                                         *, interrupt_event: 'asyncio.Event | None' = None) -> 'dict':
        """One fresh review context using existing workers, worktrees and telemetry."""
        from . import artifacts as review_artifacts
        from . import worktree as review_worktree
        review_preamble = autoformalize_orchestrator._preamble
        review_build_autoformalize_mcp = autoformalize_orchestrator.build_autoformalize_mcp
        review_stop_requested = autoformalize_orchestrator.stop_requested
        _agent_runtime_env = autoformalize_runtime._agent_runtime_env
        _formal_worktree = autoformalize_runtime._formal_worktree
        review_spawn = autoformalize_spawn.spawn

        if review_stop_requested(paths.project_root):
            return {"status": "stopped"}
        claim = self.claim_representation_review(paths.forum, task_id, agent.name)
        if claim["status"] != "claimed":
            return claim
        record = claim["review"]
        error = ""
        interrupted = False
        try:
            state = self._state().load_state(paths.forum)
            current = self.representation_review_input(state, task_id)
            if not current or current["input_sha256"] != record["input_sha256"]:
                return {"status": "stale"}
            tree = _formal_worktree(paths.project_root, agent.name)
            review_worktree.link_runtime_state(tree, paths.project_root)
            review_worktree.symlink_lake_cache(tree, paths.project_root)
            contract = state["formalization"]["contract"]
            material = {"input": record["input"], "main_sha": record["main_sha"],
                        "declarations": {name: contract["targets"][name] for name in record["input"]["targets"]},
                        "repairs": {key: state["source_repairs"][key] for key in record["input"]["repairs"]},
                        "source_diagnosis": record.get("source_diagnosis")}
            artifact = review_artifacts.store_text(paths.project_root / ".unity" / "artifacts",
                json.dumps(material, sort_keys=True), kind="autoformalize_representation_review",
                producer="Unity", source=record["input_sha256"])
            prompt_dir = Path(__file__).parent / "prompts"
            system = (review_preamble(agent, roster, icrl_enabled=False)
                      + "\n" + (prompt_dir / "autoformalize/REPRESENTATION_REVIEW.md").read_text()
                      + "\n" + (prompt_dir / "AUTOFORMALIZE_REPRESENTATION_REVIEW_TOOLS.md").read_text())
            env = _agent_runtime_env(paths, state, agent.name, task_id=task_id)
            env["UNITY_AUTOFORMALIZE_PROFILE"] = "representation_review"
            result = await review_spawn(agent, system,
                f"Review task {task_id}, input {record['input_sha256']}. Exact review artifact: {artifact['artifact_id']}. "
                "Read it with artifact_read. Your own worktree can contain unrelated private work; preserve it. "
                "Inspect the bound accepted revision, not your worktree's current files. Submit the structured review.",
                tree, review_build_autoformalize_mcp(paths, "representation_review"),
                interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
                mcp_profile="autoformalize", log_context={"command": "autoformalize", "run_id": state.get("run_id"),
                    "phase": "formalizing", "role": "representation_review", "task_id": task_id,
                    "input_sha256": record["input_sha256"]})
            if isinstance(result, BaseException):
                error = f"{type(result).__name__}: {result}"
        except asyncio.CancelledError:
            error = "representation review interrupted"
            interrupted = True
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            record = self.finish_representation_attempt(paths.forum, record["input_sha256"], agent.name,
                [row.name for row in roster.agents], error,
                interrupted=interrupted or bool(interrupt_event and interrupt_event.is_set()))
        return {"status": "attempted", "review": record, "error": error}

    def completion_report(self, state: 'dict', *, accepted: 'bool' = True) -> 'dict':
        """Describe exact recorded coverage; accepted reports require valid gate evidence."""
        formal, snapshot, verdict, spec, coverage, repairs = _representation_core.report_data(
            self, self.autoformalize_state, state, accepted=accepted,
        )
        return deepcopy({
            "schema_version": 1, "pipeline": "autoformalize", "run_id": state.get("run_id"),
            "status": "accepted" if accepted else "incomplete", "phase": state.get("phase"),
            "original_source": state.get("input_source"),
            "scope_sha256": state.get("problem_sha256"),
            "formalization_revision": formal.get("revision"), "main_sha": formal.get("main_sha"),
            "contract_sha256": (formal.get("contract") or {}).get("sha256"),
            "scope": spec.get("scope", {}), "source_anchors": spec.get("anchors", []),
            "prerequisites": spec.get("prerequisites", []),
            "source_issues": list(state.get("source_issues", {}).values()),
            "source_repairs": repairs, "source_repairs_sha256": self.autoformalize_state.repair_digest(state),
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

    async def source_repair_turn(
        self, agent, roster, paths, issue_id: 'str', max_attempts: 'int | float',
        *, interrupt_event: 'asyncio.Event | None' = None,
    ) -> 'dict':
        """Atomically claim one issue and run exactly one outer repair attempt."""

        return await _representation_core.source_repair_turn(
            self, self.autoformalize_state, autoformalize_runtime, self.build_autoformalize_mcp, "autoformalize",
            agent, roster, paths, issue_id, max_attempts, interrupt_event=interrupt_event,
        )


autoformalize_representation = Representation()


class Runtime(_runtime_core.SourceRuntime):
    """Use Forum events to control Autoformalize workers during formalization. The command sets the
phase order."""

    inputs = autoformalize_spec
    reviews = autoformalize_representation
    __file__ = __file__
    shutil = shutil
    sys = sys
    artifacts = artifacts
    library = library
    contract = autoformalize_contract
    autoformalize_contract = contract
    jobs = autoformalize_jobs = autoformalize_workspace
    state = autoformalize_state
    autoformalize_state = state
    worktree = worktree
    autoformalize_files = autoformalize_spec
    autoformalize_representation = autoformalize_representation
    require_source_matches = autoformalize_spec.require_source_matches
    _preamble = autoformalize_orchestrator._preamble
    load_prompt = staticmethod(autoformalize_orchestrator.load_prompt)
    stop_requested = staticmethod(autoformalize_orchestrator.stop_requested)
    spawn = autoformalize_spawn.spawn

    @property
    def autoformalize_server(self):
        """Load the Forum server when the command needs it."""
        from .forum import autoformalize_server
        return autoformalize_server

    _console = Console()
    PIPELINE = "autoformalize"

    def configure_forum(self, paths, profile: 'str') -> 'None':
        self.autoformalize_server.configure(paths.forum, paths.project_root, profile)

    def forum_brief(self, paths, profile: 'str', author: 'str', task_id: 'str' = "") -> 'str':
        if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
            return ""
        self.configure_forum(paths, profile)
        try:
            return self.autoformalize_server.autoformalize_brief(author, task_id=task_id)
        except Exception:
            return ""

    async def _cancel(
        self, agent,
        task: 'asyncio.Task',
        interrupt: 'asyncio.Event',
        reason: 'str',
        project_root: 'Path | None' = None,
    ) -> 'None':
        return await _runtime_core._cancel(
            self, self.autoformalize_jobs, agent, task, interrupt, reason, project_root,
        )

    MAX_CHUNKING_DRAFT_BYTES = 4 * 1024 * 1024

    def _critic_repair_prompt(self, paths, state: 'dict', task_id: 'str', *, feedback: 'dict | None' = None) -> 'str':
        """Deliver exact historical semantic feedback independently of the bounded brief."""
        return _runtime_core._critic_repair_prompt(
            self, self.autoformalize_state, 'autoformalize', paths, state, task_id, feedback=feedback,
        )

    def _formal_launch_retry_key(self, state: 'dict', author: 'str', task_id: 'str', previous_task: 'str') -> 'str':
        """Retry preserved work only when its task, assignment, or accepted base changes."""
        return _runtime_core._formal_launch_retry_key(
            self.autoformalize_server, self.autoformalize_state, state, author, task_id, previous_task,
        )

    async def run_formalizing_runtime(self, roster, paths, mcp: 'dict', base_prompt: 'str') -> 'dict':
        """Start workers for available tasks. Use Forum events to check their submissions."""
        if self.stop_requested(paths.project_root):
            return self.autoformalize_state.load_state(paths.forum)
        self.configure_forum(paths, "formalizing")
        state = self.autoformalize_state.load_state(paths.forum)
        self.require_source_matches(paths, state)
        workers = FormalWorkers(
            self, "autoformalize", self.autoformalize_state, self.autoformalize_server, self.autoformalize_representation,
            roster, paths, mcp, base_prompt,
        )
        tasks = workers.tasks

        def collect_finished() -> 'None':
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
                except Exception as exc:
                    self._console.print(f"[red]worker {name} failed: {exc!r}[/red]")
                workers.finish_worker(name, result, ended_normally)

        return await workers.run_round(collect_finished, self.autoformalize_jobs)

    def checkpoint_replan_worktrees(self, paths, assignments: 'dict', affected: 'set[str]') -> 'dict':
        """Preserve known obsolete work by commit/ref before a controller may refresh it."""
        return _runtime_core.checkpoint_replan_worktrees(
            self, self.autoformalize_server, 'autoformalize', paths, assignments, affected,
        )

    def refresh_replanned_worktrees(self, paths, assignments: 'dict', state: 'dict') -> 'dict':
        """Refresh only stopped, explicitly known assignments whose task revision changed."""
        return _runtime_core.refresh_replanned_worktrees(
            self, self.autoformalize_server, self.autoformalize_state, paths, assignments, state,
        )


autoformalize_runtime = Runtime()


autoformalize_jobs = autoformalize_workspace
autoformalize_paths = autoformalize_spec.autoformalize_paths
require_source_matches = autoformalize_spec.require_source_matches
snapshot_sources = autoformalize_spec.snapshot_sources
build_autoformalize_mcp = autoformalize_orchestrator.build_autoformalize_mcp
dispatch = autoformalize_orchestrator.dispatch
load_prompt = autoformalize_orchestrator.load_prompt
mark_done = autoformalize_orchestrator.mark_done
mark_phase = autoformalize_orchestrator.mark_phase
resume_point = autoformalize_orchestrator.resume_point
stop_requested = autoformalize_orchestrator.stop_requested
configure_forum = autoformalize_runtime.configure_forum
forum_brief = autoformalize_runtime.forum_brief
recover_interrupted_formal_merges = autoformalize_runtime.recover_interrupted_formal_merges
run_formalizing_runtime = autoformalize_runtime.run_formalizing_runtime
write_formalization_plan = autoformalize_runtime.write_formalization_plan
_merge_lock = autoformalize_runtime._merge_lock
refresh_replanned_worktrees = autoformalize_runtime.refresh_replanned_worktrees
run_source_repairs = autoformalize_representation.run_source_repairs
persist_report = autoformalize_representation.persist_report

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
    from . import artifacts
    chunking_workspace = autoformalize_orchestrator.chunking_workspace
    store_bytes = autoformalize_spec.store_bytes
    read_chunking_draft = autoformalize_runtime.read_chunking_draft
    prepare_chunking_draft = autoformalize_runtime.prepare_chunking_draft
    seed_chunking_draft = autoformalize_runtime.seed_chunking_draft
    chunking_diagnostic = autoformalize_runtime.chunking_diagnostic
    return await _command_core._chunk_source(
        _hooks, artifacts, chunking_workspace, store_bytes, read_chunking_draft, prepare_chunking_draft,
        seed_chunking_draft, chunking_diagnostic, autoformalize_contract, autoformalize_state, 'autoformalize', roster,
        paths, max_attempts,
    )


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
