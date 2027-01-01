"""Start workers with the settings of the calling pipeline."""

import asyncio
import fcntl
import hashlib
import json
import os
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from typing import Any, Protocol

import asyncclick as click

from .. import measure
from ..artifacts import _atomic_write
from ..config import Agent, require_unity_dir
from . import trial, validation


CompletionCallback = Callable[[str | None], Awaitable[str | None]]


class ProviderLimit(click.ClickException):
    """Stop a request. Keep the reason separate from the provider response."""

    def __init__(self, message, *, reason="quota"):
        super().__init__(message)
        self.reason = reason


class FailedTurn(click.ClickException):
    """The provider did not supply a valid result."""


def turn_error(error, outcome):
    """Keep the original exception type for retry and cleanup rules."""
    error.provider_outcome = outcome
    return error


def check_quota(message, code=""):
    """Stop for a billing limit. Keep the retry rules for a temporary rate limit."""
    text = f"{message} {code} {getattr(message, 'code', '')}".lower()
    if "error_max_budget_usd" in text or "sessionbudgetexceeded" in text:
        raise ProviderLimit("The session allowance is exhausted.", reason="allowance")
    if (any(key in text for key in ("insufficient_quota", "project_spend_limit_exceeded",
                                    "billing_hard_limit", "credit_balance_exhausted", "usagelimitexceeded",
                                    "quota_exhausted", "quota exhausted", "exhausted your quota",
                                    "exhausted your capacity for this model", "reached the quota limit for this model",
                                    "usage limit reached", "usage_limit_reached", "credit balance is too low"))
            or ("quota exceeded" in text or "exceeded your current quota" in text)
            and any(word in text for word in ("billing", "plan", "credit"))):
        raise ProviderLimit("The provider quota is exhausted. Check the provider account before you resume.")


def codex_outcome(method, payload, previous):
    """Distinguish a completed turn, an explicit failure and a temporary error."""
    item = getattr(payload, "turn", None) if method == "turn/completed" else payload
    error = getattr(item, "error", None)
    detail = getattr(error, "message", None) or getattr(item, "message", None) or previous
    info = getattr(error, "codex_error_info", None)
    check_quota(detail, (getattr(error, "code", None), getattr(info, "root", ""),
                         getattr(item, "code", None)))
    status = getattr(item, "status", None)
    successful = method == "turn/completed" and getattr(status, "value", status) == "completed" and error is None
    failed = (method == "turn/failed" or method == "error" and getattr(payload, "will_retry", None) is False
              or method == "turn/completed" and (getattr(status, "value", status) == "failed" or error is not None))
    return successful, failed, str(detail)[:1000]


@dataclass
class CodexTurn:
    """Read one turn. Keep an earlier failure if a later message claims success."""

    final: str | None = None
    usage: dict | None = None
    successful: bool = False
    failure: str | None = None
    detail: str = ""

    def update(self, note, turn_finished, meter, turns):
        """Read output, terminal status and the latest cumulative token count."""
        method = getattr(note, "method", "")
        payload = getattr(note, "payload", None)
        if method in {"error", "turn/failed", "turn/completed"}:
            success, failed, self.detail = codex_outcome(method, payload, self.detail)
            if failed:
                self.failure = "rejected"
            if method == "turn/completed":
                turn_finished.set()
                status = getattr(getattr(payload, "turn", None), "status", None)
                if getattr(status, "value", status) == "interrupted":
                    self.failure = "interrupted"
                elif not success and not self.failure:
                    self.failure = "invalid_response"
            self.successful = success and not self.failure
        elif method == "item/completed":
            root = getattr(getattr(payload, "item", None), "root", None)
            if getattr(root, "type", "") == "agentMessage":
                text = getattr(root, "text", None)
                if not isinstance(text, str):
                    self.failure = "invalid_response"
                    self.successful = False
                else:
                    self.final = text or self.final
        elif method == "thread/tokenUsage/updated":
            total = getattr(getattr(payload, "token_usage", None), "total", None)
            if total is not None:
                self.usage = {k: getattr(total, k) for k in
                              ("input_tokens", "cached_input_tokens", "output_tokens",
                               "reasoning_output_tokens", "total_tokens") if hasattr(total, k)}
                meter.sample(usage=self.usage, turns=turns)

    def require_success(self, error_type=FailedTurn):
        """Use the caller's existing retry rules for an unsuccessful turn."""
        if not self.successful:
            if error_type is FailedTurn and self.failure == "rejected":
                raise FailedTurn("Codex turn failed: " + self.detail)
            if error_type is FailedTurn and self.failure is None:
                raise turn_error(FailedTurn("Codex did not confirm successful completion"), "invalid_response")
            message = "Codex turn did not complete successfully" + (": " + self.detail if self.detail else "")
            raise turn_error(error_type(message), self.failure or "invalid_response")


def codex_status(interrupt_event, *, stopped=False, successful=False):
    """Identify an interruption even if the provider sends a final message."""
    if interrupt_event is not None and interrupt_event.is_set():
        return "interrupted"
    if stopped:
        return "stopped"
    return "success" if successful else "unknown"


def _amount(value):
    """Return an exact dollar amount. Stop if the cost is unknown."""
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite() or amount < 0:
        raise ProviderLimit("The Claude cost is unknown. Check the account before you start a new run.",
                            reason="accounting")
    return amount


_budget = ContextVar("unity_command_budget", default=None)


def _require_claude_result(result, start, error_type=FailedTurn):
    """Check the result before Unity gives the text to a caller."""
    if result is None and start is not None:
        error = ProviderLimit("The Claude cost is unknown. No result was received.", reason="accounting")
        raise turn_error(error, "invalid_response")
    if getattr(result, "is_error", False) is True or str(getattr(result, "subtype", "")).startswith("error"):
        raise turn_error(error_type("Claude turn failed: " + str(getattr(result, "subtype", "error"))), "rejected")
    if (getattr(result, "is_error", None) is not False
            or not isinstance(getattr(result, "result", False), (str, type(None)))):
        raise turn_error(error_type("Claude did not confirm successful completion"), "invalid_response")
    return result.result


def budgeted_command(command, callback):
    """Share each Claude agent's budget across the workers and phases of a command."""
    @wraps(callback)
    async def run(*args, **kwargs):
        with ExitStack() as stack:
            token = _budget.set(_Costs(command, kwargs.get("continue_", False), stack, Path.cwd()))
            try:
                stack.enter_context(measure.record(command, Path.cwd(), kwargs))
                if kwargs.get("continue_") and command != "bump":
                    from ..worktree import recover_worktrees
                    if run := measure._run.get():
                        recover_worktrees(run.root, command)
                return await callback(*args, **kwargs)
            finally:
                _budget.reset(token)
    return run


@dataclass
class _Costs:
    """Keep one cost record for each agent. A null value means the last charge is unknown."""

    command: str
    resume: bool
    stack: ExitStack
    root: Path
    path: Path | None = None
    totals: dict | None = None
    receipt: Path | None = None
    limits: dict | None = None

    def _recover(self, run, expected):
        """Use each complete Claude session once. Check the total against the run receipt."""
        history, calls, attempts = measure._load(run.path.parent, self.command)
        prior = history[:-1]
        if (history[-1]["invocation_id"] != run.path.stem or not prior
                or prior[0]["invocation_id"] != run.path.parent.name
                or any(row["seconds"] is None for row in prior)):
            raise ValueError("Incomplete cost history")
        charges = {}
        for row in attempts:
            name = row["agent"]
            if row["backend"] != "claude_code" or name not in expected:
                continue
            if row["seconds"] is None or row["cost_usd"] != row["known_cost_usd"]:
                raise ValueError("Incomplete Claude cost")
            charges[name] = charges.get(name, 0) + _amount(row["cost_usd"])
        if (any(c["seconds"] is None and c["invocation_id"] != run.path.stem for c in calls)
                or charges != {name: _amount(value) for name, value in expected.items()}):
            raise ValueError("The measured charges do not match the Claude cost receipt")

    def _open(self, run, unlimited):
        """Bind the original limits and charges to the command and its measurement run."""
        unity = require_unity_dir(self.root)
        path = unity / "logs" / f"{self.command}-budget.json"
        lock_path = path.with_suffix(".lock")
        receipt = run.path.parent / "claude-budget.json" if run else None
        if unlimited and not (receipt and os.path.lexists(receipt)):
            if not os.path.lexists(lock_path) and not os.path.lexists(path):
                return
            if run and run.path.stem != run.path.parent.name and lock_path.exists():
                previous = validation._read(lock_path).decode()
                if measure._ID.fullmatch(previous) and previous < run.path.parent.name:
                    return
        if (not run or run.command != self.command or run.root != unity.parent
                or run.path.parent.resolve() != run.path.parent or path.parent.resolve() != path.parent):
            raise ValueError("Missing Claude cost identity")
        existed = lock_path.exists()
        if lock_path.is_symlink() or path.is_symlink() or existed and not lock_path.is_file():
            raise ValueError("Redirected Claude cost file")
        lock = self.stack.enter_context(open(
            lock_path, "a+b", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW, 0o600)))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.fstat(lock.fileno()).st_nlink != 1:
            raise ValueError("Shared Claude cost lock")
        run_id = run.path.parent.name
        self.path, self.receipt = path, receipt
        totals, limits = {}, {}
        if self.resume:
            if os.path.lexists(self.receipt):
                lock.seek(0)
                if lock.read() != run_id.encode():
                    raise ValueError("The selected run does not match the Claude cost lock")
                saved = validation._record(self.receipt)
                checksum = saved.pop("sha256")
                totals, limits = saved["totals"], saved["limits"]
                if (checksum != validation._digest(validation._encode(saved))
                        or saved["command"] != self.command or saved["run_id"] != run_id
                        or not isinstance(totals, dict) or not isinstance(limits, dict)
                        or not limits or limits.keys() != totals.keys()):
                    raise ValueError("Invalid Claude cost receipt")
                current = validation._record(path) if path.exists() else {}
                for amount in current.values():
                    if amount is not None:
                        _amount(amount)
                if current != totals:
                    self._recover(run, totals)
            elif (path.exists() or existed or (unity / "state.json").exists()
                    or run.path.stem != run.path.parent.name):
                raise ValueError("Missing original Claude cost receipt")
        # Keep the current run identity even if all of its measurements disappear.
        if not limits:
            lock.truncate(0)
            lock.write(run_id.encode())
            lock.flush()
            os.fsync(lock.fileno())
        self.totals, self.limits = totals, limits

    def reserve(self, agent):
        """Lock the record on first use. Reserve the remaining allowance before each call."""
        try:
            if self.totals is None:
                if agent.budget is None and not self.resume:
                    return None
                self._open(measure._run.get(), agent.budget is None)
                if self.totals is None:
                    return None
        except (ValueError, KeyError, TypeError, OSError, click.ClickException) as exc:
            raise ProviderLimit(f"Cannot read or lock the Claude cost record: {exc}", reason="accounting") from exc
        if agent.budget is None and agent.name not in self.limits:
            return None
        limit = _amount(self.limits.get(agent.name, agent.budget))
        spent = _amount(self.totals.get(agent.name, 0))
        available = (min(limit, _amount(agent.budget)) if agent.budget is not None else limit) - spent
        if available <= 0:
            raise ProviderLimit(f"The Claude budget for {agent.name} is exhausted.", reason="allowance")
        self.limits[agent.name] = str(limit)
        self.save(agent.name, None)
        return spent, available

    def save(self, name, total):
        """Save the complete record before another worker can start."""
        self.totals[name] = None if total is None else str(total)
        try:
            record = dict(command=self.command, run_id=self.receipt.parent.name, limits=self.limits, totals=self.totals)
            record["sha256"] = validation._digest(validation._encode(record))
            _atomic_write(self.receipt, validation._encode(record))
            _atomic_write(self.path, json.dumps(self.totals, sort_keys=True).encode())
        except OSError as exc:
            self.totals[name] = None
            raise ProviderLimit(f"Cannot save the Claude cost record: {exc}", reason="accounting") from exc


