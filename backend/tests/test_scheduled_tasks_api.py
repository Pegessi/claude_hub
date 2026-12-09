"""HTTP contract tests for native Chat scheduled tasks."""

from __future__ import annotations

from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient

from claude_hub.api import scheduled_tasks as scheduled_api
from claude_hub.auth.dependencies import get_current_user
from claude_hub.main import app
from claude_hub.models import (
    AgentType,
    ScheduledTask,
    ScheduledTaskCreate,
    ScheduledTaskKind,
    ScheduledTaskRun,
    ScheduledTaskRunStatus,
    User,
)


@pytest.fixture()
async def client(monkeypatch: pytest.MonkeyPatch):
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="local", name="Local", email="local@example.test"
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as value:
        yield value
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_chat_schedule_create_run_and_list_runs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now()
    task = ScheduledTask(
        id="schedule-1",
        name="Daily summary",
        kind=ScheduledTaskKind.CHAT_TURN,
        interval_seconds=3600,
        tab_id="chat-1",
        agent_type=AgentType.TRAEX,
        message="Summarize the latest work",
        created_at=now,
        updated_at=now,
    )
    run = ScheduledTaskRun(
        id="run-1",
        scheduled_task_id=task.id,
        tab_id="chat-1",
        client_turn_id="scheduled-run-1",
        message=task.message or "",
        status=ScheduledTaskRunStatus.WAITING,
        scheduled_for=now,
        queued_at=now,
        waiting_reason="waiting for the current Chat response",
    )
    created_bodies: list[ScheduledTaskCreate] = []

    def create(body: ScheduledTaskCreate) -> ScheduledTask:
        created_bodies.append(body)
        return task

    async def run_now(task_id: str) -> ScheduledTask:
        assert task_id == task.id
        task.last_run_id = run.id
        task.last_run_at = now
        task.last_status = run.status.value
        task.last_error = run.waiting_reason
        return task

    monkeypatch.setattr(scheduled_api.workspace_manager, "create_scheduled_task", create)
    monkeypatch.setattr(scheduled_api.workspace_manager, "run_scheduled_task", run_now)
    monkeypatch.setattr(
        scheduled_api.workspace_manager,
        "list_scheduled_task_runs",
        lambda task_id: [run] if task_id == task.id else (_ for _ in ()).throw(KeyError(task_id)),
    )

    created = await client.post(
        "/api/scheduled-tasks",
        json={
            "name": task.name,
            "kind": "chat_turn",
            "interval_seconds": 3600,
            "tab_id": "chat-1",
            "message": task.message,
        },
    )
    assert created.status_code == 201
    assert created.json()["kind"] == "chat_turn"
    assert created_bodies[0].tab_id == "chat-1"

    fired = await client.post(f"/api/scheduled-tasks/{task.id}/run")
    assert fired.status_code == 200
    assert fired.json()["last_run_id"] == run.id
    assert fired.json()["last_status"] == "waiting"

    runs = await client.get(f"/api/scheduled-tasks/{task.id}/runs")
    assert runs.status_code == 200
    assert runs.json()[0]["waiting_reason"] == run.waiting_reason

    missing = await client.get("/api/scheduled-tasks/missing/runs")
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_chat_schedule_run_returns_500_for_immediate_dispatch_failure(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail_run(_task_id: str) -> ScheduledTask:
        raise RuntimeError("provider transport failed")

    monkeypatch.setattr(scheduled_api.workspace_manager, "run_scheduled_task", fail_run)

    response = await client.post("/api/scheduled-tasks/schedule-1/run")

    assert response.status_code == 500
    assert response.json()["detail"] == "provider transport failed"


@pytest.mark.asyncio
async def test_schedule_api_accepts_timezone_aware_iso_run_at_without_500(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from datetime import timedelta, timezone
    from importlib import import_module
    from types import SimpleNamespace

    from claude_hub.models import SessionKind
    from claude_hub.services.ttyd_manager import ttyd_manager
    from claude_hub.services.workspace_manager import WorkspaceManager

    wm_pkg = import_module("claude_hub.services.workspace_manager")
    root = tmp_path / "ws_api_tz"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(wm_pkg, "STATE_ROOT", root)
    monkeypatch.setattr(wm_pkg, "INDEX_FILE", root / "index.json")
    monkeypatch.setattr(wm_pkg, "SCHEDULED_TASKS_FILE", root / "scheduled_tasks.json")
    monkeypatch.setattr(wm_pkg._persistence, "INDEX_FILE", root / "index.json")
    monkeypatch.setattr(wm_pkg._state, "INDEX_FILE", root / "index.json")
    monkeypatch.setattr(wm_pkg._scheduling, "SCHEDULED_TASKS_FILE", root / "scheduled_tasks.json")

    isolated_wm = WorkspaceManager()
    monkeypatch.setattr(scheduled_api, "workspace_manager", isolated_wm)
    monkeypatch.setattr(
        ttyd_manager,
        "get_tab",
        lambda tid: (
            SimpleNamespace(
                id="chat-tz-1",
                agent_type=AgentType.MASO,
                session_kind=SessionKind.CHAT,
                workspace_role=None,
                archived=False,
            )
            if tid == "chat-tz-1"
            else None
        ),
    )

    tz_plus8 = timezone(timedelta(hours=8))
    iso_plus8 = (datetime.now(tz_plus8) + timedelta(minutes=5)).replace(microsecond=0).isoformat()
    assert "+08:00" in iso_plus8

    created = await client.post(
        "/api/scheduled-tasks",
        json={
            "name": "followup-5m",
            "kind": "chat_turn",
            "run_at": iso_plus8,
            "tab_id": "chat-tz-1",
            "message": "Check background run",
        },
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["id"]
    assert created.json()["next_run_at"] is not None

    iso_utc_z = (
        (datetime.now(timezone.utc) + timedelta(minutes=15))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    patched = await client.patch(
        f"/api/scheduled-tasks/{task_id}",
        json={"run_at": iso_utc_z},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["next_run_at"] is not None
