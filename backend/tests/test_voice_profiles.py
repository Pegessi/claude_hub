"""Cloned voice profiles, voice-drift guard and per-session voice selection."""

import asyncio
import json
import wave

import httpx
import pytest

from claude_hub.services.voice import (
    HybridSpeechEngine,
    Speech,
    VoiceSettings,
    load_profiles,
)
from claude_hub.services.voice import service as voice_service
from tests.test_voice_mode import FakeEngine, _has, _session, _stop, _until
from tests.test_voice_service import FakeService, LocalEngine


def _profile(root, name, *, text="你好，我是测试音色。", channels=1, meta=True):
    directory = root / name
    directory.mkdir(parents=True)
    with wave.open(str(directory / "ref.wav"), "wb") as clip:
        clip.setnchannels(channels)
        clip.setsampwidth(2)
        clip.setframerate(24000)
        clip.writeframes(b"\x00\x01" * 2400 * channels)
    if meta:
        (directory / "profile.json").write_text(
            json.dumps({"label": name.upper(), "ref_text": text})
        )


def test_load_profiles_skips_invalid_entries(tmp_path):
    _profile(tmp_path, "fairy_c")
    _profile(tmp_path, "stereo", channels=2)
    _profile(tmp_path, "no_meta", meta=False)
    _profile(tmp_path, "bad name!")
    profiles = load_profiles(tmp_path)
    assert list(profiles) == ["fairy_c"]
    assert profiles["fairy_c"].label == "FAIRY_C"
    assert profiles["fairy_c"].ref_audio_url.startswith("data:audio/wav;base64,")
    assert load_profiles(tmp_path / "missing") == {}


def test_load_profiles_orders_by_priority_and_applies_fairy_comms_fx(tmp_path):
    np = pytest.importorskip("numpy")
    _profile(tmp_path, "fairy_d")
    _profile(tmp_path, "zzz_fairy")
    (tmp_path / "zzz_fairy" / "profile.json").write_text(
        json.dumps(
            {
                "label": "Fairy · Ⅲ型总序AI",
                "ref_text": "系统检索完毕。",
                "fx": "fairy_comms",
                "order": 1,
            }
        ),
        encoding="utf-8",
    )
    profiles = load_profiles(tmp_path)
    assert list(profiles) == ["zzz_fairy", "fairy_d"]
    assert profiles["zzz_fairy"].fx == "fairy_comms"
    assert profiles["fairy_d"].fx is None

    # Verify fairy_comms FX preserves PCM16 byte framing and lifts 4kHz presence vs 60Hz rumble.
    sr = 24000
    t = np.arange(sr // 2, dtype=np.float32) / sr
    wave_mix = 0.35 * np.sin(2 * np.pi * 65.0 * t) + 0.35 * np.sin(2 * np.pi * 4200.0 * t)
    raw_pcm = (wave_mix * 32767.0).astype("<i2").tobytes()
    processed = profiles["zzz_fairy"].apply_fx(raw_pcm + b"\x7f", sr)
    assert len(processed) == len(raw_pcm)
    assert profiles["fairy_d"].apply_fx(raw_pcm, sr) == raw_pcm

    in_spec = np.abs(np.fft.rfft(np.frombuffer(raw_pcm, dtype="<i2").astype(np.float32)))
    out_spec = np.abs(np.fft.rfft(np.frombuffer(processed, dtype="<i2").astype(np.float32)))
    freqs = np.fft.rfftfreq(len(t), 1.0 / sr)
    low_bin = int(np.argmin(np.abs(freqs - 65.0)))
    pres_bin = int(np.argmin(np.abs(freqs - 4200.0)))
    assert (out_spec[pres_bin] / (out_spec[low_bin] + 1e-6)) > (
        in_spec[pres_bin] / (in_spec[low_bin] + 1e-6)
    ) * 1.4


def test_fairy_mechanical_presets_flatten_pitch_swing_and_preserve_framing(tmp_path):
    np = pytest.importorskip("numpy")
    from claude_hub.services.voice.profiles import FAIRY_FX_PRESETS, apply_profile_fx

    sr = 24000
    t = np.arange(int(sr * 1.1), dtype=np.float32) / sr
    # Synthetic expressive harmonic voice with wide pitch swing (185 -> 305 -> 165 Hz)
    # and uneven loudness envelope (mimicking human stress bounce).
    f0_curve = 225.0 + 65.0 * np.sin(2.0 * np.pi * 1.2 * t)
    phase = np.cumsum(2.0 * np.pi * f0_curve / sr)
    env = 0.25 + 0.55 * (0.5 + 0.5 * np.sin(2.0 * np.pi * 3.0 * t))
    voiced = env * (0.55 * np.sin(phase) + 0.30 * np.sin(2.0 * phase) + 0.15 * np.sin(3.0 * phase))
    raw_pcm = (np.clip(voiced, -0.95, 0.95) * 32767.0).astype("<i2").tobytes()

    for fx_name in FAIRY_FX_PRESETS:
        out_pcm = apply_profile_fx(raw_pcm + b"\x55", sr, fx_name)
        assert len(out_pcm) == len(raw_pcm)
        assert out_pcm != raw_pcm
        out_f = np.frombuffer(out_pcm, dtype="<i2").astype(np.float32) / 32768.0
        assert float(np.max(np.abs(out_f))) <= 0.98
        assert float(np.sqrt(np.mean(out_f * out_f))) > 0.05


class CloneServer:
    def __init__(self, fail=False):
        self.fail = fail
        self.bodies = []

    def __call__(self, request):
        if self.fail:
            raise httpx.ConnectError("down")
        if request.url.path == "/health":
            return httpx.Response(200)
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, content=bytes([len(self.bodies), 0]) * 8)


