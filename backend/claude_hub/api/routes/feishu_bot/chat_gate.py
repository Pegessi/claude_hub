"""Chat readiness gate for Feishu message dispatch.

A Feishu message must not cancel or steer a Chat turn that belongs to the user
or carries a Sub-agent result: the cancelled handoff would never reach the
main Agent. Such a message queues behind that turn instead. This module owns the
readiness probe, its wait loop, and the bindings that expose it to
``FeishuMessageDispatcher``; the façade in ``api/feishu_bot.py`` only wires the
mixin, keeping that compatibility file inside its line-ceiling budget.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

from claude_hub.api.routes.feishu_bot.queueing import TabDispatchReadiness

logger = logging.getLogger(__name__)

# How long a Feishu message may wait behind another Chat turn before the Bot
# reports that it was never executed. Long enough to cover a Sub-agent result
# handoff, short enough that a stuck Chat still gets an honest answer.
CHAT_QUEUE_WAIT_SECONDS = 900.0
# Re-check interval while that turn owns the Chat. The transport's
# ``_turn_guard_release_listener`` is a single slot the Chat inbox already owns,
# so the queue owner polls instead of replacing it.
CHAT_QUEUE_POLL_SECONDS = 0.5
CHAT_QUEUE_RETRY_PAUSE_SECONDS = 0.25


class _UnsetType:
    """Sentinel distinguishing omitted ``active_turn_id`` from ``None``."""


_UNSET = _UnsetType()


async def tab_chat_gate(tab_id: str) -> tuple[bool, Optional[TabDispatchReadiness]]:
    """Return ``(busy, terminal)``: a terminal reason means waiting cannot help.

    ``busy`` is a turn this Bot must not cancel or steer. A Sub-agent result
    handoff cancelled by a Feishu message would never reach the main Agent, a
    user-owned turn must never be preempted, and a background turn whose open
    provider tree still runs native children cannot be cancelled without
    aborting those children (nor steered mid-turn without closing the root early
    and leaking its output). A plain background wake, tidy or scheduled turn
    without native children is not busy: the send path already yields it to the
    user, so waiting for it would re-introduce the very delay it prevents.

    An unreadable Chat reports ``(False, None)``: the dispatch attempt owns the
    accurate "Chat unavailable" answer, and this probe must never invent one.
    """
    from claude_hub.api import agent_stream as stream_api

    try:
        session = stream_api._terminal_tab_session_or_404(tab_id)
        manager = stream_api._get_tab_tailer_manager()
    except Exception:
        logger.debug("Feishu dispatch cannot probe Chat %s before the send", tab_id)
        return False, None
    try:
        tailer = manager.get_tailer(session.id)
        question = getattr(tailer, "has_pending_question", None)
        if callable(question) and question():
            # A user Feishu message can neither answer nor safely replace a
            # provider question, so a queued wait would hold the FIFO for nothing.
            return False, TabDispatchReadiness.INTERACTION
        active = await manager.active_turn_id(session)
        if not active:
            return False, None
        from claude_hub.api.routes.agent_stream.dispatch import (
            _is_background_turn,
            _native_children_hold_the_turn,
        )

        is_background, _ = _is_background_turn(tab_id, active, session, manager)
        if not is_background:
            return True, None
        if await _native_children_hold_the_turn(session, manager):
            return True, None
        return False, None
    except Exception:
        logger.debug("Feishu dispatch could not probe Chat %s", tab_id, exc_info=True)
        return False, None


def feishu_turn_holds_chat(
    tab_id: str,
    *,
    idle_root_boundary: bool = False,
    active_turn_id: str | None | _UnsetType = _UNSET,
) -> bool:
    """Whether a Feishu batch still needs ``tab_id``'s turn lane.

    Coalescing and pending batches always hold the lane: their messages are not
    on the provider yet, so letting a timer start would race the batch and get one
    of them cancelled. The same holds for an active batch that has not completed
    its native handoff (preparing events/attachments, waiting inside admission,
    retrying after ``chat_busy``, or already finishing its reply), or whose
    batch leader does not own the live ``active_turn_id``.

    ``idle_root_boundary`` is the tree-per-turn state where the batch's own turn
    already delivered its root reply and only provider-native children keep the
    guard. That batch no longer competes for the lane, so a due timer may share it
    through the non-aborting next-turn path.
    """
    from claude_hub.api import feishu_bot
    from claude_hub.services.feishu_bot_pool import turn_id_for

    if not idle_root_boundary:
        # Without a boundary the full contract stands: any coalescing, queued or
        # executing batch owns the Chat.
        return feishu_bot.feishu_dispatch_in_progress(tab_id)
    queue = feishu_bot._tab_dispatch_queues.get(tab_id)
    if queue is None:
        return False
    if queue.processor is not None or any(not item.cancelled for item in queue.pending):
        return True
    active_items = [item for item in queue.active if not item.cancelled]
    if not active_items:
        return False
    if any(
        not item.native_bridge_started
        or not item.native_handoff_pending
        or not item.native_handoff_done.is_set()
        or item.reaction_finished.is_set()
        for item in active_items
    ):
        return True
    if not isinstance(active_turn_id, _UnsetType):
        leader = queue.active[0]
        if active_turn_id != turn_id_for(leader.bot_id, leader.event.message_id):
            return True
    return False


async def wait_tab_dispatch_ready(
    tab_id: str,
    timeout_seconds: float,
    *,
    on_wait: Optional[Callable[[], Awaitable[None]]] = None,
) -> TabDispatchReadiness:
    """Wait until ``tab_id`` can accept a new turn, or report why it never will.

    ``on_wait`` runs at most once, before the first wait that still has budget
    left, so the user learns the message is queued while it is still queued
    instead of after the turn ends. A budget already spent when a busy turn is
    observed returns ``TIMEOUT`` directly: announcing a queue that ends at once
    would promise a wait the caller never gets.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout_seconds)
    notified = False
    while True:
        busy, terminal = await tab_chat_gate(tab_id)
        if terminal is not None:
            return terminal
        if not busy:
            return TabDispatchReadiness.IDLE
        remaining = deadline - loop.time()
        if remaining <= 0:
            return TabDispatchReadiness.TIMEOUT
        if not notified:
            notified = True
            if on_wait is not None:
                try:
                    await on_wait()
                except Exception:
                    # A failed status post must not cost the queued message.
                    logger.warning(
                        "Feishu queue notice was not posted for tab %s", tab_id, exc_info=True
                    )
        await asyncio.sleep(min(CHAT_QUEUE_POLL_SECONDS, remaining))


class ChatQueueGateBindings:
    """Feishu façade bindings for the Chat queue gate.

    Mixed into the message-dispatch bindings so the queue semantics stay next to
    their implementation instead of growing ``api/feishu_bot.py``.
    """

    async def wait_tab_dispatch_ready(
        self,
        tab_id: str,
        timeout_seconds: float,
        *,
        on_wait: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> TabDispatchReadiness:
        return await wait_tab_dispatch_ready(tab_id, timeout_seconds, on_wait=on_wait)

    def chat_queue_wait_seconds(self) -> float:
        return CHAT_QUEUE_WAIT_SECONDS

    def chat_queue_retry_pause_seconds(self) -> float:
        return CHAT_QUEUE_RETRY_PAUSE_SECONDS
