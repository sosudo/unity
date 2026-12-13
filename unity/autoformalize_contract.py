"""Check the Autoformalize declarations against the formal specification. The critic must check
that the specification has the intended meaning. Use a trusted Lean installation and trusted
dependencies. These checks do not restrict external input or output during elaboration. If a
change affects the target structure, revise the representation explicitly.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import artifacts, autoformalize_cache, autoformalize_jobs, autoformalize_native, autoformalize_workspace
from .autoformalize_spec import library_declarations, normalize_outputs, normalize_requirements, normalize_spec, task_spec_hash
from .core import contract as _contract_core
from .core.contract import (
    _alpha_binders, _binding_tasks, _external_evidence, _git, _native_axioms, _prerequisite_blocker,
    _prerequisite_evidence, _seal_contract, _semantic_record, digest, measure, prerequisite_blockers,
)


def _load_state_api():
    """Load the state module when the contract needs it."""
    from . import autoformalize_state
    return autoformalize_state


_hooks = sys.modules[__name__]


AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
_EXCLUDED = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
_CONFIGS = {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}


class ContractEnvironmentError(ValueError):
    """Dependency inspection failed; another chunking attempt cannot repair it."""


class ContractInspectionError(ValueError):
    """Kernel diagnostic with exact failed witness names, not parsed prose."""

    def __init__(self, message: str, declaration_errors: list[dict] | None = None,
                 project_declarations: list[dict] | None = None):
        super().__init__(message)
        self.declaration_errors = declaration_errors or []
        self.project_declarations = project_declarations or []


def policy_hash() -> str:
    """Bind reuse to the current autoformalize checking implementation."""
    directory = Path(__file__).parent
    policy = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in (
        "autoformalize_contract.py", "autoformalize_contract.lean",
        "autoformalize_spec.py", "autoformalize_runtime.py", "autoformalize_state.py",
        "autoformalize_workspace.py", "autoformalize_workspace.lean",
        "autoformalize_native.py", "autoformalize_jobs.py", "autoformalize_cache.py",
        "core/contract.py", "core/spec.py", "core/runtime.py", "core/workers.py", "core/state.py",
        "core/workspace.py", "core/native.py", "core/jobs.py", "core/cache.py",
    )}
    return digest(policy)


def observe_failure_inputs(root: Path, contract: dict) -> dict:
    """Read current retry inputs only when a known rejection needs comparison."""
    return _contract_core.observe_failure_inputs(_hooks, root, contract)


def source_files(root: Path, *, build_dir: str | None = None) -> list[Path]:
    """Include untracked Lean sources too; Git HEAD alone is not a build identity."""
    return _contract_core.source_files(_hooks, root, build_dir=build_dir)


def _file_hashes(
    root: Path, *, build_dir: str | None = None,
    allow_internal_file_symlinks: bool = False,
) -> dict:
    # Lean elaboration can read non-Lean inputs (e.g. include_str). Include all
    # local non-runtime inputs, even when untracked or ignored by Git.
    return _contract_core._file_hashes(
        _hooks, root, build_dir=build_dir, allow_internal_file_symlinks=allow_internal_file_symlinks,
    )


def _dependency_file_hashes(root: Path) -> dict:
    """Exclude conventional Lake hash caches, not their actual source inputs."""
    return _contract_core._dependency_file_hashes(_hooks, root)


def _dependencies(root: Path) -> dict:
    """Pin actual dependency source bytes, including local/path dependencies.

    Build output is excluded. Do not trust the manifest revision alone when a
    shared package checkout can have local edits.
    """
    return _contract_core._source_dependencies(_hooks, root)


def environment_identity(root: Path) -> dict:
    return _contract_core.environment_identity(_hooks, autoformalize_jobs, root)


def source_identity(root: Path, *, layout: dict | None = None) -> dict:
    """Bind source bytes AND Lake ownership; only reuse layout within a candidate.

    Fresh boundary calls rediscover the layout and fingerprint dependencies. The
    versioned hash also invalidates pre-layout-bound verification receipts.
    """
    layout = workspace_layout(root) if layout is None else layout
    return {"main_sha": _git(root, "rev-parse", "HEAD"),
            "source_sha256": digest({"version": 2, "workspace": layout,
                                     "files": _file_hashes(root, build_dir=layout["build_dir"])}),
            "environment": environment_identity(root)}


def workspace_layout(root: Path) -> dict:
    return _contract_core.workspace_layout(_hooks, autoformalize_workspace, root)


def workspace_modules(root: Path) -> dict[str, str]:
    return workspace_layout(root)["modules"]


def module_for_file(root: Path, filename: str, modules: dict | None = None) -> str:
    return _contract_core.module_for_file(_hooks, root, filename, modules)


def inspect_environment(root: Path, tasks: list[dict], *, layout: dict | None = None,
                        timings: dict | None = None,
                        external_declarations: list[str] | None = None,
                        prerequisite_declarations: list[str] | None = None,
                        _compiled_before: dict | None = None) -> dict:
    # Import every project module: generated/private dependencies are inspected by
    # the Lean helper, not filtered through the web blueprint presentation model.
    return _contract_core.source_inspect_environment(
        _hooks, autoformalize_cache, autoformalize_jobs, autoformalize_native, 'autoformalize', root,
        tasks, layout=layout, timings=timings, external_declarations=external_declarations,
        prerequisite_declarations=prerequisite_declarations, _compiled_before=_compiled_before,
    )


def inspect_declarations(root: Path, tasks: list[dict]) -> dict:
    return inspect_environment(root, tasks)["targets"]


def _external_records(records: dict, *, fingerprint_version: int = 1) -> dict:
    """Freeze kernel identities; human-readable signatures are display evidence only."""
    return _contract_core._external_records(_hooks, records, fingerprint_version=fingerprint_version)


def build_sources(root: Path, *, full: bool = False, layout: dict | None = None,
                  task_id: str = "contract", timings: dict | None = None) -> dict:
    return _contract_core.source_build_sources(
        _hooks, autoformalize_jobs, 'autoformalize', root, full=full, layout=layout, task_id=task_id,
        timings=timings,
    )


def freeze_formal_contract(paths, dag: dict) -> dict:
    """Build the chunker's scaffold and freeze its meaning before proof search."""
    return _contract_core.source_freeze_formal_contract(_hooks, 'autoformalize', paths, dag)