class ScriptedGuard:
    def __init__(self, scores):
        self.scores = list(scores)

    def similarity(self, profile, speech):
        return self.scores.pop(0)


def _engine(tmp_path, clone, hub=None, **settings):
    _profile(tmp_path, "fairy_c")
    config = VoiceSettings(
        _env_file=None,
        clone_service_url="http://clone.local",
        tts_service_url="http://tts.local" if hub else None,
        voice_profiles_dir=tmp_path,
        models_dir=tmp_path / "no-models",
        **settings,
    )

    def route(request):
        if request.url.host == "clone.local":
            return clone(request)
        if request.url.path == "/health":
            return httpx.Response(200)
        return httpx.Response(200, content=b"\x09\x00" * 4)

    local = LocalEngine()
    return (
        HybridSpeechEngine(config, local=local, transport=httpx.MockTransport(route)),
        local,
    )


def test_voices_and_clone_request_carry_the_profile(tmp_path):
    clone = CloneServer()
    engine, local = _engine(tmp_path, clone)
    assert engine.voices() == [
        {"id": "default", "label": "Serena"},
        {"id": "fairy_c", "label": "FAIRY_C"},
    ]
    assert engine.synthesize("任务完成。", voice="fairy_c").pcm == bytes([1, 0]) * 8
    body = clone.bodies[0]
    assert body["task_type"] == "Base" and body["language"] == "Chinese"
    assert body["ref_text"] == "你好，我是测试音色。" and body["ref_audio"].startswith(
        "data:audio/wav"
    )
    # Unknown or default voices never reach the clone server.
    engine.synthesize("hi", voice="nope")
    engine.synthesize("hi")
    assert len(clone.bodies) == 1


def test_guard_regenerates_drifted_voice_and_keeps_best(tmp_path):
    clone = CloneServer()
    engine, _ = _engine(tmp_path, clone)
    engine.clone_service.guard = ScriptedGuard([0.05, 0.30, 0.20])
    speech = engine.synthesize("The tests passed.", voice="fairy_c")
    assert len(clone.bodies) == 3  # first try + two retries
    assert speech.pcm == bytes([2, 0]) * 8  # the most similar attempt
    engine.clone_service.guard = ScriptedGuard([0.80])
    engine.synthesize("Fine.", voice="fairy_c")
    assert len(clone.bodies) == 4  # no retry above the threshold


def test_clone_server_down_falls_back_to_default_voice(tmp_path):
    engine, local = _engine(tmp_path, CloneServer(fail=True))
    assert engine.voices() == [{"id": "default", "label": "Serena"}]
    assert engine.synthesize("你好", voice="fairy_c").pcm == b"\x01\x00"
    assert local.calls == ["tts"]


async def test_session_routes_sentences_to_the_selected_voice():
    calls = []

    class VoicedEngine(FakeEngine):
        def synthesize(self, text, voice=None):
            calls.append(voice)
            return Speech(b"", 24000)

    session, sent = _session(None, poll_seconds=60)
    session.engine = VoicedEngine()
    runner = asyncio.create_task(session.run())
    try:
        await session._speak("one")
        await _until(lambda: calls == [None])
        session.set_voice("fairy_c")
        await session._speak("two")
        await _until(lambda: calls == [None, "fairy_c"])
        session.set_voice("default")
        await session._speak("three")
        await _until(lambda: calls == [None, "fairy_c", None])
    finally:
        await _stop(session, runner)


def test_clone_cache_isolated_by_speed_voice_and_cpu(tmp_path):
    clone = CloneServer()
    engine, local = _engine(tmp_path, clone)
    first = engine.synthesize("你好", voice="fairy_c", speed=1.3)
    assert engine.synthesize("你好", voice="fairy_c", speed=1.3) is first
    engine.synthesize("你好", voice="fairy_c", speed=1.5)
    assert [body["speed"] for body in clone.bodies] == [1.3, 1.5]
    assert engine.synthesize("你好", voice="fairy_c", prefer_cpu=True).pcm == b"\x01\x00"
    assert local.calls == ["tts"]


