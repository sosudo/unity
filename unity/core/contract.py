"""Check source identities, declaration bindings and verification evidence."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from threading import Lock

from . import trial, validation


class Reuse:
    """Keep successful, deterministic checks for one command invocation."""

    def __init__(self):
        self._lock = Lock()
        self._results = {}
        self._remaining = 8 * 1024 * 1024
        self._counts = {}

    def check(self, checker, inputs):
        """Compare complete inputs. Use hashes only for the report."""
        # Both checkers take JSON records from the current Lean inspection.
        # Each returns a success flag and an immutable value on success.
        try:
            data = json.dumps(inputs, ensure_ascii=False, allow_nan=False,
                              sort_keys=True, separators=(",", ":")).encode()
        except (TypeError, ValueError, RecursionError):
            return checker(inputs)[1]
        key = checker, data
        fresh = trial.factor("reuse") == "fresh"
        with self._lock:
            counts = self._counts.setdefault(checker.__name__, dict(fresh=0, reused=0))
            if not fresh and key in self._results:
                counts["reused"] += 1
                self._results[key][1] += 1
                return self._results[key][0]
            counts["fresh"] += 1
        # Bind the producer to the exact bytes used for lookup and replay.
        try:
            snapshot = json.loads(data)
        except (ValueError, RecursionError):
            return checker(inputs)[1]
        passed, value = checker(snapshot)
        if passed and not fresh:
            with self._lock:
                if (key not in self._results and len(self._results) < 1024
                        and len(data) <= self._remaining):
                    self._results[key] = [value, 0]
                    self._remaining -= len(data)
        return value

    def comparisons(self):
        """Repeat each reused check once. Do not use this report for acceptance."""
        with self._lock:
            results, self._results = self._results, {}
            self._remaining = 0
            counts = copy.deepcopy(self._counts)
        if study := getattr(self, "study", None):
            for event in study.events:
                counts.setdefault(event["check"], dict(fresh=0, reused=0))["fresh"] += 1
        rows = []
        for (checker, data), (value, hits) in results.items():
            if hits:
                try:
                    matches = checker(json.loads(data)) == (True, value)
                except Exception:
                    matches = None
                rows.append(dict(check=checker.__name__, inputs_sha256=hashlib.sha256(data).hexdigest(),
                                 reused=hits, matches=matches))
        return dict(counts=counts, comparisons=rows)


def active_reuse():
    """Return the current checks. Never load results from a saved run."""
    from ..measure import _run
    return getattr(_run.get(), "reuse", None)


_revision = ContextVar("verification_revision", default=None)


@contextmanager
def study_revision(base, tree):
    """Identify the candidate by the parent commit and the staged Git tree."""
    token = _revision.set((base, tree))
    try:
        yield
    finally:
        _revision.reset(token)


def active_study():
    """Return the observer only during a prepared comparison of reuse."""
    return getattr(active_reuse(), "study", None)


class ReuseStudy:
    """Compare proposals with fresh checks. Never return a stored result."""

    def __init__(self, header, previous=()):
        self.invocation = header["invocation_id"]
        self.control = header["trial"]["condition"] == "fresh"
        self.scope = self._scope(header)
        self.events = []
        self._lock = Lock()
        self._latest = {}
        self._exact = {}
        if not self.control:
            for row in previous:
                saved = row.get("reuse_study")
                if self.valid(row, saved) and saved["scope_sha256"] == self.scope:
                    for event in saved["events"]:
                        self._remember(event, row["invocation_id"])

    @staticmethod
    def _scope(header):
        """Bind both invocations to the same project, plan, tools and checker policy."""
        return digest({k: header[k] for k in ("command", "run_id", "selection", "trial", "unity",
                                               "study_project_sha256")})

    @classmethod
    def valid(cls, header, saved):
        """Reject partial, changed or foreign records before recovery or reporting."""
        try:
            if (type(saved) is not dict or type(saved["schema"]) is not int or saved["schema"] != 1
                    or saved["invocation_id"] != header["invocation_id"]
                    or header["trial"]["comparison"] != "reuse"
                    or header["trial"]["condition"] not in ("reuse", "fresh")
                    or saved["scope_sha256"] != cls._scope(header)
                    or type(saved["events"]) is not list
                    or saved["sha256"] != digest({k: v for k, v in saved.items() if k != "sha256"})):
                return False
            expected = "_proof_dependencies" if header["command"] == "prove" else "_declaration_meaning"
            for event in saved["events"]:
                known = event["decision"] != "unknown"
                compared = event["decision"] in ("reuse", "invalidate")
                if (event["check"] != expected
                        or event["decision"] not in ("reuse", "invalidate", "fresh", "cold", "unknown")
                        or known and (event["decision"] == "fresh") != (header["trial"]["condition"] == "fresh")
                        or any(type(event[k]) is not int or event[k] < 0
                               for k in ("lookup_ns", "fresh_ns", "comparison_ns"))
                        or any(event[k] is not None and type(event[k]) is not bool
                               for k in ("matches", "fresh_passed", "projection_matches",
                                         "cross_invocation", "cross_revision"))
                        or any((event[k] is not None) != compared for k in ("cross_invocation", "cross_revision"))
                        or any(not re.fullmatch("[a-f0-9]{64}", event[k]) for k in ("task_sha256", "inputs_sha256")
                               if known or event[k] is not None)
                        or any(not validation._REVISION.fullmatch(event[k]) for k in ("base", "tree")
                               if known or event[k] is not None)
                        or (event["fresh_passed"] is not None) != (event["result_sha256"] is not None)
                        or event["result_sha256"] is not None and not re.fullmatch("[a-f0-9]{64}", event["result_sha256"])):
                    return False
                if compared:
                    invocation, base, tree, inputs, result = event["producer"]
                    if (not re.fullmatch(r"[0-9]{19}-[a-f0-9]{32}", invocation)
                            or not all(validation._REVISION.fullmatch(x) for x in (base, tree))
                            or not all(re.fullmatch("[a-f0-9]{64}", x) for x in (inputs, result))
                            or event["cross_invocation"] != (invocation != header["invocation_id"])
                            or event["cross_revision"] != ((base, tree) != (event["base"], event["tree"]))
                            or (event["decision"] == "reuse") != (inputs == event["inputs_sha256"])
                            or event["matches"] != (event["fresh_passed"] and result == event["result_sha256"])):
                        return False
                elif event["producer"] is not None or event["matches"] is not None:
                    return False
            return True
        except (KeyError, ValueError, TypeError, RecursionError):
            return False

    def record(self):
        """Publish only identities, outcomes and durations at the end of an invocation."""
        with self._lock:
            row = dict(schema=1, scope_sha256=self.scope, invocation_id=self.invocation, events=list(self.events))
        return dict(row, sha256=digest(row))

    def _remember(self, event, invocation):
        """Keep exact successes. Use the last success to assess a changed input."""
        if (event["decision"] not in ("unknown", "fresh") and event["fresh_passed"] is True
                and event["projection_matches"] is True):
            self._latest[event["check"], event["task_sha256"]] = event, invocation
            self._exact[event["check"], event["task_sha256"], event["inputs_sha256"]] = event, invocation

    def check(self, checker, task, inputs, fresh):
        """Check the full current input once. Test the recorded projection separately."""
        start = time.monotonic_ns()
        base, tree = _revision.get() or (None, None)
        if not all(isinstance(x, str) and validation._REVISION.fullmatch(x) for x in (base, tree)):
            base = tree = None
        name = checker.__name__
        task_id = key = data = None
        with suppress(ValueError, TypeError, RecursionError):
            if task is not None:
                task_id = validation._digest(validation._encode(task))
            if inputs is not None:
                data = validation._encode(inputs)
                key = validation._digest(data)
        prior = None
        decision = "unknown"
        if base and key and task_id:
            with self._lock:
                prior = self._exact.get((name, task_id, key)) or self._latest.get((name, task_id))
            decision = "fresh" if self.control else "cold"
            if prior:
                decision = "reuse" if key == prior[0]["inputs_sha256"] else "invalidate"
        checked = time.monotonic_ns()
        result = None
        try:
            result = fresh()
            return result[1]
        finally:
            # A failed measurement must not hide or replace a checker exception.
            end = time.monotonic_ns()
            passed = output = projection = matches = None
            if result is not None:
                with suppress(ValueError, TypeError, RecursionError):
                    output = validation._digest(validation._encode(result))
                    passed = result[0]
                    if prior:
                        matches = passed and prior[0]["result_sha256"] == output
                if data is not None:
                    with suppress(Exception):
                        projection = checker(json.loads(data)) == result
            event = dict(check=name, task_sha256=task_id, inputs_sha256=key, base=base, tree=tree,
                         decision=decision, result_sha256=output, fresh_passed=passed, matches=matches,
                         projection_matches=projection, fresh_ns=end-checked, lookup_ns=checked-start,
                         cross_revision=prior and (base, tree) != (prior[0]["base"], prior[0]["tree"]),
                         cross_invocation=prior and prior[1] != self.invocation,
                         producer=prior and [prior[1], prior[0]["base"], prior[0]["tree"],
                                             prior[0]["inputs_sha256"], prior[0]["result_sha256"]])
            with self._lock:
                self._remember(event, self.invocation)
                event["comparison_ns"] = time.monotonic_ns() - end
                self.events.append(event)


def _native_axioms(axioms: list[str]) -> set[str]:
    # Older Lean uses shared reduction axioms. Newer Lean's nativeEqTrue
    # (native_decide, bv_decide, and callers) emits <owner>._native.<tactic>.ax_N.
    # Inspect the actual axiom closure, never tactic words in source/comments.
    """Return the axioms that come from native evaluation."""
    legacy = {"Lean.ofReduceBool", "Lean.ofReduceNat", "Lean.trustCompiler"}
    return {name for name in axioms if name in legacy or
            re.search(r"(?:^|\.)_native(?:\.[^.]+)*\.ax(?:_[0-9]+)+$", name)}


@contextmanager
def measure(timings: dict | None, stage: str):
    """Record the elapsed time even if the check fails. Keep it out of the contract."""
    started = time.monotonic() if timings is not None else 0.0
    try:
        yield
    finally:
        if timings is not None:
            timings[stage] = time.monotonic() - started


def digest(value: object) -> str:
    """Return the SHA-256 hex digest of the value as canonical JSON."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def observe_failure_inputs(hooks, root: Path, contract: dict) -> dict:
    """Return the current hashes to compare with the inputs of a failed check."""
    identity = hooks.source_identity(root)
    return {"main_sha": identity["main_sha"], "source_sha256": identity["source_sha256"],
            "contract_sha256": contract.get("sha256"),
            "environment_sha256": digest(identity["environment"]), "policy_sha256": hooks.policy_hash()}


def _prerequisite_blocker(row: dict, code: str, message: str, required_action: str) -> dict:
    """Build one deterministic blocker record for a source prerequisite."""
    return {"code": code, "prerequisite_id": row.get("id", ""),
            "task_ids": sorted(set(row.get("needed_by", []))), "message": message,
            "required_action": required_action, "deterministic": True}


def prerequisite_blockers(contract: dict, *, completed: set[str], final: bool) -> list[dict]:
    """List unresolved prerequisites during the final check."""
    blockers = []
    if not final:
        return blockers
    spec = contract.get("spec") or {}
    for row in spec.get("prerequisites", []):
        resolution = row.get("resolution") or {}
        kind = resolution.get("kind")
        identifier = row.get("id", "<unnamed>")
        if kind == "unresolved":
            blockers.append(_prerequisite_blocker(row, "prerequisite_unresolved",
                f"Source prerequisite {identifier} remains unresolved (consumers: {', '.join(row['needed_by'])}).",
                "Use refine_chunks prerequisite_resolutions with an exact declaration witness, "
                "a separate provider task, or argument evidence explaining its discharge; retain source citations."))
        elif kind == "argument":
            requirements = {item["id"]: item for item in contract.get("requirements", [])}
            implementing = set(row.get("needed_by", []))
            for argument in spec.get("arguments", []):
                if identifier in argument.get("prerequisites", []):
                    implementing.update(requirements.get(argument["requirement_id"], {}).get("tasks", []))
            missing = implementing - completed
            if not str(resolution.get("rationale", "")).strip() or not implementing:
                blockers.append(_prerequisite_blocker(row, "prerequisite_argument_missing",
                    f"Source prerequisite {identifier} lacks explicit argument evidence.",
                    "Provide a nonempty rationale and retain its consuming argument/requirement mapping."))
            elif missing:
                blockers.append(_prerequisite_blocker(row, "prerequisite_argument_incomplete",
                    f"Source prerequisite {identifier} needs complete proof evidence from: {', '.join(sorted(missing))}.",
                    "Complete the mapped consumer tasks; an inline-evidence rationale does not prove them."))
        elif kind == "task" and resolution.get("task_id") not in completed:
            blockers.append(_prerequisite_blocker(row, "prerequisite_task_incomplete",
                f"Source prerequisite {identifier} provider task {resolution.get('task_id')} is not complete.",
                "Complete the declared provider task, or correct the resolution with actual evidence."))
        elif kind == "library" and resolution.get("declaration") in contract.get("targets", {}):
            blockers.append(_prerequisite_blocker(row, "prerequisite_project_owned",
                f"Source prerequisite {identifier} cites project-owned {resolution['declaration']} as a library.",
                "Use kind=declaration for this exact project witness; do not invent a helper task or self-edge."))
        elif kind not in {"task", "library", "declaration"}:
            blockers.append(_prerequisite_blocker(row, "prerequisite_invalid_resolution",
                f"Source prerequisite {identifier} has an invalid resolution.",
                "Correct its resolution with refine_chunks; no resolution status is model-trusted evidence."))
    return blockers


def _git(root: Path, *args: str) -> str:
    """Run a Git command. Remove spaces and line breaks from both ends of the output."""
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "git inspection failed")
    return result.stdout.strip()


def source_files(hooks, root: Path, *, build_dir: str | None = None) -> list[Path]:
    """List Lean sources and root configuration files in the project."""
    output = (root / build_dir).resolve() if build_dir else None
    if output is not None and (output == root.resolve() or not output.is_relative_to(root.resolve())):
        raise ValueError("project build directory must be strictly inside the project")
    result = []
    for directory, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in hooks._EXCLUDED
                         and (output is None or (Path(directory) / d).resolve() != output))
        if any((Path(directory) / d).is_symlink() for d in dirs):
            raise ValueError("project source directories must not be symlinks")
        for name in sorted(names):
            if name in hooks._EXCLUDED:
                continue
            path = Path(directory) / name
            if path.suffix == ".lean" or (path.parent == root and name in hooks._CONFIGS):
                if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                    raise ValueError(f"contract source must not be a symlink: {path}")
                result.append(path)
    return sorted(result)


