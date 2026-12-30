"""Speech must establish intent before interrupting playback or sending agent input."""

import asyncio
import struct
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from claude_hub.services.voice import session as voice_session
from claude_hub.services.voice.config import VoiceSettings
from claude_hub.services.voice.engine import SherpaSpeechEngine
from claude_hub.services.voice.intent import speech_intent
from tests.test_voice_mode import FakeBridge, FakeEngine, _event, _has, _session, _stop, _until

LOUD = struct.pack("<h", 30000) * 1600
QUIET = b"\x00\x00" * 1600


class RecognizedSpeech(FakeEngine):
    def __init__(self, text):
        self.text = text
        self.recognized = 0

    def transcribe(self, samples):
        self.recognized += 1
        return self.text


@pytest.mark.parametrize(
    "event, expected",
    [
        ("Speech", "停止播报"),
        ("<|Speech|>", "停止播报"),
        ("Speech_Noise", "停止播报"),
        ("<|Speech_Noise|>", "停止播报"),
        ("", "停止播报"),
        ("Music", "停止播报"),
        ("<|BGM|>", "停止播报"),
        ("Cough", ""),
        ("Laughter", ""),
        ("Noise", ""),
    ],
)
def test_audio_event_filter_rejects_non_speech_even_with_decoded_words(
    monkeypatch, event, expected
):
    engine = SherpaSpeechEngine(VoiceSettings(_env_file=None))
    stream = SimpleNamespace(
        result=SimpleNamespace(event=event, text=" 停止播报 "), accept_waveform=Mock()
    )
    recognizer = SimpleNamespace(create_stream=lambda: stream, decode_stream=Mock())
    monkeypatch.setattr(engine, "_recognizer", lambda: recognizer)
    samples = [0.0] * 1600
    recognized = engine.transcribe(samples)
    assert recognized == expected
    assert getattr(recognized, "background", False) == (event in ("Music", "<|BGM|>"))
    stream.accept_waveform.assert_called_once_with(16000, samples)
    recognizer.decode_stream.assert_called_once_with(stream)


@pytest.mark.parametrize(
    "text, expected",
    [("帮我跑一下测试", "confirm"), ("助手帮我跑一下测试", "send"), ("停一下", "stop")],
)
def test_speech_over_background_music_is_treated_as_uncertain(text, expected):
    from claude_hub.services.voice.engine import RecognizedText

    recognized = RecognizedText(text, background=True)
    assert speech_intent(recognized, overlapping=recognized.background) == expected


@pytest.mark.parametrize("text", ["The.", "嗯", "啊。", "I"])
def test_single_filler_word_from_noise_is_never_an_instruction(text):
    assert speech_intent(text, overlapping=False) == "ignore"
    assert speech_intent(text, overlapping=True) == "ignore"


@pytest.mark.parametrize("text", ["好的", "run tests", "停"])
def test_short_real_inputs_still_count(text):
    assert speech_intent(text, overlapping=False) in ("send", "stop")


@pytest.mark.parametrize("text", ["", " ...，。 ", "当前正在运行测试"])
def test_empty_and_recognized_playback_echo_are_ignored(text):
    assert (
        speech_intent(text, overlapping=True, spoken_text="当前正在运行测试，请稍候。") == "ignore"
    )


@pytest.mark.parametrize("text", ["助手，请运行测试", "停一下"])
def test_playback_echo_cannot_become_a_command_or_stop(text):
    assert speech_intent(text, overlapping=True, spoken_text=text) == "ignore"


@pytest.mark.parametrize("text", ["停一下", "暂停", "等等"])
def test_short_stop_excerpt_of_playback_is_an_echo(text):
    assert speech_intent(text, overlapping=True, spoken_text=f"需要时可以说{text}。") == "ignore"


async def _begin_playback(recognized, spoken="当前正在运行测试。"):
    bridge = FakeBridge()
    bridge.event_log = [_event(0, "turn_completed", final_text=spoken)]
    session, sent = _session(None, bridge, poll_seconds=0.01, initial_cursor=-1)
    session.engine = RecognizedSpeech(recognized)
    runner = asyncio.create_task(session.run())
    try:
        await _until(lambda: _has(sent, "audio"))
        await session.set_playback(True)
    except BaseException:
        await _stop(session, runner)
        raise
    return session, bridge, sent, runner


async def _utter(session):
    pytest.importorskip("numpy")
    await session.accept_audio(LOUD)
    await session.accept_audio(QUIET)


