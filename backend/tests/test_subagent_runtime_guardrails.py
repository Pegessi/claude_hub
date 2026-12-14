"""Tests for unified provider-agnostic subagent runtime guardrails (Slice B).

Covers:
1. Active ``subagent_lifecycle`` (``active``) suppresses ``STREAM_INACTIVITY_TIMEOUT_S``
   even when ``_active_tool_call_ids`` is empty (async ``Task`` / ``spawnAgent``
   silent-child scenario), while keeping ``ACTIVE_TURN_HARD_LIVENESS_TIMEOUT_S`` intact.
2. Terminal ``subagent_lifecycle`` (``completed`` / ``failed`` / ``cancelled``)
   removes the thread from ``_active_subagent_threads`` and restores normal
   inactivity watchdog once all children finish.
3. Turn completion, cancellation, and EOF clear ``_active_subagent_threads``.
4. ``_native_idle_protected`` prevents ``IDLE_TTL_S`` reaping for non-MASO
   transports (``keep_alive_when_idle=False``) when:
   - ``has_running_hub_subagents(tab_id)`` is ``True``, OR
   - ``transport.has_pending_background_work()`` returns ``True``, OR
   - ``_active_subagent_threads`` is non-empty.
5. Once all Hub subagents / background work finish and ``IDLE_TTL_S`` elapses
   with no subscribers, the non-MASO transport IS cleanly reaped (no leak).
6. Double-checked lock safety: if a Hub subagent starts right before
   ``_send_lock`` is acquired during an idle-reap check, the transport is NOT
   stopped.
7. ``_LegacyRuntimeDependencies.has_running_hub_subagents()`` returns ``False``
   when ``subagents._service is None`` without instantiating a service or
   touching disk, and reflects live running state via ``has_running_for_parent``.
"""

from __future__ import annotations

import asyncio
import importlib
import time
import weakref
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

import pytest

import claude_hub.services.agent_stream.tailer as tailer_module
import claude_hub.services.subagents as subagents_module
from claude_hub.models import (
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    WorkspaceSessionRole,
)
from claude_hub.models.subagent import SubagentTurnStatus
from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter
from claude_hub.services.agent_stream.cursor_cli_transcript import (
    CursorCliTranscriptAdapter,
)
from claude_hub.services.agent_stream.native import (
    ClaudeNativeSession,
    CodexNativeSession,
    CursorNativeSession,
    ProviderSession,
)
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.agent_stream.tailer import (
    SessionTailer,
    _LegacyRuntimeDependencies,
)
from claude_hub.services.subagents import (
    SubagentRuntime,
    SubagentService,
    set_subagent_service,
)


