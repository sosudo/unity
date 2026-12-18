"""Complete the selected Lean declarations and check the original project requirements."""

import asyncio
import copy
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
import tarfile
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Iterator, TypedDict

import asyncclick as click
from pydantic import Field
from rich.console import Console

from . import artifacts, library
from . import orchestrator as _shared_orchestrator
from . import worktree as _shared
from .config import Agent, load_paths, load_roster
from .core import command as _command_core
from .core import contract as _contract_core
from .core import delta as _delta_core
from .core import project as _project_core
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


class PlanValidationError(spec.PlanValidationError):
    """Report an error in the formalize plan."""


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
    """Check the Formalize input, task plans, file reservations and review data."""

    PIPELINE = "formalize"
    artifacts = artifacts
    spec = spec
    _digest = staticmethod(spec._digest)
    _source_files = staticmethod(spec._source_files)
    scope_bytes = staticmethod(spec.scope_bytes)
    PlanValidationError = PlanValidationError
    RequirementReview = RequirementReview
    RepairReview = RepairReview
    SemanticReview = SemanticReview
    RepresentationRepairRequest = RepresentationRepairRequest
    RepresentationReview = RepresentationReview
    SourceDiagnosis = SourceDiagnosis
    _validator = spec.SpecValidator("formalize", PlanValidationError)
    _refs = _validator._refs
    _object = _validator._object
    normalize_requirements = _validator.normalize_requirements
    normalize_spec = _validator.normalize_spec
    normalize_outputs = _validator.normalize_outputs
    normalize_informal_nodes = _validator.normalize_informal_nodes

    def reserve_files(self, forum_dir: 'Path', author: 'str', task_id: 'str', paths: 'list[str]',
                      *, share_with: 'list[str] | None' = None) -> 'dict':
        """Reserve files in the formalize task record."""
        formalize_scope = formalize_project

        return self.spec.reserve_files(
            formalize_state, formalize_scope, forum_dir, author, task_id, paths, share_with=share_with,
        )

    def validate_candidate_files(self, state: 'dict', candidate: 'dict', *, changed_paths: 'list[str] | None' = None,
                                 deleted_paths: 'list[str] | None' = None) -> 'list[dict]':
        """Check the files that the formalize candidate changes or deletes."""
        formalize_scope = formalize_project

        return self.spec.validate_candidate_files(
            formalize_state, formalize_scope, "Formalize", state, candidate,
            changed_paths=changed_paths, deleted_paths=deleted_paths,
        )

    def formalize_paths(self, paths):
        """Isolate formalize coordination while preserving the source tree."""
        return replace(paths, forum=paths.unity / "forum" / "formalize")

    def require_source_matches(self, paths, state: 'dict') -> 'None':
        """Input edits need a fresh run, not more attempts at an obsolete source."""
        return self.spec.require_source_matches(self, 'formalize', paths, state)


formalize_spec = Spec()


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
    """Store Formalize tasks, proposed changes and review decisions. Use a lock for each transaction."""

    PIPELINE = "formalize"
    time = time
    uuid = uuid
    RepresentationRepairRequest = formalize_spec.RepresentationRepairRequest
    SemanticReview = formalize_spec.SemanticReview
    digest = staticmethod(formalize_spec.digest)
    informal_interpretation_hash = staticmethod(formalize_spec.informal_interpretation_hash)
    normalize_informal_nodes = formalize_spec.normalize_informal_nodes
    normalize_outputs = formalize_spec.normalize_outputs
    normalize_requirements = formalize_spec.normalize_requirements
    normalize_spec = formalize_spec.normalize_spec
    task_spec_hash = staticmethod(formalize_spec.task_spec_hash)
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
        return formalize_representation.source_diagnosis_current

    def _queue_representation_review_import(self):
        """Load the function that requests a representation review."""
        return formalize_representation.queue_representation_review

    def _current_representation_review_import(self):
        """Get the function that reads the current representation review."""
        return formalize_representation.current_representation_review

    def _adopted_output_records_import(self):
        """Get the function that lists adopted outputs."""
        return formalize_contract.adopted_output_records

    def _policy_hash_import(self):
        """Get the function that calculates the verification policy hash."""
        return formalize_contract.policy_hash

    SCHEMA_VERSION = 7
    PHASES = {"chunking", "formalizing", "critic", "complete"}
    STRATEGY_PHASES = {"formalizing"}
    STRATEGY_STATUSES = {"registered", "claimed", "paused", "incorrect", "succeeded", "cancelled"}
    FORMAL_STATUSES = {"waiting", "active", "review", "approval_pending", "accepted"}
    _ACTIVE_STRATEGIES = {"registered", "claimed", "paused"}
    _FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
    _ARTIFACT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

    def state_path(self, forum_dir: 'Path') -> 'Path':
        return Path(forum_dir) / "formalize-state.json"

    def _default_state(self) -> 'dict':
        return _state_core._default_state(self, 'formalize')

    _read_unlocked = _state_core._read_unlocked

    def load_state(self, forum_dir: 'Path') -> 'dict':
        return self._read_unlocked(Path(forum_dir))

    report_source_issue = _state_core.report_source_issue

    def ready_source_issues(self, state: 'dict') -> 'list[dict]':
        source_diagnosis_current = formalize_representation.source_diagnosis_current
        return _state_core.ready_source_issues(source_diagnosis_current, state)

    finish_source_repair_attempt = _state_core.finish_source_repair_attempt
    submit_source_repair = _state_core.submit_source_repair

    def initialize_source(self, forum_dir: 'Path', problem_sha256: 'str', main_sha: 'str',
                          source: 'dict', *, reset: 'bool' = False, project_baseline: 'dict | None' = None) -> 'dict':
        """Bind supplied documents and start at chunking, without an English review gate."""
        return _state_core.initialize_source(
            self, 'formalize', forum_dir, problem_sha256, main_sha, source, reset=reset,
            project_baseline=project_baseline,
        )

    register_strategy = _state_core.register_strategy
    claim_strategy = _state_core.claim_strategy
    assist_strategy = _state_core.assist_strategy
    release_strategy = _state_core.release_strategy

    def _invalidate_informal_tasks(self, state: 'dict', seeds: 'set[str]', *, reason: 'str') -> 'set[str]':
        """Invalidate representations, including actual kernel meaning dependencies."""
        invalidate_bindings = formalize_contract.invalidate_bindings
        return _state_core._invalidate_informal_tasks(self, invalidate_bindings, state, seeds, reason=reason)

    def _baseline_matches_import(self):
        """Get the function that checks the original project baseline."""
        return formalize_contract._baseline_matches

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
        output_manifest_blockers = formalize_contract.output_manifest_blockers
        prerequisite_blockers = formalize_contract.prerequisite_blockers
        return _state_core.submission_blockers(
            output_manifest_blockers, prerequisite_blockers, state, task_id, stage, outputs=outputs,
        )

    _manifest_repair_context = _state_core._manifest_repair_context

    def reconcile_rejected_representations(self, forum_dir: 'Path') -> 'dict':
        """Controller-only recovery of persisted rejection; no proof or review rerun."""
        current_representation_review = formalize_representation.current_representation_review
        return _state_core.reconcile_rejected_representations(self, current_representation_review, forum_dir)

    task_ready = _state_core.task_ready

    def _attempt_progress(self, state: 'dict', author: 'str', task_id: 'str') -> 'str':
        reservations = formalize_spec.reservations
        representation_snapshot = formalize_representation.snapshot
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
        formalize_files = formalize_spec
        return _state_core.submit_formal_candidate(
            self, formalize_files, 'formalize',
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
            self, forum_dir, candidate_id, project=True, success=success,
            main_sha=main_sha, error=error, build=build, verification=verification,
            proposed_contract=proposed_contract, failure_kind=failure_kind, failure_main_sha=failure_main_sha,
            blockers=blockers, failure_context=failure_context,
        )

    def _validate_snapshot_binding(self, state: 'dict', report: 'dict', *, require_passed: 'bool') -> 'None':
        """Check the review against the original project and the current declarations."""
        policy_hash = formalize_contract.policy_hash
        representation_snapshot = formalize_representation.snapshot
        return _state_core._validate_snapshot(
            self, policy_hash, representation_snapshot, state, report,
            require_passed=require_passed, project=True,
        )

    def record_review_snapshot(self, forum_dir: 'Path', report: 'dict') -> 'dict':
        """Record controller checks; this internal API is not exposed to workers via MCP."""
        return _state_core.project_record_review_snapshot(self, forum_dir, report)

    submit_critic_verdict = _state_core.submit_critic_verdict
    critic_feedback_for_task = _state_core.critic_feedback_for_task


