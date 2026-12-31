"""Run Prove on the selected Lean declarations and check the proposed proofs."""

import asyncio
import bisect
import difflib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from functools import cache
from pathlib import Path
from typing import Iterator

import asyncclick as click
from rich.console import Console

from . import artifacts, library, worktree
from . import orchestrator as _shared_orchestrator
from . import spawn as _shared_spawn
from .blueprint import build_prove_dag
from .config import load_paths, load_roster
from .core import integration, schedule, state as _state_core, trial, validation
from .core.command import _retrospective_enabled
from .lake import architect
from .orchestrator import (
    build_mcp,
    dispatch,
    load_prompt,
    mark_done,
    mark_phase,
    resume_point,
    stop_requested,
    toposort,
)


def _target_record(dag, selection):
    """Keep the original target identities separate from the working task graph."""
    targets = {}
    for row in dag["chunks"]:
        name = row.get("lean_decl") or row.get("id")
        if (not isinstance(name, str) or not name.strip() or name != name.strip()
                or name in targets or row.get("id", name) != name):
            raise ValueError("Invalid or duplicate Prove target.")
        targets[name] = dict(file=row.get("lean_file", ""), type_contract=row.get("type_contract"))
    body = dict(selection=selection, targets=targets)
    return dict(body, sha256=integration.digest(body))


def _original_targets(unity, *, state=None, dag=None, expected=None):
    """Check the saved selection, graph and frozen contracts before using the targets."""
    try:
        unity = unity.resolve()
        record = validation._record(unity / "prove-targets.json")
        selection = record["selection"]
        if dag is None and state is not None:
            dag = validation._record(unity / "dag.json")
        if (set(record) != {"selection", "targets", "sha256"} or not isinstance(selection, str)
                or not isinstance(record["targets"], dict) or not record["targets"]
                or record["sha256"] != integration.digest(dict(selection=selection, targets=record["targets"]))
                or dag is not None and record != _target_record(dag, selection)
                or expected is not None and record != expected):
            raise ValueError
        if state is not None:
            targets = {name: dict(file=row["file"], type_contract=row["type_contract"])
                       for name, row in state["declarations"].items() if row["decl"] == name}
            if (state["targets_sha256"] != record["sha256"] or targets.keys() != state["declarations"].keys()
                    or integration.digest(dict(selection=selection, targets=targets)) != record["sha256"]):
                raise ValueError
        return record
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError) as exc:
        raise ValueError(
            "Cannot verify the original Prove targets. Restore the matching target record, graph and state."
        ) from exc


