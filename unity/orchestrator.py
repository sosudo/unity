"""Assign agents to each phase and record the progress of the run."""

import asyncio
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

from rich.console import Console

from .spawn import FailedTurn, ProviderLimit, solve_mcp_with_runtime_env, spawn
from . import artifacts, worktree, library
from .core import integration, spec, trial, validation

_console = Console()
_PROMPTS = Path(__file__).parent / "prompts"


def _save_phase(unity, command, phase):
    """Replace the phase record in one operation."""
    artifacts._atomic_write(unity / "state.json", json.dumps(
        dict(command=command, phase=phase, ts=time.time())).encode())


def mark_phase(command: str, phase: str) -> None:
    """Record the running phase (.unity/state.json, for the web navbar) and print a
    timestamped delimiter banner (lands in the web run log)."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    _console.print(f"\n[bold]════════ {stamp} · {command} · {phase} ════════[/bold]")
    try:
        from .config import find_unity_dir
        u = find_unity_dir(Path.cwd())
        if u is not None:
            _save_phase(u, command, phase)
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
        _save_phase(paths.unity, command, "done")
    except OSError:
        if command in ("create", "verify"):
            raise


def load_prompt(name: str) -> str:
    # A "command/PHASE" prompt load is exactly a phase transition — mark it here so
    # every command gets phase tracking without per-command bookkeeping.
    if "/" in name:
        cmd, phase = name.split("/", 1)
        mark_phase(cmd, phase.lower())
    text = (_PROMPTS / f"{name}.md").read_text()
    condition = trial.condition()
    if condition in ("A", "B", "C", "D") or condition == "E" and trial.planned():
        from .prove import _trial_prompt
        return _trial_prompt(name, text)
    return text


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
        condition = trial.condition()
        if condition in ("A", "B", "C") or (condition in ("D", "E") and trial.planned()):
            return (
                f"You are agent '{agent.name}', running model '{agent.model}' "
                f"(backend: {agent.backend}). The primary agent is '{roster.primary.name}'.\n"
                + ("Discussion is on. Use the listed discussion tools on unity-forum.\n\n"
                   if condition in ("D", "E") else
                   "Discussion is off. Use only the listed proof controls on unity-forum. "
                   "Do not exchange messages or read Forum files.\n\n")
            )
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
        if unity_dir is None or os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off" \
                or trial.condition() in ("A", "B", "C"):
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


def _verify_targets(properties, targets, files):
    """Connect each requested target to its planned operation. Keep free text explicit."""
    targets = spec._text(targets, "Verify targets")
    requested = {part.strip() for part in re.split(r"[,\n]", targets) if part.strip()}
    if not requested:
        raise ValueError("Verify requires a target or All")
    all_targets = targets.strip().casefold() == "all"
    missing = set(requested)
    for key, prop in properties.items():
        op = prop.get("operation")
        if not isinstance(op, dict):
            raise ValueError(f"{key} needs a planned operation. Plan Verify again in a fresh run.")
        file = spec._text(op.get("file"), f"{key} operation file")
        name = spec._text(op.get("name"), f"{key} operation name")
        spec._text(op.get("assumptions"), f"{key} operation assumptions")
        if file not in prop["source_files"] or type(op.get("line")) is not int or op["line"] < 1:
            raise ValueError(f"{key} needs the file and line of the supplied operation")
        selected = set(prop.get("targets", []))
        if all_targets and not selected:
            continue
        if not selected <= requested:
            raise ValueError(f"{key} cites an unrequested Verify target")
        matches = set()
        for target in selected or requested:
            selector = target.removeprefix("./")
            if selector in files:
                match = selector == file
            elif ":" in selector or target.startswith("./"):
                match = selector == f"{file}:{name}"
            else:
                match = selector == name or target in selected and re.search(r"\s", target)
            if all_targets or match:
                matches.add(target)
        if not matches or selected - matches:
            raise ValueError(f"{key} does not match the requested Verify target")
        missing -= matches
    if not all_targets and missing:
        raise ValueError("Missing Verify targets: " + ", ".join(sorted(missing)))


def verify_properties(paths, files, original=None, *, targets=None):
    """Identify the requested properties and their source files in the graph."""
    graph = validation._record(paths.unity / "dag.json")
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
        if "targets" in row:
            properties[identifier]["targets"] = sorted(spec._text(t, "Verify target")
                                                        for t in spec._rows(row["targets"], "targets"))
        # Earlier versions did not save this field. Do not infer a binding on continuation.
        saved = original.get(identifier) if isinstance(original, dict) else None
        if "operation" in row and (saved is None or isinstance(saved, dict) and "operation" in saved):
            properties[identifier]["operation"] = row["operation"]
    if not properties:
        raise ValueError("Verify requires at least one property in dag.json")
    if original is not None and validation._encode(properties) != validation._encode(original):
        raise ValueError("The original Verify properties changed during verification")
    if targets is not None:
        _verify_targets(properties, targets, files)
    return properties


def _application(name, *args):
    """Build an application of a named Lean constant without universe parameters."""
    path = ["anonymous"]
    for part in name.split("."):
        path = ["str", path, part]
    expr = ["const", path, []]
    for arg in args:
        expr = ["app", expr, arg]
    return expr


def _arguments(expr, name, arity):
    """Match an exact application in a checked Lean type."""
    args = []
    while expr and expr[0] == "app":
        args.append(expr[2])
        expr = expr[1]
    head = _application(name)
    if name == "Eq" and expr and expr[0] == "const":
        head[2] = expr[2]  # Equality has one universe parameter.
    return args[::-1] if expr == head and len(args) == arity else []


def _trace(files, operation, entry):
    """Compare the critic's cases with a supplied record. Never execute the program."""
    trace = entry.get("trace")
    if not isinstance(trace, str) or trace not in files:
        return None
    try:
        record = json.loads(files[trace].read_bytes(), object_pairs_hook=validation._object)
        if not isinstance(record, dict):
            return None
        expected = {"program": operation["name"], "model": operation["model"],
                    "assumptions": entry["assumptions"],
                    "source_sha256": hashlib.sha256(files[operation["file"]].read_bytes()).hexdigest()}
        if any(record.get(key) != value for key, value in expected.items()):
            return None
        if any(k in record and validation._encode(record[k]) != validation._encode(operation.get(k))
               for k in ("file", "line")):
            return None
        cases = record.get("cases")
        if not isinstance(cases, list) or not cases or validation._encode(cases) != validation._encode(entry["cases"]):
            return None
        seen = {}
        kinds = set()
        for case in cases:
            if not isinstance(case, dict) or validation._encode(case["program"]) != validation._encode(case["model"]):
                return None
            key = spec.digest(case["input"])
            result = spec.digest(case["program"])
            if seen.setdefault(key, result) != result:
                return None
            if case.get("category") in ("typical", "boundary", "exception", "random"):
                kinds.add(case["category"])
        return {"file": trace, "inputs": len(seen), "categories": sorted(kinds)}
    except (ValueError, KeyError, OverflowError, RecursionError):
        return None