def _file_hashes(
    hooks,
    root: Path, *, build_dir: str | None = None,
    allow_internal_file_symlinks: bool = False,
) -> dict:
    # Lean elaboration can read non-Lean inputs (e.g. include_str). Include all
    # local non-runtime inputs, even when untracked or ignored by Git.
    """Return the SHA-256 of all project input files."""
    result = {}
    output = (root / build_dir).resolve() if build_dir else None
    if output is not None and (output == root.resolve() or not output.is_relative_to(root.resolve())):
        raise ValueError("project build directory must be strictly inside the project")
    for directory, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in hooks._EXCLUDED
                         and (output is None or (Path(directory) / d).resolve() != output))
        if any((Path(directory) / d).is_symlink() for d in dirs):
            raise ValueError("contract input directories must not be symlinks")
        for name in sorted(names):
            if name in hooks._EXCLUDED:
                continue
            path = Path(directory) / name
            source = path
            link = None
            if path.is_symlink():
                if not allow_internal_file_symlinks:
                    raise ValueError(f"contract input must not be a symlink: {path}")
                link = os.readlink(path)
                source = path.resolve(strict=True)
                if not source.is_relative_to(root.resolve()):
                    raise ValueError(f"dependency symlink escapes its package: {path}")
            if not source.is_file():
                raise ValueError(f"contract input must be a regular file: {path}")
            hashed = hashlib.sha256()
            with source.open("rb") as file:
                for block in iter(lambda: file.read(1024 * 1024), b""):
                    hashed.update(block)
            result[str(path.relative_to(root))] = (
                {"symlink": link, "sha256": hashed.hexdigest()}
                if link is not None else hashed.hexdigest()
            )
    return result


def _dependency_file_hashes(hooks, root: Path) -> dict:
    """Hash all dependency files, including internal symlinks."""
    hashes = hooks._file_hashes(root, allow_internal_file_symlinks=True)

    # Without package-local Git metadata, retain every input.
    if not (root / ".git").exists():
        return hashes

    candidates = {
        name for name, value in hashes.items()
        if name.endswith(".hash")
        and name[:-5] in hashes
        and isinstance(value, str)  # Regular file, not a symlink.
    }
    if not candidates:
        return hashes

    try:
        result = subprocess.run(
            ["git", "check-ignore", "--stdin", "-z"],
            cwd=root,
            input=b"".join(
                os.fsencode(name) + b"\0" for name in sorted(candidates)
            ),
            capture_output=True,
            check=False,
        )
    except OSError:
        return hashes

    if result.returncode not in (0, 1):
        return hashes

    ignored = {
        os.fsdecode(name)
        for name in result.stdout.split(b"\0") if name
    } & candidates

    for name in ignored:
        # Keep the underlying input; handle nested .hash files conservatively.
        if name[:-5] not in ignored:
            del hashes[name]

    return hashes


def _dependencies(hooks, root: Path, *, project: bool) -> dict:
    """Read the Lake manifest and calculate a source digest for each dependency."""
    manifest_path = root / "lake-manifest.json"
    if not manifest_path.exists():
        return {}
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, ValueError) as exc:
        raise hooks.ContractEnvironmentError("cannot inspect Lake dependency manifest") from exc
    package_dir = root / manifest.get("packagesDir", ".lake/packages")
    if project:
        decoded = []
        directories = set()
        for package in manifest.get("packages", []):
            try:
                name = package["name"]
                directory_name = hooks._dependency_directory_name(name)
                if directory_name in directories:
                    raise ValueError("ambiguous duplicate Lake package directory name")
                directories.add(directory_name)
                decoded.append((package, name, directory_name))
            except (KeyError, TypeError, ValueError) as exc:
                raise hooks.ContractEnvironmentError(f"Cannot decode Lake dependency name: {exc}") from exc

    result = {}
    for entry in (decoded if project else manifest.get("packages", [])):
        if project:
            package, name, directory_name = entry
        else:
            package = entry
            name = package["name"]
        if package.get("type") == "path":
            directory = root / package["dir"]
        else:
            directory = package_dir / (directory_name if project else name)
        try:
            directory = directory.resolve()
            if not directory.is_dir():
                raise ValueError(f"missing dependency source: {name}")
            hashes = hooks._dependency_file_hashes(directory)
        except (OSError, ValueError, RuntimeError) as exc:
            raise hooks.ContractEnvironmentError(
                f"Cannot fingerprint dependency {name}: {exc}"
            ) from exc
        result[name] = {"path": str(directory), "sources": digest(hashes)}
    return result


def _source_dependencies(hooks, root: Path) -> dict:
    """Calculate a source digest for each package in the Lake manifest."""
    return _dependencies(hooks, root, project=False)


def environment_identity(hooks, jobs, root: Path) -> dict:
    """Return the Lean version, the configuration file hashes and the dependency fingerprints."""
    version = jobs.run(root, ["lake", "env", "lean", "--version"], cwd=root,
                             owner="Unity", task_id="contract", serialize_build=True)
    if version.returncode:
        raise ValueError("cannot determine Lean toolchain identity")
    return {
        "lean_version": version.stdout.strip(),
        "config": {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                   for name in sorted(hooks._CONFIGS) if (root / name).exists()},
        "dependencies": hooks._dependencies(root),
    }


def workspace_layout(hooks, workspace, root: Path) -> dict:
    """Find the Lake build directory and the module for each Lean file."""
    executable = workspace._executable(root)
    layout = workspace.discover(root, ["--layout-only"], executable=executable)
    files = [str(path.relative_to(root))
             for path in hooks.source_files(root, build_dir=layout["build_dir"])
             if path.suffix == ".lean" and path.name != "lakefile.lean"]
    data = workspace.discover(root, files, executable=executable)
    if data.get("issues") or not isinstance(data.get("modules"), dict):
        raise ValueError("Lake module inspection returned errors")
    return data


def module_for_file(hooks, root: Path, filename: str, modules: dict | None = None) -> str:
    """Return the Lake module that owns a project Lean file."""
    path = Path(filename)
    if (path.is_absolute() or path.suffix != ".lean" or ".." in path.parts
            or any(part in hooks._EXCLUDED for part in path.parts)
            or any(part.startswith("-") for part in path.parts)
            or path.name == "lakefile.lean"):
        raise ValueError(f"invalid formalization source file: {filename}")
    if not (root / path).is_file():
        raise ValueError(f"missing formalization scaffold: {filename}")
    modules = hooks.workspace_modules(root) if modules is None else modules
    if filename not in modules:
        raise ValueError(f"source file is not owned by a configured Lake library/executable: {filename}")
    return modules[filename]


def _inspect_environment(
    hooks, cache_api, jobs, native, pipeline, root: Path, tasks: list[dict], *,
    project: bool, layout: dict | None, timings: dict | None,
    external_declarations: list[str] | None, prerequisite_declarations: list[str] | None,
    _compiled_before: dict | None, _inventory_only: bool = False,
    module_context: list[str] | None = None, _optional_evidence: bool = False,
) -> dict:
    """Read the cache or run the Lean inspector. Check the evidence for each declaration."""
    if project:
        layout = hooks.workspace_layout(root) if layout is None else layout
        if layout.get("project_scope") == "changes" and module_context is None:
            return hooks._inspect_contexts(root, tasks, layout=layout, timings=timings,
                external_declarations=external_declarations,
                prerequisite_declarations=prerequisite_declarations, inventory_only=_inventory_only)
        if module_context is not None and (len(module_context) != 1
                or module_context[0] not in layout["modules"].values()):
            raise ValueError("inspection requires one actual project-owned module context")
        modules = sorted(set(module_context if module_context is not None else _verification_modules(layout).values()))
        owned = sorted(set(layout["modules"].values())) if module_context is not None else modules
    else:
        modules = sorted(set((hooks.workspace_modules(root) if layout is None else layout["modules"]).values()))
    names = [task["lean_decl"] for task in tasks]
    requested_externals = external_declarations or []
    if (not isinstance(requested_externals, list)
            or any(not isinstance(name, str) or not name.strip() or name.startswith("-") for name in requested_externals)):
        raise ValueError("external declarations require exact nonempty names")
    externals = sorted(set(requested_externals))
    witnesses = prerequisite_declarations or []
    if (not isinstance(witnesses, list)
            or any(not isinstance(name, str) or not name.strip() or name.startswith("-") for name in witnesses)):
        raise ValueError("prerequisite declarations require exact nonempty names")
    witnesses = sorted(set(witnesses))
    if (not names and not _inventory_only) or not modules:
        raise ValueError("formal contract has no declarations/modules")
    native_timings = {} if timings is not None else None
    job_timings = {} if timings is not None else None
    if timings is not None:
        timings["native_helper"] = native_timings
        timings["inspector_job"] = job_timings
    executable = native.executable(
        root, hooks.inspector, name="contract", timings=native_timings,
    )
    cache_key, cache_identity, cache_before, cached = None, None, None, None
    # Real projects have Git identity. Incomplete environments and unavailable
    # cache observations always use the normal inspector, never fail open.
    if (root / ".git").exists():
        try:
            cache_identity = hooks.source_identity(root, layout=layout)
            cache_key = digest({
                "version": 2 if project else 1, "source": cache_identity["source_sha256"],
                "environment": cache_identity["environment"], "policy": hooks.policy_hash(),
                "executable": hashlib.sha256(executable.read_bytes()).hexdigest(),
                "modules": modules, "targets": sorted(names), "externals": externals, "witnesses": witnesses,
                **({"owned": owned, "optional_evidence": _optional_evidence,
                    "scope_sha256": layout.get("scope_sha256"), "inventory_only": _inventory_only}
                   if project else {}),
            })
            cached, cache_before = cache_api.lookup(root, cache_key)
            if _compiled_before is not None:
                cached, cache_before = None, _compiled_before
        except (OSError, ValueError, KeyError, TypeError):
            cache_key = None
    if timings is not None:
        timings["inspection_cache_hit"] = cached is not None
    with measure(timings, "inspector_seconds"):
        result = (subprocess.CompletedProcess([], 0, json.dumps(cached), "") if cached is not None else jobs.run(
            root, ["lake", "env", str(executable), *modules, "--", *names,
                   *(["--external", *externals] if externals else []),
                   *(["--prerequisite", *witnesses] if witnesses else []),
                   *(["--owned", *owned] if project and module_context is not None else []),
                   *(["--source-ranges"] if pipeline == "formalize" and module_context is not None and _inventory_only else []),
                   *(["--optional-evidence"] if _optional_evidence else []),
                   *(["--inventory-only"] if _inventory_only else [])],
            cwd=root, owner="Unity", task_id="contract", serialize_build=True,
            timings=job_timings,
        ))
    inventory = []

    def failure(message: str, declaration_errors: list[dict] | None = None) -> ValueError:
        """Save the inspection output and return an error with its artifact ID."""
        record = hooks.artifacts.store_text(
            root / ".unity" / "artifacts",
            json.dumps({"returncode": result.returncode, "stdout": result.stdout,
                        "stderr": result.stderr}, ensure_ascii=False),
            kind=f'{pipeline}_inspection', producer="Unity", source="formal contract inspector",
        )
        return hooks.ContractInspectionError(f"{message}; full output: artifact {record['artifact_id']}",
                                       declaration_errors, inventory)

    try:
        data = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        message = "formal contract inspector did not return valid JSON"
        if result.returncode:
            message = "formal contract inspection failed: " + hooks.artifacts.preview_text(
                result.stderr or result.stdout or f"inspector exited {result.returncode}", 2000)
        raise failure(message) from exc
    if not isinstance(data, dict):
        raise failure("formal contract inspector did not return a JSON object")

    def check_inventory() -> None:
        """Check the name, module and kind of each declaration."""
        nonlocal inventory
        inventory = data.get("project_declarations", [])
        if (not isinstance(inventory, list) or any(not isinstance(row, dict)
                or set(row) != {"name", "module", "kind"}
                or not isinstance(row["name"], str) or not row["name"]
                or not isinstance(row["module"], str) or not isinstance(row["kind"], str)
                or row["module"] not in modules
                or row["kind"] not in {"theorem", "def", "opaque", "inductive", "constructor", "recursor", "quot", "axiom"}
                for row in inventory)
                or len({row["name"] for row in inventory}) != len(inventory)):
            inventory = []
            raise failure("formal contract inspector returned invalid declaration inventory")

    # The source inspector checks the inventory before it reads errors.
    # The project inspector can return an error without a full inventory.
    if not project:
        check_inventory()
    issues = data.get("issues", [])
    if not isinstance(issues, list) or any(not isinstance(issue, str) for issue in issues):
        raise failure("formal contract inspector returned invalid issues")
    declaration_errors = data.get("declaration_errors", [])
    if (not isinstance(declaration_errors, list) or any(
            not isinstance(row, dict) or set(row) != {"declaration", "code"}
            or row["declaration"] not in set(names) | set(externals) | set(witnesses)
            or row["code"] not in {"not_found", "project_owned", "not_project_owned"} for row in declaration_errors)):
        raise failure("formal contract inspector returned invalid prerequisite diagnostics")
    if project:
        if issues or result.returncode:
            inventory = data.get("project_declarations", [])
            if not isinstance(inventory, list):
                inventory = []
            raise failure("formal contract inspection failed: " + hooks.artifacts.preview_text(
                "; ".join(issues) or result.stderr or f"inspector exited {result.returncode} without reporting issues", 2000),
                declaration_errors)
        if layout.get("project_scope") in {"libraries", "changes"}:
            # Check actual kernel imports too: a prebuilt artifact must not smuggle
            # an excluded owned module into the native environment as a dependency.
            imported = data.get("imported_modules")
            if (not isinstance(imported, list)
                    or any(not isinstance(name, str) for name in imported)
                    or not set(modules) <= set(imported)):
                raise failure("scoped inspection omitted the actual imported module identities")
            allowed_owned = owned if module_context is not None else modules
            outside = set(imported).intersection(layout["modules"].values()) - set(allowed_owned)
            if outside:
                raise failure("native imports cross the frozen project scope: " + ", ".join(sorted(outside)))
            compiled = data.get("compiled_modules")
            if (not isinstance(compiled, list) or len(compiled) != len(imported)
                    or len(set(imported)) != len(imported)
                    or any(not isinstance(path, str) or not Path(path).is_absolute()
                           or not path.endswith(".olean") for path in compiled)):
                raise failure("scoped inspection omitted native imported-module provenance")
            # Names alone cannot classify unmatched project files or stale local
            # artifacts as external dependencies. Use the native resolver's actual
            # paths, exempting only manifest-pinned dependency directories.
            dependencies = (cache_identity["environment"]["dependencies"] if cache_identity is not None
                            else hooks._dependencies(root))
            dependency_roots = [Path(row["path"]).resolve() for row in dependencies.values()]
            project_root, build_root = root.resolve(), (root / layout["build_dir"]).resolve()
            for module, filename in zip(imported, compiled):
                path = Path(filename).resolve()
                in_build = path.is_relative_to(build_root)
                in_project = path.is_relative_to(project_root) and not any(
                    path.is_relative_to(directory) for directory in dependency_roots)
                if (module not in allowed_owned and (in_build or in_project)) or (module in allowed_owned and not in_build):
                    raise failure("native module provenance crosses the frozen project scope: " + module)
        check_inventory()
    else:
        if issues:
            raise failure("formal contract inspection failed: " + hooks.artifacts.preview_text("; ".join(issues), 2000),
                          declaration_errors)
        if result.returncode:
            raise failure("formal contract inspection failed: " + hooks.artifacts.preview_text(
                result.stderr or f"inspector exited {result.returncode} without reporting issues", 2000))
    if set(data.get("targets", {})) != set(names):
        raise failure("formal contract inspection incomplete: target declarations do not match")
    external_records = data.get("external_declarations", {})
    if (not isinstance(external_records, dict)
            or (set(external_records) - set(externals) if _optional_evidence
                else set(external_records) != set(externals))):
        raise failure("formal contract inspection omitted requested external declarations")
    for name, row in external_records.items():
        if (not isinstance(row, dict) or row.get("name") != name
                or not isinstance(row.get("module"), str) or not row["module"]
                or row["module"] in (owned if project else modules) or not isinstance(row.get("type"), list)
                or row.get("target_kind") not in {"theorem", "def", "opaque", "inductive", "constructor", "recursor", "quot", "axiom"}
                or not isinstance(row.get("level_params"), list)
                or not isinstance(row.get("signature"), str) or not row["signature"].strip()
                or not isinstance(row.get("axioms"), list)):
            raise failure(f"incomplete kernel evidence for external declaration {name}")
    data["external_declarations"] = external_records
    witness_records = data.get("prerequisite_declarations", {})
    if (not isinstance(witness_records, dict)
            or (set(witness_records) - set(witnesses) if _optional_evidence
                else set(witness_records) != set(witnesses))):
        raise failure("formal contract inspection omitted requested prerequisite declarations")
    for name, row in witness_records.items():
        if (not isinstance(row, dict) or row.get("name") != name
                or not isinstance(row.get("module"), str) or not row["module"]
                or not isinstance(row.get("type"), list)
                or row.get("target_kind") not in {"theorem", "def", "opaque", "inductive", "constructor", "recursor", "quot", "axiom"}
                or not isinstance(row.get("level_params"), list)
                or not isinstance(row.get("signature"), str) or not row["signature"].strip()
                or not isinstance(row.get("meanings"), dict)
                or not isinstance(row.get("proof_dependencies"), list)
                or not isinstance(row.get("axioms"), list)):
            raise failure(f"incomplete kernel evidence for prerequisite declaration {name}")
    data["prerequisite_declarations"] = witness_records
    if any(not isinstance(data.get(key), list)
           for key in ("project_axioms", "project_sorries", "project_used_axioms")):
        raise failure("formal contract inspector omitted project-wide axiom/placeholder audit")
    if _inventory_only:
        records = data.get("project_records")
        if (not isinstance(records, dict) or set(records) != {row["name"] for row in inventory}
                or any(not isinstance(row, dict) or row.get("name") != name
                       or not isinstance(row.get("type"), list)
                       or not isinstance(row.get("level_params"), list)
                       or not isinstance(row.get("is_internal_detail"), bool)
                       or not isinstance(row.get("direct_dependencies"), list)
                       or any(not isinstance(dep, str) for dep in row.get("direct_dependencies", []))
                       or not isinstance(row.get("declaration_meaning"), dict)
                       or "proof_body" not in row
                       or (row["proof_body"] is not None and not isinstance(row["proof_body"], list))
                       or row.get("module") not in modules
                       or not any(item["name"] == name and item["module"] == row.get("module")
                                  and item["kind"] == row.get("target_kind") for item in inventory)
                       or row.get("target_kind") not in {
                           "theorem", "def", "opaque", "inductive", "constructor", "recursor", "quot", "axiom"}
                       for name, row in records.items())):
            raise failure("formal contract inspector omitted complete project preservation records")
    if timings is not None:
        timings["kernel_ms"] = data.get("timings_ms", {})
    compiled = cache_before if cached is not None else None
    if cache_key is not None and cached is None:
        try:
            if hooks.source_identity(root) == cache_identity:
                compiled = cache_api.publish(root, cache_key, data, cache_before)
        except cache_api.CacheUnavailable as exc:
            if _compiled_before is None:
                # Cache storage is optional. Only when its path hint cannot be
                # saved, import once more with this known closure hashed first.
                if timings is not None:
                    timings["cache_unavailable_reinspection"] = True
                if project:
                    return hooks.inspect_environment(root, tasks, layout=layout, timings=timings,
                        external_declarations=external_declarations,
                        prerequisite_declarations=prerequisite_declarations, _compiled_before=exc.identity,
                        _inventory_only=_inventory_only, module_context=module_context,
                        _optional_evidence=_optional_evidence)
                else:
                    return hooks.inspect_environment(root, tasks, layout=layout, timings=timings,
                        external_declarations=external_declarations,
                        prerequisite_declarations=prerequisite_declarations, _compiled_before=exc.identity)
        except (OSError, ValueError):
            pass
    if module_context is not None and compiled is None and _compiled_before is None and cache_key is not None:
        # The shared import hint may describe a different sibling context. Pin
        # this actual closure and inspect once more so multi-context checks can
        # obtain receipts without requiring a later candidate to warm a cache.
        try:
            observed = cache_api.compiled_identity(data["compiled_modules"])
        except (OSError, ValueError, KeyError, TypeError):
            observed = None
        if observed is not None:
            return hooks.inspect_environment(root, tasks, layout=layout, timings=timings,
                external_declarations=external_declarations,
                prerequisite_declarations=prerequisite_declarations, _compiled_before=observed,
                _inventory_only=_inventory_only, module_context=module_context,
                _optional_evidence=_optional_evidence)
    data["compiled_receipt"] = cache_api.compiled_receipt(root, compiled)
    return data


