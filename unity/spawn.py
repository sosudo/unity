"""Start an agent with the selected provider and return its final text. Keep the credentials for
each agent in its own process.
"""

import asyncio
import json
import os
import signal
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

from rich.console import Console

from . import measure
from .config import Agent
from .core.spawn import ExecutionPolicy, FailedTurn, ProviderLimit, check_quota, codex_outcome, codex_status
from .core import spawn as _spawn_core, trial
from .core.spawn import (
    _agent_env, _idle_guard, _max_retries, _process_group_wrapper, _retry_sleep, _ts, _write_codex_agents,
)

_hooks = sys.modules[__name__]


class _PolicyCallbackError(Exception):
    """Unreachable sentinel for callers without an execution policy."""

_console = Console()


_SOLVE_MCP_ENV_KEYS = (
    "PATH",
    "UNITY_REAL_LAKE",
    "UNITY_SOLVE_PROJECT_ROOT",
    "UNITY_SOLVE_TASK_ID",
    *_spawn_core.WORKER_ENV_KEYS,
)


def solve_mcp_with_runtime_env(
    servers: dict, environ: Mapping[str, str],
) -> dict:
    """Pass only the permitted worker variables to the local Lean server."""
    return _spawn_core.lean_mcp_env(_SOLVE_MCP_ENV_KEYS, servers, environ)


async def _terminate_process_group(pid_file: Path | None) -> None:
    return await _spawn_core._formal_terminate_process_group(pid_file)


_PERMANENT = _spawn_core.Spawn._PERMANENT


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
    return _spawn_core._formal_log(_hooks, name, msg, cwd)


async def claude_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                         mcp_servers: dict, *, permission: str = "bypassPermissions",
                         idle_timeout: float = 600.0, subagents=(),
                         env_overrides: dict[str, str] | None = None,
                         own_process_group: bool = False,
                         execution_policy: ExecutionPolicy | None = None) -> str | None:
    """Run Claude with the settings and cleanup rules of the caller."""
    return await _spawn_core.run_claude(
        execution_policy.hooks if execution_policy else _hooks,
        agent, system_prompt, prompt, cwd, mcp_servers,
        permission=permission, idle_timeout=idle_timeout, subagents=subagents,
        env_overrides=env_overrides, own_process_group=own_process_group,
        on_normal_completion=execution_policy.on_normal_completion if execution_policy else None,
        callback_error=execution_policy.callback_error if execution_policy else _PolicyCallbackError,
        unsuccessful_error=execution_policy.unsuccessful_error if execution_policy else _PolicyCallbackError,
        execution_policy=execution_policy, display=_hooks,
    )


async def _claude_continuation(agent, options, prompt, cwd,
                               callback, idle_timeout, *, on_sdk_closed=None, execution_policy):
    """Run the next turn with the active worker settings."""
    return await _spawn_core.continue_claude(
        execution_policy.hooks, agent, options, prompt, cwd, callback, idle_timeout,
        on_sdk_closed=on_sdk_closed, policy=execution_policy,
    )


def _write_codex_config(home: Path, agent: Agent, mcp_servers: dict,
                        writable_root: Path | None = None) -> str | None:
    """Write the settings for the original single-root commands."""
    return _spawn_core.write_codex_config(_hooks, home, agent, mcp_servers, writable_root, single=True)


# codex >=0.117 does not expose MCP tools to custom Responses-API providers
# (openai/codex#19871, #23186, #26977) — codex agents call them via `unity mcp` instead.
_CODEX_MCP_NOTE = (
    "\n\nIMPORTANT — MCP tools on this backend: your model does NOT receive MCP tools natively. "
    "Every MCP tool in this prompt (forum_*, ledger_*, lean_*, axle, aristotle) is instead called "
    "through the shell:\n"
    "    unity mcp <server> <tool> '<json-args>'\n"
    "Examples:\n"
    "    unity mcp unity-forum forum_brief '{\"author\": \"<your agent name>\"}'\n"
    "    unity mcp unity-forum register_strategy '{\"decl\": \"My.theorem\", \"author\": \"<you>\", \"description\": \"...\", \"strategy_family\": \"core_method\"}'\n"
    "    unity mcp unity-forum claim_strategy '{\"strategy_id\": \"strategy-...\", \"author\": \"<you>\"}'\n"
    "    unity mcp lean-lsp lean_goal '{\"file_path\": \"...\", \"line\": 12}'\n"
    "Servers: unity-forum (all forum_*/ledger_* tools), lean-lsp, axle and aristotle when "
    "configured. Read every forum/tool instruction in this prompt as 'run it via unity mcp'. "
    "The forum contract is not optional on this backend — use it through this command.\n")

