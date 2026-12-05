"""Lifecycle and failure cases for on-demand voice sessions."""

import asyncio
import threading

import pytest

from claude_hub.services.voice.activity import ActivitySnapshot
from claude_hub.services.voice.history import VoiceHistoryStore
from claude_hub.services.voice.inference import speech_inference
from tests.test_voice_mode import FakeBridge, FakeEngine, _event, _has, _session, _stop, _until


async def test_edit_during_companion_generation_blocks_relay_using_actual_tail_anchor():
    generating, release = asyncio.Event(), asyncio.Event()

    class Edited(FakeBridge):
        edited = False
        checked = []

        async def snapshot(self, tab_id):
            return ActivitySnapshot(
                "Latest evidence", False, last_sequence=12, cursor_anchor="tail"
            )

        async def updates(self, tab_id, since, anchor=""):
            yield ActivitySnapshot("Caught up", False, last_sequence=9, cursor_anchor="durable")

        async def matches(self, tab_id, since, anchor):
            self.checked.append((since, anchor))
            return not (self.edited and since == 12)

    async def reply(system, messages):
        generating.set()
        await release.wait()
        yield "I can arrange it.\n[[RELAY]] Deploy the change"

    bridge = Edited()
    session, sent = _session(reply, bridge, poll_seconds=60, audio_output=False)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("Deploy it", "pending-relay")
        await asyncio.wait_for(generating.wait(), 1)
        assert session.companion.worker_cursor == 9
        assert session.companion.worker_anchor == "durable"
        bridge.edited = True
        release.set()
        await _until(lambda: _has(sent, "relay", ok=False))
        assert (12, "tail") in bridge.checked
        assert bridge.relayed == []
        assert session.companion.worker_cursor == -1
        assert session.companion.worker_anchor == ""
        assert any("本次指令未转交" in str(item) for item in sent)
    finally:
        release.set()
        await _stop(session, runner)


async def test_tts_failure_does_not_drop_relay_or_success_receipt(tmp_path):
    class BrokenSpeech(FakeEngine):
        def synthesize(self, text):
            raise RuntimeError("native synthesis unavailable")

    async def reply(system, messages):
        yield "I will arrange that.\n[[RELAY]] Run the complete tests"

    bridge = FakeBridge()
    session, sent = _session(reply, bridge, poll_seconds=60, filler_delay=0)
    store = VoiceHistoryStore(tmp_path)
    session.companion.history = store.load("tab")
    session.engine = BrokenSpeech()
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("Please run tests", "instruction-one")
        await _until(lambda: _has(sent, "relay", ok=True) and _has(sent, "error"))
        assert bridge.relayed == ["Run the complete tests"]
        assert "execution has not been confirmed" in str(store.load("tab").messages())
        assert _has(sent, "reply", text="I will arrange that.")
        assert not any(isinstance(item, bytes) for item in sent)
    finally:
        await _stop(session, runner)


async def test_full_input_queue_rejects_new_request_without_discarding_old_requests():
    session, sent = _session(None)
    for index in range(session.inputs.maxsize):
        await session.accept_text(f"request {index}", f"id-{index}")
    await session.accept_text("retry me", "overflow")
    assert _has(sent, "error", call_id="overflow")
    accepted = [session.inputs.get_nowait() for _ in range(session.inputs.qsize())]
    assert [item.text for item in accepted] == [f"request {index}" for index in range(4)]
    await session.accept_text("retry me", "overflow")
    assert session.inputs.get_nowait().text == "retry me"


async def test_repeated_call_id_does_not_repeat_delivery():
    bridge = FakeBridge()
    session, sent = _session(None, bridge, poll_seconds=60, audio_output=False)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("do this once", "stable-id")
        await _until(lambda: _has(sent, "delivery", state="queued"))
        await session.accept_text("do this once", "stable-id")
        assert bridge.directed == [("do this once", "voice-stable-id")]
        assert session.inputs.empty()
    finally:
        await _stop(session, runner)


async def test_direct_mode_tracks_delivery_and_only_reads_primary_completion():
    bridge = FakeBridge()
    session, sent = _session(None, bridge, poll_seconds=0.01, audio_output=False, initial_cursor=-1)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("run tests", "work")
        await _until(lambda: _has(sent, "delivery", state="queued"))
        bridge.receipts["m1"] = {"message_id": "m1", "state": "completed", "turn_id": "turn-1"}
        bridge.event_log.extend(
            [
                _event(1, "text_delta", "turn-1", text="Tool chatter"),
                _event(
                    2,
                    "turn_completed",
                    "child",
                    assistant_text="Child private result",
                    subagent_thread="child",
                ),
                _event(
                    3,
                    "turn_completed",
                    "turn-1",
                    final_text="The tests passed.",
                    assistant_text="Many tool logs.",
                ),
            ]
        )
        await _until(
            lambda: _has(sent, "reply", text="The tests passed.")
            and _has(sent, "delivery", state="completed")
        )
        assert _has(sent, "reply_start", turn_id="turn-1")
        assert _has(sent, "reply", turn_id="turn-1")
        assert not _has(sent, "reply", text="Child private result")
        assert not _has(sent, "reply", text="Tool chatter")
        assert not any(isinstance(item, bytes) for item in sent)
    finally:
        await _stop(session, runner)


