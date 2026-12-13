"""Record the original declarations and environment for Bump. Reject changes outside the permitted
scope.
"""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path

from .core import project as _core

_RUNTIME = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
_KINDS = {"theorem", "def", "opaque", "inductive", "constructor", "recursor", "quot", "axiom"}


def _digest(value: object) -> str:
    """Give the SHA-256 hash of the canonical JSON text of the value."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def _seal(value: dict) -> dict:
    """Give a deep copy of the value with a new "sha256" field."""
    from . import bump_project as project
    return _core.seal(project, value)


def _git(root: Path, *args: str) -> str:
    """Run one Git command in the root directory. Give its stripped output. If it fails, raise ValueError."""
    from . import bump_project as project
    return _core.git(project, root, *args)


def _safe_path(value: str) -> bool:
    """Tell if the value is a relative project path outside the runtime directories."""
    path = Path(value)
    return bool(value) and not path.is_absolute() and ".." not in path.parts and not any(
        part in _RUNTIME for part in path.parts)


def _tracked(root: Path) -> list[str]:
    """Give the sorted safe paths that Git tracks."""
    return sorted(name for name in _git(root, "ls-files", "-z").split("\0")
                  if name and _safe_path(name))


def _require_clean(root: Path) -> None:
    """Make sure that all user work is unchanged. The runtime directories can change."""
    from . import bump_project as project
    return _core.require_clean(project, root)


def _records(inspection: dict) -> dict:
    """Make sure that the native inspection has complete declaration evidence. Give a copy of the records."""
    from . import bump_project as project
    return _core.records(project, inspection)


def _require_editable_targets(selected, records: dict, holes: set[str]) -> None:
    """Reject a scope with generated proof holes until native source ownership is available.

    Lean can move a structure-field sorry into `definition._proof_1`. A name
    prefix is not reliable evidence that a change to that auxiliary keeps the
    other fields of the original definition. Do not make such ownership rights.
    Unrelated generated declarations stay protected and can stay out of scope.
    """
    return _core.require_editable_targets(selected, records, holes)


def _initial_scope(target_scope: str, records: dict, holes: set[str], *, eligible: set[str] | None = None) -> dict:
    """Give the first scope ("all", "explicit" or "natural") for the target text."""
    from . import bump_project as project
    return _core.initial_scope(project, target_scope, records, holes, eligible=eligible)


def capture_baseline(root: Path, target_scope: str = "All", inspection: dict | None = None,
                     *, project_scope: str = "all") -> dict:
    """Build and freeze a clean, existing project before the dispatch of an agent.

    The optional native receipt is an internal hook for tests and reuse. It is
    never a tool argument from an agent. The native build and environment checks still run.
    """
    from . import bump_contract as contract, bump_project as project, bump_scope
    if project_scope == "changes":
        from . import bump_delta
        if inspection is not None:
            raise ValueError("change-focused baselines do not accept a whole-project inventory")
        return bump_delta.capture(root, target_scope)
    return _core.capture_baseline(project, root, target_scope, inspection, project_scope=project_scope,
                                  contract=contract, scope_module=bump_scope)


def baseline_errors(baseline: dict) -> list[str]:
    """Give the list of problems in a baseline. An empty list means no problem."""
    from . import bump_project as project, bump_scope
    if isinstance(baseline, dict) and baseline.get("policy") == "migration-v1":
        from .bump_migration import baseline_errors as migration_errors
        return migration_errors(baseline)
    if isinstance(baseline, dict) and baseline.get("version") == 2:
        from . import bump_delta
        return bump_delta.errors(baseline)
    return _core.baseline_errors(project, baseline, scope_module=bump_scope)


def baseline_is_valid(baseline: dict) -> bool:
    """Do a fast checksum and schema check. This check does not replace the native verification."""
    return not baseline_errors(baseline)


def capture_migration_baseline(root: Path, *, migration: dict, original_index: dict) -> dict:
    """Bind the original universe and the target environment that was prepared separately."""
    from .bump_migration import capture_baseline
    return capture_baseline(root, migration=migration, original_index=original_index)


def require_original_branch(root: Path, baseline: dict) -> None:
    """Make sure that the branch did not change. Use this guard on the original project checkout."""
    branch = _git(Path(root).resolve(), "branch", "--show-current")
    if branch != baseline.get("branch"):
        raise ValueError("existing project branch changed from the preserved baseline")


def require_pinned_inputs(root: Path, baseline: dict, *, allowed_new_paths=()) -> None:
    """Do a read-only check of a trusted project snapshot before Lake runs.

    Examine the configuration bytes before the dependency manifest is read.
    Examine the dependency sources before Lake configuration or elaboration runs.
    This is a preservation check. It is not a sandbox for hostile Lean code.
    """
    from . import bump_contract as contract, bump_project as project, bump_scope
    if baseline.get("policy") == "migration-v1":
        from .bump_migration import require_inputs
        require_inputs(root, baseline, allowed_new_paths=allowed_new_paths)
        return
    root, allowed, writable = _core.require_pinned_inputs(project, root, baseline,
                                                          allowed_new_paths=allowed_new_paths,
                                                          contract=contract, scope_module=bump_scope)
    if baseline.get("version") == 2:
        from . import bump_delta
        _core.require_no_new_inputs(contract, root, baseline, allowed)
        bump_delta.require_source_edits(root, baseline, allowed_new_paths=writable)


def _output_names(dag: dict) -> set[str]:
    """Give the declaration names that the chunks of a plan produce."""
    return _core.output_names(dag)


def bind_scope(baseline: dict, dag: dict, *, root: Path | None = None) -> dict:
    """Bind a natural-language scope to the exact existing names in the plan. Do this one time.

    The binding gives completion rights only to holes that existed before.
    The independent critic still decides if those names agree with the words of the user.
    """
    from . import bump_project as project
    if baseline.get("policy") == "migration-v1":
        if baseline_errors(baseline):
            raise ValueError("invalid original migration baseline")
        return copy.deepcopy(baseline)
    errors = baseline_errors(baseline)
    if errors:
        raise ValueError("; ".join(errors))
    if baseline.get("version") == 2:
        from . import bump_delta
        return bump_delta.bind_scope(root, baseline, dag)
    return _core.bind_scope(project, baseline, dag)


def _signature(row: dict) -> dict:
    """Give the identity fields of a declaration. The type AST is the authority, not the printed text."""
    # Type ASTs are authoritative. Pretty-printed signatures are never identity.
    return {key: row.get(key) for key in ("name", "module", "level_params", "type")}


def _preserved_meaning(row: dict) -> dict:
    """Give the fields of a declaration that must not change."""
    return {key: row.get(key) for key in
            ("name", "module", "target_kind", "level_params", "type", "declaration_meaning", "proof_body")}


def validate_baseline(root: Path, baseline: dict, inspection: dict | None = None, *,
                      final: bool = False, allowed_new_paths=(), allowed_incomplete_declarations=(),
                      claimed_declarations=None, allowed_incomplete_files=None) -> list[str]:
    """Examine the preservation of the original project. Do not change the sources or the Git state.

    The caller builds fresh inputs before the inspection. The approved new paths
    and placeholder names must come from manifests that the controller validated.
    They must not come from unchecked text.
    """
    from . import bump_contract as contract, bump_project as project, bump_scope
    errors = baseline_errors(baseline)
    if errors:
        return errors
    root = Path(root).resolve()
    if baseline.get("policy") == "migration-v1":
        from . import bump_migration
        try:
            bump_migration.require_inputs(root, baseline, allowed_new_paths=allowed_new_paths)
            return []
        except ValueError as exc:
            return [str(exc)]
    if baseline.get("version") == 2:
        from . import bump_delta
        return bump_delta.validate(root, baseline, inspection, final=final,
            allowed_new_paths=allowed_new_paths,
            allowed_incomplete_declarations=allowed_incomplete_declarations,
            claimed_declarations=claimed_declarations, allowed_incomplete_files=allowed_incomplete_files)
    return _core.validate_baseline(project, root, baseline, inspection, errors, final=final,
                                   allowed_new_paths=allowed_new_paths,
                                   allowed_incomplete_declarations=allowed_incomplete_declarations,
                                   allowed_incomplete_files=allowed_incomplete_files,
                                   contract=contract, scope_module=bump_scope)
