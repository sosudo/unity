"""Prepare worktrees and set the worker access rules for Optimize."""

import json
import shutil
import uuid
from pathlib import Path

from . import worktree as _shared

main_commit = _shared.main_commit
symlink_lake_cache = _shared.symlink_lake_cache


def link_runtime_state(worktree_path: Path, project_path: Path) -> None:
    """Private service configuration with only exact shared runtime children.

    Copy configuration so worker-specific MCP settings cannot overwrite the
    source project's settings. Source files and candidate build artifacts stay
    private; forum/artifact/job records and stop requests remain run-wide.
    """
    project_path = Path(project_path).resolve()
    source = project_path / ".unity"
    target = Path(worktree_path) / ".unity"
    if not source.is_dir():
        raise ValueError("Optimize needs an initialized project")
    if target.is_symlink():
        raise ValueError("Optimize requires private worktree service configuration")
    _shared.ensure_git_excludes(worktree_path, (".unity",))
    marker = target / "optimize-worktree.json"
    binding = {"schema": "optimize-worktree-v1", "project_root": str(project_path)}
    if target.exists():
        if not marker.is_file() or json.loads(marker.read_text()) != binding:
            raise ValueError("existing Optimize runtime binding must be recovered, not overwritten")
        return
    target.mkdir()
    for name in ("forum", "artifacts", "logs", "jobs", "tmp"):
        shared = source / name
        shared.mkdir(parents=True, exist_ok=True)
        (target / name).symlink_to(shared.resolve(), target_is_directory=True)
    (target / "stop-requested").symlink_to(source / "stop-requested")
    for name in ("agents.yaml", "config.yaml", ".env", "UNITY.md"):
        entry = source / name
        if entry.is_file():
            shutil.copy2(entry, target / name)
    if (source / "metrics").is_dir():
        shutil.copytree(source / "metrics", target / "metrics")
    marker.write_text(json.dumps(binding, sort_keys=True) + "\n")


def _name(name: str) -> str:
    return "optimize-" + name


def agent_branch(name: str) -> str:
    return _shared.agent_branch(_name(name))


def agent_worktree(project_path: Path, name: str) -> Path:
    return _shared.agent_worktree(project_path, _name(name))


def create_worktree(name: str, project_path: Path) -> Path:
    return _shared.create_worktree(_name(name), project_path, preserve_existing=True,
                                  runtime_linker=link_runtime_state)


def verify_candidate_commit(project_path, name, commit_sha, *, allow_unchanged=False):
    return _shared.verify_candidate_commit(
        project_path, _name(name), commit_sha, allow_unchanged=allow_unchanged)


def force_sync_from_main(project_path, name):
    # The controller creates a fresh candidate view instead of resetting a
    # potentially valuable competing strategy. Never discard a prior attempt.
    raise ValueError("Optimize retains attempt worktrees; create a fresh view to sync")


def cleanup_worktree(name, worktree_path, project_path):
    """Keep completed/partial private work available for inspection and continuation."""
    if Path(worktree_path) != agent_worktree(project_path, name):
        raise ValueError("not an Optimize-owned worktree")


def role_view(project_path: Path, role: str) -> Path:
    """Give planning/review a fresh checkout, not write access to the user's source tree.

    The caller supplies trusted roles. Native backend restrictions and final
    context validation remain required; a worktree alone is not a security sandbox.
    """
    if role not in {"architect", "preparation", "exploration", "chunking", "optimizing", "critic", "retrospective"}:
        raise ValueError("unknown Optimize view role")
    tree = create_worktree("view-" + role + "-" + uuid.uuid4().hex[:12], project_path)
    if role != "architect":
        symlink_lake_cache(tree, project_path)
    return tree


def retrospective_library_root() -> Path:
    """Only the established Unity library, created by the controller, is writable."""
    from .library import library_dir
    path = library_dir().resolve(strict=True)
    if not path.is_dir():
        raise ValueError("Optimize retrospective library is not an existing directory")
    return path


