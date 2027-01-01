"""Record pipeline measurements. Run an independent check only on explicit request."""

import argparse
import asyncio
import fcntl
import json
import os
import re
import subprocess
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from decimal import Decimal, DecimalException, localcontext
from pathlib import Path
from time import monotonic_ns, time_ns
from uuid import uuid4

from .artifacts import _atomic_write
from .config import find_unity_dir
from .core import contract, impact, schedule, trial, validation

_run = ContextVar("measurement", default=None)
_call = ContextVar("worker_call", default=None)
_ID = re.compile(r"[0-9]{19}-[0-9a-f]{32}")
_TOKENS = {"input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens",
           "cache_creation_input_tokens", "cache_read_input_tokens", "total_tokens"}


def status(error):
    """Classify the exception. Do not save its text."""
    from .core.spawn import FailedTurn, ProviderLimit

    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, KeyboardInterrupt):
        return "interrupted"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ProviderLimit):
        return error.reason
    return "rejected" if isinstance(error, FailedTurn) else "failed"


def record_terminal(command, outcome):
    """Keep the decision from this controller. Ignore earlier result files."""
    run = _run.get()
    if run and run.command == command:
        run.terminal_outcome = outcome


def _duration(start):
    return (monotonic_ns() - start) / 1e9


def _cost(value):
    if type(value) not in (int, str, float, Decimal):
        return None
    with localcontext(), suppress(ValueError, DecimalException):
        number = Decimal(str(value))
        if number.is_finite() and 0 <= number:
            return str(number)


def _usage(values):
    if isinstance(values, dict):
        counts = {}
        for key, value in values.items():
            if isinstance(key, str) and type(value) is int and value >= 0:
                name = re.sub(r"([A-Z])", r"_\1", key).lower()
                if name in _TOKENS:
                    counts[name] = value
        return counts or None


def _snapshot(root, command):
    with suppress(Exception):
        return validation.snapshot(root, command)


def _implementation():
    """Identify installed code and prompts even when Git metadata is absent."""
    package = Path(__file__).resolve().parent
    identity = {"revision": None, "files_sha256": None}
    with suppress(OSError):
        identity["files_sha256"] = validation.implementation_sha256()
    if (package.parent / ".git").exists():
        with suppress(OSError, subprocess.SubprocessError):
            identity["revision"] = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=package.parent, text=True,
                stderr=subprocess.DEVNULL, timeout=5).strip()
    return identity


def _latest(base, resume):
    """Keep a rejected fresh command visible without replacing the run it could not start."""
    paths = (p for d in base.iterdir() if _ID.fullmatch(d.name) and not d.is_symlink()
             for p in d.glob("*.jsonl") if _ID.fullmatch(p.stem))
    for path in sorted(paths, key=lambda p: p.stem, reverse=True):
        if resume and path.stem == path.parent.name:
            rows = _rows(path)
            next(rows, None)
            if next(rows, {}).get("rejected_start"):
                continue
        return path.parent.name


def _directory(root, command, run_id=None, *, resume=False):
    if command not in validation._COMMANDS:
        raise ValueError("Unknown command")
    base = root / ".unity/logs/measure" / command
    if base.resolve() != base:
        raise ValueError("Redirected measurement directory")
    if run_id is None and base.is_dir():
        run_id = _latest(base, resume)
    if run_id is None:
        return None
    if not _ID.fullmatch(run_id) or (base / run_id).is_symlink():
        raise ValueError("Invalid run identifier")
    return base / run_id


def _append(path, row, *, durable=False):
    data = validation._encode(row) + b"\n"
    if path.parent.resolve() != path.parent:
        raise ValueError("Redirected measurement directory")
    flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags if durable else flags | os.O_CREAT, 0o600)
    try:
        if os.write(fd, data) != len(data):
            raise OSError("Incomplete measurement")
        if durable:
            os.fsync(fd)
    finally:
        os.close(fd)


