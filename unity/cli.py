"""Register and run the Unity commands."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

import asyncclick as click
import yaml

from . import __version__, artifacts, autoformalize, bump, formalize, lake, measure, optimize, prove, solve
from .config import (
    UNITY_DIRNAME, Paths, copy_new_file, file_inventory, find_unity_dir, load_paths, load_roster, project_entry,
    require_unity_dir, save_source, source_name,
)
from .core import command as _command_core, spec, trial, validation
from . import orchestrator as reviewed
from .core.spawn import ProviderLimit, budgeted_command
from .forum import web
from .interactive import run_interactive
from .library import (
    ensure_library, library_context, library_dir, library_subagents, removal_plan, restore_library, save_library,
)
from .orchestrator import (
    _preamble, build_mcp, critic_result, dispatch, load_prompt, mark_phase, read_finalized,
    resume_point, review_identity, run_worktree_phase, stop_requested,
    verify_evidence, verify_inputs, verify_properties,
)
from .worktree import complete_worktrees, ensure_git_excludes


_DEFAULT_METRICS = Path(__file__).parent / "defaults" / "metrics"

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
        try:
            copy_new_file(src, dest)
        except FileExistsError:
            pass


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


def _check_init(unity: Path) -> None:
    """Keep the configuration for saved runs. Reject redirected files before any write."""
    for name in (".env", "agents.yaml", "UNITY.md", "forum", "logs", "artifacts", "metrics"):
        path = project_entry(unity, "", name)
        if path.exists() and path.is_dir() != (name in ("forum", "logs", "artifacts", "metrics")):
            raise ValueError(f"Unexpected file type: {path}")
    records = ("state.json", "dag.json", "prove-targets.json", "critic.json", "finalized.json", "verify-input.json",
               "create-input.json", "bump", "bump-origin.json", "stop-requested")
    if (any(os.path.lexists(unity / name) for name in records) or any(unity.glob("*-worktree.json"))
            or any(p.is_symlink() or not p.is_dir() for p in (unity / "forum").rglob("*"))):
        raise ValueError(f"Saved work exists in {unity}. Keep the configuration. "
                         "Use unity <command> --continue or initialize a separate project.")


async def run_init(root: Path) -> None:
    """Prepare .unity/ for the Lean project at `root`, then warm the build."""
    if not _is_lean_project(root):
        raise click.ClickException(
            "not a Lean project (no lakefile.toml/lakefile.lean here) — cd into your project first"
        )

    unity = root / UNITY_DIRNAME
    try:
        _check_init(unity)
        if unity.exists():
            if not click.confirm(f"{unity} exists — overwrite .env, agents.yaml and UNITY.md?", default=False):
                raise click.Abort()
            _check_init(unity)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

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
    lake.new_project(project_name, math=math, version=version)
    project = Path.cwd() / project_name

    lake.ensure_initial_commit(project)
    await run_init(project)


@click.command(name="complete")
async def complete():
    """Remove Unity artifacts from a Lean project."""
    unity = find_unity_dir()
    if unity is None:
        raise click.ClickException("no .unity/ found in this project")
    if not click.confirm(f"Remove {unity} and clean Unity worktrees?", default=False):
        raise click.Abort()
    try:
        kept = complete_worktrees(unity.parent)
        if kept:
            raise click.ClickException(f"Kept {unity}. Inspect the saved work at " + ", ".join(map(str, kept)))
        shutil.rmtree(unity)
    except (OSError, RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Removed {unity} and clean Unity worktrees")


def _source_dir() -> Path:
    d = require_unity_dir() / "source"
    d.mkdir(parents=True, exist_ok=True)
    return d


@click.group(name="source")
def source():
    """Manage source material in .unity/source/."""


@source.command(name="add")
@click.argument("path", type=click.Path(exists=True))
@click.option("--replace", is_flag=True, help="Save the previous entry before replacement.")
async def source_add(path, replace=False):
    """Copy a file or folder into .unity/source/."""
    src = Path(path)
    unity = require_unity_dir()
    try:
        name = source_name(unity, src)
        restore = save_source(unity, name, src, replace=replace)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Added {unity / 'source' / name}")
    if restore:
        click.echo(f"To restore the previous entry, run {restore}")


@source.command(name="remove")
@click.argument("name")
async def source_remove(name):
    """Remove a file or folder from .unity/source/."""
    try:
        target = project_entry(require_unity_dir(), "source", name)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if not target.exists():
        raise click.ClickException(f"{target} not found in .unity/source/")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    click.echo(f"Removed {target}")


@source.command(name="list")
async def source_list():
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
async def source_help(ctx):
    """Show help for the source subcommands."""
    click.echo(ctx.parent.get_help())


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
    ctx = click.get_current_context(silent=True)
    if (continue_ and ctx and not trial.planned()
            and ctx.get_parameter_source("targets") == click.core.ParameterSource.DEFAULT):
        targets = None
    await _run("verify", continue_, targets)


class _ReviewExit(click.ClickException):
    """Keep the terminal result separate from the phase for continuation."""

    def __init__(self, outcome, message):
        super().__init__(message)
        self.outcome = outcome


async def _run(pipeline, continue_, targets=None):
    """Save the result of Create or Verify. Keep the phase for incomplete work."""
    record = require_unity_dir() / f"{pipeline}-result.json"
    record.unlink(missing_ok=True)
    outcome = "failed"
    try:
        await _run_reviewed(pipeline, continue_, targets)
        outcome = "accepted"
    except _ReviewExit as exc:
        outcome = exc.outcome
        raise click.ClickException(exc.message) from exc
    except ProviderLimit:
        outcome = "blocked"
        raise
    except (asyncio.CancelledError, KeyboardInterrupt, click.Abort):
        outcome = "stopped"
        raise
    except (OSError, ValueError) as exc:
        if isinstance(exc, FileNotFoundError) and exc.filename in ("lake", "git"):
            outcome = "blocked"
        raise click.ClickException(str(exc)) from exc
    finally:
        artifacts._atomic_write(record, json.dumps({"command": pipeline, "outcome": outcome}).encode())
        measure.record_terminal(pipeline, outcome)
        if outcome == "accepted":
            (record.parent / f"{pipeline}-transition.json").unlink(missing_ok=True)


def _requirements(paths, creating, targets):
    """Keep a copy of the original instructions and identify each supplied file."""
    goal = spec.scope_bytes(paths)
    if creating:
        files = file_inventory(paths.unity / "source")
        files.pop("SPEC.md", None)
        inputs = {"files": files, "goal": spec.digest(goal.decode())}
    else:
        inputs = verify_inputs(paths, targets)
    return {"inputs": inputs, "requirements": goal.decode()}


def _planning_files(paths):
    """Identify the two shared planning files before an agent starts."""
    return {name: validation._read(paths.unity / name) if os.path.lexists(paths.unity / name) else None
            for name in ("source/SPEC.md", "dag.json")}


async def _proposals(paths, roster, mcp, prompt, task, output, run_phase):
    """Give each contributor a separate copy. Give the primary agent all proposals."""
    others = [agent for agent in roster.agents if agent.name != roster.primary.name]
    if not others:
        return []
    with tempfile.TemporaryDirectory(dir=paths.unity, prefix="proposals-") as folder:
        roots = {}
        for index, agent in enumerate(others):
            root = roots[agent.name] = Path(folder) / str(index)
            local = root / ".unity"
            local.mkdir(parents=True)
            for name in ("UNITY.md", "CRITIC.md", "dag.json", "verify-input.json", "create-input.json"):
                source = paths.unity / name
                if source.is_file():
                    (local / name).write_bytes(validation._read(source))
            source = paths.unity / "source"
            if source.is_dir():
                shutil.copytree(source, local / "source", symlinks=True)
            else:
                (local / "source").mkdir()
        await run_phase(dispatch, others, roster, prompt + "\nUse only the private copy in this directory. "
                        "Write your proposal there. Only the primary publishes the shared file.",
                        task, roots, mcp)
        proposals = []
        for agent in others:
            path = roots[agent.name] / ".unity" / output
            if os.path.lexists(path):
                proposals.append({"agent": agent.name, "proposal": validation._read(path).decode()})
        return proposals


async def _run_reviewed(pipeline, continue_, targets):
    """Run the selected phases and ask the primary agent to review each result."""
    creating = pipeline == "create"
    paths = load_paths()
    (paths.unity / "stop-requested").unlink(missing_ok=True)  # stale safe-stop flag
    roster = load_roster(paths.agents_yaml)
    mcp = build_mcp(paths)
    transition = paths.unity / f"{pipeline}-transition.json"
    for command in ("create", "verify"):
        if (command != pipeline or not continue_) and os.path.lexists(paths.unity / f"{command}-transition.json"):
            raise ValueError(f"Continue the interrupted {command} publication before starting a new run.")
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
    receipt = paths.unity / f"{pipeline}-approval.json"
    scope = paths.unity / f"{pipeline}-input.json"
    diagnostics = paths.unity / "verify-diagnostics.json"
    if continue_ and (scope.exists() or resume or transition.exists()):
        saved = validation._record(scope)
        if not isinstance(saved.get("inputs"), dict) or "requirements" not in saved:
            raise ValueError(f"{pipeline} requires the original requirements. Start a fresh run.")
        if not creating and targets is None:
            targets = saved["inputs"].get("targets")
    else:
        targets = targets or "All"
        saved = _requirements(paths, creating, targets)
        artifacts._atomic_write(scope, json.dumps(saved).encode())

    publication = None
    if continue_ and os.path.lexists(transition):
        if any(saved.get(k) != v for k, v in _requirements(paths, creating, targets).items()):
            raise ValueError("The original requirements changed during publication.")
        publication = reviewed.recover_review(paths, pipeline)
        resume = "retrospective" if publication == "done" else publication
        saved = validation._record(scope)

    if not creating and not _do("semiformalization") and not saved.get("properties"):
        raise ValueError("Verify requires the original property list. Start a fresh run.")

    def _approved(record):
        return record.get("approved") is True and record.get("verdict") == ("created" if creating else "verified")

    # A stop can leave the primary's revision incomplete. It must be published again.
    revising = creating and resume in ("creation", "recreation")

    def _check_inputs():
        if (validation._record(scope) != saved or any(saved.get(k) != v
                for k, v in _requirements(paths, creating, targets).items())):
            raise ValueError(f"{pipeline.title()} sources, goals or targets changed during the run")
        if creating and "specification" in saved and not revising:
            if _planning_files(paths)["source/SPEC.md"] != saved["specification"].encode():
                raise ValueError("The published Create specification changed")

    _check_inputs()
    if resume != "retrospective":
        receipt.unlink(missing_ok=True)
        if not creating:
            diagnostics.unlink(missing_ok=True)

    def _check_stop():
        if stop_requested(root):
            raise _ReviewExit("stopped", f"{pipeline} stopped before completion")

    async def _run_phase(operation, *args, publish=None):
        """Keep the phase if an agent fails or the user stops the run."""
        nonlocal revising
        _check_stop()
        before = _planning_files(paths)
        results = await operation(*args)
        _check_stop()
        for result in results or ():
            if isinstance(result, (ProviderLimit, asyncio.CancelledError, KeyboardInterrupt, click.Abort)):
                raise result
            if isinstance(result, BaseException):
                raise click.ClickException(f"{pipeline} worker failed: {result}") from result
        after = _planning_files(paths)
        if any(before[k] != after[k] for k in before if k != publish):
            if not creating and saved.get("properties"):
                verify_properties(paths, saved["inputs"]["files"], saved["properties"], targets=targets)
            raise ValueError("Only the primary agent can publish changes to the plan")
        if publish == "source/SPEC.md":
            text = validation._read(paths.unity / publish).decode()
            if not text.strip():
                raise ValueError("Create requires a specification")
            revising = False
            saved["specification"] = text
            phase = validation._record(paths.unity / "state.json")["phase"]
            next_phase = "rechunking" if phase == "recreation" else "chunking"
            reviewed._publish_review(paths, pipeline, next_phase, {scope.name: json.dumps(saved)})
        _check_inputs()

    async def _plan(phase, task, *, specification=False):
        """Collect independent proposals and let the primary publish one plan."""
        prompt = load_prompt(f"{pipeline}/{phase.upper()}")
        output = "source/SPEC.md" if specification else "dag.json"
        proposals = await _proposals(paths, roster, mcp, prompt, task, output, _run_phase)
        if proposals:
            task += "\nReview the independent proposals. Publish the result in the shared file.\n" + json.dumps(
                proposals, ensure_ascii=False)
        await _run_phase(dispatch, [roster.primary], roster, prompt, task, root, mcp, publish=output)
        if specification:
            return
        graph = validation._record(paths.unity / "dag.json")
        graph["layers"] = reviewed.graph_layers(graph)
        record = reviewed.graph_record(paths, pipeline, graph, fresh=phase != "rechunking")
        changes = {"dag.json": json.dumps(graph, indent=2),
                   f"{pipeline}-graph.json": validation._encode(record).decode()}
        if creating:
            changes["finalized.json"] = json.dumps({"finalized": True})
        else:
            saved["properties"] = verify_properties(paths, saved["inputs"]["files"], saved.get("properties"),
                                                    targets=targets)
            changes[scope.name] = json.dumps(saved)
        reviewed._publish_review(paths, pipeline, "formalizing" if creating else "exploration", changes)

    if resume is None:
        if continue_:
            await _run_phase(dispatch, [roster.primary], roster, load_prompt(f"{pipeline}/PREPARATION"),
                           "Analyze the current project state and latest logs; update .unity/UNITY.md with context for continuing.",
                           root, mcp)
        else:
            # Fresh run: bootstrap LeanArchitect (version-guarded; skips cleanly when no
            # toolchain-matching release exists or the dependency breaks the build).
            mark_phase(pipeline, "architect")
            await _run_phase(dispatch, [roster.primary], roster, load_prompt("ARCHITECT"),
                           "Fresh-run bootstrap: add LeanArchitect as a project dependency pinned to the "
                           "ref matching lean-toolchain, verify with lake build (revert + skip on any "
                           "breakage), so later phases can annotate declarations with @[blueprint].",
                           root, mcp)

    if creating:
        if _do("exploration"):
            await _run_phase(dispatch, roster.agents, roster, load_prompt("create/EXPLORATION"),
                           "Research the library described in .unity/UNITY.md — its domain, relevant existing Mathlib "
                           "APIs, prior art, and design/formalization strategies — to inform the specification and build.",
                           root, mcp)

        if _do("creation"):
            await _plan("creation", "Write the full specification in .unity/source/SPEC.md.", specification=True)
        if _do("chunking"):
            await _plan("chunking", "Write the tasks for .unity/source/SPEC.md in .unity/dag.json.")
    else:
        if _do("semiformalization"):
            await _plan("semiformalization", f"Model the sources and verification goals for {targets}. "
                        "Write the operations, properties and prerequisites in .unity/dag.json.")

        if _do("exploration"):
            await _run_phase(dispatch, roster.agents, roster, load_prompt("verify/EXPLORATION"),
                           "Resolve external dependencies and gather helper material (relevant Lean/Mathlib libraries, "
                           "semantics models, prior verifications) for the chunks.",
                           root, mcp)

    if resume != "retrospective":
        i = 0
        approved = False   # formalization accepted [critic.json]
        if creating:
            finalized = resume not in ("recreation", "rechunking") and (
                resume not in ("formalizing", "critic") or read_finalized(paths))
        while (not approved) and (i < max_attempts) and not stop_requested(root):
            if creating:
                if not finalized:
                    if publication != "rechunking" or i:
                        await _plan("recreation", "Revise .unity/source/SPEC.md to address the reported issues.",
                                    specification=True)
                    await _plan("rechunking", "Update .unity/dag.json for the revised specification.")
                artifacts._atomic_write(paths.unity / "finalized.json", json.dumps({"finalized": True}).encode())
                await _run_phase(run_worktree_phase, roster, paths, mcp, load_prompt("create/FORMALIZING"), "Formalize")
            else:
                await _run_phase(run_worktree_phase, roster, paths, mcp, load_prompt("verify/VERIFYING"), "Verify")
            reviewed.graph_progress(paths, pipeline)
            artifacts._atomic_write(paths.unity / "critic.json", json.dumps(
                {"approved": False, "verdict": "stalled"}).encode())
            await _run_phase(dispatch, [roster.primary], roster, load_prompt(f"{pipeline}/CRITIC"),
                           "Review the project. Write remaining issues to .unity/CRITIC.md. "
                           "Write the decision and all required evidence to .unity/critic.json. "
                           "Approve only when every target meets the critic instructions.",
                           root, mcp)
            decision = critic_result(paths)
            verdict = decision.get("verdict", "stalled")
            approved = _approved(decision)
            if decision.get("approved") is True and not approved:
                raise ValueError(f"{pipeline} approval conflicts with the critic verdict")
            if decision.get("approved") is False and verdict == "rejected":
                raise _ReviewExit("rejected", f"{pipeline} rejected by the critic")
            if creating:
                finalized = read_finalized(paths)
                approved = approved and finalized
            click.echo(f"critic verdict: {verdict} (approved={approved})")
            i += 1

    _check_stop()
    if resume == "retrospective":
        decision = critic_result(paths)
        approved = _approved(decision) and (not creating or read_finalized(paths))
    if not approved:
        raise _ReviewExit("exhausted", f"{pipeline} ended without critic approval")

    with trial.observe("verification"):
        reviewed.graph_progress(paths, pipeline, require_dependencies=True)
        revision = reviewed._graph_head(paths, {})
        identity = review_identity(paths, pipeline, decision)
        if resume == "retrospective":
            previous = validation._record(receipt)
            if previous.get("identity") != identity:
                raise ValueError("The original review no longer matches this project")
        with trial.observe("build"):
            lake.build(root)
        report = {"identity": identity}
        if not creating:
            properties = verify_properties(paths, saved["inputs"]["files"], saved["properties"], targets=targets)
            evidence = verify_evidence(root, properties, decision, levels=report.setdefault("levels", {}))
            report.update(inputs=saved["inputs"], properties=properties, correspondence=evidence)
            artifacts._atomic_write(diagnostics, json.dumps(report, indent=2).encode())
            reviewed.require_verify_levels(evidence, report["levels"])
        _check_inputs()
        _check_stop()
        history = report["history"] = reviewed.completed_graph(paths, pipeline)
        if resume == "retrospective" and previous.get("history") != history:
            raise ValueError("The original review no longer matches the merged tasks.")
        if (review_identity(paths, pipeline, critic_result(paths)) != identity
                or revision != (history["branch"], history["head"])):
            raise ValueError("The project changed during the final checks")
    report_bytes = json.dumps(report, indent=2).encode()
    if publication != "done":
        reviewed._publish_review(paths, pipeline, "retrospective", {receipt.name: report_bytes.decode()})
        await _run_phase(dispatch, [roster.primary], roster, load_prompt(f"{pipeline}/RETROSPECTIVE"),
                         "Distill lessons from this run into the library.", root, mcp)
    if (validation._read(receipt) != report_bytes or review_identity(paths, pipeline, critic_result(paths)) != identity
            or reviewed.completed_graph(paths, pipeline) != history):
        raise ValueError("The project changed during the retrospective")
    if not creating:
        for key, entry in evidence.items():
            record = report["levels"][key]
            click.echo(f"{key}  {entry['kind']}  (critic review)  {record['level'] or ''}  {record['scope']}")
        click.echo("The critic assesses the semantics. Unity did not execute the supplied program.")
        click.echo(f"Verify evidence in {receipt}")
    if publication == "done":
        if reviewed.recover_review(paths, pipeline, checked=True) != "done":
            raise ValueError("The completion record is missing.")
    else:
        reviewed._publish_review(paths, pipeline, "done", {})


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


def _verification_versions():
    """List the formats and inspection policies that this installation uses."""
    def policy(contract):
        try:
            return contract.policy_hash()
        except OSError:
            return None

    return {
        "evidence": 1, "source_contracts": [2, 3], "fingerprints": [1, 2],
        "prove_state": prove.prove_state.SCHEMA_VERSION, "solve_state": solve.solve_state.SCHEMA_VERSION,
        "formalize_state": formalize.formalize_state.SCHEMA_VERSION,
        "autoformalize_state": autoformalize.autoformalize_state.SCHEMA_VERSION,
        "bump": bump.bump_tasks.SCHEMA, "optimize": optimize.optimize_tasks.SCHEMA,
        "policies": {name: policy(contract) for name, contract in (
            ("autoformalize", autoformalize.autoformalize_contract), ("formalize", formalize.formalize_contract),
            ("solve", solve.solve_contract), ("bump", bump.bump_contract))},
    }


def _version_record():
    """Report the code identity even if the installation has no Git directory."""
    from .measure import _implementation

    identity = _implementation()
    release = __version__
    try:
        dist = metadata.distribution("unity")
        if Path(dist.locate_file("unity")).resolve() == Path(__file__).parent.resolve():
            release = dist.version or release
            if not identity["revision"]:
                direct = json.loads(dist.read_text("direct_url.json") or "{}")
                revision = direct.get("vcs_info", {}).get("commit_id")
                if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
                    identity["revision"] = revision
    except (metadata.PackageNotFoundError, OSError, ValueError, AttributeError, TypeError):
        pass
    return dict(version=release, **identity, verification=_verification_versions())


def _toolchain_status(root):
    """Check local Lean and Lake versions without asking Elan to install a toolchain."""
    result = {"requested": None, "status": "unknown"}
    try:
        requested = bump.bump_dependencies.normalize_version((root / "lean-toolchain").read_text().strip())
        result["requested"] = requested
        selected = os.getenv("ELAN_TOOLCHAIN") or requested
        selected = bump.bump_dependencies.normalize_version(selected)
        result["selected"] = selected
        if selected != requested:
            result["status"] = "override differs from project"
        for tool in ("lean", "lake"):
            path = bump.bump_setup._actual_executable(tool, selected)
            if path.is_relative_to(root.resolve()):
                return result
            check = subprocess.run([str(path), "--version"], cwd=path.parent, capture_output=True,
                                   text=True, timeout=5, check=True)
            result[tool] = check.stdout.strip()[:300]
        release = requested.split(":")[-1]
        if selected == requested and release.startswith("v"):
            exact = rf"(?<![\w.]){re.escape(release[1:])}(?![\w.-])"
            result["status"] = ("match" if all(re.search(exact, result[t]) for t in ("lean", "lake"))
                                else "version mismatch")
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return result


def _diagnostics(paths):
    """Check local tools and project records. Do not send requests to providers."""
    from .core import validation

    root = paths.project_root
    issues = []
    agents = []
    try:
        for agent in load_roster(paths.agents_yaml, use_learned_strength=False).agents:
            if not isinstance(agent.model, str) or not agent.model.strip():
                raise ValueError("Use a model name in agents.yaml.")
            agents.append(dict(name=agent.name, model=agent.model, backend=agent.backend,
                               primary=agent.is_primary, custom_endpoint=bool(agent.base_url),
                               interactive=agent.backend in {"claude_code", "codex"}))
    except (OSError, ValueError, TypeError, AttributeError, OverflowError, yaml.YAMLError):
        agents.clear()
        issues.append("Check agents.yaml and its environment variables.")
    if not _is_lean_project(root):
        issues.append("The Lake project file is missing.")
    for name in ("state.json", "dag.json", "prove-targets.json", "critic.json", "finalized.json"):
        file = paths.unity / name
        if file.exists() or file.is_symlink():
            try:
                validation._record(file)
            except (ValueError, OSError):
                issues.append(f"Check {name}. Unity could not read a JSON object.")
    try:
        listing = subprocess.run(["git", "worktree", "list", "--porcelain", "-z"], cwd=root,
                                 text=True, capture_output=True, check=True, timeout=5).stdout
        registered = {Path(field[9:]) for field in listing.split("\0") if field.startswith("worktree ")}
        workers = root / ".worktrees"
        if root not in registered:
            issues.append("The project root has no matching Git worktree.")
        if workers.is_symlink():
            issues.append("The worktree directory is a symbolic link.")
        else:
            actual = set(workers.iterdir()) if workers.exists() else set()
            for path in sorted(actual ^ {p for p in registered if p.parent == workers}):
                issues.append(f"Check the Git registration and files for {path.name}.")
    except (OSError, ValueError, subprocess.SubprocessError):
        issues.append("Unity could not check the Git worktrees.")
    tools = {name: bool(shutil.which(name)) for name in ("git", "elan", "lean", "lake", "uv", "uvx",
                                                          "lean-lsp-mcp", "claude", "codex", "agy")}
    inspectors = {p.name: p.is_file() for p in (Path(__file__).parent / name for name in
                  ("prove_contract.lean", "source_contract.lean", "project_contract.lean", "blueprint_extract.lean"))}
    return dict(unity=_version_record(), agents=agents, providers_contacted=False, tools=tools,
                inspectors=inspectors, toolchain=_toolchain_status(root), workspace_issues=issues)


@click.command(name="doctor")
@click.option("--check-only", is_flag=True, help="Show local checks without starting an agent.")
async def doctor(check_only):
    """Check the local configuration and start the primary agent for diagnosis."""
    click.echo(json.dumps(_diagnostics(load_paths()), indent=2))
    if check_only:
        return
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
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            code = subprocess.run(list(command), cwd=paths.project_root, stdout=stdout, stderr=stderr,
                                  check=False).returncode
        except OSError as exc:
            stderr.write(f"could not execute command: {exc.strerror or type(exc).__name__}".encode())
            code = 127
        output = artifacts.compact_capture(paths.artifacts, stdout, stderr, code)
    if output:
        click.echo(artifacts.format_compacted(output, exit_code=code))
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
    try:
        path = project_entry(require_unity_dir(), "metrics", f"{name.lower()}.md")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    path.parent.mkdir(exist_ok=True)
    return path


@click.group(name="metric")
def metric():
    """Manage optimization metrics in .unity/metrics/ (for `unity optimize`)."""


@metric.command(name="add")
@click.argument("name")
async def metric_add(name):
    """Create a new metric interactively at .unity/metrics/<name>.md."""
    path = _metric_path(name)
    if path.exists():
        raise click.ClickException(f"metric '{name}' already exists — use `unity metric modify {name}`")
    prompt = await click.prompt("Prompt (what to optimize for, how to judge an improvement)")
    examples = await click.prompt("Examples (optional)", default="")
    score = await click.prompt("Score function — a file in .unity/metrics/ (optional)", default="")
    metric_fn = await click.prompt("Metric function — a file in .unity/metrics/ (optional)", default="")
    content = _TEMPLATE.format(
        name=name,
        prompt=prompt,
        examples=examples or "(none)",
        score=score or "(none)",
        metric=metric_fn or "(none)",
    )
    try:
        with _metric_path(name).open("x") as dest:
            dest.write(content)
    except OSError as exc:
        raise click.ClickException(str(exc)) from exc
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
        _metric_path(name).write_text(edited)
        click.echo(f"Updated {path}")


@metric.command(name="remove")
@click.argument("name")
async def metric_remove(name):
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
    if src.name.casefold() == ".active":
        raise click.ClickException("Unity reserves .active for the metric selection.")
    try:
        unity = require_unity_dir()
        if any(src.resolve().is_relative_to(unity / area) for area in ("source", "source-backups")):
            raise ValueError("Keep the project source and recovery copies in place.")
        dest = project_entry(unity, "metrics", src.name)
        dest.parent.mkdir(exist_ok=True)
        copy_new_file(src, dest)
        src.unlink()
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Moved {dest}")


@metric.command(name="list")
async def metric_list():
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
async def metric_help(ctx):
    """Show help for the metric subcommands."""
    click.echo(ctx.parent.get_help())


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
    click.echo("""
