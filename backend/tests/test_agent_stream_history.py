"""Question/answer projection and bounded, lazy process-history contracts."""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from claude_hub.auth.dependencies import get_current_user
from claude_hub.models import (
    AgentStreamEvent,
    AgentStreamEventPage,
    AgentStreamEventType,
    AgentType,
    ManagedSession,
    ManagedSessionStatus,
    StreamCapabilities,
    User,
    WorkspaceSessionRole,
)
from claude_hub.services.agent_stream import store as store_module
from claude_hub.services.agent_stream.history import ConversationHistoryIndex
from claude_hub.services.agent_stream.store import AgentStreamStore


@pytest.fixture(autouse=True)
def isolated_event_loop_policy() -> Iterator[None]:
    # asyncio.run() clears its policy's current loop. Keep that test-local so
    # synchronous stream tests do not inherit a closed/missing default loop.
    previous = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
    try:
        yield
    finally:
        asyncio.set_event_loop_policy(previous)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentStreamStore:
    monkeypatch.setattr(store_module, "_state_root", lambda: tmp_path)
    return AgentStreamStore("workspace", "session")


def event(kind: str, turn_id: Optional[str] = "turn", **payload: Any) -> AgentStreamEvent:
    return AgentStreamEvent(
        stream_sequence=0,
        session_id="session",
        tab_id="tab",
        agent_type=AgentType.MASO,
        type=AgentStreamEventType(kind),
        turn_id=turn_id,
        message_id=f"{turn_id}:{kind}",
        payload=payload,
        created_at=datetime(2026, 10, 18, tzinfo=timezone.utc),
    )


def test_summary_preserves_questions_answers_controls_and_raw_log(
    store: AgentStreamStore,
) -> None:
    async def run() -> None:
        source = [
            event("turn_started", summary="Question", attachments=[{"id": "image"}]),
            event("thinking_delta", text="private process " * 500),
            event("tool_call_started", name="Read", args={"body": "large args " * 500}),
            event("tool_call_completed", result="large result " * 1000),
            event("text_delta", text="Answer ![image](https://example.test/image.png)"),
            event("approval_required", tool_call_id="confirm", title="Permission"),
            event("approval_resolved", tool_call_id="confirm"),
            event("error", message="visible error"),
            event("turn_completed", status="cancelled"),
        ]
        await store.replace_all(source)
        before = await store.read_since(-1, 5000)
        summary = await store.read_conversation(-1, 5000, compact=True)
        assert [item.stream_sequence for item in summary.events] == [0, 4, 5, 6, 7, 8]
        assert summary.events[0].payload["attachments"] == [{"id": "image"}]
        assert summary.events[1].payload["text"].startswith("Answer ![image]")
        assert summary.history_details[0].model_dump() == {
            "turn_id": "turn",
            "first_sequence": 0,
            "last_sequence": 8,
            "event_count": 9,
        }
        assert summary.next_sequence == 8 and not summary.has_more
        assert "large result" not in summary.model_dump_json()
        assert await store.read_since(-1, 5000) == before
        raw = await store.read_since(-1, 5000)
        assert len(raw.events) == 9 and raw.history_details == []
        details = await store.read_turn_since("turn", -1, 8, 5000)
        assert details.events == raw.events

    asyncio.run(run())


def test_summary_preserves_legacy_and_child_failures(store: AgentStreamStore) -> None:
    async def run() -> None:
        await store.replace_all(
            [
                event("thinking_delta", None, text="legacy process"),
                event("turn_started", summary="Question"),
                event("text_delta", subagent_thread="child", text="child reply"),
                event("status", subagent_thread="child", subagent_status="running", text="running"),
                event("status", subagent_thread="child", subagent_status="failed", text="failed"),
                event(
                    "status", subagent_thread="child", subagent_status="cancelled", text="cancelled"
                ),
                event("error", subagent_thread="child", message="child error"),
                event("approval_required", subagent_thread="child", title="child approval"),
                event("text_delta", text="main answer"),
            ]
        )
        page = await store.read_conversation()
        assert [item.stream_sequence for item in page.events] == [0, 1, 4, 5, 6, 7, 8]
        assert page.history_details[0].event_count == 8

    asyncio.run(run())