async def test_vad_noise_does_not_interrupt_or_suppress_continuing_speech():
    pytest.importorskip("numpy")
    continue_reply = asyncio.Event()

    async def model(system, messages):
        yield "第一句。"
        await continue_reply.wait()
        yield "第二句仍应正常播报。"

    bridge = FakeBridge()
    session, sent = _session(model, bridge, poll_seconds=60, filler_delay=0)
    engine = RecognizedSpeech("")
    session.engine = engine
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("请介绍进度", "progress")
        await _until(lambda: _has(sent, "audio"))
        first_audio = next(
            item for item in sent if isinstance(item, dict) and item["type"] == "audio"
        )
        boundary = len(sent)
        await session.accept_audio(LOUD)
        assert _has(sent[boundary:], "vad", speaking=True)
        assert not _has(sent[boundary:], "stop_audio")
        session.audio_played(first_audio["id"])
        continue_reply.set()
        await _until(lambda: _has(sent[boundary:], "audio"))
        assert _has(sent[boundary:], "reply", text="第二句仍应正常播报。")
        assert any(isinstance(item, bytes) for item in sent[boundary:])
        await session.accept_audio(QUIET)
        await _until(lambda: engine.recognized == 1)
        assert not _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "transcript")
        assert not _has(sent[boundary:], "input_candidate")
        assert bridge.directed == bridge.relayed == []
    finally:
        continue_reply.set()
        await _stop(session, runner)


@pytest.mark.parametrize("text", ["停一下。", "please stop speaking"])
async def test_explicit_stop_only_stops_audio_without_sending_worker_input(text):
    session, bridge, sent, runner = await _begin_playback(text)
    try:
        boundary = len(sent)
        await _utter(session)
        await _until(lambda: _has(sent[boundary:], "reply", text="已停止播报。"))
        assert _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "transcript")
        assert not _has(sent[boundary:], "input_candidate")
        assert not _has(sent[boundary:], "delivery")
        assert bridge.directed == bridge.relayed == []
    finally:
        await _stop(session, runner)


async def test_ambiguous_overlap_requires_confirmation_then_uses_typed_delivery_once():
    pytest.importorskip("numpy")
    text = "把这个改成蓝色"
    session, bridge, sent, runner = await _begin_playback(text)
    try:
        boundary = len(sent)
        await session.accept_audio(LOUD)
        # Playback may finish before VAD closes this utterance. It was still
        # captured during playback and must retain the conservative policy.
        for item in sent:
            if isinstance(item, dict) and item["type"] == "audio":
                session.audio_played(item["id"])
        await session.set_playback(False)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent[boundary:], "input_candidate", text=text))
        assert not _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "transcript")
        assert not _has(sent[boundary:], "delivery")
        assert bridge.directed == bridge.relayed == []

        await session.accept_text(text, "confirmed-input")
        await _until(lambda: _has(sent, "delivery", call_id="confirmed-input", state="queued"))
        assert _has(sent, "transcript", call_id="confirmed-input", text=text)
        await session.accept_text(text, "confirmed-input")
        assert bridge.directed == [(text, "voice-confirmed-input")]
        assert bridge.relayed == []
    finally:
        await _stop(session, runner)


async def test_playback_echo_is_not_candidate_instruction_or_interrupt():
    session, bridge, sent, runner = await _begin_playback("当前正在运行测试")
    try:
        boundary = len(sent)
        await _utter(session)
        await _until(lambda: session.engine.recognized == 1)
        assert not any(
            _has(sent[boundary:], kind)
            for kind in ("input_candidate", "transcript", "delivery", "stop_audio")
        )
        assert bridge.directed == bridge.relayed == []
    finally:
        await _stop(session, runner)


async def test_echo_matches_unplayed_segment_when_synthesis_has_advanced():
    from claude_hub.services.voice import Speech

    first = "助手，请运行测试。" + "甲" * 230
    second = "乙" * 240

    class Segments(RecognizedSpeech):
        synthesized = 0

        def synthesize(self, text):
            self.synthesized += 1
            return Speech(b"\x01\x00" * 24000 * 5, 24000)

    session, sent = _session(None, poll_seconds=60)
    session.engine = Segments("助手，请运行测试")
    runner = asyncio.create_task(session.run())
    try:
        await session._speak(first + second)
        await _until(lambda: len(session._unplayed_audio) == 4)
        session.audio_played(min(session._unplayed_audio))
        await _until(lambda: session.engine.synthesized == 2)
        boundary = len(sent)
        await _utter(session)
        await _until(lambda: session.engine.recognized == 1)
        await asyncio.sleep(0.02)
        assert session.bridge.directed == []
        assert not _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "input_candidate")
    finally:
        await _stop(session, runner)


