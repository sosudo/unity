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
    "definition": {"module", "name", "type", "value"},
    "protected": {"module", "name"}, "module": {"module"}, "consumer": {"path", "sha256"},
    "score": {"baseline", "direction"}, "review": {"expected"},
    "review_pair": {"prompt", "original", "changed"},
    "claim": {"source_ref", "sha256", "location", "excerpt", "scope"},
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


def _library_list(items):
    """Require an absolute path and a digest for each library."""
    return type(items) is list and all(set(row) == {"path", "sha256"} and _file(row) for row in items)


def _levels(item):
    """Require distinct universe names in the specified order."""
    names = item.get("level_params", [])
    return (type(names) is list and len(set(names)) == len(names)
            and all(re.fullmatch(r"[^\W\d][\w']*", name) for name in names))


def review_cases(pair):
    """Give each statement an identifier that binds it to its prompt and pair."""
    for field in ("original", "changed"):
        case = dict(prompt=pair["prompt"], statement=pair[field])
        yield dict(id=v._digest(v._encode([pair["id"], case])), kind="review", **case)


def _lines(location):
    """Read a one-based line or line range."""
    match = re.fullmatch(r"(?i)(?:lines?\s+|L)(\d+)(?:\s*[-–]\s*L?(\d+))?", location)
    if match and 0 < int(match[1]) <= int(match[2] or match[1]):
        return int(match[1]), int(match[2] or match[1])


def _claim_key(item):
    """Identify the source passage without using the worker's anchor identifiers."""
    ref, location = item["source_ref"], item["location"]
    path = ref.removeprefix("source:")
    if (not ref.startswith("source:") or not _text(path) or Path(path).is_absolute()
            or any(part in ("", ".", "..") for part in path.split("/"))
            or not _SHA.fullmatch(item["sha256"]) or not _text(item["excerpt"])
            or item["scope"] not in ("target", "reference", "excluded")
            or type(item.get("nontext", False)) is not bool or not _text(location)):
        raise ValueError
    if not item.get("nontext"):
        location = _lines(location)
        if not location:
            raise ValueError
    return ref, location, " ".join(item["excerpt"].split())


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
        if command == "bump":
            if (reference.get("modules") or reference.get("imports")
                    or libs != [] and (not isinstance(libs, dict) or set(libs) != {"original", "target"}
                                       or not all(map(_library_list, libs.values())))):
                raise ValueError
        elif not _library_list(libs) or command == "create" and not reference.get("modules"):
            raise ValueError
        result, ids, targets = [], set(), set()
        for item in items:
            key, kind = item["id"], item["kind"]
            fields = _FIELDS[kind] | {"id", "kind"}
            if kind == "downstream" and item.keys() & {"path", "sha256"}:
                fields |= {"path", "sha256"}
            optional = {"description"}
            if "type" in fields:
                optional.add("level_params")
            if kind == "claim":
                optional.add("nontext")
            if (kind not in _REQUIRED[command] | {"review", "definition", "claim", "review_pair"}
                    or kind == "definition" and command == "bump" or kind == "claim" and command != "autoformalize"
                    or not _text(key) or not key.isprintable() or key in ids
                    or not fields <= item.keys() <= fields | optional
                    or "description" in item and not _text(item["description"])
                    or any(not _NAME.fullmatch(item[k]) for k in fields & {"module", "name"})
                    or item.get("module") in {"UnityReference", "UnityConsumer"}
                    or "type" in fields and (not _text(item["type"]) or not _levels(item))
                    or kind == "definition" and not _text(item["value"])
                    or kind == "score" and (not _number(item["baseline"]) or item["direction"] not in ("lower", "higher"))
                    or "path" in fields and not _file(item)
                    or kind == "review" and item["expected"] not in ("pass", "fail")):
                raise ValueError
            if kind == "review_pair":
                if (not all(_text(item[k]) for k in _FIELDS[kind])
                        or item["original"].split() == item["changed"].split()):
                    raise ValueError
                for case in review_cases(item):
                    if case["id"] in ids or case["id"] == key:
                        raise ValueError
                    ids.add(case["id"])
            if "module" in fields or kind == "claim":
                target = _claim_key(item) if kind == "claim" else (kind, item["module"], item.get("name"))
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
    required = {i["id"]: i for i in items if i["kind"] in _EXTERNAL or i["kind"] == "claim"}
    cases = {case["id"]: case for i in items if i["kind"] == "review_pair" for case in review_cases(i)}
    results = {}
    for row in evidence["items"]:
        key, kind = row.get("id"), row.get("kind")
        # A malformed calibration decision cannot erase independent findings.
        if isinstance(key, str) and key in cases:
            valid = (kind == "review" and key not in results and row.get("status") in ("pass", "fail")
                     and _text(row.get("reviewer")) and _text(row.get("reason"))
                     and all(row.get(k, value) == value for k, value in cases[key].items()))
            results[key] = row["status"] if valid else "unknown"
            continue
        if cases and kind == "review" and (not isinstance(key, str) or key not in required):
            continue
        status = row["status"]
        item = required[key]
        if kind != item["kind"] or key in results or status not in ("pass", "fail", "unknown"):
            raise ValueError("Invalid independent finding")
        if kind == "downstream" and "path" in item:
            continue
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


