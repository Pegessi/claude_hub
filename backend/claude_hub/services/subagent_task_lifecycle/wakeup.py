"""Parent Chat wakeup delivery helpers for subagent-linked and standalone Tasks."""

from __future__ import annotations

from typing import Any, Literal, Optional

from ...models import (
    WorkspaceTask,
    WorkspaceTaskStatus,
)
from ...models.schemas import (
    TaskExecutionControl,
)
from ...models.subagent import (
    Subagent,
    SubagentTurn,
    SubagentTurnStatus,
    utc_now,
)
from ..subagent_parent_notify import (
    subagent_summary_text,
)
from ._state import (
    _lookup_subagent_service,
    _mark_convergence_delivered,
    _release_convergence_claim,
    get_workspace_manager,
    logger,
)
from .predicates import (
    build_task_wakeup_context,
    is_task_pending_approval,
    is_task_review_in_flight,
)


def _turn_for_review_cycle(record: Subagent, review_cycle: int) -> Optional[SubagentTurn]:
    """Select the exact finished turn corresponding to ``review_cycle``."""
    for turn in reversed(record.turns):
        if turn.status == SubagentTurnStatus.RUNNING:
            continue
        if turn.task_review_cycle == review_cycle:
            return turn
    return None


async def _deliver_subagent_task_wakeup(
    service: Any,
    record: Subagent,
    turn: SubagentTurn,
    *,
    task: WorkspaceTask,
    review_outcome: str,
    review_summary: Optional[str] = None,
    call_id: str,
    claim_token: Optional[float] = None,
    raise_on_error: bool = False,
    error_cls: Optional[type[Exception]] = None,
) -> Optional[str]:
    """Deliver one convergence wakeup for a task-linked subagent, skipping retired parents."""
    from ..subagent_parent_notify import (
        format_parent_wakeup_message,
        format_sibling_subagent_status,
    )

    parent_tab_id = record.parent_tab_id or (task.source.tab_id if task.source else None)
    if not parent_tab_id:
        return None
    if turn.notify_parent == "never" and not raise_on_error:
        turn.parent_notify_status = "skipped"
        turn.parent_notify_error = None
        await service._save()
        return "skipped"

    # Detach-on-Parent-Archive: gracefully skip when parent Chat is archived/deleted.
    parent_tab = service.runtime.get_tab(parent_tab_id)
    if parent_tab is None or parent_tab.archived:
        turn.parent_notify_status = "skipped"
        turn.parent_notify_error = "Parent Chat is archived or deleted"
        await service._save()
        if raise_on_error and error_cls is not None:
            raise error_cls(
                404 if parent_tab is None else 409,
                "Parent Chat is archived or deleted",
            )
        return "skipped"

    if service.runtime.notify_parent_tab is None:
        turn.parent_notify_status = "skipped"
        turn.parent_notify_error = "Parent Chat notification is unavailable"
        await service._save()
        if raise_on_error and error_cls is not None:
            raise error_cls(409, "Parent Chat notification is unavailable")
        return "skipped"

    failure_exc: Optional[Exception] = None
    async with service._keyed(f"notify:{turn.turn_id}"):
        if not raise_on_error and turn.parent_notify_status in {"queued", "delivered"}:
            return turn.parent_notify_status
        sibling_status = format_sibling_subagent_status(
            parent_tab_id, exclude_subagent_ids={record.id}
        )
        task_ctx = build_task_wakeup_context(
            task,
            subagent_id=record.id,
            review_outcome=review_outcome,
            worktree_branch=record.worktree_branch,
        )
        extra_note = (review_summary or "").strip()
        base_summary = subagent_summary_text(extra_note or turn.final_text or turn.error) or (
            turn.status.value
        )
        message = format_parent_wakeup_message(
            record,
            turn,
            sibling_status_text=sibling_status,
            task_context=task_ctx,
            review_summary=extra_note or None,
        )
        is_auto_accepted = (
            task.status == WorkspaceTaskStatus.DONE
            and task.closed_reason == "auto_accepted_on_review_pass"
        )
        try:
            message_id = await service.runtime.notify_parent_tab(
                parent_tab_id,
                subagent_id=record.id,
                subagent_name=record.name,
                turn_id=turn.turn_id,
                source_tab_id=record.tab_id,
                call_id=call_id,
                message=message,
                label=(
                    f"Sub-agent task (auto-accepted): {task.title[:120]}"
                    if is_auto_accepted
                    else f"Sub-agent task ({review_outcome}): {task.title[:120]}"
                ),
                status=turn.status.value,
                provider=record.agent_type.value,
                model=record.model,
                summary=base_summary[:240],
            )
        except Exception as exc:
            raw_status = getattr(exc, "status", getattr(exc, "status_code", None))
            http_status = raw_status if isinstance(raw_status, int) else 503
            detail = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
            next_status: Literal["skipped", "failed"] = (
                "skipped" if http_status in {404, 409} else "failed"
            )
            if next_status == "failed" and not raise_on_error:
                _release_convergence_claim(task.id, task.review_cycle, claim_token)
            turn.parent_notify_status = next_status
            turn.parent_notify_error = str(detail)
            if error_cls is not None:
                failure_exc = error_cls(http_status, str(detail))
            else:
                failure_exc = exc
        else:
            turn.parent_notify_status = "queued"
            turn.parent_notify_message_id = message_id
            turn.parent_notify_error = None
            turn.parent_notified_at = utc_now()
        await service._save()
    if raise_on_error and failure_exc is not None:
        raise failure_exc
    return turn.parent_notify_status


