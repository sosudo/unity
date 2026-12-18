"""Start workers with the settings of the calling pipeline."""

import asyncio
import hashlib
import json
import os
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..config import Agent


CompletionCallback = Callable[[str | None], Awaitable[str | None]]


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
            status = "completed"
            if check_status:
                status = getattr(getattr(payload, "turn", None), "status", None)
                status = getattr(status, "value", status)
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
    from claude_agent_sdk import query, ClaudeAgentOptions, AgentDefinition
    import shutil

    isolation = {}
    roots = hooks._worktree_write_roots(cwd)
    if roots:
        claude_worktree_options = hooks._claude_worktree_options_import()
        isolation = claude_worktree_options(cwd, roots)
        system_prompt += _worktree_prompt(cwd)

    cli_path = None
    pid_file = None
    if own_process_group and os.name == "posix":
        from claude_agent_sdk._internal.transport import subprocess_cli
        bundled = Path(subprocess_cli.__file__).parent.parent.parent / "_bundled" / "claude"
        real_cli = bundled if bundled.is_file() else Path(shutil.which("claude") or "")
        if real_cli.is_file():
            group_dir = Path(tempfile.mkdtemp(prefix="unity-claude-group-"))
            cli_path, pid_file = hooks._process_group_wrapper(real_cli, group_dir, "claude")

    agents_def = {
        s["name"]: AgentDefinition(description=s["description"], prompt=s["prompt"], tools=s["tools"])
        for s in subagents
    }
    options = ClaudeAgentOptions(
        system_prompt=system_prompt,
        mcp_servers={name: ({"type": "http", **cfg} if cfg.get("url") else cfg)
                     for name, cfg in mcp_servers.items()},
        agents=agents_def,
        cwd=str(cwd),
        permission_mode=isolation.pop("permission_mode", permission),
        model=agent.model,
        max_budget_usd=agent.budget,
        env=hooks._agent_env(agent, env_overrides=env_overrides),
        cli_path=cli_path,
        **isolation,
    )
    attempt = 0
    while True:
        attempt += 1
        try:
            if on_normal_completion is not None:
                return await hooks._claude_continuation(
                    agent, options, prompt, cwd,
                    on_normal_completion, idle_timeout,
                )
            final = None
            stream = query(prompt=prompt, options=options)
            try:
                async for msg in hooks._idle_guard(stream, idle_timeout):
                    hooks._log(agent.name, msg, cwd)
                    if type(msg).__name__ == "ResultMessage":
                        final = getattr(msg, "result", None)
                        hooks._last_run_stats[agent.name] = {
                            "cost_usd": getattr(msg, "total_cost_usd", None),
                            "num_turns": getattr(msg, "num_turns", None),
                        }
                    if hooks._stop_requested(cwd):
                        # Safe stop: wind down at the next stream item instead of being killed
                        # mid-write; abandoning the iterator disconnects the SDK client cleanly.
                        hooks._console.print(f"[yellow]{_ts()} \\[{agent.name}] safe stop — ending turn[/yellow]")
                        return final
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
            return final
        except hooks._CompletionCallbackError as exc:
            raise exc.error
        except hooks._UnsuccessfulTurnError:
            raise
        except Exception as e:
            if hooks._give_up(e, attempt):
                raise
            wait = hooks._retry_sleep(e)
            hooks._log(agent.name, f"API Error ({e}), retrying in {int(wait)}s...")
            await hooks._terminate_process_group(pid_file)
            await asyncio.sleep(wait)
        finally:
            await hooks._terminate_process_group(pid_file)