async def test_muted_audio_does_not_initialize_native_segmenter():
    class NoAudio(FakeEngine):
        def segmenter(self):
            pytest.fail("Muted microphone must not initialize native VAD")

    session, sent = _session(None, muted=True)
    session.engine = NoAudio()
    await session.accept_audio(b"\x01\x00" * 800)
    assert session.inputs.empty() and not _has(sent, "vad", speaking=True)


async def test_cancelled_native_inference_keeps_gate_until_thread_finishes():
    entered = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()

    def first_native():
        entered.set()
        assert release.wait(3), "test failed to release native inference"
        return "first"

    def second_native():
        second_entered.set()
        return "second"

    first = asyncio.create_task(speech_inference("test-cancellation", first_native))
    second = None
    try:
        await _until(entered.is_set)
        first.cancel()
        second = asyncio.create_task(speech_inference("test-cancellation", second_native))
        await asyncio.sleep(0.03)
        assert not first.done() and not second_entered.is_set()
        # Cancellation while waiting must not launch a native worker thread.
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        assert not second_entered.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, timeout=1)
        assert (
            await speech_inference("test-cancellation", lambda: "gate reusable") == "gate reusable"
        )
    finally:
        release.set()
        for task in (first, second):
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *(task for task in (first, second) if task is not None), return_exceptions=True
        )


async def test_companion_acknowledges_durable_user_input_before_catchup_failure(tmp_path):
    class BrokenCatchup(FakeBridge):
        async def updates(self, tab_id, since, anchor=""):
            raise RuntimeError("worker history unavailable")
            if False:
                yield

    async def unused(system, messages):
        pytest.fail("No model request is possible when catchup failed")
        yield ""

    session, sent = _session(unused, BrokenCatchup(), poll_seconds=60, audio_output=False)
    store = VoiceHistoryStore(tmp_path)
    session.companion.history = store.load("tab")
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("Remember this accepted decision", "ack-one")
        await _until(lambda: _has(sent, "error", message="worker history unavailable"))
        assert _has(sent, "delivery", state="accepted", call_id="ack-one")
        assert {"role": "user", "text": "Remember this accepted decision"} in store.load(
            "tab"
        ).history_lines()
    finally:
        await _stop(session, runner)


async def test_failed_direct_delivery_can_retry_same_id_and_conflicting_text_is_rejected():
    class Flaky(FakeBridge):
        attempts = 0

        async def direct(self, tab_id, text, call_id):
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("temporary inbox failure")
            return await super().direct(tab_id, text, call_id)

    bridge = Flaky()
    session, sent = _session(None, bridge, poll_seconds=60, audio_output=False)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("retry this", "retry-id")
        await _until(lambda: _has(sent, "delivery", state="failed"))
        await session.accept_text("retry this", "retry-id")
        await _until(lambda: _has(sent, "delivery", state="queued"))
        await session.accept_text("different instruction", "retry-id")
        assert bridge.attempts == 2
        assert _has(sent, "error", call_id="retry-id")
        assert bridge.directed == [("retry this", "voice-retry-id")]
    finally:
        await _stop(session, runner)


async def test_recent_snapshot_does_not_skip_uncaught_worker_events():
    from claude_hub.services.voice import ActivitySnapshot

    class ArrivingEvents(FakeBridge):
        async def updates(self, tab_id, since, anchor=""):
            yield ActivitySnapshot("Complete page through 5", False, last_sequence=5)

        async def snapshot(self, tab_id):
            return ActivitySnapshot("Recent tail through 20", False, last_sequence=20)

    async def reply(system, messages):
        yield "Remembered."

    session, sent = _session(reply, ArrivingEvents(), poll_seconds=60, audio_output=False)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("What changed?", "cursor-check")
        await _until(lambda: _has(sent, "reply", text="Remembered."))
        assert session.companion.worker_cursor == 5
        assert "Recent tail through 20" in str(session.companion.history.messages())
    finally:
        await _stop(session, runner)