def source_inspect_environment(hooks, cache_api, jobs, native, pipeline, root: Path, tasks: list[dict], *, layout: dict | None = None,
                        timings: dict | None = None,
                        external_declarations: list[str] | None = None,
                        prerequisite_declarations: list[str] | None = None,
                        _compiled_before: dict | None = None) -> dict:
    # Import every project module: generated/private dependencies are inspected by
    # the Lean helper, not filtered through the web blueprint presentation model.
    """Check the declarations in all project modules."""
    return _inspect_environment(
        hooks, cache_api, jobs, native, pipeline, root, tasks, project=False, layout=layout,
        timings=timings, external_declarations=external_declarations,
        prerequisite_declarations=prerequisite_declarations, _compiled_before=_compiled_before,
    )


def _alpha_binders(value):
    """Replace binder names in lambda, forall and let terms with anonymous names."""
    if isinstance(value, dict):
        return {key: _alpha_binders(item) for key, item in value.items()}
    if not isinstance(value, list):
        return value
    result = [_alpha_binders(item) for item in value]
    if (result and isinstance(result[0], str)
            and len(result) == {"lam": 5, "forallE": 5, "letE": 6}.get(result[0])
            and isinstance(result[1], list) and result[1]
            and isinstance(result[1][0], str)
            and result[1][0] in {"anonymous", "str", "num"}):
        result[1] = ["anonymous"]
    return result


def _semantic_record(record: dict, *, fingerprint_version: int = 1) -> dict:
    """Remove axioms, signature and proof dependencies from a declaration record."""
    if fingerprint_version not in {1, 2}:
        raise ValueError("unsupported semantic fingerprint version")
    result = {key: value for key, value in record.items()
              if key not in {"axioms", "signature", "proof_dependencies"}}
    return _alpha_binders(result) if fingerprint_version == 2 else result


def _declaration_meaning(inputs):
    """Check the type and the definitions that give it meaning."""
    _, version, expected, semantic = inputs
    fingerprint = digest(semantic if version == 1 else _semantic_record(semantic, fingerprint_version=version))
    hole = '"sorryAx"' in json.dumps(semantic)
    return not hole and fingerprint == expected, (fingerprint, hole)


def _check_meaning(task, row, version, expected, reuse):
    """Use only a complete Lean record for an adopted target with a known fingerprint."""
    inputs = [task, version, expected, _semantic_record(row)]
    study = active_study() if reuse is not None else None
    complete = (
        reuse is not None and type(version) is int and version in (1, 2)
        and isinstance(expected, str) and re.fullmatch("[0-9a-f]{64}", expected)
        and (study is None or "lean_decl" in task)
        and row.get("name") == task["lean_decl"] and isinstance(row.get("module"), str) and row["module"]
        and row.get("target_kind") in ("theorem", "def", "opaque", "inductive", "constructor", "recursor", "quot")
        and isinstance(row.get("type"), list) and row["type"]
        and isinstance(row.get("level_params"), list) and isinstance(row.get("meanings"), dict)
        and isinstance(row.get("proof_dependencies"), list) and isinstance(row.get("axioms"), list)
    )
    if study is not None:
        output = [task.get("task_id"), task.get("lean_decl")]
        complete = complete and all(isinstance(v, str) and v for v in (*output, task.get("lean_file")))
        return study.check(_declaration_meaning, output, inputs if complete else None,
                           lambda: _declaration_meaning([task, version, expected, _semantic_record(row)]))
    if complete:
        return reuse.check(_declaration_meaning, inputs)
    return _declaration_meaning(inputs)[1]


def _external_records(hooks, records: dict, *, fingerprint_version: int = 1) -> dict:
    """Add a semantic fingerprint to each external declaration record."""
    result = {}
    for name, row in records.items():
        if row.get("target_kind") == "axiom" or set(row["axioms"]) - hooks.AXIOMS:
            raise hooks.ContractInspectionError(f"external prerequisite {name} depends on forbidden axioms",
                                          [{"declaration": name, "code": "forbidden_axioms"}])
        result[name] = {**row, "fingerprint": digest(_semantic_record(row, fingerprint_version=fingerprint_version))}
    return result


def _build_sources(
    hooks, jobs, pipeline, root: Path, *, project: bool, full: bool, layout: dict | None,
    task_id: str, timings: dict | None, baseline: dict | None = None, tasks: list[dict] | None = None,
) -> dict:
    """Build the selected modules. Save the inputs only if all commands succeed."""
    layout = hooks.workspace_layout(root) if layout is None else layout
    if project:
        if baseline and baseline.get("project_scope") == "changes" and tasks:
            pipeline_delta = hooks._load_pipeline_delta()
            layout = pipeline_delta.apply(root, layout, baseline, tasks=tasks)
        else:
            layout = hooks.scoped_layout(root, layout, baseline)
        selected = _verification_modules(layout)
        modules = sorted(set(selected.values()))
    else:
        modules = sorted(set(layout["modules"].values()))
    auxiliary = digest({name: value for name, value in hooks._file_hashes(root, build_dir=layout["build_dir"]).items()
                        if Path(name).suffix != ".lean"})
    receipt_path = root / ".unity" / f'{pipeline}-build-inputs.json'
    if project:
        receipt = {"auxiliary": auxiliary, "modules": selected,
                   **({"scope_sha256": layout["scope_sha256"]} if "scope_sha256" in layout else {})}
    else:
        receipt = {"auxiliary": auxiliary, "modules": layout["modules"]}
    try:
        previous = json.loads(receipt_path.read_text())
    except (OSError, ValueError):
        previous = None
    if previous != receipt:
        # include_str/custom elaboration inputs are not necessarily Lake trace
        # dependencies. Invalidate only the exact root-project module traces;
        # never clean shared Mathlib/dependency build directories.
        directory = (root / layout["build_dir"]).resolve()
        if directory == root.resolve() or not directory.is_relative_to(root.resolve()):
            raise ValueError("project build directory must be strictly inside the project")

        def remove_trace(filename) -> None:
            """Delete the specified trace file only if it is in the project build directory."""
            trace = root / filename
            if trace.suffix != ".trace" or not trace.resolve().is_relative_to(directory):
                raise ValueError("unsafe project module trace path")
            trace.unlink(missing_ok=True)

        if project:
            for module, filename in layout["traces"].items():
                if module not in modules:
                    continue
                remove_trace(filename)
        else:
            for filename in layout["traces"].values():
                remove_trace(filename)
    # Named module facets guarantee freshness even if a lakefile's default target
    # does not include the theorem module. The full default build is optional.
    # An unqualified default build can include explicitly excluded executables.
    # Module facets use Lake's normal dependency graph, so a required broken
    # build tool is still a real failure, never an ignored optional failure.
    if project and layout.get("project_scope") == "libraries":
        libraries = layout.get("libraries", [])
        if not libraries or not modules:
            raise ValueError("library-scoped build has no verified library modules")
        defaults = [["lake", "build", *libraries]] if full else []
    else:
        defaults = [["lake", "build"]] if full else []
    commands = defaults + (
        [["lake", "--rehash", "build", *[f"+{module}" for module in modules]]] if modules else [])
    outputs = []
    for command in commands:
        job_timings = {} if timings is not None else None
        if project:
            stage = "default_build" if command in defaults else "module_build"
        else:
            stage = "default_build" if command == ["lake", "build"] else "module_build"
        if timings is not None:
            timings[stage] = job_timings
        result = jobs.run(root, command, cwd=root, owner="Unity", task_id=task_id,
                                serialize_build=True, timings=job_timings)
        outputs.append(" ".join(command) + "\n" + result.stdout + "\n" + result.stderr)
        if result.returncode:
            return {"returncode": result.returncode, "output": "\n".join(outputs)}
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = receipt_path.with_name(f".{pipeline}-build-inputs-{uuid.uuid4().hex}.json")
    temporary.write_text(json.dumps(receipt, sort_keys=True) + "\n")
    os.replace(temporary, receipt_path)
    return {"returncode": 0, "output": "\n".join(outputs)}


def source_build_sources(hooks, jobs, pipeline, root: Path, *, full: bool = False, layout: dict | None = None,
                  task_id: str = "contract", timings: dict | None = None) -> dict:
    """Use Lake to build the Lean modules of the project."""
    return _build_sources(hooks, jobs, pipeline, root, project=False, full=full, layout=layout,
                          task_id=task_id, timings=timings)


def source_freeze_formal_contract(hooks, pipeline, paths, dag: dict) -> dict:
    """Build and inspect the chunker scaffold and freeze a version 2 formal contract."""
    root = paths.project_root
    chunks = dag["chunks"]
    state_api = hooks._load_state_api()
    source = state_api.formal_source(state_api.load_state(paths.forum))
    if (not source or dag.get("solution_candidate") != source["candidate_id"]
            or dag.get("solution_sha256") != source["sha256"]):
        raise ValueError("scaffold must target the current supplied-source snapshot")
    requirements = hooks.normalize_requirements(dag["requirements"], chunks,
                                         {row["ref_id"] for row in source["source_refs"]})
    spec = hooks.normalize_spec(dag.get("spec"), source=source, requirements=requirements, tasks=chunks)
    modules = hooks.workspace_modules(root)
    for chunk in chunks:
        hooks.module_for_file(root, chunk.get("lean_file", ""), modules)
    before = hooks.source_identity(root)
    build = hooks.build_sources(root)
    if build["returncode"]:
        raise ValueError("Lean specification scaffold failed to build: " +
                         hooks.artifacts.preview_text(build["output"], 3000))
    inspection = hooks.inspect_environment(root, chunks, external_declarations=hooks.library_declarations(spec))
    targets = inspection["targets"]
    externals = hooks._external_records(inspection["external_declarations"])
    if hooks.source_identity(root) != before:
        raise ValueError("source or dependencies changed while freezing the formal contract")
    for chunk in chunks:
        row = targets[chunk["lean_decl"]]
        if row["module"] != hooks.module_for_file(root, chunk["lean_file"], modules):
            raise ValueError(f"scaffold declaration is not in {chunk['lean_file']}")
        if row["target_kind"] == "axiom":
            raise ValueError("use theorem proof holes in the scaffold, not axiom declarations")
        semantic = _semantic_record(row)
        if '"sorryAx"' in json.dumps(semantic):
            raise ValueError("specification types and meaning-bearing definitions must not contain sorry")
        if set(row["axioms"]) - hooks.AXIOMS - {"sorryAx"}:
            raise ValueError("specification uses an unexpected axiom")
    body = {
        "version": 2,
        "solution_candidate": dag["solution_candidate"],
        "solution_sha256": dag["solution_sha256"],
        "requirements": requirements,
        "spec": spec,
        "spec_sha256": digest(spec),
        "external_declarations": externals,
        "environment": before["environment"],
        "scaffold_source_sha256": before["source_sha256"],
        "targets": {name: {"target_kind": row["target_kind"], "module": row["module"],
                           "fingerprint": digest(_semantic_record(row))}
                    for name, row in targets.items()},
    }
    # Commit only source/build configuration, never run state or arbitrary files.
    filenames = [str(path.relative_to(root)) for path in hooks.source_files(
        root, build_dir=hooks.workspace_layout(root)["build_dir"],
    )]
    unrelated_staged = set(hooks._git(root, "diff", "--cached", "--name-only").splitlines()) - set(filenames)
    if unrelated_staged:
        raise ValueError("cannot checkpoint scaffold with unrelated staged files: " +
                         ", ".join(sorted(unrelated_staged)))
    unrelated_dirty = set(hooks._git(root, "diff", "--name-only").splitlines()) - set(filenames)
    if unrelated_dirty:
        raise ValueError("cannot checkpoint scaffold with unrelated tracked changes: " +
                         ", ".join(sorted(unrelated_dirty)))
    hooks._git(root, "add", "--", *filenames)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=root).returncode:
        hooks._git(root, "commit", "-m", f'UNITY: freeze {pipeline} formal specification')
    after = hooks.source_identity(root)
    if after != {**before, "main_sha": after["main_sha"]}:
        raise ValueError("source changed while committing the formal specification")
    body["scaffold_main_sha"] = after["main_sha"]
    contract = {**body, "sha256": digest(body)}
    record = hooks.artifacts.store_text(paths.artifacts, json.dumps({"contract": contract,
                                  "declarations": targets}, sort_keys=True) + "\n",
                                  kind=f'{pipeline}_formal_contract', producer="Unity")
    contract["artifact_id"] = record["artifact_id"]
    return contract


