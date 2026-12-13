"""Identify the modules that Bump must check. Verification does not give a worker permission to
edit a file.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath

from .core import scope as _core


def _seal(value: dict) -> dict:
    """Give a deep copy of the value with a new "sha256" field."""
    return _core.seal(value)


def _strings(value) -> bool:
    """Tell if the value is a sorted list of unique nonempty strings."""
    return (isinstance(value, list) and all(isinstance(item, str) and item for item in value)
            and value == sorted(set(value)))


def _path(value) -> bool:
    """Tell if the value is a normal relative POSIX path to a ".lean" file outside the runtime directories."""
    return (isinstance(value, str) and bool(value) and "\\" not in value and "\0" not in value
            and not PurePosixPath(value).is_absolute() and ".." not in PurePosixPath(value).parts
            and str(PurePosixPath(value)) == value and value.endswith(".lean")
            and not set(PurePosixPath(value).parts) & {
                ".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"})


def _modules(value) -> bool:
    """Tell if the value maps safe Lean paths to unique nonempty module names."""
    return (isinstance(value, dict) and all(_path(path) and isinstance(name, str) and name
                                          for path, name in value.items())
            and len(set(value.values())) == len(value))


def _ownership(layout: dict) -> tuple[dict, dict, list]:
    """Give the modules, the module owners and the libraries. Raise ValueError if the metadata is not complete."""
    from . import bump_scope as scope
    return _core.ownership(scope, layout)


def _eligible(modules: dict, owners: dict, libraries: list) -> dict:
    """Give the modules that a selected library owns."""
    return {path: name for path, name in modules.items()
            if set(owners[path]["libraries"]) & set(libraries)}


def _walk(modules: dict, initial: dict, imports: dict) -> set[str]:
    """Give all module paths that the initial paths reach through their imports."""
    return _core.walk(modules, initial, imports)


def errors(policy: dict, baseline_layout: dict | None = None) -> list[str]:
    """Examine a stored scope. Do not run Lake. Do not trust metadata from an agent."""
    from . import bump_scope as scope
    return _core.errors(scope, policy, baseline_layout)


def mode(baseline: dict | None) -> str:
    """Give the scope mode of a baseline.

    An older baseline is an all-project baseline. A policy that is present but
    not valid causes ValueError. It never gives a lower mode.
    """
    from . import bump_scope as scope
    if (baseline or {}).get("policy") == "migration-v1":
        from .bump_migration import baseline_errors
        issues = baseline_errors(baseline)
        if issues:
            raise ValueError("; ".join(issues))
        return baseline["project_scope"]
    if _core.changes_requested(baseline):
        from . import bump_delta
        issues = bump_delta.baseline_errors(baseline)
        if issues:
            raise ValueError("; ".join(issues))
        return "changes"
    return _core.mode(scope, baseline)


def _headers(root, files: set[str]) -> dict:
    """Read the native Lean import headers of the files. Give the sorted imports of each file."""
    from . import bump_workspace
    return _core.headers(root, files, workspace=bump_workspace)


def capture(root, layout: dict, mode: str = "all") -> dict:
    """Make and seal a scope policy ("all" or "libraries") for the layout."""
    from . import bump_scope as scope
    return _core.capture(scope, root, layout, mode)


def apply(root, layout: dict, policy: dict) -> dict:
    """Give a copy of the layout with the verification and editable modules of the policy."""
    from . import bump_scope as scope
    return _core.apply(scope, root, layout, policy)


def require_writable_paths(baseline: dict, paths) -> None:
    """Do a pure check before application: a manifest cannot unfreeze an existing auxiliary file.

    New paths still need native ownership by a selected library after application.
    This fast check does not make ownership from directory prefixes.
    """
    from . import bump_scope as scope
    if baseline.get("policy") == "migration-v1":
        selected = set(baseline["migration"]["selected_modules"].values())
        for path in paths:
            if not _path(path) or (path in baseline["files"] and path not in selected):
                raise ValueError("source is outside the original migration scope: " + str(path))
        return
    return _core.require_writable_paths(scope, baseline, paths)