def test_speaker_guard_float32_resampling_similarity_parity(monkeypatch, tmp_path):
    np = pytest.importorskip("numpy")
    import sys
    from types import SimpleNamespace

    seen = []
    configs = []

    class Stream:
        def accept_waveform(self, rate, audio):
            assert rate == 16000 and audio.dtype == np.float32
            self.audio = audio
            seen.append(audio.copy())

        def input_finished(self):
            pass

    def embedding(audio):
        # A deterministic embedding sensitive to sample values and timing.
        return np.array([audio.mean(), np.square(audio).mean(), audio[17], audio[39]], np.float32)

    class Extractor:
        def __init__(self, config):
            configs.append(config)

        def create_stream(self):
            return Stream()

        def compute(self, stream):
            return embedding(stream.audio)

    monkeypatch.setitem(
        sys.modules,
        "sherpa_onnx",
        SimpleNamespace(
            SpeakerEmbeddingExtractor=Extractor,
            SpeakerEmbeddingExtractorConfig=SimpleNamespace,
        ),
    )
    guard = voice_service.SpeakerGuard(tmp_path / "model.onnx", num_threads=4)
    assert configs[0].num_threads == 4
    source = (np.sin(np.arange(24000) * 0.03) * 20000).astype("<i2")
    actual = guard._embed(source.tobytes(), 24000)
    floats = source.astype(np.float32) / 32768.0
    old = np.interp(np.linspace(0, len(floats) - 1, 16000), np.arange(len(floats)), floats).astype(
        np.float32
    )
    expected = embedding(old)
    expected /= np.linalg.norm(expected) + 1e-9
    np.testing.assert_allclose(seen[0], old, atol=2e-5)
    assert float(actual @ expected) > 0.999999
    guard._embed(source.tobytes(), 16000)
    np.testing.assert_array_equal(seen[-1], floats)


def test_sft_custom_voice_profile_routes_to_dedicated_endpoint_and_streams(tmp_path):
    clone = CloneServer()
    fairy_srv = CloneServer()
    _profile(tmp_path, "fairy_c")
    _profile(tmp_path, "zzz_fairy")
    (tmp_path / "zzz_fairy" / "profile.json").write_text(
        json.dumps(
            {
                "label": "Fairy · 原生微调 SFT",
                "ref_text": "系统启动完成。",
                "service_url": "http://fairy-sft.local/",
                "model": "qwen3-tts-fairy",
                "speaker": "fairy",
                "order": 1,
            }
        ),
        encoding="utf-8",
    )

    config = VoiceSettings(
        _env_file=None,
        clone_service_url="http://clone.local",
        voice_profiles_dir=tmp_path,
        models_dir=tmp_path / "no-models",
    )

    def route(request):
        if request.url.host == "fairy-sft.local":
            return fairy_srv(request)
        if request.url.host == "clone.local":
            return clone(request)
        return httpx.Response(500)

    local = LocalEngine()
    engine = HybridSpeechEngine(config, local=local, transport=httpx.MockTransport(route))
    engine.clone_service.guard = ScriptedGuard([])  # must not be invoked for fixed SFT speaker

    assert [v["id"] for v in engine.voices()] == ["default", "zzz_fairy", "fairy_c"]
    out = engine.synthesize("主人，测试全部通过。", voice="zzz_fairy")
    assert out.pcm == bytes([1, 0]) * 8
    assert len(clone.bodies) == 0
    assert len(fairy_srv.bodies) == 1
    assert fairy_srv.bodies[0] == {
        "model": "qwen3-tts-fairy",
        "input": "主人，测试全部通过。",
        "task_type": "CustomVoice",
        "voice": "fairy",
        "language": "Chinese",
        "response_format": "pcm",
    }

    chunks = list(engine.synthesize_stream("下一条流式消息。", voice="zzz_fairy"))
    assert b"".join(c.pcm for c in chunks) == bytes([2, 0]) * 8
    assert fairy_srv.bodies[1]["stream"] is True
    assert fairy_srv.bodies[1]["task_type"] == "CustomVoice"
    assert fairy_srv.bodies[1]["voice"] == "fairy"

    # If the dedicated SFT server goes down, zzz_fairy falls back cleanly without breaking clone.local
    fairy_srv.fail = True
    engine.clone_service._endpoint_health.clear()
    assert [v["id"] for v in engine.voices()] == ["default", "fairy_c"]
    assert engine.synthesize("回退测试", voice="zzz_fairy").pcm == b"\x01\x00"


