"""Store the input files and check their contents."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path


def store_bytes(
    hooks,
    artifacts_dir: Path,
    payload: bytes,
    *,
    kind: str,
    producer: str = "",
    source: str = "",
    metadata: dict | None = None,
) -> dict:
    """Save the supplied bytes as an immutable artifact. Return the artifact record."""
    if not isinstance(payload, bytes):
        raise TypeError("artifact payload must be bytes")
    kind = re.sub(r"\s+", "_", kind.strip().casefold())
    if not kind:
        raise ValueError("artifact kind must be non-empty")
    digest = hashlib.sha256(payload).hexdigest()
    artifact_id = "artifact-" + uuid.uuid4().hex[:12]
    record = {
        "artifact_id": artifact_id, "sha256": digest, "kind": kind,
        "producer": producer.strip(), "source": source.strip(),
        "bytes": len(payload), "lines": len(payload.decode("utf-8", errors="replace").splitlines()),
        "created_at": time.time(), "metadata": metadata or {},
    }
    encoded = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with hooks.artifacts._store_lock(artifacts_dir):
        blob = hooks.artifacts._blob_path(artifacts_dir, digest)
        if not blob.exists():
            hooks.artifacts._atomic_write(blob, payload)
        hooks.artifacts._atomic_write(hooks.artifacts._record_path(artifacts_dir, artifact_id), encoded)
    return record


def _source_files(paths) -> list[Path]:
    """List the input files in path order. Reject symbolic links and empty input."""
    root = paths.unity / "source"
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Add source documents first with `unity source add <file-or-folder>`")
    files = []
    for path in sorted(root.rglob("*")):
        # Do not snapshot arbitrary external files through source symlinks.
        if path.is_symlink():
            raise ValueError(f"source symlinks are not supported: {path.relative_to(root)}")
        if path.is_file() and path.name != ".DS_Store":
            files.append(path)
    if not files or not any(path.stat().st_size for path in files):
        raise ValueError("Add nonempty source documents with `unity source add <file-or-folder>`")
    return files


def _digest(files: dict[str, str]) -> str:
    """Return the SHA-256 hash of the file map in key order."""
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def snapshot_sources(hooks, pipeline, paths) -> dict:
    """Record a byte-preserving document bundle without changing the source tree."""
    refs = []
    files = {}
    for path in hooks._source_files(paths):
        relative = path.relative_to(paths.unity / "source").as_posix()
        record = hooks.store_bytes(
            paths.artifacts, path.read_bytes(), kind=f'{pipeline}_source',
            producer="Unity", source=f".unity/source/{relative}",
        )
        files[relative] = record["sha256"]
        refs.append({
            "ref_id": f"source:{relative}", "kind": "supplied_file",
            "path": f".unity/source/{relative}", "sha256": record["sha256"],
            "artifact_id": record["artifact_id"], "bytes": record["bytes"],
        })
    sha256 = _digest(files)
    if hooks.source_digest(paths) != sha256:
        raise ValueError("source documents changed while taking the input snapshot; retry")
    return {"kind": "supplied_sources", "candidate_id": f"source-{sha256}",
            "sha256": sha256, "source_refs": refs}


def scope_bytes(paths) -> bytes:
    """Read the instructions. Exclude the section with the exact heading `## State` outside a code
    block.
    """
    lines = paths.unity_md.read_bytes().splitlines(keepends=True)
    kept, in_state, fence = [], False, None
    for line in lines:
        text = line.decode("utf-8", errors="strict").rstrip("\r\n")
        match = re.match(r"^ {0,3}(`{3,}|~{3,})", text)
        if match:
            marker = match.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
        if fence is None and re.fullmatch(r"## State\s*", text):
            in_state = True
            continue
        if fence is None and re.match(r"^#{1,2} ", text):
            in_state = False
        if not in_state:
            kept.append(line)
    return b"".join(kept)


def require_source_matches(hooks, pipeline, paths, state: dict) -> None:
    """Input edits need a fresh run, not more attempts at an obsolete source."""
    try:
        scope = scope_bytes(paths)
    except OSError as exc:
        raise ValueError(f'{pipeline} requires the original UNITY.md scope') from exc
    if (not hooks.source_matches(paths, state)
            or hashlib.sha256(scope).hexdigest() != state.get("problem_sha256")):
        raise ValueError(f'{pipeline} sources or immutable UNITY.md scope changed; preserve this run and use a separate project copy for the new scope')
