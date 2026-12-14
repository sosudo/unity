"""Start and stop Optimize workers and record their process identities."""

import asyncio
import hashlib
import json
import os
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

from rich.console import Console

from . import spawn as _shared_spawn
from .core import spawn as _spawn_core
from .core.spawn import (
    _agent_env,
    _drain_spawn_cleanup,
    _idle_guard,
    _max_retries,
    _record_process_group_closed,
    _retry_sleep,
    _sum_usage,
    _ts,
    _write_codex_agents,
)
from .execution_policy import ExecutionPolicy
from .config import Agent

_hooks = sys.modules[__name__]


def assert_closed(root: 'Path') -> 'None':
    """Read-only conservative registry check; never kill a saved PID on resume.

    Old registrations do not contain sufficient birth identity to authorize a
    signal. Any currently existing PID/group is therefore a blocker, even if it
    may be unrelated PID reuse. Dead records remain as recoverable evidence.
    """
    directory = Path(root) / ".unity" / "jobs" / "optimize"
    receipts = Path(root) / ".unity" / "forum" / "optimize" / "processes"
    records = [(path, False) for path in directory.glob("*.json")]
    records.extend((path, True) for path in receipts.glob("*.json") if not path.name.endswith(".closed.json"))
    for path, worker_receipt in records:
        if path.is_symlink(): raise ValueError("Optimize job registry contains a redirected record")
        try:
            content = path.read_bytes()
            record = json.loads(content)
            pid = int(record["pid"])
            pgid = int(record.get("pgid") or 0)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError("cannot verify saved Optimize job closure: " + path.name) from exc
        if pid <= 0 or pgid < 0: raise ValueError("invalid Optimize process registration")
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
        for target, group in ((pid, False), (pgid, True)):
            if not target or (group and os.name != "posix"): continue
            try:
                (os.killpg if group else os.kill)(target, 0)
            except ProcessLookupError:
                continue
            except PermissionError as exc:
                raise ValueError("cannot verify saved Optimize process closure; no signal sent") from exc
            raise ValueError("a registered Optimize process or process group still exists; verify closure before resuming")


_console = Console()

CompletionCallback = Callable[[str | None], Awaitable[str | None]]


class _UnsuccessfulTurnError(RuntimeError):
    """A terminal session failure, not a transient transport exception to retry."""


class SpawnCleanupError(RuntimeError):
    """Owned execution could not be closed; never reschedule it as a retry."""


class _CompletionCallbackError(Exception):
    """Keep controller failures out of the backend's transient API retry loop."""

    def __init__(self, error: Exception):
        self.error = error
        super().__init__(str(error))


async def _completion_feedback(callback: CompletionCallback, final: str | None,
                               cwd: Path) -> str | None:
    return await _spawn_core._completion_feedback(_hooks, callback, final, cwd)


def _worktree_write_roots(cwd: Path, *, profile: str | None = None) -> tuple[Path, ...]:
    """Grant worker source access, plus the shared paths used by existing tools.

    Main-checkout phases retain their existing permissions. Resolve .unity and
    package links: granting their parent would also grant writes to main source.
    This isolates source edits, not mutually distrustful agents' shared state.
    """
    import shutil
    import subprocess

    from .config import find_unity_dir

    cwd = Path(cwd).resolve()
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
    git_dir, common = (Path(line).resolve() for line in git.stdout.splitlines())
    # Candidate commits share Git objects/refs/maintenance locks with main.
    # Grant metadata, never the enclosing source checkout.
    roots = [cwd, git_dir, common]
    if private:
        binding = json.loads(marker.read_text())
        project = Path(binding["project_root"]).resolve()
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
        roots.append(Path(cache.stdout.strip()).resolve())
    if profile == "retrospective":
        from .optimize_worktree import retrospective_library_root
        roots.append(retrospective_library_root())
    if any(path != cwd and cwd.is_relative_to(path) for path in roots):
        raise ValueError("optimize shared write access cannot include the source checkout")
    return tuple(dict.fromkeys(roots))


