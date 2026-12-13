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

from . import artifacts, bump_cache, bump_jobs, bump_native, bump_workspace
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
        "bump_contract.py", "bump_contract.lean",
        "bump_spec.py", "bump_runtime.py", "bump_state.py",
        "bump_workspace.py", "bump_workspace.lean",
        "bump_native.py", "bump_jobs.py", "bump_cache.py",
        "bump_project.py", "bump_delta.py", "bump_scope.py", "bump_files.py", "bump_input.py",
        "bump_migration.py", "bump_inventory.py", "bump_inventory.lean", "bump_planner.py", "bump_diagnostics.py",
        "bump_preparation.py", "bump_bootstrap.py",
        "core/contract.py", "core/spec.py", "core/runtime.py", "core/workers.py", "core/state.py",
        "core/workspace.py", "core/native.py", "core/jobs.py", "core/cache.py",
        "core/project.py", "core/scope.py", "core/delta.py", "core/files.py", "core/input.py",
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
    """Bind source bytes AND Lake ownership; only reuse layout within a candidate.

    Fresh boundary calls rediscover the layout and fingerprint dependencies. The
    versioned hash also invalidates pre-layout-bound verification receipts.
    """
    layout = workspace_layout(root) if layout is None else layout
    # This identity always covers the WHOLE owned workspace and all input
    # bytes. Scope is independently sealed into the baseline/contract and the
    # build/inspection receipts, not inferred from a caller's layout hint.
    ownership = {key: value for key, value in layout.items() if key not in {
        "verification_modules", "editable_modules", "project_scope", "scope_sha256"}}
    return {"main_sha": _git(root, "rev-parse", "HEAD"),
            "source_sha256": digest({"version": 2, "workspace": ownership,
                                     "files": _file_hashes(root, build_dir=layout["build_dir"])}),
            "environment": environment_identity(root)}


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
    from . import bump_scope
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
    if "verification_scope" not in baseline:
        return None
    layout = scoped_layout(root, workspace_layout(root), baseline)
    verified, editable = _verification_modules(layout), _editable_modules(layout)
    return {
        "mode": "libraries", "scope_sha256": baseline["verification_scope"]["sha256"],
        "selected_libraries": list(baseline["verification_scope"]["selected_libraries"]),
        "verification_modules": dict(verified), "editable_modules": dict(editable),
        "readonly_imported_modules": {path: module for path, module in verified.items() if path not in editable},
        "byte_only_modules": {path: module for path, module in layout["modules"].items() if path not in verified},
    }


def module_for_file(root: Path, filename: str, modules: dict | None = None) -> str:
    return _contract_core.module_for_file(_hooks, root, filename, modules)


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