@pytest.fixture(autouse=True)
def _isolated_tailer_and_subagent_globals(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(tailer_module, "_TAILER_MANAGERS", weakref.WeakSet())
    monkeypatch.setattr(tailer_module, "_HARD_FAILED_SESSION_IDS", set())
    monkeypatch.setattr(tailer_module, "_DELETION_FENCED_SESSION_IDS", set())
    monkeypatch.setattr(tailer_module, "_PROVIDER_FENCED_SESSION_IDS", set())
    monkeypatch.setattr(tailer_module, "_RETIRING_TAILER_IDS", set())
    previous_service = subagents_module._service
    set_subagent_service(None)
    try:
        yield tmp_path
    finally:
        set_subagent_service(previous_service)


def _make_session(
    *,
    session_id: str = "sess-guard-1",
    tab_id: str = "tab-parent-1",
    agent_type: AgentType = AgentType.CODEX,
) -> ManagedSession:
    now = datetime.now(timezone.utc)
    return ManagedSession(
        id=session_id,
        workspace_id="ws-guard",
        tab_id=tab_id,
        role=WorkspaceSessionRole.WORKER,
        agent_type=agent_type,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="Guardrail Test",
        workspace_path="/tmp",
        tmux_session="inert",
        target=ExecutionTarget.LOCAL,
        solo_mode=False,
        created_at=now,
        updated_at=now,
    )


class _FakeTransport:
    """Minimal ProviderSession stand-in with controllable background-work hook."""

    def __init__(
        self,
        session: ManagedSession,
        *,
        eof_is_fatal: bool = True,
        keep_alive_when_idle: bool = False,
        active_thread_id: Optional[str] = "main-thread-1",
    ) -> None:
        self.session = session
        self._started = True
        self._handshake_complete = True
        self._records: asyncio.Queue[Any] = asyncio.Queue()
        self.eof_is_fatal = eof_is_fatal
        self.keep_alive_when_idle = keep_alive_when_idle
        self.goal_completion_requires_provider_event = False
        self.active_thread_id = active_thread_id
        self.pending_background_work = False
        self.stop_called = False
        self.cancel_called = False
        self.sent_messages: List[Tuple[str, List[bytes]]] = []
        self._turn_in_flight = False
        self._stdout_generation = 0
        self.exit_error: Optional[str] = None
        self.last_error: Optional[str] = None

    def has_pending_background_work(self) -> bool:
        return self.pending_background_work

    def accepts_notification(self, record: Dict[str, Any]) -> bool:
        return True

    def maybe_capture_conversation_id(self, record: Dict[str, Any]) -> None:
        pass

    async def start(self) -> None:
        self._started = True

    def _invalidate_stdout_stream(self) -> None:
        self._stdout_generation += 1

    async def stop(self) -> None:
        self.stop_called = True
        self._invalidate_stdout_stream()
        self._turn_in_flight = False

    async def cancel_active_turn(self) -> None:
        self.cancel_called = True
        self._invalidate_stdout_stream()
        self._turn_in_flight = False

    async def read_line(self) -> Optional[Dict[str, Any]]:
        item = await self._records.get()
        if isinstance(item, tuple):
            generation, record = item
            if generation != self._stdout_generation:
                return await self.read_line()
            return cast(Optional[Dict[str, Any]], record)
        return cast(Optional[Dict[str, Any]], item)

    async def send_message(self, text: str, images: List[bytes]) -> None:
        self._turn_in_flight = True
        self.sent_messages.append((text, images))

    async def answer_pending_question(
        self, answers: List[Dict[str, Any]], *, expected_call_id: Optional[str] = None
    ) -> bool:
        return False

    @property
    def turn_in_flight(self) -> bool:
        return self._turn_in_flight

    def acknowledge_turn_complete(self) -> None:
        if not self.eof_is_fatal:
            self._invalidate_stdout_stream()
        self._turn_in_flight = False

    def acknowledge_provider_turn_started(self) -> None:
        self._turn_in_flight = True


def _as_provider_session(transport: _FakeTransport) -> ProviderSession:
    return cast(ProviderSession, transport)


# ── 1. SessionCore base contract ────────────────────────────────────────────


def test_session_core_default_background_work_hook() -> None:
    for agent_type, cls in (
        (AgentType.CLAUDE, ClaudeNativeSession),
        (AgentType.CODEX, CodexNativeSession),
        (AgentType.CURSOR, CursorNativeSession),
    ):
        sess = _make_session(agent_type=agent_type)
        provider = cls(sess)
        assert provider.keep_alive_when_idle is False
        assert provider.has_pending_background_work() is False


# ── 2. Active & terminal subagent_lifecycle watchdog tracking ───────────────


@pytest.mark.asyncio
async def test_active_subagent_lifecycle_suppresses_inactivity_until_all_children_finish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async subagent spawn finishes its tool call immediately while child threads stay active.

    While any child thread is active in ``_active_subagent_threads``,
    ``STREAM_INACTIVITY_TIMEOUT_S`` must NOT reap the turn even when
    ``_active_tool_call_ids`` is empty. Once all child threads emit terminal
    lifecycle statuses, inactivity reaping resumes normally.
    """
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.02)
    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 0.0)
    monkeypatch.setattr(tailer_module, "_MIN_TURN_SILENCE_S", 0.05)

    session = _make_session(agent_type=AgentType.CODEX)
    store = AgentStreamStore(session.workspace_id, session.id)
    transport = _FakeTransport(session, eof_is_fatal=True, active_thread_id="parent-t")
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )

    queue = await tailer.subscribe()
    try:
        await tailer.send_message("delegate two subagents", [], client_turn_id="turn-sub-1")
        started = await asyncio.wait_for(queue.get(), timeout=0.5)
        assert started.type == AgentStreamEventType.TURN_STARTED

        # Spawn tool call starts and finishes immediately (async spawn pattern).
        transport._records.put_nowait(
            {
                "method": "item/started",
                "params": {
                    "threadId": "parent-t",
                    "item": {
                        "id": "call-spawn-1",
                        "type": "collabAgentToolCall",
                        "tool": "spawnAgent",
                        "receiverThreadIds": ["child-a", "child-b"],
                    },
                },
            }
        )
        transport._records.put_nowait(
            {
                "method": "item/completed",
                "params": {
                    "threadId": "parent-t",
                    "item": {
                        "id": "call-spawn-1",
                        "type": "collabAgentToolCall",
                        "tool": "spawnAgent",
                        "status": "completed",
                    },
                },
            }
        )
        # Child threads become active.
        transport._records.put_nowait(
            {
                "method": "turn/started",
                "params": {"threadId": "child-a", "turn": {"id": "ct-1"}},
            }
        )
        transport._records.put_nowait(
            {
                "method": "turn/started",
                "params": {"threadId": "child-b", "turn": {"id": "ct-2"}},
            }
        )

        # Drain normalized events until both children are registered.
        deadline = time.monotonic() + 1.0
        while tailer._active_subagent_threads != {"child-a", "child-b"}:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)

        # Spawn tool call itself is already completed!
        assert tailer._active_tool_call_ids == set()
        assert tailer._waiting_for_external_activity() is True

        # Back-date last_event_at well past STREAM_INACTIVITY_TIMEOUT_S.
        tailer._last_event_at = time.monotonic() - 1200.0
        await asyncio.sleep(0.12)
        assert transport.turn_in_flight is True
        assert transport.stop_called is False
        assert tailer.is_running() is True

        # Complete child-a; child-b is still active -> still protected.
        transport._records.put_nowait(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "child-a",
                    "turn": {"id": "ct-1", "status": "completed"},
                },
            }
        )
        deadline = time.monotonic() + 1.0
        while tailer._active_subagent_threads != {"child-b"}:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)

        tailer._last_event_at = time.monotonic() - 1200.0
        await asyncio.sleep(0.1)
        assert transport.turn_in_flight is True
        assert transport.stop_called is False

        # Fail child-b -> all children terminal -> inactivity watchdog re-engages!
        transport._records.put_nowait(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "child-b",
                    "turn": {"id": "ct-2", "status": "failed"},
                },
            }
        )
        deadline = time.monotonic() + 1.0
        while tailer._active_subagent_threads:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)

        assert tailer._waiting_for_external_activity() is False
        tailer._last_event_at = time.monotonic() - 1200.0

        deadline = time.monotonic() + 1.5
        while not transport.stop_called and time.monotonic() < deadline:
            await asyncio.sleep(0.02)

        assert transport.stop_called is True
        assert transport.turn_in_flight is False
        page = await store.read_since(-1, limit=50)
        assert page.events[-1].type == AgentStreamEventType.TURN_COMPLETED
        assert page.events[-1].payload["status"] == "cancelled"
    finally:
        await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["completed", "failed", "cancelled"])
async def test_cursor_acp_subagent_lifecycle_tracks_active_and_terminal_states(
    terminal_status: str,
) -> None:
    """Cursor ACP ``subagent_spawned`` / ``subagent_state_changed`` updates watchdog state."""
    session = _make_session(agent_type=AgentType.CURSOR)
    store = AgentStreamStore(session.workspace_id, session.id)
    transport = _FakeTransport(session, eof_is_fatal=True, active_thread_id=None)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CursorCliTranscriptAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("cursor acp subagent", [], client_turn_id="turn-acp-1")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        transport._records.put_nowait(
            {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "subagent_spawned",
                        "subagentSessionId": "acp-child-1",
                        "name": "Explorer",
                    }
                },
            }
        )
        deadline = time.monotonic() + 1.0
        while "acp-child-1" not in tailer._active_subagent_threads:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        assert tailer._waiting_for_external_activity() is True

        raw_state = "disconnected" if terminal_status == "cancelled" else terminal_status
        transport._records.put_nowait(
            {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "subagent_state_update",
                        "subagentSessionId": "acp-child-1",
                        "state": raw_state,
                    }
                },
            }
        )
        deadline = time.monotonic() + 1.0
        while tailer._active_subagent_threads:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        assert tailer._waiting_for_external_activity() is False
    finally:
        await tailer.stop()


async def test_hard_liveness_timeout_remains_enforced_with_active_subagent_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outer fail-safe (ACTIVE_TURN_HARD_LIVENESS_TIMEOUT_S) is NOT suppressed by stuck subagents."""
    monkeypatch.setattr(tailer_module, "ACTIVE_TURN_HARD_LIVENESS_TIMEOUT_S", 10.0)
    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 1.0)

    session = _make_session(agent_type=AgentType.CODEX)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(_FakeTransport(session)),
    )
    tailer._active_subagent_threads.add("wedged-child")
    tailer._last_event_at = time.monotonic() - 20.0

    # Stream inactivity is suppressed, but hard liveness still expires!
    assert tailer._stream_inactive() is False
    assert tailer._turn_hard_liveness_expired() is True