Acceptance and limits
  prove          Lean checks the selected targets and protected definitions. Check the target list.
  bump           Target builds and migration review must pass. Check downstream projects separately.
  autoformalize  Unity checks source coverage, reviewed statements and proofs. Check unlabeled claims.
  formalize      Unity also checks the project baseline. Review the scope of protected declarations.
  solve          Unity checks the accepted paper and Lean result. Informal review can miss errors.
  optimize       Unity checks the selected metric and the final result. Other metrics can get worse.
  create         The build and primary review must pass. Test downstream uses separately.
  verify         Check the evidence level for each property. A build alone cannot verify an executable.

Recovery
  Use the same command with --continue in the original project. Keep the saved inputs.
  For prove, inspect refs/unity/recovery/ and .unity/prove-workspaces/.
  For bump and optimize, inspect the saved task and build reports before a retry.
  For solve, formalize and autoformalize, check the source and review records.
  For create and verify, check the primary agent's merge and the saved review.
  If recovery stops, keep the files. Run unity doctor --check-only before cleanup.
  Use unity reset --restore ID to recover saved library entries.""")


@click.command(name="version")
@click.option("--json", "as_json", is_flag=True, help="Print the version and verification data as JSON.")
async def version(as_json):
    """Show the Unity version, revision and verification formats."""
    record = _version_record()
    if as_json:
        click.echo(json.dumps(record, sort_keys=True))
        return
    click.echo(record["version"])
    click.echo(f"Git revision  {record['revision'] or 'unknown'}")
    click.echo(f"Implementation SHA-256  {record['files_sha256'] or 'unknown'}")
    click.echo("Verification formats and policy hashes")
    click.echo(json.dumps(record["verification"], indent=2))


@click.command(name="update")
async def update():
    """Fetch the latest version of Unity and update."""
    before = _version_record()
    try:
        if subprocess.run(["uv", "tool", "upgrade", "unity"]).returncode != 0:
            raise click.ClickException("update failed")
    except OSError as exc:
        raise click.ClickException("Cannot start uv. Check the uv installation and PATH.") from exc
    # Read the installed package in a new interpreter. The current modules are still in memory.
    try:
        result = subprocess.run([sys.executable, "-I", "-c",
                                 "import json; from unity.cli import _version_record; print(json.dumps(_version_record()))"],
                                text=True, capture_output=True, check=True, timeout=30)
        after = json.loads(result.stdout)
        for record in (before, after):
            policies = record["verification"]["policies"]
            if (not record["files_sha256"] or not isinstance(policies, dict) or not policies
                    or not all(policies.values())):
                raise ValueError("Missing verification data")
        changed = [key for key in ("files_sha256", "verification")
                   if after[key] != before[key]]
        click.echo(f"Unity {before['version']} -> {after['version']}")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        click.echo("Update finished. Compatibility is unknown. Run unity version and check saved results again.")
        return
    if changed:
        click.echo(f"Changed verification inputs ({', '.join(changed)}). Check saved verification records again.")
    else:
        click.echo("The implementation and verification formats are unchanged.")


@click.command(name="uninstall")
async def uninstall():
    """Uninstall Unity."""
    click.echo("The uninstall keeps project files, .unity directories, .worktrees, "
               "the learned library and its backups under ~/.unity/.")
    if not click.confirm("Uninstall unity (uv tool uninstall unity)?", default=False):
        raise click.Abort()
    try:
        if subprocess.run(["uv", "tool", "uninstall", "unity"]).returncode != 0:
            raise click.ClickException("uninstall failed")
    except OSError as exc:
        raise click.ClickException("Cannot start uv. Check the uv installation and PATH.") from exc


def _clean_library(*, full=False, restore=None):
    """Show the complete removal list. Check a recovery copy before removal."""
    lib = library_dir()
    try:
        if restore is not None:
            restore_library(lib, restore)
            click.echo(f"Restored {lib} from {restore}. The backup remains available.")
            return
        plan = removal_plan(lib, full)
        if plan:
            click.echo(f"Entries to remove from {lib}")
            for name in plan:
                click.echo(f"  {name}")
            if not click.confirm("Save a recovery copy and remove these entries?", default=False):
                raise click.Abort()
            if removal_plan(lib, full) != plan:
                raise ValueError("The removal list changed. Check the list again.")
            backup = save_library(lib, plan)
            click.echo(f"Saved {backup}. To restore the entries, run unity reset --restore {backup.name}")
            if removal_plan(lib, full) != plan:
                raise ValueError("The library changed. Check the list again.")
            for name, digest in reversed(plan.items()):
                path = lib / name
                if digest:
                    path.unlink()
                else:
                    path.rmdir()
        ensure_library()
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Library reset: {lib}" if full else f"Cleaned {len(plan)} entr{'y' if len(plan) == 1 else 'ies'} from {lib}")


@click.command(name="reset")
@click.option("--restore", metavar="ID", help="Restore the backup from clean or reset. Keep other entries.")
async def reset(restore=None):
    """Reset the learned library or restore entries from a recovery copy."""
    _clean_library(full=True, restore=restore)


@click.command(name="clean")
async def clean():
    """Remove unused Unity subagents and skills (empty or malformed library entries)."""
    _clean_library()


def _solve_shared_paths(paths) -> tuple[Path, Path]:
    """Return solve's shared forum and main root, resolving worktree links."""
    shared_unity = paths.unity.resolve()
    return shared_unity / "forum", shared_unity.parent


