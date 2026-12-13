"""Track the processes that the Optimize controller starts. Stop these processes when the
controller cancels the work.
"""

from __future__ import annotations

import os
import subprocess
import sys
from contextvars import ContextVar
from pathlib import Path
from threading import Event

from .core import jobs
from .core.jobs import _cancel_process, _signal_process


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


_cancellation: ContextVar[Event | None] = ContextVar("optimize_job_cancellation", default=None)
_held_build_locks: ContextVar[tuple] = ContextVar("optimize_build_locks", default=())


def cancellation_scope(event: Event | None):
    """Apply the cancellation request to nested checks."""
    return jobs.cancellation_scope(_cancellation, event)


def cancellation_disabled():
    """Permit recovery after a cancellation."""
    return cancellation_scope(None)


def check_cancelled() -> None:
    """Stop the check if the controller requests cancellation."""
    jobs.check_cancelled(_cancellation, JobCancelled, "optimize")


def _jobs_dir(project_root: Path) -> Path:
    """Get the job directory for this pipeline."""
    return jobs.jobs_dir(project_root, "optimize")


def _build_lock(project_root: Path):
    """Get exclusive access to the build."""
    return jobs.build_lock(project_root, "optimize", _cancellation, check_cancelled, _held_build_locks)


def _stream_output(proc, callback, input_text=None):
    """Send new output to the caller during the build."""
    return jobs.stream_output(check_cancelled, proc, callback, input_text)


def _resolve_tool(args: list[str], project_root: Path, cwd: Path | None) -> None:
    """Get the configured Lake or Lean executable."""
    if args and args[0] in {"lake", "lean"}:
        key = "UNITY_REAL_LAKE" if args[0] == "lake" else "UNITY_REAL_LEAN"
        jobs.bind_executable(args, os.environ.get(key, "").strip(), "Invalid " + key + " executable")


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
    return jobs.run(
        sys.modules[__name__], project_root, args, cwd=cwd, owner=owner, task_id=task_id,
        serialize_build=serialize_build, timings=timings, passthrough_stdio=passthrough_stdio, input=input,
        on_output=on_output, resolve=_resolve_tool,
    )


def terminate(project_root: Path, *, owner: str | None = None) -> int:
    """Stop the jobs for one owner or for the full pipeline."""
    return jobs.terminate(_jobs_dir(project_root), owner=owner)
