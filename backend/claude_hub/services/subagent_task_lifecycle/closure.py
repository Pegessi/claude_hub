"""Hook 3: bidirectional Task acceptance, abort, review cancellation, and subagent closure."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Dict, Optional, Tuple, cast

from ...models import (
    AgentReport,
    AgentReportState,
    WorkspaceTask,
    WorkspaceTaskStatus,
    WorkspaceTaskUpdate,
)
from ...models.schemas import (
    TaskExecutionControl,
)
from ...models.subagent import (
    Subagent,
)
from ..task_transitions import apply_task_update
from ._state import (
    _ACTIVE_DELIVERY_TASK_STATUSES,
    _bridge_subagent_report_event,
    _has_active_running_turn,
    _lookup_subagent_service,
    _now_for_manager,
    _pending_post_review_followups,
    _pkg_attr,
    _retire_pending_notifications_on_record,
    _save_workspace_or_restore,
    _snapshot_workspace,
    _wake_report_consumers,
    get_workspace_manager,
    logger,
)
from .predicates import (
    _task_fence_matches,
    has_current_cycle_review_evidence,
    is_task_pending_approval,
    is_task_review_in_flight,
)


def cancel_active_task_review(
    wm: Any,
    task_id: str,
    *,
    retire_notify: bool = True,
) -> None:
    review_tasks = getattr(wm, "_subagent_review_tasks", None)
    cancelled = False
    if isinstance(review_tasks, dict):
        review_task = review_tasks.get(task_id)
        if review_task is not None and not review_task.done():
            review_task.cancel()
            cancelled = True
    if retire_notify and cancelled:
        task = getattr(wm, "tasks", {}).get(task_id)
        subagent_id = task.subagent_id if task is not None else None
        service = _lookup_subagent_service() if subagent_id else None
        record = (
            getattr(service, "_subagents", {}).get(subagent_id) if service is not None else None
        )
        if record is not None and _retire_pending_notifications_on_record(record):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None and service is not None:
                loop.create_task(service._save(), name=f"subagent-retire-notify-{record.id}")


async def on_task_closed(
    task: WorkspaceTask,
    *,
    reason: str = "linked task accepted",
) -> None:
    """Task -> Subagent closure when Task transitions to DONE (accepted / mr_merged)."""
    _pending_post_review_followups.pop(task.id, None)
    if not task.subagent_id:
        return
    service = _lookup_subagent_service()
    if service is None or getattr(service, "_shutting_down", False):
        return
    record = getattr(service, "_subagents", {}).get(task.subagent_id)
    if record is None or record.closed:
        return
    try:
        await service.close_for_task_sync(task.subagent_id, reason=reason)
    except Exception:
        logger.exception(
            "Failed to close subagent %s after task %s closed (%s)",
            task.subagent_id,
            task.id,
            reason,
        )


def on_task_closed_fire_and_forget(
    task: WorkspaceTask,
    *,
    reason: str = "linked task mr_merged",
) -> None:
    """Schedule ``on_task_closed`` from synchronous reconciliation paths."""
    if not task.subagent_id:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(
        on_task_closed(task, reason=reason),
        name=f"subagent-task-close-{task.id}",
    )


async def on_task_aborted(
    wm: Any,
    task_id: str,
    *,
    subagent_id: Optional[str],
    reason: str = "",
) -> None:
    """Task -> Subagent cancellation and closure when a Task is aborted or deleted."""
    _pending_post_review_followups.pop(task_id, None)
    _pkg_attr("cancel_active_task_review", cancel_active_task_review)(wm, task_id)
    if not subagent_id:
        return
    service = _lookup_subagent_service()
    if service is None or getattr(service, "_shutting_down", False):
        return
    record = getattr(service, "_subagents", {}).get(subagent_id)
    if record is None or record.closed:
        return
    close_reason = f"linked task aborted: {reason}" if reason else "linked task aborted"
    try:
        await service.close_for_task_sync(subagent_id, reason=close_reason)
    except Exception:
        logger.exception(
            "Failed to close subagent %s after task %s aborted",
            subagent_id,
            task_id,
        )


async def cancel_task_review_for_subagent(
    service: Any,
    record: Subagent,
    *,
    turn_id: Optional[str] = None,
) -> bool:
    """Cancel an in-flight blind review owned by ``record`` and retire its pending wakeup."""
    if not record.task_id or getattr(service, "_shutting_down", False):
        return False
    wm = get_workspace_manager()
    task = wm.tasks.get(record.task_id)
    if task is None:
        return False
    wake_targets: set[Tuple[str, str]] = set()
    cancelled_review = False
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(record.task_id)
        if not _task_fence_matches(
            live,
            record,
            allowed_statuses=frozenset({WorkspaceTaskStatus.REVIEW}),
            allow_closed=False,
        ):
            return False
        assert live is not None
        if not is_task_review_in_flight(wm, live):
            return False
        if turn_id is not None:
            matching = next((t for t in record.turns if t.turn_id == turn_id), None)
            if matching is None or matching.task_review_cycle != live.review_cycle:
                return False
        ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
        now = _now_for_manager(wm)
        reason = f"Blind review cancelled via subagent {record.id}"
        report = AgentReport(
            id=str(uuid.uuid4()),
            workspace_id=live.workspace_id,
            task_id=live.id,
            session_id=f"subagent:{record.id}",
            state=AgentReportState.FAILED,
            message=reason,
            review_cycle=live.review_cycle,
            created_at=now,
        )
        wm.reports[report.id] = report
        bridge_wake = _bridge_subagent_report_event(
            wm,
            report,
            subagent_id=record.id,
            agent_type=record.agent_type,
            tab_id=record.tab_id,
            cwd=record.worktree_path or record.cwd,
            now=now,
        )
        if bridge_wake is not None:
            wake_targets.add(bridge_wake)
        fail_update: Dict[str, Any] = {
            "status": WorkspaceTaskStatus.FAILED,
            "failed_at": now,
            "failure_reason": reason,
            "review_session_id": None,
            "updated_at": now,
        }
        if live.review_requested_at is not None and live.review_completed_at is None:
            fail_update["review_completed_at"] = now
        wm.tasks[live.id] = apply_task_update(live, fail_update, cause="runtime_failure")
        _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
        _pkg_attr("cancel_active_task_review", cancel_active_task_review)(
            wm, live.id, retire_notify=False
        )
        cancelled_review = True

    if cancelled_review:
        _wake_report_consumers(wm, wake_targets)
        if _retire_pending_notifications_on_record(record):
            try:
                await service._save()
            except Exception:
                logger.debug("Failed to persist retired notify on review cancel", exc_info=True)
    return cancelled_review


async def on_subagent_closed(record: Subagent, *, reason: str) -> None:
    """Subagent -> Task sync when a linked Subagent is explicitly closed before delivery."""
    if not record.task_id:
        return
    wm = get_workspace_manager()
    task = wm.tasks.get(record.task_id)
    if task is None:
        return
    origin_cycle = record.turns[-1].task_review_cycle if record.turns else None
    wake_targets: set[Tuple[str, str]] = set()
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(record.task_id)
        if not _task_fence_matches(
            live,
            record,
            expected_cycle=origin_cycle,
            allow_closed=True,
        ):
            # Stale, replaced, handed-off, DONE, mismatched-cycle, or aborted task.
            return
        assert live is not None
        if is_task_pending_approval(live):
            # Delivery and review already completed; retiring the tab must not fail Pending Approvals.
            return
        if live.status == WorkspaceTaskStatus.REVIEW and live.review_completed_at is not None:
            # Review already reached a terminal verdict (e.g. needs_input / blocked); preserve it.
            return
        if live.status not in _ACTIVE_DELIVERY_TASK_STATUSES and not is_task_review_in_flight(
            wm, live
        ):
            return
        ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
        now = _now_for_manager(wm)
        fail_reason = f"Linked subagent {record.id} closed before delivery ({reason})"
        report = AgentReport(
            id=str(uuid.uuid4()),
            workspace_id=live.workspace_id,
            task_id=live.id,
            session_id=f"subagent:{record.id}",
            state=AgentReportState.FAILED,
            message=fail_reason[:8000],
            review_cycle=live.review_cycle,
            created_at=now,
        )
        wm.reports[report.id] = report
        bridge_wake = _bridge_subagent_report_event(
            wm,
            report,
            subagent_id=record.id,
            agent_type=record.agent_type,
            tab_id=record.tab_id,
            cwd=record.worktree_path or record.cwd,
            now=now,
        )
        if bridge_wake is not None:
            wake_targets.add(bridge_wake)
        fail_update: Dict[str, Any] = {
            "status": WorkspaceTaskStatus.FAILED,
            "failed_at": now,
            "failure_reason": fail_reason[:2000],
            "review_session_id": None,
            "updated_at": now,
        }
        if live.review_requested_at is not None and live.review_completed_at is None:
            fail_update["review_completed_at"] = now
        wm.tasks[live.id] = apply_task_update(live, fail_update, cause="runtime_failure")
        _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
        _pkg_attr("cancel_active_task_review", cancel_active_task_review)(
            wm, live.id, retire_notify=False
        )
    _wake_report_consumers(wm, wake_targets)


async def accept_subagent_task(
    service: Any,
    subagent_id: str,
    *,
    error_cls: type[Exception],
) -> Subagent:
    """Atomically verify live ownership, cycle & approval eligibility, then mark Task DONE."""
    record = service.get(subagent_id)
    if not record.task_id:
        raise error_cls(409, f"Subagent {subagent_id} is not linked to a WorkspaceTask")
    if record.closed or record.id in getattr(service, "_closing", set()):
        raise error_cls(409, f"Subagent {subagent_id} is closed and cannot accept its linked Task")
    wm = get_workspace_manager()
    task = wm.tasks.get(record.task_id)
    if task is None:
        raise error_cls(404, f"Linked WorkspaceTask {record.task_id} not found")

    already_done = False
    expected_cycle: Optional[int] = None
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(record.task_id)
        if live is None:
            raise error_cls(404, f"Linked WorkspaceTask {record.task_id} not found")
        if record.closed or record.id in getattr(service, "_closing", set()):
            raise error_cls(
                409, f"Subagent {subagent_id} is closed and cannot accept its linked Task"
            )
        if (
            live.subagent_id != subagent_id
            or live.execution_control != TaskExecutionControl.WORKSPACE
            or live.session_id is not None
            or (
                record.task_execution_epoch is not None
                and live.execution_epoch != record.task_execution_epoch
            )
        ):
            raise error_cls(
                409,
                f"Subagent {subagent_id} does not own WorkspaceTask {live.id}",
            )
        if live.status == WorkspaceTaskStatus.DONE:
            already_done = True
        elif (
            not is_task_pending_approval(live)
            or not has_current_cycle_review_evidence(live)
            or is_task_review_in_flight(wm, live)
            or _has_active_running_turn(service, record)
            or record.id in getattr(service, "_finalizing_turns", {})
        ):
            raise error_cls(
                409,
                f"WorkspaceTask {live.id} is not ready for approval (status={live.status.value})",
            )
        else:
            expected_cycle = live.review_cycle

    if not already_done:
        precondition_met = False

        def _still_owned_and_approvable(current: WorkspaceTask) -> bool:
            nonlocal precondition_met
            ok = (
                not record.closed
                and record.id not in getattr(service, "_closing", set())
                and not _has_active_running_turn(service, record)
                and record.id not in getattr(service, "_finalizing_turns", {})
                and current.subagent_id == subagent_id
                and current.execution_control == TaskExecutionControl.WORKSPACE
                and current.session_id is None
                and (
                    record.task_execution_epoch is None
                    or current.execution_epoch == record.task_execution_epoch
                )
                and (expected_cycle is None or current.review_cycle == expected_cycle)
                and is_task_pending_approval(current)
                and has_current_cycle_review_evidence(current)
                and not is_task_review_in_flight(wm, current)
            )
            precondition_met = ok
            return ok

        async with wm._workspace_execution_operation(task):
            await wm._update_task_workspace_fields(
                task.id,
                WorkspaceTaskUpdate(status=WorkspaceTaskStatus.DONE),
                precondition=_still_owned_and_approvable,
            )
        if not precondition_met:
            raise error_cls(
                409,
                f"WorkspaceTask {task.id} changed ownership or approval eligibility before acceptance",
            )

    if not record.closed:
        await service.close_for_task_sync(subagent_id, reason="linked task accepted")
    return cast(Subagent, service.get(subagent_id))