async def _call_solve_stdio(paths, server, spec, tool, kwargs):
    """Call the MCP server through standard input and output."""
    return await _command_core.call_stdio(paths, server, spec, tool, kwargs)


def _autoformalize_shared_paths(paths) -> tuple[Path, Path]:
    """Resolve autoformalize's own forum from main or a linked agent worktree."""
    shared_unity = paths.unity.resolve()
    return shared_unity / "forum" / "autoformalize", shared_unity.parent


def _formalize_shared_paths(paths) -> tuple[Path, Path]:
    shared_unity = paths.unity.resolve()
    return shared_unity / "forum" / "formalize", shared_unity.parent


def _bump_shared_paths(paths) -> tuple[Path, Path]:
    """Resolve Bump's own forum from main or a linked agent worktree."""
    shared_unity = paths.unity.resolve()
    pointer = shared_unity / "bump" / "active.json"
    if pointer.exists():
        try:
            active = json.loads(pointer.read_text())
            source = shared_unity.parent
            run_id = active["run_id"]
            if not isinstance(run_id, str) or not re.fullmatch(r"bump-[0-9a-f]{12}", run_id):
                raise ValueError("invalid Bump workspace identity")
            target = source / ".unity" / "bump" / run_id / "target"
            if (active.get("project_root") != str(source)
                    or active.get("source_root", str(source)) != str(source)
                    or active.get("target_path") != str(target)
                    or target.resolve() != target or (target / ".unity").is_symlink()):
                raise ValueError("Bump pointer does not name its owned target")
            origin = json.loads((target / ".unity" / "bump-origin.json").read_text())
            if any(origin.get(key) != value for key, value in (
                    ("project_root", str(source)), ("run_id", run_id), ("target_path", str(target)))):
                raise ValueError("Bump origin does not match its active pointer")
            shared_unity = target / ".unity"
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Bump pointer or origin is incomplete") from exc
    return shared_unity / "forum" / "bump", shared_unity.parent