def _seal_contract(contract: dict) -> dict:
    """Return a deep copy of the contract with a new SHA-256 digest."""
    body = {key: copy.deepcopy(value) for key, value in contract.items()
            if key not in {"sha256", "artifact_id"}}
    return {**body, "sha256": digest(body)}


def prepare_source_contract(hooks, state_api, paths, dag: dict, *, state: dict | None = None,
                            environment: dict | None = None, main_sha: str | None = None) -> dict:
    """Build a sealed version 3 contract from an informal plan."""

    state = state_api.load_state(paths.forum) if state is None else state
    source = state_api.formal_source(state)
    if (not source or dag.get("solution_candidate") != source["candidate_id"]
            or dag.get("solution_sha256") != source["sha256"]):
        raise ValueError("informal plan must target the current supplied-source snapshot")
    chunks = dag["chunks"]
    requirements = hooks.normalize_requirements(dag["requirements"], chunks,
                                         {row["ref_id"] for row in source["source_refs"]})
    spec = hooks.normalize_spec(dag.get("spec"), source=source, requirements=requirements,
                          tasks=chunks, allow_unresolved=True)
    previous_contract = state.get("formalization", {}).get("contract") or {}
    contract = hooks._seal_contract({
        "version": 3,
        "fingerprint_version": previous_contract.get("fingerprint_version", 1) if previous_contract else 2,
        **({"representation_review_policy": previous_contract.get("representation_review_policy", 1)}
           if not previous_contract or "representation_review_policy" in previous_contract else {}),
        "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"],
        "requirements": requirements, "spec": spec, "spec_sha256": digest(spec),
        "environment": hooks.environment_identity(paths.project_root) if environment is None else environment,
        "source_main_sha": hooks._git(paths.project_root, "rev-parse", "HEAD") if main_sha is None else main_sha,
        "obligation_ids": sorted(row.get("task_id", row.get("id")) for row in chunks),
        "bindings": {}, "targets": {}, "external_declarations": {}, "prerequisite_declarations": {},
    })
    return contract


def initialize_source_contract(hooks, pipeline, paths, dag: dict) -> dict:
    """Prepare a source contract and store it as an artifact."""
    contract = hooks.prepare_source_contract(paths, dag)
    record = hooks.artifacts.store_text(paths.artifacts, json.dumps({"contract": contract}, sort_keys=True) + "\n",
                                  kind=f'{pipeline}_source_contract', producer="Unity")
    return {**contract, "artifact_id": record["artifact_id"]}


def _invalidate_bindings(hooks, contract: dict, task_ids: set[str], *, project: bool) -> tuple[dict, set[str]]:
    """Remove the bindings of all affected tasks and update the contract digest."""
    result = copy.deepcopy(contract)
    if project:
        # Reopening withdraws semantic acceptance, not the fact that the controller
        # already admitted these exact outputs to the project. Never derive this
        # provenance from submissions, reservations, or model-written history.
        result["adopted_outputs"] = hooks.adopted_output_records(contract)
    affected = set(task_ids)
    bindings = result.get("bindings", {})
    targets = result.get("targets", {})
    while True:
        names = {output["declaration"] for key in affected for output in bindings.get(key, [])}
        added = {key for key, outputs in bindings.items()
                 if any(names.intersection(
                     targets.get(output["declaration"], {}).get("meaning_dependencies", [])
                     + targets.get(output["declaration"], {}).get("verification_dependencies", []))
                     for output in outputs)} - affected
        if not added:
            break
        affected.update(added)
    removed_names = {output["declaration"] for key in affected for output in bindings.get(key, [])}
    result["bindings"] = {key: outputs for key, outputs in bindings.items() if key not in affected}
    result["targets"] = {name: row for name, row in targets.items() if name not in removed_names}
    if "prerequisite_declarations" in result:
        reopened_witnesses = {row["resolution"]["declaration"]
                              for row in result.get("spec", {}).get("prerequisites", [])
                              if row["resolution"]["kind"] == "declaration"
                              and set(row.get("needed_by", [])).intersection(affected)}
        result["prerequisite_declarations"] = {
            name: row for name, row in result["prerequisite_declarations"].items()
            if name not in reopened_witnesses
            and not removed_names.intersection({name} | set(row.get("meanings", {}))
                                                | set(row.get("proof_dependencies", [])))
        }
    return (hooks._seal_contract(result) if project else _seal_contract(result)), affected


def source_invalidate_bindings(contract: dict, task_ids: set[str]) -> tuple[dict, set[str]]:
    """Remove the bindings and targets of the specified tasks and all dependent tasks."""
    return _invalidate_bindings(None, contract, task_ids, project=False)


def _binding_tasks(contract: dict) -> list[dict]:
    """Return one task record for each adopted output binding in the contract."""
    return [{"task_id": task_id, "lean_decl": output["declaration"], "lean_file": output["file"]}
            for task_id, outputs in contract.get("bindings", {}).items() for output in outputs]


def output_manifest_blockers(hooks, contract: dict, *, task_ids: set[str], task_id: str,
                             proposed_outputs: list[dict]) -> list[dict]:
    """Check a proposed output manifest for a task."""
    if contract.get("version") != 3:
        return []

    def blocked(code: str, message: str, action: str, **details) -> list[dict]:
        """Return the reason for the block and the action to correct it."""
        return [{"code": code, "prerequisite_id": "", "task_ids": [task_id] if task_id in task_ids else [],
                 "message": message, "required_action": action, "deterministic": True, **details}]

    if task_id not in task_ids or not isinstance(proposed_outputs, list) or not proposed_outputs:
        return blocked("output_manifest_invalid", "candidate outputs require a current task and nonempty declaration/file list",
                       "Provide exact current-task declaration/file outputs.")
    names = []
    for row in proposed_outputs:
        if (not isinstance(row, dict) or set(row) != {"declaration", "file"}
                or any(not isinstance(value, str) or not value.strip() or value != value.strip()
                       for value in row.values()) or row["declaration"].startswith("-")):
            return blocked("output_manifest_invalid", "candidate outputs require exact declaration and file names",
                           "Correct each output to an exact declaration/file pair.")
        names.append(row["declaration"])
    if len(set(names)) != len(names):
        return blocked("output_manifest_duplicate", "candidate outputs repeat declarations",
                       "List each declaration once in the output manifest.")
    try:
        outputs = hooks.normalize_outputs(proposed_outputs)
    except ValueError as exc:
        return blocked("output_manifest_invalid", str(exc), "Provide normalized project-relative Lean output files.")
    bindings = contract.get("bindings", {})
    try:
        if (not isinstance(bindings, dict) or set(bindings) - task_ids
                or not isinstance(contract.get("targets"), dict)):
            raise ValueError("invalid binding owners")
        adopted = {owner: hooks.normalize_outputs(rows) for owner, rows in bindings.items()}
        all_names = [row["declaration"] for rows in adopted.values() for row in rows]
        if (any(not rows for rows in adopted.values()) or len(set(all_names)) != len(all_names)
                or set(all_names) != set(contract.get("targets", {}))):
            raise ValueError("invalid binding identities")
    except (ValueError, TypeError, KeyError):
        return blocked("contract_bindings_invalid", "source contract has inconsistent adopted output bindings",
                       "Restore the consistent controller-owned contract snapshot; do not rewrite verification records.")
    owners = {row["declaration"]: owner for owner, rows in adopted.items() for row in rows}
    if any(owners.get(name, task_id) != task_id for name in names):
        return blocked("output_ownership_conflict", "candidate output already belongs to another source obligation",
                       "Reference existing outputs as prerequisites; do not claim another source obligation's output.")
    if task_id in adopted and adopted[task_id] != outputs:
        return blocked("output_manifest_changed", "adopted output manifest changed; explicitly revise the node before replacing it",
                       "Restore the adopted manifest or use refine_chunks with reopen_representations before replacing it.",
                       expected_outputs=adopted[task_id], proposed_outputs=outputs)
    return []


