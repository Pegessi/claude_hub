"""Voice cursors follow edited Chat branches using the real durable event store."""

import asyncio
import importlib
from unittest.mock import Mock

import pytest

from claude_hub.api import voice as voice_api
from claude_hub.models import AgentStreamEvent, User
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.voice.activity import event_anchor
from claude_hub.services.voice.companion import VoiceCompanion
from claude_hub.services.voice.engine import SpeechEngine
from claude_hub.services.voice.history import VoiceHistoryStore
from claude_hub.services.voice.session import VoiceSession


def _event(kind, turn="turn", **payload):
    return AgentStreamEvent(
        stream_sequence=0,
        session_id="rewrite-session",
        workspace_id="rewrite-workspace",
        tab_id="tab",
        agent_type="claude",
        type=kind,
        turn_id=turn,
        payload=payload,
        created_at="2026-10-23T00:00:00Z",
    )


@pytest.fixture
def stream_pair(tmp_path, monkeypatch):
    workspace_manager = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(workspace_manager, "STATE_ROOT", tmp_path / "streams")
    writer = AgentStreamStore("rewrite-workspace", "rewrite-session")
    readers = []

    def reader(tab_id):
        assert tab_id == "tab"
        store = AgentStreamStore("rewrite-workspace", "rewrite-session")
        assert store.path == writer.path
        readers.append(store)
        return store

    monkeypatch.setattr(voice_api, "_stream_store", reader)
    bridge = voice_api.HubChatBridge(User(open_id="local", name="Local", email="local@test"))
    return writer, bridge, readers


async def _old_branch(writer):
    await writer.append(_event("turn_started", "retained", summary="Keep this request"))
    await writer.append(_event("turn_completed", "retained", final_text="Retained answer."))
    await writer.append(_event("turn_started", "old", summary="Old branch request"))
    await writer.append(_event("turn_completed", "old", final_text="Obsolete success."))
    for index in range(12):
        await writer.append(_event("thinking_delta", "old", text=f"private old {index}"))


async def _rewrite_and_grow(writer):
    before = await writer.count()
    assert await writer.truncate_before(2) == 14
    await writer.append(_event("turn_started", "new", summary="Replacement request"))
    replacement = await writer.append(
        _event("turn_completed", "new", final_text="Replacement answer.")
    )
    for index in range(20):
        await writer.append(
            _event("thinking_delta", "new", text=f"private new {index}: " + "x" * 1000)
        )
    assert await writer.count() > before
    # Edits now rewrite SQLite rows, retaining the same logical JSONL identity.
    assert not writer.path.exists()
    return replacement


async def test_in_place_rewrite_detected_after_file_outgrows_cached_offsets(stream_pair):
    writer, bridge, readers = stream_pair
    await _old_branch(writer)
    # Populate several sparse page offsets in an independently owned reader.
    cursor, anchor = -1, ""
    while cursor < 15:
        _, cursor, anchor, reset = await bridge.events("tab", cursor, anchor, limit=4)
        assert not reset
    cached_reader = readers[-1]
    await _rewrite_and_grow(writer)

    events, cursor, anchor, reset = await bridge.events("tab", cursor, anchor)
    assert (events, cursor, anchor, reset) == ([], -1, "", True)
    assert readers[-1] is not cached_reader
    events, cursor, anchor, reset = await bridge.events("tab", cursor, anchor)
    assert not reset and cursor == 23
    assert anchor == event_anchor(events[-1])
    assert any(event.payload.get("final_text") == "Replacement answer." for event in events)
    assert not any(event.payload.get("final_text") == "Obsolete success." for event in events)


async def test_normal_append_preserves_cursor_identity_without_reset(stream_pair):
    writer, bridge, readers = stream_pair
    first = await writer.append(_event("turn_completed", "first", final_text="First answer."))
    events, cursor, anchor, reset = await bridge.events("tab", -1)
    assert events == [first] and not reset
    second = await writer.append(_event("turn_completed", "second", final_text="Next answer."))
    events, cursor, anchor, reset = await bridge.events("tab", cursor, anchor)
    assert events == [second] and not reset
    assert (cursor, anchor) == (second.stream_sequence, event_anchor(second))
    assert len(readers) == 1
    assert await bridge.events("tab", cursor, anchor) == ([], cursor, anchor, False)


