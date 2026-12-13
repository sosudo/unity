"""Run a source repair for Bump only when an issue requires it."""

from __future__ import annotations

import asyncio
import json
import os

import sys
from . import bump_state
from . import bump_worktree as worktree
from .bump_orchestrator import _preamble, build_bump_mcp, load_prompt, load_role_prompt, stop_requested
from .bump_spawn import SpawnCleanupError, spawn
from .bump_representation import source_diagnosis_input
from .core import repairs as _repairs_core
from .core.repairs import (repair_attempt_limit)

_hooks = sys.modules[__name__]


async def source_repair_turn(
    agent, roster, paths, issue_id: str, max_attempts: int | float,
    *, interrupt_event: asyncio.Event | None = None,
) -> dict:
    """Atomically claim one issue and run exactly one outer repair attempt."""
    from . import bump_runtime

    return await _repairs_core.source_repair_turn(
        _hooks, bump_state, bump_runtime, build_bump_mcp, "bump",
        agent, roster, paths, issue_id, max_attempts, interrupt_event=interrupt_event, cleanup_error=SpawnCleanupError,
    )


async def run_source_repairs(roster, paths, max_attempts, issue_ids=None) -> dict:
    """Rotate the existing roster over requested open issues; never run model rounds."""
    return await _repairs_core.run_source_repairs(
        _hooks, bump_state, roster, paths, max_attempts, issue_ids,
    )