async def test_interrupt_ack_cannot_be_followed_by_audio_waiting_on_send_lock():
    entered = asyncio.Event()
    release = asyncio.Event()
    session, sent = _session(None, poll_seconds=60)
    original_send = session._send_json

    async def blocked_state(payload):
        if payload == {"type": "state", "state": "speaking"}:
            entered.set()
            await release.wait()
        await original_send(payload)

    session._send_json = blocked_state
    speaker = asyncio.create_task(session._speak_pending())
    interrupt = None
    try:
        await session._speak("An old sentence.")
        await asyncio.wait_for(entered.wait(), 1)
        interrupt = asyncio.create_task(session.interrupt())
        await asyncio.sleep(0)
        release.set()
        await interrupt
        await asyncio.sleep(0.03)
        assert _has(sent, "stop_audio")
        assert not _has(sent, "audio")
        assert not any(isinstance(item, bytes) for item in sent)
    finally:
        release.set()
        speaker.cancel()
        await asyncio.gather(speaker, return_exceptions=True)
        if interrupt is not None:
            await asyncio.gather(interrupt, return_exceptions=True)


async def test_direct_answer_keeps_its_epoch_when_interrupted_before_audio_enqueue():
    bridge = FakeBridge()
    bridge.event_log = [_event(1, "turn_completed", "answer", final_text="第一句。第二句。")]
    session, sent = _session(None, bridge, poll_seconds=60, initial_cursor=-1)
    original_send = session._send_json
    first_reply = asyncio.Event()
    release_reply = asyncio.Event()

    async def hold_first_reply(payload):
        await original_send(payload)
        if payload.get("type") == "reply" and payload.get("text") == "第一句。第二句。":
            first_reply.set()
            await release_reply.wait()

    session._send_json = hold_first_reply
    watcher = asyncio.create_task(session._watch_worker())
    interrupt = None
    try:
        await asyncio.wait_for(first_reply.wait(), 1)
        interrupt = asyncio.create_task(session.interrupt())
        await asyncio.sleep(0)
        release_reply.set()
        await interrupt
        await _until(lambda: _has(sent, "reply", text="第一句。第二句。"))
        assert session._speech.empty()
    finally:
        release_reply.set()
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        if interrupt is not None:
            await asyncio.gather(interrupt, return_exceptions=True)


@pytest.mark.parametrize("state", ["failed", "cancelled", "uncertain"])
async def test_relay_retry_does_not_report_a_negative_receipt_as_queued(state):
    class ExistingReceipt(FakeBridge):
        async def relay(self, tab_id, text, call_id):
            return {"message_id": "existing", "state": state}

    async def reply(system, messages):
        yield "I will arrange it.\n[[RELAY]] Run tests"

    session, sent = _session(reply, ExistingReceipt(), poll_seconds=60, audio_output=False)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("Run tests", "negative-receipt")
        await _until(lambda: _has(sent, "relay", ok=False))
        assert not _has(sent, "relay", ok=True)
        assert "Delivery was not confirmed" in str(session.companion.history.messages())
        assert f"receipt is {state}" in str(session.companion.history.messages())
    finally:
        await _stop(session, runner)


async def test_dot_yields_only_after_durable_enqueue(monkeypatch):
    from types import SimpleNamespace

    from claude_hub.api import agent_stream, voice
    from claude_hub.api.routes.agent_stream import dispatch, messages
    from claude_hub.models import User

    order = []

    class Inbox:
        fail = False

        async def enqueue(self, *args, **kwargs):
            if self.fail:
                raise RuntimeError("queue unavailable")
            order.append("durable enqueue")
            return SimpleNamespace(model_dump=lambda **kw: {"message_id": "m", "state": "queued"})

        def wake(self):
            order.append("wake existing pump")

    inbox = Inbox()

    async def yield_dot(*args):
        assert order == ["durable enqueue"]
        order.append("yield Dot system turn")

    monkeypatch.setattr(voice, "_require_tab", lambda tab_id: "incarnation")
    monkeypatch.setattr(voice, "_is_dot", lambda tab_id: True)
    monkeypatch.setattr(messages, "get_inbox", lambda: inbox)
    monkeypatch.setattr(agent_stream, "_terminal_tab_session_or_404", lambda tab_id: object())
    monkeypatch.setattr(agent_stream, "_get_tab_tailer_manager", lambda: object())
    monkeypatch.setattr(dispatch, "yield_dot_turn", yield_dot)
    bridge = voice.HubChatBridge(User(open_id="local", name="Local", email="local@example.com"))
    await bridge.direct("dot", "Arrange tests", "one")
    assert order == ["durable enqueue", "yield Dot system turn", "wake existing pump"]
    order.clear()
    await bridge.relay("dot", "Relay tests to Dot", "relay-one")
    assert order == ["durable enqueue", "yield Dot system turn", "wake existing pump"]
    order.clear()
    inbox.fail = True
    with pytest.raises(RuntimeError, match="queue unavailable"):
        await bridge.direct("dot", "Arrange tests", "two")
    assert order == []
    with pytest.raises(RuntimeError, match="queue unavailable"):
        await bridge.relay("dot", "Relay tests to Dot", "relay-two")
    assert order == []


