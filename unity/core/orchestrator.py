"""Prepare the worker prompts and start the selected tools."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def load_role_prompt(hooks, pipeline, name: str) -> str:
    """Read the source repair instructions for this pipeline. Keep the current phase."""
    if name != "SOURCE_REPAIR":
        raise ValueError(f"unknown {pipeline} work role {name!r}")
    return (Path(hooks.__file__).with_name("prompts") / pipeline / f"{name}.md").read_text()


def build_mcp(bind_runtime_env, pipeline, paths, profile: str) -> dict:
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


def _preamble(agent, roster, ranking=None, *, icrl_enabled=False) -> str:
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
