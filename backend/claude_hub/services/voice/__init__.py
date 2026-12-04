"""Optional local voice mode for Chats. See ``docs/VOICE_MODE.md``."""

from .activity import ActivitySnapshot, read_tail_events, summarize_events
from .companion import CompanionChunk, SentenceSplitter, VoiceCompanion
from .config import VoiceSettings, get_voice_settings
from .engine import (
    EngineStatus,
    SherpaSpeechEngine,
    Speech,
    normalize_cpu_tts_text,
    split_cpu_tts_clauses,
)
from .llm import (
    SUPER_RELAY_FAST_MODEL,
    LLMEndpoint,
    VoiceLLMError,
    list_companion_providers,
    resolve_endpoint,
    stream_reply,
)
from .preferences import (
    CompanionLLMSelection,
    CompanionScope,
    CompanionSource,
    VoicePreferences,
    VoicePreferencesStore,
    normalize_model_name,
    normalize_preset_ref,
)
from .profiles import VoiceProfile, load_profiles
from .service import (
    CloneSpeechClient,
    HybridSpeechEngine,
    OpenAISpeechClient,
    VoiceServiceClient,
    get_speech_engine,
)
from .session import ChatBridge, VoiceSession

__all__ = [
    "ActivitySnapshot",
    "ChatBridge",
    "CompanionChunk",
    "CompanionLLMSelection",
    "CompanionScope",
    "CompanionSource",
    "EngineStatus",
    "LLMEndpoint",
    "SUPER_RELAY_FAST_MODEL",
    "SentenceSplitter",
    "CloneSpeechClient",
    "HybridSpeechEngine",
    "VoicePreferences",
    "VoicePreferencesStore",
    "VoiceProfile",
    "load_profiles",
    "list_companion_providers",
    "normalize_model_name",
    "normalize_preset_ref",
    "OpenAISpeechClient",
    "SherpaSpeechEngine",
    "normalize_cpu_tts_text",
    "split_cpu_tts_clauses",
    "VoiceServiceClient",
    "Speech",
    "VoiceCompanion",
    "VoiceLLMError",
    "VoiceSession",
    "VoiceSettings",
    "get_speech_engine",
    "get_voice_settings",
    "read_tail_events",
    "resolve_endpoint",
    "stream_reply",
    "summarize_events",
]