async def test_last_frame_echo_after_playback_finished_cannot_become_an_idle_instruction():
    session, bridge, sent, runner = await _begin_playback("助手，请运行测试", "助手，请运行测试。")
    try:
        for audio_id in list(session._unplayed_audio):
            session.audio_played(audio_id)
        await session.set_playback(False)
        boundary = len(sent)
        await _utter(session)
        await _until(lambda: session.engine.recognized == 1)
        await asyncio.sleep(0.02)
        assert not _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "input_candidate")
        assert bridge.directed == []
    finally:
        await _stop(session, runner)


@pytest.mark.parametrize("recognized", ["停一下", "助手，请运行测试", "这句话不确定"])
@pytest.mark.parametrize("control", ["interrupt", "mute", "sound_off"])
async def test_late_recognition_cannot_affect_interaction_after_explicit_control(
    recognized, control
):
    started, release = threading.Event(), threading.Event()

    class SlowRecognition(RecognizedSpeech):
        def transcribe(self, samples):
            started.set()
            assert release.wait(2)
            return super().transcribe(samples)

    session, sent = _session(None, poll_seconds=60)
    session.engine = SlowRecognition(recognized)
    runner = asyncio.create_task(session.run())
    try:
        await session._speak("原来的播报")
        await _until(lambda: _has(sent, "audio"))
        await _utter(session)
        await _until(started.is_set)
        if control == "interrupt":
            await session.interrupt()
        elif control == "mute":
            await session.set_muted(True)
        else:
            await session.set_audio_output(False)
            await session.set_audio_output(True)
        for audio_id in list(session._unplayed_audio):
            session.audio_played(audio_id)
        await session._speak("新的播报应该继续")
        boundary = len(sent)
        await _until(lambda: _has(sent[boundary:], "audio"))
        release.set()
        await _until(lambda: session.engine.recognized == 1)
        await asyncio.sleep(0.02)
        assert not _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "input_candidate")
        assert session.bridge.directed == []
    finally:
        release.set()
        await _stop(session, runner)


@pytest.mark.parametrize("recognized", ["停一下", "助手，请运行测试", "这句话不确定"])
async def test_mute_invalidates_recognition_waiting_for_websocket_send_lock(recognized):
    from claude_hub.services.voice import Speech

    class LongSpeech(RecognizedSpeech):
        def synthesize(self, text):
            return Speech(b"\x01\x00" * 24000 * 20, 24000)

    bridge = FakeBridge()
    session, sent = _session(None, bridge, poll_seconds=60)
    session.engine = LongSpeech(recognized)
    runner = asyncio.create_task(session.run())
    mute_task = None
    try:
        await session._speak("当前的长回答应当继续播报。")
        await _until(lambda: len(session._unplayed_audio) == 4)
        original_epoch = session._speech_epoch
        original_pending = set(session._unplayed_audio)
        boundary = len(sent)
        await _utter(session)
        await session._send_lock.acquire()
        await _until(lambda: bool(session._send_lock._waiters))
        generation = session._input_generation
        mute_task = asyncio.create_task(session.set_muted(True))
        await _until(lambda: session._input_generation > generation)
        session._send_lock.release()
        await mute_task
        await asyncio.sleep(0.03)
        assert bridge.directed == []
        assert not _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "input_candidate")
        assert not _has(sent[boundary:], "reply", text="已停止播报。")
        assert session._speech_epoch == original_epoch
        assert session._unplayed_audio == original_pending
        session.audio_played(min(original_pending))
        await _until(lambda: _has(sent[boundary:], "audio", id=5))
    finally:
        if session._send_lock.locked():
            session._send_lock.release()
        if mute_task is not None:
            await mute_task
        await _stop(session, runner)


