"""Optional speech I/O for a Chat, with an explicitly selected companion mode."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import secrets
import threading
import time
import weakref
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Literal, Optional

import anyio
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, ValidationError

from ..auth.dependencies import get_current_user
from ..models import AgentStreamEvent, AgentStreamEventType, SessionKind
from ..models.chat_message import ChatMessageCreate
from ..models.schemas import User
from ..services.agent_stream.store import AgentStreamStore, read_stream_summary_sync
from ..services.chat_message_inbox import InboxError
from ..services.local_storage import storage_location
from ..services.proxy_rules import create_async_client
from ..services.runtime_isolation import resolve_runtime_home
from ..services.ttyd_manager import ttyd_manager
from ..services.voice import (
    ActivitySnapshot,
    CompanionLLMSelection,
    CompanionSource,
    LLMEndpoint,
    VoiceCompanion,
    VoiceLLMError,
    VoicePreferences,
    VoicePreferencesStore,
    VoiceSession,
    VoiceSettings,
    get_speech_engine,
    get_voice_settings,
    list_companion_providers,
    read_tail_events,
    resolve_endpoint,
    stream_reply,
    summarize_events,
)
from ..services.voice.activity import event_anchor, summarize_event_batch
from ..services.voice.history import VoiceHistoryStore
from ..services.voice.intent import (
    BargeInClassifier,
    IntentAction,
    make_llm_barge_in_classifier,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/voice", tags=["voice"])
RELAY_PREFIX = "[Relayed from the user's voice conversation in companion mode]\n"
TICKET_TTL_SECONDS = 60.0
MAX_TICKETS = 256
MAX_AUDIO_FRAME_BYTES = 64 * 1024
CATCHUP_TAIL_EVENTS = 64
CATCHUP_PAGE_LIMIT = 64
VoiceMode = Literal["direct", "companion"]


class VoiceConnect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: VoiceMode = "direct"


class CompanionLLMUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tab_id: Optional[str] = None
    source: CompanionSource = "default"
    preset: Optional[str] = None
    model: Optional[str] = None
    set_default: bool = False
    clear_tab_override: bool = False


@dataclass
class _Ticket:
    tab_id: str
    user: User
    mode: VoiceMode
    incarnation: str
    expires: float


_tickets: dict[str, _Ticket] = {}
_connections: dict[str, WebSocket] = {}
_companion_endpoints: dict[str, list[Optional[LLMEndpoint]]] = {}
_warm_engines: weakref.WeakSet[Any] = weakref.WeakSet()
_warm_lock = threading.Lock()


def _warm_up(engine: Any) -> None:
    warm = getattr(engine, "warm_up", None)
    if not callable(warm):
        return
    with _warm_lock:
        if engine in _warm_engines:
            return
        _warm_engines.add(engine)

    def run() -> None:
        try:
            warm()
        except Exception:
            with _warm_lock:
                _warm_engines.discard(engine)
            logger.warning("Voice warm-up failed", exc_info=True)

    threading.Thread(target=run, name="voice-warm-up", daemon=True).start()


def _is_dot(tab_id: str) -> bool:
    from ..services.dot import get_dot_service

    return get_dot_service().is_dot_tab(tab_id)


def _require_tab(tab_id: str) -> str:
    from . import agent_stream as stream
    from .routes.agent_stream.dispatch import require_tab_input_available

    tab = ttyd_manager.get_tab(tab_id)
    if tab is None:
        raise HTTPException(404, "Chat tab not found")
    if tab.managed_session_id or tab.session_kind != SessionKind.CHAT:
        raise HTTPException(409, "Voice mode requires an ordinary Chat")
    require_tab_input_available(tab_id)
    session = stream._terminal_tab_stream_session(tab_id)
    if session is None or not stream._is_chat_native(session):
        raise HTTPException(409, "This Chat does not support native input")
    # Provider configuration changes must not reconnect an old ticket/history to a new agent.
    from .routes.agent_stream.messages import _target

    return _target(tab_id).incarnation


def _validate_mode(tab_id: str, mode: VoiceMode) -> None:
    if mode not in ("direct", "companion"):
        raise HTTPException(400, "Invalid voice mode")


def _issue_ticket(tab_id: str, user: User, mode: VoiceMode, incarnation: str) -> str:
    now = time.monotonic()
    for key in [key for key, value in _tickets.items() if value.expires <= now]:
        _tickets.pop(key, None)
    while len(_tickets) >= MAX_TICKETS:
        _tickets.pop(next(iter(_tickets)))
    token = secrets.token_urlsafe(32)
    _tickets[token] = _Ticket(tab_id, user, mode, incarnation, now + TICKET_TTL_SECONDS)
    return token


def _redeem_ticket(token: Optional[str], tab_id: str) -> Optional[_Ticket]:
    entry = _tickets.pop(token, None) if token else None
    if entry is None or entry.tab_id != tab_id or entry.expires <= time.monotonic():
        return None
    return entry


def _stream_store(tab_id: str) -> AgentStreamStore:
    from . import agent_stream as stream

    session = stream._terminal_tab_stream_session(tab_id)
    if session is None:
        raise HTTPException(404, "Chat tab has no structured stream")
    return AgentStreamStore(session.workspace_id, session.id)


def _primary(event: AgentStreamEvent) -> bool:
    return not event.payload.get("subagent_thread") and not event.payload.get("plan")


class HubChatBridge:
    def __init__(self, user: User) -> None:
        self.user = user
        self._stores: dict[str, AgentStreamStore] = {}
        self._snapshots: dict[str, tuple[object, ActivitySnapshot]] = {}

    def store(self, tab_id: str) -> AgentStreamStore:
        if tab_id not in self._stores:
            self._stores[tab_id] = _stream_store(tab_id)
        return self._stores[tab_id]

    async def snapshot(self, tab_id: str) -> ActivitySnapshot:
        path = self.store(tab_id).path

        def read() -> ActivitySnapshot:
            cached = self._snapshots.get(tab_id)
            # The store's summary cache tracks SQLite generation and max sequence,
            # including edits reusing old sequence numbers. JSONL is legacy only.
            database, _ = storage_location(path)
            summary = read_stream_summary_sync(path) if database.exists() else None
            if summary is not None:
                if cached is not None and cached[0] is summary:
                    return replace(cached[1])
                events = list(
                    self.store(tab_id).iter_events(
                        since=summary.max_sequence - 500,
                        through=summary.max_sequence,
                        limit=500,
                    )
                )
                signature: object = summary
            else:
                try:
                    stat = path.stat()
                    signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
                except FileNotFoundError:
                    signature = None
                if cached is not None and cached[0] == signature:
                    return replace(cached[1])
                events = read_tail_events(path)
            snapshot = summarize_events(events)
            snapshot.cursor_anchor = event_anchor(events[-1]) if events else ""
            self._snapshots[tab_id] = signature, snapshot
            # Consumers may adjust the snapshot's cursor after paged catch-up.
            return replace(snapshot)

        return await asyncio.to_thread(read)

    async def matches(self, tab_id: str, since: int, anchor: str) -> bool:
        if since < 0:
            return True
        if not anchor:
            return False
        page = await self.store(tab_id).read_since(since - 1, limit=1)
        return bool(
            page.events
            and page.events[0].stream_sequence == since
            and event_anchor(page.events[0]) == anchor
        )

    async def _fast_forward(
        self, tab_id: str, since: int, anchor: str
    ) -> tuple[int, str, bool, bool]:
        store = self.store(tab_id)
        if since >= 0 and not await self.matches(tab_id, since, anchor):
            self._stores[tab_id] = _stream_store(tab_id)
            return -1, "", False, True
        tail_pivot = getattr(store, "tail_pivot", None)
        if callable(tail_pivot):
            pivot = await tail_pivot(since, CATCHUP_TAIL_EVENTS)
            if pivot is not None and pivot.stream_sequence > since:
                return pivot.stream_sequence, event_anchor(pivot), True, False
        return since, anchor, False, False

    async def updates(
        self, tab_id: str, since: int, anchor: str = ""
    ) -> AsyncIterator[ActivitySnapshot]:
        check_gap = True
        fast_forwarded = False
        while True:
            if check_gap:
                since, anchor, skipped, reset = await self._fast_forward(tab_id, since, anchor)
                if reset:
                    yield ActivitySnapshot(
                        "The Chat history was edited. Rebuild worker context from the current branch.",
                        False,
                        history_reset=True,
                    )
                    since, anchor = -1, ""
                    check_gap = True
                    fast_forwarded = False
                    continue
                fast_forwarded = fast_forwarded or skipped
                check_gap = False
            events, cursor, next_anchor, reset = await self.events(
                tab_id, since, anchor, limit=CATCHUP_PAGE_LIMIT
            )
            if reset:
                yield ActivitySnapshot(
                    "The Chat history was edited. Rebuild worker context from the current branch.",
                    False,
                    history_reset=True,
                )
                since, anchor = -1, ""
                check_gap = True
                fast_forwarded = False
                continue
            if cursor <= since:
                return
            snapshot = summarize_event_batch(events)
            if fast_forwarded:
                snapshot.digest = (
                    f"[Earlier worker events through #{since} omitted; "
                    f"use [[RECALL]] for older Chat history.]\n{snapshot.digest}"
                )
                fast_forwarded = False
            snapshot.last_sequence = cursor
            snapshot.cursor_anchor = next_anchor
            yield snapshot
            since, anchor = cursor, next_anchor
            if len(events) >= CATCHUP_PAGE_LIMIT:
                check_gap = True

    async def events(
        self, tab_id: str, since: int, anchor: str = "", *, limit: int = 500
    ) -> tuple[list[AgentStreamEvent], int, str, bool]:
        store = self.store(tab_id)
        if await self.matches(tab_id, since, anchor):
            page = await store.read_since(since, limit=limit)
            # An edit can occur while reading. Bind the new cursor to the actual
            # raw page (including hidden events), never to a separate tail read.
            if await self.matches(tab_id, since, anchor):
                next_anchor = event_anchor(page.events[-1]) if page.events else anchor
                if await self.matches(tab_id, page.next_sequence, next_anchor):
                    return page.events, page.next_sequence, next_anchor, False
        # Edit-resend rewrites the same inode and can grow past its old length.
        # Discard cached offsets as well as the old logical cursor.
        self._stores[tab_id] = _stream_store(tab_id)
        return [], -1, "", True

    async def completed_turns(self, tab_id: str, through: int) -> set[str]:
        seen: set[str] = set()
        cursor = -1
        while cursor < through:
            page = await self.store(tab_id).read_conversation(cursor, limit=500)
            for event in page.events:
                if event.stream_sequence > through:
                    break
                if event.type == AgentStreamEventType.TURN_COMPLETED and _primary(event):
                    seen.add(event_anchor(event))
            if not page.has_more or page.next_sequence <= cursor:
                break
            cursor = page.next_sequence
        return seen

    async def recall(self, tab_id: str, query: str) -> str:
        store = self.store(tab_id)
        seq = re.search(r"\bseq\s*[:#]?\s*(\d+)\b", query, re.I)
        if seq:
            page = await store.read_since(int(seq.group(1)) - 1, limit=1)
            events = page.events
        else:
            words = [word.casefold() for word in query.split() if len(word) > 1][:8]
            if not words:
                return "No search words provided."
            events = []
            cursor = -1
            while True:
                page = await store.read_conversation(cursor, limit=500)
                for event in page.events:
                    if event.type not in {
                        AgentStreamEventType.TURN_STARTED,
                        AgentStreamEventType.TURN_COMPLETED,
                    } or not _primary(event):
                        continue
                    text = self._event_text(event)
                    if any(word in text.casefold() for word in words):
                        events.append(event)
                        events = events[-8:]
                if not page.has_more or page.next_sequence <= cursor:
                    break
                cursor = page.next_sequence
        parts = []
        for event in events:
            if _primary(event):
                text = self._event_text(event)
                if text:
                    parts.append(f"[Chat source seq:{event.stream_sequence}] {text[:3000]}")
        return "\n\n".join(parts)[:6000] or "No matching Chat messages."

    @staticmethod
    def _event_text(event: AgentStreamEvent) -> str:
        payload = event.payload
        if event.type == AgentStreamEventType.TURN_STARTED:
            return str(payload.get("summary") or "")
        if event.type == AgentStreamEventType.TURN_COMPLETED:
            return str(payload.get("final_text") or payload.get("assistant_text") or "")
        if event.type == AgentStreamEventType.TEXT_DELTA:
            return str(payload.get("text") or "")
        return ""

    async def _enqueue(self, tab_id: str, text: str, call_id: str, actor: str) -> Dict[str, Any]:
        from .routes.agent_stream.messages import get_inbox

        _require_tab(tab_id)
        try:
            receipt = await get_inbox().enqueue(
                tab_id,
                self.user.open_id,
                actor,
                ChatMessageCreate(message=text, call_id=call_id),
                email=self.user.email,
            )
        except InboxError as exc:
            raise RuntimeError(exc.detail) from None
        result = receipt.model_dump(mode="json")
        if _is_dot(tab_id) and result["state"] in {"queued", "waiting"}:
            from . import agent_stream as stream
            from .routes.agent_stream.dispatch import yield_dot_turn

            session = stream._terminal_tab_session_or_404(tab_id)
            await yield_dot_turn(tab_id, session, stream._get_tab_tailer_manager())
            # Completion of a yielded system turn wakes the existing inbox pump.
            get_inbox().wake()
        return result

    async def relay(self, tab_id: str, text: str, call_id: str) -> Dict[str, Any]:
        return await self._enqueue(tab_id, RELAY_PREFIX + text, call_id, "voice companion")

    async def direct(self, tab_id: str, text: str, call_id: str) -> Dict[str, Any]:
        return await self._enqueue(tab_id, text, call_id, "voice input")

    async def receipt(self, tab_id: str, message_id: str) -> Dict[str, Any]:
        from .routes.agent_stream.messages import get_inbox

        return (await get_inbox().get(tab_id, message_id, self.user.open_id)).model_dump(
            mode="json"
        )


def _voices(engine: Any) -> list[Dict[str, str]]:
    voices = getattr(engine, "voices", None)
    return voices() if callable(voices) else [{"id": "default", "label": "Default"}]


def _cpu_voices(engine: Any) -> list[Dict[str, str]]:
    cpu_voices = getattr(engine, "cpu_voices", None)
    if callable(cpu_voices):
        return list(cpu_voices())
    return [{"id": "kokoro_zh", "label": "Built-in · Kokoro (CPU)"}]


def _backends(engine: Any) -> Dict[str, str]:
    backends = getattr(engine, "backends", None)
    return backends() if callable(backends) else {"asr": "cpu", "tts": "cpu"}


def _public_endpoint(endpoint: LLMEndpoint) -> Dict[str, str]:
    return {"protocol": endpoint.protocol, "model": endpoint.model, "source": endpoint.source}


def _build_companion_llm_status(
    settings: VoiceSettings,
    runtime_home: Path,
    tab_id: Optional[str],
    resolved: Optional[LLMEndpoint],
    preferences: Optional[VoicePreferences] = None,
) -> Dict[str, Any]:
    prefs = preferences if preferences is not None else VoicePreferencesStore(runtime_home).load()
    selection, scope = prefs.selection_with_scope(tab_id)
    return {
        "selection": selection.to_dict(),
        "default_selection": (
            prefs.default_companion.to_dict() if prefs.default_companion is not None else None
        ),
        "scope": scope,
        "resolved": _public_endpoint(resolved) if resolved is not None else None,
        "providers": list_companion_providers(settings, runtime_home, tab_id or ""),
    }


def _apply_companion_llm_update(
    settings: VoiceSettings,
    runtime_home: Path,
    payload: CompanionLLMUpdate,
) -> tuple[Optional[LLMEndpoint], Dict[str, Any]]:
    selection = CompanionLLMSelection(
        source=payload.source,
        preset=payload.preset,
        model=payload.model,
    )
    resolved_holder: list[Optional[LLMEndpoint]] = [None]

    def validate(staged: VoicePreferences) -> None:
        effective = staged.effective_selection(payload.tab_id)
        if effective is not None:
            resolved_holder[0] = resolve_endpoint(
                settings, runtime_home, payload.tab_id or "", effective
            )
        elif payload.tab_id is not None:
            resolved_holder[0] = resolve_endpoint(
                settings,
                runtime_home,
                payload.tab_id,
                CompanionLLMSelection(source="default"),
            )
        else:
            try:
                resolved_holder[0] = resolve_endpoint(
                    settings,
                    runtime_home,
                    "",
                    CompanionLLMSelection(source="default"),
                )
            except VoiceLLMError:
                resolved_holder[0] = None

    saved = VoicePreferencesStore(runtime_home).update(
        selection,
        tab_id=payload.tab_id,
        set_default=payload.set_default,
        clear_tab_override=payload.clear_tab_override,
        validator=validate,
    )
    resolved_ep = resolved_holder[0]
    if payload.tab_id and payload.tab_id in _companion_endpoints and resolved_ep is not None:
        _companion_endpoints[payload.tab_id][0] = resolved_ep
    if payload.set_default or payload.tab_id is None:
        for open_tab_id, cell in list(_companion_endpoints.items()):
            if open_tab_id == payload.tab_id or open_tab_id in saved.tab_companion:
                continue
            with contextlib.suppress(VoiceLLMError):
                cell[0] = resolve_endpoint(settings, runtime_home, open_tab_id)
    companion_status = _build_companion_llm_status(
        settings, runtime_home, payload.tab_id, resolved_ep, preferences=saved
    )
    return resolved_ep, companion_status


@router.get("/status")
async def voice_status(
    tab_id: Optional[str] = Query(None), user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    settings = get_voice_settings()
    engine = get_speech_engine(settings)
    # Both may probe the local voice service over HTTP; keep the event loop free.
    status = await asyncio.to_thread(engine.status)
    result: Dict[str, Any] = {
        "available": status.available,
        "reason": status.reason,
        "missing": status.missing,
        "backends": await asyncio.to_thread(_backends, engine),
        "voices": await asyncio.to_thread(_voices, engine),
        "cpu_voices": await asyncio.to_thread(_cpu_voices, engine),
    }
    if tab_id:
        _require_tab(tab_id)
        is_dot = _is_dot(tab_id)
        result.update(is_dot=is_dot, modes=["direct", "companion"])
        runtime_home = resolve_runtime_home()
        resolved_ep: Optional[LLMEndpoint] = None
        try:
            resolved_ep = resolve_endpoint(settings, runtime_home, tab_id)
            result["llm"] = _public_endpoint(resolved_ep)
        except VoiceLLMError as exc:
            result["llm_error"] = str(exc)
        result["companion_llm"] = await asyncio.to_thread(
            _build_companion_llm_status, settings, runtime_home, tab_id, resolved_ep
        )
    return result


@router.put("/companion-llm")
async def update_companion_llm(
    payload: CompanionLLMUpdate, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    if payload.tab_id is not None:
        _require_tab(payload.tab_id)
        _validate_mode(payload.tab_id, "companion")
    settings = get_voice_settings()
    runtime_home = resolve_runtime_home()
    try:
        resolved_ep, companion_llm = await asyncio.to_thread(
            _apply_companion_llm_update, settings, runtime_home, payload
        )
    except (ValueError, VoiceLLMError) as exc:
        raise HTTPException(400, str(exc)) from None
    return {
        "llm": _public_endpoint(resolved_ep) if resolved_ep is not None else None,
        "companion_llm": companion_llm,
    }


@router.post("/tabs/{tab_id}/ticket")
async def voice_ticket(
    tab_id: str, payload: VoiceConnect = VoiceConnect(), user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    incarnation = _require_tab(tab_id)
    _validate_mode(tab_id, payload.mode)
    settings = get_voice_settings()
    if not settings.enabled:
        raise HTTPException(409, "Voice mode is disabled")
    _warm_up(get_speech_engine(settings))
    return {
        "ticket": _issue_ticket(tab_id, user, payload.mode, incarnation),
        "expires_in": TICKET_TTL_SECONDS,
    }


@router.websocket("/tabs/{tab_id}/ws")
async def voice_websocket(
    websocket: WebSocket, tab_id: str, ticket: Optional[str] = Query(None)
) -> None:
    entry = _redeem_ticket(ticket, tab_id)
    await websocket.accept()

    async def fail(message: str, code: int = 1011) -> None:
        with contextlib.suppress(Exception):
            await websocket.send_json({"type": "error", "fatal": True, "message": message})
            await websocket.close(code=code)

    if entry is None:
        await fail("Voice session ticket is invalid or expired", 4001)
        return
    try:
        if _require_tab(tab_id) != entry.incarnation:
            raise HTTPException(409, "Chat changed; reopen voice mode")
        _validate_mode(tab_id, entry.mode)
    except HTTPException as exc:
        await fail(str(exc.detail), 4001)
        return
    if tab_id in _connections:
        await fail("Voice mode is already open for this Chat", 4009)
        return
    if len(_connections) >= 16:
        await fail("Too many active voice connections", 4009)
        return
    _connections[tab_id] = websocket
    session: Optional[VoiceSession] = None
    runner: Optional[asyncio.Task[None]] = None
    try:
        settings = get_voice_settings()
        if not settings.enabled:
            await fail("Voice mode is disabled")
            return
        engine = get_speech_engine(settings)
        status = await asyncio.to_thread(engine.status)
        bridge = HubChatBridge(entry.user)
        initial = await bridge.snapshot(tab_id)
        endpoint: Optional[LLMEndpoint] = None
        active_endpoint: list[Optional[LLMEndpoint]] = [None]
        companion: Optional[VoiceCompanion] = None
        llm_timeout = httpx.Timeout(settings.llm_timeout_seconds, connect=10.0)
        clients: dict[str, httpx.AsyncClient] = {}

        def client_for(target: LLMEndpoint) -> httpx.AsyncClient:
            existing = clients.get(target.base_url)
            if existing is None:
                existing = create_async_client(target.base_url, timeout=llm_timeout)
                clients[target.base_url] = existing
            return existing

        try:
            if entry.mode == "companion":
                runtime_home = resolve_runtime_home()
                endpoint = resolve_endpoint(settings, runtime_home, tab_id)
                active_endpoint[0] = endpoint
                _companion_endpoints[tab_id] = active_endpoint

                def stream(system: str, messages: list[Dict[str, str]]) -> Any:
                    current_endpoint = active_endpoint[0]
                    assert current_endpoint is not None
                    return stream_reply(
                        current_endpoint,
                        system,
                        messages,
                        max_tokens=settings.llm_max_tokens,
                        timeout=settings.llm_timeout_seconds,
                        client=client_for(current_endpoint),
                        prompt_cache=settings.llm_prompt_cache,
                    )

                def summarize(system: str, messages: list[Dict[str, str]]) -> Any:
                    current_endpoint = active_endpoint[0]
                    assert current_endpoint is not None
                    return stream_reply(
                        current_endpoint,
                        system,
                        messages,
                        max_tokens=max(2048, settings.llm_max_tokens),
                        timeout=max(30.0, settings.llm_timeout_seconds),
                        client=client_for(current_endpoint),
                        prompt_cache=settings.llm_prompt_cache,
                        interactive=False,
                    )

                tab = ttyd_manager.get_tab(tab_id)
                assert tab is not None
                # Changing a model need not erase memory; reusing an ID for a new Chat must.
                identity = hashlib.sha256(
                    f"{tab_id}:{tab.created_at.isoformat()}".encode()
                ).hexdigest()
                history = VoiceHistoryStore(runtime_home / "voice").load(identity)
                companion = VoiceCompanion(
                    stream,
                    history=history,
                    summarize_stream=summarize,
                    recall=lambda query: bridge.recall(tab_id, query),
                )
            classifier_endpoint: Optional[LLMEndpoint] = endpoint
            resolved_classifier: Optional[BargeInClassifier] = (
                make_llm_barge_in_classifier(
                    endpoint,
                    client=client_for(endpoint),
                    timeout=settings.barge_in_classifier_timeout_seconds,
                )
                if endpoint is not None
                else None
            )
            classifier_probed = endpoint is not None

            async def classify_barge_in_utterance(
                utterance: str, spoken_text: str
            ) -> Optional[IntentAction]:
                nonlocal classifier_endpoint, resolved_classifier, classifier_probed
                current_endpoint = active_endpoint[0]
                if current_endpoint is not None and current_endpoint != classifier_endpoint:
                    classifier_endpoint = current_endpoint
                    classifier_probed = True
                    resolved_classifier = make_llm_barge_in_classifier(
                        current_endpoint,
                        client=client_for(current_endpoint),
                        timeout=settings.barge_in_classifier_timeout_seconds,
                    )
                if not classifier_probed:
                    classifier_probed = True
                    with contextlib.suppress(VoiceLLMError):
                        direct_endpoint = resolve_endpoint(settings, resolve_runtime_home(), tab_id)
                        classifier_endpoint = direct_endpoint
                        resolved_classifier = make_llm_barge_in_classifier(
                            direct_endpoint,
                            client=client_for(direct_endpoint),
                            timeout=settings.barge_in_classifier_timeout_seconds,
                        )
                if resolved_classifier is None:
                    return "confirm"
                return await resolved_classifier(utterance, spoken_text)

            session = VoiceSession(
                tab_id,
                engine,
                companion,
                bridge,
                websocket.send_json,
                websocket.send_bytes,
                announce_turns=settings.announce_turns,
                poll_seconds=0.15 if companion is None else 3.0,
                filler_delay=settings.filler_delay_seconds,
                audio_available=status.available,
                muted=True,
                audio_output=False,
                initial_cursor=initial.last_sequence,
                initial_anchor=initial.cursor_anchor or "",
                completed_turns=(
                    await bridge.completed_turns(tab_id, initial.last_sequence)
                    if companion is None
                    else None
                ),
                intent_classifier=classify_barge_in_utterance,
                turn_hold_seconds=settings.turn_hold_seconds,
                turn_incomplete_hold_seconds=settings.turn_incomplete_hold_seconds,
                early_barge_in_seconds=(
                    settings.early_barge_in_seconds if hasattr(engine, "settings") else 0.0
                ),
                coalesce_utterances=hasattr(engine, "settings"),
            )
            ready_payload: Dict[str, Any] = {
                "type": "ready",
                "mode": entry.mode,
                "sample_rate": 16000,
                "audio_available": status.available,
                "backends": await asyncio.to_thread(_backends, engine),
                "voices": await asyncio.to_thread(_voices, engine),
                "cpu_voices": await asyncio.to_thread(_cpu_voices, engine),
            }
            if endpoint is not None:
                ready_payload["llm"] = _public_endpoint(endpoint)
                ready_payload["companion_llm"] = await asyncio.to_thread(
                    _build_companion_llm_status,
                    settings,
                    resolve_runtime_home(),
                    tab_id,
                    endpoint,
                )
            await session.send(ready_payload)
            if companion is not None:
                await session.send({"type": "history", "lines": companion.history_lines()})
            await session.state("listening")
            runner = asyncio.create_task(session.run())
            receiver: Optional[asyncio.Task[Any]] = None
            try:
                while True:
                    receiver = asyncio.create_task(websocket.receive())
                    done, _ = await asyncio.wait(
                        (receiver, runner), return_when=asyncio.FIRST_COMPLETED
                    )
                    if runner in done:
                        await runner
                        break
                    message = receiver.result()
                    if message.get("type") == "websocket.disconnect":
                        break
                    if _require_tab(tab_id) != entry.incarnation:
                        await fail("Chat changed; reopen voice mode", 4001)
                        break
                    data = message.get("bytes")
                    if data:
                        if len(data) <= MAX_AUDIO_FRAME_BYTES:
                            await session.accept_audio(data)
                        continue
                    raw = message.get("text")
                    if not raw or len(raw) > 20000:
                        continue
                    try:
                        control = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(control, dict):
                        continue
                    kind = control.get("type")
                    if kind == "text" and isinstance(control.get("text"), str):
                        call_id = control.get("call_id")
                        await session.accept_text(
                            control["text"], call_id if isinstance(call_id, str) else None
                        )
                    elif kind == "flush":
                        await session.flush_audio()
                    elif kind == "backend" and control.get("mode") in ("auto", "cpu"):
                        await session.set_backend_preference(control["mode"])
                    elif (
                        kind == "speed"
                        and isinstance(control.get("speed"), (int, float))
                        and not isinstance(control.get("speed"), bool)
                    ):
                        session.set_speed(float(control["speed"]))
                    elif kind == "interrupt":
                        await session.interrupt()
                    elif kind == "mute" and isinstance(control.get("muted"), bool):
                        await session.set_muted(
                            control["muted"], cancel=control.get("cancel") is not False
                        )
                    elif kind == "audio_output" and isinstance(control.get("enabled"), bool):
                        await session.set_audio_output(control["enabled"])
                    elif kind == "playback" and isinstance(control.get("playing"), bool):
                        await session.set_playback(control["playing"])
                    elif kind == "voice" and isinstance(control.get("id"), str):
                        session.set_voice(control["id"][:64])
                    elif kind == "audio_played" and type(control.get("id")) is int:
                        session.audio_played(control["id"])
                    elif kind == "ping":
                        await session.send({"type": "pong"})
                    elif kind == "companion_llm":
                        try:
                            raw_source = control.get("source", "default")
                            raw_preset = control.get("preset")
                            raw_model = control.get("model")
                            if not isinstance(raw_source, str):
                                raise ValueError("Invalid companion source")
                            if raw_preset is not None and not isinstance(raw_preset, str):
                                raise ValueError("Invalid companion preset")
                            if raw_model is not None and not isinstance(raw_model, str):
                                raise ValueError("Invalid companion model")
                            ws_update = CompanionLLMUpdate(
                                tab_id=tab_id,
                                source=raw_source,  # type: ignore[arg-type]
                                preset=raw_preset,
                                model=raw_model,
                                set_default=control.get("set_default") is True,
                                clear_tab_override=control.get("clear_tab_override") is True,
                            )
                            new_ep, companion_status = await asyncio.to_thread(
                                _apply_companion_llm_update,
                                settings,
                                resolve_runtime_home(),
                                ws_update,
                            )
                        except (ValidationError, ValueError, VoiceLLMError) as exc:
                            await session.send({"type": "error", "message": str(exc)[:300]})
                            continue
                        if new_ep is not None:
                            active_endpoint[0] = new_ep
                        await session.send(
                            {
                                "type": "companion_llm",
                                "llm": _public_endpoint(new_ep) if new_ep is not None else None,
                                "companion_llm": companion_status,
                            }
                        )
            finally:
                # ASGI servers may cancel the connection scope on disconnect.
                # Finish owned tasks (including native inference) before closing
                # their HTTP client; a second scope cancellation must not skip it.
                with anyio.CancelScope(shield=True):
                    session.close()
                    if receiver is not None:
                        receiver.cancel()
                    runner.cancel()
                    await asyncio.gather(
                        *(task for task in (runner, receiver) if task is not None),
                        return_exceptions=True,
                    )
                    await session.aclose()
        finally:
            with anyio.CancelScope(shield=True):
                for http_client in clients.values():
                    await http_client.aclose()
    except WebSocketDisconnect:
        pass
    except (VoiceLLMError, HTTPException) as exc:
        await fail(str(exc.detail) if isinstance(exc, HTTPException) else str(exc))
    except Exception:
        logger.exception("Voice connection failed")
        await fail("Voice connection failed; close and retry")
    finally:
        if _connections.get(tab_id) is websocket:
            _connections.pop(tab_id, None)
            _companion_endpoints.pop(tab_id, None)
