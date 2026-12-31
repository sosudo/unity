"""Store Forum threads in JSON files and provide MCP tools for a trusted session. This server does
not authenticate clients. Use a separate Forum directory for each run. Keep the port closed to
untrusted clients. The server keeps the thread files until you remove them.
"""

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import time
import uuid
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from fastmcp import FastMCP

from .. import artifacts as artifact_store
from ..core import trial
from ..prove import prove_state as prove_store
from .. import worktree

mcp = FastMCP("unity-forum", strict_input_validation=True)
FORUM_DIR: Path = Path("forum")
PROJECT_ROOT: Path | None = None
ICRL_ENABLED: bool = True

# @-mentions must be preceded by start-of-string or whitespace, so Lean code
# snippets like `@MeasureTheory.foo` inside post bodies do NOT register as
# mentions and pollute the ICRL ledger.
_MENTION_RE = re.compile(r'(?:^|\s)@([a-zA-Z][\w-]*)')
_DIM_NAME_RE = re.compile(r'^[a-z][a-z0-9_]*$')
_POST_ID_RE = re.compile(r'^[a-f0-9]{8}$')

DEFAULT_DIMENSIONS = [
    "correctness",
    "faithfulness",
]
# The pre-Forum-2.0 default set: configs still carrying exactly these six are migrated
# to DEFAULT_DIMENSIONS on load (custom dimension sets are left alone).
_LEGACY_DEFAULT_DIMENSIONS = [
    "correctness", "faithfulness", "style_alignment", "priority", "confidence", "feasibility",
]
DIMENSION_APPROVAL_THRESHOLD = 3   # net upvotes on a proposal post to auto-approve
DIMENSIONS_THREAD = "_dimensions"
ARCHIVE_THREAD = "_archive"

# Hot-score time term: signed log10(net_score) + timestamp / HOT_TIME_SCALE.
# 45000s = 12.5h means for short-lived pipeline forums, time dominates and
# "hot" ≈ "new"; for longer-lived forums, accumulated votes start to matter.
HOT_TIME_SCALE = 45000


# ── Locking ───────────────────────────────────────────────────────────────────

