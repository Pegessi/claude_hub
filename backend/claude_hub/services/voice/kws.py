"""Streaming keyword spotting for wake-word standby detection.

The text path (Silero VAD -> SenseVoice -> :func:`match_wake_utterance`) cannot
recognize an *isolated* short wake word: a half-second "Hey Ted" is decoded by
the sentence-level SenseVoice model into filler or unrelated text, so prefix
matching never fires. A dedicated streaming keyword-spotting (KWS) model is
trained exactly for that job, runs on the same CPU budget (3M parameters, int8)
and reports a probability per keyword instead of a decoded sentence.

This module keeps the KWS optional: when the model files are missing the
session falls back to the ASR text path, and :attr:`WakeKeywordSpotter.available`
stays ``False``.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from pathlib import Path
from typing import Any, List, Optional, Sequence

logger = logging.getLogger(__name__)

DEFAULT_KWS_MODEL_DIR = "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20"
KWS_ENCODER = "encoder-epoch-13-avg-2-chunk-16-left-64.int8.onnx"
KWS_DECODER = "decoder-epoch-13-avg-2-chunk-16-left-64.onnx"
KWS_JOINER = "joiner-epoch-13-avg-2-chunk-16-left-64.int8.onnx"
KWS_TOKENS = "tokens.txt"
KWS_PHONE_LEXICON = "en.phone"

# Posterior threshold and per-token boost. Measured on Kokoro TTS wake words plus
# ambient sentences and the model's bundled real-human clips: score 1.5 started
# firing "Ted" inside unrelated words ("determined"), score 1.0 did not, at the
# same recall. See docs/VOICE_MODE.md for the table.
DEFAULT_KWS_THRESHOLD = 0.2
DEFAULT_KWS_SCORE = 1.0
DEFAULT_KWS_TRAILING_BLANKS = 1
DEFAULT_KWS_MAX_ACTIVE_PATHS = 4

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"^[A-Za-z0-9'’.-]+$")
_LABEL_SEPARATOR_RE = re.compile(r"[_\s]+")
_SEPARATOR_CHARS = " \t,，、.。!！?？:：;；~～—-\"'“”‘’()（）"


def _load_phone_lexicon(path: Path) -> dict[str, tuple[str, ...]]:
    table: dict[str, tuple[str, ...]] = {}
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                parts = line.strip().split()
                if len(parts) >= 2:
                    table[parts[0].upper()] = tuple(parts[1:])
    except OSError:
        return {}
    return table


def _pinyin_tokens(word: str) -> Optional[List[str]]:
    """Split Mandarin text into sherpa ``ppinyin`` (initial + toned final) tokens."""
    try:
        from pypinyin import pinyin
        from pypinyin.contrib.tone_convert import to_finals_tone, to_initials
    except ImportError:
        return None
    tokens: List[str] = []
    for syllable in pinyin(word):
        syllable_text = syllable[0]
        initial = to_initials(syllable_text, strict=False)
        final = to_finals_tone(syllable_text, strict=False)
        if initial:
            tokens.append(initial)
        if final:
            tokens.append(final)
        elif not initial:
            tokens.append(syllable_text)
    return tokens or None


def keyword_tokens(word: str, phone_table: dict[str, tuple[str, ...]]) -> Optional[List[str]]:
    """Convert one wake word into sherpa ``phone+ppinyin`` keyword tokens.

    Mixed-script phrases ("你好 Ted", "Hi 泰德") are encoded run by run: Chinese
    runs become ``ppinyin`` tokens and Latin runs become ``en.phone`` tokens, the
    same mixture the model's bundled ``test_wavs/keywords.txt`` uses (its zh
    entries are ``w én s ēn ...`` and its en entries are ``L AY1 T AH1 P``).
    """
    cleaned = " ".join(str(word).split())
    if not cleaned:
        return None
    tokens: List[str] = []
    for chunk in re.findall(r"[\u4e00-\u9fff]+|[^\u4e00-\u9fff\s]+", cleaned):
        if _CJK_RE.search(chunk):
            pinyin = _pinyin_tokens(chunk)
            if not pinyin:
                return None
            tokens.extend(pinyin)
            continue
        part = chunk.strip(_SEPARATOR_CHARS)
        if not part:
            continue
        if not _LATIN_WORD_RE.match(part):
            return None
        phones = phone_table.get(part.upper())
        if not phones:
            return None
        tokens.extend(phones)
    return tokens or None


def keyword_label(word: str) -> str:
    return _LABEL_SEPARATOR_RE.sub("_", str(word).strip().upper())


def build_keywords_file(
    words: Sequence[str], model_dir: Path, destination: Path
) -> List[tuple[str, str]]:
    """Write the sherpa keywords file; return ``(label, wake word)`` pairs kept."""
    phone_table = _load_phone_lexicon(model_dir / KWS_PHONE_LEXICON)
    lines: List[str] = []
    encoded: List[tuple[str, str]] = []
    for word in words:
        tokens = keyword_tokens(word, phone_table)
        if not tokens:
            logger.debug("Wake word %r cannot be encoded as KWS phones", word)
            continue
        label = keyword_label(word)
        lines.append(f"{' '.join(tokens)} @{label}")
        encoded.append((label, str(word)))
    if lines:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return encoded


def keywords_cache_path(cache_dir: Path, words: Sequence[str]) -> Path:
    digest = hashlib.sha1("\n".join(words).encode("utf-8")).hexdigest()[:16]
    return cache_dir / f"keywords-{digest}.txt"


class WakeKeywordSpotter:
    """Thin wrapper around ``sherpa_onnx.KeywordSpotter`` with graceful absence."""

    def __init__(
        self,
        spotter: Any,
        encoded: Sequence[tuple[str, str]],
        *,
        reason: str = "",
    ) -> None:
        self._spotter = spotter
        self._by_label = {label: word for label, word in encoded}
        self._reason = reason
        self._stream: Any = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return self._spotter is not None and bool(self._by_label)

    @property
    def reason(self) -> str:
        return self._reason

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(self._by_label)

    @property
    def keywords(self) -> tuple[str, ...]:
        return tuple(self._by_label.values())

    def _keyword_text(self, raw: str) -> str:
        wanted = _LABEL_SEPARATOR_RE.sub("_", raw.strip().upper())
        word = self._by_label.get(wanted)
        if word is not None:
            return word
        return wanted.replace("_", " ").title()

    def accept(self, samples: Any) -> List[str]:
        """Feed float32 16 kHz samples; return newly detected wake words."""
        if not self.available:
            return []
        with self._lock:
            if self._stream is None:
                self._stream = self._spotter.create_stream()
            stream = self._stream
            stream.accept_waveform(16000, samples)
            hits: List[str] = []
            while self._spotter.is_ready(stream):
                self._spotter.decode_stream(stream)
                raw = self._spotter.get_result(stream)
                if not raw:
                    continue
                hits.append(self._keyword_text(str(raw)))
                self._spotter.reset_stream(stream)
            return hits

    def reset(self) -> None:
        """Drop decoder state (state change, policy update or muted capture)."""
        with self._lock:
            if self._stream is None or not self.available:
                return
            try:
                self._spotter.reset_stream(self._stream)
            except Exception:  # pragma: no cover - sherpa guard
                self._stream = None

    def duplicate(self) -> "WakeKeywordSpotter":
        """Per-caller wrapper: the onnx model is shared, the decoder stream is not.

        ``sherpa_onnx.KeywordSpotter`` supports many streams, so two voice
        sessions with the same wake words keep one loaded model but must never
        interleave their audio in a single stream.
        """
        clone = WakeKeywordSpotter(self._spotter, (), reason=self._reason)
        clone._by_label = dict(self._by_label)
        return clone


class _MissingSpotter(WakeKeywordSpotter):
    def __init__(self, reason: str) -> None:
        super().__init__(None, (), reason=reason)


def create_spotter(
    *,
    model_dir: Path,
    words: Sequence[str],
    cache_dir: Path,
    threshold: float = DEFAULT_KWS_THRESHOLD,
    score: float = DEFAULT_KWS_SCORE,
    trailing_blanks: int = DEFAULT_KWS_TRAILING_BLANKS,
    max_active_paths: int = DEFAULT_KWS_MAX_ACTIVE_PATHS,
    num_threads: int = 2,
) -> WakeKeywordSpotter:
    """Build a spotter, or a disabled placeholder when the model is unavailable."""
    if not words:
        return _MissingSpotter("no wake words configured")
    model_dir = Path(model_dir)
    required = [
        model_dir / KWS_TOKENS,
        model_dir / KWS_ENCODER,
        model_dir / KWS_DECODER,
        model_dir / KWS_JOINER,
        model_dir / KWS_PHONE_LEXICON,
    ]
    missing = [path.name for path in required if not path.is_file()]
    if missing:
        return _MissingSpotter(f"KWS model missing: {', '.join(missing)}")
    try:
        import sherpa_onnx
    except ImportError:
        return _MissingSpotter("sherpa-onnx is not installed")
    destination = keywords_cache_path(cache_dir, words)
    encoded = build_keywords_file(words, model_dir, destination)
    if not encoded:
        return _MissingSpotter("no wake word can be encoded for KWS")
    try:
        spotter = sherpa_onnx.KeywordSpotter(
            tokens=str(model_dir / KWS_TOKENS),
            encoder=str(model_dir / KWS_ENCODER),
            decoder=str(model_dir / KWS_DECODER),
            joiner=str(model_dir / KWS_JOINER),
            keywords_file=str(destination),
            num_threads=max(1, int(num_threads)),
            max_active_paths=max(1, int(max_active_paths)),
            keywords_score=float(score),
            keywords_threshold=float(threshold),
            num_trailing_blanks=max(0, int(trailing_blanks)),
            provider="cpu",
        )
    except Exception as exc:  # pragma: no cover - onnx/sherpa load failure
        logger.warning("Wake keyword spotter unavailable: %s", exc)
        return _MissingSpotter(f"KWS load failed: {type(exc).__name__}")
    logger.info("Wake keyword spotter ready (%s)", ", ".join(word for _, word in encoded))
    return WakeKeywordSpotter(spotter, encoded)
