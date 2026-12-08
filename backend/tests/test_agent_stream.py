"""Focused tests for the structured observation plane (Layer B).

Covers redaction, the append-only store, the adapter registry (including the
Cursor fail-closed contract), and the Claude/Codex line normalizers.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from claude_hub.models import (
    AgentRuntimeStatus,
    AgentStreamEvent,
    AgentStreamEventPage,
    AgentStreamEventType,
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    StreamCapabilities,
    StreamModeOption,
    User,
    WorkspaceSessionRole,
)
from claude_hub.services import workspace_manager
from claude_hub.services.agent_stream import (
    get_adapter,
    get_adapter_for_session,
    redact_event,
    supports_structured,
)
from claude_hub.services.agent_stream.base import (
    AgentStreamAdapter,
    NormalizeContext,
    SnapshotRecord,
    TranscriptSnapshot,
)
from claude_hub.services.agent_stream.native import ProviderSession
from claude_hub.services.agent_stream.redaction import (
    MAX_CHAT_TEXT_CHARS,
    MAX_FIELD_CHARS,
)
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.agent_stream.tailer import (
    ExternalTurnRetirement,
    SessionTailer,
    TailerManager,
)

# ── redaction ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_completion_observer_releases_scheduled_queue_when_goal_observer_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The independent Goal lifecycle cannot strand a scheduled Chat run."""
    from claude_hub.api import agent_stream as agent_stream_api
    from claude_hub.services import goal_run as goal_run_service

    goal_manager = SimpleNamespace(
        on_turn_completed=AsyncMock(side_effect=RuntimeError("goal store unavailable"))
    )
    scheduled_completion = AsyncMock()
    monkeypatch.setattr(goal_run_service, "get_goal_manager", lambda: goal_manager)
    monkeypatch.setattr(
        agent_stream_api.workspace_manager,
        "on_scheduled_chat_turn_completed",
        scheduled_completion,
    )
    event = AgentStreamEvent(
        stream_sequence=1,
        session_id="terminal-tab-tab-1",
        tab_id="tab-1",
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TURN_COMPLETED,
        turn_id="scheduled-turn-1",
        payload={"status": "completed"},
        created_at=datetime.now(timezone.utc),
    )

    with pytest.raises(RuntimeError, match="goal store unavailable"):
        await agent_stream_api._notify_goal_turn_completed(event)

    scheduled_completion.assert_awaited_once_with("tab-1", "scheduled-turn-1", "completed")


def test_terminal_tab_stream_session_uses_tab_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A direct Chat tab is a stream source without a Workspace row."""

    from claude_hub.api import agent_stream as agent_stream_api

    tab = SimpleNamespace(
        id="tab-direct",
        name="Direct Claude",
        cwd="/tmp/direct",
        remote_cwd=None,
        target=ExecutionTarget.LOCAL,
        remote_profile_id=None,
        remote_reconnect=True,
        solo_mode=True,
        env={"SAFE": "value"},
        agent_session_id="provider-session-id",
        cursor_transport="terminal",
        cursor_data_dir=None,
        cursor_cli_version=None,
        cursor_transcript_path=None,
        cursor_transcript_schema=None,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        created_at=datetime(2026, 1, 2, 3, 4, 5),
    )
    monkeypatch.setattr(agent_stream_api.ttyd_manager, "get_tab", lambda tab_id: tab)

    session = agent_stream_api._terminal_tab_stream_session("tab-direct")

    assert session is not None
    assert session.id == "terminal-tab-tab-direct"
    assert session.workspace_id == "terminal-tabs"
    assert session.tab_id == "tab-direct"
    assert session.agent_type == AgentType.CLAUDE
    assert session.agent_session_id == "provider-session-id"
    assert session.workspace_path == "/tmp/direct"
    assert session.created_at == tab.created_at
    assert get_adapter_for_session(session) is not None


def test_terminal_tab_stream_session_returns_none_for_missing_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    monkeypatch.setattr(agent_stream_api.ttyd_manager, "get_tab", lambda tab_id: None)
    assert agent_stream_api._terminal_tab_stream_session("missing") is None


def test_tab_mode_persistence_strips_stream_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    persisted: List[Tuple[str, str]] = []

    def persist_mode(tab_id: str, mode: str) -> bool:
        persisted.append((tab_id, mode))
        return True

    monkeypatch.setattr(
        agent_stream_api.ttyd_manager,
        "set_tab_chat_mode",
        persist_mode,
    )

    agent_stream_api._persist_tab_chat_mode("terminal-tab-real-tab-id", "plan")

    assert persisted == [("real-tab-id", "plan")]


def test_terminal_tab_stream_session_uses_backend_cwd_when_tab_cwd_is_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    tab = SimpleNamespace(
        id="tab-inherited-cwd",
        name="Inherited cwd",
        cwd=None,
        remote_cwd=None,
        target=ExecutionTarget.LOCAL,
        remote_profile_id=None,
        remote_reconnect=True,
        solo_mode=True,
        env={},
        agent_session_id="provider-session-id",
        cursor_transport="terminal",
        cursor_data_dir=None,
        cursor_cli_version=None,
        cursor_transcript_path=None,
        cursor_transcript_schema=None,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        created_at=datetime(2026, 1, 2, 3, 4, 5),
    )
    monkeypatch.setattr(agent_stream_api.ttyd_manager, "get_tab", lambda tab_id: tab)
    monkeypatch.setattr(agent_stream_api.os, "getcwd", lambda: "/preview/backend")

    session = agent_stream_api._terminal_tab_stream_session("tab-inherited-cwd")

    assert session is not None
    assert session.workspace_path == "/preview/backend"


def test_verified_flag_survives_get_tab_to_native_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: a persisted ``agent_session_id_verified=True`` must flow
    through ``TTYDManager.get_tab()`` -> ``TerminalTab`` schema ->
    ``_terminal_tab_stream_session`` -> ``ClaudeNativeSession`` so the first
    turn after a cold restart uses ``--resume`` (not ``--session-id``).

    This guards against the schema/to_schema gap that previously dropped
    ``agent_session_id_verified`` between the persisted ``TTYDProcess`` and
    the ``ManagedSession`` handed to the native provider.
    """
    from claude_hub.api import agent_stream as agent_stream_api
    from claude_hub.services.agent_stream.native import ClaudeNativeSession
    from claude_hub.services.ttyd_manager import TTYDManager, TTYDProcess

    process = TTYDProcess(
        tab_id="tab-resume",
        port=12499,
        name="Resume Claude",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        agent_session_id="captured-conv-id",
        agent_session_id_verified=True,
    )

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {"tab-resume": process}

    tab = manager.get_tab("tab-resume")
    assert tab is not None
    # The schema must carry the verified flag through to_schema().
    assert tab.agent_session_id_verified is True
    assert tab.agent_session_id == "captured-conv-id"

    monkeypatch.setattr(agent_stream_api.ttyd_manager, "get_tab", lambda tab_id: tab)

    session = agent_stream_api._terminal_tab_stream_session("tab-resume")
    assert session is not None
    assert session.agent_session_id_verified is True
    assert session.agent_session_id == "captured-conv-id"

    native = ClaudeNativeSession(session)
    assert native._conversation_id_verified is True
    cmd = native._build_command()
    assert "--resume" in cmd
    assert "captured-conv-id" in cmd
    assert "--session-id" not in cmd


def test_unverified_flag_uses_session_id_not_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mirror of the above: an unverified (constructive) id must use
    ``--session-id`` even when it flows through the same get_tab -> schema ->
    session chain."""
    from claude_hub.api import agent_stream as agent_stream_api
    from claude_hub.services.agent_stream.native import ClaudeNativeSession
    from claude_hub.services.ttyd_manager import TTYDManager, TTYDProcess

    process = TTYDProcess(
        tab_id="tab-constructive",
        port=12498,
        name="Constructive Claude",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        agent_session_id="constructive-id",
        agent_session_id_verified=False,
    )

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {"tab-constructive": process}

    tab = manager.get_tab("tab-constructive")
    assert tab is not None
    assert tab.agent_session_id_verified is False

    monkeypatch.setattr(agent_stream_api.ttyd_manager, "get_tab", lambda tab_id: tab)

    session = agent_stream_api._terminal_tab_stream_session("tab-constructive")
    assert session is not None
    assert session.agent_session_id_verified is False

    native = ClaudeNativeSession(session)
    assert native._conversation_id_verified is False
    cmd = native._build_command()
    assert "--session-id" in cmd
    assert "constructive-id" in cmd
    assert "--resume" not in cmd


# ── Cursor --model flag + live env propagation ──────────────────────────────


def test_cursor_native_build_command_forwards_model_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``CURSOR_MODEL`` in the tab env must reach the Cursor CLI as a
    ``--model`` flag — the CLI ignores the env var, so the native transport
    must translate it into a CLI argument."""
    from claude_hub.api import agent_stream as agent_stream_api
    from claude_hub.services.agent_stream.native import CursorNativeSession
    from claude_hub.services.ttyd_manager import TTYDManager, TTYDProcess

    process = TTYDProcess(
        tab_id="tab-cursor-model",
        port=12501,
        name="Cursor Model",
        agent_type=AgentType.CURSOR,
        session_kind=SessionKind.CHAT,
        env={"CURSOR_MODEL": "gpt-5.2"},
    )

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {"tab-cursor-model": process}

    tab = manager.get_tab("tab-cursor-model")
    assert tab is not None
    monkeypatch.setattr(agent_stream_api.ttyd_manager, "get_tab", lambda tab_id: tab)

    session = agent_stream_api._terminal_tab_stream_session("tab-cursor-model")
    assert session is not None
    assert session.env.get("CURSOR_MODEL") == "gpt-5.2"

    native = CursorNativeSession(session)
    cmd = native._build_command()
    assert "--model" in cmd
    assert cmd[cmd.index("--model") + 1] == "gpt-5.2"


def test_cursor_native_build_command_omits_model_flag_without_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ``CURSOR_MODEL`` in the tab env, no ``--model`` flag must be
    appended (the CLI picks its own default)."""
    from claude_hub.api import agent_stream as agent_stream_api
    from claude_hub.services.agent_stream.native import CursorNativeSession
    from claude_hub.services.ttyd_manager import TTYDManager, TTYDProcess

    process = TTYDProcess(
        tab_id="tab-cursor-no-model",
        port=12502,
        name="Cursor No Model",
        agent_type=AgentType.CURSOR,
        session_kind=SessionKind.CHAT,
        env={},
    )

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {"tab-cursor-no-model": process}

    tab = manager.get_tab("tab-cursor-no-model")
    assert tab is not None
    monkeypatch.setattr(agent_stream_api.ttyd_manager, "get_tab", lambda tab_id: tab)

    session = agent_stream_api._terminal_tab_stream_session("tab-cursor-no-model")
    assert session is not None

    native = CursorNativeSession(session)
    cmd = native._build_command()
    assert "--model" not in cmd


def test_provider_session_update_env_replaces_session_env() -> None:
    """``update_env`` must fully replace (not merge) the session env so the
    next turn picks up exactly the new values."""
    from claude_hub.services.agent_stream.native import ClaudeNativeSession

    session = _native_session()
    session.env = {"A": "1"}
    native = ClaudeNativeSession(session)

    native.update_env({"A": "2", "B": "3"})

    assert native.session.env == {"A": "2", "B": "3"}


def test_tailer_manager_set_env_propagates_to_live_transport() -> None:
    """``set_env`` must forward the new env to the tailer's live native
    transport so it takes effect on the next turn."""
    from claude_hub.services.agent_stream.tailer import TailerManager

    session = _native_session().model_copy(update={"id": "sess-env-live", "solo_mode": True})
    transport = MagicMock()
    tailer = SessionTailer(
        "ws-env",
        session.id,
        MagicMock(),
        lambda: session,
        native_transport=transport,
    )
    manager = TailerManager(
        session_getter=lambda session_id: session if session_id == session.id else None
    )
    manager._tailers = {session.id: tailer}

    manager.set_env(session, {"FOO": "bar"})

    transport.update_env.assert_called_once_with({"FOO": "bar"})
    assert transport.session.solo_mode is True


def test_tailer_manager_set_env_skips_when_tailer_missing_or_errored() -> None:
    """``set_env`` must no-op (neither raise nor call ``update_env``) when
    there is no tailer for the session, or when the tailer's native transport
    failed to start (``native_error`` set)."""
    from claude_hub.services.agent_stream.tailer import TailerManager

    # Case (a): no tailer registered for the session id — must not raise and
    # must not touch an unrelated session's transport.
    other_transport = MagicMock()
    other_tailer = SessionTailer(
        "ws-env",
        "sess-other",
        MagicMock(),
        lambda: None,
        native_transport=other_transport,
    )
    session_a = _native_session().model_copy(update={"id": "sess-env-missing"})
    manager_a = TailerManager(
        session_getter=lambda session_id: session_a if session_id == session_a.id else None
    )
    manager_a._tailers = {"sess-other": other_tailer}
    manager_a.set_env(session_a, {"FOO": "bar"})  # must not raise
    other_transport.update_env.assert_not_called()

    # Case (b): tailer exists but its native transport failed to start.
    session_b = _native_session().model_copy(update={"id": "sess-env-errored"})
    transport_b = MagicMock()
    tailer_b = SessionTailer(
        "ws-env",
        session_b.id,
        MagicMock(),
        lambda: session_b,
        native_transport=transport_b,
        native_error="boom",
    )
    manager_b = TailerManager(
        session_getter=lambda session_id: session_b if session_id == session_b.id else None
    )
    manager_b._tailers = {session_b.id: tailer_b}
    manager_b.set_env(session_b, {"FOO": "bar"})
    transport_b.update_env.assert_not_called()


@pytest.mark.asyncio
async def test_persisted_only_history_skips_capabilities_and_startup() -> None:
    from claude_hub.api.routes.agent_stream import observation

    session = _sse_session("terminal-tabs", "persisted-only")
    page = AgentStreamEventPage(events=[], next_sequence=10, has_more=False)
    store = SimpleNamespace(read_conversation=AsyncMock(return_value=page))
    manager = MagicMock()
    manager.get_store.return_value = store
    manager.ensure_started = AsyncMock(side_effect=AssertionError("must not start runtime"))
    bindings = MagicMock()
    bindings.capabilities_for = AsyncMock(side_effect=AssertionError("must not read capabilities"))

    result = await observation.stream_events_for(
        session,
        manager,
        -1,
        100,
        bindings,
        view="conversation",
        compact=True,
        persisted_only=True,
    )

    assert result is page
    store.read_conversation.assert_awaited_once_with(-1, 100, compact=True)
    bindings.capabilities_for.assert_not_awaited()
    manager.ensure_started.assert_not_awaited()


class _CapabilityTransport:
    def __init__(self) -> None:
        self.prepare_count = 0
        self.current_mode = "default"
        self.structured = True
        self.metadata_cacheable = True
        self.failures_remaining = 0
        self.entered: Optional[asyncio.Event] = None
        self.release: Optional[asyncio.Event] = None

    async def prepare_capabilities(self) -> None:
        self.prepare_count += 1
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if self.failures_remaining:
            self.failures_remaining -= 1
            raise RuntimeError("capability preparation failed")

    def capabilities(self) -> StreamCapabilities:
        return StreamCapabilities(
            structured=self.structured,
            current_mode=self.current_mode,
            metadata_cacheable=self.metadata_cacheable,
        )


def _capability_manager(session: ManagedSession, transport: _CapabilityTransport) -> MagicMock:
    tailer = SimpleNamespace(native_error=None, native_transport=transport)
    manager = MagicMock()
    manager.ensure_started = AsyncMock(return_value=tailer)
    manager.hard_failed.return_value = False
    return manager


@pytest.mark.asyncio
async def test_capability_preparation_cache_keeps_dynamic_capabilities_current() -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    manager = _capability_manager(session, transport)

    caps = await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    transport.current_mode = "plan"
    cached = await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    refreshed = await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
        refresh=True,
    )

    assert caps.current_mode == "default"
    assert cached.current_mode == "plan"
    assert refreshed.current_mode == "plan"
    assert transport.prepare_count == 2


@pytest.mark.asyncio
async def test_capability_preparation_failures_are_not_cached() -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    transport.failures_remaining = 1
    manager = _capability_manager(session, transport)

    with pytest.raises(RuntimeError, match="capability preparation failed"):
        await stream_runtime.capabilities_for(
            lambda: manager,
            lambda _session: True,
            lambda _session: None,
            session,
            manager,
            cache_preparation=True,
        )
    caps = await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )

    assert caps.structured is True
    assert transport.prepare_count == 2


@pytest.mark.asyncio
async def test_capability_preparation_cache_coalesces_concurrent_requests() -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    transport.entered = asyncio.Event()
    transport.release = asyncio.Event()
    manager = _capability_manager(session, transport)

    async def load() -> StreamCapabilities:
        return await stream_runtime.capabilities_for(
            lambda: manager,
            lambda _session: True,
            lambda _session: None,
            session,
            manager,
            cache_preparation=True,
        )

    first = asyncio.create_task(load())
    await asyncio.wait_for(transport.entered.wait(), 1)
    second = asyncio.create_task(load())
    await asyncio.sleep(0)
    assert transport.prepare_count == 1
    transport.release.set()
    first_caps, second_caps = await asyncio.wait_for(asyncio.gather(first, second), 1)

    assert first_caps.structured is True
    assert second_caps.structured is True
    assert transport.prepare_count == 1


@pytest.mark.asyncio
async def test_capability_preparation_does_not_cache_unstructured_result() -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    transport.structured = False
    manager = _capability_manager(session, transport)

    first = await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    transport.structured = True
    second = await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )

    assert first.structured is True
    assert first.unavailable_reason == "Live provider unavailable"
    assert first.metadata_cacheable is False
    assert second.structured is True
    assert transport.prepare_count == 2


@pytest.mark.asyncio
async def test_capability_preparation_does_not_cache_uncacheable_metadata() -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    transport.metadata_cacheable = False
    manager = _capability_manager(session, transport)

    first = await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    second = await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )

    assert first.metadata_cacheable is False
    assert second.metadata_cacheable is False
    assert transport.prepare_count == 2


@pytest.mark.asyncio
async def test_capability_preparation_cache_hit_expires_if_metadata_becomes_uncacheable() -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    manager = _capability_manager(session, transport)

    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    transport.metadata_cacheable = False
    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )

    assert transport.prepare_count == 2


@pytest.mark.asyncio
async def test_capability_preparation_cache_invalidates_on_env_change() -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    manager = _capability_manager(session, transport)

    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    changed = session.model_copy(update={"env": {"CODEX_MODEL": "other"}})
    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        changed,
        manager,
        cache_preparation=True,
    )

    assert transport.prepare_count == 2


@pytest.mark.asyncio
async def test_maso_capability_preparation_is_not_cached() -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.MASO).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    manager = _capability_manager(session, transport)

    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )

    assert transport.prepare_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_type", [AgentType.CODEX, AgentType.MASO])
async def test_concurrent_capability_requests_coalesce_inflight_without_freezing_uncacheable(
    agent_type: AgentType,
) -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(agent_type).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    transport.metadata_cacheable = False
    transport.entered = asyncio.Event()
    transport.release = asyncio.Event()
    manager = _capability_manager(session, transport)

    first_task = asyncio.create_task(
        stream_runtime.capabilities_for(
            lambda: manager,
            lambda _session: True,
            lambda _session: None,
            session,
            manager,
            cache_preparation=True,
        )
    )
    await asyncio.wait_for(transport.entered.wait(), 1)
    second_task = asyncio.create_task(
        stream_runtime.capabilities_for(
            lambda: manager,
            lambda _session: True,
            lambda _session: None,
            session,
            manager,
            cache_preparation=True,
        )
    )
    await asyncio.sleep(0.01)
    transport.release.set()
    first, second = await asyncio.gather(first_task, second_task)
    assert first.structured is True and second.structured is True
    assert transport.prepare_count == 1

    transport.entered = None
    transport.release = None
    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    assert transport.prepare_count == 2


@pytest.mark.asyncio
async def test_batch_latest_turn_completed_matches_per_store_queries() -> None:
    from claude_hub.services.agent_stream.store import (
        AgentStreamStore,
        read_latest_turn_completed_batch_sync,
    )

    store_done = AgentStreamStore("terminal-tabs", "batch-unread-done")
    store_running = AgentStreamStore("terminal-tabs", "batch-unread-running")
    store_empty = AgentStreamStore("terminal-tabs", "batch-unread-empty")

    now = datetime.now(timezone.utc)
    await store_done.append(
        AgentStreamEvent(
            session_id="batch-unread-done",
            tab_id="tab-done",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_STARTED,
            stream_sequence=-1,
            created_at=now,
            turn_id="t1",
            payload={"summary": "hi"},
        )
    )
    completed = await store_done.append(
        AgentStreamEvent(
            session_id="batch-unread-done",
            tab_id="tab-done",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            stream_sequence=-1,
            created_at=now,
            turn_id="t1",
            payload={"status": "completed"},
        )
    )
    await store_running.append(
        AgentStreamEvent(
            session_id="batch-unread-running",
            tab_id="tab-running",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_STARTED,
            stream_sequence=-1,
            created_at=now,
            turn_id="t2",
            payload={"summary": "still running"},
        )
    )

    paths = {
        "done": store_done.path,
        "running": store_running.path,
        "empty": store_empty.path,
    }
    resolved, unimported = read_latest_turn_completed_batch_sync(paths)
    assert unimported == []
    assert resolved["done"] == await store_done.latest_turn_completed_at()
    assert resolved["running"] == await store_running.latest_turn_completed_at()
    assert resolved["empty"] == await store_empty.latest_turn_completed_at()
    resolved_cached, _ = read_latest_turn_completed_batch_sync(paths)
    assert resolved_cached == resolved


@pytest.mark.asyncio
async def test_cancelled_capability_refresh_invalidates_cached_success() -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    manager = _capability_manager(session, transport)

    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    transport.entered = asyncio.Event()
    transport.release = asyncio.Event()
    refresh = asyncio.create_task(
        stream_runtime.capabilities_for(
            lambda: manager,
            lambda _session: True,
            lambda _session: None,
            session,
            manager,
            cache_preparation=True,
            refresh=True,
        )
    )
    await asyncio.wait_for(transport.entered.wait(), 1)
    assert transport.prepare_count == 2
    refresh.cancel()
    with pytest.raises(asyncio.CancelledError):
        await refresh
    transport.release.set()
    transport.entered = None
    transport.release = None

    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )

    assert transport.prepare_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [
        {"workspace_path": "/tmp/other-workspace"},
        {"target": ExecutionTarget.REMOTE},
        {"remote_profile_id": "profile-1"},
        {"remote_cwd": "/remote/workspace"},
        {"remote_reconnect": False},
        {"solo_mode": True},
    ],
)
async def test_capability_preparation_cache_invalidates_on_session_configuration_change(
    updates: Dict[str, Any],
) -> None:
    from claude_hub.api.routes.agent_stream import runtime as stream_runtime

    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _CapabilityTransport()
    manager = _capability_manager(session, transport)

    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        session,
        manager,
        cache_preparation=True,
    )
    changed = session.model_copy(update=updates)
    await stream_runtime.capabilities_for(
        lambda: manager,
        lambda _session: True,
        lambda _session: None,
        changed,
        manager,
        cache_preparation=True,
    )

    assert transport.prepare_count == 2


@pytest.mark.asyncio
async def test_tab_capability_keeps_empty_claude_composer_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first prompt creates the transcript, so no source is not Raw-only."""

    from claude_hub.api import agent_stream as agent_stream_api

    session = _sse_session("terminal-tabs", "terminal-tab-empty")
    adapter = MagicMock()
    adapter.capabilities.return_value = StreamCapabilities(
        structured=False,
        adapter_id="claude-jsonl",
        schema_version=1,
        sources=[],
    )
    manager = MagicMock()
    manager.hard_failed.return_value = False
    manager.get_store.return_value.read_since = AsyncMock(
        return_value=AgentStreamEventPage(events=[], next_sequence=-1, has_more=False)
    )
    monkeypatch.setattr(agent_stream_api, "get_adapter_for_session", lambda _session: adapter)

    caps = await agent_stream_api._tab_capabilities_for(session, manager)

    assert caps.structured is True
    assert caps.sources == []


@pytest.mark.asyncio
async def test_retry_stream_replaces_tailer_before_rechecking_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    session = _sse_session("terminal-tabs", "terminal-tab-retry")
    manager = MagicMock()
    manager.retry = AsyncMock()
    expected = StreamCapabilities(
        structured=True,
        adapter_id="codex-native",
        schema_version=1,
        sources=[],
    )
    capability_probe = AsyncMock(return_value=expected)
    monkeypatch.setattr(agent_stream_api, "_tab_capabilities_for", capability_probe)

    result = await agent_stream_api._retry_stream_for(session, manager, direct_tab=True)

    manager.retry.assert_awaited_once_with(session)
    capability_probe.assert_awaited_once_with(session, manager)
    assert result == expected


@pytest.mark.asyncio
async def test_set_stream_mode_returns_updated_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    session = _sse_session("terminal-tabs", "terminal-tab-mode").model_copy(
        update={"session_kind": SessionKind.CHAT}
    )
    manager = MagicMock()
    manager.set_mode = AsyncMock()
    expected = StreamCapabilities(
        structured=True,
        adapter_id="claude-native",
        schema_version=1,
        available_modes=[
            StreamModeOption(id="default", label="Default", description="Normal"),
            StreamModeOption(id="plan", label="Plan", description="Read only"),
        ],
        current_mode="plan",
        supports_dynamic_modes=True,
    )
    monkeypatch.setattr(
        agent_stream_api,
        "_tab_capabilities_for",
        AsyncMock(return_value=expected),
    )

    result = await agent_stream_api._set_stream_mode_for(
        session,
        manager,
        "plan",
        direct_tab=True,
    )

    manager.set_mode.assert_awaited_once_with(session, "plan")
    assert result == expected


@pytest.mark.asyncio
async def test_set_stream_mode_rejects_in_flight_turn() -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    session = _sse_session("terminal-tabs", "terminal-tab-busy").model_copy(
        update={"session_kind": SessionKind.CHAT}
    )
    manager = MagicMock()
    manager.set_mode = AsyncMock(
        side_effect=RuntimeError("cannot change Chat mode while a turn is in flight")
    )

    with pytest.raises(HTTPException) as exc_info:
        await agent_stream_api._set_stream_mode_for(session, manager, "plan")

    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_direct_tab_plan_mode_rejects_active_goal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api
    from claude_hub.models import GoalRunCreate
    from claude_hub.services import goal_run as goal_service
    from claude_hub.services.goal_run import GoalRunController, GoalRunStore

    session = _sse_session("terminal-tabs", "terminal-tab-goal-plan").model_copy(
        update={"session_kind": SessionKind.CHAT, "tab_id": "goal-plan"}
    )
    manager = MagicMock()
    manager.set_mode = AsyncMock()
    goals = GoalRunController(GoalRunStore(tmp_path / "goals.json"))
    goals.create(
        session.tab_id,
        GoalRunCreate(objective="Finish", client_request_id="create-plan"),
    )
    monkeypatch.setattr(goal_service, "get_goal_manager", lambda: goals)

    with pytest.raises(HTTPException) as exc_info:
        await agent_stream_api._set_stream_mode_for(session, manager, "plan", direct_tab=True)

    assert exc_info.value.status_code == 409
    manager.set_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_workspace_terminal_session_rejects_chat_mode_mutation() -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    session = _sse_session("workspace-managed", "managed-terminal")
    manager = MagicMock()
    manager.set_mode = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        await agent_stream_api._set_stream_mode_for(session, manager, "plan")

    assert exc_info.value.status_code == 400
    manager.set_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_idle_reaped_tailer_restarts_before_setting_mode(
    monkeypatch: pytest.MonkeyPatch,
    store: AgentStreamStore,
) -> None:
    from claude_hub.services.agent_stream import native as native_module
    from claude_hub.services.agent_stream.native import ClaudeNativeSession
    from claude_hub.services.agent_stream.tailer import TailerManager

    session = _sse_session("ws-restart", "chat-restart").model_copy(
        update={"session_kind": SessionKind.CHAT}
    )
    transport = ClaudeNativeSession(session)
    adapter = MagicMock()
    tailer = SessionTailer(
        "ws-restart",
        "chat-restart",
        adapter,
        lambda: session,
        store=store,
        native_transport=transport,
    )
    tailer._stopped = True
    tailer._task = None
    persisted: List[Tuple[str, str]] = []
    manager = TailerManager(
        lambda _session_id: session,
        persist_mode=lambda session_id, mode: persisted.append((session_id, mode)),
    )
    manager._tailers[session.id] = tailer
    monkeypatch.setattr(native_module, "_help_confirms_plan_mode", lambda *_args: True)

    await manager.set_mode(session, "plan")

    assert tailer.is_running()
    assert transport.capabilities().current_mode == "plan"
    assert persisted == [(session.id, "plan")]
    await tailer.stop()


def test_redact_event_strips_env_values():
    ev = AgentStreamEvent(
        stream_sequence=0,
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TOOL_CALL_STARTED,
        payload={"env": {"FOO": "bar", "SECRET": "shh"}},
        created_at=datetime.now(timezone.utc),
    )
    out = redact_event(ev)
    assert out.payload["env"] == {"FOO": "[REDACTED]", "SECRET": "[REDACTED]"}
    assert out.redacted is True


def test_redact_event_masks_sensitive_keys():
    ev = AgentStreamEvent(
        stream_sequence=0,
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TOOL_CALL_STARTED,
        payload={"api_key": "sk-abcdefghijklmnop", "name": "read_file"},
        created_at=datetime.now(timezone.utc),
    )
    out = redact_event(ev)
    assert out.payload["api_key"] == "[REDACTED]"
    assert out.payload["name"] == "read_file"