def _source_operation(source, filename, number, name):
    """Match a declaration at the cited line. Never import or execute the source."""
    suffix = Path(filename).suffix.lower()
    if suffix in (".py", ".pyi"):
        import ast

        def declarations(node, prefix=""):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.AsyncFunctionDef, ast.FunctionDef, ast.ClassDef)):
                    full = prefix + child.name
                    if not isinstance(child, ast.ClassDef) and full == name:
                        yield child.lineno
                    yield from declarations(child, full + ".")
                else:
                    yield from declarations(child, prefix)
        try:
            return list(declarations(ast.parse(source))) == [number]
        except (SyntaxError, ValueError, RecursionError):
            return False
    if suffix == ".lean":
        from .core import workflow
        namespace = []
        for line, text in enumerate(workflow.mask_source(source).splitlines(), 1):
            command = workflow._COMMAND.match(text)
            if not command:
                continue
            kind = command["kind"]
            word = re.match(workflow._IDENT, command["rest"].strip())
            if kind == "#exit":
                return False
            if kind in ("namespace", "section", "mutual"):
                namespace.append(word[0] if word and kind == "namespace" else "")
            elif kind == "end" and namespace:
                namespace.pop()
            if line == number and kind in ("def", "abbrev") and word:
                return name == ".".join(filter(None, [*namespace, word[0]]))
        return False

    # Recognize common declarations conservatively. A bare word or a call is insufficient.
    if suffix not in {".c", ".h", ".cpp", ".cc", ".hpp", ".cs", ".java", ".rs", ".go",
                      ".js", ".jsx", ".ts", ".tsx", ".swift", ".kt"}:
        return False
    masked = re.sub(r'''//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|(["'`])(?:\\[\s\S]|(?!\1)[^\\])*(?:\1|\Z)''',
                    lambda m: re.sub(r"[^\n]", " ", m[0]), source)
    lines = masked.splitlines()
    if not 1 <= number <= len(lines) or not name.isidentifier():
        return False
    keyword = {".go": "func", ".rs": "fn", ".kt": "fun", ".swift": "func",
               ".js": "function", ".jsx": "function"}.get(suffix)
    prefix = (rf"(?:\w+[ \t]+)*{keyword}[ \t]+" if keyword else
              r"(?!(?:return|throw|new|await|yield|else|if|while|switch|for|case)\b)(?:[\w.:<>]+[ \t]+)+(?:\*[ \t]*)?")
    declaration = prefix + re.escape(name) + r"\s*\([^;{}()]*\)[^;{}]*\{"
    return bool(re.match(declaration, "\n".join(lines[number - 1:]).lstrip(" \t")))


