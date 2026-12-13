"""Run controller jobs and keep the cancellation state of each pipeline separate."""

from __future__ import annotations

import codecs
import fcntl
import json
import os
import selectors
import signal
import subprocess
import time
import uuid
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from threading import Event, get_ident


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

    with maybe_locked():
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