async def _call_autoformalize_stdio(paths, server, spec, tool, kwargs):
    """Call the MCP server through standard input and output."""
    return await _command_core.call_stdio(paths, server, spec, tool, kwargs)


def _tool_profile(command, state):
    """Select the Forum server, shared paths and tool profile for an active command."""
    if command == "bump":
        from .forum import bump_server as service
        shared_paths = _bump_shared_paths
    elif command == "formalize":
        from .forum import formalize_server as service
        shared_paths = _formalize_shared_paths
    elif command == "autoformalize":
        from .forum import autoformalize_server as service
        shared_paths = _autoformalize_shared_paths
    else:
        from .forum import solve_server as service
        shared_paths = _solve_shared_paths

    default = "solving" if command == "solve" else "chunking"
    phases = service.PROFILES
    if command == "solve":
        phases = {"solving", "solution_review", "chunking", "formalizing", "critic", "retrospective"}
    elif command == "autoformalize":
        phases = {"chunking", "formalizing", "critic", "retrospective"}
    override = os.getenv(f"UNITY_{command.upper()}_PROFILE", "").strip()
    if override and override not in service.PROFILES:
        raise click.ClickException(f"unknown {command} tool profile '{override}'")
    phase = state.get("phase", default)
    profile = phase if phase in phases else default
    return service, shared_paths, override or profile