def _worktree_prompt(cwd: Path, *, profile: str | None = None) -> str:
    return (
        f"\n\nWORKTREE WRITE POLICY: Your source workspace is exactly {Path(cwd).resolve()}. "
        "Use this directory as workdir/cwd for every shell command and Lean tool. "
        "When your turn permits source changes, keep source and proof edits here. "
        "Administrative planning files are not source edits. Main and other agents' worktrees "
        "are read-only to you, including through absolute paths, ../ paths, and symlinks. "
        "Shared runtime/build directories exist for Unity tools, not as alternate source "
        "workspaces. Use the Forum tools for shared state, candidate submission, and sync; "
        "Unity alone integrates candidates into main. If a write is denied, correct its "
        "destination or report the blocker; do not disable or bypass the restriction."
        + _planning_file_prompt(profile)
    )


def _planning_file_prompt(profile: str | None) -> str:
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


# ── env (per-agent, never global) ──────────────────────────────────────────────

_OPTIMIZE_MCP_ENV_KEYS = (
    "PATH",
    "UNITY_REAL_LAKE",
    "UNITY_REAL_LEAN",
    "UNITY_OPTIMIZE_PROJECT_ROOT",
    "UNITY_OPTIMIZE_TASK_ID",
    "UNITY_OPTIMIZE_SCORE_REQUEST_ID",
    "UNITY_OPTIMIZE_PHASE_DISPATCH_ID",
    "UNITY_OPTIMIZE_STRATEGY_ID",
    "UNITY_OPTIMIZE_AUTHOR",
    "UNITY_OPTIMIZE_WORKTREE",
    "UNITY_OPTIMIZE_BASE_SHA",
    "UNITY_OPTIMIZE_PROCESS_RECEIPTS",
    "UNITY_OPTIMIZE_PROFILE",
    "UNITY_OPTIMIZE_SCRATCH",
    "UNITY_OPTIMIZE_WORKFLOW",
    "UNITY_OPTIMIZE_LAKE_ARGS",
    "UNITY_OPTIMIZE_DRAFT_PATH",
    "UNITY_AGENT_NAME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "UV_TOOL_DIR",
    "UV_TOOL_BIN_DIR",
    "LAKE_CACHE_DIR",
)

_OPTIMIZE_UVX_ENV_KEYS = (
    "PATH", "TMPDIR", "TMP", "TEMP", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR",
)


def optimize_mcp_with_runtime_env(
    servers: dict, environ: Mapping[str, str],
) -> dict:
    """Bind optimize's local services to a worker's non-secret runtime.

    Stdio SDKs may inherit the guarded PATH without its companion variables.
    They also omit UV_TOOL_DIR, causing uvx to write to the read-only global
    tools install. Explicitly forward worker scratch paths to both uvx services.
    Never forward the whole worker environment (which contains credentials) or
    alter shared mappings; retain each service's explicitly configured keys.
    """
    return _spawn_core.formal_mcp_with_runtime_env(
        _OPTIMIZE_MCP_ENV_KEYS, _OPTIMIZE_UVX_ENV_KEYS, servers, environ,
    )


# Audited names from OPTIMIZE_{LEAN,AXLE,ARISTOTLE}_TOOLS.md. A newly installed
# service tool is not automatically authorized. Forum names come from its actual
# phase registration below, rather than a second copy of that contract.
_OPTIMIZE_LEAN_INSPECTION_TOOLS = (
    "lean_goal", "lean_term_goal", "lean_diagnostic_messages", "lean_file_outline",
    "lean_hover_info", "lean_completions", "lean_declaration_file", "lean_references",
    "lean_local_search", "lean_leansearch", "lean_loogle", "lean_leanfinder",
    "lean_state_search", "lean_hammer_premise", "lean_code_actions", "lean_run_code",
    "lean_verify", "lean_minimal_hypotheses", "lean_profile_proof", "lean_get_widgets",
    "lean_get_widget_source",
)
_OPTIMIZE_AXLE_INSPECTION_TOOLS = (
    "check", "verify_proof", "highlight", "extract_decls", "list_environments",
    "read_share_url", "read_docs",
)
_OPTIMIZE_AXLE_PROOF_TOOLS = (
    "repair_proofs", "simplify_theorems", "disprove", "merge", "rename", "normalize",
    "theorem2lemma", "theorem2sorry", "have2lemma", "have2sorry", "sorry2lemma",
    "share_url",
)
_OPTIMIZE_ARISTOTLE_INSPECTION_TOOLS = (
    "aristotle_status", "aristotle_wait", "aristotle_list",
)


