"""Check the Bump declarations against the formal specification. The critic must check that the
specification has the intended meaning. Use a trusted Lean installation and trusted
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
from types import MethodType as _MethodType

from . import (
    artifacts, bump_workspace as bump_cache, bump_workspace as bump_jobs, bump_workspace as bump_native,
    bump_workspace,
)
from .bump_spec import library_declarations, normalize_outputs, normalize_requirements, normalize_spec, task_spec_hash
from .core import contract as _contract_core
from .core.contract import (
    _alpha_binders, _binding_tasks, _editable_modules, _external_evidence, _git, _native_axioms,
    _prerequisite_blocker, _prerequisite_evidence, _seal_contract, _semantic_record, _verification_modules,
    digest, measure, prerequisite_blockers,
)


def _load_pipeline_delta():
    """Load the module that checks changes to the original project."""
    from . import bump_delta
    return bump_delta


def _load_project_api():
    """Load the module that checks the original project."""
    from . import bump_project
    return bump_project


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
    """Bind reuse to the current bump checking implementation."""
    directory = Path(__file__).parent
    policy = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in (
        "bump_contract.py", "bump_contract.lean", "bump_spec.py", "bump_runtime.py", "bump_state.py",
        "bump_workspace.py", "bump_workspace.lean", "bump_project.py", "bump_delta.py",
        "bump_migration.py", "bump_inventory.py", "bump_inventory.lean", "bump_planner.py",
        "bump_preparation.py", "bump_bootstrap.py", "core/contract.py", "core/spec.py",
        "core/runtime.py", "core/workers.py", "core/state.py", "core/workspace.py", "core/project.py",
        "core/delta.py",
    )}
    return digest(policy)


observe_failure_inputs = _MethodType(_contract_core.observe_failure_inputs, _hooks)
source_files = _MethodType(_contract_core.source_files, _hooks)


_file_hashes = _MethodType(_contract_core._file_hashes, _hooks)


_dependency_file_hashes = _MethodType(_contract_core._dependency_file_hashes, _hooks)


def _dependency_directory_name(serialized: str) -> str:
    """Decode Lake's JSON Name into its materialized directory name, without Lake.

    Lake's PackageEntry.fromJson? uses Lean's String.toName; dirName then uses
    Name.toString (escape := false). In particular, quoted dots are literal
    dots, not directory separators. Keep this pure: pinned-input checks run
    before it is safe to execute a project's Lake configuration.
    """
    return _contract_core._dependency_directory_name(_hooks, serialized)


def _dependencies(root: Path) -> dict:
    """Pin actual dependency source bytes, including local/path dependencies.

    Build output is excluded. Do not trust the manifest revision alone when a
    shared package checkout can have local edits.
    """
    return _contract_core._project_dependencies(_hooks, root)


def environment_identity(root: Path) -> dict:
    return _contract_core.environment_identity(_hooks, bump_jobs, root)


def source_identity(root: Path, *, layout: dict | None = None) -> dict:
    """Return the commit, source digest and environment for the current project."""
    return _contract_core.source_identity(_hooks, root, layout, project=True)


def workspace_layout(root: Path) -> dict:
    migration_path = root / ".unity" / "bump" / "migration.json"
    if migration_path.is_file():
        from .bump_migration import workspace_layout as migration_layout
        return migration_layout(root, json.loads(migration_path.read_text()))
    executable = bump_workspace._executable(root)
    layout = bump_workspace.discover(root, ["--layout-only"], executable=executable)
    files = [str(path.relative_to(root))
             for path in source_files(root, build_dir=layout["build_dir"])
             if path.suffix == ".lean" and path.name != "lakefile.lean"]
    data = bump_workspace.discover(root, files, executable=executable)
    if data.get("issues") or not isinstance(data.get("modules"), dict):
        raise ValueError("Lake module inspection returned errors")
    return data


def workspace_modules(root: Path) -> dict[str, str]:
    return workspace_layout(root)["modules"]


def scoped_layout(root: Path, layout: dict, baseline: dict | None) -> dict:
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
        from . import bump_delta
        return bump_delta.apply(root, layout, baseline)
    if not baseline or "verification_scope" not in baseline:
        return layout
    from . import bump_project as bump_scope
    return bump_scope.apply(root, layout, baseline["verification_scope"])


def project_verification(root: Path, baseline: dict, *, tasks: list[dict] | None = None) -> dict | None:
    """Current controller-derived coverage, never an agent's coverage claim."""
    if baseline.get("policy") == "migration-v1":
        from .bump_migration import coverage
        return coverage(baseline)
    if baseline.get("project_scope") == "changes":
        layout = workspace_layout(root)
        if tasks:
            from . import bump_delta
            layout = bump_delta.apply(root, layout, baseline, tasks=tasks)
        else:
            layout = scoped_layout(root, layout, baseline)
        verified = _verification_modules(layout)
        return {"mode": "changes", "policy": "changes-v1", "inspection_policy": 2,
                "baseline_sha256": baseline["sha256"],
                "verification_modules": dict(verified),
                "byte_only_modules": {path: module for path, module in layout["modules"].items()
                                      if path not in verified},
                "contexts": sorted(set(verified.values())), "normal_default_build": True}
    return _contract_core.project_coverage(_hooks, root, baseline)