# ── 3. Cleanup of _active_subagent_threads on turn boundaries ───────────────


@pytest.mark.asyncio
async def test_turn_completion_cancellation_and_eof_clear_active_subagent_threads() -> None:
    # (a) Turn completion clears _active_subagent_threads
    session_a = _make_session(session_id="sess-clear-a", agent_type=AgentType.CODEX)
    transport_a = _FakeTransport(session_a, eof_is_fatal=True, active_thread_id="main-a")
    tailer_a = SessionTailer(
        workspace_id=session_a.workspace_id,
        session_id=session_a.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session_a,
        native_transport=_as_provider_session(transport_a),
    )
    q_a = await tailer_a.subscribe()
    try:
        await tailer_a.send_message("hello", [], client_turn_id="turn-a")
        await asyncio.wait_for(q_a.get(), timeout=0.5)
        tailer_a._active_subagent_threads.add("orphan-child-a")
        transport_a._records.put_nowait(
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "main-a", "itemId": "m1", "delta": "done"},
            }
        )
        transport_a._records.put_nowait(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "main-a",
                    "turn": {"id": "t1", "status": "completed"},
                },
            }
        )
        deadline = time.monotonic() + 1.0
        while tailer_a._active_turn_id is not None:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        assert tailer_a._active_subagent_threads == set()
    finally:
        await tailer_a.stop()

    # (b) Turn cancellation clears _active_subagent_threads
    session_b = _make_session(session_id="sess-clear-b", agent_type=AgentType.CODEX)
    transport_b = _FakeTransport(session_b, eof_is_fatal=True, active_thread_id="main-b")
    tailer_b = SessionTailer(
        workspace_id=session_b.workspace_id,
        session_id=session_b.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session_b,
        native_transport=_as_provider_session(transport_b),
    )
    q_b = await tailer_b.subscribe()
    try:
        await tailer_b.send_message("cancel me", [], client_turn_id="turn-b")
        await asyncio.wait_for(q_b.get(), timeout=0.5)
        tailer_b._active_subagent_threads.add("orphan-child-b")
        cancelled = await tailer_b.cancel_turn("turn-b")
        assert cancelled is True
        assert tailer_b._active_subagent_threads == set()
    finally:
        await tailer_b.stop()

    # (c) One-shot EOF failure clears _active_subagent_threads
    session_c = _make_session(session_id="sess-clear-c", agent_type=AgentType.CLAUDE)
    transport_c = _FakeTransport(session_c, eof_is_fatal=False, active_thread_id=None)
    tailer_c = SessionTailer(
        workspace_id=session_c.workspace_id,
        session_id=session_c.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session_c,
        native_transport=_as_provider_session(transport_c),
    )
    q_c = await tailer_c.subscribe()
    try:
        await tailer_c.send_message("eof fail", [], client_turn_id="turn-c")
        await asyncio.wait_for(q_c.get(), timeout=0.5)
        tailer_c._active_subagent_threads.add("orphan-child-c")
        transport_c.exit_error = "process exited with code 1"
        transport_c._records.put_nowait(None)
        deadline = time.monotonic() + 1.0
        while tailer_c._active_turn_id is not None:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        assert tailer_c._active_subagent_threads == set()
    finally:
        await tailer_c.stop()

    # (d) Fatal persistent EOF clears _active_subagent_threads
    session_d = _make_session(session_id="sess-clear-d", agent_type=AgentType.CODEX)
    transport_d = _FakeTransport(session_d, eof_is_fatal=True, active_thread_id="main-d")
    tailer_d = SessionTailer(
        workspace_id=session_d.workspace_id,
        session_id=session_d.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session_d,
        native_transport=_as_provider_session(transport_d),
    )
    q_d = await tailer_d.subscribe()
    try:
        await tailer_d.send_message("fatal eof", [], client_turn_id="turn-d")
        await asyncio.wait_for(q_d.get(), timeout=0.5)
        tailer_d._active_subagent_threads.add("orphan-child-d")
        tailer_d._active_tool_call_origins["tc-orphan"] = ("turn-d", 1)
        transport_d._records.put_nowait(None)
        deadline = time.monotonic() + 1.0
        while not tailer_d.hard_failed:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        assert tailer_d._active_subagent_threads == set()
        assert tailer_d._active_tool_call_origins == {}
    finally:
        await tailer_d.stop()


