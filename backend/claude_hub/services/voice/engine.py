"""Local speech engine: Silero VAD, SenseVoice ASR and Kokoro TTS via sherpa-onnx.

Models load lazily on first use and are shared by every voice session. All
inference is CPU-bound native code, so callers run it in worker threads.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import os
import re
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Hashable, Iterator, List, Optional, Protocol, Sequence

from ..runtime_isolation import resolve_runtime_home
from .config import (
    CLASSIC_KOKORO_SPEAKER_ID,
    DISTILLED_FAIRY_MODEL_DIR,
    DISTILLED_FAIRY_SPEAKER_ID,
    VoiceSettings,
)
from .kws import create_spotter as create_keyword_spotter

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16_000
VAD_WINDOW = 512


_BACKGROUND_EVENTS = {"BGM", "Music"}
# Kana or Hangul in a result usually means a misdetected short Mandarin phrase.
_IMPLAUSIBLE_SCRIPT = re.compile(r"[\u3040-\u30ff\uac00-\ud7af]")

_TECH_LEXICON_PATH = Path(__file__).with_name("lexicon-tech-en.txt")


def _load_tech_lexicon_words() -> frozenset[str]:
    if not _TECH_LEXICON_PATH.exists():
        return frozenset()
    words: set[str] = set()
    for line in _TECH_LEXICON_PATH.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if parts:
            words.add(parts[0].lower())
    return frozenset(words)


_NATIVE_COMPOUND_WORDS = frozenset(
    {
        "typescript",
        "javascript",
        "playwright",
        "subagent",
        "codebase",
        "markdown",
        "middleware",
        "callback",
        "endpoint",
        "payload",
        "timeout",
        "sql",
        "ci",
        "ai",
        "io",
        "ok",
        "db",
    }
)
_KNOWN_TECH_WORDS = _load_tech_lexicon_words() | _NATIVE_COMPOUND_WORDS
_LEMMA_WORD_RE = re.compile(r"^[a-z]{3,18}$")
_INFLECTION_VOWELS_OR_R = frozenset(
    {"A", "I", "O", "W", "Y", "a", "i", "u", "æ", "ɑ", "ɔ", "ə", "ɛ", "ɜ", "ɪ", "ʊ", "ʌ", "ᵊ", "ɹ"}
)
_INFLECTION_SIBILANTS = frozenset({"s", "z", "ʃ", "ʒ", "ʧ", "ʤ"})
_INFLECTION_VOICELESS_S = frozenset({"p", "t", "k", "f", "θ"})
_INFLECTION_VOICELESS_ED = frozenset({"p", "k", "f", "θ", "s", "ʃ", "ʧ"})


def _is_known_tech_word(low: str) -> bool:
    if low in _KNOWN_TECH_WORDS:
        return True
    if low.endswith("es") and low[:-2] in _KNOWN_TECH_WORDS:
        return True
    if low.endswith("s") and low[:-1] in _KNOWN_TECH_WORDS:
        return True
    return False


def _prev_base_phoneme(phs: List[str]) -> str:
    for ch in reversed(phs[:-1]):
        if ch not in ("ˈ", "ˌ"):
            return ch
    return ""


def _inflect_english_s(phs: List[str]) -> List[str]:
    last = phs[-1]
    if last in _INFLECTION_SIBILANTS:
        return [*phs, "ᵻ", "z"]
    if last in _INFLECTION_VOICELESS_S:
        return [*phs, "s"]
    return [*phs, "z"]


def _inflect_english_ed(phs: List[str]) -> List[str]:
    last = phs[-1]
    if last == "t":
        if _prev_base_phoneme(phs) in _INFLECTION_VOWELS_OR_R:
            return [*phs[:-1], "ɾ", "ᵻ", "d"]
        return [*phs, "ᵻ", "d"]
    if last == "d":
        return [*phs, "ᵻ", "d"]
    if last in _INFLECTION_VOICELESS_ED:
        return [*phs, "t"]
    return [*phs, "d"]


def _inflect_english_ing(phs: List[str]) -> List[str]:
    if phs[-1] == "t" and _prev_base_phoneme(phs) in _INFLECTION_VOWELS_OR_R:
        return [*phs[:-1], "ɾ", "ɪ", "ŋ"]
    return [*phs, "ɪ", "ŋ"]


def _ensure_english_inflection_lexicon(
    base_lexicon: Path, tech_lexicon: Path, cache_dir: Path
) -> Optional[Path]:
    """Derive regular -s/-ed/-ing forms missing from Kokoro's static lemma lexicon."""
    sources = [p for p in (base_lexicon, tech_lexicon) if p.is_file()]
    if not sources:
        return None
    hasher = hashlib.sha256(b"kokoro-en-inflections-v1\n")
    for src in sources:
        st = src.stat()
        hasher.update(f"{src.name}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
        if src == tech_lexicon:
            hasher.update(src.read_bytes())
    digest = hasher.hexdigest()[:12]
    filename = f".lexicon-en-inflections-{digest}.txt"
    target = cache_dir / filename
    if target.is_file() and target.stat().st_size > 0:
        return target

    entries: dict[str, List[str]] = {}
    for src in sources:
        for line in src.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = stripped.split()
            if len(parts) >= 2:
                entries[parts[0]] = parts[1:]
    if not entries:
        return None

    derived: dict[str, List[str]] = {}
    for word, phs in list(entries.items()):
        if not _LEMMA_WORD_RE.match(word):
            continue
        if word.endswith("y") and word[-2] not in "aeiou":
            s_form = word[:-1] + "ies"
            ed_form = word[:-1] + "ied"
        else:
            s_form = word + ("es" if word.endswith(("s", "x", "z", "ch", "sh")) else "s")
            ed_form = word + ("d" if word.endswith("e") else "ed")
        ing_form = (
            word[:-1] + "ing"
            if word.endswith("e") and not word.endswith(("ee", "ye", "oe"))
            else word + "ing"
        )
        if s_form not in entries and s_form not in derived:
            derived[s_form] = _inflect_english_s(phs)
        if ed_form not in entries and ed_form not in derived:
            derived[ed_form] = _inflect_english_ed(phs)
        if ing_form not in entries and ing_form not in derived:
            derived[ing_form] = _inflect_english_ing(phs)

    if not derived:
        return None
    payload = "".join(f"{w} {' '.join(phs)}\n" for w, phs in derived.items())
    for directory in (cache_dir, Path(tempfile.gettempdir())):
        try:
            directory.mkdir(parents=True, exist_ok=True)
            out_path = directory / filename
            if out_path.is_file() and out_path.stat().st_size > 0:
                return out_path
            tmp_path = directory / f"{filename}.{os.getpid()}.tmp"
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, out_path)
            return out_path
        except OSError:
            continue
    return None


