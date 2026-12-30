"""Check one trusted benchmark reference on explicit request. Never start workers."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

if not __package__:
    # The capture command starts this file with an isolated Python interpreter.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from unity import check_bump
from unity.core import validation as v

_REQUIRED = {
    "prove": {"theorem"}, "formalize": {"theorem", "protected"},
    "solve": {"theorem", "expert"}, "autoformalize": {"theorem", "expert"},
    "optimize": {"score", "protected"}, "verify": {"property", "correspondence"},
    "create": {"consumer"}, "bump": {"module", "downstream"},
}
_FIELDS = {
    "theorem": {"module", "name", "type"}, "property": {"module", "name", "type"},
    "protected": {"module", "name"}, "module": {"module"}, "consumer": {"path", "sha256"},
    "score": {"baseline", "direction"}, "review": {"expected"},
    "downstream": set(), "expert": set(), "correspondence": set(),
}
_EXTERNAL = {"expert", "correspondence", "downstream", "review", "score"}
_NAME = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*")
_SHA = re.compile("[0-9a-f]{64}")
_ERRORS = (ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError, subprocess.SubprocessError)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _file(row):
    return (_text(row["path"]) and Path(row["path"]).is_absolute()
            and bool(_SHA.fullmatch(row["sha256"])))


def requirements(command, reference):
    """Check the complete reference. Return only the public identifiers and review labels."""
    try:
        items = reference["items"]
        if (command != reference["command"] or not v._REVISION.fullmatch(reference["revision"])
                or not isinstance(reference["selection"], dict) or type(items) is not list
                or reference.keys() - {"command", "revision", "selection", "items", "modules", "imports", "libraries"}):
            raise ValueError
        for field in ("imports", "modules"):
            names = reference.get(field, [])
            if (type(names) is not list or len(names) != len(set(names))
                    or any(not _NAME.fullmatch(n) or n in {"UnityReference", "UnityConsumer"} for n in names)):
                raise ValueError
        libs = reference.get("libraries", [])
        if (type(libs) is not list or any(set(lib) != {"path", "sha256"} or not _file(lib) for lib in libs)
                or command == "create" and not reference.get("modules")
                or command == "bump" and (libs or reference.get("modules") or reference.get("imports"))):
            raise ValueError
        result, ids, targets = [], set(), set()
        for item in items:
            key, kind = item["id"], item["kind"]
            fields = _FIELDS[kind] | {"id", "kind"}
            if (kind not in _REQUIRED[command] | {"review"}
                    or not _text(key) or not key.isprintable() or key in ids
                    or not fields <= item.keys() <= fields | {"description"}
                    or "description" in item and not _text(item["description"])
                    or any(not _NAME.fullmatch(item[k]) for k in fields & {"module", "name"})
                    or item.get("module") in {"UnityReference", "UnityConsumer"}
                    or "type" in fields and not _text(item["type"])
                    or kind == "score" and (not _number(item["baseline"]) or item["direction"] not in ("lower", "higher"))
                    or kind == "consumer" and not _file(item)
                    or kind == "review" and item["expected"] not in ("pass", "fail")):
                raise ValueError
            if "module" in fields:
                target = kind, item["module"], item.get("name")
                if target in targets:
                    raise ValueError
                targets.add(target)
            ids.add(key)
            result.append({k: item[k] for k in ("id", "kind", "expected") if k in item})
        if not _REQUIRED[command] <= {r["kind"] for r in result}:
            raise ValueError
        return result
    except _ERRORS as exc:
        raise ValueError("Invalid or incomplete benchmark reference") from exc


def _external(items, evidence, digest, revision):
    """Use only separate findings for this reference and this result."""
    if not evidence:
        return {}
    if (evidence["reference_sha256"] != digest or evidence["revision"] != revision
            or type(evidence["items"]) is not list):
        return {}
    required = {i["id"]: i for i in items if i["kind"] in _EXTERNAL}
    results = {}
    for row in evidence["items"]:
        key, kind, status = row["id"], row["kind"], row["status"]
        item = required[key]
        if kind != item["kind"] or key in results or status not in ("pass", "fail", "unknown"):
            raise ValueError("Invalid independent finding")
        if status != "unknown":
            if kind == "score":
                candidate, baseline = row.get("candidate"), item["baseline"]
                if not _number(candidate):
                    status = "unknown"
                elif not (candidate < baseline if item["direction"] == "lower" else candidate > baseline):
                    status = "fail"
            elif kind != "review" and not all(_text(row.get(k)) for k in ("reviewer", "reason")):
                status = "unknown"
        results[key] = status
    return results


def _outside(path, root):
    """Keep the references and hidden tests outside the measured project."""
    path = Path(path)
    if not path.is_absolute() or path.is_symlink() or path.resolve().is_relative_to(root):
        raise ValueError("Use a separate absolute path")
    return path.resolve(strict=True)


def _libraries(ref, root):
    """Require the recorded files for each trusted prebuilt library."""
    paths = []
    for item in ref.get("libraries", []):
        path = _outside(item["path"], root)
        if not path.is_dir() or v._tree(path) != item["sha256"]:
            raise ValueError("Missing or changed Lean library")
        paths.append(str(path))
    return paths


def _aggregate(statuses):
    return "fail" if "fail" in statuses else "pass" if statuses == {"pass"} else "unknown"


def _protected(run, modules, names):
    """Read the types, local definitions and proof assumptions from the compiled modules."""
    try:
        raw = run("--run", Path(__file__).with_name("source_contract.lean"), *modules, "--", *names)
    except subprocess.CalledProcessError as exc:
        raw = exc.output
    data = json.loads(raw, object_pairs_hook=v._object)
    absent = {i["declaration"] for i in data["declaration_errors"]
              if i["code"] in {"not_found", "not_project_owned"}}
    if (len(data["issues"]) != len(absent) or set(names) - absent != set(data["targets"])):
        raise ValueError("Incomplete declaration inspection")
    return {name: {k: row[k] for k in ("module", "name", "target_kind", "level_params", "type", "meanings", "axioms")}
            for name, row in data["targets"].items()}


def _targets(run, modules, targets):
    """Use Lean kernel equality. Reject a different owner, an axiom or a proof hole."""
    script = "".join(f"import {mod}\n" for mod in ["Lean", "UnityReference", *modules])
    script += """
