"""Optional GPU voice model service with automatic CPU fallback.

``scripts/voice_service/server.py`` runs larger speech models (Qwen3-TTS,
Qwen3-ASR) on a GPU in its own environment. The Hub talks to it over local HTTP:

- ``GET /health`` -> ``{"tts": name|null, "asr": name|null, "device": ...}``
- ``POST /tts`` JSON ``{text, language, speaker}`` -> raw PCM16, ``X-Sample-Rate``
- ``POST /asr`` raw 16 kHz PCM16 (``X-Context`` hint) -> ``{"text": ...}``

Speech synthesis can instead come from any OpenAI-compatible ``/v1/audio/speech``
server (``CLAUDE_HUB_VOICE_TTS_SERVICE_URL``), e.g. vLLM-Omni serving Qwen3-TTS
with streaming and CUDA graphs; ``scripts/voice-service.sh`` sets that up.

``HybridSpeechEngine`` always keeps the in-process CPU engine for VAD and as a
fallback. With ``CLAUDE_HUB_VOICE_BACKEND=auto`` it uses the service while it is
healthy and returns to CPU per request when the service fails or is absent, so
voice keeps working on machines without a GPU.
"""

from __future__ import annotations

import base64
import contextlib
import inspect
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Generator, Iterator, List, Optional, Sequence
from urllib.parse import quote

import httpx

from .config import VoiceSettings
from .engine import (
    EngineStatus,
    RecognizedText,
    SherpaSpeechEngine,
    Speech,
    SpeechCache,
    SpeechSegmenter,
)
from .profiles import VoiceProfile, load_profiles

logger = logging.getLogger(__name__)

_CJK = re.compile(r"[一-鿿]")
HEALTH_TTL_SECONDS = 15.0
FAILURE_BACKOFF_SECONDS = 30.0
MIN_STREAM_FIRST_CHUNK_BYTES = 4800  # 0.1s @ 24kHz PCM16
SPEAKER_GUARD_STREAM_SECONDS = 1.2


def _iter_sse_pcm_chunks(
    response: httpx.Response,
    *,
    sample_rate: int,
    min_first_bytes: int = MIN_STREAM_FIRST_CHUNK_BYTES,
    error_prefix: str = "TTS service",
) -> Iterator[Speech]:
    pending = bytearray()
    yielded_any = False
    for raw_line in response.iter_lines():
        line = raw_line.strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
            if event_name == "speech.audio.done":
                break
            continue
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if not data_str:
            continue
        if data_str == "[DONE]":
            break
        try:
            payload = json.loads(data_str)
        except ValueError:
            raise VoiceServiceError(f"{error_prefix} returned invalid SSE JSON") from None
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind == "speech.audio.done":
            break
        if kind == "error" or "error" in payload:
            raise VoiceServiceError(f"{error_prefix} returned stream error")
        b64_audio = payload.get("audio")
        if not isinstance(b64_audio, str) or not b64_audio:
            continue
        try:
            raw_pcm = base64.b64decode(b64_audio)
        except ValueError:
            raise VoiceServiceError(f"{error_prefix} returned invalid base64 audio") from None
        if not raw_pcm:
            continue
        pending.extend(raw_pcm)
        usable = len(pending) - (len(pending) % 2)
        if usable <= 0:
            continue
        if not yielded_any and usable < min_first_bytes:
            continue
        chunk = bytes(pending[:usable])
        del pending[:usable]
        yielded_any = True
        yield Speech(chunk, sample_rate)

    usable = len(pending) - (len(pending) % 2)
    if usable > 0:
        yielded_any = True
        yield Speech(bytes(pending[:usable]), sample_rate)
    if not yielded_any:
        raise VoiceServiceError(f"{error_prefix} returned no audio")


def _iter_raw_pcm_chunks(
    response: httpx.Response,
    *,
    sample_rate: int,
    min_first_bytes: int = MIN_STREAM_FIRST_CHUNK_BYTES,
    error_prefix: str = "TTS service",
) -> Iterator[Speech]:
    pending = bytearray()
    yielded_any = False
    for raw_pcm in response.iter_bytes():
        if not raw_pcm:
            continue
        pending.extend(raw_pcm)
        usable = len(pending) - (len(pending) % 2)
        if usable <= 0:
            continue
        if not yielded_any and usable < min_first_bytes:
            continue
        chunk = bytes(pending[:usable])
        del pending[:usable]
        yielded_any = True
        yield Speech(chunk, sample_rate)

    usable = len(pending) - (len(pending) % 2)
    if usable > 0:
        yielded_any = True
        yield Speech(bytes(pending[:usable]), sample_rate)
    if not yielded_any:
        raise VoiceServiceError(f"{error_prefix} returned no audio")


class VoiceServiceError(RuntimeError):
    pass


