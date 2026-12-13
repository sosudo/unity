"""Record the original Lean files, declaration inventory and migration request for Bump."""

from __future__ import annotations

import sys
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import time
import uuid

from . import artifacts
from .core import input as _input_core
from .core.input import (_digest, scope_bytes)

_hooks = sys.modules[__name__]


def bump_paths(paths):
    """Isolate bump coordination while preserving the source tree."""
    return replace(paths, forum=paths.unity / "forum" / "bump")


def store_bytes(
    artifacts_dir: Path,
    payload: bytes,
    *,
    kind: str,
    producer: str = "",
    source: str = "",
    metadata: dict | None = None,
) -> dict:
    """Store supplied binary bytes using the generic immutable artifact layout.

    This workflow owns binary ingestion; the shared text-artifact API is unchanged.
    """
    return _input_core.store_bytes(
        _hooks, artifacts_dir, payload, kind=kind, producer=producer, source=source, metadata=metadata,
    )


def _source_files(paths) -> list[Path]:
    root = paths.unity / "source"
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Bump requires the original source bundle written by migration preparation")
    files = []
    for path in sorted(root.rglob("*")):
        # Do not snapshot arbitrary external files through source symlinks.
        if path.is_symlink():
            raise ValueError(f"source symlinks are not supported: {path.relative_to(root)}")
        if path.is_file() and path.name != ".DS_Store":
            files.append(path)
    if not files or not any(path.stat().st_size for path in files):
        raise ValueError("Bump original source bundle is missing or empty")
    return files


def source_digest(paths) -> str:
    """Hash paths and exact bytes, detecting additions, removals and renames too."""
    return _digest({
        path.relative_to(paths.unity / "source").as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in _source_files(paths)
    })


def snapshot_sources(paths) -> dict:
    """Record a byte-preserving document bundle without changing the source tree."""
    return _input_core.snapshot_sources(_hooks, 'bump', paths)


def source_matches(paths, state: dict) -> bool:
    """Check the current input bytes against the source bound to this run."""
    try:
        return source_digest(paths) == (state.get("input_source") or {}).get("sha256")
    except (OSError, ValueError):
        return False


def require_source_matches(paths, state: dict) -> None:
    """Input edits need a fresh run, not more attempts at an obsolete source."""
    return _input_core.require_source_matches(_hooks, 'bump', paths, state)
