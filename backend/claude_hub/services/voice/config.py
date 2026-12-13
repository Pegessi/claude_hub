"""Voice mode settings, read from ``CLAUDE_HUB_VOICE_*`` environment variables."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from ..runtime_isolation import resolve_runtime_home

DEFAULT_MODELS_DIR = Path.home() / ".cache" / "claude-hub" / "voice-models"
DEFAULT_TTS_MODEL_DIR = "kokoro-multi-lang-v1_0"
DISTILLED_FAIRY_MODEL_DIR = "kokoro-fairy-v1_0"
CLASSIC_KOKORO_SPEAKER_ID = 50
DISTILLED_FAIRY_SPEAKER_ID = 54


def default_cpu_threads() -> int:
    """Bound ONNX intra-op workers; more threads contend on large CPU hosts."""
    return min(12, max(2, (os.cpu_count() or 4) // 2))


class VoiceSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CLAUDE_HUB_VOICE_",
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    enabled: bool = True
    models_dir: Path = DEFAULT_MODELS_DIR
    # sherpa-onnx execution provider: "cpu" or "cuda" (needs the CUDA wheel).
    provider: str = "cpu"
    num_threads: int = Field(default_factory=default_cpu_threads, ge=1, le=32)
    asr_model_dir: str = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
    asr_language: str = "auto"
    # Re-decode once in this language when auto detection returns implausible
    # script (e.g. kana for a short Mandarin phrase). Empty disables it.
    asr_fallback_language: str = "zh"
    tts_model_dir: str = DEFAULT_TTS_MODEL_DIR
    # Kokoro multi-lang v1.0 speaker id; 45-52 are Mandarin voices, 54 is distilled Fairy (zf_fairy).
    tts_speaker_id: int = Field(default=CLASSIC_KOKORO_SPEAKER_ID, ge=0)
    tts_speed: float = Field(default=1.1, gt=0.3, le=3.0)
    tts_phrase_cache_size: int = Field(default=64, ge=0, le=256)
    vad_model: str = "silero_vad.onnx"
    vad_threshold: float = Field(default=0.42, gt=0.0, lt=1.0)
    vad_min_silence_seconds: float = Field(default=0.45, ge=0.1, le=5.0)
    # Shortest voiced span that becomes an utterance. A quick isolated wake word
    # ("Ted", "Fairy") carries ~0.2 s of voicing, so the old 0.25 s floor dropped
    # it before ASR ever saw it.
    vad_min_speech_seconds: float = Field(default=0.12, ge=0.03, le=2.0)
    max_utterance_seconds: float = Field(default=30.0, ge=2.0, le=120.0)
    # Post-VAD breath-hold windows so mid-sentence pauses merge into one turn.
    turn_hold_seconds: float = Field(default=0.75, ge=0.0, le=5.0)
    turn_incomplete_hold_seconds: float = Field(default=1.55, ge=0.0, le=8.0)
    # Early prefix probe during active TTS playback to cut audio before a long sentence ends.
    early_barge_in_seconds: float = Field(default=0.9, ge=0.0, le=5.0)
    barge_in_classifier_timeout_seconds: float = Field(default=1.6, ge=0.2, le=5.0)

    # Speech backend: "cpu" uses the in-process models only; "service" requires the
    # GPU voice service; "auto" uses the service while healthy, else CPU.
    backend: Literal["auto", "cpu", "service"] = "auto"
    service_url: Optional[str] = None
    service_timeout_seconds: float = Field(default=20.0, ge=1.0, le=120.0)
    # OpenAI-compatible speech server (e.g. vLLM-Omni + Qwen3-TTS); preferred for TTS.
    tts_service_url: Optional[str] = None
    tts_service_model: str = "qwen3-tts"
    tts_service_sample_rate: int = Field(default=24000, ge=8000, le=48000)
    tts_stream: bool = True
    service_speaker: str = "Serena"
    # Cloned voices (Qwen3-TTS Base via an OpenAI-compatible server) and their profiles.
    clone_service_url: Optional[str] = None
    clone_service_model: str = "qwen3-tts-clone"
    # Optional profile ID (e.g. "zzz_fairy") used as the default GPU voice when healthy.
    default_voice: Optional[str] = None
    voice_profiles_dir: Path = Path.home() / ".cache" / "claude-hub" / "voice-profiles"
    # Speaker-embedding model used to catch a clone drifting to another voice.
    speaker_model: str = "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
    speaker_guard_threshold: float = Field(default=0.45, ge=0.0, le=1.0)
    speaker_guard_retries: int = Field(default=2, ge=0, le=5)
    # Recognition hint for the service ASR; biases technical and Companion voice terms.
    service_asr_context: str = (
        "中英文编程与语音交互对话。常见词：伴生对话、伴生会话、伴生模式、伴生助手、工作代理、工作会话、"
        "工作区、工作树、主仓库、分支、克隆、打断、留气口、语音播报、流式响应、首包延迟、意图识别、消息中继、"
        "盲审、待验收、唤醒词、连续对话、泰德、菲莉、用例、测试、提交、合并、回滚、部署、快照、迁移、接口、"
        "Claude Hub, Companion, Fairy, Dot, Ted, Workspace, Hub Task, Agent, worktree, PR, main, commit, rebase, pytest, CI, staging, debug, TypeScript, Vue, Docker, README"
    )

    # Optional wake-word + continuous follow-up mode for always-on microphone sessions.
    wake_word_enabled: bool = False
    wake_words: str = "Ted, Hey Ted, Fairy"
    wake_window_seconds: float = Field(default=8.0, ge=2.0, le=60.0)
    follow_up_window_seconds: float = Field(default=10.0, ge=2.0, le=60.0)
    # Streaming keyword spotting for standby detection. Optional: when the model
    # is absent the session keeps the slower VAD+ASR text path.
    kws_model_dir: str = "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20"
    kws_threshold: float = Field(default=0.2, gt=0.0, lt=1.0)
    kws_score: float = Field(default=1.0, ge=0.0, le=10.0)

    # Companion LLM. Unset fields fall back to the Chat tab's Claude launch env.
    llm_prompt_cache: bool = False
    llm_protocol: Literal["anthropic", "openai"] = "anthropic"
    llm_base_url: Optional[str] = None
    llm_api_key: Optional[SecretStr] = Field(default=None, repr=False)
    llm_model: Optional[str] = None
    llm_env_preset: Optional[str] = None
    llm_max_tokens: int = Field(default=800, ge=64, le=4096)
    llm_timeout_seconds: float = Field(default=45.0, ge=5.0, le=300.0)
    filler_delay_seconds: float = Field(default=3.5, ge=0.0, le=30.0)
    # Speak a short update when the working agent finishes a turn.
    announce_turns: bool = True

    def model_path(self, *parts: str) -> Path:
        return self.models_dir.expanduser().joinpath(*parts)

    def resolved_tts_model_dir(self) -> Path:
        """Prefer the distilled Fairy CPU model when installed alongside Kokoro."""
        if self.tts_model_dir == DEFAULT_TTS_MODEL_DIR:
            distilled = self.model_path(DISTILLED_FAIRY_MODEL_DIR)
            if (distilled / "model.onnx").exists() and (distilled / "voices.bin").exists():
                return distilled
        return self.model_path(self.tts_model_dir)


_ENV_PREFIX = "CLAUDE_HUB_VOICE_"
_settings_lock = threading.Lock()
_cached_settings: Optional[VoiceSettings] = None
_cached_signature: Optional[tuple[Any, ...]] = None


def _file_signature(path: Path) -> Optional[tuple[int, int]]:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _runtime_voice_overrides(explicit_fields: set[str]) -> dict[str, Any]:
    path = resolve_runtime_home() / "local_runtime_settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    overrides: dict[str, Any] = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key.startswith(_ENV_PREFIX):
            continue
        field_name = key[len(_ENV_PREFIX) :].lower()
        if field_name not in VoiceSettings.model_fields or field_name in explicit_fields:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if value is not None:
            overrides[field_name] = value
    return overrides


def _clear_voice_settings_cache() -> None:
    global _cached_settings, _cached_signature
    with _settings_lock:
        _cached_settings = None
        _cached_signature = None


def get_voice_settings() -> VoiceSettings:
    global _cached_settings, _cached_signature
    env_sig = tuple(sorted((k, v) for k, v in os.environ.items() if k.startswith(_ENV_PREFIX)))
    dotenv_sig = _file_signature(Path(".env"))
    runtime_sig = _file_signature(resolve_runtime_home() / "local_runtime_settings.json")
    signature = (env_sig, dotenv_sig, runtime_sig)
    with _settings_lock:
        if _cached_settings is not None and _cached_signature == signature:
            return _cached_settings
        base = VoiceSettings()
        overrides = _runtime_voice_overrides(set(base.model_fields_set))
        if overrides:
            try:
                explicit = {name: getattr(base, name) for name in base.model_fields_set}
                resolved = VoiceSettings(**{**overrides, **explicit})
            except Exception:
                resolved = base
        else:
            resolved = base
        _cached_settings = resolved
        _cached_signature = signature
        return resolved


get_voice_settings.cache_clear = _clear_voice_settings_cache  # type: ignore[attr-defined]