def _reserve(agent, options, *, first=True):
    """Set the SDK session limit. Each subsequent result includes previous turns."""
    costs = _budget.get()
    reservation = costs.reserve(agent) if costs is not None else None
    if reservation is None:
        return None
    spent, available = reservation
    if first:
        options.max_budget_usd = float(available)
    return spent


def _claude_result(agent, msg, start, meter, turns):
    """Record the cumulative session cost, including the cost of a failed turn."""
    meter.sample(cost=getattr(msg, "total_cost_usd", None), usage=getattr(msg, "usage", None), turns=turns)
    accounting = None
    if start is not None:
        try:
            _budget.get().save(agent.name, start + _amount(getattr(msg, "total_cost_usd", None)))
        except ProviderLimit as exc:
            accounting = exc
    if getattr(msg, "is_error", False) or str(getattr(msg, "subtype", "")).startswith("error"):
        try:
            check_quota((getattr(msg, "errors", None), getattr(msg, "result", "")), getattr(msg, "subtype", ""))
        except ProviderLimit as exc:
            if accounting is None:
                raise
            accounting.provider_outcome = exc.reason
    if accounting:
        raise accounting


async def _completion_feedback(hooks, callback: CompletionCallback, final: str | None,
                               cwd: Path) -> str | None:
    """Call the completion callback and return its feedback text."""
    if hooks._stop_requested(cwd):
        return None
    try:
        feedback = await callback(final)
        if feedback is not None and not isinstance(feedback, str):
            raise TypeError("completion feedback must be a string or None")
    except Exception as exc:
        raise hooks._CompletionCallbackError(exc) from exc
    return None if hooks._stop_requested(cwd) else feedback


def _worktree_write_roots(pipeline, cwd: Path) -> tuple[Path, ...]:
    """Return the paths that a worker in a separate worktree can write."""
    import shutil
    import subprocess
    from ..config import find_unity_dir

    cwd = Path(cwd).resolve()
    unity = find_unity_dir(cwd)
    if unity is None or unity.resolve().parent == cwd:
        return ()
    unity = unity.resolve()
    git = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
        cwd=cwd, capture_output=True, text=True, check=True,
    )
    git_dir, common = (Path(line).resolve() for line in git.stdout.splitlines())
    # Candidate commits share Git objects/refs/maintenance locks with main.
    # Grant metadata, never the enclosing source checkout.
    roots = [cwd, unity, git_dir, common]
    packages = cwd / ".lake" / "packages"
    if packages.is_dir():
        roots.append(packages.resolve())
    # `unity mcp` uses uvx for local services; keep its existing global cache.
    uv = shutil.which("uv")
    if uv:
        cache = subprocess.run([uv, "cache", "dir"], capture_output=True, text=True, check=True)
        roots.append(Path(cache.stdout.strip()).resolve())
    if any(path != cwd and cwd.is_relative_to(path) for path in roots):
        raise ValueError(f'{pipeline} shared write access cannot include the source checkout')
    return tuple(dict.fromkeys(roots))


def _worktree_prompt(cwd: Path) -> str:
    """Return the worktree write policy text for the system prompt."""
    return (
        f"\n\nWORKTREE WRITE POLICY: Your source workspace is exactly {Path(cwd).resolve()}. "
        "Use this directory as workdir/cwd for every shell command and Lean tool. "
        "Keep all source edits and scratch proofs here. Main and other agents' worktrees "
        "are read-only to you, including through absolute paths, ../ paths, and symlinks. "
        "Shared runtime/build directories exist for Unity tools, not as alternate source "
        "workspaces. Use the Forum tools for shared state, candidate submission, and sync; "
        "Unity alone integrates candidates into main. If a write is denied, correct its "
        "destination or report the blocker; do not disable or bypass the restriction."
    )


