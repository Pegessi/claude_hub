"""Feishu Bot pool administration, pairing, and long-connection routing."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from claude_hub.api.agent_stream import (
    CHAT_ERROR_REASON_HEADER,
    AgentStreamAttachment,
    ExternalDispatchRetired,
    ExternalInteractionRequired,
    dispatch_tab_chat_and_wait,
)
from claude_hub.api.routes.feishu_bot import pool as pool_routes
from claude_hub.api.routes.feishu_bot.chat_gate import ChatQueueGateBindings
from claude_hub.api.routes.feishu_bot.message_dispatch import FeishuMessageDispatcher
from claude_hub.api.routes.feishu_bot.queueing import TabDispatchItem as _TabDispatchItem
from claude_hub.api.routes.feishu_bot.queueing import TabDispatchQueue as _TabDispatchQueue
from claude_hub.api.routes.feishu_bot.queueing import TabDispatchQueueFull as _TabDispatchQueueFull
from claude_hub.auth.dependencies import get_current_user
from claude_hub.config import settings
from claude_hub.models import ExecutionTarget, SessionKind, User
from claude_hub.services import ttyd_manager, workspace_manager
from claude_hub.services.agent_stream.attachments import preview_within_cache_bounds
from claude_hub.services.bot_pool.common import BOT_MODE_PER_CHANNEL, BOT_MODE_SINGLE
from claude_hub.services.feishu_auto_chat import (
    AUTO_CHAT_CREATE_TIMEOUT_SECONDS,
    FeishuAutoChatCreator,
    FeishuAutoChatError,
)
from claude_hub.services.feishu_auto_chat import (
    floor_message_created_at_seconds as _floor_message_created_at_seconds,
)
from claude_hub.services.feishu_bot import (
    FeishuBotClient,
    FeishuBotConfig,
    FeishuBotError,
    FeishuBotProfile,
    FeishuBotRemoteError,
    FeishuMessageDedupStore,
    FeishuMessageEvent,
    FeishuMessageTimeStatus,
    feishu_message_time_is_valid,
    feishu_message_time_notice,
)
from claude_hub.services.feishu_bot_pool import (
    MAX_BOTS,
    OWNER_KIND_LOCAL,
    OWNER_KIND_OAUTH,
    BotBinding,
    BotEntry,
    EffectiveBot,
    FeishuBindingCodeError,
    FeishuBotAppIdConflict,
    FeishuBotNotFound,
    FeishuBotOccupied,
    FeishuBotPoolError,
    FeishuBotPoolStateError,
    FeishuBotPoolStore,
    FeishuBotRateLimited,
    FeishuBotReadOnly,
    FeishuBotRevisionConflict,
    FeishuBotRevoked,
    FeishuBotUnavailable,
    FeishuChatOccupied,
    FeishuPairingMismatch,
    FeishuPairingNotFound,
    FeishuPairingNotOwned,
    FeishuPoolFull,
    OwnerIdentity,
    PairingClaim,
    PoolSnapshot,
    dedup_key,
    turn_id_for,
)
from claude_hub.services.feishu_bot_websocket import (
    FeishuBotWebSocketSupervisor,
    message_event_from_sdk,
)
from claude_hub.services.feishu_card_cache import remember_text
from claude_hub.services.feishu_message_format import (
    build_feishu_card_payload,
    build_feishu_message_payload,
)
from claude_hub.services.feishu_sent_messages import sent_messages

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/feishu/bot", tags=["feishu-bot"])

_BIND_CODE_RE = re.compile(r"^(?:bind\s+)?(CH-[A-Z0-9]{10})$", re.IGNORECASE)
_pool = FeishuBotPoolStore()
_dedup = FeishuMessageDedupStore()
_now: Callable[[], float] = time.time
_auto_chat = FeishuAutoChatCreator(now=lambda: _now())

_BODY_BYTES = 16 * 1024
_GATE_TIMEOUT_SECONDS = 20.0
_AUTO_CHAT_CREATE_TIMEOUT_SECONDS = AUTO_CHAT_CREATE_TIMEOUT_SECONDS
_OUTBOUND_POST_TIMEOUT_SECONDS = 20.0
_REACTION_POST_TIMEOUT_SECONDS = 2.0
_BATCH_RETIREMENT_WAIT_SECONDS = 12.0
_MAX_GATES = 256
_MAX_TAB_DISPATCH_QUEUES = 256
_MAX_TAB_QUEUE_WAITERS = 8
_MAX_TAB_DISPATCH_CONTEXTS = 64
_MESSAGE_COALESCE_QUIET_SECONDS = 1.0
_MESSAGE_COALESCE_MAX_WAIT_SECONDS = 5.0
_MAX_BATCH_IMAGE_ATTACHMENTS = 10
_MAX_BATCH_IMAGE_BYTES = 40 * 1024 * 1024


@dataclass
class _BotGate:
    lock: asyncio.Lock
    users: int = 0


_gate_registry_lock = threading.Lock()
_bot_gates: dict[str, _BotGate] = {}
# Creation has no bot_id yet, so it uses one dedicated lock instead of mixing
# app_ids into the per-Bot registry key space.
_create_gate = asyncio.Lock()


_tab_dispatch_queues: dict[str, _TabDispatchQueue] = {}


def feishu_dispatch_in_progress(tab_id: str) -> bool:
    """Return whether a Feishu message batch is coalescing or executing on ``tab_id``."""
    queue = _tab_dispatch_queues.get(tab_id)
    if queue is None:
        return False
    return bool(
        queue.active
        or queue.processor is not None
        or any(not item.cancelled for item in queue.pending)
    )


def _promote_tab_dispatch(tab_id: str, queue: _TabDispatchQueue) -> None:
    if queue.processor is not None or queue.active:
        return
    queue.pending[:] = [item for item in queue.pending if not item.cancelled]
    if queue.pending:
        queue.processor = queue.pending[0]
        if not queue.processor.start.done():
            queue.processor.start.set_result(None)
        queue.changed.set()
    else:
        if not queue.interrupted_text and _tab_dispatch_queues.get(tab_id) is queue:
            del _tab_dispatch_queues[tab_id]
        try:
            from .routes.agent_stream import messages as messages_api

            if messages_api._inbox is not None:
                messages_api._inbox.wake()
        except Exception:
            pass


def _reserve_tab_dispatch(
    tab_id: str,
    *,
    bot_id: str,
    event: FeishuMessageEvent,
    effective: EffectiveBot,
    binding: BotBinding,
    client: FeishuBotClient,
) -> _TabDispatchItem:
    queue = _tab_dispatch_queues.get(tab_id)
    if queue is None:
        if len(_tab_dispatch_queues) >= _MAX_TAB_DISPATCH_QUEUES:
            idle_tab = next(
                (
                    tid
                    for tid, candidate in _tab_dispatch_queues.items()
                    if not candidate.pending
                    and not candidate.active
                    and candidate.processor is None
                ),
                None,
            )
            if idle_tab is not None:
                del _tab_dispatch_queues[idle_tab]
        if len(_tab_dispatch_queues) >= _MAX_TAB_DISPATCH_QUEUES:
            raise _TabDispatchQueueFull("Feishu tab dispatch registry is at capacity")
        queue = _TabDispatchQueue(
            pending=[],
            active=[],
            processor=None,
            changed=asyncio.Event(),
        )
        _tab_dispatch_queues[tab_id] = queue
    # One active/coalescing batch plus at most eight later inbound messages.
    waiting_limit = _MAX_TAB_QUEUE_WAITERS if queue.active else _MAX_TAB_QUEUE_WAITERS + 1
    if len(queue.pending) >= waiting_limit:
        raise _TabDispatchQueueFull("Feishu tab dispatch queue is at capacity")
    item = _TabDispatchItem(
        bot_id=bot_id,
        event=event,
        effective=effective,
        binding=binding,
        client=client,
        arrived_at=asyncio.get_running_loop().time(),
        start=asyncio.get_running_loop().create_future(),
        outcome=asyncio.get_running_loop().create_future(),
    )
    queue.pending.append(item)
    queue.changed.set()
    _promote_tab_dispatch(tab_id, queue)
    _interrupt_dot_answer(tab_id, queue, item)
    return item


def _interrupt_dot_answer(tab_id: str, queue: _TabDispatchQueue, item: _TabDispatchItem) -> None:
    """On Dot, only a newer message in the same channel/topic may stop an answer.

    Senders stay separate for coalescing, but may supersede each other in one
    topic. Cross-channel messages keep their FIFO place without stopping work;
    only a later same-channel batch inherits the stopped text. Other Chats keep
    queueing every message as a follow-up.
    """
    active = list(queue.active)
    try:
        from .routes.agent_stream.messages import get_inbox

        if any(
            q.tab_id == tab_id
            and q.mirror is not None
            and q.mirror.state != "disabled"
            and q.state in {"open", "claimed", "uncertain"}
            for q in get_inbox().questions.values()
        ):
            return
    except Exception:
        return  # unavailable question evidence cannot authorize interruption
    if (
        not active
        or any(one.superseded or not one.native_bridge_started for one in active)
        or not _message_dispatcher._channel_matches(active[0], item)
    ):
        return
    try:
        from claude_hub.services.dot import get_dot_service

        if not get_dot_service().is_dot_tab(tab_id):
            return
    except Exception:
        return
    for one in active:
        one.superseded = True
    turn_id = turn_id_for(active[0].bot_id, active[0].event.message_id)
    task = asyncio.create_task(
        _stop_superseded_answer(
            tab_id, queue, active, turn_id, queue.active_text, list(queue.active_sources)
        )
    )
    for one in active:
        one.stop_task = task


async def _stop_superseded_answer(
    tab_id: str,
    queue: _TabDispatchQueue,
    active: list[_TabDispatchItem],
    turn_id: str,
    text: str,
    sources: list[dict[str, str | None]],
) -> bool:
    """Retain ``text`` for this channel only when the superseded turn stopped."""
    from claude_hub.api import agent_stream as stream_api

    stopped = False
    try:
        if (
            active
            and active[0].native_handoff_pending
            and not active[0].native_handoff_done.is_set()
        ):
            await active[0].native_handoff_done.wait()
        session = stream_api._terminal_tab_session_or_404(tab_id)
        manager = stream_api._get_tab_tailer_manager()
        stopped = bool(await manager.cancel_turn(session, expected_turn_id=turn_id))
    except Exception:
        logger.exception("Feishu Bot could not stop the Dot answer on tab %s", tab_id)
    if stopped:
        queue.interrupted_sources[active[0].channel_key] = sources
        queue.interrupted_text[active[0].channel_key] = text
        queue.interrupted_text.move_to_end(active[0].channel_key)
        while len(queue.interrupted_text) > _MAX_TAB_DISPATCH_CONTEXTS:
            evicted, _ = queue.interrupted_text.popitem(last=False)
            queue.interrupted_sources.pop(evicted, None)
    else:
        # It ended first (or could not be stopped): its answer or failure goes out
        # as usual, and the newer message follows it.
        for one in active:
            one.superseded = False
    return stopped


def _cancel_tab_dispatch(tab_id: str, item: _TabDispatchItem) -> None:
    queue = _tab_dispatch_queues.get(tab_id)
    if queue is None or item.cancelled:
        return
    item.cancelled = True
    item.native_handoff_done.set()
    item.reaction_finished.set()
    if not item.dispatch_started:
        try:
            queue.pending.remove(item)
        except ValueError:
            try:
                queue.active.remove(item)
            except ValueError:
                pass
    if queue.processor is item:
        queue.processor = None
    queue.changed.set()
    _promote_tab_dispatch(tab_id, queue)


def _enter_gate_registry(bot_id: str) -> _BotGate:
    """Reference this Bot's gate before any await.

    The count covers holders and waiters alike. Evicting on ``lock.locked()``
    is unsafe: after ``release()`` wakes a waiter there is a window where
    nobody holds the lock but a waiter is pending, and replacing the entry
    there would hand two coroutines two different locks for the same Bot.
    """

    with _gate_registry_lock:
        entry = _bot_gates.get(bot_id)
        if entry is None:
            if len(_bot_gates) >= _MAX_GATES:
                # Refuse a new entry rather than evict one that is still
                # referenced; capacity is never a reason to break serialization.
                raise HTTPException(status_code=503, detail="bot_operation_busy")
            entry = _BotGate(lock=asyncio.Lock())
            _bot_gates[bot_id] = entry
        entry.users += 1
        return entry


def _leave_gate_registry(bot_id: str, entry: _BotGate) -> None:
    with _gate_registry_lock:
        entry.users -= 1
        if entry.users <= 0 and _bot_gates.get(bot_id) is entry:
            del _bot_gates[bot_id]


@asynccontextmanager
async def _gate(bot_id: str) -> AsyncIterator[None]:
    entry = _enter_gate_registry(bot_id)
    try:
        try:
            await asyncio.wait_for(entry.lock.acquire(), timeout=_GATE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=503, detail="bot_operation_busy") from exc
        try:
            yield
        finally:
            entry.lock.release()
    finally:
        _leave_gate_registry(bot_id, entry)


# ------------------------------------------------------------------ identity


def require_hub_user(current_user: User = Depends(get_current_user)) -> User:
    """Reuse Hub's own access control, including its local-network identity.

    ``get_current_user`` returns the shared ``local`` identity whenever
    ``is_local_network_request`` holds, which is unconditional while auth is
    unconfigured. Demanding a real OAuth session here would add a gate that the
    rest of Hub does not have.
    """

    return current_user


def _owner_identity(user: User) -> OwnerIdentity:
    kind = OWNER_KIND_LOCAL if user.open_id == "local" else OWNER_KIND_OAUTH
    return OwnerIdentity(open_id=user.open_id, email=user.email or "", kind=kind)


def _owner_is_authorized(owner: OwnerIdentity) -> bool:
    """Re-evaluate a stored owner against the current configuration.

    The whitelist rule is kept in step with ``get_current_user_from_cookie``:
    an open_id list takes priority, only an empty one falls through to emails,
    and with neither configured every identity is allowed. A parity test pins
    this against Hub's own session check.

    A ``local`` owner is instance-wide shared trust, not a person. There is no
    honest per-person revocation for it, so none is invented here: such a
    pairing is removed by unbinding, disabling, or deleting the Bot.
    """

    if owner.kind == OWNER_KIND_LOCAL:
        return True
    if not settings.auth_enabled:
        return True
    allowed_open_ids = settings.allowed_open_ids_list
    if allowed_open_ids:
        return owner.open_id in allowed_open_ids
    allowed_emails = [value.lower() for value in settings.allowed_emails_list]
    if allowed_emails:
        return bool(owner.email) and owner.email.lower() in allowed_emails
    return True


# --------------------------------------------------------------------- DTOs


FeishuPairingView = pool_routes.FeishuPairingView
FeishuBotSummary = pool_routes.FeishuBotSummary
FeishuBotPoolResponse = pool_routes.FeishuBotPoolResponse
FeishuPairStartResponse = pool_routes.FeishuPairStartResponse
_utc = pool_routes.utc
_pool_http_error = pool_routes.pool_http_error
_pairing_view = pool_routes.pairing_view
_is_mine = pool_routes.is_mine
_validated_profile = pool_routes.validated_profile
_read_json = pool_routes.read_json
_exact_keys = pool_routes.exact_keys
_secret = pool_routes.parse_secret
_name = pool_routes.parse_name
_revision = pool_routes.parse_revision
_in_pool = pool_routes.in_pool
_credentials_http_error = pool_routes.credentials_http_error
_gone = pool_routes.gone


class _FeishuPoolBindings:
    def pool(self) -> FeishuBotPoolStore:
        return _pool

    def dedup(self) -> FeishuMessageDedupStore:
        return _dedup

    def now(self) -> float:
        return _now()

    def feishu_message_future_skew_seconds(self) -> float:
        return settings.feishu_message_future_skew_seconds

    def gate(self, bot_id: str) -> Any:
        return _gate(bot_id)

    def owner_is_authorized(self, owner: OwnerIdentity) -> bool:
        return _owner_is_authorized(owner)

    def validate_saved_target(self, binding: BotBinding) -> None:
        _validate_saved_target(binding)

    def websocket_supervisor(self) -> FeishuBotWebSocketSupervisor:
        return _ws_supervisor

    def owner_identity(self, user: User) -> OwnerIdentity:
        return _owner_identity(user)

    def require_hub_user(self, user: User) -> User:
        return require_hub_user(user)

    def bot_client_class(self) -> type[FeishuBotClient]:
        return FeishuBotClient

    def create_gate(self) -> Any:
        return _create_gate

    def validate_bind_target(self, tab_id: str, workspace_id: Any) -> Any:
        return _validate_bind_target(tab_id, workspace_id)

    def ttyd_manager(self) -> Any:
        return ttyd_manager

    def forget_sent_messages(self, bot_id: str) -> None:
        sent_messages.clear(bot_id)

    def record_sent_message(
        self, bot_id: str, message_id: Optional[str], *, thread_id: Optional[str] = None
    ) -> None:
        sent_messages.record(bot_id, message_id)
        sent_messages.record_thread(bot_id, thread_id)

    def workspace_manager(self) -> Any:
        return workspace_manager

    def auto_chat(self) -> Any:
        return _auto_chat


def _snapshot() -> PoolSnapshot:
    return pool_routes.get_pool_snapshot(_FeishuPoolBindings())


def _summary(entry: BotEntry, actor: OwnerIdentity) -> FeishuBotSummary:
    return pool_routes.summary(entry, actor, _FeishuPoolBindings())


def _pool_response(user: User, *, focus_bot_id: str | None = None) -> FeishuBotPoolResponse:
    return pool_routes.pool_response(user, _FeishuPoolBindings(), focus_bot_id=focus_bot_id)


def _validate_bind_target(tab_id: str, requested_workspace_id: str | None) -> str | None:
    return pool_routes.validate_bind_target(tab_id, requested_workspace_id, _FeishuPoolBindings())


def _validate_saved_target(pairing: BotBinding | PairingClaim) -> None:
    pool_routes.validate_saved_target(pairing, _FeishuPoolBindings())


async def _reconcile_ws() -> None:
    await pool_routes.reconcile_ws(_FeishuPoolBindings())


_pool_endpoints = pool_routes.register_pool_routes(router, _FeishuPoolBindings(), require_hub_user)
list_feishu_bots = _pool_endpoints.list_feishu_bots
create_feishu_bot = _pool_endpoints.create_feishu_bot
rotate_feishu_bot_secrets = _pool_endpoints.rotate_feishu_bot_secrets
update_feishu_bot = _pool_endpoints.update_feishu_bot
delete_feishu_bot = _pool_endpoints.delete_feishu_bot
start_feishu_pairing = _pool_endpoints.start_feishu_pairing
activate_feishu_pairing = _pool_endpoints.activate_feishu_pairing
release_feishu_pairing = _pool_endpoints.release_feishu_pairing
removed_single_bot_config_status = _pool_endpoints.removed_single_bot_config_status
removed_single_bot_get_config = _pool_endpoints.removed_single_bot_get_config
removed_single_bot_put_config = _pool_endpoints.removed_single_bot_put_config
removed_single_bot_delete_config = _pool_endpoints.removed_single_bot_delete_config
removed_single_bot_bind_start = _pool_endpoints.removed_single_bot_bind_start
removed_single_bot_get_binding = _pool_endpoints.removed_single_bot_get_binding
removed_single_bot_delete_binding = _pool_endpoints.removed_single_bot_delete_binding


class _FeishuMessageBindings(_FeishuPoolBindings, ChatQueueGateBindings):
    def promote_tab_dispatch(self, tab_id: str, queue: _TabDispatchQueue) -> None:
        _promote_tab_dispatch(tab_id, queue)

    async def dispatch_tab_chat_and_wait(self, *args: Any, **kwargs: Any) -> str:
        return await dispatch_tab_chat_and_wait(*args, **kwargs)

    async def event_attachments(
        self, *args: Any, **kwargs: Any
    ) -> tuple[list[AgentStreamAttachment], int, list[int]]:
        return await _event_attachments(*args, **kwargs)

    async def refresh_missing_profile(self, *args: Any, **kwargs: Any) -> EffectiveBot:
        return await _refresh_missing_profile(*args, **kwargs)

    async def reply_if_current(self, *args: Any, **kwargs: Any) -> bool:
        return await _reply_if_current(*args, **kwargs)

    async def add_processing_reaction(self, *args: Any, **kwargs: Any) -> str | None:
        return await _add_processing_reaction(*args, **kwargs)

    async def delete_processing_reaction(self, *args: Any, **kwargs: Any) -> None:
        await _delete_processing_reaction(*args, **kwargs)

    def outbound_post_timeout_seconds(self) -> float:
        return _OUTBOUND_POST_TIMEOUT_SECONDS

    def reaction_post_timeout_seconds(self) -> float:
        return _REACTION_POST_TIMEOUT_SECONDS

    def max_tab_dispatch_contexts(self) -> int:
        return _MAX_TAB_DISPATCH_CONTEXTS

    def message_coalesce_quiet_seconds(self) -> float:
        return _MESSAGE_COALESCE_QUIET_SECONDS

    def message_coalesce_max_wait_seconds(self) -> float:
        return _MESSAGE_COALESCE_MAX_WAIT_SECONDS

    def max_batch_image_attachments(self) -> int:
        return _MAX_BATCH_IMAGE_ATTACHMENTS

    def max_batch_image_bytes(self) -> int:
        return _MAX_BATCH_IMAGE_BYTES


_message_dispatcher = FeishuMessageDispatcher(_FeishuMessageBindings())
_binding_code = _message_dispatcher._binding_code
_image_mime = _message_dispatcher._image_mime
_event_attachments = _message_dispatcher._event_attachments
_refresh_missing_profile = _message_dispatcher._refresh_missing_profile
_binding_still_routes = _message_dispatcher._binding_still_routes
_message_time_status = _message_dispatcher._message_time_status
_message_matches_binding_time = _message_dispatcher._message_matches_binding_time
_admit_binding_dispatch = _message_dispatcher._admit_binding_dispatch
_admit_batch_dispatch = _message_dispatcher._admit_batch_dispatch
_claim_still_live = _message_dispatcher._claim_still_live
_reply_if_current = _message_dispatcher._reply_if_current
_add_processing_reaction = _message_dispatcher._add_processing_reaction
_delete_processing_reaction = _message_dispatcher._delete_processing_reaction
_wait_for_reaction_dispatch = _message_dispatcher._wait_for_reaction_dispatch
_maintain_processing_reaction = _message_dispatcher._maintain_processing_reaction
_finish_processing_reaction = _message_dispatcher._finish_processing_reaction
_batch_visible_text = _message_dispatcher._batch_visible_text
_batch_matches = _message_dispatcher._batch_matches
_collect_tab_dispatch_batch = _message_dispatcher._collect_tab_dispatch_batch
_claim_tab_dispatch_batch = _message_dispatcher._claim_tab_dispatch_batch
_finish_tab_dispatch_batch = _message_dispatcher._finish_tab_dispatch_batch
_dispatch_tab_batch = _message_dispatcher._dispatch_tab_batch


def _entry_bindings(entry: Any) -> tuple[BotBinding, ...]:
    bindings = getattr(entry, "bindings", None)
    if bindings:
        return tuple(bindings)
    single = getattr(entry, "binding", None)
    return (single,) if single is not None else ()


def _bot_bound_to_tab(tab_id: str) -> BotEntry | None:
    return next(
        (
            bot
            for bot in _pool.snapshot().bots
            if bot.enabled
            and bot.configured
            and any(binding.tab_id == tab_id for binding in _entry_bindings(bot))
        ),
        None,
    )


def feishu_bound_to_tab(tab_id: str) -> bool:
    """Return whether an enabled Feishu Bot can currently reach this tab."""
    try:
        entry = _bot_bound_to_tab(tab_id)
        if entry is None:
            return False
        effective = _pool.effective(entry.bot_id)
        return any(
            b.tab_id == tab_id and _binding_still_routes(effective, b)
            for b in _entry_bindings(entry)
        )
    except FeishuBotPoolError:
        return False


async def push_shared_card_to_tab(
    tab_id: str,
    card: dict[str, object],
    *,
    message_id: str = "",
    app_id: str = "",
) -> tuple[bool, str, str]:
    """Send a shared notice, or backfill it and quote-reply to create an unread ping.

    The caller persists the original bot identity with the message ID. Rebinding
    to a different bot must fall back to a new card, not patch another bot's card.
    """
    try:
        entry = _bot_bound_to_tab(tab_id)
        if entry is None:
            return False, "", ""
        effective = _pool.effective(entry.bot_id)
        client = FeishuBotClient(effective.config)
        await client.get_tenant_token()
        async with _gate(effective.bot_id):
            binding = next(
                (
                    b
                    for b in _entry_bindings(entry)
                    if b.tab_id == tab_id and _binding_still_routes(effective, b)
                ),
                None,
            )
            if binding is None or not _pool.is_current_for_delivery(effective):
                return False, "", ""
            if message_id and app_id == effective.config.app_id:
                try:
                    await asyncio.wait_for(
                        client.patch_message_card(message_id, card),
                        timeout=_OUTBOUND_POST_TIMEOUT_SECONDS,
                    )
                except Exception:
                    logger.warning(
                        "Feishu shared notice update failed; sending follow-up", exc_info=True
                    )
                else:
                    # A failed unread ping retries this idempotent PATCH + reply,
                    # not a second standalone card or another model investigation.
                    await asyncio.wait_for(
                        client.reply_text(
                            message_id,
                            "Investigation updated · 核查结果已回填，请查看上方卡片。",
                        ),
                        timeout=_OUTBOUND_POST_TIMEOUT_SECONDS,
                    )
                    return True, message_id, app_id
            if not _pool.is_current_for_delivery(effective) or not _binding_still_routes(
                effective, binding
            ):
                return False, "", ""
            sent_id = await asyncio.wait_for(
                client.send_message(binding.chat_id, "interactive", card),
                timeout=_OUTBOUND_POST_TIMEOUT_SECONDS,
            )
            return True, sent_id or "", effective.config.app_id
    except Exception:
        logger.warning("Feishu shared notice delivery failed", exc_info=True)
        return False, "", ""


_SLEEP_DIGEST_MENTION_RE = re.compile(r"\b(digest-\d{8}-\d{6}-[0-9a-f]{6,12})\b")


async def push_to_tab(
    tab_id: str, text: str, *, title: str | None = None, tone: str = "info"
) -> bool:
    """Push an unsolicited message to the Feishu chat bound to a tab: a card with a
    coloured title when ``title`` is given (a post when Feishu refuses the card)."""
    try:
        entry = _bot_bound_to_tab(tab_id)
        if entry is None:
            return False
        effective = _pool.effective(entry.bot_id)
    except FeishuBotPoolError:
        return False
    client = FeishuBotClient(effective.config)
    payloads = [build_feishu_message_payload(text)]
    if title and title.strip():
        card = build_feishu_card_payload(title, text, tone)
        if card.msg_type == "interactive":
            payloads.insert(0, card)
    digest_match = _SLEEP_DIGEST_MENTION_RE.search(text)
    if digest_match:
        from ..services.sleep_evolution import build_sleep_evolution_digest_card_by_id

        digest_card = build_sleep_evolution_digest_card_by_id(
            digest_match.group(1),
            title=(title.strip() if title and title.strip() else None),
        )
        if digest_card is not None and digest_card.msg_type == "interactive":
            payloads.insert(0, digest_card)
    try:
        # Token acquisition can block on Feishu and must stay outside the gate.
        await client.get_tenant_token()
        async with _gate(effective.bot_id):
            binding = next(
                (
                    b
                    for b in _entry_bindings(entry)
                    if b.tab_id == tab_id and _binding_still_routes(effective, b)
                ),
                None,
            )
            if binding is None:
                return False
            for index, payload in enumerate(payloads):
                if not _pool.is_current_for_delivery(effective) or not _binding_still_routes(
                    effective, binding
                ):
                    return False
                try:
                    sent_id = await asyncio.wait_for(
                        client.send_message(binding.chat_id, payload.msg_type, payload.content),
                        timeout=_OUTBOUND_POST_TIMEOUT_SECONDS,
                    )
                    if payload.msg_type == "interactive" and isinstance(sent_id, str) and title:
                        remember_text(
                            effective.config.app_id, sent_id, f"{title.strip()}\n\n{text}"
                        )
                except FeishuBotRemoteError as exc:
                    if payload.msg_type == "text":
                        raise
                    logger.warning(
                        "Feishu Bot formatted push rejected; trying fallback: %s "
                        "(remote_message=%s, log_id=%s)",
                        exc,
                        exc.remote_message,
                        exc.log_id,
                    )
                    if index + 1 < len(payloads):
                        continue
                    if not _pool.is_current_for_delivery(effective) or not _binding_still_routes(
                        effective, binding
                    ):
                        return False
                    await asyncio.wait_for(
                        client.send_text(binding.chat_id, text),
                        timeout=_OUTBOUND_POST_TIMEOUT_SECONDS,
                    )
                return True
            return False
    except Exception as exc:
        if isinstance(exc, FeishuBotRemoteError):
            logger.warning(
                "Feishu Bot push failed: %s (remote_message=%s, log_id=%s)",
                exc,
                exc.remote_message,
                exc.log_id,
            )
        else:
            logger.warning("Feishu Bot push failed: %s", type(exc).__name__)
        return False


_PAIRING_FAILURE_TEXT = {
    "unknown": "配对失败：配对码无效。",
    "expired": "配对失败：配对码已过期，请在 Claude Hub 重新生成。",
    "superseded": "配对失败：该 Bot 的配置已变更，请在 Claude Hub 重新生成配对码。",
}


def _event_retry_fingerprint(event: FeishuMessageEvent) -> str:
    value = {
        "app_id": event.app_id,
        "chat_id": event.chat_id,
        "chat_type": event.chat_type,
        "image_keys": list(event.image_keys),
        "message_created_at_ms": event.message_created_at_ms,
        "message_id": event.message_id,
        "sender_open_id": event.sender_open_id,
        "text": event.text,
        "thread_id": event.thread_id,
    }
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _dedup_retry_context(
    bot_id: str, event: FeishuMessageEvent, binding: BotBinding | None
) -> dict[str, str] | None:
    if binding is None:
        return None
    return {
        "bot_id": bot_id,
        "pairing_id": binding.pairing_id,
        "tab_id": binding.tab_id,
        "workspace_id": binding.workspace_id or "-",
        "chat_id": event.chat_id,
        "sender_open_id": event.sender_open_id,
        "message_id": event.message_id,
        "event_fingerprint": _event_retry_fingerprint(event),
    }


_CLAIM_CONTEXT_NOT_PROVIDED = object()


def _current_dedup_retry_context(bot_id: str, event: FeishuMessageEvent) -> dict[str, str] | None:
    try:
        binding = _route_binding(bot_id, event)
        if (
            binding is not None
            and binding.is_group
            and binding.member_open_id is None
            and (_entry := _pool.snapshot().get(bot_id)) is not None
            and _entry.mode == BOT_MODE_PER_CHANNEL
        ):
            return None
    except FeishuBotPoolError:
        return None
    return _dedup_retry_context(bot_id, event, binding)


def _claim_context_matches(claimed_context: object, current_context: dict[str, str] | None) -> bool:
    if claimed_context is _CLAIM_CONTEXT_NOT_PROVIDED:
        return True
    return claimed_context == current_context


async def _handle_pairing_code(
    bot_id: str,
    event: FeishuMessageEvent,
    effective: EffectiveBot,
    client: FeishuBotClient,
    code: str,
) -> bool:
    try:
        async with _gate(bot_id):
            if not _pool.is_current_for_delivery(effective):
                return False
            claim, word = _pool.claim_code(
                bot_id,
                code=code,
                sender_open_id=event.sender_open_id,
                chat_id=event.chat_id,
            )
            refreshed = _pool.effective(bot_id)
    except FeishuBindingCodeError as exc:
        reason = str(exc) if str(exc) in _PAIRING_FAILURE_TEXT else "unknown"
        await _reply_if_current(client, event, effective, _PAIRING_FAILURE_TEXT[reason])
        return False
    except FeishuBotPoolError:
        await _reply_if_current(client, event, effective, "配对失败：请稍后重试。")
        return False
    return await _reply_if_current(
        client,
        event,
        refreshed,
        f"已收到配对请求。确认码：{word}\n"
        "请回到 Claude Hub，在该 Bot 的配对卡片中输入这个确认码完成激活，10 分钟内有效。"
        "激活之前，本会话的消息不会转发给 Claude Hub。",
        still_valid=lambda: _claim_still_live(bot_id, claim),
    )


def _route_binding(bot_id: str, event: FeishuMessageEvent) -> BotBinding | None:
    """Resolve the binding for ``event`` (``single`` vs ``per_channel`` group/DM)."""

    if event.chat_type == "p2p":
        return _pool.routed_binding(
            bot_id, sender_open_id=event.sender_open_id, chat_id=event.chat_id
        )
    group_binding = _pool.routed_binding_for_chat(
        bot_id, chat_id=event.chat_id, sender_open_id=event.sender_open_id
    )
    if group_binding is not None:
        return group_binding
    entry = _pool.snapshot().get(bot_id)
    if entry is not None and entry.mode != BOT_MODE_SINGLE:
        return None
    return _pool.routed_binding_for_sender(bot_id, sender_open_id=event.sender_open_id)


async def _provision_per_channel_group_binding(
    bot_id: str,
    event: FeishuMessageEvent,
    effective: EffectiveBot,
) -> tuple[BotBinding | None, EffectiveBot, str | None, str | None]:
    """Claim an unclaimed group tab or auto-provision a member tab in a bound ``per_channel`` group."""

    async with _gate(bot_id):
        if not _pool.is_current_for_delivery(effective):
            return None, effective, None, None
        snapshot = _pool.snapshot()
        entry = snapshot.get(bot_id)
        if entry is None or not entry.enabled or entry.mode != BOT_MODE_PER_CHANNEL:
            return None, effective, None, None
        group_bindings = _pool.group_bindings_for_chat(bot_id, chat_id=event.chat_id)
        if not group_bindings:
            return (
                None,
                effective,
                "binding_missing",
                "This group is not bound to a Claude Hub session yet; please bind it in Claude Hub first.",
            )
        existing = _route_binding(bot_id, event)
        anchor = existing if existing is not None else group_bindings[0]
        if not _owner_is_authorized(anchor.owner):
            for bound in group_bindings:
                if not _owner_is_authorized(bound.owner):
                    _pool.drop_binding(bot_id, bound.pairing_id)
            return None, effective, "owner_unauthorized", None
        time_status = _message_time_status(event, anchor)
        if time_status != FeishuMessageTimeStatus.VALID:
            return (
                None,
                effective,
                time_status.value,
                feishu_message_time_notice(time_status),
            )
        if existing is not None:
            if existing.member_open_id is None:
                claimed = _pool.claim_group_member(
                    bot_id,
                    pairing_id=existing.pairing_id,
                    sender_open_id=event.sender_open_id,
                )
                if claimed is not None:
                    return claimed, _pool.effective(bot_id), None, None
            else:
                return existing, _pool.effective(bot_id), None, None
        now_val = _now()
        try:
            _auto_chat.check_group_member_limits(
                entry, event.chat_id, event.sender_open_id, now=now_val, pool_key=id(_pool)
            )
            tab_name = _auto_chat.group_member_tab_name(
                anchor.chat_name, event.chat_id, event.sender_open_id
            )
            _resolved_ws_id, _ws_name, resolved_cwd = _auto_chat.resolve_workspace(
                entry, preferred_workspace_id=anchor.workspace_id
            )
            tab_id = await asyncio.wait_for(
                _auto_chat.create_tab(
                    tab_name,
                    manager=ttyd_manager,
                    timeout_seconds=_AUTO_CHAT_CREATE_TIMEOUT_SECONDS,
                    cwd=resolved_cwd,
                ),
                timeout=_AUTO_CHAT_CREATE_TIMEOUT_SECONDS,
            )
        except FeishuAutoChatError as exc:
            return None, effective, exc.reason, exc.user_message
        except Exception as exc:
            logger.warning("Feishu per_channel group tab creation failed: %s", type(exc).__name__)
            return (
                None,
                effective,
                "tab_create_failed",
                "This bot could not open a new session right now; please try again later.",
            )
        try:
            workspace_id = _validate_bind_target(tab_id, None)
            activated_at = max(
                anchor.created_at,
                min(now_val, _floor_message_created_at_seconds(event.message_created_at_ms)),
            )
            binding = _pool.bind_group_member(
                bot_id,
                owner=anchor.owner,
                tab_id=tab_id,
                workspace_id=workspace_id,
                chat_id=event.chat_id,
                chat_name=anchor.chat_name,
                sender_open_id=event.sender_open_id,
                created_at=activated_at,
                default_workspace_id=_resolved_ws_id,
            )
            _auto_chat.record_auto_create(bot_id, now=now_val, pool_key=id(_pool))
            refreshed = _pool.effective(bot_id)
            return binding, refreshed, None, None
        except FeishuPoolFull:
            await _auto_chat.delete_tab(tab_id, manager=ttyd_manager)
            return (
                None,
                effective,
                "channel_limit_reached",
                "This bot could not open a new session because its channel limit has been reached.",
            )
        except Exception as exc:
            await _auto_chat.delete_tab(tab_id, manager=ttyd_manager)
            logger.warning("Feishu per_channel group member bind failed: %s", type(exc).__name__)
            return (
                None,
                effective,
                "bind_failed",
                "This bot could not open a new session right now; please try again later.",
            )


async def _provision_per_channel_binding(
    bot_id: str,
    event: FeishuMessageEvent,
    effective: EffectiveBot,
) -> tuple[BotBinding | None, EffectiveBot, str | None, str | None]:
    """Auto-provision a new Chat tab and p2p binding for a ``per_channel`` Bot."""

    async with _gate(bot_id):
        if not _pool.is_current_for_delivery(effective):
            return None, effective, None, None
        existing = _route_binding(bot_id, event)
        if existing is not None:
            return existing, _pool.effective(bot_id), None, None
        snapshot = _pool.snapshot()
        entry = snapshot.get(bot_id)
        if entry is None or not entry.enabled or entry.mode != BOT_MODE_PER_CHANNEL:
            return None, effective, None, None
        if any(bound.chat_id == event.chat_id for bot in snapshot.bots for bound in bot.bindings):
            return (
                None,
                effective,
                "chat_occupied",
                "This bot could not open a new session because this chat is already bound.",
            )
        now_val = _now()
        try:
            _auto_chat.check_dm_limits(entry, event.sender_open_id, now=now_val, pool_key=id(_pool))
            tab_name = _auto_chat.dm_tab_name(event.sender_open_id)
            _resolved_ws_id, _ws_name, resolved_cwd = _auto_chat.resolve_workspace(entry)
            tab_id = await asyncio.wait_for(
                _auto_chat.create_tab(
                    tab_name,
                    manager=ttyd_manager,
                    timeout_seconds=_AUTO_CHAT_CREATE_TIMEOUT_SECONDS,
                    cwd=resolved_cwd,
                ),
                timeout=_AUTO_CHAT_CREATE_TIMEOUT_SECONDS,
            )
        except FeishuAutoChatError as exc:
            return None, effective, exc.reason, exc.user_message
        except Exception as exc:
            logger.warning("Feishu per_channel tab creation failed: %s", type(exc).__name__)
            return (
                None,
                effective,
                "tab_create_failed",
                "This bot could not open a new session right now; please try again later.",
            )
        try:
            workspace_id = _validate_bind_target(tab_id, None)
            # Anchor created_at to the triggering message timestamp when earlier
            # than now_val so feishu_message_time_status admits the message that
            # opened this session (note: BotEntry.bindings sorts by created_at).
            activated_at = min(
                now_val, _floor_message_created_at_seconds(event.message_created_at_ms)
            )
            binding = _pool.bind_p2p(
                bot_id,
                owner=OwnerIdentity(open_id="local", email="", kind=OWNER_KIND_LOCAL),
                tab_id=tab_id,
                workspace_id=workspace_id,
                sender_open_id=event.sender_open_id,
                chat_id=event.chat_id,
                created_at=activated_at,
                default_workspace_id=_resolved_ws_id,
            )
            _auto_chat.record_auto_create(bot_id, now=now_val, pool_key=id(_pool))
            refreshed = _pool.effective(bot_id)
            return binding, refreshed, None, None
        except FeishuPoolFull:
            await _auto_chat.delete_tab(tab_id, manager=ttyd_manager)
            return (
                None,
                effective,
                "channel_limit_reached",
                "This bot could not open a new session because its channel limit has been reached.",
            )
        except Exception as exc:
            await _auto_chat.delete_tab(tab_id, manager=ttyd_manager)
            logger.warning("Feishu per_channel bind failed: %s", type(exc).__name__)
            return (
                None,
                effective,
                "bind_failed",
                "This bot could not open a new session right now; please try again later.",
            )


async def _handle_message_event(
    bot_id: str,
    event: FeishuMessageEvent,
    effective: EffectiveBot,
    claimed_retry_context: object = _CLAIM_CONTEXT_NOT_PROVIDED,
) -> None:
    client = FeishuBotClient(effective.config)
    status_value = "failed"
    status_stage = "intake"
    status_reason: str | None = None
    retry_context: dict[str, str] | None = None
    binding: BotBinding | None = None
    item: _TabDispatchItem | None = None
    try:
        effective = await _refresh_missing_profile(effective, client)
        if not _pool.is_current_for_delivery(effective):
            return
        code = _binding_code(event.text) if event.chat_type == "p2p" else None
        if code is not None:
            if await _handle_pairing_code(bot_id, event, effective, client, code):
                status_value = "completed"
            return
        binding = _route_binding(bot_id, event)
        entry = _pool.snapshot().get(bot_id)
        if (
            event.chat_type == "group"
            and entry is not None
            and entry.enabled
            and entry.mode == BOT_MODE_PER_CHANNEL
            and (binding is None or binding.member_open_id is None)
        ):
            (
                binding,
                effective,
                reject_reason,
                reject_notice,
            ) = await _provision_per_channel_group_binding(bot_id, event, effective)
            if binding is None:
                if reject_notice is None:
                    if reject_reason is not None:
                        status_value = "pre_dispatch_rejected"
                        status_stage = "pre_dispatch"
                        status_reason = reject_reason
                    return
                if await _reply_if_current(client, event, effective, reject_notice):
                    status_value = "pre_dispatch_rejected"
                else:
                    status_value = "reply_failed"
                status_stage = "pre_dispatch"
                status_reason = reject_reason or "binding_missing"
                return
            if claimed_retry_context is None:
                claimed_retry_context = _dedup_retry_context(bot_id, event, binding)
        elif binding is None:
            if event.chat_type == "group":
                status_value = "pre_dispatch_rejected"
                status_stage = "pre_dispatch"
                status_reason = "binding_missing"
                return
            if entry is not None and entry.enabled and entry.mode == BOT_MODE_PER_CHANNEL:
                (
                    binding,
                    effective,
                    reject_reason,
                    reject_notice,
                ) = await _provision_per_channel_binding(bot_id, event, effective)
                if binding is None:
                    if reject_notice is None:
                        return
                    if await _reply_if_current(client, event, effective, reject_notice):
                        status_value = "pre_dispatch_rejected"
                    else:
                        status_value = "reply_failed"
                    status_stage = "pre_dispatch"
                    status_reason = reject_reason or "binding_missing"
                    return
                if claimed_retry_context is None:
                    claimed_retry_context = _dedup_retry_context(bot_id, event, binding)
            else:
                if await _reply_if_current(
                    client,
                    event,
                    effective,
                    "本会话尚未连接 Claude Hub。请在 Hub 网页选择一个 Bot 和 Chat 生成配对码。",
                ):
                    status_value = "pre_dispatch_rejected"
                    status_stage = "pre_dispatch"
                    status_reason = "binding_missing"
                else:
                    status_value = "reply_failed"
                    status_stage = "pre_dispatch"
                    status_reason = "binding_missing"
                return
        from .routes.feishu_bot.card_actions import intercept_reply

        try:
            if await intercept_reply(bot_id, event):
                status_value = "completed"
                return
        except Exception:
            # If explicit answer admission is unavailable, fail closed rather
            # than forwarding its text through the ordinary model path.
            if event.text.strip().startswith("/answer ") or event.parent_id:
                status_value = "pre_dispatch_rejected"
                return
        retry_context = _dedup_retry_context(bot_id, event, binding)
        if not _claim_context_matches(claimed_retry_context, retry_context):
            status_value = "pre_dispatch_rejected"
            status_stage = "pre_dispatch"
            status_reason = "retry_context_changed"
            return
        time_status = _message_time_status(event, binding)
        if time_status != FeishuMessageTimeStatus.VALID:
            notice = feishu_message_time_notice(time_status)
            if notice is None:
                status_value = "pre_dispatch_rejected"
                status_stage = "pre_dispatch"
                status_reason = time_status.value
                return
            if await _reply_if_current(
                client,
                event,
                effective,
                notice,
                still_valid=lambda: _binding_still_routes(effective, binding),
            ):
                status_value = "pre_dispatch_rejected"
                status_stage = "pre_dispatch"
                status_reason = time_status.value
            else:
                status_value = "reply_failed"
                status_stage = "pre_dispatch"
                status_reason = time_status.value
            return
        if not _owner_is_authorized(binding.owner):
            status_value = "pre_dispatch_rejected"
            status_stage = "pre_dispatch"
            status_reason = "owner_unauthorized"
            async with _gate(bot_id):
                if not _owner_is_authorized(binding.owner):
                    _pool.drop_binding(bot_id, binding.pairing_id)
            return
        _validate_saved_target(binding)
        try:
            item = _reserve_tab_dispatch(
                binding.tab_id,
                bot_id=bot_id,
                event=event,
                effective=effective,
                binding=binding,
                client=client,
            )
        except _TabDispatchQueueFull:
            reaction_id = await _add_processing_reaction(client, event, "OneSecond")
            if await _reply_if_current(
                client,
                event,
                effective,
                "Claude Hub 消息队列已满，本条消息未执行，请稍后重试。",
                still_valid=lambda: binding is not None
                and _binding_still_routes(effective, binding),
            ):
                status_value = "pre_dispatch_rejected"
            else:
                status_value = "reply_failed"
            status_stage = "pre_dispatch"
            status_reason = "queue_full"
            await _delete_processing_reaction(client, event, reaction_id)
            return
        item.reaction_task = asyncio.create_task(_maintain_processing_reaction(item))
        await item.start
        queue = _tab_dispatch_queues.get(binding.tab_id)
        if item.native_bridge_started:
            status_stage = "native_dispatch"
        if queue is None:
            # The batch leader may complete and retire the queue before a
            # coalesced follower resumes from ``item.start``. Its per-item
            # outcome remains the authoritative result channel.
            status_value = await asyncio.shield(item.outcome)
        elif queue.processor is item:
            status_value = await _dispatch_tab_batch(binding.tab_id, queue, item)
        else:
            status_value = await asyncio.shield(item.outcome)
        if item.native_bridge_started:
            status_stage = "native_dispatch"
        if status_value == "reply_failed":
            status_stage = "reply"
            status_reason = "reply_failed"
        if status_value == "retired":
            raise ExternalDispatchRetired(turn_id_for(bot_id, event.message_id))
    except asyncio.CancelledError:
        if item is None or not item.dispatch_started:
            # A queued message cancelled during shutdown never entered the Chat
            # bridge, so its durable at-most-once claim must remain retryable.
            # The outer WebSocket intake releases only this explicit retirement
            # signal after the reservation/reaction cleanup below has completed.
            raise ExternalDispatchRetired(turn_id_for(bot_id, event.message_id)) from None
        if not item.outcome.done():
            # A coalesced follower does not own the shared native turn. During
            # shutdown its route task may be cancelled before the batch leader
            # has proved whether that turn stopped safely. Shielding ``outcome``
            # keeps the leader's result channel alive; wait slightly longer
            # than the bridge's bounded retirement so every constituent claim
            # follows the same retry decision.
            try:
                status_value = await asyncio.wait_for(
                    asyncio.shield(item.outcome),
                    timeout=_BATCH_RETIREMENT_WAIT_SECONDS,
                )
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        if item.outcome.done() and not item.outcome.cancelled():
            status_value = item.outcome.result()
        if status_value == "retired":
            raise ExternalDispatchRetired(turn_id_for(bot_id, event.message_id)) from None
        raise
    except Exception:
        logger.exception("Feishu Bot message dispatch failed")
        if await _reply_if_current(
            client,
            event,
            effective,
            "Claude Hub 处理消息失败，请稍后重试。",
            still_valid=(
                (lambda: binding is not None and _binding_still_routes(effective, binding))
                if binding is not None
                else None
            ),
        ):
            status_reason = "handler_exception"
        else:
            status_value = "reply_failed"
            status_reason = "handler_exception"
    finally:
        if binding is not None and item is not None:
            _cancel_tab_dispatch(binding.tab_id, item)
        try:
            if item is not None:
                await _finish_processing_reaction(item)
        finally:
            if item is not None and item.admission_time_rejection is not None:
                status_stage = "pre_dispatch"
                status_reason = item.admission_time_rejection.value
            elif item is not None and item.native_bridge_started and status_stage == "intake":
                status_stage = "native_dispatch"
            if status_value == "reply_failed":
                status_stage = "reply"
            _dedup.finish(
                dedup_key(bot_id, event.message_id),
                status_value,
                stage=status_stage,
                reason=status_reason,
                retry_context=retry_context,
            )


async def _handle_sdk_event(bot_id: str, data: Any) -> None:
    try:
        effective = _pool.effective(bot_id)
        message = getattr(getattr(data, "event", None), "message", None)
        # Check personal /ai command hook first (does not require @bot group mention)
        ai_service = get_feishu_ai_command_service()
        if ai_service.is_enabled():
            try:
                raw_event = message_event_from_sdk(
                    data,
                    expected_app_id=effective.app_id,
                    expected_bot_open_id=effective.feishu_open_id,
                    require_group_mention=False,
                )
            except ValueError:
                raw_event = None
            if raw_event is not None and await ai_service.handle_ws_event(raw_event):
                return

        if getattr(message, "chat_type", None) == "group":
            effective = await _refresh_missing_profile(
                effective, FeishuBotClient(effective.config), require_open_id=True
            )
        event = message_event_from_sdk(
            data,
            expected_app_id=effective.app_id,
            expected_bot_open_id=effective.feishu_open_id,
            # A follow-up inside a topic this Bot answered needs no new mention.
            owns_sent_message=lambda message_id: sent_messages.owns(bot_id, message_id),
            owns_sent_thread=lambda thread_id: sent_messages.owns_thread(bot_id, thread_id),
        )
    except FeishuBotPoolError:
        return
    except ValueError as exc:
        logger.info("Ignored unsupported Feishu WebSocket event for Bot %s: %s", bot_id, exc)
        return
    claimed_retry_context = _current_dedup_retry_context(bot_id, event)
    if not _dedup.claim(
        dedup_key(bot_id, event.message_id),
        retry_context=claimed_retry_context,
    ):
        return
    key = dedup_key(bot_id, event.message_id)
    try:
        await _handle_message_event(bot_id, event, effective, claimed_retry_context)
    except ExternalDispatchRetired:
        # Final shutdown cancels only after its bounded drain. The Chat bridge
        # proved the matching turn was stopped or never started, so releasing
        # the claim lets a same-ID replay recover without duplicating a
        # completed or superseded turn.
        _dedup.release(key)
        raise


_ws_supervisor = FeishuBotWebSocketSupervisor(_pool, _handle_sdk_event)


async def start_feishu_websockets() -> None:
    await _ws_supervisor.start()
    poller = get_feishu_ai_poller()
    if get_feishu_ai_command_service().is_enabled() or await asyncio.to_thread(
        poller.web_replay_configured
    ):
        await poller.start()


async def quiesce_feishu_websockets() -> None:
    await get_feishu_ai_poller().quiesce()
    await _ws_supervisor.quiesce()


async def stop_feishu_websockets(*, drain_timeout_seconds: float | None = None) -> None:
    await get_feishu_ai_poller().stop()
    await _ws_supervisor.stop(drain_timeout_seconds=drain_timeout_seconds)


__all__ = [
    "alias_router",
    "quiesce_feishu_websockets",
    "require_hub_user",
    "router",
    "start_feishu_websockets",
    "stop_feishu_websockets",
]


from ..services.feishu_ai_command import get_feishu_ai_command_service
from ..services.feishu_ai_poller import get_feishu_ai_poller
from .routes.feishu_bot.ai_command import register_ai_command_routes
from .routes.feishu_bot.card_actions import register_card_routes

alias_router = APIRouter(prefix="/api/feishu-bot", tags=["feishu-bot"], include_in_schema=False)

register_card_routes(router)
register_ai_command_routes(router, require_hub_user=require_hub_user)
register_ai_command_routes(alias_router, require_hub_user=require_hub_user)

from .routes.feishu_bot.realtime import register_realtime_routes

register_realtime_routes(router, require_hub_user=require_hub_user)
register_realtime_routes(alias_router, require_hub_user=require_hub_user)