def claude_worktree_options(cwd: Path, writable_roots: tuple[Path, ...], *, read_only=False,
                           retrospective=False) -> dict:
    """Return SDK options without changing user settings or launching a model."""
    from claude_agent_sdk import HookMatcher

    source_root = cwd.resolve()
    shared = tuple(dict.fromkeys(path.resolve() for path in writable_roots))
    if any(path != source_root and source_root.is_relative_to(path) for path in shared):
        raise ValueError("Claude worktree access cannot include an ancestor of its source tree")
    if read_only:
        # A read-only Claude turn starts outside source. Do not re-grant the
        # source (or real cache children) through the sandbox's writable binds.
        # Resolve first: shared runtime symlinks outside source keep their grants.
        shared = tuple(path for path in shared if not path.is_relative_to(source_root))
    library = retrospective_library_root() if retrospective else None
    if library is not None and library not in shared:
        raise ValueError("Optimize retrospective library was not granted by the controller")

    async def restrict_tool(data, tool_use_id, context):
        name = data.get("tool_name", "")
        arguments = data.get("tool_input") or {}
        reason = ""
        if name in {"Write", "Edit", "MultiEdit", "NotebookEdit"}:
            if read_only:
                return {"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "deny",
                    "permissionDecisionReason": "Final Optimize review is read-only; request a checked candidate repair.",
                }}
            value = arguments.get("notebook_path" if name == "NotebookEdit" else "file_path")
            try:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("missing file path")
                path = Path(value).expanduser()
                if not path.is_absolute():
                    path = Path(data.get("cwd") or source_root) / path
                resolved = path.resolve()
                if not resolved.is_relative_to(source_root) and not (
                        library is not None and resolved.is_relative_to(library)):
                    reason = f"Edit only your private worktree: {source_root}. Use Unity MCP for shared state."
            except (OSError, ValueError, RuntimeError):
                reason = "Cannot resolve this write safely; provide a path inside your private worktree."
        elif name == "Bash" and arguments.get("dangerouslyDisableSandbox"):
            reason = "Optimize shell commands must stay inside the native sandbox."
        elif name in {"ExitPlanMode", "EnterWorktree", "ExitWorktree"}:
            reason = "Unity manages permissions and worktrees; continue in your assigned worktree."
        else:
            return {}
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny" if reason else "allow",
            **({"permissionDecisionReason": reason} if reason else {}),
        }}

    return {
        "permission_mode": "dontAsk",
        "allowed_tools": [
            "Bash", "Read", "Glob", "Grep", "WebFetch", "WebSearch", "Agent", "Task", "TodoWrite",
            "mcp__unity-forum__*", "mcp__lean-lsp__*", "mcp__axle__*", "mcp__aristotle__*",
        ],
        # SDK 0.1.59 omits --setting-sources when setting_sources=[]. Pass the
        # empty CLI value explicitly so inherited settings cannot widen writes.
        "extra_args": {"setting-sources": ""},
        "settings": json.dumps({"sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "excludedCommands": [],
            "filesystem": {"allowWrite": [str(path) for path in shared],
                           **({"denyWrite": [str(source_root)]} if read_only else {})},
            # Claude 2.1.105 rejects '*'. Keep package downloads available;
            # other research URLs use WebFetch, and MCP networking is separate.
            "network": {"allowedDomains": [
                "github.com", "*.github.com", "*.githubusercontent.com",
                "pypi.org", "files.pythonhosted.org", "releases.lean-lang.org",
                "lakecache.blob.core.windows.net", "mathlib4.lean-cache.cloud", "cache.mathlib.org",
            ]},
        }}),
        "hooks": {"PreToolUse": [HookMatcher(
            matcher="^(Write|Edit|MultiEdit|NotebookEdit|Bash|ExitPlanMode|EnterWorktree|ExitWorktree)$",
            hooks=[restrict_tool],
        )]},
    }
