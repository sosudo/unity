"""Check one proposed proof against the target declaration at a fixed Git revision."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import blueprint
from .core import contract


_DECL_HEAD_RE = re.compile(
    r"\b(?:theorem|lemma|def|abbrev|opaque|axiom)\s+[A-Za-z0-9_.'₀-₉]+\s*(.*)",
    re.DOTALL,
)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest() if value else ""


def _statement_payload(statement: str) -> str:
    """Normalize a source declaration head while allowing axiom -> theorem conversion."""
    normalized = re.sub(r"\s+", " ", statement.strip())
    match = _DECL_HEAD_RE.search(normalized)
    return (match.group(1) if match else normalized).strip()


def _source_declaration(project_root: Path, declaration: dict) -> dict | None:
    expected_file = declaration.get("file", "")
    short_name = str(declaration.get("title") or declaration.get("decl") or "").rsplit(".", 1)[-1]
    matches = []
    for file, rows, bodies in blueprint.scan_blueprint(project_root):
        if expected_file and file != expected_file:
            continue
        for row in rows:
            if row["name"] == short_name or declaration.get("decl", "").endswith("." + row["name"]):
                matches.append({**row, "file": file, "body": bodies[row["name"]]})
    if len(matches) != 1:
        return None
    row = matches[0]
    row["statement"] = blueprint._signature(row["body"])
    return row


def _kernel_declaration(kernel: dict, declaration: dict) -> tuple[str, dict] | None:
    decl = declaration.get("decl", "")
    contract = declaration.get("type_contract")
    frozen_module = contract.get("module") if isinstance(contract, dict) else None
    source_file = declaration.get("file", "")
    source_module = ""
    if source_file:
        path = Path(source_file)
        if path.is_absolute() or ".." in path.parts or path.suffix != ".lean":
            return None
        source_module = ".".join(path.with_suffix("").parts)
    if frozen_module and source_module and frozen_module != source_module:
        return None
    expected_module = frozen_module or source_module
    # Old unit-test metadata lacks module fields. Real inspector rows always have
    # an owner; only entirely unqualified legacy metadata may use this exact-name
    # compatibility path. Never guess by a short declaration name.
    legacy_metadata = not frozen_module and all("module" not in row for row in kernel.values())
    matches = [(identity, row) for identity, row in kernel.items()
               if row.get("name", identity) == decl
               and (legacy_metadata or expected_module and row.get("module") == expected_module)]
    return matches[0] if len(matches) == 1 else None


def _unsafe_dependency_closure(kernel: dict, target: str) -> list[dict]:
    """Return project-owned sorry/axiom dependencies reachable from the target."""
    unsafe = []
    seen = {target}
    pending = list(kernel.get(target, {}).get("deps", []))
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        row = kernel.get(name)
        if not row:
            unsafe.append({"name": name, "kind": "missing", "sorried": False})
            continue
        if row.get("sorried") or row.get("kind") == "axiom":
            unsafe.append({
                "name": name,
                "kind": row.get("kind", ""),
                "sorried": bool(row.get("sorried")),
            })
        pending.extend(row.get("deps", []))
    return sorted(unsafe, key=lambda item: item["name"])


def _proof_dependencies(inputs):
    """Check the resolved dependencies of one declaration. Save only an empty result."""
    unsafe = _unsafe_dependency_closure(*inputs)
    return not unsafe, tuple(unsafe)


def _dependency_inputs(kernel, target):
    """Include the owner, trust flags and edges of every reachable declaration."""
    records = {}
    pending = [target]
    while pending:
        name = pending.pop()
        if name in records:
            continue
        row = kernel.get(name)
        if (not row or not all(isinstance(row.get(k), str) and row[k] for k in ("name", "module", "kind"))
                or type(row.get("sorried")) is not bool or not isinstance(row.get("deps"), list)
                or not all(isinstance(dep, str) and dep for dep in row["deps"])):
            return None
        records[name] = {key: row[key] for key in ("name", "module", "kind", "sorried", "deps")}
        pending.extend(row["deps"])
    return [records, target]


def _check_dependencies(kernel, target, *, valid=True):
    """Check the current kernel independently of the proposed reuse inputs."""
    reuse = contract.active_reuse()
    if reuse is None:
        return _unsafe_dependency_closure(kernel, target)
    study = contract.active_study()
    if study is not None and not valid:
        return _unsafe_dependency_closure(kernel, target)
    inputs = _dependency_inputs(kernel, target)
    if study is not None:
        return list(study.check(_proof_dependencies, target, inputs,
                                lambda: _proof_dependencies([kernel, target])))
    if inputs is None:
        return _unsafe_dependency_closure(kernel, target)
    return list(reuse.check(_proof_dependencies, inputs))


def review_candidate(
    project_root: Path,
    candidate: dict,
    declaration: dict,
    *,
    base_main_sha: str,
    candidate_diff: str,
) -> dict:
    """Review the built candidate currently applied to the main checkout.

    A frozen structural contract is required; printed types are diagnostic only.
    """
    from .prove import prove_contract, prove_contract as prove_source_scan

    project_root = Path(project_root)
    issues: list[str] = []
    try:
        forbidden = prove_source_scan.scan_git_sources(project_root, base_main_sha)
    except prove_source_scan.SourceScanError as exc:
        forbidden = []
        issues.append(f"Lean source safety scan failed: {exc}")
    if forbidden:
        issues.append("candidate adds forbidden construct(s): " + ", ".join(forbidden))

    source = _source_declaration(project_root, declaration)
    target_exists = source is not None
    if source is None:
        issues.append("exact target declaration was not found in its recorded source file")

    try:
        kernel, check = prove_contract.inspect(
            project_root, decl=declaration.get("decl", ""),
            contract=declaration.get("type_contract"),
        )
    except ValueError as exc:
        kernel, check = None, None
        issues.append(f"structural prove contract inspection failed: {exc}")
    kernel_available = kernel is not None
    kernel_target = _kernel_declaration(kernel, declaration) if kernel_available else None
    if kernel_available and kernel_target is None:
        issues.append("exact target declaration was not found in the built kernel environment")
    expected_type = declaration.get("kernel_type_repr", "")
    actual_type = kernel_target[1].get("type_repr", "") if kernel_target else ""
    signature_unchanged = bool(kernel_target and check and check.get("passed") is True)
    signature_check_available = bool(
        kernel_target and check and isinstance(check.get("passed"), bool) and not check.get("error")
    )
    if kernel_target and check and check.get("error"):
        issues.append("target declaration contract check failed: " + str(check["error"]))
    elif signature_check_available and not signature_unchanged:
        issues.append("target declaration type differs from the original prove target")
    elif kernel_target and not signature_check_available:
        issues.append("target declaration contract check is unavailable")

    mode = "kernel" if kernel_available else "kernel_unavailable"
    target_kind = kernel_target[1].get("kind", "") if kernel_target else (source or {}).get("kind", "")
    target_sorried = bool(
        kernel_target[1].get("sorried") if kernel_target else (source or {}).get("status") == "sorry"
    )
    if target_kind == "axiom":
        issues.append("target declaration remains an axiom")
    if target_sorried:
        issues.append("target declaration still depends directly on sorryAx")

    unsafe_dependencies = (
        _check_dependencies(kernel, kernel_target[0], valid=not issues)
        if kernel_available and kernel_target else []
    )
    if any(row["kind"] == "missing" for row in unsafe_dependencies):
        issues.append("target has an unresolved project dependency")
    if any(row["kind"] != "missing" for row in unsafe_dependencies):
        issues.append("target depends on project-owned sorry/axiom declarations")

    status = "passed" if not issues else "failed"
    return {
        "status": status,
        "stage": "declaration_review",
        # The controller stores the latest import scope separately from acceptance.
        **({"_dependency_files": blueprint._dependency_files(project_root, kernel)} if not issues else {}),
        "mode": mode,
        "candidate_id": candidate.get("candidate_id", ""),
        "candidate_commit": candidate.get("commit_sha", ""),
        "base_main_commit": base_main_sha,
        "decl": declaration.get("decl", candidate.get("decl", "")),
        "target_exists": target_exists and (
            kernel_target is not None if kernel_available else True
        ),
        "signature_unchanged": signature_unchanged,
        "signature_check_available": signature_check_available,
        "signature_check_method": "lean_kernel_assignment",
        "type_contract_sha256": (declaration.get("type_contract") or {}).get("sha256")
            if isinstance(declaration.get("type_contract"), dict) else None,
        "expected_type_sha256": _digest(expected_type),
        "actual_type_sha256": _digest(actual_type),
        "target_kind": target_kind,
        "target_sorried": target_sorried,
        "unsafe_dependencies": unsafe_dependencies,
        "forbidden_constructs": forbidden,
        "issues": issues,
    }
