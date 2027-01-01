"""Prepare a study, collect a trial or compare results. Never start workers."""

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter, defaultdict
from decimal import Decimal, DecimalException
from itertools import chain, combinations, product
from pathlib import Path
from statistics import fmean, median
from time import monotonic

from . import measure
from .config import find_unity_dir
from .core import trial, validation
from .core.integration import digest

_LABELS = ("study", "repository", "task", "trial", "condition")
_REQUEST = ("command", "run_id", "invocation_id", "initial", "final", "selection", "outcome")


def _has_bump_inputs(settings):
    """Require the recorded digest of the Bump inputs."""
    value = settings.get("bump_inputs")
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _checker(root, argv):
    """Identify the executable, file arguments and options. Keep their contents private."""
    if not argv:
        return None
    executable = shutil.which(argv[0]) if "/" not in argv[0] else root / argv[0]
    if not executable:
        raise ValueError("Cannot find the independent checker")
    arguments = []
    for arg in [executable, *argv[1:]]:
        path = root / arg
        if path.is_file():
            with path.open("rb") as stream:
                arguments.append(["file", hashlib.file_digest(stream, "sha256").hexdigest()])
        else:
            arguments.append(["argument", str(arg)])
    return digest(arguments)


def _slots(plan):
    """Validate the labels. Return one slot for each required observation."""
    study, command = plan["study"], plan["command"]
    labels, trials = plan["conditions"], plan["trials"]
    tasks = [(row["repository"], row["task"]) for row in plan["tasks"]]
    if "comparison" in plan:
        if not isinstance(plan["comparison"], str):
            raise ValueError("Specify one comparison by name.")
        choices, commands = trial.COMPARISONS.get(plan["comparison"], ((), ()))
        if command not in commands or labels != list(choices) or plan.get("provider_comparison"):
            raise ValueError("Select one supported comparison and its two conditions in order.")
    if (command not in validation._COMMANDS or type(trials) is not int or trials < 1
            or not isinstance(labels, list) or len(set(labels)) != len(labels) or len(labels) < 2
            or not tasks or len(tasks) != len(set(tasks))
            or any(not isinstance(x, str) or not x.strip() for x in chain([study], labels, *tasks))
            or command == "prove" and "comparison" not in plan and set(labels) - set("ABCDE")):
        raise ValueError("Invalid trial plan")
    return [(repo, name, n, label) for (repo, name), n, label in product(tasks, range(1, trials+1), labels)]


def _budget(roster):
    """Count dollars only when every worker has an enforced Claude allowance."""
    if roster and all(a["backend"] == "claude_code" and measure._cost(a["budget"]) is not None for a in roster):
        return sum(Decimal(str(a["budget"])) for a in roster)


def _checker_id():
    """Bind the installed checker, its Unity dependencies and the Python executable."""
    return digest([validation.implementation_sha256(), _checker(Path.cwd(), [sys.executable])])


def _input(initial, selection):
    """Bind the original project and the exact command selection."""
    return digest([{k: v for k, v in initial.items() if k != "result"}, selection])


def _allowance(spec):
    """Select one comparison basis. Do not infer a missing allowance."""
    calls, dollars = spec.get("worker_call_limit"), measure._cost(spec.get("budget_usd"))
    if type(calls) is int and calls > 0 and "budget_usd" not in spec:
        return dict(worker_call_limit=calls)
    if "worker_call_limit" not in spec and dollars and Decimal(dollars) > 0:
        return dict(budget_usd=format(Decimal(dollars).normalize(), "f"))
    raise ValueError("Supply one positive worker call limit or Claude dollar allowance")


def _profiles(spec, base, root, libraries):
    """Freeze effective settings. Keep credentials and local paths out of the plan."""
    command = spec["command"]
    if set(spec["rosters"]) != set(spec["conditions"]):
        raise ValueError("Supply a roster for every condition")
    library = validation._tree(Path.home() / ".unity/library") or digest({})
    rows = {}
    for label, filename in spec["rosters"].items():
        # load_env adds project variables. Never carry those variables to a different project.
        previous = dict(os.environ)
        try:
            source = libraries.get(label)
            row = trial.profile(root, command, (base / filename).resolve(), source=source)
        finally:
            for key in os.environ.keys() - previous.keys():
                del os.environ[key]
        roster = row["roster"]
        if command == "prove" and len(roster) != (1 if label == "A" else 4):
            raise ValueError("Use one worker for A and four for B through E")
        if not row["lean"] or not roster or sum(a["is_primary"] for a in roster) != 1:
            raise ValueError("Check the toolchain and the primary worker")
        if "budget_usd" in spec and (_budget(roster) != Decimal(str(spec["budget_usd"]))
                                     or any(Decimal(str(a["budget"])) <= 0 for a in roster)):
            raise ValueError("The roster does not enforce the planned dollar allowance")
        row["library_sha256"] = (validation._tree(source) or digest({})) if source else library
        if "comparison" in spec:
            row["comparison"] = spec["comparison"]
        if "worker_call_limit" in spec:
            row["worker_call_limit"] = spec["worker_call_limit"]
        rows[label] = row
    if "comparison" in spec:
        controls = [{k: v for k, v in row.items() if not libraries or k != "library_sha256"}
                    for row in rows.values()]
        if controls[0] != controls[1]:
            raise ValueError("Use the same roster, strengths and settings for both conditions.")
    return rows


def _prepare_task(spec, item, base, output, libraries, reviews):
    """Read one project. Do not start a worker or execute a reference."""
    from .benchmark import requirements, review_cases

    command = spec["command"]
    root, path = [(base / item[k]).resolve() for k in ("project", "reference")]
    if (output.is_relative_to(root) or path.is_relative_to(root) or not (root / ".unity").is_dir()
            or item.keys() - {"repository", "task", "project", "reference", "bump_options", "timing"}):
        raise ValueError("Check the project and keep references and study files outside it")
    raw = validation._read(path)
    reference = json.loads(raw, object_pairs_hook=validation._object)
    required = requirements(command, reference)
    # Do not disclose the pair identifiers, order, answers or other reference items.
    cases = [case for row in reference["items"] if row["kind"] == "review_pair" for case in review_cases(row)]
    reviews.append(sorted(cases, key=lambda case: case["id"]))
    initial = validation.snapshot(root, command)
    if initial["revision"] != reference["revision"] or initial.get("bump"):
        raise ValueError("Use the initial project revision before migration")
    profiles = _profiles(spec, base, root, libraries)
    if command == "bump":
        options = item.get("bump_options", {})
        if set(options) - {"dependency_values", "lake_options", "required_checks"}:
            raise ValueError("Unknown migration option")
        for row in profiles.values():
            row.update(trial._bump_inputs(options, {}))
    elif "bump_options" in item:
        raise ValueError("Only Bump takes migration options")
    if "timing" in item:
        timing = item["timing"]
        if (command != "optimize" or set(timing) != {"pairs", "program"} or type(timing["pairs"]) is not int
                or timing["pairs"] < 2 or not isinstance(timing["program"], list) or not timing["program"]
                or not all(isinstance(arg, str) and arg for arg in timing["program"])):
            raise ValueError("Optimize timing requires a program and at least two pairs")
        timing = dict(pairs=timing["pairs"], program_sha256=_checker(root, timing["program"]))
    else:
        timing = None
    return dict(repository=item["repository"], task=item["task"], revision=initial["revision"],
                input_sha256=_input(initial, reference["selection"]), reference_sha256=validation._digest(raw),
                requirements=required,
                settings={k: digest(v) for k, v in profiles.items()}, timing=timing)


