"""Start or continue an Optimize run for the selected metric in the same project."""

import asyncio
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Event

import asyncclick as click
from rich.console import Console

from . import artifacts
from . import spawn as _shared_spawn
from . import worktree as _shared
from .config import Agent, Paths, load_paths, load_roster
from .core import integration, schedule, trial, validation
from .core import spawn as _spawn_core
from .core import workflow as _workflow_core
from .core import workspace
from .core.spawn import ExecutionPolicy


class JobCancelled(ValueError):
    """The controller stopped a check. The caller must restore the main branch."""


class Workspace(workspace.Workspace):
    """Run project jobs and inspect the Lean workspace for Optimize."""

    PIPELINE = "optimize"
    __file__ = __file__
    subprocess = subprocess
    workspace = workspace
    _checked_files = staticmethod(workspace._checked_files)
    _report = staticmethod(workspace._report)
    JobCancelled = JobCancelled

    _cancellation: 'ContextVar[Event | None]' = ContextVar("optimize_job_cancellation", default=None)
    _held_build_locks: 'ContextVar[tuple]' = ContextVar("optimize_build_locks", default=())

    def _build_lock(self, project_root: 'Path'):
        """Get exclusive access to the build."""
        return self.workspace.build_lock(project_root, "optimize", self._cancellation, self.check_cancelled, self._held_build_locks)

    def _stream_output(self, proc, callback, input_text=None):
        """Send new output to the caller during the build."""
        return self.workspace.stream_output(self.check_cancelled, proc, callback, input_text)

    def _resolve_tool(self, args: 'list[str]', project_root: 'Path', cwd: 'Path | None') -> 'None':
        """Get the configured Lake or Lean executable."""
        if args and args[0] in {"lake", "lean"}:
            key = "UNITY_REAL_LAKE" if args[0] == "lake" else "UNITY_REAL_LEAN"
            self.workspace.bind_executable(args, os.environ.get(key, "").strip(), "Invalid " + key + " executable")

    def run(
        self, project_root: 'Path',
        args: 'list[str]',
        *,
        cwd: 'Path | None' = None,
        owner: 'str' = "Unity",
        task_id: 'str' = "",
        serialize_build: 'bool' = False,
        timings: 'dict | None' = None,
        passthrough_stdio: 'bool' = False,
        input: 'str | None' = None,
        on_output=None,
    ) -> 'subprocess.CompletedProcess':
        """Run one registered job with the cancellation state of this pipeline."""
        return self.workspace.run(
            self, project_root, args, cwd=cwd, owner=owner, task_id=task_id,
            serialize_build=serialize_build, timings=timings, passthrough_stdio=passthrough_stdio, input=input,
            on_output=on_output, resolve=self._resolve_tool,
        )

    def _toolchain_identity(self, root: 'Path', *, name: 'str', lake_args=()) -> 'dict':
        """Read the toolchain identity for this project."""
        return self.workspace.toolchain_identity(self._run_native, root, name=name, lake_args=lake_args)

    def _checked_options(self, values):
        """Check the Lake options after the source file is available."""
        checked_lake_args = optimize_workspace.checked_lake_args

        return checked_lake_args(values)

    def executable(
        self, root: 'Path',
        source: 'Path',
        *,
        name: 'str',
        link_args: 'tuple[str, ...]' = (),
        timings: 'dict | None' = None,
        lake_args=(),
    ) -> 'Path':
        """Get the native inspector for this source and toolchain."""
        return self.workspace.executable(
            "optimize", self._run_native, self._toolchain_identity, root, source,
            name=name, link_args=link_args, timings=timings,
            lake_args=lake_args, check_options=self._checked_options,
        )

    def checked_lake_args(self, values=()) -> 'list[str]':
        """Accept only explicit package options with different keys."""
        result = list(values)
        if any(not isinstance(value, str) or not re.fullmatch(r"-K[A-Za-z_][A-Za-z0-9_.-]*=[^\x00\r\n]*", value)
               for value in result):
            raise ValueError("Optimize Lake arguments must be explicit -Kkey=value options")
        keys = [value.partition("=")[0] for value in result]
        if len(set(keys)) != len(keys):
            raise ValueError("Optimize Lake configuration options must have unique keys")
        return result

    def _executable(self, root: 'Path', *, timings: 'dict | None' = None, lake_args=()) -> 'Path':
        """Get the native inspector for the local Lean source file."""
        return self.executable(
            root, Path(__file__).with_name("optimize_workspace.lean"), name="workspace",
            link_args=("-lLake",), timings=timings, lake_args=lake_args,
        )

    def discover(self, root: 'Path', files: 'list[str]', *, executable: 'Path | None' = None, lake_args=()) -> 'dict':
        """Use the Lake configuration to map Lean files to module names."""
        root = Path(root).resolve()
        files = self._checked_files(root, files) if files != ["--layout-only"] else files
        lake_args = self.checked_lake_args(lake_args)
        executable = executable if executable is not None else self._executable(root, lake_args=lake_args)
        return self.workspace.discover(self._run, root, files, executable, lake_args=lake_args, report_reader=self._report)


optimize_workspace = Workspace()


class PlanValidationError(ValueError):
    """A bounded, actionable plan rejection, safe for forum error artifacts."""

    def __init__(self, code: 'str', message: 'str', **details):
        super().__init__(message)
        self.code = code
        self.details = details


class MeasurementValidationError(ValueError):
    """Correctable Optimize report errors; no workflow change was published."""

    def __init__(self, issues: 'list[dict]'):
        super().__init__("Candidate report is not ready. Read the issue details before retrying.")
        self.code = "candidate_measurement_validation"
        self.details = {"issues": deepcopy(issues), "issue_count": len(issues)}


