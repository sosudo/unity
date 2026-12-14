"""Run Create and Verify in worker worktrees. Keep the phase order for each command."""

import json
import os

import asyncclick as click

from ..config import load_paths, load_roster
from ..orchestrator import (
    build_mcp, dispatch, load_prompt, mark_done, mark_phase, read_finalized,
    resume_point, run_worktree_phase, stop_requested, toposort,
)


@click.command(name="create")
@click.option("--continue", "continue_", is_flag=True, default=False, help="Run a reprompt cycle first.")
async def create(continue_):
    """Create a library in Lean based off of the informal description in UNITY.md."""
    await _run("create", continue_)


@click.command(name="verify")
@click.option("--targets", default="All", help="What to verify.")
@click.option("--continue", "continue_", is_flag=True, default=False, help="Run a reprompt cycle first.")
async def verify(targets, continue_):
    """For software/program verification"""
    await _run("verify", continue_, targets)


async def _run(pipeline, continue_, targets=None):
    """Run the selected phases and ask the primary agent to review each result."""
    creating = pipeline == "create"
    paths = load_paths()
    (paths.unity / "stop-requested").unlink(missing_ok=True)  # stale safe-stop flag
    roster = load_roster(paths.agents_yaml)
    mcp = build_mcp(paths)
    resume = resume_point(paths, pipeline, continue_)
    if creating:
        _order = ["preparation", "architect", "exploration", "creation", "chunking", "recreation",
                  "rechunking", "formalizing", "critic", "retrospective"]
    else:
        _order = ["preparation", "architect", "semiformalization", "exploration", "verifying", "critic", "retrospective"]

    def _do(phase: str) -> bool:
        return resume is None or _order.index(phase) >= _order.index(resume)

    if resume is not None:
        click.echo(f"resuming from phase: {resume}")
    root = paths.project_root
    max_attempts = float(os.getenv("MAX_ATTEMPTS") or "inf")  # blank/unset = indefinite

    if resume is None:
        if continue_:
            await dispatch([roster.primary], roster, load_prompt(f"{pipeline}/PREPARATION"),
                           "Analyze the current project state and latest logs; update .unity/UNITY.md with context for continuing.",
                           root, mcp)
        else:
            # Fresh run: bootstrap LeanArchitect (version-guarded; skips cleanly when no
            # toolchain-matching release exists or the dependency breaks the build).
            mark_phase(pipeline, "architect")
            await dispatch([roster.primary], roster, load_prompt("ARCHITECT"),
                           "Fresh-run bootstrap: add LeanArchitect as a project dependency pinned to the "
                           "ref matching lean-toolchain, verify with lake build (revert + skip on any "
                           "breakage), so later phases can annotate declarations with @[blueprint].",
                           root, mcp)

    if creating:
        if _do("exploration"):
            await dispatch(roster.agents, roster, load_prompt("create/EXPLORATION"),
                           "Research the library described in .unity/UNITY.md — its domain, relevant existing Mathlib "
                           "APIs, prior art, and design/formalization strategies — to inform the specification and build.",
                           root, mcp)

        if _do("creation"):
            await dispatch(roster.agents, roster, load_prompt("create/CREATION"),
                           "Collaboratively design the library described in .unity/UNITY.md and write its full "
                           "specification to .unity/source/SPEC.md.",
                           root, mcp)

        if _do("chunking"):
            await dispatch(roster.agents, roster, load_prompt("create/CHUNKING"),
                           "Separate .unity/source/SPEC.md into chunks — each definition/structure/theorem/etc. a "
                           "node with its dependencies; write .unity/dag.json.",
                           root, mcp)
            toposort(paths)
    else:
        if _do("semiformalization"):
            await dispatch(roster.agents, roster, load_prompt("verify/SEMIFORMALIZATION"),
                           f"Model the source code in .unity/source/ and the verification goals in .unity/UNITY.md "
                           f"(scope: {targets}) as a dependency DAG of chunks — data structures, function behaviors, "
                           f"specifications, and the correctness properties to verify; write .unity/dag.json.",
                           root, mcp)
            toposort(paths)

        if _do("exploration"):
            await dispatch(roster.agents, roster, load_prompt("verify/EXPLORATION"),
                           "Resolve external dependencies and gather helper material (relevant Lean/Mathlib libraries, "
                           "semantics models, prior verifications) for the chunks.",
                           root, mcp)

    if resume != "retrospective":
        i = 0
        approved = False   # formalization accepted [critic.json]
        if creating:
            finalized = True   # specification accepted as-is [finalized.json]
        while (not approved) and (i < max_attempts) and not stop_requested(root):
            if creating:
                if not finalized:
                    await dispatch(roster.agents, roster, load_prompt("create/RECREATION"),
                                   "Revise the specification in .unity/source/SPEC.md to address the issues raised during formalization.",
                                   root, mcp)
                    await dispatch(roster.agents, roster, load_prompt("create/RECHUNKING"),
                                   "Re-chunk the revised .unity/source/SPEC.md into .unity/dag.json, keeping dependencies correct.",
                                   root, mcp)
                    toposort(paths)
                (paths.unity / "finalized.json").write_text(json.dumps({"finalized": True}))
                await run_worktree_phase(roster, paths, mcp, load_prompt("create/FORMALIZING"), "Formalize")
            else:
                await run_worktree_phase(roster, paths, mcp, load_prompt("verify/VERIFYING"), "Verify")
            (paths.unity / "critic.json").write_text(json.dumps({"approved": False, "verdict": "stalled"}))
            await dispatch([roster.primary], roster, load_prompt(f"{pipeline}/CRITIC"),
                           "Review the project. Spot-fix trivial issues; write .unity/CRITIC.md with the remaining "
                           "issues; set .unity/critic.json to {\"approved\": true} only if every target is fully "
                           "proven (no sorry/axiom in scope, builds clean, no cheating), otherwise false.",
                           root, mcp)
            try:
                _c = json.loads((paths.unity / "critic.json").read_text())
            except (OSError, json.JSONDecodeError):
                _c = {}
            approved = bool(_c.get("approved", False))
            verdict = _c.get("verdict", "stalled")
            click.echo(f"critic verdict: {verdict} (approved={approved})")
            if creating:
                finalized = read_finalized(paths)
            i += 1

    await dispatch([roster.primary], roster, load_prompt(f"{pipeline}/RETROSPECTIVE"),
                   "Distill lessons from this run into the library.",
                   root, mcp)
    mark_done(paths, pipeline)