def test_redact_event_masks_token_literals():
    ev = AgentStreamEvent(
        stream_sequence=0,
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TEXT_DELTA,
        payload={"text": "my token is sk-1234567890abcdef and ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
        created_at=datetime.now(timezone.utc),
    )
    out = redact_event(ev)
    text = out.payload["text"]
    assert "sk-1234567890abcdef" not in text
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in text
    assert "[REDACTED]" in text


def _stream_event(event_type: AgentStreamEventType, payload: Dict[str, Any]) -> AgentStreamEvent:
    return AgentStreamEvent(
        stream_sequence=0,
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        type=event_type,
        payload=payload,
        created_at=datetime.now(timezone.utc),
    )


def test_redact_event_keeps_chat_text_above_the_tool_cap():
    """A 10k-char answer is chat text, not a tool payload: it must survive whole.

    Redaction runs before persistence and fanout, and history serves the stored
    row verbatim, so truncating here loses the tail for good (a 4,000-char cap
    cut the final 6,103 chars of a real 10,583-char reply).
    """
    long_text = "x" * 10_583
    out = redact_event(_stream_event(AgentStreamEventType.TEXT_DELTA, {"text": long_text}))
    assert out.payload["text"] == long_text


def test_redact_event_keeps_every_chat_text_field_kind():
    """Delta text, assistant text, final text and the reader's own summary."""
    long_text = "y" * 20_000
    cases = [
        (AgentStreamEventType.TEXT_DELTA, "text"),
        (AgentStreamEventType.THINKING_DELTA, "text"),
        (AgentStreamEventType.TURN_STARTED, "summary"),
        (AgentStreamEventType.TURN_COMPLETED, "assistant_text"),
        (AgentStreamEventType.TURN_COMPLETED, "final_text"),
        (AgentStreamEventType.TURN_COMPLETED, "text"),
    ]
    for event_type, key in cases:
        out = redact_event(_stream_event(event_type, {key: long_text}))
        assert out.payload[key] == long_text, (event_type, key)


def test_redact_event_masks_secrets_inside_long_chat_text():
    """Widening the budget must not weaken secret masking."""
    long_text = "sk-1234567890abcdef " + ("z" * 50_000)
    out = redact_event(_stream_event(AgentStreamEventType.TEXT_DELTA, {"text": long_text}))
    text = out.payload["text"]
    assert "sk-1234567890abcdef" not in text
    assert text.startswith("[REDACTED] ")
    assert len(text) > MAX_FIELD_CHARS


def test_redact_event_truncates_oversized_chat_text():
    """Chat text is still bounded per event, just at the chat budget."""
    out = redact_event(
        _stream_event(AgentStreamEventType.TEXT_DELTA, {"text": "x" * (MAX_CHAT_TEXT_CHARS + 1)})
    )
    assert len(out.payload["text"]) == MAX_CHAT_TEXT_CHARS
    assert out.payload["text"].endswith("…[truncated]")


def test_redact_event_truncates_long_tool_fields():
    """Tool args/results and other payload fields keep the 4,000-char cap."""
    long_text = "x" * 5000
    cases = [
        (AgentStreamEventType.TOOL_CALL_STARTED, {"args": {"command": long_text}}),
        (AgentStreamEventType.TOOL_CALL_COMPLETED, {"result": long_text}),
        (AgentStreamEventType.STATUS, {"text": long_text}),
        (AgentStreamEventType.TURN_COMPLETED, {"stop_reason": long_text}),
    ]
    for event_type, payload in cases:
        out = redact_event(_stream_event(event_type, payload))
        for key, value in out.payload.items():
            if isinstance(value, dict):
                value = value["command"]
            assert len(value) <= MAX_FIELD_CHARS, (event_type, key)
            assert value.endswith("…[truncated]"), (event_type, key)


def test_redact_event_keeps_nested_fields_on_the_tool_cap():
    """Only top-level chat text is widened; nested metadata cannot ride along."""
    nested = "x" * 5000
    out = redact_event(
        _stream_event(
            AgentStreamEventType.TURN_STARTED,
            {"summary": "hi", "metadata": {"note": nested}, "attachments": [nested]},
        )
    )
    assert out.payload["summary"] == "hi"
    assert len(out.payload["metadata"]["note"]) <= MAX_FIELD_CHARS
    assert out.payload["metadata"]["note"].endswith("…[truncated]")
    assert len(out.payload["attachments"][0]) <= MAX_FIELD_CHARS


def test_redact_event_does_not_mutate_input():
    ev = AgentStreamEvent(
        stream_sequence=0,
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TEXT_DELTA,
        payload={"env": {"A": "b"}},
        created_at=datetime.now(timezone.utc),
    )
    redact_event(ev)
    assert ev.payload["env"] == {"A": "b"}
    assert ev.redacted is False


# ── store ────────────────────────────────────────────────────────────────────


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> AgentStreamStore:
    import importlib

    wm_pkg = importlib.import_module("claude_hub.services.workspace_manager")

    tmp = tempfile.mkdtemp()
    monkeypatch.setattr(wm_pkg, "STATE_ROOT", Path(tmp))
    return AgentStreamStore("ws1", "s1")


def _event(seq: int = 0, **payload: Any) -> AgentStreamEvent:
    return AgentStreamEvent(
        stream_sequence=seq,
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TEXT_DELTA,
        payload=payload,
        created_at=datetime.now(timezone.utc),
    )


def test_store_assigns_monotonic_sequences(store: AgentStreamStore):
    async def run() -> None:
        a = await store.append(_event(text="a"))
        b = await store.append(_event(text="b"))
        assert a.stream_sequence == 0
        assert b.stream_sequence == 1

    asyncio.run(run())


def test_store_read_since_pagination(store: AgentStreamStore):
    async def run() -> None:
        for i in range(5):
            await store.append(_event(text=str(i)))
        page = await store.read_since(-1, limit=2)
        assert len(page.events) == 2
        assert page.has_more is True
        page2 = await store.read_since(page.next_sequence, limit=10)
        assert len(page2.events) == 3
        assert page2.has_more is False

    asyncio.run(run())


def test_store_compacts_adjacent_history_deltas_and_keeps_raw_cursor(
    store: AgentStreamStore,
):
    async def run() -> None:
        first = _event(text="hello ")
        second = _event(text="world")
        completed = _event(text="").model_copy(
            update={
                "type": AgentStreamEventType.TURN_COMPLETED,
                "payload": {"status": "completed"},
            }
        )
        await store.append(first)
        await store.append(second)
        await store.append(completed)

        page = await store.read_since(-1, limit=10, compact=True)

        assert len(page.events) == 2
        assert page.events[0].payload["text"] == "hello world"
        assert page.events[0].payload["_history_chunk_count"] == 2
        assert page.events[0].stream_sequence == 0
        assert page.events[1].type == AgentStreamEventType.TURN_COMPLETED
        assert page.next_sequence == 2
        assert page.has_more is False

    asyncio.run(run())


def test_store_history_compaction_respects_message_and_snapshot_boundaries(
    store: AgentStreamStore,
):
    async def run() -> None:
        first = _event(text="a").model_copy(update={"message_id": "one"})
        second = _event(text="b").model_copy(update={"message_id": "two"})
        snapshot = _event(text="snapshot").model_copy(
            update={
                "message_id": "two",
                "payload": {"text": "snapshot", "snapshot": True},
            }
        )
        await store.append(first)
        await store.append(second)
        await store.append(snapshot)

        page = await store.read_since(-1, limit=10, compact=True)

        assert [event.payload["text"] for event in page.events] == [
            "a",
            "b",
            "snapshot",
        ]
        assert page.next_sequence == 2

    asyncio.run(run())


def test_store_history_compaction_ignores_invalid_internal_chunk_metadata(
    store: AgentStreamStore,
):
    async def run() -> None:
        first = _event(text="a").model_copy(
            update={"payload": {"text": "a", "_history_chunk_count": "invalid"}}
        )
        second = _event(text="b")
        await store.append(first)
        await store.append(second)

        page = await store.read_since(-1, limit=10, compact=True)

        assert page.events[0].payload["text"] == "ab"
        assert page.events[0].payload["_history_chunk_count"] == 2

    asyncio.run(run())


def test_history_api_requests_compacted_store_page(
    monkeypatch: pytest.MonkeyPatch,
):
    from claude_hub.api import agent_stream as agent_stream_api

    session = _snapshot_session()
    page = AgentStreamEventPage(events=[], next_sequence=17, has_more=False)
    store = SimpleNamespace(read_since=AsyncMock(return_value=page))
    manager = MagicMock()
    manager.ensure_started = AsyncMock()
    manager.hard_failed.return_value = False
    manager.get_store.return_value = store
    monkeypatch.setattr(
        agent_stream_api,
        "_capabilities_for",
        AsyncMock(return_value=StreamCapabilities(structured=True)),
    )

    async def run() -> None:
        result = await agent_stream_api._stream_events_for(session, manager, -1, 5000, compact=True)

        assert result is page
        store.read_since.assert_awaited_with(-1, 5000, compact=True)
        assert store.read_since.await_count == 2

    asyncio.run(run())


def test_store_sequential_pages_do_not_reopen_legacy_jsonl(
    store: AgentStreamStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Indexed pages resume without reopening or rescanning the legacy file."""

    async def run() -> None:
        for i in range(8):
            await store.append(_event(text=str(i)))
        original_open = Path.open

        def tracked_open(path: Path, *args: Any, **kwargs: Any) -> Any:
            assert path != store.path, "SQLite pages must not reopen legacy JSONL"
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", tracked_open)
        first = await store.read_since(-1, limit=2)
        second = await store.read_since(first.next_sequence, limit=2)
        assert [event.payload["text"] for event in second.events] == ["2", "3"]
        assert second.next_sequence == 3 and second.has_more

    asyncio.run(run())


def test_tailer_manager_reuses_active_tailer_store(store: AgentStreamStore) -> None:
    async def run() -> None:
        session = _snapshot_session()
        tailer = SessionTailer(
            session.workspace_id,
            session.id,
            MagicMock(),
            lambda: session,
            store=store,
        )
        manager = TailerManager(lambda _session_id: session)
        manager._tailers[session.id] = tailer

        assert manager.get_store(session.workspace_id, session.id) is store

    asyncio.run(run())


def test_store_count_and_last_event_at(store: AgentStreamStore):
    async def run() -> None:
        assert await store.count() == 0
        assert await store.last_event_at() is None
        await store.append(_event(text="a"))
        await store.append(_event(text="b"))
        assert await store.count() == 2
        assert await store.last_event_at() is not None

    asyncio.run(run())


def test_store_cached_read_offset_sees_events_appended_after_eof(
    store: AgentStreamStore,
) -> None:
    async def run() -> None:
        for i in range(3):
            await store.append(_event(text=str(i)))
        initial = await store.read_since(-1, limit=10)
        assert initial.next_sequence == 2

        appended = await store.append(_event(text="new"))
        resumed = await store.read_since(initial.next_sequence, limit=10)

        assert appended.stream_sequence == 3
        assert [event.payload["text"] for event in resumed.events] == ["new"]
        assert resumed.next_sequence == 3

    asyncio.run(run())


def test_store_replace_all_invalidates_cached_read_offsets(
    store: AgentStreamStore,
) -> None:
    async def run() -> None:
        for i in range(5):
            await store.append(_event(text=f"old-{i}"))
        await store.read_since(-1, limit=2)

        await store.replace_all([_event(text="replacement")])
        replaced = await store.read_since(-1, limit=10)

        assert [event.stream_sequence for event in replaced.events] == [0]
        assert [event.payload["text"] for event in replaced.events] == ["replacement"]

    asyncio.run(run())


def test_store_recovers_sequence_after_restart(store: AgentStreamStore):
    async def run() -> None:
        await store.append(_event(text="a"))
        await store.append(_event(text="b"))
        # New store instance pointing at the same file.
        store2 = AgentStreamStore("ws1", "s1")
        c = await store2.append(_event(text="c"))
        assert c.stream_sequence == 2

    asyncio.run(run())


def test_store_clear_removes_event_log_and_cursor_checkpoint(store: AgentStreamStore):
    async def run() -> None:
        await store.append(_event(text="old"))
        store.cursor_path.parent.mkdir(parents=True, exist_ok=True)
        store.cursor_path.write_text("{}", encoding="utf-8")

        await store.clear()

        assert not store.path.exists()
        assert not store.cursor_path.exists()
        fresh = await store.append(_event(text="new"))
        assert fresh.stream_sequence == 0

    asyncio.run(run())


class _SnapshotAdapter(AgentStreamAdapter):
    """Small whole-file source used to exercise append-only reconciliation."""

    adapter_id = "test-snapshot"

    def __init__(self, snapshot: TranscriptSnapshot) -> None:
        self.snapshot = snapshot

    def discover_source(self, session: ManagedSession) -> Path:
        return Path("/tmp/test-snapshot.jsonl")

    def supports_snapshot(self, session: ManagedSession) -> bool:
        return True

    def read_snapshot(self, path: Path, session: ManagedSession) -> TranscriptSnapshot:
        return self.snapshot

    def normalize_line(self, raw: Dict[str, Any], ctx: NormalizeContext) -> list[AgentStreamEvent]:
        if raw["kind"] == "user":
            return [ctx.event(AgentStreamEventType.TURN_STARTED, {"summary": raw["text"]})]
        if raw["kind"] == "turn_ended":
            return [ctx.event(AgentStreamEventType.TURN_COMPLETED, {"status": "completed"})]
        return [ctx.event(AgentStreamEventType.TEXT_DELTA, {"text": raw["text"]})]


def _snapshot(*rows: tuple[str, str, str]) -> TranscriptSnapshot:
    return TranscriptSnapshot(
        digest="|".join(row[0] for row in rows),
        records=tuple(
            SnapshotRecord(
                source_id=source_id,
                raw={"kind": kind, "text": text},
                source_kind=kind,
            )
            for source_id, kind, text in rows
        ),
    )


def _snapshot_session() -> ManagedSession:
    now = datetime.now(timezone.utc)
    return ManagedSession(
        id="s1",
        workspace_id="ws1",
        tab_id="t1",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.CURSOR,
        status=ManagedSessionStatus.WORKING,
        title="cursor",
        workspace_path="/tmp",
        tmux_session="tmux-s1",
        created_at=now,
        updated_at=now,
    )


def test_snapshot_tailer_appends_only_new_suffix_and_fans_out(store: AgentStreamStore):
    async def run() -> None:
        session = _snapshot_session()
        adapter = _SnapshotAdapter(_snapshot(("u1", "user", "hello")))
        tailer = SessionTailer("ws1", "s1", adapter, lambda: session, store=store)

        await tailer._tail_snapshot(Path("/ignored"), session)
        first = await store.read_since(-1)
        assert [event.stream_sequence for event in first.events] == [0]
        assert [event.run_epoch for event in first.events] == [1]

        queue: asyncio.Queue[AgentStreamEvent] = asyncio.Queue()
        tailer._subscribers.add(queue)
        adapter.snapshot = _snapshot(
            ("u1", "user", "hello"),
            ("a1", "assistant", "world"),
        )
        await tailer._tail_snapshot(Path("/ignored"), session)

        second = await store.read_since(-1)
        assert [event.stream_sequence for event in second.events] == [0, 1]
        assert [event.payload["text"] for event in second.events[1:]] == ["world"]
        assert second.events[1].run_epoch == 1
        assert (await queue.get()).stream_sequence == 1

    asyncio.run(run())


def test_snapshot_tailer_fails_closed_on_rewritten_history(store: AgentStreamStore):
    async def run() -> None:
        session = _snapshot_session()
        adapter = _SnapshotAdapter(_snapshot(("u1", "user", "hello")))
        tailer = SessionTailer("ws1", "s1", adapter, lambda: session, store=store)

        await tailer._tail_snapshot(Path("/ignored"), session)
        adapter.snapshot = _snapshot(("u2", "user", "rewritten"))
        await tailer._tail_snapshot(Path("/ignored"), session)

        assert tailer.hard_failed is True
        page = await store.read_since(-1)
        assert [event.payload["summary"] for event in page.events] == ["hello"]

    asyncio.run(run())


def test_snapshot_tailer_allows_cursor_style_replacement_of_tail_end_marker(
    store: AgentStreamStore,
):
    async def run() -> None:
        session = _snapshot_session()
        adapter = _SnapshotAdapter(
            _snapshot(
                ("u1", "user", "first"),
                ("end-1", "turn_ended", ""),
            )
        )
        tailer = SessionTailer("ws1", "s1", adapter, lambda: session, store=store)

        await tailer._tail_snapshot(Path("/ignored"), session)
        adapter.snapshot = _snapshot(
            ("u1", "user", "first"),
            ("u2", "user", "second"),
        )
        await tailer._tail_snapshot(Path("/ignored"), session)

        assert tailer.hard_failed is False
        page = await store.read_since(-1)
        assert [event.type for event in page.events] == [
            AgentStreamEventType.TURN_STARTED,
            AgentStreamEventType.TURN_COMPLETED,
            AgentStreamEventType.TURN_STARTED,
        ]
        assert [event.run_epoch for event in page.events] == [1, 1, 2]

    asyncio.run(run())


def test_snapshot_tailer_backfill_does_not_fan_out_then_live_delta_does(
    store: AgentStreamStore,
):
    """Cold-start backfill must persist without fanning out; subsequent live
    deltas must fan out.

    Subscribers replay history from the store, so fanning out backfill events
    would cause duplicate delivery. The coalescer must be drained before
    ``_is_live`` flips so buffered historical text is not emitted as live.
    """

    async def run() -> None:
        session = _snapshot_session()
        # Snapshot with a user turn and an assistant text delta.
        adapter = _SnapshotAdapter(
            _snapshot(
                ("u1", "user", "hello"),
                ("a1", "assistant", "world"),
            )
        )
        tailer = SessionTailer("ws1", "s1", adapter, lambda: session, store=store)

        queue: asyncio.Queue[AgentStreamEvent] = asyncio.Queue()
        tailer._subscribers.add(queue)

        # First call: cold-start backfill. Events must be persisted but NOT
        # fanned out to the subscriber.
        await tailer._tail_snapshot(Path("/ignored"), session)

        assert queue.empty(), "backfill events must not be fanned out"
        page = await store.read_since(-1)
        persisted_texts = [e.payload.get("text") for e in page.events if e.payload.get("text")]
        assert "world" in persisted_texts

        # Second call: a new assistant delta arrives. This is a live update and
        # must be fanned out to the subscriber.
        adapter.snapshot = _snapshot(
            ("u1", "user", "hello"),
            ("a1", "assistant", "world"),
            ("a2", "assistant", "!"),
        )
        await tailer._tail_snapshot(Path("/ignored"), session)

        fanned = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert fanned.payload.get("text") == "!"
        assert fanned.stream_sequence > 0

    asyncio.run(run())


# ── registry / fail-closed ───────────────────────────────────────────────────


def test_registry_claude_and_codex_supported():
    assert supports_structured(AgentType.CLAUDE) is True
    assert supports_structured(AgentType.CODEX) is True


def test_registry_cursor_has_a_structured_adapter():
    assert supports_structured(AgentType.CURSOR) is True
    assert get_adapter(AgentType.CURSOR) is not None


def test_get_adapter_for_session_cursor_terminal_transport_fail_closed():
    now = datetime.now(timezone.utc)
    session = ManagedSession(
        id="s1",
        workspace_id="ws1",
        tab_id="t1",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.CURSOR,
        status=ManagedSessionStatus.IDLE,
        title="cursor",
        workspace_path="/tmp",
        tmux_session="tmux-s1",
        cursor_transport="terminal",
        created_at=now,
        updated_at=now,
    )
    assert get_adapter_for_session(session) is None


# ── Cursor native stream normalization ──────────────────────────────────────


def _cursor_ctx() -> NormalizeContext:
    return NormalizeContext(
        session_id="cursor-session",
        tab_id="cursor-tab",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="cursor-turn",
    )


def _cursor_assistant(text: str, *, timestamped: bool = True) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }
    if timestamped:
        row["timestamp_ms"] = 1
    return row


def test_cursor_timestamped_full_message_replay_is_not_duplicated() -> None:
    """Resumed Cursor turns can timestamp both deltas and the full replay."""

    from claude_hub.services.agent_stream.cursor_cli_transcript import (
        CursorCliTranscriptAdapter,
    )

    adapter = CursorCliTranscriptAdapter()
    ctx = _cursor_ctx()
    chunks = ["**智涌今朝**\n\n", "千机灯火彻深更，  \n", "代码为诗一瞬成。"]

    emitted = []
    for chunk in chunks:
        emitted.extend(adapter.normalize_line(_cursor_assistant(chunk), ctx))
    replay = adapter.normalize_line(_cursor_assistant("".join(chunks)), ctx)

    assert "".join(event.payload["text"] for event in emitted) == "".join(chunks)
    assert replay == []


def test_cursor_multiple_assistant_message_snapshots_are_each_deduplicated() -> None:
    """One turn may contain separate poem and explanation assistant rows."""

    from claude_hub.services.agent_stream.cursor_cli_transcript import (
        CursorCliTranscriptAdapter,
    )

    adapter = CursorCliTranscriptAdapter()
    ctx = _cursor_ctx()
    poem = ["千机灯火", "彻深更"]
    explanation = ["这首诗写", "AI 时代"]

    for chunk in poem:
        assert len(adapter.normalize_line(_cursor_assistant(chunk), ctx)) == 1
    assert adapter.normalize_line(_cursor_assistant("".join(poem), timestamped=False), ctx) == []
    for chunk in explanation:
        assert len(adapter.normalize_line(_cursor_assistant(chunk), ctx)) == 1
    assert (
        adapter.normalize_line(_cursor_assistant("".join(explanation), timestamped=False), ctx)
        == []
    )


def test_cursor_repeated_single_delta_is_preserved() -> None:
    """A repeated token is content, not proof of a multi-chunk snapshot."""

    from claude_hub.services.agent_stream.cursor_cli_transcript import (
        CursorCliTranscriptAdapter,
    )

    adapter = CursorCliTranscriptAdapter()
    ctx = _cursor_ctx()
    first = adapter.normalize_line(_cursor_assistant("哈"), ctx)
    second = adapter.normalize_line(_cursor_assistant("哈"), ctx)

    assert [event.payload["text"] for event in first + second] == ["哈", "哈"]


# ── Cursor question-protocol guidance strip (chat "no timeout") ─────────────


def test_cursor_user_message_guidance_prefix_is_stripped() -> None:
    """The sentinel-wrapped guidance the transport prepends to Cursor prompts
    must be stripped on normalize so it never reaches the persisted timeline
    or the UI (AC2/AC5)."""
    from claude_hub.services.agent_stream.cursor_cli_transcript import (
        CursorCliTranscriptAdapter,
    )
    from claude_hub.services.agent_stream.native import (
        QUESTION_PROTOCOL_GUIDANCE,
        wrap_question_protocol_guidance,
    )

    adapter = CursorCliTranscriptAdapter()
    ctx = _cursor_ctx()
    clean = "请帮我清理这个目录"
    raw = {
        "role": "user",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": wrap_question_protocol_guidance(clean)}],
        },
    }
    events = adapter.normalize_line(raw, ctx)
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_STARTED
    assert events[0].payload["summary"] == clean
    assert QUESTION_PROTOCOL_GUIDANCE not in events[0].payload["summary"]
    assert "HUB_QUESTION_PROTOCOL" not in events[0].payload["summary"]


def test_cursor_plain_user_message_normalizes_unchanged() -> None:
    """A user message without the guidance prefix normalizes as before
    (regression guard for the strip)."""
    from claude_hub.services.agent_stream.cursor_cli_transcript import (
        CursorCliTranscriptAdapter,
    )

    adapter = CursorCliTranscriptAdapter()
    ctx = _cursor_ctx()
    raw = {
        "role": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]},
    }
    events = adapter.normalize_line(raw, ctx)
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_STARTED
    assert events[0].payload["summary"] == "hello"


# ── Claude adapter normalization ─────────────────────────────────────────────


def _ctx() -> NormalizeContext:
    return NormalizeContext(
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        run_epoch=0,
    )


def test_claude_adapter_user_prompt_emits_turn_started():
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    raw = {"type": "user", "message": {"content": "hello"}}
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_STARTED
    assert events[0].payload["summary"] == "hello"


def test_claude_adapter_assistant_text_and_tool_use():
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    raw = {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "text", "text": "hi"},
                {"type": "thinking", "thinking": "let me think"},
                {
                    "type": "tool_use",
                    "id": "tu_1",
                    "name": "Read",
                    "input": {"file": "x.py"},
                },
            ]
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    types = [e.type for e in events]
    assert AgentStreamEventType.TEXT_DELTA in types
    assert AgentStreamEventType.THINKING_DELTA in types
    assert AgentStreamEventType.TOOL_CALL_STARTED in types
    tool_event = next(e for e in events if e.type == AgentStreamEventType.TOOL_CALL_STARTED)
    assert tool_event.call_id == "tu_1"
    assert tool_event.payload["name"] == "Read"


def test_claude_adapter_skips_sidechain_and_meta():
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    raw = {"type": "user", "isSidechain": True, "message": {"content": "x"}}
    assert adapter.normalize_line(raw, _ctx()) == []


def test_claude_two_assistant_messages_with_tool_no_reconcile_error() -> None:
    """A single turn can contain two assistant messages (pre-tool thinking+tool,
    post-tool thinking+text) separated by a user tool_result. The per-turn
    accumulator must reset at each message_start so the second message's
    thinking snapshot reconciles against its own deltas, not the first
    message's accumulated thinking."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    lines: List[Dict[str, Any]] = [
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "msg1"}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "thinking_delta", "thinking": "pre-tool thinking"},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "content_block": {
                    "type": "tool_use",
                    "id": "tu1",
                    "name": "WebSearch",
                    "input": {},
                },
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "input_json_delta", "partial_json": '{"q":"poem"}'},
            },
        },
        {"type": "stream_event", "event": {"type": "content_block_stop"}},
        {"type": "stream_event", "event": {"type": "message_stop"}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": "pre-tool thinking"},
                    {
                        "type": "tool_use",
                        "id": "tu1",
                        "name": "WebSearch",
                        "input": {"q": "poem"},
                    },
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu1",
                        "content": "search result",
                    }
                ]
            },
        },
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "msg2"}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "thinking_delta", "thinking": "post-tool thinking"},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "final answer"},
            },
        },
        {"type": "stream_event", "event": {"type": "message_stop"}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": "post-tool thinking"},
                    {"type": "text", "text": "final answer"},
                ]
            },
        },
        {"type": "result", "subtype": "success"},
    ]

    events: List[Any] = []
    for line in lines:
        events.extend(adapter.normalize_line(line, ctx))

    types = [e.type for e in events]
    assert AgentStreamEventType.ERROR not in types
    assert AgentStreamEventType.TURN_COMPLETED in types
    # Both thinking segments and the final text are present.
    thinking_text = "".join(
        e.payload["text"] for e in events if e.type == AgentStreamEventType.THINKING_DELTA
    )
    assert "pre-tool thinking" in thinking_text
    assert "post-tool thinking" in thinking_text
    assistant_text = "".join(
        e.payload["text"] for e in events if e.type == AgentStreamEventType.TEXT_DELTA
    )
    assert assistant_text == "final answer"


def test_claude_genuine_text_mismatch_still_errors() -> None:
    """When the final assistant text snapshot neither matches nor extends the
    streamed deltas (a genuine protocol inconsistency), the adapter must still
    fail closed with an ERROR event rather than silently dropping or
    duplicating text."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    lines: List[Dict[str, Any]] = [
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "msg1"}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "streamed"},
            },
        },
        {"type": "stream_event", "event": {"type": "message_stop"}},
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "different snapshot"}]},
        },
        {"type": "result", "subtype": "success"},
    ]

    events: List[Any] = []
    for line in lines:
        events.extend(adapter.normalize_line(line, ctx))

    assert any(e.type == AgentStreamEventType.ERROR for e in events)


def test_claude_streamed_tool_use_with_block_index_emits_single_tool_start() -> None:
    """A streaming tool_use block carries its content-block ``index`` on
    ``content_block_start``, every ``input_json_delta``, and
    ``content_block_stop``. The adapter must assemble the partial JSON into the
    tool's arguments and emit exactly one ``TOOL_CALL_STARTED`` at
    ``content_block_stop`` — not one per delta, and not a duplicate from the
    final assistant snapshot."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    lines: List[Dict[str, Any]] = [
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "msg1"}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "tu1",
                    "name": "WebSearch",
                    "input": {},
                },
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '{"q":"'},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": 'poem"}'},
            },
        },
        {"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}},
        {"type": "stream_event", "event": {"type": "message_stop"}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu1",
                        "name": "WebSearch",
                        "input": {"q": "poem"},
                    },
                ]
            },
        },
        {"type": "result", "subtype": "success"},
    ]

    events: List[Any] = []
    for line in lines:
        events.extend(adapter.normalize_line(line, ctx))

    tool_starts = [e for e in events if e.type == AgentStreamEventType.TOOL_CALL_STARTED]
    assert len(tool_starts) == 1
    assert tool_starts[0].payload["name"] == "WebSearch"
    assert tool_starts[0].payload["args"] == {"q": "poem"}
    assert tool_starts[0].call_id == "tu1"


def test_claude_ask_user_question_final_snapshot_emits_approval() -> None:
    """A final assistant snapshot carrying an ``AskUserQuestion`` tool_use
    emits ``TOOL_CALL_STARTED`` plus an ``approval_required`` event whose
    questions are normalized to the approval-card shape. Option ids default to
    the option label so the submitted answer is self-describing (Claude's own
    tool call carries no option ids). The per-option ``description`` is the
    tradeoff line the card shows under the label, so it survives normalization."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    raw = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_ask1",
                    "name": "AskUserQuestion",
                    "input": {
                        "questions": [
                            {
                                "question": "Which approach should I take?",
                                "header": "Approach",
                                "multiSelect": False,
                                "options": [
                                    {"label": "Fast", "description": "Ship quickly"},
                                    {"label": "Safe", "description": "More tests"},
                                ],
                            }
                        ]
                    },
                }
            ]
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    types = [event.type for event in events]
    assert AgentStreamEventType.TOOL_CALL_STARTED in types
    assert AgentStreamEventType.APPROVAL_REQUIRED in types
    approval = next(e for e in events if e.type == AgentStreamEventType.APPROVAL_REQUIRED)
    assert approval.call_id == "tu_ask1"
    assert approval.payload["kind"] == "ask_question"
    assert approval.payload["title"] == "Approach"
    question = approval.payload["questions"][0]
    assert question["id"] == "0"
    assert question["prompt"] == "Which approach should I take?"
    assert question["allow_multiple"] is False
    assert question["options"] == [
        {"id": "Fast", "label": "Fast", "description": "Ship quickly"},
        {"id": "Safe", "label": "Safe", "description": "More tests"},
    ]


def test_claude_ask_user_question_streaming_emits_approval_once() -> None:
    """Streaming an ``AskUserQuestion`` block (start/delta/stop) and then the
    final assistant snapshot emits exactly one ``approval_required`` — the
    streaming path and the snapshot path are deduplicated by
    ``emitted_tool_call_ids`` (same as ``TOOL_CALL_STARTED``)."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    ask_input = {
        "questions": [
            {
                "question": "Proceed?",
                "header": "Confirm",
                "multiSelect": True,
                "options": [{"label": "Yes"}, {"label": "No"}],
            }
        ]
    }
    lines: List[Dict[str, Any]] = [
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "msg1"}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "tu_ask2",
                    "name": "AskUserQuestion",
                    "input": {},
                },
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(ask_input),
                },
            },
        },
        {"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}},
        {"type": "stream_event", "event": {"type": "message_stop"}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_ask2",
                        "name": "AskUserQuestion",
                        "input": ask_input,
                    },
                ]
            },
        },
        {"type": "result", "subtype": "success"},
    ]

    events: List[Any] = []
    for line in lines:
        events.extend(adapter.normalize_line(line, ctx))

    approvals = [e for e in events if e.type == AgentStreamEventType.APPROVAL_REQUIRED]
    assert len(approvals) == 1
    assert approvals[0].call_id == "tu_ask2"
    assert approvals[0].payload["questions"][0]["allow_multiple"] is True
    tool_starts = [e for e in events if e.type == AgentStreamEventType.TOOL_CALL_STARTED]
    assert len(tool_starts) == 1