async def test_immediate_direct_enqueue_failure_is_spoken_when_audio_enabled():
    class Unavailable(FakeBridge):
        async def direct(self, tab_id, text, call_id):
            raise RuntimeError("Chat inbox backlog limit reached")

    session, sent = _session(None, Unavailable(), poll_seconds=60)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("请继续工作", "queue-full")
        await _until(lambda: _has(sent, "delivery", state="failed") and _has(sent, "audio"))
        assert any(isinstance(item, bytes) for item in sent)
        assert not _has(sent, "reply")  # Delivery feedback is not the agent's answer.
    finally:
        await _stop(session, runner)


async def test_session_engine_options_work_with_upgraded_and_minimal_engines():
    calls = []

    class Upgraded(FakeEngine):
        def transcribe(self, samples, *, prefer_cpu=False, overlapping=False):
            calls.append(("asr", samples, prefer_cpu, overlapping))
            return "recognized"

        def synthesize(self, text, *, prefer_cpu=False, voice=None, speed=None):
            calls.append(("tts", text, prefer_cpu, voice, speed))
            return super().synthesize(text)

        def backends(self):
            return {"asr": "cuda", "tts": "mps"}

    session, sent = _session(None)
    session.engine = Upgraded()
    await session.set_backend_preference("cpu")
    session.set_voice("custom")
    session.set_speed(1.4)
    assert session._transcribe("samples", overlapping=True) == "recognized"
    session._synthesize("hello")
    assert calls == [("asr", "samples", True, True), ("tts", "hello", True, "custom", 1.4)]
    assert _has(sent, "backends", backends={"asr": "cpu", "tts": "cpu"})
    await session.set_backend_preference("auto")
    assert not session.prefer_cpu
    assert _has(sent, "backends", backends={"asr": "cuda", "tts": "mps"})
    # Minimal test doubles accept no optional arguments, even after controls change.
    session.engine = FakeEngine()
    assert session._transcribe([], overlapping=True) == "进展如何"
    assert session._synthesize("hello").pcm


@pytest.mark.parametrize(
    "speed, expected",
    [(0.1, 0.7), (3, 1.8), (1.2, 1.2), (float("nan"), None), (float("inf"), None)],
)
def test_speed_clamps_finite_values_and_ignores_nonfinite_values(speed, expected):
    session, _ = _session(None)
    session.set_speed(speed)
    assert session.speed == expected
    session.set_speed(1.1)
    session.set_speed(float("nan"))
    assert session.speed == 1.1


async def test_backend_preference_without_backend_probe_uses_cpu_defaults():
    session, sent = _session(None)
    session.engine = object()
    await session.set_backend_preference("auto")
    assert _has(sent, "backends", backends={"asr": "cpu", "tts": "cpu"})


@pytest.mark.parametrize("spoken", [True, False])
async def test_companion_relay_includes_spoken_context_only_for_recognized_input(spoken):
    from claude_hub.services.voice.session import SPOKEN_INPUT_NOTE

    async def reply(system, messages):
        yield "Will arrange it.\n[[RELAY]] Run the tests"

    bridge = FakeBridge()
    session, sent = _session(reply, bridge, poll_seconds=60, audio_output=False)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("Run the tests", "relay-note", spoken=spoken)
        await _until(lambda: _has(sent, "relay", ok=True))
        assert bridge.relayed == [(SPOKEN_INPUT_NOTE if spoken else "") + "Run the tests"]
        assert _has(sent, "relay", ok=True, text="Run the tests")
    finally:
        await _stop(session, runner)


async def test_catchup_does_not_wait_for_compaction_and_runner_joins_it():
    started, ended = asyncio.Event(), asyncio.Event()

    class Catchup(FakeBridge):
        async def updates(self, tab_id, since, anchor=""):
            yield ActivitySnapshot("worker evidence " * 80, False, last_sequence=1)

    async def summarize(system, messages):
        started.set()
        try:
            await asyncio.Event().wait()
            yield "unreachable"
        finally:
            ended.set()

    async def answer(system, messages):
        assert "Progress?" in str(messages)
        assert sum(len(item["content"]) for item in messages) <= 700
        await asyncio.wait_for(started.wait(), 1)
        yield "Current answer."

    session, sent = _session(answer, Catchup(), poll_seconds=60, audio_output=False)
    session.companion._compact_after_chars = 700
    session.companion._summarize_stream = summarize
    for index in range(8):
        session.companion.history.append("user", f"decision {index}" + "x" * 100)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("Progress?", "nonblocking")
        await _until(lambda: _has(sent, "reply", text="Current answer."))
        assert not ended.is_set()
    finally:
        await _stop(session, runner)
    assert ended.is_set()
