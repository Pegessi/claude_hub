"""Input responsibilities for structured streams."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ....models import AgentStreamEventType
from ..base import NativeInputNotSubmittedError, NormalizeContext
from ..native import ProviderSession
from ..providers.spec import ApprovalChannel, Surface, get_spec
from ..redaction import redact_event
from ..transcript_fork import hash_provider_text
from .session_state import SessionState
from .values import StructuredSourceUnavailable, _PendingApproval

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
            if transport.turn_in_flight:
                active_meta = self._active_turn_metadata or {}
                active_origin = active_meta.get("origin")
                active_id = self._active_turn_id or ""
                is_bg_active = bool(active_meta.get("yields_to_user")) or (
                    active_origin not in {"web", "feishu", "hub_message"}
                    and (
                        active_origin in {"scheduled_task", "event_wake", "wake", "tidy", "patrol"}
                        or (active_origin is None and active_id.startswith("scheduled-"))
                    )
                )
                incoming_origin = (turn_metadata or {}).get("origin")
                if delivery == "steer" or (is_bg_active and incoming_origin == "feishu"):
                    # Providers with supports_active_steering (Codex turn/steer,
                    # Claude persistent stream-json stdin) steer the active turn
                    # in place when possible, smoothly falling back to
                    # cancel_active_turn + send_message if unavailable/rejected.
                    can_native_steer = (
                        delivery == "steer"
                        and not is_bg_active
                        and bool(getattr(transport, "supports_active_steering", False))
                        and callable(getattr(transport, "steer_active_turn", None))
                    )
                    if can_native_steer:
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
                        await self._cancel_active_turn_locked(transport, await_teardown=True)
                else:
                    raise RuntimeError(
                        "a turn is already in flight; wait for it to complete before "
                        "sending another message"
                    )

            # 2. Session existence check.
            session = self._session_getter()
            if session is None:
                self._steer_in_progress = False
                raise RuntimeError("session no longer exists")
            try:
                if before_send is not None:
                    await before_send()
                # 3. Preview count validation. When the frontend supplies previews,
                #    there must be exactly one per image. When previews is None,
                #    originals are sent but NOT cached (placeholder metadata only).
                if previews is not None and len(previews) != len(images):
                    raise ValueError(
                        f"preview count ({len(previews)}) must match image count ({len(images)})"
                    )
            except BaseException:
                self._steer_in_progress = False
                raise

            # 4. Persist the uploaded display images.
            attachment_metas: List[Dict[str, Any]] = []
            saved_ids: List[str] = []
            try:
                if reuse_attachments is not None:
                    # Edit-resend: the leading ``len(reuse_attachments)`` images
                    # re-reference the original turn's existing attachment ids
                    # (their preview slots are ignored: the bytes were passed
                    # in as ``images`` because the provider needs them).
                    # ``saved_ids`` stays empty for those, so a later failure
                    # never deletes an already-existing preview.
                    #
                    # Images beyond that prefix are NEW images the user added to
                    # the edited turn. They are persisted from their own
                    # ``previews`` slot exactly like the normal branch and their
                    # ids join ``saved_ids`` so the existing cleanup covers them.
                    reused_count = len(reuse_attachments)
                    attachment_metas = [dict(m) for m in reuse_attachments if isinstance(m, dict)]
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
                    # No previews supplied: emit non-renderable placeholder
                    # metadata so the turn is visible but no original bytes
                    # are persisted. The frontend renders a "no preview"
                    # placeholder for entries without an id.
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
            except Exception:
                self._steer_in_progress = False
                # Partial save failure: delete any previews already persisted
                # in this turn so we don't leak unreferenced cache entries.
                for att_id in saved_ids:
                    try:
                        await self.attachment_store._delete_by_id(att_id)
                    except Exception:
                        logger.exception("failed to clean up preview %s after partial save", att_id)
                raise

            # 5. Authoritative turn start: publish the user's message before
            #    the provider does anything. This guarantees the turn exists in
            #    the store and is fanned out to subscribers.
            superseded_turn_id: Optional[str] = None
            superseded_epoch = self._run_epoch
            if use_active_steering and self._active_turn_id is not None:
                # Close the superseded Hub turn edge in the durable timeline
                # without interrupting the provider's running tool/turn context.
                superseded_turn_id = self._active_turn_id
                try:
                    superseded_completed = await self._publish_turn_completion(
                        turn_id=superseded_turn_id,
                        run_epoch=superseded_epoch,
                        status="cancelled",
                        extra_payload={"steered": True},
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
            if use_active_steering:
                self._last_event_at = asyncio.get_running_loop().time()
                self._assistant_text = ""
                self._visible_assistant_text = ""
                self._final_assistant_text = ""
                self._final_text_after_tool = False
                self._goal_terminal_at = None
            else:
                self._reset_turn_watchdog_state()
            self._goal_protocol_turn = bool(
                turn_metadata and turn_metadata.get("protocol") == "goal-continuation-v1"
            )
            # Goal history is not permission to rewrite ordinary assistant
            # output. Only this turn's trusted continuation metadata opts in.
            self._goal_protocol_sanitizer = (
                self._deps._GoalProtocolSanitizer() if self._goal_protocol_turn else None
            )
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
            # The event carries only opaque attachment metadata (id, mime_type,
            # bytes, width, height) — never raw bytes or local paths.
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
            # The persisted ``summary`` is redacted (secret-masked and bounded
            # at MAX_CHAT_TEXT_CHARS), so it cannot identify the provider-bound
            # text that edit-resend must match. Record a digest of the provider text
            # (never the text itself) plus whether the stored copy is a partial
            # view, so the composer can warn that its prefill is incomplete.
            # Both keys are additive and keep any caller-supplied metadata.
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
            except Exception:
                logger.exception(
                    "agent_stream store append failed for turn_started session %s",
                    self.session_id,
                )
                # If we cannot persist the authoritative turn_started, the turn
                # has no identity. Delete all previews saved in this turn so we
                # don't leak unreferenced cache entries, then fail.
                for att_id in saved_ids:
                    try:
                        await self.attachment_store._delete_by_id(att_id)
                    except Exception:
                        logger.exception(
                            "failed to clean up preview %s after publish failure",
                            att_id,
                        )
                self._steer_in_progress = False
                self._active_turn_id = None
                self._active_turn_metadata = None
                self._active_turn_summary = ""
                raise
            self._native_terminal_status = None

            # 6. Deliver to the provider. Previews are retained from here on:
            #    the user turn is durably recorded and must remain renderable
            #    even if the provider rejects the input.  Once the durable
            #    turn_started exists, this tailer owns submission to the
            #    provider: a client disconnect must not cancel a partially
            #    written provider request, skip Dot adoption/ack, or turn an
            #    accepted/uncertain delivery into a local rejection.  Shield
            #    only provider submission in a child task; the parent task owns
            #    failure publication and observers so workspace mutation locks
            #    remain re-entrant for managed Chat callers.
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
                        return
                    # Native active steering was unsupported or rejected at
                    # runtime: smoothly fall back to interrupting the provider
                    # turn, clearing any tool/approval/adapter state carried
                    # over from the interrupted turn, and submitting as a new
                    # provider turn.
                    self._steer_in_progress = True
                    await transport.cancel_active_turn()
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
                if not uses_provider_prepare:
                    mark_before_delivery()
                if delivery_guard is None and not uses_provider_prepare:
                    await transport.send_message(text, images)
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
                            await transport.send_message(text, images)
                        finally:
                            if getattr(transport, "adapter_id", None) == "cursor-native":
                                setattr(transport, "_cursor_unsubmitted_turn_id", None)

            async def _run_submit_to_provider() -> None:
                try:
                    await submit_to_provider()
                finally:
                    self._steer_in_progress = False

            submit_task = asyncio.create_task(
                _run_submit_to_provider(),
                name=f"agent-stream-submit-{self.session_id[:8]}",
            )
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
                err_event = ctx.event(
                    AgentStreamEventType.ERROR,
                    {"message": "failed to deliver turn to provider"},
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
                }
                if getattr(transport, "_delivery_uncertain", False) or getattr(
                    transport, "_needs_abort", False
                ):
                    completed_payload["delivery_uncertain"] = True
                    quarantined_id = getattr(transport, "_quarantined_turn_id", None)
                    if isinstance(quarantined_id, str) and quarantined_id:
                        completed_payload["quarantined_turn_id"] = quarantined_id
                completed = ctx.event(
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
                raise submit_exception
            # Provider submission reached its known accepted boundary. A
            # provider-owned uncertain response raises above while retaining
            # this durable turn for completion or explicit Stop.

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