_COMMON_UPPER_WORDS = frozenset(
    {
        "A",
        "I",
        "AM",
        "PM",
        "IN",
        "ON",
        "AT",
        "TO",
        "OF",
        "BY",
        "OR",
        "AN",
        "AS",
        "IS",
        "IF",
        "IT",
        "BE",
        "WE",
        "HE",
        "ME",
        "MY",
        "NO",
        "SO",
        "UP",
        "GO",
        "DO",
        "US",
        "UK",
        "ALL",
        "AND",
        "FOR",
        "NOT",
        "NOW",
        "NEW",
        "OLD",
        "ONE",
        "TWO",
        "OUT",
        "END",
        "RUN",
        "SET",
        "GET",
        "PUT",
        "ADD",
        "RAW",
        "LOG",
        "MAX",
        "MIN",
        "PASS",
        "FAIL",
        "TRUE",
        "NULL",
        "NONE",
        "VOID",
        "MAIN",
        "HEAD",
        "ROOT",
        "PORT",
        "HOST",
        "PATH",
        "FILE",
        "MODE",
        "AUTO",
        "FAST",
        "SLOW",
        "STOP",
        "WAIT",
        "DONE",
        "OPEN",
        "LIVE",
        "TEST",
        "SYNC",
        "TASK",
        "TURN",
        "CHAT",
        "USER",
        "CODE",
        "DATA",
        "TEXT",
        "INFO",
        "WARN",
        "API",
    }
)
_CAMEL_BOUNDARY_1 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")
_SNAKE_INNER_RE = re.compile(r"(?<=[A-Za-z0-9])_+(?=[A-Za-z0-9])")
_SNAKE_EDGE_RE = re.compile(r"(?<![A-Za-z0-9])_+(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])_+(?![A-Za-z0-9])")
_COMPOUND_SEP_RE = re.compile(r"\b([A-Za-z]+)[-_]+([A-Za-z]+)\b")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_CASE_SENSITIVE_ACRONYMS = (
    (re.compile(r"\bMRs\b"), "mrsacr"),
    (re.compile(r"\bMR\b"), "mracr"),
    (re.compile(r"\bIDs\b"), "idsacr"),
    (re.compile(r"\bID\b"), "idacr"),
    (re.compile(r"\bOS\b"), "osacr"),
)
_SHORTHAND_WORDS = (
    (re.compile(r"\be2e\b", re.IGNORECASE), "end to end"),
    (re.compile(r"\bk8s\b", re.IGNORECASE), "kubernetes"),
    (re.compile(r"\bi18n\b", re.IGNORECASE), "internationalization"),
    (re.compile(r"\ba11y\b", re.IGNORECASE), "accessibility"),
    (re.compile(r"\bsha(?=\d+\b)", re.IGNORECASE), "shaacr "),
    (re.compile(r"\bipv([46])\b", re.IGNORECASE), r"i p v \1"),
    (re.compile(r"\bsqlite\b", re.IGNORECASE), "s q l lite"),
)
_ALNUM_PART_RE = re.compile(r"[A-Za-z]+|\d+")
_CHONG_POLYPHONE_RE = re.compile(
    r"重(?=(?:构|试|连|跑|写|算|建|载|发|排|做|调|绘|设|置|复|新|叠|合|组|现|申|命名|编译|部署|采样|平衡|定向|定位|加载|连接|启动|入队|分配))"
)
_NUM_SLASH_RE = re.compile(r"(?<![/\d.])(\d+)\s*/\s*(\d+)(?![/\d.])")


def _normalize_ascii_token(token: str) -> str:
    low = token.lower()
    if _is_known_tech_word(low):
        return low
    # Split mixed letter+digit identifiers (e.g. P0 -> p 0, fp16 -> fp 16, int8 -> int 8, base64 -> base 64).
    if re.search(r"[A-Za-z]\d|\d[A-Za-z]", token):
        parts = _ALNUM_PART_RE.findall(token)
        if len(parts) > 1:
            return " ".join(
                part if part.isdigit() else _normalize_ascii_token(part) for part in parts
            )
    # Split CamelCase identifiers (e.g. ChatVoicePanel -> chat voice panel) while keeping inner acronyms intact.
    if re.search(r"[a-z0-9][A-Z]|[A-Z]{2,}[a-z]", token):
        split_camel = _CAMEL_BOUNDARY_1.sub(r"\1 \2", token)
        split_camel = _CAMEL_BOUNDARY_2.sub(r"\1 \2", split_camel)
        if split_camel != token:
            return " ".join(_normalize_ascii_token(part) for part in split_camel.split())
    if 2 <= len(token) <= 4 and token.isupper() and token not in _COMMON_UPPER_WORDS:
        return " ".join(ch.lower() for ch in token)
    return low


