"""Cache executable inspection tools for Optimize by source and Lean toolchain. Run the tools again
for each inspection.
"""

from __future__ import annotations

from pathlib import Path

from . import optimize_jobs
from .core import native


def _run(root: Path, command: list[str], *, name: str):
    """Run one command to prepare a Lean inspector."""
    return native.run(optimize_jobs, root, command, name=name,
                      error=f"Lean {name} inspector preparation failed: ")


def _toolchain_identity(root: Path, *, name: str, lake_args=()) -> dict:
    """Read the toolchain identity for this project."""
    return native.toolchain_identity(_run, root, name=name, lake_args=lake_args)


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
    return native.executable(
        "optimize", _run, _toolchain_identity, root, source,
        name=name, link_args=link_args, timings=timings,
        lake_args=lake_args, check_options=_checked_options,
    )
