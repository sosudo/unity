"""Register the Unity commands and start the command line interface."""

import asyncclick as click

from . import autoformalize, bump, formalize, optimize, prove, solve
from .commands import maintenance, mcp, project, tools, worktree


_COMMANDS = (
    project.new, project.init, autoformalize.command, formalize.command, prove.command,
    optimize.command, worktree.create, solve.command, worktree.verify, bump.command,
    tools.serve, maintenance.update, tools.doctor, maintenance.help, tools.agent,
    maintenance.version, maintenance.reset, maintenance.clean, project.complete,
    maintenance.uninstall, project.source, tools.metric, mcp.command, tools.capture,
)


@click.group(context_settings={"max_content_width": 120})
def cli():
    """Unity — multi-agent autoformalization for Lean 4."""


for _command in _COMMANDS:
    cli.add_command(_command)


def main():
    try:
        cli(_anyio_backend="asyncio")
    except KeyboardInterrupt:
        raise SystemExit(130) from None