class VoiceServiceClient:
    def __init__(
        self,
        settings: VoiceSettings,
        transport: Optional[httpx.BaseTransport] = None,
        base_url: Optional[str] = None,
    ) -> None:
        self.settings = settings
        self.base = (base_url if base_url is not None else settings.service_url or "").rstrip("/")
        self._client = httpx.Client(
            timeout=httpx.Timeout(settings.service_timeout_seconds, connect=2.0),
            trust_env=False,  # local service; never route through a proxy
            transport=transport,
        )
        self._lock = threading.Lock()
        self._health: Optional[Dict[str, Any]] = None
        self._checked_at = 0.0
        self._down_until = 0.0

    def health(self) -> Optional[Dict[str, Any]]:
        """Return cached service capabilities, or None while it is unavailable."""
        if not self.base:
            return None
        now = time.monotonic()
        with self._lock:
            if now < self._down_until:
                return None
            if self._health is not None and now - self._checked_at < HEALTH_TTL_SECONDS:
                return self._health
        health = self._probe()
        if health is None:
            self.mark_failed()
            return None
        with self._lock:
            self._health, self._checked_at = health, now
        return health

    def _probe(self) -> Optional[Dict[str, Any]]:
        try:
            response = self._client.get(f"{self.base}/health", timeout=2.0)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def mark_failed(self) -> None:
        with self._lock:
            self._health = None
            self._down_until = time.monotonic() + FAILURE_BACKOFF_SECONDS

    def synthesize(self, text: str, *, speed: Optional[float] = None) -> Speech:
        language = "Chinese" if _CJK.search(text) else "English"
        body: Dict[str, Any] = {
            "text": text,
            "language": language,
            "speaker": self.settings.service_speaker,
        }
        if speed is not None:
            body["speed"] = speed
        try:
            response = self._client.post(f"{self.base}/tts", json=body)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise VoiceServiceError(f"voice service TTS failed: {type(exc).__name__}") from None
        rate = int(response.headers.get("X-Sample-Rate", "24000"))
        return Speech(response.content, rate)

    def transcribe(self, samples: Any) -> str:
        import numpy as np

        pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1, 1) * 32767).astype("<i2")
        headers = {"Content-Type": "application/octet-stream"}
        if self.settings.service_asr_context:
            headers["X-Context"] = quote(self.settings.service_asr_context)
        try:
            response = self._client.post(f"{self.base}/asr", content=pcm.tobytes(), headers=headers)
            response.raise_for_status()
            payload = json.loads(response.content)
            text = str(payload.get("text") or "").strip()
            if payload.get("background"):
                return RecognizedText(text, background=True)
            return text
        except (httpx.HTTPError, ValueError) as exc:
            raise VoiceServiceError(f"voice service ASR failed: {type(exc).__name__}") from None


class OpenAISpeechClient(VoiceServiceClient):
    """Synthesis through an OpenAI-compatible ``/v1/audio/speech`` server."""

    def __init__(
        self,
        settings: VoiceSettings,
        transport: Optional[httpx.BaseTransport] = None,
        *,
        tts_stream: Optional[bool] = None,
    ) -> None:
        super().__init__(settings, transport, base_url=settings.tts_service_url or "")
        self.tts_stream: bool = (
            bool(getattr(settings, "tts_stream", True)) if tts_stream is None else tts_stream
        )

    def _probe(self) -> Optional[Dict[str, Any]]:
        try:
            response = self._client.get(f"{self.base}/health", timeout=2.0)
            response.raise_for_status()
        except httpx.HTTPError:
            return None
        device: Optional[str] = None
        with contextlib.suppress(ValueError):
            body = response.json()
            if isinstance(body, dict) and isinstance(body.get("device"), str):
                device = body["device"]
        return {
            "tts": self.settings.tts_service_model,
            "asr": None,
            **({"device": device} if device else {}),
        }

    def _speech_body(
        self, text: str, *, speed: Optional[float] = None, stream: bool = False
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": self.settings.tts_service_model,
            "input": text,
            "voice": self.settings.service_speaker,
            "language": "Chinese" if _CJK.search(text) else "English",
            "response_format": "pcm",
        }
        if speed is not None:
            body["speed"] = speed
        if stream:
            body["stream"] = True
        return body

    def _stream_speech_response(
        self,
        body: Dict[str, Any],
        *,
        error_prefix: str = "TTS service",
        base_url: Optional[str] = None,
    ) -> Generator[Speech, None, None]:
        sample_rate = self.settings.tts_service_sample_rate
        target_base = (base_url or self.base).rstrip("/")
        try:
            with self._client.stream(
                "POST", f"{target_base}/v1/audio/speech", json=body
            ) as response:
                response.raise_for_status()
                content_type = (response.headers.get("content-type") or "").lower()
                if "text/event-stream" in content_type:
                    yield from _iter_sse_pcm_chunks(
                        response,
                        sample_rate=sample_rate,
                        min_first_bytes=MIN_STREAM_FIRST_CHUNK_BYTES,
                        error_prefix=error_prefix,
                    )
                else:
                    yield from _iter_raw_pcm_chunks(
                        response,
                        sample_rate=sample_rate,
                        min_first_bytes=MIN_STREAM_FIRST_CHUNK_BYTES,
                        error_prefix=error_prefix,
                    )
        except httpx.HTTPError as exc:
            raise VoiceServiceError(f"{error_prefix} failed: {type(exc).__name__}") from None

    def synthesize(self, text: str, *, speed: Optional[float] = None) -> Speech:
        body = self._speech_body(text, speed=speed, stream=False)
        try:
            response = self._client.post(f"{self.base}/v1/audio/speech", json=body)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise VoiceServiceError(f"TTS service failed: {type(exc).__name__}") from None
        if not response.content:
            raise VoiceServiceError("TTS service returned no audio")
        return Speech(response.content, self.settings.tts_service_sample_rate)

    def synthesize_stream(self, text: str, *, speed: Optional[float] = None) -> Iterator[Speech]:
        if not self.tts_stream:
            yield self.synthesize(text, speed=speed)
            return
        body = self._speech_body(text, speed=speed, stream=True)
        yield from self._stream_speech_response(body, error_prefix="TTS service")

    def transcribe(self, samples: Any) -> str:
        raise VoiceServiceError("the TTS service does not recognize speech")


