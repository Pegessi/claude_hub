"""Pure ownership, approval, liveness, and projection predicates for Subagent-Task lifecycle."""

from __future__ import annotations

from typing import Any, Callable, Optional, Tuple

from ...models import (
    AgentReportState,
    WorkspaceTask,
    WorkspaceTaskMode,
    WorkspaceTaskStatus,
)
from ...models.schemas import (
    TaskExecutionControl,
    TaskOwnerState,
)
from ...models.subagent import (
    Subagent,
    SubagentSummary,
    SubagentTurn,
    SubagentTurnStatus,
)
from ._state import (
    _ACTIVE_DELIVERY_TASK_STATUSES,
    _TERMINAL_TASK_STATUSES,
    TaskWakeupContext,
    _has_active_running_turn,
    _lookup_subagent_service,
    _lookup_task,
    _pending_followup_reservations,
    _pending_task_reservations,
    get_workspace_manager,
)


def active_subagent_blocking_reason(
    task: WorkspaceTask,
    *,
    wm: Any = None,
) -> Optional[str]:
    """Return a non-empty reason if an active Subagent, review, or reservation owns ``task``."""
    if _pending_task_reservations.get(task.id) is not None:
        return f"Task {task.id} is currently being bound by a subagent"
    if _pending_followup_reservations.get(task.id) is not None:
        return f"Task {task.id} currently has a subagent continuation/follow-up in progress"
    if not task.subagent_id:
        return None
    if wm is not None and getattr(wm, "_subagent_review_is_active", lambda _t: False)(task):
        return (
            f"Task {task.id} currently has an active blind review in progress; "
            "wait for review completion or cancel/abort the task first"
        )
    service = _lookup_subagent_service()
    if service is None:
        return None
    if task.subagent_id in getattr(service, "_creating_subagent_ids", set()):
        return f"Task {task.id} is currently starting subagent {task.subagent_id}"
    record = getattr(service, "_subagents", {}).get(task.subagent_id)
    if record is None or record.closed or record.task_id != task.id:
        return None
    if (
        record.task_execution_epoch is not None
        and task.execution_epoch != record.task_execution_epoch
    ):
        return None
    if (
        _has_active_running_turn(service, record)
        or (
            record.id in getattr(service, "_finalizing_turns", {})
            and task.status in _ACTIVE_DELIVERY_TASK_STATUSES
        )
        or any(t.status == SubagentTurnStatus.RUNNING for t in record.turns)
        or (task.status in _ACTIVE_DELIVERY_TASK_STATUSES and task.session_id is None)
    ):
        return (
            f"Task {task.id} is actively executing under subagent {record.id}; "
            "cancel or abort the task before reassigning or resetting its status"
        )
    return None


def is_task_active(task: Optional[WorkspaceTask]) -> bool:
    """Return True while the linked WorkspaceTask is non-terminal and not aborted."""
    if task is None:
        return False
    if task.status in _TERMINAL_TASK_STATUSES:
        return False
    if task.manual_aborted_at is not None:
        return False
    return True


def has_current_cycle_review_evidence(
    task: Optional[WorkspaceTask],
    *,
    wm: Any = None,
) -> bool:
    """Return True when a REVIEWED task has genuine current-cycle review pass/skip evidence."""
    if task is None:
        return False
    if task.task_mode != WorkspaceTaskMode.REVIEWED:
        return True
    if task.review_skipped_at is not None:
        return True
    if not (
        task.human_acceptance_requested_at is not None
        and task.reviewed_cycle >= task.review_cycle
        and task.review_completed_at is not None
    ):
        return False
    if wm is None:
        try:
            wm = get_workspace_manager()
        except Exception:
            wm = None
    reports = getattr(wm, "reports", None) if wm is not None else None
    if isinstance(reports, dict):
        verdict_reports = [
            r
            for r in reports.values()
            if r.task_id == task.id
            and r.review_cycle == task.review_cycle
            and r.state
            in {
                AgentReportState.REVIEW_PASSED,
                AgentReportState.REVIEW_FAILED,
                AgentReportState.REVIEW_NEEDS_INPUT,
            }
        ]
        if not verdict_reports:
            return False
        verdict_reports.sort(key=lambda r: r.created_at, reverse=True)
        return bool(verdict_reports[0].state == AgentReportState.REVIEW_PASSED)
    return True


