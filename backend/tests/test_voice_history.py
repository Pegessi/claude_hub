"""Persistent companion contracts; no speech model, provider or shared runtime."""

import asyncio
import json
import sqlite3
import stat

import httpx
import pytest

from claude_hub.models import AgentStreamEvent
from claude_hub.services.voice.activity import (
    ActivitySnapshot,
    summarize_event_batch,
    summarize_events,
)
from claude_hub.services.voice.companion import COMPACTION_PROMPT, SYSTEM_PROMPT, VoiceCompanion
from claude_hub.services.voice.history import VoiceHistoryStore
from claude_hub.services.voice.llm import LLMEndpoint, VoiceLLMError, stream_reply


async def _answer(system, messages):
    yield "Understood."


async def test_restore_history_and_cursor_in_new_store_without_calling_model(tmp_path):
    store = VoiceHistoryStore(tmp_path / "voice")
    first = VoiceCompanion(_answer, history=store.load("tab-a"))
    snapshot = ActivitySnapshot("Worker checked requirements", False, last_sequence=23)
    assert [chunk async for chunk in first.respond(snapshot, user_text="Preserve the blue design.")]
    second = VoiceCompanion(_answer, history=VoiceHistoryStore(store.root).load("tab-a"))
    assert second.history_lines() == [
        {"role": "user", "text": "Preserve the blue design."},
        {"role": "assistant", "text": "Understood."},
    ]
    assert second.worker_cursor == 23
    assert second.history.worker_digest == snapshot.digest
    assert VoiceHistoryStore(store.root).load("tab-b").messages() == []
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700


def test_worker_cursor_cannot_advance_if_context_commit_fails(tmp_path):
    store = VoiceHistoryStore(tmp_path)
    history = store.load("tab")
    history.observe(ActivitySnapshot("before", False, last_sequence=2))
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "CREATE TRIGGER fail_checkpoint BEFORE UPDATE ON checkpoint "
            "BEGIN SELECT RAISE(ABORT, 'disk failure simulation'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        history.observe(ActivitySnapshot("after", False, last_sequence=7))
    restored = store.load("tab")
    assert restored.worker_cursor == history.worker_cursor == 2
    assert "after" not in str(restored.messages())


async def test_system_and_previous_messages_are_stable_and_duplicate_snapshots_not_repeated(
    tmp_path,
):
    calls = []

    async def answer(system, messages):
        calls.append((system, messages))
        yield "Understood."

    companion = VoiceCompanion(answer, history=VoiceHistoryStore(tmp_path).load("tab"))
    snapshot = ActivitySnapshot("Unchanged worker digest", False, last_sequence=7)
    for question in ("First", "Second", "Third"):
        assert [chunk async for chunk in companion.respond(snapshot, user_text=question)]
    assert all(system == SYSTEM_PROMPT for system, _ in calls)
    assert "Unchanged worker digest" not in calls[0][0]
    assert calls[2][1][: len(calls[1][1])] == calls[1][1]
    assert sum(message["content"].count(snapshot.digest) for message in calls[2][1]) == 1
    companion.observe(ActivitySnapshot(snapshot.digest, False, last_sequence=10))
    assert companion.worker_cursor == 10
    assert len(companion.history.entries) == 7


async def test_early_decisions_survive_long_dialogue_and_compaction_keeps_originals(tmp_path):
    calls = []

    async def model(system, messages):
        calls.append((system, messages))
        if system == COMPACTION_PROMPT:
            assert "Keep the launch date on Monday" in messages[0]["content"]
            yield "User decision #1: Keep the launch date on Monday. Worker validation remains unconfirmed."
        else:
            yield "Acknowledged."

    store = VoiceHistoryStore(tmp_path)
    companion = VoiceCompanion(model, history=store.load("tab"), compact_after_chars=2000)
    companion.history.append("user", "Keep the launch date on Monday.")
    for index in range(30):
        companion.history.append("user", f"Detail {index}: " + "discussion " * 12)
        companion.history.append("assistant", "Still discussing, no work completed.")
    await companion.compact()
    assert len([call for call in calls if call[0] == COMPACTION_PROMPT]) >= 2
    restored = store.load("tab")
    assert "Monday" in restored.messages()[0]["content"]
    assert restored.through_id > 0
    assert len(restored.transcript(limit=500)) == 61
    assert "Keep the launch date on Monday" in restored.recall("Monday")
    assert "independent evidence" in restored.messages()[0]["content"]


