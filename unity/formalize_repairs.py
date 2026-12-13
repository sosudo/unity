"""Run a source repair for Formalize only when an issue requires it."""

from __future__ import annotations

import asyncio
import json
import os

import sys
from . import formalize_state
from . import formalize_worktree as worktree
from .formalize_orchestrator import _preamble, build_formalize_mcp, load_prompt, load_role_prompt, stop_requested
from .formalize_spawn import spawn
from .formalize_representation import source_diagnosis_input
from .core import repairs as _repairs_core
from .core.repairs import (repair_attempt_limit)

_hooks = sys.modules[__name__]


async def source_repair_turn(
    agent, roster, paths, issue_id: str, max_attempts: int | float,
    *, interrupt_event: asyncio.Event | None = None,
) -> dict:
    """Atomically claim one issue and run exactly one outer repair attempt."""
    from . import formalize_runtime

    return await _repairs_core.source_repair_turn(
        _hooks, formalize_state, formalize_runtime, build_formalize_mcp, "formalize",
        agent, roster, paths, issue_id, max_attempts, interrupt_event=interrupt_event,
    )


async def run_source_repairs(roster, paths, max_attempts, issue_ids=None) -> dict:
    """Rotate the existing roster over requested open issues; never run model rounds."""
    return await _repairs_core.run_source_repairs(
        _hooks, formalize_state, roster, paths, max_attempts, issue_ids,
    )