formalize_state = State()


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


class CacheUnavailable(workspace.CacheUnavailable):
    """Report a failure to store the formalize import data."""


class Workspace(workspace.Workspace):
    """Run project jobs and inspect the Lean workspace for Formalize."""

    PIPELINE = "formalize"
    __file__ = __file__
    subprocess = subprocess
    workspace = workspace
    _checked_files = staticmethod(workspace._checked_files)
    _directory = staticmethod(workspace._directory)
    _read = staticmethod(workspace._read)
    _report = staticmethod(workspace._report)
    _write = staticmethod(workspace._write)
    compiled_identity = staticmethod(workspace.compiled_identity)
    compiled_receipt_current = staticmethod(workspace.compiled_receipt_current)
    lookup = staticmethod(workspace.lookup)
    JobCancelled = JobCancelled
    CacheUnavailable = CacheUnavailable

    _cancellation: 'ContextVar[Event | None]' = ContextVar("formalize_job_cancellation", default=None)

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
        """Save the formalize report if the input hashes agree."""
        return self.workspace.publish("formalize", CacheUnavailable, root, key, report, before)

    def compiled_receipt(self, root: 'Path', identity: 'dict | None') -> 'dict | None':
        """Store the list of compiled inputs for formalize."""
        return self.workspace.compiled_receipt("formalize", root, identity)

    def _executable(self, root: 'Path', *, timings: 'dict | None' = None) -> 'Path':
        """Get the native inspector for the local Lean source file."""
        return self.executable(
            root, Path(__file__).with_name("formalize_workspace.lean"), name="workspace",
            link_args=("-lLake",), timings=timings,
        )

    def discover(self, root: 'Path', files: 'list[str]', *, executable: 'Path | None' = None) -> 'dict':
        """Use the Lake configuration to map Lean files to module names."""
        root = Path(root).resolve()
        files = self._checked_files(root, files) if files != ["--layout-only"] else files
        executable = executable if executable is not None else self._executable(root)
        return self.workspace.discover(self._run, root, files, executable, report_reader=self._report)

    def read_imports(self, root: 'Path', files: 'list[str]', *, executable: 'Path | None' = None) -> 'dict[str, list[str]]':
        """Read direct imports without elaboration. Lean adds Init unless the header has prelude."""
        root = Path(root).resolve()
        files = self._checked_files(root, files)
        if not files:
            return {}
        executable = executable if executable is not None else self._executable(root)
        return self.workspace.read_imports(self._run, self._report, root, files, executable)


formalize_workspace = Workspace()


class ContractEnvironmentError(ValueError):
    """Dependency inspection failed; another chunking attempt cannot repair it."""


class ContractInspectionError(ValueError):
    """Kernel diagnostic with exact failed witness names, not parsed prose."""

    def __init__(self, message: 'str', declaration_errors: 'list[dict] | None' = None,
                 project_declarations: 'list[dict] | None' = None):
        super().__init__(message)
        self.declaration_errors = declaration_errors or []
        self.project_declarations = project_declarations or []


class Contract(_contract_core.ProjectContract):
    """Check declarations against the formal specification.

    The critic checks the meaning of the specification. Use trusted Lean tools
    and dependencies. These checks do not restrict input or output in Lean.
    """

    uuid = uuid
    json = json
    inputs = formalize_spec
    PIPELINE = "formalize"
    __file__ = __file__
    inspector = Path(__file__).with_name("formalize_contract.lean")
    artifacts = artifacts
    formalize_cache = formalize_workspace
    jobs = formalize_jobs = formalize_workspace
    formalize_native = formalize_workspace
    formalize_workspace = formalize_workspace
    library_declarations = staticmethod(formalize_spec.library_declarations)
    normalize_outputs = formalize_spec.normalize_outputs
    normalize_requirements = formalize_spec.normalize_requirements
    normalize_spec = formalize_spec.normalize_spec
    task_spec_hash = staticmethod(formalize_spec.task_spec_hash)
    _editable_modules = staticmethod(_contract_core._editable_modules)
    _verification_modules = staticmethod(_contract_core._verification_modules)
    ContractEnvironmentError = ContractEnvironmentError
    ContractInspectionError = ContractInspectionError

    def _load_pipeline_delta(self):
        """Get the checks for changes to the original project."""

        return formalize_delta

    def _load_project_api(self):
        """Get the checks for the original project."""

        return formalize_project

    AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
    _EXCLUDED = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
    _CONFIGS = {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}

    def policy_hash(self) -> 'str':
        """Bind reuse to the current formalize checking implementation."""
        directory = Path(__file__).parent
        policy = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in (
            "formalize.py", "formalize_contract.lean", "formalize_workspace.lean", "core/contract.py",
            "core/spec.py", "core/runtime.py", "core/state.py", "core/workspace.py", "core/project.py",
            "core/delta.py",
        )}
        return self.digest(policy)

    def scoped_layout(self, root: 'Path', layout: 'dict', baseline: 'dict | None') -> 'dict':
        """Apply only controller-sealed scope; keep full ownership discoverable."""
        if baseline and baseline.get("project_scope") == "changes":
            return formalize_delta.apply(root, layout, baseline)
        if not baseline or "verification_scope" not in baseline:
            return layout
        formalize_scope = formalize_project
        return formalize_scope.apply(root, layout, baseline["verification_scope"])

    def project_verification(self, root: 'Path', baseline: 'dict', *, tasks: 'list[dict] | None' = None) -> 'dict | None':
        """Current controller-derived coverage, never an agent's coverage claim."""
        if baseline.get("project_scope") == "changes":
            layout = self.workspace_layout(root)
            if tasks:
                layout = formalize_delta.apply(root, layout, baseline, tasks=tasks)
            else:
                layout = self.scoped_layout(root, layout, baseline)
            verified = self._verification_modules(layout)
            return {"mode": "changes", "policy": "changes-v1", "inspection_policy": 2,
                    "baseline_sha256": baseline["sha256"],
                    "verification_modules": dict(verified),
                    "byte_only_modules": {path: module for path, module in layout["modules"].items()
                                          if path not in verified},
                    "contexts": sorted(set(verified.values())), "normal_default_build": True}
        return _contract_core.project_coverage(self, root, baseline)

    def build_sources(self, root: 'Path', *, full: 'bool' = False, layout: 'dict | None' = None,
                      task_id: 'str' = "contract", timings: 'dict | None' = None,
                      baseline: 'dict | None' = None, tasks: 'list[dict] | None' = None) -> 'dict':
        return _contract_core.project_build_sources(
            self, self.formalize_jobs, 'formalize', root, full=full, layout=layout, task_id=task_id,
            timings=timings, baseline=baseline, tasks=tasks,
        )

    def freeze_formal_contract(self, paths, dag: 'dict') -> 'dict':
        """The legacy scaffold freezer must not replace an existing project."""
        raise ValueError("formalize requires a version-3 source plan and existing-project baseline; "
                         "scaffold creation/checkpointing is not supported")

    def _baseline_matches(self, state: 'dict', contract: 'dict') -> 'bool':
        """Bind the accepted contract to the originally captured project context.

    Scope binding may add a one-time selected-target interpretation to the
    baseline, but may never silently capture a new original project.
    """

        original = state.get("project_baseline") or {}
        bound = contract.get("project_baseline") or {}
        if original.get("version") == 2 or bound.get("version") == 2:
            return (formalize_project.baseline_is_valid(original)
                    and formalize_project.baseline_is_valid(bound)
                    and bound.get("scope", {}).get("bound") is True
                    and contract.get("inspection_policy") == 2
                    and formalize_delta.baseline_matches(original, bound))
        return _contract_core.baseline_matches(formalize_project, original, bound)

    def _project_context_issues(self, root: 'Path', contract: 'dict', actual_tasks: 'list[dict]', *,
                                completed: 'set[str]', final: 'bool') -> 'list[str]':
        """Preserve unrelated existing code while allowing scoped proof progress."""

        return _contract_core._project_context_issues(
            self, formalize_project, root, contract, actual_tasks, completed=completed, final=final,
        )

    def prepare_source_contract(self, paths, dag: 'dict', *, state: 'dict | None' = None,
                                environment: 'dict | None' = None, main_sha: 'str | None' = None) -> 'dict':
        """Pin an informal plan without generating, building, or inspecting Lean.

    A plan records obligations, not trusted declarations. Only successful exact
    candidate checks can extend ``bindings`` and ``targets`` later.
    """

        state = formalize_state.load_state(paths.forum) if state is None else state
        source = formalize_state.formal_source(state)
        if (not source or dag.get("solution_candidate") != source["candidate_id"]
                or dag.get("solution_sha256") != source["sha256"]):
            raise ValueError("informal plan must target the current supplied-source snapshot")
        chunks = dag["chunks"]
        requirements = self.normalize_requirements(dag["requirements"], chunks,
                                             {row["ref_id"] for row in source["source_refs"]})
        spec = self.normalize_spec(dag.get("spec"), source=source, requirements=requirements,
                              tasks=chunks, allow_unresolved=True)
        previous_contract = state.get("formalization", {}).get("contract") or {}
        baseline = state.get("project_baseline") or {}
        return _contract_core.prepare_project_contract(
            self, formalize_project, "formalize", paths, dag, state, source, chunks, requirements,
            spec, previous_contract, baseline, environment, main_sha,
        )

    def snapshot_is_current(self, paths, state: 'dict', snapshot: 'dict', *, require_complete: 'bool' = True) -> 'bool':
        """Check the review snapshot against the current project."""

        source_matches = formalize_spec.source_matches
        representation_snapshot = formalize_representation.snapshot
        repair_digest = formalize_state.repair_digest
        return _contract_core.snapshot_is_current(
            self, self.formalize_cache, source_matches, representation_snapshot, repair_digest,
            paths, state, snapshot, require_complete=require_complete, project_api=formalize_project,
        )

    def verify_final_project(self, paths, state: 'dict') -> 'dict':
        """Verify the final project and save the evidence for review."""

        source_matches = formalize_spec.source_matches
        representation_snapshot = formalize_representation.snapshot
        interface_available = formalize_state.interface_available
        repair_digest = formalize_state.repair_digest
        return _contract_core._verify_final_project(
            self, self, self.formalize_cache, source_matches, representation_snapshot,
            interface_available, repair_digest, "formalize", paths, state, project_api=formalize_project,
        )


