"""Human activity labels and the bounded reply excerpt behind the inbox."""

from __future__ import annotations

import importlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from claude_hub.models import AgentRuntimeStatus, AgentType, SessionKind, TerminalAgentStatus
from claude_hub.services.agent_stream import store as store_module
from claude_hub.services.agent_stream.activity_labels import (
    IDLE_DETAIL,
    WORKING_ACTIVITY,
    tool_activity_label,
)
from claude_hub.services.agent_stream.store import AgentStreamStore, read_reply_excerpt
from claude_hub.services.ttyd_manager import TTYDManager, TTYDProcess

ttyd_manager_module = importlib.import_module("claude_hub.services.ttyd_manager")


def _write_stream(path: Path, events: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")


def _event(
    sequence: int,
    kind: str,
    payload: dict[str, Any],
    *,
    turn_id: Optional[str] = "turn-1",
    created_at: str = "2026-11-09T10:00:00",
) -> dict[str, Any]:
    return {
        "stream_sequence": sequence,
        "session_id": "terminal-tab-tab-1",
        "tab_id": "tab-1",
        "agent_type": "claude",
        "type": kind,
        "turn_id": turn_id,
        "payload": payload,
        "created_at": created_at,
    }


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"name": "Bash", "args": {"command": "pytest -q tests/test_tabs.py"}},
            'Running "pytest -q tests/test_tabs.py"',
        ),
        ({"name": "Read", "args": {"file_path": "src/app.ts"}}, 'Reading "src/app.ts"'),
        ({"name": "Grep", "args": {"pattern": "needs_you"}}, 'Searching "needs_you"'),
        (
            {"name": "WebSearch", "args": {"query": "claude agent view"}},
            'Searching the web for "claude agent view"',
        ),
        ({"name": "Task", "args": {"description": "review the diff"}}, "Delegating"),
        ({"name": "mcp__linear__search", "args": {}}, 'Running "mcp__linear__search"'),
        ({"name": "", "args": {}}, None),
        ({"args": {}}, None),
        (None, None),
        ("not-a-payload", None),
    ],
)
def test_tool_activity_label_is_human_and_never_provider_jargon(
    payload: Any, expected: Optional[str]
) -> None:
    assert tool_activity_label(payload) == expected


def test_tool_activity_label_truncates_long_commands() -> None:
    label = tool_activity_label({"name": "Bash", "args": {"command": "x" * 200}})
    assert label is not None
    assert label.startswith('Running "')
    assert label.endswith('…"')
    assert len(label) < 80


def test_reply_excerpt_reads_only_the_final_answer(tmp_path: Path) -> None:
    stream = tmp_path / "stream.jsonl"
    _write_stream(
        stream,
        [
            _event(0, "turn_started", {"text": "please fix it"}),
            _event(1, "text_delta", {"text": "Let me look at the tests."}),
            _event(2, "tool_call_started", {"tool_call_id": "call-1", "name": "Bash"}),
            _event(3, "tool_call_completed", {"tool_call_id": "call-1"}),
            _event(4, "text_delta", {"text": "All 12 tests"}),
            _event(5, "text_delta", {"text": " pass now."}),
            _event(6, "turn_completed", {"status": "completed"}),
        ],
    )
    excerpt = read_reply_excerpt(stream, max_chars=160, max_scan_bytes=4096)
    assert excerpt is not None
    # Narration before the tool call is dropped: the answer is what the row
    # shows, not the agent's thinking out loud.
    assert excerpt.text == "All 12 tests pass now."
    assert excerpt.written_at is not None
    # The rest of the API speaks aware UTC; a naive stamp here would be read
    # as local time by the browser.
    assert excerpt.written_at.tzinfo is not None
    assert excerpt.written_at.utcoffset() == timedelta(0)
    assert excerpt.size == stream.stat().st_size


