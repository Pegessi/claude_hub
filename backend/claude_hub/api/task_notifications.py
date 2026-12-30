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
    """Auto-accept a clean read-only / triage_diagnose task after recording its completion event."""
    try:
        from ..models import TaskPhase, WorkspaceTaskUpdate
        from ..services import workspace_manager

        def _still_awaiting_this_round(cur: WorkspaceTask | None) -> bool:
            if cur is None or cur.status != WorkspaceTaskStatus.REVIEW:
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
        accepted_now = False
        accept_fn = getattr(workspace_manager, "accept_task", None)
        if callable(accept_fn):
            res = accept_fn(
                task.id,
                summary="Auto-accepted clean read-only task completion.",
                accepted_by="hub_readonly_auto_accept",
            )
            if hasattr(res, "__await__"):
                await res
            accepted_now = True
        elif hasattr(workspace_manager, "_workspace_execution_operation") and getattr(
            workspace_manager, "workspaces", {}
        ).get(current.workspace_id):
            async with workspace_manager._workspace_execution_operation(current) as locked_cur:
                if not _still_awaiting_this_round(locked_cur):
                    return
                updated_task = await workspace_manager._update_task_workspace_fields(
                    task.id,
                    WorkspaceTaskUpdate(status=WorkspaceTaskStatus.DONE),
                    precondition=_still_awaiting_this_round,
                )
                accepted_now = updated_task.status == WorkspaceTaskStatus.DONE
        elif hasattr(workspace_manager, "update_task") and getattr(
            workspace_manager, "workspaces", {}
        ).get(current.workspace_id):
            await workspace_manager.update_task(
                task.id, WorkspaceTaskUpdate(status=WorkspaceTaskStatus.DONE)
            )
            accepted_now = True
        else:
            workspace_manager.tasks[task.id] = current.model_copy(
                update={
                    "status": WorkspaceTaskStatus.DONE,
                    "closed_reason": "auto_accepted_on_review_pass",
                    "human_accepted_at": datetime.now(),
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
