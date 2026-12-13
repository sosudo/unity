"""Use a native Lake helper to read the workspace configuration for Bump."""

from __future__ import annotations

from pathlib import Path

from . import bump_jobs, bump_native
from .core import workspace
from .core.workspace import _checked_files, _report


def _run(root: Path, command: list[str]):
    """Run the workspace inspector."""
    return workspace.run(bump_jobs, root, command)


def _executable(root: Path, *, timings: dict | None = None, lake_args=()) -> Path:
    """Get the native inspector for the local Lean source file."""
    return bump_native.executable(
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
