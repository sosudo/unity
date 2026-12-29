"""Complete the selected Lean declarations and check the original project requirements."""

import asyncio
import copy
import fcntl
import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from threading import Event
from typing import TypedDict

import asyncclick as click
from pydantic import Field
from rich.console import Console

from . import artifacts, library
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


class State(_state_core.ProjectState):
    """Store Formalize tasks, proposed changes and review decisions. Use a lock for each transaction."""

    PIPELINE = "formalize"
    inputs = formalize_spec
    RepresentationRepairRequest = formalize_spec.RepresentationRepairRequest
    SemanticReview = formalize_spec.SemanticReview
    digest = staticmethod(formalize_spec.digest)
    informal_interpretation_hash = staticmethod(formalize_spec.informal_interpretation_hash)
    normalize_informal_nodes = formalize_spec.normalize_informal_nodes
    normalize_outputs = formalize_spec.normalize_outputs
    normalize_requirements = formalize_spec.normalize_requirements
    normalize_spec = formalize_spec.normalize_spec
    task_spec_hash = staticmethod(formalize_spec.task_spec_hash)
    ChunkReplacement = ChunkReplacement
    ChunkRefinement = ChunkRefinement

    PHASES = {"chunking", "formalizing", "critic", "complete"}
    STRATEGY_PHASES = {"formalizing"}
    STRATEGY_STATUSES = {"registered", "claimed", "paused", "incorrect", "succeeded", "cancelled"}
    FORMAL_STATUSES = {"waiting", "active", "review", "approval_pending", "accepted"}
    _ACTIVE_STRATEGIES = {"registered", "claimed", "paused"}

    def load_state(self, forum_dir: 'Path') -> 'dict':
        return self._read_unlocked(Path(forum_dir))

    def refine_chunks(self, forum_dir: 'Path', author: 'str', expected_revision: 'int', changes: 'ChunkRefinement') -> 'dict':
        """Atomic graph edits, never model-written proof/faithfulness statuses."""
        return _state_core.refine_chunks(self, forum_dir, author, expected_revision, changes)


formalize_state = State()
Spec.state = formalize_state


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


class CacheUnavailable(workspace.CacheUnavailable):
    """Report a failure to store the formalize import data."""


class Workspace(workspace.Workspace):
    """Run project jobs and inspect the Lean workspace for Formalize."""

    PIPELINE = "formalize"
    inspector = Path(__file__).with_name("formalize_workspace.lean")
    __file__ = __file__
    subprocess = subprocess
    workspace = workspace
    _checked_files = staticmethod(workspace._checked_files)
    _report = staticmethod(workspace._report)
    JobCancelled = JobCancelled
    CacheUnavailable = CacheUnavailable

    _cancellation: 'ContextVar[Event | None]' = ContextVar("formalize_job_cancellation", default=None)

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


class ContractInspectionError(_contract_core.ContractInspectionError):
    """Report the declaration errors for this pipeline."""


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
    inspector = Path(__file__).with_name("project_contract.lean")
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

    AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
    _EXCLUDED = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
    _CONFIGS = {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}

    def policy_hash(self) -> 'str':
        """Bind reuse to the current formalize checking implementation."""
        directory = Path(__file__).parent
        policy = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in (
            "formalize.py", "project_contract.lean", "formalize_workspace.lean", "core/contract.py",
            "core/spec.py", "core/runtime.py", "core/integration.py", "core/state.py", "core/workspace.py", "core/project.py",
            "core/delta.py", "core/command.py", "core/representation.py",
        )}
        return self.digest(policy)

    def build_sources(self, root: 'Path', *, full: 'bool' = False, layout: 'dict | None' = None,
                      task_id: 'str' = "contract", timings: 'dict | None' = None,
                      baseline: 'dict | None' = None, tasks: 'list[dict] | None' = None) -> 'dict':
        return _contract_core.project_build_sources(
            self, self.formalize_jobs, 'formalize', root, full=full, layout=layout, task_id=task_id,
            timings=timings, baseline=baseline, tasks=tasks,
        )


formalize_contract = Contract()
State.contract = formalize_contract
Contract.state = formalize_state


