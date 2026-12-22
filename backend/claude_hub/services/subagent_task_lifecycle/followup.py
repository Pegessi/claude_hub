"""Cycle-aware continuation, replacement spawning, and TaskMailbox follow-up delivery."""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any, Dict, List, Optional, Tuple, cast

from ...models import (
    AgentReport,
    AgentReportState,
    WorkspaceTask,
    WorkspaceTaskStatus,
)
from ...models.schemas import (
    TaskExecutionControl,
)
from ...models.subagent import (
    SUBAGENT_PROMPT_MAX_BYTES,
    Subagent,
    SubagentCreate,
    SubagentTurn,
    SubagentTurnCreate,
    SubagentTurnStatus,
)
from ..task_dependencies import require_task_dependencies
from ..task_transitions import apply_task_update
from ._state import (
    _ACTIVE_DELIVERY_TASK_STATUSES,
    PreparedTaskFollowup,
    ReplacementTaskFence,
    WorkspaceSavePostCommitError,
    _bridge_subagent_report_event,
    _convergence_claims,
    _has_active_running_turn,
    _has_other_active_review,
    _is_task_conflict_exception,
    _lookup_subagent_service,
    _now_for_manager,
    _pending_followup_reservations,
    _pending_post_review_followups,
    _pending_task_reservations,
    _pkg_attr,
    _raise_task_conflict,
    _release_followup_reservation,
    _remove_bridged_report_and_event,
    _retire_pending_notifications_on_record,
    _save_workspace_or_restore,
    _snapshot_workspace,
    _wake_report_consumers,
    get_workspace_manager,
    logger,
)
from .closure import (
    cancel_active_task_review,
)
from .completion import (
    _mark_task_failed_from_subagent,
)
from .predicates import (
    _task_fence_matches,
)


async def prepare_task_for_subagent_followup(
    service: Any,
    record: Subagent,
    *,
    prompt: str,
    call_id: Optional[str],
    error_cls: type[Exception],
) -> Optional[PreparedTaskFollowup]:
    """Reserve a follow-up cycle WITHOUT mutating the live Task until turn persistence succeeds.

    Keeping the original ``REVIEW`` state authoritative while ``service._save()``
    awaits I/O guarantees that an in-flight blind reviewer finishing during the
    save never discards its verdict due to a transient pre-commit mutation.
    """
    if not record.task_id:
        return None
    wm = get_workspace_manager()
    task = wm.tasks.get(record.task_id)
    if task is None:
        return None

    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(task.id)
        if live is None:
            return None
        if live.status == WorkspaceTaskStatus.DONE:
            raise error_cls(409, f"Linked WorkspaceTask {live.id} is already done")
        if live.manual_aborted_at is not None:
            raise error_cls(409, f"Linked WorkspaceTask {live.id} was aborted")
        if (
            live.subagent_id != record.id
            or live.execution_control != TaskExecutionControl.WORKSPACE
            or live.session_id is not None
            or (
                record.task_execution_epoch is not None
                and live.execution_epoch != record.task_execution_epoch
            )
        ):
            raise error_cls(
                409,
                f"Subagent {record.id} no longer owns WorkspaceTask {live.id}",
            )
        existing_res = _pending_followup_reservations.get(live.id)
        if existing_res is not None:
            raise error_cls(
                409,
                f"Linked WorkspaceTask {live.id} already has a follow-up transition in progress",
            )
        if live.status in {WorkspaceTaskStatus.TODO, WorkspaceTaskStatus.QUEUED}:
            try:
                require_task_dependencies(wm.tasks, live)
            except Exception as exc:
                raise error_cls(
                    409, f"Workspace task {live.id} has unsatisfied dependencies: {exc}"
                ) from exc

        if live.status in {WorkspaceTaskStatus.REVIEW, WorkspaceTaskStatus.FAILED} or (
            (live.id, int(live.review_cycle)) in _convergence_claims
        ):
            next_cycle = live.review_cycle + 1
        else:
            next_cycle = live.review_cycle

        _pending_followup_reservations[live.id] = (record.id, next_cycle)
        return PreparedTaskFollowup(
            task_id=live.id,
            workspace_id=live.workspace_id,
            subagent_id=record.id,
            active_cycle=next_cycle,
            expected_prior_cycle=live.review_cycle,
            expected_prior_status=live.status,
            reserved_execution_epoch=live.execution_epoch,
            followup_prompt=prompt,
        )


async def confirm_subagent_owns_working_task(
    record: Subagent,
    *,
    expected_cycle: Optional[int] = None,
) -> bool:
    """Revalidate ownership, control, epoch, cycle, and WORKING status before spawning a turn."""
    if not record.task_id:
        return True
    wm = get_workspace_manager()
    task = wm.tasks.get(record.task_id)
    if task is None:
        return False
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(record.task_id)
        return _task_fence_matches(
            live,
            record,
            expected_cycle=expected_cycle,
            allowed_statuses=frozenset({WorkspaceTaskStatus.WORKING}),
            allow_closed=False,
        )


