"""Standalone CPU inference, persistent HTTP framing and engine selection contracts."""

import argparse
import builtins
import importlib.util
import io
import json
import subprocess
import sys
import threading
import wave
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

SERVER = Path(__file__).resolve().parents[2] / "scripts/voice_service/server.py"


@pytest.fixture
def server_module():
    pytest.importorskip("numpy")
    spec = importlib.util.spec_from_file_location("standalone_voice_cpu_server", SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_sherpa(monkeypatch):
    np = pytest.importorskip("numpy")
    calls = SimpleNamespace(asr_configs=[], tts_configs=[], generations=[], recognitions=[])

    class Stream:
        def accept_waveform(self, rate, audio):
            calls.recognitions.append((rate, audio.copy()))

        result = SimpleNamespace(text="  够了  ")

    class Recognizer:
        @staticmethod
        def from_sense_voice(**kwargs):
            calls.asr_configs.append(kwargs)
            return Recognizer()

        def create_stream(self):
            return Stream()

        def decode_stream(self, stream):
            pass

    class Tts:
        num_speakers = 53

        def __init__(self, config):
            calls.tts_configs.append(config)

        def generate(self, text, sid, speed):
            calls.generations.append((text, sid, speed))
            # Deliberately non-24 kHz output tests OpenAI PCM resampling.
            return SimpleNamespace(
                samples=np.array([0.2, -0.2] * 160, np.float32), sample_rate=16000
            )

    monkeypatch.setitem(
        sys.modules,
        "sherpa_onnx",
        SimpleNamespace(
            OfflineRecognizer=Recognizer,
            OfflineTts=Tts,
            OfflineTtsConfig=SimpleNamespace,
            OfflineTtsModelConfig=SimpleNamespace,
            OfflineTtsKokoroModelConfig=SimpleNamespace,
        ),
    )
    return calls


def _args(**values):
    return argparse.Namespace(
        **{
            "engine": "auto",
            "device": "auto",
            "asr_model": None,
            "tts_model": None,
            "sherpa_models_dir": "/models",
            "threads": 6,
            "int8": False,
            **values,
        }
    )


def test_onnx_selection_never_imports_torch(server_module, fake_sherpa, monkeypatch):
    original = builtins.__import__

    def no_torch(name, *args, **kwargs):
        assert name != "torch" and not name.startswith("torch.")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_torch)
    # Module execution as well as construction is torch-free.
    spec = importlib.util.spec_from_file_location("voice_no_torch", SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for args in (_args(), _args(engine="onnx", tts_model="ignored", device="cuda:0")):
        models = module.create_models(args)
        assert models.device == "cpu"
        models.synthesize("你好", "Auto", None)
        assert models.transcribe(b"\0\0" * 160, "") == "够了"
    assert fake_sherpa.asr_configs[0]["num_threads"] == 6
    assert fake_sherpa.asr_configs[0]["provider"] == "cpu"
    assert fake_sherpa.tts_configs[0].model.num_threads == 6


def test_onnx_lru_and_speed(server_module, fake_sherpa):
    models = server_module.create_models(_args())
    first = models.synthesize("one", "Auto", None)
    with models.tts_lock:
        assert models.synthesize("one", "Auto", None) is first
    models.synthesize("one", "Auto", None, speed=1.3)
    models.synthesize("one", "Auto", "49", speed=1.3)
    assert len(fake_sherpa.generations) == 3
    for n in range(32):
        models.synthesize(str(n), "Auto", None)
    assert len(models.cache) == 32
    models.synthesize("one", "Auto", None)
    assert len(fake_sherpa.generations) == 36
    models.synthesize("x" * 65, "Auto", None)
    models.synthesize("x" * 65, "Auto", None)
    assert len(fake_sherpa.generations) == 38
    with pytest.raises(ValueError):
        models.synthesize("one", "Auto", "99")


@pytest.fixture
def http_server(server_module, fake_sherpa):
    connections = []

    class Handler(server_module.Handler):
        models = server_module.create_models(_args())

        def setup(self):
            super().setup()
            connections.append(self.client_address)

    server = server_module.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False, timeout=3
        ) as client:
            yield client, connections
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()


def _framed(response, status=200):
    assert response.status_code == status, response.text if status != 200 else ""
    assert response.http_version == "HTTP/1.1"
    assert int(response.headers["Content-Length"]) == len(response.content)


