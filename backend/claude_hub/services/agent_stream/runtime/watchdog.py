"""Watchdog responsibilities for structured streams."""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from ....models import (
    AgentRuntimeStatus,
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
)
from ...goal_signals import parse_goal_signal
from ..activity_labels import (
    FAILED_TURN_DETAIL,
    IDLE_DETAIL,
    tool_activity_label,
)
from ..base import NormalizeContext, is_substantive_answer
from ..native import ProviderSession
from ..redaction import redact_event
from .session_state import SessionState
from .values import NativeRuntimeSnapshot

logger = logging.getLogger("claude_hub.services.agent_stream.tailer")


class WatchdogMixin(SessionState):
    """Watchdog behavior on the sole session owner."""

    def _clear_turn_tracking_state(self) -> None:
        """Clear per-turn tool/subagent/approval/queue/goal-grace trackers."""
        self._active_tool_call_ids.clear()
        self._active_tool_call_origins.clear()
        self._active_tool_started_at.clear()
        self._active_turn_tool_calls.clear()
        self._active_subagent_threads.clear()
        self._blocking_approval_call_ids.clear()
        self._provider_retry_until.clear()
        self._reset_queue_wait_state()
        self._goal_terminal_at = None

    def _prune_expired_provider_retries(self, now: Optional[float] = None) -> bool:
        """Prune finished provider retry sleeps and advance ``_last_event_at`` to wake time."""
        if not self._provider_retry_until:
            return False
        current = time.monotonic() if now is None else now
        expired_wake: Optional[float] = None
        for agent_id, wake_at in list(self._provider_retry_until.items()):
            if current >= wake_at:
                self._provider_retry_until.pop(agent_id, None)
                if expired_wake is None or wake_at > expired_wake:
                    expired_wake = wake_at
        if expired_wake is not None:
            if self._last_event_at is None or expired_wake > self._last_event_at:
                self._last_event_at = expired_wake
        return bool(self._provider_retry_until)

    def _reset_turn_watchdog_state(self) -> None:
        """Initialize this turn's clocks, output buffers and external-wait tracking."""
        # Idle provider notifications can leave an old activity stamp behind.
        # A new turn must start its own budget, before its first provider event.
        self._last_event_at = time.monotonic()
        self._turn_in_flight_since = None
        self._assistant_text = ""
        self._visible_assistant_text = ""
        self._final_assistant_text = ""
        self._final_text_after_tool = False
        self._clear_turn_tracking_state()

    def _reset_successor_turn_state(self) -> None:
        """Start a successor turn on top of an open tree that still has children.

        A next-turn takeover hands the Hub turn lane to a new turn while the
        earlier turn's native sub-agents and their tool calls keep running. That
        new turn therefore needs its own clocks, output buffers and queue-wait
        tracking, but the trackers that describe the still-running children and
        their approvals must survive: clearing them would hide live sub-agents
        from the watchdog, from approval routing and from the sub-agent status
        derivation for the rest of the tree.
        """
        self._last_event_at = time.monotonic()
        self._turn_in_flight_since = None
        self._assistant_text = ""
        self._visible_assistant_text = ""
        self._final_assistant_text = ""
        self._final_text_after_tool = False
        self._reset_queue_wait_state()
        self._goal_terminal_at = None

    def _reset_queue_wait_state(self) -> None:
        """Clear the capacity-queue waiting tracking for the active turn.

        Called on every turn boundary (reset, completion, cancel, EOF) and the
        moment real model output proves generation has begun, so a queue stretch
        can never leak across turns or linger after the model starts producing.
        """
        self._waiting_for_model_capacity = False
        self._queued_since = None
        self._last_queue_at = None
        self._last_persisted_queue_text = None

    def _terminalize_native_runtime(self, status: Any) -> None:
        if status == "completed":
            self._native_terminal_status = NativeRuntimeSnapshot(
                status=AgentRuntimeStatus.IDLE,
                detail=IDLE_DETAIL,
            )
            return
        # Provider wording ("error", "interrupted", "cancelled") is worth
        # keeping, but only next to a human sentence.
        reason = status.strip() if isinstance(status, str) and status.strip() else "failed"
        detail = FAILED_TURN_DETAIL if reason == "failed" else f"{FAILED_TURN_DETAIL} ({reason})"
        self._native_terminal_status = NativeRuntimeSnapshot(
            status=AgentRuntimeStatus.ATTENTION,
            detail=detail,
        )

    def _refresh_background_activity_stamp(self) -> bool:
        """Advance ``_last_event_at`` when provider background work reports progress."""
        transport = self._native_transport
        bg_check = getattr(transport, "has_pending_background_work", None)
        has_bg_work = bool(callable(bg_check) and bg_check())
        if not has_bg_work and self._active_turn_id is not None:
            session = self._session_getter()
            tab_id = session.tab_id if session is not None else ""
            if tab_id and self._deps.has_running_hub_subagents(tab_id):
                has_bg_work = True
        if has_bg_work or self._active_subagent_threads:
            bg_at_fn = getattr(transport, "latest_background_activity_monotonic", None)
            if callable(bg_at_fn):
                bg_at = bg_at_fn()
                if (
                    isinstance(bg_at, (int, float))
                    and not isinstance(bg_at, bool)
                    and (self._last_event_at is None or bg_at > self._last_event_at)
                ):
                    self._last_event_at = float(bg_at)
        return has_bg_work

    def _waiting_for_external_activity(self) -> bool:
        """True while the model is legitimately blocked on a tool, question, or retry sleep.

        Those waits are not model-stream gaps: a test suite, shell command,
        subagent, approval answer, or provider-declared retry backoff can take
        longer than the streaming timeout without producing model deltas.
        """
        has_active_retry = self._prune_expired_provider_retries()
        has_bg_work = self._refresh_background_activity_stamp()
        return bool(
            self._active_tool_call_ids
            or self._active_subagent_threads
            or self._blocking_approval_call_ids
            or self._waiting_for_model_capacity
            or has_active_retry
            or has_bg_work
        )

    def _stream_inactive(self) -> bool:
        """True if model output has been silent past the inactivity timeout.

        Every accepted provider record refreshes the activity stamp, while
        outstanding tool calls and blocking questions suppress the watchdog
        entirely. A Goal turn whose terminal envelope already arrived is owned
        by the shorter Goal-terminal grace instead. Total wall-clock duration
        is intentionally not capped: an active agent can legitimately work for
        more than an hour.
        """
        if self._waiting_for_external_activity() or self._goal_terminal_at is not None:
            return False
        last = self._last_event_at
        if last is None:
            return False
        silence_for = time.monotonic() - last
        return (
            silence_for > self._deps.STREAM_INACTIVITY_TIMEOUT_S
            and silence_for >= self._deps._MIN_TURN_SILENCE_S
        )

    def _turn_hard_liveness_expired(self) -> bool:
        """True when an active turn has emitted NOTHING past the outer bound.

        This is the fail-safe behind :meth:`_stream_inactive`: it is not
        suppressed by an outstanding tool call, because a persistent
        app-server frozen mid-tool (or a process that vanished without an EOF)
        keeps that tool open indefinitely. It is refreshed by every accepted
        provider record of any kind, so a legitimately long turn — including a
        long-running command that streams output or completes within the
        window — never trips it. A blocking approval card (a human wait) does
        suppress it.
        """
        if self._blocking_approval_call_ids or self._prune_expired_provider_retries():
            return False
        self._refresh_background_activity_stamp()
        last = self._last_event_at
        if last is None:
            return False
        silence_for = time.monotonic() - last
        return (
            silence_for > self._deps.ACTIVE_TURN_HARD_LIVENESS_TIMEOUT_S
            and silence_for >= self._deps._MIN_TURN_SILENCE_S
        )

    def _note_assistant_text(self, transport: ProviderSession) -> None:
        """Track a complete trailing Goal terminal signal in the raw text.

        The signal lives in the raw (sanitizer-hidden) assistant text. Only
        one-shot providers can finish their model output but never send a
        result record because a lingering child holds stdout open. Persistent
        app-servers (Codex/TraeX) and multi-stage service transports (MASO)
        emit their own authoritative completion and must never synthesize one.

        Re-evaluated on every delta: if the model emits an envelope and then
        keeps writing (a protocol violation), the latch clears until the
        signal is trailing again.
        """
        if (
            not self._goal_protocol_turn
            or transport.eof_is_fatal
            or transport.goal_completion_requires_provider_event
        ):
            return
        # The parser needs the opening fence/tag/line even when it is outside
        # the returned protocol budget. Every non-signal must clear the latch,
        # including afterthoughts that push the old status out of that window.
        if parse_goal_signal(self._assistant_text) is not None:
            if self._goal_terminal_at is None:
                self._goal_terminal_at = time.monotonic()
        else:
            self._goal_terminal_at = None

    def _goal_terminal_grace_expired(self) -> bool:
        # Do not declare the turn finished while a tool or blocking question is
        # still outstanding: a model may legitimately emit its envelope-shaped
        # text and then keep acting, and the external wait is authoritative.
        at = self._goal_terminal_at
        if at is None or self._waiting_for_external_activity():
            return False
        return (time.monotonic() - at) > self._deps.GOAL_TERMINAL_GRACE_S

    async def _synthesize_goal_completion_locked(self, transport: ProviderSession) -> None:
        """Complete a one-shot Goal turn whose provider result never arrived.

        After the model's trailing ``goal-status`` envelope plus a grace period,
        a one-shot CLI (Claude/Cursor) can still be alive only because a
        lingering child holds stdout open. Treat the model output as the
        authoritative completion: publish a completed turn so the Goal
        controller parses the checkpoint and routes the Goal (continue / pause /
        block / complete), then terminate the stale provider process. The
        tailer loop stays alive; the next turn spawns a fresh one-shot.

        Persistent app-servers and multi-stage service transports never reach
        this: they emit their own terminal completion and are not safe to retire
        early.
        """
        turn_id = self._active_turn_id
        if (
            turn_id is None
            or self._goal_terminal_at is None
            or transport.eof_is_fatal
            or transport.goal_completion_requires_provider_event
        ):
            return
        session = self._session_getter()
        if session is None:
            raise RuntimeError("session no longer exists")
        ctx = NormalizeContext(
            session_id=self.session_id,
            tab_id=session.tab_id,
            agent_type=session.agent_type,
            run_epoch=self._run_epoch,
            turn_id=turn_id,
        )
        payload: Dict[str, Any] = {"status": "completed"}
        if self._visible_assistant_text:
            payload["assistant_text"] = self._visible_assistant_text
        fallback_usage = self.adapter.consume_turn_usage(ctx)
        if isinstance(fallback_usage, dict):
            payload["usage"] = fallback_usage
        event = ctx.event(AgentStreamEventType.TURN_COMPLETED, payload)
        self._stamp_turn_efficiency_usage(event, transport, observe_event=True)
        observer_event = event.model_copy(
            deep=True,
            update={
                "payload": {
                    **event.payload,
                    "_goal_protocol_text": self._assistant_text,
                }
            },
        )
        await self._publish(redact_event(event))
        self._turn_completed_seen = True
        self._terminalize_native_runtime("completed")
        self._active_turn_id = None
        self._clear_turn_tracking_state()
        # Retire the one-shot reader generation and terminate the lingering
        # process so stale records/EOF cannot be attributed to the next turn and
        # spawned children do not hold ports indefinitely. The next
        # send_message spawns a fresh process.
        await transport.stop()
        self._notify_post_persist(observer_event)
        self._assistant_text = ""
        self._visible_assistant_text = ""
        self._final_assistant_text = ""
        self._final_text_after_tool = False
        self._goal_protocol_sanitizer = None
        self._goal_protocol_turn = False

    async def _synthesize_clean_eof_completion_locked(self, transport: ProviderSession) -> bool:
        """Complete an ordinary one-shot turn that ended on a clean EOF.

        The one-shot CLI (Claude/Cursor) streamed a non-empty final answer and
        then closed stdout without ever writing a completion record, but it
        exited cleanly (``exit_error is None``) with no outstanding tool call,
        blocking approval, or capacity-queue wait. The streamed answer is the
        authoritative result: publish exactly one ``status=completed``
        turn_completed, filling ``assistant_text``/``final_text`` the same way
        the normal provider-result finalizer does, then retire the spent
        process. This is the ordinary-turn counterpart of
        :meth:`_synthesize_goal_completion_locked`; it lets
        ``dispatch_tab_chat_and_wait`` return the buffered answer instead of
        raising "provider exited without a completion record" (which made the
        Feishu bridge report failure even though the reply was already sent).

        Returns ``False`` without publishing when the under-lock recheck no
        longer qualifies, so the caller can fall back to the synthesized
        failure path. Goal-protocol turns never reach this: their completion is
        owned by the goal-terminal envelope / silence-reap path, and an
        ordinary turn never installs the goal sanitizer
        (``input.py`` only installs it for goal-continuation turns), so the
        buffered text here is plain visible assistant output.

        Message-lifecycle gate (tri-state): when the turn carried native
        ``message_start`` envelopes (``saw_message_scope``), the streamed answer
        is only certified complete once every opened assistant message received
        its ``message_stop`` (``open_assistant_messages == 0``). A clean EOF
        with a still-open final message means the provider closed stdout
        mid-generation — the buffered text is a truncated prefix and must NOT be
        certified; :meth:`_clean_eof_final_message_truncated` routes that to a
        retryable failure instead. Turns with no message envelopes
        (final-only/backfill/synthetic) keep the legacy buffered-text behavior.
        """
        turn_id = self._active_turn_id
        if (
            turn_id is None
            or self._turn_completed_seen
            or transport.eof_is_fatal
            or transport.goal_completion_requires_provider_event
            or self._goal_protocol_turn
            or self._waiting_for_external_activity()
            # The post-tool answer buffer is reset at each TOOL_CALL_STARTED, so
            # a non-substantive buffer here means no text at all, whitespace
            # (incl. NBSP/chunked), or invisible format-only (U+200B/U+FEFF)
            # after the tool — none is a certifiable final answer.
            or not is_substantive_answer(self._final_assistant_text)
            or not is_substantive_answer(self._assistant_text)
        ):
            return False
        session = self._session_getter()
        if session is None:
            raise RuntimeError("session no longer exists")
        ctx = NormalizeContext(
            session_id=self.session_id,
            tab_id=session.tab_id,
            agent_type=session.agent_type,
            run_epoch=self._run_epoch,
            turn_id=turn_id,
        )
        saw_scope, open_messages = self.adapter.provider_message_lifecycle(ctx)
        if saw_scope and open_messages > 0:
            # Native stream ended with an assistant message still open: the
            # final answer was cut off mid-message. Do not synthesize a
            # completed turn from the prefix; the EOF handler fail-closes this
            # as retryable instead.
            return False
        payload: Dict[str, Any] = {
            "status": "completed",
            "assistant_text": self._assistant_text,
        }
        # Mirror the normal turn_completed finalizer: expose only the answer
        # emitted after the last tool call as final_text, and only when it
        # differs from the whole-turn assistant text.
        final = self._final_assistant_text.strip()
        whole = payload["assistant_text"]
        if is_substantive_answer(final) and isinstance(whole, str) and final != whole.strip():
            payload["final_text"] = final
        fallback_usage = self.adapter.consume_turn_usage(ctx)
        if isinstance(fallback_usage, dict):
            payload["usage"] = fallback_usage
        event = ctx.event(AgentStreamEventType.TURN_COMPLETED, payload)
        self._stamp_turn_efficiency_usage(event, transport, observe_event=True)
        await self._publish(redact_event(event))
        # No provider ``result`` will arrive to clear the adapter's per-turn
        # accumulators (incl. the message lifecycle); release them now so they
        # do not linger for the process life.
        self.adapter.clear_turn_state(ctx)
        self._turn_completed_seen = True
        self._terminalize_native_runtime("completed")
        self._active_turn_id = None
        self._clear_turn_tracking_state()
        # Retire the cleanly-exited one-shot reader generation and process so
        # any lingering child cannot attribute stale records/EOF to the next
        # turn; the next send_message spawns a fresh process. stop() also
        # resolves the turn guard, exactly as in the Goal EOF precedent.
        await transport.stop()
        self._notify_post_persist(event)
        self._assistant_text = ""
        self._visible_assistant_text = ""
        self._final_assistant_text = ""
        self._final_text_after_tool = False
        self._goal_protocol_sanitizer = None
        self._goal_protocol_turn = False
        return True

    def _clean_eof_final_message_truncated(self, transport: ProviderSession) -> bool:
        """Whether a clean EOF cut an open final assistant message.

        Call only when the one-shot exited cleanly (``exit_error is None``) with
        no terminal completion record. Returns True when the turn used native
        message envelopes and at least one assistant message is still open, with
        no tool/approval legitimately in flight. An open message means
        generation did not finish — this is incomplete whether zero,
        whitespace-only (incl. NBSP/chunked), or a partial prefix streamed, so
        the EOF handler fail-closes with one retryable failure (never carrying an
        answer) rather than certifying anything as complete.
        """
        turn_id = self._active_turn_id
        if (
            turn_id is None
            or self._turn_completed_seen
            or getattr(transport, "eof_is_fatal", False)
            or self._goal_protocol_turn
            or self._waiting_for_external_activity()
        ):
            return False
        session = self._session_getter()
        if session is None:
            return False
        ctx = NormalizeContext(
            session_id=self.session_id,
            tab_id=session.tab_id,
            agent_type=session.agent_type,
            run_epoch=self._run_epoch,
            turn_id=turn_id,
        )
        saw_scope, open_messages = self.adapter.provider_message_lifecycle(ctx)
        return bool(saw_scope and open_messages > 0)

    def _apply_authoritative_result_text(
        self, event: AgentStreamEvent, *, post_tool_final_absent: bool = False
    ) -> None:
        """Delivery-length backstop (AC4) for a real ``result`` completion.

        The comparison is against the text actually delivered as the ANSWER:
        ``final_text`` when the turn had pre-tool commentary (the answers-last
        Dot/Feishu deliverable), otherwise ``assistant_text``. Comparing the whole
        turn text (commentary + short final) against the authoritative answer
        hides a truncated final: a 524-char whole whose delivered final is only
        4 chars (``**结论``) versus a 175-char authoritative result used to pass.

        ``post_tool_final_absent`` means a tool ran but NO post-tool final text
        streamed (zero deltas, no snapshot). The buffered whole text is then only
        pre-tool commentary, never the answer, so the successful authoritative
        ``result`` is adopted as the final answer regardless of the length
        thresholds; the commentary is still preserved ahead of it in
        ``assistant_text`` (what the journal records).

        Otherwise, when a short final answer did stream, the thresholds apply and
        the commentary is preserved: ``final_text`` becomes authoritative and
        ``assistant_text`` is rebuilt as ``commentary + authoritative``.
        """
        authoritative = event.payload.pop("_authoritative_result_text", None)
        if not is_substantive_answer(authoritative):
            return
        auth = authoritative.strip()
        whole = event.payload.get("assistant_text")
        whole_s = whole.strip() if isinstance(whole, str) else ""
        final = event.payload.get("final_text")
        # The text the answers-last channel actually returns as the answer is the
        # post-tool ``final_text`` when it is substantive, else the whole-turn
        # text. A tool ran with no visible post-tool final => delivered length 0
        # regardless of pre-tool commentary or invisible/whitespace text.
        if post_tool_final_absent:
            has_final = False
            delivered_s = ""
        elif isinstance(final, str) and is_substantive_answer(final):
            has_final = True
            delivered_s = final.strip()
        else:
            has_final = False
            delivered_s = whole_s

        def _emit_marker(ratio: float) -> None:
            event.payload["final_text_mismatch"] = {
                "authoritative_len": len(auth),
                "delivered_len": len(delivered_s),
                "ratio": round(ratio, 4),
                "source": "result",
                "post_tool_final_absent": post_tool_final_absent,
            }

        if post_tool_final_absent:
            # No visible post-tool answer (no/whitespace/zero-width-only text);
            # the authoritative result is the answer. Do not apply the length
            # thresholds: the only streamed text is pre-tool commentary or
            # invisible formatting, which is definitively not the answer.
            logger.warning(
                "final_text_missing_after_tool session=%s authoritative_len=%d commentary_len=%d",
                self.session_id,
                len(auth),
                len(whole_s),
            )
            event.payload["final_text"] = authoritative
            # Preserve the commentary VERBATIM and append the answer. The
            # boundary is the real post-tool buffer, not Unicode heuristics: the
            # absent (whitespace/invisible-only) post-tool answer is the exact
            # suffix of the whole text, so split it off by LENGTH. This keeps
            # every legal glyph in the commentary — punctuation-ending plans,
            # stacked NFD/keycap marks, ZWJ and emoji tag-flag clusters
            # (England/Scotland/Wales) — and removes only the separator that is
            # part of the excluded post-tool buffer.
            whole_raw = self._assistant_text
            post_buffer = self._final_assistant_text  # raw suffix (invisible here)
            if post_buffer and whole_raw.endswith(post_buffer):
                commentary = whole_raw[: len(whole_raw) - len(post_buffer)]
            else:
                commentary = whole_raw
            commentary = commentary.strip()  # plain whitespace separator only
            event.payload["assistant_text"] = (
                commentary + authoritative if commentary else authoritative
            )
            _emit_marker(0.0)
            return

        if len(auth) < self._deps.FINAL_TEXT_MIN_AUTHORITATIVE_CHARS:
            return
        gap = len(auth) - len(delivered_s)
        ratio = (len(delivered_s) / len(auth)) if auth else 1.0
        if (
            gap < self._deps.FINAL_TEXT_MIN_GAP_CHARS
            or ratio > self._deps.FINAL_TEXT_MIN_DELIVERY_RATIO
        ):
            return
        logger.warning(
            "final_text_mismatch session=%s authoritative_len=%d delivered_len=%d ratio=%.3f",
            self.session_id,
            len(auth),
            len(delivered_s),
            ratio,
        )
        if has_final:
            # Pre-tool commentary + a short post-tool final answer. Preserve the
            # commentary and replace only the final answer, in both the
            # answers-last ``final_text`` and the whole-turn ``assistant_text``
            # the Dot journal records.
            event.payload["final_text"] = authoritative
            if whole_s.endswith(delivered_s):
                commentary = whole_s[: len(whole_s) - len(delivered_s)]
                event.payload["assistant_text"] = commentary + authoritative
        else:
            # No separate final answer (final-only, or answer with no pre-tool
            # commentary): the streamed whole text is a pure prefix of the
            # authoritative answer (or empty). Replace it outright.
            event.payload["assistant_text"] = authoritative
            event.payload.pop("final_text", None)
        _emit_marker(ratio)

    def _record_watchdog_activity(self, event: AgentStreamEvent) -> None:
        """Track conditions that legitimately pause model streaming."""
        # Any model output or tool activity proves the turn left the capacity
        # queue and is genuinely executing: clear the contiguous queue wait so
        # a later re-queue starts a fresh stretch (and re-persists its marker).
        if event.type in self._deps._GENERATION_ACTIVITY_TYPES:
            self._reset_queue_wait_state()
            sub_thread = (
                event.payload.get("subagent_thread") if isinstance(event.payload, dict) else None
            )
            if isinstance(sub_thread, str) and sub_thread.strip():
                self._provider_retry_until.pop(sub_thread.strip(), None)
            else:
                self._provider_retry_until.pop("main", None)
        if event.type == AgentStreamEventType.STATUS and isinstance(event.payload, dict):
            provider_status = event.payload.get("provider_status")
            if event.agent_type == AgentType.ANTIGRAVITY and provider_status == "retrying":
                if (
                    self._active_turn_id is not None
                    and not self._turn_completed_seen
                    and not self._turn_teardown_pending
                ):
                    retry_in = event.payload.get("retry_in_seconds")
                    if (
                        isinstance(retry_in, (int, float))
                        and not isinstance(retry_in, bool)
                        and retry_in > 0
                    ):
                        self._provider_retry_until["main"] = time.monotonic() + float(retry_in)
            elif provider_status == "subagent_lifecycle":
                thread_id = event.payload.get("subagent_thread")
                sub_status = event.payload.get("subagent_status")
                if isinstance(thread_id, str) and thread_id.strip():
                    normalized_thread = thread_id.strip()
                    if sub_status == "active":
                        self._active_subagent_threads.add(normalized_thread)
                    elif sub_status in {"completed", "failed", "cancelled"}:
                        self._active_subagent_threads.discard(normalized_thread)
        call_id = event.call_id or (
            event.payload.get("tool_call_id") if isinstance(event.payload, dict) else None
        )
        if not isinstance(call_id, str) or not call_id:
            return
        is_subagent = bool(isinstance(event.payload, dict) and event.payload.get("subagent_thread"))
        if event.type == AgentStreamEventType.TOOL_CALL_STARTED:
            self._active_tool_call_ids.add(call_id)
            self._active_tool_started_at[call_id] = time.monotonic()
            self._active_tool_call_origins[call_id] = (event.turn_id, event.run_epoch)
            if not is_subagent and isinstance(event.payload, dict):
                raw_args = event.payload.get("args")
                self._active_turn_tool_calls[call_id] = {
                    "call_id": call_id,
                    "name": str(event.payload.get("name") or "Tool"),
                    "args": dict(raw_args) if isinstance(raw_args, dict) else {},
                    "status": None,
                    "result": None,
                }
            label = tool_activity_label(event.payload)
            if label is not None:
                # Prune first: live ids are the authority, so a label whose
                # call already completed (cleared outside this method) cannot
                # pile up turn after turn.
                self._active_tool_labels = {
                    key: value
                    for key, value in self._active_tool_labels.items()
                    if key in self._active_tool_call_ids
                }
                self._active_tool_labels[call_id] = label
        elif event.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
            origin = self._active_tool_call_origins.pop(call_id, None)
            if origin is not None:
                orig_turn_id, orig_epoch = origin
                if orig_turn_id is not None and event.turn_id != orig_turn_id:
                    event.turn_id = orig_turn_id
                if orig_epoch is not None and event.run_epoch != orig_epoch:
                    event.run_epoch = orig_epoch
            if not is_subagent and isinstance(event.payload, dict):
                entry = self._active_turn_tool_calls.get(call_id)
                if entry is None:
                    raw_args = event.payload.get("args")
                    entry = {
                        "call_id": call_id,
                        "name": str(event.payload.get("name") or "Tool"),
                        "args": dict(raw_args) if isinstance(raw_args, dict) else {},
                        "status": None,
                        "result": None,
                    }
                    self._active_turn_tool_calls[call_id] = entry
                else:
                    if isinstance(event.payload.get("name"), str) and event.payload.get("name"):
                        entry["name"] = str(event.payload["name"])
                    if isinstance(event.payload.get("args"), dict) and event.payload.get("args"):
                        entry["args"] = dict(event.payload["args"])
                entry["status"] = str(event.payload.get("status") or "completed")
                entry["result"] = event.payload.get("result")
            self._active_tool_call_ids.discard(call_id)
            self._active_tool_started_at.pop(call_id, None)
            self._active_tool_labels.pop(call_id, None)

    def _note_raw_provider_wait(self, record: Any) -> bool:
        """Track provider-level capacity queueing and retry backoff from raw records.

        TraeX/Codex app-servers emit ``queue/status`` notifications while the
        turn waits for model capacity; no model deltas arrive during that wait,
        so a queued heartbeat must not count as model-stream liveness. Returns
        ``True`` only while the provider reports the turn as still queued
        (``state`` of ``queued``/``waiting``); ``ready`` and any later model
        delta clear the wait. This reads the raw record rather than adding an
        internal field to the persisted, user-visible STATUS payload.

        MASO SSE streams emit ``status_record`` frames (for example
        ``KeepAlivePlugin`` exponential backoff up to 600s on HTTP 429/timeout)
        with ``state='retrying'`` and ``retry_in_seconds``. Those are real
        in-turn retry notifications: record the scheduled retry sleep window in
        ``_provider_retry_until`` and return ``False`` so ``_last_event_at`` is
        refreshed.
        """
        if not isinstance(record, dict):
            return False
        if record.get("event") == "retry_status":
            if (
                self._active_turn_id is None
                or self._turn_completed_seen
                or self._turn_teardown_pending
            ):
                return False
            retry = record.get("retry")
            if isinstance(retry, dict):
                now = time.monotonic()
                delay_raw = retry.get("delay_seconds")
                delay_s = (
                    float(delay_raw)
                    if isinstance(delay_raw, (int, float))
                    and not isinstance(delay_raw, bool)
                    and delay_raw > 0
                    else 0.0
                )
                self._provider_retry_until["main"] = now + delay_s
                self._last_event_at = now
            return False
        if record.get("type") == "status_record":
            data = record.get("data")
            if isinstance(data, dict):
                root_agent = str(record.get("root_agent_id") or "").strip()
                raw_agent = str(data.get("agent_id") or "").strip()
                agent_id = (
                    "main"
                    if (
                        not raw_agent
                        or raw_agent == "main"
                        or (root_agent and raw_agent == root_agent)
                    )
                    else raw_agent
                )
                state_str = str(data.get("state") or "").strip().lower()
                is_retrying = data.get("active") is True or state_str == "retrying"
                now = time.monotonic()
                if is_retrying:
                    retry_in = data.get("retry_in_seconds")
                    delay_s = (
                        float(retry_in)
                        if isinstance(retry_in, (int, float))
                        and not isinstance(retry_in, bool)
                        and retry_in > 0
                        else 0.0
                    )
                    self._provider_retry_until[agent_id] = now + delay_s
                else:
                    self._provider_retry_until.pop(agent_id, None)
                self._last_event_at = now
            return False
        if record.get("method") != "queue/status":
            return False
        params = record.get("params")
        state = params.get("state") if isinstance(params, dict) else None
        now = time.monotonic()
        if state in {"queued", "waiting"}:
            if self._queued_since is None:
                self._queued_since = now
            self._last_queue_at = now
            self._waiting_for_model_capacity = True
            return True
        # ``ready`` (capacity granted, generation starting) or an unknown state:
        # the wait is over; the first model delta also clears it defensively.
        self._reset_queue_wait_state()
        return False

    def _is_duplicate_queue_snapshot(self, event: AgentStreamEvent) -> bool:
        """Suppress identical per-second capacity-queue STATUS snapshots.

        A queued turn emits ``queue/status`` with one stable ``message_id``
        roughly every second. The frontend replaces that single status part in
        place, so persisting an event only when the rendered text changes (the
        queue position moves, or the state enters/leaves the queue) keeps the
        durable stream and the 2.5s poll payload from flooding with thousands
        of identical rows while preserving every visible update.
        """
        if event.type is not AgentStreamEventType.STATUS:
            return False
        payload = event.payload
        if (
            not isinstance(payload, dict)
            or payload.get("provider_status") != "queue/status"
            or payload.get("snapshot") is not True
        ):
            return False
        text = payload.get("text")
        text = text if isinstance(text, str) else ""
        if self._active_turn_id is not None and text and text == self._last_persisted_queue_text:
            return True
        self._last_persisted_queue_text = text or None
        return False

    def _queued_heartbeat_stalled(self) -> bool:
        """True when a declared queue stopped heartbeating past the stall bound.

        The provider said the turn was queued but then went silent: a wedged or
        vanished runtime mid-wait, reaped (kill + relaunch + resume) like any
        other dead turn. A live queue that merely moves slowly does NOT trip
        this — only a queue whose heartbeats actually stop does.
        """
        if not self._waiting_for_model_capacity or self._blocking_approval_call_ids:
            return False
        last = self._last_queue_at
        return last is not None and (time.monotonic() - last > self._deps.QUEUE_HEARTBEAT_STALL_S)

    def _queued_wait_cap_expired(self) -> bool:
        """True when a LIVE queue never reached generation within the cap.

        Distinct from :meth:`_queued_heartbeat_stalled`: here the provider is
        healthy and keeps reporting its position, but capacity never arrived.
        We cancel (never restart — resending simply re-queues) so the user is
        not locked out for hours. Stop is available regardless; a cap of 0
        disables the bound for sites that want to wait indefinitely.
        """
        if self._deps.QUEUED_TURN_MAX_WAIT_S <= 0:
            return False
        if not self._waiting_for_model_capacity or self._blocking_approval_call_ids:
            return False
        since = self._queued_since
        return since is not None and (time.monotonic() - since > self._deps.QUEUED_TURN_MAX_WAIT_S)
