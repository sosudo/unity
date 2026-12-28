"""Formalize the supplied documents in the scope that UNITY.md specifies."""

import asyncio
import hashlib
import json
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import lru_cache
from itertools import accumulate
from pathlib import Path
from threading import Event
from typing import TypedDict

import asyncclick as click
from pydantic import Field
from rich.console import Console

from . import artifacts, lake, library, worktree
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


class SourceReview(_representation_core.Review):
    """Record the critic's independent check of one supplied document."""

    checked_anchor_ids: list[str]
    missing_claims: list[str]
    rationale: str = Field(min_length=1)


class SemanticReview(_representation_core.SemanticReview):
    """Evidence bound to one controller-verified source and kernel snapshot."""

    requirements: list[RequirementReview]
    repair_reviews: list[RepairReview] = Field(default_factory=list)
    source_coverage: dict[str, SourceReview] = Field(default_factory=dict)


_CLAIM = r"(?:theorem|lemma|corollary|proposition|definition|conjecture|claim|axiom)"
_LABEL = re.compile(
    rf"(?im)^[ \t]*(?:\#{{1,6}}\s+)?(?:\*\*|__)?{_CLAIM}[ \t]+(?:\d+(?:\.\d+)*[a-z]?|[a-z])"
    rf"(?=[.:)\]*\s_-]|$)|\\begin\s*\{{{_CLAIM}\*?\}}"
)


def _check_anchors(paths, source, plan):
    """Check text excerpts and locate labeled claims independently of the plan."""
    for row in source["source_refs"]:
        ref = row["ref_id"]
        if not row.get("artifact_id"):
            raise ValueError(f"{ref} has no saved artifact")
        payload = artifacts.artifact_bytes(paths.artifacts, row["artifact_id"])
        if hashlib.sha256(payload).hexdigest() != row["sha256"]:
            raise ValueError(f"Source artifact changed: {ref}")
        if not payload.strip() or payload.startswith(b"%PDF-") or b"\0" in payload:
            continue  # The critic checks images, PDF files and other binary sources.
        try:
            text = payload.decode("utf-8-sig")
        except UnicodeDecodeError:
            continue
        if row["path"].lower().endswith((".tex", ".latex")):
            text = re.sub(r"(?m)(?<!\\)%.*$", "", text)
        anchors = [a for a in plan["anchors"] if a["source_ref"] == ref]
        body = " ".join(text.split())
        excerpts = []
        lines = text.splitlines(keepends=True)
        offsets = list(accumulate(map(len, lines), initial=0))
        for anchor in anchors:
            excerpt = " ".join(anchor["excerpt"].split())
            if not excerpt or excerpt not in body:
                raise ValueError(f"{ref}: anchor {anchor['id']} needs an exact source excerpt")
            location = re.fullmatch(r"(?i)(?:lines?\s+|L)(\d+)(?:\s*[-–]\s*L?(\d+))?", anchor["location"])
            if location:
                first, last = int(location[1]), int(location[2] or location[1])
                if not 1 <= first <= last <= len(lines) or excerpt not in " ".join(
                        "".join(lines[first - 1:last]).split()):
                    raise ValueError(f"{ref}: excerpt for {anchor['id']} is outside its line range")
            if body.count(excerpt) == 1:
                excerpts.append((excerpt, None))
            elif location and first == last and lines[first - 1].count(excerpt) == 1:
                # Distinct claims can contain the same text. Bind each copy to its line.
                excerpts.append((excerpt, offsets[first - 1] + lines[first - 1].index(excerpt)))
        labels = list(_LABEL.finditer(text))
        for index, label in enumerate(labels):
            end = labels[index + 1].start() if index + 1 < len(labels) else len(text)
            if label.group().startswith("\\begin"):
                closing = text.find("\\end{" + label.group().split("{")[1], label.end())
                if closing >= 0:
                    end = min(end, closing)
            claim = " ".join(text[label.start():end].split())
            # One short excerpt must not account for several distinct claims.
            if not any(excerpt in claim and (pos is None or label.start() <= pos < end)
                       for excerpt, pos in excerpts):
                raise ValueError(f"{ref}: add a unique excerpt for {label.group().strip()} "
                                 "as a target, reference or explicit exclusion")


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