def test_summary_preserves_subagent_lifecycle_and_delegation_tools_on_legacy_rows(
    store: AgentStreamStore,
) -> None:
    async def run() -> None:
        await store.replace_all(
            [
                event("turn_started", summary="Delegate"),
                event(
                    "tool_call_started",
                    tool_call_id="task-1",
                    name="Task",
                    args={
                        "description": "Review backend",
                        "tasks": [
                            {
                                "subagent_type": "Explorer",
                                "subagent_name": "reviewer",
                                "prompt": "Check history.py",
                            }
                        ],
                    },
                ),
                event(
                    "status",
                    subagent_thread="reviewer-a679",
                    provider_status="subagent_lifecycle",
                    subagent_status="active",
                    text="MASO sub-agent active",
                ),
                event(
                    "tool_call_completed",
                    tool_call_id="task-1",
                    name="Task",
                    status="completed",
                    result="Spawned 1/1 sub-agent(s) with IDs: reviewer-a679",
                ),
                event(
                    "tool_call_started",
                    subagent_thread="reviewer-a679",
                    tool_call_id="child-bash",
                    name="Bash",
                    args={"command": "pytest"},
                ),
                event(
                    "tool_call_started",
                    subagent_thread="reviewer-a679",
                    tool_call_id="child-report",
                    name="SendMessage",
                    args={"agent_id": "parent", "message": "All checks pass."},
                ),
                event(
                    "status",
                    subagent_thread="reviewer-a679",
                    provider_status="subagent_lifecycle",
                    subagent_status="completed",
                    text="MASO sub-agent completed",
                ),
                event("text_delta", text="Done."),
                event("turn_completed", status="completed"),
            ]
        )
        # Simulate pre-existing rows recorded when visible=0 was stored for
        # active/completed lifecycle statuses and delegation tools.
        with store._database() as db:
            db.execute("UPDATE stream_events SET visible=0 WHERE sequence IN (1, 2, 3, 4, 5, 6)")
            db.commit()
        page = await store.read_conversation()
        # Child Bash (seq 4) stays hidden behind history_details; Task start/end,
        # child SendMessage report, and subagent_lifecycle statuses stay visible.
        assert [item.stream_sequence for item in page.events] == [0, 1, 2, 3, 5, 6, 7, 8]
        assert page.history_details[0].event_count == 9

        # Cross-page reads must also retain tool_call_completed (seq 3) when its
        # tool_call_started (seq 1) was returned on an earlier page.
        page1 = await store.read_conversation(-1, 2)
        assert [item.stream_sequence for item in page1.events] == [0, 1]
        page2 = await store.read_conversation(page1.next_sequence, 3)
        assert [item.stream_sequence for item in page2.events] == [2, 3, 5]

        # Normalized TraeX/Codex spawnAgent and sendInput remain visible, while
        # a non-subagent tool or a colliding tool_call_id in another turn (or
        # before a later start in the same turn) must not leak.
        for extra in (
            event("turn_started", turn_id="turn-2", summary="Followup"),
            event(
                "tool_call_completed",
                turn_id="turn-2",
                tool_call_id="reused-in-turn",
                status="completed",
                result="ordinary completion before later subagent start",
            ),
            event(
                "tool_call_started",
                turn_id="turn-2",
                tool_call_id="reused-in-turn",
                name="spawnAgent",
                args={"prompt": "Inspect auth", "receiverThreadIds": ["thread-01"]},
            ),
            event(
                "tool_call_started",
                turn_id="turn-2",
                tool_call_id="send-input-1",
                name="sendInput",
                args={"prompt": "Check status", "receiverThreadIds": ["thread-01"]},
            ),
            event(
                "tool_call_completed",
                turn_id="turn-2",
                tool_call_id="send-input-1",
                name="sendInput",
                args={"prompt": "Check status", "receiverThreadIds": ["thread-01"]},
                status="completed",
                result="sent",
            ),
            event(
                "tool_call_started",
                turn_id="turn-2",
                tool_call_id="task-1",
                name="Read",
                args={"file_path": "/tmp/a.py"},
            ),
            event(
                "tool_call_completed",
                turn_id="turn-2",
                tool_call_id="task-1",
                status="completed",
                result="file contents",
            ),
            event(
                "tool_call_started",
                turn_id="turn-2",
                tool_call_id="cursor-oneof-task",
                name="Task",
                args={
                    "description": "Explore auth",
                    "prompt": "Find auth handler",
                    "subagentType": {"explore": {}},
                },
            ),
            event(
                "tool_call_started",
                turn_id="turn-2",
                tool_call_id="cursor-unspecified-task",
                name="Task",
                args={
                    "description": "General task",
                    "prompt": "Inspect config",
                    "subagentType": {"unspecified": {}},
                },
            ),
            event(
                "tool_call_started",
                turn_id="turn-2",
                tool_call_id="codex-spawn-agent",
                name="spawn_agent",
                args={"task_name": "reviewer", "message": "Review diff"},
            ),
            event(
                "tool_call_started",
                turn_id="turn-2",
                tool_call_id="hub-agent-run-bash",
                name="Bash",
                args={
                    "command": "claude-hub --base-url http://[::1]:8173 agent run --provider codex --prompt 'hi'"
                },
            ),
            event(
                "tool_call_completed",
                turn_id="turn-2",
                tool_call_id="standalone-subagent-completed",
                name="spawnAgent",
                args={"prompt": "Spawned worker", "receiverThreadIds": ["thread-02"]},
                status="completed",
                result="",
            ),
            event(
                "tool_call_started",
                turn_id="turn-2",
                tool_call_id="partial-maso-task",
                name="Task",
                args={"tasks": [{"prompt": "ordinary work without subagent_name/type"}]},
            ),
            event(
                "tool_call_started",
                turn_id="turn-2",
                tool_call_id="fake-task",
                name="Task",
                args={"not_a_subagent": True},
            ),
            event(
                "tool_call_completed",
                turn_id="turn-2",
                tool_call_id="fake-task",
                name="Task",
                status="completed",
                result="nope",
            ),
            event("turn_completed", turn_id="turn-2", status="completed"),
        ):
            await store.append(extra)
        with store._database() as db:
            db.execute(
                "UPDATE stream_events SET visible=0 WHERE identity='standalone-subagent-completed'"
            )
            db.commit()
        full = await store.read_conversation(-1, 50)
        turn2_events = [item for item in full.events if item.turn_id == "turn-2"]
        assert [(item.type.value, item.payload.get("tool_call_id")) for item in turn2_events] == [
            ("turn_started", None),
            ("tool_call_started", "reused-in-turn"),
            ("tool_call_started", "send-input-1"),
            ("tool_call_completed", "send-input-1"),
            ("tool_call_started", "cursor-oneof-task"),
            ("tool_call_started", "cursor-unspecified-task"),
            ("tool_call_started", "codex-spawn-agent"),
            ("tool_call_started", "hub-agent-run-bash"),
            ("tool_call_completed", "standalone-subagent-completed"),
            ("turn_completed", None),
        ]
        # Starting a page right at turn-2's early completion (seq 10) must not
        # match the later spawnAgent start (seq 11) with the same identity.
        after_turn2_start = await store.read_conversation(9, 1)
        assert after_turn2_start.events[0].stream_sequence == 11

    asyncio.run(run())


