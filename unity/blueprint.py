"""Read Lean declarations and build the dependency graph for Prove."""

import hashlib
import json
from collections import Counter, defaultdict
import os
import re
import subprocess
from pathlib import Path

from .core.workflow import MODIFIERS, _IDENT, mask_source


_IGNORED_DIRS = {".lake", ".unity", ".worktrees", "lake-packages", "build"}
_DECL_RE = re.compile(
    r"^[ \t]*(?:@\[[^\]]*\]\s*)*" + MODIFIERS +
    r"(theorem|lemma|def|abbrev|structure|inductive|class|instance|opaque|axiom|constant)\s+"
    rf"({_IDENT})", re.MULTILINE,
)
_IDENT_RE = re.compile(_IDENT)


def _project_lean_files(base: Path) -> list[Path]:
    return [
        path for path in sorted(base.rglob("*.lean"))
        if path.name != "lakefile.lean"
        and not any(part in _IGNORED_DIRS for part in path.relative_to(base).parts)
    ]


def scan_blueprint(base: Path) -> list[tuple[str, list[dict], dict]]:
    """Textually extract declarations and approximate in-project dependencies."""
    parsed = []
    for path in _project_lean_files(base):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        masked = mask_source(text)
        matches = list(_DECL_RE.finditer(masked))
        declarations, bodies = [], {}
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            body = text[match.start():end]
            kind, name = match.group(1), match.group(2)
            status = (
                "axiom" if kind in ("axiom", "constant")
                else "sorry" if re.search(r"\bsorry\b|\badmit\b", masked[match.start():end])
                else "complete"
            )
            line = text.count("\n", 0, match.start()) + 1
            declarations.append({
                "name": name,
                "kind": kind,
                "status": status,
                "provisional": True,
                "line": line,
                "end_line": line + body.rstrip().count("\n"),
            })
            bodies[name] = body
        if declarations:
            parsed.append((str(path.relative_to(base)), declarations, bodies))

    all_names = {declaration["name"] for _, declarations, _ in parsed for declaration in declarations}
    used_by: dict[str, list[str]] = {}
    for _, declarations, bodies in parsed:
        for declaration in declarations:
            dependencies = sorted(
                (set(_IDENT_RE.findall(mask_source(bodies[declaration["name"]]))) & all_names)
                - {declaration["name"]}
            )
            declaration["deps"] = dependencies[:12]
            for dependency in dependencies:
                used_by.setdefault(dependency, []).append(declaration["name"])
    for _, declarations, _ in parsed:
        for declaration in declarations:
            declaration["used_by"] = len(used_by.get(declaration["name"], []))
    return parsed


def source_stamp(base: Path) -> str | None:
    """Identify the project and its build. Reject missing or older module files."""
    digest = hashlib.sha256(str(base.resolve()).encode())

    def stamp(path):
        stat = path.stat()
        digest.update(repr((str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)).encode())
        return stat.st_mtime_ns

    try:
        stamp(Path(__file__).with_name("blueprint_extract.lean"))
        config = max((stamp(base / name) for name in (
            "lakefile.toml", "lakefile.lean", "lean-toolchain", "lake-manifest.json"
        ) if (base / name).is_file()), default=0)
        for path in _project_lean_files(base):
            output = base / ".lake/build/lib/lean" / path.relative_to(base).with_suffix(".olean")
            if stamp(output) < max(config, stamp(path)):
                return None
            for part in ("private", "server"):
                extra = output.with_suffix(".olean." + part)
                if extra.is_file():
                    stamp(extra)
    except OSError:
        return None
    return digest.hexdigest()


def kernel_extract(base: Path) -> dict | None:
    """Return kernel-exact project declarations, or ``None`` if extraction fails."""
    modules = [".".join(path.relative_to(base).with_suffix("").parts)
               for path in _project_lean_files(base)]
    if not modules:
        return None
    script = Path(__file__).parent / "blueprint_extract.lean"
    environment = dict(os.environ)
    environment["PATH"] = environment.get("PATH", "") + os.pathsep + str(Path.home() / ".elan" / "bin")
    try:
        result = subprocess.run(
            ["lake", "env", "lean", "--run", str(script), *modules],
            cwd=base,
            capture_output=True,
            text=True,
            timeout=300,
            env=environment,
        )
        if result.returncode != 0:
            return None
        rows = json.loads(result.stdout.strip().splitlines()[-1])
        return {row["name"]: row for row in rows}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, IndexError, KeyError):
        return None


