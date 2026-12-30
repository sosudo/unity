"""Run build jobs and check worker commands. Cache the Lean workspace and compiler data."""

from __future__ import annotations

import codecs
import fcntl
import hashlib
import json
import os
import platform
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from threading import Event, get_ident
from typing import Mapping, Sequence

from .. import artifacts
from . import trial


@contextmanager
def cancellation_scope(cancellation: ContextVar, event: Event | None):
    """Apply the cancellation request to all nested checks in this context."""
    token = cancellation.set(event)
    try:
        yield
    finally:
        cancellation.reset(token)


def check_cancelled(cancellation: ContextVar, error: type[Exception], pipeline: str) -> None:
    """Stop the check if the controller requests cancellation."""
    event = cancellation.get()
    if event is not None and event.is_set():
        raise error(f"{pipeline} verification cancelled")


def _signal_process(proc, sig: int, *, client_group: bool = False) -> None:
    """Send a signal to the process or its private group."""
    if (os.name != "posix" or client_group) and proc.poll() is not None:
        return
    try:
        if os.name == "posix" and not client_group:
            os.killpg(proc.pid, sig)
        else:
            proc.send_signal(sig)
    except ProcessLookupError:
        pass


def _cancel_process(proc, *, client_group: bool = False) -> None:
    """Stop the child process and wait for it to exit."""
    _signal_process(proc, signal.SIGTERM, client_group=client_group)
    try:
        proc.communicate(timeout=0.25)
    except subprocess.TimeoutExpired:
        _signal_process(proc, signal.SIGKILL, client_group=client_group)
        proc.communicate()


def jobs_dir(project_root: Path, pipeline: str) -> Path:
    """Get the job directory for this pipeline. Create it if necessary."""
    path = Path(project_root) / ".unity" / "jobs" / pipeline
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def build_lock(project_root: Path, pipeline: str, cancellation: ContextVar, check_cancelled,
               held: ContextVar | None = None):
    """Wait for exclusive access to the build. Check for cancellation while you wait."""
    path = Path(project_root) / ".unity" / "forum" / f"{pipeline}-build.lock"
    if held is not None:
        identity = (str(path.resolve()), get_ident())
        if identity in held.get():
            yield
            return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        while True:
            check_cancelled()
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                event = cancellation.get()
                event.wait(0.1) if event is not None else time.sleep(0.1)
        if held is not None:
            token = held.set((*held.get(), identity))
        try:
            yield
        finally:
            if held is not None:
                held.reset(token)
            fcntl.flock(handle, fcntl.LOCK_UN)


def stream_output(check_cancelled, proc, callback, input_text):
    """Read both output streams. Check for cancellation before each read cycle."""
    if input_text is not None:
        proc.stdin.write(input_text)
        proc.stdin.close()
    chunks = {"stdout": [], "stderr": []}
    decoders = {name: codecs.getincrementaldecoder("utf-8")("replace") for name in chunks}
    with selectors.DefaultSelector() as selector:
        for name in chunks:
            selector.register(getattr(proc, name), selectors.EVENT_READ, name)
        while selector.get_map():
            check_cancelled()
            for key, _ in selector.select(timeout=0.1):
                payload = os.read(key.fileobj.fileno(), 65536)
                name = key.data
                text = decoders[name].decode(payload, final=not payload)
                if text:
                    chunks[name].append(text)
                    callback(name, text)
                if not payload:
                    selector.unregister(key.fileobj)
        while proc.poll() is None:
            check_cancelled()
            time.sleep(0.05)
    check_cancelled()
    return "".join(chunks["stdout"]), "".join(chunks["stderr"])


def bind_executable(args: list[str], selected: str, error: str) -> None:
    """Use the configured executable only if its absolute path is valid."""
    if selected:
        executable = Path(selected)
        if (not executable.is_absolute() or not executable.is_file()
                or not os.access(executable, os.X_OK)):
            raise ValueError(error)
        args[0] = selected