class Project(_project_core.Project):
    """Record the original Formalize project. Check the selected modules and the permitted files."""

    jobs = formalize_workspace
    subprocess = subprocess
    _core = _project_core
    _RUNTIME = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
    _KINDS = {"theorem", "def", "opaque", "inductive", "constructor", "recursor", "quot", "axiom"}

    def capture_baseline(self, root, target_scope="All", inspection=None, *, project_scope="all"):
        """Record the verifier that checked the original project."""
        policy = self.contract.policy_hash()
        baseline = super().capture_baseline(root, target_scope, inspection, project_scope=project_scope)
        return self._seal({**baseline, "inspector_policy_sha256": policy})


formalize_project = Project()
Spec.scope = formalize_project
Contract.project = formalize_project
Project.contract = formalize_contract


class Delta(_delta_core.Delta):
    """Compare changes with the original Git revision for Formalize. Check each module in its own
import environment."""

    project = formalize_project
    contract = formalize_contract
    subprocess = subprocess
    tarfile = tarfile
    tempfile = tempfile
    _core = _delta_core
    cache_name = "formalize-original-contexts"
    source_ranges = True
    _DECL = _delta_core.RANGED_DECL


formalize_delta = Delta()
Project.delta = Contract.delta = formalize_delta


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

    PIPELINE = "formalize"
    __file__ = __file__
    __name__ = __name__
    _UnsuccessfulTurnError = _UnsuccessfulTurnError
    _CompletionCallbackError = _CompletionCallbackError

    def _claude_worktree_options_import(self):
        """Load the Claude worktree settings when the worker needs them."""
        return formalize_orchestrator.claude_worktree_options

    _console = Console()
    CompletionCallback = _spawn_core.CompletionCallback

    _FORMALIZE_MCP_ENV_KEYS = (
        "PATH", "UNITY_REAL_LAKE", "UNITY_FORMALIZE_PROJECT_ROOT", "UNITY_FORMALIZE_TASK_ID",
        "UNITY_FORMALIZE_PROFILE", "UNITY_FORMALIZE_DRAFT_PATH",
        *_spawn_core.PROJECT_ENV_KEYS,
    )

    _FORMALIZE_UVX_ENV_KEYS = _spawn_core.UVX_ENV_KEYS

    def formalize_mcp_with_runtime_env(
        self, servers: dict, environ: Mapping[str, str],
    ) -> dict:
        """Pass only the permitted worker variables to each local service."""
        return _spawn_core.formal_mcp_with_runtime_env(
            self._FORMALIZE_MCP_ENV_KEYS, self._FORMALIZE_UVX_ENV_KEYS, servers, environ,
        )

    _FORMALIZE_LEAN_INSPECTION_TOOLS = _spawn_core.LEAN_INSPECTION_TOOLS
    _FORMALIZE_AXLE_INSPECTION_TOOLS = _spawn_core.AXLE_INSPECTION_TOOLS
    _FORMALIZE_AXLE_PROOF_TOOLS = _spawn_core.AXLE_PROOF_TOOLS
    _FORMALIZE_ARISTOTLE_INSPECTION_TOOLS = _spawn_core.ARISTOTLE_INSPECTION_TOOLS

    def _formalize_codex_tool_policy(self, mcp_servers: dict, phase: str) -> dict[str, tuple[str, ...]]:
        """Check the requested command and tools against this phase."""
        from .forum.formalize_server import PROFILE_TOOLS

        if phase not in PROFILE_TOOLS:
            raise ValueError(f"unknown formalize MCP phase {phase!r}")
        return _spawn_core.codex_tool_policy(
            mcp_servers, "formalize", phase, "unity.forum.formalize_server", PROFILE_TOOLS[phase],
            proof=phase == "formalizing",
        )

    _formalize_codex_policy_overrides = staticmethod(_spawn_core._codex_policy_overrides)

    def _formalize_codex_shell_overrides(self, environ: Mapping[str, str]) -> tuple[str, ...]:
        return _spawn_core.codex_shell_overrides(self._FORMALIZE_MCP_ENV_KEYS, environ)

    _last_run_stats: dict[str, dict] = {}
    _delta_buf: dict[str, str] = {}

    def _write_codex_config(self, home: Path, agent: Agent, mcp_servers: dict,
                            writable_roots: tuple[Path, ...] = (), *,
                            formalize_phase: str | None = None) -> str | None:
        """Select the tools for this phase and write the Codex settings."""
        policy = (self._formalize_codex_tool_policy(mcp_servers, formalize_phase)
                  if formalize_phase is not None else {})
        return _spawn_core._write_codex_config(
            self, home, agent, mcp_servers, writable_roots, project=True, policy=policy,
        )

    _FORMALIZE_CODEX_MCP_NOTE = _spawn_core.formal_mcp_note("formalize", native=True)

    def _codex_mcp_note(self, profile: str, phase: str | None = None) -> str:
        return _spawn_core._codex_mcp_note(self._FORMALIZE_CODEX_MCP_NOTE, "formalize", profile, phase)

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
        """Run the Antigravity command with the worker settings."""
        return await _spawn_core.antigravity_spawner(
            self, 'FORMALIZE', agent, system_prompt, prompt, cwd, mcp_servers, permission=permission,
            idle_timeout=idle_timeout, subagents=subagents, env_overrides=env_overrides,
            own_process_group=own_process_group, mcp_profile=mcp_profile,
            on_normal_completion=on_normal_completion,
        )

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
            self, self._formalize_external_tools_prompt, self.formalize_mcp_with_runtime_env, "formalize",
            agent, system_prompt, prompt, cwd, mcp_servers, permission=permission, idle_timeout=idle_timeout,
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