async def test_failed_compaction_never_discards_old_messages(tmp_path):
    async def fail(system, messages):
        yield "A partial summary"
        raise VoiceLLMError("truncated")

    store = VoiceHistoryStore(tmp_path)
    companion = VoiceCompanion(fail, history=store.load("tab"), compact_after_chars=1000)
    for index in range(30):
        companion.history.append("user", f"Decision {index}: " + "keep this " * 10)
    with pytest.raises(VoiceLLMError):
        await companion.compact()
    restored = store.load("tab")
    assert restored.through_id == 0 and restored.memory == ""
    assert len(restored.entries) == 30


async def test_relay_receipt_is_durable_and_distinguishes_queuing_from_execution(tmp_path):
    async def relay(system, messages):
        yield "I will arrange that.\n[[RELAY]] Keep the blue design"

    store = VoiceHistoryStore(tmp_path)
    companion = VoiceCompanion(relay, history=store.load("tab"))
    responses = companion.respond(ActivitySnapshot("Idle", False), user_text="Apply blue")
    async for chunk in responses:
        if chunk.kind == "relay":
            companion.record_relay_result(False, "queue unavailable", text=chunk.text)
    text = str(store.load("tab").messages())
    assert "Delivery was not confirmed" in text and "queue unavailable" in text
    companion.record_relay_result(True, text="Retry blue")
    assert "execution has not been confirmed" in str(store.load("tab").messages())
    receipts = [line for line in store.load("tab").history_lines() if line["role"] == "relay"]
    assert [line["ok"] for line in receipts] == [False, True]
    assert "queue unavailable" in receipts[0]["text"]
    assert "Retry blue" in receipts[1]["text"]


async def test_previously_committed_user_input_is_not_appended_twice(tmp_path):
    store = VoiceHistoryStore(tmp_path)
    companion = VoiceCompanion(_answer, history=store.load("tab"))
    companion.history.append("user", "Already accepted instruction")
    _ = [
        chunk
        async for chunk in companion.respond(
            ActivitySnapshot("idle", False),
            user_text="Already accepted instruction",
            user_recorded=True,
        )
    ]
    assert [
        line["text"] for line in store.load("tab").history_lines() if line["role"] == "user"
    ] == ["Already accepted instruction"]


async def test_interrupted_response_does_not_persist_unissued_relay(tmp_path):
    async def relay(system, messages):
        yield "Will arrange it."
        await asyncio.sleep(0)
        yield "[[RELAY]] Deploy now"

    store = VoiceHistoryStore(tmp_path)
    companion = VoiceCompanion(relay, history=store.load("tab"))
    response = companion.respond(ActivitySnapshot("Idle", False), user_text="Deploy")
    assert (await anext(response)).kind == "speech"
    await response.aclose()
    text = str(store.load("tab").messages())
    assert "nothing was relayed" in text and "[[RELAY]]" not in text


async def test_one_recall_reads_compacted_original_without_speaking_directive(tmp_path):
    store = VoiceHistoryStore(tmp_path)
    history = store.load("tab")
    history.append("user", "The exact release codename is Penguin.")
    history.compact("Release discussed, exact details omitted.", history.entries[-1].id)
    calls = []

    async def answer(system, messages):
        calls.append(messages)
        if len(calls) == 1:
            yield "[[RE"
            yield "CALL]] codename"
        else:
            assert "Penguin" in str(messages)
            yield "The release codename is Penguin."

    companion = VoiceCompanion(answer, history=history)
    chunks = [
        chunk
        async for chunk in companion.respond(
            ActivitySnapshot("Idle", False), user_text="What was the release name?"
        )
    ]
    assert len(calls) == 2
    assert [(chunk.kind, chunk.text) for chunk in chunks] == [
        ("speech", "The release codename is Penguin.")
    ]


async def test_recall_can_read_original_worker_event_and_is_bounded():
    calls = []

    async def original(query):
        assert query == "seq:27"
        return "The omitted decision is to postpone release." + " long record" * 1000

    async def answer(system, messages):
        calls.append(messages)
        if len(calls) == 1:
            yield "[[RECALL]] seq:27"
        else:
            assert "postpone release" in str(messages)
            yield "You decided to postpone release."

    companion = VoiceCompanion(answer, recall=original)
    _ = [
        chunk
        async for chunk in companion.respond(
            ActivitySnapshot("[stream #27] decision excerpt", False), user_text="What decision?"
        )
    ]
    assert len(companion.history.entries[-2].text) < 6200


