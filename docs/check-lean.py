"""Check a trusted Prove result with a separate reference and the same Lean kernel.

Run python /path/to/check-lean.py /path/to/reference.json as the explicit
validator. Prepare the reference outside the project before the run.

    {"revision": "<full original Git commit>", "selection": {"targets": "All"},
     "targets": [{"module": "Example", "name": "Example.target",
                  "type": "∀ n : Nat, n = n"}]}

List all required theorems in module dependency order. For a declaration with
universe parameters, give the ordered list of names in "level_params". Use
"definitions" for additional checks. Give each definition the same fields as
a theorem and supply the expected "value". List local modules in "modules" in build
order. For external dependencies, list trusted, prebuilt Lean library directories
in "libraries" and the imports for the reference in "imports". Use absolute paths.

This check runs Lean code. Trust the project, the reference and the libraries.
Use a clean Git checkout and the installed Elan toolchain. The check permits
only propext, Classical.choice and Quot.sound as axioms. It cannot establish
that the list is complete or that the reference represents the intended problem.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


CHECK = """
open Lean
def verifyTarget (owner name ref : Name) (count : Nat) (definition : Bool) : CoreM Bool := do
  let env ← getEnv
  let some ci := env.find? name | return false
  let some idx := env.getModuleIdxFor? name | return false
  let some (.defnInfo r) := env.find? ref | throwError "missing reference"
  if env.header.modules[idx.toNat]!.module != owner || ci.levelParams.length != count ||
      r.levelParams.length != count || ci.isUnsafe || ci.isPartial then return false
  let compare (a b : Expr) : CoreM Bool := do
    let renamed := a.instantiateLevelParams ci.levelParams (r.levelParams.map Level.param)
    let .ok same := Kernel.isDefEq env {} renamed b | throwError "kernel error"
    return same
  match ci, definition with
  | .thmInfo t, false => unless ← compare t.type r.value do return false
  | .defnInfo d, true =>
    unless ← compare d.type r.type do return false
    unless ← compare d.value r.value do return false
  | _, _ => return false
  return (← collectAxioms name).all fun ax =>
    #[`propext, `Classical.choice, `Quot.sound].contains ax
run_meta do
  let mut valid := true
"""


def git(*args):
    """Read the project without a change to the index."""
    return subprocess.check_output(["git", "--no-optional-locks", *args], stderr=subprocess.DEVNULL)


def unique(pairs):
    """Reject duplicate fields in the reference."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def verify(request, ref, root):
    """Compile the reference first. Build new modules from the recorded commit."""
    initial, final = ref["revision"], request["final"]["revision"]
    if (request["command"] != "prove" or request["outcome"] != "completed"
            or not isinstance(ref["selection"]["targets"], str) or request["selection"] != ref["selection"]
            or request["initial"]["revision"] != initial or not re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", initial)
            or final != git("rev-parse", "HEAD").decode().strip()
            or git("status", "--porcelain", "--", ".", ":!.unity", ":!.lake", ":!.worktrees")):
        return "unknown"
    git("merge-base", "--is-ancestor", initial, final)
    toolchain = git("show", final + ":lean-toolchain").decode().strip()
    if (not re.fullmatch(r"leanprover/lean4:v[0-9.]+(?:-rc[0-9]+)?", toolchain)
            or toolchain != git("show", initial + ":lean-toolchain").decode().strip()):
        return "unknown"
    # Call the installed binary directly. Elan and Lake can fetch missing inputs.
    home = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan"))
    lean = home / "toolchains" / toolchain.replace("/", "--").replace(":", "---") / "bin/lean"
    theorems, definitions = ref["targets"], ref.get("definitions", [])
    imports, libraries, modules = (ref.get(key, []) for key in ("imports", "libraries", "modules"))
    if (not theorems or not all(isinstance(xs, list) for xs in (theorems, definitions, imports, libraries, modules))
            or not all(isinstance(d["value"], str) and d["value"].strip() for d in definitions)
            or not all(Path(lib).is_absolute() and Path(lib).is_dir() for lib in libraries)):
        return "unknown"
    targets = theorems + definitions
    modules = list(dict.fromkeys(modules + [t["module"] for t in targets]))
    names = [t["name"] for t in targets]
    if ("UnityReference" in modules or len(set(names)) != len(names)
            or not all(isinstance(t["type"], str) for t in targets)
            or not all(re.fullmatch(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*", n) for n in imports + modules + names)):
        return "unknown"

    # Only the final comparison can import both the reference and the project.
    project, reference = root / "project", root / "reference"
    project.mkdir()
    reference.mkdir()

    def run(*args, source=None, cwd=project, include_reference=False):
        search = [str(cwd), *libraries]
        if include_reference:
            search.insert(0, str(reference))
        return subprocess.check_output(
            [lean, *args], cwd=cwd, input=source, text=True, stderr=subprocess.DEVNULL,
            env=dict(os.environ, LEAN_PATH=os.pathsep.join(search)),
        )

    expected = "".join(f"import {m}\n" for m in imports) + "set_option autoImplicit false\n"
    check = "import Lean.Elab.Command\nimport Lean.Util.CollectAxioms\nimport UnityReference\n"
    check += "".join(f"import {m}\n" for m in modules) + CHECK
    for i, target in enumerate(targets):
        levels = target.get("level_params", [])
        if (type(levels) is not list or len(set(levels)) != len(levels)
                or not all(re.fullmatch(r"[^\W\d][\w']*", name) for name in levels)):
            return "unknown"
        suffix = ".{" + ", ".join(levels) + "}" if levels else ""
        definition = i >= len(theorems)
        typ, value = (target["type"], target["value"]) if definition else ("Prop", target["type"])
        expected += f"def expected{i}{suffix} : ({typ}) := ({value})\n"
        check += (f"  unless ← verifyTarget `{target['module']} `{target['name']} `expected{i} "
                  f"{len(levels)} {str(definition).lower()} do valid := false\n")
    (reference / "UnityReference.lean").write_text(expected)
    run("-DwarningAsError=true", "-o", "UnityReference.olean", "UnityReference.lean", cwd=reference)
    for module in modules:
        path = Path(*module.split(".")).with_suffix(".lean")
        if not git("ls-tree", final, "--", path):
            return "fail" if any(t["module"] == module for t in targets) else "unknown"
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_bytes(git("show", f"{final}:{path.as_posix()}"))
        run("-o", path.with_suffix(".olean"), path)
    result = run("--stdin", include_reference=True,
                 source=check + '  IO.println (if valid then "pass" else "fail")\n').strip()
    return result if result in {"pass", "fail"} else "unknown"


def main():
    """Return one result. Keep project and compiler output out of the report."""
    data = sys.stdin.buffer.read()
    status, scope = "unknown", "No reference"
    try:
        raw = Path(sys.argv[1]).read_bytes()
        scope = "Listed theorem types and axioms, same Lean kernel, reference SHA256 " + hashlib.sha256(raw).hexdigest()
        reference = json.loads(raw, object_pairs_hook=unique)
        if "definitions" in reference:
            scope = scope.replace("theorem types", "declarations and values")
        with tempfile.TemporaryDirectory() as directory:
            status = verify(json.loads(data, object_pairs_hook=unique), reference, Path(directory))
    except (IndexError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        pass
    print(json.dumps(dict(request_sha256=hashlib.sha256(data).hexdigest(), status=status, scope=scope)))


if __name__ == "__main__":
    main()