def _external_records(records: dict, *, fingerprint_version: int = 1) -> dict:
    """Freeze kernel identities; human-readable signatures are display evidence only."""
    return _contract_core._external_records(_hooks, records, fingerprint_version=fingerprint_version)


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
    if not (bump_project.baseline_is_valid(original)
            and bump_project.baseline_is_valid(bound)
            and bound.get("scope", {}).get("bound") is True
            and bound.get("origin_sha256", bound.get("sha256"))
            == original.get("origin_sha256", original.get("sha256"))):
        return False
    # An origin label is provenance, not authority: resealing a modified record
    # must not make changed original declarations/files into a new baseline.
    mutable = {"scope", "sha256", "origin_sha256"}
    if ({key: value for key, value in original.items() if key not in mutable}
            != {key: value for key, value in bound.items() if key not in mutable}):
        return False
    before, after = original["scope"], bound["scope"]
    if before.get("bound"):
        return before == after
    return (before.get("mode") == after.get("mode") == "natural"
            and set(after) == set(before)
            and set(after.get("existing_targets", []))
            <= set(original["project_axioms"]) | set(original["project_sorries"]))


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
    if not bump_project.baseline_is_valid(baseline):
        raise ValueError("bump requires a verified existing-project baseline before chunking")
    if previous_contract:
        if not _baseline_matches(state, previous_contract):
            raise ValueError("bump project preservation context changed during plan refinement")
        baseline = previous_contract["project_baseline"]
    bound_baseline = bump_project.bind_scope(baseline, dag,
        **({"root": paths.project_root} if baseline.get("version") == 2 else {}))
    if not bump_project.baseline_is_valid(bound_baseline):
        raise ValueError("bump could not bind the target scope to the project baseline")
    if environment is None:
        # Authoritative publication must reject changed Lake/config/dependency
        # inputs before invoking any introspection/build command. Draft checks
        # with an explicitly pinned environment remain read-only pure checks.
        bump_project.require_pinned_inputs(
            paths.project_root, bound_baseline,
            allowed_new_paths=adopted_output_paths(previous_contract)
            if previous_contract else set(),
        )
    contract = _seal_contract({
        "version": 3,
        **({"inspection_policy": 2} if bound_baseline.get("version") == 2 else {}),
        "fingerprint_version": previous_contract.get("fingerprint_version", 1) if previous_contract else 2,
        **({"representation_review_policy": previous_contract.get("representation_review_policy", 1)}
           if not previous_contract or "representation_review_policy" in previous_contract else {}),
        "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"],
        "requirements": requirements, "spec": spec, "spec_sha256": digest(spec),
        "project_baseline": bound_baseline,
        "environment": environment_identity(paths.project_root) if environment is None else environment,
        "source_main_sha": _git(paths.project_root, "rev-parse", "HEAD") if main_sha is None else main_sha,
        "obligation_ids": sorted(row.get("task_id", row.get("id")) for row in chunks),
        "bindings": {}, "targets": {}, "external_declarations": {}, "prerequisite_declarations": {},
        "adopted_outputs": adopted_output_records(previous_contract),
    })
    return contract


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
    from .bump_input import scope_bytes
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
    if (state.get("formalization", {}).get("contract") or {}).get("migration_policy") == 1:
        from .bump_migration import snapshot_is_current as migration_current
        return migration_current(paths, state, snapshot, require_complete=require_complete)
    from . import bump_project
    from .bump_input import source_matches
    from .bump_representation import snapshot as representation_snapshot
    from .bump_state import repair_digest

    if not snapshot:
        return False
    formal = state["formalization"]
    contract = formal.get("contract") or {}
    if not _baseline_matches(state, contract) or contract.get("version") != 3:
        return False
    try:
        bump_project.require_original_branch(paths.project_root, contract["project_baseline"])
        bump_project.require_pinned_inputs(
            paths.project_root, contract["project_baseline"],
            allowed_new_paths=adopted_output_paths(contract),
        )
        current = source_identity(paths.project_root)
        coverage = project_verification(paths.project_root, contract["project_baseline"],
            **({"tasks": adopted_output_tasks(contract, root=paths.project_root)} if contract["project_baseline"].get("version") == 2 else {}))
    except (OSError, ValueError, KeyError, TypeError):
        return False
    source = state.get("input_source") or {}
    return (
        _baseline_matches(state, contract)
        and contract.get("version") == 3
        and snapshot.get("project_baseline_sha256") == contract["project_baseline"]["sha256"]
        and snapshot.get("project_verification") == coverage
        and snapshot.get("policy_sha256") == policy_hash()
        and (snapshot.get("passed") is not True
             or bump_cache.compiled_receipt_current(paths.project_root, snapshot.get("compiled_receipt")))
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


def _candidate_build_reusable(root: Path, contract: dict, candidate: dict, current: dict) -> bool:
    """A changes-mode build receipt includes every actual compiled context."""
    verification = candidate.get("verification") or {}
    reusable = (verification.get("status") == "passed"
                and verification.get("policy_sha256") == policy_hash()
                and verification.get("source_identity") == current
                and candidate.get("build", {}).get("returncode") == 0)
    if reusable and contract.get("project_baseline", {}).get("project_scope") == "changes":
        reusable = bump_cache.compiled_receipt_current(root, verification.get("compiled_receipt"))
    return reusable


def verify_final_project(paths, state: dict) -> dict:
    if (state.get("formalization", {}).get("contract") or {}).get("migration_policy") == 1:
        from .bump_migration import verify_final
        return verify_final(paths, state)
    from . import bump_project
    from .bump_input import source_matches
    from .bump_representation import snapshot as representation_snapshot
    from .bump_state import interface_available, repair_digest

    root = paths.project_root
    formal = state["formalization"]
    contract = formal.get("contract") or {}
    baseline_current = _baseline_matches(state, contract)
    if not baseline_current or contract.get("version") != 3:
        raise ValueError("verified existing-project context is missing or changed; legacy scaffold contracts cannot be accepted")
    bump_project.require_original_branch(root, contract["project_baseline"])
    bump_project.require_pinned_inputs(
        root, contract["project_baseline"],
        allowed_new_paths=adopted_output_paths(contract),
    )
    before = source_identity(root)
    tasks = list(state["formal_tasks"].values())
    last = next((candidate for candidate in reversed(list(state["formal_candidates"].values()))
                 if candidate.get("status") == "merged" and candidate.get("main_sha") == before["main_sha"]), {})
    verification = last.get("verification") or {}
    complete_ids = set(state["formal_tasks"])
    build_reusable = _candidate_build_reusable(root, contract, last, before)
    reusable = (baseline_current and contract.get("version") == 3 and build_reusable
                and bump_cache.compiled_receipt_current(root, verification.get("compiled_receipt"))
                and verification.get("contract_sha256") == formal.get("contract", {}).get("sha256")
                and set(verification.get("verified_tasks", [])) == complete_ids)
    if contract.get("version") == 3:
        expected_targets = {name: row["fingerprint"] for name, row in contract.get("targets", {}).items()}
        reusable = (reusable and verification.get("final") is True
                    and verification.get("verified_targets") == expected_targets
                    and set(contract.get("bindings", {})) == complete_ids)
    if reusable:
        build = {"returncode": 0, "reused_candidate": last["candidate_id"]}
        check = {"passed": True, "issues": [], "targets": {},
                 "compiled_receipt": verification["compiled_receipt"],
                 "reused_verification": verification.get("artifact_id")}
    else:
        # Even if a plan's evidence metadata changed, exactly unchanged checked
        # source needs no second build. Its current source contract is inspected
        # afresh, including global holes and coverage, before semantic review.
        build = ({"returncode": 0, "reused_candidate": last["candidate_id"]}
                 if contract.get("version") == 3 and build_reusable else build_sources(root, full=True,
                     **({"baseline": contract["project_baseline"]}
                        if ("verification_scope" in contract.get("project_baseline", {})
                            or contract.get("project_baseline", {}).get("version") == 2) else {}),
                     **({"tasks": adopted_output_tasks(contract, root=root)}
                        if contract.get("project_baseline", {}).get("version") == 2 else {})))
        check = (check_formal_contract(root, formal.get("contract", {}), tasks,
                                       completed=complete_ids, final=True)
                 if not build["returncode"] else
                 {"passed": False, "issues": ["final project build failed"], "targets": {}})
    blockers = list(check.get("blockers", []))
    for blocker in prerequisite_blockers(contract, completed={task["task_id"] for task in tasks
                                                               if task.get("status") == "complete"}, final=True):
        if blocker not in blockers:
            blockers.append(blocker)
    issues = list(dict.fromkeys([*check["issues"], *(row["message"] for row in blockers)]))
    if (contract.get("version") not in {2, 3} or not isinstance(formal.get("spec"), dict)
            or digest(formal.get("spec")) != contract.get("spec_sha256")
            or digest(contract.get("spec")) != contract.get("spec_sha256")):
        issues.append("source-evidence spec is missing or inconsistent; re-chunk it")
    if any(task.get("status") != "complete" for task in tasks) or not tasks:
        issues.append("formal tasks are incomplete")
    if contract.get("representation_review_policy") == 1:
        unreviewed = sorted(task["task_id"] for task in tasks if not interface_available(state, task))
        if unreviewed:
            issues.append("representation review is not aligned for tasks: " + ", ".join(unreviewed))
    if contract.get("version") == 3:
        if contract.get("sha256") != _seal_contract(contract)["sha256"]:
            issues.append("source contract is corrupt")
        if (set(contract.get("obligation_ids", [])) != complete_ids
                or set(contract.get("bindings", {})) != complete_ids
                or any(not outputs for outputs in contract.get("bindings", {}).values())):
            issues.append("source obligations lack adopted Lean outputs")
    coverage = project_verification(root, contract["project_baseline"],
        **({"tasks": adopted_output_tasks(contract, root=root)} if contract["project_baseline"].get("version") == 2 else {}))
    if source_identity(root) != before:
        issues.append("source changed during final mechanical verification")
    if before["main_sha"] != formal.get("main_sha"):
        issues.append("main differs from the recorded accepted candidate revision")
    if not _problem_matches(paths, state):
        issues.append("original problem changed or is missing; start a fresh run")
    if not source_matches(paths, state):
        issues.append("supplied source bytes changed or are missing")
    # Resolution-only graph refinements do not change Lean statements/proofs.
    # The final fresh check can bind their new external evidence without making
    # a worker submit an artificial source diff. The state publisher must CAS
    # against this base digest and the exact source identity before adopting it.
    review_contract = check.get("proposed_contract", contract) if not issues else contract
    extension = ({"proposed_contract": review_contract, "base_contract_sha256": contract["sha256"]}
                 if not issues and review_contract.get("sha256") != contract.get("sha256") else {})
    report = {
        **before,
        "policy_sha256": policy_hash(),
        "project_baseline_sha256": (review_contract.get("project_baseline") or {}).get("sha256"),
        **({"project_verification": coverage} if coverage is not None else {}),
        "compiled_receipt": check.get("compiled_receipt"),
        "passed": not issues,
        "issues": issues,
        "blockers": blockers,
        "solution_candidate": formal["solution_candidate"],
        "solution_sha256": formal["solution_sha256"],
        "formalization_revision": formal["revision"],
        "contract_sha256": review_contract.get("sha256"),
        "spec_sha256": digest(formal.get("spec")),
        "repairs_sha256": repair_digest(state),
        "external_declarations": _external_evidence(review_contract),
        "prerequisite_declarations": _prerequisite_evidence(review_contract),
        "representation_reviews": representation_snapshot(state),
        "accepted_candidates": {task["task_id"]: task.get("accepted_candidate") for task in tasks},
        "task_statuses": {task["task_id"]: task.get("status") for task in tasks},
        "declarations": {task["lean_decl"]: task["task_id"] for task in
                         (_binding_tasks(contract) if contract.get("version") == 3 else tasks)},
        "build": build,
        "targets": check["targets"],
        **extension,
    }
    report["snapshot_id"] = "review-" + uuid.uuid4().hex
    artifact = artifacts.store_text(paths.artifacts, json.dumps(report, sort_keys=True) + "\n",
                                    kind="bump_machine_review", producer="Unity")
    # Keep telemetry out of shared prompt memory. Detail remains in the artifact.
    return {key: value for key, value in report.items() if key not in {"build", "targets"}} | {
        "artifact_id": artifact["artifact_id"],
    }