async def test_stop_is_recognized_while_model_waits_without_cancelling_its_instruction():
    finish_generation = asyncio.Event()
    generation_cancelled = asyncio.Event()

    async def model(system, messages):
        try:
            yield "正在检查测试结果。"
            await finish_generation.wait()
            yield "检查结束，我会安排下一步。\n[[RELAY]] 运行完整测试"
        except asyncio.CancelledError:
            generation_cancelled.set()
            raise

    bridge = FakeBridge()
    session, sent = _session(model, bridge, poll_seconds=60, filler_delay=0)
    session.engine = RecognizedSpeech("停一下")
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("请检查并安排测试", "original-work")
        await _until(lambda: _has(sent, "audio"))
        boundary = len(sent)
        await _utter(session)
        await _until(lambda: _has(sent[boundary:], "stop_audio"))
        assert not finish_generation.is_set()
        assert not generation_cancelled.is_set()
        assert bridge.relayed == bridge.directed == []
        assert not _has(sent[boundary:], "transcript", text="停一下")

        finish_generation.set()
        await _until(lambda: _has(sent[boundary:], "relay", ok=True))
        assert bridge.relayed == ["运行完整测试"]
        assert not generation_cancelled.is_set()
        assert _has(sent[boundary:], "reply", text="检查结束，我会安排下一步。")
        assert not any(isinstance(item, bytes) for item in sent[boundary:])
    finally:
        finish_generation.set()
        await _stop(session, runner)


@pytest.mark.parametrize("text", ["助手，请运行测试", "助授先别合并", "等等，先解释一下"])
async def test_explicit_address_during_playback_delivers_after_recognition(text):
    pytest.importorskip("numpy")
    session, bridge, sent, runner = await _begin_playback(text)
    try:
        boundary = len(sent)
        await session.accept_audio(LOUD)
        assert not _has(sent[boundary:], "stop_audio")
        assert bridge.directed == []
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent[boundary:], "delivery", state="queued"))
        assert _has(sent[boundary:], "stop_audio")
        assert _has(sent[boundary:], "transcript", text=text)
        assert not _has(sent[boundary:], "input_candidate")
        # Recognized speech is labelled for the worker; the panel shows the raw text.
        assert [item[0] for item in bridge.directed] == [voice_session.SPOKEN_INPUT_NOTE + text]
    finally:
        await _stop(session, runner)


SPOKEN = "后端测试已经通过，前端有两个失败。"


@pytest.mark.parametrize(
    "text",
    [
        "停停停",
        "先停一下",
        "你先别说了",
        "嗯，停一下。",
        "暂停一下",
        "别念了",
        "不用说了",
        "打住",
        "等一等",
        "你停一下",
        "好的停",
        "OK stop",
        "Stop stop",
        "hold on",
        "please stop",
    ],
)
def test_natural_stop_phrases_stop_in_any_state(text):
    assert speech_intent(text, overlapping=True, spoken_text=SPOKEN) == "stop"
    assert speech_intent(text, overlapping=False) == "stop"


@pytest.mark.parametrize(
    "text", ["好了好了", "行了行了", "可以了", "够了", "安静", "闭嘴", "shut up", "that's enough"]
)
def test_enough_phrases_stop_only_while_speaking(text):
    assert speech_intent(text, overlapping=True, spoken_text=SPOKEN) == "stop"
    assert speech_intent(text, overlapping=False) == "send"


@pytest.mark.parametrize(
    "text",
    [
        "等一下再合并",
        "先停止部署然后回滚",
        "可以了，那就合并吧",
        "好了，帮我跑测试",
        "请停止当前的数据库迁移任务",
        "我们等等看结果",
        "stop the deployment and roll back",
    ],
)
def test_instructions_containing_stop_words_are_not_playback_stops(text):
    assert speech_intent(text, overlapping=True, spoken_text=SPOKEN) == "confirm"
    assert speech_intent(text, overlapping=False) == "send"


@pytest.mark.parametrize("text", ["够勒。", "够咧。", "好嘞好嘞", "行啦行啦"])
def test_particle_variants_of_enough_stop_while_speaking(text):
    assert speech_intent(text, overlapping=True, spoken_text=SPOKEN) == "stop"


def test_echo_with_particle_variant_is_still_echo():
    assert speech_intent("好啦", overlapping=True, spoken_text="好啦，我们继续。") == "ignore"


def test_implausible_script_is_decoded_again_in_fallback_language(monkeypatch):
    engine = SherpaSpeechEngine(VoiceSettings(_env_file=None))

    def recognizer(text, lang):
        stream = SimpleNamespace(
            result=SimpleNamespace(event="Speech", text=text, lang=lang), accept_waveform=Mock()
        )
        return SimpleNamespace(create_stream=lambda: stream, decode_stream=Mock())

    monkeypatch.setattr(engine, "_recognizer", lambda: recognizer("Goれ.", "en"))
    monkeypatch.setattr(engine, "_fallback_recognizer", lambda: recognizer("够勒。", "zh"))
    assert engine.transcribe([0.0] * 1600) == "够勒。"
    monkeypatch.setattr(engine, "_recognizer", lambda: recognizer("Merge it.", "en"))
    assert engine.transcribe([0.0] * 1600) == "Merge it."