formalize_contract = Contract()


class Project(_project_core.Project):
    """Record the original Formalize project. Check the selected modules and the permitted files."""

    jobs = formalize_workspace
    subprocess = subprocess
    _core = _project_core
    _RUNTIME = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
    _KINDS = {"theorem", "def", "opaque", "inductive", "constructor", "recursor", "quot", "axiom"}

    def capture_baseline(self, root: 'Path', target_scope: 'str' = "All", inspection: 'dict | None' = None,
                         *, project_scope: 'str' = "all") -> 'dict':
        """Build and freeze a clean, existing project before the dispatch of an agent.

    The optional native receipt is an internal hook for tests and reuse. It is
    never a tool argument from an agent. The native build and environment checks still run.
    """
        contract = formalize_contract
        if project_scope == "changes":
            if inspection is not None:
                raise ValueError("change-focused baselines do not accept a whole-project inventory")
            return formalize_delta.capture(root, target_scope)
        return self._core.capture_baseline(self, root, target_scope, inspection, project_scope=project_scope,
                                      contract=contract, scope_module=self)

    def baseline_errors(self, baseline: 'dict') -> 'list[str]':
        """Give the list of problems in a baseline. An empty list means no problem."""
        if isinstance(baseline, dict) and baseline.get("version") == 2:
            return formalize_delta.errors(baseline)
        return self._core.baseline_errors(self, baseline, scope_module=self)

    def require_pinned_inputs(self, root: 'Path', baseline: 'dict', *, allowed_new_paths=()) -> 'None':
        """Do a read-only check of a trusted project snapshot before Lake runs.

    Examine the configuration bytes before the dependency manifest is read.
    Examine the dependency sources before Lake configuration or elaboration runs.
    This is a preservation check. It is not a sandbox for hostile Lean code.
    """
        contract = formalize_contract
        root, allowed, writable = self._core.require_pinned_inputs(self, root, baseline,
                                                              allowed_new_paths=allowed_new_paths,
                                                              contract=contract, scope_module=self)
        if baseline.get("version") == 2:
            self._core.require_no_new_inputs(contract, root, baseline, allowed)
            formalize_delta.require_source_edits(root, baseline, allowed_new_paths=writable)

    def bind_scope(self, baseline: 'dict', dag: 'dict', *, root: 'Path | None' = None) -> 'dict':
        """Bind a natural-language scope to the exact existing names in the plan. Do this one time.

    The binding gives completion rights only to holes that existed before.
    The independent critic still decides if those names agree with the words of the user.
    """
        errors = self.baseline_errors(baseline)
        if errors:
            raise ValueError("; ".join(errors))
        if baseline.get("version") == 2:
            return formalize_delta.bind_scope(root, baseline, dag)
        return self._core.bind_scope(self, baseline, dag)

    def validate_baseline(self, root: 'Path', baseline: 'dict', inspection: 'dict | None' = None, *,
                          final: 'bool' = False, allowed_new_paths=(), allowed_incomplete_declarations=(),
                          claimed_declarations=None, allowed_incomplete_files=None) -> 'list[str]':
        """Examine the preservation of the original project. Do not change the sources or the Git state.

    The caller builds fresh inputs before the inspection. The approved new paths
    and placeholder names must come from manifests that the controller validated.
    They must not come from unchecked text.
    """
        contract = formalize_contract
        errors = self.baseline_errors(baseline)
        if errors:
            return errors
        root = Path(root).resolve()
        if baseline.get("version") == 2:
            return formalize_delta.validate(root, baseline, inspection, final=final,
                allowed_new_paths=allowed_new_paths,
                allowed_incomplete_declarations=allowed_incomplete_declarations,
                claimed_declarations=claimed_declarations, allowed_incomplete_files=allowed_incomplete_files)
        return self._core.validate_baseline(self, root, baseline, inspection, errors, final=final,
                                       allowed_new_paths=allowed_new_paths,
                                       allowed_incomplete_declarations=allowed_incomplete_declarations,
                                       allowed_incomplete_files=allowed_incomplete_files,
                                       contract=contract, scope_module=self)

    def mode(self, baseline: 'dict | None') -> 'str':
        """Give the scope mode of a baseline.

    An older baseline is an all-project baseline. A policy that is present but
    not valid causes ValueError. It never gives a lower mode.
    """
        if self._core.changes_requested(baseline):
            issues = formalize_delta.baseline_errors(baseline)
            if issues:
                raise ValueError("; ".join(issues))
            return "changes"
        return self._core.mode(self, baseline)

    def require_writable_paths(self, baseline: 'dict', paths) -> 'None':
        """Do a pure check before application: a manifest cannot unfreeze an existing auxiliary file.

    New paths still need native ownership by a selected library after application.
    This fast check does not make ownership from directory prefixes.
    """
        return self._core.require_writable_paths(self, baseline, paths)


formalize_project = Project()


class Delta(_delta_core.Delta):
    """Compare changes with the original Git revision for Formalize. Check each module in its own
import environment."""

    project = formalize_project
    contract = formalize_contract
    subprocess = subprocess
    tarfile = tarfile
    tempfile = tempfile
    _core = _delta_core
    POLICY = "changes-v1"

    def errors(self, baseline: 'dict') -> 'list[str]':
        """Give the list of problems in a change-focused baseline. An empty list means no problem."""
        project = formalize_project
        return self._core.errors(self, baseline, project=project)

    def baseline_origin_matches(self, original: 'dict', bound: 'dict') -> 'bool':
        """Tell if a bound baseline comes from the original baseline without other changes."""
        return self._core.baseline_origin_matches(self, original, bound)

    baseline_matches = baseline_origin_matches
    baseline_errors = errors

    def capture(self, root: 'Path', target_scope: 'str') -> 'dict':
        """Build and seal a change-focused baseline of a clean project."""
        contract = formalize_contract
        project = formalize_project
        formalize_scope = formalize_project
        return self._core.capture(self, root, target_scope, contract=contract, project=project, scope_module=formalize_scope)

    def verification_modules(self, root: 'Path', baseline: 'dict', layout: 'dict', tasks=None) -> 'dict':
        """Give the exact changed and new modules and the modules that import them.

    The result does not include sibling modules.
    """
        contract = formalize_contract
        formalize_scope = formalize_project
        return self._core.verification_modules(root, baseline, layout, tasks, contract=contract, scope_module=formalize_scope)

    def original_context(self, root: 'Path', baseline: 'dict', module: 'str') -> 'dict':
        """Inspect only the immutable Git sources. Use separate root build artifacts."""
        contract = formalize_contract
        project = formalize_project
        return self._core.original_context(self, root, baseline, module, contract=contract, project=project,
                                      cache_name="formalize-original-contexts")