class _Run:
    """Keep the records of concurrent workers and individual invocations separate."""

    def __init__(self, root, command, options):
        self.root, self.command = root, command
        self.start = monotonic_ns()
        self.active = set()
        self.terminal_outcome = None
        self.prove_check = None
        self.timings = {}
        self.reserved = None
        self.count = 0
        resume = bool(options.get("continue_"))
        invocation = f"{time_ns():019d}-{uuid4().hex}"
        directory = _directory(root, command, None if resume else invocation, resume=resume)
        if directory is None:
            directory = _directory(root, command, invocation)
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / (invocation + ".jsonl")
        self.history = schedule.History()
        if resume and command not in {"create", "verify"}:
            try:
                _load(directory, command, history=self.history)
            except Exception:
                # Partial history cannot establish the cost of a task.
                self.history = schedule.History()
        selection = {k: options[k] for k in ("targets", "project_scope", "metric", "version", "modules")
                     if options.get(k) is not None}
        self.initial = _snapshot(root, command)
        self.header = dict(command=command, run_id=directory.name, invocation_id=invocation,
                           started_ns=time_ns(), continued=resume, initial=self.initial,
                           selection=selection, unity=_implementation())
        self.reuse = contract.Reuse() if self.header["unity"]["files_sha256"] else None

    def begin(self, options=None):
        """Require a complete initial record before a controlled command can start."""
        original = {}
        if self.header["continued"]:
            with suppress(Exception):
                original = next(_rows(self.path.parent / (self.header["run_id"] + ".jsonl")))
        if "UNITY_TRIAL" in os.environ:
            trial.prepare(self, original, options)
            if self.reuse is not None and trial.factor("reuse"):
                self.header["study_project_sha256"] = contract.digest(str(self.root.resolve()))
                self.header["reuse_study"] = None
                previous = ()
                if self.header["continued"]:
                    with suppress(Exception):
                        previous, _, _ = _load(self.path.parent, self.command)
                self.reuse.study = contract.ReuseStudy(self.header, previous)
            if self.header["trial"].get("worker_call_limit") and not self.header["continued"]:
                _atomic_write(self.path.parent / "worker-calls.json", b'{"ids":[]}')
            self.count = 1
            _append(self.path, dict(event="start", seq=1, **self.header))
            if trial.planned():
                with suppress(Exception):
                    trial.start_resources(self)
        elif "trial" in original or (self.path.parent / "initial-library").exists():
            raise trial.TrialError("Set UNITY_TRIAL to the original trial file before continuation.")
        else:
            self.write("start", **self.header)

    def start_call(self, fields):
        """Reserve one call before dispatch. Include all invocations and all worker roles."""
        limit = self.header.get("trial", {}).get("worker_call_limit")
        if limit is None:
            self.write("call", **fields, status="unfinished", seconds=None)
            return
        from .core.spawn import ProviderLimit
        directory = self.path.parent
        ledger = directory / "worker-calls.json"
        try:
            # The original header remains in place when the ledger is replaced.
            with validation._open(directory / (directory.name + ".jsonl")) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                ids = validation._record(ledger)["ids"]
                if not isinstance(ids, list):
                    raise ValueError("Invalid worker call count")
                if ids != self.reserved:
                    # Recheck the history on continuation and after a concurrent reservation.
                    rows, calls, _ = _load(directory, self.command)
                    if (any(row.get("trial") != self.header["trial"] for row in rows)
                            or sorted(ids) != sorted(c["call_id"] for c in calls)):
                        raise ValueError("Incomplete call history")
                if len(ids) >= limit:
                    raise ProviderLimit("The trial worker call limit is exhausted.", reason="allowance")
                self.reserved = None
                _append(self.path, dict(event="call", seq=self.count + 1, **fields, status="unfinished",
                                        seconds=None), durable=True)
                self.count += 1
                ids.append(fields["call_id"])
                _atomic_write(ledger, validation._encode(dict(ids=ids)))
                self.reserved = ids
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ProviderLimit("Cannot verify or save the trial worker call count.", reason="accounting") from exc

    def write(self, event, **fields):
        self.count += 1
        with suppress(Exception):
            self.history.observe(event, fields)
            if event == "check" and "trial" in self.header:
                self.timings["verification_seconds"] = self.timings.get("verification_seconds", 0) + fields["seconds"]
        with suppress(Exception):
            _append(self.path, dict(event=event, seq=self.count, **fields))

    def finish(self, outcome, error=None):
        if "plan_sha256" in self.header.get("trial", {}):
            with suppress(Exception):
                trial.stop_resources(self)
        for meter in list(self.active):
            meter.finish(outcome or "unknown", error=error)
        final = _snapshot(self.root, self.command)
        target = self.root
        bump = (final or {}).get("bump")
        if bump:
            target = target / ".unity/bump" / bump["run_id"] / "target"
        rejected = (outcome is not None and self.count == 1 and
                    (final == self.initial or bump and bump == (self.initial or {}).get("bump")))
        if (target / ".unity/stop-requested").exists():
            outcome = "stopped"
        elif outcome == "failed" and self.terminal_outcome in ("rejected", "exhausted", "blocked", "stopped"):
            outcome = self.terminal_outcome
        elif outcome is None:
            approved = ((final or {}).get("result") or {}).get("approved")
            outcome = "completed" if approved else "returned"
        evidence = dependencies = None
        with suppress(Exception):
            original = self.path.parent / (self.header["run_id"] + ".jsonl")
            first = self.header if original == self.path else next(_rows(original))
            context = {}
            evidence = validation.evidence(self.root, self.command, first, dict(self.header, outcome=outcome),
                                           final, context=context)
            if evidence and outcome == "completed":
                dependencies = impact.capture(final, evidence, **context, prove_check=self.prove_check)
        extra = {}
        if self.terminal_outcome is not None:
            extra["terminal_outcome"] = self.terminal_outcome
        if self.reuse is not None:
            with suppress(Exception):
                extra["reuse"] = self.reuse.comparisons()
            if hasattr(self.reuse, "study"):
                with suppress(Exception):
                    extra["reuse_study"] = self.reuse.study.record()
        if "trial" in self.header:
            with suppress(Exception):
                extra["resources"] = trial.resources(self, target)
        self.write("end", outcome=outcome, seconds=_duration(self.start), final=final, **extra,
                   rejected_start=bool(rejected), evidence=evidence, dependencies=dependencies)