# ── 4 & 5. Generalized Idle-Reap Protection and Clean Reap When Done ────────


class _FakeSubagentServiceForGuardrails:
    """Controllable lightweight service matching SubagentService's query contract."""

    def __init__(self) -> None:
        self.running_parents: set[str] = set()

    def has_running_for_parent(self, parent_tab_id: str) -> bool:
        return parent_tab_id in self.running_parents


@pytest.mark.asyncio
async def test_idle_reap_protected_by_hub_subagents_then_reaps_cleanly_when_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-MASO transport stays alive past IDLE_TTL_S while a Hub subagent runs,
    then reaps cleanly once the Hub subagent finishes (no process leak)."""
    monkeypatch.setattr(tailer_module, "IDLE_TTL_S", 0.0)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.015)

    fake_subagents = _FakeSubagentServiceForGuardrails()
    fake_subagents.running_parents.add("tab-parent-hub")
    set_subagent_service(cast(SubagentService, fake_subagents))

    session = _make_session(tab_id="tab-parent-hub", agent_type=AgentType.CODEX)
    transport = _FakeTransport(session, eof_is_fatal=True, keep_alive_when_idle=False)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )

    q = await tailer.subscribe()
    tailer.unsubscribe(q)
    tailer._last_subscriber_at = time.monotonic() - 600.0

    # Wait across multiple poll ticks: must NOT reap while Hub subagent is running.
    await asyncio.sleep(0.1)
    assert transport.stop_called is False
    assert tailer.is_running() is True

    # Once the Hub subagent finishes, the next idle tick MUST reap cleanly.
    fake_subagents.running_parents.clear()
    deadline = time.monotonic() + 1.5
    while not transport.stop_called and time.monotonic() < deadline:
        await asyncio.sleep(0.015)

    assert transport.stop_called is True
    assert tailer.is_running() is False


@pytest.mark.asyncio
async def test_idle_reap_protected_by_provider_background_work_and_active_subthreads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-MASO transport stays alive while ``has_pending_background_work()`` or
    ``_active_subagent_threads`` is truthy, then reaps once cleared."""
    monkeypatch.setattr(tailer_module, "IDLE_TTL_S", 0.0)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.015)

    session = _make_session(tab_id="tab-bg-work", agent_type=AgentType.CURSOR)
    transport = _FakeTransport(session, eof_is_fatal=True, keep_alive_when_idle=False)
    transport.pending_background_work = True
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CursorCliTranscriptAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )

    q = await tailer.subscribe()
    tailer.unsubscribe(q)
    tailer._last_subscriber_at = time.monotonic() - 600.0

    # Protected by transport.has_pending_background_work()
    await asyncio.sleep(0.08)
    assert transport.stop_called is False
    assert tailer.is_running() is True

    # Hand off protection to _active_subagent_threads before clearing pending_background_work
    tailer._active_subagent_threads.add("bg-native-child")
    transport.pending_background_work = False
    await asyncio.sleep(0.08)
    assert transport.stop_called is False
    assert tailer.is_running() is True

    # Clear _active_subagent_threads -> now unprotected -> reaped cleanly!
    tailer._active_subagent_threads.clear()
    deadline = time.monotonic() + 1.5
    while not transport.stop_called and time.monotonic() < deadline:
        await asyncio.sleep(0.015)

    assert transport.stop_called is True
    assert tailer.is_running() is False


# ── 6. Double-checked lock safety on idle reap ──────────────────────────────