async def confirm_task_followup_for_spawn(
    service: Any,
    record: Subagent,
    prepared: Optional[PreparedTaskFollowup],
    *,
    candidate_turn: Optional[SubagentTurn] = None,
) -> bool:
    """Atomically commit the reserved follow-up transition AFTER turn persistence succeeds.

    Revalidates shutdown/closure/candidate-turn liveness INSIDE ``workspace_mutation_lock``
    before mutating the Task or cancelling an active blind review, and performs NO
    ``await`` after releasing the lock so the caller can spawn synchronously.
    """
    if prepared is None:
        return True
    wm = get_workspace_manager()
    wake_targets: set[Tuple[str, str]] = set()
    try:
        async with wm.workspace_mutation_lock(prepared.workspace_id):
            if getattr(service, "_shutting_down", False) or record.closed:
                return False
            if record.id in getattr(service, "_closing", set()):
                return False
            if candidate_turn is not None:
                pending_spawns = getattr(service, "_pending_spawn_turns", None)
                if (
                    candidate_turn not in record.turns
                    or not record.turns
                    or record.turns[-1] is not candidate_turn
                    or candidate_turn.status != SubagentTurnStatus.RUNNING
                    or (
                        isinstance(pending_spawns, set)
                        and candidate_turn.turn_id not in pending_spawns
                    )
                    or any(
                        t.status == SubagentTurnStatus.RUNNING
                        and t.turn_id != candidate_turn.turn_id
                        for t in record.turns
                    )
                ):
                    return False
            if _pending_followup_reservations.get(prepared.task_id) != (
                prepared.subagent_id,
                prepared.active_cycle,
            ):
                return False
            live = wm.tasks.get(prepared.task_id)
            if not _task_fence_matches(
                live,
                record,
                expected_cycle=prepared.expected_prior_cycle,
                allow_closed=False,
            ):
                return False
            assert live is not None
            if live.execution_epoch != prepared.reserved_execution_epoch:
                return False
            # Reject if another transition changed the task out of the expected status
            # (e.g. a REVIEW task was accepted/aborted/failed/reopened meanwhile).
            if live.status != prepared.expected_prior_status:
                return False
            if live.status in {WorkspaceTaskStatus.TODO, WorkspaceTaskStatus.QUEUED}:
                try:
                    require_task_dependencies(wm.tasks, live)
                except Exception:
                    return False

            ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
            previous_snapshot = live.model_copy(deep=True)
            now = _now_for_manager(wm)
            reopened = False
            cancel_review = False
            created_report_id: Optional[str] = None
            if live.status in {WorkspaceTaskStatus.REVIEW, WorkspaceTaskStatus.FAILED}:
                committed = apply_task_update(
                    live,
                    {
                        "status": WorkspaceTaskStatus.WORKING,
                        "started_at": now,
                        "review_cycle": prepared.active_cycle,
                        "review_skipped_at": None,
                        "review_skip_reason": None,
                        "human_acceptance_requested_at": None,
                        "human_accepted_at": None,
                        "review_completed_at": None,
                        "reviewed_at": None,
                        "review_requested_at": None,
                        "remote_push_error": None,
                        "failure_reason": None,
                        "failed_at": None,
                        "updated_at": now,
                    },
                    cause="continue",
                )
                wm.tasks[live.id] = committed
                report = AgentReport(
                    id=str(uuid.uuid4()),
                    workspace_id=live.workspace_id,
                    task_id=live.id,
                    session_id=f"subagent:{record.id}",
                    state=AgentReportState.WORKING,
                    message=prepared.followup_prompt[:8000] or "Subagent follow-up turn started",
                    review_cycle=prepared.active_cycle,
                    created_at=now,
                )
                created_report_id = report.id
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
                reopened = True
                cancel_review = True
                try:
                    _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
                except BaseException as exc:
                    if (
                        isinstance(exc, WorkspaceSavePostCommitError)
                        or wm.tasks.get(live.id) == committed
                    ):
                        prepared.committed = True
                        prepared.reopened = True
                        prepared.reserved_updated_at = committed.updated_at
                        prepared.previous_task = previous_snapshot
                        prepared.committed_task = committed.model_copy(deep=True)
                        prepared.created_report_id = created_report_id
                    raise
            elif live.status in {WorkspaceTaskStatus.TODO, WorkspaceTaskStatus.QUEUED}:
                committed = apply_task_update(
                    live,
                    {
                        "status": WorkspaceTaskStatus.WORKING,
                        "started_at": live.started_at or now,
                        "review_cycle": prepared.active_cycle,
                        "updated_at": now,
                    },
                    cause="dispatch",
                )
                wm.tasks[live.id] = committed
                reopened = True
                try:
                    _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
                except BaseException as exc:
                    if (
                        isinstance(exc, WorkspaceSavePostCommitError)
                        or wm.tasks.get(live.id) == committed
                    ):
                        prepared.committed = True
                        prepared.reopened = True
                        prepared.reserved_updated_at = committed.updated_at
                        prepared.previous_task = previous_snapshot
                        prepared.committed_task = committed.model_copy(deep=True)
                    raise
            else:
                if live.review_cycle != prepared.active_cycle:
                    committed = live.model_copy(
                        update={"review_cycle": prepared.active_cycle, "updated_at": now}
                    )
                    wm.tasks[live.id] = committed
                    reopened = True
                    try:
                        _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
                    except BaseException as exc:
                        if (
                            isinstance(exc, WorkspaceSavePostCommitError)
                            or wm.tasks.get(live.id) == committed
                        ):
                            prepared.committed = True
                            prepared.reopened = True
                            prepared.reserved_updated_at = committed.updated_at
                            prepared.previous_task = previous_snapshot
                            prepared.committed_task = committed.model_copy(deep=True)
                        raise
                else:
                    committed = live

            if cancel_review:
                _pkg_attr("cancel_active_task_review", cancel_active_task_review)(
                    wm, live.id, retire_notify=False
                )
            retired_prior_notify = False
            for prev_t in record.turns:
                if (
                    prev_t is not candidate_turn
                    and prev_t.parent_notify_status == "pending"
                    and prev_t.parent_notify_message_id is None
                ):
                    prev_t.parent_notify_status = "skipped"
                    prev_t.parent_notify_error = None
                    retired_prior_notify = True
            prepared.committed = True
            prepared.reopened = reopened
            prepared.retired_prior_notify = retired_prior_notify
            prepared.reserved_updated_at = committed.updated_at
            prepared.previous_task = previous_snapshot if reopened else None
            prepared.committed_task = committed.model_copy(deep=True) if reopened else None
            prepared.created_report_id = created_report_id
    finally:
        _release_followup_reservation(prepared.task_id, prepared.subagent_id)
    if wake_targets:
        _wake_report_consumers(wm, wake_targets)
    return True


