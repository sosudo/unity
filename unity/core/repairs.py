"""Run a repair attempt for a reported source problem."""

from __future__ import annotations

import asyncio
import json
import os


def repair_attempt_limit() -> int | float:
    """Read the limit for repair attempts. If MAX_ATTEMPTS is empty, use no limit."""
    value = os.getenv("MAX_ATTEMPTS", "").strip()
    return int(value) if value else float("inf")


async def run_source_repairs(hooks, state_api, roster, paths, max_attempts, issue_ids=None) -> dict:
    """Assign open source problems to the agents in turn. Keep the current round count."""
    allowed = set(issue_ids) if issue_ids is not None else None
    agents = [roster.primary] + [a for a in roster.agents if a.name != roster.primary.name]
    processed = set()
    while not hooks.stop_requested(paths.project_root):
        state = state_api.load_state(paths.forum)
        issue = next((issue for issue in state_api.ready_source_issues(state)
                      if issue["issue_id"] not in processed
                      and (allowed is None or issue["issue_id"] in allowed)), None)
        if issue is None:
            break
        issue_id = issue["issue_id"]
        processed.add(issue_id)
        exhausted = set()
        for agent in agents:
            while not hooks.stop_requested(paths.project_root):
                result = await hooks.source_repair_turn(agent, roster, paths, issue_id, max_attempts)
                status = result["status"]
                if status == "exhausted":
                    exhausted.add(agent.name)
                    break
                if status != "attempted" or result["issue"].get("status") != "open":
                    break
            state = state_api.load_state(paths.forum)
            if not any(item["issue_id"] == issue_id for item in state_api.ready_source_issues(state)):
                break
        if len(exhausted) == len(agents):
            state_api.mark_source_issue_unresolved(
                paths.forum, issue_id, "Every configured agent exhausted its source-repair attempts",
            )
        if hooks.stop_requested(paths.project_root):
            break
    return state_api.load_state(paths.forum)


async def source_repair_turn(
    hooks, state_api, runtime, build_mcp, pipeline, agent, roster, paths, issue_id: str, max_attempts: int | float,
    *, interrupt_event: asyncio.Event | None = None, cleanup_error=(),
) -> dict:
    """Claim one source problem and make one repair attempt."""
    _agent_runtime_env = runtime._agent_runtime_env
    _formal_worktree = runtime._formal_worktree
    forum_brief = runtime.forum_brief

    if hooks.stop_requested(paths.project_root):
        return {"status": "stopped"}
    claim = state_api.claim_source_issue(paths.forum, issue_id, agent.name, max_attempts)
    if claim["status"] != "claimed":
        return claim
    error = ""
    try:
        state = state_api.load_state(paths.forum)
        diagnosis = hooks.source_diagnosis_input(state, issue_id)
        tree = _formal_worktree(paths.project_root, agent.name)
        hooks.worktree.link_runtime_state(tree, paths.project_root)
        hooks.worktree.symlink_lake_cache(tree, paths.project_root)
        env = _agent_runtime_env(paths, state, agent.name)
        env[f"UNITY_{pipeline.upper()}_PROFILE"] = "source_repair"
        system = (
            hooks._preamble(agent, roster, icrl_enabled=False)
            + "\n" + hooks.load_role_prompt("SOURCE_REPAIR")
            + "\n" + hooks.load_prompt(f"{pipeline.upper()}_SOURCE_REPAIR_TOOLS")
            + "\n" + forum_brief(paths, "source_repair", agent.name)
        )
        result = await hooks.spawn(
            agent, system,
            "Diagnose this exact reported issue before assuming the source is defective:\n"
            + json.dumps(claim["issue"], sort_keys=True)
            + "\nExact diagnosis input: " + json.dumps(diagnosis, sort_keys=True)
            + "\nSubmit source diagnosis first: false alarm, encoding error, actual source defect, or uncertain. "
              "Only a confirmed source defect calls for an evidence-backed source-repair proposal. "
              "Never edit supplied source files or Lean project files during this repair turn. "
              "Your worktree may contain an unfinished formalization; preserve it unchanged.",
            tree, build_mcp(paths, "source_repair"),
            interrupt_event=interrupt_event, env_overrides=env, own_process_group=True,
            mcp_profile=pipeline,
            log_context={"command": pipeline, "run_id": state.get("run_id"),
                         "phase": state["phase"], "role": "source_repair", "issue_id": issue_id,
                         "attempt_id": claim["attempt_id"]},
        )
        if isinstance(result, BaseException):
            error = f"{type(result).__name__}: {result}"
    except asyncio.CancelledError:
        error = "source repair interrupted"
        raise
    except cleanup_error as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        issue = state_api.finish_source_repair_attempt(
            paths.forum, issue_id, agent.name, claim["attempt_id"], error=error,
        )
    return {"status": "attempted", "issue": issue, "error": error}
