"""Prepare each controlled trial. Keep the initial learning records separate from new work."""

import json
import os
import re
import shutil
import sys
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import asyncclick as click

from . import validation


class TrialError(click.ClickException):
    """Stop a controlled command if its trial settings are missing or invalid."""


def _current():
    from ..measure import _run
    return _run.get()


def condition():
    """Give the Prove condition only during a controlled Prove invocation."""
    run = _current()
    if run and run.command == "prove":
        return run.header.get("trial", {}).get("condition")


def library():
    """Give the private library path for this invocation."""
    run = _current()
    if run and "trial" in run.header:
        return run.path.with_suffix(".library")
    if not run and os.getenv("UNITY_AGENT_NAME") and os.getenv("UNITY_TRIAL") and os.getenv("_UNITY_TRIAL_LIBRARY"):
        return Path(os.environ["_UNITY_TRIAL_LIBRARY"])


def prompt(text):
    """Use the private library in worker instructions."""
    path = library()
    if path and isinstance(text, str):
        return text.replace("~/.unity/library", str(path)).replace(str(Path.home() / ".unity/library"), str(path))
    return text


def _labels(command):
    try:
        labels = validation._record(Path(os.environ["UNITY_TRIAL"]).expanduser().resolve())
        fields = {"study", "repository", "task", "condition"}
        limit = labels.get("worker_call_limit", 1)
        if type(limit) is not int or limit < 1:
            raise TrialError("Set worker_call_limit to a positive integer.")
        if (labels.keys() - {"worker_call_limit"} != fields | {"trial"}
                or type(labels["trial"]) is not int or labels["trial"] < 1
                or any(not isinstance(labels[k], str) or not labels[k].strip() for k in fields)):
            raise ValueError
    except (OSError, ValueError, KeyError):
        raise TrialError("Set UNITY_TRIAL to a JSON file with study, repository, task, condition and a positive trial number.") from None
    if command == "prove" and labels["condition"] not in {"A", "B", "C", "D", "E"}:
        raise TrialError("Select Prove condition A, B, C, D or E.")
    return labels


def _roster(command, roster):
    from .command import codex_reasoning_effort

    setting = f"UNITY_{command.upper()}_CODEX_REASONING_EFFORT"
    rows = []
    for a in roster.agents:
        effort = None
        if command in {"prove", "bump"} and a.backend == "codex":
            effort = codex_reasoning_effort(setting, a.name, os.getenv(setting))
        host = urlsplit(a.base_url).hostname if a.base_url else None
        rows.append(dict(name=a.name, model=a.model, backend=a.backend, strength=a.strength,
                         budget=a.budget, is_primary=a.is_primary, effort=effort,
                         endpoint_sha256=validation._digest(host.encode()) if host else None))
    return rows


def check_roster(roster):
    """Check the roster that the pipeline loads against the recorded roster."""
    run = _current()
    if run and (expected := run.header.get("trial", {}).get("roster")):
        if _roster(run.command, roster) != expected:
            raise TrialError("The worker settings changed during the trial.")


def _settings(command):
    from .command import _attempt_limit, _retrospective_enabled

    def limit(key, default, minimum):
        try:
            return max(minimum, int(os.getenv(key, default)))
        except ValueError:
            return default

    maximum = (float(os.getenv("MAX_ATTEMPTS") or "inf") if command in {"prove", "create", "verify"}
               else _attempt_limit())
    return dict(max_attempts=None if maximum == float("inf") else maximum,
                retrospective=command in {"create", "verify"} or _retrospective_enabled(),
                forum_brief=os.getenv("UNITY_FORUM_BRIEF", "on").lower() != "off",
                solve_review_quorum=limit("UNITY_SOLVE_REVIEW_QUORUM", 1, 1),
                prove_target_context_chars=limit("UNITY_PROVE_TARGET_CONTEXT_CHARS", 12000, 2000))