def normalize_cpu_tts_text(text: str) -> str:
    """Normalize English compounds, identifiers, and mixed alphanumeric terms for Kokoro TTS."""
    if not text:
        return text
    out = _CHONG_POLYPHONE_RE.sub("崇", text)
    out = _NUM_SLASH_RE.sub(r"\1 \2", out)
    if not re.search(r"[A-Za-z]", out):
        return out
    expanded = _COMPOUND_SEP_RE.sub(
        lambda m: (
            (m.group(1) + m.group(2)).lower()
            if _is_known_tech_word((m.group(1) + m.group(2)).lower())
            else f"{m.group(1)} {m.group(2)}"
        ),
        out,
    )
    expanded = _SNAKE_INNER_RE.sub(" ", expanded)
    expanded = _SNAKE_EDGE_RE.sub("", expanded)
    for pat, repl in _SHORTHAND_WORDS:
        expanded = pat.sub(repl, expanded)
    expanded = re.sub(
        r"(?<=\b[a-z]{2})\s+id\b|(?<=\b[a-z]{3})\s+id\b|(?<=\b[a-z]{4})\s+id\b|(?<=\b[a-z]{5})\s+id\b|(?<=\b[a-z]{6})\s+id\b|(?<=\b[a-z]{7})\s+id\b",
        " idacr",
        expanded,
    )
    for pat, repl in _CASE_SENSITIVE_ACRONYMS:
        expanded = pat.sub(repl, expanded)
    expanded = _ASCII_TOKEN_RE.sub(lambda m: _normalize_ascii_token(m.group(0)), expanded)
    return expanded


_SENTENCE_END_CHARS = frozenset("。！？!?；;\n")
_COLON_PAUSE_CHARS = frozenset("：:")
_COMMA_PAUSE_CHARS = frozenset("，,")
_DUNHAO_PAUSE_CHARS = frozenset("、")
_NON_WORD_SPACE_RE = re.compile(r"(?<![A-Za-z0-9])\s+|\s+(?![A-Za-z0-9])")
_ASCII_PHRASE_SPAN_RE = re.compile(r"[A-Za-z0-9]+(?:[\s._/-]+[A-Za-z0-9]+)*")
_CPP_UNIT_TOKEN_RE = re.compile(r"[\u3400-\u9fff]|[A-Za-z0-9]+")
_CPP_PUNCT_SPLIT_RE = re.compile(r"([，,。！？!?；;：:、]+)")
_GRAMMAR_BEFORE_RE = re.compile(
    r"^(?:并|并且|而且|或者|还是|以及|同时|然后|接着|随后|在|从|把|将|对|向|由|给|为|按|用|以|通过|根据|关于|如果|要是|虽然|尽管|因为|由于|所以|因此|但|但是|不过|而)"
)
_GRAMMAR_AFTER_RE = re.compile(r"(?:的|地|得|了|着|过|中|内|外|上|下|前|后|里|时)$")


