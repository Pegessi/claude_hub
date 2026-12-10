"""Row-scoped durable commits for the Chat inbox document.

A whole-inbox commit used to serialize every envelope, re-parse the JSON and
diff the complete row table, which cost hundreds of milliseconds of event-loop
time per state touch. The inbox knows exactly which envelopes it changed, so it
commits those rows instead. Shared containers (questions, callback replay state,
tab conversation pins) stay small enough to rewrite whole.

Fail-closed semantics are unchanged: one ``BEGIN IMMEDIATE`` transaction either
commits the whole intent or leaves the previous document intact, and a failed
commit reopens no acknowledgement path.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Iterable

from .local_storage import (
    DocumentNotSliceable,
    has_stored_document,
    read_document,
    write_document,
    write_document_slice,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .chat_message_inbox import ChatMessageInbox

logger = logging.getLogger(__name__)


def commit(inbox: ChatMessageInbox, dirty: Iterable[str] | None) -> None:
    """Commit the inbox; ``dirty`` names the envelopes this caller changed."""
    payload = inbox._small_fields()
    try:
        if dirty is None:
            payload["messages"] = _message_dumps(inbox)
            write_document(inbox.path, payload)
        else:
            _commit_dirty(inbox, payload, dirty)
    except DocumentNotSliceable:
        # A shape a row write cannot express (imported layout, removed
        # envelope, unacknowledged tail) needs the full partition.
        payload["messages"] = _message_dumps(inbox)
        try:
            write_document(inbox.path, payload)
        except BaseException:
            fail_closed(inbox)
            raise
    except BaseException:
        fail_closed(inbox)
        raise
    inbox._pending.clear()
    inbox._shared_dirty = False
    inbox._persisted_messages = len(inbox.messages)


def _message_dumps(inbox: ChatMessageInbox) -> list[dict[str, Any]]:
    """Serialized envelopes, built only by the authoritative whole-inbox write."""
    return [message.model_dump(mode="json") for message in inbox.messages.values()]


def _commit_dirty(inbox: ChatMessageInbox, payload: dict[str, Any], dirty: Iterable[str]) -> None:
    count = len(inbox.messages)
    if count < inbox._persisted_messages:
        # Removing an envelope renumbers every later row, which only a full
        # partition can express.
        raise DocumentNotSliceable("Chat envelopes were removed; full partition required")
    changed = set(dirty) | inbox._pending
    rows: dict[str, Any] = {}
    appended: list[Any] = []
    tail: list[int] = []
    if changed:
        indices = {message_id: index for index, message_id in enumerate(inbox.messages)}
        for message_id in sorted(changed, key=lambda key: indices.get(key, -1)):
            item = inbox.messages.get(message_id)
            index = indices.get(message_id)
            if item is None or index is None:
                raise DocumentNotSliceable(f"unknown Chat envelope {message_id}")
            dumped = item.model_dump(mode="json")
            if index < inbox._persisted_messages:
                rows[str(index)] = dumped
            else:
                appended.append(dumped)
                tail.append(index)
    if tail != list(range(inbox._persisted_messages, count)):
        # An envelope joined the inbox without being named here (or the tail is
        # not contiguous): the row write would silently drop it.
        raise DocumentNotSliceable("unwritten Chat envelopes remain after the dirty tail")
    write_document_slice(
        inbox.path,
        replace=payload,
        items={"messages": rows} if rows else None,
        append={"messages": appended} if appended else None,
        expected_lengths={"messages": inbox._persisted_messages} if appended else None,
    )


def fail_closed(inbox: ChatMessageInbox) -> None:
    """A failed commit may leave the outcome uncertain: never ack or retry from it."""
    inbox._closing = True
    inbox._pending.clear()
    try:
        committed = has_stored_document(inbox.path)
    except Exception:
        # The store cannot even be inspected: stay closed and keep the last
        # known projection rather than pretending the inbox is empty.
        logger.exception("Chat inbox could not inspect committed state")
        return
    if committed:
        try:
            inbox._restore(read_document(inbox.path))
        except Exception:
            logger.exception("Chat inbox could not reload committed state")
            return
        inbox._persisted_messages = len(inbox.messages)
        return
    # Nothing was ever committed under this name: the durable projection is
    # empty, so memory must not keep an envelope the store rejected.
    inbox.messages, inbox.questions = {}, {}
    inbox.callback_receipts, inbox.callback_nonces = {}, {}
    inbox.conversations, inbox.epochs = {}, {}
    inbox._persisted_messages = 0
