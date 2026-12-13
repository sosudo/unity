"""Create a worktree with the branch name and directory of the calling pipeline."""

def create_worktree(owned, name, project_path, *, base, error):
    """Make a new private worktree and branch for the agent name. Give the worktree path.

    If the worktree or the branch exists, the function raises ValueError(error).
    It does not overwrite existing work. If base is empty, Git uses its default start point.
    """
    path = owned.agent_worktree(project_path, name)
    branch = owned.agent_branch(name)
    if path.exists() or path.is_symlink() or owned._shared._git(
        project_path, "show-ref", "--verify", "--quiet", "refs/heads/" + branch,
    ).returncode == 0:
        raise ValueError(error)
    owned._shared.ensure_git_excludes(project_path, (".worktrees", ".unity/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    owned._shared._git(project_path, "worktree", "add", "-b", branch, str(path), *([base] if base else []), check=True)
    owned.link_runtime_state(path, project_path)
    return path


def role_view(owned, project_path, role, *, error):
    """Make a fresh worktree for a trusted role and link the Lake cache. Give the worktree path.

    If the role is not known, the function raises ValueError(error).
    """
    if role not in {"chunking", "critic", "retrospective"}:
        raise ValueError(error)
    tree = owned.create_worktree("view-" + role + "-" + owned.uuid.uuid4().hex[:12], project_path)
    owned.symlink_lake_cache(tree, project_path)
    return tree
