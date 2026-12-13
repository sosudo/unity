"""Check the links between source documents, tasks, and formal declarations."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass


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