def _uses_artifact(contract, name):
    """Require references to the source and assumptions in the body of the semantics function."""
    definitions = {spec.digest(row["name"]): row["value"] for row in contract.get("bindings", [])}
    body = definitions.get(spec.digest(_application(name)[1]))
    for _ in range(3):
        if not body or body[0] != "lam":
            return False
        body = body[3]

    used_arguments = {}

    def references(expr):
        # Lean counts from the innermost binder. Follow only the inputs that a local helper uses.
        match expr[0]:
            case "bvar":
                return {expr[1]}
            case "app":
                args = []
                while expr[0] == "app":
                    args.append(expr[2])
                    expr = expr[1]
                key = spec.digest(expr[1]) if expr[0] == "const" else None
                function = definitions.get(key) if key else expr
                if key not in used_arguments and function and function[0] == "lam":
                    if key:
                        used_arguments[key] = set()  # Break cycles in recursive definitions.
                    arity = 0
                    while function[0] == "lam":
                        function = function[3]
                        arity += 1
                    used = {arity - 1 - i for i in references(function)}
                    if key:
                        used_arguments[key] = used
                else:
                    used = used_arguments.get(key, range(len(args)))
                result = references(expr)
                for index, argument in enumerate(reversed(args)):
                    if index in used:
                        result |= references(argument)
                return result
            case "proj":
                return references(expr[3])
            case "lam" | "forallE":
                inner, value = expr[3], None
            case "letE":
                inner, value = expr[4], expr[3]
            case _:
                return set()
        used = references(inner)
        outer = {i - 1 for i in used if i}
        return outer | references(value) if value and 0 in used else outer

    return {1, 2} <= references(body)


