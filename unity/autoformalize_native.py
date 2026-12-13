"""Cache executable inspection tools for Autoformalize by source and Lean toolchain. Run the tools
again for each inspection.
"""

from __future__ import annotations

from pathlib import Path

from . import autoformalize_jobs
from .core import native


def _run(root: Path, command: list[str], *, name: str):
    """Run one command to prepare a Lean inspector."""
    return native.run(autoformalize_jobs, root, command, name=name,
                      error=f"Lean {name} inspector preparation failed: ")


def _toolchain_identity(root: Path, *, name: str) -> dict:
    """Read the toolchain identity for this project."""
    return native.toolchain_identity(_run, root, name=name)


def executable(
    root: Path,
    source: Path,
    *,
    name: str,
    link_args: tuple[str, ...] = (),
    timings: dict | None = None,
) -> Path:
    """Get the native inspector for this source and toolchain."""
    return native.executable(
        "autoformalize", _run, _toolchain_identity, root, source,
        name=name, link_args=link_args, timings=timings,
    )