class SpeakerGuard:
    """Speaker-embedding similarity to a reference clip (sherpa-onnx, CPU).

    Voice cloning occasionally drifts to a different voice, mostly when speaking
    a language absent from the reference. A low similarity triggers a retry.
    """

    def __init__(self, model_path: Path, num_threads: int = 2) -> None:
        import sherpa_onnx

        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(model_path), num_threads=num_threads
            )
        )
        self._lock = threading.Lock()
        self._references: Dict[str, Any] = {}

    def _embed(self, pcm: bytes, rate: int) -> Any:
        import numpy as np

        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        if rate != 16_000:
            n = int(len(audio) * 16_000 / rate)
            if n and len(audio):
                idx = np.linspace(0, len(audio) - 1, n, dtype=np.float32)
                i0 = idx.astype(np.int32)
                frac = idx - i0.astype(np.float32)
                i1 = np.minimum(i0 + 1, len(audio) - 1)
                audio = audio[i0] * (1.0 - frac) + audio[i1] * frac
            else:
                audio = np.empty(0, dtype=np.float32)
        with self._lock:
            stream = self._extractor.create_stream()
            stream.accept_waveform(16_000, audio.astype(np.float32))
            stream.input_finished()
            vector = np.asarray(self._extractor.compute(stream), dtype=np.float32)
        return vector / (np.linalg.norm(vector) + 1e-9)

    def similarity(self, profile: VoiceProfile, speech: Speech) -> float:
        reference = self._references.get(profile.id)
        if reference is None:
            reference = self._references[profile.id] = self._embed(*profile.ref_pcm())
        return float(self._embed(speech.pcm, speech.sample_rate) @ reference)