async def test_second_recall_or_combined_controls_cannot_relay():
    for output in ("[[RECALL]] codename", "[[RECALL]] codename [[RELAY]] Deploy"):

        async def answer(system, messages):
            yield output

        companion = VoiceCompanion(answer)
        chunks = []
        with pytest.raises(ValueError):
            async for chunk in companion.respond(
                ActivitySnapshot("Idle", False), user_text="Look up codename"
            ):
                chunks.append(chunk)
        assert all(chunk.kind != "relay" for chunk in chunks)


def _event(sequence, kind, turn, **payload):
    return AgentStreamEvent(
        stream_sequence=sequence,
        session_id="s",
        workspace_id="w",
        tab_id="tab",
        agent_type="claude",
        type=kind,
        turn_id=turn,
        payload=payload,
        created_at="2026-10-23T00:00:00Z",
    )


def test_catchup_preserves_more_than_five_turns_and_filters_subagents():
    events = []
    for turn in range(8):
        events.extend(
            [
                _event(turn * 2, "turn_started", str(turn), summary=f"User decision {turn}"),
                _event(
                    turn * 2 + 1,
                    "turn_completed",
                    str(turn),
                    status="completed",
                    final_text=f"Result {turn}",
                ),
            ]
        )
    events.extend(
        [
            _event(16, "text_delta", "7", text="Child says deployed", subagent_thread="child"),
            _event(17, "text_delta", "7", text="Plan says deployed", plan=True),
        ]
    )
    snapshot = summarize_event_batch(events)
    assert snapshot.last_sequence == 17
    assert "User decision 0" in snapshot.digest and "Result 7" in snapshot.digest
    assert "Child says" not in snapshot.digest and "Plan says" not in snapshot.digest
    current = summarize_events(events)
    assert "Child says" not in current.digest and "Plan says" not in current.digest


def _sse(items):
    return "".join(f"data: {json.dumps(item)}\n\n" for item in items)


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("ending", ["eof", "truncated", "success"])
async def test_complete_stream_required_before_relay(protocol, ending):
    if protocol == "openai":
        items = [{"choices": [{"delta": {"content": "[[RELAY]] Change blue"}}]}]
        if ending != "eof":
            items.append(
                {"choices": [{"finish_reason": "stop" if ending == "success" else "length"}]}
            )
    else:
        items = [
            {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "[[RELAY]] Change blue"},
            }
        ]
        if ending != "eof":
            items.extend(
                [
                    {
                        "type": "message_delta",
                        "delta": {
                            "stop_reason": "end_turn" if ending == "success" else "max_tokens"
                        },
                    },
                    {"type": "message_stop"},
                ]
            )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=_sse(items)))
    endpoint = LLMEndpoint(protocol, "https://test.example", "", "test", "test")
    async with httpx.AsyncClient(transport=transport) as client:

        async def stream(system, messages):
            async for delta in stream_reply(
                endpoint, system, messages, max_tokens=100, timeout=1, client=client
            ):
                yield delta

        companion = VoiceCompanion(stream)
        chunks = []
        if ending == "success":
            chunks = [
                chunk
                async for chunk in companion.respond(
                    ActivitySnapshot("Idle", False), user_text="Change blue"
                )
            ]
            assert chunks[0].kind == "relay"
        else:
            with pytest.raises(VoiceLLMError):
                async for chunk in companion.respond(
                    ActivitySnapshot("Idle", False), user_text="Change blue"
                ):
                    chunks.append(chunk)
            assert all(chunk.kind != "relay" for chunk in chunks)
        assert not client.is_closed


