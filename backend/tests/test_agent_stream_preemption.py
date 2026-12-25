"""Best-effort turn preemption must never abort provider-native children."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from claude_hub.api.routes.agent_stream import dispatch as dispatch_api
from claude_hub.services import dot


class _Manager:
    """Minimal TailerManager stand-in for the preemption helpers."""

    def __init__(self, *, children: bool, active: str | None) -> None:
        self.children = children
        self.active = active
        self.cancelled: list[str] = []

    async def active_turn_id(self, session: Any) -> str | None:
        return self.active

    async def native_children_running(self, session: Any) -> bool:
        return self.children

    async def cancel_turn(self, session: Any, *, expected_turn_id: str) -> bool:
        self.cancelled.append(expected_turn_id)
        return True


class _DotService:
    def __init__(self) -> None:
        self.dropped = 0
        self.yielded = 0

    def is_dot_tab(self, tab_id: str) -> bool:
        return True

    def is_system_turn(self, turn_id: str) -> bool:
        return turn_id.startswith("[Dot wake]") or turn_id.startswith("scheduled-")

    def drop_queued_system_runs(self) -> None:
        self.dropped += 1

    def yield_turn(self) -> None:
        self.yielded += 1


@pytest.mark.asyncio
async def test_dot_yield_and_background_preempt_skip_a_tree_with_native_children(monkeypatch):
    """A scheduled next-turn takeover leaves live children; a user message must not kill them.

    ``cancel_active_turn`` aborts the whole provider tree, children included, so
    the user-first preemption paths have to step back when the active turn only
    waits on native children.
    """
    service = _DotService()
    monkeypatch.setattr(dot, "get_dot_service", lambda: service)
    session = SimpleNamespace(id="tab-session")
    manager = _Manager(children=True, active="scheduled-run-1")

    await dispatch_api.yield_dot_turn("tab", session, manager)
    await dispatch_api.preempt_background_turn("tab", session, manager)

    assert manager.cancelled == []
    assert service.dropped == 0
    assert service.yielded == 0
    assert manager.active == "scheduled-run-1"


@pytest.mark.asyncio
async def test_preemption_still_yields_an_ordinary_background_turn(monkeypatch):
    """The guard is narrow: a background turn without native children still gives way."""
    service = _DotService()
    monkeypatch.setattr(dot, "get_dot_service", lambda: service)
    session = SimpleNamespace(id="tab-session")
    manager = _Manager(children=False, active="[Dot wake] 09:00")

    await dispatch_api.yield_dot_turn("tab", session, manager)
    assert manager.cancelled == ["[Dot wake] 09:00"]
    assert service.dropped == 1
    assert service.yielded == 1

    manager.active = "scheduled-run-2"
    await dispatch_api.preempt_background_turn("tab", session, manager)
    assert manager.cancelled == ["[Dot wake] 09:00", "scheduled-run-2"]


@pytest.mark.asyncio
async def test_preemption_is_conservative_when_the_probe_fails(caplog):
    """An unreadable probe keeps the turn and says so instead of risking the children."""

    class _Broken(_Manager):
        async def native_children_running(self, session: Any) -> bool:
            raise RuntimeError("tailer gone")

    caplog.set_level(logging.ERROR)
    manager = _Broken(children=False, active="scheduled-run-4")
    await dispatch_api.preempt_background_turn("tab", SimpleNamespace(id="s"), manager)
    assert manager.cancelled == []
    assert any("Native children probe failed" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_preemption_keeps_working_when_the_manager_cannot_report_children():
    """Providers without the probe (older stand-ins) keep the previous behaviour."""

    class _Plain:
        def __init__(self) -> None:
            self.cancelled: list[str] = []

        async def active_turn_id(self, session: Any) -> str | None:
            return "scheduled-run-3"

        async def cancel_turn(self, session: Any, *, expected_turn_id: str) -> bool:
            self.cancelled.append(expected_turn_id)
            return True

    manager = _Plain()
    await dispatch_api.preempt_background_turn("tab", SimpleNamespace(id="s"), manager)
    assert manager.cancelled == ["scheduled-run-3"]


@pytest.mark.asyncio
async def test_tab_chat_gate_treats_background_turn_with_native_children_as_busy(monkeypatch):
    """Feishu's queue gate must wait behind a background turn that still runs native children."""
    from claude_hub.api import agent_stream as stream_api
    from claude_hub.api.routes.feishu_bot import chat_gate

    session = SimpleNamespace(id="tab-session")

    class _GateManager(_Manager):
        def get_tailer(self, _sid: str) -> Any:
            return SimpleNamespace(has_pending_question=lambda: False)

    manager = _GateManager(children=True, active="scheduled-run-1")
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda _tid: session)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(dispatch_api, "_is_background_turn", lambda *args: (True, False))

    # Background turn + native children -> busy (True, None), NOT idle.
    assert await chat_gate.tab_chat_gate("tab") == (True, None)

    # Plain background turn without native children -> idle (False, None), preemptable.
    manager.children = False
    assert await chat_gate.tab_chat_gate("tab") == (False, None)

    # Probe failure stays conservative -> busy (True, None).
    class _BrokenGateManager(_GateManager):
        async def native_children_running(self, _session: Any) -> bool:
            raise RuntimeError("probe boom")

    monkeypatch.setattr(
        stream_api,
        "_get_tab_tailer_manager",
        lambda: _BrokenGateManager(children=False, active="scheduled-run-1"),
    )
    assert await chat_gate.tab_chat_gate("tab") == (True, None)


