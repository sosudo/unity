"""Keep each draft plan separate from the accepted Solve plan. The worker uses the normal project
permissions.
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
    from .solve_formal_orchestrator import build_solve_formal_mcp

    async with draft(paths, ChunkingWorkspace, build_solve_formal_mcp, "SOLVE") as workspace:
        yield workspace