def _check_incremental_contract(
    hooks, jobs, root: Path, contract: dict, tasks: list[dict], *, project: bool,
    completed: set[str], proposed_outputs: list[dict] | None, task_id: str | None,
    stage: str, final: bool, layout: dict | None, environment: dict | None, timings: dict | None,
) -> dict:
    """Check the proposed declarations and their dependencies for changes in meaning."""
    fingerprint_version = contract.get("fingerprint_version", 1)
    checked_complete = set(completed)
    if task_id is not None:
        if stage == "complete":
            checked_complete.add(task_id)
        else:
            checked_complete.discard(task_id)
    blockers = prerequisite_blockers(contract, completed=checked_complete, final=final)
    issues = [row["message"] for row in blockers]

    def checked_issue(message: str, code: str, affected: set[str], action: str) -> None:
        """Record the issue and the tasks that it blocks."""
        issues.append(message)
        blockers.append({"code": code, "prerequisite_id": "", "task_ids": sorted(affected),
                         "message": message, "required_action": action, "deterministic": True})

    def reject(message: str, code: str, affected: set[str], action: str) -> None:
        """Record the issue and stop this check."""
        checked_issue(message, code, affected, action)
        raise ValueError(message)

    proposed = copy.deepcopy(contract)
    task_ids = {task.get("task_id", task.get("id")) for task in tasks}
    if stage not in {"representation", "complete"}:
        return {"passed": False, "issues": ["invalid candidate formalization stage"], "targets": {}}
    if set(contract.get("obligation_ids", [])) != task_ids:
        issues.append("source contract obligations differ from the current task graph")
    if set(completed) - task_ids:
        issues.append("completion references unknown formalization tasks")
    try:
        bindings = proposed.setdefault("bindings", {})
        if not isinstance(bindings, dict) or not isinstance(proposed.get("targets"), dict):
            reject("source contract has invalid adopted output bindings", "contract_bindings_invalid", set(),
                   "Restore controller-owned contract state; do not rewrite verification records manually.")
        old_names = [row["lean_decl"] for row in _binding_tasks(contract)]
        if len(set(old_names)) != len(old_names) or set(old_names) != set(contract["targets"]):
            reject("source contract target identities do not match adopted bindings", "contract_bindings_invalid", set(),
                   "Restore the consistent controller-owned contract snapshot.")
        if set(bindings) - task_ids or any(not rows for rows in bindings.values()):
            reject("source contract contains invalid task bindings", "contract_bindings_invalid", set(),
                   "Restore the consistent controller-owned task/output snapshot.")
        if proposed_outputs is not None:
            manifest_issues = hooks.output_manifest_blockers(contract, task_ids=task_ids, task_id=task_id,
                                                       proposed_outputs=proposed_outputs)
            if manifest_issues:
                blockers.extend(manifest_issues)
                issues.extend(row["message"] for row in manifest_issues)
                raise ValueError(manifest_issues[0]["message"])
            bindings[task_id] = hooks.normalize_outputs(proposed_outputs)
        if project:
            proposed["adopted_outputs"] = hooks.adopted_output_records(
                contract, task_id=task_id, outputs=proposed_outputs)
        actual_tasks = _binding_tasks(proposed)
        if not actual_tasks:
            reject("no Lean representations have been adopted or proposed", "output_manifest_missing", set(),
                   "Submit the current task's actual Lean declaration/file outputs.")
        layout = hooks.workspace_layout(root) if layout is None else layout
        if project:
            layout = hooks.scoped_layout(root, layout, contract.get("project_baseline"))
        for row in actual_tasks:
            try:
                hooks.module_for_file(root, row["lean_file"],
                                      _editable_modules(layout) if project else layout["modules"])
            except ValueError as exc:
                reject(str(exc), "output_file_invalid", {row["task_id"]},
                       "Use an existing project-owned Lean source file in the output manifest.")
        expected = sorted({row["resolution"]["declaration"] for row in contract["spec"]["prerequisites"]
                           if row["resolution"]["kind"] == "library"
                           and (final or set(row["needed_by"]).intersection(bindings))})
        # Retain already inspected prerequisite identities across unrelated node
        # additions. Future, merely predicted prerequisites need not be imported.
        expected = sorted(set(expected) | set(contract.get("external_declarations", {})))
        witnesses = sorted({row["resolution"]["declaration"] for row in contract["spec"]["prerequisites"]
                            if row["resolution"]["kind"] == "declaration"
                            and (final or set(row["needed_by"]).intersection(checked_complete))}
                           | set(contract.get("prerequisite_declarations", {})))
        inspection = hooks.inspect_environment(root, actual_tasks, layout=layout, timings=timings,
                                         external_declarations=expected,
                                         **({"prerequisite_declarations": witnesses} if witnesses else {}))
        external_records = hooks._external_records(inspection["external_declarations"], fingerprint_version=fingerprint_version)
        witness_records = inspection.get("prerequisite_declarations", {})
        if set(witness_records) != set(witnesses):
            raise ValueError("formal contract inspection omitted prerequisite declaration evidence")
        for name, row in witness_records.items():
            if row.get("target_kind") == "axiom" or set(row["axioms"]) - hooks.AXIOMS:
                for prerequisite in contract["spec"]["prerequisites"]:
                    if prerequisite["resolution"].get("declaration") == name:
                        blocker = _prerequisite_blocker(prerequisite, "prerequisite_forbidden_axioms",
                            f"Source prerequisite {prerequisite['id']} witness {name} depends on forbidden axioms.",
                            "Finish or replace this witness with a checked proof; a declaration name is not sufficient evidence.")
                        blockers.append(blocker)
                        issues.append(blocker["message"])
        witness_records = {name: {**row, "fingerprint": digest(_semantic_record(row, fingerprint_version=fingerprint_version))}
                           for name, row in witness_records.items()}
    except jobs.JobCancelled:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        for diagnostic in getattr(exc, "declaration_errors", []):
            matched = False
            for prerequisite in contract["spec"]["prerequisites"]:
                if prerequisite["resolution"].get("declaration") == diagnostic["declaration"]:
                    matched = True
                    project_owned = diagnostic["code"] == "project_owned"
                    forbidden = diagnostic["code"] == "forbidden_axioms"
                    blocker = _prerequisite_blocker(prerequisite, "prerequisite_" + diagnostic["code"],
                        f"Source prerequisite {prerequisite['id']}: {diagnostic['declaration']} "
                        + ("is project-owned, not a library declaration." if project_owned else
                           "depends on forbidden axioms." if forbidden else "was not found in the built environment."),
                        "Use kind=declaration for this project witness; do not invent a self-edge." if project_owned else
                        "Replace forbidden dependencies with checked proofs, or correct the witness." if forbidden else
                        "Correct the exact witness name/import or implement it; retain the cited source obligation.")
                    if blocker not in blockers:
                        blockers.append(blocker)
                        issues.append(blocker["message"])
            if not matched and diagnostic["code"] in {"not_found", "not_project_owned"}:
                owners = {owner for owner, outputs in proposed.get("bindings", {}).items()
                          if any(output["declaration"] == diagnostic["declaration"] for output in outputs)}
                if owners:
                    checked_issue(f"Target {diagnostic['declaration']} " + (
                        "was not found in the built environment." if diagnostic["code"] == "not_found" else
                        "is not owned by a project source module."), "target_" + diagnostic["code"], owners,
                        "Correct the exact project output declaration/file; do not submit an imported library declaration as a project target.")
        return {"passed": False, "issues": list(dict.fromkeys([*issues, str(exc)])), "blockers": blockers, "targets": {},
                "project_declarations": getattr(exc, "project_declarations", [])}
    environment = hooks.environment_identity(root) if environment is None else environment
    if environment != contract["environment"]:
        checked_issue("toolchain or dependency environment changed from the formal contract", "contract_environment_changed",
                      set(), "Restore the bound toolchain/dependencies or explicitly revise the environment and recheck.")
    for name, previous in contract.get("external_declarations", {}).items():
        if external_records[name]["fingerprint"] != previous.get("fingerprint"):
            checked_issue(f"external prerequisite signature changed: {name}", "external_witness_changed",
                          {owner for row in contract["spec"]["prerequisites"]
                           if row["resolution"].get("declaration") == name for owner in row["needed_by"]},
                          "Restore the pinned library identity or explicitly revise the prerequisite evidence and recheck.")
    for name, previous in contract.get("prerequisite_declarations", {}).items():
        if witness_records[name]["fingerprint"] != previous.get("fingerprint"):
            for prerequisite in contract["spec"]["prerequisites"]:
                if prerequisite["resolution"].get("declaration") == name:
                    blocker = _prerequisite_blocker(prerequisite, "prerequisite_witness_changed",
                        f"Source prerequisite {prerequisite['id']} witness {name} changed its protected meaning.",
                        "Explicitly revise the affected representation or prerequisite resolution, then recheck its source correspondence.")
                    blockers.append(blocker)
                    issues.append(blocker["message"])
    if project and "project_baseline" in contract:
        for issue in hooks._project_context_issues(root, proposed, actual_tasks, completed=checked_complete, final=final):
            checked_issue(issue, "project_context_changed", set(),
                          "Restore the preserved project context; do not weaken original targets or edit unrelated code.")
    else:
        native = _native_axioms(inspection["project_used_axioms"])
        if native:
            checked_issue("project uses native evaluation axioms: " + ", ".join(sorted(native)), "project_native_axioms",
                          set(), "Replace native-evaluation dependencies with kernel-checked proofs.")
    targets = inspection["targets"]
    if checked_complete - set(bindings):
        issues.append("completed tasks have no adopted output manifest")
    if final:
        if set(bindings) != task_ids or checked_complete != task_ids:
            checked_issue("not every source obligation has a complete Lean representation", "formal_tasks_incomplete",
                          task_ids - (set(bindings) & checked_complete), "Complete the missing source-obligation outputs.")
        if inspection["project_axioms"] and (not project or "project_baseline" not in contract):
            checked_issue("project retains custom axioms: " + ", ".join(inspection["project_axioms"]), "project_custom_axioms",
                          set(), "Replace the named project axioms with proved declarations.")
        if inspection["project_sorries"] and (not project or "project_baseline" not in contract):
            checked_issue("project retains proof holes: " + ", ".join(inspection["project_sorries"]), "project_proof_holes",
                          set(), "Complete the named proof holes or remove genuinely obsolete drafts without dropping source coverage.")
    verified_targets = {}
    reuse = None if final or task_id is None or issues else active_reuse()
    for task in actual_tasks:
        name, owner = task["lean_decl"], task["task_id"]
        row = targets[name]
        expected = contract["targets"].get(name, {}).get("fingerprint")
        fingerprint, hole = _check_meaning(task, row, fingerprint_version, expected, reuse)
        if row["module"] != hooks.module_for_file(
                root, task["lean_file"], _editable_modules(layout) if project else layout["modules"]):
            checked_issue(f"candidate declaration {name} is not in {task['lean_file']}", "target_wrong_file", {owner},
                          "Correct the output file mapping; explicitly reopen adopted representations before relocating them.")
        if name in contract["targets"] and fingerprint != expected:
            checked_issue(f"contract changed for {name}: type, definition, or declaration identity differs",
                          "target_meaning_changed", {owner},
                          "Restore the protected meaning or explicitly reopen the representation and review its source correspondence.")
        if row["target_kind"] == "axiom":
            checked_issue(f"candidate declaration {name} is an axiom", "target_is_axiom", {owner}, "Prove the declaration.")
        if hole:
            checked_issue(f"{name} has a proof hole in its type or meaning-bearing definitions", "target_meaning_hole", {owner},
                          "Implement the type/definition completely; representation-stage proof holes are only permitted in theorem proofs.")
        allowed = hooks.AXIOMS | ({"sorryAx"} if owner not in checked_complete and row["target_kind"] == "theorem" else set())
        unexpected = set(row["axioms"]) - allowed
        if unexpected:
            checked_issue(f"{name} depends on forbidden axioms: {', '.join(sorted(unexpected))}", "target_forbidden_axioms", {owner},
                          "Complete the proof and replace forbidden dependencies with kernel-checked proofs.")
        proposed["targets"][name] = {"target_kind": row["target_kind"], "module": row["module"],
                                     "fingerprint": fingerprint,
                                     "meaning_dependencies": sorted(row.get("meanings", {})),
                                     "verification_dependencies": sorted(row.get("proof_dependencies", []))}
        if owner in checked_complete:
            verified_targets[name] = fingerprint
    proposed["external_declarations"] = external_records
    if witnesses or "prerequisite_declarations" in contract:
        proposed["prerequisite_declarations"] = witness_records
    return {"passed": not issues, "issues": issues, "blockers": blockers, "targets": targets,
            "project_declarations": inspection.get("project_declarations", []),
            "compiled_receipt": inspection.get("compiled_receipt"),
            "external_declarations": external_records,
            "prerequisite_declarations": witness_records,
            "verified_tasks": sorted(checked_complete), "verified_targets": verified_targets,
            "final": final,
            **({"proposed_contract": hooks._seal_contract(proposed)} if not issues else {})}


def _source_check_incremental_contract(hooks, jobs, root: Path, contract: dict, tasks: list[dict], *, completed: set[str],
                                proposed_outputs: list[dict] | None, task_id: str | None,
                                stage: str, final: bool, layout: dict | None,
                                environment: dict | None, timings: dict | None) -> dict:
    """Check a version 3 contract with a proposed candidate."""
    return _check_incremental_contract(
        hooks, jobs, root, contract, tasks, project=False, completed=completed,
        proposed_outputs=proposed_outputs, task_id=task_id, stage=stage, final=final,
        layout=layout, environment=environment, timings=timings,
    )


def _check_formal_contract(
    hooks, jobs, root: Path, contract: dict, tasks: list[dict], *, project: bool, completed: set[str],
    layout: dict | None, environment: dict | None, timings: dict | None,
    proposed_outputs: list[dict] | None, task_id: str | None, stage: str, final: bool,
) -> dict:
    """Verify the contract digest and apply the checks for the contract version."""
    body = {key: value for key, value in contract.items() if key not in {"sha256", "artifact_id"}}
    if not contract or digest(body) != contract.get("sha256"):
        return {"passed": False, "issues": ["formal contract is missing or corrupt"], "targets": {}}
    if contract.get("fingerprint_version", 1) not in {1, 2}:
        return {"passed": False, "issues": ["unsupported semantic fingerprint version"], "targets": {}}
    if contract.get("version") not in {2, 3} or not isinstance(contract.get("spec"), dict):
        return {"passed": False, "issues": ["formal contract lacks source-evidence metadata; re-chunk it"], "targets": {}}
    if digest(contract["spec"]) != contract.get("spec_sha256"):
        return {"passed": False, "issues": ["formal contract spec digest is inconsistent"], "targets": {}}
    if project and "project_baseline" in contract:
        project_api = hooks._load_project_api()
        try:
            if contract["project_baseline"].get("version") == 2 and contract.get("inspection_policy") != 2:
                raise ValueError("change-focused baseline requires context-bound inspection policy 2")
            paths = hooks.adopted_output_paths(contract)
            if proposed_outputs is not None:
                paths.update(row["file"] for row in hooks.normalize_outputs(proposed_outputs))
            project_api.require_pinned_inputs(root, contract["project_baseline"], allowed_new_paths=paths)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            message = "existing project inputs changed before inspection: " + str(exc)
            return {"passed": False, "issues": [message], "targets": {}, "blockers": [{
                "code": "project_context_changed", "prerequisite_id": "", "task_ids": [],
                "message": message, "required_action": "Restore the original project inputs before checking candidates.",
                "deterministic": True}]}
    if contract.get("version") == 3:
        return hooks._check_incremental_contract(
            root, contract, tasks, completed=completed, proposed_outputs=proposed_outputs,
            task_id=task_id, stage=stage, final=final, layout=layout,
            environment=environment, timings=timings,
        )
    if any(row["resolution"]["kind"] in {"declaration", "argument"}
           for row in contract["spec"]["prerequisites"]):
        return {"passed": False, "issues": ["declaration/argument evidence requires a version-3 source contract"],
                "blockers": [], "targets": {}}
    issues = []
    environment = hooks.environment_identity(root) if environment is None else environment
    if environment != contract["environment"]:
        issues.append("toolchain or dependency environment changed from the formal contract")
    try:
        expected_externals = hooks.library_declarations(contract["spec"])
        if set(contract.get("external_declarations", {})) != set(expected_externals):
            raise ValueError("formal contract has inconsistent external prerequisite evidence")
        inspection = hooks.inspect_environment(root, tasks, layout=layout, timings=timings,
                                         external_declarations=expected_externals)
        targets = inspection["targets"]
        external_records = hooks._external_records(inspection["external_declarations"])
    except jobs.JobCancelled:
        raise
    except ValueError as exc:
        return {"passed": False, "issues": [*issues, str(exc)], "targets": {}}
    native = _native_axioms(inspection["project_used_axioms"])
    if native:
        issues.append("project uses native evaluation axioms: " + ", ".join(sorted(native)))
    for name, row in external_records.items():
        if row["fingerprint"] != contract["external_declarations"][name].get("fingerprint"):
            issues.append(f"external prerequisite signature changed: {name}")
    if completed == {task.get("task_id", task.get("id")) for task in tasks}:
        if inspection["project_axioms"]:
            issues.append("project retains custom axioms: " + ", ".join(inspection["project_axioms"]))
        if inspection["project_sorries"]:
            issues.append("project retains proof holes: " + ", ".join(inspection["project_sorries"]))
    for task in tasks:
        name = task["lean_decl"]
        row = targets[name]
        if digest(_semantic_record(row)) != contract["targets"].get(name, {}).get("fingerprint"):
            issues.append(f"contract changed for {name}: type, definition, or declaration identity differs")
        if task.get("task_id", task.get("id")) in completed:
            unexpected = set(row["axioms"]) - hooks.AXIOMS
            if unexpected:
                issues.append(f"{name} depends on forbidden axioms: {', '.join(sorted(unexpected))}")
    return {"passed": not issues, "issues": issues, "targets": targets,
            "compiled_receipt": inspection.get("compiled_receipt"),
            "project_declarations": inspection.get("project_declarations", []),
            "external_declarations": external_records}


def source_check_formal_contract(hooks, jobs, root: Path, contract: dict, tasks: list[dict],
                          *, completed: set[str], layout: dict | None = None,
                          environment: dict | None = None, timings: dict | None = None,
                          proposed_outputs: list[dict] | None = None, task_id: str | None = None,
                          stage: str = "complete", final: bool = False) -> dict:
    """Check the project against the formal contract."""
    return _check_formal_contract(
        hooks, jobs, root, contract, tasks, project=False, completed=completed, layout=layout,
        environment=environment, timings=timings, proposed_outputs=proposed_outputs,
        task_id=task_id, stage=stage, final=final,
    )


def carry_forward_revalidation(hooks, jobs, paths, new_contract: dict, old_state: dict,
                               new_chunks: list[dict], new_requirements: list[dict]) -> dict:
    """Check unchanged complete tasks again after a replan of a version 2 contract."""
    try:
        old_formal = old_state["formalization"]
        old_contract = old_formal.get("contract") or {}
        if old_contract.get("version") != 2 or not old_formal.get("spec"):
            return {}
        new_tasks = {row.get("task_id", row.get("id")): row for row in new_chunks}
        reusable = []
        for task_id, old_task in old_state["formal_tasks"].items():
            if old_task.get("status") != "complete" or task_id not in new_tasks:
                continue
            if hooks.task_spec_hash(old_task, old_formal["requirements"], old_formal["spec"], old_contract) == hooks.task_spec_hash(
                    new_tasks[task_id], new_requirements, new_contract["spec"], new_contract):
                reusable.append(task_id)
        if not reusable:
            return {}
        before = hooks.source_identity(paths.project_root)
        if before["main_sha"] != new_contract.get("scaffold_main_sha"):
            return {}
        check = hooks.check_formal_contract(paths.project_root, new_contract, new_chunks, completed=set(reusable))
        if not check["passed"] or hooks.source_identity(paths.project_root) != before:
            return {}
        return {"status": "passed", "contract_sha256": new_contract["sha256"],
                "spec_sha256": new_contract["spec_sha256"], "task_ids": sorted(reusable),
                "main_sha": before["main_sha"], "source_sha256": before["source_sha256"]}
    except jobs.JobCancelled:
        raise
    except (KeyError, OSError, ValueError):
        return {}


def _external_evidence(contract: dict) -> dict:
    """Return the fingerprint, module, signature and axioms of each external declaration."""
    return {name: {key: row[key] for key in ("fingerprint", "module", "signature", "axioms")}
            for name, row in contract.get("external_declarations", {}).items()}


def _prerequisite_evidence(contract: dict) -> dict:
    """Return the fingerprint, module, signature and axioms of each prerequisite declaration."""
    return {name: {key: row[key] for key in ("fingerprint", "module", "signature", "axioms")}
            for name, row in contract.get("prerequisite_declarations", {}).items()}


def verify_final_project(
    hooks, source_matches, representation_snapshot, interface_available, repair_digest, cache_api,
    pipeline, paths, state: dict,
) -> dict:
    """Check the final project against its source contract."""
    return _verify_final_project(
        hooks, sys.modules[__name__], cache_api, source_matches, representation_snapshot,
        interface_available, repair_digest, pipeline, paths, state, project_api=None,
    )


