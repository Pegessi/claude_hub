"""GPU voice service selection with per-request CPU fallback."""

import json
from urllib.parse import unquote

import httpx
import pytest

from claude_hub.services.voice import HybridSpeechEngine, Speech, VoiceSettings
from claude_hub.services.voice import service as voice_service
from claude_hub.services.voice.engine import EngineStatus


class LocalEngine:
    def __init__(self):
        self.calls = []

    def status(self):
        return EngineStatus(True)

    def segmenter(self):
        return "local-vad"

    def warm_up(self):
        self.calls.append("warm")

    def transcribe(self, samples, *, prefer_cpu=False, overlapping=False):
        self.asr_options = (prefer_cpu, overlapping)
        self.calls.append("asr")
        return "cpu text"

    def synthesize(self, text, *, voice=None, speed=None, prefer_cpu=False):
        self.tts_options = (voice, speed, prefer_cpu)
        self.calls.append("tts")
        return Speech(b"\x01\x00", 24000)


class FakeService:
    def __init__(self, asr="qwen3-asr", tts="qwen3-tts", fail=()):
        self.health = {"asr": asr, "tts": tts, "device": "cuda:0"}
        self.fail = set(fail)
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((path, request))
        if path.lstrip("/") in self.fail:
            return httpx.Response(500)
        if path == "/health":
            return httpx.Response(200, json=self.health)
        if path == "/tts":
            assert json.loads(request.content)["speaker"] == "Serena"
            return httpx.Response(200, content=b"\x02\x00" * 4, headers={"X-Sample-Rate": "24000"})
        if path == "/asr":
            return httpx.Response(200, json={"text": " gpu text "})
        return httpx.Response(404)


def _engine(fake=None, **settings):
    config = VoiceSettings(_env_file=None, service_url="http://voice.local", **settings)
    local = LocalEngine()
    transport = httpx.MockTransport(fake) if fake else None
    return HybridSpeechEngine(config, local=local, transport=transport), local


def test_cpu_only_without_service_url():
    engine = HybridSpeechEngine(VoiceSettings(_env_file=None), local=LocalEngine())
    assert engine.service is None
    assert engine.backends() == {"asr": "cpu", "tts": "cpu"}
    assert engine.transcribe([0.0] * 160) == "cpu text"


def test_cpu_backend_ignores_configured_service():
    engine, local = _engine(FakeService(), backend="cpu")
    assert engine.service is None
    assert engine.synthesize("你好").pcm == b"\x01\x00"


def test_healthy_service_handles_both_and_vad_stays_local():
    np = pytest.importorskip("numpy")
    fake = FakeService()
    engine, local = _engine(fake)
    assert engine.backends() == {"asr": "service:qwen3-asr", "tts": "service:qwen3-tts"}
    assert engine.synthesize("你好").pcm == b"\x02\x00" * 4
    assert engine.transcribe(np.zeros(1600, np.float32)) == "gpu text"
    assert engine.segmenter() == "local-vad"
    assert local.calls == []
    asr = [request for path, request in fake.requests if path == "/asr"][0]
    assert len(asr.content) == 3200  # 1600 PCM16 samples
    assert "用例" in unquote(asr.headers["X-Context"])


def test_service_with_tts_only_keeps_cpu_recognition():
    engine, local = _engine(FakeService(asr=None))
    assert engine.backends() == {"asr": "cpu", "tts": "service:qwen3-tts"}
    assert engine.transcribe([0.0] * 160) == "cpu text"
    assert engine.synthesize("hi").pcm == b"\x02\x00" * 4


def test_failure_falls_back_and_backs_off(monkeypatch):
    fake = FakeService(fail={"tts"})
    engine, local = _engine(fake)
    assert engine.synthesize("你好").pcm == b"\x01\x00"
    calls = len(fake.requests)
    # During the back-off window the service is not contacted at all.
    assert engine.synthesize("再来").pcm == b"\x01\x00"
    assert engine.transcribe([0.0] * 160) == "cpu text"
    assert len(fake.requests) == calls
    assert engine.backends() == {"asr": "cpu", "tts": "cpu"}
    clock = voice_service.time.monotonic() + voice_service.FAILURE_BACKOFF_SECONDS + 1
    monkeypatch.setattr(voice_service.time, "monotonic", lambda: clock)
    fake.fail.clear()
    assert engine.synthesize("恢复").pcm == b"\x02\x00" * 4


def test_unreachable_service_in_auto_mode_is_transparent():
    def down(request):
        raise httpx.ConnectError("refused")

    engine, local = _engine(down)
    assert engine.status().available
    assert engine.synthesize("你好").pcm == b"\x01\x00"


def test_required_service_reports_unavailable_and_raises():
    np = pytest.importorskip("numpy")

    def down(request):
        raise httpx.ConnectError("refused")

    engine, _ = _engine(down, backend="service")
    assert not engine.status().available
    fake = FakeService(fail={"asr"})
    engine, _ = _engine(fake, backend="service")
    with pytest.raises(voice_service.VoiceServiceError):
        engine.transcribe(np.zeros(160, np.float32))


class FakeSpeechServer:
    def __init__(self, fail=False):
        self.fail = fail
        self.bodies = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            raise httpx.ConnectError("down")
        if request.url.path == "/health":
            return httpx.Response(200)
        if request.url.path == "/v1/audio/speech":
            self.bodies.append(json.loads(request.content))
            return httpx.Response(200, content=b"\x03\x00" * 6)
        return httpx.Response(404)


def _routed(speech, hub):
    def route(request):
        return speech(request) if request.url.host == "tts.local" else hub(request)

    return route