def prepare(spec_path, output):
    """Save a fixed study and numbered trial files without changing the projects."""
    spec_path, output = spec_path.resolve(), output.resolve()
    spec = validation._record(spec_path)
    slots = _slots(spec)
    if (spec.keys() - {"study", "command", "tasks", "conditions", "trials", "seed", "rosters",
                       "worker_call_limit", "budget_usd", "provider_comparison", "comparison", "learned_library"}
            or type(spec.get("seed")) is not int or type(spec.get("provider_comparison", False)) is not bool):
        raise ValueError("Check study fields, the integer seed and the provider comparison flag")
    rng = random.Random(spec["seed"])
    rng.shuffle(slots)
    allowance = _allowance(spec)
    libraries = {}
    if spec.get("comparison") == "learning":
        learned = spec.get("learned_library")
        if not isinstance(learned, str) or not learned.strip():
            raise ValueError("Specify a library saved after the earlier tasks.")
        saved = spec_path.parent / learned
        if saved.is_symlink() or not saved.is_dir():
            raise ValueError("Specify the directory of the saved library.")
        libraries = dict(frozen=Path.home() / ".unity/library", learned=saved.resolve())
        if any(output.is_relative_to(path) for path in libraries.values()):
            raise ValueError("Keep the prepared study outside both library directories.")
        hashes = {k: validation._tree(path) or digest({}) for k, path in libraries.items()}
        if hashes["frozen"] == hashes["learned"]:
            raise ValueError("The learning comparison requires two different libraries.")
    elif "learned_library" in spec:
        raise ValueError("Use learned_library only for a learning comparison.")
    reviews = []
    tasks = [_prepare_task(spec, t, spec_path.parent, output, libraries, reviews) for t in spec["tasks"]]
    plan = dict(schema=2, **{k: spec[k] for k in ("study", "command", "conditions", "trials", "seed")},
                provider_comparison=spec.get("provider_comparison", False), **allowance,
                tasks=tasks, order=[list(s) for s in slots], unity=measure._implementation(), checker_sha256=_checker_id())
    if "comparison" in spec:
        plan["comparison"] = spec["comparison"]
    if libraries:
        plan["libraries"] = hashes
    plan["sha256"] = digest(plan)
    output.mkdir(mode=0o700)
    for label, source in libraries.items():
        trial.copy_library(source, output / label)
        if validation._tree(output / label) != hashes[label]:
            raise ValueError("A library changed during study preparation.")
    (output / "plan.json").write_bytes(validation._encode(plan) + b"\n")
    for i, cases in enumerate(reviews, 1):
        if cases:
            material = dict(reference_sha256=tasks[i-1]["reference_sha256"], items=cases)
            (output / f"reviews-{i:05}.json").write_bytes(validation._encode(material) + b"\n")
    for i, slot in enumerate(slots, 1):
        labels = dict(zip(_LABELS, [spec["study"], *slot], strict=True), plan_sha256=plan["sha256"])
        if "comparison" in plan:
            labels["comparison"] = plan["comparison"]
        if "worker_call_limit" in allowance:
            labels.update(allowance)
        (output / f"trial-{i:05}.json").write_bytes(validation._encode(labels) + b"\n")
    return plan


def _verify_plan(plan):
    """Require the prepared identities and the original trial order."""
    if (plan["schema"] != 2 or plan["sha256"] != digest({k: v for k, v in plan.items() if k != "sha256"})):
        raise ValueError("The study plan changed")
    slots = _slots(plan)
    if plan.get("comparison") == "learning":
        libraries = plan["libraries"]
        if (not isinstance(libraries, dict) or set(libraries) != {"frozen", "learned"}
                or any(not isinstance(v, str) or not re.fullmatch("[a-f0-9]{64}", v) for v in libraries.values())
                or libraries["frozen"] == libraries["learned"]):
            raise ValueError("Invalid learning library identities")
    random.Random(plan["seed"]).shuffle(slots)
    if [list(s) for s in slots] != plan["order"]:
        raise ValueError("The trial order changed")
    _allowance(plan)


def _task(plan, labels, settings, unity, original):
    """Match the trial to one planned input, worker configuration and repetition."""
    key = [labels[k] for k in _LABELS[1:]]
    if (labels["study"] != plan["study"] or type(labels["trial"]) is not int or key not in plan["order"]
            or settings.get("plan_sha256") != plan["sha256"] or unity != plan["unity"]):
        raise ValueError("The trial is outside the study plan")
    task = next(row for row in plan["tasks"] if [row["repository"], row["task"]] == key[:2])
    actual = {k: v for k, v in settings.items() if k != "plan_sha256"}
    if (settings.get("comparison") != plan.get("comparison")
            or plan.get("comparison") == "learning" and settings.get("library_sha256") != plan["libraries"][key[-1]]
            or task["input_sha256"] != original or task["settings"][key[-1]] != digest(actual)
            or settings.get("worker_call_limit") != plan.get("worker_call_limit")
            or "budget_usd" in plan and _budget(settings["roster"]) != Decimal(plan["budget_usd"])):
        raise ValueError("The trial inputs, workers or allowance changed")
    return task


def check_start(run, first, path):
    """Check the initial project once. Check the same plan at each continuation."""
    try:
        plan = validation._record(path)
        _verify_plan(plan)
        header = first if run.header["continued"] else run.header
        labels = run.header["trial"]
        if (run.command != plan["command"] or plan["checker_sha256"] != _checker_id()
                or any(digest(header["selection"].get(k)) != digest(v) for k, v in run.header["selection"].items())):
            raise ValueError("The command, selection or checker changed")
        position = plan["order"].index([labels[k] for k in _LABELS[1:]]) + 1
        if Path(os.environ["UNITY_TRIAL"]).expanduser().resolve().name != f"trial-{position:05}.json":
            raise ValueError("The trial number and file differ")
        _task(plan, labels, {k: v for k, v in labels.items() if k not in _LABELS}, run.header["unity"],
              _input(header["initial"], header["selection"]))
    except (OSError, KeyError, ValueError, TypeError, AttributeError, StopIteration, DecimalException) as exc:
        raise trial.TrialError("Cannot match this command to the prepared study. Check the plan and inputs.") from exc