async def test_typed_input_reaches_the_worker_without_speech_label():
    session, sent = _session(None, poll_seconds=60)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("跑一下测试", "typed-1")
        await _until(lambda: _has(sent, "delivery", call_id="typed-1", state="queued"))
        assert [item[0] for item in session.bridge.directed] == ["跑一下测试"]
    finally:
        await _stop(session, runner)


@pytest.mark.parametrize(
    "text", ["是", "好", "行", "对", "不", "yes", "no", "OK", "A", "2", "continue"]
)
def test_one_word_answers_are_not_discarded_as_noise(text):
    assert speech_intent(text, overlapping=False) == "send"
    assert speech_intent(text, overlapping=True, spoken_text="要合并吗？") == "confirm"


def test_assistant_homophone_is_an_address():
    assert speech_intent("助守这个函数怎么写", overlapping=True, spoken_text=SPOKEN) == "send"


async def test_background_music_lyrics_cannot_stop_when_nothing_is_playing():
    pytest.importorskip("numpy")
    from claude_hub.services.voice.engine import RecognizedText

    class Lyrics(RecognizedSpeech):
        def transcribe(self, samples):
            return RecognizedText("等一下", background=True)

    session, sent = _session(None, poll_seconds=60)
    session.engine = Lyrics("")
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "input_candidate", text="等一下"))
        assert not _has(sent, "stop_audio")
        assert not _has(sent, "reply", text="已停止播报。")
    finally:
        await _stop(session, runner)


def test_fallback_decode_is_rejected_when_still_implausible_and_keeps_first_event(monkeypatch):
    engine = SherpaSpeechEngine(VoiceSettings(_env_file=None))

    def recognizer(text, event="Speech"):
        stream = SimpleNamespace(
            result=SimpleNamespace(event=event, text=text), accept_waveform=Mock()
        )
        return SimpleNamespace(create_stream=lambda: stream, decode_stream=Mock())

    monkeypatch.setattr(engine, "_recognizer", lambda: recognizer("こんにちは"))
    monkeypatch.setattr(engine, "_fallback_recognizer", lambda: recognizer("さようなら"))
    assert engine.transcribe([0.0] * 1600) == "こんにちは"
    monkeypatch.setattr(engine, "_recognizer", lambda: recognizer("Goれ", "<|BGM|>"))
    monkeypatch.setattr(engine, "_fallback_recognizer", lambda: recognizer("够了"))
    recognized = engine.transcribe([0.0] * 1600)
    assert recognized == "够了" and recognized.background


@pytest.mark.parametrize(
    "heard, spoken, expected",
    [
        ("我已经把测试用力全部跑通了", "我已经把测试用例全部跑通了", "ignore"),
        ("测试用力全部跑通了", "好的，我已经把测试用例全部跑通了，接下来继续。", "ignore"),
        ("先别改前端代码", "后端测试已经全部通过", "confirm"),
        ("助手，请运行测试", "助手，请运型测试", "send"),
        ("住手，继续改后端", "住首，继续改后端", "send"),
        ("停一下", "停一吓", "stop"),
    ],
    ids=["homophone", "excerpt", "new-speech", "address", "address-homophone", "stop"],
)
def test_fuzzy_echo_preserves_explicit_addresses_and_stop(heard, spoken, expected):
    assert speech_intent(heard, overlapping=True, spoken_text=spoken) == expected
    if expected == "ignore":
        assert speech_intent(heard, overlapping=False, spoken_text=spoken) == "send"


@pytest.mark.parametrize(
    "address",
    [
        "入授，",
        "住手，",
        "嘿，小助手，",
        "喂小助首",
        "你好，小駐守，",
        "不对，",
        "不是这样，",
        "先等等，",
        "慢着！",
        "换个方案，",
    ],
)
def test_recognized_wake_homophones_and_natural_corrections(address):
    assert speech_intent(address + "先别改前端代码", overlapping=True) == "send"


