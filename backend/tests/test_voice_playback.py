"""Playback credit, interruption and long-answer preservation contracts."""

import asyncio

import pytest

from claude_hub.services.voice import Speech
from claude_hub.services.voice import session as voice_session
from tests.test_voice_mode import FakeBridge, FakeEngine, _event, _has, _session, _stop, _until


async def test_long_pcm_is_complete_and_never_more_than_four_seconds_ahead():
    pcm = b"".join(bytes([index, 0]) * 100 for index in range(75))

    class LongSpeech(FakeEngine):
        def synthesize(self, text):
            return Speech(pcm, 100)

    session, sent = _session(None, poll_seconds=60)
    session.engine = LongSpeech()
    runner = asyncio.create_task(session.run())
    try:
        await session._speak("A long answer")
        await _until(lambda: len(session._unplayed_audio) == 4)
        await asyncio.sleep(0.02)
        assert len([item for item in sent if isinstance(item, bytes)]) == 4
        acknowledged = set()
        while len(acknowledged) < 75:
            await _until(lambda: bool(session._unplayed_audio))
            assert len(session._unplayed_audio) <= 4
            current = min(session._unplayed_audio)
            session.audio_played(current)
            acknowledged.add(current)
        assert b"".join(item for item in sent if isinstance(item, bytes)) == pcm
        assert not _has(sent, "stop_audio") and not _has(sent, "error")
        assert session._audio_drained.is_set()
    finally:
        await _stop(session, runner)


@pytest.mark.parametrize("control", ["interrupt", "disable", "close"])
async def test_control_releases_full_credit_window_and_stale_ack_cannot_release_new_credit(control):
    session, sent = _session(None)
    for _ in range(4):
        assert await session._send_audio(b"\x01\x00", 1, 0)
    blocked = asyncio.create_task(session._send_audio(b"\x02\x00", 1, 0))
    await asyncio.sleep(0.01)
    assert not blocked.done()
    old_ids = set(session._unplayed_audio)
    if control == "interrupt":
        await session.interrupt()
    elif control == "disable":
        await session.set_audio_output(False)
    else:
        session.close()
    assert await asyncio.wait_for(blocked, 1) is False
    assert len([item for item in sent if isinstance(item, bytes)]) == 4
    if control == "close":
        return
    await session.set_audio_output(True)
    assert await session._send_audio(b"\x03\x00", 1, session._speech_epoch)
    pending = set(session._unplayed_audio)
    assert min(pending) > max(old_ids)
    for old_id in [*old_ids, *old_ids, 999999]:
        session.audio_played(old_id)
    assert session._unplayed_audio == pending
    assert session._audio_slots._value == 3
    session.close()


async def test_short_tail_without_ack_times_out_but_typed_delivery_still_works(monkeypatch):
    monkeypatch.setattr(voice_session, "AUDIO_PLAYBACK_TIMEOUT", 0.03)
    session, sent = _session(None, poll_seconds=60)
    runner = asyncio.create_task(session.run())
    try:
        await session._speak("short")
        await _until(lambda: _has(sent, "error"))
        assert _has(sent, "stop_audio")
        assert not session._unplayed_audio
        await session.accept_text("continue working", "after-timeout")
        await _until(lambda: _has(sent, "delivery", call_id="after-timeout", state="queued"))
    finally:
        await _stop(session, runner)


async def test_direct_answer_past_six_thousand_characters_is_not_truncated():
    text = "完整长回答。" * 1100 + "这是最终结尾。"
    bridge = FakeBridge()
    bridge.event_log = [_event(0, "turn_completed", final_text=text)]
    session, sent = _session(None, bridge, poll_seconds=0.01, initial_cursor=-1)
    spoken = []

    class Capture(FakeEngine):
        def synthesize(self, text):
            spoken.append(text)
            return Speech(b"", 24000)

    session.engine = Capture()
    runner = asyncio.create_task(session.run())
    try:
        await _until(lambda: bool(spoken) and spoken[-1].endswith("这是最终结尾。"))
        assert "".join(spoken) == text
        assert all(len(chunk) <= 240 for chunk in spoken)
        assert _has(sent, "reply", text=text)
        assert not _has(sent, "stop_audio")
    finally:
        await _stop(session, runner)