def _migration(root, request, ref):
    """Check both library sets. Use only the requested source for a downstream build."""
    rows = ref["items"]
    modules = [i["module"] for i in rows if i["kind"] == "module"]
    libraries = ref.get("libraries") or {}
    tests = {i["id"]: i for i in rows if i["kind"] == "downstream" and "path" in i}

    def paths():
        return {side: _libraries({"libraries": inputs}, root) for side, inputs in libraries.items()}

    def sources():
        inputs = {}
        for key, item in tests.items():
            try:
                data = v._read(_outside(item["path"], root))
                if data.strip() and v._digest(data) == item["sha256"]:
                    inputs[key] = data
            except _ERRORS:
                continue
        return inputs

    checked, files = paths(), sources()
    if any(os.pathsep in path for group in checked.values() for path in group):
        raise ValueError("Invalid library search path")
    report = check_bump.compare(root, request, modules, libraries=checked, consumers=files)
    if paths() != checked:
        raise ValueError("Changed migration libraries")
    current = sources()
    results = {key: report["downstream"][key] for key in files if key in current}
    for item in rows:
        if item["kind"] == "module":
            checks = report["modules"][item["module"]]["checks"]
            results[item["id"]] = _aggregate({checks.get(k) for k in check_bump._FIELDS})
    return results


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


def _expected(imports, targets):
    """Compile each expected proposition or definition with its own universe names."""
    source = "".join(f"import {name}\n" for name in imports) + "set_option autoImplicit false\n"
    for n, item in enumerate(targets):
        levels = ", ".join(item.get("level_params", []))
        suffix = ".{" + levels + "}" if levels else ""
        typ, value = (item["type"], item["value"]) if item["kind"] == "definition" else ("Prop", item["type"])
        source += f"def unityExpected{n}{suffix} : ({typ}) := ({value})\n"
    return source


def _targets(run, modules, targets):
    """Check the owner, declaration kind, universe count, kernel equality and axioms."""
    script = "".join(f"import {mod}\n" for mod in ["Lean", "UnityReference", *modules])
    script += """
open Lean
def checkItem (owner name expected : Name) (levels : Nat) (isDef : Bool) : CoreM Bool := do
  let env ← getEnv
  let some ci := env.find? name | return false
  let some idx := env.getModuleIdxFor? name | return false
  let some (.defnInfo r) := env.find? expected | throwError "missing reference"
  if env.header.modules[idx.toNat]!.module != owner || ci.levelParams.length != levels ||
      r.levelParams.length != levels || ci.isUnsafe || ci.isPartial then return false
  let equal (actual reference : Expr) : CoreM Bool := do
    let renamed := actual.instantiateLevelParams ci.levelParams (r.levelParams.map Level.param)
    let .ok same := Kernel.isDefEq env {} renamed reference | throwError "kernel error"
    return same
  match ci, isDef with
  | .thmInfo t, false => unless ← equal t.type r.value do return false
  | .defnInfo d, true =>
    unless ← equal d.type r.type do return false
    unless ← equal d.value r.value do return false
  | _, _ => return false
  return (← collectAxioms name).all fun ax =>
    #[`propext, `Classical.choice, `Quot.sound].contains ax
run_meta do
"""
    for n, item in enumerate(targets):
        levels = len(item.get("level_params", []))
        is_def = "true" if item["kind"] == "definition" else "false"
        script += f"  IO.println (← checkItem `{item['module']} `{item['name']} `unityExpected{n} {levels} {is_def})\n"
    answers = run("--stdin", source=script, include_reference=True).decode().splitlines()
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
    return check_bump.consumer_status(data, modules)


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
    targets = [i for i in ref["items"] if i["kind"] in ("theorem", "property", "definition")]
    protected = [i for i in ref["items"] if i["kind"] == "protected"]
    names = [i["name"] for i in protected]
    modules = list(dict.fromkeys([*ref.get("modules", []), *(i["module"] for i in targets + protected)]))
    results = {}
    for revision, before in ([(old, True)] if protected else []) + [(final, False)]:
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory).resolve() / "project"
            temp.mkdir()
            reference = temp.parent / "reference"

            def run(*args, source=None, cwd=temp, include_reference=False):
                search = [str(cwd), *libraries]
                if include_reference:
                    search.insert(0, str(reference))
                env = dict(os.environ, LEAN_SYSROOT=str(chain), LEAN_PATH=os.pathsep.join(search))
                return subprocess.check_output([lean, *args], cwd=cwd, env=env, stderr=subprocess.DEVNULL,
                                               input=source.encode() if source else None)

            # Only the final comparison can import both the reference and the project.
            if targets and not before:
                reference.mkdir()
                expected = _expected(ref.get("imports", []), targets)
                (reference / "UnityReference.lean").write_text(expected)
                run("-DwarningAsError=true", "-o", "UnityReference.olean", "UnityReference.lean", cwd=reference)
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