class State:
    """Store Prove declarations, strategies, candidates and events. Use a lock for each transaction."""

    time = time
    uuid = uuid
    SCHEMA_VERSION = 5
    STRATEGY_STATUSES = {
        "registered", "claimed", "paused", "incorrect", "succeeded", "cancelled",
    }
    CANDIDATE_STATUSES = {
        "submitted", "blocked", "acceptable", "verifying", "merging", "merge_blocked",
        "merged", "failed", "superseded", "rejected",
    }
    _ACTIVE_STRATEGIES = {"registered", "claimed", "paused"}
    _TERMINAL_CANDIDATES = {"merged", "failed", "superseded", "rejected"}
    FINDING_STATUSES = {"active", "superseded"}
    _STRATEGY_FAMILY_MAX_LENGTH = 100
    _FINDING_KIND_MAX_LENGTH = 64
    _FINDING_TITLE_MAX_LENGTH = 200
    _FINDING_CONTENT_MAX_LENGTH = 4000
    _FINDING_EVIDENCE_MAX_LENGTH = 4000

    def state_path(self, forum_dir: 'Path') -> 'Path':
        return Path(forum_dir) / "prove-state.json"

    def _default_state(self) -> 'dict':
        return {
            "schema_version": self.SCHEMA_VERSION,
            "revision": 0,
            "declarations": {},
            "strategies": {},
            "findings": {},
            "candidates": {},
            "events": [],
        }

    def _read_unlocked(self, forum_dir: 'Path') -> 'dict':
        path = self.state_path(forum_dir)
        if not path.exists():
            return self._default_state()
        try:
            state = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return self._default_state()
        base = self._default_state()
        base.update(state)
        for key in ("declarations", "strategies", "findings", "candidates"):
            if not isinstance(base.get(key), dict):
                base[key] = {}
        if not isinstance(base.get("events"), list):
            base["events"] = []
        return base

    def load_state(self, forum_dir: 'Path', original=None) -> 'dict':
        """Read current state. Mutations must use :func:`transaction`."""
        if original is None:
            return self._read_unlocked(Path(forum_dir))
        try:
            state = validation._record(self.state_path(Path(forum_dir).resolve()))
            _original_targets(Path(forum_dir).parent, state=state, expected=original)
            return state
        except (OSError, ValueError, RecursionError) as exc:
            raise click.ClickException(f"Cannot verify the original Prove state. {exc}") from exc

    def _write_unlocked(self, forum_dir: 'Path', state: 'dict') -> 'None':
        forum_dir = Path(forum_dir)
        forum_dir.mkdir(parents=True, exist_ok=True)
        state["schema_version"] = self.SCHEMA_VERSION
        payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
        fd, temp_name = tempfile.mkstemp(prefix=".prove-state-", suffix=".json", dir=forum_dir)
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.state_path(forum_dir))
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass

    def transaction(self, forum_dir: 'Path') -> 'Iterator[dict]':
        """Lock, load, mutate, and atomically persist the prove state."""
        return _state_core.transaction(self, 'prove', forum_dir)

    def _event(self, state: 'dict', kind: 'str', **fields) -> 'dict':
        event = {
            "event_id": "event-" + uuid.uuid4().hex[:12],
            "kind": kind,
            "timestamp": time.time(),
            **fields,
        }
        state.setdefault("events", []).append(event)
        # Events are wake-up/audit records, not model memory. Keep the live file bounded.
        state["events"] = state["events"][-1000:]
        return event

    def initialize_from_dag(
        self, forum_dir: 'Path',
        dag_path: 'Path',
        main_sha: 'str',
        *,
        reset: 'bool' = False,
    ) -> 'dict':
        dag = validation._record(Path(dag_path).parent.resolve() / Path(dag_path).name)
        chunks = dag.get("chunks", [])
        with self.transaction(forum_dir) as state:
            if reset:
                state.clear()
                state.update(self._default_state())
            unity = Path(dag_path).parent
            if "targets_sha256" in state or os.path.lexists(unity / "prove-targets.json"):
                bound = not reset and os.path.lexists(self.state_path(forum_dir))
                original = _original_targets(unity, dag=dag, state=state if bound else None)
                state["targets_sha256"] = original["sha256"]
            condition = trial.condition()
            if state.get("condition") and state["condition"] != condition:
                raise ValueError("The Prove condition changed. Check the saved run.")
            if condition:
                state["condition"] = condition
            retained = state.get("dependency_base") == main_sha
            declarations = state.setdefault("declarations", {})
            wanted = set()
            for chunk in chunks:
                decl = str(chunk.get("lean_decl") or chunk.get("id") or "").strip()
                if not decl:
                    continue
                wanted.add(decl)
                current = declarations.get(decl, {})
                declarations[decl] = {
                    "decl": decl,
                    "chunk_id": chunk.get("id", decl),
                    "title": chunk.get("title", decl),
                    "file": chunk.get("lean_file", ""),
                    "statement": chunk.get("statement", ""),
                    "kernel_type_repr": chunk.get("kernel_type_repr", ""),
                    # A later discovery must not replace the original goal on resume.
                    "type_contract": current.get("type_contract", chunk.get("type_contract")),
                    "type_dependencies": list(chunk.get("type_dependencies", [])),
                    "declaration_kind": chunk.get("type", ""),
                    "dependencies": list(chunk.get("dependencies", [])),
                    "status": current.get("status", "unresolved"),
                    "accepted_candidate": current.get("accepted_candidate"),
                    "merged_commit": current.get("merged_commit"),
                    "updated_at": time.time(),
                }
                scope = current if retained else chunk
                if "dependency_files" in scope:
                    declarations[decl]["dependency_files"] = scope["dependency_files"]
            for decl in list(declarations):
                if decl not in wanted and declarations[decl].get("status") != "solved":
                    raise ValueError(f"Missing unresolved Prove target: {decl}")
                elif decl not in wanted and not retained:
                    declarations[decl].pop("dependency_files", None)
            state["main_sha"] = main_sha
            if not retained:
                if dag.get("dependency_base"):
                    state["dependency_base"] = dag["dependency_base"]
                else:
                    state.pop("dependency_base", None)
            self._event(state, "runtime_initialized", declarations=sorted(wanted), main_sha=main_sha)
        return self.load_state(forum_dir)

    def normalize_strategy(self, description: 'str') -> 'str':
        return re.sub(r"\s+", " ", description.strip()).casefold()

    def normalize_strategy_family(self, family: 'str') -> 'str':
        """Return a stable collision key for an agent-chosen strategy family."""
        normalized = re.sub(r"[^a-z0-9]+", "_", family.strip().casefold()).strip("_")
        if family.strip() and not normalized:
            raise ValueError("strategy_family must contain at least one letter or number")
        if len(normalized) > self._STRATEGY_FAMILY_MAX_LENGTH:
            raise ValueError(
                f"normalized strategy_family must be at most {self._STRATEGY_FAMILY_MAX_LENGTH} characters"
            )
        return normalized

    def normalize_finding_kind(self, kind: 'str') -> 'str':
        """Return a stable key for an agent-defined finding kind."""
        normalized = re.sub(r"[^a-z0-9]+", "_", kind.strip().casefold()).strip("_")
        if not normalized:
            raise ValueError("kind must contain at least one letter or number")
        if len(normalized) > self._FINDING_KIND_MAX_LENGTH:
            raise ValueError(f"normalized kind must be at most {self._FINDING_KIND_MAX_LENGTH} characters")
        return normalized

    def _finding_text(self, value: 'str', field: 'str', limit: 'int', *, required: 'bool' = True) -> 'str':
        cleaned = re.sub(r"\s+", " ", value.strip())
        if required and not cleaned:
            raise ValueError(f"{field} must be non-empty")
        if len(cleaned) > limit:
            raise ValueError(f"{field} must be at most {limit} characters")
        return cleaned

    def publish_finding(
        self, forum_dir: 'Path',
        author: 'str',
        kind: 'str',
        title: 'str',
        content: 'str',
        confidence: 'int',
        decl: 'str' = "",
        strategy_id: 'str' = "",
        evidence: 'str' = "",
        evidence_artifact_id: 'str' = "",
        evidence_sha256: 'str' = "",
        evidence_bytes: 'int' = 0,
    ) -> 'dict':
        """Publish a live proof-search finding into authoritative prove state.

    Kinds are agent-defined and normalized for exact duplicate detection. Confidence is
    an integer from 0 through 100; 100 is reserved for directly verified findings and
    therefore requires concrete evidence or an artifact reference.
    """
        author = self._finding_text(author, "author", 100)
        kind_key = self.normalize_finding_kind(kind)
        title = self._finding_text(title, "title", self._FINDING_TITLE_MAX_LENGTH)
        content = self._finding_text(content, "content", self._FINDING_CONTENT_MAX_LENGTH)
        evidence = self._finding_text(
            evidence, "evidence", self._FINDING_EVIDENCE_MAX_LENGTH, required=False
        )
        if isinstance(confidence, bool) or not isinstance(confidence, int):
            raise ValueError("confidence must be an integer from 0 through 100")
        if not 0 <= confidence <= 100:
            raise ValueError("confidence must be an integer from 0 through 100")
        if confidence == 100 and not (evidence or evidence_artifact_id):
            raise ValueError("confidence 100 requires concrete evidence or an artifact reference")

        with self.transaction(forum_dir) as state:
            if decl and decl not in state["declarations"]:
                raise ValueError(f"unknown prove declaration '{decl}'")
            if strategy_id:
                strategy = state["strategies"].get(strategy_id)
                if not strategy:
                    raise ValueError(f"unknown strategy '{strategy_id}'")
                strategy_decl = strategy.get("decl", "")
                if decl and strategy_decl and strategy_decl != decl:
                    raise ValueError("finding declaration does not match its strategy declaration")
                if not decl:
                    decl = strategy_decl

            title_key = self.normalize_strategy(title)
            for finding in state["findings"].values():
                if (
                    finding.get("status") == "active"
                    and finding.get("decl", "") == decl
                    and finding.get("kind") == kind_key
                    and finding.get("title_key") == title_key
                ):
                    return {"status": "duplicate", "finding": finding}

            finding_id = "finding-" + uuid.uuid4().hex[:12]
            now = time.time()
            finding = {
                "finding_id": finding_id,
                "decl": decl,
                "strategy_id": strategy_id or None,
                "author": author,
                "kind": kind_key,
                "title": title,
                "title_key": title_key,
                "content": content,
                "confidence": confidence,
                "evidence": evidence,
                "evidence_artifact_id": evidence_artifact_id or None,
                "evidence_sha256": evidence_sha256 or None,
                "evidence_bytes": evidence_bytes or 0,
                "status": "active",
                "created_at": now,
                "updated_at": now,
            }
            state["findings"][finding_id] = finding
            event = self._event(
                state,
                "finding_published",
                finding_id=finding_id,
                decl=decl,
                strategy_id=strategy_id,
                author=author,
                finding_kind=kind_key,
                confidence=confidence,
            )
            return {"status": "published", "finding": finding, "event": event}

    def supersede_finding(
        self, forum_dir: 'Path',
        finding_id: 'str',
        author: 'str',
        reason: 'str',
        replacement_id: 'str' = "",
    ) -> 'dict':
        """Retire an active finding whose live conclusion is no longer current."""
        author = self._finding_text(author, "author", 100)
        reason = self._finding_text(reason, "reason", 1000)
        with self.transaction(forum_dir) as state:
            finding = state["findings"].get(finding_id)
            if not finding:
                raise ValueError(f"unknown finding '{finding_id}'")
            if finding.get("status") == "superseded":
                return {"status": "superseded", "finding": finding, "idempotent": True}

            replacement = None
            if replacement_id:
                if replacement_id == finding_id:
                    raise ValueError("a finding cannot supersede itself")
                replacement = state["findings"].get(replacement_id)
                if not replacement:
                    raise ValueError(f"unknown replacement finding '{replacement_id}'")
                if replacement.get("status") != "active":
                    raise ValueError("replacement finding must be active")
                if replacement.get("decl", "") != finding.get("decl", ""):
                    raise ValueError("replacement finding must concern the same declaration")

            now = time.time()
            finding.update(
                status="superseded",
                superseded_at=now,
                superseded_by=replacement_id or None,
                superseded_by_author=author,
                supersession_reason=reason,
                updated_at=now,
            )
            event = self._event(
                state,
                "finding_superseded",
                finding_id=finding_id,
                decl=finding.get("decl", ""),
                author=author,
                reason=reason,
                replacement_id=replacement_id,
            )
            return {
                "status": "superseded",
                "finding": finding,
                "replacement": replacement,
                "event": event,
            }

    def register_strategy(
        self, forum_dir: 'Path',
        author: 'str',
        description: 'str',
        decl: 'str' = "",
        strategy_family: 'str' = "",
    ) -> 'dict':
        description = re.sub(r"\s+", " ", description.strip())
        if not author.strip():
            raise ValueError("author must be non-empty")
        if not description:
            raise ValueError("description must be non-empty")
        family_key = self.normalize_strategy_family(strategy_family)
        with self.transaction(forum_dir) as state:
            if decl and decl not in state["declarations"]:
                raise ValueError(f"unknown prove declaration '{decl}'")
            if decl and state["declarations"][decl].get("status") == "solved":
                raise ValueError(f"declaration '{decl}' is already solved")
            if decl and state["declarations"][decl].get("status") == "candidate_pending":
                pending = [candidate["candidate_id"] for candidate in state["candidates"].values()
                           if candidate.get("decl") == decl
                           and (state.get("condition") != "B" or candidate.get("author") == author)
                           and candidate.get("status") in {
                               "submitted", "acceptable", "verifying", "merging", "merge_blocked"
                           }]
                return {"status": "candidate_pending", "decl": decl, "candidates": pending}
            key = self.normalize_strategy(description)
            for strategy in state["strategies"].values():
                if state.get("condition") == "B" and strategy.get("creator") != author:
                    continue
                if strategy.get("decl", "") != decl or strategy.get("status") not in self._ACTIVE_STRATEGIES:
                    continue
                if strategy.get("strategy_key") == key:
                    return {
                        "status": "duplicate",
                        "duplicate_basis": "description",
                        "strategy": strategy,
                    }
                if family_key and strategy.get("strategy_family") == family_key:
                    return {
                        "status": "duplicate",
                        "duplicate_basis": "strategy_family",
                        "strategy": strategy,
                    }
            strategy_id = "strategy-" + uuid.uuid4().hex[:12]
            now = time.time()
            strategy = {
                "strategy_id": strategy_id,
                "decl": decl,
                "description": description,
                "strategy_key": key,
                "strategy_family": family_key or None,
                "creator": author,
                "owner": None,
                "status": "registered",
                "created_at": now,
                "updated_at": now,
                "attempts": [],
                "assistants": {},
                "candidate_id": None,
            }
            state["strategies"][strategy_id] = strategy
            self._event(
                state,
                "strategy_registered",
                strategy_id=strategy_id,
                strategy_family=family_key or None,
                decl=decl,
                author=author,
            )
            return {"status": "registered", "strategy": strategy}

    def assist_strategy(
        self, forum_dir: 'Path',
        strategy_id: 'str',
        author: 'str',
        contribution: 'str' = "",
    ) -> 'dict':
        """Join a claimed strategy without taking its exclusive owner reservation."""
        author = author.strip()
        contribution = re.sub(r"\s+", " ", contribution.strip())
        if not author:
            raise ValueError("author must be non-empty")
        with self.transaction(forum_dir) as state:
            strategy = state["strategies"].get(strategy_id)
            if not strategy:
                raise ValueError(f"unknown strategy '{strategy_id}'")
            if strategy.get("owner") == author:
                return {"status": "owner", "strategy": strategy}
            if strategy.get("status") != "claimed":
                return {"status": "unavailable", "strategy": strategy}
            decl = strategy.get("decl", "")
            if decl and state["declarations"].get(decl, {}).get("status") in {
                "solved", "candidate_pending",
            }:
                return {"status": "unavailable", "strategy": strategy}
            assistants = strategy.setdefault("assistants", {})
            existing = assistants.get(author)
            if existing:
                if contribution and contribution != existing.get("contribution", ""):
                    existing.update(contribution=contribution, updated_at=time.time())
                return {"status": "already_assisting", "strategy": strategy}
            now = time.time()
            assistants[author] = {
                "author": author,
                "contribution": contribution,
                "joined_at": now,
                "updated_at": now,
            }
            strategy["updated_at"] = now
            event = self._event(
                state,
                "strategy_assisted",
                strategy_id=strategy_id,
                decl=decl,
                author=author,
                owner=strategy.get("owner"),
                contribution=contribution,
            )
            return {"status": "assisting", "strategy": strategy, "event": event}

    def claim_strategy(self, forum_dir: 'Path', strategy_id: 'str', author: 'str', main_sha: 'str') -> 'dict':
        with self.transaction(forum_dir) as state:
            strategy = state["strategies"].get(strategy_id)
            if not strategy:
                raise ValueError(f"unknown strategy '{strategy_id}'")
            if strategy["status"] == "claimed":
                if strategy.get("owner") == author:
                    return {"status": "already_owned", "strategy": strategy}
                return {
                    "status": "conflict",
                    "strategy_id": strategy_id,
                    "owner": strategy.get("owner"),
                    "strategy_status": strategy["status"],
                }
            if strategy["status"] != "registered":
                return {"status": "unavailable", "strategy": strategy}
            decl = strategy.get("decl", "")
            if decl and state["declarations"].get(decl, {}).get("status") == "solved":
                strategy["status"] = "cancelled"
                strategy["cancel_reason"] = "declaration already solved"
                strategy["updated_at"] = time.time()
                return {"status": "unavailable", "strategy": strategy}
            strategy.update(owner=author, status="claimed", claimed_at=time.time(),
                            updated_at=time.time(), claimed_main_sha=main_sha)
            self._event(state, "strategy_claimed", strategy_id=strategy_id, decl=decl, author=author)
            return {"status": "claimed", "strategy": strategy}

    def unclaim_strategy(self, forum_dir: 'Path', strategy_id: 'str', author: 'str', reason: 'str' = "") -> 'dict':
        with self.transaction(forum_dir) as state:
            strategy = state["strategies"].get(strategy_id)
            if not strategy:
                raise ValueError(f"unknown strategy '{strategy_id}'")
            if strategy.get("owner") != author:
                raise ValueError(f"strategy '{strategy_id}' is not owned by {author}")
            if strategy["status"] not in {"claimed", "paused"}:
                return {"status": "unchanged", "strategy": strategy}
            strategy["attempts"].append({
                "author": author, "outcome": "released", "reason": reason, "timestamp": time.time(),
            })
            strategy.update(owner=None, status="registered", updated_at=time.time())
            strategy.pop("paused_from", None)
            self._event(state, "strategy_unclaimed", strategy_id=strategy_id,
                   decl=strategy.get("decl", ""), author=author, reason=reason)
            return {"status": "registered", "strategy": strategy}

    def mark_strategy_incorrect(
        self, forum_dir: 'Path',
        strategy_id: 'str',
        author: 'str',
        reason: 'str',
        evidence: 'str' = "",
        evidence_artifact_id: 'str' = "",
        evidence_sha256: 'str' = "",
        evidence_bytes: 'int' = 0,
    ) -> 'dict':
        if not reason.strip():
            raise ValueError("reason is required")
        with self.transaction(forum_dir) as state:
            strategy = state["strategies"].get(strategy_id)
            if not strategy:
                raise ValueError(f"unknown strategy '{strategy_id}'")
            if strategy.get("owner") not in (None, author) and strategy.get("creator") != author:
                raise ValueError(f"strategy '{strategy_id}' is owned by {strategy.get('owner')}")
            if strategy["status"] in {"succeeded", "cancelled"}:
                return {"status": "unchanged", "strategy": strategy}
            strategy["attempts"].append({
                "author": author, "outcome": "incorrect", "reason": reason,
                "evidence": evidence,
                "evidence_artifact_id": evidence_artifact_id or None,
                "evidence_sha256": evidence_sha256 or None,
                "evidence_bytes": evidence_bytes or 0,
                "timestamp": time.time(),
            })
            strategy.update(owner=None, status="incorrect", incorrect_reason=reason,
                            evidence=evidence,
                            evidence_artifact_id=evidence_artifact_id or None,
                            evidence_sha256=evidence_sha256 or None,
                            evidence_bytes=evidence_bytes or 0,
                            updated_at=time.time())
            self._event(state, "strategy_incorrect", strategy_id=strategy_id,
                   decl=strategy.get("decl", ""), author=author, reason=reason)
            return {"status": "incorrect", "strategy": strategy}

    def release_author_claims(self, forum_dir: 'Path', author: 'str', reason: 'str') -> 'list[str]':
        released = []
        with self.transaction(forum_dir) as state:
            for strategy in state["strategies"].values():
                if strategy.get("owner") != author or strategy.get("status") not in {"claimed", "paused"}:
                    continue
                strategy["attempts"].append({
                    "author": author, "outcome": "cancelled", "reason": reason,
                    "timestamp": time.time(),
                })
                strategy.update(owner=None, status="registered", updated_at=time.time())
                strategy.pop("paused_from", None)
                released.append(strategy["strategy_id"])
            if released:
                self._event(state, "author_claims_released", author=author, strategies=released, reason=reason)
        return released

    def emit_candidate(
        self, forum_dir: 'Path',
        strategy_id: 'str',
        author: 'str',
        commit_sha: 'str',
        decl: 'str' = "",
        notes: 'str' = "",
        supersedes: 'str' = "",
    ) -> 'dict':
        with self.transaction(forum_dir) as state:
            strategy = state["strategies"].get(strategy_id)
            if not strategy:
                raise ValueError(f"unknown strategy '{strategy_id}'")
            participants = strategy.get("assistants", {})
            is_participant = strategy.get("owner") == author or author in participants
            if not is_participant or strategy.get("status") != "claimed":
                raise ValueError(
                    f"strategy '{strategy_id}' is not actively owned or assisted by {author}"
                )
            target = decl or strategy.get("decl", "")
            if not target:
                raise ValueError("decl is required for a general strategy")
            if strategy.get("decl") and strategy["decl"] != target:
                raise ValueError("candidate declaration does not match the strategy declaration")
            declaration = state["declarations"].get(target)
            if not declaration:
                raise ValueError(f"unknown prove declaration '{target}'")
            if declaration.get("status") == "solved":
                raise ValueError(f"declaration '{target}' is already solved")
            if supersedes:
                prior = state["candidates"].get(supersedes)
                if not prior or prior.get("decl") != target:
                    raise ValueError("supersedes must name a candidate for the same declaration")
                if prior["status"] not in self._TERMINAL_CANDIDATES:
                    prior["status"] = "superseded"
                    prior["superseded_by_pending"] = True
                    prior["updated_at"] = time.time()
            candidate_id = "candidate-" + uuid.uuid4().hex[:12]
            now = time.time()
            candidate = {
                "candidate_id": candidate_id,
                "decl": target,
                "strategy_id": strategy_id,
                "author": author,
                "commit_sha": commit_sha,
                "notes": notes,
                "supersedes": supersedes or None,
                "status": "submitted",
                "verification": None,
                "endorsements": [],
                "objections": [],
                "merge_attempts": 0,
                "created_at": now,
                "updated_at": now,
            }
            state["candidates"][candidate_id] = candidate
            strategy.update(status="succeeded", candidate_id=candidate_id, updated_at=now)
            declaration.update(status="candidate_pending", updated_at=now)
            paused = []
            for other in state["strategies"].values():
                if other["strategy_id"] == strategy_id or other.get("decl") != target:
                    continue
                if other.get("status") in {"registered", "claimed"}:
                    other["paused_from"] = other["status"]
                    other["status"] = "paused"
                    other["pause_reason"] = f"candidate {candidate_id} submitted"
                    other["updated_at"] = now
                    paused.append(other["strategy_id"])
            event = self._event(state, "candidate_submitted", candidate_id=candidate_id, decl=target,
                           author=author, paused_strategies=paused)
            return {"status": "submitted", "candidate": candidate, "event": event,
                    "paused_strategies": paused}

    def _recompute_candidate(self, state: 'dict', candidate: 'dict') -> 'None':
        if candidate["status"] in self._TERMINAL_CANDIDATES | {"verifying", "merging"}:
            return
        open_objections = [item for item in candidate["objections"] if item["status"] == "open"]
        if open_objections:
            candidate["status"] = "blocked"
        elif candidate.get("merge_blocker"):
            candidate["status"] = "merge_blocked"
        elif candidate["endorsements"]:
            candidate["status"] = "acceptable"
        else:
            candidate["status"] = "submitted"
        candidate["updated_at"] = time.time()

    def endorse_candidate(self, forum_dir: 'Path', candidate_id: 'str', author: 'str', review: 'str' = "") -> 'dict':
        with self.transaction(forum_dir) as state:
            candidate = state["candidates"].get(candidate_id)
            if not candidate:
                raise ValueError(f"unknown candidate '{candidate_id}'")
            if candidate["author"] == author:
                raise ValueError("candidate authors cannot endorse their own candidate")
            if candidate["status"] in self._TERMINAL_CANDIDATES | {"verifying", "merging"}:
                return {"status": "unchanged", "candidate": candidate}
            existing = next((item for item in candidate["endorsements"] if item["author"] == author), None)
            if not existing:
                candidate["endorsements"].append({
                    "author": author, "review": review, "timestamp": time.time(),
                })
            self._recompute_candidate(state, candidate)
            event = self._event(state, "candidate_endorsed", candidate_id=candidate_id,
                           decl=candidate["decl"], author=author, candidate_status=candidate["status"])
            return {"status": candidate["status"], "candidate": candidate, "event": event}

    def _unpause_strategies(self, state: 'dict', decl: 'str', reason: 'str') -> 'list[str]':
        unpaused = []
        for strategy in state["strategies"].values():
            if strategy.get("decl") != decl or strategy.get("status") != "paused":
                continue
            strategy["status"] = strategy.pop("paused_from", "registered")
            strategy["resume_reason"] = reason
            strategy["updated_at"] = time.time()
            unpaused.append(strategy["strategy_id"])
        return unpaused

    def object_candidate(
        self, forum_dir: 'Path',
        candidate_id: 'str',
        author: 'str',
        reason: 'str',
        evidence: 'str' = "",
        evidence_artifact_id: 'str' = "",
        evidence_sha256: 'str' = "",
        evidence_bytes: 'int' = 0,
    ) -> 'dict':
        if not reason.strip():
            raise ValueError("reason is required")
        with self.transaction(forum_dir) as state:
            candidate = state["candidates"].get(candidate_id)
            if not candidate:
                raise ValueError(f"unknown candidate '{candidate_id}'")
            if candidate["author"] == author:
                raise ValueError("candidate authors cannot object to their own candidate")
            if candidate["status"] in self._TERMINAL_CANDIDATES | {"verifying", "merging"}:
                return {"status": "unchanged", "candidate": candidate}
            objection_id = "objection-" + uuid.uuid4().hex[:12]
            candidate["objections"].append({
                "objection_id": objection_id,
                "author": author,
                "reason": reason,
                "evidence": evidence,
                "evidence_artifact_id": evidence_artifact_id or None,
                "evidence_sha256": evidence_sha256 or None,
                "evidence_bytes": evidence_bytes or 0,
                "status": "open",
                "timestamp": time.time(),
            })
            self._recompute_candidate(state, candidate)
            unpaused = self._unpause_strategies(state, candidate["decl"], f"candidate {candidate_id} objected")
            state["declarations"][candidate["decl"]].update(status="unresolved", updated_at=time.time())
            event = self._event(state, "candidate_objected", candidate_id=candidate_id,
                           objection_id=objection_id, decl=candidate["decl"], author=author,
                           unpaused_strategies=unpaused)
            return {"status": "blocked", "candidate": candidate, "event": event,
                    "unpaused_strategies": unpaused}

    def resolve_objection(
        self, forum_dir: 'Path',
        candidate_id: 'str',
        objection_id: 'str',
        author: 'str',
        resolution: 'str',
    ) -> 'dict':
        with self.transaction(forum_dir) as state:
            candidate = state["candidates"].get(candidate_id)
            if not candidate:
                raise ValueError(f"unknown candidate '{candidate_id}'")
            objection = next((item for item in candidate["objections"]
                               if item["objection_id"] == objection_id), None)
            if not objection:
                raise ValueError(f"unknown objection '{objection_id}'")
            if objection["author"] != author:
                raise ValueError("only the objector can resolve this objection")
            if objection["status"] == "resolved":
                return {"status": candidate["status"], "candidate": candidate}
            objection.update(status="resolved", resolution=resolution, resolved_at=time.time())
            self._recompute_candidate(state, candidate)
            if candidate["status"] in {"submitted", "acceptable", "merge_blocked"}:
                state["declarations"][candidate["decl"]].update(
                    status="candidate_pending", updated_at=time.time()
                )
            event = self._event(state, "candidate_objection_resolved", candidate_id=candidate_id,
                           objection_id=objection_id, decl=candidate["decl"], author=author,
                           candidate_status=candidate["status"])
            return {"status": candidate["status"], "candidate": candidate, "event": event}

    @staticmethod
    def _merge_binding(declaration):
        """Bind the original goal and its dependencies. Exclude the result of the merge."""
        return {key: value for key, value in declaration.items()
                if key not in {"status", "accepted_candidate", "merged_commit", "updated_at"}}

    def _require_merge_binding(self, op, candidate, state):
        """Check the original goal. After publication also check every new import scope."""
        rows = state["declarations"]
        binding = self._merge_binding(rows[candidate["decl"]])
        scopes = op.get("dependency_files")
        if candidate["status"] == "merged" and scopes is not None:
            missing = object()
            if (op["phase"] != "recorded" or state.get("dependency_base") != op["after"]
                    or any(row.get("dependency_files", missing) != scopes.get(row["file"], missing)
                           for row in rows.values())):
                raise ValueError("Recorded Prove dependencies changed during recovery")
            # Publication replaced this one input. Check all other inputs in the live state.
            binding.pop("dependency_files", None)
            if "original_dependency_files" in op:
                binding["dependency_files"] = op["original_dependency_files"]
        integration.require(op, "prove", candidate, binding)

    def integrate(self, root, forum_dir, candidate_id, author):
        """Hold the project lock from candidate reservation to publication."""
        path = forum_dir / "prove-integration.json"

        def reserved():
            candidate = self.load_state(forum_dir)["candidates"].get(candidate_id)
            if candidate and candidate["status"] in {"verifying", "merging"}:
                return {"status": "verifying", "candidate": candidate, "conflict": True}

        with worktree._candidate_lock(root, reserved) as conflict:
            if conflict:
                return conflict, None
            self._recover_merge(root, forum_dir, path)

            def prepare(candidate, declaration, state_sha):
                scope = ({"original_dependency_files": declaration["dependency_files"]}
                         if "dependency_files" in declaration else {})
                return integration.prepare(root, path, "prove", worktree.main_commit(root), candidate,
                                           binding=self._merge_binding(declaration), author=author, **scope,
                                           state_sha=state_sha, attempt=candidate.get("merge_attempts", 0) + 1)

            started = self.begin_merge(forum_dir, candidate_id, author, prepare=prepare)
            if started.get("idempotent") or started.get("conflict"):
                return started, None
            op = started["operation"]
            candidate = started["candidate"]
            declaration = self.load_state(forum_dir)["declarations"][candidate["decl"]]
            integration.require(op, "prove", candidate, self._merge_binding(declaration))
            try:
                merged = worktree._sync_candidate(root, candidate, declaration, (path, op))
            except Exception as exc:
                if integration.position(root, op) != "before":
                    raise
                merged = {"ok": False, "error": f"candidate merge raised: {exc}"}
            return self._record_merge(root, forum_dir, path, op, merged), merged

    def _record_merge(self, root, forum_dir, path, op, merged):
        """Confirm the Git result and its evidence before the state transaction."""
        if merged.get("ok"):
            if integration.position(root, op) != "after" or merged["main_sha"] != worktree.main_commit(root):
                raise ValueError("Prove commit does not match the verified candidate")
            integration.verify_artifacts(root, op)
            if op["phase"] != "recorded":
                integration.advance(path, op, "recorded", after=merged["main_sha"])
        elif op["phase"] != "rejected":
            integration.advance(path, op, "rejected", rejection=merged)
        finished = self.finish_merge(
            forum_dir,
            op["candidate_id"],
            success=bool(merged.get("ok")),
            blocked=bool(merged.get("blocked")),
            blocker=(
                {
                    "kind": merged.get("blocker_kind", "integration_blocked"),
                    "message": merged.get("error", ""),
                    "main_sha": merged.get("main_sha", ""),
                    "git_status": merged.get("git_status", []),
                }
                if merged.get("blocked") else None
            ),
            author=op["author"],
            main_sha=merged.get("main_sha", ""),
            error=merged.get("error", ""),
            build=merged.get("build"),
            verification=merged.get("verification"),
            operation=op,
        )
        integration.advance(path, op, "complete" if merged.get("ok") else "restored")
        return finished

    def recover_integration(self, root, forum_dir):
        """Resolve an interrupted merge before a new run can replace the saved state."""
        path = forum_dir / "prove-integration.json"
        if path.exists() or path.is_symlink():
            with worktree._merge_lock(root):
                self._recover_merge(root, forum_dir, path)

    @staticmethod
    def _require_reservation(op, candidate, state):
        """Check the reservation before any Git or state change."""
        if (candidate.get("merge_attempts") != op["attempt"] or candidate.get("last_merge_by") != op["author"]
                or candidate["status"] == "verifying" and
                (candidate.get("merging_by") != op["author"] or state.get("main_sha") != op["state_sha"])):
            raise ValueError("Prove reservation no longer matches the saved operation")

    def _recover_merge(self, root, forum_dir, path):
        """Restore an exact staged change or record the verified commit once."""
        op = integration.load(path)
        if not op:
            return
        with trial.observe("recovery"):
            self._recover_pending(root, forum_dir, path, op)

    def _recover_pending(self, root, forum_dir, path, op):
        """Check the interrupted operation before you restore or record the result."""
        state = self.load_state(forum_dir)
        candidate = state["candidates"].get(op["candidate_id"])
        if not candidate or candidate["decl"] not in state["declarations"]:
            raise ValueError("Missing Prove candidate or declaration during recovery")
        self._require_merge_binding(op, candidate, state)
        attempt = candidate.get("merge_attempts", 0)
        if op["phase"] == "prepared" and attempt + 1 == op["attempt"]:
            # The reservation did not reach the state file. No Git operation started.
            integration.advance(path, op, "restored")
            return
        self._require_reservation(op, candidate, state)
        if op["phase"] == "rejected":
            merged = op["rejection"]
        elif (position := integration.position(root, op)) == "after":
            merged = dict(ok=True, main_sha=worktree.main_commit(root), previous_main_sha=op["before"],
                          build=op["build"], verification=op["verification"])
        else:
            if op["phase"] == "recorded" or candidate["status"] != "verifying":
                raise ValueError("Cannot restore a recorded Prove merge")
            if op["phase"] == "verified":
                integration.verify_artifacts(root, op)
            if position == "applied":
                integration.restore(root, op)
            merged = dict(ok=False, blocked=True, blocker_kind="interrupted_merge",
                          main_sha=op["before"], error="Prove merge interrupted before commit")
        self._record_merge(root, forum_dir, path, op, merged)

    def begin_merge(self, forum_dir: 'Path', candidate_id: 'str', author: 'str', *, prepare=None) -> 'dict':
        """Atomically reserve a submitted candidate for mechanical review and merge."""
        with self.transaction(forum_dir) as state:
            candidate = state["candidates"].get(candidate_id)
            if not candidate:
                raise ValueError(f"unknown candidate '{candidate_id}'")
            if candidate["status"] == "merged":
                return {"status": "merged", "candidate": candidate, "idempotent": True}
            if candidate["status"] in {"verifying", "merging"}:
                return {"status": "verifying", "candidate": candidate, "conflict": True}
            if candidate["status"] not in {"submitted", "acceptable", "merge_blocked"}:
                raise ValueError(f"candidate '{candidate_id}' is not ready for mechanical review")
            reservation = {}
            if prepare:
                declaration = state["declarations"][candidate["decl"]]
                reservation["operation"] = prepare(candidate, declaration, state.get("main_sha"))
            previous_status = candidate["status"]
            candidate.update(
                status="verifying",
                merging_by=author,
                last_merge_by=author,
                merge_attempts=int(candidate.get("merge_attempts", 0)) + 1,
                updated_at=time.time(),
            )
            candidate.pop("merge_blocker", None)
            event = self._event(state, "candidate_verification_started", candidate_id=candidate_id,
                           decl=candidate["decl"], author=author,
                           attempt=candidate["merge_attempts"], retry=previous_status == "merge_blocked")
            return {"status": "verifying", "candidate": candidate, "event": event, **reservation}

    def finish_merge(
        self, forum_dir: 'Path',
        candidate_id: 'str',
        *,
        success: 'bool',
        blocked: 'bool' = False,
        blocker: 'dict | None' = None,
        author: 'str' = "",
        main_sha: 'str' = "",
        error: 'str' = "",
        build: 'dict | None' = None,
        verification: 'dict | None' = None,
        operation=None,
    ) -> 'dict':
        with self.transaction(forum_dir) as state:
            candidate = state["candidates"].get(candidate_id)
            if not candidate:
                raise ValueError(f"unknown candidate '{candidate_id}'")
            if operation:
                declaration = state["declarations"][candidate["decl"]]
                self._require_merge_binding(operation, candidate, state)
                self._require_reservation(operation, candidate, state)
                if candidate["status"] == "merged":
                    if (not success or candidate["merged_commit"] != main_sha or state["main_sha"] != main_sha
                            or declaration["accepted_candidate"] != candidate_id or declaration["status"] != "solved"
                            or declaration["merged_commit"] != main_sha or candidate.get("verification") != verification
                            or candidate.get("merge_build") != build):
                        raise ValueError("Recorded Prove result changed during recovery")
                elif not success and candidate["status"] == ("merge_blocked" if blocked else "failed"):
                    return {"status": candidate["status"], "candidate": candidate, "idempotent": True}
                elif candidate["status"] != "verifying":
                    raise ValueError("Prove candidate is no longer reserved")
            if candidate["status"] == "merged":
                return {"status": "merged", "candidate": candidate, "idempotent": True}
            decl = candidate["decl"]
            merge_author = author or candidate.get("merging_by", "")
            if build:
                candidate["merge_build"] = build
            if verification:
                candidate["verification"] = verification
            if blocked:
                merge_blocker = {
                    **(blocker or {}),
                    "blocked_at": time.time(),
                    "blocked_by": merge_author,
                }
                candidate.update(
                    status="merge_blocked",
                    merging_by=None,
                    last_merge_by=merge_author,
                    merge_blocker=merge_blocker,
                    updated_at=time.time(),
                )
                state["declarations"][decl].update(
                    status="candidate_pending", updated_at=time.time()
                )
                event = self._event(
                    state,
                    "candidate_merge_blocked",
                    candidate_id=candidate_id,
                    decl=decl,
                    author=merge_author,
                    blocker=merge_blocker,
                )
                return {
                    "status": "merge_blocked",
                    "candidate": candidate,
                    "event": event,
                }
            if success:
                candidate.update(
                    status="merged",
                    merging_by=None,
                    last_merge_by=merge_author,
                    merged_commit=main_sha,
                    updated_at=time.time(),
                )
                candidate.pop("merge_blocker", None)
                declaration = state["declarations"][decl]
                declaration.update(status="solved", accepted_candidate=candidate_id,
                                   merged_commit=main_sha, updated_at=time.time())
                state["main_sha"] = main_sha
                # Replay the exact import scopes from the checked revision after an interruption.
                scopes = (operation or {}).get("dependency_files")
                if scopes is not None:
                    state["dependency_base"] = main_sha
                    for item in state["declarations"].values():
                        if item["file"] in scopes:
                            item["dependency_files"] = scopes[item["file"]]
                        else:
                            item.pop("dependency_files", None)
                cancelled = []
                for strategy in state["strategies"].values():
                    if strategy.get("decl") != decl or strategy.get("strategy_id") == candidate["strategy_id"]:
                        continue
                    if strategy.get("status") not in {"incorrect", "succeeded", "cancelled"}:
                        strategy.update(status="cancelled", owner=None,
                                        cancel_reason=f"candidate {candidate_id} merged",
                                        updated_at=time.time())
                        cancelled.append(strategy["strategy_id"])
                for other in state["candidates"].values():
                    if (other["candidate_id"] != candidate_id and other.get("decl") == decl
                            and other.get("status") not in self._TERMINAL_CANDIDATES):
                        other.update(status="superseded", superseded_by=candidate_id,
                                     updated_at=time.time())
                event = self._event(
                    state,
                    "candidate_merged",
                    candidate_id=candidate_id,
                    decl=decl,
                    main_sha=main_sha,
                    cancelled_strategies=cancelled,
                    build_artifact_id=(build or {}).get("artifact_id"),
                    build_returncode=(build or {}).get("returncode"),
                    verification_artifact_id=(verification or {}).get("artifact_id"),
                    verification_status=(verification or {}).get("status"),
                )
                return {"status": "merged", "candidate": candidate, "event": event,
                        "cancelled_strategies": cancelled}
            candidate.update(
                status="failed", merging_by=None, last_merge_by=merge_author,
                merge_error=error, updated_at=time.time()
            )
            candidate.pop("merge_blocker", None)
            state["declarations"][decl].update(status="unresolved", updated_at=time.time())
            unpaused = self._unpause_strategies(state, decl, f"candidate {candidate_id} merge failed")
            event_kind = (
                "candidate_verification_failed" if verification else "candidate_merge_failed"
            )
            event = self._event(
                state,
                event_kind,
                candidate_id=candidate_id,
                decl=decl,
                error=error,
                unpaused_strategies=unpaused,
                build_artifact_id=(build or {}).get("artifact_id"),
                build_returncode=(build or {}).get("returncode"),
                verification_artifact_id=(verification or {}).get("artifact_id"),
                verification_status=(verification or {}).get("status"),
            )
            return {"status": "failed", "candidate": candidate, "event": event,
                    "unpaused_strategies": unpaused}

    def record_sync(self, forum_dir: 'Path', author: 'str', main_sha: 'str', released: 'list[str]') -> 'dict':
        with self.transaction(forum_dir) as state:
            event = self._event(state, "worktree_synced", author=author, main_sha=main_sha,
                           released_strategies=released)
            return {"status": "synced", "author": author, "main_sha": main_sha, "event": event}

    def apply_critic_reopens(self, forum_dir: 'Path', requested: 'object') -> 'dict':
        """Reopen solved declarations named by a structured critic verdict.

    Critic output is model-authored, so malformed or stale entries are rejected without
    mutating unrelated goals. Accepted source remains in Git for the next candidate to repair.
    """
        if not isinstance(requested, list):
            return {"reopened": [], "rejected": [{"reason": "reopen must be a list"}]}

        reopened: 'list[dict]' = []
        rejected: 'list[dict]' = []
        with self.transaction(forum_dir) as state:
            for raw in requested:
                if not isinstance(raw, dict):
                    rejected.append({"entry": raw, "reason": "reopen entry must be an object"})
                    continue
                decl = str(raw.get("decl") or "").strip()
                candidate_id = str(raw.get("candidate_id") or "").strip()
                reason = str(raw.get("reason") or "").strip()
                declaration = state.get("declarations", {}).get(decl)
                if not decl or declaration is None:
                    rejected.append({"entry": raw, "reason": f"unknown declaration '{decl}'"})
                    continue
                if not reason:
                    rejected.append({"entry": raw, "reason": "reopen reason is required"})
                    continue
                if declaration.get("status") != "solved":
                    rejected.append({"entry": raw, "reason": f"declaration '{decl}' is not solved"})
                    continue

                accepted_id = declaration.get("accepted_candidate") or ""
                if candidate_id and candidate_id != accepted_id:
                    rejected.append({
                        "entry": raw,
                        "reason": f"candidate '{candidate_id}' is not the accepted candidate for '{decl}'",
                    })
                    continue
                candidate_id = candidate_id or accepted_id
                candidate = state.get("candidates", {}).get(candidate_id) if candidate_id else None
                if candidate_id and candidate is None:
                    rejected.append({"entry": raw, "reason": f"unknown candidate '{candidate_id}'"})
                    continue

                now = time.time()
                if candidate is not None:
                    candidate.update(
                        status="rejected",
                        critic_rejection_reason=reason,
                        rejected_at=now,
                        updated_at=now,
                    )
                declaration.update(
                    status="unresolved",
                    accepted_candidate=None,
                    merged_commit=None,
                    critic_rejection_reason=reason,
                    updated_at=now,
                )
                event = self._event(
                    state,
                    "critic_reopened",
                    decl=decl,
                    candidate_id=candidate_id,
                    reason=reason,
                )
                reopened.append({
                    "decl": decl,
                    "candidate_id": candidate_id,
                    "reason": reason,
                    "event_id": event["event_id"],
                })
        return {"reopened": reopened, "rejected": rejected}

    def all_solved(self, state: 'dict') -> 'bool':
        declarations = state.get("declarations", {})
        return bool(declarations) and all(item.get("status") == "solved" for item in declarations.values())

    def events_after(self, state: 'dict', timestamp: 'float') -> 'list[dict]':
        return [event for event in state.get("events", []) if event.get("timestamp", 0) > timestamp]