@trial.observe("verification")
def _verify_final_project(
    hooks, evidence, cache_api, source_matches, representation_snapshot,
    interface_available, repair_digest, pipeline, paths, state: dict, *, project_api,
) -> dict:
    """Check the final build and declarations. Record the result for review."""
    root = paths.project_root
    formal = state["formalization"]
    contract = formal.get("contract") or {}
    if project_api is not None:
        baseline_current = hooks._baseline_matches(state, contract)
        if not baseline_current or contract.get("version") != 3:
            raise ValueError("verified existing-project context is missing or changed; legacy scaffold contracts cannot be accepted")
        project_api.require_original_branch(root, contract["project_baseline"])
        project_api.require_pinned_inputs(
            root, contract["project_baseline"],
            allowed_new_paths=hooks.adopted_output_paths(contract),
        )
    before = hooks.source_identity(root)
    tasks = list(state["formal_tasks"].values())
    last = next((candidate for candidate in reversed(list(state["formal_candidates"].values()))
                 if candidate.get("status") == "merged" and candidate.get("main_sha") == before["main_sha"]), {})
    verification = last.get("verification") or {}
    complete_ids = set(state["formal_tasks"])
    if project_api is not None:
        build_reusable = hooks._candidate_build_reusable(root, contract, last, before)
        reusable = (baseline_current and contract.get("version") == 3 and build_reusable
                    and cache_api.compiled_receipt_current(root, verification.get("compiled_receipt"))
                    and verification.get("contract_sha256") == formal.get("contract", {}).get("sha256")
                    and set(verification.get("verified_tasks", [])) == complete_ids)
    else:
        build_reusable = (verification.get("status") == "passed"
                          and verification.get("policy_sha256") == hooks.policy_hash()
                          and verification.get("source_identity") == before
                          and last.get("build", {}).get("returncode") == 0)
        reusable = (build_reusable
                    and cache_api.compiled_receipt_current(root, verification.get("compiled_receipt"))
                    and verification.get("contract_sha256") == formal.get("contract", {}).get("sha256")
                    and set(verification.get("verified_tasks", [])) == complete_ids)
    if contract.get("version") == 3:
        expected_targets = {name: row["fingerprint"] for name, row in contract.get("targets", {}).items()}
        reusable = (reusable and verification.get("final") is True
                    and verification.get("verified_targets") == expected_targets
                    and set(contract.get("bindings", {})) == complete_ids)
    if reusable:
        build = {"returncode": 0, "reused_candidate": last["candidate_id"]}
        check = {"passed": True, "issues": [], "targets": {},
                 "compiled_receipt": verification["compiled_receipt"],
                 "reused_verification": verification.get("artifact_id")}
    else:
        # Even if a plan's evidence metadata changed, exactly unchanged checked
        # source needs no second build. Its current source contract is inspected
        # afresh, including global holes and coverage, before semantic review.
        if project_api is not None:
            build = ({"returncode": 0, "reused_candidate": last["candidate_id"]}
                     if contract.get("version") == 3 and build_reusable else hooks.build_sources(root, full=True,
                         **({"baseline": contract["project_baseline"]}
                            if ("verification_scope" in contract.get("project_baseline", {})
                                or contract.get("project_baseline", {}).get("version") == 2) else {}),
                         **({"tasks": hooks.adopted_output_tasks(contract, root=root)}
                            if contract.get("project_baseline", {}).get("version") == 2 else {})))
        else:
            build = ({"returncode": 0, "reused_candidate": last["candidate_id"]}
                     if contract.get("version") == 3 and build_reusable else hooks.build_sources(root, full=True))
        check = (hooks.check_formal_contract(root, formal.get("contract", {}), tasks,
                                       completed=complete_ids, final=True)
                 if not build["returncode"] else
                 {"passed": False, "issues": ["final project build failed"], "targets": {}})
    blockers = list(check.get("blockers", []))
    for blocker in evidence.prerequisite_blockers(contract, completed={task["task_id"] for task in tasks
                                                               if task.get("status") == "complete"}, final=True):
        if blocker not in blockers:
            blockers.append(blocker)
    issues = list(dict.fromkeys([*check["issues"], *(row["message"] for row in blockers)]))
    if (contract.get("version") not in {2, 3} or not isinstance(formal.get("spec"), dict)
            or evidence.digest(formal.get("spec")) != contract.get("spec_sha256")
            or evidence.digest(contract.get("spec")) != contract.get("spec_sha256")):
        issues.append("source-evidence spec is missing or inconsistent; re-chunk it")
    if any(task.get("status") != "complete" for task in tasks) or not tasks:
        issues.append("formal tasks are incomplete")
    if contract.get("representation_review_policy") == 1:
        unreviewed = sorted(task["task_id"] for task in tasks if not interface_available(state, task))
        if unreviewed:
            issues.append("representation review is not aligned for tasks: " + ", ".join(unreviewed))
    if contract.get("version") == 3:
        if contract.get("sha256") != hooks._seal_contract(contract)["sha256"]:
            issues.append("source contract is corrupt")
        if (set(contract.get("obligation_ids", [])) != complete_ids
                or set(contract.get("bindings", {})) != complete_ids
                or any(not outputs for outputs in contract.get("bindings", {}).values())):
            issues.append("source obligations lack adopted Lean outputs")
    if project_api is not None:
        coverage = hooks.project_verification(root, contract["project_baseline"],
            **({"tasks": hooks.adopted_output_tasks(contract, root=root)} if contract["project_baseline"].get("version") == 2 else {}))
    if hooks.source_identity(root) != before:
        issues.append("source changed during final mechanical verification")
    if before["main_sha"] != formal.get("main_sha"):
        issues.append("main differs from the recorded accepted candidate revision")
    if not hooks._problem_matches(paths, state):
        issues.append("original problem changed or is missing; start a fresh run")
    if not source_matches(paths, state):
        issues.append("supplied source bytes changed or are missing")
    # Resolution-only graph refinements do not change Lean statements/proofs.
    # The final fresh check can bind their new external evidence without making
    # a worker submit an artificial source diff. The state publisher must CAS
    # against this base digest and the exact source identity before adopting it.
    review_contract = check.get("proposed_contract", contract) if not issues else contract
    extension = ({"proposed_contract": review_contract, "base_contract_sha256": contract["sha256"]}
                 if not issues and review_contract.get("sha256") != contract.get("sha256") else {})
    report = {
        **before,
        "policy_sha256": hooks.policy_hash(),
        **({"project_baseline_sha256": (review_contract.get("project_baseline") or {}).get("sha256"),
            **({"project_verification": coverage} if coverage is not None else {})}
           if project_api is not None else {}),
        "compiled_receipt": check.get("compiled_receipt"),
        "passed": not issues,
        "issues": issues,
        "blockers": blockers,
        "solution_candidate": formal["solution_candidate"],
        "solution_sha256": formal["solution_sha256"],
        "formalization_revision": formal["revision"],
        "contract_sha256": review_contract.get("sha256"),
        "spec_sha256": evidence.digest(formal.get("spec")),
        "repairs_sha256": repair_digest(state),
        "external_declarations": evidence._external_evidence(review_contract),
        "prerequisite_declarations": evidence._prerequisite_evidence(review_contract),
        "representation_reviews": representation_snapshot(state),
        "accepted_candidates": {task["task_id"]: task.get("accepted_candidate") for task in tasks},
        "task_statuses": {task["task_id"]: task.get("status") for task in tasks},
        "declarations": {task["lean_decl"]: task["task_id"] for task in
                         (evidence._binding_tasks(contract) if contract.get("version") == 3 else tasks)},
        "build": build,
        "targets": check["targets"],
        **extension,
    }
    report["snapshot_id"] = "review-" + evidence.uuid.uuid4().hex
    artifact = hooks.artifacts.store_text(paths.artifacts, evidence.json.dumps(report, sort_keys=True) + "\n",
                                    kind=f'{pipeline}_machine_review', producer="Unity")
    # Keep telemetry out of shared prompt memory. Detail remains in the artifact.
    return {key: value for key, value in report.items() if key not in {"build", "targets"}} | {
        "artifact_id": artifact["artifact_id"],
    }


def _dependency_directory_name(hooks, serialized: str) -> str:
    """Convert a Lake JSON package name to its directory name."""
    if not isinstance(serialized, str) or not serialized or serialized == "[anonymous]":
        raise ValueError("invalid or anonymous Lake package name")

    def letter_like(char: str) -> bool:
        """Check if the character is in a letter range that Lean accepts."""
        code = ord(char)
        return (
            (0x3B1 <= code <= 0x3C9 and code != 0x3BB)
            or (0x391 <= code <= 0x3A9 and code not in (0x3A0, 0x3A3))
            or any(low <= code <= high for low, high in (
                (0x3CA, 0x3FB), (0x1F00, 0x1FFE), (0x2100, 0x214F),
                (0x1D49C, 0x1D59F), (0x0100, 0x017F),
            ))
            or (0xC0 <= code <= 0xFF and code not in (0xD7, 0xF7))
        )

    def first(char: str) -> bool:
        """Check if the character can start a name component."""
        return "a" <= char <= "z" or "A" <= char <= "Z" or char == "_" or letter_like(char)

    def rest(char: str) -> bool:
        """Check if the character can follow the first character in a name component."""
        code = ord(char)
        return (first(char) or "0" <= char <= "9" or char in "'!?"
                or any(low <= code <= high for low, high in (
                    (0x2080, 0x2089), (0x2090, 0x209C), (0x1D62, 0x1D6A),
                )) or code == 0x2C7C)

    parts = []
    index = 0
    while index < len(serialized):
        start = index
        if serialized[index] == "«":
            end = serialized.find("»", index + 1)
            if end < 0:
                raise ValueError("unterminated escaped Lake name component")
            parts.append(serialized[index + 1:end])
            index = end + 1
        elif "0" <= serialized[index] <= "9":
            while index < len(serialized) and "0" <= serialized[index] <= "9":
                index += 1
            parts.append(serialized[start:index].lstrip("0") or "0")
        elif first(serialized[index]):
            index += 1
            while index < len(serialized) and rest(serialized[index]):
                index += 1
            parts.append(serialized[start:index])
        else:
            raise ValueError("invalid Lake name component")
        if index == len(serialized):
            break
        if serialized[index] != "." or index + 1 == len(serialized):
            raise ValueError("invalid Lake name separator")
        index += 1

    directory = ".".join(parts)
    if (not directory or directory in {".", ".."} or directory in hooks._EXCLUDED
            or any(char in "/\\" or ord(char) < 32 or 0x7F <= ord(char) <= 0x9F
                   or 0xD800 <= ord(char) <= 0xDFFF for char in directory)):
        raise ValueError("unsafe Lake package directory name")
    return directory


def _project_dependencies(hooks, root: Path) -> dict:
    """Decode each package directory name and calculate the source digest."""
    return _dependencies(hooks, root, project=True)


def _verification_modules(layout: dict) -> dict[str, str]:
    """Return the verification modules of the layout."""
    return layout.get("verification_modules", layout["modules"])


def _editable_modules(layout: dict) -> dict[str, str]:
    """Return the editable modules of the layout."""
    return layout.get("editable_modules", layout["modules"])


def _inspect_contexts(hooks, cache_api, root: Path, tasks: list[dict], *, layout: dict, timings: dict | None,
                      external_declarations: list[str] | None,
                      prerequisite_declarations: list[str] | None, inventory_only: bool) -> dict:
    """Inspect each module context separately and merge the results."""
    grouped = {}
    for task in tasks:
        module = hooks.module_for_file(root, task["lean_file"], layout["modules"])
        grouped.setdefault(module, []).append(task)
    # Downstream elaboration can change without changing its source bytes.
    # Its actual compiled context therefore belongs in the same receipt as
    # submitted outputs, even when it has no output declaration of its own.
    for module in _verification_modules(layout).values():
        grouped.setdefault(module, [])
    if not grouped:
        raise ValueError("change-focused inspection has no requested module contexts")
    result = {"targets": {}, "external_declarations": {}, "prerequisite_declarations": {},
              "contexts": {}, "project_declarations": [], "project_axioms": [],
              "project_sorries": [], "project_used_axioms": [], "compiled_modules": [],
              "imported_modules": [], "issues": [], "inspection_policy": 2}
    receipts = []
    for module, selected in sorted(grouped.items()):
        context_timings = {} if timings is not None else None
        if timings is not None:
            timings.setdefault("contexts", {})[module] = context_timings
        data = hooks.inspect_environment(root, selected, layout=layout, timings=context_timings,
            external_declarations=external_declarations,
            prerequisite_declarations=prerequisite_declarations, module_context=[module],
            _inventory_only=inventory_only or not selected, _optional_evidence=True)
        result["contexts"][module] = data
        # Targets remain unique manifest identities. Preservation inventories
        # never use this name-only merge: each stays in its original context.
        for field in ("targets", "external_declarations", "prerequisite_declarations"):
            for name, row in data[field].items():
                if name in result[field] and result[field][name] != row:
                    raise hooks.ContractInspectionError(f"ambiguous {field} witness {name} across module contexts")
                result[field][name] = row
        result["project_declarations"].extend({**row, "context": module}
                                               for row in data["project_declarations"])
        for field in ("project_axioms", "project_sorries", "project_used_axioms",
                      "compiled_modules", "imported_modules"):
            result[field] = sorted(set(result[field]) | set(data[field]))
        receipts.append(data.get("compiled_receipt"))
    for field, requested in (("external_declarations", external_declarations or []),
                             ("prerequisite_declarations", prerequisite_declarations or [])):
        missing = sorted(set(requested) - set(result[field]))
        if missing:
            raise hooks.ContractInspectionError("requested evidence not found in any actual output context: "
                + ", ".join(missing), [{"declaration": name, "code": "not_found"} for name in missing])
    # Union only independently verified compiled input receipts, not unrelated
    # declaration environments. Missing receipts disable reuse, not inspection.
    combined = {}
    for receipt in receipts:
        if not cache_api.compiled_receipt_current(root, receipt):
            combined = {}
            break
        payload = hooks.artifacts.artifact_bytes(root / ".unity" / "artifacts", receipt["artifact_id"])
        for path, record in json.loads(payload).items():
            if path in combined and combined[path] != record:
                raise hooks.ContractInspectionError("compiled input changed between module contexts")
            combined[path] = record
    result["compiled_receipt"] = cache_api.compiled_receipt(root, combined or None)
    return result


def project_inspect_environment(hooks, cache_api, jobs, native, pipeline, root: Path, tasks: list[dict], *, layout: dict | None = None,
                        timings: dict | None = None,
                        external_declarations: list[str] | None = None,
                        prerequisite_declarations: list[str] | None = None,
                        _compiled_before: dict | None = None,
                        _inventory_only: bool = False,
                        module_context: list[str] | None = None,
                        _optional_evidence: bool = False) -> dict:
    # New change-focused baselines inspect actual contexts independently;
    # explicit legacy all/library scopes retain their saved import semantics.
    """Check declarations in the selected modules of the existing project."""
    return _inspect_environment(
        hooks, cache_api, jobs, native, pipeline, root, tasks, project=True, layout=layout,
        timings=timings, external_declarations=external_declarations,
        prerequisite_declarations=prerequisite_declarations, _compiled_before=_compiled_before,
        _inventory_only=_inventory_only, module_context=module_context,
        _optional_evidence=_optional_evidence,
    )


def project_build_sources(hooks, jobs, pipeline, root: Path, *, full: bool = False, layout: dict | None = None,
                  task_id: str = "contract", timings: dict | None = None,
                  baseline: dict | None = None, tasks: list[dict] | None = None) -> dict:
    """Use Lake to build the modules in the selected project scope."""
    return _build_sources(hooks, jobs, pipeline, root, project=True, full=full, layout=layout,
                          task_id=task_id, timings=timings, baseline=baseline, tasks=tasks)