def _verify_level(files, prop, entry, kernel):
    """Report the scope of the available evidence. Keep the critic's decision separate."""
    result = {"level": None, "assumptions": entry["assumptions"], "program_executed": False}
    counterexample = entry["kind"] == "counterexample"
    if counterexample:
        result.update(scope="The critic reported a counterexample.")
    else:
        result.update(level="V1", scope="The project builds. The link to the requested operation is unknown.")
    op = prop.get("operation")
    if not isinstance(op, dict) or not all(isinstance(op.get(k), str) and op[k].strip()
                                          for k in ("file", "name", "assumptions")):
        return result
    filename, number = op["file"], op.get("line")
    if filename not in prop["source_files"] or filename not in files or type(number) is not int:
        return result
    try:
        source = files[filename].read_bytes().decode()
    except UnicodeDecodeError:
        return result
    result["source_anchor"] = _source_operation(source, filename, number, op["name"])
    result["assumptions_match"] = op["assumptions"] == entry["assumptions"]
    if counterexample or not result["source_anchor"] or not result["assumptions_match"]:
        return result
    if not all(isinstance(op.get(k), str) and op[k].strip() for k in ("model", "pre", "post")):
        return result
    model, pre, post = op["model"], op["pre"], op["post"]
    if any(kernel.get(n, {}).get("kind") != "def" for n in (model, pre, post)):
        return result
    theorem = kernel[entry["theorem"].strip()]["contract"]["type"]
    pair = _arguments(theorem, "And", 2)
    claim = pair[0] if pair else theorem
    x = ["bvar", 1]
    if not (claim[0] == "forallE" and claim[3][0] == "forallE"
            and claim[3][2] == _application(pre, ["bvar", 0])
            and claim[3][3] == _application(post, x, _application(model, x))):
        return result
    result.update(level="V2", scope="Lean checked the model property.", nonvacuous=False, rejects_fault=False)
    guards = _arguments(pair[1], "And", 2) if pair else []
    if guards:
        sample = _arguments(guards[0], pre, 1)
        negated = _arguments(guards[1], "Not", 1)
        fault = _arguments(negated[0], post, 2) if negated else []
        result.update(nonvacuous=bool(sample), rejects_fault=bool(sample and fault and sample[0] == fault[0]))
    if entry["kind"] == "tested":
        result["trace"] = _trace(files, op, entry)
        if result["trace"] and result["rejects_fault"]:
            result.update(level="V3", scope="The supplied results agree on the recorded inputs.")
    if entry["kind"] != "proved" or not result["rejects_fault"]:
        return result
    semantics = op.get("semantics")
    if not isinstance(semantics, str) or kernel.get(semantics, {}).get("kind") != "def":
        return result
    # A direct or indirect alias of the model provides no independent semantics.
    dependencies = {name: row["deps"] for name, row in kernel.items()}
    if model in integration.downstream(dependencies, [semantics]):
        return result
    contract = kernel[entry["bridge"].strip()]["contract"]
    bridge = contract["type"]
    if bridge[0] != "forallE" or bridge[2] != claim[2]:
        return result
    body = bridge[3]
    if body[0] == "forallE" and body[2] == claim[3][2]:
        body = body[3]
    else:
        x = ["bvar", 0]
    equation = _arguments(body, "Eq", 3)
    if not equation or equation[1] != _application(model, x):
        return result
    if equation[2] == _application(semantics, x):
        result.update(level="V4", scope="Lean checked equality with the stated program semantics.")
    elif prop["source_files"] == [filename] and _uses_artifact(contract, semantics) and equation[2] == _application(
            semantics, ["strVal", source], ["strVal", entry["assumptions"]], x):
        result.update(level="V5", scope="The checked equality includes the source and assumptions as arguments.")
    return result


