"""Dot delegation, review learning, obligation patrol, and lightweight event watcher."""

from __future__ import annotations

import shutil
from abc import ABC, abstractmethod
from typing import Any, Literal, Optional

from claude_hub.services.dot.events_gateway import triggers_wake
from claude_hub.services.dot.runtime.common import (
    _ATTENTION_REPORT_STATES,
    _QUESTION_REPORT_STATES,
    _TERMINAL_TASK_STATES,
    BRIEF_TEMPLATE,
    REVIEW_CAUSES,
    REVIEW_VERDICTS,
    STATS_WINDOW,
    Card,
    DelegateNotStarted,
    DotStore,
    LessonNotFound,
    _build_delegate_receipt,
    _checklist,
    _clip_text,
    _continue_report,
    _ended_at,
    _final_review_report,
    _first_line,
    _hub_report,
    _parse_time,
    _report_state,
    _report_summary_text,
    _reviewed_worker_return,
    _worker_report,
    _worker_return,
    asyncio,
    format_task_brief,
    lesson_score,
    lint_brief,
    logger,
    now_iso,
    same_rule,
    session_rules,
    time,
)
from claude_hub.services.dot.runtime.session import DotSessionService


async def _resolve_default_delegate_target(
    *,
    readonly: bool = False,
    remote: bool = False,
    maso_env: Optional[dict[str, str]] = None,
) -> tuple[str, Optional[str], Optional[str]]:
    """Resolve default worker (agent_type, model, effort) via two-tier priority routing, fallback ('codex', None, None)."""
    from claude_hub.models import AgentType
    from claude_hub.services.cross_review_settings import read_subagent_settings
    from claude_hub.services.cross_reviewer import (
        CrossReviewCandidate,
        is_candidate_below_reserve,
        is_candidate_ineligible,
        read_cached_quota_map,
        resolve_priority_target,
    )

    try:
        settings = await asyncio.to_thread(read_subagent_settings)
        quotas = await read_cached_quota_map()
    except Exception:
        logger.debug(
            "Priority routing unavailable for dot delegate; falling back to codex", exc_info=True
        )
        return "codex", None, None

    has_configured_tier = bool(settings.lightweight_candidates or settings.preferred_candidates)
    codex_below_reserve = is_candidate_below_reserve(
        CrossReviewCandidate("codex"),
        quotas,
        settings.quota_reserve_percent,
    )
    if has_configured_tier or codex_below_reserve:
        tier: Literal["primary", "lightweight"] = "lightweight" if readonly else "primary"
        allowed = (
            {AgentType.CLAUDE, AgentType.CODEX, AgentType.CURSOR}
            if remote
            else {
                AgentType.CLAUDE,
                AgentType.CODEX,
                AgentType.CURSOR,
                AgentType.MASO,
                AgentType.ANTIGRAVITY,
            }
        )
        resolved = await resolve_priority_target(
            tier,
            maso_env=maso_env,
            quota_by_provider=quotas,
            allowed_agent_types=allowed,
        )
        if resolved is not None:
            agent_type, resolved_model, resolved_effort, _env = resolved
            return agent_type.value, resolved_model, resolved_effort
        if is_candidate_ineligible(CrossReviewCandidate("codex"), quotas):
            raise ValueError(
                "No eligible automatic provider available (all configured/installed providers are over quota or unconfigured)."
            )
    return "codex", None, None


def collect_pending_obligations(
    store: DotStore,
    wm: Any = None,
) -> dict[str, Any]:
    """Scan live WorkspaceManager tasks and active Focus items needing user action.

    Zero shadow tables: reads live ``workspace_manager.tasks`` and ``store.list_focus()``.
    """
    from claude_hub.models.schemas import TaskPhase, WorkspaceTaskRecipe
    from claude_hub.services import workspace_manager as default_wm

    manager = wm or default_wm
    awaiting_acceptance: list[dict[str, Any]] = []
    needs_input: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    live_tasks = list(getattr(manager, "tasks", {}).values())
    lifecycles = (
        manager.task_lifecycles(live_tasks)
        if live_tasks and hasattr(manager, "task_lifecycles")
        else {}
    )
    work_by_id = (
        {item.get("task_id"): item for item in store.list_work(include_closed=True)}
        if store.home.exists()
        else {}
    )

    for task in live_tasks:
        if getattr(task, "system_internal", False):
            continue
        status_val = getattr(
            getattr(task, "status", None), "value", str(getattr(task, "status", ""))
        )
        if status_val in ("done", "archived"):
            continue
        work_item = work_by_id.get(task.id)
        if work_item and work_item.get("stopped"):
            continue
        lifecycle = lifecycles.get(task.id)
        reason = getattr(lifecycle, "reason", "") if lifecycle else ""
        phase = getattr(lifecycle, "phase", None) if lifecycle else None
        is_failed_state = reason in ("failed", "liveness_attention") or status_val == "failed"
        if work_item and work_item.get("closed") and not is_failed_state:
            continue
        if is_failed_state and work_item and not work_item.get("review_due"):
            # Skip failed tasks Dot/user already explicitly reviewed in the current run
            rev = work_item.get("review")
            if isinstance(rev, dict) and rev.get("verdict") in ("ok", "skip"):
                rev_at = _parse_time(rev.get("at"))
                fail_at = _parse_time(getattr(task, "failed_at", None)) or _parse_time(
                    getattr(task, "started_at", None)
                )
                if rev_at is not None and (fail_at is None or rev_at >= fail_at):
                    continue
        is_readonly = bool(getattr(task, "readonly", False)) or (
            getattr(task, "recipe", None) == WorkspaceTaskRecipe.TRIAGE_DIAGNOSE
        )
        entry = {
            "task_id": task.id,
            "workspace_id": getattr(task, "workspace_id", ""),
            "title": getattr(task, "title", task.id),
            "status": status_val,
            "reason": reason,
        }
        if reason in ("awaiting_acceptance", "review_skipped"):
            if not is_readonly:
                awaiting_acceptance.append(entry)
        elif (
            reason in ("worker_needs_input", "reviewer_needs_input", "review_failed_not_resumed")
            or phase == TaskPhase.NEEDS_USER
        ):
            needs_input.append(entry)
        elif reason in ("failed", "liveness_attention") or status_val == "failed":
            failed.append(entry)

    focus_waiting_on_user: list[dict[str, Any]] = []
    if store.home.exists():
        for item in store.list_focus():
            if item.get("waiting_on") == "user" and int(item.get("remind_count") or 0) < 2:
                focus_waiting_on_user.append(
                    {
                        "id": item.get("id"),
                        "title": item.get("title"),
                        "priority": item.get("priority", 3),
                        "remind_count": int(item.get("remind_count") or 0),
                        "steps": item.get("steps") or [],
                    }
                )

    total = len(awaiting_acceptance) + len(needs_input) + len(failed) + len(focus_waiting_on_user)
    return {
        "total": total,
        "awaiting_acceptance": awaiting_acceptance,
        "needs_input": needs_input,
        "failed": failed,
        "focus_waiting_on_user": focus_waiting_on_user,
    }