@pytest.mark.parametrize("recognized", ["", "嗯", "这个声音不确定"])
async def test_recognition_announces_transcribing_then_restores_idle_state(recognized):
    entered, release = threading.Event(), threading.Event()

    class SlowRecognition(RecognizedSpeech):
        def transcribe(self, samples):
            entered.set()
            assert release.wait(3)
            return recognized

    session, sent = _session(None, poll_seconds=60)
    session.engine = SlowRecognition(recognized)
    runner = asyncio.create_task(session.run())
    try:
        # Uncertain overlap need not mean the browser is still playing.
        session._utterances.put_nowait(voice_session._Utterance([], overlapping=True))
        await _until(entered.is_set)
        assert _has(sent, "state", state="transcribing")
        release.set()
        await _until(lambda: _has(sent, "state", state="listening"))
        if recognized == "这个声音不确定":
            assert _has(sent, "input_candidate", text=recognized)
        assert not session.inputs.qsize()
    finally:
        release.set()
        await _stop(session, runner)


async def test_flush_queues_final_audio_with_capture_metadata_and_resets_vad():
    class PushToTalk:
        speaking = True

        def flush(self):
            self.speaking = False
            return ["final-audio"]

    session, sent = _session(None)
    session.segmenter = PushToTalk()
    session._user_speaking = True
    session._capture_overlapping = True
    session._capture_spoken_text = "playback context"
    session._capture_generation = 7
    await session.flush_audio()
    item = session._utterances.get_nowait()
    assert (item.samples, item.overlapping, item.spoken_text, item.generation) == (
        "final-audio",
        True,
        "playback context",
        7,
    )
    assert not session._user_speaking and not session._capture_overlapping
    assert session._capture_generation is None and session._capture_spoken_text == ""
    assert _has(sent, "vad", speaking=False)


@pytest.mark.parametrize("disabled", ["muted", "audio", "segmenter"])
async def test_flush_respects_microphone_availability(disabled):
    session, _ = _session(None)
    segmenter = Mock()
    session.segmenter = None if disabled == "segmenter" else segmenter
    session.muted = disabled == "muted"
    session.audio_available = disabled != "audio"
    await session.flush_audio()
    segmenter.flush.assert_not_called()


@pytest.mark.parametrize("control", ["mute", "interrupt"])
async def test_stale_recognition_restores_listening_without_delivering_input(control):
    entered, release = threading.Event(), threading.Event()

    class SlowRecognition(FakeEngine):
        def transcribe(self, samples):
            entered.set()
            assert release.wait(3)
            return "Run the tests"

    session, sent = _session(None, poll_seconds=60)
    session.engine = SlowRecognition()
    runner = asyncio.create_task(session.run())
    try:
        session._utterances.put_nowait(voice_session._Utterance([]))
        await _until(entered.is_set)
        assert session._state == "transcribing"
        if control == "mute":
            await session.set_muted(True)
            assert session._state == "listening"
        else:
            await session.interrupt()
        release.set()
        await _until(lambda: session._state == "listening")
        assert session.inputs.empty()
        assert not _has(sent, "transcript") and not _has(sent, "delivery")
    finally:
        release.set()
        await _stop(session, runner)


def test_goulei_homophone_stops_only_while_overlapping():
    from claude_hub.services.voice.intent import speech_intent

    assert speech_intent("够累。", overlapping=True, spoken_text="正在播报长回复。") == "stop"
    assert speech_intent("够累。", overlapping=False) == "send"


async def test_ptt_flush_followed_by_non_cancelling_mute_delivers_utterance():
    pytest.importorskip("numpy")
    entered, release = threading.Event(), threading.Event()

    class PttEngine(FakeEngine):
        def segmenter(self):
            seg = Mock()
            seg.accept.return_value = []
            seg.speaking = True
            seg.flush.return_value = [[0.1, 0.2]]
            return seg

        def transcribe(self, samples):
            entered.set()
            assert release.wait(3)
            return "请帮我跑一下测试"

    session, sent = _session(None, poll_seconds=60)
    session.engine = PttEngine()
    runner = asyncio.create_task(session.run())
    try:
        await session.set_muted(False)
        await session.accept_audio(b"\x01\x00" * 32)
        await session.flush_audio()
        await _until(entered.is_set)
        await session.set_muted(True, cancel=False)
        release.set()
        await _until(lambda: _has(sent, "delivery", state="queued"))
        assert _has(sent, "transcript", text="请帮我跑一下测试")
    finally:
        release.set()
        await _stop(session, runner)
