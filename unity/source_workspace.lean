/-
Find Lake modules for Solve and Autoformalize.

Compile the helper with Lake and export interpreter symbols for lakefile.lean.
Run it from the package root. Pass the checked source paths or --layout-only.
With no arguments, return the configured library modules and executable roots.
Use the package loader without a workspace update. Return the JSON report on
the last line. The caller must check path containment and reject required
targets that have no owner.
-/
import Lake
import Lake.DSL
import Lake.Load.Package

open Lean Lake System

namespace UnitySourceWorkspace

private def loadRoot : IO Package := do
  let (elan?, lean?, lake?) ← findInstall?
  let some lean := lean? | throw <| IO.userError "could not locate Lean installation"
  let some lake := lake? | throw <| IO.userError "could not locate Lake installation"
  let lakeEnv ← match ← (Lake.Env.compute lake lean elan? (some true)).toBaseIO with
    | .ok env => pure env
    | .error message => throw <| IO.userError message
  let root ← IO.FS.realPath (← IO.currentDir)
  let some pkg ← (loadPackage {
    lakeEnv, wsDir := root, updateToolchain := false
  }).toBaseIO
    | throw <| IO.userError "could not load the root Lake package configuration"
  return pkg

private def discover (paths : List String) : IO Json := do
  let pkg ← loadRoot
  let layoutOnly := paths == ["--layout-only"]
  let mut paths := if layoutOnly then [] else paths
  let mut roots : Array Json := #[]
  for lib in pkg.leanLibs do
    roots := roots.push <| Json.mkObj [
      ("kind", Json.str "library"), ("name", Json.str lib.name.toString),
      ("path", Json.str (relPathFrom pkg.dir lib.srcDir).normalize.toString)]
  for exe in pkg.leanExes do
    roots := roots.push <| Json.mkObj [
      ("kind", Json.str "executable"), ("name", Json.str exe.name.toString),
      ("path", Json.str (relPathFrom pkg.dir exe.root.rootDir).normalize.toString)]
  if paths.isEmpty && !layoutOnly then
    for lib in pkg.leanLibs do
      for mod in ← lib.getModuleArray do
        paths := paths ++ [mod.relLeanFile.normalize.toString]
    for exe in pkg.leanExes do
      paths := paths ++ [exe.root.relLeanFile.normalize.toString]
  let mut modules : List (String × Json) := []
  let mut traces : List (String × Json) := []
  let mut unmatched : Array String := #[]
  let mut issues : Array String := #[]
  let mut seen : NameMap String := {}
  for filename in paths.eraseDups do
    let relative : FilePath := filename
    if relative.isAbsolute || relative.components.contains ".." || relative.extension != some "lean" then
      issues := issues.push s!"invalid project source path: {filename}"
      continue
    let path := (pkg.dir / relative).normalize
    let some mod := pkg.findModuleBySrc? path | do
      unmatched := unmatched.push filename
      continue
    -- Prefix-based source lookup alone can accept similarly named directories.
    -- Also require the canonical module target to resolve to these exact bytes.
    let some canonical := pkg.findTargetModule? mod.name | do
      issues := issues.push s!"source {filename} has no buildable module target"
      continue
    if mod.leanFile.normalize != path || canonical.leanFile.normalize != path then
      issues := issues.push s!"source {filename} conflicts with module {mod.name}"
      continue
    if let some previous := seen.find? mod.name then
      if previous != relative.normalize.toString then
        issues := issues.push s!"module {mod.name} maps to both {previous} and {filename}"
        continue
    seen := seen.insert mod.name relative.normalize.toString
    modules := (relative.normalize.toString, Json.str mod.name.toString) :: modules
    traces := (mod.name.toString,
      Json.str (relPathFrom pkg.dir mod.traceFile).normalize.toString) :: traces
  return Json.mkObj [
    ("modules", Json.mkObj modules), ("source_roots", Json.arr roots),
    ("traces", Json.mkObj traces),
    ("build_dir", Json.str (relPathFrom pkg.dir pkg.buildDir).normalize.toString),
    ("unmatched", toJson unmatched), ("issues", toJson issues)]

end UnitySourceWorkspace

def main (args : List String) : IO UInt32 := do
  try
    let result ← UnitySourceWorkspace.discover args
    IO.println result.compress
    return if (result.getObjValAs? (Array String) "issues").toOption == some #[] then 0 else 1
  catch error =>
    IO.println (Json.mkObj [("modules", Json.mkObj []), ("source_roots", Json.arr #[]),
      ("unmatched", Json.arr #[]), ("issues", toJson [s!"Lake workspace discovery failed: {error}"])]).compress
    return 1