async def rollback_task_followup(
    prepared: Optional[PreparedTaskFollowup],
    *,
    subagent_id: str,
) -> None:
    """Release followup reservation and CAS-rollback only if confirmation already committed."""
    if prepared is None:
        return
    _release_followup_reservation(prepared.task_id, subagent_id)
    if not prepared.committed or not prepared.reopened or prepared.previous_task is None:
        return
    try:
        wm = get_workspace_manager()
        async with wm.workspace_mutation_lock(prepared.workspace_id):
            live = wm.tasks.get(prepared.task_id)
            if live is None:
                return
            if (
                live.subagent_id != subagent_id
                or live.execution_epoch != prepared.reserved_execution_epoch
                or live.execution_control != TaskExecutionControl.WORKSPACE
                or live.session_id is not None
                or live.manual_aborted_at is not None
                or live.status != WorkspaceTaskStatus.WORKING
                or live.review_cycle != prepared.active_cycle
            ):
                return
            ws_snapshot = _snapshot_workspace(wm, prepared.workspace_id)
            if prepared.committed_task is not None and live == prepared.committed_task:
                wm.tasks[live.id] = prepared.previous_task
            else:
                prev = prepared.previous_task
                wm.tasks[live.id] = apply_task_update(
                    live,
                    {
                        "status": prev.status,
                        "review_cycle": prev.review_cycle,
                        "started_at": prev.started_at,
                        "review_skipped_at": prev.review_skipped_at,
                        "review_skip_reason": prev.review_skip_reason,
                        "human_acceptance_requested_at": prev.human_acceptance_requested_at,
                        "human_accepted_at": prev.human_accepted_at,
                        "review_completed_at": prev.review_completed_at,
                        "reviewed_at": prev.reviewed_at,
                        "review_requested_at": prev.review_requested_at,
                        "remote_push_error": prev.remote_push_error,
                        "failure_reason": prev.failure_reason,
                        "failed_at": prev.failed_at,
                        "updated_at": _now_for_manager(wm),
                    },
                    cause=("abort" if prev.status == WorkspaceTaskStatus.TODO else "manual"),
                )
            _remove_bridged_report_and_event(wm, prepared.workspace_id, prepared.created_report_id)
            _save_workspace_or_restore(wm, prepared.workspace_id, ws_snapshot)
    except Exception:
        logger.exception("Failed to roll back task follow-up for %s", prepared.task_id)


async def _continue_with_replacement_subagent(
    wm: Any,
    service: Any,
    task: WorkspaceTask,
    feedback: str,
    *,
    previous_record: Optional[Subagent],
    call_id: Optional[str],
) -> WorkspaceTask:
    """Spawn a fenced replacement Subagent when a REVIEW/FAILED Task's prior worker closed."""
    prev_notify = previous_record.notify_parent if previous_record is not None else "auto"
    SubagentTurnCreate(
        prompt=feedback,
        call_id=call_id or f"task-rework:{task.id}:{task.review_cycle + 1}",
        notify_parent=prev_notify,
    )

    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(task.id)
        if live is None:
            raise KeyError(task.id)
        if live.execution_control != TaskExecutionControl.WORKSPACE or live.session_id is not None:
            raise RuntimeError(f"Task {live.id} is not eligible for subagent continuation")
        if live.manual_aborted_at is not None:
            raise RuntimeError(f"Task {live.id} was aborted")
        if call_id and (
            call_id in live.processing_call_ids
            or call_id in live.delivered_call_ids
            or call_id in live.reconciled_call_ids
            or call_id in live.uncertain_call_ids
        ):
            return cast(WorkspaceTask, live)
        if _pending_followup_reservations.get(live.id) is not None or (
            _pending_task_reservations.get(live.id) is not None
        ):
            raise RuntimeError(f"Task {live.id} already has a transition in progress")
        if live.status not in {WorkspaceTaskStatus.REVIEW, WorkspaceTaskStatus.FAILED}:
            raise RuntimeError("Only review or failed tasks can continue")
        if _has_other_active_review(wm, live):
            _raise_task_conflict(f"Task {live.id} currently has an active blind review")
        workspace = wm.workspaces.get(live.workspace_id)
        if workspace is None:
            raise KeyError(live.workspace_id)
        next_cycle = live.review_cycle + 1
        rework_call_id = call_id or f"task-rework:{live.id}:{next_cycle}"
        live_snapshot = live.model_copy(deep=True)
        reservation_token = f"replacement:{uuid.uuid4().hex[:12]}"
        _pending_followup_reservations[live.id] = (reservation_token, next_cycle)
        fence = ReplacementTaskFence(
            expected_subagent_id=live.subagent_id,
            expected_execution_epoch=live.execution_epoch,
            expected_review_cycle=live.review_cycle,
            expected_status=live.status,
            reservation_token=reservation_token,
        )

    candidate_parent_id = (
        previous_record.parent_tab_id
        if previous_record is not None and previous_record.parent_tab_id
        else (live_snapshot.source.tab_id if live_snapshot.source else None)
    )
    parent_tab = (
        service.runtime.get_tab(candidate_parent_id)
        if candidate_parent_id and getattr(service.runtime, "get_tab", None) is not None
        else None
    )
    live_parent_tab_id = (
        candidate_parent_id if parent_tab is not None and not parent_tab.archived else None
    )
    effective_cwd = (
        live_snapshot.worktree_path
        if live_snapshot.worktree_path and os.path.isdir(live_snapshot.worktree_path)
        else (
            live_snapshot.cwd
            if live_snapshot.cwd and os.path.isdir(live_snapshot.cwd)
            else workspace.path
        )
    )
    prefixed_prompt = (
        f"Continuing WorkspaceTask {live_snapshot.id} ({live_snapshot.title}) "
        f"after previous subagent closed.\n\nContinuation instructions:\n{feedback}"
    )
    replacement_prompt = (
        prefixed_prompt
        if len(prefixed_prompt.encode("utf-8")) <= SUBAGENT_PROMPT_MAX_BYTES
        else feedback
    )
    try:
        await service.create(
            SubagentCreate(
                agent_type=live_snapshot.agent_type,
                model=live_snapshot.model,
                effort=live_snapshot.effort,
                fast=live_snapshot.fast,
                cwd=effective_cwd,
                env_preset=live_snapshot.env_preset,
                parent_tab_id=live_parent_tab_id,
                name=f"{live_snapshot.title[:140]} (retry)" if live_snapshot.title else None,
                keep=(previous_record.keep if previous_record is not None else False),
                notify_parent=prev_notify,
                prompt=replacement_prompt,
                call_id=rework_call_id,
                task_id=live_snapshot.id,
                task_worktree=bool(live_snapshot.auto_worktree or live_snapshot.worktree_path),
            ),
            _replacement_fence=fence,
        )
    except Exception as exc:
        if _is_task_conflict_exception(exc):
            _raise_task_conflict(getattr(exc, "detail", None) or str(exc), cause=exc)
        if not isinstance(exc, (RuntimeError, ValueError, KeyError)):
            raise RuntimeError(getattr(exc, "detail", None) or str(exc)) from exc
        raise
    finally:
        _release_followup_reservation(live_snapshot.id, reservation_token)

    if call_id:
        await asyncio.shield(_ack_followup_call_id_delivered(wm, live_snapshot.id, call_id))
    return cast(WorkspaceTask, wm.tasks.get(live_snapshot.id, live_snapshot))