formalize_delta = Delta()


class _UnsuccessfulTurnError(RuntimeError):
    """A terminal session failure, not a transient transport exception to retry."""


class _CompletionCallbackError(Exception):
    """Keep controller failures out of the backend's transient API retry loop."""

    def __init__(self, error: Exception):
        self.error = error
        super().__init__(str(error))


class Spawn(_spawn_core.FormalSpawn):
    """Start Formalize agents with separate process environments. Give each agent only its own
credentials."""

    json = json
    PIPELINE = "formalize"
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
        return formalize_orchestrator.claude_worktree_options

    _console = Console()
    CompletionCallback = Callable[[str | None], Awaitable[str | None]]

    # ── env (per-agent, never global) ──────────────────────────────────────────────

    _FORMALIZE_MCP_ENV_KEYS = (
        "PATH",
        "UNITY_REAL_LAKE",
        "UNITY_FORMALIZE_PROJECT_ROOT",
        "UNITY_FORMALIZE_TASK_ID",
        "UNITY_FORMALIZE_PROFILE",
        "UNITY_FORMALIZE_DRAFT_PATH",
        "UNITY_AGENT_NAME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "UV_TOOL_DIR",
        "UV_TOOL_BIN_DIR",
        "LAKE_CACHE_DIR",
    )

    _FORMALIZE_UVX_ENV_KEYS = (
        "PATH", "TMPDIR", "TMP", "TEMP", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR",
    )

    def formalize_mcp_with_runtime_env(
        self, servers: dict, environ: Mapping[str, str],
    ) -> dict:
        """Bind formalize's local services to a worker's non-secret runtime.

    Stdio SDKs may inherit the guarded PATH without its companion variables.
    They also omit UV_TOOL_DIR, causing uvx to write to the read-only global
    tools install. Explicitly forward worker scratch paths to both uvx services.
    Never forward the whole worker environment (which contains credentials) or
    alter shared mappings; retain each service's explicitly configured keys.
    """
        return _spawn_core.formal_mcp_with_runtime_env(
            self._FORMALIZE_MCP_ENV_KEYS, self._FORMALIZE_UVX_ENV_KEYS, servers, environ,
        )

    # Audited names from FORMALIZE_{LEAN,AXLE,ARISTOTLE}_TOOLS.md. A newly installed
    # service tool is not automatically authorized. Forum names come from its actual
    # phase registration below, rather than a second copy of that contract.
    _FORMALIZE_LEAN_INSPECTION_TOOLS = (
        "lean_goal", "lean_term_goal", "lean_diagnostic_messages", "lean_file_outline",
        "lean_hover_info", "lean_completions", "lean_declaration_file", "lean_references",
        "lean_local_search", "lean_leansearch", "lean_loogle", "lean_leanfinder",
        "lean_state_search", "lean_hammer_premise", "lean_code_actions", "lean_run_code",
        "lean_verify", "lean_minimal_hypotheses", "lean_profile_proof", "lean_get_widgets",
        "lean_get_widget_source",
    )
    _FORMALIZE_AXLE_INSPECTION_TOOLS = (
        "check", "verify_proof", "highlight", "extract_decls", "list_environments",
        "read_share_url", "read_docs",
    )
    _FORMALIZE_AXLE_PROOF_TOOLS = (
        "repair_proofs", "simplify_theorems", "disprove", "merge", "rename", "normalize",
        "theorem2lemma", "theorem2sorry", "have2lemma", "have2sorry", "sorry2lemma",
        "share_url",
    )
    _FORMALIZE_ARISTOTLE_INSPECTION_TOOLS = (
        "aristotle_status", "aristotle_wait", "aristotle_list",
    )

    def _formalize_codex_tool_policy(self, mcp_servers: dict, phase: str) -> dict[str, tuple[str, ...]]:
        """Authorize only this phase's existing public tools on known transports.

    Codex MCP approval is independent of shell approval_policy. Preapproval here
    is scoped to the pipeline API already delegated to this worker, not to an
    arbitrary server or any tools it might advertise in a future release.
    """
        from .forum.formalize_server import PROFILE_TOOLS

        if phase not in PROFILE_TOOLS:
            raise ValueError(f"unknown formalize MCP phase {phase!r}")
        catalogs = {
            "unity-forum": tuple(tool.__name__ for tool in PROFILE_TOOLS[phase]),
            "lean-lsp": self._FORMALIZE_LEAN_INSPECTION_TOOLS
                + (("lean_multi_attempt",) if phase == "formalizing" else ()),
            "axle": self._FORMALIZE_AXLE_INSPECTION_TOOLS
                + (self._FORMALIZE_AXLE_PROOF_TOOLS if phase == "formalizing" else ()),
            "aristotle": self._FORMALIZE_ARISTOTLE_INSPECTION_TOOLS
                + (("aristotle_submit", "aristotle_result", "aristotle_cancel")
                   if phase == "formalizing" else ()),
        }
        # lean_build is intentionally not authorized: workers must not initiate the
        # controller's project-wide build through either native MCP or the bridge.
        transports = {
            "lean-lsp": ("uvx", ["lean-lsp-mcp"]),
            "axle": ("uvx", ["--from", "axiom-axle-mcp", "axle-mcp-server"]),
            "aristotle": (sys.executable, ["-m", "unity.aristotle"]),
        }
        result = {}
        for name, cfg in mcp_servers.items():
            if name not in catalogs or cfg.get("url"):
                raise ValueError(f"unrecognized formalize MCP transport {name!r}")
            args = cfg.get("args", [])
            if name == "unity-forum":
                trusted = (
                    cfg.get("command") == sys.executable
                    and isinstance(args, list) and len(args) == 8
                    and args[:3] == ["-m", "unity.forum.formalize_server", "--forum-dir"]
                    and args[4] == "--project-root" and args[6:] == ["--profile", phase]
                )
            else:
                command, expected_args = transports[name]
                trusted = cfg.get("command") == command and args == expected_args
            if not trusted:
                raise ValueError(f"unexpected formalize MCP command/profile for {name!r}")
            allowed = catalogs[name]
            if "enabled_tools" in cfg:
                allowed = tuple(tool for tool in allowed if tool in cfg["enabled_tools"])
            disabled = cfg.get("disabled_tools", ())
            result[name] = tuple(tool for tool in allowed if tool not in disabled)
        return result

    def _formalize_codex_policy_overrides(
        self, policy: dict[str, tuple[str, ...]], mcp_servers: dict,
    ) -> tuple[str, ...]:
        """Pin scoped approval above project config, without changing shell approvals."""
        return _spawn_core._codex_policy_overrides(policy, mcp_servers)

    def _formalize_codex_shell_overrides(self, environ: Mapping[str, str]) -> tuple[str, ...]:
        """Keep every phase on its assigned runtime, including non-login shell calls."""
        return ("allow_login_shell=false", "features.shell_snapshot=false") + tuple(
            "shell_environment_policy.set." + key + "=" + json.dumps(environ[key])
            for key in self._FORMALIZE_MCP_ENV_KEYS if key in environ
        )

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
                            writable_roots: tuple[Path, ...] = (), *,
                            formalize_phase: str | None = None) -> str | None:
        """Select the tools for this phase and write the Codex settings."""
        policy = (self._formalize_codex_tool_policy(mcp_servers, formalize_phase)
                  if formalize_phase is not None else {})
        return _spawn_core._write_codex_config(
            self, home, agent, mcp_servers, writable_roots, project=True, policy=policy,
        )

    # Some custom Responses providers do not expose native MCP. The documented
    # shell bridge remains a transport fallback, not a way around a denied call.
    _FORMALIZE_CODEX_MCP_NOTE = (
        "\n\nFORMALIZE MCP TOOLS: Use the native tools when exposed. If this backend does not "
        "expose native MCP tools (as with some custom providers), use the shell bridge:\n"
        "    unity mcp <server> <tool> '<json-args>'\n"
        "Examples:\n"
        "    unity mcp unity-forum formalize_brief '{\"author\": \"<your agent name>\"}'\n"
        "    unity mcp unity-forum register_strategy '{\"target\": \"formal-task-id\", \"author\": \"<you>\", \"description\": \"...\", \"strategy_family\": \"core_method\"}'\n"
        "    unity mcp unity-forum claim_strategy '{\"strategy_id\": \"strategy-...\", \"author\": \"<you>\"}'\n"
        "    unity mcp unity-forum finalize_formalization '{\"strategy_id\": \"strategy-...\", \"task_id\": \"formal-task-id\", \"author\": \"<you>\"}'\n"
        "    unity mcp lean-lsp lean_goal '{\"file_path\": \"...\", \"line\": 12}'\n"
        "Servers: unity-forum (formalize tools), lean-lsp, axle and aristotle when configured. "
        "An approval denial is a configuration blocker: report it, do not bypass it with another "
        "transport. The formalize Forum contract "
        "is not optional on this backend. Use `target`, never prove's `decl` argument, when "
        "registering an formalize strategy. Only call tools exposed for your current phase.\n"
    )

    def _codex_mcp_note(self, profile: str, phase: str | None = None) -> str:
        return _spawn_core._codex_mcp_note(
            self._FORMALIZE_CODEX_MCP_NOTE, 'formalize',
            profile, phase,
        )

    async def codex_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                            mcp_servers: dict, *, permission: str = "bypassPermissions",
                            idle_timeout: float = 600.0, subagents=(),
                            interrupt_event: asyncio.Event | None = None,
                            env_overrides: dict[str, str] | None = None,
                            own_process_group: bool = False,
                            mcp_profile: str = "formalize",
                            on_normal_completion: CompletionCallback | None = None) -> str | None:
        """Run a Formalize agent with Codex."""
        return await _spawn_core._run_codex(
            self, self, "formalize", agent, system_prompt, prompt, cwd, mcp_servers,
            project=True, permission=permission, idle_timeout=idle_timeout, subagents=subagents,
            interrupt_event=interrupt_event, env_overrides=env_overrides, own_process_group=own_process_group,
            mcp_profile=mcp_profile, on_normal_completion=on_normal_completion,
        )

    async def antigravity_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                                  mcp_servers: dict, *, permission: str = "bypassPermissions",
                                  idle_timeout: float = 600.0, subagents=(),
                                  env_overrides: dict[str, str] | None = None,
                                  own_process_group: bool = False,
                                  mcp_profile: str = "formalize",
                                  on_normal_completion: CompletionCallback | None = None) -> str | None:
        """Google Antigravity backend: drives the user's installed `agy` CLI in print mode
    (subscription auth; serves both the Gemini pool and the Claude/GPT pool). MCP tools
    reach the model through the `unity mcp` shell bridge, like codex."""
        return await _spawn_core.antigravity_spawner(
            self, 'FORMALIZE', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
            idle_timeout=idle_timeout, subagents=subagents, env_overrides=env_overrides,
            own_process_group=own_process_group, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
        )

    # ── dispatch ──────────────────────────────────────────────────────────────────

    def _formalize_external_tools_prompt(self, mcp_servers: dict) -> str:
        """Describe configured formalizing tools without exposing credentials."""
        return _spawn_core._external_tools_prompt(self, 'FORMALIZE', mcp_servers)

    async def spawn(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                    mcp_servers: dict, *, permission: str = "bypassPermissions",
                    idle_timeout: float = 600.0, subagents=(),
                    interrupt_event: asyncio.Event | None = None,
                    log_context: dict | None = None,
                    env_overrides: dict[str, str] | None = None,
                    own_process_group: bool = False,
                    mcp_profile: str = "formalize",
                    on_normal_completion: CompletionCallback | None = None) -> str | None:
        return await _spawn_core.spawn(
            self, self._formalize_external_tools_prompt, self.formalize_mcp_with_runtime_env, 'formalize', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission, idle_timeout=idle_timeout,
            subagents=subagents, interrupt_event=interrupt_event, log_context=log_context,
            env_overrides=env_overrides, own_process_group=own_process_group, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
        )