def require_verify_levels(evidence, levels):
    """Require the evidence for each claimed result. Keep weak results for diagnosis."""
    if not evidence or levels.keys() != evidence.keys():
        raise ValueError("Verify requires an evidence level for each property")
    allowed = {"model_proof": ("V2",), "tested": ("V3",), "proved": ("V4", "V5")}
    errors = []
    for key, entry in evidence.items():
        level, kind = levels[key], entry["kind"]
        if level.get("source_anchor") is not True or level.get("assumptions_match") is not True:
            errors.append(f"{key} requires the exact source operation and planned assumptions")
        elif kind == "counterexample":
            if level["level"] is not None:
                errors.append(f"{key} cannot report a positive proof for a counterexample")
        elif kind not in allowed:
            errors.append(f"{key} has an unknown Verify result")
        elif level["level"] not in allowed[kind]:
            errors.append(f"{key} requires {' or '.join(allowed[kind])} for {kind}")
        elif level.get("nonvacuous") is not True or level.get("rejects_fault") is not True:
            errors.append(f"{key} requires a valid input and rejection of a wrong result on that input")
    if errors:
        raise ValueError("Verify evidence is insufficient. " + ". ".join(errors))


def verify_evidence(root, properties, decision, *, levels=None):
    """Check each reported outcome. Do not execute the supplied program."""
    from .prove import prove_contract

    evidence = decision.get("correspondence")
    if not isinstance(evidence, dict) or evidence.keys() != properties.keys():
        raise ValueError("Verify requires correspondence evidence for each property")
    proofs = set()
    kernel = {}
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
    if levels is not None:
        from .config import Paths

        paths = Paths.from_unity_dir(root / ".unity")
        files = {p.relative_to(paths.unity / "source").as_posix(): p for p in spec._source_files(paths)}
        for key, entry in evidence.items():
            levels[key] = _verify_level(files, properties[key], entry, kernel)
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
    files.extend(paths.unity / name for name in ("dag.json", f"{command}-input.json", f"{command}-graph.json"))
    if command == "create":
        files.extend([paths.unity / "source/SPEC.md", paths.unity / "finalized.json"])
    return spec.digest({"command": command, "decision": decision,
                        "goal": hashlib.sha256(spec.scope_bytes(paths)).hexdigest(),
                        "files": {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in files if p.is_file()}})


def critic_result(paths) -> dict:
    """Return the critic record. Treat an invalid record as a missing decision."""
    try:
        return validation._record(paths.unity.resolve() / "critic.json")
    except (ValueError, OSError):
        return {}


def read_approved(paths) -> bool:
    """Accept only the JSON Boolean true."""
    return critic_result(paths).get("approved") is True


def read_finalized(paths) -> bool:
    """Require the explicit decision that the specification is final."""
    try:
        return validation._record(paths.unity.resolve() / "finalized.json").get("finalized") is True
    except (ValueError, OSError):
        return False


def _dependencies(graph, *, kernel=False):
    """Read both dependency formats. Reject ambiguous task and Forum identifiers."""
    if not isinstance(graph, dict) or not graph.get("chunks"):
        raise ValueError("The task graph must have at least one chunk")
    edges, threads = {}, set()
    for row in spec._rows(graph["chunks"], "chunks"):
        if not isinstance(row, dict):
            raise ValueError("Each chunk must be an object")
        key = spec._text(row.get("id"), "chunk ID")
        if key != row["id"] or not kernel and (not key.isprintable() or "/" in key or "\\" in key):
            raise ValueError("Invalid chunk ID")
        thread = key if key.startswith("chunk-") else "chunk-" + key
        if key in edges or not kernel and thread in threads:
            raise ValueError(f"Duplicate chunk ID or Forum thread: {key}")
        threads.add(thread)
        parents = edges[key] = set()
        for entry in spec._rows(row.get("dependencies", []), "dependencies"):
            parent = entry.get("chunk_id") if isinstance(entry, dict) else entry
            if not isinstance(parent, str) or not parent.strip() or parent in parents:
                raise ValueError(f"Invalid or duplicate dependency for {key}")
            parents.add(parent)
    for key, parents in edges.items():
        missing = parents - edges.keys()
        if missing:
            raise ValueError(f"Missing dependencies for {key}: {', '.join(sorted(missing))}")
    return edges


