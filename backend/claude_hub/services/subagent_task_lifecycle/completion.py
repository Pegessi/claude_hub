"""Hook 2: turn completion, blind-review gating, startup orphan recovery, and convergence wakeup."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Dict, Optional, Tuple, cast

from ...models import (
    AgentReport,
    AgentReportState,
    ExecutionTarget,
    ReviewDecision,
    WorkspaceTask,
    WorkspaceTaskMode,
    WorkspaceTaskStatus,
)
from ...models.schemas import (
    TaskExecutionControl,
    TaskProgressSnapshot,
    TaskProgressState,
)
from ...models.subagent import (
    Subagent,
    SubagentTurn,
    SubagentTurnStatus,
)
from ..subagent_parent_notify import (
    subagent_summary_text,
)
from ..task_transitions import apply_task_update
from ._state import (
    _ACTIVE_DELIVERY_TASK_STATUSES,
    _CONVERGENCE_DEDUPE_MAX,
    WorkspaceSavePostCommitError,
    _bridge_subagent_report_event,
    _claim_convergence_cycle,
    _handle_failed_review_start,
    _has_active_running_turn,
    _lookup_subagent_service,
    _mark_convergence_delivered,
    _now_for_manager,
    _pkg_attr,
    _recovered_review_source_fallbacks,
    _release_convergence_claim,
    _save_workspace_or_restore,
    _snapshot_workspace,
    _wake_report_consumers,
    get_workspace_manager,
    logger,
)
from .binding import (
    collect_git_delivery_snapshot,
)
from .predicates import (
    _is_latest_turn_for_record,
    _task_fence_matches,
    is_task_pending_approval,
    is_task_review_in_flight,
)
from .wakeup import (
    _deliver_standalone_task_source_wakeup,
    _deliver_subagent_task_wakeup,
    _turn_for_review_cycle,
)


async def on_subagent_turn_finished(
    service: Any,
    record: Subagent,
    turn: SubagentTurn,
    *,
    from_task_sync: bool = False,
) -> bool:
    """Coordinate WorkspaceTask state and parent notification after a Subagent turn ends.

    Returns ``True`` when this coordinator owns parent notification (deferring
    or completing it directly), so ``SubagentService._execute`` skips its
    ordinary plain-subagent wakeup path.
    """
    if not record.task_id or service._shutting_down:
        return False

    wm = get_workspace_manager()
    task = wm.tasks.get(record.task_id)
    if task is None:
        # Linked task was deleted out-of-band; never leak a misleading plain wakeup.
        if turn.parent_notify_status == "pending":
            turn.parent_notify_status = "skipped"
            turn.parent_notify_error = "Linked WorkspaceTask was deleted"
        return True
    if task.status == WorkspaceTaskStatus.DONE or task.manual_aborted_at is not None:
        return True
    if task.subagent_id != record.id:
        return True

    if turn.status == SubagentTurnStatus.CANCELLED:
        if (
            from_task_sync
            or record.closed
            or record.id in getattr(service, "_closing", set())
            or not _is_latest_turn_for_record(record, turn)
        ):
            return True
        await _pkg_attr("_mark_task_failed_from_subagent", _mark_task_failed_from_subagent)(
            wm,
            record,
            task.id,
            reason=f"Linked subagent {record.id} turn cancelled before delivery",
            expected_cycle=turn.task_review_cycle,
            allowed_statuses=_ACTIVE_DELIVERY_TASK_STATUSES,
            allow_closed=False,
        )
        return True

    if turn.status in {SubagentTurnStatus.FAILED, SubagentTurnStatus.TIMEOUT}:
        if (
            record.closed
            or record.id in getattr(service, "_closing", set())
            or not _is_latest_turn_for_record(record, turn)
        ):
            return True
        reason = (turn.error or f"Subagent turn {turn.status.value}").strip()
        updated_task = await _pkg_attr(
            "_mark_task_failed_from_subagent", _mark_task_failed_from_subagent
        )(
            wm,
            record,
            task.id,
            reason=reason,
            expected_cycle=turn.task_review_cycle,
            allowed_statuses=_ACTIVE_DELIVERY_TASK_STATUSES,
            allow_closed=False,
        )
        claim_token = (
            _claim_convergence_cycle(updated_task.id, updated_task.review_cycle)
            if updated_task is not None
            else None
        )
        if updated_task is not None and claim_token is not None:
            outcome = await _deliver_subagent_task_wakeup(
                service,
                record,
                turn,
                task=updated_task,
                review_outcome="blocked",
                review_summary=reason[:800],
                call_id=f"subagent-task-converged:{updated_task.id}:{updated_task.review_cycle}",
                claim_token=claim_token,
            )
            if outcome in {"queued", "delivered", "skipped"}:
                _mark_convergence_delivered(updated_task.id, updated_task.review_cycle)
            else:
                _release_convergence_claim(updated_task.id, updated_task.review_cycle, claim_token)
        return True

    if turn.status != SubagentTurnStatus.COMPLETED:
        return False

    # Turn COMPLETED: collect git snapshot outside lock, then fence strictly under lock.
    git_snap = await _pkg_attr("collect_git_delivery_snapshot", collect_git_delivery_snapshot)(
        record.worktree_path or record.cwd
    )
    now = _now_for_manager(wm)
    live_task: Optional[WorkspaceTask] = None
    launch_blind_review = False
    convergence_outcome = "skipped"
    wake_targets: set[Tuple[str, str]] = set()

    async with wm.workspace_mutation_lock(task.workspace_id):
        if record.closed or record.id in getattr(service, "_closing", set()):
            # Worker closed while git snapshot ran; never resurrect a failed/closed delivery.
            return True
        if not _is_latest_turn_for_record(record, turn):
            # A newer turn was started on this subagent; discard this obsolete completion.
            return True
        live = wm.tasks.get(record.task_id)
        if not _task_fence_matches(
            live,
            record,
            expected_cycle=turn.task_review_cycle,
            allowed_statuses=frozenset({WorkspaceTaskStatus.WORKING}),
            allow_closed=False,
        ):
            return True
        assert live is not None
        workspace = wm.workspaces.get(live.workspace_id)
        if workspace is None:
            return True

        ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
        summary_line = subagent_summary_text(turn.final_text) or "Subagent turn completed."
        progress = TaskProgressSnapshot(
            state=TaskProgressState.COMPLETED,
            summary=summary_line[:1800],
            validation=(
                f"git branch={git_snap.branch or live.worktree_branch or 'n/a'} "
                f"head={git_snap.head_sha or 'n/a'} dirty={git_snap.dirty_count}"
                if (git_snap.branch or git_snap.head_sha)
                else None
            ),
            call_id=f"subagent-turn:{record.id}:{turn.turn_id}",
            execution_epoch=live.execution_epoch,
            reported_at=now,
        )
        is_reviewed = live.task_mode == WorkspaceTaskMode.REVIEWED
        report_msg = (turn.final_text or "Subagent turn completed.").strip()
        if git_snap.diff_stat:
            report_msg = f"{report_msg}\n\nGit diff stat:\n{git_snap.diff_stat}".strip()
        report = AgentReport(
            id=str(uuid.uuid4()),
            workspace_id=live.workspace_id,
            task_id=live.id,
            session_id=f"subagent:{record.id}",
            state=AgentReportState.COMPLETED,
            message=report_msg[:16000],
            changed_files=list(git_snap.changed_files),
            validation=progress.validation,
            review_decision=ReviewDecision.REQUEST if is_reviewed else ReviewDecision.SKIP,
            review_reason=(
                "Subagent turn completed; requesting independent blind review."
                if is_reviewed
                else "Direct task mode; blind review skipped."
            ),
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

        base_update: Dict[str, Any] = {
            "latest_progress": progress,
            "progress_revision": live.progress_revision + 1,
            "worktree_branch": live.worktree_branch or git_snap.branch,
            "updated_at": now,
        }
        if git_snap.branch and not record.worktree_branch:
            record.worktree_branch = git_snap.branch

        if is_reviewed:
            wm.tasks[live.id] = apply_task_update(live, base_update, cause="report")
            live_task = wm.tasks[live.id]
            if (
                workspace.target == ExecutionTarget.LOCAL
                and wm._get_live_subagent_service() is not None
            ):
                if record.parent_tab_id and turn.notify_parent != "never":
                    turn.parent_notify_status = "pending"
                try:
                    wm._start_subagent_task_review(workspace, live_task, report)
                except BaseException as rev_exc:
                    resumed_review, blocked_review_task = _handle_failed_review_start(
                        wm,
                        workspace,
                        live_task,
                        report,
                        ws_snapshot,
                        error=rev_exc,
                    )
                    if resumed_review:
                        live_task = wm.tasks[live.id]
                        launch_blind_review = True
                    elif blocked_review_task is not None:
                        live_task = blocked_review_task
                        convergence_outcome = "blocked"
                        launch_blind_review = False
                    else:
                        raise
                else:
                    live_task = wm.tasks[live.id]
                    launch_blind_review = True
            else:
                # Fail closed: never grant approval eligibility when blind review could not run.
                wm.tasks[live.id] = apply_task_update(
                    live_task,
                    {
                        "status": WorkspaceTaskStatus.REVIEW,
                        "reviewed_at": now,
                        "review_requested_at": None,
                        "review_completed_at": now,
                        "review_skipped_at": None,
                        "review_skip_reason": None,
                        "human_acceptance_requested_at": None,
                        "failure_reason": (
                            "Independent blind review service unavailable; manual review or "
                            "continuation required before approval."
                        ),
                        "updated_at": now,
                    },
                    cause="review_request",
                )
                live_task = wm.tasks[live.id]
                convergence_outcome = "blocked"
                try:
                    _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
                except WorkspaceSavePostCommitError:
                    logger.warning(
                        "Post-commit save error after blocked review fallback task_id=%s; "
                        "continuing convergence wakeup",
                        live.id,
                        exc_info=True,
                    )
        else:
            wm.tasks[live.id] = apply_task_update(
                live,
                {
                    **base_update,
                    "status": WorkspaceTaskStatus.REVIEW,
                    "reviewed_at": now,
                    "review_skipped_at": now,
                    "review_skip_reason": "Direct task mode (blind review skipped).",
                    "human_acceptance_requested_at": now,
                },
                cause="report",
            )
            live_task = wm.tasks[live.id]
            convergence_outcome = "skipped"
            try:
                _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
            except WorkspaceSavePostCommitError:
                logger.warning(
                    "Post-commit save error after direct completion task_id=%s; "
                    "continuing convergence wakeup",
                    live.id,
                    exc_info=True,
                )

    # Task has now left WORKING under the workspace lock; release finalization
    # admission guard so immediate blind-review rework or follow-up turns on the
    # new REVIEW cycle can proceed cleanly.
    finalizing = getattr(service, "_finalizing_turns", None)
    if isinstance(finalizing, dict) and finalizing.get(record.id) == turn.turn_id:
        finalizing.pop(record.id, None)

    _wake_report_consumers(wm, wake_targets)

    if launch_blind_review:
        await service._save()
        return True

    claim_token = (
        _claim_convergence_cycle(live_task.id, live_task.review_cycle)
        if live_task is not None
        else None
    )
    if live_task is not None and claim_token is not None:
        outcome = await _deliver_subagent_task_wakeup(
            service,
            record,
            turn,
            task=live_task,
            review_outcome=convergence_outcome,
            review_summary=(live_task.failure_reason if convergence_outcome == "blocked" else None),
            call_id=f"subagent-task-converged:{live_task.id}:{live_task.review_cycle}",
            claim_token=claim_token,
        )
        if outcome in {"queued", "delivered", "skipped"}:
            _mark_convergence_delivered(live_task.id, live_task.review_cycle)
        else:
            _release_convergence_claim(live_task.id, live_task.review_cycle, claim_token)
    return True


async def _mark_task_failed_from_subagent(
    wm: Any,
    record: Subagent,
    task_id: str,
    *,
    reason: str,
    expected_cycle: Optional[int] = None,
    allowed_statuses: Optional[frozenset[WorkspaceTaskStatus]] = None,
    allow_closed: bool = False,
) -> Optional[WorkspaceTask]:
    task = wm.tasks.get(task_id)
    if task is None:
        return None
    wake_targets: set[Tuple[str, str]] = set()
    updated_task: Optional[WorkspaceTask] = None
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(task_id)
        if not _task_fence_matches(
            live,
            record,
            expected_cycle=expected_cycle,
            allowed_statuses=allowed_statuses,
            allow_closed=allow_closed,
        ):
            return None
        assert live is not None
        if live.status == WorkspaceTaskStatus.FAILED:
            return cast(WorkspaceTask, live)
        ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
        now = _now_for_manager(wm)
        report = AgentReport(
            id=str(uuid.uuid4()),
            workspace_id=live.workspace_id,
            task_id=live.id,
            session_id=f"subagent:{record.id}",
            state=AgentReportState.FAILED,
            message=reason[:8000],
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
            "failure_reason": reason[:2000],
            "review_session_id": None,
            "updated_at": now,
        }
        if live.review_requested_at is not None and live.review_completed_at is None:
            fail_update["review_completed_at"] = now
        wm.tasks[live.id] = apply_task_update(
            live,
            fail_update,
            cause="runtime_failure",
        )
        try:
            _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
        except WorkspaceSavePostCommitError:
            logger.warning(
                "Post-commit save error after FAILED task transition task_id=%s; "
                "continuing convergence wakeup",
                live.id,
                exc_info=True,
            )
        updated_task = cast(WorkspaceTask, wm.tasks[live.id])
    _wake_report_consumers(wm, wake_targets)
    return updated_task


async def reconcile_task_after_coordination_failure(
    service: Any,
    record: Subagent,
    turn: SubagentTurn,
    *,
    error: str,
    from_task_sync: bool = False,
) -> None:
    """Reconcile a linked WORKING Task to FAILED when post-turn coordination raises."""
    if not record.task_id or getattr(service, "_shutting_down", False):
        return
    if (
        (from_task_sync and turn.status == SubagentTurnStatus.CANCELLED)
        or record.closed
        or record.id in getattr(service, "_closing", set())
        or not _is_latest_turn_for_record(record, turn)
    ):
        return
    try:
        wm = get_workspace_manager()
    except Exception:
        if turn.parent_notify_status in {None, "pending"} and record.parent_tab_id:
            turn.parent_notify_status = "failed"
            turn.parent_notify_error = f"Task lifecycle coordination failed: {error}"[:500]
        return

    live = wm.tasks.get(record.task_id)
    if live is None:
        return
    # If a REVIEW task was committed with review_requested_at set but no reviewer coroutine
    # is running, transition it to blocked REVIEW + blocked wakeup rather than stranding it.
    review_active_fn = getattr(wm, "_subagent_review_is_active", lambda _t: False)
    if (
        live.status == WorkspaceTaskStatus.REVIEW
        and live.review_requested_at is not None
        and live.review_completed_at is None
        and live.review_session_id is None
        and not review_active_fn(live)
    ):
        blocked_task: Optional[WorkspaceTask] = None
        async with wm.workspace_mutation_lock(live.workspace_id):
            cur = wm.tasks.get(record.task_id)
            if (
                _task_fence_matches(
                    cur,
                    record,
                    expected_cycle=turn.task_review_cycle,
                    allowed_statuses=frozenset({WorkspaceTaskStatus.REVIEW}),
                    allow_closed=False,
                )
                and cur is not None
                and cur.review_requested_at is not None
                and cur.review_completed_at is None
                and cur.review_session_id is None
                and not review_active_fn(cur)
            ):
                ws_snap = _snapshot_workspace(wm, cur.workspace_id)
                now = _now_for_manager(wm)
                reason = f"Blind review did not start after coordination failure: {error}"
                wm.tasks[cur.id] = apply_task_update(
                    cur,
                    {
                        "review_requested_at": None,
                        "review_completed_at": now,
                        "human_acceptance_requested_at": None,
                        "failure_reason": reason[:2000],
                        "updated_at": now,
                    },
                    cause="review_request",
                )
                try:
                    _save_workspace_or_restore(wm, cur.workspace_id, ws_snap)
                except WorkspaceSavePostCommitError:
                    pass
                except Exception:
                    logger.exception(
                        "Failed to persist blocked review after coordination failure task_id=%s",
                        cur.id,
                    )
                blocked_task = cast(WorkspaceTask, wm.tasks[cur.id])
        claim_token = (
            _claim_convergence_cycle(blocked_task.id, blocked_task.review_cycle)
            if blocked_task is not None
            else None
        )
        if blocked_task is not None and claim_token is not None:
            try:
                outcome = await _deliver_subagent_task_wakeup(
                    service,
                    record,
                    turn,
                    task=blocked_task,
                    review_outcome="blocked",
                    review_summary=(blocked_task.failure_reason or error)[:800],
                    call_id=f"subagent-task-converged:{blocked_task.id}:{blocked_task.review_cycle}",
                    claim_token=claim_token,
                )
            except Exception:
                _release_convergence_claim(blocked_task.id, blocked_task.review_cycle, claim_token)
                logger.exception(
                    "Failed to deliver blocked review wakeup task_id=%s", blocked_task.id
                )
            else:
                if outcome in {"queued", "delivered", "skipped"}:
                    _mark_convergence_delivered(blocked_task.id, blocked_task.review_cycle)
                else:
                    _release_convergence_claim(
                        blocked_task.id, blocked_task.review_cycle, claim_token
                    )
        return
    # If the task already left active delivery states (e.g. blind review is actively running
    # before a late service._save() failure), do not clobber the live task or notify state.
    if live.status not in _ACTIVE_DELIVERY_TASK_STATUSES:
        return

    reason = f"Task lifecycle coordination failed after turn {turn.turn_id}: {error}"
    updated_task: Optional[WorkspaceTask] = None
    for attempt in range(2):
        try:
            updated_task = await _pkg_attr(
                "_mark_task_failed_from_subagent", _mark_task_failed_from_subagent
            )(
                wm,
                record,
                record.task_id,
                reason=reason,
                expected_cycle=turn.task_review_cycle,
                allowed_statuses=_ACTIVE_DELIVERY_TASK_STATUSES,
                allow_closed=False,
            )
            break
        except OSError:
            if attempt == 0:
                await asyncio.sleep(0.05)
                continue
            logger.exception(
                "Could not reconcile linked WorkspaceTask %s after coordination failure",
                record.task_id,
            )
        except Exception:
            logger.exception(
                "Could not reconcile linked WorkspaceTask %s after coordination failure",
                record.task_id,
            )
            break

    if updated_task is not None:
        claim_token = (
            _claim_convergence_cycle(updated_task.id, updated_task.review_cycle)
            if turn.status != SubagentTurnStatus.CANCELLED
            else None
        )
        if claim_token is not None:
            try:
                outcome = await _deliver_subagent_task_wakeup(
                    service,
                    record,
                    turn,
                    task=updated_task,
                    review_outcome="blocked",
                    review_summary=reason[:800],
                    call_id=f"subagent-task-converged:{updated_task.id}:{updated_task.review_cycle}",
                    claim_token=claim_token,
                )
            except Exception:
                _release_convergence_claim(updated_task.id, updated_task.review_cycle, claim_token)
                logger.exception(
                    "Failed to deliver blocked wakeup after coordination failure task_id=%s",
                    updated_task.id,
                )
            else:
                if outcome in {"queued", "delivered", "skipped"}:
                    _mark_convergence_delivered(updated_task.id, updated_task.review_cycle)
                else:
                    _release_convergence_claim(
                        updated_task.id, updated_task.review_cycle, claim_token
                    )
        return

    latest = wm.tasks.get(record.task_id)
    if (
        latest is not None
        and latest.status in _ACTIVE_DELIVERY_TASK_STATUSES
        and turn.parent_notify_status in {None, "pending"}
        and record.parent_tab_id
    ):
        turn.parent_notify_status = "failed"
        turn.parent_notify_error = f"Task lifecycle coordination failed: {error}"[:500]


async def on_subagent_interrupted(record: Subagent, *, reason: str) -> None:
    """Reconcile a linked WORKING Task when Claude Hub restarts or shuts down mid-turn."""
    if not record.task_id:
        return
    try:
        wm = get_workspace_manager()
    except Exception:
        return
    await _pkg_attr("_mark_task_failed_from_subagent", _mark_task_failed_from_subagent)(
        wm,
        record,
        record.task_id,
        reason=reason,
        allowed_statuses=_ACTIVE_DELIVERY_TASK_STATUSES,
    )


async def recover_orphaned_subagent_tasks_on_startup(service: Any) -> None:
    """Recover sessionless subagent-linked Tasks stranded by an unplanned crash/restart."""
    try:
        wm = get_workspace_manager()
    except Exception:
        return
    tasks = getattr(wm, "tasks", None)
    if not isinstance(tasks, dict):
        return

    subagents_map = getattr(service, "_subagents", {})
    for snapshot_task in list(tasks.values()):
        if (
            not snapshot_task.subagent_id
            or snapshot_task.session_id is not None
            or snapshot_task.execution_control != TaskExecutionControl.WORKSPACE
            or snapshot_task.manual_aborted_at is not None
        ):
            continue

        # Case 1: Orphaned active delivery Task (missing/closed/idle subagent record).
        if snapshot_task.status in _ACTIVE_DELIVERY_TASK_STATUSES:
            rec = subagents_map.get(snapshot_task.subagent_id)
            if rec is not None and not rec.closed and _has_active_running_turn(service, rec):
                continue
            wake_targets: set[Tuple[str, str]] = set()
            async with wm.workspace_mutation_lock(snapshot_task.workspace_id):
                live = wm.tasks.get(snapshot_task.id)
                if (
                    live is None
                    or live.subagent_id != snapshot_task.subagent_id
                    or live.session_id is not None
                    or live.execution_control != TaskExecutionControl.WORKSPACE
                    or live.manual_aborted_at is not None
                    or live.status not in _ACTIVE_DELIVERY_TASK_STATUSES
                ):
                    continue
                ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
                now = _now_for_manager(wm)
                reason = (
                    f"Linked subagent {live.subagent_id} was missing or interrupted across "
                    "Claude Hub restart"
                )
                report = AgentReport(
                    id=str(uuid.uuid4()),
                    workspace_id=live.workspace_id,
                    task_id=live.id,
                    session_id=f"subagent:{live.subagent_id}",
                    state=AgentReportState.FAILED,
                    message=reason,
                    review_cycle=live.review_cycle,
                    created_at=now,
                )
                wm.reports[report.id] = report
                bridge_wake = _bridge_subagent_report_event(
                    wm,
                    report,
                    subagent_id=live.subagent_id,
                    agent_type=live.agent_type,
                    tab_id=(rec.tab_id if rec is not None else None),
                    cwd=live.worktree_path or live.cwd or "",
                    now=now,
                )
                if bridge_wake is not None:
                    wake_targets.add(bridge_wake)
                wm.tasks[live.id] = apply_task_update(
                    live,
                    {
                        "status": WorkspaceTaskStatus.FAILED,
                        "failed_at": now,
                        "failure_reason": reason,
                        "review_session_id": None,
                        "updated_at": now,
                    },
                    cause="runtime_failure",
                )
                _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
            _wake_report_consumers(wm, wake_targets)
            continue

        # Case 2: Orphaned in-flight blind review lost to an unplanned restart.
        review_active_fn = getattr(wm, "_subagent_review_is_active", lambda _t: False)
        if (
            snapshot_task.status == WorkspaceTaskStatus.REVIEW
            and snapshot_task.review_requested_at is not None
            and snapshot_task.review_completed_at is None
            and snapshot_task.review_session_id is None
            and not review_active_fn(snapshot_task)
        ):
            rec = subagents_map.get(snapshot_task.subagent_id)
            workspace = wm.workspaces.get(snapshot_task.workspace_id)
            cycle_reports = [
                r
                for r in wm.reports.values()
                if r.task_id == snapshot_task.id
                and r.state in {AgentReportState.COMPLETED, AgentReportState.READY_FOR_REVIEW}
                and r.review_cycle == snapshot_task.review_cycle
            ]
            cycle_reports.sort(key=lambda r: r.created_at, reverse=True)
            trigger_report = cycle_reports[0] if cycle_reports else None

            rescheduled = False
            blocked_task: Optional[WorkspaceTask] = None
            restored_notify = False
            async with wm.workspace_mutation_lock(snapshot_task.workspace_id):
                live = wm.tasks.get(snapshot_task.id)
                if (
                    live is None
                    or live.subagent_id != snapshot_task.subagent_id
                    or live.session_id is not None
                    or live.execution_control != TaskExecutionControl.WORKSPACE
                    or live.manual_aborted_at is not None
                    or live.status != WorkspaceTaskStatus.REVIEW
                    or live.review_requested_at is None
                    or live.review_completed_at is not None
                    or live.review_session_id is not None
                    or review_active_fn(live)
                ):
                    continue
                if (
                    workspace is not None
                    and workspace.target == ExecutionTarget.LOCAL
                    and trigger_report is not None
                    and wm._get_live_subagent_service() is not None
                ):
                    try:
                        lessons = wm._lesson_context_payload(
                            workspace, f"{live.title}\n{live.prompt}\n{trigger_report.message}"
                        )
                        recovery_restart_id = f"recovery-{uuid.uuid4().hex[:12]}"
                        wm._schedule_blind_review(
                            workspace,
                            live,
                            trigger_report,
                            lessons,
                            restart_id=recovery_restart_id,
                        )
                        rescheduled = True
                    except Exception:
                        logger.exception(
                            "Failed to reschedule interrupted blind review for task %s", live.id
                        )
                if rescheduled and rec is None and live.subagent_id:
                    if len(_recovered_review_source_fallbacks) >= _CONVERGENCE_DEDUPE_MAX:
                        _recovered_review_source_fallbacks.clear()
                    _recovered_review_source_fallbacks.add(
                        (live.id, live.review_cycle, live.execution_epoch, live.subagent_id)
                    )
                elif rescheduled and rec is not None and rec.task_id == live.id:
                    turn = _turn_for_review_cycle(rec, live.review_cycle)
                    if (
                        turn is not None
                        and turn.notify_parent != "never"
                        and turn.parent_notify_status == "failed"
                        and rec.parent_tab_id
                    ):
                        parent_tab = service.runtime.get_tab(rec.parent_tab_id)
                        if parent_tab is not None and not parent_tab.archived:
                            turn.parent_notify_status = "pending"
                            turn.parent_notify_error = None
                            restored_notify = True
                elif not rescheduled:
                    ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
                    now = _now_for_manager(wm)
                    reason = (
                        "Blind review was interrupted by an unexpected restart and could not be "
                        "automatically resumed; request review again or continue the task."
                    )
                    wm.tasks[live.id] = apply_task_update(
                        live,
                        {
                            "review_requested_at": None,
                            "review_completed_at": now,
                            "human_acceptance_requested_at": None,
                            "failure_reason": reason,
                            "updated_at": now,
                        },
                        cause="review_request",
                    )
                    _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
                    blocked_task = cast(WorkspaceTask, wm.tasks[live.id])
            if restored_notify:
                try:
                    await service._save()
                except Exception:
                    logger.debug(
                        "Failed to persist restored pending notify on review recovery",
                        exc_info=True,
                    )
            if blocked_task is not None:
                await on_task_review_converged(
                    blocked_task,
                    verdict="blocked",
                    summary=blocked_task.failure_reason or "Blind review interrupted by restart",
                    expected_review_cycle=blocked_task.review_cycle,
                    expected_execution_epoch=blocked_task.execution_epoch,
                    allow_dispatch_failure_fallback=True,
                )


async def request_subagent_task_review(
    wm: Any,
    task: WorkspaceTask,
    *,
    message: str,
) -> WorkspaceTask:
    """Explicitly trigger or retry independent blind review for a subagent-backed Task."""
    if not task.subagent_id:
        raise RuntimeError("Task has no linked subagent")
    if task.status in _ACTIVE_DELIVERY_TASK_STATUSES:
        raise RuntimeError(
            "Linked subagent turn is still running; wait for completion before requesting review"
        )
    if task.status == WorkspaceTaskStatus.DONE:
        raise RuntimeError("Done tasks cannot request review")
    workspace = wm.workspaces.get(task.workspace_id)
    if workspace is None:
        raise KeyError(task.workspace_id)
    if workspace.target != ExecutionTarget.LOCAL:
        raise RuntimeError("Independent blind review requires a local workspace")
    if wm._get_live_subagent_service() is None:
        raise RuntimeError("Subagent service is unavailable to start independent blind review")

    wake_targets: set[Tuple[str, str]] = set()
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(task.id)
        if live is None:
            raise KeyError(task.id)
        if live.status == WorkspaceTaskStatus.DONE:
            raise RuntimeError("Done tasks cannot request review")
        if live.status in _ACTIVE_DELIVERY_TASK_STATUSES:
            raise RuntimeError(
                "Linked subagent turn is still running; wait for completion before requesting review"
            )
        if getattr(wm, "_subagent_review_is_active", lambda _t: False)(live):
            return cast(WorkspaceTask, live)
        ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
        now = _now_for_manager(wm)
        report = AgentReport(
            id=str(uuid.uuid4()),
            workspace_id=live.workspace_id,
            task_id=live.id,
            session_id=f"subagent:{live.subagent_id}",
            state=AgentReportState.READY_FOR_REVIEW,
            message=message[:16000],
            changed_files=[],
            validation=None,
            risks=None,
            review_decision=ReviewDecision.REQUEST,
            review_reason=message[:2000],
            risk_level=None,
            review_cycle=live.review_cycle,
            created_at=now,
        )
        wm.reports[report.id] = report
        service = _lookup_subagent_service()
        rec = (
            getattr(service, "_subagents", {}).get(live.subagent_id)
            if service is not None and live.subagent_id
            else None
        )
        bridge_wake = _bridge_subagent_report_event(
            wm,
            report,
            subagent_id=live.subagent_id or "",
            agent_type=live.agent_type,
            tab_id=(rec.tab_id if rec is not None else None),
            cwd=live.worktree_path or live.cwd or workspace.path,
            now=now,
        )
        if bridge_wake is not None:
            wake_targets.add(bridge_wake)
        blocked_review_after_commit: Optional[WorkspaceTask] = None
        review_start_error: Optional[BaseException] = None
        try:
            wm._start_subagent_task_review(workspace, live, report)
        except BaseException as rev_exc:
            resumed_review, blocked_review_after_commit = _handle_failed_review_start(
                wm,
                workspace,
                live,
                report,
                ws_snapshot,
                error=rev_exc,
            )
            if not resumed_review:
                review_start_error = rev_exc
        updated = cast(WorkspaceTask, wm.tasks[live.id])
    _wake_report_consumers(wm, wake_targets)
    if blocked_review_after_commit is not None:
        await on_task_review_converged(
            blocked_review_after_commit,
            verdict="blocked",
            summary=blocked_review_after_commit.failure_reason or str(review_start_error or ""),
            expected_review_cycle=blocked_review_after_commit.review_cycle,
            expected_execution_epoch=blocked_review_after_commit.execution_epoch,
            allow_dispatch_failure_fallback=True,
        )
    if review_start_error is not None:
        raise review_start_error
    return updated


async def on_task_review_converged(
    task: WorkspaceTask,
    *,
    verdict: str,
    summary: str = "",
    expected_review_cycle: Optional[int] = None,
    expected_execution_epoch: Optional[int] = None,
    allow_dispatch_failure_fallback: bool = False,
) -> Optional[str]:
    """Notify the originating parent Chat once per ``(task.id, task.review_cycle)``.

    ``verdict`` is one of ``"passed"``, ``"blocked"``, or ``"skipped"``.
    Revalidates the live Task's cycle, epoch, and converged status before
    claiming deduplication so an older verdict cannot consume a newer cycle.
    """
    wm = get_workspace_manager()
    live_tasks = getattr(wm, "tasks", None)
    if not isinstance(live_tasks, dict):
        return None
    live_task = live_tasks.get(task.id)
    if live_task is None:
        return None

    target_cycle = expected_review_cycle if expected_review_cycle is not None else task.review_cycle
    target_epoch = (
        expected_execution_epoch if expected_execution_epoch is not None else task.execution_epoch
    )
    if live_task.review_cycle != target_cycle or live_task.execution_epoch != target_epoch:
        return None
    if live_task.manual_aborted_at is not None or is_task_review_in_flight(wm, live_task):
        return None
    is_converged = (
        live_task.status in {WorkspaceTaskStatus.FAILED, WorkspaceTaskStatus.DONE}
        or is_task_pending_approval(live_task)
        or (
            live_task.status == WorkspaceTaskStatus.REVIEW
            and live_task.review_completed_at is not None
        )
    )
    if not is_converged:
        return None

    if live_task.subagent_id:
        # Validate reciprocal ownership & exact originating turn BEFORE claiming convergence,
        # and NEVER fall through to standalone source notification for subagent-linked Tasks
        # except when automatic rework dispatch itself failed before any turn existed for the
        # freshly bumped FAILED cycle.
        service = _lookup_subagent_service()
        record = (
            getattr(service, "_subagents", {}).get(live_task.subagent_id)
            if service is not None
            else None
        )
        is_blocked_terminal_review = (
            live_task.status == WorkspaceTaskStatus.REVIEW
            and live_task.review_completed_at is not None
            and live_task.review_requested_at is None
            and live_task.human_acceptance_requested_at is None
        )
        dispatch_failure_eligible = (
            allow_dispatch_failure_fallback
            and verdict == "blocked"
            and (live_task.status == WorkspaceTaskStatus.FAILED or is_blocked_terminal_review)
            and live_task.execution_control == TaskExecutionControl.WORKSPACE
            and live_task.session_id is None
        )
        if service is None or record is None:
            recovered_key = (
                live_task.id,
                live_task.review_cycle,
                live_task.execution_epoch,
                live_task.subagent_id,
            )
            recovered_review_eligible = (
                recovered_key in _recovered_review_source_fallbacks
                and live_task.execution_control == TaskExecutionControl.WORKSPACE
                and live_task.session_id is None
                and live_task.manual_aborted_at is None
                and bool(live_task.source and live_task.source.tab_id)
            )
            if not (
                (dispatch_failure_eligible and live_task.source and live_task.source.tab_id)
                or recovered_review_eligible
            ):
                return None
            if not _claim_convergence_cycle(live_task.id, live_task.review_cycle):
                return None
            try:
                outcome = await _deliver_standalone_task_source_wakeup(
                    live_task,
                    review_outcome=verdict if recovered_review_eligible else "blocked",
                    summary_text=summary,
                    call_id=f"subagent-task-converged:{live_task.id}:{live_task.review_cycle}",
                )
                if outcome in {"queued", "delivered", "skipped"}:
                    _mark_convergence_delivered(live_task.id, live_task.review_cycle)
                    _recovered_review_source_fallbacks.discard(recovered_key)
                else:
                    _release_convergence_claim(live_task.id, live_task.review_cycle)
                return outcome
            except Exception:
                _release_convergence_claim(live_task.id, live_task.review_cycle)
                logger.exception(
                    "Failed to deliver fallback convergence wakeup task_id=%s cycle=%s",
                    live_task.id,
                    live_task.review_cycle,
                )
                return None
        if (
            record.task_id != live_task.id
            or live_task.execution_control != TaskExecutionControl.WORKSPACE
            or live_task.session_id is not None
            or (
                record.task_execution_epoch is not None
                and record.task_execution_epoch != live_task.execution_epoch
            )
        ):
            return None
        turn = _turn_for_review_cycle(record, live_task.review_cycle)
        if turn is None:
            if not dispatch_failure_eligible:
                return None
            target_tab_id = record.parent_tab_id or (
                live_task.source.tab_id if live_task.source else None
            )
            if not target_tab_id:
                return None
            if not _claim_convergence_cycle(live_task.id, live_task.review_cycle):
                return None
            if record.notify_parent == "never":
                _mark_convergence_delivered(live_task.id, live_task.review_cycle)
                return "skipped"
            try:
                outcome = await _deliver_standalone_task_source_wakeup(
                    live_task,
                    review_outcome="blocked",
                    summary_text=summary,
                    call_id=f"subagent-task-converged:{live_task.id}:{live_task.review_cycle}",
                    target_tab_id=target_tab_id,
                )
                if outcome in {"queued", "delivered", "skipped"}:
                    _mark_convergence_delivered(live_task.id, live_task.review_cycle)
                else:
                    _release_convergence_claim(live_task.id, live_task.review_cycle)
                return outcome
            except Exception:
                _release_convergence_claim(live_task.id, live_task.review_cycle)
                logger.exception(
                    "Failed to deliver dispatch-failure wakeup task_id=%s cycle=%s",
                    live_task.id,
                    live_task.review_cycle,
                )
                return None
        claim_token = _claim_convergence_cycle(live_task.id, live_task.review_cycle)
        if claim_token is None:
            return None
        try:
            outcome = await _deliver_subagent_task_wakeup(
                service,
                record,
                turn,
                task=live_task,
                review_outcome=verdict,
                review_summary=summary,
                call_id=f"subagent-task-converged:{live_task.id}:{live_task.review_cycle}",
                claim_token=claim_token,
            )
            if outcome in {"queued", "delivered", "skipped"}:
                _mark_convergence_delivered(live_task.id, live_task.review_cycle)
            else:
                _release_convergence_claim(live_task.id, live_task.review_cycle, claim_token)
            return outcome
        except Exception:
            _release_convergence_claim(live_task.id, live_task.review_cycle, claim_token)
            logger.exception(
                "Failed to deliver task convergence wakeup task_id=%s cycle=%s verdict=%s",
                live_task.id,
                live_task.review_cycle,
                verdict,
            )
            return None

    # Standalone (non-subagent) WorkspaceTask with source.tab_id.
    if not (live_task.source and live_task.source.tab_id):
        return None
    if not _claim_convergence_cycle(live_task.id, live_task.review_cycle):
        return None
    try:
        outcome = await _deliver_standalone_task_source_wakeup(
            live_task,
            review_outcome=verdict,
            summary_text=summary,
            call_id=f"task-converged:{live_task.id}:{live_task.review_cycle}",
        )
        if outcome in {"queued", "delivered", "skipped"}:
            _mark_convergence_delivered(live_task.id, live_task.review_cycle)
        else:
            _release_convergence_claim(live_task.id, live_task.review_cycle)
        return outcome
    except Exception:
        _release_convergence_claim(live_task.id, live_task.review_cycle)
        logger.exception(
            "Failed to deliver standalone task convergence wakeup task_id=%s cycle=%s verdict=%s",
            live_task.id,
            live_task.review_cycle,
            verdict,
        )
        return None
