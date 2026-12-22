"""Turn execution, follow-up send/steer, cancellation, and retirement ops for SubagentService."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Awaitable, Dict, List, Optional, Tuple

from ..models.subagent import (
    Subagent,
    SubagentExtendResponse,
    SubagentSteerResponse,
    SubagentTurn,
    SubagentTurnCreate,
    SubagentTurnStatus,
    utc_now,
)
from .subagent_parent_notify import (
    apply_parent_notification_terminal,
    auto_notify_parent_after_grace,
    deliver_parent_notification,
)
from .subagent_salvage import collect_turn_salvage, format_timeout_error
from .subagent_task_lifecycle import (
    PreparedTaskFollowup,
    _retire_pending_notifications_on_record,
)
from .subagent_task_lifecycle import accept_subagent_task as lifecycle_accept_subagent_task
from .subagent_task_lifecycle import (
    cancel_task_review_for_subagent,
    confirm_subagent_owns_working_task,
    confirm_task_followup_for_spawn,
    deliver_manual_task_wakeup,
    drain_post_finalization_followups,
    is_task_review_in_flight,
    on_subagent_closed,
    on_subagent_interrupted,
    on_subagent_turn_finished,
    prepare_task_for_subagent_followup,
    reconcile_task_after_coordination_failure,
    release_boundary_steer_call_ids,
    rollback_task_followup,
    should_exempt_parent_retirement,
    should_keep_open_for_linked_task,
)
from .subagent_timeout import (
    TurnDeadlineController,
    TurnProgressSnapshot,
    acknowledge_turn_escalation,
    drain_queued_boundary_steer,
    extend_subagent_turn,
    schedule_retention_reaper,
    steer_subagent_turn,
)

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from .subagents import SubagentRuntime

logger = logging.getLogger("claude_hub.services.subagents")

_FINAL_TEXT_MAX_CHARS = 64_000
_CANCEL_JOIN_SECONDS = 30.0
_CHILD_CLOSE_WAIT_SECONDS = 10.0


def _subagents_attr(name: str, default: Any) -> Any:
    """Resolve patchable attributes on ``claude_hub.services.subagents`` for test monkeypatches."""
    mod = sys.modules.get("claude_hub.services.subagents")
    return getattr(mod, name, default) if mod is not None else default


class SubagentError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class SubagentInteractionRequired(RuntimeError):
    """The provider turn stopped for an approval or question nobody can answer."""


def _digest(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _turn_digest(req: SubagentTurnCreate) -> str:
    return _digest(
        req.model_dump(
            mode="json",
            exclude={"call_id"} | ({"notify_parent"} if req.notify_parent is None else set()),
        )
    )


def _error_text(exc: BaseException) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, str) and detail:
        return detail
    return str(exc) or type(exc).__name__


def _bounded_text(text: str) -> Tuple[str, bool]:
    if len(text) <= _FINAL_TEXT_MAX_CHARS:
        return text, False
    return (
        text[:_FINAL_TEXT_MAX_CHARS]
        + f"\n[... truncated by Claude Hub after {_FINAL_TEXT_MAX_CHARS} characters; "
        "open the subagent's Chat tab for the rest]",
        True,
    )


def _interaction_error(record: Subagent) -> str:
    where = f"its Chat (tab {record.tab_id}) in Web Chat"
    if record.solo_mode:
        hint = "Make the prompt self-contained, or re-run with --keep and answer in " + where + "."
    else:
        hint = (
            "Approvals are on (solo mode off, as inherited from the parent Chat or set with "
            "--no-solo). Re-run with --solo to skip approvals, or with --keep and approve in "
            + where
            + "."
        )
    return (
        "The subagent stopped for an approval or a question that `agent run` cannot answer; "
        "the turn was retired. " + hint
    )


class _SubagentTurnOpsMixin:
    """Turn follow-up, execution, cancellation, notification, and close operations."""

    if TYPE_CHECKING:
        path: Path
        runtime: SubagentRuntime
        archive_grace_seconds: float
        notify_grace_seconds: float
        timeout_retention_seconds: float
        _subagents: Dict[str, Subagent]
        _tasks: Dict[str, asyncio.Task[None]]
        _done: Dict[str, asyncio.Event]
        _controllers: Dict[str, TurnDeadlineController]
        _pending_boundary_steers: Dict[str, List[str]]
        _pending_boundary_steer_call_ids: Dict[str, List[Tuple[str, str]]]
        _pending_post_finalization_followups: Dict[str, List[Tuple[Any, str, str, Optional[str]]]]
        _restarting_for_steer: set[str]
        _finalizing_turns: Dict[str, str]
        _creating_subagent_ids: set[str]
        _pending_durable_records: Dict[str, Subagent]
        _pending_spawn_turns: set[str]
        _grace_close_tasks: Dict[str, asyncio.Task[Any]]
        _result_polled_turns: set[str]
        _background: set[asyncio.Task[Any]]
        _archived_lineage: Dict[str, Dict[str, Any]]
        _closing: set[str]
        _task_sync_closing: set[str]
        _retain_tasks: Dict[str, asyncio.Task[None]]
        _shutting_down: bool

        def _require_running_service(self) -> None: ...
        def _keyed(self, key: str) -> AbstractAsyncContextManager[None]: ...
        def get(self, subagent_id: str) -> Subagent: ...
        @staticmethod
        def _turn(record: Subagent, turn_id: Optional[str]) -> SubagentTurn: ...
        @staticmethod
        def _new_turn(
            call_id: Optional[str], timeout_seconds: float, digest: str
        ) -> SubagentTurn: ...
        def _track(self, coro: Awaitable[Any], name: str) -> asyncio.Task[Any]: ...
        def _build_turn_controller(
            self, record: Subagent, turn: SubagentTurn
        ) -> TurnDeadlineController: ...
        def _spawn(self, record: Subagent, turn: SubagentTurn, text: str, visible: str) -> None: ...
        async def _save(self, pending: Optional[Subagent] = None) -> None: ...
        async def _deliver_parent_advisory(
            self,
            record: Subagent,
            turn: SubagentTurn,
            advisory_kind: str,
            reason: str,
            progress: TurnProgressSnapshot,
        ) -> Optional[str]: ...
        async def _retire_parent_advisory(
            self, record: Subagent, turn: SubagentTurn, *, reason: str = "completed"
        ) -> int: ...

    async def send(
        self,
        subagent_id: str,
        req: SubagentTurnCreate,
        *,
        _from_task_continue: bool = False,
        _task_review_cycle: Optional[int] = None,
    ) -> Tuple[Subagent, SubagentTurn]:
        self._require_running_service()
        if _from_task_continue:
            finalizing_tid = self._finalizing_turns.get(subagent_id)
            done_ev = (
                self._done.get(finalizing_tid)
                if finalizing_tid is not None and finalizing_tid not in self._tasks
                else None
            )
            if done_ev is not None:
                try:
                    await asyncio.wait_for(done_ev.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
        async with self._keyed(f"turns:{subagent_id}"):
            record = self.get(subagent_id)
            digest = _turn_digest(req)
            if req.call_id is not None:
                for turn in record.turns:
                    if turn.call_id == req.call_id:
                        if turn.request_digest != digest:
                            raise SubagentError(
                                409,
                                f"call_id {req.call_id} was already used with a different request",
                            )
                        return record, turn
            if record.closed or record.id in self._closing:
                raise SubagentError(409, f"Subagent {subagent_id} is closed")
            if any(t.status == SubagentTurnStatus.RUNNING for t in record.turns):
                raise SubagentError(409, f"Subagent {subagent_id} is still running a turn")
            if record.id in self._finalizing_turns:
                raise SubagentError(
                    409,
                    f"Subagent {subagent_id} is still finalizing its previous turn",
                )
            retained = record.retain_until
            if retained is not None and retained <= utc_now():
                raise SubagentError(
                    409,
                    f"Subagent {subagent_id} timed out and its resume window closed at "
                    f"{retained.isoformat(timespec='seconds')}",
                )
            if (
                not record.keep
                and retained is None
                and not should_keep_open_for_linked_task(record)
            ):
                raise SubagentError(
                    409, "Only subagents created with keep=true accept follow-up turns"
                )
            followup_cycle: Optional[int] = _task_review_cycle
            prepared_followup: Optional[PreparedTaskFollowup] = None
            if record.task_id and not _from_task_continue:
                prepared_followup = await prepare_task_for_subagent_followup(
                    self,
                    record,
                    prompt=req.prompt,
                    call_id=req.call_id,
                    error_cls=SubagentError,
                )
                if prepared_followup is not None:
                    followup_cycle = prepared_followup.active_cycle
            lease_turn_id: Optional[str] = None
            if retained is not None:
                # Hot resume: the lease is replaced by this live turn.
                task = self._retain_tasks.pop(record.id, None)
                if task is not None:
                    task.cancel()
                record.retain_until = None
                lease_turn_id = record.turns[-1].turn_id if record.turns else None
            turn = self._new_turn(req.call_id, req.timeout_seconds, digest)
            turn.notify_parent = req.notify_parent or record.notify_parent
            if followup_cycle is not None:
                turn.task_review_cycle = followup_cycle
            record.turns.append(turn)
            self._pending_spawn_turns.add(turn.turn_id)

            def _restore_unsent_turn() -> None:
                self._pending_spawn_turns.discard(turn.turn_id)
                if turn in record.turns:
                    record.turns.remove(turn)
                if retained is not None:
                    # A failed save must not consume the timeout lease: the
                    # caller retries with the same call_id, and the record has
                    # to stay resumable (or be reaped) exactly as before.
                    record.retain_until = retained
                    if lease_turn_id is not None:
                        schedule_retention_reaper(self, record, lease_turn_id)

            save_attempted = False
            try:
                save_attempted = True
                try:
                    await self._save()
                except (OSError, ValueError, TypeError) as exc:
                    save_attempted = False
                    logger.exception("Failed to persist subagent turn on %s", subagent_id)
                    raise SubagentError(
                        503,
                        f"Could not record subagent state ({exc}); nothing was sent. "
                        "Retry with the same call_id.",
                    ) from exc

                # Revalidate closure, cancellation, & Task ownership immediately before spawning:
                # the Task, Subagent, or candidate turn may have changed while _save() awaited I/O.
                spawn_allowed = (
                    not self._shutting_down
                    and not record.closed
                    and record.id not in self._closing
                    and turn in record.turns
                    and record.turns[-1] is turn
                    and turn.status == SubagentTurnStatus.RUNNING
                    and turn.turn_id in self._pending_spawn_turns
                )
                if spawn_allowed and prepared_followup is not None:
                    spawn_allowed = await _subagents_attr(
                        "confirm_task_followup_for_spawn", confirm_task_followup_for_spawn
                    )(self, record, prepared_followup, candidate_turn=turn)
                elif spawn_allowed and record.task_id:
                    spawn_allowed = await confirm_subagent_owns_working_task(
                        record, expected_cycle=followup_cycle
                    )
                # Final synchronous gate after the last await: zero gap before _spawn().
                if (
                    not spawn_allowed
                    or self._shutting_down
                    or record.closed
                    or record.id in self._closing
                    or turn not in record.turns
                    or record.turns[-1] is not turn
                    or turn.status != SubagentTurnStatus.RUNNING
                    or turn.turn_id not in self._pending_spawn_turns
                    or any(
                        t.status == SubagentTurnStatus.RUNNING and t.turn_id != turn.turn_id
                        for t in record.turns
                    )
                ):
                    if self._shutting_down:
                        raise SubagentError(
                            503,
                            "Claude Hub is shutting down; the follow-up turn was not sent.",
                        )
                    raise SubagentError(
                        409,
                        f"Subagent {subagent_id} or its linked WorkspaceTask changed before spawn",
                    )
            except BaseException:
                _restore_unsent_turn()
                await asyncio.shield(
                    rollback_task_followup(prepared_followup, subagent_id=record.id)
                )
                if save_attempted:
                    # _save() shields its threaded write before re-raising CancelledError;
                    # always persist restored clean state so no phantom RUNNING turn remains.
                    try:
                        await asyncio.shield(self._save())
                    except Exception:
                        logger.exception("Failed to drop unspawned turn on %s", subagent_id)
                raise
            # Cancel any obsolete delayed grace-close timer before launching the new turn.
            stale_grace = self._grace_close_tasks.pop(record.id, None)
            if stale_grace is not None and not stale_grace.done():
                stale_grace.cancel()
            self._pending_spawn_turns.discard(turn.turn_id)
            self._spawn(record, turn, req.prompt, req.prompt)
            if prepared_followup is not None and prepared_followup.retired_prior_notify:
                self._track(self._save(), f"subagent-retire-notify-{record.id}")
            return record, turn

    async def cancel(
        self, subagent_id: str, turn_id: Optional[str] = None
    ) -> Tuple[Subagent, Optional[SubagentTurn]]:
        """Cancel the running turn (or active linked blind review), no-op once ended."""
        record = self.get(subagent_id)
        if turn_id is not None:
            turn = self._turn(record, turn_id)
            if turn.status == SubagentTurnStatus.RUNNING:
                self._acknowledge_turn_escalation(record, turn, "cancel")
                await self._retire_parent_advisory(record, turn, reason="cancelled_by_parent")
            await self._cancel_running(record, turn_id=turn_id)
            if record.task_id and not record.closed:
                await cancel_task_review_for_subagent(self, record, turn_id=turn_id)
            return record, turn
        for active_turn in record.turns:
            if active_turn.status == SubagentTurnStatus.RUNNING:
                self._acknowledge_turn_escalation(record, active_turn, "cancel")
                await self._retire_parent_advisory(
                    record, active_turn, reason="cancelled_by_parent"
                )
        await self._cancel_running(record)
        if record.task_id and not record.closed:
            await cancel_task_review_for_subagent(self, record)
        return record, (record.turns[-1] if record.turns else None)

    def _running_turn(self, record: Subagent) -> Optional[SubagentTurn]:
        for turn in reversed(record.turns):
            if turn.status == SubagentTurnStatus.RUNNING:
                return turn
        return None

    def _acknowledge_turn_escalation(
        self,
        record: Subagent,
        turn: SubagentTurn,
        action: str,
        *,
        unlock_renewal: bool = True,
    ) -> None:
        acknowledge_turn_escalation(self, record, turn, action, unlock_renewal=unlock_renewal)

    def _reset_tab_efficiency(self, tab_id: str) -> None:
        if self.runtime.reset_efficiency is not None:
            try:
                self.runtime.reset_efficiency(tab_id)
            except Exception:
                logger.debug("Failed to reset efficiency tracker for tab %s", tab_id, exc_info=True)

    async def steer(
        self,
        subagent_id: str,
        message: str,
        *,
        restart_with_salvage: bool = False,
        _boundary_call_id: Optional[Tuple[str, str]] = None,
    ) -> SubagentSteerResponse:
        """Steer a running subagent in place without rejecting with 409 Still running."""
        return await steer_subagent_turn(
            self,
            subagent_id,
            message,
            restart_with_salvage=restart_with_salvage,
            error_cls=SubagentError,
            digest_fn=_digest,
            boundary_call_id=_boundary_call_id,
        )

    async def extend(
        self,
        subagent_id: str,
        minutes: float,
        *,
        reason: Optional[str] = None,
    ) -> SubagentExtendResponse:
        """Explicitly extend a running subagent's budget and unlock auto-renewal."""
        return await extend_subagent_turn(
            self,
            subagent_id,
            minutes,
            reason=reason,
            error_cls=SubagentError,
        )

    async def close(self, subagent_id: str, reason: str = "closed by caller") -> Subagent:
        record = self.get(subagent_id)
        if not await self._close(record, reason) and not record.closed:
            raise SubagentError(
                503,
                "Archiving the subagent's Chat tab failed; it stays open, retry close",
            )
        return record

    async def close_for_task_sync(self, subagent_id: str, reason: str) -> Subagent:
        """Close a linked subagent triggered by WorkspaceTask acceptance/abort (no loop-back)."""
        record = self.get(subagent_id)
        if not await self._close(record, reason, from_task_sync=True) and not record.closed:
            raise SubagentError(
                503,
                "Archiving the subagent's Chat tab failed; it stays open, retry close",
            )
        return record

    async def accept_task(self, subagent_id: str) -> Subagent:
        """Accept the WorkspaceTask linked to ``subagent_id`` and close the subagent."""
        self._require_running_service()
        return await lifecycle_accept_subagent_task(self, subagent_id, error_cls=SubagentError)

    @staticmethod
    def _is_review_gating_parent_notify(record: Subagent) -> bool:
        if not record.task_id:
            return False
        from .subagent_task_lifecycle import get_workspace_manager

        try:
            wm = get_workspace_manager()
            task = wm.tasks.get(record.task_id)
        except Exception:
            return False
        return is_task_review_in_flight(wm, task)

    async def _mark_pending_notify_skipped_for_retired_parent(self, record: Subagent) -> bool:
        if not record.parent_tab_id:
            return False
        parent = self.runtime.get_tab(record.parent_tab_id)
        if parent is not None and not parent.archived:
            return False
        changed = False
        for turn in record.turns:
            if turn.status != SubagentTurnStatus.RUNNING and turn.parent_notify_status == "pending":
                turn.parent_notify_status = "skipped"
                turn.parent_notify_error = "Parent Chat is archived or deleted"
                changed = True
        return changed

    async def _on_parent_retired_while_detached(self, record: Subagent) -> None:
        if await self._mark_pending_notify_skipped_for_retired_parent(record):
            try:
                await self._save()
            except Exception:
                logger.exception("Failed to save detached notify skip for %s", record.id)

    async def purge_by_name_prefix(self, prefix: str = "Patrol triage: ") -> List[str]:
        """Remove legacy subagent records (and their owned tabs) matching ``prefix``."""
        from .subagent_defaults import purge_subagents_by_name_prefix

        return await purge_subagents_by_name_prefix(self, prefix)

    async def _execute(
        self,
        record: Subagent,
        turn: SubagentTurn,
        text: str,
        visible: str,
        *,
        controller: Optional[TurnDeadlineController] = None,
    ) -> None:
        status = SubagentTurnStatus.FAILED
        final_text: Optional[str] = None
        truncated = False
        error: Optional[str] = None

        if controller is None:
            controller = self._build_turn_controller(record, turn)
            self._controllers[turn.turn_id] = controller
        handled_by_task_lifecycle = bool(record.task_id)
        try:
            try:
                assert record.tab_id is not None
                answer = await self.runtime.run_turn(
                    record.tab_id,
                    text,
                    turn.turn_id,
                    visible,
                    turn.timeout_seconds,
                    deadline_controller=controller,
                )
                status = SubagentTurnStatus.COMPLETED
                final_text, truncated = _bounded_text(answer)
            except asyncio.CancelledError:
                # Cancellation is this record's own decision (cancel/close/shutdown);
                # the adapter has already retired the provider turn.
                if self._shutting_down:
                    error = "Claude Hub shut down before this subagent turn finished"
                else:
                    status, error = SubagentTurnStatus.CANCELLED, "Cancelled"
            except TimeoutError:
                # Claim finalization synchronously BEFORE publishing TIMEOUT or awaiting salvage
                # so send() cannot slip into the same review cycle while salvage collects.
                self._finalizing_turns[record.id] = turn.turn_id
                status = SubagentTurnStatus.TIMEOUT
                turn.status = SubagentTurnStatus.TIMEOUT
                turn.timeout_seconds = controller.effective_timeout_seconds
                turn.renewal_count = controller.renewal_count
                turn.wind_down_issued = controller.wind_down_issued
                if (
                    not record.keep
                    and self.timeout_retention_seconds > 0
                    and not self._shutting_down
                ):
                    record.retain_until = utc_now() + timedelta(
                        seconds=self.timeout_retention_seconds
                    )
                turn.salvage = await collect_turn_salvage(
                    self.runtime.collect_salvage, record, turn
                )
                error = format_timeout_error(record, turn)
            except SubagentInteractionRequired:
                error = _interaction_error(record)
            except Exception as exc:
                error = _error_text(exc)
            finally:
                self._controllers.pop(turn.turn_id, None)
            if status != SubagentTurnStatus.TIMEOUT:
                turn.timeout_seconds = controller.effective_timeout_seconds
                turn.renewal_count = controller.renewal_count
                turn.wind_down_issued = controller.wind_down_issued
            # Claim finalization synchronously BEFORE transitioning turn.status out of RUNNING
            # so send() cannot slip into the gap while async git collection / Task handoff runs.
            self._finalizing_turns[record.id] = turn.turn_id
            turn.status = status
            turn.final_text = final_text
            turn.final_text_truncated = truncated
            turn.error = error
            turn.completed_at = utc_now()
            if record.parent_tab_id and turn.advisory_message_id:
                await self._retire_parent_advisory(record, turn, reason=f"turn_{status.value}")
            if (
                status == SubagentTurnStatus.COMPLETED
                and record.id not in self._restarting_for_steer
                and not self._shutting_down
                and self._pending_boundary_steers.get(record.id)
            ):
                if await drain_queued_boundary_steer(self, record, turn, digest_fn=_digest):
                    return
            else:
                self._pending_boundary_steers.pop(record.id, None)
                discarded_steer_call_ids = self._pending_boundary_steer_call_ids.pop(record.id, [])
                if discarded_steer_call_ids:
                    await release_boundary_steer_call_ids(discarded_steer_call_ids)
            self._tasks.pop(turn.turn_id, None)
            if (
                record.task_id
                and record.id not in self._restarting_for_steer
                and not self._shutting_down
            ):
                try:
                    handled_by_task_lifecycle = await _subagents_attr(
                        "on_subagent_turn_finished", on_subagent_turn_finished
                    )(
                        self,
                        record,
                        turn,
                        from_task_sync=(record.id in self._task_sync_closing),
                    )
                except Exception as coord_exc:
                    logger.exception(
                        "Task lifecycle coordination failed after turn %s for subagent %s",
                        turn.turn_id,
                        record.id,
                    )
                    # Fail closed for linked Tasks: never fall through to plain unreviewed wakeup,
                    # and reconcile a stranded WORKING Task to FAILED + blocked parent wakeup.
                    handled_by_task_lifecycle = True
                    await reconcile_task_after_coordination_failure(
                        self,
                        record,
                        turn,
                        error=str(coord_exc) or type(coord_exc).__name__,
                        from_task_sync=(record.id in self._task_sync_closing),
                    )
        finally:
            if self._finalizing_turns.get(record.id) == turn.turn_id:
                self._finalizing_turns.pop(record.id, None)
        should_notify = (
            not record.task_id
            and not handled_by_task_lifecycle
            and status
            in {SubagentTurnStatus.COMPLETED, SubagentTurnStatus.FAILED, SubagentTurnStatus.TIMEOUT}
            and bool(record.parent_tab_id)
            and record.id not in self._restarting_for_steer
            and not self._shutting_down
        )
        if should_notify:
            turn.parent_notify_status = "skipped" if turn.notify_parent == "never" else "pending"
        try:
            await self._save()
        except Exception:
            logger.exception("Failed to persist subagent turn %s", turn.turn_id)
        finally:
            event = self._done.pop(turn.turn_id, None)
            if event is not None:
                event.set()
        deferred_followups = self._pending_post_finalization_followups.pop(record.id, [])
        if deferred_followups and not self._shutting_down and not record.closed:
            self._track(
                drain_post_finalization_followups(deferred_followups),
                f"subagent-post-fin-followup-{record.id}",
            )
        if should_notify:
            try:
                if turn.notify_parent == "always":
                    async with self._keyed(f"notify:{turn.turn_id}"):
                        if turn.parent_notify_status == "pending":
                            await self._deliver_parent_notification(record, turn)
                elif turn.notify_parent == "auto":
                    self._track(
                        self._auto_notify_parent_after_grace(record, turn),
                        f"subagent-notify-{turn.turn_id}",
                    )
            except Exception:
                logger.exception("Failed to notify parent for subagent turn %s", turn.turn_id)
        if (
            not record.keep
            and not should_keep_open_for_linked_task(record)
            and not record.closed
            and record.id not in self._closing
            and record.id not in self._restarting_for_steer
            and not self._shutting_down
        ):
            if status == SubagentTurnStatus.TIMEOUT and record.retain_until is not None:
                # Keep the Chat hot for one follow-up turn instead of archiving
                # work the caller may want to finish seconds later.
                schedule_retention_reaper(self, record, turn.turn_id)
            else:
                prev_grace = self._grace_close_tasks.pop(record.id, None)
                if prev_grace is not None and not prev_grace.done():
                    prev_grace.cancel()
                grace_task = self._track(
                    self._close_after_grace(
                        record,
                        f"turn {status.value}",
                        origin_turn_id=turn.turn_id,
                    ),
                    f"subagent-close-{record.id}",
                )
                self._grace_close_tasks[record.id] = grace_task

    async def _auto_notify_parent_after_grace(self, record: Subagent, turn: SubagentTurn) -> None:
        await auto_notify_parent_after_grace(self, record, turn, error_text_fn=_error_text)

    async def _deliver_parent_notification(
        self,
        record: Subagent,
        turn: SubagentTurn,
        *,
        call_id: Optional[str] = None,
        raise_on_error: bool = False,
    ) -> None:
        await deliver_parent_notification(
            self,
            record,
            turn,
            call_id=call_id,
            raise_on_error=raise_on_error,
            error_text_fn=_error_text,
            error_cls=SubagentError,
        )

    async def notify_parent(
        self, subagent_id: str, turn_id: Optional[str] = None
    ) -> Tuple[Subagent, SubagentTurn]:
        self._require_running_service()
        record = self.get(subagent_id)
        turn = self._turn(record, turn_id)
        if turn.status == SubagentTurnStatus.RUNNING:
            raise SubagentError(409, "Subagent turn is still running")
        if not record.parent_tab_id:
            raise SubagentError(409, "Subagent has no parent Chat")
        if record.task_id:
            call_id = f"subagent-task-manual:{record.task_id}:{turn.turn_id}:{uuid.uuid4().hex[:8]}"
            await deliver_manual_task_wakeup(
                self,
                record,
                turn,
                call_id=call_id,
                error_cls=SubagentError,
            )
            return record, turn
        async with self._keyed(f"notify:{turn.turn_id}"):
            call_id = f"subagent-result:{record.id}:{turn.turn_id}"
            if turn.parent_notify_status in {"failed", "skipped", "delivered"}:
                call_id = (
                    f"subagent-result-manual:{record.id}:{turn.turn_id}:{uuid.uuid4().hex[:8]}"
                )
            # Already queued: leave its receipt and terminal observer intact.
            if turn.parent_notify_status != "queued":
                await self._deliver_parent_notification(
                    record, turn, call_id=call_id, raise_on_error=True
                )
        return record, turn

    def observe_parent_notification_terminal(
        self, message_id: str, state: str, error: Optional[str] = None
    ) -> None:
        if not apply_parent_notification_terminal(
            self._subagents.values(), message_id, state, error
        ):
            return
        if not self._shutting_down:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            self._track(self._save(), f"subagent-notify-terminal-{message_id}")

    async def _close_after_grace(
        self,
        record: Subagent,
        reason: str,
        *,
        origin_turn_id: Optional[str] = None,
    ) -> None:
        current_task = asyncio.current_task()
        try:
            if self.archive_grace_seconds > 0:
                await asyncio.sleep(self.archive_grace_seconds)
            if (
                record.closed
                or record.id in self._closing
                or record.id in self._restarting_for_steer
                or record.id in self._finalizing_turns
                or self._shutting_down
                or record.keep
            ):
                return
            if (
                origin_turn_id is not None
                and record.turns
                and record.turns[-1].turn_id != origin_turn_id
            ):
                # A newer turn (e.g. continuation/rework) superseded this delayed close.
                return
            if any(t.status == SubagentTurnStatus.RUNNING for t in record.turns):
                return
            if should_keep_open_for_linked_task(record):
                # Linked Task was reopened into active delivery/review during the grace window.
                return
            await self._close(record, reason)
        finally:
            if self._grace_close_tasks.get(record.id) is current_task:
                self._grace_close_tasks.pop(record.id, None)

    async def _cancel_running(
        self,
        record: Subagent,
        *,
        turn_id: Optional[str] = None,
        sync_task: bool = True,
    ) -> None:
        current = asyncio.current_task()
        candidate_turn_ids = {
            t.turn_id
            for t in record.turns
            if t.status == SubagentTurnStatus.RUNNING
            and (turn_id is None or t.turn_id == turn_id)
            and self._tasks.get(t.turn_id) is not current
        }
        tasks = [
            self._tasks[tid]
            for tid in candidate_turn_ids
            if tid in self._tasks and self._tasks[tid] is not current
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            _done, pending = await asyncio.wait(
                tasks, timeout=_subagents_attr("_CANCEL_JOIN_SECONDS", _CANCEL_JOIN_SECONDS)
            )
            if pending:
                logger.warning(
                    "%d subagent turn task(s) on %s did not finish cancelling within %.1fs",
                    len(pending),
                    record.id,
                    _CANCEL_JOIN_SECONDS,
                )
        # Only finalize targeted turns whose LIVE coroutine is absent or already done.
        # Never touch a newly spawned turn or a coroutine that is still running.
        # Turns still in _pending_spawn_turns are explicitly invalidated (CANCELLED)
        # so the in-flight spawn gate aborts cleanly without double task-sync failure.
        unstarted: List[SubagentTurn] = []
        invalidated_pending: List[SubagentTurn] = []
        cancel_now = utc_now()
        for active_turn in record.turns:
            if (
                active_turn.turn_id in candidate_turn_ids
                and active_turn.status == SubagentTurnStatus.RUNNING
            ):
                live_task = self._tasks.get(active_turn.turn_id)
                if live_task is not None and (live_task is current or not live_task.done()):
                    continue
                was_pending_spawn = active_turn.turn_id in self._pending_spawn_turns
                self._pending_spawn_turns.discard(active_turn.turn_id)
                active_turn.status = SubagentTurnStatus.CANCELLED
                active_turn.error = "Cancelled"
                active_turn.completed_at = cancel_now
                self._tasks.pop(active_turn.turn_id, None)
                self._controllers.pop(active_turn.turn_id, None)
                ev = self._done.pop(active_turn.turn_id, None)
                if ev is not None:
                    ev.set()
                if was_pending_spawn:
                    invalidated_pending.append(active_turn)
                else:
                    unstarted.append(active_turn)
        if unstarted or invalidated_pending:
            try:
                await self._save()
            except Exception:
                logger.exception("Failed to persist cancelled unstarted turn on %s", record.id)
        if unstarted:
            if (
                sync_task
                and record.task_id
                and record.id not in self._task_sync_closing
                and record.id not in self._restarting_for_steer
                and not self._shutting_down
            ):
                for cancelled_turn in unstarted:
                    try:
                        await _subagents_attr(
                            "on_subagent_turn_finished", on_subagent_turn_finished
                        )(self, record, cancelled_turn, from_task_sync=False)
                    except Exception:
                        logger.exception(
                            "Failed to sync task %s after cancelling unstarted turn %s",
                            record.task_id,
                            cancelled_turn.turn_id,
                        )

    async def _close(self, record: Subagent, reason: str, *, from_task_sync: bool = False) -> bool:
        """Close ``record``; False (and still open, so retryable) if its tab would not archive."""
        if record.closed:
            return True
        if record.id in self._closing:
            return False
        # Claim first: a cancelled turn task must not start its own close. The
        # record reports closed only after its tab is archived, so no reader
        # sees a closed subagent whose Chat is still live. An interrupted close
        # (shutdown) leaves the record open for the next start to reconcile.
        self._closing.add(record.id)
        if from_task_sync:
            self._task_sync_closing.add(record.id)
        had_active_work = any(t.status == SubagentTurnStatus.RUNNING for t in record.turns) or (
            record.id in self._finalizing_turns
        )
        completed_close = False
        try:
            task = self._retain_tasks.pop(record.id, None)
            if task is not None:
                task.cancel()
            record.retain_until = None
            await self._cancel_running(record, sync_task=False)
            if record.task_id:
                _retire_pending_notifications_on_record(record)
            if record.tab_id:
                tab = self.runtime.get_tab(record.tab_id)
                # A tab the user unarchived was detached from this record: keep it.
                if tab is not None and tab.subagent_id == record.id:
                    if not await self._archive_tab(record.tab_id):
                        # Not closed: its tab is live, and the retirement that
                        # closes descendants has not happened. Retry later.
                        return False
            # Close children directly rather than relying on the tab retirement
            # callback alone: an archive that failed after flagging the tab
            # archived never emitted it, and a retry finds the tab archived.
            if record.tab_id:
                for child in [
                    item
                    for item in self._subagents.values()
                    if item.parent_tab_id == record.tab_id and not item.closed
                ]:
                    if should_exempt_parent_retirement(child):
                        continue
                    if not await self._close_child(child):
                        # The parent stays open, so a retry reaches the child.
                        return False
            record.closed = True
            record.closed_at = utc_now()
            record.close_reason = reason
            completed_close = True
        finally:
            self._closing.discard(record.id)
            if from_task_sync:
                self._task_sync_closing.discard(record.id)
            if (
                not completed_close
                and not from_task_sync
                and record.task_id
                and not self._shutting_down
                and (
                    had_active_work
                    or any(t.status == SubagentTurnStatus.CANCELLED for t in record.turns[-1:])
                )
            ):
                try:
                    await asyncio.shield(self._save())
                except Exception:
                    logger.debug(
                        "Failed to persist cancelled turn after partial close on %s",
                        record.id,
                        exc_info=True,
                    )
                try:
                    await asyncio.shield(
                        on_subagent_interrupted(
                            record,
                            reason=(
                                f"Linked subagent {record.id} worker cancelled during close "
                                f"({reason}), while tab archival remained retryable"
                            ),
                        )
                    )
                except Exception:
                    logger.exception(
                        "Failed to reconcile task %s after partial close of subagent %s",
                        record.task_id,
                        record.id,
                    )
        try:
            try:
                await self._save()
            except Exception:
                logger.exception("Failed to persist closing subagent %s", record.id)
        finally:
            if not from_task_sync and record.task_id and not self._shutting_down:
                try:
                    await asyncio.shield(on_subagent_closed(record, reason=reason))
                except Exception:
                    logger.exception(
                        "Failed to sync linked task %s after closing subagent %s",
                        record.task_id,
                        record.id,
                    )
        return True

    async def _close_child(self, child: Subagent) -> bool:
        """Close a child subagent, waiting out a close already in progress."""
        if await self._close(child, "parent subagent closed"):
            return True
        deadline = asyncio.get_running_loop().time() + _CHILD_CLOSE_WAIT_SECONDS
        while child.id in self._closing and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        return child.closed

    async def _archive_tab(self, tab_id: str) -> bool:
        """Archive a subagent tab; True when it is archived or already gone."""
        tab = self.runtime.get_tab(tab_id)
        if tab is None or tab.archived:
            return True
        try:
            await self.runtime.archive_tab(tab_id)
        except Exception:
            logger.exception("Failed to archive subagent tab %s", tab_id)
            return False
        return True

    def _on_tab_retired(self, tab_id: str) -> None:
        affected = [
            s
            for s in self._subagents.values()
            if not s.closed
            and s.id not in self._closing
            and (s.parent_tab_id == tab_id or s.tab_id == tab_id)
        ]
        if not affected or self._shutting_down:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        for record in affected:
            if record.parent_tab_id == tab_id and record.tab_id != tab_id:
                if should_exempt_parent_retirement(record):
                    logger.info(
                        "Detaching subagent %s from retired parent tab %s (active task %s)",
                        record.id,
                        tab_id,
                        record.task_id,
                    )
                    self._track(
                        self._on_parent_retired_while_detached(record),
                        f"subagent-detach-{record.id}",
                    )
                    continue
                reason = "parent tab archived or deleted"
            else:
                reason = "subagent tab archived or deleted"
            self._track(self._close(record, reason), f"subagent-close-{record.id}")
