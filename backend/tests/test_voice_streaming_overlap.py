"""End-to-end streaming narration, cross-sentence overlap, and SSE TTS pipeline tests."""

import asyncio
import base64
import json
import threading

import httpx
import pytest

from claude_hub.api import voice as voice_api
from claude_hub.services.voice import HybridSpeechEngine, Speech, VoiceSettings
from claude_hub.services.voice import session as voice_session
from tests.test_voice_mode import (
    FakeBridge,
    FakeEngine,
    _event,
    _has,
    _session,
    _stop,
    _ticket,
    _until,
    voice_app,
)
from tests.test_voice_service import LocalEngine


async def test_direct_mode_streams_text_deltas_before_turn_completed_without_repeating():
    bridge = FakeBridge()
    session, sent = _session(None, bridge, poll_seconds=0.01, initial_cursor=-1)
    spoken = []

    class TrackingEngine(FakeEngine):
        def synthesize(self, text):
            spoken.append(text)
            return Speech(b"\x01\x00" * 4, 24000)

    session.engine = TrackingEngine()
    await session.state("listening")
    runner = asyncio.create_task(session.run())
    try:
        bridge.event_log.extend(
            [
                _event(1, "turn_started", "stream-turn", summary="Check voice pipeline"),
                _event(
                    2,
                    "text_delta",
                    "child-turn",
                    text="Subagent internal monologue should never be spoken.",
                    subagent_thread="child",
                ),
                _event(
                    3,
                    "text_delta",
                    "stream-turn",
                    text="Hidden plan text should never be spoken.",
                    plan=True,
                ),
                _event(
                    4,
                    "text_delta",
                    "stream-turn",
                    text="我已经仔细检查并定位到了语音等待延迟的根因，接下来",
                ),
                _event(
                    5,
                    "text_delta",
                    "stream-turn",
                    text="正在启用增量流式播报。\n```python\nx = 42\n```\n最后一步马上完成",
                ),
            ]
        )
        # Before TURN_COMPLETED even arrives, clauses must already be spoken!
        await _until(lambda: len(spoken) >= 3)
        assert spoken == [
            "我已经仔细检查并定位到了语音等待延迟的根因，",
            "接下来正在启用增量流式播报。",
            "（代码见聊天记录）。",
        ]
        assert _has(sent, "reply_start", turn_id="stream-turn")
        assert _has(sent, "state", state="speaking")

        # Drain unplayed frames so remaining speech continues smoothly.
        for audio_id in list(session._unplayed_audio):
            session.audio_played(audio_id)

        # Now TURN_COMPLETED arrives with full final_text + Goal control tags + trailing suffix!
        full_text = (
            "我已经仔细检查并定位到了语音等待延迟的根因，接下来"
            "正在启用增量流式播报。\n```python\nx = 42\n```\n"
            "最后一步马上完成，全部测试已通过。\n"
            '<goal-checkpoint>{"verified_progress":["stream"],"remaining":[]}</goal-checkpoint>\n'
            '<goal-status state="complete">All green</goal-status>'
        )
        bridge.event_log.append(_event(6, "turn_completed", "stream-turn", final_text=full_text))
        await _until(lambda: len(spoken) == 4)
        await asyncio.sleep(0.03)
        # Already-spoken clauses are NEVER repeated, and Goal tags are NEVER spoken!
        assert spoken == [
            "我已经仔细检查并定位到了语音等待延迟的根因，",
            "接下来正在启用增量流式播报。",
            "（代码见聊天记录）。",
            "最后一步马上完成，全部测试已通过。",
        ]
        reply_starts = [m for m in sent if isinstance(m, dict) and m.get("type") == "reply_start"]
        assert len(reply_starts) == 1 and reply_starts[0]["turn_id"] == "stream-turn"
    finally:
        await _stop(session, runner)