def _controls(report):
    """Use the actual initial inputs and the recorded configuration across continuation."""
    first, *later = report["invocations"]
    trial = first.get("trial")
    if not trial:
        raise ValueError("This run has no publication record")
    issues = []
    if any(not row["continued"] or row.get("trial") != trial or row["unity"] != first["unity"] for row in later):
        issues.append("changed_settings")
    if not report["history_complete"]:
        issues.append("incomplete_history")
    initial = report["initial"] or {}
    if not initial.get("revision") or not initial.get("files_sha256") or not first["unity"].get("files_sha256"):
        issues.append("missing_identity")
    if not all(trial.get(key) for key in ("roster", "library_sha256", "prompts_sha256", "tools_sha256",
                                         "settings", "lean")):
        issues.append("missing_controls")
    if report["command"] == "bump" and not _has_bump_inputs(trial):
        issues.append("missing_bump_inputs")
    if "worker_call_limit" in trial:
        limit = trial["worker_call_limit"]
        if type(limit) is not int or limit < 1 or len(report["calls"]) > limit:
            issues.append("invalid_call_limit")
    # A declared allowance is comparable only when the provider enforces it.
    roster = trial.get("roster") or []
    names = {a["name"] for a in roster}
    if len(names) != len(roster) or (report["command"] == "prove" and
                                    len(roster) != (1 if trial["condition"] == "A" else 4)):
        issues.append("invalid_roster")
    settings = {a["name"]: (a["backend"], a["model"]) for a in roster}
    if any(settings.get(row["agent"]) != (row["backend"], row["model"])
           for row in report["calls"] + report["attempts"]):
        issues.append("unexpected_worker")
    budget = _budget(roster)
    if budget is None:
        issues.append("unknown_budget")
    return dict(unity=first["unity"], input_sha256=_input(initial, report["selection"]),
                initial_revision=initial.get("revision"), budget_usd=format(budget.normalize(), "f") if budget is not None else None,
                settings={k: v for k, v in trial.items() if k not in _LABELS}, issues=issues)


def _comparisons(report):
    """Count partial observations separately from checks of all predicted unaffected tasks."""
    result = Counter()
    for row in report["impact"]["comparisons"]:
        verdict = row["comparison"]
        if verdict == "match" and (not row.get("compared") or row["compared"] != len(row["unaffected"])):
            verdict = "partial"
        result[verdict] += 1
    return dict(result)


def _check(root, report, checker, edits, history):
    """Check only the recorded decision. Bind the checker and learning settings to this request."""
    if not checker:
        return dict(status="unknown", reason="unchecked"), None
    fingerprint = _checker(root, checker)
    request = {k: report[k] for k in _REQUEST}
    request["publication"] = dict(history_sha256=history, checker_sha256=fingerprint, human_edits=edits)
    if report["outcome"] != "completed" or report["evidence_status"] != "current":
        return dict(status="unknown", reason="no_current_approval"), fingerprint
    check = validation.validate(root, request, checker)
    if _checker(root, checker) != fingerprint:
        check = dict(status="unknown", reason="changed_checker")
    return check, fingerprint


def _study_check(root, report, task, plan, reference, evidence, edits, history):
    """Run the installed validator only for an explicit, matching reference."""
    fingerprint = plan["checker_sha256"]
    if not reference:
        return dict(status="unknown", reason="unchecked"), None
    if report["outcome"] != "completed" or report["evidence_status"] != "current":
        return dict(status="unknown", reason="no_current_approval"), fingerprint
    reference = Path(reference).resolve()
    argv = [sys.executable, "-I", str(Path(__file__).with_name("benchmark.py").resolve()), str(reference)]
    if evidence:
        evidence = Path(evidence).resolve()
        argv.extend(["--evidence", str(evidence)])
    try:
        if (fingerprint != _checker_id() or reference.is_relative_to(root)
                or validation._digest(validation._read(reference)) != task["reference_sha256"]):
            return dict(status="unknown", reason="changed_reference"), fingerprint
        external = validation._digest(validation._read(evidence)) if evidence else None
        request = {k: report[k] for k in _REQUEST}
        request["publication"] = dict(history_sha256=history, checker_sha256=fingerprint, human_edits=edits,
                                      reference_sha256=task["reference_sha256"], plan_sha256=plan["sha256"],
                                      evidence_sha256=external)
        result = validation.validate(root, request, argv, required=task["requirements"])
        if (fingerprint != _checker_id() or validation._digest(validation._read(reference)) != task["reference_sha256"]
                or evidence and validation._digest(validation._read(evidence)) != external):
            return dict(status="unknown", reason="changed_inputs"), fingerprint
        return dict(result, evidence_sha256=external, revision=report["final"]["revision"],
                    reference_sha256=task["reference_sha256"], invocation_id=report["invocation_id"]), fingerprint
    except (OSError, ValueError):
        return dict(status="unknown", reason="missing_inputs"), fingerprint


def _timed_copy(root, snapshot, program, program_sha256):
    """Measure a fresh checkout and the same checkout with its build products."""
    samples = {"cold": None, "warm": None}
    with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryFile() as stream:
        work = Path(folder).resolve()
        subprocess.run(["git", "archive", snapshot["revision"]], cwd=root, stdout=stream, check=True)
        stream.seek(0)
        with tarfile.open(fileobj=stream) as archive:
            archive.extractall(work, filter="data")
        if validation._tree(work, project=True) != snapshot["files_sha256"]:
            return samples
        for mode in samples:
            if _checker(work, program) != program_sha256:
                break
            start = monotonic()
            result = subprocess.run(program, cwd=work, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL)
            seconds = monotonic() - start
            if result.returncode or validation._tree(work, project=True) != snapshot["files_sha256"]:
                break
            samples[mode] = seconds
    return samples


def _timing(root, report, task, program):
    """Alternate the two revisions. Never infer a duration for a failed measurement."""
    settings = task["timing"]
    if program and "/" not in program[0]:
        executable = shutil.which(program[0])
        if not executable:
            raise ValueError("Cannot find the timing program")
        program = [str(Path(executable).absolute()), *program[1:]]
    if not settings or _checker(root, program) != settings["program_sha256"]:
        raise ValueError("Use the planned Optimize timing program")
    if (report["outcome"] != "completed" or report["evidence_status"] != "current"
            or validation.snapshot(root, "optimize") != report["final"]):
        return None
    samples = []
    for i in range(settings["pairs"]):
        pair = {}
        for side in (("initial", "final") if i % 2 == 0 else ("final", "initial")):
            if _checker(root, program) != settings["program_sha256"]:
                raise ValueError("The timing program changed")
            try:
                pair[side] = _timed_copy(root, report[side], program, settings["program_sha256"])
            except (OSError, subprocess.SubprocessError, tarfile.TarError, ValueError):
                pair[side] = {"cold": None, "warm": None}
        samples.append(pair)
    if (_checker(root, program) != settings["program_sha256"]
            or validation.snapshot(root, "optimize") != report["final"]):
        raise ValueError("The timing inputs changed")
    distributions = {}
    for mode in ("cold", "warm"):
        differences = [p["final"][mode] - p["initial"][mode] for p in samples
                       if all(values[mode] is not None for values in p.values())]
        distributions[mode] = dict(paired_seconds=differences, missing=len(samples)-len(differences),
                                   median_seconds=median(differences) if differences else None)
    return dict(**settings, samples=samples, **distributions,
                scope="Fresh Git archive, then the same directory. Host caches and other processes are shared.")