def apply_kernel(files: list, kernel: dict) -> None:
    """Overlay exact kernel status and dependencies onto textually scanned files."""
    # The compiler supplies the inventory. Use the text only for unique source locations.
    by_path = {file["path"]: file["decls"] for file in files}
    matches = defaultdict(list)
    for name, row in kernel.items():
        path = row["module"].replace(".", "/") + ".lean"
        parts = name.split(".")
        for i in range(len(parts)):
            matches[path, ".".join(parts[i:])].append(name)
    locations = defaultdict(list)
    for path, rows in by_path.items():
        for row in rows:
            names = matches[path, row["name"]]
            if len(names) == 1:
                locations[names[0]].append(row)
    aliases = {name: rows[0] for name, rows in locations.items() if len(rows) == 1}
    counts = Counter(row["name"] for row in aliases.values())
    to_regex = {name: row["name"] if counts[row["name"]] == 1 and row["name"] not in kernel else name
                for name, row in aliases.items()}

    def directly_unresolved(kernel_name: str) -> bool:
        return kernel[kernel_name]["sorried"] or kernel[kernel_name]["kind"] == "axiom"

    memo: dict[str, bool] = {}

    def tainted(kernel_name: str, seen: tuple[str, ...] = ()) -> bool:
        if kernel_name in memo:
            return memo[kernel_name]
        if kernel_name in seen:
            return False
        bad = any(
            directly_unresolved(dependency) or tainted(dependency, seen + (kernel_name,))
            for dependency in kernel[kernel_name]["deps"] if dependency in kernel
        )
        memo[kernel_name] = bad
        return bad

    compiled = defaultdict(list)
    uses = Counter()
    for name, row in kernel.items():
        path = row["module"].replace(".", "/") + ".lean"
        location = aliases.get(name, {})
        deps = sorted({to_regex.get(d, d) for d in row["deps"] if d in kernel})
        uses.update(deps)
        compiled[path].append({
            "name": to_regex.get(name, name), "full_name": name, "kind": row["kind"],
            "line": location.get("line"), "end_line": location.get("end_line"),
            "source_name": location.get("name"), "provisional": False, "deps": deps,
            "status": ("sorry" if row["sorried"] else "axiom" if row["kind"] == "axiom"
                       else "tainted" if tainted(name) else "complete"),
        })
    files.clear()
    for path, rows in sorted(compiled.items()):
        for row in rows:
            row["used_by"] = uses[row["name"]]
        rows.sort(key=lambda r: (r["line"] is None, r["line"], r["name"]))
        files.append({"path": path, "decls": rows})


def _signature(body: str) -> str:
    end = re.search(r":=|\bby\b|\bwhere\b", body)
    if end:
        return body[:end.start()].rstrip()
    return body.splitlines()[0].rstrip() if body.splitlines() else ""


def _source_metadata(base: Path) -> tuple[dict[str, str], list[dict]]:
    module_files = {".".join(p.relative_to(base).with_suffix("").parts): str(p.relative_to(base))
                    for p in _project_lean_files(base)}
    declarations: list[dict] = []
    for path, rows, bodies in scan_blueprint(base):
        for row in rows:
            declarations.append({
                **row,
                "file": path,
                "body": bodies[row["name"]],
                "statement": _signature(bodies[row["name"]]),
            })
    return module_files, declarations


def _dependency_files(base: Path, kernel: dict) -> dict:
    """List the files that Lean loaded for each module. Omit uncertain scopes."""
    try:
        # Import-only modules have no rows in the declaration scanner.
        files = {'.'.join(path.relative_to(base).with_suffix('').parts): str(path.relative_to(base))
                 for path in _project_lean_files(base)}
        scopes = {row["module"]: row.get("project_imports") for row in kernel.values()}
        return {files[module]: sorted({files[m] for m in imports})
                for module, imports in scopes.items() if isinstance(imports, list)
                and module in imports and all(m in files for m in imports)}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return {}


def _kernel_targets(base: Path, kernel: dict) -> list[dict]:
    module_files, source_declarations = _source_metadata(base)
    scopes = _dependency_files(base, kernel)
    named_rows: dict[str, list[dict]] = {}
    for identity, row in kernel.items():
        named_rows.setdefault(row.get("name", identity), []).append(row)
    for name, rows in named_rows.items():
        if len(rows) > 1 and any(row.get("sorried") or row.get("kind") == "axiom" for row in rows):
            modules = ", ".join(sorted(str(row.get("module", "unknown")) for row in rows))
            raise ValueError(f"ambiguous unresolved declaration '{name}' is defined in modules: {modules}")
    targets = []
    for identity, row in kernel.items():
        if not (row.get("sorried") or row.get("kind") == "axiom"):
            continue
        name = row.get("name", identity)
        path = module_files.get(row.get("module", ""), "")
        candidates = [
            declaration for declaration in source_declarations
            if (not path or declaration["file"] == path)
            and (name == declaration["name"] or name.endswith("." + declaration["name"]))
        ]
        source = candidates[0] if len(candidates) == 1 else {}
        targets.append({
            **({"dependency_files": scopes[path]} if path in scopes else {}),
            "name": name,
            "display_name": name,
            "kind": row.get("kind", source.get("kind", "theorem")),
            "type_repr": row.get("type_repr", ""),
            "type_contract": row.get("contract"),
            "type_dependencies": list(row.get("type_deps", [])),
            "file": path or source.get("file", ""),
            "line": source.get("line"),
            "end_line": source.get("end_line"),
            "statement": source.get("statement", ""),
            "deps": list(row.get("deps", [])),
        })
    return targets


