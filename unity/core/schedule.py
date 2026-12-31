"""Order eligible tasks. Keep all assignment and acceptance checks in the controllers."""

import json
import math
import re
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from statistics import median
from time import monotonic

from . import trial
from .integration import consumers_of, downstream, digest

_target = ContextVar("schedule_target", default=None)


def _key(name):
    return digest(["task", name])


@contextmanager
def task(task_id):
    """Associate calls with a Prove target without changing the provider request."""
    token = _target.set(_key(task_id) if task_id else None)
    try:
        yield
    finally:
        _target.reset(token)


def _run():
    from ..measure import _run

    return _run.get()


@contextmanager
def measure(task_id):
    """Measure one verification. Keep exceptions and interruptions unchanged."""
    run = _run()
    start = monotonic()
    yield
    if run:
        run.write("check", task_sha256=_key(task_id), seconds=monotonic() - start)


def _number(value):
    """Use only finite, nonnegative observations."""
    if type(value) in (int, float, str):
        try:
            number = float(value)
            if math.isfinite(number) and 0 <= number <= 1e100:
                return number
        except (OverflowError, ValueError):
            pass


class History:
    """Keep task measurements for one run. Restore them in log order on continuation."""

    def __init__(self):
        self.since = {}
        self.turn = 0
        self.attempts = defaultdict(dict)
        self.outcomes = {}
        self.samples = defaultdict(Counter)

    def observe(self, event, row):
        """Count the last sample of each attempt once. Distinguish execution from proof failure."""
        if event == "schedule":
            for key in row["new"]:
                self.since.setdefault(key, self.turn)
            self.turn += 1
            self.since[row["task_sha256"]] = self.turn
        elif event == "check":
            seconds = _number(row["seconds"])
            if seconds is not None:
                self.samples[row["task_sha256"]].update(check=seconds, checks=1)
        elif event == "attempt" and row.get("call_id"):
            self.attempts[row["call_id"]][row["attempt_id"]] = (row["status"], _number(row["cost_usd"]))
        elif event == "call" and row["status"] != "unfinished":
            attempts = list(self.attempts.pop(row["call_id"], {}).values())
            context = row.get("context") or {}
            key = context.get("task_sha256")
            if not key and context.get("task_id"):
                key = _key(context["task_id"])
            if not key:
                return
            status = row["status"]
            if status == "returned" and attempts:
                status = attempts[-1][0]
            self.outcomes[key] = status
            if status not in {"returned", "success"}:
                return
            sample = self.samples[key]
            seconds = _number(row["seconds"])
            if seconds is not None:
                sample.update(model=seconds, calls=1)
            if attempts and all(value is not None for _, value in attempts):
                sample.update(usd=sum(value for _, value in attempts), priced=1)

    def inputs(self, key, evidence):
        """Use mean costs for completed calls. Keep an unknown amount separate from zero."""
        data = self.samples.get(key, {})
        check = _number(evidence.get("seconds"))
        if check is None and data.get("checks"):
            check = data["check"] / data["checks"]
        return dict(
            model_seconds=data["model"] / data["calls"] if data.get("calls") else None,
            cost_usd=data["usd"] / data["priced"] if data.get("priced") else None,
            check_seconds=check,
            waited=self.turn - self.since.get(key, self.turn),
        )


def _history():
    return getattr(_run(), "history", None) or History()


def _relative(value, center):
    """Compare like units only. An unknown value has the same weight as the median."""
    if value is None or center is None or value == center:
        return 1
    return 2 * value / (value + center)


def rank(ids, tasks, *, active=(), evidence=None, tier=None):
    """Rank the supplied choices. Preserve their earlier order when priorities are equal."""
    fixed = trial.factor("scheduling") == "fixed"
    history = None if fixed else _history()
    load = Counter(active)
    live = {
        name: row
        for name, row in tasks.items()
        if row.get("status") not in {"solved", "complete", "grouped", "no_improvement", "retired"}
    }
    consumers = consumers_of({name: row.get("dependencies") or () for name, row in live.items()})
    rows = {}
    for name in ids:
        rows[name] = dict(
            active=load[name],
            tier=(tier or {}).get(name, 0),
            unblocks=len(downstream(consumers, [name])) - 1,
        )
        if fixed:
            # Keep the controller's priorities and the counts for statement review.
            rows[name]["fixed_position"] = len(rows)
            continue
        item = (evidence or {}).get(name, {})
        rows[name].update(
            root=item.get("root") is True,
            verified=_number(item.get("verified")) or 0,
            failed=_number(item.get("failed")) or 0,
            **history.inputs(_key(name), item),
        )
    if fixed:
        return dict(sorted(rows.items(), key=lambda x: (x[1]["active"], x[1]["tier"])))
    centers = {}
    for key in ("cost_usd", "model_seconds", "check_seconds"):
        values = [row[key] for row in rows.values() if row[key] is not None]
        centers[key] = median(values) if values else None
    for row in rows.values():
        # A unit prior keeps new tasks eligible. Diminishing returns limit the advantage of large graphs.
        progress = (1 + row["verified"]) / (2 + row["verified"] + row["failed"])
        benefit = 1 + math.log2(1 + row["unblocks"]) + int(row["root"])
        cost = (1 + sum(_relative(row[k], value) for k, value in centers.items())) / 4
        row.update(progress=progress, relative_cost=cost, score=progress * benefit / cost + row["waited"] / 4)
    return dict(sorted(rows.items(), key=lambda x: (x[1]["active"], x[1]["tier"], -x[1]["score"])))