def resolve_lake(args: list[str], project_root: Path, cwd: Path | None) -> None:
    """Use the real Lake executable to prevent a second request for the same lock."""
    if args and args[0] == "lake":
        bind_executable(args, os.environ.get("UNITY_REAL_LAKE", "").strip(),
                        "Invalid UNITY_REAL_LAKE executable")


def run(
    jobs,
    project_root: Path,
    args: list[str],
    *,
    cwd: Path | None,
    owner: str,
    task_id: str,
    serialize_build: bool,
    timings: dict | None,
    passthrough_stdio: bool,
    input: str | None,
    on_output=None,
    resolve=resolve_lake,
    add_identity=None,
    close_record=None,
) -> subprocess.CompletedProcess:
    """Register and run one job. Keep the language server in the client group."""
    if passthrough_stdio and serialize_build:
        raise ValueError("an interactive server must not hold the build lock")
    if passthrough_stdio and on_output is not None:
        raise ValueError("interactive stdio cannot also be captured as build events")
    if on_output is not None and input is not None:
        raise ValueError("streamed build events do not support a buffered stdin payload")
    args = list(args)
    measured_build = (task_id == "workflow-build" or
                      args[:1] == ["lake"] and "build" in args[1:3] and trial.planned())
    resolve(args, project_root, cwd)
    project_root = Path(project_root).resolve()
    cwd = Path(cwd or project_root).resolve()
    job_id = uuid.uuid4().hex
    record_path = jobs._jobs_dir(project_root) / f"{job_id}.json"

    @contextmanager
    def maybe_locked():
        """Measure the lock wait and the process time separately."""
        queued = time.monotonic() if timings is not None else 0.0
        acquired = None
        try:
            with jobs._build_lock(project_root) if serialize_build else nullcontext():
                if timings is not None:
                    acquired = time.monotonic()
                    timings["lock_wait_seconds"] = acquired - queued
                yield
        finally:
            if timings is not None:
                finished = time.monotonic()
                if acquired is None:
                    timings["lock_wait_seconds"] = finished - queued
                    timings["process_seconds"] = 0.0
                else:
                    timings["process_seconds"] = finished - acquired

    with maybe_locked(), trial.build_time() if measured_build else nullcontext():
        jobs.check_cancelled()
        # leanclient starts the Lake shim as a process-group leader, then kills
        # that group on close. Keep the real server inside it, not in a detached
        # group. Other callers still get a private, safely cancellable job group.
        client_group = (
            passthrough_stdio and os.name == "posix" and os.getpgrp() == os.getpid()
        )
        proc = subprocess.Popen(
            args,
            cwd=cwd,
            stdin=subprocess.PIPE if input is not None else None,
            stdout=None if passthrough_stdio else subprocess.PIPE,
            stderr=None if passthrough_stdio else subprocess.PIPE,
            text=True,
            start_new_session=os.name == "posix" and not client_group,
        )
        record = {
            "job_id": job_id,
            "pid": proc.pid,
            "pgid": (os.getpgrp() if client_group else proc.pid) if os.name == "posix" else None,
            "owner": owner,
            "task_id": task_id,
            "command": args,
            "cwd": str(cwd),
            "started_at": time.time(),
        }
        if add_identity is not None:
            add_identity(record, proc.pid)
        if passthrough_stdio:
            record["passthrough_stdio"] = True
        try:
            temporary = record_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(record, sort_keys=True))
            os.replace(temporary, record_path)
            jobs.check_cancelled()  # Closes the cancellation-before-registration race.
            if on_output is not None:
                stdout, stderr = jobs._stream_output(proc, on_output, input)
            elif jobs._cancellation.get() is None:
                stdout, stderr = proc.communicate(input=input) if input is not None else proc.communicate()
            else:
                pending_input = input
                while True:
                    jobs.check_cancelled()
                    try:
                        stdout, stderr = proc.communicate(input=pending_input, timeout=0.1)
                        break
                    except subprocess.TimeoutExpired:
                        pending_input = None
                jobs.check_cancelled()
            return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
        except BaseException:
            jobs._cancel_process(proc, client_group=client_group)
            raise
        finally:
            if on_output is not None:
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
            if close_record is None:
                record_path.unlink(missing_ok=True)
            else:
                close_record(record_path, record, proc, client_group)
            record_path.with_suffix(".tmp").unlink(missing_ok=True)