prove_state = State()


class SourceScanError(ValueError):
    """Source cannot be safely classified; candidate review must fail closed."""


class Contract:
    """Check the source and the kernel data for Prove targets."""

    uuid = uuid
    json = json
    __file__ = __file__
    SourceScanError = SourceScanError
    _FORBIDDEN = re.compile(r'(sorry|admit|axiom|native_decide)')
    _RAW_START = re.compile(r'r(#+)?"')
    _CHAR = re.compile(r"'(?:[^'\\\n]|\\(?:x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|.))'")
    _DIRECT_INTERPOLATION = re.compile(
        r'\b(?:dbg_trace|throwNamedError(?:At)?|logNamed(?:Error|Warning)(?:At)?)\b|Macro\.trace\b'
    )

    def _identifier_char(self, char: 'str') -> 'bool':
        r"""Lean 4.28 `isIdRest`; Python's Unicode `\w` is not equivalent."""
        if not char:
            return False
        cp = ord(char)
        return (
            'a' <= char <= 'z' or 'A' <= char <= 'Z' or '0' <= char <= '9'
            or char in "_'!?"
            or (0x3B1 <= cp <= 0x3C9 and cp != 0x3BB)
            or (0x391 <= cp <= 0x3A9 and cp not in (0x3A0, 0x3A3))
            or 0x3CA <= cp <= 0x3FB or 0x1F00 <= cp <= 0x1FFE
            or 0x2100 <= cp <= 0x214F or 0x1D49C <= cp <= 0x1D59F
            or (0xC0 <= cp <= 0xFF and cp not in (0xD7, 0xF7))
            or 0x100 <= cp <= 0x17F or 0x2080 <= cp <= 0x2089
            or 0x2090 <= cp <= 0x209C or 0x1D62 <= cp <= 0x1D6A or cp == 0x2C7C
        )

    def _identifier_first(self, char: 'str') -> 'bool':
        if not char:
            return False
        cp = ord(char)
        return self._identifier_char(char) and not (
            '0' <= char <= '9' or char in "'!?" or 0x2080 <= cp <= 0x2089
            or 0x2090 <= cp <= 0x209C or 0x1D62 <= cp <= 0x1D6A or cp == 0x2C7C
        )

    def _forbidden_matches(self, text: 'str'):
        for match in self._FORBIDDEN.finditer(text):
            before = text[match.start() - 1] if match.start() else ''
            after = text[match.end()] if match.end() < len(text) else ''
            before_dot_ident = (before == '.' and match.start() >= 2
                                and (self._identifier_char(text[match.start() - 2])
                                     or text[match.start() - 2] == '»'))
            after_dot_ident = (after == '.' and match.end() + 1 < len(text)
                               and (self._identifier_first(text[match.end() + 1])
                                    or text[match.end() + 1] == '«'))
            if not (self._identifier_char(before) or self._identifier_char(after) or before_dot_ident or after_dot_ident):
                yield match

    def _code_mask(self, source: 'str') -> 'bytearray':
        """Return one for executable source characters and zero for lexical trivia.

    Interpolated string expressions and quotation code are recursively scanned.
    Ambiguous custom interpolated-string contexts containing a forbidden token
    fail closed rather than treating a possible expression as ordinary text.
    """
        mask = bytearray(b'\1') * len(source)
        n = len(source)

        def hide(start: 'int', end: 'int') -> 'None':
            mask[start:end] = b'\0' * (end - start)

        def block(i: 'int') -> 'int':
            start = i
            depth = 1
            i += 2
            while i < n and depth:
                pair = source[i:i + 2]
                if pair == '/-':
                    depth += 1; i += 2
                elif pair == '-/':
                    depth -= 1; i += 2
                else:
                    i += 1
            if depth:
                raise SourceScanError('unterminated Lean block comment')
            hide(start, i)
            return i

        def interp_prefix(i: 'int') -> 'bool':
            # Bound lookback; an unknown long-distance custom interpolation with a
            # forbidden token is rejected by the ambiguous-string check below.
            prefix = source[max(0, i - 512):i].rstrip()
            if prefix.endswith('!'):
                return True
            # These built-in commands accept a bare interpolated string argument.
            return bool(self._DIRECT_INTERPOLATION.search(prefix.rsplit('\n', 1)[-1]))

        def string(i: 'int', interpolated: 'bool') -> 'int':
            start = i
            i += 1
            chunk = i
            while i < n:
                if source[i] == '\\':
                    if i + 1 >= n:
                        raise SourceScanError('unterminated Lean string escape')
                    i += 2
                elif source[i] == '"':
                    hide(chunk, i + 1)
                    if not interpolated:
                        literal = source[start + 1:i]
                        # A parser extension can use even a bare string as an
                        # interpolated string. Its grammar is not available to this
                        # lexical pass, so ambiguous forbidden-token splices fail closed.
                        cursor = 0
                        while cursor < len(literal):
                            if literal[cursor] == '\\':
                                cursor += 2
                            elif literal[cursor] == '{':
                                if any(match.start() > cursor for match in self._forbidden_matches(literal)):
                                    raise SourceScanError('ambiguous interpolated string containing a forbidden token')
                                cursor += 1
                            else:
                                cursor += 1
                    return i + 1
                elif source[i] == '{' and interpolated:
                    hide(chunk, i + 1)
                    i = code(i + 1, interpolation=True)
                    chunk = i
                else:
                    i += 1
            raise SourceScanError('unterminated Lean string')

        def code(i: 'int', interpolation: 'bool' = False) -> 'int':
            braces = 0
            while i < n:
                pair = source[i:i + 2]
                ch = source[i]
                if pair == '/-':
                    i = block(i)
                elif pair == '--':
                    end = source.find('\n', i)
                    end = n if end < 0 else end
                    hide(i, end); i = end
                elif pair == '-/':
                    raise SourceScanError('unmatched Lean block comment terminator')
                elif ch == '«':
                    end = source.find('»', i + 1)
                    if end < 0:
                        raise SourceScanError('unterminated escaped Lean identifier')
                    hide(i, end + 1); i = end + 1
                elif ch == 'r' and (i == 0 or not self._identifier_char(source[i - 1])):
                    raw = self._RAW_START.match(source, i)
                    if raw:
                        terminator = '"' + (raw.group(1) or '')
                        end = source.find(terminator, raw.end())
                        if end < 0:
                            raise SourceScanError('unterminated Lean raw string')
                        end += len(terminator)
                        hide(i, end); i = end
                    else:
                        i += 1
                elif ch == "'" and (i == 0 or not self._identifier_char(source[i - 1])):
                    char = self._CHAR.match(source, i)
                    if char:
                        hide(i, char.end()); i = char.end()
                    elif i + 1 < n and (source[i + 1] == '\\' or source[i + 1].isalnum()):
                        raise SourceScanError('unsupported or malformed Lean character literal')
                    else:
                        # Apostrophes also occur in syntax quotations and identifiers.
                        # Keep unclassified cases visible to the forbidden-token scan.
                        i += 1
                elif ch == '"':
                    hide(i, i + 1)
                    i = string(i, interp_prefix(i))
                elif interpolation and ch == '{':
                    braces += 1; i += 1
                elif interpolation and ch == '}':
                    if braces == 0:
                        hide(i, i + 1)
                        return i + 1
                    braces -= 1; i += 1
                else:
                    i += 1
            if interpolation:
                raise SourceScanError('unterminated Lean string interpolation')
            return i

        code(0)
        return mask

    def newly_forbidden(self, old: 'str', new: 'str') -> 'set[str]':
        """Find candidate tokens not mapped to unchanged executable base spans."""
        old_mask = self._code_mask(old)
        new_mask = self._code_mask(new)
        matches = [match for match in self._forbidden_matches(new)
                   if all(new_mask[match.start():match.end()])]
        if not matches:
            return set()
        # Only whole unchanged lines qualify for reuse. This is conservative for
        # edited lines and detects comment-delimiter edits exposing later lines.
        # The default popular-line cutoff bounds repeated-line matching work.
        old_lines, new_lines = old.splitlines(keepends=True), new.splitlines(keepends=True)
        old_offsets, new_offsets = [], []
        offset = 0
        for line in old_lines:
            old_offsets.append(offset); offset += len(line)
        offset = 0
        for line in new_lines:
            new_offsets.append(offset); offset += len(line)
        mapping = {}
        # A complete unchanged old file embedded in the new file is common when
        # headers/footers are added. Locate it in linear time even if every line is
        # identical, avoiding quadratic matching or popular-line false positives.
        embedded = new.find(old) if old else -1
        if embedded >= 0:
            first = bisect.bisect_left(new_offsets, embedded)
            if first < len(new_offsets) and new_offsets[first] == embedded:
                for index, line in enumerate(old_lines):
                    if first + index >= len(new_lines) or new_lines[first + index] != line:
                        break
                    mapping[first + index] = index
        prefix = 0
        while prefix < min(len(old_lines), len(new_lines)) and old_lines[prefix] == new_lines[prefix]:
            mapping[prefix] = prefix
            prefix += 1
        old_end, new_end = len(old_lines), len(new_lines)
        while old_end > prefix and new_end > prefix and old_lines[old_end - 1] == new_lines[new_end - 1]:
            old_end -= 1; new_end -= 1
            mapping[new_end] = old_end
        for kind, old_start, old_stop, new_start, _ in difflib.SequenceMatcher(
                None, old_lines[prefix:old_end], new_lines[prefix:new_end]).get_opcodes():
            if kind == 'equal':
                mapping.update((prefix + new_start + index, prefix + old_start + index)
                               for index in range(old_stop - old_start))
        found = set()
        for match in matches:
            start, end = match.span()
            line = bisect.bisect_right(new_offsets, start) - 1
            unchanged = False
            if line in mapping and end <= new_offsets[line] + len(new_lines[line]):
                prior = old_offsets[mapping[line]] + start - new_offsets[line]
                unchanged = all(old_mask[prior:prior + end - start])
            if not unchanged:
                found.add(match.group(1))
        return found

    def _git_blobs(self, root: 'Path', specs: 'list[str]') -> 'list[str | None]':
        if any('\n' in spec or '\r' in spec for spec in specs):
            raise SourceScanError('unsupported newline in Lean file path')
        try:
            result = subprocess.run(['git', '-C', str(root), 'cat-file', '--batch'],
                                    input=('\n'.join(specs) + '\n').encode(), capture_output=True, check=True)
            data = result.stdout
            pos = 0
            blobs = []
            for _ in specs:
                end = data.index(b'\n', pos)
                header = data[pos:end]; pos = end + 1
                if header.endswith(b' missing'):
                    blobs.append(None); continue
                fields = header.split()
                if len(fields) != 3 or fields[1] != b'blob':
                    raise SourceScanError('Lean path does not reference a Git blob')
                size = int(fields[2])
                content = data[pos:pos + size]
                if len(content) != size or data[pos + size:pos + size + 1] != b'\n':
                    raise SourceScanError('invalid Git blob stream')
                blobs.append(content.decode('utf-8'))
                pos += size + 1
            return blobs
        except (OSError, subprocess.SubprocessError, UnicodeError, ValueError, IndexError) as exc:
            if isinstance(exc, SourceScanError):
                raise
            raise SourceScanError(f'cannot read exact Lean source: {type(exc).__name__}') from exc

    def scan_git_sources(self, root: 'Path', base: 'str', candidate: 'str | None' = None) -> 'list[str]':
        """Scan staged Lean files, or an immutable candidate commit for audit tests."""
        command = ['git', '-C', str(root), 'diff', '--name-only', '-z', '--no-renames', '--diff-filter=AM']
        command += ['--cached', base] if candidate is None else [base, candidate]
        try:
            raw = subprocess.check_output(command)
            paths = [part.decode('utf-8') for part in raw.split(b'\0') if part and part.endswith(b'.lean')]
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise SourceScanError(f'cannot enumerate changed Lean source: {type(exc).__name__}') from exc
        if not paths:
            return []
        # A Git symlink blob contains a path, not the Lean bytes that the build
        # follows. Refuse such changed sources rather than inspecting the wrong text.
        try:
            base_tree = subprocess.check_output(['git', '-C', str(root), 'ls-tree', '-r', '-z', base])
            if candidate is None:
                candidate_tree = subprocess.check_output(['git', '-C', str(root), 'ls-files', '--stage', '-z'])
            else:
                candidate_tree = subprocess.check_output(['git', '-C', str(root), 'ls-tree', '-r', '-z', candidate])
            def modes(data: 'bytes') -> 'dict[str, str]':
                result = {}
                for entry in data.split(b'\0'):
                    if entry:
                        metadata, name = entry.split(b'\t', 1)
                        result[name.decode('utf-8')] = metadata.split()[0].decode('ascii')
                return result
            old_modes, new_modes = modes(base_tree), modes(candidate_tree)
            for path in paths:
                if new_modes.get(path) not in {'100644', '100755'} or old_modes.get(path, '100644') not in {'100644', '100755'}:
                    raise SourceScanError(f'Lean source is not a regular Git file: {path}')
        except (OSError, subprocess.SubprocessError, UnicodeError, ValueError) as exc:
            if isinstance(exc, SourceScanError):
                raise
            raise SourceScanError(f'cannot inspect Lean file modes: {type(exc).__name__}') from exc
        specs = []
        for path in paths:
            specs += [f'{base}:{path}', f'{candidate}:{path}' if candidate else f':{path}']
        blobs = self._git_blobs(root, specs)
        forbidden = set()
        for index, path in enumerate(paths):
            old, new = blobs[index * 2:index * 2 + 2]
            if new is None:
                raise SourceScanError(f'changed Lean file is missing from candidate: {path}')
            try:
                forbidden.update(self.newly_forbidden(old or '', new))
            except SourceScanError as exc:
                raise SourceScanError(f'{path}: {exc}') from exc
        return sorted(forbidden)

    _LEGACY_FIELDS = {'decl', 'level_params', 'type'}
    _MODULE_FIELDS = _LEGACY_FIELDS | {'module', 'origins'}
    _CONTRACT_FIELDS = (_LEGACY_FIELDS, _MODULE_FIELDS, _MODULE_FIELDS | {'bindings'})

    def _digest(self, payload: 'dict') -> 'str':
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':'),
                                         ensure_ascii=False).encode()).hexdigest()

    def _valid_name(self, value: 'object') -> 'bool':
        """Validate the existing Lean Name encoding without interpreting a type."""
        pending = [value]
        while pending:
            node = pending.pop()
            if not isinstance(node, list) or not node:
                return False
            if node[0] == 'anonymous':
                if len(node) != 1:
                    return False
            elif node[0] == 'str':
                if len(node) != 3 or not isinstance(node[2], str):
                    return False
                pending.append(node[1])
            elif node[0] == 'num':
                if len(node) != 3 or type(node[2]) is not int or node[2] < 0:
                    return False
                pending.append(node[1])
            else:
                return False
        return True

    def _payload(self, value: 'dict', decl: 'str') -> 'dict':
        if not isinstance(value, dict) or set(value) not in self._CONTRACT_FIELDS:
            raise ValueError('invalid structural prove target contract')
        if (not isinstance(decl, str) or not decl or value['decl'] != decl
                or not isinstance(value['level_params'], list) or not isinstance(value['type'], list)):
            raise ValueError('structural prove target contract does not match declaration')
        if 'module' in value:
            if not isinstance(value['module'], str) or not value['module'].strip():
                raise ValueError('invalid owning module in structural prove target contract')
            if not isinstance(value['origins'], list):
                raise ValueError('invalid constant origins in structural prove target contract')
            seen = set()
            for origin in value['origins']:
                if (not isinstance(origin, dict) or set(origin) != {'name', 'module'}
                        or not self._valid_name(origin['name']) or origin['name'] == ['anonymous']
                        or (origin['module'] is not None and (
                            not isinstance(origin['module'], str) or not origin['module'].strip()))):
                    raise ValueError('invalid constant origin in structural prove target contract')
                identity = json.dumps(origin['name'], separators=(',', ':'), ensure_ascii=False)
                if identity in seen:
                    raise ValueError('duplicate constant origin in structural prove target contract')
                seen.add(identity)
            bindings = value.get('bindings', [])
            if not isinstance(bindings, list):
                raise ValueError('invalid frozen project definitions')
            for item in bindings:
                if (not isinstance(item, dict)
                        or set(item) != {'name', 'type', 'level_params', 'constructors', 'value'}
                        or not self._valid_name(item['name']) or item['name'] == ['anonymous']
                        or not all(isinstance(item[key], list) for key in ('type', 'level_params', 'constructors'))
                        or (item['value'] is not None and not isinstance(item['value'], list))):
                    raise ValueError('invalid frozen project definition')
        return dict(value)

    def freeze_contract(self, value: 'dict', decl: 'str') -> 'dict':
        payload = self._payload(value, decl)
        return {**payload, 'sha256': self._digest(payload)}

    def _validate(self, contract: 'dict', decl: 'str') -> 'dict':
        if (not isinstance(contract, dict) or 'sha256' not in contract
                or set(contract) - {'sha256'} not in self._CONTRACT_FIELDS):
            raise ValueError('missing or malformed structural prove target contract')
        payload = self._payload({key: value for key, value in contract.items() if key != 'sha256'}, decl)
        if not isinstance(contract['sha256'], str) or contract['sha256'] != self._digest(payload):
            raise ValueError('structural prove target contract digest mismatch')
        return payload

    def _merge_rows(self, rows: 'list', modules: 'list[str]') -> 'tuple[dict, dict[str, list[str]]]':
        """Keep owning-module identities and resolve edges in their original environments."""
        inventory = set(modules)
        owned = {}
        owners: 'dict[str, list[str]]' = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('invalid declaration metadata row')
            name, module = row.get('name'), row.get('module')
            if not isinstance(name, str) or not name or not isinstance(module, str) or module not in inventory:
                raise ValueError('invalid declaration name or owning module')
            identity = (module, name)
            if identity in owned:
                raise ValueError(f'duplicate declaration metadata for {module}:{name}')
            deps, dependency_modules = row.get('deps'), row.get('dependency_modules')
            if (not isinstance(deps, list) or any(not isinstance(dep, str) or not dep for dep in deps)
                    or len(deps) != len(set(deps)) or not isinstance(dependency_modules, dict)
                    or set(dependency_modules) != set(deps)):
                raise ValueError(f'invalid dependency metadata for {module}:{name}')
            if 'contract' in row:
                contract = self._payload(row['contract'], name)
                if contract.get('module', module) != module:
                    raise ValueError(f'contract owner does not match declaration {module}:{name}')
            owned[identity] = row
            owners.setdefault(name, []).append(module)
        duplicates = {name: sorted(values) for name, values in owners.items() if len(values) > 1}
        identities = {identity: (f'{identity[0]}:{identity[1]}' if identity[1] in duplicates else identity[1])
                      for identity in owned}
        if len(set(identities.values())) != len(identities):
            raise ValueError('module-qualified declaration key collision')
        kernel = {}
        for identity, row in owned.items():
            deps = []
            for name in row['deps']:
                module = row['dependency_modules'][name]
                if (not isinstance(module, str) or (module, name) not in identities
                        or 'project_imports' in row and module not in row['project_imports']):
                    raise ValueError(f'unresolved dependency {module}:{name} from {identity[0]}:{identity[1]}')
                deps.append(identities[(module, name)])
            kernel[identities[identity]] = {**row, 'deps': deps}
        return kernel, duplicates

    def _validate_owned_names(self, value: 'object', modules: 'list[str]', kernel: 'dict') -> 'dict[str, list[str]]':
        """Validate all owned constants, including names omitted from target metadata."""
        if not isinstance(value, list):
            raise ValueError('invalid complete owned-name inventory')
        inventory = set(modules)
        pairs = set()
        owners: 'dict[str, list[str]]' = {}
        for item in value:
            if not isinstance(item, dict) or set(item) != {'name', 'module'}:
                raise ValueError('invalid complete owned-name inventory entry')
            name, module = item['name'], item['module']
            if not isinstance(name, str) or not name or not isinstance(module, str) or module not in inventory:
                raise ValueError('invalid constant name or module in complete owned-name inventory')
            pair = (module, name)
            if pair in pairs:
                raise ValueError(f'duplicate owned-name inventory entry for {module}:{name}')
            pairs.add(pair)
            owners.setdefault(name, []).append(module)
        for row in kernel.values():
            if (row['module'], row['name']) not in pairs:
                raise ValueError(f'declaration is missing from owned-name inventory: {row["module"]}:{row["name"]}')
        return {name: sorted(values) for name, values in owners.items() if len(values) > 1}

    def inspect(self, project_root: 'Path', *, decl: 'str | None' = None, contract: 'dict | None' = None) -> 'tuple[dict, dict | None]':
        """Read the kernel data. Check one original contract if supplied."""
        if (decl is None) != (contract is None):
            raise ValueError('declaration and contract must be provided together')
        kernel, checks = self._inspect(project_root, {} if decl is None else {decl: contract})
        return kernel, checks.get(decl)

    def _inspect(self, project_root: Path, contracts: dict) -> tuple[dict, dict]:
        """Build all project modules once. Check each target in its own module."""
        from . import blueprint
        root = Path(project_root)
        modules = ['.'.join(path.relative_to(root).with_suffix('').parts)
                   for path in blueprint._project_lean_files(root)]
        if not modules:
            raise ValueError('no Lean modules found for prove contract inspection')
        payloads = {name: self._validate(contract, name) for name, contract in contracts.items()}
        script = Path(__file__).with_name("prove_contract.lean")
        environment = dict(os.environ)
        environment['PATH'] = environment.get('PATH', '') + os.pathsep + str(Path.home() / '.elan' / 'bin')
        try:
            # A plain `lake build` only covers default targets and their imports.
            # Keep nondefault/unreferenced project modules in the inspection scope,
            # and refresh their oleans instead of importing missing or stale output.
            with trial.build_time():
                build = subprocess.run(
                    ['lake', 'build', *(f'+{module}:olean' for module in modules)],
                    cwd=root, capture_output=True, text=True, env=environment,
                )
            if build.returncode != 0:
                output = '\n'.join(part for part in (build.stdout, build.stderr) if part)
                raise ValueError('Lean prove inspection module build failed: ' + output[-4000:])
            rows, owned, checks = [], [], {}
            project = set(modules)
            with tempfile.TemporaryDirectory(prefix='unity-prove-contract-') as temp:
                args = ['lake', 'env', 'lean', '--run', str(script), *modules, '--', '--module']
                paths = []
                if payloads:
                    input_path = Path(temp) / 'contract.json'
                    input_path.write_text(json.dumps(list(payloads.values()), ensure_ascii=False))
                    paths.append(str(input_path))
                # Release the imported environment after each module. Keep the project inventory.
                for owner in modules:
                    result = subprocess.run([*args, owner, *paths], cwd=root, capture_output=True,
                                            text=True, timeout=300, env=environment)
                    if result.returncode != 0:
                        raise ValueError('Lean prove contract inspector failed: ' + result.stderr[-2000:])
                    data = json.loads(result.stdout.strip().splitlines()[-1])
                    module_rows, names = data['declarations'], data['owned_names']
                    imports = data['project_imports']
                    if (not isinstance(module_rows, list) or not isinstance(names, list)
                            or not isinstance(imports, dict) or set(imports) != {owner}
                            or not isinstance(imports[owner], list) or owner not in imports[owner]
                            or any(not isinstance(item, str) or item not in project for item in imports[owner])
                            or len(imports[owner]) != len(set(imports[owner]))
                            or any(not isinstance(r, dict) or r.get('module') != owner
                                   for group in (module_rows, names) for r in group)):
                        raise ValueError(f'invalid inspection inventory for module {owner}')
                    for row in module_rows:
                        row['project_imports'] = imports[owner]
                    rows.extend(module_rows)
                    owned.extend(names)
                    local = data.get('signature_checks', {})
                    if not isinstance(local, dict) or local.keys() != payloads.keys():
                        raise ValueError('invalid kernel signature check result')
                    for decl, check in local.items():
                        if not isinstance(check, dict) or type(check.get('passed')) is not bool:
                            raise ValueError('invalid kernel signature check result')
                        if check.get('module') is None and not check['passed']:
                            continue  # This module did not own the target.
                        if check.get('module') != owner or decl in checks:
                            raise ValueError('kernel signature check does not identify the exact owning module')
                        checks[decl] = check
            kernel, _ = self._merge_rows(rows, modules)
            duplicates = self._validate_owned_names(owned, modules, kernel)
            if duplicates and any('module' not in payload for payload in payloads.values()):
                detail = '; '.join(f'{name} ({", ".join(owners)})' for name, owners in sorted(duplicates.items()))
                raise ValueError('legacy prove contract requires a collision-free project: ' + detail)
            for decl, payload in payloads.items():
                check = checks.setdefault(decl, {'passed': False, 'error': 'candidate declaration missing from its owning module'})
                if not check['passed']:
                    continue
                matches = [row for row in kernel.values() if row['name'] == decl
                           and ('module' not in payload or row['module'] == payload['module'])]
                if len(matches) != 1 or (check.get('module') is not None and check['module'] != matches[0]['module']):
                    raise ValueError('kernel signature check does not identify the exact owning module')
            return kernel, checks
        except (OSError, subprocess.TimeoutExpired, IndexError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f'Lean prove contract inspection failed: {type(exc).__name__}') from exc

    def check_signature(self, project_root: 'Path', decl: 'str', contract: 'dict') -> 'dict':
        """Return a kernel assignment check for an exact target and frozen contract."""
        _, check = self.inspect(project_root, decl=decl, contract=contract)
        return check

    def verify_final(self, project_root: Path, declarations: dict) -> None:
        """Recheck every solved declaration and its proof dependencies in the final build."""
        from .candidate_review import _kernel_declaration, _unsafe_dependency_closure
        from .measure import record_prove_check

        if not declarations:
            raise ValueError('missing original Prove targets')
        kernel, checks = self._inspect(project_root, {
            name: item.get('type_contract') for name, item in declarations.items()
        })
        checked = {}
        for name, item in declarations.items():
            check = checks[name]
            if not check['passed'] or check.get('error'):
                raise ValueError(f"{name}: {check.get('error') or 'target declaration type changed'}")
            target = _kernel_declaration(kernel, {**item, 'decl': name})
            if target is None or target[1].get('sorried') or target[1].get('kind') == 'axiom':
                raise ValueError(f'{name}: missing or incomplete final declaration')
            unsafe = _unsafe_dependency_closure(kernel, target[0])
            if unsafe:
                raise ValueError(f'{name}: unsafe final dependency {unsafe[0]["name"]}')
            checked[name] = target[1]
        record_prove_check(project_root, checked)