def test_claude_ask_user_question_malformed_args_emits_no_approval() -> None:
    """An ``AskUserQuestion`` call with no renderable questions emits only the
    ordinary tool row — no ``approval_required`` card."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    raw = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_bad",
                    "name": "AskUserQuestion",
                    "input": {"questions": []},
                }
            ]
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    types = [event.type for event in events]
    assert AgentStreamEventType.TOOL_CALL_STARTED in types
    assert AgentStreamEventType.APPROVAL_REQUIRED not in types


def test_claude_tool_snapshot_before_block_stop_emits_single_tool_start() -> None:
    """Claude 2.1.159 emits the top-level assistant tool_use snapshot before
    content_block_stop. The snapshot announces the call and the later block
    stop must be deduplicated; the inverse ordering is covered separately."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    lines: List[Dict[str, Any]] = [
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "msg1"}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "tu1",
                    "name": "WebSearch",
                    "input": {},
                },
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"q":"poem"}',
                },
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "msg1",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu1",
                        "name": "WebSearch",
                        "input": {"q": "poem"},
                    }
                ],
            },
        },
        {
            "type": "stream_event",
            "event": {"type": "content_block_stop", "index": 1},
        },
    ]

    events: List[Any] = []
    for line in lines:
        events.extend(adapter.normalize_line(line, ctx))

    tool_starts = [e for e in events if e.type == AgentStreamEventType.TOOL_CALL_STARTED]
    assert len(tool_starts) == 1
    assert tool_starts[0].payload["args"] == {"q": "poem"}
    assert tool_starts[0].call_id == "tu1"


def test_claude_malformed_streamed_tool_args_fall_back_to_final_snapshot() -> None:
    """A truncated input_json_delta is not authoritative. The adapter must
    wait for the final assistant snapshot instead of emitting raw partial JSON
    and suppressing the complete tool arguments."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    lines: List[Dict[str, Any]] = [
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "msg1"}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "tu1",
                    "name": "WebSearch",
                    "input": {},
                },
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '{"q":"poem'},
            },
        },
        {"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}},
        {
            "type": "assistant",
            "message": {
                "id": "msg1",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu1",
                        "name": "WebSearch",
                        "input": {"q": "complete poem query"},
                    }
                ],
            },
        },
    ]

    events: List[Any] = []
    for line in lines:
        events.extend(adapter.normalize_line(line, ctx))

    tool_starts = [e for e in events if e.type == AgentStreamEventType.TOOL_CALL_STARTED]
    assert len(tool_starts) == 1
    assert tool_starts[0].payload["args"] == {"q": "complete poem query"}


def test_claude_final_only_two_assistant_messages_scoped_by_message_id() -> None:
    """Final-only transcripts (no ``stream_event`` wrappers) can contain two
    top-level ``assistant`` rows in one turn with different provider message
    ids — e.g. ``msg_389`` (thinking + tool_use) then ``msg_3b0`` (thinking +
    text) separated by a user ``tool_result``. The adapter must scope
    text/thinking accumulation to the provider message id so the second
    message's thinking snapshot reconciles against its own content, not the
    first message's accumulated thinking. Without this, the second message's
    thinking fails the ``startswith`` check and the turn errors out."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    lines: List[Dict[str, Any]] = [
        {
            "type": "assistant",
            "message": {
                "id": "msg_389",
                "content": [
                    {"type": "thinking", "thinking": "pre-tool thinking"},
                    {
                        "type": "tool_use",
                        "id": "tu1",
                        "name": "WebSearch",
                        "input": {"q": "poem"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "found"}]
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "msg_3b0",
                "content": [
                    {"type": "thinking", "thinking": "post-tool thinking"},
                    {"type": "text", "text": "final answer"},
                ],
            },
        },
        {"type": "result", "subtype": "success"},
    ]

    events: List[Any] = []
    for line in lines:
        events.extend(adapter.normalize_line(line, ctx))

    types = [e.type for e in events]
    assert AgentStreamEventType.ERROR not in types
    thinking_text = "".join(
        e.payload["text"] for e in events if e.type == AgentStreamEventType.THINKING_DELTA
    )
    assert "pre-tool thinking" in thinking_text
    assert "post-tool thinking" in thinking_text
    assistant_text = "".join(
        e.payload["text"] for e in events if e.type == AgentStreamEventType.TEXT_DELTA
    )
    assert assistant_text == "final answer"


def test_claude_consecutive_same_message_id_rows_accumulate() -> None:
    """When two top-level ``assistant`` rows share the same provider message
    id (e.g. a thinking row followed by a tool_use row for the same message),
    the accumulator must NOT reset between them — they are fragments of one
    message. Resetting would drop the thinking before the tool_use snapshot
    reconciles."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    lines: List[Dict[str, Any]] = [
        {
            "type": "assistant",
            "message": {
                "id": "msg_same",
                "content": [{"type": "thinking", "thinking": "thought"}],
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "msg_same",
                "content": [{"type": "tool_use", "id": "tu1", "name": "Bash", "input": {}}],
            },
        },
        {"type": "result", "subtype": "success"},
    ]

    events: List[Any] = []
    for line in lines:
        events.extend(adapter.normalize_line(line, ctx))

    types = [e.type for e in events]
    assert AgentStreamEventType.ERROR not in types
    thinking_text = "".join(
        e.payload["text"] for e in events if e.type == AgentStreamEventType.THINKING_DELTA
    )
    assert thinking_text == "thought"


# ── Codex adapter normalization ──────────────────────────────────────────────


def test_codex_adapter_user_message_emits_turn_started():
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    adapter = CodexJsonlAdapter()
    raw = {"type": "event_msg", "payload": {"type": "user_message", "message": "hi"}}
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_STARTED
    assert events[0].payload["summary"] == "hi"


def test_codex_adapter_marks_plan_deltas_as_plan():
    """The plan stream is prose, but it is not the agent's answer.

    It shares ``text_delta`` with the answer, so the ``plan`` flag is the only
    thing that keeps a plan update out of the folded turn's delivery — without
    it, a plan arriving after the answer would be taken as the answer and the
    real one would be folded away with the process.
    """
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    adapter = CodexJsonlAdapter()
    raw = {"method": "item/plan/delta", "params": {"delta": "1. read\n2. write"}}
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TEXT_DELTA
    assert events[0].payload["text"] == "1. read\n2. write"
    assert events[0].payload["plan"] is True


def test_codex_adapter_leaves_answer_deltas_unmarked():
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    adapter = CodexJsonlAdapter()
    raw = {"method": "item/agentMessage/delta", "params": {"delta": "the answer"}}
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TEXT_DELTA
    assert "plan" not in events[0].payload


def test_codex_adapter_function_call_and_output():
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    adapter = CodexJsonlAdapter()
    call = {
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "name": "exec",
            "call_id": "fc_1",
            "arguments": '{"cmd": "ls"}',
        },
    }
    out = {
        "type": "response_item",
        "payload": {
            "type": "function_call_output",
            "call_id": "fc_1",
            "output": "file.txt",
        },
    }
    events = adapter.normalize_line(call, _ctx()) + adapter.normalize_line(out, _ctx())
    types = [e.type for e in events]
    assert AgentStreamEventType.TOOL_CALL_STARTED in types
    assert AgentStreamEventType.TOOL_CALL_COMPLETED in types
    started = next(e for e in events if e.type == AgentStreamEventType.TOOL_CALL_STARTED)
    assert started.payload["args"] == {"cmd": "ls"}


def test_codex_adapter_task_complete_emits_turn_completed():
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    adapter = CodexJsonlAdapter()
    raw = {
        "type": "event_msg",
        "payload": {"type": "task_complete", "last_agent_message": "done"},
    }
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_COMPLETED
    assert events[0].payload["summary"] == "done"


def test_codex_adapter_question_emits_approval_card():
    """A ``requestUserInput`` notification must emit a tool call plus an
    approval card whose questions are in the shared card shape."""
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    adapter = CodexJsonlAdapter()
    raw = {
        "method": "item/tool/requestUserInput",
        "params": {
            "itemId": "it-9",
            "threadId": "th-1",
            "turnId": "tu-1",
            "questions": [
                {
                    "id": "q1",
                    "question": "Pick a color",
                    "options": [{"label": "red"}, {"label": "blue"}],
                    "multiSelect": False,
                }
            ],
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    types = [e.type for e in events]
    assert AgentStreamEventType.TOOL_CALL_STARTED in types
    assert AgentStreamEventType.APPROVAL_REQUIRED in types
    started = next(e for e in events if e.type == AgentStreamEventType.TOOL_CALL_STARTED)
    assert started.payload["name"] == "request_user_input"
    assert started.call_id == "it-9"
    approval = next(e for e in events if e.type == AgentStreamEventType.APPROVAL_REQUIRED)
    assert approval.payload["kind"] == "ask_question"
    assert approval.payload["tool_call_id"] == "it-9"
    questions = approval.payload["questions"]
    assert questions == [
        {
            "id": "q1",
            "prompt": "Pick a color",
            "options": [
                {"id": "red", "label": "red"},
                {"id": "blue", "label": "blue"},
            ],
            "allow_multiple": False,
        }
    ]


def test_codex_adapter_question_legacy_method_alias():
    """The legacy ``tool/requestUserInput`` method must be handled identically."""
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    adapter = CodexJsonlAdapter()
    raw = {
        "method": "tool/requestUserInput",
        "params": {
            "itemId": "it-2",
            "questions": [{"id": "q", "question": "Continue?", "options": [{"label": "yes"}]}],
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    assert any(e.type == AgentStreamEventType.APPROVAL_REQUIRED for e in events)


def test_codex_adapter_question_multiselect_and_header_fallback():
    """``multiSelect`` maps to ``allow_multiple``; a missing ``question`` falls
    back to ``header``; option ids are the labels."""
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    adapter = CodexJsonlAdapter()
    raw = {
        "method": "item/tool/requestUserInput",
        "params": {
            "itemId": "it-3",
            "questions": [
                {
                    "id": "q1",
                    "header": "Choose tags",
                    "options": [{"label": "a"}, {"label": "b"}],
                    "multiSelect": True,
                }
            ],
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    approval = next(e for e in events if e.type == AgentStreamEventType.APPROVAL_REQUIRED)
    question = approval.payload["questions"][0]
    assert question["prompt"] == "Choose tags"
    assert question["allow_multiple"] is True


def test_codex_adapter_question_skips_invalid_entries():
    """Questions missing an id/prompt or with malformed options are skipped; an empty
    question list yields no events."""
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    adapter = CodexJsonlAdapter()
    raw = {
        "method": "item/tool/requestUserInput",
        "params": {
            "itemId": "it-4",
            "questions": [
                {"question": "no id", "options": [{"label": "x"}]},
                {"id": "q2", "options": [{"label": "x"}]},  # no prompt/header
                {"id": "q3", "question": "malformed options", "options": [{}]},
                {
                    "id": "q4",
                    "question": "valid",
                    "options": [{"label": "ok"}],
                },
            ],
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    approval = next(e for e in events if e.type == AgentStreamEventType.APPROVAL_REQUIRED)
    questions = approval.payload["questions"]
    assert [q["id"] for q in questions] == ["q4"]

    # No questions at all → no events.
    empty = adapter.normalize_line(
        {
            "method": "item/tool/requestUserInput",
            "params": {"itemId": "it-5", "questions": []},
        },
        _ctx(),
    )
    assert empty == []


# ── SSE live stream: session deletion ───────────────────────────────────────


def _sse_session(workspace_id: str, session_id: str) -> ManagedSession:
    now = datetime.now(timezone.utc)
    return ManagedSession(
        id=session_id,
        workspace_id=workspace_id,
        tab_id="tab-sse",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.CLAUDE,
        status=ManagedSessionStatus.IDLE,
        title="sse",
        workspace_path="/tmp",
        tmux_session="tmux-sse",
        created_at=now,
        updated_at=now,
    )


def test_sse_live_stream_terminates_when_session_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live SSE connection must error out (not heartbeat forever) when its
    session is deleted.

    We drive the endpoint's async generator directly (TestClient buffers
    infinite SSE responses and would hang).
    """
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_id = "ws-sse-del"
    session_id = "s-sse-del"
    workspace_manager.sessions[session_id] = _sse_session(workspace_id, session_id)

    # Adapter reports structured=True so the stream enters the live loop.
    mock_adapter = MagicMock()
    mock_adapter.capabilities.return_value = StreamCapabilities(
        structured=True, adapter_id="mock", schema_version=1
    )
    monkeypatch.setattr(agent_stream_api, "get_adapter_for_session", lambda s: mock_adapter)

    manager = agent_stream_api._get_tailer_manager()

    async def _fake_subscribe(session: ManagedSession) -> asyncio.Queue:
        return asyncio.Queue()

    monkeypatch.setattr(manager, "subscribe", _fake_subscribe)

    class _EmptyStore:
        async def read_since(self, since: int, limit: int = 200) -> AgentStreamEventPage:
            return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)

    monkeypatch.setattr(manager, "get_store", lambda ws, sid: _EmptyStore())

    fake_user = User(open_id="local", name="Local", email="local@localhost", avatar_url=None)

    async def run() -> None:
        response = await agent_stream_api.stream_live(
            managed_session_id=session_id,
            since_sequence=-1,
            current_user=fake_user,
        )
        agen = response.body_iterator.__aiter__()

        # First chunk is the "hello" event.
        hello = await agen.__anext__()
        assert isinstance(hello, str)
        assert hello.startswith("event: hello")

        # Delete the session out from under the stream.
        workspace_manager.sessions.pop(session_id, None)

        # The stream must emit an error event and then end (no endless
        # heartbeats). Guard with a timeout so a regression fails fast.
        error_chunk = await asyncio.wait_for(agen.__anext__(), timeout=5.0)
        assert isinstance(error_chunk, str)
        assert error_chunk.startswith("event: error")
        assert "session was deleted" in error_chunk

        # Generator should terminate after the error event.
        with pytest.raises(StopAsyncIteration):
            await agen.__anext__()

    asyncio.run(run())


# ── long-poll wait: session deletion ─────────────────────────────────────────


def test_wait_stream_events_raises_structured_unavailable_when_session_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``wait_stream_events`` must detect a session removed after endpoint
    entry/subscription and raise the structured-unavailable HTTP error (409)
    promptly — it must not block for the full request timeout.

    Driven directly against the endpoint coroutine (no TestClient, which would
    serialize/deserialize and could mask the raise). The store's ``read_since``
    removes the session as a side effect so the deletion is observed on the
    first loop iteration, right after subscribe.
    """
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_id = "ws-wait-del"
    session_id = "s-wait-del"
    workspace_manager.sessions[session_id] = _sse_session(workspace_id, session_id)

    mock_adapter = MagicMock()
    mock_adapter.capabilities.return_value = StreamCapabilities(
        structured=True, adapter_id="mock", schema_version=1
    )
    monkeypatch.setattr(agent_stream_api, "get_adapter_for_session", lambda s: mock_adapter)

    manager = agent_stream_api._get_tailer_manager()

    async def _fake_subscribe(session: ManagedSession) -> asyncio.Queue:
        return asyncio.Queue()

    monkeypatch.setattr(manager, "subscribe", _fake_subscribe)

    class _DeletingStore:
        """On the first read, remove the session out from under the waiter."""

        def __init__(self) -> None:
            self.calls = 0

        async def read_since(self, since: int, limit: int = 200) -> AgentStreamEventPage:
            self.calls += 1
            # Simulate the session being deleted after subscribe but while the
            # waiter is inside its poll loop.
            workspace_manager.sessions.pop(session_id, None)
            return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)

    deleting_store = _DeletingStore()
    monkeypatch.setattr(manager, "get_store", lambda ws, sid: deleting_store)

    fake_user = User(open_id="local", name="Local", email="local@localhost", avatar_url=None)
    payload = agent_stream_api.AgentStreamWaitRequest(
        since_sequence=-1,
        # Long timeout: if the waiter fails to detect deletion promptly, this
        # test would hang for the full duration. The deletion-detection branch
        # must short-circuit well before it.
        timeout_seconds=30.0,
    )

    async def run() -> None:
        with pytest.raises(HTTPException) as exc_info:
            await agent_stream_api.wait_stream_events(
                managed_session_id=session_id,
                payload=payload,
                current_user=fake_user,
            )
        assert exc_info.value.status_code == 409
        # The store must have been consulted at least once (proving we entered
        # the loop after subscribe) and the session must be gone.
        assert deleting_store.calls >= 1
        assert workspace_manager.sessions.get(session_id) is None

    # Guard against a regression that waits out the full timeout.
    asyncio.run(asyncio.wait_for(run(), timeout=5.0))


# ── Native transport push consumer (SessionTailer._run_native) ───────────────


class _FakeNativeTransport:
    """A minimal ProviderSession stand-in backed by an asyncio.Queue.

    Records pushed onto ``_records`` are returned by ``read_line``. The
    tailer's push consumer awaits ``read_line`` directly — no polling.
    """

    session: ManagedSession
    active_thread_id: Optional[str]

    def accepts_notification(self, record):
        return True

    def __init__(
        self,
        eof_is_fatal: bool = False,
        goal_completion_requires_provider_event: bool = False,
    ) -> None:
        self._started = True
        self._records: asyncio.Queue = asyncio.Queue()
        self.eof_is_fatal = eof_is_fatal
        self.keep_alive_when_idle = False
        self.goal_completion_requires_provider_event = goal_completion_requires_provider_event
        self.stop_called = False
        self.sent_messages: List[Tuple[str, List[bytes]]] = []
        self._turn_in_flight = False
        # Mirrors the real one-shot transport's stdout generation. Records may
        # be enqueued as ``(generation, payload)``; stale-generation records are
        # discarded, plain payloads are always current-generation.
        self._stdout_generation = 0
        # Per-turn exit error surfaced to the tailer on EOF. ``None`` means
        # the last turn exited cleanly.
        self.exit_error: Optional[str] = None
        self.last_error: Optional[str] = None

    async def start(self) -> None:
        self._started = True

    def _invalidate_stdout_stream(self) -> None:
        self._stdout_generation += 1

    async def stop(self) -> None:
        # Mirror the real ProviderSession.stop: retire the one-shot stream and
        # release the turn guard (see native.py _terminate_process + _end_turn).
        self.stop_called = True
        self._invalidate_stdout_stream()
        self._turn_in_flight = False

    async def cancel_active_turn(self) -> None:
        self._invalidate_stdout_stream()
        self._turn_in_flight = False

    async def read_line(self):
        while True:
            item = await self._records.get()
            if isinstance(item, tuple):
                generation, record = item
                if generation != self._stdout_generation:
                    continue
                return record
            return item

    async def send_message(self, text: str, images: List[bytes]) -> None:
        self._turn_in_flight = True
        self.sent_messages.append((text, images))

    async def answer_pending_question(self, answers: Any) -> bool:
        """Mirrors the base ``ProviderSession`` (no blocking-question channel).

        Codex tests override this with an ``AsyncMock(return_value=True)`` to
        simulate the transport consuming the answer as the JSON-RPC response.
        """
        return False

    @property
    def turn_in_flight(self) -> bool:
        return self._turn_in_flight

    def acknowledge_turn_complete(self) -> None:
        """Release the turn guard after the tailer consumes the turn-end signal.

        Mirrors the one-shot ProviderSession: retire the stdout generation so a
        lingering child's later records/EOF are dropped, then end the turn.
        """
        if not self.eof_is_fatal:
            self._invalidate_stdout_stream()
        self._turn_in_flight = False

    def _end_turn(self) -> None:
        self._turn_in_flight = False

    def maybe_capture_conversation_id(self, record) -> None:
        pass


def _as_provider_session(transport: _FakeNativeTransport) -> ProviderSession:
    # This test double intentionally implements only the observed transport contract.
    return cast(ProviderSession, transport)


@pytest.mark.asyncio
async def test_direct_tab_route_reuses_durable_tab_incarnation_and_rejects_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api
    from claude_hub.services import goal_run as goal_run_service
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.ttyd_manager import TTYDManager, TTYDProcess

    _isolate_state_root(monkeypatch, tmp_path)
    created_at = datetime(2026, 1, 2, 3, 4, 5)
    process = TTYDProcess(
        tab_id="direct-incarnation",
        port=12503,
        name="Direct incarnation",
        cwd=str(tmp_path),
        created_at=created_at,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    tabs = TTYDManager.__new__(TTYDManager)
    tabs._maso_archive_source = None
    tabs.processes = {process.tab_id: process}
    monkeypatch.setattr(agent_stream_api.ttyd_manager, "get_tab", tabs.get_tab)
    goal_manager = SimpleNamespace(
        current=lambda _tab_id: None,
        refresh_current=AsyncMock(return_value=None),
        store=SimpleNamespace(review_steer_receipt=lambda *_: None),
    )
    monkeypatch.setattr(goal_run_service, "get_goal_manager", lambda: goal_manager)

    transport = _FakeNativeTransport()

    def create_transport(session: ManagedSession, **_kwargs: Any) -> ProviderSession:
        transport.session = session
        transport.active_thread_id = None
        return _as_provider_session(transport)

    monkeypatch.setattr(tailer_module, "create_native_session", create_transport)
    manager = TailerManager(agent_stream_api._terminal_tab_stream_session_by_id)
    monkeypatch.setattr(agent_stream_api, "_tab_tailer_manager", manager)

    first = agent_stream_api._terminal_tab_stream_session(process.tab_id)
    second = agent_stream_api._terminal_tab_stream_session(process.tab_id)
    assert first is not None and second is not None
    assert first.created_at == second.created_at == process.created_at
    owner = await manager._get_or_create(first)
    assert await manager._get_or_create(second) is owner
    assert owner.matches_session(second)

    result = await agent_stream_api.send_tab_stream_input(
        process.tab_id,
        agent_stream_api.AgentStreamSendRequest(
            text="hello",
            client_turn_id="direct-incarnation-turn",
        ),
        User(open_id="ou-direct", name="Direct User", email="direct@example.test"),
    )
    assert result == {"ok": True}
    assert transport.sent_messages == [("hello", [])]
    assert manager.get_tailer(first.id) is owner

    replacement = TTYDProcess(
        tab_id=process.tab_id,
        port=12504,
        name="Replacement incarnation",
        cwd=str(tmp_path),
        created_at=created_at + timedelta(seconds=1),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    tabs.processes[process.tab_id] = replacement
    replaced = agent_stream_api._terminal_tab_stream_session(process.tab_id)
    assert replaced is not None
    assert replaced.created_at != first.created_at
    with pytest.raises(HTTPException) as exc_info:
        await agent_stream_api.send_tab_stream_input(
            process.tab_id,
            agent_stream_api.AgentStreamSendRequest(
                text="replacement",
                client_turn_id="replacement-turn",
            ),
            User(open_id="ou-direct", name="Direct User", email="direct@example.test"),
        )
    assert exc_info.value.status_code == 409
    assert transport.sent_messages == [("hello", [])]

    tabs.processes[process.tab_id] = process
    await manager.stop_all()


def _native_session(agent_type: AgentType = AgentType.CLAUDE) -> ManagedSession:
    return ManagedSession(
        id="sess-native",
        workspace_id="ws-1",
        tab_id="tab-native",
        role=WorkspaceSessionRole.WORKER,
        agent_type=agent_type,
        status=ManagedSessionStatus.IDLE,
        title="native",
        workspace_path="/tmp",
        tmux_session="tmux-native",
        target=ExecutionTarget.LOCAL,
        solo_mode=False,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


def _isolate_state_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the durable event store at ``tmp_path`` for one test.

    ``AgentStreamStore`` is a per-(workspace, session) JSONL file under
    ``STATE_ROOT``; without isolation, tests sharing a session id read each
    other's persisted events and writes land under the live state dir. The
    store reads ``STATE_ROOT`` at call time, so monkeypatching the module
    attribute (not the ``WorkspaceManager`` instance shadowing it in
    ``claude_hub.services``) is what takes effect.
    """
    import importlib

    wm_module = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_module, "STATE_ROOT", tmp_path)


async def _wait_for_store_event(
    store: AgentStreamStore, event_type: AgentStreamEventType, timeout: float = 2.0
) -> AgentStreamEvent:
    """Poll the persisted store until an event of ``event_type`` appears."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        page = await store.read_since(-1, limit=500)
        for event in page.events:
            if event.type == event_type:
                return event
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for persisted {event_type}")


@pytest.mark.asyncio
async def test_cancel_turn_closes_orphaned_durable_turn_after_restart(
    store: AgentStreamStore,
) -> None:
    """Stop must repair a turn left open by a previous backend process.

    After a restart the new native transport has no in-memory active turn, but
    the frontend still derives its Stop/Queue state from the durable stream.
    Cancelling must append the missing terminal event instead of returning a
    successful HTTP response with ``cancelled=false`` forever.
    """
    from claude_hub.services.agent_stream.base import NormalizeContext
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=7,
        turn_id="turn-orphaned",
    )
    await store.append(ctx.event(AgentStreamEventType.TURN_STARTED, {"summary": "unfinished"}))
    await store.append(ctx.event(AgentStreamEventType.TEXT_DELTA, {"text": "partial"}))

    observed: List[AgentStreamEvent] = []

    async def observer(event: AgentStreamEvent) -> None:
        observed.append(event)

    transport = _FakeNativeTransport()
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
        post_persist_observers=[observer],
    )

    assert transport.turn_in_flight is False
    assert await tailer.cancel_turn() is True

    # The terminalization must also fire post-persist observers: that is the
    # only signal a scheduled Chat run (or Goal) gets that its dead turn ended,
    # so its FIFO queue can drain. Regression: the orphan path persisted the
    # terminal edges but never notified, stranding scheduled runs as RUNNING.
    await asyncio.sleep(0)
    assert any(
        event.type == AgentStreamEventType.TURN_COMPLETED and event.turn_id == "turn-orphaned"
        for event in observed
    )

    page = await store.read_since(-1, limit=10)
    assert [event.type for event in page.events] == [
        AgentStreamEventType.TURN_STARTED,
        AgentStreamEventType.TEXT_DELTA,
        AgentStreamEventType.ERROR,
        AgentStreamEventType.TURN_COMPLETED,
    ]
    interruption = page.events[-2]
    assert interruption.turn_id == "turn-orphaned"
    assert interruption.run_epoch == 7
    assert (
        interruption.payload["message"]
        == "Turn interrupted because its backend runtime was no longer available."
    )
    completed = page.events[-1]
    assert completed.turn_id == "turn-orphaned"
    assert completed.run_epoch == 7
    assert completed.payload["status"] == "cancelled"
    assert await tailer.cancel_turn() is False
    assert len((await store.read_since(-1, limit=10)).events) == 4


class _FakeProbeTailer:
    """Stand-in for SessionTailer in the scheduled-run liveness probe."""

    def __init__(
        self,
        *,
        turn_in_flight: bool,
        active_turn_id: Optional[str] = None,
        cancel_result: bool = False,
        cancel_raises: bool = False,
        orphan: Any = None,
    ) -> None:
        self.native_transport = (
            SimpleNamespace(turn_in_flight=turn_in_flight) if turn_in_flight else None
        )
        self._active_turn_id = active_turn_id
        self._cancel_result = cancel_result
        self._cancel_raises = cancel_raises
        self.cancel_calls: List[Optional[str]] = []
        self.store = SimpleNamespace(
            latest_unfinished_turn=AsyncMock(return_value=orphan),
        )

    async def cancel_turn(self, expected_turn_id: Optional[str] = None) -> bool:
        self.cancel_calls.append(expected_turn_id)
        if self._cancel_raises:
            raise RuntimeError("terminalization failed")
        return self._cancel_result


def _patch_probe_tab(monkeypatch: pytest.MonkeyPatch, tailer: Optional[_FakeProbeTailer]) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    monkeypatch.setattr(
        agent_stream_api,
        "_terminal_tab_stream_session",
        lambda tab_id: SimpleNamespace(id=f"terminal-tab-{tab_id}"),
    )
    monkeypatch.setattr(
        agent_stream_api,
        "_get_tab_tailer_manager",
        lambda: SimpleNamespace(get_tailer=lambda session_id: tailer),
    )


@pytest.mark.asyncio
async def test_scheduled_liveness_guard_owned_by_other_turn_is_not_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raised provider guard — even for a NEWER unrelated turn — means busy.

    A human composer message can own the guard while a stale scheduled run is
    unreconciled; the reaper must not call that run dead and redispatch into
    the live turn.
    """
    from claude_hub.api import agent_stream as agent_stream_api

    tailer = _FakeProbeTailer(turn_in_flight=True, active_turn_id="turn-B")
    _patch_probe_tab(monkeypatch, tailer)
    assert await agent_stream_api._scheduled_chat_turn_liveness("tab", "turn-A") == "active"
    assert tailer.cancel_calls == []  # never attempted a terminalization


@pytest.mark.asyncio
async def test_scheduled_liveness_terminalizes_idle_orphan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    tailer = _FakeProbeTailer(turn_in_flight=False, cancel_result=True)
    _patch_probe_tab(monkeypatch, tailer)
    assert await agent_stream_api._scheduled_chat_turn_liveness("tab", "turn-A") == ("terminalized")
    assert tailer.cancel_calls == ["turn-A"]