def _layers(edges, *, kernel=False):
    """Order each set of independent chunks by ID."""
    children = integration.consumers_of(edges)
    degree = {key: len(parents) for key, parents in edges.items()}
    layers = []
    ready = sorted(key for key, count in degree.items() if not count)
    while ready:
        layers.append(ready)
        following = []
        for key in ready:
            for child in children.get(key, ()):
                degree[child] -= 1
                if not degree[child]:
                    following.append(child)
        ready = sorted(following)
    remaining = sorted(key for key, count in degree.items() if count)
    if remaining:
        if not kernel:
            raise ValueError("Dependency cycle. Put mutually dependent declarations in one chunk.")
        # The Prove inventory keeps one ID per kernel declaration.
        _console.print(f"[yellow]cycle in DAG involving {remaining}; appending as final layer[/yellow]")
        layers.append(remaining)
    return layers


def graph_layers(graph):
    """Validate a proposed Create or Verify graph before publication."""
    return _layers(_dependencies(graph))


def toposort(paths) -> None:
    """Write the dependency layers only after the complete graph passes its checks."""
    from .artifacts import _atomic_write

    path = paths.unity / "dag.json"
    data = validation._record(path)
    kernel = (data.get("source") == "kernel" and (paths.unity / "state.json").is_file()
              and validation._record(paths.unity / "state.json").get("command") == "prove")
    data["layers"] = _layers(_dependencies(data, kernel=kernel), kernel=kernel)
    _atomic_write(path, json.dumps(data, indent=2).encode())


def _graph_head(paths, edges):
    """Require the project branch for every graph that depends on merge evidence."""
    root = paths.project_root
    if not (root / ".git").exists() and not any(edges.values()):
        return None, None
    branch = integration._branch(root)
    if any(edges.values()) and not branch.startswith("refs/heads/"):
        raise ValueError("Prerequisite merges require a project branch")
    return branch, integration._git(root, "rev-parse", "--verify", "HEAD")


def _graph_record(paths, command, branch):
    """Read the publication record for this command, project and branch."""
    saved = validation._record(paths.unity / f"{command}-graph.json")
    if (saved.pop("sha256", None) != integration.digest(saved) or saved.get("command") != command
            or saved.get("root") != str(paths.project_root) or saved.get("branch") != branch):
        raise ValueError("The saved graph does not match this project and branch")
    return saved


def start_graph(paths, command, *, fresh=False):
    """Bind a published plan to its branch. Keep merges only for unchanged tasks and inputs."""
    from .artifacts import _atomic_write

    graph = validation._record(paths.unity / "dag.json")
    saved = graph_record(paths, command, graph, fresh=fresh)
    artifacts._atomic_write(paths.unity / f"{command}-graph.json", validation._encode(saved))


def graph_record(paths, command, graph, *, fresh):
    """Compute the graph record before the controller publishes the plan."""
    edges = _dependencies(graph)
    layers = _layers(edges)
    tasks = {row["id"]: row for row in graph["chunks"]}
    branch, head = _graph_head(paths, edges)
    previous = {} if fresh else _graph_record(paths, command, branch)
    hashes, after = {}, {}
    for layer in layers:
        for key in layer:
            row = {k: v for k, v in tasks[key].items() if k != "status"}
            hashes[key] = integration.digest([row, sorted(hashes[parent] for parent in edges[key])])
            same = previous.get("tasks", {}).get(key) == hashes[key]
            after[key] = previous["after"][key] if same else head
    saved = dict(command=command, root=str(paths.project_root), branch=branch, graph=integration.digest(graph),
                 base=previous.get("base", head), published=head, tasks=hashes, after=after)
    saved["sha256"] = integration.digest(saved)
    return saved


