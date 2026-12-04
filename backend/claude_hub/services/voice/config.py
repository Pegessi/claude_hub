"""Voice mode settings, read from ``CLAUDE_HUB_VOICE_*`` environment variables."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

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
    service_speaker: str = "Serena"
    # Cloned voices (Qwen3-TTS Base via an OpenAI-compatible server) and their profiles.
    clone_service_url: Optional[str] = None
    clone_service_model: str = "qwen3-tts-clone"
    voice_profiles_dir: Path = Path.home() / ".cache" / "claude-hub" / "voice-profiles"
    # Speaker-embedding model used to catch a clone drifting to another voice.
    speaker_model: str = "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
    speaker_guard_threshold: float = Field(default=0.45, ge=0.0, le=1.0)
    speaker_guard_retries: int = Field(default=2, ge=0, le=5)
    # Recognition hint for the service ASR; biases technical and Companion voice terms.
    service_asr_context: str = (
        "中英文编程与语音交互对话。常见词：伴生对话、伴生会话、伴生模式、伴生助手、工作代理、工作会话、"
        "工作树、主仓库、分支、克隆、打断、留气口、语音播报、流式响应、首包延迟、意图识别、消息中继、"
        "用例、测试、提交、合并、回滚、部署、快照、迁移、接口、"
        "Claude Hub, Companion, Fairy, Dot, Agent, worktree, PR, main, commit, rebase, pytest, CI, staging, debug, TypeScript, Vue, Docker, README"
    )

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


@lru_cache(maxsize=1)
def get_voice_settings() -> VoiceSettings:
    return VoiceSettings()