async def test_cache_is_explicit_opt_in_and_shared_client_remains_open():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        assert request.extensions["timeout"]["read"] == 2
        return httpx.Response(
            200,
            text=_sse(
                [
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                    {"type": "message_stop"},
                ]
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for enabled in (False, True):
            _ = [
                chunk
                async for chunk in stream_reply(
                    LLMEndpoint("anthropic", "https://test.example", "", "test", "test"),
                    "system",
                    [{"role": "user", "content": "hello"}],
                    max_tokens=100,
                    timeout=2,
                    client=client,
                    prompt_cache=enabled,
                )
            ]
        assert not client.is_closed
    assert "cache_control" not in bodies[0]
    assert bodies[1]["cache_control"] == {"type": "ephemeral"}


def test_cursor_anchor_distinguishes_reused_sequence_and_survives_restore(tmp_path):
    from claude_hub.services.voice.activity import event_anchor

    original = _event(7, "turn_completed", "turn", final_text="Original worker conclusion")
    rewritten = original.model_copy(update={"payload": {"final_text": "Edited worker conclusion"}})
    anchor = event_anchor(original)
    assert anchor == event_anchor(AgentStreamEvent.model_validate_json(original.model_dump_json()))
    assert anchor != event_anchor(rewritten)
    store = VoiceHistoryStore(tmp_path)
    history = store.load("tab")
    history.observe(ActivitySnapshot("original", False, last_sequence=7, cursor_anchor=anchor))
    restored = store.load("tab")
    assert restored.worker_cursor == 7 and restored.worker_anchor == anchor
    # Old callers that do not supply an anchor cannot erase a known identity.
    restored.observe(ActivitySnapshot("original", False, last_sequence=7))
    assert store.load("tab").worker_anchor == anchor


def test_legacy_history_checkpoint_migrates_without_losing_memory(tmp_path):
    store = VoiceHistoryStore(tmp_path)
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "CREATE TABLE checkpoint (tab_id TEXT PRIMARY KEY, memory TEXT NOT NULL DEFAULT '', through_id INTEGER NOT NULL DEFAULT 0, worker_cursor INTEGER NOT NULL DEFAULT -1, worker_digest TEXT NOT NULL DEFAULT '', worker_state TEXT NOT NULL DEFAULT '')"
        )
        connection.execute(
            "INSERT INTO checkpoint(tab_id, memory, worker_cursor) VALUES ('tab', 'User decided to keep Chinese acceptance.', 17)"
        )
    history = store.load("tab")
    assert history.worker_cursor == 17 and history.worker_anchor == ""
    assert history.memory == "User decided to keep Chinese acceptance."
    history.observe(
        ActivitySnapshot("updated", False, last_sequence=18, cursor_anchor="new-anchor")
    )
    assert store.load("tab").worker_anchor == "new-anchor"


def test_history_rewrite_rewinds_atomically_and_invalidates_old_worker_claims(tmp_path):
    store = VoiceHistoryStore(tmp_path)
    history = store.load("tab")
    history.append("user", "Keep the release name Bamboo.")
    history.observe(
        ActivitySnapshot(
            "obsolete-worker-result: deployed", False, last_sequence=99, cursor_anchor="old"
        )
    )
    history.append("history lookup", "obsolete-worker-result from an earlier source lookup")
    reset = ActivitySnapshot(
        "Reload the edited worker branch", False, last_sequence=-1, history_reset=True
    )
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "CREATE TRIGGER fail_reset BEFORE UPDATE ON checkpoint BEGIN SELECT RAISE(ABORT, 'simulated failed write'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        history.observe(reset)
    failed = store.load("tab")
    assert failed.worker_cursor == history.worker_cursor == 99
    assert failed.worker_anchor == history.worker_anchor == "old"
    assert not any(entry.kind == "worker history reset" for entry in failed.entries)
    with sqlite3.connect(store.path) as connection:
        connection.execute("DROP TRIGGER fail_reset")
    history.observe(reset)
    restored = store.load("tab")
    assert restored.worker_cursor == -1 and restored.worker_anchor == ""
    assert "including those in derived memory, are invalid" in str(restored.messages())
    assert "Bamboo" in restored.recall("Bamboo")
    assert "obsolete-worker-result" not in restored.recall("obsolete-worker-result")
    # The archive is retained for audit; only current-context retrieval excludes it.
    assert any("obsolete-worker-result" in entry.text for entry in restored.transcript(limit=100))
    restored.observe(
        ActivitySnapshot(
            "New branch is awaiting tests", False, last_sequence=2, cursor_anchor="new"
        )
    )
    new_branch = store.load("tab")
    assert new_branch.worker_cursor == 2 and new_branch.worker_anchor == "new"


def test_reset_notification_is_written_even_when_digest_and_cursor_are_unchanged(tmp_path):
    store = VoiceHistoryStore(tmp_path)
    history = store.load("tab")
    history.observe(ActivitySnapshot("idle", False))
    history.observe(ActivitySnapshot("idle", False, history_reset=True))
    assert [entry.kind for entry in store.load("tab").entries] == [
        "worker update",
        "worker history reset",
    ]


def test_bounded_prompt_preserves_memory_newest_input_and_full_original_history():
    companion = VoiceCompanion(_answer, compact_after_chars=800)
    companion.history.memory = "Keep the blue design."
    for index in range(20):
        companion.history.append("user", f"old decision {index}: " + "x" * 100)
    companion.history.append("user", "Newest request: inspect the tests")
    original = list(companion.history.entries)
    messages = companion._prompt_messages()
    assert sum(len(message["content"]) for message in messages) <= 800
    assert "Keep the blue design" in str(messages)
    assert "[[RECALL]]" in str(messages)
    assert messages[-1]["content"] == "Newest request: inspect the tests"
    assert companion.history.entries == original
    assert companion.history.memory == "Keep the blue design."
    assert companion.history.through_id == 0


async def test_reply_does_not_wait_for_compaction_and_aclose_joins_summary(tmp_path):
    started, cancelled = asyncio.Event(), asyncio.Event()
    observed = []

    async def summarize(system, messages):
        started.set()
        try:
            await asyncio.Event().wait()
            yield "unreachable"
        finally:
            cancelled.set()

    async def answer(system, messages):
        observed.extend(messages)
        await asyncio.wait_for(started.wait(), 1)
        yield "Reply arrives immediately."

    history = VoiceHistoryStore(tmp_path).load("tab")
    companion = VoiceCompanion(
        answer, history=history, compact_after_chars=800, summarize_stream=summarize
    )
    for index in range(20):
        history.append("user", f"decision {index}: " + "x" * 100)
    response = companion.respond(ActivitySnapshot("idle", False), user_text="Answer now")
    try:
        chunk = await asyncio.wait_for(anext(response), 1)
        assert chunk.text == "Reply arrives immediately."
        assert sum(len(item["content"]) for item in observed) <= 800
        assert not cancelled.is_set() and history.through_id == 0
        task = companion._compact_task
        companion.schedule_compact()
        assert companion._compact_task is task
    finally:
        await response.aclose()
        await companion.aclose()
    assert cancelled.is_set() and task.done()
    assert len(VoiceHistoryStore(tmp_path).load("tab").entries) == 23
    companion.schedule_compact()
    assert companion._compact_task is task


async def test_direct_compaction_calls_are_serialized():
    started, release = asyncio.Event(), asyncio.Event()
    active = 0
    peak = 0

    async def summarize(system, messages):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.set()
        try:
            await release.wait()
            yield "Concise memory."
        finally:
            active -= 1

    companion = VoiceCompanion(_answer, compact_after_chars=800, summarize_stream=summarize)
    for index in range(20):
        companion.history.append("user", f"decision {index}" + "x" * 80)
    first = asyncio.create_task(companion.compact())
    second = asyncio.create_task(companion.compact())
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not first.done() and not second.done()
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 1)
        assert peak == 1 and companion.history.through_id > 0
    finally:
        release.set()
        await asyncio.gather(first, second)
        await companion.aclose()