def _agent_env(
    agent: Agent,
    codex_home: Path | None = None,
    env_overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build the environment for an agent process."""
    if path := trial.library():
        env_overrides = {**(env_overrides or {}), "_UNITY_TRIAL_LIBRARY": str(path)}
    if agent.backend == "claude_code":
        # Override keys only; the SDK merges these into the CLI child it spawns.
        # All three model slots are pinned to agent.model so routing can't cross agents.
        env = {k: v for k, v in {
            "ANTHROPIC_BASE_URL": agent.base_url,
            "ANTHROPIC_API_KEY": agent.api_key,
            "ANTHROPIC_AUTH_TOKEN": agent.auth_token,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": agent.model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": agent.model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": agent.model,
            "UNITY_AGENT_NAME": agent.name,
        }.items() if v}
        env.update(env_overrides or {})
        return env

    # codex: the child env is replaced wholesale, so start from os.environ and
    # isolate creds + config under a per-agent CODEX_HOME.
    env = dict(os.environ)
    if agent.api_key:
        env["CODEX_API_KEY"] = agent.api_key
    if codex_home is not None:
        env["CODEX_HOME"] = str(codex_home)
    env["UNITY_AGENT_NAME"] = agent.name
    env.update(env_overrides or {})
    return env


def _process_group_wrapper(executable: Path, directory: Path, label: str) -> tuple[Path, Path]:
    """Write an executable Python wrapper that starts a new session and records its PID."""
    wrapper = directory / f"{label}-group-wrapper"
    pid_file = directory / f"{label}-group.pid"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "os.setsid()\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        f"os.execv({str(executable)!r}, [{str(executable)!r}, *sys.argv[1:]])\n"
    )
    wrapper.chmod(0o700)
    return wrapper, pid_file


async def _formal_terminate_process_group(pid_file: Path | None) -> None:
    """Send SIGTERM and then SIGKILL to the process group in the PID file."""
    if pid_file is None or os.name != "posix":
        return
    try:
        pgid = int(pid_file.read_text().strip())
    except (OSError, ValueError):
        return
    for sig, delay in ((signal.SIGTERM, 0.25), (signal.SIGKILL, 0.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            break
        except PermissionError:
            break
        if delay:
            await asyncio.sleep(delay)
    pid_file.unlink(missing_ok=True)


async def _idle_guard(aiter, timeout: float):
    """Yield items from an async iterator."""
    it = aiter.__aiter__()
    while True:
        try:
            item = await asyncio.wait_for(it.__anext__(), timeout)
        except StopAsyncIteration:
            return
        yield item


def _max_retries() -> float:
    """Return MAX_ATTEMPTS as a float."""
    return float(os.getenv("MAX_ATTEMPTS") or "inf")


def _retry_sleep(exc) -> float:
    """Return 60 seconds for rate limit errors."""
    s = str(exc).lower()
    if "429" in s or "rate" in s or "too many" in s:
        return 60.0
    return 600.0


def _give_up(hooks, exc, attempt: int) -> bool:
    """Return True when the retry loop must stop."""
    s = str(exc).lower()
    if any(sig in s for sig in hooks._PERMANENT):
        return attempt >= 2
    return attempt >= hooks._max_retries()


def _emit_delta(hooks, name: str, delta: str) -> None:
    """Add streamed text to the agent buffer and print whole lines."""
    buf = hooks._delta_buf.get(name, "") + delta
    while "\n" in buf or len(buf) >= 300:
        cut = buf.find("\n") if "\n" in buf else 300
        line, buf = buf[:cut], buf[cut:].lstrip("\n")
        if line.strip():
            hooks._console.print(f"[dim]{hooks._ts()} \\[{name}][/dim] {line[:300]}")
    hooks._delta_buf[name] = buf


def _flush_delta(hooks, name: str) -> None:
    """Print and clear the remaining buffered text for the agent."""
    tail = hooks._delta_buf.pop(name, "")
    if tail.strip():
        hooks._console.print(f"[dim]{hooks._ts()} \\[{name}][/dim] {tail[:300]}")


def _ts() -> str:
    """Return the current local time formatted as hours, minutes and seconds."""
    import time
    return time.strftime("%H:%M:%S")


def _tool_log(find_unity_dir, cwd, name: str, tool: str, detail: str = "") -> None:
    """Append one tool call record to .unity/logs/tools.jsonl."""
    import json, time
    u = find_unity_dir(Path(cwd)) if cwd else None
    if u is None:
        return
    try:
        logs = u / "logs"
        logs.mkdir(exist_ok=True)
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "agent": name, "tool": tool}
        if detail:
            entry["detail"] = detail[:160]
        with (logs / "tools.jsonl").open("a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _formal_log(hooks, name: str, msg, cwd=None) -> None:
    """Print an agent message to the console."""
    return _log_message(hooks, name, msg, cwd, check_status=False)


def _managed_log(hooks, name: str, msg, cwd=None) -> None:
    """Print an agent message to the console."""
    return _log_message(hooks, name, msg, cwd, check_status=True)


def _log_message(hooks, name: str, msg, cwd, *, check_status: bool) -> None:
    """Print an agent message to the console."""
    content = getattr(msg, "content", None)
    if isinstance(content, list):  # AssistantMessage-like
        for b in content:
            text = getattr(b, "text", "")
            if isinstance(text, str) and text.strip():
                hooks._console.print(f"[dim]{_ts()} \\[{name}][/dim] {text[:500]}")
            elif getattr(b, "name", None):
                hooks._console.print(f"[dim]{_ts()} \\[{name}][/dim] [cyan]⚙ {b.name}[/cyan]")
                hooks._tool_log(cwd, name, b.name)
        return
    if type(msg).__name__ == "ResultMessage":
        cost = getattr(msg, "total_cost_usd", None)
        suffix = f" — ${cost:.4f}" if isinstance(cost, (int, float)) else ""
        if getattr(msg, "is_error", False):
            hooks._console.print(f"[red]{_ts()} \\[{name}] Claude turn failed{suffix}[/red]")
        else:
            hooks._console.print(f"[green]{_ts()} \\[{name}] ✓ done{suffix}[/green]")
        return
    method = getattr(msg, "method", None)
    if method:  # codex Notification: typed payload objects
        payload = getattr(msg, "payload", None)
        if method == "item/agentMessage/delta":
            # providers stream token-level deltas; buffer per agent and emit whole lines
            delta = str(getattr(payload, "delta", "") or "")
            buf = hooks._delta_buf.get(name, "") + delta
            while "\n" in buf or len(buf) >= 300:
                cut = buf.find("\n") if "\n" in buf else 300
                line, buf = buf[:cut], buf[cut:].lstrip("\n")
                if line.strip():
                    hooks._console.print(f"[dim]{_ts()} \\[{name}][/dim] {line[:300]}")
            hooks._delta_buf[name] = buf
        elif method == "item/started":
            root = getattr(getattr(payload, "item", None), "root", None)
            rtype = getattr(root, "type", "")
            if rtype == "commandExecution":
                cmd = str(getattr(root, "command", ""))
                hooks._console.print(f"[dim]{_ts()} \\[{name}][/dim] [cyan]⚙ {cmd[:160]}[/cyan]")
                hooks._tool_log(cwd, name, "shell", cmd)
            elif rtype == "mcpToolCall":
                server = str(getattr(root, "server", "") or "")
                tool = str(getattr(root, "tool", "") or "")
                label = f"{server}.{tool}".strip(".")
                hooks._console.print(f"[dim]{_ts()} \\[{name}][/dim] [cyan]⚙ {label}[/cyan]")
                hooks._tool_log(cwd, name, label)
            elif rtype and rtype not in ("agentMessage", "reasoning", "error"):
                hooks._tool_log(cwd, name, rtype)
        elif method in ("error", "turn/failed"):
            payload_err = getattr(payload, "error", None)
            msg_txt = (getattr(payload_err, "message", None) or getattr(payload, "message", None)
                       or str(payload)[:200])
            hooks._console.print(f"[red]{_ts()} \\[{name}] ✗ {method}: {str(msg_txt)[:300]}[/red]")
        elif method == "turn/completed":
            tail = hooks._delta_buf.pop(name, "")
            if tail.strip():
                hooks._console.print(f"[dim]{_ts()} \\[{name}][/dim] {tail[:300]}")
            try:
                status = getattr(getattr(payload, "turn", None), "status", None)
            except LookupError:
                if check_status:
                    raise
                status = None
            status = getattr(status, "value", status) or (None if check_status else "completed")
            if status == "completed":
                hooks._console.print(f"[green]{_ts()} \\[{name}] ✓ turn complete[/green]")
            else:
                hooks._console.print(f"[yellow]{_ts()} \\[{name}] turn ended: {status or 'unknown'}[/yellow]")
        return
    text = getattr(msg, "text", None) or getattr(msg, "message", None)
    if text:
        hooks._console.print(f"[dim]{_ts()} \\[{name}][/dim] {str(text)[:500]}")


async def claude_spawner(hooks, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                         mcp_servers: dict, *, permission: str = "bypassPermissions",
                         idle_timeout: float = 600.0, subagents=(),
                         env_overrides: dict[str, str] | None = None,
                         own_process_group: bool = False,
                         on_normal_completion: CompletionCallback | None = None) -> str | None:
    """Run a Claude Code agent with the given prompt and options."""
    return await run_claude(
        hooks, agent, system_prompt, prompt, cwd, mcp_servers,
        permission=permission, idle_timeout=idle_timeout, subagents=subagents,
        env_overrides=env_overrides, own_process_group=own_process_group,
        on_normal_completion=on_normal_completion, callback_error=hooks._CompletionCallbackError,
        unsuccessful_error=hooks._UnsuccessfulTurnError, formal=True,
    )


async def run_claude(runtime, agent, system_prompt, prompt, cwd, mcp_servers, *, permission,
                     idle_timeout, subagents, env_overrides, own_process_group, on_normal_completion,
                     callback_error, unsuccessful_error, formal=False, execution_policy=None, display=None):
    """Start the SDK. Close each stream and process group before removal of its files."""
    from claude_agent_sdk import query, ClaudeAgentOptions, AgentDefinition
    import shutil

    bump = formal and runtime.PIPELINE == "bump"
    if display is None:
        display = runtime
    clock = _ts if formal and not bump else display._ts
    scratch = None
    sdk_closed = True
    cleanup_failed = False
    pid_file = None

    def mark_sdk_closed() -> None:
        nonlocal sdk_closed
        sdk_closed = True

    async def close_group() -> None:
        nonlocal cleanup_failed
        try:
            await runtime._terminate_process_group(pid_file)
        except BaseException:
            cleanup_failed = True
            raise

    try:
        isolation = {}
        sdk_cwd = cwd
        if execution_policy is not None:
            prepared = execution_policy.claude_options(cwd, system_prompt, mcp_servers, permission, env_overrides)
            system_prompt = prepared["system_prompt"]
            mcp_servers = prepared["mcp_servers"]
            env_overrides = prepared["env_overrides"]
            isolation = prepared["options"]
            scratch = prepared["scratch"]
            # Only the SDK process changes directory. Lifecycle hooks, source
            # bindings and completion callbacks continue to use the caller cwd.
            sdk_cwd = prepared.get("sdk_cwd", cwd)

        elif formal:
            roots = runtime._worktree_write_roots(cwd)
            if roots:
                worktree_options = runtime._claude_worktree_options_import()
                if bump:
                    scratch = runtime._claude_sandbox_tmpdir()
                    isolation = worktree_options(cwd, (*roots, scratch))
                    system_prompt += runtime._worktree_prompt(cwd)
                    env_overrides = {**(env_overrides or {}),
                                     **dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(scratch))}
                else:
                    isolation = worktree_options(cwd, roots)
                    system_prompt += _worktree_prompt(cwd)

        cli_path = None
        if own_process_group and os.name == "posix":
            from claude_agent_sdk._internal.transport import subprocess_cli
            path = runtime.Path if bump else display.Path if not formal else Path
            bundled = path(subprocess_cli.__file__).parent.parent.parent / "_bundled" / "claude"
            real_cli = bundled if bundled.is_file() else path(shutil.which("claude") or "")
            if real_cli.is_file():
                group_dir = path(tempfile.mkdtemp(prefix="unity-claude-group-"))
                cli_path, pid_file = runtime._process_group_wrapper(real_cli, group_dir, "claude")

        agents_def = {
            s["name"]: AgentDefinition(description=s["description"], prompt=s["prompt"], tools=s["tools"])
            for s in subagents
        }
        options = ClaudeAgentOptions(
            system_prompt=system_prompt,
            mcp_servers=({name: ({"type": "http", **cfg} if cfg.get("url") else cfg)
                          for name, cfg in mcp_servers.items()} if formal else mcp_servers),
            agents=agents_def,
            cwd=str(sdk_cwd),
            permission_mode=isolation.pop("permission_mode", permission),
            model=agent.model,
            max_budget_usd=agent.budget,
            env=runtime._agent_env(agent, env_overrides=env_overrides),
            cli_path=cli_path,
            **isolation,
        )
        attempt = 0
        while True:
            attempt += 1
            sdk_closed = True
            meter = None
            try:
                if on_normal_completion is not None:
                    sdk_closed = False
                    options_for_close = {}
                    if bump or execution_policy is not None:
                        options_for_close["on_sdk_closed"] = mark_sdk_closed
                    if execution_policy is not None:
                        options_for_close["execution_policy"] = execution_policy
                    return await display._claude_continuation(
                        agent, options, prompt, cwd, on_normal_completion, idle_timeout, **options_for_close,
                    )
                start = _reserve(agent, options)
                result = final = None
                meter = measure.attempt(agent)
                stream = query(prompt=prompt, options=options)
                sdk_closed = False
                try:
                    async for msg in runtime._idle_guard(stream, idle_timeout):
                        runtime._log(agent.name, msg, cwd)
                        if type(msg).__name__ == "ResultMessage":
                            result = msg
                            final = getattr(msg, "result", None)
                            runtime._last_run_stats[agent.name] = {
                                "cost_usd": getattr(msg, "total_cost_usd", None),
                                "num_turns": getattr(msg, "num_turns", None),
                            }
                            _claude_result(agent, msg, start, meter, getattr(msg, "num_turns", None))
                        if runtime._stop_requested(cwd):
                            # Safe stop: wind down at the next stream item instead of being killed
                            # mid-write; abandoning the iterator disconnects the SDK client cleanly.
                            display._console.print(f"[yellow]{clock()} \\[{agent.name}] safe stop — ending turn[/yellow]")
                            meter.finish("stopped")
                            return final
                finally:
                    close = getattr(stream, "aclose", None)
                    if close is not None:
                        await close()
                        mark_sdk_closed()
                final = _require_claude_result(result, start)
                meter.finish("success", output=final)
                return final
            except callback_error as exc:
                raise exc.error
            except (unsuccessful_error, ProviderLimit, FailedTurn):
                raise
            except Exception as e:
                check_quota(e)
                costs = _budget.get()
                if costs and agent.name in (costs.limits or {}) and costs.totals[agent.name] is None:
                    limit = ProviderLimit("The Claude cost is unknown after an interrupted request.",
                                          reason="accounting")
                    raise turn_error(limit, "timeout" if isinstance(e, TimeoutError) else "worker_crash") from e
                if runtime._give_up(e, attempt):
                    raise
                if meter is not None:
                    meter.failure(e)
                wait = runtime._retry_sleep(e)
                runtime._log(agent.name, f"API Error ({e}), retrying in {int(wait)}s...")
                await close_group()
                await asyncio.sleep(wait)
            finally:
                cleanup_failed |= not sdk_closed
                await close_group()
    finally:
        # Never remove scratch while a failed/interrupted SDK or group cleanup
        # could still leave an owned process using it. A retry uses the same
        # private directory; closure failure remains sticky across attempts.
        if execution_policy is not None:
            execution_policy.finish_claude(scratch, sdk_closed, cleanup_failed)
        elif scratch is not None and sdk_closed and not cleanup_failed:
            shutil.rmtree(scratch)


async def _claude_continuation(hooks, agent, options, prompt, cwd,
                               callback, idle_timeout):
    """Run the next turn in the same session."""
    return await continue_claude(hooks, agent, options, prompt, cwd, callback, idle_timeout)


async def continue_claude(runtime, agent, options, prompt, cwd, callback, idle_timeout,
                          *, on_sdk_closed=None, policy=None):
    """Read each correction in the same session. Confirm closure only after disconnection."""
    from claude_agent_sdk import ClaudeSDKClient

    start = _reserve(agent, options)
    client = ClaudeSDKClient(options=options)
    meter = measure.attempt(agent)
    try:
        await client.connect()
    except BaseException as exc:
        meter.failure(exc)
        raise
    total_turns = 0
    response_closed = True
    result = None
    try:
        while not runtime._stop_requested(cwd):
            if result is not None:
                meter.pending()
            await client.query(prompt)
            result = None
            stream = client.receive_response()
            response_closed = False
            try:
                async for msg in runtime._idle_guard(stream, idle_timeout):
                    runtime._log(agent.name, msg, cwd)
                    if type(msg).__name__ == "ResultMessage":
                        result = msg
                        total_turns += getattr(msg, "num_turns", 0) or 0
                        # The SDK reports cumulative session cost, not a per-turn delta.
                        runtime._last_run_stats[agent.name] = {
                            "cost_usd": getattr(msg, "total_cost_usd", None),
                            "num_turns": total_turns,
                        }
                        _claude_result(agent, msg, start, meter, total_turns)
                    if runtime._stop_requested(cwd):
                        meter.finish("stopped")
                        return getattr(result, "result", None)
            finally:
                await stream.aclose()
                response_closed = True
            error = policy.unsuccessful_error if policy is not None else runtime._UnsuccessfulTurnError
            final = _require_claude_result(result, start, error)
            prompt = await runtime._completion_feedback(callback, final, cwd)
            if not prompt:
                meter.finish("success", output=final)
                return final
            _reserve(agent, options, first=False)
        meter.finish("stopped")
    except BaseException as exc:
        meter.failure(exc)
        raise
    finally:
        await client.disconnect()
        if response_closed and on_sdk_closed is not None:
            on_sdk_closed()


def _source_write_codex_config(home: Path, agent: Agent, mcp_servers: dict,
                        writable_roots: tuple[Path, ...] = ()) -> str | None:
    """Write config.toml in CODEX_HOME with sandbox, provider and MCP server settings."""
    return _write_codex_config(
        sys.modules[__name__], home, agent, mcp_servers, writable_roots, project=False, policy=None,
    )


def _write_codex_config(runtime, home, agent, mcp_servers, writable_roots, *, project, policy):
    """Write the settings for a worker with one or more permitted roots."""
    return write_codex_config(runtime, home, agent, mcp_servers, writable_roots, project=project, policy=policy)


def write_codex_config(runtime, home, agent, mcp_servers, writable_roots, *, project=False, policy=None, single=False):
    """Write the provider, workspace and MCP settings for the selected command."""
    home.mkdir(parents=True, exist_ok=True)
    # Without an API key, copy the login file to the agent directory.
    if not agent.api_key:
        user_auth = runtime.Path.home() / ".codex" / "auth.json"
        if user_auth.exists():
            import shutil
            shutil.copy2(user_auth, home / "auth.json")
    lines: list[str] = []
    # Keep network access for tools, without granting the main source checkout.
    lines += ["[sandbox_workspace_write]", "network_access = true"]
    if single:
        if writable_roots is not None:
            lines.append(f'writable_roots = ["{writable_roots}"]')
    elif writable_roots:
        lines.append("writable_roots = " + runtime.json.dumps([str(path) for path in writable_roots]))
        lines += ["exclude_slash_tmp = true", "exclude_tmpdir_env_var = true"]
    lines.append("")
    provider = None
    if agent.base_url:
        provider = "unity"
        lines += [
            "[model_providers.unity]",
            'name = "unity"',
            f'base_url = "{agent.base_url}"',
            'env_key = "CODEX_API_KEY"',
            # codex-cli >= 0.132 dropped wire_api="chat"; providers must speak the
            # OpenAI Responses API (vLLM and FreeInference both serve /v1/responses).
            'wire_api = "responses"',
            "",
        ]
    for name, cfg in (mcp_servers or {}).items():
        lines.append(f"[mcp_servers.{name}]")
        if cfg.get("command"):
            if project:
                lines.append("command = " + runtime.json.dumps(cfg["command"]))
                if cfg.get("args"):
                    lines.append("args = " + runtime.json.dumps(cfg["args"]))
            else:
                lines.append(f'command = "{cfg["command"]}"')
                if cfg.get("args"):
                    args = ", ".join(f'"{a}"' for a in cfg["args"])
                    lines.append(f"args = [{args}]")
        elif single and cfg.get("url"):
            lines.append(f'url = "{cfg["url"]}"')
        elif cfg.get("url"):
            lines.append("url = " + runtime.json.dumps(cfg["url"]))
            headers = cfg.get("http_headers") or cfg.get("headers")
            if headers:
                lines.append("http_headers = { " + ", ".join(
                    f"{runtime.json.dumps(key)} = {runtime.json.dumps(value)}" for key, value in headers.items()
                ) + " }")
        if project and name in policy:
            lines.append("enabled_tools = " + runtime.json.dumps(policy[name]))
            lines.append('default_tools_approval_mode = "prompt"')
        lines.append("")
        if cfg.get("env"):
            lines.append(f"[mcp_servers.{name}.env]")
            for k, v in cfg["env"].items():
                lines.append(f'{k} = {runtime.json.dumps(str(v), ensure_ascii=False)}')
            lines.append("")
        if project:
            for tool in policy.get(name, ()):
                lines.extend((f"[mcp_servers.{name}.tools.{tool}]",
                              'approval_mode = "approve"', ""))
    (home / "config.toml").write_text("\n".join(lines))
    return provider


def _write_codex_agents(home: Path, subagents) -> None:
    """Write one Codex agent TOML file for each subagent in CODEX_HOME/agents."""
    if not subagents:
        return
    adir = home / "agents"
    adir.mkdir(parents=True, exist_ok=True)
    for s in subagents:
        body = s["prompt"].replace('"""', '\\"\\"\\"')
        toml = (
            f'name = "{s["name"]}"\n'
            f'description = "{s["description"]}"\n'
            f'developer_instructions = """\n{body}\n"""\n'
        )
        (adir / f'{s["name"]}.toml').write_text(toml)


def formal_mcp_note(pipeline, *, native, phased=True):
    """Give the worker the instructions for the available MCP transport."""
    if native:
        intro = (
            f"\n\n{pipeline.upper()} MCP TOOLS: Use the native tools when exposed. If this backend does not "
            "expose native MCP tools (as with some custom providers), use the shell bridge:\n"
        )
        instruction = (
            "An approval denial is a configuration blocker: report it, do not bypass it with another "
            "transport. "
        )
    else:
        intro = (
            f"\n\nIMPORTANT — {pipeline} MCP tools on this backend: your model does NOT receive MCP tools "
            f"natively. Every {pipeline} Forum, Lean, Axle, and Aristotle tool in this prompt is called "
            "through the shell:\n"
        )
        instruction = "Read every tool instruction in this prompt as 'run it via unity mcp'. "
    strategy = ("an " if phased else "a ") + pipeline
    limit = " Only call tools exposed for your current phase." if phased else ""
    return (
        intro + "    unity mcp <server> <tool> '<json-args>'\n"
        "Examples:\n"
        f"    unity mcp unity-forum {pipeline}_brief '{{\"author\": \"<your agent name>\"}}'\n"
        "    unity mcp unity-forum register_strategy '{\"target\": \"formal-task-id\", \"author\": \"<you>\", \"description\": \"...\", \"strategy_family\": \"core_method\"}'\n"
        "    unity mcp unity-forum claim_strategy '{\"strategy_id\": \"strategy-...\", \"author\": \"<you>\"}'\n"
        "    unity mcp unity-forum finalize_formalization '{\"strategy_id\": \"strategy-...\", \"task_id\": \"formal-task-id\", \"author\": \"<you>\"}'\n"
        "    unity mcp lean-lsp lean_goal '{\"file_path\": \"...\", \"line\": 12}'\n"
        f"Servers: unity-forum ({pipeline} tools), lean-lsp, axle and aristotle when configured. "
        f"{instruction}The {pipeline} Forum contract "
        "is not optional on this backend. Use `target`, never prove's `decl` argument, when "
        f"registering {strategy} strategy.{limit}\n"
    )


def _codex_mcp_note(_PIPELINE_CODEX_MCP_NOTE, pipeline, profile: str, phase: str | None = None) -> str:
    """Return the chunking instructions or the standard Codex instructions for this pipeline."""
    if phase == "chunking":
        return (
            '\n\nCHUNKING MCP TOOLS: Use only the chunking tools described in your role prompt. If '
            'native MCP tools are unavailable, use the shell bridge:\n'
            "    unity mcp unity-forum <tool> '<json-args>'\n"
            f'For example: unity mcp unity-forum {pipeline}_brief \'{{"author": "<your agent '
            'name>"}\'\n'
            'Do not import internal Unity state helpers or modify controller state. Use only '
            "your phase's public Forum tools and edit your draft; the controller validates and "
            'installs it after your turn.'
        )
    return _PIPELINE_CODEX_MCP_NOTE


def codex_notifications(hooks):
    """Use the close timeout of this pipeline for the Codex notification stream."""
    async def _codex_notifications(
        handle, codex, idle_timeout: float, stream_started: asyncio.Event
    ):
        """Read one notification at a time. Keep the queue open until the pending read stops."""
        stream = handle.stream()
        pending = None
        try:
            while True:
                pending = asyncio.create_task(stream.__anext__())
                if not stream_started.is_set():
                    # Let AsyncTurnHandle.stream synchronously register its queue before
                    # an already-set interrupt event is allowed to close the transport.
                    await asyncio.sleep(0)
                    stream_started.set()
                try:
                    note = await asyncio.wait_for(
                        asyncio.shield(pending), timeout=idle_timeout
                    )
                except StopAsyncIteration:
                    pending = None
                    return
                pending = None
                yield note
        finally:
            if pending is not None and not pending.done():
                try:
                    await asyncio.wait_for(codex.close(), timeout=hooks._CODEX_CLOSE_TIMEOUT)
                except (asyncio.TimeoutError, Exception):
                    pass
            if pending is not None:
                await asyncio.gather(pending, return_exceptions=True)
            await stream.aclose()

    return _codex_notifications


def managed_codex_notifications(hooks):
    """Use the process group and cleanup rules of this pipeline for the Codex notification stream."""
    async def _codex_notifications(
        handle, codex, idle_timeout: float, stream_started: asyncio.Event,
        pid_file: Path | None = None,
    ):
        """Read one notification at a time. Keep the queue open until the pending read stops."""
        stream = handle.stream()
        pending = None
        try:
            while True:
                pending = asyncio.create_task(stream.__anext__())
                if not stream_started.is_set():
                    # Let AsyncTurnHandle.stream synchronously register its queue before
                    # an already-set interrupt event is allowed to close the transport.
                    await asyncio.sleep(0)
                    stream_started.set()
                try:
                    note = await asyncio.wait_for(
                        asyncio.shield(pending), timeout=idle_timeout
                    )
                except StopAsyncIteration:
                    pending = None
                    return
                pending = None
                yield note
        finally:
            aborting = pending is not None and not pending.done()
            births = None
            try:
                if aborting:
                    births = hooks._capture_process_group_births(pid_file)
                    await hooks._close_codex_bounded(codex)
            finally:
                async def drain_stream() -> None:
                    failure = None
                    try:
                        if aborting:
                            # Terminate owned transport/children before draining the
                            # SDK's shielded, thread-backed Queue.get waiter. Never
                            # unregister its queue while that read is still blocked.
                            await hooks._terminate_process_group(pid_file, captured_births=births)
                    except hooks.SpawnCleanupError as exc:
                        failure = exc
                    if pending is not None:
                        done, _ = await asyncio.wait(
                            {pending}, timeout=hooks._CODEX_NOTIFICATION_DRAIN_TIMEOUT,
                        )
                        if not done:
                            # Keep the queue registered and its reader intact. A
                            # retained transport is fatal, not an unbounded cleanup
                            # wait or permission to replace this worker.
                            pending.add_done_callback(
                                lambda task: None if task.cancelled() else task.exception()
                            )
                            raise hooks.SpawnCleanupError('Codex notification reader did not drain') from failure
                        await asyncio.gather(pending, return_exceptions=True)
                    await stream.aclose()
                    if failure is not None:
                        raise failure

                await hooks._drain_spawn_cleanup(drain_stream())

    return _codex_notifications


async def codex_spawner(hooks, pipeline, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                        mcp_servers: dict, *, permission: str = "bypassPermissions",
                        idle_timeout: float = 600.0, subagents=(),
                        interrupt_event: asyncio.Event | None = None,
                        env_overrides: dict[str, str] | None = None,
                        own_process_group: bool = False,
                        mcp_profile: str = "autoformalize",
                        on_normal_completion: CompletionCallback | None = None) -> str | None:
    """Run a Codex agent in a new thread with the given prompt."""
    return await _run_codex(
        hooks, sys.modules[__name__], pipeline, agent, system_prompt, prompt, cwd, mcp_servers,
        project=False, permission=permission, idle_timeout=idle_timeout, subagents=subagents,
        interrupt_event=interrupt_event, env_overrides=env_overrides, own_process_group=own_process_group,
        mcp_profile=mcp_profile, on_normal_completion=on_normal_completion,
    )


def codex_command(hooks, runtime, home, own_process_group):
    """Select the Codex command. Start a separate process group when requested."""
    # Prefer the user's installed codex CLI (kept current by its own updater) over the
    # SDK's pinned bundled binary — newest models often require a newer runtime.
    import shutil as _sh
    codex_bin = _sh.which("codex")
    pid_file = None
    if own_process_group and runtime.os.name == "posix":
        if codex_bin is None:
            try:
                from codex_cli_bin import bundled_codex_path
                codex_bin = str(bundled_codex_path())
            except ImportError:
                pass
        if codex_bin:
            wrapped, pid_file = hooks._process_group_wrapper(runtime.Path(codex_bin), home, "codex")
            codex_bin = str(wrapped)
    return codex_bin, pid_file


async def _run_codex(
    hooks, runtime, pipeline, agent: Agent, system_prompt: str, prompt: str, cwd: Path, mcp_servers: dict,
    *, project: bool, permission: str, idle_timeout: float, subagents, interrupt_event: asyncio.Event | None,
    env_overrides: dict[str, str] | None, own_process_group: bool, mcp_profile: str,
    on_normal_completion: CompletionCallback | None,
) -> str | None:
    """Run the Codex thread. Use the cleanup procedure for the selected pipeline."""
    # The source pipelines use shared runtime functions and local hooks.
    # Formalize and Bump supply both from their local modules.
    from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox

    bump = project and pipeline == "bump"
    if bump:
        effort = None
        if mcp_profile == "bump":
            value = (env_overrides or {}).get(
                "UNITY_BUMP_CODEX_REASONING_EFFORT", runtime.os.environ.get("UNITY_BUMP_CODEX_REASONING_EFFORT")
            )
            effort = hooks._bump_codex_reasoning_effort(agent.name, value)

    system_prompt = system_prompt + hooks._codex_mcp_note(
        mcp_profile, (env_overrides or {}).get(f'UNITY_{pipeline.upper()}_PROFILE'),
    )

    home = runtime.Path(runtime.tempfile.mkdtemp(prefix="unity-codex-"))
    roots = hooks._worktree_write_roots(cwd)
    if roots:
        system_prompt += runtime._worktree_prompt(cwd)
    if project:
        phase = None
        policy = {}
        if mcp_profile == pipeline:
            phase = (env_overrides or {}).get(f"UNITY_{pipeline.upper()}_PROFILE")
            if phase is None:
                forum_args = mcp_servers.get("unity-forum", {}).get("args", [])
                if len(forum_args) == 8 and forum_args[6] == "--profile":
                    phase = forum_args[7]
            if phase is None:
                raise ValueError(f"{pipeline} Codex worker requires an explicit phase")
            if bump:
                policy = hooks._bump_codex_tool_policy(mcp_servers, phase)
            else:
                policy = hooks._formalize_codex_tool_policy(mcp_servers, phase)
        if bump:
            provider = hooks._write_codex_config(home, agent, mcp_servers, writable_roots=roots, bump_phase=phase)
        else:
            provider = hooks._write_codex_config(home, agent, mcp_servers, writable_roots=roots, formalize_phase=phase)
    else:
        provider = hooks._write_codex_config(home, agent, mcp_servers, writable_roots=roots)
    hooks._write_codex_agents(home, subagents)
    # A worker with a restricted workspace must still be able to edit its files.
    sandbox = (Sandbox.workspace_write if roots or permission != "bypassPermissions"
               else Sandbox.full_access)

    codex_bin, pid_file = codex_command(hooks, runtime, home, own_process_group)
    attempt = 0
    while True:
        attempt += 1
        agent_env = hooks._agent_env(agent, home, env_overrides)
        config_kwargs = {}
        if roots:
            # CLI overrides outrank project configuration; workers cannot inherit
            # an extra writable checkout or a full-access project profile.
            config_kwargs["config_overrides"] = (
                'sandbox_mode="workspace-write"',
                'approval_policy="never"',
                "sandbox_workspace_write.writable_roots=" + runtime.json.dumps([str(path) for path in roots]),
                "sandbox_workspace_write.network_access=true",
                "sandbox_workspace_write.exclude_slash_tmp=true",
                "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            )
        # Keep the Lake wrapper first in the shell search path.
        if bump:
            if mcp_profile == "bump":
                config_kwargs["config_overrides"] = (
                    config_kwargs.get("config_overrides", ())
                    + hooks._bump_codex_shell_overrides(agent_env)
                    + hooks._bump_codex_policy_overrides(policy, mcp_servers)
                    + (("model_reasoning_effort=" + runtime.json.dumps(effort),) if effort is not None else ())
                )
        elif project:
            if mcp_profile == "formalize":
                config_kwargs["config_overrides"] = (
                    config_kwargs.get("config_overrides", ())
                    + hooks._formalize_codex_shell_overrides(agent_env)
                    + hooks._formalize_codex_policy_overrides(policy, mcp_servers)
                )
        elif mcp_profile == pipeline and (env_overrides or {}).get("UNITY_REAL_LAKE"):
            config_kwargs["config_overrides"] = config_kwargs.get("config_overrides", ()) + (
                "allow_login_shell=false",
                "features.shell_snapshot=false",
                "shell_environment_policy.set.PATH=" + runtime.json.dumps(agent_env["PATH"]),
            )
        cfg = CodexConfig(
            cwd=str(cwd), env=agent_env, codex_bin=codex_bin, **config_kwargs,
        )
        codex = AsyncCodex(config=cfg)
        final = None
        interrupt_task = None
        turn_finished = runtime.asyncio.Event()
        stream_started = runtime.asyncio.Event()
        meter = measure.attempt(agent)
        try:
            # login_api_key is OpenAI-official auth only; custom providers (base_url set)
            # authenticate via the provider's env_key (CODEX_API_KEY in _agent_env).
            if agent.api_key and not agent.base_url:
                await codex.login_api_key(agent.api_key)
            thread = await codex.thread_start(
                model=agent.model,
                model_provider=provider,
                sandbox=sandbox,
                base_instructions=system_prompt,
                cwd=str(cwd),
                approval_mode=ApprovalMode.deny_all,
            )
            next_prompt = prompt
            thread_usage = None
            turns = 0
            while True:
                if (hooks._stop_requested(cwd)
                        or (interrupt_event is not None and interrupt_event.is_set())):
                    meter.finish(codex_status(interrupt_event, stopped=True))
                    return final
                turn_finished = runtime.asyncio.Event()
                stream_started = runtime.asyncio.Event()
                final = None
                if turns:
                    meter.pending()
                turns += 1
                handle = await thread.turn(next_prompt)

                async def interrupt_turn() -> None:
                    """Request an interrupt and keep the stream open until the turn ends."""
                    # The SDK waits for a queue item in another thread. Keep the waiter
                    # registered until the server stops the turn or closes the stream.
                    assert interrupt_event is not None
                    await interrupt_event.wait()
                    await stream_started.wait()
                    try:
                        await runtime.asyncio.wait_for(
                            handle.interrupt(), timeout=hooks._CODEX_INTERRUPT_REQUEST_TIMEOUT
                        )
                    except runtime.asyncio.CancelledError:
                        raise
                    except Exception:
                        await runtime.asyncio.wait_for(codex.close(), timeout=hooks._CODEX_CLOSE_TIMEOUT)
                        return

                    try:
                        await runtime.asyncio.wait_for(
                            turn_finished.wait(), timeout=hooks._CODEX_INTERRUPT_DRAIN_TIMEOUT
                        )
                    except runtime.asyncio.TimeoutError:
                        # Interrupt was acknowledged but no terminal event arrived. Close
                        # while the stream queue is still registered so fail_all() wakes its
                        # blocking notification waiter before the generator unregisters it.
                        await runtime.asyncio.wait_for(codex.close(), timeout=hooks._CODEX_CLOSE_TIMEOUT)

                if interrupt_event is not None:
                    interrupt_task = runtime.asyncio.create_task(
                        interrupt_turn(), name=f"codex-interrupt:{agent.name}"
                    )

                # handle.run() and handle.stream() are competing consumers of one notification
                # queue — using both (in any order) starves one and hangs. Consume ONLY the
                # stream and assemble the final response from agentMessage items ourselves.
                result = CodexTurn()
                stopped = False
                async for note in hooks._codex_notifications(
                    handle, codex, idle_timeout, stream_started, *((pid_file,) if bump else ())
                ):
                    hooks._log(agent.name, note, cwd)
                    if hooks._stop_requested(cwd):
                        stopped = True
                        hooks._console.print(f"[yellow]{runtime._ts()} \\[{agent.name}] safe stop — ending turn[/yellow]")
                        break
                    result.update(note, turn_finished, meter, turns)
                final = result.final
                if result.usage is not None:
                    thread_usage = result.usage
                hooks._last_run_stats[agent.name] = {"cost_usd": None, "usage": thread_usage}
                if interrupt_task is not None:
                    interrupt_task.cancel()
                    await runtime.asyncio.gather(interrupt_task, return_exceptions=True)
                    interrupt_task = None
                if stopped or hooks._stop_requested(cwd) or (interrupt_event and interrupt_event.is_set()):
                    meter.finish(codex_status(interrupt_event, stopped=True))
                    return final
                if bump:
                    if (not result.successful and mcp_profile == "bump"
                            and "selected model is at capacity" in result.detail.lower()):
                        raise turn_error(hooks.BumpProviderCapacityError(result.detail), "rejected")
                    # Bump uses its existing transport retries for a failed turn.
                    result.require_success(RuntimeError)
                else:
                    result.require_success(FailedTurn if on_normal_completion is None else hooks._UnsuccessfulTurnError)
                if on_normal_completion is None:
                    meter.finish("success", output=final)
                    return final
                next_prompt = await hooks._completion_feedback(on_normal_completion, final, cwd)
                if not next_prompt:
                    meter.finish("success", output=final)
                    return final
        except (runtime.asyncio.CancelledError, ProviderLimit, FailedTurn):
            raise
        except hooks._CompletionCallbackError as exc:
            raise exc.error
        except ((hooks.SpawnCleanupError, hooks.BumpProviderCapacityError, hooks._UnsuccessfulTurnError)
                if bump else hooks._UnsuccessfulTurnError):
            raise
        except Exception as e:
            check_quota(e)
            if interrupt_event is not None and interrupt_event.is_set():
                meter.finish("interrupted")
                return final
            if hooks._give_up(e, attempt):
                raise
            meter.failure(e)
            wait = hooks._retry_sleep(e)
            hooks._log(agent.name, f"API Error ({e}), retrying in {int(wait)}s...")
            await runtime.asyncio.sleep(wait)
        finally:
            turn_finished.set()
            if bump:
                await hooks._cleanup_codex_attempt(codex, interrupt_task, pid_file)
            else:
                if interrupt_task is not None:
                    interrupt_task.cancel()
                    await runtime.asyncio.gather(interrupt_task, return_exceptions=True)
                # close() can hang after an aborted turn; don't let cleanup wedge the agent.
                try:
                    await runtime.asyncio.wait_for(codex.close(), timeout=hooks._CODEX_CLOSE_TIMEOUT)
                except (runtime.asyncio.TimeoutError, Exception):
                    pass
                await hooks._terminate_process_group(pid_file)


async def antigravity_spawner(hooks, pipeline_upper, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                              mcp_servers: dict, *, permission: str = "bypassPermissions",
                              idle_timeout: float = 600.0, subagents=(),
                              env_overrides: dict[str, str] | None = None,
                              own_process_group: bool = False,
                              mcp_profile: str = "autoformalize",
                              on_normal_completion: CompletionCallback | None = None) -> str | None:
    """Run the agy CLI in print mode with the full prompt."""
    import shutil as _sh
    agy = _sh.which("agy")
    if agy is None:
        raise RuntimeError("antigravity backend needs the `agy` CLI installed and logged in "
                           "(https://antigravity.google)")
    bump = pipeline_upper == "BUMP"
    roots = hooks._worktree_write_roots(cwd)
    if roots:
        system_prompt += hooks._worktree_prompt(cwd) if bump else _worktree_prompt(cwd)
    full = system_prompt + hooks._codex_mcp_note(
        mcp_profile, (env_overrides or {}).get(f'UNITY_{pipeline_upper}_PROFILE'),
    ) + "\n\n---\n\nTASK:\n" + prompt
    cmd = [agy, "--print", full, "--model", agent.model, "--output-format", "stream-json",
           "--dangerously-skip-permissions", "--print-timeout", "72h"]
    pid_file = None
    if bump and own_process_group and os.name == "posix":
        group_dir = hooks.Path(tempfile.mkdtemp(prefix="unity-antigravity-group-"))
        wrapped, pid_file = hooks._process_group_wrapper(hooks.Path(agy), group_dir, "antigravity")
        cmd[0] = str(wrapped)
    if roots:
        # AG has no per-session editor/path hook. Its native terminal sandbox is
        # best effort; keep headless tool approvals so shell-MCP is not soft-denied.
        cmd += ["--sandbox"]
        for root in roots:
            if root == (hooks.Path if bump else Path)(cwd).resolve():
                continue
            cmd += ["--add-dir", str(root)]
        hooks._console.print(
            f"[yellow]{agent.name}: Antigravity worktree isolation is best effort; "
            "terminal sandbox enabled, editor writes rely on the worktree policy.[/yellow]"
        )

    return await run_antigravity(
        hooks, agent, cwd, cmd, full, pid_file, env_overrides=env_overrides,
        idle_timeout=idle_timeout, own_process_group=own_process_group,
        on_normal_completion=on_normal_completion, callback_error=hooks._CompletionCallbackError,
        unsuccessful_error=hooks._UnsuccessfulTurnError, display=hooks, clock=hooks._ts if bump else _ts,
        managed=bump, tracked=True,
    )


async def _agy_diagnostics(stream):
    """Drain the error pipe. Keep only a quota flag. Do not copy diagnostics to the log."""
    tail = b""
    exhausted = None
    while chunk := await stream.read(8192):
        if not exhausted:
            try:
                check_quota((tail + chunk).decode(errors="replace"))
            except ProviderLimit as exc:
                exhausted = exc.with_traceback(None)
            tail = (tail + chunk)[-256:]
    return exhausted


async def run_antigravity(hooks, agent, cwd, cmd, full, pid_file, *, env_overrides,
                          idle_timeout, own_process_group, on_normal_completion,
                          callback_error, unsuccessful_error, display, clock, managed, tracked, policy=None):
    """Read worker events. Use the process and accounting rules of the calling pipeline."""

    attempt = 0
    total_usage = None
    continuation_warned = False
    while True:
        if tracked and hooks._stop_requested(cwd):
            return None
        attempt += 1
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(cwd), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL,
            env=hooks._agent_env(agent, env_overrides=env_overrides),
            start_new_session=not managed and own_process_group and os.name == "posix")
        meter = measure.attempt(agent)
        diagnostics = (asyncio.create_task(_agy_diagnostics(proc.stderr))
                       if getattr(proc, "stderr", None) is not None else None)

        async def _lines():
            while True:
                line = await proc.stdout.readline()
                if not line:
                    return
                yield line

        try:
            final = None
            usage = None
            failed = None
            successful = False
            invalid = False
            stopped = False
            async for raw in hooks._idle_guard(_lines(), idle_timeout):
                try:
                    e = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    invalid = True
                    continue
                if not isinstance(e, dict):
                    invalid = True
                    continue
                ev = e.get("event")
                if ev == "error":
                    check_quota(e)
                    failed = "error"
                elif ev == "step_update":
                    su = e.get("step_update", {})
                    if (not isinstance(su, dict) or not isinstance(su.get("step_type", ""), str)
                            or not isinstance(su.get("text_delta", ""), (str, type(None)))):
                        invalid = True
                        continue
                    st = su.get("step_type", "")
                    if st == "agent_response" and su.get("text_delta"):
                        hooks._emit_delta(agent.name, su["text_delta"])
                    elif (su.get("state") == "DONE"
                          and st not in ("agent_response", "checkpoint", "user_input", "unknown", "")):
                        display._console.print(f"[dim]{clock()} \\[{agent.name}][/dim] [cyan]⚙ {st[:80]}[/cyan]")
                        hooks._tool_log(cwd, agent.name, st)
                elif ev == "result":
                    r = e.get("result", {})
                    if not isinstance(r, dict):
                        invalid = True
                        continue
                    invalid |= successful or not isinstance(r.get("response"), (str, type(None)))
                    successful = r.get("status") == "SUCCESS"
                    final = r.get("response") or None
                    usage = r.get("usage")
                    meter.sample(cost=r.get("total_cost_usd", r.get("cost_usd")), usage=usage)
                    if not successful:
                        check_quota(r)
                    if isinstance(r.get("status"), str) and r["status"] != "SUCCESS":
                        failed = r.get("status")
                        display._console.print(f"[red]{clock()} \\[{agent.name}] ✗ agy result: {failed}[/red]")
                if hooks._stop_requested(cwd):
                    stopped = True
                    display._console.print(f"[yellow]{clock()} \\[{agent.name}] safe stop — ending turn[/yellow]")
                    if policy is not None and pid_file is not None:
                        await hooks._drain_spawn_cleanup(hooks._terminate_process_group(pid_file))
                    elif own_process_group and os.name == "posix":
                        os.killpg(proc.pid, signal.SIGTERM)
                    else:
                        proc.terminate()
                    break
            rc = await proc.wait()
            if diagnostics is not None:
                quota = await asyncio.wait_for(diagnostics, idle_timeout)
                if quota and (rc or not successful):
                    raise quota
            failure_type = unsuccessful_error if on_normal_completion is not None else RuntimeError
            if failed:
                raise turn_error(failure_type(f"agy turn failed: {failed}"), "rejected")
            if rc and not stopped:
                if final is not None and on_normal_completion is None:
                    failure_type = FailedTurn
                raise turn_error(failure_type(f"agy exited with code {rc}"), "worker_crash")
            if not stopped and (invalid or not successful):
                error = unsuccessful_error if on_normal_completion is not None else FailedTurn
                raise turn_error(error("Antigravity did not confirm successful completion"), "invalid_response")
            hooks._flush_delta(agent.name)
            if not stopped:
                display._console.print(f"[green]{clock()} \\[{agent.name}] ✓ turn complete[/green]")
            total_usage = hooks._sum_usage(total_usage, usage) if tracked else usage
            hooks._last_run_stats[agent.name] = {"cost_usd": None, "usage": total_usage}
            meter.finish("stopped" if stopped else "success", output=final)
            if not stopped and on_normal_completion is not None and not hooks._stop_requested(cwd):
                feedback = await hooks._completion_feedback(on_normal_completion, final, cwd)
                if feedback:
                    if not continuation_warned:
                        hooks._log(agent.name, "Antigravity continuation: retaining this logical attempt and draft; "
                             "conversation resume is unavailable, so feedback starts a new CLI session.")
                        continuation_warned = True
                    cmd[2] = full + "\n\nCONTROLLER VALIDATION FEEDBACK:\n" + feedback
                    attempt -= 1  # A draft correction is not a backend failure.
                    continue
            return final
        except callback_error as exc:
            raise exc.error
        except (unsuccessful_error, FailedTurn, ProviderLimit):
            raise
        except Exception as e:
            if proc.returncode is None:
                proc.kill()
            check_quota(e)
            if hooks._give_up(e, attempt):
                raise
            meter.failure(e)
            wait = hooks._retry_sleep(e)
            hooks._log(agent.name, f"API Error ({e}), retrying in {int(wait)}s...")
            await asyncio.sleep(wait)
        finally:
            if diagnostics is not None:
                diagnostics.cancel()
                await asyncio.gather(diagnostics, return_exceptions=True)
            if managed:
                try:
                    if pid_file is not None:
                        await hooks._drain_spawn_cleanup(hooks._terminate_process_group(pid_file))
                    elif proc.returncode is None:
                        proc.kill()
                finally:
                    await proc.wait()
            elif proc.returncode is None:
                if own_process_group and os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
                await proc.wait()


def _sum_usage(previous, current):
    """Add two usage values recursively."""
    if current is None:
        return previous
    if isinstance(previous, dict) and isinstance(current, dict):
        return {key: _sum_usage(previous.get(key), current.get(key))
                for key in previous.keys() | current.keys()}
    if (isinstance(previous, (int, float)) and not isinstance(previous, bool)
            and isinstance(current, (int, float)) and not isinstance(current, bool)):
        return previous + current
    return current


def _write_run_log(
    hooks, find_unity_dir,
    agent: Agent,
    cwd: Path,
    seconds: float,
    log_context: dict | None = None,
) -> None:
    """Append the agent run record with elapsed time and last run stats to .unity/logs/run.jsonl."""
    import json, time
    unity = find_unity_dir(Path(cwd))
    if unity is None:
        return
    try:
        logs = unity / "logs"
        logs.mkdir(exist_ok=True)
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "agent": agent.name, "model": agent.model, "backend": agent.backend,
            "seconds": round(seconds, 1),
            **hooks._last_run_stats.pop(agent.name, {}),
        }
        if log_context:
            entry["context"] = dict(log_context)
        with (logs / "run.jsonl").open("a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _external_tools_prompt(hooks, pipeline_upper, mcp_servers: dict) -> str:
    """Build the prompt text that lists the enabled external tools."""
    prompt_dir = Path(hooks.__file__).parent / "prompts"
    enabled = [
        name for name in ("axle", "aristotle")
        if name in mcp_servers
    ]
    sections = [
        "External services enabled for this run: "
        + (", ".join(enabled) or "none")
        + ".",
        "Tool availability does not change your phase's permissions "
        "or Unity's verification requirements.",
    ]
    if "lean-lsp" in mcp_servers:
        sections.append((prompt_dir / f'{pipeline_upper}_LEAN_TOOLS.md').read_text())
    for name in enabled:
        sections.append(
            (prompt_dir / f"{pipeline_upper}_{name.upper()}_TOOLS.md").read_text()
        )
    return "\n\n".join(sections)


async def spawn(hooks, _pipeline_external_tools_prompt, bind_runtime_env, pipeline, agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                mcp_servers: dict, *, permission: str = "bypassPermissions",
                idle_timeout: float = 600.0, subagents=(),
                interrupt_event: asyncio.Event | None = None,
                log_context: dict | None = None,
                env_overrides: dict[str, str] | None = None,
                own_process_group: bool = False,
                mcp_profile: str = "autoformalize",
                on_normal_completion: CompletionCallback | None = None) -> str | None:
    """Start an agent with the backend that its configuration names."""
    backend = {"claude_code": hooks.claude_spawner, "codex": hooks.codex_spawner,
               "antigravity": hooks.antigravity_spawner}[agent.backend]
    import time
    t0 = time.monotonic()
    bump = pipeline == "bump"
    cleanup_failed = False
    try:
        if hooks._stop_requested(cwd):
            return None
        phase = (log_context or {}).get("phase")
        if phase and f'UNITY_{pipeline.upper()}_PROFILE' not in (env_overrides or {}):
            env_overrides = {**(env_overrides or {}), f'UNITY_{pipeline.upper()}_PROFILE': phase}
        if mcp_profile == pipeline:
            profile = (env_overrides or {}).get(f"UNITY_{pipeline.upper()}_PROFILE", phase)
            proof = profile in {"formalizing", "repairing"} if bump else profile == "formalizing"
            if proof:
                system_prompt += "\n\n" + _pipeline_external_tools_prompt(mcp_servers)
            worker_env = dict(os.environ)
            worker_env.update(hooks._agent_env(agent, env_overrides=env_overrides))
            mcp_servers = bind_runtime_env(mcp_servers, worker_env)
        kwargs = {
            "permission": permission,
            "idle_timeout": idle_timeout,
            "subagents": subagents,
            "env_overrides": env_overrides,
            "own_process_group": own_process_group,
            "on_normal_completion": on_normal_completion,
        }
        if agent.backend == "codex":
            kwargs["interrupt_event"] = interrupt_event
            kwargs["mcp_profile"] = mcp_profile
        elif agent.backend == "antigravity":
            kwargs["mcp_profile"] = mcp_profile
        with measure.call(agent, log_context, stats=hooks._last_run_stats):
            return await backend(agent, trial.prompt(system_prompt), trial.prompt(prompt), cwd, mcp_servers, **kwargs)
    except (hooks.SpawnCleanupError if bump else ()):
        cleanup_failed = True
        raise
    finally:
        if not cleanup_failed:
            hooks._write_run_log(agent, cwd, time.monotonic() - t0, log_context)


def formal_mcp_with_runtime_env(
    _PIPELINE_MCP_ENV_KEYS, _PIPELINE_UVX_ENV_KEYS,
    servers: dict, environ: Mapping[str, str],
) -> dict:
    """Return MCP server settings with selected worker environment keys."""
    return _service_env(servers, environ, (
        ("lean-lsp", _PIPELINE_MCP_ENV_KEYS),
        ("axle", _PIPELINE_UVX_ENV_KEYS),
        ("unity-forum", _PIPELINE_MCP_ENV_KEYS),
    ))


def lean_mcp_env(keys, servers, environ):
    """Copy only the Lean server settings and the permitted worker variables."""
    return _service_env(servers, environ, (("lean-lsp", keys),))


def _service_env(servers, environ, bindings):
    """Replace the selected environment variables for each local service."""
    result = servers
    for name, env_keys in bindings:
        server = servers.get(name)
        if not server or not server.get("command"):
            continue
        server_env = {
            key: value for key, value in (server.get("env") or {}).items()
            if key not in env_keys
        }
        server_env.update({key: environ[key] for key in env_keys if key in environ})
        result = {**result, name: {**server, "env": server_env}}
    return result


# These are the approved tools. Do not add tools discovered on a running server.
WORKER_ENV_KEYS = ("UNITY_AGENT_NAME", "TMPDIR", "TMP", "TEMP")
PROJECT_ENV_KEYS = (*WORKER_ENV_KEYS, "UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "LAKE_CACHE_DIR")
UVX_ENV_KEYS = ("PATH", "TMPDIR", "TMP", "TEMP", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR")
LEAN_INSPECTION_TOOLS = (
    "lean_goal", "lean_term_goal", "lean_diagnostic_messages", "lean_file_outline",
    "lean_hover_info", "lean_completions", "lean_declaration_file", "lean_references",
    "lean_local_search", "lean_leansearch", "lean_loogle", "lean_leanfinder",
    "lean_state_search", "lean_hammer_premise", "lean_code_actions", "lean_run_code",
    "lean_verify", "lean_minimal_hypotheses", "lean_profile_proof", "lean_get_widgets",
    "lean_get_widget_source",
)
AXLE_INSPECTION_TOOLS = (
    "check", "verify_proof", "highlight", "extract_decls", "list_environments",
    "read_share_url", "read_docs",
)
AXLE_PROOF_TOOLS = (
    "repair_proofs", "simplify_theorems", "disprove", "merge", "rename", "normalize",
    "theorem2lemma", "theorem2sorry", "have2lemma", "have2sorry", "sorry2lemma",
    "share_url",
)
ARISTOTLE_INSPECTION_TOOLS = (
    "aristotle_status", "aristotle_wait", "aristotle_list",
)


def codex_tool_policy(servers, pipeline, phase, forum_module, forum_tools, *, proof, allow_author=False):
    """Check each transport and restrict it to the tools for the current phase."""
    catalogs = {
        "unity-forum": tuple(tool.__name__ for tool in forum_tools),
        "lean-lsp": LEAN_INSPECTION_TOOLS + (("lean_multi_attempt",) if proof else ()),
        "axle": AXLE_INSPECTION_TOOLS + (AXLE_PROOF_TOOLS if proof else ()),
        "aristotle": ARISTOTLE_INSPECTION_TOOLS
            + (("aristotle_submit", "aristotle_result", "aristotle_cancel") if proof else ()),
    }
    transports = {
        "lean-lsp": ("uvx", ["lean-lsp-mcp"]),
        "axle": ("uvx", ["--from", "axiom-axle-mcp", "axle-mcp-server"]),
        "aristotle": (sys.executable, ["-m", "unity.aristotle"]),
    }
    result = {}
    for name, cfg in servers.items():
        if name not in catalogs or cfg.get("url"):
            raise ValueError(f"unrecognized {pipeline} MCP transport {name!r}")
        args = cfg.get("args", [])
        if name == "unity-forum":
            trusted = (
                cfg.get("command") == sys.executable
                and isinstance(args, list) and (len(args) == 8 or (allow_author and len(args) == 10))
                and args[:3] == ["-m", forum_module, "--forum-dir"]
                and args[4] == "--project-root" and args[6:8] == ["--profile", phase]
                and (len(args) == 8 or (args[8] == "--author" and isinstance(args[9], str)))
            )
        else:
            command, expected_args = transports[name]
            trusted = cfg.get("command") == command and args == expected_args
        if not trusted:
            raise ValueError(f"unexpected {pipeline} MCP command/profile for {name!r}")
        allowed = catalogs[name]
        if "enabled_tools" in cfg:
            allowed = tuple(tool for tool in allowed if tool in cfg["enabled_tools"])
        disabled = cfg.get("disabled_tools", ())
        result[name] = tuple(tool for tool in allowed if tool not in disabled)
    return result


def codex_shell_overrides(keys, environ):
    """Keep each shell in the assigned worker environment."""
    return ("allow_login_shell=false", "features.shell_snapshot=false") + tuple(
        "shell_environment_policy.set." + key + "=" + json.dumps(environ[key])
        for key in keys if key in environ
    )


def _codex_policy_overrides(
    policy: dict[str, tuple[str, ...]], mcp_servers: dict,
) -> tuple[str, ...]:
    """Build Codex CLI overrides for each MCP server in the policy."""
    overrides = []
    for name, names in policy.items():
        # These identifiers came from the fixed catalog, not user text. Bare
        # TOML keys also match Codex's dotted CLI override parser exactly.
        prefix = "mcp_servers." + name
        overrides.extend((
            prefix + ".command=" + json.dumps(mcp_servers[name]["command"]),
            prefix + ".args=" + json.dumps(mcp_servers[name]["args"]),
            prefix + ".enabled_tools=" + json.dumps(names),
            prefix + '.default_tools_approval_mode="prompt"',
        ))
        overrides.extend(prefix + ".tools." + tool + '.approval_mode="approve"'
                         for tool in names)
    return tuple(overrides)


def _record_process_group_closed(pid_file: Path, pgid: int) -> None:
    """Write a closure receipt after the process group stops."""
    breadcrumb = pid_file.with_suffix(".receipt")
    if not breadcrumb.exists():
        return  # Older/non-workflow spawns did not request persistent receipts.
    path = Path(breadcrumb.read_text().strip())
    if not path.is_absolute() or path.resolve() != path or not path.is_file():
        raise RuntimeError("owned process receipt path changed")
    data = path.read_bytes()
    receipt = json.loads(data)
    if receipt.get("pgid") != pgid or receipt.get("pid") != pgid or receipt.get("sid") != pgid:
        raise RuntimeError("owned process receipt identity mismatch")
    closed = path.with_suffix(".closed.json")
    value = {"receipt_sha256": hashlib.sha256(data).hexdigest(), "pgid": pgid,
             "closed_at": time.time(), "group_empty": True}
    try:
        fd = os.open(closed, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        prior = json.loads(closed.read_text())
        if prior.get("receipt_sha256") != value["receipt_sha256"] or not prior.get("group_empty"):
            raise RuntimeError("owned process closure receipt mismatch")
        return
    with os.fdopen(fd, "w") as handle:
        json.dump(value, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())


def _process_group_alive(hooks, pgid: int) -> bool:
    """Return True when a process that is not a zombie is in the group."""
    proc = hooks.Path('/proc')
    if sys.platform.startswith('linux') and proc.is_dir():
        for directory in proc.iterdir():
            if not directory.name.isdecimal():
                continue
            try:
                fields = (directory / 'stat').read_text().rsplit(')', 1)[1].split()
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                # Inaccessible unrelated processes must not obscure our group.
                try:
                    if os.getpgid(int(directory.name)) != pgid:
                        continue
                except ProcessLookupError:
                    continue
                raise
            if int(fields[2]) == pgid and fields[0] not in {'Z', 'X'}:
                return True
        return False
    # POSIX hosts without procfs still need an observed non-zombie drain.
    import subprocess
    result = subprocess.run(['ps', '-e', '-o', 'pgid=,stat='],
                            capture_output=True, text=True, check=True, timeout=0.25)
    return any(int(fields[0]) == pgid and fields[1][0] not in {'Z', 'X'}
               for line in result.stdout.splitlines() if len(fields := line.split()) >= 2)


def _process_group_births(hooks, pgid: int) -> set[tuple[int, int]] | None:
    """Return the PID and start time of each live member of the process group."""
    if not sys.platform.startswith('linux'):
        return None
    members = set()
    for directory in hooks.Path('/proc').iterdir():
        if not directory.name.isdecimal():
            continue
        try:
            fields = (directory / 'stat').read_text().rsplit(')', 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            try:
                if os.getpgid(int(directory.name)) != pgid:
                    continue
            except ProcessLookupError:
                continue
            raise
        if int(fields[2]) == pgid and fields[0] not in {'Z', 'X'}:
            members.add((int(directory.name), int(fields[19])))
    return members


def _capture_process_group_births(hooks, pid_file: Path | None):
    """Read the group ID from the PID file and capture the birth records of its members."""
    if pid_file is None or os.name != 'posix':
        return None
    try:
        return hooks._process_group_births(int(pid_file.read_text().strip()))
    except FileNotFoundError:
        return None
    except Exception as exc:
        raise hooks.SpawnCleanupError('owned process group birth could not be verified') from exc


async def _terminate_process_group_checked(hooks, pid_file: Path | None, *, captured_births=None) -> None:
    """Terminate the owned process group and wait until it stops."""
    if pid_file is None or os.name != "posix":
        return
    try:
        pgid = int(pid_file.read_text().strip())
    except FileNotFoundError:
        return
    if pgid <= 1 or pgid == os.getpgrp():
        raise RuntimeError('refusing to terminate an unowned process group')
    anchors = (hooks._process_group_births(pgid) if captured_births is None
               else set(captured_births))
    for sig, delay in ((signal.SIGTERM, 0.25), (signal.SIGKILL, 0.0)):
        members = hooks._process_group_births(pgid)
        if anchors is not None and members is not None:
            if not anchors.intersection(members):
                if members:
                    raise RuntimeError('process group birth identity changed during cleanup')
                break
            # New children belong to this still-birth-anchored live group.
            anchors.update(members)
        if not hooks._process_group_alive(pgid):
            break
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            break
        if delay:
            await asyncio.sleep(delay)
    # Signal delivery is asynchronous, including SIGKILL. Do not publish spawn
    # completion or allow replacement until actual owned work has stopped.
    deadline = asyncio.get_running_loop().time() + hooks._PROCESS_GROUP_CLOSE_TIMEOUT
    while hooks._process_group_alive(pgid):
        if asyncio.get_running_loop().time() >= deadline:
            # Retain the breadcrumb if closure cannot be certified.
            raise TimeoutError('owned process group did not stop after termination')
        await asyncio.sleep(hooks._PROCESS_GROUP_POLL_SECONDS)
    hooks._record_process_group_closed(pid_file, pgid)
    pid_file.unlink(missing_ok=True)


async def _drain_spawn_cleanup(cleanup) -> None:
    """Run the cleanup task to completion even when it is cancelled."""
    task = asyncio.create_task(cleanup)
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    # A closure failure takes precedence over cancellation: otherwise the
    # controller could regard retained execution as a cancelled/eligible worker.
    task.result()
    if interrupted:
        raise asyncio.CancelledError


async def _cleanup_codex_attempt(hooks, codex, interrupt_task, pid_file) -> None:
    """Clean up one Codex attempt."""
    births = None
    try:
        births = hooks._capture_process_group_births(pid_file)
        if interrupt_task is not None:
            interrupt_task.cancel()
            await asyncio.gather(interrupt_task, return_exceptions=True)
        # Leave slow close cancellable. Shield only mandatory group cleanup,
        # so a cancelled worker cannot retain its server or delay the controller
        # by another full close timeout.
        await hooks._close_codex_bounded(codex)
    finally:
        await hooks._drain_spawn_cleanup(hooks._terminate_process_group(pid_file, captured_births=births))


class Spawn:
    """Start workers and record the result of each call."""

    json = json
    asyncio = asyncio
    os = os
    sys = sys
    tempfile = tempfile
    Path = Path
    _idle_guard = staticmethod(_idle_guard)
    _max_retries = staticmethod(_max_retries)
    _retry_sleep = staticmethod(_retry_sleep)
    _worktree_prompt = staticmethod(_worktree_prompt)
    _give_up = _give_up

    def _stop_requested(self, cwd) -> bool:
        """Check for the stop request after each stream item."""
        from ..config import find_unity_dir
        directory = find_unity_dir(self.Path(cwd))
        return directory is not None and (directory / "stop-requested").exists()

    _agent_env = staticmethod(_agent_env)
    _sum_usage = staticmethod(_sum_usage)
    _ts = staticmethod(_ts)
    _write_codex_agents = staticmethod(_write_codex_agents)
    _PERMANENT = ("exit code 1", "usage limit", "upgrade to", "authentication", "unauthorized",
                  "401", "invalid api key", "login", "requires a newer version")
    _CODEX_INTERRUPT_REQUEST_TIMEOUT = 10.0
    _CODEX_INTERRUPT_DRAIN_TIMEOUT = 20.0
    _CODEX_CLOSE_TIMEOUT = 15.0
    _completion_feedback = _completion_feedback
    _emit_delta = _emit_delta
    _flush_delta = _flush_delta

    def _tool_log(self, cwd, name: str, tool: str, detail: str = "") -> None:
        """Per-call tool telemetry → .unity/logs/tools.jsonl (best-effort)."""
        from ..config import find_unity_dir
        return _tool_log(find_unity_dir, cwd, name, tool, detail)

    def _write_run_log(self,
        agent: Agent,
        cwd: Path,
        seconds: float,
        log_context: dict | None = None,
    ) -> None:
        """Append per-agent run accounting to .unity/logs/run.jsonl (best-effort)."""
        from ..config import find_unity_dir
        return _write_run_log(self, find_unity_dir, agent, cwd, seconds, log_context)

    def _worktree_write_roots(self, cwd: Path) -> tuple[Path, ...]:
        """Grant worker source access, plus the shared paths used by existing tools.

    Main-checkout phases retain their existing permissions. Resolve .unity and
    package links: granting their parent would also grant writes to main source.
    This isolates source edits, not mutually distrustful agents' shared state.
    """
        return _worktree_write_roots(self.PIPELINE, cwd)

    async def _terminate_process_group(self, pid_file: Path | None) -> None:
        return await _formal_terminate_process_group(pid_file)

    def _log(self, name: str, msg, cwd=None) -> None:
        return _formal_log(self, name, msg, cwd)

    claude_spawner = claude_spawner


class FormalSpawn(Spawn):
    """Start a worker for formalization."""

    _process_group_wrapper = staticmethod(_process_group_wrapper)
    _claude_continuation = _claude_continuation


class ManagedSpawn(Spawn):
    """Track worker processes until they stop."""

    def assert_closed(self, root: 'Path') -> 'None':
        """Check the saved process records before a restart. Do not stop a saved process."""
        label = self.PIPELINE.title()
        directory = self.Path(root) / ".unity" / "jobs" / self.PIPELINE
        receipts = self.Path(root) / ".unity" / "forum" / self.PIPELINE / "processes"
        records = [(path, False) for path in directory.glob("*.json")]
        records.extend((path, True) for path in receipts.glob("*.json") if not path.name.endswith(".closed.json"))
        for path, worker_receipt in records:
            if path.is_symlink(): raise ValueError(f"{label} job registry contains a redirected record")
            try:
                content = path.read_bytes()
                record = json.loads(content)
                pid = int(record["pid"])
                pgid = int(record.get("pgid") or 0)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"cannot verify saved {label} job closure: " + path.name) from exc
            if pid <= 0 or pgid < 0: raise ValueError(f"invalid {label} process registration")
            if worker_receipt:
                if record.get("sid") != pgid or pgid != pid or not (record.get("start_ticks") or record.get("birth")):
                    raise ValueError("worker receipt lacks complete process birth/session identity")
                closure_path = path.with_suffix(".closed.json")
                if closure_path.exists():
                    if closure_path.is_symlink(): raise ValueError("worker closure receipt is redirected")
                    closure = json.loads(closure_path.read_text())
                    if (closure.get("receipt_sha256") != hashlib.sha256(content).hexdigest()
                            or closure.get("pgid") != pgid or closure.get("group_empty") is not True):
                        raise ValueError("worker closure receipt does not bind its exact birth receipt")
                    continue
            elif self.PIPELINE == "bump":
                if self._closed_job(record, receipts, pid, pgid):
                    continue
                # The original PID is absent or has another owner. Check only the group.
                pid = 0
            for target, group in ((pid, False), (pgid, True)):
                if not target or (group and os.name != "posix"): continue
                try:
                    (os.killpg if group else os.kill)(target, 0)
                except ProcessLookupError:
                    continue
                except PermissionError as exc:
                    raise ValueError(f"cannot verify saved {label} process closure; no signal sent") from exc
                raise ValueError(f"a registered {label} process or process group still exists; verify closure before resuming")

    def _receipt_wrapper(self, executable: Path, directory: Path, label: str, *, isolated=False) -> tuple[Path, Path]:
        """Start a process group and save the process identity before the command starts."""
        bump = self.PIPELINE == "bump"
        namespace = (
            "        pid_namespace = os.stat('/proc/self/ns/pid').st_ino\n"
            "        boot_id = pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()\n"
        ) if bump else ""
        fallback = "        pid_namespace, boot_id = None, None\n" if bump else ""
        session = (
            ", worker_session=os.environ.get('UNITY_BUMP_WORKER_SESSION'), "
            "pid_namespace=pid_namespace, boot_id=boot_id"
        ) if bump else ""
        wrapper = directory / f"{label}-group-wrapper"
        pid_file = directory / f"{label}-group.pid"
        wrapper.write_text(
            f"#!{sys.executable}{' -I' if isolated else ''}\n"
            "import os, sys, json, pathlib, subprocess, time, uuid\n"
            "os.setsid()\n"
            f"breadcrumb = pathlib.Path({str(pid_file.with_suffix('.receipt'))!r})\n"
            "breadcrumb.unlink(missing_ok=True)\n"
            f"pid_path = pathlib.Path({str(pid_file)!r})\n"
            "pid_pending = pid_path.with_suffix('.pid.tmp')\n"
            "pid_pending.write_text(str(os.getpid()))\n"
            "os.replace(pid_pending, pid_path)\n"
            f"receipt_dir = os.environ.get('UNITY_{self.PIPELINE.upper()}_PROCESS_RECEIPTS')\n"
            "if receipt_dir:\n"
            "    destination = pathlib.Path(receipt_dir)\n"
            "    if not destination.is_absolute() or destination.resolve() != destination:\n"
            "        raise RuntimeError('owned process receipts need an exact absolute directory')\n"
            "    destination.mkdir(parents=True, exist_ok=True)\n"
            "    pid = os.getpid()\n"
            "    ticks = None\n"
            "    if sys.platform.startswith('linux'):\n"
            "        ticks = int(pathlib.Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19])\n"
            "        birth = None\n"
            f"{namespace}    else:\n"
            "        birth = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, check=True).stdout.strip()\n"
            f"{fallback}        if not birth:\n"
            "            raise RuntimeError('owned process birth observation unavailable')\n"
            f"    receipt = dict(schema_version=1, pid=pid, pgid=os.getpgrp(), sid=os.getsid(0), start_ticks=ticks, birth=birth, cwd=os.getcwd(), executable={str(executable)!r}, created_at=time.time(){session})\n"
            "    receipt_path = destination / (str(pid) + '-' + uuid.uuid4().hex + '.json')\n"
            "    with os.fdopen(os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as handle:\n"
            "        json.dump(receipt, handle, sort_keys=True)\n"
            "        handle.flush()\n"
            "        os.fsync(handle.fileno())\n"
            "    pending = breadcrumb.with_suffix('.receipt.tmp')\n"
            "    pending.write_text(str(receipt_path))\n"
            "    os.replace(pending, breadcrumb)\n"
            f"os.execv({str(executable)!r}, [{str(executable)!r}, *sys.argv[1:]])\n"
        )
        wrapper.chmod(0o700)
        return wrapper, pid_file

    _PROCESS_GROUP_CLOSE_TIMEOUT = 1.0
    _PROCESS_GROUP_POLL_SECONDS = 0.01

    async def _terminate_process_group(self, pid_file: Path | None, *, captured_births=None) -> None:
        try:
            await self._terminate_process_group_checked(pid_file, captured_births=captured_births)
        except Exception as exc:
            raise self.SpawnCleanupError('owned process group closure could not be verified') from exc

    def _claude_sandbox_tmpdir(self) -> Path:
        """Use a short path for the Claude socket. Check the length before use."""
        import shutil

        scratch = self.Path(tempfile.mkdtemp(prefix=self._socket_prefix, dir="/tmp"))
        try:
            scratch.chmod(0o700)
            # Claude 2.1.105 appends a 16-hex nonce. Use the smaller macOS bound
            # (104 bytes, including NUL), which also fits Linux's 108-byte field.
            for root in (scratch, scratch.resolve()):
                for bridge in ("http", "socks"):
                    socket_path = root / f"claude-{bridge}-{'0' * 16}.sock"
                    if len(os.fsencode(socket_path)) >= 104:
                        raise ValueError("Claude sandbox socket path exceeds Unix socket limit")
            return scratch
        except BaseException:
            shutil.rmtree(scratch)
            raise

    _CODEX_CANCELLED_CLOSE_TIMEOUT = 0.25
    _CODEX_NOTIFICATION_DRAIN_TIMEOUT = 1.0
    _drain_spawn_cleanup = staticmethod(_drain_spawn_cleanup)
    _record_process_group_closed = staticmethod(_record_process_group_closed)
    _process_group_alive = _process_group_alive
    _process_group_births = _process_group_births
    _capture_process_group_births = _capture_process_group_births
    _terminate_process_group_checked = _terminate_process_group_checked

    def _log(self, name: str, msg, cwd=None) -> None:
        return _managed_log(self, name, msg, cwd)

    async def _close_codex_bounded(self, codex) -> None:
        # Already-cancelled workers must not start another full 15s close wait:
        # the controller's hard cancellation drain is only 10s. Still start SDK
        # close so its transport/router can wake registered notification queues.
        current = asyncio.current_task()
        timeout = (self._CODEX_CANCELLED_CLOSE_TIMEOUT if current and current.cancelling()
                   else self._CODEX_CLOSE_TIMEOUT)
        try:
            await asyncio.wait_for(codex.close(), timeout=timeout)
        except (asyncio.TimeoutError, Exception):
            pass

    _cleanup_codex_attempt = _cleanup_codex_attempt


class RuntimeHooks(Protocol):
    """Lifecycle and telemetry hooks used by the common execution loops."""
    _last_run_stats: 'dict'
    _CODEX_INTERRUPT_REQUEST_TIMEOUT: 'float'
    _CODEX_INTERRUPT_DRAIN_TIMEOUT: 'float'
    _CODEX_CLOSE_TIMEOUT: 'float'

    def _agent_env(self, agent, codex_home=None, env_overrides=None) -> 'dict': ...
    def _stop_requested(self, cwd) -> 'bool': ...
    def _process_group_wrapper(self, executable: 'Path', directory: 'Path', label: 'str') -> 'tuple[Path, Path]': ...
    async def _terminate_process_group(self, pid_file, **kwargs) -> 'None': ...
    def _idle_guard(self, iterator, timeout): ...
    def _log(self, name, message, cwd=None) -> 'None': ...
    def _give_up(self, error, attempt: 'int') -> 'bool': ...
    def _retry_sleep(self, error) -> 'float': ...
    def _write_codex_agents(self, home, subagents) -> 'None': ...
    def _codex_notifications(self, handle, codex, idle_timeout, stream_started, pid_file=None): ...
    async def _cleanup_codex_attempt(self, codex, interrupt_task, pid_file) -> 'None': ...
    async def _drain_spawn_cleanup(self, cleanup) -> 'None': ...
    async def _completion_feedback(self, callback, final, cwd): ...
    def _write_run_log(self, agent, cwd, seconds, log_context=None) -> 'None': ...
    def _sum_usage(self, previous, current): ...
    def _emit_delta(self, name, text): ...
    def _flush_delta(self, name): ...
    def _tool_log(self, cwd, name, tool, detail=""): ...


@dataclass(frozen=True)
class ExecutionPolicy:
    """Explicit adapters around one shared set of Claude/Codex/AG loops.

    Preparation hooks return backend option dictionaries, not running workers.
    Claude preparation may return `sdk_cwd` for a separate SDK startup directory.
    It defaults to the caller cwd and does not change lifecycle/source bindings.
    `on_normal_completion` preserves an existing opt-in continuation API; normal
    pipeline callers and the Optimize controller do not enable it implicitly.
    """
    hooks: 'RuntimeHooks'
    claude_options: 'Callable[..., dict[str, Any]]'
    finish_claude: 'Callable[..., None]'
    codex_options: 'Callable[..., dict[str, Any]]'
    antigravity_options: 'Callable[..., dict[str, Any]]'
    callback_error: 'type[Exception]'
    unsuccessful_error: 'type[Exception]'
    cleanup_error: 'type[Exception]'
    on_normal_completion: 'Callable[[str | None], Awaitable[str | None]] | None' = None
    started_at: 'float | None' = None