prove_contract = Contract()


class QuestionWakeups:
    # Limit pending memory and leave the cursor before any unscanned overflow.
    MAX_PENDING = 256

    def __init__(self, forum: 'Path'):
        self.forum = Path(forum)
        self.path = self.forum / 'prove-question-wakeups.json'
        try:
            data = json.loads(self.path.read_text())
            self.cursor = int(data['cursor'])
            self.anchor = data['anchor']
            self.pending = data['pending']
            if self.cursor < 0 or not isinstance(self.pending, list):
                raise ValueError('invalid cursor')
        except FileNotFoundError:
            self.cursor, self.anchor, self.pending = 0, None, []
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            raise RuntimeError(f'invalid Prove question wakeup state: {self.path}') from exc
        self.signature = None
        self.posts = []
        self.answered = set()

    def _save(self):
        self.forum.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.prove-question-wakeups-', dir=self.forum)
        try:
            with os.fdopen(fd, 'w') as handle:
                json.dump({'cursor': self.cursor, 'anchor': self.anchor,
                           'pending': self.pending}, handle)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _read(self):
        path = self.forum / 'qa.json'
        try:
            # The Forum writes qa.json under qa.lock, but not atomically.
            # NFS implements flock via record locks: a shared lock needs a
            # readable descriptor, even though this lock file stores no data.
            with (self.forum / 'qa.lock').open('a+') as lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
                try:
                    stat = path.stat()
                    signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
                    if signature == self.signature:
                        return True
                    data = json.loads(path.read_text())
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
            if not isinstance(data, dict):
                return False
            posts = data.get('posts')
            if not isinstance(posts, list):
                return False
            if self.cursor > len(posts) or (self.cursor and
                    (not isinstance(posts[self.cursor - 1], dict) or
                     posts[self.cursor - 1].get('post_id') != self.anchor)):
                # Do not replay questions if the underlying thread was replaced.
                return False
            self.posts, self.signature = posts, signature
            self.answered = {post.get('fields', {}).get('question_id') for post in posts
                             if isinstance(post, dict) and post.get('act') == 'answer'
                             and isinstance(post.get('fields'), dict)
                             and isinstance(post['fields'].get('question_id'), str)}
            return True
        except (OSError, ValueError, TypeError):
            return False

    @staticmethod
    def _recipient(value, names):
        if not isinstance(value, str):
            return None
        value = value.strip()
        if value in names:
            return value
        matching = [name for name in names if name.casefold() == value.casefold()]
        return matching[0] if len(matching) == 1 else None

    @staticmethod
    def _target(fields, declarations, worker_target):
        explicit = [fields.get(key) for key in ('chunk', 'declaration') if fields.get(key)]
        if any(not isinstance(value, str) for value in explicit):
            return None
        if explicit:
            resolved = []
            for value in explicit:
                matches = [name for name, row in declarations.items()
                           if value == name or value == row.get('chunk_id')]
                if len(matches) != 1:
                    return None
                resolved.append(matches[0])
            if len(set(resolved)) != 1:
                return None
            target = resolved[0]
        elif worker_target in declarations:
            target = worker_target
        else:
            unresolved = [name for name, row in declarations.items() if row.get('status') == 'unresolved']
            target = unresolved[0] if len(unresolved) == 1 else None
        return target if target and declarations[target].get('status') == 'unresolved' else None

    def poll(self, state: 'dict', agents: 'dict', tasks: 'dict', worker_decls: 'dict') -> 'list[tuple[str, str, str, str]]':
        """Return once-only (recipient, target, question id, author) wakeups for idle agents."""
        if not self._read():
            return []
        before = (self.cursor, self.anchor, json.dumps(self.pending, sort_keys=True))
        declarations = state.get('declarations', {})
        # Scan only newly appended posts. Existing pending questions are reconsidered below.
        while self.cursor < len(self.posts):
            post = self.posts[self.cursor]
            if not isinstance(post, dict):
                break
            if post.get('act') == 'question' and len(self.pending) >= self.MAX_PENDING:
                break
            if post.get('act') == 'question' and isinstance(post.get('post_id'), str):
                self.pending.append({'index': self.cursor, 'id': post['post_id']})
            self.cursor += 1
            self.anchor = post.get('post_id')
        pending, wakeups, scheduled = [], [], set()
        for item in self.pending:
            try:
                post = self.posts[item['index']]
                if post.get('post_id') != item['id'] or post.get('act') != 'question':
                    continue
                fields = post.get('fields') or {}
                if not isinstance(fields, dict) or fields.get('status') != 'open' or item['id'] in self.answered:
                    continue
                recipient = self._recipient(fields.get('to'), agents)
                author = post.get('author')
                if not recipient or not isinstance(author, str) or not author.strip() or author.strip().casefold() == recipient.casefold():
                    continue
                target = self._target(fields, declarations, worker_decls.get(recipient))
                if not target:
                    continue
                if recipient in tasks or recipient in scheduled:
                    pending.append(item)
                    continue
                wakeups.append((recipient, target, item['id'], author))
                scheduled.add(recipient)
            except (IndexError, KeyError, TypeError):
                continue
        self.pending = pending
        if before != (self.cursor, self.anchor, json.dumps(self.pending, sort_keys=True)):
            self._save()
        return wakeups