def _optimize_codex_tool_policy(mcp_servers: dict, phase: str, *,
                                score_only: bool = False) -> dict[str, tuple[str, ...]]:
    """Authorize only this phase's existing public tools on known transports.

    Codex MCP approval is independent of shell approval_policy. Preapproval here
    is scoped to the pipeline API already delegated to this worker, not to an
    arbitrary server or any tools it might advertise in a future release.
    """
    from .forum.optimize_server import PROFILE_TOOLS, SCORE_TOOLS

    if phase not in PROFILE_TOOLS:
        raise ValueError(f"unknown optimize MCP phase {phase!r}")
    catalogs = {
        "unity-forum": tuple(tool.__name__ for tool in
                             (SCORE_TOOLS if score_only else PROFILE_TOOLS[phase])),
        "lean-lsp": _OPTIMIZE_LEAN_INSPECTION_TOOLS
            + (("lean_multi_attempt",) if phase == "optimizing" and not score_only else ()),
        "axle": _OPTIMIZE_AXLE_INSPECTION_TOOLS
            + (_OPTIMIZE_AXLE_PROOF_TOOLS if phase == "optimizing" and not score_only else ()),
        "aristotle": _OPTIMIZE_ARISTOTLE_INSPECTION_TOOLS
            + (("aristotle_submit", "aristotle_result", "aristotle_cancel")
               if phase == "optimizing" and not score_only else ()),
    }
    # lean_build is intentionally not authorized: workers must not initiate the
    # controller's project-wide build through either native MCP or the bridge.
    transports = {
        "lean-lsp": ("uvx", ["lean-lsp-mcp"]),
        "axle": ("uvx", ["--from", "axiom-axle-mcp", "axle-mcp-server"]),
        "aristotle": (sys.executable, ["-m", "unity.aristotle"]),
    }
    result = {}
    for name, cfg in mcp_servers.items():
        if name not in catalogs or cfg.get("url"):
            raise ValueError(f"unrecognized optimize MCP transport {name!r}")
        args = cfg.get("args", [])
        if name == "unity-forum":
            trusted = (
                cfg.get("command") == sys.executable
                and isinstance(args, list) and len(args) in {8, 10}
                and args[:3] == ["-m", "unity.forum.optimize_server", "--forum-dir"]
                and args[4] == "--project-root" and args[6:8] == ["--profile", phase]
                and (len(args) == 8 or (args[8] == "--author" and isinstance(args[9], str)))
            )
        else:
            command, expected_args = transports[name]
            trusted = cfg.get("command") == command and args == expected_args
        if not trusted:
            raise ValueError(f"unexpected optimize MCP command/profile for {name!r}")
        allowed = catalogs[name]
        if "enabled_tools" in cfg:
            allowed = tuple(tool for tool in allowed if tool in cfg["enabled_tools"])
        disabled = cfg.get("disabled_tools", ())
        result[name] = tuple(tool for tool in allowed if tool not in disabled)
    return result


def _optimize_codex_policy_overrides(
    policy: dict[str, tuple[str, ...]], mcp_servers: dict,
) -> tuple[str, ...]:
    """Pin scoped approval above project config, without changing shell approvals."""
    return _spawn_core._codex_policy_overrides(policy, mcp_servers)


def _optimize_codex_shell_overrides(environ: Mapping[str, str]) -> tuple[str, ...]:
    """Keep every phase on its assigned runtime, including non-login shell calls."""
    return ("allow_login_shell=false", "features.shell_snapshot=false") + tuple(
        "shell_environment_policy.set." + key + "=" + json.dumps(environ[key])
        for key in _OPTIMIZE_MCP_ENV_KEYS if key in environ
    )


def _process_group_wrapper(executable: Path, directory: Path, label: str, *, isolated=False) -> tuple[Path, Path]:
    """Wrap a CLI so its entire process tree has an optimize-owned process group."""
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
        "receipt_dir = os.environ.get('UNITY_OPTIMIZE_PROCESS_RECEIPTS')\n"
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
        "    else:\n"
        "        birth = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, check=True).stdout.strip()\n"
        "        if not birth:\n"
        "            raise RuntimeError('owned process birth observation unavailable')\n"
        f"    receipt = dict(schema_version=1, pid=pid, pgid=os.getpgrp(), sid=os.getsid(0), start_ticks=ticks, birth=birth, cwd=os.getcwd(), executable={str(executable)!r}, created_at=time.time())\n"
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


def _process_group_alive(pgid: int) -> bool:
    """Check for a live process in the group."""
    return _spawn_core._process_group_alive(_hooks, pgid)


