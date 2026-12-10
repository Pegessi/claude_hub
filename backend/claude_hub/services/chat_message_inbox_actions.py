"""Public receipt mutations for the durable Chat inbox.

The inbox state machine owns evidence, ordering and persistence. This module
owns the small surface a person can invoke on one receipt: cancel something not
yet submitted, dismiss an ambiguous attempt, or explicitly retry it. Keeping it
separate leaves the coordinator inside the repository's file-size ceiling and
gives every mutation one owner.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..models.chat_message import ChatMessageReceipt, ChatMessageState

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable

    from ..models.chat_message import ChatMessageEnvelope
    from .chat_delivery_evidence import InboxEvidence
    from .chat_message_inbox import InboxTarget


class InboxError(Exception):
    def __init__(self, status: int, detail: str, *, unaccepted: bool = False) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        # True only when the transport proved that the input never reached the
        # provider, so the durable submission fence may be safely cleared.
        self.unaccepted = unaccepted


class ChatInboxActions:
    """Cancel/dismiss/retry surface, mixed into ``ChatMessageInbox``."""

    if TYPE_CHECKING:
        _lock: asyncio.Lock
        _closing: bool
        messages: dict[str, ChatMessageEnvelope]
        evidence: Callable[[ChatMessageEnvelope], Awaitable[InboxEvidence]]

        def _owned(self, tab_id: str, message_id: str, principal: str) -> ChatMessageEnvelope: ...

        def _change(
            self, message_id: str, state: ChatMessageState, reason: str | None = None
        ) -> None: ...

        def _requeue(self, item: ChatMessageEnvelope) -> None: ...

        def _target(self, tab_id: str) -> InboxTarget: ...

        def wake(self) -> None: ...

    def cancel_scheduled(self, message_id: str, *, release: bool = False) -> bool:
        """Trusted schedule policy; public cancellation remains unsent-only."""
        item = self.messages.get(message_id)
        if item is None or not item.scheduled_run_id:
            return False
        if item.state in {"queued", "waiting"} or (release and item.blocks_queue):
            self._change(message_id, "cancelled")
            self.wake()
            return True
        return False

    async def cancel(self, tab_id: str, message_id: str, principal: str) -> ChatMessageReceipt:
        async with self._lock:
            if self._closing:
                raise InboxError(503, "Chat inbox unavailable")
            item = self._owned(tab_id, message_id, principal)
            if item.state == "cancelled":
                return item.receipt()
            if item.state not in {"queued", "waiting"}:
                raise InboxError(409, "Only not-yet-submitted messages may be cancelled")
            if item.kind == "question_answer":
                raise InboxError(409, "Answer or decline the open question instead")
            self._change(message_id, "cancelled")
            self.wake()
            return item.receipt()

    async def dismiss(self, tab_id: str, message_id: str, principal: str) -> ChatMessageReceipt:
        """Acknowledge an ambiguous receipt: release it, never write to a provider."""
        item, state, turn_id = await self._proven_not_live(tab_id, message_id, principal)
        if state != "uncertain":
            raise InboxError(409, "Only an uncertain message may be dismissed")
        if item.scheduled_run_id or item.kind == "question_answer":
            raise InboxError(409, "Scheduled runs and question answers dismiss themselves")
        async with self._lock:
            live = self.messages[item.message_id]
            if (live.state, live.turn_id) != (state, turn_id):
                raise InboxError(409, "Message state changed; refresh before dismissing")
            self._change(live.message_id, "cancelled")
            self.wake()
            return live.receipt()

    async def _proven_not_live(
        self, tab_id: str, message_id: str, principal: str
    ) -> tuple[ChatMessageEnvelope, ChatMessageState, str]:
        """Read one owned receipt; refuse a finished or still-running turn.

        The observed ``(state, turn_id)`` pair is captured before the evidence
        read (which awaits outside the lock) and the caller revalidates it, so a
        concurrent reconcile can never let a stale observation act on a turn
        that has since finished, restarted or been replayed.
        """
        async with self._lock:
            item = self._owned(tab_id, message_id, principal)
            state, turn_id = item.state, item.turn_id
        if state != "uncertain":
            return item, state, turn_id
        try:
            proof = await self.evidence(item)
        except Exception:
            return item, state, turn_id
        if proof.state == "live":
            raise InboxError(409, "The provider is still running this message")
        if proof.state in {"completed", "failed", "cancelled"}:
            raise InboxError(
                409, f"The provider already finished this message ({proof.state}); refresh first"
            )
        return item, state, turn_id

    async def retry(self, tab_id: str, message_id: str, principal: str) -> ChatMessageReceipt:
        """Explicitly resend one intent the inbox stopped delivering."""
        item, state, turn_id = await self._proven_not_live(tab_id, message_id, principal)
        async with self._lock:
            if self._closing:
                raise InboxError(503, "Chat inbox unavailable")
            item = self._owned(tab_id, message_id, principal)
            if (item.state, item.turn_id) != (state, turn_id):
                raise InboxError(409, "Message state changed; refresh before retrying")
            if item.scheduled_run_id:
                raise InboxError(409, "Scheduled deliveries are retried by their schedule")
            if item.kind == "question_answer":
                raise InboxError(409, "Answer the open question card instead of retrying")
            if item.state not in {"failed", "cancelled", "uncertain"}:
                raise InboxError(409, "Only failed, cancelled or uncertain messages may be retried")
            target = self._target(tab_id)
            if target.incarnation != item.incarnation:
                raise InboxError(409, "Chat incarnation changed; send this message again")
            self._requeue(item)
            self.wake()
            return item.receipt()