class Mcp:
    """Configure Prove tools and notify workers when an agent answers a question."""

    fcntl = fcntl
    QuestionWakeups = QuestionWakeups

    def for_checkout(self, servers: dict, checkout: Path) -> dict:
        """Bind fresh Lean LSP sessions without rebinding the shared Forum server."""
        if "lean-lsp" not in servers:
            return servers
        spec = servers["lean-lsp"]
        return {
            **servers,
            "lean-lsp": {
                **spec,
                "env": {
                    **spec.get("env", {}),
                    "LEAN_PROJECT_PATH": str(Path(checkout).resolve()),
                },
            },
        }


prove_mcp = Mcp()


def _trial_prompt(name, text):
    """Keep the common search, build, repair and review instructions in each condition."""
    condition = trial.condition()
    paired = condition in ("C", "D", "E") and trial.planned()
    if condition == "D" and not paired:
        if name == "prove/PROVING":
            return (text[:text.index("After a merge event")]
                    + "Unity saves work and synchronizes all workers after each merge. "
                    "Check the saved work before you claim a new strategy.\n\n"
                    + text[text.index("## Coordination"):])
        return text
    if name == "PROVE_TOOLS":
        assistance = discussion = ""
        if paired:
            assistance = "Use assist_strategy(strategy_id, author, contribution?) to help with a claimed strategy.\n"
        if paired and condition in ("D", "E"):
            discussion = ("\n## Discussion\n\n"
                          + text[text.index("- `publish_finding"):text.index("For shell commands")]
                          + "Answer questions addressed to you. Report blockers with forum_obstacle.\n")
        return (
            text[:text.index("## Forum")]
            + "## Proof controls\n\n"
            "Use forum_brief(author) or prove_status(decl?) for current work. "
            "Use register_strategy(author, description, decl?, strategy_family?) and "
            "claim_strategy(strategy_id, author) before submission. "
            "Use unclaim_strategy(strategy_id, author, reason?) to release a claim. "
            "Use mark_strategy_incorrect(strategy_id, author, reason, evidence?) for an invalid method.\n"
            + assistance
            + text[text.index("### Candidates"):text.index("- `endorse_candidate")]
            + text[text.index("- `sync_to_main"):text.index("- `prove_status")]
            + text[text.index("- `artifact_info"):text.index("- `publish_finding")]
            + text[text.index("## Lean LSP"):]
            + discussion
        )
    if name == "prove/PROVING":
        return (
            "Prove the exact targets in .unity/dag.json. Inspect the target packet, your files and "
            "the previous .unity/CRITIC.md if present. Check the instructions against the source.\n\n"
            + text[text.index("## Initial library"):text.index("## Continue useful")]
            + text[text.index("Replace the target"):text.index("- If no strategy closes")]
            + text[text.index("## Mechanical"):text.index("- Endorsement and objection")]
            + text[text.index("Persist through Mathlib"):]
        )
    if name == "prove/RETROSPECTIVE":
        return (text[:text.index(", `ledger_get")]
                + " and the Git log.\n\n" + text[text.index("Extract and record"):text.index("Promote reusable")]
                + "Never overwrite an existing library file. Extend it and remove duplicates.\n\n"
                + text[text.index("Only accepted proof"):])
    return text