class DotWorkService(DotSessionService, ABC):
    async def receive_hub_notice(
        self,
        task_id: str,
        kind: str = "task_attention",
        text: str = "",
        key: str = "",
    ) -> bool:
        """Take a Hub lifecycle notice into Dot's unified HubEventStream and mark wake pending."""
        if not self.is_set_up():
            return False
        from ... import workspace_manager

        task = getattr(workspace_manager, "tasks", {}).get(task_id)
        item = self.store.get_work(task_id)
        card_id: Optional[str] = None
        already_announced = False
        pending_work_sync: dict[str, Any] = {}
        if task is not None:
            status_val = getattr(task.status, "value", str(task.status))
            reports = self._reports(getattr(task, "workspace_id", ""), task_id)
            report = reports[-1] if reports else None
            report_id = getattr(report, "id", None)
            ended = _ended_at(task)
            final_rev = _final_review_report(task, reports)
            if kind == "task_review_passed" and final_rev is not None:
                worker_rep = _reviewed_worker_return(task, reports)
            else:
                worker_rep = next((old for old in reversed(reports) if _worker_return(old)), None)
                if worker_rep is None:
                    worker_rep = next(
                        (old for old in reversed(reports) if _worker_report(old)), None
                    )
            result_id = getattr(worker_rep, "id", None)
            failure = (
                str(getattr(task, "failure_reason", None) or "") if status_val == "failed" else ""
            )

            # Check if _sync_tracked_item already announced this exact transition before notice settled
            if item is not None:
                if kind == "task_review_passed" and item.get("announced_review_cycle") == getattr(
                    task, "review_cycle", 0
                ):
                    already_announced = True
                elif (
                    kind in ("task_failed", "task_ready", "task_done")
                    and item.get("status") == status_val
                    and item.get("announced_status") == status_val
                    and item.get("last_report_id") == report_id
                    and (not ended or item.get("ended_at") == ended)
                ):
                    already_announced = True
                elif (
                    kind == "task_needs_input"
                    and report_id is not None
                    and item.get("announced_question_report_id") == report_id
                    and item.get("status") == status_val
                ):
                    already_announced = True

            if kind in ("task_review_passed", "task_ready", "task_done", "task_failed"):
                work_dict = item or {
                    "task_id": task_id,
                    "workspace_id": getattr(task, "workspace_id", ""),
                    "title": getattr(task, "title", task_id),
                    "watched": True,
                }
                if not already_announced:
                    card = self._result_card(
                        work_dict,
                        status_val,
                        worker_rep,
                        failure,
                        final_review=final_rev if kind == "task_review_passed" else None,
                    )
                    card_id = card.id
                else:
                    card_id = (
                        str(item.get("result_card") or "") or None if item is not None else None
                    )
                if item is not None:
                    pending_work_sync = {
                        "status": status_val,
                        "announced_status": status_val,
                        "announced_report_id": result_id,
                    }
                    if not item.get("watched"):
                        pending_work_sync["review_due"] = True
                    if card_id:
                        pending_work_sync["result_card"] = card_id
                    if report_id:
                        pending_work_sync["last_report_id"] = report_id
                    if kind == "task_review_passed":
                        pending_work_sync["announced_review_cycle"] = getattr(
                            task, "review_cycle", 1
                        )
                    if status_val in _TERMINAL_TASK_STATES:
                        pending_work_sync["closed"] = True
                        if ended:
                            pending_work_sync["ended_at"] = ended
            elif kind == "task_needs_input" and item is not None:
                pending_work_sync = {"status": status_val}
                if report_id:
                    pending_work_sync["last_report_id"] = report_id
                    pending_work_sync["announced_question_report_id"] = report_id
                if not item.get("first_verdict"):
                    pending_work_sync["asked"] = True

        if not already_announced:
            extra: dict[str, Any] = {"task_id": task_id, "key": key or f"{kind}:{task_id}"}
            if card_id:
                extra["card_id"] = card_id
            self.store.add_inbox(kind, text, **extra)
            if item is not None and pending_work_sync:
                self.store.upsert_work(task_id, **pending_work_sync)
            self._wake_pending = True
            await asyncio.to_thread(self.store.commit, f"dot: hub notice for {task_id}")
        elif item is not None and pending_work_sync:
            self.store.upsert_work(task_id, **pending_work_sync)
        return True

    @abstractmethod
    async def wake(self) -> bool:
        """Wake the Dot chat after tracked work changes."""
        ...

    async def patrol_obligations(self, *, advance_reminders: bool = False) -> dict[str, Any]:
        """Run a zero-shadow-table obligation scan and optionally increment Focus remind_count."""
        from ... import workspace_manager

        result = collect_pending_obligations(self.store, workspace_manager)
        if advance_reminders and result["focus_waiting_on_user"]:
            for item in result["focus_waiting_on_user"]:
                fid = item.get("id")
                if isinstance(fid, str) and fid:
                    self.store.update_focus(
                        fid,
                        remind_count=int(item.get("remind_count") or 0) + 1,
                    )
        if advance_reminders and result["total"] > 0 and self.store.home.exists():
            stamp = self._utc_now().strftime("%Y-%m-%d")
            parts: list[str] = []
            if result["awaiting_acceptance"]:
                parts.append(f"{len(result['awaiting_acceptance'])} awaiting acceptance")
            if result["needs_input"]:
                parts.append(f"{len(result['needs_input'])} needing user input")
            if result["failed"]:
                parts.append(f"{len(result['failed'])} failed/stalled")
            if result["focus_waiting_on_user"]:
                parts.append(
                    f"{len(result['focus_waiting_on_user'])} Focus item(s) waiting on user"
                )
            summary = "Pending obligations: " + ", ".join(parts)
            self.store.add_inbox(
                "system.morning_patrol",
                summary,
                key=f"system.morning_patrol:{stamp}",
                topic="system.morning_patrol",
            )
        return result

    async def delegate(
        self,
        *,
        workspace_id: str,
        title: str,
        goal: str,
        done_when: list[str],
        output: str = "",
        context: str = "",
        out_of_scope: str = "",
        constraints: str = "",
        agent_type: Optional[str] = None,
        task_mode: Optional[str] = None,
        model: Optional[str] = None,
        env_preset: Optional[str] = None,
        recipe: Optional[str] = None,
        demand_id: Optional[str] = None,
        ephemeral: Optional[bool] = None,
        start: bool = True,
        request_key: Optional[str] = None,
        stall_hours: Optional[float] = None,
        session_id: Optional[str] = None,
        confirm: bool = False,
        readonly: bool = False,
        why: str = "",
        actor_key: str = "",
    ) -> dict[str, Any]:
        """Check the brief, then register (and start) one Hub Task and track it."""
        from ....models.schemas import (
            AgentType,
            EnsureWorkspaceAgentRequest,
            ExecutionTarget,
            GoalPacket,
            GoalPacketStatus,
            SessionKind,
            StartTaskRequest,
            TaskSourceReference,
            WorkspaceSessionRole,
            WorkspaceTaskCreate,
            WorkspaceTaskMode,
            WorkspaceTaskRecipe,
        )
        from ... import workspace_manager
        from ...agent_stream.providers.spec import get_spec
        from ...maso_discovery import discover_maso_service
        from ...work_pipeline import (
            _resolve_canonical_git_repo_root,
            read_infowall_demand_summary,
        )
        from ...workspace_manager._task_execution import TaskExecutionConflict

        checks = [" ".join(item.split()) for item in done_when if item.strip()]
        if not title.strip() or not goal.strip() or not checks:
            raise ValueError("title, goal and done_when are required")

        effective_readonly = bool(readonly) or recipe == "triage_diagnose"
        caller_agent_type = (
            agent_type.strip() if isinstance(agent_type, str) and agent_type.strip() else None
        )
        caller_model = model
        cleaned_demand_id = (
            demand_id.strip() if isinstance(demand_id, str) and demand_id.strip() else None
        )
        caller_context = context.strip()
        effective_why = " ".join(why.split())[:500]
        if effective_readonly:
            if not task_mode:
                task_mode = WorkspaceTaskMode.SUBAGENT.value
            if not recipe:
                recipe = WorkspaceTaskRecipe.TRIAGE_DIAGNOSE.value

        import contextlib
        import hashlib
        import inspect

        actor_key_hash = hashlib.sha256((actor_key or "").encode("utf-8")).hexdigest()
        req_locks: dict[tuple[str, str, str], asyncio.Lock] | None = getattr(
            self, "_delegate_request_locks", None
        )
        if req_locks is None:
            req_locks = {}
            setattr(self, "_delegate_request_locks", req_locks)
        req_lock_cm: Any = (
            req_locks.setdefault((workspace_id, actor_key_hash, request_key), asyncio.Lock())
            if request_key
            else contextlib.nullcontext()
        )
        async with req_lock_cm:
            self.store.ensure()
            work_items = self.store.list_work(include_closed=True) if request_key else []
            existing_work = next(
                (
                    item
                    for item in work_items
                    if item.get("request_key") == request_key
                    and item.get("workspace_id") == workspace_id
                    and item.get("actor_key_hash") == actor_key_hash
                ),
                None,
            )
            if existing_work is None and request_key:
                for item in work_items:
                    if (
                        item.get("request_key") == request_key
                        and item.get("workspace_id") == workspace_id
                        and item.get("actor_key_hash") is None
                    ):
                        linked_task = getattr(workspace_manager, "tasks", {}).get(
                            str(item.get("task_id") or "")
                        )
                        if (
                            linked_task is not None
                            and getattr(linked_task, "creation_actor_key", None) == actor_key
                        ):
                            existing_work = item
                            break
            replay = existing_work is not None
            replay_task = (
                getattr(workspace_manager, "tasks", {}).get(str(existing_work.get("task_id") or ""))
                if replay and existing_work is not None
                else None
            )

            ws_obj = getattr(workspace_manager, "workspaces", {}).get(workspace_id)
            target_is_local = (
                ws_obj is None or getattr(ws_obj, "target", None) == ExecutionTarget.LOCAL
            )
            effort: Optional[str] = None
            if caller_agent_type:
                resolved_agent = caller_agent_type
            elif session_id or caller_model:
                resolved_agent = "codex"
            elif replay_task is not None:
                resolved_agent = getattr(
                    replay_task.agent_type, "value", str(replay_task.agent_type)
                )
                if not model and getattr(replay_task, "model", None):
                    model = replay_task.model
                if getattr(replay_task, "effort", None):
                    effort = replay_task.effort
            else:
                target_kwargs: dict[str, Any] = {"readonly": effective_readonly}
                if not target_is_local:
                    target_kwargs["remote"] = True
                if env_preset:
                    from ...env_preset_resolver import (
                        EnvPresetNotFoundError,
                        EnvPresetParseError,
                        merge_env_with_preset,
                    )

                    try:
                        target_kwargs["maso_env"] = merge_env_with_preset(
                            preset=env_preset, explicit_env={}
                        )
                    except (EnvPresetNotFoundError, EnvPresetParseError):
                        pass
                resolved_agent, priority_model, priority_effort = (
                    await _resolve_default_delegate_target(**target_kwargs)
                )
                preset_dict = target_kwargs.get("maso_env")
                if isinstance(preset_dict, dict):
                    r_spec = get_spec(AgentType(resolved_agent))
                    p_model = (
                        (preset_dict.get(r_spec.model_env_key) or "").strip()
                        if r_spec.model_env_key
                        else ""
                    )
                    p_effort = next(
                        (
                            preset_dict[k].strip()
                            for k in r_spec.effort_env_keys
                            if (preset_dict.get(k) or "").strip()
                        ),
                        "",
                    )
                    if p_model:
                        priority_model = p_model
                        if not p_effort:
                            priority_effort = None
                    if p_effort:
                        priority_effort = p_effort
                if not model and priority_model:
                    model = priority_model
                if priority_effort:
                    effort = priority_effort

            session_kind = None
            use_ephemeral: Optional[bool] = ephemeral
            chat_agents = {
                AgentType.CLAUDE,
                AgentType.CODEX,
                AgentType.CURSOR,
                AgentType.MASO,
                AgentType.ANTIGRAVITY,
            }
            if session_id:
                target = workspace_manager.sessions.get(session_id)
                if (
                    target is None
                    or target.workspace_id != workspace_id
                    or target.role != WorkspaceSessionRole.ORCHESTRATOR
                ):
                    raise ValueError(f"session {session_id} is not an agent of this workspace")
                resolved_agent = getattr(target.agent_type, "value", str(target.agent_type))
                session_kind = target.session_kind
            else:
                parsed_agent = AgentType(resolved_agent)
                explicit_chat = (
                    parsed_agent in {AgentType.MASO, AgentType.ANTIGRAVITY}
                    or bool(caller_model)
                    or bool(env_preset)
                    or ephemeral is not None
                    or (target_is_local and recipe == "triage_diagnose")
                )
                if parsed_agent in chat_agents and (target_is_local or explicit_chat):
                    session_kind = SessionKind.CHAT
                if target_is_local and parsed_agent in chat_agents:
                    use_ephemeral = True if ephemeral is None else bool(ephemeral)

            auto_worktree = False
            if (
                not session_id
                and not effective_readonly
                and ws_obj is not None
                and getattr(ws_obj, "target", None) == ExecutionTarget.LOCAL
                and getattr(ws_obj, "path", None)
            ):
                try:
                    await _resolve_canonical_git_repo_root(ws_obj.path)
                except RuntimeError:
                    from claude_hub.services.work_pipeline import (
                        is_confirmed_non_git_directory,
                    )

                    if not await is_confirmed_non_git_directory(ws_obj.path):
                        raise
                    logger.debug(
                        "dot: workspace %s path is confirmed non-Git; skipping auto worktree",
                        workspace_id,
                    )
                else:
                    auto_worktree = True

            caller_fp = [
                workspace_id,
                title.strip(),
                goal.strip(),
                checks,
                output.strip(),
                caller_context,
                out_of_scope.strip(),
                constraints.strip(),
                caller_agent_type or "auto",
                task_mode,
                recipe,
                cleaned_demand_id,
            ]
            if (
                replay
                and existing_work is not None
                and existing_work.get("caller_fp") == caller_fp
                and isinstance(existing_work.get("enriched_context"), str)
            ):
                effective_context = existing_work["enriched_context"]
            elif cleaned_demand_id:
                demand_summary = await read_infowall_demand_summary(cleaned_demand_id)
                if demand_summary:
                    effective_context = (
                        f"{caller_context}\n\n{demand_summary}"
                        if caller_context
                        else demand_summary
                    )
                else:
                    effective_context = caller_context
            else:
                effective_context = caller_context

            warnings = lint_brief(done_when=checks, context=effective_context, output=output)
            if warnings and not (confirm or replay):
                return {"held": True, "warnings": warnings, "work": None}
            brief = format_task_brief(
                goal=goal.strip(),
                context=effective_context.strip() or "(none given)",
                done_when="\n".join(f"{number}. {item}" for number, item in enumerate(checks, 1)),
                output=output.strip() or "(not given; say in the report where the result is)",
                out_of_scope=out_of_scope.strip() or "(none given)",
                constraints=constraints.strip() or "(none)",
                recipe=recipe,
            )
            fields: dict[str, Any] = {
                "title": title.strip(),
                "prompt": brief,
                "agent_type": AgentType(resolved_agent),
                "request_key": request_key,
            }
            tab_id = self.tab_id()
            if tab_id:
                fields["source"] = TaskSourceReference(kind="chat", tab_id=tab_id)
            if task_mode:
                fields["task_mode"] = WorkspaceTaskMode(task_mode)
            if recipe:
                fields["recipe"] = WorkspaceTaskRecipe(recipe)
            if cleaned_demand_id:
                fields["infowall_demand_id"] = cleaned_demand_id
            if session_kind is not None:
                fields["session_kind"] = session_kind
            if model:
                fields["model"] = model
            if effort and "effort" in WorkspaceTaskCreate.model_fields:
                fields["effort"] = effort
            if env_preset:
                fields["env_preset"] = env_preset
            if auto_worktree:
                fields["auto_worktree"] = True
                fields["auto_push_remote"] = False
            out_of_scope_items = (
                [line.strip() for line in out_of_scope.splitlines() if line.strip()]
                if out_of_scope.strip()
                else []
            )
            fields["goal_packet"] = GoalPacket(
                status=GoalPacketStatus.APPROVED,
                objective=goal.strip(),
                acceptance_criteria=checks,
                out_of_scope=out_of_scope_items,
            )
            if "goal" in WorkspaceTaskCreate.model_fields:
                fields["goal"] = goal.strip()
                fields["done_when"] = checks
                fields["out_of_scope"] = out_of_scope_items
            if hasattr(workspace_manager, "register_task"):
                create_payload = WorkspaceTaskCreate(**fields)
                fp_fields = dict(fields)
                fp_fields["agent_type"] = AgentType(
                    caller_agent_type or (resolved_agent if session_id else "codex")
                )
                if caller_model:
                    fp_fields["model"] = caller_model
                else:
                    fp_fields.pop("model", None)
                fp_fields.pop("effort", None)
                if not caller_agent_type and not session_id:
                    fp_fields.pop("session_kind", None)
                fp_payload = WorkspaceTaskCreate(**fp_fields)
                reg_sig = inspect.signature(workspace_manager.register_task)
                if "fingerprint_payload" in reg_sig.parameters:
                    task, _replayed = await workspace_manager.register_task(
                        workspace_id,
                        create_payload,
                        actor_key,
                        fingerprint_payload=fp_payload,
                    )
                else:
                    task, _replayed = await workspace_manager.register_task(
                        workspace_id, create_payload, actor_key
                    )
            else:
                task = workspace_manager.create_task(workspace_id, WorkspaceTaskCreate(**fields))
                _replayed = False
            item = self.store.upsert_work(
                task.id,
                workspace_id=workspace_id,
                title=task.title,
                goal=goal.strip(),
                done_when=checks,
                output=output.strip() or None,
                agent_type=resolved_agent,
                status=None if replay else task.status.value,
                stall_hours=stall_hours,
                request_key=request_key,
                actor_key_hash=actor_key_hash if request_key else None,
                caller_fp=caller_fp if request_key else None,
                enriched_context=effective_context if request_key else None,
                brief_warnings=warnings or None,
                watched=False,
            )
            try:
                if start and task.status.value == "todo":
                    try:
                        target_session_id = session_id or getattr(task, "session_id", None)
                        if (
                            not target_session_id
                            and ephemeral is False
                            and hasattr(workspace_manager, "ensure_workspace_agent")
                        ):
                            from ...env_preset_resolver import merge_env_with_preset

                            parsed_agent = AgentType(resolved_agent)
                            spec = get_spec(parsed_agent)
                            agent_env: dict[str, str] = {}
                            probe_env = (
                                merge_env_with_preset(preset=env_preset, explicit_env=agent_env)
                                if env_preset
                                else dict(agent_env)
                            )
                            env_model = (
                                (probe_env.get(spec.model_env_key) or "").strip()
                                if spec.model_env_key
                                else ""
                            )
                            env_effort = next(
                                (
                                    probe_env[key].strip()
                                    for key in spec.effort_env_keys
                                    if (probe_env.get(key) or "").strip()
                                ),
                                "",
                            )
                            model = model or env_model or None
                            effort = effort or env_effort or None
                            if parsed_agent == AgentType.MASO:
                                (
                                    base_url,
                                    maso_models,
                                    default_maso_model,
                                ) = await discover_maso_service(probe_env)
                                if base_url and "MASO_BASE_URL" not in probe_env:
                                    agent_env["MASO_BASE_URL"] = base_url
                                    probe_env["MASO_BASE_URL"] = base_url
                                if effort:
                                    from ...cross_reviewer import (
                                        CrossReviewCandidate,
                                        resolve_candidate_variant,
                                    )

                                    cand = CrossReviewCandidate(
                                        "maso",
                                        model or default_maso_model,
                                        effort.strip(),
                                        probe_env,
                                    )
                                    resolved_var = resolve_candidate_variant(cand, maso_models)
                                    if resolved_var is None:
                                        raise ValueError(
                                            "The selected model does not advertise that reasoning effort"
                                        )
                                    model, effort = resolved_var.model, resolved_var.effort
                            elif parsed_agent == AgentType.CURSOR and effort:
                                from ...agent_stream.native import available_models_for
                                from ...cross_reviewer import (
                                    CrossReviewCandidate,
                                    resolve_candidate_variant,
                                )

                                cursor_catalog = await available_models_for("cursor")
                                cand = CrossReviewCandidate("cursor", model, effort.strip())
                                resolved_var = resolve_candidate_variant(cand, cursor_catalog)
                                if resolved_var is None:
                                    raise ValueError(
                                        "The selected model does not advertise that reasoning effort"
                                    )
                                model, effort = resolved_var.model, resolved_var.effort
                            if model:
                                spec = get_spec(parsed_agent)
                                if spec.model_env_key:
                                    agent_env[spec.model_env_key] = model.strip()
                            if effort:
                                spec = get_spec(parsed_agent)
                                if spec.effort_env_keys:
                                    agent_env[spec.effort_env_keys[0]] = effort.strip()
                            reused_session = await workspace_manager.ensure_workspace_agent(
                                workspace_id,
                                EnsureWorkspaceAgentRequest(
                                    agent_type=parsed_agent,
                                    session_kind=session_kind or SessionKind.CHAT,
                                    role=WorkspaceSessionRole.ORCHESTRATOR,
                                    reuse_existing=True,
                                    ephemeral=False,
                                    caller_owned_ephemeral=False,
                                    cwd=ws_obj.path if ws_obj is not None else None,
                                    env=agent_env,
                                    env_preset=env_preset,
                                ),
                            )
                            target_session_id = reused_session.id

                        start_fields: dict[str, Any] = {
                            "agent_type": AgentType(resolved_agent),
                            "target_session_id": target_session_id,
                            "model": model,
                            "env_preset": env_preset,
                        }
                        if effort and "effort" in StartTaskRequest.model_fields:
                            start_fields["effort"] = effort
                        task = await workspace_manager.start_task(
                            task.id,
                            StartTaskRequest(**start_fields),
                        )
                    except TaskExecutionConflict:
                        raise
                    except Exception as exc:
                        raise DelegateNotStarted(
                            f"Task {task.id} was created but did not start: {exc}"
                        ) from exc
                    if not replay:
                        item = self.store.upsert_work(task.id, status=task.status.value)
            finally:
                await asyncio.to_thread(self.store.commit, f"dot: delegate {task.id}")
            receipt_summary = _build_delegate_receipt(
                goal=goal.strip(),
                checks=checks,
                agent_type=resolved_agent,
                model=model,
                session_kind=session_kind,
                use_ephemeral=use_ephemeral,
                auto_worktree=auto_worktree,
                readonly=effective_readonly,
                why=effective_why,
            )
            return {
                "held": False,
                "warnings": warnings,
                "work": item,
                "receipt_summary": receipt_summary,
            }

    async def review(
        self,
        task_id: str,
        *,
        verdict: str,
        cause: Optional[str] = None,
        note: str = "",
        lesson: str = "",
        lesson_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Record Dot's verdict on a returned task; a brief miss adds or votes a lesson."""
        item = self.store.get_work(task_id)
        if item is None:
            raise KeyError(task_id)
        if item.get("watched") or item.get("stopped"):
            raise ValueError("only tasks Dot delegated and still tracks are reviewed")
        if verdict not in REVIEW_VERDICTS:
            raise ValueError("verdict must be ok, redo or skip")
        if cause is not None and cause not in REVIEW_CAUSES:
            raise ValueError("cause must be brief, env, worker or change")
        if verdict == "redo" and cause is None:
            raise ValueError("a redo needs a cause: brief, env, worker or change")
        if verdict == "skip" and cause is not None:
            raise ValueError("a skip has no cause")
        if (verdict == "skip" or (verdict == "redo" and cause != "brief")) and not note.strip():
            raise ValueError(
                "say why in --note"
                + (": what you could not judge" if verdict == "skip" else ": what went wrong")
            )
        if not item.get("result_card"):
            raise ValueError("the task has not come back yet")
        if item.get("review") and not item.get("review_due"):
            raise ValueError("already reviewed; nothing new came back since")
        rule = lesson.strip()
        if (rule or lesson_id) and cause != "brief":
            raise ValueError("lessons are only for brief misses (cause brief)")
        if rule and lesson_id:
            raise ValueError("give a new lesson or a lesson id, not both")
        if cause == "brief" and not (rule or lesson_id):
            raise ValueError(
                "a brief miss needs a lesson: a new rule, or the id of an old one it repeats"
            )
        reused = False
        if rule and (same := same_rule(self.store.list_lessons(), rule)):
            lesson_id, reused = str(same["id"]), True
        saved = None
        if lesson_id:
            saved = self.store.vote_lesson(lesson_id, task_id)
            if saved is None:
                raise LessonNotFound(lesson_id)
        elif rule:
            saved = self.store.add_lesson(rule, task_id)
        record = {
            "verdict": verdict,
            "cause": cause,
            "note": " ".join(note.split()) or None,
            "lesson_id": saved["id"] if saved else None,
            "at": now_iso(),
        }
        changes: dict[str, Any] = {
            "review": {key: value for key, value in record.items() if value is not None},
            "review_due": False,
        }
        if not item.get("first_verdict") and verdict != "skip":
            changes["first_verdict"] = verdict
            changes["first_cause"] = cause or ""
        elif item.get("first_verdict") and verdict == "redo" and cause != "change":
            changes["late_redo"] = True
        updated = self.store.upsert_work(task_id, **changes)
        await asyncio.to_thread(self.store.commit, f"dot: review {task_id} {verdict}")
        return {
            "work": updated,
            "lesson": saved,
            "lesson_reused": reused,
        }

    def lessons(self, *, include_dropped: bool = False) -> list[dict[str, Any]]:
        """Lessons with their current score and reach, strongest first."""
        now = self._utc_now()
        in_session = {lesson.get("id") for lesson in session_rules(self.store.list_lessons(), now)}
        rows = []
        for lesson in self.store.list_lessons(include_dropped=include_dropped):
            score = lesson_score(lesson, now)
            if lesson.get("merged_into"):
                reach = "merged"
            elif lesson.get("dropped"):
                reach = "dropped"
            else:
                reach = "always" if lesson.get("id") in in_session else "hidden"
            rows.append(
                {
                    **lesson,
                    "score": round(score, 2),
                    "in_session": reach == "always",
                    "reach": reach,
                }
            )
        return sorted(rows, key=lambda row: (bool(row.get("dropped")), -row["score"]))

    def review_stats(self) -> dict[str, Any]:
        """First-pass rate over the latest reviews."""
        delegated = [
            item
            for item in self.store.list_work(include_closed=True)
            if not item.get("watched") and not item.get("stopped") and item.get("result_card")
        ]
        reviewed = [item for item in delegated if isinstance(item.get("review"), dict)]
        reviewed.sort(key=lambda item: str(item["review"].get("at") or ""))

        def first_cause(item: dict[str, Any]) -> str:
            return str(item.get("first_cause", item["review"].get("cause")) or "")

        def first_verdict(item: dict[str, Any]) -> str:
            return str(item.get("first_verdict", item["review"].get("verdict")) or "")

        window = [
            item
            for item in reviewed
            if first_cause(item) != "change" and first_verdict(item) in ("ok", "redo")
        ][-STATS_WINDOW:]

        def passed(item: dict[str, Any]) -> bool:
            return (
                first_verdict(item) == "ok" and not item.get("asked") and not item.get("late_redo")
            )

        first_pass = sum(1 for item in window if passed(item))
        confirmed = [item for item in window if item.get("brief_warnings")]
        causes: dict[str, int] = {}
        for item in window:
            cause = first_cause(item)
            if cause:
                causes[cause] = causes.get(cause, 0) + 1
        return {
            "reviewed": len(window),
            "first_pass": first_pass,
            "rate": round(first_pass / len(window), 2) if window else None,
            "causes": causes,
            "pending": len(self.store.pending_reviews()),
            "judged": len(reviewed),
            "returned": len(delegated),
            "confirmed": len(confirmed),
            "confirmed_first_pass": sum(1 for item in confirmed if passed(item)),
            "window": STATS_WINDOW,
        }

    async def watch(self, task_id: str, *, stall_hours: Optional[float] = None) -> dict[str, Any]:
        """Track an existing Hub task Dot did not start. Raises KeyError / ValueError."""
        from ... import workspace_manager

        task = workspace_manager.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        status = task.status.value
        if status in _TERMINAL_TASK_STATES:
            raise ValueError(f"task is already {status}")
        self.store.ensure()
        existing = self.store.get_work(task.id)
        delegated = existing is not None and not existing.get("watched")
        if (
            existing is not None
            and not existing.get("stopped")
            and (delegated or not existing.get("closed"))
        ):
            return self.store.upsert_work(task.id, stall_hours=stall_hours)
        reports = self._reports(task.workspace_id, task.id)
        report = reports[-1] if reports else None
        result = next((old for old in reversed(reports) if _worker_report(old)), None)
        item = self.store.upsert_work(
            task.id,
            workspace_id=task.workspace_id,
            title=task.title,
            agent_type=task.agent_type.value,
            status=status,
            watched=None if delegated else True,
            watched_at=None if delegated else now_iso(),
            closed=False,
            stopped=False,
            last_report_id=getattr(report, "id", None),
            announced_report_id=getattr(result, "id", None),
            announced_status=status,
            announced_review_cycle=(
                task.review_cycle if _final_review_report(task, reports) is not None else 0
            ),
            stall_hours=stall_hours,
        )
        await asyncio.to_thread(self.store.commit, f"dot: watch {task.id}")
        return item

    async def unwatch(self, task_id: str) -> Optional[dict[str, Any]]:
        """Stop tracking a task (watched or delegated). Returns None when unknown."""
        if self.store.get_work(task_id) is None:
            return None
        item = self.store.upsert_work(task_id, closed=True, stopped=True, review_due=False)
        await asyncio.to_thread(self.store.commit, f"dot: unwatch {task_id}")
        return item

    def start(self) -> None:
        try:
            self.recover_interrupted_deliveries()
        except Exception:
            logger.exception("dot interrupted delivery recovery failed")
        tab_id = self.tab_id()
        if tab_id and not self._peek_state().get("pending_execution"):
            try:
                self.ensure_schedules(tab_id)
            except Exception:
                logger.exception("dot schedule refresh failed")
        if self._watch_task is None or self._watch_task.done():
            self._watch_task = asyncio.create_task(self._watch_loop(), name="dot-watch")

    async def stop(self) -> None:
        task, self._watch_task = self._watch_task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    async def _watch_loop(self) -> None:
        while True:
            try:
                if self._peek_state().get("pending_execution"):
                    from ..execution import recover_execution_locked

                    async with self.setup_lock():
                        await recover_execution_locked(self)
                if self.is_set_up():
                    await self._wake_if_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("dot work watcher failed")
            await asyncio.sleep(self._watch_interval_seconds())

    async def wake_for_external_event(self) -> None:
        self._wake_pending = True
        await self._wake_if_due(poll_work=False)

    async def _wake_if_due(self, *, poll_work: bool = True) -> None:
        """Wake while due events are unread in HubEventStream."""
        if poll_work and await self.check_work():
            self._wake_pending = True
        if time.monotonic() - self._yielded_at < self._yield_pause_seconds():
            return
        if self._wake_in_flight():
            return
        if not any(map(triggers_wake, self.visible_inbox(due_only=True))):
            self._wake_pending = False
            return
        if (
            not self._wake_pending
            and time.monotonic() - self._woke_at < self._yield_pause_seconds()
        ):
            return
        self._woke_at = time.monotonic()
        self._wake_pending = False
        await self.wake()

    def _wake_in_flight(self) -> bool:
        """A wake-up run is queued or running: it reads the unread events."""
        from ... import workspace_manager

        schedule_id = self._peek_state().get("wake_schedule_id")
        active = {"queued", "waiting", "dispatching", "running"}
        return bool(schedule_id) and any(
            run.scheduled_task_id == schedule_id
            and str(getattr(run.status, "value", run.status)) in active
            for run in list(workspace_manager.scheduled_task_runs.values())
        )

    def _reports(self, workspace_id: str, task_id: str) -> list[Any]:
        from ... import workspace_manager

        try:
            return list(workspace_manager.reports_for_task(workspace_id, task_id))
        except KeyError:
            return []

    def _result_card(
        self,
        item: dict[str, Any],
        status: str,
        report: Any,
        failure: str = "",
        *,
        final_review: Any = None,
    ) -> Card:
        message = _clip_text(str(getattr(report, "message", "") or "(no report)"))
        summary_zh = _clip_text(str(getattr(report, "summary_zh", "") or ""))
        lines = [f"Task `{item['task_id']}` in workspace `{item.get('workspace_id')}`: {status}."]
        lines.append(
            "Tracking: watched by Dot; task ownership is unchanged."
            if item.get("watched")
            else "Tracking: delegated by Dot."
        )
        if item.get("goal"):
            lines += ["", f"Goal: {item['goal']}"]
        if item.get("output"):
            lines.append(f"Output: {item['output']}")
        checks = _checklist(item.get("done_when"))
        if checks:
            lines += [
                "",
                "## Done when",
                *[f"{number}. {check}" for number, check in enumerate(checks, 1)],
            ]
        headline = (
            failure
            if failure and _report_state(report) != "failed"
            else _report_summary_text(report, message)
        )
        if failure:
            lines += ["", "## Failure", _clip_text(failure)]
        if summary_zh:
            lines += ["", "## Summary (ZH)", summary_zh]
        lines += ["", "## Report", message]
        for label, attr in (("Validation", "validation"), ("Risks", "risks")):
            value = getattr(report, attr, None)
            if value:
                lines += ["", f"## {label}", _clip_text(str(value))]
        changed = list(getattr(report, "changed_files", []) or [])
        artifacts = list(getattr(report, "artifact_refs", []) or [])
        if changed:
            lines += ["", "## Changed files", *[f"- {path}" for path in changed[:50]]]
        if artifacts:
            lines += ["", "## Artifacts", *[f"- {ref}" for ref in artifacts[:50]]]
        if final_review is not None:
            headline = "Final independent review passed; awaiting human acceptance."
            lines += ["", "## Final independent review", headline]
            lines.append(_clip_text(final_review.message))
            for label, attr in (("Validation", "validation"), ("Risks", "risks")):
                value = getattr(final_review, attr, None)
                if value:
                    lines += ["", f"### {label}", _clip_text(str(value))]
            lines += [
                "",
                "Only the user can authorize acceptance; do not accept automatically.",
            ]
        ws_id = str(item.get("workspace_id") or "")
        card = Card(
            id=str(item.get("result_card") or ""),
            kind="work",
            title=f"Result: {item.get('title') or item['task_id']}",
            summary=f"[{status}] {_first_line(headline)}",
            body="\n".join(lines),
            tags=["result", status],
            importance=3,
            source=f"task:{item['task_id']}",
            scope=f"workspace:{ws_id}" if ws_id else "contextual",
        )
        return self.store.save_card(card)

    def _check_disk(self) -> int:
        if not self.store.home.exists():
            return 0
        try:
            usage = shutil.disk_usage(self.store.home)
        except OSError:
            return 0
        pct = int(usage.used * 100 / usage.total) if usage.total else 0
        state = self.store.read_state()
        if pct < 90:
            if state.get("disk_alert_pct"):
                self.store.update_state(disk_alert_pct=None)
            return 0
        if state.get("disk_alert_pct") == pct:
            return 0
        free_gb = usage.free / (1024**3)
        self.store.add_inbox(
            "disk_alert",
            f"Disk with Dot home is {pct}% full ({free_gb:.1f} GB free)",
            key="disk:90",
            severity="urgent",
        )
        self.store.update_state(disk_alert_pct=pct)
        return 1

    async def check_work(self) -> int:
        """Synchronize tracked work items and check disk usage (>90% emits `disk_alert`)."""
        from ... import workspace_manager

        await self._watch_own_tasks(workspace_manager)
        events = 0
        for item in self.store.list_work(include_closed=True):
            try:
                events += self._sync_tracked_item(workspace_manager, item)
            except Exception:
                logger.exception("dot: checking task %s failed", item.get("task_id"))
        events += self._check_disk()
        if events:
            await asyncio.to_thread(self.store.commit, f"dot: {events} task event(s)")
        return events

    async def _watch_own_tasks(self, workspace_manager: Any) -> None:
        tab_id = self.tab_id()
        if not tab_id:
            return
        for task in list(workspace_manager.tasks.values()):
            source = getattr(task, "source", None)
            if (
                getattr(source, "kind", None) != "chat"
                or getattr(source, "tab_id", None) != tab_id
                or task.status.value in _TERMINAL_TASK_STATES
                or self.store.get_work(task.id) is not None
            ):
                continue
            try:
                await self.watch(task.id)
            except Exception:
                logger.exception("dot: watching task %s failed", task.id)

    def _sync_tracked_item(self, workspace_manager: Any, item: dict[str, Any]) -> int:
        """Project one tracked task's state transitions into HubEventStream."""
        task_id = str(item.get("task_id") or "")
        task = workspace_manager.tasks.get(task_id)
        ended = _ended_at(task)
        rerun = (
            task is not None
            and ended is not None
            and task.status.value == item.get("status")
            and "ended_at" in item
            and ended != item["ended_at"]
        )
        if item.get("closed"):
            if ended and "ended_at" not in item and not item.get("stopped"):
                self.store.upsert_work(task_id, ended_at=ended)
            if (
                item.get("stopped")
                or task is None
                or (task.status.value == item.get("status") and not rerun)
            ):
                return 0
        if task is None:
            self.store.add_inbox(
                "task_missing",
                f"{item.get('title') or task_id} — task no longer exists",
                task_id=task_id,
                key=f"task_missing:{task_id}",
            )
            self.store.upsert_work(task_id, status="missing", closed=True)
            return 1
        status = task.status.value
        previous = item.get("status")
        reports = self._reports(str(item.get("workspace_id") or ""), task_id)
        report = reports[-1] if reports else None
        report_id = getattr(report, "id", None)
        seen_ids = [getattr(old, "id", None) for old in reports]
        last_seen = item.get("last_report_id")
        new_reports = reports[seen_ids.index(last_seen) + 1 :] if last_seen in seen_ids else reports
        fresh = [new for new in new_reports if not _hub_report(new)]
        latest = fresh[-1] if fresh else None
        returned = [new for new in fresh if _worker_report(new)]
        changes: dict[str, Any] = {}
        notices: list[tuple[str, str, Optional[str]]] = []
        if status != previous:
            changes["status"] = status
        if not item.get("first_verdict") and any(
            _report_state(new) in _QUESTION_REPORT_STATES for new in fresh
        ):
            changes["asked"] = True
        review_due = None if item.get("watched") else True
        new_returns = [new for new in returned if _worker_return(new)]
        new_result = bool(new_returns)
        again = status == previous and new_result
        title = item.get("title") or task_id
        result = new_returns[-1] if new_returns else None
        for old in [] if new_returns else reversed(reports):
            if _continue_report(old, task):
                break
            if _worker_report(old):
                result = old
                break
        result_id = getattr(result, "id", None)
        announced = item.get("announced_report_id")
        at = seen_ids.index(announced) if announced in seen_ids else None
        since = reports[at + 1 :] if at is not None else None
        announced_return = at is not None and _worker_return(reports[at])
        same_result = (
            bool(announced)
            and since is not None
            and not any(_worker_return(old) for old in since)
            and (
                any(_report_state(new).startswith("review_") for new in fresh)
                if status == "review"
                else (
                    item.get("announced_status") in ("review", "done")
                    or (item.get("announced_status") != "failed" and announced_return)
                    if status == "done"
                    else ended is not None and ended == item.get("ended_at")
                )
            )
        )
        failure = str(getattr(task, "failure_reason", None) or "") if status == "failed" else ""
        final_review = _final_review_report(task, reports)
        if (
            status in ("review", "failed")
            and final_review is None
            and (status != previous or again or rerun)
            and not same_result
        ):
            card = self._result_card(item, status, result, failure)
            changes.update(result_card=card.id, review_due=review_due)
            changes.update(announced_report_id=result_id, announced_status=status)
            said = _report_summary_text(result)
            if failure and _report_state(result) != "failed":
                said = failure
            summary = _first_line(said, 300)
            kind = "task_ready" if status == "review" else "task_failed"
            notices.append((kind, f"{title} — {summary or status}", card.id))
        elif (
            status == "done"
            and (previous not in ("review", "done") or rerun or new_result)
            and not same_result
        ):
            card = self._result_card(item, status, result)
            changes.update(result_card=card.id, review_due=review_due)
            changes.update(announced_report_id=result_id, announced_status=status)
            notices.append(("task_done", f"{title} — done", card.id))
        if final_review is not None and item.get("announced_review_cycle") != task.review_cycle:
            worker_result = _reviewed_worker_return(task, reports)
            if worker_result is not None and worker_result.id != item.get("announced_report_id"):
                changes.update(
                    announced_report_id=worker_result.id,
                    announced_status=status,
                    review_due=review_due,
                )
            event_key = f"task_review_passed:{task_id}:{task.review_cycle}"
            existing = next(
                (
                    event
                    for event in self.store.list_inbox(unread_only=False)
                    if event.get("key") == event_key
                ),
                None,
            )
            if existing is not None:
                changes["result_card"] = existing.get("card_id")
            else:
                card = self._result_card(item, status, worker_result, final_review=final_review)
                changes["result_card"] = card.id
                notices.append(
                    (
                        "task_review_passed",
                        "Final independent review passed; awaiting human acceptance. "
                        f"{_first_line(title, 80)} — {_first_line(_report_summary_text(final_review, final_review.message), 200)}",
                        card.id,
                    )
                )
            changes["announced_review_cycle"] = task.review_cycle
        asking = latest if _report_state(latest) in _ATTENTION_REPORT_STATES else None
        if asking is None and status == "review":
            step = next(
                (
                    new
                    for new in reversed(fresh)
                    if _report_state(new).startswith("review_") or _worker_return(new)
                ),
                None,
            )
            asking = step if _report_state(step) == "review_needs_input" else None
        if final_review is not None:
            asking = None
        if (
            asking is not None
            and status not in _TERMINAL_TASK_STATES
            and (not notices or _report_state(asking) == "review_needs_input")
            and getattr(asking, "id", None) != item.get("announced_question_report_id")
        ):
            question = _first_line(_report_summary_text(asking), 300)
            notices.append(("task_needs_input", f"{title} — {question}", None))
            if getattr(asking, "id", None):
                changes["announced_question_report_id"] = getattr(asking, "id", None)
        if report_id and report_id != last_seen:
            changes["last_report_id"] = report_id
        if status in _TERMINAL_TASK_STATES:
            changes["closed"] = True
            if ended and ended != item.get("ended_at"):
                changes["ended_at"] = ended
        elif item.get("closed"):
            changes["closed"] = False
        key = ":".join(str(part or "") for part in (task_id, status, report_id, ended))
        for kind, text, card_id in notices:
            extra = {"card_id": card_id} if card_id else {}
            event_key = (
                f"task_review_passed:{task_id}:{task.review_cycle}"
                if kind == "task_review_passed"
                else f"{kind}:{key}"
            )
            self.store.add_inbox(kind, text, task_id=task_id, key=event_key, **extra)
        if changes:
            self.store.upsert_work(task_id, **changes)
        return len(notices)