def _regex_targets(base: Path) -> list[dict]:
    _, declarations = _source_metadata(base)
    unresolved = [row for row in declarations if row["status"] in ("sorry", "axiom")]
    counts: dict[str, int] = {}
    for row in unresolved:
        counts[row["name"]] = counts.get(row["name"], 0) + 1
    ids = {
        (row["file"], row["name"]): (
            row["name"] if counts[row["name"]] == 1 else f'{row["file"]}:{row["name"]}'
        )
        for row in unresolved
    }
    unique_ids = {
        row["name"]: ids[(row["file"], row["name"])]
        for row in unresolved if counts[row["name"]] == 1
    }
    return [{
        "name": ids[(row["file"], row["name"])],
        "display_name": row["name"],
        "kind": row["kind"],
        "file": row["file"],
        "line": row["line"],
        "end_line": row["end_line"],
        "statement": row["statement"],
        "type_repr": row.get("type_repr", ""),
        "type_dependencies": [],
        "deps": [unique_ids[dependency] for dependency in row["deps"] if dependency in unique_ids],
    } for row in unresolved]


def _select_targets(candidates: list[dict], targets: str) -> list[dict]:
    requested = targets.strip()
    if not requested or requested.casefold() == "all":
        return candidates
    selectors = [part.strip() for part in re.split(r"[,\n]", requested) if part.strip()]
    selected: dict[str, dict] = {}
    for selector in selectors:
        normalized_file = selector.removeprefix("./")
        exact = [row for row in candidates if selector == row["name"]]
        file_matches = [row for row in candidates if normalized_file == row["file"]]
        if exact:
            matches = exact
        elif file_matches:
            matches = file_matches
        else:
            short_selector = selector.rsplit(".", 1)[-1]
            matches = [row for row in candidates if short_selector == row["display_name"]
                       or row["name"].endswith("." + selector)]
        if not matches:
            raise ValueError(f"prove target '{selector}' is not an unresolved declaration or Lean file")
        if len(matches) > 1 and not file_matches:
            names = ", ".join(sorted(row["name"] for row in matches))
            raise ValueError(f"prove target '{selector}' is ambiguous; use one of: {names}")
        selected.update((row["name"], row) for row in matches)
    return [row for row in candidates if row["name"] in selected]


def build_prove_dag(project_root: Path, unity_dir: Path, targets: str = "All") -> dict:
    """Mechanically create one prove chunk per unresolved target declaration."""
    project_root = Path(project_root)
    unity_dir = Path(unity_dir)

    # Freeze types only from a successful build and the Prove kernel inspector.
    from .prove import prove_contract
    try:
        build = subprocess.run(["lake", "build"], cwd=project_root, check=False)
    except OSError as exc:
        raise ValueError(f"could not build prove project: {exc}") from exc
    if build.returncode != 0:
        raise ValueError("prove project build failed; cannot freeze original target types")
    kernel, _ = prove_contract.inspect(project_root)
    candidates = _kernel_targets(project_root, kernel)
    selected = _select_targets(candidates, targets)
    selected_ids = {row["name"] for row in selected}

    chunks = []
    for row in selected:
        chunk = {
            "id": row["name"],
            "title": row["display_name"],
            "summary": f'Prove {row["kind"]} {row["display_name"]}.',
            "dependencies": sorted(set(row["deps"]) & selected_ids),
            "status": "pending",
            "statement": row["statement"],
            "kernel_type_repr": row.get("type_repr", ""),
            "type_contract": prove_contract.freeze_contract(row.get("type_contract"), row["name"]),
            "type_dependencies": sorted(set(row.get("type_dependencies", [])))[:48],
            "type": row["kind"],
            "declarations": [row["name"]],
            "lean_decl": row["name"],
            "lean_file": row["file"],
        }
        if row["line"] is not None and row["end_line"] is not None:
            chunk["lean_decl_lines"] = [row["line"], row["end_line"]]
        if "dependency_files" in row:
            chunk["dependency_files"] = row["dependency_files"]
        chunks.append(chunk)

    dag = {"source": "kernel", "chunks": chunks}
    if any("dependency_files" in row for row in chunks):
        from . import worktree
        from .core.runtime import _tracked_tree_matches
        try:
            revision = worktree.main_commit(project_root)
            if _tracked_tree_matches(worktree, project_root, revision):
                dag["dependency_base"] = revision
        except (OSError, RuntimeError, ValueError):
            pass  # An unknown base requires synchronization of all workers.
    unity_dir.mkdir(parents=True, exist_ok=True)
    (unity_dir / "dag.json").write_text(json.dumps(dag, indent=2) + "\n")
    return dag