async def test_direct_mode_mid_turn_interrupt_silences_rest_of_turn_but_allows_next_turn():
    bridge = FakeBridge()
    session, sent = _session(None, bridge, poll_seconds=0.01, initial_cursor=-1)
    spoken = []

    class TrackingEngine(FakeEngine):
        def synthesize(self, text):
            spoken.append(text)
            return Speech(b"\x01\x00" * 4, 24000)

    session.engine = TrackingEngine()
    runner = asyncio.create_task(session.run())
    try:
        bridge.event_log.extend(
            [
                _event(1, "turn_started", "turn-a", summary="First request"),
                _event(2, "text_delta", "turn-a", text="第一句已经开始正常播报了。"),
            ]
        )
        await _until(lambda: spoken == ["第一句已经开始正常播报了。"])
        # User interrupts mid-turn!
        await session.interrupt()
        boundary = len(sent)

        # Remaining TEXT_DELTAs and TURN_COMPLETED of turn-a must NOT resume speaking!
        bridge.event_log.extend(
            [
                _event(3, "text_delta", "turn-a", text="被打断后的同一轮剩余句子绝不能突然开口。"),
                _event(
                    4,
                    "turn_completed",
                    "turn-a",
                    final_text="第一句已经开始正常播报了。被打断后的同一轮剩余句子绝不能突然开口。",
                ),
            ]
        )
        await asyncio.sleep(0.05)
        assert spoken == ["第一句已经开始正常播报了。"]
        assert not _has(sent[boundary:], "reply")
        assert not any(isinstance(m, bytes) for m in sent[boundary:])

        # Next new turn speaks normally!
        bridge.event_log.extend(
            [
                _event(5, "turn_started", "turn-b", summary="Second request"),
                _event(6, "text_delta", "turn-b", text="新一轮的回答恢复正常播报。"),
                _event(7, "turn_completed", "turn-b", final_text="新一轮的回答恢复正常播报。"),
            ]
        )
        await _until(lambda: "新一轮的回答恢复正常播报。" in spoken)
        assert spoken == ["第一句已经开始正常播报了。", "新一轮的回答恢复正常播报。"]
    finally:
        await _stop(session, runner)


async def test_direct_mode_fallback_strips_goal_blocks_when_only_turn_completed_arrives():
    bridge = FakeBridge()
    bridge.event_log = [
        _event(
            1,
            "turn_completed",
            "only-final",
            final_text=(
                "任务已完成。\n"
                '<goal-checkpoint>{"remaining": []}</goal-checkpoint>\n'
                '<goal-status state="complete">Verified</goal-status>'
            ),
        )
    ]
    session, sent = _session(None, bridge, poll_seconds=0.01, audio_output=False, initial_cursor=-1)
    runner = asyncio.create_task(session.run())
    try:
        await _until(lambda: _has(sent, "reply", text="任务已完成。"))
        replies = [m["text"] for m in sent if isinstance(m, dict) and m.get("type") == "reply"]
        assert replies == ["任务已完成。"]
    finally:
        await _stop(session, runner)


async def test_direct_mode_history_reset_clears_partial_streaming_narrator():
    class ResettingBridge(FakeBridge):
        should_reset = False

        async def events(self, tab_id, since, anchor=""):
            if self.should_reset:
                self.should_reset = False
                return [], -1, "", True
            return await super().events(tab_id, since, anchor)

    bridge = ResettingBridge()
    session, sent = _session(None, bridge, poll_seconds=0.01, audio_output=False, initial_cursor=-1)
    runner = asyncio.create_task(session.run())
    try:
        bridge.event_log.extend(
            [
                _event(1, "turn_started", "old-turn"),
                _event(2, "text_delta", "old-turn", text="半句旧分支残余"),
            ]
        )
        await asyncio.sleep(0.04)
        bridge.event_log = [
            _event(1, "turn_started", "new-turn"),
            _event(2, "text_delta", "new-turn", text="新分支完整句子。"),
            _event(3, "turn_completed", "new-turn", final_text="新分支完整句子。"),
        ]
        bridge.should_reset = True
        await _until(lambda: _has(sent, "reply", text="新分支完整句子。"))
        replies = [m["text"] for m in sent if isinstance(m, dict) and m.get("type") == "reply"]
        assert replies == ["新分支完整句子。"]
    finally:
        await _stop(session, runner)