@pytest.mark.asyncio
async def test_idle_reap_double_check_under_send_lock_respects_newly_started_subagent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a Hub subagent becomes active while ``_run_native`` waits for ``_send_lock``
    on the idle-reap path, the inner re-check must abort the reap and keep the transport.
    """
    monkeypatch.setattr(tailer_module, "IDLE_TTL_S", 0.0)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.02)

    fake_subagents = _FakeSubagentServiceForGuardrails()
    set_subagent_service(cast(SubagentService, fake_subagents))

    session = _make_session(tab_id="tab-race-parent", agent_type=AgentType.CODEX)
    transport = _FakeTransport(session, eof_is_fatal=True, keep_alive_when_idle=False)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )

    outer_checked = asyncio.Event()
    original_has_running = _LegacyRuntimeDependencies.has_running_hub_subagents

    def _signaling_has_running(self: _LegacyRuntimeDependencies, tab_id: str) -> bool:
        result = original_has_running(self, tab_id)
        if tab_id == "tab-race-parent" and not result:
            outer_checked.set()
        return result

    monkeypatch.setattr(
        _LegacyRuntimeDependencies, "has_running_hub_subagents", _signaling_has_running
    )

    # Start the consumer while subscribed, then acquire _send_lock and unsubscribe
    # so _run_native passes the outer check (False) and blocks on _send_lock.
    q = await tailer.subscribe()
    await asyncio.sleep(0.02)

    async with tailer._send_lock:
        tailer.unsubscribe(q)
        tailer._last_subscriber_at = time.monotonic() - 600.0
        # Let _run_native hit the outer check (returns False) and block on _send_lock.
        await asyncio.wait_for(outer_checked.wait(), timeout=1.0)
        await asyncio.sleep(0.01)
        # Subagent starts BEFORE _send_lock is released to _run_native!
        fake_subagents.running_parents.add("tab-race-parent")

    # Give _run_native time to acquire _send_lock and run the inner re-check.
    await asyncio.sleep(0.08)
    assert transport.stop_called is False
    assert tailer.is_running() is True

    # Cleanup: once subagent finishes, it reaps normally.
    fake_subagents.running_parents.clear()
    deadline = time.monotonic() + 1.5
    while not transport.stop_called and time.monotonic() < deadline:
        await asyncio.sleep(0.015)
    assert transport.stop_called is True


# ── 7. _LegacyRuntimeDependencies.has_running_hub_subagents contract ────────


@pytest.mark.asyncio
async def test_legacy_deps_has_running_hub_subagents_side_effect_free_and_accurate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps = _LegacyRuntimeDependencies()

    # 1. When _service is None: returns False without instantiating or touching disk.
    set_subagent_service(None)
    state_file = tmp_path / "subagents.json"
    monkeypatch.setattr(subagents_module, "subagent_state_path", lambda: state_file)
    assert deps.has_running_hub_subagents("") is False
    assert deps.has_running_hub_subagents("tab-1") is False
    assert subagents_module._service is None
    assert not state_file.exists()

    # 2. With a real SubagentService installed via set_subagent_service:
    gate = asyncio.Event()

    async def _run_turn(
        tab_id: str,
        text: str,
        turn_id: str,
        visible: str,
        timeout: float,
        *,
        deadline_controller: Any = None,
    ) -> str:
        await gate.wait()
        return "subagent finished"

    tabs: Dict[str, Any] = {
        "parent-real": SimpleNamespace(
            id="parent-real",
            name="Parent Chat",
            cwd=str(tmp_path),
            archived=False,
            solo_mode=True,
            subagent_id=None,
            parent_tab_id=None,
            last_viewed_at=None,
        )
    }
    counter = 0

    async def _create_tab(**kwargs: Any) -> Any:
        nonlocal counter
        counter += 1
        tid = f"child-tab-{counter}"
        tab = SimpleNamespace(
            id=tid,
            name=tid,
            cwd=kwargs["cwd"],
            archived=False,
            subagent_id=kwargs.get("subagent_id"),
            parent_tab_id=kwargs.get("parent_tab_id"),
            last_viewed_at=None,
        )
        tabs[tid] = tab
        return tab

    async def _archive_tab(tid: str) -> None:
        if tid in tabs:
            tabs[tid].archived = True

    runtime = SubagentRuntime(
        create_tab=_create_tab,
        run_turn=_run_turn,
        archive_tab=_archive_tab,
        get_tab=tabs.get,
        list_tabs=lambda: list(tabs.values()),
        resolve_env=lambda preset, env: dict(env),
        resolve_workspace=lambda parent, cwd: None,
    )
    service = SubagentService(state_file, runtime, archive_grace_seconds=0.0)
    await service.start()
    set_subagent_service(service)
    try:
        assert deps.has_running_hub_subagents("parent-real") is False

        from claude_hub.models.subagent import SubagentCreate

        record, turn = await service.create(
            SubagentCreate(
                prompt="check status",
                agent_type=AgentType.CLAUDE,
                cwd=str(tmp_path),
                parent_tab_id="parent-real",
            )
        )
        assert turn.status == SubagentTurnStatus.RUNNING
        assert deps.has_running_hub_subagents("parent-real") is True
        assert deps.has_running_hub_subagents("other-parent") is False

        gate.set()
        finished_record, finished_turn = await service.wait_turn(
            record.id, turn.turn_id, wait_seconds=2.0
        )
        assert finished_turn.status == SubagentTurnStatus.COMPLETED
        assert deps.has_running_hub_subagents("parent-real") is False
    finally:
        await service.stop()
        set_subagent_service(None)


# ── 8. Persistent Claude Idle-Process Reap Protection ────────────────────────


@pytest.mark.asyncio
async def test_persistent_claude_idle_process_reap_deferred_while_subagents_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persistent Claude's 240s process-level idle reap must skip work before TTL,
    defer while Hub subagents (or provider background work) are active, then reap
    cleanly once they finish — both on ClaudeNativeSession and via native_consumer."""
    fake_subagents = _FakeSubagentServiceForGuardrails()
    fake_subagents.running_parents.add("tab-claude-persist")
    set_subagent_service(cast(SubagentService, fake_subagents))

    session = _make_session(
        session_id="sess-claude-persist",
        tab_id="tab-claude-persist",
        agent_type=AgentType.CLAUDE,
    )
    claude_transport = ClaudeNativeSession(session)
    terminated = False

    async def _fake_terminate(**_: Any) -> None:
        nonlocal terminated
        terminated = True
        claude_transport._process = None

    monkeypatch.setattr(claude_transport, "_terminate_process", _fake_terminate)
    claude_transport._process = cast(Any, SimpleNamespace(returncode=None))
    claude_transport._idle_since = 0.0
    claude_transport.idle_process_ttl_s = 10.0

    # (a) Before TTL elapses, idle_process_reap_due() short-circuits O(1) without touching subagents.
    assert claude_transport.idle_process_reap_due(now=5.0) is False
    assert await claude_transport.reap_idle_process_if_expired(now=5.0) is False
    assert claude_transport.idle_process_reap_due(now=50.0) is True

    # (b) Direct ClaudeSession reap is deferred while Hub subagent is running.
    reaped = await claude_transport.reap_idle_process_if_expired(now=50.0)
    assert reaped is False
    assert terminated is False
    assert claude_transport._idle_since == 0.0

    # (c) Direct reap is also deferred when has_pending_background_work() is True.
    fake_subagents.running_parents.clear()
    monkeypatch.setattr(claude_transport, "has_pending_background_work", lambda: True)
    assert await claude_transport.reap_idle_process_if_expired(now=50.0) is False
    assert terminated is False

    # (d) Once both clear, ClaudeSession reaps cleanly using the preserved _idle_since.
    monkeypatch.setattr(claude_transport, "has_pending_background_work", lambda: False)
    assert await claude_transport.reap_idle_process_if_expired(now=50.0) is True
    assert terminated is True

    # (e) native_consumer skips reap while idle_process_reap_due() is False or protected.
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.015)
    monkeypatch.setattr(tailer_module, "IDLE_TTL_S", 3600.0)
    fake_subagents.running_parents.add("tab-claude-persist")
    reap_calls = 0

    class _ReapAwareTransport(_FakeTransport):
        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess, eof_is_fatal=False, keep_alive_when_idle=False)
            self.reap_due = False

        def idle_process_reap_due(self) -> bool:
            return self.reap_due

        async def reap_idle_process_if_expired(self) -> bool:
            nonlocal reap_calls
            reap_calls += 1
            return True

    transport = _ReapAwareTransport(session)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    q = await tailer.subscribe()
    try:
        # Not yet due AND protected: must never reap.
        await asyncio.sleep(0.06)
        assert reap_calls == 0

        # Still not due even after subagents finish: must stay O(1) skipped.
        fake_subagents.running_parents.clear()
        await asyncio.sleep(0.06)
        assert reap_calls == 0

        # Due while protected: must defer.
        fake_subagents.running_parents.add("tab-claude-persist")
        transport.reap_due = True
        await asyncio.sleep(0.06)
        assert reap_calls == 0

        # Due and unprotected: reaps cleanly.
        fake_subagents.running_parents.clear()
        deadline = time.monotonic() + 1.5
        while reap_calls == 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.015)
        assert reap_calls >= 1
    finally:
        tailer.unsubscribe(q)
        await tailer.stop()


