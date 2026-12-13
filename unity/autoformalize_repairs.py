"""Run a source repair for Autoformalize only when an issue requires it."""

from __future__ import annotations

import asyncio
import json
import os

import sys
from . import autoformalize_state, worktree
from .autoformalize_orchestrator import _preamble, build_autoformalize_mcp, load_prompt, load_role_prompt, stop_requested
from .autoformalize_spawn import spawn
from .autoformalize_representation import source_diagnosis_input
from .core import repairs as _repairs_core
from .core.repairs import (repair_attempt_limit)

_hooks = sys.modules[__name__]


async def source_repair_turn(
    agent, roster, paths, issue_id: str, max_attempts: int | float,
    *, interrupt_event: asyncio.Event | None = None,
) -> dict:
    """Atomically claim one issue and run exactly one outer repair attempt."""
    from . import autoformalize_runtime

    return await _repairs_core.source_repair_turn(
        _hooks, autoformalize_state, autoformalize_runtime, build_autoformalize_mcp, "autoformalize",
        agent, roster, paths, issue_id, max_attempts, interrupt_event=interrupt_event,
    )


async def run_source_repairs(roster, paths, max_attempts, issue_ids=None) -> dict:
    """Rotate the existing roster over requested open issues; never run model rounds."""
    return await _repairs_core.run_source_repairs(
        _hooks, autoformalize_state, roster, paths, max_attempts, issue_ids,
    )