@pytest.mark.asyncio
async def test_scheduled_liveness_different_open_orphan_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle provider but a DIFFERENT unfinished turn exists: do not redeliver."""
    from claude_hub.api import agent_stream as agent_stream_api

    tailer = _FakeProbeTailer(
        turn_in_flight=False,
        cancel_result=False,
        orphan=SimpleNamespace(turn_id="turn-OTHER"),
    )
    _patch_probe_tab(monkeypatch, tailer)
    assert await agent_stream_api._scheduled_chat_turn_liveness("tab", "turn-A") == "unknown"


@pytest.mark.asyncio
async def test_scheduled_liveness_idle_with_no_orphan_is_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    tailer = _FakeProbeTailer(turn_in_flight=False, cancel_result=False, orphan=None)
    _patch_probe_tab(monkeypatch, tailer)
    assert await agent_stream_api._scheduled_chat_turn_liveness("tab", "turn-A") == "dead"


@pytest.mark.asyncio
async def test_scheduled_liveness_terminalization_error_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    tailer = _FakeProbeTailer(turn_in_flight=False, cancel_raises=True)
    _patch_probe_tab(monkeypatch, tailer)
    assert await agent_stream_api._scheduled_chat_turn_liveness("tab", "turn-A") == "unknown"


@pytest.mark.asyncio
async def test_scheduled_liveness_missing_tab_and_tailer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    monkeypatch.setattr(agent_stream_api, "_terminal_tab_stream_session", lambda tab_id: None)
    assert await agent_stream_api._scheduled_chat_turn_liveness("gone", "turn-A") == "dead"

    monkeypatch.setattr(
        agent_stream_api,
        "_terminal_tab_stream_session",
        lambda tab_id: SimpleNamespace(id="terminal-tab-tab"),
    )
    monkeypatch.setattr(
        agent_stream_api,
        "_get_tab_tailer_manager",
        lambda: SimpleNamespace(get_tailer=lambda session_id: None),
    )
    assert await agent_stream_api._scheduled_chat_turn_liveness("tab", "turn-A") == "unknown"


@pytest.mark.asyncio
async def test_starting_tailer_surfaces_orphaned_turn_after_restart(
    store: AgentStreamStore,
) -> None:
    """First-touch history loading must explain a previous runtime loss."""
    from claude_hub.services.agent_stream.base import NormalizeContext
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=8,
        turn_id="turn-reloaded",
    )
    await store.append(ctx.event(AgentStreamEventType.TURN_STARTED, {"summary": "unfinished"}))

    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(_FakeNativeTransport()),
    )

    await tailer.start()
    page = await store.read_since(-1, limit=10)
    await tailer.stop()

    assert [event.type for event in page.events] == [
        AgentStreamEventType.TURN_STARTED,
        AgentStreamEventType.ERROR,
        AgentStreamEventType.TURN_COMPLETED,
    ]
    assert page.events[1].turn_id == "turn-reloaded"
    assert (
        page.events[1].payload["message"]
        == "Turn interrupted because its backend runtime was no longer available."
    )


@pytest.mark.asyncio
async def test_user_cancel_does_not_report_runtime_interruption(
    store: AgentStreamStore,
) -> None:
    """A deliberate Stop remains a normal cancellation, not a failure alert."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    transport = _FakeNativeTransport()
    observed: List[AgentStreamEvent] = []
    observed_completion = asyncio.Event()

    async def observe(event: AgentStreamEvent) -> None:
        observed.append(event)
        observed_completion.set()

    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
        post_persist_observers=[observe],
    )
    await tailer.send_message("hello", [], client_turn_id="turn-user-stop")

    assert await tailer.cancel_turn() is True
    await asyncio.wait_for(observed_completion.wait(), timeout=0.5)

    page = await store.read_since(-1, limit=10)
    assert AgentStreamEventType.ERROR not in [event.type for event in page.events]
    assert page.events[-1].type == AgentStreamEventType.TURN_COMPLETED
    assert page.events[-1].payload["status"] == "cancelled"
    assert [(event.turn_id, event.payload["status"]) for event in observed] == [
        ("turn-user-stop", "cancelled")
    ]


@pytest.mark.asyncio
async def test_cancel_turn_rejects_stale_expected_turn_id(
    store: AgentStreamStore,
) -> None:
    """A delayed Goal stop must never cancel a newer user or Goal turn."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    transport = _FakeNativeTransport()
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    await tailer.send_message("new turn", [], client_turn_id="turn-new")

    assert await tailer.cancel_turn(expected_turn_id="turn-old") is False
    assert transport.turn_in_flight is True
    assert tailer._active_turn_id == "turn-new"
    assert [event.type for event in (await store.read_since(-1, limit=10)).events] == [
        AgentStreamEventType.TURN_STARTED
    ]

    assert await tailer.cancel_turn(expected_turn_id="turn-new") is True


@pytest.mark.asyncio
async def test_external_retirement_distinguishes_not_started_and_matching_active(
    store: AgentStreamStore,
) -> None:
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    transport = _FakeNativeTransport()
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(ProviderSession, transport),
    )

    assert (
        await tailer.retire_external_turn("turn-not-started") == ExternalTurnRetirement.NOT_STARTED
    )

    await tailer.send_message("hello", [], client_turn_id="turn-active")
    assert (
        await tailer.retire_external_turn("turn-active")
        == ExternalTurnRetirement.CANCELLED_MATCHING
    )
    assert transport.turn_in_flight is False
    assert transport.sent_messages == [("hello", [])]


@pytest.mark.asyncio
async def test_external_retirement_waits_for_provider_teardown(
    store: AgentStreamStore,
) -> None:
    """External delivery is not retired until provider cancellation finishes."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    transport = _FakeNativeTransport()
    cancel_started = asyncio.Event()
    release_cancel = asyncio.Event()

    async def delayed_cancel() -> None:
        cancel_started.set()
        await release_cancel.wait()
        transport._turn_in_flight = False

    transport.cancel_active_turn = delayed_cancel  # type: ignore[method-assign]
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(ProviderSession, transport),
    )
    await tailer.send_message("hello", [], client_turn_id="turn-active")

    retirement = asyncio.create_task(tailer.retire_external_turn("turn-active"))
    await asyncio.wait_for(cancel_started.wait(), timeout=0.5)
    assert not retirement.done()

    release_cancel.set()
    assert await retirement == ExternalTurnRetirement.CANCELLED_MATCHING


@pytest.mark.asyncio
async def test_external_retirement_propagates_provider_teardown_failure(
    store: AgentStreamStore,
) -> None:
    """A failed provider stop cannot be reported as a safe external retirement."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    transport = _FakeNativeTransport()

    async def fail_cancel() -> None:
        raise RuntimeError("provider still running")

    transport.cancel_active_turn = fail_cancel  # type: ignore[method-assign]
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(ProviderSession, transport),
    )
    await tailer.send_message("hello", [], client_turn_id="turn-active")

    with pytest.raises(RuntimeError, match="native provider turn cancellation failed"):
        await tailer.retire_external_turn("turn-active")


@pytest.mark.asyncio
async def test_external_retirement_preserves_different_active_turn(
    store: AgentStreamStore,
) -> None:
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    transport = _FakeNativeTransport()
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(ProviderSession, transport),
    )
    await tailer.send_message("new turn", [], client_turn_id="turn-new")

    assert await tailer.retire_external_turn("turn-old") == ExternalTurnRetirement.DIFFERENT_TURN
    assert transport.turn_in_flight is True
    assert tailer._active_turn_id == "turn-new"

    assert (
        await tailer.retire_external_turn("turn-new") == ExternalTurnRetirement.CANCELLED_MATCHING
    )


@pytest.mark.asyncio
async def test_external_retirement_preserves_completed_turn(
    store: AgentStreamStore,
) -> None:
    """A shutdown race after completion must not authorize same-id replay."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    transport = _FakeNativeTransport(eof_is_fatal=False)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(ProviderSession, transport),
    )
    queue = await tailer.subscribe()
    await tailer.send_message("hello", [], client_turn_id="turn-completed")
    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (
        AgentStreamEventType.TURN_STARTED
    )
    transport._records.put_nowait({"type": "result", "subtype": "success"})
    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (
        AgentStreamEventType.TURN_COMPLETED
    )

    assert (
        await tailer.retire_external_turn("turn-completed")
        == ExternalTurnRetirement.ALREADY_TERMINAL
    )
    assert transport.sent_messages == [("hello", [])]
    await tailer.stop()


@pytest.mark.asyncio
async def test_external_retirement_cancels_matching_orphan_but_not_a_different_one(
    store: AgentStreamStore,
) -> None:
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=9,
        turn_id="turn-orphan",
    )
    await store.append(ctx.event(AgentStreamEventType.TURN_STARTED, {"summary": "old"}))
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(ProviderSession, _FakeNativeTransport()),
    )

    assert await tailer.retire_external_turn("turn-other") == ExternalTurnRetirement.DIFFERENT_TURN
    assert (
        await tailer.retire_external_turn("turn-orphan")
        == ExternalTurnRetirement.CANCELLED_MATCHING
    )


@pytest.mark.asyncio
async def test_external_retirement_fails_closed_on_corrupt_history(
    store: AgentStreamStore,
) -> None:
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("not-json\n")
    session = _native_session()
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(ProviderSession, _FakeNativeTransport()),
    )

    with pytest.raises(RuntimeError, match="corrupt agent stream"):
        await tailer.retire_external_turn("turn-maybe-ran")


@pytest.mark.asyncio
async def test_cancel_turn_rejects_stale_expected_orphan_id(
    store: AgentStreamStore,
) -> None:
    """The expected-turn fence also applies after a backend restart."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=9,
        turn_id="turn-new-orphan",
    )
    await store.append(ctx.event(AgentStreamEventType.TURN_STARTED, {"summary": "new"}))
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(_FakeNativeTransport()),
    )

    assert await tailer.cancel_turn(expected_turn_id="turn-old") is False
    assert [event.type for event in (await store.read_since(-1, limit=10)).events] == [
        AgentStreamEventType.TURN_STARTED
    ]


@pytest.mark.asyncio
async def test_stopping_tailer_terminalizes_active_native_turn(
    store: AgentStreamStore,
) -> None:
    """Graceful reload/shutdown must not strand the active turn in history."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    transport = _FakeNativeTransport()
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    await tailer.start()
    await tailer.send_message("hello", [], client_turn_id="turn-shutdown")

    await tailer.stop()

    page = await store.read_since(-1, limit=10)
    interruptions = [event for event in page.events if event.type == AgentStreamEventType.ERROR]
    assert len(interruptions) == 1
    assert interruptions[0].turn_id == "turn-shutdown"
    assert (
        interruptions[0].payload["message"]
        == "Turn interrupted because its backend runtime was no longer available."
    )
    completed = [
        event for event in page.events if event.type == AgentStreamEventType.TURN_COMPLETED
    ]
    assert len(completed) == 1
    assert completed[0].turn_id == "turn-shutdown"
    assert completed[0].payload["status"] == "cancelled"
    assert transport.turn_in_flight is False


@pytest.mark.asyncio
async def test_stop_all_tailer_managers_includes_direct_chat_tabs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Application shutdown owns both Workspace and top-level Chat tailers."""
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_manager_mock = SimpleNamespace(
        stop_all=AsyncMock(side_effect=RuntimeError("workspace stop failed"))
    )
    tab_manager_mock = SimpleNamespace(stop_all=AsyncMock())
    monkeypatch.setattr(agent_stream_api, "_tailer_manager", workspace_manager_mock)
    monkeypatch.setattr(agent_stream_api, "_tab_tailer_manager", tab_manager_mock)

    await agent_stream_api._stop_all_tailer_managers()

    workspace_manager_mock.stop_all.assert_awaited_once()
    tab_manager_mock.stop_all.assert_awaited_once()


@pytest.mark.asyncio
async def test_native_subscriber_receives_delta_far_below_poll_interval() -> None:
    """A record pushed onto the native transport queue must reach the
    subscriber in well under ``POLL_INTERVAL_S`` (1s), proving the push
    consumer does not batch on a poll timer."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    # Let the push consumer task start and block on read_line.
    await asyncio.sleep(0.05)

    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "hello"},
            },
        }
    )

    # Must arrive in << 1s. If the tailer polled on POLL_INTERVAL_S this would
    # take up to a full second.
    evt = await asyncio.wait_for(queue.get(), timeout=0.2)
    assert evt.type == AgentStreamEventType.TEXT_DELTA
    assert evt.payload["text"] == "hello"
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_multiple_deltas_before_turn_completed() -> None:
    """Two deltas pushed before any turn_completed must both be delivered,
    proving the consumer does not wait for turn boundaries to fan out."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "foo"},
            },
        }
    )
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "bar"},
            },
        }
    )

    first = await asyncio.wait_for(queue.get(), timeout=0.2)
    second = await asyncio.wait_for(queue.get(), timeout=0.2)
    assert first.payload["text"] == "foo"
    assert second.payload["text"] == "bar"
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_runtime_is_idle_on_completion_before_one_shot_process_eof() -> None:
    """Timeline completion is the runtime-status boundary even if Claude's
    one-shot process takes longer to exit.  The send guard is released at
    ``TURN_COMPLETED`` (the provider's final record) so a long-running tool
    call that keeps the subprocess alive does not block the next turn."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
    from claude_hub.services.agent_stream.tailer import (
        TailerManager,
        get_tab_native_runtime_snapshot,
    )

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session().model_copy(update={"session_kind": SessionKind.CHAT})
    transport.session = session
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    manager = TailerManager(lambda _session_id: session)
    manager._tailers[session.id] = tailer
    queue = await tailer.subscribe()

    await tailer.send_message("hello", [], client_turn_id="turn-late-eof")
    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (
        AgentStreamEventType.TURN_STARTED
    )
    transport._records.put_nowait({"type": "result", "subtype": "success"})

    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    # The turn guard is released at TURN_COMPLETED, not at EOF, so a lingering
    # subprocess (e.g. a long-running tool call) does not block the next send.
    assert transport.turn_in_flight is False
    snapshot = get_tab_native_runtime_snapshot(session.tab_id)
    assert snapshot is not None
    assert snapshot.status == AgentRuntimeStatus.IDLE

    # A late nonzero process exit does not overwrite the provider's already
    # persisted successful terminal outcome.
    transport.exit_error = "provider exited with code 1 after completion"
    transport._records.put_nowait(None)
    await asyncio.sleep(0.05)
    assert transport.turn_in_flight is False
    snapshot = get_tab_native_runtime_snapshot(session.tab_id)
    assert snapshot is not None
    assert snapshot.status == AgentRuntimeStatus.IDLE
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_runtime_needs_attention_on_failed_completion_before_eof() -> None:
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
    from claude_hub.services.agent_stream.tailer import (
        TailerManager,
        get_tab_native_runtime_snapshot,
    )

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session().model_copy(update={"session_kind": SessionKind.CHAT})
    transport.session = session
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    manager = TailerManager(lambda _session_id: session)
    manager._tailers[session.id] = tailer
    queue = await tailer.subscribe()

    await tailer.send_message("hello", [], client_turn_id="turn-failed-late-eof")
    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (
        AgentStreamEventType.TURN_STARTED
    )
    transport._records.put_nowait(
        {"type": "result", "is_error": True, "result": "provider failure"}
    )

    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (AgentStreamEventType.ERROR)
    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    assert completed.payload["status"] == "failed"
    # The turn guard is released at TURN_COMPLETED even for failed turns.
    assert transport.turn_in_flight is False
    snapshot = get_tab_native_runtime_snapshot(session.tab_id)
    assert snapshot is not None
    assert snapshot.status == AgentRuntimeStatus.ATTENTION

    transport._records.put_nowait(None)
    await asyncio.sleep(0.05)
    assert transport.turn_in_flight is False
    snapshot = get_tab_native_runtime_snapshot(session.tab_id)
    assert snapshot is not None
    assert snapshot.status == AgentRuntimeStatus.ATTENTION
    await tailer.stop()


@pytest.mark.asyncio
async def test_idle_reap_does_not_cancel_healthy_inflight_turn(
    store: AgentStreamStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A healthy in-flight turn survives losing all subscribers (AC1).

    Regression for the false "runtime no longer available" interruption: the
    idle-reap used to cancel an in-flight turn when the tailer had zero
    subscribers for > IDLE_TTL_S (mobile backgrounding kills SSE and the
    long-poll self-expires). The tailer now keeps consuming while a turn is
    in flight and reaps only once the turn completes on its own.
    """
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)

    session = _native_session().model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.session = session
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await tailer.send_message("hello", [], client_turn_id="turn-bg")
    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (
        AgentStreamEventType.TURN_STARTED
    )

    # Simulate mobile backgrounding: every subscriber vanishes, long past TTL.
    tailer.unsubscribe(queue)
    tailer._last_subscriber_at = time.monotonic() - tailer_module.IDLE_TTL_S - 1

    # Let the idle check fire repeatedly. The healthy turn must stay alive.
    await asyncio.sleep(0.3)
    assert transport.turn_in_flight is True
    assert tailer.is_running() is True
    page = await store.read_since(-1, limit=50)
    assert not any(
        event.type == AgentStreamEventType.ERROR
        and event.payload.get("message")
        == "Turn interrupted because its backend runtime was no longer available."
        for event in page.events
    )

    # The turn is still producing records; they are persisted even with zero
    # subscribers (the tailer keeps consuming), so nothing is lost.
    transport._records.put_nowait({"type": "result", "subtype": "success"})
    await asyncio.sleep(0.2)
    assert transport.turn_in_flight is False

    # Losing the audience during a long turn does not spend the warm idle window.
    assert tailer.is_running() is True
    assert transport.stop_called is False
    await tailer.send_message("follow-up", [], client_turn_id="turn-follow-up")
    assert transport.turn_in_flight is True
    transport._records.put_nowait({"type": "result", "subtype": "success"})
    await asyncio.sleep(0.15)
    assert transport.turn_in_flight is False
    tailer._last_native_turn_completed_at -= tailer_module.IDLE_TTL_S + 1
    await asyncio.sleep(0.15)
    assert tailer.is_running() is False
    assert transport.stop_called is True


@pytest.mark.asyncio
async def test_active_long_running_turn_has_no_duration_cap(
    store: AgentStreamStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An actively streaming turn must survive beyond the old one-hour cap.

    A real code review or test run can remain productive for more than an hour.
    Wall-clock duration alone is not evidence of a hang; only model silence
    while the model is expected to stream is.
    """
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 600.0)

    session = _native_session().model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.session = session
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await tailer.send_message("run a long review", [], client_turn_id="turn-long-active")
    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (
        AgentStreamEventType.TURN_STARTED
    )

    # Two hours of total elapsed time, but provider activity was received
    # recently. The turn and its provider process must both remain alive.
    tailer._turn_in_flight_since = time.monotonic() - 7200.0
    tailer._last_event_at = time.monotonic()
    await asyncio.sleep(0.2)

    assert transport.turn_in_flight is True
    assert transport.stop_called is False
    assert tailer.is_running() is True
    page = await store.read_since(-1, limit=50)
    assert not any(event.type == AgentStreamEventType.ERROR for event in page.events)


@pytest.mark.asyncio
async def test_outstanding_tool_call_suppresses_stream_inactivity_reap(
    store: AgentStreamStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long-running tool is an external wait, not a dead model stream.

    Shell commands, test suites, builds, and subagents can remain outstanding
    beyond the streaming timeout without model deltas. The watchdog re-engages
    once the provider reports that the tool call is no longer outstanding.
    """
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 0.0)

    session = _native_session().model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.session = session
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await tailer.send_message("run the tests", [], client_turn_id="turn-long-tool")
    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (
        AgentStreamEventType.TURN_STARTED
    )

    tailer._last_event_at = time.monotonic() - 1.0
    tailer._active_tool_call_ids.add("long-test-run")
    await asyncio.sleep(0.2)
    assert transport.turn_in_flight is True
    assert transport.stop_called is False
    assert tailer.is_running() is True

    tailer._active_tool_call_ids.discard("long-test-run")
    await asyncio.sleep(0.3)
    assert transport.turn_in_flight is False
    assert transport.stop_called is True
    assert tailer.is_running() is False
    page = await store.read_since(-1, limit=50)
    assert page.events[-1].type == AgentStreamEventType.TURN_COMPLETED
    assert page.events[-1].payload["status"] == "cancelled"
    silent = [
        event
        for event in page.events
        if event.type == AgentStreamEventType.ERROR
        and event.payload.get("message") == "Turn stopped after the stream went silent."
    ]
    assert len(silent) == 1


@pytest.mark.asyncio
async def test_raw_queue_status_suppresses_inactivity_without_visible_payload(
    store: AgentStreamStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capacity queueing is read from the raw record, not the STATUS payload.

    The persisted STATUS event must keep its exact user-visible shape, while a
    raw ``queue/status`` queued/waiting notification suppresses the silence
    watchdog until a model delta or a ``ready`` state clears it.
    """
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 0.0)
    session = _native_session().model_copy(update={"session_kind": SessionKind.CHAT})
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(_FakeNativeTransport(eof_is_fatal=False)),
    )
    tailer._last_event_at = time.monotonic() - 1.0
    assert tailer._stream_inactive() is True

    tailer._note_raw_provider_wait({"method": "queue/status", "params": {"state": "queued"}})
    assert tailer._waiting_for_model_capacity is True
    assert tailer._stream_inactive() is False

    tailer._note_raw_provider_wait({"method": "queue/status", "params": {"state": "ready"}})
    assert tailer._waiting_for_model_capacity is False
    assert tailer._stream_inactive() is True


@pytest.mark.asyncio
async def test_stream_inactivity_timeout_reaps_silent_turn(
    store: AgentStreamStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn silent past the inactivity timeout is reaped.

    The model API is streaming, so a healthy turn emits events continuously.
    If no event arrives for STREAM_INACTIVITY_TIMEOUT_S, the stream is dead
    (e.g. the model backend stopped responding). The turn is terminalized
    and the subprocess reaped rather than hanging forever. This is the
    primary hang check — faster than the total-duration cap.
    """
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 0.0)

    session = _native_session().model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.session = session
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await tailer.send_message("hello", [], client_turn_id="turn-silent")
    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (
        AgentStreamEventType.TURN_STARTED
    )

    # Keep the subscriber attached (user is watching). Force the
    # last-activity stamp past the (zeroed) inactivity timeout.
    tailer._last_event_at = time.monotonic() - 1.0

    await asyncio.sleep(0.3)
    # The silent turn is terminalized (cancelled) and the subprocess reaped.
    assert transport.turn_in_flight is False
    assert transport.stop_called is True
    assert tailer.is_running() is False
    page = await store.read_since(-1, limit=50)
    assert page.events[-1].type == AgentStreamEventType.TURN_COMPLETED
    assert page.events[-1].payload["status"] == "cancelled"
    silent = [
        event
        for event in page.events
        if event.type == AgentStreamEventType.ERROR
        and event.payload.get("message") == "Turn stopped after the stream went silent."
    ]
    assert len(silent) == 1


@pytest.mark.asyncio
async def test_retry_preserves_healthy_inflight_tailer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manual Retry must not cancel a healthy in-flight turn (AC2).

    After a transient reconnect the frontend calls ``retry`` while the tailer
    itself is still healthy and running a turn. Replacing it would stop the
    tailer and emit a false runtime-interruption. The healthy tailer is
    preserved instead.
    """
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session().model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.session = session
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    manager = TailerManager(lambda _session_id: session)
    manager._tailers[session.id] = tailer
    queue = await tailer.subscribe()
    await tailer.send_message("hello", [], client_turn_id="turn-retry")
    assert (await asyncio.wait_for(queue.get(), timeout=0.5)).type == (
        AgentStreamEventType.TURN_STARTED
    )
    assert transport.turn_in_flight is True
    assert tailer.is_running() is True

    result = await manager.retry(session)

    # The same healthy tailer is returned, still running the same turn.
    assert result is tailer
    assert manager._tailers[session.id] is tailer
    assert transport.turn_in_flight is True
    assert transport.stop_called is False
    assert tailer.is_running() is True
    await tailer.stop()


@pytest.mark.asyncio
async def test_retry_replaces_hard_failed_tailer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hard-failed tailer is still replaced; the AC2 preserve path is narrow
    (only healthy + running + in-flight)."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session().model_copy(update={"session_kind": SessionKind.CHAT})
    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.session = session
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    tailer._hard_failed = True
    manager = TailerManager(lambda _session_id: session)
    manager._tailers[session.id] = tailer

    fresh = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(_FakeNativeTransport(eof_is_fatal=False)),
    )

    # Stub the (real-transport-creating) factory so the replace path stays
    # hermetic; only the preserve/replace decision is under test. The stub
    # mirrors ``_get_or_create``'s registration of the fresh tailer.
    async def fake_get_or_create(sess: ManagedSession) -> SessionTailer:
        manager._tailers[sess.id] = fresh
        return fresh

    monkeypatch.setattr(manager, "_get_or_create", fake_get_or_create)

    result = await manager.retry(session)

    assert result is fresh
    assert manager._tailers[session.id] is fresh
    # The failed tailer was stopped (its subprocess reaped).
    assert transport.stop_called is True


@pytest.mark.asyncio
async def test_native_first_turn_is_fanned_out_not_swallowed_by_backfill() -> None:
    """Native sessions have no transcript backfill. The first turn's events
    must be fanned out to subscribers immediately, not dropped as 'historical'."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    # The authoritative turn_started is published by send_message before the
    # provider runs. The provider's own message_start (which also maps to
    # turn_started) is skipped so no duplicate turn is created.
    await tailer.send_message("hello", [], client_turn_id="turn-1")

    # Provider records: message_start (skipped), text_delta, message_stop,
    # then the top-level ``result`` record which emits TURN_COMPLETED.
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "message_start",
                "message": {"id": "m1", "role": "assistant"},
            },
        }
    )
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "hi"},
            },
        }
    )
    transport._records.put_nowait({"type": "stream_event", "event": {"type": "message_stop"}})
    # The top-level ``result`` record is the provider's explicit turn-end
    # marker and is what emits TURN_COMPLETED (not message_stop).
    transport._records.put_nowait({"type": "result"})

    events = []
    for _ in range(3):
        events.append(await asyncio.wait_for(queue.get(), timeout=0.2))
    types = [e.type for e in events]
    assert AgentStreamEventType.TURN_STARTED in types
    assert AgentStreamEventType.TEXT_DELTA in types
    assert AgentStreamEventType.TURN_COMPLETED in types
    # The authoritative turn_started carries the frontend's client_turn_id.
    turn_started = next(e for e in events if e.type == AgentStreamEventType.TURN_STARTED)
    assert turn_started.turn_id == "turn-1"
    assert turn_started.message_id == "turn-1:user"
    await tailer.stop()


@pytest.mark.asyncio
async def test_feishu_turn_persists_source_while_provider_receives_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Provider context and the durable visible message stay separate."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
    from claude_hub.services.agent_stream.turn_source import (
        FEISHU_PROVIDER_TEXT_FORMAT_V1,
        format_feishu_provider_text_v1,
    )

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport()
    session = _native_session()
    metadata = {
        "origin": "feishu",
        "provider_text_format": FEISHU_PROVIDER_TEXT_FORMAT_V1,
        "feishu": {
            "app_id": "cli-bot",
            "chat_id": "oc-chat",
            "message_id": "om-source",
            "sender_open_id": "ou-owner",
        },
    }
    provider_text = format_feishu_provider_text_v1(
        "visible question",
        app_id="cli-bot",
        chat_id="oc-chat",
        message_id="om-source",
        sender_open_id="ou-owner",
    )
    tailer = SessionTailer(
        workspace_id="ws-feishu-source",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )

    await tailer.send_message(
        provider_text,
        [],
        client_turn_id="feishu-source-turn",
        visible_text="visible question",
        turn_metadata=metadata,
    )
    page = await tailer.store.read_since(-1, limit=20)
    started = next(
        event for event in page.events if event.type == AgentStreamEventType.TURN_STARTED
    )

    assert transport.sent_messages == [(provider_text, [])]
    assert started.payload["summary"] == "visible question"
    # The source metadata is persisted untouched, plus the additive provider
    # identity used by edit-resend (a digest of the provider text, never the
    # text itself, and whether the stored copy is a redacted partial view).
    stored_metadata = started.payload["metadata"]
    assert stored_metadata["origin"] == "feishu"
    assert stored_metadata["provider_text_format"] == metadata["provider_text_format"]
    assert stored_metadata["feishu"] == metadata["feishu"]
    assert stored_metadata["provider_text_sha256"] != provider_text
    assert stored_metadata["stored_text_incomplete"] is False
    await tailer.stop()


@pytest.mark.asyncio
async def test_wrapped_feishu_question_answer_is_not_consumed_as_native_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase one fails busy instead of consuming an untracked Feishu answer."""

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
    from claude_hub.services.agent_stream.turn_source import (
        format_feishu_provider_text_v1,
    )

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport()
    transport._turn_in_flight = True
    transport.answer_pending_question = AsyncMock(return_value=True)  # type: ignore[method-assign]
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-feishu-answer",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    answer = json.dumps(
        {
            "type": "ask_question_response",
            "answers": [{"questionId": "q1", "selected": ["red"]}],
        }
    )
    provider_text = format_feishu_provider_text_v1(
        answer,
        app_id="cli-bot",
        chat_id="oc-chat",
        message_id="om-answer",
        sender_open_id="ou-owner",
    )

    with pytest.raises(RuntimeError, match="turn is already in flight"):
        await tailer.send_message(
            provider_text,
            [],
            client_turn_id="feishu-answer-turn",
            visible_text=answer,
            turn_metadata={"origin": "feishu"},
        )

    transport.answer_pending_question.assert_not_awaited()
    assert transport.sent_messages == []


@pytest.mark.asyncio
async def test_web_tab_send_marks_source_server_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api import agent_stream as agent_stream_api

    captured: list[dict] = []

    async def fake_dispatch(
        tab_id: str, payload: agent_stream_api.AgentStreamSendRequest, **kwargs: Any
    ) -> str:
        captured.append({"tab_id": tab_id, "payload": payload, **kwargs})
        assert payload.client_turn_id is not None
        return payload.client_turn_id

    monkeypatch.setattr(agent_stream_api, "_dispatch_tab_stream_input", fake_dispatch)
    payload = agent_stream_api.AgentStreamSendRequest(
        text="direct message", client_turn_id="web-turn"
    )

    result = await agent_stream_api.send_tab_stream_input(
        "tab-web",
        payload,
        User(open_id="ou-web", name="Web User", email="web@example.test"),
    )

    assert result == {"ok": True}
    assert captured[0]["turn_metadata"] == {"origin": "web"}
    assert "visible_text" not in captured[0]