def test_openai_speech_server_takes_tts_and_hub_service_keeps_asr():
    np = pytest.importorskip("numpy")
    speech, hub = FakeSpeechServer(), FakeService()
    config = VoiceSettings(
        _env_file=None,
        service_url="http://voice.local",
        tts_service_url="http://tts.local",
    )
    engine = HybridSpeechEngine(
        config, local=LocalEngine(), transport=httpx.MockTransport(_routed(speech, hub))
    )
    assert engine.backends() == {"asr": "service:qwen3-asr", "tts": "service:qwen3-tts"}
    out = engine.synthesize("你好")
    assert out.pcm == b"\x03\x00" * 6 and out.sample_rate == 24000
    assert speech.bodies == [
        {
            "model": "qwen3-tts",
            "input": "你好",
            "voice": "Serena",
            "language": "Chinese",
            "response_format": "pcm",
        }
    ]
    assert not [path for path, _ in hub.requests if path == "/tts"]
    assert engine.transcribe(np.zeros(160, np.float32)) == "gpu text"


def test_speech_server_down_falls_back_to_hub_tts_then_cpu():
    speech, hub = FakeSpeechServer(fail=True), FakeService()
    config = VoiceSettings(
        _env_file=None,
        service_url="http://voice.local",
        tts_service_url="http://tts.local",
    )
    local = LocalEngine()
    engine = HybridSpeechEngine(
        config, local=local, transport=httpx.MockTransport(_routed(speech, hub))
    )
    assert engine.synthesize("hi").pcm == b"\x02\x00" * 4  # hub service TTS
    only_speech = HybridSpeechEngine(
        VoiceSettings(_env_file=None, tts_service_url="http://tts.local"),
        local=local,
        transport=httpx.MockTransport(speech),
    )
    assert only_speech.backends() == {"asr": "cpu", "tts": "cpu"}
    assert only_speech.synthesize("hi").pcm == b"\x01\x00"


@pytest.mark.parametrize("backend", ["auto", "service", "cpu"])
def test_prefer_cpu_never_probes_services(backend):
    fake = FakeService()
    engine, local = _engine(fake, backend=backend)
    assert engine.backends(prefer_cpu=True) == {"asr": "cpu", "tts": "cpu"}
    assert engine.transcribe([0.0] * 100, prefer_cpu=True, overlapping=True) == "cpu text"
    assert local.asr_options == (False, True)
    assert engine.synthesize("够了", voice="clone", speed=1.4, prefer_cpu=True).pcm == b"\x01\x00"
    assert local.tts_options == (None, 1.4, False)
    assert not fake.requests


def test_remote_phrase_lru_speed_and_route_isolation():
    fake = FakeService()
    engine, local = _engine(fake, tts_phrase_cache_size=2)
    first = engine.synthesize("one")
    assert engine.synthesize("one") is first
    engine.synthesize("two")
    engine.synthesize("one")  # refresh one; two must be evicted next
    engine.synthesize("three")
    engine.synthesize("two")
    engine.synthesize("two", speed=1.5)
    bodies = [json.loads(req.content) for path, req in fake.requests if path == "/tts"]
    assert [body["text"] for body in bodies] == ["one", "two", "three", "two", "two"]
    assert bodies[-1]["speed"] == 1.5
    assert "speed" not in bodies[0]
    # A forced CPU call cannot retrieve the remote PCM for the same phrase.
    assert engine.synthesize("two", prefer_cpu=True).pcm == b"\x01\x00"
    assert local.calls == ["tts"]


def test_remote_failure_does_not_poison_recovered_route(monkeypatch):
    fake = FakeService(fail={"tts"})
    engine, _ = _engine(fake)
    assert engine.synthesize("same").pcm == b"\x01\x00"
    fake.fail.clear()
    monkeypatch.setattr(voice_service.time, "monotonic", lambda: 10**12)
    assert engine.synthesize("same").pcm == b"\x02\x00" * 4


@pytest.mark.parametrize("cache_size,text", [(0, "hi"), (32, "x" * 65)])
def test_hybrid_cache_bypass(cache_size, text):
    fake = FakeService()
    engine, _ = _engine(fake, tts_phrase_cache_size=cache_size)
    engine.synthesize(text)
    engine.synthesize(text)
    assert len([path for path, _ in fake.requests if path == "/tts"]) == 2


def test_openai_speed_is_forwarded_and_cached():
    fake = FakeSpeechServer()
    engine = HybridSpeechEngine(
        VoiceSettings(_env_file=None, tts_service_url="http://tts.local"),
        local=LocalEngine(),
        transport=httpx.MockTransport(fake),
    )
    first = engine.synthesize("Okay", speed=1.25)
    assert engine.synthesize("Okay", speed=1.25) is first
    engine.synthesize("Okay", speed=1.5)
    assert [body["speed"] for body in fake.bodies] == [1.25, 1.5]


def _sherpa_tts(monkeypatch, **settings):
    pytest.importorskip("numpy")
    from types import SimpleNamespace

    from claude_hub.services.voice.engine import SherpaSpeechEngine

    engine = SherpaSpeechEngine(VoiceSettings(_env_file=None, **settings))
    calls = []

    def generate(text, sid, speed):
        calls.append((text, sid, speed))
        return SimpleNamespace(samples=[0.1, -0.1], sample_rate=24000)

    monkeypatch.setattr(engine, "_synthesizer", lambda: SimpleNamespace(generate=generate))
    return engine, calls


