"""Record a candidate integration under the controller's merge lock. Recover only an exact match."""

import json
import os
import re
import subprocess
from pathlib import Path
from uuid import uuid4

from ..artifacts import _atomic_write
from .validation import _digest, _encode, _object, _read, _record, _REVISION, implementation_sha256


_PHASES = {
    "prepared": {"applied", "verified", "rejected", "restored"},
    "applied": {"verified", "recorded", "rejected", "restored"},
    "verified": {"applied", "recorded", "rejected", "restored"},
    "recorded": {"complete"},
    "rejected": {"restored"},
    "complete": set(),
    "restored": set(),
}
# Status, observations and publication fields change during the state transaction.
_INPUTS = ("candidate_id", "commit_sha", "base_main_sha", "diff_sha256", "author", "task_id",
           "task_revision", "strategy_id", "decl", "files", "outputs", "config_revision",
           "source_id", "source_sha256", "stage", "selection", "assignment_id", "lease_id")


def digest(value):
    """Identify a JSON value without depending on field order."""
    return _digest(_encode(value))


def affected(dependencies: dict[str, set[str]], changed) -> set[str]:
    """Return the changed inputs and all direct and indirect consumers."""
    return downstream(consumers_of(dependencies), changed)


def consumers_of(dependencies):
    """Index the consumers once for all tasks in the same graph."""
    consumers = {}
    for target, inputs in dependencies.items():
        for item in inputs:
            consumers.setdefault(item, set()).add(target)
    return consumers


def downstream(consumers, changed):
    """Follow edges from changed inputs to their consumers."""
    result = set(changed)
    pending = list(result)
    while pending:
        for target in consumers.get(pending.pop(), ()):
            if target not in result:
                result.add(target)
                pending.append(target)
    return result


def _candidate(candidate):
    return digest({k: candidate[k] for k in _INPUTS if k in candidate})


def _git(root, *args):
    result = subprocess.run(["git", "--no-optional-locks", "--no-replace-objects", *args],
                            cwd=root, capture_output=True)
    if result.returncode:
        raise ValueError(f"Cannot verify Git state for integration ({args[0]})")
    return os.fsdecode(result.stdout).rstrip("\n")


def check_new_paths(root, old_tree, new_tree):
    """Stop if a new file could replace local work. Include ignored files and broken links."""
    root = Path(root)
    names = _git(root, "diff", "--no-renames", "--diff-filter=A", "--name-only", "-z", old_tree, new_tree, "--")
    for name in names.split("\0"):
        if not name:
            continue
        path = root / name
        if path.exists() or path.is_symlink() or any(
                p.is_symlink() or p.exists() and not p.is_dir()
                for p in path.parents if p != root and p.is_relative_to(root)):
            raise ValueError("Integration would replace local work. Inspect the checkout.")


def _branch(root):
    directory = Path(_git(root, "rev-parse", "--absolute-git-dir"))
    if any((directory / name).exists() for name in
           ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer")):
        raise ValueError("Another Git operation is in progress. Inspect the checkout.")
    return _git(root, "rev-parse", "--symbolic-full-name", "HEAD")


def _project(path):
    """Reject a journal redirected outside the local project."""
    path = Path(path).absolute()
    unity = next(p for p in path.parents if p.name == ".unity")
    root = unity.parent.resolve()
    local = root / path.relative_to(unity.parent)
    if local.resolve() != local:
        raise ValueError("Redirected integration journal")
    return root


def _check(op):
    if (op.get("phase") not in _PHASES or
            op.get("journal_sha256") != digest({k: v for k, v in op.items() if k != "journal_sha256"})):
        raise ValueError("Damaged integration journal. Preserve the checkout for inspection.")


def load(path):
    """Read one pending operation. Keep older fast-forward journals readable."""
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return None
    _project(path)
    op = _record(path.resolve())
    if not {"phase", "operation_id", "journal_sha256"}.intersection(op):
        if op.get("status") == "complete":
            return None
        if all(op.get(k) for k in ("candidate_id", "before", "after")):
            return op
        raise ValueError("Invalid integration journal")
    _check(op)
    return None if op["phase"] in {"complete", "restored"} else op


def _write(path, fields, writer):
    data = json.loads(_encode(fields), object_pairs_hook=_object)
    data["journal_sha256"] = digest(data)
    if writer:
        writer(path, data)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, _encode(data) + b"\n")
    return data