class CloneSpeechClient(OpenAISpeechClient):
    """Speaks in a profile's voice through an OpenAI-compatible clone server."""

    def __init__(
        self,
        settings: VoiceSettings,
        transport: Optional[httpx.BaseTransport] = None,
        *,
        tts_stream: Optional[bool] = None,
    ) -> None:
        VoiceServiceClient.__init__(
            self, settings, transport, base_url=settings.clone_service_url or ""
        )
        self.tts_stream = (
            bool(getattr(settings, "tts_stream", True)) if tts_stream is None else tts_stream
        )
        self._endpoint_health: Dict[str, tuple[float, bool]] = {}
        self.guard: Optional[SpeakerGuard] = None
        model = settings.model_path(settings.speaker_model)
        if model.exists():
            try:
                self.guard = SpeakerGuard(model, num_threads=min(4, settings.num_threads))
            except Exception:  # missing extra or bad model: clone without the guard
                logger.warning("Speaker guard unavailable; cloned voices are not checked")

    def _probe(self) -> Optional[Dict[str, Any]]:
        health = super()._probe()
        return {"tts": self.settings.clone_service_model, "asr": None} if health else None

    def target_base(self, profile: VoiceProfile) -> str:
        return profile.service_url.rstrip("/") if profile.service_url else self.base

    def profile_healthy(self, profile: VoiceProfile) -> bool:
        if not profile.service_url:
            return bool(self.health())
        base = profile.service_url.rstrip("/")
        now = time.monotonic()
        cached = self._endpoint_health.get(base)
        if cached is not None:
            checked_at, ok = cached
            ttl = HEALTH_TTL_SECONDS if ok else FAILURE_BACKOFF_SECONDS
            if now - checked_at < ttl:
                return ok
        try:
            resp = self._client.get(f"{base}/health", timeout=2.0)
            resp.raise_for_status()
            ok = True
        except httpx.HTTPError:
            ok = False
        self._endpoint_health[base] = (now, ok)
        return ok

    def mark_profile_failed(self, profile: VoiceProfile) -> None:
        if not profile.service_url:
            self.mark_failed()
            return
        self._endpoint_health[profile.service_url.rstrip("/")] = (time.monotonic(), False)

    def _clone_body(
        self,
        text: str,
        profile: VoiceProfile,
        *,
        speed: Optional[float] = None,
        stream: bool = False,
    ) -> Dict[str, Any]:
        language = "Chinese" if _CJK.search(text) else "English"
        if profile.speaker:
            body: Dict[str, Any] = {
                "model": profile.model or self.settings.clone_service_model,
                "input": text,
                "task_type": "CustomVoice",
                "voice": profile.speaker,
                "language": language,
                "response_format": "pcm",
            }
        else:
            body = {
                "model": profile.model or self.settings.clone_service_model,
                "input": text,
                "task_type": "Base",
                "ref_audio": profile.ref_audio_url,
                "ref_text": profile.ref_text,
                "language": language,
                "response_format": "pcm",
            }
        if speed is not None:
            body["speed"] = speed
        if stream:
            body["stream"] = True
        return body

    @staticmethod
    def _with_profile_fx(
        profile: VoiceProfile, speech: Speech, *, explicit_speed: Optional[float] = None
    ) -> Speech:
        if not profile.has_post_process(explicit_speed=explicit_speed):
            return speech
        return Speech(
            profile.apply_post(
                speech.pcm, speech.sample_rate, explicit_speed=explicit_speed, trim_pauses=True
            ),
            speech.sample_rate,
        )

    @staticmethod
    def _seam_crossfade_pcm(
        prev_tail: bytes, curr_pcm: bytes, seam_samples: int
    ) -> tuple[bytes, bytes]:
        """Crossfade ``prev_tail`` with the start of ``curr_pcm`` and hold back a new tail."""
        import numpy as np

        seam_bytes = seam_samples * 2
        if len(curr_pcm) < seam_bytes * 2:
            return prev_tail + curr_pcm, b""
        if not prev_tail:
            return curr_pcm[:-seam_bytes], curr_pcm[-seam_bytes:]
        n_xf = min(len(prev_tail) // 2, len(curr_pcm) // 2, seam_samples)
        if n_xf < 4:
            return prev_tail + curr_pcm[:-seam_bytes], curr_pcm[-seam_bytes:]
        a = np.frombuffer(prev_tail[-n_xf * 2 :], dtype="<i2").astype(np.float32)
        b = np.frombuffer(curr_pcm[: n_xf * 2], dtype="<i2").astype(np.float32)
        t = 0.5 * (1.0 - np.cos(np.pi * np.arange(n_xf, dtype=np.float32) / float(n_xf)))
        blended = (
            np.clip(np.round(a * (1.0 - t) + b * t), -32768.0, 32767.0).astype("<i2").tobytes()
        )
        prefix = prev_tail[: -n_xf * 2] if len(prev_tail) > n_xf * 2 else b""
        body = curr_pcm[n_xf * 2 : -seam_bytes]
        return prefix + blended + body, curr_pcm[-seam_bytes:]

    @classmethod
    def _iter_fx_blocks(
        cls, profile: VoiceProfile, chunks: Iterator[Speech], default_rate: int
    ) -> Iterator[Speech]:
        if not profile.has_post_process():
            yield from chunks
            return
        pace_only = not profile.fx
        pending = bytearray()
        sample_rate = default_rate
        first_block = True
        held_tail = b""
        for chunk in chunks:
            sample_rate = chunk.sample_rate
            win_sec = (0.24 if first_block else 0.44) if pace_only else 0.80
            min_bytes = int(win_sec * sample_rate) * 2
            pending.extend(chunk.pcm)
            if len(pending) >= min_bytes:
                usable = len(pending) - (len(pending) % 2)
                block = bytes(pending[:usable])
                del pending[:usable]
                proc = profile.apply_post(
                    block, sample_rate, trim_pauses=not pace_only or not first_block
                )
                first_block = False
                if pace_only:
                    seam_n = max(8, int(0.010 * sample_rate))
                    emit, held_tail = cls._seam_crossfade_pcm(held_tail, proc, seam_n)
                    if emit:
                        yield Speech(emit, sample_rate)
                else:
                    yield Speech(proc, sample_rate)
        usable = len(pending) - (len(pending) % 2)
        if usable > 0:
            proc = profile.apply_post(bytes(pending[:usable]), sample_rate, trim_pauses=True)
            if pace_only and held_tail:
                seam_n = max(8, int(0.010 * sample_rate))
                emit, tail2 = cls._seam_crossfade_pcm(held_tail, proc, seam_n)
                final_pcm = emit + tail2
                if final_pcm:
                    yield Speech(final_pcm, sample_rate)
            elif proc:
                yield Speech(proc, sample_rate)
        elif held_tail:
            yield Speech(held_tail, sample_rate)

    def _generate_raw(
        self, text: str, profile: VoiceProfile, *, speed: Optional[float] = None
    ) -> Speech:
        body = self._clone_body(text, profile, speed=speed, stream=False)
        target_base = self.target_base(profile)
        try:
            response = self._client.post(f"{target_base}/v1/audio/speech", json=body)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise VoiceServiceError(f"voice clone failed: {type(exc).__name__}") from None
        if not response.content:
            raise VoiceServiceError("voice clone returned no audio")
        return Speech(response.content, self.settings.tts_service_sample_rate)

    def synthesize_as(
        self, text: str, profile: VoiceProfile, *, speed: Optional[float] = None
    ) -> Speech:
        best = self._generate_raw(text, profile, speed=speed)
        if self.guard is None or profile.speaker is not None:
            return self._with_profile_fx(profile, best, explicit_speed=speed)
        score = self.guard.similarity(profile, best)
        for _ in range(self.settings.speaker_guard_retries):
            if score >= self.settings.speaker_guard_threshold:
                break
            logger.info("Voice %s drifted (%.2f); regenerating", profile.id, score)
            retry = self._generate_raw(text, profile, speed=speed)
            retry_score = self.guard.similarity(profile, retry)
            if retry_score > score:
                best, score = retry, retry_score
        return self._with_profile_fx(profile, best, explicit_speed=speed)

    def synthesize_stream(
        self,
        text: str,
        profile: Optional[VoiceProfile] = None,
        *,
        speed: Optional[float] = None,
    ) -> Iterator[Speech]:
        if profile is None:
            yield from super().synthesize_stream(text, speed=speed)
            return
        if not self.tts_stream or (speed is not None and speed != 1.0):
            yield self.synthesize_as(text, profile, speed=speed)
            return
        body = self._clone_body(text, profile, speed=speed, stream=True)
        sample_rate = self.settings.tts_service_sample_rate
        target_base = self.target_base(profile)
        if self.guard is None or profile.speaker is not None:
            raw_stream = self._stream_speech_response(
                body, error_prefix="voice clone", base_url=target_base
            )
            with contextlib.closing(raw_stream):
                yield from self._iter_fx_blocks(profile, raw_stream, sample_rate)
            return
        guard_min_bytes = int(SPEAKER_GUARD_STREAM_SECONDS * sample_rate) * 2
        stream = self._stream_speech_response(
            body, error_prefix="voice clone", base_url=target_base
        )
        with contextlib.closing(stream):
            initial_parts: list[bytes] = []
            initial_bytes = 0
            stream_ended = True
            for chunk in stream:
                sample_rate = chunk.sample_rate
                initial_parts.append(chunk.pcm)
                initial_bytes += len(chunk.pcm)
                if initial_bytes >= guard_min_bytes:
                    stream_ended = False
                    break
            first_raw = Speech(b"".join(initial_parts), sample_rate)
            score = self.guard.similarity(profile, first_raw)
            if score >= self.settings.speaker_guard_threshold:
                yield self._with_profile_fx(profile, first_raw)
                if not stream_ended:
                    yield from self._iter_fx_blocks(profile, stream, sample_rate)
                return
            logger.info("Voice %s drifted (%.2f); regenerating", profile.id, score)
        if stream_ended:
            best = first_raw
            for _ in range(self.settings.speaker_guard_retries):
                if score >= self.settings.speaker_guard_threshold:
                    break
                retry = self._generate_raw(text, profile, speed=speed)
                retry_score = self.guard.similarity(profile, retry)
                if retry_score > score:
                    best, score = retry, retry_score
                if score >= self.settings.speaker_guard_threshold:
                    break
                logger.info("Voice %s drifted (%.2f); regenerating", profile.id, score)
            yield self._with_profile_fx(profile, best)
            return
        yield self.synthesize_as(text, profile, speed=speed)

    def synthesize_as_stream(
        self, text: str, profile: VoiceProfile, *, speed: Optional[float] = None
    ) -> Iterator[Speech]:
        yield from self.synthesize_stream(text, profile, speed=speed)


class HybridSpeechEngine:
    """CPU engine for VAD and fallback; GPU service for ASR/TTS when healthy."""

    def __init__(
        self,
        settings: VoiceSettings,
        local: Optional[Any] = None,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self.settings = settings
        self.local = local or SherpaSpeechEngine(settings)
        self._phrase_cache = SpeechCache(settings.tts_phrase_cache_size)
        enabled = settings.backend != "cpu"
        self.service = (
            VoiceServiceClient(settings, transport) if enabled and settings.service_url else None
        )
        self.tts_service = (
            OpenAISpeechClient(settings, transport)
            if enabled and settings.tts_service_url
            else None
        )
        has_explicit_profiles = "voice_profiles_dir" in settings.model_fields_set or bool(
            settings.default_voice
        )
        loaded_profiles: Dict[str, VoiceProfile] = (
            load_profiles(settings.voice_profiles_dir)
            if enabled and (settings.clone_service_url or has_explicit_profiles)
            else {}
        )
        self.clone_service = (
            CloneSpeechClient(settings, transport)
            if enabled
            and (settings.clone_service_url or any(p.service_url for p in loaded_profiles.values()))
            else None
        )
        self.profiles: Dict[str, VoiceProfile] = loaded_profiles if self.clone_service else {}

    def _resolve_profile(self, voice: Optional[str]) -> Optional[VoiceProfile]:
        if not self.profiles:
            return None
        raw = (voice or "").strip()
        if raw in self.profiles:
            return self.profiles[raw]
        lowered = raw.lower()
        if lowered in {"serena", self.settings.service_speaker.lower()}:
            return None
        default_id = (self.settings.default_voice or "").strip()
        if not raw or lowered == "default":
            return self.profiles.get(default_id) if default_id else None
        if lowered == "fairy_cpu":
            if default_id and default_id in self.profiles:
                return self.profiles[default_id]
            for profile in self.profiles.values():
                if profile.id == "zzz_fairy" or (profile.speaker or "").lower() == "fairy":
                    return profile
        return None

    def voices(self) -> List[Dict[str, str]]:
        """Selectable voices: the default plus profiles while their server is up."""
        default_id = (self.settings.default_voice or "").strip()
        healthy_profiles: List[Dict[str, str]] = []
        if self.clone_service is not None:
            healthy_profiles = [
                {"id": p.id, "label": p.label}
                for p in self.profiles.values()
                if self.clone_service.profile_healthy(p)
            ]
        if default_id and any(item["id"] == default_id for item in healthy_profiles):
            preferred = [item for item in healthy_profiles if item["id"] == default_id]
            others = [item for item in healthy_profiles if item["id"] != default_id]
            speaker_id = self.settings.service_speaker.lower()
            fallback_item = {"id": speaker_id, "label": self.settings.service_speaker}
            return [*preferred, fallback_item, *others]
        return [{"id": "default", "label": self.settings.service_speaker}, *healthy_profiles]

    def cpu_voices(self) -> List[Dict[str, str]]:
        """Selectable built-in CPU voices (e.g. distilled Fairy Lite + Kokoro)."""
        fn = getattr(self.local, "voices", None)
        if callable(fn):
            items = fn()
            if isinstance(items, list) and items:
                return items
        return [{"id": "kokoro_zh", "label": "Built-in · Kokoro (CPU)"}]

    def _local_voice(self, voice: Optional[str]) -> Optional[str]:
        if not voice:
            return None
        cpu_ids = {item["id"] for item in self.cpu_voices()}
        return voice if voice in cpu_ids else None

    def _local_synthesize(
        self,
        text: str,
        *,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
    ) -> Speech:
        local_voice = self._local_voice(voice)
        if local_voice is not None:
            return self.local.synthesize(text, voice=local_voice, speed=speed)
        return self.local.synthesize(text, speed=speed)

    def _local_synthesize_stream(
        self,
        text: str,
        *,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        should_abort: Optional[Callable[[], bool]] = None,
    ) -> Iterator[Speech]:
        local_voice = self._local_voice(voice)
        stream_fn = getattr(self.local, "synthesize_stream", None)
        if callable(stream_fn):
            try:
                params = inspect.signature(stream_fn).parameters
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                kwargs: Dict[str, Any] = {}
                if local_voice is not None and (has_var_kw or "voice" in params):
                    kwargs["voice"] = local_voice
                if has_var_kw or "speed" in params:
                    kwargs["speed"] = speed
                if has_var_kw or "should_abort" in params:
                    kwargs["should_abort"] = should_abort
                yield from stream_fn(text, **kwargs)
                return
            except (TypeError, ValueError):
                pass
        if should_abort is not None and should_abort():
            return
        yield self._local_synthesize(text, voice=local_voice, speed=speed)

    def _clients(self) -> list[VoiceServiceClient]:
        # A dedicated speech server takes precedence for synthesis.
        return [c for c in (self.tts_service, self.service) if c is not None]

    def _service_for(self, capability: str) -> Optional[VoiceServiceClient]:
        for client in self._clients():
            health = client.health()
            if health and health.get(capability):
                return client
        return None

    def backends(self, *, prefer_cpu: bool = False) -> Dict[str, str]:
        """Which backend currently serves each capability (for status display)."""
        if prefer_cpu:
            return {"asr": "cpu", "tts": "cpu"}
        result = {}
        for kind in ("asr", "tts"):
            if kind == "tts" and self.clone_service is not None:
                default_profile = self._resolve_profile(None)
                if default_profile is not None and self.clone_service.profile_healthy(
                    default_profile
                ):
                    model_name = default_profile.model or self.settings.clone_service_model
                    result["tts"] = f"service:{model_name}"
                    continue
            client = self._service_for(kind)
            health = client.health() if client else None
            if health:
                device = str(health.get("device") or "")
                prefix = "service-cpu" if device.startswith("cpu") else "service"
                result[kind] = f"{prefix}:{health[kind]}"
            else:
                result[kind] = "cpu"
        return result

    def status(self) -> EngineStatus:
        status = self.local.status()
        if self.settings.backend == "service" and not any(c.health() for c in self._clients()):
            return EngineStatus(
                False,
                "CLAUDE_HUB_VOICE_BACKEND=service but the voice service is unavailable",
            )
        return status

    def segmenter(self) -> SpeechSegmenter:
        return self.local.segmenter()

    def keyword_spotter(self, wake_words: Sequence[str]) -> Any:
        # Keyword spotting is CPU-only; the GPU service handles ASR/TTS only.
        fn = getattr(self.local, "keyword_spotter", None)
        return fn(list(wake_words)) if callable(fn) else None

    def warm_up(self) -> None:
        # The CPU models stay loaded so a failing service never silences voice.
        self.local.warm_up()
        for client in self._clients():
            client.health()
        if self.clone_service is not None:
            self.clone_service.health()
            for profile in self.profiles.values():
                if profile.service_url:
                    self.clone_service.profile_healthy(profile)

    def transcribe(
        self, samples: Any, *, prefer_cpu: bool = False, overlapping: bool = False
    ) -> str:
        if prefer_cpu:
            return self.local.transcribe(samples, overlapping=overlapping)
        service = self._service_for("asr")
        if service is not None:
            try:
                return service.transcribe(samples)
            except VoiceServiceError as exc:
                logger.warning("%s; using CPU recognition", exc)
                service.mark_failed()
                if self.settings.backend == "service":
                    raise
        return self.local.transcribe(samples, overlapping=overlapping)

    def synthesize(
        self,
        text: str,
        voice: Optional[str] = None,
        *,
        speed: Optional[float] = None,
        prefer_cpu: bool = False,
    ) -> Speech:
        # Forced CPU requests must not even probe remote health or clone profiles.
        if prefer_cpu:
            return self._local_synthesize(text, voice=voice, speed=speed)
        profile = self._resolve_profile(voice)
        clone = self.clone_service
        routes: list[tuple[str, Any]] = []
        if profile is not None and clone is not None and clone.profile_healthy(profile):
            routes.append(("clone", clone))
        # Resolve the default route only after a failed clone; health checks can block.
        routes.append(("default", None))
        cacheable = len(text) <= 64
        effective_speed = self.settings.tts_speed if speed is None else float(speed)
        for kind, client in routes:
            if kind == "default":
                client = self._service_for("tts")
            # A remote server may default to 1.0 while the local engine defaults to
            # 1.1. Omitted and explicit speed must not alias in the remote cache.
            target_id = (
                clone.target_base(profile)
                if kind == "clone" and clone is not None and profile is not None
                else (client.base if client is not None else "")
            )
            route_key = (kind, target_id, speed is None) if client is not None else ("cpu", "")
            cache_voice = (
                profile.id if kind == "clone" and profile is not None else (voice or "default")
            )
            key = (route_key, cache_voice, round(effective_speed, 2), text)
            if cacheable:
                cached = self._phrase_cache.get(key)
                if cached is not None:
                    return cached
            try:
                if kind == "clone":
                    assert profile is not None
                    speech = client.synthesize_as(text, profile, speed=speed)
                elif client is not None:
                    speech = client.synthesize(text, speed=speed)
                else:
                    speech = self._local_synthesize(text, voice=voice, speed=speed)
            except VoiceServiceError as exc:
                logger.warning("%s; falling back from %s synthesis", exc, kind)
                if kind == "clone" and profile is not None:
                    client.mark_profile_failed(profile)
                    continue
                client.mark_failed()
                if self.settings.backend == "service":
                    raise
                # Do not cache CPU audio under the failed remote route's key.
                return self._local_synthesize(text, voice=voice, speed=speed)
            return self._phrase_cache.put(key, speech) if cacheable else speech
        raise AssertionError("default synthesis route missing")

    def can_stream_tts(self, *, voice: Optional[str] = None, prefer_cpu: bool = False) -> bool:
        local_streams = callable(getattr(self.local, "synthesize_stream", None))
        if prefer_cpu:
            return local_streams
        if (
            self._resolve_profile(voice) is not None
            and self.clone_service is not None
            and self.clone_service.tts_stream
        ):
            return True
        if self.tts_service is not None and self.tts_service.tts_stream:
            return True
        if self.service is None:
            return local_streams
        return False

    def synthesize_stream(
        self,
        text: str,
        voice: Optional[str] = None,
        *,
        speed: Optional[float] = None,
        prefer_cpu: bool = False,
        should_abort: Optional[Callable[[], bool]] = None,
    ) -> Iterator[Speech]:
        if prefer_cpu:
            yield from self._local_synthesize_stream(
                text, voice=voice, speed=speed, should_abort=should_abort
            )
            return
        profile = self._resolve_profile(voice)
        clone = self.clone_service
        routes: list[tuple[str, Any]] = []
        if profile is not None and clone is not None and clone.profile_healthy(profile):
            routes.append(("clone", clone))
        routes.append(("default", None))
        cacheable = len(text) <= 64
        effective_speed = self.settings.tts_speed if speed is None else float(speed)
        for kind, client in routes:
            if kind == "default":
                client = self._service_for("tts")
            target_id = (
                clone.target_base(profile)
                if kind == "clone" and clone is not None and profile is not None
                else (client.base if client is not None else "")
            )
            route_key = (kind, target_id, speed is None) if client is not None else ("cpu", "")
            cache_voice = (
                profile.id if kind == "clone" and profile is not None else (voice or "default")
            )
            key = (route_key, cache_voice, round(effective_speed, 2), text)
            if cacheable:
                cached = self._phrase_cache.get(key)
                if cached is not None:
                    yield cached
                    return
            emitted_any = False
            collected: list[bytes] = []
            sample_rate = 0
            try:
                if kind == "clone":
                    assert profile is not None
                    for chunk in client.synthesize_stream(text, profile, speed=speed):
                        emitted_any = True
                        sample_rate = chunk.sample_rate
                        if cacheable:
                            collected.append(chunk.pcm)
                        yield chunk
                elif client is not None and isinstance(client, OpenAISpeechClient):
                    for chunk in client.synthesize_stream(text, speed=speed):
                        emitted_any = True
                        sample_rate = chunk.sample_rate
                        if cacheable:
                            collected.append(chunk.pcm)
                        yield chunk
                elif client is not None:
                    speech = client.synthesize(text, speed=speed)
                    if cacheable:
                        self._phrase_cache.put(key, speech)
                    yield speech
                    return
                else:
                    aborted_local = False
                    for chunk in self._local_synthesize_stream(
                        text, voice=voice, speed=speed, should_abort=should_abort
                    ):
                        emitted_any = True
                        sample_rate = chunk.sample_rate
                        if cacheable:
                            collected.append(chunk.pcm)
                        yield chunk
                    if should_abort is not None and should_abort():
                        aborted_local = True
                    if cacheable and collected and sample_rate and not aborted_local:
                        self._phrase_cache.put(key, Speech(b"".join(collected), sample_rate))
                    return
            except VoiceServiceError as exc:
                logger.warning("%s; falling back from %s synthesis", exc, kind)
                if kind == "clone" and profile is not None:
                    client.mark_profile_failed(profile)
                else:
                    client.mark_failed()
                if emitted_any:
                    raise
                if kind == "clone":
                    continue
                if self.settings.backend == "service":
                    raise
                yield from self._local_synthesize_stream(
                    text, voice=voice, speed=speed, should_abort=should_abort
                )
                return
            if cacheable and collected and sample_rate:
                self._phrase_cache.put(key, Speech(b"".join(collected), sample_rate))
            return
        raise AssertionError("default synthesis route missing")


_engine: Optional[HybridSpeechEngine] = None
_engine_lock = threading.Lock()
_LOCAL_ENGINE_FIELDS = (
    "enabled",
    "models_dir",
    "provider",
    "num_threads",
    "asr_model_dir",
    "asr_language",
    "asr_fallback_language",
    "tts_model_dir",
    "tts_speaker_id",
    "tts_speed",
    "tts_phrase_cache_size",
    "vad_model",
    "vad_threshold",
    "vad_min_silence_seconds",
    "max_utterance_seconds",
)


def _can_reuse_local_engine(old: VoiceSettings, new: VoiceSettings) -> bool:
    return all(getattr(old, name) == getattr(new, name) for name in _LOCAL_ENGINE_FIELDS)


def get_speech_engine(settings: VoiceSettings) -> HybridSpeechEngine:
    global _engine
    with _engine_lock:
        if _engine is None or _engine.settings is not settings:
            reusable_local = (
                _engine.local
                if _engine is not None and _can_reuse_local_engine(_engine.settings, settings)
                else None
            )
            if reusable_local is not None and hasattr(reusable_local, "settings"):
                reusable_local.settings = settings
            _engine = HybridSpeechEngine(settings, local=reusable_local)
        return _engine
