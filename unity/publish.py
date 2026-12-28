"""Collect one controlled trial or compare a planned set of trials. Never start workers."""

import argparse
import hashlib
import json
import math
import random
import re
import shutil
from collections import Counter, defaultdict
from decimal import Decimal, DecimalException
from itertools import chain, combinations, product
from pathlib import Path
from statistics import fmean

from . import measure
from .config import find_unity_dir
from .core import validation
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
    priced = all(a["backend"] == "claude_code" and measure._cost(a["budget"]) is not None for a in roster)
    budget = sum(Decimal(str(a["budget"])) for a in roster) if priced and roster else None
    if budget is None:
        issues.append("unknown_budget")
    inputs = {k: v for k, v in initial.items() if k != "result"}
    return dict(unity=first["unity"], input_sha256=digest([inputs, report["selection"]]),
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


def capture(root, command, run_id=None, *, human_edits=None, checker=None):
    """Save a trial before the project changes. Never use a previous trial's check."""
    if human_edits is not None and (type(human_edits) is not int or human_edits < 0):
        raise ValueError("Supply a nonnegative number of human edits")
    root = root.resolve()
    report = measure.report(root, command, run_id)
    controls = _controls(report)
    rows = report["invocations"]
    labels = {k: rows[0]["trial"][k] for k in _LABELS}
    history = digest([rows, report["calls"], report["attempts"]])
    check, controls["checker_sha256"] = _check(root, report, checker, human_edits, history)
    if report["outcome"] == "completed" and report["evidence_status"] != "current":
        controls["issues"].append("stale_or_missing_evidence")
    if checker and report["outcome"] == "completed" and report["evidence_status"] == "current":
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
    if command == "bump":
        roots = [(row.get("resources") or {}).get("root_diagnostics") for row in rows]
        result["root_errors"] = (len({key for batch in roots for key in batch})
                                 if all(isinstance(batch, list) for batch in roots) else None)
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


def _matched(a, b):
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
                              "quota", "returned"):
        return 0
    if record["outcome"] == "completed":
        if record["human_edits"] or record["independent"]["status"] == "fail":
            return 0
        if (not (set(record["controls"]["issues"]) - {"unknown_budget"})
                and record["human_edits"] == 0 and record["evidence_status"] == "current"
                and record["independent"]["status"] == "pass"):
            return 1


def _estimate(deltas):
    """Average repeats within tasks, then tasks within repositories. Resample repositories."""
    repositories = defaultdict(list)
    for (repository, task), values in deltas.items():
        repositories[repository].append(fmean(values))
    means = {key: fmean(values) for key, values in sorted(repositories.items())}
    sample = list(means.values())
    interval = None
    if len(sample) > 1:
        rng = random.Random(0)
        draws = sorted(fmean(rng.choices(sample, k=len(sample))) for _ in range(2000))
        interval = [draws[49], draws[1949]]
    return dict(pairs=sum(map(len, deltas.values())), repositories=means,
                mean=fmean(sample) if sample else None, interval_95=interval)


def compare(plan, records):
    """Compare planned pairs. Report missing records, unconfirmed results and disagreements."""
    study, command = plan["study"], plan["command"]
    labels, trials = plan["conditions"], plan["trials"]
    tasks = [(row["repository"], row["task"]) for row in plan["tasks"]]
    if (command not in validation._COMMANDS or type(trials) is not int or trials < 1
            or not isinstance(labels, list) or len(set(labels)) != len(labels) or len(labels) < 2
            or not tasks or len(tasks) != len(set(tasks))
            or any(not isinstance(x, str) or not x.strip() for x in chain([study], labels, *tasks))
            or command == "prove" and set(labels) - set("ABCDE")):
        raise ValueError("Invalid trial plan")
    expected = {(repo, task, n, label) for (repo, task), n, label in product(tasks, range(1, trials+1), labels)}
    indexed, ids, alerts = {}, set(), []
    for row in records:
        key = (row["repository"], row["task"], row["trial"], row["condition"])
        if (type(row["schema"]) is not int or row["schema"] != 1 or row["study"] != study
                or row["command"] != command or key not in expected
                or type(row["trial"]) is not int or key in indexed or row["run_id"] in ids
                or digest({k: v for k, v in row.items() if k != "sha256"}) != row["sha256"]):
            raise ValueError("Unexpected, duplicate or damaged trial")
        ids.add(row["run_id"])
        indexed[key] = row
        if row["alerts"]:
            alerts.append(dict(run_id=row["run_id"], reasons=row["alerts"]))
    summary, contrasts = {}, []
    for label in labels:
        group = [indexed.get(key) for key in sorted(expected) if key[-1] == label]
        values = Counter(map(_confirmed, group))
        count = len(group)
        summary[label] = dict(planned=count, confirmed=values[1], unsuccessful=values[0],
                              unknown=values[None], missing=group.count(None),
                              bounds=[values[1]/count, (values[1]+values[None])/count],
                              outcomes=dict(Counter(r["outcome"] for r in group if r)))
    for left, right in combinations(labels, 2):
        groups = defaultdict(lambda: ([], {key: defaultdict(list) for key in ("confirmed", "cost_usd", "seconds")}))
        for pair, n in product(tasks, range(1, trials+1)):
            a, b = (indexed.get((*pair, n, label)) for label in (left, right))
            excluded, effects = groups[_basis(a, b)]
            reasons = _matched(a, b)
            if reasons:
                excluded.append(dict(repository=pair[0], task=pair[1], trial=n, reasons=reasons))
                continue
            for metric, effect in effects.items():
                x, y = (_confirmed(row) if metric == "confirmed" else row[metric] for row in (a, b))
                if x is not None and y is not None:
                    delta = float(Decimal(str(y)) - Decimal(str(x)))
                    if math.isfinite(delta):
                        effect[pair].append(delta)
        for (basis, mixed), (excluded, effects) in sorted(groups.items()):
            contrasts.append(dict(left=left, right=right, basis=basis, mixed_team=mixed, excluded=excluded,
                                  **{key: _estimate(effect) for key, effect in effects.items()}))
    return dict(plan=plan, summary=summary, contrasts=contrasts, alerts=sorted(alerts, key=lambda a: a["run_id"]),
                missing=sorted(expected - indexed.keys()), records=sorted(row["sha256"] for row in indexed.values()))


def main():
    """Collect one trial or compare saved records. Only an explicit check runs an external command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    collect = commands.add_parser("capture")
    collect.add_argument("command", choices=sorted(validation._COMMANDS))
    collect.add_argument("--run-id")
    collect.add_argument("--human-edits", type=int)
    collect.add_argument("--check", nargs=argparse.REMAINDER)
    compare_parser = commands.add_parser("compare")
    compare_parser.add_argument("plan", type=Path)
    compare_parser.add_argument("records", type=Path, nargs="*")
    args = parser.parse_args()
    try:
        if args.action == "capture":
            directory = find_unity_dir()
            if not directory or args.check == []:
                parser.error("Supply a Unity project and a command after --check")
            result = capture(directory.parent, args.command, args.run_id, human_edits=args.human_edits,
                             checker=args.check)
        else:
            result = compare(validation._record(args.plan.resolve()),
                             [validation._record(path.resolve()) for path in args.records])
    except (ValueError, KeyError, AttributeError, TypeError, OSError, DecimalException) as exc:
        parser.error(f"Cannot use trial evidence ({type(exc).__name__}). {exc}")
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