def _trial_config(servers, name, env):
    """Give the native Forum server and the shell bridge the same worker identity."""
    condition = trial.condition()
    if not condition:
        return servers, env
    if condition in ("D", "E") and trial.planned():
        # The worker starts a new process. Keep this mode out of saved project state.
        condition += ":planned"
    identity = {"UNITY_AGENT_NAME": name, "UNITY_PROVE_CONDITION": condition}
    if "unity-forum" in servers:
        spec = servers["unity-forum"]
        spec = {**spec, "env": {**spec.get("env", {}), **identity}}
        servers = {**servers, "unity-forum": spec}
    return servers, {**(env or {}), **identity}


def _private_history(state, author):
    """Exclude other workers' attempts and shared measurements from advice."""
    return _proof_history({
        "private": True,
        "candidates": {k: row for k, row in state["candidates"].items() if row.get("author") == author},
        "strategies": {k: row for k, row in state["strategies"].items() if row.get("creator") == author},
    })


def _proof_history(state):
    """Read failed checks and rejected methods. Keep released claims and transport errors separate."""
    evidence, failures, families = {}, {}, {}
    for row in state.get("candidates", {}).values():
        decl, check = row.get("decl"), row.get("verification") or {}
        if row.get("status") == "rejected" and row.get("critic_rejection_reason"):
            error = row["critic_rejection_reason"]
        elif (row.get("status") == "failed" and check.get("status") == "failed"
              and check.get("stage") in {"build", "declaration_review"}):
            error = row.get("merge_error") or check
        else:
            continue
        if schedule.failure_kind(error) != "provider":
            failures.setdefault(decl, []).append((row.get("updated_at", 0), error))
    for decl, rows in failures.items():
        evidence[decl] = {"failed": len(rows)}
    for row in state.get("strategies", {}).values():
        if row.get("status") != "incorrect":
            continue
        decl, reason = row.get("decl"), row.get("incorrect_reason", "")
        if schedule.failure_kind(reason) != "provider":
            families.setdefault(decl, set()).add(row.get("strategy_family") or row.get("strategy_key"))
            failures.setdefault(decl, []).append((row.get("updated_at", 0), reason))

    def advice(decl, *, parallel=False, diagnostic=None):
        """Count repeated failures of the same kind on this declaration only."""
        rows = failures.get(decl, ())
        if diagnostic is None:
            diagnostic = max(rows, key=lambda item: item[0], default=(0, ""))[1]
        kind = schedule.failure_kind(diagnostic)
        repeats = sum(schedule.failure_kind(error) == kind for _, error in rows) if kind else 1
        return schedule.advice(diagnostic, repeats=max(repeats, 1), strategies=len(families.get(decl, ())),
                               parallel=parallel, task_id=None if state.get("private") else decl)

    return evidence, advice