class Orchestrator(_command_core.ProjectOrchestrator):
    """Prepare worker sessions, access rules and draft plans for Formalize."""

    PIPELINE = "formalize"
    uuid = uuid
    __file__ = __file__
    library = library
    _shared = _shared
    formalize_mcp_with_runtime_env = formalize_spawn.formalize_mcp_with_runtime_env
    spawn = formalize_spawn.spawn
    ChunkingWorkspace = ChunkingWorkspace
    _console = Console()

    def build_formalize_mcp(self, paths, profile: str) -> dict:
        """MCP servers for one ``unity formalize`` phase.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are formalize-only.
    """
        return _command_core.build_mcp(self.formalize_mcp_with_runtime_env, 'formalize', paths, profile)

    @staticmethod
    def _forum_server():
        from .forum import formalize_server
        return formalize_server

    async def dispatch(
        self, agents, roster, base_prompt, task, cwd, mcp, *,
        tools_prompt="FORMALIZE_FORMALIZING_TOOLS", icrl_enabled=False,
        brief_provider=None, log_context=None, mcp_profile="formalize",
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
            'Formalize shell commands must stay inside the native sandbox.', cwd, writable_roots,
        )

    main_commit = staticmethod(_shared.main_commit)
    link_runtime_state = staticmethod(_shared.link_runtime_state)
    symlink_lake_cache = staticmethod(_shared.symlink_lake_cache)

    def create_worktree(self, name: str, project_path: Path) -> Path:
        """Make a new private worktree and branch for the Formalize agent. Start it at the Git default start point.

    Existing work causes ValueError. This function does not overwrite it.
    """
        return _command_core.create_worktree(self, name, project_path, base=None,
                                     error="existing Formalize work must be recovered, not overwritten")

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
        """Bind each statement review to the verifier and the review rules."""
        return self.contract.digest([self._review_hash(Path(__file__)), self.contract.policy_hash()])

    def current_representation_review(self, state: 'dict', task_id: 'str') -> 'dict | None':
        return _representation_core.current_representation_review(self, state, task_id)

    async def representation_review_turn(self, agent, roster, paths, task_id: 'str',
                                         *, interrupt_event: 'asyncio.Event | None' = None) -> 'dict':
        """Use the current worker settings for one review."""
        return await self._review_turn(
            agent, roster, paths, task_id, interrupt_event,
            orchestrator=formalize_orchestrator, build_mcp=formalize_orchestrator.build_formalize_mcp,
            runtime=formalize_runtime, workers=formalize_spawn, worktree=formalize_orchestrator,
        )

    def _project_verification(self, state: 'dict', snapshot: 'dict', *, accepted: 'bool' = False) -> 'dict':
        return self._project_coverage(self.formalize_scope, None, state, snapshot, accepted=accepted)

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
State.reviews = Contract.reviews = formalize_representation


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

    async def run_formalizing_runtime(self, roster, paths, mcp: 'dict', base_prompt: 'str') -> 'dict':
        """Start workers for available tasks. Use Forum events to check their submissions."""
        return await self._run_workers(FormalWorkers, roster, paths, mcp, base_prompt)


