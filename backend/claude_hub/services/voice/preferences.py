"""Durable global default and per-Chat companion LLM and wake-word preferences.

Stored atomically at ``<runtime_home>/voice/preferences.json`` with ``0700``
directory and ``0600`` file permissions. Only preset IDs/names, model
identifiers, and wake-word policy settings are stored here — never API keys or
auth tokens.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Literal, Mapping, Optional

from .wake import (
    DEFAULT_FOLLOW_UP_WINDOW_SECONDS,
    DEFAULT_WAKE_WINDOW_SECONDS,
    DEFAULT_WAKE_WORDS,
    WakeWordPolicy,
)

logger = logging.getLogger(__name__)

CompanionSource = Literal["default", "tab", "preset", "settings"]
CompanionScope = Literal["tab", "default", "env"]

MAX_TAB_PREFERENCES = 256
MAX_MODEL_LENGTH = 160
MAX_PRESET_LENGTH = 128

_TAB_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_VALID_SOURCES: frozenset[str] = frozenset({"default", "tab", "preset", "settings"})
_STORE_LOCK = threading.RLock()


def normalize_model_name(model: Optional[str]) -> Optional[str]:
    """Validate and normalize an optional model identifier."""
    if model is None:
        return None
    cleaned = model.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_MODEL_LENGTH or any(
        not ch.isprintable() or ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned
    ):
        raise ValueError(
            f"Companion model must be 1..{MAX_MODEL_LENGTH} printable non-whitespace characters"
        )
    return cleaned


def normalize_preset_ref(preset: Optional[str]) -> Optional[str]:
    """Validate and normalize an optional env preset ID or name."""
    if preset is None:
        return None
    cleaned = preset.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_PRESET_LENGTH or any(
        not ch.isprintable() or ch in "\r\n\t" or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned
    ):
        raise ValueError(f"Companion preset must be 1..{MAX_PRESET_LENGTH} printable characters")
    return cleaned


@dataclass(frozen=True)
class CompanionLLMSelection:
    source: CompanionSource = "default"
    preset: Optional[str] = None
    model: Optional[str] = None

    def __post_init__(self) -> None:
        if self.source not in _VALID_SOURCES:
            raise ValueError(f"Unsupported companion LLM source: {self.source!r}")
        norm_model = normalize_model_name(self.model)
        if self.source == "preset":
            norm_preset = normalize_preset_ref(self.preset)
            if not norm_preset:
                raise ValueError("Preset is required when companion source is 'preset'")
        else:
            norm_preset = None
        if self.source == "default":
            norm_model = None
        object.__setattr__(self, "preset", norm_preset)
        object.__setattr__(self, "model", norm_model)

    def to_dict(self) -> Dict[str, Optional[str]]:
        return {
            "source": self.source,
            "preset": self.preset,
            "model": self.model,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CompanionLLMSelection:
        source_raw = raw.get("source")
        if not isinstance(source_raw, str) or source_raw not in _VALID_SOURCES:
            raise ValueError("Invalid companion selection source")
        preset_raw = raw.get("preset")
        if preset_raw is not None and not isinstance(preset_raw, str):
            raise ValueError("Invalid companion selection preset")
        model_raw = raw.get("model")
        if model_raw is not None and not isinstance(model_raw, str):
            raise ValueError("Invalid companion selection model")
        source_typed: CompanionSource = source_raw  # type: ignore[assignment]
        return cls(source=source_typed, preset=preset_raw, model=model_raw)


@dataclass
class VoicePreferences:
    default_companion: Optional[CompanionLLMSelection] = None
    tab_companion: Dict[str, CompanionLLMSelection] = field(default_factory=dict)
    wake_policy: Optional[WakeWordPolicy] = None

    def effective_selection(self, tab_id: Optional[str] = None) -> Optional[CompanionLLMSelection]:
        if tab_id and tab_id in self.tab_companion:
            return self.tab_companion[tab_id]
        return self.default_companion

    def selection_with_scope(
        self, tab_id: Optional[str] = None
    ) -> tuple[CompanionLLMSelection, CompanionScope]:
        if tab_id and tab_id in self.tab_companion:
            return self.tab_companion[tab_id], "tab"
        if self.default_companion is not None:
            return self.default_companion, "default"
        return CompanionLLMSelection(source="default"), "env"

    def effective_wake_policy(self, settings: Optional[Any] = None) -> WakeWordPolicy:
        if self.wake_policy is not None:
            return self.wake_policy
        if settings is not None:
            with contextlib.suppress(ValueError):
                return WakeWordPolicy(
                    enabled=bool(getattr(settings, "wake_word_enabled", False)),
                    wake_words=getattr(settings, "wake_words", DEFAULT_WAKE_WORDS),
                    wake_window_seconds=getattr(
                        settings, "wake_window_seconds", DEFAULT_WAKE_WINDOW_SECONDS
                    ),
                    follow_up_window_seconds=getattr(
                        settings,
                        "follow_up_window_seconds",
                        DEFAULT_FOLLOW_UP_WINDOW_SECONDS,
                    ),
                )
        return WakeWordPolicy()

    def with_wake_policy(self, wake_policy: Optional[WakeWordPolicy]) -> VoicePreferences:
        return VoicePreferences(
            default_companion=self.default_companion,
            tab_companion=dict(self.tab_companion),
            wake_policy=wake_policy,
        )

    def with_update(
        self,
        selection: CompanionLLMSelection,
        *,
        tab_id: Optional[str] = None,
        set_default: bool = False,
        clear_tab_override: bool = False,
    ) -> VoicePreferences:
        if tab_id is not None and not _TAB_ID_RE.fullmatch(tab_id):
            raise ValueError("Invalid Chat tab ID")
        next_default = self.default_companion
        next_tabs = dict(self.tab_companion)
        if set_default or tab_id is None:
            next_default = None if selection.source == "default" else selection
        if tab_id is not None:
            if clear_tab_override or selection.source == "default":
                next_tabs.pop(tab_id, None)
            else:
                next_tabs.pop(tab_id, None)
                next_tabs[tab_id] = selection
                while len(next_tabs) > MAX_TAB_PREFERENCES:
                    next_tabs.pop(next(iter(next_tabs)))
        return VoicePreferences(
            default_companion=next_default,
            tab_companion=next_tabs,
            wake_policy=self.wake_policy,
        )


class VoicePreferencesStore:
    """Atomic JSON store at ``<runtime_home>/voice/preferences.json``."""

    def __init__(self, runtime_home: Path) -> None:
        self.runtime_home = runtime_home
        self.root = runtime_home / "voice"
        self.path = self.root / "preferences.json"

    def load(self) -> VoicePreferences:
        with _STORE_LOCK:
            if not self.path.exists():
                return VoicePreferences()
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning(
                    "Failed to read voice preferences at %s: %s", self.path, type(exc).__name__
                )
                return VoicePreferences()
            if not isinstance(raw, dict):
                return VoicePreferences()
            default_companion: Optional[CompanionLLMSelection] = None
            default_raw = raw.get("default_companion")
            if isinstance(default_raw, dict):
                try:
                    parsed_default = CompanionLLMSelection.from_dict(default_raw)
                    if parsed_default.source != "default":
                        default_companion = parsed_default
                except ValueError:
                    logger.warning("Skipping invalid default_companion in %s", self.path)
            tab_companion: Dict[str, CompanionLLMSelection] = {}
            tabs_raw = raw.get("tab_companion")
            if isinstance(tabs_raw, dict):
                for key, item in tabs_raw.items():
                    if not isinstance(key, str) or not _TAB_ID_RE.fullmatch(key):
                        continue
                    if not isinstance(item, dict):
                        continue
                    try:
                        parsed = CompanionLLMSelection.from_dict(item)
                    except ValueError:
                        continue
                    if parsed.source == "default":
                        continue
                    tab_companion[key] = parsed
                while len(tab_companion) > MAX_TAB_PREFERENCES:
                    tab_companion.pop(next(iter(tab_companion)))
            wake_policy: Optional[WakeWordPolicy] = None
            wake_raw = raw.get("wake_policy")
            if isinstance(wake_raw, dict):
                try:
                    wake_policy = WakeWordPolicy.from_dict(wake_raw)
                except ValueError:
                    logger.warning("Skipping invalid wake_policy in %s", self.path)
            return VoicePreferences(
                default_companion=default_companion,
                tab_companion=tab_companion,
                wake_policy=wake_policy,
            )

    def save(self, preferences: VoicePreferences) -> None:
        with _STORE_LOCK:
            self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(self.root, 0o700)
            default_val = (
                preferences.default_companion
                if (
                    preferences.default_companion is not None
                    and preferences.default_companion.source != "default"
                )
                else None
            )
            tab_items = [
                (tab_id, sel)
                for tab_id, sel in preferences.tab_companion.items()
                if _TAB_ID_RE.fullmatch(tab_id) and sel.source != "default"
            ][-MAX_TAB_PREFERENCES:]
            payload: Dict[str, Any] = {
                "version": 1,
                "default_companion": default_val.to_dict() if default_val is not None else None,
                "tab_companion": {tab_id: sel.to_dict() for tab_id, sel in tab_items},
                "wake_policy": (
                    preferences.wake_policy.to_dict()
                    if preferences.wake_policy is not None
                    else None
                ),
            }
            encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            tmp_path = self.root / f".preferences.{os.getpid()}.{secrets.token_hex(6)}.tmp"
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, self.path)
                os.chmod(self.path, 0o600)
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
                raise

    def update(
        self,
        selection: CompanionLLMSelection,
        *,
        tab_id: Optional[str] = None,
        set_default: bool = False,
        clear_tab_override: bool = False,
        validator: Optional[Callable[[VoicePreferences], None]] = None,
    ) -> VoicePreferences:
        """Atomically stage, optionally validate, and persist a preference update."""
        with _STORE_LOCK:
            current = self.load()
            staged = current.with_update(
                selection,
                tab_id=tab_id,
                set_default=set_default,
                clear_tab_override=clear_tab_override,
            )
            if validator is not None:
                validator(staged)
            self.save(staged)
            return staged

    def update_wake_policy(self, policy: WakeWordPolicy) -> VoicePreferences:
        """Atomically persist the wake-word and continuous follow-up policy."""
        with _STORE_LOCK:
            current = self.load()
            staged = current.with_wake_policy(policy)
            self.save(staged)
            return staged
