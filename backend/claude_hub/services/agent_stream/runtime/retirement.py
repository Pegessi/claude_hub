"""Retirement responsibilities for structured streams."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from ....models import AgentStreamEvent, AgentStreamEventType, AgentType
from ..base import NormalizeContext
from ..interrupted_turn import (
    _MAX_INTERRUPTED_TURNS,
    _MAX_TOOL_SUMMARIES_PER_TURN,
    InterruptedToolSummary,
    InterruptedTurnContext,
    clean_user_prompt_text,
    is_background_turn_metadata,
    summarize_tool_call,
)
from ..native import ProviderSession
from ..redaction import redact_event
from ..store import TurnLifecycleState
from .session_state import SessionState
from .values import ExternalTurnRetirement

logger = logging.getLogger("claude_hub.services.agent_stream.tailer")


class RetirementMixin(SessionState):
    """Retirement behavior on the sole session owner."""

    async def cancel_turn(self, expected_turn_id: Optional[str] = None) -> bool:
        """Cancel the active native turn or close a durable orphan.

        A backend restart loses the process-local ``_active_turn_id`` and
        provider guard, but an interrupted turn can remain open in the durable
        stream. In that state the frontend still renders Stop/Queue. Treat a
        Stop request as an explicit request to terminalize that latest orphan
        so the durable UI state and the actual idle runtime converge again.
        """
        transport = self._native_transport
        # A second Stop while the first one's provider teardown is still
        # running is idempotent: the cancelled edge is already durable and the
        # guard is released, so report success without awaiting the teardown.
        if self._turn_teardown_pending:
            if expected_turn_id is None or self._teardown_turn_id == expected_turn_id:
                return True
            await self._await_turn_teardown()
        async with self._send_lock:
            # The first Stop's background teardown can win the race with a
            # second caller that was already queued on the lock. Do NOT cancel
            # again (that would persist a second terminal edge); report the
            # in-flight Stop as the idempotent success it is when it targets
            # the same turn (or an untargeted manual Stop).
            if self._turn_teardown_pending:
                return expected_turn_id is None or self._teardown_turn_id == expected_turn_id
            if transport is not None and (
                transport.turn_in_flight
                or getattr(transport, "_delivery_uncertain", False)
                or getattr(transport, "_needs_abort", False)
            ):
                if transport.turn_in_flight:
                    if expected_turn_id is not None and self._active_turn_id != expected_turn_id:
                        return False
                    # MASO recovery can change durable conversation identity.
                    # Return success only after that cleanup has completed;
                    # other providers retain their responsive background Stop.
                    session = self._session_getter()
                    confirm_cleanup = session is not None and session.agent_type == AgentType.MASO
                    await self._cancel_active_turn_locked(
                        transport,
                        await_teardown=confirm_cleanup,
                        require_teardown=confirm_cleanup,
                    )
                    return True
                if self._active_turn_id is not None:
                    quarantined_turn_id = getattr(transport, "_quarantined_turn_id", None)
                    if (
                        expected_turn_id is not None
                        and self._active_turn_id != expected_turn_id
                        and quarantined_turn_id != expected_turn_id
                    ):
                        return False
                    await self._cancel_active_turn_locked(
                        transport, await_teardown=True, require_teardown=True
                    )
                    return True
                orphan = await self._store.latest_unfinished_turn()
                quarantined_turn_id = getattr(transport, "_quarantined_turn_id", None)
                if expected_turn_id is not None and quarantined_turn_id != expected_turn_id:
                    return False
                if orphan is not None:
                    await self._terminalize_orphaned_turn_locked(orphan)
                await self._cancel_active_turn_locked(
                    transport, await_teardown=True, require_teardown=True
                )
                return True

            return await self._recover_orphaned_turn_locked(expected_turn_id)

    async def retire_external_turn(self, expected_turn_id: str) -> ExternalTurnRetirement:
        """Retire one external turn and classify whether retry is safe.

        The normal Stop API intentionally returns only a boolean. External
        delivery deduplication needs a stronger contract: an absent active turn
        might never have started, might already have completed, or might have
        been superseded by another turn. Inspect and act under the send lock so
        completion and a newer send cannot change that answer between steps.
        """
        transport = self._native_transport
        async with self._send_lock:
            active_turn_id = self._active_turn_id
            turn_in_flight = bool(transport is not None and transport.turn_in_flight)
            if active_turn_id is not None:
                if active_turn_id != expected_turn_id:
                    return ExternalTurnRetirement.DIFFERENT_TURN
                if (
                    not (turn_in_flight or getattr(transport, "_delivery_uncertain", False))
                    or transport is None
                ):
                    return ExternalTurnRetirement.UNKNOWN
                await self._cancel_active_turn_locked(
                    transport,
                    await_teardown=True,
                    require_teardown=True,
                )
                return ExternalTurnRetirement.CANCELLED_MATCHING
            if turn_in_flight:
                return ExternalTurnRetirement.UNKNOWN

            snapshot = await self._store.inspect_turn_lifecycle(expected_turn_id)
            if snapshot.state == TurnLifecycleState.TERMINAL:
                return ExternalTurnRetirement.ALREADY_TERMINAL

            orphan = snapshot.latest_unfinished
            if orphan is not None:
                if orphan.turn_id != expected_turn_id:
                    return ExternalTurnRetirement.DIFFERENT_TURN
                if snapshot.state != TurnLifecycleState.UNFINISHED:
                    return ExternalTurnRetirement.UNKNOWN
                await self._terminalize_orphaned_turn_locked(orphan)
                return ExternalTurnRetirement.CANCELLED_MATCHING

            if snapshot.state == TurnLifecycleState.NOT_STARTED:
                return ExternalTurnRetirement.NOT_STARTED
            return ExternalTurnRetirement.UNKNOWN

    async def _recover_orphaned_turn_locked(self, expected_turn_id: Optional[str] = None) -> bool:
        """Explain and terminalize a turn owned by an earlier backend."""
        orphan = await self._store.latest_unfinished_turn()
        if orphan is None:
            return False
        if expected_turn_id is not None and orphan.turn_id != expected_turn_id:
            return False
        await self._terminalize_orphaned_turn_locked(orphan)
        return True

    async def _terminalize_orphaned_turn_locked(self, orphan: AgentStreamEvent) -> None:
        """Persist one already-identified orphan's interrupted terminal edge."""
        transport = self._native_transport
        delivery_uncertain = transport is not None and (
            getattr(transport, "_delivery_uncertain", False)
            or getattr(transport, "_needs_abort", False)
        )
        if orphan.agent_type == AgentType.MASO:
            # A fresh tailer has no in-memory cards. Rebuild pending
            # confirmations from the orphan and any contiguous preceding
            # steered turns in the same chain before retiring them.
            sequence = -1
            last_turn_steered = False
            current_turn_id: Optional[str] = None
            while True:
                page = await self._store.read_since(sequence, 500, compact=False)
                for event in page.events:
                    if event.type == AgentStreamEventType.TURN_STARTED:
                        if current_turn_id is not None and not last_turn_steered:
                            self._pending_approvals.clear()
                            self._blocking_approval_call_ids.clear()
                        current_turn_id = event.turn_id
                        last_turn_steered = False
                    elif event.type in {
                        AgentStreamEventType.APPROVAL_REQUIRED,
                        AgentStreamEventType.APPROVAL_RESOLVED,
                    }:
                        self._record_approval_card(event)
                    elif event.type == AgentStreamEventType.TURN_COMPLETED:
                        if event.payload.get("steered") is True:
                            last_turn_steered = True
                        else:
                            last_turn_steered = False
                            self._pending_approvals.clear()
                            self._blocking_approval_call_ids.clear()
                if not page.has_more:
                    break
                sequence = page.next_sequence
        # The terminal edges are persisted by ``_publish_turn_completion``, but
        # persistence alone does not wake completion owners: Goal admission and
        # scheduled Chat runs only advance through the post-persist observers.
        # Every other terminalization path notifies after publishing; the orphan
        # path must do the same, or a scheduled turn whose runtime died stays
        # RUNNING forever and blocks its FIFO backlog.
        extra_payload: Optional[Dict[str, Any]] = None
        if delivery_uncertain:
            extra_payload = {"delivery_uncertain": True}
            quarantined_id = getattr(transport, "_quarantined_turn_id", None)
            if isinstance(quarantined_id, str) and quarantined_id:
                extra_payload["quarantined_turn_id"] = quarantined_id
        completed = await self._publish_turn_completion(
            turn_id=orphan.turn_id,
            run_epoch=orphan.run_epoch,
            status="cancelled",
            error_message=self._deps._RUNTIME_INTERRUPTED_MESSAGE,
            extra_payload=extra_payload,
        )
        self._notify_post_persist(completed)

    async def _publish_turn_completion(
        self,
        *,
        turn_id: Optional[str],
        run_epoch: Optional[int],
        status: str,
        error_message: Optional[str] = None,
        extra_payload: Optional[Dict[str, Any]] = None,
    ) -> AgentStreamEvent:
        """Persist and fan out one authoritative terminal lifecycle edge."""
        session = self._session_getter()
        if session is None:
            raise RuntimeError("session no longer exists")
        ctx = NormalizeContext(
            session_id=self.session_id,
            tab_id=session.tab_id,
            agent_type=session.agent_type,
            run_epoch=run_epoch,
            turn_id=turn_id,
        )
        completed_payload: Dict[str, Any] = {"status": status}
        if extra_payload:
            completed_payload.update(extra_payload)
        if (
            not isinstance(completed_payload.get("usage"), dict)
            and completed_payload.get("steered") is not True
        ):
            fallback_usage = self.adapter.consume_turn_usage(ctx)
            if isinstance(fallback_usage, dict):
                completed_payload["usage"] = fallback_usage
        completed = ctx.event(
            AgentStreamEventType.TURN_COMPLETED,
            completed_payload,
        )
        if completed_payload.get("steered") is not True:
            self._stamp_turn_efficiency_usage(completed, self._native_transport, observe_event=True)
        # Runtime loss is not a user-requested cancellation. Persist a visible
        # terminal error before the completion so the reconstructed timeline
        # explains why output stopped. ``error`` is itself terminal on the
        # frontend and in orphan detection, so a later completion-write
        # failure still cannot leave the composer locked forever.
        if error_message is not None:
            error_payload: dict[str, Any] = {"message": error_message}
            if error_message == self._deps._RUNTIME_INTERRUPTED_MESSAGE:
                # Private diagnostic redaction may change the visible message.
                # Recovery must retain a machine-readable interruption cause.
                error_payload["runtime_interrupted"] = True
            interrupted = ctx.event(
                AgentStreamEventType.ERROR,
                error_payload,
            )
            try:
                await self._publish(redact_event(interrupted))
            except Exception:
                # The provider turn is already being retired. If even the
                # explanatory ERROR cannot be saved, no later provider record
                # can release a direct completion owner such as the Feishu
                # FIFO. Wake that process-local owner without inventing a
                # non-durable timeline edge.
                if self._is_live:
                    self._fanout_volatile_terminal_failure(completed)
                raise
        await self._publish(redact_event(completed))
        self._turn_completed_seen = True
        self._terminalize_native_runtime(status)
        return completed

    async def _cancel_active_turn_locked(
        self,
        transport: ProviderSession,
        *,
        error_message: Optional[str] = None,
        await_teardown: bool = False,
        require_teardown: bool = False,
    ) -> None:
        """Cancel the in-flight turn while ``_send_lock`` is held.

        The durable terminal edge is persisted and the Hub active-turn guard is
        released BEFORE the provider's interrupt/teardown. A persistent
        app-server can take its bounded time to confirm an interrupt or to
        kill+relaunch+resume; releasing first means a capacity-queued or wedged
        turn the user (or the watchdog) cancelled is never left holding the
        guard while that teardown runs, and the persisted/fanned ``cancelled``
        edge unlocks the composer immediately.

        ``await_teardown=False`` (manual user Stop): provider teardown runs in
        a background task — the cancel HTTP returns as soon as the terminal
        edge is durable, never waiting for the provider process to actually
        exit. Sends and the watchdog are serialized behind the teardown via the
        ``_turn_teardown_task`` barrier. ``await_teardown=True`` (steer,
        watchdog reap, shutdown) keeps the previous inline behavior because the
        caller immediately needs the torn-down transport. ``require_teardown``
        additionally propagates a provider stop failure when an external
        delivery claim must not be released without that confirmation.
        """
        turn_id = self._active_turn_id
        publish_error: Optional[Exception] = None
        completed: Optional[AgentStreamEvent] = None
        if turn_id is not None:
            try:
                completed = await self._publish_turn_completion(
                    turn_id=turn_id,
                    run_epoch=self._run_epoch,
                    status="cancelled",
                    error_message=error_message,
                )
            except Exception as exc:
                logger.exception(
                    "agent_stream store append failed for cancelled turn session %s",
                    self.session_id,
                )
                publish_error = exc
        user_initiated = error_message is None
        cancelled_snapshot = self._snapshot_active_turn() if user_initiated else None
        carried_turns = list(self._active_turn_carried_interrupted_turns) if user_initiated else []
        # Release the Hub-side guard now. Late records from the turn being
        # retired are filtered by the transport's discard-turn id; any that slip
        # through arrive with no owning turn after the terminal edge and are
        # dropped as unattributed, so they cannot pin the next turn.
        self._active_turn_id = None
        self._active_turn_metadata = None
        self._active_turn_summary = ""
        self._active_turn_provider_text = ""
        self._active_turn_images = []
        self._active_turn_carried_interrupted_turns = []
        # A cancelled turn can no longer answer a pending card or own an
        # outstanding tool wait; drop stale tracking so it cannot be resolved
        # against a later turn.
        self._pending_approvals.clear()
        self._clear_turn_tracking_state()
        session = self._session_getter()
        if session is not None:
            self.adapter.clear_turn_state(
                NormalizeContext(
                    session_id=self.session_id,
                    tab_id=session.tab_id,
                    agent_type=session.agent_type,
                    run_epoch=self._run_epoch,
                    turn_id=turn_id,
                )
            )
        if turn_id is not None and publish_error is None and completed is not None:
            self._notify_post_persist(completed)
        if hasattr(transport, "_last_cancelled_turn_retained"):
            setattr(transport, "_last_cancelled_turn_retained", None)
        # Provider teardown. It is bounded (a native interrupt waits on a short
        # grace and otherwise kill+relaunches) and never re-raises into a wedged
        # guard: the turn is already terminal Hub-side. Manual Stop backgrounds
        # it so the user keeps a responsive composer while the persistent
        # app-server is being killed/resumed; inline callers await it here.
        if await_teardown:
            try:
                await transport.cancel_active_turn()
                if (
                    turn_id is None
                    and not getattr(transport, "_delivery_uncertain", False)
                    and not getattr(transport, "_needs_abort", False)
                ):
                    self._native_terminal_status = None
            except Exception as exc:
                logger.exception(
                    "native provider cancel after terminalizing turn failed for session %s",
                    self.session_id,
                )
                if require_teardown:
                    raise RuntimeError("native provider turn cancellation failed") from exc
            finally:
                self._record_cancelled_turn_outcome(
                    transport,
                    cancelled_snapshot,
                    carried_turns,
                    user_initiated=user_initiated,
                )
                self._turn_teardown_pending = False
                self._teardown_turn_id = None
        else:
            self._spawn_turn_teardown(
                transport,
                turn_id,
                cancelled_snapshot=cancelled_snapshot,
                carried_turns=carried_turns,
                user_initiated=user_initiated,
            )
        if publish_error is not None:
            raise RuntimeError("turn stopped but its cancelled state could not be persisted") from (
                publish_error
            )

    def _snapshot_active_turn(self) -> Optional[InterruptedTurnContext]:
        turn_id = self._active_turn_id
        if turn_id is None:
            return None
        if is_background_turn_metadata(turn_id, self._active_turn_metadata):
            return None
        is_goal_turn = bool(
            isinstance(self._active_turn_metadata, dict)
            and self._active_turn_metadata.get("origin") == "goal"
        )
        vis_text = clean_user_prompt_text(self._active_turn_summary)
        usr_text = (
            vis_text
            if is_goal_turn
            else clean_user_prompt_text(
                self._active_turn_provider_text or self._active_turn_summary
            )
        )
        tool_summaries: List[InterruptedToolSummary] = []
        for cid, tinfo in self._active_turn_tool_calls.items():
            if not isinstance(tinfo, dict):
                continue
            status = tinfo.get("status")
            if status not in {"completed", "failed"}:
                continue
            tool_summaries.append(
                summarize_tool_call(
                    cid,
                    str(tinfo.get("name") or "Tool"),
                    tinfo.get("args") if isinstance(tinfo.get("args"), dict) else {},
                    str(status),
                    tinfo.get("result"),
                )
            )
        draft = (self._visible_assistant_text or self._assistant_text or "").strip()
        images = list(self._active_turn_images)
        raw_uuid = getattr(self._native_transport, "_input_message_uuid", None)
        provider_uuid = raw_uuid if isinstance(raw_uuid, str) and raw_uuid else None
        ctx = InterruptedTurnContext(
            turn_id=turn_id,
            user_text=usr_text,
            visible_text=vis_text,
            images=images,
            image_count=len(images),
            tool_summaries=tool_summaries[:_MAX_TOOL_SUMMARIES_PER_TURN],
            assistant_draft=draft,
            provider_message_uuid=provider_uuid,
        )
        return ctx if ctx.has_content() else None

    @staticmethod
    def _did_transport_retain_cancelled_turn(transport: ProviderSession) -> bool:
        explicit = getattr(transport, "last_cancelled_turn_retained", None)
        if isinstance(explicit, bool):
            return explicit
        raw = getattr(transport, "_last_cancelled_turn_retained", None)
        if isinstance(raw, bool):
            return raw
        if getattr(transport, "adapter_id", None) == "cursor-native":
            return False
        return bool(getattr(transport, "_conversation_id_verified", True))

    def _record_cancelled_turn_outcome(
        self,
        transport: ProviderSession,
        cancelled_snapshot: Optional[InterruptedTurnContext],
        carried_turns: List[InterruptedTurnContext],
        *,
        user_initiated: bool,
    ) -> None:
        if not user_initiated:
            return
        if self._did_transport_retain_cancelled_turn(transport):
            return
        persisted_uuids = getattr(transport, "_last_cancelled_persisted_uuids", None)
        if isinstance(persisted_uuids, set) and persisted_uuids:
            carried_turns = [
                item
                for item in carried_turns
                if not (
                    isinstance(item.provider_message_uuid, str)
                    and item.provider_message_uuid in persisted_uuids
                )
            ]
        combined: List[InterruptedTurnContext] = [
            *self._pending_interrupted_turns,
            *carried_turns,
        ]
        if cancelled_snapshot is not None and cancelled_snapshot.has_content():
            combined.append(cancelled_snapshot)
        deduped: List[InterruptedTurnContext] = []
        seen_ids: set[str] = set()
        for item in combined:
            tid = item.turn_id
            if isinstance(tid, str) and tid:
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
            deduped.append(item)
        self._pending_interrupted_turns = deduped[-_MAX_INTERRUPTED_TURNS:]

    def _spawn_turn_teardown(
        self,
        transport: ProviderSession,
        turn_id: Optional[str] = None,
        *,
        cancelled_snapshot: Optional[InterruptedTurnContext] = None,
        carried_turns: Optional[List[InterruptedTurnContext]] = None,
        user_initiated: bool = False,
    ) -> None:
        """Run ``transport.cancel_active_turn`` after the send lock is freed.

        The cancelled edge is already durable and the Hub guard is released;
        only the provider-side interrupt / kill+relaunch+resume remains, and it
        must not block the cancel response or hold the composer lock. The task
        re-acquires ``_send_lock`` (FIFO behind anyone already waiting) so the
        teardown completes before the watchdog can act and — together with the
        barrier awaited in ``send_message`` — before a new turn reaches the
        provider being replaced.
        """
        if self._turn_teardown_task is not None or self._turn_teardown_pending:
            return
        self._turn_teardown_pending = True
        self._teardown_turn_id = turn_id
        self._teardown_cancelled_snapshot = cancelled_snapshot
        self._teardown_carried_turns = list(carried_turns or [])
        self._teardown_user_initiated = user_initiated
        task = asyncio.create_task(
            self._run_turn_teardown(transport),
            name=f"agent-stream-cancel-teardown-{self.session_id[:8]}",
        )
        self._turn_teardown_task = task
        task.add_done_callback(self._turn_teardown_done)

    async def _run_turn_teardown(self, transport: ProviderSession) -> None:
        try:
            async with self._send_lock:
                teardown_turn_id = self._teardown_turn_id
                cancelled_snapshot = self._teardown_cancelled_snapshot
                carried_turns = list(self._teardown_carried_turns)
                user_initiated = self._teardown_user_initiated
                self._teardown_cancelled_snapshot = None
                self._teardown_carried_turns = []
                self._teardown_user_initiated = False
                try:
                    await transport.cancel_active_turn()
                    if (
                        teardown_turn_id is None
                        and not getattr(transport, "_delivery_uncertain", False)
                        and not getattr(transport, "_needs_abort", False)
                    ):
                        self._native_terminal_status = None
                except Exception:
                    logger.exception(
                        "native provider cancel teardown failed for session %s",
                        self.session_id,
                    )
                finally:
                    self._record_cancelled_turn_outcome(
                        transport,
                        cancelled_snapshot,
                        carried_turns,
                        user_initiated=user_initiated,
                    )
                self._turn_teardown_pending = False
                self._teardown_turn_id = None
        except asyncio.CancelledError:
            self._teardown_cancelled_snapshot = None
            self._teardown_carried_turns = []
            self._teardown_user_initiated = False
            self._turn_teardown_pending = False
            self._teardown_turn_id = None
            raise

    def _turn_teardown_done(self, task: "asyncio.Task[None]") -> None:
        if self._turn_teardown_task is task:
            self._turn_teardown_task = None
        self._turn_teardown_pending = False
        self._teardown_turn_id = None
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.exception(
                "agent_stream cancel teardown task failed for session %s",
                self.session_id,
                exc_info=exc,
            )

    async def _await_turn_teardown(self) -> None:
        """Block until any backgrounded Stop teardown has finished."""
        task = self._turn_teardown_task
        if task is not None:
            try:
                await task
            except Exception:
                logger.exception(
                    "waiting on cancel teardown failed for session %s", self.session_id
                )

    async def _reap_active_turn_locked(
        self, transport: ProviderSession, error_message: str
    ) -> bool:
        """Terminalize a wedged active turn while the send lock is held.

        Returns ``True`` when the provider was restarted in place (a TraeX/Codex
        interrupt could not be confirmed, so ``cancel_active_turn`` replaced the
        app-server and resumed the thread) and the push consumer should keep
        running; ``False`` when the process was stopped and the consumer should
        exit (the next send/subscribe restarts it).
        """
        await self._cancel_active_turn_locked(
            transport,
            error_message=error_message,
            await_teardown=True,
        )
        if getattr(transport, "_client_requested_stop", False):
            return True
        await transport.stop()
        return False

    async def _fail_active_turn(
        self,
        message: str,
        transport: ProviderSession,
        *,
        retryable: bool = False,
    ) -> Optional[AgentStreamEvent]:
        """Emit an ``error`` event and a failed ``turn_completed``.

        Called when a turn ends without a successful provider completion
        (nonzero exit, early EOF, or the persistent Codex server dying). The
        error message is surfaced from the provider's bounded stderr. Exactly
        one ``turn_completed(status=failed)`` is appended for the active turn
        so the frontend never leaves it pending.

        ``retryable`` marks a clean EOF that cut the model's final answer short
        (the message was still open): the failed completion carries
        ``retryable=True`` and the diagnostic ``error_message`` but NEVER the
        streamed prefix as ``assistant_text``/``final_text``, so the external
        channel can safely resend without delivering a truncated reply.

        This does NOT release the turn guard — the caller (EOF handler) is
        responsible for clearing ``_active_turn_id`` and calling
        ``acknowledge_turn_complete`` after this returns, so the failed
        completion is persisted before a new turn can start.
        """
        turn_id = self._active_turn_id
        if turn_id is None:
            return None
        session = self._session_getter()
        if session is None:
            return None
        ctx = NormalizeContext(
            session_id=self.session_id,
            tab_id=session.tab_id,
            agent_type=session.agent_type,
            run_epoch=self._run_epoch,
            turn_id=turn_id,
        )
        held = (
            self._goal_protocol_sanitizer.feed("", final=True)
            if self._goal_protocol_sanitizer is not None
            else ""
        )
        if held:
            self._visible_assistant_text += held
            try:
                await self._publish(
                    redact_event(ctx.event(AgentStreamEventType.TEXT_DELTA, {"text": held}))
                )
            except Exception:
                logger.exception(
                    "agent_stream store append failed for held text session %s",
                    self.session_id,
                )
        err_event = ctx.event(
            AgentStreamEventType.ERROR,
            {"message": message},
        )
        err_event = redact_event(err_event)
        try:
            await self._publish(err_event)
        except Exception:
            logger.exception(
                "agent_stream store append failed for error session %s",
                self.session_id,
            )
        failed_payload: Dict[str, Any] = {"status": "failed"}
        if retryable:
            # A clean EOF that cut the final answer mid-message: the streamed
            # prefix must never be attached (no assistant_text/final_text), and
            # the external channel needs a stable machine-readable cause to
            # resend rather than show a partial answer.
            failed_payload["retryable"] = True
            failed_payload["error_message"] = message
        usage = self.adapter.consume_turn_usage(ctx)
        if isinstance(usage, dict) and usage:
            failed_payload["usage"] = usage
        completed = ctx.event(
            AgentStreamEventType.TURN_COMPLETED,
            failed_payload,
        )
        self._stamp_turn_efficiency_usage(completed, transport, observe_event=True)
        completed = redact_event(completed)
        try:
            await self._publish(completed)
        except Exception:
            logger.exception(
                "agent_stream store append failed for turn_completed session %s",
                self.session_id,
            )
            return None
        self.adapter.clear_turn_state(ctx)
        self._turn_completed_seen = True
        self._terminalize_native_runtime("failed")
        return completed
