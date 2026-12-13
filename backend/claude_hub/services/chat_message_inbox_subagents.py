"""Sub-agent result coalescing, splitting, and retirement mixin for ChatMessageInbox.

Keeping sub-agent batching and overflow splitting in a dedicated mixin preserves
a single owner for sub-agent envelope lifecycle while keeping the core inbox
coordinator comfortably inside the repository's file-size ceiling.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from typing import TYPE_CHECKING, Any, Iterable

from ..models.chat_message import (
    ChatMessageCreate,
    ChatMessageEnvelope,
    ChatMessageReceipt,
    ChatMessageState,
    utc_now,
)
from .chat_message_inbox_actions import InboxError

if TYPE_CHECKING:
    from .chat_message_inbox import InboxTarget


class ChatInboxSubagentsMixin:
    """Sub-agent result enqueue/coalesce/split/retire surface, mixed into ``ChatMessageInbox``."""

    if TYPE_CHECKING:
        _lock: asyncio.Lock
        _closing: bool
        _runner: asyncio.Task[None] | None
        _coalesce_handles: dict[str, asyncio.TimerHandle]
        messages: dict[str, ChatMessageEnvelope]
        max_pending: int
        max_bytes: int
        subagent_coalesce_seconds: float

        def _target(self, tab_id: str) -> InboxTarget: ...

        def _save(self, *, dirty: Iterable[str] = ()) -> None: ...

        def _change(
            self, message_id: str, state: ChatMessageState, reason: str | None = None
        ) -> None: ...

        def _notify_terminal(self, item: ChatMessageEnvelope) -> None: ...

        def wake(self) -> None: ...

    async def enqueue_subagent_result(
        self,
        tab_id: str,
        *,
        subagent_id: str,
        subagent_name: str,
        turn_id: str,
        source_tab_id: str | None,
        call_id: str,
        message: str,
        label: str,
        status: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        summary: str | None = None,
    ) -> ChatMessageReceipt:
        actor = f"Sub-agent: {subagent_name}"
        payload = ChatMessageCreate(message=message, call_id=call_id, source_tab_id=source_tab_id)
        entry: dict[str, Any] = {
            "subagent_id": subagent_id,
            "subagent_name": subagent_name,
            "subagent_turn_id": turn_id,
            "source_tab_id": source_tab_id,
            "call_id": call_id,
            "label": label,
            "message": message,
        }
        for key, value in (
            ("status", status),
            ("provider", provider),
            ("model", model),
            ("summary", summary),
        ):
            if isinstance(value, str) and value:
                entry[key] = value
        turn_metadata: dict[str, Any] = {
            "origin": "hub_message",
            "hub_message": {
                "actor": actor,
                "source_tab_id": source_tab_id,
                "subagent_id": subagent_id,
                "subagent_turn_id": turn_id,
                # Even a single result carries the structured list so the
                # timeline can render one fused card instead of parsing the
                # provider prompt.
                "subagent_results": [dict(entry)],
            },
        }
        async with self._lock:
            if self._closing:
                raise InboxError(503, "Chat inbox unavailable or shutting down")
            target = self._target(tab_id)
            fingerprint_payload = payload.model_dump_json() + json.dumps(
                ["subagent_result", actor, label, subagent_id, turn_id], sort_keys=True
            )
            fingerprint = hashlib.sha256(fingerprint_payload.encode()).hexdigest()
            entry["fingerprint"] = fingerprint
            for item in self.messages.values():
                if (item.principal, item.tab_id, item.incarnation) != (
                    "subagent",
                    tab_id,
                    target.incarnation,
                ):
                    continue
                if item.call_id == call_id:
                    if item.fingerprint != fingerprint:
                        raise InboxError(409, "call_id already identifies a different message")
                    if item.expired:
                        raise InboxError(410, "Receipt expired; old call_id cannot be replayed")
                    return item.receipt()
                hub_meta = (item.turn_metadata or {}).get("hub_message") or {}
                for prev in hub_meta.get("subagent_results") or []:
                    if prev.get("call_id") == call_id:
                        if prev.get("fingerprint") != fingerprint:
                            raise InboxError(409, "call_id already identifies a different message")
                        if item.expired:
                            raise InboxError(410, "Receipt expired; old call_id cannot be replayed")
                        return item.receipt()
            if target.waiting_reason == "archived":
                raise InboxError(409, "Restore this archived Chat before sending")
            pending = [m for m in self.messages.values() if m.tab_id == tab_id and m.blocks_queue]
            existing = next(
                (
                    m
                    for m in sorted(self.messages.values(), key=lambda m: m.sequence, reverse=True)
                    if m.tab_id == tab_id
                    and m.kind == "subagent_result"
                    and m.incarnation == target.incarnation
                    and m.state in {"queued", "waiting"}
                    and not m.submission_started
                ),
                None,
            )
            if (
                len(pending) >= self.max_pending
                or sum(len(m.message.encode()) for m in pending) + len(payload.message.encode())
                > self.max_bytes
            ):
                raise InboxError(429, "Chat inbox backlog limit reached")
            if existing is not None:
                from .subagent_parent_notify import (
                    can_coalesce_subagent_entries,
                    merge_subagent_envelope_entries,
                )

                results, changed = merge_subagent_envelope_entries(
                    self._subagent_entries(existing), [entry]
                )
                if not changed:
                    return existing.receipt()
                if can_coalesce_subagent_entries(results):
                    self._apply_subagent_entries(existing, results, check_backlog=True)
                    self._save(dirty=(existing.message_id,))
                    self._schedule_subagent_wake(tab_id, results)
                    return existing.receipt()
            message_id, now = str(uuid.uuid4()), utc_now()
            turn_metadata["hub_message"]["message_id"] = message_id
            item = ChatMessageEnvelope(
                kind="subagent_result",
                label=label,
                turn_metadata=turn_metadata,
                message_id=message_id,
                call_id=payload.call_id,
                tab_id=tab_id,
                turn_id=f"hub-message-{message_id}",
                state="queued",
                created_at=now,
                updated_at=now,
                status_url=f"/api/workspaces/tabs/{tab_id}/messages/{message_id}",
                principal="subagent",
                actor=actor,
                principal_email=None,
                incarnation=target.incarnation,
                fingerprint=fingerprint,
                message=payload.message,
                source_tab_id=payload.source_tab_id,
                sequence=max((m.sequence for m in self.messages.values()), default=0) + 1,
            )
            self.messages[message_id] = item
            self._save(dirty=(message_id,))
            self._schedule_subagent_wake(tab_id, [entry])
            return item.receipt()

    @staticmethod
    def _subagent_entries(item: ChatMessageEnvelope) -> list[dict[str, Any]]:
        from .subagent_parent_notify import extract_subagent_envelope_entries

        return extract_subagent_envelope_entries(item)

    def _apply_subagent_entries(
        self,
        item: ChatMessageEnvelope,
        results: list[dict[str, Any]],
        *,
        update_call_id: bool = False,
        check_backlog: bool = False,
    ) -> None:
        from .subagent_parent_notify import build_subagent_envelope_update

        combined_message, combined_label, actor, turn_metadata = build_subagent_envelope_update(
            item, results
        )
        if check_backlog:
            pending_other_bytes = sum(
                len(m.message.encode())
                for m in self.messages.values()
                if m.tab_id == item.tab_id and m.blocks_queue and m.message_id != item.message_id
            )
            if pending_other_bytes + len(combined_message.encode()) > self.max_bytes:
                raise InboxError(429, "Chat inbox backlog limit reached")
        item.turn_metadata = turn_metadata
        item.message, item.label, item.actor = combined_message, combined_label, actor
        if update_call_id:
            last = results[-1]
            item.call_id = str(last.get("call_id") or item.call_id)
            item.fingerprint = str(last.get("fingerprint") or item.fingerprint)
        item.updated_at = utc_now()

    def _cancel_coalesce(self, tab_id: str) -> None:
        handle = self._coalesce_handles.pop(tab_id, None)
        if handle is not None:
            handle.cancel()

    def _schedule_subagent_wake(self, tab_id: str, entries: list[dict[str, Any]]) -> None:
        if self._closing:
            return
        if self._runner is None or self.subagent_coalesce_seconds <= 0:
            self._cancel_coalesce(tab_id)
            self.wake()
            return
        from .subagent_parent_notify import has_other_active_subagents

        delivered_ids = {
            str(e.get("subagent_id")) for e in entries if isinstance(e.get("subagent_id"), str)
        }
        if not has_other_active_subagents(tab_id, exclude_subagent_ids=delivered_ids):
            self._cancel_coalesce(tab_id)
            self.wake()
            return
        if tab_id in self._coalesce_handles:
            return

        def flush() -> None:
            self._coalesce_handles.pop(tab_id, None)
            self.wake()

        self._coalesce_handles[tab_id] = asyncio.get_running_loop().call_later(
            self.subagent_coalesce_seconds, flush
        )

    def _only_coalescing_subagent_head(self, tab_id: str) -> bool:
        active = sorted(
            (m for m in self.messages.values() if m.tab_id == tab_id and m.blocks_queue),
            key=lambda m: m.sequence,
        )
        return bool(active) and active[0].kind == "subagent_result" and active[0].state == "queued"

    def _split_subagent_envelope_locked(
        self, item: ChatMessageEnvelope, included_indices: list[int]
    ) -> ChatMessageEnvelope | None:
        entries = self._subagent_entries(item)
        inc_set = {i for i in included_indices if 0 <= i < len(entries)}
        if not inc_set or len(inc_set) >= len(entries):
            return None
        from .subagent_parent_notify import (
            build_overflow_subagent_envelope,
            repoint_subagent_notification,
        )

        kept = [entries[i] for i in sorted(inc_set)]
        deferred = [e for i, e in enumerate(entries) if i not in inc_set]
        next_seq = max((m.sequence for m in self.messages.values()), default=0) + 1
        snap = item.model_copy(deep=True)
        self._apply_subagent_entries(item, kept, update_call_id=True)
        overflow = build_overflow_subagent_envelope(item, deferred, sequence=next_seq)
        self.messages[overflow.message_id] = overflow
        try:
            self._save(dirty=(item.message_id, overflow.message_id))
        except BaseException:
            self.messages[item.message_id] = snap
            self.messages.pop(overflow.message_id, None)
            raise
        deferred_keys = [
            (str(e.get("subagent_id") or ""), str(e.get("subagent_turn_id") or ""))
            for e in deferred
            if e.get("subagent_id")
        ]
        if deferred_keys:
            repoint_subagent_notification(
                item.message_id, overflow.message_id, entries=deferred_keys
            )
        self.wake()
        return overflow

    def _split_oversized_subagent_envelope_locked(
        self, item: ChatMessageEnvelope
    ) -> ChatMessageEnvelope | None:
        if item.kind != "subagent_result" or item.submission_started:
            return None
        entries = self._subagent_entries(item)
        if len(entries) <= 1:
            return None
        from .subagent_parent_notify import (
            _WAKEUP_COALESCE_BUDGET_BYTES,
            format_coalesced_subagent_wakeup_bounded,
        )

        _, _, included = format_coalesced_subagent_wakeup_bounded(
            entries, max_bytes=_WAKEUP_COALESCE_BUDGET_BYTES
        )
        return self._split_subagent_envelope_locked(item, included)

    async def split_unincluded_subagent_entries(
        self, message_id: str, included_indices: list[int]
    ) -> dict[str, Any] | None:
        async with self._lock:
            if self._closing:
                return None
            live = self.messages.get(message_id)
            if live is None or live.kind != "subagent_result" or live.submission_started:
                return None
            if self._split_subagent_envelope_locked(live, included_indices) is None:
                return None
            return dict(live.turn_metadata or {})

    def _coalesce_ready_subagent_envelopes_locked(self, pending: list[ChatMessageEnvelope]) -> None:
        item = pending[0]
        if item.kind != "subagent_result" or item.submission_started or len(pending) < 2:
            return
        from .subagent_parent_notify import (
            can_coalesce_subagent_entries,
            merge_subagent_envelope_entries,
            repoint_subagent_notification,
        )

        merged = self._subagent_entries(item)
        absorbed: list[ChatMessageEnvelope] = []
        for other in pending[1:]:
            if (
                other.kind != "subagent_result"
                or other.state not in {"queued", "waiting"}
                or other.submission_started
                or other.incarnation != item.incarnation
            ):
                break
            candidate, _ = merge_subagent_envelope_entries(merged, self._subagent_entries(other))
            if not can_coalesce_subagent_entries(candidate):
                break
            merged = candidate
            absorbed.append(other)
        if not absorbed:
            return
        snaps = [(item.message_id, item.model_copy(deep=True))] + [
            (o.message_id, o.model_copy(deep=True)) for o in absorbed
        ]
        now = utc_now()
        self._apply_subagent_entries(item, merged)
        for other in absorbed:
            other.call_id = f"coalesced:{item.message_id}:{other.message_id}"
            other.turn_metadata = {}
            other.state, other.updated_at = "cancelled", now
            other.waiting_reason = other.error = None
            other.queue_released = False
        try:
            self._save(dirty=(item.message_id, *(o.message_id for o in absorbed)))
        except BaseException:
            for mid, snap in snaps:
                self.messages[mid] = snap
            raise
        for other in absorbed:
            repoint_subagent_notification(other.message_id, item.message_id)
            self._notify_terminal(other)

    async def retire_subagent_result(
        self,
        tab_id: str,
        *,
        message_id: str | None = None,
        subagent_id: str,
        turn_id: str,
    ) -> bool:
        """Retire an unsent auto-notified subagent result when collected directly by the caller."""
        async with self._lock:
            if self._closing:
                return False
            candidates = (
                [self.messages[message_id]]
                if message_id and message_id in self.messages
                else [
                    m
                    for m in self.messages.values()
                    if m.tab_id == tab_id and m.kind == "subagent_result"
                ]
            )
            for item in candidates:
                if (
                    item.tab_id != tab_id
                    or item.kind != "subagent_result"
                    or item.state not in {"queued", "waiting"}
                    or item.submission_started
                ):
                    continue
                hub_meta = dict((item.turn_metadata or {}).get("hub_message") or {})
                results = list(hub_meta.get("subagent_results") or [])
                if not results:
                    if (
                        hub_meta.get("subagent_id") == subagent_id
                        and hub_meta.get("subagent_turn_id") == turn_id
                    ):
                        if item.call_id.startswith("subagent-result-manual:"):
                            return False
                        self._change(item.message_id, "cancelled")
                        self.wake()
                        return True
                    continue
                kept = []
                removed = False
                for entry in results:
                    if (
                        entry.get("subagent_id") == subagent_id
                        and entry.get("subagent_turn_id") == turn_id
                    ):
                        if str(entry.get("call_id") or "").startswith("subagent-result-manual:"):
                            return False
                        removed = True
                    else:
                        kept.append(entry)
                if not removed:
                    continue
                if not kept:
                    self._change(item.message_id, "cancelled")
                    self.wake()
                    return True
                self._apply_subagent_entries(item, kept, update_call_id=True)
                self._save(dirty=(item.message_id,))
                self.wake()
                return True
            return False

    async def complete_steered_subagent_results(
        self,
        tab_id: str,
        absorbed_targets: list[tuple[str, str | None, str | None]],
    ) -> list[tuple[str, str, str]]:
        """Settle subagent_result entries absorbed into a user steer turn."""
        partially_absorbed: list[tuple[str, str, str]] = []
        by_msg: dict[str, set[tuple[str | None, str | None]]] = {}
        for msg_id, sub_id, turn_id in absorbed_targets:
            by_msg.setdefault(msg_id, set()).add((sub_id, turn_id))
        async with self._lock:
            if self._closing:
                return partially_absorbed
            for message_id, pair_set in by_msg.items():
                item = self.messages.get(message_id)
                if (
                    item is None
                    or item.tab_id != tab_id
                    or item.kind != "subagent_result"
                    or item.state == "completed"
                ):
                    continue
                results = self._subagent_entries(item)
                match_all = (None, None) in pair_set
                kept: list[dict[str, Any]] = []
                removed: list[tuple[str, str, str]] = []
                for entry in results:
                    esub = entry.get("subagent_id")
                    eturn = entry.get("subagent_turn_id")
                    key = (
                        str(esub) if isinstance(esub, str) and esub else None,
                        str(eturn) if isinstance(eturn, str) and eturn else None,
                    )
                    if match_all or key in pair_set:
                        if key[0] and key[1]:
                            removed.append((message_id, key[0], key[1]))
                    else:
                        kept.append(entry)
                if not kept:
                    item.submission_started = True
                    self._change(message_id, "completed")
                    continue
                if not removed:
                    continue
                self._apply_subagent_entries(item, kept, update_call_id=True)
                self._save(dirty=(message_id,))
                self.wake()
                partially_absorbed.extend(removed)
        return partially_absorbed