@pytest.mark.asyncio
async def test_goal_turn_hides_internal_prompt_and_protocol_from_visible_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Goal protocol stays provider/audit-visible but not timeline-visible."""
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    sanitizer_factory = MagicMock(
        wraps=tailer_module._GoalProtocolSanitizer,
        _OPENERS=tailer_module._GoalProtocolSanitizer._OPENERS,
    )
    monkeypatch.setattr(tailer_module, "_GoalProtocolSanitizer", sanitizer_factory)
    transport = _FakeNativeTransport()
    session = _native_session()
    observed: List[AgentStreamEvent] = []

    async def observer(event: AgentStreamEvent) -> None:
        observed.append(event)

    tailer = SessionTailer(
        workspace_id="ws-goal-visible",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
        post_persist_observers=[observer],
    )
    await tailer.start()
    prompt = "Continue the active Goal.\nObjective: secret internal objective"
    await tailer.send_message(
        prompt,
        [],
        client_turn_id="goal-turn",
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )

    for delta in (
        "Visible progress.\n<goal-check",
        'point>{"remaining":["tests"]}</goal-checkpoint>\n<goal-status ',
        'state="complete">done</goal-status>',
    ):
        transport._records.put_nowait(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": delta},
                },
            }
        )
    transport._records.put_nowait({"type": "result"})

    completed = await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    await asyncio.sleep(0)
    page = await tailer._store.read_since(-1, limit=100)
    started = next(
        event for event in page.events if event.type == AgentStreamEventType.TURN_STARTED
    )
    visible = "".join(
        str(event.payload.get("text") or "")
        for event in page.events
        if event.type == AgentStreamEventType.TEXT_DELTA
    )

    assert transport.sent_messages[0][0] == prompt
    assert started.payload["summary"] == "Continue active Goal"
    assert started.payload["metadata"]["protocol"] == "goal-continuation-v1"
    assert visible == "Visible progress.\n\n"
    assert "goal-checkpoint" not in visible
    assert completed.payload["assistant_text"] == visible
    assert "_goal_protocol_text" not in completed.payload
    assert observed and "<goal-checkpoint>" in observed[-1].payload["_goal_protocol_text"]
    sanitizer_factory.assert_called_once_with()
    await tailer.stop()


@pytest.mark.asyncio
async def test_goal_turn_synthesizes_completion_when_provider_result_never_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A complete Goal envelope finishes the turn without a provider result.

    Regression for Goal turns reaped as "stream went silent": the model
    emitted its trailing goal-status block but the one-shot CLI (Cursor here)
    never followed with a result record because a lingering child held stdout
    open. After the terminal grace the tailer must synthesize a *completed*
    turn (with the raw protocol text for the Goal observer) instead of
    cancelling it ten minutes later and pausing the Goal.
    """
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(tailer_module, "GOAL_TERMINAL_GRACE_S", 0.0)
    transport = _FakeNativeTransport()
    session = _native_session()
    observed: List[AgentStreamEvent] = []

    async def observer(event: AgentStreamEvent) -> None:
        observed.append(event)

    tailer = SessionTailer(
        workspace_id="ws-goal-stuck-result",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
        post_persist_observers=[observer],
    )
    await tailer.start()
    await tailer.send_message(
        "Continue the active Goal.",
        [],
        client_turn_id="goal-turn-no-result",
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )

    for delta in (
        "Visible progress.\n<goal-check",
        'point>{"remaining":["review"]}</goal-checkpoint>\n<goal-status ',
        'state="continue">next: review the rest</goal-status>',
    ):
        transport._records.put_nowait(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": delta},
                },
            }
        )
    # Deliberately never enqueue the provider's {"type": "result"} record.

    completed = await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    await asyncio.sleep(0.1)
    page = await tailer._store.read_since(-1, limit=100)

    assert completed.turn_id == "goal-turn-no-result"
    assert completed.payload["status"] == "completed"
    assert not any(event.type == AgentStreamEventType.ERROR for event in page.events)
    assert transport.turn_in_flight is False
    assert tailer._goal_terminal_at is None
    assert observed and observed[-1].type == AgentStreamEventType.TURN_COMPLETED
    assert "<goal-status" in observed[-1].payload["_goal_protocol_text"]
    assert 'state="continue"' in observed[-1].payload["_goal_protocol_text"]
    await tailer.stop()


@pytest.mark.asyncio
async def test_goal_turn_provider_result_within_grace_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real provider result arriving before/without grace is the single end.

    The synthesizer must not race a normal completion: when the one-shot CLI
    emits its ``result`` record, there is exactly one TURN_COMPLETED and the
    transport is not force-stopped (the normal path retires the generation via
    acknowledge, not stop).
    """
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(tailer_module, "GOAL_TERMINAL_GRACE_S", 3600.0)
    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-goal-result-wins",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.start()
    await tailer.send_message(
        "Continue the active Goal.",
        [],
        client_turn_id="goal-turn-result-wins",
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )
    for delta in (
        'Visible.\n<goal-checkpoint>{"remaining":[]}</goal-checkpoint>\n<goal-status ',
        'state="complete">done</goal-status>',
    ):
        transport._records.put_nowait(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": delta},
                },
            }
        )
    transport._records.put_nowait({"type": "result", "subtype": "success"})

    await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    await asyncio.sleep(0.1)
    page = await tailer._store.read_since(-1, limit=100)
    completions = [e for e in page.events if e.type == AgentStreamEventType.TURN_COMPLETED]
    assert len(completions) == 1
    assert completions[0].payload["status"] == "completed"
    assert transport.turn_in_flight is False
    assert transport.stop_called is False
    assert tailer._goal_terminal_at is None
    await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("eof_is_fatal", "goal_completion_requires_provider_event"),
    [(True, False), (False, True)],
    ids=["persistent-app-server", "multi-stage-service"],
)
async def test_goal_turn_provider_owned_completion_is_not_synthesized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    eof_is_fatal: bool,
    goal_completion_requires_provider_event: bool,
) -> None:
    """Provider-owned terminal events remain authoritative past zero grace."""
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(tailer_module, "GOAL_TERMINAL_GRACE_S", 0.0)
    transport = _FakeNativeTransport(
        eof_is_fatal=eof_is_fatal,
        goal_completion_requires_provider_event=goal_completion_requires_provider_event,
    )
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-goal-persistent",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.start()
    await tailer.send_message(
        "Continue the active Goal.",
        [],
        client_turn_id="goal-turn-persistent",
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "text_delta",
                    "text": '<goal-checkpoint>{"remaining":[]}</goal-checkpoint>'
                    '<goal-status state="complete">done</goal-status>',
                },
            },
        }
    )

    await asyncio.sleep(0.25)
    page = await tailer._store.read_since(-1, limit=100)
    assert not any(e.type == AgentStreamEventType.TURN_COMPLETED for e in page.events)
    assert transport.turn_in_flight is True
    assert tailer._goal_terminal_at is None
    await tailer.stop()


@pytest.mark.asyncio
async def test_ordinary_turn_preserves_goal_envelope_without_goal_synthesis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ordinary reply keeps protocol-like text and cannot end itself as a Goal."""
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(tailer_module, "GOAL_TERMINAL_GRACE_S", 0.0)
    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-goal-history-manual",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.start()
    await tailer.send_message(
        "What changed?",
        [],
        client_turn_id="manual-turn",
        turn_metadata={"origin": "web"},
    )
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "text_delta",
                    "text": 'Answer: `<goal-status state="complete">x</goal-status>` is the '
                    'signal.\n<goal-checkpoint>{"remaining":[]}</goal-checkpoint>'
                    '<goal-status state="complete">done</goal-status>',
                },
            },
        }
    )

    await asyncio.sleep(0.25)
    page = await tailer._store.read_since(-1, limit=100)
    assert not any(e.type == AgentStreamEventType.TURN_COMPLETED for e in page.events)
    assert tailer._goal_terminal_at is None

    transport._records.put_nowait({"type": "result", "subtype": "success"})
    completed = await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    page = await tailer._store.read_since(-1, limit=100)
    visible = "".join(
        str(event.payload.get("text") or "")
        for event in page.events
        if event.type == AgentStreamEventType.TEXT_DELTA
    )
    assert visible == (
        'Answer: `<goal-status state="complete">x</goal-status>` is the signal.\n'
        '<goal-checkpoint>{"remaining":[]}</goal-checkpoint>'
        '<goal-status state="complete">done</goal-status>'
    )
    assert completed.payload["assistant_text"] == visible
    await tailer.stop()


@pytest.mark.asyncio
async def test_ordinary_turn_preserves_partial_goal_tags_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-goal-history-failure",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.start()
    await tailer.send_message(
        "Explain the tag",
        [],
        client_turn_id="manual-failed-turn",
        turn_metadata={"origin": "web"},
    )
    text = 'Parse <goal-status state="complete"> openers carefully.'
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        }
    )
    await asyncio.sleep(0.2)
    transport.exit_error = "provider exited with code 1"
    transport._records.put_nowait(None)

    completed = await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    assert completed.payload["status"] == "failed"
    page = await tailer._store.read_since(-1, limit=100)
    visible = "".join(
        str(event.payload.get("text") or "")
        for event in page.events
        if event.type == AgentStreamEventType.TEXT_DELTA
    )
    assert visible == text
    await tailer.stop()


@pytest.mark.asyncio
async def test_goal_turn_eof_before_grace_synthesizes_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clean process exit with an envelope but no result still completes the Goal.

    Same missing-result disease as held-open stdout, but the one-shot dies
    before the grace elapses. A clean EOF (no exit_error) must synthesize a
    completed Goal turn rather than falling through to a failed completion.
    """
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(tailer_module, "GOAL_TERMINAL_GRACE_S", 3600.0)
    transport = _FakeNativeTransport()
    transport.exit_error = None
    session = _native_session()
    observed: List[AgentStreamEvent] = []

    async def observer(event: AgentStreamEvent) -> None:
        observed.append(event)

    tailer = SessionTailer(
        workspace_id="ws-goal-eof-early",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
        post_persist_observers=[observer],
    )
    await tailer.start()
    await tailer.send_message(
        "Continue the active Goal.",
        [],
        client_turn_id="goal-turn-eof-early",
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "text_delta",
                    "text": '<goal-checkpoint>{"remaining":[]}</goal-checkpoint>'
                    '<goal-status state="complete">done</goal-status>',
                },
            },
        }
    )
    transport._records.put_nowait(None)  # clean EOF, no result record

    completed = await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    page = await tailer._store.read_since(-1, limit=100)
    assert completed.payload["status"] == "completed"
    assert not any(event.type == AgentStreamEventType.ERROR for event in page.events)
    assert observed and observed[-1].type == AgentStreamEventType.TURN_COMPLETED
    assert "<goal-status" in observed[-1].payload["_goal_protocol_text"]
    await tailer.stop()


@pytest.mark.asyncio
async def test_goal_turn_without_envelope_is_still_reaped_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Goal turn that never emits an envelope falls back to the silence reap.

    The Goal metadata alone must not suppress the watchdog; without a complete
    trailing goal-status the turn is cancelled as silent (Goal → paused,
    resumable) rather than synthesized into a false success.
    """
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 0.0)
    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-goal-no-envelope",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.start()
    await tailer.send_message(
        "Continue the active Goal.",
        [],
        client_turn_id="goal-turn-no-envelope",
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "text_delta",
                    "text": "Still working, no envelope yet.",
                },
            },
        }
    )

    completed = await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    assert completed.payload["status"] == "cancelled"
    page = await tailer._store.read_since(-1, limit=100)
    assert any(
        e.type == AgentStreamEventType.ERROR
        and e.payload.get("message") == "Turn stopped after the stream went silent."
        for e in page.events
    )
    assert transport.turn_in_flight is False
    await tailer.stop()


@pytest.mark.asyncio
async def test_approval_resolve_clears_synthetic_tool_wait() -> None:
    """Answering a Codex/TraeX question re-arms the silence watchdog.

    The adapter announces a blocking question as a TOOL_CALL_STARTED with no
    matching completion; resolving the approval must also drop that id from the
    active-tool set, otherwise the watchdog stays suppressed for the turn.
    """
    from claude_hub.services.agent_stream.base import NormalizeContext
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    session = _native_session()
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(_FakeNativeTransport()),
    )
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=1,
        turn_id="turn-q",
    )
    started = ctx.event(
        AgentStreamEventType.TOOL_CALL_STARTED,
        {"tool_call_id": "q1", "name": "request_user_input"},
        call_id="q1",
    )
    required = ctx.event(
        AgentStreamEventType.APPROVAL_REQUIRED,
        {
            "tool_call_id": "q1",
            "kind": "ask_question",
            "questions": [{"id": "a", "label": "x"}],
        },
        call_id="q1",
    )
    resolved = ctx.event(
        AgentStreamEventType.APPROVAL_RESOLVED, {"tool_call_id": "q1"}, call_id="q1"
    )
    tailer._record_watchdog_activity(started)
    tailer._record_approval_card(required)
    assert tailer._waiting_for_external_activity() is True
    tailer._record_approval_card(resolved)
    assert tailer._active_tool_call_ids == set()
    assert tailer._blocking_approval_call_ids == set()
    assert tailer._waiting_for_external_activity() is False


@pytest.mark.asyncio
async def test_goal_turn_drops_unclosed_control_block_from_visible_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-goal-malformed",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.start()
    await tailer.send_message(
        "internal prompt",
        [],
        client_turn_id="goal-malformed",
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "text_delta",
                    "text": "Visible.<goal-checkpoint>{secret}",
                },
            },
        }
    )
    transport._records.put_nowait({"type": "result"})

    completed = await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    page = await tailer._store.read_since(-1, limit=100)
    visible = "".join(
        str(event.payload.get("text") or "")
        for event in page.events
        if event.type == AgentStreamEventType.TEXT_DELTA
    )
    assert visible == "Visible."
    assert completed.payload["assistant_text"] == "Visible."
    assert "_goal_protocol_text" not in completed.payload
    await tailer.stop()


@pytest.mark.asyncio
async def test_goal_turn_drops_partial_control_opener_at_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-goal-partial",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.start()
    await tailer.send_message(
        "internal prompt",
        [],
        client_turn_id="goal-partial",
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Visible.<goal-che"},
            },
        }
    )
    transport._records.put_nowait({"type": "result"})

    completed = await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    page = await tailer._store.read_since(-1, limit=100)
    visible = "".join(
        str(event.payload.get("text") or "")
        for event in page.events
        if event.type == AgentStreamEventType.TEXT_DELTA
    )
    assert visible == "Visible."
    assert completed.payload["assistant_text"] == "Visible."
    await tailer.stop()


@pytest.mark.asyncio
async def test_codex_goal_completion_summary_does_not_persist_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport()
    session = _native_session(agent_type=AgentType.CODEX)
    observed: List[AgentStreamEvent] = []
    observer_called = asyncio.Event()

    async def observer(event: AgentStreamEvent) -> None:
        observed.append(event)
        observer_called.set()

    tailer = SessionTailer(
        workspace_id="ws-codex-goal-summary",
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
        post_persist_observers=[observer],
    )
    await tailer.start()
    await tailer.send_message(
        "internal prompt",
        [],
        client_turn_id="codex-goal",
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )
    raw = (
        "Visible result.\n"
        '<goal-checkpoint>{"remaining":[]}</goal-checkpoint>\n'
        '<goal-status state="complete">done</goal-status>'
    )
    transport._records.put_nowait(
        {
            "type": "event_msg",
            "payload": {"type": "task_complete", "last_agent_message": raw},
        }
    )

    completed = await _wait_for_store_event(tailer._store, AgentStreamEventType.TURN_COMPLETED)
    await asyncio.wait_for(observer_called.wait(), timeout=1.0)
    assert completed.payload["summary"] == "Visible result.\n\n"
    assert "goal-checkpoint" not in json.dumps(completed.payload)
    assert observed[-1].payload["_goal_protocol_text"] == raw
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_codex_answer_emits_persisted_approval_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Answering a Codex ``requestUserInput`` card must persist an
    ``approval_resolved`` event carrying the card's identity (``str(itemId)``)
    and the blocked turn's id, so a reload marks the card resolved instead of
    rendering it open inside a completed turn."""
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    # Isolate the durable store so this test never reads another test's
    # persisted events (the store is keyed by workspace/session id) and never
    # writes under the live STATE_ROOT.
    _isolate_state_root(monkeypatch, tmp_path)

    transport = _FakeNativeTransport()
    # Codex consumes the answer as the blocking JSON-RPC response.
    transport.answer_pending_question = AsyncMock(return_value=True)  # type: ignore[method-assign]
    session = _native_session()
    session.agent_type = AgentType.CODEX
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.subscribe()
    await asyncio.sleep(0.05)

    # The authoritative turn_started is published by send_message before the
    # provider runs; the blocking question arrives during that turn.
    await tailer.send_message("hello", [], client_turn_id="turn-codex")
    transport._records.put_nowait(
        {
            "method": "item/tool/requestUserInput",
            "params": {
                "itemId": "it-9",
                "threadId": "th-1",
                "turnId": "tu-1",
                "questions": [
                    {
                        "id": "q1",
                        "question": "Pick a color",
                        "options": [{"label": "red"}, {"label": "blue"}],
                    }
                ],
            },
        }
    )
    approval = await _wait_for_store_event(tailer.store, AgentStreamEventType.APPROVAL_REQUIRED)
    assert approval.call_id == "it-9"
    assert approval.turn_id == "turn-codex"

    # The composer's answer is consumed as the JSON-RPC response (not a new turn).
    answer = json.dumps(
        {
            "type": "ask_question_response",
            "answers": [{"questionId": "q1", "selected": ["red"]}],
        }
    )
    assert not await tailer.answer_pending_question(answer, "wrong-turn")
    assert await tailer.answer_pending_question(answer, "turn-codex")

    resolved = await _wait_for_store_event(tailer.store, AgentStreamEventType.APPROVAL_RESOLVED)
    assert resolved.payload["tool_call_id"] == "it-9"
    assert resolved.call_id == "it-9"
    assert resolved.turn_id == "turn-codex"
    transport.answer_pending_question.assert_awaited_once()
    # The raw JSON answer must not be sent as a genuine new turn.
    assert all(text != answer for text, _ in transport.sent_messages)
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_question_answer_is_bound_to_exact_card_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A delayed retry cannot consume a newer card with reused question ids."""
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport()
    transport._turn_in_flight = True
    transport.answer_pending_question = AsyncMock(return_value=True)  # type: ignore[method-assign]
    session = _native_session()
    session.agent_type = AgentType.CODEX
    tailer = SessionTailer(
        workspace_id="ws-exact-question",
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    tailer._active_turn_id = "turn-same"
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=1,
        turn_id="turn-same",
    )
    for call_id in ("card-old", "card-new"):
        tailer._record_approval_card(
            ctx.event(
                AgentStreamEventType.APPROVAL_REQUIRED,
                {"questions": [{"id": "q-reused"}]},
                call_id=call_id,
            )
        )
    answer = json.dumps(
        {
            "type": "ask_question_response",
            "answers": [{"questionId": "q-reused", "selected": ["yes"]}],
        }
    )

    assert await tailer.answer_pending_question(
        answer,
        "turn-same",
        expected_call_id="card-old",
    )
    transport.answer_pending_question.assert_awaited_once_with(  # type: ignore[attr-defined]
        [{"questionId": "q-reused", "selected": ["yes"]}],
        expected_call_id="card-old",
    )
    assert "card-old" not in tailer._pending_approvals
    assert "card-new" in tailer._pending_approvals

    # Retrying the old card after it was resolved must not fall through to the
    # still-pending newer request, despite identical turn and question ids.
    assert not await tailer.answer_pending_question(
        answer,
        "turn-same",
        expected_call_id="card-old",
    )
    assert transport.answer_pending_question.await_count == 1  # type: ignore[attr-defined]
    assert (
        tailer.accepts_question_followup(
            answer,
            "turn-same",
            expected_call_id="card-new",
        )
        is False
    )  # Codex answers in-turn; follow-ups are Claude/Cursor only.


@pytest.mark.asyncio
async def test_native_claude_exact_followup_rejects_stale_same_question_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-exact-followup",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=1,
        turn_id="turn-same",
    )
    for call_id in ("card-old", "card-new"):
        tailer._record_approval_card(
            ctx.event(
                AgentStreamEventType.APPROVAL_REQUIRED,
                {"questions": [{"id": "q-reused"}]},
                call_id=call_id,
            )
        )
    answer = json.dumps(
        {
            "type": "ask_question_response",
            "answers": [{"questionId": "q-reused", "selected": ["yes"]}],
        }
    )

    await tailer.resolve_answered_questions(
        answer,
        expected_turn_id="turn-same",
        expected_call_id="card-old",
    )
    assert "card-old" not in tailer._pending_approvals
    assert "card-new" in tailer._pending_approvals
    assert not tailer.accepts_question_followup(
        answer,
        "turn-same",
        expected_call_id="card-old",
    )
    assert tailer.accepts_question_followup(
        answer,
        "turn-same",
        expected_call_id="card-new",
    )


@pytest.mark.asyncio
async def test_deletion_fence_survives_retry_after_runtime_is_detached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed state commit must not forget a completed provider fence."""
    from claude_hub.services.agent_stream import tailer as tailer_module

    _isolate_state_root(monkeypatch, tmp_path)
    session = _native_session()
    session.id = "delete-fence-retry"
    manager = TailerManager(
        session_getter=lambda session_id: session if session_id == session.id else None
    )
    owner = SimpleNamespace(stop=AsyncMock())
    manager._tailers[session.id] = owner  # type: ignore[assignment]

    assert await tailer_module.fence_session_stream(session.id)
    owner.stop.assert_awaited_once_with(raise_errors=True)
    assert session.id not in manager._tailers
    # This is the retry after durable state removal failed. There is no longer
    # an attached tailer, but the successful strict fence is still authoritative.
    assert await tailer_module.fence_session_stream(session.id)
    with pytest.raises(tailer_module.StructuredSourceUnavailable, match="fenced for deletion"):
        await manager._get_or_create(session)

    await tailer_module.discard_session_stream(
        session.workspace_id,
        session.id,
        provider_fenced=True,
    )
    assert session.id not in tailer_module._DELETION_FENCED_SESSION_IDS
    assert session.id not in tailer_module._PROVIDER_FENCED_SESSION_IDS


@pytest.mark.asyncio
async def test_delayed_start_cannot_attach_to_reused_friendly_session_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    current = _native_session()
    current.id = "delayed-start-reuse"
    sessions = {current.id: current}
    manager = TailerManager(session_getter=sessions.get)
    transport = _FakeNativeTransport()
    owner = SessionTailer(
        workspace_id=current.workspace_id,
        session_id=current.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: sessions.get(current.id),
        native_transport=_as_provider_session(transport),
    )
    recovery_entered = asyncio.Event()
    release_recovery = asyncio.Event()

    async def blocked_recovery(_expected_turn_id: str | None = None) -> bool:
        recovery_entered.set()
        await release_recovery.wait()
        return False

    owner._recover_orphaned_turn_locked = blocked_recovery  # type: ignore[assignment]
    manager._tailers[current.id] = owner
    starting = asyncio.create_task(manager.ensure_started(current))
    await asyncio.wait_for(recovery_entered.wait(), timeout=1)

    assert await tailer_module.fence_session_stream(current.id)
    sessions.pop(current.id)
    await tailer_module.discard_session_stream(
        current.workspace_id,
        current.id,
        provider_fenced=True,
    )
    fresh = current.model_copy(
        update={
            "tab_id": "fresh-tab",
            "created_at": current.created_at + timedelta(seconds=1),
        }
    )
    sessions[fresh.id] = fresh
    release_recovery.set()

    with pytest.raises(tailer_module.StructuredSourceUnavailable, match="deleted or replaced"):
        await asyncio.wait_for(starting, timeout=1)
    assert not owner.is_running()
    assert manager.get_tailer(current.id) is None


@pytest.mark.asyncio
async def test_real_native_send_and_delete_follow_workspace_then_pump_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_hub.services import agent_stream as agent_stream_service
    from claude_hub.services import managed_chat
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
    from claude_hub.services.ttyd_manager import ttyd_manager
    from claude_hub.services.workspace_manager import WorkspaceManager

    _isolate_state_root(monkeypatch, tmp_path)
    workspace_manager = WorkspaceManager()
    monkeypatch.setattr(workspace_manager, "_save_state", lambda: None)
    monkeypatch.setattr(workspace_manager, "_assert_session_seat", lambda _session: "seat")
    monkeypatch.setattr(workspace_manager, "_ensure_session_ready_for_send", AsyncMock())
    session = _native_session().model_copy(
        update={"session_kind": SessionKind.CHAT, "tmux_session": ""}
    )
    session.id = "send-delete-lock-order"
    workspace_manager.sessions[session.id] = session
    observer_entered = asyncio.Event()
    release_observer = asyncio.Event()

    async def observed(_event: AgentStreamEvent) -> None:
        observer_entered.set()
        await release_observer.wait()
        async with workspace_manager.workspace_mutation_lock(session.workspace_id):
            pass

    tailers = TailerManager(
        session_getter=workspace_manager.sessions.get,
        task_activity_observer=observed,
    )
    transport = _FakeNativeTransport()
    transport.active_thread_id = None  # type: ignore[attr-defined]
    owner = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: workspace_manager.sessions.get(session.id),
        native_transport=_as_provider_session(transport),
        task_activity_observer=observed,
    )
    tailers._tailers[session.id] = owner
    monkeypatch.setattr(managed_chat, "_manager", lambda: tailers)
    retiring_events: list[AgentStreamEvent] = []
    real_discard = agent_stream_service.discard_session_stream

    async def capture_then_discard(*args: Any, **kwargs: Any) -> None:
        page = await owner.store.read_since(-1, 100)
        retiring_events.extend(page.events)
        await real_discard(*args, **kwargs)

    async def fake_delete_tab(_tab_id: str) -> bool:
        return True

    monkeypatch.setattr(agent_stream_service, "discard_session_stream", capture_then_discard)
    monkeypatch.setattr(ttyd_manager, "delete_tab", fake_delete_tab)
    sending = asyncio.create_task(
        workspace_manager.send_session_message(session.id, "hello", call_id="ordered-call")
    )
    await asyncio.wait_for(observer_entered.wait(), timeout=1)
    deleting = asyncio.create_task(workspace_manager.delete_session(session.id))
    await asyncio.sleep(0)
    assert not deleting.done()

    release_observer.set()
    await asyncio.wait_for(asyncio.gather(sending, deleting), timeout=2)
    assert session.id not in workspace_manager.sessions
    assert len(transport.sent_messages) == 1
    assert transport.sent_messages[0][0].endswith("\nhello")
    assert any(event.type == AgentStreamEventType.ERROR for event in retiring_events)
    assert any(
        event.type == AgentStreamEventType.TURN_COMPLETED
        and event.payload.get("status") == "cancelled"
        for event in retiring_events
    )


@pytest.mark.asyncio
async def test_native_claude_answer_emits_persisted_approval_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Answering a Claude ``AskUserQuestion`` card must persist an
    ``approval_resolved`` event carrying the tool_use id and the blocked
    turn's id. Claude has no blocking-question channel, so the answer is
    delivered as a steer that cancels the blocked turn; the resolved event
    must still be stamped with the card's own turn, not the steer's new turn."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    # Isolate the durable store (see the Codex test above for rationale).
    _isolate_state_root(monkeypatch, tmp_path)

    transport = _FakeNativeTransport()  # answer_pending_question returns False
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.subscribe()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id="turn-claude")
    transport._records.put_nowait(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_ask1",
                        "name": "AskUserQuestion",
                        "input": {
                            "questions": [
                                {
                                    "question": "Which approach?",
                                    "header": "Approach",
                                    "multiSelect": False,
                                    "options": [{"label": "Fast"}, {"label": "Safe"}],
                                }
                            ]
                        },
                    }
                ]
            },
        }
    )
    approval = await _wait_for_store_event(tailer.store, AgentStreamEventType.APPROVAL_REQUIRED)
    assert approval.call_id == "tu_ask1"
    assert approval.turn_id == "turn-claude"

    # The answer is delivered as a steer (Claude falls through to the steer path).
    answer = json.dumps(
        {
            "type": "ask_question_response",
            "answers": [{"questionId": "0", "selected": ["Fast"]}],
        }
    )
    assert tailer.accepts_question_followup(answer, "turn-claude")
    assert not tailer.accepts_question_followup(answer, "wrong-turn")
    assert not tailer.accepts_question_followup("ordinary message", "turn-claude")
    await tailer.send_message(answer, [], client_turn_id="turn-claude-answer", delivery="steer")

    resolved = await _wait_for_store_event(tailer.store, AgentStreamEventType.APPROVAL_RESOLVED)
    assert resolved.payload["tool_call_id"] == "tu_ask1"
    assert resolved.call_id == "tu_ask1"
    # Stamped with the blocked turn's id, even though the steer cancelled it.
    assert resolved.turn_id == "turn-claude"
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_claude_answer_after_turn_end_emits_approval_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A card answered after its turn ended must still persist a resolved event.

    This is the production order, and the existing test above does not cover it:
    Claude has no blocking-question channel, so the tool returns a placeholder
    and the turn *completes* before the user answers. Tracking that was dropped
    at turn completion made the later answer find an empty set, so
    ``approval_resolved`` was never persisted in any real session and an
    answered card came back looking unanswered after a reload.
    """
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)

    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    await tailer.subscribe()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id="turn-claude")
    transport._records.put_nowait(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_ask_late",
                        "name": "AskUserQuestion",
                        "input": {
                            "questions": [
                                {
                                    "question": "Which approach?",
                                    "header": "Approach",
                                    "multiSelect": False,
                                    "options": [{"label": "Fast"}, {"label": "Safe"}],
                                }
                            ]
                        },
                    }
                ]
            },
        }
    )
    approval = await _wait_for_store_event(tailer.store, AgentStreamEventType.APPROVAL_REQUIRED)
    assert approval.call_id == "tu_ask_late"

    # The turn ends here — the card outlives it, which is the whole point.
    transport._records.put_nowait({"type": "result", "subtype": "success"})
    completed = await _wait_for_store_event(tailer.store, AgentStreamEventType.TURN_COMPLETED)
    assert completed.turn_id == "turn-claude"

    # Only now does the user answer.
    answer = json.dumps(
        {
            "type": "ask_question_response",
            "answers": [{"questionId": "0", "selected": ["Fast"]}],
        }
    )
    await tailer.send_message(answer, [], client_turn_id="turn-claude-answer")

    resolved = await _wait_for_store_event(tailer.store, AgentStreamEventType.APPROVAL_RESOLVED)
    assert resolved.payload["tool_call_id"] == "tu_ask_late"
    # Stamped with the turn that owns the card, not the answer's own turn.
    assert resolved.turn_id == "turn-claude"
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_idle_reap_stops_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the tailer has zero subscribers for longer than IDLE_TTL_S, the
    native push consumer must call ``transport.stop()`` before exiting so the
    provider subprocess (e.g. Codex app-server) is reaped."""
    import claude_hub.services.agent_stream.tailer as tailer_mod

    # Make the idle TTL and the read tick near-instant so the test is fast.
    monkeypatch.setattr(tailer_mod, "IDLE_TTL_S", 0.0)
    monkeypatch.setattr(tailer_mod, "POLL_INTERVAL_S", 0.01)

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    # Subscribe then immediately unsubscribe so _subscribers is empty and the
    # idle timer can fire.
    q = await tailer.subscribe()
    tailer.unsubscribe(q)

    # Wait for the idle reap to fire and stop the transport.
    deadline = asyncio.get_event_loop().time() + 2.0
    while not transport.stop_called and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert transport.stop_called is True
    # The tailer task must have exited.
    assert not tailer.is_running()


@pytest.mark.asyncio
async def test_native_after_idle_stop_resubscribe_restarts_transport() -> None:
    """After an idle reap stops the transport, a fresh subscribe must restart
    it (the tailer re-creates its run loop and the transport is startable)."""
    import claude_hub.services.agent_stream.tailer as tailer_mod

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(tailer_mod, "IDLE_TTL_S", 0.0)
    monkeypatch.setattr(tailer_mod, "POLL_INTERVAL_S", 0.01)

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )

    # First subscribe → idle reap stops transport.
    q1 = await tailer.subscribe()
    tailer.unsubscribe(q1)
    deadline = asyncio.get_event_loop().time() + 2.0
    while not transport.stop_called and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert transport.stop_called is True
    assert not tailer.is_running()

    # Reset the transport's stop flag and re-subscribe: the tailer must start
    # a new run loop and the transport must be startable again.
    transport.stop_called = False
    transport._started = False
    q2 = await tailer.subscribe()
    await asyncio.sleep(0.05)
    assert tailer.is_running()
    # A pushed record must still be delivered.
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "restarted"},
            },
        }
    )
    evt = await asyncio.wait_for(q2.get(), timeout=0.2)
    assert evt.payload["text"] == "restarted"
    await tailer.stop()
    monkeypatch.undo()


@pytest.mark.asyncio
async def test_headless_restart_after_idle_does_not_reap_cold_scheduled_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for scheduled chat_turn cold-wake (P1).

    A scheduled ``chat_turn`` has no viewer: its tailer is restarted headlessly
    by the scheduler's ensure-started path (``start()``, no subscribe) after an
    idle reap. Two bugs used to kill the cold turn it then spawned:

    1. (Re)start did not reset ``_last_subscriber_at``, so the fresh consumer
       was born already past ``IDLE_TTL_S``.
    2. The idle reaper read ``turn_in_flight`` outside the send lock and acted
       on the stale read under the lock, so a cold one-shot spawn that raises
       the guard a tick later was stopped before it ever produced output and
       later terminalized as "backend runtime was no longer available".

    After the fix the headless cold turn must survive: the consumer keeps
    running, the provider guard stays raised, and ``stop()`` is never called.
    """
    import time as _time

    import claude_hub.services.agent_stream.tailer as tailer_mod

    monkeypatch.setattr(tailer_mod, "POLL_INTERVAL_S", 0.005)

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    class _ColdOneShotTransport(_FakeNativeTransport):
        """One-shot whose cold spawn yields BEFORE raising the turn guard."""

        def __init__(self) -> None:
            super().__init__(eof_is_fatal=False)
            self.send_started = False

        async def send_message(self, text, images) -> None:  # type: ignore[override]
            self.send_started = True
            # Mimic cold-spawn latency: the subprocess is launching while the
            # consumer can already take an idle-reap tick (guard still down).
            await asyncio.sleep(0.05)
            self._turn_in_flight = True
            self.sent_messages.append((text, images))

    transport = _ColdOneShotTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )

    # Simulate the post-idle-reap state: still registered, consumer stopped,
    # idle clock stale (no subscriber has touched it for well over IDLE_TTL_S).
    tailer._stopped = True
    tailer._task = None
    tailer._last_subscriber_at = _time.monotonic() - (tailer_mod.IDLE_TTL_S + 60)

    # Headless restart, exactly as the scheduler's ensure-started does (no
    # subscribe), followed immediately by the background turn delivery.
    await tailer.start()
    await tailer.send_message("scheduled cold prompt", [], "turn-cold")

    # Let many consumer ticks run across the cold-spawn latency.
    await asyncio.sleep(0.3)

    assert tailer.is_running()
    assert transport.send_started is True
    assert transport.stop_called is False
    assert transport.turn_in_flight is True
    await tailer.stop()


