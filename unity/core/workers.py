"""Prepare worktrees, start formalization workers and track their assignments."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from threading import Event


class FormalWorkers:
    """Keep the workers and the pending checks for one formalization round."""

    def __init__(self, hooks, pipeline, state_api, server, reviews, roster, paths, mcp, base_prompt):
        """Restore pending work and prepare a separate worktree for each worker."""
        self.hooks = hooks
        self.pipeline = pipeline
        self.state_api = state_api
        self.server = server
        self.reviews = reviews
        self.roster = roster
        self.paths = paths
        self.mcp = mcp
        self.base_prompt = base_prompt
        self.tools_prompt = self.hooks.load_prompt(f"{self.hooks.PIPELINE.upper()}_FORMALIZING_TOOLS")
        self.context = self.hooks.library.library_context()
        self.subagents = self.hooks.library.library_subagents()
        self.agents = {agent.name: agent for agent in self.roster.agents}
        self.agent_names = {self.state_api.author_key(name): name for name in self.agents}
        self.worktrees: dict[str, Path] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.stopping: dict[str, asyncio.Task] = {}
        self.roles: dict[str, str] = {}
        self.repair_issues: dict[str, str] = {}
        self.repair_exhausted: dict[str, set[str]] = {}
        self.review_inputs: dict[str, tuple[str, str]] = {}
        self.integration: asyncio.Task | None = None
        self.integration_candidate: dict = {}
        self.integration_cancel: Event | None = None
        self.interrupts: dict[str, asyncio.Event] = {}
        self.worker_targets: dict[str, str] = {}
        self.worker_revisions: dict[str, tuple[str, int]] = {}
        self.worker_attempts: dict[str, dict] = {}
        self.interrupted_workers: set[str] = set()
        self.blocked_launches: dict[str, str] = {}
        self.blocked_launch_keys: dict[tuple[str, str], str] = {}
        self.submission_nudges: set[tuple[str, str, str]] = set()
        self.manifest_attempts: dict[str, dict] = {}
        self.activity = {"worker_launches": 0, "integrations": 0, "review_launches": 0, "source_repairs": 0}
        # Persisted states can predate merge-time rejection reconciliation. Repair
        # that bookkeeping before deciding whether any work is dispatchable.
        state = self.state_api.reconcile_rejected_representations(self.paths.forum)
        self.reviews.recover_representation_reviews(self.paths.forum)
        # A prior controller may have stopped between starting an attempt and
        # recording its end. Do not let restarts repeat that author/input forever.
        for repair in self.state_api.current_manifest_repairs(state):
            for attempt in repair.get("attempts", []):
                if attempt.get("status") == "started":
                    self.state_api.finish_manifest_repair_attempt(
                        self.paths.forum, repair["repair_id"], attempt["author"], "interrupted",
                    )
        # Target notifications may arrive while verification runs in another thread.
        # Consume them separately: refreshing assignments must not consume candidates.
        self.target_events_seen = {event["event_id"] for event in state.get("events", [])}
        self.worker_targets.update({
            self.agent_names[key]: target for key, target in state.get("worker_tasks", {}).items()
            if key in self.agent_names
        })

        for agent in self.roster.agents:
            tree = self.hooks._formal_worktree(self.paths.project_root, agent.name)
            self.hooks.worktree.symlink_lake_cache(tree, self.paths.project_root)
            self.hooks.worktree.link_runtime_state(tree, self.paths.project_root)
            self.worktrees[agent.name] = tree

    def participating_strategy(self, current: dict, name: str, task_id: str = "") -> dict | None:
        """Find a current strategy for the worker. Prefer a strategy that the worker owns."""
        matches = [
            strategy for strategy in current.get("strategies", {}).values()
            if strategy.get("phase") == "formalizing"
            and self.state_api.strategy_is_current(current, strategy)
            and strategy.get("status") == "claimed"
            and self.state_api.participates(strategy, name)
            and (not task_id or strategy.get("target") == task_id)
        ]
        return next((strategy for strategy in matches
                     if self.state_api.author_key(strategy.get("owner")) == self.state_api.author_key(name)),
                    matches[0] if matches else None)

    def active_target(self, name: str) -> str:
        # Keep the actual launch target through stop-job cleanup, even after
        # completion consumes the attempt snapshot or registration changes hints.
        """Return the task for the current attempt, including the time necessary for cleanup."""
        return self.worker_revisions.get(name, (self.worker_targets.get(name, ""), 0))[0]

    def refresh_worker_targets(self, current: dict) -> None:
        """Update the task assignments from new Forum events."""
        for event in self.state_api.events_after(current, self.target_events_seen):
            self.target_events_seen.add(event["event_id"])
            if event.get("kind") not in {"strategy_registered", "strategy_claimed", "strategy_assisted"}:
                continue
            strategy = current.get("strategies", {}).get(event.get("strategy_id"), {})
            author = self.agent_names.get(self.state_api.author_key(event.get("author")))
            if (author and event.get("phase") == "formalizing"
                    and self.state_api.strategy_is_current(current, strategy)):
                self.worker_targets[author] = event.get("target", "")
        for name in self.agents:
            # Registering an alternative is not abandoning an owned strategy.
            # Paused participation also pins workers while a candidate is queued.
            unresolved = self.server.unresolved_formal_tasks(current, name)
            if unresolved and self.worker_targets.get(name) not in unresolved:
                strategy = self.participating_strategy(current, name)
                self.worker_targets[name] = strategy["target"] if strategy else unresolved[0]

    def request_stop(self, name: str, reason: str) -> None:
        """Request a stop for a running worker. Keep only one stop request for each worker."""
        running = self.tasks.get(name)
        if running is not None and not running.done() and name not in self.stopping:
            self.interrupted_workers.add(name)
            self.stopping[name] = asyncio.create_task(
                self.hooks._cancel(self.agents[name], running, self.interrupts[name], reason, self.paths.project_root),
                name=f"{self.pipeline}:stop:{name}",
            )

    def manifest_repairs(self, current: dict) -> list[dict]:
        """Select the repairs that apply to the current manifest."""
        return self.hooks._select_manifest_repairs(current, self.state_api.current_manifest_repairs(current),
            {(row["repair_id"], row["input_sha256"]) for row in self.manifest_attempts.values()})

    def reconcile_manifest_workers(self, current: dict) -> None:
        """Stop workers if a repair changes their input or requires their worktree."""
        repairs = self.manifest_repairs(current)
        for key in list(self.blocked_launches):
            if key.startswith("manifest:"):
                self.blocked_launches.pop(key)
        live = {(row["repair_id"], row["input_sha256"]) for row in repairs}
        for name, repair in self.manifest_attempts.items():
            if (repair["repair_id"], repair["input_sha256"]) not in live:
                self.request_stop(name, "manifest repair input changed; refresh current task evidence")
        for repair in repairs:
            if self.hooks._manifest_repair_pending_candidate(current, repair):
                continue  # Exact queued work gets its normal integration first.
            scope = self.hooks._manifest_repair_scope(current, repair)
            for name in list(self.tasks):
                if self.roles.get(name) != "formalizing" or self.active_target(name) not in scope:
                    continue
                owned = self.manifest_attempts.get(name, {})
                if (owned.get("repair_id"), owned.get("input_sha256")) != (
                        repair["repair_id"], repair["input_sha256"]):
                    self.request_stop(name, "focused manifest repair; preserving competing proof work")
            tried = {self.state_api.author_key(row["author"]) for row in repair.get("attempts", [])}
            if (repair.get("status") == "open" and set(self.agent_names) <= tried
                    and not any(row.get("status") == "started" for row in repair.get("attempts", []))):
                self.state_api.mark_manifest_repair_exhausted(self.paths.forum, repair["repair_id"])
                repair["status"] = "exhausted"
            if repair.get("status") == "exhausted":
                self.blocked_launches[f"manifest:{repair['task_id']}"] = "All configured authors attempted the current manifest repair."

    def launch_manifest_repair(self, current: dict, name: str, task_id: str) -> tuple[bool, dict | None]:
        """Check whether the worker can start the repair. Return the decision and the selected
        repair.
        """
        relevant = [row for row in self.manifest_repairs(current)
                    if task_id in self.hooks._manifest_repair_scope(current, row)]
        if not relevant:
            return True, None
        repair = relevant[0]
        if (repair["task_id"] != task_id or repair.get("status") != "open"
                or self.hooks._manifest_repair_pending_candidate(current, repair)
                or any(self.state_api.author_key(row["author"]) == self.state_api.author_key(name)
                       for row in repair.get("attempts", []))):
            return False, None
        scope = self.hooks._manifest_repair_scope(current, repair)
        if any(self.active_target(owner) in scope for owner in self.stopping):
            return False, None
        if any(self.roles.get(owner) == "formalizing" and not running.done() and self.active_target(owner) in scope
               for owner, running in self.tasks.items()):
            return False, None
        return True, repair

    def worktree_changes(self, name: str) -> tuple[str, str]:
        """Return the Git status and a hash of the status and the changes."""
        status = self.hooks._git(
            self.worktrees[name], "status", "--porcelain", "--untracked-files=all"
        ).stdout.strip()
        diff = self.hooks._git(self.worktrees[name], "diff", "HEAD", "--binary").stdout
        return status, hashlib.sha256((status + "\n" + diff).encode()).hexdigest()

    def forget_blocked_launches(self, name: str) -> None:
        """Remove the previous reasons that prevented this worker from starting."""
        for pair in list(self.blocked_launch_keys):
            if pair[0] == name:
                self.blocked_launch_keys.pop(pair)

    def launch(self, name: str, task_id: str, followup: str = "", *, context_note: str = "") -> None:
        """Prepare the worktree and start one worker for the selected task."""
        if self.integration is not None or name in self.stopping:
            return  # Worktree preparation takes merge.lock; never block this event loop on a review.
        if name in self.tasks:
            return
        current = self.state_api.load_state(self.paths.forum)
        formal_task = current["formal_tasks"].get(task_id)
        allowed, repair = self.launch_manifest_repair(current, name, task_id)
        if not allowed:
            return
        eligible = (self.state_api.repair_available_to(
            current, name, task_id, repair["repair_id"], repair["input_sha256"],
        ) if repair else self.state_api.task_available_to(current, name, task_id))
        if (not formal_task or not eligible
                or self.server.has_pending_formal_candidate(current, name)
                or self.state_api.source_issues_blocking_task(current, task_id)):
            return
        # Prospective/global accounting is not a command to stop proof search.
        # Focus repair work only after a current candidate actually failed it.
        repair_blockers = [row for row in self.server.verification_blockers(current, task_id)
                           if row.get("candidate_id") and row.get("prerequisite_id")]
        if self.pipeline != "solve":
            source_evidence_repair = ""
        if repair_blockers:
            if any(not running.done() and self.roles.get(owner) == "formalizing" and self.active_target(owner) == task_id
                   for owner, running in self.tasks.items()):
                return  # One focused repair, not another full proof swarm.
            if self.pipeline == "solve":
                followup = (
                    "SOURCE EVIDENCE REPAIR: retain existing proof work. Resolve these exact prerequisite "
                    "records, including those belonging to other completed tasks. Use refine_chunks and "
                    "read their requirements; adding unrelated outputs or resubmitting unchanged bytes "
                    "cannot fix a prerequisite record. If you cannot repair it, yield_task with the blocker.\n"
                    + self.hooks._blocker_recovery_context(repair_blockers) + followup
                )
            else:
                source_evidence_repair = (
                    "SOURCE EVIDENCE REPAIR: retain existing proof work. Resolve these exact prerequisite "
                    "records, including those belonging to other completed tasks. Use refine_chunks and "
                    "read their requirements; adding unrelated outputs or resubmitting unchanged bytes "
                    "cannot fix a prerequisite record. If you cannot repair it, yield_task with the blocker.\n"
                    + self.hooks._blocker_recovery_context(repair_blockers)
                )
        pair = (name, task_id)
        retry_key = self.hooks._formal_launch_retry_key(current, name, task_id, self.worker_targets.get(name, ""))
        if self.blocked_launch_keys.get(pair) == retry_key:
            return
        prepared = self.server.prepare_formal_worktree(
            name, previous_task=self.worker_targets.get(name, ""), next_task=task_id,
            expected_revision=current["formalization"]["revision"],
            **({"repair_id": repair["repair_id"], "repair_input_sha256": repair["input_sha256"]}
               if repair else {}),
        )
        if not prepared["ok"]:
            # Preparation can publish a checkpoint before reporting a block;
            # do not mistake its own bookkeeping for a fresh retry trigger.
            self.blocked_launch_keys[pair] = self.hooks._formal_launch_retry_key(
                self.state_api.load_state(self.paths.forum), name, task_id, self.worker_targets.get(name, ""),
            )
            self.blocked_launches[name] = prepared.get("error", prepared.get("reason", "worktree unavailable"))
            self.hooks._console.print(f"[yellow]preserving {name}'s worktree: {prepared.get('reason', '')}[/yellow]")
            return
        self.forget_blocked_launches(name)
        self.blocked_launches.pop(name, None)
        # Preparation may synchronize source while Forum events arrive. Capture
        # the actual attempt, not the mutable target inferred from later claims.
        current = self.state_api.load_state(self.paths.forum)
        allowed, refreshed_repair = self.launch_manifest_repair(current, name, task_id)
        if not allowed or any((repair or {}).get(key) != (refreshed_repair or {}).get(key)
                              for key in ("repair_id", "input_sha256")):
            return  # Preparation can race with a corrected submission or refinement.
        repair = refreshed_repair
        eligible = (self.state_api.repair_available_to(
            current, name, task_id, repair["repair_id"], repair["input_sha256"],
        ) if repair else self.state_api.task_available_to(current, name, task_id))
        if not eligible:
            return
        if repair:
            started = self.state_api.begin_manifest_repair_attempt(
                self.paths.forum, repair["repair_id"], name, input_sha256=repair["input_sha256"],
            )
            if started.get("status") != "started":
                return
            repair = started["repair"]
            self.manifest_attempts[name] = repair
        formal_task = current["formal_tasks"][task_id]
        self.worker_targets[name] = task_id
        self.worker_revisions[name] = (task_id, formal_task.get("revision", 0))
        self.worker_attempts[name] = self.state_api.snapshot_attempt(current, name, task_id)
        self.worker_attempts[name]["candidate_ids"] = list(current.get("formal_candidates", {}))
        self.interrupted_workers.discard(name)
        agent = self.agents[name]
        brief = self.hooks.forum_brief(self.paths, "formalizing", name, task_id=task_id)
        system = self.hooks._preamble(agent, self.roster, icrl_enabled=False)
        if brief:
            system += f"\n{self.hooks.PIPELINE.capitalize()} workspace brief (refresh with {self.pipeline}_brief):\n{brief}\n"
        system += self.base_prompt + "\n\n" + self.tools_prompt
        if self.context:
            system += "\n\n" + self.context
        strategy = self.participating_strategy(current, name, task_id)
        dirty, _ = self.worktree_changes(name)
        if self.pipeline != "solve":
            critic_feedback = self.state_api.critic_feedback_for_task(current, task_id)
            direct_critic_repair = bool(critic_feedback["direct"])
            critic_repair = self.hooks._critic_repair_prompt(self.paths, current, task_id, feedback=critic_feedback)
            # Checked prerequisite failures can belong to a different author's
            # candidate. Keep their mandatory repair instructions even when direct
            # semantic feedback suppresses the opportunistic followup prompt.
            recovery = "\n".join(part for part in (
                self.hooks._rejection_recovery_prompt(current, name, task_id), source_evidence_repair,
            ) if part)
            recovering = bool(recovery) or direct_critic_repair
        resume = ""
        if strategy:
            resume += (
                f"Resume your currently claimed strategy `{strategy['strategy_id']}`. Do not "
                "register or claim a replacement unless you explicitly abandon this strategy. "
            )
        if dirty:
            resume += (
                "Your worktree contains uncommitted or untracked files. Inspect the source diff "
                "and any new Lean files before new research; scratch notes alone are not a candidate. "
                "If the target is complete, call `finalize_formalization` immediately. "
            )
        if self.pipeline == "solve":
            if prepared.get("sync_warning"):
                resume += prepared["sync_warning"] + " "
            strategy_instruction = (
                "Continue the claimed strategy for this task. "
                if strategy else
                "Claim a suitable existing unclaimed strategy, or register one only when your approach "
                "is materially different. You may investigate or edit before registering, but claim a "
                "strategy before finalizing. "
            )
            recovery = self.hooks._rejection_recovery_prompt(current, name, task_id)
            if recovery and prepared.get("sync_warning"):
                recovery += prepared["sync_warning"] + " "
        else:
            # Recovery suppresses the old "resume/finalize immediately" nudges, not
            # the worker's ownership, preserved edits or synchronization warnings.
            work_context = [context_note] if context_note else []
            if recovering and strategy:
                work_context.append(
                    f"Your currently claimed strategy is `{strategy['strategy_id']}`. Preserve its work "
                    "and reassess the approach against the repair guidance. Explicitly abandon it before "
                    "claiming a replacement strategy."
                )
            if recovering and dirty:
                work_context.append(
                    "Your worktree contains uncommitted or untracked files. Inspect and preserve the source "
                    "diff and new Lean files before editing; scratch notes alone are not a candidate."
                )
            if prepared.get("sync_warning"):
                work_context.append(prepared["sync_warning"])
            strategy_instruction = (
                ("Reassess the claimed strategy against the repair guidance before continuing. "
                 if recovering else "Continue the claimed strategy for this task. ") if strategy else
                "Claim a suitable existing unclaimed strategy, or register one only when your approach "
                "is materially different. You may investigate or edit before registering, but claim a "
                "strategy before finalizing. "
            )
        if formal_task.get("representation", {}).get("status") == "adopted":
            representation_instruction = (
                "This task's Lean representation is already adopted. Work on its remaining "
                "proof/construction and unfinished prerequisites; do not resubmit the unchanged "
                "representation. Submit `stage='complete'` when the implementation and required "
                "proofs are ready. If the adopted encoding is incorrect, use `refine_chunks` with "
                "`reopen_representations` before revising it. If concretely blocked and ending "
                "the attempt, call `yield_task` with the precise blocker. An `already_adopted` "
                "response queues no candidate or review interrupt: continue useful proof work "
                "or yield, rather than submitting the same representation again. "
            )
        else:
            representation_instruction = (
                "Choose Lean representations as needed. Submit explicit outputs with "
                "`finalize_formalization`; stage='representation' shares checked statements/definitions "
                "before proofs, while stage='complete' implements the whole node "
                "(and can adopt its outputs directly). "
            )
        if self.pipeline == "solve":
            normal_task_prompt = (
                f"Your current formalization target is task `{task_id}`: "
                f"{formal_task.get('description', '')}. Current adopted outputs: "
                f"{formal_task.get('outputs', [])}. Its formalization source references are "
                f"{formal_task.get('source_components', [])}. Statement prerequisites are available; "
                "proof-only dependencies may still be unfinished. "
                "Refresh solve_brief. " + strategy_instruction +
                "Edit in your worktree using MCP tools while iterating: prefer compatible Axle tools "
                "when enabled over equivalent Lean LSP tools, and Lean LSP for local goals and diagnostics. "
                "Use direct shell checks only as a fallback or when compiled artifacts are needed. "
                "Unity will commit the "
                "exact source and perform the sole authoritative full build in main. Publish useful Lean/API findings "
                "as you work. The accepted PROOF.tex and original UNITY.md are read-only. "
                "Use report_source_issue for suspected paper defects. A corrected paper must go through "
                "propose_source_fix and independent solution review, or reopen_solving for further "
                "informal work. submit_source_repair records evidence, not permission to change the "
                "accepted mathematics. Use refine_chunks for graph/encoding revisions."
            )
            task_prompt = self.hooks._compose_formal_task_prompt(
                recovery=recovery, resume=resume, followup=followup, normal=normal_task_prompt,
                representation=representation_instruction, repair=repair,
            )
        else:
            normal_task_prompt = (
                f"Your current formalization target is task `{task_id}`: "
                f"{formal_task.get('description', '')}. Current adopted outputs: "
                f"{formal_task.get('outputs', [])}. Its formalization source references are "
                f"{formal_task.get('source_components', [])}. Statement prerequisites are available; "
                "proof-only dependencies may still be unfinished. "
                f"Refresh {self.pipeline}_brief. " + strategy_instruction +
                "Edit in your worktree using MCP tools while iterating: prefer compatible Axle tools "
                "when enabled over equivalent Lean LSP tools, and Lean LSP for local goals and diagnostics. "
                "Use direct shell checks only as a fallback or when compiled artifacts are needed. "
                "Unity will commit the "
                "exact source and perform the sole authoritative full build in main. Publish useful Lean/API findings "
                "as you work. Supplied documents are read-only. Use report_source_issue for source defects, "
                "and submit_source_repair with evidence when you can repair the issue directly. "
                f"Do not change the source or silently {'bump' if self.pipeline == 'bump' else 'formalize'} a different result. "
                "Use refine_chunks for explicit graph/interpretation revisions; use source repair for source defects."
            )
            if self.pipeline == "bump":
                if formal_task.get("migration"):
                    migration = formal_task["migration"]
                    representation_instruction = (
                        "Preserve the original declaration's meaning and existing trust dependencies. "
                        "Submit this task's repair with `finalize_formalization`, stage='complete'. "
                        "The controller records an integrated repair provisionally; whole-scope native "
                        "verification and independent review determine migration acceptance. "
                    )
                    normal_task_prompt = (
                        f"Repair declaration task `{task_id}`: {formal_task.get('description', '')}. "
                        f"Original identities: {migration.get('original_ids', [])}; "
                        f"source file: {migration.get('path')}; module: {migration.get('module')}. "
                        f"Current outputs: {formal_task.get('outputs', [])}. "
                        "Refresh bump_brief and bump_task for exact compiler diagnostics, original "
                        "obligations and declared prerequisites. " + strategy_instruction +
                        "Edit in your own worktree. Independent declarations in the same file can be "
                        "assigned to other workers; keep your patch scoped to this task and its explicit "
                        "refinement. Submit a repaired declaration even when unrelated declarations in "
                        "the file still fail. Unity serializes integration and checks each exact patch. "
                        "Use enabled Axle or Lean tools for local goals and diagnostics and direct shell "
                        "checks when compiled artifacts are needed. Publish useful compatibility findings. "
                        "Use refine_chunks for explicit dependency or correspondence changes; preserve "
                        "all original obligations. If concretely blocked and ending the attempt, call "
                        "yield_task with the exact blocker."
                    )
            task_prompt = self.hooks._compose_formal_task_prompt(
                recovery=recovery, resume=resume, followup=followup, normal=normal_task_prompt,
                representation=representation_instruction, repair=repair,
                critic_repair=critic_repair, direct_critic_repair=direct_critic_repair,
                work_context="\n".join(work_context),
            )
        checkpoint = prepared.get("checkpoint") or prepared.get("parked_checkpoint")
        if checkpoint:
            task_prompt += (
                f"\nPreserved work for task `{checkpoint['task_id']}` is checkpointed at "
                f"`{checkpoint['ref']}` ({checkpoint['commit_sha']}). Read artifact "
                f"`{checkpoint['manifest_artifact']}` before reusing its source or ignored files. "
                "Reuse only work relevant to the current task."
            )
        event = asyncio.Event()
        self.interrupts[name] = event
        self.roles[name] = "formalizing"
        self.tasks[name] = asyncio.create_task(
            self.hooks.spawn(
                agent, system, task_prompt, self.worktrees[name], self.mcp,
                subagents=self.subagents, interrupt_event=event,
                log_context={
                    "command": self.hooks.PIPELINE, "run_id": current.get("run_id"), "phase": "formalizing",
                    "task_id": task_id, "role": "bumpr" if self.pipeline == "bump" else "formalizer",
                },
                env_overrides=self.hooks._agent_runtime_env(self.paths, current, name, task_id=task_id),
                own_process_group=True,
                mcp_profile=self.pipeline,
            ),
            name=f"{self.hooks.PIPELINE}:formalizing:{name}:{task_id}",
        )
        self.activity["worker_launches"] += 1

    def launch_idle(self) -> None:
        """Assign available work to idle workers in the order that the pipeline specifies."""
        if self.integration is not None:
            return
        # An unrelated merge changes dispatch context, not the rejected
        # semantic input's retry budget. Refresh that context before scheduling
        # or concluding that the round has no runnable work.
        current = self.state_api.reconcile_rejected_representations(self.paths.forum)
        if current.get("phase") != "formalizing" or self.state_api.pending_replan(current):
            return
        self.refresh_worker_targets(current)
        self.reconcile_manifest_workers(current)
        repair_attempt_limit, source_repair_turn = self.hooks._repair_tools()
        # Review the newly adopted interface before its dependent proof work.
        # Use idle configured capacity and an independent author when available.
        for review in self.reviews.pending_representation_reviews(current):
            if review["input_sha256"] in {key for _, key in self.review_inputs.values()}:
                continue
            tried = self.reviews.attempted_reviewers(review)
            available = [name for name in self.agents if name not in self.tasks and name not in self.stopping
                         and self.state_api.author_key(name) not in tried
                         and not self.server.has_pending_formal_candidate(current, name)]
            available.sort(key=lambda name: self.state_api.author_key(name)
                           == self.state_api.author_key(review.get("representation_author")))
            if not available:
                continue
            name = available[0]
            self.review_inputs[name] = (review["task_id"], review["input_sha256"])
            self.roles[name] = "representation_review"
            self.interrupts[name] = asyncio.Event()
            self.tasks[name] = asyncio.create_task(self.reviews.representation_review_turn(
                self.agents[name], self.roster, self.paths, review["task_id"], interrupt_event=self.interrupts[name],
            ), name=f"{self.pipeline}:representation_review:{name}:{review['task_id']}")
            self.activity["review_launches"] += 1
        issues = self.state_api.ready_source_issues(current)
        assigned_issues = set(self.repair_issues.values())
        for name in self.agents:
            if name in self.tasks or name in self.stopping or self.server.has_pending_formal_candidate(current, name):
                continue
            issue = next((item for item in issues if item["issue_id"] not in assigned_issues
                          and name not in self.repair_exhausted.get(item["issue_id"], set())), None)
            if issue is None:
                continue
            issue_id = issue["issue_id"]
            assigned_issues.add(issue_id)
            self.repair_issues[name] = issue_id
            self.roles[name] = "source_repair"
            self.interrupts[name] = asyncio.Event()
            self.tasks[name] = asyncio.create_task(source_repair_turn(
                self.agents[name], self.roster, self.paths, issue_id, repair_attempt_limit(),
                interrupt_event=self.interrupts[name],
            ), name=f"{self.pipeline}:source_repair:{name}:{issue_id}")
            self.activity["source_repairs"] += 1
        # Repair work is a focused target, not another general proof assignment.
        # Trying it here lets a later eligible author take over after a yield;
        # central launch/worktree guards still preserve unresolved private work.
        for repair in self.manifest_repairs(current):
            if repair.get("status") != "open":
                continue
            # Resume the root's private proof work before moving a dependent's
            # checkpointed worktree back to its rejected prerequisite.
            owners = sorted(self.agents, key=lambda name: (
                self.worker_targets.get(name) != repair["task_id"],
                self.participating_strategy(current, name, repair["task_id"]) is None,
            ))
            for name in owners:
                if name in self.tasks or name in self.stopping:
                    continue
                self.launch(name, repair["task_id"])
                if name in self.tasks:
                    break
        ready = self.state_api.ready_formal_tasks(current)
        if not ready:
            return
        idle = [name for name in self.agents if name not in self.tasks and name not in self.stopping]
        ready_ids = {formal_task["task_id"] for formal_task in ready}
        unassigned = []
        for name in idle:
            if self.server.has_pending_formal_candidate(current, name):
                continue
            previous = self.worker_targets.get(name, "")
            successors = current.get("retired_tasks", {}).get(previous, {}).get("replaced_by", [])
            successor = next((key for key in successors if key in ready_ids), None)
            if successor:
                if self.pipeline == "solve":
                    self.launch(name, successor, "Your prior informal node was replaced. Read solve_task "
                           "for this successor and its lineage. Your worktree was preserved; reuse relevant "
                           "work, then claim a strategy for this node before finalizing.")
                else:
                    self.launch(name, successor, context_note=f"Your prior informal node was replaced. Read {self.pipeline}_task "
                           "for this successor and its lineage. Your worktree was preserved; reuse relevant "
                           "work, then claim a strategy for this node before finalizing.")
                continue
            # Unregistered edits are work too. Keep their target rather than
            # assigning the worker to a different ready task and resetting it.
            if current["formal_tasks"].get(previous, {}).get("status") == "pending":
                if previous in ready_ids and self.state_api.task_available_to(current, name, previous):
                    self.launch(name, previous)
                    continue
                if not self.server.unresolved_formal_tasks(current, name):
                    prerequisites = self.server.ready_statement_prerequisites(current, previous)
                    if self.state_api.has_yielded(current, name, previous):
                        # The worker may help its declared proof prerequisites,
                        # even though their statements were already available.
                        dependencies = current["formal_tasks"][previous].get("dependencies", [])
                        prerequisites = sorted(ready, key=lambda task: task["task_id"] not in dependencies)
                    active = [self.active_target(owner) for owner, running in self.tasks.items()
                              if not running.done() and self.roles.get(owner) == "formalizing"]
                    for _, prerequisite in self.hooks._formal_task_assignments(
                        prerequisites, [name], active,
                        available_to=lambda owner, target: self.state_api.task_available_to(current, owner, target),
                    ):
                        # prepare_formal_worktree rechecks under locks and permits
                        # this move only with no private edits/commits to discard.
                        self.launch(name, prerequisite)
                continue
            strategy = self.participating_strategy(current, name)
            if strategy and strategy.get("target") in ready_ids:
                if not previous:
                    # Existing claims/assistance on runtime entry are resumes,
                    # not a request to abandon unresolved work for a new task.
                    self.worker_targets[name] = strategy["target"]
                self.launch(name, strategy["target"])
                continue
            if self.server.unresolved_formal_tasks(current, name):
                continue  # Includes assistants paused for somebody else's candidate.
            unassigned.append(name)
        active_targets = [
            self.active_target(name)
            for name, running in self.tasks.items()
            if not running.done() and self.roles.get(name) == "formalizing"
        ]
        for name, task_id in self.hooks._formal_task_assignments(
            ready, unassigned, active_targets,
            available_to=lambda owner, target: self.state_api.task_available_to(current, owner, target),
        ):
            self.launch(name, task_id)

    def candidate_workers(self, candidate: dict) -> list[str]:
        """List the active workers that match the task or the author of the candidate."""
        return [
            name for name, running in self.tasks.items()
            if not running.done() and self.roles.get(name) == "formalizing" and (
                self.active_target(name) == candidate["task_id"]
                or self.state_api.author_key(name) == self.state_api.author_key(candidate["author"])
            )
        ]

    def retire_completed_task(self, task_id: str) -> None:
        """Stop workers for the completed task. Keep their worktrees for reassignment."""
        for name, running in list(self.tasks.items()):
            current = self.state_api.load_state(self.paths.forum)
            self.refresh_worker_targets(current)
            if self.worker_targets.get(name) != task_id:
                continue
            if self.server.unresolved_formal_tasks(current, name):
                continue
            if self.roles.get(name) == "formalizing":
                self.request_stop(name, f"formal task {task_id} completed")

    def _stop_obsolete_workers(self, state: dict) -> None:
        """Stop workers if the task, review input or phase has changed."""
        for name in list(self.tasks):
            if self.roles.get(name) == "representation_review":
                target, input_sha256 = self.review_inputs[name]
                latest = self.reviews.representation_review_input(state, target)
                if not latest or latest["input_sha256"] != input_sha256:
                    self.request_stop(name, f"representation review input for {target} changed")
                continue
            if self.roles.get(name) != "formalizing":
                continue
            target, revision = self.worker_revisions.get(name, ("", 0))
            latest = state.get("formal_tasks", {}).get(target)
            if target and (latest is None or latest.get("revision", 0) != revision):
                self.request_stop(name, f"informal task {target} was refined; refresh its current interpretation")
        replan = self.state_api.pending_replan(state)
        if replan or state.get("phase") != "formalizing":
            if self.integration_cancel is not None:
                self.integration_cancel.set()
            for name in list(self.tasks):
                self.request_stop(name, "formalization replanning" if replan else "formalization phase changed")

        # Check the stop results without a wait for other workers.
        for name, stopper in list(self.stopping.items()):
            if stopper.done():
                stopper.result()
                self.stopping.pop(name)
                self.forget_blocked_launches(name)
                if name in self.tasks and not self.tasks[name].done():
                    raise ValueError(f"Worker {name} did not stop; source and pending candidates were preserved")

    def finish_worker(self, name: str, result, ended_normally: bool) -> None:
        """Record the worker result and release its assignment for the next check."""
        self.tasks.pop(name, None)
        # A worker can change files in its worktree before it stops.
        # Check the launch conditions again after this change.
        self.forget_blocked_launches(name)
        self.interrupts.pop(name, None)
        role = self.roles.pop(name, "")
        self.review_inputs.pop(name, None)
        attempt = self.worker_attempts.pop(name, None)
        interrupted = name in self.interrupted_workers
        self.interrupted_workers.discard(name)
        repair = self.manifest_attempts.pop(name, None)
        if repair:
            self.state_api.finish_manifest_repair_attempt(
                self.paths.forum, repair["repair_id"], name,
                "interrupted" if interrupted else "yielded" if ended_normally else "failed",
            )
        if role == "formalizing" and ended_normally and not interrupted and attempt:
            current = self.state_api.load_state(self.paths.forum)
            submitted = any(
                key not in attempt["candidate_ids"]
                and candidate.get("task_id") == attempt["task_id"]
                and self.state_api.author_key(candidate.get("author")) == self.state_api.author_key(name)
                for key, candidate in current.get("formal_candidates", {}).items()
            )
            if not submitted and not self.server.has_pending_formal_candidate(current, name):
                self.state_api.record_worker_yield(
                    self.paths.forum, name, attempt["task_id"],
                    "Worker ended without submitting a candidate or requesting further work.",
                    snapshot=attempt,
                )
        if role == "source_repair":
            issue_id = self.repair_issues.pop(name, "")
            if isinstance(result, dict) and result.get("status") == "exhausted":
                self.repair_exhausted.setdefault(issue_id, set()).add(name)
                if self.repair_exhausted[issue_id] == set(self.agents):
                    self.state_api.mark_source_issue_unresolved(
                        self.paths.forum, issue_id,
                        "Every configured agent exhausted its source-repair attempts",
                    )

    def _stop_candidate_workers(self) -> None:
        """Stop workers for all current submissions while one candidate uses the main branch."""
        state = self.state_api.load_state(self.paths.forum)
        self.refresh_worker_targets(state)
        for candidate in state.get("formal_candidates", {}).values():
            if (candidate.get("status") in {"submitted", "merging"}
                    and self.state_api.candidate_is_current(state, candidate)):
                for name in self.candidate_workers(candidate):
                    self.request_stop(
                        name, f"formal candidate {candidate['candidate_id']} submitted for {candidate['task_id']}",
                    )

    def _finish_integration(self, retire_siblings) -> None:
        """Read the result of the last integration. Stop work on completed tasks."""
        if self.integration is not None and self.integration.done():
            result = self.integration.result()
            finished = self.integration_candidate
            self.integration = None
            self.integration_candidate = {}
            self.integration_cancel = None
            if result.get("ok"):
                self.retire_completed_task(finished["task_id"])
                if retire_siblings is not None:
                    retire_siblings(finished)
            elif not result.get("deferred"):
                if self.pipeline == "solve":
                    latest = self.state_api.load_state(self.paths.forum)
                    if latest.get("phase") == "formalizing":
                        self.hooks.require_source_matches(self.paths, latest)
                else:
                    self.hooks.require_source_matches(self.paths, self.state_api.load_state(self.paths.forum))
                self.hooks._console.print(
                    f"[red]candidate {finished['candidate_id']} failed: {result.get('error', '')}[/red]"
                )

    def _begin_replan(self, state: dict, replan: dict) -> dict:
        """Save the affected worktrees before the controller changes the plan."""
        assignments = {
            name: {"task_id": task_id,
                   "task_revision": state.get("formal_tasks", {}).get(task_id, {}).get("revision"),
                   "worktree": str(self.worktrees[name])}
            for name, task_id in self.worker_targets.items() if task_id
        }
        roots = replan.get("task_ids")
        affected = self.hooks._affected_tasks(state, roots)
        assignments = self.hooks.checkpoint_replan_worktrees(self.paths, assignments, affected)
        with self.hooks._merge_lock(self.paths.project_root):
            return self.state_api.begin_replan(
                self.paths.forum, replan["request_id"], assignments=assignments,
            )

    def _start_integration(self, state: dict) -> None:
        """Start the oldest available submission after its workers stop."""
        candidates = sorted(
            (item for item in state.get("formal_candidates", {}).values()
             if item.get("status") == "submitted"
             and self.state_api.candidate_is_current(state, item)),
            key=lambda item: item.get("created_at", 0),
        )
        for candidate in candidates:
            if self.candidate_workers(candidate):
                continue
            # Wait until the worker and its jobs have stopped.
            if any(self.active_target(name) == candidate["task_id"]
                   or self.state_api.author_key(name) == self.state_api.author_key(candidate["author"])
                   for name in self.stopping):
                continue
            started = self.state_api.begin_formal_merge(self.paths.forum, candidate["candidate_id"])
            if started.get("idempotent") or started.get("conflict"):
                continue
            self.integration_candidate = started["candidate"]
            self.integration_cancel = Event()
            self.hooks._console.print(
                f"[cyan]mechanically reviewing {candidate['candidate_id']} for {candidate['task_id']}[/cyan]"
            )
            self.integration = asyncio.create_task(asyncio.to_thread(
                self.hooks._integrate_and_record, self.paths, self.integration_candidate,
                state["formal_tasks"][candidate["task_id"]], self.integration_cancel,
            ), name=f"{self.pipeline}:integration:{candidate['candidate_id']}")
            self.activity["integrations"] += 1
            break

    def _resume_workers(self) -> None:
        """Ask workers to check private changes before they start new work."""
        # Do not wait for the merge lock during these checks.
        for name in self.agents:
            if name in self.tasks or name in self.stopping:
                continue
            current = self.state_api.load_state(self.paths.forum)
            task_id = self.worker_targets.get(name, "")
            if (not self.state_api.task_available_to(current, name, task_id)
                    or self.server.has_pending_formal_candidate(current, name)):
                continue
            dirty, source_digest = self.worktree_changes(name)
            strategy = self.participating_strategy(current, name, task_id)
            nudge_key = (name, task_id, source_digest)
            if dirty and strategy and nudge_key not in self.submission_nudges:
                self.submission_nudges.add(nudge_key)
                self.launch(
                    name, task_id,
                    "Submission check only: inspect the existing worktree diff before new research. "
                    "Finalize a completed target, or publish a precise blocker and continue the "
                    "claimed strategy. Do not register a replacement or repeat unchanged searches.",
                )
        self.launch_idle()

    async def _shutdown(self, jobs, cleanup_error_type) -> None:
        """Stop the workers. Wait for rollback before you release any worktree."""
        for name in list(self.tasks):
            self.request_stop(name, "formalization runtime ending")
        # The thread can still change the main branch if you cancel only the asyncio task.
        # Send a stop signal to the subprocess and wait for the rollback.
        interrupted_during_drain = False
        if self.integration is not None:
            if self.integration_cancel is not None:
                self.integration_cancel.set()
            while not self.integration.done():
                try:
                    await asyncio.shield(self.integration)
                except asyncio.CancelledError:
                    interrupted_during_drain = True
                except Exception:
                    break  # Report the error below and continue with worker cleanup.
            try:
                self.integration.result()
            except Exception as exc:
                self.hooks._console.print(f"[red]integration ended with an error; worktrees preserved: {exc!r}[/red]")
        if cleanup_error_type is None:
            cleanup_error = None
            if self.stopping:
                await asyncio.gather(*self.stopping.values(), return_exceptions=True)
        else:
            cleanup_results = []
            if self.stopping:
                cleanup_results = await asyncio.gather(*self.stopping.values(), return_exceptions=True)
            cleanup_results.extend(running.exception() for running in self.tasks.values()
                                   if running.done() and not running.cancelled())
            cleanup_error = next((error for error in cleanup_results
                                  if isinstance(error, cleanup_error_type)), None)
        for name, repair in self.manifest_attempts.items():
            self.state_api.finish_manifest_repair_attempt(self.paths.forum, repair["repair_id"], name, "interrupted")
        await asyncio.to_thread(jobs.terminate, self.paths.project_root)
        final_state = self.state_api.load_state(self.paths.forum)
        for agent in self.roster.agents:
            running = self.tasks.get(agent.name)
            if running is not None and not running.done():
                self.hooks._console.print(f"[red]worker {agent.name} has not stopped; preserving its worktree[/red]")
                continue
            if (cleanup_error is not None
                    or not self.state_api.all_formal_tasks_complete(final_state)
                    or final_state.get("phase") == "chunking"
                    or self.state_api.pending_replan(final_state)
                    or self.state_api.open_source_issues(final_state)):
                continue
            self.state_api.release_author_claims(
                self.paths.forum, agent.name, "formalization runtime ended",
            )
            tree = self.worktrees.get(agent.name)
            if tree is not None:
                self.hooks.worktree.cleanup_worktree(agent.name, tree, self.paths.project_root)
        if cleanup_error is not None:
            raise cleanup_error
        if interrupted_during_drain:
            raise asyncio.CancelledError

    async def run_round(self, collect_finished, jobs, *, retire_siblings=None, cleanup_error_type=None) -> dict:
        """Check Forum events until the round ends or the controller requests a stop."""
        try:
            self.launch_idle()
            while not self.hooks.stop_requested(self.paths.project_root):
                await asyncio.sleep(0.1)
                state = self.state_api.load_state(self.paths.forum)
                self.refresh_worker_targets(state)
                if self.pipeline != "solve":
                    self.hooks.require_source_matches(self.paths, state)
                if state.get("phase") == "formalizing":
                    if self.pipeline == "solve":
                        self.hooks.require_source_matches(self.paths, state)
                    self.reconcile_manifest_workers(state)
                self._stop_obsolete_workers(state)
                collect_finished()
                self._stop_candidate_workers()
                self._finish_integration(retire_siblings)

                state = self.state_api.load_state(self.paths.forum)
                replan = self.state_api.pending_replan(state)
                if replan:
                    if self.integration is None and not self.tasks and not self.stopping:
                        return self._begin_replan(state, replan)
                    continue
                if state.get("phase") != "formalizing":
                    if self.integration is None and not self.tasks and not self.stopping:
                        return state
                    continue

                if self.integration is None:
                    self._start_integration(state)
                if self.integration is None:
                    self._resume_workers()

                state = self.state_api.load_state(self.paths.forum)
                if (self.integration is None and not self.tasks and not self.stopping
                        and self.state_api.all_formal_tasks_complete(state)):
                    if self.state_api.open_source_issues(state):
                        if self.pipeline == "solve":
                            raise ValueError(
                                "Formal declarations are complete, but source issues remain unresolved; "
                                "critic acceptance requires issue resolution or a reviewed paper correction"
                            )
                        else:
                            raise ValueError(
                                "Formal declarations are complete, but source issues remain unresolved; "
                                "critic acceptance is blocked until a repair is adopted"
                            )
                    return self.state_api.record_round_end(
                        self.paths.forum, blocked_launches=self.blocked_launches, activity=self.activity,
                    )
                if (self.integration is None and not self.tasks and not self.stopping
                        and not self.server.has_pending_formal_candidate(state)):
                    self.state_api.record_round_end(
                        self.paths.forum, blocked_launches=self.blocked_launches, activity=self.activity,
                    )
                    return self.state_api.load_state(self.paths.forum)
            return self.state_api.load_state(self.paths.forum)
        finally:
            await self._shutdown(jobs, cleanup_error_type)