async def continue_subagent_task(
    wm: Any,
    task: WorkspaceTask,
    feedback: str,
    *,
    call_id: Optional[str] = None,
) -> WorkspaceTask:
    """Reopen a subagent-backed Task into WORKING and send a follow-up turn to its Subagent."""
    subagent_id = task.subagent_id
    if not subagent_id:
        raise RuntimeError("Task has no linked subagent")
    service = _lookup_subagent_service()
    if service is None or getattr(service, "_shutting_down", False):
        raise RuntimeError("Subagent service is unavailable for rework")
    record = getattr(service, "_subagents", {}).get(subagent_id)
    if record is not None and not record.closed:
        finalizing_tid = getattr(service, "_finalizing_turns", {}).get(record.id)
        done_ev = (
            getattr(service, "_done", {}).get(finalizing_tid)
            if finalizing_tid is not None and finalizing_tid not in getattr(service, "_tasks", {})
            else None
        )
        if done_ev is not None:
            try:
                await asyncio.wait_for(done_ev.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
        record = getattr(service, "_subagents", {}).get(subagent_id)
    if record is None or record.closed:
        return await _continue_with_replacement_subagent(
            wm,
            service,
            task,
            feedback,
            previous_record=record,
            call_id=call_id,
        )

    # Idempotency: if call_id already started a turn on this subagent, do NOT bump
    # review_cycle or reopen the Task a second time.
    if call_id is not None and any(t.call_id == call_id for t in record.turns):
        return cast(WorkspaceTask, wm.tasks.get(task.id, task))

    prev_turn = record.turns[-1] if record.turns else None
    prev_notify = prev_turn.notify_parent if prev_turn is not None else record.notify_parent

    # Validate the SubagentTurnCreate payload BEFORE acquiring the workspace lock
    # and mutating a REVIEW/FAILED Task into WORKING (e.g. blank or oversized feedback
    # raises ValueError without disturbing the approval-ready Task).
    SubagentTurnCreate(
        prompt=feedback,
        call_id=call_id or f"task-rework:{task.id}:{task.review_cycle + 1}",
        notify_parent=prev_notify,
    )

    now = _now_for_manager(wm)
    wake_targets: set[Tuple[str, str]] = set()
    claimed_call_id = False
    reservation_held = False

    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(task.id)
        if live is None:
            raise KeyError(task.id)
        if (
            live.subagent_id != subagent_id
            or live.execution_control != TaskExecutionControl.WORKSPACE
            or live.session_id is not None
            or (
                record.task_execution_epoch is not None
                and live.execution_epoch != record.task_execution_epoch
            )
        ):
            raise RuntimeError(f"Task {live.id} is no longer owned by subagent {subagent_id}")
        if call_id and (
            call_id in live.processing_call_ids
            or call_id in live.delivered_call_ids
            or call_id in live.reconciled_call_ids
            or call_id in live.uncertain_call_ids
        ):
            return cast(WorkspaceTask, live)
        if _pending_followup_reservations.get(live.id) is not None:
            raise RuntimeError(f"Task {live.id} already has a follow-up transition in progress")
        if live.status not in {WorkspaceTaskStatus.REVIEW, WorkspaceTaskStatus.FAILED}:
            raise RuntimeError("Only review or failed tasks can continue")
        if _has_other_active_review(wm, live):
            _raise_task_conflict(f"Task {live.id} currently has an active blind review")
        ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
        next_cycle = live.review_cycle + 1
        rework_call_id = call_id or f"task-rework:{live.id}:{next_cycle}"
        turn_req = SubagentTurnCreate(
            prompt=feedback,
            call_id=rework_call_id,
            notify_parent=prev_notify,
        )
        update_fields: Dict[str, Any] = {
            "status": WorkspaceTaskStatus.WORKING,
            "started_at": now,
            "review_cycle": next_cycle,
            "review_skipped_at": None,
            "review_skip_reason": None,
            "human_acceptance_requested_at": None,
            "human_accepted_at": None,
            "review_completed_at": None,
            "reviewed_at": None,
            "review_requested_at": None,
            "remote_push_error": None,
            "failure_reason": None,
            "failed_at": None,
            "updated_at": now,
        }
        if call_id:
            update_fields["pending_call_ids"] = [c for c in live.pending_call_ids if c != call_id]
            update_fields["processing_call_ids"] = [*live.processing_call_ids, call_id]
            claimed_call_id = True
        previous_live = live.model_copy(deep=True)
        committed_continue_task = apply_task_update(live, update_fields, cause="continue")
        wm.tasks[live.id] = committed_continue_task
        continue_report = AgentReport(
            id=str(uuid.uuid4()),
            workspace_id=live.workspace_id,
            task_id=live.id,
            session_id=f"subagent:{subagent_id}",
            state=AgentReportState.WORKING,
            message=feedback[:8000] or "Task continued for rework",
            review_cycle=next_cycle,
            created_at=now,
        )
        wm.reports[continue_report.id] = continue_report
        bridge_wake = _bridge_subagent_report_event(
            wm,
            continue_report,
            subagent_id=subagent_id,
            agent_type=record.agent_type,
            tab_id=record.tab_id,
            cwd=record.worktree_path or record.cwd,
            now=now,
        )
        if bridge_wake is not None:
            wake_targets.add(bridge_wake)
        commit_save_error: Optional[BaseException] = None
        try:
            _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
        except BaseException as save_exc:
            if (
                isinstance(save_exc, WorkspaceSavePostCommitError)
                or wm.tasks.get(live.id) == committed_continue_task
            ):
                commit_save_error = save_exc
            else:
                if isinstance(save_exc, Exception) and not isinstance(
                    save_exc, (RuntimeError, ValueError, KeyError)
                ):
                    raise RuntimeError(str(save_exc)) from save_exc
                raise
        if commit_save_error is None:
            updated_task = cast(WorkspaceTask, wm.tasks[live.id])
            # Hold an exclusive follow-up reservation across the post-commit dispatch window
            # so concurrent external send() / mailbox deliveries cannot steal ``next_cycle``.
            _pending_followup_reservations[live.id] = (subagent_id, next_cycle)
            reservation_held = True

    if commit_save_error is not None:
        # Post-commit or unknown save outcome: durably compensate the uncommitted/ambiguous
        # WORKING state, outbox processing_call_ids, and phantom report/event before failing.
        async def _compensate_continue_commit() -> None:
            try:
                async with wm.workspace_mutation_lock(previous_live.workspace_id):
                    cur = wm.tasks.get(previous_live.id)
                    if (
                        cur is None
                        or cur.subagent_id != subagent_id
                        or cur.execution_epoch != previous_live.execution_epoch
                        or cur.status != WorkspaceTaskStatus.WORKING
                        or cur.review_cycle != next_cycle
                    ):
                        return
                    comp_snap = _snapshot_workspace(wm, cur.workspace_id)
                    if cur == committed_continue_task:
                        wm.tasks[cur.id] = previous_live
                    else:
                        processing = (
                            [c for c in cur.processing_call_ids if c != call_id]
                            if call_id
                            else list(cur.processing_call_ids)
                        )
                        pending = list(cur.pending_call_ids)
                        if (
                            call_id
                            and call_id not in pending
                            and call_id not in cur.delivered_call_ids
                            and call_id not in cur.reconciled_call_ids
                        ):
                            pending.append(call_id)
                        wm.tasks[cur.id] = apply_task_update(
                            cur,
                            {
                                "status": previous_live.status,
                                "review_cycle": previous_live.review_cycle,
                                "started_at": previous_live.started_at,
                                "review_skipped_at": previous_live.review_skipped_at,
                                "review_skip_reason": previous_live.review_skip_reason,
                                "human_acceptance_requested_at": (
                                    previous_live.human_acceptance_requested_at
                                ),
                                "human_accepted_at": previous_live.human_accepted_at,
                                "review_completed_at": previous_live.review_completed_at,
                                "reviewed_at": previous_live.reviewed_at,
                                "review_requested_at": previous_live.review_requested_at,
                                "remote_push_error": previous_live.remote_push_error,
                                "failure_reason": previous_live.failure_reason,
                                "failed_at": previous_live.failed_at,
                                "processing_call_ids": processing,
                                "pending_call_ids": pending,
                                "updated_at": _now_for_manager(wm),
                            },
                            cause=(
                                "abort"
                                if previous_live.status == WorkspaceTaskStatus.TODO
                                else "manual"
                            ),
                        )
                    _remove_bridged_report_and_event(wm, cur.workspace_id, continue_report.id)
                    _save_workspace_or_restore(wm, cur.workspace_id, comp_snap)
            except Exception:
                logger.exception(
                    "Failed to compensate ambiguous continuation commit for task %s",
                    previous_live.id,
                )

        await asyncio.shield(_compensate_continue_commit())
        if isinstance(commit_save_error, Exception) and not isinstance(
            commit_save_error, (RuntimeError, ValueError, KeyError)
        ):
            raise RuntimeError(str(commit_save_error)) from commit_save_error
        raise commit_save_error

    # Cancel any pending delayed grace-close timer before sending the new turn.
    grace_tasks = getattr(service, "_grace_close_tasks", None)
    if isinstance(grace_tasks, dict):
        stale_grace = grace_tasks.pop(record.id, None)
        if stale_grace is not None and not stale_grace.done():
            stale_grace.cancel()

    _wake_report_consumers(wm, wake_targets)

    # Protect the ENTIRE post-commit interval (notification retirement + turn send)
    # so cancellation or concurrent record closure never strands cycle ``next_cycle``.
    dispatch_failed = False
    try:
        if _retire_pending_notifications_on_record(record):
            try:
                await service._save()
            except Exception:
                logger.debug("Could not persist skipped notify on superseded turn", exc_info=True)
        await service.send(
            subagent_id,
            turn_req,
            _from_task_continue=True,
            _task_review_cycle=next_cycle,
        )
    except BaseException as exc:
        dispatch_failed = True
        logger.exception(
            "Failed to send rework follow-up turn to subagent %s for task %s",
            subagent_id,
            task.id,
        )
        if call_id and claimed_call_id:
            try:
                if any(t.call_id == call_id for t in record.turns):
                    await asyncio.shield(_ack_followup_call_id_delivered(wm, task.id, call_id))
                else:
                    await asyncio.shield(
                        _pkg_attr(
                            "_release_followup_call_id_to_pending",
                            _release_followup_call_id_to_pending,
                        )(wm, task.id, call_id)
                    )
            except Exception:
                logger.exception(
                    "Failed to reconcile followup call_id=%s after rework dispatch error on task %s",
                    call_id,
                    task.id,
                )
        finalizing_tid = getattr(service, "_finalizing_turns", {}).get(record.id)
        has_cycle_turn = any(
            t.task_review_cycle == next_cycle
            and (
                t.call_id == rework_call_id
                or t.status in {SubagentTurnStatus.RUNNING, SubagentTurnStatus.COMPLETED}
                or (finalizing_tid is not None and t.turn_id == finalizing_tid)
            )
            for t in record.turns
        )
        if not has_cycle_turn:
            # Allow reconciling even if ``record`` closed during the post-commit gap:
            # fenced strictly to our freshly committed ``next_cycle`` and epoch, and
            # skipped whenever any turn already owns ``next_cycle``.
            try:
                await asyncio.shield(
                    _mark_task_failed_from_subagent(
                        wm,
                        record,
                        task.id,
                        reason=f"Failed to send rework follow-up turn to subagent {subagent_id}: {exc}",
                        expected_cycle=next_cycle,
                        allowed_statuses=_ACTIVE_DELIVERY_TASK_STATUSES,
                        allow_closed=True,
                    )
                )
            except Exception:
                logger.exception(
                    "Failed to mark task %s FAILED after rework dispatch error",
                    task.id,
                )
        if _is_task_conflict_exception(exc):
            _raise_task_conflict(getattr(exc, "detail", None) or str(exc), cause=exc)
        if isinstance(exc, Exception) and not isinstance(exc, (RuntimeError, ValueError, KeyError)):
            raise RuntimeError(getattr(exc, "detail", None) or str(exc)) from exc
        raise
    finally:
        if reservation_held:
            _release_followup_reservation(task.id, subagent_id)
        # Drain any mailbox follow-ups deferred during our reservation on BOTH success and
        # failure so concurrent follow-ups are never stranded when continuation fails.
        deferred_map = getattr(service, "_pending_post_finalization_followups", None)
        if isinstance(deferred_map, dict) and not getattr(service, "_shutting_down", False):
            deferred_items = deferred_map.pop(record.id, [])
            if dispatch_failed and call_id:
                deferred_items = [item for item in deferred_items if item[3] != call_id]
            if deferred_items:
                track_fn = getattr(service, "_track", None)
                if callable(track_fn):
                    track_fn(
                        drain_post_finalization_followups(deferred_items),
                        f"subagent-post-continue-followup-{record.id}",
                    )
                else:
                    try:
                        asyncio.get_running_loop().create_task(
                            drain_post_finalization_followups(deferred_items),
                            name=f"subagent-post-continue-followup-{record.id}",
                        )
                    except RuntimeError:
                        pass

    if call_id:
        await asyncio.shield(_ack_followup_call_id_delivered(wm, task.id, call_id))
    return updated_task


def _defer_subagent_followup(
    service: Any,
    subagent_id: str,
    wm: Any,
    task_id: str,
    message: str,
    call_id: Optional[str],
) -> None:
    deferred_map = getattr(service, "_pending_post_finalization_followups", None)
    if isinstance(deferred_map, dict):
        bucket = deferred_map.setdefault(subagent_id, [])
        if call_id is None or not any(item[3] == call_id for item in bucket):
            bucket.append((wm, task_id, message, call_id))


async def _claim_followup_call_id_processing(
    wm: Any,
    task_id: str,
    call_id: Optional[str],
    *,
    record: Subagent,
    service: Any = None,
    message: Optional[str] = None,
) -> Optional[WorkspaceTask]:
    """Atomically validate ownership & claim ``call_id`` into ``processing_call_ids``."""
    task = wm.tasks.get(task_id)
    if task is None:
        return None
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(task_id)
        if _pending_followup_reservations.get(task_id) is not None:
            if service is not None and message is not None:
                _defer_subagent_followup(service, record.id, wm, task_id, message, call_id)
            return None
        if not _task_fence_matches(
            live,
            record,
            allowed_statuses=frozenset({WorkspaceTaskStatus.WORKING}),
            allow_closed=False,
        ):
            return None
        assert live is not None
        if call_id:
            if (
                call_id in live.processing_call_ids
                or call_id in live.delivered_call_ids
                or call_id in live.reconciled_call_ids
                or call_id in live.uncertain_call_ids
            ):
                return None
            ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
            pending = [c for c in live.pending_call_ids if c != call_id]
            processing = [*live.processing_call_ids, call_id]
            live = live.model_copy(
                update={
                    "pending_call_ids": pending,
                    "processing_call_ids": processing,
                }
            )
            wm.tasks[live.id] = live
            claim_save_error: Optional[BaseException] = None
            try:
                _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
            except BaseException as exc:
                if isinstance(exc, WorkspaceSavePostCommitError) or (
                    wm.tasks.get(live.id) is not None
                    and call_id in wm.tasks[live.id].processing_call_ids
                ):
                    claim_save_error = exc
                else:
                    raise
        else:
            claim_save_error = None
        if claim_save_error is None:
            return cast(WorkspaceTask, live)

    if call_id:
        try:
            await asyncio.shield(
                _pkg_attr(
                    "_release_followup_call_id_to_pending", _release_followup_call_id_to_pending
                )(wm, task_id, call_id)
            )
        except Exception:
            logger.exception(
                "Failed to compensate ambiguous processing claim for task %s call_id=%s",
                task_id,
                call_id,
            )
    raise claim_save_error


async def _release_followup_call_id_to_pending(wm: Any, task_id: str, call_id: str) -> None:
    """Move a non-delivered ``call_id`` out of ``processing_call_ids`` back to ``pending_call_ids``."""
    task = wm.tasks.get(task_id)
    if task is None:
        return
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(task_id)
        if live is None or call_id not in live.processing_call_ids:
            return
        ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
        processing = [c for c in live.processing_call_ids if c != call_id]
        pending = (
            live.pending_call_ids
            if call_id in live.pending_call_ids
            or call_id in live.delivered_call_ids
            or call_id in live.reconciled_call_ids
            else [*live.pending_call_ids, call_id]
        )
        wm.tasks[live.id] = live.model_copy(
            update={
                "pending_call_ids": pending,
                "processing_call_ids": processing,
            }
        )
        try:
            _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
        except WorkspaceSavePostCommitError:
            # Release already committed durably to SQLite; do not fail error recovery.
            logger.warning(
                "Post-commit error after durable followup release task_id=%s call_id=%s",
                task_id,
                call_id,
                exc_info=True,
            )


async def _ack_followup_call_id_delivered(wm: Any, task_id: str, call_id: str) -> None:
    task = wm.tasks.get(task_id)
    if task is None:
        return
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(task_id)
        if live is None:
            return
        pending = [c for c in live.pending_call_ids if c != call_id]
        processing = [c for c in live.processing_call_ids if c != call_id]
        delivered = (
            live.delivered_call_ids
            if call_id in live.delivered_call_ids
            else [*live.delivered_call_ids, call_id]
        )
        if (
            pending != live.pending_call_ids
            or processing != live.processing_call_ids
            or delivered != live.delivered_call_ids
        ):
            ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
            wm.tasks[live.id] = live.model_copy(
                update={
                    "pending_call_ids": pending,
                    "processing_call_ids": processing,
                    "delivered_call_ids": delivered,
                }
            )
            try:
                _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
            except WorkspaceSavePostCommitError:
                # The ACK already committed durably to SQLite; do not fail post-delivery.
                logger.warning(
                    "Post-commit error after durable followup ACK task_id=%s call_id=%s",
                    task_id,
                    call_id,
                    exc_info=True,
                )


async def reconcile_subagent_task_processing_call_ids(record: Subagent) -> None:
    """Recover sessionless ``processing_call_ids`` on startup from durable subagent turn history."""
    if not record.task_id:
        return
    try:
        wm = get_workspace_manager()
    except Exception:
        return
    task = wm.tasks.get(record.task_id)
    if task is None or task.session_id is not None or not task.processing_call_ids:
        return
    async with wm.workspace_mutation_lock(task.workspace_id):
        live = wm.tasks.get(record.task_id)
        if (
            live is None
            or live.session_id is not None
            or live.subagent_id != record.id
            or not live.processing_call_ids
        ):
            return
        ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
        persisted_call_ids = {t.call_id for t in record.turns if t.call_id}
        delivered = list(live.delivered_call_ids)
        uncertain = list(live.uncertain_call_ids)
        for cid in live.processing_call_ids:
            if cid in persisted_call_ids:
                if cid not in delivered:
                    delivered.append(cid)
            else:
                if (
                    cid not in uncertain
                    and cid not in delivered
                    and cid not in live.reconciled_call_ids
                ):
                    uncertain.append(cid)
        wm.tasks[live.id] = live.model_copy(
            update={
                "processing_call_ids": [],
                "delivered_call_ids": delivered,
                "uncertain_call_ids": uncertain,
            }
        )
        _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)


