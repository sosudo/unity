"""Collect file hashes and save the reports for Bump and Optimize."""

import hashlib
import json
import os
from pathlib import Path

from .. import artifacts


def file_hashes(root, build_dir, *, git, relative, runtime_dirs) -> dict[str, str]:
    """Hash the project files that Git lists. For a symbolic link, hash the link text."""
    files = {}
    names = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", binary=True)
    for raw in names.split(b"\x00"):
        if not raw:
            continue
        rel = raw.decode()
        if any(part in runtime_dirs for part in Path(rel).parts) or rel.startswith(build_dir.rstrip("/") + "/"):
            continue
        path = relative(root, rel)
        if path.is_symlink():
            files[rel] = "symlink:" + hashlib.sha256(os.readlink(path).encode()).hexdigest()
        elif path.is_file():
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(sorted(files.items()))


def store_report(paths, report, pipeline: str) -> dict:
    """Save the project changes, the workflow changes, and the complete report."""
    root = Path(paths.project_root) if hasattr(paths, "project_root") else Path(paths)
    directory = Path(getattr(paths, "artifacts", getattr(paths, "artifacts_dir", root / ".unity" / "artifacts")))
    refs = {}
    for kind in ("project_changes", "workflow_changes"):
        refs[kind] = artifacts.store_text(directory, json.dumps(report[kind], indent=2, sort_keys=True) + "\n",
                                         kind=f"{pipeline}_" + kind, producer="Unity")
    refs["final_report"] = artifacts.store_text(directory, json.dumps(report, indent=2, sort_keys=True) + "\n",
                                               kind=f"{pipeline}_final_report", producer="Unity")
    return {"report": report, "artifacts": refs, "status": report["status"]}
