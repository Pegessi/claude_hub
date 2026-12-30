"""Hand Task notices to Dot, which decides whether the person hears them.

The workspace monitor decides *when* a Task needs a person (see
``services/workspace_manager/monitoring/liveness.py``). Dot judges whether
and how to tell the user; the Hub never messages the user on its own.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any

from ..models import WorkspaceTask, WorkspaceTaskRecipe, WorkspaceTaskStatus
from ..services.agent_stream.redaction import mask_secrets
from ..services.task_lifecycle import TaskNotice

logger = logging.getLogger(__name__)

_REASON_TO_KIND = {
    "awaiting_acceptance": "task_review_passed",
    "review_skipped": "task_ready",
    "initiator_ready": "task_ready",
    "failed": "task_failed",
    "review_failed_not_resumed": "task_needs_input",
    "reviewer_needs_input": "task_needs_input",
    "worker_needs_input": "task_needs_input",
    "agent_needs_input": "task_needs_input",
    "initiator_needs_input": "task_needs_input",
    "initiator_blocked": "task_needs_input",
    "autonomous_waiting_for_human": "task_needs_input",
    "liveness_attention": "task_stalled",
}


def _is_readonly_task(task: WorkspaceTask) -> bool:
    if getattr(task, "auto_accept_on_pass", None) is False:
        return False
    return bool(getattr(task, "readonly", False)) or (
        task.recipe == WorkspaceTaskRecipe.TRIAGE_DIAGNOSE
    )


async def _auto_accept_readonly_task(task: WorkspaceTask, dot: Any) -> None:
    """Auto-accept a clean read-only / triage_diagnose task using the canonical predicate."""
    try:
        import asyncio

        from ..models import TaskPhase, Workspace
        from ..services import workspace_manager
        from ..services.workspace_manager.readonly_completion import (
            _build_auto_accept_commit_precondition,
            _capture_auto_accept_snapshot,
            _latest_cycle_review_report,
            _task_reports_for,
            _transition_review_task_to_done,
            evaluate_auto_accept_reviewed_task,
        )

        def _still_awaiting_this_round(cur: WorkspaceTask | None) -> bool:
            if cur is None or cur.status != WorkspaceTaskStatus.REVIEW:
                return False
            if cur.auto_accept_on_pass is False:
                return False
            if (
                cur.review_cycle != task.review_cycle
                or cur.execution_epoch != task.execution_epoch
                or cur.dispatch_attempt != task.dispatch_attempt
                or cur.human_acceptance_requested_at != task.human_acceptance_requested_at
            ):
                return False
            lifecycles = (
                workspace_manager.task_lifecycles([cur])
                if hasattr(workspace_manager, "task_lifecycles")
                else {}
            )
            lc = lifecycles.get(cur.id)
            if lc is not None:
                return lc.phase == TaskPhase.AWAITING_ACCEPTANCE
            return cur.human_acceptance_requested_at is not None

        current = workspace_manager.tasks.get(task.id)
        if not _still_awaiting_this_round(current):
            return
        assert current is not None

        workspaces_map = getattr(workspace_manager, "workspaces", {})
        ws = workspaces_map.get(current.workspace_id) if isinstance(workspaces_map, dict) else None
        ws_for_eval = ws or Workspace(
            id=current.workspace_id,
            name=current.workspace_id,
            path=current.cwd or ".",
            default_branch="main",
            session_prefix=current.workspace_id,
            created_at=current.created_at,
            updated_at=current.updated_at,
        )
        live_reports = _task_reports_for(workspace_manager, current)
        eval_snap = _capture_auto_accept_snapshot(current, live_reports)
        review_report = _latest_cycle_review_report(current, live_reports)
        eligible, _reason = await evaluate_auto_accept_reviewed_task(
            ws_for_eval,
            current,
            live_reports,
            review_report,
            manager=workspace_manager,
        )
        if not eligible:
            return

        commit_guard = _build_auto_accept_commit_precondition(
            workspace_manager,
            {current.id: eval_snap},
        )

        def _commit_precondition(live: WorkspaceTask) -> tuple[bool, str]:
            if not _still_awaiting_this_round(live):
                return False, "round_changed"
            return commit_guard(live)

        accepted_now = False
        accept_fn = getattr(workspace_manager, "accept_task", None)
        if callable(accept_fn):
            latest = workspace_manager.tasks.get(task.id)
            if latest is None or not _commit_precondition(latest)[0]:
                return
            res = accept_fn(
                task.id,
                summary="Auto-accepted clean read-only task completion.",
                accepted_by="hub_readonly_auto_accept",
            )
            if hasattr(res, "__await__"):
                await res
            accepted_now = True
        elif ws is not None and hasattr(workspace_manager, "workspace_mutation_lock"):
            accepted_now = await _transition_review_task_to_done(
                workspace_manager,
                current.id,
                workspace_id=ws.id,
                closed_reason="auto_accepted_on_review_pass",
                cause="auto_accept_review_pass",
                human_accepted=False,
                expected_review_cycle=None,
                dispatch_after=True,
                precondition=_commit_precondition,
            )
            if accepted_now:
                closed_task = workspace_manager.tasks.get(current.id)
                if closed_task is not None and closed_task.status == WorkspaceTaskStatus.DONE:
                    from ..services.subagent_task_lifecycle import (
                        cancel_active_task_review,
                        on_task_closed,
                    )

                    cancel_active_task_review(workspace_manager, closed_task.id)
                    if closed_task.subagent_id:
                        try:
                            await asyncio.shield(
                                on_task_closed(
                                    closed_task,
                                    reason=(
                                        closed_task.closed_reason or "auto_accepted_on_review_pass"
                                    ),
                                )
                            )
                        except Exception:
                            logger.exception(
                                "Failed to close linked subagent after notice auto-accept "
                                "task_id=%s",
                                closed_task.id,
                            )
        else:
            latest = workspace_manager.tasks.get(task.id)
            if latest is None or not _commit_precondition(latest)[0]:
                return
            workspace_manager.tasks[task.id] = latest.model_copy(
                update={
                    "status": WorkspaceTaskStatus.DONE,
                    "closed_reason": "auto_accepted_on_review_pass",
                    "completed_at": datetime.now(),
                    "human_acceptance_requested_at": None,
                }
            )
            accepted_now = True
        if (
            accepted_now
            and dot is not None
            and getattr(dot.store, "home", None)
            and dot.store.home.exists()
        ):
            work = dot.store.get_work(task.id)
            if work is not None:
                dot.store.upsert_work(
                    task.id,
                    status=WorkspaceTaskStatus.DONE.value,
                    review_due=False,
                    closed=True,
                )
    except Exception:
        logger.debug("Auto-accept readonly task skipped for %s", task.id, exc_info=True)


async def deliver_task_notice(task: WorkspaceTask, notice: TaskNotice) -> str:
    try:
        from ..services.dot import get_dot_service

        dot = get_dot_service()
        if not dot.is_set_up():
            return "unroutable"
        if task.system_internal:
            # Hub housekeeping is not something the user asked for.
            return "unroutable"
        kind = (
            "task_plan"
            if notice.kind == "plan"
            else _REASON_TO_KIND.get(notice.reason, "task_attention")
        )
        text = mask_secrets(f"{notice.title} — {notice.text}")
        digest = hashlib.sha256(notice.text.encode("utf-8")).hexdigest()[:12]
        key = f"{kind}:{task.id}:{notice.phase}:{notice.reason}:{digest}"
        if notice.reason == "liveness_attention" and task.liveness:
            key += f":{task.liveness.generation}:{task.liveness.incident}"
        received = await dot.receive_hub_notice(task.id, kind, text, key)
        if (
            received
            and notice.kind != "plan"
            and notice.reason in ("awaiting_acceptance", "review_skipped")
            and _is_readonly_task(task)
        ):
            await _auto_accept_readonly_task(task, dot)
    except Exception:
        logger.exception("Handing task notice to Dot failed task_id=%s", task.id)
        return "failed"
    return "sent" if received else "unroutable"


def task_liveness_watch(task: WorkspaceTask) -> tuple[datetime, float] | None:
    """Supply persisted watch configuration; all timeout decisions live in Hub."""
    from ..services.dot import get_dot_service
    from ..services.dot.runtime.common import DEFAULT_STALL_HOURS, _parse_time

    item = get_dot_service().store.get_work(task.id)
    if item is None or item.get("stopped") or item.get("closed"):
        return None
    started = _parse_time(item.get("watched_at") or item.get("created"))
    if started is None:
        return None
    # Dot stores UTC-aware ISO timestamps; Task clocks are local naive UTC.
    return started.replace(tzinfo=None), float(item.get("stall_hours") or DEFAULT_STALL_HOURS)