async def ack_boundary_steer_call_ids(pairs: List[Tuple[str, str]]) -> None:
    """Promote queued boundary steer call_ids to ``delivered_call_ids`` after durable spawn."""
    if not pairs:
        return
    try:
        wm = get_workspace_manager()
    except Exception:
        return
    for task_id, call_id in pairs:
        try:
            await _ack_followup_call_id_delivered(wm, task_id, call_id)
        except Exception:
            logger.debug(
                "Failed to acknowledge boundary steer call_id=%s for task %s",
                call_id,
                task_id,
                exc_info=True,
            )


async def release_boundary_steer_call_ids(pairs: List[Tuple[str, str]]) -> None:
    """Release discarded queued boundary steer call_ids back to ``pending_call_ids``."""
    if not pairs:
        return
    try:
        wm = get_workspace_manager()
    except Exception:
        return
    for task_id, call_id in pairs:
        try:
            await _pkg_attr(
                "_release_followup_call_id_to_pending", _release_followup_call_id_to_pending
            )(wm, task_id, call_id)
        except Exception:
            logger.debug(
                "Failed to release discarded boundary steer call_id=%s for task %s",
                call_id,
                task_id,
                exc_info=True,
            )


def _has_live_blind_review_coroutine(wm: Any, task_id: str) -> bool:
    review_tasks = getattr(wm, "_subagent_review_tasks", None)
    if not isinstance(review_tasks, dict):
        return False
    cur_review = review_tasks.get(task_id)
    if cur_review is None or cur_review.done():
        return False
    try:
        running_task = asyncio.current_task()
    except RuntimeError:
        running_task = None
    return cur_review is not running_task


