"""Manage Git worktrees for agents. Check proposed commits before you merge them into the main
branch.
"""

import logging
import os
import uuid
import json
import re
import subprocess
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path

import fcntl

from . import artifacts, candidate_review, lake
from .core import contract, integration, trial, validation


def _safe(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)


def agent_branch(name: str) -> str:
    return f"worktree/{_safe(name)}"


def agent_worktree(project_path: Path, name: str) -> Path:
    return Path(project_path) / ".worktrees" / _safe(name)


def ensure_git_excludes(repo_path: Path, patterns: tuple[str, ...]) -> None:
    """Add local-only ignore patterns without modifying the project's .gitignore."""
    result = subprocess.run(
        ["git", "rev-parse", "--git-path", "info/exclude"],
        cwd=repo_path, capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        return
    exclude = Path(result.stdout.strip())
    if not exclude.is_absolute():
        exclude = Path(repo_path) / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(errors="replace") if exclude.exists() else ""
    present = set(existing.splitlines())
    missing = [pattern for pattern in patterns if pattern not in present]
    if not missing:
        return
    with exclude.open("a") as handle:
        if existing and not existing.endswith("\n"):
            handle.write("\n")
        handle.write("".join(pattern + "\n" for pattern in missing))


def _request_path(root, name):
    """Keep the request outside the checkout that Git will create."""
    return Path(root).resolve() / ".unity" / "worktree-requests" / (_safe(name) + ".json")


def _request(path):
    """Read a complete request from its original location."""
    data = validation._record(path)
    if (data.pop("sha256", None) != integration.digest(data)
            or not isinstance(data.get("name"), str)
            or path != _request_path(data["root"], data["name"])):
        raise ValueError("Inspect the interrupted worker request.")
    return data


def _save_request(path, data):
    """Publish the worktree identity before the next Git operation."""
    artifacts._atomic_write(path, validation._encode(dict(data, sha256=integration.digest(data))))


def recover_worktrees(root, command):
    """Complete only requests for this command. Keep disputed work in place."""
    directory = _request_path(root, "").parent
    if not directory.exists():
        return
    if directory.resolve() != directory:
        raise ValueError("Inspect the redirected worker requests.")
    for path in sorted(directory.glob("*.json")):
        request = _request(path)
        if request["command"] != command:
            continue
        linker = None
        if request["runtime"] == "private" and command == "optimize":
            from .optimize import optimize_worktree
            linker = optimize_worktree.link_runtime_state
        create_worktree(request["name"], root, preserve_existing=True, runtime_linker=linker,
                        base=request["base"], prove=request["prove"])


def _start_worker(project_path, name, *, linker, base, prove, command):
    """Finish an identified Git operation. Never reset an existing worker."""
    from . import worktree
    from .core.runtime import _tracked_tree_matches

    root = Path(project_path).resolve()
    tree = agent_worktree(root, name)
    path = _request_path(root, name)
    branch = agent_branch(name)
    ref = "refs/heads/" + branch
    if path.parent.resolve() != path.parent or tree.parent.resolve() != tree.parent or tree.is_symlink():
        raise ValueError("Inspect the redirected worker directory.")
    path.parent.mkdir(exist_ok=True)
    start = integration._git(root, "rev-parse", "--verify", (base or "HEAD") + "^{commit}")
    info = dict(name=name, root=str(root), path=str(tree), branch=branch)
    private = linker is not None and linker is not link_runtime_state
    expected = dict(**info, start=start, base=base, command=command, prove=prove,
                    runtime="private" if private else "shared", parent=integration._branch(root))
    pending = os.path.lexists(path)
    if pending:
        record = _request(path)
        if any(record.get(k) != v for k, v in expected.items()):
            raise ValueError("The pending worker request does not match this checkout.")
    else:
        if os.path.lexists(tree) or not _git(root, "show-ref", "--quiet", "--verify", ref).returncode:
            raise ValueError("Existing work must be recovered, not overwritten.")
        record = dict(expected, token="Unity-" + uuid.uuid4().hex)
        _save_request(path, record)
    # Keep proof of ownership if Git creates the branch but no checkout.
    token = record["token"]
    if _git(root, "show-ref", "--quiet", "--verify", ref).returncode:
        if tree.exists() or "binding" in record:
            raise ValueError("The worker branch disappeared during setup.")
        _git(root, "update-ref", "--create-reflog", "-m", token, ref, start, "0" * len(start), check=True)
    if pending and (integration._git(root, "rev-parse", ref) != start
                    or integration._git(root, "reflog", "show", "--format=%gs", ref) != token):
        raise ValueError("The worker branch changed during setup.")
    if not tree.exists():
        if "binding" in record or integration._git(root, "for-each-ref", "--format=%(worktreepath)", ref):
            raise ValueError("Inspect the previous worktree registration.")
        lake.run(["git", "worktree", "add", "--lock", "--reason", token, str(tree), branch], cwd=root)
    _owned_tree(name, tree, root)
    admin = Path(integration._git(tree, "rev-parse", "--absolute-git-dir"))
    lock = admin / "locked"
    marker = admin / "unity-worktree.json"
    if os.path.lexists(lock):
        if validation._read(lock).decode().rstrip("\n") != token:
            raise ValueError("The worktree lock belongs to another operation.")
    elif "binding" not in record or validation._record(marker) != record["binding"]:
        raise ValueError("Cannot confirm ownership of the interrupted checkout.")
    if pending and (main_commit(tree) != start
                    or integration._git(tree, "write-tree") != integration._git(root, "rev-parse", start + "^{tree}")
                    or not _tracked_tree_matches(worktree, tree, start)
                    or integration._git(tree, "ls-files", "--others", "-z", "--", ".", ":!.unity")):
        raise ValueError("The worker files changed during setup. Inspect the checkout.")
    if pending and private and os.path.lexists(tree / ".unity") and "binding" not in record:
        raise ValueError("Inspect the incomplete private runtime.")
    (linker or link_runtime_state)(agent_worktree(project_path, name), project_path)
    if (tree / ".unity").exists():
        target, binding = _binding(root, tree)
        if target != marker or record.get("binding", binding) != binding:
            raise ValueError("The worker runtime changed during setup.")
        if "binding" not in record:
            record["binding"] = binding
            _save_request(path, record)
        if not os.path.lexists(marker):
            record_worktree(root, tree)
        if validation._record(marker) != binding:
            raise ValueError("The worktree ownership record changed.")
    if prove:
        proof = root / ".unity" / "prove-workspaces" / (tree.name + ".json")
        if proof.parent.resolve() != proof.parent:
            raise ValueError("Inspect the redirected Prove record.")
        proof.parent.mkdir(exist_ok=True)
        if os.path.lexists(proof):
            if validation._record(proof) != info:
                raise ValueError("The Prove workspace record changed.")
        else:
            artifacts._atomic_write(proof, (json.dumps(info, indent=2) + "\n").encode())
    if os.path.lexists(lock):
        _git(root, "worktree", "unlock", str(tree), check=True)
    path.unlink()


def create_worktree(name: str, project_path: Path, *, preserve_existing: bool = False,
                    runtime_linker=None, base=None, prove=False) -> Path:
    """Create a git worktree for `name` under <project>/.worktrees/; return its path.
    By default stale worktrees/branches are pruned first. ``preserve_existing``
    rejects collisions without cleanup. ``runtime_linker`` opts into a caller's
    runtime layout; the default shares normal runtime state.
    """
    safe = _safe(name)
    worktree_path = agent_worktree(project_path, name)
    branch = agent_branch(name)
    pending = os.path.lexists(_request_path(project_path, name))
    if not pending and preserve_existing and (worktree_path.exists() or worktree_path.is_symlink() or
            _git(project_path, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0):
        raise ValueError("existing work must be recovered, not overwritten")
    ensure_git_excludes(project_path, (".worktrees", ".unity/"))
    worktree_path.parent.mkdir(parents=True, exist_ok=True)

    # Apply the same recovery checks after a crash as during normal cleanup.
    if not pending and not preserve_existing:
        _remove_worktree(name, worktree_path, project_path)

    if pending or (Path(project_path) / ".unity").is_dir():
        run = trial._current()
        _start_worker(project_path, name, linker=runtime_linker, base=base, prove=prove,
                      command=run.command if run else None)
        return worktree_path

    lake.run(["git", "worktree", "add", "-b", f"worktree/{safe}", str(worktree_path)], cwd=project_path)
    (runtime_linker or link_runtime_state)(worktree_path, project_path)
    record_worktree(project_path, worktree_path)
    return worktree_path


def link_runtime_state(worktree_path: Path, project_path: Path) -> None:
    """Expose the main checkout's run state inside an isolated source worktree."""
    source = Path(project_path) / ".unity"
    target = Path(worktree_path) / ".unity"
    if not source.is_dir():
        return
    # No trailing slash: .unity is a symlink in agent worktrees, not a directory.
    ensure_git_excludes(worktree_path, (".unity",))
    if target.is_symlink() and target.resolve() == source.resolve():
        return
    if target.exists() or target.is_symlink():
        raise RuntimeError(f"cannot link shared runtime state over existing {target}")
    target.symlink_to(source.resolve(), target_is_directory=True)


def symlink_lake_cache(worktree_path: Path, project_path: Path) -> None:
    """Symlink .lake/packages/ from the main project into the worktree to share the cache."""
    packages_src = project_path / ".lake" / "packages"
    if not packages_src.exists():
        return
    lake_dir = worktree_path / ".lake"
    lake_dir.mkdir(exist_ok=True)
    packages_link = lake_dir / "packages"
    if not packages_link.exists():
        packages_link.symlink_to(packages_src.resolve())


def detect_main_branch(project_path: Path) -> str:
    res = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=project_path, capture_output=True, text=True,
    )
    return res.stdout.strip() or "main"


def _git(project: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", *args], cwd=project, capture_output=True, text=True, check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip()
                           or f"git {' '.join(args)} failed with exit code {result.returncode}")
    return result


def main_commit(project_path: Path) -> str:
    return _git(Path(project_path), "rev-parse", "HEAD", check=True).stdout.strip()


def worktree_matches_main(project_path: Path, name: str) -> bool:
    worktree_path = agent_worktree(project_path, name)
    if not worktree_path.is_dir():
        return False
    if main_commit(project_path) != _git(
        worktree_path, "rev-parse", "HEAD", check=True
    ).stdout.strip():
        return False
    return not _git(worktree_path, "status", "--porcelain", check=True).stdout.strip()


def verify_candidate_commit(
    project_path: Path, name: str, commit_sha: str, *, allow_unchanged: bool = False,
) -> str:
    """Resolve a candidate SHA and require it to belong to the caller's worktree branch."""
    project_path = Path(project_path)
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit_sha.strip()):
        raise ValueError("commit_sha must be a Git commit SHA")
    resolved = _git(project_path, "rev-parse", f"{commit_sha}^{{commit}}", check=True).stdout.strip()
    branch = agent_branch(name)
    if _git(project_path, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        raise ValueError(f"no active worktree branch for agent '{name}'")
    if _git(project_path, "merge-base", "--is-ancestor", resolved, branch).returncode != 0:
        raise ValueError(f"commit {resolved} does not belong to agent '{name}'")
    if not allow_unchanged and _git(
        project_path, "diff", "--quiet", main_commit(project_path), resolved,
    ).returncode == 0:
        raise ValueError("candidate commit contains no changes relative to main")
    return resolved


def _merge_lock(project_path: Path):
    """Acquire the project merge lock."""
    return _candidate_lock(project_path)


@contextmanager
def _candidate_lock(project_path, on_contention=None):
    """Report an active reservation to a duplicate caller. Serialize other merges."""
    lock_path = Path(project_path) / ".unity" / "forum" / "merge.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if on_contention and (conflict := on_contention()):
                yield conflict
                return
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def sync_candidate_to_main(project_path: Path, candidate: dict, declaration: dict) -> dict:
    """Apply, build, mechanically review, and commit one exact candidate atomically."""
    return _sync_candidate(project_path, candidate, declaration)


def _cherry_pick_tree(root, before, candidate):
    """Find the exact tree before Git changes any files in the main checkout."""
    *parents, tree = _git(root, "show", "--no-patch", "--format=%P %T", candidate, check=True).stdout.split()
    if parents == [before]:
        return tree
    if len(parents) > 1:
        raise ValueError("Cannot cherry-pick a merge commit without a mainline")
    # A cherry-pick uses the candidate's parent, even when other work has reached main.
    base = f"--merge-base={parents[0]}" if parents else "--allow-unrelated-histories"
    result = _git(root, "merge-tree", "--write-tree", base, before, candidate)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "candidate conflicts with main")
    return result.stdout.splitlines()[0]


