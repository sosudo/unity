"""Restrict Claude file changes to the private Autoformalize worktree. The Bash sandbox does not
restrict the trusted MCP servers.
"""

import json
from pathlib import Path
from .core import permissions as _permissions_core


def claude_worktree_options(cwd: Path, writable_roots: tuple[Path, ...]) -> dict:
    """Return SDK options without changing user settings or launching a model."""
    return _permissions_core.claude_worktree_options(
        'Autoformalize shell commands must stay inside the native sandbox.', cwd, writable_roots,
    )