async def _claude_continuation(hooks, agent, options, prompt, cwd,
                               callback, idle_timeout):
    """Run turns in one connected Claude session."""
    from claude_agent_sdk import ClaudeSDKClient

    client = ClaudeSDKClient(options=options)
    await client.connect()
    total_turns = 0
    try:
        while not hooks._stop_requested(cwd):
            await client.query(prompt)
            result = None
            stream = client.receive_response()
            try:
                async for msg in hooks._idle_guard(stream, idle_timeout):
                    hooks._log(agent.name, msg, cwd)
                    if type(msg).__name__ == "ResultMessage":
                        result = msg
                        total_turns += getattr(msg, "num_turns", 0) or 0
                        # The SDK reports cumulative session cost, not a per-turn delta.
                        hooks._last_run_stats[agent.name] = {
                            "cost_usd": getattr(msg, "total_cost_usd", None),
                            "num_turns": total_turns,
                        }
                    if hooks._stop_requested(cwd):
                        return getattr(result, "result", None)
            finally:
                await stream.aclose()
            if result is None or getattr(result, "is_error", True):
                detail = getattr(result, "subtype", "missing successful result")
                raise hooks._UnsuccessfulTurnError(f"Claude turn did not complete successfully: {detail}")
            final = getattr(result, "result", None)
            prompt = await hooks._completion_feedback(callback, final, cwd)
            if not prompt:
                return final
    finally:
        await client.disconnect()


def _source_write_codex_config(home: Path, agent: Agent, mcp_servers: dict,
                        writable_roots: tuple[Path, ...] = ()) -> str | None:
    """Write config.toml in CODEX_HOME with sandbox, provider and MCP server settings."""
    return _write_codex_config(
        sys.modules[__name__], home, agent, mcp_servers, writable_roots, project=False, policy=None,
    )


def _write_codex_config(runtime, home, agent, mcp_servers, writable_roots, *, project, policy):
    """Write the sandbox, provider, server and tool settings in the agent directory."""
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
    if writable_roots:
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