async def deliver_manual_task_wakeup(
    service: Any,
    record: Subagent,
    turn: SubagentTurn,
    *,
    call_id: str,
    error_cls: type[Exception],
) -> None:
    """Manual ``POST /api/subagents/{id}/notify-parent`` for task-linked subagents."""
    wm = get_workspace_manager()
    task = wm.tasks.get(record.task_id) if record.task_id else None
    if task is None:
        raise error_cls(404, f"Linked WorkspaceTask {record.task_id} not found")
    if (
        task.subagent_id != record.id
        or task.execution_control != TaskExecutionControl.WORKSPACE
        or task.session_id is not None
        or (
            record.task_execution_epoch is not None
            and task.execution_epoch != record.task_execution_epoch
        )
    ):
        raise error_cls(
            409,
            f"Subagent {record.id} no longer owns linked WorkspaceTask {task.id}",
        )
    if is_task_review_in_flight(wm, task):
        raise error_cls(
            409,
            f"Blind review is still in progress for linked WorkspaceTask {task.id}",
        )
    is_converged = (
        task.status in {WorkspaceTaskStatus.FAILED, WorkspaceTaskStatus.DONE}
        or is_task_pending_approval(task)
        or (task.status == WorkspaceTaskStatus.REVIEW and task.review_completed_at is not None)
    )
    if not is_converged:
        raise error_cls(
            409,
            f"Linked WorkspaceTask {task.id} has not converged yet (status={task.status.value})",
        )
    if turn.task_review_cycle is None or turn.task_review_cycle != task.review_cycle:
        raise error_cls(
            409,
            f"Turn {turn.turn_id} does not belong to current WorkspaceTask review cycle "
            f"{task.review_cycle}",
        )
    final_turn = _turn_for_review_cycle(record, task.review_cycle)
    if final_turn is None or turn.turn_id != final_turn.turn_id:
        raise error_cls(
            409,
            f"Turn {turn.turn_id} was superseded by a later turn in review cycle {task.review_cycle}",
        )
    if turn.parent_notify_status == "queued":
        return
    review_outcome = (
        "skipped"
        if task.review_skipped_at is not None
        else (
            "passed"
            if task.status == WorkspaceTaskStatus.DONE
            or task.human_acceptance_requested_at is not None
            else "blocked"
        )
    )
    status = await _deliver_subagent_task_wakeup(
        service,
        record,
        turn,
        task=task,
        review_outcome=review_outcome,
        call_id=call_id,
        raise_on_error=True,
        error_cls=error_cls,
    )
    if status in {"queued", "delivered"}:
        _mark_convergence_delivered(task.id, task.review_cycle)


async def _deliver_standalone_task_source_wakeup(
    task: WorkspaceTask,
    *,
    review_outcome: str,
    summary_text: str,
    call_id: str,
    target_tab_id: Optional[str] = None,
) -> Optional[str]:
    """Wake ``task.source.tab_id`` (or ``target_tab_id``) when a WorkspaceTask converges."""
    from ..subagent_parent_notify import default_notify_parent_tab

    source_tab_id = target_tab_id or (task.source.tab_id if task.source else None)
    if not source_tab_id:
        return None
    wm = get_workspace_manager()
    worker = wm.sessions.get(task.session_id) if task.session_id else None
    if worker is not None and worker.tab_id == source_tab_id:
        return None

    service = _lookup_subagent_service()
    notify_fn = (
        service.runtime.notify_parent_tab
        if service is not None and getattr(service.runtime, "notify_parent_tab", None) is not None
        else default_notify_parent_tab
    )
    get_tab_fn = (
        service.runtime.get_tab
        if service is not None and getattr(service.runtime, "get_tab", None) is not None
        else None
    )
    if get_tab_fn is not None:
        parent_tab = get_tab_fn(source_tab_id)
        if parent_tab is not None and parent_tab.archived:
            return "skipped"

    is_auto_accepted = (
        task.status == WorkspaceTaskStatus.DONE
        and task.closed_reason == "auto_accepted_on_review_pass"
    )
    task_ctx = build_task_wakeup_context(task, review_outcome=review_outcome)
    status_label = task_ctx.task_status if task_ctx and task_ctx.task_status else task.status.value
    header_lines = [
        "[Hub Task Result]",
        f"Task: {task.id}",
        f"Title: {task.title[:200]}",
        f"Task Status: {status_label}",
    ]
    if task.worktree_branch:
        header_lines.append(f"Branch: {task.worktree_branch}")
    header_lines.append(f"Review: {review_outcome}")
    if task_ctx and task_ctx.approval_hint:
        header_lines.append(f"Approval: {task_ctx.approval_hint}")
    body = (summary_text or "").strip()[:1600] or f"Task {task.id} converged ({review_outcome})."
    closing = (
        "Task was auto-accepted and closed after independent blind review passed; "
        "follow up only if additional work is needed."
        if is_auto_accepted
        else "Review the delivery outcome above and accept or follow up as needed."
    )
    message = "\n".join(header_lines) + f"\n\n{body}\n\n" + closing
    try:
        await notify_fn(
            source_tab_id,
            subagent_id=f"task:{task.id}",
            subagent_name=task.title[:160],
            turn_id=f"task-cycle-{task.review_cycle}",
            source_tab_id=worker.tab_id if worker else None,
            call_id=call_id,
            message=message,
            label=(
                f"Task (auto-accepted): {task.title[:120]}"
                if is_auto_accepted
                else f"Task ({review_outcome}): {task.title[:120]}"
            ),
            status=task.status.value,
            provider=task.agent_type.value,
            model=task.model,
            summary=body[:240],
        )
        return "queued"
    except Exception as exc:
        raw_status = getattr(exc, "status", getattr(exc, "status_code", None))
        if raw_status in {404, 409}:
            return "skipped"
        logger.debug(
            "Failed to notify source tab %s for task %s: %s",
            source_tab_id,
            task.id,
            exc,
        )
        return "failed"