def test_hidden_tail_advances_cursor_without_visible_events(store: AgentStreamStore) -> None:
    async def run() -> None:
        await store.replace_all(
            [
                event("turn_started", summary="Question"),
                event("thinking_delta", text="one"),
                event("tool_call_completed", result="two"),
            ]
        )
        first = await store.read_conversation(-1, 1)
        assert first.next_sequence == 0 and first.has_more
        assert first.history_details == []
        tail = await store.read_conversation(first.next_sequence, 1)
        assert tail.events == []
        assert tail.next_sequence == 2 and not tail.has_more
        assert tail.history_details[0].last_sequence == 2
        assert tail.history_details[0].event_count == 3
        empty = await store.read_conversation(tail.next_sequence, 1)
        assert empty.events == [] and empty.history_details == []
        assert empty.next_sequence == 2 and not empty.has_more

    asyncio.run(run())


def test_summary_bounds_metadata_when_all_turns_are_hidden(store: AgentStreamStore) -> None:
    async def run() -> None:
        await store.replace_all(
            [event("thinking_delta", str(index), text="hidden") for index in range(7)]
        )
        since = -1
        found: list[str] = []
        for _ in range(4):
            page = await store.read_conversation(since, 2)
            assert page.events == [] and len(page.history_details) <= 2
            found.extend(item.turn_id for item in page.history_details)
            assert page.next_sequence > since
            since = page.next_sequence
        assert found == [str(index) for index in range(7)]
        assert not page.has_more and since == 6

    asyncio.run(run())


