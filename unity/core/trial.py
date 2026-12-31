"""Prepare each controlled trial. Keep the initial learning records separate from new work."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import asyncclick as click

from . import validation

COMPARISONS = {
    "scheduling": (("fixed", "ranked"), validation._COMMANDS - {"create", "verify"}),
    "reuse": (("fresh", "reuse"), {"prove", "solve", "formalize", "autoformalize"}),
    "learning": (("frozen", "learned"), validation._COMMANDS),
}
_profile_library = ContextVar("unity_profile_library", default=None)


class TrialError(click.ClickException):
    """Stop a controlled command if its trial settings are missing or invalid."""


def _current():
    from ..measure import _run
    return _run.get()


def condition():
    """Give the Prove condition only during a controlled Prove invocation."""
    run = _current()
    if run and run.command == "prove":
        labels = run.header.get("trial", {})
        return "E" if labels.get("comparison") else labels.get("condition")


def factor(name):
    """Return the selected setting only in a prepared comparison of this factor."""
    run = _current()
    if run and planned():
        labels = run.header["trial"]
        if labels.get("comparison") == name:
            return labels["condition"]


def planned():
    """Return true only for an invocation with a prepared study plan."""
    run = _current()
    return bool(run and "plan_sha256" in run.header.get("trial", {}))


def library():
    """Give the private library path for this invocation."""
    if (source := _profile_library.get()) is not None:
        return source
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
        if (labels.keys() - {"worker_call_limit", "plan_sha256", "comparison"} != fields | {"trial"}
                or type(labels["trial"]) is not int or labels["trial"] < 1
                or any(not isinstance(labels[k], str) or not labels[k].strip() for k in fields)):
            raise ValueError
        if "comparison" in labels:
            choices, commands = COMPARISONS[labels["comparison"]]
            if command not in commands or labels["condition"] not in choices or not labels.get("plan_sha256"):
                raise ValueError
            return labels
    except (OSError, ValueError, KeyError, TypeError):
        raise TrialError("Set UNITY_TRIAL to a JSON file with study, repository, task, condition and a positive trial number.") from None
    if command == "prove" and labels["condition"] not in {"A", "B", "C", "D", "E"}:
        raise TrialError("Select Prove condition A, B, C, D or E.")
    return labels


def _roster(command, roster, *, bind_provider=False):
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
        if bind_provider:
            rows[-1]["provider_sha256"] = validation._digest(validation._encode([a.provider, a.base_url]))
    return rows


def check_roster(roster):
    """Check the roster that the pipeline loads against the recorded roster."""
    run = _current()
    if run and (expected := run.header.get("trial", {}).get("roster")):
        if _roster(run.command, roster, bind_provider=planned()) != expected:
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


def profile(root, command, roster_path, *, bind_provider=True, source=None):
    """Read the same worker settings for preparation and execution."""
    from ..config import load_env, load_roster

    load_env(root / ".unity")
    token = _profile_library.set(source)
    try:
        roster = load_roster(roster_path, use_learned_strength=command in {"create", "verify", "optimize"})
    finally:
        _profile_library.reset(token)
    package = Path(__file__).resolve().parents[1]
    return dict(roster=_roster(command, roster, bind_provider=bind_provider), settings=_settings(command), tools_sha256=_tools(),
                prompts_sha256=validation._tree(package / "prompts"), **_versions(root))


def copy_library(source, destination):
    """Make a private copy and check its files against the source."""
    before = validation._tree(source)
    if before is None:
        destination.mkdir(mode=0o700)
    else:
        shutil.copytree(source, destination, symlinks=True)
        if before != validation._tree(destination):
            raise TrialError("The initial library changed during the copy.")


def _learning_source(labels):
    """Check both saved libraries before the first call or a continuation."""
    from ..publish import _verify_plan

    directory = Path(os.environ["UNITY_TRIAL"]).expanduser().resolve().parent
    plan = validation._record(directory / "plan.json")
    _verify_plan(plan)
    if (plan.get("comparison") != "learning" or plan["sha256"] != labels["plan_sha256"]
            or any(validation._tree(directory / name) != expected for name, expected in plan["libraries"].items())):
        raise TrialError("Restore the original plan and both learning libraries.")
    return directory / labels["condition"]


def prepare(run, original, options=None):
    """Copy the initial library once. Use a new working copy for each invocation."""

    command = run.command
    labels = _labels(command)
    first = original.get("trial", {})
    if run.header["continued"] and any(first.get(k) != v for k, v in labels.items()):
        raise TrialError("Continue with the original trial file and the original run.")
    if command == "bump":
        labels.update(_bump_inputs(options or {}, first))
    seed = run.path.parent / "initial-library"
    source = _learning_source(labels) if labels.get("comparison") == "learning" else Path.home() / ".unity/library"
    if not run.header["continued"]:
        copy_library(source, seed)
    digest = validation._tree(seed)
    if not digest or (first and first.get("library_sha256") != digest):
        raise TrialError("The initial library is missing or changed.")
    run.header["trial"] = labels
    work = library()
    shutil.copytree(seed, work, symlinks=True)
    if validation._tree(work) != digest:
        raise TrialError("The working library does not match the initial library.")
    labels.update(library_sha256=digest, **profile(run.root, command, run.root / ".unity/agents.yaml",
                                                   bind_provider=planned()))
    rows = labels["roster"]
    if command == "prove":
        size = 1 if labels["condition"] == "A" else 4
        if len(rows) != size or len({a["name"] for a in rows}) != size or sum(a["is_primary"] for a in rows) != 1:
            raise TrialError(f"Prove condition {labels['condition']} requires {size} distinct workers with one primary.")
    if "plan_sha256" in labels:
        from ..publish import check_start
        if run.header["continued"]:
            # The parser supplies defaults before the controller reads the saved run.
            # Keep explicit arguments for the plan check, even if they equal a default.
            ctx = click.get_current_context(silent=True)
            selection = run.header["selection"]
            for key, value in original["selection"].items():
                if key not in selection or (ctx and ctx.command.name == command
                        and ctx.get_parameter_source(key) == click.core.ParameterSource.DEFAULT):
                    selection[key] = value
                    if options is not None and key in options:
                        options[key] = tuple(value) if key == "modules" else value
        check_start(run, original, Path(os.environ["UNITY_TRIAL"]).expanduser().resolve().parent / "plan.json")
    if first and (labels != first or run.header["unity"] != original["unity"]):
        raise TrialError("The trial settings or Unity implementation changed. Check the original record.")


def _process_rss(rows, controller, sampler):
    """Sum one RSS sample for the controller and its visible descendants."""
    children, resident = {}, {}
    for line in rows.splitlines():
        pid, parent, kb = map(int, line.split())
        if pid in resident or kb < 0:
            raise ValueError("Invalid process sample")
        resident[pid] = kb * 1024
        if pid != sampler:
            children.setdefault(parent, []).append(pid)
    if not resident.get(controller):
        raise ValueError("No controller sample")
    seen, pending = {controller}, [controller]
    while pending:
        for child in children.get(pending.pop(), ()):
            if child in seen:
                raise ValueError("Invalid process tree")
            seen.add(child)
            pending.append(child)
    total = sum(resident[pid] for pid in seen)
    return dict(peak_rss_bytes=total, controller_peak_rss_bytes=resident[controller],
                descendants_peak_rss_bytes=total - resident[controller], peak_processes=len(seen))


def _sample_memory():
    """Read only process IDs, parent IDs and resident sizes. Exclude the sampler."""
    with subprocess.Popen(["/bin/ps", "-axo", "pid=,ppid=,rss="], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as ps:
        try:
            rows, _ = ps.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            ps.kill()
            ps.communicate()
            raise
        if ps.returncode:
            raise ValueError("Cannot read process data")
        return _process_rss(rows, os.getpid(), ps.pid)


def start_resources(run):
    """Sample simultaneous process memory only for a prepared trial."""
    if "plan_sha256" not in run.header.get("trial", {}):
        return
    stop = threading.Event()
    memory = dict(scope="sampled_controller_and_visible_descendants_rss",
                  interval_seconds=1, samples=0, failed_samples=0, peak_rss_bytes=None,
                  controller_peak_rss_bytes=None, descendants_peak_rss_bytes=None,
                  peak_processes=None)

    def sample():
        while True:
            try:
                values = _sample_memory()
                for key, value in values.items():
                    memory[key] = max(memory[key] or 0, value)
                memory["samples"] += 1
            except Exception:
                memory["failed_samples"] += 1
            if stop.wait(memory["interval_seconds"]):
                break

    worker = threading.Thread(target=sample, daemon=True, name="unity-trial-rss")
    worker.start()
    run.memory_sampler = stop, worker, memory


def stop_resources(run):
    """Stop sampling. Do not treat the largest sample as an exact peak."""
    if sampler := getattr(run, "memory_sampler", None):
        stop, worker, memory = sampler
        stop.set()
        worker.join(timeout=3)
        record = memory.copy()
        record["coverage"] = ("unknown" if not record["samples"] else
                              "partial" if worker.is_alive() or record["failed_samples"] else "sampled")
        run.timings["process_memory"] = record


_publishing = ContextVar("trial_publication", default=False)


@contextmanager
def publication():
    """Exclude normal journal closure from recovery after an interruption."""
    if not planned():
        yield
        return
    token = _publishing.set(True)
    try:
        yield
    finally:
        _publishing.reset(token)


@contextmanager
def observe(stage):
    """Measure one controller operation. Keep the original result or exception."""
    if not planned() or stage == "recovery" and _publishing.get():
        yield
        return
    timings = _current().timings
    start = monotonic()
    complete = False
    try:
        yield
        complete = True
    finally:
        timings.setdefault("operations", {}).setdefault(stage, []).append((monotonic() - start, complete))


@contextmanager
def build_time():
    """Measure the controller build after it acquires the build lock."""
    run = _current()
    if not run or "trial" not in run.header:
        yield
        return
    if planned():
        with observe("build"):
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


def _diagnostic_cause(row):
    """Group only explicit module, package or qualified declaration errors."""
    message = row.get("message")
    if not isinstance(message, str):
        return None
    match = re.fullmatch(
        r"(bad import|unknown module|unknown package|unknown identifier|unknown constant) "
        r"(['`])([^\W\d][\w']*(?:\.[^\W\d][\w']*)*)\2", message.strip(), re.IGNORECASE)
    if not match:
        return None
    kind, _, name = match.groups()
    kind = kind.lower()
    if kind in ("bad import", "unknown module"):
        if row.get("module", name) != name:
            return None
        subject = "module"
    elif kind == "unknown package":
        subject = "package"
    elif "." in name:
        subject = "declaration"
    else:
        return None
    return validation._digest(validation._encode([subject, name]))


def diagnostic_counts(resources):
    """Count each diagnostic once. Require complete evidence for a cause estimate."""
    result = dict(distinct_diagnostics=None, probable_root_causes=None, ungrouped_diagnostics=None)
    batches = [row.get("root_diagnostics") for row in resources]
    if not batches or not all(isinstance(batch, list) for batch in batches):
        return result
    result["distinct_diagnostics"] = len({key for batch in batches for key in batch})
    seen = {}
    for row, batch in zip(resources, batches):
        causes = row.get("diagnostic_causes")
        if not isinstance(causes, dict) or causes.keys() != set(batch):
            return result
        for key, cause in causes.items():
            if (not isinstance(cause, str) or not re.fullmatch("[0-9a-f]{64}", cause)
                    or seen.setdefault(key, cause) != cause):
                seen[key] = None
    result["ungrouped_diagnostics"] = sum(cause is None for cause in seen.values())
    if not result["ungrouped_diagnostics"]:
        result["probable_root_causes"] = len(set(seen.values()))
    return result


def bump_diagnostics(state, build):
    """Retain diagnostic identities and evidence for probable causes from current full builds."""
    run = _current()
    if not run or run.command != "bump" or "trial" not in run.header:
        return
    files = build["source_identity"]["files"]
    roots = set()
    causes = run.timings.setdefault("diagnostic_causes", {})
    incomplete = bool(build.get("unmapped"))
    for row in build.get("diagnostics", ()):
        if row.get("severity", "error") != "error":
            continue
        path = row.get("path")
        if (not row.get("id") or not path or path not in files
                or files[path] != state["files"].get(path, {}).get("sha256")):
            incomplete = True
            continue
        key = validation._digest(validation._encode([path, row["id"]]))
        roots.add(key)
        if causes is not None:
            cause = _diagnostic_cause(row)
            if causes.setdefault(key, cause) != cause:
                causes[key] = None
    if incomplete or (not roots and build["returncode"]):
        run.timings["diagnostic_causes"] = None
    if roots or build["returncode"] == 0:
        run.timings.setdefault("root_diagnostics", set()).update(roots)


def _retention(result, state, start, command):
    """Count only fresh checks of candidates from retained work in this invocation."""
    retained, interrupted = set(), []
    events = state["events"]
    if command == "prove":
        if len(events) >= 1000 and events[0]["timestamp"] > start:
            return
        # A preservation is a worker event. A worker can survive several merges
        # but submit just one candidate. A synchronization ends that interval.
        workers = {}
        for event in events:
            if event["timestamp"] < start:
                continue
            kind, author = event["kind"], event.get("author")
            if kind == "worker_preserved":
                workers[author] = event["decl"]
            elif kind in {"worktree_synced", "worker_refreshed"}:
                workers.pop(author, None)
                if event.get("interrupted"):
                    interrupted.append(event["elapsed_seconds"])
            elif kind == "candidate_submitted" and author in workers:
                if workers[author] == event["decl"]:
                    retained.add(event["candidate_id"])
                    workers.pop(author)
        result["interrupted_workers"] = len(interrupted)
        if all(type(n) in (float, int) and 0 <= n < float("inf") for n in interrupted):
            result["interrupted_worker_seconds"] = sum(interrupted)
    else:
        retained = {e["candidate_id"] for e in events if e["kind"] == "candidate_replayed"
                    and datetime.fromisoformat(e["at"]).timestamp() >= start}
    outcomes = []
    for cid in retained:
        check = state["candidates"][cid].get("verification") or {}
        if command == "prove":
            value = {"passed": True, "failed": False}.get(check.get("status"))
        else:
            value = check.get("passed")
        if type(value) is bool:
            outcomes.append(value)
    result.update(retained_submitted=len(retained), retained_checked=len(outcomes),
                  retained_passed=sum(outcomes), retained_unchecked=len(retained) - len(outcomes))


def _observations(result):
    """Report the scope of each observation. Do not add overlapping times."""
    result.setdefault("process_memory", None)
    result.update(synchronization_seconds=None, interrupted_worker_seconds=None, interrupted_workers=None,
                  retained_submitted=None, retained_checked=None, retained_passed=None, retained_unchecked=None,
                  recovery_seconds=None, timing_scope="observed_controller_operations_may_overlap",
                  operation_counts={}, incomplete_operations={})
    for stage, samples in result.pop("operations", {}).items():
        result["operation_counts"][stage] = len(samples)
        result["incomplete_operations"][stage] = sum(not ok for _, ok in samples)
        key = stage + "_seconds"
        # Formal candidate records already include the build. Prefer the
        # individual Lake jobs when both views of the same build are available.
        previous = (result.get(key) or 0) if stage == "verification" else 0
        result[key] = previous + sum(seconds for seconds, _ in samples)


def resources(run, target):
    """Report only observed work and times. Keep the memory scope explicit."""
    result = dict(peak_memory_bytes=None, peak_memory_scope="controller_process_lifetime",
                  build_seconds=None, verification_seconds=None,
                  retained_work=None, root_errors=None, **_versions(target))
    result.update(run.timings)
    prepared = "plan_sha256" in run.header.get("trial", {})
    if prepared:
        _observations(result)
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
            state = validation._record(unity / "forum/prove-state.json")
            events = state["events"]
            if len(events) < 1000 or events[0]["timestamp"] <= start:
                result["retained_work"] = sum(e["timestamp"] >= start and e["kind"] == "worker_preserved"
                                              for e in events)
            if prepared:
                _retention(result, state, start, run.command)
    if run.command == "optimize":
        with suppress(OSError, ValueError, KeyError, TypeError):
            state = validation._record(unity / "forum/optimize/optimize-workflow.json")
            events = state["events"]
            result["retained_work"] = sum(e["kind"] == "candidate_replayed"
                                          and datetime.fromisoformat(e["at"]).timestamp() >= start for e in events)
            if prepared:
                _retention(result, state, start, run.command)
    if run.command == "bump":
        from .runtime import _migration_errors

        roots = result.pop("root_diagnostics", None)
        if roots is not None:
            result["root_diagnostics"] = sorted(roots)
            result["root_errors"] = len(roots)
        result.update(diagnostic_counts([result]))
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
            if not prepared and builds and all(isinstance(v, (int, float)) and 0 <= v < float("inf") for v in builds):
                result["build_seconds"] = (result["build_seconds"] or 0) + sum(builds)
    return result
