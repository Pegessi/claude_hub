"""Standalone CPU/GPU speech service, independent of the Hub Python environment.

With no model arguments, SenseVoice int8 and Kokoro run on CPU using only
sherpa-onnx and numpy. Explicit Qwen models opt into the separate torch stack.
Both modes serve /health, /asr (16 kHz PCM16), /tts and /v1/audio/speech.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import math
import os
import re
import threading
import time
import wave
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

import numpy as np

try:
    import zhconv
except ImportError:
    zhconv = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("voice-service")

MAX_TEXT_CHARS = 2000
MAX_AUDIO_BYTES = 16_000 * 2 * 60
ASR_MODEL_DIR = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
TTS_MODEL_DIR = "kokoro-multi-lang-v1_0"
DISTILLED_FAIRY_MODEL_DIR = "kokoro-fairy-v1_0"
CLASSIC_KOKORO_SPEAKER_ID = 50
DISTILLED_FAIRY_SPEAKER_ID = 54

_CAMEL_1 = re.compile(r"([A-Z]{2,})([A-Z][a-z])")
_CAMEL_2 = re.compile(r"([a-z0-9])([A-Z])")
_DEV_WORDS = {
    "websocket": "web socket",
    "websockets": "web sockets",
    "typescript": "type script",
    "javascript": "java script",
    "playwright": "play right",
    "sqlite": "s q l lite",
    "worktree": "work tree",
    "worktrees": "work trees",
    "typecheck": "type check",
    "pytest": "pie test",
    "vitest": "v i test",
    "vite": "v i t e",
    "pnpm": "p n p m",
    "subagent": "sub agent",
    "subagents": "sub agents",
    "codebase": "code base",
    "frontend": "front end",
    "backend": "back end",
    "config": "con fig",
    "configs": "con figs",
    "onnx": "o n n x",
    "vue": "view",
    "json": "jason",
    "yaml": "y a m l",
    "toml": "t o m l",
}
_DEV_WORDS_RE = re.compile(
    r"\b(" + "|".join(sorted(_DEV_WORDS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
_ACRONYMS_RE = re.compile(
    r"\b(?:CPU|CPUs|GPU|GPUs|API|APIs|PR|PRs|MR|MRs|CI|CD|UI|UX|CLI|SDK|"
    r"LLM|LLMs|ASR|TTS|VAD|SSE|WS|HTTP|HTTPS|URL|URLs|SSH|SQL|HTML|CSS|"
    r"DOM|UUID|PID|OOM|RTF|QPS|RPS|TTFT|TTFA)\b"
)


def normalize_cpu_tts_text(text: str) -> str:
    if not text or not re.search(r"[A-Za-z]", text):
        return text
    expanded = _DEV_WORDS_RE.sub(lambda m: _DEV_WORDS[m.group(0).lower()], text)
    expanded = _CAMEL_1.sub(r"\1 \2", expanded)
    expanded = _CAMEL_2.sub(r"\1 \2", expanded)
    expanded = _ACRONYMS_RE.sub(lambda m: " ".join(ch.lower() for ch in m.group(0)), expanded)
    expanded = re.sub(r"[A-Za-z]+", lambda m: m.group(0).lower(), expanded)
    return expanded


def default_cpu_threads() -> int:
    # Same measured cap as VoiceSettings; this lightweight server has no Hub dependency.
    return min(12, max(2, (os.cpu_count() or 4) // 2))


def resample(audio: Any, count: int) -> Any:
    if not len(audio) or not count:
        return np.empty(0, dtype=np.float32)
    idx = np.linspace(0, len(audio) - 1, count, dtype=np.float32)
    i0 = idx.astype(np.int32)
    frac = idx - i0.astype(np.float32)
    i1 = np.minimum(i0 + 1, len(audio) - 1)
    return audio[i0] * (1.0 - frac) + audio[i1] * frac


class RecognizedText(str):
    """Recognized words; ``background`` marks speech mixed with music."""

    background: bool

    def __new__(cls, text: str, *, background: bool = False) -> "RecognizedText":
        value = super().__new__(cls, text)
        value.background = background
        return value


class OnnxModels:
    """Lightweight CPU deployment; no torch or backend dependencies are imported."""

    def __init__(self, models_dir: Path, threads: int) -> None:
        import sherpa_onnx as sherpa

        root = models_dir.expanduser()
        distilled_tts = root / DISTILLED_FAIRY_MODEL_DIR
        use_distilled = (distilled_tts / "model.onnx").exists() and (
            distilled_tts / "voices.bin"
        ).exists()
        tts_dir_name = DISTILLED_FAIRY_MODEL_DIR if use_distilled else TTS_MODEL_DIR
        asr, tts = root / ASR_MODEL_DIR, root / tts_dir_name
        fallback_tts = root / TTS_MODEL_DIR

        def tts_asset(name: str) -> Path:
            primary = tts / name
            return primary if primary.exists() else fallback_tts / name

        self.device = "cpu"
        self.asr_name, self.tts_name = ASR_MODEL_DIR, tts_dir_name
        self.asr_lock = threading.Lock()
        self.tts_lock = threading.Lock()
        self.cache_lock = threading.Lock()
        self.cache: OrderedDict[tuple[int, float, str], tuple[bytes, int]] = (
            OrderedDict()
        )
        self.asr = sherpa.OfflineRecognizer.from_sense_voice(
            model=str(asr / "model.int8.onnx"),
            tokens=str(asr / "tokens.txt"),
            num_threads=threads,
            use_itn=True,
            language="auto",
            provider="cpu",
        )
        lexicons = [tts_asset("lexicon-us-en.txt"), tts_asset("lexicon-zh.txt")]
        fsts = [tts_asset(name) for name in ("date-zh.fst", "number-zh.fst", "phone-zh.fst")]
        self.tts = sherpa.OfflineTts(
            sherpa.OfflineTtsConfig(
                model=sherpa.OfflineTtsModelConfig(
                    kokoro=sherpa.OfflineTtsKokoroModelConfig(
                        model=str(tts / "model.onnx"),
                        voices=str(tts / "voices.bin"),
                        tokens=str(tts_asset("tokens.txt")),
                        data_dir=str(tts_asset("espeak-ng-data")),
                        dict_dir=str(tts_asset("dict")),
                        lexicon=",".join(str(p) for p in lexicons if p.exists()),
                    ),
                    num_threads=threads,
                    provider="cpu",
                ),
                rule_fsts=",".join(str(p) for p in fsts if p.exists()),
                max_num_sentences=1,
            )
        )

    def _cached(self, key: tuple[int, float, str]) -> Optional[tuple[bytes, int]]:
        with self.cache_lock:
            result = self.cache.get(key)
            if result is not None:
                self.cache.move_to_end(key)
            return result

    def _resolve_sid(self, speaker: Optional[str]) -> int:
        has_fairy = self.tts.num_speakers > DISTILLED_FAIRY_SPEAKER_ID
        if speaker is not None:
            raw = str(speaker).strip()
            if raw.isdigit():
                return int(raw)
            lowered = raw.lower()
            if lowered in {"kokoro_zh", "kokoro", "xiaoxiao"}:
                return CLASSIC_KOKORO_SPEAKER_ID
            if lowered == "fairy_cpu" or (lowered and "fairy" in lowered):
                return DISTILLED_FAIRY_SPEAKER_ID if has_fairy else CLASSIC_KOKORO_SPEAKER_ID
        return DISTILLED_FAIRY_SPEAKER_ID if has_fairy else CLASSIC_KOKORO_SPEAKER_ID

    def synthesize(
        self,
        text: str,
        language: str,
        speaker: Optional[str],
        speed: Optional[float] = None,
    ) -> tuple[bytes, int]:
        sid = self._resolve_sid(speaker)
        if not 0 <= sid < self.tts.num_speakers:
            raise ValueError("unknown speaker id")
        norm_text = normalize_cpu_tts_text(text)
        default_speed = 1.0 if sid == DISTILLED_FAIRY_SPEAKER_ID else 1.1
        effective_speed = default_speed if speed is None else float(speed)
        key = (sid, round(effective_speed, 2), norm_text)
        cacheable = len(norm_text) <= 64
        cached = self._cached(key) if cacheable else None
        if cached is not None:
            return cached
        with self.tts_lock:
            cached = self._cached(key) if cacheable else None
            if cached is not None:
                return cached
            audio = self.tts.generate(norm_text, sid=sid, speed=effective_speed)
            samples = np.clip(np.asarray(audio.samples, dtype=np.float32), -1, 1)
            result = ((samples * 32767).astype("<i2").tobytes(), int(audio.sample_rate))
            if cacheable and result[0]:
                with self.cache_lock:
                    self.cache[key] = result
                    self.cache.move_to_end(key)
                    while len(self.cache) > 32:
                        self.cache.popitem(last=False)
            return result

    def transcribe(self, pcm: bytes, context: str) -> str:
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        with self.asr_lock:
            stream = self.asr.create_stream()
            stream.accept_waveform(16_000, audio)
            self.asr.decode_stream(stream)
            event = str(getattr(stream.result, "event", "") or "").strip().strip("<|>")
            text = str(stream.result.text).strip()
        if zhconv and text:
            text = zhconv.convert(text, "zh-cn")
        if event in {"BGM", "Music"}:
            return RecognizedText(text, background=True)
        if event and event not in {"Speech", "Speech_Noise"}:
            return ""
        return text


def cpu_bf16_supported() -> bool:
    try:
        flags = Path("/proc/cpuinfo").read_text()
    except OSError:
        return False
    return "amx_bf16" in flags or "avx512_bf16" in flags


def quantize_cpu(model: Any, torch: Any) -> Any:
    """Qwen wrappers expose their torch module as .model; unsupported stacks stay usable."""
    module = getattr(model, "model", None)
    if not isinstance(module, torch.nn.Module):
        log.warning("Dynamic int8 unavailable: model has no torch module")
        return model
    try:
        # Dynamic quantization requires float32 weights and activations.
        model.model = torch.ao.quantization.quantize_dynamic(
            module.float(), {torch.nn.Linear}, dtype=torch.qint8
        )
    except (RuntimeError, TypeError, NotImplementedError, AttributeError) as exc:
        log.warning("Dynamic int8 unavailable: %s", exc)
    return model


class Models:
    def __init__(
        self,
        tts_dir: Optional[str],
        asr_dir: Optional[str],
        device: str,
        threads: Optional[int] = None,
        int8: bool = False,
    ) -> None:
        import torch

        self.torch = torch
        self.device = device
        self.tts: Any = None
        self.asr: Any = None
        self.tts_name = Path(tts_dir).name if tts_dir else None
        self.asr_name = Path(asr_dir).name if asr_dir else None
        self.tts_lock = threading.Lock()
        self.asr_lock = threading.Lock()
        torch.set_num_threads(threads or default_cpu_threads())
        dtype = torch.bfloat16
        if device == "cpu":
            torch.set_num_interop_threads(1)
            dtype = (
                torch.bfloat16 if cpu_bf16_supported() and not int8 else torch.float32
            )
        if tts_dir:
            from qwen_tts import Qwen3TTSModel

            started = time.time()
            self.tts = Qwen3TTSModel.from_pretrained(
                tts_dir,
                device_map=device,
                dtype=dtype,
                attn_implementation="sdpa",
            )
            if int8 and device == "cpu":
                self.tts = quantize_cpu(self.tts, torch)
            log.info("TTS %s loaded in %.1fs", self.tts_name, time.time() - started)
            self.synthesize("你好。", "Chinese", None)
        if asr_dir:
            from qwen_asr import Qwen3ASRModel

            started = time.time()
            self.asr = Qwen3ASRModel.from_pretrained(
                asr_dir,
                dtype=dtype,
                device_map=device,
                attn_implementation="sdpa",
                max_new_tokens=256,
            )
            thinker = getattr(getattr(self.asr, "model", None), "thinker", None)
            gen_cfg = getattr(thinker, "generation_config", None)
            if gen_cfg is not None and getattr(gen_cfg, "pad_token_id", None) is None:
                gen_cfg.pad_token_id = 151643
            if int8 and device == "cpu":
                self.asr = quantize_cpu(self.asr, torch)
            log.info("ASR %s loaded in %.1fs", self.asr_name, time.time() - started)

    def synthesize(
        self,
        text: str,
        language: str,
        speaker: Optional[str],
        speed: Optional[float] = None,
    ) -> tuple[bytes, int]:
        speakers = self.tts.get_supported_speakers()
        chosen = (
            speaker
            if speaker in speakers
            else ("Serena" if "Serena" in speakers else speakers[0])
        )
        with self.tts_lock, self.torch.inference_mode():
            wavs, rate = self.tts.generate_custom_voice(
                text=text, language=language or "Auto", speaker=chosen
            )
        audio = np.clip(np.asarray(wavs[0], dtype=np.float32), -1, 1)
        if speed is not None and speed != 1.0:
            # Qwen CustomVoice has no native speed control; adjust playback duration.
            audio = resample(audio, int(len(audio) / speed))
        return (audio * 32767).astype("<i2").tobytes(), int(rate)

    def transcribe(self, pcm: bytes, context: str) -> str:
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        duration_sec = len(audio) / 16_000.0
        if len(audio):
            # Pad 120 ms of silence on both ends so convolutional audio frames never clip edge syllables.
            audio = np.pad(audio, (1920, 1920), mode="constant", constant_values=0.0)
        # Bound token budget to speech duration so breath/hesitation clips can never loop for 256 steps.
        dynamic_budget = min(256, max(24, int(duration_sec * 10) + 20))
        with self.asr_lock, self.torch.inference_mode():
            self.asr.max_new_tokens = dynamic_budget
            results = self.asr.transcribe(
                audio=(audio, 16_000), context=context, language=None
            )
        text = str(results[0].text).strip()
        return zhconv.convert(text, "zh-cn") if zhconv else text


class Handler(BaseHTTPRequestHandler):
    models: Any
    protocol_version = "HTTP/1.1"
    # Avoid delayed-ACK/Nagle stalls between the headers and small cached PCM bodies.
    disable_nagle_algorithm = True
    timeout = 30

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug(fmt, *args)

    def _response(
        self, status: int, body: bytes, content_type: str, rate: Optional[int] = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if rate is not None:
            self.send_header("X-Sample-Rate", str(rate))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._response(
            status, json.dumps(payload, ensure_ascii=False).encode(), "application/json"
        )

    def _body(self, limit: int) -> Optional[bytes]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if self.headers.get("Transfer-Encoding") or length <= 0 or length > limit:
            # An unread body must never be interpreted as the next keep-alive request.
            self.close_connection = True
            self._json(413 if length > limit else 400, {"error": "bad body size"})
            return None
        raw = self.rfile.read(length)
        if len(raw) != length:
            self.close_connection = True
            self._json(400, {"error": "incomplete body"})
            return None
        return raw

    def do_GET(self) -> None:
        # GET bodies are unsupported; close rather than leave bytes on the stream.
        if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
        if self.path != "/health":
            return self._json(404, {"error": "not found"})
        m = self.models
        self._json(
            200,
            {
                "tts": m.tts_name if m.tts is not None else None,
                "asr": m.asr_name if m.asr is not None else None,
                "device": m.device,
                "pid": os.getpid(),
            },
        )

    def do_POST(self) -> None:
        m = self.models
        try:
            if self.path in {"/tts", "/v1/audio/speech"} and m.tts is not None:
                raw = self._body(MAX_TEXT_CHARS * 4 + 1024)
                if raw is None:
                    return
                req = json.loads(raw)
                if not isinstance(req, dict):
                    raise ValueError("expected JSON object")
                openai = self.path == "/v1/audio/speech"
                text = str(req.get("input" if openai else "text") or "").strip()[
                    :MAX_TEXT_CHARS
                ]
                if not text:
                    raise ValueError("empty text")
                speed = float(req["speed"]) if req.get("speed") is not None else None
                if speed is not None and (
                    not math.isfinite(speed) or not 0.3 < speed <= 3.0
                ):
                    raise ValueError("speed must be above 0.3 and at most 3.0")
                fmt = req.get("response_format", "pcm") if openai else "pcm"
                if fmt not in {"pcm", "wav"}:
                    raise ValueError("response_format must be pcm or wav")
                pcm, rate = m.synthesize(
                    text,
                    str(req.get("language") or "Auto"),
                    req.get("voice" if openai else "speaker"),
                    speed=speed,
                )
                if openai and rate != 24000:
                    audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
                    pcm = (
                        resample(audio, int(len(audio) * 24000 / rate))
                        .astype("<i2")
                        .tobytes()
                    )
                    rate = 24000
                if fmt == "wav":
                    out = io.BytesIO()
                    with wave.open(out, "wb") as clip:
                        clip.setnchannels(1)
                        clip.setsampwidth(2)
                        clip.setframerate(rate)
                        clip.writeframes(pcm)
                    pcm = out.getvalue()
                self._response(
                    200,
                    pcm,
                    "audio/wav" if fmt == "wav" else "application/octet-stream",
                    rate,
                )
            elif self.path == "/asr" and m.asr is not None:
                raw = self._body(MAX_AUDIO_BYTES)
                if raw is None:
                    return
                if len(raw) % 2:
                    raise ValueError("expected PCM16 samples")
                result = m.transcribe(raw, unquote(self.headers.get("X-Context") or ""))
                payload: dict[str, Any] = {"text": str(result)}
                if getattr(result, "background", False):
                    payload["background"] = True
                self._json(200, payload)
            else:
                self.close_connection = True
                self._json(404, {"error": "capability not loaded"})
        except (ValueError, TypeError) as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:
            log.exception("request failed")
            self.close_connection = True
            self._json(500, {"error": type(exc).__name__})


def create_models(args: argparse.Namespace) -> Any:
    engine = args.engine
    if engine == "auto":
        engine = "qwen" if args.tts_model or args.asr_model else "onnx"
    if engine == "onnx":
        return OnnxModels(Path(args.sherpa_models_dir), args.threads)
    import torch

    device = args.device
    if device == "auto":
        device = "cuda:0" if torch.cuda.is_available() else "cpu"
    if device.startswith("cuda") and not torch.cuda.is_available():
        raise ValueError("No CUDA GPU available; choose --device cpu or --engine onnx")
    if not (args.tts_model or args.asr_model):
        raise ValueError("Qwen needs --tts-model and/or --asr-model")
    return Models(args.tts_model, args.asr_model, device, args.threads, args.int8)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("auto", "onnx", "qwen"), default="auto")
    parser.add_argument("--tts-model")
    parser.add_argument("--asr-model")
    parser.add_argument("--device", default="auto")
    parser.add_argument(
        "--sherpa-models-dir",
        default=os.environ.get(
            "CLAUDE_HUB_VOICE_MODELS_DIR",
            str(Path.home() / ".cache/claude-hub/voice-models"),
        ),
    )
    parser.add_argument("--threads", type=int, default=default_cpu_threads())
    parser.add_argument("--int8", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18490)
    args = parser.parse_args()
    if not 1 <= args.threads <= 32:
        parser.error("--threads must be between 1 and 32")
    if args.device not in {"auto", "cpu"} and not (
        args.device.startswith("cuda:") and args.device[5:].isdigit()
    ):
        parser.error("--device must be auto, cpu or cuda:N")
    try:
        Handler.models = create_models(args)
    except ValueError as exc:
        parser.error(str(exc))
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        log.info("voice service on http://%s:%d", *server.server_address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