class Runtime:
    """Use Forum events to control the Prove workers and check their progress."""

    __file__ = __file__
    library = library
    prove_mcp = prove_mcp
    prove_state = prove_state
    worktree = worktree
    QuestionWakeups = prove_mcp.QuestionWakeups
    _preamble = staticmethod(_shared_orchestrator._preamble)
    load_prompt = staticmethod(_shared_orchestrator.load_prompt)
    stop_requested = staticmethod(_shared_orchestrator.stop_requested)
    spawn = staticmethod(_shared_spawn.spawn)

    @property
    def forum_server(self):
        """Load the Forum server when the command needs it."""
        from .forum import server as forum_server
        return forum_server

    _console = Console()

    def _prove_codex_reasoning_effort(self, agent_name: 'str', value: 'str | None') -> 'str | None':
        """Get the Codex reasoning effort for one Prove agent."""
        from .core.command import codex_reasoning_effort

        return codex_reasoning_effort("UNITY_PROVE_CODEX_REASONING_EFFORT", agent_name, value)

    def _affected_declarations(self, root, state, merged, previous=None):
        """Include changed files, imports and all consumers of a changed target."""
        rows = state["declarations"]
        base, head = state.get("dependency_base"), state.get("main_sha")
        if base == head and previous:
            base = previous
        if not isinstance(base, str) or not integration._REVISION.fullmatch(base) or merged not in rows:
            return set(rows)
        try:
            if head != self.worktree.main_commit(root) or self.worktree._untracked_inputs(root):
                return set(rows)
            integration._git(root, "merge-base", "--is-ancestor", base, head)
            if previous and previous != base:
                integration._git(root, "merge-base", "--is-ancestor", base, previous)
            fields = integration._git(root, "diff", "--name-status", "--no-renames", "-z", base, head, "--")
            changes = fields.rstrip("\0").split("\0") if fields else []
            if any(kind != "M" for kind in changes[::2]):
                return set(rows)  # Ownership or module membership can change.
            changed = set(changes[1::2])
            scopes, edges, seeds = set(), {}, {merged}
            for name, row in rows.items():
                files = row.get("dependency_files")
                deps = row.get("dependencies")
                if (not isinstance(files, list) or row.get("file") not in files
                        or not isinstance(deps, list) or not set(deps) <= rows.keys()):
                    seeds.add(name)
                    continue
                scopes.update(files)
                edges[name] = set(deps)
                if changed.intersection(files):
                    seeds.add(name)
            if not changed <= scopes or any(not p.endswith(".lean") or p == "lakefile.lean" for p in changed):
                return set(rows)
            return integration.affected(edges, seeds)
        except (OSError, ValueError, RuntimeError, TypeError):
            return set(rows)

    def _independent_worker(self, tree, name, decl, state, affected):
        """Keep one active assignment only when its inputs and checkout are known."""
        row = state["declarations"].get(decl)
        if not row or row["status"] != "unresolved":
            return False
        for strategy in state["strategies"].values():
            if (strategy.get("status") in {"claimed", "paused"} and strategy.get("decl") != decl
                    and (strategy.get("owner") == name or name in strategy.get("assistants", {}))):
                return False
        try:
            if (integration._branch(tree) != "refs/heads/" + self.worktree.agent_branch(name)
                    or self.worktree._untracked_inputs(tree)):
                return False
            base = integration._git(tree, "merge-base", "HEAD", state["main_sha"])
            if decl in affected(base):
                return False
            # A private edit to another module or to the imports can change the scope.
            names = integration._git(tree, "diff", "--name-only", "--no-renames", "-z", base, "--")
            if set(names.split("\0")) - {"", row["file"]}:
                return False
            if not names:
                return True
            path = tree / row["file"]
            if not path.is_file() or path.is_symlink():
                return False
            # An import with comments or a line break can change outside the keyword line.
            if re.search(r"\bimport\b(?![ \t]+[\w.]+[ \t]*(?:--.*)?$)", path.read_text(), re.M):
                return False
            patch = integration._git(tree, "diff", "--no-ext-diff", "--no-textconv", "-U0", base, "--", row["file"])
            return not re.search(r"^[+-].*\b(import|prelude)\b", patch, re.M)
        except (OSError, ValueError):
            return False

    def _prove_worktree(self, root: 'Path', unity_dir: 'Path', name: 'str', *, fresh: 'bool') -> 'Path':
        """Create or safely reuse a Prove-owned worker worktree without deleting work."""
        root = Path(root).resolve()
        path = self.worktree.agent_worktree(root, name)
        branch = self.worktree.agent_branch(name)
        marker = Path(unity_dir) / "prove-workspaces" / (self.worktree._safe(name) + ".json")
        if marker.exists():
            if fresh:
                raise RuntimeError(f"existing Prove workspace for {name} requires recovery: {path}")
            try:
                record = json.loads(marker.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"invalid Prove workspace record: {marker}") from exc
            expected = {"name": name, "root": str(root), "path": str(path), "branch": branch}
            if record != expected or path.is_symlink() or not path.is_dir():
                raise RuntimeError(f"Prove workspace identity mismatch for {name}: {path}")
            listed = self.worktree._git(root, "worktree", "list", "--porcelain", check=True).stdout
            registered = any(
                f"worktree {path}\n" in block and f"branch refs/heads/{branch}\n" in block + "\n"
                for block in listed.split("\n\n")
            )
            current_branch = self.worktree._git(path, "symbolic-ref", "--short", "HEAD", check=True).stdout.strip()
            if not registered or current_branch != branch:
                raise RuntimeError(f"Prove workspace is not registered on its expected branch: {path}")
        else:
            # preserve_existing rejects both unowned directories and existing branch names.
            path = self.worktree.create_worktree(name, root, preserve_existing=True)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"name": name, "root": str(root), "path": str(path),
                                          "branch": branch}, indent=2) + "\n")
        self.worktree.symlink_lake_cache(path, root)
        self.worktree.link_runtime_state(path, root)
        return path

    def _prove_workspace_context(self, root: 'Path', path: 'Path', name: 'str') -> 'str':
        worker_sha = self.worktree.main_commit(path)
        main_sha = self.worktree.main_commit(root)
        status = self.worktree._git(path, "status", "--porcelain", "--untracked-files=all", check=True).stdout
        return (
            f"Your preserved Prove workspace is {path} on branch {self.worktree.agent_branch(name)}. "
            f"Worker revision: {worker_sha}; main revision: {main_sha}.\n"
            f"Current workspace changes:\n{status[:4000] or '(none)'}\n"
            "Inspect your existing files, commits and Forum findings, and continue useful prior work. "
            "Preserve progress; if main has changed, reconcile deliberately instead of resetting your workspace.\n\n"
        )

    def _target_context_limit(self) -> 'int':
        """Maximum launch-packet size; bounded independently of project size."""
        try:
            return max(2_000, int(os.getenv("UNITY_PROVE_TARGET_CONTEXT_CHARS", "12000")))
        except ValueError:
            return 12_000

    def _bounded_text(self, path: 'Path', limit: 'int') -> 'str':
        try:
            text = path.read_text(errors="replace")
        except OSError:
            return ""
        if len(text) <= limit:
            return text.rstrip()
        return text[:limit].rstrip() + f"\n...[truncated at {limit} characters]"

    def _target_context(self, paths, decl: 'str', state: 'dict | None' = None) -> 'str':
        """Build a deterministic, bounded launch packet for one proof target."""
        state = state or self.prove_state.load_state(paths.forum)
        declaration = state.get("declarations", {}).get(decl, {})
        try:
            dag = json.loads((paths.unity / "dag.json").read_text())
        except (OSError, json.JSONDecodeError):
            dag = {}
        chunk = next((
            item for item in dag.get("chunks", [])
            if str(item.get("lean_decl") or item.get("id") or "") == decl
        ), {})

        lean_file = str(declaration.get("file") or chunk.get("lean_file") or "")
        source_path = paths.project_root / lean_file if lean_file else None
        source_lines: 'list[str]' = []
        if source_path is not None:
            try:
                source_lines = source_path.read_text(errors="replace").splitlines()
            except OSError:
                pass

        imports = [line.strip() for line in source_lines if line.lstrip().startswith("import ")]
        imports_text = "\n".join(f"- {line}" for line in imports[:48]) or "- unavailable"
        if len(imports) > 48:
            imports_text += f"\n- ... {len(imports) - 48} more imports omitted"

        source_excerpt = ""
        line_range = chunk.get("lean_decl_lines")
        if source_lines and isinstance(line_range, list) and len(line_range) == 2:
            try:
                first, last = int(line_range[0]), int(line_range[1])
                start = max(1, first - 3)
                end = min(len(source_lines), last + 2)
                source_excerpt = "\n".join(
                    f"{line_no:>5}: {source_lines[line_no - 1]}"
                    for line_no in range(start, end + 1)
                )
            except (TypeError, ValueError):
                source_excerpt = ""
        if not source_excerpt:
            source_excerpt = str(declaration.get("statement") or chunk.get("statement") or "unavailable")

        type_dependencies = (
            declaration.get("type_dependencies")
            or chunk.get("type_dependencies")
            or []
        )
        dependency_text = "\n".join(f"- {name}" for name in type_dependencies[:48]) or "- unavailable"
        target_dependencies = declaration.get("dependencies") or chunk.get("dependencies") or []
        target_dependency_text = "\n".join(f"- {name}" for name in target_dependencies) or "- none"
        project_goal = self._bounded_text(paths.unity_md, 2_500) or "unavailable"
        location = lean_file or "unknown file"
        if isinstance(line_range, list) and len(line_range) == 2:
            location += f":{line_range[0]}-{line_range[1]}"

        packet = (
            "TARGET CONTEXT (deterministic launch packet)\n"
            f"Declaration: {decl}\n"
            f"Kind: {declaration.get('declaration_kind') or chunk.get('type') or 'unknown'}\n"
            f"Location: {location}\n"
            f"Main revision: {state.get('main_sha', 'unknown')}\n\n"
            "Exact kernel type:\n"
            f"{declaration.get('kernel_type_repr') or chunk.get('kernel_type_repr') or 'unavailable'}\n\n"
            "Surface statement:\n"
            f"{declaration.get('statement') or chunk.get('statement') or 'unavailable'}\n\n"
            "Constants appearing in the target type:\n"
            f"{dependency_text}\n\n"
            "Unresolved target dependencies:\n"
            f"{target_dependency_text}\n\n"
            "Imports in the target file:\n"
            f"{imports_text}\n\n"
            "Target source excerpt:\n"
            f"{source_excerpt}\n\n"
            "Project prove goal/configuration:\n"
            f"{project_goal}"
        )
        limit = self._target_context_limit()
        if len(packet) > limit:
            packet = packet[:limit].rstrip() + f"\n...[target context truncated at {limit} characters]"
        return packet

    def _workspace_brief(self, paths, author: 'str') -> 'str':
        if os.getenv("UNITY_FORUM_BRIEF", "on").lower() == "off":
            return ""
        self.forum_server.FORUM_DIR = paths.forum
        self.forum_server.PROJECT_ROOT = paths.project_root
        text = self.forum_server.build_brief(author)
        return f"\nWorkspace brief (refresh with forum_brief):\n{text}\n" if text else ""

    async def run_prove_runtime(
        self, roster,
        paths,
        mcp: 'dict',
        base_prompt: 'str',
        *,
        reset_state: 'bool' = False,
    ) -> 'dict':
        """Run cancellable agent turns until the prove workspace becomes quiescent."""
        root = paths.project_root
        if self.stop_requested(root):
            return self.prove_state.load_state(paths.forum)
        effort_setting = os.getenv("UNITY_PROVE_CODEX_REASONING_EFFORT")
        efforts = {agent.name: self._prove_codex_reasoning_effort(agent.name, effort_setting)
                   for agent in roster.agents}
        self.forum_server.FORUM_DIR = paths.forum
        self.forum_server.PROJECT_ROOT = root

        worktrees = {}
        for agent in roster.agents:
            agent_tree = self._prove_worktree(root, paths.unity, agent.name, fresh=reset_state)
            worktrees[agent.name] = agent_tree

        main_sha = self.worktree.main_commit(root)
        try:
            initial_state = self.prove_state.initialize_from_dag(
                paths.forum, paths.unity / "dag.json", main_sha, reset=reset_state
            )
        except (OSError, ValueError) as exc:
            raise click.ClickException(f"Cannot initialize Prove: {exc}") from exc
        condition = trial.condition()
        independent = condition in ("A", "B")
        quiet = independent or condition == "C"
        paired = condition in ("C", "D", "E") and trial.planned()
        shared_instructions = quiet or paired

        tools_ref = self.load_prompt("PROVE_TOOLS")
        context = self.library.library_context()
        shared_prompt = base_prompt + "\n\n" + tools_ref
        shared_prompt += (
            "\n\nEnabled MCP servers for this run: " + ", ".join(sorted(mcp)) + ". "
            "Use only these configured servers. Tool descriptions for an absent optional server "
            "do not enable that service. Continue with local proof work when an optional service is absent."
        )
        if context:
            shared_prompt += "\n\n" + context
        subagents = self.library.library_subagents()
        agents = {agent.name: agent for agent in roster.agents}
        tasks: 'dict[str, asyncio.Task]' = {}
        interrupts: 'dict[str, asyncio.Event]' = {}
        seen_events: 'set[str]' = {
            event["event_id"] for event in initial_state.get("events", [])
        }
        pending_sync: 'set[str]' = set()
        merge_followups: 'dict[str, tuple[str, str]]' = {}
        worker_decls: 'dict[str, str]' = {}
        worker_starts = {}
        question_wakeups = None if quiet else self.QuestionWakeups(paths.forum)

        merge_instruction = (
            "Unity saves work and synchronizes all workers after each merge."
            if condition == "D" else
            "After a merge, continue independent work on your active claim. "
            "Call sync_from_main if your worktree is stale when you need a new claim."
        )
        normal_task = (
            "Coordinate proof work through the Forum. You may privately inspect the target and "
            "experiment first. On a later turn, inspect preserved files and findings, and reclaim a "
            "viable unowned strategy before extending it. Begin with a focused search for an existing project or Mathlib theorem "
            "or API before committing to a from-scratch derivation. Then refresh forum_brief and either "
            "register and claim a genuinely "
            "distinct direction, assist an existing strategy with a concrete contribution, or publish "
            "actionable findings while doing cross-cutting library/API search. Never invent a redundant "
            "strategy merely to appear active. "
            "Refresh before changing direction, after publishing a finding, and before editing the "
            "target. Publish a promising checked declaration immediately, before lengthy integration "
            "work, so another agent can assist with the conversion. Implement the claimed strategy in your "
            "worktree. Run lake build before committing "
            "and calling emit_candidate. Unity will mechanically build and review the exact declaration "
            "in main. If a candidate is merge-blocked, resolve the integration blocker and retry it; "
            f"do not resume proof search. {merge_instruction} Continue until no "
            "unresolved declaration has useful work for you. If the needed library theorem is absent, "
            "continue by stating and proving missing helper lemmas. Share checked partial progress and "
            "exact remaining goals; avoid ending a turn with only a repeated search blocker."
        )
        if shared_instructions:
            normal_task = (
                "Check prove_status before each change of method or target. Use your own worktree. "
                "Start with a focused search of the project and Mathlib. Prove missing helper lemmas. "
                "Register and claim a strategy. Release a claim if you stop work on it. "
                "Continue until you solve the target or can identify a specific blocker. "
                + ("After a merge, check your claim. Continue independent work if your claim remains active. "
                   "If Unity synchronizes all workers, inspect your saved work before a new claim. "
                   if paired else "Unity saves work and synchronizes all workers after each merge. ")
                + ("Work independently. Use only your own strategies, files and proof attempts."
                   if independent else
                   "Check shared claims. Use assist_strategy(strategy_id, author, contribution?) "
                   "to help with an active strategy. Do not duplicate an active strategy.")
            )

        def launch(
            agent_name: 'str',
            task_prompt: 'str' = normal_task,
            *,
            target_decl: 'str | None' = None,
        ) -> 'None':
            existing = tasks.get(agent_name)
            if existing is not None and not existing.done():
                return
            task_prompt = self._prove_workspace_context(root, worktrees[agent_name], agent_name) + task_prompt
            if shared_instructions:
                task_prompt = task_prompt.replace("files, commits and Forum findings", "files and commits")
            if target_decl:
                worker_decls[agent_name] = target_decl
            assigned_decl = worker_decls.get(agent_name)
            if assigned_decl:
                task_prompt = (
                    self._target_context(paths, assigned_decl)
                    + "\n\n"
                    + f"Your current target declaration is `{assigned_decl}`. Work on this declaration "
                    "unless Forum state causes you to change direction. If you change declarations, "
                    "register or claim a strategy for the new declaration.\n\n"
                    + task_prompt
                )
            agent = agents[agent_name]
            system = (
                self._preamble(agent, roster, icrl_enabled=False)
                + ("" if quiet else self._workspace_brief(paths, agent_name))
                + shared_prompt
            )
            servers, env = _trial_config(
                self.prove_mcp.for_checkout(mcp, worktrees[agent_name]), agent_name,
                {"UNITY_PROVE_CODEX_REASONING_EFFORT": efforts[agent_name]}
                if agent.backend == "codex" and efforts[agent_name] is not None else None,
            )
            interrupt_event = asyncio.Event()
            interrupts[agent_name] = interrupt_event
            worker_starts[agent_name] = time.monotonic()
            with schedule.task(assigned_decl):
                tasks[agent_name] = asyncio.create_task(
                    self.spawn(
                        agent,
                        system,
                        task_prompt,
                        worktrees[agent_name],
                        servers,
                        subagents=subagents,
                        interrupt_event=interrupt_event,
                        env_overrides=env,
                    ),
                    name=f"prove:{agent_name}",
                )

        def assign(current, names, checkpoints=None):
            """Rank the original target set. Include workers still active after a merge."""
            declarations = current.get("declarations", {})
            targets = [name for name, row in declarations.items() if row.get("status") != "solved"]
            if not targets and checkpoints is not None:
                return
            tier = {name: 1 for name in targets if any(
                dep in declarations and declarations[dep].get("status") != "solved"
                for dep in declarations[name].get("dependencies", ()))}
            active = [worker_decls[name] for name, job in tasks.items() if not job.done() and name in worker_decls]
            if not independent:
                evidence, advice = _proof_history(current)
            for name in names:
                if independent:
                    # Shared schedule history includes other workers' choices, cost and waiting time.
                    evidence, advice = _private_history(current, name)
                    ranked = {
                        key: {"independent": True, "tier": tier.get(key, 0), **evidence.get(key, {})}
                        for key in sorted(targets, key=lambda key: tier.get(key, 0))
                    }
                else:
                    ranked = schedule.rank(targets, declarations, active=active, evidence=evidence, tier=tier)
                target = next(iter(ranked), None)
                saved = (checkpoints or {}).get(name, {})
                prompt = normal_task
                if saved.get("recovery_ref") or saved.get("recovery_files"):
                    prompt = f"Inspect your previous work before starting again. Checkpoint: {saved}\n" + prompt
                if target:
                    guide = advice(target, parallel=not independent and target in active)
                    if guide:
                        prompt += "\n" + guide
                launch(name, prompt, target_decl=target)
                if target:
                    schedule.record(ranked, target, name)
                    active.append(target)

        async def cancel(agent_name: 'str', reason: 'str') -> 'None':
            task = tasks.get(agent_name)
            if task is None or task.done():
                return
            self._console.print(f"[yellow]interrupting {agent_name}: {reason}[/yellow]")
            if agents[agent_name].backend == "codex":
                interrupts[agent_name].set()
                try:
                    # The Codex spawner requests turn/interrupt and drains the terminal
                    # event. Its own forced-transport fallback completes within 45s.
                    await asyncio.wait_for(asyncio.shield(task), timeout=50)
                    return
                except asyncio.TimeoutError:
                    self._console.print(
                        f"[yellow]Codex interrupt timed out for {agent_name}; forcing task cancellation[/yellow]"
                    )
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        assign(initial_state, agents)

        quiescent_revision = None
        try:
            while not self.stop_requested(root):
                await asyncio.sleep(0.5)
                for name, task in list(tasks.items()):
                    if not task.done():
                        continue
                    try:
                        task.result()
                    except asyncio.CancelledError:
                        pass
                    except _shared_spawn.ProviderLimit:
                        raise
                    except Exception as exc:
                        self._console.print(f"[red]agent {name} failed: {exc!r}[/red]")
                    del tasks[name]
                    interrupts.pop(name, None)
                    merge_followup = merge_followups.pop(name, None)
                    if merge_followup is not None:
                        candidate_id, followup_prompt = merge_followup
                        current = self.prove_state.load_state(paths.forum)
                        candidate = current.get("candidates", {}).get(candidate_id, {})
                        if candidate.get("status") == "merge_blocked":
                            launch(name, followup_prompt)
                            continue
                    if name in pending_sync:
                        current_main = self.worktree.main_commit(root)
                        current = self.prove_state.load_state(paths.forum)
                        already_synced = any(
                            event.get("kind") == "worktree_synced"
                            and event.get("author") == name
                            and event.get("main_sha") == current_main
                            for event in current.get("events", [])
                        )
                        if not already_synced:
                            # The MCP tool is the normal agent path. This deterministic fallback
                            # prevents a short/failed model turn from leaving obsolete source behind.
                            released = self.prove_state.release_author_claims(
                                paths.forum, name, "merge synchronization fallback"
                            )
                            with trial.observe("synchronization"):
                                synced = self.worktree.sync_prove_worker(root, name)
                            self.prove_state.record_sync(paths.forum, name, synced["main_sha"], released)
                        pending_sync.discard(name)
                        current = self.prove_state.load_state(paths.forum)
                        owns_work = any(
                            strategy.get("owner") == name and strategy.get("status") == "claimed"
                            for strategy in current.get("strategies", {}).values()
                        )
                        if not self.prove_state.all_solved(current) and owns_work:
                            launch(name)

                state = self.prove_state.load_state(paths.forum)
                fresh_events = [event for event in state.get("events", [])
                                if event["event_id"] not in seen_events]
                # Wait for the merge handler to give idle workers a current checkout.
                merging = any(event.get("kind") == "candidate_merged" for event in fresh_events)
                for event in fresh_events:
                    seen_events.add(event["event_id"])
                    kind = event.get("kind")
                    if kind in {"strategy_registered", "strategy_claimed", "strategy_assisted"}:
                        author = event.get("author", "")
                        decl = event.get("decl", "")
                        if author and decl:
                            worker_decls[author] = decl
                    if kind == "candidate_submitted":
                        candidate = state["candidates"].get(event["candidate_id"], {})
                        if candidate.get("status") != "submitted":
                            continue
                        author = candidate.get("author")
                        target_decl = event["decl"]
                        active_workers = {
                            name for name, task in tasks.items()
                            if not task.done()
                            and (name == author or worker_decls.get(name) == target_decl)
                        }
                        await asyncio.gather(*(
                            cancel(
                                name,
                                f"candidate {event['candidate_id']} submitted for {target_decl}",
                            )
                            for name in active_workers
                        ))
                        self._console.print(
                            f"[cyan]mechanically reviewing {event['candidate_id']} for {target_decl}[/cyan]"
                        )
                        try:
                            with schedule.measure(target_decl):
                                await asyncio.to_thread(
                                    self.forum_server.sync_to_main,
                                    event["candidate_id"],
                                    "Unity",
                                )
                        except Exception as exc:
                            self._console.print(
                                f"[red]mechanical review for {event['candidate_id']} failed: {exc!r}[/red]"
                            )
                    elif kind == "candidate_objected":
                        candidate = state["candidates"].get(event["candidate_id"], {})
                        if candidate.get("status") != "blocked":
                            continue
                        wake = {candidate.get("author")}
                        wake.update(
                            state["strategies"].get(strategy_id, {}).get("owner")
                            for strategy_id in event.get("unpaused_strategies", [])
                        )
                        repair_task = (
                            f"Candidate {event['candidate_id']} for {event['decl']} has objection "
                            f"{event['objection_id']}. Refresh prove_status/forum_brief, address the "
                            "objection or resume a distinct proof strategy, and submit a new immutable "
                            "candidate if source bytes change."
                        )
                        for name in wake - {None}:
                            await cancel(name, f"candidate {event['candidate_id']} was objected")
                            author_instruction = (
                                " Your prior candidate commit is not a clean base for a new one. First "
                                "call sync_from_main to save it, then register and claim a repair "
                                "strategy and commit the complete corrected patch with supersedes set."
                                if name == candidate.get("author") else ""
                            )
                            if independent and name != candidate.get("author"):
                                launch(name, target_decl=event["decl"])
                            else:
                                launch(name, repair_task + author_instruction)
                    elif kind in {"candidate_merge_failed", "candidate_verification_failed"}:
                        artifact_note = (
                            f" Full build output is {event['build_artifact_id']}."
                            if event.get("build_artifact_id") else ""
                        )
                        retry_task = (
                            f"Candidate {event['candidate_id']} for {event['decl']} failed to merge: "
                            f"{event.get('error', '')[:1000]}.{artifact_note} Refresh prove_status, "
                            "inspect the failure, and "
                            "continue your claimed strategy or register a corrected strategy."
                        )
                        owners = {
                            state["strategies"].get(strategy_id, {}).get("owner")
                            for strategy_id in event.get("unpaused_strategies", [])
                        } - {None}
                        candidate = state["candidates"].get(event["candidate_id"], {})
                        check = candidate.get("verification") or {}
                        if check.get("stage") in {"build", "declaration_review"}:
                            _, advice = (_private_history(state, candidate.get("author"))
                                         if independent else _proof_history(state))
                            guide = advice(event["decl"], diagnostic=event.get("error") or check)
                            if guide:
                                retry_task += "\n" + guide
                        if candidate.get("author"):
                            owners.add(candidate["author"])
                        for name in owners:
                            await cancel(name, f"candidate {event['candidate_id']} failed to merge")
                            author_instruction = (
                                " First call sync_from_main, then register and claim a repair strategy "
                                "before emitting a corrected candidate linked through supersedes."
                                if name == candidate.get("author") else ""
                            )
                            if independent and name != candidate.get("author"):
                                launch(name, target_decl=event["decl"])
                            else:
                                launch(name, retry_task + author_instruction, target_decl=event["decl"])
                    elif kind == "candidate_merge_blocked":
                        candidate = state["candidates"].get(event["candidate_id"], {})
                        blocker = event.get("blocker", {})
                        merger = event.get("author") or candidate.get("last_merge_by")
                        if merger not in agents:
                            merger = candidate.get("author")
                        blocker_task = (
                            f"Mechanical review of candidate {event['candidate_id']} for "
                            f"{event['decl']} is blocked by {blocker.get('kind', 'an integration blocker')}: "
                            f"{blocker.get('message', '')[:800]}. Inspect the recorded git_status in "
                            "prove_status/forum_brief, determine who owns those changes, and preserve "
                            "legitimate work. Resolve the integration condition and call sync_to_main "
                            f"again for the same immutable candidate {event['candidate_id']}. Do not "
                            "start or resume a proof strategy unless this candidate is actually failed."
                        )
                        if merger in agents:
                            merge_followups[merger] = (event["candidate_id"], blocker_task)
                            if merger not in tasks:
                                merge_followups.pop(merger, None)
                                launch(merger, blocker_task)
                    elif kind == "candidate_merged":
                        current = self.prove_state.load_state(paths.forum)

                        @cache
                        def affected(base):
                            """A retained worker can still be on a base from several merges ago."""
                            return self._affected_declarations(root, current, event["decl"], base)

                        active = {name for name, task in tasks.items() if not task.done()}
                        now = time.monotonic()
                        keep = {name for name in active if condition in (None, "E") and self._independent_worker(
                            worktrees[name], name, worker_decls.get(name), current, affected)}
                        restart = [name for name in agents if name not in keep]
                        checkpoints = {}
                        with trial.observe("synchronization"):
                            for name in restart:
                                merge_followups.pop(name, None)
                                await cancel(name, f"{event['decl']} merged into main")
                            for name in restart:
                                synced = self.worktree.sync_prove_worker(root, name)
                                checkpoints[name] = synced
                                released = self.prove_state.release_author_claims(
                                    paths.forum, name, f"{event['decl']} merged"
                                )
                                self.prove_state.record_sync(
                                    paths.forum, name, synced["main_sha"], released
                                )
                        with self.prove_state.transaction(paths.forum) as latest:
                            for name in agents:
                                self.prove_state._event(
                                    latest, "worker_preserved" if name in keep else "worker_refreshed",
                                    author=name, decl=worker_decls.get(name), candidate_id=event["candidate_id"],
                                    interrupted=name in active - keep,
                                    elapsed_seconds=(now - worker_starts[name]
                                                     if name in active and name in worker_starts else None),
                                    **checkpoints.get(name, {"main_sha": current["main_sha"]}),
                                )
                        for name in restart:
                            worker_decls.pop(name, None)
                        assign(self.prove_state.load_state(paths.forum), restart, checkpoints)
                    elif kind == "worktree_synced":
                        pending_sync.discard(event.get("author"))
                    elif kind == "strategy_registered" and not merging and not independent:
                        idle = next((name for name in agents
                                     if name != event.get("author") and name not in tasks), None)
                        if idle:
                            launch(
                                idle,
                                normal_task,
                                target_decl=event.get("decl") or None,
                            )

                state = self.prove_state.load_state(paths.forum)
                for name, decl, question_id, author in (() if quiet else question_wakeups.poll(
                    state, agents, tasks, worker_decls
                )):
                    launch(
                        name,
                        f"Forum question {question_id} from {author} is addressed to you. "
                        "Read the question in the Forum, respond using forum_answer if appropriate, "
                        "and coordinate any useful follow-up with the team.",
                        target_decl=decl,
                    )

                if self.prove_state.all_solved(state) and not pending_sync:
                    return state

                if tasks:
                    quiescent_revision = None
                    continue
                if quiescent_revision is None:
                    quiescent_revision = state.get("revision", 0)
                    continue
                if state.get("revision", 0) == quiescent_revision:
                    return state
                quiescent_revision = state.get("revision", 0)
            return self.prove_state.load_state(paths.forum)
        finally:
            for name in list(tasks):
                await cancel(name, "prove runtime ending")
            for agent in roster.agents:
                self.prove_state.release_author_claims(paths.forum, agent.name, "prove runtime ended")
            # Keep worktrees and branches intact across critic rounds and stopped runs.


