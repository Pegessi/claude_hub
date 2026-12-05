# CPU Mixed-Language Prosody Continuity & Kokoro-Fairy v4 Distillation (2026-12-05)

## Symptoms and root causes

Real Companion/Direct voice playback on mixed Chinese-English engineering replies
exhibited choppy clause transitions, dropped English inflections, and unnatural
pitch/timbre shifts on trailing clauses and questions:

1. **Tokenizer fragmentation and OOV drops (`sherpa-onnx 1.13.8`)**:
   - `1.13.8` split mixed Mandarin-English strings by script and routed English
     fragments individually through `espeak-ng`, resetting F0 and inserting hard
     pauses around every inline English term.
   - Upgrading to `sherpa-onnx 2.0.3` enabled unified `lexicon-us-en.txt` +
     `lexicon-zh.txt` tokenization, but `TokenizeFromLexiconStr` silently skips
     English words absent from the lexicon (e.g. plural/past/gerund inflections
     and developer acronyms), and ordering `lexicon-us-en.txt` ahead of custom
     technical entries shadowed acronyms like `ui` or `ms`.
2. **Clause splitting & C++ 20-unit hard truncation**:
   - `SentenceSplitter` treated `、` (enumeration comma) as a sentence break,
     severing parallel lists mid-breath.
   - `sherpa-onnx` C++ `kokoro-impl.h` silently splits unpunctuated spans
     exceeding 20 tokens into separate `model.Run()` invocations, cutting across
     two-character Mandarin words on long clauses.
   - `^[A-Z]{2}[a-z]` identifiers (`XPath`, `UIKit`, `DBus`) could recurse
     indefinitely when CamelCase splitting matched without advancing.
3. **Distilled `kokoro-fairy-v1_0` short-slot style drift & terminal F0 plunge**:
   - In `v3` `voices.bin[54]`, unconstrained length-conditioned style slots at
     `L < 50` inflated the prosody sub-vector norm (`2.03 -> 3.56`, max adjacent
     slot delta `0.8912`), causing audible timbre/pitch shifts whenever a multi-sentence
     reply ended with a short or medium clause, alongside terminal F0 plunges on
     interrogatives and vocatives.

## Changes

- **Engine & Companion prosody (`backend/claude_hub/services/voice/{engine,companion,lexicon-tech-en.txt}`)**:
  - Upgraded `sherpa-onnx` / `sherpa-onnx-core` to `2.0.3`, added
    `lexicon-tech-en.txt` (ordered before `lexicon-us-en.txt` and strictly
    validated against Misaki `tokens.txt`), and generated a SHA-256-cached
    runtime inflection lexicon (`-s`/`-es`/`-ies`, `-d`/`-ed`/`-ied`, `-ing`).
  - Removed `、` from `SentenceSplitter` primary sentence breaks, balanced
    `>20`-unit unpunctuated clauses at Mandarin conjunction/preposition
    boundaries, normalized `IPv4`/`IPv6`, `d+/d+` ratios, and `重` (`chóng`)
    technical compounds (`重构`/`重试`/`重连`), and fixed `_CAMEL_BOUNDARY_1` with
    a fixed-point guard.
  - Replaced abrupt inter-clause boundary transitions with 10 ms cosine
    micro-fades, capped internal/trailing silences (`< 380 ms`), and natural
    punctuated breath pauses (`45-130 ms`), plus a 20 s WebSocket `ping`/`pong`
    keepalive in `useVoiceSession.ts` / `api/voice.py`.
- **External CPU model packaging (`scripts/voice-models.sh`, `docs/VOICE_MODE.md`)**:
  - Updated `scripts/voice-models.sh` so `CLAUDE_HUB_FAIRY_CPU_MODEL_SRC`
    accepts a directory, local archive, or `https://` release archive URL and
    atomically installs or upgrades `kokoro-fairy-v1_0/{model.onnx,voices.bin}`
    after SHA-256 verification.
  - Re-distilled `Kokoro-Fairy v4` (`soup_2200_2000`, standard 4,343-node Kokoro
    ONNX graph + smoothed `voices.bin` with max adjacent slot delta `0.0060`
    and min cross-slot cosine `0.9903`).

## Measured evaluation (`v3` -> `v4`, GPU reference comparison)

| Suite / Metric | `v3` | `v4` | Delta |
| --- | --- | --- | --- |
| 36-case dev benchmark composite score | `88.07 / 100` | **`91.49 / 100`** | **`+3.42`** |
| 20-case sealed holdout composite score | `87.99 / 100` | **`91.94 / 100`** | **`+3.95`** |
| 3D-Speaker studio centroid cosine | `0.9075` | **`0.9313`** | **`+0.0238`** |
| Per-utterance / tail ECAPA cosine vs GPU reference | `0.9891 / 0.9855` | **`0.9903 / 0.9871`** | **`+0.0012 / +0.0016`** |
| Dynamic F0 DTW correlation / MCD | `0.7627` / `7.72 dB` | **`0.7860` / `7.25 dB`** | **`+0.0233` / `-0.47 dB`** |
| Terminal F0 plunges / `>380 ms` dead pauses (36 cases) | `8` / `3` | **`0` / `0`** | **Eliminated** |