def test_local_lru_hits_without_inference_lock_and_speed_invalidates(monkeypatch):
    engine, calls = _sherpa_tts(monkeypatch, tts_phrase_cache_size=2)
    first = engine.synthesize("one")
    with engine._tts_lock:
        assert engine.synthesize("one", voice="default") is first
    engine.synthesize("two")
    engine.synthesize("one")
    engine.synthesize("three")
    engine.synthesize("two")
    engine.synthesize("two", speed=1.4)
    assert [c[0] for c in calls] == ["one", "two", "three", "two", "two"]
    assert calls[-1][2] == 1.4


def test_local_cache_concurrent_misses_are_coalesced(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    engine, calls = _sherpa_tts(monkeypatch)
    with ThreadPoolExecutor(max_workers=8) as pool:
        speeches = list(pool.map(engine.synthesize, ["嗯，我看一下。"] * 24))
    assert len(calls) == 1
    assert all(speech is speeches[0] for speech in speeches)


@pytest.mark.parametrize("cache_size,text", [(0, "hi"), (32, "x" * 65)])
def test_local_cache_bypass(monkeypatch, cache_size, text):
    engine, calls = _sherpa_tts(monkeypatch, tts_phrase_cache_size=cache_size)
    engine.synthesize(text)
    engine.synthesize(text)
    assert len(calls) == 2


def test_empty_pcm_is_not_cached(monkeypatch):
    from types import SimpleNamespace

    engine, _ = _sherpa_tts(monkeypatch)
    calls = []

    def generate(*args, **kwargs):
        calls.append(1)
        return SimpleNamespace(samples=[], sample_rate=24000)

    monkeypatch.setattr(engine, "_synthesizer", lambda: SimpleNamespace(generate=generate))
    hybrid = HybridSpeechEngine(VoiceSettings(_env_file=None, backend="cpu"), local=engine)
    hybrid.synthesize("hi")
    hybrid.synthesize("hi")
    assert len(calls) == 2


@pytest.mark.parametrize(
    "text,overlapping,length,language,fallback,retry,event,retry_event,expected,retried",
    [
        ("Go.", True, 16000, "auto", "zh", "够了", "Speech", "Speech", "够了", True),
        ("", True, 40000, "auto", "zh", "停止", "", "Speech", "停止", True),
        ("Go.", False, 16000, "auto", "zh", "够了", "Speech", "Speech", "Go.", False),
        ("Go.", True, 40001, "auto", "zh", "够了", "Speech", "Speech", "Go.", False),
        (
            "Go now",
            True,
            16000,
            "auto",
            "zh",
            "够了",
            "Speech",
            "Speech",
            "Go now",
            False,
        ),
        ("够了", True, 16000, "auto", "zh", "停止", "Speech", "Speech", "够了", False),
        ("Go.", True, 16000, "en", "zh", "够了", "Speech", "Speech", "Go.", False),
        ("Go.", True, 16000, "auto", "", "够了", "Speech", "Speech", "Go.", False),
        ("Go.", True, 16000, "auto", "zh", "かな", "Speech", "Speech", "Go.", True),
        ("Go.", True, 16000, "auto", "zh", "", "Speech", "Speech", "Go.", True),
        ("かな", False, 48000, "auto", "zh", "够了", "Speech", "Speech", "够了", True),
        ("", True, 16000, "auto", "zh", "够了", "", "Cough", "", True),
        ("Go.", True, 16000, "auto", "zh", "够了", "Music", "Speech", "够了", True),
        (
            "Ting停ingt.",
            True,
            27000,
            "auto",
            "zh",
            "停停停。",
            "Speech",
            "Speech",
            "停停停。",
            True,
        ),
        (
            "Ting停ingt.",
            False,
            27000,
            "auto",
            "zh",
            "停停停。",
            "Speech",
            "Speech",
            "Ting停ingt.",
            False,
        ),
    ],
)
def test_overlapping_short_asr_rescue(
    monkeypatch,
    text,
    overlapping,
    length,
    language,
    fallback,
    retry,
    event,
    retry_event,
    expected,
    retried,
):
    from types import SimpleNamespace

    from claude_hub.services.voice.engine import SherpaSpeechEngine

    engine = SherpaSpeechEngine(
        VoiceSettings(
            _env_file=None,
            asr_language=language,
            asr_fallback_language=fallback,
        )
    )
    monkeypatch.setattr(engine, "_recognizer", lambda: "first")
    monkeypatch.setattr(engine, "_fallback_recognizer", lambda: "retry")
    calls = []

    def decode(recognizer, samples):
        calls.append(recognizer)
        return (
            SimpleNamespace(text=text, event=event)
            if recognizer == "first"
            else SimpleNamespace(text=retry, event=retry_event)
        )

    monkeypatch.setattr(engine, "_decode", decode)
    result = engine.transcribe([0.0] * length, overlapping=overlapping)
    assert result == expected
    assert calls == (["first", "retry"] if retried else ["first"])
    if event == "Music":
        assert result.background


def test_warm_up_is_idempotent_and_retries_failed_initialization(monkeypatch):
    from claude_hub.services.voice.engine import SherpaSpeechEngine

    engine = SherpaSpeechEngine(VoiceSettings(_env_file=None))
    calls = []
    monkeypatch.setattr(engine, "_recognizer", lambda: calls.append("asr"))
    monkeypatch.setattr(engine, "_fallback_recognizer", lambda: calls.append("fallback"))

    def fail():
        raise RuntimeError("loading failed")

    monkeypatch.setattr(engine, "_synthesizer", fail)
    with pytest.raises(RuntimeError):
        engine.warm_up()
    assert not engine._warmed
    calls.clear()
    monkeypatch.setattr(engine, "_synthesizer", lambda: calls.append("tts"))
    engine.warm_up()
    engine.warm_up()
    assert calls == ["asr", "fallback", "tts"]


def test_cpu_threads_default_and_environment_override(monkeypatch):
    from claude_hub.services.voice.config import default_cpu_threads

    monkeypatch.setattr("claude_hub.services.voice.config.os.cpu_count", lambda: 180)
    monkeypatch.delenv("CLAUDE_HUB_VOICE_NUM_THREADS", raising=False)
    assert default_cpu_threads() == 12
    assert VoiceSettings(_env_file=None).num_threads == 12
    monkeypatch.setenv("CLAUDE_HUB_VOICE_NUM_THREADS", "3")
    assert VoiceSettings(_env_file=None).num_threads == 3
    monkeypatch.setattr("claude_hub.services.voice.config.os.cpu_count", lambda: None)
    assert default_cpu_threads() == 2
    assert VoiceSettings(_env_file=None).vad_min_silence_seconds == 0.45


def test_remote_default_speed_does_not_alias_explicit_local_default():
    fake = FakeSpeechServer()
    engine = HybridSpeechEngine(
        VoiceSettings(_env_file=None, tts_service_url="http://tts.local", tts_speed=1.1),
        local=LocalEngine(),
        transport=httpx.MockTransport(fake),
    )
    engine.synthesize("same")
    engine.synthesize("same", speed=1.1)
    engine.synthesize("same")
    engine.synthesize("same", speed=1.1)
    assert len(fake.bodies) == 2
    assert "speed" not in fake.bodies[0]
    assert fake.bodies[1]["speed"] == 1.1


def test_cpu_service_device_reported_as_service_cpu_and_background_asr_preserved():
    np = pytest.importorskip("numpy")

    def cpu_service(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"asr": "sensevoice", "tts": "kokoro", "device": "cpu"})
        if request.url.path == "/asr":
            return httpx.Response(200, json={"text": "开始部署新版本", "background": True})
        return httpx.Response(404)

    engine = HybridSpeechEngine(
        VoiceSettings(_env_file=None, service_url="http://cpu-voice.local"),
        local=LocalEngine(),
        transport=httpx.MockTransport(cpu_service),
    )
    assert engine.backends() == {
        "asr": "service-cpu:sensevoice",
        "tts": "service-cpu:kokoro",
    }
    recognized = engine.transcribe(np.zeros(160, np.float32))
    assert recognized == "开始部署新版本"
    assert getattr(recognized, "background", False) is True