formalize_runtime = Runtime()
Orchestrator.runtime = formalize_runtime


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
    """Check if the scheduler completed an attempt."""
    return _command_core._formal_round_attempted(PIPELINE, state, previous_round)


async def _run_retrospective(roster, paths) -> dict:
    """Record the result of the retrospective for this run."""
    return await _command_core._run_retrospective(
        _hooks, build_formalize_mcp, formalize_state, 'formalize', roster, paths,
    )


def _brief_provider(paths, profile: str):
    return lambda author: forum_brief(paths, profile, author)


def _prepare_formalize_environment(root, *, validate_project: bool = True, baseline: dict | None = None) -> None:
    """Check the project with its pinned packages."""
    _command_core.prepare_project(formalize_jobs, formalize_contract, root, validate_project, baseline)


async def _chunk_source(roster, paths, max_attempts: int | float) -> None:
    """Use this pipeline to prepare the formal tasks."""
    return await _command_core.chunk_sources(
        _hooks, formalize_orchestrator, formalize_spec, formalize_runtime,
        formalize_contract, formalize_state, roster, paths, max_attempts,
    )


def _prepare_critic_snapshot(paths) -> bool:
    """Check the current verification record before the critic starts."""
    return _command_core._prepare_critic_snapshot(_hooks, formalize_contract, formalize_state, paths)


def _accept_current_critic(paths) -> bool:
    """Check that the approval still applies to the sources."""
    return _command_core._accept_current_critic(_hooks, formalize_contract, formalize_state, paths)


async def _run_critic(roster, paths, *, critic, attempt: int = 1) -> None:
    """Run one attempt with the selected critic."""
    return await _command_core._run_critic(
        _hooks, build_formalize_mcp, formalize_state, 'formalize', roster, paths, critic=critic,
        attempt=attempt,
    )


async def _run_critics(roster, paths, max_attempts: int | float) -> None:
    """Run the critics in sequence. Keep a separate attempt limit for each critic."""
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


def _saved_verifier(state):
    """Identify the verifier that made the saved baseline and its module records."""
    baseline = state.get("project_baseline") or {}
    formal = state["formalization"]
    bound = (formal.get("contract") or {}).get("project_baseline") or {}
    if not isinstance(baseline, dict) or not isinstance(bound, dict):
        return None
    policy = baseline.get("inspector_policy_sha256")
    if policy is None:
        # Earlier baselines only stored the verifier in native checks.
        contexts = bound.get("original_contexts") or {}
        if isinstance(contexts, dict) and contexts:
            receipt = next(iter(contexts.values()))
            if isinstance(receipt, dict):
                policy = receipt.get("inspector_policy_sha256")
        if not policy:
            policy = (formal.get("review_snapshot") or {}).get("policy_sha256")
        if not policy:
            for task in state.get("formal_tasks", {}).values():
                key = task.get("accepted_candidate") or task.get("representation", {}).get("candidate_id")
                candidate = state.get("formal_candidates", {}).get(key, {})
                policy = (candidate.get("verification") or {}).get("policy_sha256")
                if policy:
                    break
    return policy


def _saved_checks(state):
    """Check the seals with the recorded policy. Never use it to accept a result."""
    saved = _saved_verifier(state)
    if not saved or saved == formalize_contract.policy_hash():
        return formalize_contract

    class SavedDelta(Delta):
        def _receipt_identity(self, baseline, module):
            return {**super()._receipt_identity(baseline, module), "inspector_policy_sha256": saved}

    checks = copy.copy(formalize_contract)
    checks.project = copy.copy(formalize_project)
    checks.delta = checks.project.delta = SavedDelta()
    return checks