def _document(path, expected):
    """Read the recorded bytes. Leave nontext data for the expert."""
    raw = v._read(path)
    if v._digest(raw) != expected:
        raise ValueError("Changed document")
    if not raw.startswith(b"%PDF-") and b"\0" not in raw:
        try:
            return raw.decode("utf-8-sig").splitlines()
        except UnicodeDecodeError:
            return None


def _claims(root, request, claims, findings):
    """Check the supplied passages against the source and the exact approved plan."""
    from unity.autoformalize import autoformalize_spec
    from unity.config import Paths

    final = request["final"]
    context = {}
    unity = root / ".unity"
    if (final["source_sha256"] != request["initial"]["source_sha256"]
            or any(final[k] != value for k, value in v._identity(root).items())
            or v._result(root, "autoformalize", final, v._record(unity / "state.json"),
                         context=context) != final["result"]):
        raise ValueError("Stale claim evidence")
    state = context["state"]
    _, _, report = v._report(unity / "artifacts", "autoformalize", state, final["revision"])
    source, spec = state["input_source"], state["formalization"]["spec"]
    if (report["original_source"] != source or report["source_anchors"] != spec["anchors"]
            or report["scope"] != spec["scope"]):
        raise ValueError("The report and final plan differ")
    refs = {row["ref_id"]: row for row in source["source_refs"]}
    files = {row["path"].removeprefix(".unity/source/"): row["sha256"] for row in refs.values()}
    if (len(refs) != len(source["source_refs"]) or len(files) != len(refs)
            or v._digest(v._encode(files)) != source["sha256"] or source["candidate_id"] != "source-" + source["sha256"]
            or not autoformalize_spec.source_matches(Paths.from_unity_dir(unity), state)):
        raise ValueError("Invalid source inventory")
    scope = spec["scope"]
    groups = dict(target=scope["targets"], reference=scope["references"],
                  excluded=[key for entry in scope["excluded"] for key in entry["anchor_ids"]])
    results, documents = {}, {}
    for item in claims:
        key, expected = item["id"], item["sha256"]
        ref, location, excerpt = _claim_key(item)
        record = refs.get(ref)
        if (not record or record["sha256"] != expected
                or record["path"] != ".unity/source/" + ref.removeprefix("source:")):
            results[key] = "fail"
            continue
        if ref not in documents:
            documents[ref] = _document(root / record["path"], expected)
        if not item.get("nontext"):
            lines = documents[ref]
            if lines is None:
                continue
            first, last = location
            if last > len(lines) or " ".join(" ".join(lines[first - 1:last]).split()).count(excerpt) != 1:
                results[key] = "fail"
                continue
        matches = [a["id"] for a in spec["anchors"] if a["source_ref"] == ref
                   and (a["location"] if item.get("nontext") else _lines(a["location"])) == location
                   and " ".join(a["excerpt"].split()) == excerpt]
        if len(matches) != 1 or [name for name, ids in groups.items() if matches[0] in ids] != [item["scope"]]:
            results[key] = "fail"
        else:
            results[key] = findings.get(key, "unknown") if item.get("nontext") else "pass"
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
    claims = [i for i in rows if i["kind"] == "claim"]
    if claims:
        findings = {item["id"]: results.pop(item["id"], "unknown") for item in claims}
        try:
            results.update(_claims(root, request, claims, findings))
        except _ERRORS:
            pass
    try:
        if command == "bump":
            results.update(_migration(root, request, ref))
        else:
            results.update(_lean(root, ref, revision))
    except _ERRORS:
        pass
    for item in items:
        if item["kind"] == "review_pair":
            pair = next(row for row in rows if row["id"] == item["id"])
            item["original"], item["changed"] = (results.get(case["id"], "unknown") for case in review_cases(pair))
            continue
        item["status"] = results.get(item["id"], "unknown")
        if item["kind"] == "review":
            item["actual"] = item["status"]
    return dict(status=_aggregate({i["status"] for i in items if i["kind"] not in ("review", "review_pair")}),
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