def terminate(directory: Path, *, owner: str | None) -> int:
    """Stop registered jobs. If you specify an owner, stop only that owner's jobs."""
    records: list[tuple[Path, dict]] = []
    for path in directory.glob("*.json"):
        try:
            record = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            path.unlink(missing_ok=True)
            continue
        if owner is None or record.get("owner") == owner:
            # LSP clients may SIGKILL their whole group, including the shim
            # before its finally block runs. Prune that stale registration;
            # never signal a different group after a PID has been reused.
            if record.get("passthrough_stdio") and os.name == "posix":
                try:
                    live_group = os.getpgid(int(record["pid"]))
                except ProcessLookupError:
                    path.unlink(missing_ok=True)
                    continue
                if live_group != record.get("pgid"):
                    path.unlink(missing_ok=True)
                    continue
            records.append((path, record))

    for sig in (signal.SIGTERM, signal.SIGKILL):
        for path, record in records:
            # ``run`` removes the record after reaping the process. Avoid
            # signalling a rapidly reused PID during the hard-kill pass.
            if sig == signal.SIGKILL and not path.exists():
                continue
            pid = int(record.get("pid") or 0)
            if pid <= 0:
                continue
            try:
                if os.name == "posix" and record.get("pgid"):
                    os.killpg(int(record["pgid"]), sig)
                else:
                    os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        if sig == signal.SIGTERM and records:
            time.sleep(0.25)

    for path, _ in records:
        path.unlink(missing_ok=True)
    return len(records)


class CacheUnavailable(ValueError):
    """Keep the observed import identity if the cache write fails."""

    def __init__(self, identity: dict):
        """Save the identity of the compiled inputs."""
        super().__init__("compiled import hint could not be stored")
        self.identity = identity


def _directory(root: Path) -> Path:
    """Get the cache directory. Reject a symbolic link."""
    directory = root / ".unity" / "verification-cache"
    if directory.is_symlink():
        raise ValueError("inspection cache cannot be a symlink")
    return directory


def _read(path: Path) -> dict:
    """Read a JSON object from a cache entry."""
    if path.is_symlink():
        raise ValueError("inspection cache entry cannot be a symlink")
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("invalid inspection cache entry")
    return value