# ── 9. Active-Turn EOF Recovery Guarded Against Active Subagent Threads ──────


@pytest.mark.asyncio
async def test_active_eof_recovery_skipped_when_native_subagent_threads_active() -> None:
    """Clean EOF must NOT blindly replay an active turn if native subagent
    threads have already started in that turn."""
    session = _make_session(
        session_id="sess-eof-subthread",
        tab_id="tab-eof-subthread",
        agent_type=AgentType.CLAUDE,
    )
    recover_calls = 0

    class _RecoverableTransport(_FakeTransport):
        async def recover_active_turn_after_eof(self) -> bool:
            nonlocal recover_calls
            recover_calls += 1
            return True

    transport = _RecoverableTransport(session, eof_is_fatal=False, active_thread_id=None)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    q = await tailer.subscribe()
    try:
        await tailer.send_message("spawn worker", [], client_turn_id="turn-eof-sub")
        await asyncio.wait_for(q.get(), timeout=0.5)
        tailer._active_subagent_threads.add("child-thread-eof")
        transport.exit_error = "unexpected eof"
        transport._records.put_nowait(None)

        deadline = time.monotonic() + 1.5
        while tailer._active_turn_id is not None:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)

        assert recover_calls == 0
        assert tailer._active_subagent_threads == set()
    finally:
        tailer.unsubscribe(q)
        await tailer.stop()


# ── 10. Native Active Steering Preserves / Fallback Clears Subagent Threads ──


@pytest.mark.asyncio
async def test_active_steering_preserves_subagent_threads_and_fallback_clears_them() -> None:
    """In-turn native steering keeps _active_subagent_threads intact, whereas
    steering fallback via cancel_active_turn clears stale subagent threads."""
    session = _make_session(
        session_id="sess-steer-subthread",
        tab_id="tab-steer-subthread",
        agent_type=AgentType.CODEX,
    )

    class _SteerableTransport(_FakeTransport):
        supports_active_steering = True

        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess, eof_is_fatal=True, active_thread_id="main-steer")
            self.steer_should_succeed = True
            self.steered_texts: List[str] = []

        async def steer_active_turn(self, text: str, images: Optional[List[bytes]] = None) -> bool:
            self.steered_texts.append(text)
            return self.steer_should_succeed

    transport = _SteerableTransport(session)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    q = await tailer.subscribe()
    try:
        await tailer.send_message("initial prompt", [], client_turn_id="turn-steer-1")
        await asyncio.wait_for(q.get(), timeout=0.5)
        tailer._active_subagent_threads.add("child-steer-alive")

        # (a) Successful native steering preserves the live subagent thread.
        await tailer.send_message(
            "focus on auth module",
            [],
            client_turn_id="turn-steer-2",
            delivery="steer",
        )
        assert transport.steered_texts == ["focus on auth module"]
        assert tailer._active_subagent_threads == {"child-steer-alive"}

        # (b) Rejected native steering falls back to cancel_active_turn and clears it.
        transport.steer_should_succeed = False
        await tailer.send_message(
            "switch task completely",
            [],
            client_turn_id="turn-steer-3",
            delivery="steer",
        )
        assert transport.cancel_called is True
        assert tailer._active_subagent_threads == set()
    finally:
        tailer.unsubscribe(q)
        await tailer.stop()


# ── 11. Unified ProviderSession.can_steer_in_place() Across All Providers ────