def is_task_pending_approval(task: Optional[WorkspaceTask]) -> bool:
    """Canonical Pending Approval predicate matching ``task_lifecycle.py``.

    Only a review pass (``human_acceptance_requested_at``) or an explicit review
    skip (``review_skipped_at``) enters AWAITING_ACCEPTANCE. Blocked verdicts
    (``REVIEW_FAILED`` / ``REVIEW_NEEDS_INPUT``) set ``review_completed_at``
    with ``human_acceptance_requested_at=None`` and are NOT pending approval.
    """
    if task is None:
        return False
    return task.status == WorkspaceTaskStatus.REVIEW and (
        task.human_acceptance_requested_at is not None or task.review_skipped_at is not None
    )


def is_task_review_in_flight(wm: Any, task: Optional[WorkspaceTask]) -> bool:
    if task is None or task.status != WorkspaceTaskStatus.REVIEW:
        return False
    if getattr(wm, "_subagent_review_is_active", lambda _t: False)(task):
        return True
    return task.review_requested_at is not None and task.review_completed_at is None


def should_exempt_parent_retirement(
    record: Subagent,
    *,
    task_lookup: Optional[Callable[[str], Optional[WorkspaceTask]]] = None,
) -> bool:
    """Hook 1 predicate: survive parent Chat archive/delete while owning an active Task."""
    if not record.task_id or record.closed:
        return False
    task = _lookup_task(record.task_id, task_lookup)
    if (
        task is None
        or task.subagent_id != record.id
        or task.execution_control != TaskExecutionControl.WORKSPACE
        or task.session_id is not None
        or (
            record.task_execution_epoch is not None
            and task.execution_epoch != record.task_execution_epoch
        )
    ):
        return False
    return is_task_active(task)


def should_keep_open_for_linked_task(
    record: Subagent,
    *,
    task_lookup: Optional[Callable[[str], Optional[WorkspaceTask]]] = None,
) -> bool:
    """Keep a task-linked subagent open for blind-review rework and acceptance."""
    return should_exempt_parent_retirement(record, task_lookup=task_lookup)


def subagent_owner_state_for_task(task: WorkspaceTask) -> Optional[TaskOwnerState]:
    """Observe the live state of ``task.subagent_id`` for TaskLifecycle/Liveness."""
    if not task.subagent_id:
        return None
    service = _lookup_subagent_service()
    if service is None:
        return TaskOwnerState.UNKNOWN
    record = getattr(service, "_subagents", {}).get(task.subagent_id)
    if record is None or record.closed:
        return TaskOwnerState.GONE
    finalizing = getattr(service, "_finalizing_turns", {})
    if record.id in finalizing and task.status in _ACTIVE_DELIVERY_TASK_STATUSES:
        return TaskOwnerState.ACTIVE
    running_tasks = getattr(service, "_tasks", {})
    for turn in reversed(record.turns):
        if turn.status == SubagentTurnStatus.RUNNING and turn.turn_id in running_tasks:
            return TaskOwnerState.ACTIVE
    return TaskOwnerState.IDLE


def is_subagent_running_for_task(task: WorkspaceTask) -> bool:
    return subagent_owner_state_for_task(task) == TaskOwnerState.ACTIVE


def subagent_liveness_flags(
    task: WorkspaceTask,
    reviewing: bool,
    review_active: bool,
    active: bool,
    dead: bool,
) -> Tuple[bool, bool]:
    """Resolve ``(active, dead)`` flags for subagent-reviewed or subagent-backed Tasks."""
    if reviewing and review_active:
        return True, False
    if not reviewing and task.session_id is None and task.subagent_id:
        sub_state = subagent_owner_state_for_task(task)
        if sub_state == TaskOwnerState.ACTIVE:
            return True, False
        if sub_state == TaskOwnerState.IDLE:
            return False, False
        if sub_state == TaskOwnerState.GONE:
            return active, True
    return active, dead