# ── EOF / nonzero-exit / missing-completion handling ────────────────────────


@pytest.mark.asyncio
async def test_native_nonzero_exit_emits_error_and_failed_turn_completed_once() -> None:
    """A one-shot provider that exits nonzero must surface its bounded stderr
    as an ``error`` event and emit exactly one ``turn_completed(status=failed)``
    for the active turn. The turn guard is released only after the failed
    completion is persisted."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = "provider exited with code 1: boom"
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    # Start a turn: the tailer publishes an authoritative turn_started and
    # sets _active_turn_id.
    await tailer.send_message("hello", [], client_turn_id="turn-1")
    assert tailer._active_turn_id == "turn-1"

    # Drain the turn_started event from the subscriber queue.
    started = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started.type == AgentStreamEventType.TURN_STARTED

    # The provider exits nonzero without emitting any records (just EOF).
    transport._records.put_nowait(None)

    # The tailer must emit an error event and exactly one failed
    # turn_completed for the active turn.
    error_evt = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert error_evt.type == AgentStreamEventType.ERROR
    assert "provider exited with code 1" in error_evt.payload["message"]

    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    assert completed.payload["status"] == "failed"
    assert completed.turn_id == "turn-1"

    # The turn guard must be released after the failed completion.
    assert tailer._active_turn_id is None
    assert transport.turn_in_flight is False

    # No further events should be queued (exactly one failed completion).
    assert queue.empty()
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_clean_exit_empty_answer_still_emits_failed_turn_completed() -> None:
    """A one-shot provider that exits cleanly (exit_error=None) but never
    emitted a terminal ``turn_completed`` record AND never produced any answer
    text must still get a failed ``turn_completed`` synthesized so the turn is
    never left pending. A clean EOF alone (without a complete answer) is not
    treated as success."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None  # clean exit
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id="turn-empty")
    started = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started.type == AgentStreamEventType.TURN_STARTED

    # No text at all: just a clean EOF.
    transport._records.put_nowait(None)

    # The tailer synthesizes an error + failed turn_completed because there is
    # no complete answer to complete with.
    error_evt = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert error_evt.type == AgentStreamEventType.ERROR
    assert "without a completion record" in error_evt.payload["message"]

    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    assert completed.payload["status"] == "failed"
    assert completed.turn_id == "turn-empty"

    assert tailer._active_turn_id is None
    assert transport.turn_in_flight is False
    assert queue.empty()
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_clean_exit_full_answer_synthesizes_completed_once() -> None:
    """Regression: a one-shot provider streams a complete non-empty answer and
    then reaches a CLEAN EOF (exit_error=None) without writing a completion
    record. The turn must be synthesized as exactly one ``status=completed``
    turn_completed carrying the buffered answer (so dispatch_tab_chat_and_wait
    returns the text), with NO error event and the process retired / guard
    released. This is the ordinary-turn counterpart of the Goal EOF synthesis
    and fixes the Feishu "处理消息失败" false failure after a delivered reply."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None  # clean exit
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    completion_q = await tailer.subscribe_completion()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id="turn-clean-eof")
    started = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started.type == AgentStreamEventType.TURN_STARTED

    full_answer = "Hello, " + "this is the full final answer."
    for piece in ("Hello, ", "this is the full final answer."):
        transport._records.put_nowait(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "text_delta", "text": piece},
                },
            }
        )
    transport._records.put_nowait(None)  # clean EOF, no result record

    # Collect live events up to the terminal event; text deltas may coalesce.
    seen_text = ""
    terminal = None
    while True:
        event = await asyncio.wait_for(queue.get(), timeout=0.5)
        if event.type == AgentStreamEventType.TEXT_DELTA:
            seen_text += event.payload.get("text", "")
        elif event.type == AgentStreamEventType.TURN_COMPLETED:
            terminal = event
            break
        else:
            raise AssertionError(f"unexpected event {event.type}")

    assert seen_text == full_answer
    assert terminal is not None
    assert terminal.type == AgentStreamEventType.TURN_COMPLETED
    assert terminal.payload["status"] == "completed"
    assert terminal.turn_id == "turn-clean-eof"
    assert terminal.payload["assistant_text"].strip() == full_answer
    # With no intervening tool call the whole answer is the final answer; the
    # normal finalizer only adds final_text when it differs, so it must match.
    assert (
        terminal.payload.get("final_text", terminal.payload["assistant_text"]).strip()
        == full_answer
    )

    # The completion subscription (the bridge dispatch_tab_chat_and_wait awaits)
    # receives exactly that one completed terminal event, never an error.
    completion_event = await asyncio.wait_for(completion_q.get(), timeout=0.5)
    assert completion_event.type == AgentStreamEventType.TURN_COMPLETED
    assert completion_event.payload["status"] == "completed"
    assert completion_event.payload["assistant_text"].strip() == full_answer
    assert completion_q.empty()

    # Process retired and turn guard released; exactly one terminal event.
    assert transport.stop_called is True
    assert tailer._active_turn_id is None
    assert tailer._turn_completed_seen is True
    assert transport.turn_in_flight is False
    assert queue.empty()
    await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("final_answer", ["", " \n ", "The file confirms the answer is 42."])
async def test_native_clean_exit_after_completed_tool_requires_final_answer(
    final_answer: str,
) -> None:
    """Pre-tool commentary alone cannot certify a completed answer at EOF."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    completion_q = await tailer.subscribe_completion()
    try:
        await tailer.send_message("inspect the file", [], client_turn_id="turn-tool-eof")
        started = await asyncio.wait_for(queue.get(), timeout=0.5)
        assert started.type == AgentStreamEventType.TURN_STARTED
        commentary = "I will inspect the file."
        transport._records.put_nowait(
            {
                "type": "assistant",
                "message": {
                    "id": "msg-before-tool",
                    "content": [
                        {"type": "text", "text": commentary},
                        {
                            "type": "tool_use",
                            "id": "read-1",
                            "name": "Read",
                            "input": {},
                        },
                    ],
                },
            }
        )
        transport._records.put_nowait(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "read-1",
                            "content": "42",
                        }
                    ]
                },
            }
        )
        if final_answer:
            transport._records.put_nowait(
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg-after-tool",
                        "content": [{"type": "text", "text": final_answer}],
                    },
                }
            )
        transport._records.put_nowait(None)
        events = []
        while True:
            event = await asyncio.wait_for(queue.get(), timeout=0.5)
            events.append(event)
            if event.type == AgentStreamEventType.TURN_COMPLETED:
                break
        assert any(e.type == AgentStreamEventType.TOOL_CALL_COMPLETED for e in events)
        terminal = events[-1]
        has_final_answer = bool(final_answer.strip())
        assert terminal.payload["status"] == ("completed" if has_final_answer else "failed")
        if has_final_answer:
            assert terminal.payload["assistant_text"] == commentary + final_answer
            assert terminal.payload["final_text"] == final_answer
            assert not any(e.type == AgentStreamEventType.ERROR for e in events)
        else:
            assert any(e.type == AgentStreamEventType.ERROR for e in events)
        completion = await asyncio.wait_for(completion_q.get(), timeout=0.5)
        if completion.type == AgentStreamEventType.ERROR:
            assert not has_final_answer
            completion = await asyncio.wait_for(completion_q.get(), timeout=0.5)
        assert completion.type == AgentStreamEventType.TURN_COMPLETED
        assert completion.payload["status"] == terminal.payload["status"]
        assert completion_q.empty()
        assert queue.empty()
        assert tailer._active_turn_id is None
        assert not transport.turn_in_flight
    finally:
        await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("external_wait", ["blocking_approval", "active_tool_call"])
async def test_native_clean_exit_full_answer_with_pending_external_wait_still_fails(
    external_wait: str,
) -> None:
    """A clean EOF with a full answer but an outstanding blocking approval or
    active tool call must still fail: the model was legitimately waiting on an
    external action when the process ended without a completion record."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id=f"turn-wait-{external_wait}")
    started = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started.type == AgentStreamEventType.TURN_STARTED

    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "answer but then I must wait"},
            },
        }
    )
    # Drain the streamed delta, then leave an external wait outstanding at EOF.
    while True:
        event = await asyncio.wait_for(queue.get(), timeout=0.5)
        if event.type == AgentStreamEventType.TEXT_DELTA:
            break
    if external_wait == "blocking_approval":
        tailer._blocking_approval_call_ids.add("call-approval")
    else:
        tailer._active_tool_call_ids.add("call-tool")

    transport._records.put_nowait(None)

    error_evt = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert error_evt.type == AgentStreamEventType.ERROR
    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    assert completed.payload["status"] == "failed"

    assert tailer._active_turn_id is None
    assert transport.turn_in_flight is False
    assert queue.empty()
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_clean_exit_with_completion_does_not_synthesize_failure() -> None:
    """A one-shot provider that exits cleanly AND emitted a terminal
    ``turn_completed`` must NOT get a second (failed) completion synthesized.
    The provider's own completion is the single source of truth."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id="turn-3")
    started = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started.type == AgentStreamEventType.TURN_STARTED

    # Provider emits a text delta, then a result (turn_completed), then EOF.
    transport._records.put_nowait(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "done"},
            },
        }
    )
    transport._records.put_nowait({"type": "result"})
    transport._records.put_nowait(None)

    delta = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert delta.type == AgentStreamEventType.TEXT_DELTA

    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    # The provider's own completion status (not "failed").
    assert completed.payload.get("status") != "failed"

    # For one-shot providers, _active_turn_id is cleared at EOF (not at
    # turn_completed) so trailing records inherit the correct turn id. Wait
    # for the EOF to be processed.
    await asyncio.sleep(0.05)

    # No synthesized error or second completion.
    assert queue.empty()
    assert tailer._active_turn_id is None
    assert transport.turn_in_flight is False
    await tailer.stop()


def _tool_use_record(message_id: str, tool_id: str, name: str = "Bash") -> Dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": message_id,
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": {}}],
        },
    }


def _tool_result_record(tool_id: str, result: str = "ok") -> Dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": result}]
        },
    }


def _message_start(message_id: str) -> Dict[str, Any]:
    return {
        "type": "stream_event",
        "event": {"type": "message_start", "message": {"id": message_id}},
    }


def _text_delta(text: str, index: int = 0) -> Dict[str, Any]:
    return {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "text_delta", "text": text},
        },
    }


def _message_stop() -> Dict[str, Any]:
    return {"type": "stream_event", "event": {"type": "message_stop"}}


async def _collect_terminal(queue: "asyncio.Queue[Any]") -> Any:
    while True:
        event = await asyncio.wait_for(queue.get(), timeout=0.5)
        if event.type == AgentStreamEventType.TURN_COMPLETED:
            return event


def _two_tools_with_plan(transport: Any, plan: str = "这只是工具执行前的计划。") -> None:
    """Two tool round-trips, each preceded by the same pre-tool plan text,
    mirroring the Codex crosscheck ``tools`` helper."""
    for number in range(2):
        mid, tid = f"msg-tool-{number}", f"tool-{number}"
        transport._records.put_nowait(_message_start(mid))
        if plan:
            transport._records.put_nowait(_text_delta(plan))
        transport._records.put_nowait(_tool_use_record(mid, tid, "Read"))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_tool_result_record(tid, "evidence"))


def _success_result(result: object) -> Dict[str, Any]:
    return {"type": "result", "subtype": "success", "is_error": False, "result": result}


@pytest.mark.asyncio
async def test_native_clean_eof_open_final_message_after_tool_failcloses_retryable() -> None:
    """Regression for the Dot truncation: after tool calls the FINAL assistant
    message streams only a prefix and the one-shot reaches a CLEAN EOF with no
    matching message_stop and no result. The prefix must NEVER be certified as a
    completed answer. The tailer publishes exactly one failed turn_completed
    marked retryable (no assistant_text/final_text), so the external channel
    resends instead of delivering/journaling a truncated reply."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    completion_q = await tailer.subscribe_completion()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("run tools then answer", [], client_turn_id="turn-trunc")
        started = await asyncio.wait_for(queue.get(), timeout=0.5)
        assert started.type == AgentStreamEventType.TURN_STARTED

        # Tool message (top-level snapshot) + its result.
        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        # Final assistant message opens, streams a short prefix, then stdout ends
        # with NO message_stop and NO result (clean EOF mid-generation).
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta("**抖音工"))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        # The prefix must not ride along as the answer.
        assert terminal.payload["status"] == "failed"
        assert terminal.payload.get("retryable") is True
        assert isinstance(terminal.payload.get("error_message"), str)
        assert "assistant_text" not in terminal.payload
        assert "final_text" not in terminal.payload
        assert tailer._active_turn_id is None
        assert transport.turn_in_flight is False
        # A result-less failed turn must still release the adapter's per-turn
        # lifecycle/accumulators (no leaked keyed state for the next turn).
        ended_ctx = NormalizeContext(
            session_id=session.id,
            tab_id=session.tab_id,
            agent_type=session.agent_type,
            run_epoch=tailer._run_epoch,
        )
        assert tailer.adapter.provider_message_lifecycle(ended_ctx) == (False, 0)
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_truncated_clean_eof_concurrent_cancel_persists_one_terminal() -> None:
    """Locking regression (review B1): the retryable clean-EOF failure and the
    active-turn id/guard release must be atomic under ``_send_lock``. A manual
    Stop racing the EOF fail path must not persist a SECOND turn_completed
    (failed + cancelled). We inject the cancel at the fail path's terminal
    publish; with the fix the cancel blocks on the lock until the failed turn is
    released and terminal, so it cannot add a cancelled edge."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("run tools then answer", [], client_turn_id="turn-race")
        await asyncio.wait_for(queue.get(), timeout=0.5)  # turn_started

        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta("**抖音工"))

        injected = {"done": False}
        original_publish = tailer._publish

        async def publish_with_racing_cancel(event: Any) -> None:
            if (
                not injected["done"]
                and event.type == AgentStreamEventType.TURN_COMPLETED
                and event.payload.get("retryable")
            ):
                injected["done"] = True
                # Race a manual Stop at the exact terminal publish. With the fix
                # this publish runs while the EOF path holds _send_lock, so the
                # cancel blocks until the turn is released/terminal.
                cancel_task = asyncio.create_task(tailer.cancel_turn())
                await asyncio.sleep(0.05)  # let the cancel reach the lock
                await original_publish(event)
                await cancel_task
                return
            await original_publish(event)

        tailer._publish = publish_with_racing_cancel  # type: ignore[method-assign]
        transport._records.put_nowait(None)  # clean EOF, final message open

        # Collect every terminal for the turn, then keep draining through a
        # quiet window to expose any late second turn_completed.
        terminals: List[Any] = []
        quiet_until: Optional[float] = None
        while True:
            timeout = (
                1.0
                if quiet_until is None
                else max(0.0, quiet_until - asyncio.get_event_loop().time())
            )
            try:
                event = await asyncio.wait_for(queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                break
            if event.type == AgentStreamEventType.TURN_COMPLETED:
                terminals.append(event)
                quiet_until = asyncio.get_event_loop().time() + 0.3
            if quiet_until is not None and asyncio.get_event_loop().time() >= quiet_until:
                break

        assert injected["done"] is True, "the race injection did not fire"
        assert len(terminals) == 1, f"expected exactly one terminal, got {len(terminals)}"
        terminal = terminals[0]
        assert terminal.payload["status"] == "failed"
        assert terminal.payload.get("retryable") is True
        assert "assistant_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_native_clean_eof_closed_final_message_without_result_completes() -> None:
    """Healthy shape proven on the real transport: the final assistant message
    is fully closed (message_stop) but the trailing ``result`` record never
    arrives before a clean EOF. This is the 602bf59d case that must keep
    synthesizing a completed turn with the FULL streamed answer."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("run tools then answer", [], client_turn_id="turn-closed")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        full_answer = "**结论**\n" + "完整的最终答复。" * 20
        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta(full_answer))
        transport._records.put_nowait(_message_stop())  # closed; result missing
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["assistant_text"].strip() == full_answer
        assert (
            terminal.payload.get("final_text", terminal.payload["assistant_text"]).strip()
            == full_answer
        )
        assert "retryable" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_native_clean_eof_no_message_scope_still_synthesizes_completed() -> None:
    """Final-only / backfill / synthetic streams never emit message_start; with
    no message scope the lifecycle gate must not block the legacy
    buffered-text synthesis (a deltas-only clean EOF still completes)."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("hello", [], client_turn_id="turn-noscope")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        answer = "A complete answer with no message envelopes at all."
        transport._records.put_nowait(_text_delta(answer))
        transport._records.put_nowait(None)
        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["assistant_text"].strip() == answer
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_native_result_authoritative_text_substitutes_short_streamed_prefix() -> None:
    """AC4: the provider ``result`` record carries the full answer but only a
    short prefix streamed as deltas. The completed turn must substitute the
    authoritative result text, log the mismatch (structured marker), and not
    deliver/journal the prefix."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("answer long", [], client_turn_id="turn-auth")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        prefix = "**抖音工"
        authoritative = prefix + "具已经做好，可以用了。" + "这是完整的权威答复内容。" * 12
        assert len(authoritative) >= 80
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta(prefix))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": authoritative,
                "usage": {"input": 10, "output": 500, "total": 500},
            }
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["assistant_text"] == authoritative
        mismatch = terminal.payload.get("final_text_mismatch")
        assert isinstance(mismatch, dict)
        assert mismatch["source"] == "result"
        assert mismatch["authoritative_len"] == len(authoritative.strip())
        assert mismatch["delivered_len"] == len(prefix.strip())
        # Private transport key must never be persisted.
        assert "_authoritative_result_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_native_result_authoritative_text_below_threshold_kept_as_is() -> None:
    """AC4 boundary: when the authoritative/streamed gap does not cross the
    configured thresholds, no substitution or marker is emitted."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("small", [], client_turn_id="turn-auth-small")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        text = "x" * 40
        authoritative = text + "y" * 20  # 60 chars total: below MIN_AUTHORITATIVE_CHARS
        assert len(authoritative) < 80
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta(text))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": authoritative,
                "usage": {"input": 1, "output": 10, "total": 10},
            }
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["assistant_text"] == text
        assert "final_text_mismatch" not in terminal.payload
        assert "_authoritative_result_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_result_backstop_compares_delivered_final_not_whole_with_commentary() -> None:
    """P1 (Codex cross-validation w-result-dot-26052392): the turn streams a
    long pre-tool commentary, runs a tool, then only a 4-char post-tool final
    (``**结论``) that closes normally, while the ``result`` record carries the
    authoritative 175-char answer. The backstop must compare the DELIVERED
    ``final_text`` (4 chars), not the whole ``assistant_text`` (commentary + 4 =
    524 chars, which used to make the gap negative and skip the fix). The
    answers-last final becomes authoritative and the commentary is preserved in
    ``assistant_text`` so the journal is corrected too."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("commentary then tool then answer", [], client_turn_id="turn-p1")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        commentary = "C" * 520
        truncated_final = "**结论"  # 4 chars, the observed truncation
        authoritative = "**结论**：" + "这是完整权威的最终答复内容。" * 12
        assert len(authoritative) == 175, len(authoritative)
        assert len(truncated_final) == 4

        # Pre-tool commentary message (closed).
        transport._records.put_nowait(_message_start("msg-comment"))
        transport._records.put_nowait(_text_delta(commentary))
        transport._records.put_nowait(_message_stop())
        # Tool round-trip.
        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        # Final message closes normally with only the 4-char prefix streamed.
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta(truncated_final))
        transport._records.put_nowait(_message_stop())
        # The authoritative result carries the full 175-char answer.
        transport._records.put_nowait(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": authoritative,
                "usage": {"input": 10, "output": 500, "total": 500},
            }
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        # The answers-last deliverable (Feishu) is the authoritative answer...
        assert terminal.payload["final_text"] == authoritative
        # ...and the whole-turn text the Dot journal records keeps the
        # commentary but ends with the authoritative answer, not the 4-char
        # prefix.
        whole = terminal.payload["assistant_text"]
        assert whole.endswith(authoritative)
        assert whole.startswith(commentary)
        assert not whole.endswith(truncated_final)
        assert whole == commentary + authoritative
        mismatch = terminal.payload["final_text_mismatch"]
        assert mismatch["delivered_len"] == 4
        assert mismatch["authoritative_len"] == 175
        assert "_authoritative_result_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_no_post_tool_final_uses_authoritative_result_keeping_commentary() -> None:
    """P1 round 2 (Codex w-result-dot-26052392): the turn streams 260 chars of
    pre-tool commentary, runs a tool, then produces ZERO post-tool final deltas
    and no final snapshot; the successful ``result`` carries the 175-char answer.
    The stale commentary must NOT be delivered as final_text, and the 260-vs-175
    negative length gap must NOT suppress the fix. The delivered answer is the
    authoritative 175 chars (final_text), while the commentary is preserved ahead
    of it in assistant_text (journal)."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("commentary, tool, no final text", [], client_turn_id="turn-p1b")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        commentary = "C" * 260
        authoritative = "**结论**：" + "这是完整权威的最终答复内容。" * 12
        assert len(commentary) == 260
        assert len(authoritative) == 175

        # Pre-tool commentary message (closed), then a tool round-trip.
        transport._records.put_nowait(_message_start("msg-comment"))
        transport._records.put_nowait(_text_delta(commentary))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        # NO final message_start/delta/snapshot after the tool — zero post-tool
        # final text. Only the authoritative result record.
        transport._records.put_nowait(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": authoritative,
                "usage": {"input": 10, "output": 400, "total": 400},
            }
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        # Dispatch (answers-last) returns final_text: the 175-char answer, not
        # the 260-char commentary.
        assert terminal.payload["final_text"] == authoritative
        # The journal-facing whole text keeps the commentary then the answer.
        assert terminal.payload["assistant_text"] == commentary + authoritative
        assert terminal.payload["assistant_text"].startswith(commentary)
        mismatch = terminal.payload["final_text_mismatch"]
        assert mismatch["post_tool_final_absent"] is True
        assert mismatch["delivered_len"] == 0
        assert mismatch["authoritative_len"] == 175
        assert "_authoritative_result_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "post_tool_chunks",
    [
        [],  # no final delta at all (Codex round 2)
        ["   "],  # single whitespace chunk (Codex round 3)
        [" ", "\n", "\t", " ", "  "],  # chunked incl. NBSP + narrow NBSP
        ["  ", " \n\t "],  # multi-char whitespace chunks
        [" ", "\n", "**结论"],  # whitespace chunks BEFORE a real short answer
    ],
)
async def test_post_tool_non_substantive_text_uses_authoritative_result(
    post_tool_chunks: List[str],
) -> None:
    """Class-level fix (Codex round 3): one predicate decides whether a
    substantive post-tool answer exists (Unicode-stripped non-empty). Whitespace
    alone — absent, single, chunked, NBSP, or whitespace before a tiny real
    answer that is still material — must never be delivered as the answer; the
    successful authoritative ``result`` is. Multi-tool shape included.

    Cases 0-3: the substantive answer is absent/empty (strip == '') -> adopted
    regardless of length thresholds. Case 4: a real 4-char answer exists but is
    still materially short -> the threshold backstop substitutes it. In all
    cases Feishu (final_text) gets the authoritative answer and the pre-tool
    commentary is preserved in assistant_text.
    """
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("commentary, two tools, answer", [], client_turn_id="turn-cls")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        commentary = "C" * 560
        authoritative = "**结论**：" + "这是完整权威的最终答复内容。" * 12
        assert len(authoritative) == 175

        # Pre-tool commentary, then TWO tools, then the post-tool chunks.
        transport._records.put_nowait(_message_start("msg-comment"))
        transport._records.put_nowait(_text_delta(commentary))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_tool_use_record("msg-tool-1", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1", "a"))
        transport._records.put_nowait(_tool_use_record("msg-tool-2", "read-2"))
        transport._records.put_nowait(_tool_result_record("read-2", "b"))
        transport._records.put_nowait(_message_start("msg-final"))
        for chunk in post_tool_chunks:
            transport._records.put_nowait(_text_delta(chunk))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": authoritative,
                "usage": {"input": 10, "output": 400, "total": 400},
            }
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        # Feishu answers-last deliverable is the authoritative 175 chars, never
        # the 560-char commentary or whitespace.
        assert terminal.payload["final_text"] == authoritative
        # Journal whole text keeps the commentary and ends with the answer.
        whole = terminal.payload["assistant_text"]
        assert whole.startswith(commentary)
        assert whole.endswith(authoritative)
        assert not whole.endswith("**结论") or authoritative.startswith("**结论")
        mismatch = terminal.payload["final_text_mismatch"]
        assert mismatch["authoritative_len"] == 175
        assert "_authoritative_result_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_clean_eof_open_final_message_with_only_whitespace_is_retryable() -> None:
    """Class-level fix: a clean EOF with an OPEN final message that streamed only
    whitespace (no message_stop/result) is still an incomplete generation. It
    fail-closes as a single retryable failure and never carries the whitespace
    or pre-tool commentary as the answer."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("answer after tool", [], client_turn_id="turn-ws-eof")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        commentary = "pre-tool commentary"
        transport._records.put_nowait(_message_start("msg-comment"))
        transport._records.put_nowait(_text_delta(commentary))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        # Final message opens, streams only whitespace (chunked, incl. NBSP),
        # then stdout ends with no message_stop/result (clean EOF).
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta("  \n"))
        transport._records.put_nowait(_text_delta(" "))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "failed"
        assert terminal.payload.get("retryable") is True
        assert "assistant_text" not in terminal.payload
        assert "final_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_complete_substantive_answer_not_overridden_or_marked() -> None:
    """Adversarial: a normal turn streams a full substantive post-tool answer
    matching the authoritative result. The backstop must NOT substitute and must
    NOT add a mismatch marker (no false positive), and commentary is untouched."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("answer fully", [], client_turn_id="turn-ok")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        commentary = "我先看一下。"
        answer = "**结论**：" + "完整答复内容。" * 40
        transport._records.put_nowait(_message_start("msg-comment"))
        transport._records.put_nowait(_text_delta(commentary))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta(answer))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": answer,
                "usage": {"input": 1, "output": 200, "total": 200},
            }
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["final_text"] == answer
        assert "final_text_mismatch" not in terminal.payload
        assert "_authoritative_result_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_failed_result_with_whitespace_post_tool_is_not_adopted_completed() -> None:
    """Adversarial: a tool ran and only whitespace streamed after it, then the
    provider result is an ERROR. There is no successful authoritative answer to
    adopt, so the turn must surface as failed (never the commentary/whitespace,
    and not a synthesized completed answer)."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("then it errors", [], client_turn_id="turn-err")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        transport._records.put_nowait(_message_start("msg-comment"))
        transport._records.put_nowait(_text_delta("pre-tool commentary"))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta(" \n"))
        transport._records.put_nowait(_message_stop())
        # Failed result carries no usable authoritative answer.
        transport._records.put_nowait(
            {
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "result": "upstream failure",
                "usage": {"input": 1, "output": 5, "total": 5},
            }
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "failed"
        assert terminal.payload.get("final_text") != "upstream failure"
        assert "final_text_mismatch" not in terminal.payload
    finally:
        await tailer.stop()


def test_is_substantive_answer_classifies_invisible_vs_real() -> None:
    """Class predicate (Codex round 7): only-whitespace / zero-width / BOM /
    control / separator text is absent; any real glyph (incl. one with a ZWSP
    embedded mid-answer) is substantive."""
    from claude_hub.services.agent_stream.base import is_substantive_answer

    assert is_substantive_answer("") is False
    assert is_substantive_answer("   \n\t ") is False
    assert is_substantive_answer("​") is False  # U+200B zero-width space
    assert is_substantive_answer("﻿") is False  # U+FEFF BOM
    assert is_substantive_answer("​﻿") is False
    assert is_substantive_answer("᠎") is False  # U+180E Cf
    assert is_substantive_answer("  ") is False  # U+2028/U+2029 Zl/Zp
    assert is_substantive_answer("x") is True
    assert is_substantive_answer("  你好  ") is True
    # ZWSP embedded INSIDE a normal answer is preserved (still substantive).
    assert is_substantive_answer("真正​最终答复。") is True
    assert is_substantive_answer(None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("nonvisible", "answer"),
    [("​", "**结论**：这是完整的长答复。" * 8), ("​", "已完成。"), ("﻿", "已完成。")],
    ids=["zwsp-long-control", "zwsp-short", "bom-short"],
)
async def test_format_only_final_adopts_received_authoritative_answer(
    nonvisible: str, answer: str
) -> None:
    """Codex round 7: post-tool text that is ONLY a format char (U+200B/U+FEFF,
    category Cf, not stripped by str.strip) must not be delivered. The successful
    authoritative ``result`` is adopted as final_text and appended to the
    preserved commentary, for both short (below length threshold) and long
    answers."""
    import unicodedata

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    assert nonvisible.strip() == nonvisible  # strip() does NOT remove Cf
    assert all(unicodedata.category(ch) == "Cf" for ch in nonvisible)

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("invisible final", [], client_turn_id="turn-fmt-result")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        commentary = "工具前计划。"
        transport._records.put_nowait(_message_start("msg-comment"))
        transport._records.put_nowait(_text_delta(commentary))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta(nonvisible))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": answer,
            }
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["final_text"] == answer
        whole = terminal.payload["assistant_text"]
        assert whole.startswith(commentary)
        assert whole.endswith(answer)
        assert terminal.payload["final_text_mismatch"]["post_tool_final_absent"] is True
        assert "_authoritative_result_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_format_only_closed_message_missing_result_cannot_certify_answer() -> None:
    """Codex round 7: an OPEN... actually CLOSED final message that streamed only
    U+200B then message_stop but NO result and clean EOF must not be synthesized
    as a completed answer delivering the invisible char; it fails."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("no visible final", [], client_turn_id="turn-fmt-eof")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta("​"))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(None)  # closed, no result, clean EOF

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "failed"
        assert "final_text" not in terminal.payload
        assert "assistant_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_normal_answer_with_embedded_zwsp_completes_unmodified() -> None:
    """Codex round 7 boundary: a normal long answer that legitimately contains a
    ZWSP in its middle must complete and be delivered verbatim (the predicate is
    presence-only and never deletes embedded format chars)."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("answer with embedded zwsp", [], client_turn_id="turn-emb")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        answer = "真正​最终答复。" * 20
        transport._records.put_nowait(_tool_use_record("msg-tool", "read-1"))
        transport._records.put_nowait(_tool_result_record("read-1"))
        transport._records.put_nowait(_message_start("msg-final"))
        transport._records.put_nowait(_text_delta(answer))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": answer,
            }
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload.get("final_text", terminal.payload["assistant_text"]) == answer
        assert "​" in terminal.payload.get("final_text", terminal.payload["assistant_text"])
        assert "final_text_mismatch" not in terminal.payload
    finally:
        await tailer.stop()


# ---------------------------------------------------------------------------
# Codex cross-validation round 8: isolated combining marks (P1-A) and
# empty/non-substantive success result with no post-tool final (P1-B).
# ---------------------------------------------------------------------------


def test_is_substantive_answer_ignores_isolated_combining_marks_but_keeps_clusters() -> None:
    """P1-A: base-less Mn/Me marks (variation selectors, CGJ, supplementary VS)
    alone prove no answer; the same marks attached to a base, keycap sequences
    and ZWJ emoji are substantive."""
    from claude_hub.services.agent_stream.base import is_substantive_answer

    # Isolated marks / invisible.
    for ch in ("️", "︎", "͏", "󠄀"):  # VS16, VS15, CGJ, supplementary VS
        assert is_substantive_answer(ch) is False, hex(ord(ch))
    assert is_substantive_answer("️︎") is False
    # Meaningful clusters.
    assert is_substantive_answer("é") is True  # e + U+0301
    assert is_substantive_answer("1️⃣") is True  # digit + VS16 + keycap
    assert is_substantive_answer("👩‍💻") is True  # ZWJ emoji
    assert is_substantive_answer("已️完成") is True  # VS16 between real chars
    assert is_substantive_answer("a") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mark", "answer"),
    [
        ("\ufe0f", "**结论**：" + "长答复。" * 8),
        ("\ufe0f", "已完成。"),
        ("\ufe0e", "已完成。"),
        ("\u034f", "已完成。"),
        ("\U000e0100", "已完成。"),
    ],
    ids=[
        "vs16-long",
        "vs16-short",
        "vs15-short",
        "cgj-short",
        "supplementary-vs-short",
    ],
)
async def test_standalone_mark_final_uses_authoritative_answer(mark: str, answer: str) -> None:
    """P1-A: post-tool text that is ONLY a base-less combining mark (VS16/VS15/
    CGJ/supplementary VS) is absent. A successful authoritative result (short OR
    long — not gated by the 80-char threshold) is delivered and commentary kept."""
    import unicodedata

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    assert unicodedata.category(mark) in {"Mn", "Me"}
    assert mark.strip() == mark  # strip does not remove the mark

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("standalone selector", [], client_turn_id="turn-mark")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        plan = "工具前计划。"
        _two_tools_with_plan(transport, plan)
        transport._records.put_nowait(_message_start("mark-final"))
        transport._records.put_nowait(_text_delta(mark))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_success_result(answer))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["final_text"] == answer
        whole = terminal.payload["assistant_text"]
        assert whole.startswith(plan * 2)
        assert whole.endswith(answer)
        assert terminal.payload["final_text_mismatch"]["post_tool_final_absent"] is True
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_selector_only_closed_eof_does_not_certify_answer() -> None:
    """P1-A: a final message that streamed only VS16, closed, with no result and a
    clean EOF, is not a real answer: fail (retryable), no text delivered."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = None
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("selector eof", [], client_turn_id="turn-sel-eof")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        _two_tools_with_plan(transport, "前置计划。")
        transport._records.put_nowait(_message_start("sel-final"))
        transport._records.put_nowait(_text_delta("️"))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        # Closed message, no result, clean EOF, non-substantive content: the
        # clean-EOF synthesis refuses to certify it, so it ends failed with no
        # answer text carried (the precise retryable flag is not asserted; the
        # guarantee is that no invisible marker is delivered as completed).
        assert terminal.payload["status"] == "failed"
        assert "final_text" not in terminal.payload
        assert "assistant_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "authority",
    ["", "​", "﻿", "   ", None],
    ids=["empty", "zwsp", "bom", "spaces", "missing"],
)
async def test_no_posttool_final_and_nonsubstantive_result_fails_not_plan(
    authority: object,
) -> None:
    """P1-B: a tool ran, zero post-tool final, and the success result is
    empty/zero-width/BOM/whitespace/missing. Neither source has an answer, so the
    turn fails retryable and dispatch raises — the pre-tool plan must never be
    returned as the answer (covered for authority present/absent)."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("no usable answer", [], client_turn_id="turn-noanswer")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        plan = "这只是工具执行前的计划。"
        _two_tools_with_plan(transport, plan)
        if authority is None:
            transport._records.put_nowait(
                {"type": "result", "subtype": "success", "is_error": False}
            )
        else:
            transport._records.put_nowait(_success_result(authority))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "failed"
        assert terminal.payload.get("retryable") is True
        assert "final_text" not in terminal.payload
        assert "assistant_text" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_substantive_streamed_final_with_empty_authority_delivers_final() -> None:
    """P1-B control: a real post-tool final DID stream but the success result is
    empty -> trust the streamed final (do not fail), commentary preserved only in
    the whole text."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message(
            "real final, empty result", [], client_turn_id="turn-final-emptyauth"
        )
        await asyncio.wait_for(queue.get(), timeout=0.5)

        plan = "计划。"
        answer = "这是真实的最终答复，应照常投递。"
        _two_tools_with_plan(transport, plan)
        transport._records.put_nowait(_message_start("fe-final"))
        transport._records.put_nowait(_text_delta(answer))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_success_result(""))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["final_text"] == answer
        assert terminal.payload["assistant_text"] == plan * 2 + answer
        assert "final_text_mismatch" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_no_tool_no_final_empty_authority_completed_dispatches_as_no_text() -> None:
    """P1-B control: NO tool ran and the provider reports an empty success with
    no streamed text — completion status stays ``completed`` (we must not rewrite
    the provider's own status), and the dispatch selection itself raises rather
    than returning text."""
    from claude_hub.services.agent_stream.base import is_substantive_answer
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("empty", [], client_turn_id="turn-empty-ok")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        transport._records.put_nowait(_success_result(""))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        # Provider status preserved; no answer text attached.
        assert terminal.payload["status"] == "completed"
        assert not terminal.payload.get("assistant_text")
        # The delivery gate treats that as "no assistant text".
        assert not is_substantive_answer(terminal.payload.get("assistant_text"))
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_long_answer_preserves_combining_keycap_zwj_and_embedded_format() -> None:
    """P1-A control: a real long answer (chunked) containing base+Mn (é), keycap
    (1+VS16+U+20E3), ZWJ emoji and an embedded ZWSP completes verbatim with no
    mismatch marker — combining/format chars attached to bases are preserved."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("real unicode answer", [], client_turn_id="turn-real-marks")
        await asyncio.wait_for(queue.get(), timeout=0.5)

        plan = "计划说明。"
        answer = "组合eé、键帽1️⃣、程序员👩‍💻、正文​正常。" * 10
        _two_tools_with_plan(transport, plan)
        transport._records.put_nowait(_message_start("real-marks-final"))
        for offset in range(0, len(answer), 3):
            transport._records.put_nowait(_text_delta(answer[offset : offset + 3]))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_success_result(answer))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["final_text"] == answer
        assert terminal.payload["assistant_text"] == plan * 2 + answer
        assert "final_text_mismatch" not in terminal.payload
    finally:
        await tailer.stop()


# ---------------------------------------------------------------------------
# Codex cross-validation round 9: explicit-cancelled demotion guard (P1) and
# whole-cluster preservation when adopting an authoritative result (P2).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [[" \n", "️", "\t"], [" ", "͏", "⃣", " "]],
    ids=["padded-selector", "padded-marks"],
)
async def test_padded_isolated_marks_use_short_authoritative_result(
    chunks: List[str],
) -> None:
    """Control: whitespace-padded isolated marks (ASCII+VS16, NBSP+CGJ+keycap
    enclosing mark+NNBSP) are absent; the short authoritative answer '好' is
    adopted and commentary preserved exactly."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("padded marks", [], client_turn_id="turn-padded")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        plan = "先核验。"
        _two_tools_with_plan(transport, plan)
        transport._records.put_nowait(_message_start("padded-final"))
        for chunk in chunks:
            transport._records.put_nowait(_text_delta(chunk))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_success_result("好"))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload["final_text"] == "好"
        assert terminal.payload["assistant_text"] == plan * 2 + "好"
    finally:
        await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["好", "👍"], ids=["single-han", "single-emoji"])