def _regenerate_baseline(root, state, saved):
    """Check the immutable Git revision again. Keep the exact input files and target scope."""
    old = state["project_baseline"]
    contract = state["formalization"].get("contract") or {}
    bound = contract.get("project_baseline") or old
    if (not saved.project.baseline_is_valid(old)
            or contract and (not saved._baseline_matches(state, contract)
                             or contract.get("sha256") != saved._seal_contract(contract)["sha256"])):
        raise ValueError("Cannot refresh damaged Formalize evidence")
    allowed = {row["lean_file"] for row in saved._binding_tasks(contract)}
    # Check noneditable inputs before any Lake command. Check body edits with
    # fresh source locations before building the current project.
    _project_core.require_pinned_inputs(saved.project, root, bound, allowed_new_paths=allowed,
                                        contract=saved, scope_module=saved.project)
    _project_core.require_no_new_inputs(saved, root, bound, allowed)
    project = formalize_project
    with tempfile.TemporaryDirectory(prefix="formalize-original-") as directory:
        tree = Path(directory).resolve()
        project._git(root, "clone", "--quiet", "--no-checkout", "--shared", "--", str(root), str(tree))
        project._git(tree, "-c", "core.hooksPath=/dev/null", "checkout", "-q", "-B", old["branch"], old["head"])
        if (project._git(tree, "rev-parse", "HEAD") != old["head"]
                or project._tracked(tree) != old["tracked_files"]
                or formalize_contract._file_hashes(tree, build_dir=old["layout"]["build_dir"]) != old["files"]):
            raise ValueError("The original Git inputs differ from the saved baseline")
        _delta_core.link_original_packages(root, tree)
        if formalize_contract._dependencies(tree) != old["environment"]["dependencies"]:
            raise ValueError("The original project dependencies changed")
        current = project.capture_baseline(tree, old["target_scope"], project_scope=project.mode(old))
        current = project._seal({**current, "project_root": old["project_root"]})
        expected = project._seal({**old, "inspector_policy_sha256": formalize_contract.policy_hash()})
        if current != expected:
            raise ValueError("The new verifier found different original project inputs or declarations")
        if not contract:
            return current, {}
        files = {module: path for path, module in old["layout"]["modules"].items()}
        names = bound["scope"]["existing_targets"]
        plan = {"existing_targets": names, "chunks": [
            {"lean_decl": name, "lean_file": files[bound["declarations"][name]["module"]]} for name in names]}
        refreshed = project.bind_scope(current, plan, root=tree)
        before = bound.get("original_contexts", {})
        after = refreshed.get("original_contexts", {})
        if set(before) != set(after):
            raise ValueError("The original module set changed")
        for module, record in before.items():
            prior = record["inspection"]
            updated = after[module]["inspection"]
            keys = ("project_records", "project_axioms", "project_sorries", "project_used_axioms", "source_ranges")
            if any(key in prior and prior[key] != updated.get(key) for key in keys):
                raise ValueError("Original declaration evidence changed in " + module)
        expected = {**bound, "origin_sha256": current["sha256"],
                    "inspector_policy_sha256": current["inspector_policy_sha256"]}
        if "original_contexts" in bound:
            expected["original_contexts"] = after
        if refreshed != project._seal(expected):
            raise ValueError("The selected original declarations or scope changed")
        result = formalize_contract._seal_contract({**contract, "project_baseline": refreshed})
        if not formalize_contract._baseline_matches({"project_baseline": current}, result):
            raise ValueError("The regenerated Formalize baseline does not match the original project")
        return current, result


