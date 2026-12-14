"""Run project jobs and inspect the Lean workspace for Optimize."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from contextvars import ContextVar
from pathlib import Path
from threading import Event

from .core import workspace
from .core.workspace import _cancel_process, _checked_files, _report, _signal_process

_hooks = sys.modules[__name__]


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


_cancellation: ContextVar[Event | None] = ContextVar("optimize_job_cancellation", default=None)
_held_build_locks: ContextVar[tuple] = ContextVar("optimize_build_locks", default=())


def cancellation_scope(event: Event | None):
    """Apply the cancellation request to nested checks."""
    return workspace.cancellation_scope(_cancellation, event)


def cancellation_disabled():
    """Permit recovery after a cancellation."""
    return cancellation_scope(None)


def check_cancelled() -> None:
    """Stop the check if the controller requests cancellation."""
    workspace.check_cancelled(_cancellation, JobCancelled, "optimize")


def _jobs_dir(project_root: Path) -> Path:
    """Get the job directory for this pipeline."""
    return workspace.jobs_dir(project_root, "optimize")


def _build_lock(project_root: Path):
    """Get exclusive access to the build."""
    return workspace.build_lock(project_root, "optimize", _cancellation, check_cancelled, _held_build_locks)


def _stream_output(proc, callback, input_text=None):
    """Send new output to the caller during the build."""
    return workspace.stream_output(check_cancelled, proc, callback, input_text)


def _resolve_tool(args: list[str], project_root: Path, cwd: Path | None) -> None:
    """Get the configured Lake or Lean executable."""
    if args and args[0] in {"lake", "lean"}:
        key = "UNITY_REAL_LAKE" if args[0] == "lake" else "UNITY_REAL_LEAN"
        workspace.bind_executable(args, os.environ.get(key, "").strip(), "Invalid " + key + " executable")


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
        on_output=on_output, resolve=_resolve_tool,
    )


def terminate(project_root: Path, *, owner: str | None = None) -> int:
    """Stop the jobs for one owner or for the full pipeline."""
    return workspace.terminate(_jobs_dir(project_root), owner=owner)


def _run_native(root: Path, command: list[str], *, name: str):
    """Run one command to prepare a Lean inspector."""
    return workspace.run_native(_hooks, root, command, name=name,
                      error=f"Lean {name} inspector preparation failed: ")


def _toolchain_identity(root: Path, *, name: str, lake_args=()) -> dict:
    """Read the toolchain identity for this project."""
    return workspace.toolchain_identity(_run_native, root, name=name, lake_args=lake_args)


def _checked_options(values):
    """Check the Lake options after the source file is available."""
    from .optimize_workspace import checked_lake_args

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
        "optimize", _run_native, _toolchain_identity, root, source,
        name=name, link_args=link_args, timings=timings,
        lake_args=lake_args, check_options=_checked_options,
    )


def checked_lake_args(values=()) -> list[str]:
    """Accept only explicit package options with different keys."""
    result = list(values)
    if any(not isinstance(value, str) or not re.fullmatch(r"-K[A-Za-z_][A-Za-z0-9_.-]*=[^\x00\r\n]*", value)
           for value in result):
        raise ValueError("Optimize Lake arguments must be explicit -Kkey=value options")
    keys = [value.partition("=")[0] for value in result]
    if len(set(keys)) != len(keys):
        raise ValueError("Optimize Lake configuration options must have unique keys")
    return result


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
    lake_args = checked_lake_args(lake_args)
    executable = executable if executable is not None else _executable(root, lake_args=lake_args)
    return workspace.discover(_run, root, files, executable, lake_args=lake_args, report_reader=_report)
