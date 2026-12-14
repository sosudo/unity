"""Prepare worker sessions, worktrees, access rules and temporary drafts."""

import json
import os
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path


def load_role_prompt(hooks, pipeline, name: 'str') -> 'str':
    """Read the source repair instructions for this pipeline. Keep the current phase."""
    if name != "SOURCE_REPAIR":
        raise ValueError(f"unknown {pipeline} work role {name!r}")
    return (Path(hooks.__file__).with_name("prompts") / pipeline / f"{name}.md").read_text()


def build_mcp(bind_runtime_env, pipeline, paths, profile: 'str') -> 'dict':
    """Configure the MCP servers for the specified pipeline and profile. Use the name unity-forum
    for the Forum server.
    """
    servers = {
        "lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
        "unity-forum": {
            "command": sys.executable,
            "args": [
                "-m", f'unity.forum.{pipeline}_server',
                "--forum-dir", str(paths.forum),
                "--project-root", str(paths.project_root),
                "--profile", profile,
            ],
        },
    }
    axle_key = os.getenv("AXLE_API_KEY")
    if axle_key:
        servers["axle"] = {
            "command": "uvx",
            "args": ["--from", "axiom-axle-mcp", "axle-mcp-server"],
            "env": {"AXLE_API_KEY": axle_key},
        }
    aristotle_key = os.getenv("ARISTOTLE_API_KEY")
    if aristotle_key:
        servers["aristotle"] = {
            "command": sys.executable,
            "args": ["-m", "unity.aristotle"],
            "env": {"ARISTOTLE_API_KEY": aristotle_key},
        }
    # Shell bridges run inside the worker. Native backends rebind this mapping
    # in spawn() using their own runtime overrides instead of controller values.
    return bind_runtime_env(servers, os.environ)


def _preamble(agent, roster, ranking=None, *, icrl_enabled=False) -> 'str':
    """List the agents, models and backends. Identify the primary agent."""
    team = "\n".join(
        f"- {a.name}: {a.model} ({a.backend})"
        f"{' [primary]' if a.is_primary else ''}"
        for a in roster.agents
    )
    return (
        f"You are agent '{agent.name}', running model '{agent.model}' "
        f"(backend: {agent.backend}).\n"
        f"You are collaborating with this team via the forum:\n{team}\n"
        f"The primary agent is '{roster.primary.name}'.\n"
        "Follow the current role's completion instructions. When formalizing, continue until your "
        "current task work is complete or concretely blocked. Before ending a blocked formalizing "
        "attempt, call yield_task with your task ID and reason; do not merely unclaim and repeat "
        "the same blocker. Other roles follow their own reporting tools.\n\n"
    )


def claude_worktree_options(message, cwd: 'Path', writable_roots: 'tuple[Path, ...]') -> 'dict':
    """Return SDK options without changing user settings or launching a model."""
    from claude_agent_sdk import HookMatcher

    source_root = cwd.resolve()
    shared = tuple(dict.fromkeys(path.resolve() for path in writable_roots))
    if any(path != source_root and source_root.is_relative_to(path) for path in shared):
        raise ValueError("Claude worktree access cannot include an ancestor of its source tree")

    async def restrict_tool(data, tool_use_id, context):
        name = data.get("tool_name", "")
        arguments = data.get("tool_input") or {}
        reason = ""
        if name in {"Write", "Edit", "MultiEdit", "NotebookEdit"}:
            value = arguments.get("notebook_path" if name == "NotebookEdit" else "file_path")
            try:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("missing file path")
                path = Path(value).expanduser()
                if not path.is_absolute():
                    path = Path(data.get("cwd") or source_root) / path
                if not path.resolve().is_relative_to(source_root):
                    reason = f"Edit only your private worktree: {source_root}. Use Unity MCP for shared state."
            except (OSError, ValueError, RuntimeError):
                reason = "Cannot resolve this write safely; provide a path inside your private worktree."
        elif name == "Bash" and arguments.get("dangerouslyDisableSandbox"):
            reason = message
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
            "filesystem": {"allowWrite": [str(path) for path in shared]},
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


@asynccontextmanager
async def draft(paths, workspace_type, build_mcp, prefix: str, *, role_view=None):
    """Create a draft and connect its worker to the Forum. Keep the draft if the worker requests it."""
    drafts = (paths.forum if role_view is not None else paths.unity) / "chunking-drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="draft-", dir=drafts)).resolve()
    draft_path = directory / "dag.json"
    env = {
        f"UNITY_{prefix}_PROFILE": "chunking",
        f"UNITY_{prefix}_DRAFT_PATH": str(draft_path),
    }
    cwd = paths.project_root if role_view is None else role_view(paths.project_root, "chunking")
    workspace = workspace_type(cwd, draft_path, env, {})
    try:
        forum = build_mcp(paths, "chunking")["unity-forum"]
        forum["env"] = {**forum.get("env", {}), **env}
        workspace.mcp = {"unity-forum": forum}
        yield workspace
    finally:
        if not workspace.preserve:
            shutil.rmtree(directory)


def create_worktree(owned, name, project_path, *, base, error):
    """Make a new private worktree and branch for the agent name. Give the worktree path.

    If the worktree or the branch exists, the function raises ValueError(error).
    It does not overwrite existing work. If base is empty, Git uses its default start point.
    """
    path = owned.agent_worktree(project_path, name)
    branch = owned.agent_branch(name)
    if path.exists() or path.is_symlink() or owned._shared._git(
        project_path, "show-ref", "--verify", "--quiet", "refs/heads/" + branch,
    ).returncode == 0:
        raise ValueError(error)
    owned._shared.ensure_git_excludes(project_path, (".worktrees", ".unity/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    owned._shared._git(project_path, "worktree", "add", "-b", branch, str(path), *([base] if base else []), check=True)
    owned.link_runtime_state(path, project_path)
    return path


def role_view(owned, project_path, role, *, error):
    """Make a fresh worktree for a trusted role and link the Lake cache. Give the worktree path.

    If the role is not known, the function raises ValueError(error).
    """
    if role not in {"chunking", "critic", "retrospective"}:
        raise ValueError(error)
    tree = owned.create_worktree("view-" + role + "-" + owned.uuid.uuid4().hex[:12], project_path)
    owned.symlink_lake_cache(tree, project_path)
    return tree


def codex_reasoning_effort(setting: 'str', agent_name: 'str', value: 'str | None') -> 'str | None':
    """Check all entries. Use the default entry if the map omits the agent."""
    if value is None or not value.strip():
        return None
    from openai_codex.types import ReasoningEffort

    allowed = {effort.value for effort in ReasoningEffort}
    value = value.strip()
    if value.startswith("{"):
        try:
            mapping = json.loads(value)
        except ValueError as exc:
            raise ValueError(f"{setting} must be an effort or JSON map") from exc
        if not isinstance(mapping, dict) or any(
            not isinstance(name, str) or not name or not isinstance(effort, str)
            or effort not in allowed for name, effort in mapping.items()
        ):
            raise ValueError(f"{setting} contains an invalid agent or effort")
        return mapping.get(agent_name, mapping.get("*"))
    if value not in allowed:
        raise ValueError(f"{setting} contains an invalid effort")
    return value
