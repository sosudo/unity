"""Check plan data, source records and file reservations."""

from __future__ import annotations

import hashlib
import json
import re
import stat
import subprocess
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


class PlanValidationError(ValueError):
    """Report the field, the error, and the data for a correction."""

    def __init__(self, path: str, message: str, *, code: str = "invalid_value", **details):
        """Keep the diagnostic data with the error message."""
        super().__init__(f"{path}: {message}")
        self.diagnostic = {"path": path, "code": code, "message": message, **details}


def digest(value: object) -> str:
    """Calculate the SHA-256 hash of the canonical JSON data."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def _text(value, field: str) -> str:
    """Remove outer spaces and reject empty text."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} requires nonempty text")
    return value.strip()


def _rows(value, name: str) -> list:
    """Check that the value is a list."""
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list")
    return value


def _known(values, allowed, field: str) -> None:
    """Reject references that have no matching record."""
    unknown = set(values) - set(allowed)
    if unknown:
        raise ValueError(f"{field} has unknown references: {', '.join(sorted(unknown))}")


def _task_map(tasks) -> dict[str, dict]:
    """Index the tasks by identifier."""
    if isinstance(tasks, dict):
        return tasks
    if not isinstance(tasks, list) or any(not isinstance(task, dict) for task in tasks):
        raise ValueError("tasks must be a task mapping or list")
    result = {_text(task.get("task_id", task.get("id")), "task id"): task for task in tasks}
    if len(result) != len(tasks):
        raise ValueError("tasks have duplicate ids")
    return result


def library_declarations(spec: dict) -> list[str]:
    """List the declarations that the plan requires from libraries."""
    return sorted({row["resolution"]["declaration"] for row in spec["prerequisites"]
                   if row["resolution"]["kind"] == "library"})


def prerequisite_declarations(spec: dict) -> list[str]:
    """List the exact declaration names for the prerequisite checks."""
    return sorted({row["resolution"]["declaration"] for row in spec["prerequisites"]
                   if row["resolution"]["kind"] == "declaration"})


def informal_interpretation_hash(task: dict) -> str:
    """Hash the statement, proof, dependencies, and evidence references."""
    return digest({key: task.get(key) for key in (
        "informal_statement", "informal_proof", "statement_dependencies", "proof_dependencies",
        "source_components", "anchor_ids", "requirement_ids",
    )})


def task_spec_hash(task: dict, requirements: list[dict], spec: dict, contract: dict) -> str:
    """Hash the data that determines the meaning of one task."""
    task_id = task.get("task_id", task.get("id"))
    if contract.get("version") == 3:
        bindings = contract.get("bindings", {}).get(task_id, [])
        return digest({"interpretation": informal_interpretation_hash(task),
                       "outputs": {row["declaration"]: contract["targets"][row["declaration"]]["fingerprint"]
                                   for row in bindings},
                       "source": contract["solution_sha256"], "environment": contract["environment"]})
    rows = [row for row in requirements if task_id in row["tasks"]]
    ids = {row["id"] for row in rows}
    arguments = [row for row in spec["arguments"] if row["requirement_id"] in ids]
    prereq_ids = {key for row in arguments for key in row["prerequisites"]}
    prerequisites = [row for row in spec["prerequisites"]
                     if row["id"] in prereq_ids or task_id in row["needed_by"]]
    anchor_ids = {key for row in [*rows, *arguments, *prerequisites] for key in row["anchor_ids"]}
    global_ids = set(spec["scope"]["references"]) | {
        key for row in spec["scope"]["excluded"] for key in row["anchor_ids"]
    }
    externals = {row["resolution"]["declaration"] for row in prerequisites if row["resolution"]["kind"] == "library"}
    return digest({
        "version": 1, "task": {"id": task_id, "lean_decl": task["lean_decl"],
            "lean_file": task["lean_file"], "dependencies": sorted(task.get("dependencies", [])),
            "source_components": sorted(task.get("source_components", [])),
            "title": task.get("title") or task_id,
            "description": task.get("description") or task.get("summary") or ""},
        "requirements": rows, "arguments": arguments, "prerequisites": prerequisites,
        "anchors": [row for row in spec["anchors"] if row["id"] in anchor_ids | global_ids],
        "scope": {"targets": sorted(set(spec["scope"]["targets"]).intersection(anchor_ids)),
                  "references": spec["scope"]["references"], "excluded": spec["scope"]["excluded"]},
        "target": contract["targets"][task["lean_decl"]],
        "external_declarations": {key: contract.get("external_declarations", {}).get(key) for key in sorted(externals)},
        "solution_sha256": contract["solution_sha256"], "environment": contract["environment"],
    })