def _write(path: Path, value: dict) -> None:
    """Replace one cache entry after the write is complete."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{uuid.uuid4().hex}.json")
    try:
        temporary.write_text(json.dumps(value, sort_keys=True) + "\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def compiled_identity(modules: list[str]) -> dict:
    """Hash the compiled modules and record each missing companion file."""
    if not isinstance(modules, list) or not modules:
        raise ValueError("missing compiled import closure")
    result = {}
    for filename in sorted(set(modules)):
        if not isinstance(filename, str) or not Path(filename).is_absolute() or not filename.endswith(".olean"):
            raise ValueError("invalid compiled module path")
        base = Path(filename)
        if not base.is_file():
            raise ValueError("missing compiled module")
        # importAll can load private/server data and interpreter IR. Absence is
        # recorded too, so a newly appearing companion invalidates reuse.
        for path in (base, Path(filename + ".server"), Path(filename + ".private"),
                     base.with_suffix(".ir"), base.with_suffix(".ir.sig")):
            if not path.exists():
                result[str(path)] = None
                continue
            if not path.is_file():
                raise ValueError("compiled input is not a regular file")
            hashed = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    hashed.update(block)
            result[str(path)] = {"path": str(path.resolve()), "sha256": hashed.hexdigest()}
    return result


def lookup(root: Path, key: str) -> tuple[dict | None, dict | None]:
    """Check the compiled inputs and return the cached report and the current file hashes."""
    before = None
    try:
        directory = _directory(root)
        try:
            entry = _read(directory / f"{key}.json")
        except (OSError, ValueError):
            entry = _read(directory / "imports.json")
        before = compiled_identity(entry["compiled_modules"])
        if entry.get("key") != key or entry.get("compiled_identity") != before:
            return None, before
        payload = artifacts.artifact_bytes(root / ".unity" / "artifacts", entry["artifact_id"])
        if hashlib.sha256(payload).hexdigest() != entry["sha256"]:
            return None, before
        report = json.loads(payload)
        if not isinstance(report, dict) or report.get("compiled_modules") != entry["compiled_modules"]:
            return None, before
        return report, before
    except (OSError, ValueError, KeyError, TypeError):
        return None, before


def publish(pipeline: str, unavailable: type[CacheUnavailable], root: Path, key: str,
            report: dict, before: dict | None) -> dict | None:
    """Store the report only if the compiled inputs did not change during import."""
    try:
        modules = report["compiled_modules"]
        after = compiled_identity(modules)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    try:
        directory = _directory(root)
        _write(directory / "imports.json", {"compiled_modules": modules})
        if before is None or after != before:
            return
        record = artifacts.store_text(root / ".unity" / "artifacts",
            json.dumps(report, sort_keys=True), kind=f"{pipeline}_kernel_inspection", producer="Unity")
        _write(directory / f"{key}.json", {"key": key, "compiled_modules": modules,
            "compiled_identity": after, "artifact_id": record["artifact_id"], "sha256": record["sha256"]})
    except (OSError, ValueError, KeyError, TypeError):
        if before != after:
            raise unavailable(after)
        # Checked compiled identity does not depend on caching succeeding.
    return after


def compiled_receipt(pipeline: str, root: Path, identity: dict | None) -> dict | None:
    """Store the input hashes in an artifact and return its identifier and hash."""
    if not identity:
        return None
    try:
        record = artifacts.store_text(root / ".unity" / "artifacts", json.dumps(identity, sort_keys=True),
                                      kind=f"{pipeline}_compiled_inputs", producer="Unity")
        return {"artifact_id": record["artifact_id"], "sha256": record["sha256"]}
    except (OSError, ValueError):
        return None


def compiled_receipt_current(root: Path, receipt: dict | None) -> bool:
    """Check the artifact hash and compare the recorded files with the current files."""
    try:
        if not isinstance(receipt, dict):
            return False
        payload = artifacts.artifact_bytes(root / ".unity" / "artifacts", receipt["artifact_id"])
        if hashlib.sha256(payload).hexdigest() != receipt["sha256"]:
            return False
        expected = json.loads(payload)
        if not isinstance(expected, dict):
            return False
        modules = [name for name in expected if name.endswith(".olean")]
        return compiled_identity(modules) == expected
    except (OSError, ValueError, KeyError, TypeError):
        return False


def run_native(jobs, root: Path, command: list[str], *, name: str, error: str):
    """Run an inspector command with the build lock for this pipeline."""
    result = jobs.run(
        root, command, cwd=root, owner="Unity", task_id=name, serialize_build=True,
    )
    if result.returncode:
        output = "\n".join(part.rstrip() for part in (result.stdout, result.stderr) if part)
        raise ValueError(error + artifacts.preview_text(output, 3000))
    return result


def toolchain_identity(run_command, root: Path, *, name: str, lake_args=()) -> dict:
    """Read the Lean version and installation path for this project."""
    version = run_command(root, ["lake", *lake_args, "env", "lean", "--version"], name=name).stdout.strip()
    prefix = run_command(root, ["lake", *lake_args, "env", "lean", "--print-prefix"], name=name).stdout.strip()
    if not version or not prefix or not Path(prefix).is_dir():
        raise ValueError(f"could not identify the Lean toolchain for {name} inspection")
    return {"version": version, "sysroot": str(Path(prefix).resolve()),
            "platform": platform.system(), "machine": platform.machine()}


def executable(
    pipeline: str,
    run_command,
    identify,
    root: Path,
    source: Path,
    *,
    name: str,
    link_args: tuple[str, ...],
    timings: dict | None,
    lake_args=(),
    check_options=None,
) -> Path:
    """Build the inspector if the cache has no file for this source and toolchain."""
    started = time.monotonic()
    if timings is not None:
        timings.update(cache_hit=False, compile_seconds=0.0)
    try:
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            raise ValueError("invalid native inspector name")
        root = Path(root).resolve()
        source = Path(source).resolve()
        source_bytes = source.read_bytes()
        identity_args = {}
        if check_options is not None:
            lake_args = check_options(lake_args)
            identity_args["lake_args"] = lake_args
        toolchain = identify(root, name=name, **identity_args)
        interpreter_flags = (
            ["-Wl,--whole-archive", "-lleanmanifest", "-Wl,--no-whole-archive"]
            if os.name == "nt" else ["-rdynamic"]
        )
        recipe = {"version": 1, "link_args": list(link_args),
                  "interpreter_flags": interpreter_flags, "lean_flags": ["-R", "-c"]}
        # The original cache keys omit this field for pipelines without Lake options.
        if check_options is not None:
            recipe["lake_args"] = list(lake_args)
        key = hashlib.sha256(
            source_bytes + b"\0" + json.dumps(
                {"toolchain": toolchain, "recipe": recipe}, sort_keys=True,
            ).encode()
        ).hexdigest()
        cache = root / ".unity" / "bin" / f"{pipeline}-{name}"
        destination = cache / key
        binary = destination / (f"{name}.exe" if os.name == "nt" else name)

        def check_cache_paths():
            """Reject links in the cache directory and the executable path."""
            # .unity itself may intentionally link to shared run state. The
            # directories and executable we publish within it must not redirect.
            if any(path.is_symlink() for path in (cache.parent, cache, destination, binary)):
                raise ValueError(f"{name} inspector cache must not contain symlinks")

        check_cache_paths()
        if binary.is_file():
            if source.read_bytes() != source_bytes:
                raise ValueError(f"{name} inspector source changed during preparation")
            if timings is not None:
                timings["cache_hit"] = True
            return binary
        cache.mkdir(parents=True, exist_ok=True)
        # Each compiler owns a unique directory. Publish only a completed
        # executable so concurrent controllers never observe a partial hit.
        staging = Path(tempfile.mkdtemp(prefix="building-", dir=cache))
        try:
            generated_c = staging / f"{name}.c"
            built = staging / binary.name
            compile_started = time.monotonic()
            try:
                run_command(root, ["lake", *lake_args, "env", "lean", "-R", str(source.parent),
                                   "-c", str(generated_c), str(source)], name=name)
                run_command(root, ["lake", *lake_args, "env", "leanc", "-o", str(built),
                                   str(generated_c), *link_args, *interpreter_flags], name=name)
            finally:
                if timings is not None:
                    timings["compile_seconds"] = time.monotonic() - compile_started
            if not built.is_file():
                raise ValueError(f"{name} inspector compilation produced no executable")
            if source.read_bytes() != source_bytes or identify(root, name=name, **identity_args) != toolchain:
                raise ValueError(f"{name} inspector source or toolchain changed during compilation")
            check_cache_paths()
            destination.mkdir(parents=True, exist_ok=True)
            check_cache_paths()
            os.replace(built, binary)
        finally:
            # Exclusively this compiler's mkdtemp directory, never project input.
            shutil.rmtree(staging)
        return binary
    finally:
        if timings is not None:
            timings["preparation_seconds"] = time.monotonic() - started


def run_inspector(jobs, root: Path, command: list[str]):
    """Run the workspace inspector with the build lock."""
    return run_native(jobs, root, command, name="workspace",
                      error="Lake workspace inspection failed: ")


def _checked_files(root: Path, files: list[str]) -> list[str]:
    """Check each path and remove duplicate paths."""
    checked = []
    for name in files:
        if not isinstance(name, str) or not name or "\x00" in name:
            raise ValueError("invalid project source path")
        path = Path(name)
        if (path.is_absolute() or ".." in path.parts or path.suffix != ".lean"
                or path.as_posix() != name):
            raise ValueError(f"invalid project source path: {name}")
        source = root / path
        if (any(part.is_symlink() for part in (source, *source.parents))
                or not source.is_file() or source.resolve() != source):
            raise ValueError(f"project source is missing or noncanonical: {name}")
        if name not in checked:
            checked.append(name)
    return checked


def _read_json(result, action: str):
    """Read the last line of output as JSON."""
    try:
        return json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise ValueError(f"Lake workspace {action} did not return JSON") from exc


def _report(result, *, action: str) -> dict:
    """Read the report and reject the first set of reported problems."""
    report = _read_json(result, action)
    if not isinstance(report, dict) or not isinstance(report.get("issues"), list):
        raise ValueError(f"Lake workspace {action} returned an incomplete report")
    if report["issues"]:
        raise ValueError(f"Lake workspace {action} failed: " + "; ".join(map(str, report["issues"])))
    return report


def discover(run_command, root: Path, files: list[str], executable: Path, *,
             lake_args=(), report_reader=None) -> dict:
    """Read the module map. Check ownership only for projects that report it."""
    options = [part for arg in lake_args for part in ("--lake-option", *arg[2:].split("=", 1))]
    result = run_command(root, ["lake", *lake_args, "env", str(executable), *options, *files])
    if report_reader is None:
        # The original inspectors check the report structure before the issues.
        report = _read_json(result, "inspector")
    else:
        report = report_reader(result, action="inspector")
    if (not isinstance(report, dict) or not isinstance(report.get("modules"), dict)
            or not isinstance(report.get("traces"), dict)
            or not isinstance(report.get("build_dir"), str)
            or not isinstance(report.get("source_roots"), list)
            or not isinstance(report.get("unmatched"), list)
            or not isinstance(report.get("issues"), list)):
        raise ValueError("Lake workspace inspector returned an incomplete report")
    if report_reader is None:
        if report["issues"]:
            raise ValueError("Lake workspace inspection failed: " + "; ".join(map(str, report["issues"])))
    else:
        _check_ownership(report)
    return report


def _check_ownership(report: dict) -> None:
    """Check each owner and the optional list of default build targets."""
    if not isinstance(report.get("module_owners"), dict) or not isinstance(report.get("libraries"), list):
        raise ValueError("Lake workspace inspector returned an incomplete report")
    if (any(not isinstance(name, str) or not name for name in report["libraries"])
            or len(set(report["libraries"])) != len(report["libraries"])
            or set(report["module_owners"]) != set(report["modules"])):
        raise ValueError("Lake workspace inspector returned inconsistent ownership")
    for name, owners in report["module_owners"].items():
        if (not isinstance(owners, dict) or set(owners) != {"libraries", "executables"}
                or any(not isinstance(owners[key], list)
                       or any(not isinstance(value, str) or not value for value in owners[key])
                       or len(set(owners[key])) != len(owners[key])
                       for key in ("libraries", "executables"))
                or not (owners["libraries"] or owners["executables"])
                or not set(owners["libraries"]).issubset(report["libraries"])):
            raise ValueError(f"Lake workspace inspector returned invalid ownership for {name}")
    # Legacy fixtures may omit these fields; the changes policy requires them
    # explicitly before making any default-build coverage claim.
    if "default_modules" in report or "unknown_default_targets" in report:
        defaults = report.get("default_modules")
        unknown = report.get("unknown_default_targets")
        if (not isinstance(defaults, dict)
                or any(not isinstance(p, str) or not isinstance(m, str) or not m
                       for p, m in defaults.items())
                or not isinstance(unknown, list)
                or any(not isinstance(t, str) or not t for t in unknown)):
            raise ValueError("Lake workspace inspector returned invalid default-target coverage")


def read_imports(run_command, report_reader, root: Path, files: list[str], executable: Path, *,
                 lake_args=()) -> dict[str, list[str]]:
    """Read direct imports from each Lean header. Check each list of names."""
    result = run_command(root, ["lake", *lake_args, "env", str(executable), "--imports", *files])
    report = report_reader(result, action="import reader")
    imports = report.get("imports")
    if (not isinstance(imports, dict) or set(imports) != set(files)
            or any(not isinstance(names, list)
                   or any(not isinstance(name, str) or not name for name in names)
                   or len(set(names)) != len(names) for names in imports.values())):
        raise ValueError("Lake workspace import reader returned an incomplete import report")
    return imports


def controller_commands() -> set[str]:
    """Return a separate set of restricted commands for each pipeline."""
    return {"clean", "update", "upgrade", "init", "new"}


def _command_index(args: Sequence[str], command: str) -> int | None:
    """Find the first occurrence of a command."""
    try:
        return args.index(command)
    except ValueError:
        return None


def rejection(pipeline: str, args: Sequence[str], restricted: set[str], *,
              architect: bool = False, require_target: bool = True) -> str | None:
    """Return the reason for rejection, if applicable."""
    for command in restricted:
        if command in args and not (architect and command == "update"):
            return (
                f"`lake {command}` is controller-only in unity {pipeline} because "
                ".lake/packages is shared by every worktree"
            )

    exe = _command_index(args, "exe")
    if not architect and exe is not None and exe + 1 < len(args) and args[exe + 1] == "cache":
        return (
            f"`lake exe cache` is controller-only in unity {pipeline} because the "
            "Mathlib cache is shared by every worktree"
        )

    build = _command_index(args, "build") if require_target else None
    if build is not None:
        targets = [arg for arg in args[build + 1:] if arg and not arg.startswith("-")]
        if not targets:
            return (
                "bare `lake build` is reserved for Unity's authoritative main build; "
                "use Lean LSP, `lake env lean <file>`, or `lake build <target>`"
            )
    return None


def configured_args(args: Sequence[str], env: Mapping[str, str], key: str) -> list[str] | None:
    """Apply the controller options. Reject different options from a worker."""
    try:
        options = json.loads(env.get(key, "[]"))
        if not isinstance(options, list) or any(not isinstance(arg, str) or not arg.startswith("-K") for arg in options):
            raise ValueError("invalid configured Lake options")
        supplied = [arg for arg in args if arg.startswith("-K")]
        if supplied and supplied != options:
            raise ValueError("worker Lake options disagree with the controller configuration")
        return [*options, *[arg for arg in args if not arg.startswith("-K")]]
    except (ValueError, TypeError):
        print("error: worker must use the controller's configured Lake options", file=sys.stderr)
        return None


def run_guarded(pipeline: str, jobs, args: Sequence[str], env: Mapping[str, str],
        cwd: Path | None, rejected: str | None, *, configured: bool = False) -> int:
    """Run a permitted Lake command and return its exit code."""
    if rejected:
        print(f"error: {rejected}", file=sys.stderr)
        return 2

    prefix = f"UNITY_{pipeline.upper()}"
    real_lake = str(env.get("UNITY_REAL_LAKE") or "").strip()
    project_root = str(env.get(f"{prefix}_PROJECT_ROOT") or "").strip()
    if not real_lake or not Path(real_lake).is_file():
        print(f"error: {pipeline} Lake guard has no valid UNITY_REAL_LAKE", file=sys.stderr)
        return 2
    if not project_root or not Path(project_root).is_dir():
        print(f"error: {pipeline} Lake guard has no valid {prefix}_PROJECT_ROOT", file=sys.stderr)
        return 2

    env_index = _command_index(args, "env")
    command = next((item for item in args if item in {"build", "env"}), "")
    serialize = command == "build" or (
        env_index is not None and "lean" in args[env_index + 1:]
    )
    # The language server needs live input and output during initialization.
    if configured:
        interactive = next((arg for arg in args if not arg.startswith("-")), None) == "serve"
    else:
        interactive = bool(args) and args[0] == "serve"
    completed = jobs.run(
        Path(project_root),
        [real_lake, *args],
        cwd=Path(cwd or Path.cwd()),
        owner=str(env.get("UNITY_AGENT_NAME") or f"{pipeline}-worker"),
        task_id=str(env.get(f"{prefix}_TASK_ID") or ""),
        serialize_build=serialize,
        **({"passthrough_stdio": True} if interactive else {}),
    )
    if completed.stdout:
        sys.stdout.write(completed.stdout)
    if completed.stderr:
        sys.stderr.write(completed.stderr)
    return int(completed.returncode)


class Workspace:
    """Control jobs and run the Lean inspector in the selected project."""

    _cancel_process = staticmethod(_cancel_process)
    _signal_process = staticmethod(_signal_process)

    def cancellation_scope(self, event: Event | None):
        """Apply the cancellation request to nested checks."""
        return cancellation_scope(self._cancellation, event)

    def cancellation_disabled(self):
        """Permit recovery after a cancellation."""
        return self.cancellation_scope(None)

    def check_cancelled(self) -> None:
        """Stop the check if the controller requests cancellation."""
        check_cancelled(self._cancellation, self.JobCancelled, self.PIPELINE)

    def _jobs_dir(self, project_root: Path) -> Path:
        """Get the job directory for this pipeline."""
        return jobs_dir(project_root, self.PIPELINE)

    def run(
        self, project_root: Path,
        args: list[str],
        *,
        cwd: Path | None = None,
        owner: str = "Unity",
        task_id: str = "",
        serialize_build: bool = False,
        timings: dict | None = None,
        passthrough_stdio: bool = False,
        input: str | None = None,
    ) -> subprocess.CompletedProcess:
        """Run one registered job with the cancellation state of this pipeline."""
        return self.workspace.run(
            self, project_root, args, cwd=cwd, owner=owner, task_id=task_id,
            serialize_build=serialize_build, timings=timings, passthrough_stdio=passthrough_stdio, input=input,
        )

    def _run_native(self, root: Path, command: list[str], *, name: str):
        """Run one command to prepare a Lean inspector."""
        return run_native(self, root, command, name=name,
                          error=f"Lean {name} inspector preparation failed: ")

    def _run(self, root: Path, command: list[str]):
        """Run the workspace inspector."""
        return run_inspector(self, root, command)

    def _build_lock(self, project_root: Path):
        """Get exclusive access to the build."""
        return build_lock(project_root, self.PIPELINE, self._cancellation, self.check_cancelled)

    def terminate(self, project_root: Path, *, owner: str | None = None) -> int:
        """Stop the jobs for one owner or for the full pipeline."""
        return terminate(self._jobs_dir(project_root), owner=owner)

    def _toolchain_identity(self, root: Path, *, name: str) -> dict:
        """Read the toolchain identity for this project."""
        return toolchain_identity(self._run_native, root, name=name)

    def executable(self,
        root: Path,
        source: Path,
        *,
        name: str,
        link_args: tuple[str, ...] = (),
        timings: dict | None = None,
    ) -> Path:
        """Get the native inspector for this source and toolchain."""
        return executable(
            self.PIPELINE, self._run_native, self._toolchain_identity, root, source,
            name=name, link_args=link_args, timings=timings,
        )

    def _executable(self, root: Path, *, timings: dict | None = None) -> Path:
        """Get the native inspector for the local Lean source file."""
        return self.executable(
            root, self.inspector, name="workspace",
            link_args=("-lLake",), timings=timings,
        )

    def discover(self, root: Path, files: list[str], *, executable: Path | None = None) -> dict:
        """Use the Lake configuration to map Lean files to module names."""
        root = Path(root).resolve()
        executable = executable if executable is not None else self._executable(root)
        return self.workspace.discover(self._run, root, files, executable)

    _directory = staticmethod(_directory)
    _read = staticmethod(_read)
    _write = staticmethod(_write)
    compiled_identity = staticmethod(compiled_identity)
    compiled_receipt_current = staticmethod(compiled_receipt_current)
    lookup = staticmethod(lookup)

    def publish(self, root: Path, key: str, report: dict, before: dict | None) -> dict | None:
        """Save the report if the input hashes agree."""
        return self.workspace.publish(self.PIPELINE, self.CacheUnavailable, root, key, report, before)

    def compiled_receipt(self, root: Path, identity: dict | None) -> dict | None:
        """Save the list of compiled inputs for this pipeline."""
        return self.workspace.compiled_receipt(self.PIPELINE, root, identity)