def prepare_source_contract(paths, dag: dict, *, state: dict | None = None,
                            environment: dict | None = None, main_sha: str | None = None) -> dict:
    """Pin an informal plan without generating, building, or inspecting Lean.

    A plan records obligations, not trusted declarations. Only successful exact
    candidate checks can extend ``bindings`` and ``targets`` later.
    """
    from . import autoformalize_state
    return _contract_core.prepare_source_contract(
        _hooks, autoformalize_state, paths, dag, state=state, environment=environment, main_sha=main_sha,
    )


def initialize_source_contract(paths, dag: dict) -> dict:
    """Publish a contract artifact, separate from read-only plan preparation."""
    return _contract_core.initialize_source_contract(_hooks, 'autoformalize', paths, dag)


def invalidate_bindings(contract: dict, task_ids: set[str]) -> tuple[dict, set[str]]:
    """Explicit revisions invalidate actual meaning dependencies, not just DAG hints.

    Return new current state; never edit historical contracts or candidates. A
    removed binding can only be adopted again by another checked candidate.
    """
    return _contract_core.source_invalidate_bindings(contract, task_ids)


def output_manifest_blockers(contract: dict, *, task_ids: set[str], task_id: str,
                             proposed_outputs: list[dict]) -> list[dict]:
    """Cheap declaration-binding checks, shared by submission and verification.

    This does not establish declaration existence, mathematical coverage or proof
    correctness. Changing adopted outputs always requires explicit refinement.
    """
    return _contract_core.output_manifest_blockers(
        _hooks, contract, task_ids=task_ids, task_id=task_id, proposed_outputs=proposed_outputs,
    )


def _check_incremental_contract(root: Path, contract: dict, tasks: list[dict], *, completed: set[str],
                                proposed_outputs: list[dict] | None, task_id: str | None,
                                stage: str, final: bool, layout: dict | None,
                                environment: dict | None, timings: dict | None) -> dict:
    return _contract_core._source_check_incremental_contract(
        _hooks, autoformalize_jobs, root, contract, tasks, completed=completed,
        proposed_outputs=proposed_outputs, task_id=task_id, stage=stage, final=final, layout=layout,
        environment=environment, timings=timings,
    )