def test_reply_excerpt_keeps_the_previous_turn_before_new_output(tmp_path: Path) -> None:
    stream = tmp_path / "stream.jsonl"
    _write_stream(
        stream,
        [
            _event(0, "turn_started", {"text": "one"}),
            _event(1, "text_delta", {"text": "First answer."}),
            _event(2, "turn_completed", {"status": "completed"}),
            # A new turn has been accepted but has written no text yet.
            _event(3, "turn_started", {"text": "two"}, turn_id="turn-2"),
            _event(
                4, "tool_call_started", {"tool_call_id": "call-2", "name": "Bash"}, turn_id="turn-2"
            ),
        ],
    )
    excerpt = read_reply_excerpt(stream, max_chars=160, max_scan_bytes=4096)
    assert excerpt is not None
    assert excerpt.text == "First answer."
    # The text is the previous turn's answer, so it must not claim the newest
    # write's time (the row would read "New reply · just now" for old text).
    assert excerpt.written_at is None


def test_reply_excerpt_scans_a_bounded_tail_of_a_large_stream(tmp_path: Path) -> None:
    filler = [
        _event(index, "text_delta", {"text": "padding " * 10}, turn_id="turn-old")
        for index in range(4000)
    ]
    newest = [
        _event(4001, "turn_started", {}, turn_id="turn-new"),
        _event(4002, "text_delta", {"text": "short final answer"}, turn_id="turn-new"),
    ]
    stream = tmp_path / "stream.jsonl"
    _write_stream(stream, filler + newest)
    assert stream.stat().st_size > 32 * 1024
    excerpt = read_reply_excerpt(stream, max_chars=160, max_scan_bytes=32 * 1024)
    assert excerpt is not None
    assert excerpt.text == "short final answer"


def test_reply_excerpt_is_absent_for_empty_or_missing_streams(tmp_path: Path) -> None:
    assert read_reply_excerpt(tmp_path / "missing.jsonl", 160, 4096) is None
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert read_reply_excerpt(empty, 160, 4096) is None


@pytest.mark.asyncio
async def test_store_reply_excerpt_returns_none_without_a_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-1")
    assert await store.reply_excerpt() is None


def _chat_manager(
    *,
    reply_events: list[dict[str, Any]] | None = None,
    state_root: Path,
    workspace_id: str | None = None,
    managed_session_id: str | None = None,
) -> TTYDManager:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    manager._status_cache = {}
    process = TTYDProcess(
        tab_id="tab-1",
        port=12345,
        name="Native Chat",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        workspace_id=workspace_id,
        managed_session_id=managed_session_id,
    )
    manager.processes = {process.tab_id: process}
    if reply_events is not None:
        # A workspace Chat writes its stream under its managed session, not
        # under the terminal-tab namespace.
        if workspace_id and managed_session_id:
            store = AgentStreamStore(workspace_id, managed_session_id)
        else:
            store = AgentStreamStore("terminal-tabs", f"terminal-tab-{process.tab_id}")
        _write_stream(store.path, reply_events)
    return manager


@pytest.mark.asyncio
async def test_status_payload_carries_what_the_inbox_needs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    started = datetime(2026, 11, 9, 10, 0, 0)
    # A question card blocks an idle turn: the row still needs the user, and
    # the previous answer stays readable (the working case is covered below,
    # where the excerpt read is skipped on purpose).
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(
            status=AgentRuntimeStatus.IDLE,
            detail=IDLE_DETAIL,
            pending_question=True,
            activity="Asking you",
            activity_since=started,
        ),
    )
    manager = _chat_manager(
        state_root=tmp_path,
        reply_events=[
            _event(0, "turn_started", {"text": "go"}),
            _event(1, "text_delta", {"text": "Previously answered."}),
            _event(2, "turn_completed", {"status": "completed"}),
            _event(3, "turn_started", {"text": "again"}, turn_id="turn-2"),
        ],
    )

    status = await manager.get_tab_agent_status("tab-1", use_cache=False)

    assert isinstance(status, TerminalAgentStatus)
    assert status.pending_question is True
    assert status.activity == "Asking you"
    assert status.activity_since == started
    assert status.last_reply_excerpt == "Previously answered."
    # turn-2 has announced itself but written nothing: the excerpt is the
    # previous answer and therefore carries no reply time.
    assert status.last_reply_at is None


