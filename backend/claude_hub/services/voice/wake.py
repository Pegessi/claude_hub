"""Wake-word matching, homophone tolerance, and continuous follow-up policy.

Supports optional always-on voice mode with three runtime states when enabled:
- ``standby``: microphone is active but ignores all ambient speech until a
  configured wake word is recognized.
- ``awake``: entered when the user says only the wake word; accepts the next
  spoken turn within ``wake_window_seconds`` before timing out to ``standby``.
- ``follow_up``: entered after assistant TTS playback (or turn completion) so
  multi-turn follow-up questions do not require repeating the wake word within
  ``follow_up_window_seconds``; saying a dismiss phrase returns to ``standby``
  immediately.
"""

from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Callable, Dict, Literal, Mapping, Optional, Sequence, Union

WakeState = Literal["off", "standby", "awake", "follow_up"]

DEFAULT_WAKE_WORDS: tuple[str, ...] = ("Ted", "Hey Ted", "Fairy")
DEFAULT_WAKE_WINDOW_SECONDS = 8.0
DEFAULT_FOLLOW_UP_WINDOW_SECONDS = 10.0
MIN_WAKE_WINDOW_SECONDS = 2.0
MAX_WAKE_WINDOW_SECONDS = 60.0
MIN_FOLLOW_UP_WINDOW_SECONDS = 2.0
MAX_FOLLOW_UP_WINDOW_SECONDS = 60.0
MAX_WAKE_WORDS = 16
MAX_WAKE_WORD_LENGTH = 48

_NON_SPEECH_TAG = re.compile(
    r"<\|(?:\s*(?:Laughter|Cough|Applause|Noise|Cry|Sneeze|Breath)\s*)\|>",
    re.I,
)
_ANY_SENSEVOICE_TAG = re.compile(r"<\|[^|>]+?\|>")
_BRACKET_NOISE = re.compile(
    r"(?:\[(?:音乐|笑声?|掌声|咳嗽|噪音|杂音|叹气|呼吸|music|laughter|applause|cough|noise|sigh|breath)\]"
    r"|\((?:音乐|笑声?|掌声|咳嗽|噪音|杂音|叹气|呼吸|music|laughter|applause|cough|noise|sigh|breath)\)"
    r"|（(?:音乐|笑声?|掌声|咳嗽|噪音|杂音|叹气|呼吸)）"
    r"|♪[^♪]*♪|[♪♫]+)",
    re.I,
)
_SPLIT_WAKE_WORDS_RE = re.compile(r"[,，;；/|\n\r]+")
_STRIP_PUNCT_RE = re.compile(
    r"^[\s,，.。!！?？:：;；、~～—\-'\"“”‘’]+|[\s,，.。!！?？:：;；、~～—\-'\"“”‘’]+$"
)
_SPEAKABLE_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]")
_CJK_ONLY_RE = re.compile(r"^[\u4e00-\u9fff]+$")

# Leading greeting/attention openers tolerated before any wake word.
_GREETING_OPENER_RE = re.compile(
    r"^(?:"
    r"(?:hey|hi|hello|okay|ok|yo|uh|um)(?:[,，、.。!！?？:：\s]+|(?=[\u4e00-\u9fff]))"
    r"|(?:嘿|嗨|喂|你好|您好|哈喽|那个|请问|诶|哎)[,，、.。!！?？:：\s]*"
    r")+",
    re.I,
)

# Leading punctuation / address particles after a matched wake word.
_POST_WAKE_SEPARATOR_RE = re.compile(
    r"^(?:[啊呀呢吧哦噢呐啦嘞](?=$|[\s,，.。!！?？:：;；、~～—\-]))?"
    r"[\s,，.。!！?？:：;；、~～—\-]*"
)

# Extended phonetic groups for Mandarin ASR wake-word transliterations.
_WAKE_PHONETIC_GROUPS = (
    "泰太台态代特肽钛",
    "德得地底的登",
    "菲费飞绯法发芳非妃",
    "莉丽力利立粒礼理里梨俐",
    "多到道朵都度",
    "助住驻注祝主著",
    "手首授守兽",
    "克可科刻客考",
    "劳牢老拉",
)
_WAKE_PHONETIC_MAP = {ch: group[0] for group in _WAKE_PHONETIC_GROUPS for ch in group[1:]}