_SOLVE_CODEX_MCP_NOTE = _spawn_core.formal_mcp_note("solve", native=False, phased=False)


def _codex_mcp_note(profile: str) -> str:
    return _SOLVE_CODEX_MCP_NOTE if profile == "solve" else _CODEX_MCP_NOTE


_CODEX_INTERRUPT_REQUEST_TIMEOUT = 10.0
_CODEX_INTERRUPT_DRAIN_TIMEOUT = 20.0
_CODEX_CLOSE_TIMEOUT = 15.0


_codex_notifications = _spawn_core.codex_notifications(_hooks)


async def codex_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                        mcp_servers: dict, *, permission: str = "bypassPermissions",
                        idle_timeout: float = 600.0, subagents=(),
                        interrupt_event: asyncio.Event | None = None,
                        env_overrides: dict[str, str] | None = None,
                        own_process_group: bool = False,
                        mcp_profile: str = "prove",
                        execution_policy: ExecutionPolicy | None = None) -> str | None:
    from openai_codex import AsyncCodex, CodexConfig, Sandbox

    prove_effort = None
    if execution_policy is None and mcp_profile == "prove" and env_overrides is not None:
        prove_effort = env_overrides.get("UNITY_PROVE_CODEX_REASONING_EFFORT")
        if prove_effort is not None:
            from openai_codex.types import ReasoningEffort
            if prove_effort not in {effort.value for effort in ReasoningEffort}:
                raise ValueError("UNITY_PROVE_CODEX_REASONING_EFFORT contains an invalid effort")

    runtime = execution_policy.hooks if execution_policy else sys.modules[__name__]
    on_normal_completion = execution_policy.on_normal_completion if execution_policy else None
    CallbackError = execution_policy.callback_error if execution_policy else _PolicyCallbackError
    CleanupError = execution_policy.cleanup_error if execution_policy else _PolicyCallbackError
    UnsuccessfulTurnError = execution_policy.unsuccessful_error if execution_policy else _PolicyCallbackError
    home = Path(tempfile.mkdtemp(prefix="unity-codex-"))
    if execution_policy is None:
        system_prompt = system_prompt + _codex_mcp_note(mcp_profile)

        # from a worktree cwd, the agent still needs write access to the main project (.unity/)
        from .config import find_unity_dir
        unity_dir = find_unity_dir(Path(cwd))
        provider = _write_codex_config(home, agent, mcp_servers,
                                       writable_root=unity_dir.parent if unity_dir else None)
        _write_codex_agents(home, subagents)
        # bypassPermissions ~ full_access; anything more restrictive still needs to edit files.
        sandbox = Sandbox.full_access if permission == "bypassPermissions" else Sandbox.workspace_write
    else:
        prepared = execution_policy.codex_options(agent, cwd, system_prompt, mcp_servers, home,
                                                    permission, env_overrides, mcp_profile)
        system_prompt, provider, sandbox = (prepared[name] for name in ("system_prompt", "provider", "sandbox"))
        runtime._write_codex_agents(home, subagents)

    codex_bin, pid_file = _spawn_core.codex_command(runtime, _hooks, home, own_process_group)
    attempt = 0
    while True:
        attempt += 1
        agent_env = runtime._agent_env(agent, home, env_overrides)
        if execution_policy is None:
            config_kwargs = {}
            if mcp_profile == "solve" and (env_overrides or {}).get("UNITY_REAL_LAKE"):
                # Login startup and cached shell state can move elan ahead of solve's
                # Lake shim even when the app-server process receives the right PATH.
                config_kwargs["config_overrides"] = (
                    "allow_login_shell=false",
                    "features.shell_snapshot=false",
                    "shell_environment_policy.set.PATH=" + json.dumps(agent_env["PATH"]),
                )
        else:
            config_kwargs = prepared["config_options"](agent_env)
        if prove_effort is not None:
            config_kwargs["config_overrides"] = (
                config_kwargs.get("config_overrides", ())
                + ("model_reasoning_effort=" + json.dumps(prove_effort),)
            )
        cfg = CodexConfig(
            cwd=str(cwd), env=agent_env, codex_bin=codex_bin, **config_kwargs,
        )
        codex = AsyncCodex(config=cfg)
        final = None
        interrupt_task = None
        turn_finished = asyncio.Event()
        stream_started = asyncio.Event()
        meter = measure.attempt(agent)
        try:
            # login_api_key is OpenAI-official auth only; custom providers (base_url set)
            # authenticate via the provider's env_key (CODEX_API_KEY in runtime._agent_env).
            if agent.api_key and not agent.base_url:
                await codex.login_api_key(agent.api_key)
            thread_options = prepared["thread_options"] if execution_policy else {}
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
            turns = 0
            while True:
                if execution_policy is not None and (runtime._stop_requested(cwd)
                        or (interrupt_event is not None and interrupt_event.is_set())):
                    meter.finish(codex_status(interrupt_event, stopped=True))
                    return final
                turn_finished = asyncio.Event()
                stream_started = asyncio.Event()
                final = None
                if turns:
                    meter.pending()
                turns += 1
                handle = await thread.turn(next_prompt)

                async def interrupt_turn() -> None:
                    """Stop a Codex turn without cancelling its thread-backed queue wait.

                    openai-codex implements next_turn_notification with asyncio.to_thread
                    around a blocking Queue.get(). Cancelling that await abandons the worker
                    thread. Ask the app server to interrupt instead, then leave the stream
                    registered until it completes or transport shutdown wakes the waiter.
                    """
                    assert interrupt_event is not None
                    await interrupt_event.wait()
                    await stream_started.wait()
                    try:
                        await asyncio.wait_for(
                            handle.interrupt(), timeout=runtime._CODEX_INTERRUPT_REQUEST_TIMEOUT
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        await asyncio.wait_for(codex.close(), timeout=runtime._CODEX_CLOSE_TIMEOUT)
                        return

                    try:
                        await asyncio.wait_for(
                            turn_finished.wait(), timeout=runtime._CODEX_INTERRUPT_DRAIN_TIMEOUT
                        )
                    except asyncio.TimeoutError:
                        # Interrupt was acknowledged but no terminal event arrived. Close
                        # while the stream queue is still registered so fail_all() wakes its
                        # blocking notification waiter before the generator unregisters it.
                        await asyncio.wait_for(codex.close(), timeout=runtime._CODEX_CLOSE_TIMEOUT)

                if interrupt_event is not None:
                    interrupt_task = asyncio.create_task(
                        interrupt_turn(), name=f"codex-interrupt:{agent.name}"
                    )

                # handle.run() and handle.stream() are competing consumers of one notification
                # queue — using both (in any order) starves one and hangs. Consume ONLY the
                # stream and assemble the final response from agentMessage items ourselves.
                usage = None
                successful = False
                failed = False
                stopped = False
                failure_detail = ""
                notifications = (runtime._codex_notifications(handle, codex, idle_timeout, stream_started, pid_file)
                                 if execution_policy else _codex_notifications(handle, codex, idle_timeout, stream_started))
                async for note in notifications:
                    runtime._log(agent.name, note, cwd)
                    if runtime._stop_requested(cwd):
                        stopped = True
                        _console.print(f"[yellow]{_ts()} \\[{agent.name}] safe stop — ending turn[/yellow]")
                        break
                    method = getattr(note, "method", "") or ""
                    payload = getattr(note, "payload", None)
                    if method == "turn/completed":
                        turn_finished.set()
                    if method in {"error", "turn/failed", "turn/completed"}:
                        successful, failed, failure_detail = codex_outcome(method, payload, failure_detail)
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
                            meter.sample(usage=usage, turns=turns)
                thread_usage = usage if usage is not None else thread_usage
                runtime._last_run_stats[agent.name] = {"cost_usd": None, "usage": thread_usage}
                if execution_policy is None:
                    if failed and not runtime._stop_requested(cwd) and not (interrupt_event and interrupt_event.is_set()):
                        raise FailedTurn("Codex turn failed: " + failure_detail)
                    _spawn_core.require_review_success("Codex", successful)
                    meter.finish(codex_status(interrupt_event, stopped=stopped or failed, successful=successful))
                    return final
                if interrupt_task is not None:
                    interrupt_task.cancel()
                    await asyncio.gather(interrupt_task, return_exceptions=True)
                    interrupt_task = None
                if (runtime._stop_requested(cwd)
                        or (interrupt_event is not None and interrupt_event.is_set())):
                    meter.finish(codex_status(interrupt_event, stopped=True))
                    return final
                if not successful:
                    # Codex can report provider errors as a terminal notification
                    # rather than raising from the stream. Route those through
                    # the same inherited transport retry cap and backoff.
                    raise RuntimeError("Codex turn did not complete successfully"
                                       + (": " + failure_detail if failure_detail else ""))
                if on_normal_completion is None:
                    meter.finish("success")
                    return final
                next_prompt = await runtime._completion_feedback(on_normal_completion, final, cwd)
                if not next_prompt:
                    meter.finish("success")
                    return final
        except (asyncio.CancelledError, ProviderLimit, FailedTurn):
            raise
        except CallbackError as exc:
            raise exc.error
        except CleanupError:
            raise
        except UnsuccessfulTurnError:
            raise
        except Exception as e:
            check_quota(e)
            if interrupt_event is not None and interrupt_event.is_set():
                meter.finish("interrupted")
                return final
            if runtime._give_up(e, attempt):
                raise
            meter.finish(measure.status(e))
            wait = runtime._retry_sleep(e)
            runtime._log(agent.name, f"API Error ({e}), retrying in {int(wait)}s...")
            await asyncio.sleep(wait)
        finally:
            turn_finished.set()
            if execution_policy is not None:
                await runtime._cleanup_codex_attempt(codex, interrupt_task, pid_file)
            else:
                if interrupt_task is not None:
                    interrupt_task.cancel()
                    await asyncio.gather(interrupt_task, return_exceptions=True)
                # close() can hang after an aborted turn; don't let cleanup wedge the agent.
                try:
                    await asyncio.wait_for(codex.close(), timeout=runtime._CODEX_CLOSE_TIMEOUT)
                except (asyncio.TimeoutError, Exception):
                    pass
                await runtime._terminate_process_group(pid_file)


async def antigravity_spawner(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                              mcp_servers: dict, *, permission: str = "bypassPermissions",
                              idle_timeout: float = 600.0, subagents=(),
                              env_overrides: dict[str, str] | None = None,
                              own_process_group: bool = False,
                              mcp_profile: str = "prove",
                              execution_policy: ExecutionPolicy | None = None) -> str | None:
    """Prepare the Antigravity command and use the shared event loop."""
    import shutil as _sh
    agy = _sh.which("agy")
    if agy is None:
        raise RuntimeError("antigravity backend needs the `agy` CLI installed and logged in "
                           "(https://antigravity.google)")
    runtime = execution_policy.hooks if execution_policy else sys.modules[__name__]
    on_normal_completion = execution_policy.on_normal_completion if execution_policy else None
    CallbackError = execution_policy.callback_error if execution_policy else _PolicyCallbackError
    UnsuccessfulTurnError = execution_policy.unsuccessful_error if execution_policy else _PolicyCallbackError
    pid_file = None
    if execution_policy is None:
        from .config import find_unity_dir
        unity_dir = find_unity_dir(Path(cwd))
        full = system_prompt + _codex_mcp_note(mcp_profile) + "\n\n---\n\nTASK:\n" + prompt
        cmd = [agy, "--print", full, "--model", agent.model, "--output-format", "stream-json",
               "--dangerously-skip-permissions", "--print-timeout", "72h"]
        if unity_dir is not None:  # worktree cwd still needs to write the main project's .unity/
            cmd += ["--add-dir", str(unity_dir.parent)]
    else:
        prepared = execution_policy.antigravity_options(agent, agy, cwd, system_prompt, prompt,
                                                          env_overrides, own_process_group, mcp_profile)
        full, cmd, pid_file = (prepared[name] for name in ("full", "cmd", "pid_file"))

    return await _spawn_core.run_antigravity(
        runtime, agent, cwd, cmd, full, pid_file, env_overrides=env_overrides,
        idle_timeout=idle_timeout, own_process_group=own_process_group,
        on_normal_completion=on_normal_completion, callback_error=CallbackError,
        unsuccessful_error=UnsuccessfulTurnError, display=_hooks, clock=_ts, policy=execution_policy,
        managed=execution_policy is not None, tracked=execution_policy is not None,
    )


def _write_run_log(
    agent: Agent,
    cwd: Path,
    seconds: float,
    log_context: dict | None = None,
) -> None:
    """Append per-agent run accounting to .unity/logs/run.jsonl (best-effort)."""
    from .config import find_unity_dir
    return _spawn_core._write_run_log(_hooks, find_unity_dir, agent, cwd, seconds, log_context)


def _solve_external_tools_prompt(mcp_servers: dict) -> str:
    """List the active services for Solve."""
    return _spawn_core._external_tools_prompt(_hooks, "SOLVE", mcp_servers)


async def spawn(agent: Agent, system_prompt: str, prompt: str, cwd: Path,
                mcp_servers: dict, *, permission: str = "bypassPermissions",
                idle_timeout: float = 600.0, subagents=(),
                interrupt_event: asyncio.Event | None = None,
                log_context: dict | None = None,
                env_overrides: dict[str, str] | None = None,
                own_process_group: bool = False,
                mcp_profile: str = "prove",
                execution_policy: ExecutionPolicy | None = None) -> str | None:
    backend = {"claude_code": claude_spawner, "codex": codex_spawner,
               "antigravity": antigravity_spawner}[agent.backend]
    import time
    t0 = (execution_policy.started_at
          if execution_policy is not None and execution_policy.started_at is not None
          else time.monotonic())
    cleanup_failed = False
    try:
        # Other solve phases keep their own prompts, without proof-development catalogs.
        if mcp_profile == "solve" and (log_context or {}).get("phase") == "formalizing":
            system_prompt += "\n\n" + _solve_external_tools_prompt(mcp_servers)
        if mcp_profile == "solve":
            worker_env = dict(os.environ)
            worker_env.update(_agent_env(agent, env_overrides=env_overrides))
            mcp_servers = solve_mcp_with_runtime_env(mcp_servers, worker_env)
        kwargs = {
            "permission": permission,
            "idle_timeout": idle_timeout,
            "subagents": subagents,
            "env_overrides": env_overrides,
            "own_process_group": own_process_group,
        }
        if execution_policy is not None:
            kwargs["execution_policy"] = execution_policy
        if agent.backend == "codex":
            kwargs["interrupt_event"] = interrupt_event
            kwargs["mcp_profile"] = mcp_profile
        elif agent.backend == "antigravity":
            kwargs["mcp_profile"] = mcp_profile
        with measure.call(agent, log_context):
            return await backend(agent, trial.prompt(system_prompt), trial.prompt(prompt), cwd, mcp_servers, **kwargs)
    except BaseException as exc:
        cleanup_failed = bool(execution_policy is not None and
                              isinstance(exc, execution_policy.cleanup_error))
        raise
    finally:
        if not cleanup_failed:
            logger = execution_policy.hooks._write_run_log if execution_policy else _write_run_log
            logger(agent, cwd, time.monotonic() - t0, log_context)
