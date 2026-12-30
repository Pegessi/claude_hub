"""Parent-Chat child-work linkage: one path from `task run` to the dock and the wake.

A Chat that fans work out dispatches Tasks; the Hub must record which Chat
dispatched them, render their live phase in that Chat's unified child-work
surface, and wake that Chat when they converge. These tests pin the three links
of that single chain: CLI provenance, the unified query payload, and the live
revision stream.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, cast

import click
import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubClient
from claude_hub.cli.main import cli
from claude_hub.main import app
from claude_hub.models import (
    AgentType,
    SessionKind,
    WorkspaceCreate,
    WorkspaceTask,
    WorkspaceTaskStatus,
)
from claude_hub.models.schemas import TaskSourceReference
from claude_hub.services import child_work_events, ttyd_manager, workspace_manager


def _isolate_hub_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import importlib

    ws_mod = importlib.import_module("claude_hub.services.workspace_manager")
    ws_const = importlib.import_module("claude_hub.services.workspace_manager._constants")
    ws_persist = importlib.import_module("claude_hub.services.workspace_manager._persistence")
    home = tmp_path / "hub_home"
    state_root = home / "workspaces"
    home.mkdir(parents=True, exist_ok=True)
    state_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setenv("CLAUDE_HUB_SAFE_PREVIEW", "1")
    monkeypatch.setattr(ws_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr(ws_const, "STATE_ROOT", state_root)
    monkeypatch.setattr(ws_const, "INDEX_FILE", state_root / "index.json")
    monkeypatch.setattr(ws_persist, "INDEX_FILE", state_root / "index.json")
    workspace_manager.workspaces.clear()
    workspace_manager.tasks.clear()
    workspace_manager.sessions.clear()
    workspace_manager.reports.clear()
    ttyd_manager.processes.clear()
    ttyd_manager._tab_order.clear()
    child_work_events.reset_for_test()
    return home


@pytest.fixture(autouse=True)
def _cleanup_isolated_hub_runtime() -> Iterator[None]:
    """Ensure mock tabs/sessions inserted by this module never leak into subsequent modules."""
    yield
    workspace_manager.workspaces.clear()
    workspace_manager.tasks.clear()
    workspace_manager.sessions.clear()
    workspace_manager.reports.clear()
    ttyd_manager.processes.clear()
    ttyd_manager._tab_order.clear()
    child_work_events.reset_for_test()


def _add_chat_tab(tab_id: str, cwd: Path, now: datetime) -> Any:
    from claude_hub.services.ttyd_manager import TTYDProcess

    proc = TTYDProcess(
        tab_id=tab_id,
        name=f"Chat {tab_id}",
        port=19000 + len(ttyd_manager.processes),
        cwd=str(cwd),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        managed_session_id=None,
    )
    proc.created_at = now
    proc.archived = False
    ttyd_manager.processes[tab_id] = proc
    ttyd_manager._tab_order.append(tab_id)
    return proc


def patch_get_client(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> List[Any]:
    captured: List[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return handler(request)

    def fake_get_client(ctx: click.Context) -> HubClient:
        return HubClient(base_url="http://testserver", transport=httpx.MockTransport(recording))

    monkeypatch.setattr(cli_main, "get_client", fake_get_client)
    return captured


def _created_body(captured: List[Any]) -> Dict[str, Any]:
    for request in captured:
        if request.method == "POST" and request.url.path.endswith("/tasks"):
            return cast(Dict[str, Any], json.loads(request.content))
    raise AssertionError(f"no task create request captured: {[str(r.url) for r in captured]}")


def _started_body(captured: List[Any]) -> Dict[str, Any]:
    for request in captured:
        if request.method == "POST" and request.url.path.endswith("/start"):
            return cast(Dict[str, Any], json.loads(request.content))
    raise AssertionError(f"no task start request captured: {[str(r.url) for r in captured]}")


# ---------------------------------------------------------------------------
# CLI provenance: every dispatch surface records the calling Chat the same way
# ---------------------------------------------------------------------------


def test_task_create_records_calling_chat_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = patch_get_client(
        monkeypatch, lambda request: httpx.Response(200, json={"id": "t-1"})
    )
    result = CliRunner().invoke(
        cli,
        ["task", "create", "ws-1", "--title", "Child", "--prompt", "do the thing"],
        env={"CLAUDE_HUB_TAB_ID": "chat-parent"},
    )
    assert result.exit_code == 0, result.output
    assert _created_body(captured)["source"] == {"kind": "chat", "tab_id": "chat-parent"}


def test_task_run_records_calling_chat_for_create_and_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            return httpx.Response(200, json={"session_id": "s-1", "status": "queued"})
        return httpx.Response(200, json={"id": "t-1"})

    captured = patch_get_client(monkeypatch, handler)
    result = CliRunner().invoke(
        cli,
        ["task", "run", "ws-1", "--title", "Child", "--prompt", "do the thing"],
        env={"CLAUDE_HUB_TAB_ID": "chat-parent"},
    )
    assert result.exit_code == 0, result.output
    assert _created_body(captured)["source"] == {"kind": "chat", "tab_id": "chat-parent"}
    # `task start` is the second dispatch surface: an already-created Task may
    # gain its parent Chat only here.
    assert _started_body(captured)["source"] == {"kind": "chat", "tab_id": "chat-parent"}


def test_task_create_without_parent_link_records_no_source(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = patch_get_client(
        monkeypatch, lambda request: httpx.Response(200, json={"id": "t-1"})
    )
    result = CliRunner().invoke(
        cli,
        [
            "task",
            "create",
            "ws-1",
            "--title",
            "Unlinked",
            "--prompt",
            "run alone",
            "--parent-tab-id",
            "",
        ],
        env={"CLAUDE_HUB_TAB_ID": "chat-parent"},
    )
    assert result.exit_code == 0, result.output
    assert "source" not in _created_body(captured)


def test_explicit_parent_tab_wins_over_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = patch_get_client(
        monkeypatch, lambda request: httpx.Response(200, json={"id": "t-1"})
    )
    result = CliRunner().invoke(
        cli,
        [
            "task",
            "create",
            "ws-1",
            "--title",
            "Child",
            "--prompt",
            "do the thing",
            "--parent-tab-id",
            "chat-explicit",
        ],
        env={"CLAUDE_HUB_TAB_ID": "chat-env"},
    )
    assert result.exit_code == 0, result.output
    assert _created_body(captured)["source"] == {"kind": "chat", "tab_id": "chat-explicit"}


def test_payload_source_is_not_overwritten_by_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = patch_get_client(
        monkeypatch, lambda request: httpx.Response(200, json={"id": "t-1"})
    )
    result = CliRunner().invoke(
        cli,
        [
            "task",
            "create",
            "ws-1",
            "--title",
            "Child",
            "--prompt",
            "do the thing",
            "--payload-json",
            json.dumps({"source": {"kind": "human"}}),
        ],
        env={"CLAUDE_HUB_TAB_ID": "chat-parent"},
    )
    assert result.exit_code == 0, result.output
    assert _created_body(captured)["source"] == {"kind": "human"}


def test_task_start_records_calling_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = patch_get_client(
        monkeypatch, lambda request: httpx.Response(200, json={"id": "t-1", "status": "queued"})
    )
    result = CliRunner().invoke(
        cli,
        ["task", "start", "t-1"],
        env={"CLAUDE_HUB_TAB_ID": "chat-parent"},
    )
    assert result.exit_code == 0, result.output
    assert _started_body(captured)["source"] == {"kind": "chat", "tab_id": "chat-parent"}


# ---------------------------------------------------------------------------
# Start-time adoption: first writer wins, never rewritten later
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_adopts_parent_chat_only_when_task_has_no_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    now = workspace_manager._runtime_now()
    task = WorkspaceTask(
        id="task-adopt",
        workspace_id=ws.id,
        title="Child",
        prompt="p",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.TODO,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[task.id] = task

    adopted = await workspace_manager._adopt_task_source(
        task.id, TaskSourceReference(kind="chat", tab_id="chat-first")
    )
    assert adopted.source is not None and adopted.source.tab_id == "chat-first"

    second = await workspace_manager._adopt_task_source(
        task.id, TaskSourceReference(kind="chat", tab_id="chat-second")
    )
    assert second.source is not None and second.source.tab_id == "chat-first"
    stored = workspace_manager.tasks[task.id].source
    assert stored is not None and stored.tab_id == "chat-first"


@pytest.mark.asyncio
async def test_start_entry_adopts_source_for_an_already_queued_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`task start` on a queued Task is the retroactive-link path and must adopt."""
    from claude_hub.models.schemas import StartTaskRequest

    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    now = workspace_manager._runtime_now()
    task = WorkspaceTask(
        id="task-queued",
        workspace_id=ws.id,
        title="Queued child",
        prompt="p",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.QUEUED,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[task.id] = task

    started = await workspace_manager._start_task_workspace(
        task.id, StartTaskRequest(source=TaskSourceReference(kind="chat", tab_id="chat-parent"))
    )
    assert started.status == WorkspaceTaskStatus.QUEUED
    stored = workspace_manager.tasks[task.id].source
    assert stored is not None and stored.tab_id == "chat-parent"


@pytest.mark.asyncio
async def test_rejected_start_does_not_stamp_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused start must not leave a row in the Chat's child-work dock."""
    from claude_hub.models.schemas import StartTaskRequest

    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    now = workspace_manager._runtime_now()
    task = WorkspaceTask(
        id="task-done",
        workspace_id=ws.id,
        title="Finished child",
        prompt="p",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.DONE,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[task.id] = task

    with pytest.raises(RuntimeError, match="Done tasks cannot be started"):
        await workspace_manager._start_task_workspace(
            task.id,
            StartTaskRequest(source=TaskSourceReference(kind="chat", tab_id="chat-parent")),
        )
    assert workspace_manager.tasks[task.id].source is None


# ---------------------------------------------------------------------------
# Unified child-work query: the live phase rides in the same row as the session
# ---------------------------------------------------------------------------


def test_background_tasks_expose_live_phase_for_dispatched_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    now = workspace_manager._runtime_now()
    _add_chat_tab("chat-parent", repo, now)
    task = WorkspaceTask(
        id="task-child",
        workspace_id=ws.id,
        title="Child task",
        prompt="p",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        source=TaskSourceReference(kind="chat", tab_id="chat-parent"),
        review_requested_at=now,
        created_at=now - timedelta(minutes=5),
        updated_at=now,
    )
    workspace_manager.tasks[task.id] = task
    unrelated = WorkspaceTask(
        id="task-unlinked",
        workspace_id=ws.id,
        title="Unlinked",
        prompt="p",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.WORKING,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[unrelated.id] = unrelated
    workspace_manager._save_state()

    client = TestClient(app)
    rows = client.get("/api/tabs/chat-parent/background-tasks").json()
    assert [row["id"] for row in rows] == ["task-child"]
    row = rows[0]
    assert row["phase"] == "reviewing"
    assert row["phase_reason"] == "ai_review_in_progress"
    assert row["lifecycle_attention"] is False
    assert row["pending_approval"] is False
    assert row["task_mode"] == "reviewed"

    missing = client.get("/api/tabs/chat-missing/background-tasks")
    assert missing.status_code == 404


def test_background_tasks_still_empty_without_a_recorded_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exact repro: `task run` used to leave `source` unset, so the dock was empty."""
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    now = workspace_manager._runtime_now()
    _add_chat_tab("chat-parent", repo, now)
    task = WorkspaceTask(
        id="task-no-source",
        workspace_id=ws.id,
        title="No provenance",
        prompt="p",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.WORKING,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[task.id] = task

    assert TestClient(app).get("/api/tabs/chat-parent/background-tasks").json() == []


# ---------------------------------------------------------------------------
# Live revision stream: one revision per real child-work transition
# ---------------------------------------------------------------------------


def _child_task(task_id: str, *, status: WorkspaceTaskStatus, now: datetime) -> WorkspaceTask:
    return WorkspaceTask(
        id=task_id,
        workspace_id="ws-1",
        title=task_id,
        prompt="p",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=status,
        source=TaskSourceReference(kind="chat", tab_id="chat-parent"),
        created_at=now,
        updated_at=now,
    )


def test_child_work_revisions_bump_once_per_real_transition() -> None:
    now = datetime(2026, 1, 1)
    child_work_events.reset_for_test()
    task = _child_task("task-1", status=WorkspaceTaskStatus.QUEUED, now=now)

    assert child_work_events.record_tasks([task]) == {"chat-parent": 1}
    # Same state again: no announcement, no revision churn for the dock.
    assert child_work_events.record_tasks([task]) == {}

    task = task.model_copy(update={"status": WorkspaceTaskStatus.WORKING, "updated_at": now})
    assert child_work_events.record_tasks([task]) == {"chat-parent": 2}

    # A Chat's own initiator Task is not child work it dispatched.
    initiator = WorkspaceTask(
        id="task-own",
        workspace_id="ws-1",
        title="own",
        prompt="p",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.WORKING,
        execution_control="initiator",  # type: ignore[arg-type]
        created_at=now,
        updated_at=now,
    )
    assert child_work_events.record_tasks([task, initiator]) == {}
    assert child_work_events.revision("chat-parent") == 2


def test_child_work_revision_announces_child_deletion() -> None:
    now = datetime(2026, 1, 1)
    child_work_events.reset_for_test()
    task = _child_task("task-1", status=WorkspaceTaskStatus.DONE, now=now)
    assert child_work_events.record_tasks([task]) == {"chat-parent": 1}
    assert child_work_events.record_tasks([]) == {"chat-parent": 2}


def test_child_work_stream_replays_a_revision_the_client_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    now = workspace_manager._runtime_now()
    _add_chat_tab("chat-parent", repo, now)
    child = WorkspaceTask(
        id="task-child",
        workspace_id=ws.id,
        title="Child",
        prompt="p",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.QUEUED,
        source=TaskSourceReference(kind="chat", tab_id="chat-parent"),
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[child.id] = child
    workspace_manager._save_state()
    assert child_work_events.revision("chat-parent") >= 1

    client = TestClient(app)
    frames = client.get(
        "/api/tabs/chat-parent/child-work/events",
        params={"after_revision": 0, "heartbeat": 0.05, "lifetime": 0.2},
    )
    assert frames.status_code == 200
    assert "text/event-stream" in frames.headers["content-type"]
    body = frames.text
    assert "event: hello" in body
    assert "event: child-work" in body

    # A client already at the current revision gets hello and no replay.
    quiet = client.get(
        "/api/tabs/chat-parent/child-work/events",
        params={
            "after_revision": child_work_events.revision("chat-parent"),
            "heartbeat": 0.05,
            "lifetime": 0.2,
        },
    )
    assert quiet.status_code == 200
    assert "event: hello" in quiet.text
    assert "event: child-work" not in quiet.text

    assert client.get("/api/tabs/chat-missing/child-work/events").status_code == 404


# ---------------------------------------------------------------------------
# Single-workspace writes announce immediately; every concurrent stream wakes
# ---------------------------------------------------------------------------


def test_single_workspace_write_announces_child_work_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`create_task` / `delete_task` write one workspace, so the hook must live there.

    Neither path calls the full-state save, so announcing only there would leave
    the dock stale until the next poll: a Task appearing in or disappearing from
    a Chat's child work is exactly the transition the SSE stream exists for.
    """
    from claude_hub.models.schemas import WorkspaceTaskCreate

    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    _add_chat_tab("chat-parent", repo, workspace_manager._runtime_now())
    child_work_events.reset_for_test()

    created = workspace_manager.create_task(
        ws.id,
        WorkspaceTaskCreate(
            title="Standalone child",
            prompt="p",
            source=TaskSourceReference(kind="chat", tab_id="chat-parent"),
        ),
    )
    assert child_work_events.revision("chat-parent") == 1

    workspace_manager.delete_task(created.id)
    assert child_work_events.revision("chat-parent") == 2
    # The deletion was already announced; nothing left to compare against.
    assert child_work_events.record_tasks([]) == {}


@pytest.mark.asyncio
async def test_child_work_stream_wakes_every_concurrent_waiter() -> None:
    """One browser tab per Chat connection: a bump must reach all of them."""
    now = datetime(2026, 1, 1)
    child_work_events.reset_for_test()
    task = _child_task("task-1", status=WorkspaceTaskStatus.QUEUED, now=now)

    streams = [
        child_work_events.stream("chat-parent", heartbeat=0.05, lifetime=5.0) for _ in range(2)
    ]
    for stream in streams:
        assert (await anext(stream)).startswith("retry:")
        assert "event: hello" in await anext(stream)
    assert len(child_work_events._waiters["chat-parent"]) == 2

    # Resume each stream so it enters its wait; a bump then wakes both.
    pending: List[asyncio.Future[str]] = [
        asyncio.ensure_future(anext(stream)) for stream in streams
    ]
    await asyncio.sleep(0.01)
    assert not pending[0].done() and not pending[1].done()
    assert child_work_events.record_tasks([task]) == {"chat-parent": 1}
    frames = await asyncio.wait_for(asyncio.gather(*pending), timeout=2.0)
    assert all("event: child-work" in frame for frame in frames)

    # Closing one stream drops only its own waiter; the survivor still gets the
    # next real transition.
    await streams[0].aclose()
    assert len(child_work_events._waiters["chat-parent"]) == 1
    changed = task.model_copy(update={"status": WorkspaceTaskStatus.WORKING, "updated_at": now})
    assert child_work_events.record_tasks([changed]) == {"chat-parent": 2}
    frame = await asyncio.wait_for(anext(streams[1]), timeout=2.0)
    assert "event: child-work" in frame

    await streams[1].aclose()
    assert child_work_events._waiters == {}


@pytest.mark.asyncio
async def test_stream_that_stops_after_hello_releases_its_waiter() -> None:
    """A consumer that only reads `hello` must not leave a waiter behind."""
    child_work_events.reset_for_test()
    stream = child_work_events.stream("chat-parent", heartbeat=0.05, lifetime=5.0)
    assert (await anext(stream)).startswith("retry:")
    assert "event: hello" in await anext(stream)
    assert len(child_work_events._waiters["chat-parent"]) == 1

    await stream.aclose()
    assert child_work_events._waiters == {}


def test_bulk_state_save_announces_child_work_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_save_state` writes every workspace but announces once, not per workspace."""
    import importlib

    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    persist = importlib.import_module("claude_hub.services.workspace_manager._persistence")
    calls: List[int] = []
    original = persist.record_child_work_tasks

    def counting(tasks: Any) -> Dict[str, int]:
        calls.append(1)
        return cast(Dict[str, int], original(tasks))

    monkeypatch.setattr(persist, "record_child_work_tasks", counting)
    workspace_manager._save_state()
    assert len(calls) == 1