@click.command(name="mcp")
@click.argument("server")
@click.argument("tool")
@click.argument("args", required=False)
@click.option("--args-file", type=click.File("r", encoding="utf-8"),
              help="Read the JSON argument object from a UTF-8 file, or - for stdin.")
async def mcp(server, tool, args, args_file):
    """Call TOOL on MCP SERVER with JSON ARGS (e.g. unity mcp unity-forum forum_stats '{}')."""
    if args is not None and args_file is not None:
        raise click.UsageError("Pass either positional JSON args or --args-file, not both.")
    try:
        if args_file is not None:
            kwargs = json.load(args_file)
        else:
            # Preserve the original positional interface, including empty args.
            kwargs = json.loads(args) if args is not None and args.strip() else {}
    except json.JSONDecodeError as e:
        raise click.ClickException(f"args must be a JSON object: {e}")
    except (OSError, UnicodeError) as e:
        raise click.ClickException(f"cannot read JSON args: {e}")
    if not isinstance(kwargs, dict):
        raise click.ClickException("args must be a JSON object")

    from .config import load_paths
    from .orchestrator import build_mcp, build_solve_mcp
    from fastmcp import Client

    paths = load_paths()
    try:
        run_state = json.loads((paths.unity / "state.json").read_text())
    except (OSError, json.JSONDecodeError):
        run_state = {}
    if run_state.get("command") == "bump":
        from .config import Paths
        _, shared_root = _bump_shared_paths(paths)
        if shared_root != paths.unity.resolve().parent:
            paths = Paths.from_unity_dir(shared_root / ".unity")
            try:
                target_state = json.loads((paths.unity / "state.json").read_text())
            except (OSError, json.JSONDecodeError):
                pass
            else:
                if target_state.get("command") != "bump":
                    raise click.ClickException("owned Bump target has an incompatible command state")
                run_state = target_state
    active = run_state.get("command") if run_state.get("phase") != "done" else None
    # Only Bump and Formalize check the override before they check the saved phase.
    if active not in ("bump", "formalize"):
        hash(run_state.get("phase"))
    active_prove = active == "prove"
    structured = active in ("bump", "formalize", "autoformalize", "solve")
    client = None
    diagnostic_note = ""
    if structured:
        service, shared_paths, profile = _tool_profile(active, run_state)

    if server in ("unity-forum", "forum") and structured:
        shared_forum, shared_root = shared_paths(paths)
        service.configure(shared_forum, shared_root, profile)
        client = Client(service.build_server(profile))
    elif server in ("unity-forum", "forum"):
        from .forum import server as fsrv
        fsrv.FORUM_DIR = paths.forum
        fsrv.PROJECT_ROOT = paths.unity.resolve().parent
        fsrv.ICRL_ENABLED = not active_prove
        client = Client(fsrv.prove_server() if active_prove or os.getenv("UNITY_PROVE_CONDITION") else fsrv.mcp)
    else:
        if not structured:
            specs = build_mcp(paths)
        elif active == "solve" and profile not in {
            "chunking", "formalizing", "critic", "source_repair", "representation_review",
        }:
            specs = build_solve_mcp(paths, profile)
        else:
            from dataclasses import replace
            if active == "bump":
                build = bump.bump_orchestrator.build_bump_mcp
            elif active == "formalize":
                build = formalize.formalize_orchestrator.build_formalize_mcp
            elif active == "autoformalize":
                build = autoformalize.autoformalize_orchestrator.build_autoformalize_mcp
            else:
                build = solve.solve_formal_orchestrator.build_solve_formal_mcp
            shared_forum, shared_root = shared_paths(paths)
            shared = (replace(paths, forum=shared_forum) if active == "autoformalize" else
                      replace(paths, forum=shared_forum, project_root=shared_root))
            specs = build(shared, profile)
        if active_prove:
            from .prove import prove_mcp
            # .unity may link to shared main; project_root retains the caller's checkout.
            specs = prove_mcp.for_checkout(specs, paths.project_root)
        if server not in specs:
            raise click.ClickException(f"unknown server '{server}' (available: {', '.join(specs)})")
        spec = specs[server]
        if structured and spec.get("command"):
            call = _call_autoformalize_stdio if active == "autoformalize" else _call_solve_stdio
            res, diagnostic_note = await call(paths, server, spec, tool, kwargs)
        else:
            client = Client({"mcpServers": {server: spec}})

    if client is not None:
        async with client as c:
            res = await c.call_tool(tool, kwargs)
    rendered = []
    for block in getattr(res, "content", None) or []:
        text = getattr(block, "text", None)
        rendered.append(text if text is not None else str(block))
    output = "\n".join(rendered)
    bounded_artifact_read = server in ("unity-forum", "forum") and tool in {
        "artifact_read", "artifact_snapshot_file",
    }
    if (active_prove or structured) and output and not bounded_artifact_read:
        from . import artifacts
        compacted = artifacts.compact_text(
            paths.artifacts,
            output,
            kind="mcp_output",
            producer=os.getenv("UNITY_AGENT_NAME", ""),
            source=f"{server}.{tool}",
        )
        print(artifacts.format_compacted(compacted))
    elif output:
        print(output)
    if diagnostic_note:
        print(diagnostic_note, flush=True)


_COMMANDS = (
    new, init, autoformalize.command, formalize.command, prove.command,
    optimize.command, create, solve.command, verify, bump.command,
    serve, update, doctor, help, agent,
    version, reset, clean, complete,
    uninstall, source, metric, mcp, capture,
)


@click.group(context_settings={"max_content_width": 120})
def cli():
    """Unity — multi-agent autoformalization for Lean 4."""


for _command in _COMMANDS:
    if any(param.name == "continue_" for param in _command.params):
        _command.callback = budgeted_command(_command.name, _command.callback)
    cli.add_command(_command)


def main():
    try:
        cli(_anyio_backend="asyncio")
    except KeyboardInterrupt:
        raise SystemExit(130) from None