def test_unified_provider_session_can_steer_in_place_contract() -> None:
    """Verify ProviderSession.can_steer_in_place() across MASO, Codex, Claude,
    Cursor, TraeX, and Antigravity without cross-layer private getattr leaks."""
    from claude_hub.services.agent_stream.maso_http import MasoHttpSession
    from claude_hub.services.agent_stream.native import (
        AntigravityNativeSession,
        TraexNativeSession,
    )

    # (a) Non-steerable providers always return False even when turn_in_flight is True.
    for agent_type, cls in (
        (AgentType.CURSOR, CursorNativeSession),
        (AgentType.TRAEX, TraexNativeSession),
        (AgentType.ANTIGRAVITY, AntigravityNativeSession),
    ):
        sess = _make_session(agent_type=agent_type)
        provider = cls(sess)
        provider._turn_in_flight = True
        assert provider.supports_active_steering is False
        assert provider.can_steer_in_place() is False

    # (b) CodexNativeSession requires started, live process, thread_id, provider_turn_id,
    #     turn_in_flight, and no _pending_questions.
    codex_sess = _make_session(agent_type=AgentType.CODEX)
    codex = CodexNativeSession(codex_sess)
    assert codex.can_steer_in_place() is False
    codex._started = True
    codex._process = cast(Any, SimpleNamespace(returncode=None))
    codex._turn_in_flight = True
    codex._thread_id = "thread-codex-1"
    assert codex.can_steer_in_place() is False  # missing _provider_turn_id
    codex._provider_turn_id = "pturn-codex-1"
    assert codex.can_steer_in_place() is True
    codex._pending_questions["call-q1"] = {"request_id": "req-1"}
    assert codex.can_steer_in_place() is False  # blocked by pending question
    codex._pending_questions.clear()
    assert codex.can_steer_in_place() is True

    # (c) ClaudeNativeSession requires turn_in_flight and a reusable persistent process
    #     (or active _eof_recovery_task).
    claude_sess = _make_session(agent_type=AgentType.CLAUDE)
    claude = ClaudeNativeSession(claude_sess)
    claude._turn_in_flight = True
    assert claude.can_steer_in_place() is False
    claude._started = True
    claude._persistent_stream_initialized = True
    claude._reader_task = cast(Any, SimpleNamespace(done=lambda: False))
    claude._process = cast(
        Any,
        SimpleNamespace(
            returncode=None,
            stdin=SimpleNamespace(is_closing=lambda: False),
        ),
    )
    assert claude.can_steer_in_place() is True
    claude._process = cast(Any, SimpleNamespace(returncode=1, stdin=None))
    assert claude.can_steer_in_place() is False

    # (d) MasoHttpSession checks verified conversation, live reader_task, no abort/uncertainty,
    #     and allows in-place steer when a subagent has a confirmation or no root confirmation.
    maso_sess = _make_session(agent_type=AgentType.MASO)
    maso = MasoHttpSession(maso_sess)
    maso._turn_in_flight = True
    maso._conversation_id = "conv-maso-1"
    maso._conversation_id_verified = True
    maso._reader_task = cast(Any, SimpleNamespace(done=lambda: False))
    maso._root_agent_id = "main"
    assert maso.can_steer_in_place() is True
    # Root confirmation with no active subagents -> False
    maso._pending_confirmations = {"call-root": "main"}
    maso._active_agents = {"main"}
    assert maso.can_steer_in_place() is False
    # Active child subagent -> True even with pending confirmation
    maso._active_agents = {"main", "worker-1"}
    assert maso.can_steer_in_place() is True


# ── 12. Cursor ACP Cancelled Turn Retires Subagents Against Late Leaks ───────


def test_cursor_acp_cancelled_turn_retires_subagents_and_drops_trailing_updates() -> None:
    """When a Cursor ACP turn with a spawned native subagent is cancelled on steer,
    clear_turn_state retires that subagent session ID so late trailing chunks or
    state updates cannot leak into the next turn and resurrect a running subthread."""
    adapter = CursorCliTranscriptAdapter()
    ctx1 = tailer_module.NormalizeContext(
        session_id="sess-cursor-acp",
        tab_id="tab-cursor-acp",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-1",
        main_thread_id="acp-main",
    )
    spawned = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "acp-main",
                "update": {
                    "sessionUpdate": "subagent_spawned",
                    "subagentSessionId": "acp-child-stale",
                    "name": "Explorer",
                },
            },
        },
        ctx1,
    )
    assert len(spawned) == 1
    assert spawned[0].payload["subagent_status"] == "active"

    # Turn 1 is cancelled on steer -> clear_turn_state retires acp-child-stale.
    adapter.clear_turn_state(ctx1)

    ctx2 = tailer_module.NormalizeContext(
        session_id="sess-cursor-acp",
        tab_id="tab-cursor-acp",
        agent_type=AgentType.CURSOR,
        run_epoch=2,
        turn_id="turn-2",
        main_thread_id="acp-main",
    )
    late_chunk = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "acp-child-stale",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"text": "ghost output from cancelled turn"},
                },
            },
        },
        ctx2,
    )
    assert late_chunk == []

    late_state = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "acp-main",
                "update": {
                    "sessionUpdate": "subagent_state_update",
                    "subagentSessionId": "acp-child-stale",
                    "state": "active",
                },
            },
        },
        ctx2,
    )
    assert late_state == []


# ── 13. Pre-Steer Readiness Prevents False Steered Edge When Not Steerable ───


@pytest.mark.asyncio
async def test_steer_when_can_steer_in_place_false_cancels_cleanly_without_steered_flag() -> None:
    """When a transport statically supports active steering (e.g. Codex/Claude/MASO)
    but can_steer_in_place() is False at runtime (e.g. pending question on Codex),
    send_message(delivery='steer') must take the cancel-and-resend path directly,
    emit TURN_COMPLETED(status='cancelled') WITHOUT steered=True, and clear
    _active_subagent_threads."""
    session = _make_session(
        session_id="sess-codex-blocked-steer",
        tab_id="tab-codex-blocked-steer",
        agent_type=AgentType.CODEX,
    )

    class _RuntimeBlockedSteerTransport(_FakeTransport):
        supports_active_steering = True

        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess, eof_is_fatal=True, active_thread_id="main-b")
            self.steer_called = False

        def can_steer_in_place(self) -> bool:
            return False

        async def steer_active_turn(self, text: str, images: Optional[List[bytes]] = None) -> bool:
            self.steer_called = True
            return False

    transport = _RuntimeBlockedSteerTransport(session)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    q = await tailer.subscribe()
    try:
        await tailer.send_message("turn 1 prompt", [], client_turn_id="turn-1")
        await asyncio.wait_for(q.get(), timeout=0.5)
        tailer._active_subagent_threads.add("child-from-turn-1")

        await tailer.send_message(
            "turn 2 steer",
            [],
            client_turn_id="turn-2",
            delivery="steer",
        )
        assert transport.steer_called is False
        assert transport.cancel_called is True
        assert tailer._active_subagent_threads == set()

        page = await store.read_since(-1, limit=20)
        turn1_completed = next(
            ev
            for ev in page.events
            if ev.type == AgentStreamEventType.TURN_COMPLETED and ev.turn_id == "turn-1"
        )
        assert turn1_completed.payload.get("status") == "cancelled"
        assert turn1_completed.payload.get("steered") is not True
    finally:
        tailer.unsubscribe(q)
        await tailer.stop()