module_for_file = _MethodType(_contract_core.module_for_file, _hooks)


def inspect_module_context(root: Path, module: str, *, layout: dict,
                           tasks: list[dict] | None = None, inventory_only: bool = True) -> dict:
    """Inspect one real import environment, never unrelated sibling modules."""
    return inspect_environment(root, tasks or [], layout=layout, module_context=[module],
                               _inventory_only=inventory_only)


def _inspect_contexts(root: Path, tasks: list[dict], *, layout: dict, timings: dict | None,
                      external_declarations: list[str] | None,
                      prerequisite_declarations: list[str] | None, inventory_only: bool) -> dict:
    return _contract_core._inspect_contexts(
        _hooks, bump_cache, root, tasks, layout=layout, timings=timings,
        external_declarations=external_declarations, prerequisite_declarations=prerequisite_declarations,
        inventory_only=inventory_only,
    )


def inspect_environment(root: Path, tasks: list[dict], *, layout: dict | None = None,
                        timings: dict | None = None,
                        external_declarations: list[str] | None = None,
                        prerequisite_declarations: list[str] | None = None,
                        _compiled_before: dict | None = None,
                        _inventory_only: bool = False,
                        module_context: list[str] | None = None,
                        _optional_evidence: bool = False) -> dict:
    # New change-focused baselines inspect actual contexts independently;
    # explicit legacy all/library scopes retain their saved import semantics.
    return _contract_core.project_inspect_environment(
        _hooks, bump_cache, bump_jobs, bump_native, 'bump', root, tasks, layout=layout, timings=timings,
        external_declarations=external_declarations, prerequisite_declarations=prerequisite_declarations,
        _compiled_before=_compiled_before, _inventory_only=_inventory_only, module_context=module_context,
        _optional_evidence=_optional_evidence,
    )


def inspect_declarations(root: Path, tasks: list[dict]) -> dict:
    return inspect_environment(root, tasks)["targets"]


_external_records = _MethodType(_contract_core._external_records, _hooks)


def build_sources(root: Path, *, full: bool = False, layout: dict | None = None,
                  task_id: str = "contract", timings: dict | None = None,
                  baseline: dict | None = None, tasks: list[dict] | None = None) -> dict:
    return _contract_core.project_build_sources(
        _hooks, bump_jobs, 'bump', root, full=full, layout=layout, task_id=task_id, timings=timings,
        baseline=baseline, tasks=tasks,
    )


def freeze_formal_contract(paths, dag: dict) -> dict:
    """The legacy scaffold freezer must not replace an existing project."""
    raise ValueError("bump requires a version-3 source plan and existing-project baseline; "
                     "scaffold creation/checkpointing is not supported")