async def test_hidden_raw_events_own_cursor_anchor_without_entering_worker_digest(stream_pair):
    writer, bridge, _ = stream_pair
    await writer.append(_event("turn_started", summary="Visible request"))
    answer = await writer.append(_event("turn_completed", final_text="Visible answer."))
    await writer.append(_event("thinking_delta", text="Private thinking"))
    await writer.append(
        _event("turn_completed", "child", final_text="Child answer", subagent_thread="child")
    )
    hidden = await writer.append(
        _event("turn_completed", "plan", final_text="Plan answer", plan=True)
    )
    updates = [snapshot async for snapshot in bridge.updates("tab", -1)]
    assert len(updates) == 1
    snapshot = updates[0]
    assert (snapshot.last_sequence, snapshot.cursor_anchor) == (
        hidden.stream_sequence,
        event_anchor(hidden),
    )
    assert "Visible answer" in snapshot.digest
    assert all(text not in snapshot.digest for text in ("Private", "Child", "Plan"))
    assert await bridge.matches("tab", snapshot.last_sequence, snapshot.cursor_anchor)
    tail = await bridge.snapshot("tab")
    assert (tail.last_sequence, tail.cursor_anchor) == (
        snapshot.last_sequence,
        snapshot.cursor_anchor,
    )
    assert await bridge.completed_turns("tab", hidden.stream_sequence) == {event_anchor(answer)}


async def test_durable_companion_resets_edited_worker_history_after_reopen(stream_pair, tmp_path):
    writer, bridge, _ = stream_pair
    await _old_branch(writer)

    async def no_model(system, messages):
        pytest.fail("Restoring worker context must not start a model")
        yield ""

    root = tmp_path / "voice-history"
    companion = VoiceCompanion(no_model, history=VoiceHistoryStore(root).load("tab"))
    companion.history.append("user", "Keep the release codename Green Bamboo.")
    async for snapshot in bridge.updates("tab", companion.worker_cursor, companion.worker_anchor):
        companion.observe(snapshot)
    old_cursor, old_anchor = companion.worker_cursor, companion.worker_anchor
    assert old_cursor == 15 and old_anchor

    await _rewrite_and_grow(writer)
    restored = VoiceCompanion(no_model, history=VoiceHistoryStore(root).load("tab"))
    assert (restored.worker_cursor, restored.worker_anchor) == (old_cursor, old_anchor)
    fresh_bridge = voice_api.HubChatBridge(bridge.user)
    updates = fresh_bridge.updates("tab", restored.worker_cursor, restored.worker_anchor)
    try:
        reset = await anext(updates)
        assert reset.history_reset
        restored.observe(reset)
    finally:
        await updates.aclose()

    # A second close immediately after reset must restart from the new branch's beginning.
    restored = VoiceCompanion(no_model, history=VoiceHistoryStore(root).load("tab"))
    assert (restored.worker_cursor, restored.worker_anchor) == (-1, "")
    async for snapshot in fresh_bridge.updates(
        "tab", restored.worker_cursor, restored.worker_anchor
    ):
        restored.observe(snapshot)
    again = VoiceHistoryStore(root).load("tab")
    assert again.worker_cursor == 23
    assert await fresh_bridge.matches("tab", again.worker_cursor, again.worker_anchor)
    reset_index = next(
        index for index, entry in enumerate(again.entries) if entry.kind == "worker history reset"
    )
    assert "are invalid for the current branch" in again.entries[reset_index].text
    current_context = "\n".join(entry.text for entry in again.entries[reset_index + 1 :])
    assert "Replacement answer" in current_context and "Obsolete success" not in current_context
    assert "Obsolete success" not in again.recall("Obsolete")
    assert again.history_lines() == [
        {"role": "user", "text": "Keep the release codename Green Bamboo."}
    ]