@pytest.mark.asyncio
async def test_tailer_manager_idle_root_and_native_children_guards():
    """TailerManager probes must guard session currency and open approvals/questions."""
    from datetime import datetime, timezone

    from claude_hub.models import (
        AgentType,
        ManagedSession,
        ManagedSessionStatus,
        SessionKind,
        WorkspaceSessionRole,
    )
    from claude_hub.services.agent_stream.tailer import TailerManager

    now = datetime.now(timezone.utc)
    live_session = ManagedSession(
        id="terminal-tab-t1",
        workspace_id="ws-1",
        tab_id="t1",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.MASO,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="Test",
        workspace_path="/tmp",
        tmux_session="inert",
        created_at=now,
        updated_at=now,
        env={},
    )
    stale_session = live_session.model_copy(update={"workspace_id": "ws-old"})
    current_owner: dict[str, ManagedSession | None] = {"session": live_session}
    manager = TailerManager(
        session_getter=lambda sid: current_owner["session"] if sid == live_session.id else None
    )

    transport = SimpleNamespace(
        idle_root_waiting_on_subagents=True,
        native_children_running=True,
    )
    question_open = {"value": False}
    tailer = SimpleNamespace(
        _native_transport=transport,
        _blocking_approval_call_ids=set(),
        has_pending_question=lambda: question_open["value"],
        matches_session=lambda s: True,
    )
    manager._tailers[live_session.id] = tailer  # type: ignore[assignment]

    # Healthy current session with no blocking approval or pending question.
    assert await manager.idle_root_waiting_on_subagents(live_session) is True
    assert await manager.native_children_running(live_session) is True

    # Stale session handle is rejected by session_is_current on both probes.
    assert await manager.idle_root_waiting_on_subagents(stale_session) is False
    assert await manager.native_children_running(stale_session) is False

    # Blocking approval card closes idle_root_waiting_on_subagents while keeping
    # native_children_running True (nothing may cancel the tree!).
    tailer._blocking_approval_call_ids.add("call-1")
    assert await manager.idle_root_waiting_on_subagents(live_session) is False
    assert await manager.native_children_running(live_session) is True
    tailer._blocking_approval_call_ids.clear()

    # Pending provider question also closes idle_root_waiting_on_subagents while
    # keeping native_children_running True.
    question_open["value"] = True
    assert await manager.idle_root_waiting_on_subagents(live_session) is False
    assert await manager.native_children_running(live_session) is True
    question_open["value"] = False
    assert await manager.idle_root_waiting_on_subagents(live_session) is True
