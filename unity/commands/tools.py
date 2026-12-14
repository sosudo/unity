"""Run project tools and manage optimization metrics."""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import asyncclick as click

from .. import artifacts
from ..config import load_paths, require_unity_dir
from ..forum import web
from ..interactive import run_interactive
from ..library import library_context, library_subagents
from ..orchestrator import _preamble, build_mcp, load_prompt
from ..config import load_roster

_AGENT_SYSTEM = """You are the primary agent of this Unity project, in an interactive session with the user.

Help them with whatever they ask about the Lean project: explore or explain the code, prove or sketch
things, search Mathlib, inspect the forum, run builds, or make edits they request. Use your tools; don't
guess when a tool can tell you. Operate only within this project and its `.unity/` directory.
"""

_DOCTOR_SYSTEM = """You are the primary agent of this Unity project, acting as an interactive **resolver**
(`unity doctor`). The user suspects something is wrong; help them diagnose and fix it.

Survey before you conclude: the Lean project's build state (prefer Axle's `check`), `.unity/UNITY.md`,
`.unity/dag.json` (parseable? dependencies sane?), `.unity/agents.yaml`, the forum (stuck threads,
stale flags in `critic.json` / `finalized.json`), `.unity/logs/`, and any leftover `.worktrees/` or
dangling `worktree/*` branches from a crashed run.

Explain what you find, propose the fix, and apply it when the user agrees (or when it's clearly safe:
pruning dead worktrees, repairing malformed JSON, resetting stale flags). Operate only within this
project and its `.unity/` directory.
"""


async def _run_session(instructions: str) -> None:
    """Start a primary agent session with the specified instructions."""
    paths = load_paths()
    roster = load_roster(paths.agents_yaml)
    context = library_context()
    system = (_preamble(roster.primary, roster) + instructions + "\n\n" + load_prompt("TOOLS")
              + (f"\n\n{context}" if context else ""))
    await run_interactive(roster.primary, system, paths.project_root, build_mcp(paths),
                          library_subagents())


@click.command(name="serve")
@click.option("--port", default=8080, type=int, help="Port for the dashboard.")
async def serve(port):
    """Serve the web control center (run from inside a unity-initialized project)."""
    paths = load_paths()  # errors with a clear message when no project .unity/ exists
    click.echo(f"Serving the unity control center on http://localhost:{port}  (project: {paths.project_root.name})")
    await web.run(paths.forum, paths.unity, port)


@click.command(name="agent")
async def agent():
    """Run an interactive session with the primary agent."""
    await _run_session(_AGENT_SYSTEM)


@click.command(name="doctor")
async def doctor():
    """Run an interactive resolver session via the primary agent."""
    await _run_session(_DOCTOR_SYSTEM)


@click.command(
    name="capture",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
async def capture(command):
    """Run COMMAND directly and retain large stdout/stderr under .unity/artifacts/."""
    if not command:
        raise click.UsageError("missing command after 'unity capture --'")
    paths = load_paths()
    source = shlex.join(command)
    try:
        completed = subprocess.run(
            list(command),
            cwd=paths.project_root,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        sections = []
        if completed.stdout:
            sections.append(completed.stdout.rstrip("\n"))
        if completed.stderr:
            sections.append(completed.stderr.rstrip("\n"))
        output = "\n".join(sections)
        code = completed.returncode
    except OSError as exc:
        output = f"could not execute {command[0]}: {exc}"
        code = 127

    if output:
        compacted = artifacts.compact_text(
            paths.artifacts,
            output,
            kind="command_output",
            producer=os.getenv("UNITY_AGENT_NAME", ""),
            source=source,
            metadata={"exit_code": code, "argv": list(command)},
        )
        if isinstance(compacted, dict):
            click.echo(artifacts.format_compacted(compacted, exit_code=code))
        else:
            click.echo(compacted)
    elif code:
        click.echo(f"Command exited {code} with no output.")
    if code:
        raise click.exceptions.Exit(code)


_TEMPLATE = """# {name}

## Prompt
{prompt}

## Examples
{examples}

## Score function
{score}

## Metric function
{metric}
"""


def _metrics_dir() -> Path:
    d = require_unity_dir() / "metrics"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _metric_path(name: str) -> Path:
    return _metrics_dir() / f"{Path(name).name.lower()}.md"


@click.group(name="metric")
def metric():
    """Manage optimization metrics in .unity/metrics/ (for `unity optimize`)."""


@metric.command(name="add")
@click.argument("name")
async def add(name):
    """Create a new metric interactively at .unity/metrics/<name>.md."""
    path = _metric_path(name)
    if path.exists():
        raise click.ClickException(f"metric '{name}' already exists — use `unity metric modify {name}`")
    prompt = await click.prompt("Prompt (what to optimize for, how to judge an improvement)")
    examples = await click.prompt("Examples (optional)", default="")
    score = await click.prompt("Score function — a file in .unity/metrics/ (optional)", default="")
    metric_fn = await click.prompt("Metric function — a file in .unity/metrics/ (optional)", default="")
    path.write_text(_TEMPLATE.format(
        name=name,
        prompt=prompt,
        examples=examples or "(none)",
        score=score or "(none)",
        metric=metric_fn or "(none)",
    ))
    click.echo(f"Created {path}")


@metric.command(name="modify")
@click.argument("name")
async def modify(name):
    """Open an existing metric in your editor."""
    path = _metric_path(name)
    if not path.exists():
        raise click.ClickException(f"metric '{name}' not found")
    edited = click.edit(path.read_text())
    if edited is None:
        click.echo("No changes.")
    else:
        path.write_text(edited)
        click.echo(f"Updated {path}")


@metric.command(name="remove")
@click.argument("name")
async def remove(name):
    """Remove .unity/metrics/<name>.md."""
    path = _metric_path(name)
    if not path.exists():
        raise click.ClickException(f"metric '{name}' not found")
    path.unlink()
    click.echo(f"Removed {path}")


@metric.command(name="move")
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
async def move(file):
    """Move a file into .unity/metrics/ (e.g. a score or metric function to reference by name)."""
    src = Path(file)
    dest = _metrics_dir() / src.name
    shutil.move(str(src), str(dest))
    click.echo(f"Moved {dest}")


@metric.command(name="list")
async def list_():
    """List metrics and helper files in .unity/metrics/."""
    d = _metrics_dir()
    entries = sorted(p.relative_to(d) for p in d.rglob("*"))
    if not entries:
        click.echo("(.unity/metrics/ is empty)")
        return
    for e in entries:
        click.echo(e)


@metric.command(name="help")
@click.pass_context
async def help_(ctx):
    """Show help for the metric subcommands."""
    click.echo(ctx.parent.get_help())
