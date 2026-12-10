"""Row-scoped workspace-state commits used by the background patrol."""

from __future__ import annotations

import importlib
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from claude_hub.models import (
    AgentRuntimeStatus,
    AgentType,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    Workspace,
    WorkspaceSessionRole,
    WorkspaceTask,
    WorkspaceTaskStatus,
)
from claude_hub.models.task_mailbox import TaskActorRole, TaskEventType
from claude_hub.services.local_storage import (
    document_collection_size,
    read_document,
    storage_location,
)
from claude_hub.services.workspace_manager import WorkspaceManager
from claude_hub.services.workspace_manager.monitoring.slices import (
    SNAPSHOT_REFRESH_SECONDS,
    save_task_rows,
    save_workspace_rows,
)

wm = importlib.import_module("claude_hub.services.workspace_manager")


@pytest.fixture()
def manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> WorkspaceManager:
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setattr(wm, "STATE_ROOT", root)
    monkeypatch.setattr(wm, "INDEX_FILE", root / "index.json")
    monkeypatch.setattr(wm._persistence, "INDEX_FILE", root / "index.json")
    monkeypatch.setattr(wm._state, "INDEX_FILE", root / "index.json")
    created = WorkspaceManager()
    now = datetime(2026, 12, 11, 2, 0, 0)
    created.workspaces["w"] = Workspace(
        id="w",
        name="bench",
        path=str(tmp_path),
        default_branch="main",
        session_prefix="bench",
        created_at=now,
        updated_at=now,
    )
    for index in range(3):
        created.tasks[f"t{index}"] = WorkspaceTask(
            id=f"t{index}",
            workspace_id="w",
            title=f"task {index}",
            prompt="do the thing",
            agent_type=AgentType.CODEX,
            status=WorkspaceTaskStatus.WORKING,
            created_at=now,
            updated_at=now,
        )
        created.sessions[f"s{index}"] = ManagedSession(
            id=f"s{index}",
            workspace_id="w",
            workspace_path=str(tmp_path),
            tab_id=f"tab-{index}",
            tmux_session=f"tmux-{index}",
            title=f"session {index}",
            agent_type=AgentType.CODEX,
            session_kind=SessionKind.TERMINAL,
            role=WorkspaceSessionRole.ORCHESTRATOR,
            status=ManagedSessionStatus.WORKING,
            runtime_status=AgentRuntimeStatus.WORKING,
            created_at=now,
            updated_at=now,
        )
    created._save_workspace_state("w")
    return created


def _digests(manager: WorkspaceManager) -> dict[str, bytes]:
    import sqlite3

    state_file = manager._workspace_state_file("w")
    database, name = storage_location(state_file)
    with sqlite3.connect(database) as db:
        return dict(db.execute("SELECT key,digest FROM document_rows WHERE name=?", (name,)))


def test_row_commit_updates_one_task_and_leaves_the_rest_alone(
    manager: WorkspaceManager,
) -> None:
    before = _digests(manager)
    task = manager.tasks["t1"].model_copy(update={"title": "renamed"})
    manager.tasks["t1"] = task

    assert save_task_rows(manager, "w", ["t1"]) is False

    after = _digests(manager)
    changed = {key for key in before if before[key] != after[key]}
    assert changed == {'["tasks","t1"]'}, changed
    stored = read_document(manager._workspace_state_file("w"))
    assert [item["title"] for item in stored["tasks"]] == ["task 0", "renamed", "task 2"]
    assert stored["sessions"] == [
        session.model_dump(mode="json") for session in manager.sessions.values()
    ]


def test_row_commit_writes_the_uncommitted_mailbox_tail(
    manager: WorkspaceManager,
) -> None:
    event, created = manager.task_mailbox.append_event(
        workspace_id="w",
        task_id="t0",
        actor_role=TaskActorRole.RUNTIME,
        event_type=TaskEventType.LIFECYCLE,
        call_id="lifecycle:t0:1",
        action="lifecycle:changed",
        payload={"phase": "working"},
        persist=False,
        wake=False,
    )
    assert created is True
    stored_before = read_document(manager._workspace_state_file("w"))
    assert stored_before.get("task_events") in (None, [])

    manager.tasks["t0"] = manager.tasks["t0"].model_copy(update={"title": "touched"})
    assert (
        save_workspace_rows(
            manager,
            "w",
            tasks=[manager.tasks["t0"]],
            task_events=manager.task_mailbox._events["w"],
        )
        is False
    )

    stored = read_document(manager._workspace_state_file("w"))
    assert [item["sequence"] for item in stored["task_events"]] == [event.sequence]
    assert stored["tasks"][0]["title"] == "touched"
    assert document_collection_size(manager._workspace_state_file("w"), "task_events") == 1


def test_row_commit_falls_back_when_the_record_was_never_persisted(
    manager: WorkspaceManager,
) -> None:
    now = datetime(2026, 12, 11, 3, 0, 0)
    manager.tasks["t9"] = WorkspaceTask(
        id="t9",
        workspace_id="w",
        title="brand new",
        prompt="do it",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.QUEUED,
        created_at=now,
        updated_at=now,
    )
    assert save_task_rows(manager, "w", ["t9"]) is True
    stored = read_document(manager._workspace_state_file("w"))
    assert [item["id"] for item in stored["tasks"]] == ["t0", "t1", "t2", "t9"]


def test_row_commit_refreshes_the_derived_snapshot_on_its_own_cadence(
    manager: WorkspaceManager,
) -> None:
    task = manager.tasks["t1"].model_copy(update={"title": "renamed again"})
    manager.tasks["t1"] = task
    snapshot = manager.snapshot_path("w")
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text("stale cache", encoding="utf-8")
    assert save_task_rows(manager, "w", ["t1"]) is False
    assert snapshot.read_text(encoding="utf-8") == "stale cache"

    stale = datetime.now().timestamp() - SNAPSHOT_REFRESH_SECONDS - 1
    import os

    os.utime(snapshot, (stale, stale))
    assert save_task_rows(manager, "w", ["t1"]) is True
    assert "stale cache" != snapshot.read_text(encoding="utf-8")


def test_row_commit_ignores_unknown_workspaces(manager: WorkspaceManager) -> None:
    assert save_task_rows(manager, "missing", ["t0"]) is False
    assert save_workspace_rows(manager, "w") is False


def test_empty_patrol_step_never_rewrites_state(manager: WorkspaceManager) -> None:
    snapshot = manager.snapshot_path("w")
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text("stale cache", encoding="utf-8")
    stale = datetime.now().timestamp() - SNAPSHOT_REFRESH_SECONDS - 1
    import os

    os.utime(snapshot, (stale, stale))
    before = _digests(manager)

    assert save_workspace_rows(manager, "w") is False
    assert _digests(manager) == before
    assert snapshot.read_text(encoding="utf-8") == "stale cache"


def test_failed_snapshot_refresh_backs_off_instead_of_repeating(
    manager: WorkspaceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(manager, "_save_workspace_state", lambda wid: calls.append(wid))
    snapshot = manager.snapshot_path("w")
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text("stale cache", encoding="utf-8")
    stale = datetime.now().timestamp() - SNAPSHOT_REFRESH_SECONDS - 1
    import os

    os.utime(snapshot, (stale, stale))

    task = manager.tasks["t1"].model_copy(update={"title": "renamed"})
    manager.tasks["t1"] = task
    assert save_task_rows(manager, "w", ["t1"]) is True
    manager.tasks["t1"] = task.model_copy(update={"title": "renamed twice"})
    assert save_task_rows(manager, "w", ["t1"]) is False
    assert calls == ["w"], calls
