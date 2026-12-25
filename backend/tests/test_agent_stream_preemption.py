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
