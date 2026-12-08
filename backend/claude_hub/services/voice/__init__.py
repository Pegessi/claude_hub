"""Optional local voice mode for Chats. See ``docs/VOICE_MODE.md``."""

from .activity import ActivitySnapshot, read_tail_events, summarize_events
from .companion import (
    CompanionChunk,
    SentenceSplitter,
    VoiceCompanion,
    build_companion_system_prompt,
    sanitize_companion_context,
)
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
from .wake import (
    DEFAULT_FOLLOW_UP_WINDOW_SECONDS,
    DEFAULT_WAKE_WINDOW_SECONDS,
    DEFAULT_WAKE_WORDS,
    WakeMatch,
    WakeState,
    WakeWordPolicy,
    is_wake_dismiss_phrase,
    match_wake_utterance,
    normalize_wake_words,
)

__all__ = [
    "ActivitySnapshot",
    "ChatBridge",
    "CompanionChunk",
    "CompanionLLMSelection",
    "CompanionScope",
    "CompanionSource",
    "DEFAULT_FOLLOW_UP_WINDOW_SECONDS",
    "DEFAULT_WAKE_WINDOW_SECONDS",
    "DEFAULT_WAKE_WORDS",
    "EngineStatus",
    "LLMEndpoint",
    "SUPER_RELAY_FAST_MODEL",
    "SentenceSplitter",
    "CloneSpeechClient",
    "HybridSpeechEngine",
    "VoicePreferences",
    "VoicePreferencesStore",
    "VoiceProfile",
    "WakeMatch",
    "WakeState",
    "WakeWordPolicy",
    "build_companion_system_prompt",
    "is_wake_dismiss_phrase",
    "load_profiles",
    "list_companion_providers",
    "match_wake_utterance",
    "normalize_model_name",
    "normalize_preset_ref",
    "normalize_wake_words",
    "OpenAISpeechClient",
    "SherpaSpeechEngine",
    "normalize_cpu_tts_text",
    "sanitize_companion_context",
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