@contextmanager
def record(command, cwd, options):
    """Require trial setup only for controlled runs. Keep ordinary measurements optional."""
    run = None
    try:
        directory = find_unity_dir(cwd)
        if directory:
            run = _Run(directory.parent, command, options)
    except Exception:
        pass
    token = _run.set(run)
    error = None
    try:
        if not run and "UNITY_TRIAL" in os.environ:
            raise trial.TrialError("Cannot open the trial record. Check the project directory.")
        if run:
            try:
                run.begin(options)
            except trial.TrialError:
                raise
            except Exception:
                if "UNITY_TRIAL" in os.environ:
                    raise trial.TrialError("Cannot prepare the trial. Check the library, roster and log directory.") from None
        try:
            yield
        except BaseException as exc:
            error = exc
            raise
        finally:
            if run:
                with suppress(Exception):
                    run.finish(status(error) if error is not None else None, error)
    finally:
        _run.reset(token)


def record_prove_check(root, checked):
    """Keep only hashes of the declarations that passed the final Prove check."""
    run = _run.get()
    if run and run.command == "prove":
        with suppress(Exception):
            if run.root == root.resolve():
                run.prove_check = (validation._identity(run.root), {
                    impact.digest(["task", name]): impact.digest(result) for name, result in checked.items()})


def _worker(agent):
    return {"agent": getattr(agent, "name", None), "backend": getattr(agent, "backend", None),
            "model": getattr(agent, "model", None)}


def _provider_outcome(outcome, error=None, output=None):
    """Separate an empty success from a missing response. Never save response text."""
    if outcome == "success":
        return "success" if output else "empty_success"
    if outcome in ("stopped", "cancelled", "interrupted"):
        return "interrupted"
    if outcome in ("unknown", "returned"):
        return "invalid_response"
    return getattr(error, "provider_outcome", "worker_crash" if outcome == "failed" else outcome)


@contextmanager
def call(agent, log_context=None, *, stats=None):
    """Group all retries of a worker call. Keep prompts and credentials out of the log."""
    run = _run.get()
    start = monotonic_ns()
    fields = {**_worker(agent), "call_id": uuid4().hex}
    if isinstance(log_context, dict):
        fields["context"] = {k: log_context[k] for k in ("run_id", "phase", "task_id") if k in log_context}
    if run and run.command == "prove" and schedule._target.get():
        fields.setdefault("context", {})["task_sha256"] = schedule._target.get()
    if run:
        run.start_call(fields)
    token = _call.set(fields)
    outcome = "returned"
    error = None
    try:
        yield
    except BaseException as exc:
        error = exc
        outcome = status(exc)
        raise
    finally:
        _call.reset(token)
        if run:
            for meter in list(run.active):
                if meter.fields["call_id"] == fields["call_id"]:
                    meter.finish(outcome if outcome != "returned" else "unknown", error=error)
        if error is not None or "provider_outcome" not in fields:
            fields["provider_outcome"] = _provider_outcome(outcome, error)
        if stats is not None:
            stats.setdefault(agent.name, {})["provider_outcome"] = fields["provider_outcome"]
        if run:
            run.write("call", **fields, status=outcome, seconds=_duration(start))