_BUILTIN_WAKE_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "ted": {
        "direct": (
            "ted",
            "teddy",
            "tad",
            "todd",
            "泰德",
            "太德",
            "特德",
            "台德",
            "代德",
            "泰得",
            "太得",
        ),
        "with_greeting": (
            "tech",
            "text",
            "head",
            "ed",
            "red",
            "ned",
            "jed",
        ),
    },
    "fairy": {
        "direct": (
            "fairy",
            "ferry",
            "faerie",
            "furry",
            "farry",
            "veri",
            "菲莉",
            "费莉",
            "法莉",
            "绯莉",
            "飞莉",
            "菲丽",
            "费丽",
            "发莉",
            "芳莉",
        ),
        "with_greeting": (
            "very",
            "vary",
            "peri",
            "mary",
        ),
    },
    "dot": {
        "direct": (
            "dot",
            "dott",
            "多特",
            "到特",
            "道特",
            "朵特",
        ),
        "with_greeting": (
            "doc",
            "dart",
        ),
    },
    "claude": {
        "direct": (
            "claude",
            "克劳德",
            "考德",
        ),
        "with_greeting": (
            "cloud",
            "clawed",
        ),
    },
    "assistant": {
        "direct": (
            "assistant",
            "小助手",
            "助手",
            "小助授",
            "小助首",
            "助授",
            "助首",
        ),
        "with_greeting": (),
    },
}

_ZH_DISMISS_RE = re.compile(
    r"^(?:(?:嗯|啊|哎|好|好的|好吧|行|行了|那|谢谢|多谢|感谢)[,，、.。!！\s]*)*"
    r"(?:"
    r"没事(?:儿)?了?|没(?:有)?(?:别的|其他)事(?:儿)?了?|暂时没事了?"
    r"|(?:你(?:可以|先)?|先)?退下(?:吧|了)?"
    r"|(?:先)?不用了?(?:[,，\s]*谢谢)?|谢谢[,，\s]*不用了?"
    r"|(?:你(?:可以|先)?|去|先)?休息(?:一下)?(?:吧|了)?"
    r"|先这样(?:吧|了)?|就先这样(?:吧|了)?"
    r"|结束(?:语音|对话|连续对话)|退出(?:唤醒|连续对话)|(?:进入)?待命(?:吧)?"
    r")"
    r"(?:[,，\s]*(?:谢谢|多谢|吧|啦|了|哈|啊|呀))*$",
    re.I,
)

_EN_DISMISS_RE = re.compile(
    r"^(?:(?:ok|okay|alright|well|um|uh|thank you|thanks)[,，.\s]+)*"
    r"(?:"
    r"never\s*mind|that(?:'s|s|\s+is)\s+all|nothing\s+else(?:\s+for\s+now)?"
    r"|no\s+thanks|no\s+thank\s+you|go\s+to\s+sleep|you\s+can\s+(?:rest|sleep)"
    r"|stand\s*by|dismiss|exit\s+wake\s+mode|bye|goodbye"
    r")"
    r"(?:[,，.\s]+(?:thanks|thank you|for now|now|please))*$",
    re.I,
)