def _split_over20_cpp_span(span: str) -> str:
    tokens = list(_CPP_UNIT_TOKEN_RE.finditer(span))
    n = len(tokens)
    if n <= 20:
        return span
    lo = max(6, n - 19)
    hi = min(19, n - 6)
    target = n / 2.0
    best_pos = None
    best_score = -1e9
    for k in range(lo, hi + 1):
        char_pos = tokens[k].start()
        left = span[:char_pos]
        right = span[char_pos:]
        score = -abs(k - target) * 0.4
        if _GRAMMAR_BEFORE_RE.match(right.lstrip()):
            score += 10.0
        if _GRAMMAR_AFTER_RE.search(left.rstrip()):
            score += 8.0
        if left.endswith(" ") or right.startswith(" "):
            score += 2.0
        if best_pos is None or score > best_score:
            best_score = score
            best_pos = char_pos
    if best_pos is None:
        best_pos = tokens[min(15, n // 2)].start()
    return span[:best_pos].rstrip() + "，" + _split_over20_cpp_span(span[best_pos:].lstrip())


def _balance_long_unpunctuated_for_cpp(text: str) -> str:
    """Prevent sherpa-onnx C++ 20-unit hard split from leaving 1-3 char orphan tails."""
    parts = _CPP_PUNCT_SPLIT_RE.split(text)
    out: List[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 0 and part:
            out.append(_split_over20_cpp_span(part))
        else:
            out.append(part)
    return "".join(out)


def _clause_units(text: str) -> float:
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    other = len(text) - cjk
    return cjk + other * 0.35


def _unit_window_end(text: str, budget: float) -> int:
    limit = 0
    acc = 0.0
    for ch in text:
        acc += 1.0 if "\u3400" <= ch <= "\u9fff" else 0.35
        limit += 1
        if acc >= budget:
            break
    return limit


def _avoid_mid_ascii_cut(text: str, pos: int) -> int:
    """Never cut inside an English word or adjacent English phrase such as 'Stop turn'."""
    if pos <= 0 or pos >= len(text):
        return pos
    for m in _ASCII_PHRASE_SPAN_RE.finditer(text):
        if m.start() < pos < m.end():
            return m.end()
    return pos


def split_cpu_tts_clauses(text: str, *, first_max: int = 20, max_chars: int = 28) -> List[str]:
    """Split text into prosodic clauses while preserving full sentences, vocatives, and English phrases."""
    stripped = text.strip()
    if not stripped:
        return []
    if _clause_units(stripped) <= 27:
        inner_strong_fast = [
            m for m in re.finditer(r"[。！？!?；;\n]|\.(?=\s)", stripped[:-1]) if m.end() >= 4
        ]
        if not inner_strong_fast:
            return [stripped]
    clauses: List[str] = []
    remaining = stripped
    while remaining:
        strong_budget = float(max(first_max + 7, 27) if not clauses else max(max_chars + 2, 30))
        soft_budget = float(first_max if not clauses else max_chars)
        rem_units = _clause_units(remaining)
        inner_strong = [
            m for m in re.finditer(r"[。！？!?；;\n]|\.(?=\s)", remaining[:-1]) if m.end() >= 4
        ]
        if (
            rem_units <= (strong_budget if inner_strong else max(strong_budget, 31.5))
            and not inner_strong
        ):
            # Keep a single final sentence intact so vocative pauses (`…，主人。`) stay whole.
            clauses.append(remaining)
            break
        strong_limit = _unit_window_end(remaining, strong_budget)
        strong_window = remaining[:strong_limit]
        strong = list(re.finditer(r"[。！？!?；;\n]|\.(?=\s)", strong_window))
        min_strong = 4 if not clauses else 6
        valid_strong = [m for m in strong if m.end() >= min_strong]
        if valid_strong:
            # Emit each complete sentence as its own prosodic unit so inter-sentence breath stays intact.
            end = valid_strong[0].end()
        else:
            char_limit = _unit_window_end(remaining, soft_budget)
            window = remaining[:char_limit]
            # Never split right after a short opening vocative like `主人，` or `报告主人，`.
            min_soft = 10 if not clauses else 12
            punct_soft = [m for m in re.finditer(r"[：:，,、]", window) if m.end() >= min_soft]
            if punct_soft:
                cand_end = punct_soft[-1].end()
                tail_rem = remaining[cand_end:].lstrip()
                if not inner_strong and rem_units <= 36.0 and _clause_units(tail_rem) < 11.5:
                    clauses.append(remaining)
                    break
                end = cand_end
            else:
                lookahead = remaining[: char_limit + 18]
                ahead_punct = re.search(r"[。！？!?；;：:，,、\n]", lookahead[char_limit:])
                if ahead_punct is not None:
                    end = char_limit + ahead_punct.end()
                else:
                    colon_soft = [m for m in re.finditer(r"：|:(?!\d)", window) if m.end() >= 5]
                    if colon_soft:
                        end = colon_soft[-1].end()
                    else:
                        space_soft = [
                            m
                            for m in _NON_WORD_SPACE_RE.finditer(window)
                            if m.end() >= (10 if not clauses else 18)
                        ]
                        end = (
                            space_soft[-1].end()
                            if space_soft
                            else _avoid_mid_ascii_cut(remaining, char_limit)
                        )
        piece = remaining[:end].strip()
        if piece:
            clauses.append(piece)
        remaining = remaining[end:].lstrip()
    return clauses


class RecognizedText(str):
    """Recognized words; ``background`` marks speech mixed with music."""

    background: bool

    def __new__(cls, text: str, *, background: bool = False) -> "RecognizedText":
        value = super().__new__(cls, text)
        value.background = background
        return value


@dataclass
class Speech:
    """Synthesized mono PCM16 little-endian audio."""

    pcm: bytes
    sample_rate: int


class SpeechCache:
    """An engine-owned bounded PCM LRU. Empty audio is never retained."""

    def __init__(self, maxsize: int) -> None:
        self.maxsize = maxsize
        self._entries: OrderedDict[Hashable, Speech] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Hashable) -> Optional[Speech]:
        with self._lock:
            speech = self._entries.get(key)
            if speech is not None:
                self._entries.move_to_end(key)
            return speech

    def put(self, key: Hashable, speech: Speech) -> Speech:
        if self.maxsize and speech.pcm:
            with self._lock:
                self._entries[key] = speech
                self._entries.move_to_end(key)
                while len(self._entries) > self.maxsize:
                    self._entries.popitem(last=False)
        return speech


@dataclass
class EngineStatus:
    available: bool
    reason: Optional[str] = None
    missing: List[str] = field(default_factory=list)


class SpeechSegmenter(Protocol):
    def accept(self, samples: Any) -> List[Any]:
        """Feed float32 16 kHz samples; return completed utterances."""

    @property
    def speaking(self) -> bool: ...

    def flush(self) -> List[Any]: ...


class SpeechEngine(Protocol):
    def status(self) -> EngineStatus: ...

    def segmenter(self) -> SpeechSegmenter: ...

    def keyword_spotter(self, wake_words: Sequence[str]) -> Any:
        """Streaming wake-word spotter; ``None`` when unsupported or unavailable."""

    def transcribe(
        self, samples: Any, *, prefer_cpu: bool = False, overlapping: bool = False
    ) -> str:
        """Decode audio, optionally prioritizing local/barge-in recognition."""

    def synthesize(
        self,
        text: str,
        *,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        prefer_cpu: bool = False,
    ) -> Speech:
        """Speak with optional voice, speed and local routing overrides."""


class _SherpaSegmenter:
    def __init__(self, sherpa: Any, config: Any, max_seconds: float) -> None:
        self._vad = sherpa.VoiceActivityDetector(config, buffer_size_in_seconds=max_seconds + 5)
        self._pending: Any = None

    @property
    def speaking(self) -> bool:
        return bool(self._vad.is_speech_detected())

    def _drain(self) -> List[Any]:
        segments = []
        while not self._vad.empty():
            segments.append(self._vad.front.samples)
            self._vad.pop()
        return segments

    def accept(self, samples: Any) -> List[Any]:
        import numpy as np

        buffered = samples if self._pending is None else np.concatenate([self._pending, samples])
        usable = len(buffered) - len(buffered) % VAD_WINDOW
        self._pending = buffered[usable:] if usable < len(buffered) else None
        for start in range(0, usable, VAD_WINDOW):
            self._vad.accept_waveform(buffered[start : start + VAD_WINDOW])
        return self._drain()

    def flush(self) -> List[Any]:
        self._vad.flush()
        return self._drain()


class SherpaSpeechEngine:
    def __init__(self, settings: VoiceSettings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._asr_lock = threading.Lock()
        self._tts_lock = threading.Lock()
        self._asr: Any = None
        self._asr_fallback: Any = None
        self._tts: Any = None
        self._classic_tts: Any = None
        self._phrase_cache = SpeechCache(settings.tts_phrase_cache_size)
        self._warm_lock = threading.Lock()
        self._warmed = False
        self._tts_supports_callback: Optional[bool] = None
        self._spotters: dict[tuple[str, ...], Any] = {}

    def _tts_root(self) -> Path:
        return self.settings.resolved_tts_model_dir()

    def _has_fairy_speaker(self) -> bool:
        if self._tts is not None:
            num_speakers = getattr(self._tts, "num_speakers", None)
            if isinstance(num_speakers, int):
                return num_speakers > DISTILLED_FAIRY_SPEAKER_ID
        return self._tts_root().name == DISTILLED_FAIRY_MODEL_DIR

    def voices(self) -> List[dict[str, str]]:
        """Available built-in CPU voices."""
        if self._has_fairy_speaker():
            return [
                {"id": "fairy_cpu", "label": "Fairy · Lite (CPU)"},
                {"id": "kokoro_zh", "label": "Kokoro · Xiaoxiao (CPU)"},
            ]
        return [{"id": "kokoro_zh", "label": "Built-in · Kokoro (CPU)"}]

    def _resolve_speaker_id(self, voice: Optional[str]) -> int:
        has_fairy = self._has_fairy_speaker()
        raw = (voice or "").strip()
        if raw.isdigit():
            return int(raw)
        lowered = raw.lower()
        if lowered in {"kokoro_zh", "kokoro", "xiaoxiao"}:
            return CLASSIC_KOKORO_SPEAKER_ID
        if lowered == "fairy_cpu" or (lowered and "fairy" in lowered):
            return DISTILLED_FAIRY_SPEAKER_ID if has_fairy else self.settings.tts_speaker_id
        if has_fairy and self.settings.tts_speaker_id == CLASSIC_KOKORO_SPEAKER_ID:
            return DISTILLED_FAIRY_SPEAKER_ID
        return self.settings.tts_speaker_id

    def keyword_spotter(self, wake_words: Sequence[str]) -> Any:
        """Build the streaming wake-word spotter for ``wake_words``.

        Only usable spotters are cached: a missing model must stay retryable
        (``VoiceSession`` re-checks every 60 s), and each caller gets its own
        stream wrapper so two sessions never interleave audio in one decoder
        stream while sharing the loaded onnx model.
        """
        words = tuple(str(word) for word in wake_words if str(word).strip())
        if not words or not self.settings.enabled:
            return None
        key = words
        with self._lock:
            cached = self._spotters.get(key)
        if cached is None:
            spotter = create_keyword_spotter(
                model_dir=self.settings.model_path(self.settings.kws_model_dir),
                words=words,
                cache_dir=resolve_runtime_home() / "voice",
                threshold=self.settings.kws_threshold,
                score=self.settings.kws_score,
                num_threads=min(4, max(1, self.settings.num_threads // 4)),
            )
            if not spotter.available:
                logger.info("Wake keyword spotter unavailable: %s", spotter.reason)
                return spotter
            with self._lock:
                cached = self._spotters.setdefault(key, spotter)
        duplicate = getattr(cached, "duplicate", None)
        return duplicate() if callable(duplicate) else cached

    def _required_files(self) -> List[str]:
        s = self.settings
        asr = s.model_path(s.asr_model_dir)
        tts = self._tts_root()
        fallback_tts = s.model_path(s.tts_model_dir)
        tts_tokens = tts / "tokens.txt"
        if not tts_tokens.exists() and (fallback_tts / "tokens.txt").exists():
            tts_tokens = fallback_tts / "tokens.txt"
        return [
            str(s.model_path(s.vad_model)),
            str(asr / "model.int8.onnx"),
            str(asr / "tokens.txt"),
            str(tts / "model.onnx"),
            str(tts / "voices.bin"),
            str(tts_tokens),
        ]

    def status(self) -> EngineStatus:
        if not self.settings.enabled:
            return EngineStatus(False, "Voice mode is disabled by CLAUDE_HUB_VOICE_ENABLED")
        try:
            import numpy  # noqa: F401
            import sherpa_onnx  # noqa: F401
        except ImportError:
            return EngineStatus(
                False,
                "Install the backend voice extra: uv sync --extra voice",
                ["sherpa-onnx"],
            )
        from pathlib import Path

        missing = [path for path in self._required_files() if not Path(path).exists()]
        if missing:
            return EngineStatus(
                False, "Voice models are missing; run scripts/voice-models.sh", missing
            )
        return EngineStatus(True)

    def _sherpa(self) -> Any:
        import sherpa_onnx

        return sherpa_onnx

    def segmenter(self) -> SpeechSegmenter:
        sherpa = self._sherpa()
        s = self.settings
        config = sherpa.VadModelConfig(
            silero_vad=sherpa.SileroVadModelConfig(
                model=str(s.model_path(s.vad_model)),
                threshold=s.vad_threshold,
                min_silence_duration=s.vad_min_silence_seconds,
                min_speech_duration=s.vad_min_speech_seconds,
                max_speech_duration=s.max_utterance_seconds,
                window_size=VAD_WINDOW,
            ),
            sample_rate=SAMPLE_RATE,
            num_threads=1,
            provider="cpu",
        )
        return _SherpaSegmenter(sherpa, config, s.max_utterance_seconds)

    def _load_recognizer(self, language: str) -> Any:
        s = self.settings
        root = s.model_path(s.asr_model_dir)
        return self._sherpa().OfflineRecognizer.from_sense_voice(
            model=str(root / "model.int8.onnx"),
            tokens=str(root / "tokens.txt"),
            num_threads=s.num_threads,
            use_itn=True,
            language=language,
            provider=s.provider,
        )

    def _recognizer(self) -> Any:
        with self._lock:
            if self._asr is None:
                self._asr = self._load_recognizer(self.settings.asr_language)
                logger.info("Voice ASR model loaded")
            return self._asr

    def _fallback_recognizer(self) -> Any:
        with self._lock:
            if self._asr_fallback is None:
                self._asr_fallback = self._load_recognizer(self.settings.asr_fallback_language)
            return self._asr_fallback

    def _build_kokoro_tts(self, root: Path, fallback_root: Path) -> Any:
        sherpa = self._sherpa()
        s = self.settings

        def asset(name: str) -> Path:
            primary = root / name
            return primary if primary.exists() else fallback_root / name

        en_lexicon = asset("lexicon-us-en.txt")
        inflection_lexicon = _ensure_english_inflection_lexicon(
            en_lexicon,
            _TECH_LEXICON_PATH,
            en_lexicon.parent if en_lexicon.exists() else root,
        )
        lexicons = [
            p
            for p in (_TECH_LEXICON_PATH, en_lexicon, inflection_lexicon, asset("lexicon-zh.txt"))
            if p is not None and p.exists()
        ]
        fsts = [asset(name) for name in ("date-zh.fst", "number-zh.fst", "phone-zh.fst")]
        config = sherpa.OfflineTtsConfig(
            model=sherpa.OfflineTtsModelConfig(
                kokoro=sherpa.OfflineTtsKokoroModelConfig(
                    model=str(root / "model.onnx"),
                    voices=str(root / "voices.bin"),
                    tokens=str(asset("tokens.txt")),
                    data_dir=str(asset("espeak-ng-data")),
                    dict_dir=str(asset("dict")),
                    lexicon=",".join(str(p) for p in lexicons),
                ),
                num_threads=s.num_threads,
                provider=s.provider,
            ),
            rule_fsts=",".join(str(p) for p in fsts if p.exists()),
            max_num_sentences=1,
        )
        return sherpa.OfflineTts(config)

    def _synthesizer(self) -> Any:
        with self._lock:
            if self._tts is None:
                root = self._tts_root()
                fallback_root = self.settings.model_path(self.settings.tts_model_dir)
                self._tts = self._build_kokoro_tts(root, fallback_root)
                logger.info("Voice TTS model loaded (%s)", root.name)
            return self._tts

    def _synthesizer_for_sid(self, sid: int) -> Any:
        primary = self._synthesizer()
        if sid != CLASSIC_KOKORO_SPEAKER_ID or primary is not self._tts:
            return primary
        root = self._tts_root()
        classic_root = self.settings.model_path(self.settings.tts_model_dir)
        if (
            root != classic_root
            and (classic_root / "model.onnx").exists()
            and (classic_root / "voices.bin").exists()
        ):
            with self._lock:
                if self._classic_tts is None:
                    self._classic_tts = self._build_kokoro_tts(classic_root, classic_root)
                    logger.info("Classic Kokoro TTS model loaded (%s)", classic_root.name)
                return self._classic_tts
        return primary

    def _effective_speed(self, sid: int, speed: Optional[float]) -> float:
        if speed is not None:
            return float(speed)
        if sid == DISTILLED_FAIRY_SPEAKER_ID and "tts_speed" not in self.settings.model_fields_set:
            # Distilled Fairy is calibrated at 1.00x studio cadence; +10% compresses her pauses.
            return 1.0
        return self.settings.tts_speed

    def warm_up(self) -> None:
        if self._warmed:
            return
        with self._warm_lock:
            if self._warmed:
                return
            self._recognizer()
            if self.settings.asr_fallback_language and self.settings.asr_language == "auto":
                # Loading later would hold the ASR lock and delay a spoken stop.
                self._fallback_recognizer()
            self._synthesizer()
            self._warmed = True

    def _decode(self, recognizer: Any, samples: Any) -> Any:
        stream = recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples)
        recognizer.decode_stream(stream)
        return stream.result

    def transcribe(
        self, samples: Any, *, prefer_cpu: bool = False, overlapping: bool = False
    ) -> str:
        recognizer = self._recognizer()
        with self._asr_lock:
            result = self._decode(recognizer, samples)
            fallback = self.settings.asr_fallback_language
            first_text = str(result.text).strip()
            short_overlap = (
                overlapping
                and len(samples) <= SAMPLE_RATE * 2.5
                and (
                    (
                        not re.search(r"[\u3400-\u9fff]", first_text)
                        and len(re.findall(r"[A-Za-z]+", first_text)) < 2
                    )
                    or bool(
                        re.search(
                            r"[A-Za-z][\u3400-\u9fff]|[\u3400-\u9fff][A-Za-z]",
                            first_text,
                        )
                    )
                )
            )
            if (
                fallback
                and self.settings.asr_language == "auto"
                and (_IMPLAUSIBLE_SCRIPT.search(first_text) or short_overlap)
            ):
                # Short Mandarin phrases are sometimes detected as ja/ko/en and
                # decoded into kana or nonsense; decode once in the fallback and
                # keep it only if it is plausible. The first pass's event label wins.
                retry = self._decode(self._fallback_recognizer(), samples)
                retry_text = str(retry.text).strip()
                if retry_text and not _IMPLAUSIBLE_SCRIPT.search(retry_text):
                    result = SimpleNamespace(event=result.event or retry.event, text=retry_text)
            # SenseVoice exposes audio-event labels separately from its text.
            # Music/coughs/noise must not become user instructions just because
            # the decoder also produced words for them.
            event = str(result.event).strip().strip("<|>")
            text = str(result.text).strip()
            if event in _BACKGROUND_EVENTS:
                # Speech over music is labelled as music. Keep it, but as
                # uncertain input: song lyrics must not become instructions.
                return RecognizedText(text, background=True)
            if event and event not in {"Speech", "Speech_Noise"}:
                return ""
            return text

    @staticmethod
    def _clamp_sid(sid: int, tts: Any) -> int:
        num_speakers = getattr(tts, "num_speakers", None)
        if isinstance(num_speakers, int) and num_speakers > 0 and sid >= num_speakers:
            return min(CLASSIC_KOKORO_SPEAKER_ID, num_speakers - 1)
        return sid

    def _supports_callback(self, tts: Any) -> bool:
        if self._tts_supports_callback is not None and tts is self._tts:
            return self._tts_supports_callback
        try:
            params = inspect.signature(tts.generate).parameters
            supported = "callback" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            # Built-in pybind11 methods may not expose a Python signature; sherpa-onnx supports callback.
            supported = True
        if tts is self._tts:
            self._tts_supports_callback = supported
        return supported

    @staticmethod
    def _declick_f32(samples: Any, sample_rate: int) -> Any:
        import numpy as np

        arr = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
        if arr.size < max(int(sample_rate * 0.04), 32):
            return arr
        fade = min(int(round(sample_rate * 0.004)), arr.size // 4)
        if fade <= 1:
            return arr
        ramp = (
            0.5 * (1.0 - np.cos(np.pi * np.arange(fade, dtype=np.float32) / float(fade)))
        ).astype(np.float32)
        out = arr.copy()
        out[:fade] *= ramp
        out[-fade:] *= ramp[::-1]
        return out

    @classmethod
    def _stitch_subchunks_f32(
        cls, chunks: List[Any], sample_rate: int, *, clause_text: str = ""
    ) -> Any:
        import numpy as np

        if not chunks:
            return np.zeros(0, dtype=np.float32)
        smoothed = [cls._declick_f32(c, sample_rate) for c in chunks if len(c) > 0]
        if not smoothed:
            return np.zeros(0, dtype=np.float32)
        if len(smoothed) == 1:
            return smoothed[0]
        stripped_clause = clause_text.strip()
        has_inner_punct = (
            bool(re.search(r"[,.;:!?，。！？：；、]", stripped_clause[:-1]))
            if len(stripped_clause) > 1
            else True
        )
        parts: List[Any] = [smoothed[0]]
        for nxt in smoothed[1:]:
            prev = parts[-1]
            is_cpp_hard_split = (not has_inner_punct) and (prev.size >= int(sample_rate * 1.0))
            target_gap = int(round(sample_rate * (0.0 if is_cpp_hard_split else 0.145)))
            max_gap = int(round(sample_rate * (0.03 if is_cpp_hard_split else 0.21)))
            prev_active = np.flatnonzero(np.abs(prev) >= 0.006)
            nxt_active = np.flatnonzero(np.abs(nxt) >= 0.006)
            if prev_active.size and nxt_active.size:
                trail = int(prev.size - 1 - prev_active[-1])
                lead = int(nxt_active[0])
                if trail + lead > max_gap:
                    keep_trail = min(
                        trail, int(round(sample_rate * (0.015 if is_cpp_hard_split else 0.11)))
                    )
                    keep_lead = min(
                        lead, int(round(sample_rate * (0.015 if is_cpp_hard_split else 0.05)))
                    )
                    parts[-1] = cls._declick_f32(
                        prev[: int(prev_active[-1]) + 1 + keep_trail], sample_rate
                    )
                    nxt = cls._declick_f32(
                        nxt[max(0, int(nxt_active[0]) - keep_lead) :], sample_rate
                    )
                    trail = keep_trail
                    lead = keep_lead
                pad = max(0, target_gap - (trail + lead))
            else:
                pad = 0
            if pad > 0:
                parts.append(np.zeros(pad, dtype=np.float32))
            parts.append(nxt)
        return np.concatenate(parts)

    def synthesize(
        self,
        text: str,
        *,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        prefer_cpu: bool = False,
    ) -> Speech:
        norm_text = normalize_cpu_tts_text(text)
        sid = self._resolve_speaker_id(voice)
        effective_speed = self._effective_speed(sid, speed)
        key = (sid, round(effective_speed, 2), norm_text)
        cacheable = len(norm_text) <= 64
        if cacheable:
            cached = self._phrase_cache.get(key)
            if cached is not None:
                return cached
        tts = self._synthesizer_for_sid(sid)
        with self._tts_lock:
            # Coalesce simultaneous misses after the fast, lock-free inference path.
            if cacheable:
                cached = self._phrase_cache.get(key)
                if cached is not None:
                    return cached
            actual_sid = self._clamp_sid(sid, tts)
            audio = tts.generate(norm_text, sid=actual_sid, speed=effective_speed)
            sr = int(audio.sample_rate)
            samples = self._declick_f32(audio.samples, sr)
            speech = Speech((samples * 32767).astype("<i2").tobytes(), sr)
            return self._phrase_cache.put(key, speech) if cacheable else speech

    @staticmethod
    def _with_sentence_breath(speech: Speech, clause: str, has_next: bool) -> Speech:
        if not speech.pcm or not clause:
            return speech
        stripped = clause.rstrip()
        if not stripped:
            return speech
        last_ch = stripped[-1]
        sr = speech.sample_rate
        total_samples = len(speech.pcm) // 2
        if total_samples < max(int(sr * 0.04), 32):
            if not has_next or last_ch not in _SENTENCE_END_CHARS:
                return speech
            pad_samples = int(round(sr * 0.24))
            return Speech(speech.pcm + (b"\x00\x00" * pad_samples), sr)

        import numpy as np

        pcm_i16 = np.frombuffer(speech.pcm, dtype="<i2")
        active = np.flatnonzero(np.abs(pcm_i16.astype(np.int32)) >= 196)
        if not active.size:
            return speech
        lead_quiet = int(active[0])
        trail_quiet = int(total_samples - 1 - active[-1])

        min_lead = int(round(sr * 0.018))
        max_lead = int(round(sr * 0.036))

        is_real_short_final = (
            not has_next
            and 5 <= len(stripped) <= 13
            and ("，" in stripped or "," in stripped)
            and total_samples < int(sr * 2.25)
        )
        if is_real_short_final:
            target_trail = int(round(sr * 0.05))
        elif last_ch in _SENTENCE_END_CHARS or last_ch == ".":
            target_trail = int(round(sr * 0.24))
        elif last_ch in _COLON_PAUSE_CHARS:
            target_trail = int(round(sr * 0.165))
        elif last_ch in _COMMA_PAUSE_CHARS:
            target_trail = int(round(sr * 0.15))
        elif last_ch in _DUNHAO_PAUSE_CHARS:
            target_trail = int(round(sr * 0.135))
        elif has_next:
            target_trail = int(round(sr * 0.135))
        else:
            target_trail = 0

        # Trim excessive model-generated leading/trailing silence so boundary pauses stay <= 280ms (never >380ms dead pause)
        trim_start = max(0, lead_quiet - max_lead) if lead_quiet > max_lead else 0
        max_trail = (
            int(round(sr * 0.055))
            if is_real_short_final
            else max(target_trail, int(round(sr * 0.08)))
        )
        trim_end = (
            min(total_samples, int(active[-1]) + 1 + max_trail)
            if trail_quiet > max_trail + int(round(sr * 0.015))
            else total_samples
        )
        if trim_start > 0 or trim_end < total_samples:
            pcm_i16 = pcm_i16[trim_start:trim_end]
            lead_quiet -= trim_start
            trail_quiet = int(pcm_i16.size - 1 - (int(active[-1]) - trim_start))

        lead_pad = max(0, min_lead - lead_quiet)
        trail_pad = max(0, target_trail - trail_quiet)
        if lead_pad == 0 and trail_pad == 0 and trim_start == 0 and trim_end == total_samples:
            return speech
        return Speech(
            (b"\x00\x00" * lead_pad) + pcm_i16.tobytes() + (b"\x00\x00" * trail_pad),
            sr,
        )

    def synthesize_stream(
        self,
        text: str,
        *,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        prefer_cpu: bool = False,
        should_abort: Optional[Callable[[], bool]] = None,
    ) -> Iterator[Speech]:
        import numpy as np

        clauses = split_cpu_tts_clauses(text)
        if not clauses:
            return
        sid = self._resolve_speaker_id(voice)
        effective_speed = self._effective_speed(sid, speed)
        last_idx = len(clauses) - 1
        for idx, clause in enumerate(clauses):
            has_next = idx < last_idx
            if should_abort is not None and should_abort():
                return
            norm_clause = normalize_cpu_tts_text(clause)
            key = (sid, round(effective_speed, 2), norm_clause)
            cacheable = len(norm_clause) <= 64
            if cacheable:
                cached = self._phrase_cache.get(key)
                if cached is not None:
                    yield self._with_sentence_breath(cached, clause, has_next)
                    continue
            tts = self._synthesizer_for_sid(sid)
            aborted = False
            sub_arrays: List[Any] = []
            sample_rate = 24000
            with self._tts_lock:
                if should_abort is not None and should_abort():
                    return
                if cacheable:
                    cached = self._phrase_cache.get(key)
                    if cached is not None:
                        yield self._with_sentence_breath(cached, clause, has_next)
                        continue
                actual_sid = self._clamp_sid(sid, tts)
                synth_clause = _balance_long_unpunctuated_for_cpp(norm_clause)
                if should_abort is not None and self._supports_callback(tts):

                    def _on_chunk(samples_chunk: Any, _progress: float = 0.0) -> int:
                        nonlocal aborted
                        if should_abort():
                            aborted = True
                            # sherpa-onnx C++ contract: 1 continues generation, 0 aborts immediately.
                            return 0
                        arr = np.asarray(samples_chunk, dtype=np.float32)
                        if arr.size:
                            sub_arrays.append(arr.copy())
                        return 1

                    audio = tts.generate(
                        synth_clause,
                        sid=actual_sid,
                        speed=effective_speed,
                        callback=_on_chunk,
                    )
                    sample_rate = int(getattr(audio, "sample_rate", 24000) or 24000)
                    if not sub_arrays and not aborted:
                        arr = np.asarray(audio.samples, dtype=np.float32)
                        if arr.size:
                            sub_arrays.append(arr)
                else:
                    audio = tts.generate(synth_clause, sid=actual_sid, speed=effective_speed)
                    sample_rate = int(audio.sample_rate)
                    arr = np.asarray(audio.samples, dtype=np.float32)
                    if arr.size:
                        sub_arrays.append(arr)
                if aborted or (should_abort is not None and should_abort()):
                    return
                merged = self._stitch_subchunks_f32(sub_arrays, sample_rate, clause_text=clause)
                pcm = (merged * 32767).astype("<i2").tobytes() if merged.size else b""
                speech = Speech(pcm, sample_rate)
                if cacheable and pcm:
                    self._phrase_cache.put(key, speech)
            if speech.pcm:
                yield self._with_sentence_breath(speech, clause, has_next)