@pytest.mark.asyncio
async def test_status_payload_tolerates_producers_without_inbox_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An older snapshot producer (or a bare test double) must keep working."""
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(status=AgentRuntimeStatus.IDLE, detail=IDLE_DETAIL),
    )
    manager = _chat_manager(state_root=tmp_path)

    status = await manager.get_tab_agent_status("tab-1", use_cache=False)

    assert status is not None
    assert status.pending_question is False
    assert status.activity is None
    assert status.last_reply_excerpt is None


@pytest.mark.asyncio
async def test_status_payload_reuses_one_excerpt_scan_per_stream_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The 5-second poll must not rescan history for an unchanged stream."""
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(status=AgentRuntimeStatus.IDLE, detail=IDLE_DETAIL),
    )
    manager = _chat_manager(
        state_root=tmp_path,
        reply_events=[
            _event(0, "turn_started", {"text": "go"}),
            _event(1, "text_delta", {"text": "Working on it."}),
        ],
    )
    scans = 0
    original = store_module.read_reply_excerpt

    def counting_read(*args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        nonlocal scans
        scans += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(store_module, "read_reply_excerpt", counting_read)

    first = await manager.get_tab_agent_status("tab-1", use_cache=False)
    second = await manager.get_tab_agent_status("tab-1", use_cache=False)
    third = await manager.get_tab_agent_status("tab-1", use_cache=False)

    # One scan for the first poll; the next two only stat an unchanged file.
    assert scans == 1
    assert first is not None and second is not None and third is not None
    assert first.last_reply_excerpt == "Working on it."
    assert second.last_reply_excerpt == first.last_reply_excerpt
    assert third.last_reply_at == first.last_reply_at


@pytest.mark.asyncio
async def test_working_turns_without_a_question_skip_the_excerpt_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A merely streaming turn would only show the previous answer and would
    rescan a growing file on every poll."""
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(
            status=AgentRuntimeStatus.WORKING,
            detail=WORKING_ACTIVITY,
            activity='Running "pytest -q"',
            pending_question=False,
        ),
    )
    manager = _chat_manager(
        state_root=tmp_path,
        reply_events=[
            _event(0, "turn_started", {"text": "go"}),
            _event(1, "text_delta", {"text": "Previous answer."}),
        ],
    )
    reads = 0
    original = store_module.read_reply_excerpt

    def counting_read(*args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        nonlocal reads
        reads += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(store_module, "read_reply_excerpt", counting_read)

    status = await manager.get_tab_agent_status("tab-1", use_cache=False)

    assert reads == 0
    assert status is not None
    assert status.status == AgentRuntimeStatus.WORKING
    assert status.activity == 'Running "pytest -q"'
    assert status.last_reply_excerpt is None
    assert status.last_reply_at is None


@pytest.mark.asyncio
async def test_working_turn_blocked_on_a_question_still_reads_the_excerpt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A working tab that is also waiting for an answer is the top
    "Waiting for your answer" row: it keeps its preview, so it must read."""
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(
            status=AgentRuntimeStatus.WORKING,
            detail=WORKING_ACTIVITY,
            activity="Asking you",
            pending_question=True,
        ),
    )
    manager = _chat_manager(
        state_root=tmp_path,
        reply_events=[
            _event(0, "turn_started", {"text": "go"}),
            _event(1, "text_delta", {"text": "Which branch should I rebase?"}),
        ],
    )
    reads = 0
    original = store_module.read_reply_excerpt

    def counting_read(*args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        nonlocal reads
        reads += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(store_module, "read_reply_excerpt", counting_read)

    status = await manager.get_tab_agent_status("tab-1", use_cache=False)

    assert reads == 1
    assert status is not None
    assert status.status == AgentRuntimeStatus.WORKING
    assert status.pending_question is True
    assert status.activity == "Asking you"
    assert status.last_reply_excerpt == "Which branch should I rebase?"
    # The text is the working turn's own output, so it keeps its write time.
    assert status.last_reply_at is not None


@pytest.mark.asyncio
async def test_managed_chat_tab_reads_its_excerpt_from_the_managed_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Workspace Chat persists its stream under its managed session, so
    reading the terminal-tab namespace would silently report "no reply" for
    every agent row in the inbox."""
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(status=AgentRuntimeStatus.IDLE, detail=IDLE_DETAIL),
    )
    manager = _chat_manager(
        state_root=tmp_path,
        workspace_id="ws-1",
        managed_session_id="managed-session-1",
        reply_events=[
            _event(0, "turn_started", {"text": "go"}),
            _event(1, "text_delta", {"text": "Rebased onto main."}),
        ],
    )

    status = await manager.get_tab_agent_status("tab-1", use_cache=False)

    assert status is not None
    assert status.last_reply_excerpt == "Rebased onto main."
    assert status.last_reply_at is not None
    # ...and it came from the managed session file, not the tab namespace.
    managed = AgentStreamStore("ws-1", "managed-session-1")
    assert managed.path.exists()
    assert not AgentStreamStore("terminal-tabs", "terminal-tab-tab-1").path.exists()


@pytest.mark.asyncio
async def test_managed_chat_tab_reports_unread_from_the_managed_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    manager = _chat_manager(
        state_root=tmp_path,
        workspace_id="ws-1",
        managed_session_id="managed-session-1",
        reply_events=[
            _event(0, "turn_started", {"text": "go"}),
            _event(1, "text_delta", {"text": "done"}),
            _event(
                2,
                "turn_completed",
                {"status": "completed"},
                created_at="2026-11-09T10:05:00+00:00",
            ),
        ],
    )
    process = manager.processes["tab-1"]

    assert await manager.compute_tab_unread(process) is True


@pytest.mark.asyncio
async def test_direct_chat_tab_still_reports_unread_from_the_tab_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The direct-Chat namespace must keep working exactly as before."""
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    manager = _chat_manager(
        state_root=tmp_path,
        reply_events=[
            _event(0, "turn_started", {"text": "go"}),
            _event(1, "text_delta", {"text": "done"}),
            _event(
                2,
                "turn_completed",
                {"status": "completed"},
                created_at="2026-11-09T10:05:00+00:00",
            ),
        ],
    )
    process = manager.processes["tab-1"]

    assert await manager.compute_tab_unread(process) is True


@pytest.mark.asyncio
async def test_status_payload_reads_the_excerpt_again_after_the_stream_grows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(status=AgentRuntimeStatus.IDLE, detail=IDLE_DETAIL),
    )
    manager = _chat_manager(
        state_root=tmp_path,
        reply_events=[
            _event(0, "turn_started", {"text": "go"}),
            _event(1, "text_delta", {"text": "First pass."}),
        ],
    )
    first = await manager.get_tab_agent_status("tab-1", use_cache=False)
    assert first is not None
    assert first.last_reply_excerpt == "First pass."

    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-1")
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_event(2, "text_delta", {"text": " Then the rest."})) + "\n")

    second = await manager.get_tab_agent_status("tab-1", use_cache=False)
    assert second is not None
    assert second.last_reply_excerpt == "First pass. Then the rest."