def _graph_merges(root, record, edges, head):
    """Read exact squash commits in order. Ignore other branches and work before publication."""
    from itertools import batched

    if head is None:
        return {}
    base = record["base"]
    activate = {}
    for key, revision in record["after"].items():
        activate.setdefault(revision, set()).add(key)
    activate.setdefault(record["published"], set())
    active = activate.pop(base, set())
    merged = {}
    parent = base
    tree = integration._git(root, "rev-parse", f"{base}^{{tree}}")
    # Git's %s format can join separate lines into a valid receipt. Read the raw message.
    log = integration._git(root, "log", "--first-parent", "--reverse", "--no-show-signature",
                           "-z", "--format=%H%x00%P%x00%T%x00%B", f"{base}..{head}", "--")
    prefix = "UNITY: merge chunk "
    fields = log.removesuffix("\0").split("\0") if log else ()
    for sha, parents, current_tree, message in batched(fields, 4, strict=True):
        subject = message.partition("\n\n")[0].removesuffix("\n")
        if parents.split(" ")[0] != parent:
            raise ValueError("The saved task history changed")
        if subject.startswith(prefix) and parents == parent and current_tree != tree:
            key = subject[len(prefix):]
            if key in active:
                if not edges[key] <= merged.keys():
                    raise ValueError(f"Chunk {key} was merged before its dependencies")
                merged[key] = sha
        active.update(activate.pop(sha, ()))
        parent, tree = sha, current_tree
    if parent != head or activate:
        raise ValueError("The project no longer contains the published task history")
    return merged


def graph_progress(paths, command, *, require_dependencies=False):
    """Check the current plan and return the task IDs that the primary has released."""
    graph = validation._record(paths.unity / "dag.json")
    edges = _dependencies(graph)
    branch, head = _graph_head(paths, edges)
    record = _graph_record(paths, command, branch)
    if record.get("graph") != integration.digest(graph):
        raise ValueError("The published task graph changed")
    merged = _graph_merges(paths.project_root, record, edges, head)
    pending = sorted(edges.keys() - merged.keys())
    blocked = sorted(key for key in pending if not edges[key] <= merged.keys())
    if blocked and require_dependencies:
        raise ValueError("Missing prerequisite merges for " + ", ".join(blocked))
    return {"merged": merged, "pending": pending, "blocked": blocked, "ready": sorted(set(pending) - set(blocked))}


def completed_graph(paths, command):
    """Require a current merge for each task. Bind the accepted history to the project branch."""
    branch, head = _graph_head(paths, {})
    progress = graph_progress(paths, command, require_dependencies=True)
    if progress["pending"]:
        raise ValueError("Missing task merges for " + ", ".join(progress["pending"]))
    if not progress["merged"] or not branch or not branch.startswith("refs/heads/"):
        raise ValueError("Completion requires a published graph and a project branch.")
    if _graph_head(paths, {}) != (branch, head):
        raise ValueError("The branch changed during the merge check.")
    return dict(branch=branch, head=head, merged=progress["merged"])


def _file_id(path):
    """Identify the exact file or its absence. Reject links."""
    return validation._digest(validation._read(path)) if os.path.lexists(path) else None


def _publish_review(paths, command, next_phase, changes):
    """Save the completed step before publishing any of its records."""
    unity = paths.unity
    path = unity / f"{command}-transition.json"
    if os.path.lexists(path):
        raise ValueError("Recover the previous publication before continuing.")
    files = {"dag.json", "source/SPEC.md", f"{command}-input.json", f"{command}-graph.json",
             "critic.json", "finalized.json", f"{command}-approval.json", "state.json"}
    before = {name: _file_id(unity / name) for name in files}
    record = dict(command=command, root=str(paths.project_root), revision=list(_graph_head(paths, {})),
                  phase=next_phase, before=before, changes=changes,
                  state=json.dumps(dict(command=command, phase=next_phase, ts=time.time())))
    if next_phase == "done":
        record["prior_state"] = validation._read(unity / "state.json").decode()
    artifacts._atomic_write(path, validation._encode(dict(record, sha256=integration.digest(record))))
    return recover_review(paths, command, checked=True)