def project_subagent_task_fields(
    summary: SubagentSummary,
    *,
    task_lookup: Optional[Callable[[str], Optional[WorkspaceTask]]] = None,
) -> SubagentSummary:
    """Overlay live WorkspaceTask status and pending_approval onto SubagentSummary."""
    if not summary.task_id:
        return summary
    task = _lookup_task(summary.task_id, task_lookup)
    if task is None:
        return summary
    workspace_name = summary.workspace_name
    if not workspace_name:
        try:
            wm = get_workspace_manager()
            ws = getattr(wm, "workspaces", {}).get(task.workspace_id)
            if ws is not None:
                workspace_name = ws.name
        except Exception:
            workspace_name = summary.workspace_name
    return summary.model_copy(
        update={
            "workspace_id": summary.workspace_id or task.workspace_id,
            "workspace_name": workspace_name,
            "worktree_path": task.worktree_path or summary.worktree_path,
            "worktree_branch": task.worktree_branch or summary.worktree_branch,
            "task_status": task.status.value,
            "pending_approval": (
                is_task_pending_approval(task)
                and has_current_cycle_review_evidence(task)
                and task.subagent_id == summary.id
                and task.execution_control == TaskExecutionControl.WORKSPACE
                and task.session_id is None
            ),
        }
    )


def build_task_wakeup_context(
    task: Optional[WorkspaceTask],
    *,
    subagent_id: Optional[str] = None,
    review_outcome: Optional[str] = None,
    worktree_branch: Optional[str] = None,
) -> Optional[TaskWakeupContext]:
    if task is None:
        return None
    pending = is_task_pending_approval(task)
    branch = task.worktree_branch or worktree_branch
    outcome = review_outcome
    if outcome is None:
        if task.status == WorkspaceTaskStatus.DONE:
            outcome = "skipped" if task.review_skipped_at is not None else "passed"
        elif task.status == WorkspaceTaskStatus.FAILED:
            outcome = "blocked"
        elif task.review_skipped_at is not None:
            outcome = "skipped"
        elif task.human_acceptance_requested_at is not None:
            outcome = "passed"
        elif task.review_completed_at is not None:
            outcome = "blocked"
    is_auto_accepted = (
        task.status == WorkspaceTaskStatus.DONE
        and task.closed_reason == "auto_accepted_on_review_pass"
    )
    task_status_label = "done (auto-accepted)" if is_auto_accepted else task.status.value
    approval_hint: Optional[str] = None
    if pending and outcome != "blocked":
        if subagent_id:
            approval_hint = (
                f"pending_approval (review in Pending Approvals or POST "
                f"/api/subagents/{subagent_id}/accept-task)"
            )
        else:
            approval_hint = f"pending_approval (review and accept task {task.id})"
    elif outcome == "blocked":
        approval_hint = f"blocked (inspect findings or abort/reopen task {task.id})"
    return TaskWakeupContext(
        task_id=task.id,
        task_title=task.title,
        task_status=task_status_label,
        worktree_branch=branch,
        review_outcome=outcome,
        pending_approval=pending and outcome != "blocked",
        subagent_id=subagent_id,
        approval_hint=approval_hint,
    )


def _task_fence_matches(
    live: Optional[WorkspaceTask],
    record: Subagent,
    *,
    expected_cycle: Optional[int] = None,
    allowed_statuses: Optional[frozenset[WorkspaceTaskStatus]] = None,
    allow_closed: bool = False,
) -> bool:
    if live is None:
        return False
    if not allow_closed and record.closed:
        return False
    if live.subagent_id != record.id:
        return False
    if live.execution_control != TaskExecutionControl.WORKSPACE:
        return False
    if live.session_id is not None:
        return False
    if (
        record.task_execution_epoch is not None
        and live.execution_epoch != record.task_execution_epoch
    ):
        return False
    if expected_cycle is not None and live.review_cycle != expected_cycle:
        return False
    if live.manual_aborted_at is not None or live.status == WorkspaceTaskStatus.DONE:
        return False
    if allowed_statuses is not None and live.status not in allowed_statuses:
        return False
    return True


def _is_latest_turn_for_record(record: Subagent, turn: SubagentTurn) -> bool:
    return (
        bool(record.turns)
        and record.turns[-1].turn_id == turn.turn_id
        and not any(t.status == SubagentTurnStatus.RUNNING for t in record.turns)
    )