def _process_group_births(pgid: int) -> set[tuple[int, int]] | None:
    """Read the process IDs and start times for this group on Linux."""
    return _spawn_core._process_group_births(_hooks, pgid)


def _capture_process_group_births(pid_file: Path | None):
    return _spawn_core._capture_process_group_births(_hooks, pid_file)


async def _terminate_process_group(pid_file: Path | None, *, captured_births=None) -> None:
    try:
        await _terminate_process_group_checked(pid_file, captured_births=captured_births)
    except Exception as exc:
        raise SpawnCleanupError('owned process group closure could not be verified') from exc


async def _terminate_process_group_checked(pid_file: Path | None, *, captured_births=None) -> None:
    return await _spawn_core._terminate_process_group_checked(
        _hooks, pid_file, captured_births=captured_births,
    )


# ── stream helpers ──────────────────────────────────────────────────────────────


# Transient API failures are retried; the cap follows the MAX_ATTEMPTS env flag
# (blank/unset = retry indefinitely). Rate limits get a short backoff; other
# failures (overloads, dead providers) wait longer between attempts.


# Signatures of permanent failures (dead CLI, bad/exhausted credentials): retrying
# these forever just burns wall-clock — give up after two attempts regardless of
# the MAX_ATTEMPTS-driven cap for transient errors.
_PERMANENT = ("exit code 1", "usage limit", "upgrade to", "authentication", "unauthorized",
              "401", "invalid api key", "login", "requires a newer version")


def _give_up(exc, attempt: int) -> bool:
    return _spawn_core._give_up(_hooks, exc, attempt)

# Last-run accounting per agent name, harvested by spawn() into .unity/logs/run.jsonl
# so benchmark runs can compare cost across rosters.
_last_run_stats: dict[str, dict] = {}

# Per-agent buffer assembling streamed token deltas into whole log lines.
_delta_buf: dict[str, str] = {}


def _emit_delta(name: str, delta: str) -> None:
    return _spawn_core._emit_delta(_hooks, name, delta)


def _flush_delta(name: str) -> None:
    return _spawn_core._flush_delta(_hooks, name)


def _stop_requested(cwd) -> bool:
    """Safe stop: .unity/stop-requested asks agents to end after the current stream item."""
    from .config import find_unity_dir
    u = find_unity_dir(Path(cwd))
    return u is not None and (u / "stop-requested").exists()


def _tool_log(cwd, name: str, tool: str, detail: str = "") -> None:
    """Per-call tool telemetry → .unity/logs/tools.jsonl (best-effort)."""
    from .config import find_unity_dir
    return _spawn_core._tool_log(find_unity_dir, cwd, name, tool, detail)


def _log(name: str, msg, cwd=None) -> None:
    return _spawn_core._managed_log(_hooks, name, msg, cwd)


# ── backends ────────────────────────────────────────────────────────────────────

def _claude_sandbox_tmpdir() -> Path:
    """Keep Claude's HTTP/SOCKS bridge sockets below Unix path limits.

    Worker cache paths can be much longer than sockaddr_un.sun_path. This is
    private, invocation-local socket scratch, not a replacement for those
    persistent caches or for the MCP servers' explicitly configured runtime.
    """
    import shutil

    scratch = Path(tempfile.mkdtemp(prefix="uo-", dir="/tmp"))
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


async def claude_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                         mcp_servers: dict, *, permission: str = "bypassPermissions",
                         idle_timeout: float = 600.0, subagents=(),
                         env_overrides: dict[str, str] | None = None,
                         own_process_group: bool = False,
                         on_normal_completion: CompletionCallback | None = None) -> str | None:
    """Compatibility entry point; execution uses the shared backend loop."""
    return await _shared_spawn.claude_spawner(agent, system_prompt, prompt, cwd, mcp_servers,
        permission=permission, idle_timeout=idle_timeout, subagents=subagents,
        env_overrides=env_overrides, own_process_group=own_process_group,
        execution_policy=_execution_policy(on_normal_completion))