class State(_state_core.DocumentState):
    """Store Autoformalize tasks, proposed changes and review decisions. Use a lock for each
transaction."""

    PIPELINE = "autoformalize"
    inputs = autoformalize_spec
    RepresentationRepairRequest = autoformalize_spec.RepresentationRepairRequest
    SemanticReview = autoformalize_spec.SemanticReview
    digest = staticmethod(autoformalize_spec.digest)
    informal_interpretation_hash = staticmethod(autoformalize_spec.informal_interpretation_hash)
    normalize_informal_nodes = autoformalize_spec.normalize_informal_nodes
    normalize_outputs = autoformalize_spec.normalize_outputs
    normalize_requirements = autoformalize_spec.normalize_requirements
    normalize_spec = autoformalize_spec.normalize_spec
    task_spec_hash = staticmethod(autoformalize_spec.task_spec_hash)
    ChunkReplacement = ChunkReplacement
    ChunkRefinement = ChunkRefinement

    PHASES = {"chunking", "formalizing", "critic", "complete"}
    STRATEGY_PHASES = {"formalizing"}
    STRATEGY_STATUSES = {"registered", "claimed", "paused", "incorrect", "succeeded", "cancelled"}
    FORMAL_STATUSES = {"waiting", "active", "review", "approval_pending", "accepted"}
    _ACTIVE_STRATEGIES = {"registered", "claimed", "paused"}

    def load_state(self, forum_dir: 'Path') -> 'dict':
        return self._read_unlocked(Path(forum_dir))

    def _validate_semantic_review(self, state, review, *, approved, author=""):
        """Require an independent source inventory before final approval."""
        super()._validate_semantic_review(state, review, approved=approved, author=author)
        if not approved:
            return
        coverage = review["source_coverage"]
        if set(coverage) != self.source_refs(state):
            raise ValueError("source_coverage must include every supplied document")
        anchors = state["formalization"]["spec"]["anchors"]
        for ref, row in coverage.items():
            expected = sorted(a["id"] for a in anchors if a["source_ref"] == ref)
            if (sorted(row["checked_anchor_ids"]) != expected or row["missing_claims"]
                    or not row["rationale"].strip()):
                raise ValueError(f"Review all anchors and resolve missing claims in {ref}")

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

    def refine_chunks(self, forum_dir: 'Path', author: 'str', expected_revision: 'int', changes: 'ChunkRefinement') -> 'dict':
        """Atomic graph edits, never model-written proof/faithfulness statuses."""
        return _state_core.refine_chunks(self, forum_dir, author, expected_revision, changes)


autoformalize_state = State()
Spec.state = autoformalize_state


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


class CacheUnavailable(workspace.CacheUnavailable):
    """Report a failure to store the autoformalize import data."""


class Workspace(workspace.Workspace):
    """Run project jobs and inspect the Lean workspace for Autoformalize."""

    PIPELINE = "autoformalize"
    inspector = Path(__file__).with_name("source_workspace.lean")
    __file__ = __file__
    subprocess = subprocess
    workspace = workspace
    JobCancelled = JobCancelled
    CacheUnavailable = CacheUnavailable

    _cancellation: 'ContextVar[Event | None]' = ContextVar("autoformalize_job_cancellation", default=None)