def _versions(root):
    lean = mathlib = None
    with suppress(OSError, ValueError):
        value = validation._read(root / "lean-toolchain").decode().strip()
        if re.fullmatch(r"[\w./:+-]+", value):
            lean = value
    with suppress(OSError, ValueError, KeyError, TypeError):
        packages = validation._record(root / "lake-manifest.json")["packages"]
        for item in packages:
            if item["name"] == "mathlib" and validation._REVISION.fullmatch(item["rev"]):
                mathlib = item["rev"]
    return dict(lean=lean, mathlib=mathlib)


def _tools():
    package = Path(__file__).resolve().parents[1]
    files = [package / "spawn.py", package / "core/spawn.py", package / "orchestrator.py",
             *(package / "forum").rglob("*.py")]
    tools = {str(p.relative_to(package)): validation._digest(validation._read(p)) for p in files}
    for name in ("AXLE_API_KEY", "ARISTOTLE_API_KEY"):
        tools[name] = bool(os.getenv(name))
    return validation._digest(validation._encode(tools))


def _bump_inputs(options, first):
    """Identify the original Bump options. Keep private Lake values out of the log."""
    from ..bump import bump_dependencies, bump_planner

    try:
        values = dict(
            pins=bump_dependencies.parse_dependency_pins(options.get("dependency_values", ())),
            lake=bump_dependencies.checked_lake_args(options.get("lake_options", ())),
            checks=bump_planner.normalize([json.loads(v) for v in options.get("required_checks", ())]),
        )
    except (TypeError, ValueError) as exc:
        raise TrialError("Check the trial dependency pins, Lake options and required checks.") from exc
    previous = first.get("bump_options", {})
    # An omitted option on continuation uses the value in the saved migration.
    fields = {key: previous[key] if not value and key in previous else validation._digest(validation._encode(value))
              for key, value in values.items()}
    return dict(bump_options=fields, bump_inputs=validation._digest(validation._encode(fields)))


def prepare(run, original, options=None):
    """Copy the initial library once. Use a new working copy for each invocation."""
    from ..config import load_env, load_roster

    command = run.command
    labels = _labels(command)
    first = original.get("trial", {})
    if run.header["continued"] and any(first.get(k) != v for k, v in labels.items()):
        raise TrialError("Continue with the original trial file and the original run.")
    if command == "bump":
        labels.update(_bump_inputs(options or {}, first))
    seed = run.path.parent / "initial-library"
    if not run.header["continued"]:
        source = Path.home() / ".unity/library"
        before = validation._tree(source)
        if before is None:
            seed.mkdir(mode=0o700)
        else:
            shutil.copytree(source, seed, symlinks=True)
            if before != validation._tree(seed):
                raise TrialError("The initial library changed during the copy.")
    digest = validation._tree(seed)
    if not digest or (first and first.get("library_sha256") != digest):
        raise TrialError("The initial library is missing or changed.")
    run.header["trial"] = labels
    work = library()
    shutil.copytree(seed, work, symlinks=True)
    if validation._tree(work) != digest:
        raise TrialError("The working library does not match the initial library.")
    unity = run.root / ".unity"
    load_env(unity)
    roster = load_roster(unity / "agents.yaml", use_learned_strength=command in {"create", "verify", "optimize"})
    rows = _roster(command, roster)
    if command == "prove":
        size = 1 if labels["condition"] == "A" else 4
        if len(rows) != size or len({a["name"] for a in rows}) != size or sum(a["is_primary"] for a in rows) != 1:
            raise TrialError(f"Prove condition {labels['condition']} requires {size} distinct workers with one primary.")
    package = Path(__file__).resolve().parents[1]
    labels.update(library_sha256=digest, roster=rows, settings=_settings(command), tools_sha256=_tools(),
                  prompts_sha256=validation._tree(package / "prompts"), **_versions(run.root))
    if first and (labels != first or run.header["unity"] != original["unity"]):
        raise TrialError("The trial settings or Unity implementation changed. Check the original record.")