def _write_codex_config(home: Path, agent: Agent, mcp_servers: dict,
                        writable_roots: tuple[Path, ...] = (), *,
                        optimize_phase: str | None = None,
                        score_only: bool = False) -> str | None:
    """Seed CODEX_HOME/config.toml with a custom provider (if base_url), MCP servers,
    and workspace-write sandbox tuning. Returns the provider id to pass as
    model_provider, or None for the default openai provider."""
    policy = (_optimize_codex_tool_policy(mcp_servers, optimize_phase, score_only=score_only)
              if optimize_phase is not None else {})
    home.mkdir(parents=True, exist_ok=True)
    # No api_key -> ride the user's Codex subscription: copy their login into this
    # agent's isolated CODEX_HOME.
    if not agent.api_key:
        user_auth = Path.home() / ".codex" / "auth.json"
        if user_auth.exists():
            import shutil
            shutil.copy2(user_auth, home / "auth.json")
    lines: list[str] = []
    # Keep network access for tools, without granting the main source checkout.
    lines += ["[sandbox_workspace_write]", "network_access = true"]
    if writable_roots:
        lines.append("writable_roots = " + json.dumps([str(path) for path in writable_roots]))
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
            lines.append("command = " + json.dumps(cfg["command"]))
            if cfg.get("args"):
                lines.append("args = " + json.dumps(cfg["args"]))
        elif cfg.get("url"):
            lines.append("url = " + json.dumps(cfg["url"]))
            headers = cfg.get("http_headers") or cfg.get("headers")
            if headers:
                lines.append("http_headers = { " + ", ".join(
                    f"{json.dumps(key)} = {json.dumps(value)}" for key, value in headers.items()
                ) + " }")
        if name in policy:
            lines.append("enabled_tools = " + json.dumps(policy[name]))
            lines.append('default_tools_approval_mode = "prompt"')
        lines.append("")
        if cfg.get("env"):
            lines.append(f"[mcp_servers.{name}.env]")
            for k, v in cfg["env"].items():
                lines.append(f'{k} = {json.dumps(str(v), ensure_ascii=False)}')
            lines.append("")
        for tool in policy.get(name, ()):
            lines.extend((f"[mcp_servers.{name}.tools.{tool}]",
                          'approval_mode = "approve"', ""))
    (home / "config.toml").write_text("\n".join(lines))
    return provider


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


def _codex_mcp_note(profile: str, phase: str | None = None) -> str:
    return _OPTIMIZE_CODEX_MCP_NOTE + _planning_file_prompt(phase)


_CODEX_INTERRUPT_REQUEST_TIMEOUT = 10.0
_CODEX_INTERRUPT_DRAIN_TIMEOUT = 20.0
_CODEX_CLOSE_TIMEOUT = 15.0
_CODEX_CANCELLED_CLOSE_TIMEOUT = 0.25
_CODEX_NOTIFICATION_DRAIN_TIMEOUT = 1.0


async def _close_codex_bounded(codex) -> None:
    # Already-cancelled workers must not start another full 15s close wait:
    # the controller's hard cancellation drain is only 10s. Still start SDK
    # close so its transport/router can wake registered notification queues.
    current = asyncio.current_task()
    timeout = (_CODEX_CANCELLED_CLOSE_TIMEOUT if current and current.cancelling()
               else _CODEX_CLOSE_TIMEOUT)
    try:
        await asyncio.wait_for(codex.close(), timeout=timeout)
    except (asyncio.TimeoutError, Exception):
        pass


async def _cleanup_codex_attempt(codex, interrupt_task, pid_file) -> None:
    return await _spawn_core._cleanup_codex_attempt(_hooks, codex, interrupt_task, pid_file)


_codex_notifications = _spawn_core.managed_codex_notifications(_hooks)


async def codex_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                        mcp_servers: dict, *, permission: str = "bypassPermissions",
                        idle_timeout: float = 600.0, subagents=(),
                        interrupt_event: asyncio.Event | None = None,
                        env_overrides: dict[str, str] | None = None,
                        own_process_group: bool = False,
                        mcp_profile: str = "optimize",
                        on_normal_completion: CompletionCallback | None = None) -> str | None:
    """Compatibility entry point; execution uses the shared backend loop."""
    return await _shared_spawn.codex_spawner(agent, system_prompt, prompt, cwd, mcp_servers,
        permission=permission, idle_timeout=idle_timeout, subagents=subagents,
        env_overrides=env_overrides, own_process_group=own_process_group,
        execution_policy=_execution_policy(on_normal_completion),
        interrupt_event=interrupt_event, mcp_profile=mcp_profile)


async def antigravity_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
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
        return await _shared_spawn.antigravity_spawner(agent, system_prompt, prompt, cwd, mcp_servers,
            permission=permission, idle_timeout=idle_timeout, subagents=subagents,
            env_overrides=env_overrides, own_process_group=own_process_group,
            execution_policy=_execution_policy(on_normal_completion, agy_sandboxes=sandboxes),
            mcp_profile=mcp_profile)
    except SpawnCleanupError:
        cleanup_failed = True
        raise
    finally:
        _finish_agy_sandboxes(sandboxes, cleanup_failed)