open Lean
def checkItem (owner name expected : Name) : CoreM Bool := do
  let env ← getEnv
  let some (.thmInfo t) := env.find? name | return false
  let some idx := env.getModuleIdxFor? name | return false
  let some (.defnInfo r) := env.find? expected | throwError "missing reference"
  if env.header.modules[idx.toNat]!.module != owner || !t.levelParams.isEmpty then return false
  let .ok same := Kernel.isDefEq env {} t.type r.value | throwError "kernel error"
  return same && (← collectAxioms name).all fun ax =>
    #[`propext, `Classical.choice, `Quot.sound].contains ax
run_meta do
"""
    for n, item in enumerate(targets):
        script += f"  IO.println (← checkItem `{item['module']} `{item['name']} `unityExpected{n})\n"
    answers = run("--stdin", source=script).decode().splitlines()
    if any(line not in ("true", "false") for line in answers):
        raise ValueError("Invalid target result")
    return {i["id"]: "pass" if ok == "true" else "fail" for i, ok in zip(targets, answers, strict=True)}


def _consumer(item, root, temp, run, modules):
    """Compile the hidden consumer. Require a declaration that uses the project."""
    raw = v._read(_outside(item["path"], root))
    if v._digest(raw) != item["sha256"] or not raw.strip():
        return "unknown"
    (temp / "UnityConsumer.lean").write_bytes(raw)
    try:
        run("-DwarningAsError=true", "-o", "UnityConsumer.olean", "UnityConsumer.lean")
    except subprocess.CalledProcessError:
        return "fail"
    data = json.loads(run("--run", check_bump._INSPECTOR, "UnityConsumer", "--local-meanings"),
                      object_pairs_hook=v._object)
    rows = check_bump.bump_migration._rows(data).values()
    if not any(dep["module"] in modules for row in rows for dep in row["dependencies"]):
        return "unknown"
    return "fail" if any(ax["display_name"] not in {"propext", "Classical.choice", "Quot.sound"}
                         for row in rows for ax in row["axioms"]) else "pass"


def _lean(root, ref, final):
    """Build committed sources with a local compiler. Do not fetch packages or use project caches."""
    git = check_bump._git
    old = ref["revision"]
    git(root, "merge-base", "--is-ancestor", old, final)
    tool = git(root, "show", old + ":lean-toolchain")
    name = tool.decode().strip()
    if (tool != git(root, "show", final + ":lean-toolchain")
            or not re.fullmatch(r"leanprover/lean4:v[0-9.]+(?:-rc[0-9]+)?", name)
            or git(root, "rev-parse", "HEAD").decode().strip() != final
            or subprocess.check_output(["git", "--no-optional-locks", "status", "--porcelain", "--", ".",
                                        ":!.unity", ":!.lake", ":!.worktrees"], cwd=root, stderr=subprocess.DEVNULL)):
        raise ValueError("Stale result")
    home = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan"))
    chain = (home / "toolchains" / name.replace("/", "--").replace(":", "---")).resolve()
    lean = chain / "bin/lean"
    if not subprocess.check_output([lean, "--version"]).decode().startswith("Lean (version " + name.split(":v")[1] + ","):
        raise ValueError("Wrong compiler")
    libraries = _libraries(ref, root)
    targets = [i for i in ref["items"] if i["kind"] in ("theorem", "property")]
    protected = [i for i in ref["items"] if i["kind"] == "protected"]
    names = [i["name"] for i in protected]
    modules = list(dict.fromkeys([*ref.get("modules", []), *(i["module"] for i in targets + protected)]))
    results = {}
    for revision, before in ([(old, True)] if protected else []) + [(final, False)]:
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory).resolve()
            env = dict(os.environ, LEAN_SYSROOT=str(chain), LEAN_PATH=os.pathsep.join([str(temp), *libraries]))

            def run(*args, source=None):
                return subprocess.check_output([lean, *args], cwd=temp, env=env, stderr=subprocess.DEVNULL,
                                               input=source.encode() if source else None)

            # Compile the trusted propositions before the candidate can introduce local syntax or types.
            if targets and not before:
                expected = "".join(f"import {n}\n" for n in ref.get("imports", []))
                expected += "set_option autoImplicit false\n"
                expected += "".join(f"def unityExpected{n} : Prop := ({i['type']})\n" for n, i in enumerate(targets))
                (temp / "UnityReference.lean").write_text(expected)
                run("-DwarningAsError=true", "-o", "UnityReference.olean", "UnityReference.lean")
            built = []
            for module in modules:
                path = Path(*module.split(".")).with_suffix(".lean")
                if not git(root, "ls-tree", revision, "--", path):
                    if before:
                        continue
                    return {i["id"]: "fail" for i in targets + protected if i["module"] == module}
                (temp / path).parent.mkdir(parents=True, exist_ok=True)
                (temp / path).write_bytes(git(root, "show", f"{revision}:{path}"))
                run("-o", path.with_suffix(".olean"), path)
                built.append(module)
            if protected:
                current = _protected(run, built, names)
                if before:
                    original = current
                    continue
                for item in protected:
                    key = item["name"]
                    if original.get(key, {}).get("module") == item["module"]:
                        results[item["id"]] = "pass" if current.get(key) == original[key] else "fail"
            if targets:
                results.update(_targets(run, modules, targets))
            for item in ref["items"]:
                if item["kind"] == "consumer":
                    results[item["id"]] = _consumer(item, root, temp, run, modules)
    if _libraries(ref, root) != libraries:
        raise ValueError("Changed library")
    return results


def check(root, request, reference, evidence=None):
    """Bind each decision to the original selection, exact reference and final revision."""
    raw = v._read(_outside(reference, root))
    digest = v._digest(raw)
    ref = json.loads(raw, object_pairs_hook=v._object)
    command = request["command"]
    items = requirements(command, ref)
    revision = request["final"]["revision"]
    expected = request.get("publication", {}).get("reference_sha256", digest)
    if (expected != digest or request["initial"]["revision"] != ref["revision"]
            or v._encode(request["selection"]) != v._encode(ref["selection"])
            or request["outcome"] != "completed" or not v._REVISION.fullmatch(revision)
            or request["final"]["result"]["approved"] is not True):
        raise ValueError("Mismatched request")
    rows = ref["items"]
    results = {}
    if evidence:
        try:
            data = v._read(_outside(evidence, root))
            identity = v._digest(data)
            if request.get("publication", {}).get("evidence_sha256", identity) != identity:
                raise ValueError("Changed evidence")
            findings = json.loads(data, object_pairs_hook=v._object)
            results.update(_external(rows, findings, digest, revision))
        except _ERRORS:
            pass
    try:
        if command == "bump":
            report = check_bump.compare(root, request, [i["module"] for i in rows if i["kind"] == "module"])
            for item in rows:
                if item["kind"] == "module":
                    checks = report["modules"][item["module"]]["checks"]
                    results[item["id"]] = _aggregate({checks.get(k) for k in check_bump._FIELDS})
        else:
            results.update(_lean(root, ref, revision))
    except _ERRORS:
        pass
    for item in items:
        item["status"] = results.get(item["id"], "unknown")
        if item["kind"] == "review":
            item["actual"] = item["status"]
    return dict(status=_aggregate({i["status"] for i in items if i["kind"] != "review"}),
                scope="Listed benchmark items. Reference SHA256 " + digest, items=items)


def main():
    """Return one JSON report. Keep compiler output and expert notes private."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference")
    parser.add_argument("--evidence")
    args = parser.parse_args()
    raw = sys.stdin.buffer.read()
    result = dict(status="unknown", scope="Missing or invalid benchmark inputs.")
    try:
        request = json.loads(raw, object_pairs_hook=v._object)
        result = check(Path.cwd().resolve(), request, args.reference, args.evidence)
        if "reference_sha256" not in request.get("publication", {}):
            result.pop("items")
    except _ERRORS:
        pass
    print(json.dumps(dict(result, request_sha256=v._digest(raw))))


if __name__ == "__main__":
    main()