def _baseline_matches(state: dict, contract: dict) -> bool:
    """Bind the accepted contract to the originally captured project context.

    Scope binding may add a one-time selected-target interpretation to the
    baseline, but may never silently capture a new original project.
    """
    from . import bump_project

    original = state.get("project_baseline") or {}
    bound = contract.get("project_baseline") or {}
    if original.get("policy") == "migration-v1" or bound.get("policy") == "migration-v1":
        return (original == bound and bump_project.baseline_is_valid(original)
                and contract.get("migration_policy") == 1)
    if original.get("version") == 2 or bound.get("version") == 2:
        from . import bump_delta
        return (bump_project.baseline_is_valid(original)
                and bump_project.baseline_is_valid(bound)
                and bound.get("scope", {}).get("bound") is True
                and contract.get("inspection_policy") == 2
                and bump_delta.baseline_matches(original, bound))
    return _contract_core.baseline_matches(bump_project, original, bound)


def _project_context_issues(root: Path, contract: dict, actual_tasks: list[dict], *,
                            completed: set[str], final: bool) -> list[str]:
    """Preserve unrelated existing code while allowing scoped proof progress."""
    from . import bump_project
    return _contract_core._project_context_issues(
        _hooks, bump_project, root, contract, actual_tasks, completed=completed, final=final,
    )


def prepare_source_contract(paths, dag: dict, *, state: dict | None = None,
                            environment: dict | None = None, main_sha: str | None = None) -> dict:
    """Pin an informal plan without generating, building, or inspecting Lean.

    A plan records obligations, not trusted declarations. Only successful exact
    candidate checks can extend ``bindings`` and ``targets`` later.
    """
    from . import bump_project, bump_state

    state = bump_state.load_state(paths.forum) if state is None else state
    source = bump_state.formal_source(state)
    if (not source or dag.get("solution_candidate") != source["candidate_id"]
            or dag.get("solution_sha256") != source["sha256"]):
        raise ValueError("informal plan must target the current supplied-source snapshot")
    chunks = dag["chunks"]
    requirements = normalize_requirements(dag["requirements"], chunks,
                                         {row["ref_id"] for row in source["source_refs"]})
    spec = normalize_spec(dag.get("spec"), source=source, requirements=requirements,
                          tasks=chunks, allow_unresolved=True)
    previous_contract = state.get("formalization", {}).get("contract") or {}
    baseline = state.get("project_baseline") or {}
    if baseline.get("policy") == "migration-v1":
        from .bump_migration import prepare_contract
        return prepare_contract(paths, dag, state=state, environment=environment, main_sha=main_sha)
    return _contract_core.prepare_project_contract(
        _hooks, bump_project, "bump", paths, dag, state, source, chunks, requirements,
        spec, previous_contract, baseline, environment, main_sha,
    )


def initialize_source_contract(paths, dag: dict) -> dict:
    """Publish a contract artifact, separate from read-only plan preparation."""
    return _contract_core.initialize_source_contract(_hooks, 'bump', paths, dag)


def invalidate_bindings(contract: dict, task_ids: set[str]) -> tuple[dict, set[str]]:
    """Explicit revisions invalidate actual meaning dependencies, not just DAG hints.

    Return new current state; never edit historical contracts or candidates. A
    removed binding can only be adopted again by another checked candidate.
    """
    return _contract_core.project_invalidate_bindings(_hooks, contract, task_ids)


def adopted_output_records(contract: dict, *, task_id: str | None = None,
                           outputs: list[dict] | None = None) -> list[dict]:
    """Exact controller-adopted provenance; not current meaning or completion.

    Legacy contracts can establish provenance only from their current sealed
    bindings. A present ledger must be canonical and contain every live binding.
    The optional extension is used only by checked candidate publication.
    """
    return _contract_core.adopted_output_records(_hooks, contract, task_id=task_id, outputs=outputs)