# ── dispatch ──────────────────────────────────────────────────────────────────

def _write_run_log(
    agent: Agent,
    cwd: Path,
    seconds: float,
    log_context: dict | None = None,
) -> None:
    """Append per-agent run accounting to .unity/logs/run.jsonl (best-effort)."""
    from .config import find_unity_dir
    return _spawn_core._write_run_log(_hooks, find_unity_dir, agent, cwd, seconds, log_context)


def _optimize_external_tools_prompt(mcp_servers: dict) -> str:
    """Describe configured optimization tools without exposing credentials."""
    return _spawn_core._external_tools_prompt(_hooks, 'OPTIMIZE', mcp_servers)


def _claude_options(cwd, system_prompt, mcp_servers, permission, env_overrides):
    scratch = None
    sdk_cwd = None
    isolation = {}
    profile = (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE")
    read_only = profile == "critic" or bool((env_overrides or {}).get("UNITY_OPTIMIZE_SCORE_REQUEST_ID"))
    roots = _worktree_write_roots(cwd, profile=profile)
    if read_only and not roots:
        raise ValueError("Optimize read-only Claude turns require private worktree isolation")
    if roots:
        from .optimize_worktree import claude_worktree_options
        scratch = _claude_sandbox_tmpdir()
        try:
            if read_only:
                import shlex

                source = Path(cwd).resolve(strict=True)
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
                stdio_adapter = str(Path(__file__).with_name("optimize_stdio_cwd.py").resolve(strict=True))
                mcp_servers = {
                    name: ({**cfg, "command": sys.executable,
                            "args": ["-I", stdio_adapter, "--cwd", str(source),
                                     "--", cfg["command"], *cfg.get("args", [])]}
                           if cfg.get("command") and not cfg.get("url") else cfg)
                    for name, cfg in mcp_servers.items()
                }
            isolation = claude_worktree_options(cwd, (*roots, scratch),
                read_only=read_only, retrospective=profile == "retrospective")
            system_prompt += _worktree_prompt(cwd, profile="critic" if read_only else profile)
            env_overrides = {**(env_overrides or {}),
                             **({"PWD": str(sdk_cwd)} if sdk_cwd is not None else {}),
                             **dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(scratch))}
        except BaseException:
            _finish_claude(scratch, True, False)
            raise

    return {"system_prompt": system_prompt, "env_overrides": env_overrides,
            "mcp_servers": {name: ({"type": "http", **cfg} if cfg.get("url") else cfg)
                            for name, cfg in mcp_servers.items()},
            "options": isolation, "scratch": scratch,
            **({"sdk_cwd": sdk_cwd} if sdk_cwd is not None else {})}


def _finish_claude(scratch, sdk_closed, cleanup_failed):
    if scratch is not None and sdk_closed and not cleanup_failed:
        import shutil
        shutil.rmtree(scratch)


