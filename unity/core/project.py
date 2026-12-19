"""Check the original Lean project and its scope. Restrict changes to the permitted files."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path, PurePosixPath


def seal(project, value: dict) -> dict:
    """Give a deep copy of the value with a new "sha256" field."""
    value = copy.deepcopy(value)
    value.pop("sha256", None)
    value["sha256"] = project._digest(value)
    return value


def git(project, root: Path, *args: str) -> str:
    """Run one Git command in the root directory. Give its stripped output.

    If the command fails, the function raises ValueError.
    """
    result = project.subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "existing project Git inspection failed")
    return result.stdout.strip()


def require_clean(project, root: Path) -> None:
    """Make sure that Git shows no changed or new user input in the root directory.

    The runtime directories can change. All user work must stay as it is.
    """
    result = project.subprocess.run(["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                            cwd=root, capture_output=True, check=True)
    # NUL framing handles whitespace and rename destinations without shell parsing.
    entries = result.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    dirty = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        status, name = entry[:2], entry[3:]
        if project._safe_path(name):
            dirty.append(name)
        if "R" in status or "C" in status:
            if index < len(entries) and project._safe_path(entries[index]):
                dirty.append(entries[index])
            index += 1
    if dirty:
        raise ValueError("existing-project baseline requires clean tracked/untracked user inputs; "
                         "preserve or commit them yourself before starting: " + ", ".join(sorted(set(dirty))))


def records(project, inspection: dict) -> dict:
    """Make sure that the native inspection has complete declaration evidence. Give a copy of the records."""
    records = inspection.get("project_records")
    inventory = inspection.get("project_declarations")
    if not isinstance(records, dict) or not isinstance(inventory, list):
        raise ValueError("existing-project baseline requires complete native declaration inventory")
    if (any(not isinstance(row, dict) or not isinstance(row.get("name"), str) for row in inventory)
            or len(inventory) != len(records)
            or set(records) != {row["name"] for row in inventory}):
        raise ValueError("native declaration records do not cover the entire project inventory")
    inventory_by_name = {row["name"]: row for row in inventory}
    for name, row in records.items():
        if (not isinstance(row, dict) or row.get("name") != name
                or row.get("target_kind") not in project._KINDS or not isinstance(row.get("module"), str)
                or not isinstance(row.get("type"), list) or not isinstance(row.get("level_params"), list)
                or not isinstance(row.get("is_internal_detail"), bool)
                or not isinstance(row.get("direct_dependencies"), list)
                or any(not isinstance(dep, str) for dep in row.get("direct_dependencies", []))
                or not isinstance(row.get("declaration_meaning"), dict) or "proof_body" not in row
                or (row["proof_body"] is not None and not isinstance(row["proof_body"], list))
                or row["module"] != inventory_by_name[name].get("module")
                or row["target_kind"] != inventory_by_name[name].get("kind")):
            raise ValueError(f"incomplete native preservation evidence for {name}")
        meaning = row["declaration_meaning"]
        if (not {"name", "module", "kind", "type", "level_params"} <= meaning.keys()
                or meaning["module"] != row["module"] or meaning["kind"] != row["target_kind"]
                or meaning["type"] != row["type"] or meaning["level_params"] != row["level_params"]
                or (row["target_kind"] in {"theorem", "def", "opaque"} and not isinstance(row["proof_body"], list))
                or (row["target_kind"] in {"def", "opaque"} and meaning.get("value") != row["proof_body"])):
            raise ValueError(f"incomplete native declaration meaning/body evidence for {name}")
    for key in ("project_axioms", "project_sorries", "project_used_axioms"):
        if not isinstance(inspection.get(key), list) or any(not isinstance(name, str)
                                                         for name in inspection[key]):
            raise ValueError(f"native declaration inventory omitted {key}")
    return copy.deepcopy(records)


def require_editable_targets(selected, records: dict, holes: set[str]) -> None:
    """Reject a scope that contains a compiler-generated (internal) proof hole.

    The function follows the direct dependencies of the selected names.
    """
    visited, pending, unsupported = set(), list(selected), set()
    while pending:
        name = pending.pop()
        if name in visited or name not in records:
            continue
        visited.add(name)
        row = records[name]
        if row["is_internal_detail"] and (name in holes or name in selected):
            unsupported.add(name)
        pending.extend(row["direct_dependencies"])
    if unsupported:
        raise ValueError("selected scope contains compiler-generated/internal proof holes without reliable "
                         "editable-owner evidence; this scope is not supported yet. Choose explicit ordinary "
                         "targets independent of these holes, or preserve this project unchanged: "
                         + ", ".join(sorted(unsupported)))


def initial_scope(project, target_scope: str, records: dict, holes: set[str], *, eligible: set[str] | None) -> dict:
    """Give the first scope ("all", "explicit" or "natural") for the target text."""
    if not isinstance(target_scope, str) or not target_scope.strip():
        raise ValueError("target scope must be nonempty")
    text = target_scope.strip()
    eligible = set(records) if eligible is None else eligible
    if text.lower() == "all":
        selected = holes & eligible
        project._require_editable_targets(selected, records, holes)
        return {"mode": "all", "existing_targets": sorted(selected), "bound": True}
    tokens = [token for token in re.split(r"[,\s]+", text) if token]
    if tokens and all(token in records for token in tokens):
        if set(tokens) - eligible:
            raise ValueError("existing targets are read-only auxiliary declarations: " + ", ".join(sorted(set(tokens) - eligible)))
        project._require_editable_targets(set(tokens), records, holes)
        return {"mode": "explicit", "existing_targets": sorted(set(tokens)), "bound": True}
    # Names-only syntax with an unknown identifier is likely a typo, not license
    # to let a planner reinterpret it as a broad natural-language request.
    if all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_'.]*", token) for token in tokens) and (
            len(tokens) == 1 or "," in text or any("." in token for token in tokens)):
        raise ValueError("unknown explicit existing target(s): " + ", ".join(
            token for token in tokens if token not in records))
    return {"mode": "natural", "existing_targets": [], "bound": False}


def capture_baseline(project, root: Path, target_scope: str, inspection: dict | None, *,
                     project_scope: str, contract, scope_module) -> dict:
    """Build and seal a version 1 baseline of a clean project ("all" or "libraries" scope)."""
    root = Path(root).resolve()
    project._require_clean(root)
    head = project._git(root, "rev-parse", "HEAD")
    branch = project._git(root, "branch", "--show-current")
    if not branch:
        raise ValueError("existing-project baseline requires a named branch")
    layout = contract.workspace_layout(root)
    policy = scope_module.capture(root, layout, project_scope)
    layout = scope_module.apply(root, layout, policy)
    before = contract._file_hashes(root, build_dir=layout["build_dir"])
    tracked = project._tracked(root)
    uncopied = set(before) - set(tracked)
    if uncopied:
        raise ValueError("existing-project inputs are ignored/untracked and cannot be preserved in worktrees: "
                         + ", ".join(sorted(uncopied)))
    environment = contract.environment_identity(root)
    build = contract.build_sources(root, full=True, layout=layout, task_id="project-baseline")
    if build["returncode"]:
        raise ValueError("existing project must build before formalization: " + build["output"][-3000:])
    if inspection is None:
        inspection = contract.inspect_environment(root, [], layout=layout, _inventory_only=True)
    records = project._records(inspection)
    if any(row["module"] not in set(layout["verification_modules"].values()) for row in records.values()):
        raise ValueError("native preservation inventory escaped the verification scope")
    holes = set(inspection["project_axioms"]) | set(inspection["project_sorries"])
    if holes - records.keys():
        raise ValueError("native hole inventory contains unaccounted project declarations")
    project._require_clean(root)
    if (head != project._git(root, "rev-parse", "HEAD")
            or before != contract._file_hashes(root, build_dir=layout["build_dir"])
            or environment != contract.environment_identity(root)):
        raise ValueError("project inputs changed while capturing the existing-project baseline")
    eligible = {name for name, row in records.items() if row["module"] in set(layout["editable_modules"].values())}
    return project._seal({"version": 1, "project_root": str(root), "branch": branch, "head": head, "files": before,
                  "tracked_files": tracked, "environment": environment, "layout": layout,
                  "declarations": records, "target_scope": target_scope.strip(),
                  "scope": project._initial_scope(target_scope, records, holes, eligible=eligible),
                  **({"verification_scope": policy} if project_scope == "libraries" else {}),
                  **{key: sorted(inspection[key]) for key in
                     ("project_axioms", "project_sorries", "project_used_axioms")}})


def baseline_errors(project, baseline: dict, *, scope_module) -> list[str]:
    """Give the list of problems in a version 1 baseline. An empty list means no problem."""
    if not isinstance(baseline, dict) or baseline.get("version") != 1:
        return ["existing-project baseline is missing or unsupported"]
    expected = project._seal(baseline)["sha256"]
    if baseline.get("sha256") != expected:
        return ["existing-project baseline integrity mismatch"]
    required = {"branch", "head", "files", "tracked_files", "environment", "layout", "declarations",
                "target_scope", "scope", "project_axioms", "project_sorries", "project_used_axioms"}
    if not required <= baseline.keys():
        return ["existing-project baseline is incomplete"]
    if (any(not isinstance(baseline[key], str) or not baseline[key]
            for key in ("branch", "head", "target_scope"))
            or not isinstance(baseline["declarations"], dict) or not isinstance(baseline["files"], dict)
            or not isinstance(baseline["environment"], dict)
            or not isinstance(baseline["layout"], dict) or not isinstance(baseline["layout"].get("modules"), dict)
            or not isinstance(baseline["layout"].get("build_dir"), str)
            or any(not isinstance(baseline[key], list) or any(not isinstance(name, str) for name in baseline[key])
                   for key in ("tracked_files", "project_axioms", "project_sorries", "project_used_axioms"))
            or not isinstance(baseline["scope"], dict)
            or baseline["scope"].get("mode") not in {"all", "explicit", "natural"}
            or not isinstance(baseline["scope"].get("bound"), bool)
            or not isinstance(baseline["scope"].get("existing_targets"), list)
            or any(not isinstance(name, str) for name in baseline["scope"]["existing_targets"])
            or not set(baseline["scope"]["existing_targets"]) <= baseline["declarations"].keys()):
        return ["existing-project baseline has invalid scope/declaration evidence"]
    try:
        if baseline["layout"].get("project_scope") == "libraries" and "verification_scope" not in baseline:
            return ["library baseline is missing its verification scope"]
        if "verification_scope" in baseline:
            issues = scope_module.errors(baseline["verification_scope"], baseline["layout"])
            if issues:
                return issues
            policy = baseline["verification_scope"]
            if policy["mode"] != "libraries":
                return ["unexpected stored verification scope mode"]
            verified = set(policy["verification_modules"].values())
            editable = set(policy["editable_modules"].values())
            if (any(row.get("module") not in verified for row in baseline["declarations"].values())
                    or any(baseline["declarations"][name].get("module") not in editable
                           for name in baseline["scope"]["existing_targets"])):
                return ["baseline declaration/target crosses the verification boundary"]
        project._records({"project_records": baseline["declarations"],
                  "project_declarations": [{"name": name, "module": row["module"], "kind": row["target_kind"]}
                                           for name, row in baseline["declarations"].items()],
                  **{key: baseline[key] for key in ("project_axioms", "project_sorries", "project_used_axioms")}})
    except (ValueError, KeyError, TypeError, AttributeError):
        return ["existing-project baseline has incomplete native declaration evidence"]
    return []


def require_pinned_inputs(project, root: Path, baseline: dict, *, allowed_new_paths, contract, scope_module):
    """Make sure that the pinned inputs did not change before Lake runs.

    The function gives the resolved root, the set of approved new paths and the
    set of writable paths. The caller uses them for the change-focused checks.
    """
    errors = project.baseline_errors(baseline)
    if errors:
        raise ValueError("; ".join(errors))
    root = Path(root).resolve()
    allowed = set(allowed_new_paths)
    if any(not isinstance(path, str) or not project._safe_path(path) or Path(path).suffix != ".lean"
           for path in allowed):
        raise ValueError("invalid controller-approved supporting source path")
    scope_module.require_writable_paths(baseline, allowed)

    def file_hash(name: str) -> str:
        if not project._safe_path(name):
            raise ValueError("unsafe path in existing-project baseline")
        path = root / name
        if any(parent.is_symlink() for parent in [path, *path.parents] if parent != root and parent.is_relative_to(root)):
            raise ValueError(f"pinned project input became a symlink: {name}")
        if not path.is_file():
            raise ValueError(f"pinned project input is missing or not a regular file: {name}")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    # Even a newly introduced second Lake configuration is a policy change.
    actual_config = {name: file_hash(name) for name in sorted(contract._CONFIGS)
                     if (root / name).exists() or (root / name).is_symlink()}
    if actual_config != baseline["environment"].get("config", {}):
        raise ValueError("pinned project toolchain/build configuration changed before Lake execution")

    selected = set(baseline["scope"]["existing_targets"])
    modules = {baseline["declarations"][name]["module"] for name in selected
               if name in baseline["declarations"]}
    writable = {name for name, module in baseline["layout"]["modules"].items() if module in modules}
    writable.update(allowed)
    for name, expected in baseline["files"].items():
        # Check existence/symlinks even for a writable proof module. All
        # non-target modules stay byte-locked unless a controller manifest
        # expressly permits a new supporting declaration in that module.
        actual = file_hash(name)
        if name not in writable and actual != expected:
            raise ValueError(f"pinned project input changed before Lake execution: {name}")
    if contract._dependencies(root) != baseline["environment"].get("dependencies", {}):
        raise ValueError("pinned dependency source bytes changed before Lake execution")
    return root, allowed, writable


def require_no_new_inputs(contract, root: Path, baseline: dict, allowed: set) -> None:
    """Make sure that the project has no new input file that the controller did not approve."""
    current_files = contract._file_hashes(root, build_dir=baseline["layout"]["build_dir"])
    extra = set(current_files) - set(baseline["files"]) - allowed
    if extra:
        raise ValueError("unapproved new project input before Lake execution: " + ", ".join(sorted(extra)))


def output_names(dag: dict) -> set[str]:
    """Give the declaration names that the chunks of a plan produce."""
    names = set()
    for chunk in dag.get("chunks", []):
        if isinstance(chunk.get("lean_decl"), str) and chunk["lean_decl"]:
            names.add(chunk["lean_decl"])
        for output in chunk.get("outputs", []):
            if isinstance(output, dict):
                name = output.get("declaration", output.get("lean_decl"))
                if isinstance(name, str):
                    names.add(name)
    return names


def bind_scope(project, baseline: dict, dag: dict) -> dict:
    """Bind the scope of a version 1 baseline to the exact existing targets of a plan."""
    result = copy.deepcopy(baseline)
    outputs = project._output_names(dag)
    existing_outputs = outputs & baseline["declarations"].keys()
    scope = result["scope"]
    proposed = dag.get("existing_targets")
    if not isinstance(proposed, list) or any(not isinstance(name, str) for name in proposed):
        raise ValueError("plan requires existing_targets listing exact existing declaration names")
    if len(proposed) != len(set(proposed)):
        raise ValueError("existing_targets must not contain duplicate declaration names")
    if not scope.get("bound"):
        selected = set(proposed)
        incomplete = set(baseline["project_axioms"]) | set(baseline["project_sorries"])
        if not selected <= incomplete:
            raise ValueError("natural-language plan may only select existing incomplete declarations: "
                             + ", ".join(sorted(selected - incomplete)))
        scope.update(existing_targets=sorted(selected), bound=True)
    selected = set(scope["existing_targets"])
    policy = baseline.get("verification_scope")
    if policy is not None:
        editable = set(policy["editable_modules"].values())
        if any(baseline["declarations"][name]["module"] not in editable for name in selected):
            raise ValueError("plan cannot select read-only auxiliary declarations")
    project._require_editable_targets(selected, baseline["declarations"],
                              set(baseline["project_axioms"]) | set(baseline["project_sorries"]))
    if set(proposed) != selected:
        raise ValueError("plan omits or changes selected existing targets: " + ", ".join(sorted(selected ^ set(proposed))))
    if existing_outputs - selected:
        raise ValueError("plan claims protected existing declarations: "
                         + ", ".join(sorted(existing_outputs - selected)))
    result.setdefault("origin_sha256", baseline["sha256"])
    return project._seal(result)


def validate_baseline(project, root: Path, baseline: dict, inspection: dict | None, errors: list[str], *,
                      final, allowed_new_paths, allowed_incomplete_declarations, allowed_incomplete_files,
                      contract, scope_module) -> list[str]:
    """Add the version 1 preservation problems to the errors list and give that list.

    The function compares the current native inventory with the baseline declarations.
    """
    selected = set(baseline["scope"]["existing_targets"])
    if final and not baseline["scope"].get("bound"):
        errors.append("existing-project scope has not been bound to exact targets")
    new_paths = set(allowed_new_paths)
    if any(not isinstance(path, str) or not project._safe_path(path) or Path(path).suffix != ".lean"
           for path in new_paths):
        return errors + ["invalid controller-approved supporting source path"]
    try:
        # Private Git worktrees legitimately use task branches. The original
        # checkout (including an original that itself is a worktree) must not.
        if str(root) == baseline.get("project_root") or (root / ".git").is_dir():
            project.require_original_branch(root, baseline)
        project.require_pinned_inputs(root, baseline, allowed_new_paths=new_paths)
        if project._git(root, "merge-base", "--is-ancestor", baseline["head"], "HEAD"):
            errors.append("current project no longer descends from the preserved baseline")
        layout = contract.workspace_layout(root)
        if baseline.get("verification_scope") is not None:
            layout = scope_module.apply(root, layout, baseline["verification_scope"])
            if new_paths - set(layout["editable_modules"]):
                raise ValueError("supporting outputs must be owned by selected Lean libraries: "
                                 + ", ".join(sorted(new_paths - set(layout["editable_modules"]))))
        current_files = contract._file_hashes(root, build_dir=layout["build_dir"])
        if contract.environment_identity(root) != baseline["environment"]:
            errors.append("existing-project toolchain, build configuration or dependency bytes changed")
        if inspection is None:
            inspection = contract.inspect_environment(root, [], layout=layout, _inventory_only=True)
        records = project._records(inspection)
        if baseline.get("verification_scope") is not None and any(
                row["module"] not in set(layout["verification_modules"].values()) for row in records.values()):
            raise ValueError("native preservation inventory escaped the verification scope")
    except (OSError, ValueError, project.subprocess.CalledProcessError) as exc:
        return errors + ["cannot verify existing-project preservation: " + str(exc)]
    old = baseline["declarations"]
    mutable_modules = {old[name]["module"] for name in selected}
    mutable_paths = {name for name, module in baseline["layout"]["modules"].items()
                     if module in mutable_modules}
    # A manifest may add a genuinely new helper in an existing Lean file. Its
    # original declarations still undergo exact kernel/body preservation below.
    mutable_paths.update(new_paths & baseline["files"].keys())
    for path, digest in baseline["files"].items():
        if path not in current_files:
            errors.append(f"existing project input deleted: {path}")
        elif current_files[path] != digest and path not in mutable_paths:
            errors.append(f"protected project input changed: {path}")
    for path in current_files.keys() - baseline["files"].keys():
        if path not in new_paths:
            errors.append(f"unapproved new project input: {path}")
    for path, module in baseline["layout"]["modules"].items():
        if layout["modules"].get(path) != module:
            errors.append(f"existing module ownership changed: {path}")
    incomplete = set(baseline["project_sorries"]) | set(baseline["project_axioms"])
    for name, previous in old.items():
        current = records.get(name)
        if current is None:
            errors.append(f"existing declaration removed: {name}")
            continue
        if name not in selected:
            if project._preserved_meaning(current) != project._preserved_meaning(previous):
                errors.append(f"protected existing declaration changed: {name}")
            continue
        if name not in incomplete:
            if project._preserved_meaning(current) != project._preserved_meaning(previous):
                label = "definition" if previous["target_kind"] not in {"axiom", "theorem"} else "declaration"
                errors.append(f"completed existing {label} changed: {name}")
            continue
        if project._signature(current) != project._signature(previous):
            errors.append(f"existing target signature or namespace/module changed: {name}")
        before_kind, after_kind = previous["target_kind"], current["target_kind"]
        if after_kind != before_kind and (before_kind, after_kind) != ("axiom", "theorem"):
            errors.append(f"existing target declaration kind changed: {name}")
        if before_kind not in {"axiom", "theorem"}:
            # Incomplete bodies are writable. Safety, reducibility, constructors,
            # recursors and mutual-family metadata remain fixed.
            before_meaning = {k: v for k, v in previous["declaration_meaning"].items() if k != "value"}
            after_meaning = {k: v for k, v in current["declaration_meaning"].items() if k != "value"}
            if before_meaning != after_meaning:
                errors.append(f"existing partial definition metadata changed: {name}")
    new_axioms = set(inspection["project_axioms"]) - set(baseline["project_axioms"])
    if new_axioms:
        errors.append("new project axioms: " + ", ".join(sorted(new_axioms)))
    permitted_sorries = set(baseline["project_sorries"])
    if not final:
        permitted = set(allowed_incomplete_declarations)
        if allowed_incomplete_files is not None:
            if (not isinstance(allowed_incomplete_files, dict)
                    or any(not isinstance(name, str) or not isinstance(files, (set, list, tuple))
                           or any(not isinstance(path, str) or path not in new_paths for path in files)
                           for name, files in allowed_incomplete_files.items())):
                return errors + ["invalid exact-file placeholder provenance"]
            permitted &= {name for name, files in allowed_incomplete_files.items()
                          if name in records and records[name]["target_kind"] == "theorem"
                          and any(layout["modules"].get(path) == records[name]["module"] for path in files)
                          and '"sorryAx"' not in json.dumps([
                              records[name]["type"], records[name]["declaration_meaning"]])}
        permitted_sorries.update(permitted)
    new_sorries = set(inspection["project_sorries"]) - permitted_sorries
    if new_sorries:
        errors.append("new out-of-scope proof holes: " + ", ".join(sorted(new_sorries)))
    new_axiom_uses = (set(inspection["project_used_axioms"]) - set(baseline["project_used_axioms"])
                      - contract.AXIOMS - {"sorryAx"})
    if new_axiom_uses:
        errors.append("new forbidden axiom dependencies: " + ", ".join(sorted(new_axiom_uses)))
    if final:
        unfinished = selected & (set(inspection["project_axioms"]) | set(inspection["project_sorries"]))
        if unfinished:
            errors.append("selected existing targets remain incomplete: " + ", ".join(sorted(unfinished)))
    return errors


def seal_scope(value: dict) -> dict:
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
        if not isinstance(policy, dict) or policy.get("sha256") != scope._seal_scope(policy)["sha256"]:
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
        return scope._seal_scope({"version": 1, "mode": "all"})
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
    policy = scope._seal_scope({"version": 1, "mode": "libraries", "selected_libraries": libraries,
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


class Project:
    """Check the original project and the permitted scope of a change."""

    def _digest(self, value: object) -> str:
        """Give the SHA-256 hash of the canonical JSON text of the value."""
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()

    def _seal(self, value: dict) -> dict:
        """Give a deep copy of the value with a new "sha256" field."""
        return seal(self, value)

    def _git(self, root: Path, *args: str) -> str:
        """Run one Git command in the root directory. Give its stripped output. If it fails, raise ValueError."""
        return git(self, root, *args)

    def _safe_path(self, value: str) -> bool:
        """Tell if the value is a relative project path outside the runtime directories."""
        path = Path(value)
        return bool(value) and not path.is_absolute() and ".." not in path.parts and not any(
            part in self._RUNTIME for part in path.parts)

    def _tracked(self, root: Path) -> list[str]:
        """Give the sorted safe paths that Git tracks."""
        return sorted(name for name in self._git(root, "ls-files", "-z").split("\0")
                      if name and self._safe_path(name))

    def _require_clean(self, root: Path) -> None:
        """Make sure that all user work is unchanged. The runtime directories can change."""
        return require_clean(self, root)

    def _records(self, inspection: dict) -> dict:
        """Make sure that the native inspection has complete declaration evidence. Give a copy of the records."""
        return records(self, inspection)

    def _require_editable_targets(self, selected, records: dict, holes: set[str]) -> None:
        """Reject a scope with generated proof holes until native source ownership is available.

    Lean can move a structure-field sorry into `definition._proof_1`. A name
    prefix is not reliable evidence that a change to that auxiliary keeps the
    other fields of the original definition. Do not make such ownership rights.
    Unrelated generated declarations stay protected and can stay out of scope.
    """
        return require_editable_targets(selected, records, holes)

    def _initial_scope(self, target_scope: str, records: dict, holes: set[str], *, eligible: set[str] | None = None) -> dict:
        """Give the first scope ("all", "explicit" or "natural") for the target text."""
        return initial_scope(self, target_scope, records, holes, eligible=eligible)

    def baseline_is_valid(self, baseline: dict) -> bool:
        """Do a fast checksum and schema check. This check does not replace the native verification."""
        return not self.baseline_errors(baseline)

    def require_original_branch(self, root: Path, baseline: dict) -> None:
        """Make sure that the branch did not change. Use this guard on the original project checkout."""
        branch = self._git(Path(root).resolve(), "branch", "--show-current")
        if branch != baseline.get("branch"):
            raise ValueError("existing project branch changed from the preserved baseline")

    def _output_names(self, dag: dict) -> set[str]:
        """Give the declaration names that the chunks of a plan produce."""
        return output_names(dag)

    def _signature(self, row: dict) -> dict:
        """Give the identity fields of a declaration. The type AST is the authority, not the printed text."""
        # Type ASTs are authoritative. Pretty-printed signatures are never identity.
        return {key: row.get(key) for key in ("name", "module", "level_params", "type")}

    def _preserved_meaning(self, row: dict) -> dict:
        """Give the fields of a declaration that must not change."""
        return {key: row.get(key) for key in
                ("name", "module", "target_kind", "level_params", "type", "declaration_meaning", "proof_body")}

    def _seal_scope(self, value: dict) -> dict:
        """Give a deep copy of the value with a new "sha256" field."""
        return seal_scope(value)

    def _strings(self, value) -> bool:
        """Tell if the value is a sorted list of unique nonempty strings."""
        return (isinstance(value, list) and all(isinstance(item, str) and item for item in value)
                and value == sorted(set(value)))

    def _path(self, value) -> bool:
        """Tell if the value is a normal relative POSIX path to a ".lean" file outside the runtime directories."""
        return (isinstance(value, str) and bool(value) and "\\" not in value and "\0" not in value
                and not PurePosixPath(value).is_absolute() and ".." not in PurePosixPath(value).parts
                and str(PurePosixPath(value)) == value and value.endswith(".lean")
                and not set(PurePosixPath(value).parts) & {
                    ".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"})

    def _modules(self, value) -> bool:
        """Tell if the value maps safe Lean paths to unique nonempty module names."""
        return (isinstance(value, dict) and all(self._path(path) and isinstance(name, str) and name
                                              for path, name in value.items())
                and len(set(value.values())) == len(value))

    def _ownership(self, layout: dict) -> tuple[dict, dict, list]:
        """Give the modules, the module owners and the libraries. Raise ValueError if the metadata is not complete."""
        return ownership(self, layout)

    def _eligible(self, modules: dict, owners: dict, libraries: list) -> dict:
        """Give the modules that a selected library owns."""
        return {path: name for path, name in modules.items()
                if set(owners[path]["libraries"]) & set(libraries)}

    def _walk(self, modules: dict, initial: dict, imports: dict) -> set[str]:
        """Give all module paths that the initial paths reach through their imports."""
        return walk(modules, initial, imports)

    def errors(self, policy: dict, baseline_layout: dict | None = None) -> list[str]:
        """Examine a stored scope. Do not run Lake. Do not trust metadata from an agent."""
        return errors(self, policy, baseline_layout)

    def capture(self, root, layout: dict, mode: str = "all") -> dict:
        """Make and seal a scope policy ("all" or "libraries") for the layout."""
        return capture(self, root, layout, mode)

    apply = apply

    def _headers(self, root, files: set[str]) -> dict:
        """Read the native Lean import headers of the files. Give the sorted imports of each file."""

        return headers(root, files, workspace=self.jobs)

    migration = None

    def capture_baseline(self, root: Path, target_scope: str = "All", inspection: dict | None = None,
                         *, project_scope: str = "all") -> dict:
        """Build the original project and record its baseline before dispatch."""
        contract = self.contract
        if project_scope == "changes":
            if inspection is not None:
                raise ValueError("change-focused baselines do not accept a whole-project inventory")
            return self.delta.capture(root, target_scope)
        return self._core.capture_baseline(self, root, target_scope, inspection, project_scope=project_scope,
                                      contract=contract, scope_module=self)

    def baseline_errors(self, baseline: dict) -> list[str]:
        """List the errors in the project baseline."""
        if self.migration is not None and (isinstance(baseline, dict) and baseline.get("policy") == "migration-v1"):
            migration_errors = self.migration.baseline_errors
            return migration_errors(baseline)
        if isinstance(baseline, dict) and baseline.get("version") == 2:
            return self.delta.errors(baseline)
        return self._core.baseline_errors(self, baseline, scope_module=self)

    def require_pinned_inputs(self, root: Path, baseline: dict, *, allowed_new_paths=()) -> None:
        """Check the original files and the dependency versions before Lake runs."""
        contract = self.contract
        if self.migration is not None and (baseline.get("policy") == "migration-v1"):
            require_inputs = self.migration.require_inputs
            require_inputs(root, baseline, allowed_new_paths=allowed_new_paths)
            return
        root, allowed, writable = self._core.require_pinned_inputs(self, root, baseline,
                                                              allowed_new_paths=allowed_new_paths,
                                                              contract=contract, scope_module=self)
        if baseline.get("version") == 2:
            self._core.require_no_new_inputs(contract, root, baseline, allowed)
            self.delta.require_source_edits(root, baseline, allowed_new_paths=writable)

    def bind_scope(self, baseline: dict, dag: dict, *, root: Path | None = None) -> dict:
        """Bind the plan to the original names that the user selected."""
        if self.migration is not None and (baseline.get("policy") == "migration-v1"):
            if self.baseline_errors(baseline):
                raise ValueError("invalid original migration baseline")
            return copy.deepcopy(baseline)
        errors = self.baseline_errors(baseline)
        if errors:
            raise ValueError("; ".join(errors))
        if baseline.get("version") == 2:
            return self.delta.bind_scope(root, baseline, dag)
        return self._core.bind_scope(self, baseline, dag)

    def validate_baseline(self, root: Path, baseline: dict, inspection: dict | None = None, *,
                          final: bool = False, allowed_new_paths=(), allowed_incomplete_declarations=(),
                          claimed_declarations=None, allowed_incomplete_files=None) -> list[str]:
        """Check that the project meets the original requirements."""
        contract = self.contract
        errors = self.baseline_errors(baseline)
        if errors:
            return errors
        root = Path(root).resolve()
        if self.migration is not None and (baseline.get("policy") == "migration-v1"):
            try:
                self.migration.require_inputs(root, baseline, allowed_new_paths=allowed_new_paths)
                return []
            except ValueError as exc:
                return [str(exc)]
        if baseline.get("version") == 2:
            return self.delta.validate(root, baseline, inspection, final=final,
                allowed_new_paths=allowed_new_paths,
                allowed_incomplete_declarations=allowed_incomplete_declarations,
                claimed_declarations=claimed_declarations, allowed_incomplete_files=allowed_incomplete_files)
        return self._core.validate_baseline(self, root, baseline, inspection, errors, final=final,
                                       allowed_new_paths=allowed_new_paths,
                                       allowed_incomplete_declarations=allowed_incomplete_declarations,
                                       allowed_incomplete_files=allowed_incomplete_files,
                                       contract=contract, scope_module=self)

    def mode(self, baseline: dict | None) -> str:
        """Read the verification scope. Reject an invalid policy."""
        if self.migration is not None and ((baseline or {}).get("policy") == "migration-v1"):
            baseline_errors = self.migration.baseline_errors
            issues = baseline_errors(baseline)
            if issues:
                raise ValueError("; ".join(issues))
            return baseline["project_scope"]
        if self._core.changes_requested(baseline):
            issues = self.delta.baseline_errors(baseline)
            if issues:
                raise ValueError("; ".join(issues))
            return "changes"
        return self._core.mode(self, baseline)

    def require_writable_paths(self, baseline: dict, paths) -> None:
        """Reject changes to files outside the selected scope."""
        if self.migration is not None and (baseline.get("policy") == "migration-v1"):
            selected = set(baseline["migration"]["selected_modules"].values())
            for path in paths:
                if not self._path(path) or (path in baseline["files"] and path not in selected):
                    raise ValueError("source is outside the original migration scope: " + str(path))
            return
        return self._core.require_writable_paths(self, baseline, paths)