def _clean_wake_text(text: str) -> tuple[str, bool]:
    if _NON_SPEECH_TAG.search(text):
        return "", True
    cleaned = _ANY_SENSEVOICE_TAG.sub(" ", text)
    cleaned = _BRACKET_NOISE.sub(" ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned, False


def _wake_skeleton(text: str) -> str:
    return "".join(_WAKE_PHONETIC_MAP.get(ch, ch) for ch in text)


def _strip_greeting_prefix(phrase: str) -> str:
    cleaned = _STRIP_PUNCT_RE.sub("", phrase.strip())
    match = _GREETING_OPENER_RE.match(cleaned)
    if match:
        rest = _STRIP_PUNCT_RE.sub("", cleaned[match.end() :].strip())
        if rest:
            return rest
    return cleaned


def normalize_wake_words(raw: Union[str, Sequence[str], None]) -> tuple[str, ...]:
    """Validate and normalize user-configured wake words."""
    if raw is None:
        return DEFAULT_WAKE_WORDS
    items: list[str]
    if isinstance(raw, str):
        items = _SPLIT_WAKE_WORDS_RE.split(raw)
    elif isinstance(raw, Sequence):
        items = []
        for entry in raw:
            if not isinstance(entry, str):
                raise ValueError("Wake words must be strings")
            items.extend(_SPLIT_WAKE_WORDS_RE.split(entry))
    else:
        raise ValueError("Wake words must be a string or list of strings")

    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = " ".join(_STRIP_PUNCT_RE.sub("", item).split())
        if not cleaned:
            continue
        if len(cleaned) > MAX_WAKE_WORD_LENGTH or any(
            not ch.isprintable() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned
        ):
            raise ValueError(
                f"Each wake word must be 1..{MAX_WAKE_WORD_LENGTH} printable characters"
            )
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(cleaned)
        if len(normalized) >= MAX_WAKE_WORDS:
            break
    return tuple(normalized) if normalized else DEFAULT_WAKE_WORDS


def normalize_window_seconds(
    value: Any,
    *,
    default: float,
    minimum: float,
    maximum: float,
    label: str,
) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number between {minimum:g} and {maximum:g} seconds")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < minimum or numeric > maximum:
        raise ValueError(f"{label} must be between {minimum:g} and {maximum:g} seconds")
    return round(numeric, 2)


@dataclass(frozen=True)
class WakeWordPolicy:
    enabled: bool = False
    wake_words: tuple[str, ...] = DEFAULT_WAKE_WORDS
    wake_window_seconds: float = DEFAULT_WAKE_WINDOW_SECONDS
    follow_up_window_seconds: float = DEFAULT_FOLLOW_UP_WINDOW_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "enabled", bool(self.enabled))
        object.__setattr__(self, "wake_words", normalize_wake_words(self.wake_words))
        object.__setattr__(
            self,
            "wake_window_seconds",
            normalize_window_seconds(
                self.wake_window_seconds,
                default=DEFAULT_WAKE_WINDOW_SECONDS,
                minimum=MIN_WAKE_WINDOW_SECONDS,
                maximum=MAX_WAKE_WINDOW_SECONDS,
                label="Wake window",
            ),
        )
        object.__setattr__(
            self,
            "follow_up_window_seconds",
            normalize_window_seconds(
                self.follow_up_window_seconds,
                default=DEFAULT_FOLLOW_UP_WINDOW_SECONDS,
                minimum=MIN_FOLLOW_UP_WINDOW_SECONDS,
                maximum=MAX_FOLLOW_UP_WINDOW_SECONDS,
                label="Follow-up window",
            ),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "wake_words": list(self.wake_words),
            "wake_window_seconds": self.wake_window_seconds,
            "follow_up_window_seconds": self.follow_up_window_seconds,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WakeWordPolicy:
        enabled_raw = raw.get("enabled", False)
        if not isinstance(enabled_raw, bool):
            raise ValueError("Invalid wake policy enabled flag")
        words_raw = raw.get("wake_words")
        if words_raw is not None and not isinstance(words_raw, (str, list, tuple)):
            raise ValueError("Invalid wake words list")
        return cls(
            enabled=enabled_raw,
            wake_words=words_raw,  # type: ignore[arg-type]
            wake_window_seconds=raw.get("wake_window_seconds", DEFAULT_WAKE_WINDOW_SECONDS),
            follow_up_window_seconds=raw.get(
                "follow_up_window_seconds", DEFAULT_FOLLOW_UP_WINDOW_SECONDS
            ),
        )


@dataclass(frozen=True)
class WakeMatch:
    matched: bool
    wake_word: str = ""
    remainder: str = ""
    dismissed: bool = False


def is_wake_dismiss_phrase(text: str) -> bool:
    """Return True when ``text`` is an explicit exit/sleep phrase returning to Standby."""
    cleaned, rejected = _clean_wake_text(str(text))
    if rejected or not cleaned:
        return False
    stripped = _STRIP_PUNCT_RE.sub("", cleaned)
    if not stripped:
        return False
    return bool(_ZH_DISMISS_RE.fullmatch(stripped) or _EN_DISMISS_RE.fullmatch(stripped))


def _has_valid_wake_boundary(text: str, end_pos: int, alias_is_cjk: bool) -> bool:
    """Ensure a wake token does not match the prefix of an unrelated word."""
    if end_pos >= len(text):
        return True
    nxt = text[end_pos]
    if nxt.isspace() or nxt in ",，.。!！?？:：;；、~～—-":
        return True
    if nxt in "啊呀呢吧哦噢呐啦嘞":
        after = end_pos + 1
        if (
            after >= len(text)
            or text[after].isspace()
            or text[after] in ",，.。!！?？:：;；、~～—-"
        ):
            return True
    if "\u4e00" <= nxt <= "\u9fff":
        return True
    return False


def _match_single_alias(
    target: str,
    alias: str,
    *,
    allow_cjk_homophone: bool = True,
) -> Optional[int]:
    """Return the matched character length at the start of ``target``, or None."""
    if not alias or not target:
        return None
    alias_cf = alias.casefold()
    target_cf = target.casefold()
    alias_is_cjk = bool(_CJK_ONLY_RE.fullmatch(alias_cf))

    if target_cf.startswith(alias_cf):
        end_pos = len(alias_cf)
        if _has_valid_wake_boundary(target, end_pos, alias_is_cjk):
            return end_pos
    if " " in alias_cf:
        parts = [re.escape(part) for part in alias_cf.split() if part]
        if len(parts) >= 2:
            sep_pattern = r"[\s,，.。!！?？:：;；、]+"
            multi_match = re.match(rf"^(?:{sep_pattern.join(parts)})", target_cf)
            if multi_match and _has_valid_wake_boundary(target, multi_match.end(), False):
                return multi_match.end()

    if allow_cjk_homophone and alias_is_cjk and len(alias_cf) >= 2 and len(target) >= len(alias_cf):
        prefix = target[: len(alias_cf)]
        if _CJK_ONLY_RE.fullmatch(prefix):
            if _wake_skeleton(prefix) == _wake_skeleton(alias_cf):
                if _has_valid_wake_boundary(target, len(alias_cf), True):
                    return len(alias_cf)
    return None


def _extract_remainder(raw_tail: str) -> str:
    tail = _POST_WAKE_SEPARATOR_RE.sub("", raw_tail).strip()
    tail = _STRIP_PUNCT_RE.sub("", tail).strip()
    if not _SPEAKABLE_TOKEN_RE.search(tail):
        return ""
    return tail


def match_wake_utterance(
    text: str,
    wake_words: Sequence[str] = DEFAULT_WAKE_WORDS,
) -> WakeMatch:
    """Check whether ``text`` begins with any configured wake word (with ASR tolerance)."""
    cleaned, rejected = _clean_wake_text(str(text))
    if rejected or not cleaned:
        return WakeMatch(matched=False)

    candidate = _STRIP_PUNCT_RE.sub("", cleaned).strip()
    if not candidate:
        return WakeMatch(matched=False)

    configured = normalize_wake_words(wake_words)
    greeting_match = _GREETING_OPENER_RE.match(candidate)
    after_greeting = (
        _STRIP_PUNCT_RE.sub("", candidate[greeting_match.end() :]).strip()
        if greeting_match is not None
        else candidate
    )
    had_greeting = greeting_match is not None and bool(after_greeting)

    alias_entries: list[tuple[str, str, bool]] = []
    for canonical in configured:
        stem = _strip_greeting_prefix(canonical)
        stem_cf = stem.casefold()
        alias_entries.append((canonical, canonical, False))
        if stem and stem.casefold() != canonical.casefold():
            alias_entries.append((canonical, stem, False))
        builtin = _BUILTIN_WAKE_ALIASES.get(stem_cf)
        if builtin is not None:
            for direct_alias in builtin["direct"]:
                alias_entries.append((canonical, direct_alias, False))
            for greet_alias in builtin["with_greeting"]:
                alias_entries.append((canonical, greet_alias, True))
        elif stem_cf in ("小助手", "助手"):
            for direct_alias in _BUILTIN_WAKE_ALIASES["assistant"]["direct"]:
                alias_entries.append((canonical, direct_alias, False))

    alias_entries.sort(key=lambda item: len(item[1]), reverse=True)

    surfaces: list[tuple[str, bool]] = [(candidate, False)]
    if had_greeting:
        surfaces.append((after_greeting, True))

    for surface, surface_has_greeting in surfaces:
        for canonical, alias, requires_greeting in alias_entries:
            if requires_greeting and not surface_has_greeting:
                continue
            matched_len = _match_single_alias(surface, alias)
            if matched_len is None:
                continue
            remainder = _extract_remainder(surface[matched_len:])
            if remainder:
                repeat_len = _match_single_alias(remainder, alias)
                if repeat_len is not None:
                    remainder = _extract_remainder(remainder[repeat_len:])
            if remainder and re.fullmatch(
                r"(?:你好|您好|嗨|嘿|哈喽|在吗|在不在|hi|hello|hey|are you there)",
                remainder,
                re.I,
            ):
                remainder = ""
            dismissed = bool(remainder and is_wake_dismiss_phrase(remainder))
            return WakeMatch(
                matched=True,
                wake_word=canonical,
                remainder="" if dismissed else remainder,
                dismissed=dismissed,
            )

    if had_greeting:
        first_token_match = re.match(r"^([A-Za-z]{3,24})", after_greeting)
        if first_token_match:
            token = first_token_match.group(1)
            token_end = first_token_match.end()
            if _has_valid_wake_boundary(after_greeting, token_end, False):
                for canonical in configured:
                    stem = _strip_greeting_prefix(canonical)
                    if (
                        stem.isascii()
                        and len(stem) >= 4
                        and SequenceMatcher(None, token.casefold(), stem.casefold()).ratio() >= 0.82
                    ):
                        remainder = _extract_remainder(after_greeting[token_end:])
                        dismissed = bool(remainder and is_wake_dismiss_phrase(remainder))
                        return WakeMatch(
                            matched=True,
                            wake_word=canonical,
                            remainder="" if dismissed else remainder,
                            dismissed=dismissed,
                        )

    return WakeMatch(matched=False)


class _SessionWakeWordMixin:
    """Wake-word and post-TTS follow-up window state machine for :class:`VoiceSession`."""

    _wake_policy: WakeWordPolicy
    _wake_state: WakeState
    _wake_timer_task: Optional[asyncio.Task[None]]
    _wake_timer_seq: int
    _woken_turn_active: bool
    _ptt_bypass_active: bool
    _capture_bypass_wake: bool
    _synthesizing_speech: bool
    _awaiting_direct_reply: bool
    _closed: bool
    _user_speaking: bool
    _recognizing_audio: bool
    _utterances: asyncio.Queue[Any]
    _pending_spoken_parts: list[str]
    _reply: Optional[asyncio.Task[None]]
    _playing: bool
    _speech: asyncio.Queue[Any]
    _unplayed_audio: set[int]

    def _has_pending_user_speech(self) -> bool:
        return (
            self._user_speaking
            or self._recognizing_audio
            or not self._utterances.empty()
            or bool(self._pending_spoken_parts)
        )

    def _has_pending_assistant_output(self) -> bool:
        return (
            self._reply is not None
            or self._awaiting_direct_reply
            or self._synthesizing_speech
            or not self._speech.empty()
            or bool(self._unplayed_audio)
            or self._playing
        )

    async def send(
        self,
        payload: Dict[str, Any],
        audio: Optional[bytes] = None,
        *,
        input_generation: Optional[int] = None,
    ) -> None:
        raise NotImplementedError

    async def state(self, value: str) -> None:
        raise NotImplementedError

    async def interrupt(
        self, *, invalidate_input: bool = True, input_generation: Optional[int] = None
    ) -> None:
        raise NotImplementedError

    def _clear_pending_spoken(self) -> None:
        raise NotImplementedError

    @property
    def wake_policy(self) -> WakeWordPolicy:
        return self._wake_policy

    @property
    def wake_state(self) -> WakeState:
        return self._wake_state

    def wake_state_payload(
        self,
        *,
        matched_wake_word: Optional[str] = None,
        reason: Optional[str] = None,
        window_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "type": "wake_state",
            "state": self._wake_state,
            "enabled": self._wake_policy.enabled,
            "wake_words": list(self._wake_policy.wake_words),
            "wake_window_seconds": self._wake_policy.wake_window_seconds,
            "follow_up_window_seconds": self._wake_policy.follow_up_window_seconds,
        }
        if window_seconds is not None:
            payload["expires_in"] = window_seconds
        if matched_wake_word:
            payload["matched_wake_word"] = matched_wake_word
        if reason:
            payload["reason"] = reason
        return payload

    def _cancel_wake_timer(self) -> None:
        self._wake_timer_seq += 1
        if self._wake_timer_task is not None and not self._wake_timer_task.done():
            self._wake_timer_task.cancel()
        self._wake_timer_task = None

    def _schedule_wake_expiry(self, seconds: float, *, expected_state: WakeState) -> None:
        self._cancel_wake_timer()
        seq = self._wake_timer_seq
        self._wake_timer_task = asyncio.create_task(
            self._expire_wake_window(seconds, expected_state, seq)
        )

    async def _expire_wake_window(
        self, seconds: float, expected_state: WakeState, seq: int
    ) -> None:
        try:
            await asyncio.sleep(max(0.02, seconds))
            while (
                not self._closed
                and seq == self._wake_timer_seq
                and self._wake_state == expected_state
            ):
                if self._has_pending_user_speech() or self._has_pending_assistant_output():
                    await asyncio.sleep(0.05)
                    continue
                break
            if (
                not self._closed
                and seq == self._wake_timer_seq
                and self._wake_policy.enabled
                and self._wake_state == expected_state
            ):
                self._woken_turn_active = False
                self._ptt_bypass_active = False
                self._capture_bypass_wake = False
                self._awaiting_direct_reply = False
                self._wake_state = "standby"
                await self.send(self.wake_state_payload(reason="timeout"))
        except asyncio.CancelledError:
            raise

    async def _enter_standby(self, *, reason: str = "standby") -> None:
        self._cancel_wake_timer()
        self._woken_turn_active = False
        self._ptt_bypass_active = False
        self._capture_bypass_wake = False
        self._awaiting_direct_reply = False
        if not self._wake_policy.enabled:
            self._wake_state = "off"
            return
        changed = self._wake_state != "standby"
        self._wake_state = "standby"
        if changed or reason in ("dismissed", "timeout", "muted", "enabled"):
            await self.send(self.wake_state_payload(reason=reason))

    async def _enter_awake(
        self,
        *,
        matched_wake_word: Optional[str] = None,
        reason: str = "wake_word",
        start_timer: bool = True,
    ) -> None:
        if not self._wake_policy.enabled:
            return
        self._cancel_wake_timer()
        self._wake_state = "awake"
        window = self._wake_policy.wake_window_seconds if start_timer else None
        await self.send(
            self.wake_state_payload(
                matched_wake_word=matched_wake_word,
                reason=reason,
                window_seconds=window,
            )
        )
        if start_timer:
            self._schedule_wake_expiry(
                self._wake_policy.wake_window_seconds, expected_state="awake"
            )

    async def _enter_follow_up(self, *, reason: str = "reply_finished") -> None:
        if not self._wake_policy.enabled:
            return
        self._cancel_wake_timer()
        self._wake_state = "follow_up"
        window = self._wake_policy.follow_up_window_seconds
        await self.send(self.wake_state_payload(reason=reason, window_seconds=window))
        self._schedule_wake_expiry(window, expected_state="follow_up")

    async def set_wake_policy(self, policy: WakeWordPolicy) -> None:
        self._wake_policy = policy
        if not policy.enabled:
            self._cancel_wake_timer()
            self._woken_turn_active = False
            self._wake_state = "off"
            await self.send(self.wake_state_payload(reason="disabled"))
            return
        if self._wake_state == "off":
            await self._enter_standby(reason="enabled")
        elif self._wake_state == "awake" and self._reply is None:
            await self._enter_awake(reason="updated", start_timer=True)
        elif self._wake_state == "follow_up" and self._reply is None:
            await self._enter_follow_up(reason="updated")
        else:
            await self.send(self.wake_state_payload(reason="updated"))

    async def set_ptt_active(self, active: bool) -> None:
        self._ptt_bypass_active = bool(active)
        if active:
            self._capture_bypass_wake = True
            if self._wake_policy.enabled and self._wake_state == "standby":
                await self._enter_awake(reason="push_to_talk", start_timer=True)
        else:
            self._capture_bypass_wake = False

    async def _evaluate_wake_gate(
        self,
        utterance_text: str,
        *,
        bypass_wake: bool = False,
        overlapping: bool,
        music_background: bool,
        spoken_context: str,
        attenuated_background: bool,
        speech_rms: Optional[float],
        duration_seconds: Optional[float],
        generation: int,
        decide_fn: Callable[..., Any],
    ) -> tuple[bool, bool, str, str, str]:
        """Apply the wake-word / follow-up state machine to a recognized utterance.

        Returns ``(handled, wake_addressed, action, reason, updated_text)``.
        When ``handled`` is True, the caller should return immediately.
        """
        ptt_bypass = bool(bypass_wake)
        wake_match = match_wake_utterance(utterance_text, self._wake_policy.wake_words)
        if self._wake_state == "standby" and not ptt_bypass:
            if not wake_match.matched:
                if overlapping:
                    await self.send(
                        {
                            "type": "barge_in",
                            "action": "ignore",
                            "reason": "wake_word_standby",
                        },
                        input_generation=generation,
                    )
                if not self._playing and self._reply is None:
                    await self.state("listening")
                return True, False, "ignore", "wake_word_standby", utterance_text
            if wake_match.dismissed:
                self._clear_pending_spoken()
                if overlapping or self._playing or self._unplayed_audio:
                    await self.interrupt(invalidate_input=False, input_generation=generation)
                await self._enter_standby(reason="dismissed")
                if not self._playing and self._reply is None:
                    await self.state("listening")
                return True, False, "ignore", "dismissed", ""
            if not wake_match.remainder:
                if overlapping or self._playing or self._unplayed_audio:
                    await self.interrupt(invalidate_input=False, input_generation=generation)
                await self._enter_awake(
                    matched_wake_word=wake_match.wake_word,
                    reason="wake_word",
                    start_timer=True,
                )
                if not self._playing and self._reply is None:
                    await self.state("listening")
                return True, False, "ignore", "wake_word", ""
            stripped = wake_match.remainder
            sub_decision = decide_fn(
                stripped,
                overlapping=overlapping or music_background,
                spoken_text=spoken_context,
                background=attenuated_background,
                speech_rms=speech_rms,
                duration_seconds=duration_seconds,
            )
            if sub_decision.action == "ignore":
                await self._enter_awake(
                    matched_wake_word=wake_match.wake_word,
                    reason="wake_word",
                    start_timer=True,
                )
                if not self._playing and self._reply is None:
                    await self.state("listening")
                return True, False, "ignore", "wake_word", ""
            if sub_decision.action == "stop":
                return False, True, "stop", "wake_stop", stripped
            if attenuated_background:
                return False, True, "confirm", "background_attenuated", stripped
            self._woken_turn_active = True
            await self._enter_awake(
                matched_wake_word=wake_match.wake_word,
                reason="wake_command",
                start_timer=False,
            )
            return False, True, "send", "wake_command", sub_decision.text or stripped

        # Session is in ``awake`` or ``follow_up`` (or PTT bypass).
        if wake_match.matched:
            if wake_match.dismissed:
                self._clear_pending_spoken()
                if overlapping or self._playing or self._unplayed_audio:
                    await self.interrupt(invalidate_input=False, input_generation=generation)
                await self._enter_standby(reason="dismissed")
                if not self._playing and self._reply is None:
                    await self.state("listening")
                return True, False, "ignore", "dismissed", ""
            if not wake_match.remainder:
                if overlapping or self._playing or self._unplayed_audio:
                    await self.interrupt(invalidate_input=False, input_generation=generation)
                await self._enter_awake(
                    matched_wake_word=wake_match.wake_word,
                    reason="wake_word",
                    start_timer=True,
                )
                if not self._playing and self._reply is None:
                    await self.state("listening")
                return True, False, "ignore", "wake_word", ""
            stripped = wake_match.remainder
            sub_decision = decide_fn(
                stripped,
                overlapping=overlapping or music_background,
                spoken_text=spoken_context,
                background=attenuated_background,
                speech_rms=speech_rms,
                duration_seconds=duration_seconds,
            )
            if sub_decision.action == "stop":
                return False, True, "stop", "wake_stop", stripped
            if attenuated_background:
                return False, True, "confirm", "background_attenuated", stripped
            return False, True, "send", "wake_command", sub_decision.text or stripped
        if is_wake_dismiss_phrase(utterance_text):
            self._clear_pending_spoken()
            if overlapping or self._playing or self._unplayed_audio:
                await self.interrupt(invalidate_input=False, input_generation=generation)
            await self._enter_standby(reason="dismissed")
            if not self._playing and self._reply is None:
                await self.state("listening")
            return True, False, "ignore", "dismissed", ""
        return False, False, "", "", utterance_text