async def _run_codex(
    hooks, runtime, pipeline, agent: Agent, system_prompt: str, prompt: str, cwd: Path, mcp_servers: dict,
    *, project: bool, permission: str, idle_timeout: float, subagents, interrupt_event: asyncio.Event | None,
    env_overrides: dict[str, str] | None, own_process_group: bool, mcp_profile: str,
    on_normal_completion: CompletionCallback | None,
) -> str | None:
    """Run the Codex thread. Use the cleanup procedure for the selected pipeline."""
    # The source pipelines use shared runtime functions and local hooks.
    # Formalize and Bump supply both from their local modules.
    from openai_codex import AsyncCodex, CodexConfig, Sandbox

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
        try:
            # login_api_key is OpenAI-official auth only; custom providers (base_url set)
            # authenticate via the provider's env_key (CODEX_API_KEY in _agent_env).
            if agent.api_key and not agent.base_url:
                await codex.login_api_key(agent.api_key)
            thread_options = {}
            if roots:
                from openai_codex import ApprovalMode
                thread_options["approval_mode"] = ApprovalMode.deny_all
            thread = await codex.thread_start(
                model=agent.model,
                model_provider=provider,
                sandbox=sandbox,
                base_instructions=system_prompt,
                cwd=str(cwd),
                **thread_options,
            )
            next_prompt = prompt
            thread_usage = None
            while True:
                if (hooks._stop_requested(cwd)
                        or (interrupt_event is not None and interrupt_event.is_set())):
                    return final
                turn_finished = runtime.asyncio.Event()
                stream_started = runtime.asyncio.Event()
                final = None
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
                usage = None
                successful = False
                if bump:
                    failure_detail = ""
                async for note in hooks._codex_notifications(
                    handle, codex, idle_timeout, stream_started, *((pid_file,) if bump else ())
                ):
                    hooks._log(agent.name, note, cwd)
                    if hooks._stop_requested(cwd):
                        hooks._console.print(f"[yellow]{runtime._ts()} \\[{agent.name}] safe stop — ending turn[/yellow]")
                        break
                    method = getattr(note, "method", "") or ""
                    payload = getattr(note, "payload", None)
                    if bump and method in {"error", "turn/failed"}:
                        error = getattr(payload, "error", None)
                        failure_detail = str(getattr(error, "message", None)
                                             or getattr(payload, "message", None) or failure_detail)[:1000]
                    if method == "turn/completed":
                        turn_finished.set()
                        if bump:
                            turn = getattr(payload, "turn", None)
                            status = getattr(turn, "status", None)
                            successful = getattr(status, "value", status) == "completed"
                            error = getattr(turn, "error", None)
                            failure_detail = str(getattr(error, "message", None) or failure_detail)[:1000]
                        else:
                            status = getattr(getattr(payload, "turn", None), "status", None)
                            successful = getattr(status, "value", status) == "completed"
                    if method == "item/completed":
                        root = getattr(getattr(payload, "item", None), "root", None)
                        if getattr(root, "type", "") == "agentMessage":
                            final = getattr(root, "text", None) or final
                    elif method == "thread/tokenUsage/updated":
                        total = getattr(getattr(payload, "token_usage", None), "total", None)
                        if total is not None:
                            usage = {k: getattr(total, k) for k in
                                     ("input_tokens", "cached_input_tokens", "output_tokens",
                                      "reasoning_output_tokens", "total_tokens") if hasattr(total, k)}
                thread_usage = usage if usage is not None else thread_usage
                hooks._last_run_stats[agent.name] = {"cost_usd": None, "usage": thread_usage}
                if interrupt_task is not None:
                    interrupt_task.cancel()
                    await runtime.asyncio.gather(interrupt_task, return_exceptions=True)
                    interrupt_task = None
                if bump:
                    if (hooks._stop_requested(cwd)
                            or (interrupt_event is not None and interrupt_event.is_set())):
                        return final
                    if not successful:
                        if (mcp_profile == "bump"
                                and "selected model is at capacity" in failure_detail.lower()):
                            raise hooks.BumpProviderCapacityError(failure_detail)
                        # Codex can report provider errors as a terminal notification
                        # rather than raising from the stream. Route those through
                        # the same inherited transport retry cap and backoff.
                        raise RuntimeError("Codex turn did not complete successfully"
                                           + (": " + failure_detail if failure_detail else ""))
                    if on_normal_completion is None:
                        return final
                else:
                    if (on_normal_completion is None or hooks._stop_requested(cwd)
                            or (interrupt_event is not None and interrupt_event.is_set())):
                        return final
                    if not successful:
                        raise hooks._UnsuccessfulTurnError("Codex turn did not complete successfully")
                next_prompt = await hooks._completion_feedback(on_normal_completion, final, cwd)
                if not next_prompt:
                    return final
        except runtime.asyncio.CancelledError:
            raise
        except hooks._CompletionCallbackError as exc:
            raise exc.error
        except ((hooks.SpawnCleanupError, hooks.BumpProviderCapacityError, hooks._UnsuccessfulTurnError)
                if bump else hooks._UnsuccessfulTurnError):
            raise
        except Exception as e:
            if interrupt_event is not None and interrupt_event.is_set():
                return final
            if hooks._give_up(e, attempt):
                raise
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
    import json as _json
    import shutil as _sh
    agy = _sh.which("agy")
    if agy is None:
        raise RuntimeError("antigravity backend needs the `agy` CLI installed and logged in "
                           "(https://antigravity.google)")
    roots = hooks._worktree_write_roots(cwd)
    if roots:
        system_prompt += _worktree_prompt(cwd)
    full = system_prompt + hooks._codex_mcp_note(
        mcp_profile, (env_overrides or {}).get(f'UNITY_{pipeline_upper}_PROFILE'),
    ) + "\n\n---\n\nTASK:\n" + prompt
    cmd = [agy, "--print", full, "--model", agent.model, "--output-format", "stream-json",
           "--dangerously-skip-permissions", "--print-timeout", "72h"]
    if roots:
        # AG has no per-session editor/path hook. Its native terminal sandbox is
        # best effort; keep headless tool approvals so shell-MCP is not soft-denied.
        cmd += ["--sandbox"]
        for root in roots:
            if root == Path(cwd).resolve():
                continue
            cmd += ["--add-dir", str(root)]
        hooks._console.print(
            f"[yellow]{agent.name}: Antigravity worktree isolation is best effort; "
            "terminal sandbox enabled, editor writes rely on the worktree policy.[/yellow]"
        )

    attempt = 0
    total_usage = None
    continuation_warned = False
    while True:
        if hooks._stop_requested(cwd):
            return None
        attempt += 1
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(cwd), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL,
            env=hooks._agent_env(agent, env_overrides=env_overrides),
            start_new_session=own_process_group and os.name == "posix")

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
            async for raw in hooks._idle_guard(_lines(), idle_timeout):
                try:
                    e = _json.loads(raw)
                except _json.JSONDecodeError:
                    continue
                ev = e.get("event")
                if ev == "step_update":
                    su = e.get("step_update", {})
                    st = su.get("step_type", "")
                    if st == "agent_response" and su.get("text_delta"):
                        hooks._emit_delta(agent.name, su["text_delta"])
                    elif (su.get("state") == "DONE"
                          and st not in ("agent_response", "checkpoint", "user_input", "unknown", "")):
                        hooks._console.print(f"[dim]{_ts()} \\[{agent.name}][/dim] [cyan]⚙ {st[:80]}[/cyan]")
                        hooks._tool_log(cwd, agent.name, st)
                elif ev == "result":
                    r = e.get("result", {})
                    successful = r.get("status") == "SUCCESS"
                    final = r.get("response") or final
                    usage = r.get("usage")
                    if r.get("status") not in (None, "SUCCESS"):
                        failed = r.get("status")
                        hooks._console.print(f"[red]{_ts()} \\[{agent.name}] ✗ agy result: {failed}[/red]")
                if hooks._stop_requested(cwd):
                    hooks._console.print(f"[yellow]{_ts()} \\[{agent.name}] safe stop — ending turn[/yellow]")
                    if own_process_group and os.name == "posix":
                        os.killpg(proc.pid, signal.SIGTERM)
                    else:
                        proc.terminate()
                    break
            rc = await proc.wait()
            if failed:
                failure_type = hooks._UnsuccessfulTurnError if on_normal_completion is not None else RuntimeError
                raise failure_type(f"agy turn failed: {failed}")
            if final is None and rc not in (0, -15):
                failure_type = hooks._UnsuccessfulTurnError if on_normal_completion is not None else RuntimeError
                raise failure_type(f"agy exited with code {rc} and no response")
            hooks._flush_delta(agent.name)
            hooks._console.print(f"[green]{_ts()} \\[{agent.name}] ✓ turn complete[/green]")
            total_usage = hooks._sum_usage(total_usage, usage)
            hooks._last_run_stats[agent.name] = {"cost_usd": None, "usage": total_usage}
            if on_normal_completion is not None and not hooks._stop_requested(cwd):
                if not successful or rc != 0:
                    raise hooks._UnsuccessfulTurnError("Antigravity turn did not complete successfully")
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
        except hooks._CompletionCallbackError as exc:
            raise exc.error
        except hooks._UnsuccessfulTurnError:
            raise
        except Exception as e:
            if proc.returncode is None:
                proc.kill()
            if hooks._give_up(e, attempt):
                raise
            wait = hooks._retry_sleep(e)
            hooks._log(agent.name, f"API Error ({e}), retrying in {int(wait)}s...")
            await asyncio.sleep(wait)
        finally:
            if proc.returncode is None:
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
    try:
        if hooks._stop_requested(cwd):
            return None
        phase = (log_context or {}).get("phase")
        if phase and f'UNITY_{pipeline.upper()}_PROFILE' not in (env_overrides or {}):
            env_overrides = {**(env_overrides or {}), f'UNITY_{pipeline.upper()}_PROFILE': phase}
        # Other autoformalize phases keep their own prompts, without proof-development catalogs.
        if (mcp_profile == pipeline
                and (env_overrides or {}).get(f'UNITY_{pipeline.upper()}_PROFILE', phase) == "formalizing"):
            system_prompt += "\n\n" + _pipeline_external_tools_prompt(mcp_servers)
        if mcp_profile == pipeline:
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
        return await backend(agent, system_prompt, prompt, cwd, mcp_servers, **kwargs)
    finally:
        hooks._write_run_log(agent, cwd, time.monotonic() - t0, log_context)


def formal_mcp_with_runtime_env(
    _PIPELINE_MCP_ENV_KEYS, _PIPELINE_UVX_ENV_KEYS,
    servers: dict, environ: Mapping[str, str],
) -> dict:
    """Return MCP server settings with selected worker environment keys."""
    result = servers
    for name, env_keys in (
        ("lean-lsp", _PIPELINE_MCP_ENV_KEYS),
        ("axle", _PIPELINE_UVX_ENV_KEYS),
        ("unity-forum", _PIPELINE_MCP_ENV_KEYS),
    ):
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

    _claude_continuation = _claude_continuation


class ManagedSpawn(Spawn):
    """Track worker processes until they stop."""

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
