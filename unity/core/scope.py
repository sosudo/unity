"""Check the selected modules and their dependencies. Restrict changes to the permitted files."""

from __future__ import annotations

import copy
import hashlib
import json


def seal(value: dict) -> dict:
    """Give a deep copy of the value with a new "sha256" field."""
    value = copy.deepcopy(value)
    value.pop("sha256", None)
    value["sha256"] = hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()
    return value


def ownership(scope, layout: dict) -> tuple[dict, dict, list]:
    """Give the modules, the module owners and the libraries of a layout.

    If the native Lake ownership metadata is not complete, the function raises ValueError.
    """
    modules, owners, libraries = (layout.get("modules"), layout.get("module_owners"),
                                 layout.get("libraries"))
    if (not scope._modules(modules) or not isinstance(owners, dict) or set(owners) != set(modules)
            or not scope._strings(libraries)):
        raise ValueError("library scope requires complete native Lake ownership metadata")
    for row in owners.values():
        if (not isinstance(row, dict) or set(row) != {"libraries", "executables"}
                or not scope._strings(row["libraries"]) or not scope._strings(row["executables"])
                or not set(row["libraries"]) <= set(libraries)
                or not (row["libraries"] or row["executables"])):
            raise ValueError("library scope has invalid or ambiguous native module ownership")
    return modules, owners, libraries


def walk(modules: dict, initial: dict, imports: dict) -> set[str]:
    """Give all module paths that the initial paths reach through their imports."""
    by_name = {name: path for path, name in modules.items()}
    reached, pending = set(), list(initial)
    while pending:
        path = pending.pop()
        if path in reached:
            continue
        reached.add(path)
        if path not in imports:
            raise ValueError("verification scope omits native import evidence: " + path)
        pending.extend(by_name[name] for name in imports[path] if name in by_name)
    return reached


def errors(scope, policy: dict, baseline_layout: dict | None) -> list[str]:
    """Give the list of problems in a stored scope policy. An empty list means no problem."""
    try:
        if not isinstance(policy, dict) or policy.get("sha256") != scope._seal(policy)["sha256"]:
            return ["verification scope integrity mismatch"]
        if policy.get("version") != 1 or policy.get("mode") not in {"all", "libraries"}:
            return ["unsupported verification scope"]
        if policy["mode"] == "all":
            return [] if set(policy) == {"version", "mode", "sha256"} else ["invalid all-project scope"]
        if set(policy) != {"version", "mode", "sha256", "selected_libraries", "original_modules",
                           "original_owners", "verification_modules", "editable_modules", "imports"}:
            return ["incomplete library verification scope"]
        modules, owners, libraries = scope._ownership({"modules": policy["original_modules"],
            "module_owners": policy["original_owners"], "libraries": policy["selected_libraries"]})
        editable, verified, imports = policy["editable_modules"], policy["verification_modules"], policy["imports"]
        if (not libraries or not scope._modules(editable) or not editable or not scope._modules(verified)
                or editable != scope._eligible(modules, owners, libraries)
                or not editable.items() <= verified.items() or not verified.items() <= modules.items()
                or not isinstance(imports, dict) or set(imports) != set(verified)
                or any(not scope._strings(value) for value in imports.values())
                or scope._walk(modules, editable, imports) != set(verified)):
            return ["invalid library verification boundary or import closure"]
        if baseline_layout is not None:
            current = scope._ownership(baseline_layout)
            if current != (modules, owners, libraries):
                return ["verification scope differs from original Lake ownership"]
            for key, expected in (("verification_modules", verified), ("editable_modules", editable),
                                  ("project_scope", "libraries"), ("scope_sha256", policy["sha256"])):
                if key in baseline_layout and baseline_layout[key] != expected:
                    return ["verification scope annotations differ from sealed policy"]
        return []
    except (ValueError, TypeError, KeyError, AttributeError):
        return ["malformed verification scope"]


def changes_requested(baseline: dict | None) -> bool:
    """Tell if any field of the baseline asks for the change-focused policy."""
    return ((baseline or {}).get("version") == 2
            or (baseline or {}).get("project_scope") == "changes"
            or (baseline or {}).get("layout", {}).get("project_scope") == "changes"
            or (baseline or {}).get("policy") == "changes-v1")


def mode(scope, baseline: dict | None) -> str:
    """Give the version 1 scope mode ("all" or "libraries") of a baseline.

    A baseline without a scope policy is an all-project baseline. A policy
    that is present but not valid causes ValueError. It never gives a lower mode.
    """
    policy = (baseline or {}).get("verification_scope")
    if policy is None:
        if (baseline or {}).get("layout", {}).get("project_scope") == "libraries":
            raise ValueError("library baseline is missing its verification scope")
        return "all"
    issues = scope.errors(policy, baseline.get("layout"))
    if issues:
        raise ValueError("; ".join(issues))
    return policy["mode"]


