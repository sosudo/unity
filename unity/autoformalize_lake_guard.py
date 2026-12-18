"""Check Lake commands from Autoformalize workers. Reserve destructive operations for the
controller.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping, Sequence

from .autoformalize import autoformalize_workspace as autoformalize_jobs
from .core import workspace as guard
from .core.workspace import _command_index

_CONTROLLER_ONLY = guard.controller_commands()


def _rejection(args: Sequence[str]) -> str | None:
    """Return the reason for rejection, if applicable."""
    return guard.rejection("autoformalize", args, _CONTROLLER_ONLY)


def run(
    args: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> int:
    """Run one permitted command and return its exit code."""
    env = os.environ if environ is None else environ
    return guard.run_guarded("autoformalize", autoformalize_jobs, args, env, cwd, _rejection(args))


def main() -> int:
    """Check the command from the worker."""
    return run(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