def test_bounded_prompt_keeps_request_recorded_before_large_worker_catchup():
    companion = VoiceCompanion(_answer, compact_after_chars=800)
    companion.history.memory = "Earlier decisions."
    companion.history.append("user", "Inspect the deployment tests before changing anything.")
    companion.history.append("worker update", "large later worker update " * 400)
    original = list(companion.history.entries)
    messages = companion._prompt_messages()
    assert sum(len(item["content"]) for item in messages) <= 800
    assert "Inspect the deployment tests before changing anything." in str(messages)
    assert "worker update; not a new instruction" in str(messages)
    assert companion.history.entries == original


async def test_compaction_finishing_during_catchup_keeps_current_request_verbatim():
    async def summarize(system, messages):
        yield "Earlier discussion summarized."

    companion = VoiceCompanion(_answer, compact_after_chars=800, summarize_stream=summarize)
    for index in range(10):
        companion.history.append("user", f"Earlier decision {index}" + "x" * 100)
    request = "Inspect deployment tests before changing anything."
    companion.history.append("user", request)
    companion.history.append("worker update", "later catch-up " * 1000)
    await companion.compact()
    assert companion.history.through_id > 0
    assert any(entry.text == request for entry in companion.history.entries)
    assert request in str(companion._prompt_messages())