def _sync_candidate(project_path, candidate, declaration, journal=None):
    """Keep the Forum merge lock until the controller records the result."""
    project_path = Path(project_path)
    candidate_sha = candidate["commit_sha"]
    decl = candidate["decl"]
    with _merge_lock(project_path) if journal is None else nullcontext():
        dirty = _git(project_path, "status", "--porcelain", "--untracked-files=no", check=True)
        if dirty.stdout.strip():
            return {
                "ok": False,
                "blocked": True,
                "blocker_kind": "dirty_main",
                "error": "main has tracked changes; refusing candidate merge",
                "main_sha": main_commit(project_path),
                "git_status": dirty.stdout.splitlines()[:100],
            }
        before = main_commit(project_path)

        def rollback():
            """Keep any edit or commit that the controller cannot identify."""
            if not journal:
                _git(project_path, "reset", "--hard", before)
                return
            path, op = journal
            if integration.load(path) != op:
                raise ValueError("Prove integration record changed during verification")
            position = integration.position(project_path, op)
            if position == "applied":
                integration.restore(project_path, op)
            elif position != "before":
                raise ValueError("A commit exists for the interrupted Prove merge")

        if journal:
            if integration.position(project_path, journal[1]) != "before":
                raise ValueError("Prove main changed before the candidate was applied")
            tree = _cherry_pick_tree(project_path, before, candidate_sha)
            integration.check_new_paths(project_path, before, tree)
            integration.advance(*journal, "prepared", tree=tree)
        applied = _git(project_path, "cherry-pick", "--no-commit", candidate_sha)
        if applied.returncode != 0:
            rollback()
            return {"ok": False, "error": applied.stderr.strip() or "candidate conflicts with main"}
        if journal:
            if integration.position(project_path, journal[1]) != "applied":
                raise ValueError("Prove did not apply the expected change")
            integration.advance(*journal, "applied")
        try:
            with trial.observe("build"):
                build = subprocess.run(
                    ["lake", "build"], cwd=project_path, capture_output=True, text=True, check=False,
                )
        except OSError as exc:
            rollback()
            return {"ok": False, "error": f"could not run lake build: {exc}"}
        build_output = "\n".join(
            part.rstrip("\n") for part in (build.stdout, build.stderr) if part
        )
        build_record = None
        if build_output:
            stored = artifacts.store_text(
                project_path / ".unity" / "artifacts",
                build_output,
                kind="candidate_merge_build",
                source="lake build",
                metadata={
                    "candidate_id": candidate.get("candidate_id", ""),
                    "decl": decl,
                    "commit_sha": candidate_sha,
                    "returncode": build.returncode,
                },
            )
            build_record = {
                "returncode": build.returncode,
                "artifact_id": stored["artifact_id"],
                "sha256": stored["sha256"],
                "bytes": stored["bytes"],
                "lines": stored["lines"],
            }
        else:
            build_record = {"returncode": build.returncode}
        if build.returncode != 0:
            rollback()
            summary = artifacts.preview_text(build_output, 4000)
            return {
                "ok": False,
                "error": f"lake build failed: {summary}",
                "build": build_record,
                "verification": {
                    "status": "failed",
                    "stage": "build",
                    "candidate_id": candidate.get("candidate_id", ""),
                    "candidate_commit": candidate_sha,
                    "base_main_commit": before,
                    "decl": decl,
                    "issues": ["lake build failed in the main checkout"],
                },
            }
        if _git(project_path, "diff", "--quiet").returncode != 0:
            rollback()
            return {
                "ok": False,
                "error": "lake build changed tracked files outside the candidate index",
                "build": build_record,
            }
        try:
            review_index_tree = _git(project_path, "write-tree", check=True).stdout.strip()
            candidate_diff = _git(
                project_path, "diff", "--cached", "--no-ext-diff", before, check=True
            ).stdout
            with contract.study_revision(before, review_index_tree):
                verification = candidate_review.review_candidate(
                    project_path,
                    candidate,
                    declaration,
                    base_main_sha=before,
                    candidate_diff=candidate_diff,
                )
            scopes = verification.pop("_dependency_files", None)
            # Prove inspection builds the complete project module inventory.
            # Its checked sources and staged merge must remain the same candidate.
            if (_git(project_path, "diff", "--quiet").returncode != 0
                    or _git(project_path, "write-tree", check=True).stdout.strip() != review_index_tree):
                verification["status"] = "failed"
                verification["issues"].append(
                    "Prove contract inspection changed tracked files or the candidate index"
                )
            verification["build_returncode"] = build.returncode
            verification["build_artifact_id"] = build_record.get("artifact_id")
            stored_review = artifacts.store_text(
                project_path / ".unity" / "artifacts",
                json.dumps(verification, indent=2, sort_keys=True) + "\n",
                kind="candidate_verification",
                source="Unity mechanical declaration reviewer",
                metadata={
                    "candidate_id": candidate.get("candidate_id", ""),
                    "decl": decl,
                    "commit_sha": candidate_sha,
                    "status": verification["status"],
                },
            )
            verification["artifact_id"] = stored_review["artifact_id"]
        except Exception as exc:
            rollback()
            return {
                "ok": False,
                "error": f"mechanical declaration reviewer failed: {exc}",
                "build": build_record,
                "verification": {
                    "status": "failed",
                    "stage": "reviewer_error",
                    "candidate_id": candidate.get("candidate_id", ""),
                    "candidate_commit": candidate_sha,
                    "base_main_commit": before,
                    "decl": decl,
                    "issues": [f"mechanical declaration reviewer failed: {exc}"],
                },
            }
        if verification["status"] != "passed":
            rollback()
            return {
                "ok": False,
                "error": "candidate declaration review failed: "
                + "; ".join(verification["issues"]),
                "build": build_record,
                "verification": verification,
            }
        message = f"UNITY: merge chunk {decl}"
        if journal:
            if integration.position(project_path, journal[1]) != "applied":
                raise ValueError("Prove main changed during candidate verification")
            integration.advance(*journal, "verified", tree=review_index_tree, build=build_record,
                                verification=verification, message=message, dependency_files=scopes)
        commit = _git(project_path, "commit", "-m", message)
        if commit.returncode != 0:
            rollback()
            return {"ok": False, "error": commit.stderr.strip() or "could not commit candidate"}
        merged_sha = main_commit(project_path)
        return {
            "ok": True,
            "main_sha": merged_sha,
            "previous_main_sha": before,
            "build": build_record,
            "verification": verification,
        }


