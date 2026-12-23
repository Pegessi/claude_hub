"""Feishu-only bounded dispatch queue value types."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum

from claude_hub.services.feishu_bot import (
    FeishuBotClient,
    FeishuMessageEvent,
    FeishuMessageTimeStatus,
)
from claude_hub.services.feishu_bot_pool import BotBinding, EffectiveBot

# Bot + channel/topic identity, fenced by the resolved binding and authority watermark.
DispatchChannelKey = tuple[str, str, str, str, str | None, int, int]


class TabDispatchQueueFull(RuntimeError):
    """The bounded Feishu-only queue cannot retain another message."""


class TabDispatchReadiness(str, Enum):
    """Why a claimed batch may or may not enter the Chat now.

    ``IDLE`` is the only value that lets the batch dispatch. ``INTERACTION`` is a
    Chat whose provider question no Feishu turn may replace, so waiting cannot
    help. ``TIMEOUT`` means another turn owned the Chat for the whole allowance.
    """

    IDLE = "idle"
    INTERACTION = "interaction"
    TIMEOUT = "timeout"


@dataclass
class TabDispatchItem:
    bot_id: str
    event: FeishuMessageEvent
    effective: EffectiveBot
    binding: BotBinding
    client: FeishuBotClient
    arrived_at: float
    start: asyncio.Future[None]
    outcome: asyncio.Future[str]
    reaction_dispatch_started: asyncio.Event = field(default_factory=asyncio.Event)
    reaction_finished: asyncio.Event = field(default_factory=asyncio.Event)
    reaction_task: asyncio.Task[None] | None = None
    queued_reaction_id: str | None = None
    processing_reaction_id: str | None = None
    dispatch_started: bool = False
    native_bridge_started: bool = False
    native_handoff_pending: bool = False
    native_handoff_done: asyncio.Event = field(default_factory=asyncio.Event)
    admission_time_rejection: FeishuMessageTimeStatus | None = None
    cancelled: bool = False
    # Told this batch waits behind another Chat turn; never repeated per batch.
    queue_notice_sent: bool = False
    # Stopped by a newer message (Dot Chat): answered together with it, no reply.
    superseded: bool = False
    # The stop asked for by that newer message; its result says whether it took.
    stop_task: asyncio.Task[bool] | None = None

    @property
    def channel_key(self) -> DispatchChannelKey:
        # Interruption deliberately excludes the sender: another person in the
        # same topic may supersede an answer, but must never coalesce with it.
        # Pairing, generation, and transport_revision fences keep stale work out
        # of a rebound or credential-rotated channel, while administrative CAS
        # revisions do not split an active channel.
        # Legacy group fallback returns a DM binding: only the event identifies
        # the actual room, so two groups must not share that binding's chat ID.
        return (
            self.bot_id,
            self.binding.pairing_id,
            self.event.chat_type,
            self.event.chat_id,
            self.event.thread_id,
            self.effective.generation,
            self.effective.transport_revision,
        )


#: Identity of one sender inside one channel: what a follow-up is compared against.
DispatchContextKey = tuple[str, str, str, "str | None", str, int, int]


@dataclass
class TabDispatchQueue:
    pending: list[TabDispatchItem]
    active: list[TabDispatchItem]
    processor: TabDispatchItem | None
    changed: asyncio.Event
    dispatched_contexts: OrderedDict[DispatchContextKey, None] = field(default_factory=OrderedDict)
    # A stopped batch's text belongs to its channel, not whichever channel is
    # next in the FIFO. Multiple channels can have a stopped answer to resume.
    active_text: str = ""
    active_sources: list[dict[str, str | None]] = field(default_factory=list)
    interrupted_sources: dict[DispatchChannelKey, list[dict[str, str | None]]] = field(
        default_factory=dict
    )
    interrupted_text: OrderedDict[DispatchChannelKey, str] = field(default_factory=OrderedDict)

    def clear_interrupted(self, channel: DispatchChannelKey) -> None:
        self.interrupted_text.pop(channel, None)
        self.interrupted_sources.pop(channel, None)

    @property
    def waiters(self) -> list[asyncio.Future[None]]:
        """Return compatibility view used by queue lifecycle tests."""
        return [item.start for item in self.pending if item is not self.processor]