def _defer_post_review_followup(
    wm: Any,
    task_id: str,
    message: str,
    call_id: Optional[str],
) -> None:
    bucket = _pending_post_review_followups.setdefault(task_id, [])
    if call_id is None or not any(item[3] == call_id for item in bucket):
        bucket.append((wm, task_id, message, call_id))


def defer_followup_if_review_active(
    wm: Any,
    task_id: str,
    message: str,
    call_id: Optional[str],
) -> bool:
    """Defer a committed TaskMailbox follow-up when a live blind review coroutine will drain it."""
    live = wm.tasks.get(task_id)
    if (
        live is not None
        and live.status == WorkspaceTaskStatus.REVIEW
        and live.subagent_id
        and live.session_id is None
        and _has_live_blind_review_coroutine(wm, task_id)
    ):
        _defer_post_review_followup(wm, task_id, message, call_id)
        return True
    return False


def drain_post_review_followups_for_task(task_id: str) -> None:
    """Drain committed TaskMailbox follow-ups deferred while a blind review ran."""
    items = _pending_post_review_followups.pop(task_id, [])
    if not items:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(
        drain_post_finalization_followups(items),
        name=f"subagent-post-review-followup-{task_id}",
    )


async def drain_post_finalization_followups(
    items: List[Tuple[Any, str, str, Optional[str]]],
) -> None:
    """Deliver committed TaskMailbox follow-ups deferred while a subagent was finalizing."""
    for wm, task_id, message, call_id in items:
        if defer_followup_if_review_active(wm, task_id, message, call_id):
            continue
        try:
            await wm._followup_existing_task(task_id, message, call_id)
        except Exception as exc:
            if _is_task_conflict_exception(exc) and defer_followup_if_review_active(
                wm, task_id, message, call_id
            ):
                continue
            logger.debug(
                "Deferred post-finalization followup failed for task %s call_id=%s",
                task_id,
                call_id,
                exc_info=True,
            )


