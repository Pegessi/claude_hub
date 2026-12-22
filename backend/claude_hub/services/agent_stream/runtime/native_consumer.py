"""Native consumer responsibilities for structured streams."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Dict, Optional

from ....models import AgentStreamEvent, AgentStreamEventType, AgentType
from ..base import NormalizeContext, is_substantive_answer
from ..interrupted_turn import is_background_turn_metadata
from ..native import ProviderSession
from ..redaction import redact_event
from .session_state import SessionState

logger = logging.getLogger("claude_hub.services.agent_stream.tailer")


class NativeConsumerMixin(SessionState):
    """Native consumer behavior on the sole session owner."""

    _efficiency_nudge_task: Optional[asyncio.Task[None]] = None

    def _stamp_turn_efficiency_usage(
        self,
        event: AgentStreamEvent,
        transport: Optional[ProviderSession],
        *,
        observe_event: bool = False,
    ) -> None:
        """Persist single-call watermark, cache ratio, effective compactions, and step TTFT.

        Creates ``event.payload["usage"]`` when absent so synthetic and
        usage-less completion paths still persist reliable efficiency state for
        hydration. Keeps ``observe_efficiency_event(TURN_COMPLETED)`` ordered
        before reading the snapshot so 0-tool turns never stamp Turn N-1's
        stale watermark.
        """
        if transport is None:
            return
        if observe_event:
            eff_obs = getattr(transport, "observe_efficiency_event", None)
            if callable(eff_obs):
                was_waiting = bool(self._waiting_for_model_capacity or self._provider_retry_until)
                eff_obs(event, waiting_for_capacity=was_waiting)
        current_model_fn = getattr(transport, "current_model", None)
        effective_model = current_model_fn() if callable(current_model_fn) else None
        clean_model = (
            effective_model.strip()
            if isinstance(effective_model, str) and effective_model.strip()
            else None
        )
        if clean_model:
            event.payload.setdefault("model", clean_model)
            existing_usage = event.payload.get("usage")
            if isinstance(existing_usage, dict):
                existing_usage.setdefault("model", clean_model)

        eff_snap_fn = getattr(transport, "efficiency_snapshot", None)
        if not callable(eff_snap_fn):
            return
        eff_snap = eff_snap_fn()
        tracker = getattr(transport, "efficiency_tracker", None)
        saw_this_turn = (
            bool(getattr(tracker, "saw_single_call_this_turn", True))
            if tracker is not None
            else True
        )
        fields: Dict[str, Any] = {}
        last_call_tokens = getattr(eff_snap, "last_call_input_tokens", None)
        if (
            saw_this_turn
            and isinstance(last_call_tokens, int)
            and not isinstance(last_call_tokens, bool)
            and last_call_tokens > 0
        ):
            fields["last_call_input_tokens"] = last_call_tokens
            cache_ratio = getattr(eff_snap, "last_call_cache_hit_ratio", None)
            if (
                isinstance(cache_ratio, (int, float))
                and not isinstance(cache_ratio, bool)
                and 0.0 <= float(cache_ratio) <= 1.0
            ):
                fields["last_call_cache_hit_ratio"] = round(float(cache_ratio), 4)

        recent_ttft = getattr(eff_snap, "avg_recent_step_llm_ms", None)
        if (
            isinstance(recent_ttft, (int, float))
            and not isinstance(recent_ttft, bool)
            and recent_ttft > 0
        ):
            fields["recent_step_ttft_ms"] = round(float(recent_ttft), 1)
        baseline_ttft = getattr(eff_snap, "baseline_step_llm_ms", None)
        if (
            isinstance(baseline_ttft, (int, float))
            and not isinstance(baseline_ttft, bool)
            and baseline_ttft > 0
        ):
            fields["baseline_step_ttft_ms"] = round(float(baseline_ttft), 1)

        compaction_count = getattr(eff_snap, "compaction_count", None)
        if (
            isinstance(compaction_count, int)
            and not isinstance(compaction_count, bool)
            and compaction_count >= 0
        ):
            has_any_signal = (
                bool(fields) or compaction_count > 0 or isinstance(event.payload.get("usage"), dict)
            )
            if has_any_signal:
                fields["effective_compaction_count"] = compaction_count

        cache_ttl = getattr(eff_snap, "cache_ttl_seconds", None)
        if (
            isinstance(cache_ttl, (int, float))
            and not isinstance(cache_ttl, bool)
            and cache_ttl > 0
            and float(cache_ttl) != 1200.0
        ):
            fields["detected_cache_ttl_seconds"] = int(round(float(cache_ttl)))

        ctx_window = getattr(eff_snap, "context_window", None)
        if isinstance(ctx_window, int) and not isinstance(ctx_window, bool) and ctx_window > 0:
            fields["context_window"] = ctx_window

        if not fields:
            return
        usage_dict = event.payload.get("usage")
        if not isinstance(usage_dict, dict):
            usage_dict = {}
            event.payload["usage"] = usage_dict
        if clean_model:
            usage_dict.setdefault("model", clean_model)
        for key, value in fields.items():
            usage_dict.setdefault(key, value)

    def _cancel_pending_efficiency_nudge(self) -> None:
        task = getattr(self, "_efficiency_nudge_task", None)
        if task is not None and not task.done():
            task.cancel()
        self._efficiency_nudge_task = None

    def _schedule_tailer_efficiency_nudge(self, text: str, expected_turn_id: str) -> None:
        """Deliver one soft efficiency hint through the tailer's send lock."""
        existing = getattr(self, "_efficiency_nudge_task", None)
        if existing is not None and not existing.done():
            return
        if self._active_turn_id != expected_turn_id or self._turn_completed_seen:
            return
        if self._turn_teardown_pending or self._goal_protocol_turn:
            return
        if is_background_turn_metadata(expected_turn_id, self._active_turn_metadata):
            return
        can_inject = getattr(self, "can_inject_active_turn_in_place", None)
        if callable(can_inject) and not can_inject():
            return
        nudge_fn = getattr(self, "nudge_active_turn", None)
        if not callable(nudge_fn):
            return

        async def _deliver() -> None:
            if (
                self._active_turn_id != expected_turn_id
                or self._turn_completed_seen
                or self._turn_teardown_pending
                or self._goal_protocol_turn
            ):
                return
            if callable(can_inject) and not can_inject():
                return
            try:
                await nudge_fn(text, expected_turn_id, reset_efficiency=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(
                    "tailer efficiency nudge failed for session %s",
                    self.session_id,
                    exc_info=True,
                )

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._efficiency_nudge_task = loop.create_task(
            _deliver(), name=f"tailer-eff-nudge-{self.session_id[:8]}"
        )

    def _note_final_text(self, text: str) -> None:
        """Buffer assistant text emitted after the most recent tool call.

        The buffer is reset at every TOOL_CALL_STARTED, so this always appends
        to the current post-tool answer (including whitespace-only chunks).
        Whether a SUBSTANTIVE post-tool answer exists is decided once, by
        :meth:`_has_substantive_post_tool_final` (Unicode-stripped non-empty) —
        never by "any delta arrived", which let a whitespace-only chunk count as
        the final answer.
        """
        self._final_assistant_text += text

    def _has_substantive_post_tool_final(self) -> bool:
        """True iff the answer buffer holds a visible, meaningful answer.

        The buffer is the whole answer when no tool ran, or the post-tool text
        after the last tool (reset at each TOOL_CALL_STARTED). Presence uses the
        shared :func:`is_substantive_answer` (Unicode whitespace AND invisible
        format/control/separator chars removed), so no-delta, whitespace-only,
        chunked NBSP, and zero-width/BOM-only (U+200B/U+FEFF) post-tool text all
        count as ABSENT. Invisible chars embedded inside a normal answer do not.
        """
        return is_substantive_answer(self._final_assistant_text)

    async def _adopt_provider_turn_started(
        self,
        event: AgentStreamEvent,
        record: Dict[str, Any],
        transport: ProviderSession,
    ) -> None:
        # An already-owned provider start is just acknowledgment. Do not block
        # consumption of its completion behind an in-flight submission RPC.
        if self._active_turn_id is not None:
            return
        # Submission can await attachment IO before publishing its turn. Native
        # adoption must share that lock, or it can acquire a guard/turn that the
        # pending submission then overwrites. Recheck Stop's generation as well.
        async with self._send_lock:
            if (
                self._active_turn_id is not None
                or self._turn_teardown_pending
                or self._stopped
                or not transport.accepts_notification(record)
            ):
                return
            provider_turn_id = event.payload.get("provider_turn_id")
            stable_key = (
                provider_turn_id
                if isinstance(provider_turn_id, str) and provider_turn_id
                else f"{self._run_epoch + 1}:{event.created_at.isoformat()}"
            )
            self._active_turn_id = str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"claude-hub:{self.session_id}:{stable_key}")
            )
            self._run_epoch += 1
            self._reset_turn_watchdog_state()
            self._turn_completed_seen = False
            self._native_terminal_status = None
            self._goal_protocol_turn = False
            self._goal_protocol_sanitizer = None
            transport.acknowledge_provider_turn_started()
            event.turn_id = self._active_turn_id
            event.message_id = f"{self._active_turn_id}:user"
            event.run_epoch = self._run_epoch
            event = redact_event(event)
            try:
                await self._publish(event)
            except Exception:
                logger.exception("provider turn start persistence failed for %s", self.session_id)
                return
            self._notify_post_persist(event)

    def _native_idle_protected(self, transport: ProviderSession) -> bool:
        if transport.keep_alive_when_idle:
            return True
        bg_check = getattr(transport, "has_pending_background_work", None)
        if callable(bg_check) and bg_check():
            return True
        if self._active_subagent_threads:
            return True
        session = self._session_getter()
        tab_id = session.tab_id if session is not None else ""
        if tab_id and self._deps.has_running_hub_subagents(tab_id):
            return True
        return False

    def _native_idle_expired(self) -> bool:
        last_activity = max(self._last_subscriber_at, self._last_native_turn_completed_at)
        return (
            not self._subscribers
            and not self._completion_subscribers
            and time.monotonic() - last_activity > self._deps.IDLE_TTL_S
        )

    async def _run_native(self) -> None:
        """Push consumer for native provider transports.

        Unlike the transcript poll loop, this continuously awaits
        ``transport.read_line()`` and processes each record immediately — no
        ``POLL_INTERVAL_S`` batching. One-shot providers (Claude/Cursor) emit
        an EOF (``None``) at the end of each turn; we simply continue waiting
        for the next turn. The persistent Codex app-server exiting (EOF) is
        fatal and fails the session closed.

        Idle reaping: ``read_line`` is wrapped in ``asyncio.wait_for`` with a
        short tick so we can periodically check whether the tailer has had
        zero subscribers for longer than ``IDLE_TTL_S`` and stop itself. The
        tick does not add latency to record delivery — ``wait_for`` returns as
        soon as a record is available.
        """
        transport = self._native_transport
        assert transport is not None
        while not self._stopped:
            session = self._session_getter()
            if session is None:
                await asyncio.sleep(0.1)
                continue
            if self._native_error is not None:
                self._hard_failed = True
                self._last_error = self._native_error
                self._deps._HARD_FAILED_SESSION_IDS.add(self.session_id)
                break
            if not transport._started:
                try:
                    await transport.start()
                except Exception as exc:
                    self._hard_failed = True
                    self._last_error = str(exc)
                    self._deps._HARD_FAILED_SESSION_IDS.add(self.session_id)
                    break
            self._hard_failed = False
            self._deps._HARD_FAILED_SESSION_IDS.discard(self.session_id)
            self._last_error = None
            # A client-Stop recovery restart is complete once the transport is
            # started and healthy here; the expected EOF of the killed process
            # has been consumed by this same consumer before it loops back. A
            # LATER EOF (new server) must again fail closed.
            if getattr(transport, "_client_requested_stop", False) and transport._started:
                transport._client_requested_stop = False
            # Track the current turn's last-activity time for the stream
            # inactivity watchdog. ``turn_in_flight`` is the authoritative
            # guard (released at TURN_COMPLETED), so this stamps the first tick
            # on which a turn is observed active and clears on completion.
            if transport.turn_in_flight:
                if self._turn_in_flight_since is None:
                    self._turn_in_flight_since = time.monotonic()
                    # Seed the watchdog clock on first observation, but do not
                    # clobber a stamp that already records real activity (or one
                    # a caller deliberately back-dated): overwriting it here used
                    # to reset a known-old silence to age 0 on the next tick.
                    if self._last_event_at is None:
                        self._last_event_at = time.monotonic()
            elif self._turn_in_flight_since is not None:
                self._turn_in_flight_since = None
                self._last_event_at = None
            # Every watchdog branch is skipped while a manual Stop's provider
            # teardown is running: the Hub turn is already terminal and the
            # background task owns the provider guard, so the watchdogs must
            # neither double-cancel nor race the kill/relaunch.
            watchdogs_armed = transport.turn_in_flight and not self._turn_teardown_pending
            # Goal terminal without a provider result record: the model already
            # emitted its trailing goal-status envelope, but a one-shot CLI never
            # followed with a completion record. After the grace period, finish
            # the turn from the model output so the Goal controller can route it
            # instead of cancelling it as silent ten minutes later.
            if watchdogs_armed and self._goal_terminal_grace_expired():
                try:
                    async with self._send_lock:
                        if (
                            transport.turn_in_flight
                            and not self._turn_teardown_pending
                            and self._goal_terminal_grace_expired()
                        ):
                            await self._synthesize_goal_completion_locked(transport)
                except Exception:
                    logger.exception(
                        "native Goal completion synthesis failed for session %s",
                        self.session_id,
                    )
                continue
            # Capacity queue, heartbeat stalled: the provider declared the turn
            # queued and then stopped reporting — a dead/wedged runtime mid-wait
            # (distinct from a slow-but-live queue, which keeps heartbeating and
            # is handled below). Reap it like any dead turn: kill, relaunch,
            # resume the thread so the tab stays live.
            if watchdogs_armed and self._queued_heartbeat_stalled():
                restarted_in_place = False
                try:
                    async with self._send_lock:
                        if (
                            transport.turn_in_flight
                            and not self._turn_teardown_pending
                            and self._queued_heartbeat_stalled()
                        ):
                            restarted_in_place = await self._reap_active_turn_locked(
                                transport,
                                self._deps._QUEUE_STALL_MESSAGE,
                            )
                except Exception:
                    logger.exception(
                        "native queue-heartbeat stall reap failed for session %s",
                        self.session_id,
                    )
                if not restarted_in_place:
                    break
                continue
            # Capacity queue, live but past the cap: the runtime is healthy and
            # keeps reporting its position, but model capacity never arrived.
            # Cancel (do NOT stop/restart — resending simply re-queues) so the
            # user is never locked out for hours. Stop remains available at any
            # time regardless of this bound.
            if watchdogs_armed and self._queued_wait_cap_expired():
                try:
                    async with self._send_lock:
                        if (
                            transport.turn_in_flight
                            and not self._turn_teardown_pending
                            and self._queued_wait_cap_expired()
                        ):
                            await self._cancel_active_turn_locked(
                                transport,
                                error_message=self._deps._QUEUE_CAP_TIMEOUT_MESSAGE,
                                await_teardown=True,
                            )
                except Exception:
                    logger.exception(
                        "native queued-turn cap cancel failed for session %s",
                        self.session_id,
                    )
                continue
            # Stream inactivity timeout: terminate only when the model itself
            # was expected to produce output and the provider went silent.
            # Outstanding tool calls and blocking approval questions are
            # legitimate external waits, and active long-running turns have no
            # absolute duration cap.
            if watchdogs_armed and self._stream_inactive():
                restarted_in_place = False
                recovered_in_turn = False
                try:
                    async with self._send_lock:
                        if (
                            transport.turn_in_flight
                            and not self._turn_teardown_pending
                            and self._stream_inactive()
                        ):
                            recover_fn = getattr(
                                transport, "recover_active_turn_after_inactivity", None
                            )
                            if callable(recover_fn):
                                recovered_in_turn = bool(await recover_fn())
                            if recovered_in_turn:
                                self._last_event_at = time.monotonic()
                            else:
                                restarted_in_place = await self._reap_active_turn_locked(
                                    transport,
                                    self._deps._INACTIVITY_TIMEOUT_MESSAGE,
                                )
                except Exception:
                    logger.exception(
                        "native stream inactivity reap failed for session %s",
                        self.session_id,
                    )
                if recovered_in_turn:
                    continue
                if not restarted_in_place:
                    break
                continue
            # Outer liveness bound: even with an outstanding tool, total
            # provider silence past the hard timeout means the runtime is wedged
            # or gone without an EOF. Terminalize the turn; when the provider
            # could not be interrupted in place it is restarted and the thread
            # resumed here, so the tab stays live. Otherwise the process is
            # reaped and the next send restarts it. Legitimately long work
            # keeps emitting SOME record and refreshes the stamp; an open
            # approval card exempts the turn because it is waiting on a human.
            if watchdogs_armed and self._turn_hard_liveness_expired():
                restarted_in_place = False
                try:
                    async with self._send_lock:
                        if (
                            transport.turn_in_flight
                            and not self._turn_teardown_pending
                            and self._turn_hard_liveness_expired()
                        ):
                            restarted_in_place = await self._reap_active_turn_locked(
                                transport,
                                self._deps._HARD_LIVENESS_TIMEOUT_MESSAGE,
                            )
                except Exception:
                    logger.exception(
                        "native hard liveness reap failed for session %s",
                        self.session_id,
                    )
                if not restarted_in_place:
                    break
                continue
            # Idle reaping: with no subscribers for IDLE_TTL_S, reap an idle
            # tailer. A healthy in-flight turn is NEVER cancelled just because
            # viewers vanished (e.g. mobile backgrounding kills SSE and the
            # long-poll self-expires) — it completes on its own and the next
            # idle check reaps it. Check `_native_idle_expired()` first so
            # `_native_idle_protected()` only runs when reap is actually due;
            # if a subagent finishes just before reap, ChatMessageInbox still
            # cold-starts the parent tailer via ensure_chat_runtime on delivery.
            if self._native_idle_expired() and not self._native_idle_protected(transport):
                # A headless background turn (a scheduled chat_turn with no
                # viewer attached) must survive exactly like a watched one.
                # Re-check liveness UNDER the send lock: a concurrent send may
                # publish turn_started (setting ``_active_turn_id``) and raise
                # the provider guard between the outside check and acting on it.
                # Acting on the stale read used to stop the one-shot process a
                # cold scheduled turn had just spawned, orphaning it. This
                # mirrors the double-checked locking of the inactivity reap
                # above.
                async with self._send_lock:
                    turn_active = transport.turn_in_flight or self._active_turn_id is not None
                    if (
                        not turn_active
                        and self._native_idle_expired()
                        and not self._native_idle_protected(transport)
                    ):
                        # Stop the native transport so the provider subprocess
                        # (e.g. the Codex app-server) is reaped, not left orphaned.
                        try:
                            await transport.stop()
                        except Exception:
                            logger.exception(
                                "native transport stop failed during idle reap for session %s",
                                self.session_id,
                            )
                        idle_stop = True
                    else:
                        idle_stop = False
                if idle_stop:
                    logger.info("reaped idle native transport for session %s", self.session_id)
                    break
                # Active (possibly viewer-less) turn: fall through and keep
                # consuming. Records are still persisted even with zero
                # subscribers, so nothing is lost while no viewer is attached.
            reap_idle_process = getattr(transport, "reap_idle_process_if_expired", None)
            reap_due = getattr(transport, "idle_process_reap_due", None)
            if (
                callable(reap_idle_process)
                and not transport.turn_in_flight
                and (not callable(reap_due) or reap_due())
                and not self._native_idle_protected(transport)
            ):
                async with self._send_lock:
                    if (
                        not transport.turn_in_flight
                        and self._active_turn_id is None
                        and (not callable(reap_due) or reap_due())
                        and not self._native_idle_protected(transport)
                    ):
                        try:
                            await reap_idle_process()
                        except Exception:
                            logger.exception(
                                "idle process reap failed for session %s",
                                self.session_id,
                            )
            try:
                record = await asyncio.wait_for(
                    transport.read_line(), timeout=self._deps.POLL_INTERVAL_S
                )
            except asyncio.TimeoutError:
                # No record arrived within the tick; loop back to re-check
                # idle TTL and transport health.
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(
                    "agent_stream native read failed for session %s",
                    self.session_id,
                )
                self._last_error = str(exc)
                continue
            if record is None:
                # EOF. For one-shot providers this is the normal end of a
                # turn; keep waiting for the next turn. For Codex the
                # persistent app-server died — fail closed.
                if transport.eof_is_fatal:
                    # A client Stop (or the hard-liveness reaper) deliberately
                    # killed this persistent app-server because its turn could
                    # not be interrupted in place. That EOF is expected: the
                    # transport has already restarted and thread/resumed (or the
                    # loop-top start below does so), so keep the consumer alive
                    # instead of failing the session closed and stranding the
                    # tab on "Retry".
                    if getattr(transport, "_client_requested_stop", False):
                        continue
                    # The persistent provider died; the in-flight turn (if
                    # any) is abandoned. Emit an error and a failed
                    # turn_completed for the active turn so the frontend
                    # never leaves it pending, then fail the session. The
                    # identity recheck under the send lock prevents a race
                    # with a manual Stop that already terminalized this turn:
                    # only one of the two edges is ever persisted.
                    failure_message = transport.exit_error or "native transport process exited"
                    async with self._send_lock:
                        if self._active_turn_id is not None:
                            fatal_failure = await self._fail_active_turn(failure_message, transport)
                        else:
                            fatal_failure = None
                        self._active_turn_id = None
                        self._clear_turn_tracking_state()
                        transport.acknowledge_turn_complete()
                    if fatal_failure is not None:
                        self._notify_post_persist(fatal_failure)
                    self._hard_failed = True
                    self._last_error = failure_message
                    self._deps._HARD_FAILED_SESSION_IDS.add(self.session_id)
                    break
                # One-shot turn complete. If the provider exited nonzero AND
                # never emitted a terminal turn_completed, synthesize an
                # error + failed turn_completed for the active turn. If the
                # provider DID emit a terminal turn_completed, its status
                # (completed/failed/cancelled from the result record) is the
                # single source of truth — we must NOT emit a second
                # completion, even on a nonzero exit, because that would
                # produce two terminal events for the same turn.
                exit_error = transport.exit_error
                failed: Optional[AgentStreamEvent] = None
                truncated_final = False
                if not self._turn_completed_seen and self._goal_terminal_at is not None:
                    # One-shot exited before the Goal-terminal grace elapsed but
                    # after the model emitted a complete, controller-valid
                    # goal-status envelope, and it exited cleanly. This is the
                    # same missing-result disease as a held-open stdout, just a
                    # faster death: finish the turn as completed so the Goal
                    # controller routes it instead of marking it failed. A
                    # nonzero exit still falls through to the failure path.
                    if exit_error is None:
                        try:
                            async with self._send_lock:
                                await self._synthesize_goal_completion_locked(transport)
                        except Exception:
                            logger.exception(
                                "native Goal completion synthesis on EOF failed for session %s",
                                self.session_id,
                            )
                        continue
                if not self._turn_completed_seen and exit_error is None:
                    # A clean EOF with no completion record. Two outcomes:
                    #
                    # 1. The final assistant message was cut mid-generation (a
                    #    message_start with no matching message_stop after
                    #    post-tool text streamed). The buffered text is a
                    #    truncated prefix: set the flag so the locked terminal
                    #    block below fails RETRYABLE and never delivers/records
                    #    it.
                    # 2. Otherwise, when a complete non-empty answer streamed with
                    #    no outstanding tool/approval/queue wait, synthesize a
                    #    completed turn (the 602bf59d clean-EOF behavior).
                    if self._clean_eof_final_message_truncated(transport):
                        truncated_final = True
                    else:
                        # Ordinary (non-Goal) one-shot turn reached a CLEAN EOF after
                        # streaming a complete, non-empty answer but never wrote a
                        # completion record, with no outstanding tool call, blocking
                        # approval, or capacity-queue wait. The streamed text is the
                        # authoritative result: synthesize a completed turn (the
                        # ordinary-turn counterpart of the Goal synthesis above) so
                        # dispatch_tab_chat_and_wait returns the answer instead of
                        # raising and making the external bridge (e.g. Feishu)
                        # report failure after the reply was already delivered. A
                        # nonzero exit is excluded up front; an empty answer or a
                        # pending external wait makes the helper return False, so the
                        # failure synthesis below still runs.
                        try:
                            async with self._send_lock:
                                synthesized = await self._synthesize_clean_eof_completion_locked(
                                    transport
                                )
                        except Exception:
                            synthesized = False
                            logger.exception(
                                "native clean-EOF completion synthesis failed for session %s",
                                self.session_id,
                            )
                        if synthesized:
                            continue
                # Terminalize a turn whose stdout ended without a completion
                # record. The fail publication AND the active-turn id/guard
                # release must be ONE atomic step under ``_send_lock``: a
                # concurrent manual Stop or stop()-teardown cancel
                # (``_cancel_active_turn_locked``) could otherwise interleave
                # around the awaited ERROR/turn_completed publishes and persist a
                # SECOND terminal (failed + cancelled) for the same turn —
                # breaking the exactly-one-terminal invariant and misrouting the
                # Feishu FIFO. Mirrors the fatal-EOF locked path above.
                if not self._turn_completed_seen:
                    recover_active = getattr(transport, "recover_active_turn_after_eof", None)
                    if callable(recover_active) and not truncated_final:
                        recovered = False
                        try:
                            async with self._send_lock:
                                if (
                                    self._active_turn_id is not None
                                    and not self._turn_completed_seen
                                    and not self._assistant_text
                                    and not self._active_tool_call_ids
                                    and not self._active_subagent_threads
                                    and not self._blocking_approval_call_ids
                                ):
                                    recovered = bool(await recover_active())
                                    if recovered:
                                        self._last_event_at = time.monotonic()
                                        ended_session = self._session_getter()
                                        if ended_session is not None:
                                            self.adapter.clear_turn_state(
                                                NormalizeContext(
                                                    session_id=self.session_id,
                                                    tab_id=ended_session.tab_id,
                                                    agent_type=ended_session.agent_type,
                                                    run_epoch=self._run_epoch,
                                                    turn_id=self._active_turn_id,
                                                )
                                            )
                        except Exception:
                            recovered = False
                            logger.exception(
                                "native active-turn EOF recovery failed for session %s",
                                self.session_id,
                            )
                        if recovered:
                            continue
                    if truncated_final:
                        logger.warning(
                            "clean EOF cut off the final assistant message for "
                            "session %s; failing retryable instead of delivering a "
                            "truncated prefix",
                            self.session_id,
                        )
                        failure_message = self._deps._TRUNCATED_FINAL_MESSAGE_MESSAGE
                    else:
                        # A cancelled reader cannot reach this branch: the
                        # transport retires its generation before publishing the
                        # cancellation sentinel, so ``read_line`` discards it and
                        # never surfaces it as EOF. "ended" and not "closed": the
                        # drain also stops reading after a non-cancellation crash,
                        # and then the provider may still be alive.
                        logger.warning(
                            "provider stdout ended with no completion record for "
                            "session %s (exit_error=%r); synthesizing a failed turn",
                            self.session_id,
                            exit_error,
                        )
                        failure_message = (
                            exit_error or "provider exited without a completion record"
                        )
                    async with self._send_lock:
                        self._cancel_pending_efficiency_nudge()
                        # A concurrent cancel may have terminalized and released
                        # the turn while we waited for the lock; publish only when
                        # the turn is still owned and non-terminal.
                        if self._active_turn_id is not None:
                            failed = await self._fail_active_turn(
                                failure_message,
                                transport,
                                retryable=truncated_final,
                            )
                        self._active_turn_id = None
                        self._clear_turn_tracking_state()
                        transport.acknowledge_turn_complete()
                        # No provider result reached normalization, so the adapter
                        # never cleared its per-turn accumulators/lifecycle: drop
                        # them to avoid leaking one keyed state per failed EOF.
                        ended_session = self._session_getter()
                        if ended_session is not None:
                            self.adapter.clear_turn_state(
                                NormalizeContext(
                                    session_id=self.session_id,
                                    tab_id=ended_session.tab_id,
                                    agent_type=ended_session.agent_type,
                                    run_epoch=self._run_epoch,
                                    turn_id=None,
                                )
                            )
                elif exit_error is not None:
                    # The provider emitted a terminal completion but still exited
                    # nonzero. The completion's status already reflects the
                    # outcome (failed/cancelled); retain the bounded stderr in
                    # diagnostics without emitting a second terminal event. The
                    # result-completion path already released the id/guard, so the
                    # locked release below is a defensive no-op.
                    logger.warning(
                        "provider exited nonzero after turn_completed for session %s: %s",
                        self.session_id,
                        exit_error,
                    )
                    async with self._send_lock:
                        self._active_turn_id = None
                        self._clear_turn_tracking_state()
                        transport.acknowledge_turn_complete()
                if failed is not None:
                    self._notify_post_persist(failed)
                continue
            # Stop may retire a turn after read_line dequeues its record but
            # before wait_for resumes this consumer. Recheck at consumption.
            if not transport.accepts_notification(record):
                continue
            # A manual Stop (cancel_turn) terminalizes the turn and schedules
            # background transport teardown before cancel_active_turn() sets
            # _client_requested_stop. Drop any in-flight Antigravity turn-interior
            # record (step_update, result, retry_status) so it cannot re-arm
            # _provider_retry_until / _active_subagent_threads or persist an
            # unattributed STATUS(turn_id=None) after TURN_COMPLETED.
            antigravity_turn_record = (
                session.agent_type == AgentType.ANTIGRAVITY
                and isinstance(record, dict)
                and record.get("event") in {"step_update", "result", "retry_status"}
            )
            if antigravity_turn_record and (
                self._active_turn_id is None
                or self._turn_completed_seen
                or self._turn_teardown_pending
            ):
                continue
            # Accepted record. A non-queue record is real progress and refreshes
            # the model-stream / hard-liveness clocks. A capacity-queue
            # heartbeat is NOT liveness (generation has not started), so it must
            # not reset the clocks — otherwise a turn queued for hours is kept
            # "alive" forever by its own ~1/s status notifications.
            queued = self._note_raw_provider_wait(record)
            if not queued:
                self._last_event_at = time.monotonic()
            elif self._active_turn_id is None and self._turn_completed_seen:
                # A capacity-queue heartbeat with no owning turn, after this
                # consumer already terminalized a turn: a Stop/cap-cancelled
                # turn whose process still had a heartbeat in flight. Drop it
                # before normalization so it cannot mint an unattributed status
                # legacy turn that re-locks the composer.
                continue
            transport.maybe_capture_conversation_id(record)
            raw_efficiency_obs = getattr(transport, "observe_raw_provider_record", None)
            if callable(raw_efficiency_obs):
                raw_efficiency_obs(record)
            ctx = NormalizeContext(
                session_id=self.session_id,
                tab_id=session.tab_id,
                agent_type=session.agent_type,
                run_epoch=self._run_epoch,
                turn_id=self._active_turn_id,
                main_thread_id=getattr(transport, "active_thread_id", None),
            )
            try:
                events = self.adapter.normalize_line(record, ctx)
            except Exception:
                logger.exception(
                    "agent_stream adapter %s failed on native record for session %s; skipping",
                    self.adapter.adapter_id,
                    self.session_id,
                )
                continue
            for event in events:
                # A preceding event from the same record may have yielded to Stop.
                if antigravity_turn_record and (
                    ctx.turn_id != self._active_turn_id
                    or self._turn_completed_seen
                    or self._turn_teardown_pending
                ):
                    break
                if event.type == AgentStreamEventType.TURN_STARTED:
                    await self._adopt_provider_turn_started(event, record, transport)
                    continue
                # Defensive boundary for persistent app-servers (TraeX/Codex):
                # a turn-interior record arriving with NO owning Hub turn is an
                # unreferenceable replay or background/goal execution, not the
                # beginning of a new turn. Persisting it minted a null-turn
                # legacy row on the frontend that never completed and pinned the
                # composer lock forever — a duplicate ``item/completed`` for a
                # nested code-mode tool, re-emitted hours after its turn had
                # ended, was the observed wedge. Drop it before watchdog and
                # persistence bookkeeping. ``turn_started`` is handled above and
                # can legitimately open a provider-initiated turn; ``status``
                # and ``error`` carry control-plane information with no turn.
                if (
                    self._active_turn_id is None
                    and event.turn_id is None
                    and event.type in self._deps._UNATTRIBUTED_DROP_TYPES
                    # Only persistent app-servers guarantee every interior
                    # record belongs to a Hub-opened turn. One-shot providers
                    # (Claude/Cursor) legitimately stream records with no Hub
                    # turn id (provider-initiated / transcript paths), and at a
                    # cold start a resumed thread may replay the still-active
                    # turn before its turn/started notification — so only drop
                    # after a turn has already completed in this consumer.
                    and transport.eof_is_fatal
                    and self._turn_completed_seen
                ):
                    logger.warning(
                        "dropping unattributed %s record with no active turn for session %s",
                        event.type.value,
                        self.session_id,
                    )
                    continue
                is_turn_completed = event.type == AgentStreamEventType.TURN_COMPLETED
                if event.run_epoch is None:
                    event.run_epoch = self._run_epoch
                # Drop identical per-second capacity-queue snapshots at the
                # source: they share one stable message id and the UI replaces
                # them in place, so persisting only when the rendered text
                # changes keeps the durable stream / poll payload free of a
                # ~1/s flood. The raw heartbeat above still drives the queue
                # watchdog, so dropping the persisted event does not hide a
                # stall.
                if self._is_duplicate_queue_snapshot(event):
                    continue
                self._record_approval_card(event)
                # Capture pre-activity capacity/retry state BEFORE watchdog clears it
                # on the first post-queue generation event so queue waits never inflate
                # step LLM latency.
                was_waiting_for_capacity = bool(
                    self._waiting_for_model_capacity or self._provider_retry_until
                )
                self._record_watchdog_activity(event)
                eff_event_obs = getattr(transport, "observe_efficiency_event", None)
                if callable(eff_event_obs):
                    nudge = eff_event_obs(
                        event,
                        waiting_for_capacity=was_waiting_for_capacity,
                    )
                    if (
                        nudge is not None
                        and not is_turn_completed
                        and self._active_turn_id is not None
                        and isinstance(getattr(nudge, "message", None), str)
                    ):
                        self._schedule_tailer_efficiency_nudge(nudge.message, self._active_turn_id)
                if is_turn_completed:
                    self._cancel_pending_efficiency_nudge()
                if (
                    event.type == AgentStreamEventType.TEXT_DELTA
                    and not event.payload.get("plan")
                    and not event.payload.get("subagent_thread")
                ):
                    # Child text remains in its own persisted timeline. It
                    # cannot become the parent's final answer/Goal envelope.
                    text = event.payload.get("text")
                    if isinstance(text, str):
                        self._assistant_text += text
                        self._note_assistant_text(transport)
                        if self._goal_protocol_sanitizer is not None:
                            visible = self._goal_protocol_sanitizer.feed(text)
                            if not visible:
                                continue
                            event.payload["text"] = visible
                            self._visible_assistant_text += visible
                        self._note_final_text(event.payload["text"])
                elif event.type == AgentStreamEventType.TOOL_CALL_STARTED and not event.payload.get(
                    "subagent_thread"
                ):
                    # A new tool call moves the "final answer" boundary to
                    # whatever streams AFTER it. Drop the prior buffer (pre-tool
                    # commentary, or an earlier tool's text): if no text follows
                    # this tool, an empty buffer means "no post-tool answer yet",
                    # never "the commentary is the answer". Leaving the stale
                    # text here used to make a zero-post-tool-delta turn deliver
                    # the pre-tool commentary as final_text.
                    self._final_text_after_tool = True
                    self._final_assistant_text = ""
                goal_protocol_text: Optional[str] = None
                if is_turn_completed and self._assistant_text:
                    if self._goal_protocol_sanitizer is None:
                        event.payload.setdefault("assistant_text", self._assistant_text)
                    else:
                        # The Goal controller needs the raw control envelope,
                        # but it must never enter the durable/public event.
                        goal_protocol_text = self._assistant_text
                if is_turn_completed and self._goal_protocol_sanitizer is not None:
                    raw_summary = event.payload.get("summary")
                    if isinstance(raw_summary, str) and raw_summary:
                        # Codex/TraeX repeat the final assistant message in
                        # task_complete.last_agent_message. Treat that copy as
                        # protocol input too; otherwise the control envelope
                        # would still enter the durable completion summary.
                        goal_protocol_text = raw_summary
                        summary_sanitizer = self._deps._GoalProtocolSanitizer(
                            trailing_only=not self._goal_protocol_turn
                        )
                        event.payload["summary"] = summary_sanitizer.feed(raw_summary, final=True)
                    visible = self._goal_protocol_sanitizer.feed("", final=True)
                    if visible:
                        self._visible_assistant_text += visible
                        self._note_final_text(visible)
                        await self._publish(
                            ctx.event(AgentStreamEventType.TEXT_DELTA, {"text": visible})
                        )
                    event.payload.setdefault("assistant_text", self._visible_assistant_text)
                if is_turn_completed:
                    self._stamp_turn_efficiency_usage(event, transport, observe_event=False)
                    final = self._final_assistant_text.strip()
                    whole = event.payload.get("assistant_text")
                    # Only expose final_text when the post-tool answer is
                    # substantive (has a visible char): whitespace/zero-width-only
                    # post-tool text is not an answer.
                    if (
                        is_substantive_answer(final)
                        and isinstance(whole, str)
                        and final != whole.strip()
                    ):
                        event.payload.setdefault("final_text", final)
                    if self._goal_protocol_sanitizer is None:
                        # Defense in depth: if the provider result carried the
                        # authoritative final answer but the streamed final text
                        # is missing or materially shorter (lost final deltas,
                        # whitespace/zero-width-only post-tool text), warn and
                        # deliver the authoritative text. "Absent" is decided by
                        # ONE predicate (_has_substantive_post_tool_final ->
                        # is_substantive_answer), shared by every shape: no delta,
                        # whitespace / chunked NBSP, zero-width/BOM-only, or
                        # invisible chunks followed by a real answer.
                        # ONE presence predicate: the final-answer buffer (post-tool
                        # after the last tool; the whole answer when no tool ran)
                        # must contain a visible char. Whitespace/zero-width-only
                        # with a successful result is treated as absent.
                        self._apply_authoritative_result_text(
                            event,
                            post_tool_final_absent=not self._has_substantive_post_tool_final(),
                        )
                        # Final fail-closed for the "commentary mistaken as the
                        # answer" class. A tool ran and no substantive post-tool
                        # final streamed: pre-tool commentary is in
                        # assistant_text but is NOT the answer. If the backstop
                        # could not substitute a substantive authoritative result
                        # (it was empty/zero-width/whitespace/missing), there is
                        # no answer anywhere — demote a SUCCESSFUL completion to a
                        # bounded retryable failure and strip the text so the
                        # external channel resends instead of returning the plan.
                        # Guard on the provider's ORIGINAL status: an explicit
                        # cancelled/failed result keeps its own status and
                        # diagnostic and is never rewritten. (When no tool ran,
                        # streamed text IS the answer; an empty provider success
                        # is left to dispatch, which already raises
                        # "completed without assistant text".)
                        if (
                            event.payload.get("status") == "completed"
                            and self._final_text_after_tool
                            and not self._has_substantive_post_tool_final()
                            and not is_substantive_answer(event.payload.get("final_text"))
                        ):
                            event.payload["status"] = "failed"
                            event.payload["retryable"] = True
                            event.payload["error_message"] = (
                                self._deps._TRUNCATED_FINAL_MESSAGE_MESSAGE
                            )
                            event.payload.pop("final_text", None)
                            event.payload.pop("assistant_text", None)
                    else:
                        # The private authoritative key must never be persisted
                        # on a Goal turn either.
                        event.payload.pop("_authoritative_result_text", None)
                observer_event = (
                    event.model_copy(
                        deep=True,
                        update={
                            "payload": {
                                **event.payload,
                                "_goal_protocol_text": goal_protocol_text,
                            }
                        },
                    )
                    if goal_protocol_text is not None
                    else event
                )
                event = redact_event(event)
                if is_turn_completed:
                    # The provider's own terminal record is persisted and the
                    # guard released under ``_send_lock`` so it cannot interleave
                    # with a manual Stop's ``cancelled`` edge for the same turn.
                    try:
                        consumed = await self._consume_turn_completion_record(
                            event, observer_event, transport, record=record
                        )
                    except Exception:
                        logger.exception(
                            "agent_stream turn_completed finalize failed for session %s",
                            self.session_id,
                        )
                        continue
                    if not consumed:
                        continue
                    continue
                try:
                    await self._publish(event)
                except Exception:
                    logger.exception(
                        "agent_stream store append failed for session %s; dropping event",
                        self.session_id,
                    )
                    continue
                notification = event.payload.get("provider_notification")
                goal_update = (
                    event.type == AgentStreamEventType.STATUS
                    and isinstance(notification, str)
                    and notification.startswith(("thread/goal/", "goal/"))
                )
                if not event.payload.get("subagent_thread") and (
                    event.type == AgentStreamEventType.TURN_STARTED or goal_update
                ):
                    self._notify_post_persist(event)