def adopted_output_paths(contract: dict) -> set[str]:
    return {row["file"] for row in adopted_output_records(contract)}


def adopted_output_tasks(contract: dict, *, root: Path | None = None) -> list[dict]:
    """Coverage includes retained files, without requiring removed scaffolds.

    Missing retained files can result from separately checked explicit cleanup;
    current bindings still undergo their ordinary declaration/existence checks.
    """
    return [{"task_id": row["task_id"], "lean_decl": row["declaration"], "lean_file": row["file"]}
            for row in adopted_output_records(contract)
            if root is None or (root / row["file"]).exists()]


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
    return _contract_core._project_check_incremental_contract(
        _hooks, bump_jobs, root, contract, tasks, completed=completed, proposed_outputs=proposed_outputs,
        task_id=task_id, stage=stage, final=final, layout=layout, environment=environment, timings=timings,
    )


def check_formal_contract(root: Path, contract: dict, tasks: list[dict],
                          *, completed: set[str], layout: dict | None = None,
                          environment: dict | None = None, timings: dict | None = None,
                          proposed_outputs: list[dict] | None = None, task_id: str | None = None,
                          stage: str = "complete", final: bool = False) -> dict:
    """Check exact adopted meaning; new representations extend it only on success."""
    return _contract_core.project_check_formal_contract(
        _hooks, bump_jobs, root, contract, tasks, completed=completed, layout=layout,
        environment=environment, timings=timings, proposed_outputs=proposed_outputs, task_id=task_id,
        stage=stage, final=final,
    )


def _problem_matches(paths, state: dict) -> bool:
    from .bump_spec import scope_bytes
    try:
        return hashlib.sha256(scope_bytes(paths)).hexdigest() == state["problem_sha256"]
    except (OSError, ValueError, KeyError):
        return False


def carry_forward_revalidation(paths, new_contract: dict, old_state: dict,
                               new_chunks: list[dict], new_requirements: list[dict]) -> dict:
    """Fresh kernel evidence for unchanged completed tasks in a replanned contract.

    A failed check preserves nothing; it does not prevent a valid new plan from
    proceeding. Historical candidates and their old verification are never edited.
    """
    return _contract_core.carry_forward_revalidation(
        _hooks, bump_jobs, paths, new_contract, old_state, new_chunks, new_requirements,
    )


def snapshot_is_current(paths, state: dict, snapshot: dict, *, require_complete: bool = True) -> bool:
    """Check the review snapshot against the current project."""
    if (state.get("formalization", {}).get("contract") or {}).get("migration_policy") == 1:
        from .bump_migration import snapshot_is_current as migration_current
        return migration_current(paths, state, snapshot, require_complete=require_complete)
    from . import bump_project
    from .bump_spec import source_matches
    from .bump_representation import snapshot as representation_snapshot
    from .bump_state import repair_digest
    return _contract_core.snapshot_is_current(
        _hooks, bump_cache, source_matches, representation_snapshot, repair_digest,
        paths, state, snapshot, require_complete=require_complete, project_api=bump_project,
    )


def _candidate_build_reusable(root: Path, contract: dict, candidate: dict, current: dict) -> bool:
    """A changes-mode build receipt includes every actual compiled context."""
    return _contract_core.candidate_build_reusable(_hooks, bump_cache, root, contract, candidate, current)


def verify_final_project(paths, state: dict) -> dict:
    """Verify the final project and save the evidence for review."""
    if (state.get("formalization", {}).get("contract") or {}).get("migration_policy") == 1:
        from .bump_migration import verify_final
        return verify_final(paths, state)
    from . import bump_project
    from .bump_spec import source_matches
    from .bump_representation import snapshot as representation_snapshot
    from .bump_state import interface_available, repair_digest
    return _contract_core._verify_final_project(
        _hooks, _hooks, bump_cache, source_matches, representation_snapshot,
        interface_available, repair_digest, "bump", paths, state, project_api=bump_project,
    )
