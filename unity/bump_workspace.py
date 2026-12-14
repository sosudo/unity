"""Run project jobs and inspect the Lean workspace for Bump."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from contextvars import ContextVar
from pathlib import Path
from threading import Event

from .core import workspace
from .core.workspace import (
    _cancel_process,
    _checked_files,
    _directory,
    _read,
    _report,
    _signal_process,
    _write,
    compiled_identity,
    compiled_receipt_current,
    lookup,
)

_hooks = sys.modules[__name__]


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


_cancellation: ContextVar[Event | None] = ContextVar("bump_job_cancellation", default=None)
_held_build_locks: ContextVar[tuple] = ContextVar("bump_build_locks", default=())


def cancellation_scope(event: Event | None):
    """Apply the cancellation request to nested checks."""
    return workspace.cancellation_scope(_cancellation, event)


def cancellation_disabled():
    """Permit recovery after a cancellation."""
    return cancellation_scope(None)


def check_cancelled() -> None:
    """Stop the check if the controller requests cancellation."""
    workspace.check_cancelled(_cancellation, JobCancelled, "bump")


def _jobs_dir(project_root: Path) -> Path:
    """Get the job directory for this pipeline."""
    return workspace.jobs_dir(project_root, "bump")


def _build_lock(project_root: Path):
    """Get exclusive access to the build."""
    return workspace.build_lock(project_root, "bump", _cancellation, check_cancelled, _held_build_locks)


def _stream_output(proc, callback, input_text=None):
    """Send new output to the caller during the build."""
    return workspace.stream_output(check_cancelled, proc, callback, input_text)


def process_identity(pid: int) -> dict | None:
    """Read the Linux process identity. Return None if the data is incomplete."""
    try:
        namespace = os.stat(f"/proc/{pid}/ns/pid").st_ino
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        ticks = int(fields[19])
        if not boot:
            return None
        return {"pid_namespace": namespace, "boot_id": boot, "start_ticks": ticks}
    except (OSError, ValueError, IndexError):
        return None


def _live_owned_record(record: dict) -> bool:
    """Check the namespace, boot ID, process start time and group."""
    try:
        pid = int(record["pid"])
        if pid <= 1:
            return False
        current_namespace = os.stat("/proc/self/ns/pid").st_ino
        if record.get("pid_namespace") != current_namespace:
            return False
        identity = process_identity(pid)
        return bool(identity and all(record.get(key) == value for key, value in identity.items())
                    and (not record.get("pgid") or os.getpgid(pid) == record["pgid"]))
    except (OSError, KeyError, TypeError, ValueError):
        return False


def _resolve_tool(args: list[str], project_root: Path, cwd: Path | None) -> None:
    """Use the executable from the setup record before the Lake environment variable."""
    if args and args[0] in {"lake", "lean"}:
        selected = ""
        setup_path = Path(cwd or project_root) / ".unity" / "bump" / "setup.json"
        if setup_path.is_file():
            setup = json.loads(setup_path.read_text())
            if setup.get("schema") == "compiler-migration-v2":
                selected = setup.get("toolchain", {}).get(args[0], {}).get("executable", "")
        receipt_selected = bool(selected)
        selected = selected or (os.environ.get("UNITY_REAL_LAKE", "").strip() if args[0] == "lake" else "")
        workspace.bind_executable(args, selected, "Invalid configured Bump toolchain executable"
                             if receipt_selected else "Invalid UNITY_REAL_LAKE executable")


def _add_identity(record: dict, pid: int) -> None:
    """Add the process identity and worker session to the job record."""
    identity = process_identity(pid)
    if identity:
        record.update(identity)
    session = os.environ.get("UNITY_BUMP_WORKER_SESSION", "")
    if session:
        record["worker_session"] = session


def _close_record(record_path: Path, record: dict, proc, client_group: bool) -> None:
    """Record closure only after the process and its private group stop."""
    job_id = record["job_id"]
    closed = proc.poll() is not None
    if closed and os.name == "posix" and not client_group:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            closed = False
        else:
            closed = False
    if closed and record_path.exists():
        if not client_group and record.get("worker_session"):
            certificate_dir = record_path.parent / "closed"
            certificate_dir.mkdir(exist_ok=True)
            certificate = {"record_sha256": hashlib.sha256(record_path.read_bytes()).hexdigest(),
                           "job_id": job_id, "worker_session": record.get("worker_session"),
                           "group_empty": True, "closed_at": time.time()}
            destination = certificate_dir / (job_id + ".json")
            temporary = destination.with_suffix(".tmp")
            temporary.write_text(json.dumps(certificate, sort_keys=True))
            os.replace(temporary, destination)
        record_path.unlink(missing_ok=True)


def run(
    project_root: Path,
    args: list[str],
    *,
    cwd: Path | None = None,
    owner: str = "Unity",
    task_id: str = "",
    serialize_build: bool = False,
    timings: dict | None = None,
    passthrough_stdio: bool = False,
    input: str | None = None,
    on_output=None,
) -> subprocess.CompletedProcess:
    """Run one registered job with the cancellation state of this pipeline."""
    return workspace.run(
        sys.modules[__name__], project_root, args, cwd=cwd, owner=owner, task_id=task_id,
        serialize_build=serialize_build, timings=timings, passthrough_stdio=passthrough_stdio, input=input,
        on_output=on_output, resolve=_resolve_tool, add_identity=_add_identity, close_record=_close_record,
    )


def terminate(project_root: Path, *, owner: str | None = None) -> int:
    """Stop only processes with a verified identity. Keep records that fail the check."""
    directory = _jobs_dir(project_root)
    records = []
    for path in directory.glob("*.json"):
        if path.is_symlink():
            continue
        try:
            record = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if (owner is None or record.get("owner") == owner) and _live_owned_record(record):
            records.append((path, record))
    # A pidfd binds each signal to the same process even if its numeric PID is
    # reused between validation and delivery. A saved PGID alone cannot be
    # pinned, so never signal a saved group by number.
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return 0
    signalled = set()
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for path, record in records:
            if not path.exists() or not _live_owned_record(record):
                continue
            try:
                fd = os.pidfd_open(int(record["pid"]), 0)
            except OSError:
                continue
            try:
                if not _live_owned_record(record):
                    continue
                signal.pidfd_send_signal(fd, sig)
                signalled.add(str(path))
            except (ProcessLookupError, PermissionError):
                pass
            finally:
                os.close(fd)
        if sig == signal.SIGTERM and signalled:
            time.sleep(0.25)
    return len(signalled)


class CacheUnavailable(workspace.CacheUnavailable):
    """Report a failure to store the bump import data."""


def publish(root: Path, key: str, report: dict, before: dict | None) -> dict | None:
    """Save the bump report if the input hashes agree."""
    return workspace.publish("bump", CacheUnavailable, root, key, report, before)


def compiled_receipt(root: Path, identity: dict | None) -> dict | None:
    """Store the list of compiled inputs for bump."""
    return workspace.compiled_receipt("bump", root, identity)


def _run_native(root: Path, command: list[str], *, name: str):
    """Run one command to prepare a Lean inspector."""
    return workspace.run_native(_hooks, root, command, name=name,
                      error=f"Lean {name} inspector preparation failed: ")


def _toolchain_identity(root: Path, *, name: str, lake_args=()) -> dict:
    """Read the toolchain identity for this project."""
    return workspace.toolchain_identity(_run_native, root, name=name, lake_args=lake_args)


def _checked_options(values):
    """Check the Lake options after the source file is available."""
    from .bump_dependencies import checked_lake_args

    return checked_lake_args(values)


def executable(
    root: Path,
    source: Path,
    *,
    name: str,
    link_args: tuple[str, ...] = (),
    timings: dict | None = None,
    lake_args=(),
) -> Path:
    """Get the native inspector for this source and toolchain."""
    return workspace.executable(
        "bump", _run_native, _toolchain_identity, root, source,
        name=name, link_args=link_args, timings=timings,
        lake_args=lake_args, check_options=_checked_options,
    )


def _run(root: Path, command: list[str]):
    """Run the workspace inspector."""
    return workspace.run_inspector(_hooks, root, command)


def _executable(root: Path, *, timings: dict | None = None, lake_args=()) -> Path:
    """Get the native inspector for the local Lean source file."""
    return executable(
        root, Path(__file__).with_suffix(".lean"), name="workspace",
        link_args=("-lLake",), timings=timings, lake_args=lake_args,
    )


def discover(root: Path, files: list[str], *, executable: Path | None = None, lake_args=()) -> dict:
    """Use the Lake configuration to map Lean files to module names."""
    root = Path(root).resolve()
    files = _checked_files(root, files) if files != ["--layout-only"] else files
    from .bump_dependencies import checked_lake_args
    lake_args = checked_lake_args(lake_args)
    executable = executable if executable is not None else _executable(root, lake_args=lake_args)
    return workspace.discover(_run, root, files, executable, lake_args=lake_args, report_reader=_report)


def read_imports(root: Path, files: list[str], *, executable: Path | None = None, lake_args=()) -> dict[str, list[str]]:
    """Read direct imports without elaboration. Lean adds Init unless the header has prelude."""
    root = Path(root).resolve()
    files = _checked_files(root, files)
    if not files:
        return {}
    from .bump_dependencies import checked_lake_args
    lake_args = checked_lake_args(lake_args)
    executable = executable if executable is not None else _executable(root, lake_args=lake_args)
    return workspace.read_imports(_run, _report, root, files, executable, lake_args=lake_args)