def _save_refresh(paths, previous, baseline, contract):
    """Save the old evidence. Request new checks and reviews for the adopted results."""
    formalize_project.require_original_branch(paths.project_root, baseline)
    formalize_project._require_clean(paths.project_root)
    if contract and not formalize_contract._baseline_matches({"project_baseline": baseline}, contract):
        raise ValueError("The recheck changed the original Formalize baseline")
    with formalize_state.transaction(paths.forum) as state:
        if (state != previous or worktree.main_commit(paths.project_root) != state["formalization"]["main_sha"]
                or formalize_contract.policy_hash() != baseline["inspector_policy_sha256"]):
            raise ValueError("The run, project or verifier changed during baseline regeneration")
        formal = state["formalization"]
        archive = paths.forum / ("formalize-before-refresh-" + formalize_state.digest(state) + ".json")
        if archive.exists():
            if json.loads(archive.read_text()) != state:
                raise ValueError("Conflicting Formalize history")
        else:
            with tempfile.NamedTemporaryFile(mode="w", dir=paths.forum) as stream:
                json.dump(state, stream, sort_keys=True)
                stream.flush()
                archive.hardlink_to(stream.name)
        state["project_baseline"] = baseline
        if contract:
            formal["contract"] = contract
            formalize_state._invalidate_review(state)
            formal["accepted_verdict_id"] = None
            if state["phase"] in {"critic", "complete"}:
                state["phase"], formal["status"] = "formalizing", "active"
            formalize_representation._policy_hash.cache_clear()
            for key, task in state["formal_tasks"].items():
                if task.get("faithfulness", {}).get("status") == "approved":
                    task["faithfulness"] = {"status": "unreviewed", "verdict_id": None}
                # A return to an earlier verifier must not restore its old approval.
                prior = formalize_representation.current_representation_review(state, key)
                if prior and prior.get("status") == "aligned":
                    state["representation_reviews"].pop(prior["input_sha256"])
                formalize_representation.queue_representation_review(state, key)
        formalize_state._event(state, "formalize_baseline_regenerated", previous=archive.name,
                               head=baseline["head"], baseline_sha256=baseline["sha256"],
                               policy_sha256=baseline["inspector_policy_sha256"])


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
    if fresh:
        _runtime_core.require_finished_merge(_hooks, paths)
    saved = formalize_contract if fresh else _saved_checks(previous)
    if not fresh and not saved.project.baseline_is_valid(previous.get("project_baseline")):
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
    if not fresh and saved_contract and not saved._baseline_matches(previous, saved_contract):
        raise click.ClickException(
            "saved Formalize contract does not match the original project baseline; "
            "refusing continuation before project execution"
        )
    source = _command_core.source_input(_hooks, paths, previous, fresh)
    roster = _command_core.command_roster(_hooks, formalize_state, paths)
    if not fresh:
        _command_core.recover_sources(_hooks, formalize_jobs, formalize_state, paths, root)
        previous = formalize_state.load_state(paths.forum)
        saved = _saved_checks(previous)
    refresh = saved is not formalize_contract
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
            if refresh:
                (paths.unity / "stop-requested").unlink(missing_ok=True)
                click.echo("Checking the original Git revision with the current verifier...")
                baseline, contract = _regenerate_baseline(root, previous, saved)
            formalize_project.require_pinned_inputs(
                root, contract.get("project_baseline") or baseline,
                allowed_new_paths={row["lean_file"] for row in formalize_contract._binding_tasks(contract)})
            if not refresh:
                (paths.unity / "stop-requested").unlink(missing_ok=True)
            verification_baseline = contract.get("project_baseline") or baseline
            if formalize_scope.mode(verification_baseline) in {"changes", "libraries"}:
                _prepare_formalize_environment(root, baseline=verification_baseline)
            else:
                _prepare_formalize_environment(root)
            if contract:
                completed = {key for key, row in previous["formal_tasks"].items() if row["status"] == "complete"}
                if refresh and contract.get("bindings"):
                    check = formalize_contract.check_formal_contract(
                        root, contract, list(previous["formal_tasks"].values()), completed=completed)
                    if not check["passed"]:
                        raise ValueError("Formalize recheck failed: " + "; ".join(check["issues"]))
                    contract = check["proposed_contract"]
                    issues = []
                else:
                    issues = formalize_contract._project_context_issues(
                        root, contract, formalize_contract._binding_tasks(contract),
                        completed=completed, final=False)
            else:
                issues = formalize_project.validate_baseline(root, baseline)
            if issues:
                raise ValueError("existing project context changed: " + "; ".join(issues))
        scope = scope_bytes(paths)
        formalize_state.initialize_source(
            paths.forum, hashlib.sha256(scope).hexdigest(), worktree.main_commit(root),
            source, reset=fresh, project_baseline=previous["project_baseline"] if refresh else baseline,
        )
        if refresh:
            _save_refresh(paths, previous, baseline, contract)
        await _command_core.run_source_phases(
            _hooks, formalize_state, build_formalize_mcp, roster, paths, root, max_attempts,
        )
    except (OSError, ValueError, click.ClickException) as exc:
        _save_incomplete_report(paths)
        if isinstance(exc, click.ClickException):
            raise
        raise click.ClickException(str(exc)) from exc

    await _command_core.finish_source_run(_hooks, roster, paths, root)
command = formalize


def _save_incomplete_report(paths) -> None:
    _command_core.save_incomplete_report(_hooks, paths, "formalization")