def force_sync_from_main(project_path: Path, name: str) -> dict:
    """Discard an agent worktree's tracked and untracked attempt work in favor of main."""
    project_path = Path(project_path)
    worktree_path = agent_worktree(project_path, name)
    if not worktree_path.is_dir():
        raise ValueError(f"no active worktree for agent '{name}'")
    target = main_commit(project_path)
    _git(worktree_path, "reset", "--hard", target, check=True)
    _git(worktree_path, "clean", "-fdx", "-e", ".unity", "-e", ".lake", check=True)
    link_runtime_state(worktree_path, project_path)
    symlink_lake_cache(worktree_path, project_path)
    return {"ok": True, "main_sha": target, "worktree": str(worktree_path)}


def _owned_tree(name: str, tree: Path, root: Path) -> str:
    """Check the worktree location, active branch and repository before a change."""
    branch = agent_branch(name)
    if tree != agent_worktree(root, name) or tree.is_symlink() or tree.parent.is_symlink():
        raise RuntimeError(f"unexpected worktree path: {tree}")
    ref = f"refs/heads/{branch}"
    if tree.exists():
        if (Path(_git(tree, "rev-parse", "--show-toplevel", check=True).stdout.strip()).resolve() != tree.resolve()
                or _git(tree, "symbolic-ref", "HEAD", check=True).stdout.strip() != ref
                or _git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir", check=True).stdout
                != _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", check=True).stdout):
            raise RuntimeError(f"unexpected worktree or branch at {tree}")
    return ref


def _entries(directory):
    """Read all entries. Stop on an error and do not follow directory links."""
    for path in directory.iterdir():
        yield path
        if not path.is_symlink() and path.is_dir():
            yield from _entries(path)


def _binding(root, tree):
    """Bind the runtime files to one Git registration. Do not follow private links."""
    admin = Path(_git(tree, "rev-parse", "--absolute-git-dir", check=True).stdout.strip())
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", check=True).stdout.strip())
    if (admin.parent != common / "worktrees" or admin.resolve() != admin
            or (tree / ".git").is_symlink()
            or validation._read(admin / "gitdir").decode().rstrip("\n") != str(tree / ".git")):
        raise ValueError("Check the Git worktree registration")
    runtime = tree / ".unity"
    if runtime.is_symlink() and runtime.resolve() == root / ".unity":
        identity = str(runtime.readlink())
    elif validation._record(runtime / "optimize-worktree.json") == {
            "schema": "optimize-worktree-v1", "project_root": str(root)}:
        # Keep changes to private Optimize copies, even if Git ignores them.
        identity = integration.digest({
            str(p.relative_to(runtime)): ["link", str(p.readlink())] if p.is_symlink()
            else validation._digest(validation._read(p)) if not p.is_dir() else None
            for p in _entries(runtime)
        })
    else:
        raise ValueError("Check the private runtime")
    return admin / "unity-worktree.json", dict(root=str(root), path=str(tree), branch=agent_branch(tree.name),
                                                runtime=identity)


def record_worktree(root: Path, tree: Path) -> None:
    """Record a new workspace only once. Keep an unmarked workspace during completion."""
    if not (tree / ".unity").exists():
        return
    try:
        marker, record = _binding(root.resolve(), tree.resolve())
        if not os.path.lexists(marker):
            artifacts._atomic_write(marker, json.dumps(record).encode())
    except (OSError, RuntimeError, ValueError) as exc:
        logging.warning("Cannot record the worktree at %s. Keep it for inspection. %s", tree, exc)


def _clean_worker(root, tree, registration):
    """Check ownership and all versions of the files before Git removes the worktree."""
    from . import worktree
    from .core.runtime import _tracked_tree_matches

    ref = _owned_tree(tree.name, tree, root)
    head = main_commit(tree)
    if registration != [f"worktree {tree}", f"HEAD {head}", f"branch {ref}"]:
        return False
    marker, expected = _binding(root, tree)
    if (validation._record(marker) != expected
            or _git(root, "merge-base", "--is-ancestor", head, "HEAD").returncode
            or _git(tree, "status", "--porcelain", "--untracked-files=no", check=True).stdout
            or not _tracked_tree_matches(worktree, tree, head)):
        return False
    others = _git(tree, "ls-files", "--others", "-z", "--", ".", ":!.unity", check=True).stdout
    packages = tree / ".lake/packages"
    return not others or (others == ".lake/packages\0" and packages.is_symlink()
                          and packages.resolve() == root / ".lake/packages")


def complete_worktrees(root: Path) -> list[Path]:
    """Remove only clean Unity worktrees. Return each location that needs inspection."""
    unity, workers = root / ".unity", root / ".worktrees"
    if (unity.is_symlink() or workers.is_symlink() or (root / ".git").is_symlink()
            or root.parent.name == ".worktrees"):
        return [root]
    # A Bump target can exist before the active pointer. A Prove checkpoint
    # can hold the only copy of an ignored file.
    for name in ("bump", "bump-origin.json", "optimize-worktree.json"):
        item = unity / name
        if item.exists() or item.is_symlink():
            return [item]
    saved = unity / "prove-workspaces"
    if saved.is_symlink():
        return [saved]
    if saved.exists():
        for path in saved.iterdir():
            if path.suffix != ".json" or not path.is_file() or path.is_symlink():
                return [path]
            record = validation._record(path)
            name = record.get("name")
            if (not isinstance(name, str) or path.stem != _safe(name)
                    or record != dict(name=name, root=str(root), path=str(agent_worktree(root, name)),
                                      branch=agent_branch(name))):
                return [path]
    if any(path.name == ".git" for path in _entries(unity)):
        return [unity]
    if not (root / ".git").exists():
        return [workers] if workers.exists() and any(workers.iterdir()) else []
    if _git(root, "ls-files", "-z", "--", ".unity", ".worktrees", check=True).stdout:
        return [root]
    records = _git(root, "worktree", "list", "--porcelain", "-z", check=True).stdout.split("\0\0")
    registered = {Path(row.partition("\0")[0].removeprefix("worktree ")): row.split("\0")
                  for row in records if row}
    if any(path.is_relative_to(unity) or (path.is_relative_to(workers) and path.parent != workers)
           for path in registered):
        return [root]
    kept = []
    for tree, record in registered.items():
        if tree.parent != workers:
            continue
        try:
            if tree.is_dir() and _clean_worker(root, tree, record):
                _git(root, "worktree", "remove", str(tree), check=True)
                continue
        except (OSError, RuntimeError, ValueError):
            pass
        kept.append(tree)
    if workers.exists():
        kept.extend(p for p in workers.iterdir() if p not in kept)
        if not kept and any(tree.parent == workers for tree in registered):
            workers.rmdir()
    return kept


def _untracked_inputs(root: Path) -> bool:
    """Detect local Lean inputs outside the Git comparison, including ignored files."""
    names = integration._git(root, "ls-files", "--others", "-z", "--", ".", ":!.unity", ":!.lake", ":!.worktrees")
    return any(name.endswith(".lean") or name in {"lakefile.toml", "lean-toolchain", "lake-manifest.json"}
               for name in names.split("\0"))


def sync_prove_worker(root: Path, name: str) -> dict:
    """Save a stopped worker's private versions before automatic synchronization."""
    from . import worktree
    from .core.runtime import _tracked_tree_matches

    root = Path(root).resolve()
    tree = agent_worktree(root, name)
    branch = _owned_tree(name, tree, root)
    if not tree.is_dir() or integration._branch(tree) != branch:
        raise ValueError("Inspect the Prove workspace before synchronization")
    head = main_commit(tree)
    index = integration._git(tree, "write-tree")
    # The stash commit contains the working files. Its parents retain HEAD and the index.
    saved = integration._git(tree, "-c", "user.name=Unity", "-c", "user.email=unity@localhost",
                             "stash", "create", "Unity Prove checkpoint")
    tip = saved or head
    result = {}
    if saved or _git(root, "merge-base", "--is-ancestor", head, "HEAD").returncode:
        recovery = f"refs/unity/recovery/{_safe(name)}/{tip}"
        _git(root, "update-ref", "--no-deref", recovery, tip, check=True)
        if integration._git(root, "rev-parse", "--verify", recovery) != tip:
            raise ValueError("Cannot verify the Prove recovery reference")
        result["recovery_ref"] = recovery
    if (integration._git(tree, "rev-parse", (saved + "^2" if saved else head) + "^{tree}") != index
            or not _tracked_tree_matches(worktree, tree, tip)):
        raise ValueError("The Prove checkpoint differs from the worker files. Inspect the workspace.")
    # Keep ignored files outside Git. Never add private credentials to a commit.
    names = integration._git(tree, "ls-files", "--others", "-z", "--", ".", ":!.unity", ":!.lake")
    if names:
        directory = root / ".unity/prove-workspaces"
        directory.mkdir(exist_ok=True)
        if directory.resolve() != root.resolve() / ".unity/prove-workspaces":
            raise ValueError("Redirected Prove recovery directory")
        archive = Path(tempfile.mkdtemp(prefix=_safe(name) + "-", dir=directory))
        for path in names.rstrip("\0").split("\0"):
            target = archive / path
            source = tree / path
            if (source.parent.resolve() != source.parent or target.parent.resolve() != target.parent
                    or target.exists() or target.is_symlink()):
                raise ValueError("The Prove recovery path changed. Inspect the workspace.")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
        result["recovery_files"] = str(archive.relative_to(root / ".unity"))
    if (main_commit(tree) != head or integration._branch(tree) != branch
            or integration._git(tree, "write-tree") != index or not _tracked_tree_matches(worktree, tree, tip)):
        raise ValueError("The Prove workspace changed during synchronization. Inspect it before continuing.")
    target = main_commit(root)
    integration.check_new_paths(tree, tip, target)
    _git(tree, "reset", "--hard", target, check=True)
    link_runtime_state(tree, root)
    symlink_lake_cache(tree, root)
    return dict(result, main_sha=target)


def _remove_worktree(name: str, tree: Path, root: Path) -> None:
    """Keep the branch and the files if any Git operation fails."""
    branch = agent_branch(name)
    ref = _owned_tree(name, tree, root)
    if tree.exists():
        if _git(tree, "status", "--porcelain", check=True).stdout.strip():
            staged = _git(tree, "diff", "--cached", "--name-only", "--no-renames", "-z", check=True).stdout
            if staged:
                edits = _git(tree, "diff", "--name-only", "--no-renames", "-z", check=True).stdout
                extra = _git(tree, "ls-files", "--others", "--exclude-standard", "-z", check=True).stdout
                if set(staged.split("\0")).intersection((edits + extra).split("\0")) - {""}:
                    raise RuntimeError("separate staged and unstaged versions require recovery")
            _git(tree, "add", "-A", check=True)
            _git(tree, "commit", "-m", f"EMERGENCY: auto-commit dirty worktree for {name}", check=True)
    # A crash can occur after the commit or after removal. Check the branch on each retry.
    tip = _git(root, "show-ref", "--verify", "--hash", ref).stdout.strip()
    if tree.exists() and not tip:
        raise RuntimeError(f"missing worktree branch: {branch}")
    if tip and _git(root, "merge-base", "--is-ancestor", tip, "HEAD").returncode:
        recovery = f"refs/unity/recovery/{_safe(name)}/{tip}"
        _git(root, "update-ref", "--no-deref", recovery, tip, check=True)
        if _git(root, "rev-parse", "--verify", recovery, check=True).stdout.strip() != tip:
            raise RuntimeError(f"cannot verify recovery reference: {recovery}")
        logging.warning("Saved the work for %s at %s", name, recovery)
    if tree.exists():
        # Git must also check for changes that arrived during cleanup.
        _git(root, "worktree", "remove", str(tree), check=True)
    _git(root, "worktree", "prune", check=True)
    if tip:
        if _git(root, "for-each-ref", "--format=%(worktreepath)", ref, check=True).stdout.strip():
            raise RuntimeError(f"branch is still in use: {branch}")
        _git(root, "update-ref", "-d", ref, tip, check=True)


def cleanup_worktree(name: str, worktree_path: Path, project_path: Path) -> None:
    """Keep the worktree on a recovery failure. Allow cleanup of the other agents."""
    try:
        _remove_worktree(name, worktree_path, project_path)
    except (OSError, RuntimeError) as error:
        logging.error("Worktree cleanup stopped for %s at %s: %s", name, worktree_path, error)