_REUSE_DECISIONS = ("reuse", "invalidate", "cold", "unknown", "fresh")
_REUSE_COUNTS = ("invocations", "missing_invocations", "incomplete_histories", "matched_reuse", "false_acceptances",
                 "changed_successes", "compared_invalidations", "unnecessary_invalidations",
                 "cross_revision", "cross_invocation", "unknown_revision", "unknown_invocation",
                 "projection_disagreements", "projection_unavailable")
_REUSE_TIMES = ("fresh_ns", "lookup_ns", "comparison_ns", "estimated_gross_savings_ns")


def _reuse_summary(counts):
    """Report observed counts. Keep estimates separate from time spent on the checks."""
    def rate(n, total):
        return dict(numerator=n, denominator=total, rate=n / total if total else None)

    decisions = {k: counts[k] for k in _REUSE_DECISIONS}
    disagreements = counts["false_acceptances"] + counts["changed_successes"]
    compared = counts["matched_reuse"] + disagreements
    invalidations = counts["compared_invalidations"]
    proposals = decisions["reuse"] + decisions["invalidate"]
    unavailable = proposals - compared - invalidations
    if (compared > decisions["reuse"] or not counts["unnecessary_invalidations"] <= invalidations <= decisions["invalidate"]
            or any(counts["cross_" + k] + counts["unknown_" + k] > proposals for k in ("revision", "invocation"))
            or counts["projection_disagreements"] + counts["projection_unavailable"] > sum(decisions.values())
            or counts["missing_invocations"] > counts["invocations"]):
        raise ValueError("Inconsistent comparison counts")
    timing = {}
    for key in _REUSE_TIMES:
        observed, missing = counts[key, "observed"], counts[key, "missing"]
        if (observed + missing > counts["matched_reuse"] if key == "estimated_gross_savings_ns"
                else observed + missing != sum(decisions.values())):
            raise ValueError("Inconsistent timing counts")
        value = counts[key, "ns"] if observed else None
        partial = missing or counts["missing_invocations"] or counts["missing_trials"] or counts["incomplete_histories"]
        timing[key] = dict(observed=observed, missing=missing, observed_ns=value,
                           total_ns=None if partial else value)
    return dict(schema=1, events=sum(decisions.values()), decisions=decisions, timing=timing,
                missing_trials=counts["missing_trials"], compared_reuse=compared,
                disagreements=disagreements, unavailable=unavailable,
                rates=dict(false_acceptance=rate(counts["false_acceptances"], compared),
                           unnecessary_invalidation=rate(counts["unnecessary_invalidations"], invalidations)),
                **{k: counts[k] for k in _REUSE_COUNTS})


def _reuse_study(rows, *, complete=True):
    """Count each proposed decision once. The current check always runs."""
    counts = Counter(invocations=len(rows), incomplete_histories=int(not complete))
    for row in rows:
        study = row.get("reuse_study")
        if (not isinstance(study, dict) or type(study.get("schema")) is not int
                or study["schema"] != 1 or not isinstance(study.get("events"), list)):
            counts["missing_invocations"] += 1
            continue
        for event in study["events"]:
            if not isinstance(event, dict):
                event = {}
            decision = event.get("decision")
            if decision not in _REUSE_DECISIONS:
                decision = "unknown"
            counts[decision] += 1
            projection = event.get("projection_matches")
            counts["projection_disagreements"] += projection is False
            counts["projection_unavailable"] += type(projection) is not bool
            passed, matches = event.get("fresh_passed"), event.get("matches")
            if decision in ("reuse", "invalidate"):
                for key in ("revision", "invocation"):
                    changed = event.get("cross_" + key)
                    counts["cross_" + key] += changed is True
                    counts["unknown_" + key] += type(changed) is not bool
                if type(matches) is bool and type(passed) is bool and (passed or not matches):
                    if decision == "invalidate":
                        counts["compared_invalidations"] += 1
                        counts["unnecessary_invalidations"] += matches
                    elif matches:
                        counts["matched_reuse"] += 1
                    elif passed:
                        counts["changed_successes"] += 1
                    else:
                        counts["false_acceptances"] += 1
            for key in _REUSE_TIMES:
                if key == "estimated_gross_savings_ns":
                    if decision != "reuse" or passed is not True or matches is not True or projection is not True:
                        continue
                    value = event.get("fresh_ns")
                else:
                    value = event.get(key)
                if type(value) is int and value >= 0:
                    counts[key, "observed"] += 1
                    counts[key, "ns"] += value
                else:
                    counts[key, "missing"] += 1
    return _reuse_summary(counts)


def _pool_reuse(group):
    """Pool event counts before computing rates. Keep missing trials visible."""
    counts = Counter()
    for row in group:
        if row is None:
            counts["missing_trials"] += 1
            continue
        study = row.get("reuse_study")
        size = len(row["invocations"])
        try:
            part = Counter({key: study[key] for key in _REUSE_COUNTS})
            for key in _REUSE_DECISIONS:
                part[key] = study["decisions"][key]
            for key in _REUSE_TIMES:
                timing = study["timing"][key]
                for field in ("observed", "missing"):
                    part[key, field] = timing[field]
                if timing["observed"]:
                    part[key, "ns"] = timing["observed_ns"]
            if (type(study["schema"]) is not int or any(type(n) is not int or n < 0 for n in part.values())
                    or part["invocations"] != size or part["incomplete_histories"] > 1
                    or _reuse_summary(part) != study):
                raise ValueError
            counts.update(part)
        except (KeyError, TypeError, ValueError):
            counts["invocations"] += size
            counts["missing_invocations"] += size
    return _reuse_summary(counts)