async def deliver_task_followup_to_subagent(
    wm: Any,
    task_id: str,
    message: str,
    *,
    call_id: Optional[str] = None,
) -> None:
    """Deliver a committed TaskMailbox follow-up to a WORKING subagent-backed Task."""
    task = wm.tasks.get(task_id)
    if task is None or not task.subagent_id:
        return
    subagent_id = task.subagent_id
    service = _lookup_subagent_service()
    if service is None or getattr(service, "_shutting_down", False):
        return
    record = getattr(service, "_subagents", {}).get(subagent_id)
    if record is None:
        # Subagent is still being created/published while the Task is already WORKING
        # or reserved: buffer delivery so _create_locked drains it once published.
        if _pending_task_reservations.get(task_id) == subagent_id or subagent_id in getattr(
            service, "_creating_subagent_ids", set()
        ):
            _defer_subagent_followup(service, subagent_id, wm, task_id, message, call_id)
        return
    if record.closed:
        return

    # Finalization (or an active continue_subagent_task handoff) is a distinct window where
    # no turn is RUNNING yet. Retain the pending mailbox intent cleanly and drain it right
    # after the transition completes.
    if (
        record.id in getattr(service, "_finalizing_turns", {})
        and not _has_active_running_turn(service, record)
    ) or _pending_followup_reservations.get(task_id) is not None:
        _defer_subagent_followup(service, record.id, wm, task_id, message, call_id)
        return

    claimed_task = await _claim_followup_call_id_processing(
        wm,
        task_id,
        call_id,
        record=record,
        service=service,
        message=message,
    )
    if claimed_task is None:
        return

    async def _send_followup_turn() -> None:
        await service.send(
            subagent_id,
            SubagentTurnCreate(prompt=message, call_id=call_id),
            _from_task_continue=True,
            _task_review_cycle=claimed_task.review_cycle,
        )
        if call_id:
            await asyncio.shield(_ack_followup_call_id_delivered(wm, task_id, call_id))

    boundary_pair: Optional[Tuple[str, str]] = (task_id, call_id) if call_id else None
    try:
        if _has_active_running_turn(service, record):
            try:
                steer_resp = await service.steer(
                    subagent_id,
                    message,
                    _boundary_call_id=boundary_pair,
                )
            except Exception as steer_exc:
                if getattr(steer_exc, "status", None) == 409 and not record.closed:
                    if record.id in getattr(service, "_finalizing_turns", {}):
                        # Turn entered finalization concurrently; release claim back to
                        # pending and defer delivery until finalization finishes.
                        if call_id:
                            await asyncio.shield(
                                _pkg_attr(
                                    "_release_followup_call_id_to_pending",
                                    _release_followup_call_id_to_pending,
                                )(wm, task_id, call_id)
                            )
                        deferred_map = getattr(
                            service, "_pending_post_finalization_followups", None
                        )
                        if isinstance(deferred_map, dict):
                            bucket = deferred_map.setdefault(record.id, [])
                            if call_id is None or not any(item[3] == call_id for item in bucket):
                                bucket.append((wm, task_id, message, call_id))
                        return
                    if not _has_active_running_turn(service, record):
                        await _send_followup_turn()
                        return
                raise
            if steer_resp.delivery in {"in_flight", "restarted_with_salvage"}:
                if call_id:
                    await asyncio.shield(_ack_followup_call_id_delivered(wm, task_id, call_id))
            # Note: for delivery == "queued_boundary", steer_subagent_turn atomically
            # registered ``boundary_pair`` alongside the steer text under turns:{id}
            # before any await, so drain/discard handles ack/release together.
        else:
            await _send_followup_turn()
    except BaseException as exc:
        if call_id:
            pending_pairs = getattr(service, "_pending_boundary_steer_call_ids", {}).get(
                record.id, []
            )
            already_tracked_boundary = (task_id, call_id) in pending_pairs
            if not already_tracked_boundary and not any(t.call_id == call_id for t in record.turns):
                try:
                    await asyncio.shield(
                        _pkg_attr(
                            "_release_followup_call_id_to_pending",
                            _release_followup_call_id_to_pending,
                        )(wm, task_id, call_id)
                    )
                except Exception:
                    logger.debug(
                        "Failed to release followup call_id=%s on delivery error",
                        call_id,
                        exc_info=True,
                    )
        if isinstance(exc, Exception) and not isinstance(exc, (RuntimeError, ValueError, KeyError)):
            raise RuntimeError(getattr(exc, "detail", None) or str(exc)) from exc
        raise
