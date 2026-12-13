"""Use a native Lake helper to read the workspace configuration for Optimize."""

from __future__ import annotations

import re
from pathlib import Path

from . import optimize_jobs, optimize_native
from .core import workspace
from .core.workspace import _checked_files, _report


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
    return workspace.run(optimize_jobs, root, command)


def _executable(root: Path, *, timings: dict | None = None, lake_args=()) -> Path:
    """Get the native inspector for the local Lean source file."""
    return optimize_native.executable(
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