def _observations(report, result):
    """Keep retries separate from calls. Include failures and incomplete observations."""
    for key in ("calls", "attempts"):
        counts = Counter(row.get("provider_outcome") or "unknown" for row in report[key])
        result["provider_" + key] = dict(counts)
        result["failed_" + key] = sum(n for k, n in counts.items()
                                       if k not in ("success", "empty_success", "unknown", "interrupted",
                                                    "allowance", "accounting"))
    rows = report["invocations"]
    reused = Counter()
    for row in rows:
        record = row.get("reuse")
        if not record:
            reused["missing_invocations"] += 1
            continue
        if row.get("trial", {}).get("comparison") == "reuse":
            for kind in ("fresh", "reused"):
                reused[kind] += sum(c[kind] for c in record["counts"].values())
        for comparison in record["comparisons"]:
            key = {True: "matched", False: "disagreed", None: "unavailable"}[comparison["matches"]]
            reused[key] += comparison["reused"]
    if reused["disagreed"]:
        result["alerts"].append("reuse_disagreement")
    result["reuse"] = dict(reused)
    resources = [row.get("resources") or {} for row in rows]
    totals = {}
    for key in ("synchronization_seconds", "interrupted_worker_seconds", "recovery_seconds",
                "retained_submitted", "retained_unchecked", "interrupted_workers",
                "retained_checked", "retained_passed", "build_seconds", "verification_seconds"):
        values = [r.get(key) for r in resources]
        totals[key] = sum(values) if None not in values else None
    checked, passed = totals["retained_checked"], totals["retained_passed"]
    totals["retained_pass_rate"] = passed / checked if checked and passed is not None else None
    result["observations"] = totals


def capture(root, command, run_id=None, *, human_edits=None, checker=None, plan=None, reference=None,
            evidence=None, time_command=None):
    """Save a trial before the project changes. Never use a previous trial's check."""
    if human_edits is not None and (type(human_edits) is not int or human_edits < 0):
        raise ValueError("Supply a nonnegative number of human edits")
    root = root.resolve()
    report = measure.report(root, command, run_id)
    controls = _controls(report)
    rows = report["invocations"]
    labels = {k: rows[0]["trial"][k] for k in _LABELS}
    history = digest([rows, report["calls"], report["attempts"]])
    prepared = "plan_sha256" in controls["settings"]
    if (prepared != (plan is not None) or prepared and checker is not None or evidence and not reference
            or not prepared and (reference or time_command)):
        raise ValueError("Use the original plan and --check-reference only for prepared trials")
    if prepared:
        _verify_plan(plan)
        if command != plan["command"]:
            raise ValueError("Wrong study command")
        task = _task(plan, labels, controls["settings"], controls["unity"], controls["input_sha256"])
        check, controls["checker_sha256"] = _study_check(
            root, report, task, plan, reference, evidence, human_edits, history)
        timing = _timing(root, report, task, time_command) if time_command else None
    else:
        check, controls["checker_sha256"] = _check(root, report, checker, human_edits, history)
    if report["outcome"] == "completed" and report["evidence_status"] != "current":
        controls["issues"].append("stale_or_missing_evidence")
    if (checker or reference or time_command) and report["outcome"] == "completed" and report["evidence_status"] == "current":
        latest = measure.report(root, command, report["run_id"])
        if (latest["evidence_status"] != "current" or latest["invocations"] != rows
                or latest["calls"] != report["calls"] or latest["attempts"] != report["attempts"]):
            raise ValueError("The trial changed during the check")
    statuses = Counter(attempt["status"] for attempt in report["attempts"])
    interruptions = sum(statuses[k] for k in ("cancelled", "stopped", "interrupted"))
    failure_types = ("failed", "timeout", "rejected", "quota")
    calls = Counter(call["status"] for call in report["calls"])
    comparisons = _comparisons(report)
    alerts = []
    if check["status"] == "fail":
        alerts.append("independent_disagreement")
    if comparisons.get("disagreement"):
        alerts.append("dependency_disagreement")
    result = dict(schema=1, **labels, command=command, run_id=report["run_id"],
                  controls=controls, outcome=report["outcome"], evidence_status=report["evidence_status"],
                  final_revision=(report["final"] or {}).get("revision"),
                  history_sha256=history, independent=check, alerts=alerts, comparisons=comparisons,
                  human_edits=human_edits, cost_usd=report["cost_usd"], known_cost_usd=report["known_cost_usd"],
                  seconds=report["seconds"], usage=report["usage"], call_statuses=dict(calls),
                  attempt_statuses=dict(statuses),
                  failed_calls=sum(calls[k] for k in failure_types),
                  failed_attempts=sum(statuses[k] for k in failure_types), interrupted_attempts=interruptions,
                  invocations=[dict(invocation_id=row["invocation_id"], outcome=row["outcome"],
                                    seconds=row["seconds"], resources=row.get("resources")) for row in rows])
    for invocation, row in zip(result["invocations"], rows):
        if "terminal_outcome" in row:
            invocation["terminal_outcome"] = row["terminal_outcome"]
    if "terminal_outcome" in rows[-1]:
        result["terminal_outcome"] = rows[-1]["terminal_outcome"]
    if command == "bump":
        resources = [row.get("resources") or {} for row in rows]
        counts = trial.diagnostic_counts(resources)
        result["root_errors"] = counts["distinct_diagnostics"]
        if any("distinct_diagnostics" in row for row in resources):
            result.update(counts)
    if prepared:
        result.update(schema=2, reference_sha256=task["reference_sha256"], timing=timing,
                      position=plan["order"].index([labels[k] for k in _LABELS[1:]]) + 1)
        _observations(report, result)
        if plan.get("comparison") == "reuse" and any("reuse_study" in row for row in rows):
            result["reuse_study"] = _reuse_study(rows, complete=report["history_complete"])
    record = dict(result, sha256=digest(result))
    path = measure._directory(root, command, report["run_id"]) / f"publication-{record['sha256']}.json"
    try:
        with path.open("xb") as stream:
            stream.write(validation._encode(record) + b"\n")
    except FileExistsError:
        pass
    if validation._record(path) != record:
        raise ValueError("The saved trial differs from the collected result")
    return record


def _profile(worker):
    """Identify a worker independently of the team size and the primary role."""
    return digest({k: v for k, v in worker.items() if k not in ("name", "budget", "is_primary")})


def _basis(a, b):
    """Separate pairs by the enforced allowance and the type of team."""
    settings = [r["controls"]["settings"] for r in (a, b) if r]
    calls = any("worker_call_limit" in row for row in settings)
    mixed = any(len({_profile(w) for w in row.get("roster") or []}) > 1 for row in settings)
    return ("equal_calls" if calls else "equal_dollars"), mixed