async def test_cross_sentence_overlap_synthesizes_sentence_two_before_sentence_one_ack():
    synthesized = []

    class OverlapEngine(FakeEngine):
        def synthesize(self, text):
            synthesized.append(text)
            return Speech(b"\x02\x00" * 100, 100)  # 1 frame (1.0s) per sentence

    session, sent = _session(None, poll_seconds=60)
    session.engine = OverlapEngine()
    runner = asyncio.create_task(session.run())
    try:
        # Enqueue sentence 1 and sentence 2 back-to-back without acknowledging audio_played!
        await session._speak("第一句先播。")
        await session._speak("第二句紧跟。")
        await _until(lambda: synthesized == ["第一句先播。", "第二句紧跟。"])
        await _until(lambda: len(session._unplayed_audio) == 2)
        # Also verify sentence 3 arriving while _speak_pending is waiting on _unplayed_audio
        # wakes _speak_pending immediately via _speech_queued without waiting for audio_played!
        await asyncio.sleep(0.02)
        await session._speak("第三句唤醒。")
        await _until(lambda: synthesized == ["第一句先播。", "第二句紧跟。", "第三句唤醒。"])
        await _until(lambda: len(session._unplayed_audio) == 3)
        for audio_id in list(session._unplayed_audio):
            session.audio_played(audio_id)
        assert session._audio_drained.is_set()
    finally:
        await _stop(session, runner)


async def test_stalled_playback_still_times_out_even_when_new_sentence_wakes_wait(monkeypatch):
    monkeypatch.setattr(voice_session, "AUDIO_PLAYBACK_TIMEOUT", 0.06)
    session, sent = _session(None, poll_seconds=60)
    runner = asyncio.create_task(session.run())
    try:
        await session._speak("第一句卡住。")
        await _until(lambda: len(session._unplayed_audio) == 1)
        await asyncio.sleep(0.03)
        # Wake the wait midway with a second sentence while browser still never ACKs!
        await session._speak("第二句到来。")
        await _until(lambda: _has(sent, "error"))
        assert _has(sent, "stop_audio")
        assert not session._unplayed_audio
    finally:
        await _stop(session, runner)


async def test_session_streams_intra_sentence_sse_deltas_before_tts_completes_and_interrupts_cleanly():
    first_delta_sent = threading.Event()
    release_rest = threading.Event()
    stream_closed = threading.Event()

    class BlockingSSEStream(httpx.SyncByteStream):
        def __iter__(self):
            chunk1 = base64.b64encode(b"\x05\x00" * 3000).decode("ascii")
            yield (
                "event: speech.audio.delta\n"
                f'data: {{"type":"speech.audio.delta","audio":"{chunk1}"}}\n\n'
            ).encode("utf-8")
            first_delta_sent.set()
            release_rest.wait(timeout=3.0)
            for _ in range(6):
                chunk_more = base64.b64encode(b"\x06\x00" * 24000).decode("ascii")
                yield (
                    "event: speech.audio.delta\n"
                    f'data: {{"type":"speech.audio.delta","audio":"{chunk_more}"}}\n\n'
                ).encode("utf-8")
            yield b"event: speech.audio.done\ndata: [DONE]\n\n"

        def close(self) -> None:
            stream_closed.set()

    def transport_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"device": "cuda:0"})
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=BlockingSSEStream(),
        )

    engine = HybridSpeechEngine(
        VoiceSettings(_env_file=None, tts_service_url="http://tts.local"),
        local=LocalEngine(),
        transport=httpx.MockTransport(transport_handler),
    )
    session, sent = _session(None, poll_seconds=60)
    session.engine = engine
    runner = asyncio.create_task(session.run())
    try:
        await session._speak(
            "这是一句很长的流式语音合成句子，首包应当在整句生成完之前立刻到达客户端。"
        )
        # Audio bytes must arrive at WebSocket BEFORE release_rest is set!
        await _until(lambda: any(isinstance(m, bytes) for m in sent))
        assert first_delta_sent.is_set() and not release_rest.is_set()

        # Now let the producer fill the bounded queue and credit window, then interrupt!
        release_rest.set()
        await asyncio.sleep(0.02)
        await session.interrupt()
        assert _has(sent, "stop_audio")
        await _until(stream_closed.is_set)
    finally:
        release_rest.set()
        await _stop(session, runner)


def test_direct_mode_websocket_uses_fast_poll_interval(voice_app, monkeypatch):
    client, _ = voice_app
    seen_polls = []
    original_init = voice_api.VoiceSession.__init__

    def capture_init(self, *args, **kwargs):
        seen_polls.append(kwargs.get("poll_seconds"))
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(voice_api.VoiceSession, "__init__", capture_init)
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={_ticket(client)}") as ws:
        assert ws.receive_json()["mode"] == "direct"
    assert seen_polls == [0.15]
