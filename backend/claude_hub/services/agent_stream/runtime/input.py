"""Input responsibilities for structured streams."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional

from ....models import AgentStreamEventType
from ..base import NativeInputNotSubmittedError, NormalizeContext, is_substantive_answer
from ..interrupted_turn import (
    _MAX_INTERRUPTED_TURNS,
    InterruptedTurnContext,
    clean_user_prompt_text,
    extract_unpersisted_cancelled_turns_from_events,
    format_interrupted_turn_context,
    is_background_turn_metadata,
)
from ..native import ProviderSession
from ..providers.spec import ApprovalChannel, Surface, get_spec
from ..redaction import redact_event
from ..transcript_fork import hash_provider_text
from .session_state import SessionState
from .values import NativeSteerUnavailable, StructuredSourceUnavailable, _PendingApproval

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ...subagent_timeout import TurnProgressSnapshot

logger = logging.getLogger("claude_hub.services.agent_stream.tailer")


class InputMixin(SessionState):
    """Input behavior on the sole session owner."""

    def has_pending_question(self) -> bool:
        """Read live, incarnation-checked cards without starting a provider."""
        return any(
            self.question_snapshot(card.turn_id, call_id) is not None
            for call_id, card in self._pending_approvals.items()
            if card.turn_id is not None
        )

    def question_snapshot(self, turn_id: str, call_id: str) -> Optional[Dict[str, Any]]:
        """Exact live card, without spawning a provider or trusting a transcript."""
        try:
            self._require_startable_incarnation()
        except StructuredSourceUnavailable:
            return None
        card = self._pending_approvals.get(call_id)
        session = self._session_getter()
        if card is None or card.turn_id != turn_id or session is None:
            return None
        mode = (
            "followup"
            if get_spec(session.agent_type).approval_channels[Surface.DIRECT_CHAT]
            is ApprovalChannel.ONESHOT_STEER
            else "native"
        )
        if mode == "followup" and card.run_epoch != self._run_epoch:
            return None
        if mode == "native" and (
            (self._active_turn_id != turn_id and call_id not in self._blocking_approval_call_ids)
            or self._active_turn_id is None
            or not self._native_transport
            or not self._native_transport.turn_in_flight
        ):
            return None
        return {
            "questions": list(card.questions),
            "mode": mode,
            "kind": card.kind,
            "run_epoch": card.run_epoch or 0,
            "incarnation": self.question_incarnation,
        }

    async def answer_pending_question(
        self,
        text: str,
        expected_turn_id: str,
        *,
        expected_call_id: Optional[str] = None,
    ) -> bool:
        """Answer one exact native question without ever starting a turn.

        Legacy callers may omit ``expected_call_id``. Managed Chat supplies the
        card call id so a delayed click can never answer a newer provider
        request that happens to reuse the same question ids.
        """
        self._require_startable_incarnation()
        answers = self._deps.parse_ask_question_response(text)
        transport = self._native_transport
        if (
            answers is None
            or transport is None
            or self._active_turn_id is None
            or not transport.turn_in_flight
        ):
            return False
        if expected_call_id is not None:
            card = self._pending_approvals.get(expected_call_id)
            if (
                card is None
                or (
                    card.turn_id != expected_turn_id
                    and not (
                        expected_turn_id == self._active_turn_id
                        and expected_call_id in self._blocking_approval_call_ids
                    )
                )
                or (
                    self._active_turn_id != card.turn_id
                    and expected_call_id not in self._blocking_approval_call_ids
                )
                or not self._answer_covers_card(answers, card)
            ):
                return False
            consumed = await transport.answer_pending_question(
                answers,
                expected_call_id=expected_call_id,
            )
            if consumed:
                await self._emit_approval_resolved(
                    answers,
                    expected_turn_id=card.turn_id,
                    expected_call_id=expected_call_id,
                )
            return consumed
        if self._active_turn_id != expected_turn_id and not any(
            c.turn_id == expected_turn_id and cid in self._blocking_approval_call_ids
            for cid, c in self._pending_approvals.items()
        ):
            return False
        consumed = await transport.answer_pending_question(answers)
        if consumed:
            await self._emit_approval_resolved(answers)
        return consumed

    async def resolve_answered_questions(
        self,
        text: str,
        *,
        expected_turn_id: Optional[str] = None,
        expected_call_id: Optional[str] = None,
    ) -> None:
        """Close question cards whose answer travels inside another turn."""
        answers = self._deps.parse_ask_question_response(text)
        if answers is not None and self._pending_approvals:
            await self._emit_approval_resolved(
                answers,
                expected_turn_id=expected_turn_id,
                expected_call_id=expected_call_id,
            )

    def can_steer_active_turn_in_place(self, expected_turn_id: Optional[str] = None) -> bool:
        """Return True when the active turn can be steered in place without cancelling."""
        transport = self._native_transport
        if transport is None or not transport.turn_in_flight:
            return False
        if expected_turn_id is not None and self._active_turn_id != expected_turn_id:
            return False
        if is_background_turn_metadata(self._active_turn_id, self._active_turn_metadata):
            return False
        probe = getattr(transport, "can_steer_in_place", None)
        if callable(probe):
            return bool(probe())
        return bool(
            getattr(transport, "supports_active_steering", False)
            and callable(getattr(transport, "steer_active_turn", None))
        )

    def can_inject_active_turn_in_place(self) -> bool:
        """True only when a background result can join the active turn losslessly.

        Stricter than :meth:`can_steer_active_turn_in_place`: a turn parked on
        a user approval or question keeps producing tool/assistant records, so
        folding an unrelated result into it would interleave two conversations
        and absorb the answer slot. Those turns always take the turn-end handoff
        instead. The extra MASO confirmation check closes the case where a
        still-running child agent made the provider consider itself steerable
        while a confirmation card is open to the user.
        """
        if not self.can_steer_active_turn_in_place():
            return False
        if self._blocking_approval_call_ids:
            return False
        if self.has_pending_question():
            return False
        transport = self._native_transport
        if transport is not None and getattr(transport, "_pending_confirmations", None):
            return False
        return True

    async def nudge_active_turn(
        self,
        text: str,
        expected_turn_id: str,
        *,
        reset_efficiency: bool = False,
    ) -> bool:
        """Inject one server-side notice into the running turn, never cancelling it.

        This is the safe primitive for wind-down, Tier-1 self-rescue, and soft
        efficiency nudges: the provider either accepts the guidance inside the
        same turn (Codex ``turn/steer``, Claude persistent stdin, MASO next-turn)
        or the notice is simply not delivered. Unlike a ``delivery="steer"`` send,
        it does not publish a superseded turn, does not rename the turn id, and
        never falls back to cancelling the provider turn. Returns whether it was
        accepted.
        """
        transport = self._native_transport
        if transport is None or not transport.turn_in_flight:
            return False
        if self._active_turn_id != expected_turn_id:
            return False
        if is_background_turn_metadata(self._active_turn_id, self._active_turn_metadata):
            return False
        if not self.can_steer_active_turn_in_place(expected_turn_id):
            return False
        async with self._send_lock:
            # Re-check under the lock: the turn may have finished while waiting.
            if not transport.turn_in_flight or self._active_turn_id != expected_turn_id:
                return False
            try:
                # Pass reset_efficiency & skip_prefixes when supported (SessionCore),
                # falling back gracefully for minimal test transport doubles.
                try:
                    accepted = bool(
                        await transport.steer_active_turn(
                            text,
                            [],
                            reset_efficiency=reset_efficiency,
                            skip_prefixes=True,
                        )
                    )
                except TypeError:
                    accepted = bool(await transport.steer_active_turn(text, []))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "agent-stream wind-down nudge failed for %s",
                    self.session_id,
                    exc_info=True,
                )
                return False
        if accepted:
            logger.info("agent-stream wind-down nudge accepted for turn %s", expected_turn_id)
        return accepted

    def turn_progress_snapshot(
        self, expected_turn_id: Optional[str] = None
    ) -> Optional["TurnProgressSnapshot"]:
        """Read-only view of genuine activity for a time-budget policy.

        Only real progress counts: the model's last accepted provider output
        (capacity-queue heartbeats already excluded upstream), live tool calls
        with their start times, active child agents, and unanswered approval
        cards. ``None`` means no turn matching ``expected_turn_id`` is running.
        """
        from ...subagent_timeout import TurnProgressSnapshot

        transport = self._native_transport
        if transport is None or not transport.turn_in_flight:
            return None
        if expected_turn_id is not None and self._active_turn_id != expected_turn_id:
            return None
        started = [
            stamp
            for call_id, stamp in self._active_tool_started_at.items()
            if call_id in self._active_tool_call_ids
        ]
        eff_probe = getattr(transport, "efficiency_snapshot", None)
        eff = eff_probe() if callable(eff_probe) else None
        return TurnProgressSnapshot(
            last_activity_at=self._last_event_at,
            active_tool_calls=len(self._active_tool_call_ids),
            latest_tool_started_at=max(started) if started else None,
            active_subagent_threads=len(self._active_subagent_threads),
            blocking_approvals=len(self._blocking_approval_call_ids),
            waiting_for_capacity=bool(
                self._waiting_for_model_capacity or self._provider_retry_until
            ),
            efficiency_state=getattr(eff, "efficiency_state", "healthy"),
            advisory_reason=getattr(eff, "advisory_reason", None),
            novel_progress_count=int(getattr(eff, "novel_progress_count", 0)),
            tool_calls_total=int(getattr(eff, "tool_calls_total", 0)),
            unique_call_ratio=float(getattr(eff, "unique_call_ratio", 1.0)),
            err_streak=int(getattr(eff, "err_streak", 0)),
            poll_blocked_seconds=float(getattr(eff, "poll_blocked_seconds", 0.0)),
            last_call_input_tokens=getattr(eff, "last_call_input_tokens", None),
            recent_steps_brief=tuple(getattr(eff, "recent_steps_brief", ()) or ()),
            can_steer_in_place=self.can_steer_active_turn_in_place(expected_turn_id),
        )

    def accepts_question_followup(
        self,
        text: str,
        expected_turn_id: str,
        *,
        expected_call_id: Optional[str] = None,
    ) -> bool:
        """One-shot steer providers answer questions with a new turn, not in-turn."""
        session = self._session_getter()
        answers = self._deps.parse_ask_question_response(text)
        if (
            session is None
            or get_spec(session.agent_type).approval_channels[Surface.DIRECT_CHAT]
            is not ApprovalChannel.ONESHOT_STEER
        ):
            return False
        if answers is None:
            return False
        if expected_call_id is not None:
            card = self._pending_approvals.get(expected_call_id)
            return bool(
                card is not None
                and card.turn_id == expected_turn_id
                and self._answer_covers_card(answers, card)
            )
        return any(
            card.turn_id == expected_turn_id and self._answer_covers_card(answers, card)
            for card in self._pending_approvals.values()
        )

    async def send_message(
        self,
        text: str,
        images: List[bytes],
        client_turn_id: str,
        *,
        previews: Optional[List[Optional[bytes]]] = None,
        delivery: str = "normal",
        reuse_attachments: Optional[List[Dict[str, Any]]] = None,
        visible_text: Optional[str] = None,
        turn_metadata: Optional[Dict[str, Any]] = None,
        before_send: Optional[Callable[[], Awaitable[None]]] = None,
        before_delivery: Optional[Callable[[], None]] = None,
        delivery_guard: Optional[Callable[[], None]] = None,
        before_steer_fallback: Optional[Callable[[], Awaitable[None]]] = None,
        allow_question_answer: bool = True,
        retain_previews_on_delivery_failure: bool = True,
    ) -> None:
        """Atomically deliver a user turn (text + images) to the native transport.

        This is the composer's single input path for CHAT sessions. The same
        ``ProviderSession`` that produces the structured stream also consumes
        the turn, so input and output never diverge across two sessions.

        ``images`` are the original (full-resolution) bytes sent to the
        provider. ``previews`` are the display images the frontend uploaded
        (the original itself when it fits the cache cap); only the previews
        are persisted to the attachment cache.

        If ``previews`` is ``None`` the originals are still sent to the
        provider but **not** durably cached — the ``turn_started`` event
        carries non-renderable placeholder metadata so the turn is still
        visible but no image bytes are persisted.

        ``reuse_attachments`` (edit-resend): the leading
        ``len(reuse_attachments)`` entries of ``images`` re-send the original
        turn's images, and the supplied metadata (with its existing attachment
        ids) is carried straight into the ``turn_started`` event so the new
        turn re-references the original turn's image attachments rather than
        dropping them.  Those preview slots are ignored and nothing is
        persisted for them (``saved_ids`` stays empty, so a later failure never
        deletes an existing preview).

        Images beyond that prefix are *new* images the user added while editing
        the turn.  They are persisted from their own ``previews`` slot exactly
        like the normal path: a real preview gets a fresh attachment id and
        joins ``saved_ids`` (so the failure cleanup covers it), a ``None``
        preview slot gets non-renderable placeholder metadata.  The resulting
        attachment metadata is therefore ``reused metas + new metas`` in the
        order of ``images``.

        ``retain_previews_on_delivery_failure`` (edit-resend only): an ordinary
        send keeps the previews it persisted even when the provider rejects the
        turn, because the durable ``turn_started`` stays in the store and must
        render.  A caller that rolls the turn back instead (edit-resend restores
        the pre-edit store) passes ``False``: the previews it persisted are then
        deleted on that failure path, so a rolled-back edit leaves no orphaned
        cache entries.  Only ids this call saved are ever deleted; reused
        attachments belong to the original turn.

        Transaction ordering (all under ``self._send_lock``):

        1. busy check (``transport.turn_in_flight``)
        2. session existence check
        3. preview count validation (``len(previews) == len(images)``)
        4. persist bounded previews to the attachment cache
        5. publish ``turn_started`` (durable)
        6. deliver to provider

        If step 4 partially fails, any already-saved preview ids are deleted.
        If step 5 fails, all newly saved preview ids are deleted (the turn has
        no durable identity). Once step 5 succeeds, the previews are retained
        even if step 6 fails — the user turn exists and must remain renderable.

        Stable turn identity: the frontend supplies ``client_turn_id``. Before
        the provider runs, we append an authoritative ``turn_started`` event
        stamped with that id (and ``message_id={turn_id}:user``) so the user's
        message is immediately visible and can never be confused with a later
        identical message. ``self._active_turn_id`` is set so every provider
        event normalized during this turn inherits the same ``turn_id``.

        Fail-closed: no native transport raises ``RuntimeError``; the caller
        maps it to an HTTP error rather than falling back to tmux. On send
        failure we append an ``error`` and a ``turn_completed(status=failed)``
        for the same ``turn_id`` so the frontend never leaves the turn pending.
        """
        self._require_startable_incarnation()
        transport = self._native_transport
        if transport is None:
            raise RuntimeError("no native transport for this session; use the terminal send path")
        if self._native_error is not None:
            raise RuntimeError(self._native_error)
        if self._send_admission is not None and not self._send_admission():
            raise NativeInputNotSubmittedError(
                "service is shutting down; try again after it reconnects"
            )
        # A prior manual Stop may still be killing/relaunching the provider.
        # Wait for that bounded teardown BEFORE taking the send lock so the new
        # turn/start reaches the fresh app-server rather than the process being
        # killed. The composer-side lock was already released by the cancelled
        # edge, so this only bounds a resend sent within the teardown window.
        await self._await_turn_teardown()
        self._require_startable_incarnation()
        if not transport._started:
            await transport.start()
        elif self._hard_failed and not self.is_running():
            await transport.restart_for_recovery()
        if self._hard_failed:
            self._hard_failed = False
            self._deps._HARD_FAILED_SESSION_IDS.discard(self.session_id)
            self._last_error = None
            if not self.is_running():
                await self.start()
        elif (
            not self.is_running()
            and (self._stopped or self._subscribers or self._completion_subscribers)
            and callable(getattr(transport, "read_line", None))
        ):
            await self.start()
        self._require_startable_incarnation()

        # A structured answer to a provider-native blocking question (e.g.
        # Codex ``requestUserInput``) must be routed as the question's JSON-RPC
        # response — NOT as a new turn. The turn is blocked waiting for that
        # answer, so the busy-check below would either raise or steer-cancel
        # the very turn we are answering. Intercept before the send lock;
        # providers without a question channel return False and fall through.
        if allow_question_answer and not images:
            parsed_answers = self._deps.parse_ask_question_response(text)
            if parsed_answers is not None:
                consumed = await transport.answer_pending_question(parsed_answers)
                # The card is answered either way: RPC-blocking providers
                # (Codex/TraeX/Cursor) consumed the answer as the blocking
                # JSON-RPC response; one-shot steer providers (Claude) return
                # False and deliver it as a steer/follow-up below.
                # Persist an ``approval_resolved`` for each answered card so a
                # reload marks it resolved instead of rendering an open card
                # inside a completed turn (and re-submitting a stale card no
                # longer sends the raw JSON as a genuine new turn).
                if consumed or self._pending_approvals:
                    await self._emit_approval_resolved(parsed_answers)
                if consumed:
                    return

        async with self._send_lock:
            self._require_startable_incarnation()
            if self._send_admission is not None and not self._send_admission():
                raise NativeInputNotSubmittedError(
                    "service is shutting down; try again after it reconnects"
                )
            # 1. Busy check BEFORE any state mutation. If a turn is already in
            #    flight, fail fast so the in-flight turn's _active_turn_id and
            #    _run_epoch are never overwritten — unless the caller steers.
            use_active_steering = False
            steer_handed_off = False
            steer_fallback_prepared = False
            open_tree_takeover = False
            open_tree_steer = False

            async def _prepare_steer_fallback() -> None:
                nonlocal steer_fallback_prepared
                if steer_fallback_prepared or before_steer_fallback is None:
                    return
                steer_fallback_prepared = True
                await before_steer_fallback()

            def _idle_root_on_subagents() -> bool:
                """Whether the open tree's root reply ended and only children run."""
                if self._blocking_approval_call_ids or self.has_pending_question():
                    # A card or a provider question still owns the reader's
                    # attention, so the boundary is not this turn's to take.
                    return False
                probe = getattr(transport, "idle_root_waiting_on_subagents", False)
                return bool(probe() if callable(probe) else probe)

            def _next_turn_boundary_intact() -> bool:
                """The open tree still holds while this session queues its next turn."""
                if self._blocking_approval_call_ids or self.has_pending_question():
                    return False
                probe = getattr(transport, "next_turn_boundary_intact", False)
                return bool(probe() if callable(probe) else probe)

            def _native_children_running() -> bool:
                """Whether cancelling the active turn would abort native children."""
                probe = getattr(transport, "native_children_running", False)
                return bool(probe() if callable(probe) else probe)

            def _can_steer_open_tree_in_place() -> bool:
                """Whether this transport can queue input without aborting the tree."""
                probe = getattr(transport, "can_steer_in_place", None)
                return bool(probe()) if callable(probe) else False

            try:
                goal_join = bool((turn_metadata or {}).get("goal_join"))
                if transport.turn_in_flight:
                    active_meta = self._active_turn_metadata or {}
                    active_origin = active_meta.get("origin")
                    active_id = self._active_turn_id or ""
                    is_bg_active = bool(active_meta.get("yields_to_user")) or (
                        active_origin not in {"web", "feishu", "hub_message"}
                        and (
                            active_origin
                            in {"scheduled_task", "event_wake", "wake", "tidy", "patrol"}
                            or (active_origin is None and active_id.startswith("scheduled-"))
                        )
                    )
                    incoming_origin = (turn_metadata or {}).get("origin")
                    if delivery == "inject":
                        # A background result must never cancel, replace or
                        # interrupt in-flight provider work. It either joins the
                        # active turn losslessly right now, or it is parked for
                        # the turn-end handoff — never a cancel fallback.
                        if is_bg_active or not self.can_inject_active_turn_in_place():
                            raise NativeSteerUnavailable(
                                "the active turn cannot accept a lossless in-place injection",
                                authoritative_unaccepted=True,
                            )
                        use_active_steering = True
                    elif delivery == "next_turn":
                        # A due scheduled turn takes the boundary of a provider
                        # tree whose root reply already ended and whose native
                        # children keep the turn guard: the queued next-turn POST
                        # starts a new root and never aborts them. Nothing of the
                        # open tree is cancelled or interrupted here, so it does
                        # not matter whether that root turn was a background one.
                        # Any other shape still owns the Chat, so park instead.
                        if not _idle_root_on_subagents():
                            raise NativeSteerUnavailable(
                                "the active turn is not idle on native sub-agents",
                                authoritative_unaccepted=True,
                            )
                        use_active_steering = True
                        open_tree_takeover = True
                    elif delivery == "steer" or (is_bg_active and incoming_origin == "feishu"):
                        # Providers with supports_active_steering (Codex turn/steer,
                        # Claude persistent stream-json stdin) steer the active turn
                        # in place when possible, smoothly falling back to
                        # cancel_active_turn + send_message if unavailable/rejected.
                        can_native_steer = (
                            delivery == "steer"
                            and not is_bg_active
                            and self.can_steer_active_turn_in_place()
                        )
                        if _native_children_running():
                            # The active turn is an open provider tree whose
                            # native children would be aborted by
                            # cancel_active_turn. A Feishu turn never steers
                            # mid-turn into a live open tree (its queue gate
                            # waits for the tree to settle, and a raced send
                            # parks with 409 chat_busy instead of closing a
                            # streaming scheduled root early). A Web steer runs
                            # Steer-First below so a refusal publishes nothing
                            # and never falls back to cancelling the tree.
                            if incoming_origin == "feishu" or delivery != "steer":
                                raise NativeSteerUnavailable(
                                    "the open provider tree still runs native children",
                                    authoritative_unaccepted=True,
                                )
                            if not _can_steer_open_tree_in_place():
                                raise NativeSteerUnavailable(
                                    "the open provider tree still runs native children",
                                    authoritative_unaccepted=True,
                                )
                            use_active_steering = True
                            open_tree_steer = True
                        elif can_native_steer:
                            use_active_steering = True
                        else:
                            # Fallback steer or user Feishu preemption of a background
                            # turn immediately re-sends on the same transport, so its
                            # cancel must finish tearing down the old provider turn
                            # before delivery. Keep _steer_in_progress set across the
                            # teardown-to-send gap so external observers never see a
                            # false-idle window.
                            if delivery == "steer":
                                self._steer_in_progress = True
                                await _prepare_steer_fallback()
                            await self._cancel_active_turn_locked(transport, await_teardown=True)
                    else:
                        raise RuntimeError(
                            "a turn is already in flight; wait for it to complete before "
                            "sending another message"
                        )
                elif delivery == "steer" and before_steer_fallback is not None:
                    self._steer_in_progress = True
                    await _prepare_steer_fallback()
                    if transport.turn_in_flight:
                        await self._cancel_active_turn_locked(transport, await_teardown=True)
                if delivery == "inject" and goal_join and not transport.turn_in_flight:
                    # The Goal continuation ended before this result joined it.
                    # Starting a fresh turn here would compete with the Goal's
                    # own next dispatch and can pause it; park for the boundary.
                    raise NativeSteerUnavailable(
                        "the Goal turn ended before the background result could join it",
                        authoritative_unaccepted=True,
                    )

                # 2. Session existence check.
                session = self._session_getter()
                if session is None:
                    raise RuntimeError("session no longer exists")
                if before_send is not None:
                    await before_send()
                if delivery == "inject" and use_active_steering:
                    # Re-check immediately before any write: the caller's
                    # admission and this transport read are separated by awaits.
                    if not transport.turn_in_flight:
                        if goal_join:
                            raise NativeSteerUnavailable(
                                "the Goal turn ended before the background result could join it",
                                authoritative_unaccepted=True,
                            )
                        # The turn ended while preparing; deliver as the next
                        # turn instead of publishing an empty boundary.
                        use_active_steering = False
                    elif not self.can_inject_active_turn_in_place():
                        raise NativeSteerUnavailable(
                            "the active turn can no longer accept a lossless injection",
                            authoritative_unaccepted=True,
                        )
                if open_tree_takeover:
                    # Re-check immediately before any write: the boundary must
                    # still be exactly an idle root with live native children.
                    if not transport.turn_in_flight:
                        # The tree settled while preparing; deliver this turn
                        # normally instead of publishing a stale boundary.
                        use_active_steering = False
                        open_tree_takeover = False
                    elif not _idle_root_on_subagents():
                        raise NativeSteerUnavailable(
                            "the open tree is no longer idle on native sub-agents",
                            authoritative_unaccepted=True,
                        )
                if open_tree_steer:
                    # Re-check immediately before any write: if the tree
                    # settled while preparing, deliver normally; if children
                    # still run and in-place steering closed, park without
                    # cancelling or publishing a turn boundary.
                    if not transport.turn_in_flight:
                        use_active_steering = False
                        open_tree_steer = False
                    elif _native_children_running() and not _can_steer_open_tree_in_place():
                        raise NativeSteerUnavailable(
                            "the open provider tree can no longer be steered in place",
                            authoritative_unaccepted=True,
                        )
                # 3. Preview count validation. When the frontend supplies previews,
                #    there must be exactly one per image. When previews is None,
                #    originals are sent but NOT cached (placeholder metadata only).
                if previews is not None and len(previews) != len(images):
                    raise ValueError(
                        f"preview count ({len(previews)}) must match image count ({len(images)})"
                    )

                # 4. Persist the uploaded display images.
                attachment_metas: List[Dict[str, Any]] = []
                saved_ids: List[str] = []
                try:
                    if reuse_attachments is not None:
                        reused_count = len(reuse_attachments)
                        attachment_metas = [
                            dict(m) for m in reuse_attachments if isinstance(m, dict)
                        ]
                        extra_images = images[reused_count:]
                        extra_previews = (
                            previews[reused_count:]
                            if previews is not None and len(previews) > reused_count
                            else None
                        )
                        for index, image in enumerate(extra_images):
                            preview = extra_previews[index] if extra_previews is not None else None
                            if preview is None:
                                attachment_metas.append(
                                    {
                                        "id": None,
                                        "mime_type": self._deps._detect_image_mime(image)
                                        or "image/png",
                                        "bytes": len(image),
                                        "width": None,
                                        "height": None,
                                    }
                                )
                                continue
                            mime = self._deps._detect_image_mime(preview) or "image/png"
                            meta = await self.attachment_store.save(mime, preview)
                            saved_ids.append(meta["id"])
                            attachment_metas.append(meta)
                    elif previews is not None:
                        for image, preview in zip(images, previews):
                            if preview is None:
                                attachment_metas.append(
                                    {
                                        "id": None,
                                        "mime_type": self._deps._detect_image_mime(image)
                                        or "image/png",
                                        "bytes": len(image),
                                        "width": None,
                                        "height": None,
                                    }
                                )
                                continue
                            mime = self._deps._detect_image_mime(preview) or "image/png"
                            meta = await self.attachment_store.save(mime, preview)
                            saved_ids.append(meta["id"])
                            attachment_metas.append(meta)
                    else:
                        for img in images:
                            attachment_metas.append(
                                {
                                    "id": None,
                                    "mime_type": self._deps._detect_image_mime(img) or "image/png",
                                    "bytes": len(img),
                                    "width": None,
                                    "height": None,
                                }
                            )
                    if self._send_admission is not None and not self._send_admission():
                        raise NativeInputNotSubmittedError(
                            "service is shutting down; try again after it reconnects"
                        )
                except BaseException:
                    for att_id in saved_ids:
                        try:
                            await self.attachment_store._delete_by_id(att_id)
                        except Exception:
                            logger.exception(
                                "failed to clean up preview %s after partial save", att_id
                            )
                    raise

                # Provider submission bookkeeping, kept above the publish step so
                # an in-place injection can write first and publish afterwards.
                prior_delivery_uncertain = bool(getattr(transport, "_delivery_uncertain", False))
                if hasattr(transport, "_submission_delivery_uncertain"):
                    transport._submission_delivery_uncertain = False
                if hasattr(transport, "_submission_outcome_uncertain"):
                    transport._submission_outcome_uncertain = False
                before_delivery_called = False

                def mark_before_delivery() -> None:
                    nonlocal before_delivery_called
                    if getattr(transport, "adapter_id", None) == "cursor-native":
                        setattr(transport, "_cursor_unsubmitted_turn_id", None)
                    if hasattr(transport, "_quarantined_turn_id"):
                        transport._quarantined_turn_id = client_turn_id
                    if before_delivery is not None and not before_delivery_called:
                        before_delivery_called = True
                        before_delivery()

                # Steer-First delivery: the provider write happens before any
                # Hub event is published, so a rejection publishes nothing and
                # leaves the superseded turn, its epoch and the adapter state
                # exactly as they were. Nothing on this path may cancel.
                steer_first_accepted = False
                prior_quarantined_turn = getattr(transport, "_quarantined_turn_id", None)
                # The superseded turn's answer, read before the write. A next-turn
                # takeover closes that turn as completed and must hand its reply
                # to the Feishu/Dot consumers, and the successor's first deltas
                # can already land in these buffers once the write returns.
                boundary_assistant_text = (
                    self._visible_assistant_text
                    if self._goal_protocol_sanitizer is not None
                    else self._assistant_text
                )
                boundary_final_text = self._final_assistant_text

                def _disown_unsubmitted_write() -> None:
                    """Undo pre-POST bookkeeping after an authoritative non-delivery."""
                    if hasattr(transport, "_quarantined_turn_id"):
                        transport._quarantined_turn_id = prior_quarantined_turn
                    # The transport records "outcome uncertain" for a steering
                    # write that never started; nothing reached the provider, so
                    # the caller may safely retry at the next boundary.
                    if hasattr(transport, "_submission_outcome_uncertain"):
                        transport._submission_outcome_uncertain = False

                async def _cleanup_unpublished_previews() -> None:
                    for att_id in saved_ids:
                        try:
                            await self.attachment_store._delete_by_id(att_id)
                        except Exception:
                            logger.exception(
                                "failed to clean up preview %s after rejected delivery",
                                att_id,
                            )

                if (
                    use_active_steering
                    and not open_tree_takeover
                    and not open_tree_steer
                    and delivery == "steer"
                    and _native_children_running()
                ):
                    open_tree_steer = True

                if (
                    delivery == "inject" or open_tree_takeover or open_tree_steer
                ) and transport.turn_in_flight:
                    takeover = open_tree_takeover
                    steer_images = images if (takeover or open_tree_steer) else []
                    queued_write_started = False

                    def steer_first_admission() -> None:
                        if delivery_guard is not None:
                            delivery_guard()
                        if takeover:
                            # The provider calls this again immediately before
                            # its POST, so a race that opens a confirmation card
                            # or wakes the root still publishes nothing. Once the
                            # queued write itself is under way it has already
                            # cleared the tree's end marker, so only the tree-side
                            # facts are re-asserted.
                            intact = (
                                _next_turn_boundary_intact()
                                if queued_write_started
                                else _idle_root_on_subagents()
                            )
                            if not intact:
                                raise NativeSteerUnavailable(
                                    "the open tree is no longer idle on native sub-agents",
                                    authoritative_unaccepted=True,
                                )
                        elif open_tree_steer and _native_children_running():
                            if not _can_steer_open_tree_in_place():
                                raise NativeSteerUnavailable(
                                    "the open provider tree can no longer be steered in place",
                                    authoritative_unaccepted=True,
                                )
                        mark_before_delivery()

                    try:
                        if hasattr(transport, "delivery_admission"):
                            with transport.delivery_admission(steer_first_admission):
                                steer_first_admission()
                                queued_write_started = True
                                steer_first_accepted = await transport.steer_active_turn(
                                    text, steer_images
                                )
                        else:
                            steer_first_admission()
                            queued_write_started = True
                            steer_first_accepted = await transport.steer_active_turn(
                                text, steer_images
                            )
                    except NativeSteerUnavailable:
                        _disown_unsubmitted_write()
                        await _cleanup_unpublished_previews()
                        raise
                    except Exception as exc:
                        # A pre-write provider failure (for example the turn
                        # ending before the POST) is authoritative non-execution:
                        # nothing reached the provider, so the caller may retry at
                        # the next boundary. A genuinely uncertain write keeps the
                        # at-most-once fence and re-raises.
                        uncertain = bool(
                            getattr(transport, "_submission_delivery_uncertain", False)
                            or getattr(transport, "_submission_outcome_uncertain", False)
                            or (
                                not prior_delivery_uncertain
                                and bool(getattr(transport, "_delivery_uncertain", False))
                            )
                        )
                        if uncertain:
                            if getattr(transport, "_submission_outcome_uncertain", False):
                                transport._submission_outcome_uncertain = False
                            await _cleanup_unpublished_previews()
                            raise
                        _disown_unsubmitted_write()
                        await _cleanup_unpublished_previews()
                        raise NativeSteerUnavailable(
                            "the active turn could not accept the queued input",
                            authoritative_unaccepted=True,
                        ) from exc
                    if not steer_first_accepted:
                        _disown_unsubmitted_write()
                        await _cleanup_unpublished_previews()
                        raise NativeSteerUnavailable(
                            "the active turn rejected the queued input; "
                            "wait for its next turn boundary",
                            authoritative_unaccepted=True,
                        )

                # 5. Authoritative turn start: publish the user's message before
                #    the provider does anything.
                superseded_turn_id: Optional[str] = None
                superseded_epoch = self._run_epoch
                superseded_snapshot: Optional[InterruptedTurnContext] = None
                superseded_carried: List[InterruptedTurnContext] = []
                if use_active_steering and self._active_turn_id is not None:
                    superseded_turn_id = self._active_turn_id
                    superseded_snapshot = self._snapshot_active_turn()
                    superseded_carried = list(self._active_turn_carried_interrupted_turns)
                    if open_tree_takeover:
                        # The tree's root reply already ended; only native
                        # children keep the guard. Close this Hub turn as a
                        # completed *steered* boundary: the successor owns the
                        # lane (so nothing treats this as a release), while the
                        # turn's open sub-threads stay attached to it. Its answer
                        # still has to reach consumers: a Feishu/Dot reply waiter
                        # fails the turn without ``assistant_text`` and the Dot
                        # journal drops the reply without it.
                        superseded_payload: Dict[str, Any] = {
                            "steered": True,
                            "open_tree": True,
                            "subagents_running": True,
                            "superseded_by_turn_id": client_turn_id,
                        }
                        if isinstance(boundary_assistant_text, str) and (
                            boundary_assistant_text.strip()
                        ):
                            superseded_payload["assistant_text"] = boundary_assistant_text
                            final = boundary_final_text.strip()
                            if (
                                is_substantive_answer(final)
                                and final != boundary_assistant_text.strip()
                            ):
                                superseded_payload["final_text"] = final
                    elif delivery == "inject" and steer_first_accepted:
                        superseded_payload = {
                            "steered": True,
                            "injected": True,
                            "superseded_by_turn_id": client_turn_id,
                        }
                    else:
                        superseded_payload = {"steered": True}
                    try:
                        superseded_completed = await self._publish_turn_completion(
                            turn_id=superseded_turn_id,
                            run_epoch=superseded_epoch,
                            status="completed" if open_tree_takeover else "cancelled",
                            extra_payload=superseded_payload,
                        )
                        self._notify_post_persist(superseded_completed)
                    except Exception:
                        logger.exception(
                            "agent_stream store append failed for steered turn session %s",
                            self.session_id,
                        )
                self._active_turn_id = client_turn_id
                self._active_turn_metadata = dict(turn_metadata) if turn_metadata else None
                if hasattr(transport, "_active_turn_metadata"):
                    transport._active_turn_metadata = dict(turn_metadata) if turn_metadata else None
                self._active_turn_summary = text if visible_text is None else visible_text
                self._active_turn_provider_text = clean_user_prompt_text(text)
                self._active_turn_images = list(images)
                if (
                    steer_first_accepted
                    and not open_tree_takeover
                    and getattr(transport, "adapter_id", None) == "claude-native"
                ):
                    # Claude may have to replay the same envelope after an
                    # unexpected EOF, so the superseded turn's un-retained user
                    # context must keep travelling with the injected turn.
                    carried_in_place = [*superseded_carried]
                    if superseded_snapshot is not None and superseded_snapshot.has_content():
                        carried_in_place.append(superseded_snapshot)
                    self._active_turn_carried_interrupted_turns = carried_in_place[
                        -_MAX_INTERRUPTED_TURNS:
                    ]
                else:
                    self._active_turn_carried_interrupted_turns = []
                if use_active_steering and not open_tree_takeover:
                    self._last_event_at = asyncio.get_running_loop().time()
                    self._assistant_text = ""
                    self._visible_assistant_text = ""
                    self._final_assistant_text = ""
                    self._final_text_after_tool = False
                    self._goal_terminal_at = None
                elif open_tree_takeover:
                    # The successor turn starts from its own answer slate, but
                    # the earlier turn's native children and their tool calls are
                    # still running: their trackers must keep describing them.
                    self._reset_successor_turn_state()
                else:
                    self._reset_turn_watchdog_state()
                prior_goal_protocol_turn = self._goal_protocol_turn
                prior_goal_protocol_sanitizer = self._goal_protocol_sanitizer
                self._goal_protocol_turn = bool(
                    turn_metadata and turn_metadata.get("protocol") == "goal-continuation-v1"
                )
                self._goal_protocol_sanitizer = (
                    self._deps._GoalProtocolSanitizer() if self._goal_protocol_turn else None
                )
                if delivery == "inject" and steer_first_accepted and prior_goal_protocol_turn:
                    # The injected result continues the same provider turn, so
                    # the Goal protocol quarantine must keep hiding its tags.
                    self._goal_protocol_turn = True
                    self._goal_protocol_sanitizer = prior_goal_protocol_sanitizer
                self._run_epoch += 1
                if use_active_steering:
                    migrate = getattr(self.adapter, "migrate_turn_state", None)
                    if callable(migrate):
                        migrate(
                            self.session_id,
                            from_epoch=superseded_epoch,
                            to_epoch=self._run_epoch,
                            from_turn_id=superseded_turn_id,
                            to_turn_id=client_turn_id,
                        )
                self._turn_completed_seen = False
                ctx = NormalizeContext(
                    session_id=self.session_id,
                    tab_id=session.tab_id,
                    agent_type=session.agent_type,
                    run_epoch=self._run_epoch,
                    turn_id=client_turn_id,
                )
                stored_summary = text if visible_text is None else visible_text
                turn_started_payload: Dict[str, Any] = {
                    "summary": stored_summary,
                    "attachments": attachment_metas,
                    "mode": session.chat_mode.value,
                }
                if turn_metadata:
                    turn_started_payload["metadata"] = dict(turn_metadata)
                turn_started = ctx.event(
                    AgentStreamEventType.TURN_STARTED,
                    turn_started_payload,
                )
                turn_started = redact_event(turn_started)
                provider_identity = {
                    "provider_text_sha256": hash_provider_text(text),
                    "stored_text_incomplete": (
                        not isinstance(turn_started.payload.get("summary"), str)
                        or turn_started.payload.get("summary") != stored_summary
                    ),
                }
                merged_metadata = dict(turn_started.payload.get("metadata") or {})
                merged_metadata.update(provider_identity)
                turn_started = turn_started.model_copy(
                    update={
                        "payload": {**turn_started.payload, "metadata": merged_metadata},
                    }
                )
                try:
                    await self._publish(turn_started)
                except BaseException:
                    logger.exception(
                        "agent_stream store append failed for turn_started session %s",
                        self.session_id,
                    )
                    for att_id in saved_ids:
                        try:
                            await self.attachment_store._delete_by_id(att_id)
                        except Exception:
                            logger.exception(
                                "failed to clean up preview %s after publish failure",
                                att_id,
                            )
                    self._active_turn_id = None
                    self._active_turn_metadata = None
                    self._active_turn_summary = ""
                    self._active_turn_provider_text = ""
                    self._active_turn_images = []
                    self._active_turn_carried_interrupted_turns = []
                    raise
                self._native_terminal_status = None

                # 6. Deliver to the provider.
                uses_provider_prepare = (
                    getattr(type(transport), "send_message", None) is ProviderSession.send_message
                    and "send_message" not in getattr(transport, "__dict__", {})
                    and hasattr(transport, "delivery_admission")
                )

                async def submit_to_provider() -> None:
                    if self._send_admission is not None and not self._send_admission():
                        raise NativeInputNotSubmittedError(
                            "service is shutting down; try again after it reconnects"
                        )
                    if steer_first_accepted:
                        # The provider already consumed this input before the Hub
                        # turn boundary was published; never write it twice.
                        return
                    if use_active_steering and transport.turn_in_flight:

                        def steer_admission() -> None:
                            if delivery_guard is not None:
                                delivery_guard()
                            mark_before_delivery()

                        if hasattr(transport, "delivery_admission"):
                            with transport.delivery_admission(steer_admission):
                                if delivery_guard is not None:
                                    delivery_guard()
                                steered = await transport.steer_active_turn(text, images)
                        else:
                            steer_admission()
                            steered = await transport.steer_active_turn(text, images)
                        if steered:
                            if getattr(transport, "adapter_id", None) == "claude-native":
                                carried_in_place = [*superseded_carried]
                                if (
                                    superseded_snapshot is not None
                                    and superseded_snapshot.has_content()
                                ):
                                    carried_in_place.append(superseded_snapshot)
                                self._active_turn_carried_interrupted_turns = carried_in_place[
                                    -_MAX_INTERRUPTED_TURNS:
                                ]
                            else:
                                # Providers that accept native in-place steering
                                # (MASO next_turn, Codex turn/steer) have already
                                # persisted the superseded turn; only the new
                                # steered turn itself should be compensated if a
                                # later Stop cancels it before injection.
                                self._active_turn_carried_interrupted_turns = []
                            return
                        if open_tree_takeover or _native_children_running():
                            # Never fall back to cancelling here: the open tree
                            # owns native children this input must not abort.
                            # Park the intent for the next boundary instead.
                            raise NativeSteerUnavailable(
                                "the open provider tree rejected the queued input",
                                authoritative_unaccepted=True,
                            )
                        self._steer_in_progress = True
                        await _prepare_steer_fallback()
                        if hasattr(transport, "_last_cancelled_turn_retained"):
                            setattr(transport, "_last_cancelled_turn_retained", None)
                        await transport.cancel_active_turn()
                        self._record_cancelled_turn_outcome(
                            transport,
                            superseded_snapshot,
                            superseded_carried,
                            user_initiated=True,
                        )
                        if self._pending_approvals:
                            await self._emit_approval_resolved([])
                        self._pending_approvals.clear()
                        self._reset_turn_watchdog_state()
                        self.adapter.clear_turn_state(
                            NormalizeContext(
                                session_id=self.session_id,
                                tab_id=session.tab_id,
                                agent_type=session.agent_type,
                                run_epoch=self._run_epoch,
                                turn_id=client_turn_id,
                            )
                        )
                    elif use_active_steering and before_steer_fallback is not None:
                        self._steer_in_progress = True
                        await _prepare_steer_fallback()
                        if transport.turn_in_flight:
                            await transport.cancel_active_turn()
                    await self._maybe_recover_cold_interrupted_turns(transport)
                    provider_text, provider_images, carried_for_turn = (
                        self._prepare_provider_input_with_interrupted_context(
                            transport,
                            text,
                            images,
                            turn_id=client_turn_id,
                            turn_metadata=turn_metadata,
                        )
                    )
                    if not uses_provider_prepare:
                        mark_before_delivery()
                    if delivery_guard is None and not uses_provider_prepare:
                        await transport.send_message(provider_text, provider_images)
                    else:

                        def combined_admission() -> None:
                            if delivery_guard is not None:
                                delivery_guard()
                            if uses_provider_prepare:
                                mark_before_delivery()

                        with transport.delivery_admission(combined_admission):
                            if delivery_guard is not None:
                                delivery_guard()
                            if getattr(transport, "adapter_id", None) == "cursor-native":
                                setattr(transport, "_cursor_unsubmitted_turn_id", client_turn_id)
                            try:
                                await transport.send_message(provider_text, provider_images)
                            finally:
                                if getattr(transport, "adapter_id", None) == "cursor-native":
                                    setattr(transport, "_cursor_unsubmitted_turn_id", None)
                    self._active_turn_carried_interrupted_turns = carried_for_turn
                    if carried_for_turn or not is_background_turn_metadata(
                        client_turn_id, turn_metadata
                    ):
                        self._pending_interrupted_turns.clear()

                async def _run_submit_to_provider() -> None:
                    try:
                        await submit_to_provider()
                    finally:
                        self._steer_in_progress = False

                submit_task = asyncio.create_task(
                    _run_submit_to_provider(),
                    name=f"agent-stream-submit-{self.session_id[:8]}",
                )
                steer_handed_off = True
            finally:
                if not steer_handed_off:
                    self._steer_in_progress = False
            submit_exception: Optional[Exception] = None
            while True:
                try:
                    await asyncio.shield(submit_task)
                    break
                except asyncio.CancelledError:
                    if submit_task.done():
                        if submit_task.cancelled():
                            raise
                        break
                    current = asyncio.current_task()
                    if current is None or current.cancelling() == 0:
                        raise
                    current.uncancel()
                    continue
                except Exception as exc:
                    submit_exception = exc
                    break
            if submit_exception is None:
                try:
                    submit_task.result()
                except Exception as exc:
                    submit_exception = exc
            if submit_exception is not None:
                submission_uncertain = getattr(transport, "_submission_delivery_uncertain", None)
                if submission_uncertain is not None:
                    delivery_uncertain = bool(submission_uncertain)
                    transport._submission_delivery_uncertain = False
                else:
                    delivery_uncertain = not prior_delivery_uncertain and bool(
                        getattr(transport, "_delivery_uncertain", False)
                    )
                outcome_uncertain = bool(getattr(transport, "_submission_outcome_uncertain", False))
                if not retain_previews_on_delivery_failure:
                    # The caller rolls this turn back, which erases the
                    # turn_started that referenced these previews: keeping them
                    # would leave unreferenced cache entries (and any LRU
                    # evictions they caused) behind. Only this call's own ids
                    # are deleted; reused attachments are untouched.
                    for att_id in saved_ids:
                        try:
                            await self.attachment_store._delete_by_id(att_id)
                        except Exception:
                            logger.exception(
                                "failed to clean up preview %s after rejected delivery",
                                att_id,
                            )
                if delivery_uncertain or outcome_uncertain:
                    # The provider exposed a main turn before the request
                    # response failed. Keep its durable Hub turn active and
                    # avoid a second synthetic terminal edge. A contradictory
                    # post-completion rejection is a one-shot caller outcome;
                    # consume it here so it cannot leak into the next send.
                    if outcome_uncertain:
                        transport._submission_outcome_uncertain = False
                    raise submit_exception
                # The provider rejected or failed to start the turn. Publish an
                # error and a failed completion for the same turn_id so the
                # frontend can mark it failed instead of leaving it pending.
                err_ctx = replace(ctx, now=datetime.now(timezone.utc))
                exc_detail = str(submit_exception).strip()
                err_payload: Dict[str, Any] = {
                    "message": (
                        f"failed to deliver turn to provider: {exc_detail}"
                        if exc_detail
                        else "failed to deliver turn to provider"
                    ),
                    "error_class": type(submit_exception).__name__,
                }
                if exc_detail:
                    err_payload["detail"] = exc_detail
                err_event = err_ctx.event(
                    AgentStreamEventType.ERROR,
                    err_payload,
                )
                err_event = redact_event(err_event)
                try:
                    await self._publish_delivery_rejection_event(err_event)
                except Exception:
                    logger.exception(
                        "agent_stream store append failed for error session %s",
                        self.session_id,
                    )
                completed_payload: Dict[str, Any] = {
                    "status": "failed",
                    "delivery_rejected": True,
                    "error_class": type(submit_exception).__name__,
                }
                if getattr(transport, "_delivery_uncertain", False) or getattr(
                    transport, "_needs_abort", False
                ):
                    completed_payload["delivery_uncertain"] = True
                    quarantined_id = getattr(transport, "_quarantined_turn_id", None)
                    if isinstance(quarantined_id, str) and quarantined_id:
                        completed_payload["quarantined_turn_id"] = quarantined_id
                completed = err_ctx.event(
                    AgentStreamEventType.TURN_COMPLETED,
                    completed_payload,
                )
                completed = redact_event(completed)
                try:
                    await self._publish_delivery_rejection_event(completed)
                except Exception:
                    logger.exception(
                        "agent_stream store append failed for turn_completed session %s",
                        self.session_id,
                    )
                self._terminalize_native_runtime("failed")
                self._steer_in_progress = False
                self._active_turn_id = None
                self._active_turn_metadata = None
                self._active_turn_summary = ""
                self._active_turn_provider_text = ""
                self._active_turn_images = []
                self._active_turn_carried_interrupted_turns = []
                raise submit_exception
            # Provider submission reached its known accepted boundary. A
            # provider-owned uncertain response raises above while retaining
            # this durable turn for completion or explicit Stop.

    async def _maybe_recover_cold_interrupted_turns(self, transport: ProviderSession) -> None:
        """One-shot cold recovery of user-cancelled first turns from the store
        when the tailer was recreated and the provider has no committed turns."""
        if self._cold_interrupted_check_done:
            return
        self._cold_interrupted_check_done = True
        if self._pending_interrupted_turns:
            return
        is_cursor = getattr(transport, "adapter_id", None) == "cursor-native"
        verified = bool(getattr(transport, "_conversation_id_verified", True))
        if verified:
            if not is_cursor:
                return
            read_count = getattr(transport, "_read_committed_turn_count", None)
            if not callable(read_count) or read_count() > 0:
                return
        try:
            events = await asyncio.to_thread(lambda: list(self._store.iter_events()))
            # Exclude the current just-published turn_started event.
            active_id = self._active_turn_id
            prior_events = [ev for ev in events if ev.turn_id != active_id]
            recovered = extract_unpersisted_cancelled_turns_from_events(prior_events)
            if recovered:
                for item in recovered:
                    if not item.images and item.attachment_ids:
                        for att_id in item.attachment_ids:
                            try:
                                raw_bytes, _mime = await self.attachment_store.read(att_id)
                                item.images.append(raw_bytes)
                            except Exception:
                                pass
                self._pending_interrupted_turns = recovered
        except Exception:
            logger.debug("cold interrupted turn recovery skipped", exc_info=True)

    def _prepare_provider_input_with_interrupted_context(
        self,
        transport: ProviderSession,
        text: str,
        images: List[bytes],
        *,
        turn_id: Optional[str] = None,
        turn_metadata: Optional[Dict[str, Any]] = None,
    ) -> tuple[str, List[bytes], List[InterruptedTurnContext]]:
        if not self._pending_interrupted_turns:
            return text, images, []
        if is_background_turn_metadata(turn_id, turn_metadata):
            return text, images, []
        effective_turns = [
            item
            for item in self._pending_interrupted_turns
            if item.has_content() and not item.is_subsumed_by(text)
        ][-_MAX_INTERRUPTED_TURNS:]
        if not effective_turns:
            return text, images, []
        provider_text = format_interrupted_turn_context(effective_turns, text)
        carried_images: List[bytes] = []
        if getattr(transport, "supports_images", True):
            for item in effective_turns:
                if item.images:
                    carried_images.extend(item.images)
        provider_images = [*carried_images, *images] if carried_images else images
        return provider_text, provider_images, effective_turns

    @staticmethod
    def _answer_covers_card(
        answers: List[Dict[str, Any]],
        card: _PendingApproval,
    ) -> bool:
        answered_ids = {
            answer["questionId"]
            for answer in answers
            if isinstance(answer, dict)
            and isinstance(answer.get("questionId"), str)
            and isinstance(answer.get("selected"), list)
        }
        return bool(card.question_ids) and card.question_ids <= answered_ids
