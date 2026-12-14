"""Show command help and maintain the Unity installation and shared library."""

import re
import shutil
import subprocess

import asyncclick as click

from .. import __version__
from ..library import ensure_library, library_dir

_FRONTMATTER = re.compile(r"^---\n.*?name:", re.DOTALL)


@click.command(name="help")
@click.pass_context
async def help(ctx):
    """List all commands."""
    group = ctx.parent.command
    click.echo("Usage: unity [OPTIONS] COMMAND [ARGS]...\n")
    click.echo("  Unity — multi-agent autoformalization for Lean 4.\n")
    click.echo("Commands:")
    width = max(len(n) for n in group.commands)
    for name in sorted(group.commands):
        text = (group.commands[name].help or "").strip()
        desc = text.splitlines()[0] if text else ""
        click.echo(f"  {name:<{width}}  {desc}")


@click.command(name="version")
async def version():
    """Show the Unity version."""
    click.echo(__version__)


@click.command(name="update")
async def update():
    """Fetch the latest version of Unity and update."""
    if subprocess.run(["uv", "tool", "upgrade", "unity"]).returncode != 0:
        raise click.ClickException("update failed")


@click.command(name="uninstall")
async def uninstall():
    """Uninstall Unity."""
    if not click.confirm("Uninstall unity (uv tool uninstall unity)?", default=False):
        raise click.Abort()
    if subprocess.run(["uv", "tool", "uninstall", "unity"]).returncode != 0:
        raise click.ClickException("uninstall failed")


@click.command(name="reset")
async def reset():
    """Remove all Unity subagents and skills (restore the global library to a clean slate)."""
    lib = library_dir()
    if lib.exists() and not click.confirm(f"Wipe {lib} (all learned tactics/lemmas/subagents/skills)?",
                                          default=False):
        raise click.Abort()
    if lib.exists():
        shutil.rmtree(lib)
    ensure_library()
    click.echo(f"Library reset: {lib}")


@click.command(name="clean")
async def clean():
    """Remove unused Unity subagents and skills (empty or malformed library entries)."""
    lib = ensure_library()
    removed = []

    for md in lib.rglob("*.md"):
        if md.stat().st_size == 0:
            md.unlink()
            removed.append(md)
    # subagents need valid frontmatter with a name to be loadable
    for md in (lib / "subagents").glob("*.md"):
        if not _FRONTMATTER.match(md.read_text(errors="replace")):
            md.unlink()
            removed.append(md)
    # skill dirs without a SKILL.md are dead weight
    for d in (lib / "skills").iterdir():
        if d.is_dir() and not (d / "SKILL.md").is_file():
            shutil.rmtree(d)
            removed.append(d)

    for p in removed:
        click.echo(f"removed {p.relative_to(lib)}")
    click.echo(f"Cleaned {len(removed)} entr{'y' if len(removed) == 1 else 'ies'} from {lib}")