@dataclass(frozen=True)
class SpecValidator:
    """Apply the rules for one pipeline and use its error type."""

    pipeline: str
    error: type[PlanValidationError]
    allow_empty_tasks: bool = False

    def _refs(self, value, field: str, *, nonempty: bool = True) -> list[str]:
        """Check the references and return them in sorted order."""
        if not isinstance(value, list) or (nonempty and not value):
            raise self.error(field, f"requires {'a nonempty' if nonempty else 'a'} list",
                             expected="nonempty list" if nonempty else "list", actual=value)
        if any(not isinstance(item, str) or not item.strip() or item != item.strip() for item in value):
            raise ValueError(f"{field} has invalid references")
        if len(value) != len(set(value)):
            raise ValueError(f"{field} has duplicate references")
        return sorted(value)

    def _object(self, value, fields: set[str], name: str) -> dict:
        """Check that the object has exactly the specified fields."""
        if not isinstance(value, dict) or set(value) != fields:
            actual = set(value) if isinstance(value, dict) else set()
            details = {"missing": sorted(fields - actual), "unexpected": sorted(actual - fields)}
            if "prerequisites[" in name and "issue_id" in actual - fields:
                details["hint"] = "Place issue_id inside resolution: {kind: unresolved, issue_id: ...}."
            raise self.error(name, f"requires exactly: {', '.join(sorted(fields))}",
                             code="invalid_fields", **details)
        return value

    def normalize_requirements(self, requirements, tasks, source_refs) -> list[dict]:
        """Check the source and task references for each requirement."""
        tasks = _task_map(tasks)
        if not isinstance(requirements, list) or not requirements:
            raise ValueError("formalization requires a nonempty requirements ledger")
        result, seen = [], set()
        for row in requirements:
            path = f"requirements[{row.get('id', '?')}]" if isinstance(row, dict) else "requirements"
            self._object(row, {"id", "statement", "source_components", "tasks", "anchor_ids"}, path)
            identifier = _text(row["id"], "requirement id")
            if identifier in seen:
                raise ValueError("requirements have duplicate ids")
            seen.add(identifier)
            sources = self._refs(row["source_components"], "requirement source_components")
            # A migration can require review of a declaration that needs no repair.
            task_ids = self._refs(row["tasks"], "requirement tasks", nonempty=not self.allow_empty_tasks)
            anchors = self._refs(row["anchor_ids"], "requirement anchor_ids")
            _known(sources, source_refs, "requirement source_components")
            _known(task_ids, tasks, "requirement tasks")
            covered = {ref for task_id in task_ids for ref in self._refs(
                tasks[task_id].get("source_components"), f"chunks[{task_id}].source_components")}
            if task_ids and set(sources) - covered:
                raise ValueError(f"requirement {identifier} sources are not covered by its tasks")
            result.append({"id": identifier, "statement": _text(row["statement"], "requirement statement"),
                           "source_components": sources, "tasks": task_ids, "anchor_ids": anchors})
        return sorted(result, key=lambda row: row["id"])

    def normalize_spec(self, value, *, source, requirements, tasks, allow_unresolved: bool = False) -> dict:
        """Check that the evidence covers the requirements and the specified scope."""
        self._object(value, {"version", "anchors", "scope", "prerequisites", "arguments"}, "spec")
        if type(value["version"]) is not int or value["version"] != 1:
            raise ValueError(f"unsupported {self.pipeline} spec version; re-chunk with source evidence")
        tasks = _task_map(tasks)
        refs = {row["ref_id"] for row in source.get("source_refs", [])}
        if not refs:
            raise ValueError("spec requires the immutable supplied-source references")
        requirements = self.normalize_requirements(requirements, tasks, refs)
        ledger = {row["id"]: row for row in requirements}
        anchors = {}
        for row in _rows(value["anchors"], "anchors"):
            self._object(row, {"id", "source_ref", "location", "excerpt"},
                         f"spec.anchors[{row.get('id', '?')}]" if isinstance(row, dict) else "spec.anchors")
            item = {key: _text(row[key], f"anchor {key}") for key in row}
            if item["id"] in anchors:
                raise ValueError("anchors have duplicate ids")
            _known([item["source_ref"]], refs, "anchor source_ref")
            anchors[item["id"]] = item
        requirement_anchors = set()
        for row in requirements:
            _known(row["anchor_ids"], anchors, "requirement anchor_ids")
            if {anchors[key]["source_ref"] for key in row["anchor_ids"]} != set(row["source_components"]):
                raise self.error(f"requirements[{row['id']}].anchor_ids",
                    f"requirement {row['id']} anchors do not match its source components; "
                    f"anchor sources={sorted({anchors[key]['source_ref'] for key in row['anchor_ids']})}; "
                    f"source_components={sorted(row['source_components'])}")
            requirement_anchors.update(row["anchor_ids"])
        scope = self._object(value["scope"], {"targets", "references", "excluded"}, "scope")
        targets = self._refs(scope["targets"], "scope targets")
        _known(targets, anchors, "scope targets")
        if set(targets) - requirement_anchors:
            raise ValueError("every scope target anchor must be covered by a requirement")
        if any(not set(row["anchor_ids"]).intersection(targets) for row in requirements):
            raise ValueError("every requirement must map at least one scope target anchor")
        references = self._refs(scope["references"], "scope references", nonempty=False)
        _known(references, anchors, "scope references")
        exclusions, excluded = [], set()
        for row in _rows(scope["excluded"], "scope excluded"):
            self._object(row, {"anchor_ids", "reason"}, "scope exclusion")
            ids = self._refs(row["anchor_ids"], "excluded anchor_ids")
            _known(ids, anchors, "excluded anchor_ids")
            if excluded.intersection(ids):
                raise ValueError("scope exclusions duplicate anchors")
            excluded.update(ids)
            exclusions.append({"anchor_ids": ids, "reason": _text(row["reason"], "exclusion reason")})
        if set(targets).intersection(references) or excluded.intersection(set(targets) | set(references)):
            raise ValueError("scope target/reference/excluded anchors must be disjoint")
        if requirement_anchors - set(targets) - set(references):
            raise ValueError("requirement anchors must be in scope targets or references")
        if set(targets) | set(references) | excluded != set(anchors):
            raise ValueError("scope must account for every declared source anchor")
        if {row["source_ref"] for row in anchors.values()} != refs:
            raise ValueError("scope anchors must account for every supplied document")
        prerequisites = {}
        for row in _rows(value["prerequisites"], "prerequisites"):
            path = f"spec.prerequisites[{row.get('id', '?')}]" if isinstance(row, dict) else "spec.prerequisites"
            self._object(row, {"id", "statement", "anchor_ids", "needed_by", "resolution"}, path)
            identifier = _text(row["id"], "prerequisite id")
            if identifier in prerequisites:
                raise ValueError("prerequisites have duplicate ids")
            ids = self._refs(row["anchor_ids"], "prerequisite anchor_ids")
            _known(ids, anchors, "prerequisite anchor_ids")
            _known(ids, set(targets) | set(references), "prerequisite in-scope/reference anchors")
            needed = self._refs(row["needed_by"], "prerequisite needed_by")
            _known(needed, tasks, "prerequisite needed_by")
            resolution = row["resolution"]
            kind = resolution.get("kind") if isinstance(resolution, dict) else None
            field = ({"library": "declaration", "declaration": "declaration", "argument": "rationale",
                      "task": "task_id", "unresolved": "issue_id"}.get(kind)
                     if isinstance(kind, str) else None)
            if field is None:
                raise ValueError("prerequisite resolution must be library, task, or unresolved, "
                                 "or use declaration/argument evidence")
            if kind == "unresolved" and allow_unresolved and set(resolution) == {"kind"}:
                resolution = {"kind": kind}
            else:
                self._object(resolution, {"kind", field}, path + ".resolution")
                resolution = {"kind": kind, field: _text(resolution[field], f"prerequisite {field}")}
            if kind == "task":
                _known([resolution[field]], tasks, "prerequisite task")
                for task_id in needed:
                    task = tasks[task_id]
                    dependencies = (set(self._refs(task.get("statement_dependencies", []),
                                                   f"chunks[{task_id}].statement_dependencies", nonempty=False))
                                    | set(self._refs(task.get("proof_dependencies", task.get("dependencies", [])),
                                                     f"chunks[{task_id}].proof_dependencies", nonempty=False)))
                    if resolution[field] == task_id or resolution[field] not in dependencies:
                        raise ValueError("task prerequisite requires a direct consumer dependency edge")
            if kind == "unresolved" and not allow_unresolved:
                raise ValueError("unresolved prerequisite needs exploration or a source repair before freezing")
            prerequisites[identifier] = {"id": identifier, "statement": _text(row["statement"], "prerequisite statement"),
                                         "anchor_ids": ids, "needed_by": needed, "resolution": resolution}
        arguments, used_prerequisites = {}, set()
        for row in _rows(value["arguments"], "arguments"):
            self._object(row, {"requirement_id", "anchor_ids", "outline", "prerequisites", "repair_ids"}, "argument mapping")
            identifier = _text(row["requirement_id"], "argument requirement_id")
            _known([identifier], ledger, "argument requirement_id")
            if identifier in arguments:
                raise ValueError("arguments have duplicate requirement mappings")
            ids = self._refs(row["anchor_ids"], "argument anchor_ids")
            _known(ids, ledger[identifier]["anchor_ids"], "argument anchor_ids")
            prereqs = self._refs(row["prerequisites"], "argument prerequisites", nonempty=False)
            _known(prereqs, prerequisites, "argument prerequisites")
            for prerequisite in prereqs:
                if not set(prerequisites[prerequisite]["needed_by"]).intersection(ledger[identifier]["tasks"]):
                    raise ValueError("argument prerequisite is unrelated to its implementing tasks")
            used_prerequisites.update(prereqs)
            arguments[identifier] = {"requirement_id": identifier, "anchor_ids": ids,
                                     "outline": _text(row["outline"], "argument outline"), "prerequisites": prereqs,
                                     "repair_ids": self._refs(row["repair_ids"], "argument repair_ids", nonempty=False)}
        if set(arguments) != set(ledger):
            raise ValueError("arguments must exactly cover the requirements ledger")
        if used_prerequisites != set(prerequisites):
            raise ValueError("every prerequisite must be used by an argument mapping")
        return {"version": 1, "anchors": [anchors[key] for key in sorted(anchors)],
                "scope": {"targets": targets, "references": references,
                          "excluded": sorted(exclusions, key=lambda row: row["anchor_ids"])},
                "prerequisites": [prerequisites[key] for key in sorted(prerequisites)],
                "arguments": [arguments[key] for key in sorted(arguments)]}

    def normalize_outputs(self, value) -> list[dict]:
        """Check each output name and file path. The kernel checks that the declaration exists."""
        from pathlib import PurePosixPath

        result, seen = [], set()
        for row in _rows(value, "outputs"):
            self._object(row, {"declaration", "file"}, "output")
            name = _text(row["declaration"], "output declaration")
            path = _text(row["file"], "output file")
            parsed = PurePosixPath(path)
            if (parsed.is_absolute() or ".." in parsed.parts or "\\" in path
                    or parsed.suffix != ".lean" or str(parsed) != path):
                raise ValueError("output file must be a normalized project-relative Lean path")
            if name in seen:
                raise ValueError("outputs have duplicate declarations")
            seen.add(name)
            result.append({"declaration": name, "file": path})
        return sorted(result, key=lambda row: row["declaration"])

    def normalize_informal_nodes(self, chunks, requirements, spec, source) -> dict[str, dict]:
        """Check the source references and the dependencies between tasks."""
        rows = _task_map(chunks)
        if not rows and not (self.allow_empty_tasks and source.get("migration")):
            raise ValueError("informal DAG contains no chunks")
        refs = {row["ref_id"] for row in source.get("source_refs", [])}
        anchors = {row["id"]: row for row in spec["anchors"]}
        ledger = {row["id"]: row for row in requirements}
        result = {}
        for identifier, row in rows.items():
            sources = self._refs(row.get("source_components"), "node source_components")
            _known(sources, refs, "node source_components")
            reqs = self._refs(row.get("requirement_ids", [key for key, req in ledger.items()
                                                        if identifier in req["tasks"]]),
                              f"chunks[{identifier}].requirement_ids")
            _known(reqs, ledger, "node requirement_ids")
            if set(reqs) != {key for key, req in ledger.items() if identifier in req["tasks"]}:
                raise self.error(f"chunks[{identifier}].requirement_ids",
                    "node requirement_ids must match the requirements ledger",
                    expected=sorted(key for key, req in ledger.items() if identifier in req["tasks"]),
                    actual=reqs)
            ids = self._refs(row.get("anchor_ids", sorted({key for req in reqs for key in ledger[req]["anchor_ids"]
                                                           if anchors[key]["source_ref"] in sources})), "node anchor_ids")
            _known(ids, anchors, "node anchor_ids")
            if {anchors[key]["source_ref"] for key in ids} != set(sources):
                raise self.error(f"chunks[{identifier}].anchor_ids",
                    f"node anchors do not match its source components for {identifier}",
                    expected=sorted(sources), actual=sorted({anchors[key]["source_ref"] for key in ids}))
            statement_deps = self._refs(row.get("statement_dependencies", []), "statement_dependencies", nonempty=False)
            proof_deps = self._refs(row.get("proof_dependencies", row.get("dependencies", [])), "proof_dependencies", nonempty=False)
            dependencies = sorted(set(statement_deps) | set(proof_deps))
            _known(dependencies, rows, "node dependencies")
            if identifier in dependencies:
                raise ValueError("informal DAG contains a self dependency")
            proof = row.get("informal_proof")
            if proof is not None and not isinstance(proof, str):
                raise ValueError("informal_proof must be text or null when no source proof is supplied")
            proposed = {}
            for key in ("proposed_formal_statement", "proposed_formal_strategy"):
                value = row.get(key)
                if value is not None and not isinstance(value, str):
                    raise ValueError(f"{key} must be text or null")
                proposed[key] = value.strip() if isinstance(value, str) else None
            result[identifier] = {
                "id": identifier, "task_id": identifier,
                "title": _text(row.get("title", identifier), "node title"),
                "predicted_kind": _text(row.get("predicted_kind", "theorem"), "predicted_kind"),
                "source_components": sources, "anchor_ids": ids, "requirement_ids": reqs,
                "informal_statement": _text(row.get("informal_statement"), "informal_statement"),
                "informal_proof": proof.strip() if isinstance(proof, str) else None,
                "statement_dependencies": statement_deps, "proof_dependencies": proof_deps,
                "dependencies": dependencies, **proposed,
            }
        remaining = set(result)
        while remaining:
            ready = {key for key in remaining if not set(result[key]["dependencies"]) & remaining}
            if not ready:
                raise ValueError("informal DAG contains a dependency cycle")
            remaining -= ready
        return result