def test_real_http_keepalive_all_endpoints(http_server, fake_sherpa):
    client, connections = http_server
    health = client.get("/health")
    _framed(health)
    assert health.json()["device"] == "cpu"
    assert health.json()["tts"] and health.json()["asr"]
    asr = client.post("/asr", content=b"\0\0" * 160)
    _framed(asr)
    assert asr.json() == {"text": "够了"}
    tts = client.post("/tts", json={"text": "你好", "speed": 1.4})
    _framed(tts)
    assert tts.headers["X-Sample-Rate"] == "16000"
    pcm = client.post(
        "/v1/audio/speech", json={"input": "你好", "speed": 1.4, "response_format": "pcm"}
    )
    _framed(pcm)
    assert pcm.headers["X-Sample-Rate"] == "24000"
    assert len(pcm.content) == len(tts.content) * 3 // 2
    wav = client.post(
        "/v1/audio/speech", json={"input": "你好", "speed": 1.4, "response_format": "wav"}
    )
    _framed(wav)
    with wave.open(io.BytesIO(wav.content)) as clip:
        assert clip.getframerate() == 24000 and clip.getsampwidth() == 2
        assert clip.readframes(clip.getnframes()) == pcm.content
    assert len(fake_sherpa.generations) == 1
    assert len(connections) == 1
    assert all(
        response.extensions["network_stream"] is health.extensions["network_stream"]
        for response in (asr, tts, pcm, wav)
    )


@pytest.mark.parametrize(
    "path,body",
    [
        ("/tts", b"{bad"),
        ("/tts", b"[]"),
        ("/tts", b'{"text":""}'),
        ("/tts", b'{"text":"hi","speed":0}'),
        ("/tts", b'{"text":"hi","speed":NaN}'),
        ("/v1/audio/speech", b'{"input":"hi","response_format":"mp3"}'),
        ("/asr", b"x"),
    ],
)
def test_http_bad_payload_keeps_connection_framed(http_server, path, body):
    client, connections = http_server
    _framed(client.post(path, content=body), 400)
    _framed(client.get("/health"))
    assert len(connections) == 1


def test_http_unread_bodies_close_connection(http_server):
    client, connections = http_server
    _framed(client.post("/missing", content=b"ignored"), 404)
    _framed(client.get("/health"))
    assert len(connections) == 2
    _framed(client.post("/tts", content=b"x" * 10000), 413)
    _framed(client.get("/health"))
    assert len(connections) == 3


@pytest.mark.parametrize("available,device", [(False, "cpu"), (True, "cuda:0")])
def test_explicit_qwen_models_select_auto_device(server_module, monkeypatch, available, device):
    monkeypatch.setitem(
        sys.modules, "torch", SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: available))
    )
    calls = []
    monkeypatch.setattr(server_module, "Models", lambda *args: calls.append(args))
    server_module.create_models(_args(asr_model="Qwen/ASR"))
    assert calls == [(None, "Qwen/ASR", device, 6, False)]


@pytest.mark.parametrize(
    "flags,expected", [("amx_bf16", True), ("avx512_bf16", True), ("avx2", False)]
)
def test_bf16_hardware_detection(server_module, monkeypatch, flags, expected):
    monkeypatch.setattr(server_module.Path, "read_text", lambda path: flags)
    assert server_module.cpu_bf16_supported() is expected


@pytest.mark.parametrize(
    "bf16,int8,dtype", [(False, False, "fp32"), (True, False, "bf16"), (True, True, "fp32")]
)
def test_qwen_cpu_threads_and_dtype(server_module, monkeypatch, bf16, int8, dtype):
    calls = []
    torch = SimpleNamespace(
        bfloat16="bf16",
        float32="fp32",
        set_num_threads=lambda n: calls.append(("intra", n)),
        set_num_interop_threads=lambda n: calls.append(("inter", n)),
    )
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setattr(server_module, "cpu_bf16_supported", lambda: bf16)
    monkeypatch.setattr(
        server_module, "quantize_cpu", lambda model, torch: calls.append(("int8", model)) or model
    )

    def load(path, **kwargs):
        calls.append(("load", kwargs))
        return "model"

    monkeypatch.setitem(
        sys.modules,
        "qwen_asr",
        SimpleNamespace(Qwen3ASRModel=SimpleNamespace(from_pretrained=load)),
    )
    server_module.Models(None, "asr", "cpu", threads=8, int8=int8)
    assert calls[:2] == [("intra", 8), ("inter", 1)]
    assert calls[2][1]["dtype"] == dtype
    assert (calls[-1][0] == "int8") == int8