class attempt:
    """Save the latest cumulative sample for one provider session."""

    def __init__(self, agent):
        self.run = _run.get()
        self.call = _call.get()
        if self.run:
            self.start = monotonic_ns()
            self.fields = dict(_worker(agent), call_id=(self.call or {}).get("call_id"), attempt_id=uuid4().hex,
                               cost_usd=None, known_cost_usd=None, usage=None, turns=None)
            self.run.active.add(self)
            self.pending()

    def pending(self):
        """Keep the known subtotal until the provider reports the next charge."""
        if self.run:
            self.fields.update(cost_usd=None, usage=None)
            self.run.write("attempt", **self.fields, status="unfinished", seconds=None)

    def sample(self, *, cost=None, usage=None, turns=None):
        """Replace a cumulative sample. Never add it to the previous sample."""
        if self.run:
            with suppress(Exception):
                amount = _cost(cost)
                if amount is not None:
                    self.fields["known_cost_usd"] = amount
                self.fields.update(cost_usd=amount, usage=_usage(usage),
                                   turns=turns if type(turns) is int and turns >= 0 else None)
                self.run.write("attempt", **self.fields, status="unfinished", seconds=None)

    def finish(self, outcome, *, output=None, error=None):
        """Save the terminal status once."""
        provider = _provider_outcome(outcome, error, output)
        if self.call is not None:
            self.call["provider_outcome"] = provider
            self.call = None
        if self.run:
            self.run.write("attempt", **self.fields, status=outcome, provider_outcome=provider,
                           seconds=_duration(self.start))
            self.run.active.discard(self)
            self.run = None

    def failure(self, error):
        """Record the cause before a retry or a stop."""
        self.finish(status(error), error=error)


def _rows(path):
    """Read only full records. Detect interrupted writes and missing rows."""
    with validation._open(path) as stream:
        for seq, line in enumerate(stream, 1):
            row = json.loads(line, object_pairs_hook=validation._object)
            if not isinstance(row, dict) or row.pop("seq", None) != seq or not line.endswith(b"\n"):
                raise ValueError("Incomplete measurement")
            yield row


def _load(directory, command, *, history=None):
    invocations, calls, attempts = [], {}, {}
    for path in sorted(directory.glob("*.jsonl")):
        if not _ID.fullmatch(path.stem):
            continue
        rows = _rows(path)
        start = next(rows, {})
        if (start.pop("event", None) != "start" or start.get("command") != command
                or start.get("invocation_id") != path.stem or start.get("run_id") != directory.name):
            raise ValueError("Invalid measurement header")
        end = None
        for row in rows:
            event = row.pop("event")
            if end is not None or event not in {"attempt", "call", "end", "schedule", "check"}:
                raise ValueError("Invalid measurement event")
            if history is not None:
                history.observe(event, row)
            if event == "end":
                end = row
            elif event in {"schedule", "check"}:
                start.setdefault("scheduling", []).append(dict(row, event=event))
            else:
                row["invocation_id"] = path.stem
                (calls if event == "call" else attempts)[row[event + "_id"]] = row
        if "reuse_study" in start or end and "reuse_study" in end:
            saved = end.pop("reuse_study", None) if end else None
            complete = (end and end.get("outcome") and end["outcome"] != "unfinished"
                        and type(end.get("seconds")) in (int, float) and end["seconds"] >= 0)
            start["reuse_study"] = saved if complete and contract.ReuseStudy.valid(start, saved) else None
        start.update(end or dict(outcome="unfinished", seconds=None, final=None))
        invocations.append(start)
    if not invocations:
        raise ValueError("No measurements for this run")
    return invocations, list(calls.values()), list(attempts.values())


def _totals(attempts, complete):
    """Use only reported amounts. A known subtotal can be zero when the total is unknown."""
    known = sum((Decimal(a["known_cost_usd"]) for a in attempts if a["known_cost_usd"] is not None),
                Decimal(0))
    usage = {}
    for key in sorted(_TOKENS):
        values = [(a["usage"] or {}).get(key) for a in attempts]
        if any(v is not None for v in values):
            usage[key] = sum(values) if complete and None not in values else None
    priced = complete and attempts and all(a["cost_usd"] is not None for a in attempts)
    return dict(cost_usd=str(known) if priced else None, known_cost_usd=str(known), usage=usage or None)