def test_summary_compaction_keeps_omitted_boundaries(store: AgentStreamStore) -> None:
    async def run() -> None:
        await store.replace_all(
            [
                event("text_delta", text="a"),
                event("text_delta", text="b"),
                event("tool_call_started", name="Read"),
                event("text_delta", text="c"),
                event("text_delta", text="snapshot", snapshot=True),
            ]
        )
        page = await store.read_conversation(-1, 5000, compact=True)
        assert [item.payload["text"] for item in page.events] == ["ab", "c", "snapshot"]
        assert page.events[0].payload["_history_chunk_count"] == 2
        assert page.next_sequence == 4

    asyncio.run(run())


@pytest.mark.parametrize("text", ["new answer", "new"])
def test_history_sees_committed_replacement(store: AgentStreamStore, text: str) -> None:
    async def run() -> None:
        await store.replace_all([event("text_delta", text="old answer")])
        assert (await store.read_conversation()).events[0].payload["text"] == "old answer"
        updated = event("text_delta", text=text)
        await store.replace_all([updated])
        assert (await store.read_conversation()).events == [updated]

    asyncio.run(run())


def test_edit_restore_and_clear_invalidate_history(store: AgentStreamStore) -> None:
    async def run() -> None:
        await store.replace_all(
            [
                event("turn_started", summary="Question"),
                event("thinking_delta", text="process"),
                event("text_delta", text="Answer"),
            ]
        )
        before = await store.read_conversation()
        backup = await store.snapshot()
        await store.truncate_before(1)
        truncated = await store.read_conversation()
        assert truncated.next_sequence == 0 and truncated.history_details == []
        await store.restore(backup)
        restored = await store.read_conversation()
        assert restored == before
        await store.clear()
        empty = await store.read_conversation()
        assert empty.events == [] and empty.history_details == [] and empty.next_sequence == -1
        assert (await store.read_turn_since("turn", -1, 2)).events == []
        await store.append(event("text_delta", text="new session content"))
        assert (await store.read_conversation()).events[0].payload["text"] == "new session content"

    asyncio.run(run())


def test_turn_details_filter_interleaved_turns_and_fixed_upper_bound(
    store: AgentStreamStore,
) -> None:
    async def run() -> None:
        await store.replace_all(
            [
                event("turn_started", "a", summary="A"),
                event("thinking_delta", "a", text="thinking A"),
                event("turn_started", "b", summary="B"),
                event("text_delta", "a", text="reply A"),
                event("tool_call_completed", "b", result="B only"),
                event("tool_call_completed", "a", result="A only"),
                event("turn_completed", "a", status="completed"),
            ]
        )
        await store.read_conversation()
        first = await store.read_turn_since("a", -1, 5, 2, compact=True)
        assert [item.stream_sequence for item in first.events] == [0, 1]
        assert first.has_more and first.next_sequence == 1
        await store.append(event("text_delta", "a", text="late A"))
        second = await store.read_turn_since("a", first.next_sequence, 5, 2, compact=True)
        assert [item.stream_sequence for item in second.events] == [3, 5]
        assert not second.has_more and second.next_sequence == 5
        assert "B only" not in second.model_dump_json()
        assert "late A" not in second.model_dump_json()
        assert (await store.read_turn_since("missing", -1, 5)).events == []
        empty = await store.read_turn_since("a", 10, 5)
        assert empty.events == [] and not empty.has_more and empty.next_sequence == 10

    asyncio.run(run())


def test_store_history_isolation(store: AgentStreamStore) -> None:
    async def run() -> None:
        other = AgentStreamStore("other-workspace", "session")
        await store.replace_all([event("thinking_delta", text="first secret")])
        await other.replace_all([event("thinking_delta", text="second secret")])
        await store.read_conversation()
        await other.read_conversation()
        page = await other.read_turn_since("turn", -1, 0)
        assert page.events[0].payload["text"] == "second secret"
        assert "first secret" not in page.model_dump_json()

    asyncio.run(run())