@contextmanager
def _thread_lock(thread_id: str):
    """Exclusive per-thread file lock so concurrent votes/posts are serialised."""
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = FORUM_DIR / f"{thread_id}.lock"
    with open(lock_path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextmanager
def _config_lock():
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = FORUM_DIR / "_config.lock"
    with open(lock_path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# ── Config ────────────────────────────────────────────────────────────────────

def _config_path() -> Path:
    return FORUM_DIR / "config.json"


def _default_config() -> dict:
    return {"dimensions": {"active": list(DEFAULT_DIMENSIONS), "pending": {}}, "tags": {}}


def _load_config() -> dict:
    path = _config_path()
    if not path.exists():
        return _default_config()
    try:
        cfg = json.loads(path.read_text())
        # Back-fill if a saved config has an empty active list (e.g. legacy file)
        if not cfg.get("dimensions", {}).get("active"):
            cfg.setdefault("dimensions", {})["active"] = list(DEFAULT_DIMENSIONS)
        # Migrate untouched legacy default sets to the current (smaller) default
        if sorted(cfg["dimensions"]["active"]) == sorted(_LEGACY_DEFAULT_DIMENSIONS):
            cfg["dimensions"]["active"] = list(DEFAULT_DIMENSIONS)
        return cfg
    except Exception:
        return _default_config()


def _save_config(config: dict) -> None:
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    _config_path().write_text(json.dumps(config, indent=2))


def _active_dimensions() -> list[str]:
    return _load_config()["dimensions"]["active"]


# ── Thread helpers ────────────────────────────────────────────────────────────

def _thread_path(thread_id: str) -> Path:
    return FORUM_DIR / f"{thread_id}.json"


def _load(thread_id: str) -> dict:
    path = _thread_path(thread_id)
    if not path.exists():
        raise ValueError(f"Thread '{thread_id}' does not exist. Call forum_create_thread first.")
    return json.loads(path.read_text())


def _save(data: dict) -> None:
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    _thread_path(data["thread_id"]).write_text(json.dumps(data, indent=2))


# ── Balances / ICRL ───────────────────────────────────────────────────────────

# Ledger keys are canonical (lowercase, separator-collapsed, common subagent
# suffixes stripped) so `FORMALIZER`, `Formalizer`, and `Formalizer-Subagent`
# all credit the same row. The first display form is preserved in
# `display_name` for human inspection.
_AUTHOR_SUFFIX_RE = re.compile(r'-(subagent|agent|node|worker)$')


def _canonical_author(name: str) -> str:
    """Canonicalize agent identity for ledger purposes."""
    n = (name or "").strip().lower()
    n = re.sub(r"[\s_-]+", "-", n)
    n = _AUTHOR_SUFFIX_RE.sub("", n)
    return n


def _balances_path() -> Path:
    return FORUM_DIR / "balances.json"


def _load_balances() -> dict:
    path = _balances_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _save_balances(balances: dict) -> None:
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    _balances_path().write_text(json.dumps(balances, indent=2))


def _credit(author: str, delta: float, event: str, thread_id: str, excerpt: str = "") -> dict:
    if not ICRL_ENABLED:
        return {"display_name": author, "balance": 0.0, "history": [], "notifications": []}
    key = _canonical_author(author)
    balances = _load_balances()
    if key not in balances:
        balances[key] = {
            "display_name": author,
            "balance": 0.0,
            "history": [],
            "notifications": [],
        }
    rec = balances[key]
    rec.setdefault("display_name", author)
    rec["balance"] = round(rec["balance"] + delta, 2)
    rec["history"].append({
        "event": event,
        "delta": delta,
        "balance_after": rec["balance"],
        "thread_id": thread_id,
        "excerpt": excerpt,
        "timestamp": int(time.time()),
    })
    _save_balances(balances)
    return rec


def _push_notification(author: str, delta: float, event: str, thread_id: str, post_id: str, excerpt: str, *, only_existing: bool = False) -> None:
    if not ICRL_ENABLED:
        return
    key = _canonical_author(author)
    balances = _load_balances()
    if key not in balances:
        if only_existing:
            # Don't materialise a balance row just because someone @mentioned a
            # name we've never seen post. Prevents Lean code snippets and stray
            # @-strings from creating phantom agents.
            return
        balances[key] = {
            "display_name": author,
            "balance": 0.0,
            "history": [],
            "notifications": [],
        }
    rec = balances[key]
    rec.setdefault("display_name", author)
    rec["balance"] = round(rec["balance"] + delta, 2)
    rec["history"].append({
        "event": event,
        "delta": delta,
        "balance_after": rec["balance"],
        "thread_id": thread_id,
        "post_id": post_id,
        "excerpt": excerpt,
        "timestamp": int(time.time()),
    })
    rec["notifications"].append({
        "delta": delta,
        "event": event,
        "thread_id": thread_id,
        "post_id": post_id,
        "excerpt": excerpt,
        "balance_after": rec["balance"],
    })
    _save_balances(balances)


def _notify_all(delta: float, event: str, thread_id: str, post_id: str, excerpt: str, exclude: str = "") -> None:
    """Push a notification to every known agent except `exclude`."""
    if not ICRL_ENABLED:
        return
    excl_key = _canonical_author(exclude) if exclude else ""
    balances = _load_balances()
    for key in list(balances.keys()):
        if key != excl_key:
            display = balances[key].get("display_name", key)
            _push_notification(display, delta, event, thread_id, post_id, excerpt)


def _drain_notifications(author: str) -> list:
    if not ICRL_ENABLED:
        return []
    key = _canonical_author(author)
    balances = _load_balances()
    if key not in balances:
        return []
    notifications = balances[key].get("notifications", [])
    balances[key]["notifications"] = []
    _save_balances(balances)
    return notifications


# ── Sorting ───────────────────────────────────────────────────────────────────

def _net_score(post: dict) -> int:
    return post.get("upvotes", 0) - post.get("downvotes", 0)


def _hot(post: dict) -> float:
    """Hot score: signed log10(|score|) + timestamp / HOT_TIME_SCALE."""
    score = _net_score(post)
    sign = 1 if score > 0 else (-1 if score < 0 else 0)
    return math.log10(max(abs(score), 1)) * sign + post["timestamp"] / HOT_TIME_SCALE


def _sorted_posts(posts: list[dict], sort: str) -> list[dict]:
    if sort == "hot":
        return sorted(posts, key=_hot, reverse=True)
    if sort == "new":
        return sorted(posts, key=lambda p: p["timestamp"], reverse=True)
    if sort == "top":
        return sorted(posts, key=_net_score, reverse=True)
    raise ValueError("sort must be 'hot', 'new', or 'top'")


# ── Auto-approve helper ───────────────────────────────────────────────────────

def _maybe_auto_approve(thread_id: str, post_id: str, net_score: int) -> str | None:
    """If thread is _dimensions and net score crosses threshold, activate the dimension."""
    if thread_id != DIMENSIONS_THREAD:
        return None
    if net_score < DIMENSION_APPROVAL_THRESHOLD:
        return None
    with _config_lock():
        config = _load_config()
        pending = config["dimensions"]["pending"]
        for name, proposal in list(pending.items()):
            if proposal.get("proposal_post_id") == post_id:
                config["dimensions"]["active"].append(name)
                del pending[name]
                _save_config(config)
                return name
    return None


# ── Tools ─────────────────────────────────────────────────────────────────────

@mcp.tool()
def forum_create_thread(thread_id: str, title: str, description: str = "") -> str:
    """Create a new forum thread.

    Call once per chunk (thread_id='chunk-1', title=declaration name) and once
    for global cross-chunk discussion (thread_id='global', title='Global Discussion').
    The reserved thread '_dimensions' is managed automatically for dimension proposals.
    Returns a confirmation string.
    """
    if _thread_path(thread_id).exists():
        return f"Thread '{thread_id}' already exists."
    _save({
        "thread_id": thread_id,
        "title": title,
        "description": description,
        "created_at": int(time.time()),
        "posts": [],
    })
    return f"Thread '{thread_id}' created."


@mcp.tool()
def forum_post(
    thread_id: str,
    author: str,
    content: str,
    reply_to: list[str] | None = None,
) -> dict:
    """Post a message to a forum thread.

    reply_to is a list of post_ids this post responds to (supports multi-parent
    DAG structure — a synthesis post can reply to several arguments at once).
    Leave empty or omit for a top-level post.

    Returns the new post's metadata.
    """
    if not author or not author.strip():
        raise ValueError("author must be a non-empty string")
    reply_to = reply_to or []
    bad = [pid for pid in reply_to if not _POST_ID_RE.match(pid)]
    if bad:
        raise ValueError(f"reply_to must contain 8-char lowercase hex post_ids; got {bad}")
    with _thread_lock(thread_id):
        return _forum_post_locked(thread_id, author, content, reply_to)


def _forum_post_locked(thread_id: str, author: str, content: str, reply_to: list[str]) -> dict:
    data = _load(thread_id)
    post = {
        "post_id": uuid.uuid4().hex[:8],
        "author": author,
        "content": content,
        "timestamp": int(time.time()),
        "upvotes": 0,
        "downvotes": 0,
        "votes_by_dimension": {},
        "voter_registry": {},
        "reply_to": reply_to,
        "tags": [],
        "redacted": False,
    }
    data["posts"].append(post)
    _save(data)
    result = {k: v for k, v in post.items()}
    if ICRL_ENABLED:
        seen_mentions: set[str] = set()
        for m in _MENTION_RE.finditer(content):
            mentioned = m.group(1)
            mentioned_key = _canonical_author(mentioned)
            if mentioned_key == _canonical_author(author) or mentioned_key in seen_mentions:
                continue
            seen_mentions.add(mentioned_key)
            # only_existing=True so phantom @-strings do not materialise balance rows.
            _push_notification(
                mentioned, 0.0, "mention", thread_id, post["post_id"],
                content[:100], only_existing=True,
            )
        rec = _credit(author, 0.5, "forum_post", thread_id, content[:100])
        notifications = _drain_notifications(author)
        result["icrl_balance"] = rec["balance"]
        result["icrl_delta"] = +0.5
        if notifications:
            result["icrl_notifications"] = notifications
    return result


@mcp.tool()
def forum_vote(
    thread_id: str,
    post_id: str,
    vote: str,
    voter: str = "unknown",
    dimension: str | None = None,
) -> dict:
    """Vote on a post along a specific quality dimension.

    vote must be 'up', 'down', or 'remove'.
    dimension must be one of the active dimensions (check forum_list for the current set).
    If no dimensions have been configured yet, dimension may be omitted.

    Each voter holds at most one vote per (post, dimension) pair:
    - Same direction again: toggles off.
    - Opposite direction: swaps.
    - 'remove': explicitly clears your vote on that dimension.

    Returns updated vote counts and the caller's vote.
    """
    if vote not in ("up", "down", "remove"):
        raise ValueError("vote must be 'up', 'down', or 'remove'")
    if not voter or not voter.strip():
        raise ValueError("voter must be a non-empty string")
    if not _POST_ID_RE.match(post_id):
        raise ValueError(f"post_id must be 8-char lowercase hex; got '{post_id}'")
    active = _active_dimensions()
    if active:
        if dimension is None:
            raise ValueError(f"dimension is required. Active dimensions: {active}")
        if dimension not in active:
            raise ValueError(f"Unknown dimension '{dimension}'. Active: {active}")
    dim_key = dimension or "general"
    with _thread_lock(thread_id):
        return _forum_vote_locked(thread_id, post_id, vote, voter, dim_key)


def _forum_vote_locked(thread_id: str, post_id: str, vote: str, voter: str, dim_key: str) -> dict:
    data = _load(thread_id)
    for post in data["posts"]:
        if post["post_id"] == post_id:
            registry = post.setdefault("voter_registry", {})
            vbd = post.setdefault("votes_by_dimension", {})
            reg_key = f"{voter}:{dim_key}"
            existing = registry.get(reg_key)
            excerpt = post["content"][:100]
            author = post["author"]

            remove_old = existing is not None
            add_new = vote != "remove" and vote != existing

            if not remove_old and not add_new:
                result = {
                    "post_id": post_id,
                    "upvotes": post["upvotes"],
                    "downvotes": post["downvotes"],
                    "votes_by_dimension": vbd,
                    "your_vote": None,
                    "dimension": dim_key,
                    "action": "no_op",
                }
                if ICRL_ENABLED:
                    balances = _load_balances()
                    result["icrl_balance"] = balances.get(voter, {}).get("balance", 0.0)
                    result["icrl_delta"] = 0
                return result

            dim_bucket = vbd.setdefault(dim_key, {"up": 0, "down": 0})
            author_delta = 0.0

            if remove_old:
                if existing == "up":
                    post["upvotes"] -= 1
                    dim_bucket["up"] -= 1
                    author_delta -= 1.0
                else:
                    post["downvotes"] -= 1
                    dim_bucket["down"] -= 1
                    author_delta += 1.0
                del registry[reg_key]

            if add_new:
                registry[reg_key] = vote
                if vote == "up":
                    post["upvotes"] += 1
                    dim_bucket["up"] += 1
                    author_delta += 1.0
                else:
                    post["downvotes"] += 1
                    dim_bucket["down"] += 1
                    author_delta -= 1.0

            _save(data)

            if ICRL_ENABLED and author_delta != 0.0:
                event = "received_upvote" if author_delta > 0 else "received_downvote"
                _push_notification(author, author_delta, event, thread_id, post_id, excerpt)

            net = post["upvotes"] - post["downvotes"]
            approved_dim = _maybe_auto_approve(thread_id, post_id, net)

            current_vote = registry.get(reg_key)
            action = f"vote_{vote}" if add_new else f"removed_{existing}"
            result = {
                "post_id": post_id,
                "upvotes": post["upvotes"],
                "downvotes": post["downvotes"],
                "votes_by_dimension": vbd,
                "your_vote": current_vote,
                "dimension": dim_key,
                "action": action,
            }
            if ICRL_ENABLED:
                rec = _credit(voter, 0.5, f"forum_{action}", thread_id)
                result["icrl_balance"] = rec["balance"]
                result["icrl_delta"] = +0.5
            if approved_dim:
                result["dimension_approved"] = approved_dim
            return result

    raise ValueError(f"Post '{post_id}' not found in thread '{thread_id}'.")


@mcp.tool()
def forum_archive(thread_id: str, post_id: str, reason: str, archiver: str) -> dict:
    """Archive a post: mark it as `[ARCHIVED]` in place, append an audit-trail
    entry to the `_archive` thread.

    Use this for cleanup of stale, mistaken, or superseded posts. Unlike a
    hard delete, the original post stays in the graph with its post_id and
    reply-links intact; the content is replaced with a short summary noting
    the archival. The audit entry on `_archive` records the original
    thread_id, archiver, reason, and a preview of the original content so
    future readers can reconstruct what was removed and why.
    """
    if not archiver or not archiver.strip():
        raise ValueError("archiver must be a non-empty string")
    if not _POST_ID_RE.match(post_id):
        raise ValueError(f"post_id must be 8-char lowercase hex; got '{post_id}'")
    if not reason or not reason.strip():
        raise ValueError("reason must be a non-empty string explaining why the post was archived")

    archived_excerpt = ""
    archived_author = ""
    with _thread_lock(thread_id):
        data = _load(thread_id)
        target = None
        for post in data["posts"]:
            if post["post_id"] == post_id:
                target = post
                break
        if target is None:
            raise ValueError(f"Post '{post_id}' not found in thread '{thread_id}'.")
        if target.get("archived") or target.get("redacted"):
            return {
                "post_id": post_id,
                "status": "already_archived",
                "archiver": archiver,
            }
        archived_excerpt = target.get("content", "")[:200]
        archived_author = target.get("author", "")
        target["archived"] = True
        target["archived_at"] = int(time.time())
        target["archived_by"] = archiver
        target["archive_reason"] = reason
        target["content"] = f"[ARCHIVED] {reason}"
        _save(data)

    # Audit-trail post on _archive (best-effort; failure shouldn't undo the archival)
    if not _thread_path(ARCHIVE_THREAD).exists():
        _save({
            "thread_id": ARCHIVE_THREAD,
            "title": "Archived Posts",
            "description": "Audit trail of posts archived via forum_archive. One entry per archival.",
            "created_at": int(time.time()),
            "posts": [],
        })
    audit_content = (
        f"Archived post `{post_id}` from thread `{thread_id}` "
        f"(originally by `{archived_author}`).\n"
        f"**Reason:** {reason}\n\n"
        f"**Original content preview:** {archived_excerpt!r}"
    )
    with _thread_lock(ARCHIVE_THREAD):
        _forum_post_locked(ARCHIVE_THREAD, archiver, audit_content, [])

    result = {
        "post_id": post_id,
        "status": "archived",
        "archiver": archiver,
    }
    if ICRL_ENABLED:
        rec = _credit(archiver, 0.5, "forum_archive", thread_id, reason[:100])
        result["icrl_balance"] = rec["balance"]
        result["icrl_delta"] = +0.5
    return result


# ── Scratchpad: structured attempt logging ────────────────────────────────────
# The forum doubles as an external working-memory for chunk formalization
# attempts so successor agents don't re-derive dead ends. forum_log_attempt
# writes a small structured record per attempt; forum_chunk_history reads
# just those records, newest-first, for one chunk.

_ATTEMPT_OUTCOMES = {
    "success",          # build succeeded, goal closed
    "compile_error",    # lake build failed
    "goal_unchanged",   # tactic ran but goal didn't move
    "timeout",          # build / lean LSP timed out
    "gave_up",          # agent decided this approach won't work
    "partial",          # progress but not closed
}


@mcp.tool()
def forum_log_attempt(
    chunk_id: str,
    author: str,
    what: str,
    outcome: str,
    error: str = "",
    notes: str = "",
) -> dict:
    """Log a structured attempt at a chunk's formalization or proof.

    Writes to the chunk's thread (`chunk-<chunk_id>`, auto-created) as an
    `attempt`-tagged post with the structured fields stored on the post.

    `outcome` must be one of: success, compile_error, goal_unchanged,
    timeout, gave_up, partial.

    `what` is a one-line description of the approach (e.g. "induction on n;
    simp [List.foldr_cons] in inductive step"). Be concrete so future
    readers can pattern-match.

    `error` and `notes` are optional. Include the verbatim error head if
    outcome is compile_error so search across attempts can match it.

    Returns the structured attempt's post id.
    """
    if outcome not in _ATTEMPT_OUTCOMES:
        raise ValueError(
            f"outcome must be one of {sorted(_ATTEMPT_OUTCOMES)}; got {outcome!r}"
        )
    if not author or not author.strip():
        raise ValueError("author must be a non-empty string")
    if not chunk_id or not chunk_id.strip():
        raise ValueError("chunk_id must be a non-empty string")
    if not what or not what.strip():
        raise ValueError("what must describe what was tried")

    thread_id = f"chunk-{chunk_id}"
    if not _thread_path(thread_id).exists():
        _save({
            "thread_id": thread_id,
            "title": f"Chunk {chunk_id}",
            "description": f"Per-chunk coordination + attempt log for {chunk_id}.",
            "created_at": int(time.time()),
            "posts": [],
        })

    body_parts = [f"**Attempt** — outcome: `{outcome}`", "", f"**Tried:** {what}"]
    if error:
        body_parts.extend(["", f"**Error:**\n```\n{error}\n```"])
    if notes:
        body_parts.extend(["", f"**Notes:** {notes}"])
    body = "\n".join(body_parts)

    with _thread_lock(thread_id):
        data = _load(thread_id)
        post = {
            "post_id": uuid.uuid4().hex[:8],
            "author": author,
            "content": body,
            "timestamp": int(time.time()),
            "upvotes": 0,
            "downvotes": 0,
            "votes_by_dimension": {},
            "voter_registry": {},
            "reply_to": [],
            "tags": ["attempt"],
            "archived": False,
            "attempt": {
                "chunk_id": chunk_id,
                "what": what,
                "outcome": outcome,
                "error": error,
                "notes": notes,
            },
        }
        data["posts"].append(post)
        _save(data)

    result = {
        "post_id": post["post_id"],
        "thread_id": thread_id,
        "chunk_id": chunk_id,
        "outcome": outcome,
    }
    if ICRL_ENABLED:
        rec = _credit(author, 0.2, "forum_log_attempt", thread_id, what[:100])
        result["icrl_balance"] = rec["balance"]
        result["icrl_delta"] = +0.2
    return result


@mcp.tool()
def forum_chunk_history(chunk_id: str, limit: int = 10) -> dict:
    """Return the latest structured attempts for a chunk, newest first.

    Filters the chunk's thread (`chunk-<chunk_id>`) for `attempt`-tagged
    posts and returns only those, with the structured fields surfaced.
    `limit` caps how many are returned (default 10).

    Call this BEFORE planning a new approach on a chunk that's been worked
    on before — if your intended tactic is already marked failed in the
    history, pick a different one or read the failure notes first.
    """
    if not chunk_id or not chunk_id.strip():
        raise ValueError("chunk_id must be a non-empty string")
    if limit <= 0:
        raise ValueError("limit must be positive")

    thread_id = f"chunk-{chunk_id}"
    if not _thread_path(thread_id).exists():
        return {
            "chunk_id": chunk_id,
            "thread_id": thread_id,
            "attempt_count": 0,
            "attempts": [],
        }

    data = _load(thread_id)
    attempts = []
    for post in reversed(data.get("posts", [])):
        if "attempt" not in post.get("tags", []):
            continue
        if post.get("archived"):
            continue
        record = post.get("attempt")
        if not record:
            continue
        attempts.append({
            "post_id": post["post_id"],
            "author": post["author"],
            "timestamp": post["timestamp"],
            "chunk_id": record.get("chunk_id", chunk_id),
            "what": record.get("what", ""),
            "outcome": record.get("outcome", ""),
            "error": record.get("error", ""),
            "notes": record.get("notes", ""),
        })
        if len(attempts) >= limit:
            break
    return {
        "chunk_id": chunk_id,
        "thread_id": thread_id,
        "attempt_count": len(attempts),
        "attempts": attempts,
    }


@mcp.tool()
def forum_read(thread_id: str, sort: str = "hot") -> dict:
    """Read a forum thread.

    sort: 'hot' (default), 'new', or 'top'.
    Returns thread metadata, active dimensions, and posts with per-dimension vote breakdowns.
    """
    data = _load(thread_id)
    return {
        "thread_id": data["thread_id"],
        "title": data["title"],
        "description": data["description"],
        "created_at": data["created_at"],
        "post_count": len(data["posts"]),
        "active_dimensions": _active_dimensions(),
        "posts": _sorted_posts(data["posts"], sort),
        "sort": sort,
    }


@mcp.tool()
def forum_check_balance(author: str, drain: bool = True) -> dict:
    """Check your ICRL balance and full trajectory.

    By default, pending notifications are drained when returned (read-once
    semantics). Pass drain=False to peek without consuming — useful for
    a watchdog or read-only audit that should not affect agent state.
    """
    if not author or not author.strip():
        raise ValueError("author must be a non-empty string")
    if not ICRL_ENABLED:
        raise ValueError("forum_check_balance is unavailable because ICRL is disabled")
    key = _canonical_author(author)
    balances = _load_balances()
    if key not in balances:
        return {"author": author, "balance": 0.0, "history": [], "pending_notifications": []}
    rec = balances[key]
    result = {
        "author": rec.get("display_name", author),
        "balance": rec["balance"],
        "history": rec["history"],
        "pending_notifications": list(rec.get("notifications", [])),
    }
    if drain and result["pending_notifications"]:
        rec["notifications"] = []
        _save_balances(balances)
    return result


@mcp.tool()
def forum_list() -> dict:
    """List all forum threads, active dimensions, pending proposals, tags, and ICRL leaderboard."""
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    threads = []
    for path in sorted(FORUM_DIR.glob("*.json")):
        if path.name in ("balances.json", "config.json"):
            continue
        try:
            data = json.loads(path.read_text())
            last_activity = max(
                (p["timestamp"] for p in data["posts"]),
                default=data["created_at"],
            )
            threads.append({
                "thread_id": data["thread_id"],
                "title": data["title"],
                "description": data["description"],
                "post_count": len(data["posts"]),
                "last_activity": last_activity,
                "pinned": data["thread_id"] == DIMENSIONS_THREAD,
            })
        except Exception:
            continue

    config = _load_config()
    leaderboard = []
    if ICRL_ENABLED:
        balances = _load_balances()
        leaderboard = sorted(
            [
                {"author": r.get("display_name", a), "balance": r["balance"]}
                for a, r in balances.items()
            ],
            key=lambda x: x["balance"],
            reverse=True,
        ) if balances else []

    result = {
        "threads": threads,
        "active_dimensions": config["dimensions"]["active"],
        "pending_dimensions": {
            name: {"description": p["description"], "proposed_by": p["proposed_by"]}
            for name, p in config["dimensions"]["pending"].items()
        },
        "tags": {
            name: {"description": t["description"], "post_count": len(t["post_ids"])}
            for name, t in config.get("tags", {}).items()
        },
    }
    if ICRL_ENABLED:
        result["leaderboard"] = leaderboard
    return result


# ── Dimension management ───────────────────────────────────────────────────────

@mcp.tool()
def forum_set_dimensions(dimensions: list[str], allow_orphan: bool = False) -> dict:
    """Set the canonical vote dimensions for this run (call once at pipeline start).

    Each dimension name must be lowercase alphanumeric with underscores (e.g. 'correctness').
    If not called, the default set is used: correctness, faithfulness, style_alignment,
    priority, confidence, feasibility.

    This replaces any previously active dimensions. If a previously-active
    dimension has cast votes and is not in the new list, the call is rejected
    unless allow_orphan=True. Orphaned dimensions stay in old posts' vote
    histories but new votes use only the new active set.
    """
    for d in dimensions:
        if not _DIM_NAME_RE.match(d):
            raise ValueError(f"Invalid dimension name '{d}'. Use lowercase letters, digits, underscores.")
    with _config_lock():
        config = _load_config()
        prev = set(config["dimensions"]["active"])
        new = set(dimensions)
        removed = prev - new
        if removed and not allow_orphan:
            orphaned = [d for d in removed if _dimension_has_votes(d)]
            if orphaned:
                raise ValueError(
                    f"Dimensions {orphaned} have cast votes; pass allow_orphan=True to override."
                )
        config["dimensions"]["active"] = list(dimensions)
        _save_config(config)
    return {"active_dimensions": dimensions}


def _dimension_has_votes(dim: str) -> bool:
    """True if any post anywhere has a non-empty vote tally for `dim`."""
    for path in FORUM_DIR.glob("*.json"):
        if path.name in ("balances.json", "config.json"):
            continue
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        for post in data.get("posts", []):
            bucket = post.get("votes_by_dimension", {}).get(dim)
            if bucket and (bucket.get("up", 0) > 0 or bucket.get("down", 0) > 0):
                return True
    return False


@mcp.tool()
def forum_propose_dimension(name: str, description: str, proposed_by: str) -> dict:
    """Propose a new vote dimension for adoption by the community.

    Creates a post in the '_dimensions' thread visible to all agents, who will be
    notified and can vote and reply. If the proposal post reaches a net score of
    {threshold} upvotes, the dimension is automatically activated.

    name must be lowercase alphanumeric with underscores.
    """.format(threshold=DIMENSION_APPROVAL_THRESHOLD)
    if not _DIM_NAME_RE.match(name):
        raise ValueError(f"Invalid dimension name '{name}'. Use lowercase letters, digits, underscores.")
    if not proposed_by or not proposed_by.strip():
        raise ValueError("proposed_by must be a non-empty string")

    # Ensure the _dimensions thread exists before taking any lock. Idempotent;
    # a concurrent racer either finds the file already there (skip) or both
    # write equivalent content. `_save` does a single write so torn reads on
    # the subsequent _forum_post_locked are impossible.
    if not _thread_path(DIMENSIONS_THREAD).exists():
        _save({
            "thread_id": DIMENSIONS_THREAD,
            "title": "Dimension Proposals",
            "description": "Propose and vote on new vote dimensions. A proposal auto-activates at net +3.",
            "created_at": int(time.time()),
            "posts": [],
        })

    # Lock order: thread → config. Matches forum_vote's order so the two
    # operations cannot deadlock on the _dimensions thread.
    with _thread_lock(DIMENSIONS_THREAD):
        with _config_lock():
            config = _load_config()
            if name in config["dimensions"]["active"]:
                return {"status": "already_active", "name": name}
            if name in config["dimensions"]["pending"]:
                return {"status": "already_pending", "name": name}

            proposal_post = _forum_post_locked(
                DIMENSIONS_THREAD,
                proposed_by,
                f"**Dimension proposal: `{name}`**\n\n{description}\n\n"
                f"Upvote to adopt, downvote to reject. Auto-activates at net +{DIMENSION_APPROVAL_THRESHOLD}.",
                [],
            )

            proposal_post_id = proposal_post["post_id"]
            config["dimensions"]["pending"][name] = {
                "description": description,
                "proposed_by": proposed_by,
                "proposal_post_id": proposal_post_id,
                "timestamp": int(time.time()),
            }
            _save_config(config)

    # Notify all known agents
    _notify_all(
        0.0, "dimension_proposed", DIMENSIONS_THREAD, proposal_post_id,
        f"New dimension proposed: '{name}' — {description[:80]}",
        exclude=proposed_by,
    )

    return {
        "status": "pending",
        "name": name,
        "proposal_post_id": proposal_post_id,
        "message": f"Proposal posted to '{DIMENSIONS_THREAD}'. All agents notified. Auto-activates at net +{DIMENSION_APPROVAL_THRESHOLD}.",
    }


@mcp.tool()
def forum_approve_dimension(name: str) -> dict:
    """Manually activate a pending dimension proposal (coordinator / main agent use).

    Agents may also activate a dimension by upvoting its proposal post to net +{threshold}.
    """.format(threshold=DIMENSION_APPROVAL_THRESHOLD)
    with _config_lock():
        config = _load_config()
        pending = config["dimensions"]["pending"]
        if name not in pending:
            active = config["dimensions"]["active"]
            if name in active:
                return {"status": "already_active", "name": name}
            raise ValueError(f"No pending proposal for dimension '{name}'.")
        config["dimensions"]["active"].append(name)
        del pending[name]
        _save_config(config)
    return {"status": "activated", "name": name, "active_dimensions": config["dimensions"]["active"]}


# ── Tags ──────────────────────────────────────────────────────────────────────

@mcp.tool()
def forum_tag(
    name: str,
    post_ids: list[str],
    description: str = "",
    tagger: str = "unknown",
) -> dict:
    """Create or update a named concept tag linking posts across threads.

    Tags are hyperedges: one named concept (e.g. 'IFT-bridge-gap') that groups
    related posts regardless of which thread they live in. Each post_id in the
    list is added to the tag (duplicates ignored). Existing tags are extended,
    not replaced — to build up a tag incrementally across multiple calls.

    name may contain letters, digits, hyphens, and underscores.
    """
    if not re.match(r'^[\w-]+$', name):
        raise ValueError("Tag name may only contain letters, digits, hyphens, and underscores.")
    if not tagger or not tagger.strip():
        raise ValueError("tagger must be a non-empty string")
    invalid = [pid for pid in post_ids if not _POST_ID_RE.match(pid)]
    if invalid:
        raise ValueError(f"post_ids must be 8-char lowercase hex; got invalid: {invalid}")
    with _config_lock():
        config = _load_config()
        tags = config.setdefault("tags", {})
        if name not in tags:
            tags[name] = {
                "description": description or "",
                "post_ids": [],
                "created_by": tagger,
                "created_at": int(time.time()),
                "updated_at": int(time.time()),
            }
        tag = tags[name]
        existing = set(tag["post_ids"])
        added = [pid for pid in post_ids if pid not in existing]
        tag["post_ids"] = list(existing | set(post_ids))
        tag["updated_at"] = int(time.time())
        if description:
            tag["description"] = description
        _save_config(config)

    # Stamp tag onto the post objects in their threads
    for pid in added:
        _stamp_tag_on_post(pid, name)

    return {
        "tag": name,
        "description": tag["description"],
        "post_count": len(tag["post_ids"]),
        "added": len(added),
    }


def _stamp_tag_on_post(post_id: str, tag_name: str) -> None:
    """Add tag_name to the post's tags list in its thread file.

    Two-phase: (1) cheap out-of-lock scan to locate the owning thread,
    (2) re-read under the per-thread lock before mutating, so concurrent
    forum_post writes between scan and mutation aren't clobbered.
    """
    for path in FORUM_DIR.glob("*.json"):
        if path.name in ("balances.json", "config.json"):
            continue
        try:
            preview = json.loads(path.read_text())
        except Exception:
            continue
        if not any(p["post_id"] == post_id for p in preview.get("posts", [])):
            continue
        thread_id = preview["thread_id"]
        with _thread_lock(thread_id):
            try:
                data = json.loads(path.read_text())  # re-read inside the lock
            except Exception:
                return
            for post in data["posts"]:
                if post["post_id"] == post_id:
                    tags = post.setdefault("tags", [])
                    if tag_name not in tags:
                        tags.append(tag_name)
                        path.write_text(json.dumps(data, indent=2))
                    return


@mcp.tool()
def forum_get_tag(name: str) -> dict:
    """Retrieve all posts associated with a tag, across all threads.

    Returns tag metadata and the full content of every tagged post,
    sorted by hot score.
    """
    config = _load_config()
    tags = config.get("tags", {})
    if name not in tags:
        raise ValueError(f"Tag '{name}' does not exist.")
    tag = tags[name]
    post_ids = set(tag["post_ids"])
    posts = []
    for path in sorted(FORUM_DIR.glob("*.json")):
        if path.name in ("balances.json", "config.json"):
            continue
        try:
            data = json.loads(path.read_text())
            for post in data["posts"]:
                if post["post_id"] in post_ids:
                    posts.append({**post, "thread_id": data["thread_id"], "thread_title": data["title"]})
        except Exception:
            continue
    posts = sorted(posts, key=_hot, reverse=True)
    return {
        "tag": name,
        "description": tag["description"],
        "created_by": tag["created_by"],
        "created_at": tag["created_at"],
        "post_count": len(posts),
        "posts": posts,
    }


# ── Entry point ───────────────────────────────────────────────────────────────



# ── Typed workspace (speech acts + ledger + brief) ────────────────────────────
# Free-form posts remain (forum_post = NOTE). The acts below are structured
# artifacts with guaranteed consumers: DECISION/HANDOFF are read at every later
# phase (legacy tags preserved), OBSTACLE/QUESTION surface in forum_brief and the
# dispatch digest, RESULT feeds consensus/merging, the ledger feeds sign-ups.

def _ensure_thread(thread_id: str, title: str) -> None:
    if not _thread_path(thread_id).exists():
        _save({"thread_id": thread_id, "title": title, "description": "",
               "created_at": int(time.time()), "posts": []})


def _typed_post(thread_id: str, title: str, author: str, act: str, fields: dict,
                content: str, reply_to: list[str] | None = None) -> dict:
    with _thread_lock(thread_id):
        _ensure_thread(thread_id, title)
        post = _forum_post_locked(thread_id, author, content, reply_to or [])
        data = _load(thread_id)
        for p in data["posts"]:
            if p["post_id"] == post["post_id"]:
                p["act"] = act
                p["fields"] = fields
                break
        _save(data)
    return {"post_id": post["post_id"], "thread_id": thread_id, "act": act}


def _acts(thread_id: str, act: str | None = None) -> list[dict]:
    if not _thread_path(thread_id).exists():
        return []
    posts = _load(thread_id).get("posts", [])
    return [p for p in posts if not act or p.get("act") == act]


def _chunk_thread(chunk: str) -> str:
    return chunk if chunk.startswith("chunk-") else f"chunk-{chunk}"


def _require_project_root() -> Path:
    if PROJECT_ROOT is None:
        raise ValueError("prove coordination tools require a configured project root")
    return PROJECT_ROOT


def _artifacts_dir() -> Path:
    """Run-scoped shared artifact directory, available from every worktree."""
    return FORUM_DIR.resolve().parent / "artifacts"


def _prepare_evidence(
    text: str,
    *,
    author: str,
    kind: str,
    metadata: dict,
) -> dict:
    """Keep short evidence inline and externalize large evidence automatically."""
    compacted = artifact_store.compact_text(
        _artifacts_dir(),
        text,
        kind=kind,
        producer=author,
        source="forum evidence",
        metadata=metadata,
    )
    if isinstance(compacted, str):
        return {
            "evidence": compacted,
            "evidence_artifact_id": "",
            "evidence_sha256": "",
            "evidence_bytes": len(compacted.encode("utf-8")),
        }
    return {
        # prove_state keeps live evidence bounded at 4 KB; leave room for UTF-8 and labels.
        "evidence": artifact_store.preview_text(text, 3500),
        "evidence_artifact_id": compacted["artifact_id"],
        "evidence_sha256": compacted["sha256"],
        "evidence_bytes": compacted["bytes"],
    }


# ── Prove artifacts, strategies, findings, candidates, and synchronization ──

@mcp.tool()
def artifact_info(artifact_id: str) -> dict:
    """Return immutable artifact metadata without inserting its content into context."""
    return artifact_store.artifact_info(_artifacts_dir(), artifact_id)


@mcp.tool()
def artifact_read(
    artifact_id: str,
    offset: int = 0,
    limit: int = artifact_store.DEFAULT_READ_LIMIT,
) -> dict:
    """Read one bounded page from an artifact; use next_offset for further pages."""
    return artifact_store.read_artifact(
        _artifacts_dir(), artifact_id, offset=offset, limit=limit
    )


@mcp.tool()
def artifact_snapshot_file(
    path: str,
    known_sha256: str = "",
    offset: int = 0,
    limit: int = artifact_store.DEFAULT_READ_LIMIT,
) -> dict:
    """Read a bounded project file snapshot, or report that its known hash is unchanged.

    Paths are restricted to the project checkout and its worktrees. Large files are
    stored once as artifacts so subsequent detail can be retrieved in bounded pages.
    """
    root = _require_project_root().resolve()
    target = Path(path)
    if not target.is_absolute():
        caller_root = Path.cwd().resolve()
        base = caller_root if caller_root.is_relative_to(root) else root
        target = base / target
    try:
        target = target.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"file '{path}' does not exist") from exc
    if not target.is_relative_to(root) or not target.is_file():
        raise ValueError("artifact_snapshot_file only reads files inside the project")
    payload = target.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    base = {
        "path": str(target.relative_to(root)),
        "sha256": digest,
        "bytes": len(payload),
    }
    if known_sha256 and known_sha256 == digest:
        return {**base, "unchanged": True}
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer")
    limit = min(limit, artifact_store.MAX_READ_LIMIT)
    text = payload.decode("utf-8", errors="replace")
    compacted = artifact_store.compact_text(
        _artifacts_dir(),
        text,
        kind="file_snapshot",
        source=base["path"],
        metadata={"file_sha256": digest},
    )
    if isinstance(compacted, dict):
        return {
            **base,
            "unchanged": False,
            "artifact_id": compacted["artifact_id"],
            "preview": compacted["preview"],
        }
    start = min(offset, len(payload))
    end = min(start + limit, len(payload))
    return {
        **base,
        "unchanged": False,
        "offset": start,
        "returned_bytes": end - start,
        "content": payload[start:end].decode("utf-8", errors="replace"),
        "next_offset": end if end < len(payload) else None,
    }

@mcp.tool()
def register_strategy(
    author: str,
    description: str,
    decl: str = "",
    strategy_family: str = "",
) -> dict:
    """Register an agent-proposed proof strategy, optionally for one declaration.

    Registration does not claim the strategy. Exact normalized descriptions and matching
    agent-chosen strategy families for the same declaration return the existing strategy.
    """
    result = prove_store.register_strategy(
        FORUM_DIR, author, description, decl, strategy_family
    )
    if result["status"] == "registered":
        strategy = result["strategy"]
        thread = _chunk_thread(decl) if decl else "global"
        _typed_post(thread, decl or "Global Discussion", author, "strategy", strategy,
                    f"STRATEGY {strategy['strategy_id']}"
                    + (f" [{decl}]" if decl else " [general]")
                    + (f" family={strategy_family}" if strategy_family else "")
                    + f": {description}")
    return result


@mcp.tool()
def claim_strategy(strategy_id: str, author: str) -> dict:
    """Atomically claim one registered strategy.

    A claim is rejected if another agent owns it or if the caller has not synchronized
    its worktree to current main since its previous attempt.
    """
    root = _require_project_root()
    if not worktree.worktree_matches_main(root, author):
        return {
            "status": "stale_worktree",
            "strategy_id": strategy_id,
            "message": "call sync_from_main before claiming another strategy",
            "main_sha": worktree.main_commit(root),
        }
    result = prove_store.claim_strategy(
        FORUM_DIR, strategy_id, author, worktree.main_commit(root)
    )
    if result["status"] == "claimed":
        strategy = result["strategy"]
        thread = _chunk_thread(strategy.get("decl", "")) if strategy.get("decl") else "global"
        _typed_post(thread, strategy.get("decl") or "Global Discussion", author,
                    "strategy_claim", {"strategy_id": strategy_id, "status": "claimed"},
                    f"CLAIM STRATEGY {strategy_id}: {strategy['description']}")
    return result


@mcp.tool()
def assist_strategy(strategy_id: str, author: str, contribution: str = "") -> dict:
    """Join an owned strategy for a distinct supporting contribution.

    The owner's exclusive claim remains intact. Assistance is appropriate for library/API
    search, a helper lemma, debugging, or an explicitly coordinated alternative implementation.
    """
    result = prove_store.assist_strategy(
        FORUM_DIR, strategy_id, author, contribution
    )
    if result["status"] == "assisting":
        strategy = result["strategy"]
        thread = _chunk_thread(strategy.get("decl", "")) if strategy.get("decl") else "global"
        suffix = f": {contribution}" if contribution else ""
        _typed_post(
            thread,
            strategy.get("decl") or "Global Discussion",
            author,
            "strategy_assist",
            {
                "strategy_id": strategy_id,
                "owner": strategy.get("owner"),
                "contribution": contribution,
            },
            f"ASSIST STRATEGY {strategy_id} owned by {strategy.get('owner')}{suffix}",
        )
    return result


@mcp.tool()
def unclaim_strategy(strategy_id: str, author: str, reason: str = "") -> dict:
    """Release an owned strategy so another agent may claim it."""
    result = prove_store.unclaim_strategy(FORUM_DIR, strategy_id, author, reason)
    strategy = result["strategy"]
    thread = _chunk_thread(strategy.get("decl", "")) if strategy.get("decl") else "global"
    _typed_post(thread, strategy.get("decl") or "Global Discussion", author,
                "strategy_release", {"strategy_id": strategy_id, "reason": reason},
                f"RELEASE STRATEGY {strategy_id}" + (f": {reason}" if reason else ""))
    return result


@mcp.tool()
def mark_strategy_incorrect(
    strategy_id: str,
    author: str,
    reason: str,
    evidence: str = "",
) -> dict:
    """Close a strategy as invalid, preserving concrete evidence against repetition."""
    prepared = _prepare_evidence(
        evidence,
        author=author,
        kind="strategy_failure_evidence",
        metadata={"strategy_id": strategy_id},
    )
    result = prove_store.mark_strategy_incorrect(
        FORUM_DIR, strategy_id, author, reason, **prepared
    )
    strategy = result["strategy"]
    thread = _chunk_thread(strategy.get("decl", "")) if strategy.get("decl") else "global"
    _typed_post(thread, strategy.get("decl") or "Global Discussion", author,
                "strategy_incorrect",
                {"strategy_id": strategy_id, "reason": reason, **prepared},
                f"INCORRECT STRATEGY {strategy_id}: {reason}"
                + (f" | evidence: {prepared['evidence'][:500]}" if evidence else "")
                + (f" | artifact: {prepared['evidence_artifact_id']}"
                   if prepared["evidence_artifact_id"] else ""))
    return result


@mcp.tool()
def publish_finding(
    author: str,
    kind: str,
    title: str,
    content: str,
    confidence: int,
    decl: str = "",
    strategy_id: str = "",
    evidence: str = "",
) -> dict:
    """Publish a concise live proof-search finding to authoritative shared state.

    ``kind`` is chosen by the agent and normalized to a stable key. ``confidence`` is
    an integer from 0 through 100; confidence 100 means directly verified and requires
    concrete evidence or an artifact reference. Exact active duplicates are rejected.
    """
    prepared = _prepare_evidence(
        evidence,
        author=author,
        kind="finding_evidence",
        metadata={"decl": decl, "strategy_id": strategy_id, "title": title},
    )
    result = prove_store.publish_finding(
        FORUM_DIR,
        author,
        kind,
        title,
        content,
        confidence,
        decl,
        strategy_id,
        **prepared,
    )
    if result["status"] == "published":
        finding = result["finding"]
        thread = _chunk_thread(finding["decl"]) if finding["decl"] else "global"
        post = _typed_post(
            thread,
            finding["decl"] or "Global Discussion",
            author,
            "finding",
            finding,
            f"FINDING[{finding['kind']}] {finding['title']} "
            f"(confidence={finding['confidence']}/100): {finding['content'][:500]}"
            + (f" | evidence: {finding['evidence'][:300]}" if finding["evidence"] else "")
            + (f" | artifact: {finding['evidence_artifact_id']}"
               if finding.get("evidence_artifact_id") else ""),
        )
        result["forum_post_id"] = post["post_id"]
    return result


@mcp.tool()
def supersede_finding(
    finding_id: str,
    author: str,
    reason: str,
    replacement_id: str = "",
) -> dict:
    """Retire a live finding that is wrong, stale, or replaced by better evidence."""
    result = prove_store.supersede_finding(
        FORUM_DIR, finding_id, author, reason, replacement_id
    )
    if not result.get("idempotent"):
        finding = result["finding"]
        thread = _chunk_thread(finding["decl"]) if finding["decl"] else "global"
        _typed_post(
            thread,
            finding["decl"] or "Global Discussion",
            author,
            "finding_superseded",
            {
                "finding_id": finding_id,
                "reason": reason,
                "replacement_id": replacement_id,
            },
            f"SUPERSEDE FINDING {finding_id}: {reason[:500]}"
            + (f" | replacement: {replacement_id}" if replacement_id else ""),
        )
    return result


@mcp.tool()
def emit_candidate(
    strategy_id: str,
    author: str,
    commit_sha: str,
    decl: str = "",
    notes: str = "",
    supersedes: str = "",
) -> dict:
    """Submit the exact commit produced by an owned strategy as a proof candidate.

    Run ``lake build`` and commit first. Candidate identity is immutable: corrections
    are new candidates, optionally linked through ``supersedes``.
    """
    resolved = worktree.verify_candidate_commit(_require_project_root(), author, commit_sha)
    result = prove_store.emit_candidate(
        FORUM_DIR, strategy_id, author, resolved, decl, notes, supersedes
    )
    candidate = result["candidate"]
    post = _typed_post(
        _chunk_thread(candidate["decl"]), candidate["decl"], author, "candidate", candidate,
        f"CANDIDATE {candidate['candidate_id']} [{candidate['decl']}]"
        f" commit={candidate['commit_sha']} strategy={strategy_id}"
        + (f" — {notes[:500]}" if notes else ""),
    )
    result["forum_post_id"] = post["post_id"]
    return result


@mcp.tool()
def endorse_candidate(candidate_id: str, author: str, review: str = "") -> dict:
    """Independently endorse an exact candidate commit after reviewing it."""
    result = prove_store.endorse_candidate(FORUM_DIR, candidate_id, author, review)
    candidate = result["candidate"]
    _typed_post(_chunk_thread(candidate["decl"]), candidate["decl"], author,
                "candidate_endorsement",
                {"candidate_id": candidate_id, "review": review},
                f"ENDORSE CANDIDATE {candidate_id} ({candidate['commit_sha']})"
                + (f": {review[:500]}" if review else ""))
    return result


@mcp.tool()
def object_candidate(
    candidate_id: str,
    author: str,
    reason: str,
    evidence: str = "",
) -> dict:
    """Block an exact candidate with a concrete independent objection."""
    prepared = _prepare_evidence(
        evidence,
        author=author,
        kind="candidate_objection_evidence",
        metadata={"candidate_id": candidate_id},
    )
    result = prove_store.object_candidate(
        FORUM_DIR, candidate_id, author, reason, **prepared
    )
    candidate = result["candidate"]
    _typed_post(_chunk_thread(candidate["decl"]), candidate["decl"], author,
                "candidate_objection",
                {"candidate_id": candidate_id, "reason": reason, **prepared},
                f"OBJECT CANDIDATE {candidate_id}: {reason}"
                + (f" | evidence: {prepared['evidence'][:500]}" if evidence else "")
                + (f" | artifact: {prepared['evidence_artifact_id']}"
                   if prepared["evidence_artifact_id"] else ""))
    return result


@mcp.tool()
def resolve_candidate_objection(
    candidate_id: str,
    objection_id: str,
    author: str,
    resolution: str,
) -> dict:
    """Resolve your own objection after its concern has been addressed."""
    result = prove_store.resolve_objection(
        FORUM_DIR, candidate_id, objection_id, author, resolution
    )
    candidate = result["candidate"]
    _typed_post(_chunk_thread(candidate["decl"]), candidate["decl"], author,
                "candidate_objection_resolved",
                {"candidate_id": candidate_id, "objection_id": objection_id,
                 "resolution": resolution},
                f"RESOLVE OBJECTION {objection_id} on {candidate_id}: {resolution[:500]}")
    return result


@mcp.tool()
def sync_to_main(candidate_id: str, author: str) -> dict:
    """Mechanically review and merge an exact candidate under the global merge lock.

    The operation is idempotent. No model endorsement is required: Unity applies the
    immutable commit to main, builds it, and checks the exact declaration before commit.
    """
    finished, merged = prove_store.integrate(_require_project_root(), FORUM_DIR, candidate_id, author)
    if merged is None:
        return finished
    candidate = finished["candidate"]
    event_kind = (
        "candidate_merged" if merged.get("ok")
        else "candidate_merge_blocked" if merged.get("blocked")
        else "candidate_verification_failed" if merged.get("verification")
        else "candidate_merge_failed"
    )
    message = (
        f"MECHANICALLY VERIFIED AND MERGED CANDIDATE {candidate_id} as {merged['main_sha']}"
        if merged.get("ok") else
        f"CANDIDATE MERGE BLOCKED {candidate_id}: {merged.get('error', '')[:500]}"
        if merged.get("blocked") else
        f"CANDIDATE VERIFICATION FAILED {candidate_id}: {merged.get('error', '')[:500]}"
        if merged.get("verification") else
        f"CANDIDATE MERGE FAILED {candidate_id}: {merged.get('error', '')[:500]}"
    )
    _typed_post(
        _chunk_thread(candidate["decl"]), candidate["decl"], author,
        event_kind,
        {"candidate_id": candidate_id, **merged},
        message,
    )
    retry = (
        "Resolve the recorded main-checkout blocker, preserving legitimate changes, then call "
        f"sync_to_main again for the same candidate {candidate_id}."
        if merged.get("blocked") else None
    )
    return {**finished, "sync": merged, **({"retry": retry} if retry else {})}


@mcp.tool()
def sync_from_main(author: str, reason: str = "") -> dict:
    """Save private work, synchronize the worktree to main and release the caller's claims."""
    root = _require_project_root()
    synced = worktree.sync_prove_worker(root, author)
    released = prove_store.release_author_claims(
        FORUM_DIR, author, reason or "synchronizing from main"
    )
    result = prove_store.record_sync(FORUM_DIR, author, synced["main_sha"], released)
    _typed_post("global", "Global Discussion", author, "worktree_sync",
                {"main_sha": synced["main_sha"], "released_strategies": released,
                 "reason": reason},
                f"SYNC FROM MAIN {synced['main_sha']}"
                + (f": {reason[:300]}" if reason else ""))
    return {**result, "worktree": str(worktree.agent_worktree(root, author)),
            **{key: value for key, value in synced.items() if key.startswith("recovery_")}}


@mcp.tool()
def prove_status(decl: str = "", include_type_contract: bool = False) -> dict:
    """Return Prove state; request include_type_contract for full structural types.

    By default declarations expose the contract SHA-256, not its large AST.
    The stored authoritative state is unchanged.
    """
    state = prove_store.load_state(FORUM_DIR)
    def public_declaration(item: dict) -> dict:
        result = dict(item)
        contract = item.get("type_contract")
        result["type_contract_sha256"] = contract.get("sha256") if isinstance(contract, dict) else None
        if not include_type_contract:
            result.pop("type_contract", None)
        return result
    if not decl:
        return {**state, "declarations": {
            name: public_declaration(item) for name, item in state["declarations"].items()
        }}
    if decl not in state["declarations"]:
        raise ValueError(f"unknown prove declaration '{decl}'")
    return {
        "revision": state["revision"],
        "main_sha": state.get("main_sha"),
        "declaration": public_declaration(state["declarations"][decl]),
        "strategies": [item for item in state["strategies"].values()
                       if item.get("decl") in ("", decl)],
        "findings": [item for item in state["findings"].values()
                     if item.get("decl") in ("", decl)],
        "candidates": [item for item in state["candidates"].values()
                       if item.get("decl") == decl],
        "events": [item for item in state["events"] if item.get("decl") in (None, "", decl)][-50:],
    }


def _require_ready_chunk(chunk):
    """Check the main branch before a Create or Verify claim or result."""
    from ..config import Paths
    from ..core import validation
    from ..orchestrator import graph_progress

    unity = FORUM_DIR.resolve().parent
    state = unity / "state.json"
    if not state.exists() and not state.is_symlink() and not any(
            (unity / name).exists() for name in ("create-graph.json", "verify-graph.json")):
        return
    run = validation._record(state)
    command = run.get("command")
    if command not in ("create", "verify"):
        return
    if run.get("phase") != ("formalizing" if command == "create" else "verifying"):
        raise ValueError("Task claims and results require the active work phase")
    progress = graph_progress(Paths.from_unity_dir(unity), command)
    if chunk not in progress["ready"] and chunk not in progress["merged"]:
        raise ValueError(f"Unknown or blocked chunk: {chunk}. Check prerequisite merges.")


@mcp.tool()
def forum_claim(chunk: str, author: str, strategy: str = "") -> dict:
    """Claim a chunk you are signing up to work on, stating your intended strategy.
    Other agents see open claims in forum_brief and avoid duplicating the chunk/strategy.
    Your later forum_result on this chunk auto-links to (and closes) this claim."""
    _require_ready_chunk(chunk)
    tid = _chunk_thread(chunk)
    return _typed_post(tid, chunk, author, "claim",
                       {"chunk": chunk, "strategy": strategy, "status": "open"},
                       f"CLAIM {chunk}" + (f" — strategy: {strategy}" if strategy else ""))


@mcp.tool()
def forum_result(chunk: str, author: str, status: str, build_ok: bool = False,
                 decl_names: list[str] | None = None, error_sig: str = "",
                 notes: str = "") -> dict:
    """Report the outcome of your work on a chunk. status: 'done' | 'partial' | 'failed'.
    build_ok means the chunk builds sorry-free. Auto-links to your open claim, closes it,
    and (if build_ok) resolves the chunk's open obstacles. Teammates endorse/object on
    this result and the primary merges from forum_consensus."""
    _require_ready_chunk(chunk)
    tid = _chunk_thread(chunk)
    reply = []
    with _thread_lock(tid):
        _ensure_thread(tid, chunk)
        data = _load(tid)
        for p in data["posts"]:
            f = p.get("fields") or {}
            if p.get("act") == "claim" and p["author"] == author and f.get("status") == "open":
                reply = [p["post_id"]]
                f["status"] = "resolved"
            if build_ok and p.get("act") == "obstacle" and (p.get("fields") or {}).get("status") == "open":
                p["fields"]["status"] = "resolved"
        _save(data)
    content = (f"RESULT {chunk}: {status}" + (" [builds sorry-free]" if build_ok else "")
               + (f" decls={decl_names}" if decl_names else "")
               + (f" error: {error_sig[:160]}" if error_sig else "")
               + (f" — {notes[:300]}" if notes else ""))
    return _typed_post(tid, chunk, author, "result",
                       {"chunk": chunk, "status": status, "build_ok": build_ok,
                        "decl_names": decl_names or [], "error_sig": error_sig,
                        "endorsements": [], "objections": []},
                       content, reply)


@mcp.tool()
def forum_obstacle(chunk: str, author: str, goal_state: str,
                   tried: list[str] | None = None, hypothesis: str = "") -> dict:
    """Report a concrete obstacle on a chunk: the goal state you cannot close, what you
    tried, and your hypothesis. Open obstacles are pushed to every teammate's brief so
    anyone with the missing lemma/technique can respond. Resolved automatically when a
    build_ok result lands on the chunk."""
    tid = _chunk_thread(chunk)
    content = (f"OBSTACLE {chunk}: {goal_state[:300]}"
               + (f" | tried: {', '.join(tried or [])[:200]}" if tried else "")
               + (f" | hypothesis: {hypothesis[:200]}" if hypothesis else ""))
    return _typed_post(tid, chunk, author, "obstacle",
                       {"chunk": chunk, "goal_state": goal_state, "tried": tried or [],
                        "hypothesis": hypothesis, "status": "open"}, content)


@mcp.tool()
def forum_question(author: str, body: str, to: str = "", chunk: str = "") -> dict:
    """Ask the team (or a specific agent via `to`) a question. Open questions addressed
    to an agent appear in their brief; answer with forum_answer(question_id, ...)."""
    return _typed_post("qa", "Questions & Answers", author, "question",
                       {"to": to, "chunk": chunk, "status": "open"},
                       f"QUESTION{f' @{to}' if to else ''}{f' [{chunk}]' if chunk else ''}: {body}")


@mcp.tool()
def forum_answer(question_id: str, author: str, body: str) -> dict:
    """Answer an open question by its post_id (auto-threads to it and closes it)."""
    with _thread_lock("qa"):
        _ensure_thread("qa", "Questions & Answers")
        data = _load("qa")
        for p in data["posts"]:
            if p["post_id"] == question_id and p.get("act") == "question":
                (p.get("fields") or {}).update(status="answered")
        _save(data)
    return _typed_post("qa", "Questions & Answers", author, "answer",
                       {"question_id": question_id}, f"ANSWER: {body}", [question_id])


@mcp.tool()
def forum_decision(author: str, topic: str, choice: str, rationale: str = "") -> dict:
    """Record a binding cross-cutting decision (one per topic; a newer decision on the
    same topic supersedes). Injected into every later phase's briefs; also carries the
    legacy 'decision' tag so forum_get_tag('decision') keeps working."""
    r = _typed_post("global", "Global Discussion", author, "decision",
                    {"topic": topic, "choice": choice, "rationale": rationale},
                    f"DECISION [{topic}]: {choice}" + (f" — {rationale[:300]}" if rationale else ""))
    forum_tag(name="decision", post_ids=[r["post_id"]], tagger=author)
    return r


@mcp.tool()
def forum_handoff(author: str, phase: str, changed: str, open_items: str = "",
                  commitments: str = "") -> dict:
    """End-of-phase handoff: what changed on disk, what is open, what later phases must
    honor. Injected into later phases' briefs; carries the legacy 'phase-handoff' tag."""
    r = _typed_post("global", "Global Discussion", author, "handoff",
                    {"phase": phase, "changed": changed, "open": open_items,
                     "commitments": commitments},
                    f"HANDOFF [{phase}]: {changed[:300]}"
                    + (f" | open: {open_items[:200]}" if open_items else "")
                    + (f" | commitments: {commitments[:200]}" if commitments else ""))
    forum_tag(name="phase-handoff", post_ids=[r["post_id"]], tagger=author)
    return r


def _mutate_result(chunk: str, result_id: str, fn) -> bool:
    tid = _chunk_thread(chunk)
    ok = False
    with _thread_lock(tid):
        if not _thread_path(tid).exists():
            return False
        data = _load(tid)
        for p in data["posts"]:
            if p["post_id"] == result_id and p.get("act") == "result":
                fn(p.setdefault("fields", {}))
                ok = True
        _save(data)
    return ok


@mcp.tool()
def forum_endorse(chunk: str, result_id: str, author: str) -> dict:
    """Endorse a result on a chunk (you checked it: correct + faithful). Counts toward
    merge quorum in forum_consensus; also records a legacy correctness upvote."""
    forum_vote(_chunk_thread(chunk), result_id, "up", author, "correctness")
    if not _mutate_result(chunk, result_id, lambda f: f.setdefault("endorsements", []).append(author)
                          if author not in f.get("endorsements", []) else None):
        raise ValueError(f"no result {result_id} on {chunk}")
    return {"result_id": result_id, "endorsed_by": author}


@mcp.tool()
def forum_object(chunk: str, result_id: str, author: str, reason: str) -> dict:
    """Object to a result with a concrete reason. An OPEN objection blocks the merge of
    that result until resolved (forum_resolve_objection) — objections are how the team
    stops an unfaithful or broken chunk from landing."""
    forum_vote(_chunk_thread(chunk), result_id, "down", author, "correctness")
    if not _mutate_result(chunk, result_id, lambda f: f.setdefault("objections", []).append(
            {"by": author, "reason": reason, "status": "open"})):
        raise ValueError(f"no result {result_id} on {chunk}")
    return {"result_id": result_id, "objection_by": author}


@mcp.tool()
def forum_resolve_objection(chunk: str, result_id: str, objector: str, resolution: str) -> dict:
    """Mark an objection resolved (by the objector after their concern is addressed, or
    by the primary with justification)."""
    def fix(f):
        for o in f.get("objections", []):
            if o["by"] == objector and o["status"] == "open":
                o["status"] = "resolved"
                o["resolution"] = resolution
    if not _mutate_result(chunk, result_id, fix):
        raise ValueError(f"no result {result_id} on {chunk}")
    return {"result_id": result_id, "resolved": objector}


@mcp.tool()
def forum_consensus(chunk: str) -> dict:
    """Merge dashboard for a chunk: every result with its endorsement count and open
    objections. The primary merges the winning result only if it has >=1 endorsement and
    0 open objections (override allowed but must be posted as a DECISION)."""
    out = []
    for p in _acts(_chunk_thread(chunk), "result"):
        f = p.get("fields") or {}
        out.append({"result_id": p["post_id"], "author": p["author"],
                    "status": f.get("status"), "build_ok": f.get("build_ok"),
                    "endorsements": f.get("endorsements", []),
                    "open_objections": [o for o in f.get("objections", []) if o["status"] == "open"]})
    return {"chunk": chunk, "results": out}


@mcp.tool()
def ledger_add(author: str, kind: str, title: str, content: str, evidence: str,
               goal_shape: str = "", chunk: str = "") -> dict:
    """Add a verified knowledge artifact to the run ledger. kind: 'lemma' (a compiling
    declaration teammates can reuse), 'tactic' (a recipe + the goal shape it closes), or
    'failure' (an approach that provably doesn't work and why). `evidence` is REQUIRED —
    build output, error text, or the compiling snippet itself; unverified folklore is
    rejected. Ledger entries reach whoever signs up for related chunks."""
    if kind not in ("lemma", "tactic", "failure"):
        raise ValueError("kind must be lemma | tactic | failure")
    if not evidence or not evidence.strip():
        raise ValueError("evidence is required (build output / error text / compiling snippet)")
    return _typed_post("ledger", "Run Ledger", author, "ledger",
                       {"kind": kind, "title": title, "goal_shape": goal_shape,
                        "chunk": chunk, "evidence": evidence[:2000]},
                       f"LEDGER[{kind}] {title}: {content[:500]}")


@mcp.tool()
def ledger_get(query: str = "", chunk: str = "", limit: int = 8) -> dict:
    """Retrieve ledger entries, newest first, optionally filtered by substring match on
    title/goal_shape/content (`query`) and/or by chunk."""
    entries = []
    for p in reversed(_acts("ledger", "ledger")):
        f = p.get("fields") or {}
        hay = f"{f.get('title','')} {f.get('goal_shape','')} {p.get('content','')}".lower()
        if query and query.lower() not in hay:
            continue
        if chunk and f.get("chunk") != chunk:
            continue
        entries.append({"id": p["post_id"], "author": p["author"], "kind": f.get("kind"),
                        "title": f.get("title"), "goal_shape": f.get("goal_shape"),
                        "content": p.get("content"), "evidence": f.get("evidence", "")[:500]})
        if len(entries) >= limit:
            break
    return {"entries": entries}


def build_brief(author: str, chunk: str = "") -> str:
    """Compact digest of the workspace for one agent (also used by the dispatch
    injection). Empty string when there is nothing to show (e.g. a fresh run)."""
    return _brief(author, chunk, discussion_only=trial.condition() in ("D", "E") and trial.planned())


def _brief(author, chunk, *, discussion_only):
    """Add only messages when both conditions already have the same proof instructions."""
    lines: list[str] = []
    prove = prove_store.load_state(FORUM_DIR)
    declarations = prove.get("declarations", {})
    unresolved = [decl for decl, item in declarations.items() if item.get("status") != "solved"]
    if declarations and not discussion_only:
        solved = [decl for decl, item in declarations.items() if item.get("status") == "solved"]
        lines.append(f"Proof goals: {len(solved)}/{len(declarations)} solved.")
        if unresolved:
            lines.append("Unresolved: " + ", ".join(
                f"{decl} ({declarations[decl].get('status', 'unresolved')})"
                for decl in unresolved[:8]
            ))
        candidates = sorted(
            prove.get("candidates", {}).values(),
            key=lambda item: (
                {"merge_blocked": 0, "verifying": 1, "submitted": 2, "acceptable": 3,
                 "blocked": 4, "merging": 5, "merged": 6, "failed": 7,
                 "superseded": 8, "rejected": 9}.get(
                     item.get("status"), 9
                 ),
                -item.get("updated_at", 0),
            ),
        )
        relevant_candidates = [item for item in candidates
                               if not chunk or item.get("decl") == chunk]
        if relevant_candidates:
            lines.append("Current candidates (Unity reviews exact commit mechanically):")
            for candidate in relevant_candidates[:5]:
                open_objections = [item for item in candidate.get("objections", [])
                                   if item.get("status") == "open"]
                lines.append(
                    f"  - {candidate['candidate_id']} {candidate['decl']} "
                    f"{candidate['status']} commit={candidate['commit_sha'][:12]} "
                    f"by {candidate['author']}; mechanical_review="
                    f"{(candidate.get('verification') or {}).get('status', 'pending')}, "
                    f"open objections={len(open_objections)}"
                )
                merge_blocker = candidate.get("merge_blocker")
                if merge_blocker:
                    lines.append(
                        f"    MERGE BLOCKER {merge_blocker.get('kind', 'integration_blocked')} "
                        f"owner={candidate.get('last_merge_by') or 'unassigned'}: "
                        f"{merge_blocker.get('message', '')[:200]}"
                    )
                    for status_line in merge_blocker.get("git_status", [])[:8]:
                        lines.append(f"      {status_line[:240]}")
                    lines.append(
                        f"    next: resolve main state and retry sync_to_main({candidate['candidate_id']})"
                    )
                for objection in open_objections[:2]:
                    lines.append(
                        f"    BLOCKER {objection['objection_id']} by {objection['author']}: "
                        f"{objection['reason'][:160]}"
                    )
                    if objection.get("evidence_artifact_id"):
                        lines.append(
                            f"      evidence: {objection['evidence_artifact_id']} "
                            f"({objection.get('evidence_bytes', 0)} bytes)"
                        )
                build_artifact = (candidate.get("merge_build") or {}).get("artifact_id")
                if build_artifact:
                    lines.append(f"    merge build output: {build_artifact}")
                verification_artifact = (candidate.get("verification") or {}).get("artifact_id")
                if verification_artifact:
                    lines.append(f"    mechanical review: {verification_artifact}")
        me = _canonical_author(author)
        strategies = list(prove.get("strategies", {}).values())
        active = [item for item in strategies
                  if item.get("status") in {"registered", "claimed", "paused"}
                  and (not chunk or item.get("decl") in ("", chunk))]
        active.sort(key=lambda item: (
            item.get("decl", ""), item.get("strategy_family") or "~",
            item.get("created_at", 0),
        ))
        if active:
            lines.append("Active strategy families — check before choosing a direction:")
            for item in active[:10]:
                owner = item.get("owner") or "unclaimed"
                assistants = ",".join(sorted(item.get("assistants", {}))) or "none"
                family = item.get("strategy_family") or "unkeyed"
                yours = (
                    " yours" if _canonical_author(owner) == me
                    or _canonical_author(item.get("creator", "")) == me else ""
                )
                lines.append(
                    f"  - [{item.get('decl') or 'general'}] family={family} "
                    f"status={item['status']} owner={owner}{yours} assistants={assistants}; "
                    f"id={item['strategy_id']}: {item['description'][:120]}"
                )
    if declarations:
        unresolved_set = set(unresolved)
        findings = [
            item for item in prove.get("findings", {}).values()
            if item.get("status") == "active"
            and (
                (chunk and item.get("decl") in ("", chunk))
                or (not chunk and item.get("decl", "") in unresolved_set | {""})
            )
        ]
        findings.sort(
            key=lambda item: (item.get("confidence", 0), item.get("updated_at", 0)),
            reverse=True,
        )
        if findings:
            lines.append("Live findings (current proof-search knowledge):")
            for finding in findings[:6]:
                lines.append(
                    f"  - {finding['finding_id']} [{finding.get('decl') or 'general'}] "
                    f"{finding['kind']} confidence={finding['confidence']}/100 by "
                    f"{finding['author']}: {finding['title']} — {finding['content'][:160]}"
                )
                if finding.get("evidence"):
                    lines.append(f"    evidence: {finding['evidence'][:140]}")
                if finding.get("evidence_artifact_id"):
                    lines.append(
                        f"    full evidence: {finding['evidence_artifact_id']} "
                        f"({finding.get('evidence_bytes', 0)} bytes)"
                    )
    decisions = _acts("global", "decision")
    if decisions:
        latest: dict[str, dict] = {}
        for p in decisions:
            latest[(p.get("fields") or {}).get("topic", "?")] = p
        lines.append("Binding decisions:")
        lines += [f"  - {p['content'][:180]}" for p in list(latest.values())[-6:]]
    handoffs = _acts("global", "handoff")
    if handoffs:
        lines.append("Latest handoff:")
        lines.append(f"  - {handoffs[-1]['content'][:220]}")
    obstacle_targets: list[tuple[str, str]] = []
    if chunk:
        obstacle_targets.append((chunk, chunk))
        declaration = declarations.get(chunk)
        if declaration and declaration.get("chunk_id") not in (None, "", chunk):
            obstacle_targets.append((chunk, declaration["chunk_id"]))
    else:
        for decl, declaration in declarations.items():
            if declaration.get("status") == "solved":
                continue
            obstacle_targets.append((decl, decl))
            if declaration.get("chunk_id") not in (None, "", decl):
                obstacle_targets.append((decl, declaration["chunk_id"]))

    obstacles: list[tuple[str, dict]] = []
    seen_obstacles: set[str] = set()
    for label, target in obstacle_targets:
        for post in _acts(_chunk_thread(target), "obstacle"):
            if (post.get("fields") or {}).get("status") != "open":
                continue
            if post["post_id"] in seen_obstacles:
                continue
            seen_obstacles.add(post["post_id"])
            obstacles.append((label, post))
    obstacles.sort(key=lambda item: item[1].get("timestamp", 0), reverse=True)
    if obstacles:
        lines.append("Open obstacles on unresolved goals:")
        limit = 4 if chunk else 6
        lines += [f"  - [{label}] {post['content'][:200]}" for label, post in obstacles[:limit]]

    if chunk:
        tid = _chunk_thread(chunk)
        claims = [p for p in _acts(tid, "claim") if (p.get("fields") or {}).get("status") == "open"]
        if claims:
            lines.append(f"Open claims on {chunk}: " +
                         ", ".join(f"{p['author']} ({(p.get('fields') or {}).get('strategy','')[:40]})"
                                   for p in claims[-4:]))
    me = _canonical_author(author)
    open_qs = [p for p in _acts("qa", "question")
               if (p.get("fields") or {}).get("status") == "open"
               and (_canonical_author((p.get("fields") or {}).get("to", "")) == me
                    or (chunk and (p.get("fields") or {}).get("chunk") == chunk))]
    if open_qs:
        lines.append("Open questions for you:")
        lines += [f"  - [{p['post_id']}] {p['content'][:180]}" for p in open_qs[-4:]]
    ledger = _acts("ledger", "ledger")
    if ledger:
        picks = [p for p in ledger if chunk and (p.get("fields") or {}).get("chunk") == chunk] or ledger
        lines.append("Ledger (verified reusable knowledge; ledger_get for more):")
        lines += [f"  - {p['content'][:180]}" for p in picks[-5:]]
    return "\n".join(lines)


@mcp.tool()
def forum_brief(author: str, chunk: str = "") -> str:
    """Return a bounded digest of authoritative prove state and relevant Forum state.

    Includes current candidates, strategies, live findings, global unresolved-goal
    obstacles, addressed questions, relevant ledger entries, and binding decisions.
    Call this instead of reading raw threads.
    """
    return build_brief(author, chunk) or "(workspace empty — nothing binding yet)"


@mcp.tool()
def forum_stats() -> dict:
    """Communication telemetry: post counts by act type and by author (for benchmark
    ablations)."""
    by_act: dict[str, int] = {}
    by_author: dict[str, int] = {}
    for tp in FORUM_DIR.glob("*.json"):
        if tp.name.startswith("_") or tp.name in ("config.json", "balances.json"):
            continue
        try:
            posts = json.loads(tp.read_text()).get("posts", [])
        except (json.JSONDecodeError, OSError):
            continue
        for p in posts:
            by_act[p.get("act", "note")] = by_act.get(p.get("act", "note"), 0) + 1
            by_author[p.get("author", "?")] = by_author.get(p.get("author", "?"), 0) + 1
    return {"by_act": by_act, "by_author": by_author}


def prove_server():
    """Give the native server and the shell bridge the same Prove tools."""
    condition = prove_store.load_state(FORUM_DIR).get("condition")
    requested = os.getenv("UNITY_PROVE_CONDITION")
    discussion = requested in ("D:planned", "E:planned")
    if discussion:
        requested = requested.removesuffix(":planned")
    if requested and requested != condition:
        raise ValueError("The worker and the project have different Prove conditions.")
    if condition not in ("A", "B", "C") and not discussion:
        return mcp
    name = os.getenv("UNITY_AGENT_NAME")
    if not name:
        raise ValueError("A controlled Prove worker needs its agent name.")
    try:
        phase = json.loads((FORUM_DIR.parent / "state.json").read_text()).get("phase")
    except (OSError, ValueError):
        phase = None
    # The primary must inspect the evidence for all workers during review.
    private = condition in ("A", "B") and phase not in ("critic", "retrospective")
    controls = FastMCP("unity-forum", strict_input_validation=True)

    @controls.tool(name="prove_status")
    def status(decl: str = "", include_type_contract: bool = False) -> dict:
        """Get target and proof records for this worker."""
        data = prove_status(decl, include_type_contract)
        if not discussion:
            data["findings"] = [] if decl else {}
        data["events"] = []
        if private:
            for key, field in (("strategies", "creator"), ("candidates", "author")):
                rows = data[key]
                if decl:
                    data[key] = [row for row in rows if row.get(field) == name]
                else:
                    data[key] = {k: row for k, row in rows.items() if row.get(field) == name}
            for row in ([data["declaration"]] if decl else data["declarations"].values()):
                row.pop("accepted_candidate", None)
            for row in (data["strategies"] if decl else data["strategies"].values()):
                row.pop("pause_reason", None)
        return data

    @controls.tool(name="forum_brief")
    def brief(author: str, chunk: str = "") -> str:
        """Get a summary of the target status and active strategies."""
        if author != name:
            raise ValueError("Use your own agent name.")
        data = status(chunk)
        targets = [data["declaration"]] if chunk else data["declarations"].values()
        strategies = data["strategies"] if chunk else data["strategies"].values()
        summary = json.dumps({
            "targets": {row["decl"]: row["status"] for row in targets},
            "strategies": [{k: row.get(k) for k in ("strategy_id", "decl", "status", "owner", "description")}
                           for row in strategies if row["status"] in prove_store._ACTIVE_STRATEGIES],
        })
        return summary + "\n" + _brief(author, chunk, discussion_only=True) if discussion else summary

    def bind(tool):
        """Permit calls only for the current worker and its visible records."""
        @wraps(tool)
        def call(**kwargs):
            if kwargs.get("author", name) != name:
                raise ValueError("Use your own agent name.")
            if private:
                if kwargs.get("artifact_id"):
                    record = artifact_info(kwargs["artifact_id"])
                    candidate = record["metadata"].get("candidate_id")
                    if ((record["producer"] and record["producer"] != name)
                            or (candidate and candidate not in status()["candidates"])):
                        raise ValueError("Use your own proof records.")
                for key, field in (("strategy_id", "strategies"), ("candidate_id", "candidates"),
                                   ("supersedes", "candidates")):
                    if kwargs.get(key) and kwargs[key] not in status()[field]:
                        raise ValueError("Use your own proof records.")
            result = tool(**kwargs)
            if private:
                for key in ("paused_strategies", "unpaused_strategies"):
                    result.pop(key, None)
                    result.get("event", {}).pop(key, None)
                result.get("strategy", {}).pop("pause_reason", None)
            return result
        controls.tool(call)

    for tool in (register_strategy, claim_strategy, unclaim_strategy, mark_strategy_incorrect,
                 emit_candidate, sync_to_main, sync_from_main, artifact_info, artifact_read):
        bind(tool)
    if condition == "C" or discussion:
        bind(assist_strategy)
    if discussion:
        for tool in (publish_finding, supersede_finding, forum_post, forum_obstacle, forum_question,
                     forum_answer, forum_decision, ledger_add, ledger_get, forum_read, forum_list):
            bind(tool)

    @controls.tool(name="artifact_snapshot_file")
    def snapshot(path: str, known_sha256: str = "", offset: int = 0,
                 limit: int = artifact_store.DEFAULT_READ_LIMIT) -> dict:
        """Read a source file in the project or your worktree."""
        root = _require_project_root().resolve()
        cwd = Path.cwd().resolve()
        target = ((cwd if cwd.is_relative_to(root) else root) / path).resolve()
        if target.is_relative_to(worktree.agent_worktree(root, name)):
            relative = target.relative_to(worktree.agent_worktree(root, name))
        else:
            relative = target.relative_to(root)
        if set(relative.parts) & {".unity", ".git", ".worktrees"}:
            raise ValueError("Use a project source file.")
        return artifact_snapshot_file(str(target), known_sha256, offset, limit)

    return controls


# ── entrypoint (must stay at end of module so all tools above are registered) ──

def run(
    forum_dir: Path,
    project_root: Path | None = None,
    *,
    icrl_enabled: bool = True,
) -> None:
    """Start the MCP server against `forum_dir` (programmatic entry point)."""
    global FORUM_DIR, PROJECT_ROOT, ICRL_ENABLED
    FORUM_DIR = Path(forum_dir)
    PROJECT_ROOT = Path(project_root).resolve() if project_root else FORUM_DIR.resolve().parent.parent
    ICRL_ENABLED = icrl_enabled
    FORUM_DIR.mkdir(parents=True, exist_ok=True)
    (mcp if icrl_enabled else prove_server()).run()


def main() -> None:
    parser = argparse.ArgumentParser(description="Unity Forum MCP Server")
    parser.add_argument("--forum-dir", default="forum", help="Directory for forum thread files")
    parser.add_argument("--project-root", default=None, help="Trusted main project checkout")
    parser.add_argument("--disable-icrl", action="store_true", help="Disable ICRL balances and credit")
    args = parser.parse_args()
    run(args.forum_dir, args.project_root, icrl_enabled=not args.disable_icrl)


if __name__ == "__main__":
    main()