async def test_direct_mode_reads_low_sequence_replacement_without_repeating_retained_prefix(
    stream_pair,
):
    writer, bridge, _ = stream_pair
    await _old_branch(writer)
    initial = await bridge.snapshot("tab")
    completed = await bridge.completed_turns("tab", initial.last_sequence)
    sent = []
    first_poll = asyncio.Event()
    replacement_seen = asyncio.Event()
    followup_seen = asyncio.Event()

    async def send_json(payload):
        sent.append(payload)
        if payload["type"] == "worker":
            first_poll.set()
        if payload.get("text") == "Replacement answer.":
            replacement_seen.set()
        if payload.get("text") == "Followup answer.":
            followup_seen.set()

    async def send_bytes(payload):
        pytest.fail("Text-only direct mode cannot synthesize speech")

    session = VoiceSession(
        "tab",
        Mock(spec=SpeechEngine),
        None,
        bridge,
        send_json,
        send_bytes,
        muted=True,
        audio_output=False,
        poll_seconds=0.01,
        initial_cursor=initial.last_sequence,
        initial_anchor=initial.cursor_anchor or "",
        completed_turns=completed,
    )
    runner = asyncio.create_task(session.run())
    try:
        await asyncio.wait_for(first_poll.wait(), timeout=2)
        replacement = await _rewrite_and_grow(writer)
        assert replacement.stream_sequence < initial.last_sequence
        await asyncio.wait_for(replacement_seen.wait(), timeout=2)
        await writer.append(_event("turn_completed", "followup", final_text="Followup answer."))
        await asyncio.wait_for(followup_seen.wait(), timeout=2)
        assert [item["text"] for item in sent if item["type"] == "reply"] == [
            "Replacement answer.",
            "Followup answer.",
        ]
        assert any(item["type"] == "stop_audio" for item in sent)
        assert {item["turn_id"] for item in sent if item["type"] == "reply_start"} == {
            "new",
            "followup",
        }
    finally:
        session.close()
        runner.cancel()
        await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), timeout=2)


async def test_legacy_snapshot_stat_cache_invalidates_and_returns_independent_copies(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    path = tmp_path / "session.jsonl"
    first = _event("turn_completed", final_text="First answer.")
    path.write_text(first.model_dump_json() + "\n")
    bridge = voice_api.HubChatBridge(User(open_id="local", name="Local", email="local@test"))
    monkeypatch.setattr(bridge, "store", lambda tab: SimpleNamespace(path=path))
    original_read = voice_api.read_tail_events
    reads = []

    def read(path):
        reads.append(path)
        return original_read(path)

    monkeypatch.setattr(voice_api, "read_tail_events", read)
    initial = await bridge.snapshot("tab")
    initial.last_sequence = -900
    initial.cursor_anchor = "changed by consumer"
    repeated = await bridge.snapshot("tab")
    assert repeated.last_sequence == 0 and repeated.cursor_anchor == event_anchor(first)
    assert len(reads) == 1
    replacement = _event("turn_completed", final_text="Replacement answer.")
    path.write_text(replacement.model_dump_json() + "\n")
    current = await bridge.snapshot("tab")
    assert "Replacement answer" in current.digest and len(reads) == 2
    assert current.cursor_anchor == event_anchor(replacement)
    path.unlink()
    assert (await bridge.snapshot("tab")).last_sequence == -1
    assert len(reads) == 3
    assert (await bridge.snapshot("tab")).last_sequence == -1
    assert len(reads) == 3


async def test_sqlite_snapshot_cache_refreshes_on_append_and_same_sequence_rewrite(
    stream_pair, monkeypatch
):
    writer, bridge, _ = stream_pair
    first = await writer.append(_event("turn_completed", final_text="First answer."))
    initial = await bridge.snapshot("tab")
    reader = bridge.store("tab")
    original_iter = reader.iter_events
    reads = []

    def iterate(*args, **kwargs):
        reads.append(kwargs)
        return original_iter(*args, **kwargs)

    monkeypatch.setattr(reader, "iter_events", iterate)
    assert (await bridge.snapshot("tab")) == initial
    assert not reads
    second = await writer.append(_event("turn_completed", final_text="Second answer."))
    assert (await bridge.snapshot("tab")).cursor_anchor == event_anchor(second)
    replacement = first.model_copy(update={"payload": {"final_text": "Replacement answer."}})
    await writer.replace_all([replacement, second])
    assert "Replacement answer" in (await bridge.snapshot("tab")).digest
    assert len(reads) == 2


async def test_completed_turns_uses_conversation_paging_and_primary_anchors(
    stream_pair, monkeypatch
):
    writer, bridge, _ = stream_pair
    for index in range(3):
        await writer.append(_event("turn_started", str(index), summary="Request"))
        for _ in range(20):
            await writer.append(_event("text_delta", str(index), text="delta"))
        await writer.append(_event("turn_completed", str(index), final_text="Done"))
    await writer.append(_event("turn_completed", "child", subagent_thread="child"))
    await writer.append(_event("turn_completed", "plan", plan=True))
    page = await writer.read_since(-1, limit=100)
    through = page.events[43].stream_sequence
    expected = {
        event_anchor(event) for event in page.events[:44] if event.type.value == "turn_completed"
    }
    reader = bridge.store("tab")
    monkeypatch.setattr(reader, "read_since", Mock(side_effect=AssertionError("raw deltas read")))
    assert await bridge.completed_turns("tab", through) == expected