formalize_spawn = Spawn()
formalize_spawn._codex_notifications = _spawn_core.codex_notifications(formalize_spawn)


@dataclass
class ChunkingWorkspace:
    cwd: 'Path'
    draft_path: 'Path'
    env: 'dict[str, str]' = field(repr=False)
    mcp: 'dict' = field(repr=False)
    preserve: 'bool' = False


class Orchestrator:
    """Prepare worker sessions, access rules and draft plans for Formalize."""

    uuid = uuid
    __file__ = __file__
    library = library
    _shared = _shared
    draft = staticmethod(_command_core.draft)
    formalize_mcp_with_runtime_env = formalize_spawn.formalize_mcp_with_runtime_env
    spawn = formalize_spawn.spawn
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
        return _command_core.load_role_prompt(self, 'formalize', name)

    def build_formalize_mcp(self, paths, profile: str) -> dict:
        """MCP servers for one ``unity formalize`` phase.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are formalize-only.
    """
        return _command_core.build_mcp(self.formalize_mcp_with_runtime_env, 'formalize', paths, profile)

    def _preamble(self, agent, roster, ranking=None, *, icrl_enabled=False) -> str:
        """Describe the roles of the workers."""
        return _command_core._preamble(agent, roster, ranking, icrl_enabled=icrl_enabled)

    async def dispatch(
        self, agents, roster, base_prompt, task, cwd, mcp, *,
        tools_prompt="FORMALIZE_FORMALIZING_TOOLS", icrl_enabled=False,
        brief_provider=None, log_context=None, mcp_profile="formalize",
        on_normal_completion=None, env_overrides=None,
    ):
        """Launch formalize agents with its own backend and compact Forum state."""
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
                    from .forum import formalize_server
                    unity = find_unity_dir(Path(any_cwd))
                    if unity is None:
                        return ""
                    formalize_server.configure(
                        unity.resolve() / "forum" / "formalize", unity.resolve().parent,
                        (log_context or {}).get("phase", "chunking"),
                    )
                    text = formalize_server.formalize_brief(agent.name)
                return (
                    f"\nWorkspace brief (live state — refresh anytime with formalize_brief):\n{text}\n"
                    if text else ""
                )
            except Exception:
                return ""

        async def spawn_one(agent):
            # Chunking/critic/retrospective workers use this dispatcher rather than
            # the formalizing scheduler. Their uvx children need the same scoped
            # writable tool environment; never fall back to the global tools install.
            from .config import Paths, find_unity_dir
            _agent_runtime_env = formalize_runtime._agent_runtime_env
            unity = find_unity_dir(Path(agent_cwd(agent)))
            runtime_env = {}
            if unity is not None:
                runtime_env = _agent_runtime_env(
                    Paths.from_unity_dir(unity.resolve()), log_context or {}, agent.name,
                )
            runtime_env.update(env_overrides or {})
            return await self.spawn(
                agent, self._preamble(agent, roster) + brief(agent) + full, task,
                agent_cwd(agent), mcp, subagents=subagents,
                log_context=log_context, mcp_profile=mcp_profile,
                on_normal_completion=on_normal_completion,
                env_overrides=runtime_env,
            )

        results = await asyncio.gather(*(spawn_one(agent) for agent in agents), return_exceptions=True)
        for agent, result in zip(agents, results):
            if isinstance(result, Exception):
                self._console.print(f"[red]agent {agent.name} failed: {result!r}[/red]")
        return results

    def claude_worktree_options(self, cwd: Path, writable_roots: tuple[Path, ...]) -> dict:
        """Return SDK options without changing user settings or launching a model."""
        return _command_core.claude_worktree_options(
            'Formalize shell commands must stay inside the native sandbox.', cwd, writable_roots,
        )

    main_commit = staticmethod(_shared.main_commit)
    link_runtime_state = staticmethod(_shared.link_runtime_state)
    symlink_lake_cache = staticmethod(_shared.symlink_lake_cache)

    def _name(self, name: str) -> str:
        """Give the agent name with the Formalize prefix."""
        return "formalize-" + name

    def agent_branch(self, name: str) -> str:
        """Give the Git branch name for the Formalize agent."""
        return self._shared.agent_branch(self._name(name))

    def agent_worktree(self, project_path: Path, name: str) -> Path:
        """Give the worktree path for the Formalize agent."""
        return self._shared.agent_worktree(project_path, self._name(name))

    def create_worktree(self, name: str, project_path: Path) -> Path:
        """Make a new private worktree and branch for the Formalize agent. Start it at the Git default start point.

    Existing work causes ValueError. This function does not overwrite it.
    """
        return _command_core.create_worktree(self, name, project_path, base=None,
                                     error="existing Formalize work must be recovered, not overwritten")

    def verify_candidate_commit(self, project_path, name, commit_sha, *, allow_unchanged=False):
        """Verify the candidate commit of the Formalize agent with the shared Git mechanics."""
        return self._shared.verify_candidate_commit(
            project_path, self._name(name), commit_sha, allow_unchanged=allow_unchanged)

    def force_sync_from_main(self, project_path, name):
        """Force the Formalize agent worktree to the main commit. Save the owned tree before you call this."""
        # Callers must checkpoint the exact owned tree before requesting this.
        return self._shared.force_sync_from_main(project_path, self._name(name))

    def cleanup_worktree(self, name, worktree_path, project_path):
        """Keep completed and partial private work available for inspection and continuation."""
        if Path(worktree_path) != self.agent_worktree(project_path, name):
            raise ValueError("not a Formalize-owned worktree")

    def role_view(self, project_path: Path, role: str) -> Path:
        """Give a fresh checkout to planning or review. Do not give write access to the source tree of the user.

    The caller gives trusted roles. Native backend restrictions and the final
    context check are still necessary. A worktree alone is not a security sandbox.
    """
        return _command_core.role_view(self, project_path, role, error="unknown Formalize view role")

    @asynccontextmanager
    async def chunking_workspace(self, paths, author: 'str', attempt: 'dict'):
        """Keep a draft until acceptance/archival without starting a separate service."""
        build_formalize_mcp = formalize_orchestrator.build_formalize_mcp
        role_view = formalize_orchestrator.role_view

        async with self.draft(paths, ChunkingWorkspace, build_formalize_mcp, "FORMALIZE", role_view=role_view) as workspace:
            yield workspace