# ── 14. TraeX Cancel Active Turn Queue Filtering & Goal Notification Safety ──


@pytest.mark.asyncio
async def test_traex_cancel_active_turn_preserves_goal_notifications_and_filters_discarded() -> (
    None
):
    """TraexSession.cancel_active_turn must use accepts_notification() when
    draining _notification_queue so thread/goal/updated notifications carrying
    the cancelled turnId are preserved while stale deltas from earlier discarded
    turns are filtered out, and _discarded_provider_turn_ids has no duplicates."""
    from claude_hub.services.agent_stream.native import TraexNativeSession

    session = _make_session(
        session_id="sess-traex-cancel-q",
        tab_id="tab-traex-cancel-q",
        agent_type=AgentType.TRAEX,
    )
    traex = TraexNativeSession(session)
    traex._started = True
    traex._thread_id = "traex-main"
    traex._provider_turn_id = "traex-turn-2"
    traex._turn_in_flight = True
    traex._discarded_provider_turn_ids.extend(["traex-turn-1", "traex-turn-2"])

    # Enqueue:
    # 1) stale delta from earlier discarded turn traex-turn-1 -> must be dropped
    # 2) thread/goal/updated carrying turnId=traex-turn-2 -> must be retained!
    # 3) turn/completed for traex-turn-2 -> must be dropped AND set _interrupted
    traex._notification_queue.put_nowait(
        {
            "method": "item/agentMessage/delta",
            "params": {"threadId": "traex-main", "turnId": "traex-turn-1", "delta": "old"},
        }
    )
    goal_notif = {
        "method": "thread/goal/updated",
        "params": {
            "threadId": "traex-main",
            "turnId": "traex-turn-2",
            "goal": {"status": "active", "objective": "Stay visible"},
        },
    }
    traex._notification_queue.put_nowait(goal_notif)
    traex._notification_queue.put_nowait(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "traex-main",
                "turn": {"id": "traex-turn-2", "status": "interrupted"},
            },
        }
    )

    await traex.cancel_active_turn()
    assert traex._discarded_provider_turn_ids.count("traex-turn-2") == 1
    assert traex._interrupted.is_set()
    remaining = []
    while not traex._notification_queue.empty():
        remaining.append(traex._notification_queue.get_nowait())
    assert remaining == [goal_notif]


# ── 15. Wind-Down Notice Never Cancels or Renames the Running Turn ───────────


@pytest.mark.asyncio
async def test_nudge_active_turn_delivers_in_place_without_touching_turn_identity() -> None:
    """The time-budget notice is guidance inside the same turn, not a new turn."""
    session = _make_session(
        session_id="sess-nudge-ok",
        tab_id="tab-nudge-ok",
        agent_type=AgentType.CODEX,
    )

    class _NudgeableTransport(_FakeTransport):
        supports_active_steering = True

        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess, eof_is_fatal=True, active_thread_id="main-n")
            self.steered_texts: List[str] = []

        async def steer_active_turn(self, text: str, images: Optional[List[bytes]] = None) -> bool:
            self.steered_texts.append(text)
            return True

    transport = _NudgeableTransport(session)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    q = await tailer.subscribe()
    try:
        await tailer.send_message("initial prompt", [], client_turn_id="turn-1")
        await asyncio.wait_for(q.get(), timeout=0.5)
        assert await tailer.nudge_active_turn("wrap up", "turn-1") is True
        assert transport.steered_texts == ["wrap up"]
        assert transport.cancel_called is False
        assert tailer._active_turn_id == "turn-1"
        page = await store.read_since(-1, limit=20)
        assert not [
            ev
            for ev in page.events
            if ev.type == AgentStreamEventType.TURN_COMPLETED and ev.turn_id == "turn-1"
        ]
    finally:
        tailer.unsubscribe(q)
        await tailer.stop()


@pytest.mark.asyncio
async def test_nudge_active_turn_refuses_when_not_in_place_or_not_the_active_turn() -> None:
    session = _make_session(
        session_id="sess-nudge-refused",
        tab_id="tab-nudge-refused",
        agent_type=AgentType.CODEX,
    )

    class _RejectingTransport(_FakeTransport):
        supports_active_steering = True

        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess, eof_is_fatal=True, active_thread_id="main-x")
            self.steered_texts: List[str] = []

        def can_steer_in_place(self) -> bool:
            return False

        async def steer_active_turn(self, text: str, images: Optional[List[bytes]] = None) -> bool:
            self.steered_texts.append(text)
            return False

    transport = _RejectingTransport(session)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    q = await tailer.subscribe()
    try:
        await tailer.send_message("initial prompt", [], client_turn_id="turn-1")
        await asyncio.wait_for(q.get(), timeout=0.5)
        assert await tailer.nudge_active_turn("wrap up", "turn-1") is False
        assert await tailer.nudge_active_turn("wrap up", "other-turn") is False
        assert transport.steered_texts == []
        assert transport.cancel_called is False
        assert tailer._active_turn_id == "turn-1"
    finally:
        tailer.unsubscribe(q)
        await tailer.stop()