def _matched(a, b, *, providers=False, learning=False):
    """Require equal allowances. Only Prove A can change the number of workers."""
    if not a or not b:
        return ["missing_trial"]
    left, right = a["controls"], b["controls"]
    issues = set(left["issues"] + right["issues"])
    for key in ("input_sha256", "unity", "checker_sha256"):
        if left[key] != right[key]:
            issues.add(key)
    if not left["checker_sha256"]:
        issues.add("unchecked")
    configs = [dict(row["settings"]) for row in (left, right)]
    if learning:
        # _verify_record has already checked each library against this exact plan.
        for config in configs:
            config.pop("library_sha256")
    basis, mixed = _basis(a, b)
    if basis == "equal_calls":
        limits = [row.get("worker_call_limit") for row in configs]
        if any(type(n) is not int or n < 1 for n in limits) or limits[0] != limits[1]:
            issues.add("worker_call_limit")
        else:
            issues.discard("unknown_budget")
    elif left["budget_usd"] != right["budget_usd"]:
        issues.add("budget_usd")
    elif left["budget_usd"] is None:
        issues.add("unknown_budget")
    if a["command"] == "bump" and not all(map(_has_bump_inputs, configs)):
        issues.add("missing_bump_inputs")
    if providers:
        # The plan already binds each roster. Only provider-specific fields can vary here.
        for config in configs:
            config["roster"] = [{k: v for k, v in w.items() if k not in
                                 ("model", "backend", "endpoint_sha256", "effort", "provider_sha256")}
                                for w in config["roster"]]
    if a["command"] == "prove" and "A" in (a["condition"], b["condition"]):
        solo, team = (config.pop("roster", []) for config in
                      (configs if a["condition"] == "A" else reversed(configs)))
        if mixed and len(solo) == 1:
            team = [w for w in team if w.get("name") and w["name"] == solo[0].get("name")]
            if basis == "equal_calls":
                team = [w for w in team if w.get("budget") == solo[0].get("budget")]
        if len(solo) != 1 or not any(_profile(w) == _profile(solo[0]) for w in team):
            issues.add("settings")
    if configs[0] != configs[1]:
        issues.add("settings")
    return sorted(issues)


def _confirmed(record):
    """Count an autonomous result only when it has current independent support."""
    if record is None:
        return None
    if record["outcome"] in ("failed", "stopped", "timeout", "interrupted", "cancelled", "rejected",
                              "quota", "allowance", "accounting", "exhausted", "blocked", "returned"):
        return 0
    if record["outcome"] == "completed":
        if record["human_edits"] or record["independent"]["status"] == "fail":
            return 0
        if (not (set(record["controls"]["issues"]) - {"unknown_budget"})
                and record["human_edits"] == 0 and record["evidence_status"] == "current"
                and record["independent"]["status"] == "pass"):
            return 1


def _estimate(deltas, *, single_repository=True):
    """Average paired repeats first. Resample tasks only for a single-repository plan."""
    repositories = defaultdict(list)
    for (repository, task), values in deltas.items():
        repositories[repository].append(fmean(values))
    means = {key: fmean(values) for key, values in sorted(repositories.items())}
    sample = list(means.values())
    by_task = single_repository and len(means) == 1 and len(deltas) > 1
    units = sorted(next(iter(repositories.values()))) if by_task else sample
    interval = None
    if len(units) > 1:
        rng = random.Random(0)
        draws = sorted(fmean(rng.choices(units, k=len(units))) for _ in range(2000))
        interval = [draws[49], draws[1949]]
    return dict(pairs=sum(map(len, deltas.values())), repositories=means,
                mean=fmean(sample) if sample else None, interval_95=interval,
                **(dict(interval_unit="task", tasks=len(units)) if by_task else {}))


def _verify_record(plan, record):
    """Reject an observation from another task, reference, position or inspection."""
    controls = record["controls"]
    task = _task(plan, record, controls["settings"], controls["unity"], controls["input_sha256"])
    check = record["independent"]
    if (record["reference_sha256"] != task["reference_sha256"] or controls["initial_revision"] != task["revision"]
            or controls["checker_sha256"] not in (None, plan["checker_sha256"])
            or record["position"] != plan["order"].index([record[k] for k in _LABELS[1:]]) + 1):
        raise ValueError("The result does not match the trial")
    if check["status"] != "unknown" or "items" in check:
        if (not controls["checker_sha256"] or not validation._REVISION.fullmatch(record["final_revision"])
                or record["final_revision"] != check["revision"]
                or check["reference_sha256"] != task["reference_sha256"]
                or check["invocation_id"] != record["invocations"][-1]["invocation_id"]
                or check["status"] != validation.item_status(check.get("items"), task["requirements"])):
            raise ValueError("The independent check is incomplete")
    if record["timing"] is not None and (not task["timing"] or any(
            record["timing"].get(k) != v for k, v in task["timing"].items())):
        raise ValueError("The timing method changed")


def _study_summary(group, planned_reviews, pairs=0, claims=0):
    """Include failed runs in the cost. Report missing reviewer decisions separately."""
    correct = Counter()
    decisions = Counter()
    theorems = 0
    for row in group:
        if not row:
            continue
        for item in row["independent"].get("items", []):
            if item["kind"] == "theorem" and _confirmed(row) == 1:
                theorems += 1
            if item["kind"] == "review" and item["actual"] != "unknown":
                correct[item["expected"], item["actual"]] += 1
            if item["kind"] == "review_pair":
                for key in ("original", "changed"):
                    decisions[key, item[key]] += 1
            if item["kind"] == "claim":
                decisions["claim", item["status"]] += 1
    costs = [measure._cost(r["cost_usd"]) if r else None for r in group]
    complete = all(_confirmed(r) is not None for r in group) and None not in costs
    per_theorem = str(sum(map(Decimal, costs)) / theorems) if complete and theorems else None
    good = correct["pass", "pass"] + correct["pass", "fail"]
    bad = correct["fail", "pass"] + correct["fail", "fail"]
    extra = {}
    if pairs:
        known = sum(decisions[key, s] for key in ("original", "changed") for s in ("pass", "fail"))
        extra["paired_reviews"] = dict(planned_pairs=pairs, detected=decisions["changed", "fail"],
                                       missed_changes=decisions["changed", "pass"],
                                       false_rejections=decisions["original", "fail"],
                                       accepted_originals=decisions["original", "pass"],
                                       missing_decisions=2*pairs-known)
    if claims:
        passed, failed = decisions["claim", "pass"], decisions["claim", "fail"]
        extra["claims"] = dict(planned=claims, passed=passed, failed=failed, unknown=claims-passed-failed)
    return dict(confirmed_theorems=theorems, cost_per_theorem_usd=per_theorem, **extra,
                reviewers=dict(valid=good, invalid=bad, unknown=planned_reviews-good-bad,
                               detected=correct["fail", "fail"], false_rejections=correct["pass", "fail"],
                               detection_rate=correct["fail", "fail"] / bad if bad else None,
                               false_rejection_rate=correct["pass", "fail"] / good if good else None))


