"""Check the accepted solution and its source files before Solve starts formalization."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
import time
import uuid

from . import artifacts
from .core import input as _input_core

_hooks = sys.modules[__name__]


def solve_paths(paths):
    """Solving and formalizing share solve's existing Forum and source tree."""
    return paths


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
    """Digest only canonical accepted paper bytes, not changing agent drafts."""
    return hashlib.sha256((paths.unity / "source" / "PROOF.tex").read_bytes()).hexdigest()


def snapshot_sources(paths) -> dict:
    """Return exact accepted provenance; never bless supplied drafts as a paper."""
    from .solve_state import formal_source, load_state

    state = load_state(paths.forum)
    require_source_matches(paths, state)
    return formal_source(state)


def source_matches(paths, state: dict) -> bool:
    """Check accepted immutable artifact/components and canonical paper bytes."""
    from .solve_state import formal_source

    try:
        source = formal_source(state)
        if not source or source_digest(paths) != source["sha256"]:
            return False
        for item in source["source_refs"]:
            payload = artifacts.artifact_bytes(paths.artifacts, item["artifact_id"])
            if hashlib.sha256(payload).hexdigest() != item["sha256"]:
                return False
        return True
    except (KeyError, OSError, ValueError):
        return False


def require_source_matches(paths, state: dict) -> None:
    """Formalization requires the same problem and independently accepted paper."""
    try:
        problem = paths.unity_md.read_bytes()
    except OSError as exc:
        raise ValueError("solve requires the original UNITY.md problem") from exc
    if hashlib.sha256(problem).hexdigest() != state.get("problem_sha256"):
        raise ValueError("solve UNITY.md changed; start a fresh run without --continue")
    if not source_matches(paths, state):
        raise ValueError("solve formalization requires exact accepted PROOF.tex and artifacts; "
                         "restore the accepted paper or use propose_source_fix/reopen_solving")
