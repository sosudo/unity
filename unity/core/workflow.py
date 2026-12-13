"""Connect Bump and Optimize tasks to their own worktrees, jobs, and Forum servers."""

import asyncio
import json
import os
import re
import sys
import uuid
from pathlib import Path

from .. import artifacts


def write_json(path, value):
    """Write the complete workflow record as one file replacement."""
    artifacts._atomic_write(Path(path), (json.dumps(value, sort_keys=True, indent=2) + "\n").encode())


def stopped(paths):
    """Check for a request to stop the workflow."""
    return (paths.unity / "stop-requested").exists()


def mcp_servers(paths, profile, forum_module: str):
    """Set the Forum profile and add the servers that have credentials."""
    servers = {
        "unity-forum": {"command": sys.executable, "args": [
            "-m", forum_module, "--forum-dir", str(paths.forum),
            "--project-root", str(paths.project_root), "--profile", profile]},
        "lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
    }
    if os.environ.get("AXLE_API_KEY"):
        servers["axle"] = {"command": "uvx", "args": ["--from", "axiom-axle-mcp", "axle-mcp-server"],
                           "env": {"AXLE_API_KEY": os.environ["AXLE_API_KEY"]}}
    if os.environ.get("ARISTOTLE_API_KEY"):
        servers["aristotle"] = {"command": sys.executable, "args": ["-m", "unity.aristotle"],
                                "env": {"ARISTOTLE_API_KEY": os.environ["ARISTOTLE_API_KEY"]}}
    return servers


def task_worktree(worktree, paths, author):
    """Create a separate worktree and connect it to the project cache."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", author)
    name = safe + "-" + uuid.uuid4().hex[:12]
    tree = worktree.create_worktree(name, paths.project_root)
    worktree.symlink_lake_cache(tree, paths.project_root)
    return tree


async def checked_job(controller, jobs, stop_requested, function, args, kwargs):
    """Check for a stop request while the job runs. Wait for cleanup on cancellation."""
    def execute():
        """Run this job with the cancellation token of its controller."""
        with jobs.cancellation_scope(controller.build_cancel):
            return function(*args, **kwargs)
    job = asyncio.create_task(asyncio.to_thread(execute))
    try:
        while not job.done():
            if stop_requested():
                controller.build_cancel.set()
            await asyncio.wait({job}, timeout=0.1)
        return await job
    except asyncio.CancelledError:
        controller.build_cancel.set()
        await asyncio.shield(job)
        raise
