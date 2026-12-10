"""Authoritative delivery evidence for durable Chat inbox receipts.

The inbox records intent, not provider execution. Every state decision that
cannot be answered from the receipt itself is answered here from the durable
native timeline. Both front doors (direct posts and timer-owned intents) read
the same evidence so a receipt can never be resolved by one path and left
ambiguous by the other.

``delivery_rejected`` is the runtime's synthetic tombstone for a submission the
hub failed to hand over: it publishes a start/completion pair even though the
transport never confirmed a provider turn. ``delivery_uncertain`` is attached
when the transport already observed a provider-owned turn before the response
failed. That split is necessary but not sufficient: on MASO the rejection
precedes the HTTP POST, while the stdin-based providers can fail after the
prompt was written, so a bare rejection proves a failed submit, never that the
provider saw nothing. Reading the tombstone as "started" (the old behaviour)
left a receipt blocking its tab forever; reading it as "absent" or replaying it
would risk delivering twice. The inbox therefore only ever releases the queue
fence from this evidence and leaves resending to an explicit user action.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

__all__ = [
    "InboxEvidence",
    "TabTurnActivity",
    "inspect_chat_delivery",
    "inspect_tab_turn_activity",
]


@dataclass(frozen=True)
class InboxEvidence:
    state: Literal["absent", "started", "completed", "failed", "cancelled", "live", "rejected"]
    # Highest durable stream sequence observed for this turn. Reconciliation uses
    # monotonic sequence order, never wall-clock order, to prove a later turn ran.
    last_sequence: int = -1
    # Only meaningful for a receipt whose own turn has no terminal edge: the
    # durable timeline holds no unfinished turn and a different, newer turn ran
    # to a terminal state after this receipt last changed. Together they prove
    # the provider moved on without adopting this intent.
    provider_idle: bool = False
    newer_turn: bool = False


@dataclass(frozen=True)
class TabTurnActivity:
    """Bounded observation of one tab's newest native turn lifecycle."""

    idle: bool
    newer_turn: bool


async def inspect_chat_delivery(
    tab_id: str, turn_id: str, *, legacy_errors_terminal: bool = False
) -> InboxEvidence:
    """Read durable native evidence without creating a runtime (both front doors)."""
    from ..models import AgentStreamEventType
    from .agent_stream.store import AgentStreamStore, _complete_io

    store = AgentStreamStore("terminal-tabs", f"terminal-tab-{tab_id}")
    events = await _complete_io(store._read_rows, -1, None, turn_id)
    started = False
    rejected = False
    last_sequence = -1
    for event in events:
        if event.turn_id != turn_id:
            continue
        last_sequence = max(last_sequence, int(event.stream_sequence))
        if event.type == AgentStreamEventType.TURN_STARTED:
            started = True
            # A later attempt for the same turn id outranks an older tombstone.
            rejected = False
        elif event.type == AgentStreamEventType.TURN_COMPLETED:
            if event.payload.get("delivery_rejected"):
                if event.payload.get("delivery_uncertain") is True:
                    # The provider may own a turn whose response was lost: the
                    # synthetic rejection is never absence evidence here.
                    started = True
                    rejected = False
                else:
                    # No prompt was written to the provider. Keep scanning so a
                    # later real terminal edge still wins over this tombstone.
                    rejected = True
                continue
            status = event.payload.get("status")
            steered = bool(event.payload.get("steered"))
            return InboxEvidence(
                (
                    "completed"
                    if status in {"completed", "success", "ok"} or steered
                    else ("cancelled" if status in {"cancelled", "canceled"} else "failed")
                ),
                last_sequence=last_sequence,
            )
        elif legacy_errors_terminal and event.type == AgentStreamEventType.ERROR:
            return InboxEvidence("failed", last_sequence=last_sequence)
    if rejected:
        return InboxEvidence("rejected", last_sequence=last_sequence)
    return InboxEvidence("started" if started else "absent", last_sequence=last_sequence)


async def inspect_tab_turn_activity(
    tab_id: str, *, turn_id: str, after_sequence: int
) -> TabTurnActivity:
    """Observe whether a *different*, newer real turn already finished.

    Ordering is taken from the durable stream sequence, not wall-clock time, so
    a rejection tombstone written in the same millisecond, a clock adjustment or
    a late duplicate can never be mistaken for a later turn. Synthetic
    rejections (`delivery_rejected`), quarantined deliveries
    (`delivery_uncertain`) and steered boundaries are not real turns and never
    count as proof.
    """
    from .agent_stream.store import AgentStreamStore

    store = AgentStreamStore("terminal-tabs", f"terminal-tab-{tab_id}")
    unfinished = await store.latest_unfinished_turn()
    last_completed = await store.last_turn_completed()
    idle = unfinished is None
    real = False
    if last_completed is not None:
        payload = last_completed.payload
        real = (
            payload.get("delivery_rejected") is not True
            and payload.get("delivery_uncertain") is not True
            and payload.get("steered") is not True
        )
    # Without a sequence for our own turn, every historical completion would
    # look "newer"; a receipt with no durable edge must wait for the bounded
    # window instead of borrowing an unrelated turn as proof.
    newer = bool(
        idle
        and real
        and after_sequence >= 0
        and last_completed is not None
        and last_completed.turn_id != turn_id
        and int(last_completed.stream_sequence) > after_sequence
    )
    return TabTurnActivity(idle=idle, newer_turn=newer)