def check_formal_contract(root: Path, contract: dict, tasks: list[dict],
                          *, completed: set[str], layout: dict | None = None,
                          environment: dict | None = None, timings: dict | None = None,
                          proposed_outputs: list[dict] | None = None, task_id: str | None = None,
                          stage: str = "complete", final: bool = False) -> dict:
    """Check exact adopted meaning; new representations extend it only on success."""
    return _contract_core.source_check_formal_contract(
        _hooks, autoformalize_jobs, root, contract, tasks, completed=completed, layout=layout,
        environment=environment, timings=timings, proposed_outputs=proposed_outputs, task_id=task_id,
        stage=stage, final=final,
    )


def _problem_matches(paths, state: dict) -> bool:
    try:
        return hashlib.sha256(paths.unity_md.read_bytes()).hexdigest() == state["problem_sha256"]
    except OSError:
        return False


def carry_forward_revalidation(paths, new_contract: dict, old_state: dict,
                               new_chunks: list[dict], new_requirements: list[dict]) -> dict:
    """Fresh kernel evidence for unchanged completed tasks in a replanned contract.

    A failed check preserves nothing; it does not prevent a valid new plan from
    proceeding. Historical candidates and their old verification are never edited.
    """
    return _contract_core.carry_forward_revalidation(
        _hooks, autoformalize_jobs, paths, new_contract, old_state, new_chunks, new_requirements,
    )


def snapshot_is_current(paths, state: dict, snapshot: dict, *, require_complete: bool = True) -> bool:
    from .autoformalize_input import source_matches
    from .autoformalize_representation import snapshot as representation_snapshot
    from .autoformalize_state import repair_digest

    if not snapshot:
        return False
    current = source_identity(paths.project_root)
    formal = state["formalization"]
    contract = formal.get("contract") or {}
    source = state.get("input_source") or {}
    return (
        snapshot.get("policy_sha256") == policy_hash()
        and (snapshot.get("passed") is not True
             or autoformalize_cache.compiled_receipt_current(paths.project_root, snapshot.get("compiled_receipt")))
        and current["main_sha"] == snapshot.get("main_sha") == formal.get("main_sha")
        and current["source_sha256"] == snapshot.get("source_sha256")
        and current["environment"] == snapshot.get("environment")
        and contract.get("sha256") == snapshot.get("contract_sha256")
        and contract.get("version") in {2, 3}
        and (not require_complete or (bool(state["formal_tasks"])
             and all(task.get("status") == "complete" for task in state["formal_tasks"].values())))
        and snapshot.get("task_statuses") == {
            key: task.get("status") for key, task in state["formal_tasks"].items()}
        and (contract.get("version") != 3
             or (contract.get("sha256") == _seal_contract(contract)["sha256"]
                 and {row["lean_decl"]: row["task_id"] for row in _binding_tasks(contract)}
                 == snapshot.get("declarations")))
        and contract.get("spec_sha256") == snapshot.get("spec_sha256")
        == digest(formal.get("spec")) == digest(contract.get("spec"))
        and snapshot.get("repairs_sha256") == repair_digest(state)
        and snapshot.get("external_declarations") == _external_evidence(contract)
        and snapshot.get("prerequisite_declarations", {}) == _prerequisite_evidence(contract)
        and snapshot.get("representation_reviews", {}) == representation_snapshot(state)
        and formal.get("revision") == snapshot.get("formalization_revision")
        and formal.get("solution_candidate") == snapshot.get("solution_candidate")
        == contract.get("solution_candidate") == source.get("candidate_id")
        and formal.get("solution_sha256") == snapshot.get("solution_sha256")
        == contract.get("solution_sha256") == source.get("sha256")
        and {key: task.get("accepted_candidate") for key, task in state["formal_tasks"].items()}
        == snapshot.get("accepted_candidates")
        and _problem_matches(paths, state)
        and source_matches(paths, state)
    )


def verify_final_project(paths, state: dict) -> dict:
    from .autoformalize_input import source_matches
    from .autoformalize_representation import snapshot as representation_snapshot
    from .autoformalize_state import interface_available, repair_digest
    return _contract_core.verify_final_project(
        _hooks, source_matches, representation_snapshot, interface_available, repair_digest,
        autoformalize_cache, 'autoformalize', paths, state,
    )