def _project_context_issues(hooks, project_api, root: Path, contract: dict, actual_tasks: list[dict], *,
                            completed: set[str], final: bool) -> list[str]:
    """Check that unrelated existing project code stays unchanged."""

    baseline = contract.get("project_baseline")
    if baseline is None:
        # Lower-level historical contract fixtures retain the original strict
        # whole-project policy. No accepted pipeline boundary permits this.
        return []
    errors = project_api.baseline_errors(baseline)
    if errors:
        return errors
    if baseline.get("scope", {}).get("bound") is not True:
        return ["existing-project scope has not been bound to exact original targets"]
    retained = hooks.adopted_output_tasks(contract)
    allowed_incomplete = {row["lean_decl"] for row in retained
                          if row["task_id"] not in completed}
    incomplete_files = {}
    for row in retained:
        if row["task_id"] not in completed:
            incomplete_files.setdefault(row["lean_decl"], set()).add(row["lean_file"])
    issues = project_api.validate_baseline(
        root, baseline, final=final,
        allowed_new_paths=hooks.adopted_output_paths(contract),
        allowed_incomplete_declarations=allowed_incomplete if not final else set(),
        allowed_incomplete_files=incomplete_files if not final else {},
        **({"claimed_declarations": {row["lean_decl"]: row["lean_file"] for row in actual_tasks}}
           if baseline.get("version") == 2 else {}),
    )
    if final:
        represented = {row["lean_decl"] for row in actual_tasks if row["task_id"] in completed}
        missing = set(baseline.get("scope", {}).get("existing_targets", [])) - represented
        if missing:
            issues.append("original project targets lack completed adopted outputs: " + ", ".join(sorted(missing)))
    return issues


def project_invalidate_bindings(hooks, contract: dict, task_ids: set[str]) -> tuple[dict, set[str]]:
    """Remove affected bindings and targets. Keep the record of adopted outputs."""
    return _invalidate_bindings(hooks, contract, task_ids, project=True)


def adopted_output_records(hooks, contract: dict, *, task_id: str | None = None,
                           outputs: list[dict] | None = None) -> list[dict]:
    """Return the canonical sorted list of controller-adopted outputs."""
    live = [{"task_id": owner, **row} for owner, rows in contract.get("bindings", {}).items()
            for row in hooks.normalize_outputs(rows)]
    raw = contract.get("adopted_outputs", live)
    if not isinstance(raw, list):
        raise ValueError("invalid adopted output provenance")
    normalized = []
    for row in raw:
        if (not isinstance(row, dict) or set(row) != {"task_id", "declaration", "file"}
                or not isinstance(row["task_id"], str) or not row["task_id"].strip()
                or row["task_id"] != row["task_id"].strip()):
            raise ValueError("invalid adopted output provenance")
        output = hooks.normalize_outputs([{key: row[key] for key in ("declaration", "file")}])[0]
        normalized.append({"task_id": row["task_id"], **output})
    key = lambda row: (row["task_id"], row["declaration"], row["file"])
    canonical = sorted({key(row): row for row in normalized}.values(), key=key)
    if "adopted_outputs" in contract and canonical != raw:
        raise ValueError("noncanonical adopted output provenance")
    if {key(row) for row in live} - {key(row) for row in canonical}:
        raise ValueError("adopted output provenance omits a current binding")
    if outputs is not None:
        if not isinstance(task_id, str) or not task_id.strip() or task_id != task_id.strip():
            raise ValueError("adopted output extension requires an exact task")
        canonical.extend({"task_id": task_id, **row} for row in hooks.normalize_outputs(outputs))
    return sorted({key(row): row for row in canonical}.values(), key=key)


def _project_check_incremental_contract(hooks, jobs, root: Path, contract: dict, tasks: list[dict], *, completed: set[str],
                                proposed_outputs: list[dict] | None, task_id: str | None,
                                stage: str, final: bool, layout: dict | None,
                                environment: dict | None, timings: dict | None) -> dict:
    """Check a version 3 project contract with a proposed candidate."""
    return _check_incremental_contract(
        hooks, jobs, root, contract, tasks, project=True, completed=completed,
        proposed_outputs=proposed_outputs, task_id=task_id, stage=stage, final=final,
        layout=layout, environment=environment, timings=timings,
    )


def project_check_formal_contract(hooks, jobs, root: Path, contract: dict, tasks: list[dict],
                          *, completed: set[str], layout: dict | None = None,
                          environment: dict | None = None, timings: dict | None = None,
                          proposed_outputs: list[dict] | None = None, task_id: str | None = None,
                          stage: str = "complete", final: bool = False) -> dict:
    """Check the existing project against the formal contract."""
    return _check_formal_contract(
        hooks, jobs, root, contract, tasks, project=True, completed=completed, layout=layout,
        environment=environment, timings=timings, proposed_outputs=proposed_outputs,
        task_id=task_id, stage=stage, final=final,
    )


def snapshot_is_current(
    hooks, cache_api, source_matches, representation_snapshot, repair_digest, paths, state: dict,
    snapshot: dict, *, require_complete: bool, project_api=None, formal_source=None,
) -> bool:
    """Check that the review snapshot still applies to this project and its tasks."""
    if not snapshot:
        return False
    if project_api is None:
        current = hooks.source_identity(paths.project_root)
    formal = state["formalization"]
    contract = formal.get("contract") or {}
    if project_api is not None:
        if not hooks._baseline_matches(state, contract) or contract.get("version") != 3:
            return False
        try:
            project_api.require_original_branch(paths.project_root, contract["project_baseline"])
            project_api.require_pinned_inputs(
                paths.project_root, contract["project_baseline"],
                allowed_new_paths=hooks.adopted_output_paths(contract),
            )
            current = hooks.source_identity(paths.project_root)
            coverage = hooks.project_verification(paths.project_root, contract["project_baseline"],
                **({"tasks": hooks.adopted_output_tasks(contract, root=paths.project_root)} if contract["project_baseline"].get("version") == 2 else {}))
        except (OSError, ValueError, KeyError, TypeError):
            return False
    source = formal_source(state) if formal_source is not None else state.get("input_source") or {}
    return (
        (project_api is None or (
            hooks._baseline_matches(state, contract)
            and contract.get("version") == 3
            and snapshot.get("project_baseline_sha256") == contract["project_baseline"]["sha256"]
            and snapshot.get("project_verification") == coverage
        ))
        and snapshot.get("policy_sha256") == hooks.policy_hash()
        and (snapshot.get("passed") is not True
             or cache_api.compiled_receipt_current(paths.project_root, snapshot.get("compiled_receipt")))
        and current["main_sha"] == snapshot.get("main_sha") == formal.get("main_sha")
        and current["source_sha256"] == snapshot.get("source_sha256")
        and current["environment"] == snapshot.get("environment")
        and contract.get("sha256") == snapshot.get("contract_sha256")
        and contract.get("version") in {2, 3}
        and (not require_complete or (bool(state["formal_tasks"])
             and all(task.get("status") == "complete" for task in state["formal_tasks"].values())))
        and snapshot.get("task_statuses") == {
            key: task.get("status") for key, task in state["formal_tasks"].items()}
        and (contract.get("version") != 3
             or (contract.get("sha256") == hooks._seal_contract(contract)["sha256"]
                 and {row["lean_decl"]: row["task_id"] for row in hooks._binding_tasks(contract)}
                 == snapshot.get("declarations")))
        and contract.get("spec_sha256") == snapshot.get("spec_sha256")
        == hooks.digest(formal.get("spec")) == hooks.digest(contract.get("spec"))
        and snapshot.get("repairs_sha256") == repair_digest(state)
        and snapshot.get("external_declarations") == hooks._external_evidence(contract)
        and snapshot.get("prerequisite_declarations", {}) == hooks._prerequisite_evidence(contract)
        and snapshot.get("representation_reviews", {}) == representation_snapshot(state)
        and formal.get("revision") == snapshot.get("formalization_revision")
        and formal.get("solution_candidate") == snapshot.get("solution_candidate")
        == contract.get("solution_candidate") == source.get("candidate_id")
        and formal.get("solution_sha256") == snapshot.get("solution_sha256")
        == contract.get("solution_sha256") == source.get("sha256")
        and {key: task.get("accepted_candidate") for key, task in state["formal_tasks"].items()}
        == snapshot.get("accepted_candidates")
        and hooks._problem_matches(paths, state)
        and source_matches(paths, state)
    )


def source_identity(hooks, root: Path, layout: dict | None, *, project: bool) -> dict:
    """Calculate the source digest from the files and the workspace that owns them."""
    layout = hooks.workspace_layout(root) if layout is None else layout
    if project:
        # This identity always covers the WHOLE owned workspace and all input
        # bytes. Scope is independently sealed into the baseline/contract and the
        # build/inspection receipts, not inferred from a caller's layout hint.
        ownership = {key: value for key, value in layout.items() if key not in {
            "verification_modules", "editable_modules", "project_scope", "scope_sha256"}}
    return {"main_sha": hooks._git(root, "rev-parse", "HEAD"),
            "source_sha256": hooks.digest({"version": 2, "workspace": ownership if project else layout,
                                     "files": hooks._file_hashes(root, build_dir=layout["build_dir"])}),
            "environment": hooks.environment_identity(root)}


def baseline_matches(project_api, original: dict, bound: dict) -> bool:
    """Check the original project data and the scope of the selected targets."""
    if not (project_api.baseline_is_valid(original)
            and project_api.baseline_is_valid(bound)
            and bound.get("scope", {}).get("bound") is True
            and bound.get("origin_sha256", bound.get("sha256"))
            == original.get("origin_sha256", original.get("sha256"))):
        return False
    # An origin label is provenance, not authority: resealing a modified record
    # must not make changed original declarations/files into a new baseline.
    mutable = {"scope", "sha256", "origin_sha256"}
    if ({key: value for key, value in original.items() if key not in mutable}
            != {key: value for key, value in bound.items() if key not in mutable}):
        return False
    before, after = original["scope"], bound["scope"]
    if before.get("bound"):
        return before == after
    return (before.get("mode") == after.get("mode") == "natural"
            and set(after) == set(before)
            and set(after.get("existing_targets", []))
            <= set(original["project_axioms"]) | set(original["project_sorries"]))


def project_coverage(hooks, root: Path, baseline: dict) -> dict | None:
    """List the modules that the selected libraries require."""
    if "verification_scope" not in baseline:
        return None
    layout = hooks.scoped_layout(root, hooks.workspace_layout(root), baseline)
    verified, editable = hooks._verification_modules(layout), hooks._editable_modules(layout)
    return {
        "mode": "libraries", "scope_sha256": baseline["verification_scope"]["sha256"],
        "selected_libraries": list(baseline["verification_scope"]["selected_libraries"]),
        "verification_modules": dict(verified), "editable_modules": dict(editable),
        "readonly_imported_modules": {path: module for path, module in verified.items() if path not in editable},
        "byte_only_modules": {path: module for path, module in layout["modules"].items() if path not in verified},
    }


def candidate_build_reusable(hooks, cache_api, root: Path, contract: dict, candidate: dict, current: dict) -> bool:
    """Check the candidate build and any required compilation receipt."""
    verification = candidate.get("verification") or {}
    reusable = (verification.get("status") == "passed"
                and verification.get("policy_sha256") == hooks.policy_hash()
                and verification.get("source_identity") == current
                and candidate.get("build", {}).get("returncode") == 0)
    if reusable and contract.get("project_baseline", {}).get("project_scope") == "changes":
        reusable = cache_api.compiled_receipt_current(root, verification.get("compiled_receipt"))
    return reusable


def prepare_project_contract(
    hooks, project_api, pipeline, paths, dag: dict, state: dict, source: dict,
    chunks, requirements, spec, previous_contract, baseline, environment, main_sha,
) -> dict:
    """Check the original project inputs and bind the plan to its selected scope."""
    if not project_api.baseline_is_valid(baseline):
        raise ValueError(f"{pipeline} requires a verified existing-project baseline before chunking")
    if previous_contract:
        if not hooks._baseline_matches(state, previous_contract):
            raise ValueError(f"{pipeline} project preservation context changed during plan refinement")
        baseline = previous_contract["project_baseline"]
    bound_baseline = project_api.bind_scope(baseline, dag,
        **({"root": paths.project_root} if baseline.get("version") == 2 else {}))
    if not project_api.baseline_is_valid(bound_baseline):
        raise ValueError(f"{pipeline} could not bind the target scope to the project baseline")
    if environment is None:
        # Authoritative publication must reject changed Lake/config/dependency
        # inputs before invoking any introspection/build command. Draft checks
        # with an explicitly pinned environment remain read-only pure checks.
        project_api.require_pinned_inputs(
            paths.project_root, bound_baseline,
            allowed_new_paths=hooks.adopted_output_paths(previous_contract)
            if previous_contract else set(),
        )
    contract = hooks._seal_contract({
        "version": 3,
        **({"inspection_policy": 2} if bound_baseline.get("version") == 2 else {}),
        "fingerprint_version": previous_contract.get("fingerprint_version", 1) if previous_contract else 2,
        **({"representation_review_policy": previous_contract.get("representation_review_policy", 1)}
           if not previous_contract or "representation_review_policy" in previous_contract else {}),
        "solution_candidate": source["candidate_id"], "solution_sha256": source["sha256"],
        "requirements": requirements, "spec": spec, "spec_sha256": hooks.digest(spec),
        "project_baseline": bound_baseline,
        "environment": hooks.environment_identity(paths.project_root) if environment is None else environment,
        "source_main_sha": hooks._git(paths.project_root, "rev-parse", "HEAD") if main_sha is None else main_sha,
        "obligation_ids": sorted(row.get("task_id", row.get("id")) for row in chunks),
        "bindings": {}, "targets": {}, "external_declarations": {}, "prerequisite_declarations": {},
        "adopted_outputs": hooks.adopted_output_records(previous_contract),
    })
    return contract


class ContractInspectionError(ValueError):
    """Keep the declaration names and the errors from the Lean inspector."""

    def __init__(self, message: str, declaration_errors: list[dict] | None = None,
                 project_declarations: list[dict] | None = None):
        super().__init__(message)
        self.declaration_errors = declaration_errors or []
        self.project_declarations = project_declarations or []


class Contract:
    """Check the source and the evidence for each declaration."""

    _alpha_binders = staticmethod(_alpha_binders)
    _binding_tasks = staticmethod(_binding_tasks)
    _external_evidence = staticmethod(_external_evidence)
    _git = staticmethod(_git)
    _native_axioms = staticmethod(_native_axioms)
    _prerequisite_blocker = staticmethod(_prerequisite_blocker)
    _prerequisite_evidence = staticmethod(_prerequisite_evidence)
    _seal_contract = staticmethod(_seal_contract)
    _semantic_record = staticmethod(_semantic_record)
    digest = staticmethod(digest)
    measure = staticmethod(measure)
    prerequisite_blockers = staticmethod(prerequisite_blockers)
    observe_failure_inputs = observe_failure_inputs
    source_files = source_files
    _file_hashes = _file_hashes
    _dependency_file_hashes = _dependency_file_hashes
    module_for_file = module_for_file
    _external_records = _external_records

    def environment_identity(self, root: Path) -> dict:
        return environment_identity(self, self.jobs, root)

    def workspace_modules(self, root: Path) -> dict[str, str]:
        return self.workspace_layout(root)["modules"]

    def inspect_declarations(self, root: Path, tasks: list[dict]) -> dict:
        return self.inspect_environment(root, tasks)["targets"]

    def initialize_source_contract(self, paths, dag: dict) -> dict:
        """Publish a contract artifact, separate from read-only plan preparation."""
        return initialize_source_contract(self, self.PIPELINE, paths, dag)

    output_manifest_blockers = output_manifest_blockers

    def carry_forward_revalidation(self, paths, new_contract: dict, old_state: dict,
                                   new_chunks: list[dict], new_requirements: list[dict]) -> dict:
        """Fresh kernel evidence for unchanged completed tasks in a replanned contract.

    A failed check preserves nothing; it does not prevent a valid new plan from
    proceeding. Historical candidates and their old verification are never edited.
    """
        return carry_forward_revalidation(
            self, self.jobs, paths, new_contract, old_state, new_chunks, new_requirements,
        )

    def workspace_layout(self, root: Path) -> dict:
        return workspace_layout(self, self.jobs, root)