_PRIMARY = ("confirmed", "cost_usd", "seconds")
_RSS = ("peak_rss_bytes", "controller_peak_rss_bytes", "descendants_peak_rss_bytes")
_DURATIONS = ("build", "verification", "synchronization", "recovery")
_TIMING = ("cold_delta_seconds", "warm_delta_seconds")
_RETAINED = ("retained_submitted", "retained_checked", "retained_passed", "retained_unchecked", "retained_pass_rate")
_INTERRUPTED = ("interrupted_workers", "interrupted_worker_seconds")
_COUNTS = ("human_edits", "failed_calls", "failed_attempts", "interrupted_attempts")
_DIAGNOSTICS = ("root_errors", "distinct_diagnostics", "probable_root_causes", "ungrouped_diagnostics")


def _analysis_metrics(command, timings):
    """Keep the same columns when all trials in a condition are missing."""
    metrics = [*_COUNTS, "independent_pass", *_RSS, *sorted(measure._TOKENS)]
    metrics.extend(name + "_seconds" for name in _DURATIONS)
    if command in ("prove", "optimize"):
        metrics.extend(("retained_work", *_RETAINED))
    if command == "prove":
        metrics.extend(_INTERRUPTED)
    if command == "bump":
        metrics.extend(_DIAGNOSTICS)
    if timings:
        metrics.extend(_TIMING)
    return metrics


def _analysis_values(row):
    """Read one trial. Keep unknown observations separate from measured zeros."""
    resources = [inv.get("resources") or {} for inv in row.get("invocations", [])]
    memory = [r.get("process_memory") or {} for r in resources]
    samples = [m for m in memory if m.get("samples", 0) > 0]
    complete = samples and len(samples) == len(memory) and all(m.get("coverage") == "sampled" for m in samples)
    coverage = "sampled" if complete else "partial" if samples else "unknown"
    values = {k: row.get(k) for k in _COUNTS}
    values["independent_pass"] = {"pass": 1, "fail": 0}.get(row["independent"]["status"])
    values.update({k: (row.get("usage") or {}).get(k) for k in sorted(measure._TOKENS)})
    for kind in ("calls", "attempts"):
        if (row.get("provider_" + kind) or {}).get("unknown"):
            values["failed_" + kind] = None
    for key in _RSS:
        values[key] = max(m[key] for m in samples) if complete and all(m.get(key) is not None for m in samples) else None
    if row["command"] == "bump":
        values.update({key: row.get(key) for key in _DIAGNOSTICS})
    if row["command"] in {"prove", "optimize"}:
        retained = [r.get("retained_work") for r in resources]
        values["retained_work"] = sum(retained) if retained and None not in retained else None
    observations = row.get("observations") or {}
    for name in _DURATIONS:
        key = name + "_seconds"
        parts = [r.get(key) for r in resources]
        value = observations.get(key)
        if not observations and parts and None not in parts:
            value = sum(parts)
        if any((r.get("incomplete_operations") or {}).get(name) for r in resources):
            value = None
        values[key] = value
    values.update({k: observations.get(k) for k in _INTERRUPTED + _RETAINED})
    passed, checked = values["retained_passed"], values["retained_checked"]
    if any(n is not None and (type(n) is not int or n < 0) for n in (passed, checked)) or (
            passed is not None and checked is not None and passed > checked):
        raise ValueError("Invalid counts for retained candidates")
    values["retained_pass_rate"] = passed / checked if checked and passed is not None else None
    if "incomplete_history" in row["controls"]["issues"]:
        coverage = "partial" if samples else "unknown"
        for key in values.keys() - {"independent_pass", "human_edits"}:
            values[key] = None
    for key, value in values.items():
        if value is not None and (type(value) not in (int, float) or not 0 <= value < math.inf):
            raise ValueError(f"Invalid measurement for {key}")
    return values, coverage


def _analysis_group(group, extra, timings, trials, measurements):
    """Count all planned trials. Pool only candidates with a recorded check."""
    counters = defaultdict(Counter)
    passed = checked = observed = 0
    columns = defaultdict(list)
    durations = {"cold": [], "warm": []}
    for row in group:
        if row is None:
            counters["independent"]["missing"] += 1
            counters["memory_coverage"]["missing"] += 1
            continue
        values, coverage = _analysis_values(row)
        measurements[row["run_id"]] = values
        counters["memory_coverage"][coverage] += 1
        counters["independent"][row["independent"]["status"]] += 1
        counters["issues"].update(row["controls"]["issues"])
        for key in ("provider_calls", "provider_attempts", "reuse"):
            counters[key].update(row.get(key) or {})
        for inv in row.get("invocations", []):
            counters["invocation_outcomes"][inv["outcome"]] += 1
            if "terminal_outcome" in inv:
                counters["terminal_outcomes"][inv["terminal_outcome"]] += 1
            for key in ("operation_counts", "incomplete_operations"):
                counters[key].update((inv.get("resources") or {}).get(key) or {})
        if values.get("retained_checked") is not None and values.get("retained_passed") is not None:
            observed += 1
            checked += values["retained_checked"]
            passed += values["retained_passed"]
        timing = row.get("timing") if timings else None
        if timing:
            samples = timing["samples"]
            if len(samples) != timing["pairs"]:
                raise ValueError("Wrong number of timing samples")
            for mode, distribution in durations.items():
                differences = []
                for sample in samples:
                    x, y = (sample[side][mode] for side in ("initial", "final"))
                    if any(t is not None and (type(t) not in (int, float) or not 0 <= t < math.inf) for t in (x, y)):
                        raise ValueError("Invalid timing sample")
                    if x is not None and y is not None:
                        differences.append(y - x)
                distribution.extend(differences)
                values[mode + "_delta_seconds"] = median(differences) if differences else None
        for key in extra:
            if values.get(key) is not None:
                columns[key].append(values[key])
        for key in ("cost_usd", "seconds"):
            if row[key] is not None:
                columns[key].append(float(row[key]))
    summary = dict(counters)
    summary["measurements"] = {}
    for key in ("cost_usd", "seconds", *extra):
        planned = len(timings) * trials if key in _TIMING else len(group)
        data = columns[key]
        summary["measurements"][key] = dict(observed=len(data), missing=planned - len(data),
                                             median=median(data) if data else None)
    if "retained_checked" in extra:
        summary["retained"] = dict(observed=observed, checked=checked if observed else None,
                                   passed=passed if observed else None, pass_rate=passed / checked if checked else None)
    if timings:
        count = sum(timings.values()) * trials
        summary["timing"] = {mode: dict(planned=count, missing=count - len(values), paired_seconds=values)
                             for mode, values in durations.items()}
    return summary


def analyze(plan, records):
    """Compare outcomes and resources. Read only the supplied study records."""
    return _compare(plan, records, analysis=True)


def compare(plan, records):
    """Compare planned pairs. Report missing records, unconfirmed results and disagreements."""
    return _compare(plan, records, analysis=False)


