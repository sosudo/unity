"""Read Lean diagnostics, assign Bump tasks and check the project."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path

from . import artifacts, bump_workspace
from . import bump_workspace as bump_jobs
from .bump_inventory import digest, validate_index

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_LOCATION = re.compile(r"^(?:(error|warning|info):\s*)?(.+?\.lean):(\d+):(\d+):\s*(?:(error|warning|info):\s*)?(.*)$")


def scheduling_imports(root: Path, index: dict) -> dict:
    """Current native headers, with explicit parser-only scheduling fallback.

    The copied native helper distinguishes parser-invalid headers from file,
    compiler and loader failures in its structured issues list. Only parser
    failures reuse original scheduling edges, and final acceptance never uses
    this record in place of a successful fresh build/native inspection.
    """
    paths = sorted(row["path"] for row in index["modules"].values())
    checked = bump_workspace._checked_files(root, paths)
    executable = bump_workspace._executable(root)
    result = bump_jobs.run(root, ["lake", "env", str(executable), "--imports", *checked], cwd=root,
                          owner="Unity", task_id="migration-imports", serialize_build=True)
    try:
        report = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise ValueError("native current-import inspection did not return structured evidence") from exc
    if not isinstance(report, dict):
        raise ValueError("native current-import inspection returned non-object evidence")
    imports, issues = report.get("imports"), report.get("issues")
    if not isinstance(imports, dict) or not isinstance(issues, list):
        raise ValueError("native current-import inspection returned incomplete evidence")
    invalid = set()
    for issue in issues:
        path = next((path for path in paths if isinstance(issue, str)
                     and issue.startswith("invalid Lean import header in " + path + ": ")), None)
        if path is None:
            raise ValueError("native current-import inspection failed outside header parsing")
        invalid.add(path)
    if (result.returncode not in {0, 1} or bool(result.returncode) != bool(issues)
            or set(imports) != set(paths) - invalid
            or any(not isinstance(names, list) or any(not isinstance(name, str) or not name for name in names)
                   or len(set(names)) != len(names) for names in imports.values())):
        raise ValueError("native current-import inspection returned inconsistent evidence")
    return {"current_imports": {module: imports.get(row["path"], row["imports"])
                               for module, row in index["modules"].items()},
            "current_imports_complete": not invalid,
            "scheduling_header_fallbacks": sorted(invalid)}


def parse_diagnostics(output: str, root: Path, *, source_sha256: str, returncode: int) -> dict:
    rows = []
    for line in _ANSI.sub("", output).splitlines():
        match = _LOCATION.match(line)
        if match:
            prefix, filename, line_number, column, middle, message = match.groups()
            path = Path(filename)
            if path.is_absolute():
                try:
                    path = path.relative_to(root)
                except ValueError:
                    path = None
            if path is not None and ".." in path.parts:
                path = None
            severity = middle or prefix or "error"
            lower = message.casefold()
            kind = "import" if any(term in lower for term in ("unknown module", "object file", "unknown package")) else "declaration"
            row = {"path": path.as_posix() if path is not None else None, "line": int(line_number),
                   "column": int(column), "severity": severity, "kind": kind, "message": message}
            row["id"] = "diag-" + digest([source_sha256, row])
            rows.append(row)
        elif line.startswith(("error:", "fatal error:", "PANIC", "uncaught exception")):
            if line.strip() in {"error: build failed", "error: Lean exited with code 1"}:
                continue
            row = {"path": None, "line": None, "column": None, "severity": "error",
                   "kind": "environment", "message": line}
            row["id"] = "diag-" + digest([source_sha256, row])
            rows.append(row)
    if returncode and not any(row["severity"] == "error" for row in rows):
        rows.append({"id": "diag-" + digest([source_sha256, returncode, output]), "path": None,
                     "line": None, "column": None, "severity": "error", "kind": "environment",
                     "message": "Build failed without a located diagnostic; inspect the preserved compiler log."})
    return {"diagnostics": rows, "unmapped_error_count": sum(
        row["severity"] == "error" and row["path"] is None for row in rows)}


def original_line(original: str, current: str, line: int) -> int:
    """Map a current compiler location back through edits to the original input.

    Changed regions map into their original region; exact unchanged lines retain
    their precise identity. Native final validation never relies on this hint.
    """
    before, after = original.splitlines(), current.splitlines()
    at = max(0, line - 1)
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
        if j1 <= at < j2:
            return (i1 + at - j1 + 1) if tag == "equal" else min(max(1, i1 + 1), max(1, i2))
    return max(1, len(before))


def occurrence_ids_at(index: dict, path: str, line: int, column: int = 0) -> list[str]:
    matches = []
    for key, row in index["occurrences"].items():
        span = row.get("range")
        if row["path"] != path or not span:
            continue
        if (span["start_line"] <= line <= span["end_line"]
                and (line != span["start_line"] or column >= span["start_column"])
                and (line != span["end_line"] or column < span["end_column"])):
            matches.append(((span["end_line"] - span["start_line"], span["end_column"] - span["start_column"]),
                            row.get("is_internal", False), key))
    if not matches:
        return []
    smallest = min((size, internal) for size, internal, _ in matches)
    return sorted(key for size, internal, key in matches if (size, internal) == smallest)


def diagnostics_from_output(root: Path, index: dict, output: str, returncode: int,
                            *, original_root: Path | None = None, build_dir: str | None = None) -> dict:
    from . import bump_preparation
    root = Path(root).resolve()
    files = bump_preparation.source_files(root, build_dir=build_dir)
    parsed = parse_diagnostics(output, root, source_sha256=digest(files), returncode=returncode)
    if original_root is None:
        try:
            saved = json.loads((root / ".unity/bump/migration.json").read_text())
            original_root = Path(saved["original_root"])
        except (OSError, ValueError, KeyError):
            original_root = None
    for row in parsed["diagnostics"]:
        path = row["path"]
        line = row["line"]
        if path and line:
            if original_root is not None and (Path(original_root) / path).is_file() and (root / path).is_file():
                line = original_line((Path(original_root) / path).read_text(), (root / path).read_text(), line)
            row["original_line"] = line
            row["occurrence_ids"] = occurrence_ids_at(index, path, line, row["column"])
        else:
            row["occurrence_ids"] = []
    errors = [row for row in parsed["diagnostics"] if row["severity"] == "error"]
    return {**parsed, "errors": errors, "unmapped": [row for row in errors if not row["path"]],
            "source_sha256": digest(files), "source_files": files,
            "passed": returncode == 0, "returncode": returncode,
            "blocked_modules": sorted({module for module, entry in index["modules"].items()
                                       if any(row["kind"] == "import" and row["path"] == entry["path"] for row in errors)})}


def collect_build_diagnostics(target_root: Path, index: dict, *, artifact_dir: Path,
                              original_root: Path | None = None, scope: dict | None = None) -> dict:
    from . import bump_preparation
    root = Path(target_root).resolve()
    build_dir = scope["build_dir"] if scope is not None else None
    files = bump_preparation.source_files(root, build_dir=build_dir)
    source_sha = digest(files)
    # Native default targets define the normal build. Explicit selected module
    # facets also cover local support files in that frozen import closure.
    modules = sorted(index["modules"])
    command = ["lake", "--rehash", "build", *["+" + module for module in modules]]
    result = bump_jobs.run(root, command, cwd=root, task_id="migration-diagnostics", serialize_build=True)
    output = result.stdout + "\n" + result.stderr
    record = artifacts.store_text(artifact_dir, output, kind="bump_build_diagnostics", producer="Unity")
    parsed = diagnostics_from_output(root, index, output, result.returncode,
                                     original_root=original_root, build_dir=build_dir)
    if bump_preparation.source_files(root, build_dir=build_dir) != files:
        raise ValueError("target source changed while collecting compiler diagnostics")
    return {**parsed, "passed": result.returncode == 0, "returncode": result.returncode,
            "source_sha256": source_sha, "source_files": files,
            "log_ref": {"artifact_id": record["artifact_id"], "sha256": record["sha256"]},
            "command": command, "not_an_acceptance_check": True}


def _components(rows: dict) -> list[list[str]]:
    """Original mutual declarations are the only mandatory declaration groups."""
    # Iterative traversal does not turn a long declaration chain into a Python
    # recursion failure before model dispatch.
    visited, order = set(), []
    reverse = {key: [] for key in rows}
    for key, row in rows.items():
        for dependency in row["dependencies"]:
            reverse[dependency].append(key)
    for root in sorted(rows):
        if root in visited:
            continue
        visited.add(root)
        stack = [(root, iter(rows[root]["dependencies"]))]
        while stack:
            key, children = stack[-1]
            try:
                child = next(children)
            except StopIteration:
                order.append(key)
                stack.pop()
                continue
            if child not in visited:
                visited.add(child)
                stack.append((child, iter(rows[child]["dependencies"])))
    assigned, result = set(), []
    for root in reversed(order):
        if root in assigned:
            continue
        assigned.add(root)
        members, pending = [], [root]
        while pending:
            key = pending.pop()
            members.append(key)
            for parent in reverse[key]:
                if parent not in assigned:
                    assigned.add(parent)
                    pending.append(parent)
        result.append(sorted(members))
    return result


def declaration_group_kind(occurrences: dict, ids: list[str]) -> str:
    """Classify actual source declarations, never arbitrary same-file work.

    Multiple raw kernel occurrences may come from one exact source declaration.
    Unranged generated members need structural dependency connections to that
    native-ranged family; sharing a file or overlapping lines is insufficient.
    """
    members = set(ids)
    if not members or len(members) != len(ids) or not members <= occurrences.keys():
        raise ValueError("declaration group requires distinct original occurrences")
    if len(members) == 1:
        return "declaration"
    components = _components(occurrences)
    if any(members == set(component) for component in components):
        return "mutual"
    ranged = [occurrences[key] for key in members if occurrences[key].get("range")]
    if (not ranged or len({occurrences[key]["path"] for key in members}) != 1
            or any(row["range"] != ranged[0]["range"] for row in ranged)):
        raise ValueError("unrelated declarations require separate assignments")
    if len(ranged) == len(members):
        return "declaration"
    neighbors = {key: set(occurrences[key]["dependencies"]) & members for key in members}
    for key in members:
        for dependency in tuple(neighbors[key]):
            neighbors[dependency].add(key)
    reached = {key for key in members if occurrences[key].get("range")}
    pending = list(reached)
    while pending:
        key = pending.pop()
        new = neighbors[key] - reached
        reached.update(new)
        pending.extend(new)
    if reached != members:
        raise ValueError("unranged generated occurrences must connect structurally to their declaration owner")
    return "declaration"


def empty_module_commands(index: dict) -> dict:
    """Static command obligations for exactly the native zero-declaration modules."""
    return {"source-command-" + digest([module, row["path"], row["source_sha256"]]):
            {"module": module, "path": row["path"], "source_sha256": row["source_sha256"]}
            for module, row in sorted(index["modules"].items()) if not row["occurrence_ids"]}


def plan_repairs(index: dict, diagnostics: dict, source: dict, prior_state: dict | None = None) -> dict:
    validate_index(index)
    occurrences = index["occurrences"]
    commands = empty_module_commands(index)
    command_by_module = {row["module"]: key for key, row in commands.items()}
    components = _components(occurrences)
    by_occurrence = {key: members for members in components for key in members}
    refs = {row["path"].removeprefix(".unity/source/"): row["ref_id"] for row in source["source_refs"]}
    by_file = {entry["path"]: module for module, entry in index["modules"].items()}
    errors = [row for row in diagnostics["diagnostics"] if row["severity"] == "error"]
    if diagnostics.get("unmapped_error_count") or any(row["path"] not in by_file for row in errors):
        raise ValueError("target build has an unlocated or out-of-scope failure; compiler log is preserved")
    # Missing local imports are consequences of failing prerequisites. They do
    # not invent repairs for every declaration in every downstream module.
    failing_modules = {by_file[row["path"]] for row in errors if row["kind"] != "import"}
    imports = diagnostics.get("current_imports", {module: row["imports"] for module, row in index["modules"].items()})
    blocked_modules = set(diagnostics.get("blocked_modules", []))
    for module in index["modules"]:
        seen, pending = set(), list(imports.get(module, []))
        while pending:
            dependency = pending.pop()
            if dependency in seen:
                continue
            seen.add(dependency)
            pending.extend(imports.get(dependency, []))
        if seen & failing_modules:
            blocked_modules.add(module)
    prior = (prior_state or {}).get("formal_tasks", {})
    for task_id, task in prior.items():
        metadata = task.get("migration")
        if not isinstance(metadata, dict) or not metadata:
            raise ValueError(f"migration task {task_id!r} is missing its identity")
    nodes = {key: deepcopy(row) for key, row in prior.items()}
    existing_owners = {}
    for task_id, node in nodes.items():
        for original_id in node["migration"]["original_ids"]:
            existing_owners.setdefault(original_id, set()).add(task_id)
    active, grouped = set(), {}
    active.update(key for key, node in nodes.items() if node["migration"].get("critic_reopen")
                  or node.get("faithfulness", {}).get("status") == "changes_requested")
    active.update(key for key, node in nodes.items() if node.get("status") != "complete"
                  and node["migration"]["module"] in blocked_modules)
    for error in errors:
        module, path = by_file[error["path"]], error["path"]
        if error["kind"] == "import" and failing_modules:
            dependencies = set(imports.get(module, []))
            pending = list(dependencies)
            while pending:
                imported = pending.pop()
                for dependency in imports.get(imported, []):
                    if dependency not in dependencies:
                        dependencies.add(dependency)
                        pending.append(dependency)
            if dependencies & failing_modules:
                continue
        direct = error.get("occurrence_ids") or occurrence_ids_at(
            index, path, error.get("original_line", error["line"]), error.get("column", 0))
        members = sorted({key for item in direct for key in by_occurrence[item]})
        replacements = sorted({owner for original_id in members for owner in existing_owners.get(original_id, ())})
        if replacements:
            # Refinement owns these original identities now. Compiler refresh
            # cannot recreate the retired parent or lose its replacement work.
            for task_id in replacements:
                previous = nodes[task_id]["migration"]
                active.add(task_id)
                grouped.setdefault(task_id, {"members": list(previous["original_ids"]),
                    "module": previous["module"], "path": previous["path"], "kind": previous["kind"],
                    "diagnostics": [], "line": error.get("original_line", error["line"])})["diagnostics"].append(error)
            continue
        if members:
            task_id = members[0] if len(members) == 1 else "decl-" + digest(members)
            kind = declaration_group_kind(occurrences, members)
        else:
            # An import/syntax command has an explicit location and its own
            # assignment. It is not a module-wide declaration repair request.
            location = error.get("original_line", error["line"])
            lengths = index["modules"][module].get("line_lengths", [])
            if type(location) is not int or not 1 <= location <= len(lengths):
                raise ValueError("source-command diagnostic lies outside the sealed original source lines")
            task_id = "command-" + digest([path, location])
            kind = "command"
        active.add(task_id)
        grouped.setdefault(task_id, {"members": members, "module": module, "path": path,
                                    "kind": kind, "diagnostics": [], "line": error.get("original_line", error["line"])})["diagnostics"].append(error)
    owner = {key: task_id for task_id, row in grouped.items() for key in row["members"]}
    for task_id, row in nodes.items():
        for key in row["migration"]["original_ids"]:
            owner.setdefault(key, task_id)
    for task_id, group in grouped.items():
        ids, module, path = group["members"], group["module"], group["path"]
        governed = ids or index["modules"][module]["occurrence_ids"]
        command_obligation = command_by_module.get(module) if not ids else None
        if not governed and not command_obligation:
            raise ValueError("source-command repair has no original declaration obligation; retained for explicit planning")
        obligations = governed or [command_obligation]
        names = [occurrences[key]["display_name"] for key in ids]
        title = ", ".join(names) if names else f"Source command at {path}:{group['line']}"
        if task_id not in nodes:
            nodes[task_id] = {"id": task_id, "task_id": task_id, "title": title,
                "predicted_kind": occurrences[ids[0]]["kind"] if len(ids) == 1 else group["kind"],
                "source_components": [refs["project/" + path]],
                "anchor_ids": ["anchor-" + key for key in obligations],
                "requirement_ids": ["requirement-" + key for key in obligations],
                "informal_statement": ("Migrate the original declaration " + title + "; preserve its original meaning and trust."
                    if ids else f"Repair the source command at {path}:{group['line']} while preserving original declarations."),
                "informal_proof": None, "statement_dependencies": [], "proof_dependencies": [],
                "proposed_formal_statement": None, "proposed_formal_strategy": None,
                "lean_file": path, "lean_decl": names[0] if len(names) == 1 else ""}
        dependencies = set(nodes[task_id].get("dependencies", [])) if task_id in prior else set()
        pending, seen = [dependency for key in ids for dependency in occurrences[key]["dependencies"]], set(ids)
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            if key in owner and owner[key] != task_id:
                dependencies.add(owner[key])
            else:
                pending.extend(occurrences[key]["dependencies"])
        node = nodes[task_id]
        node["proof_dependencies"] = sorted(dependencies)
        node["dependencies"] = sorted(set(node.get("statement_dependencies", [])) | dependencies)
        node["migration"] = {**node.get("migration", {}), "original_ids": ids, "module": module, "path": path, "kind": group["kind"],
            "original_ranges": [occurrences[key].get("range") for key in ids],
            "diagnostic_ids": [error["id"] for error in group["diagnostics"]],
            "diagnostics": deepcopy(group["diagnostics"]), "command_line": group["line"] if not ids else None}
        if not ids:
            line = group["line"]
            node["migration"]["original_ranges"] = [{"start_line": line, "start_column": 0,
                "end_line": line, "end_column": index["modules"][module]["line_lengths"][line - 1]}]
            if command_obligation:
                node["migration"]["command_obligation"] = command_obligation
    # Requirements describe the entire original universe even when a declaration
    # compiles unchanged and has no repair task. Refinement changes ownership only.
    anchors, requirements, arguments = [], [], []
    used_refs = set()
    for key, row in sorted(occurrences.items()):
        ref = refs["project/" + row["path"]]
        used_refs.add(ref)
        anchor = "anchor-" + key
        anchors.append({"id": anchor, "source_ref": ref, "location": json_location(row),
                        "excerpt": row["display_name"]})
        tasks = sorted(task_id for task_id, node in nodes.items() if "requirement-" + key in node["requirement_ids"])
        requirement = "requirement-" + key
        requirements.append({"id": requirement, "statement": "Preserve original " + row["kind"] + " " + row["display_name"]
            + " in " + row["module"] + ", including its behavior and inherited trust boundary.",
            "source_components": [ref], "tasks": tasks, "anchor_ids": [anchor]})
        arguments.append({"requirement_id": requirement, "anchor_ids": [anchor],
                          "outline": "Compare the bumped declaration and explicit refinements against this immutable original occurrence.",
                          "prerequisites": [], "repair_ids": []})
    for key, row in commands.items():
        ref = refs["project/" + row["path"]]
        used_refs.add(ref)
        anchor = "anchor-" + key
        anchors.append({"id": anchor, "source_ref": ref, "location": row["path"],
                        "excerpt": "Original command-only module " + row["module"] + " at source SHA256 " + row["source_sha256"]})
        requirement = "requirement-" + key
        requirements.append({"id": requirement,
            "statement": "Preserve the import and source-command role of original command-only module " + row["module"]
                         + "; it has no original declarations, and repairs require a separately bounded command assignment.",
            "source_components": [ref], "tasks": sorted(task_id for task_id, node in nodes.items()
                if requirement in node["requirement_ids"]), "anchor_ids": [anchor]})
        arguments.append({"requirement_id": requirement, "anchor_ids": [anchor],
            "outline": "Review the original source commands against the selected build and native empty-module evidence; do not invent a declaration.",
            "prerequisites": [], "repair_ids": []})
    references = []
    for ref in source["source_refs"]:
        if ref["ref_id"] not in used_refs:
            key = "reference-" + digest(ref["ref_id"])
            anchors.append({"id": key, "source_ref": ref["ref_id"], "location": ref["path"],
                            "excerpt": "Immutable migration input " + ref["path"]})
            references.append(key)
    return {"version": 1, "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"],
        "chunks": [nodes[key] for key in sorted(nodes)], "compiler_tasks": sorted(active),
        "requirements": requirements, "spec": {"version": 1, "anchors": anchors,
            "scope": {"targets": ["anchor-" + key for key in [*sorted(occurrences), *commands]], "references": references, "excluded": []},
            "prerequisites": [], "arguments": arguments}, "diagnostics_source_sha256": diagnostics["source_sha256"]}


def json_location(row: dict) -> str:
    span = row.get("range")
    return row["path"] + (f":{span['start_line']}:{span['start_column']}" if span else " (generated occurrence)")


_TARGET = re.compile(r"\+?[A-Za-z_][A-Za-z0-9_.-]*(?::[A-Za-z_][A-Za-z0-9_.-]*)?\Z")
_MAX_CHECKS = 32
_MAX_TARGETS = 24


def normalize(commands) -> list[list[str]]:
    """Validate exact argv without shell interpretation or destructive options."""
    if not isinstance(commands, list) or len(commands) > _MAX_CHECKS:
        raise ValueError("project checks must be a bounded list of argv lists")
    result = []
    for argv in commands:
        if (not isinstance(argv, list) or len(argv) < 2 or len(argv) > _MAX_TARGETS + 2
                or any(not isinstance(arg, str) or len(arg) > 200 for arg in argv) or argv[0] != "lake"):
            raise ValueError("project checks must use lake build or lake test")
        if argv[1] == "test":
            if len(argv) != 2: raise ValueError("lake test does not accept additional arguments")
        elif argv[1] == "build":
            if any(not _TARGET.fullmatch(arg) for arg in argv[2:]):
                raise ValueError("lake build targets must be simple target names")
        else:
            raise ValueError("project checks must use lake build or lake test")
        if argv not in result: result.append(list(argv))
    return result


def add_to_state(state: dict, commands, author: str, *, task_id=None, snapshot_id=None) -> list[list[str]]:
    from . import bump_tasks
    requested = normalize(commands)
    if not requested: raise ValueError("at least one project check is required")
    pending = list(state.get("config_requests", {}).values()) + list(state.get("tasks", {}).values())
    if (state.get("config", {}).get("lake_args") or any(
            row.get("status") in {"pending", "scheduled", "running", "submitted", "merging"}
            and row.get("requested_config", {}).get("lake_args") for row in pending)):
        raise ValueError("exact required project checks cannot be combined with configured or pending Lake options")
    existing = normalize(state.get("required_project_checks", []))
    added = [argv for argv in requested if argv not in existing]
    if len(existing) + len(added) > _MAX_CHECKS: raise ValueError("too many required project checks")
    if added:
        state["required_project_checks"] = existing + deepcopy(added)
        state["project_check_revision"] = state.get("project_check_revision", 0) + 1
        bump_tasks._event(state, "project_checks_requested", author, task_id=task_id,
                          snapshot_id=snapshot_id, commands=deepcopy(added),
                          check_revision=state["project_check_revision"])
    return requested
