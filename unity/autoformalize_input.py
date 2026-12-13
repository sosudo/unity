"""Record the supplied documents and scope for Autoformalize. Check that the inputs stay the same
when a run continues.
"""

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
from .core.input import (_digest, _source_files)

_hooks = sys.modules[__name__]


def autoformalize_paths(paths):
    """Isolate autoformalize coordination while preserving the source tree."""
    return replace(paths, forum=paths.unity / "forum" / "autoformalize")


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


def source_digest(paths) -> str:
    """Hash paths and exact bytes, detecting additions, removals and renames too."""
    return _digest({
        path.relative_to(paths.unity / "source").as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in _source_files(paths)
    })


def snapshot_sources(paths) -> dict:
    """Record a byte-preserving document bundle without changing the source tree."""
    return _input_core.snapshot_sources(_hooks, 'autoformalize', paths)


def source_matches(paths, state: dict) -> bool:
    """Check the current input bytes against the source bound to this run."""
    try:
        return source_digest(paths) == (state.get("input_source") or {}).get("sha256")
    except (OSError, ValueError):
        return False


def require_source_matches(paths, state: dict) -> None:
    """Input edits need a fresh run, not more attempts at an obsolete source."""
    try:
        scope = paths.unity_md.read_bytes()
    except OSError as exc:
        raise ValueError("autoformalize requires the original UNITY.md scope") from exc
    if (not source_matches(paths, state)
            or hashlib.sha256(scope).hexdigest() != state.get("problem_sha256")):
        raise ValueError("autoformalize sources or UNITY.md changed; start a fresh run without --continue")