autoformalize_workspace = Workspace()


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
    state = autoformalize_state
    PIPELINE = "autoformalize"
    __file__ = __file__
    inspector = Path(__file__).with_name("source_contract.lean")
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

    def prepare_source_contract(self, paths, dag: 'dict', *, state: 'dict | None' = None,
                                environment: 'dict | None' = None, main_sha: 'str | None' = None) -> 'dict':
        """Reject missing claims while the chunker can still correct the plan."""
        if state is None:
            state = self.state.load_state(paths.forum)
        contract = super().prepare_source_contract(
            paths, dag, state=state, environment=environment, main_sha=main_sha,
        )
        _check_anchors(paths, self.state.formal_source(state), contract["spec"])
        return contract

    def policy_hash(self) -> 'str':
        """Bind reuse to the current autoformalize checking implementation."""
        directory = Path(__file__).parent
        policy = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in (
            "autoformalize.py", "source_contract.lean", "source_workspace.lean",
            "core/contract.py", "core/spec.py", "core/runtime.py", "core/integration.py", "core/state.py",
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
State.contract = autoformalize_contract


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

    PIPELINE = "autoformalize"
    __file__ = __file__
    __name__ = __name__
    _UnsuccessfulTurnError = _UnsuccessfulTurnError
    _CompletionCallbackError = _CompletionCallbackError

    def _claude_worktree_options_import(self):
        """Load the Claude worktree settings when the worker needs them."""
        return autoformalize_orchestrator.claude_worktree_options

    def _worktree_write_roots(self, cwd: Path) -> tuple[Path, ...]:
        """Add the lesson library only for the assigned retrospective worker."""
        roots = super()._worktree_write_roots(cwd)
        return roots + _command_core.retrospective_outputs(cwd)[:1]

    _console = Console()
    CompletionCallback = _spawn_core.CompletionCallback

    _AUTOFORMALIZE_MCP_ENV_KEYS = (
        "PATH", "UNITY_REAL_LAKE", "UNITY_AUTOFORMALIZE_PROJECT_ROOT", "UNITY_AUTOFORMALIZE_TASK_ID",
        "UNITY_AUTOFORMALIZE_PROFILE", "UNITY_AUTOFORMALIZE_DRAFT_PATH",
        *_spawn_core.WORKER_ENV_KEYS,
    )

    def autoformalize_mcp_with_runtime_env(
        self, servers: dict, environ: Mapping[str, str],
    ) -> dict:
        """Pass only the permitted worker variables to the local Lean server."""
        return _spawn_core.lean_mcp_env(self._AUTOFORMALIZE_MCP_ENV_KEYS, servers, environ)

    _last_run_stats: dict[str, dict] = {}
    _delta_buf: dict[str, str] = {}

    _write_codex_config = staticmethod(_spawn_core._source_write_codex_config)

    _AUTOFORMALIZE_CODEX_MCP_NOTE = _spawn_core.formal_mcp_note("autoformalize", native=False)

    def _codex_mcp_note(self, profile: str, phase: str | None = None) -> str:
        return _spawn_core._codex_mcp_note(self._AUTOFORMALIZE_CODEX_MCP_NOTE, "autoformalize", profile, phase)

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
        """Run the Antigravity command with the worker settings."""
        return await _spawn_core.antigravity_spawner(
            self, 'AUTOFORMALIZE', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
            idle_timeout=idle_timeout, subagents=subagents, env_overrides=env_overrides,
            own_process_group=own_process_group, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
        )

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


class Orchestrator(_command_core.Orchestrator):
    """Prepare worker sessions, access rules and draft plans for Autoformalize."""

    PIPELINE = "autoformalize"
    uuid = uuid
    __file__ = __file__
    library = library
    autoformalize_mcp_with_runtime_env = autoformalize_spawn.autoformalize_mcp_with_runtime_env
    spawn = autoformalize_spawn.spawn
    ChunkingWorkspace = ChunkingWorkspace
    _console = Console()

    def build_autoformalize_mcp(self, paths, profile: str) -> dict:
        """MCP servers for one ``unity autoformalize`` phase.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are autoformalize-only.
    """
        return _command_core.build_mcp(
            self.autoformalize_mcp_with_runtime_env, 'autoformalize', paths, profile,
        )

    @staticmethod
    def _forum_server():
        from .forum import autoformalize_server
        return autoformalize_server

    async def dispatch(
        self, agents, roster, base_prompt, task, cwd, mcp, *,
        tools_prompt="AUTOFORMALIZE_FORMALIZING_TOOLS", icrl_enabled=False,
        brief_provider=None, log_context=None, mcp_profile="autoformalize",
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
        return self._review_hash(Path(__file__))

    def current_representation_review(self, state: 'dict', task_id: 'str') -> 'dict | None':
        return _representation_core.current_representation_review(self, state, task_id)

    async def representation_review_turn(self, agent, roster, paths, task_id: 'str',
                                         *, interrupt_event: 'asyncio.Event | None' = None) -> 'dict':
        """Use the current worker settings for one review."""
        from . import worktree
        return await self._review_turn(
            agent, roster, paths, task_id, interrupt_event,
            orchestrator=autoformalize_orchestrator, build_mcp=autoformalize_orchestrator.build_autoformalize_mcp,
            runtime=autoformalize_runtime, workers=autoformalize_spawn, worktree=worktree,
        )

    def completion_report(self, state: 'dict', *, accepted: 'bool' = True) -> 'dict':
        """List the source, checks and decisions for this report."""
        return self._source_report(state, accepted=accepted)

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
State.reviews = autoformalize_representation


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

    async def run_formalizing_runtime(self, roster, paths, mcp: 'dict', base_prompt: 'str') -> 'dict':
        """Start workers for available tasks. Use Forum events to check their submissions."""
        return await self._run_workers(FormalWorkers, roster, paths, mcp, base_prompt)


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
    """Check if the scheduler completed an attempt."""
    return _command_core._formal_round_attempted(PIPELINE, state, previous_round)


async def _run_retrospective(roster, paths) -> dict:
    """Record the result of the retrospective for this run."""
    return await _command_core._run_retrospective(
        _hooks, build_autoformalize_mcp, autoformalize_state, PIPELINE, roster, paths,
    )


def _brief_provider(paths, profile: str):
    return lambda author: forum_brief(paths, profile, author)


def _prepare_autoformalize_environment(root, *, run_architect: bool, validate_project: bool = True) -> None:
    """Prepare the Lean project before the workers start."""
    _command_core.prepare_sources(_hooks, autoformalize_jobs, root, run_architect, validate_project)


async def _chunk_source(roster, paths, max_attempts: int | float) -> None:
    """Use this pipeline to prepare the formal tasks."""
    return await _command_core.chunk_sources(
        _hooks, autoformalize_orchestrator, autoformalize_spec, autoformalize_runtime,
        autoformalize_contract, autoformalize_state, roster, paths, max_attempts,
    )


def _prepare_critic_snapshot(paths) -> bool:
    """Check the current verification record before the critic starts."""
    return _command_core._prepare_critic_snapshot(_hooks, autoformalize_contract, autoformalize_state, paths)


def _accept_current_critic(paths) -> bool:
    """Check that the approval still applies to the sources."""
    return _command_core._accept_current_critic(_hooks, autoformalize_contract, autoformalize_state, paths)


async def _run_critic(roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one attempt with the selected critic."""
    return await _command_core._run_critic(
        _hooks, build_autoformalize_mcp, autoformalize_state, PIPELINE, roster, paths, critic=critic, attempt=attempt,
    )


async def _run_critics(roster, paths, max_attempts: int | float) -> None:
    """Run the critics in sequence. Keep a separate attempt limit for each critic."""
    return await _command_core._run_critics(_hooks, autoformalize_state, roster, paths, max_attempts)


@click.command(name="autoformalize")
@click.option("--continue", "continue_", is_flag=True, default=False,
              help="Resume the existing supplied-source formalization state.")
async def autoformalize(continue_):
    """Formalize documents added with `unity source add`; UNITY.md specifies scope."""
    paths = autoformalize_paths(load_paths())
    root = paths.project_root
    if not continue_ or not autoformalize_state.state_path(paths.forum).exists():
        _runtime_core.require_finished_merge(_hooks, paths)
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
    source = _command_core.source_input(_hooks, paths, previous, fresh)
    if not fresh and previous["phase"] != "chunking":
        try:
            formal = previous["formalization"]
            _check_anchors(paths, source, formal["spec"])
            if previous["phase"] == "complete":
                verdict = next((v for v in previous["critic_verdicts"]
                                if v["verdict_id"] == formal["accepted_verdict_id"]), None)
                if not verdict or not verdict["review"].get("source_coverage"):
                    raise ValueError("The previous approval lacks an independent source inventory")
        except (KeyError, ValueError, OSError) as exc:
            raise click.ClickException(f"{exc}. Check the saved sources or start a fresh run.") from exc
    roster = _command_core.command_roster(_hooks, autoformalize_state, paths)
    if not fresh:
        _command_core.recover_sources(_hooks, autoformalize_jobs, autoformalize_state, paths, root)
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

        await _command_core.run_source_phases(
            _hooks, autoformalize_state, build_autoformalize_mcp, roster, paths, root, max_attempts,
        )
    except (OSError, ValueError, click.ClickException) as exc:
        _save_incomplete_report(paths)
        if isinstance(exc, click.ClickException):
            raise
        raise click.ClickException(str(exc)) from exc

    await _command_core.finish_source_run(_hooks, roster, paths, root)
command = autoformalize


def _save_incomplete_report(paths) -> None:
    _command_core.save_incomplete_report(_hooks, paths, "autoformalization")