@pytest.mark.asyncio
async def test_active_goal_wait_states_promote_idle_chat_to_working(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Active Hub-managed Goals in strict review or continuation dispatch stay Working."""
    from datetime import timezone

    from claude_hub.models.goal_run import GoalDispatchState, GoalRun, GoalRunStatus
    from claude_hub.services import goal_run as goal_run_module
    from claude_hub.services.goal_run.controller import GoalRunController
    from claude_hub.services.goal_run.store import GoalRunStore

    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(status=AgentRuntimeStatus.IDLE, detail=IDLE_DETAIL),
    )
    store = GoalRunStore(tmp_path / "goals.json")
    monkeypatch.setattr(goal_run_module, "goal_run_controller", GoalRunController(store))
    manager = _chat_manager(state_root=tmp_path)
    manager._tab_order = ["tab-1"]

    goal = store.create(
        GoalRun(
            tab_id="tab-1",
            objective="Ship the fix cleanly",
            strict_review=True,
            strict_review_in_progress=True,
            strict_review_rounds=0,
            strict_review_max_rounds=3,
            dispatch_state=GoalDispatchState.DISPATCHED,
        ),
        "req-strict-review",
    )

    single = await manager.get_tab_agent_status("tab-1", use_cache=False)
    batched = await manager.list_tab_agent_statuses(["tab-1"])
    assert single is not None
    assert single.status == AgentRuntimeStatus.WORKING
    assert single.status_text == "Working"
    assert single.detail == "Cross-reviewing (round 1/3)"
    assert single.activity == "Cross-reviewing (round 1/3)"
    assert single.activity_since == goal.updated_at
    assert single.review_state is None
    assert len(batched) == 1
    assert batched[0].status == AgentRuntimeStatus.WORKING
    assert batched[0].activity == "Cross-reviewing (round 1/3)"

    # Also works when no native tailer snapshot exists yet (binary available).
    monkeypatch.setattr(
        ttyd_manager_module, "get_tab_native_runtime_snapshot", lambda _tab_id: None
    )
    monkeypatch.setattr(
        ttyd_manager_module, "native_provider_binary_available", lambda _agent_type: True
    )
    no_tailer = await manager.get_tab_agent_status("tab-1", use_cache=False)
    assert no_tailer is not None
    assert no_tailer.status == AgentRuntimeStatus.WORKING
    assert no_tailer.activity == "Cross-reviewing (round 1/3)"

    # Pending continuation dispatch and deferred resume also count as Working.
    goal.strict_review_in_progress = False
    goal.dispatch_state = GoalDispatchState.PENDING
    store.put(goal)
    pending = await manager.get_tab_agent_status("tab-1", use_cache=False)
    assert pending is not None
    assert pending.status == AgentRuntimeStatus.WORKING
    assert pending.activity == "Continuing Goal"

    goal.dispatch_state = GoalDispatchState.IDLE
    goal.resume_after_turn = True
    store.put(goal)
    deferred = await manager.get_tab_agent_status("tab-1", use_cache=False)
    assert deferred is not None
    assert deferred.status == AgentRuntimeStatus.WORKING
    assert deferred.activity == "Continuing Goal"

    # Non-working Goal states (paused, blocked, uncertain, idle without pending work,
    # provider-native) must stay Idle.
    for updates in (
        {"status": GoalRunStatus.PAUSED, "resume_after_turn": False},
        {"status": GoalRunStatus.BLOCKED, "resume_after_turn": False},
        {
            "status": GoalRunStatus.ACTIVE,
            "dispatch_state": GoalDispatchState.UNCERTAIN,
            "strict_review_in_progress": True,
            "resume_after_turn": False,
        },
        {
            "status": GoalRunStatus.ACTIVE,
            "dispatch_state": GoalDispatchState.IDLE,
            "strict_review_in_progress": False,
            "resume_after_turn": False,
        },
        {
            "execution_owner": "provider_native",
            "status": GoalRunStatus.ACTIVE,
            "dispatch_state": GoalDispatchState.PENDING,
            "strict_review_in_progress": False,
            "resume_after_turn": False,
        },
    ):
        updated = goal.model_copy(update=updates)
        updated.updated_at = datetime(2026, 11, 30, 6, 15, tzinfo=timezone.utc)
        store.put(updated)
        idle_status = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert idle_status is not None
        assert idle_status.status == AgentRuntimeStatus.IDLE


@pytest.mark.asyncio
async def test_waiting_auto_notify_subagents_and_inbox_promote_idle_parent_to_working(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Auto-notifying Hub subagents and live wakeup deliveries keep the parent Working."""
    import asyncio
    from datetime import timezone

    from claude_hub.api.routes.agent_stream import messages as messages_module
    from claude_hub.models.subagent import Subagent, SubagentTurn, SubagentTurnStatus
    from claude_hub.services import goal_run as goal_run_module
    from claude_hub.services import subagents as subagents_module
    from claude_hub.services.goal_run.controller import GoalRunController
    from claude_hub.services.goal_run.store import GoalRunStore
    from claude_hub.services.subagents import SubagentService

    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(
        goal_run_module,
        "goal_run_controller",
        GoalRunController(GoalRunStore(tmp_path / "goals.json")),
    )
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(status=AgentRuntimeStatus.IDLE, detail=IDLE_DETAIL),
    )
    monkeypatch.setattr(messages_module, "_inbox", None)

    service = SubagentService(tmp_path / "subagents.json", subagents_module._default_runtime())
    monkeypatch.setattr(subagents_module, "_service", service)
    manager = _chat_manager(state_root=tmp_path)

    t1 = datetime(2026, 11, 30, 6, 10, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 30, 6, 12, tzinfo=timezone.utc)
    never_task = asyncio.create_task(asyncio.sleep(60))
    auto_task_1 = asyncio.create_task(asyncio.sleep(60))
    auto_task_2 = asyncio.create_task(asyncio.sleep(60))
    try:
        # notify_parent="never" does not auto-wake the parent -> stays Idle.
        never_sa = Subagent(
            id="sa-never",
            tab_id="child-never",
            parent_tab_id="tab-1",
            agent_type=AgentType.CODEX,
            cwd=str(tmp_path),
            name="standalone",
            notify_parent="never",
            created_at=t1,
            turns=[
                SubagentTurn(
                    turn_id="turn-never",
                    status=SubagentTurnStatus.RUNNING,
                    notify_parent="never",
                    started_at=t1,
                    timeout_seconds=60.0,
                )
            ],
        )
        service._subagents[never_sa.id] = never_sa
        service._tasks["turn-never"] = never_task

        idle_never = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert idle_never is not None
        assert idle_never.status == AgentRuntimeStatus.IDLE

        # One running auto-notify subagent promotes to Working.
        auto_sa_1 = Subagent(
            id="sa-auto-1",
            tab_id="child-1",
            parent_tab_id="tab-1",
            agent_type=AgentType.CURSOR,
            cwd=str(tmp_path),
            name="audit 1",
            notify_parent="auto",
            created_at=t2,
            turns=[
                SubagentTurn(
                    turn_id="turn-auto-1",
                    status=SubagentTurnStatus.RUNNING,
                    notify_parent="auto",
                    started_at=t2,
                    timeout_seconds=60.0,
                )
            ],
        )
        service._subagents[auto_sa_1.id] = auto_sa_1
        service._tasks["turn-auto-1"] = auto_task_1

        one_running = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert one_running is not None
        assert one_running.status == AgentRuntimeStatus.WORKING
        assert one_running.activity == "Waiting on 1 sub-agent"
        assert one_running.activity_since == t2

        # Second running always-notify subagent with earlier start time updates count & anchor.
        auto_sa_2 = Subagent(
            id="sa-auto-2",
            tab_id="child-2",
            parent_tab_id="tab-1",
            agent_type=AgentType.CLAUDE,
            cwd=str(tmp_path),
            name="audit 2",
            notify_parent="always",
            created_at=t1,
            turns=[
                SubagentTurn(
                    turn_id="turn-auto-2",
                    status=SubagentTurnStatus.RUNNING,
                    notify_parent="always",
                    started_at=t1,
                    timeout_seconds=60.0,
                )
            ],
        )
        service._subagents[auto_sa_2.id] = auto_sa_2
        service._tasks["turn-auto-2"] = auto_task_2

        two_running = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert two_running is not None
        assert two_running.status == AgentRuntimeStatus.WORKING
        assert two_running.activity == "Waiting on 2 sub-agents"
        assert two_running.activity_since == t1

        # Pending wakeup grace window after completion stays Working.
        service._tasks.pop("turn-auto-1")
        service._tasks.pop("turn-auto-2")
        auto_sa_1.turns[0].status = SubagentTurnStatus.COMPLETED
        auto_sa_1.turns[0].completed_at = t2
        auto_sa_1.turns[0].parent_notify_status = "pending"
        auto_sa_2.turns[0].status = SubagentTurnStatus.COMPLETED
        auto_sa_2.turns[0].parent_notify_status = "failed"

        pending_delivery = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert pending_delivery is not None
        assert pending_delivery.status == AgentRuntimeStatus.WORKING
        assert pending_delivery.activity == "Delivering sub-agent result"

        # Once failed/skipped/delivered (and nothing queued in inbox), parent returns to Idle.
        auto_sa_1.turns[0].parent_notify_status = "failed"
        failed_delivery = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert failed_delivery is not None
        assert failed_delivery.status == AgentRuntimeStatus.IDLE

        # Live queued subagent_result in ChatMessageInbox promotes to Working;
        # waiting/uncertain/ordinary messages do not.
        fake_inbox = SimpleNamespace(
            _closing=False,
            messages={
                "m1": SimpleNamespace(
                    tab_id="tab-1",
                    kind="subagent_result",
                    state="queued",
                    updated_at=t2,
                    created_at=t1,
                )
            },
        )
        monkeypatch.setattr(messages_module, "_inbox", fake_inbox)
        queued_inbox = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert queued_inbox is not None
        assert queued_inbox.status == AgentRuntimeStatus.WORKING
        assert queued_inbox.activity == "Delivering sub-agent result"

        fake_inbox.messages["m1"].state = "waiting"
        waiting_inbox = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert waiting_inbox is not None
        assert waiting_inbox.status == AgentRuntimeStatus.IDLE

        fake_inbox.messages["m1"].state = "queued"
        fake_inbox.messages["m1"].kind = "message"
        ordinary_inbox = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert ordinary_inbox is not None
        assert ordinary_inbox.status == AgentRuntimeStatus.IDLE
    finally:
        for task in (never_task, auto_task_1, auto_task_2):
            task.cancel()
        await asyncio.gather(never_task, auto_task_1, auto_task_2, return_exceptions=True)


