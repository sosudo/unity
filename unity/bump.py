"""Use the compiler to identify and repair errors during the migration of a Lean project."""

import asyncio
import copy
import difflib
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
import tomllib
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path, PurePosixPath
from threading import Event, get_ident
from typing import Iterator, TypedDict

import asyncclick as click
from pydantic import Field
from rich.console import Console

from . import artifacts, library
from . import orchestrator as _shared_orchestrator
from . import worktree as _shared
from .config import Agent, Paths, load_paths, load_roster
from .core import command as _command_core
from .core import contract as _contract_core
from .core import delta as _delta_core
from .core import project as _project_core
from .core import representation as _representation_core
from .core import runtime as _runtime_core
from .core import spawn as _spawn_core
from .core import spec, workspace
from .core import state as _state_core
from .core import workflow as _workflow_core
from .core.command import (
    _attempt_limit,
    _retrospective_enabled,
    _save_retrospective_result,
    _validate_retrospective_result,
)
from .core.runtime import FormalWorkers


class PlanValidationError(spec.PlanValidationError):
    """Report an error in the bump plan."""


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
    """Check the Bump input, task plans, file reservations and review data."""

    PIPELINE = "bump"
    artifacts = artifacts
    spec = spec
    _digest = staticmethod(spec._digest)
    scope_bytes = staticmethod(spec.scope_bytes)
    PlanValidationError = PlanValidationError
    RequirementReview = RequirementReview
    RepairReview = RepairReview
    SemanticReview = SemanticReview
    RepresentationRepairRequest = RepresentationRepairRequest
    RepresentationReview = RepresentationReview
    SourceDiagnosis = SourceDiagnosis
    _validator = spec.SpecValidator("bump", PlanValidationError, allow_empty_tasks=True)
    _refs = _validator._refs
    _object = _validator._object
    normalize_requirements = _validator.normalize_requirements
    normalize_spec = _validator.normalize_spec
    normalize_outputs = _validator.normalize_outputs
    normalize_informal_nodes = _validator.normalize_informal_nodes

    def reserve_files(self, forum_dir: 'Path', author: 'str', task_id: 'str', paths: 'list[str]',
                      *, share_with: 'list[str] | None' = None) -> 'dict':
        """Reserve files in the bump task record."""
        bump_scope = bump_project

        return self.spec.reserve_files(
            bump_state, bump_scope, forum_dir, author, task_id, paths, share_with=share_with,
        )

    def validate_candidate_files(self, state: 'dict', candidate: 'dict', *, changed_paths: 'list[str] | None' = None,
                                 deleted_paths: 'list[str] | None' = None) -> 'list[dict]':
        """Check the files that the bump candidate changes or deletes."""
        bump_scope = bump_project

        return self.spec.validate_candidate_files(
            bump_state, bump_scope, "Bump", state, candidate,
            changed_paths=changed_paths, deleted_paths=deleted_paths,
        )

    def bump_paths(self, paths):
        """Isolate bump coordination while preserving the source tree."""
        return replace(paths, forum=paths.unity / "forum" / "bump")

    def _source_files(self, paths) -> 'list[Path]':
        root = paths.unity / "source"
        if not root.is_dir() or root.is_symlink():
            raise ValueError("Bump requires the original source bundle written by migration preparation")
        files = []
        for path in sorted(root.rglob("*")):
            # Do not snapshot arbitrary external files through source symlinks.
            if path.is_symlink():
                raise ValueError(f"source symlinks are not supported: {path.relative_to(root)}")
            if path.is_file() and path.name != ".DS_Store":
                files.append(path)
        if not files or not any(path.stat().st_size for path in files):
            raise ValueError("Bump original source bundle is missing or empty")
        return files

    def require_source_matches(self, paths, state: 'dict') -> 'None':
        """Input edits need a fresh run, not more attempts at an obsolete source."""
        return self.spec.require_source_matches(self, 'bump', paths, state)


bump_spec = Spec()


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
    """Store Bump tasks, proposed changes and review decisions. Use a lock for each transaction."""

    PIPELINE = "bump"
    time = time
    uuid = uuid
    RepresentationRepairRequest = bump_spec.RepresentationRepairRequest
    SemanticReview = bump_spec.SemanticReview
    digest = staticmethod(bump_spec.digest)
    informal_interpretation_hash = staticmethod(bump_spec.informal_interpretation_hash)
    normalize_informal_nodes = bump_spec.normalize_informal_nodes
    normalize_outputs = bump_spec.normalize_outputs
    normalize_requirements = bump_spec.normalize_requirements
    normalize_spec = bump_spec.normalize_spec
    task_spec_hash = staticmethod(bump_spec.task_spec_hash)
    _adopt_repairs = staticmethod(_state_core._adopt_repairs)
    _task_strategies = staticmethod(_state_core._task_strategies)
    _validate_new_repair_steps = staticmethod(_state_core._validate_new_repair_steps)
    assignment_view = staticmethod(_state_core.assignment_view)
    formal_source = staticmethod(_state_core.formal_source)
    strategy_is_current = staticmethod(_state_core.strategy_is_current)
    ChunkReplacement = ChunkReplacement
    ChunkRefinement = ChunkRefinement

    def _source_diagnosis_current_import(self):
        """Load the function that checks the source diagnosis."""
        return bump_representation.source_diagnosis_current

    def _current_representation_review_import(self):
        """Get the function that reads the current representation review."""
        return bump_representation.current_representation_review

    def _adopted_output_records_import(self):
        """Get the function that lists adopted outputs."""
        return bump_contract.adopted_output_records

    def _policy_hash_import(self):
        """Get the function that calculates the verification policy hash."""
        return bump_contract.policy_hash

    def _queue_representation_review_import(self):
        """Get the function that requests a representation review."""
        return bump_representation.queue_representation_review

    def _require_merge_identities(self, state: 'dict') -> 'None':
        """Check the task identities before the merge."""
        require_task_identities = bump_migration.require_task_identities
        require_task_identities(state)

    def _provisional_merge(self, current_contract: 'dict', verification: 'dict', candidate: 'dict') -> 'bool':
        """Check that a provisional repair still requires native verification."""
        is_migration = bump_migration.is_migration
        provisional = is_migration(current_contract) and verification.get("mode") == "diagnostic_repair"
        if provisional and (verification.get("native_pending") is not True
                            or candidate.get("stage", "complete") != "complete"):
            raise ValueError("declaration repair must explicitly retain pending native verification")
        return provisional

    SCHEMA_VERSION = 7
    PHASES = {"chunking", "formalizing", "critic", "complete"}
    STRATEGY_PHASES = {"formalizing"}
    STRATEGY_STATUSES = {"registered", "claimed", "paused", "incorrect", "succeeded", "cancelled"}
    FORMAL_STATUSES = {"waiting", "active", "review", "approval_pending", "accepted"}
    _ACTIVE_STRATEGIES = {"registered", "claimed", "paused"}
    _FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
    _ARTIFACT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

    def state_path(self, forum_dir: 'Path') -> 'Path':
        return Path(forum_dir) / "bump-state.json"

    def _default_state(self) -> 'dict':
        return _state_core._default_state(self, 'bump')

    _read_unlocked = _state_core._read_unlocked

    def load_state(self, forum_dir: 'Path') -> 'dict':
        return self._read_unlocked(Path(forum_dir))

    report_source_issue = _state_core.report_source_issue

    def ready_source_issues(self, state: 'dict') -> 'list[dict]':
        source_diagnosis_current = bump_representation.source_diagnosis_current
        return _state_core.ready_source_issues(source_diagnosis_current, state)

    finish_source_repair_attempt = _state_core.finish_source_repair_attempt
    submit_source_repair = _state_core.submit_source_repair

    def initialize_source(self, forum_dir: 'Path', problem_sha256: 'str', main_sha: 'str',
                          source: 'dict', *, reset: 'bool' = False, project_baseline: 'dict | None' = None) -> 'dict':
        """Bind supplied documents and start at chunking, without an English review gate."""
        return _state_core.initialize_source(
            self, 'bump', forum_dir, problem_sha256, main_sha, source, reset=reset,
            project_baseline=project_baseline,
        )

    register_strategy = _state_core.register_strategy
    claim_strategy = _state_core.claim_strategy
    assist_strategy = _state_core.assist_strategy
    release_strategy = _state_core.release_strategy

    def _invalidate_informal_tasks(self, state: 'dict', seeds: 'set[str]', *, reason: 'str') -> 'set[str]':
        """Invalidate representations, including actual kernel meaning dependencies."""
        invalidate_bindings = bump_contract.invalidate_bindings
        return _state_core._invalidate_informal_tasks(self, invalidate_bindings, state, seeds, reason=reason)

    def _migration_task_hints_and_reservations(self, state: 'dict', previous_tasks: 'dict') -> 'None':
        """Expose bound original files without promoting repair or trust evidence."""
        bump_files = bump_spec

        by_file = {}
        for key, task in state["formal_tasks"].items():
            migration = task["migration"]
            if key not in previous_tasks:
                task["lean_file"] = migration["path"]
                task["migration_native_status"] = "pending"
            by_file.setdefault(migration["path"], set()).add(key)
        # Several independent declarations may share their original source file.
        # Retain existing ownership, supporting files and all reservation evidence;
        # the existing merge lock continues to serialize their integration.
        effective = bump_files.reservations(state)
        reservations = deepcopy(state.get("file_reservations", {}))
        for path, keys in by_file.items():
            row = deepcopy(effective.get(path, {"owner_task": min(keys), "shared_with": []}))
            row["shared_with"] = sorted((set(row["shared_with"]) | keys) - {row["owner_task"]})
            reservations[path] = row
        state["file_reservations"] = reservations

    def _bind_migration_tasks(self, state: 'dict', *, previous_tasks: 'dict',
                              compiler_metadata: 'dict | None' = None) -> 'None':
        """Bind the private prepared task table before any plan is published."""
        bind_task_identities = bump_migration.bind_task_identities

        formal = state["formalization"]
        identities = bind_task_identities(
            formal["contract"]["project_baseline"], formal["requirements"], state["formal_tasks"],
            previous_tasks=previous_tasks, compiler_metadata=compiler_metadata,
        )
        for key, migration in identities.items():
            state["formal_tasks"][key]["migration"] = migration
        self._migration_task_hints_and_reservations(state, previous_tasks)

    def _baseline_matches_import(self):
        """Get the function that checks the original project baseline."""
        return bump_contract._baseline_matches

    def _bind_plan_tasks(self, state: 'dict', contract: 'dict', old: 'dict', compiler_metadata: 'dict | None') -> 'None':
        """Keep the original task identities when the migration plan changes."""
        is_migration = bump_migration.is_migration
        if is_migration(contract):
            self._bind_migration_tasks(state, previous_tasks=old, compiler_metadata=compiler_metadata)

    def prepare_informal_plan(self, state: 'dict', dag: 'dict', *, main_sha: 'str', contract: 'dict',
                              attempt_id: 'str | None' = None,
                              compiler_metadata: 'dict | None' = None) -> 'dict':
        """Prepare the new plan without a change to the saved state."""
        return _state_core.prepare_informal_plan(
            self, "bump", state, dag, main_sha=main_sha, contract=contract,
            attempt_id=attempt_id, compiler_metadata=compiler_metadata,
        )

    def _migration_plan(self, state: 'dict', dag: 'dict', *, main_sha: 'str', contract: 'dict',
                        refresh: 'bool') -> 'dict':
        """Bind compiler declarations to the inherited task and candidate lifecycle.

    A completed repair task is provisional until the final native review. The
    complete original obligation ledger stays in the contract and requirements.
    """
        is_migration = bump_migration.is_migration
        if not is_migration(contract):
            raise ValueError("compiler plans require a migration contract")
        if refresh and state.get("phase") != "formalizing":
            raise ValueError("compiler refresh requires an active migration")
        rows = dag.get("chunks", [])
        metadata = {}
        plain = deepcopy(dag)
        for row in plain.get("chunks", []):
            key = row.get("id", row.get("task_id"))
            migration = row.pop("migration", None)
            if (not isinstance(migration, dict)
                    or migration.get("kind") not in {"declaration", "mutual", "command"}
                    or not isinstance(migration.get("original_ids"), list)
                    or any(not isinstance(value, str) or not value for value in migration["original_ids"])
                    or len(set(migration["original_ids"])) != len(migration["original_ids"])):
                raise ValueError("compiler task requires original declaration identities")
            if migration["kind"] != "command" and not migration["original_ids"]:
                raise ValueError("declaration repair cannot omit its original identities")
            normalize_paths = bump_spec.normalize_paths
            path = normalize_paths([migration.get("path")])[0]
            if not path.endswith(".lean") or not isinstance(migration.get("module"), str):
                raise ValueError("compiler task requires its original Lean source module")
            metadata[key] = {"migration": migration,
                             **{field: row.pop(field) for field in
                                ("lean_file", "lean_decl", "outputs", "migration_native_status")
                                if field in row}}
        active = dag.get("compiler_tasks", [row.get("id", row.get("task_id")) for row in rows])
        if (not isinstance(active, list) or len(active) != len(set(active))
                or any(key not in metadata for key in active)):
            raise ValueError("compiler task list must name current declaration tasks")
        before = state.get("formal_tasks", {})
        staged = deepcopy(state)
        staged["phase"] = "chunking"
        prepared = self.prepare_informal_plan(staged, plain, main_sha=main_sha, contract=contract,
                                         compiler_metadata={key: row["migration"] for key, row in metadata.items()})
        active = set(active)
        active.update(key for key, task in before.items() if task.get("migration", {}).get("critic_reopen")
                      and task.get("status") != "complete")
        reopened, resolved = [], []
        for key, task in prepared["formal_tasks"].items():
            info = metadata[key]
            prior = before.get(key, {})
            task["migration_native_status"] = "pending"
            if not prior:
                task["outputs"] = self.normalize_outputs(info.get("outputs", []))
                task["lean_file"] = info.get("lean_file", info["migration"]["path"])
                task["lean_decl"] = info.get("lean_decl", "")
            if key in active and prior.get("status") == "complete":
                task.update(status="pending", accepted_candidate=None,
                            revision=prior.get("revision", 0) + 1,
                            verification={"status": "pending", "native_pending": True},
                            representation={"status": "missing", "candidate_id": None})
                reopened.append(key)
            elif key not in active and task.get("status") != "complete":
                # A prerequisite repair can remove another declaration's diagnostic.
                # This records repair progress, never a native verification receipt.
                task.update(status="complete", accepted_candidate=None,
                            verification={"status": "provisional", "mode": "diagnostic_clear",
                                          "native_pending": True, "main_sha": main_sha})
                resolved.append(key)
        for row in prepared.get("formal_candidates", {}).values():
            if (row.get("status") in {"submitted", "merging"}
                    and (row.get("task_id") in resolved or not self.candidate_is_current(prepared, row))):
                row.update(status="superseded", supersession_reason="compiler diagnostics refreshed")
        for row in prepared.get("strategies", {}).values():
            if row.get("target") in {*reopened, *resolved} and row.get("status") in self._ACTIVE_STRATEGIES:
                row.update(status="cancelled", cancellation_reason="compiler diagnostics refreshed")
        prepared["formalization"]["compiler_tasks"] = sorted(active)
        self._event(prepared, "migration_diagnostics_refreshed" if refresh else "migration_plan_initialized",
               task_ids=sorted(prepared["formal_tasks"]), compiler_tasks=sorted(active),
               reopened_tasks=reopened, resolved_tasks=resolved, main_sha=main_sha)
        return prepared

    def initialize_migration_plan(self, forum_dir: 'Path', dag: 'dict', *, main_sha: 'str', contract: 'dict') -> 'dict':
        """Publish actual declaration assignments, including a clean empty queue."""
        with self.transaction(forum_dir) as state:
            if state.get("phase") != "chunking":
                raise ValueError("initial compiler plan requires chunking phase")
            prepared = self._migration_plan(state, dag, main_sha=main_sha, contract=contract, refresh=False)
            state.clear()
            state.update(prepared)
        return self.load_state(forum_dir)

    def refresh_migration_plan(self, forum_dir: 'Path', dag: 'dict', *, main_sha: 'str', contract: 'dict') -> 'dict':
        """Refresh declaration diagnostics after a serialized controller integration."""
        with self.transaction(forum_dir) as state:
            if state.get("formalization", {}).get("main_sha") != main_sha:
                raise ValueError("compiler refresh no longer matches integrated main")
            prepared = self._migration_plan(state, dag, main_sha=main_sha, contract=contract, refresh=True)
            state.clear()
            state.update(prepared)
        return self.load_state(forum_dir)

    def _refine_migration_tasks(self, state: 'dict', formal: 'dict', changes: 'dict', previous_tasks: 'dict') -> 'None':
        """Update the migration tasks and their file reservations after a change."""
        is_migration = bump_migration.is_migration
        refine = bump_migration.refine
        if is_migration(formal["contract"]):
            refine(state, changes, previous_tasks=previous_tasks)
            self._migration_task_hints_and_reservations(state, previous_tasks)

    def refine_chunks(self, forum_dir: 'Path', author: 'str', expected_revision: 'int', changes: 'ChunkRefinement') -> 'dict':
        """Check and apply all changes to the informal graph in one transaction."""
        return _state_core._refine_chunks(
            self, forum_dir, author, expected_revision, changes, bump=True,
        )

    initialize_formal_tasks = _state_core.initialize_formal_tasks

    def submission_blockers(self, state: 'dict', task_id: 'str', stage: 'str' = "complete", *,
                            outputs: 'list[dict] | None' = None) -> 'list[dict]':
        """Prospective submission constraints, not general proof-search readiness.

    Inline obligations belonging to the candidate itself are satisfied only
    provisionally here; the subsequent kernel check still has to verify it.
    Whole-project accounting gates only the candidate that would finish it.
    """
        output_manifest_blockers = bump_contract.output_manifest_blockers
        prerequisite_blockers = bump_contract.prerequisite_blockers

        contract = state.get("formalization", {}).get("contract") or {}
        if contract.get("version") != 3:
            return []
        tasks = state.get("formal_tasks", {})
        if task_id not in tasks or stage not in {"representation", "complete"}:
            raise ValueError("submission preflight requires a known task and candidate stage")
        completed = {key for key, task in tasks.items() if task.get("status") == "complete"}
        if stage == "complete":
            completed.add(task_id)
        proposed = outputs if outputs is not None else tasks[task_id].get("outputs", [])
        is_migration = bump_migration.is_migration
        command_only = (is_migration(contract) and tasks[task_id].get("migration", {}).get("kind") == "command"
                        and not proposed and not contract.get("bindings", {}).get(task_id))
        return (([] if command_only else output_manifest_blockers(
                    contract, task_ids=set(tasks), task_id=task_id, proposed_outputs=proposed))
                + prerequisite_blockers(contract, completed=completed,
                                        final=bool(tasks) and completed == set(tasks)))

    _manifest_repair_context = _state_core._manifest_repair_context

    def reconcile_rejected_representations(self, forum_dir: 'Path') -> 'dict':
        """Controller-only recovery of persisted rejection; no proof or review rerun."""
        current_representation_review = bump_representation.current_representation_review
        return _state_core.reconcile_rejected_representations(self, current_representation_review, forum_dir)

    def task_ready(self, state: 'dict', task: 'dict | str') -> 'bool':
        task = state.get("formal_tasks", {}).get(task, {}) if isinstance(task, str) else task
        if (not task or task.get("status") != "pending"
                or self.source_issues_blocking_task(state, task["task_id"])):
            return False
        if task.get("migration"):
            # Original declarations already have an interface; dependency readiness
            # here means their required repairs have integrated into current main.
            dependencies = (set(task.get("dependencies", []))
                            | set(task.get("statement_dependencies", []))
                            | set(task.get("proof_dependencies", [])))
            return all(state["formal_tasks"].get(key, {}).get("status") == "complete"
                       for key in dependencies)
        if task.get("representation", {}).get("status") == "adopted" and not self.interface_available(state, task):
            return False
        if "statement_dependencies" in task:
            dependencies = set(task["statement_dependencies"])
            if (task.get("representation", {}).get("status") == "adopted"
                    and (state.get("formalization", {}).get("contract") or {}).get("representation_review_policy") == 1):
                dependencies.update(task.get("proof_dependencies", []))
            return all(self.interface_available(state, dep) for dep in dependencies)
        return all(state["formal_tasks"].get(dep, {}).get("status") == "complete"
                   for dep in task.get("dependencies", []))

    def _attempt_progress(self, state: 'dict', author: 'str', task_id: 'str') -> 'str':
        reservations = bump_spec.reservations
        representation_snapshot = bump_representation.snapshot
        return _state_core._attempt_progress(
            self, reservations, representation_snapshot, state, author, task_id,
        )

    def _requires_outputs(self, task: 'dict') -> 'bool':
        """Require declaration outputs unless the task repairs a command."""
        return task.get("migration", {}).get("kind") != "command"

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
        """Check and record the candidate for a Bump task."""
        bump_files = bump_spec
        return _state_core.submit_formal_candidate(
            self, bump_files, 'bump',
            forum_dir, strategy_id, author, task_id, commit_sha, base_main_sha, diff_sha256, notes=notes,
            supersedes=supersedes, stage=stage, outputs=outputs,
            representation_observation=representation_observation, failure_observation=failure_observation,
            changed_paths=changed_paths, deleted_paths=deleted_paths, obsolete_files=obsolete_files,
            inventory_observation=inventory_observation, submission_context=submission_context,
        )

    def begin_formal_merge(self, forum_dir: 'Path', candidate_id: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            require_task_identities = bump_migration.require_task_identities
            require_task_identities(state)
            candidate = state["formal_candidates"].get(candidate_id)
            if not candidate:
                raise ValueError(f"unknown formal candidate '{candidate_id}'")
            if (state["phase"] != "formalizing"
                    or not self.candidate_is_current(state, candidate)):
                return {"candidate": candidate, "conflict": True}
            if candidate.get("status") == "merged":
                return {"candidate": candidate, "idempotent": True}
            if candidate.get("status") != "submitted":
                return {"candidate": candidate, "conflict": True}
            candidate["status"] = "merging"
            self._event(state, "formal_candidate_merging", candidate_id=candidate_id,
                   task_id=candidate["task_id"])
        return {"candidate": candidate}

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
            self, forum_dir, candidate_id, project=True, bump=True, success=success,
            main_sha=main_sha, error=error, build=build, verification=verification,
            proposed_contract=proposed_contract, failure_kind=failure_kind, failure_main_sha=failure_main_sha,
            blockers=blockers, failure_context=failure_context,
        )

    def all_formal_tasks_complete(self, state: 'dict') -> 'bool':
        tasks = state.get("formal_tasks", {})
        is_migration = bump_migration.is_migration
        return (bool(tasks) or is_migration(state.get("formalization", {}).get("contract") or {})) and all(
            task.get("status") == "complete" for task in tasks.values())

    def _migration_snapshot_import(self):
        """Get the functions that identify a migration and check its final evidence."""
        is_migration = bump_migration.is_migration
        validate_native_snapshot = bump_migration.validate_native_snapshot
        return is_migration, validate_native_snapshot

    def _validate_snapshot_binding(self, state: 'dict', report: 'dict', *, require_passed: 'bool') -> 'None':
        """Check the review against the original project and the current declarations."""
        policy_hash = bump_contract.policy_hash
        representation_snapshot = bump_representation.snapshot
        return _state_core._validate_snapshot(
            self, policy_hash, representation_snapshot, state, report,
            require_passed=require_passed, project=True, bump=True,
        )

    def record_review_snapshot(self, forum_dir: 'Path', report: 'dict') -> 'dict':
        """Record controller checks; this internal API is not exposed to workers via MCP."""
        return _state_core.project_record_review_snapshot(self, forum_dir, report)

    def _migration_requirement_outputs(self, state: 'dict', requirement: 'dict') -> 'set[str] | None':
        """Resolve a review row against original occurrences, not repair-queue size."""
        is_migration = bump_migration.is_migration
        contract = state["formalization"]["contract"]
        if not is_migration(contract):
            return None
        original_index = contract["project_baseline"]["migration"]["original_index"]
        index = original_index["occurrences"]
        ids = [key for key in index if requirement["id"] == "requirement-" + key]
        if not ids:
            empty_module_commands = bump_planner.empty_module_commands
            validate_native_snapshot = bump_migration.validate_native_snapshot
            commands = empty_module_commands(original_index)
            matches = [key for key in commands if requirement["id"] == "requirement-" + key]
            if len(matches) != 1:
                raise ValueError("migration requirement lacks its exact original occurrence or empty-module command")
            key, command = matches[0], commands[matches[0]]
            # This exception is only for an original module whose native inventory
            # contains zero declarations, not a way to waive declaration coverage.
            if any(row["module"] == command["module"] for row in index.values()):
                raise ValueError("empty-module command requirement contains original declarations")
            source_refs = [row["ref_id"] for row in self.formal_source(state)["source_refs"]
                           if row.get("path") == ".unity/source/project/" + command["path"]
                           and row.get("sha256") == command["source_sha256"]]
            anchors = [row for row in state["formalization"]["spec"]["anchors"]
                       if row["id"] == "anchor-" + key]
            if (len(source_refs) != 1 or requirement.get("source_components") != source_refs
                    or requirement.get("anchor_ids") != ["anchor-" + key]
                    or len(anchors) != 1 or anchors[0].get("source_ref") != source_refs[0]):
                raise ValueError("empty-module command requirement changed its sealed source anchor")
            snapshot = state["formalization"]["review_snapshot"]
            review = snapshot.get("migration_review", {})
            if (snapshot.get("passed") is not True or review.get("native_complete") is not True
                    or review.get("empty_module_commands") != commands):
                raise ValueError("empty-module command review requires complete native module coverage")
            validate_native_snapshot(state, snapshot)
            return set()
        if len(ids) != 1:
            raise ValueError("migration requirement lacks its exact original occurrence")
        review = state["formalization"]["review_snapshot"].get("migration_review", {})
        declarations = review.get("occurrence_declarations", {})
        expected = {key: row["declaration"] for key, row in contract["migration_correspondences"].items()}
        if declarations != expected:
            raise ValueError("migration snapshot declarations differ from original correspondences")
        return {declarations[key] for key in ids}

    def _materialize_migration_reopen(self, state: 'dict', requested: 'list[str]') -> 'tuple[list[str], dict[str, list[str]]]':
        """Give a critic an assignment for any original declaration, including clean ones.

    Only controller-owned original IDs and the existing explicit refinement
    ownership are used. This creates declaration/SCC tasks, never module tasks.
    """
        is_migration = bump_migration.is_migration
        formal, tasks = state["formalization"], state["formal_tasks"]
        contract = formal["contract"]
        if not is_migration(contract):
            return requested, {key: [key] for key in requested}
        _components = bump_planner._components
        empty_module_commands = bump_planner.empty_module_commands
        original_index = contract["project_baseline"]["migration"]["original_index"]
        index = original_index["occurrences"]
        commands = empty_module_commands(original_index)
        groups = {key: group for group in _components(index) for key in group}
        requirements = deepcopy(formal["requirements"])
        original_obligations = self._source_obligations(requirements, formal["spec"])
        mapping, created = {}, set()
        for key in requested:
            if key in tasks:
                mapping[key] = [key]
                continue
            if key in commands:
                command = commands[key]
                line_lengths = original_index["modules"][command["module"]]["line_lengths"]
                owned = sorted(task_id for task_id, task in tasks.items()
                               if (task.get("migration", {}).get("command_obligation") == key
                                   and task["migration"].get("kind") == "command"
                                   and task["migration"].get("original_ids") == []
                                   and task["migration"].get("module") == command["module"]
                                   and task["migration"].get("path") == command["path"]
                                   and type(task["migration"].get("command_line")) is int
                                   and 1 <= task["migration"]["command_line"] <= len(line_lengths)))
                if not owned:
                    raise ValueError("empty-module command reopen requires an existing bounded command task; "
                                     "explicit source location/refinement is required")
                mapping[key] = owned
                continue
            if key not in index:
                raise ValueError("unknown reopen tasks: " + key)
            owned = sorted(task_id for task_id, task in tasks.items()
                           if key in task.get("migration", {}).get("original_ids", []))
            if owned:
                mapping[key] = owned
                continue
            ids = groups[key]
            task_id = ids[0] if len(ids) == 1 else "decl-" + self.digest(ids)
            if task_id in state.get("retired_tasks", {}):
                task_id = "critic-" + self.digest([ids, formal["review_snapshot"]["snapshot_id"]])
            related = [row for row in requirements if row["id"] in {"requirement-" + item for item in ids}]
            if len(related) != len(ids):
                raise ValueError("critic reopen cannot omit original declaration requirements")
            for row in related:
                row["tasks"] = sorted(set(row["tasks"]) | {task_id})
            modules = {index[item]["module"] for item in ids}
            paths = {index[item]["path"] for item in ids}
            if len(modules) != 1 or len(paths) != 1:
                raise ValueError("a mutual declaration group cannot cross source modules")
            path, module = next(iter(paths)), next(iter(modules))
            outputs = []
            for item in ids:
                correspondence = contract["migration_correspondences"][item]
                locations = [name for name, owner in contract["project_baseline"]["layout"]["modules"].items()
                             if owner == correspondence["module"]]
                if len(locations) != 1:
                    raise ValueError("critic reopen requires an exact current declaration source")
                output = {"declaration": correspondence["declaration"], "file": locations[0]}
                if output not in outputs:
                    outputs.append(output)
            node = {"id": task_id, "task_id": task_id,
                    "title": "Review original " + ", ".join(index[item]["display_name"] for item in ids),
                    "predicted_kind": index[ids[0]]["kind"] if len(ids) == 1 else "mutual",
                    "informal_statement": "Preserve the original declaration meanings and trust in this migration.",
                    "informal_proof": None, "statement_dependencies": [], "proof_dependencies": [],
                    "source_components": sorted({ref for row in related for ref in row["source_components"]}),
                    "anchor_ids": sorted({anchor for row in related for anchor in row["anchor_ids"]}),
                    "requirement_ids": sorted(row["id"] for row in related),
                    "proposed_formal_statement": None, "proposed_formal_strategy": None}
            task = self.normalize_informal_nodes({**tasks, task_id: node}, requirements, formal["spec"], self.formal_source(state))[task_id]
            task.update(description=task["informal_statement"], revision=1, status="pending", accepted_candidate=None,
                        outputs=outputs, lean_file=path, lean_decl=outputs[0]["declaration"] if len(outputs) == 1 else "",
                        representation={"status": "missing", "candidate_id": None},
                        verification={"status": "pending", "native_pending": True},
                        faithfulness={"status": "unreviewed", "verdict_id": None}, migration_native_status="pending",
                        migration={"original_ids": ids, "path": path, "module": module,
                                   "kind": "declaration" if len(ids) == 1 else "mutual", "critic_reopen": True,
                                   "original_ranges": [index[item].get("range") for item in ids], "diagnostic_ids": []})
            task["interpretation_sha256"] = self.informal_interpretation_hash(task)
            tasks[task_id] = task
            created.add(task_id)
            owner = state.setdefault("file_reservations", {}).setdefault(path, {"owner_task": task_id, "shared_with": []})
            if owner["owner_task"] != task_id:
                owner["shared_with"] = sorted(set(owner["shared_with"]) | {task_id})
            mapping[key] = [task_id]
        owners = {}
        for key, task in tasks.items():
            for original in task.get("migration", {}).get("original_ids", []):
                owners.setdefault(original, set()).add(key)
        for key, task in tasks.items():
            ids = set(task.get("migration", {}).get("original_ids", []))
            pending = [dependency for item in ids for dependency in index[item].get("dependencies", [])]
            seen, dependencies = set(ids), set(task.get("proof_dependencies", []))
            while pending:
                original = pending.pop()
                if original in seen:
                    continue
                seen.add(original)
                relevant = owners.get(original, set()) - {key}
                dependencies.update(relevant if key in created else relevant & created)
                pending.extend(index[original].get("dependencies", []))
            task["proof_dependencies"] = sorted(dependencies)
            task["dependencies"] = sorted(set(task.get("statement_dependencies", [])) | dependencies)
            task["interpretation_sha256"] = self.informal_interpretation_hash(task)
        if self._source_obligations(requirements, formal["spec"]) != original_obligations:
            raise ValueError("critic reopen changed immutable original requirements")
        formal["requirements"] = requirements
        contract.update(requirements=deepcopy(requirements), obligation_ids=sorted(tasks))
        contract["sha256"] = self._contract_digest(contract)
        return sorted({item for values in mapping.values() for item in values}), mapping

    def submit_critic_verdict(
        self, forum_dir: 'Path',
        author: 'str',
        verdict: 'str',
        summary: 'str',
        *,
        review: 'dict',
        reopen_tasks: 'list[str] | None' = None,
        evidence: 'str' = "",
        representation_repairs: 'list[dict] | None' = None,
    ) -> 'dict':
        verdict = verdict.strip().casefold()
        if verdict not in {"approved", "lean_reopen"}:
            raise ValueError("verdict must be approved or lean_reopen")
        review = self.SemanticReview.model_validate(review).model_dump()
        self._validate_new_repair_steps(review)
        if representation_repairs is not None and not isinstance(representation_repairs, list):
            raise ValueError("representation_repairs must be a list")
        repairs = [self.RepresentationRepairRequest.model_validate(row).model_dump()
                   for row in representation_repairs or []]
        for repair in repairs:
            repair["task_id"] = self._text(repair["task_id"], "repair task_id")
            repair["reason"] = self._text(repair["reason"], "representation repair reason")
        repairs.sort(key=lambda row: row["task_id"])
        with self.transaction(forum_dir) as state:
            if state["phase"] != "critic" or state["formalization"].get("status") != "review":
                raise ValueError("critic verdicts are only accepted during critic")
            report = self._current_snapshot(state, review["snapshot_id"], require_passed=verdict == "approved")
            self._validate_semantic_review(state, review, approved=verdict == "approved", author=author)
            task_ids = list(dict.fromkeys(reopen_tasks or []))
            if repairs:
                if verdict != "lean_reopen" or (state["formalization"].get("contract") or {}).get("version") != 3:
                    raise ValueError("representation repairs require lean_reopen with a version 3 source contract")
                repair_tasks = [row["task_id"] for row in repairs]
                if len(set(repair_tasks)) != len(repair_tasks) or set(repair_tasks) - set(task_ids):
                    raise ValueError("representation repairs require unique tasks explicitly listed in reopen_tasks")
            if verdict == "approved" and task_ids:
                raise ValueError("approved verdict cannot reopen formal tasks")
            if verdict == "lean_reopen":
                if not task_ids:
                    raise ValueError("lean_reopen requires at least one formal task")
                is_migration = bump_migration.is_migration
                migration = is_migration(state["formalization"].get("contract"))
                original = (state["formalization"]["contract"]["project_baseline"]["migration"]["original_index"]["occurrences"]
                            if migration else {})
                empty_module_commands = bump_planner.empty_module_commands
                commands = (empty_module_commands(state["formalization"]["contract"]["project_baseline"]["migration"]["original_index"])
                            if migration else {})
                unknown = [item for item in task_ids if item not in state["formal_tasks"]
                           and item not in original and item not in commands]
                if unknown:
                    raise ValueError("unknown reopen tasks: " + ", ".join(unknown))
            item = {
                "verdict_id": self._id("verdict"),
                "author": self._text(author, "author", 100),
                "verdict": verdict,
                "summary": self._text(summary, "summary"),
                "reopen_tasks": task_ids,
                "evidence": self._text(evidence, "evidence", 4000, required=False),
                "review": review,
                "snapshot_id": report["snapshot_id"],
                "snapshot_sha256": self._report_digest(report),
                "requirements_sha256": self._report_digest(state["formalization"]["requirements"]),
                "main_sha": state["formalization"].get("main_sha", ""),
                "timestamp": time.time(),
            }
            state["critic_verdicts"].append(item)
            if repairs:
                item["representation_repairs"] = repairs
            if verdict == "approved":
                state["formalization"]["status"] = "approval_pending"
                state["formalization"]["pending_verdict_id"] = item["verdict_id"]
            elif verdict == "lean_reopen":
                original_requests = [key for key in task_ids if key in original]
                command_requests = [key for key in task_ids if key in commands]
                task_ids, reopen_mapping = self._materialize_migration_reopen(state, task_ids)
                item["reopen_tasks"] = task_ids
                if original_requests:
                    item["original_reopen_occurrences"] = original_requests
                if command_requests:
                    item["original_reopen_commands"] = command_requests
                if repairs:
                    repairs = [{**row, "task_id": key} for row in repairs for key in reopen_mapping[row["task_id"]]]
                    item["representation_repairs"] = repairs
                for entry in review["repair_reviews"]:
                    if entry["status"] != "fail":
                        continue
                    repair = state["source_repairs"][entry["repair_id"]]
                    issue = state["source_issues"][repair["issue_id"]]
                    issue.update(status="open", owner=None, review_feedback=entry["rationale"])
                    issue["rejected_repair_ids"] = sorted(set(issue.get("rejected_repair_ids", [])) | {entry["repair_id"]})
                    self._event(state, "source_repair_rejected", issue_id=issue["issue_id"],
                           repair_id=entry["repair_id"], verdict_id=item["verdict_id"])
                reopened = set(task_ids)
                while True:
                    dependents = {task_id for task_id, task in state["formal_tasks"].items()
                                  if set(task.get("dependencies", [])) & reopened}
                    if dependents <= reopened:
                        break
                    reopened |= dependents
                item["reopened_tasks"] = sorted(reopened)
                # Identical feedback on a new snapshot is not a fresh approach.
                # Bind only substantive review content, never verdict IDs or time.
                feedback = {
                    "summary": item["summary"], "evidence": item["evidence"],
                    "reopen_tasks": sorted(task_ids), "scope_rationale": review["scope_rationale"],
                    "requirements": sorted(review["requirements"], key=lambda row: row["requirement_id"]),
                    "repair_reviews": sorted(review["repair_reviews"], key=lambda row: row["repair_id"]),
                }
                if repairs:
                    feedback["representation_repairs"] = repairs
                feedback_sha256 = self.digest(feedback)
                for task_id in reopened:
                    task = state["formal_tasks"][task_id]
                    accepted = task.get("accepted_candidate")
                    incremental = state["formalization"]["contract"].get("version") == 3
                    if accepted in state["formal_candidates"] and not incremental:
                        state["formal_candidates"][accepted]["status"] = "superseded"
                    task["status"] = "pending"
                    if task.get("migration"):
                        task["migration"]["critic_reopen"] = True
                    if not incremental:
                        task["accepted_candidate"] = None
                    task["faithfulness"] = {"status": "changes_requested", "verdict_id": item["verdict_id"],
                                            "feedback_sha256": feedback_sha256}
                for strategy in state["strategies"].values():
                    if (strategy.get("phase") == "formalizing" and strategy.get("target") in reopened
                            and strategy.get("status") in self._ACTIVE_STRATEGIES):
                        strategy["status"] = "cancelled"
                self._invalidate_review(state)
                state["formalization"]["status"] = "active"
                state["phase"] = "formalizing"
                for repair in repairs:
                    self._record_manifest_repair(state, repair["task_id"], [{
                        "code": "critic_representation_repair", "task_ids": [repair["task_id"]],
                        "prerequisite_id": "", "deterministic": False, "message": repair["reason"],
                        "required_action": "Inspect the cited representation; explicitly refine it if necessary, "
                                           "then submit retained or corrected proof code for normal verification.",
                    }], origin="critic", kind=repair["kind"], evidence={
                        "snapshot_id": report["snapshot_id"], "snapshot_sha256": item["snapshot_sha256"],
                        "verdict_id": item["verdict_id"],
                    })
            self._event(state, "critic_verdict", verdict_id=item["verdict_id"], author=author,
                   verdict=verdict, reopen_tasks=task_ids)
        return {"verdict": item, "state": self.load_state(forum_dir)}

    def critic_feedback_for_task(self, state: 'dict', task_id: 'str') -> 'dict':
        """Return historical repair guidance, never a live failure or acceptance gate.

    A mechanical merge/refinement clears task faithfulness pointers, not the
    critic's advice. Recover it from immutable verdict/snapshot pairs instead.
    Source identity and the plan epoch prevent feedback leaking across rechunks;
    ordinary proof, manifest and graph refinements remain in the same epoch.
    """
        result = {"direct": [], "upstream": []}
        tasks = state.get("formal_tasks", {})
        formal = state.get("formalization", {})
        source = self.formal_source(state)
        if (task_id not in tasks or state.get("phase") == "chunking" or self.pending_replan(state)
                or (state.get("replan") or {}).get("status") == "chunking"
                or not source or formal.get("solution_candidate") != source.get("candidate_id")
                or formal.get("solution_sha256") != source.get("sha256")):
            return result
        requirements = {row["id"]: row for row in formal.get("requirements", [])}
        spec = formal.get("spec") or {}
        frozen = formal.get("source_obligations")
        if frozen and self._source_obligations(list(requirements.values()), spec) != frozen:
            return result
        retired = state.get("retired_tasks", {})

        def successors(origin: 'str', visiting: 'frozenset[str]' = frozenset()) -> 'set[str]':
            if origin in visiting:
                return set()
            if origin in tasks:
                return {origin}
            row = retired.get(origin, {})
            children = row.get("replaced_by", [])
            if not isinstance(children, list) or any(not isinstance(key, str) for key in children):
                return set()
            return {key for child in children for key in successors(child, visiting | {origin})}

        dependency_cache = {}

        def dependencies_of(target: 'str') -> 'set[str]':
            if target not in dependency_cache:
                dependencies, pending = set(), list(tasks[target].get("dependencies", []))
                while pending:
                    key = pending.pop()
                    if key in dependencies or key not in tasks or key == target:
                        continue
                    dependencies.add(key)
                    pending.extend(tasks[key].get("dependencies", []))
                dependency_cache[target] = dependencies
            return dependency_cache[target]

        latest_status, decided = {}, set()
        for verdict in reversed(state.get("critic_verdicts", [])):
            snapshot_id = verdict.get("snapshot_id")
            snapshot = state.get("review_snapshots", {}).get(snapshot_id)
            if (not isinstance(snapshot, dict) or snapshot.get("snapshot_id") != snapshot_id
                    or verdict.get("snapshot_sha256") != self._report_digest(snapshot)
                    or verdict.get("main_sha") != snapshot.get("main_sha")
                    or snapshot.get("solution_candidate") != source["candidate_id"]
                    or snapshot.get("solution_sha256") != source["sha256"]
                    or snapshot.get("formalization_revision") != formal.get("revision")
                    or verdict.get("verdict") not in {"approved", "lean_reopen"}):
                continue
            try:
                review = self.SemanticReview.model_validate(verdict.get("review")).model_dump()
            except (TypeError, ValueError):
                continue
            if review["snapshot_id"] != snapshot_id:
                continue
            for entry in review["requirements"]:
                requirement_id = entry["requirement_id"]
                if requirement_id in decided or requirement_id not in requirements:
                    continue
                latest_status.setdefault(requirement_id, entry["status"])
                if entry["status"] == "not_checked":
                    continue  # Neither a partial review nor its omission resolves a prior failure.
                decided.add(requirement_id)
                if entry["status"] == "pass" or verdict["verdict"] != "lean_reopen":
                    continue
                requirement_tasks = set(requirements[requirement_id].get("tasks", []))
                if not requirement_tasks or requirement_tasks - tasks.keys():
                    continue
                # A critic may explicitly reopen a provider to repair its consumer's
                # failed requirement. Dependency reachability explains that mapping;
                # it does not authorize assigning any non-reopened provider.
                supporting_tasks = requirement_tasks | {
                    key for consumer in requirement_tasks for key in dependencies_of(consumer)
                }
                original_targets, repair_targets = set(), set()
                for origin in verdict.get("reopen_tasks", []):
                    mapped = successors(origin) & supporting_tasks
                    original_reopened = set(verdict.get("original_reopen_occurrences", []))
                    native_originals = set(snapshot.get("migration_review", {}).get("original_occurrences", []))
                    new_original_task = bool(original_reopened <= native_originals and any(
                        original_reopened.intersection(tasks[key].get("migration", {}).get("original_ids", []))
                        for key in mapped))
                    if (origin in snapshot.get("task_statuses", {}) or new_original_task) and mapped:
                        original_targets.add(origin)
                        repair_targets.update(mapped)
                if task_id in repair_targets:
                    scope = "direct"
                elif dependencies_of(task_id) & repair_targets:
                    scope = "upstream"
                else:
                    continue  # Shared requirements alone do not reassign another task's repair.
                result[scope].append({
                    "task_ids": sorted(repair_targets), "origin_task_ids": sorted(original_targets),
                    "requirement_task_ids": sorted(requirement_tasks), "requirement_id": requirement_id,
                    "rationale": entry["rationale"], "argument_rationale": entry["argument_rationale"],
                    "declarations": list(entry["declarations"]),
                    "checked_anchor_ids": list(entry["checked_anchor_ids"]),
                    "checked_prerequisite_ids": list(entry["checked_prerequisite_ids"]),
                    "repair_steps": list(entry["repair_steps"]), "verdict_id": verdict.get("verdict_id"),
                    "snapshot_id": snapshot_id, "reviewed_main_sha": snapshot.get("main_sha"),
                    "latest_review_status": latest_status[requirement_id],
                    "summary": verdict.get("summary", ""), "evidence": verdict.get("evidence", ""),
                    "scope_rationale": review["scope_rationale"], "scope": scope, "historical": True,
                    "mapping_changed": (verdict.get("requirements_sha256") != self._report_digest(formal.get("requirements", []))
                                        or snapshot.get("spec_sha256") != self.digest(spec)),
                    "shared_guidance": len(requirement_tasks) > 1 or len(repair_targets) > 1,
                    "lineage_inherited": bool(repair_targets - original_targets),
                    "dependency_provider_task_ids": sorted(repair_targets - requirement_tasks),
                })
        for rows in result.values():
            rows.sort(key=lambda row: row["requirement_id"])
        return deepcopy(result)

    def _validate_semantic_review(self, state: 'dict', review: 'dict', *, approved: 'bool', author: 'str' = "") -> 'None':
        ledger = {item["id"]: item for item in state["formalization"]["requirements"]}
        seen = set()
        declarations = state["formalization"]["review_snapshot"]["declarations"]
        for entry in review["requirements"]:
            requirement_id = entry["requirement_id"]
            if requirement_id not in ledger:
                raise ValueError(f"unknown reviewed requirement '{requirement_id}'")
            if requirement_id in seen:
                raise ValueError(f"duplicate reviewed requirement '{requirement_id}'")
            seen.add(requirement_id)
            if not entry["rationale"].strip() or not entry["argument_rationale"].strip():
                raise ValueError("requirement statement and argument review rationales are required")
            anchors = entry["checked_anchor_ids"]
            expected_anchors = set(ledger[requirement_id]["anchor_ids"])
            if len(anchors) != len(set(anchors)) or set(anchors) - expected_anchors:
                raise ValueError(
                    f"requirement {requirement_id}: checked_anchor_ids must be unique "
                    f"and drawn from {sorted(expected_anchors)}; received {anchors}"
                )
            if approved and set(anchors) != expected_anchors:
                raise ValueError("approval requires checking every requirement source anchor")
            spec = state["formalization"]["spec"]
            expected_prerequisites = {
                key for argument in spec.get("arguments", [])
                if argument.get("requirement_id") == requirement_id
                for key in argument.get("prerequisites", [])
            } | {row["id"] for row in spec.get("prerequisites", [])
                 if set(row.get("needed_by", [])) & set(ledger[requirement_id]["tasks"])}
            checked_prerequisites = entry.get("checked_prerequisite_ids", [])
            if (len(checked_prerequisites) != len(set(checked_prerequisites))
                    or set(checked_prerequisites) - expected_prerequisites):
                raise ValueError(f"requirement {requirement_id}: checked_prerequisite_ids must be unique "
                                 f"and drawn from {sorted(expected_prerequisites)}")
            if (approved or entry["status"] == "pass") and set(checked_prerequisites) != expected_prerequisites:
                raise ValueError(f"requirement {requirement_id}: a passing review must check every source "
                                 f"prerequisite {sorted(expected_prerequisites)} and explain their use "
                                 "in argument_rationale")
            refs = entry["declarations"]
            if len(refs) != len(set(refs)):
                raise ValueError("requirement review has duplicate declaration references")
            original_outputs = self._migration_requirement_outputs(state, ledger[requirement_id])
            for declaration in refs:
                if original_outputs is not None:
                    if declaration not in original_outputs:
                        raise ValueError(f"declaration '{declaration}' is unrelated to original requirement '{requirement_id}'")
                    continue
                if declaration not in declarations:
                    raise ValueError(f"unknown reviewed declaration '{declaration}'")
                if declarations[declaration] not in ledger[requirement_id]["tasks"]:
                    raise ValueError(f"declaration '{declaration}' is unrelated to requirement '{requirement_id}'")
            if approved and (entry["status"] != "pass" or (not refs and original_outputs != set())):
                raise ValueError("approval requires every requirement to pass with declaration references")
            if approved and state["formalization"]["contract"].get("version") == 3:
                expected_outputs = (original_outputs if original_outputs is not None else
                                    {row["declaration"] for task_id in ledger[requirement_id]["tasks"]
                                     for row in state["formal_tasks"][task_id].get("outputs", [])})
                if set(refs) != expected_outputs:
                    raise ValueError("approval must review every adopted output, including definitions, for the requirement")
        if approved and seen != set(ledger):
            raise ValueError("approval requires exact coverage of every requirement")
        if not review["scope_rationale"].strip():
            raise ValueError("review requires a rationale for source scope and exclusions")
        adopted = {key for row in state["formalization"]["spec"]["arguments"] for key in row["repair_ids"]}
        reviewed = set()
        for entry in review["repair_reviews"]:
            key = entry["repair_id"]
            if key not in adopted or key in reviewed or not entry["rationale"].strip():
                raise ValueError("repair review has unknown/duplicate repair or missing rationale")
            reviewed.add(key)
            if approved and self.author_key(state["source_repairs"][key]["author"]) == self.author_key(author):
                raise ValueError("source repairs require an independent critic, not their proposal author")
            if approved and entry["status"] != "pass":
                raise ValueError("approval requires every adopted source repair to pass independent review")
        if approved and reviewed != adopted:
            raise ValueError("approval requires exact coverage of every adopted source repair")


bump_state = State()


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


class CacheUnavailable(workspace.CacheUnavailable):
    """Report a failure to store the bump import data."""


class Workspace(workspace.Workspace):
    """Run project jobs and inspect the Lean workspace for Bump."""

    PIPELINE = "bump"
    __file__ = __file__
    subprocess = subprocess
    time = time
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

    _cancellation: 'ContextVar[Event | None]' = ContextVar("bump_job_cancellation", default=None)
    _held_build_locks: 'ContextVar[tuple]' = ContextVar("bump_build_locks", default=())

    def _build_lock(self, project_root: 'Path'):
        """Get exclusive access to the build."""
        return self.workspace.build_lock(project_root, "bump", self._cancellation, self.check_cancelled, self._held_build_locks)

    def _stream_output(self, proc, callback, input_text=None):
        """Send new output to the caller during the build."""
        return self.workspace.stream_output(self.check_cancelled, proc, callback, input_text)

    def process_identity(self, pid: 'int') -> 'dict | None':
        """Read the Linux process identity. Return None if the data is incomplete."""
        try:
            namespace = os.stat(f"/proc/{pid}/ns/pid").st_ino
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            ticks = int(fields[19])
            if not boot:
                return None
            return {"pid_namespace": namespace, "boot_id": boot, "start_ticks": ticks}
        except (OSError, ValueError, IndexError):
            return None

    def _live_owned_record(self, record: 'dict') -> 'bool':
        """Check the namespace, boot ID, process start time and group."""
        try:
            pid = int(record["pid"])
            if pid <= 1:
                return False
            current_namespace = os.stat("/proc/self/ns/pid").st_ino
            if record.get("pid_namespace") != current_namespace:
                return False
            identity = self.process_identity(pid)
            return bool(identity and all(record.get(key) == value for key, value in identity.items())
                        and (not record.get("pgid") or os.getpgid(pid) == record["pgid"]))
        except (OSError, KeyError, TypeError, ValueError):
            return False

    def _resolve_tool(self, args: 'list[str]', project_root: 'Path', cwd: 'Path | None') -> 'None':
        """Use the executable from the setup record before the Lake environment variable."""
        if args and args[0] in {"lake", "lean"}:
            selected = ""
            setup_path = Path(cwd or project_root) / ".unity" / "bump" / "setup.json"
            if setup_path.is_file():
                setup = json.loads(setup_path.read_text())
                if setup.get("schema") == "compiler-migration-v2":
                    selected = setup.get("toolchain", {}).get(args[0], {}).get("executable", "")
            receipt_selected = bool(selected)
            selected = selected or (os.environ.get("UNITY_REAL_LAKE", "").strip() if args[0] == "lake" else "")
            self.workspace.bind_executable(args, selected, "Invalid configured Bump toolchain executable"
                                 if receipt_selected else "Invalid UNITY_REAL_LAKE executable")

    def _add_identity(self, record: 'dict', pid: 'int') -> 'None':
        """Add the process identity and worker session to the job record."""
        identity = self.process_identity(pid)
        if identity:
            record.update(identity)
        session = os.environ.get("UNITY_BUMP_WORKER_SESSION", "")
        if session:
            record["worker_session"] = session

    def _close_record(self, record_path: 'Path', record: 'dict', proc, client_group: 'bool') -> 'None':
        """Record closure only after the process and its private group stop."""
        job_id = record["job_id"]
        closed = proc.poll() is not None
        if closed and os.name == "posix" and not client_group:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                closed = False
            else:
                closed = False
        if closed and record_path.exists():
            if not client_group and record.get("worker_session"):
                certificate_dir = record_path.parent / "closed"
                certificate_dir.mkdir(exist_ok=True)
                certificate = {"record_sha256": hashlib.sha256(record_path.read_bytes()).hexdigest(),
                               "job_id": job_id, "worker_session": record.get("worker_session"),
                               "group_empty": True, "closed_at": time.time()}
                destination = certificate_dir / (job_id + ".json")
                temporary = destination.with_suffix(".tmp")
                temporary.write_text(json.dumps(certificate, sort_keys=True))
                os.replace(temporary, destination)
            record_path.unlink(missing_ok=True)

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
        on_output=None,
    ) -> 'subprocess.CompletedProcess':
        """Run one registered job with the cancellation state of this pipeline."""
        return self.workspace.run(
            self, project_root, args, cwd=cwd, owner=owner, task_id=task_id,
            serialize_build=serialize_build, timings=timings, passthrough_stdio=passthrough_stdio, input=input,
            on_output=on_output, resolve=self._resolve_tool, add_identity=self._add_identity, close_record=self._close_record,
        )

    def terminate(self, project_root: 'Path', *, owner: 'str | None' = None) -> 'int':
        """Stop only processes with a verified identity. Keep records that fail the check."""
        directory = self._jobs_dir(project_root)
        records = []
        for path in directory.glob("*.json"):
            if path.is_symlink():
                continue
            try:
                record = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if (owner is None or record.get("owner") == owner) and self._live_owned_record(record):
                records.append((path, record))
        # A pidfd binds each signal to the same process even if its numeric PID is
        # reused between validation and delivery. A saved PGID alone cannot be
        # pinned, so never signal a saved group by number.
        if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            return 0
        signalled = set()
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for path, record in records:
                if not path.exists() or not self._live_owned_record(record):
                    continue
                try:
                    fd = os.pidfd_open(int(record["pid"]), 0)
                except OSError:
                    continue
                try:
                    if not self._live_owned_record(record):
                        continue
                    signal.pidfd_send_signal(fd, sig)
                    signalled.add(str(path))
                except (ProcessLookupError, PermissionError):
                    pass
                finally:
                    os.close(fd)
            if sig == signal.SIGTERM and signalled:
                time.sleep(0.25)
        return len(signalled)

    def publish(self, root: 'Path', key: 'str', report: 'dict', before: 'dict | None') -> 'dict | None':
        """Save the bump report if the input hashes agree."""
        return self.workspace.publish("bump", CacheUnavailable, root, key, report, before)

    def compiled_receipt(self, root: 'Path', identity: 'dict | None') -> 'dict | None':
        """Store the list of compiled inputs for bump."""
        return self.workspace.compiled_receipt("bump", root, identity)

    def _toolchain_identity(self, root: 'Path', *, name: 'str', lake_args=()) -> 'dict':
        """Read the toolchain identity for this project."""
        return self.workspace.toolchain_identity(self._run_native, root, name=name, lake_args=lake_args)

    def _checked_options(self, values):
        """Check the Lake options after the source file is available."""
        checked_lake_args = bump_dependencies.checked_lake_args

        return checked_lake_args(values)

    def executable(
        self, root: 'Path',
        source: 'Path',
        *,
        name: 'str',
        link_args: 'tuple[str, ...]' = (),
        timings: 'dict | None' = None,
        lake_args=(),
    ) -> 'Path':
        """Get the native inspector for this source and toolchain."""
        return self.workspace.executable(
            "bump", self._run_native, self._toolchain_identity, root, source,
            name=name, link_args=link_args, timings=timings,
            lake_args=lake_args, check_options=self._checked_options,
        )

    def _executable(self, root: 'Path', *, timings: 'dict | None' = None, lake_args=()) -> 'Path':
        """Get the native inspector for the local Lean source file."""
        return self.executable(
            root, Path(__file__).with_name("bump_workspace.lean"), name="workspace",
            link_args=("-lLake",), timings=timings, lake_args=lake_args,
        )

    def discover(self, root: 'Path', files: 'list[str]', *, executable: 'Path | None' = None, lake_args=()) -> 'dict':
        """Use the Lake configuration to map Lean files to module names."""
        root = Path(root).resolve()
        files = self._checked_files(root, files) if files != ["--layout-only"] else files
        checked_lake_args = bump_dependencies.checked_lake_args
        lake_args = checked_lake_args(lake_args)
        executable = executable if executable is not None else self._executable(root, lake_args=lake_args)
        return self.workspace.discover(self._run, root, files, executable, lake_args=lake_args, report_reader=self._report)

    def read_imports(self, root: 'Path', files: 'list[str]', *, executable: 'Path | None' = None, lake_args=()) -> 'dict[str, list[str]]':
        """Read direct imports without elaboration. Lean adds Init unless the header has prelude."""
        root = Path(root).resolve()
        files = self._checked_files(root, files)
        if not files:
            return {}
        checked_lake_args = bump_dependencies.checked_lake_args
        lake_args = checked_lake_args(lake_args)
        executable = executable if executable is not None else self._executable(root, lake_args=lake_args)
        return self.workspace.read_imports(self._run, self._report, root, files, executable, lake_args=lake_args)


bump_workspace = Workspace()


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
    inputs = bump_spec
    PIPELINE = "bump"
    __file__ = __file__
    inspector = Path(__file__).with_name("bump_contract.lean")
    artifacts = artifacts
    bump_cache = bump_workspace
    jobs = bump_jobs = bump_workspace
    bump_native = bump_workspace
    bump_workspace = bump_workspace
    library_declarations = staticmethod(bump_spec.library_declarations)
    normalize_outputs = bump_spec.normalize_outputs
    normalize_requirements = bump_spec.normalize_requirements
    normalize_spec = bump_spec.normalize_spec
    task_spec_hash = staticmethod(bump_spec.task_spec_hash)
    _editable_modules = staticmethod(_contract_core._editable_modules)
    _verification_modules = staticmethod(_contract_core._verification_modules)
    ContractEnvironmentError = ContractEnvironmentError
    ContractInspectionError = ContractInspectionError

    def _load_pipeline_delta(self):
        """Get the checks for changes to the original project."""

        return bump_delta

    def _load_project_api(self):
        """Get the checks for the original project."""

        return bump_project

    AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
    _EXCLUDED = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
    _CONFIGS = {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}

    def policy_hash(self) -> 'str':
        """Bind reuse to the current bump checking implementation."""
        directory = Path(__file__).parent
        policy = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in (
            "bump.py", "bump_contract.lean", "bump_workspace.lean", "bump_inventory.lean",
            "core/contract.py", "core/spec.py", "core/runtime.py", "core/state.py",
            "core/workspace.py", "core/project.py", "core/delta.py",
        )}
        return self.digest(policy)

    def workspace_layout(self, root: 'Path') -> 'dict':
        migration_path = root / ".unity" / "bump" / "migration.json"
        if migration_path.is_file():
            migration_layout = bump_migration.workspace_layout
            return migration_layout(root, json.loads(migration_path.read_text()))
        executable = self.bump_workspace._executable(root)
        layout = self.bump_workspace.discover(root, ["--layout-only"], executable=executable)
        files = [str(path.relative_to(root))
                 for path in self.source_files(root, build_dir=layout["build_dir"])
                 if path.suffix == ".lean" and path.name != "lakefile.lean"]
        data = self.bump_workspace.discover(root, files, executable=executable)
        if data.get("issues") or not isinstance(data.get("modules"), dict):
            raise ValueError("Lake module inspection returned errors")
        return data

    def scoped_layout(self, root: 'Path', layout: 'dict', baseline: 'dict | None') -> 'dict':
        """Apply only controller-sealed scope; keep full ownership discoverable."""
        if baseline and baseline.get("policy") == "migration-v1":
            selected = {path: module for module, path in baseline["migration"]["selected_modules"].items()}
            if any(layout["modules"].get(path) != module for path, module in selected.items()):
                raise ValueError("migration selected module ownership changed")
            current = {path: module for path, module in layout["modules"].items()
                       if path in selected or path not in baseline["files"]}
            return {**layout, "verification_modules": current, "editable_modules": current,
                    "project_scope": baseline["project_scope"], "scope_sha256": baseline["migration"]["scope"]["sha256"]}
        if baseline and baseline.get("project_scope") == "changes":
            return bump_delta.apply(root, layout, baseline)
        if not baseline or "verification_scope" not in baseline:
            return layout
        bump_scope = bump_project
        return bump_scope.apply(root, layout, baseline["verification_scope"])

    def project_verification(self, root: 'Path', baseline: 'dict', *, tasks: 'list[dict] | None' = None) -> 'dict | None':
        """Current controller-derived coverage, never an agent's coverage claim."""
        if baseline.get("policy") == "migration-v1":
            coverage = bump_migration.coverage
            return coverage(baseline)
        if baseline.get("project_scope") == "changes":
            layout = self.workspace_layout(root)
            if tasks:
                layout = bump_delta.apply(root, layout, baseline, tasks=tasks)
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
            self, self.bump_jobs, 'bump', root, full=full, layout=layout, task_id=task_id, timings=timings,
            baseline=baseline, tasks=tasks,
        )

    def freeze_formal_contract(self, paths, dag: 'dict') -> 'dict':
        """The legacy scaffold freezer must not replace an existing project."""
        raise ValueError("bump requires a version-3 source plan and existing-project baseline; "
                         "scaffold creation/checkpointing is not supported")

    def _baseline_matches(self, state: 'dict', contract: 'dict') -> 'bool':
        """Bind the accepted contract to the originally captured project context.

    Scope binding may add a one-time selected-target interpretation to the
    baseline, but may never silently capture a new original project.
    """

        original = state.get("project_baseline") or {}
        bound = contract.get("project_baseline") or {}
        if original.get("policy") == "migration-v1" or bound.get("policy") == "migration-v1":
            return (original == bound and bump_project.baseline_is_valid(original)
                    and contract.get("migration_policy") == 1)
        if original.get("version") == 2 or bound.get("version") == 2:
            return (bump_project.baseline_is_valid(original)
                    and bump_project.baseline_is_valid(bound)
                    and bound.get("scope", {}).get("bound") is True
                    and contract.get("inspection_policy") == 2
                    and bump_delta.baseline_matches(original, bound))
        return _contract_core.baseline_matches(bump_project, original, bound)

    def _project_context_issues(self, root: 'Path', contract: 'dict', actual_tasks: 'list[dict]', *,
                                completed: 'set[str]', final: 'bool') -> 'list[str]':
        """Preserve unrelated existing code while allowing scoped proof progress."""

        return _contract_core._project_context_issues(
            self, bump_project, root, contract, actual_tasks, completed=completed, final=final,
        )

    def prepare_source_contract(self, paths, dag: 'dict', *, state: 'dict | None' = None,
                                environment: 'dict | None' = None, main_sha: 'str | None' = None) -> 'dict':
        """Pin an informal plan without generating, building, or inspecting Lean.

    A plan records obligations, not trusted declarations. Only successful exact
    candidate checks can extend ``bindings`` and ``targets`` later.
    """

        state = bump_state.load_state(paths.forum) if state is None else state
        source = bump_state.formal_source(state)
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
        if baseline.get("policy") == "migration-v1":
            prepare_contract = bump_migration.prepare_contract
            return prepare_contract(paths, dag, state=state, environment=environment, main_sha=main_sha)
        return _contract_core.prepare_project_contract(
            self, bump_project, "bump", paths, dag, state, source, chunks, requirements,
            spec, previous_contract, baseline, environment, main_sha,
        )

    def snapshot_is_current(self, paths, state: 'dict', snapshot: 'dict', *, require_complete: 'bool' = True) -> 'bool':
        """Check the review snapshot against the current project."""
        if (state.get("formalization", {}).get("contract") or {}).get("migration_policy") == 1:
            migration_current = bump_migration.snapshot_is_current
            return migration_current(paths, state, snapshot, require_complete=require_complete)

        source_matches = bump_spec.source_matches
        representation_snapshot = bump_representation.snapshot
        repair_digest = bump_state.repair_digest
        return _contract_core.snapshot_is_current(
            self, self.bump_cache, source_matches, representation_snapshot, repair_digest,
            paths, state, snapshot, require_complete=require_complete, project_api=bump_project,
        )

    def verify_final_project(self, paths, state: 'dict') -> 'dict':
        """Verify the final project and save the evidence for review."""
        if (state.get("formalization", {}).get("contract") or {}).get("migration_policy") == 1:
            verify_final = bump_migration.verify_final
            return verify_final(paths, state)

        source_matches = bump_spec.source_matches
        representation_snapshot = bump_representation.snapshot
        interface_available = bump_state.interface_available
        repair_digest = bump_state.repair_digest
        return _contract_core._verify_final_project(
            self, self, self.bump_cache, source_matches, representation_snapshot,
            interface_available, repair_digest, "bump", paths, state, project_api=bump_project,
        )


bump_contract = Contract()


class Project(_project_core.Project):
    """Record the original Bump project. Check the selected modules and the permitted files."""

    jobs = bump_workspace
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
        contract = bump_contract
        if project_scope == "changes":
            if inspection is not None:
                raise ValueError("change-focused baselines do not accept a whole-project inventory")
            return bump_delta.capture(root, target_scope)
        return self._core.capture_baseline(self, root, target_scope, inspection, project_scope=project_scope,
                                      contract=contract, scope_module=self)

    def baseline_errors(self, baseline: 'dict') -> 'list[str]':
        """Give the list of problems in a baseline. An empty list means no problem."""
        if isinstance(baseline, dict) and baseline.get("policy") == "migration-v1":
            migration_errors = bump_migration.baseline_errors
            return migration_errors(baseline)
        if isinstance(baseline, dict) and baseline.get("version") == 2:
            return bump_delta.errors(baseline)
        return self._core.baseline_errors(self, baseline, scope_module=self)

    def capture_migration_baseline(self, root: 'Path', *, migration: 'dict', original_index: 'dict') -> 'dict':
        """Bind the original universe and the target environment that was prepared separately."""
        capture_baseline = bump_migration.capture_baseline
        return capture_baseline(root, migration=migration, original_index=original_index)

    def require_pinned_inputs(self, root: 'Path', baseline: 'dict', *, allowed_new_paths=()) -> 'None':
        """Do a read-only check of a trusted project snapshot before Lake runs.

    Examine the configuration bytes before the dependency manifest is read.
    Examine the dependency sources before Lake configuration or elaboration runs.
    This is a preservation check. It is not a sandbox for hostile Lean code.
    """
        contract = bump_contract
        if baseline.get("policy") == "migration-v1":
            require_inputs = bump_migration.require_inputs
            require_inputs(root, baseline, allowed_new_paths=allowed_new_paths)
            return
        root, allowed, writable = self._core.require_pinned_inputs(self, root, baseline,
                                                              allowed_new_paths=allowed_new_paths,
                                                              contract=contract, scope_module=self)
        if baseline.get("version") == 2:
            self._core.require_no_new_inputs(contract, root, baseline, allowed)
            bump_delta.require_source_edits(root, baseline, allowed_new_paths=writable)

    def bind_scope(self, baseline: 'dict', dag: 'dict', *, root: 'Path | None' = None) -> 'dict':
        """Bind a natural-language scope to the exact existing names in the plan. Do this one time.

    The binding gives completion rights only to holes that existed before.
    The independent critic still decides if those names agree with the words of the user.
    """
        if baseline.get("policy") == "migration-v1":
            if self.baseline_errors(baseline):
                raise ValueError("invalid original migration baseline")
            return copy.deepcopy(baseline)
        errors = self.baseline_errors(baseline)
        if errors:
            raise ValueError("; ".join(errors))
        if baseline.get("version") == 2:
            return bump_delta.bind_scope(root, baseline, dag)
        return self._core.bind_scope(self, baseline, dag)

    def validate_baseline(self, root: 'Path', baseline: 'dict', inspection: 'dict | None' = None, *,
                          final: 'bool' = False, allowed_new_paths=(), allowed_incomplete_declarations=(),
                          claimed_declarations=None, allowed_incomplete_files=None) -> 'list[str]':
        """Examine the preservation of the original project. Do not change the sources or the Git state.

    The caller builds fresh inputs before the inspection. The approved new paths
    and placeholder names must come from manifests that the controller validated.
    They must not come from unchecked text.
    """
        contract = bump_contract
        errors = self.baseline_errors(baseline)
        if errors:
            return errors
        root = Path(root).resolve()
        if baseline.get("policy") == "migration-v1":
            try:
                bump_migration.require_inputs(root, baseline, allowed_new_paths=allowed_new_paths)
                return []
            except ValueError as exc:
                return [str(exc)]
        if baseline.get("version") == 2:
            return bump_delta.validate(root, baseline, inspection, final=final,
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
        if (baseline or {}).get("policy") == "migration-v1":
            baseline_errors = bump_migration.baseline_errors
            issues = baseline_errors(baseline)
            if issues:
                raise ValueError("; ".join(issues))
            return baseline["project_scope"]
        if self._core.changes_requested(baseline):
            issues = bump_delta.baseline_errors(baseline)
            if issues:
                raise ValueError("; ".join(issues))
            return "changes"
        return self._core.mode(self, baseline)

    def require_writable_paths(self, baseline: 'dict', paths) -> 'None':
        """Do a pure check before application: a manifest cannot unfreeze an existing auxiliary file.

    New paths still need native ownership by a selected library after application.
    This fast check does not make ownership from directory prefixes.
    """
        if baseline.get("policy") == "migration-v1":
            selected = set(baseline["migration"]["selected_modules"].values())
            for path in paths:
                if not self._path(path) or (path in baseline["files"] and path not in selected):
                    raise ValueError("source is outside the original migration scope: " + str(path))
            return
        return self._core.require_writable_paths(self, baseline, paths)


bump_project = Project()


class Delta(_delta_core.Delta):
    """Compare changes with the original Git revision for Bump. Check each module in its own import
environment."""

    project = bump_project
    contract = bump_contract
    subprocess = subprocess
    tarfile = tarfile
    tempfile = tempfile
    _core = _delta_core
    POLICY = "changes-v1"

    def errors(self, baseline: 'dict') -> 'list[str]':
        """Give the list of problems in a change-focused baseline. An empty list means no problem."""
        project = bump_project
        return self._core.errors(self, baseline, project=project)

    def baseline_origin_matches(self, original: 'dict', bound: 'dict') -> 'bool':
        """Tell if a bound baseline comes from the original baseline without other changes."""
        return self._core.baseline_origin_matches(self, original, bound)

    baseline_matches = baseline_origin_matches
    baseline_errors = errors

    def capture(self, root: 'Path', target_scope: 'str') -> 'dict':
        """Build and seal a change-focused baseline of a clean project."""
        contract = bump_contract
        project = bump_project
        bump_scope = bump_project
        return self._core.capture(self, root, target_scope, contract=contract, project=project, scope_module=bump_scope)

    def verification_modules(self, root: 'Path', baseline: 'dict', layout: 'dict', tasks=None) -> 'dict':
        """Give the exact changed and new modules and the modules that import them.

    The result does not include sibling modules.
    """
        contract = bump_contract
        bump_scope = bump_project
        return self._core.verification_modules(root, baseline, layout, tasks, contract=contract, scope_module=bump_scope)

    def original_context(self, root: 'Path', baseline: 'dict', module: 'str') -> 'dict':
        """Inspect only the immutable Git sources. Use separate root build artifacts."""
        contract = bump_contract
        project = bump_project
        return self._core.original_context(self, root, baseline, module, contract=contract, project=project,
                                      cache_name="bump-original-contexts")


bump_delta = Delta()


class DependencyError(ValueError):
    """A dependency/configuration task needs intervention before continuing."""


class Dependencies:
    """Resolve Bump dependencies and coordinate changes to dependent projects. Use the build lock
during configuration changes."""

    tarfile = tarfile
    artifacts = artifacts
    bump_jobs = bump_workspace
    DependencyError = DependencyError
    SCHEMA = "compiler-migration-v2"
    _COMMIT = re.compile(r"[0-9a-fA-F]{40}")
    _NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_'.-]*")
    _VERSION = re.compile(r"(?:leanprover/lean4:)?(?:v[0-9]+\.[0-9]+\.[0-9]+(?:-rc[0-9]+)?|nightly-[0-9]{4}-[0-9]{2}-[0-9]{2})")
    _transactions: 'ContextVar[frozenset[tuple[str, int]]]' = ContextVar("bump_configuration_transactions", default=frozenset())

    def normalize_version(self, version: 'str') -> 'str':
        if not isinstance(version, str) or not self._VERSION.fullmatch(version):
            raise ValueError("Bump requires an exact Lean release or dated nightly")
        return version if ":" in version else "leanprover/lean4:" + version

    def checked_lake_args(self, values=()) -> 'list[str]':
        """Configuration options only; do not permit cwd/toolchain/command overrides."""
        result = list(values)
        if any(not isinstance(value, str) or not re.fullmatch(r"-K[A-Za-z_][A-Za-z0-9_.-]*=[^\x00\r\n]*", value)
               for value in result):
            raise DependencyError("Bump Lake arguments must be explicit -Kkey=value configuration options")
        keys = [value.partition("=")[0] for value in result]
        if len(set(keys)) != len(keys):
            raise DependencyError("Bump Lake configuration options must have unique keys")
        return result

    def parse_dependency_pins(self, values) -> 'dict[str, str]':
        result = {}
        for value in values:
            name, separator, revision = value.partition("=")
            if (not separator or not self._NAME.fullmatch(name) or name in result
                    or not (self._COMMIT.fullmatch(revision) or self._VERSION.fullmatch(revision))):
                raise ValueError("dependencies require unique NAME=COMMIT or NAME=VERSION pins")
            result[name] = revision
        return result

    def _write_json(self, path: 'Path', value: 'dict') -> 'None':
        path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts._atomic_write(path, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode())

    def _local_path(self, root: 'Path', value: 'str', *, exists: 'bool' = False) -> 'Path':
        if not isinstance(value, str) or not value or "\x00" in value:
            raise DependencyError("missing project-local dependency path")
        path = Path(value)
        root = Path(root).resolve()
        target = root / path
        if (path.is_absolute() or ".." in path.parts or path.as_posix() != value
                or target == root or not target.resolve().is_relative_to(root)
                or any((root / Path(*path.parts[:n])).is_symlink() for n in range(1, len(path.parts) + 1))
                or (exists and not target.is_dir())):
            raise DependencyError("dependency path must be canonical, project-local and not a symlink")
        return target

    def read_manifest(self, root: 'Path', *, required: 'bool' = True, direct_names: 'frozenset[str] | None' = None) -> 'dict':
        """Read Git or local-path packages; transitive changes are legitimate."""
        root = Path(root).resolve()
        path = root / "lake-manifest.json"
        if not path.exists() and not required:
            return {"packages": []}
        if path.is_symlink() or not path.is_file():
            raise DependencyError("Lake manifest must be a regular project file")
        data = json.loads(path.read_text())
        packages = data.get("packages")
        if not isinstance(packages, list):
            raise DependencyError("Lake manifest has no package list")
        packages_dir = self._local_path(root, data.get("packagesDir", ".lake/packages"))
        seen = set()
        for row in packages:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"]:
                raise DependencyError("Lake manifest has an invalid package name")
            name = row["name"]
            if name in seen or any(char in name for char in ("/", "\\", "\x00")) or name in {".", ".."}:
                raise DependencyError("Lake manifest package names must be unique and local")
            seen.add(name)
            if row.get("type") == "git":
                if not self._COMMIT.fullmatch(str(row.get("rev", ""))) or not isinstance(row.get("url"), str):
                    raise DependencyError("Git dependency lacks a resolved revision or repository")
                self._repository(row["url"])
                subdir = row.get("subDir")
                if subdir:
                    self._local_path(root, subdir)
            elif row.get("type") == "path":
                target = self._local_path(root, row.get("dir", row.get("path", "")))
                may_be_missing = (direct_names is not None and name not in direct_names and row.get("inherited") is True
                                  and target != packages_dir and target.is_relative_to(packages_dir)
                                  and all(not parent.exists() or parent.is_dir()
                                          for parent in (target, *target.parents) if parent.is_relative_to(root)))
                if not target.is_dir() and (not may_be_missing or target.exists()):
                    raise DependencyError("dependency path must be canonical, project-local and not a symlink")
            else:
                raise DependencyError("unsupported Lake dependency type")
        return data

    @contextmanager
    def configuration_transaction(self, root: 'Path'):
        """Serialize the entire edit/update/check sequence against all builds.

    Nested calls on the same thread share the lock.  Subprocesses launched while
    inside this transaction must use ``serialize_build=False``.
    """
        project = str(Path(root).resolve())
        key = (project, get_ident())
        held = self._transactions.get()
        if key in held:
            yield
            return
        with self.bump_jobs._build_lock(Path(project)):
            token = self._transactions.set(held | {key})
            try:
                yield
            finally:
                self._transactions.reset(token)

    def _run(self, root: 'Path', args: 'list[str]', *, task_id: 'str' = "dependencies"):
        return self.bump_jobs.run(root, args, cwd=root, task_id=task_id, serialize_build=False)

    def _repository(self, value: 'str') -> 'str':
        # Git supports local paths, HTTPS and scp-style SSH locations. Never accept
        # options or executable remote-helper transports such as ext::.
        if (not isinstance(value, str) or not value or value.startswith("-")
                or any(char in value for char in ("\x00", "\n", "\r"))
                or "::" in value or value.startswith("file://") and "@" in value):
            raise DependencyError("invalid dependency repository")
        return value

    def discover_compatible_ref(self, root: 'Path', repository: 'str', version: 'str') -> 'dict':
        """Discover an exact upstream release; an absent tag is not a build result."""
        version = self.normalize_version(version).split(":", 1)[1]
        repository = self._repository(repository)
        ref = "refs/tags/" + version
        result = self._run(root, ["git", "ls-remote", "--tags", "--", repository, ref, ref + "^{}"],
                      task_id="dependency-release-lookup")
        if result.returncode:
            return {"status": "lookup_failed", "repository": repository, "version": version}
        refs = {parts[1]: parts[0] for line in result.stdout.splitlines()
                if len(parts := line.split()) == 2 and self._COMMIT.fullmatch(parts[0])}
        revision = refs.get(ref + "^{}", refs.get(ref))
        return {"status": "matching_release" if revision else "no_matching_release", "repository": repository,
                "version": version, "revision": revision, "ref": ref if revision else None}

    def resolve_source_revision(self, root: 'Path', repository: 'str', ref: 'str | None' = None) -> 'str':
        """Resolve the dependency's current source when no old manifest exists."""
        if ref and self._COMMIT.fullmatch(ref):
            return ref.lower()
        if ref and (ref.startswith("-") or any(c in ref for c in "\x00\r\n")):
            raise DependencyError("invalid dependency source revision")
        repository = self._repository(repository)
        requested = ["HEAD"] if not ref else [ref, "refs/tags/" + ref, "refs/tags/" + ref + "^{}", "refs/heads/" + ref]
        result = self._run(root, ["git", "ls-remote", "--", repository, *requested], task_id="dependency-source-lookup")
        if result.returncode:
            raise DependencyError("could not resolve dependency source revision")
        refs = {row[1]: row[0] for line in result.stdout.splitlines()
                if len(row := line.split()) == 2 and self._COMMIT.fullmatch(row[0])}
        if ref and "refs/tags/" + ref + "^{}" in refs:
            return refs["refs/tags/" + ref + "^{}"].lower()
        revisions = set(refs.values())
        if len(revisions) != 1:
            raise DependencyError("dependency source revision is missing or ambiguous")
        return revisions.pop().lower()

    def _lakefile(self, root: 'Path') -> 'Path':
        files = [root / name for name in ("lakefile.toml", "lakefile.lean") if (root / name).is_file()]
        if len(files) != 1 or files[0].is_symlink():
            raise DependencyError("Bump requires exactly one regular Lake configuration")
        return files[0]

    def _lean_requirements(self, source: 'str') -> 'list[dict]':
        # The compiler remains authoritative. This conservative editor handles
        # ordinary literal Git/path requirements; executable declarations are
        # assigned to a configuration agent instead of guessed at.
        _strip_comments = bump_preparation._strip_comments
        masked = _strip_comments(source)
        pattern = re.compile(r'(?m)^require[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_\'.-]*)[ \t]+from[ \t]+'
                             r'(?:(?:git[ \t]*(?:\n[ \t]+)?)?(?P<url>"[^"\\\r\n]+"))'
                             r'(?:[ \t]*(?:\n[ \t]+)?@[ \t]*(?:\n[ \t]+)?(?P<rev>"[^"\\\r\n]+"))?'
                             r'[ \t]*(?:--[^\r\n]*)?(?=\r?$)')
        rows = []
        for match in pattern.finditer(source):
            if not re.search(r"\brequire\b", masked[match.start():match.end()]):
                continue
            following = next((line for line in masked[match.end():].splitlines() if line.strip()), "")
            if following and (following[0].isspace() or re.match(r"(?:@|with\b|where\b)", following)):
                continue
            rows.append({"name": match["name"], "git": json.loads(match["url"]) if "from git" in
                         re.sub(r"\s+", " ", match[0]) else None,
                         "path": json.loads(match["url"]) if "from git" not in re.sub(r"\s+", " ", match[0]) else None,
                         "rev": json.loads(match["rev"]) if match["rev"] else None,
                         "start": match.start(), "end": match.end()})
        return rows

    def direct_requirements(self, root: 'Path') -> 'list[dict]':
        path = self._lakefile(Path(root))
        if path.suffix == ".toml":
            rows = tomllib.loads(path.read_text()).get("require", [])
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise DependencyError("Lake TOML requirements are not a table array")
            return rows
        return self._lean_requirements(path.read_text())

    def edit_requirement(self, root: 'Path', name: 'str', *, revision: 'str | None' = None, path: 'str | None' = None) -> 'None':
        """Edit only a known literal direct requirement, never arbitrary Lean code."""
        if not self._NAME.fullmatch(name) or (revision is None) == (path is None):
            raise DependencyError("require exactly one dependency revision or local path")
        if revision is not None and (not isinstance(revision, str) or any(c in revision for c in "\n\r\x00")):
            raise DependencyError("invalid dependency revision")
        root = Path(root)
        if path is not None:
            self._local_path(root, path, exists=True)
        config = self._lakefile(root)
        source = config.read_text()
        if config.suffix == ".lean":
            rows = [row for row in self._lean_requirements(source) if row["name"] == name]
            if len(rows) != 1 or (revision is not None and not rows[0]["git"]):
                raise DependencyError("configuration task needed for nonliteral Lean requirement: " + name)
            row = rows[0]
            updated = (f"require {name} from {json.dumps(path)}" if path is not None else
                       f"require {name} from git {json.dumps(row['git'])} @ {json.dumps(revision)}")
            source = source[:row["start"]] + updated + source[row["end"]:]
        else:
            parsed = tomllib.loads(source)
            rows = [row for row in parsed.get("require", []) if row.get("name") == name]
            if len(rows) != 1 or revision is not None and not rows[0].get("git"):
                raise DependencyError("dependency is not a direct Git requirement: " + name)
            blocks = list(re.finditer(r"(?m)^\s*\[\[require\]\]\s*(?:#.*)?$", source))
            replacements = []
            for block in blocks:
                next_table = re.search(r"(?m)^\s*\[", source[block.end():])
                end = block.end() + next_table.start() if next_table else len(source)
                content = source[block.end():end]
                row = tomllib.loads("[[require]]" + content)["require"][0]
                if row.get("name") != name:
                    continue
                key, value = ("path", path) if path is not None else ("rev", revision)
                removal = {"git", "rev", "path", "subDir"} if path is not None else {"rev"}
                for field in removal:
                    matches = list(re.finditer(r"(?m)^\s*" + field + r"\s*=\s*(?:\"[^\"\n]*\"|'[^'\n]*')\s*(?:#.*)?$", content))
                    if field in row and len(matches) != 1:
                        raise DependencyError("configuration task needed for complex TOML dependency field")
                    for match in reversed(matches):
                        content = content[:match.start()] + content[match.end():]
                content = content.rstrip() + "\n" + key + " = " + json.dumps(value) + "\n\n"
                replacements.append((block.end(), end, content))
            if len(replacements) != 1:
                raise DependencyError("ambiguous TOML dependency layout")
            start, end, content = replacements[0]
            source = source[:start] + content + source[end:]
            tomllib.loads(source)
        self.artifacts._atomic_write(config, source.encode())

    def _check_pins(self, manifest: 'dict', pins: 'dict[str, str]') -> 'None':
        rows = {row["name"]: row for row in manifest["packages"]}
        for name, pin in pins.items():
            row = rows.get(name)
            if row is None or row.get("type") != "git" or (
                    row.get("rev", "").lower() != pin.lower() if self._COMMIT.fullmatch(pin)
                    else row.get("inputRev") != pin):
                raise DependencyError("dependency did not resolve its explicit pin: " + name)

    def resolve_dependencies(self, root: 'Path', version: 'str', pins: 'dict[str, str]', *, lake_args=()) -> 'dict':
        """Select matching direct releases, always update, then validate explicit pins.

    No complete old/new package-set equivalence is required. Release manifests
    may legitimately add, remove or change transitives. Missing direct releases
    become explicit child-project candidates, not automatic failed migrations.
    """
        root = Path(root).resolve()
        version = self.normalize_version(version)
        lake_args = self.checked_lake_args(lake_args)
        pins = dict(pins)
        self.parse_dependency_pins([name + "=" + pin for name, pin in pins.items()])
        receipt = {"schema": self.SCHEMA, "status": "pending", "target_version": version,
                   "explicit_pins": pins, "selected_releases": [], "dependency_candidates": [],
                   "lake_args": list(lake_args), "rationale": "matching direct releases and their resolved transitive sets"}
        with self.configuration_transaction(root):
            requirements = self.direct_requirements(root)
            names = [row.get("name") for row in requirements]
            if len(set(names)) != len(names):
                raise DependencyError("duplicate direct dependency requirements")
            # Only inherited packages that Lake has not fetched yet may be absent.
            # Direct requirements must exist even if the old manifest says otherwise.
            before = self.read_manifest(root, required=False, direct_names=frozenset(names))
            receipt["before"] = before
            old = {row["name"]: row for row in before["packages"]}
            unknown = set(pins) - (set(names) | set(old))
            if unknown:
                raise DependencyError("explicit pins name unknown dependencies: " + ", ".join(sorted(unknown)))
            for row in requirements:
                name, repository = row.get("name"), row.get("git")
                if name in pins:
                    self.edit_requirement(root, name, revision=pins[name])
                elif repository:
                    release = self.discover_compatible_ref(root, repository, version)
                    receipt["selected_releases"].append({"name": name, **release})
                    if release["status"] == "matching_release":
                        self.edit_requirement(root, name, revision=release["version"])
                    else:
                        previous = old.get(name, {})
                        revision = previous.get("rev") or self.resolve_source_revision(root, repository, row.get("rev"))
                        receipt["dependency_candidates"].append({"name": name, "repository": repository,
                            "revision": revision, "version": version,
                            "status": "needs_compatibility_check", "reason": release["status"]})
            # Dependency resolution must not restart under a newer compiler or
            # trigger an implicit global toolchain installation behind Bump's back.
            command = ["lake", "--keep-toolchain", *lake_args, "update"]
            result = self._run(root, command, task_id="migration-dependencies")
            receipt.update(command=command, returncode=result.returncode)
            log = self.artifacts.store_text(root / ".unity" / "artifacts", result.stdout + "\n" + result.stderr,
                                       kind="bump_dependency_update", producer="Unity")
            receipt["log_ref"] = {key: log[key] for key in ("artifact_id", "sha256")}
            if result.returncode:
                receipt.update(status="blocked", reason="lake update failed; inspect the dependency update artifact")
            else:
                toolchain = root / "lean-toolchain"
                if toolchain.is_file() and self.normalize_version(toolchain.read_text().strip()) != version:
                    raise DependencyError("dependency update changed the requested Lean toolchain")
                after = self.read_manifest(root)
                receipt["after"] = after
                self._check_pins(after, pins)
                new = {row["name"]: row for row in after["packages"]}
                for candidate in receipt["dependency_candidates"]:
                    current = new.get(candidate["name"])
                    if current and current.get("type") == "git":
                        # An unpinned branch may advance during lake update. Recurse
                        # into the actual selected source, not the prior manifest.
                        candidate["revision"] = current["rev"]
                        candidate["repository"] = current["url"]
                receipt["changes"] = {"added": sorted(new.keys() - old.keys()), "removed": sorted(old.keys() - new.keys()),
                                      "changed": sorted(name for name in new.keys() & old.keys() if new[name] != old[name])}
                receipt["status"] = "resolved"
            history = root / ".unity" / "bump" / "dependency-resolution.json"
            self._write_json(history, receipt)
        return receipt

    def dependency_task(self, registry: 'dict', name: 'str', repository: 'str', revision: 'str', version: 'str', *, parent_id=None) -> 'dict':
        """Deduplicate child work by exact source and reject recursive project cycles."""
        repository = self._repository(repository).rstrip("/")
        if not self._COMMIT.fullmatch(revision):
            raise DependencyError("recursive migration needs an exact dependency revision")
        version = self.normalize_version(version)
        key = hashlib.sha256(json.dumps([repository, revision.lower(), version]).encode()).hexdigest()[:20]
        task_id = "dependency-" + key
        tasks = registry.setdefault("tasks", {})
        if parent_id is not None and parent_id not in tasks:
            raise DependencyError("unknown parent dependency task")
        # Parent links encode the project recursion graph, independent of imports.
        pending, seen = [parent_id] if parent_id else [], set()
        while pending:
            parent = pending.pop()
            if parent in seen:
                continue
            seen.add(parent)
            ancestor = tasks[parent]
            if parent == task_id or (ancestor["repository"] == repository and ancestor["version"] == version):
                raise DependencyError("recursive dependency migration cycle")
            pending.extend(ancestor.get("parents", []))
        task = tasks.setdefault(task_id, {"task_id": task_id, "kind": "dependency", "name": name,
            "repository": repository, "revision": revision.lower(), "version": version,
            "status": "pending", "parents": [], "names": [], "attempts": 0})
        if name not in task["names"]:
            task["names"].append(name)
        if parent_id and parent_id not in task["parents"]:
            task["parents"].append(parent_id)
        return task

    def materialize_dependency(self, root: 'Path', task: 'dict') -> 'Path':
        """Create one owned, exact-revision child checkout; never reset an existing one."""
        root = Path(root).resolve()
        task_id = task.get("task_id", "")
        if not re.fullmatch(r"dependency-[0-9a-f]{20}", task_id) or not self._COMMIT.fullmatch(task.get("revision", "")):
            raise DependencyError("invalid child migration identity")
        target = self._local_path(root, ".unity/bump/dependencies/" + task_id)
        # A shared child can serve several parent projects. Reuse its verified
        # owned workspace, never create a new clone and pretend it is the result.
        if task.get("workspace"):
            recorded = Path(task["workspace"])
            if (not recorded.is_absolute() or recorded.name != task_id
                    or tuple(recorded.parts[-4:-1]) != (".unity", "bump", "dependencies")):
                raise DependencyError("invalid retained dependency workspace path")
            target = self._local_path(recorded.parents[3], ".unity/bump/dependencies/" + task_id, exists=True)
        origin = target / ".unity" / "dependency-origin.json"
        identity = {key: task[key] for key in ("task_id", "repository", "revision", "version")}
        if target.exists():
            if origin.is_symlink() or not origin.is_file() or json.loads(origin.read_text()) != identity:
                raise DependencyError("existing dependency workspace has another owner")
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        journal_path = target.with_suffix(".materialization.json")
        if journal_path.is_symlink():
            raise DependencyError("redirected dependency materialization journal")
        journal = json.loads(journal_path.read_text()) if journal_path.exists() else {
            "schema": self.SCHEMA, "identity": identity, "target": str(target), "attempts": []}
        if (journal.get("schema") != self.SCHEMA or journal.get("identity") != identity
                or journal.get("target") != str(target) or not isinstance(journal.get("attempts"), list)):
            raise DependencyError("dependency materialization journal has another owner")
        # The final pathname is never a half-cloned repository. An interrupted
        # incomplete staging attempt is retained and a new attempt is created.
        # A completed stage can be published without another clone.
        if journal.get("staging"):
            stage = self._local_path(target.parent, journal["staging"])
            staged_origin = stage / ".unity" / "dependency-origin.json"
            if staged_origin.is_file() and not staged_origin.is_symlink():
                if json.loads(staged_origin.read_text()) != identity:
                    raise DependencyError("staged dependency has another owner")
                head = self._run(stage, ["git", "rev-parse", "HEAD"], task_id=task_id)
                status = self._run(stage, ["git", "status", "--porcelain", "--untracked-files=no"], task_id=task_id)
                if head.returncode or head.stdout.strip() != task["revision"] or status.returncode or status.stdout.strip():
                    raise DependencyError("completed dependency staging changed before publication")
                stage.rename(target)
                journal.update(status="complete")
                self._write_json(journal_path, journal)
                return target
        stage = Path(tempfile.mkdtemp(prefix="." + task_id + "-clone-", dir=target.parent))
        journal["staging"] = stage.name
        journal["attempts"].append(stage.name)
        journal["status"] = "cloning"
        self._write_json(journal_path, journal)
        repository = self._repository(task["repository"])
        result = self._run(root, ["git", "clone", "--no-checkout", "--", repository, str(stage)], task_id=task_id)
        if result.returncode:
            raise DependencyError("dependency clone failed; workspace retained")
        result = self._run(stage, ["git", "checkout", "--detach", task["revision"]], task_id=task_id)
        if result.returncode:
            raise DependencyError("dependency revision checkout failed; workspace retained")
        head = self._run(stage, ["git", "rev-parse", "HEAD"], task_id=task_id)
        if head.returncode or head.stdout.strip().lower() != task["revision"].lower():
            raise DependencyError("dependency checkout revision mismatch")
        self._write_json(stage / ".unity" / "dependency-origin.json", identity)
        stage.rename(target)
        journal.update(status="complete")
        self._write_json(journal_path, journal)
        return target

    def _file_digest(self, handle) -> 'str':
        digest = hashlib.sha256()
        while chunk := handle.read(1024 * 1024):
            self.bump_jobs.check_cancelled()
            digest.update(chunk)
        return digest.hexdigest()

    def _tree_inventory(self, root: 'Path') -> 'dict':
        """Exact ordinary-source inventory; links/special files are never adopted."""
        if root.is_symlink() or not root.is_dir():
            raise DependencyError("vendor publication is not an ordinary directory")
        files = {}
        for path in root.rglob("*"):
            self.bump_jobs.check_cancelled()
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise DependencyError("vendor publication contains a nonregular path")
            if path.is_file():
                with path.open("rb") as handle:
                    files[path.relative_to(root).as_posix()] = {
                        # Git preserves executable status, not umask/read bits.
                        "sha256": self._file_digest(handle), "mode": 0o755 if path.stat().st_mode & 0o100 else 0o644}
        return dict(sorted(files.items()))

    def _vendor_journal(self, parent: 'Path', name: 'str') -> 'Path':
        return self._local_path(parent, ".unity/bump/vendor-publications/" + name + ".json")

    def validate_vendor_publication(self, parent: 'Path', record: 'dict') -> 'None':
        """Revalidate a prior publication without editing files or accepting drift."""
        parent = Path(parent).resolve()
        name = record.get("name", "")
        if not isinstance(name, str) or not self._NAME.fullmatch(name) or record.get("path") != "vendor/" + name:
            raise DependencyError("invalid saved vendor publication")
        journal_path = self._vendor_journal(parent, name)
        if not journal_path.is_file():
            raise DependencyError("vendor publication journal is missing")
        journal = json.loads(journal_path.read_text())
        if (journal.get("schema") != self.SCHEMA or journal.get("record") != record
                or journal.get("parent") != str(parent) or not isinstance(journal.get("files"), dict)):
            raise DependencyError("vendor publication journal disagrees with its exact source")
        destination = self._local_path(parent, record["path"], exists=True)
        if self._tree_inventory(destination) != journal["files"]:
            raise DependencyError("vendored source changed since its verified publication")

    def vendor_dependency(self, parent: 'Path', child: 'Path', name: 'str', *, provenance: 'dict') -> 'dict':
        """Integrate a built child as ordinary tracked source and a relative require.

    Export a committed child snapshot rather than copying live caches, runtime
    configuration or nested Git repositories. Build verification is supplied by
    the controller and bound to that exact commit before this operation.
    """
        if not self._NAME.fullmatch(name):
            raise DependencyError("invalid vendor package name")
        parent, child = Path(parent).resolve(), Path(child).resolve()
        head = self._run(child, ["git", "rev-parse", "HEAD"])
        status = self._run(child, ["git", "status", "--porcelain", "--untracked-files=no"])
        revision = head.stdout.strip()
        if head.returncode or status.returncode or status.stdout.strip() or not self._COMMIT.fullmatch(revision):
            raise DependencyError("commit the child migration before vendoring")
        if (provenance.get("verified_commit") != revision or provenance.get("build_passed") is not True
                or provenance.get("review_approved") is not True):
            raise DependencyError("vendoring requires a successful child build and review at its exact committed revision")
        relative = "vendor/" + name
        destination = self._local_path(parent, relative)
        with self.configuration_transaction(parent):
            record = {**provenance, "name": name, "path": relative, "commit": revision, "schema": self.SCHEMA}
            journal_path = self._vendor_journal(parent, name)
            existing = json.loads(journal_path.read_text()) if journal_path.is_file() else None
            if existing and (existing.get("record") != record or existing.get("parent") != str(parent)
                             or existing.get("schema") != self.SCHEMA):
                raise DependencyError("vendor publication journal has another source identity")
            if destination.exists() and existing is None:
                raise DependencyError("vendor destination already exists; explicit integration required")
            # Archive only committed source. Build the exact inventory before any
            # parent mutation, and stage on the destination filesystem for rename.
            with tempfile.TemporaryDirectory(prefix="unity-bump-vendor-") as scratch:
                archive = Path(scratch) / "source.tar"
                result = self._run(child, ["git", "archive", "--format=tar", "--output=" + str(archive), revision])
                if result.returncode:
                    raise DependencyError("dependency source export failed")
                with tarfile.open(archive) as tar:
                    members = tar.getmembers()
                    expected = {}
                    for member in members:
                        parts = Path(member.name).parts
                        if (not parts or Path(member.name).is_absolute() or ".." in parts
                                or any(p in {".git", ".unity", ".lake"} for p in parts)
                                or not (member.isfile() or member.isdir())):
                            raise DependencyError("dependency archive includes non-source or nonregular paths")
                        if member.name == "unity-bump-provenance.json":
                            raise DependencyError("dependency source already contains reserved root provenance")
                        if member.isfile():
                            with tar.extractfile(member) as handle:
                                expected[member.name] = {
                                    "sha256": self._file_digest(handle), "mode": 0o755 if member.mode & 0o100 else 0o644}
                    if not any(re.match(r"(?i)^(?:licen[cs]e|copying|notice)(?:[._-].*)?$", Path(m.name).name)
                               and m.isfile() for m in members):
                        raise DependencyError("dependency license/provenance needs explicit review before vendoring")
                    provenance_bytes = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode()
                    expected["unity-bump-provenance.json"] = {
                        "sha256": hashlib.sha256(provenance_bytes).hexdigest(), "mode": 0o644}
                    config = self._lakefile(parent)
                    journal = existing or {"schema": self.SCHEMA, "record": record, "parent": str(parent),
                        "files": expected, "config_path": config.name,
                        "config_before_sha256": hashlib.sha256(config.read_bytes()).hexdigest(), "attempts": []}
                    if journal.get("files") != expected or journal.get("config_path") != config.name:
                        raise DependencyError("vendor publication source/configuration identity changed")
                    if not destination.exists():
                        stage_root = self._local_path(parent, ".unity/bump/vendor-staging")
                        stage_root.mkdir(parents=True, exist_ok=True)
                        stage = None
                        if journal.get("staging"):
                            previous = self._local_path(stage_root, journal["staging"])
                            if previous.is_dir() and self._tree_inventory(previous) == expected:
                                stage = previous
                        if stage is None:
                            stage = Path(tempfile.mkdtemp(prefix=name + "-", dir=stage_root))
                            journal["staging"] = stage.name
                            journal["attempts"].append(stage.name)
                            journal["status"] = "extracting"
                            self._write_json(journal_path, journal)
                            tar.extractall(stage, members=members, filter="data")
                            self._write_json(stage / "unity-bump-provenance.json", record)
                            (stage / "unity-bump-provenance.json").chmod(0o600)
                        if self._tree_inventory(stage) != expected:
                            raise DependencyError("staged vendor source differs from the verified archive")
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        stage.rename(destination)
                    self.validate_vendor_publication(parent, record)
            # A crash after rename or after this atomic configuration edit can be
            # resumed without another model run or overwriting any source bytes.
            requirements = [row for row in self.direct_requirements(parent) if row.get("name") == name]
            if len(requirements) != 1:
                raise DependencyError("vendor requirement needs explicit reconciliation")
            if requirements[0].get("path") != relative:
                if hashlib.sha256(config.read_bytes()).hexdigest() != journal["config_before_sha256"]:
                    raise DependencyError("parent configuration changed during vendor publication")
                self.edit_requirement(parent, name, path=relative)
            journal.update(status="complete", config_after_sha256=hashlib.sha256(config.read_bytes()).hexdigest())
            self._write_json(journal_path, journal)
        return record


bump_dependencies = Dependencies()


class Inventory:
    """Record declaration names and dependencies for the migration plan. The inventory cannot confirm a
successful migration."""

    artifacts = artifacts
    bump_jobs = bump_workspace
    bump_native = bump_workspace
    MAX_INDEX_BYTES = 64 * 1024 * 1024

    def digest(self, value) -> 'str':
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                        ensure_ascii=False).encode()).hexdigest()

    def name_key(self, value) -> 'tuple':
        if value == ["anonymous"]:
            return ("anonymous",)
        if not isinstance(value, list) or len(value) != 3 or value[0] not in {"str", "num"}:
            raise ValueError("invalid structural Lean name")
        if (value[0] == "str" and not isinstance(value[2], str)) or (
                value[0] == "num" and (type(value[2]) is not int or value[2] < 0)):
            raise ValueError("invalid structural Lean name component")
        return value[0], self.name_key(value[1]), value[2]

    def occurrence_id(self, module: 'str', name_ast) -> 'str':
        self.name_key(name_ast)
        if not isinstance(module, str) or not module:
            raise ValueError("missing declaration module")
        return "occ-" + self.digest([module, name_ast])

    def _unique(self, pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate native JSON key")
            result[key] = value
        return result

    def read_native_module(self, root: 'Path', module: 'str', *, local_meanings: 'bool' = False,
                           environment: 'dict | None' = None, executable: 'Path | None' = None) -> 'dict':
        root = Path(root).resolve()
        executable = executable or self.bump_native.executable(root, Path(__file__).with_name("bump_inventory.lean"),
                                                           name="inventory")
        command = ["lake", "env", str(executable), module]
        if local_meanings:
            command.append("--local-meanings")
        result = self.bump_jobs.run(root, command, cwd=root, task_id="inventory:" + module,
                               serialize_build=True)
        if result.returncode:
            raise ValueError("native declaration inventory failed: " + module)
        if not local_meanings and len(result.stdout.encode()) > self.MAX_INDEX_BYTES:
            raise ValueError("compact native inventory exceeds size bound")
        report = json.loads(result.stdout, object_pairs_hook=self._unique)
        mode = "local-meanings" if local_meanings else "index"
        if (report.get("schema_version") != 1 or report.get("mode") != mode
                or report.get("module") != module or report.get("declaration_inventory") != "raw-module-constants-v1"
                or not isinstance(report.get("declarations"), list)
                or report.get("raw_declaration_count") != len(report["declarations"])):
            raise ValueError("incomplete native declaration inventory")
        identities = [self.name_key(row["name_ast"]) for row in report["declarations"]]
        if len(set(identities)) != len(identities):
            raise ValueError("duplicate native declaration identity")
        return report

    def assemble_index(self, reports: 'dict', graph: 'dict', source_files: 'dict', *, scope_sha256: 'str',
                       environment: 'dict', native_refs: 'dict | None' = None) -> 'dict':
        if set(reports) != set(graph):
            raise ValueError("selected modules and native reports differ")
        occurrences, modules = {}, {}
        for module, entry in sorted(graph.items()):
            report = reports[module]
            if report.get("mode") != "index" or report.get("raw_declaration_count") != len(report["declarations"]):
                raise ValueError("incomplete or noncompact module inventory")
            ids = []
            for row in report["declarations"]:
                if "meaning" in row or "axioms" in row:
                    raise ValueError("structural closure cannot enter the scheduling inventory")
                key = self.occurrence_id(module, row["name_ast"])
                if key in occurrences:
                    raise ValueError("duplicate original occurrence")
                local, external = [], []
                for reference in row["dependencies"]:
                    self.name_key(reference["name_ast"])
                    if reference["module"] in graph:
                        local.append(self.occurrence_id(reference["module"], reference["name_ast"]))
                    else:
                        external.append(reference)
                path = entry["path"]
                occurrences[key] = {"module": module, "name_ast": row["name_ast"],
                    "display_name": row["display_name"], "kind": row["kind"], "path": path,
                    "source_sha256": source_files[path], "range": row.get("range"),
                    "range_origin": "native" if row.get("range") else "module",
                    "dependencies": sorted(set(local)), "external_dependencies": external,
                    "direct_sorry": row["direct_sorry"], "is_internal": row.get("is_internal", False)}
                ids.append(key)
            modules[module] = {"path": entry["path"], "imports": sorted(set(entry["imports"])),
                "source_sha256": source_files[entry["path"]], "occurrence_ids": sorted(ids),
                "native_artifact_ref": (native_refs or {}).get(module)}
            if "line_lengths" in entry:
                modules[module]["line_lengths"] = list(entry["line_lengths"])
        result = {"schema_version": 1, "kind": "bump-original-index-v1", "modules": modules,
                  "occurrences": occurrences, "environment": environment,
                  "source_sha256": self.digest(source_files), "scope_sha256": scope_sha256}
        result["index_sha256"] = self.digest(result)
        self.validate_index(result)
        return result

    def validate_index(self, index: 'dict') -> 'None':
        if (index.get("schema_version") != 1 or index.get("kind") != "bump-original-index-v1"
                or index.get("index_sha256") != self.digest({k: v for k, v in index.items() if k != "index_sha256"})):
            raise ValueError("original declaration inventory seal is invalid")
        rows, modules = index["occurrences"], index["modules"]
        owned = []
        for module, entry in modules.items():
            if "line_lengths" in entry and (not isinstance(entry["line_lengths"], list)
                    or any(type(length) is not int or length < 0 for length in entry["line_lengths"])):
                raise ValueError("invalid original source line lengths")
            owned.extend(entry["occurrence_ids"])
            if any(rows[key]["module"] != module or rows[key]["path"] != entry["path"]
                   for key in entry["occurrence_ids"]):
                raise ValueError("declaration inventory module ownership differs")
        if len(set(owned)) != len(owned) or set(owned) != set(rows):
            raise ValueError("declaration inventory does not cover all original occurrences")
        for key, row in rows.items():
            if key != self.occurrence_id(row["module"], row["name_ast"]) or set(row["dependencies"]) - set(rows):
                raise ValueError("invalid original declaration identity or dependency")
            if "meaning" in row or "axioms" in row:
                raise ValueError("scheduling inventory contains noncompact evidence")

    def capture_original_index(self, original_root: 'Path', sealed_scope: 'dict', *, artifact_dir: 'Path') -> 'dict':

        root = Path(original_root).resolve()
        before = bump_preparation.source_files(root, build_dir=sealed_scope["build_dir"])
        selected = sealed_scope["selected_modules"]
        headers = bump_workspace.read_imports(root, list(selected.values()))
        graph = {module: {"path": path, "imports": [name for name in headers[path] if name in selected],
                          "line_lengths": [len(line) for line in (root / path).read_text().splitlines()]}
                 for module, path in selected.items()}
        environment = bump_contract.environment_identity(root)
        executable = self.bump_native.executable(root, Path(__file__).with_name("bump_inventory.lean"), name="inventory")
        reports, refs = {}, {}
        for module in sorted(graph):
            report = self.read_native_module(root, module, executable=executable)
            record = self.artifacts.store_text(artifact_dir, json.dumps(report, sort_keys=True),
                                          kind="bump_original_module_index", producer="Unity", source=module)
            reports[module], refs[module] = report, {"artifact_id": record["artifact_id"], "sha256": record["sha256"]}
        if (bump_preparation.source_files(root, build_dir=sealed_scope["build_dir"]) != before
                or bump_contract.environment_identity(root) != environment):
            raise ValueError("original inputs changed while capturing declaration inventory")
        index = self.assemble_index(reports, graph, before, scope_sha256=sealed_scope["sha256"],
                               environment=environment, native_refs=refs)
        record = self.artifacts.store_text(artifact_dir, json.dumps(index, sort_keys=True),
                                      kind="bump_original_index", producer="Unity")
        return {"index": index, "index_ref": {"artifact_id": record["artifact_id"], "sha256": record["sha256"]},
                "index_sha256": index["index_sha256"], "module_count": len(graph), "occurrence_count": len(index["occurrences"])}

    def load_original_index(self, artifact_root: 'Path', reference: 'dict') -> 'dict':
        raw = self.artifacts.artifact_bytes(artifact_root, reference["artifact_id"])
        if len(raw) > self.MAX_INDEX_BYTES or hashlib.sha256(raw).hexdigest() != reference["sha256"]:
            raise ValueError("original index artifact identity differs")
        index = json.loads(raw, object_pairs_hook=self._unique)
        self.validate_index(index)
        return index


bump_inventory = Inventory()


class Migration:
    """Check migration work against the original declarations. A repair record shows compiler progress
only."""

    digest = staticmethod(bump_spec.digest)
    POLICY = "declaration-migration-v1"

    def is_migration(self, value: 'dict | None') -> 'bool':
        value = value or {}
        return value.get("policy") == "migration-v1" or value.get("migration_policy") == 1

    def seal(self, value: 'dict') -> 'dict':
        value = deepcopy(value)
        value.pop("sha256", None)
        return {**value, "sha256": self.digest(value)}

    def _safe_file(self, root: 'Path', name: 'str') -> 'Path':
        normalize_paths = bump_spec.normalize_paths
        normalize_paths([name])
        path = root / name
        if any(p.is_symlink() for p in (path, *path.parents) if p != root and p.is_relative_to(root)):
            raise ValueError("migration input became a symlink: " + name)
        return path

    def _hash(self, path: 'Path') -> 'str':
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def capture_baseline(self, root: 'Path', *, migration: 'dict', original_index: 'dict') -> 'dict':
        project = bump_project
        root = Path(root).resolve()
        migration = deepcopy(migration)
        migration["original_index"] = deepcopy(original_index)
        layout = self.workspace_layout(root, migration)
        baseline = self.seal({
            "version": 3, "policy": "migration-v1", "project_root": str(root),
            "project_scope": migration["scope"]["mode"],
            "branch": project._git(root, "branch", "--show-current"),
            "head": project._git(root, "rev-parse", "HEAD"),
            "files": migration["original_files"], "tracked_files": sorted(migration["original_files"]),
            "environment": migration["target_environment"], "layout": layout,
            "target_scope": "Preserve all selected original Lean declarations during the version upgrade.",
            "scope": {"mode": "migration", "bound": True, "existing_targets": sorted(original_index["occurrences"])},
            "migration": migration,
        })
        issues = self.baseline_errors(baseline)
        if issues:
            raise ValueError("; ".join(issues))
        self.require_inputs(root, baseline)
        return baseline

    def baseline_errors(self, baseline: 'dict') -> 'list[str]':
        try:
            if (baseline.get("version") != 3 or baseline.get("policy") != "migration-v1"
                    or baseline.get("sha256") != self.seal(baseline)["sha256"]):
                return ["migration baseline checksum or policy mismatch"]
            migration = baseline["migration"]
            index = migration["original_index"]
            selected = migration["selected_modules"]

            bump_inventory.validate_index(index)
            scope = migration["scope"]
            if (scope.get("sha256") != self.seal(scope)["sha256"]
                    or scope.get("version") != 1
                    or scope.get("mode") != baseline["project_scope"]
                    or scope.get("selected_modules") != selected
                    or scope.get("excluded_files") != migration["excluded_files"]
                    or index.get("scope_sha256") != scope["sha256"]
                    or index.get("environment") != migration["original_environment"]
                    or index.get("source_sha256") != self.digest(migration["original_files"])
                    or migration["excluded_files"] != {name: sha for name, sha in migration["original_files"].items()
                        if name not in selected.values() and name not in bump_contract._CONFIGS}
                    or baseline["project_root"] != migration["target_root"]):
                return ["migration baseline scope, environment or index binding differs"]
            if (not isinstance(selected, dict) or not selected
                    or baseline["files"] != migration["original_files"]
                    or baseline["environment"] != migration["target_environment"]
                    or baseline["project_scope"] not in {"build", "all"}
                    or baseline["scope"] != {"mode": "migration", "bound": True,
                        "existing_targets": sorted(index["occurrences"])}
                    or set(index["modules"]) != set(selected)):
                return ["migration baseline does not cover the sealed original universe"]
            normalize_paths = bump_spec.normalize_paths
            normalize_paths(list(migration["original_files"]))
            normalize_paths(list(selected.values()))
            for module, path in selected.items():
                if path not in migration["original_files"] or index["modules"][module]["path"] != path:
                    return ["migration index module ownership differs from selected source"]
            for key, row in index["occurrences"].items():
                if row["module"] not in selected or row["path"] != selected[row["module"]]:
                    return ["migration occurrence escapes the sealed source scope"]
            if not all(isinstance(migration[k], str) and Path(migration[k]).is_absolute()
                       for k in ("source_root", "original_root", "target_root")):
                return ["migration workspace identities are incomplete"]
        except (KeyError, TypeError, ValueError, AttributeError):
            return ["migration baseline is malformed"]
        return []

    def workspace_layout(self, root: 'Path', migration: 'dict') -> 'dict':
        workspace = bump_workspace
        root = Path(root).resolve()
        selected = migration["selected_modules"]
        executable = workspace._executable(root)
        new_paths = {str(path.relative_to(root)) for path in bump_contract.source_files(
            root, build_dir=migration["scope"]["build_dir"])
            if path.suffix == ".lean" and str(path.relative_to(root)) not in migration["original_files"]}
        layout = workspace.discover(root, sorted(set(selected.values()) | new_paths), executable=executable)
        if layout.get("issues") or any(layout.get("modules", {}).get(path) != module
                                       for module, path in selected.items()) or new_paths - layout.get("modules", {}).keys():
            raise ValueError("native Lake ownership differs from the selected migration modules")
        return {**layout, "verification_modules": dict(layout["modules"]),
                "editable_modules": dict(layout["modules"]),
                "project_scope": migration["scope"]["mode"],
                "scope_sha256": migration["scope"]["sha256"]}

    def require_inputs(self, root: 'Path', baseline: 'dict', *, allowed_new_paths=()) -> 'None':
        """Read-only source/config/dependency guard, before executing Lake code."""
        contract = bump_contract
        errors = self.baseline_errors(baseline)
        if errors:
            raise ValueError("; ".join(errors))
        root = Path(root).resolve()
        migration = baseline["migration"]
        target_root = Path(migration["target_root"]).resolve()
        if root != target_root:
            # Only the controller's dedicated Bump worktrees may share this seal.
            if (root.parent != target_root / ".worktrees" or not root.name.startswith("bump-")
                    or not (root / ".git").is_file()
                    or contract._git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
                    != contract._git(target_root, "rev-parse", "--path-format=absolute", "--git-common-dir")):
                raise ValueError("migration input is not the sealed target or an owned Bump worktree")
        writable = set(migration["selected_modules"].values())
        original = Path(migration["original_root"])
        source = Path(migration["source_root"])
        for preserved in (original, source):
            if contract._file_hashes(preserved, build_dir=migration["scope"]["build_dir"]) != migration["original_files"]:
                raise ValueError("original migration source changed (complete inventory): " + str(preserved))
        for name, expected in migration["original_files"].items():
            target = self._safe_file(root, name)
            if not target.is_file():
                raise ValueError("original migration input was deleted: " + name)
            if name not in writable and name not in contract._CONFIGS and self._hash(target) != expected:
                raise ValueError("excluded migration input changed: " + name)
        config = {name: self._hash(self._safe_file(root, name)) for name in contract._CONFIGS if (root / name).exists()}
        if config != baseline["environment"].get("config"):
            raise ValueError("target toolchain or dependency configuration changed after preparation")
        # Hash dependency source content without loading their Lake configuration.
        if contract._dependencies(root) != baseline["environment"].get("dependencies"):
            raise ValueError("target dependency sources changed after preparation")
        before = set(migration["original_files"])
        actual = contract._file_hashes(root, build_dir=baseline["layout"]["build_dir"])
        for name in actual.keys() - before:
            if not name.endswith(".lean") or name in contract._CONFIGS:
                raise ValueError("unexpected non-Lean migration input: " + name)

    def coverage(self, baseline: 'dict') -> 'dict':
        migration = baseline["migration"]
        return {"mode": baseline["project_scope"], "policy": self.POLICY,
                "baseline_sha256": baseline["sha256"], "scope_sha256": migration["scope"]["sha256"],
                "verification_modules": {p: m for m, p in migration["selected_modules"].items()},
                "original_occurrences": sorted(migration["original_index"]["occurrences"]),
                "excluded_files": migration["excluded_files"], "normal_default_build": True}

    def original_ids(self, contract: 'dict', task: 'dict') -> 'list[str]':
        metadata = task.get("migration", {})
        explicit = metadata.get("original_ids", metadata.get("original_occurrences"))
        if explicit is not None:
            return sorted(explicit)
        requirements = set(task.get("requirement_ids", []))
        index = contract["project_baseline"]["migration"]["original_index"]["occurrences"]
        return sorted(key for key in index if key in requirements or "preserve-" + key in requirements
                      or "requirement-" + key in requirements)

    def require_original_obligations(self, baseline: 'dict', requirements: 'list[dict]') -> 'None':
        """Refinement changes task ownership, never the immutable source universe."""
        empty_module_commands = bump_planner.empty_module_commands
        inventory = baseline["migration"]["original_index"]
        index = set(inventory["occurrences"]) | set(empty_module_commands(inventory))
        by_id = {row["id"]: row for row in requirements}
        if len(by_id) != len(requirements) or set(by_id) != {"requirement-" + key for key in index}:
            raise ValueError("migration requirements must cover every original occurrence exactly once")
        for key in index:
            if by_id["requirement-" + key].get("anchor_ids") != ["anchor-" + key]:
                raise ValueError("migration requirement changed its immutable original occurrence anchor")

    def _identity_error(self, task_id: 'str', message: 'str') -> 'None':
        PlanValidationError = bump_spec.PlanValidationError
        raise PlanValidationError(f"chunks[{task_id}].migration", message,
                                  code="invalid_migration_identity")

    def _identity_context(self, baseline: 'dict', requirements: 'list[dict]', tasks: 'dict') -> 'tuple[dict, dict, dict]':
        """Read the canonical obligation ledger, never infer ownership from names."""
        # Baseline seals/source/environment are checked by their existing gates.
        # This task-schema check must not reserialize the full baseline every time
        # a controller considers a merge or launches a formalization round.
        info = baseline.get("migration") if isinstance(baseline, dict) else None
        index = info.get("original_index") if isinstance(info, dict) else None
        if (not isinstance(baseline, dict) or not self.is_migration(baseline)
                or not isinstance(index, dict) or not isinstance(index.get("occurrences"), dict)
                or not isinstance(index.get("modules"), dict)
                or any(not isinstance(row, dict) or not isinstance(row.get("path"), str)
                       or not isinstance(row.get("source_sha256"), str)
                       or not isinstance(row.get("occurrence_ids"), list)
                       for row in index["modules"].values())):
            raise ValueError("migration task identities require the controller-bound original index")
        if (not isinstance(requirements, list) or not requirements
                or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                       for row in requirements)):
            raise ValueError("migration task identities require the canonical original requirement ledger")
        self.require_original_obligations(baseline, requirements)
        if not isinstance(tasks, dict):
            raise ValueError("migration task identities require a task mapping")
        empty_module_commands = bump_planner.empty_module_commands
        commands = empty_module_commands(index)
        assignments = {key: set() for key in tasks}
        for requirement in requirements:
            owners = requirement.get("tasks")
            if (not isinstance(owners, list)
                    or any(not isinstance(key, str) or not key for key in owners)
                    or len(owners) != len(set(owners)) or set(owners) - tasks.keys()):
                raise ValueError("migration requirements must name distinct current task owners")
            for key in owners:
                assignments[key].add(requirement["id"])
        for key, task in tasks.items():
            if (not isinstance(key, str) or not key or key != key.strip() or not isinstance(task, dict)
                    or task.get("task_id", task.get("id")) != key
                    or ("id" in task and task["id"] != key)):
                self._identity_error(str(key), "task key and original assignment id disagree")
            references = task.get("requirement_ids")
            if (not isinstance(references, list)
                    or any(not isinstance(value, str) or not value for value in references)
                    or len(references) != len(set(references))
                    or set(references) != assignments[key]):
                self._identity_error(key, "requirement_ids must match the canonical requirement task assignment")
        return index, commands, assignments

    def _checked_task_identity(self, task_id: 'str', metadata: 'dict', *, index: 'dict',
                               commands: 'dict', assigned: 'set[str]') -> 'dict':
        """Validate identity/scope only; no native or semantic acceptance is implied."""
        if not isinstance(metadata, dict) or not metadata:
            self._identity_error(task_id, "existing migration task lacks its controller-owned identity")
        kind, ids = metadata.get("kind"), metadata.get("original_ids")
        if (not isinstance(kind, str) or kind not in {"declaration", "mutual", "command"}
                or not isinstance(ids, list)
                or any(not isinstance(key, str) or not key for key in ids)
                or len(ids) != len(set(ids))):
            self._identity_error(task_id, "migration identity requires a kind and distinct original_ids")
        module, path = metadata.get("module"), metadata.get("path")
        if (not isinstance(module, str) or module not in index["modules"]
                or path != index["modules"][module]["path"]):
            self._identity_error(task_id, "migration identity escapes its sealed original source module")
        if kind != "command":
            occurrences = index["occurrences"]
            if (not ids or not set(ids) <= occurrences.keys()
                    or assigned != {"requirement-" + key for key in ids}
                    or any(not isinstance(occurrences[key], dict)
                           or occurrences[key].get("module") != module or occurrences[key].get("path") != path
                           for key in ids)):
                self._identity_error(task_id, "original_ids must equal the task's assigned original declarations")
            declaration_group_kind = bump_planner.declaration_group_kind
            try:
                expected_kind = declaration_group_kind(occurrences, ids)
            except ValueError as exc:
                self._identity_error(task_id, str(exc))
            if kind != expected_kind:
                self._identity_error(task_id, "migration kind differs from its original declaration group")
            if "original_ranges" in metadata:
                recorded = metadata["original_ranges"]
                expected = [occurrences[key]["range"] for key in ids if occurrences[key].get("range")]
                # The compiler planner retains None slots for unranged generated
                # occurrences; refinement historically omits those slots.
                if (not isinstance(recorded, list)
                        or [span for span in recorded if span is not None] != expected):
                    self._identity_error(task_id, "declaration ranges differ from the sealed original source identities")
        else:
            if ids:
                self._identity_error(task_id, "bounded source-command tasks must have empty original_ids")
            row = index["modules"][module]
            governed = {"requirement-" + key for key in row["occurrence_ids"]}
            command = next((key for key, value in commands.items() if value["module"] == module), None)
            if not governed:
                governed = {"requirement-" + command} if command else set()
            if (not governed or assigned != governed
                    or metadata.get("command_obligation") != command):
                self._identity_error(task_id, "source command must retain its exact original module obligations")
            lengths, line = row.get("line_lengths", []), metadata.get("command_line")
            if (not isinstance(lengths, list)
                    or any(type(length) is not int or length < 0 for length in lengths)
                    or type(line) is not int or not 1 <= line <= len(lengths)):
                self._identity_error(task_id, "source command requires a bounded controller-owned original line")
            spans = metadata.get("original_ranges", [])
            if "range" in metadata:
                spans = [*spans, metadata["range"]] if isinstance(spans, list) else None
            if (not isinstance(spans, list) or any(
                    not isinstance(span, dict) or span.get("start_line") != line
                    or span.get("end_line") != line
                    or type(span.get("start_line")) is not int or type(span.get("end_line")) is not int
                    or type(span.get("start_column", 0)) is not int
                    or type(span.get("end_column", lengths[line - 1])) is not int
                    or not 0 <= span.get("start_column", 0) <= span.get("end_column", lengths[line - 1])
                    <= lengths[line - 1] for span in spans)):
                self._identity_error(task_id, "source-command ranges must stay on their bounded original line")
        return deepcopy(metadata)

    def bind_task_identities(self, baseline: 'dict', requirements: 'list[dict]', tasks: 'dict', *,
                             previous_tasks: 'dict', compiler_metadata: 'dict | None' = None) -> 'dict':
        """Prepare controller-owned identities without changing any task or evidence.

    Only genuinely new declaration tasks may derive identities from the sealed
    ledger. Existing missing identities require explicit recovery, not an
    implicit repair during a replan. New commands require compiler metadata.
    """
        index, commands, assignments = self._identity_context(baseline, requirements, tasks)
        if not isinstance(previous_tasks, dict):
            raise ValueError("migration identity binding requires previous task history")
        if compiler_metadata is not None and (not isinstance(compiler_metadata, dict)
                                             or compiler_metadata.keys() - tasks.keys()):
            raise ValueError("compiler identities must name current migration tasks")
        supplied = compiler_metadata or {}
        previous_identities = {}
        for key, task in previous_tasks.items():
            if (not isinstance(key, str) or not key or not isinstance(task, dict)
                    or task.get("task_id", task.get("id")) != key):
                self._identity_error(str(key), "existing migration task history is malformed")
            references = task.get("requirement_ids")
            if (not isinstance(references, list)
                    or any(not isinstance(value, str) or not value for value in references)
                    or len(references) != len(set(references))):
                self._identity_error(key, "existing migration task lacks its original requirement assignment")
            previous_identities[key] = self._checked_task_identity(key, task.get("migration"), index=index,
                                                             commands=commands, assigned=set(references))
        result = {}
        for key, task in tasks.items():
            previous = previous_tasks.get(key)
            if previous is not None:
                original = self._checked_task_identity(key, previous_identities[key], index=index,
                                                  commands=commands, assigned=assignments[key])
                proposed = supplied.get(key, original)
                proposed = self._checked_task_identity(key, proposed, index=index,
                                                  commands=commands, assigned=assignments[key])
                identity_fields = ("kind", "original_ids", "module", "path")
                if original["kind"] == "command":
                    identity_fields += ("command_line", "command_obligation")
                if any(original.get(field) != proposed.get(field) for field in identity_fields):
                    self._identity_error(key, "compiler refresh cannot replace an existing original task identity")
                result[key] = {**original, **proposed}
            elif key in supplied:
                result[key] = self._checked_task_identity(key, supplied[key], index=index,
                                                     commands=commands, assigned=assignments[key])
            else:
                ids = sorted(value.removeprefix("requirement-") for value in assignments[key])
                if not ids or not set(ids) <= index["occurrences"].keys():
                    self._identity_error(key, "new source-command tasks require bounded controller compiler metadata")
                paths = {index["occurrences"][item]["path"] for item in ids}
                modules = {index["occurrences"][item]["module"] for item in ids}
                if len(paths) != 1 or len(modules) != 1:
                    self._identity_error(key, "refine cross-file work into separate declaration tasks with dependency edges")
                declaration_group_kind = bump_planner.declaration_group_kind
                try:
                    kind = declaration_group_kind(index["occurrences"], ids)
                except ValueError as exc:
                    self._identity_error(key, str(exc))
                parents = [row for row in previous_identities.values()
                           if set(ids).intersection(row["original_ids"])]
                metadata = {"kind": kind, "original_ids": ids, "path": next(iter(paths)),
                    "module": next(iter(modules)),
                    "original_ranges": [deepcopy(index["occurrences"][item]["range"])
                                        for item in ids if index["occurrences"][item].get("range")],
                    "diagnostic_ids": sorted({item for parent in parents
                                              for item in parent.get("diagnostic_ids", [])})}
                result[key] = self._checked_task_identity(key, metadata, index=index,
                                                     commands=commands, assigned=assignments[key])
        return result

    def require_task_identities(self, state: 'dict') -> 'None':
        """Fail closed on malformed migration tasks; do not repair retained state."""
        formal = state.get("formalization") or {}
        if not isinstance(formal, dict):
            raise ValueError("migration task identities require formalization state")
        contract = formal.get("contract") or {}
        if not isinstance(contract, dict):
            raise ValueError("migration task identities require a formalization contract")
        if not self.is_migration(contract):
            if (self.is_migration(state.get("project_baseline"))
                    or self.is_migration(contract.get("project_baseline"))):
                raise ValueError("migration task identities require a migration contract")
            return
        baseline = contract.get("project_baseline")
        if not isinstance(baseline, dict):
            raise ValueError("migration task identities require the sealed original baseline")
        requirements = formal.get("requirements", contract.get("requirements"))
        if requirements != contract.get("requirements"):
            raise ValueError("migration task assignments differ from their bound contract requirements")
        tasks = state.get("formal_tasks")
        index, commands, assignments = self._identity_context(baseline, requirements, tasks)
        for key, task in tasks.items():
            self._checked_task_identity(key, task.get("migration"), index=index,
                                   commands=commands, assigned=assignments[key])

    def refine(self, state: 'dict', changes: 'dict', *, previous_tasks: 'dict') -> 'None':
        """Carry original occurrence ownership through inherited explicit refinement."""
        contract = state["formalization"]["contract"]
        if not self.is_migration(contract):
            return
        identities = self.bind_task_identities(contract["project_baseline"],
            state["formalization"]["requirements"], state["formal_tasks"], previous_tasks=previous_tasks)
        # Keep the task table and task objects: callers retain references to them
        # while completing the same atomic refinement transaction.
        for key, metadata in identities.items():
            state["formal_tasks"][key]["migration"] = metadata

    def prepare_contract(self, paths, dag: 'dict', *, state: 'dict', environment=None, main_sha=None) -> 'dict':
        contract = bump_contract
        runtime = bump_state
        normalize_requirements = bump_spec.normalize_requirements
        normalize_spec = bump_spec.normalize_spec
        baseline = state["project_baseline"]
        errors = self.baseline_errors(baseline)
        if errors:
            raise ValueError("; ".join(errors))
        source = runtime.formal_source(state)
        if (dag.get("solution_candidate") != source["candidate_id"]
                or dag.get("solution_sha256") != source["sha256"]):
            raise ValueError("migration plan changed its immutable original input")
        requirements = normalize_requirements(dag["requirements"], dag["chunks"],
                                             {row["ref_id"] for row in source["source_refs"]})
        spec = normalize_spec(dag["spec"], source=source, requirements=requirements,
                              tasks=dag["chunks"], allow_unresolved=True)
        previous = state.get("formalization", {}).get("contract") or {}
        if previous and (previous.get("project_baseline") != baseline or not self.is_migration(previous)):
            raise ValueError("migration replanning changed the original baseline")
        self.require_inputs(paths.project_root, baseline)
        actual_environment = environment or contract.environment_identity(paths.project_root)
        if actual_environment != baseline["environment"]:
            raise ValueError("migration target environment changed")
        index = baseline["migration"]["original_index"]
        self.require_original_obligations(baseline, requirements)
        return contract._seal_contract({
            "version": 3, "migration_policy": 1, "fingerprint_version": 2,
            "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"],
            "requirements": requirements, "spec": spec, "spec_sha256": self.digest(spec),
            "project_baseline": baseline, "environment": actual_environment,
            "source_main_sha": main_sha or contract._git(paths.project_root, "rev-parse", "HEAD"),
            "obligation_ids": sorted(row.get("task_id", row.get("id")) for row in dag["chunks"]),
            "bindings": deepcopy(previous.get("bindings", {})),
            "targets": deepcopy(previous.get("targets", {})), "external_declarations": {},
            "prerequisite_declarations": {}, "adopted_outputs": contract.adopted_output_records(previous),
            "migration_correspondences": deepcopy(previous.get("migration_correspondences", {
                key: {"module": row["module"], "declaration": row["display_name"], "name_ast": row["name_ast"]}
                for key, row in index["occurrences"].items()})),
        })

    def _name_key(self, value) -> 'tuple':
        if value == ["anonymous"]:
            return ("anonymous",)
        if not isinstance(value, list) or len(value) != 3 or value[0] not in {"str", "num"}:
            raise ValueError("malformed structural Lean name")
        if (value[0] == "str" and not isinstance(value[2], str)) or (
                value[0] == "num" and (type(value[2]) is not int or value[2] < 0)):
            raise ValueError("malformed structural Lean name component")
        return value[0], self._name_key(value[1]), value[2]

    def _rename(self, value, names: 'dict[tuple, list]'):
        if isinstance(value, list):
            if value and value[0] in ("anonymous", "str", "num"):
                return deepcopy(names.get(self._name_key(value), value))
            return [self._rename(item, names) for item in value]
        if isinstance(value, dict):
            return {key: self._rename(item, names) for key, item in value.items()}
        return value

    def _rows(self, report: 'dict') -> 'dict[str, dict]':
        rows = report.get("declarations")
        if (report.get("mode") != "local-meanings" or report.get("schema_version") != 1
                or report.get("declaration_inventory") != "raw-module-constants-v1"
                or not isinstance(rows, list) or report.get("raw_declaration_count") != len(rows)):
            raise ValueError("incomplete native original-occurrence report")
        result, typed = {}, set()
        for row in rows:
            key = self._name_key(row["name_ast"])
            display = row["display_name"]
            if key in typed or display in result:
                raise ValueError("ambiguous native declaration identity or display name")
            if (not isinstance(row.get("meaning"), dict) or not isinstance(row.get("axioms"), list)
                    or row["meaning"].get("name") != row["name_ast"]
                    or row["meaning"].get("kind") != row["kind"]):
                raise ValueError("native declaration meaning or trust evidence is incomplete")
            typed.add(key)
            result[display] = row
        return result

    def _trust(self, row: 'dict', names: 'dict') -> 'set[str]':
        result = set()
        for axiom in row["axioms"]:
            if (not isinstance(axiom, dict) or not isinstance(axiom.get("reference"), dict)
                    or axiom.get("kind") != "axiom" or not isinstance(axiom.get("type"), list)
                    or not isinstance(axiom.get("level_params"), list)
                    or type(axiom.get("unsafe")) is not bool):
                raise ValueError("native transitive assumption evidence is incomplete")
            reference = axiom["reference"]
            self._name_key(reference["name_ast"])
            # Imported packages may move a declaration between modules. Exact
            # structural names, assumption types/universes and safety remain bound.
            result.add(self.digest(self._rename({"name": reference["name_ast"],
                "type": axiom["type"], "level_params": axiom["level_params"], "unsafe": axiom["unsafe"]}, names)))
        return result

    def compare_reports(self, original: 'dict', current: 'dict', correspondences: 'dict[str, str] | None' = None,
                        *, renames: 'dict[tuple, list] | None' = None) -> 'dict':
        """Compare local meanings and each declaration's transitive trust closure.

    Upgraded imported declarations are explicitly assumed compatible; their
    recursive definitions are not copied into or compared by this migration.
    """
        before, after = self._rows(original), self._rows(current)
        mapping = {name: (correspondences or {}).get(name, name) for name in before}
        if set(correspondences or {}) - set(before) or len(set(mapping.values())) != len(mapping):
            raise ValueError("declaration correspondence must be injective on original occurrences")
        names = dict(renames or {})
        for old, new in mapping.items():
            if new in after:
                if old == new and self._name_key(before[old]["name_ast"]) != self._name_key(after[new]["name_ast"]):
                    raise ValueError("same display label cannot silently change structural declaration identity")
                names[self._name_key(before[old]["name_ast"])] = after[new]["name_ast"]
        issues, verified = [], []
        for old, new in mapping.items():
            if new not in after:
                issues.append("original declaration is missing: " + old)
                continue
            left, right = before[old], after[new]
            if self._rename(left["meaning"], names) != right["meaning"]:
                issues.append("original declaration meaning changed: " + old)
            elif (right.get("direct_sorry") and not left.get("direct_sorry")) or not self._trust(right, {}) <= self._trust(left, names):
                issues.append("trusted assumptions expanded: " + old)
            else:
                verified.append(old)
        # New auxiliaries cannot introduce holes/axioms even if unreferenced.
        for name in after.keys() - set(mapping.values()):
            row = after[name]
            if row["kind"] == "axiom" or row.get("direct_sorry"):
                issues.append("new axiom or sorry-bearing declaration: " + name)
        return {"passed": not issues, "issues": issues, "verified_original_names": sorted(verified)}

    def _git_text(self, root: 'Path', revision: 'str', name: 'str') -> 'str':
        bump_jobs = bump_workspace
        result = bump_jobs.run(root, ["git", "show", f"{revision}:{name}"], cwd=root,
                               owner="Unity", task_id="migration-source")
        if result.returncode:
            raise ValueError("candidate source cannot be read from its exact Git identity: " + name)
        return result.stdout

    def _patch_issues(self, root: 'Path', contract: 'dict', task: 'dict', candidate: 'dict') -> 'list[str]':
        """Constrain each integration to its assigned original declarations/commands."""
        _strip_comments = bump_preparation._strip_comments

        def offsets(lines: 'list[str]') -> 'list[int]':
            result = [0]
            for line in lines:
                result.append(result[-1] + len(line))
            return result

        def edits(left: 'str', right: 'str') -> 'list[tuple[str, int, int, int, int]]':
            # Refine changed line hunks, never all characters of a large file. For
            # a large ambiguous hunk retain its conservative replacement boundary.
            old, new = left.splitlines(keepends=True), right.splitlines(keepends=True)
            old_at, new_at = offsets(old), offsets(new)
            result = []
            for tag, a, b, c, d in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes():
                i, j, k, l = old_at[a], old_at[b], new_at[c], new_at[d]
                if tag != "equal" and (j - i) * (l - k) <= 1_000_000:
                    for kind, p, q, r, s in difflib.SequenceMatcher(
                            a=left[i:j], b=right[k:l], autojunk=False).get_opcodes():
                        result.append((kind, i + p, i + q, k + r, k + s))
                else:
                    result.append((tag, i, j, k, l))
            return result

        def boundary(position: 'int', changes: 'list[tuple]', *, start: 'bool') -> 'int | None':
            possible = []
            for tag, i, j, k, l in changes:
                if i < position < j:
                    # A prior replacement crossing a native boundary cannot be
                    # attributed safely to either neighboring declaration.
                    return k + position - i if tag == "equal" else None
                if position == i:
                    possible.append(k)
                if position == j:
                    possible.append(l)
            # Insertions exactly at a boundary remain outside that original range.
            return (max(possible) if start else min(possible)) if possible else None

        migration = contract["project_baseline"]["migration"]
        index = migration["original_index"]["occurrences"]
        metadata = task.get("migration", {})
        ids = self.original_ids(contract, task)
        by_path = {}
        for key in ids:
            row = index[key]
            if row.get("range"):
                by_path.setdefault(row["path"], []).append(row["range"])
        if metadata.get("kind") == "command":
            path = metadata.get("path")
            locations = metadata.get("original_ranges", [])
            if metadata.get("range"):
                locations = [*locations, metadata["range"]]
            if metadata.get("command_line"):
                locations = [*locations, {"start_line": metadata["command_line"], "end_line": metadata["command_line"]}]
            if path and locations:
                by_path.setdefault(path, []).extend(item for item in locations if item)
        issues = []
        if ids and not by_path:
            return ["assigned generated occurrence has no native source range; refine the task with its exact "
                    "source-owning original declaration IDs before editing, never the whole module"]
        for path in candidate.get("changed_paths", []):
            before = (self._git_text(root, candidate["base_main_sha"], path)
                      if path in migration["original_files"] else "")
            after = self._git_text(root, candidate["commit_sha"], path)
            # This cheap source guard applies to supporting files too. It is not
            # the final per-declaration native trust/meaning certificate.
            before_code, after_code = _strip_comments(before), _strip_comments(after)
            for token in ("sorry", "admit", "axiom"):
                pattern = r"(?<![\w'])" + token + r"(?![\w'])"
                if len(re.findall(pattern, after_code)) > len(re.findall(pattern, before_code)):
                    issues.append("candidate introduces a new proof hole or axiom token: " + path)
            if path not in migration["original_files"]:
                # Supporting files remain subject to final native no-new-trust and
                # original-declaration checks, plus the inherited path policy.
                continue
            if path not in by_path:
                issues.append("candidate edits source outside its declaration assignment: " + path)
                continue
            original = (Path(migration["original_root"]) / path).read_text()
            original_lines = original.splitlines(keepends=True)
            original_offsets = offsets(original_lines)
            original_to_base = edits(original, before)
            assigned = []
            for span in by_path[path]:
                first, last = span["start_line"] - 1, span["end_line"] - 1
                if not (0 <= first <= last < len(original_lines)):
                    continue
                # Lean FileMap Position columns count Unicode scalar characters,
                # not UTF-8 bytes. Native end positions are exclusive.
                start_column = span.get("start_column", 0)
                end_column = span.get("end_column", len(original_lines[last].rstrip("\r\n")))
                if not (0 <= start_column <= len(original_lines[first].rstrip("\r\n"))
                        and 0 <= end_column <= len(original_lines[last].rstrip("\r\n"))):
                    continue
                start = boundary(original_offsets[first] + start_column, original_to_base, start=True)
                end = boundary(original_offsets[last] + end_column, original_to_base, start=False)
                if start is not None and end is not None and start < end:
                    assigned.append((start, end))
            for tag, start, end, _, _ in edits(before, after):
                if tag == "equal":
                    continue
                if not any((left <= start < end <= right) if start != end else (left < start < right)
                           for left, right in assigned):
                    issues.append("candidate changes another declaration or source command: " + path)
                    break
        return issues

    def verify_candidate(self, root: 'Path', contract: 'dict', task: 'dict', candidate: 'dict', *,
                         formal_tasks: 'list[dict]', build: 'dict', layout: 'dict') -> 'dict':
        """Authorize bounded compiler progress; native acceptance remains pending."""
        checked = bump_contract
        diagnostics_from_output = bump_planner.diagnostics_from_output
        normalize_outputs = bump_spec.normalize_outputs
        baseline = contract["project_baseline"]
        migration = baseline["migration"]
        self.require_inputs(root, baseline)
        issues = self._patch_issues(root, contract, task, candidate)
        diagnostic_path = root / ".unity" / "bump" / "diagnostics.json"
        previous = json.loads(diagnostic_path.read_text())
        if previous.get("main_sha") != checked._git(root, "rev-parse", "HEAD"):
            issues.append("compiler diagnostics are stale for the current accepted main")
        current = diagnostics_from_output(root, migration["original_index"], build.get("output", ""),
                                          build["returncode"], original_root=Path(migration["original_root"]),
                                          build_dir=migration["scope"]["build_dir"])
        ids = set(self.original_ids(contract, task))
        rows = current.get("errors", current.get("diagnostics", []))
        rows = [row for row in rows if row.get("severity", "error") == "error"]
        metadata = task.get("migration", {})
        if metadata.get("kind") == "command":
            spans = metadata.get("original_ranges") or [{"start_line": metadata.get("command_line"),
                                                         "end_line": metadata.get("command_line")}]
            if any(row.get("path") == metadata.get("path") and not row.get("occurrence_ids")
                   and any(span and type(span.get("start_line")) is int and type(span.get("end_line")) is int
                           and span["start_line"] <= row.get("original_line", row.get("line", 0)) <= span["end_line"]
                           for span in spans) for row in rows):
                issues.append("assigned source command still has compiler errors")
        elif not ids:
            issues.append("declaration repair has no original occurrence binding")
        elif any(ids.intersection(row.get("occurrence_ids", [])) for row in rows):
            issues.append("assigned declaration still has compiler errors")
        if build["returncode"] and not rows:
            issues.append("failed compiler execution did not yield mapped source diagnostics")
        if current.get("unmapped_error_count") or current.get("unmapped"):
            issues.append("compiler produced unresolved diagnostics outside the repair mapping")
        # Work may expose downstream errors, which become new declaration tasks.
        # Errors in other, unrelated declarations cannot be accepted as progress.
        index = migration["original_index"]["occurrences"]
        affected = set(ids)
        while True:
            expanded = affected | {key for key, row in index.items()
                                   if affected.intersection(row.get("dependencies", []))}
            if expanded == affected:
                break
            affected = expanded
        def error_key(row):
            return (row.get("path"), tuple(sorted(row.get("occurrence_ids", []))), row.get("message"))
        old_errors = {error_key(row) for row in previous.get("errors", previous.get("diagnostics", []))
                      if row.get("severity", "error") == "error"}
        for row in rows:
            owners = set(row.get("occurrence_ids", []))
            if error_key(row) not in old_errors and not owners.intersection(affected):
                issues.append("candidate introduces an unrelated compiler error: " + str(row.get("path")))
        outputs = normalize_outputs(candidate.get("outputs", []))
        proposed = deepcopy(contract)
        mapping = proposed["migration_correspondences"]
        for key in ids:
            original = index[key]
            named = [row for row in outputs if row["declaration"] == mapping[key]["declaration"]]
            if not named and len(ids) == 1 and len(outputs) == 1:
                named = outputs
            if len(named) != 1:
                issues.append("output mapping must identify the original declaration explicitly: " + original["display_name"])
                continue
            output = named[0]
            module = layout["modules"].get(output["file"])
            if not module:
                issues.append("mapped declaration lacks native module ownership: " + output["file"])
                continue
            mapping[key] = {"module": module, "declaration": output["declaration"],
                            "name_ast": original["name_ast"] if output["declaration"] == original["display_name"] else None}
        if outputs:
            proposed["bindings"][task["task_id"]] = outputs
            for output in outputs:
                name = output["declaration"]
                if name not in proposed["targets"]:
                    proposed["targets"][name] = {"fingerprint": self.digest({"provisional_output": output}),
                        "module": layout["modules"].get(output["file"]), "signature": "native verification pending",
                        "axioms": [], "native_pending": True, "meaning_dependencies": [], "verification_dependencies": []}
        proposed["adopted_outputs"] = checked.adopted_output_records(contract, task_id=task["task_id"], outputs=outputs)
        proposed = checked._seal_contract(proposed)
        return {"status": "failed" if issues else "passed", "mode": "diagnostic_repair", "native_pending": True,
                "issues": sorted(set(issues)), "policy_sha256": checked.policy_hash(),
                "contract_sha256": proposed["sha256"], "base_contract_sha256": contract["sha256"],
                "proposed_contract": proposed, "original_occurrences": sorted(ids),
                "diagnostics_sha256": self.digest(current), "verified_targets": {}, "verified_tasks": []}

    def _checked_native(self, root: 'Path', module: 'str', *, layout: 'dict | None' = None) -> 'tuple[dict, dict]':
        bump_cache = bump_workspace
        inventory = bump_inventory.read_native_module(root, module)
        compiled = bump_cache.compiled_identity(inventory["compiled_modules"])
        report = bump_inventory.read_native_module(root, module, local_meanings=True)
        if (report["compiled_modules"] != inventory["compiled_modules"]
                or bump_cache.compiled_identity(report["compiled_modules"]) != compiled):
            raise ValueError("compiled artifacts changed during native declaration inspection")
        if layout is not None:
            # Excluded local artifacts must not enter the selected import context,
            # including stale artifacts without a currently selected source file.
            build_root = (root / layout["build_dir"]).resolve()
            allowed = {(root / name).with_suffix(".olean").resolve() for name in layout["traces"].values()}
            for filename in report["compiled_modules"]:
                path = Path(filename).resolve()
                if path.is_relative_to(build_root) and path not in allowed:
                    raise ValueError("native import context contains an excluded local compiled module")
        self._rows(report)
        return report, compiled

    def verify_final(self, paths, state: 'dict') -> 'dict':
        """Build every selected module and audit every original occurrence afresh."""
        from . import artifacts
        bump_cache = bump_workspace
        contract = bump_contract
        runtime = bump_state
        require_source_matches = bump_spec.require_source_matches
        representation_snapshot = bump_representation.snapshot
        empty_module_commands = bump_planner.empty_module_commands
        root = paths.project_root
        formal = state["formalization"]
        frozen = formal["contract"]
        baseline = frozen["project_baseline"]
        migration = baseline["migration"]
        index = migration["original_index"]
        require_source_matches(paths, state)
        self.require_inputs(root, baseline)
        before = contract.source_identity(root)
        issues = []
        if before["main_sha"] != formal["main_sha"]:
            issues.append("target main differs from the recorded integrated repairs")
        if any(row.get("status") != "complete" for row in state["formal_tasks"].values()):
            issues.append("declaration repair tasks remain unfinished")
        original_root = Path(migration["original_root"])
        if contract.environment_identity(original_root) != migration["original_environment"]:
            issues.append("original toolchain or dependency environment changed")
        original_layout = self.workspace_layout(original_root, migration)
        original_build = contract.build_sources(original_root, full=True, layout=original_layout)
        if original_build["returncode"]:
            issues.append("immutable original project no longer builds")
        target_layout = self.workspace_layout(root, migration)
        build = contract.build_sources(root, full=True, baseline=baseline)
        verified, receipts, compiled_inputs = [], [], {}
        if build["returncode"]:
            issues.append("final selected project build failed")
        elif not original_build["returncode"]:
            original_reports, target_reports = {}, {}
            for module in migration["selected_modules"]:
                original_report, original_compiled = self._checked_native(original_root, module, layout=original_layout)
                current_report, target_compiled = self._checked_native(root, module, layout=target_layout)
                original_reports[module] = original_report
                target_reports[module] = current_report
                compiled_inputs.update(original_compiled)
                compiled_inputs.update(target_compiled)
                for side, report in (("original", original_report), ("target", current_report)):
                    record = artifacts.store_text(paths.artifacts, json.dumps(report, sort_keys=True) + "\n",
                        kind="bump_native_occurrences", producer="Unity", source=module,
                        metadata={"side": side, "baseline_sha256": baseline["sha256"]})
                    receipts.append({"module": module, "side": side, "artifact_id": record["artifact_id"],
                                     "sha256": record["sha256"]})
            for module in sorted(set(target_layout["modules"].values()) - migration["selected_modules"].keys()):
                current_report, target_compiled = self._checked_native(root, module, layout=target_layout)
                target_reports[module] = current_report
                compiled_inputs.update(target_compiled)
                record = artifacts.store_text(paths.artifacts, json.dumps(current_report, sort_keys=True) + "\n",
                    kind="bump_native_occurrences", producer="Unity", source=module,
                    metadata={"side": "helper", "baseline_sha256": baseline["sha256"]})
                receipts.append({"module": module, "side": "helper", "artifact_id": record["artifact_id"],
                                 "sha256": record["sha256"]})
            mapping = frozen.get("migration_correspondences", {})
            if set(mapping) != set(index["occurrences"]):
                issues.append("migration correspondence omits original occurrences")
            if len({(row.get("module"), row.get("declaration")) for row in mapping.values()}) != len(mapping):
                issues.append("migration correspondence merges distinct original occurrences")
            renames = {}
            for key, row in index["occurrences"].items():
                target = mapping.get(key, {})
                target_report = target_reports.get(target.get("module"))
                actual = self._rows(target_report).get(target.get("declaration")) if target_report else None
                if actual is None:
                    issues.append("mapped original declaration missing: " + key)
                    continue
                if target.get("name_ast") is not None and actual["name_ast"] != target["name_ast"]:
                    issues.append("mapped declaration structural identity changed: " + key)
                    continue
                identity = self._name_key(row["name_ast"])
                if identity in renames and renames[identity] != actual["name_ast"]:
                    issues.append("ambiguous cross-module declaration rename: " + key)
                renames[identity] = actual["name_ast"]
            for module, original in original_reports.items():
                declared = {key: row for key, row in index["occurrences"].items() if row["module"] == module}
                native_names = {self._name_key(row["name_ast"]) for row in original["declarations"]}
                if native_names != {self._name_key(row["name_ast"]) for row in declared.values()}:
                    issues.append("immutable original declaration index no longer matches native inventory: " + module)
                # A declaration can move between selected modules via an explicit
                # task output mapping. Compare only each original occurrence's
                # named target, retaining the original module occurrence identity.
                target_rows = []
                display_mapping = {}
                for key, row in declared.items():
                    target = mapping.get(key, {})
                    native = target_reports.get(target.get("module"))
                    found = self._rows(native).get(target.get("declaration")) if native else None
                    if found:
                        target_rows.append(found)
                    display_mapping[row["display_name"]] = target.get("declaration", row["display_name"])
                comparison = self.compare_reports(original, {**original, "declarations": target_rows,
                    "raw_declaration_count": len(target_rows)}, display_mapping, renames=renames)
                issues.extend(comparison["issues"])
                verified.extend(key for key, row in declared.items()
                                if row["display_name"] in comparison["verified_original_names"])
            mapped = {(row["module"], row["declaration"]) for row in mapping.values()}
            for module, report in target_reports.items():
                for row in report["declarations"]:
                    if (module, row["display_name"]) in mapped:
                        continue
                    if row["kind"] == "axiom" or row.get("direct_sorry"):
                        issues.append("new axiom or sorry-bearing declaration: " + module + ":" + row["display_name"])
                    for axiom in row["axioms"]:
                        # New helper declarations may use only Lean's ordinary
                        # logical assumptions, never inherit a project's old hole.
                        standard = {("str", ("anonymous",), "propext"),
                            ("str", ("str", ("anonymous",), "Classical"), "choice"),
                            ("str", ("str", ("anonymous",), "Quot"), "sound")}
                        if self._name_key(axiom["reference"]["name_ast"]) not in standard:
                            issues.append("new declaration expands project trust: " + module + ":" + row["display_name"])
        self.require_inputs(root, baseline)
        require_source_matches(paths, state)
        if contract.source_identity(root) != before:
            issues.append("source/environment changed during final migration verification")
        compiled_receipt = bump_cache.compiled_receipt(root, compiled_inputs) if compiled_inputs else None
        if not compiled_receipt or not bump_cache.compiled_receipt_current(root, compiled_receipt):
            issues.append("compiled native inputs are missing or changed during final review")
        native_complete = not issues and set(verified) == set(index["occurrences"])
        if not native_complete and not issues:
            issues.append("native checks did not cover all original occurrences")
        report = {**before, "snapshot_id": "review-" + uuid.uuid4().hex,
            "policy_sha256": contract.policy_hash(), "project_baseline_sha256": baseline["sha256"],
            "project_verification": self.coverage(baseline),
            "compiled_receipt": compiled_receipt,
            "passed": not issues, "issues": sorted(set(issues)), "blockers": [],
            "solution_candidate": formal["solution_candidate"], "solution_sha256": formal["solution_sha256"],
            "formalization_revision": formal["revision"], "contract_sha256": frozen["sha256"],
            "spec_sha256": self.digest(formal["spec"]), "repairs_sha256": runtime.repair_digest(state),
            "external_declarations": {}, "prerequisite_declarations": {},
            "representation_reviews": representation_snapshot(state),
            "accepted_candidates": {key: row.get("accepted_candidate") for key, row in state["formal_tasks"].items()},
            "task_statuses": {key: row["status"] for key, row in state["formal_tasks"].items()},
            "declarations": {output["declaration"]: key for key, row in state["formal_tasks"].items()
                             for output in row.get("outputs", [])},
            "migration_review": {"policy": self.POLICY, "native_complete": native_complete,
                "original_occurrences": sorted(index["occurrences"]), "verified_occurrences": sorted(set(verified)),
                "empty_module_commands": empty_module_commands(index),
                "occurrence_declarations": {key: row["declaration"] for key, row in frozen["migration_correspondences"].items()},
                "helper_modules": sorted(set(target_layout["modules"].values()) - migration["selected_modules"].keys()),
                "scope_sha256": migration["scope"]["sha256"], "native_reports": receipts,
                "correspondences_sha256": self.digest(frozen["migration_correspondences"])},
            "build": build}
        record = artifacts.store_text(paths.artifacts, json.dumps(report, sort_keys=True) + "\n",
                                      kind="bump_machine_review", producer="Unity")
        return {key: value for key, value in report.items() if key != "build"} | {"artifact_id": record["artifact_id"]}

    def validate_native_snapshot(self, state: 'dict', report: 'dict') -> 'None':
        """Pure saved-evidence binding; performs no build, imports or publication."""
        empty_module_commands = bump_planner.empty_module_commands
        frozen = state["formalization"]["contract"]
        baseline = frozen["project_baseline"]
        migration = baseline["migration"]
        review = report.get("migration_review") or {}
        self.require_original_obligations(baseline, frozen.get("requirements", []))
        expected = sorted(migration["original_index"]["occurrences"])
        if (review.get("policy") != self.POLICY or review.get("original_occurrences") != expected
                or review.get("empty_module_commands", {}) != empty_module_commands(migration["original_index"])
                or review.get("occurrence_declarations") != {key: row["declaration"]
                    for key, row in frozen.get("migration_correspondences", {}).items()}
                or review.get("scope_sha256") != migration["scope"]["sha256"]
                or review.get("correspondences_sha256") != self.digest(frozen.get("migration_correspondences", {}))
                or report.get("project_verification") != self.coverage(baseline)):
            raise ValueError("native migration review has stale scope or original obligations")
        if report.get("passed"):
            if (review.get("native_complete") is not True or review.get("verified_occurrences") != expected
                    or not report.get("compiled_receipt")
                    or len(review.get("native_reports", [])) != 2 * len(migration["selected_modules"]) + len(review.get("helper_modules", []))
                    or {(row.get("module"), row.get("side")) for row in review.get("native_reports", [])}
                    != ({(module, side) for module in migration["selected_modules"] for side in ("original", "target")}
                        | {(module, "helper") for module in review.get("helper_modules", [])})):
                raise ValueError("provisional repair receipts cannot establish final native migration acceptance")

    def snapshot_is_current(self, paths, state: 'dict', report: 'dict', *, require_complete: 'bool' = True) -> 'bool':
        from . import artifacts
        bump_cache = bump_workspace
        contract = bump_contract
        runtime = bump_state
        require_source_matches = bump_spec.require_source_matches
        try:
            if not report:
                return False
            self.validate_native_snapshot(state, report)
            runtime._validate_snapshot_binding(state, report, require_passed=report.get("passed") is True)
            baseline = state["formalization"]["contract"]["project_baseline"]
            self.require_inputs(paths.project_root, baseline)
            require_source_matches(paths, state)
            current = contract.source_identity(paths.project_root)
            if any(report.get(key) != current[key] for key in current):
                return False
            if require_complete and not runtime.all_formal_tasks_complete(state):
                return False
            if report.get("passed") and not bump_cache.compiled_receipt_current(paths.project_root, report.get("compiled_receipt")):
                return False
            for reference in report.get("migration_review", {}).get("native_reports", []):
                content = artifacts.artifact_bytes(paths.artifacts, reference["artifact_id"])
                if hashlib.sha256(content).hexdigest() != reference["sha256"]:
                    return False
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False


bump_migration = Migration()


class Planner:
    """Read Lean diagnostics, assign Bump tasks and check the project."""

    artifacts = artifacts
    bump_workspace = bump_workspace
    bump_jobs = bump_workspace
    digest = staticmethod(bump_inventory.digest)
    validate_index = bump_inventory.validate_index
    _ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    _LOCATION = re.compile(r"^(?:(error|warning|info):\s*)?(.+?\.lean):(\d+):(\d+):\s*(?:(error|warning|info):\s*)?(.*)$")

    def scheduling_imports(self, root: 'Path', index: 'dict') -> 'dict':
        """Current native headers, with explicit parser-only scheduling fallback.

    The copied native helper distinguishes parser-invalid headers from file,
    compiler and loader failures in its structured issues list. Only parser
    failures reuse original scheduling edges, and final acceptance never uses
    this record in place of a successful fresh build/native inspection.
    """
        paths = sorted(row["path"] for row in index["modules"].values())
        checked = self.bump_workspace._checked_files(root, paths)
        executable = self.bump_workspace._executable(root)
        result = self.bump_jobs.run(root, ["lake", "env", str(executable), "--imports", *checked], cwd=root,
                              owner="Unity", task_id="migration-imports", serialize_build=True)
        try:
            report = json.loads(result.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise ValueError("native current-import inspection did not return structured evidence") from exc
        if not isinstance(report, dict):
            raise ValueError("native current-import inspection returned non-object evidence")
        imports, issues = report.get("imports"), report.get("issues")
        if not isinstance(imports, dict) or not isinstance(issues, list):
            raise ValueError("native current-import inspection returned incomplete evidence")
        invalid = set()
        for issue in issues:
            path = next((path for path in paths if isinstance(issue, str)
                         and issue.startswith("invalid Lean import header in " + path + ": ")), None)
            if path is None:
                raise ValueError("native current-import inspection failed outside header parsing")
            invalid.add(path)
        if (result.returncode not in {0, 1} or bool(result.returncode) != bool(issues)
                or set(imports) != set(paths) - invalid
                or any(not isinstance(names, list) or any(not isinstance(name, str) or not name for name in names)
                       or len(set(names)) != len(names) for names in imports.values())):
            raise ValueError("native current-import inspection returned inconsistent evidence")
        return {"current_imports": {module: imports.get(row["path"], row["imports"])
                                   for module, row in index["modules"].items()},
                "current_imports_complete": not invalid,
                "scheduling_header_fallbacks": sorted(invalid)}

    def parse_diagnostics(self, output: 'str', root: 'Path', *, source_sha256: 'str', returncode: 'int') -> 'dict':
        rows = []
        for line in self._ANSI.sub("", output).splitlines():
            match = self._LOCATION.match(line)
            if match:
                prefix, filename, line_number, column, middle, message = match.groups()
                path = Path(filename)
                if path.is_absolute():
                    try:
                        path = path.relative_to(root)
                    except ValueError:
                        path = None
                if path is not None and ".." in path.parts:
                    path = None
                severity = middle or prefix or "error"
                lower = message.casefold()
                kind = "import" if any(term in lower for term in ("unknown module", "object file", "unknown package")) else "declaration"
                row = {"path": path.as_posix() if path is not None else None, "line": int(line_number),
                       "column": int(column), "severity": severity, "kind": kind, "message": message}
                row["id"] = "diag-" + self.digest([source_sha256, row])
                rows.append(row)
            elif line.startswith(("error:", "fatal error:", "PANIC", "uncaught exception")):
                if line.strip() in {"error: build failed", "error: Lean exited with code 1"}:
                    continue
                row = {"path": None, "line": None, "column": None, "severity": "error",
                       "kind": "environment", "message": line}
                row["id"] = "diag-" + self.digest([source_sha256, row])
                rows.append(row)
        if returncode and not any(row["severity"] == "error" for row in rows):
            rows.append({"id": "diag-" + self.digest([source_sha256, returncode, output]), "path": None,
                         "line": None, "column": None, "severity": "error", "kind": "environment",
                         "message": "Build failed without a located diagnostic; inspect the preserved compiler log."})
        return {"diagnostics": rows, "unmapped_error_count": sum(
            row["severity"] == "error" and row["path"] is None for row in rows)}

    def original_line(self, original: 'str', current: 'str', line: 'int') -> 'int':
        """Map a current compiler location back through edits to the original input.

    Changed regions map into their original region; exact unchanged lines retain
    their precise identity. Native final validation never relies on this hint.
    """
        before, after = original.splitlines(), current.splitlines()
        at = max(0, line - 1)
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
            if j1 <= at < j2:
                return (i1 + at - j1 + 1) if tag == "equal" else min(max(1, i1 + 1), max(1, i2))
        return max(1, len(before))

    def occurrence_ids_at(self, index: 'dict', path: 'str', line: 'int', column: 'int' = 0) -> 'list[str]':
        matches = []
        for key, row in index["occurrences"].items():
            span = row.get("range")
            if row["path"] != path or not span:
                continue
            if (span["start_line"] <= line <= span["end_line"]
                    and (line != span["start_line"] or column >= span["start_column"])
                    and (line != span["end_line"] or column < span["end_column"])):
                matches.append(((span["end_line"] - span["start_line"], span["end_column"] - span["start_column"]),
                                row.get("is_internal", False), key))
        if not matches:
            return []
        smallest = min((size, internal) for size, internal, _ in matches)
        return sorted(key for size, internal, key in matches if (size, internal) == smallest)

    def diagnostics_from_output(self, root: 'Path', index: 'dict', output: 'str', returncode: 'int',
                                *, original_root: 'Path | None' = None, build_dir: 'str | None' = None) -> 'dict':

        root = Path(root).resolve()
        files = bump_preparation.source_files(root, build_dir=build_dir)
        parsed = self.parse_diagnostics(output, root, source_sha256=self.digest(files), returncode=returncode)
        if original_root is None:
            try:
                saved = json.loads((root / ".unity/bump/migration.json").read_text())
                original_root = Path(saved["original_root"])
            except (OSError, ValueError, KeyError):
                original_root = None
        for row in parsed["diagnostics"]:
            path = row["path"]
            line = row["line"]
            if path and line:
                if original_root is not None and (Path(original_root) / path).is_file() and (root / path).is_file():
                    line = self.original_line((Path(original_root) / path).read_text(), (root / path).read_text(), line)
                row["original_line"] = line
                row["occurrence_ids"] = self.occurrence_ids_at(index, path, line, row["column"])
            else:
                row["occurrence_ids"] = []
        errors = [row for row in parsed["diagnostics"] if row["severity"] == "error"]
        return {**parsed, "errors": errors, "unmapped": [row for row in errors if not row["path"]],
                "source_sha256": self.digest(files), "source_files": files,
                "passed": returncode == 0, "returncode": returncode,
                "blocked_modules": sorted({module for module, entry in index["modules"].items()
                                           if any(row["kind"] == "import" and row["path"] == entry["path"] for row in errors)})}

    def collect_build_diagnostics(self, target_root: 'Path', index: 'dict', *, artifact_dir: 'Path',
                                  original_root: 'Path | None' = None, scope: 'dict | None' = None) -> 'dict':

        root = Path(target_root).resolve()
        build_dir = scope["build_dir"] if scope is not None else None
        files = bump_preparation.source_files(root, build_dir=build_dir)
        source_sha = self.digest(files)
        # Native default targets define the normal build. Explicit selected module
        # facets also cover local support files in that frozen import closure.
        modules = sorted(index["modules"])
        command = ["lake", "--rehash", "build", *["+" + module for module in modules]]
        result = self.bump_jobs.run(root, command, cwd=root, task_id="migration-diagnostics", serialize_build=True)
        output = result.stdout + "\n" + result.stderr
        record = self.artifacts.store_text(artifact_dir, output, kind="bump_build_diagnostics", producer="Unity")
        parsed = self.diagnostics_from_output(root, index, output, result.returncode,
                                         original_root=original_root, build_dir=build_dir)
        if bump_preparation.source_files(root, build_dir=build_dir) != files:
            raise ValueError("target source changed while collecting compiler diagnostics")
        return {**parsed, "passed": result.returncode == 0, "returncode": result.returncode,
                "source_sha256": source_sha, "source_files": files,
                "log_ref": {"artifact_id": record["artifact_id"], "sha256": record["sha256"]},
                "command": command, "not_an_acceptance_check": True}

    def _components(self, rows: 'dict') -> 'list[list[str]]':
        """Original mutual declarations are the only mandatory declaration groups."""
        # Iterative traversal does not turn a long declaration chain into a Python
        # recursion failure before model dispatch.
        visited, order = set(), []
        reverse = {key: [] for key in rows}
        for key, row in rows.items():
            for dependency in row["dependencies"]:
                reverse[dependency].append(key)
        for root in sorted(rows):
            if root in visited:
                continue
            visited.add(root)
            stack = [(root, iter(rows[root]["dependencies"]))]
            while stack:
                key, children = stack[-1]
                try:
                    child = next(children)
                except StopIteration:
                    order.append(key)
                    stack.pop()
                    continue
                if child not in visited:
                    visited.add(child)
                    stack.append((child, iter(rows[child]["dependencies"])))
        assigned, result = set(), []
        for root in reversed(order):
            if root in assigned:
                continue
            assigned.add(root)
            members, pending = [], [root]
            while pending:
                key = pending.pop()
                members.append(key)
                for parent in reverse[key]:
                    if parent not in assigned:
                        assigned.add(parent)
                        pending.append(parent)
            result.append(sorted(members))
        return result

    def declaration_group_kind(self, occurrences: 'dict', ids: 'list[str]') -> 'str':
        """Classify actual source declarations, never arbitrary same-file work.

    Multiple raw kernel occurrences may come from one exact source declaration.
    Unranged generated members need structural dependency connections to that
    native-ranged family; sharing a file or overlapping lines is insufficient.
    """
        members = set(ids)
        if not members or len(members) != len(ids) or not members <= occurrences.keys():
            raise ValueError("declaration group requires distinct original occurrences")
        if len(members) == 1:
            return "declaration"
        components = self._components(occurrences)
        if any(members == set(component) for component in components):
            return "mutual"
        ranged = [occurrences[key] for key in members if occurrences[key].get("range")]
        if (not ranged or len({occurrences[key]["path"] for key in members}) != 1
                or any(row["range"] != ranged[0]["range"] for row in ranged)):
            raise ValueError("unrelated declarations require separate assignments")
        if len(ranged) == len(members):
            return "declaration"
        neighbors = {key: set(occurrences[key]["dependencies"]) & members for key in members}
        for key in members:
            for dependency in tuple(neighbors[key]):
                neighbors[dependency].add(key)
        reached = {key for key in members if occurrences[key].get("range")}
        pending = list(reached)
        while pending:
            key = pending.pop()
            new = neighbors[key] - reached
            reached.update(new)
            pending.extend(new)
        if reached != members:
            raise ValueError("unranged generated occurrences must connect structurally to their declaration owner")
        return "declaration"

    def empty_module_commands(self, index: 'dict') -> 'dict':
        """Static command obligations for exactly the native zero-declaration modules."""
        return {"source-command-" + self.digest([module, row["path"], row["source_sha256"]]):
                {"module": module, "path": row["path"], "source_sha256": row["source_sha256"]}
                for module, row in sorted(index["modules"].items()) if not row["occurrence_ids"]}

    def plan_repairs(self, index: 'dict', diagnostics: 'dict', source: 'dict', prior_state: 'dict | None' = None) -> 'dict':
        self.validate_index(index)
        occurrences = index["occurrences"]
        commands = self.empty_module_commands(index)
        command_by_module = {row["module"]: key for key, row in commands.items()}
        components = self._components(occurrences)
        by_occurrence = {key: members for members in components for key in members}
        refs = {row["path"].removeprefix(".unity/source/"): row["ref_id"] for row in source["source_refs"]}
        by_file = {entry["path"]: module for module, entry in index["modules"].items()}
        errors = [row for row in diagnostics["diagnostics"] if row["severity"] == "error"]
        if diagnostics.get("unmapped_error_count") or any(row["path"] not in by_file for row in errors):
            raise ValueError("target build has an unlocated or out-of-scope failure; compiler log is preserved")
        # Missing local imports are consequences of failing prerequisites. They do
        # not invent repairs for every declaration in every downstream module.
        failing_modules = {by_file[row["path"]] for row in errors if row["kind"] != "import"}
        imports = diagnostics.get("current_imports", {module: row["imports"] for module, row in index["modules"].items()})
        blocked_modules = set(diagnostics.get("blocked_modules", []))
        for module in index["modules"]:
            seen, pending = set(), list(imports.get(module, []))
            while pending:
                dependency = pending.pop()
                if dependency in seen:
                    continue
                seen.add(dependency)
                pending.extend(imports.get(dependency, []))
            if seen & failing_modules:
                blocked_modules.add(module)
        prior = (prior_state or {}).get("formal_tasks", {})
        for task_id, task in prior.items():
            metadata = task.get("migration")
            if not isinstance(metadata, dict) or not metadata:
                raise ValueError(f"migration task {task_id!r} is missing its identity")
        nodes = {key: deepcopy(row) for key, row in prior.items()}
        existing_owners = {}
        for task_id, node in nodes.items():
            for original_id in node["migration"]["original_ids"]:
                existing_owners.setdefault(original_id, set()).add(task_id)
        active, grouped = set(), {}
        active.update(key for key, node in nodes.items() if node["migration"].get("critic_reopen")
                      or node.get("faithfulness", {}).get("status") == "changes_requested")
        active.update(key for key, node in nodes.items() if node.get("status") != "complete"
                      and node["migration"]["module"] in blocked_modules)
        for error in errors:
            module, path = by_file[error["path"]], error["path"]
            if error["kind"] == "import" and failing_modules:
                dependencies = set(imports.get(module, []))
                pending = list(dependencies)
                while pending:
                    imported = pending.pop()
                    for dependency in imports.get(imported, []):
                        if dependency not in dependencies:
                            dependencies.add(dependency)
                            pending.append(dependency)
                if dependencies & failing_modules:
                    continue
            direct = error.get("occurrence_ids") or self.occurrence_ids_at(
                index, path, error.get("original_line", error["line"]), error.get("column", 0))
            members = sorted({key for item in direct for key in by_occurrence[item]})
            replacements = sorted({owner for original_id in members for owner in existing_owners.get(original_id, ())})
            if replacements:
                # Refinement owns these original identities now. Compiler refresh
                # cannot recreate the retired parent or lose its replacement work.
                for task_id in replacements:
                    previous = nodes[task_id]["migration"]
                    active.add(task_id)
                    grouped.setdefault(task_id, {"members": list(previous["original_ids"]),
                        "module": previous["module"], "path": previous["path"], "kind": previous["kind"],
                        "diagnostics": [], "line": error.get("original_line", error["line"])})["diagnostics"].append(error)
                continue
            if members:
                task_id = members[0] if len(members) == 1 else "decl-" + self.digest(members)
                kind = self.declaration_group_kind(occurrences, members)
            else:
                # An import/syntax command has an explicit location and its own
                # assignment. It is not a module-wide declaration repair request.
                location = error.get("original_line", error["line"])
                lengths = index["modules"][module].get("line_lengths", [])
                if type(location) is not int or not 1 <= location <= len(lengths):
                    raise ValueError("source-command diagnostic lies outside the sealed original source lines")
                task_id = "command-" + self.digest([path, location])
                kind = "command"
            active.add(task_id)
            grouped.setdefault(task_id, {"members": members, "module": module, "path": path,
                                        "kind": kind, "diagnostics": [], "line": error.get("original_line", error["line"])})["diagnostics"].append(error)
        owner = {key: task_id for task_id, row in grouped.items() for key in row["members"]}
        for task_id, row in nodes.items():
            for key in row["migration"]["original_ids"]:
                owner.setdefault(key, task_id)
        for task_id, group in grouped.items():
            ids, module, path = group["members"], group["module"], group["path"]
            governed = ids or index["modules"][module]["occurrence_ids"]
            command_obligation = command_by_module.get(module) if not ids else None
            if not governed and not command_obligation:
                raise ValueError("source-command repair has no original declaration obligation; retained for explicit planning")
            obligations = governed or [command_obligation]
            names = [occurrences[key]["display_name"] for key in ids]
            title = ", ".join(names) if names else f"Source command at {path}:{group['line']}"
            if task_id not in nodes:
                nodes[task_id] = {"id": task_id, "task_id": task_id, "title": title,
                    "predicted_kind": occurrences[ids[0]]["kind"] if len(ids) == 1 else group["kind"],
                    "source_components": [refs["project/" + path]],
                    "anchor_ids": ["anchor-" + key for key in obligations],
                    "requirement_ids": ["requirement-" + key for key in obligations],
                    "informal_statement": ("Migrate the original declaration " + title + "; preserve its original meaning and trust."
                        if ids else f"Repair the source command at {path}:{group['line']} while preserving original declarations."),
                    "informal_proof": None, "statement_dependencies": [], "proof_dependencies": [],
                    "proposed_formal_statement": None, "proposed_formal_strategy": None,
                    "lean_file": path, "lean_decl": names[0] if len(names) == 1 else ""}
            dependencies = set(nodes[task_id].get("dependencies", [])) if task_id in prior else set()
            pending, seen = [dependency for key in ids for dependency in occurrences[key]["dependencies"]], set(ids)
            while pending:
                key = pending.pop()
                if key in seen:
                    continue
                seen.add(key)
                if key in owner and owner[key] != task_id:
                    dependencies.add(owner[key])
                else:
                    pending.extend(occurrences[key]["dependencies"])
            node = nodes[task_id]
            node["proof_dependencies"] = sorted(dependencies)
            node["dependencies"] = sorted(set(node.get("statement_dependencies", [])) | dependencies)
            node["migration"] = {**node.get("migration", {}), "original_ids": ids, "module": module, "path": path, "kind": group["kind"],
                "original_ranges": [occurrences[key].get("range") for key in ids],
                "diagnostic_ids": [error["id"] for error in group["diagnostics"]],
                "diagnostics": deepcopy(group["diagnostics"]), "command_line": group["line"] if not ids else None}
            if not ids:
                line = group["line"]
                node["migration"]["original_ranges"] = [{"start_line": line, "start_column": 0,
                    "end_line": line, "end_column": index["modules"][module]["line_lengths"][line - 1]}]
                if command_obligation:
                    node["migration"]["command_obligation"] = command_obligation
        # Requirements describe the entire original universe even when a declaration
        # compiles unchanged and has no repair task. Refinement changes ownership only.
        anchors, requirements, arguments = [], [], []
        used_refs = set()
        for key, row in sorted(occurrences.items()):
            ref = refs["project/" + row["path"]]
            used_refs.add(ref)
            anchor = "anchor-" + key
            anchors.append({"id": anchor, "source_ref": ref, "location": self.json_location(row),
                            "excerpt": row["display_name"]})
            tasks = sorted(task_id for task_id, node in nodes.items() if "requirement-" + key in node["requirement_ids"])
            requirement = "requirement-" + key
            requirements.append({"id": requirement, "statement": "Preserve original " + row["kind"] + " " + row["display_name"]
                + " in " + row["module"] + ", including its behavior and inherited trust boundary.",
                "source_components": [ref], "tasks": tasks, "anchor_ids": [anchor]})
            arguments.append({"requirement_id": requirement, "anchor_ids": [anchor],
                              "outline": "Compare the bumped declaration and explicit refinements against this immutable original occurrence.",
                              "prerequisites": [], "repair_ids": []})
        for key, row in commands.items():
            ref = refs["project/" + row["path"]]
            used_refs.add(ref)
            anchor = "anchor-" + key
            anchors.append({"id": anchor, "source_ref": ref, "location": row["path"],
                            "excerpt": "Original command-only module " + row["module"] + " at source SHA256 " + row["source_sha256"]})
            requirement = "requirement-" + key
            requirements.append({"id": requirement,
                "statement": "Preserve the import and source-command role of original command-only module " + row["module"]
                             + "; it has no original declarations, and repairs require a separately bounded command assignment.",
                "source_components": [ref], "tasks": sorted(task_id for task_id, node in nodes.items()
                    if requirement in node["requirement_ids"]), "anchor_ids": [anchor]})
            arguments.append({"requirement_id": requirement, "anchor_ids": [anchor],
                "outline": "Review the original source commands against the selected build and native empty-module evidence; do not invent a declaration.",
                "prerequisites": [], "repair_ids": []})
        references = []
        for ref in source["source_refs"]:
            if ref["ref_id"] not in used_refs:
                key = "reference-" + self.digest(ref["ref_id"])
                anchors.append({"id": key, "source_ref": ref["ref_id"], "location": ref["path"],
                                "excerpt": "Immutable migration input " + ref["path"]})
                references.append(key)
        return {"version": 1, "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"],
            "chunks": [nodes[key] for key in sorted(nodes)], "compiler_tasks": sorted(active),
            "requirements": requirements, "spec": {"version": 1, "anchors": anchors,
                "scope": {"targets": ["anchor-" + key for key in [*sorted(occurrences), *commands]], "references": references, "excluded": []},
                "prerequisites": [], "arguments": arguments}, "diagnostics_source_sha256": diagnostics["source_sha256"]}

    def json_location(self, row: 'dict') -> 'str':
        span = row.get("range")
        return row["path"] + (f":{span['start_line']}:{span['start_column']}" if span else " (generated occurrence)")

    _TARGET = re.compile(r"\+?[A-Za-z_][A-Za-z0-9_.-]*(?::[A-Za-z_][A-Za-z0-9_.-]*)?\Z")
    _MAX_CHECKS = 32
    _MAX_TARGETS = 24

    def normalize(self, commands) -> 'list[list[str]]':
        """Validate exact argv without shell interpretation or destructive options."""
        if not isinstance(commands, list) or len(commands) > self._MAX_CHECKS:
            raise ValueError("project checks must be a bounded list of argv lists")
        result = []
        for argv in commands:
            if (not isinstance(argv, list) or len(argv) < 2 or len(argv) > self._MAX_TARGETS + 2
                    or any(not isinstance(arg, str) or len(arg) > 200 for arg in argv) or argv[0] != "lake"):
                raise ValueError("project checks must use lake build or lake test")
            if argv[1] == "test":
                if len(argv) != 2: raise ValueError("lake test does not accept additional arguments")
            elif argv[1] == "build":
                if any(not self._TARGET.fullmatch(arg) for arg in argv[2:]):
                    raise ValueError("lake build targets must be simple target names")
            else:
                raise ValueError("project checks must use lake build or lake test")
            if argv not in result: result.append(list(argv))
        return result

    def add_to_state(self, state: 'dict', commands, author: 'str', *, task_id=None, snapshot_id=None) -> 'list[list[str]]':

        requested = self.normalize(commands)
        if not requested: raise ValueError("at least one project check is required")
        pending = list(state.get("config_requests", {}).values()) + list(state.get("tasks", {}).values())
        if (state.get("config", {}).get("lake_args") or any(
                row.get("status") in {"pending", "scheduled", "running", "submitted", "merging"}
                and row.get("requested_config", {}).get("lake_args") for row in pending)):
            raise ValueError("exact required project checks cannot be combined with configured or pending Lake options")
        existing = self.normalize(state.get("required_project_checks", []))
        added = [argv for argv in requested if argv not in existing]
        if len(existing) + len(added) > self._MAX_CHECKS: raise ValueError("too many required project checks")
        if added:
            state["required_project_checks"] = existing + deepcopy(added)
            state["project_check_revision"] = state.get("project_check_revision", 0) + 1
            bump_tasks._event(state, "project_checks_requested", author, task_id=task_id,
                              snapshot_id=snapshot_id, commands=deepcopy(added),
                              check_revision=state["project_check_revision"])
        return requested


bump_planner = Planner()


class Preparation:
    """Prepare the original and target projects for declaration migration. Set the target toolchain and
package configuration."""

    bump_jobs = bump_workspace
    bump_project = bump_project
    bump_workspace = bump_workspace
    digest = staticmethod(bump_inventory.digest)
    ProjectError = ValueError
    _NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_']*")
    _CONFIG = ("lean-toolchain", "lakefile.toml", "lakefile.lean", "lake-manifest.json")
    _RUNTIME = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}

    def git(self, root: 'Path', *args: 'str') -> 'str':
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
        if result.returncode:
            raise ValueError(result.stderr.strip() or "Bump Git operation failed")
        return result.stdout.strip()

    def checked_build_dir(self, root: 'Path', build_dir: 'str') -> 'str':
        """Accept only the exact project-local directory returned by native Lake."""
        if not isinstance(build_dir, str) or not build_dir or "\x00" in build_dir:
            raise ValueError("native Lake build directory is missing or invalid")
        relative = Path(build_dir)
        root = Path(root).resolve()
        output = root / relative
        if (relative.is_absolute() or ".." in relative.parts or relative.as_posix() != build_dir
                or output == root or not output.resolve().is_relative_to(root)
                or any((root / Path(*relative.parts[:n])).is_symlink()
                       for n in range(1, len(relative.parts) + 1))
                or (output.exists() and not output.is_dir())):
            raise ValueError("native Lake build directory must be canonical and strictly project-local")
        return build_dir

    def source_files(self, root: 'Path', *, build_dir: 'str | None' = None) -> 'dict[str, str]':
        root = Path(root).resolve()
        output = root / self.checked_build_dir(root, build_dir) if build_dir is not None else None
        result = {}
        for directory, dirs, files in os.walk(root):
            dirs[:] = [name for name in dirs if name not in self._RUNTIME
                       and (output is None or Path(directory) / name != output)]
            for name in [*dirs, *files]:
                path = Path(directory) / name
                if name in self._RUNTIME:
                    continue
                relative = path.relative_to(root)
                if path.is_symlink():
                    raise ValueError("Bump input symlinks require explicit handling: " + relative.as_posix())
                if path.is_file():
                    result[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        return dict(sorted(result.items()))

    def config_hashes(self, root: 'Path') -> 'dict':
        return {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                for name in self._CONFIG if (root / name).is_file()}

    def manifest(self, root: 'Path') -> 'dict':
        path = root / "lake-manifest.json"
        if path.is_symlink() or not path.is_file():
            raise ValueError("Bump requires a regular pinned Lake manifest")
        result = json.loads(path.read_text())
        packages = result.get("packages")
        if (not isinstance(packages, list) or result.get("packagesDir", ".lake/packages") != ".lake/packages"
                or any(not isinstance(row, dict) or row.get("type") != "git"
                       or not re.fullmatch(r"[0-9a-fA-F]{40}", str(row.get("rev", ""))) for row in packages)
                or len({row["name"] for row in packages}) != len(packages)):
            raise ValueError("Bump requires unique pinned Git dependencies in project-local storage")
        for row in packages:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", row["name"]):
                raise ValueError("invalid Lake dependency name")
            subdir = Path(row.get("subDir") or ".")
            if subdir.is_absolute() or ".." in subdir.parts:
                raise ValueError("dependency subdirectory escapes its checkout")
        return result

    def _strip_comments(self, text: 'str') -> 'str':
        """Preserve line positions while ignoring nested Lean comments and strings."""
        output: 'list[str]' = []
        index, depth = 0, 0
        in_string = False
        while index < len(text):
            pair = text[index:index + 2]
            char = text[index]
            if depth:
                if pair == "/-":
                    depth += 1
                    output.extend("  ")
                    index += 2
                    continue
                if pair == "-/":
                    depth -= 1
                    output.extend("  ")
                    index += 2
                    continue
                output.append("\n" if char == "\n" else " ")
            elif in_string:
                if char == "\\" and index + 1 < len(text):
                    output.extend("  ")
                    index += 2
                    continue
                if char == '"':
                    in_string = False
                output.append("\n" if char == "\n" else " ")
            elif pair == "/-":
                depth = 1
                output.extend("  ")
                index += 2
                continue
            elif pair == "--":
                end = text.find("\n", index)
                if end < 0:
                    end = len(text)
                output.extend(" " * (end - index))
                index = end
                continue
            elif char == '"':
                in_string = True
                output.append(" ")
            else:
                output.append(char)
            index += 1
        if depth or in_string:
            raise self.ProjectError("Unterminated Lean comment or string in project source")
        return "".join(output)

    def _edit_toml(self, source: 'str', pins: 'dict[str, str]') -> 'str':
        parsed = tomllib.loads(source)
        requirements = parsed.get("require", [])
        if not isinstance(requirements, list):
            raise self.ProjectError("Only TOML [[require]] dependencies can be pinned")
        names = [entry.get("name") for entry in requirements]
        if len(set(names)) != len(names):
            raise self.ProjectError("Duplicate TOML dependency names")
        for name in pins:
            if name not in names:
                raise self.ProjectError(f"Requested dependency is not a direct TOML requirement: {name}")
        blocks = list(re.finditer(r"(?m)^\s*\[\[require\]\]\s*(?:#.*)?$", source))
        replacements: 'list[tuple[int, int, str]]' = []
        changed: 'set[str]' = set()
        for block in blocks:
            end_match = re.search(r"(?m)^\s*\[", source[block.end():])
            end = block.end() + end_match.start() if end_match else len(source)
            content = source[block.end():end]
            entry = tomllib.loads("[[require]]" + content)["require"][0]
            name = entry.get("name")
            if name not in pins:
                continue
            if "git" not in entry or "path" in entry:
                raise self.ProjectError(f"Dependency {name} is not a declarative Git requirement")
            rev = re.search(r"(?m)^(\s*rev\s*=\s*)(?:\"[^\"\n]*\"|'[^'\n]*')(\s*(?:#.*)?)$", content)
            if rev:
                content = content[:rev.start()] + rev.group(1) + json.dumps(pins[name]) + rev.group(2) + content[rev.end():]
            elif "rev" not in entry:
                content = content.rstrip() + "\nrev = " + json.dumps(pins[name]) + "\n\n"
            else:
                raise self.ProjectError(f"Unsupported revision syntax for {name}")
            replacements.append((block.end(), end, content))
            changed.add(name)
        if changed != set(pins):
            raise self.ProjectError("Unsupported TOML dependency table layout")
        for start, end, content in reversed(replacements):
            source = source[:start] + content + source[end:]
        final = tomllib.loads(source)
        expected = json.loads(json.dumps(parsed))
        for entry in expected.get("require", []):
            if entry["name"] in pins:
                entry["rev"] = pins[entry["name"]]
        if final != expected:
            raise self.ProjectError("TOML transition changed unrelated configuration")
        return source

    def _edit_lean(self, source: 'str', pins: 'dict[str, str]') -> 'str':
        # Deliberately narrow: executable Lake configuration is not rewritten by an
        # LLM or guessed from a partial parse. Unsupported forms require a new adapter.
        for name, revision in pins.items():
            if not self._NAME.fullmatch(name) or "." in name:
                raise self.ProjectError(f"Unsupported Lean dependency name: {name}")
            # A literal URL/revision may continue on the next indented line. Do not
            # match computed expressions, escaped/multiline strings, nested commands
            # or comments between tokens. In particular, an unpinned match must not
            # truncate a following `@ revision`/`with ...` continuation.
            continuation = r"[ \t]*(?:\r?\n[ \t]+)?"
            pattern = re.compile(r"(?m)^require[ \t]+" + re.escape(name) +
                                 r"[ \t]+from[ \t]+git" + continuation +
                                 r'(?P<url>"[^"\\\r\n]+")' +
                                 r"(?:" + continuation + r"@" + continuation +
                                 r'(?P<revision>"[^"\\\r\n]*"))?' +
                                 r"[ \t]*(?:--[^\r\n]*)?(?=\r?$)")
            matches = list(pattern.finditer(source))
            uncommented = self._strip_comments(source)
            real_requirements = len(re.findall(r"(?m)^\s*require\s+" + re.escape(name) + r"\b", uncommented))
            if len(matches) != 1 or real_requirements != 1:
                raise self.ProjectError(f"Unsupported or ambiguous Lean revision syntax for {name}")
            match = matches[0]
            # Do not accidentally replace a require statement inside a block comment.
            if not re.search(r"\brequire\b", uncommented[match.start():match.end()]):
                raise self.ProjectError(f"Commented Lean requirement cannot be edited: {name}")
            following = next((line for line in uncommented[match.end():].splitlines() if line.strip()), "")
            if following and (following[0].isspace() or re.match(r"(?:@(?!\[)|\+|\(|with\b|where\b)", following)):
                raise self.ProjectError(f"Unsupported Lean requirement continuation for {name}")
            if match.group("revision") is None:
                at = match.end("url")
                source = source[:at] + " @ " + json.dumps(revision) + source[at:]
            else:
                source = source[:match.start("revision")] + json.dumps(revision) + source[match.end("revision"):]
        return source

    def parse_dependency_pins(self, values) -> 'dict[str, str]':
        result = {}
        for value in values:
            name, separator, revision = value.partition("=")
            if (not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name)
                    or not re.fullmatch(r"[0-9a-fA-F]{40}|v[0-9]+\.[0-9]+\.[0-9]+(?:-rc[0-9]+)?", revision)
                    or name in result):
                raise ValueError("dependencies require unique NAME=COMMIT or NAME=VERSION pins")
            result[name] = revision
        return result

    def prepare(self, root: 'Path', version: 'str', pins: 'dict', *, run_id: 'str', project_scope: 'str') -> 'dict':
        root = Path(root).resolve()
        if not re.fullmatch(r"(?:leanprover/lean4:)?v[0-9]+\.[0-9]+\.[0-9]+(?:-rc[0-9]+)?|(?:leanprover/lean4:)?nightly-[0-9]{4}-[0-9]{2}-[0-9]{2}", version or ""):
            raise ValueError("Bump requires an exact Lean release or dated nightly")
        if project_scope not in {"build", "all"} or not re.fullmatch(r"bump-[0-9a-f]{12}", run_id):
            raise ValueError("invalid Bump scope or workspace identity")
        if Path(self.git(root, "rev-parse", "--show-toplevel")).resolve() != root:
            raise ValueError("Bump starts at the project Git root")
        self.bump_project._require_clean(root)
        old_manifest = self.manifest(root)
        packages = {row["name"]: row for row in old_manifest["packages"]}
        if set(pins) - set(packages):
            raise ValueError("requested dependency is absent from the original manifest")
        direct = {name: pin for name, pin in pins.items() if not packages[name].get("inherited", False)}
        if pins and not direct:
            raise ValueError("inherited dependency expectations need a direct dependency update")
        configs = [name for name in ("lakefile.toml", "lakefile.lean") if (root / name).is_file()]
        if len(configs) != 1:
            raise ValueError("Bump requires exactly one Lake configuration")
        lakefile = configs[0]
        updated = (self._edit_toml if lakefile.endswith(".toml") else self._edit_lean)((root / lakefile).read_text(), direct)
        head = self.git(root, "rev-parse", "HEAD")
        original_config = self.config_hashes(root)
        # Lake, not a guessed cache path or a second parser for lakefile.lean,
        # defines the build output excluded from the immutable source inventory.
        layout = self.bump_workspace.discover(root, ["--layout-only"])
        build_dir = self.checked_build_dir(root, layout.get("build_dir"))
        self.bump_project._require_clean(root)
        if self.git(root, "rev-parse", "HEAD") != head or self.config_hashes(root) != original_config:
            raise ValueError("original project changed during native layout discovery")
        original_files = self.source_files(root, build_dir=build_dir)
        tracked = set(self.git(root, "ls-files", "-z").split("\0"))
        if any(name == build_dir or name.startswith(build_dir + "/") for name in tracked):
            raise ValueError("native build directory contains tracked original inputs")
        if set(original_files) - tracked:
            raise ValueError("all original non-runtime inputs must be tracked")
        run_root = root / ".unity" / "bump" / run_id
        run_root.mkdir(parents=True, exist_ok=False)
        original, target = run_root / "original", run_root / "target"
        self.git(root, "worktree", "add", "--detach", str(original), head)
        self.git(root, "worktree", "add", "--detach", str(target), head)
        for tree in (original, target):
            (tree / ".unity").mkdir()
        if (self.source_files(original, build_dir=build_dir) != original_files
                or self.source_files(target, build_dir=build_dir) != original_files):
            raise ValueError("fresh migration workspaces differ from tracked original inputs")
        (target / "lean-toolchain").write_text((version if ":" in version else "leanprover/lean4:" + version) + "\n")
        (target / lakefile).write_text(updated)
        return {"version": 1, "policy": "migration-v1", "run_id": run_id,
                "source_root": str(root), "original_root": str(original), "target_root": str(target),
                "original_commit": head, "original_files": original_files, "original_config": self.config_hashes(original),
                "original_manifest": old_manifest, "target_config": self.config_hashes(target),
                "target_version": (target / "lean-toolchain").read_text().strip(), "dependency_pins": dict(pins),
                "direct_dependencies": sorted(direct), "scope": {"mode": project_scope, "build_dir": build_dir}}

    def capture_scope(self, original: 'Path', migration: 'dict') -> 'dict':
        build_dir = self.checked_build_dir(original, migration["scope"].get("build_dir"))
        files = self.source_files(original, build_dir=build_dir)
        if files != migration["original_files"]:
            raise ValueError("original project changed before scope capture")
        layout = self.bump_workspace.discover(original, ["--layout-only"])
        if self.checked_build_dir(original, layout.get("build_dir")) != build_dir:
            raise ValueError("original native build directory changed during preparation")
        if not isinstance(layout.get("default_modules"), dict) or layout.get("unknown_default_targets"):
            raise ValueError("Bump build scope requires native default library/executable targets")
        # Layout-only deliberately reports no per-file ownership. Ask Lake to map
        # the actual original Lean paths without elaborating them; unmatched notes
        # are byte-preserved outside build scope, not compiled or indexed.
        lean_paths = sorted(path for path in files if path.endswith(".lean") and path not in self._CONFIG)
        owned = self.bump_workspace.discover(original, lean_paths)
        if migration["scope"]["mode"] == "all" and owned.get("unmatched"):
            raise ValueError("all-source migration includes files without native module ownership")
        known = {module: path for path, module in owned["modules"].items()}
        selected = dict(known) if migration["scope"]["mode"] == "all" else {
            module: path for path, module in layout["default_modules"].items()}
        if not selected or any(known.get(module) != path for module, path in selected.items()):
            raise ValueError("native default modules do not resolve to the exact original source paths")
        pending = set(selected)
        while pending:
            headers = self.bump_workspace.read_imports(original, [known[module] for module in pending])
            imported = {name for names in headers.values() for name in names if name in known}
            pending = imported - selected.keys()
            selected.update({module: known[module] for module in pending})
        scope = {"version": 1, "mode": migration["scope"]["mode"], "selected_modules": dict(sorted(selected.items())),
                 "excluded_files": {name: sha for name, sha in files.items()
                                    if name not in selected.values() and name not in self._CONFIG},
                 "default_modules": layout["default_modules"], "build_dir": layout["build_dir"]}
        scope["sha256"] = self.digest(scope)
        return scope

    def build(self, root: 'Path', *, task_id: 'str' = "migration-build", modules: 'list[str] | None' = None):
        command = ["lake", "build", *(["+" + module for module in modules] if modules is not None else [])]
        return self.bump_jobs.run(root, command, cwd=root, task_id=task_id, serialize_build=True)

    def resolve_dependencies(self, target: 'Path', migration: 'dict') -> 'dict':
        build_dir = migration["scope"]["build_dir"]
        before = self.source_files(target, build_dir=build_dir)
        direct = migration["direct_dependencies"]
        result = self.bump_jobs.run(target, ["lake", "update", *direct], cwd=target,
                               task_id="migration-dependencies", serialize_build=True) if direct else None
        if result is not None and result.returncode:
            raise ValueError("target dependency update failed: " + (result.stdout + result.stderr)[-2000:])
        after = self.source_files(target, build_dir=build_dir)
        if {k: v for k, v in before.items() if k != "lake-manifest.json"} != {
                k: v for k, v in after.items() if k != "lake-manifest.json"}:
            raise ValueError("dependency update changed project inputs")
        resolved = self.manifest(target)
        old = {row["name"]: row for row in migration["original_manifest"]["packages"]}
        new = {row["name"]: row for row in resolved["packages"]}
        if set(old) != set(new):
            raise ValueError("target dependencies changed outside the supplied complete pin set")
        for name, original in old.items():
            current = new[name]
            pin = migration["dependency_pins"].get(name)
            if pin:
                if (current["rev"] != pin if re.fullmatch(r"[0-9a-fA-F]{40}", pin)
                        else current.get("inputRev") != pin):
                    raise ValueError("target dependency did not resolve its requested pin: " + name)
                if current.get("url") != original.get("url") or current.get("subDir") != original.get("subDir"):
                    raise ValueError("target dependency provenance changed: " + name)
            elif current != original:
                raise ValueError("unrequested dependency changed: " + name)
        return resolved

    def optional_architect(self, target: 'Path', *, mode: 'str', version: 'str', build_dir: 'str | None' = None) -> 'dict':
        if mode == "off":
            return {"status": "skipped", "reason": "disabled"}
        if mode != "auto":
            raise ValueError("LeanArchitect mode must be auto or off")
        from .lake import LEANARCHITECT_GIT, _set_requirement
        old_manifest = self.manifest(target)
        if any(row["name"] == "LeanArchitect" for row in old_manifest["packages"]):
            return {"status": "existing"}
        release = version.split(":")[-1]
        lookup = self.bump_jobs.run(target, ["git", "ls-remote", "--tags", LEANARCHITECT_GIT,
                                        "refs/tags/" + release, "refs/tags/" + release + "^{}"],
                               cwd=target, task_id="optional-architect-lookup")
        tags = {row[1]: row[0] for line in lookup.stdout.splitlines() if len(row := line.split()) == 2}
        revision = tags.get("refs/tags/" + release + "^{}", tags.get("refs/tags/" + release))
        if lookup.returncode or not revision or not re.fullmatch(r"[0-9a-f]{40}", revision):
            return {"status": "skipped", "reason": "matching optional release unavailable"}
        lakefile = next(target / name for name in ("lakefile.toml", "lakefile.lean") if (target / name).is_file())
        manifest_path = target / "lake-manifest.json"
        originals = {path: path.read_bytes() for path in (lakefile, manifest_path)}
        before = self.source_files(target, build_dir=build_dir)
        accepted = False
        try:
            lakefile.write_text(_set_requirement(originals[lakefile].decode(), lakefile, revision))
            updated = self.bump_jobs.run(target, ["lake", "update", "LeanArchitect"], cwd=target,
                                    task_id="optional-architect-update", serialize_build=True)
            if {p: sha for p, sha in self.source_files(target, build_dir=build_dir).items() if p not in {lakefile.name, manifest_path.name}} != {
                    p: sha for p, sha in before.items() if p not in {lakefile.name, manifest_path.name}}:
                raise ValueError("optional package setup changed project source")
            new = {row["name"]: row for row in self.manifest(target)["packages"]}
            old = {row["name"]: row for row in old_manifest["packages"]}
            if updated.returncode or set(new) != set(old) | {"LeanArchitect"} or any(new[n] != row for n, row in old.items()):
                return {"status": "skipped", "reason": "optional package requires incompatible dependencies"}
            row = new["LeanArchitect"]
            if row.get("url") != LEANARCHITECT_GIT or row.get("rev") != revision:
                raise ValueError("optional package resolved an unexpected source")
            result = self.bump_jobs.run(target, ["lake", "build", "LeanArchitect"], cwd=target,
                                   task_id="optional-architect-build", serialize_build=True)
            if result.returncode:
                return {"status": "skipped", "reason": "matching optional package did not build"}
            accepted = True
            return {"status": "enabled", "revision": revision, "release": release}
        finally:
            if not accepted:
                for path, content in originals.items():
                    path.write_bytes(content)


bump_preparation = Preparation()


class Setup:
    """Prepare the target workspace for Bump. Create the Forum before you run the compiler or resolve
dependencies."""

    shutil = shutil
    artifacts = artifacts
    bump_dependencies = bump_dependencies
    bump_jobs = bump_workspace
    bump_workspace = bump_workspace
    SCHEMA = bump_dependencies.SCHEMA
    parse_dependency_pins = bump_dependencies.parse_dependency_pins
    configuration_transaction = bump_dependencies.configuration_transaction
    _CONFIG = ("lean-toolchain", "lakefile.toml", "lakefile.lean", "lake-manifest.json")

    def _json(self, path: 'Path', value: 'dict') -> 'None':
        path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts._atomic_write(path, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode())

    def _paths(self, root: 'Path') -> 'Paths':
        paths = Paths.from_unity_dir(root / ".unity")
        return replace(paths, forum=paths.unity / "forum" / "bump")

    def _git(self, root: 'Path', *args: 'str') -> 'str':
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
        if result.returncode:
            raise ValueError("Bump Git operation failed: " + (result.stderr.strip()[-1000:] or args[0]))
        return result.stdout.strip()

    def _safe_root(self, root: 'Path') -> 'Path':
        root = Path(root).absolute()
        if root.resolve() != root or any(p.is_symlink() for p in (root, *root.parents)):
            raise ValueError("Bump source must be its exact canonical Git root")
        if Path(self._git(root, "rev-parse", "--show-toplevel")).resolve() != root:
            raise ValueError("Bump starts at the project Git root")
        return root

    def _config_hashes(self, root: 'Path') -> 'dict':
        return {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                for name in self._CONFIG if (root / name).is_file() and not (root / name).is_symlink()}

    def _regular_runtime_inputs(self, source: 'Paths', target: 'Paths') -> 'dict':
        hashes = {}
        for before, after, required in ((source.unity_md, target.unity_md, True),
                                        (source.agents_yaml, target.agents_yaml, True),
                                        (source.env, target.env, False)):
            if not required and not before.exists() and not before.is_symlink():
                continue
            if before.is_symlink() or not before.is_file() or after.exists() or after.is_symlink():
                raise ValueError("invalid or already existing Bump runtime input: " + before.name)
            data = before.read_bytes()
            fd = os.open(after, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            hashes[before.name] = hashlib.sha256(data).hexdigest()
        return hashes

    def _actual_executable(self, name: 'str', version: 'str') -> 'Path':
        candidate = os.environ.get("UNITY_REAL_LAKE") if name == "lake" else None
        candidate = candidate or shutil.which(name)
        if not candidate:
            raise ValueError("requested Lean toolchain is unavailable; install it explicitly before continuing")
        path = Path(candidate)
        elan = shutil.which("elan")
        proxy = path.parent.name == "bin" and path.parent.parent.name == ".elan"
        if elan and path.exists():
            try:
                proxy = proxy or path.samefile(elan)
            except OSError:
                pass
        if proxy:
            # Avoid invoking an elan proxy: it may implicitly download/install into
            # the user's global toolchains. Resolve the existing requested compiler.
            elan_dir = Path(os.environ.get("ELAN_HOME", str(Path.home() / ".elan")))
            directory = version.replace("/", "--").replace(":", "---")
            path = elan_dir / "toolchains" / directory / "bin" / name
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError("requested Lean toolchain executable is missing or dangling: " + name)
        return path.resolve()

    def verify_toolchain(self, root: 'Path', version: 'str') -> 'dict':
        """Execute both actual binaries, without an implicit elan installation."""
        version = self.bump_dependencies.normalize_version(version)
        lean, lake = (self._actual_executable(name, version) for name in ("lean", "lake"))
        evidence = {"target_version": version}
        for name, executable in (("lean", lean), ("lake", lake)):
            result = self.bump_jobs.run(root, [str(executable), "--version"], cwd=root,
                                   task_id="verify-" + name, serialize_build=False)
            if result.returncode:
                raise ValueError("requested toolchain executable failed its version check: " + name)
            output = result.stdout.strip()
            if not output or name == "lake" and not re.search(r"\bLake version\b", output, re.I):
                raise ValueError("toolchain executable returned an invalid version identity: " + name)
            evidence[name] = {"executable": str(executable), "version_output": output[:1000]}
        release = version.split(":", 1)[1]
        if release.startswith("v") and not re.search(r"(?<![\w.])" + re.escape(release[1:]) + r"(?![\w.-])",
                                                     evidence["lean"]["version_output"]):
            raise ValueError("actual Lean executable does not match the requested release")
        lean_commit = re.search(r"commit\s+([0-9a-f]{7,40})", evidence["lean"]["version_output"])
        lake_commit = re.search(r"src\+([0-9a-f]{7,40})", evidence["lake"]["version_output"])
        if lean_commit and lake_commit and not (lean_commit[1].startswith(lake_commit[1]) or lake_commit[1].startswith(lean_commit[1])):
            raise ValueError("actual Lean and Lake executables belong to different toolchains")
        return evidence

    def current_source_files(self, root: 'Path', build_dir=".lake/build") -> 'list[str]':
        """Inventory current project Lean files, including nonignored additions."""
        root = Path(root).resolve()
        self.bump_dependencies._local_path(root, build_dir)
        files = self._git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0")
        runtime = {".git", ".unity", ".lake", ".worktrees", "__pycache__", "lake-packages"}
        return sorted({path for path in files if path.endswith(".lean") and path != "lakefile.lean"
                       and not any(part in runtime for part in Path(path).parts)
                       and not path.startswith(("vendor/", build_dir.rstrip("/") + "/"))
                       and (root / path).exists()})

    def discover_scope(self, root: 'Path', *, modules=(), project_scope="build", lake_args=()) -> 'dict':
        """Discover current source coverage using Lake, without an old-version build."""
        if project_scope not in {"build", "all"}:
            raise ValueError("Bump scope must be build or all")
        lake_args = self.bump_dependencies.checked_lake_args(lake_args)
        layout = self.bump_workspace.discover(root, ["--layout-only"], lake_args=lake_args)
        defaults = layout.get("default_modules")
        if not isinstance(defaults, dict) or layout.get("unknown_default_targets"):
            raise ValueError("scope review needed: Lake has unknown default target coverage")
        build_dir = layout.get("build_dir")
        self.bump_dependencies._local_path(root, build_dir)
        lean_files = self.current_source_files(root, build_dir)
        owned = self.bump_workspace.discover(root, sorted(lean_files), lake_args=lake_args)
        known = {module: path for path, module in owned["modules"].items()}
        default_map = {module: path for path, module in defaults.items()}
        missing = set(modules) - known.keys()
        if missing:
            raise ValueError("unknown supplemental modules: " + ", ".join(sorted(missing)))
        selected = dict(known) if project_scope == "all" else dict(default_map)
        selected.update({module: known[module] for module in modules})
        if not selected or any(known.get(module) != path for module, path in selected.items()):
            raise ValueError("scope review needed: default modules do not map to current source")
        pending = set(selected)
        while pending:
            imports = self.bump_workspace.read_imports(root, [known[module] for module in sorted(pending)], lake_args=lake_args)
            reachable = {module for row in imports.values() for module in row if module in known}
            pending = reachable - selected.keys()
            selected.update({module: known[module] for module in pending})
        unmatched = sorted(owned.get("unmatched", []))
        if project_scope == "all" and unmatched:
            raise ValueError("all-source scope contains files without Lake module ownership")
        return {"mode": project_scope, "selected_modules": dict(sorted(selected.items())),
                "default_modules": default_map, "supplemental_modules": sorted(set(modules)),
                "excluded_files": {path: "outside selected current build scope" for path in lean_files if path not in selected.values()},
                "unmatched_files": unmatched, "build_dir": build_dir, "lake_args": list(lake_args)}

    def prepare_environment(self, root: 'Path', version: 'str', pins: 'dict', *, modules=(), project_scope="build",
                            lake_args=(), resolve=True) -> 'dict':
        """Prepare or re-prepare one already-owned target; keep blockers inspectable."""
        root = Path(root).resolve()
        version = self.bump_dependencies.normalize_version(version)
        lake_args = self.bump_dependencies.checked_lake_args(lake_args)
        paths = self._paths(root)
        for directory in (paths.forum, paths.logs, paths.artifacts, paths.unity / "bump"):
            directory.mkdir(parents=True, exist_ok=True)
        previous = self.read_setup(paths) if (paths.unity / "bump" / "setup.json").is_file() else {}
        setup = {"schema": self.SCHEMA, "phase": "preparing", "target_version": version, "dependency_pins": dict(pins),
                 "project_scope": project_scope, "modules": list(modules), "lake_args": list(lake_args),
                 "configuration_revision": previous.get("configuration_revision", 0) + 1,
                 "pending_tasks": [], "created_at": datetime.now(timezone.utc).isoformat()}
        step = "toolchain"
        try:
            with self.configuration_transaction(root):
                toolchain = root / "lean-toolchain"
                if toolchain.is_symlink():
                    raise ValueError("lean-toolchain must be a regular project file")
                toolchain.write_text(version + "\n")
                setup["toolchain"] = self.verify_toolchain(root, version)
                # Authoritative jobs resolve their exact Lean/Lake binaries from
                # this receipt rather than an unrelated PATH proxy or installation.
                self._json(paths.unity / "bump" / "setup.json", setup)
                step = "dependencies"
                if resolve:
                    setup["dependencies"] = self.bump_dependencies.resolve_dependencies(root, version, pins, lake_args=lake_args)
                    if setup["dependencies"]["status"] != "resolved":
                        raise ValueError(setup["dependencies"]["reason"])
                # Bump's build lock is reentrant on this controller thread. Keep
                # scope checks inside the edit/update/check transaction as well.
                step = "scope"
                setup["scope"] = self.discover_scope(root, modules=modules, project_scope=project_scope, lake_args=lake_args)
                setup["phase"] = "ready"
        except self.bump_jobs.JobCancelled:
            raise
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            setup["phase"] = "blocked"
            setup["pending_tasks"].append({"task_id": "setup-" + step, "kind": "configuration" if step != "scope" else "scope",
                "status": "pending" if step != "toolchain" else "blocked", "step": step,
                "reason": str(exc)[:2000], "retryable": step != "toolchain"})
        setup["config_hashes"] = self._config_hashes(root)
        self._json(paths.unity / "bump" / "setup.json", setup)
        return setup

    def read_setup(self, paths: 'Paths') -> 'dict':
        data = json.loads((paths.unity / "bump" / "setup.json").read_text())
        if data.get("schema") != self.SCHEMA:
            raise ValueError("saved workspace is not a compiler-driven Bump migration")
        return data

    def prepare(self, source_paths: 'Paths', version: 'str', pins: 'dict', *, modules=(), project_scope="build", lake_args=()) -> 'Paths':
        source = self._safe_root(source_paths.project_root)
        version = self.bump_dependencies.normalize_version(version)
        if project_scope not in {"build", "all"}:
            raise ValueError("Bump scope must be build or all")
        self.bump_dependencies.parse_dependency_pins([name + "=" + pin for name, pin in pins.items()])
        active = source_paths.unity / "bump" / "active.json"
        if active.exists() or active.is_symlink():
            raise ValueError("an existing Bump workspace is retained; use --continue")
        # Do not silently discard unrelated edits by starting from HEAD. No old
        # source build/index or full-project byte-preservation ledger is required.
        if self._git(source, "status", "--porcelain", "--untracked-files=no"):
            raise ValueError("commit or stash tracked edits before creating the migration worktree")
        untracked = self._git(source, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
        if any(path and not path.startswith((".unity/", ".lake/", ".worktrees/")) for path in untracked):
            raise ValueError("commit or move untracked project inputs before creating the migration worktree")
        for runtime_input in (source_paths.unity_md, source_paths.agents_yaml):
            if runtime_input.is_symlink() or not runtime_input.is_file():
                raise ValueError("initialize the existing project's runtime configuration before Bump")
        head = self._git(source, "rev-parse", "HEAD")
        run_id = "bump-" + uuid.uuid4().hex[:12]
        target = source / ".unity" / "bump" / run_id / "target"
        if target.resolve() != target or any(p.is_symlink() for p in target.parents):
            raise ValueError("Bump target workspace has a redirected parent")
        target.parent.mkdir(parents=True, exist_ok=False)
        self._git(source, "worktree", "add", "-b", "unity/" + run_id, str(target), head)
        paths = self._paths(target)
        for directory in (paths.unity, paths.forum, paths.logs, paths.artifacts):
            directory.mkdir(parents=True, exist_ok=True)
        config = self._regular_runtime_inputs(source_paths, paths)
        identity = {"schema": self.SCHEMA, "run_id": run_id, "source_root": str(source), "project_root": str(source),
                    "target_path": str(target)}
        migration = {**identity, "target_root": str(target), "original_commit": head, "target_version": version,
                     "dependency_pins": dict(pins), "project_scope": project_scope, "modules": list(modules),
                     "lake_args": list(lake_args)}
        self._json(paths.unity / "bump-origin.json", identity)
        self._json(paths.unity / "bump" / "migration.json", migration)
        self._json(active, {**identity, "status": "ready", "runtime_hashes": config})
        self.prepare_environment(target, version, pins, modules=modules, project_scope=project_scope, lake_args=lake_args)
        return paths

    def resume(self, source_paths: 'Paths', version: 'str | None' = None, pins: 'dict | None' = None, *,
               modules=None, project_scope: 'str | None' = None, lake_args=None) -> 'Paths':
        source = self._safe_root(source_paths.project_root)
        pointer_path = source_paths.unity / "bump" / "active.json"
        if pointer_path.is_symlink():
            raise ValueError("Bump pointer cannot be a symlink")
        pointer = json.loads(pointer_path.read_text())
        run_id = pointer.get("run_id", "")
        if not isinstance(run_id, str) or not re.fullmatch(r"bump-[0-9a-f]{12}", run_id):
            raise ValueError("invalid Bump workspace identity")
        target = source / ".unity" / "bump" / run_id / "target"
        identity = {"schema": self.SCHEMA, "run_id": run_id, "source_root": str(source), "project_root": str(source),
                    "target_path": str(target)}
        if (any(pointer.get(key) != value for key, value in identity.items()) or pointer.get("status") != "ready"
                or target.resolve() != target or any(p.is_symlink() for p in (target, *target.parents))):
            raise ValueError("saved Bump workspace is not the exact owned compiler migration")
        paths = self._paths(target)
        origin_path = paths.unity / "bump-origin.json"
        if origin_path.is_symlink() or json.loads(origin_path.read_text()) != identity:
            raise ValueError("Bump origin disagrees with the source pointer")
        migration = json.loads((paths.unity / "bump" / "migration.json").read_text())
        if any(migration.get(key) != value for key, value in identity.items()) or migration.get("target_root") != str(target):
            raise ValueError("Bump migration disagrees with workspace ownership")
        if version and self.bump_dependencies.normalize_version(version) != migration["target_version"]:
            raise ValueError("--continue cannot change the saved Lean version")
        if pins is not None and pins and dict(pins) != migration["dependency_pins"]:
            raise ValueError("--continue cannot change explicit dependency pins")
        for key, value in (("modules", modules), ("project_scope", project_scope), ("lake_args", lake_args)):
            if value is not None and (list(value) if key != "project_scope" else value) != migration[key]:
                raise ValueError("--continue cannot change the saved " + key)
        if Path(self._git(target, "rev-parse", "--show-toplevel")).resolve() != target:
            raise ValueError("saved Bump target is not its own Git worktree")
        # Runtime source edits are not silently copied over an active run. Unlike
        # old preservation gates this protects only private launch configuration.
        for name, digest in pointer.get("runtime_hashes", {}).items():
            if name not in {"UNITY.md", "agents.yaml", ".env"}:
                raise ValueError("unexpected saved runtime configuration name")
            path = paths.unity / name
            if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError("saved Bump runtime configuration changed: " + name)
        self.read_setup(paths)
        return paths


bump_setup = Setup()


class Recursive:
    """Use the Bump controller to migrate dependencies and record their source revisions."""

    dependencies = bump_dependencies
    setup = bump_setup

    def _registry_path(self, paths: 'Paths') -> 'Path':
        return paths.unity / "bump" / "dependencies.json"

    def _load_registry(self, paths: 'Paths', provided: 'dict | None') -> 'dict':
        disk = json.loads(self._registry_path(paths).read_text()) if self._registry_path(paths).is_file() else {}
        registry = provided if provided is not None else {}
        if disk.get("schema", self.dependencies.SCHEMA) != self.dependencies.SCHEMA:
            raise self.dependencies.DependencyError("incompatible saved dependency coordination state")
        if not isinstance(disk.get("tasks", {}), dict):
            raise self.dependencies.DependencyError("invalid saved dependency coordination state")
        if registry.get("schema", self.dependencies.SCHEMA) != self.dependencies.SCHEMA:
            raise self.dependencies.DependencyError("incompatible dependency coordination state")
        registry.setdefault("schema", self.dependencies.SCHEMA)
        registry.setdefault("tasks", {})
        if not isinstance(registry["tasks"], dict):
            raise self.dependencies.DependencyError("invalid dependency coordination state")
        for task_id, saved in disk.get("tasks", {}).items():
            if task_id not in registry["tasks"]:
                registry["tasks"][task_id] = saved
            else:
                current = registry["tasks"][task_id]
                if any(saved.get(key) != current.get(key) for key in ("repository", "revision", "version")):
                    raise self.dependencies.DependencyError("conflicting saved dependency source identity")
                for key, value in saved.get("integrations", {}).items():
                    current.setdefault("integrations", {}).setdefault(key, value)
        return registry

    def _scaffold(self, parent_paths: 'Paths', child: 'Path', task: 'dict', parent_setup: 'dict') -> 'tuple[Paths, dict]':
        paths = self.setup._paths(child)
        for directory in (paths.unity, paths.forum, paths.logs, paths.artifacts, paths.unity / "bump"):
            directory.mkdir(parents=True, exist_ok=True)
        marker = paths.unity / "bump" / "migration.json"
        if marker.is_file():
            saved = json.loads(marker.read_text())
            if (saved.get("schema") != self.dependencies.SCHEMA or saved.get("dependency_task_id") != task["task_id"]
                    or saved.get("target_root") != str(child)):
                raise self.dependencies.DependencyError("child workspace belongs to another workflow")
            if (paths.unity / "bump/setup.json").is_file():
                previous = self.setup.read_setup(paths)
                if previous.get("phase") == "ready":
                    return paths, previous
            # An interrupted setup or newly installed compiler is rechecked on an
            # explicit continuation, without resetting task/attempt state.
            return paths, self.setup.prepare_environment(child, task["version"], {}, project_scope="build",
                                                    lake_args=parent_setup.get("lake_args", ()))
        self.setup._regular_runtime_inputs(parent_paths, paths)
        migration = {"schema": self.dependencies.SCHEMA, "dependency_task_id": task["task_id"],
                     "run_id": task["task_id"], "source_root": str(child), "target_root": str(child),
                     "target_path": str(child), "original_commit": task["revision"], "target_version": task["version"],
                     "dependency_pins": {}, "project_scope": "build", "modules": [],
                     "lake_args": list(parent_setup.get("lake_args", []))}
        self.dependencies._write_json(marker, migration)
        child_setup = self.setup.prepare_environment(child, task["version"], {}, project_scope="build",
                                                lake_args=parent_setup.get("lake_args", ()))
        return paths, child_setup

    async def run_children(self, parent_paths: 'Paths', environment: 'dict', *, migrate_child, registry: 'dict | None' = None,
                           ancestors: 'tuple' = (), run_job=None) -> 'bool':
        """Build/review child projects before parent work, then integrate vendored source.

    ``await migrate_child(child_paths, child_setup, ancestors=next_ancestors)``
    returns ``build_passed``, ``review_approved`` and ``verified_commit``. Both
    boolean claims must be true, and the commit must still be the child's clean
    HEAD. Callback evidence is retained, and failures preserve the child for
    ordinary continuation rather than resetting it. Return whether any parent
    requirement changed; the caller then reruns resolution/scope discovery.
    """
        # Failed updates can retain candidates from the previous manifest. Only a
        # successful resolution identifies the dependency graph to migrate; keep
        # existing child registry evidence untouched while the parent repairs it.
        resolution = environment.get("dependencies", {})
        if (not isinstance(resolution, dict) or resolution.get("status") != "resolved"
                or type(resolution.get("returncode")) is not int or resolution["returncode"] != 0):
            return False
        root = parent_paths.project_root.resolve()
        run_job = run_job or asyncio.to_thread
        registry = self._load_registry(parent_paths, registry)
        changed = False
        candidates = resolution.get("dependency_candidates", [])
        for candidate in candidates:
            repository = self.dependencies._repository(candidate["repository"]).rstrip("/")
            version = self.dependencies.normalize_version(candidate["version"])
            identity = (repository, version)
            if identity in ancestors:
                raise self.dependencies.DependencyError("recursive dependency migration cycle")
            task = self.dependencies.dependency_task(registry, candidate["name"], repository, candidate["revision"], version)
            task.setdefault("integrations", {})
            name = candidate["name"]
            integration_key = json.dumps([str(root), name], separators=(",", ":"))
            if integration_key in task["integrations"]:
                recorded = task["integrations"][integration_key]
                await run_job(self.dependencies.validate_vendor_publication, root, recorded)
                requirements = self.dependencies.direct_requirements(root)
                if not any(row.get("name") == name and row.get("path") == recorded["path"] for row in requirements):
                    raise self.dependencies.DependencyError("recorded dependency integration needs reconciliation")
                continue
            self.dependencies._write_json(self._registry_path(parent_paths), registry)
            try:
                child = await run_job(self.dependencies.materialize_dependency, root, task)
                task["workspace"] = str(child)
                if task.get("status") != "verified":
                    child_paths, child_setup = await run_job(self._scaffold, parent_paths, child, task, environment)
                    if any(item.get("step") == "toolchain" and item.get("retryable") is False
                           for item in child_setup.get("pending_tasks", [])):
                        task["status"] = "blocked"
                        raise self.dependencies.DependencyError("dependency toolchain unavailable; explicit installation required")
                    task["status"] = "running"
                    self.dependencies._write_json(self._registry_path(parent_paths), registry)
                    result = await migrate_child(child_paths, child_setup, ancestors=(*ancestors, identity))
                    if (not isinstance(result, dict) or result.get("build_passed") is not True
                            or result.get("review_approved") is not True or not result.get("verified_commit")):
                        task["status"] = "blocked"
                        raise self.dependencies.DependencyError("dependency migration lacks a successful build and primary review")
                    task["verification"] = result
                    task["status"] = "verified"
                    self.dependencies._write_json(self._registry_path(parent_paths), registry)
                result = await run_job(self.dependencies.vendor_dependency, root, child, name, provenance={
                    **task["verification"], "repository": repository, "original_revision": task["revision"],
                    "target_version": version, "dependency_task_id": task["task_id"]})
                task["integrations"][integration_key] = result
                self.dependencies._write_json(self._registry_path(parent_paths), registry)
                changed = True
            except asyncio.CancelledError:
                task["status"] = "interrupted"
                self.dependencies._write_json(self._registry_path(parent_paths), registry)
                raise
            except Exception:
                if task.get("status") != "verified":
                    task["status"] = "blocked"
                self.dependencies._write_json(self._registry_path(parent_paths), registry)
                raise
        return changed


bump_recursive = Recursive()


class Tasks:
    """Store Bump assignments and progress. Use source text to schedule work only."""

    _COMMAND = _workflow_core._COMMAND
    _IDENT = _workflow_core._IDENT
    mask_source = staticmethod(_workflow_core.mask_source)
    now = staticmethod(_workflow_core.now)
    relative_path = staticmethod(_workflow_core.relative_path)
    _DECL = set(_workflow_core.DECLARATIONS)
    SCHEMA = "compiler-migration-v2"
    STATE_FILE = "bump-workflow.json"

    def digest(self, value) -> 'str':
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def _read(self, forum_dir: 'Path') -> 'dict':
        state = json.loads((Path(forum_dir) / self.STATE_FILE).read_text())
        if state.get("schema") != self.SCHEMA:
            raise ValueError("not compiler-driven Bump state; legacy checkpoints require explicit migration")
        return state

    def load(self, forum_dir: 'Path') -> 'dict':
        """Atomic readers see either the previous or next complete JSON revision."""
        return self._read(forum_dir)

    def _write(self, forum_dir: 'Path', state: 'dict') -> 'None':
        fd, name = tempfile.mkstemp(prefix=".bump-workflow-", dir=forum_dir)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(state, handle, sort_keys=True, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, Path(forum_dir) / self.STATE_FILE)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    @contextmanager
    def transaction(self, forum_dir: 'Path', *, expected_revision: 'int | None' = None):
        """Exclusive atomic mutation; exceptions never publish partial changes."""
        forum_dir = Path(forum_dir)
        forum_dir.mkdir(parents=True, exist_ok=True)
        with (forum_dir / "bump-workflow.lock").open("a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                state = self._read(forum_dir)
                if expected_revision is not None and state["revision"] != expected_revision:
                    raise ValueError("stale state revision")
                revision = state["revision"]
                yield state
                state["revision"] = revision + 1
                state["updated_at"] = self.now()
                self._write(forum_dir, state)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def initialize(self, forum_dir: 'Path', root: 'Path', *, run_id: 'str', base_sha: 'str',
                   version: 'str', config: 'dict | None' = None) -> 'dict':
        forum_dir = Path(forum_dir)
        forum_dir.mkdir(parents=True, exist_ok=True)
        with (forum_dir / "bump-workflow.lock").open("a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            if (forum_dir / self.STATE_FILE).exists():
                raise ValueError("Bump workflow already initialized")
            settings = {"revision": 0, "lake_args": [], "scope": {}}
            settings.update(deepcopy(config or {}))
            state = {"schema": self.SCHEMA, "root": str(Path(root).resolve()), "run_id": run_id,
                     "base_sha": base_sha, "main_sha": base_sha, "target_version": version,
                     "revision": 0, "phase": "preparing", "created_at": self.now(),
                     "config": settings, "chunks": {}, "files": {}, "tasks": {},
                     "candidates": {}, "leases": {}, "strategies": {}, "events": [],
                     "config_requests": {}, "workflow_changes": [], "review": {},
                     "required_project_checks": [], "project_check_revision": 0,
                     "diagnostics": [], "limitations": [], "chunk_attempts": {}}
            self._write(forum_dir, state)
            return deepcopy(state)

    def _commands(self, lines):
        """Keep a local option inside the tactic block that contains it."""
        commands, tactic_indents = [], []
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            indent = len(line) - len(line.lstrip())
            while tactic_indents and indent <= tactic_indents[-1]:
                tactic_indents.pop()
            match = self._COMMAND.match(line)
            # A locally scoped option inside a `by` block is a tactic, not a
            # source-command boundary. Keep #exit and all other boundaries
            # conservative; this lexical scanner is not a Lean parser.
            nested_option = (match and match["kind"] == "set_option" and tactic_indents
                             and re.search(r"\bin\s*$", match["rest"]))
            if match and not nested_option:
                commands.append((number, match))
            if re.search(r"\bby\s*$", line):
                tactic_indents.append(indent)
        return commands

    def scan_sources(self, root: 'Path', files) -> 'dict':
        """List the source ranges for Bump tasks."""
        return _workflow_core.scan_sources(
            self, root, files, initial="unobserved", after_exit="skipped",
            limitation="Lexical source-command ranges are scheduling hints, not elaboration or semantic evidence.",
        )

    def _event(self, state: 'dict', kind: 'str', author: 'str', **details) -> 'dict':
        entry = {"event_id": "event-" + str(len(state["events"]) + 1), "at": self.now(),
                 "kind": kind, "author": author, **details}
        state["events"].append(entry)
        return entry

    def _task(self, task_id: 'str', kind: 'str', chunks: 'list[str]', files: 'list[str]') -> 'dict':
        return {"task_id": task_id, "kind": kind, "chunk_ids": chunks, "files": files,
                "dependencies": [], "status": "pending", "revision": 0, "attempts": 0, "owner": None}

    def _declaration_resolution(self, task: 'dict', inventory: 'dict', rows: 'list', build: 'dict') -> 'dict | None':
        """Current compiler progress for an entire task, not candidate acceptance.

    The controller supplies only finished, identity-bound project builds. Source
    hashes bind the freshly scanned ranges to that build; absence of an error by
    itself says nothing about whether Lean reached a declaration.
    """
        if (not build or build.get("source_stable") is not True
                or build.get("diagnostics") != rows or build.get("unmapped")
                or not task.get("diagnostics") or task.get("kind") != "repair"):
            return None
        chunks = inventory["chunks"]
        members, files = set(task.get("chunk_ids", [])), set(task.get("files", []))
        if not members or not files or not members <= chunks.keys():
            return None
        assigned = [chunks[cid] for cid in members]
        if any(c.get("after_exit") or c.get("scope_excluded") or c.get("scope_unclassified")
               or c.get("status") in {"excluded", "skipped"} or c.get("path") not in files
               or type(c.get("start_line")) is not int or type(c.get("end_line")) is not int
               or not 0 < c["start_line"] <= c["end_line"] for c in assigned):
            return None
        groups = {c["group_id"] for c in assigned if c.get("group_id")}
        if any(cid not in members for cid, c in chunks.items() if c.get("group_id") in groups):
            return None
        # Only compiler-origin repairs qualify, never an explicit noncompiler task.
        if any(d.get("severity", "error") != "error" or d.get("path") not in files
               or d.get("kind") not in {None, "declaration"} for d in task["diagnostics"]):
            return None
        source_files = (build.get("source_identity") or {}).get("files", {})
        if any(not inventory["files"].get(path, {}).get("sha256")
               or inventory["files"][path]["sha256"] != source_files.get(path) for path in files):
            return None
        errors = [d for d in rows if d.get("severity", "error") == "error"]
        if any(not d.get("path") for d in errors):
            return None
        checked, evidence = set(build.get("checked_files", [])), {}
        for path in sorted(files):
            located = [d for d in errors if d.get("path") == path]
            if any(d.get("kind") == "import" or type(d.get("line")) is not int
                   or d["line"] <= 0 for d in located):
                return None
            if path in checked and not located:
                evidence[path] = {"basis": "checked_file"}
                continue
            end = max((c["end_line"] for c in assigned if c["path"] == path), default=0)
            first_error = min((d["line"] for d in located), default=0)
            if not end or first_error <= end:
                return None
            evidence[path] = {"basis": "compiler_reached_later_error",
                              "end_line": end, "first_error_line": first_error}
        return evidence

    def _import_command_resolution(self, task: 'dict', inventory: 'dict', rows: 'list', build: 'dict', scope: 'dict') -> 'dict | None':
        """Retire only a compiler-generated import task after positive body reach."""
        files = task.get("files", [])
        if (not build or build.get("source_stable") is not True or build.get("diagnostics") != rows
                or build.get("unmapped") != [] or task.get("kind") != "command"
                or task.get("status") not in {"pending", "ready", "needs_repair"}
                or task.get("chunk_ids") or len(files) != 1 or not task.get("diagnostics")
                or any(task.get(key) for key in ("reason", "proposed_changes", "requested_config", "grouped_review_feedback"))):
            return None
        path = files[0]
        if (task.get("task_id") != "command-" + self.digest([path, "import"])[:16]
                or path not in scope.get("selected_modules", {}).values()
                or path in scope.get("excluded_files", {})
                or any(d.get("path") != path or d.get("kind") != "import"
                       or d.get("line") is not None or d.get("severity", "error") != "error"
                       for d in task["diagnostics"])):
            return None
        source_hash = inventory.get("files", {}).get(path, {}).get("sha256")
        if not source_hash or source_hash != (build.get("source_identity") or {}).get("files", {}).get(path):
            return None
        errors = [d for d in rows if d.get("severity", "error") == "error"]
        if any(not d.get("path") or (d.get("path") == path and d.get("kind") == "import") for d in errors):
            return None
        for error in errors:
            line = error.get("line")
            if error.get("path") != path or error.get("kind") != "declaration" or type(line) is not int or line <= 0:
                continue
            matching = [c for c in inventory.get("chunks", {}).values()
                        if c.get("path") == path and not c.get("after_exit") and not c.get("scope_excluded")
                        and not c.get("scope_unclassified") and c.get("status") not in {"excluded", "skipped"}
                        and c.get("kind") in self._DECL and isinstance(c.get("name"), str) and bool(c["name"])
                        and not any(part.startswith("<unparsed-") for part in c["name"].split("."))
                        and type(c.get("start_line")) is int and type(c.get("end_line")) is int
                        and 0 < c["start_line"] <= line <= c["end_line"]]
            if len(matching) == 1:
                chunk = matching[0]
                return {"path": path, "chunk_id": chunk["chunk_id"], "declaration": chunk.get("name"),
                        "start_line": chunk["start_line"], "end_line": chunk["end_line"],
                        "error_line": line, "error_id": error.get("id")}
        return None

    def refresh(self, forum_dir: 'Path', inventory: 'dict', diagnostics, *, main_sha: 'str',
                config_revision: 'int', checked_files=(), complete: 'bool' = False,
                reconcile_environment: 'bool' = False, declaration_build: 'dict | None' = None) -> 'dict':
        """Refresh compiler tasks; a supplied declaration build guards completion.

    None retains the low-level checked-file API. Controllers pass an empty dict
    when evidence is untrusted, so those files cannot bypass declaration guards.
    """
        rows = deepcopy(diagnostics.get("diagnostics", []) if isinstance(diagnostics, dict) else diagnostics)
        environment_clear = reconcile_environment and not any(
            d.get("severity", "error") == "error" and not d.get("path") for d in rows)
        with self.transaction(forum_dir) as state:
            if state["config"]["revision"] != config_revision:
                raise ValueError("diagnostics use a stale configuration")
            old_chunks = state["chunks"]
            chunks = deepcopy(inventory["chunks"])
            checked = set(checked_files) if declaration_build is None or declaration_build else set()
            failures = {d.get("path") for d in rows if d.get("severity", "error") == "error"}
            for cid, row in chunks.items():
                old = old_chunks.get(cid, {})
                if row["after_exit"] or row.get("scope_excluded") or row.get("status") == "excluded":
                    continue
                if state["main_sha"] == main_sha and old.get("source_sha256") == row["source_sha256"]:
                    row["status"] = old.get("status", "unobserved")
                if row["path"] in checked and row["path"] not in failures:
                    row["status"] = "clean"
                elif complete and not failures and row["path"] in checked:
                    row["status"] = "clean"
                elif row["path"] in failures:
                    row["status"] = "unobserved"
            state.update(chunks=chunks, files=deepcopy(inventory["files"]), main_sha=main_sha,
                         diagnostics=rows, limitations=inventory.get("limitations", []))
            touched, reset_diagnostics = set(), set()
            for diagnostic in rows:
                if diagnostic.get("severity", "error") != "error":
                    continue
                path, line = diagnostic.get("path"), diagnostic.get("line")
                matching = [cid for cid, row in chunks.items() if row["path"] == path and not row["after_exit"]
                            and not row.get("scope_excluded") and row.get("status") != "excluded"
                            and line and row["start_line"] <= line <= row["end_line"]]
                if matching:
                    groups = {chunks[c]["group_id"] for c in matching if chunks[c]["group_id"]}
                    matching = sorted(set(matching) | {c for c, r in chunks.items() if r["group_id"] in groups and not r["after_exit"]
                                                        and not r.get("scope_excluded") and r.get("status") != "excluded"})
                    for cid in matching: chunks[cid]["status"] = "needs_repair"
                    existing = [t for t in state["tasks"].values() if set(t["chunk_ids"]) & set(matching)
                                and t["status"] != "grouped"]
                    task = existing[0] if existing else self._task("repair-" + self.digest(matching)[:16], "repair", matching, [path])
                else:
                    task_id = "command-" + self.digest([path, diagnostic.get("kind", "command")])[:16]
                    excluded = path in state["config"].get("scope", {}).get("excluded_files", {})
                    task = state["tasks"].get(task_id) or self._task(task_id, "scope_review" if excluded else ("command" if path else "configuration"), [], [path] if path else [])
                state["tasks"][task["task_id"]] = task
                touched.add(task["task_id"])
                if task["status"] in {"complete", "yielded", "failed", "blocked"}: task["status"] = "pending"
                task.setdefault("diagnostics", [])
                if task["task_id"] not in reset_diagnostics:
                    task["diagnostics"] = []; reset_diagnostics.add(task["task_id"])
                task["diagnostics"].append(diagnostic)
            for tid, task in state["tasks"].items():
                if tid not in touched and task["status"] not in {"running", "submitted", "merging", "grouped"}:
                    review_repair = any(task.get(key) for key in (
                        "audit_feedback", "critic_feedback", "review_snapshot_id", "grouped_review_feedback"))
                    resolution = None
                    if (declaration_build is not None and not review_repair and task["status"] != "complete"
                            and task.get("owner") is None
                            and not any(lease.get("task_id") == tid or path in task["files"]
                                        for path, lease in state["leases"].items())
                            and not any(candidate.get("task_id") == tid
                                        and candidate.get("status") in {"submitted", "merging"}
                                        for candidate in state["candidates"].values())):
                        resolution = self._declaration_resolution(task, inventory, rows, declaration_build)
                    if resolution is not None:
                        resolved = [d.get("id") or "diagnostic-" + self.digest(d)[:20] for d in task["diagnostics"]]
                        task.update(status="complete", diagnostics=[])
                        for cid in task["chunk_ids"]:
                            chunks[cid]["status"] = "clean"
                        self._event(state, "declaration_resolved", "controller", task_id=tid,
                               main_sha=main_sha, config_revision=config_revision,
                               resolved_diagnostic_ids=resolved, evidence=resolution,
                               source_sha256=declaration_build.get("source_sha256"),
                               log_ref=deepcopy(declaration_build.get("log_ref")))
                    elif (declaration_build and not review_repair and task.get("owner") is None
                            and not any(lease.get("task_id") == tid or path in task["files"]
                                        for path, lease in state["leases"].items())
                            and not any(candidate.get("task_id") == tid
                                        and candidate.get("status") in {"submitted", "merging"}
                                        for candidate in state["candidates"].values())
                            and (import_reach := self._import_command_resolution(
                                task, inventory, rows, declaration_build, state["config"].get("scope", {}))) is not None):
                        task["status"] = "complete"
                        self._event(state, "import_command_resolved", "controller", task_id=tid,
                               main_sha=main_sha, config_revision=config_revision,
                               diagnostics=deepcopy(task["diagnostics"]), evidence=import_reach,
                               source_sha256=declaration_build.get("source_sha256"),
                               log_ref=deepcopy(declaration_build.get("log_ref")))
                    elif (not review_repair and task["files"] and set(task["files"]) <= checked
                            # With authoritative declaration evidence, use the same
                            # ownership/range guards even for fully checked files.
                            and (declaration_build is None or task["kind"] != "repair")
                            and not set(task["files"]) & failures):
                        task["status"] = "complete"
                    elif (environment_clear and not review_repair and task["status"] != "complete"
                            and task["kind"] == "configuration" and tid not in state.get("config_requests", {})
                            and task.get("diagnostics") and all(
                                d.get("severity", "error") == "error" and not d.get("path")
                                and d.get("kind") == "environment"
                                and tid == "command-" + self.digest([d.get("path"), d["kind"]])[:16]
                                for d in task["diagnostics"])
                            and task.get("owner") is None
                            and not any(lease.get("task_id") == tid or path in task["files"]
                                        for path, lease in state["leases"].items())
                            and not any(candidate.get("task_id") == tid
                                        and candidate.get("status") in {"submitted", "merging"}
                                        for candidate in state["candidates"].values())):
                        # Only an authoritative project build can retire an obsolete
                        # environment diagnostic; compiled-file lists cannot cover
                        # lean-toolchain or lake-manifest.json. Keep its retry history.
                        task["status"] = "complete"
                        self._event(state, "configuration_resolved", "controller", task_id=tid,
                               reason="Authoritative project build has no pathless error diagnostics",
                               main_sha=main_sha, config_revision=config_revision)
            # Reconcile every status before rebuilding edges: task IDs/insertion
            # order must not leave stale prerequisites after indirect repairs.
            modules = {p.removesuffix(".lean").replace("/", "."): p for p in state["files"]}
            for tid, task in state["tasks"].items():
                if task["kind"] not in {"repair", "command"}: continue
                # Include clean project files as bridges: they can import a failed
                # ancestor even when no task is attached to the bridge itself.
                visited, pending = set(task["files"]), list(task["files"])
                while pending:
                    path = pending.pop()
                    for name in state["files"].get(path, {}).get("imports", []):
                        imported = modules.get(name)
                        if imported and imported not in visited:
                            visited.add(imported)
                            pending.append(imported)
                imported = visited - set(task["files"])
                task["dependencies"] = sorted(other_id for other_id, other in state["tasks"].items()
                    if other_id != tid and other["status"] not in {"complete", "grouped"} and imported & set(other["files"]))
                # Lean source commands elaborate in order. Without compiled name
                # information, earlier failed commands in the same file are a safe
                # scheduling prerequisite, not a claimed semantic dependency DAG.
                starts = {path: min((chunks[cid]["start_line"] for cid in task["chunk_ids"]
                          if cid in chunks and chunks[cid]["path"] == path), default=0) for path in task["files"]}
                for other_id, other in state["tasks"].items():
                    if (other_id == tid or other["status"] in {"complete", "grouped"}
                            or self.orphaned_repair(other, chunks)):
                        continue
                    for path in set(task["files"]) & set(other["files"]):
                        earlier = min((chunks[cid]["start_line"] for cid in other["chunk_ids"]
                                       if cid in chunks and chunks[cid]["path"] == path), default=0)
                        if earlier < starts[path]:
                            task["dependencies"] = sorted(set(task["dependencies"]) | {other_id})
                task["dependency_basis"] = "current transitive project imports and conservative source-command order"
            state["review"] = {}
        return self.load(forum_dir)

    def orphaned_repair(self, task: 'dict', chunks: 'dict') -> 'bool':
        """A deleted compiler assignment cannot be repaired by editing its old range."""
        members = task.get("chunk_ids", [])
        return task.get("kind") in {"repair", "command"} and bool(members) and all(cid not in chunks for cid in members)

    def claim(self, forum_dir: 'Path', author: 'str', task_id: 'str', max_attempts: 'int' = 5) -> 'dict':
        with self.transaction(forum_dir) as state:
            task = state["tasks"][task_id]
            if task["status"] not in {"pending", "yielded", "blocked"}:
                raise ValueError("task is not available")
            if any(state["tasks"][key]["status"] != "complete" for key in task["dependencies"]):
                raise ValueError("task has unfinished dependencies")
            if task["attempts"] >= max_attempts or any(state["chunk_attempts"].get(cid, 0) >= max_attempts for cid in task["chunk_ids"]):
                raise ValueError("task attempt budget exhausted")
            for path in task["files"]:
                self.relative_path(path)
                if path in state["leases"]: raise ValueError("file has an active writer: " + path)
            if task.get("owner") is not None:
                raise ValueError("previous writer closure must be recorded before reassignment")
            previous_yield = task.pop("yield_requested", None)
            task.pop("yield_handoff_from", None)
            if previous_yield:
                self._event(state, "yield_cleared", author, task_id=task_id, previous_yield=previous_yield)
            task.update(owner=author, status="running", attempts=task["attempts"] + 1, revision=task["revision"] + 1)
            for cid in task["chunk_ids"]: state["chunk_attempts"][cid] = state["chunk_attempts"].get(cid, 0) + 1
            for path in task["files"]:
                state["leases"][path] = {"task_id": task_id, "author": author, "task_revision": task["revision"]}
            task["base_main_sha"] = state["main_sha"]
            task["config_revision"] = state["config"]["revision"]
            self._event(state, "claim", author, task_id=task_id)
            result = deepcopy(task)
        return result

    def configure_assignment(self, forum_dir: 'Path', author: 'str', task_id: 'str', worktree: 'Path',
                             base_main_sha: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            task = self._owned(state, author, task_id)
            if base_main_sha != state["main_sha"]: raise ValueError("assignment base is stale")
            previous = task.get("worktree")
            if previous and previous != str(Path(worktree).resolve()):
                task.setdefault("previous_worktrees", [])
                if previous not in task["previous_worktrees"]:
                    task["previous_worktrees"].append(previous)
            task.update(worktree=str(Path(worktree).resolve()), base_main_sha=base_main_sha)
            result = deepcopy(task)
        return result

    def _owned(self, state: 'dict', author: 'str', task_id: 'str') -> 'dict':
        task = state["tasks"][task_id]
        if task.get("owner") != author or task["status"] not in {"running", "submitted", "merging"}:
            raise ValueError("task is not owned by this active writer")
        return task

    def release(self, forum_dir: 'Path', author: 'str', task_id: 'str', reason: 'str', closed: 'bool' = True) -> 'dict':
        with self.transaction(forum_dir) as state:
            task = state["tasks"][task_id]
            if task.get("owner") != author: raise ValueError("task owner mismatch")
            if not closed: raise ValueError("writer closure must be confirmed before releasing files")
            if task["status"] in {"submitted", "merging"}: raise ValueError("candidate still awaits integration")
            if task.get("check_only_requested"):
                tree = Path(task.get("worktree", ""))
                def git_value(root, *args):
                    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
                    return result.stdout.strip() if result.returncode == 0 else None
                main = Path(state["root"])
                valid = (tree.is_dir() and task.get("config_revision") == state["config"]["revision"]
                         and task.get("base_main_sha") == state["main_sha"]
                         and git_value(tree, "rev-parse", "--show-toplevel") == str(tree.resolve())
                         and git_value(tree, "rev-parse", "HEAD") == task.get("base_main_sha")
                         and git_value(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")
                             == git_value(main, "rev-parse", "--path-format=absolute", "--git-common-dir")
                         and git_value(tree, "status", "--porcelain", "--untracked-files=all") == ""
                         and all(state["leases"].get(path, {}).get("task_id") == task_id for path in task.get("files", [])))
                if not valid:
                    task.pop("check_only_requested", None)
                    task.pop("project_checks", None)
                    self._event(state, "project_check_deferral_invalidated", author, task_id=task_id)
            for path, lease in list(state["leases"].items()):
                if lease["task_id"] == task_id: del state["leases"][path]
            task["owner"] = None
            if task["status"] not in {"complete", "failed", "grouped"}:
                task["status"] = "awaiting_checks" if task.get("check_only_requested") else "pending"
            previous_yield = task.pop("yield_requested", None)
            if previous_yield and task["status"] == "pending":
                task["yield_handoff_from"] = author
            self._event(state, "release", author, task_id=task_id, reason=reason, previous_yield=previous_yield)
            result = deepcopy(task)
        return result

    def request_scope(self, forum_dir: 'Path', author: 'str', task_id: 'str', chunk_ids: 'list[str]',
                      files: 'list[str]', reason: 'str', expected_revision: 'int', *, include_file_chunks: 'bool' = False) -> 'dict':
        if not reason.strip(): raise ValueError("scope changes require a reason")
        if type(include_file_chunks) is not bool: raise ValueError("include_file_chunks must be boolean")
        explicit_files = {self.relative_path(path) for path in files}
        if include_file_chunks and not explicit_files: raise ValueError("whole-file grouping requires explicit files")
        with self.transaction(forum_dir) as state:
            task = self._owned(state, author, task_id)
            if task["status"] != "running" or task["revision"] != expected_revision:
                raise ValueError("stale or submitted assignment")
            requested = set(chunk_ids)
            if not requested <= state["chunks"].keys(): raise ValueError("unknown chunk")
            owned_missing = set(task["chunk_ids"]) - state["chunks"].keys()
            new_orphan = None
            if owned_missing:
                # Keep missing obligations separately; never pretend an unavailable
                # declaration was selected, checked, or resolved by this writer.
                orphan_id = "orphan-" + self.digest([task_id, sorted(owned_missing), task["revision"]])[:16]
                if orphan_id in state["tasks"]: raise ValueError("orphan obligation already exists")
                new_orphan = {**self._task(orphan_id, "repair", sorted(owned_missing), list(task["files"])),
                              "attempts": task["attempts"], "diagnostics": deepcopy(task.get("diagnostics", [])),
                              "dependencies": [dep for dep in task.get("dependencies", []) if dep != task_id],
                              "orphaned_from": task_id, "reason": "Unavailable chunks retained during scope regrouping"}
                for key in ("audit_feedback", "critic_feedback", "review_snapshot_id", "grouped_review_feedback"):
                    if task.get(key): new_orphan[key] = deepcopy(task[key])
                state["tasks"][orphan_id] = new_orphan
                self._event(state, "scope_orphaned", author, task_id=task_id, orphan_task_id=orphan_id,
                       missing_chunk_ids=sorted(owned_missing))
            members = (set(task["chunk_ids"]) - owned_missing) | requested
            if include_file_chunks:
                members.update(cid for cid, row in state["chunks"].items()
                               if row["path"] in explicit_files and not row.get("scope_excluded")
                               and not row.get("after_exit") and row.get("status") != "excluded")
            paths = sorted(set(task["files"]) | explicit_files | {state["chunks"][c]["path"] for c in members})
            if task["kind"] not in {"configuration", "dependency", "scope_review"} and any(
                Path(p).name in {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}
                or "vendor" in Path(p).parts for p in paths):
                raise ValueError("configuration and vendored dependency edits need a controller configuration assignment")
            if any(state["chunks"][cid].get("scope_excluded") or state["chunks"][cid].get("after_exit")
                   or state["chunks"][cid].get("status") == "excluded" for cid in members):
                raise ValueError("changing compiled scope requires controller review")
            for path in paths:
                if path in state["leases"] and state["leases"][path]["task_id"] != task_id:
                    raise ValueError("scope conflicts with another active writer")
            absorbed = [other for key, other in state["tasks"].items() if key != task_id
                        and set(other["chunk_ids"]) & members and other["status"] != "grouped"]
            fully_absorbed, split = set(), set()
            for other in absorbed:
                if other.get("owner"): raise ValueError("scope includes another owned assignment")
                feedback = {key: deepcopy(other[key]) for key in (
                    "audit_feedback", "critic_feedback", "review_snapshot_id", "grouped_review_feedback") if other.get(key)}
                if feedback:
                    task.setdefault("grouped_review_feedback", []).append({"task_id": other["task_id"], **feedback})
                old_members = set(other["chunk_ids"])
                missing = old_members - state["chunks"].keys()
                members.update(old_members - missing)
                for path in other["files"]:
                    if path in state["leases"] and state["leases"][path]["task_id"] != task_id:
                        raise ValueError("scope conflicts with another active writer")
                    if path not in paths: paths.append(path)
                if missing:
                    # The original task retains the unavailable IDs, diagnostics,
                    # attempts and history as a separately recheckable obligation.
                    other["chunk_ids"] = sorted(missing)
                    other["revision"] += 1
                    split.add(other["task_id"])
                    self._event(state, "scope_split_stale", author, task_id=task_id, orphan_task_id=other["task_id"],
                           missing_chunk_ids=sorted(missing), moved_chunk_ids=sorted(old_members - missing))
                else:
                    other.update(status="grouped", grouped_into=task_id)
                    fully_absorbed.add(other["task_id"])
            if any(state["chunks"][cid].get("scope_excluded") or state["chunks"][cid].get("after_exit")
                   or state["chunks"][cid].get("status") == "excluded" for cid in members):
                raise ValueError("changing compiled scope requires controller review")
            for other_id, other in state["tasks"].items():
                if other_id == task_id: continue
                previous = set(other["dependencies"])
                other["dependencies"] = sorted((previous - fully_absorbed) |
                    ({task_id} if previous & (fully_absorbed | split) else set()))
            task["dependencies"] = sorted((set(task["dependencies"]) - fully_absorbed - split) | {
                dep for other in absorbed for dep in other["dependencies"]
                if dep != task_id and dep not in fully_absorbed and dep not in split})
            task.update(chunk_ids=sorted(members), files=sorted(paths), revision=task["revision"] + 1,
                        reason=reason, attempts=max([task["attempts"], *[other["attempts"] for other in absorbed]]))
            for path in paths: state["leases"][path] = {"task_id": task_id, "author": author, "task_revision": task["revision"]}
            self._event(state, "scope_change", author, task_id=task_id, reason=reason, chunk_ids=sorted(members), files=paths)
            result = deepcopy(task)
        return result

    def _submit_candidate(self, state: 'dict', author: 'str', task_id: 'str', *, commit_sha: 'str',
                         base_main_sha: 'str', task_revision: 'int', config_revision: 'int',
                         files: 'list[str]', notes: 'str' = "", diff_sha256: 'str' = "", artifact: 'dict | None' = None) -> 'dict':
        task = self._owned(state, author, task_id)
        if task["status"] != "running" or task["revision"] != task_revision:
            raise ValueError("stale or already submitted assignment")
        if config_revision != state["config"]["revision"] or config_revision != task["config_revision"]:
            raise ValueError("stale candidate configuration")
        if base_main_sha != task["base_main_sha"]: raise ValueError("candidate base mismatch")
        checked = sorted({self.relative_path(path) for path in files})
        if not checked: raise ValueError("candidate contains no changes")
        if not set(checked) <= set(task["files"]): raise ValueError("candidate changes unassigned files")
        for path in checked:
            if state["leases"].get(path, {}).get("task_id") != task_id:
                raise ValueError("candidate file lease missing")
        cid = "candidate-" + self.digest([task_id, author, commit_sha, task_revision])[:20]
        candidate = {"candidate_id": cid, "task_id": task_id, "author": author, "status": "submitted",
            "submitted": self.now(), "commit_sha": commit_sha, "base_main_sha": base_main_sha,
            "task_revision": task_revision, "config_revision": config_revision, "files": checked,
            "notes": notes, "diff_sha256": diff_sha256, "artifact": artifact}
        if cid in state["candidates"]: raise ValueError("candidate already submitted")
        state["candidates"][cid] = candidate
        task["status"] = "submitted"
        self._event(state, "candidate_submitted", author, task_id=task_id, candidate_id=cid)
        return candidate

    def submit_candidate(self, forum_dir: 'Path', author: 'str', task_id: 'str', **kwargs) -> 'dict':
        with self.transaction(forum_dir) as state:
            return self._submit_candidate(state, author, task_id, **kwargs)

    def record_workflow_change(self, forum_dir: 'Path', author: 'str', *, original: 'str', problem: 'str',
                               evidence: 'str', revised: 'str', result: 'str') -> 'dict':
        if not all(value.strip() for value in (original, problem, evidence, revised, result)):
            raise ValueError("workflow changes require procedure, evidence, revision and observed result")
        with self.transaction(forum_dir) as state:
            row = {"id": "workflow-" + str(len(state["workflow_changes"]) + 1), "at": self.now(),
                   "author": author, "original": original, "problem": problem, "evidence": evidence,
                   "revised": revised, "result": result}
            state["workflow_changes"].append(row)
        return row


bump_tasks = Tasks()


class _UnsuccessfulTurnError(RuntimeError):
    """A terminal session failure, not a transient transport exception to retry."""


class BumpProviderCapacityError(RuntimeError):
    """Bump worker's selected Codex model temporarily has no capacity."""


class SpawnCleanupError(RuntimeError):
    """Owned execution could not be closed; never reschedule it as a retry."""


class _CompletionCallbackError(Exception):
    """Keep controller failures out of the backend's transient API retry loop."""

    def __init__(self, error: Exception):
        self.error = error
        super().__init__(str(error))


class Spawn(_spawn_core.ManagedSpawn):
    """Start and stop Bump workers and record their process identities."""

    json = json
    PIPELINE = "bump"
    __file__ = __file__
    __name__ = __name__
    asyncio = asyncio
    os = os
    sys = sys
    tempfile = tempfile
    Path = Path
    _drain_spawn_cleanup = staticmethod(_spawn_core._drain_spawn_cleanup)
    _idle_guard = staticmethod(_spawn_core._idle_guard)
    _max_retries = staticmethod(_spawn_core._max_retries)
    _record_process_group_closed = staticmethod(_spawn_core._record_process_group_closed)
    _retry_sleep = staticmethod(_spawn_core._retry_sleep)
    _worktree_prompt = staticmethod(_spawn_core._worktree_prompt)
    _UnsuccessfulTurnError = _UnsuccessfulTurnError
    BumpProviderCapacityError = BumpProviderCapacityError
    SpawnCleanupError = SpawnCleanupError
    _CompletionCallbackError = _CompletionCallbackError

    def _closed_host_worker_session(self, receipts: 'Path', token: 'str', namespace: 'int', boot: 'str') -> 'bool':
        """Bind a worker token to every exact host birth and its closure."""
        matches = []
        for path in receipts.glob("*.json"):
            if path.name.endswith(".closed.json"):
                continue
            if path.is_symlink():
                return False
            try:
                data = path.read_bytes()
                row = json.loads(data)
            except (OSError, ValueError):
                return False
            if row.get("worker_session") != token:
                continue
            closure_path = path.with_suffix(".closed.json")
            if closure_path.is_symlink():
                return False
            try:
                closure = json.loads(closure_path.read_text())
            except (OSError, ValueError):
                return False
            pgid = row.get("pgid")
            matches.append(row.get("pid_namespace") == namespace and row.get("boot_id") == boot
                           and type(pgid) is int and pgid > 1 and row.get("pid") == pgid == row.get("sid")
                           and bool(row.get("start_ticks") or row.get("birth"))
                           and closure.get("receipt_sha256") == hashlib.sha256(data).hexdigest()
                           and closure.get("pgid") == pgid and closure.get("group_empty") is True)
        return bool(matches) and all(matches)

    def _no_nested_pid_namespaces(self, proc: 'Path' = Path("/proc")) -> 'bool':
        """Conservative proof: full proc view contains no descendant PID namespace.

    An extant descendant namespace has a visible init; init death kills its
    namespace members. Any nested process or visibility uncertainty blocks.
    """
        try:
            if os.readlink(proc / "self") != str(os.getpid()):
                return False
            mount = []
            for line in (proc / "self/mountinfo").read_text().splitlines():
                left, right = line.split(" - ", 1)
                fields, fs = left.split(), right.split()
                if len(fields) >= 6 and len(fs) >= 3 and fields[4] == "/proc":
                    mount.append((fields, fs))
            if len(mount) != 1:
                return False
            fields, fs = mount[0]
            options = set(fields[5].split(",")) | set(fs[2].split(","))
            if fields[3] != "/" or fs[0] != "proc" or "subset=pid" in options or any(
                    option.startswith("hidepid=") and option != "hidepid=0" for option in options):
                return False
            self_pid = str(os.getpid())
            for entry in proc.iterdir():
                if not entry.name.isdecimal():
                    continue
                try:
                    status = (entry / "status").read_text()
                except FileNotFoundError:
                    if entry.exists():
                        return False  # A visible PID without status is indeterminate.
                    continue  # An exited task cannot create another namespace.
                lines = [line for line in status.splitlines() if line.startswith("NSpid:")]
                if len(lines) != 1:
                    return False
                chain = lines[0].split()[1:]
                if len(chain) != 1 or chain[0] != entry.name:
                    return False
                if entry.name == self_pid and chain != [self_pid]:
                    return False
            return (proc / self_pid / "status").is_file()
        except (OSError, ValueError, IndexError):
            return False

    def assert_closed(self, root: 'Path') -> 'None':
        """Read-only conservative registry check; never kill a saved PID on resume.

    Legacy and foreign-namespace registrations lack sufficient host closure
    evidence and remain blockers for explicit audit; no saved PID is signalled.
    Matching local identities and surviving groups are also blockers.
    """
        directory = self.Path(root) / ".unity" / "jobs" / "bump"
        receipts = self.Path(root) / ".unity" / "forum" / "bump" / "processes"
        records = [(path, False) for path in directory.glob("*.json")]
        records.extend((path, True) for path in receipts.glob("*.json") if not path.name.endswith(".closed.json"))
        for path, worker_receipt in records:
            if path.is_symlink(): raise ValueError("Bump job registry contains a redirected record")
            try:
                content = path.read_bytes()
                record = json.loads(content)
                pid = int(record["pid"])
                pgid = int(record.get("pgid") or 0)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ValueError("cannot verify saved Bump job closure: " + path.name) from exc
            if pid <= 0 or pgid < 0: raise ValueError("invalid Bump process registration")
            if worker_receipt:
                if record.get("sid") != pgid or pgid != pid or not (record.get("start_ticks") or record.get("birth")):
                    raise ValueError("worker receipt lacks complete process birth/session identity")
                closure_path = path.with_suffix(".closed.json")
                if closure_path.exists():
                    if closure_path.is_symlink(): raise ValueError("worker closure receipt is redirected")
                    closure = json.loads(closure_path.read_text())
                    if (closure.get("receipt_sha256") != hashlib.sha256(content).hexdigest()
                            or closure.get("pgid") != pgid or closure.get("group_empty") is not True):
                        raise ValueError("worker closure receipt does not bind its exact birth receipt")
                    continue
            else:
                bump_jobs = bump_workspace
                if (type(record.get("pid_namespace")) is not int or record["pid_namespace"] <= 0
                        or type(record.get("start_ticks")) is not int or record["start_ticks"] <= 0
                        or not isinstance(record.get("boot_id"), str) or not record["boot_id"] or pgid <= 0):
                    raise ValueError("legacy Bump job lacks namespace and birth identity; audit required")
                try:
                    local_namespace = os.stat("/proc/self/ns/pid").st_ino
                    local_boot = self.Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                except OSError as exc:
                    raise ValueError("cannot verify Bump PID namespace") from exc
                if record["pid_namespace"] != local_namespace or record["boot_id"] != local_boot:
                    token = record.get("worker_session")
                    if (record["boot_id"] == local_boot and record["pid_namespace"] != local_namespace
                            and isinstance(token, str) and token
                            and self._closed_host_worker_session(receipts, token, local_namespace, local_boot)
                            and self._no_nested_pid_namespaces()):
                        continue
                    raise ValueError("foreign Bump job needs verified namespace closure; audit required")
                identity = bump_jobs.process_identity(pid)
                if identity is None and self.Path(f"/proc/{pid}").exists():
                    raise ValueError("cannot verify saved Bump process birth")
                if identity and all(record.get(key) == value for key, value in identity.items()):
                    raise ValueError("a registered Bump process still exists; verify closure before resuming")
                # PID absent or reused: it is never a signal target. A surviving
                # process group is still a blocker regardless of its provenance.
                pid = 0
            for target, group in ((pid, False), (pgid, True)):
                if not target or (group and os.name != "posix"): continue
                try:
                    (os.killpg if group else os.kill)(target, 0)
                except ProcessLookupError:
                    continue
                except PermissionError as exc:
                    raise ValueError("cannot verify saved Bump process closure; no signal sent") from exc
                raise ValueError("a registered Bump process or process group still exists; verify closure before resuming")

    _console = Console()
    CompletionCallback = Callable[[str | None], Awaitable[str | None]]

    # ── env (per-agent, never global) ──────────────────────────────────────────────

    _BUMP_MCP_ENV_KEYS = (
        "PATH",
        "UNITY_REAL_LAKE",
        "UNITY_BUMP_PROJECT_ROOT",
        "UNITY_BUMP_TASK_ID",
        "UNITY_BUMP_PROFILE",
        "UNITY_BUMP_WORKFLOW",
        "UNITY_BUMP_LAKE_ARGS",
        "UNITY_BUMP_DRAFT_PATH",
        "UNITY_BUMP_WORKER_SESSION",
        "UNITY_BUMP_ASSISTANCE_REQUEST",
        "UNITY_AGENT_NAME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "UV_TOOL_DIR",
        "UV_TOOL_BIN_DIR",
        "LAKE_CACHE_DIR",
    )

    _BUMP_UVX_ENV_KEYS = (
        "PATH", "TMPDIR", "TMP", "TEMP", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR",
    )

    def bump_mcp_with_runtime_env(
        self, servers: dict, environ: Mapping[str, str],
    ) -> dict:
        """Bind bump's local services to a worker's non-secret runtime.

    Stdio SDKs may inherit the guarded PATH without its companion variables.
    They also omit UV_TOOL_DIR, causing uvx to write to the read-only global
    tools install. Explicitly forward worker scratch paths to both uvx services.
    Never forward the whole worker environment (which contains credentials) or
    alter shared mappings; retain each service's explicitly configured keys.
    """
        return _spawn_core.formal_mcp_with_runtime_env(
            self._BUMP_MCP_ENV_KEYS, self._BUMP_UVX_ENV_KEYS, servers, environ,
        )

    # Audited names from BUMP_{LEAN,AXLE,ARISTOTLE}_TOOLS.md. A newly installed
    # service tool is not automatically authorized. Forum names come from its actual
    # phase registration below, rather than a second copy of that contract.
    _BUMP_LEAN_INSPECTION_TOOLS = (
        "lean_goal", "lean_term_goal", "lean_diagnostic_messages", "lean_file_outline",
        "lean_hover_info", "lean_completions", "lean_declaration_file", "lean_references",
        "lean_local_search", "lean_leansearch", "lean_loogle", "lean_leanfinder",
        "lean_state_search", "lean_hammer_premise", "lean_code_actions", "lean_run_code",
        "lean_verify", "lean_minimal_hypotheses", "lean_profile_proof", "lean_get_widgets",
        "lean_get_widget_source",
    )
    _BUMP_AXLE_INSPECTION_TOOLS = (
        "check", "verify_proof", "highlight", "extract_decls", "list_environments",
        "read_share_url", "read_docs",
    )
    _BUMP_AXLE_PROOF_TOOLS = (
        "repair_proofs", "simplify_theorems", "disprove", "merge", "rename", "normalize",
        "theorem2lemma", "theorem2sorry", "have2lemma", "have2sorry", "sorry2lemma",
        "share_url",
    )
    _BUMP_ARISTOTLE_INSPECTION_TOOLS = (
        "aristotle_status", "aristotle_wait", "aristotle_list",
    )

    def _bump_codex_tool_policy(self, mcp_servers: dict, phase: str) -> dict[str, tuple[str, ...]]:
        """Authorize only this phase's existing public tools on known transports.

    Codex MCP approval is independent of shell approval_policy. Preapproval here
    is scoped to the pipeline API already delegated to this worker, not to an
    arbitrary server or any tools it might advertise in a future release.
    """
        forum_args = mcp_servers.get("unity-forum", {}).get("args", [])
        workflow = len(forum_args) >= 2 and forum_args[:2] == ["-m", "unity.forum.bump_workflow_server"]
        # The legacy module is also a supported state-dispatching facade. Its two
        # new-only phases expose the workflow catalog even through that transport.
        if workflow or phase in {"preparing", "repairing", "assisting"}:
            from .forum.bump_workflow_server import PROFILE_TOOLS
        else:
            from .forum.bump_server import PROFILE_TOOLS

        if phase not in PROFILE_TOOLS:
            raise ValueError(f"unknown bump MCP phase {phase!r}")
        catalogs = {
            "unity-forum": tuple(tool.__name__ for tool in PROFILE_TOOLS[phase]),
            "lean-lsp": self._BUMP_LEAN_INSPECTION_TOOLS
                + (("lean_multi_attempt",) if phase in {"formalizing", "repairing"} else ()),
            "axle": self._BUMP_AXLE_INSPECTION_TOOLS
                + (self._BUMP_AXLE_PROOF_TOOLS if phase in {"formalizing", "repairing"} else ()),
            "aristotle": self._BUMP_ARISTOTLE_INSPECTION_TOOLS
                + (("aristotle_submit", "aristotle_result", "aristotle_cancel")
                   if phase in {"formalizing", "repairing"} else ()),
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
                raise ValueError(f"unrecognized bump MCP transport {name!r}")
            args = cfg.get("args", [])
            if name == "unity-forum":
                trusted = (
                    cfg.get("command") == sys.executable
                    and isinstance(args, list) and len(args) == 8
                    and args[:3] == ["-m", "unity.forum.bump_workflow_server" if workflow
                                    else "unity.forum.bump_server", "--forum-dir"]
                    and args[4] == "--project-root" and args[6:] == ["--profile", phase]
                )
            else:
                command, expected_args = transports[name]
                trusted = cfg.get("command") == command and args == expected_args
            if not trusted:
                raise ValueError(f"unexpected bump MCP command/profile for {name!r}")
            allowed = catalogs[name]
            if "enabled_tools" in cfg:
                allowed = tuple(tool for tool in allowed if tool in cfg["enabled_tools"])
            disabled = cfg.get("disabled_tools", ())
            result[name] = tuple(tool for tool in allowed if tool not in disabled)
        return result

    def _bump_codex_policy_overrides(
        self, policy: dict[str, tuple[str, ...]], mcp_servers: dict,
    ) -> tuple[str, ...]:
        """Pin scoped approval above project config, without changing shell approvals."""
        return _spawn_core._codex_policy_overrides(policy, mcp_servers)

    def _bump_codex_shell_overrides(self, environ: Mapping[str, str]) -> tuple[str, ...]:
        """Keep every phase on its assigned runtime, including non-login shell calls."""
        return ("allow_login_shell=false", "features.shell_snapshot=false") + tuple(
            "shell_environment_policy.set." + key + "=" + json.dumps(environ[key])
            for key in self._BUMP_MCP_ENV_KEYS if key in environ
        )

    def _process_group_wrapper(self, executable: Path, directory: Path, label: str) -> tuple[Path, Path]:
        """Wrap a CLI so its entire process tree has an bump-owned process group."""
        wrapper = directory / f"{label}-group-wrapper"
        pid_file = directory / f"{label}-group.pid"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, json, pathlib, subprocess, time, uuid\n"
            "os.setsid()\n"
            f"breadcrumb = pathlib.Path({str(pid_file.with_suffix('.receipt'))!r})\n"
            "breadcrumb.unlink(missing_ok=True)\n"
            f"pid_path = pathlib.Path({str(pid_file)!r})\n"
            "pid_pending = pid_path.with_suffix('.pid.tmp')\n"
            "pid_pending.write_text(str(os.getpid()))\n"
            "os.replace(pid_pending, pid_path)\n"
            "receipt_dir = os.environ.get('UNITY_BUMP_PROCESS_RECEIPTS')\n"
            "if receipt_dir:\n"
            "    destination = pathlib.Path(receipt_dir)\n"
            "    if not destination.is_absolute() or destination.resolve() != destination:\n"
            "        raise RuntimeError('owned process receipts need an exact absolute directory')\n"
            "    destination.mkdir(parents=True, exist_ok=True)\n"
            "    pid = os.getpid()\n"
            "    ticks = None\n"
            "    if sys.platform.startswith('linux'):\n"
            "        ticks = int(pathlib.Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19])\n"
            "        birth = None\n"
            "        pid_namespace = os.stat('/proc/self/ns/pid').st_ino\n"
            "        boot_id = pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()\n"
            "    else:\n"
            "        birth = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, check=True).stdout.strip()\n"
            "        pid_namespace, boot_id = None, None\n"
            "        if not birth:\n"
            "            raise RuntimeError('owned process birth observation unavailable')\n"
            f"    receipt = dict(schema_version=1, pid=pid, pgid=os.getpgrp(), sid=os.getsid(0), start_ticks=ticks, birth=birth, cwd=os.getcwd(), executable={str(executable)!r}, created_at=time.time(), worker_session=os.environ.get('UNITY_BUMP_WORKER_SESSION'), pid_namespace=pid_namespace, boot_id=boot_id)\n"
            "    receipt_path = destination / (str(pid) + '-' + uuid.uuid4().hex + '.json')\n"
            "    with os.fdopen(os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as handle:\n"
            "        json.dump(receipt, handle, sort_keys=True)\n"
            "        handle.flush()\n"
            "        os.fsync(handle.fileno())\n"
            "    pending = breadcrumb.with_suffix('.receipt.tmp')\n"
            "    pending.write_text(str(receipt_path))\n"
            "    os.replace(pending, breadcrumb)\n"
            f"os.execv({str(executable)!r}, [{str(executable)!r}, *sys.argv[1:]])\n"
        )
        wrapper.chmod(0o700)
        return wrapper, pid_file

    _PROCESS_GROUP_CLOSE_TIMEOUT = 1.0
    _PROCESS_GROUP_POLL_SECONDS = 0.01

    async def _terminate_process_group(self, pid_file: Path | None, *, captured_births=None) -> None:
        try:
            await self._terminate_process_group_checked(pid_file, captured_births=captured_births)
        except Exception as exc:
            raise SpawnCleanupError('owned process group closure could not be verified') from exc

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
        u = find_unity_dir(self.Path(cwd))
        return u is not None and (u / "stop-requested").exists()

    # ── backends ────────────────────────────────────────────────────────────────────

    def _claude_sandbox_tmpdir(self) -> Path:
        """Keep Claude's HTTP/SOCKS bridge sockets below Unix path limits.

    Worker cache paths can be much longer than sockaddr_un.sun_path. This is
    private, invocation-local socket scratch, not a replacement for those
    persistent caches or for the MCP servers' explicitly configured runtime.
    """
        import shutil

        scratch = self.Path(tempfile.mkdtemp(prefix="ub-", dir="/tmp"))
        try:
            scratch.chmod(0o700)
            # Claude 2.1.105 appends a 16-hex nonce. Use the smaller macOS bound
            # (104 bytes, including NUL), which also fits Linux's 108-byte field.
            for root in (scratch, scratch.resolve()):
                for bridge in ("http", "socks"):
                    socket_path = root / f"claude-{bridge}-{'0' * 16}.sock"
                    if len(os.fsencode(socket_path)) >= 104:
                        raise ValueError("Claude sandbox socket path exceeds Unix socket limit")
            return scratch
        except BaseException:
            shutil.rmtree(scratch)
            raise

    async def claude_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                             mcp_servers: dict, *, permission: str = "bypassPermissions",
                             idle_timeout: float = 600.0, subagents=(),
                             env_overrides: dict[str, str] | None = None,
                             own_process_group: bool = False,
                             on_normal_completion: CompletionCallback | None = None) -> str | None:
        from claude_agent_sdk import query, ClaudeAgentOptions, AgentDefinition
        import shutil

        scratch = None
        sdk_closed = True
        cleanup_failed = False
        pid_file = None

        def mark_sdk_closed() -> None:
            nonlocal sdk_closed
            sdk_closed = True

        async def close_group() -> None:
            nonlocal cleanup_failed
            try:
                await self._terminate_process_group(pid_file)
            except BaseException:
                cleanup_failed = True
                raise

        try:
            isolation = {}
            roots = self._worktree_write_roots(cwd)
            if roots:
                claude_worktree_options = bump_orchestrator.claude_worktree_options
                scratch = self._claude_sandbox_tmpdir()
                isolation = claude_worktree_options(cwd, (*roots, scratch))
                system_prompt += self._worktree_prompt(cwd)
                env_overrides = {**(env_overrides or {}),
                                 **dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(scratch))}

            cli_path = None
            if own_process_group and os.name == "posix":
                from claude_agent_sdk._internal.transport import subprocess_cli
                bundled = self.Path(subprocess_cli.__file__).parent.parent.parent / "_bundled" / "claude"
                real_cli = bundled if bundled.is_file() else self.Path(shutil.which("claude") or "")
                if real_cli.is_file():
                    group_dir = self.Path(tempfile.mkdtemp(prefix="unity-claude-group-"))
                    cli_path, pid_file = self._process_group_wrapper(real_cli, group_dir, "claude")

            agents_def = {
                s["name"]: AgentDefinition(description=s["description"], prompt=s["prompt"], tools=s["tools"])
                for s in subagents
            }
            options = ClaudeAgentOptions(
                system_prompt=system_prompt,
                mcp_servers={name: ({"type": "http", **cfg} if cfg.get("url") else cfg)
                             for name, cfg in mcp_servers.items()},
                agents=agents_def,
                cwd=str(cwd),
                permission_mode=isolation.pop("permission_mode", permission),
                model=agent.model,
                max_budget_usd=agent.budget,
                env=self._agent_env(agent, env_overrides=env_overrides),
                cli_path=cli_path,
                **isolation,
            )
            attempt = 0
            while True:
                attempt += 1
                sdk_closed = True
                try:
                    if on_normal_completion is not None:
                        sdk_closed = False
                        return await self._claude_continuation(
                            agent, options, prompt, cwd,
                            on_normal_completion, idle_timeout,
                            on_sdk_closed=mark_sdk_closed,
                        )
                    final = None
                    stream = query(prompt=prompt, options=options)
                    sdk_closed = False
                    try:
                        async for msg in self._idle_guard(stream, idle_timeout):
                            self._log(agent.name, msg, cwd)
                            if type(msg).__name__ == "ResultMessage":
                                final = getattr(msg, "result", None)
                                self._last_run_stats[agent.name] = {
                                    "cost_usd": getattr(msg, "total_cost_usd", None),
                                    "num_turns": getattr(msg, "num_turns", None),
                                }
                            if self._stop_requested(cwd):
                                # Safe stop: wind down at the next stream item instead of being killed
                                # mid-write; abandoning the iterator disconnects the SDK client cleanly.
                                self._console.print(f"[yellow]{self._ts()} \\[{agent.name}] safe stop — ending turn[/yellow]")
                                return final
                    finally:
                        close = getattr(stream, "aclose", None)
                        if close is not None:
                            await close()
                            mark_sdk_closed()
                    return final
                except _CompletionCallbackError as exc:
                    raise exc.error
                except _UnsuccessfulTurnError:
                    raise
                except Exception as e:
                    if self._give_up(e, attempt):
                        raise
                    wait = self._retry_sleep(e)
                    self._log(agent.name, f"API Error ({e}), retrying in {int(wait)}s...")
                    await close_group()
                    await asyncio.sleep(wait)
                finally:
                    cleanup_failed |= not sdk_closed
                    await close_group()
        finally:
            # Never remove scratch while a failed/interrupted SDK or group cleanup
            # could still leave an owned process using it. A retry uses the same
            # private directory; closure failure remains sticky across attempts.
            if scratch is not None and sdk_closed and not cleanup_failed:
                shutil.rmtree(scratch)

    async def _claude_continuation(self, agent, options, prompt, cwd,
                                   callback, idle_timeout, *, on_sdk_closed=None):
        """One connected SDK session; validation corrections are ordinary user turns."""
        from claude_agent_sdk import ClaudeSDKClient

        client = ClaudeSDKClient(options=options)
        await client.connect()
        total_turns = 0
        response_closed = True
        try:
            while not self._stop_requested(cwd):
                await client.query(prompt)
                result = None
                stream = client.receive_response()
                response_closed = False
                try:
                    async for msg in self._idle_guard(stream, idle_timeout):
                        self._log(agent.name, msg, cwd)
                        if type(msg).__name__ == "ResultMessage":
                            result = msg
                            total_turns += getattr(msg, "num_turns", 0) or 0
                            # The SDK reports cumulative session cost, not a per-turn delta.
                            self._last_run_stats[agent.name] = {
                                "cost_usd": getattr(msg, "total_cost_usd", None),
                                "num_turns": total_turns,
                            }
                        if self._stop_requested(cwd):
                            return getattr(result, "result", None)
                finally:
                    await stream.aclose()
                    response_closed = True
                if result is None or getattr(result, "is_error", True):
                    detail = getattr(result, "subtype", "missing successful result")
                    raise _UnsuccessfulTurnError(f"Claude turn did not complete successfully: {detail}")
                final = getattr(result, "result", None)
                prompt = await self._completion_feedback(callback, final, cwd)
                if not prompt:
                    return final
        finally:
            await client.disconnect()
            if response_closed and on_sdk_closed is not None:
                on_sdk_closed()

    def _write_codex_config(self, home: Path, agent: Agent, mcp_servers: dict,
                            writable_roots: tuple[Path, ...] = (), *,
                            bump_phase: str | None = None) -> str | None:
        """Select the tools for this phase and write the Codex settings."""
        policy = (self._bump_codex_tool_policy(mcp_servers, bump_phase)
                  if bump_phase is not None else {})
        return _spawn_core._write_codex_config(
            self, home, agent, mcp_servers, writable_roots, project=True, policy=policy,
        )

    # Some custom Responses providers do not expose native MCP. The documented
    # shell bridge remains a transport fallback, not a way around a denied call.
    _BUMP_CODEX_MCP_NOTE = (
        "\n\nBUMP MCP TOOLS: Use the native tools when exposed. If this backend does not "
        "expose native MCP tools (as with some custom providers), use the shell bridge:\n"
        "    unity mcp <server> <tool> '<json-args>'\n"
        "Examples:\n"
        "    unity mcp unity-forum bump_brief '{\"author\": \"<your agent name>\"}'\n"
        "    unity mcp unity-forum register_strategy '{\"target\": \"formal-task-id\", \"author\": \"<you>\", \"description\": \"...\", \"strategy_family\": \"core_method\"}'\n"
        "    unity mcp unity-forum claim_strategy '{\"strategy_id\": \"strategy-...\", \"author\": \"<you>\"}'\n"
        "    unity mcp unity-forum finalize_formalization '{\"strategy_id\": \"strategy-...\", \"task_id\": \"formal-task-id\", \"author\": \"<you>\"}'\n"
        "    unity mcp lean-lsp lean_goal '{\"file_path\": \"...\", \"line\": 12}'\n"
        "Servers: unity-forum (bump tools), lean-lsp, axle and aristotle when configured. "
        "An approval denial is a configuration blocker: report it, do not bypass it with another "
        "transport. The bump Forum contract "
        "is not optional on this backend. Use `target`, never prove's `decl` argument, when "
        "registering an bump strategy. Only call tools exposed for your current phase.\n"
    )

    def _codex_mcp_note(self, profile: str, phase: str | None = None) -> str:
        if phase in {"preparing", "repairing", "critic", "retrospective"}:
            return (
                "\n\nUse your phase's advertised Bump Forum tools. If native tools are unavailable, "
                "use `unity mcp unity-forum <tool> '<json-args>'`. Read bump_brief and bump_task; "
                "submit changed code with submit_repair and review with submit_migration_verdict. "
                "Do not import Unity internals or write controller state. A transport denial is a "
                "configuration blocker, not permission to bypass tool permissions."
            )
        if phase == "chunking":
            return (
                "\n\nCHUNKING MCP TOOLS: Use only the chunking tools described in your role prompt. "
                "If native MCP tools are unavailable, use the shell bridge:\n"
                "    unity mcp unity-forum <tool> '<json-args>'\n"
                "For example: unity mcp unity-forum bump_brief "
                "'{\"author\": \"<your agent name>\"}'\n"
                "Do not import internal Unity state helpers or modify controller state. "
                "Use only your phase's public Forum tools and edit your draft; "
                "the controller validates and installs it after your turn."
            )
        return self._BUMP_CODEX_MCP_NOTE

    _CODEX_CANCELLED_CLOSE_TIMEOUT = 0.25
    _CODEX_NOTIFICATION_DRAIN_TIMEOUT = 1.0

    def _bump_codex_reasoning_effort(self, agent_name: str, value: str | None) -> str | None:
        """Get the Codex reasoning effort for one Bump agent."""
        from .core.command import codex_reasoning_effort

        return codex_reasoning_effort("UNITY_BUMP_CODEX_REASONING_EFFORT", agent_name, value)

    async def codex_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                            mcp_servers: dict, *, permission: str = "bypassPermissions",
                            idle_timeout: float = 600.0, subagents=(),
                            interrupt_event: asyncio.Event | None = None,
                            env_overrides: dict[str, str] | None = None,
                            own_process_group: bool = False,
                            mcp_profile: str = "bump",
                            on_normal_completion: CompletionCallback | None = None) -> str | None:
        """Run a Bump agent with Codex."""
        return await _spawn_core._run_codex(
            self, self, "bump", agent, system_prompt, prompt, cwd, mcp_servers,
            project=True, permission=permission, idle_timeout=idle_timeout, subagents=subagents,
            interrupt_event=interrupt_event, env_overrides=env_overrides, own_process_group=own_process_group,
            mcp_profile=mcp_profile, on_normal_completion=on_normal_completion,
        )

    async def antigravity_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                                  mcp_servers: dict, *, permission: str = "bypassPermissions",
                                  idle_timeout: float = 600.0, subagents=(),
                                  env_overrides: dict[str, str] | None = None,
                                  own_process_group: bool = False,
                                  mcp_profile: str = "bump",
                                  on_normal_completion: CompletionCallback | None = None) -> str | None:
        """Google Antigravity backend: drives the user's installed `agy` CLI in print mode
    (subscription auth; serves both the Gemini pool and the Claude/GPT pool). MCP tools
    reach the model through the `unity mcp` shell bridge, like codex."""
        import json as _json
        import shutil as _sh
        agy = _sh.which("agy")
        if agy is None:
            raise RuntimeError("antigravity backend needs the `agy` CLI installed and logged in "
                               "(https://antigravity.google)")
        roots = self._worktree_write_roots(cwd)
        if roots:
            system_prompt += self._worktree_prompt(cwd)
        full = system_prompt + self._codex_mcp_note(
            mcp_profile, (env_overrides or {}).get("UNITY_BUMP_PROFILE"),
        ) + "\n\n---\n\nTASK:\n" + prompt
        cmd = [agy, "--print", full, "--model", agent.model, "--output-format", "stream-json",
               "--dangerously-skip-permissions", "--print-timeout", "72h"]
        pid_file = None
        if own_process_group and os.name == "posix":
            group_dir = self.Path(tempfile.mkdtemp(prefix="unity-antigravity-group-"))
            wrapped, pid_file = self._process_group_wrapper(self.Path(agy), group_dir, "antigravity")
            cmd[0] = str(wrapped)
        if roots:
            # AG has no per-session editor/path hook. Its native terminal sandbox is
            # best effort; keep headless tool approvals so shell-MCP is not soft-denied.
            cmd += ["--sandbox"]
            for root in roots:
                if root == self.Path(cwd).resolve():
                    continue
                cmd += ["--add-dir", str(root)]
            self._console.print(
                f"[yellow]{agent.name}: Antigravity worktree isolation is best effort; "
                "terminal sandbox enabled, editor writes rely on the worktree policy.[/yellow]"
            )

        attempt = 0
        total_usage = None
        continuation_warned = False
        while True:
            if self._stop_requested(cwd):
                return None
            attempt += 1
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=str(cwd), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL,
                env=self._agent_env(agent, env_overrides=env_overrides),
                start_new_session=False)  # The wrapper records birth immediately after setsid.

            async def _lines():
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        return
                    yield line

            try:
                final = None
                usage = None
                failed = None
                successful = False
                async for raw in self._idle_guard(_lines(), idle_timeout):
                    try:
                        e = _json.loads(raw)
                    except _json.JSONDecodeError:
                        continue
                    ev = e.get("event")
                    if ev == "step_update":
                        su = e.get("step_update", {})
                        st = su.get("step_type", "")
                        if st == "agent_response" and su.get("text_delta"):
                            self._emit_delta(agent.name, su["text_delta"])
                        elif (su.get("state") == "DONE"
                              and st not in ("agent_response", "checkpoint", "user_input", "unknown", "")):
                            self._console.print(f"[dim]{self._ts()} \\[{agent.name}][/dim] [cyan]⚙ {st[:80]}[/cyan]")
                            self._tool_log(cwd, agent.name, st)
                    elif ev == "result":
                        r = e.get("result", {})
                        successful = r.get("status") == "SUCCESS"
                        final = r.get("response") or final
                        usage = r.get("usage")
                        if r.get("status") not in (None, "SUCCESS"):
                            failed = r.get("status")
                            self._console.print(f"[red]{self._ts()} \\[{agent.name}] ✗ agy result: {failed}[/red]")
                    if self._stop_requested(cwd):
                        self._console.print(f"[yellow]{self._ts()} \\[{agent.name}] safe stop — ending turn[/yellow]")
                        if own_process_group and os.name == "posix":
                            os.killpg(proc.pid, signal.SIGTERM)
                        else:
                            proc.terminate()
                        break
                rc = await proc.wait()
                if failed:
                    failure_type = _UnsuccessfulTurnError if on_normal_completion is not None else RuntimeError
                    raise failure_type(f"agy turn failed: {failed}")
                if final is None and rc not in (0, -15):
                    failure_type = _UnsuccessfulTurnError if on_normal_completion is not None else RuntimeError
                    raise failure_type(f"agy exited with code {rc} and no response")
                self._flush_delta(agent.name)
                self._console.print(f"[green]{self._ts()} \\[{agent.name}] ✓ turn complete[/green]")
                total_usage = self._sum_usage(total_usage, usage)
                self._last_run_stats[agent.name] = {"cost_usd": None, "usage": total_usage}
                if on_normal_completion is not None and not self._stop_requested(cwd):
                    if not successful or rc != 0:
                        raise _UnsuccessfulTurnError("Antigravity turn did not complete successfully")
                    feedback = await self._completion_feedback(on_normal_completion, final, cwd)
                    if feedback:
                        if not continuation_warned:
                            self._log(agent.name, "Antigravity continuation: retaining this logical attempt and draft; "
                                 "conversation resume is unavailable, so feedback starts a new CLI session.")
                            continuation_warned = True
                        cmd[2] = full + "\n\nCONTROLLER VALIDATION FEEDBACK:\n" + feedback
                        attempt -= 1  # A draft correction is not a backend failure.
                        continue
                return final
            except _CompletionCallbackError as exc:
                raise exc.error
            except _UnsuccessfulTurnError:
                raise
            except Exception as e:
                if proc.returncode is None:
                    proc.kill()
                if self._give_up(e, attempt):
                    raise
                wait = self._retry_sleep(e)
                self._log(agent.name, f"API Error ({e}), retrying in {int(wait)}s...")
                await asyncio.sleep(wait)
            finally:
                try:
                    if pid_file is not None:
                        await self._drain_spawn_cleanup(self._terminate_process_group(pid_file))
                    elif proc.returncode is None:
                        proc.kill()
                finally:
                    await proc.wait()

    # ── dispatch ──────────────────────────────────────────────────────────────────

    def _bump_external_tools_prompt(self, mcp_servers: dict) -> str:
        """Describe configured formalizing tools without exposing credentials."""
        return _spawn_core._external_tools_prompt(self, 'BUMP', mcp_servers)

    async def spawn(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                    mcp_servers: dict, *, permission: str = "bypassPermissions",
                    idle_timeout: float = 600.0, subagents=(),
                    interrupt_event: asyncio.Event | None = None,
                    log_context: dict | None = None,
                    env_overrides: dict[str, str] | None = None,
                    own_process_group: bool = False,
                    mcp_profile: str = "bump",
                    on_normal_completion: CompletionCallback | None = None) -> str | None:
        backend = {"claude_code": self.claude_spawner, "codex": self.codex_spawner,
                   "antigravity": self.antigravity_spawner}[agent.backend]
        import time
        t0 = time.monotonic()
        cleanup_failed = False
        try:
            if self._stop_requested(cwd):
                return None
            phase = (log_context or {}).get("phase")
            if phase and "UNITY_BUMP_PROFILE" not in (env_overrides or {}):
                env_overrides = {**(env_overrides or {}), "UNITY_BUMP_PROFILE": phase}
            # Other bump phases keep their own prompts, without proof-development catalogs.
            if (mcp_profile == "bump"
                    and (env_overrides or {}).get("UNITY_BUMP_PROFILE", phase) in {"formalizing", "repairing"}):
                system_prompt += "\n\n" + self._bump_external_tools_prompt(mcp_servers)
            if mcp_profile == "bump":
                worker_env = dict(os.environ)
                worker_env.update(self._agent_env(agent, env_overrides=env_overrides))
                mcp_servers = self.bump_mcp_with_runtime_env(mcp_servers, worker_env)
            kwargs = {
                "permission": permission,
                "idle_timeout": idle_timeout,
                "subagents": subagents,
                "env_overrides": env_overrides,
                "own_process_group": own_process_group,
                "on_normal_completion": on_normal_completion,
            }
            if agent.backend == "codex":
                kwargs["interrupt_event"] = interrupt_event
                kwargs["mcp_profile"] = mcp_profile
            elif agent.backend == "antigravity":
                kwargs["mcp_profile"] = mcp_profile
            return await backend(agent, system_prompt, prompt, cwd, mcp_servers, **kwargs)
        except SpawnCleanupError:
            cleanup_failed = True
            raise
        finally:
            if not cleanup_failed:
                self._write_run_log(agent, cwd, time.monotonic() - t0, log_context)


bump_spawn = Spawn()
bump_spawn._codex_notifications = _spawn_core.managed_codex_notifications(bump_spawn)


@dataclass
class ChunkingWorkspace:
    cwd: 'Path'
    draft_path: 'Path'
    env: 'dict[str, str]' = field(repr=False)
    mcp: 'dict' = field(repr=False)
    preserve: 'bool' = False


class Orchestrator:
    """Prepare worker sessions, access rules and draft plans for Bump."""

    uuid = uuid
    __file__ = __file__
    library = library
    _shared = _shared
    SpawnCleanupError = bump_spawn.SpawnCleanupError
    bump_mcp_with_runtime_env = bump_spawn.bump_mcp_with_runtime_env
    spawn = bump_spawn.spawn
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
        return _command_core.load_role_prompt(self, 'bump', name)

    def build_bump_mcp(self, paths, profile: str) -> dict:
        """MCP servers for one ``unity bump`` phase.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are bump-only.
    """
        return _command_core.build_mcp(self.bump_mcp_with_runtime_env, 'bump', paths, profile)

    def _preamble(self, agent, roster, ranking=None, *, icrl_enabled=False) -> str:
        """Describe the roles of the workers."""
        return _command_core._preamble(agent, roster, ranking, icrl_enabled=icrl_enabled)

    async def dispatch(
        self, agents, roster, base_prompt, task, cwd, mcp, *,
        tools_prompt="BUMP_FORMALIZING_TOOLS", icrl_enabled=False,
        brief_provider=None, log_context=None, mcp_profile="bump",
        on_normal_completion=None, env_overrides=None,
    ):
        """Launch bump agents with its own backend and compact Forum state."""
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
                    from .forum import bump_server
                    unity = find_unity_dir(Path(any_cwd))
                    if unity is None:
                        return ""
                    bump_server.configure(
                        unity.resolve() / "forum" / "bump", unity.resolve().parent,
                        (log_context or {}).get("phase", "chunking"),
                    )
                    text = bump_server.bump_brief(agent.name)
                return (
                    f"\nWorkspace brief (live state — refresh anytime with bump_brief):\n{text}\n"
                    if text else ""
                )
            except Exception:
                return ""

        dispatch_tasks = []

        async def spawn_one(agent):
            # Chunking/critic/retrospective workers use this dispatcher rather than
            # the formalizing scheduler. Their uvx children need the same scoped
            # writable tool environment; never fall back to the global tools install.
            from .config import Paths, find_unity_dir
            _agent_runtime_env = bump_runtime._agent_runtime_env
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
            except SpawnCleanupError:
                # A retained execution is fatal, not an ordinary model failure.
                # Cancel only this dispatch's peers; gather below still drains all
                # their owned cleanup before propagating the original failure.
                current = asyncio.current_task()
                for peer in dispatch_tasks:
                    if peer is not current and not peer.done():
                        peer.cancel()
                raise

        # Create all peer references before the first await can expose a failure.
        dispatch_tasks = [asyncio.create_task(spawn_one(agent)) for agent in agents]
        results = await asyncio.gather(*dispatch_tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, self.SpawnCleanupError):
                raise result
        for agent, result in zip(agents, results):
            if isinstance(result, Exception):
                self._console.print(f"[red]agent {agent.name} failed: {result!r}[/red]")
        return results

    def claude_worktree_options(self, cwd: Path, writable_roots: tuple[Path, ...]) -> dict:
        """Return SDK options without changing user settings or launching a model."""
        return _command_core.claude_worktree_options(
            'Bump shell commands must stay inside the native sandbox.', cwd, writable_roots,
        )

    main_commit = staticmethod(_shared.main_commit)
    link_runtime_state = staticmethod(_shared.link_runtime_state)
    symlink_lake_cache = staticmethod(_shared.symlink_lake_cache)

    def _name(self, name: str) -> str:
        """Give the agent name with the Bump prefix."""
        return "bump-" + name

    def agent_branch(self, name: str) -> str:
        """Give the Git branch name for the Bump agent."""
        return self._shared.agent_branch(self._name(name))

    def agent_worktree(self, project_path: Path, name: str) -> Path:
        """Give the worktree path for the Bump agent."""
        return self._shared.agent_worktree(project_path, self._name(name))

    def create_worktree(self, name: str, project_path: Path, *, base: str | None = None) -> Path:
        """Make a new private worktree and branch for the Bump agent. Start it at base, if base is given.

    Existing work causes ValueError. This function does not overwrite it.
    """
        return _command_core.create_worktree(self, name, project_path, base=base,
                                     error="existing Bump work must be recovered, not overwritten")

    def verify_candidate_commit(self, project_path, name, commit_sha, *, allow_unchanged=False):
        """Verify the candidate commit of the Bump agent with the shared Git mechanics."""
        return self._shared.verify_candidate_commit(
            project_path, self._name(name), commit_sha, allow_unchanged=allow_unchanged)

    def force_sync_from_main(self, project_path, name):
        """Force the Bump agent worktree to the main commit. Save the owned tree before you call this."""
        # Callers must checkpoint the exact owned tree before requesting this.
        return self._shared.force_sync_from_main(project_path, self._name(name))

    def cleanup_worktree(self, name, worktree_path, project_path):
        """Keep completed and partial private work available for inspection and continuation."""
        if Path(worktree_path) != self.agent_worktree(project_path, name):
            raise ValueError("not a Bump-owned worktree")

    def role_view(self, project_path: Path, role: str) -> Path:
        """Give a fresh checkout to planning or review. Do not give write access to the source tree of the user.

    The caller gives trusted roles. Native backend restrictions and the final
    context check are still necessary. A worktree alone is not a security sandbox.
    """
        return _command_core.role_view(self, project_path, role, error="unknown Bump view role")

    @asynccontextmanager
    async def chunking_workspace(self, paths, author: 'str', attempt: 'dict'):
        """Keep a draft until acceptance/archival without starting a separate service."""
        build_bump_mcp = bump_orchestrator.build_bump_mcp
        role_view = bump_orchestrator.role_view

        async with self.draft(paths, ChunkingWorkspace, build_bump_mcp, "BUMP", role_view=role_view) as workspace:
            yield workspace


bump_orchestrator = Orchestrator()


class Representation(_representation_core.Representation):
    """Check Bump representations, repair source problems and write the report."""

    PIPELINE = "bump"
    artifacts = artifacts
    contract = bump_contract
    bump_contract = contract
    bump_scope = bump_project
    state = bump_state
    bump_state = state
    worktree = bump_orchestrator
    _preamble = bump_orchestrator._preamble
    build_bump_mcp = bump_orchestrator.build_bump_mcp
    load_prompt = staticmethod(bump_orchestrator.load_prompt)
    load_role_prompt = bump_orchestrator.load_role_prompt
    stop_requested = staticmethod(bump_orchestrator.stop_requested)
    SpawnCleanupError = bump_spawn.SpawnCleanupError
    spawn = bump_spawn.spawn
    RepresentationReview = bump_spec.RepresentationReview
    SemanticReview = bump_spec.SemanticReview
    SourceDiagnosis = bump_spec.SourceDiagnosis
    require_source_matches = bump_spec.require_source_matches

    @lru_cache(maxsize=1)
    def _policy_hash(self) -> 'str':
        root = Path(__file__).parent
        files = (root / "core/representation.py", root / "core/spec.py",
                 Path(__file__),
                 root / "prompts/bump/REPRESENTATION_REVIEW.md",
                 root / "prompts/BUMP_REPRESENTATION_REVIEW_TOOLS.md",
                 root / "prompts/bump/SOURCE_REPAIR.md")
        return self._state().digest({path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files})

    def current_representation_review(self, state: 'dict', task_id: 'str') -> 'dict | None':
        return _representation_core.current_representation_review(self, state, task_id)

    async def representation_review_turn(self, agent, roster, paths, task_id: 'str',
                                         *, interrupt_event: 'asyncio.Event | None' = None) -> 'dict':
        """One fresh review context using existing workers, worktrees and telemetry."""
        from . import artifacts as review_artifacts
        review_worktree = bump_orchestrator
        review_preamble = bump_orchestrator._preamble
        review_build_bump_mcp = bump_orchestrator.build_bump_mcp
        review_stop_requested = bump_orchestrator.stop_requested
        _agent_runtime_env = bump_runtime._agent_runtime_env
        _formal_worktree = bump_runtime._formal_worktree
        SpawnCleanupError = bump_spawn.SpawnCleanupError
        review_spawn = bump_spawn.spawn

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
                json.dumps(material, sort_keys=True), kind="bump_representation_review",
                producer="Unity", source=record["input_sha256"])
            prompt_dir = Path(__file__).parent / "prompts"
            system = (review_preamble(agent, roster, icrl_enabled=False)
                      + "\n" + (prompt_dir / "bump/REPRESENTATION_REVIEW.md").read_text()
                      + "\n" + (prompt_dir / "BUMP_REPRESENTATION_REVIEW_TOOLS.md").read_text())
            env = _agent_runtime_env(paths, state, agent.name, task_id=task_id)
            env["UNITY_BUMP_PROFILE"] = "representation_review"
            result = await review_spawn(agent, system,
                f"Review task {task_id}, input {record['input_sha256']}. Exact review artifact: {artifact['artifact_id']}. "
                "Read it with artifact_read. Your own worktree can contain unrelated private work; preserve it. "
                "Inspect the bound accepted revision, not your worktree's current files. Submit the structured review.",
                tree, review_build_bump_mcp(paths, "representation_review"),
                interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
                mcp_profile="bump", log_context={"command": "bump", "run_id": state.get("run_id"),
                    "phase": "formalizing", "role": "representation_review", "task_id": task_id,
                    "input_sha256": record["input_sha256"]})
            if isinstance(result, BaseException):
                error = f"{type(result).__name__}: {result}"
        except asyncio.CancelledError:
            error = "representation review interrupted"
            interrupted = True
            raise
        except SpawnCleanupError as exc:
            error = f"{type(exc).__name__}: {exc}"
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
        mode = self.bump_scope.mode(baseline)
        if baseline.get("policy") == "migration-v1":
            if accepted:
                bump_migration.validate_native_snapshot(state, snapshot)
            return {**bump_migration.coverage(baseline),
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

    def completion_report(self, state: 'dict', *, accepted: 'bool' = True) -> 'dict':
        """Describe exact recorded coverage; accepted reports require valid gate evidence."""
        return _representation_core.completion_report(
            self, self.bump_contract, self.bump_state, 'bump', 'Bump', state, accepted=accepted,
        )

    async def source_repair_turn(
        self, agent, roster, paths, issue_id: 'str', max_attempts: 'int | float',
        *, interrupt_event: 'asyncio.Event | None' = None,
    ) -> 'dict':
        """Atomically claim one issue and run exactly one outer repair attempt."""

        return await _representation_core.source_repair_turn(
            self, self.bump_state, bump_runtime, self.build_bump_mcp, "bump",
            agent, roster, paths, issue_id, max_attempts, interrupt_event=interrupt_event, cleanup_error=self.SpawnCleanupError,
        )


bump_representation = Representation()


class Bootstrap:
    """Prepare the target project and create the initial tasks for declaration migration."""

    artifacts = artifacts
    bump_contract = bump_contract
    bump_diagnostics = bump_planner
    bump_inventory = bump_inventory
    bump_planner = bump_planner
    bump_preparation = bump_preparation
    bump_project = bump_project
    bump_state = bump_state
    bump_worktree = bump_orchestrator
    bump_paths = bump_spec.bump_paths
    require_source_matches = bump_spec.require_source_matches
    scope_bytes = staticmethod(bump_spec.scope_bytes)
    snapshot_sources = bump_spec.snapshot_sources
    parse_dependency_pins = bump_preparation.parse_dependency_pins

    def _json(self, path: 'Path', value: 'dict') -> 'None':
        path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts._atomic_write(path, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode())

    def active_path(self, paths: 'Paths') -> 'Path':
        return paths.unity / "bump" / "active.json"

    def _event(self, paths: 'Paths', event: 'str', **details) -> 'None':
        from datetime import datetime, timezone
        path = paths.logs / "bump-preparation.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(), "event": event, **details}) + "\n")

    def _runtime_inputs(self, source: 'Paths', target: 'Path') -> 'tuple[Paths, dict]':
        paths = self.bump_paths(Paths.from_unity_dir(target / ".unity"))
        for directory in (paths.forum, paths.logs, paths.artifacts, paths.unity / "source"):
            directory.mkdir(parents=True, exist_ok=True)
        hashes = {}
        for before, after, required in ((source.unity_md, paths.unity_md, True),
                                        (source.agents_yaml, paths.agents_yaml, True),
                                        (source.env, paths.env, False)):
            if not before.is_file() and not required:
                continue
            if before.is_symlink() or not before.is_file() or after.exists() or after.is_symlink():
                raise ValueError("invalid or already existing Bump runtime input: " + before.name)
            data = before.read_bytes()
            after.write_bytes(data)
            after.chmod(0o600)
            hashes[before.name] = hashlib.sha256(data).hexdigest()
        return paths, hashes

    def freeze_source_bundle(self, paths: 'Paths', migration: 'dict', index: 'dict') -> 'dict':
        root = paths.unity / "source"
        if any(root.iterdir()):
            raise ValueError("Bump original source bundle already exists")
        original = Path(migration["original_root"])
        for module, relative in migration["selected_modules"].items():
            data = (original / relative).read_bytes()
            if hashlib.sha256(data).hexdigest() != migration["original_files"][relative]:
                raise ValueError("original source changed while freezing migration input: " + module)
            destination = root / "project" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        self._json(root / "original-index.json", index)
        self._json(root / "transition.json", {"original_commit": migration["original_commit"],
            "target_version": migration["target_version"], "dependency_pins": migration["dependency_pins"],
            "scope": migration["scope"],
            "assumption": "The pinned upgraded imports are compatible; recursive upstream structural equivalence is not asserted.",
            "acceptance": "Preserve every selected original declaration and its trust; require the complete selected build and independent review."})
        return {**self.snapshot_sources(paths), "migration": True}

    def _prepare_plan(self, paths: 'Paths', migration: 'dict', index: 'dict', source: 'dict', *, state: 'dict',
                      build: 'dict | None' = None) -> 'tuple[dict, dict, dict]':
        if build is None:
            diagnostics = self.bump_diagnostics.collect_build_diagnostics(paths.project_root, index,
                artifact_dir=paths.artifacts, original_root=Path(migration["original_root"]), scope=migration["scope"])
        else:
            output = build.get("output", build.get("stdout", "") + "\n" + build.get("stderr", ""))
            diagnostics = self.bump_diagnostics.diagnostics_from_output(paths.project_root, index, output,
                build["returncode"], original_root=Path(migration["original_root"]),
                build_dir=migration["scope"]["build_dir"])
            log = self.artifacts.store_text(paths.artifacts, output, kind="bump_build_diagnostics", producer="Unity")
            diagnostics["log_ref"] = {"artifact_id": log["artifact_id"], "sha256": log["sha256"]}
        # Missing downstream diagnostics do not prove that a declaration was
        # repaired when Lake could not build its current import prerequisites.
        diagnostics.update(self.bump_diagnostics.scheduling_imports(paths.project_root, index))
        main_sha = self.bump_worktree.main_commit(paths.project_root)
        diagnostics["main_sha"] = main_sha
        self._json(paths.unity / "bump" / "diagnostics.json", diagnostics)
        dag = self.bump_planner.plan_repairs(index, diagnostics, source, state)
        contract = self.bump_contract.prepare_source_contract(paths, dag, state=state, main_sha=main_sha)
        old = state.get("formalization", {}).get("contract") or {}
        # Source obligations and the original index remain immutable. Successful
        # candidate evidence survives a refresh of compiler-discovered work.
        for key in ("bindings", "targets", "external_declarations", "prerequisite_declarations", "adopted_outputs"):
            if key in old:
                contract[key] = deepcopy(old[key])
        contract.pop("representation_review_policy", None)
        contract["sha256"] = self.bump_contract.digest({k: v for k, v in contract.items() if k not in {"sha256", "artifact_id"}})
        return diagnostics, dag, contract

    def prepare(self, paths: 'Paths', version: 'str', dependency_pins: 'dict[str, str]', *,
                project_scope: 'str' = "build", architect: 'str' = "auto") -> 'Paths':
        if self.active_path(paths).exists() or self.active_path(paths).is_symlink():
            raise ValueError("an existing Bump workspace is preserved; use --continue for a ready migration")
        if not paths.unity_md.is_file() or not paths.agents_yaml.is_file():
            raise ValueError("initialize the existing project before Bump")
        run_id = "bump-" + uuid.uuid4().hex[:12]
        migration = self.bump_preparation.prepare(paths.project_root, version, dependency_pins,
                                              run_id=run_id, project_scope=project_scope)
        original, target = Path(migration["original_root"]), Path(migration["target_root"])
        target_paths, config = self._runtime_inputs(paths, target)
        pointer = {"version": 1, "run_id": run_id, "project_root": str(paths.project_root.resolve()),
                   "source_root": str(paths.project_root.resolve()), "target_path": str(target), "status": "preparing"}
        self._json(self.active_path(paths), pointer)
        self._json(target_paths.unity / "bump-origin.json", {key: pointer[key] for key in ("project_root", "run_id", "target_path")})
        self._event(target_paths, "original_build_started")
        started = time.monotonic()
        original_build = self.bump_preparation.build(original, task_id="original-build")
        log = self.artifacts.store_text(target_paths.artifacts, original_build.stdout + "\n" + original_build.stderr,
                                   kind="bump_original_build", producer="Unity")
        if original_build.returncode:
            raise ValueError("original project build failed; build log artifact: " + log["artifact_id"])
        self._event(target_paths, "original_build_finished", elapsed_seconds=time.monotonic() - started)
        migration["scope"] = self.bump_preparation.capture_scope(original, migration)
        migration["selected_modules"] = migration["scope"]["selected_modules"]
        migration["excluded_files"] = migration["scope"]["excluded_files"]
        if project_scope == "all":
            selected_build = self.bump_preparation.build(original, task_id="original-selected-build",
                                                      modules=sorted(migration["selected_modules"]))
            selected_log = self.artifacts.store_text(target_paths.artifacts, selected_build.stdout + "\n" + selected_build.stderr,
                                               kind="bump_original_selected_build", producer="Unity")
            if selected_build.returncode:
                raise ValueError("selected original source build failed; build log artifact: " + selected_log["artifact_id"])
        self._event(target_paths, "original_index_started", module_count=len(migration["selected_modules"]))
        started = time.monotonic()
        indexed = self.bump_inventory.capture_original_index(original, migration["scope"], artifact_dir=target_paths.artifacts)
        index = indexed["index"]
        migration["original_environment"] = index["environment"]
        migration["index_ref"] = indexed["index_ref"]
        self._event(target_paths, "original_index_finished", module_count=indexed["module_count"],
               occurrence_count=indexed["occurrence_count"], elapsed_seconds=time.monotonic() - started)
        self._event(target_paths, "target_dependencies_started")
        migration["target_manifest"] = self.bump_preparation.resolve_dependencies(target, migration)
        migration["architect_mode"] = architect
        migration["architect"] = self.bump_preparation.optional_architect(target, mode=architect,
            version=migration["target_version"], build_dir=migration["scope"]["build_dir"])
        migration["target_config"] = self.bump_preparation.config_hashes(target)
        migration["target_environment"] = self.bump_contract.environment_identity(target)
        self._event(target_paths, "target_dependencies_finished", architect=migration["architect"]["status"])
        self.bump_preparation.git(target, "switch", "-c", "unity/" + run_id)
        self.bump_preparation.git(target, "add", "--", *[name for name in self.bump_preparation._CONFIG if (target / name).is_file()])
        self.bump_preparation.git(target, "-c", "user.name=Unity", "-c", "user.email=unity@localhost",
                             "commit", "--allow-empty", "-m", "UNITY: pin Bump target environment")
        self._json(target_paths.unity / "bump" / "migration.json", migration)
        baseline = self.bump_project.capture_migration_baseline(target, migration=migration, original_index=index)
        source = self.freeze_source_bundle(target_paths, migration, index)
        main_sha = self.bump_worktree.main_commit(target)
        state = self.bump_state.initialize_source(target_paths.forum, hashlib.sha256(self.scope_bytes(target_paths)).hexdigest(),
                                             main_sha, source, reset=True, project_baseline=baseline)
        self._event(target_paths, "target_build_started")
        started = time.monotonic()
        diagnostics, dag, contract = self._prepare_plan(target_paths, migration, index, source, state=state)
        self._event(target_paths, "target_build_finished", elapsed_seconds=time.monotonic() - started,
               passed=diagnostics["passed"], declaration_tasks=len(dag["chunks"]))
        self.bump_state.initialize_migration_plan(target_paths.forum, dag, main_sha=main_sha, contract=contract)
        self._json(target_paths.forum / "dag.json", dag)
        self._json(self.active_path(paths), {**pointer, "status": "ready", "runtime_hashes": config,
                                 "baseline_sha256": baseline["sha256"]})
        self._event(target_paths, "repair_plan_ready", declaration_tasks=len(dag["chunks"]),
               original_occurrences=len(index["occurrences"]))
        return target_paths

    def resume(self, paths: 'Paths', version: 'str | None' = None, dependency_pins: 'dict | None' = None,
               *, project_scope: 'str | None' = None, architect: 'str | None' = None) -> 'Paths':
        pointer = json.loads(self.active_path(paths).read_text())
        source = paths.project_root.resolve()
        if not isinstance(pointer.get("run_id"), str) or not re.fullmatch(r"bump-[0-9a-f]{12}", pointer["run_id"]):
            raise ValueError("saved Bump workspace identifier is invalid")
        target = source / ".unity" / "bump" / pointer["run_id"] / "target"
        if (pointer.get("version") != 1 or pointer.get("status") != "ready"
                or pointer.get("project_root") != str(source) or pointer.get("target_path") != str(target)):
            raise ValueError("saved Bump workspace is not a ready owned declaration migration")
        if target.is_symlink() or target.resolve() != target:
            raise ValueError("saved Bump target is not its exact owned path")
        target_paths = self.bump_paths(Paths.from_unity_dir(target / ".unity"))
        origin = json.loads((target_paths.unity / "bump-origin.json").read_text())
        if origin != {key: pointer[key] for key in ("project_root", "run_id", "target_path")}:
            raise ValueError("saved Bump target origin disagrees with its source pointer")
        migration = json.loads((target_paths.unity / "bump" / "migration.json").read_text())
        requested = version if not version or ":" in version else "leanprover/lean4:" + version
        if requested and requested != migration["target_version"]:
            raise ValueError("--continue cannot change the saved Lean version")
        if dependency_pins and dependency_pins != migration["dependency_pins"]:
            raise ValueError("--continue cannot change dependency pins")
        if project_scope and project_scope != migration["scope"]["mode"]:
            raise ValueError("--continue cannot change the saved scope")
        if architect and architect != migration.get("architect_mode"):
            raise ValueError("--continue cannot change the saved Architect policy")
        for name, sha in pointer["runtime_hashes"].items():
            if any(hashlib.sha256((root / name).read_bytes()).hexdigest() != sha for root in (paths.unity, target_paths.unity)):
                raise ValueError("Bump runtime configuration changed: " + name)
        state = self.bump_state.load_state(target_paths.forum)
        if state.get("project_baseline", {}).get("sha256") != pointer["baseline_sha256"]:
            raise ValueError("saved Bump baseline does not match the workspace")
        if not self.bump_contract._baseline_matches(state, state.get("formalization", {}).get("contract") or {}):
            raise ValueError("saved Bump contract does not match the original migration baseline")
        self.bump_project.require_pinned_inputs(target, state["project_baseline"])
        self.bump_project._require_clean(target)
        if self.bump_worktree.main_commit(target) != state["formalization"]["main_sha"]:
            raise ValueError("target HEAD changed outside the Bump controller")
        self.require_source_matches(target_paths, state)
        return target_paths

    def refresh_diagnostics(self, paths: 'Paths', state: 'dict | None' = None, *, build: 'dict | None' = None) -> 'dict':
        state = self.bump_state.load_state(paths.forum) if state is None else state
        baseline = state["project_baseline"]
        migration = baseline["migration"]
        index = migration["original_index"]
        diagnostics, dag, contract = self._prepare_plan(paths, migration, index, state["input_source"], state=state, build=build)
        return {"index": index, "diagnostics": diagnostics, "dag": dag, "contract": contract}

    def refresh(self, paths: 'Paths', *, build: 'dict | None' = None) -> 'dict':
        prepared = self.refresh_diagnostics(paths, build=build)
        state = self.bump_state.refresh_migration_plan(paths.forum, prepared["dag"],
            main_sha=self.bump_worktree.main_commit(paths.project_root), contract=prepared["contract"])
        self._json(paths.forum / "dag.json", prepared["dag"])
        return state


bump_bootstrap = Bootstrap()


class _Skip(Exception):
    pass


class AdvisoryCache:
    """Copy cache files for private Bump workers. Wait for the copy to end before you start the worker
or release its worktree."""

    os = os
    shutil = shutil
    bump_tasks = bump_tasks
    SpawnCleanupError = bump_spawn.SpawnCleanupError
    _Skip = _Skip
    _MAX_BYTES = 256 * 1024 * 1024
    _MAX_ENTRIES = 10000
    _SECONDS = 3.0
    _CHUNK = 1024 * 1024

    def _git(self, root: 'Path', *args: 'str') -> 'str':
        result = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', *args], cwd=root,
                                capture_output=True, text=True, timeout=1.0, check=False)
        if result.returncode:
            raise _Skip()
        return result.stdout.strip()

    def _state_identity(self, paths, expected_base: 'str', expected_config: 'dict') -> 'bool':
        state = self.bump_tasks.load(paths.forum)
        return (state.get('main_sha') == expected_base and state.get('config') == expected_config
                and self._git(paths.project_root, 'rev-parse', 'HEAD') == expected_base
                and not self._git(paths.project_root, 'status', '--porcelain', '--untracked-files=all'))

    def _snapshot(self, paths, tree: 'Path', expected_base: 'str', expected_config: 'dict', cancel: 'Event') -> 'bool':
        """Copy while holding the nonblocking Bump build lock; false means cold fallback."""
        deadline = time.monotonic() + self._SECONDS
        stage = None
        dest_fd = None
        reservation = None
        lock = None
        def check():
            if cancel.is_set() or time.monotonic() >= deadline or (paths.unity / 'stop-requested').exists():
                raise _Skip()
        def copy_dir(src_fd: 'int', dst_fd: 'int'):
            before = os.fstat(src_fd)
            entries = []
            with os.scandir(src_fd) as it:
                for entry in it:
                    check()
                    count[0] += 1
                    if count[0] > self._MAX_ENTRIES: raise _Skip()
                    entries.append(entry.name)
            entries.sort()
            for name in entries:
                check()
                st = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=src_fd)
                    try:
                        opened = os.fstat(fd)
                        if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino): raise _Skip()
                        os.mkdir(name, mode=0o700, dir_fd=dst_fd)
                        child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dst_fd)
                        try:
                            copy_dir(fd, child_fd)
                        finally:
                            os.close(child_fd)
                    finally:
                        os.close(fd)
                elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                    if st.st_size > self._MAX_BYTES - size[0]: raise _Skip()
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=src_fd)
                    try:
                        opened = os.fstat(fd)
                        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
                                st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns): raise _Skip()
                        output_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                            0o600, dir_fd=dst_fd)
                        with os.fdopen(output_fd, 'wb') as out:
                            os.fchmod(out.fileno(), stat.S_IMODE(opened.st_mode) & 0o777)
                            while True:
                                check()
                                data = os.read(fd, self._CHUNK)
                                if not data: break
                                size[0] += len(data)
                                if size[0] > self._MAX_BYTES: raise _Skip()
                                out.write(data)
                        ended = os.fstat(fd)
                        if (ended.st_size, ended.st_mtime_ns, ended.st_ctime_ns) != (
                                opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns): raise _Skip()
                        os.utime(name, ns=(opened.st_atime_ns, opened.st_mtime_ns),
                                 dir_fd=dst_fd, follow_symlinks=False)
                    finally:
                        os.close(fd)
                else:
                    raise _Skip()
            after = os.fstat(src_fd)
            if (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns): raise _Skip()
        try:
            check()
            root = paths.project_root.resolve()
            tree = Path(tree).resolve()
            if tree == root or not tree.is_relative_to(root / '.worktrees'):
                raise _Skip()
            build_dir = (expected_config.get('scope') or {}).get('build_dir', '.lake/build')
            # Only the standard private output layout is supported; all other setups stay cold.
            if build_dir != '.lake/build': raise _Skip()
            lake_dir = tree / '.lake'
            if lake_dir.is_symlink() or not lake_dir.is_dir(): raise _Skip()
            dest_fd = os.open(lake_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.stat('build', dir_fd=dest_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise _Skip()
            lock_path = paths.unity / 'forum' / 'bump-build.lock'
            lock = lock_path.open('a+')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise _Skip()
            if not self._state_identity(paths, expected_base, expected_config): raise _Skip()
            if self._git(tree, 'rev-parse', 'HEAD') != expected_base or self._git(tree, 'status', '--porcelain', '--untracked-files=all'):
                raise _Skip()
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                lake_fd = os.open('.lake', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
                try:
                    src = os.open('build', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=lake_fd)
                finally:
                    os.close(lake_fd)
            finally:
                os.close(root_fd)
            try:
                staged = '.advisory-seed-' + uuid.uuid4().hex
                os.mkdir(staged, mode=0o700, dir_fd=dest_fd)
                stage = staged
                stage_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dest_fd)
                try:
                    size, count = [0], [0]
                    copy_dir(src, stage_fd)
                finally:
                    os.close(stage_fd)
            finally:
                os.close(src)
            check()
            if not self._state_identity(paths, expected_base, expected_config): raise _Skip()
            if self._git(tree, 'rev-parse', 'HEAD') != expected_base: raise _Skip()
            check()
            # Ensure the opened .lake is still the worktree's directory. Reserve
            # the fresh destination atomically before replacing our empty directory.
            expected_lake = os.fstat(dest_fd)
            current_lake = os.stat(lake_dir, follow_symlinks=False)
            if (expected_lake.st_dev, expected_lake.st_ino) != (current_lake.st_dev, current_lake.st_ino): raise _Skip()
            os.mkdir('build', mode=0o700, dir_fd=dest_fd)
            reservation = os.stat('build', dir_fd=dest_fd, follow_symlinks=False)
            os.rename(stage, 'build', src_dir_fd=dest_fd, dst_dir_fd=dest_fd)
            stage = None
            reservation = None
            return True
        except Exception:
            return False
        finally:
            try:
                if stage is not None:
                    try:
                        shutil.rmtree(stage, dir_fd=dest_fd)
                    except OSError as exc:
                        raise self.SpawnCleanupError("advisory cache staging cleanup failed") from exc
                if reservation is not None:
                    try:
                        current = os.stat('build', dir_fd=dest_fd, follow_symlinks=False)
                        if (current.st_dev, current.st_ino) != (reservation.st_dev, reservation.st_ino):
                            raise self.SpawnCleanupError("advisory cache destination reservation changed")
                        os.rmdir('build', dir_fd=dest_fd)
                    except OSError as exc:
                        raise self.SpawnCleanupError("advisory cache destination cleanup failed") from exc
            finally:
                if lock is not None:
                    lock.close()
                if dest_fd is not None:
                    os.close(dest_fd)

    async def seed(self, paths, tree: 'Path', base: 'str', config: 'dict', interrupt: 'asyncio.Event') -> 'bool':
        """Join the owned copy on cancellation; never leave a detached writer."""
        cancel = Event()
        job = asyncio.create_task(asyncio.to_thread(self._snapshot, paths, tree, base, config, cancel))
        monitor = asyncio.create_task(interrupt.wait())
        interrupted = False
        try:
            while not job.done():
                try:
                    done, _ = await asyncio.wait({job, monitor}, return_when=asyncio.FIRST_COMPLETED)
                    if monitor in done:
                        cancel.set()
                        break
                except asyncio.CancelledError:
                    interrupted = True
                    cancel.set()
                    break
            while not job.done():
                try:
                    await asyncio.shield(job)
                except asyncio.CancelledError:
                    interrupted = True
                    cancel.set()
            result = job.result()
            if interrupted: raise asyncio.CancelledError
            return result
        finally:
            monitor.cancel()


bump_advisory_cache = AdvisoryCache()


class Verification:
    """Record compiler results and source checks for a Bump revision. The primary agent reviews the
changes."""

    artifacts = artifacts
    bump_jobs = bump_workspace
    _RUNTIME = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
    _CONFIG = {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}
    _ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    _LOCATION = re.compile(r"^(?:(error|warning|info):\s*)?(.+?\.lean):(\d+):(\d+):\s*(?:(error|warning|info):\s*)?(.*)$")
    _DECL = re.compile(r"(?m)^[ \t]*(?:@\[[^\n]*\][ \t]*)?(?:(?:private|protected|noncomputable|unsafe|partial|local|scoped)\s+)*(theorem|lemma|def|abbrev|opaque|axiom|constant|instance|structure|class|inductive|example|initialize|builtin_initialize)\b(?:[ \t]+([\w'.«»]+))?")
    _TOKEN = re.compile(r"(?<![\w'])\b(sorry|admit|axiom|constant)\b(?![\w'])|(?m:^\s*(#exit)\b)")

    def digest(self, value) -> 'str':
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()

    def _git(self, root: 'Path', *args: 'str', binary=False):
        result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
                                cwd=root, capture_output=True, text=not binary)
        if result.returncode:
            raise ValueError("Bump Git evidence command failed: " + " ".join(args[:2]))
        return result.stdout if binary else result.stdout.strip()

    def _relative(self, root: 'Path', name: 'str') -> 'Path':
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or not path.parts or "\x00" in name:
            raise ValueError("non-project path in Bump verification")
        candidate = root / path
        if not candidate.resolve().is_relative_to(root.resolve()):
            raise ValueError("Bump source path escapes project")
        return candidate

    def _files(self, root: 'Path', build_dir=".lake/build") -> 'dict[str, str]':
        """Hash the project inputs outside the build and runtime directories."""
        return _workflow_core.file_hashes(root, build_dir, git=self._git, relative=self._relative, runtime_dirs=self._RUNTIME)

    def _tool_identity(self, root: 'Path', command: 'list[str]') -> 'dict':
        result = self.bump_jobs.run(root, command, cwd=root, task_id="workflow-toolchain-identity")
        output = (result.stdout or "") + (result.stderr or "")
        if result.returncode:
            raise ValueError("requested target executable does not run: " + " ".join(command))
        return {"command": command, "returncode": result.returncode, "version": output.strip(),
                "output_sha256": hashlib.sha256(output.encode()).hexdigest()}

    def source_identity(self, root: 'Path', *, lake_args=(), scope=None) -> 'dict':
        root = Path(root).resolve()
        files = self._files(root, (scope or {}).get("build_dir", ".lake/build"))
        result = {"schema_version": 1, "main_sha": self._git(root, "rev-parse", "HEAD"),
                  "files": files, "config": {name: sha for name, sha in files.items() if name in self._CONFIG},
                  "vendor": {name: sha for name, sha in files.items() if name.startswith("vendor/")},
                  "scope": deepcopy(scope or {}), "lake_args": list(lake_args),
                  "lean": self._tool_identity(root, ["lake", *lake_args, "env", "lean", "--version"]),
                  "lake": self._tool_identity(root, ["lake", "--version"])}
        result["sha256"] = self.digest(result)
        return result

    def mask_source(self, text: 'str', *, strict=True) -> 'str':
        """Mask nested comments, quoted identifiers and strings, keeping locations."""
        chars = list(text)
        i, depth, quote = 0, 0, None
        while i < len(text):
            pair, char = text[i:i + 2], text[i]
            if depth:
                if pair in {"/-", "-/"}:
                    depth += 1 if pair == "/-" else -1
                    chars[i:i + 2] = "  "
                    i += 2
                    continue
                chars[i] = "\n" if char == "\n" else " "
            elif quote:
                chars[i] = "\n" if char == "\n" else " "
                if quote == '"' and char == "\\" and i + 1 < len(text):
                    chars[i + 1] = "\n" if text[i + 1] == "\n" else " "
                    i += 2
                    continue
                if char == quote:
                    quote = None
            elif pair == "/-":
                chars[i:i + 2] = "  "
                depth = 1
                i += 2
                continue
            elif pair == "--":
                end = text.find("\n", i)
                end = len(text) if end < 0 else end
                chars[i:end] = " " * (end - i)
                i = end
                continue
            elif char in {'"', "«"}:
                quote = '"' if char == '"' else "»"
                chars[i] = " "
            i += 1
        if strict and (depth or quote):
            raise ValueError("source audit found unterminated comment, string or quoted identifier")
        return "".join(chars)

    def _source_tokens(self, text: 'str', path: 'str', *, strict=True) -> 'tuple[list[dict], list[dict]]':
        masked = self.mask_source(text, strict=strict)
        declarations, name_counts = [], Counter()
        for match in self._DECL.finditer(masked):
            kind, name = match.groups()
            # Anonymous instances begin with ':' or a binder, not a declaration name.
            name = name if name and kind != "example" and name not in {"where", "extends"} else "<anonymous-" + kind + ">"
            name_counts[name] += 1
            declarations.append({"name": name, "ordinal": name_counts[name], "kind": kind,
                                 "offset": match.start(), "line": masked.count("\n", 0, match.start()) + 1})
        rows, counts = [], Counter()
        for match in self._TOKEN.finditer(masked):
            kind = match.group(1) or match.group(2)
            offset = match.start(1) if match.group(1) else match.start(2)
            declaration = next((d for d in reversed(declarations) if d["offset"] <= offset), None)
            owner = (declaration or {}).get("name", "<commands>")
            owner_ordinal = (declaration or {}).get("ordinal", 0)
            key = (kind, owner, owner_ordinal)
            counts[key] += 1
            rows.append({"path": path, "kind": kind, "line": text.count("\n", 0, offset) + 1,
                         "column": offset - text.rfind("\n", 0, offset) - 1,
                         "declaration": owner, "declaration_ordinal": owner_ordinal,
                         "occurrence": counts[key], "context": text.splitlines()[text.count("\n", 0, offset)].strip()})
        return rows, declarations

    def _token_key(self, row):
        return tuple(row[key] for key in ("path", "kind", "declaration", "declaration_ordinal", "occurrence"))

    def _module_paths(self, scope: 'dict', key="selected_modules") -> 'dict':
        values = scope.get(key, {})
        return dict(values) if isinstance(values, dict) else {name: name.replace(".", "/") + ".lean" for name in values}

    def audit_sources(self, root: 'Path', base_sha: 'str', scope: 'dict | None' = None) -> 'dict':
        """Location/owner-aware hole audit, not merely a before/after token count."""
        root, scope = Path(root).resolve(), scope or {}
        base_paths = self._git(root, "ls-tree", "-r", "--name-only", base_sha).splitlines()
        current_files = self._files(root, scope.get("build_dir", ".lake/build"))
        # Use Git's actual baseline-to-current one-to-one rename detection. New
        # paths must be staged or committed; copies and plain deletions do not
        # transfer the baseline's hole identity.
        entries = self._git(root, "diff", "--name-status", "--find-renames=50%", "-z", base_sha, "--").split("\0")
        renames = {}
        while entries and entries[0]:
            status, *entries = entries
            if status.startswith(("R", "C")):
                old, new, *entries = entries
                if (status.startswith("R") and old.endswith(".lean") and new.endswith(".lean")
                        and old in base_paths and old not in current_files and new in current_files
                        and new not in base_paths and not any(part in self._RUNTIME for part in Path(old).parts + Path(new).parts)
                        and old.startswith("vendor/") == new.startswith("vendor/")):
                    renames[old] = new
            else:
                _, *entries = entries
        baseline_path = {new: old for old, new in renames.items()}
        before, after, issues, removed, skipped, limitations = [], [], [], [], [], []
        before_declarations, after_declarations = {}, {}
        for path in sorted(set(base_paths) | set(current_files)):
            if not path.endswith(".lean") or any(part in self._RUNTIME for part in Path(path).parts):
                continue
            if path in base_paths:
                text = self._git(root, "show", f"{base_sha}:{path}", binary=True).decode("utf-8")
                try:
                    rows, decls = self._source_tokens(text, path)
                except ValueError as exc:
                    # A successful old build is deliberately not a prerequisite.
                    rows, decls = self._source_tokens(text, path, strict=False)
                    limitations.append({"path": path, "snapshot": "baseline", "reason": str(exc)})
                before.extend(rows)
                before_declarations[path] = decls
            if path in current_files:
                file = self._relative(root, path)
                if file.is_symlink():
                    issues.append({"kind": "source_symlink", "path": path})
                    continue
                try:
                    rows, decls = self._source_tokens(file.read_text(), path)
                except ValueError as exc:
                    # Invalid candidate Lean is repairable work, not a controller crash.
                    issues.append({"kind": "source_audit_parse_error", "path": path, "reason": str(exc)})
                    rows, decls = self._source_tokens(file.read_text(), path, strict=False)
                after.extend(rows)
                after_declarations[path] = decls
            elif path in base_paths and path not in renames:
                removed.append(path)
        baseline_keys = {self._token_key({**row, "path": renames.get(row["path"], row["path"])}) for row in before}
        inherited = [row for row in after if self._token_key(row) in baseline_keys]
        for row in inherited:
            if row["path"] in baseline_path:
                row["baseline_path"] = baseline_path[row["path"]]
        # New dependency checkouts bring their own disclosed unfinished source;
        # existing vendored source is still checked for newly inserted holes.
        introduced = [row for row in after if self._token_key(row) not in baseline_keys
                      and (not row["path"].startswith("vendor/")
                           or baseline_path.get(row["path"], row["path"]) in base_paths)]
        dependency_holes = [row for row in after if row["path"].startswith("vendor/")]
        issues.extend({**row, "kind": "introduced_" + row["kind"].lstrip("#"), "token": row["kind"]} for row in introduced)
        selected_paths = set(self._module_paths(scope).values()) | set(self._module_paths(scope, "default_modules").values())
        excluded = scope.get("excluded_files", {})
        issues.extend({"kind": "removed_source_file", "path": path} for path in removed
                      if path in selected_paths or not isinstance(excluded, dict) or not excluded.get(path))
        for row in after:
            if row["kind"] != "#exit":
                continue
            path = row["path"]
            old_path = baseline_path.get(path, path)
            old_exits = [r["line"] for r in before if r["path"] == old_path and r["kind"] == "#exit"]
            previously_reached = {(d["name"], d["ordinal"]) for d in before_declarations.get(old_path, [])
                                  if not old_exits or d["line"] < min(old_exits)}
            now_skipped = [d for d in after_declarations.get(path, []) if d["line"] > row["line"]]
            skipped.extend({"path": path, "name": d["name"], "line": d["line"]} for d in now_skipped)
            for decl in now_skipped:
                if (decl["name"], decl["ordinal"]) in previously_reached:
                    issues.append({"kind": "newly_skipped_declaration", "path": path, "name": decl["name"]})
        if isinstance(excluded, dict):
            for path, reason in excluded.items():
                if not isinstance(reason, str) or not reason.strip():
                    issues.append({"kind": "unexplained_exclusion", "path": path})
        if selected_paths:
            uncovered = sorted(path for path in after_declarations
                               if path not in selected_paths and path not in excluded
                               and path != "lakefile.lean" and not path.startswith("vendor/"))
            issues.extend({"kind": "unclassified_source_module", "path": path} for path in uncovered)
        for row in after:
            row["scope"] = ("dependency" if row["path"].startswith("vendor/") else
                            "selected" if row["path"] in selected_paths else "excluded_or_unselected")
        return {"passed": not issues, "baseline": before, "current": after, "inherited": inherited,
                "introduced": introduced, "dependency_holes": dependency_holes, "skipped_declarations": skipped,
                "removed_files": removed, "renamed_files": [{"from": old, "to": new} for old, new in sorted(renames.items())],
                "excluded_files": deepcopy(excluded), "issues": issues,
                "limitations": limitations,
                "qualification": "Source token and scope audit; not transitive axiom certification or semantic equivalence."}

    def _parse_diagnostics(self, output: 'str', root: 'Path') -> 'list[dict]':
        lines = self._ANSI.sub("", output).splitlines()
        root = Path(root).resolve()
        path_import = re.compile(r"^error:\s*(.+?\.lean):\s*bad import '([A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*)'\s*$")
        missing = "error: no such file or directory (error code: 2)"
        imports = {}
        # Lake reports missing source files before the project import error.
        # Associate only existing project sources with an explicit module name.
        for index, line in enumerate(lines):
            match = path_import.match(line)
            if not match:
                continue
            path = Path(match[1])
            try:
                relative = path.relative_to(root) if path.is_absolute() else path
                if (not relative.parts or ".." in relative.parts or any(part in self._RUNTIME for part in relative.parts)
                        or not (root / relative).resolve().is_relative_to(root)
                        or not (root / relative).is_file()):
                    continue
            except (ValueError, OSError):
                continue
            imports[index] = (relative.as_posix(), match[2])
        related = {}
        suppressed = set()
        for index, line in enumerate(lines[:-1]):
            if line.strip() != missing or not lines[index + 1].startswith("  file: "):
                continue
            filename = Path(lines[index + 1][len("  file: "):].strip())
            if not filename.is_absolute() or ".." in filename.parts:
                continue
            try:
                relative = filename.relative_to(root)
            except ValueError:
                # Source integration worktrees explicitly link this exact cache to
                # the parent. Accept only paths inside its resolved target, never
                # an arbitrary external .lake directory or a symlink escape.
                cache_link = root / ".lake" / "packages"
                if not cache_link.is_symlink():
                    continue
                try:
                    cache = cache_link.resolve(strict=True)
                    if not cache.is_dir():
                        continue
                    package_path = filename.resolve().relative_to(cache)
                except (ValueError, OSError, RuntimeError):
                    continue
                parts = package_path.parts
                if len(parts) < 2 or parts[0] in self._RUNTIME:
                    continue
                module_file = Path(*parts[1:]).as_posix()
            else:
                parts = relative.parts
                if len(parts) >= 5 and parts[:2] == (".lake", "packages"):
                    module_file = Path(*parts[3:]).as_posix()
                elif parts and not any(part in self._RUNTIME for part in parts) and relative.as_posix() not in self._CONFIG:
                    try:
                        if not filename.resolve().is_relative_to(root):
                            continue
                    except (OSError, RuntimeError):
                        continue
                    module_file = relative.as_posix()
                else:
                    continue
            matches = [i for i, (_, module) in imports.items()
                       if module_file == module.replace(".", "/") + ".lean"]
            if matches:
                suppressed.add(index)
                for match_index in matches:
                    related.setdefault(match_index, []).append(str(filename))
        rows = []
        for index, line in enumerate(lines):
            if index in suppressed:
                continue
            match = self._LOCATION.match(line)
            if index in imports:
                path, module = imports[index]
                row = {"path": path, "line": None, "column": None, "severity": "error",
                       "message": "bad import '" + module + "'", "kind": "import", "module": module}
                if index in related:
                    row["related_missing_files"] = sorted(set(related[index]))
            elif match:
                first, filename, number, column, second, message = match.groups()
                path = Path(filename)
                if path.is_absolute():
                    try:
                        path = path.relative_to(root)
                    except ValueError:
                        path = None
                if path is not None and ".." in path.parts:
                    path = None
                row = {"path": path.as_posix() if path else None, "line": int(number), "column": int(column),
                       "severity": second or first or "error", "message": message,
                       "kind": "import" if any(s in message.lower() for s in ("unknown module", "unknown package", "object file")) else "declaration"}
            elif line.startswith(("error:", "fatal error:", "PANIC", "uncaught exception")) and line.strip() not in {"error: build failed", "error: Lean exited with code 1"}:
                message = line
                if (line.strip() == missing and index + 1 < len(lines)
                        and lines[index + 1].startswith("  file: ")):
                    message += "\n" + lines[index + 1]
                row = {"path": None, "line": None, "column": None, "severity": "error", "message": message, "kind": "environment"}
            else:
                continue
            row["id"] = "diagnostic-" + self.digest(row)[:20]
            rows.append(row)
        return rows

    def _fresh_project_outputs(self, root: 'Path', build_dir: 'str') -> 'dict':
        """Retain old project outputs separately; never delete dependencies/sources."""
        path = Path(build_dir)
        if (path.is_absolute() or ".." in path.parts or not path.parts
                or path.as_posix() in {".", ".lake"} or path.parts[0] in {"vendor", ".git", ".unity"}
                or "packages" in path.parts or "lake-packages" in path.parts):
            raise ValueError("unsafe project output directory")
        target = self._relative(root, build_dir)
        if any((root / Path(*path.parts[:n])).is_symlink() for n in range(1, len(path.parts) + 1)):
            raise ValueError("project output directory contains symlink")
        tracked = self._git(root, "ls-files").splitlines()
        if any(name == build_dir or name.startswith(build_dir.rstrip("/") + "/") for name in tracked):
            raise ValueError("project output directory contains tracked sources")
        if not target.exists():
            return {"fresh": True, "retained_outputs": None, "build_dir": build_dir}
        if not target.is_dir() or any(p.suffix == ".lean" for p in target.rglob("*.lean")):
            raise ValueError("project output directory contains source files")
        retained = root / ".unity" / "bump" / "previous-builds" / uuid.uuid4().hex
        retained.parent.mkdir(parents=True, exist_ok=True)
        target.rename(retained)
        return {"fresh": True, "retained_outputs": str(retained.relative_to(root)), "build_dir": build_dir}

    def build(self, root: 'Path', *, modules=(), lake_args=(), fresh_project=False, on_output=None,
              project_root=None, scope=None) -> 'dict':
        root = Path(root).resolve()
        scope = deepcopy(scope or {})
        owner_root = Path(project_root or root).resolve()
        with self.bump_jobs._build_lock(owner_root):
            fresh = self._fresh_project_outputs(root, scope.get("build_dir", ".lake/build")) if fresh_project else {"fresh": False}
            identity = self.source_identity(root, lake_args=lake_args, scope=scope)
            command = ["lake", *lake_args, "--rehash", "build", *["+" + m.removeprefix("+") for m in modules]]
            result = self.bump_jobs.run(owner_root, command, cwd=root, task_id="workflow-build", serialize_build=True, on_output=on_output)
            output = (result.stdout or "") + "\n" + (result.stderr or "")
            diagnostics = self._parse_diagnostics(output, root)
            if result.returncode and not any(d["severity"] == "error" for d in diagnostics):
                row = {"path": None, "line": None, "column": None, "severity": "error", "kind": "environment",
                       "message": "Build failed without a located diagnostic; inspect the exact log."}
                diagnostics.append({**row, "id": "diagnostic-" + self.digest(row)[:20]})
            stable = identity["files"] == self._files(root, scope.get("build_dir", ".lake/build"))
            if not stable:
                diagnostics.append({"id": "source-changed", "path": None, "line": None, "column": None,
                                    "severity": "error", "kind": "environment", "message": "Source changed during authoritative build."})
            module_paths = {**self._module_paths(scope, "default_modules"), **self._module_paths(scope)}
            requested = list(modules) or list(self._module_paths(scope, "default_modules"))
            for name in modules:
                module_paths.setdefault(name, name.replace(".", "/") + ".lean")
            checked, attempted = set(), {d["path"] for d in diagnostics if d.get("path")}
            for line in self._ANSI.sub("", output).splitlines():
                match = re.search(r"\b(Built|Replayed|Building|Running|Failed)\s+([\w.]+)(?::\w+)?\b", line)
                if match and match[2] in module_paths:
                    attempted.add(module_paths[match[2]])
                    if match[1] in {"Built", "Replayed"}:
                        checked.add(module_paths[match[2]])
            errors = [d for d in diagnostics if d["severity"] == "error"]
            passed = result.returncode == 0 and stable and not errors
            if passed:
                checked.update(module_paths[name] for name in requested if name in module_paths)
            checked.difference_update(d["path"] for d in errors if d.get("path"))
            attempted.update(checked)
            log = self.artifacts.store_text(owner_root / ".unity" / "artifacts", output, kind="bump_workflow_build", producer="Unity",
                                       metadata={"command": command, "source_sha256": identity["sha256"], "returncode": result.returncode})
        return {"passed": passed, "completed": passed, "returncode": result.returncode, "command": command,
                "diagnostics": diagnostics, "errors": errors, "unmapped": [d for d in errors if not d.get("path")],
                "checked_files": sorted(checked), "covered_files": sorted(checked), "attempted_files": sorted(attempted),
                "blocked_files": sorted({d["path"] for d in errors if d.get("path") and d["kind"] == "import"}),
                "source_identity": identity, "source_sha256": identity["sha256"], "log_ref": log,
                "fresh_project": fresh, "source_stable": stable}

    def scope_build_commands(self, scope: 'dict | None', lake_args=()) -> 'list[list[str]]':
        """Plan the default targets plus selected modules outside that build."""
        scope = scope or {}
        default = ["lake", *lake_args, "--rehash", "build"]
        supplemental = sorted(set(self._module_paths(scope)) - set(self._module_paths(scope, "default_modules")))
        return [default, [*default, *["+" + name.removeprefix("+") for name in supplemental]]] if supplemental else [default]

    def build_scope(self, root: 'Path', *, lake_args=(), scope=None, on_output=None) -> 'dict':
        """Refresh the configured scope without losing default-target failures.

    Each command retains its own build evidence. Ordinary build failures still
    permit the supplemental pass; cancellation and operational exceptions keep
    the existing build behavior and do not produce a partial aggregate.
    """
        root, scope, lake_args = Path(root).resolve(), deepcopy(scope or {}), tuple(lake_args)
        commands = self.scope_build_commands(scope, lake_args)
        supplemental = sorted(set(self._module_paths(scope)) - set(self._module_paths(scope, "default_modules")))
        with self.bump_jobs._build_lock(root):
            builds = [self.build(root, lake_args=lake_args, scope=scope, on_output=on_output)]
            if supplemental:
                builds.append(self.build(root, modules=supplemental, lake_args=lake_args, scope=scope, on_output=on_output))
            identity = builds[0]["source_identity"]
            stable = (all(item["source_stable"] and item["source_identity"] == identity for item in builds)
                      and identity["files"] == self._files(root, scope.get("build_dir", ".lake/build"))
                      and identity["main_sha"] == self._git(root, "rev-parse", "HEAD"))
            diagnostics, seen = [], set()
            for item in builds:
                for row in item["diagnostics"]:
                    key = self.digest(row)
                    if key not in seen:
                        diagnostics.append(deepcopy(row))
                        seen.add(key)
            if not stable and not any(row.get("id") == "source-changed" for row in diagnostics):
                diagnostics.append({"id": "source-changed", "path": None, "line": None, "column": None,
                                    "severity": "error", "kind": "environment",
                                    "message": "Source or configuration changed during full-scope build."})
            errors = [row for row in diagnostics if row["severity"] == "error"]
            blocked = set().union(*(set(item["blocked_files"]) for item in builds))
            checked = set().union(*(set(item["checked_files"]) for item in builds))
            checked.difference_update(blocked | {row["path"] for row in errors if row.get("path")})
            attempted = set().union(*(set(item["attempted_files"]) for item in builds))
            passed = stable and all(item["passed"] for item in builds) and not errors
            returncode = next((item["returncode"] for item in builds if item["returncode"]), 0)
            summary = {"commands": commands, "source_sha256": identity["sha256"], "source_stable": stable,
                       "passed": passed, "returncode": returncode,
                       "builds": [{key: item[key] for key in ("command", "source_sha256", "returncode", "log_ref")}
                                  for item in builds]}
            log = self.artifacts.store_text(root / ".unity" / "artifacts", json.dumps(summary, indent=2, sort_keys=True),
                                       kind="bump_workflow_scope_build", producer="Unity",
                                       metadata={"commands": commands, "source_sha256": identity["sha256"], "returncode": returncode})
        return {"passed": passed, "completed": passed, "returncode": returncode, "commands": commands, "builds": builds,
                "diagnostics": diagnostics, "errors": errors, "unmapped": [row for row in errors if not row.get("path")],
                "checked_files": sorted(checked), "covered_files": sorted(checked), "attempted_files": sorted(attempted),
                "blocked_files": sorted(blocked), "source_identity": identity, "source_sha256": identity["sha256"],
                "source_stable": stable, "log_ref": log}

    def _patch_replay(self, root: 'Path', base_sha: 'str', current_files: 'dict', artifacts_dir: 'Path') -> 'dict':
        """Create and replay a binary patch inside an independent temporary Git repo."""
        with tempfile.TemporaryDirectory(prefix="unity-bump-patch-") as directory:
            sandbox = Path(directory)
            self._git(sandbox, "init", "--quiet")
            self._git(sandbox, "config", "user.name", "Unity patch check")
            self._git(sandbox, "config", "user.email", "unity-patch-check@localhost")
            tree = self._git(root, "ls-tree", "-r", "-z", base_sha, binary=True)
            baseline_files = []
            for entry in tree.split(b"\x00"):
                if not entry:
                    continue
                header, encoded_name = entry.split(b"\t", 1)
                mode, kind, sha = header.decode().split()
                name = encoded_name.decode()
                if kind != "blob":
                    raise ValueError("portable patch replay does not support Git submodules")
                if any(part in self._RUNTIME for part in Path(name).parts):
                    raise ValueError("tracked runtime data is not a portable migration artifact")
                path = self._relative(sandbox, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                data = self._git(root, "cat-file", "blob", sha, binary=True)
                if mode == "120000":
                    path.symlink_to(data.decode())
                else:
                    path.write_bytes(data)
                    path.chmod(0o755 if mode == "100755" else 0o644)
                baseline_files.append(name)
            self._git(sandbox, "add", "--all", "--force")
            self._git(sandbox, "commit", "--quiet", "--allow-empty", "-m", "Patch baseline")
            for name in baseline_files:
                path = sandbox / name
                if path.is_file() or path.is_symlink():
                    path.unlink()
            for name in current_files:
                source, target = self._relative(root, name), self._relative(sandbox, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                if source.is_symlink():
                    target.symlink_to(os.readlink(source))
                else:
                    target.write_bytes(source.read_bytes())
                    target.chmod(source.stat().st_mode & 0o777)
            self._git(sandbox, "add", "--all", "--force")
            patch = self._git(sandbox, "diff", "--cached", "--binary", "HEAD", binary=True)
            # Both this checkout and all its files were created above for this check.
            self._git(sandbox, "restore", "--source=HEAD", "--staged", "--worktree", ".")
            if patch:
                for args in (["apply", "--check", "--index", "-"], ["apply", "--index", "-"]):
                    proc = subprocess.run(["git", *args], input=patch, cwd=sandbox, capture_output=True)
                    if proc.returncode:
                        raise ValueError("portable binary patch replay failed")
            actual = self._files(sandbox)
            if actual != current_files:
                raise ValueError("portable patch replay byte comparison failed")
            record = self.artifacts.store_text(artifacts_dir, patch.decode(), kind="bump_project_patch", producer="Unity")
            return {"passed": True, "checked_files": len(current_files), "base_sha": base_sha,
                    "patch_ref": record, "commands": ["git apply --check --index", "git apply --index"],
                    "qualification": "Patch replay and byte comparison; not a second dependency rebuild."}

    def verify_final(self, root: 'Path', *, base_sha: 'str', scope: 'dict', lake_args=(), artifacts_dir=None,
                     config_revision=0, required_checks=None, check_revision=0) -> 'dict':
        bump_project_checks = bump_planner
        required_checks = bump_project_checks.normalize(required_checks or [])
        if required_checks and lake_args:
            raise ValueError("exact required project checks cannot be combined with configured Lake options")
        root = Path(root).resolve()
        artifacts_dir = Path(artifacts_dir or root / ".unity" / "artifacts")
        before = self.source_identity(root, lake_args=lake_args, scope=scope)
        builds = [self.build(root, lake_args=lake_args, fresh_project=True, scope=scope)]
        supplemental = sorted(set(self._module_paths(scope)) - set(self._module_paths(scope, "default_modules")))
        if supplemental:
            builds.append(self.build(root, modules=supplemental, lake_args=lake_args, scope=scope))
        receipts = []
        for command in required_checks:
            # Bind the exact argv and both identities while owning the same build lock.
            with self.bump_jobs._build_lock(root):
                check_before = self.source_identity(root, lake_args=lake_args, scope=scope)
                job = self.bump_jobs.run(root, command, cwd=root, task_id="workflow-project-check", serialize_build=True)
                check_after = self.source_identity(root, lake_args=lake_args, scope=scope)
                output = (job.stdout or "") + "\n" + (job.stderr or "")
                log = self.artifacts.store_text(artifacts_dir, output, kind="bump_project_check", producer="Unity",
                    metadata={"command": command, "source_sha256": check_before["sha256"], "returncode": job.returncode})
            receipts.append({"command": command, "before": check_before, "after": check_after,
                             "config_revision": config_revision, "returncode": job.returncode, "log_ref": log})
        audit = self.audit_sources(root, base_sha, scope)
        issues = list(audit["issues"])
        checked = set().union(*(set(item["checked_files"]) for item in builds))
        missing = sorted(set(self._module_paths(scope).values()) - checked)
        if missing:
            issues.append({"kind": "unbuilt_selected_files", "paths": missing})
        if not all(item["passed"] for item in builds):
            issues.append({"kind": "required_build_failed"})
        after = self.source_identity(root, lake_args=lake_args, scope=scope)
        if before != after:
            issues.append({"kind": "snapshot_changed_during_verification"})
        for receipt in receipts:
            if (type(receipt["returncode"]) is not int or receipt["returncode"] != 0
                    or receipt["before"] != after or receipt["after"] != after):
                issues.append({"kind": "required_project_check_failed", "command": receipt["command"],
                               "log_ref": receipt["log_ref"]})
        replay = self._patch_replay(root, base_sha, after["files"], artifacts_dir)
        result = {"schema_version": 1, "snapshot_id": "bump-review-" + uuid.uuid4().hex,
                  "created_at": time.time(), "main_sha": after["main_sha"], "base_sha": base_sha,
                  "config_revision": config_revision, "required_project_checks": required_checks,
                  "project_check_revision": check_revision, "project_checks": receipts,
                  "source_identity": after, "scope": deepcopy(scope), "lake_args": list(lake_args),
                  "passed": not issues, "issues": issues, "builds": builds, "hole_audit": audit,
                  "patch_replay": replay, "checked_files": sorted(checked),
                  "diagnostics": [row for item in builds for row in item["diagnostics"]],
                  "qualification": "Target compilation and source/patch evidence; the primary reviews the diff, not AST equivalence."}
        result["sha256"] = self.digest(result)
        return result

    def _diagnostic_key(self, row):
        return row.get("path"), row.get("kind"), row.get("message")

    def candidate_progress(self, before_diagnostics, after_build: 'dict', task: 'dict', inventory: 'dict', *, candidate_chunks=None) -> 'dict':
        before = before_diagnostics.get("diagnostics", []) if isinstance(before_diagnostics, dict) else before_diagnostics
        before = [d for d in before if d.get("severity", "error") == "error"]
        after = after_build.get("errors", [d for d in after_build.get("diagnostics", []) if d.get("severity") == "error"])
        files = set(task.get("files", []))
        file_scoped_import_task = task.get("kind") in {"command", "module_repair", "imports"}
        chunks = inventory.get("chunks", inventory)
        owned_chunks = [chunks.get(key, {}) for key in task.get("chunk_ids", [])] if isinstance(chunks, dict) else []
        def owned_diagnostic(row):
            if row.get("path") not in files:
                return False
            # Import diagnostics have no declaration line. Preserve their file-level
            # ownership after a command/import task is expanded to declaration chunks.
            if file_scoped_import_task and row.get("kind") == "import":
                return True
            if not owned_chunks:
                return True  # Explicit module/import/configuration assignment.
            return any(row.get("path") == c.get("path", c.get("file"))
                       and c.get("start_line", 0) <= (row.get("line") or 0) <= c.get("end_line", 0)
                       for c in owned_chunks)
        assigned = [d for d in before if owned_diagnostic(d)]
        old_keys, new_keys = {self._diagnostic_key(d) for d in before}, {self._diagnostic_key(d) for d in after}
        resolved = [d for d in assigned if self._diagnostic_key(d) not in new_keys]
        resolved_imports = [d for d in resolved if file_scoped_import_task and d.get("kind") == "import"]
        resolved = [d for d in resolved if d not in resolved_imports]
        module_paths = {p.removesuffix(".lean").replace("/", "."): p for p in inventory.get("files", {})}
        downstream = set(files)
        while True:
            expanded = downstream | {p for p, row in inventory.get("files", {}).items()
                                     if any(module_paths.get(m) in downstream for m in row.get("imports", []))}
            if expanded == downstream:
                break
            downstream = expanded
        previously_checked = set(before_diagnostics.get("checked_files", [])) if isinstance(before_diagnostics, dict) else set()
        exposed = [d for d in after if self._diagnostic_key(d) not in old_keys and d.get("path") in downstream - files - previously_checked]
        regressions = [d for d in after if self._diagnostic_key(d) not in old_keys
                       and (d.get("path") not in downstream or d.get("path") in previously_checked)]
        blocked = {d.get("path") for d in after if d.get("kind") == "import"}
        # A contradictory receipt cannot establish whole-file success. In
        # particular, it must not substitute for a later error in declaration reach.
        checked = set(after_build.get("checked_files", [])) - {
            d.get("path") for d in after if d.get("path")
        }
        reached = set(checked)
        for chunk_id in task.get("chunk_ids", []):
            chunk = chunks.get(chunk_id, {}) if isinstance(chunks, dict) else {}
            path = chunk.get("path", chunk.get("file"))
            end = chunk.get("end_line", chunk.get("range", {}).get("end_line"))
            if path and end and any(d.get("path") == path and d.get("kind") != "import" and (d.get("line") or 0) > end for d in after):
                reached.add(path)
        declaration_reach = {}
        if task.get("chunk_ids"):
            # A changed error message does not establish that its declaration was
            # repaired. A fully checked file may establish progress directly;
            # otherwise candidate-bound declaration reach below must establish it.
            resolved = [d for d in resolved if d.get("path") in checked and not any(
                error.get("path") == d.get("path") for error in after)]
        inherited_missing = ([cid for cid in task.get("chunk_ids", []) if cid not in chunks]
                             if isinstance(chunks, dict) else list(task.get("chunk_ids", [])))
        pairs = {}
        if (task.get("chunk_ids") and after_build.get("source_stable") is True
                and isinstance(candidate_chunks, dict) and isinstance(chunks, dict)):
            for cid in task["chunk_ids"]:
                old_chunk, new_chunk = chunks.get(cid), candidate_chunks.get(cid)
                if not old_chunk:
                    continue  # Separately retained inherited orphan, never resolved here.
                if (not new_chunk or old_chunk.get("path") != new_chunk.get("path")
                        or old_chunk.get("name") != new_chunk.get("name") or old_chunk.get("kind") != new_chunk.get("kind")
                        or new_chunk.get("after_exit") or new_chunk.get("scope_excluded")
                        or new_chunk.get("status") == "excluded" or new_chunk.get("scope_unclassified")
                        or type(old_chunk.get("start_line")) is not int or type(old_chunk.get("end_line")) is not int
                        or not 0 < old_chunk["start_line"] <= old_chunk["end_line"]
                        or type(new_chunk.get("start_line")) is not int or type(new_chunk.get("end_line")) is not int
                        or not 0 < new_chunk["start_line"] <= new_chunk["end_line"]):
                    pairs = {}
                    break
                pairs[cid] = (old_chunk, new_chunk)
            if inherited_missing:
                # Mixed groups require candidate-range proof for each resolved
                # declaration; a changed message inside it is not evidence of a fix.
                resolved = []
            if pairs:
                for old in assigned:
                    if old in resolved or old.get("kind") != "declaration" or type(old.get("line")) is not int:
                        continue
                    owners = [(cid, new) for cid, (prior, new) in pairs.items()
                              if old.get("path") == prior.get("path")
                              and prior.get("start_line", 0) <= old["line"] <= prior.get("end_line", 0)]
                    if len(owners) != 1:
                        continue
                    cid, current = owners[0]
                    local = [d for d in after if d.get("path") == old["path"]
                             and d.get("severity", "error") == "error"]
                    if any(d.get("kind") != "declaration" or type(d.get("line")) is not int for d in local):
                        continue
                    if any(current["start_line"] <= d["line"] <= current["end_line"] for d in local):
                        continue
                    later = [d["line"] for d in local if d["line"] > current["end_line"]]
                    if old["path"] not in checked and not later:
                        continue
                    resolved.append(old)
                    reached.add(old["path"])
                    declaration_reach[cid] = {"path": old["path"], "declaration": current.get("name"),
                        "start_line": current["start_line"], "end_line": current["end_line"],
                        "first_later_error_line": min(later) if later else None}
        import_reach = {}
        if file_scoped_import_task and after_build.get("source_stable") is True:
            import_paths = sorted({row.get("path") for row in resolved_imports
                                   if row.get("kind") == "import" and row.get("path") in files})
            for path in import_paths:
                evidence = None
                if path in checked:
                    evidence = {"checked_file": True}
                elif isinstance(candidate_chunks, dict):
                    for chunk in candidate_chunks.values():
                        start, end = chunk.get("start_line"), chunk.get("end_line")
                        if (chunk.get("path") != path or chunk.get("kind") not in {
                                "theorem", "lemma", "def", "abbrev", "opaque", "axiom", "constant", "instance",
                                "inductive", "structure", "class", "example", "initialize"}
                                or chunk.get("after_exit") or chunk.get("scope_excluded")
                                or chunk.get("status") == "excluded" or str(chunk.get("name", "")).startswith("<unparsed-")
                                or type(start) is not int or type(end) is not int or start <= 0 or end < start):
                            continue
                        for error in after:
                            line = error.get("line")
                            if (error.get("path") == path and error.get("kind") == "declaration"
                                    and error.get("severity", "error") == "error" and type(line) is int
                                    and start <= line <= end):
                                evidence = {"declaration": chunk.get("name"), "start_line": start,
                                            "end_line": end, "error_line": line}
                                break
                        if evidence:
                            break
                if evidence:
                    reached.add(path)
                    import_reach[path] = evidence
                    resolved.extend(row for row in resolved_imports if row.get("path") == path)
        eligible = (after_build.get("source_stable", True) and not after_build.get("unmapped")
                    and not (blocked & files) and not regressions
                    and (not inherited_missing or bool(pairs)))
        # When the new declaration-aware fallback supplies progress, require
        # candidate-bound reach for every leased file, rather than letting old
        # pre-edit ranges prove another file was reached.
        fallback_reached = set(checked)
        if declaration_reach:
            fallback_reached.update(row["path"] for row in declaration_reach.values())
            fallback_reached.update(import_reach)
            for _, chunk in pairs.values():
                path, end = chunk.get("path"), chunk.get("end_line")
                if (path in files and type(end) is int and any(
                        d.get("path") == path and d.get("kind") == "declaration"
                        and d.get("severity", "error") == "error" and type(d.get("line")) is int
                        and d["line"] > end for d in after)):
                    fallback_reached.add(path)
        reached_enough = files <= reached and (not declaration_reach or files <= fallback_reached)
        accepted = bool(eligible and (after_build.get("passed") or (resolved and reached_enough)))
        return {"accepted": accepted, "made_progress": accepted, "resolved_diagnostic_ids": [d.get("id") for d in resolved],
                "remaining_errors": after, "regressions": regressions, "exposed_downstream_errors": exposed,
                "import_reach_evidence": import_reach, "declaration_reach_evidence": declaration_reach,
                "inherited_missing_chunk_ids": inherited_missing,
                "blocked_files": sorted(p for p in blocked if p),
                "reason": "checked repair with unrelated failures retained" if accepted else "no safely demonstrated repair progress",
                "qualification": "Provisional compiler progress, not final migration acceptance."}

    def require_project_check_receipts(self, state: 'dict', snapshot: 'dict') -> 'None':
        """Reject stale, incomplete, changed-command or unbound check evidence."""
        bump_project_checks = bump_planner
        required = bump_project_checks.normalize(state.get("required_project_checks", []))
        if required and (state.get("config", {}).get("lake_args") or snapshot.get("lake_args")):
            raise ValueError("exact required project checks cannot be combined with configured Lake options")
        if (snapshot.get("required_project_checks", []) != required
                or snapshot.get("project_check_revision", 0) != state.get("project_check_revision", 0)):
            raise ValueError("required project checks changed since verification")
        receipts = snapshot.get("project_checks", [])
        if not isinstance(receipts, list) or len(receipts) != len(required):
            raise ValueError("required project check receipts are incomplete")
        for command, receipt in zip(required, receipts):
            if (receipt.get("command") != command or type(receipt.get("returncode")) is not int
                    or receipt["returncode"] != 0 or receipt.get("before") != snapshot.get("source_identity")
                    or receipt.get("after") != snapshot.get("source_identity")
                    or receipt.get("config_revision") != snapshot.get("config_revision")
                    or not receipt.get("log_ref", {}).get("sha256")):
                raise ValueError("required project check receipt is stale or failed")

    def completion_report(self, state: 'dict', snapshot: 'dict | None' = None, verdict=None) -> 'dict':
        snapshot = snapshot or state.get("review", {}).get("snapshot") or {}
        review = state.get("review", {})
        verdict = verdict or review.get("verdict") or next(iter(reversed(review.get("verdicts", []))), None)
        accepted = state.get("phase") == "complete" or state.get("status") == "accepted"
        if accepted:
            content = {k: v for k, v in snapshot.items() if k != "sha256"}
            if not snapshot.get("passed") or snapshot.get("sha256") != self.digest(content):
                raise ValueError("accepted migration requires current passed machine evidence")
            self.require_project_check_receipts(state, snapshot)
            identity = snapshot.get("source_identity", {})
            builds = snapshot.get("builds", [])
            required = set(self._module_paths(snapshot.get("scope", {})).values())
            required.update(self._module_paths(snapshot.get("scope", {}), "default_modules").values())
            if (not identity or identity.get("sha256") != self.digest({k: value for k, value in identity.items() if k != "sha256"})
                    or identity.get("main_sha") != snapshot.get("main_sha")
                    or identity.get("scope") != snapshot.get("scope")
                    or not builds or not builds[0].get("fresh_project", {}).get("fresh")
                    or any(not item.get("passed") or not item.get("completed") or item.get("returncode") != 0
                           or not item.get("source_stable") or item.get("errors") for item in builds)
                    or not required <= set(snapshot.get("checked_files", []))
                    or not snapshot.get("hole_audit", {}).get("passed") or snapshot.get("hole_audit", {}).get("issues")
                    or not snapshot.get("patch_replay", {}).get("passed") or snapshot.get("issues")):
                raise ValueError("accepted migration lacks complete build, scope, source audit or patch evidence")
            if state.get("main_sha") and state["main_sha"] != snapshot.get("main_sha"):
                raise ValueError("accepted migration snapshot is not current main")
            if state.get("config") is not None and snapshot.get("config_revision") != state["config"].get("revision"):
                raise ValueError("accepted migration snapshot is not current configuration")
            if (not verdict or verdict.get("verdict") != "approved" or not verdict.get("author")
                    or not review.get("reviewer") or verdict["author"] != review["reviewer"]
                    or verdict.get("snapshot_id") != snapshot.get("snapshot_id")
                    or verdict.get("snapshot_sha256") != snapshot.get("sha256")
                    or verdict.get("reopen_task_ids") or verdict.get("reopen_tasks")):
                raise ValueError("accepted migration requires primary review bound to the identical snapshot")
        return {"schema_version": 1, "pipeline": "bump", "run_id": state.get("run_id"),
                "status": "accepted" if accepted else "incomplete", "phase": state.get("phase"),
                "project_changes": {"base_sha": state.get("base_sha", snapshot.get("base_sha")),
                    "main_sha": snapshot.get("main_sha", state.get("main_sha")), "scope": snapshot.get("scope", state.get("scope")),
                    "dependencies": deepcopy(state.get("dependencies", {})), "configuration": deepcopy(state.get("config", {})),
                    "builds": snapshot.get("builds", []), "project_checks": snapshot.get("project_checks", []), "hole_audit": snapshot.get("hole_audit", {}),
                    "patch_replay": snapshot.get("patch_replay", {}), "candidates": deepcopy(state.get("candidates", {})),
                    "critic": deepcopy(verdict), "issues": snapshot.get("issues", []),
                    "not_checked": ["cross-version semantic equivalence", "whole transitive axiom certification", "interactive UI behavior"]},
                "workflow_changes": deepcopy(state.get("workflow_changes", [])),
                "snapshot_id": snapshot.get("snapshot_id"), "snapshot_sha256": snapshot.get("sha256"),
                "qualification": "Compilation is machine evidence. Diff reasonableness is the primary's review judgment. Inherited holes are not newly proved."}

    def persist_report(self, paths, state: 'dict', snapshot=None, verdict=None, *, accepted=None) -> 'dict':
        """Check the Bump report status before the write."""
        report = self.completion_report(state, snapshot, verdict)
        if accepted is True and report["status"] != "accepted":
            raise ValueError("cannot persist accepted report for incomplete migration")
        return _workflow_core.store_report(paths, report, "bump")


bump_verification = Verification()


class Controller:
    """Assign repairs and check the result of the migration."""

    def __init__(self, paths, roster, *, max_attempts=5, agent_locks=None,
                 dependency_runs=None, ancestors=(), resume_checkpoint=False):
        self.paths, self.roster, self.max_attempts = paths, roster, max_attempts
        self.agent_locks = agent_locks if agent_locks is not None else {
            agent.name: asyncio.Lock() for agent in roster.agents}
        self.dependency_runs = dependency_runs if dependency_runs is not None else {}
        self.ancestors = ancestors
        self.resume_checkpoint = resume_checkpoint
        self.workers = {}
        self.helpers = {}
        self.capacity_cooldowns = {}
        self.initial_build = None
        self.build_cancel = Event()
        self.orphan_checks = set()
        self.diagnostics_queue = asyncio.Queue()
        # All agents repair; the configured primary takes the final review turn.
        self.writers = roster.agents

    def state(self):

        return bump_tasks.load(self.paths.forum)

    def capacity_cooling(self, author):
        return self.capacity_cooldowns.get(author, 0) > time.monotonic()

    def all_available_writers_cooling(self):
        available = [agent for agent in self.writers if agent.name not in self.workers and agent.name not in self.helpers
                     and not self.agent_locks[agent.name].locked()]
        return bool(available) and all(self.capacity_cooling(agent.name) for agent in available)

    def record_capacity(self, author, task_id):

        self.capacity_cooldowns[author] = time.monotonic() + bump_workflow._CAPACITY_COOLDOWN_SECONDS
        with bump_tasks.transaction(self.paths.forum) as state:
            bump_tasks._event(state, "provider_capacity", "controller", task_id=task_id,
                              worker=author, reason="Selected model is at capacity",
                              cooldown_seconds=bump_workflow._CAPACITY_COOLDOWN_SECONDS)

    def inventory(self, state=None):

        state = state or self.state()
        scope = state["config"].get("scope", {})
        selected = set(scope.get("selected_modules", {}).values())
        excluded = set(scope.get("excluded_files", {}))
        files = bump_setup.current_source_files(self.paths.project_root, scope.get("build_dir", ".lake/build"))
        inventory = bump_tasks.scan_sources(self.paths.project_root, files)
        for chunk in inventory["chunks"].values():
            if chunk["path"] in excluded and chunk["path"] not in selected:
                chunk.update(status="excluded", scope_excluded=True)
            elif chunk["path"] not in selected:
                chunk["scope_unclassified"] = True
        return inventory

    def discover_scope(self, root, config):

        return bump_setup.discover_scope(root, modules=config.get("modules", ()),
            project_scope=config.get("project_scope", "build"), lake_args=config.get("lake_args", ()))

    def refresh(self, result, *, authoritative_full_build=False):

        state = self.state()
        main_sha = bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD")
        identity = result.get("source_identity") or {}
        returncode = result.get("returncode")
        expected_commands = bump_verification.scope_build_commands(
            state["config"].get("scope", {}), state["config"].get("lake_args", ()))
        # A single default receipt remains sufficient when there are no extras.
        # Candidate/module-only builds must never stand in for the whole scope.
        builds = result.get("builds", [result])
        full_scope = (
            isinstance(builds, list) and len(builds) == len(expected_commands)
            and ("builds" not in result or result.get("commands") == expected_commands)
            and all(isinstance(item, dict)
                    and item.get("command") == command
                    and type(item.get("returncode")) is int and item["returncode"] >= 0
                    and item.get("source_stable") is True
                    and item.get("source_identity") == identity
                    for item, command in zip(builds, expected_commands)))
        # Only a finished full-scope build can resolve obsolete task blockers.
        # `completed` means `passed` in build results: declaration failures must
        # not prevent reconciliation. Streams/review aggregates opt out.
        authoritative_current_build = (
            authoritative_full_build
            and type(returncode) is int and returncode >= 0
            and result.get("source_stable") is True
            and result.get("config_revision") == state["config"]["revision"]
            and identity.get("main_sha") == main_sha == state["main_sha"]
            and identity.get("scope") == state["config"].get("scope", {})
            and identity.get("lake_args") == list(state["config"].get("lake_args", ()))
            and full_scope
        )
        inventory = self.inventory(state)
        # HEAD alone cannot detect an uncommitted import/configuration change
        # since the build. This hashes files only; do not probe Lean/Lake here.
        # An empty record opts into guarded declaration completion but supplies
        # no evidence. Do not fall back to checked_files from a rejected build.
        declaration_build = {}
        if (authoritative_current_build and identity.get("files") is not None
                and identity["files"] == bump_verification._files(
                    self.paths.project_root, state["config"].get("scope", {}).get("build_dir", ".lake/build"))):
            declaration_build = result
        bump_tasks.refresh(self.paths.forum, inventory, result.get("diagnostics", []),
                           main_sha=main_sha,
                           config_revision=state["config"]["revision"],
                           checked_files=result.get("checked_files", ()), complete=False,
                           reconcile_environment=authoritative_current_build,
                           declaration_build=declaration_build)
        with bump_tasks.transaction(self.paths.forum) as state:
            # Large compiler output belongs in artifacts, not duplicated task state.
            state["last_build"] = {key: value for key, value in result.items()
                                   if key not in {"output", "stdout", "stderr", "source_identity"}}
            if isinstance(result.get("builds"), list):
                state["last_build"]["builds"] = [
                    {key: value for key, value in item.items()
                     if key not in {"output", "stdout", "stderr", "source_identity"}}
                    for item in result["builds"] if isinstance(item, dict)]
            # Keep only compact, source-bound evidence; it can suppress a
            # redundant failing recheck, never establish successful repair.
            state["orphan_failure_receipt"] = None
            if declaration_build and returncode > 0:
                errors = [row for row in result.get("diagnostics", [])
                          if row.get("severity", "error") == "error"]
                state["orphan_failure_receipt"] = {
                    "source_identity": deepcopy(identity), "config_revision": state["config"]["revision"],
                    "commands": deepcopy(expected_commands), "returncode": returncode,
                    "attempted_files": deepcopy(result.get("attempted_files")),
                    "errors": [{"path": row.get("path"), "id": row.get("id")} for row in errors],
                    "unmapped": deepcopy(result.get("unmapped")), "log_ref": deepcopy(result.get("log_ref")),
                }
            for task in state["tasks"].values():
                if task["kind"] == "configuration" and not task["files"]:
                    task["files"] = [name for name in bump_workflow.CONFIG_FILES if (self.paths.project_root / name).exists()]
        return bool(declaration_build)

    async def build(self, *, modules=(), stream=False):

        state = self.state()
        loop = asyncio.get_running_loop()
        def on_output(channel, text):
            loop.call_soon_threadsafe(self.diagnostics_queue.put_nowait, (channel, text))
        def execute():
            with bump_workflow.bump_jobs.cancellation_scope(self.build_cancel):
                build = bump_verification.build if modules else bump_verification.build_scope
                return build(self.paths.project_root, **({"modules": modules} if modules else {}),
                    lake_args=state["config"].get("lake_args", ()), scope=state["config"].get("scope"),
                    on_output=on_output if stream else None)
        result = await self.checked_job(execute)
        return {**result, "config_revision": state["config"]["revision"]}

    async def checked_job(self, function, *args, **kwargs):
        """Run a Bump job and check for stop requests."""
        return await _workflow_core.checked_job(
            self, bump_workflow.bump_jobs, lambda: bump_workflow.stopped(self.paths), function, args, kwargs,
        )

    async def worker(self, agent, task_id, tree, profile, interrupt):
        state = self.state()
        prompt_root = Path(__file__).with_name("prompts")
        system = (prompt_root / "bump" / (profile.upper() + ".md")).read_text()
        if self.paths.unity_md.is_file():
            system += "\n\nProject-specific instructions:\n" + self.paths.unity_md.read_text()
        tools_prompt = prompt_root / "BUMP_WORKFLOW_TOOLS.md"
        if tools_prompt.exists():
            system += "\n\n" + tools_prompt.read_text()
        system += ("\nYou are " + agent.name + ". Team: " + ", ".join(a.name for a in self.roster.agents)
                   + ". Primary: " + self.roster.primary.name + ".")
        instruction = (f"Your task is {task_id}. Read bump_task and bump_brief, communicate useful findings, "
                       "and work only on leased files. Submit a repair or yield with a concrete blocker. "
                       "Do not run Unity internals, edit controller state, or invoke another pipeline.")
        previous = state["tasks"].get(task_id, {}).get("previous_worktrees", [])
        if previous:
            instruction += (" Earlier attempts are retained at " + ", ".join(previous) +
                            ". Inspect and recover relevant partial work into your leased files if useful.")
        if profile == "critic":
            instruction = "As primary, review the current snapshot and full migration diff; submit_migration_verdict."
        async with self.agent_locks[agent.name]:
            if profile == "repairing":
                base = state.get("tasks", {}).get(task_id, {}).get("base_main_sha")
                if base:
                    await bump_advisory_cache.seed(self.paths, tree, base, state["config"], interrupt)
                    from .forum.bump_workflow_server import _assistance_current
                    assignment = state["tasks"][task_id]
                    binding = {"task_id": task_id, "author": agent.name,
                               "task_revision": assignment.get("revision"), "attempt": assignment.get("attempts"),
                               "base_main_sha": base, "config_revision": assignment.get("config_revision")}
                    current = self.state()
                    if (not _assistance_current(current, binding)
                            or current["tasks"][task_id].get("worktree") != str(Path(tree).resolve())):
                        return None
                if interrupt.is_set() or bump_workflow.stopped(self.paths): return None
            env = bump_workflow.runtime_env(self.paths, agent.name, task_id, profile, state["config"],
                              session_token=uuid.uuid4().hex)
            options = {"own_process_group": True, "interrupt_event": interrupt, "mcp_profile": "bump",
                       "env_overrides": env, "log_context": {"command": "bump", "run_id": state["run_id"],
                       "phase": profile, "task_id": task_id, "role": profile}}
            result = await bump_workflow.spawn(agent, system, instruction, tree, bump_workflow.mcp_servers(self.paths, profile), **options)
            if profile == "critic" or bump_workflow.stopped(self.paths) or interrupt.is_set():
                return result
            assignment = state["tasks"].get(task_id)
            if not assignment:
                return result
            verified = self._submission_followup_needed(agent.name, task_id, tree, assignment)
            if not verified:
                return result
            # The prior spawn has completed its process cleanup. A single new
            # turn keeps the same leased tree and logical attempt, and asks the
            # worker—not the controller—to decide whether to submit or yield.

            with bump_tasks.transaction(self.paths.forum) as current:
                task = current["tasks"].get(task_id, {})
                if (bump_workflow.stopped(self.paths) or interrupt.is_set() or task.get("owner") != agent.name
                        or task.get("status") != "running" or task.get("yield_requested")
                        or task.get("revision") != verified.get("revision")
                        or task.get("base_main_sha") != assignment.get("base_main_sha")
                        or task.get("worktree") != str(Path(tree).resolve())
                        or task.get("config_revision") != assignment.get("config_revision")
                        or task.get("config_revision") != current["config"]["revision"]
                        or any(row.get("status") == "pending" for row in current.get("config_requests", {}).values())
                        or any(current["leases"].get(path, {}).get("task_id") != task_id
                               or current["leases"].get(path, {}).get("author") != agent.name
                               or current["leases"].get(path, {}).get("task_revision") != task.get("revision")
                               for path in task.get("files", []))
                        or any(c.get("task_id") == task_id and c.get("task_revision") == task.get("revision")
                               for c in current["candidates"].values())):
                    return result
                bump_tasks._event(current, "submission_followup", "controller", task_id=task_id,
                                  worker=agent.name, worktree=str(tree))
            if bump_workflow.stopped(self.paths) or interrupt.is_set():
                return result
            instruction = (f"Your task {task_id} still has leased source edits and no submitted candidate. "
                           "Inspect the retained private worktree. Call submit_repair and report its returned "
                           "candidate_id, or call yield_task with a concrete blocker. Do not claim a submission "
                           "unless the tool returns a candidate_id.")
            followup_options = {**options, "env_overrides": {**env, "UNITY_BUMP_WORKER_SESSION": uuid.uuid4().hex}}
            return await bump_workflow.spawn(agent, system, instruction, tree, bump_workflow.mcp_servers(self.paths, profile), **followup_options)

    def _submission_followup_needed(self, author, task_id, tree, assignment):
        """Only a still-owned, unchanged assignment with leased source edits qualifies."""
        current = self.state()
        task = current["tasks"].get(task_id, {})
        if (task.get("owner") != author or task.get("status") != "running" or task.get("yield_requested")
                or type(task.get("revision")) is not int or type(assignment.get("revision")) is not int
                or task["revision"] < assignment["revision"]
                or task.get("base_main_sha") != assignment.get("base_main_sha")
                or task.get("config_revision") != assignment.get("config_revision")
                or task.get("config_revision") != current["config"]["revision"]
                or any(row.get("status") == "pending" for row in current.get("config_requests", {}).values())
                or task.get("worktree") != str(Path(tree).resolve())
                or any(current["leases"].get(path, {}).get("task_id") != task_id
                       or current["leases"].get(path, {}).get("author") != author
                       or current["leases"].get(path, {}).get("task_revision") != task["revision"]
                       for path in task.get("files", []))
                or any(c.get("task_id") == task_id and c.get("task_revision") == task.get("revision")
                       for c in current["candidates"].values())):
            return False
        sources = {p for p in task.get("files", []) if p.endswith(".lean") and Path(p).name not in bump_workflow.CONFIG_FILES
                   and current["leases"].get(p, {}).get("task_id") == task_id
                   and current["leases"].get(p, {}).get("author") == author}
        if not sources or not task.get("base_main_sha"):
            return False
        changed = set()
        commands = [("diff", "--name-only", "--no-renames", "-z", task["base_main_sha"], "HEAD"),
                    ("diff", "--name-only", "--no-renames", "-z", "HEAD"),
                    ("diff", "--cached", "--name-only", "--no-renames", "-z"),
                    ("ls-files", "--others", "--exclude-standard", "-z")]
        for command in commands:
            result = bump_workflow.git(tree, *command, check=False)
            if result.returncode:
                return False
            changed.update(filter(None, result.stdout.split("\0")))
        return task if sources & changed else False

    @staticmethod
    def yield_handoff_from(state, task):
        """Recover an unfulfilled explicit yield, including old checkpoints."""
        if task.get("yield_handoff_from"):
            return task["yield_handoff_from"]
        actor = None
        for event in reversed(state.get("events", [])):
            if event.get("task_id") != task["task_id"]:
                continue
            kind, author = event.get("kind"), event.get("author")
            if kind in {"candidate_submitted", "declaration_resolved", "orphan_revalidated"}:
                break
            if kind in {"claim", "release"}:
                if actor is not None and actor != author:
                    break
                actor = author
                if kind == "release" and event.get("previous_yield"):
                    return author
            elif kind == "yield" and actor == author:
                return author
        return None

    @staticmethod
    def continuation_author(state, task):
        """Prefer the last merged contributor only until another task attempt."""
        if task.get("kind") not in {"repair", "command"}:
            return None
        candidates = [row for row in state.get("candidates", {}).values()
                      if row.get("task_id") == task.get("task_id")]
        if not candidates:
            return None
        latest = max(candidates, key=lambda row: (str(row.get("submitted") or ""),
                                                   str(row.get("candidate_id") or "")))
        if latest.get("status") != "merged" or not latest.get("author"):
            return None
        for event in reversed(state.get("events", [])):
            if event.get("task_id") != task["task_id"]:
                continue
            kind = event.get("kind")
            if kind == "candidate_submitted":
                return latest["author"] if event.get("candidate_id") == latest.get("candidate_id") else None
            if kind in {"claim", "yield"}:
                return None
            if kind == "release" and (event.get("author") != latest["author"]
                                       or event.get("reason") != "Recovered integrated repair"
                                       or event.get("previous_yield")):
                return None
        return None  # No submission event to bind the saved candidate to its attempt.

    @staticmethod
    def handoff_preference(state, task, writers):
        """Choose the least recently assigned eligible writer for this task."""
        last_claim = {event.get("author"): index
                      for index, event in enumerate(state.get("events", []))
                      if event.get("kind") == "claim" and event.get("task_id") == task["task_id"]}
        return min(writers, key=lambda writer: last_claim.get(writer.name, -1)).name

    def writer_eligible(self, state, item, agent, *, free_helper=None):
        """Apply the same dispatch rules when considering helper preemption."""

        helpers = set(self.helpers) - ({free_helper} if free_helper else set())
        if (bump_workflow.stopped(self.paths) or any(r.get("status") == "pending" for r in state.get("config_requests", {}).values())
                or agent.name in self.workers or agent.name in helpers
                or (agent.name != free_helper and self.agent_locks[agent.name].locked())
                or self.capacity_cooling(agent.name)):
            return False
        configuration = item.get("kind") in {"configuration", "dependency", "scope_review"}
        configuration_pending = any(t["kind"] in {"configuration", "dependency", "scope_review"}
                                    and t["status"] not in {"complete", "grouped", "retired", "awaiting_checks"}
                                    for t in state["tasks"].values())
        if ((configuration and not item.get("files"))
                or (configuration_pending and (not configuration or self.workers))
                or item.get("status") not in {"pending", "needs_repair", "ready"}
                or bump_tasks.orphaned_repair(item, state["chunks"])):
            return False
        if item.get("kind") == "command" and any(
                not (self.paths.project_root / path).is_file() for path in item.get("files", [])):
            return False
        yielded_by = self.yield_handoff_from(state, item)
        if not yielded_by:
            preferred = self.continuation_author(state, item)
            if (preferred and preferred != agent.name and any(w.name == preferred for w in self.writers)
                    and preferred not in self.workers and preferred not in helpers
                    and not self.capacity_cooling(preferred)
                    and (preferred == free_helper or not self.agent_locks[preferred].locked())):
                return False
        else:
            others = [other for other in self.writers if other.name != yielded_by]
            idle = [other for other in others if other.name not in self.workers and other.name not in helpers
                    and (other.name == free_helper or not self.agent_locks[other.name].locked())
                    and not self.capacity_cooling(other.name)]
            if idle and agent.name != self.handoff_preference(state, item, idle): return False
            if agent.name == yielded_by and not idle and any(other.name in self.workers for other in others):
                return False
        return all(state["tasks"].get(key, {}).get("status") in {"complete", "clean", "merged"}
                   for key in item.get("dependencies", []))

    def reconcile_renamed_import_dependencies(self):
        """Unblock destination repair without completing the old import obligation."""

        state = self.state()
        if bump_workflow.stopped(self.paths) or any(r.get("status") == "pending"
                                      for r in state.get("config_requests", {}).values()):
            return
        candidates = []
        for tid, task in state["tasks"].items():
            if (task.get("status") != "pending" or task.get("owner")
                    or task.get("kind") not in {"repair", "command"}
                    or task.get("dependency_basis") != "current transitive project imports and conservative source-command order"
                    or any(task.get(k) for k in ("audit_feedback", "critic_feedback", "review_snapshot_id", "grouped_review_feedback"))
                    or len(task.get("files", [])) != 1 or not task.get("chunk_ids")):
                continue
            destination = task["files"][0]
            if any(cid not in state["chunks"] or state["chunks"][cid].get("path") != destination
                   or state["chunks"][cid].get("after_exit") or state["chunks"][cid].get("scope_excluded")
                   or state["chunks"][cid].get("status") == "excluded" for cid in task["chunk_ids"]):
                continue
            diagnostics = task.get("diagnostics", [])
            if (not diagnostics or any(d.get("path") != destination or d.get("kind") not in {"import", "declaration"}
                                       or d.get("severity", "error") != "error" for d in diagnostics)):
                continue
            if any(d.get("kind") == "declaration" and (type(d.get("line")) is not int or not any(
                    type(state["chunks"][cid].get("start_line")) is int
                    and type(state["chunks"][cid].get("end_line")) is int
                    and state["chunks"][cid]["start_line"] <= d["line"] <= state["chunks"][cid]["end_line"]
                    for cid in task["chunk_ids"])) for d in diagnostics):
                continue
            for dep in task.get("dependencies", []):
                prior = state["tasks"].get(dep, {})
                if (prior.get("kind") != "command" or destination not in prior.get("files", [])
                        or len(prior.get("files", [])) < 2 or prior.get("chunk_ids") or prior.get("owner")
                        or prior.get("status") not in {"pending", "ready", "needs_repair", "blocked"}
                        or any(prior.get(k) for k in ("audit_feedback", "critic_feedback", "review_snapshot_id", "grouped_review_feedback"))):
                    continue
                if any(lease.get("task_id") in {tid, dep} or path in set(task["files"]) | set(prior.get("files", []))
                       for path, lease in state["leases"].items()):
                    continue
                if any(c.get("task_id") in {tid, dep} and c.get("status") in {"submitted", "merging"}
                       for c in state["candidates"].values()):
                    continue
                aliases = bump_workflow.accepted_rename_paths(self.paths.project_root, state, prior)
                missing, destinations = set(aliases), {item["path"] for item in aliases.values()}
                diagnostics = prior.get("diagnostics", [])
                if (not aliases or destinations != {destination}
                        or set(prior.get("files", [])) != missing | destinations or not diagnostics
                        or any(d.get("path") not in missing or d.get("kind") != "import"
                               or d.get("severity", "error") != "error" for d in diagnostics)):
                    continue
                candidates.append((tid, dep, aliases))
        if not candidates or bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD") != state["main_sha"]:
            return
        status = bump_workflow.git(self.paths.project_root, "status", "--porcelain", "--untracked-files=all", check=False)
        if status.returncode or status.stdout.strip():
            return
        try:
            # Match integration's merge-lock -> Forum transaction ordering so
            # the final Git evidence remains current until the edge is updated.
            with bump_workflow.merge_lock(self.paths):
                with bump_tasks.transaction(self.paths.forum, expected_revision=state["revision"]) as current:
                    status = bump_workflow.git(self.paths.project_root, "status", "--porcelain", "--untracked-files=all", check=False)
                    if (bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD") != state["main_sha"]
                            or status.returncode or status.stdout.strip()):
                        raise ValueError("stale rename scheduling evidence")
                    for tid, dep, aliases in candidates:
                        if bump_workflow.accepted_rename_paths(self.paths.project_root, current, current["tasks"][dep]) != aliases:
                            raise ValueError("stale rename scheduling evidence")
                        task = current["tasks"][tid]
                        task["dependencies"].remove(dep)
                        bump_tasks._event(current, "renamed_import_dependency_reconciled", "controller",
                                          task_id=tid, predecessor_task_id=dep, aliases=deepcopy(aliases),
                                          main_sha=state["main_sha"], config_revision=state["config"]["revision"],
                                          qualification="Scheduling only; the prior import obligation remains pending.")
        except ValueError as exc:
            if str(exc) not in {"stale state revision", "stale rename scheduling evidence"}: raise

    def launch_ready(self):

        if bump_workflow.stopped(self.paths):
            return
        self.reconcile_renamed_import_dependencies()
        state = self.state()
        # A retained request must be reconciled before dispatch, including while
        # the initial build streams diagnostics after a restart. Otherwise a
        # writer can spend an attempt only to be stopped for that request.
        if any(row.get("status") == "pending" for row in state.get("config_requests", {}).values()):
            return
        for agent in self.writers:
            if (agent.name in self.workers or agent.name in self.helpers or self.agent_locks[agent.name].locked()
                    or self.capacity_cooling(agent.name)):
                continue
            ready = sorted(state["tasks"].values(), key=lambda row: (
                row.get("kind") not in {"configuration", "dependency", "imports"}, row["task_id"]))
            for item in ready:
                if not self.writer_eligible(state, item, agent):
                    continue
                try:
                    assignment = bump_tasks.claim(self.paths.forum, agent.name, item["task_id"],
                                                  max_attempts=self.max_attempts)
                except ValueError:
                    continue
                if assignment.get("status") in {"conflict", "blocked", "exhausted"}:
                    continue
                tree = bump_workflow.task_worktree(self.paths, agent.name, item["task_id"])
                bump_tasks.configure_assignment(self.paths.forum, agent.name, item["task_id"],
                                                str(tree), state["main_sha"])
                profile = "preparing" if item.get("kind") in {"configuration", "dependency", "scope_review"} else "repairing"
                interrupt = asyncio.Event()
                task = asyncio.create_task(self.worker(agent, item["task_id"], tree, profile, interrupt))
                self.workers[agent.name] = {"task": task, "interrupt": interrupt, "task_id": item["task_id"],
                                           "tree": tree, "agent": agent}
                state = self.state()
                break

    async def assistance_worker(self, agent, request, tree, interrupt):
        """A helper has no source lease or candidate authority."""
        state = self.state()
        system = (Path(__file__).with_name("prompts") / "bump" / "ASSISTING.md").read_text()
        if self.paths.unity_md.is_file():
            system += "\n\nProject-specific instructions:\n" + self.paths.unity_md.read_text()
        system += ("\nYou are " + agent.name + ". Team: " + ", ".join(a.name for a in self.roster.agents)
                   + ". Primary: " + self.roster.primary.name + ".")
        instruction = (f"Help with request {request['event_id']} for task {request['task_id']}. "
                       f"Question and supplied context: {request['content']}\n"
                       "Read the task and its context, investigate in your private checkout, and call "
                       "answer_assistance with actionable findings and evidence. Do not claim a repair.")
        async with self.agent_locks[agent.name]:

            await bump_advisory_cache.seed(self.paths, tree, request["base_main_sha"], state["config"], interrupt)
            from .forum.bump_workflow_server import _assistance_current
            if interrupt.is_set() or bump_workflow.stopped(self.paths) or not _assistance_current(self.state(), request): return None
            env = bump_workflow.runtime_env(self.paths, agent.name, request["task_id"], "assisting", state["config"],
                              session_token=uuid.uuid4().hex)
            env["UNITY_BUMP_ASSISTANCE_REQUEST"] = request["event_id"]
            servers = bump_workflow.mcp_servers(self.paths, "assisting")
            servers = {name: servers[name] for name in ("unity-forum", "lean-lsp")}
            return await bump_workflow.spawn(agent, system, instruction, tree, servers,
                own_process_group=True, interrupt_event=interrupt, mcp_profile="bump", env_overrides=env,
                log_context={"command": "bump", "run_id": state["run_id"], "phase": "assisting",
                             "task_id": request["task_id"], "role": "assisting"})

    def launch_assistance(self):

        from .forum.bump_workflow_server import _assistance_current
        if bump_workflow.stopped(self.paths): return
        state = self.state()
        if any(t.get("kind") in {"configuration", "dependency", "scope_review"}
               and t.get("status") not in {"complete", "grouped", "retired", "awaiting_checks"} for t in state["tasks"].values()):
            return
        requests = [e for e in state["events"] if e.get("kind") == "assistance_request"]
        started = {e.get("request_id") for e in state["events"] if e.get("kind") == "assistance_started"}
        for request in requests:
            if request["event_id"] in started or not _assistance_current(state, request): continue
            owner = next((a for a in self.roster.agents if a.name == request["author"]), None)
            available = [a for a in self.roster.agents if a.name != request["author"]
                         and a.name not in self.workers and a.name not in self.helpers
                         and not self.agent_locks[a.name].locked() and not self.capacity_cooling(a.name)]
            if not available: continue
            available.sort(key=lambda a: (getattr(a, "model", None) == getattr(owner, "model", None), a.name))
            agent = available[0]
            with bump_tasks.transaction(self.paths.forum) as current:
                if (not _assistance_current(current, request) or any(e.get("kind") == "assistance_started"
                        and e.get("request_id") == request["event_id"] for e in current["events"])):
                    continue
                bump_tasks._event(current, "assistance_started", "controller", task_id=request["task_id"],
                                  request_id=request["event_id"], helper=agent.name,
                                  deadline_at=time.time() + bump_workflow._ASSISTANCE_SECONDS)
            started.add(request["event_id"])
            try:
                base = request["base_main_sha"]
                if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40,64}", base):
                    raise ValueError("invalid assistance base commit")
                if bump_workflow.git(self.paths.project_root, "rev-parse", "--verify", base + "^{commit}") != base:
                    raise ValueError("assistance base commit unavailable")
                safe = re.sub(r"[^A-Za-z0-9_-]", "_", agent.name)
                tree = bump_workflow.bump_worktree.create_worktree(safe + "-help-" + uuid.uuid4().hex[:12],
                                                   self.paths.project_root, base=base)
                bump_workflow.bump_worktree.symlink_lake_cache(tree, self.paths.project_root)
            except (ValueError, OSError) as exc:
                with bump_tasks.transaction(self.paths.forum) as current:
                    bump_tasks._event(current, "assistance_finished", "controller", task_id=request["task_id"],
                                      request_id=request["event_id"], helper=agent.name, reason=str(exc))
                continue
            interrupt = asyncio.Event()
            task = asyncio.create_task(self.assistance_worker(agent, request, tree, interrupt))
            self.helpers[agent.name] = {"task": task, "interrupt": interrupt, "request": request,
                                        "deadline": time.monotonic() + bump_workflow._ASSISTANCE_SECONDS}

    async def reconcile_helpers(self, *, drain=False, preempt=False):

        from .forum.bump_workflow_server import _assistance_current
        state = self.state()
        # Check dispatch and claim rules as if this one helper had finished.
        preempt_author = None
        if preempt:
            for agent in self.writers:
                if agent.name not in self.helpers or self.helpers[agent.name]["task"].done(): continue
                for item in state["tasks"].values():
                    try:
                        for path in item.get("files", []): bump_tasks.relative_path(path)
                    except ValueError:
                        continue
                    if (self.writer_eligible(state, item, agent, free_helper=agent.name)
                            and item.get("status") == "pending" and item.get("owner") is None
                            and item.get("attempts", 0) < self.max_attempts
                            and all(state.get("chunk_attempts", {}).get(c, 0) < self.max_attempts
                                    for c in item.get("chunk_ids", []))
                            and not any(p in state["leases"] for p in item.get("files", []))
                            and all(state["tasks"].get(d, {}).get("status") == "complete"
                                    for d in item.get("dependencies", []))):
                        preempt_author = agent.name
                        break
                if preempt_author: break
        for author, record in list(self.helpers.items()):
            task, request = record["task"], record["request"]
            should_preempt = author == preempt_author
            if not task.done() and (drain or bump_workflow.stopped(self.paths) or not _assistance_current(state, request)
                                    or time.monotonic() >= record["deadline"] or should_preempt):
                with bump_tasks.transaction(self.paths.forum) as current:
                    bump_tasks._event(current, "assistance_stopping", "controller", task_id=request["task_id"],
                                      request_id=request["event_id"], helper=author)
                await bump_workflow.stop_worker(task, record["interrupt"])
            if not task.done(): continue
            error = task.exception() if not task.cancelled() else None
            if isinstance(error, bump_workflow.SpawnCleanupError): raise error
            if isinstance(error, bump_workflow.BumpProviderCapacityError): self.record_capacity(author, request["task_id"])
            with bump_tasks.transaction(self.paths.forum) as current:
                bump_tasks._event(current, "assistance_finished", "controller", task_id=request["task_id"],
                                  request_id=request["event_id"], helper=author,
                                  reason=type(error).__name__ if error else "finished or stopped")
            self.helpers.pop(author)

    async def recheck_orphaned_repairs(self):
        """Recheck deleted compiler ranges without spending a model attempt."""

        state = self.state()
        scope = state["config"].get("scope", {})
        selected = scope.get("selected_modules", {})
        for tid, task in sorted(state["tasks"].items()):
            if task.get("status") not in {"pending", "ready", "needs_repair", "blocked"}:
                continue
            aliases = bump_workflow.accepted_rename_paths(self.paths.project_root, state, task)
            renamed = bool(aliases)
            if ((not renamed and not bump_tasks.orphaned_repair(task, state["chunks"])) or task.get("owner")
                    or task.get("status") not in {"pending", "ready", "needs_repair", "blocked"}
                    or any(task.get(key) for key in ("audit_feedback", "critic_feedback", "review_snapshot_id", "grouped_review_feedback"))
                    or not task.get("diagnostics") or any(d.get("kind") not in {None, "declaration", "import"}
                            or d.get("severity", "error") != "error" or d.get("path") not in task["files"]
                            for d in task["diagnostics"])
                    or any(state["tasks"].get(dep, {}).get("status") not in {"complete", "clean", "merged"}
                           for dep in task.get("dependencies", []))
                    or any(lease.get("task_id") == tid or path in task["files"] for path, lease in state["leases"].items())
                    or any(c.get("task_id") == tid and c.get("status") in {"submitted", "merging"}
                           for c in state["candidates"].values())):
                continue
            files = {aliases.get(path, {}).get("path", path) for path in task["files"]}
            modules = sorted(name for name, path in selected.items() if path in files)
            if not files or {selected[name] for name in modules} != files:
                continue
            try:
                scanned = bump_tasks.scan_sources(self.paths.project_root, sorted(files))
            except (OSError, ValueError):
                continue
            if not renamed and any(cid in scanned["chunks"] for cid in task["chunk_ids"]):
                continue  # An incomplete inventory is not evidence of removal.
            source_hashes = {path: row["sha256"] for path, row in scanned["files"].items()}
            receipt = state.get("orphan_failure_receipt") or {}
            evidence = receipt.get("source_identity") or {}
            attempted, errors = receipt.get("attempted_files"), receipt.get("errors")
            if (type(receipt.get("returncode")) is int and receipt["returncode"] > 0
                    and receipt.get("config_revision") == state["config"]["revision"]
                    and receipt.get("commands") == bump_verification.scope_build_commands(
                        scope, state["config"].get("lake_args", ()))
                    and evidence.get("main_sha") == state["main_sha"]
                    and bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD") == state["main_sha"]
                    and evidence.get("scope") == scope
                    and evidence.get("lake_args") == list(state["config"].get("lake_args", ()))
                    and evidence.get("files") == bump_verification._files(
                        self.paths.project_root, scope.get("build_dir", ".lake/build"))
                    and all(evidence.get("files", {}).get(path) == digest for path, digest in source_hashes.items())
                    and isinstance(attempted, list) and files <= set(attempted)
                    and isinstance(errors, list) and errors and all(isinstance(row, dict) and row.get("path") for row in errors)
                    and files <= {row["path"] for row in errors}
                    and receipt.get("unmapped") == []):
                continue
            key = (tuple(sorted(files)), state["main_sha"], state["config"]["revision"], tuple(sorted(source_hashes.items())))
            if renamed:
                key = ("renamed_command", tid, bump_tasks.digest(aliases), *key)
            if key in self.orphan_checks:
                continue
            self.orphan_checks.add(key)
            result = await self.build(modules=modules)
            current = self.state()
            identity = result.get("source_identity") or {}
            command = ["lake", *state["config"].get("lake_args", ()), "--rehash", "build", *["+" + m for m in modules]]
            stable = (type(result.get("returncode")) is int and result["returncode"] >= 0
                      and result.get("source_stable") is True and result.get("config_revision") == state["config"]["revision"]
                      and result.get("command") == command and current["main_sha"] == state["main_sha"]
                      and current["config"]["revision"] == state["config"]["revision"]
                      and identity.get("main_sha") == state["main_sha"]
                      and identity.get("scope") == scope and identity.get("lake_args") == list(state["config"].get("lake_args", ()))
                      and identity.get("files") == bump_verification._files(self.paths.project_root, scope.get("build_dir", ".lake/build"))
                      and all(identity.get("files", {}).get(path) == digest for path, digest in source_hashes.items()))
            if not stable:
                return True
            errors = [row for row in result.get("diagnostics", []) if row.get("severity", "error") == "error"]
            if (not result.get("unmapped") and files <= set(result.get("checked_files", []))
                    and not any(row.get("path") in files or not row.get("path") for row in errors)):
                with bump_tasks.transaction(self.paths.forum) as fresh:
                    if fresh["main_sha"] == state["main_sha"] and fresh["config"]["revision"] == state["config"]["revision"]:
                        if renamed:
                            target = fresh["tasks"].get(tid)
                            provenance_unchanged = all(
                                fresh["candidates"].get(item["candidate_id"]) == state["candidates"].get(item["candidate_id"])
                                and fresh["tasks"].get(state["candidates"][item["candidate_id"]]["task_id"])
                                    == state["tasks"].get(state["candidates"][item["candidate_id"]]["task_id"])
                                for item in aliases.values())
                            if (target == task and provenance_unchanged
                                    and not any(lease.get("task_id") == tid or path in task["files"]
                                    for path, lease in fresh["leases"].items())
                                    and not any(c.get("task_id") == tid and c.get("status") in {"submitted", "merging"}
                                                for c in fresh["candidates"].values())):
                                target["status"] = "complete"
                                bump_tasks._event(fresh, "renamed_command_revalidated", "controller", task_id=tid,
                                    main_sha=state["main_sha"], config_revision=state["config"]["revision"],
                                    aliases=deepcopy(aliases), diagnostics=deepcopy(task["diagnostics"]),
                                    modules=modules, source_sha256=source_hashes, log_ref=deepcopy(result.get("log_ref")))
                        for target_id, target in fresh["tasks"].items():
                            if (set(target.get("files", [])) != files or target.get("owner")
                                    or target.get("status") not in {"pending", "ready", "needs_repair", "blocked"}
                                    or not bump_tasks.orphaned_repair(target, fresh["chunks"])
                                    or any(cid in scanned["chunks"] for cid in target["chunk_ids"])
                                    or any(target.get(k) for k in ("audit_feedback", "critic_feedback", "review_snapshot_id", "grouped_review_feedback"))
                                    or not target.get("diagnostics") or any(d.get("kind") not in {None, "declaration", "import"}
                                         or d.get("severity", "error") != "error" or d.get("path") not in files
                                         for d in target["diagnostics"])
                                    or any(lease.get("task_id") == target_id or path in files for path, lease in fresh["leases"].items())
                                    or any(c.get("task_id") == target_id and c.get("status") in {"submitted", "merging"}
                                           for c in fresh["candidates"].values())):
                                continue
                            resolved = [d.get("id") or "diagnostic-" + bump_tasks.digest(d)[:20] for d in target["diagnostics"]]
                            target.update(status="complete", diagnostics=[])
                            bump_tasks._event(fresh, "orphan_revalidated", "controller", task_id=target_id,
                                              main_sha=state["main_sha"], config_revision=state["config"]["revision"],
                                              modules=modules, source_sha256=source_hashes,
                                              resolved_diagnostic_ids=resolved, log_ref=deepcopy(result.get("log_ref")))
                # Another same-file orphan may still be owned; let it receive
                # a fresh check after its lease closes instead of stranding it.
                self.orphan_checks.discard(key)
            else:
                with bump_tasks.transaction(self.paths.forum) as fresh:
                    if fresh["main_sha"] == state["main_sha"] and fresh["config"]["revision"] == state["config"]["revision"]:
                        bump_tasks._event(fresh, "orphan_recheck_incomplete", "controller", task_id=tid,
                                          main_sha=state["main_sha"], config_revision=state["config"]["revision"],
                                          modules=modules, source_sha256=source_hashes,
                                          returncode=result["returncode"], log_ref=deepcopy(result.get("log_ref")))
                if result.get("diagnostics"):
                    # Keep unrelated whole-build diagnostics; add exact targeted
                    # errors so newly exposed declarations become ordinary tasks.
                    rows = list(current.get("diagnostics", []))
                    seen = {bump_tasks.digest(row) for row in rows}
                    rows.extend(row for row in result["diagnostics"] if bump_tasks.digest(row) not in seen)
                    bump_tasks.refresh(self.paths.forum, self.inventory(current), rows,
                        main_sha=current["main_sha"], config_revision=current["config"]["revision"], declaration_build={})
            return True
        return False

    async def reap_workers(self):

        for author, record in list(self.workers.items()):
            task = record["task"]
            if not task.done():
                continue
            error = task.exception() if not task.cancelled() else None
            if isinstance(error, bump_workflow.SpawnCleanupError):
                raise error
            if isinstance(error, bump_workflow.BumpProviderCapacityError):
                self.record_capacity(author, record["task_id"])
            state = self.state()
            pending = any(row["task_id"] == record["task_id"] and row.get("status") in {"submitted", "merging"}
                          for row in state["candidates"].values())
            if not pending:
                bump_tasks.release(self.paths.forum, author, record["task_id"],
                    "Worker failed: " + type(error).__name__ if error else "Worker ended without a submitted repair", closed=True)
            self.workers.pop(author)

    @staticmethod
    def configuration_handoff_deferred(state, request):
        parent = state["tasks"].get(request.get("task_id"))
        if not parent or parent.get("kind") not in {"configuration", "dependency", "scope_review"}:
            return False
        return (bool(parent.get("owner")) or parent.get("status") in {"submitted", "merging"}
                or any(c.get("task_id") == parent["task_id"] and c.get("status") in {"submitted", "merging"}
                       for c in state["candidates"].values()))

    def reconcile_configuration_handoffs(self):
        """Fold queued configuration extensions into their original assignment.

        Also repairs scheduled child tasks from older checkpoints. Leases and
        submitted candidates must finish before an assignment can be changed.
        """

        with bump_tasks.transaction(self.paths.forum) as state:
            for request in state.get("config_requests", {}).values():
                if request.get("status") not in {"pending", "scheduled"}:
                    continue
                if request.get("scheduled_task_id") == request.get("task_id"):
                    continue
                # Existing first-generation assignments are independent work;
                # only fold extensions made by a configuration assignment.
                if (request.get("status") == "scheduled"
                        and request.get("task_id") not in state["config_requests"]):
                    continue
                parent = state["tasks"].get(request.get("task_id"))
                child = state["tasks"].get(request["request_id"])
                if (not parent or parent.get("kind") not in {"configuration", "dependency", "scope_review"}
                        or parent.get("owner") or parent.get("status") in {"complete", "grouped", "retired", "submitted", "merging"}
                        or any(c.get("task_id") == parent["task_id"] and c.get("status") in {"submitted", "merging"}
                               for c in state["candidates"].values())
                        or (child and (child.get("owner") or child.get("status") not in {"pending", "ready", "needs_repair"}))):
                    continue
                old_options = parent.get("requested_config", {})
                incoming = request.get("requested_config", {})
                old_renames = old_options.get("module_renames", {})
                new_renames = incoming.get("module_renames", {})
                eligible = set(state["config"].get("modules", [])) & set(
                    state["config"].get("scope", {}).get("selected_modules", {}))
                retained = {old: new for old, new in old_renames.items() if old in eligible}
                invalid = set(old_renames) - eligible
                correction = (bool(invalid) and "module_renames" in incoming
                              and all(new_renames.get(old) == new for old, new in retained.items()))
                base_renames = retained if correction else old_renames
                combined = {**base_renames, **new_renames}
                conflict = (bool(set(new_renames) - eligible)
                            or (bool(invalid) and "module_renames" in incoming and not correction)
                            or any(old in old_renames and old_renames[old] != new
                                for old, new in new_renames.items())
                            or len(set(combined.values())) != len(combined)
                            or bool(set(combined) & set(combined.values())))
                if conflict:
                    request.update(status="rejected", rejection_reason="Conflicting or chained module renames")
                    if child:
                        child.update(status="grouped", grouped_into=parent["task_id"])
                        for other in state["tasks"].values():
                            if child["task_id"] in other.get("dependencies", []):
                                other["dependencies"] = sorted((set(other["dependencies"]) - {child["task_id"]}) |
                                                               ({parent["task_id"]} if other is not parent else set()))
                    bump_tasks._event(state, "configuration_handoff_rejected", "controller",
                                      request_id=request["request_id"], task_id=parent["task_id"],
                                      reason=request["rejection_reason"])
                    continue
                options = {**old_options, **incoming}
                if "modules" in old_options and "modules" in options:
                    options["modules"] = sorted(set(old_options["modules"]) | set(options["modules"]))
                if "module_renames" in old_options or "module_renames" in incoming:
                    options["module_renames"] = combined
                if old_options.get("project_scope") == "all":
                    options["project_scope"] = "all"
                files = sorted(set(parent["files"]) | set(request.get("files", [])) |
                               set(child.get("files", []) if child else []))
                # Only newly covered files, modules, or rename pairs earn a new
                # retry budget. Reversible option changes cannot replenish it.
                extension = (bool(set(files) - set(parent["files"]))
                             or bool(set(options.get("modules", [])) -
                                     (set(old_options.get("modules", [])) | set(state["config"].get("modules", []))))
                             or bool(set(combined.items()) - set(old_renames.items())))
                changed = files != parent["files"] or options != old_options
                parent.update(files=files, requested_config=options,
                              reason=request["reason"], proposed_changes=request["proposed_changes"])
                if changed:
                    parent["revision"] += 1
                if extension:
                    parent["attempts"] = 0
                if correction:
                    bump_tasks._event(state, "configuration_rename_corrected", "controller",
                                      task_id=parent["task_id"], request_id=request["request_id"],
                                      original_renames=deepcopy(old_renames), corrected_renames=deepcopy(combined),
                                      reason=request["reason"], proposed_changes=request["proposed_changes"])
                if child:
                    child.update(status="grouped", grouped_into=parent["task_id"])
                    for other in state["tasks"].values():
                        if child["task_id"] in other.get("dependencies", []):
                            other["dependencies"] = sorted((set(other["dependencies"]) - {child["task_id"]}) |
                                                           ({parent["task_id"]} if other is not parent else set()))
                request["status"] = "scheduled"
                request["scheduled_task_id"] = parent["task_id"]
                bump_tasks._event(state, "configuration_handoff", "controller", request_id=request["request_id"],
                                  task_id=parent["task_id"], changed=changed, extension=extension)

    async def handle_requests(self):
        """Configuration work gets an exclusive writer and a drained environment."""

        await self.reconcile_helpers()
        state = self.state()
        requests = [r for r in state.get("config_requests", {}).values() if r["status"] == "pending"]
        for author, record in list(self.workers.items()):
            task = state["tasks"][record["task_id"]]
            if requests or task.get("yield_requested"):
                await bump_workflow.stop_worker(record["task"], record["interrupt"])
        await self.reap_workers()
        self.reconcile_configuration_handoffs()
        state = self.state()
        requests = [r for r in state.get("config_requests", {}).values()
                    if r["status"] == "pending" and not self.configuration_handoff_deferred(state, r)]
        if requests:
            # A pure scope/Lake-option request needs no fabricated source patch.
            for request in requests:
                options = request.get("requested_config", {})
                if options and not request["files"]:
                    current = self.state()
                    config = {**current["config"], **options}
                    if current.get("required_project_checks") and config.get("lake_args"):
                        raise ValueError("configured Lake options are unsupported with exact required project checks")
                    setup = await self.checked_job(bump_setup.prepare_environment, self.paths.project_root,
                        current["target_version"], config.get("pins", {}), modules=config.get("modules", ()),
                        project_scope=config.get("project_scope", "build"), lake_args=config.get("lake_args", ()))
                    await self.checked_job(self.commit_setup, setup)
                    with bump_tasks.transaction(self.paths.forum) as changed:
                        changed["config"].update(options)
                        changed["config"]["revision"] += 1
                        changed["config_requests"][request["request_id"]]["status"] = "applied"
                        changed["review"] = {}
                    await self.prepare()
            requests = [r for r in requests if not (r.get("requested_config") and not r["files"])]
            with bump_tasks.transaction(self.paths.forum) as state:
                for request in requests:
                    key = request["request_id"]
                    files = set(request["files"]) | {p for p in bump_workflow.CONFIG_FILES if (self.paths.project_root / p).exists()}
                    state["tasks"][key] = {**bump_tasks._task(key, "configuration", [], sorted(files)),
                        "reason": request["reason"], "proposed_changes": request["proposed_changes"],
                        "requested_config": request.get("requested_config", {})}
                    state["config_requests"][key]["status"] = "scheduled"
        return bool(requests)

    def commit_setup(self, setup):
        """Checkpoint only controller-owned configuration/vendor edits."""

        paths = [name for name in bump_workflow.CONFIG_FILES if (self.paths.project_root / name).exists()]
        if (self.paths.project_root / "vendor").exists():
            paths.append("vendor")
        if paths:
            bump_workflow.git(self.paths.project_root, "add", "--", *paths)
        staged = bump_workflow.git(self.paths.project_root, "diff", "--cached", "--name-only")
        before = self.state()["main_sha"]
        if staged:
            bump_workflow.write_json(self.paths.forum / "setup-integration.json", {
                "before": before, "tree": bump_workflow.git(self.paths.project_root, "write-tree"), "setup": setup})
            bump_workflow.git(self.paths.project_root, "-c", "user.name=Unity", "-c", "user.email=unity@localhost",
                "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "commit", "-m",
                "Bump: resolve target toolchain and dependency configuration")
        head = bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD")
        with bump_tasks.transaction(self.paths.forum) as state:
            state["main_sha"] = head
            state["setup"] = setup
            state["dependencies"] = setup.get("dependencies", {})
            state["config"]["scope"] = setup.get("scope", {})
            if head != before:
                state["config"]["revision"] += 1
                state["events"].append({"kind": "configuration", "before": before, "after": head,
                                        "reason": "Target toolchain/dependency preparation"})
        bump_workflow.write_json(self.paths.unity / "bump" / "setup.json", setup)
        bump_workflow.write_json(self.paths.forum / "setup-integration.json", {"status": "complete", "after": head})

    def recover_setup(self):

        path = self.paths.forum / "setup-integration.json"
        if not path.exists():
            return
        journal = json.loads(path.read_text())
        if journal.get("status") == "complete":
            return
        head = bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD")
        if head == journal["before"]:
            return
        if (bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD^") != journal["before"]
                or bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD^{tree}") != journal["tree"]):
            raise ValueError("Current main does not match the interrupted configuration checkpoint")
        setup = journal["setup"]
        with bump_tasks.transaction(self.paths.forum) as state:
            if state["main_sha"] not in {head, journal["before"]}:
                raise ValueError("Configuration journal conflicts with Bump state")
            if state["main_sha"] != head:
                state["config"]["revision"] += 1
            state["main_sha"], state["setup"] = head, setup
            state["dependencies"] = setup.get("dependencies", {})
            state["config"]["scope"] = setup.get("scope", {})
        bump_workflow.write_json(self.paths.unity / "bump" / "setup.json", setup)
        bump_workflow.write_json(path, {"status": "complete", "after": head})

    async def prepare(self):
        """Dependencies finish first; recoverable setup failures become Forum work."""

        state = self.state()
        setup = state.get("setup") or bump_setup.read_setup(self.paths)
        if any(not task.get("retryable", True) for task in setup.get("pending_tasks", [])):
            # Explicit continuation after the user installs a missing compiler
            # must be able to retry its deterministic setup check.
            config = state["config"]
            setup = await self.checked_job(bump_setup.prepare_environment, self.paths.project_root,
                state["target_version"], config.get("pins", {}), modules=config.get("modules", ()),
                project_scope=config.get("project_scope", "build"), lake_args=config.get("lake_args", ()))
        async def migrate_child(child_paths, child_setup, *, ancestors):
            # Same pipeline, roster, Forum semantics and reviewer requirement.
            # Parent writers have not launched, so no nested writer duplicates.
            async def propagate_stop():
                while True:
                    if bump_workflow.stopped(self.paths):
                        marker = child_paths.unity / "stop-requested"
                        if not marker.exists():
                            marker.touch(exist_ok=False)
                        return
                    await asyncio.sleep(0.1)
            watch = asyncio.create_task(propagate_stop())
            try:
                assert_closed = bump_spawn.assert_closed
                assert_closed(child_paths.project_root)
                if not bump_workflow.stopped(self.paths):
                    (child_paths.unity / "stop-requested").unlink(missing_ok=True)
                accepted = await bump_workflow.run(child_paths, self.roster, max_attempts=self.max_attempts,
                    setup=child_setup, agent_locks=self.agent_locks,
                    dependency_runs=self.dependency_runs, ancestors=ancestors)
            finally:
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
            child = bump_tasks.load(child_paths.forum)
            if not accepted and bump_workflow.stopped(self.paths):
                raise bump_workflow.bump_jobs.JobCancelled("Parent migration stopped during dependency work")
            return {"build_passed": bool(accepted), "review_approved": bool(accepted),
                    "verified_commit": child["main_sha"],
                    "snapshot_id": child.get("review", {}).get("snapshot", {}).get("snapshot_id")}
        changed = await bump_recursive.run_children(self.paths, setup, migrate_child=migrate_child,
                        registry=self.dependency_runs, ancestors=self.ancestors, run_job=self.checked_job)
        if changed:
            config = state["config"]
            setup = await self.checked_job(bump_setup.prepare_environment, self.paths.project_root,
                state["target_version"], config.get("pins", {}), modules=config.get("modules", ()),
                project_scope=config.get("project_scope", "build"), lake_args=config.get("lake_args", ()))
        await self.checked_job(self.commit_setup, setup)
        if setup.get("phase") == "ready":
            return
        if any(not task.get("retryable", True) for task in setup.get("pending_tasks", [])):
            raise ValueError("Target toolchain is unavailable; setup receipt records the required user action")
        with bump_tasks.transaction(self.paths.forum) as state:
            for row in setup.get("pending_tasks", []):
                key = row["task_id"]
                if key not in state["tasks"]:
                    state["tasks"][key] = {**bump_tasks._task(key, "configuration", [],
                        [name for name in bump_workflow.CONFIG_FILES if (self.paths.project_root / name).exists()]),
                        "reason": row.get("reason"), "step": row.get("step")}
        bump_workflow.phase(self.paths, "preparing")
        while not bump_workflow.stopped(self.paths):
            await self.reap_workers()
            await self.handle_requests()
            if await self.integrate_ready(reconcile=False):
                setup = self.state().get("setup", {})
                if setup.get("phase") == "ready":
                    with bump_tasks.transaction(self.paths.forum) as current:
                        for task in current["tasks"].values():
                            if task.get("step") and not task.get("owner"):
                                task["status"] = "complete"
                    await self.prepare()
                    return
            self.launch_ready()
            if not self.workers:
                if self.all_available_writers_cooling():
                    await asyncio.sleep(0.1)
                    continue
                raise ValueError("Bump setup repairs are blocked or exhausted; inspect the Forum")
            await asyncio.sleep(0.1)
        raise bump_workflow.bump_jobs.JobCancelled("Bump stopped during preparation")

    def recover_integration(self):
        """Reconcile only a journaled fast-forward, never guess at external edits."""

        journal_path = self.paths.forum / "integration.json"
        if not journal_path.exists():
            return
        journal = json.loads(journal_path.read_text())
        if journal.get("status") == "complete":
            return
        head = bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD")
        if head == journal["before"]:
            return  # Nothing was published; retained candidate is retried normally.
        if head != journal["after"]:
            raise ValueError("Bump main is neither side of the saved integration journal")
        with bump_tasks.transaction(self.paths.forum) as state:
            row = state["candidates"][journal["candidate_id"]]
            task = state["tasks"][row["task_id"]]
            if state["main_sha"] not in {journal["before"], head}:
                raise ValueError("Bump checkpoint conflicts with its integration journal")
            if journal.get("config"):
                if state["main_sha"] != head:
                    state["config"]["revision"] += 1
                state["config"]["scope"] = journal["config"]["scope"]
                for key in ("modules", "lake_args", "project_scope"):
                    state["config"][key] = journal["config"].get(key, state["config"].get(key))
                state["setup"] = journal["config"]
                state["dependencies"] = journal["config"].get("dependencies", state.get("dependencies", {}))
            # A mixed assignment can make genuine progress on live chunks,
            # but unavailable inherited chunks remain an independent B15
            # obligation and must not be marked complete with the candidate.
            missing = sorted(set(task.get("chunk_ids", [])) - state["chunks"].keys())
            if missing and task.get("kind") in {"repair", "command"}:
                orphan_id = "orphan-" + bump_tasks.digest([task["task_id"], row["candidate_id"], missing])[:16]
                if orphan_id in state["tasks"]:
                    raise ValueError("orphan obligation already exists")
                orphan = {**bump_tasks._task(orphan_id, "repair", missing, list(task["files"])),
                          "attempts": task["attempts"], "diagnostics": deepcopy(task.get("diagnostics", [])),
                          "dependencies": [dep for dep in task.get("dependencies", []) if dep != task["task_id"]],
                          "orphaned_from": task["task_id"], "source_candidate_id": row["candidate_id"],
                          "reason": "Unavailable chunks retained after partial candidate integration"}
                for key in ("audit_feedback", "critic_feedback", "review_snapshot_id", "grouped_review_feedback"):
                    if task.get(key): orphan[key] = deepcopy(task[key])
                state["tasks"][orphan_id] = orphan
                task["chunk_ids"] = sorted(set(task["chunk_ids"]) - set(missing))
                bump_tasks._event(state, "integration_orphaned_chunks", "controller", task_id=task["task_id"],
                                  orphan_task_id=orphan_id, missing_chunk_ids=missing, candidate_id=row["candidate_id"])
            state["main_sha"] = head
            row.update(status="merged", merged_sha=head)
            task["status"] = "complete"
            state["review"] = {}
        if task.get("owner"):
            bump_tasks.release(self.paths.forum, row["author"], row["task_id"], "Recovered integrated repair", closed=True)
        if journal.get("config"):
            bump_workflow.write_json(self.paths.unity / "bump" / "setup.json", journal["config"])
        bump_workflow.write_json(journal_path, {"status": "complete", "after": head})

    async def drain(self):
        self.build_cancel.set()
        errors = []
        try:
            await self.reconcile_helpers(drain=True)
        except bump_workflow.SpawnCleanupError as exc:
            errors.append(exc)
        for author, record in list(self.workers.items()):
            try:
                await bump_workflow.stop_worker(record["task"], record["interrupt"])
            except bump_workflow.SpawnCleanupError as exc:
                errors.append(exc)
        if self.initial_build is not None:
            try:
                await self.initial_build
            except bump_workflow.bump_jobs.JobCancelled:
                pass
        if errors:
            raise errors[0]
        await self.reap_workers()

    def integrate(self, candidate):
        """One private integration checkout; publish only checked commits to main."""

        paths = self.paths
        with bump_workflow.merge_lock(paths):
            state = self.state()
            task = state["tasks"][candidate["task_id"]]
            before = bump_workflow.git(paths.project_root, "rev-parse", "HEAD")
            if before != state["main_sha"] or bump_workflow.git(paths.project_root, "status", "--porcelain", "--untracked-files=no"):
                raise ValueError("Bump main changed outside integration")
            if candidate["config_revision"] != state["config"]["revision"]:
                return {"accepted": False, "reason": "Configuration changed; recheck and resubmit"}
            if candidate["task_revision"] != task["revision"]:
                return {"accepted": False, "reason": "Assignment changed; recheck and resubmit"}
            diff = bump_workflow.git(paths.project_root, "diff", "--binary", "--full-index", "--no-ext-diff",
                       candidate["base_main_sha"], candidate["commit_sha"], check=False)
            if diff.returncode or not diff.stdout:
                return {"accepted": False, "reason": "Candidate has no reproducible patch"}
            changed = bump_workflow.git(paths.project_root, "diff", "--name-only", "--no-renames", "-z",
                          candidate["base_main_sha"], candidate["commit_sha"], check=False).stdout.split("\0")
            changed = sorted(path for path in changed if path)
            if set(changed) - set(task["files"]):
                return {"accepted": False, "reason": "Candidate changes unleased files"}
            if any(state["leases"].get(path, {}).get("task_id") != task["task_id"] for path in changed):
                return {"accepted": False, "reason": "Candidate no longer owns its file leases"}
            if candidate.get("diff_sha256") and hashlib.sha256(diff.stdout.encode()).hexdigest() != candidate["diff_sha256"]:
                return {"accepted": False, "reason": "Candidate patch identity differs"}
            tree = bump_workflow.task_worktree(paths, "integration", task["task_id"])
            # Config candidates must not mutate the parent's shared dependency cache.
            configuration = task.get("kind") in {"configuration", "dependency", "scope_review"}
            if configuration:
                package_link = tree / ".lake" / "packages"
                if package_link.is_symlink():
                    package_link.unlink()
                runtime_link = tree / ".unity"
                if not runtime_link.is_symlink() or runtime_link.resolve() != paths.unity.resolve():
                    raise ValueError("unexpected integration runtime path")
                runtime_link.unlink()
                runtime_link.mkdir()
            applied = bump_workflow.git(tree, "apply", "--3way", "--index", "-", input=diff.stdout, check=False)
            if applied.returncode:
                return {"accepted": False, "reason": "Merge conflict; sync your worktree and resubmit"}
            config = {**state["config"], **task.get("requested_config", {})}
            if state.get("required_project_checks") and config.get("lake_args"):
                raise ValueError("configured Lake options are unsupported with exact required project checks")
            renames = config.pop("module_renames", {})
            if renames:
                selected = state["config"].get("scope", {}).get("selected_modules", {})
                if not configuration or not set(renames) <= set(state["config"].get("modules", [])):
                    return {"accepted": False, "reason": "Module renames must replace existing supplemental coverage"}
                if any(old not in selected or (tree / selected[old]).exists()
                       or selected[old] not in changed for old in renames):
                    return {"accepted": False, "reason": "Module rename must remove the leased original source"}
                config["modules"] = sorted((set(config["modules"]) - set(renames)) | set(renames.values()))
            if configuration:
                setup = bump_setup.prepare_environment(tree, state["target_version"], config.get("pins", {}),
                    modules=config.get("modules", ()), project_scope=config.get("project_scope", "build"),
                    lake_args=config.get("lake_args", ()))
                if setup.get("phase") != "ready":
                    return {"accepted": False, "reason": "Configuration still has setup blockers", "setup": setup}
                if renames:
                    names = bump_workflow.git(paths.project_root, "diff", "--name-status", "--find-renames=50%", "-z",
                                candidate["base_main_sha"], candidate["commit_sha"]).split("\0")
                    moved = {}
                    while names and names[0]:
                        status, *names = names
                        if status.startswith(("R", "C")):
                            old_path, new_path, *names = names
                            if status.startswith("R"):
                                moved[old_path] = new_path
                        else:
                            _, *names = names
                    for old, new in renames.items():
                        path = setup.get("scope", {}).get("selected_modules", {}).get(new)
                        if (not path or path not in changed or path not in task["files"]
                                or not (tree / path).is_file() or moved.get(selected[old]) != path):
                            return {"accepted": False, "reason": "Module rename must move its leased source to the replacement module"}
            else:
                try:
                    scope = self.discover_scope(tree, config)
                except ValueError as exc:
                    return {"accepted": False, "reason": "Current module/import scope needs repair: " + str(exc)}
                setup = ({**state.get("setup", {}), "scope": scope,
                          **{key: config.get(key, default) for key, default in
                             (("modules", []), ("lake_args", []), ("project_scope", "build"))}}
                         if scope != config.get("scope", {}) else None)
            audit = bump_verification.audit_sources(tree, state["base_sha"],
                                                   setup.get("scope", {}) if setup else config.get("scope", {}))
            if audit.get("issues"):
                previous_audit = bump_verification.audit_sources(paths.project_root, state["base_sha"],
                                                                 state["config"].get("scope", {}))
                previous_issues = {bump_tasks.digest(row) for row in previous_audit.get("issues", [])}
                introduced = [row for row in audit["issues"] if bump_tasks.digest(row) not in previous_issues]
                if introduced:
                    return {"accepted": False, "reason": "Source-hole/scope audit rejected patch",
                            "audit": audit, "introduced_issues": introduced}
            scope = setup.get("scope", {}) if setup else config.get("scope", {})
            modules = sorted(module for module, path in scope.get("selected_modules", {}).items()
                             if path in task["files"])
            build = bump_verification.build(tree, modules=modules, lake_args=config.get("lake_args", ()),
                                            scope=setup.get("scope") if setup else config.get("scope"),
                                            project_root=paths.project_root)
            # A validated environment can expose ordinary Lean repair work.
            # Requiring all source to compile here deadlocks configuration fixes.
            if configuration:
                result = {"accepted": bool(build.get("source_stable", True) and not build.get("unmapped")),
                          "reason": "configuration resolved; current compiler diagnostics retained"}
            else:
                candidate_chunks = None
                if task.get("chunk_ids") or task.get("kind") in {"command", "module_repair", "imports"}:
                    selected = set(scope.get("selected_modules", {}).values())
                    sources = set(bump_setup.current_source_files(tree, scope.get("build_dir", ".lake/build")))
                    try:
                        scanned = bump_tasks.scan_sources(tree, sorted(set(task["files"]) & sources & selected))
                        identity = build.get("source_identity") or {}
                        built_files = identity.get("files", {}) if isinstance(identity, dict) else {}
                        if not isinstance(built_files, dict):
                            built_files = {}
                        # The later lexical scan must describe the same bytes
                        # that the compiler actually checked.
                        candidate_chunks = {cid: chunk for cid, chunk in scanned["chunks"].items()
                                            if scanned["files"][chunk["path"]]["sha256"] == built_files.get(chunk["path"])}
                    except (ValueError, OSError):
                        candidate_chunks = {}  # Invalid source cannot prove declaration reach.
                result = bump_verification.candidate_progress(state.get("last_build", {}), build, task,
                                                               self.inventory(state), candidate_chunks=candidate_chunks)
            if not result["accepted"]:
                return {**result, "build": build}
            # The patch is already staged, including removals. Re-stage only
            # surviving paths after validation; deleted paths no longer exist in
            # the index and git add rejects them as unknown pathspecs.
            surviving = [path for path in changed if (tree / path).exists()]
            if surviving:
                bump_workflow.git(tree, "add", "--", *surviving)
            if configuration:
                bump_workflow.git(tree, "add", "--", "lean-toolchain", "lake-manifest.json",
                    *[name for name in ("lakefile.lean", "lakefile.toml", "vendor") if (tree / name).exists()])
            bump_workflow.git(tree, "-c", "user.name=Unity", "-c", "user.email=unity@localhost", "commit", "-m",
                "UNITY: integrate Bump repair " + task["task_id"])
            accepted = bump_workflow.git(tree, "rev-parse", "HEAD")
            if bump_workflow.git(paths.project_root, "rev-parse", "HEAD") != before:
                raise ValueError("Bump main changed during verification")
            # Journal closes the Git/state crash window without a semantic ledger.
            bump_workflow.write_json(paths.forum / "integration.json", {"candidate_id": candidate["candidate_id"],
                "before": before, "after": accepted, "config": setup})
            bump_workflow.git(paths.project_root, "merge", "--ff-only", accepted)
            with bump_workflow.bump_jobs.cancellation_disabled():
                self.recover_integration()
            return {**result, "build": build, "main_sha": accepted}

    async def integrate_ready(self, *, reconcile=True):

        for candidate in self.state()["candidates"].values():
            if candidate.get("status") != "submitted":
                continue
            await self.reconcile_helpers(drain=True)
            owners = [(name, record) for name, record in self.workers.items()
                      if record["task_id"] == candidate["task_id"]]
            configuration = self.state()["tasks"][candidate["task_id"]]["kind"] in {"configuration", "dependency", "scope_review"}
            if configuration:
                owners = list(self.workers.items())
            for name, record in owners:
                await bump_workflow.stop_worker(record["task"], record["interrupt"])
            await self.reap_workers()
            result = await self.checked_job(self.integrate, candidate)
            if not result["accepted"]:
                with bump_tasks.transaction(self.paths.forum) as state:
                    state["candidates"][candidate["candidate_id"]].update(status="rejected", feedback=result)
                    state["tasks"][candidate["task_id"]]["status"] = "pending"
                bump_tasks.release(self.paths.forum, candidate["author"], candidate["task_id"],
                                   result.get("reason", "Candidate rejected"), closed=True)
            # Reconcile all current modules; partial candidate builds never erase unrelated errors.
            if reconcile:
                if result["accepted"] and configuration:
                    await self.prepare()
                self.refresh(await self.build(), authoritative_full_build=True)
            return True
        return False

    async def review(self):

        state = self.state()
        try:
            scope = await self.checked_job(self.discover_scope, self.paths.project_root, state["config"])
        except ValueError as exc:
            self.queue_audit_repairs([{"kind": "scope_discovery", "reason": str(exc),
                                      "paths": [p for p in bump_workflow.CONFIG_FILES if (self.paths.project_root / p).exists()]}])
            return False
        if scope != state["config"]["scope"]:
            setup = {**state.get("setup", {}), "scope": scope}
            with bump_tasks.transaction(self.paths.forum) as current:
                current["config"]["scope"] = scope
                current["config"]["revision"] += 1
                current["setup"] = setup
                current["review"] = {}
            bump_workflow.write_json(self.paths.unity / "bump" / "setup.json", setup)
            self.refresh(await self.build(), authoritative_full_build=True)
            return False
        snapshot = await self.checked_job(bump_verification.verify_final, self.paths.project_root,
            base_sha=state["base_sha"], scope=state["config"]["scope"],
            lake_args=state["config"].get("lake_args", ()), artifacts_dir=self.paths.artifacts,
            config_revision=state["config"]["revision"],
            required_checks=state.get("required_project_checks", []),
            check_revision=state.get("project_check_revision", 0))
        with bump_tasks.transaction(self.paths.forum) as current:
            if (current["main_sha"] != state["main_sha"] or snapshot.get("main_sha") != current["main_sha"]
                    or current["config"] != state["config"]
                    or current.get("required_project_checks", []) != state.get("required_project_checks", [])
                    or current.get("project_check_revision", 0) != state.get("project_check_revision", 0)):
                raise ValueError("Bump configuration or required checks changed during final verification")
            if snapshot.get("passed"):
                bump_verification.require_project_check_receipts(current, snapshot)
                for task in current["tasks"].values():
                    if task.get("status") == "awaiting_checks" and all(
                            command in snapshot.get("required_project_checks", []) for command in task.get("project_checks", [])):
                        task["status"] = "complete"
            current["review"] = {"snapshot": snapshot, "reviewer": self.roster.primary.name, "verdicts": []}
        if not snapshot.get("passed"):
            repairable = self.queue_audit_repairs(snapshot.get("issues", []))
            if any(row.get("severity") == "error" for row in snapshot.get("diagnostics", [])):
                self.refresh(snapshot)
                return False
            if repairable:
                return False
            if not snapshot.get("issues") or any(
                    issue.get("kind") != "required_project_check_failed" for issue in snapshot["issues"]):
                raise ValueError("Final Bump verification did not pass; inspect stored build/audit evidence")
            # The primary can turn a failed, logged project check into a precise
            # source repair. This snapshot cannot be approved.
        agent = self.roster.primary
        bump_workflow.phase(self.paths, "critic")
        attempt = 0
        while attempt < self.max_attempts:
            if bump_workflow.stopped(self.paths):
                return False
            if self.capacity_cooling(agent.name):
                await asyncio.sleep(0.1)
                continue
            attempt += 1
            tree = bump_workflow.task_worktree(self.paths, agent.name + "-critic", "critic")
            interrupt = asyncio.Event()
            worker = asyncio.create_task(self.worker(agent, "critic", tree, "critic", interrupt))
            capacity = False
            try:
                while not worker.done():
                    if bump_workflow.stopped(self.paths):
                        return False
                    await asyncio.sleep(0.1)
                await worker
            except bump_workflow.BumpProviderCapacityError:
                self.record_capacity(agent.name, "critic")
                capacity = True
            finally:
                await bump_workflow.stop_worker(worker, interrupt)
            if capacity:
                continue
            current = self.state()
            verdict = current.get("review", {}).get("verdict")
            if not verdict:
                if current.get("project_check_revision", 0) != snapshot.get("project_check_revision", 0):
                    bump_workflow.phase(self.paths, "repairing")
                    return False
                continue
            if verdict.get("approved"):
                identity = await asyncio.to_thread(bump_verification.source_identity, self.paths.project_root,
                    lake_args=current["config"].get("lake_args", ()), scope=current["config"]["scope"])
                if identity != snapshot["source_identity"]:
                    raise ValueError("Sources/configuration changed during critic review")
                prospective = {**current, "phase": "complete"}
                receipt = bump_verification.persist_report(self.paths, prospective, snapshot, verdict, accepted=True)
                with bump_tasks.transaction(self.paths.forum) as accepted:
                    # Requirements may have changed while the critic or report
                    # was running; never attach its approval to newer state.
                    if accepted.get("review", {}).get("snapshot") != snapshot or accepted.get("review", {}).get("verdict") != verdict:
                        raise ValueError("Review changed before completion")
                    bump_verification.completion_report({**accepted, "phase": "complete"}, snapshot, verdict)
                    accepted["phase"] = "complete"
                    accepted["final_report"] = receipt["artifacts"]
                bump_workflow.phase(self.paths, "complete")
                return True
            if verdict.get("reopen_task_ids"):
                with bump_tasks.transaction(self.paths.forum) as changed:
                    for key in verdict["reopen_task_ids"]:
                        if changed["tasks"][key].get("status") != "awaiting_checks":
                            changed["tasks"][key]["status"] = "pending"
                        changed["tasks"][key]["critic_feedback"] = verdict
                bump_workflow.phase(self.paths, "repairing")
                return False
            raise ValueError("Primary migration review requested changes; inspect verdict")
        raise ValueError("Critic attempts ended without acceptance")

    def queue_audit_repairs(self, issues):
        """Source/scope findings are repair work; they are not transport faults."""

        queued = False
        with bump_tasks.transaction(self.paths.forum) as state:
            for issue in issues:
                files = issue.get("paths", []) or ([issue["path"]] if issue.get("path") else [])
                if not files:
                    continue
                files = sorted({bump_tasks.relative_path(path) for path in files})
                key = "audit-" + bump_tasks.digest([issue["kind"], files])[:20]
                task = state["tasks"].get(key)
                if task is None:
                    configuration = any(path in bump_workflow.CONFIG_FILES or path.startswith("vendor/") for path in files)
                    kind = "configuration" if configuration else "scope_review" if issue["kind"] in {
                        "scope_discovery", "unclassified_source_module", "unexplained_exclusion",
                        "unbuilt_selected_files"} else "module_repair"
                    task = bump_tasks._task(key, kind, [], files)
                    state["tasks"][key] = task
                task.update(status="pending", reason="Final source/scope audit requested repair", audit_feedback=issue)
                queued = True
            if queued:
                state["phase"] = "repairing"
        return queued

    async def run(self):

        self.recover_setup()
        self.recover_integration()
        if bump_workflow.git(self.paths.project_root, "rev-parse", "HEAD") != self.state()["main_sha"]:
            raise ValueError("Bump main differs from its checkpoint; no automatic reset is allowed")
        try:
            await self.prepare()
            bump_workflow.phase(self.paths, "repairing")
            self.initial_build = asyncio.create_task(self.build(stream=True))
            streamed = ""
            last_parsed = None
            while not self.initial_build.done():
                if bump_workflow.stopped(self.paths):
                    return False
                while not self.diagnostics_queue.empty():
                    _, text = self.diagnostics_queue.get_nowait()
                    streamed += text
                # Do not publish an unfinished diagnostic line.
                complete_text = streamed.rpartition("\n")[0]
                # Pathless streaming errors can precede the source diagnostic
                # that explains them. Only the completed build may schedule an
                # environment/configuration task from those provisional lines.
                parsed = [row for row in bump_verification._parse_diagnostics(complete_text, self.paths.project_root)
                          if row.get("path")]
                if parsed and parsed != last_parsed:
                    bump_tasks.refresh(self.paths.forum, self.inventory(), parsed,
                        main_sha=self.state()["main_sha"], config_revision=self.state()["config"]["revision"], complete=False)
                    last_parsed = parsed
                    if not self.resume_checkpoint:
                        self.launch_ready()
                await self.reap_workers()
                await asyncio.sleep(0.1)
            authoritative = self.refresh(await self.initial_build, authoritative_full_build=True)
            self.initial_build = None
            if self.resume_checkpoint and not authoritative:
                raise ValueError("Resumed Bump needs a current authoritative initial build before repair dispatch")
            while not bump_workflow.stopped(self.paths):
                await self.reap_workers()
                await self.handle_requests()
                if await self.integrate_ready():
                    continue
                await self.recheck_orphaned_repairs()
                self.launch_ready()
                await self.reconcile_helpers(preempt=True)
                self.launch_ready()
                self.launch_assistance()
                state = self.state()
                pending = [task for task in state["tasks"].values()
                           if task.get("status") not in {"complete", "clean", "merged", "retired", "grouped", "awaiting_checks"}]
                if not self.workers:
                    if pending:
                        if self.all_available_writers_cooling():
                            await asyncio.sleep(0.1)
                            continue
                        raise ValueError("Bump has blocked or exhausted repairs; inspect Forum task evidence")
                    await self.reconcile_helpers(drain=True)
                    if await self.review():
                        return True
                await asyncio.sleep(0.1)
            return False
        except bump_workflow.bump_jobs.JobCancelled:
            if not bump_workflow.stopped(self.paths):
                raise
            return False
        finally:
            await self.drain()


class Workflow:
    """Control Bump configuration, builds and Git integration. Workers edit assigned files in private
worktrees."""

    __file__ = __file__
    time = time
    artifacts = artifacts
    bump_jobs = bump_workspace
    bump_worktree = bump_orchestrator
    BumpProviderCapacityError = bump_spawn.BumpProviderCapacityError
    SpawnCleanupError = bump_spawn.SpawnCleanupError
    spawn = bump_spawn.spawn
    stopped = staticmethod(_workflow_core.stopped)
    write_json = staticmethod(_workflow_core.write_json)
    Controller = Controller
    CONFIG_FILES = ("lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json")
    _CAPACITY_COOLDOWN_SECONDS = 60.0
    _ASSISTANCE_SECONDS = 300.0

    def paths_for(self, root):
        paths = Paths.from_unity_dir(Path(root).resolve() / ".unity")
        return replace(paths, forum=paths.unity / "forum" / "bump")

    def git(self, root, *args, check=True, input=None):
        result = self.bump_jobs.run(Path(root), ["git", "-c", "core.hooksPath=/dev/null",
                                          "-c", "commit.gpgsign=false", *args], cwd=Path(root), input=input)
        if check and result.returncode:
            raise ValueError(result.stderr.strip() or "Bump Git operation failed")
        return result.stdout.strip() if check else result

    def accepted_rename_paths(self, root, state, task):
        """Find a recorded, integrated Git move for an obsolete command task."""
        if task.get("kind") != "command" or task.get("chunk_ids"):
            return {}
        selected = state["config"].get("scope", {}).get("selected_modules", {})
        missing = {path for path in task.get("files", []) if not (root / path).is_file()}
        if not missing:
            return {}
        aliases = {}
        for candidate in state.get("candidates", {}).values():
            parent = state["tasks"].get(candidate.get("task_id"), {})
            merged = candidate.get("merged_sha")
            if (candidate.get("status") != "merged" or not merged
                    or parent.get("kind") not in {"configuration", "dependency", "scope_review"}
                    or parent.get("revision") != candidate.get("task_revision")
                    or self.git(root, "merge-base", "--is-ancestor", merged, state["main_sha"], check=False).returncode):
                continue
            mapping = parent.get("requested_config", {}).get("module_renames", {})
            if not isinstance(mapping, dict):
                continue
            diff = self.git(root, "diff", "--name-status", "--find-renames=50%", "-z",
                       merged + "^", merged, check=False)
            if diff.returncode:
                continue
            entries = iter(diff.stdout.split("\0"))
            moves = {}
            try:
                for status in entries:
                    if not status:
                        break
                    old = next(entries)
                    if status.startswith(("R", "C")):
                        new = next(entries)
                        if status.startswith("R"):
                            moves[old] = new
            except StopIteration:
                continue
            for old, new in mapping.items():
                if not isinstance(old, str) or not isinstance(new, str):
                    continue
                old_path = old.replace(".", "/") + ".lean"
                new_path = selected.get(new)
                if (old_path in missing and new_path and new_path in task["files"]
                        and moves.get(old_path) == new_path and (root / new_path).is_file()):
                    evidence = {"path": new_path, "candidate_id": candidate["candidate_id"],
                                "merged_sha": merged, "old_module": old, "new_module": new}
                    if old_path in aliases and aliases[old_path] != evidence:
                        return {}
                    aliases[old_path] = evidence
        if len({item["path"] for item in aliases.values()}) != len(aliases):
            return {}
        return aliases if set(aliases) == missing else {}

    @contextmanager
    def merge_lock(self, paths):
        paths.forum.mkdir(parents=True, exist_ok=True)
        with (paths.forum / "integration.lock").open("a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def phase(self, paths, value):

        with bump_tasks.transaction(paths.forum) as state:
            state["phase"] = value
        self.write_json(paths.unity / "state.json", {"command": "bump", "phase": value,
                                              "workflow": "compiler-migration-v2"})

    def mcp_servers(self, paths, profile):
        """Select the Bump Forum server for this profile."""
        return _workflow_core.mcp_servers(paths, profile, "unity.forum.bump_workflow_server")

    def runtime_env(self, paths, author, task_id, profile, config, *, session_token=None):
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", author)
        scratch = paths.unity / "tmp" / "bump" / safe
        scratch.mkdir(parents=True, exist_ok=True)
        for name in ("uv-tools", "uv-bin", "lake-cache"):
            (scratch / name).mkdir(exist_ok=True)
        setup_path = paths.unity / "bump" / "setup.json"
        setup = json.loads(setup_path.read_text()) if setup_path.exists() else {}
        real_lake = (setup.get("toolchain", {}).get("lake", {}).get("executable")
                     or os.environ.get("UNITY_REAL_LAKE") or shutil.which("lake"))
        bin_dir = paths.unity / "bin" / "bump-workflow"
        bin_dir.mkdir(parents=True, exist_ok=True)
        script = f"#!{sys.executable}\nfrom unity.bump_lake_guard import main\nraise SystemExit(main())\n"
        wrapper = bin_dir / "lake"
        if not wrapper.exists() or wrapper.read_text() != script:
            self.artifacts._atomic_write(wrapper, script.encode())
            wrapper.chmod(0o700)
        env = {
            "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch),
            "UV_TOOL_DIR": str(scratch / "uv-tools"), "UV_TOOL_BIN_DIR": str(scratch / "uv-bin"),
            "LAKE_CACHE_DIR": str(scratch / "lake-cache"),
            "UNITY_AGENT_NAME": author, "UNITY_BUMP_TASK_ID": task_id,
            "UNITY_BUMP_PROJECT_ROOT": str(paths.project_root), "UNITY_BUMP_PROFILE": profile,
            "UNITY_BUMP_WORKFLOW": "compiler-migration-v2",
            "UNITY_BUMP_PROCESS_RECEIPTS": str(paths.forum / "processes"),
            "UNITY_BUMP_LAKE_ARGS": json.dumps(config.get("lake_args", [])),
            "PATH": os.pathsep.join((str(bin_dir), str(Path(sys.executable).absolute().parent), os.environ.get("PATH", ""))),
            "PIP_REQUIRE_VIRTUALENV": "true", "PIP_DISABLE_PIP_VERSION_CHECK": "true",
        }
        if session_token:
            env["UNITY_BUMP_WORKER_SESSION"] = session_token
        if real_lake:
            env["UNITY_REAL_LAKE"] = str(Path(real_lake).absolute())
        return env

    def task_worktree(self, paths, author, task_id):
        """Create a separate Bump worktree for this task."""
        return _workflow_core.task_worktree(self.bump_worktree, paths, author)

    async def stop_worker(self, task, interrupt, *, grace=5.0, hard=35.0):
        """Never release a file lease before its actual worker cleanup has finished."""
        if task.done():
            return
        interrupt.set()
        done, _ = await asyncio.wait({task}, timeout=grace)
        if not done:
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=hard)
        if not done:
            raise self.SpawnCleanupError("Bump worker cleanup exceeded its bounded shutdown deadline")
        if not task.cancelled():
            exception = task.exception()
            if isinstance(exception, self.SpawnCleanupError):
                raise exception

    async def run(self, paths, roster, *, max_attempts=5, setup=None, required_checks=None, **controller_options):

        assert_closed = bump_spawn.assert_closed
        setup = setup or bump_setup.read_setup(paths)
        migration = json.loads((paths.unity / "bump" / "migration.json").read_text())
        existing = (paths.forum / bump_tasks.STATE_FILE).exists()
        if not existing:
            bump_tasks.initialize(paths.forum, paths.project_root, run_id=migration["run_id"],
                base_sha=migration["original_commit"], version=migration["target_version"],
                config={"revision": 0, "scope": setup.get("scope", {}), "pins": migration.get("dependency_pins", {}),
                        "modules": migration.get("modules", []), "project_scope": migration.get("project_scope", "build"),
                        "lake_args": migration.get("lake_args", [])})
            with bump_tasks.transaction(paths.forum) as state:
                state["main_sha"] = self.git(paths.project_root, "rev-parse", "HEAD")
                state["setup"] = setup
        else:
            assert_closed(paths.project_root)
            # The CLI/child controller has established closure without signaling any
            # saved PID. Only now may stopped attempts yield their writer leases.
            state = bump_tasks.load(paths.forum)
            for task in state["tasks"].values():
                if task.get("owner") and task["status"] == "running":
                    bump_tasks.release(paths.forum, task["owner"], task["task_id"],
                                       "Reopened interrupted attempt after verified process closure", closed=True)
            if state["phase"] == "complete" and not required_checks:
                snapshot = state.get("review", {}).get("snapshot", {})
                identity = bump_verification.source_identity(paths.project_root,
                    lake_args=state["config"].get("lake_args", ()), scope=state["config"].get("scope"))
                if snapshot.get("source_identity") != identity:
                    raise ValueError("Completed migration changed since its accepted report")
                bump_verification.completion_report(state)
                return True
        if required_checks:
            bump_project_checks = bump_planner
            with bump_tasks.transaction(paths.forum) as state:
                previous = state.get("project_check_revision", 0)
                bump_project_checks.add_to_state(state, required_checks, "user")
                if state.get("project_check_revision", 0) != previous and state.get("phase") == "complete":
                    state["phase"] = "repairing"
                    state["review"] = {}
                    state.pop("final_report", None)
        controller = self.Controller(paths, roster, max_attempts=max_attempts, resume_checkpoint=existing, **controller_options)
        try:
            return await controller.run()
        finally:
            state = bump_tasks.load(paths.forum)
            if state["phase"] != "complete":
                self.phase(paths, "stopped")
                snapshot = state.get("review", {}).get("snapshot", {})
                bump_verification.persist_report(paths, bump_tasks.load(paths.forum), snapshot, None)


bump_workflow = Workflow()


class Runtime(_runtime_core.ProjectRuntime):
    """Use Forum events to control Bump workers during formalization. The command sets the phase order."""

    inputs = bump_spec
    reviews = bump_representation
    project = bump_project
    __file__ = __file__
    shutil = shutil
    sys = sys
    artifacts = artifacts
    library = library
    contract = bump_contract
    bump_contract = contract
    jobs = bump_jobs = bump_workspace
    state = bump_state
    bump_state = state
    worktree = bump_orchestrator
    bump_files = bump_spec
    bump_representation = bump_representation
    require_source_matches = bump_spec.require_source_matches
    _preamble = bump_orchestrator._preamble
    load_prompt = staticmethod(bump_orchestrator.load_prompt)
    stop_requested = staticmethod(bump_orchestrator.stop_requested)
    SpawnCleanupError = bump_spawn.SpawnCleanupError
    spawn = bump_spawn.spawn

    @property
    def bump_server(self):
        """Load the Forum server when the command needs it."""
        from .forum import bump_server
        return bump_server

    _console = Console()
    PIPELINE = "bump"

    def configure_forum(self, paths, profile: 'str') -> 'None':
        self.bump_server.configure(paths.forum, paths.project_root, profile)

    def forum_brief(self, paths, profile: 'str', author: 'str', task_id: 'str' = "") -> 'str':
        if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
            return ""
        self.configure_forum(paths, profile)
        try:
            return self.bump_server.bump_brief(author, task_id=task_id)
        except Exception:
            return ""

    async def _cancel(
        self, agent,
        task: 'asyncio.Task',
        interrupt: 'asyncio.Event',
        reason: 'str',
        project_root: 'Path | None' = None,
    ) -> 'None':
        return await _runtime_core._cancel(self, self.bump_jobs, agent, task, interrupt, reason, project_root)

    def write_formalization_plan(self, paths, candidate: 'dict') -> 'Path':
        """Mechanically scaffold the source identities the semantic DAG must cover."""
        source_refs = candidate["source_refs"]
        plan = {
            "solution_candidate": candidate["candidate_id"],
            "solution_sha256": candidate["sha256"],
            "source_refs": source_refs,
        }
        state = self.bump_state.load_state(paths.forum)
        baseline = ((state["formalization"].get("contract") or {}).get("project_baseline")
                    or state.get("project_baseline"))
        is_migration = bump_migration.is_migration

        if baseline and is_migration(baseline):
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
            raise ValueError("chunking did not produce a readable Bump dag.json") from exc
        return self.normalize_chunking_dag(dag, plan=self._read_chunking_plan(paths),
                                      expected_solution_sha=expected_solution_sha)

    MAX_CHUNKING_DRAFT_BYTES = 4 * 1024 * 1024
    _tracked_tree_matches = _runtime_core._tracked_tree_matches
    _owned_application = _runtime_core._owned_application

    def _use_provisional_review(self, contract: 'dict') -> 'bool':
        """Permit a provisional review only for a migration."""
        is_migration = bump_migration.is_migration
        return is_migration(contract)

    def _review_provisional_candidate(self, root, contract, task, candidate, current, build, layout) -> 'dict':
        """Check one repair while other declarations can still have errors."""
        verify_candidate = bump_migration.verify_candidate
        return verify_candidate(
            root, contract, task, candidate,
            formal_tasks=list(current["formal_tasks"].values()), build=build, layout=layout,
        )

    def _provisional_receipt(self, build: 'dict') -> 'dict':
        """Keep the build result for the next check of the migration."""
        return {"_migration_build": build}

    def _check_task_identities(self, current: 'dict') -> 'None':
        """Check the task identities before Git access and outside the rollback handler."""
        require_task_identities = bump_migration.require_task_identities
        require_task_identities(current)

    def _apply_formal_candidate(self, paths, candidate: 'dict', task: 'dict', *, timings: 'dict | None' = None,
                                rollback_receipt: 'dict | None' = None) -> 'dict':
        """Check the candidate and commit only a verified change to the project."""
        return _runtime_core._apply_candidate(
            self, self.bump_contract, self.bump_files, self.bump_jobs, self.bump_state,
            "bump", paths, candidate, task, timings=timings, project=True, rollback_receipt=rollback_receipt,
            use_provisional_review=self._use_provisional_review,
        )

    def _integrate_checked(self, paths, candidate: 'dict', task: 'dict') -> 'dict':
        """Integrate a candidate and record the elapsed time."""
        return _runtime_core._integrate_candidate(
            self, self.bump_contract, self.bump_jobs, self.bump_state,
            "bump", paths, candidate, task, project=True, check_state=self._check_task_identities,
        )

    def _integrate_and_record(self, paths, candidate: 'dict', task: 'dict', cancel_event: 'Event | None' = None) -> 'dict':
        """Serialize Git integration AND state publication under the same lock."""
        def record(result: 'dict') -> 'dict':
            migration_build = result.pop("_migration_build", None)
            if result.get("cancelled") and self.bump_state.pending_replan(self.bump_state.load_state(paths.forum)):
                self.bump_state.defer_formal_merge(paths.forum, candidate["candidate_id"], reason=result["error"])
                return {**result, "deferred": True}
            self.bump_state.finish_formal_merge(
                paths.forum, candidate["candidate_id"], success=bool(result.get("ok")),
                main_sha=result.get("main_sha", ""), error=result.get("error", ""),
                build=result.get("build"), verification=result.get("verification"),
                failure_kind=result.get("failure_kind", ""),
                failure_main_sha=result.get("failure_main_sha", ""),
                blockers=result.get("blockers"), failure_context=result.get("failure_context"),
            )
            if result.get("ok"):
                is_migration = bump_migration.is_migration
                current = self.bump_state.load_state(paths.forum)
                if is_migration(current["formalization"].get("contract") or {}):
                    refresh = bump_bootstrap.refresh
                    refresh(paths, build=migration_build)
            return result

        with self.bump_jobs.cancellation_scope(cancel_event):
            try:
                with self._merge_lock(paths.project_root):
                    try:
                        result = self._integrate_checked(paths, candidate, task)
                    except self.bump_jobs.JobCancelled as exc:
                        result = {"ok": False, "cancelled": True, "error": str(exc)}
                    return record(result)
            except self.bump_jobs.JobCancelled as exc:
                # Cancellation before acquiring the lock made no source mutation.
                return record({"ok": False, "cancelled": True, "error": str(exc)})

    def _critic_repair_prompt(self, paths, state: 'dict', task_id: 'str', *, feedback: 'dict | None' = None) -> 'str':
        """Deliver exact historical semantic feedback independently of the bounded brief."""
        return _runtime_core._critic_repair_prompt(
            self, self.bump_state, 'bump', paths, state, task_id, feedback=feedback,
        )

    def _formal_launch_retry_key(self, state: 'dict', author: 'str', task_id: 'str', previous_task: 'str') -> 'str':
        """Retry preserved work only when its task, assignment, or accepted base changes."""
        return _runtime_core._formal_launch_retry_key(
            self.bump_server, self.bump_state, state, author, task_id, previous_task,
        )

    async def run_formalizing_runtime(self, roster, paths, mcp: 'dict', base_prompt: 'str') -> 'dict':
        """Start workers for available tasks. Use Forum events to check their submissions."""
        if self.stop_requested(paths.project_root):
            return self.bump_state.load_state(paths.forum)
        state = self.bump_state.load_state(paths.forum)
        require_task_identities = bump_migration.require_task_identities
        require_task_identities(state)
        self.require_source_matches(paths, state)
        self.configure_forum(paths, "formalizing")
        workers = FormalWorkers(
            self, "bump", self.bump_state, self.bump_server, self.bump_representation,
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
                except SpawnCleanupError:
                    # Unclosed execution is infrastructure failure, not ordinary
                    # provider exhaustion or a mathematical repair rejection.
                    raise
                except Exception as exc:
                    self._console.print(f"[red]worker {name} failed: {exc!r}[/red]")
                workers.finish_worker(name, result, ended_normally)

        def retire_siblings(finished: 'dict') -> 'None':
            """Stop work on other declarations that the same migration repair completed."""
            current = self.bump_state.load_state(paths.forum)
            is_migration = bump_migration.is_migration
            if is_migration(current["formalization"].get("contract") or {}):
                # A repair can also clear a sibling's diagnostic. Use
                # the same inherited stop-and-preserve handoff for its
                # worker; do not let it submit obsolete private work.
                for task_id, task in current["formal_tasks"].items():
                    if task_id != finished["task_id"] and task.get("status") == "complete":
                        workers.retire_completed_task(task_id)

        return await workers.run_round(
            collect_finished, self.bump_jobs, retire_siblings=retire_siblings, cleanup_error_type=self.SpawnCleanupError,
        )

    def checkpoint_replan_worktrees(self, paths, assignments: 'dict', affected: 'set[str]') -> 'dict':
        """Preserve known obsolete work by commit/ref before a controller may refresh it."""
        return _runtime_core.checkpoint_replan_worktrees(
            self, self.bump_server, 'bump', paths, assignments, affected,
        )

    def refresh_replanned_worktrees(self, paths, assignments: 'dict', state: 'dict') -> 'dict':
        """Refresh only stopped, explicitly known assignments whose task revision changed."""
        return _runtime_core.refresh_replanned_worktrees(
            self, self.bump_server, self.bump_state, paths, assignments, state,
        )


bump_runtime = Runtime()


bump_jobs = bump_workspace
bump_scope = bump_project
worktree = bump_orchestrator
bump_paths = bump_spec.bump_paths
require_source_matches = bump_spec.require_source_matches
snapshot_sources = bump_spec.snapshot_sources
scope_bytes = bump_spec.scope_bytes
build_bump_mcp = bump_orchestrator.build_bump_mcp
dispatch = bump_orchestrator.dispatch
load_prompt = bump_orchestrator.load_prompt
mark_done = bump_orchestrator.mark_done
mark_phase = bump_orchestrator.mark_phase
resume_point = bump_orchestrator.resume_point
stop_requested = bump_orchestrator.stop_requested
configure_forum = bump_runtime.configure_forum
forum_brief = bump_runtime.forum_brief
recover_interrupted_formal_merges = bump_runtime.recover_interrupted_formal_merges
run_formalizing_runtime = bump_runtime.run_formalizing_runtime
write_formalization_plan = bump_runtime.write_formalization_plan
_merge_lock = bump_runtime._merge_lock
refresh_replanned_worktrees = bump_runtime.refresh_replanned_worktrees
run_source_repairs = bump_representation.run_source_repairs
persist_report = bump_representation.persist_report

_hooks = sys.modules[__name__]

PIPELINE = "bump"


def _formal_round_attempted(state: dict, previous_round: str | None) -> bool:
    """An empty scheduler pass is a blocker, not a spent proof attempt."""
    return _command_core._formal_round_attempted(
        'bump',
        state, previous_round,
    )


async def _run_retrospective(roster, paths) -> dict:
    """Run one retrospective and report its outcome independently of proof acceptance."""
    return await _command_core._run_retrospective(
        _hooks, build_bump_mcp, bump_state, 'bump', roster, paths,
    )


def _brief_provider(paths, profile: str):
    return lambda author: forum_brief(paths, profile, author)


def _prepare_bump_environment(
    root, *, validate_project: bool = True, baseline: dict | None = None,
) -> None:
    """Build the existing pinned project; never bootstrap or update its packages."""
    bump_jobs.terminate(root)
    if validate_project:
        click.echo("Validating Lean project...")
        scope_options = {"baseline": baseline} if baseline is not None else {}
        result = bump_contract.build_sources(
            root, full=True, task_id="resume-preflight", **scope_options)
        if result["returncode"]:
            raise ValueError("existing project failed validation: " + result["output"][-3000:])


async def _chunk_source(roster, paths, max_attempts: int | float) -> None:
    """Rotate failed executions; correct proposals inside their existing session."""
    from . import artifacts
    chunking_workspace = bump_orchestrator.chunking_workspace
    store_bytes = bump_spec.store_bytes
    read_chunking_draft = bump_runtime.read_chunking_draft
    prepare_chunking_draft = bump_runtime.prepare_chunking_draft
    seed_chunking_draft = bump_runtime.seed_chunking_draft
    chunking_diagnostic = bump_runtime.chunking_diagnostic
    return await _command_core._chunk_source(
        _hooks, artifacts, chunking_workspace, store_bytes, read_chunking_draft, prepare_chunking_draft,
        seed_chunking_draft, chunking_diagnostic, bump_contract, bump_state, 'bump', roster, paths,
        max_attempts,
    )


def _prepare_critic_snapshot(paths) -> bool:
    """Cache exact mechanical evidence for final or diagnostic critic retries."""
    return _command_core._prepare_critic_snapshot(_hooks, bump_contract, bump_state, paths)


def _accept_current_critic(paths) -> bool:
    """An LLM verdict is not authority to accept stale or edited sources."""
    return _command_core._accept_current_critic(_hooks, bump_contract, bump_state, paths)


async def _run_critic(roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one attempt with the selected critic."""
    return await _command_core._run_critic(
        _hooks, build_bump_mcp, bump_state, 'bump', roster, paths, critic=critic, attempt=attempt,
    )


async def _run_critics(roster, paths, max_attempts: int | float) -> None:
    """Rotate critics, each with its own attempt budget for the current gate."""
    return await _command_core._run_critics(_hooks, bump_state, roster, paths, max_attempts)


@click.command(name="bump")
@click.argument("version", required=False)
@click.option("--dependency", "dependency_values", multiple=True, help="Exact target dependency NAME=COMMIT or NAME=VERSION.")
@click.option("--continue", "continue_", is_flag=True, default=False, help="Resume this saved declaration migration.")
@click.option("--project-scope", type=click.Choice(["build", "all"]), default=None,
              help="Current default targets/import closure (build), or all current project modules.")
@click.option("--module", "modules", multiple=True, help="Also check this current project module (repeatable).")
@click.option("--lake-option", "lake_options", multiple=True, help="Consistent Lake configuration, e.g. --lake-option=-Kenv=dev.")
@click.option("--required-check", "required_checks", multiple=True, help="Required exact Lake argv as a JSON array; repeatable.")
@click.option("--architect", type=click.Choice(["auto", "off"]), default="off", hidden=True,
              help="Compatibility option; automatic dependency installation is no longer supported.")
async def bump(version=None, dependency_values=(), continue_=False, project_scope=None,
               architect="off", modules=(), lake_options=(), required_checks=()):
    """Migrate an existing Lean project using declaration-level compiler repairs."""

    if architect != "off":
        raise click.ClickException("Bump no longer automatically installs LeanArchitect; use explicit project dependencies.")
    paths = bump_paths(load_paths())
    paths.forum.mkdir(parents=True, exist_ok=True)
    with (paths.forum / "controller.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise click.ClickException("another Bump controller is already running in this project") from exc
        try:
            bump_project_checks = bump_planner
            checks = bump_project_checks.normalize([json.loads(value) for value in required_checks])
            pins = bump_dependencies.parse_dependency_pins(dependency_values)
            lake_args = bump_dependencies.checked_lake_args(lake_options)
            if checks and lake_args:
                raise ValueError("exact required project checks cannot be combined with configured Lake options")
            await _run_bump(paths, continue_, version, pins, project_scope=project_scope,
                            architect=architect, modules=modules or None, lake_args=lake_args or None, required_checks=checks)
        except (OSError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _assert_resume_jobs_closed(root: Path) -> None:
    assert_closed = bump_spawn.assert_closed
    assert_closed(root)


async def _run_bump(source_paths, continue_, version=None, dependency_pins=None, *, project_scope=None,
                    architect=None, modules=None, lake_args=None, required_checks=None):

    if architect not in {None, "off"}:
        raise click.ClickException("Bump no longer automatically installs LeanArchitect")
    max_attempts = _attempt_limit()
    saved_cwd = Path.cwd()
    paths = None
    try:
        if not continue_ and not version:
            raise click.ClickException("Fresh Bump requires an exact target Lean version.")
        # A configured team exists before dependency preparation starts. This
        # does not dispatch any model by itself.
        roster = load_roster(source_paths.agents_yaml, use_learned_strength=False)
        names = [agent.name.strip().casefold() for agent in roster.agents]
        if not names or any(not name for name in names) or len(names) != len(set(names)):
            raise click.ClickException("bump agent names must be nonempty and unique ignoring case")
        if continue_:
            paths = bump_setup.resume(source_paths, version, dependency_pins,
                                      project_scope=project_scope, modules=modules, lake_args=lake_args)
            _assert_resume_jobs_closed(paths.project_root)
        else:
            bump_setup._json(source_paths.unity / "state.json",
                                 {"command": "bump", "phase": "preparing"})
            (source_paths.unity / "stop-requested").unlink(missing_ok=True)
            paths = bump_setup.prepare(source_paths, version, dependency_pins or {},
                                      project_scope=project_scope or "build", modules=modules or (), lake_args=lake_args or ())
        root = paths.project_root
        os.chdir(root)
        if continue_:
            (paths.unity / "stop-requested").unlink(missing_ok=True)
        elif (source_paths.unity / "stop-requested").exists():
            (paths.unity / "stop-requested").touch()
        await bump_workflow.run(paths, roster, max_attempts=max_attempts, **({"required_checks": required_checks} if required_checks else {}))
        final_state = bump_tasks.load(paths.forum)
        bump_setup._json(source_paths.unity / "state.json",
                             {"command": "bump", "phase": "done" if final_state["phase"] == "complete" else final_state["phase"]})
        if final_state["phase"] == "complete":
            click.echo("bump complete: required target builds and primary migration review passed")
        else:
            click.echo("bump stopped: partial work and exact verification evidence retained")
    except BaseException:
        bump_setup._json(source_paths.unity / "state.json", {"command": "bump", "phase": "stopped"})
        raise
    finally:
        os.chdir(saved_cwd)


async def _run_migration_loop(roster, paths, max_attempts):
    """Keep the copied Formalize phase/retry loop after compiler task discovery."""
    root = paths.project_root
    try:
        attempts = 0
        while not stop_requested(root):
            state = bump_state.load_state(paths.forum)
            require_source_matches(paths, state)
            phase = state["phase"]
            if phase == "complete":
                break
            # Critic tools only queue changes. No integration workers remain here,
            # so the command can safely dispatch repairs or enter replanning.
            if phase == "critic":
                if bump_state.ready_source_issues(state):
                    state = await run_source_repairs(roster, paths, max_attempts)
                request = bump_state.pending_replan(state)
                if request:
                    with _merge_lock(root):
                        bump_state.begin_replan(paths.forum, request["request_id"])
                    continue
                if bump_state.open_source_issues(state):
                    raise click.ClickException("Source issues remain unresolved after repair attempts; review is incomplete")
            if phase == "chunking":
                await _chunk_source(roster, paths, max_attempts)
            elif phase == "formalizing":
                if attempts >= max_attempts:
                    raise click.ClickException(
                        f"bump exhausted MAX_ATTEMPTS={max_attempts} before formalization acceptance"
                    )
                before_round = (state["formalization"].get("last_round") or {}).get("round_id")
                state = await run_formalizing_runtime(
                    roster, paths, build_bump_mcp(paths, "formalizing"),
                    load_prompt("bump/FORMALIZING"),
                )
                # Replans/cancellation interrupt a round; they do not complete
                # one. The drained runtime is the authority on round endings.
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and _formal_round_attempted(state, before_round)):
                    attempts += 1
                if (not stop_requested(root) and state.get("phase") == "formalizing"
                        and not bump_state.pending_replan(state)
                        and not bump_state.open_source_issues(state)):
                    _prepare_critic_snapshot(paths)
            elif phase == "critic":
                await _run_critics(roster, paths, max_attempts)
            else:
                raise click.ClickException(f"unknown bump phase '{phase}'")
    except (OSError, ValueError, click.ClickException) as exc:
        _save_incomplete_report(paths)
        if isinstance(exc, click.ClickException):
            raise
        raise click.ClickException(str(exc)) from exc

    if stop_requested(root):
        _save_incomplete_report(paths)
        click.echo("bump stopped safely; rerun with --continue to resume")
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
    mark_done(paths, "bump")
    click.echo("bump complete: selected original Lean declarations preserved and migration accepted")
command = bump


def _save_incomplete_report(paths) -> None:
    try:
        persist_report(paths, accepted=False)
    except (OSError, ValueError) as exc:
        click.echo(f"Warning: could not persist incomplete formalization report: {exc}")