def normalize_paths(paths: list[str]) -> list[str]:
    """Check the project paths. Remove duplicates and sort the result."""
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        raise ValueError("paths must be a list of project-relative filenames")
    result = []
    for path in paths:
        parsed = PurePosixPath(path)
        if (not path or parsed.is_absolute() or ".." in parsed.parts or "\\" in path
                or str(parsed) != path or path == "." or "\0" in path
                or parsed.parts[0] in {".git", ".unity", ".lake", ".worktrees"}):
            raise ValueError(f"not a candidate source path: {path!r}")
        result.append(path)
    return sorted(set(result))


def normalize_cleanup(value: list[dict] | None) -> list[dict]:
    """Check the replacement candidate for each obsolete file."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("obsolete_files must be a list")
    result, seen = [], set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {"path", "replacement_candidate_id"}:
            raise ValueError("obsolete_files requires path and replacement_candidate_id")
        path = normalize_paths([row["path"]])[0]
        replacement = row["replacement_candidate_id"]
        if not isinstance(replacement, str) or not replacement.strip() or path in seen:
            raise ValueError("obsolete_files requires distinct paths and a replacement candidate")
        seen.add(path)
        result.append({"path": path, "replacement_candidate_id": replacement})
    return sorted(result, key=lambda row: row["path"])


def immutable_git_paths(root: Path, base_sha: str, commit_sha: str) -> dict:
    """Get the changed and deleted paths from Git. Check both paths of each renamed file."""
    def read(*extra):
        """Get the paths that match the Git options."""
        result = subprocess.run(
            ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
             "--name-only", "-z", *extra, base_sha, commit_sha, "--"],
            cwd=root, capture_output=True, text=True,
        )
        if result.returncode:
            raise ValueError(result.stderr.strip() or "could not inspect candidate paths")
        return normalize_paths([path for path in result.stdout.split("\0") if path])
    return {"changed_paths": read(), "deleted_paths": read("--diff-filter=D")}


def checked_inventory(artifacts_dir: Path, verification: dict) -> list[dict]:
    """Read the declarations from the verified inventory. Return an empty list if the check fails."""
    from .. import artifacts

    reference = verification.get("inventory_artifact") or {}
    try:
        payload = artifacts.artifact_bytes(artifacts_dir, reference["artifact_id"])
        if hashlib.sha256(payload).hexdigest() != reference["sha256"]:
            return []
        inventory = json.loads(payload).get("project_declarations", [])
        if not isinstance(inventory, list) or any(
            not isinstance(row, dict)
            or any(not isinstance(row.get(key), str) for key in ("name", "module", "kind"))
            for row in inventory
        ):
            return []
        return inventory
    except (KeyError, TypeError, ValueError, OSError, AttributeError):
        return []  # Unavailable evidence cannot establish a missing declaration.


def reservations(state: dict) -> dict:
    """Read the file reservations. Use the task history if a reservation is missing."""
    def successors(task_id):
        """Find the current tasks that replaced a retired task."""
        pending, seen, current = [task_id], set(), set()
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            if key in state.get("formal_tasks", {}):
                current.add(key)
            else:
                pending.extend(state.get("retired_tasks", {}).get(key, {}).get("replaced_by", []))
        return current

    result = deepcopy(state.get("file_reservations", {}))
    persisted = set(result)
    for task_id, task in {**state.get("retired_tasks", {}), **state.get("formal_tasks", {})}.items():
        outputs = list(task.get("outputs", []))
        for history in task.get("history", []):
            outputs.extend(history.get("outputs", []))
        for output in outputs:
            path = output["file"]
            if path in persisted:
                continue
            row = result.setdefault(path, {"owner_task": task_id, "shared_with": []})
            if task_id != row["owner_task"] and task_id not in row["shared_with"]:
                row["shared_with"].append(task_id)
    for row in result.values():
        owner = row["owner_task"]
        descendants = successors(owner)
        shared = {key for task_id in row["shared_with"] for key in successors(task_id)}
        if owner in state.get("retired_tasks", {}) and descendants:
            # Explicit DAG replacement, not a new claim, transfers the file.
            # One deterministic owner can authorize further collaboration.
            row["owner_task"] = min(descendants)
            row["inherited_from"] = sorted(set(row.get("inherited_from", [])) | {owner})
            shared.update(descendants)
        row["shared_with"] = sorted(shared - {row["owner_task"]})
    return result


def _baseline(state: dict, scope) -> dict | None:
    """Get the project baseline only for pipelines that check the project scope."""
    if scope is None:
        return None
    return ((state.get("formalization", {}).get("contract") or {}).get("project_baseline")
            or state.get("project_baseline"))


def reserve_files(runtime, scope, forum_dir: Path, author: str, task_id: str, paths: list[str],
                  *, share_with: list[str] | None = None) -> dict:
    """Reserve files for the task. Only the owner can give access to other tasks."""
    paths = normalize_paths(paths)
    if not isinstance(share_with or [], list) or any(not isinstance(key, str) for key in share_with or []):
        raise ValueError("share_with must be a list of task IDs")
    share_with = sorted(set(share_with or []) - {task_id})
    with runtime.transaction(forum_dir) as state:
        baseline = _baseline(state, scope)
        if baseline is not None:
            scope.require_writable_paths(baseline, paths)
        if (state.get("phase") != "formalizing" or task_id not in state["formal_tasks"]
                or not any(row.get("target") == task_id and row.get("status") in {"claimed", "succeeded"}
                           and runtime.strategy_is_current(state, row) and runtime.participates(row, author)
                           for row in state["strategies"].values())):
            raise ValueError("reserve_files requires a current claimed or successful task strategy")
        if set(share_with) - state["formal_tasks"].keys():
            raise ValueError("sharing requires current task IDs")
        rows = reservations(state)
        for path in paths:
            existing = rows.get(path)
            if existing and (task_id not in {existing["owner_task"], *existing["shared_with"]}
                             or (share_with and existing["owner_task"] != task_id)):
                return {"status": "conflict", "path": path, **existing,
                        "next_action": "Use a separate file or ask its owner task to grant sharing. Private work is preserved."}
        for path in paths:
            row = rows.setdefault(path, {"owner_task": task_id, "shared_with": []})
            row["shared_with"] = sorted(set(row["shared_with"]) | set(share_with))
        if rows != state.get("file_reservations", {}):
            state["file_reservations"] = rows
            runtime._event(state, "files_reserved", task_id=task_id, author=author,
                           paths=paths, share_with=share_with)
        return {"status": "reserved", "files": {path: rows[path] for path in paths}}


def validate_candidate_files(runtime, scope, pipeline: str, state: dict, candidate: dict,
                             *, changed_paths: list[str] | None = None,
                             deleted_paths: list[str] | None = None) -> list[dict]:
    """Check file ownership and the evidence for each deletion."""
    changed = normalize_paths(changed_paths if changed_paths is not None else candidate.get("changed_paths", []))
    deleted = normalize_paths(deleted_paths if deleted_paths is not None else candidate.get("deleted_paths", []))
    cleanup = normalize_cleanup(candidate.get("obsolete_files"))
    task_id, rows, blockers = candidate["task_id"], reservations(state), []

    def reject(code, message, path):
        """Record the reason that the file cannot be accepted."""
        blockers.append({"code": code, "message": message, "path": path,
                         "task_ids": [task_id], "deterministic": code != "file_owned_by_other_task",
                         "required_action": "Coordinate file ownership or correct explicit cleanup evidence; preserve private work."})

    baseline = _baseline(state, scope)
    if baseline is not None:
        for path in sorted(set(changed) | set(deleted) | {row["file"] for row in candidate.get("outputs", [])}):
            try:
                scope.require_writable_paths(baseline, [path])
            except ValueError as exc:
                reject("project_scope_violation", str(exc), path)
        # Check immutable Git path metadata BEFORE apply/layout/build. In
        # particular lakefile.lean is executable configuration, not a proof.
        config = set((baseline.get("environment") or {}).get("config", {}))
        for path in changed:
            if Path(path).suffix != ".lean" or path in config or Path(path).name == "lakefile.lean":
                reject("project_configuration_change", f"{pipeline} cannot change project configuration or non-Lean inputs: " + path, path)
        for path in deleted:
            if path in baseline.get("files", {}):
                reject("original_project_file_deleted", f"{pipeline} cannot delete an original project input: " + path, path)

    cleaned = {row["path"]: row for row in cleanup}
    protected = {output["file"] for outputs in (state.get("formalization", {}).get("contract") or {}).get("bindings", {}).values()
                 for output in outputs}
    for path in deleted:
        if rows.get(path, {}).get("inherited_from") and path not in cleaned:
            reject("cleanup_evidence_required",
                   f"Inherited scaffold {path} needs explicit obsolete_files replacement evidence before deletion.", path)
    for path, row in cleaned.items():
        replacement = state.get("formal_candidates", {}).get(row["replacement_candidate_id"], {})
        owner = state.get("formal_tasks", {}).get(replacement.get("task_id"), {})
        if (replacement.get("status") != "merged" or replacement.get("stage") != "complete"
                or owner.get("status") != "complete" or owner.get("accepted_candidate") != row["replacement_candidate_id"]
                or not runtime.candidate_is_current(state, replacement)
                or replacement.get("verification", {}).get("status") != "passed"):
            reject("cleanup_replacement_unaccepted", f"Replacement for {path} is not a current verified complete candidate.", path)
        if path not in deleted:
            reject("cleanup_not_deleted", f"Explicit obsolete file {path} is not deleted in the candidate diff.", path)
        if path in protected:
            reject("cleanup_protected_output", f"Cannot delete {path}: it still contains an adopted output.", path)
    for path in sorted(set(changed) | {row["file"] for row in candidate.get("outputs", [])}):
        owner = rows.get(path)
        if not owner or task_id in {owner["owner_task"], *owner["shared_with"]}:
            continue
        retired = state.get("retired_tasks", {}).get(owner["owner_task"], {})
        if path in cleaned and task_id in retired.get("replaced_by", []):
            continue  # Its accepted replacement and protected outputs were checked above.
        reject("file_owned_by_other_task", f"{path} belongs to task {owner['owner_task']}; task {task_id} must coordinate sharing.", path)
    return blockers


def record_candidate_reservations(state: dict, candidate: dict) -> None:
    """Assign unclaimed files to the task that supplied the candidate."""
    rows = reservations(state)
    for path in set(candidate.get("changed_paths", [])) | {row["file"] for row in candidate.get("outputs", [])}:
        rows.setdefault(path, {"owner_task": candidate["task_id"], "shared_with": []})
    state["file_reservations"] = rows


def inventory_blockers(outputs: list[dict], inventory: list[dict]) -> list[dict]:
    """List missing targets. Leave quoted and root names for the Lean name parser."""
    names = {row["name"] for row in inventory}
    return [{"code": "target_not_found", "deterministic": True,
             "message": f"Target {row['declaration']} is absent from the unchanged checked environment.",
             "required_action": "Use the exact declaration name from the checked inventory.",
             "declaration": row["declaration"]}
            for row in outputs if row["declaration"] not in names
            and not any(mark in row["declaration"] for mark in ("«", "»", "_root_."))]


def store_bytes(
    hooks,
    artifacts_dir: Path,
    payload: bytes,
    *,
    kind: str,
    producer: str = "",
    source: str = "",
    metadata: dict | None = None,
) -> dict:
    """Save the supplied bytes as an immutable artifact. Return the artifact record."""
    if not isinstance(payload, bytes):
        raise TypeError("artifact payload must be bytes")
    kind = re.sub(r"\s+", "_", kind.strip().casefold())
    if not kind:
        raise ValueError("artifact kind must be non-empty")
    digest = hashlib.sha256(payload).hexdigest()
    artifact_id = "artifact-" + uuid.uuid4().hex[:12]
    record = {
        "artifact_id": artifact_id, "sha256": digest, "kind": kind,
        "producer": producer.strip(), "source": source.strip(),
        "bytes": len(payload), "lines": len(payload.decode("utf-8", errors="replace").splitlines()),
        "created_at": time.time(), "metadata": metadata or {},
    }
    encoded = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with hooks.artifacts._store_lock(artifacts_dir):
        blob = hooks.artifacts._blob_path(artifacts_dir, digest)
        if not blob.exists():
            hooks.artifacts._atomic_write(blob, payload)
        hooks.artifacts._atomic_write(hooks.artifacts._record_path(artifacts_dir, artifact_id), encoded)
    return record


def _source_files(paths) -> list[Path]:
    """List the input files in path order. Reject symbolic links and empty input."""
    root = paths.unity / "source"
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Add source documents first with `unity source add <file-or-folder>`")
    files = []
    for path in sorted(root.rglob("*")):
        # Do not snapshot arbitrary external files through source symlinks.
        if path.is_symlink():
            raise ValueError(f"source symlinks are not supported: {path.relative_to(root)}")
        if path.is_file() and path.name != ".DS_Store":
            files.append(path)
    if not files or not any(path.stat().st_size for path in files):
        raise ValueError("Add nonempty source documents with `unity source add <file-or-folder>`")
    return files


def _source_stamp(paths) -> dict | None:
    """Collect file details for one poll. Use a full check if any entry is uncertain."""
    root = paths.unity / "source"
    pending = [root, paths.unity_md]
    files = {}
    try:
        while pending:
            path = pending.pop()
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode) and path != paths.unity_md:
                pending.extend(path.iterdir())
            elif not stat.S_ISREG(info.st_mode) or path == root:
                return None
            files[path] = (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                           info.st_mtime_ns, info.st_ctime_ns)
    except OSError:
        return None
    return files


class IdleSourceMonitor:
    """Combine changes between worker polls. Read all bytes at least once each second."""

    def __init__(self):
        """Start each round without data from the previous round."""
        self.previous = None
        self.deadline = 0.0

    def check(self, paths, state, require, *, idle: bool) -> None:
        """Use file details only while the workers and the saved state stay the same."""
        # Each Forum transaction increments the revision when it changes the state.
        stamp = _source_stamp(paths) if idle and type(state.get("revision")) is int else None
        current = (state.get("run_id"), state.get("revision"), state.get("problem_sha256"),
                   (state.get("input_source") or {}).get("sha256"), stamp)
        now = time.monotonic()
        if stamp is not None and now < self.deadline and current == self.previous:
            return
        self.previous = None
        require(paths, state)
        # Discard the record if the input changed during the read.
        if stamp is not None and stamp == _source_stamp(paths):
            self.previous = current
            self.deadline = now + 1.0


def _digest(files: dict[str, str]) -> str:
    """Return the SHA-256 hash of the file map in key order."""
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def snapshot_sources(hooks, pipeline, paths) -> dict:
    """Record a byte-preserving document bundle without changing the source tree."""
    refs = []
    files = {}
    for path in hooks._source_files(paths):
        relative = path.relative_to(paths.unity / "source").as_posix()
        record = hooks.store_bytes(
            paths.artifacts, path.read_bytes(), kind=f'{pipeline}_source',
            producer="Unity", source=f".unity/source/{relative}",
        )
        files[relative] = record["sha256"]
        refs.append({
            "ref_id": f"source:{relative}", "kind": "supplied_file",
            "path": f".unity/source/{relative}", "sha256": record["sha256"],
            "artifact_id": record["artifact_id"], "bytes": record["bytes"],
        })
    sha256 = _digest(files)
    if hooks.source_digest(paths) != sha256:
        raise ValueError("source documents changed while taking the input snapshot; retry")
    return {"kind": "supplied_sources", "candidate_id": f"source-{sha256}",
            "sha256": sha256, "source_refs": refs}


def scope_bytes(paths) -> bytes:
    """Read the instructions. Exclude the section with the exact heading `## State` outside a code
    block.
    """
    lines = paths.unity_md.read_bytes().splitlines(keepends=True)
    kept, in_state, fence = [], False, None
    for line in lines:
        text = line.decode("utf-8", errors="strict").rstrip("\r\n")
        match = re.match(r"^ {0,3}(`{3,}|~{3,})", text)
        if match:
            marker = match.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
        if fence is None and re.fullmatch(r"## State\s*", text):
            in_state = True
            continue
        if fence is None and re.match(r"^#{1,2} ", text):
            in_state = False
        if not in_state:
            kept.append(line)
    return b"".join(kept)


def require_source_matches(hooks, pipeline, paths, state: dict) -> None:
    """Input edits need a fresh run, not more attempts at an obsolete source."""
    try:
        scope = scope_bytes(paths)
    except OSError as exc:
        raise ValueError(f'{pipeline} requires the original UNITY.md scope') from exc
    if (not hooks.source_matches(paths, state)
            or hashlib.sha256(scope).hexdigest() != state.get("problem_sha256")):
        raise ValueError(f'{pipeline} sources or immutable UNITY.md scope changed; preserve this run and use a separate project copy for the new scope')


class Spec:
    """Check task specifications and file reservations."""

    _known = staticmethod(_known)
    _rows = staticmethod(_rows)
    _task_map = staticmethod(_task_map)
    _text = staticmethod(_text)
    checked_inventory = staticmethod(checked_inventory)
    digest = staticmethod(digest)
    immutable_git_paths = staticmethod(immutable_git_paths)
    informal_interpretation_hash = staticmethod(informal_interpretation_hash)
    inventory_blockers = staticmethod(inventory_blockers)
    library_declarations = staticmethod(library_declarations)
    normalize_cleanup = staticmethod(normalize_cleanup)
    normalize_paths = staticmethod(normalize_paths)
    prerequisite_declarations = staticmethod(prerequisite_declarations)
    record_candidate_reservations = staticmethod(record_candidate_reservations)
    reservations = staticmethod(reservations)
    task_spec_hash = staticmethod(task_spec_hash)
    store_bytes = store_bytes

    def source_digest(self, paths) -> str:
        """Hash paths and exact bytes, detecting additions, removals and renames too."""
        return self._digest({
            path.relative_to(paths.unity / "source").as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in self._source_files(paths)
        })

    def snapshot_sources(self, paths) -> dict:
        """Record a byte-preserving document bundle without changing the source tree."""
        return snapshot_sources(self, self.PIPELINE, paths)

    def source_matches(self, paths, state: dict) -> bool:
        """Check the current input bytes against the source bound to this run."""
        try:
            return self.source_digest(paths) == (state.get("input_source") or {}).get("sha256")
        except (OSError, ValueError):
            return False

    scope = None

    def reserve_files(self, forum_dir: Path, author: str, task_id: str, paths: list[str],
                      *, share_with: list[str] | None = None) -> dict:
        """Reserve the files for the selected task."""
        return self.spec.reserve_files(
            self.state, self.scope, forum_dir, author, task_id, paths, share_with=share_with,
        )

    def validate_candidate_files(self, state: dict, candidate: dict, *, changed_paths: list[str] | None = None,
                                 deleted_paths: list[str] | None = None) -> list[dict]:
        """Check the files that the candidate changes or deletes."""
        return self.spec.validate_candidate_files(
            self.state, self.scope, self.PIPELINE.title(), state, candidate,
            changed_paths=changed_paths, deleted_paths=deleted_paths,
        )