class Tasks:
    """Store Optimize assignments and results. The controller checks each proposed change and its
measurements."""

    _COMMAND = _workflow_core._COMMAND
    _IDENT = _workflow_core._IDENT
    mask_source = staticmethod(_workflow_core.mask_source)
    now = staticmethod(_workflow_core.now)
    relative_path = staticmethod(_workflow_core.relative_path)
    PlanValidationError = PlanValidationError
    MeasurementValidationError = MeasurementValidationError
    _DECL = set(_workflow_core.DECLARATIONS)
    SCHEMA = "metric-optimization-v1"
    STATE_FILE = "optimize-workflow.json"

    def _plan_error(self, code: 'str', message: 'str', **collections):
        details = {"inventory_tool": "optimize_inventory", "sample_limit": 10}
        for key, values in collections.items():
            values = sorted(set(values))
            details[key + "_count"] = len(values)
            details[key + "_sample"] = [str(value)[:240] for value in values[:10]]
        return PlanValidationError(code, message, **details)

    def digest(self, value) -> 'str':
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()

    def load(self, forum_dir: 'Path') -> 'dict':
        state = json.loads((Path(forum_dir) / self.STATE_FILE).read_text())
        if state.get("schema") != self.SCHEMA:
            raise ValueError("not metric-driven Optimize state; legacy checkpoints need explicit migration")
        return state

    def _write(self, forum_dir: 'Path', state: 'dict') -> 'None':
        fd, name = tempfile.mkstemp(prefix=".optimize-workflow-", dir=forum_dir)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(state, handle, sort_keys=True, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, forum_dir / self.STATE_FILE)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    @contextmanager
    def transaction(self, forum_dir: 'Path', *, expected_revision: 'int | None' = None):
        """Publish one revision or none; a sealed baseline cannot be rewritten."""
        forum_dir = Path(forum_dir)
        forum_dir.mkdir(parents=True, exist_ok=True)
        with (forum_dir / "optimize-workflow.lock").open("a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                state = self.load(forum_dir)
                revision = state["revision"]
                if expected_revision is not None and expected_revision != revision:
                    raise ValueError("stale state revision")
                baseline, sealed = deepcopy(state["baseline"]), state["baseline_sealed"]
                original = {key: deepcopy(value) for key, value in baseline.items() if key not in {"measurements", "sha256"}}
                yield state
                if baseline and original != {key: value for key, value in state["baseline"].items() if key not in {"measurements", "sha256"}}:
                    raise ValueError("original baseline is immutable")
                if sealed and (not state["baseline_sealed"] or state["baseline"] != baseline):
                    raise ValueError("sealed baseline is immutable")
                state["revision"] = revision + 1
                state["updated_at"] = self.now()
                self._write(forum_dir, state)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def initialize(self, forum_dir: 'Path', root: 'Path', *, run_id: 'str', base_sha: 'str',
                   metric: 'dict | str', scope=None, config: 'dict | None' = None,
                   baseline: 'dict | None' = None) -> 'dict':
        directory = Path(forum_dir)
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "optimize-workflow.lock").open("a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            if (directory / self.STATE_FILE).exists():
                raise ValueError("Optimize workflow already initialized")
            settings = {"revision": 0}
            settings.update(deepcopy(config or {}))
            state = {"schema": self.SCHEMA, "root": str(Path(root).resolve()), "run_id": run_id,
                     "base_sha": base_sha, "main_sha": base_sha, "phase": "preparation", "revision": 0,
                     "metric": deepcopy(metric), "scope": deepcopy(scope), "config": settings,
                     "created_at": self.now(), "baseline": deepcopy(baseline or {}), "baseline_sealed": False,
                     "baseline_measurements": {}, "chunks": {}, "files": {}, "tasks": {},
                     "plan_proposals": {}, "candidates": {}, "strategies": {}, "assignments": {},
                     "measurements": {}, "events": [], "workflow_changes": [], "scope_requests": {},
                     "rounds": {"started": 0, "completed": 0, "active": None, "history": []},
                     "review": {}, "limitations": [], "integration": None}
            self._write(directory, state)
            return deepcopy(state)

    def _event(self, state: 'dict', kind: 'str', author: 'str', **details) -> 'dict':
        row = {"event_id": "event-" + str(len(state["events"]) + 1), "at": self.now(),
               "kind": kind, "author": author, **deepcopy(details)}
        state["events"].append(row)
        return deepcopy(row)

    def _primary(self, state: 'dict', author: 'str') -> 'None':
        primary = state["config"].get("primary")
        if not primary or author != primary:
            raise ValueError("operation requires the configured primary")

    def _agent(self, state: 'dict', author: 'str') -> 'None':
        roster = state["config"].get("agents", state["config"].get("roster", []))
        names = {row if isinstance(row, str) else row["name"] for row in roster}
        if not author.strip() or (names and author not in names):
            raise ValueError("unknown agent")

    def begin_phase_dispatch(self, forum_dir: 'Path', profile: 'str', authors: 'list[str]') -> 'dict':
        """Bind a non-task turn without rewriting legacy phase-completion flags."""
        profiles = {"architect", "exploration", "chunking", "optimizing", "critic", "retrospective"}
        if profile not in profiles or not authors or len(authors) != len(set(authors)):
            raise ValueError("phase dispatch needs a known profile and distinct authors")
        with self.transaction(forum_dir) as state:
            if state["phase"] != profile:
                raise ValueError("phase dispatch does not match the current phase")
            for author in authors:
                self._agent(state, author)
            dispatches = state.setdefault("phase_dispatches", {})
            if any(row["status"] == "running" for row in dispatches.values()):
                raise ValueError("a phase dispatch is already running")
            did = "phase-dispatch-" + str(len(dispatches) + 1)
            row = {"dispatch_id": did, "profile": profile, "phase": state["phase"],
                   "authors": list(authors), "status": "running", "results": {},
                   "main_sha": state["main_sha"], "config_revision": state["config"]["revision"],
                   "started_at": self.now()}
            dispatches[did] = row
            self._event(state, "phase_dispatched", "controller", dispatch_id=did, profile=profile)
        return deepcopy(row)

    def record_phase_result(self, forum_dir: 'Path', author: 'str', dispatch_id: 'str', status: 'str',
                            summary: 'str', evidence: 'dict | list | str') -> 'dict':
        """Record preparation contribution, not proof or phase acceptance."""
        if status not in {"complete", "blocked", "skipped"}:
            raise ValueError("phase result status must be complete, blocked or skipped")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("phase result needs a nonempty summary")
        if not isinstance(evidence, (dict, list, str)) or not evidence or isinstance(evidence, str) and not evidence.strip():
            raise ValueError("phase result needs nonempty evidence")
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            dispatch = state.get("phase_dispatches", {}).get(dispatch_id)
            if not dispatch or dispatch["status"] != "running":
                raise ValueError("phase result requires the current running dispatch")
            if dispatch["profile"] not in {"architect", "exploration", "chunking"}:
                raise ValueError("phase results are only reported during preparation")
            if state["phase"] != dispatch["phase"] or dispatch["profile"] != state["phase"]:
                raise ValueError("phase result does not match the current phase")
            if author not in dispatch["authors"]:
                raise ValueError("author is not assigned to this phase dispatch")
            if dispatch["main_sha"] != state["main_sha"] or dispatch["config_revision"] != state["config"]["revision"]:
                raise ValueError("phase dispatch source or configuration binding is stale")
            if status == "skipped" and dispatch["profile"] != "architect":
                raise ValueError("only optional architect setup may be skipped")
            row = {"author": author, "dispatch_id": dispatch_id, "profile": dispatch["profile"],
                   "status": status, "summary": summary.strip(), "evidence": deepcopy(evidence), "at": self.now()}
            dispatch["results"][author] = row
            self._event(state, "phase_result", author, dispatch_id=dispatch_id, status=status)
        return deepcopy(row)

    def close_phase_dispatch(self, forum_dir: 'Path', dispatch_id: 'str', status: 'str', reason: 'str' = "") -> 'dict':
        """Controller-only completion accounting; does not advance phase or budget."""
        if status not in {"complete", "blocked", "interrupted"}:
            raise ValueError("invalid terminal phase dispatch status")
        with self.transaction(forum_dir) as state:
            row = state.get("phase_dispatches", {}).get(dispatch_id)
            if not row or row["status"] != "running":
                raise ValueError("phase dispatch is not running")
            row.update(status=status, reason=reason, finished_at=self.now())
            self._event(state, "phase_dispatch_closed", "controller", dispatch_id=dispatch_id, status=status)
        return deepcopy(row)

    def set_baseline(self, forum_dir: 'Path', baseline: 'dict') -> 'dict':
        if not baseline:
            raise ValueError("baseline evidence required")
        with self.transaction(forum_dir) as state:
            if state["baseline"]:
                raise ValueError("original baseline already captured")
            state["baseline"] = deepcopy(baseline)
        return deepcopy(baseline)

    def record_baseline_measurement(self, forum_dir: 'Path', author: 'str', chunk_id: 'str', measurement: 'dict') -> 'dict':
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            if state["baseline_sealed"] or state["phase"] != "chunking":
                raise ValueError("baseline measurements are only collected during initial chunking")
            if chunk_id not in state["chunks"]:
                raise ValueError("unknown baseline chunk")
            if measurement.get("subject") != chunk_id:
                raise ValueError("baseline measurement subject does not match chunk")

            identity = state["baseline"].get("source_identity", state["baseline"].get("identity"))
            if identity is None or not optimize_metrics.validate_measurement_binding(measurement, state["metric"], identity):
                raise ValueError("baseline measurement does not bind baseline source and metric")
            previous = state["baseline_measurements"].get(chunk_id)
            history = state.setdefault("baseline_measurement_history", {}).setdefault(chunk_id, [])
            if previous != measurement:
                if previous and not history:
                    prior = next((event for event in reversed(state["events"])
                                  if event["kind"] in {"baseline_measurement", "baseline_measurement_revised"}
                                  and event.get("chunk_id") == chunk_id), {})
                    history.append({"author": prior.get("author", "unrecorded"),
                                    "at": prior.get("at"), "measurement": deepcopy(previous)})
                history.append({"author": author, "at": self.now(), "measurement": deepcopy(measurement)})
            state["baseline_measurements"][chunk_id] = deepcopy(measurement)
            self._event(state, "baseline_measurement_revised" if previous and previous != measurement else "baseline_measurement",
                   author, chunk_id=chunk_id, previous_sha256=(previous or {}).get("sha256"),
                   measurement_sha256=measurement.get("sha256"))
        return deepcopy(measurement)

    def seal_baseline(self, forum_dir: 'Path') -> 'dict':
        with self.transaction(forum_dir) as state:
            if not state["baseline"]:
                raise ValueError("baseline has not been captured")
            if not state["baseline_sealed"]:
                selected = {cid for task in state["tasks"].values() for cid in task["chunk_ids"]}
                measurements = state["baseline_measurements"]
                state["baseline"]["measurements"] = deepcopy({cid: row for cid, row in measurements.items()
                                                               if not state["tasks"] or cid in selected})
                state["baseline"]["sha256"] = self.digest({key: value for key, value in state["baseline"].items() if key != "sha256"})
                state["baseline_sealed"] = True
                self._event(state, "baseline_sealed", "controller")
            baseline = deepcopy(state["baseline"])
        return baseline

    def install_verified_baseline_measurements(self, forum_dir: 'Path', records: 'dict') -> 'dict':
        """Controller publication after snapshot scoring; never rewrite a sealed baseline."""

        with self.transaction(forum_dir) as state:
            if state["baseline_sealed"] or not state["baseline"]:
                raise ValueError("verified baseline records require an unsealed captured baseline")
            selected = {cid for task in state["tasks"].values() for cid in task["chunk_ids"]}
            if not isinstance(records, dict) or set(records) != selected or not selected:
                raise ValueError("verified baseline records must cover every selected subject")
            identity = state["baseline"].get("source_identity", state["baseline"].get("identity"))
            for cid, record in records.items():
                if (not isinstance(record, dict) or record.get("subject") != cid
                        or not optimize_metrics.validate_measurement_binding(record, state["metric"], identity)):
                    raise ValueError("verified baseline record has an invalid source/metric binding")
                previous = state["baseline_measurements"].get(cid)
                if previous and previous.get("method_sha256") != record.get("method_sha256"):
                    raise ValueError("verified baseline cannot silently change the original measurement method")
            for cid, record in records.items():
                previous = state["baseline_measurements"].get(cid)
                if previous and previous != record:
                    state.setdefault("baseline_measurement_history", {}).setdefault(cid, []).append(
                        {"author": "retained", "at": self.now(), "measurement": deepcopy(previous)})
                state["baseline_measurements"][cid] = deepcopy(record)
            self._event(state, "verified_baseline_measurements", "controller", subjects=sorted(selected))
        return deepcopy(records)

    def begin_scoring_request(self, forum_dir: 'Path', *, author: 'str', worktree: 'Path',
                              source_identity: 'dict', subjects: 'list[str]', original_methods: 'dict',
                              metric_sha256: 'str | None' = None, build_ref=None,
                              comparison_records: 'dict | None' = None) -> 'dict':
        """Bind a read-only assessment inside verification, not a new workflow phase."""

        root = Path(worktree).resolve()
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            if root == Path(state["root"]).resolve() or not root.is_dir():
                raise ValueError("snapshot scoring requires an existing private source view")
            if (not subjects or len(subjects) != len(set(subjects))
                    or any(subject not in state["chunks"] for subject in subjects)):
                raise ValueError("snapshot scoring needs distinct known subjects")
            if not isinstance(original_methods, dict) or not set(original_methods) <= set(subjects):
                raise ValueError("snapshot scoring methods must name requested subjects")
            if metric_sha256 is not None and metric_sha256 != state["metric"]["sha256"]:
                raise ValueError("snapshot scoring metric differs from the frozen metric")
            if (not optimize_metrics._valid(source_identity)
                    or optimize_verification.file_identity(root, scope=state["scope"],
                        lake_args=state["config"].get("lake_args", [])) != source_identity):
                raise ValueError("snapshot scoring source identity changed")
            requests = state.setdefault("scoring_requests", {})
            if any(row["status"] == "running" and row["author"] == author for row in requests.values()):
                raise ValueError("agent already has a running scoring request")
            request_id = "score-request-" + str(len(requests) + 1)
            row = {"request_id": request_id, "author": author, "root": str(root),
                   "source_identity": deepcopy(source_identity), "subjects": list(subjects),
                   "original_methods": deepcopy(original_methods), "metric_sha256": state["metric"]["sha256"],
                   "config_revision": state["config"]["revision"], "build_ref": deepcopy(build_ref),
                   "comparison_records": deepcopy(comparison_records or {}),
                   "reports": {}, "status": "running", "started_at": self.now()}
            requests[request_id] = row
            self._event(state, "scoring_requested", "controller", request_id=request_id, author_requested=author)
        return deepcopy(row)

    def record_score_report(self, forum_dir: 'Path', author: 'str', request_id: 'str', subject: 'str',
                            raw_value, method: 'dict', evidence, *, units=None,
                            comparison_judgment=None) -> 'dict':
        """Retain raw assessment only; the verifier owns sealing and publication."""

        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            request = state.get("scoring_requests", {}).get(request_id)
            if not request or request["status"] != "running" or request["author"] != author:
                raise ValueError("no live scoring request owned by this worker")
            if (request["metric_sha256"] != state["metric"]["sha256"]
                    or request["config_revision"] != state["config"]["revision"]):
                raise ValueError("scoring request configuration changed")
            if subject not in request["subjects"]:
                raise ValueError("subject is outside this scoring request")
            root = Path(request["root"])
            options = {"scope": state["scope"], "lake_args": state["config"].get("lake_args", [])}
            if optimize_verification.file_identity(root, **options) != request["source_identity"]:
                raise ValueError("scoring request source changed")
            expected = request["original_methods"].get(subject)
            if expected is not None and method != expected:
                raise ValueError("score report differs from the original measurement method")
            # Validate shape and units without treating a numeric report as a tool measurement.
            raw_value = optimize_metrics.parse_score_value(state["metric"], raw_value)
            optimize_metrics.record_measurement(state["metric"], subject=subject, raw_value=raw_value,
                source_identity=request["source_identity"], method=method, evidence=evidence,
                evidence_kind="agent_judged", units=units)
            if comparison_judgment is not None and (
                    not isinstance(comparison_judgment, dict)
                    or not isinstance(comparison_judgment.get("improved"), bool)
                    or not comparison_judgment.get("reason")
                    or ("regressed" in comparison_judgment and not isinstance(comparison_judgment["regressed"], bool))):
                raise ValueError("score comparison needs explicit judgment and evidence")
            if optimize_verification.file_identity(root, **options) != request["source_identity"]:
                raise ValueError("scoring request source changed during reporting")
            report = {"subject": subject, "raw_value": raw_value, "method": deepcopy(method),
                      "evidence": deepcopy(evidence), "evidence_kind": "agent_judged", "units": units}
            if comparison_judgment is not None:
                report["comparison_judgment"] = deepcopy(comparison_judgment)
            request["reports"][subject] = report
            self._event(state, "score_reported", author, request_id=request_id, subject=subject)
        return deepcopy(report)

    def close_scoring_request(self, forum_dir: 'Path', request_id: 'str', status: 'str', reason: 'str' = "") -> 'dict':
        if status not in {"complete", "blocked", "interrupted"}:
            raise ValueError("unknown scoring request outcome")
        with self.transaction(forum_dir) as state:
            row = state["scoring_requests"][request_id]
            if row["status"] != "running":
                raise ValueError("scoring request is already closed")
            if status == "complete" and set(row["reports"]) != set(row["subjects"]):
                raise ValueError("scoring request is missing subject reports")
            row.update(status=status, reason=reason, finished_at=self.now())
            self._event(state, "scoring_closed", "controller", request_id=request_id, status=status)
            result = deepcopy(row)
        return result

    def _commands(self, lines):
        """Find each command at the start of a line."""
        return [(n, m) for n, line in enumerate(lines, 1) if (m := self._COMMAND.match(line))]

    def scan_sources(self, root: 'Path', files) -> 'dict':
        """List the source ranges for Optimize tasks."""
        return _workflow_core.scan_sources(
            self, root, files, initial="pending", after_exit="excluded",
            limitation="Lexical declaration ranges are scheduling hints, not parsing, semantic or correctness evidence.",
        )

    def install_inventory(self, forum_dir: 'Path', inventory: 'dict') -> 'dict':
        with self.transaction(forum_dir) as state:
            if state["baseline_sealed"]:
                raise ValueError("initial inventory already sealed; refresh affected work instead")
            state["chunks"] = deepcopy(inventory["chunks"])
            state["files"] = deepcopy(inventory["files"])
            state["limitations"] = list(inventory.get("limitations", []))
        return self.load(forum_dir)

    _INVENTORY_FIELDS = ("path", "name", "kind", "start_line", "end_line", "group_id",
                         "after_exit", "source_sha256")

    def _inventory_row(self, chunk_id: 'str', chunk: 'dict') -> 'dict':
        return {"chunk_id": chunk_id, **{key: chunk.get(key) for key in self._INVENTORY_FIELDS},
                "eligible": not chunk.get("after_exit") and chunk.get("status") != "excluded"}

    def inventory_identity(self, state: 'dict') -> 'str':
        """Hash inventory content, not forum events, phase results or state revision."""
        return self.digest({"files": state.get("files", {}),
                       "chunks": [self._inventory_row(cid, row) for cid, row in sorted(state["chunks"].items())]})

    def inventory_page(self, state: 'dict', path: 'str' = "", name: 'str' = "", offset: 'int' = 0,
                       limit: 'int' = 50, inventory_sha256: 'str' = "") -> 'dict':
        """Read canonical chunks; path and qualified declaration name are exact filters."""
        if path and (not isinstance(path, str) or self.relative_path(path) != path):
            raise ValueError("inventory path must be an exact project-relative file path")
        if not isinstance(name, str):
            raise ValueError("inventory name must be an exact qualified declaration name")
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("inventory pages need nonnegative offset and limit from 1 to 100")
        identity = self.inventory_identity(state)
        if inventory_sha256 and inventory_sha256 != identity:
            raise PlanValidationError("stale_inventory", "stale inventory hash; retrieve the current inventory",
                                      inventory_sha256=identity, inventory_tool="optimize_inventory")
        rows = [self._inventory_row(cid, chunk) for cid, chunk in state["chunks"].items()
                if (not path or chunk["path"] == path) and (not name or chunk["name"] == name)]
        rows.sort(key=lambda row: (row["path"], row["start_line"], row["name"], row["chunk_id"]))
        next_offset = offset + limit if offset + limit < len(rows) else None
        return {"inventory_sha256": identity, "total": len(state["chunks"]), "matched": len(rows),
                "offset": offset, "limit": limit, "next_offset": next_offset,
                "chunks": rows[offset:offset + limit]}

    def _scope_targets(self, state: 'dict'):
        scope = state.get("scope")
        return state["config"].get("targets", scope.get("targets", "Universe")
                                   if isinstance(scope, dict) else scope or "Universe")

    def _plan_exclusions(self, state: 'dict', exclusions: 'dict | None', paths: 'list[str] | None',
                         reason: 'str', inventory_sha256: 'str') -> 'dict':
        expanded = deepcopy(exclusions or {})
        if not isinstance(expanded, dict):
            raise PlanValidationError("invalid_exclusions", "exclusions must map canonical chunk IDs to reasons")
        identity = self.inventory_identity(state)
        if inventory_sha256 and inventory_sha256 != identity:
            raise PlanValidationError("stale_inventory", "stale inventory hash; retrieve the current inventory",
                                      inventory_sha256=identity, inventory_tool="optimize_inventory")
        if paths is None:
            return expanded
        if self._scope_targets(state) == "Universe":
            raise PlanValidationError("universe_exclusion", "Universe scope cannot omit declaration chunks")
        if not isinstance(paths, list) or not paths or any(not isinstance(path, str) for path in paths):
            raise PlanValidationError("invalid_exclusion_selector", "exclusion selector needs nonempty exact file paths")
        known = state.get("files", {})
        for path in paths:
            try:
                valid = self.relative_path(path) == path and path in known
            except ValueError:
                valid = False
            if not valid:
                raise self._plan_error("unknown_exclusion_path", "exclusion selector needs known exact project-relative file paths",
                                  unknown_paths=[path])
        if len(set(paths)) != len(paths):
            raise PlanValidationError("duplicate_exclusion_path", "exclusion selector file paths must be distinct")
        if not isinstance(reason, str) or not reason.strip() or not inventory_sha256:
            raise PlanValidationError("incomplete_exclusion_selector", "exclusion selector needs a reason and current inventory hash")
        selected = set(paths)
        outside = {cid for cid, row in state["chunks"].items()
                   if not row.get("after_exit") and row.get("status") != "excluded" and row["path"] not in selected}
        conflicts = {cid for cid in outside & expanded.keys() if expanded[cid] != reason.strip()}
        if conflicts:
            raise self._plan_error("conflicting_exclusions", "selector and explicit exclusion reasons conflict",
                              conflicts=conflicts)
        expanded.update({cid: reason.strip() for cid in outside})
        return expanded

    def _validated_plan(self, state: 'dict', rows: 'list[dict]', exclusions: 'dict | None' = None) -> 'dict':
        """Validate a complete proposed task DAG; cycles need explicit grouping."""
        tasks, covered = {}, set()
        eligible = {cid for cid, chunk in state["chunks"].items() if not chunk.get("after_exit")
                    and chunk.get("status") != "excluded"}
        exclusions = exclusions or {}
        raw_targets = self._scope_targets(state)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise PlanValidationError("invalid_plan_rows", "plan needs a list of declaration-task rows")
        if not isinstance(exclusions, dict) or any(not isinstance(cid, str) for cid in exclusions):
            raise PlanValidationError("invalid_exclusions", "exclusions must map canonical chunk IDs to reasons")
        if exclusions:
            if raw_targets == "Universe":
                raise PlanValidationError("universe_exclusion", "Universe scope cannot omit declaration chunks")
            if not set(exclusions) <= eligible or any(not isinstance(reason, str) or not reason.strip() for reason in exclusions.values()):
                raise self._plan_error("invalid_exclusions", "each excluded chunk needs an explicit target-scope rationale",
                                  unknown_chunks=set(exclusions) - eligible)
            eligible -= exclusions.keys()
        for row in rows:
            raw_members = row.get("chunk_ids", [row["chunk_id"]] if "chunk_id" in row else [])
            if not isinstance(raw_members, list) or any(not isinstance(cid, str) for cid in raw_members):
                raise PlanValidationError("invalid_chunk_ids", "plan chunk_ids must be a list of canonical chunk IDs")
            members = sorted(set(raw_members))
            if not members or not set(members) <= eligible:
                raise self._plan_error("unknown_or_excluded_chunks", "plan needs known in-scope declaration chunks",
                                  unknown_chunks=set(members) - state["chunks"].keys(),
                                  excluded_chunks=set(members) & (state["chunks"].keys() - eligible))
            if covered & set(members):
                raise self._plan_error("overlapping_tasks", "each declaration belongs to one scheduling task",
                                  overlap=covered & set(members))
            covered.update(members)
            tid = row.get("task_id") or (members[0] if len(members) == 1 else "group-" + self.digest(members)[:20])
            if not isinstance(tid, str) or not tid or tid in tasks:
                raise PlanValidationError("invalid_task_id", "invalid or duplicate task id")
            reason = str(row.get("reason", "")).strip()
            if len(members) > 1 and not reason:
                raise self._plan_error("missing_group_rationale", "grouping requires concrete evidence and rationale", chunks=members)
            raw_files, dependencies = row.get("files", []), row.get("dependencies", [])
            if not isinstance(raw_files, list) or any(not isinstance(path, str) for path in raw_files):
                raise PlanValidationError("invalid_task_files", "task files must be project-relative file paths")
            if not isinstance(dependencies, list) or any(not isinstance(dep, str) for dep in dependencies):
                raise PlanValidationError("invalid_dependency", "task dependencies must be canonical task or chunk IDs")
            try:
                files = sorted({state["chunks"][cid]["path"] for cid in members}
                               | {self.relative_path(path) for path in raw_files})
            except ValueError as exc:
                raise PlanValidationError("invalid_task_files", str(exc)) from exc
            tasks[tid] = {"task_id": tid, "chunk_ids": members, "files": files,
                          "dependencies": sorted(set(dependencies)), "reason": reason,
                          "status": "pending", "revision": 0, "assignments": []}
        if covered != eligible:
            raise self._plan_error("incomplete_coverage", "plan must cover every in-scope declaration, including compiling declarations",
                              missing_chunks=eligible - covered)
        owner = {cid: tid for tid, row in tasks.items() for cid in row["chunk_ids"]}
        groups = {}
        for cid in eligible:
            group = state["chunks"][cid].get("group_id")
            if group: groups.setdefault(group, set()).add(owner[cid])
        if any(len(owners) > 1 for owners in groups.values()):
            raise self._plan_error("split_mutual_group", "mutual declarations require an explicit shared task",
                              groups=[group for group, owners in groups.items() if len(owners) > 1])
        for tid, row in tasks.items():
            row["dependencies"] = sorted({owner.get(dep, dep) for dep in row["dependencies"]})
            if tid in row["dependencies"] or not set(row["dependencies"]) <= tasks.keys():
                raise self._plan_error("invalid_dependency", "unknown or self task dependency",
                                  invalid_dependencies=set(row["dependencies"]) - (tasks.keys() - {tid}))
        pending = {tid: set(row["dependencies"]) for tid, row in tasks.items()}
        while pending:
            ready = {tid for tid, dependencies in pending.items() if not dependencies}
            if not ready:
                raise self._plan_error("cyclic_dependencies", "cyclic task graph; explicitly group the dependent declarations",
                                  blocked_tasks=pending)
            pending = {tid: dependencies - ready for tid, dependencies in pending.items() if tid not in ready}
        return tasks

    def propose_plan(self, forum_dir: 'Path', author: 'str', chunks: 'list[dict]', reason: 'str' = "",
                     exclusions: 'dict | None' = None, *, exclude_outside_paths: 'list[str] | None' = None,
                     exclusion_reason: 'str' = "", inventory_sha256: 'str' = "") -> 'dict':
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            if state["phase"] != "chunking" or state["baseline_sealed"]:
                raise ValueError("initial chunk plans are only proposed during chunking")
            expanded = self._plan_exclusions(state, exclusions, exclude_outside_paths, exclusion_reason, inventory_sha256)
            planned = self._validated_plan(state, chunks, expanded)
            pid = "plan-" + str(len(state["plan_proposals"]) + 1)
            row = {"proposal_id": pid, "author": author, "tasks": planned,
                   "reason": reason, "exclusions": expanded, "status": "proposed", "at": self.now()}
            if inventory_sha256:
                row["inventory_sha256"] = inventory_sha256
            if exclude_outside_paths is not None:
                row["exclusion_selector"] = {"exclude_outside_paths": list(exclude_outside_paths),
                                             "exclusion_reason": exclusion_reason.strip(),
                                             "inventory_sha256": inventory_sha256}
            state["plan_proposals"][pid] = row
            self._event(state, "plan_proposed", author, proposal_id=pid)
        return deepcopy(row)

    def accept_plan(self, forum_dir: 'Path', proposal_id: 'str') -> 'dict':
        """Controller action after chunking; no extra primary-only planning gate."""
        with self.transaction(forum_dir) as state:
            if state["baseline_sealed"] or state["assignments"]:
                raise ValueError("initial plan cannot overwrite active or sealed work")
            row = state["plan_proposals"][proposal_id]
            identity = self.inventory_identity(state)
            if row.get("inventory_sha256", identity) != identity:
                raise PlanValidationError("stale_inventory", "stale inventory hash; retrieve the current inventory",
                                          inventory_sha256=identity, inventory_tool="optimize_inventory")
            state["tasks"] = self._validated_plan(state, list(row["tasks"].values()), row.get("exclusions"))
            state["scope_decisions"] = deepcopy(row.get("exclusions", {}))
            row["status"] = "accepted"
            self._event(state, "plan_accepted", "controller", proposal_id=proposal_id)
        return self.load(forum_dir)

    def ready_tasks(self, state: 'dict') -> 'list[dict]':
        return [deepcopy(row) for row in state["tasks"].values() if row["status"] in {"pending", "running"}
                and all(state["tasks"][dep]["status"] in {"complete", "no_improvement"}
                        for dep in row["dependencies"])]

    def begin_round(self, forum_dir: 'Path', *, max_rounds: 'float') -> 'dict':
        with self.transaction(forum_dir) as state:
            if not state["baseline_sealed"]:
                raise ValueError("baseline must be sealed before optimization")
            rounds = state["rounds"]
            if rounds["active"] is None:
                if rounds["started"] >= max_rounds:
                    raise ValueError("optimization/review round budget exhausted")
                rounds["started"] += 1
                rounds["active"] = {"number": rounds["started"], "started_at": self.now(), "dispatched": []}
                state["phase"] = "optimizing"
            result = deepcopy(rounds["active"])
        return result

    def record_dispatch(self, forum_dir: 'Path', author: 'str', task_id: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            active = state["rounds"]["active"]
            if active is None or task_id not in state["tasks"]:
                raise ValueError("dispatch requires an active round and known task")
            revision = state["tasks"][task_id]["revision"]
            if any(row["author"] == author and row["task_id"] == task_id and row.get("task_revision", 0) == revision
                   and row.get("base_main_sha", state["main_sha"]) == state["main_sha"]
                   for row in active["dispatched"]):
                raise ValueError("agent/task already dispatched this round at this revision and integration base")
            row = {"author": author, "task_id": task_id, "task_revision": revision,
                   "base_main_sha": state["main_sha"], "at": self.now()}
            active["dispatched"].append(row)
        return row

    def finish_round(self, forum_dir: 'Path', *, outcome: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            active = state["rounds"]["active"]
            if active is None: raise ValueError("no active round")
            if any(row["status"] == "running" for row in state["assignments"].values()):
                raise ValueError("cannot finish a round while workers are running")
            active.update(outcome=outcome, finished_at=self.now())
            state["rounds"]["history"].append(deepcopy(active))
            state["rounds"]["completed"] += 1
            state["rounds"]["active"] = None
            result = deepcopy(active)
        return result

    def register_strategy(self, forum_dir: 'Path', author: 'str', task_id: 'str', title: 'str', description: 'str') -> 'dict':
        if not title.strip() or not description.strip():
            raise ValueError("strategy needs a title and concrete approach")
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            if task_id not in state["tasks"]: raise ValueError("unknown task")
            normalized = " ".join(description.split()).casefold()
            if any(row["task_id"] == task_id and " ".join(row["description"].split()).casefold() == normalized
                   and row["status"] in {"open", "claimed", "running"} for row in state["strategies"].values()):
                raise ValueError("this approach already exists; assist or choose a distinct strategy")
            sid = "strategy-" + str(len(state["strategies"]) + 1)
            row = {"strategy_id": sid, "task_id": task_id, "author": author, "owner": None,
                   "title": title, "description": description, "assistants": [], "status": "open"}
            state["strategies"][sid] = row
            self._event(state, "strategy_registered", author, strategy_id=sid, task_id=task_id)
        return deepcopy(row)

    def claim_strategy(self, forum_dir: 'Path', author: 'str', strategy_id: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            row = state["strategies"][strategy_id]
            if row["owner"] not in {None, author}:
                raise ValueError("strategy is claimed; assist or choose another approach")
            if row["status"] not in {"open", "claimed"}:
                raise ValueError("strategy is no longer claimable")
            task = state["tasks"][row["task_id"]]
            if task["task_id"] not in {t["task_id"] for t in self.ready_tasks(state)}:
                raise ValueError("task has unfinished dependencies or is not active")
            row.update(owner=author, status="claimed")
        return deepcopy(row)

    def configure_assignment(self, forum_dir: 'Path', author: 'str', strategy_id: 'str', worktree: 'Path',
                             base_main_sha: 'str') -> 'dict':
        """Bind controller-provided private tree; no cross-strategy file exclusion."""
        root = Path(worktree).resolve()
        with self.transaction(forum_dir) as state:
            row = state["strategies"][strategy_id]
            task = state["tasks"][row["task_id"]]
            if row["owner"] != author or row["status"] != "claimed":
                raise ValueError("strategy not claimed by this worker")
            if root == Path(state["root"]).resolve() or not root.is_dir():
                raise ValueError("optimization requires an existing private worktree")
            late = state["main_sha"] != base_main_sha
            if late:
                dispatched = (state["rounds"]["active"] or {}).get("dispatched", [])
                if not any(d["author"] == author and d["task_id"] == task["task_id"]
                           and d.get("base_main_sha") == base_main_sha and d.get("worktree") == str(root)
                           and d.get("closed") is False and self._can_replay(state, d) for d in dispatched):
                    raise ValueError("assignment base is stale")
            if any(a["status"] == "running" and (a["author"] == author or Path(a["worktree"]).resolve() == root)
                   for a in state["assignments"].values()):
                raise ValueError("agent or private worktree already has an active assignment")
            aid = "assignment-" + str(len(state["assignments"]) + 1)
            assignment = {"assignment_id": aid, "author": author, "task_id": task["task_id"],
                          "strategy_id": strategy_id, "worktree": str(root), "base_main_sha": base_main_sha,
                          "task_revision": task["revision"], "config_revision": state["config"]["revision"],
                          "round": (state["rounds"]["active"] or {}).get("number"), "status": "running", "at": self.now()}
            state["assignments"][aid] = assignment
            if late:
                assignment["replay"] = self._replay_key(state, assignment, state["main_sha"])
            task["assignments"].append(aid)
            task["status"] = "running"
            row.update(status="running", assignment_id=aid)
        return deepcopy(assignment)

    assign_strategy = configure_assignment

    def _owned(self, state: 'dict', author: 'str', assignment_id: 'str') -> 'dict':
        row = state["assignments"][assignment_id]
        if row["author"] != author or row["status"] != "running":
            raise ValueError("no live assignment owned by this worker")
        if row["task_revision"] != state["tasks"][row["task_id"]]["revision"]:
            raise ValueError("assignment task revision is stale")
        if row["config_revision"] != state["config"]["revision"]:
            raise ValueError("assignment configuration is stale")
        return row

    def _candidate_identities(self, state: 'dict', row: 'dict') -> 'tuple[dict, dict]':

        if row["base_main_sha"] != state["main_sha"] and not self._can_replay(state, row):
            raise MeasurementValidationError([{"code": "assignment_base_changed"}])
        options = {"scope": state["scope"], "lake_args": state["config"].get("lake_args", [])}
        current = optimize_verification.file_identity(Path(state["root"]), **options)
        if current.get("main_sha") != state["main_sha"]:
            raise MeasurementValidationError([{"code": "current_source_changed"}])
        private = optimize_verification.file_identity(Path(row["worktree"]), **options)
        return current, private

    def _candidate_measurement_issues(self, state: 'dict', chunk_id: 'str', measurement,
                                      current_identity: 'dict', private_identity: 'dict') -> 'list[dict]':

        issues = optimize_metrics.measurement_errors(measurement, state["metric"], private_identity,
                                                     subject=chunk_id)
        baseline = state["baseline"]
        original = baseline.get("measurements", {}).get(chunk_id)
        original_identity = baseline.get("source_identity", baseline.get("identity"))
        current = state["measurements"].get(chunk_id)
        for label, previous, identity in (("baseline", original, original_identity),
                                          ("current", current, current_identity)):
            errors = optimize_metrics.measurement_errors(previous, state["metric"], identity, subject=chunk_id)
            issues.extend({**error, "record": label} for error in errors)
            if not errors:
                issues.extend({**error, "compared_to": label} for error in
                              optimize_metrics.comparison_errors(previous, measurement, subject=chunk_id))
        return issues

    def _measurement_judgment_issues(self, chunk_id: 'str', before, after, judgment, *, required: 'bool') -> 'list[dict]':
        qualitative = (isinstance(before, dict) and isinstance(after, dict)
                       and (isinstance(before.get("raw_value"), str) or isinstance(after.get("raw_value"), str)))
        if not qualitative or (judgment is None and not required):
            return []
        if (not isinstance(judgment, dict) or not isinstance(judgment.get("improved"), bool)
                or not judgment.get("reason")):
            return [{"code": "invalid_comparison_judgment", "subject": chunk_id}]
        return []

    def record_candidate_measurement(self, forum_dir: 'Path', author: 'str', assignment_id: 'str', chunk_id: 'str',
                                     raw_value, method: 'dict', evidence, *, evidence_kind="agent_judged",
                                     units=None, comparison_judgment=None) -> 'dict':
        """Retain an optional worker claim; only verification establishes a score."""

        with self.transaction(forum_dir) as state:
            row = self._owned(state, author, assignment_id)
            if chunk_id not in state["tasks"][row["task_id"]]["chunk_ids"]:
                raise MeasurementValidationError([{"code": "unassigned_measurement", "subject": chunk_id}])
            current, private = self._candidate_identities(state, row)
            raw_value = optimize_metrics.parse_score_value(state["metric"], raw_value)
            measurement = optimize_metrics.record_measurement(state["metric"], subject=chunk_id,
                raw_value=raw_value, source_identity=private, method=method, evidence=evidence,
                evidence_kind=evidence_kind, units=units)
            if self._candidate_identities(state, row) != (current, private):
                raise MeasurementValidationError([{"code": "source_changed_during_measurement"}])
            row.setdefault("advisory_measurements", {})[chunk_id] = deepcopy(measurement)
            if comparison_judgment is not None:
                row.setdefault("advisory_judgments", {})[chunk_id] = deepcopy(comparison_judgment)
        return measurement

    def submit_candidate(self, forum_dir: 'Path', author: 'str', assignment_id: 'str', notes: 'str',
                         measurements: 'dict | None' = None, **git_evidence) -> 'dict':

        with self.transaction(forum_dir) as state:
            row = self._owned(state, author, assignment_id)
            if not notes.strip(): raise ValueError("candidate needs explanation and correctness evidence")
            task = state["tasks"][row["task_id"]]
            selected = row.get("advisory_measurements", row.get("measurements", {})) if measurements is None else measurements
            judgments = git_evidence.get("judgments", row.get("advisory_judgments", row.get("judgments", {})))
            allowed_evidence = {"commit_sha", "files", "diff_sha256", "artifact", "judgments"}
            if not set(git_evidence) <= allowed_evidence: raise ValueError("unexpected Git evidence fields")
            if not isinstance(selected, dict) or any(not isinstance(key, str) for key in selected):
                raise MeasurementValidationError([{"code": "invalid_measurement_map"}])
            if not isinstance(judgments, dict) or not set(judgments) <= set(task["chunk_ids"]):
                raise MeasurementValidationError([{"code": "invalid_judgment_map"}])
            issues = []
            current, private = self._candidate_identities(state, row)
            if optimize_verification._git(Path(row["worktree"]), "status", "--porcelain", "--untracked-files=all"):
                issues.append({"code": "candidate_not_committed"})
            if issues:
                raise MeasurementValidationError(issues)
            if (self._candidate_identities(state, row) != (current, private)
                    or optimize_verification._git(Path(row["worktree"]), "status", "--porcelain", "--untracked-files=all")):
                raise MeasurementValidationError([{"code": "source_changed_during_submission"}])
            cid = "candidate-" + str(len(state["candidates"]) + 1)
            candidate = {"candidate_id": cid, "author": author, "assignment_id": assignment_id,
                         "strategy_id": row["strategy_id"], "task_id": row["task_id"], "status": "submitted",
                         "base_main_sha": row["base_main_sha"], "task_revision": row["task_revision"],
                         "config_revision": row["config_revision"], "worktree": row["worktree"],
                         "notes": notes, "measurements": {}, "advisory_measurements": deepcopy(selected), "at": self.now(),
                         "endorsements": [], "objections": []}
            candidate.update(deepcopy(git_evidence))
            candidate.pop("judgments", None)
            candidate["advisory_judgments"] = deepcopy(judgments)
            state["candidates"][cid] = candidate
            row.update(status="submitted", candidate_id=cid, submitted_sha=private["main_sha"])
            if row.pop("replay", None):
                candidate["replay"] = self._replay_key(state, candidate, state["main_sha"])
            state["strategies"][row["strategy_id"]]["status"] = "submitted"
            self._event(state, "candidate_submitted", author, candidate_id=cid, task_id=row["task_id"])
        return deepcopy(candidate)

    def candidate_opinion(self, forum_dir: 'Path', author: 'str', candidate_id: 'str', *, endorse: 'bool',
                          reason: 'str', evidence: 'str' = "") -> 'dict':
        if not reason.strip(): raise ValueError("candidate opinion needs a reason")
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            candidate = state["candidates"][candidate_id]
            row = {"author": author, "reason": reason, "evidence": evidence, "at": self.now()}
            candidate["endorsements" if endorse else "objections"].append(row)
            self._event(state, "candidate_endorsed" if endorse else "candidate_objected", author,
                   candidate_id=candidate_id, reason=reason)
        return row

    def select_candidate(self, forum_dir: 'Path', author: 'str', candidate_id: 'str', reason: 'str') -> 'dict':
        if not reason.strip(): raise ValueError("primary selection needs a rationale")
        with self.transaction(forum_dir) as state:
            self._primary(state, author)
            candidate = state["candidates"][candidate_id]
            if candidate["status"] not in {"checked", "selected"} or candidate.get("verification", {}).get("passed") is not True:
                raise ValueError("selection requires a controller-checked candidate")
            if candidate["base_main_sha"] != state["main_sha"] or candidate["config_revision"] != state["config"]["revision"]:
                raise ValueError("candidate evidence is stale")
            task = state["tasks"][candidate["task_id"]]
            if candidate["task_revision"] != task["revision"]:
                raise ValueError("candidate task revision is stale")
            for other in state["candidates"].values():
                if other["task_id"] == candidate["task_id"] and other["status"] == "selected": other["status"] = "checked"
            candidate.update(status="selected", selection={"author": author, "reason": reason, "at": self.now()})
            self._event(state, "candidate_selected", author, candidate_id=candidate_id)
        return deepcopy(candidate)

    record_selection = select_candidate

    def record_no_improvement(self, forum_dir: 'Path', author: 'str', assignment_id: 'str', reason: 'str',
                              evidence: 'str') -> 'dict':
        if not reason.strip() or not evidence.strip():
            raise ValueError("no-improvement outcome needs attempted approach and evidence")
        with self.transaction(forum_dir) as state:
            row = self._owned(state, author, assignment_id)
            row.update(status="no_improvement", outcome={"reason": reason, "evidence": evidence, "at": self.now()})
            state["strategies"][row["strategy_id"]]["status"] = "no_improvement"
            self._event(state, "no_improvement", author, assignment_id=assignment_id, reason=reason, evidence=evidence)
        return deepcopy(row)

    def request_scope(self, forum_dir: 'Path', author: 'str', task_id: 'str', chunk_ids: 'list[str]', files: 'list[str]',
                      reason: 'str', evidence: 'str' = "") -> 'dict':
        if not reason.strip() or not evidence.strip():
            raise ValueError("scope/group adaptation needs concrete reason and evidence")
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            if task_id not in state["tasks"] or not set(chunk_ids) <= state["chunks"].keys():
                raise ValueError("unknown task or chunk")
            checked = sorted({self.relative_path(path) for path in files})
            rid = "scope-" + str(len(state["scope_requests"]) + 1)
            row = {"request_id": rid, "author": author, "task_id": task_id, "chunk_ids": sorted(set(chunk_ids)),
                   "files": checked, "reason": reason, "evidence": evidence, "status": "pending", "at": self.now()}
            state["scope_requests"][rid] = row
            self._event(state, "scope_requested", author, request_id=rid, task_id=task_id)
        return deepcopy(row)

    @staticmethod
    def _replay_key(state, row, head):
        """Bind permission to retry a patch to the assignment and the new revision."""
        task = state["tasks"][row["task_id"]]
        assignment = state["assignments"].get(row.get("assignment_id"), row)
        keys = ("author", "task_id", "task_revision", "config_revision", "assignment_id",
                "strategy_id", "worktree", "base_main_sha", "candidate_id", "submitted_sha", "commit_sha",
                "diff_sha256", "files", "at")
        return integration.digest([state["run_id"], head, state["config"], state["metric"], state["scope"],
            state["baseline"].get("sha256"), [task[k] for k in ("revision", "dependencies", "chunk_ids", "files")],
            [[item.get(k) for k in keys] for item in (assignment, row)]])

    def _can_replay(self, state, row):
        """Check the saved assignment before a late submission or a retry."""
        task = state["tasks"].get(row["task_id"], {})
        return (bool(row.get("replay")) and task.get("status") in {"running", "pending"}
                and row["task_revision"] == task["revision"] and not task.get("needs_regroup")
                and row["config_revision"] == state["config"]["revision"]
                and (row.get("assignment_id") in state["assignments"] or row.get("closed") is False)
                and row["replay"] == self._replay_key(state, row, state["main_sha"]))

    @staticmethod
    def _independent_tasks(state, inventory, changed, verification, dependencies):
        """Exclude changed files and consumers of either the old or the new imports."""
        old, new = state["files"], (inventory or {}).get("files", {})
        mapped = (verification or {}).get("build", {}).get("selected_modules", {})
        if (not changed or not (verification or {}).get("passed") or not changed <= mapped.keys()
                or old.keys() != new.keys() or not changed <= new.keys()):
            return set()
        imports, unknown = _workflow_core.module_inputs(old, mapped)
        latest, uncertain = _workflow_core.module_inputs(new, mapped, state["root"])
        dirty = changed | unknown | uncertain
        for path, sources in imports.items():
            sources.update(latest[path])
            if old[path] != new[path] or not new[path].get("sha256"):
                dirty.add(path)
        clean = new.keys() - integration.affected(imports, dirty)
        unsafe = {tid for tid, task in state["tasks"].items() if not set(task["files"]) <= clean
                  or not set(task["dependencies"]) <= dependencies.keys() or task.get("needs_regroup")
                  or any(cid not in inventory["chunks"] for cid in task["chunk_ids"])}
        return dependencies.keys() - integration.affected(dependencies, unsafe)

    def refresh_affected(self, forum_dir: 'Path', changed_files: 'list[str]', *, main_sha: 'str',
                         inventory: 'dict | None' = None, measurements: 'dict | None' = None,
                         integrated_task_id: 'str | None' = None, integrated_candidate_id: 'str | None' = None,
                         verification: 'dict | None' = None) -> 'dict':
        """Invalidate dependent work and old-source evidence, never reset budgets."""
        changed = {self.relative_path(path) for path in changed_files}
        with self.transaction(forum_dir) as state:
            integrated = state["candidates"].get(integrated_candidate_id) if integrated_candidate_id else None
            if integrated_candidate_id and not integrated:
                raise ValueError("unknown integrated candidate")
            if integrated and integrated.get("status") == "merged":
                if integrated.get("integrated_sha") != main_sha or state["main_sha"] != main_sha:
                    raise ValueError("integrated candidate checkpoint conflicts with journal")
                return deepcopy(state)
            if integrated and integrated["task_id"] != integrated_task_id:
                raise ValueError("integrated candidate task does not match journal")
            dependencies = {tid: set(task["dependencies"]) for tid, task in state["tasks"].items()
                            if task["status"] != "grouped"}
            affected = integration.affected(dependencies,
                {tid for tid in dependencies if changed.intersection(state["tasks"][tid]["files"])})
            eligible = self._independent_tasks(state, inventory, changed, verification, dependencies)

            def retain(row):
                """Allow replay only across an uninterrupted sequence of independent changes."""
                bound = row.get("assignment_id") in state["assignments"] or row.get("closed") is False
                if (bound and row["task_id"] in eligible
                        and row["task_revision"] == state["tasks"][row["task_id"]]["revision"]
                        and row.get("config_revision") == state["config"]["revision"]
                        and (row["base_main_sha"] == state["main_sha"] or self._can_replay(state, row))):
                    row["replay"] = self._replay_key(state, row, main_sha)
                else:
                    row.pop("replay", None)

            for candidate in state["candidates"].values():
                if (candidate["status"] in {"submitted", "checked", "selected"} or candidate.get("replay")) and candidate["base_main_sha"] != main_sha:
                    retain(candidate)
                    candidate["status"] = "stale"
            for assignment in state["assignments"].values():
                if assignment["status"] == "running":
                    retain(assignment)
                    if assignment["task_id"] in affected:
                        assignment["refresh_required"] = True
            for dispatch in (state["rounds"]["active"] or {}).get("dispatched", []):
                if dispatch.get("closed") is False and dispatch.get("worktree"):
                    retain(dispatch)
            state["main_sha"] = main_sha
            state["review"] = {}
            for tid in affected:
                task = state["tasks"][tid]
                task["revision"] += 1
                task["status"] = "complete" if tid == integrated_task_id else "pending"
            if inventory is not None:
                inventory = deepcopy(inventory)
                missing = set(state["chunks"]) - inventory["chunks"].keys()
                for cid in missing:
                    retained = deepcopy(state["chunks"][cid])
                    retained["missing_from_current_inventory"] = True
                    inventory["chunks"][cid] = retained
                for task in state["tasks"].values():
                    if missing & set(task["chunk_ids"]):
                        task["needs_regroup"] = True
                        if task["task_id"] != integrated_task_id: task["status"] = "pending"
                state["chunks"] = deepcopy(inventory["chunks"])
                state["files"] = deepcopy(inventory["files"])
            if measurements is not None: state["measurements"].update(deepcopy(measurements))
            if integrated:
                integrated.update(status="merged", integrated_sha=main_sha,
                                  integrated_verification=deepcopy(verification or {}))
            self._event(state, "affected_refreshed", "controller", tasks=sorted(affected), main_sha=main_sha)
        return self.load(forum_dir)

    def apply_scope_request(self, forum_dir: 'Path', request_id: 'str') -> 'dict':
        """Apply evidenced in-scope grouping after affected workers have closed.

    Retain prior task/candidate records and redirect dependency edges.  This is
    not permission to expand the user's selected declaration/file scope.
    """
        with self.transaction(forum_dir) as state:
            request = state["scope_requests"][request_id]
            if request["status"] == "applied": return deepcopy(request)
            if request["status"] != "pending": raise ValueError("scope request is no longer pending")
            anchor_id = request["task_id"]
            anchor = state["tasks"][anchor_id]
            if anchor["status"] == "grouped": raise ValueError("scope request refers to a superseded task")
            active = {tid: row for tid, row in state["tasks"].items() if row["status"] != "grouped"}
            owners = {cid: tid for tid, row in active.items() for cid in row["chunk_ids"]}
            if not set(request["chunk_ids"]) <= owners.keys():
                raise ValueError("scope request would widen the selected declaration scope")
            affected = {anchor_id} | {owners[cid] for cid in request["chunk_ids"]}
            allowed_files = {path for row in active.values() for path in row["files"]}
            if not set(request["files"]) <= allowed_files:
                raise ValueError("scope request would widen the selected file scope")
            if any(row["status"] == "running" and row["task_id"] in affected for row in state["assignments"].values()):
                raise ValueError("close affected workers before applying a scope/group request")
            members = sorted({cid for tid in affected for cid in active[tid]["chunk_ids"]})
            files = sorted({path for tid in affected for path in active[tid]["files"]} | set(request["files"]))
            dependencies = sorted({dep for tid in affected for dep in active[tid]["dependencies"]} - affected)
            proposed = deepcopy(active)
            proposed[anchor_id].update(chunk_ids=members, files=files, dependencies=dependencies)
            for tid in affected - {anchor_id}: del proposed[tid]
            for row in proposed.values():
                row["dependencies"] = sorted({anchor_id if dep in affected else dep for dep in row["dependencies"]}
                                             - {row["task_id"]})
            pending = {tid: set(row["dependencies"]) for tid, row in proposed.items()}
            while pending:
                ready = {tid for tid, dependencies in pending.items() if not dependencies}
                if not ready: raise ValueError("scope/group request creates a cyclic task graph; include the cycle explicitly")
                pending = {tid: dependencies - ready for tid, dependencies in pending.items() if tid not in ready}
            for tid, row in proposed.items():
                if row["dependencies"] != active[tid]["dependencies"]:
                    state["tasks"][tid]["revision"] += 1
                    state["tasks"][tid]["status"] = "pending"
                state["tasks"][tid]["dependencies"] = row["dependencies"]
            anchor.update(chunk_ids=members, files=files, dependencies=proposed[anchor_id]["dependencies"],
                          status="pending", revision=anchor["revision"] + 1,
                          reason=request["reason"], grouping_evidence=request["evidence"])
            for tid in affected - {anchor_id}:
                state["tasks"][tid].update(status="grouped", grouped_into=anchor_id,
                                           revision=state["tasks"][tid]["revision"] + 1)
            for candidate in state["candidates"].values():
                if candidate["task_id"] in affected and candidate["status"] in {"submitted", "checked", "selected"}:
                    candidate["status"] = "stale"
            state["review"] = {}
            request.update(status="applied", applied_at=self.now(), grouped_task_ids=sorted(affected), result_task_id=anchor_id)
            self._event(state, "scope_applied", "controller", request_id=request_id, task_id=anchor_id)
            return deepcopy(request)

    def record_workflow_change(self, forum_dir: 'Path', author: 'str', *, original: 'str', problem: 'str',
                               evidence: 'str', revised: 'str', result: 'str') -> 'dict':
        if not all(value.strip() for value in (original, problem, evidence, revised, result)):
            raise ValueError("workflow change needs original procedure, problem, evidence, revision and result")
        with self.transaction(forum_dir) as state:
            self._agent(state, author)
            row = {"author": author, "original": original, "problem": problem, "evidence": evidence,
                   "revised": revised, "result": result, "at": self.now()}
            state["workflow_changes"].append(row)
        return row


optimize_tasks = Tasks()


class _UnsuccessfulTurnError(RuntimeError):
    """A terminal session failure, not a transient transport exception to retry."""


class SpawnCleanupError(RuntimeError):
    """Owned execution could not be closed; never reschedule it as a retry."""


class _CompletionCallbackError(Exception):
    """Keep controller failures out of the backend's transient API retry loop."""

    def __init__(self, error: Exception):
        self.error = error
        super().__init__(str(error))


class Spawn(_spawn_core.ManagedSpawn):
    """Start and stop Optimize workers and record their process identities."""

    PIPELINE = "optimize"
    __file__ = __file__
    __name__ = __name__
    time = time
    _shared_spawn = _shared_spawn
    _UnsuccessfulTurnError = _UnsuccessfulTurnError
    SpawnCleanupError = SpawnCleanupError
    _CompletionCallbackError = _CompletionCallbackError

    _console = Console()
    CompletionCallback = _spawn_core.CompletionCallback

    def _worktree_write_roots(self, cwd: Path, *, profile: str | None = None) -> tuple[Path, ...]:
        """Grant worker source access, plus the shared paths used by existing tools.

    Main-checkout phases retain their existing permissions. Resolve .unity and
    package links: granting their parent would also grant writes to main source.
    This isolates source edits, not mutually distrustful agents' shared state.
    """
        import shutil
        import subprocess

        from .config import find_unity_dir

        cwd = self.Path(cwd).resolve()
        unity = find_unity_dir(cwd)
        if unity is None:
            return ()
        unity = unity.resolve()
        # Optimize worktrees have private .unity directories; their marker binds
        # the source project, while only exact shared runtime children are writable.
        marker = unity / "optimize-worktree.json"
        private = marker.is_file()
        if unity.parent == cwd and not private:
            return ()
        git = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
            cwd=cwd, capture_output=True, text=True, check=True,
        )
        git_dir, common = (self.Path(line).resolve() for line in git.stdout.splitlines())
        # Candidate commits share Git objects/refs/maintenance locks with main.
        # Grant metadata, never the enclosing source checkout.
        roots = [cwd, git_dir, common]
        if private:
            binding = json.loads(marker.read_text())
            project = self.Path(binding["project_root"]).resolve()
            if binding.get("schema") != "optimize-worktree-v1" or project == cwd:
                raise ValueError("invalid Optimize private worktree binding")
            for name in ("forum", "artifacts", "logs", "jobs", "tmp"):
                entry = unity / name
                expected = project / ".unity" / name
                if not entry.is_symlink() or entry.resolve() != expected.resolve():
                    raise ValueError("Optimize shared runtime binding changed: " + name)
                roots.append(entry.resolve())
        else:
            roots.append(unity)
        packages = cwd / ".lake" / "packages"
        if packages.is_dir():
            roots.append(packages.resolve())
        # `unity mcp` uses uvx for local services; keep its existing global cache.
        uv = shutil.which("uv")
        if uv:
            cache = subprocess.run([uv, "cache", "dir"], capture_output=True, text=True, check=True)
            roots.append(self.Path(cache.stdout.strip()).resolve())
        if profile == "retrospective":
            retrospective_library_root = optimize_worktree.retrospective_library_root
            roots.append(retrospective_library_root())
        if any(path != cwd and cwd.is_relative_to(path) for path in roots):
            raise ValueError("optimize shared write access cannot include the source checkout")
        return tuple(dict.fromkeys(roots))

    def _worktree_prompt(self, cwd: Path, *, profile: str | None = None) -> str:
        return (
            f"\n\nWORKTREE WRITE POLICY: Your source workspace is exactly {self.Path(cwd).resolve()}. "
            "Use this directory as workdir/cwd for every shell command and Lean tool. "
            "When your turn permits source changes, keep source and proof edits here. "
            "Administrative planning files are not source edits. Main and other agents' worktrees "
            "are read-only to you, including through absolute paths, ../ paths, and symlinks. "
            "Shared runtime/build directories exist for Unity tools, not as alternate source "
            "workspaces. Use the Forum tools for shared state, candidate submission, and sync; "
            "Unity alone integrates candidates into main. If a write is denied, correct its "
            "destination or report the blocker; do not disable or bypass the restriction."
            + self._planning_file_prompt(profile)
        )

    def _planning_file_prompt(self, profile: str | None) -> str:
        if profile == "critic":
            return (
                " Review is read-only: use native tools or inline JSON arguments to the "
                "shell bridge; do not create or modify planning files or scratch files."
            )
        return (
            " Put inventory exports, plan drafts, tool-argument JSON and temporary planning "
            "helpers only in the supplied UNITY_OPTIMIZE_SCRATCH directory, not the source "
            "root or an ad hoc .unity-tmp directory. For large arguments, use "
            'unity mcp unity-forum <tool> --args-file "$UNITY_OPTIMIZE_SCRATCH/plan.json" '
            "instead of positional JSON. This does not permit source changes in a "
            "source-read-only phase."
        )

    _OPTIMIZE_MCP_ENV_KEYS = (
        "PATH", "UNITY_REAL_LAKE", "UNITY_REAL_LEAN", "UNITY_OPTIMIZE_PROJECT_ROOT",
        "UNITY_OPTIMIZE_TASK_ID", "UNITY_OPTIMIZE_SCORE_REQUEST_ID",
        "UNITY_OPTIMIZE_PHASE_DISPATCH_ID", "UNITY_OPTIMIZE_STRATEGY_ID", "UNITY_OPTIMIZE_AUTHOR",
        "UNITY_OPTIMIZE_WORKTREE", "UNITY_OPTIMIZE_BASE_SHA", "UNITY_OPTIMIZE_PROCESS_RECEIPTS",
        "UNITY_OPTIMIZE_PROFILE", "UNITY_OPTIMIZE_SCRATCH", "UNITY_OPTIMIZE_WORKFLOW",
        "UNITY_OPTIMIZE_LAKE_ARGS", "UNITY_OPTIMIZE_DRAFT_PATH",
        *_spawn_core.PROJECT_ENV_KEYS,
    )

    _OPTIMIZE_UVX_ENV_KEYS = _spawn_core.UVX_ENV_KEYS

    def optimize_mcp_with_runtime_env(
        self, servers: dict, environ: Mapping[str, str],
    ) -> dict:
        """Pass only the permitted worker variables to each local service."""
        return _spawn_core.formal_mcp_with_runtime_env(
            self._OPTIMIZE_MCP_ENV_KEYS, self._OPTIMIZE_UVX_ENV_KEYS, servers, environ,
        )

    _OPTIMIZE_LEAN_INSPECTION_TOOLS = _spawn_core.LEAN_INSPECTION_TOOLS
    _OPTIMIZE_AXLE_INSPECTION_TOOLS = _spawn_core.AXLE_INSPECTION_TOOLS
    _OPTIMIZE_AXLE_PROOF_TOOLS = _spawn_core.AXLE_PROOF_TOOLS
    _OPTIMIZE_ARISTOTLE_INSPECTION_TOOLS = _spawn_core.ARISTOTLE_INSPECTION_TOOLS

    def _optimize_codex_tool_policy(self, mcp_servers: dict, phase: str, *,
                                    score_only: bool = False) -> dict[str, tuple[str, ...]]:
        """Check the requested command and tools against this phase."""
        from .forum.optimize_server import PROFILE_TOOLS, SCORE_TOOLS

        if phase not in PROFILE_TOOLS:
            raise ValueError(f"unknown optimize MCP phase {phase!r}")
        return _spawn_core.codex_tool_policy(
            mcp_servers, "optimize", phase, "unity.forum.optimize_server",
            SCORE_TOOLS if score_only else PROFILE_TOOLS[phase],
            proof=phase == "optimizing" and not score_only, allow_author=True,
        )

    _optimize_codex_policy_overrides = staticmethod(_spawn_core._codex_policy_overrides)

    def _optimize_codex_shell_overrides(self, environ: Mapping[str, str]) -> tuple[str, ...]:
        return _spawn_core.codex_shell_overrides(self._OPTIMIZE_MCP_ENV_KEYS, environ)

    def _process_group_wrapper(self, executable: Path, directory: Path, label: str, *, isolated=False) -> tuple[Path, Path]:
        return self._receipt_wrapper(executable, directory, label, isolated=isolated)

    _last_run_stats: dict[str, dict] = {}
    _delta_buf: dict[str, str] = {}

    _socket_prefix = "uo-"

    async def claude_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                             mcp_servers: dict, *, permission: str = "bypassPermissions",
                             idle_timeout: float = 600.0, subagents=(),
                             env_overrides: dict[str, str] | None = None,
                             own_process_group: bool = False,
                             on_normal_completion: CompletionCallback | None = None) -> str | None:
        """Compatibility entry point; execution uses the shared backend loop."""
        return await self._shared_spawn.claude_spawner(agent, system_prompt, prompt, cwd, mcp_servers,
            permission=permission, idle_timeout=idle_timeout, subagents=subagents,
            env_overrides=env_overrides, own_process_group=own_process_group,
            execution_policy=self._execution_policy(on_normal_completion))

    def _write_codex_config(self, home: Path, agent: Agent, mcp_servers: dict,
                            writable_roots: tuple[Path, ...] = (), *,
                            optimize_phase: str | None = None,
                            score_only: bool = False) -> str | None:
        """Select the tools for the phase and write the Codex settings."""
        policy = (self._optimize_codex_tool_policy(mcp_servers, optimize_phase, score_only=score_only)
                  if optimize_phase is not None else {})
        return _spawn_core._write_codex_config(
            self, home, agent, mcp_servers, writable_roots, project=True, policy=policy,
        )

    # Some custom Responses providers do not expose native MCP. The documented
    # shell bridge remains a transport fallback, not a way around a denied call.
    _OPTIMIZE_CODEX_MCP_NOTE = (
        "\n\nOPTIMIZE MCP TOOLS: Use this phase's advertised native tools when exposed. "
        "If this backend does not expose native MCP, use the shell bridge:\n"
        "    unity mcp unity-forum <tool> '<json-args>'\n"
        "The Optimize forum server is unity-forum (alias forum), not unity_forum or optimize. "
        "Large output may be retained as an artifact; read it "
        "with artifact_read and follow next_offset until complete. Read optimize_brief "
        "for your phase/task binding, then follow your turn's instructions. Preparation "
        "phase names are not task IDs; call optimize_task only for a real bound task. "
        "Use only tools advertised for your phase, and do not import Unity internals or edit "
        "controller state. A transport denial is a configuration blocker, not permission to "
        "bypass permissions. Keep private source edits in your assigned worktree."
    )

    def _codex_mcp_note(self, profile: str, phase: str | None = None) -> str:
        return self._OPTIMIZE_CODEX_MCP_NOTE + self._planning_file_prompt(phase)

    async def codex_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                            mcp_servers: dict, *, permission: str = "bypassPermissions",
                            idle_timeout: float = 600.0, subagents=(),
                            interrupt_event: asyncio.Event | None = None,
                            env_overrides: dict[str, str] | None = None,
                            own_process_group: bool = False,
                            mcp_profile: str = "optimize",
                            on_normal_completion: CompletionCallback | None = None) -> str | None:
        """Compatibility entry point; execution uses the shared backend loop."""
        return await self._shared_spawn.codex_spawner(agent, system_prompt, prompt, cwd, mcp_servers,
            permission=permission, idle_timeout=idle_timeout, subagents=subagents,
            env_overrides=env_overrides, own_process_group=own_process_group,
            execution_policy=self._execution_policy(on_normal_completion),
            interrupt_event=interrupt_event, mcp_profile=mcp_profile)

    async def antigravity_spawner(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                                  mcp_servers: dict, *, permission: str = "bypassPermissions",
                                  idle_timeout: float = 600.0, subagents=(),
                                  env_overrides: dict[str, str] | None = None,
                                  own_process_group: bool = False,
                                  mcp_profile: str = "optimize",
                                  on_normal_completion: CompletionCallback | None = None) -> str | None:
        """Compatibility entry point; execution uses the shared backend loop."""
        sandboxes = []
        cleanup_failed = False
        try:
            return await self._shared_spawn.antigravity_spawner(agent, system_prompt, prompt, cwd, mcp_servers,
                permission=permission, idle_timeout=idle_timeout, subagents=subagents,
                env_overrides=env_overrides, own_process_group=own_process_group,
                execution_policy=self._execution_policy(on_normal_completion, agy_sandboxes=sandboxes),
                mcp_profile=mcp_profile)
        except SpawnCleanupError:
            cleanup_failed = True
            raise
        finally:
            self._finish_agy_sandboxes(sandboxes, cleanup_failed)

    def _optimize_external_tools_prompt(self, mcp_servers: dict) -> str:
        """Describe configured optimization tools without exposing credentials."""
        return _spawn_core._external_tools_prompt(self, 'OPTIMIZE', mcp_servers)

    def _claude_options(self, cwd, system_prompt, mcp_servers, permission, env_overrides):
        scratch = None
        sdk_cwd = None
        isolation = {}
        profile = (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE")
        read_only = profile == "critic" or bool((env_overrides or {}).get("UNITY_OPTIMIZE_SCORE_REQUEST_ID"))
        roots = self._worktree_write_roots(cwd, profile=profile)
        if read_only and not roots:
            raise ValueError("Optimize read-only Claude turns require private worktree isolation")
        if roots:
            claude_worktree_options = optimize_worktree.claude_worktree_options
            scratch = self._claude_sandbox_tmpdir()
            try:
                if read_only:
                    import shlex

                    source = self.Path(cwd).resolve(strict=True)
                    runtime = scratch.resolve(strict=True)
                    if runtime.is_relative_to(source) or source.is_relative_to(runtime):
                        raise ValueError("Claude startup scratch must be outside the source tree")
                    # Claude makes its startup cwd writable, then mounts protected
                    # dotfiles there. Those mount targets must never enter the bound
                    # score snapshot, even temporarily during a tool/report call.
                    sdk_cwd = runtime / "runner"
                    sdk_cwd.mkdir(mode=0o700)
                    sdk_cwd.chmod(0o700)
                    system_prompt += (
                        "\n\nREAD-ONLY SOURCE ACCESS: Claude starts in a private runtime directory, "
                        "not your source workspace. Use absolute paths for Read, Glob, Grep and Lean tools. "
                        "For every source shell command or Unity shell-bridge call, start with "
                        f"`cd -- {shlex.quote(str(source))} && ...`. "
                        "Do not put source or planning files in the runtime directory."
                    )
                    # Stdio services used to inherit the source cwd. Preserve that
                    # contract explicitly; HTTP/in-process server specs are untouched.
                    # Launch the trusted stdlib-only adapter by absolute path in
                    # isolated Python: runner/PYTHONPATH must not supply its imports.
                    stdio_adapter = str(self.Path(__file__).with_name("optimize_stdio_cwd.py").resolve(strict=True))
                    mcp_servers = {
                        name: ({**cfg, "command": sys.executable,
                                "args": ["-I", stdio_adapter, "--cwd", str(source),
                                         "--", cfg["command"], *cfg.get("args", [])]}
                               if cfg.get("command") and not cfg.get("url") else cfg)
                        for name, cfg in mcp_servers.items()
                    }
                isolation = claude_worktree_options(cwd, (*roots, scratch),
                    read_only=read_only, retrospective=profile == "retrospective")
                system_prompt += self._worktree_prompt(cwd, profile="critic" if read_only else profile)
                env_overrides = {**(env_overrides or {}),
                                 **({"PWD": str(sdk_cwd)} if sdk_cwd is not None else {}),
                                 **dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(scratch))}
            except BaseException:
                self._finish_claude(scratch, True, False)
                raise

        return {"system_prompt": system_prompt, "env_overrides": env_overrides,
                "mcp_servers": {name: ({"type": "http", **cfg} if cfg.get("url") else cfg)
                                for name, cfg in mcp_servers.items()},
                "options": isolation, "scratch": scratch,
                **({"sdk_cwd": sdk_cwd} if sdk_cwd is not None else {})}

    def _finish_claude(self, scratch, sdk_closed, cleanup_failed):
        if scratch is not None and sdk_closed and not cleanup_failed:
            import shutil
            shutil.rmtree(scratch)

    def _codex_options(self, agent, cwd, system_prompt, mcp_servers, home, permission, env_overrides, mcp_profile):
        from openai_codex import Sandbox
        score_only = bool((env_overrides or {}).get("UNITY_OPTIMIZE_SCORE_REQUEST_ID"))
        system_prompt = system_prompt + self._codex_mcp_note(
            mcp_profile, "critic" if score_only else (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE"),
        )

        roots = self._worktree_write_roots(cwd, profile=(env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE"))
        if roots:
            system_prompt += self._worktree_prompt(cwd, profile="critic" if score_only else (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE"))
        optimize_phase = None
        policy = {}
        if mcp_profile == "optimize":
            optimize_phase = (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE")
            if optimize_phase is None:
                forum_args = mcp_servers.get("unity-forum", {}).get("args", [])
                if len(forum_args) in {8, 10} and forum_args[6] == "--profile":
                    optimize_phase = forum_args[7]
            if optimize_phase is None:
                raise ValueError("optimize Codex worker requires an explicit phase")
            policy = self._optimize_codex_tool_policy(mcp_servers, optimize_phase, score_only=score_only)
        provider = self._write_codex_config(home, agent, mcp_servers,
                                       writable_roots=roots, optimize_phase=optimize_phase,
                                       score_only=score_only)
        # bypassPermissions ~ full_access; anything more restrictive still needs to edit files.
        sandbox = (Sandbox.workspace_write if roots or permission != "bypassPermissions"
                   else Sandbox.full_access)
        # The critic must use shell-MCP for providers without native MCP. A
        # filesystem-wide read-only sandbox would also forbid its Forum verdict.
        # Preserve worktree sandboxing; phase tools and the controller's exact
        # before/after source/config check enforce the read-only review contract.

        def config_options(agent_env):
            config_kwargs = {}
            if roots:
                # CLI overrides outrank project configuration; workers cannot inherit
                # an extra writable checkout or a full-access project profile.
                config_kwargs["config_overrides"] = (
                    'sandbox_mode="workspace-write"',
                    'approval_policy="never"',
                    "sandbox_workspace_write.writable_roots=" + json.dumps([str(path) for path in roots]),
                    "sandbox_workspace_write.network_access=true",
                    "sandbox_workspace_write.exclude_slash_tmp=true",
                    "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                )
            if mcp_profile == "optimize":
                # Login startup and cached shell state can move elan ahead of optimize's
                # Lake shim even when the app-server process receives the right PATH.
                config_kwargs["config_overrides"] = (
                    config_kwargs.get("config_overrides", ())
                    + self._optimize_codex_shell_overrides(agent_env)
                    + self._optimize_codex_policy_overrides(policy, mcp_servers)
                )
            return config_kwargs

        thread_options = {}
        if roots:
            from openai_codex import ApprovalMode
            thread_options["approval_mode"] = ApprovalMode.deny_all
        return {"system_prompt": system_prompt, "provider": provider, "sandbox": sandbox,
                "config_options": config_options, "thread_options": thread_options}

    def _antigravity_options(self, agent, agy, cwd, system_prompt, prompt, env_overrides, own_process_group,
                            mcp_profile, *, sandboxes=None):
        score_only = bool((env_overrides or {}).get("UNITY_OPTIMIZE_SCORE_REQUEST_ID"))
        profile = (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE")
        read_only = profile == "critic" or score_only
        roots = self._worktree_write_roots(cwd, profile=profile)
        sandbox = None
        if read_only:
            if not own_process_group or sandboxes is None:
                raise ValueError("Optimize AGY read-only turns require owned process cleanup")
            from .optimize_agy_sandbox import prepare_sandbox
            sandbox = prepare_sandbox(agy, cwd, self._agent_env(agent, env_overrides=env_overrides))
            sandboxes.append(sandbox)
            sandbox.preflight()
            import shlex
            system_prompt += (
                "\n\nREAD-ONLY SOURCE: This scoring or review turn cannot change source files. "
                "Your process starts in a private runtime directory outside source. "
                f"Use absolute paths for source reads. Run source commands with cd -- {shlex.quote(str(self.Path(cwd).resolve()))}. "
                "Use the existing Forum tools to submit scores or the review verdict. "
                "Do not create source startup files or change sandbox settings."
            )
        if roots:
            system_prompt += self._worktree_prompt(cwd, profile="critic" if score_only else profile)
        full = system_prompt + self._codex_mcp_note(
            mcp_profile, "critic" if score_only else profile,
        ) + "\n\n---\n\nTASK:\n" + prompt
        cmd = [agy, "--print", full, "--model", agent.model, "--output-format", "stream-json"]
        if not read_only:
            cmd.append("--dangerously-skip-permissions")
        cmd += ["--print-timeout", "72h"]
        pid_file = None
        if own_process_group and os.name == "posix":
            # The host receipt wrapper stays OUTSIDE Bubblewrap. Neither executable
            # nor its retry plan may be writable inside the child's runtime mounts.
            group_dir = sandbox.directory if sandbox else self.Path(tempfile.mkdtemp(prefix="unity-antigravity-group-"))
            if sandbox:
                wrapped, pid_file = self._process_group_wrapper(sandbox.executable, group_dir,
                                                          "antigravity", isolated=True)
            else:
                wrapped, pid_file = self._process_group_wrapper(self.Path(agy), group_dir, "antigravity")
            cmd[0] = str(wrapped)
        if roots:
            # Read-only turns use a private settings overlay with exact runtime
            # write rules and an explicit sandbox-bypass denial. Writers retain
            # their existing native sandbox and headless approval behavior.
            cmd += ["--sandbox"]
            for root in roots:
                if root == self.Path(cwd).resolve() and not read_only:
                    continue
                cmd += ["--add-dir", str(root)]
            if not read_only:
                self._console.print(
                    f"[yellow]{agent.name}: Antigravity worktree isolation is best effort; "
                    "terminal sandbox enabled, editor writes rely on the worktree policy.[/yellow]"
                )

        return {"full": full, "cmd": cmd, "pid_file": pid_file}

    def _finish_agy_sandboxes(self, sandboxes, cleanup_failed):
        if not cleanup_failed:
            for sandbox in sandboxes:
                sandbox.close()

    def _execution_policy(self, on_normal_completion=None, *, started_at=None, agy_sandboxes=None):
        from functools import partial
        return ExecutionPolicy(
            hooks=self, claude_options=self._claude_options, finish_claude=self._finish_claude,
            codex_options=self._codex_options,
            antigravity_options=partial(self._antigravity_options, sandboxes=agy_sandboxes),
            callback_error=_CompletionCallbackError,
            unsuccessful_error=_UnsuccessfulTurnError, cleanup_error=SpawnCleanupError,
            on_normal_completion=on_normal_completion,
            started_at=started_at,
        )

    async def spawn(self, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                    mcp_servers: dict, *, permission: str = "bypassPermissions",
                    idle_timeout: float = 600.0, subagents=(),
                    interrupt_event: asyncio.Event | None = None,
                    log_context: dict | None = None,
                    env_overrides: dict[str, str] | None = None,
                    own_process_group: bool = False,
                    mcp_profile: str = "optimize",
                    on_normal_completion: CompletionCallback | None = None) -> str | None:
        started_at = time.monotonic()
        delegated = False
        sandboxes = []
        cleanup_failed = False
        try:
            if self._stop_requested(cwd):
                return None
            phase = (log_context or {}).get("phase")
            if phase and "UNITY_OPTIMIZE_PROFILE" not in (env_overrides or {}):
                env_overrides = {**(env_overrides or {}), "UNITY_OPTIMIZE_PROFILE": phase}
            if (env_overrides or {}).get("UNITY_OPTIMIZE_SCORE_REQUEST_ID"):
                # Scoring has no planning-write grant, even if the caller supplied a
                # previous writer's scratch path. Keep the existing optimizing profile.
                env_overrides = {**env_overrides, "UNITY_OPTIMIZE_SCRATCH": ""}
            # Other optimize phases keep their own prompts, without proof-development catalogs.
            if (mcp_profile == "optimize"
                    and not (env_overrides or {}).get("UNITY_OPTIMIZE_SCORE_REQUEST_ID")
                    and (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE", phase) == "optimizing"):
                system_prompt += "\n\n" + self._optimize_external_tools_prompt(mcp_servers)
            if mcp_profile == "optimize":
                worker_env = dict(os.environ)
                worker_env.update(self._agent_env(agent, env_overrides=env_overrides))
                mcp_servers = self.optimize_mcp_with_runtime_env(mcp_servers, worker_env)
            policy = self._execution_policy(on_normal_completion, started_at=started_at, agy_sandboxes=sandboxes)
            delegated = True
            return await self._shared_spawn.spawn(agent, system_prompt, prompt, cwd, mcp_servers,
                permission=permission, idle_timeout=idle_timeout, subagents=subagents,
                interrupt_event=interrupt_event, log_context=log_context, env_overrides=env_overrides,
                own_process_group=own_process_group, mcp_profile=mcp_profile, execution_policy=policy)
        except SpawnCleanupError:
            cleanup_failed = True
            raise
        finally:
            self._finish_agy_sandboxes(sandboxes, cleanup_failed)
            # Once delegated, shared dispatch accounts only after owned cleanup.
            if not delegated:
                self._write_run_log(agent, cwd, time.monotonic() - started_at, log_context)


optimize_spawn = Spawn()
optimize_spawn._codex_notifications = _spawn_core.managed_codex_notifications(optimize_spawn)


class Metrics:
    """Record the metric definition and its measurements for Optimize. Only an explicit Evaluator
section can request a helper program."""

    __file__ = __file__

    def digest(self, value) -> 'str':
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False, allow_nan=False).encode()).hexdigest()

    def _sealed(self, value: 'dict') -> 'dict':
        value["sha256"] = self.digest(value)
        return value

    def _valid(self, value: 'dict') -> 'bool':
        return bool(isinstance(value, dict) and value and value.get("sha256") == self.digest({k: v for k, v in value.items() if k != "sha256"}))

    def load_metric(self, root: 'Path', metric_name: 'str') -> 'dict':
        """Read existing metric Markdown and freeze referenced local helper bytes.

    The existing metric command accepts a filename in the Score/Metric function
    sections. Plain filenames, quoted filenames and Markdown links are accepted;
    prose definitions remain prose. Helpers are never executed by this loader.
    """
        root = Path(root).resolve()
        name = Path(metric_name).name.lower().removesuffix(".md")
        if not name or name != metric_name.lower().removesuffix(".md"):
            raise ValueError("metric name must name a project metric, not a path")
        directory = root / ".unity" / "metrics"
        path = directory / (name + ".md")
        if not path.is_file():
            raise ValueError(f"metric '{name}' not found in .unity/metrics")
        if not path.resolve().is_relative_to(directory.resolve()):
            raise ValueError("metric definition escapes .unity/metrics")
        definition = path.read_text()
        sections, primary = {}, definition
        for match in re.finditer(r"(?m)^##\s+(.+)\s*$", definition):
            end = re.search(r"(?m)^##\s+", definition[match.end():])
            stop = match.end() + end.start() if end else len(definition)
            key = match.group(1).strip().lower()
            if key == "secondary limits":
                if key in sections:
                    raise ValueError("Use only one Secondary limits section")
                primary = (definition[:match.start()] + definition[stop:]).rstrip("\n") + "\n"
            sections[key] = definition[match.end():stop].strip()
        helpers = {}
        for section in ("score function", "metric function"):
            value = sections.get(section, "").strip()
            link = re.fullmatch(r"\[[^\]]*\]\(([^)]+)\)", value)
            filename = link.group(1) if link else value.strip("`\"'")
            if filename in {"", "(none)", "none"}:
                continue
            # A prose formula is not interpreted as a filename or shell command.
            if not re.fullmatch(r"[\w./ -]+\.[A-Za-z0-9]+", filename):
                continue
            rel = Path(filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError("metric helper must stay inside .unity/metrics")
            helper = directory / rel
            if not helper.is_file() or not helper.resolve().is_relative_to(directory.resolve()):
                raise ValueError(f"metric helper missing or escapes project metrics: {filename}")
            payload = helper.read_bytes()
            helpers[filename] = {"sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload), "section": section}
        default = Path(__file__).parent / "defaults" / "metrics" / (name + ".md")
        builtin = name if default.is_file() and default.read_text() == primary else None
        result = {"schema_version": 1, "name": name, "definition": definition,
                        "definition_sha256": hashlib.sha256(definition.encode()).hexdigest(),
                        "helpers": helpers, "builtin": builtin,
                        "direction": {"length": "lower", "modularity": "higher", "completion": "lower"}.get(builtin),
                        "units": {"length": "tactic invocations", "modularity": "typed-have / tactics ratio",
                                  "completion": "compiler errors + sorry/axiom"}.get(builtin),
                        "qualification": "Markdown specification; helper presence alone is not execution evidence."}
        # Opt-in only. In particular, retain the exact old metric hash when this
        # section is absent; stopped runs must not acquire a new scoring method.
        if "secondary limits" in sections:
            try:
                limits = json.loads(sections["secondary limits"], object_pairs_hook=validation._object)
            except ValueError as exc:
                raise ValueError("Secondary limits must be a JSON object with unique keys") from exc
            if (not isinstance(limits, dict) or limits.keys() - {"source_bytes", "declarations", "imports"}
                    or any(type(value) is not int or value < 0 for value in limits.values())):
                raise ValueError("Secondary limits must give nonnegative integers for source_bytes, declarations or imports")
            result["secondary_limits"] = limits
        if "evaluator" in sections:
            try:
                evaluator = json.loads(sections["evaluator"])
            except (TypeError, ValueError) as exc:
                raise ValueError("metric Evaluator must be a JSON object") from exc
            if (not isinstance(evaluator, dict)
                    or set(evaluator) - {"protocol", "helper", "interpreter", "timeout_seconds"}
                    or evaluator.get("protocol") != "unity-optimize-score-v1"
                    or not isinstance(evaluator.get("helper"), str)
                    or evaluator.get("helper") not in helpers
                    or not isinstance(evaluator.get("interpreter", "executable"), str)
                    or evaluator.get("interpreter", "executable") not in {"python", "executable"}):
                raise ValueError("unsupported metric evaluator or unfrozen helper")
            timeout = evaluator.get("timeout_seconds")
            if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                        or not math.isfinite(timeout) or timeout <= 0):
                raise ValueError("metric evaluator timeout_seconds must be positive and finite")
            result["evaluator"] = evaluator
        return self._sealed(result)

    def parse_score_value(self, metric: 'dict', raw_value):
        """Normalize a fresh score using only the frozen builtin's numeric contract.

    Never call this on sealed measurements. Custom metrics have no declared
    result type, so preserve their numeric and qualitative inputs as supplied.
    The existing measurement validator still checks evidence, units and binding.
    """
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float, str)):
            raise ValueError("raw metric must be a finite number or qualitative value")
        if isinstance(raw_value, str):
            if not raw_value.strip():
                raise ValueError("qualitative metric value cannot be empty")
        else:
            try:
                finite = math.isfinite(raw_value)
            except OverflowError:
                finite = False
            if not finite:
                raise ValueError("metric value must be finite")
        builtin = metric.get("builtin")
        if builtin not in {"length", "completion", "modularity"}:
            return raw_value
        if builtin == "modularity" and raw_value == "undefined":
            return raw_value  # record_measurement requires zero-denominator evidence.
        message = ("length/completion raw values are nonnegative integer counts"
                   if builtin in {"length", "completion"}
                   else "modularity raw value must be a ratio between zero and one")
        if isinstance(raw_value, str):
            text = raw_value.strip()
            if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text):
                raise ValueError(message)
            try:
                number = Decimal(text)
            except InvalidOperation as exc:
                raise ValueError(message) from exc
        else:
            number = Decimal(raw_value)
        if not number.is_finite():
            raise ValueError(message)
        if builtin in {"length", "completion"}:
            # Match the existing finite-number validator, without allocating an
            # enormous integer from hostile exponent text. Check exact integrality
            # before conversion: float("18.000000000000000001") would lose evidence.
            if number < 0 or number != number.to_integral_value():
                raise ValueError(message)
            # Use float only for the existing finite-range check, never to obtain
            # the integer value. This also retains accepted native integer bounds.
            if not math.isfinite(float(number)):
                raise ValueError(message)
            return int(number)
        # Decimal bounds must precede float conversion: out-of-range text must not
        # round into 0 or 1, and a positive ratio must not silently underflow to 0.
        if not 0 <= number <= 1:
            raise ValueError(message)
        if not isinstance(raw_value, str):
            return raw_value
        parsed = float(number)
        if parsed == 0 and number != 0:
            raise ValueError("modularity ratio is too small to represent without becoming zero")
        return parsed

    def record_measurement(self, metric: 'dict', *, subject: 'str', raw_value, source_identity: 'dict',
                           method: 'dict', evidence, evidence_kind="agent_judged", units=None) -> 'dict':
        """Seal a raw measurement with explicit method, provenance and source.

    `measured` means the supplied evidence records a tool measurement; it is not
    inferred from numeric output. The caller must retain the actual tool output.
    """
        if not self._valid(metric) or not self._valid(source_identity):
            raise ValueError("measurement requires valid frozen metric and source identity")
        if not isinstance(subject, str) or not subject.strip() or not isinstance(method, dict) or not method.get("description"):
            raise ValueError("measurement requires subject and described method")
        if evidence_kind not in {"measured", "agent_judged"} or not evidence:
            raise ValueError("measurement requires explicit evidence and evidence kind")
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float, str)):
            raise ValueError("raw metric must be a finite number or qualitative value")
        if isinstance(raw_value, str) and not raw_value.strip():
            raise ValueError("qualitative metric value cannot be empty")
        if isinstance(raw_value, (int, float)) and not math.isfinite(raw_value):
            raise ValueError("metric value must be finite")
        if metric.get("builtin") in {"length", "completion"} and (not isinstance(raw_value, int) or raw_value < 0):
            raise ValueError("length/completion raw values are nonnegative integer counts")
        undefined_ratio = (raw_value == "undefined" and isinstance(evidence, dict) and evidence.get("zero_denominator") is True)
        if metric.get("builtin") == "modularity" and not undefined_ratio and (not isinstance(raw_value, (int, float)) or not 0 <= raw_value <= 1):
            raise ValueError("modularity raw value must be a ratio between zero and one")
        if metric.get("builtin") and units is not None and units != metric.get("units"):
            raise ValueError("measurement units must match the builtin metric definition")
        direction = metric.get("direction") or method.get("direction")
        if isinstance(raw_value, (int, float)) and direction not in {"lower", "higher"}:
            raise ValueError("custom numeric metric needs an explicit direction in its method")
        if metric.get("direction") and method.get("direction", direction) != direction:
            raise ValueError("measurement method contradicts metric direction")
        return self._sealed({"schema_version": 1, "subject": subject, "raw_value": raw_value,
                        "units": units or metric.get("units"), "direction": direction,
                        "metric_kind": metric.get("builtin"),
                        "metric_sha256": metric["sha256"], "source_sha256": source_identity["sha256"],
                        "method": deepcopy(method), "method_sha256": self.digest(method),
                        "evidence_kind": evidence_kind, "evidence": deepcopy(evidence)})

    def validate_measurement_binding(self, measurement: 'dict', metric: 'dict', source_identity: 'dict', method=None) -> 'bool':
        try:
            bound = bool(self._valid(metric) and self._valid(source_identity) and self._valid(measurement)
                        and measurement.get("metric_sha256") == metric["sha256"]
                        and measurement.get("source_sha256") == source_identity["sha256"]
                        and measurement.get("method_sha256") == self.digest(measurement.get("method"))
                        and measurement.get("evidence")
                        and measurement.get("evidence_kind") in {"measured", "agent_judged"}
                        and (method is None or measurement["method_sha256"] == self.digest(method)))
            if not bound:
                return False
            expected = self.record_measurement(metric, subject=measurement["subject"], raw_value=measurement["raw_value"],
                                          source_identity=source_identity, method=measurement["method"], evidence=measurement["evidence"],
                                          evidence_kind=measurement["evidence_kind"], units=measurement.get("units"))
            return all(measurement.get(key) == value for key, value in expected.items() if key != "sha256")
        except (TypeError, ValueError, KeyError):
            return False

    def _intact(self, value) -> 'bool':
        try:
            return self._valid(value)
        except (TypeError, ValueError):
            return False

    def measurement_errors(self, measurement, metric: 'dict', source_identity: 'dict', *, subject=None) -> 'list[dict]':
        """Explain the existing sealed-record contract without changing evidence.

    These checks are pure and do not infer a score, provenance or improvement.
    Malformed payloads are distinct from records bound to different source bytes
    or Git identity. Callers supply the actual identity they intend to validate.
    """
        context = {"subject": subject} if subject is not None else {}
        if not isinstance(measurement, dict):
            return [{"code": "invalid_measurement_type", **context}]
        if not self._intact(measurement):
            return [{"code": "invalid_measurement_digest", **context}]
        if not self._intact(metric):
            return [{"code": "invalid_metric_digest", **context}]
        if not self._intact(source_identity):
            return [{"code": "invalid_source_identity_digest", **context}]
        errors = []
        for code, field, expected in (
            ("measurement_subject_mismatch", "subject", subject),
            ("measurement_metric_mismatch", "metric_sha256", metric["sha256"]),
            ("measurement_source_mismatch", "source_sha256", source_identity["sha256"]),
        ):
            if (field != "subject" or subject is not None) and measurement.get(field) != expected:
                errors.append({"code": code, "fields": [field], **context})
        method = measurement.get("method")
        if not isinstance(method, dict) or not method.get("description"):
            errors.append({"code": "invalid_measurement_method", "fields": ["method"], **context})
        elif measurement.get("method_sha256") != self.digest(method):
            errors.append({"code": "invalid_measurement_method_digest", "fields": ["method_sha256"], **context})
        if errors:
            return errors
        try:
            expected = self.record_measurement(metric, subject=measurement["subject"], raw_value=measurement["raw_value"],
                source_identity=source_identity, method=method, evidence=measurement["evidence"],
                evidence_kind=measurement["evidence_kind"], units=measurement.get("units"))
        except (TypeError, ValueError, KeyError) as exc:
            return [{"code": "invalid_measurement_record", "reason": str(exc), **context}]
        fields = [key for key, value in expected.items() if key != "sha256" and measurement.get(key) != value]
        return [{"code": "invalid_measurement_record", "fields": fields, **context}] if fields else []

    def comparison_errors(self, before, after, *, subject=None) -> 'list[dict]':
        """Check existing comparison metadata, not values or qualitative judgments."""
        context = {"subject": subject} if subject is not None else {}
        errors = []
        for side, measurement in (("before", before), ("after", after)):
            if not isinstance(measurement, dict):
                errors.append({"code": "invalid_measurement_type", "side": side, **context})
            elif not self._intact(measurement):
                errors.append({"code": "invalid_measurement_digest", "side": side, **context})
        if errors:
            return errors
        fields = [key for key in ("subject", "metric_sha256", "method_sha256", "units", "direction", "metric_kind")
                  if before.get(key) != after.get(key)]
        if subject is not None and (before.get("subject") != subject or after.get("subject") != subject) and "subject" not in fields:
            fields.insert(0, "subject")
        return [{"code": "measurement_comparison_mismatch", "fields": fields, **context}] if fields else []

    def rebind_measurement(self, measurement: 'dict', metric: 'dict', old_identity: 'dict', new_identity: 'dict') -> 'dict':
        """Carry evidence across a commit-only change, never across changed bytes."""
        if not self.validate_measurement_binding(measurement, metric, old_identity) or not self._valid(new_identity):
            raise ValueError("cannot rebind invalid measurement/source evidence")
        if any(old_identity.get(key) != new_identity.get(key) for key in ("files", "config", "scope", "lake_args")):
            raise ValueError("measurement rebinding requires identical source/configuration/scope bytes")
        if old_identity == new_identity:
            return deepcopy(measurement)
        rebound = {key: deepcopy(value) for key, value in measurement.items() if key != "sha256"}
        rebound["source_sha256"] = new_identity["sha256"]
        rebound.setdefault("origin", {"measurement_sha256": measurement["sha256"], "source_sha256": old_identity["sha256"],
                                      "qualification": "Rebound only after exact source/configuration/scope comparison; original measurement evidence retained."})
        return self._sealed(rebound)

    def compare_measurements(self, before: 'dict', after: 'dict', *, judgment=None) -> 'dict':
        if not self._valid(before) or not self._valid(after):
            raise ValueError("invalid measurement digest")
        for key in ("subject", "metric_sha256", "method_sha256", "units", "direction", "metric_kind"):
            if before.get(key) != after.get(key):
                raise ValueError("measurement methods/units/subjects are not comparable")
        old, new = before["raw_value"], after["raw_value"]
        numeric = isinstance(old, (int, float)) and isinstance(new, (int, float))
        if numeric:
            direction = before.get("direction")
            if direction not in {"lower", "higher"}:
                raise ValueError("numeric comparison needs metric direction")
            delta = (old - new) if direction == "lower" else (new - old)
            improved = delta > 0
            percent = delta / old * 100 if before.get("metric_kind") == "length" and old != 0 else None
        else:
            if not isinstance(judgment, dict) or not isinstance(judgment.get("improved"), bool) or not judgment.get("reason"):
                raise ValueError("qualitative comparison requires an explicit evidenced judgment")
            improved, delta, percent = judgment["improved"], None, None
        score = percent if before.get("metric_kind") == "length" else delta if before.get("metric_kind") in {"modularity", "completion"} else None
        qualification = "Comparison uses the recorded method and reported tool/agent evidence, not an independently executed metric scorer; no aggregate score is invented."
        if all(row.get("evidence_kind") == "measured" and isinstance(row.get("evidence"), dict)
               and row["evidence"].get("verifier_owned_execution") is True for row in (before, after)):
            qualification = ("Comparison uses controller-executed scorer output for the frozen method and exact sources; "
                             "this is not independent proof of metric validity or semantic equivalence. No aggregate score is invented.")
        return {"subject": before["subject"], "before": old, "after": new, "improved": improved,
                "delta": delta, "improvement_percent": percent, "zero_baseline": old == 0,
                "improvement_score": score,
                "regressed": delta < 0 if numeric else bool((judgment or {}).get("regressed", False)),
                "before_sha256": before["sha256"], "after_sha256": after["sha256"],
                "evidence_kind": "measured" if numeric and before["evidence_kind"] == after["evidence_kind"] == "measured" else "agent_judged",
                "judgment": deepcopy(judgment), "qualification": qualification}


optimize_metrics = Metrics()


class Verification:
    """Check Optimize builds and record the results for each source revision. The primary agent reviews
the actual changes."""

    artifacts = artifacts
    compare_measurements = optimize_metrics.compare_measurements
    digest = staticmethod(optimize_metrics.digest)
    load_metric = optimize_metrics.load_metric
    validate_measurement_binding = optimize_metrics.validate_measurement_binding
    _RUNTIME = {".git", ".lake", ".unity", ".worktrees", "lake-packages", "__pycache__"}
    _CONFIG = {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}
    _ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    _LOCATION = re.compile(r"^(?:(error|warning|info):\s*)?(.+?\.lean):(\d+):(\d+):\s*(?:(error|warning|info):\s*)?(.*)$")
    _DECL = re.compile(r"(?m)^[ \t]*(?:@\[[^\n]*\][ \t]*)?" + _workflow_core.MODIFIERS + r"(theorem|lemma|def|abbrev|opaque|axiom|constant|instance|structure|class|inductive|example)\b(?:[ \t]+((?:«[^»]*»|[\w'.])+))?")
    _HOLE = re.compile(r"\b(sorry|admit|axiom|constant|unsafe)\b|(?m:^\s*(#exit)\b)|\b(implemented_by|extern)\b")

    def _seal(self, value):
        value["sha256"] = self.digest(value)
        return value

    def _valid(self, value):
        return isinstance(value, dict) and value.get("sha256") == self.digest({k: v for k, v in value.items() if k != "sha256"})

    def _git(self, root, *args, binary=False):
        result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
                                cwd=root, capture_output=True, text=not binary)
        if result.returncode:
            raise ValueError("Optimize Git evidence command failed: " + " ".join(args[:2]))
        return result.stdout if binary else result.stdout.strip()

    def _relative(self, root, name):
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or not path.parts or "\x00" in name:
            raise ValueError("non-project path in Optimize verification")
        target = Path(root) / path
        if not target.resolve().is_relative_to(Path(root).resolve()):
            raise ValueError("Optimize source path escapes project")
        return target

    def _files(self, root, build_dir=".lake/build"):
        """Hash the project inputs outside the build and runtime directories."""
        return _workflow_core.file_hashes(root, build_dir, git=self._git, relative=self._relative, runtime_dirs=self._RUNTIME)

    def file_identity(self, root, scope=None, *, lake_args=()):
        """Hash current Git/source/configuration without compiler/version probes."""
        root, scope = Path(root).resolve(), deepcopy(scope or {})
        files = self._files(root, scope.get("build_dir", ".lake/build"))
        config = {name: sha for name, sha in files.items() if name in self._CONFIG}
        # Active agent/instruction bytes are deliberately not exposed in evidence.
        for name in (".unity/agents.yaml", ".unity/config.yaml", ".unity/UNITY.md", "UNITY.md"):
            path = root / name
            if path.is_file():
                config[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        return self._seal({"schema_version": 1, "main_sha": self._git(root, "rev-parse", "HEAD"),
                      "files": files, "config": config, "scope": scope, "lake_args": list(lake_args)})

    source_identity = file_identity  # Unlike migration's historical helper, no tool probes.

    def mask_source(self, text, *, strings=True, identifiers=True):
        """Mask nested comments and optionally strings; retain byte/line positions."""
        chars, depth, quote, i = list(text), 0, None, 0
        while i < len(text):
            pair, char = text[i:i + 2], text[i]
            if depth:
                if pair in {"/-", "-/"}:
                    depth += 1 if pair == "/-" else -1
                    chars[i:i + 2] = "  "
                    i += 2
                    continue
                chars[i] = "\n" if char == "\n" else " "
            elif quote:
                if (strings and quote == '"') or (identifiers and quote == '»'):
                    chars[i] = "\n" if char == "\n" else " "
                if char == "\\" and quote == '"' and i + 1 < len(text):
                    if strings:
                        chars[i + 1] = " "
                    i += 2
                    continue
                if char == quote:
                    quote = None
            elif pair == "/-":
                chars[i:i + 2] = "  "
                depth, i = 1, i + 2
                continue
            elif pair == "--":
                end = text.find("\n", i)
                end = len(text) if end < 0 else end
                chars[i:end] = " " * (end - i)
                i = end
                continue
            elif char in {'"', '«'}:
                quote = '"' if char == '"' else '»'
                if (strings and quote == '"') or (identifiers and quote == '»'):
                    chars[i] = " "
            i += 1
        return "".join(chars)

    def _header(self, text):
        """Conservative lexical header; ignore comments but keep literal contents."""
        visible, masked = self.mask_source(text, strings=False, identifiers=False), self.mask_source(text)
        depth = 0
        for i, char in enumerate(masked):
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth = max(0, depth - 1)
            boundary = char == "\n" and re.match(r"\n\s*(?:end|namespace|section|variable|universe|open|attribute|set_option|notation|infix|prefix|#)\b", masked[i:])
            where = re.match(r"where\b", masked[i:]) and (i == 0 or not re.match(r"[\w']", masked[i - 1]))
            if depth == 0 and (masked[i:i + 2] == ":=" or where or boundary):
                visible = visible[:i]
                break
        # Normalize whitespace between tokens, not whitespace inside literals or
        # quoted declaration names (which can change the actual statement).
        parts, start, quote, i = [], 0, None, 0
        while i < len(visible):
            char = visible[i]
            if quote:
                if char == "\\" and quote == '"':
                    i += 2
                    continue
                if char == quote:
                    parts.append(visible[start:i + 1])
                    start, quote = i + 1, None
            elif char in {'"', '«'}:
                parts.extend(visible[start:i].split())
                start, quote = i, '"' if char == '"' else '»'
            i += 1
        parts.extend(visible[start:].split())
        return " ".join(parts)

    def _source_record(self, text):
        masked, counts, declarations = self.mask_source(text, identifiers=False), Counter(), []
        matches = list(self._DECL.finditer(masked))
        for index, match in enumerate(matches):
            kind, name = match.groups()
            name = name if name and name not in {"where", "extends"} else "<anonymous-" + kind + ">"
            counts[name] += 1
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            declarations.append({"name": name, "ordinal": counts[name], "kind": kind,
                                 "header": self._header(text[match.start():end]), "offset": match.start(),
                                 "line": text.count("\n", 0, match.start()) + 1})
        holes, occurrences = [], Counter()
        for match in self._HOLE.finditer(self.mask_source(text)):
            kind = next(group for group in match.groups() if group)
            owner = next((d for d in reversed(declarations) if d["offset"] <= match.start()), {})
            key = (kind, owner.get("name", "<commands>"), owner.get("ordinal", 0))
            occurrences[key] += 1
            holes.append({"kind": kind, "declaration": key[1], "declaration_ordinal": key[2],
                          "occurrence": occurrences[key], "line": text.count("\n", 0, match.start()) + 1})
        return {"declarations": declarations, "holes": holes}

    def _source_audit(self, root, files):
        rows = {}
        for name in files:
            if name.endswith(".lean") and name != "lakefile.lean":
                path = self._relative(root, name)
                if path.is_symlink():
                    rows[name] = {"symlink": True}
                else:
                    payload = path.read_bytes()
                    if hashlib.sha256(payload).hexdigest() != files[name]:
                        raise ValueError("source changed during source audit")
                    rows[name] = self._source_record(payload.decode())
        return rows

    def audit_sources(self, root, baseline):
        """Compare named headers and owner-aware trust tokens with frozen baseline."""
        root = Path(root).resolve()
        before = baseline.get("audit", {}).get("sources", baseline.get("sources", {}))
        current = self._source_audit(root, self._files(root, baseline.get("scope", {}).get("build_dir", ".lake/build")))
        issues, inherited, introduced = [], [], []
        for name in sorted(set(before) | set(current)):
            old, new = before.get(name, {}), current.get(name, {})
            if name not in current:
                issues.append({"kind": "removed_source_file", "path": name})
            if new.get("symlink"):
                issues.append({"kind": "source_symlink", "path": name})
            previous = {(d["name"], d["ordinal"]): d for d in old.get("declarations", [])}
            latest = {(d["name"], d["ordinal"]): d for d in new.get("declarations", [])}
            for key, declaration in previous.items():
                if key not in latest:
                    issues.append({"kind": "removed_declaration", "path": name, "name": key[0]})
                elif declaration["header"] != latest[key]["header"]:
                    # Completion may replace an axiom/constant by a theorem with
                    # exactly the same remaining statement, not remove the claim.
                    old_header = re.sub(r"^(axiom|constant)\b", "theorem", declaration["header"])
                    new_header = re.sub(r"^(lemma)\b", "theorem", latest[key]["header"])
                    allowed = baseline.get("metric", {}).get("builtin") == "completion" and old_header == new_header
                    if not allowed:
                        issues.append({"kind": "changed_declaration_header", "path": name, "name": key[0]})
            key = lambda row: (row["kind"], row["declaration"], row["declaration_ordinal"], row["occurrence"])
            old_holes = {key(row) for row in old.get("holes", [])}
            for row in new.get("holes", []):
                record = {"path": name, **row}
                (inherited if key(row) in old_holes else introduced).append(record)
        issues.extend({**row, "kind": "introduced_" + row["kind"].lstrip("#")} for row in introduced)
        return {"passed": not issues, "sources": current, "issues": issues,
                "inherited": inherited, "introduced": introduced,
                "holes_remaining": sum(row["kind"] in {"sorry", "admit", "axiom", "constant"} for row in inherited + introduced),
                "qualification": "Lexical declaration-header and trust-token audit, not elaborated type equality or semantic equivalence; primary patch review remains required."}

    def _parse_diagnostics(self, output, root):
        rows = []
        for line in self._ANSI.sub("", output).splitlines():
            match = self._LOCATION.match(line)
            if match:
                first, filename, number, column, second, message = match.groups()
                path = Path(filename)
                if path.is_absolute():
                    try:
                        path = path.relative_to(root)
                    except ValueError:
                        path = None
                if path is not None and ".." in path.parts:
                    path = None
                row = {"path": path.as_posix() if path else None, "line": int(number), "column": int(column),
                       "severity": second or first or "error", "message": message}
            elif line.startswith(("error:", "fatal error:", "PANIC", "uncaught exception")) and line not in {"error: build failed", "error: Lean exited with code 1"}:
                row = {"path": None, "line": None, "column": None, "severity": "error", "message": line}
            else:
                continue
            rows.append({**row, "id": "diagnostic-" + self.digest(row)[:20]})
        return rows

    def scope_build_commands(self, scope=None, lake_args=(), *, modules=()):
        default = ["lake", *lake_args, "--rehash", "build"]
        selected = sorted(set((scope or {}).get("modules", [])) | set(modules))
        return [default, [*default, *["+" + module.removeprefix("+") for module in selected]]] if selected else [default]

    def build_scope(self, root, *, scope=None, lake_args=(), project_root=None, on_output=None, selected_files=()):
        """Run the full configured default build and any explicit selected modules."""
        optimize_jobs = optimize_workspace
        root, owner = Path(root).resolve(), Path(project_root or root).resolve()
        scope = deepcopy(scope or {})
        lake_args = optimize_workspace.checked_lake_args(lake_args)
        requested = sorted(set(selected_files or ()))
        if any(not isinstance(name, str) or not name.endswith(".lean") or name == "lakefile.lean" for name in requested):
            raise ValueError("selected checks must name project Lean modules, not Lake configuration")
        for name in requested:
            self._relative(root, name)
        builds, diagnostics, seen = [], [], set()
        with optimize_jobs._build_lock(owner):
            before = self.file_identity(root, scope=scope, lake_args=lake_args)
            present = [name for name in requested if (root / name).is_file()]
            layout = optimize_workspace.discover(root, present, lake_args=lake_args) if present else {"modules": {}, "unmatched": [], "issues": []}
            if present and layout.get("build_dir", ".lake/build") != scope.get("build_dir", ".lake/build"):
                raise ValueError("Lake build directory differs from frozen Optimize scope")
            mapped = {name: layout["modules"][name] for name in present if name in layout["modules"]}
            unchecked = sorted(set(requested) - set(mapped))
            commands = self.scope_build_commands(scope, lake_args, modules=mapped.values())
            for command in commands:
                result = optimize_jobs.run(owner, command, cwd=root, task_id="workflow-build", serialize_build=True, on_output=on_output)
                output = (result.stdout or "") + "\n" + (result.stderr or "")
                rows = self._parse_diagnostics(output, root)
                if result.returncode and not any(row["severity"] == "error" for row in rows):
                    rows.append({"path": None, "line": None, "column": None, "severity": "error",
                                 "message": "Build failed without a located diagnostic; inspect exact log.", "id": "unlocated-build-failure"})
                log = self.artifacts.store_text(owner / ".unity" / "artifacts", output, kind="optimize_build", producer="Unity",
                                           metadata={"command": command, "source_sha256": before["sha256"], "returncode": result.returncode})
                builds.append({"command": command, "returncode": result.returncode, "passed": result.returncode == 0 and not any(row["severity"] == "error" for row in rows),
                               "source_sha256": before["sha256"], "log_ref": log, "diagnostics": rows})
                for row in rows:
                    if self.digest(row) not in seen:
                        diagnostics.append(row)
                        seen.add(self.digest(row))
            after = self.file_identity(root, scope=scope, lake_args=lake_args)
        stable = before == after
        errors = [row for row in diagnostics if row["severity"] == "error"]
        passed = stable and not unchecked and all(row["passed"] for row in builds)
        return {"passed": passed, "completed": passed, "source_stable": stable, "source_identity": before,
                "source_sha256": before["sha256"], "commands": commands,
                "builds": builds, "diagnostics": diagnostics, "errors": errors,
                "selected_files": requested, "selected_modules": mapped, "unchecked_files": unchecked,
                "workspace": layout,
                "warnings": [row for row in diagnostics if row["severity"] == "warning"],
                "returncode": next((row["returncode"] for row in builds if row["returncode"]), 0),
                "qualification": "Configured default targets plus selected modules resolved through actual Lake ownership; unowned/missing files are unchecked, never counted as passed. No additional executable tests are implied."}

    def _bound(self, subject, row, metric, identity, method=None):
        """Check the task name as well as the source, metric and method."""
        return self.validate_measurement_binding(row, metric, identity, method) and row["subject"] == subject

    def _secondary_source(self, root, identity):
        """Count the bytes, declarations and imports in all project Lean files."""
        files, size, declarations = {}, 0, 0
        for path, sha in identity["files"].items():
            if not path.endswith(".lean") or path == "lakefile.lean":
                continue
            source = self._relative(root, path)
            if source.is_symlink():
                raise ValueError("Cannot measure secondary limits on a source link")
            data = source.read_bytes()
            if hashlib.sha256(data).hexdigest() != sha:
                raise ValueError("Source changed during secondary measurement")
            size += len(data)
            imports = []
            for _, command in optimize_tasks._commands(optimize_tasks.mask_source(data.decode()).splitlines()):
                kind = command["kind"]
                if kind == "import":
                    names = re.sub(r"^all\s+", "", command["rest"].strip())
                    imports.extend(re.findall(optimize_tasks._IDENT, names))
                elif kind in optimize_tasks._DECL:
                    declarations += 1
            files[path] = {"imports": imports}
        return self._seal({"source_sha256": identity["sha256"], "files": files,
                           "counts": {"source_bytes": size, "declarations": declarations,
                                      "imports": sum(len(row["imports"]) for row in files.values())}})

    def _secondary_report(self, before, after, limits):
        """Compare both source inventories. Follow imports in both revisions."""
        graph, modules, uncertain = defaultdict(set), {}, set()
        old, new = before.get("secondary_source"), after.get("secondary_source")
        for record, source, identity in ((before, old, before["identity"]), (after, new, after["source_identity"])):
            if not self._valid(source) or source.get("source_sha256") != identity["sha256"]:
                raise ValueError("Missing or stale secondary measurement")
            mapped = record["build"]["selected_modules"]
            modules.update(mapped)
            edges, unknown = _workflow_core.module_inputs(source["files"], mapped)
            uncertain.update(unknown)
            for path, inputs in edges.items():
                graph[path].update(inputs)
        left, right = before["identity"]["files"], after["source_identity"]["files"]
        changed = {path for path in graph if left.get(path) != right.get(path)}
        direct = {path for path, inputs in graph.items() if inputs & changed}
        downstream = integration.affected(graph, direct)
        growth = {k: new["counts"][k] - value for k, value in old["counts"].items()}
        issues = [{"kind": "secondary_limit_exceeded", "measure": name, "growth": growth[name], "limit": limit}
                  for name, limit in sorted(limits.items()) if growth[name] > limit]
        return {"passed": not issues, "issues": issues, "limits": deepcopy(limits), "growth": growth,
                "before": dict(old["counts"]), "after": dict(new["counts"]), "changed_files": sorted(changed),
                "before_sha256": old["source_sha256"], "after_sha256": new["source_sha256"],
                "downstream_files": sorted(downstream), "unresolved_import_files": sorted(uncertain),
                "downstream_modules": sorted({modules.get(path, ".".join(Path(path).with_suffix("").parts))
                                              for path in downstream}),
                "qualification": "Counts use Lean source text. Import paths can be incomplete. Keep all build checks."}

    def capture_baseline(self, root, *, metric, scope, measurements=None, lake_args=(), project_root=None):
        root = Path(root).resolve()
        if not self._valid(metric):
            raise ValueError("baseline requires a frozen metric")
        if self.load_metric(root, metric["name"]) != metric:
            raise ValueError("metric definition or helper bytes changed")
        build = self.build_scope(root, scope=scope, lake_args=lake_args, project_root=project_root)
        identity = self.file_identity(root, scope=scope, lake_args=lake_args)
        if not build["source_stable"] or build["source_identity"] != identity:
            raise ValueError("source changed while recording Optimize baseline")
        if not build["passed"] and metric.get("builtin") != "completion":
            raise ValueError("baseline build failed; only completion accepts an initially broken project")
        measured = deepcopy(measurements or {})
        for subject, row in measured.items():
            if not self._bound(subject, row, metric, identity):
                raise ValueError("baseline measurement is not source/metric bound")
        audit = {"sources": self._source_audit(root, identity["files"])}
        extra = {"secondary_source": self._secondary_source(root, identity)} if "secondary_limits" in metric else {}
        if self.file_identity(root, scope=scope, lake_args=lake_args) != identity or self.load_metric(root, metric["name"]) != metric:
            raise ValueError("source or metric changed while recording Optimize baseline")
        return self._seal({"schema_version": 1, "created_at": time.time(), "identity": identity,
                      "source_identity": identity, "main_sha": identity["main_sha"], "scope": deepcopy(scope),
                      "metric": deepcopy(metric), "build": build, "measurements": measured,
                      "audit": audit, **extra})

    def _comparisons(self, baseline, measurements, metric, identity, judgments=None):
        comparisons, issues = {}, []
        original = baseline.get("measurements", {})
        if not original:
            issues.append({"kind": "missing_baseline_measurements"})
        for subject in sorted(set(original) | set(measurements)):
            before, after = original.get(subject), measurements.get(subject)
            if before is None or after is None:
                issues.append({"kind": "measurement_coverage_changed", "subject": subject})
            elif not self._bound(subject, before, metric, baseline["identity"]):
                issues.append({"kind": "invalid_baseline_measurement", "subject": subject})
            elif not self._bound(subject, after, metric, identity):
                issues.append({"kind": "stale_current_measurement", "subject": subject})
            else:
                try:
                    comparisons[subject] = self.compare_measurements(before, after, judgment=(judgments or {}).get(subject))
                except ValueError as exc:
                    issues.append({"kind": "incomparable_measurement", "subject": subject, "reason": str(exc)})
        return comparisons, issues

    def _patch(self, root, baseline, files, owner):
        """Retain exact tracked diff and added-file bytes, bound to the file map.

    This does not claim an independent rebuild or replay of a dirty baseline.
    """
        base = baseline["identity"]
        before, after = base["files"], files
        changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
        patch = self._git(root, "diff", "--binary", base["main_sha"], "--", *changed, binary=True) if changed else b""
        extra = {}
        tracked = set(self._git(root, "ls-files", "-z").split("\x00"))
        for name in changed:
            if name in after and name not in tracked:
                path = self._relative(root, name)
                if not path.is_symlink():
                    extra[name] = self.artifacts.store_text(owner / ".unity" / "artifacts", path.read_text(), kind="optimize_added_file", producer="Unity")
        record = self.artifacts.store_text(owner / ".unity" / "artifacts", patch.decode(), kind="optimize_patch", producer="Unity")
        return {"passed": True, "base_sha": base["main_sha"], "baseline_file_map_sha256": self.digest(before),
                "current_file_map_sha256": self.digest(after), "changed_files": changed, "patch_ref": record,
                "added_files": extra, "qualification": "Git diff plus added-file artifacts and exact baseline/current hashes; not semantic equivalence or an independent rebuild."}

    @staticmethod
    def _verify(root, *, baseline, metric, scope, measurements, task=None, lake_args=(), project_root=None, judgments=None,
                comparison=None, config_revision=0, selected_files=None, final=False, build_result=None):
        root, owner = Path(root).resolve(), Path(project_root or root).resolve()
        if not optimize_verification._valid(baseline) or not optimize_verification._valid(metric) or baseline.get("metric") != metric:
            raise ValueError("Optimize baseline/metric is missing or has changed")
        if optimize_verification.load_metric(root, metric["name"]) != metric:
            raise ValueError("metric definition or helper bytes changed")
        if baseline.get("scope") != scope:
            raise ValueError("Optimize scope differs from frozen baseline")
        if selected_files is None:
            selected_files = (task or {}).get("files", scope.get("files", []))
        selected_files = sorted({name for name in selected_files if name.endswith(".lean") and name != "lakefile.lean"})
        build = (deepcopy(build_result) if build_result is not None else
                 optimize_verification.build_scope(root, scope=scope, lake_args=lake_args, project_root=owner, selected_files=selected_files))
        if build_result is not None and set(build.get("selected_files", [])) != set(selected_files):
            raise ValueError("verification build does not cover the selected files")
        identity = optimize_verification.file_identity(root, scope=scope, lake_args=lake_args)
        audit = optimize_verification.audit_sources(root, baseline)
        if final and comparison is not None:
            raise ValueError("final verification compares against the original baseline")
        comparison = comparison or baseline
        if comparison is not baseline:
            if not optimize_verification._valid(comparison.get("identity", {})) or comparison.get("metric", metric) != metric:
                raise ValueError("candidate comparison needs valid current identity and same metric")
        comparisons, issues = optimize_verification._comparisons(comparison, measurements, metric, identity, judgments)
        extra = {}
        if "secondary_limits" in metric:
            extra["secondary_source"] = optimize_verification._secondary_source(root, identity)
            extra["secondary"] = optimize_verification._secondary_report(
                comparison, {"source_identity": identity, "build": build, **extra}, metric["secondary_limits"])
            issues.extend(extra["secondary"]["issues"])
        issues.extend(audit["issues"])
        if not build["source_stable"] or build["source_identity"] != identity:
            issues.append({"kind": "snapshot_changed_during_verification"})
        if not build["passed"] and (final or metric.get("builtin") != "completion"):
            issues.append({"kind": "required_build_failed"})
        if build["unchecked_files"]:
            issues.append({"kind": "selected_files_unchecked", "files": build["unchecked_files"]})
        if not any(row["improved"] for row in comparisons.values()):
            issues.append({"kind": "no_improvement_found"})
        if any(row["regressed"] for row in comparisons.values()):
            issues.append({"kind": "metric_regression"})
        if final and metric.get("builtin") == "completion" and (audit["holes_remaining"] or any(row["raw_value"] != 0 for row in measurements.values())):
            issues.append({"kind": "completion_not_zero"})
        patch = optimize_verification._patch(root, baseline, identity["files"], owner)
        after = optimize_verification.file_identity(root, scope=scope, lake_args=lake_args)
        if after != identity:
            issues.append({"kind": "source_changed_during_patch_recording"})
        if optimize_verification.load_metric(root, metric["name"]) != metric:
            issues.append({"kind": "metric_changed_during_verification"})
        return optimize_verification._seal({"schema_version": 1, "snapshot_id": "optimize-review-" + uuid.uuid4().hex,
                      "created_at": time.time(), "main_sha": identity["main_sha"], "source_identity": identity,
                      "baseline_sha256": baseline["sha256"], "metric_sha256": metric["sha256"],
                      "config_revision": config_revision,
                      "selected_files": selected_files,
                      "scope": deepcopy(scope), "passed": not issues, "issues": issues,
                      "final": final, "task": deepcopy(task), "build": build, "builds": build["builds"],
                      "hole_audit": audit, "patch": patch, "measurements": deepcopy(measurements),
                      "comparisons": comparisons, **extra,
                      "qualification": "Controller builds are machine evidence. Metric records retain reported tool/agent provenance, not independent scorer execution; metric validity and semantic preservation remain primary review judgments."})

    def verify_candidate(self, root, **kwargs):
        return self._verify(root, **kwargs, final=False)

    def verify_final(self, root, **kwargs):
        return self._verify(root, **kwargs, final=True)

    async def score_source(self, root, *, metric, scope, subjects, original_methods, evaluator,
                           run_checked, project_root=None, selected_files=None, lake_args=(),
                           cache=None, comparison_records=None):
        """Build and score one source; no build lock spans the evaluator await.

    Cache reuse requires an exact source, metric, method and build binding.
    Stale current records are ignored, never relabeled or made into a task gate.
    """
        score_snapshot = optimize_scoring.score_snapshot
        root = Path(root).resolve()
        owner = Path(project_root or root).resolve()
        subjects = sorted(set(subjects))
        selected = sorted(set(selected_files if selected_files is not None else scope.get("files", [])))
        selected = [name for name in selected if name.endswith(".lean") and name != "lakefile.lean"]
        identity = self.file_identity(root, scope=scope, lake_args=lake_args)
        if self.load_metric(root, metric["name"]) != metric:
            raise ValueError("metric definition or helper bytes changed")
        cached = cache if isinstance(cache, dict) else {}
        records = cached.get("measurements", {})
        build = cached.get("build", {})
        records = records if isinstance(records, dict) else {}
        build = build if isinstance(build, dict) else {}
        comparable_cache = (not comparison_records or all(
            isinstance(records.get(subject), dict) and
            isinstance(comparison_records.get(subject), dict) and
            isinstance(records[subject].get("raw_value"), (int, float)) and
            isinstance(comparison_records[subject].get("raw_value"), (int, float))
            for subject in subjects) or cached.get("comparison_measurements") == comparison_records)
        cache_valid = (cached.get("identity", cached.get("source_identity")) == identity
            and cached.get("metric", metric) == metric and build.get("source_stable")
            and build.get("source_identity") == identity
            and set(build.get("selected_files", [])) == set(selected)
            and (build.get("passed") or metric.get("builtin") == "completion")
            and comparable_cache and all(self._bound(subject, records.get(subject), metric, identity,
                (original_methods or {}).get(subject)) for subject in subjects))
        if cache_valid:
            return {"identity": identity, "metric": deepcopy(metric),
                "measurements": {subject: deepcopy(records[subject]) for subject in subjects},
                "judgments": {subject: deepcopy(cached["judgments"][subject]) for subject in subjects
                              if subject in cached.get("judgments", {})},
                "build": deepcopy(build), "scoring": deepcopy(cached.get("scoring")),
                "reused_exact_snapshot": True}
        build = await run_checked(self.build_scope, root, scope=scope, lake_args=lake_args,
                                  project_root=owner, selected_files=selected)
        after_build = self.file_identity(root, scope=scope, lake_args=lake_args)
        if not build.get("source_stable") or build.get("source_identity") != identity or after_build != identity:
            raise ValueError("source changed during verification build")
        scoring = await score_snapshot(root, metric=metric, subjects=subjects,
            source_identity=identity, build_result=build, original_methods=original_methods,
            evaluator=evaluator, comparison_records=comparison_records, project_root=owner)
        return {"identity": identity, "metric": deepcopy(metric), "measurements": scoring["measurements"],
            "judgments": scoring["judgments"], "build": build, "scoring": scoring,
            "reused_exact_snapshot": False}

    async def complete_baseline_scored(self, baseline, root, *, subjects, evaluator, run_checked,
                                        project_root=None, original_methods=None):
        """Complete an unsealed original baseline without replacing its source.

    The caller owns the initial baseline seal. This function returns a new value
    and never changes the saved baseline or resets any existing workflow state.
    """
        score_snapshot = optimize_scoring.score_snapshot
        if not self._valid(baseline):
            raise ValueError("baseline scoring requires an intact original snapshot")
        root = Path(root).resolve()
        metric, identity = baseline["metric"], baseline["identity"]
        if self.file_identity(root, scope=baseline["scope"], lake_args=identity.get("lake_args", ())) != identity:
            raise ValueError("original source changed before baseline scoring")
        if baseline.get("measurements"):
            if (set(baseline["measurements"]) != set(subjects)
                    or any(not self._bound(subject, row, metric, identity)
                           for subject, row in baseline["measurements"].items())):
                raise ValueError("existing baseline measurements are incomplete or invalid; retained unchanged")
            # Preserving an already populated original method is mandatory, even if
            # the caller passes a conflicting replacement method mapping.
            recorded = {subject: row["method"] for subject, row in baseline["measurements"].items()}
            if original_methods is not None and original_methods != recorded:
                raise ValueError("cannot replace original baseline measurement methods")
            # No implicit method/evidence migration of a retained baseline. This
            # also makes an interrupted baseline-completion call idempotent.
            return deepcopy(baseline)
        scoring = await score_snapshot(root, metric=metric, subjects=subjects,
            source_identity=identity, build_result=baseline["build"], original_methods=original_methods or {},
            evaluator=evaluator, project_root=project_root)
        result = deepcopy(baseline)
        result.update(measurements=scoring["measurements"], scoring=scoring)
        return self._seal({key: value for key, value in result.items() if key != "sha256"})

    async def _verify_scored(self, root, *, baseline, metric, scope, evaluator, run_checked,
                             before_root=None, task=None, lake_args=(), project_root=None,
                             config_revision=0, selected_files=None, subjects=None,
                             before_cache=None, after_cache=None, current_measurements=None, final=False):
        if not self._valid(baseline) or baseline.get("metric") != metric or baseline.get("scope") != scope:
            raise ValueError("Optimize baseline/metric/scope is missing or has changed")
        subjects = sorted(set(subjects if subjects is not None else
            (task or {}).get("chunk_ids", baseline.get("measurements", {}))))
        original = baseline.get("measurements", {})
        if not subjects or any(subject not in original for subject in subjects):
            raise ValueError("verification requires original measurements for every subject")
        if any(not self._bound(subject, original[subject], metric, baseline["identity"]) for subject in subjects):
            raise ValueError("verification requires valid original measurements for every subject")
        methods = {subject: deepcopy(original[subject]["method"]) for subject in subjects}
        selected = selected_files if selected_files is not None else (task or {}).get("files", scope.get("files", []))
        owner = Path(project_root or before_root or root).resolve()
        if final:
            if set(subjects) != set(original) or before_root is not None:
                raise ValueError("final scoring compares every subject against the original baseline")
            comparison = baseline
        else:
            if before_root is None:
                raise ValueError("candidate scoring needs the exact accepted before-source")
            comparison = await self.score_source(before_root, metric=metric, scope=scope, subjects=subjects,
                original_methods=methods, evaluator=evaluator, run_checked=run_checked,
                project_root=owner, selected_files=selected, lake_args=lake_args,
                cache=before_cache if before_cache is not None else current_measurements)
            if "secondary_limits" in metric:
                comparison["secondary_source"] = await run_checked(self._secondary_source, before_root, comparison["identity"])
        # Old candidate snapshots contain worker-supplied measurement records, not
        # verifier-owned scoring. Retain them as history but score their source anew.
        # This restriction does not replace or invalidate the original baseline.
        cached_score = after_cache.get("scoring") if isinstance(after_cache, dict) else None
        if not (isinstance(cached_score, dict) and self._valid(cached_score)
                and cached_score.get("metric_sha256") == metric["sha256"]
                and cached_score.get("source_identity") == after_cache.get("identity", after_cache.get("source_identity"))
                and cached_score.get("measurements") == after_cache.get("measurements")
                and cached_score.get("judgments") == after_cache.get("judgments")):
            after_cache = None
        after = await self.score_source(root, metric=metric, scope=scope, subjects=subjects,
            original_methods=methods, evaluator=evaluator, run_checked=run_checked,
            project_root=owner, selected_files=selected, lake_args=lake_args,
            comparison_records=comparison["measurements"], cache=after_cache)
        if not final and self.file_identity(before_root, scope=scope, lake_args=lake_args) != comparison["identity"]:
            raise ValueError("accepted source changed during candidate scoring")
        with trial.observe("verification") if final else nullcontext():
            snapshot = await run_checked(self._verify, root, baseline=baseline, metric=metric, scope=scope,
                measurements=after["measurements"], task=task, lake_args=lake_args, project_root=owner,
                judgments=after["judgments"], comparison=None if final else comparison,
                config_revision=config_revision, selected_files=selected, final=final, build_result=after["build"])
        if not final and self.file_identity(before_root, scope=scope, lake_args=lake_args) != comparison["identity"]:
            raise ValueError("accepted source changed during candidate verification")
        # Include the actual before-scores in the same sealed verification result.
        # The controller can retain this cache without promoting any worker claims.
        snapshot.update(scoring=after["scoring"], judgments=after["judgments"],
            comparison=deepcopy(comparison), comparison_measurements=deepcopy(comparison["measurements"]))
        snapshot["qualification"] = ("Build and score evidence refer to exact source snapshots. "
            "Executable scorer output is measured; existing-roster assessments remain agent_judged. "
            "Semantic preservation and metric validity remain primary review judgments.")
        return self._seal({key: value for key, value in snapshot.items() if key != "sha256"})

    async def verify_candidate_scored(self, root, **kwargs):
        return await self._verify_scored(root, **kwargs, final=False)

    async def verify_final_scored(self, root, **kwargs):
        return await self._verify_scored(root, **kwargs, final=True)

    def completion_report(self, state, snapshot=None, verdict=None):
        """Pure validator/report constructor; never reads files or starts tools."""
        review = state.get("review", {})
        snapshot = snapshot or review.get("snapshot") or {}
        verdict = verdict or review.get("verdict") or {}
        accepted = state.get("phase") == "complete"
        baseline, metric = state.get("baseline", {}), state.get("metric", {})
        if accepted:
            if state.get("baseline_sealed") is not True:
                raise ValueError("accepted Optimize requires a sealed original baseline")
            if not self._valid(baseline) or not self._valid(metric) or not self._valid(snapshot) or not snapshot.get("passed") or not snapshot.get("final"):
                raise ValueError("accepted Optimize requires intact final evidence and baseline")
            identity, build, audit, patch = (snapshot.get(key, {}) for key in ("source_identity", "build", "hole_audit", "patch"))
            active_tasks = [row for row in state.get("tasks", {}).values() if row.get("status") != "grouped"]
            if any(row.get("status") not in {"complete", "no_improvement"} for row in active_tasks):
                raise ValueError("accepted Optimize requires resolved active tasks")
            subjects = {subject for row in active_tasks for subject in row.get("chunk_ids", [])}
            original, current = baseline.get("measurements", {}), snapshot.get("measurements", {})
            if (set(original) != subjects or set(current) != subjects
                    or any(original[subject].get("subject") != subject or current[subject].get("subject") != subject for subject in subjects)):
                raise ValueError("accepted Optimize requires scores for every selected task subject")
            expected_files = {name for row in active_tasks for name in row.get("files", [])}
            expected_files = {name for name in expected_files if name.endswith(".lean") and name != "lakefile.lean"}
            if (not self._valid(identity) or identity.get("main_sha") != snapshot.get("main_sha")
                    or snapshot.get("main_sha") != state.get("main_sha")
                    or identity.get("scope") != state.get("scope") or snapshot.get("scope") != state.get("scope")
                    or snapshot.get("baseline_sha256") != baseline.get("sha256")
                    or snapshot.get("metric_sha256") != metric.get("sha256") or baseline.get("metric") != metric
                    or snapshot.get("config_revision") != state.get("config", {}).get("revision", 0)
                    or not build.get("passed") or not build.get("completed") or not build.get("source_stable")
                    or build.get("source_identity") != identity or build.get("errors")
                    or set(snapshot.get("selected_files", [])) != expected_files or set(build.get("selected_files", [])) != expected_files
                    or set(build.get("selected_modules", {})) != expected_files or build.get("unchecked_files")
                    or build.get("commands") != self.scope_build_commands(state.get("scope"), identity.get("lake_args", []), modules=build.get("selected_modules", {}).values())
                    or not build.get("builds") or any(not row.get("passed") or row.get("returncode") != 0 or row.get("source_sha256") != identity["sha256"] for row in build["builds"])
                    or not audit.get("passed") or audit.get("issues") or not patch.get("passed")
                    or patch.get("current_file_map_sha256") != self.digest(identity.get("files")) or snapshot.get("issues")):
                raise ValueError("accepted Optimize lacks current full-build, scope, audit or patch evidence")
            comparisons, issues = self._comparisons(baseline, snapshot.get("measurements", {}), metric, identity,
                                              {k: v.get("judgment") for k, v in snapshot.get("comparisons", {}).items()})
            if issues or comparisons != snapshot.get("comparisons") or not any(row["improved"] for row in comparisons.values()) or any(row["regressed"] for row in comparisons.values()):
                raise ValueError("accepted Optimize requires comparable current improvement evidence")
            if "secondary_limits" in metric:
                secondary = self._secondary_report(baseline, snapshot, metric["secondary_limits"])
                if not secondary["passed"] or secondary != snapshot.get("secondary"):
                    raise ValueError("accepted Optimize requires current evidence for all secondary limits")
            if metric.get("builtin") == "completion" and (audit.get("holes_remaining") or any(row["raw_value"] != 0 for row in snapshot["measurements"].values())):
                raise ValueError("accepted completion metric has unresolved errors/holes")
            if (verdict.get("verdict") != "approved" or not review.get("reviewer")
                    or review.get("reviewer") != state.get("config", {}).get("primary")
                    or verdict.get("author") != review["reviewer"]
                    or verdict.get("snapshot_id") != snapshot.get("snapshot_id")
                    or verdict.get("snapshot_sha256") != snapshot.get("sha256")
                    or verdict.get("reopen_tasks") or verdict.get("reopen_task_ids")):
                raise ValueError("accepted Optimize requires configured-primary verdict on identical snapshot")
        status = "accepted" if accepted else {"exhausted": "exhausted", "stopped": "stopped", "blocked": "blocked", "no_improvement": "no_improvement_found"}.get(state.get("phase"), "incomplete")
        return {"schema_version": 1, "pipeline": "optimize", "run_id": state.get("run_id"), "phase": state.get("phase"), "status": status,
                "project_changes": {"baseline_sha256": baseline.get("sha256"), "main_sha": state.get("main_sha"),
                                    "scope": deepcopy(state.get("scope")), "metric": deepcopy(metric),
                                    "baseline_measurements": deepcopy(baseline.get("measurements", {})),
                                    "current_measurements": deepcopy(snapshot.get("measurements", state.get("measurements", {}))),
                                    "comparisons": deepcopy(snapshot.get("comparisons", {})),
                                    **({"secondary": deepcopy(snapshot.get("secondary"))} if "secondary_limits" in metric else {}),
                                    "build": deepcopy(snapshot.get("build", {})), "hole_audit": deepcopy(snapshot.get("hole_audit", {})),
                                    "patch": deepcopy(snapshot.get("patch", {})), "review": deepcopy(verdict),
                                    "not_checked": ["semantic equivalence by an independent prover", "global metric optimality", "additional executable tests unless explicitly recorded"]},
                "workflow_changes": deepcopy(state.get("workflow_changes", [])), "rounds": deepcopy(state.get("rounds", {})),
                "snapshot_id": snapshot.get("snapshot_id"), "snapshot_sha256": snapshot.get("sha256"),
                "qualification": "Compilation is machine evidence; primary review judges meaning and agent-scored metrics. No improvement found is not global optimality."}

    def persist_report(self, paths, state, snapshot=None, verdict=None, *, accepted=None):
        """Check the Optimize report status before the write."""
        report = self.completion_report(state, snapshot, verdict)
        if accepted is True and report["status"] != "accepted":
            raise ValueError("cannot persist an accepted report for incomplete Optimize")
        return _workflow_core.store_report(paths, report, "optimize")


optimize_verification = Verification()


class ScoringError(ValueError):
    """A score could not be established; this is not no_improvement."""


class ExecutableEvaluator:
    """Explicit frozen helper, owned by the normal Optimize checked-job path."""

    def __init__(self, metric, *, run_checked, project_root):
        self.metric = deepcopy(metric)
        self.run_checked = run_checked
        self.project_root = Path(project_root).resolve()

    async def __call__(self, request):
        config = self.metric["evaluator"]
        root = Path(request["root"]).resolve()
        optimize_scoring._stable(root, self.metric, request["source_identity"])
        directory = root / ".unity" / "metrics"
        helper = directory / config["helper"]
        if (not helper.is_file() or not helper.resolve().is_relative_to(directory.resolve())
                or hashlib.sha256(helper.read_bytes()).hexdigest()
                != self.metric["helpers"][config["helper"]]["sha256"]):
            raise optimize_scoring.ScoringError("configured scorer helper changed")
        command = [sys.executable, str(helper)] if config.get("interpreter") == "python" else [str(helper)]
        if config.get("interpreter", "executable") == "executable" and not os.access(helper, os.X_OK):
            raise optimize_scoring.ScoringError("configured scorer helper is not executable")
        folder = self.project_root / ".unity" / "artifacts"
        input_record = optimize_scoring.artifacts.store_text(folder, optimize_scoring._json(request), kind="optimize_score_request", producer="Unity")
        command += ["--request-file", str(folder / "blobs" / input_record["sha256"])]
        output_bytes = 0

        def bounded_output(_stream, text):
            nonlocal output_bytes
            output_bytes += len(text.encode("utf-8"))
            if output_bytes > optimize_scoring.MAX_RESPONSE_BYTES:
                raise optimize_scoring.ScoringError("scorer output exceeds the protocol size limit")

        pending = self.run_checked(optimize_scoring.jobs.run, self.project_root, command, cwd=root,
                                   owner="Unity", task_id="scoring", on_output=bounded_output)
        timeout = config.get("timeout_seconds")
        if timeout is None:
            result = await pending
        else:
            job = asyncio.ensure_future(pending)
            try:
                done, _ = await asyncio.wait({job}, timeout=timeout)
                if not done:
                    job.cancel()
                    try:
                        await job
                    except (asyncio.CancelledError, optimize_scoring.jobs.JobCancelled):
                        pass
                    # Checked-job cleanup can report JobCancelled instead of
                    # CancelledError. The configured deadline is still the cause.
                    raise optimize_scoring.ScoringError("configured scorer deadline exceeded")
                result = await job
            except asyncio.CancelledError:
                job.cancel()
                try:
                    await asyncio.shield(job)
                except (asyncio.CancelledError, optimize_scoring.jobs.JobCancelled):
                    pass
                raise
        # Check fixture/custom job runners as well as the streaming production path.
        if len((result.stdout + result.stderr).encode("utf-8")) > optimize_scoring.MAX_RESPONSE_BYTES:
            raise optimize_scoring.ScoringError("scorer output exceeds the protocol size limit")
        output_record = optimize_scoring.artifacts.store_text(folder, optimize_scoring._json({"stdout": result.stdout, "stderr": result.stderr,
            "returncode": result.returncode}), kind="optimize_score_execution", producer="Unity",
            metadata={"request_sha256": input_record["sha256"], "helper_sha256": self.metric["helpers"][config["helper"]]["sha256"]})
        if result.returncode:
            raise optimize_scoring.ScoringError("configured scorer failed; evidence " + output_record["artifact_id"])
        try:
            response = json.loads(result.stdout)
        except (TypeError, ValueError) as exc:
            raise optimize_scoring.ScoringError("configured scorer returned invalid JSON; evidence " + output_record["artifact_id"]) from exc
        if not isinstance(response, dict) or response.get("protocol") != optimize_scoring.PROTOCOL:
            raise optimize_scoring.ScoringError("configured scorer returned an unsupported protocol")
        response = deepcopy(response)
        response["execution_evidence"] = output_record
        return response


class Scoring:
    """Measure one fixed source revision for Optimize. Identify scores from agent reviews separately."""

    artifacts = artifacts
    jobs = optimize_workspace
    metrics = optimize_metrics
    ScoringError = ScoringError
    ExecutableEvaluator = ExecutableEvaluator
    PROTOCOL = "unity-optimize-score-v1"
    MAX_RESPONSE_BYTES = 2 * 1024 * 1024

    def _json(self, value):
        try:
            return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ScoringError("scorer response is not finite JSON") from exc

    def _subjects(self, subjects):
        result = list(subjects)
        if (not result or any(not isinstance(subject, str) or not subject for subject in result)
                or len(set(result)) != len(result)):
            raise ScoringError("scoring needs distinct nonempty subjects")
        return sorted(result)

    def _stable(self, root, metric, identity):
        file_identity = optimize_verification.file_identity
        if (file_identity(root, scope=identity.get("scope"), lake_args=identity.get("lake_args", ())) != identity
                or self.metrics.load_metric(root, metric["name"]) != metric):
            raise ScoringError("source or metric changed during scoring")

    def executable_evaluator(self, metric, *, run_checked, project_root):
        """Return the explicitly configured evaluator, or None for metric prose."""
        if "evaluator" not in metric:
            return None
        if not self.metrics._valid(metric) or metric["evaluator"].get("protocol") != self.PROTOCOL:
            raise ScoringError("unsupported configured scorer")
        return ExecutableEvaluator(metric, run_checked=run_checked, project_root=project_root)

    async def score_snapshot(self, root, *, metric, subjects, source_identity, build_result,
                             original_methods, evaluator, comparison_records=None,
                             project_root=None):
        """Score after build and seal bindings here, never from worker claims.

    evaluator receives one immutable-by-copy request. It returns raw records;
    source hashes, provenance and artifact bindings are assigned by this owner.
    """
        root = Path(root).resolve()
        owner = Path(project_root or root).resolve()
        subjects = self._subjects(subjects)
        if not self.metrics._valid(metric) or not self.metrics._valid(source_identity):
            raise ScoringError("scoring needs an intact metric and source identity")
        if (not build_result.get("source_stable") or build_result.get("source_identity") != source_identity):
            raise ScoringError("scoring needs build evidence for this exact source")
        if not callable(evaluator):
            raise ScoringError("no evaluator is available for this metric")
        methods = deepcopy(original_methods or {})
        if set(methods) - set(subjects):
            raise ScoringError("scoring methods contain an unrequested subject")
        self._stable(root, metric, source_identity)
        request = {"protocol": self.PROTOCOL, "root": str(root), "subjects": subjects,
            "metric": deepcopy(metric), "source_identity": deepcopy(source_identity),
            "build_result": deepcopy(build_result), "original_methods": methods,
            "comparison_records": deepcopy(comparison_records or {})}
        response = await evaluator(deepcopy(request))
        self._stable(root, metric, source_identity)
        encoded = self._json(response)
        if len(encoded.encode("utf-8")) > self.MAX_RESPONSE_BYTES:
            raise ScoringError("scorer response exceeds the protocol size limit")
        if not isinstance(response, dict) or not isinstance(response.get("measurements"), dict):
            raise ScoringError("scorer measurements must be an object")
        if set(response["measurements"]) != set(subjects):
            raise ScoringError("scorer response does not cover the requested subjects")
        rows = response["measurements"]
        judgments = response.get("judgments", {})
        if not isinstance(judgments, dict) or set(judgments) - set(subjects):
            raise ScoringError("scorer judgments contain an unrequested subject")
        for judgment in judgments.values():
            if (not isinstance(judgment, dict) or not isinstance(judgment.get("improved"), bool)
                    or not judgment.get("reason")
                    or ("regressed" in judgment and not isinstance(judgment["regressed"], bool))):
                raise ScoringError("scorer comparison judgment is invalid")
        kind = "measured" if isinstance(evaluator, ExecutableEvaluator) else "agent_judged"
        evidence = self.artifacts.store_text(owner / ".unity" / "artifacts", encoded,
            kind="optimize_score_response", producer="Unity", metadata={
                "source_sha256": source_identity["sha256"], "metric_sha256": metric["sha256"],
                "evidence_kind": kind})
        measurements = {}
        for subject in subjects:
            row = rows[subject]
            if not isinstance(row, dict) or not row.get("evidence"):
                raise ScoringError("scorer record needs described evidence")
            method = row.get("method")
            if subject in methods and method != methods[subject]:
                raise ScoringError("scorer changed the original measurement method")
            # Store full evaluator output once, not once per task/state copy.
            bound_evidence = {"artifact": evidence, "subject": subject}
            if kind == "measured":
                bound_evidence["verifier_owned_execution"] = True
            if isinstance(row["evidence"], dict) and row["evidence"].get("zero_denominator") is True:
                bound_evidence["zero_denominator"] = True
            try:
                measurements[subject] = self.metrics.record_measurement(metric, subject=subject,
                    raw_value=self.metrics.parse_score_value(metric, row["raw_value"]),
                    source_identity=source_identity, method=method,
                    evidence=bound_evidence, evidence_kind=kind, units=row.get("units"))
            except (KeyError, TypeError, ValueError) as exc:
                raise ScoringError("scorer returned an invalid measurement record") from exc
        self._stable(root, metric, source_identity)
        return self.metrics._sealed({"schema_version": 1, "source_identity": deepcopy(source_identity),
            "metric_sha256": metric["sha256"], "measurements": measurements,
            "judgments": deepcopy(judgments), "evidence": evidence, "evaluator_kind": kind})


optimize_scoring = Scoring()


class Worktree:
    """Prepare worktrees and set the worker access rules for Optimize."""

    _shared = _shared
    main_commit = staticmethod(_shared.main_commit)
    symlink_lake_cache = staticmethod(_shared.symlink_lake_cache)

    def link_runtime_state(self, worktree_path: Path, project_path: Path) -> None:
        """Private service configuration with only exact shared runtime children.

    Copy configuration so worker-specific MCP settings cannot overwrite the
    source project's settings. Source files and candidate build artifacts stay
    private; forum/artifact/job records and stop requests remain run-wide.
    """
        project_path = Path(project_path).resolve()
        source = project_path / ".unity"
        target = Path(worktree_path) / ".unity"
        if not source.is_dir():
            raise ValueError("Optimize needs an initialized project")
        if target.is_symlink():
            raise ValueError("Optimize requires private worktree service configuration")
        self._shared.ensure_git_excludes(worktree_path, (".unity",))
        marker = target / "optimize-worktree.json"
        binding = {"schema": "optimize-worktree-v1", "project_root": str(project_path)}
        if target.exists():
            if not marker.is_file() or json.loads(marker.read_text()) != binding:
                raise ValueError("existing Optimize runtime binding must be recovered, not overwritten")
            return
        target.mkdir()
        for name in ("forum", "artifacts", "logs", "jobs", "tmp"):
            shared = source / name
            shared.mkdir(parents=True, exist_ok=True)
            (target / name).symlink_to(shared.resolve(), target_is_directory=True)
        (target / "stop-requested").symlink_to(source / "stop-requested")
        for name in ("agents.yaml", "config.yaml", ".env", "UNITY.md"):
            entry = source / name
            if entry.is_file():
                shutil.copy2(entry, target / name)
        if (source / "metrics").is_dir():
            shutil.copytree(source / "metrics", target / "metrics")
        marker.write_text(json.dumps(binding, sort_keys=True) + "\n")

    def _name(self, name: str) -> str:
        return "optimize-" + name

    def agent_branch(self, name: str) -> str:
        return self._shared.agent_branch(self._name(name))

    def agent_worktree(self, project_path: Path, name: str) -> Path:
        return self._shared.agent_worktree(project_path, self._name(name))

    def create_worktree(self, name: str, project_path: Path) -> Path:
        return self._shared.create_worktree(self._name(name), project_path, preserve_existing=True,
                                      runtime_linker=self.link_runtime_state)

    def verify_candidate_commit(self, project_path, name, commit_sha, *, allow_unchanged=False):
        return self._shared.verify_candidate_commit(
            project_path, self._name(name), commit_sha, allow_unchanged=allow_unchanged)

    def force_sync_from_main(self, project_path, name):
        # The controller creates a fresh candidate view instead of resetting a
        # potentially valuable competing strategy. Never discard a prior attempt.
        raise ValueError("Optimize retains attempt worktrees; create a fresh view to sync")

    def cleanup_worktree(self, name, worktree_path, project_path):
        """Keep completed/partial private work available for inspection and continuation."""
        if Path(worktree_path) != self.agent_worktree(project_path, name):
            raise ValueError("not an Optimize-owned worktree")

    def role_view(self, project_path: Path, role: str) -> Path:
        """Give planning/review a fresh checkout, not write access to the user's source tree.

    The caller supplies trusted roles. Native backend restrictions and final
    context validation remain required; a worktree alone is not a security sandbox.
    """
        if role not in {"architect", "preparation", "exploration", "chunking", "optimizing", "critic", "retrospective"}:
            raise ValueError("unknown Optimize view role")
        tree = self.create_worktree("view-" + role + "-" + uuid.uuid4().hex[:12], project_path)
        if role != "architect":
            self.symlink_lake_cache(tree, project_path)
        return tree

    def retrospective_library_root(self) -> Path:
        """Only the established Unity library, created by the controller, is writable."""
        from .library import library_dir
        path = library_dir().resolve(strict=True)
        if not path.is_dir():
            raise ValueError("Optimize retrospective library is not an existing directory")
        return path

    def claude_worktree_options(self, cwd: Path, writable_roots: tuple[Path, ...], *, read_only=False,
                               retrospective=False) -> dict:
        """Return SDK options without changing user settings or launching a model."""
        from claude_agent_sdk import HookMatcher

        source_root = cwd.resolve()
        shared = tuple(dict.fromkeys(path.resolve() for path in writable_roots))
        if any(path != source_root and source_root.is_relative_to(path) for path in shared):
            raise ValueError("Claude worktree access cannot include an ancestor of its source tree")
        if read_only:
            # A read-only Claude turn starts outside source. Do not re-grant the
            # source (or real cache children) through the sandbox's writable binds.
            # Resolve first: shared runtime symlinks outside source keep their grants.
            shared = tuple(path for path in shared if not path.is_relative_to(source_root))
        library = self.retrospective_library_root() if retrospective else None
        if library is not None and library not in shared:
            raise ValueError("Optimize retrospective library was not granted by the controller")

        async def restrict_tool(data, tool_use_id, context):
            name = data.get("tool_name", "")
            arguments = data.get("tool_input") or {}
            reason = ""
            if name in {"Write", "Edit", "MultiEdit", "NotebookEdit"}:
                if read_only:
                    return {"hookSpecificOutput": {
                        "hookEventName": "PreToolUse", "permissionDecision": "deny",
                        "permissionDecisionReason": "Final Optimize review is read-only; request a checked candidate repair.",
                    }}
                value = arguments.get("notebook_path" if name == "NotebookEdit" else "file_path")
                try:
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError("missing file path")
                    path = Path(value).expanduser()
                    if not path.is_absolute():
                        path = Path(data.get("cwd") or source_root) / path
                    resolved = path.resolve()
                    if not resolved.is_relative_to(source_root) and not (
                            library is not None and resolved.is_relative_to(library)):
                        reason = f"Edit only your private worktree: {source_root}. Use Unity MCP for shared state."
                except (OSError, ValueError, RuntimeError):
                    reason = "Cannot resolve this write safely; provide a path inside your private worktree."
            elif name == "Bash" and arguments.get("dangerouslyDisableSandbox"):
                reason = "Optimize shell commands must stay inside the native sandbox."
            elif name in {"ExitPlanMode", "EnterWorktree", "ExitWorktree"}:
                reason = "Unity manages permissions and worktrees; continue in your assigned worktree."
            else:
                return {}
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny" if reason else "allow",
                **({"permissionDecisionReason": reason} if reason else {}),
            }}

        return {
            "permission_mode": "dontAsk",
            "allowed_tools": [
                "Bash", "Read", "Glob", "Grep", "WebFetch", "WebSearch", "Agent", "Task", "TodoWrite",
                "mcp__unity-forum__*", "mcp__lean-lsp__*", "mcp__axle__*", "mcp__aristotle__*",
            ],
            # SDK 0.1.59 omits --setting-sources when setting_sources=[]. Pass the
            # empty CLI value explicitly so inherited settings cannot widen writes.
            "extra_args": {"setting-sources": ""},
            "settings": json.dumps({"sandbox": {
                "enabled": True,
                "failIfUnavailable": True,
                "autoAllowBashIfSandboxed": True,
                "allowUnsandboxedCommands": False,
                "excludedCommands": [],
                "filesystem": {"allowWrite": [str(path) for path in shared],
                               **({"denyWrite": [str(source_root)]} if read_only else {})},
                # Claude 2.1.105 rejects '*'. Keep package downloads available;
                # other research URLs use WebFetch, and MCP networking is separate.
                "network": {"allowedDomains": [
                    "github.com", "*.github.com", "*.githubusercontent.com",
                    "pypi.org", "files.pythonhosted.org", "releases.lean-lang.org",
                    "lakecache.blob.core.windows.net", "mathlib4.lean-cache.cloud", "cache.mathlib.org",
                ]},
            }}),
            "hooks": {"PreToolUse": [HookMatcher(
                matcher="^(Write|Edit|MultiEdit|NotebookEdit|Bash|ExitPlanMode|EnterWorktree|ExitWorktree)$",
                hooks=[restrict_tool],
            )]},
        }


optimize_worktree = Worktree()


class Controller:
    """Assign tasks and check each proposed change against the metric."""

    def __init__(self, paths, roster, *, max_attempts=math.inf):
        self.paths, self.roster, self.max_attempts = paths, roster, max_attempts
        self.writers = roster.agents
        self.workers = {}
        self.build_cancel = Event()
        self.measurement_cache = None

    def state(self):
        return optimize_workflow.tasks.load(self.paths.forum)

    async def checked_job(self, function, *args, **kwargs):
        """Run a Optimize job and check for stop requests."""
        return await _workflow_core.checked_job(
            self, optimize_workflow.jobs, lambda: optimize_workflow.stopped(self.paths), function, args, kwargs,
        )

    def _candidate_check(self, task_id):
        """Measure the build and verification jobs separately from the scoring agent."""
        async def check(function, *args, **kwargs):
            with schedule.measure(task_id):
                return await self.checked_job(function, *args, **kwargs)
        return check

    async def worker(self, agent, task_id: 'str | None', tree, profile, interrupt, instruction="",
                     *, phase_dispatch_id: 'str | None' = None, score_request_id: 'str | None' = None):
        state = self.state()
        if task_id and task_id not in state["tasks"]:
            raise ValueError("Cannot dispatch an unknown Optimize task: " + task_id)
        if task_id and profile != "optimizing":
            raise ValueError("Only optimization task turns can carry a task binding")
        prompts = Path(__file__).with_name("prompts")
        system = (prompts / "optimize" / (profile.upper() + ".md")).read_text()
        system += "\n\n" + (prompts / "OPTIMIZE_TOOLS.md").read_text()
        if self.paths.unity_md.exists():
            system += "\n\nProject instructions:\n" + self.paths.unity_md.read_text()
        system += f"\nYou are {agent.name}. Primary: {self.roster.primary.name}. Team: "
        system += ", ".join(a.name for a in self.roster.agents)
        env = optimize_workflow.runtime_env(self.paths, agent.name, task_id, profile, tree, state,
                          phase_dispatch_id=phase_dispatch_id, score_request_id=score_request_id)
        if profile == "critic" or score_request_id:
            system += ("\nThis source assessment is read-only: use native or inline tool arguments; "
                       "do not create planning scratch files.")
        else:
            system += ("\nAdministrative scratch directory (UNITY_OPTIMIZE_SCRATCH): "
                       + env["UNITY_OPTIMIZE_SCRATCH"]
                       + ". Put inventory exports, plan drafts and tool-argument JSON there, "
                       "not in .unity-tmp/ or source-root files. Source/proof edits still follow "
                       "the assigned phase's permissions.")
        if not instruction:
            if task_id:
                instruction = (f"Work on task {task_id}; read optimize_brief and optimize_task. "
                    "Use the forum, record evidence and submit a candidate or a concrete no-improvement/blocker result.")
                _, problems = self._candidate_evidence(state)
                history = problems.get(task_id, [])
                failure = history[-1] if history else ""
                kind = schedule.failure_kind(failure)
                hint = schedule.advice(failure, task_id=task_id,
                    repeats=sum(schedule.failure_kind(item) == kind for item in history),
                    parallel=any(row.get("task_id") == task_id and name != agent.name
                                 for name, row in self.workers.items()))
                if hint:
                    instruction += " " + hint
            else:
                instruction = (f"This is a {profile} phase turn, not an assigned optimization task. "
                    "Read optimize_brief and follow this phase's instructions. "
                    "Use task_id='' for phase findings, questions and obstacles.")
                if profile in {"architect", "exploration", "chunking"}:
                    instruction += (" Record report_phase_result with evidence before finishing; "
                        "report blocked if the required phase work could not be completed.")
        return await optimize_workflow.spawn(agent, system, instruction,
            tree, optimize_workflow.mcp_servers(self.paths, profile), own_process_group=True,
            interrupt_event=interrupt, mcp_profile="optimize",
            env_overrides=env,
            log_context={"command": "optimize", "run_id": state["run_id"], "phase": profile,
                         "task_id": task_id or "", "phase_dispatch_id": phase_dispatch_id,
                         "score_request_id": score_request_id, "role": profile})

    def evaluator(self):
        """Use only the metric's explicit helper, otherwise the existing roster."""
        return (optimize_workflow.scoring.executable_evaluator(self.state()["metric"], run_checked=self.checked_job,
                                            project_root=self.paths.project_root)
                or self.judge_snapshot)

    async def judge_snapshot(self, request):
        """A verifier-owned read-only turn, not another role or search round."""
        while True:
            await self.reap_workers()
            if optimize_workflow.stopped(self.paths):
                raise optimize_workflow.jobs.JobCancelled("Optimize stopped before scoring")
            agent = next((agent for agent in self.writers if agent.name not in self.workers), None)
            if agent is not None:
                break
            await asyncio.sleep(0.1)
        state = self.state()
        options = {"scope": state["scope"], "lake_args": state["config"].get("lake_args", [])}
        canonical = optimize_workflow.verification.file_identity(self.paths.project_root, **options)
        tree = optimize_workflow.task_worktree(self.paths, agent.name + "-score", "verification")
        # This is a new clean view, never a reset of a worker's retained attempt.
        optimize_workflow.git(tree, "checkout", "--detach", request["source_identity"]["main_sha"])
        identity = optimize_workflow.verification.file_identity(tree, **options)
        if identity != request["source_identity"]:
            raise ValueError("Scoring view does not match the requested source snapshot")
        evidence = optimize_workflow.artifacts.store_text(self.paths.artifacts, json.dumps(request, sort_keys=True),
                                        kind="optimize_score_request", producer="Unity")
        row = optimize_workflow.tasks.begin_scoring_request(self.paths.forum, author=agent.name, worktree=tree,
            source_identity=identity, subjects=request["subjects"],
            original_methods=request["original_methods"], metric_sha256=state["metric"]["sha256"],
            build_ref=evidence, comparison_records=request.get("comparison_records"))
        request_id = row["request_id"]
        interrupt = asyncio.Event()
        instruction = (
            "Verification scoring only. Read optimize_brief and its bound scoring request. "
            "Inspect the exact source in this read-only view. Report every requested subject with "
            "submit_score_report using the original method exactly when supplied. For the initial baseline, "
            "describe a reproducible method that follows the metric. Retain actual evidence and explain "
            "qualitative comparisons where requested. Do not edit source, claim strategies, submit candidates, "
            "select winners, or update baseline/current measurements. This assessment is agent_judged, "
            "not an independently executed metric. Request: " + request_id)
        worker = asyncio.create_task(self.worker(agent, None, tree, "optimizing", interrupt,
            instruction, score_request_id=request_id))
        status, reason = "interrupted", "Scoring turn did not finish"
        try:
            while not worker.done():
                if optimize_workflow.stopped(self.paths):
                    raise optimize_workflow.jobs.JobCancelled("Optimize stopped during scoring")
                await asyncio.wait({worker}, timeout=0.1)
            await worker
            if optimize_workflow.stopped(self.paths):
                raise optimize_workflow.jobs.JobCancelled("Optimize stopped during scoring")
            if (optimize_workflow.verification.file_identity(tree, **options) != identity
                    or optimize_workflow.verification.file_identity(self.paths.project_root, **options) != canonical
                    or optimize_workflow.metrics.load_metric(tree, state["metric"]["name"]) != state["metric"]):
                raise ValueError("Scoring turn changed its read-only source or metric")
            reports = self.state()["scoring_requests"][request_id]["reports"]
            if set(reports) != set(request["subjects"]):
                raise ValueError("Scoring turn ended without all requested subject reports")
            status, reason = "complete", "Requested source-bound reports collected"
            return {"measurements": reports,
                    "judgments": {subject: report["comparison_judgment"]
                                  for subject, report in reports.items() if report.get("comparison_judgment")}}
        except BaseException as exc:
            status = "interrupted" if isinstance(exc, asyncio.CancelledError) or optimize_workflow.stopped(self.paths) else "blocked"
            reason = type(exc).__name__ + ": " + str(exc)
            raise
        finally:
            await optimize_workflow.stop_worker(worker, interrupt)
            active_error = sys.exception()
            try:
                optimize_workflow.tasks.close_scoring_request(self.paths.forum, request_id, status, reason)
            except Exception as receipt_error:
                if active_error is None:
                    raise
                active_error.add_note("Optimize scoring receipt could not be closed: " + type(receipt_error).__name__)

    @staticmethod
    def latest_plan(state):
        proposals = list(state["plan_proposals"].values())
        if not proposals:
            raise ValueError("Chunking ended without a complete declaration plan")
        proposals = [row for row in proposals if row.get("status") == "proposed"] or proposals
        return max(proposals, key=lambda row: (row["at"], int(row["proposal_id"].removeprefix("plan-"))))

    def check_phase_result(self, profile, dispatch_id):
        """Check collective preparation output, not model prose or unanimity.

        These receipts do not replace setup/build, plan or metric validation.
        Other phase turns retain their existing selection/review checks.
        """
        if profile not in {"architect", "exploration", "chunking"}:
            return
        state = self.state()
        dispatch = state["phase_dispatches"][dispatch_id]
        allowed = {"complete", "skipped"} if profile == "architect" else {"complete"}
        if not any(row["status"] in allowed for row in dispatch["results"].values()):
            missing = [author for author in dispatch["authors"] if author not in dispatch["results"]]
            blockers = {author: row["summary"] for author, row in dispatch["results"].items()
                        if row["status"] == "blocked"}
            raise ValueError(f"{profile} has no completed phase result; "
                             f"missing results: {missing}; blockers: {blockers}")
        if profile == "chunking":
            proposal = self.latest_plan(state)
            optimize_workflow.tasks._validated_plan(state, list(proposal["tasks"].values()), proposal.get("exclusions"))

    async def dispatch_phase(self, profile, *, primary=False, instruction=""):
        optimize_workflow.phase(self.paths, profile)
        state = self.state()
        readonly = profile != "architect"
        def context(root):
            return (optimize_workflow.verification.file_identity(root, scope=state["scope"],
                        lake_args=state["config"].get("lake_args", [])),
                    optimize_workflow.metrics.load_metric(root, state["metric"]["name"]))
        original = context(self.paths.project_root) if readonly else None
        records = []
        views = {}
        agents = [self.roster.primary] if primary else self.writers
        dispatch = optimize_workflow.tasks.begin_phase_dispatch(self.paths.forum, profile, [agent.name for agent in agents])
        dispatch_id = dispatch["dispatch_id"]
        dispatch_status, dispatch_reason = "interrupted", "Phase dispatch did not finish"
        try:
            for agent in agents:
                tree = (optimize_workflow.worktree.role_view(self.paths.project_root, "architect") if profile == "architect"
                        else optimize_workflow.task_worktree(self.paths, agent.name + "-" + profile, profile))
                interrupt = asyncio.Event()
                if readonly:
                    views[str(tree)] = (agent.name, context(tree))
                task = asyncio.create_task(self.worker(agent, None, tree, profile, interrupt, instruction,
                                                       phase_dispatch_id=dispatch_id))
                records.append((task, interrupt, tree))
            while any(not task.done() for task, _, _ in records):
                for task, _, _ in records:
                    if task.done() and not task.cancelled() and isinstance(task.exception(), optimize_workflow.SpawnCleanupError):
                        raise task.exception()
                if optimize_workflow.stopped(self.paths):
                    return False
                await asyncio.sleep(0.1)
            results = await asyncio.gather(*(task for task, _, _ in records), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            if optimize_workflow.stopped(self.paths):
                return False
            if readonly:
                current = context(self.paths.project_root)
                if current != original:
                    raise ValueError(f"{profile} changed the read-only project snapshot "
                        f"(dispatch {dispatch_id}, canonical project): " + optimize_workflow._snapshot_changes(original, current))
                for _, _, tree in records:
                    author, before = views[str(tree)]
                    current = context(tree)
                    if current != before:
                        raise ValueError(f"{profile} changed its read-only source snapshot "
                            f"(dispatch {dispatch_id}, worker {author}, private worktree {tree}): "
                            + optimize_workflow._snapshot_changes(before, current))
            elif profile == "architect":
                outcome = self.state()["phase_dispatches"][dispatch_id]["results"].get(self.roster.primary.name, {})
                if outcome.get("status") == "skipped":
                    tree = records[0][2]
                    if (optimize_workflow.git(tree, "status", "--porcelain", "--untracked-files=no")
                            or optimize_workflow.git(tree, "diff", "--name-only", state["main_sha"], "HEAD")):
                        raise ValueError("Architect clean skip left dependency/source changes")
            self.check_phase_result(profile, dispatch_id)
            dispatch_status, dispatch_reason = "complete", "Dispatched turns closed; required phase output present"
            return records
        except BaseException as exc:
            dispatch_status = "interrupted" if isinstance(exc, asyncio.CancelledError) or optimize_workflow.stopped(self.paths) else "blocked"
            dispatch_reason = type(exc).__name__ + ": " + str(exc)
            raise
        finally:
            outcomes = await asyncio.gather(*(optimize_workflow.stop_worker(task, interrupt) for task, interrupt, _ in records),
                                            return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome
            # Never let receipt-writing failure mask an existing cleanup/runtime fault.
            active_error = sys.exception()
            try:
                optimize_workflow.tasks.close_phase_dispatch(self.paths.forum, dispatch_id, dispatch_status, dispatch_reason)
            except Exception as receipt_error:
                if active_error is None:
                    raise
                active_error.add_note("Optimize phase receipt could not be closed: " + type(receipt_error).__name__)

    async def prepare(self):
        state = self.state()
        if not state.get("architect_done"):
            records = await self.dispatch_phase("architect", primary=True)
            if not records:
                return False
            tree = records[0][2]
            before = state["main_sha"]
            changed = optimize_workflow.git(tree, "diff", "--name-only", before, "HEAD").splitlines()
            if optimize_workflow.git(tree, "status", "--porcelain", "--untracked-files=no"):
                raise ValueError("Architect left uncommitted setup changes; retained for recovery")
            if set(changed) - {"lakefile.lean", "lakefile.toml", "lake-manifest.json"}:
                raise ValueError("Architect changed more than dependency setup; nothing published")
            if changed:
                build = await self.checked_job(optimize_workflow.verification.build_scope, tree,
                    scope=state["scope"], project_root=self.paths.project_root)
                if not build["passed"]:
                    raise ValueError("Architect setup did not pass controller build; nothing published")
                after = optimize_workflow.git(tree, "rev-parse", "HEAD")
                optimize_workflow.write_json(self.paths.forum / "setup-integration.json", {"before": before, "after": after})
                optimize_workflow.git(self.paths.project_root, "merge", "--ff-only", after)
                with trial.publication():
                    self.recover_setup()
            with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                current["architect_done"] = True
                current["setup_changes"] = {"before": before, "after": optimize_workflow.git(self.paths.project_root, "rev-parse", "HEAD"),
                                            "files": changed, "optimization_improvement": False}
        state = self.state()
        if not state["baseline"]:
            layout = await self.checked_job(optimize_workflow.workspace.discover, self.paths.project_root,
                ["--layout-only"], lake_args=state["config"].get("lake_args", []))
            build_dir = Path(layout["build_dir"])
            if build_dir.is_absolute() or ".." in build_dir.parts or str(build_dir) == "." or build_dir.parts[0] in {".unity", ".git"}:
                raise ValueError("Lake build directory cannot overlap or escape the project root/runtime")
            with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                current["scope"]["build_dir"] = build_dir.as_posix()
                current["scope"]["files"] = [name for name in current["scope"]["files"]
                    if not Path(name).is_relative_to(build_dir)]
            state = self.state()
            baseline = await self.checked_job(optimize_workflow.verification.capture_baseline, self.paths.project_root,
                metric=state["metric"], scope=state["scope"], lake_args=state["config"].get("lake_args", []))
            optimize_workflow.tasks.set_baseline(self.paths.forum, baseline)
        if not self.state()["baseline_sealed"]:
            # One initial inventory is shared by exploration and planning. Resume
            # keeps existing IDs/proposals; sealed inventories are never replaced.
            state = self.state()
            if not state["files"]:
                inventory = optimize_workflow.tasks.scan_sources(self.paths.project_root, state["scope"]["files"])
                optimize_workflow.tasks.install_inventory(self.paths.forum, inventory)
        if not self.state().get("exploration_done"):
            if not await self.dispatch_phase("exploration"):
                return False
            with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                current["exploration_done"] = True
        if not self.state()["baseline_sealed"]:
            if not await self.dispatch_phase("chunking"):
                return False
            state = self.state()
            # Proposals are complete, controller-validated collaborative plans.
            # Later revisions replace earlier drafts; old prose/disagreements are
            # retained as discussion, not a permanent unanimity gate.
            final_plan = self.latest_plan(state)
            required = {cid for task in final_plan["tasks"].values() for cid in task["chunk_ids"]}
            optimize_workflow.tasks.accept_plan(self.paths.forum, final_plan["proposal_id"])
            baseline = await optimize_workflow.verification.complete_baseline_scored(state["baseline"], self.paths.project_root,
                subjects=sorted(required),
                original_methods={subject: row["method"] for subject, row in state.get("baseline_measurements", {}).items()
                                  if subject in required},
                evaluator=self.evaluator(), run_checked=self.checked_job,
                project_root=self.paths.project_root)
            optimize_workflow.tasks.install_verified_baseline_measurements(self.paths.forum, baseline["measurements"])
            optimize_workflow.tasks.seal_baseline(self.paths.forum)
            with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                current["measurements"] = deepcopy(current["baseline"]["measurements"])
        return True

    def recover_setup(self):
        path = self.paths.forum / "setup-integration.json"
        if not path.exists():
            return
        journal = json.loads(path.read_text())
        if journal.get("status") == "complete":
            return
        with trial.observe("recovery"):
            head = optimize_workflow.git(self.paths.project_root, "rev-parse", "HEAD")
            if head == journal["before"]:
                return
            if head != journal["after"]:
                raise ValueError("Unrecognized source change during Architect publication")
            with optimize_workflow.tasks.transaction(self.paths.forum) as state:
                state["main_sha"] = head
                state["architect_done"] = True
                state["setup_changes"] = {**journal, "optimization_improvement": False}
            optimize_workflow.write_json(path, {**journal, "status": "complete"})

    @staticmethod
    def _candidate_evidence(state):
        """Read checked results for this revision. Ignore stale scores and worker exits."""
        counts = defaultdict(lambda: {"verified": 0, "failed": 0, "authors": set()})
        problems = defaultdict(list)
        for row in sorted(state["candidates"].values(), key=lambda c: c.get("at") or ""):
            tid, check = row.get("task_id"), row.get("verification")
            if (tid not in state["tasks"] or row.get("task_revision") != state["tasks"][tid]["revision"]
                    or row.get("base_main_sha") != state["main_sha"]
                    or row.get("config_revision") != state["config"]["revision"]
                    or not isinstance(check, dict)):
                continue
            # check_candidate attaches the patch details after the verifier seals its report.
            report = {k: v for k, v in check.items() if k not in {"files", "diff_sha256", "commit_sha"}}
            if (not optimize_verification._valid(report)
                    or (report.get("task") or {}).get("task_id") != tid
                    or report.get("metric_sha256") != state["metric"].get("sha256")
                    or report.get("config_revision") != state["config"]["revision"]):
                continue
            if row.get("status") in {"checked", "selected"} and check.get("passed") is True:
                counts[tid]["verified"] += 1
                counts[tid]["authors"].add(row.get("author"))
            elif row.get("status") == "rejected" and check.get("passed") is False:
                build = check.get("build") or {}
                if build.get("source_stable") is not True:
                    continue
                errors = [d.get("message", "") for d in build.get("errors", ())
                          if d.get("path") in state["tasks"][tid]["files"]]
                issues = {d.get("kind") for d in check.get("issues", ())}
                metrics = issues & {"metric_regression", "no_improvement_found"}
                if errors or (metrics and issues == metrics):
                    failure = errors[0] if errors else sorted(metrics)[0]
                    if schedule.failure_kind(failure) == "provider":
                        continue
                    counts[tid]["failed"] += 1
                    problems[tid].append(failure)
        return counts, problems

    def launch_ready(self):
        if optimize_workflow.stopped(self.paths):
            return
        state = self.state()
        active = state["rounds"]["active"]
        if active is None:
            return
        ready = optimize_workflow.tasks.ready_tasks(state)
        frontier_limit = max(1, math.ceil(len(self.writers) / max(1, len(ready))))
        dispatched = {(r["author"], r["task_id"], r.get("task_revision", 0), r.get("base_main_sha")) for r in active["dispatched"]}
        evidence = None
        for agent in self.writers:
            if agent.name in self.workers:
                continue
            running = Counter(row["task_id"] for row in self.workers.values())
            eligible = [task["task_id"] for task in ready if running[task["task_id"]] < frontier_limit
                        and (agent.name, task["task_id"], task["revision"], state["main_sha"]) not in dispatched]
            if not eligible:
                continue
            if evidence is None:
                evidence, _ = self._candidate_evidence(state)
            # Prefer independent work to a duplicate of another writer's checked patch.
            covered = {tid: 1 for tid, result in evidence.items()
                       if result["verified"] and agent.name not in result["authors"]}
            ranked = schedule.rank(eligible, state["tasks"], active=running, evidence=evidence, tier=covered)
            for tid in ranked:
                tree = optimize_workflow.task_worktree(self.paths, agent.name, tid)
                optimize_workflow.tasks.record_dispatch(self.paths.forum, agent.name, tid)
                with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                    current["rounds"]["active"]["dispatched"][-1].update(
                        worktree=str(tree.resolve()), closed=False, config_revision=current["config"]["revision"])
                interrupt = asyncio.Event()
                worker = asyncio.create_task(self.worker(agent, tid, tree, "optimizing", interrupt))
                self.workers[agent.name] = {"task": worker, "interrupt": interrupt, "task_id": tid, "tree": tree}
                schedule.record(ranked, tid, agent.name)
                break

    async def reap_workers(self):
        for author, record in list(self.workers.items()):
            worker = record["task"]
            if not worker.done():
                continue
            error = None if worker.cancelled() else worker.exception()
            if isinstance(error, (optimize_workflow.SpawnCleanupError, _spawn_core.ProviderLimit)):
                raise error
            with optimize_workflow.tasks.transaction(self.paths.forum) as state:
                for row in state["assignments"].values():
                    if row["author"] == author and row["worktree"] == str(record["tree"]):
                        row["closed"] = True
                        if row["status"] == "running":
                            row.update(status="interrupted" if optimize_workflow.stopped(self.paths) else "ended",
                                       feedback=type(error).__name__ if error else "No submitted result")
                active = state["rounds"]["active"]
                if active:
                    for row in active["dispatched"]:
                        if row.get("worktree") == str(record["tree"]):
                            row["closed"] = True
                            row["interrupted"] = optimize_workflow.stopped(self.paths)
            self.workers.pop(author)

    async def drain(self):
        self.build_cancel.set()
        results = await asyncio.gather(*(optimize_workflow.stop_worker(r["task"], r["interrupt"]) for r in self.workers.values()),
                                       return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        await self.reap_workers()

    @staticmethod
    def _private_patch(candidate, task):
        """Read the submitted commit and confirm its original base and file scope."""
        tree, base = Path(candidate["worktree"]), candidate["base_main_sha"]
        if optimize_workflow.git(tree, "status", "--porcelain", "--untracked-files=all"):
            return None, {"passed": False, "reason": "Commit the exact candidate before submission"}
        head = optimize_workflow.git(tree, "rev-parse", "HEAD")
        if candidate.get("commit_sha") and candidate["commit_sha"] != head:
            return None, {"passed": False, "reason": "Submitted candidate commit changed"}
        if optimize_workflow.git(tree, "merge-base", head, base) != base:
            return None, {"passed": False, "reason": "Candidate does not descend from its bound integration base"}
        diff = optimize_workflow.git(tree, "diff", "--binary", "--full-index", "--no-ext-diff", base, head, raw=True)
        changed = optimize_workflow.git(tree, "diff", "--name-only", "--no-renames", base, head).splitlines()
        if not changed or set(changed) - set(task["files"]):
            return None, {"passed": False, "reason": "Candidate is empty or changes unassigned files"}
        return diff, {"commit_sha": head, "files": changed, "diff_sha256": hashlib.sha256(diff.encode()).hexdigest()}

    async def check_candidate(self, candidate):
        state = self.state()
        tree, root = Path(candidate["worktree"]), self.paths.project_root
        task = state["tasks"][candidate["task_id"]]
        if candidate["base_main_sha"] != state["main_sha"] or candidate["task_revision"] != task["revision"]:
            return {"passed": False, "reason": "Stale integration base; keep patch and remeasure on current source", "stale": True}
        diff, evidence = self._private_patch(candidate, task)
        if not diff:
            return evidence
        result = await optimize_workflow.verification.verify_candidate_scored(tree, before_root=root,
            baseline=state["baseline"], metric=state["metric"],
            scope=state["scope"], task=task, evaluator=self.evaluator(), run_checked=self._candidate_check(task["task_id"]),
            before_cache=None if candidate.get("replay_of") and not candidate.get("verification") else self.measurement_cache or state["baseline"],
            after_cache=candidate.get("verification"),
            project_root=root, lake_args=state["config"].get("lake_args", []),
            config_revision=state["config"]["revision"])
        return {**result, **evidence}

    def _apply_patch(self, task_id, diff):
        """Apply a patch in a new controller worktree. Never reset the worker's checkout."""
        tree = optimize_workflow.task_worktree(self.paths, "integration", task_id)
        if optimize_workflow.git(tree, "apply", "--3way", "--index", "-", input=diff, check=False).returncode:
            return None
        optimize_workflow.git(tree, "-c", "user.name=Unity", "-c", "user.email=unity@localhost", "commit", "-m",
                              "UNITY: merge chunk " + task_id)
        return tree

    def _replay(self, state, old):
        """Retry one independent patch. Keep all earlier scores and decisions on the original record."""
        if not optimize_workflow.tasks._can_replay(state, old):
            return None
        root, head = self.paths.project_root, state["main_sha"]
        task = state["tasks"][old["task_id"]]
        if (optimize_workflow.git(root, "rev-parse", "HEAD") != head
                or optimize_workflow.git(root, "status", "--porcelain", "--untracked-files=no")):
            raise ValueError("Project changed outside Optimize integration; no reset performed")
        if not Path(old["worktree"]).is_dir():
            return None
        diff, source = self._private_patch(old, task)
        commit = (old["commit_sha"] if old.get("replay_of") else
                  state["assignments"][old["assignment_id"]].get("submitted_sha"))
        if (not diff or commit != source["commit_sha"] or old.get("diff_sha256", source["diff_sha256"]) != source["diff_sha256"]
                or optimize_workflow.git(root, "merge-base", head, old["base_main_sha"]) != old["base_main_sha"]):
            return None
        tree = self._apply_patch(task["task_id"], diff)
        if not tree:
            return None
        proposal = {k: old[k] for k in ("author", "assignment_id", "strategy_id", "task_id", "task_revision",
                                          "config_revision", "notes")}
        proposal.update(base_main_sha=head, worktree=str(tree), commit_sha=optimize_workflow.git(tree, "rev-parse", "HEAD"),
                        replay_of=old["candidate_id"], at=optimize_workflow.tasks.now(), measurements={},
                        endorsements=[], objections=[])
        if self._private_patch(proposal, task)[0] == diff:
            return proposal

    async def check_submissions(self):
        for candidate in self.state()["candidates"].values():
            replay = candidate.get("replay")
            if candidate["status"] != "submitted" and not replay:
                continue
            owner = self.workers.get(candidate["author"])
            if owner and str(owner["tree"]) == candidate["worktree"]:
                # A worker may submit before finishing; never check mutable source.
                continue
            proposal = self._replay(self.state(), candidate) if replay else candidate
            result = await self.check_candidate(proposal) if proposal else {}
            if result.get("comparison"):
                self.measurement_cache = result["comparison"]
            with optimize_workflow.tasks.transaction(self.paths.forum) as state:
                row = state["candidates"][candidate["candidate_id"]]
                if replay:
                    if row.get("replay") != replay:
                        continue
                    valid = proposal and optimize_workflow.tasks._can_replay(state, row)
                    row.pop("replay")
                    row["status"] = "stale"
                    if not valid:
                        continue
                    cid = "candidate-" + str(len(state["candidates"]) + 1)
                    row["replayed_as"] = proposal["candidate_id"] = cid
                    row = state["candidates"][cid] = proposal
                    optimize_workflow.tasks._event(state, "candidate_replayed", "controller",
                        candidate_id=cid, replay_of=candidate["candidate_id"], task_id=row["task_id"])
                row.update(status="checked" if result["passed"] else "stale" if result.get("stale") else "rejected",
                           verification=result)
                if "measurements" in result:
                    row["measurements"] = deepcopy(result["measurements"])
                    row["judgments"] = deepcopy(result.get("judgments", {}))
                # Current-source scores are a cache of verifier evidence, never a
                # prerequisite that writers must repair before submission.
                if result.get("comparison", {}).get("identity", {}).get("main_sha") == state["main_sha"]:
                    state["measurements"].update(deepcopy(result.get("comparison_measurements", {})))
                for field in ("commit_sha", "files", "diff_sha256"):
                    if field in result: row[field] = result[field]

    async def integrate_selected(self, candidate):
        with optimize_workflow.merge_lock(self.paths):
            state = self.state()
            root = self.paths.project_root
            before = optimize_workflow.git(root, "rev-parse", "HEAD")
            if before != state["main_sha"] or optimize_workflow.git(root, "status", "--porcelain", "--untracked-files=no"):
                raise ValueError("Project changed outside Optimize integration; no reset performed")
            if (candidate["status"] != "selected" or candidate["selection"]["author"] != self.roster.primary.name
                    or candidate["base_main_sha"] != before):
                return False
            result = await self.check_candidate(candidate)
            if not result["passed"] or result.get("diff_sha256") != candidate.get("diff_sha256"):
                with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                    current["candidates"][candidate["candidate_id"]].update(status="rejected", verification=result)
                return False
            diff = optimize_workflow.git(root, "diff", "--binary", "--full-index", "--no-ext-diff", before, candidate["commit_sha"], raw=True)
            tree = self._apply_patch(candidate["task_id"], diff)
            if not tree:
                with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                    current["candidates"][candidate["candidate_id"]].update(status="conflict", feedback="Retained patch conflicts with current source")
                return False
            checked = await optimize_workflow.verification.verify_candidate_scored(tree, before_root=root,
                baseline=state["baseline"], metric=state["metric"], scope=state["scope"],
                task=state["tasks"][candidate["task_id"]], project_root=root,
                evaluator=self.evaluator(), run_checked=self._candidate_check(candidate["task_id"]),
                before_cache=result.get("comparison"),
                lake_args=state["config"].get("lake_args", []), config_revision=state["config"]["revision"])
            if not checked["passed"]:
                with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                    current["candidates"][candidate["candidate_id"]].update(status="rejected", verification=checked)
                return False
            after = optimize_workflow.git(tree, "rev-parse", "HEAD")
            _workflow_core.publish(self, optimize_workflow, optimize_workflow.jobs, "optimize", candidate,
                                   state, after, checked, files=candidate["files"], measurements=checked["measurements"])
            return True

    def recover_integration(self):
        """Finish only the publication identified by the integration record."""
        _workflow_core.recover(self, optimize_workflow, "optimize", self._record_integration)

    def _record_integration(self, journal, state, row):
        """Refresh the affected tasks and measurements once for the published candidate."""
        if row.get("status") != "merged":
            optimize_workflow.tasks.refresh_affected(self.paths.forum, journal["files"], main_sha=journal["after"],
                inventory=optimize_workflow.tasks.scan_sources(self.paths.project_root, optimize_workflow.source_files(self.paths.project_root)),
                measurements=journal["measurements"], integrated_task_id=journal["task_id"],
                integrated_candidate_id=journal["candidate_id"], verification=journal["verification"])

    async def handle_requests(self):
        requests = [row for row in self.state()["scope_requests"].values() if row["status"] == "pending"]
        if not requests:
            return
        # Grouping can change dependencies/assignment ranges. Close writers first.
        for record in list(self.workers.values()):
            await optimize_workflow.stop_worker(record["task"], record["interrupt"])
        await self.reap_workers()
        for request in requests:
            optimize_workflow.tasks.apply_scope_request(self.paths.forum, request["request_id"])

    def close_unsuccessful_tasks(self):
        with optimize_workflow.tasks.transaction(self.paths.forum) as state:
            for task in state["tasks"].values():
                if task["status"] not in {"pending", "running"}:
                    continue
                assignments = [a for a in state["assignments"].values()
                    if a["task_id"] == task["task_id"] and a["task_revision"] == task["revision"]
                    and a["base_main_sha"] == state["main_sha"]]
                if (assignments and all(a.get("closed") for a in assignments)
                        and all(a["status"] == "no_improvement" for a in assignments)):
                    task["status"] = "no_improvement"

    async def optimize_round(self):
        optimize_workflow.phase(self.paths, "optimizing")
        selection_requested = set()
        while not optimize_workflow.stopped(self.paths):
            await self.reap_workers()
            await self.handle_requests()
            await self.check_submissions()
            for candidate in self.state()["candidates"].values():
                if candidate["status"] == "selected":
                    if await self.integrate_selected(candidate):
                        await self.check_submissions()
                        break
            self.close_unsuccessful_tasks()
            state = self.state()
            checked = [c for c in state["candidates"].values() if c["status"] == "checked"]
            signature = (state["main_sha"], tuple(sorted(c["candidate_id"] for c in checked)))
            if checked and self.roster.primary.name not in self.workers and signature not in selection_requested:
                selection_requested.add(signature)
                result = await self.dispatch_phase("optimizing", primary=True,
                    instruction="Selection-only turn in this same optimization round. Read all checked candidates and forum opinions; "
                    "select the best valid candidate for each task, resolving ties with reasons. Do not edit source, "
                    "start a new strategy, or change measurements. Explain any decision to select none.")
                if not result: return
                for _, _, tree in result:
                    if optimize_workflow.git(tree, "status", "--porcelain", "--untracked-files=no") or optimize_workflow.git(tree, "rev-parse", "HEAD") != state["main_sha"]:
                        raise ValueError("Selection-only turn changed its source view")
                continue
            # Give an idle primary pending selection before another writer task.
            self.launch_ready()
            if not self.workers:
                break
            await asyncio.sleep(0.1)

    async def review(self):
        # Re-measure current source, never silently carry old scores across edits.
        state = self.state()
        if any(task["status"] not in {"complete", "no_improvement", "grouped"} for task in state["tasks"].values()):
            with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                current["round_feedback"] = "Tasks remain unresolved; retained candidates and compiler feedback are available"
            return False
        snapshot = await optimize_workflow.verification.verify_final_scored(self.paths.project_root,
            baseline=state["baseline"], metric=state["metric"], scope=state["scope"],
            evaluator=self.evaluator(), run_checked=self.checked_job,
            selected_files=sorted({path for task in state["tasks"].values() if task["status"] != "grouped" for path in task["files"]}),
            project_root=self.paths.project_root, lake_args=state["config"].get("lake_args", []),
            config_revision=state["config"]["revision"])
        with optimize_workflow.tasks.transaction(self.paths.forum) as current:
            current["measurements"] = deepcopy(snapshot["measurements"])
            current["review"] = {"reviewer": self.roster.primary.name, "snapshot": snapshot, "verdicts": []}
        if not await self.dispatch_phase("critic", primary=True):
            return False
        state = self.state()
        current_identity = optimize_workflow.verification.file_identity(self.paths.project_root, scope=state["scope"],
                                                      lake_args=state["config"].get("lake_args", []))
        if current_identity != snapshot["source_identity"] or optimize_workflow.metrics.load_metric(self.paths.project_root, state["metric"]["name"]) != state["metric"]:
            raise ValueError("Source or metric changed during final review")
        verdict = state["review"].get("verdict")
        if not verdict:
            raise ValueError("Primary review ended without a snapshot-bound verdict")
        if verdict.get("verdict") == "approved":
            prospective = {**state, "phase": "complete"}
            optimize_workflow.verification.completion_report(prospective, snapshot, verdict)
            optimize_workflow.tasks.finish_round(self.paths.forum, outcome="optimized")
            prospective = {**self.state(), "phase": "complete"}
            receipt = optimize_workflow.verification.persist_report(self.paths, prospective, snapshot, verdict, accepted=True)
            with optimize_workflow.tasks.transaction(self.paths.forum) as current:
                current.update(phase="complete", final_report=receipt["artifacts"])
            optimize_workflow.phase(self.paths, "complete")
            return True
        reopen = verdict.get("reopen_tasks") or verdict.get("reopen_task_ids") or []
        with optimize_workflow.tasks.transaction(self.paths.forum) as current:
            for tid in reopen:
                current["tasks"][tid].update(status="pending", critic_feedback=verdict)
            if verdict.get("verdict") == "no_improvement" and not reopen and all(t["status"] in {"no_improvement", "grouped"} for t in current["tasks"].values()):
                current["phase"] = "no_improvement"
        return False

    async def run(self):
        self.recover_setup()
        with optimize_workflow.merge_lock(self.paths):
            self.recover_integration()
        if optimize_workflow.git(self.paths.project_root, "rev-parse", "HEAD") != self.state()["main_sha"]:
            raise ValueError("Source differs from Optimize checkpoint; no automatic reset")
        try:
            if not await self.prepare():
                return False
            while not optimize_workflow.stopped(self.paths):
                state = self.state()
                if state["rounds"]["active"] is None and state["rounds"]["started"] >= self.max_attempts:
                    optimize_workflow.phase(self.paths, "exhausted")
                    return False
                optimize_workflow.tasks.begin_round(self.paths.forum, max_rounds=self.max_attempts)
                await self.optimize_round()
                if optimize_workflow.stopped(self.paths): return False
                if await self.review(): return True
                if optimize_workflow.stopped(self.paths): return False
                state = self.state()
                optimize_workflow.tasks.finish_round(self.paths.forum, outcome="no_improvement" if state["phase"] == "no_improvement" else "incomplete")
                if state["phase"] == "no_improvement": return False
                # An empty/unusable round is a visible blocker, not an infinite retry loop.
                dispatched = state["rounds"]["active"]["dispatched"]
                if not dispatched:
                    optimize_workflow.phase(self.paths, "blocked")
                    return False
            return False
        except optimize_workflow.jobs.JobCancelled:
            if not optimize_workflow.stopped(self.paths): raise
            return False
        finally:
            await self.drain()


class Workflow:
    """Control Optimize checks, publication and recovery. The primary agent selects the changes to
keep."""

    __file__ = __file__
    artifacts = artifacts
    jobs = optimize_workspace
    tasks = optimize_tasks
    metrics = optimize_metrics
    verification = optimize_verification
    scoring = optimize_scoring
    worktree = optimize_worktree
    workspace = optimize_workspace
    stopped = staticmethod(_workflow_core.stopped)
    write_json = staticmethod(_workflow_core.write_json)
    SpawnCleanupError = optimize_spawn.SpawnCleanupError
    spawn = optimize_spawn.spawn
    Controller = Controller

    def paths_for(self, root):
        paths = Paths.from_unity_dir(Path(root).resolve() / ".unity")
        return replace(paths, forum=paths.unity / "forum" / "optimize")

    def git(self, root, *args, check=True, input=None, raw=False):
        result = self.jobs.run(Path(root), ["git", "-c", "core.hooksPath=/dev/null",
            "-c", "commit.gpgsign=false", *args], cwd=Path(root), input=input)
        if check and result.returncode:
            raise ValueError(result.stderr.strip() or "Optimize Git operation failed")
        return (result.stdout if raw else result.stdout.strip()) if check else result

    def phase(self, paths, value):
        with self.tasks.transaction(paths.forum) as state:
            state["phase"] = value
        self.write_json(paths.unity / "state.json", {"command": "optimize", "phase": value,
            "workflow": self.tasks.SCHEMA})

    @contextmanager
    def run_lock(self, paths):
        paths.forum.mkdir(parents=True, exist_ok=True)
        with (paths.forum / "controller.lock").open("a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("Optimize already has a live controller in this project") from exc
            yield

    @contextmanager
    def merge_lock(self, paths):
        with (paths.forum / "integration.lock").open("a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def source_files(self, root):
        names = self.git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
        return sorted({name for name in names if name.endswith(".lean") and name != "lakefile.lean"
            and not any(part.startswith(".") for part in Path(name).parts)
            and (Path(root) / name).is_file()})

    def task_worktree(self, paths, author, task_id):
        """Create a separate Optimize worktree for this task."""
        return _workflow_core.task_worktree(self.worktree, paths, author)

    def mcp_servers(self, paths, profile):
        """Select the Optimize Forum server for this profile."""
        return _workflow_core.mcp_servers(paths, profile, "unity.forum.optimize_server")

    def _planning_scratch(self, tree):
        """Keep argument files private and outside the guarded source snapshot."""
        runtime = Path(tree).resolve() / ".unity"
        if runtime.is_symlink() or not runtime.is_dir():
            raise ValueError("Optimize planning scratch requires private worktree configuration")
        directory = runtime
        for name in ("scratch", "optimize"):
            directory = directory / name
            if directory.is_symlink():
                raise ValueError("Optimize planning scratch must not be redirected by symlinks")
            directory.mkdir(mode=0o700, exist_ok=True)
        return directory

    def runtime_env(self, paths, author, task_id, profile, tree, state, *, phase_dispatch_id=None,
                    score_request_id=None):
        planning = str(self._planning_scratch(tree)) if profile != "critic" and not score_request_id else ""
        scratch = paths.unity / "tmp" / "optimize" / re.sub(r"[^A-Za-z0-9_-]", "_", author)
        for name in ("uv-tools", "uv-bin", "lake-cache"):
            (scratch / name).mkdir(parents=True, exist_ok=True)
        bin_dir = paths.unity / "bin" / "optimize-workflow"
        bin_dir.mkdir(parents=True, exist_ok=True)
        wrapper = bin_dir / "lake"
        script = f"#!{sys.executable}\nfrom unity.optimize_lake_guard import main\nraise SystemExit(main())\n"
        if not wrapper.exists() or wrapper.read_text() != script:
            self.artifacts._atomic_write(wrapper, script.encode())
            wrapper.chmod(0o700)
        bridge = bin_dir / "unity"
        bridge_script = f"#!{sys.executable}\nfrom unity.optimize_mcp_bridge import main\nraise SystemExit(main())\n"
        if not bridge.exists() or bridge.read_text() != bridge_script:
            self.artifacts._atomic_write(bridge, bridge_script.encode())
            bridge.chmod(0o700)
        env = {"TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch),
            "UV_TOOL_DIR": str(scratch / "uv-tools"), "UV_TOOL_BIN_DIR": str(scratch / "uv-bin"),
            "LAKE_CACHE_DIR": str(scratch / "lake-cache"), "UNITY_AGENT_NAME": author,
            "UNITY_OPTIMIZE_TASK_ID": task_id or "", "UNITY_OPTIMIZE_PROJECT_ROOT": str(paths.project_root),
            "UNITY_OPTIMIZE_PHASE_DISPATCH_ID": phase_dispatch_id or "",
            "UNITY_OPTIMIZE_SCORE_REQUEST_ID": score_request_id or "",
            "UNITY_OPTIMIZE_PROFILE": profile, "UNITY_OPTIMIZE_WORKFLOW": self.tasks.SCHEMA,
            "UNITY_OPTIMIZE_SCRATCH": planning,
            "UNITY_OPTIMIZE_WORKTREE": str(tree), "UNITY_OPTIMIZE_BASE_SHA": self.git(tree, "rev-parse", "HEAD"),
            "UNITY_OPTIMIZE_PROCESS_RECEIPTS": str(paths.forum / "processes"),
            "UNITY_OPTIMIZE_LAKE_ARGS": json.dumps(state["config"].get("lake_args", [])),
            "PATH": os.pathsep.join((str(bin_dir), str(Path(sys.executable).absolute().parent), os.environ.get("PATH", ""))),
            "PIP_REQUIRE_VIRTUALENV": "true", "PIP_DISABLE_PIP_VERSION_CHECK": "true"}
        real_lake = state["config"].get("real_lake") or shutil.which("lake")
        if real_lake:
            env["UNITY_REAL_LAKE"] = str(Path(real_lake).absolute())
        return env

    def _snapshot_changes(self, before, after):
        """Bounded path/category diagnostics only; never include source/config values."""
        original, original_metric = before
        current, current_metric = after
        changes = []
        for field, label in (("files", "files"), ("config", "configuration")):
            old, new = original[field], current[field]
            groups = (("added", new.keys() - old.keys()),
                      ("removed", old.keys() - new.keys()),
                      ("modified", {name for name in old.keys() & new.keys() if old[name] != new[name]}))
            for kind, names in groups:
                if names:
                    sample = [json.dumps(name[:200], ensure_ascii=True) for name in sorted(names)[:5]]
                    suffix = f" (+{len(names) - 5} more)" if len(names) > 5 else ""
                    changes.append(f"{label} {kind}: " + ", ".join(sample) + suffix)
        for field, label in (("main_sha", "Git HEAD"), ("scope", "scope"), ("lake_args", "Lake arguments")):
            if original[field] != current[field]:
                changes.append(label + " changed")
        if original_metric != current_metric:
            changes.append("metric definition/helpers changed")
        return "; ".join(changes) or "snapshot identity changed"

    async def stop_worker(self, task, interrupt, *, grace=5.0, hard=35.0):
        if not task.done():
            interrupt.set()
            done, _ = await asyncio.wait({task}, timeout=grace)
            if not done:
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=hard)
            if not done:
                raise self.SpawnCleanupError("Optimize worker cleanup exceeded its shutdown deadline")
        if not task.cancelled() and isinstance(task.exception(), self.SpawnCleanupError):
            raise task.exception()

    async def run(self, paths, roster, *, metric, targets="Universe", continue_=False,
                  max_attempts=math.inf, retrospective=True):
        """Exactly one invocation in the existing project. No provider probes."""
        assert_closed = optimize_spawn.assert_closed
        paths = self.paths_for(paths.project_root)
        with self.run_lock(paths):
            names = [agent.name for agent in roster.agents]
            if not names or len(set(name.casefold() for name in names)) != len(names):
                raise ValueError("Optimize needs nonempty unique agent names")
            present = (paths.forum / self.tasks.STATE_FILE).exists()
            if continue_ and not present:
                raise ValueError("No bound Optimize checkpoint; legacy DAG/critic flags cannot reconstruct a baseline. Existing data retained")
            if present and not continue_:
                raise ValueError("Optimize checkpoint exists; use --continue in this same project")
            assert_closed(paths.project_root)
            definition = self.metrics.load_metric(paths.project_root, metric)

            def checked_checkpoint():
                state = self.tasks.load(paths.forum)
                if state["root"] != str(paths.project_root) or state["metric"] != definition or state["scope"]["targets"] != targets:
                    raise ValueError("Project, metric or targets differ from saved Optimize context")
                saved_limit = state["config"].get("max_rounds")
                if saved_limit != (None if math.isinf(max_attempts) else max_attempts):
                    raise ValueError("MAX_ATTEMPTS differs from retained round budget; not reset by --continue")
                if state["config"]["primary"] != roster.primary.name or state["config"]["agents"] != names:
                    raise ValueError("Roster identities differ from saved Optimize run")
                return state

            # An interrupted fast-forward can leave the verified tree in the index.
            # Bind recovery to the requested run before checking for other edits.
            if present and (integration.load(paths.forum / "integration.json") or {}).get("phase"):
                checked_checkpoint()
                with self.merge_lock(paths):
                    self.Controller(paths, roster, max_attempts=max_attempts).recover_integration()
            if self.git(paths.project_root, "status", "--porcelain", "--untracked-files=no"):
                raise ValueError("Commit or separately preserve source edits before Optimize; no files reset")
            tracked = set(self.git(paths.project_root, "ls-files", "-z", raw=True).split("\0"))
            prior_scope = self.tasks.load(paths.forum)["scope"] if present else {}
            untracked = set(self.verification.file_identity(paths.project_root, scope=prior_scope)["files"]) - tracked
            if untracked:
                raise ValueError("Commit or separately preserve untracked project inputs before Optimize; private Git worktrees cannot inherit them. No files reset: "
                                 + ", ".join(sorted(untracked)[:10]))
            if not present:
                files = self.source_files(paths.project_root)
                scope = {"targets": targets, "files": files, "modules": []}
                self.tasks.initialize(paths.forum, paths.project_root, run_id="optimize-" + uuid.uuid4().hex[:12],
                    base_sha=self.git(paths.project_root, "rev-parse", "HEAD"), metric=definition, scope=scope,
                    config={"primary": roster.primary.name, "agents": names, "targets": targets, "lake_args": [],
                            "real_lake": shutil.which("lake"), "max_rounds": None if math.isinf(max_attempts) else max_attempts})
            else:
                state = checked_checkpoint()
                if state["phase"] == "complete":
                    identity = self.verification.file_identity(paths.project_root, scope=state["scope"], lake_args=state["config"].get("lake_args", []))
                    if identity != state["review"]["snapshot"]["source_identity"]:
                        raise ValueError("Completed Optimize source changed since acceptance")
                    return self.verification.completion_report(state)
                with self.tasks.transaction(paths.forum) as current:
                    # assert_closed above already verified prior process closure.
                    # Interrupted phase receipts remain history, never fresh success.
                    for dispatch in current.get("phase_dispatches", {}).values():
                        if dispatch["status"] == "running":
                            dispatch.update(status="interrupted", finished_at=self.tasks.now(),
                                            reason="Prior invocation closed before phase completion")
                    for request in current.get("scoring_requests", {}).values():
                        if request["status"] == "running":
                            request.update(status="interrupted", finished_at=self.tasks.now(),
                                           reason="Prior invocation closed before scoring completion")
                    for assignment in current["assignments"].values():
                        if assignment["status"] == "running":
                            assignment.update(status="interrupted", closed=True)
                            current["tasks"][assignment["task_id"]]["status"] = "pending"
                    active = current["rounds"]["active"]
                    if active:
                        interrupted = [r for r in active["dispatched"] if not r.get("closed") or r.get("interrupted")]
                        active.setdefault("interrupted_dispatches", []).extend(interrupted)
                        active["dispatched"] = [r for r in active["dispatched"] if r not in interrupted]
            # Only verified prior closure permits removal of a previous native marker.
            (paths.unity / "stop-requested").unlink(missing_ok=True)
            controller = self.Controller(paths, roster, max_attempts=max_attempts)
            try:
                await controller.run()
            except BaseException as exc:
                try:
                    with self.tasks.transaction(paths.forum) as current:
                        current.update(phase="stopped" if self.stopped(paths) else "blocked", error=type(exc).__name__ + ": " + str(exc))
                except Exception as report_error:
                    exc.add_note("Optimize error checkpoint could not be saved: " + type(report_error).__name__)
                raise
            finally:
                active_error = sys.exception()
                try:
                    state = self.tasks.load(paths.forum)
                    if self.stopped(paths) and state["phase"] != "complete": self.phase(paths, "stopped")
                    state = self.tasks.load(paths.forum)
                    receipt = self.verification.persist_report(paths, state)
                    with self.tasks.transaction(paths.forum) as current:
                        current["final_report"] = receipt["artifacts"]
                    self.write_json(paths.unity / "state.json", {"command": "optimize", "phase": state["phase"], "workflow": self.tasks.SCHEMA})
                except Exception as report_error:
                    if active_error is None:
                        raise
                    # Accounting must never turn a fatal owned-process cleanup
                    # failure into an ordinary, possibly retryable report error.
                    active_error.add_note("Optimize final report could not be saved: " + type(report_error).__name__)
            if retrospective and not self.stopped(paths):
                await self.run_retrospective(controller)
            return self.verification.completion_report(self.tasks.load(paths.forum))

    async def run_retrospective(self, controller):
        """Optional lessons, separate from optimization acceptance."""
        from . import library
        paths, original = controller.paths, controller.state()["phase"]
        state = controller.state()
        def canonical_context():
            return (self.verification.file_identity(paths.project_root, scope=state["scope"],
                        lake_args=state["config"].get("lake_args", [])),
                    self.metrics.load_metric(paths.project_root, state["metric"]["name"]))
        before = canonical_context()
        fatal_cleanup = False
        path = paths.forum / "retrospective.json"
        self.write_json(path, {"status": "incomplete", "run_id": controller.state()["run_id"]})
        try:
            directory = library.ensure_library().resolve()
            await controller.dispatch_phase("retrospective", primary=True, instruction=(
                f"Record reusable lessons under {directory}. Write {path} as {{status: written, entries: [{{path, evidence}}]}} "
                "or {status: no_changes, reason: ...}. Do not change source or acceptance."))
            result = json.loads(path.read_text())
            if result.get("status") == "no_changes" and result.get("reason"):
                pass
            elif result.get("status") == "written" and result.get("entries"):
                for row in result["entries"]:
                    file = Path(row["path"])
                    file = (file if file.is_absolute() else directory / file).resolve(strict=True)
                    if not file.is_relative_to(directory) or file.suffix != ".md" or not row.get("evidence") or not file.read_text().strip():
                        raise ValueError("Retrospective entry lacks retained library evidence")
                    row["sha256"] = hashlib.sha256(file.read_bytes()).hexdigest()
            else:
                raise ValueError("Retrospective did not save a validated outcome")
        except self.SpawnCleanupError as exc:
            fatal_cleanup = True
            try:
                self.write_json(path, {"status": "cleanup_failed", "reason": str(exc),
                                  "run_id": controller.state()["run_id"]})
            except Exception as report_error:
                exc.add_note("Retrospective cleanup receipt could not be saved: " + type(report_error).__name__)
            raise
        except Exception as exc:
            result = {"status": "incomplete", "reason": type(exc).__name__ + ": " + str(exc)}
        finally:
            active_error = sys.exception()
            drift = None
            try:
                if canonical_context() != before:
                    drift = ValueError("Retrospective changed the accepted canonical source or metric")
            except Exception as exc:
                drift = ValueError("Retrospective canonical source or metric could not be verified: " + type(exc).__name__)
            try:
                if drift is not None or fatal_cleanup:
                    with self.tasks.transaction(paths.forum) as current:
                        prior_report = current.get("final_report")
                        if prior_report:
                            current.setdefault("prior_final_reports", []).append(prior_report)
                        current.update(phase="blocked", error=str(drift or active_error))
                    current = controller.state()
                    receipt = self.verification.persist_report(paths, current)
                    with self.tasks.transaction(paths.forum) as current:
                        current["final_report"] = receipt["artifacts"]
                    self.write_json(paths.unity / "state.json", {"command": "optimize", "phase": "blocked", "workflow": self.tasks.SCHEMA})
                    self.write_json(path, {"status": "cleanup_failed" if fatal_cleanup else "context_changed",
                                      "reason": str(drift or active_error), "run_id": state["run_id"]})
                else:
                    self.phase(paths, original)
            except Exception as report_error:
                if active_error is None:
                    raise
                active_error.add_note("Retrospective final state could not be saved: " + type(report_error).__name__)
            if drift is not None:
                if active_error is not None:
                    active_error.add_note(str(drift))
                else:
                    raise drift
        self.write_json(path, {**result, "run_id": controller.state()["run_id"]})


optimize_workflow = Workflow()


def _attempt_limit():
    value = os.getenv("MAX_ATTEMPTS", "").strip()
    if not value:
        return math.inf
    try:
        limit = int(value)
    except ValueError as exc:
        raise click.ClickException("MAX_ATTEMPTS must be a positive integer or blank") from exc
    if limit < 1:
        raise click.ClickException("MAX_ATTEMPTS must be a positive integer or blank")
    return limit

@click.command(name="optimize")
@click.argument("metric")
@click.option("--targets", default="Universe", help="Targets to optimize.")
@click.option("--continue", "continue_", is_flag=True, default=False,
              help="Resume the saved optimization in this project.")
async def optimize(metric, targets, continue_):
    """Optimize Lean code agentically with respect to METRIC."""

    paths = load_paths()
    try:
        roster = load_roster(paths.agents_yaml)
        result = await optimize_workflow.run(paths, roster, metric=metric, targets=targets,
            continue_=continue_, max_attempts=_attempt_limit(),
            retrospective=os.getenv("RETROSPECTIVE", "true").strip().lower() != "false")
    except (OSError, ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    status = result.get("status", "incomplete")
    if status == "accepted":
        click.echo("optimize complete: checked improvement and primary review passed")
    else:
        click.echo(f"optimize {status}: work and evidence retained in this project's .unity")

command = optimize
