"""Use a native Lake helper to read the workspace configuration for Solve."""

from __future__ import annotations

from pathlib import Path

from . import solve_jobs, solve_native
from .core import workspace


def _run(root: Path, command: list[str]):
    """Run the workspace inspector."""
    return workspace.run(solve_jobs, root, command)


def _executable(root: Path, *, timings: dict | None = None) -> Path:
    """Get the native inspector for the local Lean source file."""
    return solve_native.executable(
        root, Path(__file__).with_suffix(".lean"), name="workspace",
        link_args=("-lLake",), timings=timings,
    )


def discover(root: Path, files: list[str], *, executable: Path | None = None) -> dict:
    """Use the Lake configuration to map Lean files to module names."""
    root = Path(root).resolve()
    executable = executable if executable is not None else _executable(root)
    return workspace.discover(_run, root, files, executable)