def _check(root, directory, request, checker):
    """Keep the check separate from the command decision. Invalidate stale evidence."""
    path = directory / "checks.jsonl"
    if checker is not None:
        result = validation.validate(root, request, checker)
        _append(path, dict(result, checked_ns=time_ns(), invocation_id=request["invocation_id"]))
        return result
    unknown = {"status": "unknown", "reason": "unchecked"}
    if not path.exists():
        return unknown
    for line in reversed(validation._read(path).splitlines()):
        result = json.loads(line, object_pairs_hook=validation._object)
        if result["invocation_id"] == request["invocation_id"]:
            if result.get("request_sha256") != validation._digest(validation._encode(request)):
                return dict(unknown, reason="unbound_check")
            if not request["final"] or _snapshot(root, request["command"]) != request["final"]:
                return dict(unknown, reason="stale_snapshot")
            return result
    return unknown


def _assessment(root, command, first, last):
    """Compare current inputs. A prediction cannot change the evidence status."""
    record = last.get("evidence")
    fallback = impact.full(last, "unknown")
    if (not isinstance(record, dict) or first["continued"] or not first.get("initial")
            or first["invocation_id"] != first["run_id"] or not record.get("implementation_sha256")):
        return "unknown", fallback
    status = "stale"
    with suppress(Exception):
        if record["implementation_sha256"] != _implementation()["files_sha256"]:
            return status, impact.full(last, "build")
        final = validation.snapshot(root, command)
        context = {}
        live = validation.evidence(root, command, first, last, final, context=context)
        if final == last["final"] and live == record:
            status = "current"
        saved = impact.saved(last)
        if live:
            prediction = impact.predict(saved, impact.capture(final, live, **context))
            if status == "current" or prediction["scope"] != "unchanged":
                return status, prediction
    return status, fallback


def report(root: Path, command: str, run_id=None, *, checker=None):
    """Return a report for the selected run. Use the latest run by default."""
    root = root.resolve()
    directory = _directory(root, command, run_id)
    if directory is None:
        raise ValueError("No measurements for this command")
    invocations, calls, attempts = _load(directory, command)
    first, last = invocations[0], invocations[-1]
    original = not first["continued"] and first["invocation_id"] == directory.name
    durations = [row["seconds"] for row in invocations]
    complete = (original and None not in durations
                and all(row["seconds"] is not None for row in calls + attempts))
    if complete and first.get("trial", {}).get("worker_call_limit") is not None:
        complete = False
        with suppress(OSError, ValueError, KeyError, TypeError):
            ids = validation._record(directory / "worker-calls.json")["ids"]
            complete = isinstance(ids, list) and sorted(ids) == sorted(c["call_id"] for c in calls)
    request = dict(command=command, run_id=directory.name, invocation_id=last["invocation_id"],
                   initial=first["initial"] if original else None, final=last["final"],
                   selection=first["selection"], outcome=last["outcome"])
    agents = {}
    for row in attempts:
        agents.setdefault(row["agent"], []).append(row)
    independent = _check(root, directory, request, checker)
    status, current = _assessment(root, command, first, last)
    comparisons = [impact.compare(a, b) for a, b in zip(invocations, invocations[1:])]
    result = dict(request, history_complete=complete, seconds=sum(durations) if complete else None,
                  agents={key: _totals(rows, complete) for key, rows in agents.items()},
                  invocations=invocations, calls=calls, attempts=attempts, **_totals(attempts, complete),
                  independent=independent, evidence=last.get("evidence"), evidence_status=status,
                  impact={"current": current, "comparisons": comparisons})
    if "terminal_outcome" in last:
        result["terminal_outcome"] = last["terminal_outcome"]
    return result


def main():
    """Print JSON. Return zero for a requested check only if the checker reports a pass."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=sorted(validation._COMMANDS))
    parser.add_argument("--run-id", help="Select an earlier measurement run.")
    parser.add_argument("--check", nargs=argparse.REMAINDER, help="Run a trusted checker with these arguments.")
    args = parser.parse_args()
    directory = find_unity_dir()
    if not directory or args.check == []:
        parser.error("Use a Unity project. Supply a checker command after --check.")
    try:
        result = report(directory.parent, args.command, args.run_id, checker=args.check)
    except (OSError, ValueError, KeyError, TypeError, DecimalException) as exc:
        parser.error(f"Cannot read or save the measurement ({type(exc).__name__}).")
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(args.check is not None and result["independent"]["status"] != "pass")


if __name__ == "__main__":
    raise SystemExit(main())