def headers(root, files: set[str], *, workspace) -> dict:
    """Read the native Lean import headers of the files. Give the sorted imports of each file."""
    imports = workspace.read_imports(root, sorted(files))
    if (not isinstance(imports, dict) or set(imports) != files
            or any(not isinstance(value, list) or any(not isinstance(name, str) or not name for name in value)
                   for value in imports.values())):
        raise ValueError("native Lean import-header evidence is incomplete")
    return {path: sorted(set(names)) for path, names in imports.items()}


def capture(scope, root, layout: dict, mode: str) -> dict:
    """Make and seal a scope policy ("all" or "libraries") for the layout."""
    if mode not in {"all", "libraries"}:
        raise ValueError("project scope must be all or libraries")
    if mode == "all":
        return scope._seal({"version": 1, "mode": "all"})
    modules, owners, libraries = scope._ownership(layout)
    editable = scope._eligible(modules, owners, libraries)
    if not libraries or not editable:
        raise ValueError("libraries scope requires a nonempty configured Lean library; executable-only projects need all scope")
    imports, verified, pending = {}, {}, set(editable)
    by_name = {name: path for path, name in modules.items()}
    while pending:
        batch = scope._headers(root, pending)
        imports.update(batch)
        verified.update({path: modules[path] for path in pending})
        pending = {by_name[name] for names in batch.values() for name in names
                   if name in by_name and by_name[name] not in verified}
    policy = scope._seal({"version": 1, "mode": "libraries", "selected_libraries": libraries,
                    "original_modules": modules, "original_owners": owners,
                    "verification_modules": verified, "editable_modules": editable, "imports": imports})
    issues = scope.errors(policy, layout)
    if issues:
        raise ValueError("; ".join(issues))
    return policy


def apply(scope, root, layout: dict, policy: dict) -> dict:
    """Give a copy of the layout with the verification and editable modules of the policy."""
    issues = scope.errors(policy)
    if issues:
        raise ValueError("; ".join(issues))
    result = copy.deepcopy(layout)
    if policy["mode"] == "all":
        result.update(verification_modules=copy.deepcopy(layout["modules"]),
                      editable_modules=copy.deepcopy(layout["modules"]),
                      project_scope="all", scope_sha256=policy["sha256"])
        return result
    modules, owners, libraries = scope._ownership(layout)
    if libraries != policy["selected_libraries"]:
        raise ValueError("configured library selection changed from verification scope")
    original = policy["original_modules"]
    for path, name in original.items():
        if modules.get(path) != name or owners.get(path) != policy["original_owners"][path]:
            raise ValueError("original project module ownership changed: " + path)
    editable = scope._eligible(modules, owners, libraries)
    if (set(modules) - set(original)) - set(editable):
        raise ValueError("new source modules must belong to a selected Lean library")
    verified = {**policy["verification_modules"], **editable}
    imports = scope._headers(root, set(verified))
    excluded_names = {name: path for path, name in modules.items() if path not in verified}
    crossed = {excluded_names[name] for names in imports.values() for name in names if name in excluded_names}
    if crossed:
        raise ValueError("new imports cross the frozen verification boundary: " + ", ".join(sorted(crossed)))
    reached = scope._walk(modules, verified, imports)
    if reached - set(verified):
        raise ValueError("new imports cross the frozen verification boundary: " + ", ".join(sorted(reached - set(verified))))
    result.update(verification_modules=verified, editable_modules=editable,
                  project_scope="libraries", scope_sha256=policy["sha256"])
    return result


def require_writable_paths(scope, baseline: dict, paths) -> None:
    """Make sure that the paths are eligible for the scope mode of the baseline.

    In "all" mode all paths are eligible. Other modes raise ValueError for a frozen path.
    """
    selected_mode = scope.mode(baseline)
    if selected_mode == "all":
        return
    if selected_mode == "changes":
        for path in paths:
            if not scope._path(path):
                raise ValueError("not an eligible changed source path: " + str(path))
            if path in baseline.get("files", {}) and path not in baseline["layout"]["modules"]:
                raise ValueError("existing non-module project input cannot be claimed: " + path)
        return
    policy = baseline["verification_scope"]
    for path in paths:
        if not scope._path(path):
            raise ValueError("not an eligible library source path: " + str(path))
        if path in baseline.get("files", {}) and path not in policy["editable_modules"]:
            raise ValueError("frozen auxiliary project source cannot be edited or claimed: " + path)