formalize_orchestrator = Orchestrator()


class Representation(_representation_core.Representation):
    """Check Formalize representations, repair source problems and write the report."""

    PIPELINE = "formalize"
    artifacts = artifacts
    contract = formalize_contract
    formalize_contract = contract
    formalize_scope = formalize_project
    state = formalize_state
    formalize_state = state
    worktree = formalize_orchestrator
    _preamble = formalize_orchestrator._preamble
    build_formalize_mcp = formalize_orchestrator.build_formalize_mcp
    load_prompt = staticmethod(formalize_orchestrator.load_prompt)
    load_role_prompt = formalize_orchestrator.load_role_prompt
    stop_requested = staticmethod(formalize_orchestrator.stop_requested)
    spawn = formalize_spawn.spawn
    RepresentationReview = formalize_spec.RepresentationReview
    SemanticReview = formalize_spec.SemanticReview
    SourceDiagnosis = formalize_spec.SourceDiagnosis
    require_source_matches = formalize_spec.require_source_matches

    @lru_cache(maxsize=1)
    def _policy_hash(self) -> 'str':
        root = Path(__file__).parent
        files = (root / "core/representation.py", root / "core/spec.py",
                 Path(__file__),
                 root / "prompts/formalize/REPRESENTATION_REVIEW.md",
                 root / "prompts/FORMALIZE_REPRESENTATION_REVIEW_TOOLS.md",
                 root / "prompts/formalize/SOURCE_REPAIR.md")
        return self._state().digest({path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files})

    def current_representation_review(self, state: 'dict', task_id: 'str') -> 'dict | None':
        return _representation_core.current_representation_review(self, state, task_id)

    async def representation_review_turn(self, agent, roster, paths, task_id: 'str',
                                         *, interrupt_event: 'asyncio.Event | None' = None) -> 'dict':
        """One fresh review context using existing workers, worktrees and telemetry."""
        from . import artifacts as review_artifacts
        review_worktree = formalize_orchestrator
        review_preamble = formalize_orchestrator._preamble
        review_build_formalize_mcp = formalize_orchestrator.build_formalize_mcp
        review_stop_requested = formalize_orchestrator.stop_requested
        _agent_runtime_env = formalize_runtime._agent_runtime_env
        _formal_worktree = formalize_runtime._formal_worktree
        review_spawn = formalize_spawn.spawn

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
                json.dumps(material, sort_keys=True), kind="formalize_representation_review",
                producer="Unity", source=record["input_sha256"])
            prompt_dir = Path(__file__).parent / "prompts"
            system = (review_preamble(agent, roster, icrl_enabled=False)
                      + "\n" + (prompt_dir / "formalize/REPRESENTATION_REVIEW.md").read_text()
                      + "\n" + (prompt_dir / "FORMALIZE_REPRESENTATION_REVIEW_TOOLS.md").read_text())
            env = _agent_runtime_env(paths, state, agent.name, task_id=task_id)
            env["UNITY_FORMALIZE_PROFILE"] = "representation_review"
            result = await review_spawn(agent, system,
                f"Review task {task_id}, input {record['input_sha256']}. Exact review artifact: {artifact['artifact_id']}. "
                "Read it with artifact_read. Your own worktree can contain unrelated private work; preserve it. "
                "Inspect the bound accepted revision, not your worktree's current files. Submit the structured review.",
                tree, review_build_formalize_mcp(paths, "representation_review"),
                interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
                mcp_profile="formalize", log_context={"command": "formalize", "run_id": state.get("run_id"),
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

    def _project_verification(self, state: 'dict', snapshot: 'dict', *, accepted: 'bool' = False) -> 'dict':
        """State the frozen boundary without turning byte preservation into proof."""
        baseline = ((state.get("formalization", {}).get("contract") or {}).get("project_baseline")
                    or state.get("project_baseline") or {})
        mode = self.formalize_scope.mode(baseline)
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

    def completion_report(self, state: 'dict', *, accepted: 'bool' = True) -> 'dict':
        """Describe exact recorded coverage; accepted reports require valid gate evidence."""
        return _representation_core.completion_report(
            self, self.formalize_contract, self.formalize_state, 'formalize', 'Formalize', state, accepted=accepted,
        )

    async def source_repair_turn(
        self, agent, roster, paths, issue_id: 'str', max_attempts: 'int | float',
        *, interrupt_event: 'asyncio.Event | None' = None,
    ) -> 'dict':
        """Atomically claim one issue and run exactly one outer repair attempt."""

        return await _representation_core.source_repair_turn(
            self, self.formalize_state, formalize_runtime, self.build_formalize_mcp, "formalize",
            agent, roster, paths, issue_id, max_attempts, interrupt_event=interrupt_event,
        )


formalize_representation = Representation()


class Runtime(_runtime_core.ProjectRuntime):
    """Use Forum events to control Formalize workers during formalization. The command sets the phase
order."""

    inputs = formalize_spec
    reviews = formalize_representation
    project = formalize_project
    __file__ = __file__
    shutil = shutil
    sys = sys
    artifacts = artifacts
    library = library
    contract = formalize_contract
    formalize_contract = contract
    jobs = formalize_jobs = formalize_workspace
    state = formalize_state
    formalize_state = state
    worktree = formalize_orchestrator
    formalize_files = formalize_spec
    formalize_representation = formalize_representation
    require_source_matches = formalize_spec.require_source_matches
    _preamble = formalize_orchestrator._preamble
    load_prompt = staticmethod(formalize_orchestrator.load_prompt)
    stop_requested = staticmethod(formalize_orchestrator.stop_requested)
    spawn = formalize_spawn.spawn

    @property
    def formalize_server(self):
        """Load the Forum server when the command needs it."""
        from .forum import formalize_server
        return formalize_server

    _console = Console()
    PIPELINE = "formalize"

    def configure_forum(self, paths, profile: 'str') -> 'None':
        self.formalize_server.configure(paths.forum, paths.project_root, profile)

    def forum_brief(self, paths, profile: 'str', author: 'str', task_id: 'str' = "") -> 'str':
        if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
            return ""
        self.configure_forum(paths, profile)
        try:
            return self.formalize_server.formalize_brief(author, task_id=task_id)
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
            self, self.formalize_jobs, agent, task, interrupt, reason, project_root,
        )

    def write_formalization_plan(self, paths, candidate: 'dict') -> 'Path':
        """Mechanically scaffold the source identities the semantic DAG must cover."""
        source_refs = candidate["source_refs"]
        plan = {
            "solution_candidate": candidate["candidate_id"],
            "solution_sha256": candidate["sha256"],
            "source_refs": source_refs,
        }
        state = self.formalize_state.load_state(paths.forum)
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

    def validate_formalization_dag(self, paths, expected_solution_sha: 'str') -> 'dict':
        """Validate the semantic chunker's DAG and its binding to supplied source bytes."""
        dag_path = paths.forum / "dag.json"
        try:
            dag = json.loads(dag_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("chunking did not produce a readable Formalize dag.json") from exc
        return self.normalize_chunking_dag(dag, plan=self._read_chunking_plan(paths),
                                      expected_solution_sha=expected_solution_sha)

    MAX_CHUNKING_DRAFT_BYTES = 4 * 1024 * 1024
    _tracked_tree_matches = _runtime_core._tracked_tree_matches
    _owned_application = _runtime_core._owned_application

    def _apply_formal_candidate(self, paths, candidate: 'dict', task: 'dict', *, timings: 'dict | None' = None,
                                rollback_receipt: 'dict | None' = None) -> 'dict':
        """Check the candidate and commit only a verified change to the project."""
        return _runtime_core._apply_candidate(
            self, self.formalize_contract, self.formalize_files, self.formalize_jobs, self.formalize_state,
            "formalize", paths, candidate, task, timings=timings, project=True, rollback_receipt=rollback_receipt,
        )

    def _integrate_checked(self, paths, candidate: 'dict', task: 'dict') -> 'dict':
        """Integrate a candidate and record the elapsed time."""
        return _runtime_core._integrate_candidate(
            self, self.formalize_contract, self.formalize_jobs, self.formalize_state,
            "formalize", paths, candidate, task, project=True,
        )

    def _critic_repair_prompt(self, paths, state: 'dict', task_id: 'str', *, feedback: 'dict | None' = None) -> 'str':
        """Deliver exact historical semantic feedback independently of the bounded brief."""
        return _runtime_core._critic_repair_prompt(
            self, self.formalize_state, 'formalize', paths, state, task_id, feedback=feedback,
        )

    def _formal_launch_retry_key(self, state: 'dict', author: 'str', task_id: 'str', previous_task: 'str') -> 'str':
        """Retry preserved work only when its task, assignment, or accepted base changes."""
        return _runtime_core._formal_launch_retry_key(
            self.formalize_server, self.formalize_state, state, author, task_id, previous_task,
        )

    async def run_formalizing_runtime(self, roster, paths, mcp: 'dict', base_prompt: 'str') -> 'dict':
        """Start workers for available tasks. Use Forum events to check their submissions."""
        if self.stop_requested(paths.project_root):
            return self.formalize_state.load_state(paths.forum)
        self.configure_forum(paths, "formalizing")
        state = self.formalize_state.load_state(paths.forum)
        self.require_source_matches(paths, state)
        workers = FormalWorkers(
            self, "formalize", self.formalize_state, self.formalize_server, self.formalize_representation,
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

        return await workers.run_round(collect_finished, self.formalize_jobs)

    def checkpoint_replan_worktrees(self, paths, assignments: 'dict', affected: 'set[str]') -> 'dict':
        """Preserve known obsolete work by commit/ref before a controller may refresh it."""
        return _runtime_core.checkpoint_replan_worktrees(
            self, self.formalize_server, 'formalize', paths, assignments, affected,
        )

    def refresh_replanned_worktrees(self, paths, assignments: 'dict', state: 'dict') -> 'dict':
        """Refresh only stopped, explicitly known assignments whose task revision changed."""
        return _runtime_core.refresh_replanned_worktrees(
            self, self.formalize_server, self.formalize_state, paths, assignments, state,
        )


formalize_runtime = Runtime()


formalize_jobs = formalize_workspace
formalize_scope = formalize_project
worktree = formalize_orchestrator
formalize_paths = formalize_spec.formalize_paths
require_source_matches = formalize_spec.require_source_matches
snapshot_sources = formalize_spec.snapshot_sources
scope_bytes = formalize_spec.scope_bytes
build_formalize_mcp = formalize_orchestrator.build_formalize_mcp
dispatch = formalize_orchestrator.dispatch
load_prompt = formalize_orchestrator.load_prompt
mark_done = formalize_orchestrator.mark_done
mark_phase = formalize_orchestrator.mark_phase
resume_point = formalize_orchestrator.resume_point
stop_requested = formalize_orchestrator.stop_requested
configure_forum = formalize_runtime.configure_forum
forum_brief = formalize_runtime.forum_brief
recover_interrupted_formal_merges = formalize_runtime.recover_interrupted_formal_merges
run_formalizing_runtime = formalize_runtime.run_formalizing_runtime
write_formalization_plan = formalize_runtime.write_formalization_plan
_merge_lock = formalize_runtime._merge_lock
refresh_replanned_worktrees = formalize_runtime.refresh_replanned_worktrees
run_source_repairs = formalize_representation.run_source_repairs
persist_report = formalize_representation.persist_report

_hooks = sys.modules[__name__]

PIPELINE = "formalize"


def _formal_round_attempted(state: dict, previous_round: str | None) -> bool:
    """An empty scheduler pass is a blocker, not a spent proof attempt."""
    return _command_core._formal_round_attempted(
        'formalize',
        state, previous_round,
    )


async def _run_retrospective(roster, paths) -> dict:
    """Run one retrospective and report its outcome independently of proof acceptance."""
    return await _command_core._run_retrospective(
        _hooks, build_formalize_mcp, formalize_state, 'formalize', roster, paths,
    )


def _brief_provider(paths, profile: str):
    return lambda author: forum_brief(paths, profile, author)


def _prepare_formalize_environment(
    root, *, validate_project: bool = True, baseline: dict | None = None,
) -> None:
    """Build the existing pinned project; never bootstrap or update its packages."""
    formalize_jobs.terminate(root)
    if validate_project:
        click.echo("Validating Lean project...")
        scope_options = {"baseline": baseline} if baseline is not None else {}
        result = formalize_contract.build_sources(
            root, full=True, task_id="resume-preflight", **scope_options)
        if result["returncode"]:
            raise ValueError("existing project failed validation: " + result["output"][-3000:])


async def _chunk_source(roster, paths, max_attempts: int | float) -> None:
    """Rotate failed executions; correct proposals inside their existing session."""
    from . import artifacts
    chunking_workspace = formalize_orchestrator.chunking_workspace
    store_bytes = formalize_spec.store_bytes
    read_chunking_draft = formalize_runtime.read_chunking_draft
    prepare_chunking_draft = formalize_runtime.prepare_chunking_draft
    seed_chunking_draft = formalize_runtime.seed_chunking_draft
    chunking_diagnostic = formalize_runtime.chunking_diagnostic
    return await _command_core._chunk_source(
        _hooks, artifacts, chunking_workspace, store_bytes, read_chunking_draft, prepare_chunking_draft,
        seed_chunking_draft, chunking_diagnostic, formalize_contract, formalize_state, 'formalize', roster,
        paths, max_attempts,
    )


def _prepare_critic_snapshot(paths) -> bool:
    """Cache exact mechanical evidence for final or diagnostic critic retries."""
    return _command_core._prepare_critic_snapshot(_hooks, formalize_contract, formalize_state, paths)


def _accept_current_critic(paths) -> bool:
    """An LLM verdict is not authority to accept stale or edited sources."""
    return _command_core._accept_current_critic(_hooks, formalize_contract, formalize_state, paths)


async def _run_critic(roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one attempt with the selected critic."""
    return await _command_core._run_critic(
        _hooks, build_formalize_mcp, formalize_state, 'formalize', roster, paths, critic=critic,
        attempt=attempt,
    )


async def _run_critics(roster, paths, max_attempts: int | float) -> None:
    """Rotate critics, each with its own attempt budget for the current gate."""
    return await _command_core._run_critics(_hooks, formalize_state, roster, paths, max_attempts)


@click.command(name="formalize")
@click.option("--continue", "continue_", is_flag=True, default=False,
              help="Resume the existing supplied-source formalization state.")
@click.option("--targets", default=None,
              help="Existing declaration names or target description; fresh default: formalize the supplied sources in this project.")
@click.option("--project-scope", type=click.Choice(["changes", "all", "libraries"]), default=None,
              help="Verification policy: agent changes and affected modules (fresh default), or legacy all/library auditing. Continuation reuses the saved mode.")
async def formalize(continue_, targets=None, project_scope=None):
    """Fill selected gaps in an existing Lean project without replacing its context."""
    paths = formalize_paths(load_paths())
    paths.forum.mkdir(parents=True, exist_ok=True)
    with (paths.forum / "controller.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise click.ClickException("another Formalize controller is already running in this project") from exc
        try:
            await _run_formalize(paths, continue_, targets, project_scope)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


async def _run_formalize(paths, continue_, targets, project_scope=None):
    root = paths.project_root
    max_attempts = _attempt_limit()
    previous = formalize_state.load_state(paths.forum)
    if formalize_state.state_path(paths.forum).exists() and not previous.get("run_id"):
        raise click.ClickException("Legacy or unreadable Formalize history was preserved. Use a separate project copy for migration; this state cannot be overwritten or continued.")
    if continue_ and not previous.get("run_id"):
        raise click.ClickException(
            "legacy or unreadable formalize state cannot resume in the new runtime; rerun without --continue. "
            "No saved run is available. Supplied source documents will be preserved."
        )
    if previous.get("run_id") and not continue_:
        raise click.ClickException("Formalize history already exists; use --continue. Existing evidence was not overwritten.")
    fresh = not previous.get("run_id")
    if not fresh and not formalize_project.baseline_is_valid(previous.get("project_baseline")):
        raise click.ClickException(
            "This Formalize run has no valid existing-project baseline; legacy state cannot be continued. "
            "Original sources and historical artifacts are preserved; use a separate project copy for migration."
        )
    if not fresh and targets is not None and targets.strip() != previous["project_baseline"]["target_scope"]:
        raise click.ClickException("--continue cannot change the original --targets scope")
    saved_project_scope = "changes" if fresh else formalize_scope.mode(previous["project_baseline"])
    if not fresh and project_scope is not None and project_scope != saved_project_scope:
        raise click.ClickException("--continue cannot change the original --project-scope mode")
    selected_project_scope = project_scope or saved_project_scope
    saved_contract = previous.get("formalization", {}).get("contract") or {}
    if not fresh and saved_contract and not formalize_contract._baseline_matches(previous, saved_contract):
        raise click.ClickException(
            "saved Formalize contract does not match the original project baseline; "
            "refusing continuation before project execution"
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
    names = [formalize_state.author_key(agent.name) for agent in roster.agents]
    if len(names) != len(set(names)):
        raise click.ClickException("formalize agent names must be unique ignoring case")
    if not fresh:
        formalize_jobs.terminate(root)
        try:
            recover_interrupted_formal_merges(paths)
            formalize_state.recover_source_repairs(paths.forum)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    try:
        if fresh:
            # Clear only the prior invocation's stop before owned checks begin.
            # A stop posted during the build/inventory must survive to the loop.
            (paths.unity / "stop-requested").unlink(missing_ok=True)
            click.echo("Recording the original project and checking its normal build..."
                       if selected_project_scope == "changes" else
                       "Capturing and validating the existing Lean project...")
            scope_options = {"project_scope": selected_project_scope} if selected_project_scope != "all" else {}
            default_targets = ("Formalize the supplied sources within this existing project."
                               if selected_project_scope == "changes" else "All")
            baseline = formalize_project.capture_baseline(
                root, target_scope=targets or default_targets, **scope_options)
        else:
            baseline = previous["project_baseline"]
            formalize_project.require_original_branch(root, baseline)
            formalize_project._require_clean(root)
            if worktree.main_commit(root) != previous["formalization"]["main_sha"]:
                raise ValueError("project HEAD changed outside this Formalize run; refusing continuation")
            contract = previous["formalization"].get("contract") or {}
            formalize_project.require_pinned_inputs(
                root, contract.get("project_baseline") or baseline,
                allowed_new_paths={row["lean_file"] for row in formalize_contract._binding_tasks(contract)})
            (paths.unity / "stop-requested").unlink(missing_ok=True)
            verification_baseline = contract.get("project_baseline") or baseline
            if formalize_scope.mode(verification_baseline) in {"changes", "libraries"}:
                _prepare_formalize_environment(root, baseline=verification_baseline)
            else:
                _prepare_formalize_environment(root)
            if contract:
                issues = formalize_contract._project_context_issues(
                    root, contract, formalize_contract._binding_tasks(contract),
                    completed={key for key, row in previous["formal_tasks"].items() if row["status"] == "complete"},
                    final=False)
            else:
                issues = formalize_project.validate_baseline(root, baseline)
            if issues:
                raise ValueError("existing project context changed: " + "; ".join(issues))
        scope = scope_bytes(paths)
        formalize_state.initialize_source(
            paths.forum, hashlib.sha256(scope).hexdigest(), worktree.main_commit(root),
            source, reset=fresh, project_baseline=baseline,
        )
        attempts = 0
        while not stop_requested(root):
            state = formalize_state.load_state(paths.forum)
            require_source_matches(paths, state)
            phase = state["phase"]
            if phase == "complete":
                break
            # Critic tools only queue changes. No integration workers remain here,
            # so the command can safely dispatch repairs or enter replanning.
            if phase == "critic":
                if formalize_state.ready_source_issues(state):
                    state = await run_source_repairs(roster, paths, max_attempts)
                request = formalize_state.pending_replan(state)
                if request:
                    with _merge_lock(root):
                        formalize_state.begin_replan(paths.forum, request["request_id"])
                    continue
                if formalize_state.open_source_issues(state):
                    raise click.ClickException("Source issues remain unresolved after repair attempts; review is incomplete")
            if phase == "chunking":
                await _chunk_source(roster, paths, max_attempts)
            elif phase == "formalizing":
                if attempts >= max_attempts:
                    raise click.ClickException(
                        f"formalize exhausted MAX_ATTEMPTS={max_attempts} before formalization acceptance"
                    )
                before_round = (state["formalization"].get("last_round") or {}).get("round_id")
                state = await run_formalizing_runtime(
                    roster, paths, build_formalize_mcp(paths, "formalizing"),
                    load_prompt("formalize/FORMALIZING"),
                )
                # Replans/cancellation interrupt a round; they do not complete
                # one. The drained runtime is the authority on round endings.
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and _formal_round_attempted(state, before_round)):
                    attempts += 1
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and not formalize_state.pending_replan(state)
                        and not formalize_state.open_source_issues(state)):
                    _prepare_critic_snapshot(paths)
            elif phase == "critic":
                await _run_critics(roster, paths, max_attempts)
            else:
                raise click.ClickException(f"unknown formalize phase '{phase}'")
    except (OSError, ValueError, click.ClickException) as exc:
        _save_incomplete_report(paths)
        if isinstance(exc, click.ClickException):
            raise
        raise click.ClickException(str(exc)) from exc

    if stop_requested(root):
        _save_incomplete_report(paths)
        click.echo("formalize stopped safely; rerun with --continue to resume")
        return
    try:
        persist_report(paths, accepted=True)
    except (OSError, ValueError) as exc:
        _save_incomplete_report(paths)
        raise click.ClickException(f"Could not publish the accepted snapshot report: {exc}") from exc
    if _retrospective_enabled():
        await _run_retrospective(roster, paths)
        # A retrospective is not permission to change the verified project.
        # Rebind the final handoff after that optional worker has finished.
        try:
            persist_report(paths, accepted=True)
        except (OSError, ValueError) as exc:
            _save_incomplete_report(paths)
            raise click.ClickException(f"Project changed after acceptance; evidence preserved: {exc}") from exc
    mark_done(paths, "formalize")
    click.echo("formalize complete: supplied-source Lean formalization accepted")
command = formalize


def _save_incomplete_report(paths) -> None:
    try:
        persist_report(paths, accepted=False)
    except (OSError, ValueError) as exc:
        click.echo(f"Warning: could not persist incomplete formalization report: {exc}")