@pytest.mark.asyncio
async def test_active_wait_never_hides_pending_question_or_failure_states(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pending questions, attention, and offline snapshots outrank active-wait projection."""
    from claude_hub.models.goal_run import GoalDispatchState, GoalRun
    from claude_hub.services import goal_run as goal_run_module
    from claude_hub.services.goal_run.controller import GoalRunController
    from claude_hub.services.goal_run.store import GoalRunStore

    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path)
    store = GoalRunStore(tmp_path / "goals.json")
    monkeypatch.setattr(goal_run_module, "goal_run_controller", GoalRunController(store))
    store.create(
        GoalRun(
            tab_id="tab-1",
            objective="Strict review active",
            strict_review=True,
            strict_review_in_progress=True,
            dispatch_state=GoalDispatchState.DISPATCHED,
        ),
        "req-precedence",
    )
    manager = _chat_manager(state_root=tmp_path)

    for snapshot, expected_status in (
        (
            SimpleNamespace(
                status=AgentRuntimeStatus.IDLE,
                detail=IDLE_DETAIL,
                pending_question=True,
                activity="Asking you",
            ),
            AgentRuntimeStatus.IDLE,
        ),
        (
            SimpleNamespace(status=AgentRuntimeStatus.ATTENTION, detail="Delivery uncertain"),
            AgentRuntimeStatus.ATTENTION,
        ),
        (
            SimpleNamespace(status=AgentRuntimeStatus.OFFLINE, detail="provider down"),
            AgentRuntimeStatus.OFFLINE,
        ),
    ):
        monkeypatch.setattr(
            ttyd_manager_module,
            "get_tab_native_runtime_snapshot",
            lambda _tab_id, snap=snapshot: snap,
        )
        result = await manager.get_tab_agent_status("tab-1", use_cache=False)
        assert result is not None
        assert result.status == expected_status
        assert result.sampled_at.tzinfo == timezone.utc


@pytest.mark.asyncio
async def test_tab_agent_status_sampled_at_is_aware_utc_across_chat_and_terminal_tabs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chat_mgr = _chat_manager(state_root=tmp_path)
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(
            status=AgentRuntimeStatus.ATTENTION,
            detail="Turn stopped after the stream went silent.",
        ),
    )
    chat_status = await chat_mgr.get_tab_agent_status("tab-1", use_cache=False)
    assert chat_status is not None
    assert chat_status.sampled_at.tzinfo == timezone.utc

    term_mgr = TTYDManager.__new__(TTYDManager)
    term_mgr._maso_archive_source = None
    term_mgr._status_snapshots = {}
    term_mgr._status_cache = {}
    term_proc = TTYDProcess(
        tab_id="term-1",
        port=12346,
        name="Terminal Tab",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.TERMINAL,
    )
    term_mgr.processes = {term_proc.tab_id: term_proc}
    term_status = await term_mgr.get_tab_agent_status(
        "term-1", use_cache=False, live_sessions=set()
    )
    assert term_status is not None
    assert term_status.sampled_at.tzinfo == timezone.utc
    cached_status = await term_mgr.get_tab_agent_status(
        "term-1", use_cache=True, live_sessions=set()
    )
    assert cached_status is term_status
