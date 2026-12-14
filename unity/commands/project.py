"""Set up Unity projects and manage their source files."""

import shutil
from pathlib import Path

import asyncclick as click

from .. import lake
from ..config import UNITY_DIRNAME, Paths, find_unity_dir, require_unity_dir
from ..library import ensure_library
from ..worktree import ensure_git_excludes

_DEFAULT_METRICS = Path(__file__).parent.parent / "defaults" / "metrics"

_ENV_DEFAULT = (
    "# Cap on solving, formalization, and critic loop retries (blank = indefinite)\n"
    "MAX_ATTEMPTS=\n"
    "# Set to false to skip prove/solve retrospective phases\n"
    "RETROSPECTIVE=true\n"
    "# Independent semantic approvals required for a solve paper candidate\n"
    "UNITY_SOLVE_REVIEW_QUORUM=1\n"
    "# Set to off to disable workspace-brief injection (ablation)\n"
    "UNITY_FORUM_BRIEF=on\n"
    "# Large tool/command output is retained as shared artifacts\n"
    "UNITY_ARTIFACT_THRESHOLD_BYTES=16384\n"
    "UNITY_ARTIFACT_PREVIEW_BYTES=4096\n"
    "UNITY_ARTIFACT_READ_LIMIT_BYTES=12000\n"
    "# Optional service keys — unlock extra agent tools when set\n"
    "AXLE_API_KEY=\n"
    "ARISTOTLE_API_KEY=\n"
)


def _is_lean_project(root: Path) -> bool:
    return (root / "lakefile.toml").exists() or (root / "lakefile.lean").exists()


def _seed_default_metrics(metrics_dir: Path) -> None:
    """Seed the default ImProver metrics; never overwrite a user's existing metric."""
    metrics_dir.mkdir(parents=True, exist_ok=True)
    for src in _DEFAULT_METRICS.glob("*.md"):
        dest = metrics_dir / src.name
        if not dest.exists():
            shutil.copy2(src, dest)


_AGENTS_TEMPLATE = """\
# Unity roster — add agents here or (easier) in the web UI: `unity serve` -> agents tab.
# One group per model; `names` spawns one agent instance per name.
# The PRIMARY agent (mark a group with `primary: true`; default: the first group) runs the
# solo phases: preparation, architect bootstrap, the critic, and the retrospective — make it
# your strongest model. Strength is learned automatically per model (autostrength); set
# `strength:` only to override. `budget`: USD per agent instance.
#
# agents:
# - names: [Ada]
#   model: claude-opus-4-6
#   backend: claude_code        # claude_code | codex
#   provider: anthropic
#   primary: true
#   budget: 10
agents: []
"""


def _write_agents_yaml(path: Path) -> None:
    path.write_text(_AGENTS_TEMPLATE)


async def run_init(root: Path) -> None:
    """Prepare .unity/ for the Lean project at `root`, then warm the build."""
    if not _is_lean_project(root):
        raise click.ClickException(
            "not a Lean project (no lakefile.toml/lakefile.lean here) — cd into your project first"
        )

    unity = root / UNITY_DIRNAME
    if unity.exists() and not click.confirm(f"{unity} exists — overwrite its config?", default=False):
        raise click.Abort()

    unity.mkdir(exist_ok=True)
    paths = Paths.from_unity_dir(unity)
    paths.forum.mkdir(exist_ok=True)
    paths.logs.mkdir(exist_ok=True)
    paths.artifacts.mkdir(exist_ok=True)
    _seed_default_metrics(unity / "metrics")
    ensure_library()

    paths.env.write_text(_ENV_DEFAULT)
    _write_agents_yaml(paths.agents_yaml)
    paths.unity_md.write_text(
        "# Goal\n\n<what to formalize / prove / create>\n\n"
        "## State\n\n<maintained across runs by the primary agent>\n"
    )

    ensure_git_excludes(root, (".unity/",))

    click.echo(f"\nInitialized {unity}")
    click.echo("Next: `unity serve` -> agents tab to set up your roster (presets included),")
    click.echo("edit the goal under the prompt tab, then hit run.")
    click.echo("Fetching build cache...")
    lake.cache_get(root)
    click.echo("Building project...")
    lake.build(root)


@click.command(name="init")
async def init():
    """Prepare .unity/ for an existing Lean project (roster is configured in `unity serve`)."""
    await run_init(Path.cwd())


@click.command(name="new")
@click.argument("project_name")
@click.option("--version", default="latest", help="Lean toolchain version.")
@click.option("--math", is_flag=True, default=False, help="Include Mathlib.")
async def new(project_name, version, math):
    """Create a new Lean project and initialize it as a Unity project."""
    lake.new_project(project_name, math=math)
    project = Path.cwd() / project_name

    if version != "latest":
        (project / "lean-toolchain").write_text(f"leanprover/lean4:{version}\n")

    lake.ensure_initial_commit(project)
    await run_init(project)


@click.command(name="complete")
async def complete():
    """Remove Unity artifacts from a Lean project."""
    unity = find_unity_dir()
    if unity is None:
        raise click.ClickException("no .unity/ found in this project")
    root = unity.parent
    worktrees = root / ".worktrees"
    if not click.confirm(f"Remove {unity}, {worktrees}, and their .gitignore entries?", default=False):
        raise click.Abort()

    shutil.rmtree(unity)
    shutil.rmtree(worktrees, ignore_errors=True)

    gi = root / ".gitignore"
    if gi.exists():
        drop = {".unity/", ".worktrees/"}
        kept = [ln for ln in gi.read_text().splitlines() if ln.strip() not in drop]
        gi.write_text("\n".join(kept) + ("\n" if kept else ""))

    click.echo(f"Removed {unity} and {worktrees}")


def _source_dir() -> Path:
    d = require_unity_dir() / "source"
    d.mkdir(parents=True, exist_ok=True)
    return d


@click.group(name="source")
def source():
    """Manage source material in .unity/source/."""


@source.command(name="add")
@click.argument("path", type=click.Path(exists=True))
async def add(path):
    """Copy a file or folder into .unity/source/."""
    src = Path(path)
    dest = _source_dir() / src.name
    if src.is_dir():
        shutil.copytree(src, dest, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dest)
    click.echo(f"Added {dest}")


@source.command(name="remove")
@click.argument("name")
async def remove(name):
    """Remove a file or folder from .unity/source/."""
    target = _source_dir() / Path(name).name
    if not target.exists():
        raise click.ClickException(f"{target} not found in .unity/source/")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    click.echo(f"Removed {target}")


@source.command(name="list")
async def list_():
    """List all files in .unity/source/ (recursive)."""
    d = _source_dir()
    entries = sorted(p.relative_to(d) for p in d.rglob("*"))
    if not entries:
        click.echo("(.unity/source/ is empty)")
        return
    for e in entries:
        click.echo(e)


@source.command(name="help")
@click.pass_context
async def help_(ctx):
    """Show help for the source subcommands."""
    click.echo(ctx.parent.get_help())