def test_cancelled_history_read_joins_io_before_replacement(
    store: AgentStreamStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    original = ConversationHistoryIndex.conversation_page

    def blocked(self: ConversationHistoryIndex, *args: Any) -> AgentStreamEventPage:
        entered.set()
        assert release.wait(5)
        return original(self, *args)

    monkeypatch.setattr(ConversationHistoryIndex, "conversation_page", blocked)

    async def run() -> None:
        await store.replace_all([event("text_delta", text="old")])
        reading = asyncio.create_task(store.read_conversation())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            reading.cancel()
            replacing = asyncio.create_task(store.replace_all([event("text_delta", text="new")]))
            await asyncio.sleep(0)
            assert store._read_lock.locked() and not replacing.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await reading
            await replacing
            assert (await store.read_conversation()).events[0].payload["text"] == "new"
        finally:
            release.set()

    asyncio.run(run())


def test_summary_replay_guard_preserves_earlier_legacy_events(store: AgentStreamStore) -> None:
    async def run() -> None:
        await store.replace_all(
            [
                event("tool_call_completed", None, tool_call_id="shared", result="legacy first"),
                event("turn_started", summary="Question"),
                event("tool_call_started", tool_call_id="shared", name="Read"),
                event("tool_call_completed", tool_call_id="shared", result="attributed"),
                event("tool_call_completed", None, tool_call_id="shared", result="late replay"),
                event(
                    "approval_required", None, tool_call_id="shared", title="late approval replay"
                ),
                event("tool_call_completed", None, tool_call_id="unrelated", result="other legacy"),
                event("approval_required", tool_call_id="permission", title="visible approval"),
            ]
        )
        page = await store.read_conversation(-1, 5000)
        assert [item.stream_sequence for item in page.events] == [0, 1, 6, 7]
        assert page.attributed_tool_ids == ["shared", "permission"]
        assert page.events[0].payload["result"] == "legacy first"
        raw = await store.read_since(-1, 5000)
        assert len(raw.events) == 8 and raw.attributed_tool_ids == []
        await store.append(
            event("tool_call_completed", None, tool_call_id="shared", result="new replay")
        )
        tail = await store.read_conversation(7, 5000)
        assert tail.events == [] and tail.next_sequence == 8
        assert tail.attributed_tool_ids == []
        await store.replace_all(
            [event("tool_call_completed", None, tool_call_id="shared", result="new legacy")]
        )
        assert (await store.read_conversation()).events[0].payload["result"] == "new legacy"

    asyncio.run(run())


def test_attributed_id_pagination_is_bounded_in_hidden_tail(store: AgentStreamStore) -> None:
    async def run() -> None:
        await store.replace_all(
            [
                event("turn_started", summary="Question"),
                event("tool_call_started", tool_call_id="a", name="Read"),
                event("tool_call_completed", tool_call_id="a", result="A"),
                event("tool_call_started", name="Read").model_copy(update={"call_id": "b"}),
                event("tool_call_completed", result="B").model_copy(update={"call_id": "b"}),
            ]
        )
        first = await store.read_conversation(-1, 1)
        assert first.attributed_tool_ids == [] and first.next_sequence == 0
        second = await store.read_conversation(0, 1)
        assert second.events == [] and second.attributed_tool_ids == ["a"]
        assert second.next_sequence == 2 and second.has_more
        assert second.history_details[0].event_count == 3
        third = await store.read_conversation(second.next_sequence, 1)
        assert third.events == [] and third.attributed_tool_ids == ["b"]
        assert third.next_sequence == 4 and not third.has_more
        assert third.history_details[0].event_count == 5

    asyncio.run(run())


@pytest.fixture
def history_client(
    store: AgentStreamStore, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, MagicMock, MagicMock]]:
    from claude_hub.api import agent_stream as api

    now = datetime.now(timezone.utc)
    session = ManagedSession(
        id="session",
        workspace_id="workspace",
        tab_id="tab",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.MASO,
        status=ManagedSessionStatus.WORKING,
        title="Chat",
        workspace_path=str(store.path.parent),
        tmux_session="unused",
        created_at=now,
        updated_at=now,
    )
    manager = MagicMock()
    manager.ensure_started = AsyncMock()
    manager.hard_failed.return_value = False
    manager.get_store.return_value = store
    current_check = MagicMock()

    @asynccontextmanager
    async def interaction(*args: Any, **kwargs: Any) -> AsyncIterator[ManagedSession]:
        yield session

    monkeypatch.setattr(api, "_terminal_tab_session_or_404", lambda _: session)
    monkeypatch.setattr(api, "_session_or_404", lambda _: session)
    monkeypatch.setattr(api, "_get_tailer_manager", lambda: manager)
    monkeypatch.setattr(api, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(api, "_managed_stream_interaction", interaction)
    monkeypatch.setattr(api, "_require_current_managed_session", current_check)
    monkeypatch.setattr(
        api, "_capabilities_for", AsyncMock(return_value=StreamCapabilities(structured=True))
    )
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="u", name="User", email="u@test"
    )
    with TestClient(app) as client:
        yield client, current_check, manager


