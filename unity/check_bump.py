"""Compare the same modules at the original and accepted Bump revisions.

    python -m unity.measure bump --check python -m unity.check_bump Base Example

Use a trusted project. List local modules in dependency order. This check
runs Lean on committed sources with the installed tools and their libraries.
It compares the structure of local declarations. It cannot check the meaning
of imported definitions or the behavior of downstream projects.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from . import measure
from .bump import bump_migration
from .core import validation

_FIELDS = ("declarations", "types", "definitions", "axioms")
_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError, subprocess.SubprocessError)
_INSPECTOR = Path(__file__).with_name("bump_inventory.lean")


def _git(root, *args):
    """Read committed data. Do not update the index."""
    return subprocess.check_output(["git", "--no-optional-locks", "--literal-pathspecs", *args],
                                   cwd=root, stderr=subprocess.DEVNULL)


def _check_imports(data, project, temp):
    """Require fresh build products for project modules on the import path."""
    for module, compiled in zip(data["imported_modules"], data["compiled_modules"], strict=True):
        if module in project and Path(compiled) != temp.joinpath(*module.split(".")).with_suffix(".olean"):
            raise ValueError("A library supplied a project module")


def _inventory(raw, module, compiled, project=None):
    """Keep typed names, types, definition data and proof assumptions separate."""
    data = json.loads(raw, object_pairs_hook=validation._object)
    if (data["module"] != module or data["imported_modules"][-1:] != [module]
            or data["compiled_modules"][-1:] != [str(compiled)]):
        raise ValueError("Wrong compiled module")
    if project:
        _check_imports(data, project, compiled.parents[module.count(".")])
    fields = {key: {} for key in _FIELDS}
    for name, row in bump_migration._rows(data).items():
        meaning = row["meaning"]
        if (not isinstance(meaning["type"], list) or not meaning["type"]
                or not isinstance(meaning["level_params"], list)
                or meaning["kind"] in {"def", "opaque"} and not isinstance(meaning.get("value"), list)):
            raise ValueError("Incomplete elaborated declaration")
        fields["declarations"][name] = [meaning["name"], meaning["kind"]]
        fields["types"][name] = bump_migration.digest([meaning["level_params"], meaning["type"]])
        definition = {k: v for k, v in meaning.items() if k not in {"name", "kind", "level_params", "type"}}
        if definition:
            fields["definitions"][name] = bump_migration.digest(definition)
        fields["axioms"][name] = dict(names=sorted(ax["display_name"] for ax in row["axioms"]),
                                     fingerprints=sorted(bump_migration._trust(row, {})))
    return fields


def consumer_status(data, modules):
    """Require a project dependency. Reject unsupported proof assumptions."""
    rows = bump_migration._rows(data).values()
    if not any(dep["module"] in modules for row in rows for dep in row["dependencies"]):
        return "unknown"
    return "fail" if any(ax["display_name"] not in {"propext", "Classical.choice", "Quot.sound"}
                         for row in rows for ax in row["axioms"]) else "pass"


def _downstream(source, lean, env, temp, paths, project):
    """Build a separate Lean test. Require a declaration that uses a checked module."""
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory).resolve()
        local = work / "UnityConsumer.lean"
        local.write_bytes(source)
        env = dict(env, LEAN_PATH=str(work) + os.pathsep + env["LEAN_PATH"])

        def run(*args):
            return subprocess.check_output([lean, *args], cwd=work, env=env, stderr=subprocess.DEVNULL)

        # Lean can list a nonexistent .olean when only the module prefix exists.
        dependencies = run("--deps", local).decode().splitlines()
        if any(not (work / path).is_file() for path in dependencies):
            return "unknown"
        compiled = local.with_suffix(".olean")
        try:
            run("-DwarningAsError=true", "-o", compiled, local)
        except subprocess.CalledProcessError as exc:
            return "fail" if exc.returncode == 1 and b"error:" in exc.output else "unknown"
        data = json.loads(run("--run", _INSPECTOR, "UnityConsumer", "--local-meanings"),
                          object_pairs_hook=validation._object)
        _check_imports(data, project, temp)
        if data["module"] != "UnityConsumer" or data["compiled_modules"][-1:] != [str(compiled)]:
            return "unknown"
        return consumer_status(data, paths)


def _inspect(root, revision, paths, libraries=(), consumers=None, project=None):
    """Compile each source in a new directory. Keep partial evidence if an input is missing."""
    rows = {module: {"status": "unknown"} for module in paths}
    side = dict(revision=revision, modules=rows)
    try:
        raw = _git(root, "show", revision + ":lean-toolchain")
        if validation._read(root / "lean-toolchain") != raw:
            raise ValueError("Changed toolchain")
        toolchain = raw.decode().strip()
        side["toolchain"] = toolchain
        if not re.fullmatch(r"leanprover/lean4:v[0-9.]+(?:-rc[0-9]+)?", toolchain):
            raise ValueError("Unsupported toolchain")
        home = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan"))
        chain = (home / "toolchains" / toolchain.replace("/", "--").replace(":", "---")).resolve()
        lean = chain / "bin/lean"
        version = subprocess.check_output([lean, "--version"], stderr=subprocess.DEVNULL).decode().strip()
        if not version.startswith("Lean (version " + toolchain.split(":v")[1] + ","):
            raise ValueError("Wrong toolchain")
        side["lean"] = version
    except _ERRORS:
        side["reason"] = "The exact installed toolchain is unavailable."
        return side
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory).resolve()
        env = dict(os.environ, LEAN_SYSROOT=str(chain), LEAN_PATH=os.pathsep.join([str(temp), *libraries]),
                   PATH=str(chain / "bin") + os.pathsep + os.environ.get("PATH", ""))
        for module, path in paths.items():
            row = rows[module]
            try:
                if not _git(root, "ls-tree", revision, "--", path):
                    row["status"] = "absent"
                    continue
                source = _git(root, "show", revision + ":" + path)
                if validation._read(root / path) != source:
                    raise ValueError("Changed module source")
                row["source_sha256"] = validation._digest(source)
                local = Path(*module.split(".")).with_suffix(".lean")
                (temp / local).parent.mkdir(parents=True, exist_ok=True)
                (temp / local).write_bytes(source)
                compiled = (temp / local).with_suffix(".olean")
                subprocess.check_call([lean, "-o", compiled, local], cwd=temp, env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                raw = subprocess.check_output([lean, "--run", _INSPECTOR, module, "--local-meanings"],
                                              cwd=temp, env=env, stderr=subprocess.DEVNULL)
                row.update(status="checked", **_inventory(raw, module, compiled, project))
            except _ERRORS:
                row["reason"] = "Cannot compile or inspect this module."
        if consumers and all(row["status"] == "checked" for row in rows.values()):
            side["downstream"] = {}
            for key, source in consumers.items():
                try:
                    side["downstream"][key] = _downstream(source, lean, env, temp, paths, project)
                except _ERRORS:
                    side["downstream"][key] = "unknown"
    return side


def _compare(before, after):
    """Identify changes only when both inventories supply evidence."""
    checks = dict.fromkeys(_FIELDS, "unknown")
    if before["status"] == "checked" and after["status"] == "absent":
        checks["declarations"] = "fail"
        return dict(checks=checks, removed=sorted(before["declarations"]))
    if after["status"] == "checked" and before["status"] == "absent":
        return dict(checks=checks, added=sorted(after["declarations"]))
    if before["status"] != "checked" or after["status"] != "checked":
        return dict(checks=checks)
    left, right = before["declarations"], after["declarations"]
    added, removed = sorted(right.keys() - left), sorted(left.keys() - right)
    changed = {}
    for field in _FIELDS:
        changed[field] = sorted(k for k in left.keys() & right if before[field].get(k) != after[field].get(k))
        if changed[field] or field == "declarations" and (added or removed):
            checks[field] = "fail"
        elif left and not (added or removed):
            checks[field] = "pass"
    return dict(checks=checks, added=added, removed=removed, changed=changed)


def _repairs(root, changes, paths):
    """Record the applied patch and its exact precondition. Never run the patch."""
    candidates = changes["candidates"]
    for name, row in candidates.items():
        if row["status"] != "merged" or not set(paths.values()).intersection(row["files"]):
            continue
        example = dict(candidate=name, task=row["task_id"], status="unknown")
        try:
            commit = row["merged_sha"]
            if not validation._REVISION.fullmatch(commit):
                raise ValueError("Invalid revision")
            _, parent = _git(root, "rev-list", "--parents", "-n1", commit).decode().split()
            _git(root, "merge-base", "--is-ancestor", changes["base_sha"], parent)
            _git(root, "merge-base", "--is-ancestor", commit, changes["main_sha"])
            patch = _git(root, "diff", "--no-ext-diff", "--no-textconv", "--full-index", parent, commit,
                         "--", *paths.values()).decode()
            if patch:
                failures = {key: (other.get("feedback") or {}).get("reason") for key, other in candidates.items()
                            if other["task_id"] == row["task_id"] and other["status"] == "rejected"}
                example.update(status="merged", parent=parent, commit=commit, patch=patch, rejections=failures)
        except _ERRORS:
            pass
        yield example


def compare(root, request, modules, *, libraries=None, consumers=None):
    """Bind the comparison to the recorded revisions and the accepted migration."""
    source, final = request["initial"], request["final"]
    old, new = source["revision"], final["revision"]
    if (request["command"] != "bump" or request["outcome"] != "completed"
            or validation.snapshot(root, "bump") != final or final["result"]["approved"] is not True
            or final["bump"]["source"]["revision"] != old or not modules
            or any(not re.fullmatch(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*", name) for name in modules)):
        raise ValueError("Missing scope or stale revision")
    target = root / ".unity/bump" / final["bump"]["run_id"] / "target"
    unity = target / ".unity"
    state = validation._record(unity / "forum/bump/bump-workflow.json")
    _, record, report = validation._report(unity / "artifacts", "bump", state, new)
    changes = report["project_changes"]
    if not (old == changes["base_sha"] == state["base_sha"]
            == validation._record(unity / "bump/migration.json")["original_commit"]):
        raise ValueError("Wrong original commit")
    _git(target, "merge-base", "--is-ancestor", old, new)
    selected = changes["scope"]["selected_modules"]
    paths = {m: selected.get(m, m.replace(".", "/") + ".lean") for m in modules}
    for name, path in paths.items():
        if (not path.endswith(".lean") or Path(path).is_absolute() or ".." in Path(path).parts
                or name not in selected and _git(target, "ls-tree", new, "--", path)):
            raise ValueError("Module outside the review")
    libraries = libraries or {}
    project = set(selected) | set(paths) if libraries or consumers else None
    original = _inspect(root, old, paths, libraries.get("original", []), consumers, project)
    current = _inspect(target, new, paths, libraries.get("target", []), consumers, project)
    results = {m: _compare(original["modules"][m], current["modules"][m]) for m in paths}
    statuses = {s for row in results.values() for s in row["checks"].values()}
    downstream = "unknown"
    if consumers:
        downstream = {key: (current.get("downstream", {}).get(key, "unknown")
                            if original.get("downstream", {}).get(key) == "pass" else "unknown")
                      for key in consumers}
        statuses.update(downstream.values())
    return dict(status="fail" if "fail" in statuses else "unknown" if "unknown" in statuses else "pass",
                original=original, target=current, modules=results, paths=paths,
                report_sha256=record["sha256"], inspector_sha256=validation._digest(_INSPECTOR.read_bytes()),
                repairs=list(_repairs(target, changes, paths)), downstream=downstream,
                scope=("Listed local declarations, transitive axioms and downstream Lean tests. Imported definitions are unchecked."
                       if consumers else
                       "Local declaration structure and transitive axioms. Imported definitions and downstream builds are unchecked."))


def main():
    """Save the detailed evidence. Return its identity to the measurement command."""
    data = sys.stdin.buffer.read()
    digest = validation._digest(data)
    result = dict(request_sha256=digest, status="unknown", scope="Cannot check the recorded Bump revisions.")
    try:
        request = json.loads(data, object_pairs_hook=validation._object)
        root = Path.cwd().resolve()
        directory = measure._directory(root, "bump", request["run_id"])
        report = compare(root, request, sys.argv[1:])
        raw = validation._encode(dict(report, request_sha256=digest))
        key = validation._digest(raw)
        path = directory / f"preservation-{key}.json"
        if not path.exists():
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(raw)
        if validation._read(path) == raw:
            result.update(status=report["status"], scope="Listed Bump modules and transitive axioms. Report SHA256 " + key)
    except _ERRORS:
        pass
    print(json.dumps(result))


if __name__ == "__main__":
    main()