def _sse_audio_response(*raw_chunks: bytes, done_event: bool = True) -> httpx.Response:
    import base64

    lines = []
    for raw in raw_chunks:
        encoded = base64.b64encode(raw).decode("ascii")
        lines.append("event: speech.audio.delta\n")
        lines.append(
            f'data: {{"type":"speech.audio.delta","audio":"{encoded}","response_format":"pcm"}}\n\n'
        )
    if done_event:
        lines.append("event: speech.audio.done\n")
        lines.append('data: {"type":"speech.audio.done"}\n\n')
    else:
        lines.append("data: [DONE]\n\n")
    return httpx.Response(
        200,
        text="".join(lines),
        headers={"content-type": "text/event-stream; charset=utf-8"},
    )


def test_openai_speech_client_sse_streaming_coalesces_tiny_prefix_and_aligns_even_bytes():
    seen_bodies = []
    # First delta is tiny (< 4800 bytes) AND odd-length (101 bytes); second brings it >= 4800
    # with another odd length (4901 bytes -> 5002 even bytes); third is 6000 bytes.
    d1 = bytes([i % 251 for i in range(101)])
    d2 = bytes([(i * 3) % 251 for i in range(4901)])
    d3 = b"\x07\x00" * 3000

    def sse_server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"device": "cuda:0"})
        if request.url.path == "/v1/audio/speech":
            seen_bodies.append(json.loads(request.content))
            return _sse_audio_response(d1, d2, d3)
        return httpx.Response(404)

    engine = HybridSpeechEngine(
        VoiceSettings(_env_file=None, tts_service_url="http://tts.local"),
        local=LocalEngine(),
        transport=httpx.MockTransport(sse_server),
    )
    chunks = list(engine.synthesize_stream("流式语音测试。"))
    assert seen_bodies[0]["stream"] is True
    assert len(chunks) == 2
    assert all(len(c.pcm) % 2 == 0 and c.sample_rate == 24000 for c in chunks)
    assert len(chunks[0].pcm) == 5002  # tiny d1 coalesced with d2, even-byte aligned
    assert b"".join(c.pcm for c in chunks) == d1 + d2 + d3
    # Short phrase (<= 64 chars) is now cached: second stream hits LRU in 0 HTTP calls.
    cached_chunks = list(engine.synthesize_stream("流式语音测试。"))
    assert len(seen_bodies) == 1
    assert len(cached_chunks) == 1 and cached_chunks[0].pcm == d1 + d2 + d3


def test_openai_speech_client_stream_falls_back_to_raw_pcm_transport():
    fake = FakeSpeechServer()
    engine = HybridSpeechEngine(
        VoiceSettings(_env_file=None, tts_service_url="http://tts.local"),
        local=LocalEngine(),
        transport=httpx.MockTransport(fake),
    )
    chunks = list(engine.synthesize_stream("你好"))
    assert fake.bodies[0]["stream"] is True
    assert b"".join(c.pcm for c in chunks) == b"\x03\x00" * 6