async def test_fast_sentences_coalesce_without_losing_order_or_interrupting():
    session, sent = _session(None)
    sentences = [f"Sentence {index}." for index in range(100)]
    for text in sentences:
        await session._speak(text)
    pending = [session._speech.get_nowait().text for _ in range(session._speech.qsize())]
    assert " ".join(pending) == " ".join(sentences)
    assert not _has(sent, "stop_audio")


def test_speech_chunks_preserve_direct_answer_markers_and_long_unbroken_text():
    text = "Example [[RELAY]] is literal. [[RECALL]] also is literal. " + "x" * 6010
    chunks = voice_session._speech_chunks(text)
    assert "".join(chunks).replace(" ", "") == text.replace(" ", "")
    assert max(map(len, chunks)) <= 240


def test_progressive_chunks_start_with_short_clause_and_keep_short_sentences():
    assert voice_session._speech_chunks("一句简短的回答。") == ["一句简短的回答。"]
    prefix = "这是第一段清楚的说明，"
    text = prefix + "这是第二段补充内容，" * 30
    chunks = voice_session._speech_chunks(text)
    assert len(chunks[0]) <= 48
    assert chunks[0].endswith("，")
    assert all(len(chunk) <= 120 for chunk in chunks[1:])
    assert "".join(chunks) == text
    assert list(map(len, voice_session._speech_chunks("x" * 300))) == [48, 120, 120, 12]
    assert voice_session._speech_chunks("x" * 18 + ":" + "y" * 70)[0] == "x" * 18 + ":"
    assert voice_session._speech_chunks("x," + "y" * 70)[0] == "x," + "y" * 46


@pytest.mark.parametrize("control", ["interrupt", "disable", "close"])
async def test_prefetch_runs_during_playback_and_cleanup_joins_native_thread(control):
    import threading

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    synthesized = []

    class Prefetch(FakeEngine):
        def synthesize(self, text):
            synthesized.append(text)
            if len(synthesized) == 2:
                entered.set()
                try:
                    assert release.wait(3)
                finally:
                    finished.set()
            return Speech(b"\x01\x00" * 12, 1)

    session, sent = _session(None, poll_seconds=60)
    session.engine = Prefetch()
    runner = asyncio.create_task(session.run())
    try:
        await session._speak("x" * 300)
        await _until(lambda: entered.is_set() and len(session._unplayed_audio) == 4)
        assert synthesized == ["x" * 48, "x" * 120]
        assert len([item for item in sent if isinstance(item, bytes)]) == 4
        if control == "interrupt":
            await session.interrupt()
        elif control == "disable":
            await session.set_audio_output(False)
        else:
            session.close()
        runner.cancel()
        await asyncio.sleep(0.02)
        assert not runner.done() and not finished.is_set()
        release.set()
        await _stop(session, runner)
        assert finished.is_set()
        assert len(synthesized) == 2
        assert len([item for item in sent if isinstance(item, bytes)]) == 4
    finally:
        release.set()
        await _stop(session, runner)


async def test_prefetch_failure_keeps_first_audio_and_reports_synthesis_failure():
    calls = []

    class FailSecond(FakeEngine):
        def synthesize(self, text):
            calls.append(text)
            if len(calls) == 2:
                raise RuntimeError("second chunk failed")
            return Speech(b"\x01\x00", 1)

    session, sent = _session(None, poll_seconds=60)
    session.engine = FailSecond()
    runner = asyncio.create_task(session.run())
    try:
        await session._speak("x" * 300)
        await _until(lambda: _has(sent, "error"))
        assert _has(sent, "audio") and len(calls) == 2
        assert _has(sent, "reply", text="x" * 300)
    finally:
        await _stop(session, runner)