def _codex_options(agent, cwd, system_prompt, mcp_servers, home, permission, env_overrides, mcp_profile):
    from openai_codex import Sandbox
    score_only = bool((env_overrides or {}).get("UNITY_OPTIMIZE_SCORE_REQUEST_ID"))
    system_prompt = system_prompt + _codex_mcp_note(
        mcp_profile, "critic" if score_only else (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE"),
    )

    roots = _worktree_write_roots(cwd, profile=(env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE"))
    if roots:
        system_prompt += _worktree_prompt(cwd, profile="critic" if score_only else (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE"))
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
        policy = _optimize_codex_tool_policy(mcp_servers, optimize_phase, score_only=score_only)
    provider = _write_codex_config(home, agent, mcp_servers,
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
                + _optimize_codex_shell_overrides(agent_env)
                + _optimize_codex_policy_overrides(policy, mcp_servers)
            )
        return config_kwargs

    thread_options = {}
    if roots:
        from openai_codex import ApprovalMode
        thread_options["approval_mode"] = ApprovalMode.deny_all
    return {"system_prompt": system_prompt, "provider": provider, "sandbox": sandbox,
            "config_options": config_options, "thread_options": thread_options}


def _antigravity_options(agent, agy, cwd, system_prompt, prompt, env_overrides, own_process_group,
                        mcp_profile, *, sandboxes=None):
    score_only = bool((env_overrides or {}).get("UNITY_OPTIMIZE_SCORE_REQUEST_ID"))
    profile = (env_overrides or {}).get("UNITY_OPTIMIZE_PROFILE")
    read_only = profile == "critic" or score_only
    roots = _worktree_write_roots(cwd, profile=profile)
    sandbox = None
    if read_only:
        if not own_process_group or sandboxes is None:
            raise ValueError("Optimize AGY read-only turns require owned process cleanup")
        from .optimize_agy_sandbox import prepare_sandbox
        sandbox = prepare_sandbox(agy, cwd, _agent_env(agent, env_overrides=env_overrides))
        sandboxes.append(sandbox)
        sandbox.preflight()
        import shlex
        system_prompt += (
            "\n\nREAD-ONLY SOURCE: This scoring or review turn cannot change source files. "
            "Your process starts in a private runtime directory outside source. "
            f"Use absolute paths for source reads. Run source commands with cd -- {shlex.quote(str(Path(cwd).resolve()))}. "
            "Use the existing Forum tools to submit scores or the review verdict. "
            "Do not create source startup files or change sandbox settings."
        )
    if roots:
        system_prompt += _worktree_prompt(cwd, profile="critic" if score_only else profile)
    full = system_prompt + _codex_mcp_note(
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
        group_dir = sandbox.directory if sandbox else Path(tempfile.mkdtemp(prefix="unity-antigravity-group-"))
        if sandbox:
            wrapped, pid_file = _process_group_wrapper(sandbox.executable, group_dir,
                                                      "antigravity", isolated=True)
        else:
            wrapped, pid_file = _process_group_wrapper(Path(agy), group_dir, "antigravity")
        cmd[0] = str(wrapped)
    if roots:
        # Read-only turns use a private settings overlay with exact runtime
        # write rules and an explicit sandbox-bypass denial. Writers retain
        # their existing native sandbox and headless approval behavior.
        cmd += ["--sandbox"]
        for root in roots:
            if root == Path(cwd).resolve() and not read_only:
                continue
            cmd += ["--add-dir", str(root)]
        if not read_only:
            _console.print(
                f"[yellow]{agent.name}: Antigravity worktree isolation is best effort; "
                "terminal sandbox enabled, editor writes rely on the worktree policy.[/yellow]"
            )

    return {"full": full, "cmd": cmd, "pid_file": pid_file}


def _finish_agy_sandboxes(sandboxes, cleanup_failed):
    if not cleanup_failed:
        for sandbox in sandboxes:
            sandbox.close()


def _execution_policy(on_normal_completion=None, *, started_at=None, agy_sandboxes=None):
    from functools import partial
    return ExecutionPolicy(
        hooks=sys.modules[__name__], claude_options=_claude_options, finish_claude=_finish_claude,
        codex_options=_codex_options,
        antigravity_options=partial(_antigravity_options, sandboxes=agy_sandboxes),
        callback_error=_CompletionCallbackError,
        unsuccessful_error=_UnsuccessfulTurnError, cleanup_error=SpawnCleanupError,
        on_normal_completion=on_normal_completion,
        started_at=started_at,
    )


async def spawn(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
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
        if _stop_requested(cwd):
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
            system_prompt += "\n\n" + _optimize_external_tools_prompt(mcp_servers)
        if mcp_profile == "optimize":
            worker_env = dict(os.environ)
            worker_env.update(_agent_env(agent, env_overrides=env_overrides))
            mcp_servers = optimize_mcp_with_runtime_env(mcp_servers, worker_env)
        policy = _execution_policy(on_normal_completion, started_at=started_at, agy_sandboxes=sandboxes)
        delegated = True
        return await _shared_spawn.spawn(agent, system_prompt, prompt, cwd, mcp_servers,
            permission=permission, idle_timeout=idle_timeout, subagents=subagents,
            interrupt_event=interrupt_event, log_context=log_context, env_overrides=env_overrides,
            own_process_group=own_process_group, mcp_profile=mcp_profile, execution_policy=policy)
    except SpawnCleanupError:
        cleanup_failed = True
        raise
    finally:
        _finish_agy_sandboxes(sandboxes, cleanup_failed)
        # Once delegated, shared dispatch accounts only after owned cleanup.
        if not delegated:
            _write_run_log(agent, cwd, time.monotonic() - started_at, log_context)