async def test_open_final_valid_short_stream_and_result_completes(answer: str) -> None:
    """Control: a real short post-tool final streamed (final message open, no
    message_stop) plus a successful result completes and is delivered, never
    wrongly marked retryable, with a single terminal."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("short answer", [], client_turn_id="turn-open-short")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        _two_tools_with_plan(transport, "计划。")
        transport._records.put_nowait(_message_start("open-short-final"))
        transport._records.put_nowait(_text_delta(answer))
        # Deliberately no message_stop; explicit successful result present.
        transport._records.put_nowait(_success_result(answer))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert terminal.payload.get("final_text", terminal.payload["assistant_text"]) == answer
        assert "retryable" not in terminal.payload
    finally:
        await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["好", ""], ids=["streamed-short", "empty"])
async def test_no_tool_empty_result_does_not_gain_retryable_failure(
    answer: str,
) -> None:
    """Control: with NO tool, an empty-result success stays the provider's own
    completed status (never rewritten to a retryable failure); streamed short
    text is delivered, and the all-empty case is rejected at dispatch."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("no tools", [], client_turn_id="turn-no-tool")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        if answer:
            transport._records.put_nowait(_message_start("no-tool-final"))
            transport._records.put_nowait(_text_delta(answer))
            transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_success_result(""))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert "retryable" not in terminal.payload
        if answer:
            assert terminal.payload["assistant_text"] == answer
        else:
            assert not terminal.payload.get("assistant_text")
    finally:
        await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("post_tool_text", ["已生成部分", ""], ids=["with-text-control", "no-text"])
async def test_explicit_provider_cancelled_result_remains_cancelled(
    post_tool_text: str,
) -> None:
    """P1: a provider result subtype=cancelled must keep status 'cancelled' with
    no retryable/error rewrite, whether post-tool text streamed or not."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("provider cancels", [], client_turn_id="turn-provider-cancel")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        _two_tools_with_plan(transport, "执行前计划。")
        if post_tool_text:
            transport._records.put_nowait(_message_start("cancel-final"))
            transport._records.put_nowait(_text_delta(post_tool_text))
        transport._records.put_nowait(
            {"type": "result", "subtype": "cancelled", "is_error": False, "result": ""}
        )
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "cancelled"
        assert "retryable" not in terminal.payload
        assert terminal.payload.get("error_message") is None
    finally:
        await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["备注ȩ́", "键帽1️⃣"], ids=["multiple-mn", "keycap"])
async def test_authority_adoption_keeps_whole_commentary_combining_cluster(
    plan: str,
) -> None:
    """P2: commentary ending in a legal grapheme cluster (base + multiple Mn, or
    1 + VS16 + keycap U+20E3) is preserved byte-for-byte when the short
    authoritative answer is adopted — no combining mark is stripped."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("commentary cluster", [], client_turn_id="turn-cluster-edge")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        _two_tools_with_plan(transport, plan)
        transport._records.put_nowait(_success_result("好"))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["final_text"] == "好"
        assert terminal.payload["assistant_text"] == plan * 2 + "好"
    finally:
        await tailer.stop()


# ---------------------------------------------------------------------------
# Codex cross-validation round 10: legal emoji tag-flag clusters must survive
# authoritative adoption verbatim (no Unicode-category trimming of commentary).
# ---------------------------------------------------------------------------

# Subdivision flag = black flag U+1F3F4 + tag letters + tag_cancel U+E007F.
ENGLAND_FLAG = "🏴󠁧󠁢󠁥󠁮󠁧󠁿"
SCOTLAND_FLAG = "🏴󠁧󠁢󠁳󠁣󠁴󠁿"
WALES_FLAG = "🏴󠁧󠁢󠁷󠁬󠁳󠁿"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag,name",
    [(ENGLAND_FLAG, "england"), (SCOTLAND_FLAG, "scotland"), (WALES_FLAG, "wales")],
    ids=["england", "scotland", "wales"],
)
async def test_authority_adoption_preserves_tag_flag_commentary(flag: str, name: str) -> None:
    """P2 (round 10): commentary ending in a legal subdivision emoji-tag flag
    (black flag + six/five Cf tag codepoints) is preserved byte-for-byte when
    the short authoritative answer is adopted — the Cf tags must not be stripped
    (they are part of the emoji extended grapheme cluster), for
    England/Scotland/Wales."""
    import unicodedata

    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    # The tag codepoints are category Cf but the sequence is a valid emoji.
    assert flag[0] == "🏴"
    assert all(unicodedata.category(ch) == "Cf" for ch in flag[1:])

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("flag commentary", [], client_turn_id=f"turn-{name}")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        plan = "分区旗" + flag
        _two_tools_with_plan(transport, plan)
        transport._records.put_nowait(_success_result("好"))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["final_text"] == "好"
        assert terminal.payload["assistant_text"] == plan * 2 + "好"
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_authority_adoption_preserves_punctuation_ending_commentary() -> None:
    """Control: commentary ending in ordinary punctuation/Chinese full stop (no
    trailing whitespace) is preserved verbatim on authoritative adoption."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("punct commentary", [], client_turn_id="turn-punct")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        plan = "结论如下："
        _two_tools_with_plan(transport, plan)
        transport._records.put_nowait(_success_result("好"))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["final_text"] == "好"
        assert terminal.payload["assistant_text"] == plan * 2 + "好"
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_complete_tag_flag_streamed_final_preserved_verbatim() -> None:
    """Control: a complete tag flag delivered as the real streamed final answer
    (closed message + matching result) is delivered verbatim with no marker."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    completion_q = await tailer.subscribe_completion()
    queue = await tailer.subscribe()
    try:
        await asyncio.sleep(0.05)
        await tailer.send_message("flag answer", [], client_turn_id="turn-tag-final")
        await asyncio.wait_for(queue.get(), timeout=0.5)
        _two_tools_with_plan(transport, "答案保留原符号。")
        transport._records.put_nowait(_message_start("tag-flag-final-msg"))
        for ch in ENGLAND_FLAG:
            transport._records.put_nowait(_text_delta(ch))
        transport._records.put_nowait(_message_stop())
        transport._records.put_nowait(_success_result(ENGLAND_FLAG))
        transport._records.put_nowait(None)

        terminal = await _collect_terminal(completion_q)
        assert terminal.payload["status"] == "completed"
        assert (
            terminal.payload.get("final_text", terminal.payload["assistant_text"]) == ENGLAND_FLAG
        )
        assert "final_text_mismatch" not in terminal.payload
    finally:
        await tailer.stop()


def test_claude_adapter_tracks_open_assistant_message_lifecycle() -> None:
    """AC6(e): per-message open count isolates a closed tool message from a
    still-open final message, and resets on the result record."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    # Tool message opens then closes; the final answer message opens but never
    # closes (the truncation shape).
    assert adapter.provider_message_lifecycle(ctx) == (False, 0)
    adapter.normalize_line(_message_start("msg-tool"), ctx)
    assert adapter.provider_message_lifecycle(ctx) == (True, 1)
    adapter.normalize_line(_message_stop(), ctx)
    assert adapter.provider_message_lifecycle(ctx) == (True, 0)
    adapter.normalize_line(_message_start("msg-final"), ctx)
    assert adapter.provider_message_lifecycle(ctx) == (True, 1)

    # A fresh turn (new run_epoch) starts clean; closing the final message then
    # seeing a result clears scope entirely.
    ctx2 = NormalizeContext(
        session_id="s1",
        tab_id="t1",
        agent_type=AgentType.CLAUDE,
        run_epoch=1,
    )
    assert adapter.provider_message_lifecycle(ctx2) == (False, 0)
    adapter.normalize_line(_message_start("msg-a"), ctx2)
    adapter.normalize_line(_message_stop(), ctx2)
    assert adapter.provider_message_lifecycle(ctx2) == (True, 0)
    adapter.normalize_line({"type": "result", "subtype": "success"}, ctx2)
    assert adapter.provider_message_lifecycle(ctx2) == (False, 0)


@pytest.mark.asyncio
async def test_native_provider_completion_then_nonzero_exit_emits_exactly_one_completion() -> None:
    """A provider that emits a terminal ``result``/``turn_completed`` and then
    exits nonzero must produce exactly ONE terminal completion — the provider's
    own (mapped from ``is_error``/``subtype``). The EOF branch must NOT
    synthesize a second failed ``turn_completed`` just because ``exit_error``
    is set."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = "provider exited with code 1 after completion"
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id="turn-double")
    started = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started.type == AgentStreamEventType.TURN_STARTED

    # Provider emits a successful result (turn_completed status=completed),
    # then the process exits nonzero.
    transport._records.put_nowait({"type": "result", "subtype": "success"})
    transport._records.put_nowait(None)

    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    # Provider's own status, not a synthesized "failed".
    assert completed.payload["status"] == "completed"
    assert completed.turn_id == "turn-double"

    # Wait for EOF processing; no second completion should be synthesized.
    await asyncio.sleep(0.05)
    assert queue.empty()
    assert tailer._active_turn_id is None
    assert transport.turn_in_flight is False
    await tailer.stop()


@pytest.mark.asyncio
async def test_native_provider_error_result_then_nonzero_exit_emits_exactly_one_failed_completion() -> (
    None
):
    """When the provider's ``result`` record carries ``is_error=True`` (or
    ``subtype=error``), the mapped ``turn_completed(status=failed)`` is the
    single terminal event. A subsequent nonzero exit must NOT add a second
    failed completion."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=False)
    transport.exit_error = "provider exited with code 1"
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id="turn-err")
    started = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started.type == AgentStreamEventType.TURN_STARTED

    # Provider emits an error result, then exits nonzero.
    transport._records.put_nowait({"type": "result", "is_error": True, "result": "tool failure"})
    transport._records.put_nowait(None)

    # The error event from the result record.
    error_evt = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert error_evt.type == AgentStreamEventType.ERROR
    assert "tool failure" in error_evt.payload["message"]

    # Exactly one turn_completed, status=failed (from the result record).
    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    assert completed.payload["status"] == "failed"
    assert completed.turn_id == "turn-err"

    # No second completion synthesized from the nonzero exit.
    await asyncio.sleep(0.05)
    assert queue.empty()
    assert tailer._active_turn_id is None
    assert transport.turn_in_flight is False
    await tailer.stop()


@pytest.mark.asyncio
async def test_codex_fatal_eof_emits_error_and_failed_turn_completed_once() -> None:
    """For Codex (eof_is_fatal=True), the persistent app-server dying (EOF)
    is fatal. The in-flight turn must get an ``error`` event and exactly one
    failed ``turn_completed``, then the session fails closed."""
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=True)
    session = _native_session()
    session.agent_type = AgentType.CODEX
    observed: List[AgentStreamEvent] = []
    observed_completion = asyncio.Event()

    async def observe(event: AgentStreamEvent) -> None:
        observed.append(event)
        observed_completion.set()

    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
        post_persist_observers=[observe],
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id="turn-codex-1")
    started = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started.type == AgentStreamEventType.TURN_STARTED

    # The app-server dies mid-turn: EOF with no turn/completed.
    transport._records.put_nowait(None)

    error_evt = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert error_evt.type == AgentStreamEventType.ERROR
    assert "native transport process exited" in error_evt.payload["message"]

    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    assert completed.payload["status"] == "failed"
    assert completed.turn_id == "turn-codex-1"
    await asyncio.wait_for(observed_completion.wait(), timeout=0.5)
    assert [(event.turn_id, event.payload["status"]) for event in observed] == [
        ("turn-codex-1", "failed")
    ]

    # The session must be hard-failed after the app-server dies.
    assert tailer.hard_failed is True
    assert queue.empty()
    await tailer.stop()


@pytest.mark.asyncio
async def test_codex_turn_completed_ack_after_persistence_no_turn_ahead() -> None:
    """For Codex, ``turn/completed`` must clear ``_active_turn_id`` and
    release the turn guard ONLY after the completion event has been persisted
    and fanned out. Otherwise a concurrent ``send_message`` could publish a
    new ``turn_started`` that sequences ahead of the old turn's completion.

    We verify this by checking that the completion event is fanned out
    (arrives on the subscriber queue) before the turn guard is released."""
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    transport = _FakeNativeTransport(eof_is_fatal=True)
    session = _native_session()
    session.agent_type = AgentType.CODEX
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    await asyncio.sleep(0.05)

    await tailer.send_message("hello", [], client_turn_id="turn-codex-2")
    started = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started.type == AgentStreamEventType.TURN_STARTED
    assert tailer._active_turn_id == "turn-codex-2"

    # The provider emits turn/completed. The tailer must persist+fanout the
    # completion BEFORE clearing _active_turn_id and calling
    # acknowledge_turn_complete.
    transport._records.put_nowait(
        {
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {
                "threadId": "th-1",
                "turn": {"id": "tu-1", "status": "completed"},
            },
        }
    )

    completed = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    assert completed.turn_id == "turn-codex-2"

    # After the completion is fanned out, the turn guard must be released.
    assert tailer._active_turn_id is None
    assert transport.turn_in_flight is False

    # A new send must now succeed (guard was released after persistence).
    await tailer.send_message("next", [], client_turn_id="turn-codex-3")
    started2 = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert started2.type == AgentStreamEventType.TURN_STARTED
    assert started2.turn_id == "turn-codex-3"
    await tailer.stop()


@pytest.mark.asyncio
async def test_terminal_append_failure_wakes_live_completion_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A failed durable terminal write cannot strand a direct waiter."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport()
    session = _native_session()
    observed: List[AgentStreamEvent] = []

    async def observer(event: AgentStreamEvent) -> None:
        observed.append(event)

    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
        post_persist_observers=[observer],
    )
    queue = await tailer.subscribe_completion()
    await tailer.send_message("hello", [], client_turn_id="turn-store-failure")

    append = tailer.store.append

    async def fail_terminal_append(event: AgentStreamEvent) -> AgentStreamEvent:
        if event.type == AgentStreamEventType.TURN_COMPLETED:
            raise OSError("disk full")
        return await append(event)

    monkeypatch.setattr(tailer.store, "append", fail_terminal_append)
    transport._records.put_nowait({"type": "result", "subtype": "success"})

    failure = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert failure.type == AgentStreamEventType.TURN_COMPLETED
    assert failure.turn_id == "turn-store-failure"
    assert failure.stream_sequence == -1
    assert failure.payload == {
        "status": "failed",
        "error_message": "Chat turn completed but its final state could not be saved.",
        "_hub_volatile_terminal_failure": True,
    }
    assert transport.turn_in_flight is False
    assert tailer._active_turn_id is None
    await asyncio.sleep(0)
    assert observed == []
    await tailer.stop()


@pytest.mark.asyncio
async def test_approval_forces_delivery_to_a_full_completion_queue(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A full error backlog cannot hide a blocking approval forever."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(_FakeNativeTransport()),
    )
    queue = await tailer.subscribe_completion()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=1,
        turn_id="turn-approval",
    )
    error = ctx.event(AgentStreamEventType.ERROR, {"message": "transient"})
    for _ in range(queue.maxsize):
        tailer._fanout_completion(error)
    approval = ctx.event(
        AgentStreamEventType.APPROVAL_REQUIRED,
        {"questions": [{"id": "q1", "question": "Continue?"}]},
        call_id="question-1",
    )

    tailer._fanout_completion(approval)

    delivered = [queue.get_nowait() for _ in range(queue.qsize())]
    assert approval in delivered
    await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subscribe_method", "subscriber_attr"),
    [
        ("subscribe", "_subscribers"),
        ("subscribe_completion", "_completion_subscribers"),
    ],
)
@pytest.mark.parametrize("cancelled", [False, True])
async def test_subscribe_rolls_back_queue_when_start_does_not_complete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    subscribe_method: str,
    subscriber_attr: str,
    cancelled: bool,
) -> None:
    """A failed or cancelled start cannot leak an unreachable subscriber."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(_FakeNativeTransport()),
    )
    failure: BaseException = asyncio.CancelledError() if cancelled else RuntimeError("start failed")
    monkeypatch.setattr(tailer, "start", AsyncMock(side_effect=failure))

    expected = asyncio.CancelledError if cancelled else RuntimeError
    with pytest.raises(expected):
        await getattr(tailer, subscribe_method)()

    assert getattr(tailer, subscriber_attr) == set()


