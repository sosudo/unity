"""Keep the draft plan until the controller accepts or saves it."""

import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path


@asynccontextmanager
async def draft(paths, workspace_type, build_mcp, prefix: str, *, role_view=None):
    """Create a draft and connect its worker to the Forum. Keep the draft if the worker requests it."""
    drafts = (paths.forum if role_view is not None else paths.unity) / "chunking-drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="draft-", dir=drafts)).resolve()
    draft_path = directory / "dag.json"
    env = {
        f"UNITY_{prefix}_PROFILE": "chunking",
        f"UNITY_{prefix}_DRAFT_PATH": str(draft_path),
    }
    cwd = paths.project_root if role_view is None else role_view(paths.project_root, "chunking")
    workspace = workspace_type(cwd, draft_path, env, {})
    try:
        forum = build_mcp(paths, "chunking")["unity-forum"]
        forum["env"] = {**forum.get("env", {}), **env}
        workspace.mcp = {"unity-forum": forum}
        yield workspace
    finally:
        if not workspace.preserve:
            shutil.rmtree(directory)