def test_shell_auto_cpu_setup_is_lightweight(tmp_path):
    import os

    bindir = tmp_path / "bin"
    bindir.mkdir()
    commands = tmp_path / "commands"
    uv = bindir / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\n')
    uv.chmod(0o755)
    nvidia = bindir / "nvidia-smi"
    nvidia.write_text("#!/bin/sh\nexit 1\n")
    nvidia.chmod(0o755)
    models = tmp_path / "models"
    models.mkdir()
    (models / "silero_vad.onnx").touch()
    (models / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17").mkdir()
    (models / "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20").mkdir()
    (models / "kokoro-multi-lang-v1_0").mkdir()
    # Every model `voice-models.sh` provisions is pre-created above, so setup must
    # never reach the network; a download attempt fails the run instead of quietly
    # turning this test into a multi-megabyte network dependency.
    curl = bindir / "curl"
    curl.write_text("#!/bin/sh\nexit 22\n")
    curl.chmod(0o755)
    result = subprocess.run(
        ["bash", str(SERVER.parent.parent / "voice-service.sh"), "setup"],
        env={
            **os.environ,
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "COMMAND_LOG": str(commands),
            "VOICE_SERVICE_HOME": str(tmp_path / "service"),
            "VOICE_DEVICE": "auto",
            "VOICE_CPU_ENGINE": "onnx",
            "CLAUDE_HUB_VOICE_MODELS_DIR": str(models),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    installed = commands.read_text()
    assert "cpu-venv" in installed and "sherpa-onnx" in installed
    assert "torch" not in installed and "vllm" not in installed


def test_shell_cpu_start_rejects_an_occupied_port(tmp_path, http_server):
    import os

    client, _ = http_server
    service_home = tmp_path / "service"
    bindir = service_home / "cpu-venv/bin"
    bindir.mkdir(parents=True)
    (bindir / "python").symlink_to(sys.executable)
    result = subprocess.run(
        ["bash", str(SERVER.parent.parent / "voice-service.sh"), "start"],
        env={
            **os.environ,
            "VOICE_SERVICE_HOME": str(service_home),
            "VOICE_DEVICE": "cpu",
            "VOICE_CPU_ENGINE": "onnx",
            "ASR_PORT": str(client.base_url.port),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "Address already in use" in result.stderr
    assert not (service_home / "cpu.pid").exists()
    _framed(client.get("/health"))


def test_dynamic_quantization_converts_module_or_keeps_unsupported_wrapper(server_module):
    calls = []

    class Module:
        def float(self):
            calls.append("float")
            return self

    linear = object()
    source = Module()
    replacement = Module()

    def quantize(module, kinds, dtype):
        calls.append((module, kinds, dtype))
        return replacement

    torch = SimpleNamespace(
        nn=SimpleNamespace(Module=Module, Linear=linear),
        qint8="qint8",
        ao=SimpleNamespace(quantization=SimpleNamespace(quantize_dynamic=quantize)),
    )
    wrapper = SimpleNamespace(model=source)
    assert server_module.quantize_cpu(wrapper, torch) is wrapper
    assert wrapper.model is replacement
    assert calls == ["float", (source, {linear}, "qint8")]
    unsupported = object()
    assert server_module.quantize_cpu(unsupported, torch) is unsupported


def test_onnx_asr_preserves_music_background_and_filters_nonspeech(http_server, fake_sherpa):
    np = pytest.importorskip("numpy")
    from claude_hub.services.voice import VoiceSettings
    from claude_hub.services.voice.intent import speech_intent
    from claude_hub.services.voice.service import VoiceServiceClient

    client, _ = http_server
    stream_cls = sys.modules["sherpa_onnx"].OfflineRecognizer.create_stream(None).__class__

    stream_cls.result = SimpleNamespace(text="开始部署新版本", event="<|Music|>")
    music_resp = client.post("/asr", content=b"\0\0" * 160)
    _framed(music_resp)
    assert music_resp.json() == {"text": "开始部署新版本", "background": True}

    svc_client = VoiceServiceClient(VoiceSettings(_env_file=None, service_url=str(client.base_url)))
    recognized = svc_client.transcribe(np.zeros(160, np.float32))
    assert recognized == "开始部署新版本"
    assert getattr(recognized, "background", False) is True
    assert (
        speech_intent(recognized, overlapping=getattr(recognized, "background", False)) == "confirm"
    )

    stream_cls.result = SimpleNamespace(text="咳咳", event="<|Cough|>")
    cough_resp = client.post("/asr", content=b"\0\0" * 160)
    _framed(cough_resp)
    assert cough_resp.json() == {"text": ""}


def test_onnx_server_prefers_distilled_fairy_speaker_and_normalizes_oov(
    server_module, fake_sherpa, tmp_path, monkeypatch
):
    fairy_dir = tmp_path / "kokoro-fairy-v1_0"
    fairy_dir.mkdir(parents=True)
    (fairy_dir / "model.onnx").write_bytes(b"onnx")
    (fairy_dir / "voices.bin").write_bytes(b"voices")
    monkeypatch.setattr(sys.modules["sherpa_onnx"].OfflineTts, "num_speakers", 55)

    models = server_module.create_models(_args(sherpa_models_dir=str(tmp_path)))
    assert models.tts_name == "kokoro-fairy-v1_0"
    models.synthesize("检查 CPU WebSocket 状态", "Chinese", None)
    models.synthesize("标准播报", "Chinese", "kokoro_zh")
    text0, sid0, _ = fake_sherpa.generations[-2]
    text1, sid1, _ = fake_sherpa.generations[-1]
    assert sid0 == 54
    assert "c p u" in text0 and "web socket" in text0
    assert sid1 == 50 and text1 == "标准播报"