@pytest.mark.asyncio
async def test_error_append_failure_wakes_live_completion_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A failed pre-terminal ERROR write cannot strand a direct waiter."""
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport()
    session = _native_session()
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe_completion()
    await tailer.send_message("hello", [], client_turn_id="turn-error-store-failure")

    append = tailer.store.append

    async def fail_error_append(event: AgentStreamEvent) -> AgentStreamEvent:
        if event.type == AgentStreamEventType.ERROR:
            raise OSError("disk full")
        return await append(event)

    monkeypatch.setattr(tailer.store, "append", fail_error_append)
    assert tailer.native_transport is not None
    with pytest.raises(
        RuntimeError,
        match="turn stopped but its cancelled state could not be persisted",
    ):
        async with tailer._send_lock:
            await tailer._cancel_active_turn_locked(
                tailer.native_transport,
                error_message="boom",
                await_teardown=True,
            )

    failure = await asyncio.wait_for(queue.get(), timeout=0.5)
    assert failure.type == AgentStreamEventType.TURN_COMPLETED
    assert failure.turn_id == "turn-error-store-failure"
    assert failure.stream_sequence == -1
    assert failure.payload == {
        "status": "failed",
        "error_message": "Chat turn completed but its final state could not be saved.",
        "_hub_volatile_terminal_failure": True,
    }
    assert transport.turn_in_flight is False
    assert tailer._active_turn_id is None
    await tailer.stop()


# ── Native parent/child lifecycle isolation ────────────────────────────────


@pytest.mark.asyncio
async def test_child_completion_keeps_headless_parent_alive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport(eof_is_fatal=True)
    transport.active_thread_id = "parent-thread"
    session = _native_session(AgentType.CODEX)
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
    )
    try:
        await tailer.start()
        await tailer.send_message("work", [], client_turn_id="headless-parent")
        monkeypatch.setattr(tailer_module, "IDLE_TTL_S", 0)
        transport._records.put_nowait(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "child-thread",
                    "turn": {"id": "child-turn", "status": "completed"},
                },
            }
        )
        transport._records.put_nowait(
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "parent-thread", "delta": "still working"},
            }
        )
        event = await _wait_for_store_event(tailer._store, AgentStreamEventType.TEXT_DELTA)
        assert event.turn_id == "headless-parent"
        assert event.payload["text"] == "still working"
        assert transport.turn_in_flight
        assert not transport.stop_called
    finally:
        await tailer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_type", [AgentType.CODEX, AgentType.TRAEX])
async def test_child_completion_preserves_parent_turn_and_final_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent_type: AgentType
) -> None:
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    transport = _FakeNativeTransport(eof_is_fatal=True)
    transport.active_thread_id = "parent-thread"
    session = _native_session(agent_type)
    observed = []

    async def observe(event):
        observed.append(event)

    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(transport),
        post_persist_observers=[observe],
    )
    queue = await tailer.subscribe()

    def emit(method, thread="parent-thread", **params):
        transport._records.put_nowait({"method": method, "params": {"threadId": thread, **params}})

    try:
        await tailer.send_message("work", [], client_turn_id="parent-turn")
        assert (await asyncio.wait_for(queue.get(), 1)).type == AgentStreamEventType.TURN_STARTED
        emit("item/agentMessage/delta", delta="before ")
        emit("turn/started", "child-thread", turn={"id": "child-turn"})
        emit("item/agentMessage/delta", "child-thread", delta="child report")
        emit(
            "turn/completed",
            "child-thread",
            turn={"id": "child-turn", "status": "completed"},
        )
        emit("item/agentMessage/delta", delta="after")
        received = []
        while True:
            event = await asyncio.wait_for(queue.get(), 1)
            received.append(event)
            if event.type == AgentStreamEventType.TEXT_DELTA and event.payload["text"] == "after":
                break
        assert tailer._active_turn_id == "parent-turn"
        assert transport.turn_in_flight
        assert not observed
        assert not any(e.type == AgentStreamEventType.TURN_COMPLETED for e in received)
        assert any(e.payload.get("subagent_thread") == "child-thread" for e in received)
        emit("turn/completed", turn={"id": "provider-parent", "status": "completed"})
        final = await asyncio.wait_for(queue.get(), 1)
        assert final.type == AgentStreamEventType.TURN_COMPLETED
        assert final.payload["assistant_text"] == "before after"
        await asyncio.sleep(0)
        assert len(observed) == 1
        assert not transport.turn_in_flight

        # A late child continuation cannot mint another top-level turn.
        emit("turn/started", "child-thread", turn={"id": "child-followup"})
        emit("item/reasoning/textDelta", delta="barrier")
        await asyncio.sleep(0.05)
        assert tailer._active_turn_id is None
        assert not transport.turn_in_flight
        assert queue.empty()
    finally:
        await tailer.stop()


# ── long-poll wait: bounded queue-drain (no per-tick read_since) ─────────────


def _wait_event(session_id: str, seq: int) -> AgentStreamEvent:
    now = datetime.now(timezone.utc)
    return AgentStreamEvent(
        stream_sequence=seq,
        session_id=session_id,
        tab_id="tab-wait",
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TEXT_DELTA,
        turn_id="turn-1",
        message_id="m-1",
        payload={"text": f"chunk-{seq}"},
        created_at=now,
    )


def _setup_wait_manager(
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    queue: asyncio.Queue,
    read_since_impl,
):
    """Wire the tailer manager so subscribe returns ``queue`` and get_store
    returns a store whose ``read_since`` is ``read_since_impl``."""
    from claude_hub.api import agent_stream as agent_stream_api

    mock_adapter = MagicMock()
    mock_adapter.capabilities.return_value = StreamCapabilities(
        structured=True, adapter_id="mock", schema_version=1
    )
    monkeypatch.setattr(agent_stream_api, "get_adapter_for_session", lambda s: mock_adapter)

    manager = agent_stream_api._get_tailer_manager()

    async def _fake_subscribe(session: ManagedSession) -> asyncio.Queue:
        return queue

    monkeypatch.setattr(manager, "subscribe", _fake_subscribe)

    class _Store:
        async def read_since(self, since: int, limit: int = 200) -> AgentStreamEventPage:
            page = await read_since_impl(since, limit)
            assert isinstance(page, AgentStreamEventPage)
            return page

    monkeypatch.setattr(manager, "get_store", lambda ws, sid: _Store())
    return manager


def test_wait_initial_read_since_then_no_reread_on_health_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the initial catch-up read_since returns empty, repeated health
    poll timeouts must NOT call read_since again. The store scan is O(rows)
    and must not run on every 1s tick."""
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_id = "ws-wait-health"
    session_id = "s-wait-health"
    workspace_manager.sessions[session_id] = _sse_session(workspace_id, session_id)

    queue: asyncio.Queue = asyncio.Queue()
    read_calls = {"n": 0}

    async def _read_since(since: int, limit: int = 200) -> AgentStreamEventPage:
        read_calls["n"] += 1
        return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)

    _setup_wait_manager(monkeypatch, session_id, queue, _read_since)

    # Shorten the health poll so the test runs fast; we restore it after.
    original_poll = agent_stream_api._SSE_HEALTH_POLL_S
    agent_stream_api._SSE_HEALTH_POLL_S = 0.01
    try:
        payload = agent_stream_api.AgentStreamWaitRequest(
            since_sequence=-1,
            timeout_seconds=0.05,
        )

        async def run() -> AgentStreamEventPage:
            return await agent_stream_api.wait_stream_events(
                managed_session_id=session_id,
                payload=payload,
                current_user=User(open_id="local", name="L", email="l@l", avatar_url=None),
            )

        page = asyncio.run(asyncio.wait_for(run(), timeout=5.0))
    finally:
        agent_stream_api._SSE_HEALTH_POLL_S = original_poll

    # Exactly one read_since call: the initial catch-up. The ~5 health ticks
    # that fired during the 50ms window must not have triggered additional
    # scans.
    assert read_calls["n"] == 1
    assert page.events == []


def test_wait_consumes_queue_event_without_read_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the initial read_since is empty and a single contiguous event
    arrives on the subscriber queue, the waiter must return it directly
    without calling read_since again."""
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_id = "ws-wait-queue"
    session_id = "s-wait-queue"
    workspace_manager.sessions[session_id] = _sse_session(workspace_id, session_id)

    queue: asyncio.Queue = asyncio.Queue()
    read_calls = {"n": 0}

    async def _read_since(since: int, limit: int = 200) -> AgentStreamEventPage:
        read_calls["n"] += 1
        return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)

    _setup_wait_manager(monkeypatch, session_id, queue, _read_since)

    # Push one event contiguous with the cursor (since=-1 → seq 0).
    queue.put_nowait(_wait_event(session_id, 0))

    payload = agent_stream_api.AgentStreamWaitRequest(
        since_sequence=-1,
        timeout_seconds=1.0,
    )

    async def run() -> AgentStreamEventPage:
        return await agent_stream_api.wait_stream_events(
            managed_session_id=session_id,
            payload=payload,
            current_user=User(open_id="local", name="L", email="l@l", avatar_url=None),
        )

    page = asyncio.run(asyncio.wait_for(run(), timeout=5.0))

    # Only the initial read_since ran; the queue event was consumed directly.
    assert read_calls["n"] == 1
    assert len(page.events) == 1
    assert page.events[0].stream_sequence == 0
    assert page.next_sequence == 0


def test_wait_skips_stale_overlap_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Events on the queue whose sequence is <= since must be skipped
    (they were already delivered). The waiter must not return them and must
    not call read_since for them."""
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_id = "ws-wait-stale"
    session_id = "s-wait-stale"
    workspace_manager.sessions[session_id] = _sse_session(workspace_id, session_id)

    queue: asyncio.Queue = asyncio.Queue()
    read_calls = {"n": 0}

    async def _read_since(since: int, limit: int = 200) -> AgentStreamEventPage:
        read_calls["n"] += 1
        return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)

    _setup_wait_manager(monkeypatch, session_id, queue, _read_since)

    # since=5; push stale events (seq 3, 5) then a fresh contiguous one (6).
    for seq in (3, 5, 6):
        queue.put_nowait(_wait_event(session_id, seq))

    payload = agent_stream_api.AgentStreamWaitRequest(
        since_sequence=5,
        timeout_seconds=1.0,
    )

    async def run() -> AgentStreamEventPage:
        return await agent_stream_api.wait_stream_events(
            managed_session_id=session_id,
            payload=payload,
            current_user=User(open_id="local", name="L", email="l@l", avatar_url=None),
        )

    page = asyncio.run(asyncio.wait_for(run(), timeout=5.0))

    assert read_calls["n"] == 1
    assert len(page.events) == 1
    assert page.events[0].stream_sequence == 6
    assert page.next_sequence == 6


def test_wait_drains_contiguous_queue_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the first queued event is contiguous (seq == since+1), the waiter
    must drain all further contiguous events already in the queue in one
    batch, up to the limit, without calling read_since again."""
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_id = "ws-wait-drain"
    session_id = "s-wait-drain"
    workspace_manager.sessions[session_id] = _sse_session(workspace_id, session_id)

    queue: asyncio.Queue = asyncio.Queue()
    read_calls = {"n": 0}

    async def _read_since(since: int, limit: int = 200) -> AgentStreamEventPage:
        read_calls["n"] += 1
        return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)

    _setup_wait_manager(monkeypatch, session_id, queue, _read_since)

    # since=9 → contiguous events 10..14 already queued.
    for seq in range(10, 15):
        queue.put_nowait(_wait_event(session_id, seq))

    payload = agent_stream_api.AgentStreamWaitRequest(
        since_sequence=9,
        timeout_seconds=1.0,
    )

    async def run() -> AgentStreamEventPage:
        return await agent_stream_api.wait_stream_events(
            managed_session_id=session_id,
            payload=payload,
            current_user=User(open_id="local", name="L", email="l@l", avatar_url=None),
        )

    page = asyncio.run(asyncio.wait_for(run(), timeout=5.0))

    assert read_calls["n"] == 1
    assert [e.stream_sequence for e in page.events] == [10, 11, 12, 13, 14]
    assert page.next_sequence == 14


def test_wait_gap_falls_back_to_single_read_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the first queued event is NOT contiguous (seq > since+1), the
    waiter must reconcile by calling read_since exactly once and returning
    its page. This covers subscriber-queue overflow where events were
    dropped."""
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_id = "ws-wait-gap"
    session_id = "s-wait-gap"
    workspace_manager.sessions[session_id] = _sse_session(workspace_id, session_id)

    queue: asyncio.Queue = asyncio.Queue()
    read_calls = {"n": 0}

    # The gap-fallback read_since returns the missing events. The initial
    # catch-up call must return empty so we reach the queue.
    async def _read_since(since: int, limit: int = 200) -> AgentStreamEventPage:
        read_calls["n"] += 1
        if read_calls["n"] == 1:
            return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)
        events = [_wait_event(session_id, since + 1)]
        return AgentStreamEventPage(events=events, next_sequence=since + 1, has_more=False)

    _setup_wait_manager(monkeypatch, session_id, queue, _read_since)

    # since=9 but the queue jumps to seq 12 (10 and 11 were dropped).
    queue.put_nowait(_wait_event(session_id, 12))

    payload = agent_stream_api.AgentStreamWaitRequest(
        since_sequence=9,
        timeout_seconds=1.0,
    )

    async def run() -> AgentStreamEventPage:
        return await agent_stream_api.wait_stream_events(
            managed_session_id=session_id,
            payload=payload,
            current_user=User(open_id="local", name="L", email="l@l", avatar_url=None),
        )

    page = asyncio.run(asyncio.wait_for(run(), timeout=5.0))

    # Initial read_since (empty) + one gap-fallback read_since = 2 calls.
    assert read_calls["n"] == 2
    assert len(page.events) == 1
    assert page.events[0].stream_sequence == 10


def test_wait_drains_full_batch_sets_has_more_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When more than 200 contiguous events are queued, the waiter must
    return exactly 200 and set ``has_more=True`` so consumers (e.g. the
    hydration loop) know more events are immediately available."""
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_id = "ws-wait-fullbatch"
    session_id = "s-wait-fullbatch"
    workspace_manager.sessions[session_id] = _sse_session(workspace_id, session_id)

    queue: asyncio.Queue = asyncio.Queue()
    read_calls = {"n": 0}

    async def _read_since(since: int, limit: int = 200) -> AgentStreamEventPage:
        read_calls["n"] += 1
        return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)

    _setup_wait_manager(monkeypatch, session_id, queue, _read_since)

    # since=-1 → push 250 contiguous events (seq 0..249).
    for seq in range(250):
        queue.put_nowait(_wait_event(session_id, seq))

    payload = agent_stream_api.AgentStreamWaitRequest(
        since_sequence=-1,
        timeout_seconds=1.0,
    )

    async def run() -> AgentStreamEventPage:
        return await agent_stream_api.wait_stream_events(
            managed_session_id=session_id,
            payload=payload,
            current_user=User(open_id="local", name="L", email="l@l", avatar_url=None),
        )

    page = asyncio.run(asyncio.wait_for(run(), timeout=5.0))

    # Exactly the batch limit, has_more signals remaining queued events.
    assert read_calls["n"] == 1
    assert len(page.events) == 200
    assert page.events[0].stream_sequence == 0
    assert page.events[-1].stream_sequence == 199
    assert page.next_sequence == 199
    assert page.has_more is True


def test_wait_drain_skips_duplicate_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a duplicate sequence (== next_seq) appears mid-drain, the waiter
    must skip it and continue draining the remaining contiguous events
    rather than treating it as a gap."""
    from claude_hub.api import agent_stream as agent_stream_api

    workspace_id = "ws-wait-dup"
    session_id = "s-wait-dup"
    workspace_manager.sessions[session_id] = _sse_session(workspace_id, session_id)

    queue: asyncio.Queue = asyncio.Queue()
    read_calls = {"n": 0}

    async def _read_since(since: int, limit: int = 200) -> AgentStreamEventPage:
        read_calls["n"] += 1
        return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)

    _setup_wait_manager(monkeypatch, session_id, queue, _read_since)

    # since=9; push 10, 11, duplicate 11, 12, 13.
    for seq in (10, 11, 11, 12, 13):
        queue.put_nowait(_wait_event(session_id, seq))

    payload = agent_stream_api.AgentStreamWaitRequest(
        since_sequence=9,
        timeout_seconds=1.0,
    )

    async def run() -> AgentStreamEventPage:
        return await agent_stream_api.wait_stream_events(
            managed_session_id=session_id,
            payload=payload,
            current_user=User(open_id="local", name="L", email="l@l", avatar_url=None),
        )

    page = asyncio.run(asyncio.wait_for(run(), timeout=5.0))

    # Duplicate seq 11 is skipped; contiguous prefix 10..13 returned.
    assert read_calls["n"] == 1
    assert [e.stream_sequence for e in page.events] == [10, 11, 12, 13]
    assert page.next_sequence == 13
    assert page.has_more is False


@pytest.mark.asyncio
async def test_managed_archive_fences_native_owner_and_restores_conversation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Archive stops the real tailer, then restore resumes its provider identity."""
    import importlib
    import weakref

    from claude_hub.services import managed_chat
    from claude_hub.services.ttyd_manager import ttyd_manager
    from claude_hub.services.workspace_manager import WorkspaceManager

    _isolate_state_root(monkeypatch, tmp_path)
    module = importlib.import_module("claude_hub.services.agent_stream.tailer")
    monkeypatch.setattr(module, "_TAILER_MANAGERS", weakref.WeakSet())
    monkeypatch.setattr(module, "_DELETION_FENCED_SESSION_IDS", set())
    monkeypatch.setattr(module, "_PROVIDER_FENCED_SESSION_IDS", set())
    manager = WorkspaceManager()
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    monkeypatch.setattr(manager, "_assert_session_seat", lambda _session: "seat")
    session = _native_session().model_copy(
        update={
            "session_kind": SessionKind.CHAT,
            "tmux_session": "",
            "agent_session_id": "retained-conversation",
            "agent_session_id_verified": True,
        }
    )
    manager.sessions[session.id] = session
    tailers = TailerManager(session_getter=manager.sessions.get)
    transports: list[_FakeNativeTransport] = []
    identities: list[str | None] = []

    def create_native(current: ManagedSession, *_args: Any, **_kwargs: Any) -> Any:
        identities.append(current.agent_session_id)
        transport = _FakeNativeTransport()
        transport.session = current
        transport.active_thread_id = current.agent_session_id
        transports.append(transport)
        return transport

    monkeypatch.setattr(module, "create_native_session", create_native)
    monkeypatch.setattr(managed_chat, "_manager", lambda: tailers)

    async def tab_action(_tab_id: str) -> object:
        return object()

    monkeypatch.setattr(ttyd_manager, "archive_tab", tab_action)
    monkeypatch.setattr(ttyd_manager, "unarchive_tab", tab_action)
    owner = await tailers.ensure_started(session)
    await owner.store.append(
        AgentStreamEvent(
            session_id=session.id,
            tab_id=session.tab_id,
            agent_type=session.agent_type,
            stream_sequence=-1,
            created_at=datetime.now(timezone.utc),
            type=AgentStreamEventType.TEXT_DELTA,
            payload={"text": "before archive"},
        )
    )
    try:
        await manager.archive_session(session.workspace_id, session.id)
        assert transports[0].stop_called
        assert manager.sessions[session.id].archive_provider_fenced
        assert tailers.get_tailer(session.id) is None
        page = await owner.store.read_since(-1, 100)
        assert any(item.payload.get("text") == "before archive" for item in page.events)
        # Simulate the absence of process-local fences after a cold restart.
        module.release_session_stream_fence(session.id)
        with pytest.raises(RuntimeError, match="archived"):
            await tailers.ensure_started(manager.sessions[session.id])
        await manager.unarchive_session(session.workspace_id, session.id)
        assert len(transports) == 2
        assert identities == ["retained-conversation", "retained-conversation"]
        restored = manager.sessions[session.id]
        assert not restored.archive_provider_fenced
        await tailers.send_message(restored, "continue", [], "restored-turn")
        assert transports[1].sent_messages == [("continue", [])]
        assert manager.sessions[session.id].agent_session_id == "retained-conversation"
        assert any(
            item.payload.get("text") == "before archive"
            for item in (await owner.store.read_since(-1, 100)).events
        )
    finally:
        await tailers.forget_session(session.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["startup", "native_error", "hard_failed", "prepare"])
async def test_native_failure_preserves_structured_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    from claude_hub.api.routes.agent_stream import observation, runtime
    from claude_hub.services.agent_stream import StructuredSourceUnavailable
    from claude_hub.services.agent_stream.store import AgentStreamStore

    _isolate_state_root(monkeypatch, tmp_path)
    session = _native_session(AgentType.CODEX).model_copy(update={"session_kind": SessionKind.CHAT})
    store = AgentStreamStore(session.workspace_id, session.id)
    saved = await store.append(
        AgentStreamEvent(
            session_id=session.id,
            tab_id=session.tab_id or "",
            stream_sequence=-1,
            created_at=datetime.now(timezone.utc),
            agent_type=session.agent_type,
            type=AgentStreamEventType.TEXT_DELTA,
            payload={"text": "persisted reply"},
        )
    )
    transport = _CapabilityTransport()
    manager = _capability_manager(session, transport)
    manager.get_store.return_value = store
    tailer = manager.ensure_started.return_value
    tailer.last_error = "provider handshake failed"
    if failure == "startup":
        manager.ensure_started.side_effect = StructuredSourceUnavailable(
            "provider handshake failed"
        )
    elif failure == "native_error":
        tailer.native_error = "provider handshake failed"
    elif failure == "prepare":
        transport.prepare_capabilities = AsyncMock(  # type: ignore[method-assign]
            side_effect=StructuredSourceUnavailable("provider handshake failed")
        )
    else:
        manager.hard_failed.return_value = True
    caps = await runtime.capabilities_for(
        lambda: manager, lambda _: True, lambda _: None, session, manager
    )
    assert caps.structured
    assert caps.unavailable_reason == "provider handshake failed"
    bindings = MagicMock()
    bindings.capabilities_for = AsyncMock(
        side_effect=AssertionError("history must not start provider")
    )
    page = await observation.stream_events_for(session, manager, -1, 100, bindings)
    assert page.events == [saved]
    exhausted = await observation.stream_events_for(
        session, manager, saved.stream_sequence, 100, bindings
    )
    assert exhausted.events == []
    assert exhausted.next_sequence == saved.stream_sequence
    bindings.capabilities_for.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("native,with_history", [(True, False), (False, True), (False, False)])
async def test_failed_capabilities_distinguish_history_from_live_readiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native: bool, with_history: bool
) -> None:
    from claude_hub.api.routes.agent_stream import observation, runtime
    from claude_hub.services.agent_stream import StructuredSourceUnavailable

    _isolate_state_root(monkeypatch, tmp_path)
    session = _native_session().model_copy(
        update={"session_kind": SessionKind.CHAT if native else SessionKind.TERMINAL}
    )
    store = AgentStreamStore(session.workspace_id, session.id)
    if with_history:
        await store.append(
            AgentStreamEvent(
                session_id=session.id,
                tab_id=session.tab_id or "",
                stream_sequence=-1,
                created_at=datetime.now(timezone.utc),
                agent_type=session.agent_type,
                type=AgentStreamEventType.TEXT_DELTA,
                payload={"text": "old reply"},
            )
        )
    manager = MagicMock()
    manager.get_store.return_value = store
    manager.hard_failed.return_value = True
    manager.ensure_started = AsyncMock(side_effect=StructuredSourceUnavailable("handshake failed"))
    caps = await runtime.capabilities_for(
        lambda: manager, lambda _: native, lambda _: None, session, manager
    )
    assert caps.structured is (native or with_history)
    assert caps.unavailable_reason
    bindings = MagicMock()
    bindings.capabilities_for = AsyncMock(return_value=caps)
    page = await observation.stream_events_for(session, manager, -1, 100, bindings)
    assert len(page.events) == int(with_history)


@pytest.mark.asyncio
async def test_codex_slow_background_discovery_waits_foreground_budget_only_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_hub.services.agent_stream import native as native_mod
    from claude_hub.services.agent_stream.providers import codex as codex_mod

    _isolate_state_root(monkeypatch, tmp_path)
    codex_home = tmp_path / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "models_cache.json").write_text(
        json.dumps(
            {"models": [{"slug": "gpt-5.4", "display_name": "GPT 5.4", "visibility": "list"}]}
        ),
        encoding="utf-8",
    )
    codex_mod._DISCOVERED_CATALOG_CACHE.clear()
    monkeypatch.setattr(codex_mod, "_FOREGROUND_MODEL_DISCOVERY_BUDGET_S", 0.06)

    session = _native_session().model_copy(
        update={
            "agent_type": AgentType.CODEX,
            "env": {"CODEX_HOME": str(codex_home)},
        }
    )
    transport = native_mod.CodexNativeSession(session)
    release_discovery = asyncio.Event()

    async def fake_start() -> None:
        transport._started = True

    async def slow_send(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "collaborationMode/list":
            return {"data": []}
        if method == "model/list":
            await release_discovery.wait()
            return {
                "data": [
                    {
                        "model": "gpt-5.5-live",
                        "displayName": "GPT 5.5 Live",
                        "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
                        "defaultReasoningEffort": "high",
                    }
                ]
            }
        return {}

    monkeypatch.setattr(transport, "start", fake_start)
    monkeypatch.setattr(transport, "_send_request", slow_send)
    monkeypatch.setattr(transport, "_uses_live_catalog_cache", lambda: True)

    try:
        t0 = time.perf_counter()
        await transport.prepare_capabilities()
        first_ms = (time.perf_counter() - t0) * 1000
        assert first_ms >= 50.0
        assert any(opt.id == "gpt-5.4" for opt in transport._available_models)

        t1 = time.perf_counter()
        await transport.prepare_capabilities()
        second_ms = (time.perf_counter() - t1) * 1000
        assert second_ms < 25.0

        release_discovery.set()
        if transport._model_discovery_task is not None:
            await transport._model_discovery_task
        await transport.prepare_capabilities()
        assert any(opt.id == "gpt-5.5-live" for opt in transport._available_models)
    finally:
        release_discovery.set()
        await transport.stop()


def test_codex_model_options_reuses_parsed_catalog_until_bytes_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_hub.services.agent_stream import native as native_mod

    codex_home = tmp_path / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    cache_file = codex_home / "models_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-5.4-a",
                        "display_name": "GPT 5.4 A",
                        "visibility": "list",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    native_mod._CODEX_CACHE_PARSED.clear()
    loads_count = 0
    real_loads = json.loads

    def counting_loads(raw: str | bytes, *args: Any, **kwargs: Any) -> Any:
        nonlocal loads_count
        loads_count += 1
        return real_loads(raw, *args, **kwargs)

    monkeypatch.setattr(native_mod.json, "loads", counting_loads)
    env = {"CODEX_HOME": str(codex_home)}
    first = native_mod._codex_model_options(env)
    second = native_mod._codex_model_options(env)
    assert loads_count == 1
    assert [m.id for m in first] == [m.id for m in second]
    assert first is not second

    cache_file.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-5.4-b",
                        "display_name": "GPT 5.4 B",
                        "visibility": "list",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    third = native_mod._codex_model_options(env)
    assert loads_count == 2
    assert any(m.id == "gpt-5.4-b" for m in third)


@pytest.mark.asyncio
async def test_hard_failed_native_tailer_recovers_on_wait_and_send_without_409_deadlock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When a native SessionTailer enters hard_failed after an initial
    transport.start() failure (such as Cursor ACP session_services_initialization
    -32603), subsequent subscribe (/wait) or send_message calls must retry
    transport startup via poll_once() and clear hard_failed once the transport
    starts, rather than permanently raising StructuredSourceUnavailable (409)."""
    from claude_hub.services.agent_stream import StructuredSourceUnavailable

    _isolate_state_root(monkeypatch, tmp_path)
    session = _native_session(AgentType.CURSOR).model_copy(
        update={"session_kind": SessionKind.CHAT, "cursor_transport": "native"}
    )
    transport = _FakeNativeTransport(eof_is_fatal=True)
    transport._started = False
    transport.session = session
    should_fail_start = True
    orig_start = transport.start

    async def flaky_start() -> None:
        if should_fail_start:
            raise RuntimeError(
                "Cursor ACP session/load: session_services_initialization (RPC code -32603)"
            )
        await orig_start()

    monkeypatch.setattr(transport, "start", flaky_start)
    monkeypatch.setattr(
        "claude_hub.services.agent_stream.tailer.create_native_session",
        lambda *_args, **_kwargs: _as_provider_session(transport),
    )

    manager = TailerManager(lambda _sid: session)
    tailer = await manager.ensure_started(session)
    assert tailer._task is not None
    await asyncio.wait_for(tailer._task, timeout=1.0)
    assert tailer.hard_failed is True
    assert "session_services_initialization" in (tailer.last_error or "")

    # While transport.start() still fails, subscribe raises StructuredSourceUnavailable.
    with pytest.raises(StructuredSourceUnavailable, match="session_services_initialization"):
        await manager.subscribe(session)

    # Once the underlying transport recovers, subscribe (/stream/wait) and
    # send_message (/stream/send) automatically recover without manual /retry.
    should_fail_start = False
    queue = await manager.subscribe(session)
    try:
        assert tailer.hard_failed is False
        assert tailer.last_error is None
        assert tailer.is_running() is True
        await manager.send_message(session, "ping after recovery", [], client_turn_id="turn-rec-1")
        started = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert started.type == AgentStreamEventType.TURN_STARTED
        assert started.turn_id == "turn-rec-1"

        # If a running native tailer hits EOF while transport._started is still
        # True and sets _hard_failed=True, direct tailer.send_message must call
        # transport.restart_for_recovery() before clearing _hard_failed.
        await tailer.stop()
        transport._started = True
        tailer._hard_failed = True
        restart_spy = AsyncMock(side_effect=orig_start)
        monkeypatch.setattr(transport, "restart_for_recovery", restart_spy, raising=False)
        await tailer.send_message("ping after eof hard fail", [], client_turn_id="turn-rec-2")
        restart_spy.assert_awaited_once()
        assert tailer.hard_failed is False
    finally:
        manager.unsubscribe(session.id, queue)
        await manager.stop_all()


@pytest.mark.asyncio
async def test_watchdog_main_generation_activity_preserves_subagent_retry_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main-agent generation activity must only pop 'main' from
    _provider_retry_until, preserving concurrent sub-agent KeepAlive retry
    windows."""
    from claude_hub.services.agent_stream.maso_events import MasoEventAdapter

    _isolate_state_root(monkeypatch, tmp_path)
    session = _native_session(AgentType.MASO)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=MasoEventAdapter(),
        session_getter=lambda: session,
        native_transport=_as_provider_session(_FakeNativeTransport()),
    )
    tailer._active_turn_id = "turn-retry-preserve"
    now = time.monotonic()

    # Sub-agent and main agent both enter KeepAlive retry backoff.
    tailer._note_raw_provider_wait(
        {
            "type": "status_record",
            "root_agent_id": "root-1",
            "data": {
                "agent_id": "subagent-team-1",
                "key": "keep_alive",
                "state": "retrying",
                "active": True,
                "retry_in_seconds": 320.0,
            },
        }
    )
    tailer._note_raw_provider_wait(
        {
            "type": "status_record",
            "root_agent_id": "root-1",
            "data": {
                "agent_id": "root-1",
                "key": "keep_alive",
                "state": "retrying",
                "active": True,
                "retry_in_seconds": 40.0,
            },
        }
    )
    assert "subagent-team-1" in tailer._provider_retry_until
    assert "main" in tailer._provider_retry_until

    # Main agent resumes generation and emits a text delta.
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=1,
        turn_id="turn-retry-preserve",
    )
    tailer._record_watchdog_activity(
        ctx.event(AgentStreamEventType.TEXT_DELTA, {"text": "root progress"})
    )
    assert "main" not in tailer._provider_retry_until
    assert "subagent-team-1" in tailer._provider_retry_until
    assert tailer._provider_retry_until["subagent-team-1"] > now + 300.0
    assert tailer._waiting_for_external_activity() is True
