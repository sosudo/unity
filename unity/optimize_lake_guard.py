"""Check Lake commands from Optimize workers. Reserve destructive operations for the controller."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping, Sequence

from .optimize import optimize_workspace as optimize_jobs
from .core import workspace as guard
from .core.workspace import _command_index

_CONTROLLER_ONLY = guard.controller_commands()


def _rejection(args: Sequence[str], *, architect: bool = False) -> str | None:
    """Return the reason for rejection, if applicable."""
    update = _command_index(args, "update")
    if architect and update is not None and list(args[update + 1:]) != ["LeanArchitect"]:
        return "the architect bootstrap may only run `lake update LeanArchitect` in its isolated worktree"
    return guard.rejection("optimize", args, _CONTROLLER_ONLY, architect=architect, require_target=False)


def run(
    args: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> int:
    """Run one permitted command and return its exit code."""
    env = os.environ if environ is None else environ
    args = guard.configured_args(args, env, "UNITY_OPTIMIZE_LAKE_ARGS")
    if args is None:
        return 2
    worker_cwd = Path(cwd or Path.cwd()).resolve()
    packages = worker_cwd / ".lake" / "packages"
    private_packages = not packages.is_symlink() and packages.resolve().is_relative_to(worker_cwd)
    architect = env.get("UNITY_OPTIMIZE_PROFILE") == "architect" and private_packages
    rejected = _rejection(args, architect=architect)
    return guard.run_guarded("optimize", optimize_jobs, args, env, worker_cwd, rejected, configured=True)


def main() -> int:
    """Check the command from the worker."""
    return run(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