def _compare(plan, records, *, analysis):
    """Use the same trial validation, matching and weighting for both reports."""
    study, command = plan["study"], plan["command"]
    labels, trials = plan["conditions"], plan["trials"]
    tasks = [(row["repository"], row["task"]) for row in plan["tasks"]]
    single = len({repo for repo, _ in tasks}) == 1
    prepared = plan.get("schema") == 2
    if prepared:
        _verify_plan(plan)
    elif "comparison" in plan:
        raise ValueError("A controlled comparison requires a prepared plan.")
    providers = prepared and plan["provider_comparison"]
    expected = set(_slots(plan))
    indexed, ids, alerts = {}, set(), []
    for row in records:
        key = (row["repository"], row["task"], row["trial"], row["condition"])
        if (type(row["schema"]) is not int or row["schema"] != (2 if prepared else 1) or row["study"] != study
                or row["command"] != command or key not in expected
                or type(row["trial"]) is not int or key in indexed or row["run_id"] in ids
                or digest({k: v for k, v in row.items() if k != "sha256"}) != row["sha256"]):
            raise ValueError("Unexpected, duplicate or damaged trial")
        if prepared:
            _verify_record(plan, row)
        ids.add(row["run_id"])
        indexed[key] = row
        if row["alerts"]:
            alerts.append(dict(run_id=row["run_id"], reasons=row["alerts"]))
    summary, contrasts, measurements = {}, [], {}
    timings, extra = {}, []
    if analysis:
        reuse_study = plan.get("comparison") == "reuse" and any("reuse_study" in row for row in indexed.values())
        if prepared:
            timings = {(t["repository"], t["task"]): t["timing"]["pairs"] for t in plan["tasks"] if t["timing"]}
        extra = _analysis_metrics(command, timings)
    for label in labels:
        group = [indexed.get(key) for key in sorted(expected) if key[-1] == label]
        values = Counter(map(_confirmed, group))
        count = len(group)
        summary[label] = dict(planned=count, confirmed=values[1], unsuccessful=values[0],
                              unknown=values[None], missing=group.count(None),
                              bounds=[values[1]/count, (values[1]+values[None])/count],
                              outcomes=dict(Counter(r["outcome"] for r in group if r)))
        if prepared:
            kinds = Counter(item["kind"] for task in plan["tasks"] for item in task["requirements"])
            summary[label].update(_study_summary(group, kinds["review"] * trials, kinds["review_pair"] * trials,
                                                 kinds["claim"] * trials))
        if analysis:
            summary[label]["analysis"] = _analysis_group(group, extra, timings, trials, measurements)
            if reuse_study:
                summary[label]["analysis"]["reuse_study"] = _pool_reuse(group)
    metrics = (*_PRIMARY, *extra)
    for left, right in combinations(labels, 2):
        groups = defaultdict(lambda: ([], {key: defaultdict(list) for key in metrics}))
        matched, timed = Counter(), Counter()
        for pair, n in product(tasks, range(1, trials+1)):
            a, b = (indexed.get((*pair, n, label)) for label in (left, right))
            basis, mixed = _basis(a, b)
            if prepared:
                basis = "equal_calls" if "worker_call_limit" in plan else "equal_dollars"
            excluded, effects = groups[basis, mixed]
            reasons = _matched(a, b, providers=providers, learning=plan.get("comparison") == "learning")
            if reasons:
                excluded.append(dict(repository=pair[0], task=pair[1], trial=n, reasons=reasons))
                continue
            if analysis:
                matched[basis, mixed] += 1
                if pair in timings:
                    timed[basis, mixed] += 1
            for metric, effect in effects.items():
                if metric in _PRIMARY:
                    x, y = (_confirmed(row) if metric == "confirmed" else row[metric] for row in (a, b))
                else:
                    x, y = (measurements[row["run_id"]].get(metric) for row in (a, b))
                if x is not None and y is not None:
                    delta = float(Decimal(str(y)) - Decimal(str(x)))
                    if math.isfinite(delta):
                        effect[pair].append(delta)
        for (basis, mixed), (excluded, effects) in sorted(groups.items()):
            contrasts.append(dict(left=left, right=right, basis=basis, mixed_team=mixed, excluded=excluded,
                                  **{key: _estimate(effects[key], single_repository=single) for key in _PRIMARY}))
            if prepared:
                contrasts[-1]["provider_comparison"] = providers
                if "comparison" in plan:
                    contrasts[-1]["comparison"] = plan["comparison"]
            if analysis:
                count = matched[basis, mixed]
                resources = {k: _estimate(effects[k], single_repository=single) for k in extra}
                missing = {k: count - contrasts[-1][k]["pairs"] for k in _PRIMARY}
                for key, estimate in resources.items():
                    eligible = timed[basis, mixed] if key in _TIMING else count
                    missing[key] = eligible - estimate["pairs"]
                contrasts[-1]["analysis"] = dict(matched=count, missing=missing, measurements=resources)
    return dict(plan=plan, summary=summary, contrasts=contrasts, alerts=sorted(alerts, key=lambda a: a["run_id"]),
                missing=sorted(expected - indexed.keys()), records=sorted(row["sha256"] for row in indexed.values()))


def main():
    """Collect one trial or compare saved records. Only an explicit check runs an external command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    setup = commands.add_parser("prepare")
    setup.add_argument("spec", type=Path)
    setup.add_argument("output", type=Path)
    collect = commands.add_parser("capture")
    collect.add_argument("command", choices=sorted(validation._COMMANDS))
    collect.add_argument("--run-id")
    collect.add_argument("--human-edits", type=int)
    collect.add_argument("--plan", type=Path)
    collect.add_argument("--check-reference", type=Path)
    collect.add_argument("--evidence", type=Path)
    collect.add_argument("--time-command", nargs=argparse.REMAINDER)
    collect.add_argument("--check", nargs=argparse.REMAINDER)
    for action in ("compare", "analyze"):
        report = commands.add_parser(action)
        report.add_argument("plan", type=Path)
        report.add_argument("records", type=Path, nargs="*")
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            result = prepare(args.spec, args.output)
        elif args.action == "capture":
            directory = find_unity_dir()
            if not directory or args.check == [] or args.time_command == []:
                parser.error("Supply a Unity project and a command after --check")
            result = capture(directory.parent, args.command, args.run_id, human_edits=args.human_edits,
                             checker=args.check, plan=validation._record(args.plan.resolve()) if args.plan else None,
                             reference=args.check_reference, evidence=args.evidence, time_command=args.time_command)
        else:
            command = analyze if args.action == "analyze" else compare
            result = command(validation._record(args.plan.resolve()),
                             [validation._record(path.resolve()) for path in args.records])
    except (ValueError, KeyError, AttributeError, TypeError, OSError, DecimalException, subprocess.SubprocessError, trial.TrialError) as exc:
        parser.error(f"Cannot use trial evidence ({type(exc).__name__}). {exc}")
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