@pytest.mark.parametrize("path", ["tabs/tab", "sessions/session"])
def test_history_http_contract(store: AgentStreamStore, history_client: Any, path: str) -> None:
    client, current_check, manager = history_client
    asyncio.run(
        store.replace_all(
            [
                event("turn_started", summary="Question"),
                event("tool_call_completed", result="large process result"),
                event("text_delta", text="Answer"),
            ]
        )
    )
    endpoint = f"/api/workspaces/{path}/stream/events"
    raw = client.get(endpoint, params={"limit": 5000})
    assert raw.status_code == 200 and len(raw.json()["events"]) == 3
    summary = client.get(
        endpoint, params={"view": "conversation", "compact": "true", "limit": 5000}
    )
    assert summary.status_code == 200
    assert [item["stream_sequence"] for item in summary.json()["events"]] == [0, 2]
    assert summary.json()["history_details"][0]["event_count"] == 3
    details = client.get(
        endpoint, params={"turn_id": "turn", "through_sequence": 2, "compact": "true"}
    )
    assert details.status_code == 200 and len(details.json()["events"]) == 3
    assert details.json()["next_sequence"] == 2
    manager.get_store.assert_called_with("workspace", "session")
    if path.startswith("sessions"):
        assert current_check.call_count == 3


@pytest.mark.parametrize(
    "params, status",
    [
        ({"view": "unknown"}, 422),
        ({"turn_id": "turn"}, 400),
        ({"through_sequence": 5}, 400),
        ({"view": "conversation", "turn_id": "turn", "through_sequence": 5}, 400),
        ({"turn_id": "", "through_sequence": 5}, 422),
        ({"turn_id": "turn", "through_sequence": -1}, 422),
        ({"view": "conversation", "limit": 5001}, 422),
    ],
)
def test_invalid_history_queries_are_rejected(
    history_client: Any, params: Any, status: int
) -> None:
    client, _, manager = history_client
    response = client.get("/api/workspaces/tabs/tab/stream/events", params=params)
    assert response.status_code == status
    manager.ensure_started.assert_not_awaited()


def test_managed_history_checks_current_session_after_read(
    history_client: Any,
) -> None:
    client, current_check, _ = history_client
    current_check.side_effect = HTTPException(status_code=409, detail="retired")
    response = client.get(
        "/api/workspaces/sessions/session/stream/events", params={"view": "conversation"}
    )
    assert response.status_code == 409


def _multi_turn_source(hidden_per_turn: int = 0) -> list[AgentStreamEvent]:
    source: list[AgentStreamEvent] = []
    for index in range(3):
        source.append(event("turn_started", f"turn{index}", summary=f"Question {index}"))
        for step in range(2):
            if hidden_per_turn:
                source.append(event("thinking_delta", f"turn{index}", text=f"step {index}.{step}"))
            source.append(event("text_delta", f"turn{index}", text=f"answer {index}.{step}"))
    return source


def test_conversation_tail_page_is_transcript_ordered_and_whole_turn(
    store: AgentStreamStore,
) -> None:
    async def run() -> None:
        await store.replace_all(_multi_turn_source())
        tail = await store.read_conversation_tail(None, 2)
        # Newest turn first read, oldest turn in the page kept whole.
        assert [item.stream_sequence for item in tail.events] == [6, 7, 8]
        assert tail.has_older and tail.has_more
        assert tail.next_sequence == 8
        assert tail.previous_sequence == 6
        middle = await store.read_conversation_tail(tail.previous_sequence, 2)
        assert [item.stream_sequence for item in middle.events] == [3, 4, 5]
        assert middle.has_older and middle.previous_sequence == 3
        assert middle.next_sequence == 8
        oldest = await store.read_conversation_tail(middle.previous_sequence, 2)
        assert [item.stream_sequence for item in oldest.events] == [0, 1, 2]
        assert not oldest.has_older and not oldest.has_more
        assert oldest.previous_sequence == -1

    asyncio.run(run())