prove_runtime = Runtime()


_prove_codex_reasoning_effort = prove_runtime._prove_codex_reasoning_effort
run_prove_runtime = prove_runtime.run_prove_runtime

def _primary_env_overrides(roster) -> dict[str, dict[str, str]] | None:
    """Apply the Prove effort setting to solo phases as well as proof workers."""
    agent = roster.primary
    if agent.backend != "codex":
        return None
    effort = _prove_codex_reasoning_effort(
        agent.name, os.getenv("UNITY_PROVE_CODEX_REASONING_EFFORT")
    )
    if effort is None:
        return None
    return {agent.name: {"UNITY_PROVE_CODEX_REASONING_EFFORT": effort}}


def _check_stop(root) -> None:
    if stop_requested(root):
        raise click.ClickException("prove stopped before completion")


def _approved_result(paths, state=None) -> bool:
    """Require the persisted critic decision and a nonempty solved workspace."""
    try:
        critic = json.loads((paths.unity / "critic.json").read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return (
        isinstance(critic, dict)
        and critic.get("approved") is True
        and critic.get("verdict") == "proven"
        and critic.get("reopen") == []
        and prove_state.all_solved(state if state is not None else prove_state.load_state(paths.forum))
    )


@click.command(name="prove")
@click.option("--targets", default="All", help="Unresolved declaration names or Lean files to prove.")
@click.option("--continue", "continue_", is_flag=True, default=False, help="Run a reprompt cycle first.")
async def prove(targets, continue_):
    """Prove all sorrys and axioms."""
    paths = load_paths()
    try:
        prove_state.recover_integration(paths.project_root, paths.forum)
    except (ValueError, RuntimeError, OSError) as exc:
        raise click.ClickException(f"Cannot recover the Prove merge: {exc}") from exc
    (paths.unity / "stop-requested").unlink(missing_ok=True)  # stale safe-stop flag
    roster = load_roster(paths.agents_yaml, use_learned_strength=False)
    primary_env = _primary_env_overrides(roster)
    mcp = prove_mcp.for_checkout(build_mcp(paths, forum_icrl=False), paths.project_root)
    if trial.condition():
        name = roster.primary.name
        mcp, env = _trial_config(mcp, name, (primary_env or {}).get(name))
        primary_env = {name: env}
    resume = resume_point(paths, "prove", continue_)
    if resume == "exploration":
        resume = "proving"
    _order = ["architect", "chunking", "proving", "critic", "retrospective"]
    def _do(phase: str) -> bool:
        return resume is None or _order.index(phase) >= _order.index(resume)
    if resume is not None:
        click.echo(f"resuming from phase: {resume}")
    root = paths.project_root
    max_attempts = float(os.getenv("MAX_ATTEMPTS") or "inf")  # blank/unset = indefinite

    if resume is None and not continue_:
        # A failed discovery must not let this run use an earlier selection.
        try:
            prior = _original_targets(paths.unity)
        except ValueError:
            pass  # No usable record exists.
        else:
            try:
                artifacts._atomic_write(paths.unity / "prove-targets.json",
                                        validation._encode(dict(prior, superseded=True)))
            except OSError as exc:
                raise click.ClickException(f"Cannot retire the prior Prove targets: {exc}") from exc
        mark_phase("prove", "architect")
        architect(root)

    _check_stop(root)

    if continue_:
        if resume == "retrospective" and not _approved_result(paths):
            raise click.ClickException("prove did not reach an approved proven result")
        initial = resume == "chunking" and not os.path.lexists(prove_state.state_path(paths.forum))
        try:
            dag = validation._record(paths.unity.resolve() / "dag.json") if initial else None
            original = _original_targets(paths.unity, dag=dag)
        except (ValueError, OSError) as exc:
            raise click.ClickException(str(exc)) from exc
        ctx = click.get_current_context(silent=True)
        omitted = ctx and ctx.get_parameter_source("targets") == click.core.ParameterSource.DEFAULT
        if (trial.planned() or not omitted) and targets != original["selection"]:
            raise click.ClickException("Continue with the original Prove target selection.")
        if not initial:
            prove_state.load_state(paths.forum, original)
    else:
        mark_phase("prove", "chunking")
        try:
            dag = build_prove_dag(root, paths.unity, targets)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"discovered {len(dag['chunks'])} proof target(s) using {dag['source']} extraction")
        if not dag["chunks"]:
            raise click.ClickException(
                "no unresolved prove targets were discovered; verify the project build and target selection"
            )
        try:
            original = _target_record(dag, targets)
            artifacts._atomic_write(paths.unity / "prove-targets.json", validation._encode(original))
        except (OSError, ValueError) as exc:
            raise click.ClickException(f"Cannot save the original Prove targets: {exc}") from exc
    if _do("chunking"):
        toposort(paths)

    _check_stop(root)

    if resume != "retrospective":
        i = 0
        approved = False
        run_provers = resume != "critic"
        reset_runtime = resume is None and not continue_
        while (not approved) and (i < max_attempts) and not stop_requested(root):
            if run_provers:
                await run_prove_runtime(
                    roster,
                    paths,
                    mcp,
                    load_prompt("prove/PROVING"),
                    reset_state=reset_runtime,
                )
                reset_runtime = False

            _check_stop(root)

            (paths.unity / "critic.json").write_text(json.dumps(
                {"approved": False, "verdict": "stalled", "reopen": []}
            ))
            await dispatch([roster.primary], roster, load_prompt("prove/CRITIC"),
                           "Audit every target without editing Lean. Write actionable findings to "
                           ".unity/CRITIC.md and the structured approved/verdict/reopen decision to "
                           ".unity/critic.json. Reopen any currently solved declaration whose accepted "
                           "candidate has a concrete defect.",
                           root, mcp, tools_prompt="PROVE_TOOLS", icrl_enabled=False,
                           agent_env_overrides=primary_env)
            _check_stop(root)
            try:
                _c = json.loads((paths.unity / "critic.json").read_text())
            except (OSError, json.JSONDecodeError):
                _c = {}
            approved = _c.get("approved") is True
            verdict = _c.get("verdict", "stalled")
            reopen = _c.get("reopen", [])
            current_state = prove_state.load_state(paths.forum, original)
            unresolved_state = [
                decl for decl, item in current_state.get("declarations", {}).items()
                if item.get("status") != "solved"
            ]
            if verdict not in {"proven", "advanced", "stalled"}:
                verdict = "stalled"
                approved = False
            if approved and (verdict != "proven" or reopen):
                click.echo("critic approval ignored: approved requires verdict=proven and reopen=[]")
                approved = False
                verdict = "stalled"
            elif approved and unresolved_state:
                click.echo(
                    "critic approval ignored: authoritative state still has unresolved declarations: "
                    + ", ".join(unresolved_state)
                )
                approved = False
                verdict = "stalled"
            elif not approved and verdict == "proven":
                verdict = "stalled"

            if not approved:
                applied = prove_state.apply_critic_reopens(paths.forum, reopen)
                for item in applied["reopened"]:
                    click.echo(
                        f"critic reopened {item['decl']}"
                        + (f" from {item['candidate_id']}" if item["candidate_id"] else "")
                    )
                for item in applied["rejected"]:
                    click.echo(f"ignored invalid critic reopen: {item['reason']}")
                state = prove_state.load_state(paths.forum)
                if prove_state.all_solved(state) and not applied["reopened"]:
                    raise click.ClickException(
                        "critic rejected the run but did not validly reopen any solved declaration"
                    )

            click.echo(f"critic verdict: {verdict} (approved={approved})")
            i += 1
            run_provers = not approved

    _check_stop(root)
    state = prove_state.load_state(paths.forum, original)
    if not _approved_result(paths, state):
        raise click.ClickException(
            "prove did not reach an approved proven result; inspect the critic and Forum state"
        )

    if _retrospective_enabled():
        await dispatch([roster.primary], roster, load_prompt("prove/RETROSPECTIVE"),
                       "Distill lessons from this run into the library.",
                       root, mcp, tools_prompt="PROVE_TOOLS", icrl_enabled=False,
                       agent_env_overrides=primary_env)
    _check_stop(root)
    try:
        with trial.observe("verification"):
            prove_contract.verify_final(root, state["declarations"])
    except ValueError as exc:
        raise click.ClickException(f"Final Prove check failed: {exc}") from exc
    _check_stop(root)
    if not _approved_result(paths, prove_state.load_state(paths.forum, original)):
        raise click.ClickException("The approval of the original Prove targets changed.")
    mark_done(paths, "prove")


command = prove
