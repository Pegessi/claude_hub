"""Tests for the streaming wake-word keyword spotter (``services/voice/kws.py``).

The real sherpa-onnx KWS model lives outside Git, so these tests pin the parts
that do not need it: keyword encoding from the ``en.phone`` lexicon, the
graceful "model missing" fallback, and the label -> wake-word mapping plus
stream reset that prevents double triggers.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from claude_hub.services.voice import engine as voice_engine
from claude_hub.services.voice import kws
from claude_hub.services.voice.config import VoiceSettings
from claude_hub.services.voice.engine import SherpaSpeechEngine

PHONE_LEXICON = """TED T EH1 D
HEY HH EY1
FAIRY F EH1 R IY0
BOGUS B OW1 G AH0 S
"""


def _model_dir(tmp_path: Path) -> Path:
    model = tmp_path / "kws-model"
    model.mkdir()
    (model / kws.KWS_PHONE_LEXICON).write_text(PHONE_LEXICON, encoding="utf-8")
    return model


def test_keyword_tokens_use_the_en_phone_lexicon(tmp_path):
    model = _model_dir(tmp_path)
    table = kws._load_phone_lexicon(model / kws.KWS_PHONE_LEXICON)
    assert kws.keyword_tokens("Ted", table) == ["T", "EH1", "D"]
    assert kws.keyword_tokens("hey TED", table) == ["HH", "EY1", "T", "EH1", "D"]
    assert kws.keyword_tokens("unknownword", table) is None
    assert kws.keyword_tokens("", table) is None


def test_build_keywords_file_writes_sherpa_lines(tmp_path):
    model = _model_dir(tmp_path)
    destination = tmp_path / "keywords.txt"
    encoded = kws.build_keywords_file(["Ted", "Hey Ted", "Fairy", "nope"], model, destination)
    assert encoded == [("TED", "Ted"), ("HEY_TED", "Hey Ted"), ("FAIRY", "Fairy")]
    assert destination.read_text(encoding="utf-8").splitlines() == [
        "T EH1 D @TED",
        "HH EY1 T EH1 D @HEY_TED",
        "F EH1 R IY0 @FAIRY",
    ]


def test_keywords_cache_path_is_stable_per_word_set(tmp_path):
    first = kws.keywords_cache_path(tmp_path, ["Ted", "Fairy"])
    assert first == kws.keywords_cache_path(tmp_path, ["Ted", "Fairy"])
    assert first != kws.keywords_cache_path(tmp_path, ["Fairy", "Ted"])


def test_create_spotter_reports_missing_model_instead_of_raising(tmp_path):
    spotter = kws.create_spotter(model_dir=tmp_path / "absent", words=["Ted"], cache_dir=tmp_path)
    assert spotter.available is False
    assert "missing" in spotter.reason
    assert spotter.accept(np.zeros(160, dtype=np.float32)) == []


def test_create_spotter_reports_unencodable_words(tmp_path):
    model = _model_dir(tmp_path)
    spotter = kws.create_spotter(
        model_dir=model, words=["definitely-not-a-word"], cache_dir=tmp_path
    )
    assert spotter.available is False
    assert "encode" in spotter.reason


class _StubStream:
    def __init__(self):
        self.frames = 0

    def accept_waveform(self, sample_rate, samples):
        self.frames += 1


class _StubSpotter:
    """Minimal stand-in for ``sherpa_onnx.KeywordSpotter`` returning scripted labels."""

    def __init__(self, labels):
        self._labels = list(labels)
        self.resets = 0
        self.frames = 0

    def create_stream(self):
        return _StubStream()

    def is_ready(self, stream):
        return bool(self._labels)

    def decode_stream(self, stream):
        return None

    def get_result(self, stream):
        return self._labels.pop(0) if self._labels else ""

    def reset_stream(self, stream):
        self.resets += 1


def test_spotter_maps_labels_back_to_configured_wake_words():
    stub = _StubSpotter(["HEY_TED", "FAIRY"])
    spotter = kws.WakeKeywordSpotter(stub, [("HEY_TED", "Hey Ted"), ("FAIRY", "Fairy")])
    assert spotter.available is True
    samples = np.zeros(320, dtype=np.float32)
    # Every decoded label is returned once and its decoder state is reset, so the
    # same keyword cannot fire twice from one utterance.
    assert spotter.accept(samples) == ["Hey Ted", "Fairy"]
    assert stub.resets == 2
    assert spotter.accept(samples) == []
    # Unknown labels still surface a readable wake word instead of crashing.
    stub._labels = ["MYSTERY_WORD"]
    assert spotter.accept(samples) == ["Mystery Word"]


def test_duplicate_shares_the_model_but_keeps_its_own_stream():
    stub = _StubSpotter(["TED"])
    spotter = kws.WakeKeywordSpotter(stub, [("TED", "Ted")])
    clone = spotter.duplicate()
    assert clone is not spotter
    assert clone.available is True
    assert clone.keywords == ("Ted",)
    assert clone._stream is None
    assert spotter.accept(np.zeros(320, dtype=np.float32)) == ["Ted"]
    assert spotter._stream is not None
    assert clone._stream is None
    stub._labels = ["TED"]
    assert clone.accept(np.zeros(320, dtype=np.float32)) == ["Ted"]
    assert clone._stream is not spotter._stream


def test_mixed_script_wake_words_encode_every_run(tmp_path):
    pytest.importorskip("pypinyin")
    table = kws._load_phone_lexicon(_model_dir(tmp_path) / kws.KWS_PHONE_LEXICON)
    tokens = kws.keyword_tokens("你好 Ted", table)
    assert tokens is not None
    assert tokens[-3:] == ["T", "EH1", "D"]  # Chinese run + English phones
    assert tokens[:-3] == kws._pinyin_tokens("你好")
    # A Latin word missing from the lexicon still fails closed.
    assert kws.keyword_tokens("你好 nope", table) is None


def test_spotter_reset_drops_decoder_state():
    stub = _StubSpotter([])
    spotter = kws.WakeKeywordSpotter(stub, [("TED", "Ted")])
    spotter.accept(np.zeros(320, dtype=np.float32))
    spotter.reset()
    assert stub.resets == 1


def test_engine_keyword_spotter_requires_enabled_settings_and_words(tmp_path):
    settings = VoiceSettings(_env_file=None, enabled=False, models_dir=tmp_path)
    engine = SherpaSpeechEngine(settings)
    assert engine.keyword_spotter(["Ted"]) is None
    enabled = VoiceSettings(_env_file=None, enabled=True, models_dir=tmp_path)
    engine = SherpaSpeechEngine(enabled)
    assert engine.keyword_spotter([]) is None
    assert engine.keyword_spotter(["Ted"]).available is False


def test_engine_keyword_spotter_caches_the_model_but_not_the_stream(tmp_path, monkeypatch):
    settings = VoiceSettings(_env_file=None, enabled=True, models_dir=tmp_path)
    engine = SherpaSpeechEngine(settings)
    created = []

    def fake_create(**kwargs):
        created.append(kwargs["words"])
        return kws.WakeKeywordSpotter(_StubSpotter([]), [("TED", "Ted")])

    monkeypatch.setattr(voice_engine, "create_keyword_spotter", fake_create)
    first = engine.keyword_spotter(["Ted"])
    second = engine.keyword_spotter(["Ted"])
    third = engine.keyword_spotter(["Ted", "Fairy"])
    # One loaded model per word set, but every caller gets its own decoder stream:
    # two voice sessions must never interleave audio in a shared stream.
    assert first is not second
    assert first._spotter is second._spotter
    assert third._spotter is not first._spotter
    assert created == [("Ted",), ("Ted", "Fairy")]


def test_engine_does_not_cache_a_missing_spotter(tmp_path, monkeypatch):
    settings = VoiceSettings(_env_file=None, enabled=True, models_dir=tmp_path)
    engine = SherpaSpeechEngine(settings)
    attempts = []

    def fake_create(**kwargs):
        attempts.append(kwargs["words"])
        return kws.WakeKeywordSpotter(None, [], reason="KWS model missing: tokens.txt")

    monkeypatch.setattr(voice_engine, "create_keyword_spotter", fake_create)
    assert engine.keyword_spotter(["Ted"]).available is False
    # The session retries every 60 s; a permanently cached failure would defeat it.
    assert engine.keyword_spotter(["Ted"]).available is False
    assert attempts == [("Ted",), ("Ted",)]


def test_mandarin_wake_word_encoding_needs_pypinyin(tmp_path):
    pytest.importorskip("pypinyin")
    model = _model_dir(tmp_path)
    destination = tmp_path / "keywords.txt"
    encoded = kws.build_keywords_file(["泰德"], model, destination)
    assert encoded == [("泰德", "泰德")]
    line = destination.read_text(encoding="utf-8").strip()
    assert line.startswith("t ") and line.endswith("@泰德")