def test_conversation_tail_pages_partition_forward_history(store: AgentStreamStore) -> None:
    async def run() -> None:
        await store.replace_all(_multi_turn_source(hidden_per_turn=1))
        forward: list[int] = []
        since = -1
        while True:
            page = await store.read_conversation(since, 2)
            forward.extend(item.stream_sequence for item in page.events)
            since = page.next_sequence
            if not page.has_more:
                break
        backward: list[int] = []
        before: Optional[int] = None
        while True:
            page = await store.read_conversation_tail(before, 2)
            backward = [item.stream_sequence for item in page.events] + backward
            if not page.has_older:
                break
            before = page.previous_sequence
        # Paging backwards must reach the same transcript, once per event, in
        # ascending order: any duplicate or hole would double-render or drop a
        # turn when a reader scrolls back through a tail-hydrated conversation.
        assert sorted(backward) == sorted(forward)
        assert len(backward) == len(set(backward))
        assert backward == sorted(backward)

    asyncio.run(run())


def test_conversation_tail_page_reports_empty_stream(store: AgentStreamStore) -> None:
    async def run() -> None:
        page = await store.read_conversation_tail(None, 50)
        assert page.events == []
        assert page.next_sequence == -1
        assert not page.has_older and page.previous_sequence == -1

    asyncio.run(run())


def test_conversation_tail_page_compacts_like_forward_history(store: AgentStreamStore) -> None:
    async def run() -> None:
        await store.replace_all(
            [
                event("turn_started", summary="Question"),
                event("text_delta", text="one"),
                event("text_delta", text="two"),
                event("text_delta", text="three"),
            ]
        )
        page = await store.read_conversation_tail(None, 10, compact=True)
        sequences = [item.stream_sequence for item in page.events]
        # Same folding as a forward page: the delta run becomes one event.
        assert sequences == [0, 1]
        assert page.next_sequence == 3

    asyncio.run(run())


@pytest.mark.parametrize("path", ["tabs/tab", "sessions/session"])
def test_history_backward_http_contract(
    store: AgentStreamStore, history_client: Any, path: str
) -> None:
    client, _, manager = history_client
    asyncio.run(store.replace_all(_multi_turn_source()))
    endpoint = f"/api/workspaces/{path}/stream/events"
    response = client.get(
        endpoint,
        params={
            "view": "conversation",
            "direction": "backward",
            "compact": "true",
            "limit": 4,
        },
    )
    assert response.status_code == 200
    body = response.json()
    # Compacted backward page: two whole turns, deltas folded, newest last.
    sequences = [item["stream_sequence"] for item in body["events"]]
    assert sequences == [3, 4, 6, 7]
    assert body["has_older"] is True
    assert body["previous_sequence"] == 3
    assert body["next_sequence"] == 8
    older = client.get(
        endpoint,
        params={
            "view": "conversation",
            "direction": "backward",
            "compact": "true",
            "before_sequence": body["previous_sequence"],
            "limit": 4,
        },
    )
    assert older.status_code == 200
    assert [item["stream_sequence"] for item in older.json()["events"]] == [0, 1]
    assert older.json()["has_older"] is False
    assert older.json()["previous_sequence"] == -1
    # A backward page is durable history only: it must not start or probe a
    # provider transport for a session the reader only wants to scroll.
    manager.ensure_started.assert_not_awaited()


