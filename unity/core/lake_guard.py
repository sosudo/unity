"""Check worker commands before they use the shared Lake packages."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Mapping, Sequence


def controller_commands() -> set[str]:
    """Return a separate set of restricted commands for each pipeline."""
    return {"clean", "update", "upgrade", "init", "new"}


def _command_index(args: Sequence[str], command: str) -> int | None:
    """Find the first occurrence of a command."""
    try:
        return args.index(command)
    except ValueError:
        return None


def rejection(pipeline: str, args: Sequence[str], restricted: set[str], *,
              architect: bool = False, require_target: bool = True) -> str | None:
    """Return the reason for rejection, if applicable."""
    for command in restricted:
        if command in args and not (architect and command == "update"):
            return (
                f"`lake {command}` is controller-only in unity {pipeline} because "
                ".lake/packages is shared by every worktree"
            )

    exe = _command_index(args, "exe")
    if not architect and exe is not None and exe + 1 < len(args) and args[exe + 1] == "cache":
        return (
            f"`lake exe cache` is controller-only in unity {pipeline} because the "
            "Mathlib cache is shared by every worktree"
        )

    build = _command_index(args, "build") if require_target else None
    if build is not None:
        targets = [arg for arg in args[build + 1:] if arg and not arg.startswith("-")]
        if not targets:
            return (
                "bare `lake build` is reserved for Unity's authoritative main build; "
                "use Lean LSP, `lake env lean <file>`, or `lake build <target>`"
            )
    return None


def configured_args(args: Sequence[str], env: Mapping[str, str], key: str) -> list[str] | None:
    """Apply the controller options. Reject different options from a worker."""
    try:
        options = json.loads(env.get(key, "[]"))
        if not isinstance(options, list) or any(not isinstance(arg, str) or not arg.startswith("-K") for arg in options):
            raise ValueError("invalid configured Lake options")
        supplied = [arg for arg in args if arg.startswith("-K")]
        if supplied and supplied != options:
            raise ValueError("worker Lake options disagree with the controller configuration")
        return [*options, *[arg for arg in args if not arg.startswith("-K")]]
    except (ValueError, TypeError):
        print("error: worker must use the controller's configured Lake options", file=sys.stderr)
        return None


def run(pipeline: str, jobs, args: Sequence[str], env: Mapping[str, str],
        cwd: Path | None, rejected: str | None, *, configured: bool = False) -> int:
    """Run a permitted Lake command and return its exit code."""
    if rejected:
        print(f"error: {rejected}", file=sys.stderr)
        return 2

    prefix = f"UNITY_{pipeline.upper()}"
    real_lake = str(env.get("UNITY_REAL_LAKE") or "").strip()
    project_root = str(env.get(f"{prefix}_PROJECT_ROOT") or "").strip()
    if not real_lake or not Path(real_lake).is_file():
        print(f"error: {pipeline} Lake guard has no valid UNITY_REAL_LAKE", file=sys.stderr)
        return 2
    if not project_root or not Path(project_root).is_dir():
        print(f"error: {pipeline} Lake guard has no valid {prefix}_PROJECT_ROOT", file=sys.stderr)
        return 2

    env_index = _command_index(args, "env")
    command = next((item for item in args if item in {"build", "env"}), "")
    serialize = command == "build" or (
        env_index is not None and "lean" in args[env_index + 1:]
    )
    # The language server needs live input and output during initialization.
    if configured:
        interactive = next((arg for arg in args if not arg.startswith("-")), None) == "serve"
    else:
        interactive = bool(args) and args[0] == "serve"
    completed = jobs.run(
        Path(project_root),
        [real_lake, *args],
        cwd=Path(cwd or Path.cwd()),
        owner=str(env.get("UNITY_AGENT_NAME") or f"{pipeline}-worker"),
        task_id=str(env.get(f"{prefix}_TASK_ID") or ""),
        serialize_build=serialize,
        **({"passthrough_stdio": True} if interactive else {}),
    )
    if completed.stdout:
        sys.stdout.write(completed.stdout)
    if completed.stderr:
        sys.stderr.write(completed.stderr)
    return int(completed.returncode)
