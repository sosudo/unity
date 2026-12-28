"""Find an informal solution and review it before you verify it in Lean."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from threading import Event
from typing import TypedDict

import asyncclick as click
from pydantic import Field
from rich.console import Console

from . import artifacts, lake, library, worktree
from . import orchestrator as _shared_orchestrator
from . import spawn as _shared_spawn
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
from .orchestrator import (
    build_solve_mcp,
    dispatch,
    load_prompt,
    mark_done,
    mark_phase,
    resume_point,
    stop_requested,
)


class PlanValidationError(spec.PlanValidationError):
    """Report an error in the solve plan."""


class RequirementReview(_representation_core.RequirementReview):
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
    """Check the Solve input, task plans, file reservations and review data."""

    artifacts = artifacts
    spec = spec
    PlanValidationError = PlanValidationError
    RequirementReview = RequirementReview
    RepairReview = RepairReview
    SemanticReview = SemanticReview
    RepresentationRepairRequest = RepresentationRepairRequest
    RepresentationReview = RepresentationReview
    SourceDiagnosis = SourceDiagnosis
    PIPELINE = "solve"
    _validator = spec.SpecValidator("solve", PlanValidationError)
    _refs = _validator._refs
    _object = _validator._object
    normalize_requirements = _validator.normalize_requirements
    normalize_spec = _validator.normalize_spec
    normalize_outputs = _validator.normalize_outputs
    normalize_informal_nodes = _validator.normalize_informal_nodes

    def solve_paths(self, paths):
        """Solving and formalizing share solve's existing Forum and source tree."""
        return paths

    def problem_digest(self, paths) -> str:
        """Check the instructions and the names and contents of the supplied files."""
        try:
            scope = hashlib.sha256(paths.unity_md.read_bytes()).hexdigest()
        except OSError as exc:
            raise ValueError("solve requires the original UNITY.md problem") from exc
        root = paths.unity / "source"
        if root.is_symlink():
            raise ValueError("Solve cannot use a symbolic link as the source directory")
        documents = {}
        for path in root.rglob("*"):
            name = path.relative_to(root).as_posix()
            if path.is_symlink():
                raise ValueError(f"Solve cannot use a source link: {name}")
            if path.is_dir() or path.name == ".DS_Store":
                continue
            if name == "PROOF.tex" or re.fullmatch(r"drafts/[^/]+/PROOF\.tex", name):
                continue
            if not path.is_file():
                raise ValueError(f"Solve requires a regular source file: {name}")
            with path.open("rb") as stream:
                documents[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        # Preserve the previous identity for problems supplied in UNITY.md alone.
        return self.digest({"UNITY.md": scope, "source": documents}) if documents else scope

    def require_problem_matches(self, paths, state: dict) -> None:
        """Stop if the supplied problem changed during the run."""
        try:
            digest = self.problem_digest(paths)
        except OSError as exc:
            raise ValueError("Solve requires the original UNITY.md and source documents") from exc
        if digest != state.get("problem_sha256"):
            if digest == hashlib.sha256(paths.unity_md.read_bytes()).hexdigest():
                raise ValueError("solve UNITY.md changed; start a fresh run without --continue")
            raise ValueError("Solve instructions or source documents changed. Start a fresh run without --continue.")

    def source_digest(self, paths) -> 'str':
        """Digest only canonical accepted paper bytes, not changing agent drafts."""
        return hashlib.sha256((paths.unity / "source" / "PROOF.tex").read_bytes()).hexdigest()

    def snapshot_sources(self, paths) -> 'dict':
        """Return exact accepted provenance; never bless supplied drafts as a paper."""
        formal_source = solve_state.formal_source
        load_state = solve_state.load_state

        state = load_state(paths.forum)
        self.require_source_matches(paths, state)
        return formal_source(state)

    def _checked_artifact(self, paths, item: dict) -> bytes:
        """Read the artifact and check its recorded hash."""
        payload = self.artifacts.artifact_bytes(paths.artifacts, item["artifact_id"])
        if hashlib.sha256(payload).hexdigest() != item["sha256"]:
            raise ValueError("accepted solution artifact hash does not match candidate state")
        return payload

    def checked_paper(self, paths, candidate: dict) -> bytes:
        """Check the accepted components and the complete paper before publication."""
        for item in candidate.get("components", ()):
            self._checked_artifact(paths, item)
        return self._checked_artifact(paths, candidate)

    def source_matches(self, paths, state: 'dict') -> 'bool':
        """Check accepted immutable artifact/components and canonical paper bytes."""
        try:
            source = solve_state.formal_source(state)
            if not source or self.source_digest(paths) != source["sha256"]:
                return False
            for item in source["source_refs"]:
                self._checked_artifact(paths, item)
            return True
        except (KeyError, OSError, ValueError):
            return False

    def require_source_matches(self, paths, state: 'dict') -> 'None':
        """Formalization requires the same problem and independently accepted paper."""
        self.require_problem_matches(paths, state)
        if not self.source_matches(paths, state):
            raise ValueError("solve formalization requires exact accepted PROOF.tex and artifacts; "
                             "restore the accepted paper or use propose_source_fix/reopen_solving")


solve_spec = Spec()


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
    """Store the Solve state. Keep the review of the informal solution separate from the review of its
Lean proof."""

    PIPELINE = "solve"
    inputs = solve_spec
    RepresentationRepairRequest = solve_spec.RepresentationRepairRequest
    SemanticReview = solve_spec.SemanticReview
    digest = staticmethod(solve_spec.digest)
    informal_interpretation_hash = staticmethod(solve_spec.informal_interpretation_hash)
    normalize_informal_nodes = solve_spec.normalize_informal_nodes
    normalize_outputs = solve_spec.normalize_outputs
    normalize_requirements = solve_spec.normalize_requirements
    normalize_spec = solve_spec.normalize_spec
    task_spec_hash = staticmethod(solve_spec.task_spec_hash)
    ChunkReplacement = ChunkReplacement
    ChunkRefinement = ChunkRefinement

    SCHEMA_VERSION = 6
    PHASES = {"solving", "solution_review", "chunking", "formalizing", "critic", "complete"}
    STRATEGY_PHASES = {"solving", "formalizing"}
    STRATEGY_STATUSES = {"registered", "claimed", "paused", "incorrect", "succeeded", "cancelled"}
    INFORMAL_TASK_STATUSES = {"open", "result_available", "resolved", "blocked", "superseded", "cancelled"}
    INFORMAL_RESULT_STATUSES = {"submitted", "supported", "objected", "incorporated", "superseded"}
    SOLUTION_STATUSES = {"open", "review", "accepted"}
    FORMAL_STATUSES = {"waiting", "active", "review", "approval_pending", "accepted"}
    _ACTIVE_STRATEGIES = {"registered", "claimed", "paused"}

    def load_state(self, forum_dir: 'Path') -> 'dict':
        return self._read_unlocked(Path(forum_dir))

    def independent_reviewers(self, record: 'dict', verdict: 'str') -> 'set[str]':
        producer = self.author_key(record.get("author"))
        return {
            self.author_key(review.get("author"))
            for review in record.get("reviews", [])
            if review.get("verdict") == verdict
            and self.author_key(review.get("author"))
            and self.author_key(review.get("author")) != producer
        }

    def formal_source(self, state: 'dict') -> 'dict':
        """Bind formalization to independently accepted paper bytes, never drafts."""
        solution = state.get("solution", {})
        candidate = state.get("solution_candidates", {}).get(solution.get("accepted_candidate"), {})
        if solution.get("status") != "accepted" or candidate.get("status") != "accepted":
            return {}
        return {
            "kind": "accepted_solution",
            "candidate_id": candidate["candidate_id"],
            "sha256": candidate["sha256"],
            "artifact_id": candidate["artifact_id"],
            "source_refs": [{"ref_id": f"paper:{candidate['candidate_id']}",
                             "kind": "complete_paper", "path": ".unity/source/PROOF.tex",
                             "artifact_id": candidate["artifact_id"], "sha256": candidate["sha256"]},
                            *[{"ref_id": part["result_id"], "kind": part.get("kind", "component"),
                               "artifact_id": part["artifact_id"], "sha256": part["sha256"]}
                              for part in candidate.get("components", [])]],
        }

    def strategy_is_current(self, state: 'dict', strategy: 'dict') -> 'bool':
        if strategy.get("phase") == "solving":
            return strategy.get("phase_revision") == state["solution"].get("revision")
        if strategy.get("phase") != "formalizing":
            return False
        source = self.formal_source(state)
        if (strategy.get("solution_candidate") != source.get("candidate_id")
                or strategy.get("solution_sha256") != source.get("sha256")):
            return False
        target = strategy.get("target")
        if not target:
            return strategy.get("phase_revision") == state["formalization"].get("revision")
        task = state.get("formal_tasks", {}).get(target, {})
        return bool(task and type(task.get("revision")) is int and task["revision"] > 0
                    and strategy.get("task_revision") == task["revision"])

    def initialize(self, forum_dir: 'Path', problem_sha256: 'str', main_sha: 'str', *, reset: 'bool' = False) -> 'dict':
        if not self._ARTIFACT_SHA_RE.fullmatch(problem_sha256):
            raise ValueError("problem_sha256 must be a full SHA-256")
        with self.transaction(forum_dir) as state:
            if reset or not state.get("run_id"):
                state.clear()
                state.update(self._default_state())
                state["run_id"] = self._id("solve")
                state["problem_sha256"] = problem_sha256
                state["formalization"]["main_sha"] = main_sha
                self._event(state, "solve_initialized", problem_sha256=problem_sha256, main_sha=main_sha)
            elif state.get("problem_sha256") != problem_sha256:
                raise ValueError(
                    "UNITY.md changed since this solve run began; start a fresh run without --continue"
                )
        return self.load_state(forum_dir)

    def create_informal_task(
        self, forum_dir: 'Path',
        author: 'str',
        kind: 'str',
        title: 'str',
        description: 'str',
        *,
        parent_id: 'str' = "",
        dependencies: 'list[str] | None' = None,
    ) -> 'dict':
        kind = self._key(self._text(kind, "kind", 80))
        title = self._text(title, "title", 200)
        description = self._text(description, "description")
        with self.transaction(forum_dir) as state:
            if state["phase"] != "solving":
                raise ValueError("informal tasks can only be created during solving")
            if parent_id and parent_id not in state["informal_tasks"]:
                raise ValueError(f"unknown parent task '{parent_id}'")
            dependencies = list(dict.fromkeys(dependencies or []))
            unknown = [item for item in dependencies if item not in state["informal_tasks"]]
            if unknown:
                raise ValueError("unknown informal-task dependencies: " + ", ".join(unknown))
            title_key = self._key(title)
            for existing in state["informal_tasks"].values():
                if (
                    existing.get("solution_revision") == state["solution"]["revision"]
                    and existing.get("kind") == kind
                    and existing.get("title_key") == title_key
                    and existing.get("parent_id") == (parent_id or None)
                    and existing.get("status") not in {"superseded", "cancelled"}
                ):
                    return {"status": "duplicate", "task": existing}
            task_id = self._id("task")
            item = {
                "task_id": task_id,
                "kind": kind,
                "author": self._text(author, "author", 100),
                "title": title,
                "title_key": title_key,
                "description": description,
                "parent_id": parent_id or None,
                "dependencies": dependencies,
                "status": "open",
                "resolved_result": None,
                "solution_revision": state["solution"]["revision"],
                "created_at": time.time(),
                "updated_at": time.time(),
            }
            state["informal_tasks"][task_id] = item
            self._event(state, "informal_task_created", task_id=task_id, task_kind=kind,
                   author=author, dependencies=dependencies)
        return {"status": "created", "task": item}

    def create_subgoal(
        self, forum_dir: 'Path',
        author: 'str',
        title: 'str',
        description: 'str',
        *,
        parent_id: 'str' = "",
        dependencies: 'list[str] | None' = None,
    ) -> 'dict':
        """Compatibility alias for the initial solve-specific Forum API."""
        return self.create_informal_task(
            forum_dir, author, "subgoal", title, description,
            parent_id=parent_id, dependencies=dependencies,
        )["task"]

    def ready_informal_tasks(self, state: 'dict') -> 'list[dict]':
        tasks = state.get("informal_tasks", {})
        revision = state.get("solution", {}).get("revision")
        return [
            task for task in tasks.values()
            if task.get("solution_revision") == revision
            and task.get("status") == "open"
            and all(tasks.get(dep, {}).get("status") == "resolved"
                    for dep in task.get("dependencies", []))
        ]

    def register_strategy(
        self, forum_dir: 'Path',
        author: 'str',
        description: 'str',
        *,
        target: 'str' = "",
        family: 'str' = "",
        central_claim: 'str' = "",
    ) -> 'dict':
        description = self._text(description, "description")
        family_key = self._key(family)
        claim_key = self._key(central_claim)
        with self.transaction(forum_dir) as state:
            phase = state["phase"]
            if phase not in self.STRATEGY_PHASES:
                raise ValueError("strategies can only be registered during solving or formalizing")
            revision = (
                state["solution"]["revision"] if phase == "solving"
                else state["formalization"]["revision"]
            )
            if target:
                collection = state["informal_tasks"] if phase == "solving" else state["formal_tasks"]
                if target not in collection:
                    raise ValueError(f"unknown {phase} target '{target}'")
                expected_status = "open" if phase == "solving" else "pending"
                if collection[target].get("status") != expected_status:
                    raise ValueError(
                        f"{phase} target '{target}' is {collection[target].get('status')}, "
                        "not accepting new strategies"
                    )
            description_key = re.sub(r"\s+", " ", description.casefold()).strip()
            for existing in state["strategies"].values():
                if (
                    existing.get("phase") == phase
                    and self.strategy_is_current(state, existing)
                    and existing.get("target", "") == target
                    and existing.get("status") in self._ACTIVE_STRATEGIES
                    and (
                        (family_key and existing.get("family_key") == family_key)
                        or (claim_key and existing.get("central_claim_key") == claim_key)
                        or existing.get("description_key") == description_key
                    )
                ):
                    return {"status": "duplicate", "strategy": existing}
            strategy_id = self._id("strategy")
            strategy = {
                "strategy_id": strategy_id,
                "phase": phase,
                "phase_revision": revision,
                "task_revision": state["formal_tasks"].get(target, {}).get("revision") if phase == "formalizing" else None,
                "solution_candidate": self.formal_source(state).get("candidate_id") if phase == "formalizing" else None,
                "solution_sha256": self.formal_source(state).get("sha256") if phase == "formalizing" else None,
                "target": target,
                "description": description,
                "description_key": description_key,
                "family": self._text(family, "family", 120, required=False),
                "family_key": family_key,
                "central_claim": self._text(central_claim, "central_claim", 300, required=False),
                "central_claim_key": claim_key,
                "creator": self._text(author, "author", 100),
                "owner": None,
                "assistants": [],
                "status": "registered",
                "created_at": time.time(),
                "updated_at": time.time(),
            }
            state["strategies"][strategy_id] = strategy
            self._event(state, "strategy_registered", strategy_id=strategy_id, author=author,
                   phase=phase, target=target)
        return {"status": "registered", "strategy": strategy}

    def claim_strategy(self, forum_dir: 'Path', strategy_id: 'str', author: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            strategy = state["strategies"].get(strategy_id)
            if not strategy:
                raise ValueError(f"unknown strategy '{strategy_id}'")
            if strategy["phase"] != state["phase"]:
                raise ValueError("strategy belongs to a different phase")
            if not self.strategy_is_current(state, strategy):
                raise ValueError("strategy belongs to an obsolete revision")
            active_owned = next((
                item for item in state["strategies"].values()
                if item.get("strategy_id") != strategy_id
                and item.get("phase") == strategy["phase"]
                and self.author_key(item.get("owner")) == self.author_key(author)
                and item.get("status") == "claimed"
            ), None)
            if active_owned is not None:
                return {
                    "status": "agent_busy",
                    "strategy": strategy,
                    "active_strategy": active_owned,
                }
            if strategy["status"] == "claimed":
                if self.author_key(strategy["owner"]) == self.author_key(author):
                    return {"status": "claimed", "strategy": strategy, "idempotent": True}
                return {"status": "conflict", "strategy": strategy, "owner": strategy["owner"]}
            if strategy["status"] != "registered":
                raise ValueError(f"strategy is {strategy['status']}, not claimable")
            target_task = state["informal_tasks"].get(strategy.get("target", ""), {})
            if strategy["phase"] == "solving" and target_task.get("kind") == "synthesis":
                active_synthesis = next((
                    item for item in state["strategies"].values()
                    if item.get("strategy_id") != strategy_id
                    and item.get("phase") == "solving"
                    and item.get("target") == strategy.get("target")
                    and item.get("status") == "claimed"
                ), None)
                if active_synthesis is not None:
                    return {
                        "status": "task_conflict",
                        "strategy": strategy,
                        "task": target_task,
                        "active_strategy": active_synthesis,
                        "owner": active_synthesis.get("owner"),
                    }
            strategy["status"] = "claimed"
            strategy["owner"] = self._text(author, "author", 100)
            if strategy["phase"] == "formalizing":
                strategy["attempted_by"] = sorted(set(strategy.get("attempted_by", [])) | {self.author_key(author)})
            strategy["updated_at"] = time.time()
            self._event(state, "strategy_claimed", strategy_id=strategy_id, author=author,
                   phase=strategy["phase"], target=strategy["target"])
            if (
                strategy["phase"] == "solving"
                and state["informal_tasks"].get(strategy["target"], {}).get("kind") == "synthesis"
            ):
                self._event(state, "synthesis_started", strategy_id=strategy_id,
                       task_id=strategy["target"], author=author)
        return {"status": "claimed", "strategy": strategy}

    def assist_strategy(self, forum_dir: 'Path', strategy_id: 'str', author: 'str', contribution: 'str' = "") -> 'dict':
        with self.transaction(forum_dir) as state:
            strategy = state["strategies"].get(strategy_id)
            if (not strategy or strategy.get("status") != "claimed"
                    or (strategy.get("phase") == "formalizing" and
                        (state["phase"] != "formalizing" or not self.strategy_is_current(state, strategy)))):
                raise ValueError("strategy is not actively claimed")
            if not self.participates(strategy, author):
                strategy["assistants"].append(self._text(author, "author", 100))
            if strategy.get("phase") == "formalizing":
                strategy["attempted_by"] = sorted(set(strategy.get("attempted_by", [])) | {self.author_key(author)})
            strategy["updated_at"] = time.time()
            self._event(state, "strategy_assisted", strategy_id=strategy_id, author=author,
                   phase=strategy["phase"], target=strategy["target"],
                   contribution=self._text(contribution, "contribution", 1000, required=False))
        return {"status": "assisting", "strategy": strategy}

    def release_strategy(
        self, forum_dir: 'Path',
        strategy_id: 'str',
        author: 'str',
        *,
        reason: 'str' = "",
        incorrect: 'bool' = False,
    ) -> 'dict':
        with self.transaction(forum_dir) as state:
            strategy = state["strategies"].get(strategy_id)
            if not strategy:
                raise ValueError(f"unknown strategy '{strategy_id}'")
            if self.author_key(strategy.get("owner")) != self.author_key(author):
                raise ValueError("only the strategy owner can release it")
            if strategy.get("phase") == "formalizing":
                strategy["attempted_by"] = sorted(set(strategy.get("attempted_by", [])) | {self.author_key(author)})
            strategy["status"] = "incorrect" if incorrect else "registered"
            strategy["owner"] = None
            strategy["updated_at"] = time.time()
            self._event(state, "strategy_incorrect" if incorrect else "strategy_released",
                   strategy_id=strategy_id, author=author,
                   reason=self._text(reason, "reason", 2000, required=incorrect))
        return {"status": strategy["status"], "strategy": strategy}

    def submit_informal_result(
        self, forum_dir: 'Path',
        author: 'str',
        task_id: 'str',
        strategy_id: 'str',
        artifact_id: 'str',
        sha256: 'str',
        source_path: 'str',
        summary: 'str',
        *,
        kind: 'str' = "",
        supersedes: 'str' = "",
    ) -> 'dict':
        """Publish one immutable mathematical or paper component."""
        if not self._ARTIFACT_SHA_RE.fullmatch(sha256):
            raise ValueError("sha256 must be a full SHA-256")
        with self.transaction(forum_dir) as state:
            if state["phase"] != "solving":
                raise ValueError("informal results can only be submitted during solving")
            task = state["informal_tasks"].get(task_id)
            if not task or task.get("solution_revision") != state["solution"]["revision"]:
                raise ValueError("informal result targets an unknown or stale task")
            if task.get("status") in {"superseded", "cancelled"}:
                raise ValueError(f"informal task is {task['status']}")
            strategy = state["strategies"].get(strategy_id)
            if (
                not strategy
                or strategy.get("phase") != "solving"
                or strategy.get("target") != task_id
                or strategy.get("phase_revision") != state["solution"]["revision"]
            ):
                raise ValueError("result strategy does not target this informal task")
            if not self.participates(strategy, author):
                raise ValueError("result author does not own or assist the strategy")
            if supersedes:
                old = state["informal_results"].get(supersedes)
                if not old or old.get("task_id") != task_id:
                    raise ValueError("superseded result must belong to the same task")
            for existing in state["informal_results"].values():
                if existing.get("task_id") != task_id:
                    continue
                if (
                    existing.get("sha256") == sha256
                    and existing.get("status") in {"submitted", "supported", "incorporated"}
                ):
                    return {"status": "duplicate", "result": existing}
                if existing.get("status") in {"submitted", "supported", "incorporated"}:
                    return {"status": "conflict", "result": existing}
            if strategy.get("status") != "claimed":
                raise ValueError("result strategy is no longer actively claimed")
            self._require_dependencies(state, task)
            result_id = self._id("result")
            result = {
                "result_id": result_id,
                "task_id": task_id,
                "strategy_id": strategy_id,
                "author": self._text(author, "author", 100),
                "kind": self._key(kind) or task.get("kind", "component"),
                "artifact_id": self._text(artifact_id, "artifact_id", 100),
                "sha256": sha256,
                "source_path": self._text(source_path, "source_path", 1000),
                "summary": self._text(summary, "summary", 3000),
                "solution_revision": state["solution"]["revision"],
                "supersedes": supersedes or None,
                "status": "submitted",
                "reviews": [],
                "created_at": time.time(),
            }
            if supersedes:
                state["informal_results"][supersedes]["status"] = "superseded"
            state["informal_results"][result_id] = result
            task["status"] = "result_available"
            task["updated_at"] = time.time()
            for item in state["strategies"].values():
                if (
                    item.get("phase") == "solving"
                    and item.get("target") == task_id
                    and item.get("status") in self._ACTIVE_STRATEGIES
                ):
                    item["paused_from"] = item["status"]
                    item["status"] = "paused"
            self._event(state, "informal_result_submitted", result_id=result_id,
                   task_id=task_id, author=author, strategy_id=strategy_id)
        return {"status": "submitted", "result": result}

    def review_informal_result(
        self, forum_dir: 'Path',
        result_id: 'str',
        author: 'str',
        verdict: 'str',
        review: 'str',
    ) -> 'dict':
        verdict = verdict.strip().casefold()
        if verdict not in {"support", "object"}:
            raise ValueError("verdict must be support or object")
        with self.transaction(forum_dir) as state:
            if state["phase"] != "solving":
                raise ValueError("component review is closed; review the submitted paper instead")
            result = state["informal_results"].get(result_id)
            if not result or result.get("status") not in {"submitted", "supported"}:
                raise ValueError("informal result is not reviewable")
            task = state["informal_tasks"][result["task_id"]]
            if (
                task.get("solution_revision") != state["solution"]["revision"]
                or task.get("status") in {"superseded", "cancelled"}
            ):
                raise ValueError("informal result targets a stale or closed task")
            if self.author_key(result.get("author")) == self.author_key(author):
                raise ValueError("authors cannot review their own informal result")
            if any(
                self.author_key(item.get("author")) == self.author_key(author)
                for item in result.get("reviews", [])
            ):
                raise ValueError("reviewer already reviewed this informal result")
            if verdict == "support":
                self._require_dependencies(state, task)
            item = {
                "review_id": self._id("result-review"),
                "author": self._text(author, "author", 100),
                "verdict": verdict,
                "review": self._text(review, "review", 3000),
                "timestamp": time.time(),
            }
            result["reviews"].append(item)
            if verdict == "support":
                result["status"] = "supported"
                task["status"] = "resolved"
                task["resolved_result"] = result_id
                for strategy in state["strategies"].values():
                    if (
                        strategy.get("phase") == "solving"
                        and strategy.get("target") == task["task_id"]
                        and strategy.get("status") in self._ACTIVE_STRATEGIES
                    ):
                        strategy["status"] = (
                            "succeeded" if strategy["strategy_id"] == result["strategy_id"]
                            else "cancelled"
                        )
                        strategy.pop("paused_from", None)
                for obstacle in state["obstacles"].values():
                    if obstacle.get("status") == "open" and obstacle.get("target") == task["task_id"]:
                        obstacle["status"] = "resolved"
                        obstacle["resolved_by"] = result_id
                if task.get("kind") == "counterexample_check" and task.get("parent_id"):
                    parent = state["informal_tasks"].get(task["parent_id"])
                    if parent and parent.get("status") not in {"resolved", "superseded", "cancelled"}:
                        parent["status"] = "superseded"
                        parent["superseded_by"] = result_id
                        parent["supersession_reason"] = (
                            f"supported counterexample check {task['task_id']}"
                        )
                        parent["updated_at"] = time.time()
                        for strategy in state["strategies"].values():
                            if (
                                strategy.get("phase") == "solving"
                                and strategy.get("target") == parent["task_id"]
                                and strategy.get("status") in self._ACTIVE_STRATEGIES
                            ):
                                strategy["status"] = "cancelled"
                                strategy["cancellation_reason"] = parent["supersession_reason"]
                                strategy["updated_at"] = time.time()
                        self._event(
                            state,
                            "informal_task_superseded",
                            task_id=parent["task_id"],
                            superseded_by=result_id,
                            reason=parent["supersession_reason"],
                        )
                self._event(state, "informal_task_resolved", task_id=task["task_id"],
                       result_id=result_id, author=author)
            else:
                result["status"] = "objected"
                task["status"] = "open"
                task["resolved_result"] = None
                for strategy in state["strategies"].values():
                    if (
                        strategy.get("phase") == "solving"
                        and strategy.get("target") == task["task_id"]
                        and strategy.get("status") == "paused"
                    ):
                        strategy["status"] = strategy.pop("paused_from", "registered")
                self._event(state, "informal_task_reopened", task_id=task["task_id"],
                       result_id=result_id, author=author, reason=review[:1000])
                self._invalidate_dependents(
                    state, task["task_id"], f"dependency result {result_id} was objected to",
                )
            task["updated_at"] = time.time()
            self._event(state, f"informal_result_{'supported' if verdict == 'support' else 'objected'}",
                   result_id=result_id, task_id=task["task_id"], author=author,
                   review=review[:1000])
        return {"result": result, "review": item, "task": task}

    def _require_component(
        self, state: 'dict', result_id: 'str', ancestors: 'frozenset[str]' = frozenset(),
    ) -> 'dict':
        result = state["informal_results"].get(result_id)
        if (
            not result
            or result.get("status") not in {"supported", "incorporated"}
            or any(review.get("verdict") == "object" for review in result.get("reviews", []))
            or not self.independent_reviewers(result, "support")
        ):
            raise ValueError(f"component '{result_id}' is unavailable")
        if result_id in ancestors:
            raise ValueError("component dependencies contain a cycle")
        task = state["informal_tasks"].get(result["task_id"])
        if not task:
            raise ValueError(f"component '{result_id}' has no producer task")
        # Earlier incorporated components remain usable in an accepted-paper spot fix.
        # Their producer tasks belong to the previous revision and may be superseded.
        for dependency in task.get("dependencies", []):
            dependency_result = state["informal_tasks"].get(dependency, {}).get("resolved_result")
            if not dependency_result:
                raise ValueError(f"unresolved component dependency '{dependency}'")
            self._require_component(state, dependency_result, ancestors | {result_id})
        return result

    def _require_dependencies(self, state: 'dict', task: 'dict') -> 'None':
        for dependency in task.get("dependencies", []):
            prerequisite = state["informal_tasks"].get(dependency, {})
            if prerequisite.get("status") != "resolved":
                raise ValueError(f"dependency '{dependency}' is not resolved")
            self._require_component(state, prerequisite.get("resolved_result", ""))

    def _invalidate_dependents(self, state: 'dict', source_task: 'str', reason: 'str') -> 'None':
        tasks = state["informal_tasks"]
        affected = {source_task}
        while True:
            more = {
                task_id for task_id, task in tasks.items()
                if task_id not in affected
                and task.get("solution_revision") == state["solution"]["revision"]
                and task.get("status") not in {"superseded", "cancelled"}
                and affected.intersection(task.get("dependencies", []))
            }
            if not more:
                break
            affected |= more
        for task_id in affected - {source_task}:
            tasks[task_id].update(
                status="open", resolved_result=None,
                invalidation_reason=reason, updated_at=time.time(),
            )
            for result in state["informal_results"].values():
                if (
                    result.get("task_id") == task_id
                    and result.get("status") in {"submitted", "supported", "incorporated"}
                ):
                    result.update(status="superseded", supersession_reason=reason)
            for strategy in state["strategies"].values():
                if (
                    strategy.get("phase") == "solving"
                    and strategy.get("target") == task_id
                    and strategy.get("status") in self._ACTIVE_STRATEGIES
                ):
                    strategy.update(status="cancelled", cancellation_reason=reason)
            self._event(state, "informal_task_invalidated", task_id=task_id, reason=reason)

    def submit_solution_candidate(
        self, forum_dir: 'Path',
        author: 'str',
        artifact_id: 'str',
        sha256: 'str',
        source_path: 'str',
        *,
        strategy_id: 'str' = "",
        notes: 'str' = "",
        supersedes: 'str' = "",
        replace_accepted: 'bool' = False,
        component_ids: 'list[str] | None' = None,
    ) -> 'dict':
        if not self._ARTIFACT_SHA_RE.fullmatch(sha256):
            raise ValueError("sha256 must be a full SHA-256")
        with self.transaction(forum_dir) as state:
            phase = state["phase"]
            if phase != "solving" and not replace_accepted:
                raise ValueError("solution candidates can only be submitted during solving")
            if replace_accepted:
                previous_accepted = state["solution"].get("accepted_candidate")
                if not previous_accepted:
                    raise ValueError("there is no accepted solution to replace")
                supersedes = supersedes or previous_accepted
                previous_components = list(
                    state["solution_candidates"].get(previous_accepted, {}).get("components", [])
                )
                self._reopen_solution_in_tx(state, author, notes or "source correction proposed")
                if component_ids is None:
                    component_ids = [item["result_id"] for item in previous_components]
            if not supersedes:
                rejected = [
                    item for item in state["solution_candidates"].values()
                    if item.get("status") == "rejected"
                    and item.get("solution_revision") == state["solution"]["revision"]
                ]
                if rejected:
                    supersedes = max(rejected, key=lambda item: item.get("created_at", 0))["candidate_id"]
            current_id = state["solution"].get("current_candidate")
            if current_id:
                current = state["solution_candidates"].get(current_id, {})
                if current.get("status") in {"submitted", "review"}:
                    if (
                        current.get("sha256") == sha256
                        and self.author_key(current.get("author")) == self.author_key(author)
                    ):
                        return {"status": "submitted", "candidate": current, "idempotent": True}
                    return {"status": "conflict", "candidate": current}
            if strategy_id:
                strategy = state["strategies"].get(strategy_id)
                if not strategy or strategy.get("phase") != "solving":
                    raise ValueError("candidate strategy is not a solving strategy")
                if not self.participates(strategy, author):
                    raise ValueError("candidate author does not own or assist the strategy")
            if supersedes and supersedes not in state["solution_candidates"]:
                raise ValueError(f"unknown superseded candidate '{supersedes}'")
            if component_ids is None:
                component_ids = [
                    result_id for result_id, result in state["informal_results"].items()
                    if result.get("solution_revision") == state["solution"]["revision"]
                    and result.get("status") in {"supported", "incorporated"}
                ]
            component_ids = list(dict.fromkeys(component_ids))
            components = []
            for result_id in component_ids:
                result = self._require_component(state, result_id)
                components.append({
                    "result_id": result_id,
                    "task_id": result["task_id"],
                    "artifact_id": result["artifact_id"],
                    "sha256": result["sha256"],
                    "kind": result.get("kind", "component"),
                    "summary": result.get("summary", ""),
                })
            candidate_id = self._id("solution")
            candidate = {
                "candidate_id": candidate_id,
                "author": self._text(author, "author", 100),
                "artifact_id": self._text(artifact_id, "artifact_id", 100),
                "sha256": sha256,
                "source_path": source_path,
                "strategy_id": strategy_id or None,
                "notes": self._text(notes, "notes", 2000, required=False),
                "supersedes": supersedes or None,
                "components": components,
                "solution_revision": state["solution"]["revision"],
                "status": "review",
                "reviews": [],
                "created_at": time.time(),
            }
            state["solution_candidates"][candidate_id] = candidate
            state["solution"]["current_candidate"] = candidate_id
            state["solution"]["status"] = "review"
            state["phase"] = "solution_review"
            for strategy in state["strategies"].values():
                if strategy.get("phase") == "solving" and strategy.get("status") in self._ACTIVE_STRATEGIES:
                    strategy["paused_from"] = strategy["status"]
                    strategy["status"] = "paused"
            self._event(state, "solution_candidate_submitted", candidate_id=candidate_id,
                   author=author, sha256=sha256)
        return {"status": "submitted", "candidate": candidate}

    def review_solution_candidate(
        self, forum_dir: 'Path',
        candidate_id: 'str',
        author: 'str',
        verdict: 'str',
        review: 'str',
        *,
        evidence: 'str' = "",
        issues: 'list[dict] | None' = None,
    ) -> 'dict':
        verdict = verdict.strip().casefold()
        if verdict not in {"approve", "object"}:
            raise ValueError("verdict must be approve or object")
        with self.transaction(forum_dir) as state:
            candidate = state["solution_candidates"].get(candidate_id)
            if not candidate or candidate.get("status") != "review":
                raise ValueError("candidate is not under review")
            if self.author_key(candidate["author"]) == self.author_key(author):
                raise ValueError("candidate authors cannot review their own candidate")
            if any(
                self.author_key(item["author"]) == self.author_key(author)
                for item in candidate["reviews"]
            ):
                raise ValueError("reviewer already submitted a verdict for this candidate")
            item = {
                "review_id": self._id("review"),
                "author": self._text(author, "author", 100),
                "verdict": verdict,
                "review": self._text(review, "review"),
                "evidence": self._text(evidence, "evidence", 4000, required=False),
                "timestamp": time.time(),
                "issues": [],
            }
            if verdict == "object":
                raw_issues = issues or [{"kind": "general", "description": review}]
                for raw in raw_issues:
                    if not isinstance(raw, dict):
                        raise ValueError("each review issue must be an object")
                    issue_id = self._id("issue")
                    component_ids = list(dict.fromkeys(raw.get("component_ids") or []))
                    candidate_components = {part["result_id"] for part in candidate.get("components", [])}
                    unknown = [part for part in component_ids if part not in candidate_components]
                    if unknown:
                        raise ValueError("review issue names unknown candidate components: " + ", ".join(unknown))
                    issue = {
                        "issue_id": issue_id,
                        "candidate_id": candidate_id,
                        "kind": self._key(raw.get("kind") or "general"),
                        "description": self._text(raw.get("description") or review, "issue description", 3000),
                        "component_ids": component_ids,
                        "author": self._text(author, "author", 100),
                        "status": "open",
                        "solution_revision": state["solution"]["revision"],
                        "repair_task": None,
                        "created_at": time.time(),
                    }
                    component_task_by_result = {
                        part["result_id"]: part["task_id"]
                        for part in candidate.get("components", [])
                    }
                    repair_dependencies = list(dict.fromkeys(
                        component_task_by_result[result_id]
                        for result_id in component_ids
                        if result_id in component_task_by_result
                    ))
                    task_id = self._id("task")
                    task = {
                        "task_id": task_id,
                        "kind": "paper_edit" if issue["kind"] == "exposition" else "review_fix",
                        "author": author,
                        "title": f"Repair {issue['kind']} in {candidate_id}",
                        "title_key": self._key(f"repair {issue['kind']} {candidate_id}"),
                        "description": issue["description"],
                        "parent_id": None,
                        "dependencies": repair_dependencies,
                        "status": "open",
                        "resolved_result": None,
                        "solution_revision": state["solution"]["revision"],
                        "candidate_id": candidate_id,
                        "review_issue_id": issue_id,
                        "created_at": time.time(),
                        "updated_at": time.time(),
                    }
                    issue["repair_task"] = task_id
                    state["review_issues"][issue_id] = issue
                    state["informal_tasks"][task_id] = task
                    item["issues"].append(issue_id)
                    self._event(state, "review_issue_created", issue_id=issue_id,
                           candidate_id=candidate_id, task_id=task_id, issue_kind=issue["kind"])
            candidate["reviews"].append(item)
            self._event(state, "solution_candidate_reviewed", candidate_id=candidate_id,
                   author=author, verdict=verdict)
        return {"candidate": candidate, "review": item}

    def accept_solution_candidate(self, forum_dir: 'Path', candidate_id: 'str', author: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            candidate = state["solution_candidates"].get(candidate_id)
            if not candidate or candidate.get("status") != "review":
                raise ValueError("candidate is not reviewable")
            if (
                state["phase"] != "solution_review"
                or state["solution"].get("current_candidate") != candidate_id
            ):
                raise ValueError("candidate is no longer the current paper under review")
            if not self.independent_reviewers(candidate, "approve"):
                raise ValueError("candidate has no independent approval")
            if any(item.get("verdict") == "object" for item in candidate["reviews"]):
                raise ValueError("candidate has an unresolved objection")
            for part in candidate.get("components", []):
                result = self._require_component(state, part["result_id"])
                if (
                    result["sha256"] != part["sha256"]
                    or result["artifact_id"] != part["artifact_id"]
                ):
                    raise ValueError(f"component '{part['result_id']}' changed")
            candidate["status"] = "accepted"
            candidate["accepted_at"] = time.time()
            state["solution"].update({
                "status": "accepted",
                "accepted_candidate": candidate_id,
                "current_candidate": candidate_id,
                "previous_candidate": state["solution"].get("previous_candidate"),
                "reopen_reason": "",
            })
            state["phase"] = "chunking"
            included = {item["result_id"] for item in candidate.get("components", [])}
            for result_id in included:
                result = state["informal_results"].get(result_id)
                if result:
                    result["status"] = "incorporated"
                    task = state["informal_tasks"].get(result.get("task_id"), {})
                    task["status"] = "resolved"
                    task["resolved_result"] = result_id
                    task["updated_at"] = time.time()
            for obstacle in state["obstacles"].values():
                if obstacle.get("status") == "open" and obstacle.get("phase") == "solving":
                    obstacle["status"] = "resolved"
                    obstacle["resolved_by"] = candidate_id
            lineage: 'set[str]' = set()
            ancestor = candidate.get("supersedes")
            while ancestor and ancestor not in lineage:
                lineage.add(ancestor)
                ancestor = state["solution_candidates"].get(ancestor, {}).get("supersedes")
            for issue in state["review_issues"].values():
                if issue.get("status") == "open" and issue.get("candidate_id") in lineage:
                    issue["status"] = "resolved"
                    issue["resolved_by"] = candidate_id
                    repair = state["informal_tasks"].get(issue.get("repair_task"), {})
                    if repair and repair.get("status") not in {"superseded", "cancelled"}:
                        repair["status"] = "resolved"
                        repair["updated_at"] = time.time()
            for task in state["informal_tasks"].values():
                if (
                    task.get("solution_revision") == state["solution"]["revision"]
                    and task.get("status") in {"open", "result_available", "blocked"}
                ):
                    task.update(
                        status="superseded",
                        superseded_by=candidate_id,
                        cancellation_reason="accepted complete informal solution",
                        updated_at=time.time(),
                    )
                    self._event(state, "informal_task_superseded",
                           task_id=task["task_id"], superseded_by=candidate_id,
                           reason=task["cancellation_reason"])
            for strategy in state["strategies"].values():
                if strategy.get("phase") == "solving" and strategy.get("status") in self._ACTIVE_STRATEGIES:
                    strategy["status"] = "succeeded" if strategy.get("strategy_id") == candidate.get("strategy_id") else "cancelled"
                    strategy.pop("paused_from", None)
            self._event(state, "solution_candidate_accepted", candidate_id=candidate_id, author=author,
                   sha256=candidate["sha256"])
        return candidate

    def reject_solution_candidate(self, forum_dir: 'Path', candidate_id: 'str', author: 'str', reason: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            candidate = state["solution_candidates"].get(candidate_id)
            if not candidate or candidate.get("status") != "review":
                raise ValueError("candidate is not reviewable")
            candidate["status"] = "rejected"
            candidate["rejection_reason"] = self._text(reason, "reason")
            state["solution"].update({"status": "open", "current_candidate": None,
                                      "accepted_candidate": None, "reopen_reason": reason})
            state["phase"] = "solving"
            for strategy in state["strategies"].values():
                if strategy.get("phase") == "solving" and strategy.get("status") == "paused":
                    strategy["status"] = strategy.pop("paused_from", "registered")
            self._event(state, "solution_candidate_rejected", candidate_id=candidate_id,
                   author=author, reason=reason)
        return candidate

    def _reopen_solution_in_tx(self, state: 'dict', author: 'str', reason: 'str') -> 'None':
        accepted = state["solution"].get("accepted_candidate")
        live_records = (
            "formal_tasks", "task_yields", "worker_tasks", "worktree_checkpoints",
            "retired_tasks", "refinements", "representation_reviews", "file_reservations",
            "source_issues", "source_repairs", "replan_requests", "replan",
        )
        state.setdefault("formalization_history", []).append({
            "solution_candidate": accepted,
            "reason": reason,
            "author": author,
            "timestamp": time.time(),
            "formalization": deepcopy(state["formalization"]),
            **{key: deepcopy(state.get(key)) for key in live_records},
        })
        self._invalidate_review(state)
        for candidate in state["formal_candidates"].values():
            if candidate.get("status") in {"submitted", "merging"}:
                candidate.update(status="superseded", supersession_reason="accepted paper reopened")
        for attempt in state["chunking_attempts"]:
            if attempt.get("candidate_id") == accepted:
                attempt["obsolete"] = True
                if attempt.get("status") == "active":
                    attempt.update(status="superseded", reason="accepted paper reopened", completed_at=time.time())
        defaults = self._default_state()
        for key in live_records:
            state[key] = defaults[key]
        state.pop("chunking_failure", None)
        state["solution"] = {
            "revision": int(state["solution"].get("revision", 0)) + 1,
            "status": "open",
            "current_candidate": None,
            "accepted_candidate": None,
            "previous_candidate": accepted,
            "reopen_reason": self._text(reason, "reason"),
        }
        state["formalization"] = {
            "revision": int(state["formalization"].get("revision", 0)) + 1,
            "status": "waiting",
            "solution_candidate": None,
            "solution_sha256": "",
            "main_sha": state["formalization"].get("main_sha", ""),
            "contract": None,
            "requirements": [],
            "review_snapshot": None,
            "pending_verdict_id": None,
        }
        # The new paper has a fresh live DAG. Historical accepted candidates,
        # Lean commits, artifacts and archived graph evidence remain retrievable.
        for task in state["informal_tasks"].values():
            if task.get("status") not in {"superseded", "cancelled"}:
                task["status"] = "superseded"
        for issue in state["review_issues"].values():
            if issue.get("status") == "open":
                issue["status"] = "superseded"
        for strategy in state["strategies"].values():
            if strategy.get("status") in self._ACTIVE_STRATEGIES:
                strategy["status"] = "cancelled"
        state["phase"] = "solving"
        self._event(state, "solution_reopened", author=author, reason=reason,
               previous_candidate=accepted, solution_revision=state["solution"]["revision"])

    def reopen_solution(self, forum_dir: 'Path', author: 'str', reason: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            self._reopen_solution_in_tx(state, author, reason)
        return self.load_state(forum_dir)

    def _invalidate_formal_tasks(self, state: 'dict', seeds: 'set[str]', *, reason: 'str') -> 'set[str]':
        """Invalidate the formal tasks that depend on the selected tasks."""
        return _state_core._invalidate_informal_tasks(self, solve_contract.invalidate_bindings, state, seeds, reason=reason)

    def _adopt_repairs(self, state, spec) -> 'None':
        adopted = {key for row in spec["arguments"] for key in row["repair_ids"]}
        if adopted:
            raise ValueError("source repairs cannot amend accepted mathematics; use propose_source_fix "
                             "and obtain independent paper approval, or reopen_solving")
        if self.open_source_issues(state):
            raise ValueError("resolve source diagnosis before replanning; source defects require "
                             "a corrected, independently accepted paper")

    def _check_refinement_repairs(self, spec: 'dict') -> 'None':
        """Reject a change that applies a source repair to accepted mathematics."""
        if any(row["repair_ids"] for row in spec["arguments"]):
            raise ValueError("source repairs cannot amend accepted mathematics; use propose_source_fix")

    def refine_chunks(self, forum_dir: 'Path', author: 'str', expected_revision: 'int', changes: 'ChunkRefinement') -> 'dict':
        """Check and apply all changes to the informal graph in one transaction."""
        return _state_core._refine_chunks(
            self, forum_dir, author, expected_revision, changes, solve=True,
        )

    initialize_formal_tasks = _state_core.initialize_formal_tasks

    def _task_strategies(self, state: 'dict', task_id: 'str') -> 'list[dict]':
        return [row for row in state.get("strategies", {}).values()
                if row.get("phase") == "formalizing" and row.get("target") == task_id
                and self.strategy_is_current(state, row)]

    def assignment_view(self, state: 'dict', task_id: 'str') -> 'dict':
        strategies = [row for row in state.get("strategies", {}).values()
                      if row.get("phase") == "formalizing" and row.get("target") == task_id
                      and row.get("status") in {"claimed", "paused"}
                      and self.strategy_is_current(state, row) and row.get("owner")]
        return {"status": "assigned" if strategies else "unassigned",
                "owners": sorted({row["owner"] for row in strategies}),
                "assistants": sorted({name for row in strategies for name in row.get("assistants", [])}),
                "strategy_ids": [row["strategy_id"] for row in strategies]}

    submit_critic_verdict = _state_core.submit_critic_verdict


solve_state = State()
Spec.state = solve_state


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


class CacheUnavailable(workspace.CacheUnavailable):
    """Report a failure to store the solve import data."""


class Workspace(workspace.Workspace):
    """Run project jobs and inspect the Lean workspace for Solve."""

    PIPELINE = "solve"
    inspector = Path(__file__).with_name("source_workspace.lean")
    __file__ = __file__
    subprocess = subprocess
    workspace = workspace
    JobCancelled = JobCancelled
    CacheUnavailable = CacheUnavailable

    _cancellation: 'ContextVar[Event | None]' = ContextVar("solve_job_cancellation", default=None)


solve_workspace = Workspace()


class ContractEnvironmentError(ValueError):
    """Dependency inspection failed; another chunking attempt cannot repair it."""


class ContractInspectionError(_contract_core.ContractInspectionError):
    """Report the declaration errors for this pipeline."""


class Contract(_contract_core.SourceContract):
    """Check declarations against the formal specification.

    The critic checks the meaning of the specification. Use trusted Lean tools
    and dependencies. These checks do not restrict input or output in Lean.
    """

    uuid = uuid
    json = json
    state = solve_state
    PIPELINE = "solve"
    __file__ = __file__
    inspector = Path(__file__).with_name("source_contract.lean")
    artifacts = artifacts
    solve_cache = solve_workspace
    jobs = solve_jobs = solve_workspace
    solve_native = solve_workspace
    solve_workspace = solve_workspace
    library_declarations = staticmethod(solve_spec.library_declarations)
    normalize_outputs = solve_spec.normalize_outputs
    normalize_requirements = solve_spec.normalize_requirements
    normalize_spec = solve_spec.normalize_spec
    task_spec_hash = staticmethod(solve_spec.task_spec_hash)
    ContractEnvironmentError = ContractEnvironmentError
    ContractInspectionError = ContractInspectionError
    AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
    _EXCLUDED = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
    _CONFIGS = {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}

    def _problem_matches(self, paths, state: 'dict') -> 'bool':
        """Compare all supplied files with the problem that the verifier checked."""
        try:
            return solve_spec.problem_digest(paths) == state.get("problem_sha256")
        except (OSError, ValueError):
            return False

    def policy_hash(self) -> 'str':
        """Bind reuse to the current solve checking implementation."""
        directory = Path(__file__).parent
        policy = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in (
            "solve.py", "source_contract.lean", "source_workspace.lean", "core/contract.py",
            "core/spec.py", "core/runtime.py", "core/integration.py", "core/state.py", "core/workspace.py",
        )}
        return self.digest(policy)

    def build_sources(self, root: 'Path', *, full: 'bool' = False, layout: 'dict | None' = None,
                      task_id: 'str' = "contract", timings: 'dict | None' = None) -> 'dict':
        return _contract_core.source_build_sources(
            self, self.solve_jobs, 'solve', root, full=full, layout=layout, task_id=task_id, timings=timings,
        )

    def snapshot_is_current(self, paths, state: 'dict', snapshot: 'dict', *, require_complete: 'bool' = True) -> 'bool':
        """Check the review snapshot against the current project."""
        source_matches = solve_spec.source_matches
        representation_snapshot = solve_representation.snapshot
        formal_source = solve_state.formal_source
        repair_digest = solve_state.repair_digest
        return _contract_core.snapshot_is_current(
            self, self.solve_cache, source_matches, representation_snapshot, repair_digest,
            paths, state, snapshot, require_complete=require_complete, formal_source=formal_source,
        )

    def verify_final_project(self, paths, state: 'dict') -> 'dict':
        source_matches = solve_spec.source_matches
        representation_snapshot = solve_representation.snapshot
        interface_available = solve_state.interface_available
        repair_digest = solve_state.repair_digest
        return _contract_core.verify_final_project(
            self, source_matches, representation_snapshot, interface_available, repair_digest, self.solve_cache,
            'solve', paths, state,
        )


solve_contract = Contract()
State.contract = solve_contract


class _UnsuccessfulTurnError(RuntimeError):
    """A terminal session failure, not a transient transport exception to retry."""


class _CompletionCallbackError(Exception):
    """Keep controller failures out of the backend's transient API retry loop."""

    def __init__(self, error: Exception):
        self.error = error
        super().__init__(str(error))


class FormalSpawn(_spawn_core.FormalSpawn):
    """Start Solve formalization agents with separate process environments. Give each agent only its
own credentials."""

    PIPELINE = "solve"
    __file__ = __file__
    __name__ = __name__
    _UnsuccessfulTurnError = _UnsuccessfulTurnError
    _CompletionCallbackError = _CompletionCallbackError

    def _claude_worktree_options_import(self):
        """Load the Claude worktree settings when the worker needs them."""
        return solve_formal_orchestrator.claude_worktree_options

    _console = Console()
    CompletionCallback = _spawn_core.CompletionCallback

    _SOLVE_MCP_ENV_KEYS = (
        "PATH", "UNITY_REAL_LAKE", "UNITY_SOLVE_PROJECT_ROOT", "UNITY_SOLVE_TASK_ID",
        "UNITY_SOLVE_PROFILE", "UNITY_SOLVE_DRAFT_PATH",
        *_spawn_core.WORKER_ENV_KEYS,
    )

    def solve_mcp_with_runtime_env(
        self, servers: dict, environ: Mapping[str, str],
    ) -> dict:
        """Pass only the permitted worker variables to the local Lean server."""
        return _spawn_core.lean_mcp_env(self._SOLVE_MCP_ENV_KEYS, servers, environ)

    _last_run_stats: dict[str, dict] = {}
    _delta_buf: dict[str, str] = {}

    _write_codex_config = staticmethod(_spawn_core._source_write_codex_config)

    _SOLVE_CODEX_MCP_NOTE = _spawn_core.formal_mcp_note("solve", native=False)

    def _codex_mcp_note(self, profile: str, phase: str | None = None) -> str:
        return _spawn_core._codex_mcp_note(self._SOLVE_CODEX_MCP_NOTE, "solve", profile, phase)

    async def codex_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                            mcp_servers: dict, *, permission: str = "bypassPermissions",
                            idle_timeout: float = 600.0, subagents=(),
                            interrupt_event: asyncio.Event | None = None,
                            env_overrides: dict[str, str] | None = None,
                            own_process_group: bool = False,
                            mcp_profile: str = "solve",
                            on_normal_completion: CompletionCallback | None = None) -> str | None:
        return await _spawn_core.codex_spawner(
            self, 'solve', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
            idle_timeout=idle_timeout, subagents=subagents, interrupt_event=interrupt_event,
            env_overrides=env_overrides, own_process_group=own_process_group, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
        )

    async def antigravity_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                                  mcp_servers: dict, *, permission: str = "bypassPermissions",
                                  idle_timeout: float = 600.0, subagents=(),
                                  env_overrides: dict[str, str] | None = None,
                                  own_process_group: bool = False,
                                  mcp_profile: str = "solve",
                                  on_normal_completion: CompletionCallback | None = None) -> str | None:
        """Run the Antigravity command with the worker settings."""
        return await _spawn_core.antigravity_spawner(
            self, 'SOLVE', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
            idle_timeout=idle_timeout, subagents=subagents, env_overrides=env_overrides,
            own_process_group=own_process_group, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
        )

    def _solve_external_tools_prompt(self, mcp_servers: dict) -> str:
        """Describe configured formalizing tools without exposing credentials."""
        return _spawn_core._external_tools_prompt(self, 'SOLVE', mcp_servers)

    async def spawn(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                    mcp_servers: dict, *, permission: str = "bypassPermissions",
                    idle_timeout: float = 600.0, subagents=(),
                    interrupt_event: asyncio.Event | None = None,
                    log_context: dict | None = None,
                    env_overrides: dict[str, str] | None = None,
                    own_process_group: bool = False,
                    mcp_profile: str = "solve",
                    on_normal_completion: CompletionCallback | None = None) -> str | None:
        return await _spawn_core.spawn(
            self, self._solve_external_tools_prompt, self.solve_mcp_with_runtime_env, 'solve', agent,
            system_prompt, prompt, cwd, mcp_servers, permission=permission, idle_timeout=idle_timeout,
            subagents=subagents, interrupt_event=interrupt_event, log_context=log_context,
            env_overrides=env_overrides, own_process_group=own_process_group, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
        )


solve_formal_spawn = FormalSpawn()
solve_formal_spawn._codex_notifications = _spawn_core.codex_notifications(solve_formal_spawn)


@dataclass
class ChunkingWorkspace:
    cwd: 'Path'
    draft_path: 'Path'
    env: 'dict[str, str]' = field(repr=False)
    mcp: 'dict' = field(repr=False)
    preserve: 'bool' = False


class FormalOrchestrator(_command_core.Orchestrator):
    """Prepare worker sessions, access rules and draft plans for Solve."""

    PIPELINE = "solve"
    uuid = uuid
    __file__ = __file__
    library = library
    solve_mcp_with_runtime_env = solve_formal_spawn.solve_mcp_with_runtime_env
    spawn = solve_formal_spawn.spawn
    ChunkingWorkspace = ChunkingWorkspace
    _console = Console()

    def build_solve_formal_mcp(self, paths, profile: str) -> dict:
        """MCP servers for one formalization role within ``unity solve``.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are solve-only.
    """
        servers = {
            "lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
            "unity-forum": {
                "command": sys.executable,
                "args": [
                    "-m", "unity.forum.solve_server",
                    "--forum-dir", str(paths.forum),
                    "--project-root", str(paths.project_root),
                    "--profile", profile,
                ],
            },
        }
        axle_key = os.getenv("AXLE_API_KEY")
        if axle_key:
            servers["axle"] = {
                "command": "uvx",
                "args": ["--from", "axiom-axle-mcp", "axle-mcp-server"],
                "env": {"AXLE_API_KEY": axle_key},
            }
        aristotle_key = os.getenv("ARISTOTLE_API_KEY")
        if aristotle_key:
            servers["aristotle"] = {
                "command": sys.executable,
                "args": ["-m", "unity.aristotle"],
                "env": {"ARISTOTLE_API_KEY": aristotle_key},
            }
        # Shell bridges run inside the worker. Native backends rebind this mapping
        # in spawn() using their own runtime overrides instead of controller values.
        return self.solve_mcp_with_runtime_env(servers, os.environ)

    @staticmethod
    def _forum_server():
        from .forum import solve_server
        return solve_server

    async def dispatch(
        self, agents, roster, base_prompt, task, cwd, mcp, *,
        tools_prompt="SOLVE_FORMALIZING_TOOLS", icrl_enabled=False,
        brief_provider=None, log_context=None, mcp_profile="solve",
        on_normal_completion=None, env_overrides=None,
    ):
        """Start the selected workers with the settings for this pipeline."""
        return await self._dispatch(
            agents, roster, base_prompt, task, cwd, mcp, tools_prompt, brief_provider,
            log_context, mcp_profile, on_normal_completion, env_overrides,
        )

    def claude_worktree_options(self, cwd: Path, writable_roots: tuple[Path, ...]) -> dict:
        """Return SDK options without changing user settings or launching a model."""
        return _command_core.claude_worktree_options(
            'Solve formalization shell commands must stay inside the native sandbox.', cwd, writable_roots,
        )

    @asynccontextmanager
    async def chunking_workspace(self, paths, author: 'str', attempt: 'dict'):
        """Keep a draft until acceptance/archival without starting a separate service."""
        build_solve_formal_mcp = solve_formal_orchestrator.build_solve_formal_mcp

        async with self.draft(paths, ChunkingWorkspace, build_solve_formal_mcp, "SOLVE") as workspace:
            yield workspace


solve_formal_orchestrator = FormalOrchestrator()


class Representation(_representation_core.Representation):
    """Check Solve representations, repair source problems and write the report."""

    PIPELINE = "solve"
    artifacts = artifacts
    contract = solve_contract
    solve_contract = contract
    state = solve_state
    solve_state = state
    worktree = worktree
    _preamble = solve_formal_orchestrator._preamble
    build_solve_formal_mcp = solve_formal_orchestrator.build_solve_formal_mcp
    load_prompt = staticmethod(solve_formal_orchestrator.load_prompt)
    load_role_prompt = solve_formal_orchestrator.load_role_prompt
    stop_requested = staticmethod(solve_formal_orchestrator.stop_requested)
    spawn = solve_formal_spawn.spawn
    RepresentationReview = solve_spec.RepresentationReview
    SemanticReview = solve_spec.SemanticReview
    SourceDiagnosis = solve_spec.SourceDiagnosis
    require_source_matches = solve_spec.require_source_matches

    @lru_cache(maxsize=1)
    def _policy_hash(self) -> 'str':
        return self._review_hash(Path(__file__))

    def current_representation_review(self, state: 'dict', task_id: 'str') -> 'dict | None':
        return _representation_core.current_representation_review(self, state, task_id)

    async def representation_review_turn(self, agent, roster, paths, task_id: 'str',
                                         *, interrupt_event: 'asyncio.Event | None' = None) -> 'dict':
        """Use the current worker settings for one review."""
        from . import worktree
        return await self._review_turn(
            agent, roster, paths, task_id, interrupt_event,
            orchestrator=solve_formal_orchestrator, build_mcp=solve_formal_orchestrator.build_solve_formal_mcp,
            runtime=solve_formal_runtime, workers=solve_formal_spawn, worktree=worktree,
        )

    def completion_report(self, state: 'dict', *, accepted: 'bool' = True) -> 'dict':
        """List the source, checks and decisions for this report."""
        return self._source_report(state, accepted=accepted)

    async def source_repair_turn(
        self, agent, roster, paths, issue_id: 'str', max_attempts: 'int | float',
        *, interrupt_event: 'asyncio.Event | None' = None,
    ) -> 'dict':
        """Atomically claim one issue and run exactly one outer repair attempt."""
        _agent_runtime_env = solve_formal_runtime._agent_runtime_env
        _formal_worktree = solve_formal_runtime._formal_worktree
        forum_brief = solve_formal_runtime.forum_brief

        if self.stop_requested(paths.project_root):
            return {"status": "stopped"}
        claim = self.solve_state.claim_source_issue(paths.forum, issue_id, agent.name, max_attempts)
        if claim["status"] != "claimed":
            return claim
        error = ""
        try:
            state = self.solve_state.load_state(paths.forum)
            diagnosis = self.source_diagnosis_input(state, issue_id)
            tree = _formal_worktree(paths.project_root, agent.name)
            self.worktree.link_runtime_state(tree, paths.project_root)
            self.worktree.symlink_lake_cache(tree, paths.project_root)
            env = _agent_runtime_env(paths, state, agent.name)
            env["UNITY_SOLVE_PROFILE"] = "source_repair"
            system = (
                self._preamble(agent, roster, icrl_enabled=False)
                + "\n" + self.load_role_prompt("SOURCE_REPAIR")
                + "\n" + self.load_prompt("SOLVE_SOURCE_REPAIR_TOOLS")
                + "\n" + forum_brief(paths, "source_repair", agent.name)
            )
            result = await self.spawn(
                agent, system,
                "Diagnose this exact reported issue before assuming the source is defective:\n"
                + json.dumps(claim["issue"], sort_keys=True)
                + "\nExact diagnosis input: " + json.dumps(diagnosis, sort_keys=True)
                + "\nSubmit source diagnosis first: false alarm, encoding error, actual source defect, or uncertain. "
                  "For a confirmed paper defect, write a corrected complete paper to a private scratch "
                  "artifact and call propose_source_fix, or call reopen_solving if more informal work is needed. "
                  "Corrections require independent solution review. Never edit accepted PROOF.tex or Lean "
                  "project files during this repair turn. Preserve unfinished formalization work.",
                tree, self.build_solve_formal_mcp(paths, "source_repair"),
                interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
                mcp_profile="solve",
                log_context={"command": "solve", "run_id": state.get("run_id"),
                             "phase": state["phase"], "role": "source_repair", "issue_id": issue_id,
                             "attempt_id": claim["attempt_id"]},
            )
            if isinstance(result, BaseException):
                error = f"{type(result).__name__}: {result}"
        except asyncio.CancelledError:
            error = "source repair interrupted"
            raise
        except _spawn_core.ProviderLimit as exc:
            error = str(exc)
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            current = self.solve_state.load_state(paths.forum)
            if issue_id in current.get("source_issues", {}):
                issue = self.solve_state.finish_source_repair_attempt(
                    paths.forum, issue_id, agent.name, claim["attempt_id"], error=error,
                )
            else:
                # Reopening the paper archives old formalization issues atomically.
                issue = {**claim["issue"], "status": "superseded"}
        current = self.solve_state.load_state(paths.forum)
        if (current.get("phase") in {"chunking", "formalizing", "critic"}
                and issue_id in current.get("source_issues", {})
                and (self.source_diagnosis_current(current, issue_id) or {}).get("verdict") == "source_defect"):
            # The worker had an opportunity to submit a complete local paper fix.
            # If it only diagnosed/proposed a repair, return that evidence to the
            # existing informal loop rather than adopting different mathematics.
            def reopen():
                _merge_lock = solve_formal_runtime._merge_lock
                with _merge_lock(paths.project_root):
                    latest = self.solve_state.load_state(paths.forum)
                    if (latest.get("phase") in {"chunking", "formalizing", "critic"}
                            and issue_id in latest.get("source_issues", {})
                            and (self.source_diagnosis_current(latest, issue_id) or {}).get("verdict") == "source_defect"):
                        self.solve_state.reopen_solution(
                            paths.forum, agent.name,
                            f"Confirmed source issue {issue_id}: {issue.get('description', '')}. "
                            "Review the archived diagnosis/repair evidence and submit a corrected paper.",
                        )
            await asyncio.to_thread(reopen)
            issue = {**issue, "status": "superseded"}
        return {"status": "attempted", "issue": issue, "error": error}

    async def run_source_repairs(self, roster, paths, max_attempts, issue_ids=None) -> 'dict':
        """Rotate the existing roster over requested open issues; never run model rounds."""
        allowed = set(issue_ids) if issue_ids is not None else None
        agents = [roster.primary] + [a for a in roster.agents if a.name != roster.primary.name]
        processed = set()
        while not self.stop_requested(paths.project_root):
            state = self.solve_state.load_state(paths.forum)
            if state.get("phase") not in {"chunking", "formalizing", "critic"}:
                break
            issue = next((issue for issue in self.solve_state.ready_source_issues(state)
                          if issue["issue_id"] not in processed
                          and (allowed is None or issue["issue_id"] in allowed)), None)
            if issue is None:
                break
            issue_id = issue["issue_id"]
            processed.add(issue_id)
            exhausted = set()
            for agent in agents:
                while not self.stop_requested(paths.project_root):
                    result = await self.source_repair_turn(agent, roster, paths, issue_id, max_attempts)
                    status = result["status"]
                    if status == "exhausted":
                        exhausted.add(agent.name)
                        break
                    if status != "attempted" or result["issue"].get("status") != "open":
                        break
                state = self.solve_state.load_state(paths.forum)
                if not any(item["issue_id"] == issue_id for item in self.solve_state.ready_source_issues(state)):
                    break
            if len(exhausted) == len(agents):
                self.solve_state.mark_source_issue_unresolved(
                    paths.forum, issue_id, "Every configured agent exhausted its source-repair attempts",
                )
            if self.stop_requested(paths.project_root):
                break
        return self.solve_state.load_state(paths.forum)


solve_representation = Representation()
State.reviews = solve_representation


class FormalRuntime(_runtime_core.SourceRuntime):
    """Use Forum events to control Solve workers during formalization. The command sets the phase
order."""

    inputs = solve_spec
    reviews = solve_representation
    __file__ = __file__
    shutil = shutil
    sys = sys
    artifacts = artifacts
    library = library
    contract = solve_contract
    solve_contract = contract
    jobs = solve_jobs = solve_workspace
    state = solve_state
    solve_state = state
    worktree = worktree
    solve_files = solve_spec
    solve_representation = solve_representation
    require_source_matches = solve_spec.require_source_matches
    _preamble = solve_formal_orchestrator._preamble
    load_prompt = staticmethod(solve_formal_orchestrator.load_prompt)
    stop_requested = staticmethod(solve_formal_orchestrator.stop_requested)
    spawn = solve_formal_spawn.spawn

    @property
    def solve_server(self):
        """Load the Forum server when the command needs it."""
        from .forum import solve_server
        return solve_server

    _console = Console()
    PIPELINE = "solve"

    def _manifest_repair_prompt(self, repair: 'dict') -> 'str':
        """Keep the accepted mathematics in the repair instructions."""
        return _runtime_core._manifest_prompt(
            self, self.PIPELINE, repair,
            "Correct Lean declarations or proofs when required, but do not rewrite accepted mathematics ",
        )

    def _compose_formal_task_prompt(self, *, recovery: 'str', resume: 'str', followup: 'str',
                                   normal: 'str', representation: 'str', repair: 'dict | None' = None) -> 'str':
        # Current rejection recovery suppresses opportunistic submission nudges.
        # Dedicated manifest instructions survive either path, without implying success.
        return "\n".join(part for part in (
            self._manifest_repair_prompt(repair) if repair else "",
            recovery or resume, normal if recovery else followup or normal, representation,
        ) if part)

    async def run_formalizing_runtime(self, roster, paths, mcp: 'dict', base_prompt: 'str') -> 'dict':
        """Start workers for available tasks. Use Forum events to check their submissions."""
        return await self._run_workers(FormalWorkers, roster, paths, mcp, base_prompt)


solve_formal_runtime = FormalRuntime()


class Runtime:
    """Use Forum events to control the Solve workers during the search for an informal solution."""

    artifacts = artifacts
    library = library
    solve_jobs = solve_workspace
    solve_state = solve_state
    _preamble = staticmethod(_shared_orchestrator._preamble)
    load_prompt = staticmethod(_shared_orchestrator.load_prompt)
    stop_requested = staticmethod(_shared_orchestrator.stop_requested)
    spawn = staticmethod(_shared_spawn.spawn)

    @property
    def solve_server(self):
        """Load the Forum server when the command needs it."""
        from .forum import solve_server
        return solve_server

    _console = Console()

    def configure_forum(self, paths, profile: 'str') -> 'None':
        self.solve_server.configure(paths.forum, paths.project_root, profile)

    def forum_brief(self, paths, profile: 'str', author: 'str') -> 'str':
        if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
            return ""
        self.configure_forum(paths, profile)
        try:
            return self.solve_server.solve_brief(author)
        except Exception:
            return ""

    def _shared_prompt(self, paths, roster, agent, profile: 'str', base_prompt: 'str', tools_prompt: 'str') -> 'str':
        context = self.library.library_context()
        brief = self.forum_brief(paths, profile, agent.name)
        return _runtime_core._worker_prompt(
            self, "solve", roster, agent, brief, base_prompt, tools_prompt, context,
        )

    _CANCEL_GRACE_SECONDS = 20.0
    _CANCEL_HARD_SECONDS = 10.0

    async def _cancel(
        self, agent,
        task: 'asyncio.Task',
        interrupt: 'asyncio.Event',
        reason: 'str',
        project_root: 'Path | None' = None,
    ) -> 'None':
        return await _runtime_core._cancel(self, self.solve_jobs, agent, task, interrupt, reason, project_root)

    def _draft_path(self, paths, agent_name: 'str') -> 'Path':
        safe = re.sub(r"[^a-zA-Z0-9_-]", "_", agent_name)
        path = paths.unity / "source" / "drafts" / safe / "PROOF.tex"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _agent_runtime_env(self, paths, state: 'dict', agent_name: 'str') -> 'dict[str, str]':
        """Use a private directory for the search."""
        return _runtime_core._scratch_env(_runtime_core._worker_scratch(paths, state, agent_name))

    def _owned_outputs(self, paths, *, drafts: bool) -> list[Path]:
        """Check each existing output against the recorded paper or draft before a write."""
        source = paths.unity / "source"
        if source.is_symlink():
            raise ValueError("Solve cannot use a symbolic link as the source directory")
        paper = source / "PROOF.tex"
        state = self.solve_state.load_state(paths.forum)
        solution = state.get("solution", {})
        accepted = {solution.get("accepted_candidate"), solution.get("previous_candidate")}
        outputs = []
        candidates = state.get("solution_candidates", {})
        targets = [paper]
        if drafts:
            targets.extend(source.glob("drafts/*/PROOF.tex"))
        for path in targets:
            if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
                raise ValueError(f"Solve cannot replace a symbolic link at {path}")
            if not path.exists():
                continue
            if not path.is_file():
                raise ValueError(f"Solve requires a regular file at {path}")
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if path != paper and state.get("draft_sha256", {}).get(path.parent.name) == digest:
                outputs.append(path)
                continue
            for key, row in candidates.items():
                if row.get("sha256") != digest:
                    continue
                if path == paper:
                    if key not in accepted or row.get("status") != "accepted":
                        continue
                elif row.get("source_path") != str(path.resolve()):
                    continue
                if self.artifacts.artifact_bytes(paths.artifacts, row["artifact_id"]) == data:
                    outputs.append(path)
                    break
            else:
                raise ValueError(f"Solve cannot replace a supplied or changed file at {path}")
        return outputs

    def reset_solve_workspace(self, paths) -> 'None':
        """Clear only solve-owned transient documents on a fresh solve run."""
        for path in self._owned_outputs(paths, drafts=True):
            path.unlink()
        scratch = paths.unity / "tmp"
        if scratch.exists():
            shutil.rmtree(scratch)
        (paths.unity / "source").mkdir(parents=True, exist_ok=True)
        (paths.unity / "dag.json").unlink(missing_ok=True)
        (paths.unity / "formalization-plan.json").unlink(missing_ok=True)
        for path in paths.forum.glob("solve-*.json"):
            if path.name != "solve-state.json":
                path.unlink(missing_ok=True)

    def materialize_solution(self, paths, candidate: 'dict') -> 'Path':
        """Write the exact accepted solution artifact to the canonical PROOF.tex."""
        payload = solve_spec.checked_paper(paths, candidate)
        target = paths.unity / "source" / "PROOF.tex"
        if self._owned_outputs(paths, drafts=False):
            self.artifacts._atomic_write(target, payload)
        else:
            self._publish_missing(target, payload)
        return target

    def restore_missing_paper(self, paths, state: dict) -> None:
        """Finish an interrupted publication. Keep any file that already exists."""
        target = paths.unity / "source" / "PROOF.tex"
        if target.exists() or target.is_symlink():
            return
        source = self.solve_state.formal_source(state)
        candidate = state["solution_candidates"].get(state["solution"].get("accepted_candidate"))
        if (not source or not candidate or source["candidate_id"] != state["solution"]["accepted_candidate"]
                or len(self.solve_state.independent_reviewers(candidate, "approve")) < _review_quorum()
                or any(review.get("verdict") == "object" for review in candidate["reviews"])):
            raise ValueError("Solve cannot restore a paper without its independent approvals")
        self._publish_missing(target, solve_spec.checked_paper(paths, candidate))

    @staticmethod
    def _publish_missing(target: Path, payload: bytes) -> None:
        """Publish complete bytes only if the output path is still free."""
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent.parent) as temporary:
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.link(temporary.name, target)

    async def run_solving_runtime(self, roster, paths, mcp: 'dict', base_prompt: 'str') -> 'dict':
        """Swarm informal solving until a candidate interrupts the phase or workers quiesce."""
        if self.stop_requested(paths.project_root):
            return self.solve_state.load_state(paths.forum)
        self.configure_forum(paths, "solving")
        tools_prompt = self.load_prompt("SOLVE_SOLVING_TOOLS")
        subagents = self.library.library_subagents()
        agents = {agent.name: agent for agent in roster.agents}
        agent_names = {self.solve_state.author_key(name): name for name in agents}
        tasks: 'dict[str, asyncio.Task]' = {}
        drafts = set()
        interrupts: 'dict[str, asyncio.Event]' = {}
        worker_targets: 'dict[str, str]' = {}
        reviewer_results: 'dict[str, str]' = {}
        submission_nudges: 'set[str]' = set()
        attempted_targets: 'set[str]' = set()
        state = self.solve_state.load_state(paths.forum)
        seen = {event["event_id"] for event in state.get("events", [])}
        pending_reviews = {
            result_id for result_id, result in state.get("informal_results", {}).items()
            if result.get("status") == "submitted"
        }

        def launch(
            name: 'str',
            followup: 'str' = "",
            *,
            target_task: 'str' = "",
            review_result: 'str' = "",
        ) -> 'None':
            if name in tasks and not tasks[name].done():
                return
            agent = agents[name]
            draft = self._draft_path(paths, name)
            drafts.add(draft)
            current = self.solve_state.load_state(paths.forum)
            task_context = ""
            if target_task:
                informal = current.get("informal_tasks", {}).get(target_task, {})
                worker_targets[name] = target_task
                if not review_result:
                    attempted_targets.add(target_task)
                task_context = (
                    f"Your current informal task is `{target_task}` ({informal.get('kind', 'task')}): "
                    f"{informal.get('title', '')}. {informal.get('description', '')} "
                    "Register and claim a distinct strategy targeting this task. "
                )
            if review_result:
                reviewer_results[name] = review_result
            draft_context = ""
            if draft.is_file() and draft.stat().st_size:
                payload = draft.read_bytes()
                draft_context = (
                    f"You already have a nonempty draft at `{draft.relative_to(paths.project_root)}` "
                    f"({len(payload)} bytes, SHA-256 {hashlib.sha256(payload).hexdigest()}). Read those "
                    "exact bytes before doing new research. If they already form a complete rigorous "
                    "solution, emit_solution_candidate immediately. "
                )
            task_prompt = draft_context + (followup or (task_context +
                "Collaboratively solve the original problem in natural language. Coordinate through "
                "the solve Forum, but develop your own exact candidate paper at "
                f"`{draft.relative_to(paths.project_root)}`. You may investigate privately before a "
                "direction is coherent. Refresh the brief. Register and claim a distinct strategy. "
                "Test critical claims early with Lean and record each result with record_claim_check. "
                "Publish useful findings early and ask for help on concrete blockers. Submit the exact "
                "draft immediately once it is a complete rigorous solution. Continue useful work until "
                "the candidate interrupt or genuine quiescence."
            ))
            event = asyncio.Event()
            interrupts[name] = event
            tasks[name] = asyncio.create_task(
                self.spawn(
                    agent,
                    self._shared_prompt(paths, roster, agent, "solving", base_prompt, tools_prompt),
                    task_prompt,
                    paths.project_root,
                    mcp,
                    subagents=subagents,
                    interrupt_event=event,
                    log_context={
                        "command": "solve", "run_id": current.get("run_id"), "phase": "solving",
                        "task_id": target_task or None,
                        "role": "component_reviewer" if review_result else "solver",
                        "result_id": review_result or None,
                    },
                    env_overrides=self._agent_runtime_env(paths, current, name),
                    own_process_group=True,
                    mcp_profile="solve",
                ),
                name=f"solve:solving:{name}",
            )

        def launch_idle_work(*, include_tasks: 'bool' = True) -> 'None':
            current = self.solve_state.load_state(paths.forum)
            idle = [name for name in agents if name not in tasks]
            assigned_reviews = set(reviewer_results.values())
            for result_id in list(pending_reviews):
                if result_id in assigned_reviews:
                    continue
                result = current.get("informal_results", {}).get(result_id, {})
                if result.get("status") != "submitted":
                    pending_reviews.discard(result_id)
                    continue
                reviewer = next((
                    name for name in idle
                    if self.solve_state.author_key(name) != self.solve_state.author_key(result.get("author"))
                ), None)
                if reviewer is None:
                    break
                idle.remove(reviewer)
                launch(
                    reviewer,
                    f"Independently check informal component `{result_id}` for task "
                    f"`{result.get('task_id')}` at immutable artifact `{result.get('artifact_id')}` "
                    f"with SHA-256 `{result.get('sha256')}`. Call review_informal_result with `support` "
                    "only if the exact argument is correct and reusable; otherwise call `object` with "
                    "the concrete defect. Submit the review as soon as you have decisive support or one "
                    "concrete blocking defect, then end the turn. Do not search for a stronger objection "
                    "or an alternate proof after recording the verdict.",
                    target_task=result.get("task_id", ""),
                    review_result=result_id,
                )
                assigned_reviews.add(result_id)
            if not include_tasks:
                return
            ready = self.solve_state.ready_informal_tasks(current)
            if not ready:
                return
            claimed_targets = {
                strategy.get("target") for strategy in current.get("strategies", {}).values()
                if strategy.get("phase") == "solving" and strategy.get("status") == "claimed"
            }
            active_targets = {
                worker_targets[name] for name in tasks if name in worker_targets
            }
            preferred = [
                task for task in ready
                if task["task_id"] not in claimed_targets
                and task["task_id"] not in active_targets
                and task["task_id"] not in attempted_targets
            ]
            for name, task in zip(idle, preferred):
                launch(name, target_task=task["task_id"])

        launch_idle_work()
        if not state.get("informal_tasks"):
            for agent in roster.agents:
                if agent.name not in tasks:
                    launch(agent.name)

        try:
            while not self.stop_requested(paths.project_root):
                await asyncio.sleep(0.5)
                state = self.solve_state.load_state(paths.forum)
                if state.get("phase") != "solving":
                    await asyncio.gather(*(
                        self._cancel(agents[name], task, interrupts[name], "solution candidate submitted",
                                paths.project_root)
                        for name, task in list(tasks.items())
                    ))
                    return state

                workers_finished = False
                for name, task in list(tasks.items()):
                    if not task.done():
                        continue
                    try:
                        task.result()
                    except asyncio.CancelledError:
                        pass
                    except _spawn_core.ProviderLimit:
                        raise
                    except Exception as exc:
                        self._console.print(f"[red]informal solver {name} failed: {exc!r}[/red]")
                    tasks.pop(name, None)
                    interrupts.pop(name, None)
                    target = worker_targets.get(name, "")
                    current = self.solve_state.load_state(paths.forum)
                    informal = current.get("informal_tasks", {}).get(target, {})
                    draft = self._draft_path(paths, name)
                    can_nudge = (
                        informal.get("kind") == "synthesis"
                        and not current.get("solution", {}).get("current_candidate")
                        and draft.is_file()
                        and draft.stat().st_size > 0
                        and name not in submission_nudges
                        and name not in reviewer_results
                    )
                    if can_nudge:
                        submission_nudges.add(name)
                        launch(
                            name,
                            "Submission check only: read your existing draft before any new research. "
                            "Your first substantive action must be either emit_solution_candidate if "
                            "the draft is a complete rigorous solution, or publishing one precise "
                            "blocker explaining why it cannot yet be submitted. Do not begin another "
                            "research trajectory in this turn.",
                            target_task=target,
                        )
                        continue
                    workers_finished = True
                    worker_targets.pop(name, None)
                    reviewer_results.pop(name, None)
                    self.solve_state.release_author_claims(
                        paths.forum, name, "informal solver turn ended without a candidate"
                    )
                for event in self.solve_state.events_after(state, seen):
                    seen.add(event["event_id"])
                    kind = event.get("kind")
                    if kind in {"strategy_registered", "strategy_claimed", "strategy_assisted"}:
                        author = agent_names.get(self.solve_state.author_key(event.get("author")))
                        if event.get("phase") == "solving" and author:
                            worker_targets[author] = event.get("target", "")
                    elif kind == "informal_task_created":
                        launch_idle_work()
                    elif kind == "informal_result_submitted":
                        pending_reviews.add(event["result_id"])
                        target = event.get("task_id", "")
                        affected = [
                            name for name, running in tasks.items()
                            if not running.done() and worker_targets.get(name) == target
                        ]
                        await asyncio.gather(*(
                            self._cancel(agents[name], tasks[name], interrupts[name],
                                    f"informal component {event['result_id']} submitted for review",
                                    paths.project_root)
                            for name in affected
                        ))
                        for name in affected:
                            tasks.pop(name, None)
                            interrupts.pop(name, None)
                            worker_targets.pop(name, None)
                            reviewer_results.pop(name, None)
                        launch_idle_work()
                    elif kind == "informal_result_supported":
                        pending_reviews.discard(event["result_id"])
                        target = event.get("task_id", "")
                        affected = [
                            name for name, running in tasks.items()
                            if not running.done()
                            and worker_targets.get(name) == target
                            and reviewer_results.get(name) != event["result_id"]
                        ]
                        await asyncio.gather(*(
                            self._cancel(agents[name], tasks[name], interrupts[name],
                                    f"informal task {target} resolved", paths.project_root)
                            for name in affected
                        ))
                        for name in affected:
                            tasks.pop(name, None)
                            interrupts.pop(name, None)
                            worker_targets.pop(name, None)
                        launch_idle_work()
                    elif kind in {"informal_task_superseded", "informal_task_invalidated"}:
                        target = event.get("task_id", "")
                        attempted_targets.discard(target)
                        affected = [
                            name for name, running in tasks.items()
                            if not running.done() and worker_targets.get(name) == target
                        ]
                        await asyncio.gather(*(
                            self._cancel(
                                agents[name], tasks[name], interrupts[name],
                                event.get("reason") or f"informal task {target} superseded",
                                paths.project_root,
                            )
                            for name in affected
                        ))
                        for name in affected:
                            tasks.pop(name, None)
                            interrupts.pop(name, None)
                            worker_targets.pop(name, None)
                            reviewer_results.pop(name, None)
                        launch_idle_work()
                    elif kind == "informal_result_objected":
                        pending_reviews.discard(event["result_id"])
                        result = state.get("informal_results", {}).get(event["result_id"], {})
                        author = agent_names.get(self.solve_state.author_key(result.get("author")))
                        if author in agents:
                            if author in tasks:
                                await self._cancel(agents[author], tasks[author], interrupts[author],
                                              f"informal result {event['result_id']} objected",
                                              paths.project_root)
                                tasks.pop(author, None)
                                interrupts.pop(author, None)
                            launch(
                                author,
                                f"Your informal component `{event['result_id']}` was objected to: "
                                f"{event.get('review', '')}. Refresh solve_brief, repair the exact issue, "
                                "and submit a new immutable component with `supersedes` set.",
                                target_task=event.get("task_id", ""),
                            )
                        launch_idle_work()
                    elif kind == "question_asked":
                        recipient = agent_names.get(self.solve_state.author_key(event.get("to")))
                        if recipient in agents and recipient not in tasks:
                            launch(
                                recipient,
                                f"Question `{event['question_id']}` is addressed to you. Refresh "
                                "solve_brief, answer it with concrete evidence, then continue useful work.",
                                target_task=event.get("target", ""),
                            )
                    elif kind == "obstacle_reported":
                        helper = next((
                            name for name in agents
                            if self.solve_state.author_key(name) != self.solve_state.author_key(event.get("author"))
                            and name not in tasks
                        ), None)
                        if helper:
                            launch(
                                helper,
                                f"Help resolve obstacle `{event['obstacle_id']}`. Refresh solve_brief, "
                                "inspect what was tried, publish a concrete finding or answer, and assist "
                                "the existing strategy rather than duplicating it.",
                                target_task=event.get("target", ""),
                            )
                    if event.get("kind") == "solution_candidate_submitted":
                        await asyncio.gather(*(
                            self._cancel(agents[name], task, interrupts[name],
                                    f"solution candidate {event['candidate_id']} submitted",
                                    paths.project_root)
                            for name, task in list(tasks.items())
                        ))
                        return self.solve_state.load_state(paths.forum)

                if workers_finished:
                    launch_idle_work()
                if not tasks:
                    return state
            return self.solve_state.load_state(paths.forum)
        finally:
            await asyncio.gather(*(
                self._cancel(agents[name], task, interrupts[name], "informal solving runtime ending",
                        paths.project_root)
                for name, task in list(tasks.items())
            ))
            # Keep incomplete worker drafts usable after a stop. Check these exact
            # bytes before another run can write to the same paths.
            saved = {path.parent.name: hashlib.sha256(path.read_bytes()).hexdigest()
                     for path in drafts if path.is_file() and not path.is_symlink()}
            if saved:
                with self.solve_state.transaction(paths.forum) as current:
                    if current.get("run_id") == state.get("run_id"):
                        current.setdefault("draft_sha256", {}).update(saved)


solve_runtime = Runtime()


solve_jobs = solve_workspace
formal_dispatch = solve_formal_orchestrator.dispatch
build_solve_formal_mcp = solve_formal_orchestrator.build_solve_formal_mcp
require_source_matches = solve_spec.require_source_matches
run_source_repairs = solve_representation.run_source_repairs
persist_report = solve_representation.persist_report
configure_forum = solve_runtime.configure_forum
forum_brief = solve_runtime.forum_brief
materialize_solution = solve_runtime.materialize_solution
reset_solve_workspace = solve_runtime.reset_solve_workspace
run_solving_runtime = solve_runtime.run_solving_runtime
recover_interrupted_formal_merges = solve_formal_runtime.recover_interrupted_formal_merges
run_formalizing_runtime = solve_formal_runtime.run_formalizing_runtime
write_formalization_plan = solve_formal_runtime.write_formalization_plan
_merge_lock = solve_formal_runtime._merge_lock
refresh_replanned_worktrees = solve_formal_runtime.refresh_replanned_worktrees

_hooks = sys.modules[__name__]

PIPELINE = "solve"


def _formal_round_attempted(state: dict, previous_round: str | None) -> bool:
    """Check if the scheduler completed an attempt."""
    return _command_core._formal_round_attempted(PIPELINE, state, previous_round)


async def _run_retrospective(roster, paths) -> dict:
    """Record the result of the retrospective for this run."""
    return await _command_core._run_retrospective(
        _hooks, build_solve_mcp, solve_state, PIPELINE, roster, paths,
    )


def _review_quorum() -> int:
    try:
        return max(1, int(os.getenv("UNITY_SOLVE_REVIEW_QUORUM", "1")))
    except ValueError:
        return 1


def _brief_provider(paths, profile: str):
    return lambda author: forum_brief(paths, profile, author)


def _prepare_solve_environment(root, *, run_architect: bool, validate_project: bool = True) -> None:
    """Prepare the Lean project before the workers start."""
    _command_core.prepare_sources(_hooks, solve_jobs, root, run_architect, validate_project)


def _publish_reviews(paths, candidate):
    """Copy the saved reviews to the discussion only after the paper decision."""
    try:
        configure_forum(paths, "solution_review")
        server = solve_runtime.solve_server
        # A run that started with an older version can already contain some reviews.
        posted = {(row["author"], row["content"]) for row in server.forum_read("global")["posts"]}
        for item in candidate["reviews"]:
            title = f"SOLUTION REVIEW {candidate['candidate_id']}: {item['verdict']}"
            if (item["author"], title + "\n\n" + item["review"]) not in posted:
                server._mirror(item["author"], title, item["review"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        click.echo(f"Unity saved the reviews but could not copy them to the discussion. {exc}")


async def _review_current_solution(roster, paths, max_attempts: int | float) -> bool:
    """Run the independent semantic gate for the exact submitted paper."""
    state = solve_state.load_state(paths.forum)
    candidate_id = state["solution"].get("current_candidate")
    candidate = state["solution_candidates"].get(candidate_id or "")
    if not candidate or candidate.get("status") != "review":
        raise click.ClickException("solution-review phase has no reviewable candidate")

    quorum = _review_quorum()
    existing = {solve_state.author_key(review["author"])
                for review in candidate.get("reviews", [])}
    approvals = len(solve_state.independent_reviewers(candidate, "approve"))
    reviewers = sorted(
        (
            agent for agent in roster.agents
            if solve_state.author_key(agent.name) != solve_state.author_key(candidate["author"])
        ),
        key=lambda agent: -agent.strength,
    )
    order = {agent.name: i for i, agent in enumerate(reviewers)}
    reviewers = [agent for agent in reviewers if solve_state.author_key(agent.name) not in existing]
    needed = max(0, quorum - approvals)
    objected = any(review.get("verdict") == "object" for review in candidate.get("reviews", []))
    if needed and not objected and len(reviewers) < needed:
        raise click.ClickException(
            f"solution candidate needs {quorum} independent review(s), but the roster has "
            f"only {len(reviewers) + approvals} available"
        )

    for reviewer in reviewers:
        attempt = 0
        while attempt < max_attempts:
            if stop_requested(paths.project_root):
                return False
            state = solve_state.load_state(paths.forum)
            if (state["phase"] != "solution_review"
                    or state["solution"].get("current_candidate") != candidate_id):
                return False
            candidate = state["solution_candidates"][candidate_id]
            reviews = candidate.get("reviews", [])
            if (any(review.get("verdict") == "object" for review in reviews)
                    or len(solve_state.independent_reviewers(candidate, "approve")) >= quorum
                    or any(solve_state.author_key(review["author"])
                           == solve_state.author_key(reviewer.name) for review in reviews)):
                break
            attempt += 1
            first = ("Search for a counterexample first." if order[reviewer.name] % 2 == 0
                     else "Reconstruct the argument first.")
            await dispatch(
                [reviewer],
                roster,
                load_prompt("solve/SOLUTION_REVIEW"),
                f"Independently review solution candidate `{candidate_id}` at immutable artifact "
                f"`{candidate['artifact_id']}` with SHA-256 `{candidate['sha256']}` against the original "
                f"problem. {first} Do both checks. Submit exactly one approve or object verdict through "
                "review_solution_candidate. "
                "Do not edit the paper.",
                paths.project_root,
                build_solve_mcp(paths, "solution_review"),
                tools_prompt="SOLVE_REVIEW_TOOLS",
                icrl_enabled=False,
                brief_provider=_brief_provider(paths, "solution_review"),
                mcp_profile="solve",
                log_context={"command": "solve", "run_id": state.get("run_id"),
                             "phase": "solution_review", "role": "reviewer", "attempt": attempt},
            )

    if stop_requested(paths.project_root):
        return False
    state = solve_state.load_state(paths.forum)
    if (state["phase"] != "solution_review"
            or state["solution"].get("current_candidate") != candidate_id):
        return False
    candidate = state["solution_candidates"][candidate_id]
    objections = [review for review in candidate.get("reviews", []) if review.get("verdict") == "object"]
    approvals = solve_state.independent_reviewers(candidate, "approve")
    if objections:
        reason = " | ".join(review.get("review", "") for review in objections)
        rejected = solve_state.reject_solution_candidate(paths.forum, candidate_id, "Unity", reason)
        _publish_reviews(paths, rejected)
        click.echo(f"solution candidate {candidate_id} rejected: {reason[:500]}")
        return False
    if len(approvals) < quorum:
        raise click.ClickException(
            "every eligible reviewer exhausted its solution-review attempts "
            "before the required verdicts were submitted"
        )

    solve_spec.require_problem_matches(paths, state)
    solve_runtime._owned_outputs(paths, drafts=False)
    accepted = solve_state.accept_solution_candidate(paths.forum, candidate_id, "Unity")
    materialize_solution(paths, accepted)
    _publish_reviews(paths, accepted)
    click.echo(f"accepted informal solution {candidate_id} ({accepted['sha256']})")
    return True


async def _chunk_accepted_solution(roster, paths, max_attempts: int | float) -> None:
    """Use this pipeline to prepare the formal tasks."""
    return await _command_core.chunk_sources(
        _hooks, solve_formal_orchestrator, solve_spec, solve_formal_runtime,
        solve_contract, solve_state, roster, paths, max_attempts,
    )


def _prepare_critic_snapshot(paths) -> bool:
    """Check the current verification record before the critic starts."""
    return _command_core._prepare_critic_snapshot(_hooks, solve_contract, solve_state, paths)


def _accept_current_critic(paths) -> bool:
    """Check that the approval still applies to the sources."""
    return _command_core._accept_current_critic(_hooks, solve_contract, solve_state, paths)


async def _run_critic(roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one attempt with the selected critic."""
    return await _command_core._run_critic(
        _hooks, build_solve_formal_mcp, solve_state, PIPELINE, roster, paths, critic=critic, attempt=attempt,
    )


async def _run_critics(roster, paths, max_attempts: int | float) -> None:
    """Run the critics in sequence. Keep a separate attempt limit for each critic."""
    return await _command_core._run_critics(_hooks, solve_state, roster, paths, max_attempts)


@click.command(name="solve")
@click.option("--continue", "continue_", is_flag=True, default=False,
              help="Resume the existing solving/formalization state.")
async def solve(continue_):
    """Solve a problem in natural language and verify the solution in Lean."""
    paths = load_paths()
    if not continue_:
        _runtime_core.require_finished_merge(_hooks, paths)
    (paths.unity / "stop-requested").unlink(missing_ok=True)
    roster = _command_core.command_roster(_hooks, solve_state, paths)
    resume = resume_point(paths, "solve", continue_)
    if resume:
        click.echo(f"resuming from phase: {resume}")
    root = paths.project_root
    max_attempts = _attempt_limit()
    fresh = resume is None and not continue_
    if not fresh:
        _command_core.recover_sources(_hooks, solve_jobs, solve_state, paths, root)
    try:
        solve_runtime._owned_outputs(paths, drafts=True)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    if fresh:
        mark_phase("solve", "architect")
    persisted = solve_state.load_state(paths.forum) if not fresh else {}
    persisted_phase = persisted.get("phase")
    if (persisted_phase in {"formalizing", "critic", "complete"}
            and (persisted.get("formalization", {}).get("contract") or {}).get("version") not in {2, 3}):
        raise click.ClickException(
            "This older solve formalization has no source-bound specification for the new verifier. "
            "Its paper, proofs and state were preserved. Start a fresh solve run without --continue; "
            "legacy verification cannot be reused as new acceptance evidence."
        )
    _prepare_solve_environment(
        root, run_architect=fresh, validate_project=persisted_phase != "chunking",
    )

    try:
        problem_sha = solve_spec.problem_digest(paths)
        if fresh:
            reset_solve_workspace(paths)
        elif persisted.get("run_id") and persisted.get("problem_sha256") != problem_sha:
            solve_spec.require_problem_matches(paths, persisted)
        state = solve_state.initialize(
            paths.forum,
            problem_sha,
            worktree.main_commit(root),
            reset=fresh,
        )
        if not fresh and state["phase"] == "chunking":
            solve_runtime.restore_missing_paper(paths, state)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

    # Count solving/formalizing outer loops here. Chunking and critic helpers
    # enforce their own per-agent retry budgets, so MAX_ATTEMPTS=1 still permits
    # one complete happy-path solve run.
    attempts = {"solving": 0, "formalizing": 0}
    try:
        while not stop_requested(root):
            state = solve_state.load_state(paths.forum)
            phase = state.get("phase", "solving")
            if phase in {"chunking", "formalizing", "critic"}:
                require_source_matches(paths, state)
            else:
                solve_spec.require_problem_matches(paths, state)
            if phase == "complete":
                break
            if phase in attempts and attempts[phase] >= max_attempts:
                raise click.ClickException(
                    f"solve exhausted MAX_ATTEMPTS={max_attempts} in the {phase} loop "
                    "before both gates were accepted"
                )

            if phase == "solving":
                await run_solving_runtime(
                    roster,
                    paths,
                    build_solve_mcp(paths, "solving"),
                    load_prompt("solve/SOLVING"),
                )
                attempts["solving"] += 1
                continue

            if phase == "solution_review":
                await _review_current_solution(roster, paths, max_attempts)
                continue

            if phase == "chunking":
                await _chunk_accepted_solution(roster, paths, max_attempts)
                continue

            if phase == "formalizing":
                attempts["formalizing"] += await _command_core._formal_round(
                    _hooks, solve_state, build_solve_formal_mcp, state, roster, paths, root,
                )
                continue

            if phase == "critic":
                if not await _command_core._review_requests(_hooks, solve_state, state, roster, paths, max_attempts):
                    await _run_critics(roster, paths, max_attempts)
                continue

            raise click.ClickException(f"unknown solve phase '{phase}'")

    except Exception:
        _save_incomplete_report(paths)
        raise

    if stop_requested(root):
        _save_incomplete_report(paths)
        click.echo("solve stopped safely; rerun with --continue to resume")
        return

    accepted = persist_report(paths, accepted=True)
    await _command_core.finish_retrospective(_hooks, roster, paths, accepted)
    mark_done(paths, "solve")
    click.echo("solve complete: informal solution and Lean formalization accepted")


command = solve


def _save_incomplete_report(paths) -> None:
    _command_core.save_incomplete_report(_hooks, paths, "solve formalization")