def recover_review(paths, command, *, checked=False):
    """Finish an interrupted publication. Leave a conflicting file in place."""
    unity = paths.unity
    path = unity / f"{command}-transition.json"
    if not os.path.lexists(path):
        return None
    record = validation._record(path)
    if (record.pop("sha256", None) != integration.digest(record) or record.get("command") != command
            or record.get("root") != str(paths.project_root)
            or record.get("revision") != list(_graph_head(paths, {}))):
        raise ValueError("The saved publication does not match this command and revision.")
    phase = record.get("phase")
    changes = record.get("changes")
    permitted = {"dag.json", f"{command}-input.json", f"{command}-graph.json",
                 f"{command}-approval.json", "finalized.json"}
    if (not isinstance(changes, dict) or not changes.keys() <= permitted
            or phase not in ("chunking", "rechunking", "formalizing", "exploration", "retrospective", "done")
            or not isinstance(record.get("before"), dict)
            or set(record["before"]) != permitted | {"state.json", "source/SPEC.md", "critic.json"}):
        raise ValueError("Invalid publication record.")
    writes = {key: text.encode() for key, text in changes.items()}
    writes["state.json"] = record["state"].encode()
    current = {key: _file_id(unity / key) for key in record["before"]}
    for key, previous in record["before"].items():
        if current[key] != previous and (key not in writes or current[key] != validation._digest(writes[key])):
            raise ValueError(f"Inspect {key}. It changed during an interrupted publication.")
    if phase == "done" and not checked:
        # Recheck the accepted result before publishing completion again.
        prior = record["prior_state"].encode()
        if validation._digest(prior) != record["before"]["state.json"]:
            raise ValueError("The previous phase record changed.")
        if current["state.json"] != validation._digest(prior):
            artifacts._atomic_write(unity / "state.json", prior)
        return phase
    for key, data in writes.items():
        if current[key] != validation._digest(data):
            if _file_id(unity / key) != current[key]:
                raise ValueError(f"Inspect {key}. It changed during publication.")
            artifacts._atomic_write(unity / key, data)
    if phase != "done":
        path.unlink()
    return phase


async def run_worktree_phase(roster, paths, mcp, base_prompt, verb):
    """Dispatch only ready work. The primary merges each result after consensus."""
    root = paths.project_root
    if stop_requested(root):
        _console.print("[yellow]stop requested — skipping worktree phase[/yellow]")
        return
    command = {"Formalize": "create", "Verify": "verify"}[verb]
    progress = graph_progress(paths, command)
    main_branch = worktree.detect_main_branch(root)
    task = (
        f"{verb} the ready chunks in .unity/dag.json. Current ready IDs: {json.dumps(progress['ready'])}. "
        "Use forum_claim before work. A dependent chunk can become ready during this turn. "
        "Report the result with forum_result. Review other results with forum_endorse or forum_object. "
        f"The primary checks forum_consensus and squash-merges each approved chunk into '{main_branch}' "
        "with the exact subject 'UNITY: merge chunk <id>'. Only the primary can merge. "
        "If all chunks have merged, check the critic's instructions for repairs."
    )
    contract = load_prompt("FORUM_CONTRACT")
    worktrees = {}
    try:
        for a in roster.agents:
            wt = worktrees[a.name] = worktree.create_worktree(a.name, root)
            worktree.symlink_lake_cache(wt, root)
        return await dispatch(roster.agents, roster, base_prompt + "\n\n" + contract, task, worktrees, mcp)
    finally:
        for name, wt in worktrees.items():
            worktree.cleanup_worktree(name, wt, root)
        library.update_strengths(roster, paths.unity / "forum")
