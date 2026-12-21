"""Assign agents to each phase and record the progress of the run."""

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from rich.console import Console

from .spawn import FailedTurn, ProviderLimit, solve_mcp_with_runtime_env, spawn
from . import worktree, library
from .core import spec

_console = Console()
_PROMPTS = Path(__file__).parent / "prompts"


def mark_phase(command: str, phase: str) -> None:
    """Record the running phase (.unity/state.json, for the web navbar) and print a
    timestamped delimiter banner (lands in the web run log)."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    _console.print(f"\n[bold]════════ {stamp} · {command} · {phase} ════════[/bold]")
    try:
        from .config import find_unity_dir
        u = find_unity_dir(Path.cwd())
        if u is not None:
            (u / "state.json").write_text(json.dumps(
                {"command": command, "phase": phase, "ts": time.time()}))
    except OSError:
        pass


def resume_point(paths, command: str, continue_: bool) -> str | None:
    """Where to resume when --continue picks up a run that died mid-command: the phase
    that was live when it died (phases before it completed; it reruns). Fresh runs
    clear any stale state. Deaths during preparation/architect resume as a normal
    continue. Returns None when there is nothing to resume."""
    sp = paths.unity / "state.json"
    if not continue_:
        sp.unlink(missing_ok=True)
        return None
    try:
        st = json.loads(sp.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    phase = st.get("phase")
    if st.get("command") != command or phase in (None, "", "done", "preparation", "architect"):
        return None
    return phase


def mark_done(paths, command: str) -> None:
    """Record clean completion so the next --continue starts fresh instead of resuming."""
    try:
        (paths.unity / "state.json").write_text(
            json.dumps({"command": command, "phase": "done", "ts": time.time()}))
    except OSError:
        pass


def load_prompt(name: str) -> str:
    # A "command/PHASE" prompt load is exactly a phase transition — mark it here so
    # every command gets phase tracking without per-command bookkeeping.
    if "/" in name:
        cmd, phase = name.split("/", 1)
        mark_phase(cmd, phase.lower())
    return (_PROMPTS / f"{name}.md").read_text()


def stop_requested(cwd) -> bool:
    """True when a safe stop was requested (.unity/stop-requested exists): finish the
    current agent turns, then skip all remaining phases."""
    from .config import find_unity_dir
    u = find_unity_dir(Path(cwd))
    return u is not None and (u / "stop-requested").exists()


def build_mcp(paths, *, forum_icrl: bool = True) -> dict:
    """MCP servers every agent attaches to (stdio; forum is file-backed + flock-safe)."""
    servers = {
        "lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
        "unity-forum": {
            "command": sys.executable,
            "args": ["-m", "unity.forum.server", "--forum-dir", str(paths.forum),
                     "--project-root", str(paths.project_root)]
                    + ([] if forum_icrl else ["--disable-icrl"]),
        },
    }
    axle_key = os.getenv("AXLE_API_KEY")
    if axle_key:
        servers["axle"] = {
            "command": "uvx",
            "args": ["--from", "axiom-axle-mcp", "axle-mcp-server"],
            "env": {"AXLE_API_KEY": axle_key},
        }
    aristotle_key = os.getenv("ARISTOTLE_API_KEY")
    if aristotle_key:
        servers["aristotle"] = {
            "command": sys.executable,
            "args": ["-m", "unity.aristotle"],
            "env": {"ARISTOTLE_API_KEY": aristotle_key},
        }
    return servers


def build_solve_mcp(paths, profile: str) -> dict:
    """MCP servers for one ``unity solve`` phase.

    The server key intentionally remains ``unity-forum`` so backend shell bridges
    keep working, while the implementation and advertised tools are solve-only.
    """
    servers = {
        "lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
        "unity-forum": {
            "command": sys.executable,
            "args": [
                "-m", "unity.forum.solve_server",
                "--forum-dir", str(paths.forum),
                "--project-root", str(paths.project_root),
                "--profile", profile,
            ],
        },
    }
    axle_key = os.getenv("AXLE_API_KEY")
    if axle_key:
        servers["axle"] = {
            "command": "uvx",
            "args": ["--from", "axiom-axle-mcp", "axle-mcp-server"],
            "env": {"AXLE_API_KEY": axle_key},
        }
    aristotle_key = os.getenv("ARISTOTLE_API_KEY")
    if aristotle_key:
        servers["aristotle"] = {
            "command": sys.executable,
            "args": ["-m", "unity.aristotle"],
            "env": {"ARISTOTLE_API_KEY": aristotle_key},
        }
    # Shell bridges run inside the worker. Native backends rebind this mapping
    # in spawn() using their own runtime overrides instead of controller values.
    return solve_mcp_with_runtime_env(servers, os.environ)


def _effective_ranking(roster, forum_dir) -> dict:
    """Dynamic capability ranking: static strength + a bounded boost from forum ICRL
    credit (earned by posts and upvotes on an agent's contributions). Re-computed at
    every dispatch, so standings shift as the run progresses."""
    balances = {}
    try:
        raw = json.loads((Path(forum_dir) / "balances.json").read_text())
        balances = {k.lower(): v.get("balance", 0.0) for k, v in raw.items()}
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return {
        a.name: a.strength + min(3.0, max(-1.0, balances.get(a.name.lower(), 0.0) / 10.0))
        for a in roster.agents
    }


def _preamble(
    agent,
    roster,
    ranking: dict | None = None,
    *,
    icrl_enabled: bool = True,
) -> str:
    if not icrl_enabled:
        team = "\n".join(
            f"- {a.name}: {a.model} ({a.backend})"
            f"{' [primary]' if a.is_primary else ''}"
            for a in roster.agents
        )
        return (
            f"You are agent '{agent.name}', running model '{agent.model}' "
            f"(backend: {agent.backend}).\n"
            f"You are collaborating with this team via the forum:\n{team}\n"
            f"The primary agent is '{roster.primary.name}'.\n"
            "Continue until your current proof-search work is complete or concretely blocked. "
            "Publish the blocker and release your strategy before ending a blocked turn.\n\n"
        )
    ranking = ranking or {a.name: float(a.strength) for a in roster.agents}
    order = sorted(roster.agents, key=lambda a: -ranking[a.name])
    standing = {a.name: i + 1 for i, a in enumerate(order)}
    team = "\n".join(
        f"- {a.name}: {a.model} ({a.backend}) — standing #{standing[a.name]}, "
        f"effective capability {ranking[a.name]:.1f} (base strength {a.strength})"
        f"{' [primary]' if a.is_primary else ''}"
        for a in order
    )
    return (
        f"You are agent '{agent.name}', running model '{agent.model}' (backend: {agent.backend}).\n"
        f"You are collaborating with this team via the forum:\n{team}\n"
        f"Standings are dynamic: effective capability re-ranks from forum credit as the run "
        f"progresses — strong contributions raise your standing, and chunk sign-ups should follow "
        f"current standings, not the initial ordering.\n"
        f"The primary agent is '{roster.primary.name}'.\n"
        f"Persistence norm: end your turn only when your phase's deliverable is complete or you are "
        f"hard-blocked (post the forum_obstacle first). Running low on ideas is not completion — post "
        f"your state, pick the next approach, and continue; an early quit wastes the whole team's "
        f"work.\n\n"
    )


async def dispatch(
    agents,
    roster,
    base_prompt,
    task,
    cwd,
    mcp,
    *,
    tools_prompt="TOOLS",
    icrl_enabled: bool = True,
    brief_provider=None,
    log_context: dict | None = None,
    mcp_profile: str = "prove",
    agent_env_overrides: dict[str, dict[str, str]] | None = None,
):
    """Spawn `agents` concurrently with per-agent prompts; await all, log failures.

    `cwd` is a single Path (shared) or a dict {agent.name: Path} (per-agent worktrees)."""
    def _cwd(a):
        return cwd[a.name] if isinstance(cwd, dict) else cwd

    any_cwd = next(iter(cwd.values())) if isinstance(cwd, dict) else cwd
    if stop_requested(any_cwd):
        _console.print("[yellow]stop requested — skipping phase[/yellow]")
        return []

    tools_ref = load_prompt(tools_prompt)
    context = library.library_context()
    full = base_prompt + f"\n\n{tools_ref}" + (f"\n\n{context}" if context else "")
    subagents = library.library_subagents()

    # Dynamic capability re-ranking: standings from forum credit, refreshed per dispatch.
    from .config import find_unity_dir
    unity_dir = find_unity_dir(Path(any_cwd))
    ranking = (
        _effective_ranking(roster, unity_dir / "forum")
        if icrl_enabled and unity_dir else None
    )

    def _brief(a) -> str:
        """Workspace digest injected per agent: binding decisions, latest handoff, open
        obstacles/questions, ledger highlights. Empty on a fresh run (nothing binding yet);
        it earns its keep at phase boundaries, critic-loop iterations, and --continue runs.
        Intra-phase freshness comes from the forum_brief tool instead."""
        if unity_dir is None or os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
            return ""  # UNITY_FORUM_BRIEF=off -> H3 substrate ablation
        try:
            if brief_provider is not None:
                text = brief_provider(a.name)
            else:
                from .forum import server as forum_server
                forum_server.FORUM_DIR = unity_dir / "forum"
                text = forum_server.build_brief(a.name)
            return f"\nWorkspace brief (live state — refresh anytime with forum_brief):\n{text}\n" if text else ""
        except Exception:
            return ""

    async def _spawn_one(a):
        kwargs = {"subagents": subagents}
        if agent_env_overrides is not None and a.name in agent_env_overrides:
            kwargs["env_overrides"] = agent_env_overrides[a.name]
        if log_context is not None:
            kwargs["log_context"] = log_context
        kwargs["mcp_profile"] = mcp_profile
        return await spawn(
            a,
            _preamble(a, roster, ranking, icrl_enabled=icrl_enabled) + _brief(a) + full,
            task,
            _cwd(a),
            mcp,
            **kwargs,
        )

    results = await asyncio.gather(
        *[_spawn_one(a) for a in agents],
        return_exceptions=True,
    )
    for a, r in zip(agents, results):
        if isinstance(r, (ProviderLimit, FailedTurn)):
            raise r
        if isinstance(r, Exception):
            _console.print(f"[red]agent {a.name} failed: {r!r}[/red]")
    return results


def verify_inputs(paths, targets):
    """Bind Verify to the original scope, file names and file contents."""
    source = paths.unity / "source"
    files = {p.relative_to(source).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in spec._source_files(paths)}
    return {"targets": targets, "goal": hashlib.sha256(spec.scope_bytes(paths)).hexdigest(), "files": files}


def verify_properties(paths, files, original=None):
    """Identify the requested properties and their source files in the graph."""
    graph = json.loads((paths.unity / "dag.json").read_text())
    properties = {}
    seen = set()
    for row in spec._rows(graph.get("chunks") if isinstance(graph, dict) else None, "chunks"):
        if not isinstance(row, dict):
            raise ValueError("Verify requires a property graph")
        identifier = spec._text(row.get("id"), "chunk ID")
        if identifier in seen:
            raise ValueError(f"duplicate chunk ID: {identifier}")
        seen.add(identifier)
        if row.get("type") not in ("property", "theorem"):
            continue
        sources = spec._rows(row.get("source_files"), "source_files")
        if not sources or any(not isinstance(p, str) or p not in files for p in sources):
            raise ValueError(f"{identifier} must cite the supplied source files")
        properties[identifier] = {"summary": spec._text(row.get("summary"), "property summary"),
                                  "source_files": sorted(sources)}
        if "statement" in row:
            properties[identifier]["statement"] = row["statement"]
    if not properties:
        raise ValueError("Verify requires at least one property in dag.json")
    if original is not None and (not isinstance(original, dict)
                                 or any(properties.get(key) != value for key, value in original.items())):
        raise ValueError("The original Verify properties changed during verification")
    return properties


def verify_evidence(root, properties, decision):
    """Check each reported outcome. Do not execute the supplied program."""
    from .prove import prove_contract

    evidence = decision.get("correspondence")
    if not isinstance(evidence, dict) or evidence.keys() != properties.keys():
        raise ValueError("Verify requires correspondence evidence for each property")
    proofs = set()
    for key, entry in evidence.items():
        if not isinstance(entry, dict):
            raise ValueError(f"invalid evidence for {key}")
        kind = entry.get("kind")
        spec._text(entry.get("rationale"), f"{key} correspondence rationale")
        spec._text(entry.get("assumptions"), f"{key} assumptions")
        if kind == "counterexample":
            spec._text(entry.get("witness"), f"{key} counterexample")
            continue
        if kind not in ("model_proof", "tested", "proved"):
            raise ValueError(f"unknown correspondence result for {key}")
        theorem = spec._text(entry.get("theorem"), f"{key} model theorem")
        proofs.add(theorem)
        if kind == "proved":
            bridge = spec._text(entry.get("bridge"), f"{key} correspondence theorem")
            if theorem == bridge:
                raise ValueError(f"{key} must identify a separate correspondence theorem")
            proofs.add(bridge)
        if kind == "tested":
            cases = spec._rows(entry.get("cases"), f"{key} test cases")
            if not cases or any(not isinstance(case, dict) or not {"input", "program", "model"} <= case.keys()
                                or spec.digest(case["program"]) != spec.digest(case["model"])
                                for case in cases):
                raise ValueError(f"{key} requires matching recorded program and model results")
    if proofs:
        kernel, _ = prove_contract.inspect(root)
        targets = {}
        for name in sorted(proofs):
            row = kernel.get(name, {})
            if row.get("kind") != "theorem" or not row.get("contract"):
                raise ValueError(f"missing or ambiguous Lean theorem: {name}")
            targets[name] = {"type_contract": prove_contract.freeze_contract(row["contract"], name)}
        prove_contract.verify_final(root, targets)
    return evidence


def review_identity(paths, command, decision):
    """Detect changes to the reviewed project during a stop or a retrospective."""
    from .blueprint import _project_lean_files

    root = paths.project_root
    files = _project_lean_files(root)
    if command == "create":
        plan = json.loads((paths.unity / "dag.json").read_bytes())
        if (not files or not (paths.unity / "source/SPEC.md").read_text().strip()
                or not isinstance(plan, dict) or not spec._rows(plan.get("chunks"), "chunks")):
            raise ValueError("Create requires a specification, a task graph and Lean source files")
    files.extend(root / name for name in ("lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"))
    files.append(paths.unity / "dag.json")
    if command == "create":
        files.extend([paths.unity / "source/SPEC.md", paths.unity / "finalized.json"])
    else:
        files.append(paths.unity / "verify-input.json")
    return spec.digest({"command": command, "decision": decision,
                        "goal": hashlib.sha256(spec.scope_bytes(paths)).hexdigest(),
                        "files": {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in files if p.is_file()}})


def critic_result(paths) -> dict:
    """Return the critic record. Treat an invalid record as a missing decision."""
    try:
        value = json.loads((paths.unity / "critic.json").read_text())
        return value if isinstance(value, dict) else {}
    except (ValueError, OSError):
        return {}


def read_approved(paths) -> bool:
    """Accept only the JSON Boolean true."""
    return critic_result(paths).get("approved") is True


def read_finalized(paths) -> bool:
    """Require the explicit decision that the specification is final."""
    try:
        data = json.loads((paths.unity / "finalized.json").read_bytes())
        return isinstance(data, dict) and data.get("finalized") is True
    except (ValueError, OSError):
        return False


def toposort(paths) -> None:
    """Toposort the chunk dependency graph in .unity/dag.json into layers (Kahn's),
    writing `layers` back. For the forum viewer + the agents' own traversal — never used
    to gate dispatch. Re-run whenever chunks change. Ported from unity_agent._toposort_chunks."""
    dag_path = paths.unity / "dag.json"
    if not dag_path.exists():
        _console.print("[red]no .unity/dag.json to toposort[/red]")
        return
    data = json.loads(dag_path.read_text())
    chunks = data.get("chunks", [])
    if not chunks:
        return

    chunk_ids = {c["id"] for c in chunks}
    in_degree = {c["id"]: 0 for c in chunks}
    dependents = {c["id"]: [] for c in chunks}
    for c in chunks:
        for dep in c.get("dependencies", []):
            dep_id = dep["chunk_id"] if isinstance(dep, dict) else dep
            if dep_id in chunk_ids:
                in_degree[c["id"]] += 1
                dependents[dep_id].append(c["id"])

    layers = []
    ready = sorted(cid for cid in chunk_ids if in_degree[cid] == 0)
    while ready:
        layers.append(ready)
        nxt = []
        for cid in ready:
            for child in dependents[cid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    nxt.append(child)
        ready = sorted(nxt)

    remaining = {cid for cid, deg in in_degree.items() if deg > 0}
    if remaining:
        _console.print(f"[yellow]cycle in DAG involving {sorted(remaining)}; appending as final layer[/yellow]")
        layers.append(sorted(remaining))

    data["layers"] = layers
    dag_path.write_text(json.dumps(data, indent=2))


async def run_worktree_phase(roster, paths, mcp, base_prompt, verb):
    """Set up per-agent worktrees, dispatch once, tear down. Shared by the formalization /
    proving / optimization phases — `verb` is the action word for the task ("Formalize",
    "Prove", "Optimize"). Agents traverse the (dynamic) DAG, sign up for chunks, and reach
    consensus + merge entirely via the forum + prompt. Python does NOT traverse dag.json."""
    root = paths.project_root
    if stop_requested(root):
        _console.print("[yellow]stop requested — skipping worktree phase[/yellow]")
        return
    worktrees = {}
    for a in roster.agents:
        wt = worktree.create_worktree(a.name, root)
        worktree.symlink_lake_cache(wt, root)
        worktrees[a.name] = wt

    main_branch = worktree.detect_main_branch(root)
    task = (
        f"{verb} the project by working through .unity/dag.json (it is dynamic — re-read it as "
        f"you go). Sign up for chunks with forum_claim, work in your worktree and commit, post "
        f"each finished chunk with forum_result, and review + forum_endorse (or forum_object) "
        f"teammates' results. The primary checks forum_consensus and squash-merges each mergeable "
        f"chunk into '{main_branch}' as 'UNITY: merge chunk <id>'."
    )
    contract = load_prompt("FORUM_CONTRACT")
    try:
        return await dispatch(roster.agents, roster, base_prompt + "\n\n" + contract, task, worktrees, mcp)
    finally:
        for a in roster.agents:
            worktree.cleanup_worktree(a.name, worktrees[a.name], root)
        library.update_strengths(roster, paths.unity / "forum")