class SourceContract(Contract):
    """Check declarations from the supplied source."""

    def _load_state_api(self):
        """Load the state module when the contract needs it."""

        return self.state

    def _dependencies(self, root: Path) -> dict:
        """Pin actual dependency source bytes, including local/path dependencies.

    Build output is excluded. Do not trust the manifest revision alone when a
    shared package checkout can have local edits.
    """
        return _source_dependencies(self, root)

    def source_identity(self, root: Path, *, layout: dict | None = None) -> dict:
        """Return the commit, source digest and environment for the current project."""
        return source_identity(self, root, layout, project=False)

    def inspect_environment(self, root: Path, tasks: list[dict], *, layout: dict | None = None,
                            timings: dict | None = None,
                            external_declarations: list[str] | None = None,
                            prerequisite_declarations: list[str] | None = None,
                            _compiled_before: dict | None = None) -> dict:
        # Import every project module: generated/private dependencies are inspected by
        # the Lean helper, not filtered through the web blueprint presentation model.
        return source_inspect_environment(
            self, self.jobs, self.jobs, self.jobs, self.PIPELINE, root,
            tasks, layout=layout, timings=timings, external_declarations=external_declarations,
            prerequisite_declarations=prerequisite_declarations, _compiled_before=_compiled_before,
        )

    def freeze_formal_contract(self, paths, dag: dict) -> dict:
        """Build the chunker's scaffold and freeze its meaning before proof search."""
        return source_freeze_formal_contract(self, self.PIPELINE, paths, dag)

    def prepare_source_contract(self, paths, dag: dict, *, state: dict | None = None,
                                environment: dict | None = None, main_sha: str | None = None) -> dict:
        """Pin an informal plan without generating, building, or inspecting Lean.

    A plan records obligations, not trusted declarations. Only successful exact
    candidate checks can extend ``bindings`` and ``targets`` later.
    """

        return prepare_source_contract(
            self, self.state, paths, dag, state=state, environment=environment, main_sha=main_sha,
        )

    def invalidate_bindings(self, contract: dict, task_ids: set[str]) -> tuple[dict, set[str]]:
        """Explicit revisions invalidate actual meaning dependencies, not just DAG hints.

    Return new current state; never edit historical contracts or candidates. A
    removed binding can only be adopted again by another checked candidate.
    """
        return source_invalidate_bindings(contract, task_ids)

    def _check_incremental_contract(self, root: Path, contract: dict, tasks: list[dict], *, completed: set[str],
                                    proposed_outputs: list[dict] | None, task_id: str | None,
                                    stage: str, final: bool, layout: dict | None,
                                    environment: dict | None, timings: dict | None) -> dict:
        return _source_check_incremental_contract(
            self, self.jobs, root, contract, tasks, completed=completed,
            proposed_outputs=proposed_outputs, task_id=task_id, stage=stage, final=final, layout=layout,
            environment=environment, timings=timings,
        )

    def check_formal_contract(self, root: Path, contract: dict, tasks: list[dict],
                              *, completed: set[str], layout: dict | None = None,
                              environment: dict | None = None, timings: dict | None = None,
                              proposed_outputs: list[dict] | None = None, task_id: str | None = None,
                              stage: str = "complete", final: bool = False) -> dict:
        """Check exact adopted meaning; new representations extend it only on success."""
        return source_check_formal_contract(
            self, self.jobs, root, contract, tasks, completed=completed, layout=layout,
            environment=environment, timings=timings, proposed_outputs=proposed_outputs, task_id=task_id,
            stage=stage, final=final,
        )

    def _problem_matches(self, paths, state: dict) -> bool:
        try:
            return hashlib.sha256(paths.unity_md.read_bytes()).hexdigest() == state["problem_sha256"]
        except OSError:
            return False


class ProjectContract(Contract):
    """Check declarations in the original project."""

    _dependency_directory_name = _dependency_directory_name

    def _dependencies(self, root: Path) -> dict:
        """Pin actual dependency source bytes, including local/path dependencies.

    Build output is excluded. Do not trust the manifest revision alone when a
    shared package checkout can have local edits.
    """
        return _project_dependencies(self, root)

    def source_identity(self, root: Path, *, layout: dict | None = None) -> dict:
        """Return the commit, source digest and environment for the current project."""
        return source_identity(self, root, layout, project=True)

    def inspect_module_context(self, root: Path, module: str, *, layout: dict,
                               tasks: list[dict] | None = None, inventory_only: bool = True) -> dict:
        """Inspect one real import environment, never unrelated sibling modules."""
        return self.inspect_environment(root, tasks or [], layout=layout, module_context=[module],
                                   _inventory_only=inventory_only)

    def _inspect_contexts(self, root: Path, tasks: list[dict], *, layout: dict, timings: dict | None,
                          external_declarations: list[str] | None,
                          prerequisite_declarations: list[str] | None, inventory_only: bool) -> dict:
        return _inspect_contexts(
            self, self.jobs, root, tasks, layout=layout, timings=timings,
            external_declarations=external_declarations, prerequisite_declarations=prerequisite_declarations,
            inventory_only=inventory_only,
        )

    def inspect_environment(self, root: Path, tasks: list[dict], *, layout: dict | None = None,
                            timings: dict | None = None,
                            external_declarations: list[str] | None = None,
                            prerequisite_declarations: list[str] | None = None,
                            _compiled_before: dict | None = None,
                            _inventory_only: bool = False,
                            module_context: list[str] | None = None,
                            _optional_evidence: bool = False) -> dict:
        # New change-focused baselines inspect actual contexts independently;
        # explicit legacy all/library scopes retain their saved import semantics.
        return project_inspect_environment(
            self, self.jobs, self.jobs, self.jobs, self.PIPELINE, root, tasks, layout=layout,
            timings=timings, external_declarations=external_declarations,
            prerequisite_declarations=prerequisite_declarations, _compiled_before=_compiled_before,
            _inventory_only=_inventory_only, module_context=module_context,
            _optional_evidence=_optional_evidence,
        )

    def invalidate_bindings(self, contract: dict, task_ids: set[str]) -> tuple[dict, set[str]]:
        """Explicit revisions invalidate actual meaning dependencies, not just DAG hints.

    Return new current state; never edit historical contracts or candidates. A
    removed binding can only be adopted again by another checked candidate.
    """
        return project_invalidate_bindings(self, contract, task_ids)

    adopted_output_records = adopted_output_records

    def adopted_output_paths(self, contract: dict) -> set[str]:
        return {row["file"] for row in self.adopted_output_records(contract)}

    def adopted_output_tasks(self, contract: dict, *, root: Path | None = None) -> list[dict]:
        """Coverage includes retained files, without requiring removed scaffolds.

    Missing retained files can result from separately checked explicit cleanup;
    current bindings still undergo their ordinary declaration/existence checks.
    """
        return [{"task_id": row["task_id"], "lean_decl": row["declaration"], "lean_file": row["file"]}
                for row in self.adopted_output_records(contract)
                if root is None or (root / row["file"]).exists()]

    def _check_incremental_contract(self, root: Path, contract: dict, tasks: list[dict], *, completed: set[str],
                                    proposed_outputs: list[dict] | None, task_id: str | None,
                                    stage: str, final: bool, layout: dict | None,
                                    environment: dict | None, timings: dict | None) -> dict:
        return _project_check_incremental_contract(
            self, self.jobs, root, contract, tasks, completed=completed,
            proposed_outputs=proposed_outputs, task_id=task_id, stage=stage, final=final, layout=layout,
            environment=environment, timings=timings,
        )

    def check_formal_contract(self, root: Path, contract: dict, tasks: list[dict],
                              *, completed: set[str], layout: dict | None = None,
                              environment: dict | None = None, timings: dict | None = None,
                              proposed_outputs: list[dict] | None = None, task_id: str | None = None,
                              stage: str = "complete", final: bool = False) -> dict:
        """Check exact adopted meaning; new representations extend it only on success."""
        return project_check_formal_contract(
            self, self.jobs, root, contract, tasks, completed=completed, layout=layout,
            environment=environment, timings=timings, proposed_outputs=proposed_outputs, task_id=task_id,
            stage=stage, final=final,
        )

    def _problem_matches(self, paths, state: dict) -> bool:
        scope_bytes = self.inputs.scope_bytes
        try:
            return hashlib.sha256(scope_bytes(paths)).hexdigest() == state["problem_sha256"]
        except (OSError, ValueError, KeyError):
            return False

    def _candidate_build_reusable(self, root: Path, contract: dict, candidate: dict, current: dict) -> bool:
        """A changes-mode build receipt includes every actual compiled context."""
        return candidate_build_reusable(self, self.jobs, root, contract, candidate, current)

    migration = None

    def _load_pipeline_delta(self):
        """Get the checks for changes to the original project."""

        return self.delta

    def _load_project_api(self):
        """Get the checks for the original project."""

        return self.project

    def scoped_layout(self, root: Path, layout: dict, baseline: dict | None) -> dict:
        """Apply the approved scope to the workspace layout."""
        if self.migration is not None and (baseline and baseline.get("policy") == "migration-v1"):
            selected = {path: module for module, path in baseline["migration"]["selected_modules"].items()}
            if any(layout["modules"].get(path) != module for path, module in selected.items()):
                raise ValueError("migration selected module ownership changed")
            current = {path: module for path, module in layout["modules"].items()
                       if path in selected or path not in baseline["files"]}
            return {**layout, "verification_modules": current, "editable_modules": current,
                    "project_scope": baseline["project_scope"], "scope_sha256": baseline["migration"]["scope"]["sha256"]}
        if baseline and baseline.get("project_scope") == "changes":
            return self.delta.apply(root, layout, baseline)
        if not baseline or "verification_scope" not in baseline:
            return layout
        return self.project.apply(root, layout, baseline["verification_scope"])

    def project_verification(self, root: Path, baseline: dict, *, tasks: list[dict] | None = None) -> dict | None:
        """Record the modules that the controller checked."""
        if self.migration is not None and (baseline.get("policy") == "migration-v1"):
            coverage = self.migration.coverage
            return coverage(baseline)
        if baseline.get("project_scope") == "changes":
            layout = self.workspace_layout(root)
            if tasks:
                layout = self.delta.apply(root, layout, baseline, tasks=tasks)
            else:
                layout = self.scoped_layout(root, layout, baseline)
            verified = self._verification_modules(layout)
            return {"mode": "changes", "policy": "changes-v1", "inspection_policy": 2,
                    "baseline_sha256": baseline["sha256"],
                    "verification_modules": dict(verified),
                    "byte_only_modules": {path: module for path, module in layout["modules"].items()
                                          if path not in verified},
                    "contexts": sorted(set(verified.values())), "normal_default_build": True}
        return project_coverage(self, root, baseline)

    def freeze_formal_contract(self, paths, dag: dict) -> dict:
        """Reject a request to replace the original project with a scaffold."""
        raise ValueError(f"{self.PIPELINE} requires a version-3 source plan and existing-project baseline; "
                         "scaffold creation/checkpointing is not supported")

    def _baseline_matches(self, state: dict, contract: dict) -> bool:
        """Check that the contract uses the original project baseline."""
        original = state.get("project_baseline") or {}
        bound = contract.get("project_baseline") or {}
        if self.migration is not None and (
                original.get("policy") == "migration-v1" or bound.get("policy") == "migration-v1"):
            return (original == bound and self.project.baseline_is_valid(original)
                    and contract.get("migration_policy") == 1)
        if original.get("version") == 2 or bound.get("version") == 2:
            return (self.project.baseline_is_valid(original)
                    and self.project.baseline_is_valid(bound)
                    and bound.get("scope", {}).get("bound") is True
                    and contract.get("inspection_policy") == 2
                    and self.delta.baseline_matches(original, bound))
        return baseline_matches(self.project, original, bound)

    def _project_context_issues(self, root: Path, contract: dict, actual_tasks: list[dict], *,
                                completed: set[str], final: bool) -> list[str]:
        """Check that each change is in the permitted scope."""
        return _project_context_issues(
            self, self.project, root, contract, actual_tasks, completed=completed, final=final,
        )

    def prepare_source_contract(self, paths, dag: dict, *, state: dict | None = None,
                                environment: dict | None = None, main_sha: str | None = None) -> dict:
        """Record the plan. Only a successful candidate check can extend the contract."""
        state = self.state.load_state(paths.forum) if state is None else state
        source = self.state.formal_source(state)
        if (not source or dag.get("solution_candidate") != source["candidate_id"]
                or dag.get("solution_sha256") != source["sha256"]):
            raise ValueError("informal plan must target the current supplied-source snapshot")
        chunks = dag["chunks"]
        requirements = self.normalize_requirements(dag["requirements"], chunks,
                                             {row["ref_id"] for row in source["source_refs"]})
        spec = self.normalize_spec(dag.get("spec"), source=source, requirements=requirements,
                              tasks=chunks, allow_unresolved=True)
        previous_contract = state.get("formalization", {}).get("contract") or {}
        baseline = state.get("project_baseline") or {}
        if self.migration is not None and (baseline.get("policy") == "migration-v1"):
            prepare_contract = self.migration.prepare_contract
            return prepare_contract(paths, dag, state=state, environment=environment, main_sha=main_sha)
        return prepare_project_contract(
            self, self.project, self.PIPELINE, paths, dag, state, source, chunks, requirements,
            spec, previous_contract, baseline, environment, main_sha,
        )

    def snapshot_is_current(self, paths, state: dict, snapshot: dict, *, require_complete: bool = True) -> bool:
        """Check the review snapshot against the current project."""
        if self.migration is not None and (
                (state.get("formalization", {}).get("contract") or {}).get("migration_policy") == 1):
            migration_current = self.migration.snapshot_is_current
            return migration_current(paths, state, snapshot, require_complete=require_complete)

        source_matches = self.inputs.source_matches
        representation_snapshot = self.reviews.snapshot
        repair_digest = self.state.repair_digest
        return snapshot_is_current(
            self, self.jobs, source_matches, representation_snapshot, repair_digest,
            paths, state, snapshot, require_complete=require_complete, project_api=self.project,
        )

    def verify_final_project(self, paths, state: dict) -> dict:
        """Verify the final project and save the evidence for review."""
        if self.migration is not None and (
                (state.get("formalization", {}).get("contract") or {}).get("migration_policy") == 1):
            verify_final = self.migration.verify_final
            return verify_final(paths, state)

        source_matches = self.inputs.source_matches
        representation_snapshot = self.reviews.snapshot
        interface_available = self.state.interface_available
        repair_digest = self.state.repair_digest
        return _verify_final_project(
            self, self, self.jobs, source_matches, representation_snapshot,
            interface_available, repair_digest, self.PIPELINE, paths, state, project_api=self.project,
        )
