"""Keep each draft plan separate from the accepted Formalize plan. The worker reads a private copy
of the project.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .core.chunking import draft


@dataclass
class ChunkingWorkspace:
    cwd: Path
    draft_path: Path
    env: dict[str, str] = field(repr=False)
    mcp: dict = field(repr=False)
    preserve: bool = False


@asynccontextmanager
async def chunking_workspace(paths, author: str, attempt: dict):
    """Keep a draft until acceptance/archival without starting a separate service."""
    from .formalize_orchestrator import build_formalize_mcp
    from .formalize_worktree import role_view

    async with draft(paths, ChunkingWorkspace, build_formalize_mcp, "FORMALIZE", role_view=role_view) as workspace:
        yield workspace
