"""Build and store native Lean inspectors. Always run the requested inspection."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import tempfile
import time
from pathlib import Path

from .. import artifacts


def run(jobs, root: Path, command: list[str], *, name: str, error: str):
    """Run an inspector command with the build lock for this pipeline."""
    result = jobs.run(
        root, command, cwd=root, owner="Unity", task_id=name, serialize_build=True,
    )
    if result.returncode:
        output = "\n".join(part.rstrip() for part in (result.stdout, result.stderr) if part)
        raise ValueError(error + artifacts.preview_text(output, 3000))
    return result


def toolchain_identity(run_command, root: Path, *, name: str, lake_args=()) -> dict:
    """Read the Lean version and installation path for this project."""
    version = run_command(root, ["lake", *lake_args, "env", "lean", "--version"], name=name).stdout.strip()
    prefix = run_command(root, ["lake", *lake_args, "env", "lean", "--print-prefix"], name=name).stdout.strip()
    if not version or not prefix or not Path(prefix).is_dir():
        raise ValueError(f"could not identify the Lean toolchain for {name} inspection")
    return {"version": version, "sysroot": str(Path(prefix).resolve()),
            "platform": platform.system(), "machine": platform.machine()}


def executable(
    pipeline: str,
    run_command,
    identify,
    root: Path,
    source: Path,
    *,
    name: str,
    link_args: tuple[str, ...],
    timings: dict | None,
    lake_args=(),
    check_options=None,
) -> Path:
    """Build the inspector if the cache has no file for this source and toolchain."""
    started = time.monotonic()
    if timings is not None:
        timings.update(cache_hit=False, compile_seconds=0.0)
    try:
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            raise ValueError("invalid native inspector name")
        root = Path(root).resolve()
        source = Path(source).resolve()
        source_bytes = source.read_bytes()
        identity_args = {}
        if check_options is not None:
            lake_args = check_options(lake_args)
            identity_args["lake_args"] = lake_args
        toolchain = identify(root, name=name, **identity_args)
        interpreter_flags = (
            ["-Wl,--whole-archive", "-lleanmanifest", "-Wl,--no-whole-archive"]
            if os.name == "nt" else ["-rdynamic"]
        )
        recipe = {"version": 1, "link_args": list(link_args),
                  "interpreter_flags": interpreter_flags, "lean_flags": ["-R", "-c"]}
        # The original cache keys omit this field for pipelines without Lake options.
        if check_options is not None:
            recipe["lake_args"] = list(lake_args)
        key = hashlib.sha256(
            source_bytes + b"\0" + json.dumps(
                {"toolchain": toolchain, "recipe": recipe}, sort_keys=True,
            ).encode()
        ).hexdigest()
        cache = root / ".unity" / "bin" / f"{pipeline}-{name}"
        destination = cache / key
        binary = destination / (f"{name}.exe" if os.name == "nt" else name)

        def check_cache_paths():
            """Reject links in the cache directory and the executable path."""
            # .unity itself may intentionally link to shared run state. The
            # directories and executable we publish within it must not redirect.
            if any(path.is_symlink() for path in (cache.parent, cache, destination, binary)):
                raise ValueError(f"{name} inspector cache must not contain symlinks")

        check_cache_paths()
        if binary.is_file():
            if source.read_bytes() != source_bytes:
                raise ValueError(f"{name} inspector source changed during preparation")
            if timings is not None:
                timings["cache_hit"] = True
            return binary
        cache.mkdir(parents=True, exist_ok=True)
        # Each compiler owns a unique directory. Publish only a completed
        # executable so concurrent controllers never observe a partial hit.
        staging = Path(tempfile.mkdtemp(prefix="building-", dir=cache))
        try:
            generated_c = staging / f"{name}.c"
            built = staging / binary.name
            compile_started = time.monotonic()
            try:
                run_command(root, ["lake", *lake_args, "env", "lean", "-R", str(source.parent),
                                   "-c", str(generated_c), str(source)], name=name)
                run_command(root, ["lake", *lake_args, "env", "leanc", "-o", str(built),
                                   str(generated_c), *link_args, *interpreter_flags], name=name)
            finally:
                if timings is not None:
                    timings["compile_seconds"] = time.monotonic() - compile_started
            if not built.is_file():
                raise ValueError(f"{name} inspector compilation produced no executable")
            if source.read_bytes() != source_bytes or identify(root, name=name, **identity_args) != toolchain:
                raise ValueError(f"{name} inspector source or toolchain changed during compilation")
            check_cache_paths()
            destination.mkdir(parents=True, exist_ok=True)
            check_cache_paths()
            os.replace(built, binary)
        finally:
            # Exclusively this compiler's mkdtemp directory, never project input.
            shutil.rmtree(staging)
        return binary
    finally:
        if timings is not None:
            timings["preparation_seconds"] = time.monotonic() - started
