"""Run project jobs and inspect the Lean workspace for Formalize."""

from __future__ import annotations

import subprocess
import sys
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


_cancellation: ContextVar[Event | None] = ContextVar("formalize_job_cancellation", default=None)


def cancellation_scope(event: Event | None):
    """Apply the cancellation request to nested checks."""
    return workspace.cancellation_scope(_cancellation, event)


def cancellation_disabled():
    """Permit recovery after a cancellation."""
    return cancellation_scope(None)


def check_cancelled() -> None:
    """Stop the check if the controller requests cancellation."""
    workspace.check_cancelled(_cancellation, JobCancelled, "formalize")


def _jobs_dir(project_root: Path) -> Path:
    """Get the job directory for this pipeline."""
    return workspace.jobs_dir(project_root, "formalize")


def _build_lock(project_root: Path):
    """Get exclusive access to the build."""
    return workspace.build_lock(project_root, "formalize", _cancellation, check_cancelled)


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
    return workspace.run(
        sys.modules[__name__], project_root, args, cwd=cwd, owner=owner, task_id=task_id,
        serialize_build=serialize_build, timings=timings, passthrough_stdio=passthrough_stdio, input=input,
    )


def terminate(project_root: Path, *, owner: str | None = None) -> int:
    """Stop the jobs for one owner or for the full pipeline."""
    return workspace.terminate(_jobs_dir(project_root), owner=owner)


class CacheUnavailable(workspace.CacheUnavailable):
    """Report a failure to store the formalize import data."""


def publish(root: Path, key: str, report: dict, before: dict | None) -> dict | None:
    """Save the formalize report if the input hashes agree."""
    return workspace.publish("formalize", CacheUnavailable, root, key, report, before)


def compiled_receipt(root: Path, identity: dict | None) -> dict | None:
    """Store the list of compiled inputs for formalize."""
    return workspace.compiled_receipt("formalize", root, identity)


def _run_native(root: Path, command: list[str], *, name: str):
    """Run one command to prepare a Lean inspector."""
    return workspace.run_native(_hooks, root, command, name=name,
                      error=f"Lean {name} inspector preparation failed: ")


def _toolchain_identity(root: Path, *, name: str) -> dict:
    """Read the toolchain identity for this project."""
    return workspace.toolchain_identity(_run_native, root, name=name)


def executable(
    root: Path,
    source: Path,
    *,
    name: str,
    link_args: tuple[str, ...] = (),
    timings: dict | None = None,
) -> Path:
    """Get the native inspector for this source and toolchain."""
    return workspace.executable(
        "formalize", _run_native, _toolchain_identity, root, source,
        name=name, link_args=link_args, timings=timings,
    )


def _run(root: Path, command: list[str]):
    """Run the workspace inspector."""
    return workspace.run_inspector(_hooks, root, command)


def _executable(root: Path, *, timings: dict | None = None) -> Path:
    """Get the native inspector for the local Lean source file."""
    return executable(
        root, Path(__file__).with_suffix(".lean"), name="workspace",
        link_args=("-lLake",), timings=timings,
    )


def discover(root: Path, files: list[str], *, executable: Path | None = None) -> dict:
    """Use the Lake configuration to map Lean files to module names."""
    root = Path(root).resolve()
    files = _checked_files(root, files) if files != ["--layout-only"] else files
    executable = executable if executable is not None else _executable(root)
    return workspace.discover(_run, root, files, executable, report_reader=_report)


def read_imports(root: Path, files: list[str], *, executable: Path | None = None) -> dict[str, list[str]]:
    """Read direct imports without elaboration. Lean adds Init unless the header has prelude."""
    root = Path(root).resolve()
    files = _checked_files(root, files)
    if not files:
        return {}
    executable = executable if executable is not None else _executable(root)
    return workspace.read_imports(_run, _report, root, files, executable)
