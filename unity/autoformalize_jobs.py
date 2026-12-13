"""Track the processes that the Autoformalize controller starts. Stop these processes when the
controller cancels the work.
"""

from __future__ import annotations

import subprocess
import sys
from contextvars import ContextVar
from pathlib import Path
from threading import Event

from .core import jobs
from .core.jobs import _cancel_process, _signal_process


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


_cancellation: ContextVar[Event | None] = ContextVar("autoformalize_job_cancellation", default=None)


def cancellation_scope(event: Event | None):
    """Apply the cancellation request to nested checks."""
    return jobs.cancellation_scope(_cancellation, event)


def cancellation_disabled():
    """Permit recovery after a cancellation."""
    return cancellation_scope(None)


def check_cancelled() -> None:
    """Stop the check if the controller requests cancellation."""
    jobs.check_cancelled(_cancellation, JobCancelled, "autoformalize")


def _jobs_dir(project_root: Path) -> Path:
    """Get the job directory for this pipeline."""
    return jobs.jobs_dir(project_root, "autoformalize")


def _build_lock(project_root: Path):
    """Get exclusive access to the build."""
    return jobs.build_lock(project_root, "autoformalize", _cancellation, check_cancelled)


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
) -> subprocess.CompletedProcess:
    """Run one registered job with the cancellation state of this pipeline."""
    return jobs.run(
        sys.modules[__name__], project_root, args, cwd=cwd, owner=owner, task_id=task_id,
        serialize_build=serialize_build, timings=timings, passthrough_stdio=passthrough_stdio, input=input,
    )


def terminate(project_root: Path, *, owner: str | None = None) -> int:
    """Stop the jobs for one owner or for the full pipeline."""
    return jobs.terminate(_jobs_dir(project_root), owner=owner)