def record(ranked, chosen, agent_name):
    """Record the task and the reason for its selection. Update wait times only on assignment."""
    run = _run()
    if run and chosen in ranked:
        run.write(
            "schedule",
            task_sha256=_key(chosen),
            agent=agent_name,
            eligible=len(ranked),
            new=[key for name in ranked if (key := _key(name)) not in run.history.since],
            reasons=ranked[chosen],
        )


_RULES = (
    (
        "provider",
        r"provider (?:error|failure|limit|rejection)|rate.limit|quota|worker crash|invalid provider response|api (?:error|timeout)|http 429",
        "Check the saved work and the last completed step. Resume that work after the provider recovers.",
    ),
    (
        "elaboration",
        r"heartbeat|deterministic timeout|maximum recursion depth|elaboration (?:timeout|cost)|timeout at .*(?:elaborat|isDefEq)",
        "Isolate the expensive elaboration step. Simplify its expression or use a separate local lemma.",
    ),
    (
        "identifier",
        r"unknown (?:constant|identifier|declaration|namespace)|invalid field|unresolved identifier",
        "Search the local environment and the available library. Check the name, namespace and imports.",
    ),
    (
        "assumptions",
        r"(?:missing|insufficient|additional) (?:assumptions?|hypotheses|hypothesis|premises)|assumptions? (?:are )?insufficient",
        "Check the specification and its assumptions. Report the missing premise through the existing review process. Keep the original goal.",
    ),
    (
        "lemma",
        r"(?:false|disproved|invalid) (?:intermediate |auxiliary )?(?:lemma|claim)|(?:lemma|claim) (?:is )?false|counterexample to (?:the )?lemma",
        "Check the counterexample. If the lemma is false, discard it and revise the parent plan.",
    ),
    (
        "type",
        r"type mismatch|application mismatch|has type .*expected (?:to have )?type",
        "Compare the expected and actual types. Repair the local proof term or its arguments.",
    ),
    (
        "metric",
        r"metric regression|no improvement(?: found)?|did not improve",
        "Check the measured change against the baseline and the current score. Try a different optimization.",
    ),
    (
        "strategy",
        r"strategy (?:is )?(?:incorrect|failed)|failed strategy",
        "Review the failed strategy and its evidence before the next attempt.",
    ),
    (
        "tactic",
        r"tactic .*fail|failed to (?:close|synthesize|rewrite)|unsolved goals|simp made no progress|(?:simp|rw|omega|linarith|aesop) failed",
        "Inspect the remaining goals and the first failed tactic.",
    ),
)


def failure_kind(failure):
    """Classify a diagnostic. Never turn it into instructions or a verification result."""
    text = failure if isinstance(failure, str) else json.dumps(failure, default=str)
    text = text.replace("_", " ")
    return next((kind for kind, pattern, _ in _RULES if re.search(pattern, text, re.I)), None)


def advice(failure="", *, repeats=1, strategies=0, parallel=False, task_id=None):
    """Give fixed repair guidance for an existing worker turn."""
    outcome = _history().outcomes.get(_key(task_id)) if task_id else None
    if outcome == "allowance":
        return "Keep the saved work. Check the remaining local allowance before you continue."
    if outcome == "accounting":
        return "Keep the saved work. Check the local accounting records before you continue."
    kind = failure_kind(failure)
    notes = []
    if outcome in {"failed", "timeout", "quota", "rejected"}:
        notes.append(_RULES[0][2])
    if kind and kind != "provider" and repeats >= 2 and kind in {"tactic", "type"}:
        notes.append("This proof step failed again. Use a different proof method.")
    elif kind:
        notes.append(next(text for name, _, text in _RULES if name == kind))
    if kind != "provider" and (strategies >= 2 or kind == "strategy" and repeats >= 2):
        notes.append("Use a different strategy family. Check the recorded failures before you start.")
    if parallel:
        notes.append(
            "Check the active strategies. Choose an independent method or assist an existing strategy."
        )
    return " ".join(dict.fromkeys(notes))
