"""Compare changes with the original Git revision for Formalize. Check each module in its own
import environment.
"""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import tarfile
import tempfile
from pathlib import Path

from .core import delta as _core

POLICY = "changes-v1"


def is_changes(baseline: dict | None) -> bool:
    """Tell if the baseline uses the change-focused policy (version 2)."""
    return isinstance(baseline, dict) and baseline.get("version") == 2 and baseline.get("policy") == POLICY


def _original_bytes(root: Path, baseline: dict, name: str) -> bytes:
    """Read one original input from the baseline Git commit and make sure that its hash is correct."""
    from . import formalize_delta as delta, formalize_project as project
    return _core.original_bytes(delta, root, baseline, name, project=project)


def errors(baseline: dict) -> list[str]:
    """Give the list of problems in a change-focused baseline. An empty list means no problem."""
    from . import formalize_delta as delta, formalize_project as project
    return _core.errors(delta, baseline, project=project)


def baseline_origin_matches(original: dict, bound: dict) -> bool:
    """Tell if a bound baseline comes from the original baseline without other changes."""
    from . import formalize_delta as delta
    return _core.baseline_origin_matches(delta, original, bound)


baseline_matches = baseline_origin_matches
baseline_errors = errors


def capture(root: Path, target_scope: str) -> dict:
    """Build and seal a change-focused baseline of a clean project."""
    from . import formalize_contract as contract, formalize_delta as delta, formalize_project as project, formalize_scope
    return _core.capture(delta, root, target_scope, contract=contract, project=project, scope_module=formalize_scope)


def verification_modules(root: Path, baseline: dict, layout: dict, tasks=None) -> dict:
    """Give the exact changed and new modules and the modules that import them.

    The result does not include sibling modules.
    """
    from . import formalize_contract as contract, formalize_scope
    return _core.verification_modules(root, baseline, layout, tasks, contract=contract, scope_module=formalize_scope)


def apply(root: Path, layout: dict, baseline: dict, tasks=None) -> dict:
    """Give a copy of the layout with the change-focused verification modules."""
    return {**copy.deepcopy(layout), "project_scope": "changes",
            "verification_modules": verification_modules(root, baseline, layout, tasks),
            "editable_modules": copy.deepcopy(layout["modules"]),
            "scope_sha256": baseline["sha256"]}


def _receipt_identity(baseline: dict, module: str) -> dict:
    """Give the identity fields that an original-context receipt must contain."""
    from . import formalize_project as project, formalize_contract as contract
    return {"version": 1, "policy": POLICY, "head": baseline["head"], "module": module,
            "files_sha256": project._digest(baseline["files"]), "environment": baseline["environment"],
            "inspector_policy_sha256": contract.policy_hash()}


def _receipt_valid(receipt: dict, baseline: dict, module: str) -> bool:
    """Tell if a sealed original-context receipt agrees with the baseline and the module."""
    from . import formalize_delta as delta, formalize_project as project
    return _core.receipt_valid(delta, receipt, baseline, module, project=project)


def original_context(root: Path, baseline: dict, module: str) -> dict:
    """Inspect only the immutable Git sources. Use separate root build artifacts."""
    from . import formalize_contract as contract, formalize_delta as delta, formalize_project as project
    return _core.original_context(delta, root, baseline, module, contract=contract, project=project,
                                  cache_name="formalize-original-contexts")


def bind_scope(root: Path | None, baseline: dict, dag: dict) -> dict:
    """Bind the baseline scope to the exact existing targets of a plan."""
    from . import formalize_delta as delta, formalize_project as project
    return _core.bind_scope(delta, root, baseline, dag, project=project)


def _masked(text: str) -> str:
    """Replace comments and strings with spaces. Keep the offsets. Reject syntax that has no end."""
    return _core.masked(text)


_DECL = _core.DECL
_COMMAND = _core.COMMAND
_ENV_MUTATION = _core.ENV_MUTATION


def _import_insertion(original: str, offset: int, addition: str) -> bool:
    """Tell if new header imports come before the old commands. Native contexts examine them again."""
    from . import formalize_delta as delta
    return _core.import_insertion(delta, original, offset, addition)


def require_source_edits(root: Path, baseline: dict, *, allowed_new_paths=()) -> None:
    """Protect each old command. Permit new declarations at the end, or new bodies for selected targets.

    Unsupported source syntax causes a failure. It does not give rights to edit the full file.
    The native comparison of signatures and bodies stays the authority after this check.
    """
    # The original function imports formalize_project but does not use it. Keep this import.
    from . import formalize_delta as delta, formalize_project as project
    return _core.require_source_edits(delta, root, baseline, allowed_new_paths=allowed_new_paths)


def validate(root: Path, baseline: dict, inspection: dict | None = None, *, final=False,
             allowed_new_paths=(), allowed_incomplete_declarations=(), claimed_declarations=None,
             allowed_incomplete_files=None) -> list[str]:
    """Give the list of preservation problems for the current change-focused project."""
    from . import formalize_contract as contract, formalize_delta as delta, formalize_project as project
    return _core.validate(delta, root, baseline, inspection, final=final,
                          allowed_new_paths=allowed_new_paths,
                          allowed_incomplete_declarations=allowed_incomplete_declarations,
                          claimed_declarations=claimed_declarations,
                          allowed_incomplete_files=allowed_incomplete_files,
                          contract=contract, project=project)