def prepare(root, path, command, before, candidate, *, binding=None, writer=None, **extra):
    """Save the original revision and immutable inputs before publication."""
    root, path = Path(root).resolve(), Path(path)
    if _project(path) != root or load(path) is not None:
        raise ValueError("Resolve the pending integration before starting another merge")
    if not _REVISION.fullmatch(before) or _git(root, "rev-parse", "HEAD") != before:
        raise ValueError("Project changed before integration")
    if extra.get("after"):
        if not _REVISION.fullmatch(extra["after"]):
            raise ValueError("Invalid integration commit")
        extra.setdefault("tree", _git(root, "rev-parse", extra["after"] + "^{tree}"))
    return _write(path, dict(extra, operation_id=uuid4().hex, command=command, phase="prepared",
                             implementation_sha256=implementation_sha256(),
                             root_sha256=digest(str(root)), branch=_branch(root), before=before,
                             candidate_id=candidate["candidate_id"], candidate_sha256=_candidate(candidate),
                             binding_sha256=digest(binding)), writer)


def require(op, command, candidate, binding=None):
    """Check that the saved operation still belongs to this candidate and task."""
    _check(op)
    if (op["command"] != command or op["implementation_sha256"] != implementation_sha256()
            or op["candidate_sha256"] != _candidate(candidate)
            or op["candidate_id"] != candidate.get("candidate_id") or op["binding_sha256"] != digest(binding)):
        raise ValueError("Candidate or integration inputs changed. No work was discarded.")


def artifact_identities(root, op):
    """Identify the exact artifact records and check the referenced bytes."""
    directory = Path(root).resolve() / ".unity/artifacts"
    identities = {}
    for field in ("verification", "build"):
        row = op.get(field)
        if not isinstance(row, dict) or not row.get("artifact_id"):
            continue
        name = row["artifact_id"]
        if not re.fullmatch("artifact-[0-9a-f]{12}", name):
            raise ValueError("Invalid artifact identifier")
        record = _record(directory / "records" / (name + ".json"))
        sha = record["sha256"]
        if (record["artifact_id"] != name or not re.fullmatch("[0-9a-f]{64}", sha)
                or row.get("sha256", sha) != sha or _digest(_read(directory / "blobs" / sha)) != sha):
            raise ValueError("Integration evidence changed")
        identities[field] = digest(record)
    return identities


def verify_artifacts(root, op):
    """Check the records and bytes of the original build and verification artifacts."""
    _check(op)
    if op.get("artifacts") != artifact_identities(root, op):
        raise ValueError("Integration evidence is missing or stale")


def advance(path, op, phase, *, writer=None, **extra):
    """Publish a transition atomically. Do not overwrite another operation."""
    path = Path(path)
    if load(path) != op or phase != op["phase"] and phase not in _PHASES[op["phase"]]:
        raise ValueError("Integration journal changed or transition is invalid")
    if phase == "recorded" and "artifacts" not in op:
        raise ValueError("Missing verification before publication")
    data = {**op, **extra, "phase": phase}
    del data["journal_sha256"]
    if phase == "verified":
        if "artifacts" in op:
            verify_artifacts(_project(path), op)
        data["artifacts"] = artifact_identities(_project(path), data)
    if phase == "complete":
        data["status"] = "complete"
    op.update(_write(path, data, writer))
    return op


def position(root, op):
    """Identify the exact original, staged or verified checkout. Refuse all other states."""
    from .. import worktree
    from .runtime import _tracked_tree_matches

    _check(op)
    root = Path(root).resolve()
    before, tree = op["before"], op.get("tree")
    if digest(str(root)) != op["root_sha256"] or _branch(root) != op["branch"]:
        raise ValueError("Project or branch changed during integration")
    head = _git(root, "rev-parse", "HEAD")
    index = _git(root, "write-tree")
    if not _tracked_tree_matches(worktree, root, index):
        raise ValueError("Tracked files changed during integration. No changes were discarded.")
    if head == before:
        if index == _git(root, "rev-parse", "HEAD^{tree}"):
            return "before"
        if index == tree:
            return "applied"
    elif (index == tree and "artifacts" in op and _git(root, "rev-parse", "HEAD^{tree}") == tree
          and _git(root, "show", "-s", "--format=%P", "HEAD") == before):
        if op.get("after"):
            if op["after"] == head:
                return "after"
        elif op.get("message") and _git(root, "show", "-s", "--format=%B", "HEAD") == op["message"]:
            return "after"
    raise ValueError("Git state differs from the saved integration. No changes were discarded.")


def restore(root, op):
    """Restore only the staged candidate. Keep the branch, other commits and untracked files."""
    if position(root, op) != "applied":
        raise ValueError("The checkout is not the staged candidate")
    check_new_paths(root, op["tree"], op["before"])
    _git(root, "read-tree", "-u", "-m", op["tree"], op["before"])
    if position(root, op) != "before":
        raise ValueError("Inspect the checkout before continuing")