def test_clone_speech_client_sse_guard_passes_early_and_retries_on_drift(tmp_path):
    import wave

    from claude_hub.services.voice import load_profiles

    prof_dir = tmp_path / "fairy_c"
    prof_dir.mkdir(parents=True)
    with wave.open(str(prof_dir / "ref.wav"), "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(24000)
        clip.writeframes(b"\x01\x00" * 2400)
    (prof_dir / "profile.json").write_text(json.dumps({"label": "FAIRY_C", "ref_text": "参考文本"}))

    bodies = []
    # 0.7s + 0.7s = 1.4s (>= 1.2s guard check window), followed by 0.5s tail delta.
    part_a = b"\x11\x00" * (24000 * 7 // 10)
    part_b = b"\x22\x00" * (24000 * 7 // 10)
    part_c = b"\x33\x00" * (24000 * 5 // 10)
    fallback_pcm = b"\x44\x00" * 4000

    def clone_server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200)
        payload = json.loads(request.content)
        bodies.append(payload)
        if payload.get("stream"):
            return _sse_audio_response(part_a, part_b, part_c, done_event=False)
        return httpx.Response(200, content=fallback_pcm)

    settings = VoiceSettings(
        _env_file=None,
        clone_service_url="http://clone.local",
        voice_profiles_dir=tmp_path,
        models_dir=tmp_path / "no-models",
    )
    engine = HybridSpeechEngine(
        settings, local=LocalEngine(), transport=httpx.MockTransport(clone_server)
    )
    assert engine.clone_service is not None
    profiles = load_profiles(tmp_path)
    assert "fairy_c" in profiles

    guard_Lengths = []

    class Guard:
        def __init__(self, scores):
            self.scores = list(scores)

        def similarity(self, profile, speech):
            guard_Lengths.append(len(speech.pcm))
            return self.scores.pop(0)

    # Case 1: initial ~1.4s passes guard (>= 0.45) -> yields initial speech, then streams part_c!
    engine.clone_service.guard = Guard([0.82])
    long_text = (
        "这是一段明确超过六十四字符缓存上限的流式克隆语音合成测试长句，"
        "用来验证声纹守卫在一点二秒检测窗口通过后能够立刻输出首段并继续流式转发后续音频。"
    )
    assert len(long_text) > 64
    streamed = list(engine.synthesize_stream(long_text, voice="fairy_c"))
    assert [len(c.pcm) for c in streamed] == [len(part_a) + len(part_b), len(part_c)]
    assert streamed[0].pcm == part_a + part_b
    assert streamed[1].pcm == part_c
    assert guard_Lengths == [len(part_a) + len(part_b)]
    assert len(bodies) == 1 and bodies[0]["stream"] is True

    # Case 2: initial ~1.4s drifts (< 0.45) -> aborts SSE stream and falls back to synthesize_as!
    bodies.clear()
    engine.clone_service.guard = Guard([0.12, 0.78])
    recovered = list(engine.synthesize_stream(long_text, voice="fairy_c"))
    assert [len(c.pcm) for c in recovered] == [len(fallback_pcm)]
    assert recovered[0].pcm == fallback_pcm
    assert [b.get("stream", False) for b in bodies] == [True, False]


def test_distilled_fairy_cpu_model_auto_selected_and_voices_switch_cleanly(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    pytest.importorskip("numpy")
    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace())

    from claude_hub.services.voice.engine import SherpaSpeechEngine

    base_dir = tmp_path / "kokoro-multi-lang-v1_0"
    base_dir.mkdir(parents=True)
    for name in ("model.onnx", "voices.bin", "tokens.txt"):
        (base_dir / name).write_bytes(b"base")

    settings_vanilla = VoiceSettings(_env_file=None, models_dir=tmp_path)
    assert settings_vanilla.resolved_tts_model_dir() == base_dir

    fairy_dir = tmp_path / "kokoro-fairy-v1_0"
    fairy_dir.mkdir(parents=True)
    (fairy_dir / "model.onnx").write_bytes(b"fairy-onnx")
    (fairy_dir / "voices.bin").write_bytes(b"fairy-voices")

    settings = VoiceSettings(_env_file=None, models_dir=tmp_path)
    assert settings.resolved_tts_model_dir() == fairy_dir

    (tmp_path / settings.vad_model).write_bytes(b"vad")
    asr_dir = tmp_path / settings.asr_model_dir
    asr_dir.mkdir(parents=True, exist_ok=True)
    (asr_dir / "model.int8.onnx").write_bytes(b"asr")
    (asr_dir / "tokens.txt").write_bytes(b"tok")

    engine = SherpaSpeechEngine(settings)
    assert str(base_dir / "tokens.txt") in engine._required_files()
    assert engine.status().available is True
    calls = []

    def generate(text, sid, speed, callback=None):
        calls.append((text, sid, speed))
        if callback is not None:
            callback([0.25, -0.25], 1.0)
        return SimpleNamespace(samples=[0.25, -0.25], sample_rate=24000)

    monkeypatch.setattr(
        engine,
        "_synthesizer",
        lambda: SimpleNamespace(generate=generate, num_speakers=55),
    )
    assert engine.voices() == [
        {"id": "fairy_cpu", "label": "Fairy · Lite (CPU)"},
        {"id": "kokoro_zh", "label": "Kokoro · Xiaoxiao (CPU)"},
    ]
    # Default CPU synthesis uses distilled Fairy (sid=54) at native 1.0x studio cadence;
    # explicit kokoro_zh uses sid=50 at 1.1x.
    engine.synthesize("好的，主人。")
    engine.synthesize("切换到标准音色。", voice="kokoro_zh")
    assert calls == [("好的，主人。", 54, 1.0), ("切换到标准音色。", 50, 1.1)]

    hybrid = HybridSpeechEngine(settings, local=engine)
    assert hybrid.cpu_voices() == engine.voices()
    assert hybrid.can_stream_tts(prefer_cpu=True) is True
    list(hybrid.synthesize_stream("再次确认。", voice="kokoro_zh", prefer_cpu=True))
    assert calls[-1] == ("再次确认。", 50, 1.1)


def test_cpu_tts_text_normalization_expands_oov_acronyms_and_compounds(tmp_path):
    from claude_hub.services.voice.engine import (
        _TECH_LEXICON_PATH,
        _ensure_english_inflection_lexicon,
        normalize_cpu_tts_text,
    )

    assert _TECH_LEXICON_PATH.is_file()
    assert normalize_cpu_tts_text("one") == "one"
    assert normalize_cpu_tts_text("x" * 65) == "x" * 65
    assert normalize_cpu_tts_text("纯中文句子不改写。") == "纯中文句子不改写。"
    assert normalize_cpu_tts_text("陪你聊、帮你整理思路") == "陪你聊、帮你整理思路"
    normalized = normalize_cpu_tts_text(
        "检查 CPU 和 GPU 上的 ONNX WebSocket TypeScript worktree config Vue PRs MR Mr. tab_id ChatVoicePanel DataClasses cherry-pick RBAC e2e k8s sha256 P0 fp16 int8 SFC"
    )
    assert "cpu" in normalized
    assert "gpu" in normalized
    assert "onnx" in normalized
    assert "websocket" in normalized
    assert "typescript" in normalized
    assert "worktree" in normalized
    assert "config" in normalized
    assert "vue" in normalized
    assert "prs" in normalized
    assert "mracr" in normalized
    assert "mr." in normalized
    assert "tab idacr" in normalized
    assert "chat voice panel" in normalized
    assert "dataclasses" in normalized
    assert "cherrypick" in normalized
    assert "r b a c" in normalized
    assert "end to end" in normalized
    assert "kubernetes" in normalized
    assert "shaacr 256" in normalized
    assert "p 0" in normalized
    assert "fp 16" in normalized
    assert "int 8" in normalized
    assert "sfc" in normalized
    assert "i p v 6" in normalize_cpu_tts_text("请求 IPv6 和 IPv4 回环端口")
    assert "bargein" in normalize_cpu_tts_text("barge_in 触发时清空队列")
    assert "s q l lite" in normalize_cpu_tts_text("检查 SQLite 锁状态")
    assert "s s e" in normalize_cpu_tts_text("确认 SSE 与 JWT 响应头")
    assert (
        normalize_cpu_tts_text("通过率从 320/390 提升到 378/390")
        == "通过率从 320 390 提升到 378 390"
    )
    assert normalize_cpu_tts_text("后端接口重构、重试与断线重连") == "后端接口崇构、崇试与断线崇连"
    camel2 = normalize_cpu_tts_text("校验 XPath DBus IPython QWidget GZip UIKit 组件")
    assert "x path" in camel2
    assert "d bus" in camel2
    assert "i python" in camel2
    assert "q widget" in camel2
    assert "g zip" in camel2
    assert "ui kit" in camel2

    base_lex = tmp_path / "lexicon-us-en.txt"
    base_lex.write_text(
        "\n".join(
            [
                "error ˈ ɛ ɹ ə ɹ",
                "token t ˈ O k ᵊ n",
                "create k ɹ i ˈ A t",
                "package p ˈ æ k ɪ ʤ",
                "query k w ˈ ɪ ɹ i",
                "route ɹ ˈ u t",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    derived_path = _ensure_english_inflection_lexicon(base_lex, _TECH_LEXICON_PATH, tmp_path)
    assert derived_path is not None and derived_path.is_file()
    # Second call reuses cached file deterministically.
    assert (
        _ensure_english_inflection_lexicon(base_lex, _TECH_LEXICON_PATH, tmp_path) == derived_path
    )
    derived_map = {
        line.split()[0]: " ".join(line.split()[1:])
        for line in derived_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    assert derived_map["errors"] == "ˈ ɛ ɹ ə ɹ z"
    assert derived_map["tokens"] == "t ˈ O k ᵊ n z"
    assert derived_map["created"] == "k ɹ i ˈ A ɾ ᵻ d"
    assert derived_map["creating"] == "k ɹ i ˈ A ɾ ɪ ŋ"
    assert derived_map["packages"] == "p ˈ æ k ɪ ʤ ᵻ z"
    assert derived_map["queries"] == "k w ˈ ɪ ɹ i z"
    assert derived_map["queried"] == "k w ˈ ɪ ɹ i d"
    assert derived_map["routes"] == "ɹ ˈ u t s"
    assert derived_map["devboxes"] == "d ˈ ɛ v b ˌ ɑ k s ᵻ z"


def test_cpu_clause_streaming_emits_short_first_clause_and_aborts_native_callback(
    monkeypatch,
):
    pytest.importorskip("numpy")
    import threading
    from types import SimpleNamespace

    from claude_hub.services.voice.engine import (
        SherpaSpeechEngine,
        split_cpu_tts_clauses,
    )

    paragraph = (
        "主人，主会话刚刚跑完了全部前端单元测试，现在正在校验构建产物与接口契约，"
        "确认没有任何回归问题之后就会立即汇报。"
    )
    clauses = split_cpu_tts_clauses(paragraph)
    assert len(clauses) >= 3
    assert len(clauses[0]) <= 24
    assert "".join(clauses) == paragraph

    engine = SherpaSpeechEngine(VoiceSettings(_env_file=None))
    abort = threading.Event()
    callback_returns = []
    generated_clauses = []

    def generate(text, sid, speed, callback=None):
        generated_clauses.append(text)
        assert callback is not None
        r1 = callback([0.2, -0.2] * 20, 0.5)
        callback_returns.append(r1)
        abort.set()
        r2 = callback([0.2, -0.2] * 20, 1.0)
        callback_returns.append(r2)
        return SimpleNamespace(samples=[0.2, -0.2] * 20, sample_rate=24000)

    monkeypatch.setattr(
        engine,
        "_synthesizer",
        lambda: SimpleNamespace(generate=generate, num_speakers=55),
    )
    emitted = list(engine.synthesize_stream(paragraph, should_abort=abort.is_set))
    assert emitted == []
    assert generated_clauses == [clauses[0]]
    # First sub-chunk returned 1 (continue); once abort set, callback returned 0 (stop C++ immediately).
    assert callback_returns == [1, 0]


def test_cpu_clause_streaming_preserves_vocatives_and_adds_inter_sentence_breath(
    monkeypatch,
):
    pytest.importorskip("numpy")
    from types import SimpleNamespace

    from claude_hub.services.voice.engine import (
        SherpaSpeechEngine,
        split_cpu_tts_clauses,
    )

    # Single-sentence final vocative must stay intact so Fairy's pre-vocative pause & tail drop survive.
    vocative_line = "最优撤离路线已重新规划完毕，请随时保持通讯畅通，主人。"
    assert split_cpu_tts_clauses(vocative_line) == [vocative_line]

    # Multi-sentence intro splits strictly at sentence boundaries, never orphaning `主人，`.
    intro = "系统启动完成。我是三型总序式集成泛用人工智能，开发代号Fairy。您好，主人。"
    assert split_cpu_tts_clauses(intro) == [
        "系统启动完成。",
        "我是三型总序式集成泛用人工智能，开发代号Fairy。",
        "您好，主人。",
    ]

    engine = SherpaSpeechEngine(VoiceSettings(_env_file=None, tts_phrase_cache_size=0))
    monkeypatch.setattr(
        engine,
        "_synthesizer",
        lambda: SimpleNamespace(
            generate=lambda text, sid, speed, callback=None: SimpleNamespace(
                samples=[0.1] * 100, sample_rate=24000
            ),
            num_speakers=55,
        ),
    )
    chunks = list(engine.synthesize_stream(intro))
    assert len(chunks) == 3
    base_bytes = 100 * 2
    breath_bytes = int(round(24000 * 0.24)) * 2
    assert len(chunks[0].pcm) == base_bytes + breath_bytes
    assert len(chunks[1].pcm) == base_bytes + breath_bytes
    assert len(chunks[2].pcm) == base_bytes


def test_cpu_clause_continuity_keeps_english_phrases_and_calibrates_streamed_breaths(
    monkeypatch,
):
    from types import SimpleNamespace

    np = pytest.importorskip("numpy")

    from claude_hub.services.voice.engine import (
        SherpaSpeechEngine,
        split_cpu_tts_clauses,
    )

    mixed_sentence = (
        "最该先做三件事：给语音模式接上 Stop turn、把后台监听失败变成可见提示、"
        "修复打断后状态错误回到 listening。"
    )
    clauses = split_cpu_tts_clauses(mixed_sentence)
    assert any("Stop turn" in c for c in clauses)
    assert all(not c.endswith("Stop") and not c.startswith("turn") for c in clauses)

    dunhao_sentence = (
        "界面上还建议把三个同权重按钮改成一主一次、精简头部、小屏隐藏状态文本，"
        "并把输入框改成自增高文本域。"
    )
    dunhao_clauses = split_cpu_tts_clauses(dunhao_sentence)
    assert dunhao_clauses[0].endswith("、")

    unpunctuated_mixed = "这是一段没有任何标点符号但中间包含 Stop turn 与 Claude Hub 的较长测试句子用于验证绝不拆断英文词组"
    unpunct_clauses = split_cpu_tts_clauses(unpunctuated_mixed)
    assert any("Stop turn" in c for c in unpunct_clauses)
    assert any("Claude Hub" in c for c in unpunct_clauses)

    # Real-length (>=40ms) single-sentence streamed outputs receive click-free ramps,
    # leading onset cushion (>=18ms), internal C++ subchunk gap calibration (>=135ms),
    # and trailing punctuation breath even when has_next is False.
    sr = 24000
    engine = SherpaSpeechEngine(VoiceSettings(_env_file=None, tts_phrase_cache_size=0))

    def generate(text, sid, speed, callback=None):
        part1 = np.full(int(sr * 0.2), 0.15, dtype=np.float32)
        part2 = np.full(int(sr * 0.2), -0.15, dtype=np.float32)
        if callback is not None:
            callback(part1, 0.5)
            callback(part2, 1.0)
        return SimpleNamespace(samples=np.concatenate([part1, part2]), sample_rate=sr)

    monkeypatch.setattr(
        engine,
        "_synthesizer",
        lambda: SimpleNamespace(generate=generate, num_speakers=55),
    )
    streamed = list(
        engine.synthesize_stream(
            "修复打断后状态错误回到 listening。",
            should_abort=lambda: False,
        )
    )
    assert len(streamed) == 1
    pcm_i16 = np.frombuffer(streamed[0].pcm, dtype="<i2")
    assert int(pcm_i16[0]) == 0
    assert int(pcm_i16[-1]) == 0
    active = np.flatnonzero(np.abs(pcm_i16.astype(np.int32)) >= 196)
    lead_ms = active[0] * 1000.0 / sr
    trail_ms = (pcm_i16.size - 1 - active[-1]) * 1000.0 / sr
    assert lead_ms >= 17.5
    assert trail_ms >= 238.0
    # Internal gap between the two C++ callback subchunks is padded to >=135ms.
    diffs = np.diff(active)
    assert diffs.max() * 1000.0 / sr >= 134.0


def test_voice_settings_hot_reloads_local_runtime_settings_and_reuses_local_engine(
    tmp_path, monkeypatch
):
    import os

    from claude_hub.services.voice import config as voice_config
    from claude_hub.services.voice import get_speech_engine, get_voice_settings

    monkeypatch.setattr(voice_config, "resolve_runtime_home", lambda: tmp_path)
    for key in list(os.environ):
        if key.startswith("CLAUDE_HUB_VOICE_"):
            monkeypatch.delenv(key, raising=False)
    get_voice_settings.cache_clear()
    monkeypatch.setattr(voice_service, "_engine", None)

    s1 = get_voice_settings()
    assert s1.service_url is None
    assert s1.default_voice is None
    eng1 = get_speech_engine(s1)

    settings_file = tmp_path / "local_runtime_settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "CLAUDE_HUB_VOICE_SERVICE_URL": "http://127.0.0.1:18490",
                "CLAUDE_HUB_VOICE_TTS_SERVICE_URL": "http://127.0.0.1:18491",
                "CLAUDE_HUB_VOICE_CLONE_SERVICE_URL": "http://127.0.0.1:18493",
                "CLAUDE_HUB_VOICE_DEFAULT_VOICE": "zzz_fairy",
            }
        ),
        encoding="utf-8",
    )

    s2 = get_voice_settings()
    assert s2 is not s1
    assert s2.service_url == "http://127.0.0.1:18490"
    assert s2.tts_service_url == "http://127.0.0.1:18491"
    assert s2.clone_service_url == "http://127.0.0.1:18493"
    assert s2.default_voice == "zzz_fairy"

    eng2 = get_speech_engine(s2)
    assert eng2 is not eng1
    assert eng2.local is eng1.local
    assert eng2.service is not None and eng2.service.base == "http://127.0.0.1:18490"
    assert eng2.tts_service is not None and eng2.tts_service.base == "http://127.0.0.1:18491"

    # Explicit environment variables take precedence over local_runtime_settings.json.
    monkeypatch.setenv("CLAUDE_HUB_VOICE_SERVICE_URL", "http://127.0.0.1:28490")
    s3 = get_voice_settings()
    assert s3.service_url == "http://127.0.0.1:28490"
    assert s3.default_voice == "zzz_fairy"
    get_voice_settings.cache_clear()
    monkeypatch.setattr(voice_service, "_engine", None)


def test_shared_backend_dotenv_loads_both_core_settings_and_voice_settings(tmp_path, monkeypatch):
    import os

    from claude_hub.config import Settings
    from claude_hub.services.voice import config as voice_config
    from claude_hub.services.voice import get_speech_engine, get_voice_settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(voice_config, "resolve_runtime_home", lambda: tmp_path / "runtime")
    for key in list(os.environ):
        if key.startswith("CLAUDE_HUB_VOICE_") or key in {
            "FRONTEND_URL",
            "CLAUDE_HUB_PORT",
            "PORT",
            "CURSOR_PROXY_URL",
        }:
            monkeypatch.delenv(key, raising=False)
    get_voice_settings.cache_clear()
    monkeypatch.setattr(voice_service, "_engine", None)

    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "\n".join(
            [
                "FRONTEND_URL=https://hub.example.test",
                "CLAUDE_HUB_PORT=18173",
                "CURSOR_PROXY_URL=direct",
                "CLAUDE_HUB_VOICE_BACKEND=auto",
                "CLAUDE_HUB_VOICE_SERVICE_URL=http://127.0.0.1:18490",
                "CLAUDE_HUB_VOICE_TTS_SERVICE_URL=http://127.0.0.1:18491",
                "CLAUDE_HUB_VOICE_CLONE_SERVICE_URL=http://127.0.0.1:18493",
                "CLAUDE_HUB_VOICE_DEFAULT_VOICE=zzz_fairy",
                "CLAUDE_HUB_VOICE_SERVICE_SPEAKER=Serena",
                "CLAUDE_HUB_VOICE_TTS_STREAM=false",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    core = Settings()
    assert core.frontend_url == "https://hub.example.test"
    assert core.port == 18173
    assert core.cursor_proxy_url is not None
    assert core.cursor_proxy_url.get_secret_value() == "direct"

    voice = get_voice_settings()
    assert voice.backend == "auto"
    assert voice.service_url == "http://127.0.0.1:18490"
    assert voice.tts_service_url == "http://127.0.0.1:18491"
    assert voice.clone_service_url == "http://127.0.0.1:18493"
    assert voice.default_voice == "zzz_fairy"
    assert voice.service_speaker == "Serena"
    assert voice.tts_stream is False

    engine = get_speech_engine(voice)
    assert engine.tts_service is not None and engine.tts_service.tts_stream is False
    assert engine.clone_service is not None and engine.clone_service.tts_stream is False

    get_voice_settings.cache_clear()
    monkeypatch.setattr(voice_service, "_engine", None)
