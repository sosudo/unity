"""Use a native Lake helper to read the workspace configuration for Formalize."""

from __future__ import annotations

from pathlib import Path

from . import formalize_jobs, formalize_native
from .core import workspace
from .core.workspace import _checked_files, _report


def _run(root: Path, command: list[str]):
    """Run the workspace inspector."""
    return workspace.run(formalize_jobs, root, command)


def _executable(root: Path, *, timings: dict | None = None) -> Path:
    """Get the native inspector for the local Lean source file."""
    return formalize_native.executable(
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