def test_sft_profile_speed_applies_streaming_wsola_without_disabling_stream(tmp_path):
    np = pytest.importorskip("numpy")
    sr = 24000
    t = np.arange(sr, dtype=np.float32) / sr  # 1.0s synthetic 225 Hz harmonic tone
    tone = (0.45 * np.sin(2.0 * np.pi * 225.0 * t) * 32767.0).astype("<i2").tobytes()
    recorded_bodies = []

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200)
        body = json.loads(request.content)
        recorded_bodies.append(body)
        if body.get("stream"):
            # Stream in 4 chunks of 250ms each
            q = len(tone) // 4
            parts = [tone[i * q : (i + 1) * q] for i in range(4)]
            return httpx.Response(200, content=b"".join(parts))
        return httpx.Response(200, content=tone)

    _profile(tmp_path, "zzz_fairy_fast")
    (tmp_path / "zzz_fairy_fast" / "profile.json").write_text(
        json.dumps(
            {
                "label": "Fairy · S1-Pro 轻快版",
                "ref_text": "系统启动完成。",
                "service_url": "http://fairy-sft.local",
                "model": "qwen3-tts-fairy",
                "speaker": "fairy",
                "speed": 1.13,
                "order": 2,
            }
        ),
        encoding="utf-8",
    )

    config = VoiceSettings(
        _env_file=None,
        clone_service_url="http://fairy-sft.local",
        voice_profiles_dir=tmp_path,
        models_dir=tmp_path / "no-models",
    )
    engine = HybridSpeechEngine(config, local=LocalEngine(), transport=httpx.MockTransport(handler))

    out_sync = engine.synthesize("轻快语速测试。", voice="zzz_fairy_fast")
    assert "speed" not in recorded_bodies[0]
    assert len(out_sync.pcm) % 2 == 0
    assert 0.78 * len(tone) <= len(out_sync.pcm) <= 0.94 * len(tone)

    stream_chunks = list(engine.synthesize_stream("轻快流式测试。", voice="zzz_fairy_fast"))
    assert recorded_bodies[1]["stream"] is True
    assert "speed" not in recorded_bodies[1]
    stream_pcm = b"".join(c.pcm for c in stream_chunks)
    assert len(stream_pcm) % 2 == 0
    assert 0.78 * len(tone) <= len(stream_pcm) <= 0.94 * len(tone)


def test_default_voice_profile_and_cpu_fairy_alias_route_to_gpu_fairy_endpoint(tmp_path):
    fairy_srv = CloneServer()
    tts_bodies: list[dict] = []

    def tts_srv(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "healthy"})
        if request.url.path == "/v1/audio/speech":
            tts_bodies.append(json.loads(request.content))
            return httpx.Response(200, content=b"\x05\x00" * 8)
        return httpx.Response(404)

    _profile(tmp_path, "zzz_fairy")
    (tmp_path / "zzz_fairy" / "profile.json").write_text(
        json.dumps(
            {
                "label": "Fairy · S1-Ultra 标准原速",
                "ref_text": "系统启动完成。",
                "service_url": "http://fairy-sft.local",
                "model": "qwen3-tts-fairy",
                "speaker": "fairy",
                "order": 1,
            }
        ),
        encoding="utf-8",
    )

    def route(request):
        if request.url.host == "fairy-sft.local":
            return fairy_srv(request)
        if request.url.host == "tts.local":
            return tts_srv(request)
        return httpx.Response(500)

    # Even without clone_service_url set, default_voice loads profile with its own service_url.
    config = VoiceSettings(
        _env_file=None,
        tts_service_url="http://tts.local",
        default_voice="zzz_fairy",
        voice_profiles_dir=tmp_path,
        models_dir=tmp_path / "no-models",
    )
    engine = HybridSpeechEngine(config, local=LocalEngine(), transport=httpx.MockTransport(route))
    assert engine.backends() == {"asr": "cpu", "tts": "service:qwen3-tts-fairy"}
    assert engine.voices() == [
        {"id": "zzz_fairy", "label": "Fairy · S1-Ultra 标准原速"},
        {"id": "serena", "label": "Serena"},
    ]
    assert engine.can_stream_tts() is True

    # Default (None / "default") and CPU-stored ("fairy_cpu") voice IDs route to GPU Fairy SFT.
    assert engine.synthesize("默认直连测试。").pcm == bytes([1, 0]) * 8
    assert engine.synthesize("CPU切GPU测试。", voice="fairy_cpu").pcm == bytes([2, 0]) * 8
    assert len(fairy_srv.bodies) == 2
    assert all(b["model"] == "qwen3-tts-fairy" and b["voice"] == "fairy" for b in fairy_srv.bodies)

    # Explicit "serena" selection routes to the standard CustomVoice TTS server.
    assert engine.synthesize("切回标准女声。", voice="serena").pcm == b"\x05\x00" * 8
    assert len(tts_bodies) == 1
    assert tts_bodies[0]["voice"] == "Serena"