@contextmanager
def build_time():
    """Measure the controller build after it acquires the build lock."""
    run = _current()
    if not run or "trial" not in run.header:
        yield
        return
    start = monotonic()
    yield
    run.timings.setdefault("build_samples", []).append(monotonic() - start)


def formal_time(result):
    """Add the measured times of a new formalization attempt."""
    run = _current()
    if run and "trial" in run.header and run.command in {"solve", "formalize", "autoformalize"}:
        from .schedule import _number
        for name in ("build", "verification"):
            section = result.get(name) if isinstance(result, dict) else None
            if isinstance(section, dict) and (seconds := _number(section.get("seconds"))) is not None:
                key = name + "_seconds"
                run.timings[key] = run.timings.get(key, 0) + seconds


def bump_diagnostics(state, build):
    """Count each source diagnostic once across current full builds in a trial."""
    run = _current()
    if not run or run.command != "bump" or "trial" not in run.header:
        return
    files = build["source_identity"]["files"]
    roots = {validation._digest(validation._encode([path, row["id"]]))
             for row in build.get("diagnostics", ())
             if row.get("severity", "error") == "error" and row.get("id")
             and (path := row.get("path")) and path in files
             and files[path] == state["files"].get(path, {}).get("sha256")}
    if roots or build["returncode"] == 0:
        run.timings.setdefault("root_diagnostics", set()).update(roots)


def resources(run, target):
    """Report only observed work and times. Keep the memory scope explicit."""
    result = dict(peak_memory_bytes=None, peak_memory_scope="controller_process_lifetime",
                  build_seconds=None, verification_seconds=None,
                  retained_work=None, root_errors=None, **_versions(target))
    result.update(run.timings)
    if samples := result.pop("build_samples", None):
        result["build_seconds"] = sum(samples)
    with suppress(ImportError, OSError):
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if rss > 0:
            result["peak_memory_bytes"] = rss if sys.platform == "darwin" else rss * 1024
    start = run.header["started_ns"] / 1e9
    unity = target / ".unity"
    if run.command == "prove":
        with suppress(OSError, ValueError, KeyError, TypeError):
            events = validation._record(unity / "forum/prove-state.json")["events"]
            if len(events) < 1000 or events[0]["timestamp"] <= start:
                result["retained_work"] = sum(e["timestamp"] >= start and e["kind"] == "worker_preserved"
                                              for e in events)
    if run.command == "optimize":
        with suppress(OSError, ValueError, KeyError, TypeError):
            events = validation._record(unity / "forum/optimize/optimize-workflow.json")["events"]
            result["retained_work"] = sum(e["kind"] == "candidate_replayed"
                                          and datetime.fromisoformat(e["at"]).timestamp() >= start for e in events)
    if run.command == "bump":
        from .runtime import _migration_errors

        roots = result.pop("root_diagnostics", None)
        if roots is not None:
            result["root_diagnostics"] = sorted(roots)
            result["root_errors"] = len(roots)
        with suppress(OSError, ValueError, KeyError, TypeError):
            state = validation._record(unity / "forum/bump/bump-workflow.json")
            plan = next((e for e in reversed(state["events"]) if e["kind"] in
                         {"migration_plan_initialized", "migration_diagnostics_refreshed"}), {})
            if (roots is None and "config" not in state and plan.get("main_sha")
                    and plan["main_sha"] == state["formalization"]["main_sha"]):
                result["root_errors"] = len(_migration_errors(state))
        with suppress(OSError, ValueError, KeyError, TypeError):
            rows = validation._read(unity / "logs/bump-preparation.jsonl").splitlines()
            builds = [e["elapsed_seconds"] for e in map(json.loads, rows) if e["event"] in
                      {"original_build_finished", "target_build_finished"}
                      and datetime.fromisoformat(e["timestamp"]).timestamp() >= start]
            if builds and all(isinstance(v, (int, float)) and 0 <= v < float("inf") for v in builds):
                result["build_seconds"] = (result["build_seconds"] or 0) + sum(builds)
    return result