def test_conversation_tail_matches_forward_when_a_tool_id_is_reused(
    store: AgentStreamStore,
) -> None:
    async def run() -> None:
        # A hidden process completion followed by a visible subagent start that
        # reuses the same tool_call_id. A descending scan sees the start first, so
        # any order-dependent visibility memo would leak the hidden completion
        # into the transcript the reader is scrolling.
        await store.replace_all(
            [
                event("turn_started", "reused", summary="Followup"),
                event(
                    "tool_call_completed",
                    "reused",
                    tool_call_id="reused-in-turn",
                    status="completed",
                    result="ordinary completion before later subagent start",
                ),
                event(
                    "tool_call_started",
                    "reused",
                    tool_call_id="reused-in-turn",
                    name="spawnAgent",
                    args={"prompt": "Inspect auth", "receiverThreadIds": ["thread-01"]},
                ),
                event("text_delta", "reused", text="Answer"),
            ]
        )
        forward = await store.read_conversation(-1, 50)
        backward = await store.read_conversation_tail(None, 50)
        assert [item.stream_sequence for item in forward.events] == [0, 2, 3]
        assert [item.stream_sequence for item in backward.events] == [0, 2, 3]

    asyncio.run(run())


def test_conversation_tail_bounds_hidden_turn_scanning(store: AgentStreamStore) -> None:
    async def run() -> None:
        # Twenty turns whose only row is a hidden process completion: no visible
        # event ever fills the page, so only a turn cap can stop the scan.
        await store.replace_all(
            [
                event(
                    "tool_call_completed",
                    f"turn{index}",
                    tool_call_id=f"call-{index}",
                    result="hidden process result",
                )
                for index in range(20)
            ]
        )
        forward = await store.read_conversation(-1, 2)
        backward = await store.read_conversation_tail(None, 2)
        # Both directions stop after a bounded number of turns instead of
        # walking a hidden-heavy history to its beginning.
        assert forward.events == [] and backward.events == []
        assert forward.has_more and backward.has_older
        assert len(forward.history_details) <= 2 and len(backward.history_details) <= 2
        assert forward.attributed_tool_ids and len(backward.attributed_tool_ids) <= 2

    asyncio.run(run())


def test_backward_page_never_starts_a_provider_for_an_empty_session(
    store: AgentStreamStore, history_client: Any
) -> None:
    client, _, manager = history_client
    # No durable history at all: a forward read would need capabilities and a
    # provider handshake, a backward read must answer from storage regardless.
    response = client.get(
        "/api/workspaces/sessions/session/stream/events",
        params={"view": "conversation", "direction": "backward", "limit": 10},
    )
    assert response.status_code == 200
    assert response.json()["events"] == []
    assert response.json()["has_older"] is False
    manager.ensure_started.assert_not_awaited()
    manager.get_store.assert_called_with("workspace", "session")


def test_before_sequence_requires_backward_direction(history_client: Any) -> None:
    client, _, _ = history_client
    response = client.get(
        "/api/workspaces/tabs/tab/stream/events",
        params={"view": "conversation", "before_sequence": 10, "limit": 10},
    )
    assert response.status_code == 400
    assert "before_sequence requires direction=backward" in response.json()["detail"]


def test_backward_paging_requires_the_conversation_view(history_client: Any) -> None:
    client, _, _ = history_client
    response = client.get(
        "/api/workspaces/tabs/tab/stream/events",
        params={"direction": "backward", "limit": 10},
    )
    assert response.status_code == 400


def test_conversation_tail_imports_a_legacy_jsonl_once(
    store: AgentStreamStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        store.path.parent.mkdir(parents=True, exist_ok=True)
        legacy = [
            event("turn_started", summary="Question").model_copy(update={"stream_sequence": 0}),
            event("text_delta", text="Answer").model_copy(update={"stream_sequence": 1}),
        ]
        store.path.write_text(
            "".join(item.model_dump_json() + "\n" for item in legacy), encoding="utf-8"
        )
        page = await store.read_conversation_tail(None, 10)
        assert [item.stream_sequence for item in page.events] == [0, 1]

        # The stream row now exists, so a later backward read must answer from it
        # directly. A pre-read existence probe would open a second connection on
        # every page of a stream that retains its legacy JSONL.
        probes: list[int] = []
        original_has_events = AgentStreamStore.has_events

        def counting_has_events(self: AgentStreamStore) -> bool:
            probes.append(1)
            return original_has_events(self)

        monkeypatch.setattr(AgentStreamStore, "has_events", counting_has_events)
        again = await store.read_conversation_tail(None, 10)
        assert [item.stream_sequence for item in again.events] == [0, 1]
        older = await store.read_conversation_tail(again.previous_sequence, 10)
        assert older.events == []
        assert probes == []

    asyncio.run(run())
