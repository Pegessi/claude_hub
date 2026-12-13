# Wake words that never wake: root causes, keyword spotting, and Standby diagnostics

Date: 2026-12-13
Task: `e0ec4354-06c9-4459-a8af-a5141160ee59`
Base: `main@54370e91d`
Branch: `feat/claude-hub-wake-word-e0ec4354`

## Problem

Users report that the optional **Wake word (Standby / Follow-up)** mode never
wakes: saying `Ted`, `Hey Ted` or `Fairy` into a live microphone leaves the
panel in Standby forever, with no feedback about whether the microphone, the
ASR or the matcher was at fault.

The audit ran the real pipeline (Silero VAD -> SenseVoice `zh-en-ja-ko-yue` ->
`match_wake_utterance`) in an isolated runtime (`/tmp/wake-lab`, never touching
`~/.claude_hub/voice/preferences.json`) and found six independent causes.

## Root causes

1. **The wake gate was never consulted for isolated wake words.**
   `services/voice/session.py` called `_evaluate_wake_gate(...)` only when
   `decide_utterance(...)` returned an actionable intent, but an isolated
   `"Ted"`/`"Fairy"` is classified `ignore`/`single_filler_noise`. The wake
   branch was skipped before it could match anything. Standby now always
   consults the gate, even for `ignore` utterances.
2. **Silero VAD never segmented a short wake word.** The segmenter passed a
   hardcoded `min_speech_duration=0.25`, but real isolated wake words measure
   `0.28-0.44 s` (`Ted`) and `0.47-0.73 s` (`Hey Ted`/`Fairy`), and the
   `0.25 s` floor plus the silence tail dropped them. `vad_min_speech_seconds`
   is now a setting (default `0.12`).
3. **SenseVoice cannot transcribe an isolated wake word.** Across TTS fixtures
   the text path recalled `2/15` wake utterances. `"Ted"` became `哎。`/`对。`/
   `T.`, `"Hey Ted"` became `Her。`/`He it.`/`Hate Ed.`/`黑蛋。`, `"Fairy"`
   became `Then。`/`Very.`/`There.`. Text matching alone can never be the
   primary standby detector.
4. **Standby dropped speech silently.** Unmatched utterances were discarded with
   no websocket frame and no log; the frontend also suppressed
   `wake_word_standby`. Users could not tell "mic dead" from "wake word missed".
5. **The UI toggle did not start the microphone.** `onWakeEnabledChange` only
   pushed the policy; with the mic already off, Standby had no audio stream and
   nothing could ever wake.
6. **`teddy` was a direct alias of `ted`.** `"Teddy bear is on the sofa."`
   therefore woke the session reliably. It is now only accepted with a greeting
   prefix.

## Decision: streaming keyword spotting as the primary detector

The architecture choice (improve text/pinyin tolerance vs. a native
`sherpa-onnx` keyword spotter vs. both) was ruled on by a primary-tier
consultation: use the bilingual `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`
Zipformer keyword spotter as the *primary* Standby detector and keep
VAD + SenseVoice text matching for embedded commands (`"Hey Ted, <command>"`).

Measured with the production module on 24 TTS positives and 22 negatives
(English and Mandarin, plus the model's bundled real-human `test_wavs`):

| threshold / score | recall | false positives |
| --- | --- | --- |
| `0.20 / 1.0` (shipped) | 11/24 (`Ted` 0, `Hey Ted` 4, `Fairy` 7) | 1/22 |
| `0.20 / 1.5` | 13/24 | 3/22 (`"Determined to finish it today."`, `en_1.wav`) |
| `0.25 / 1.0` | 9/24 | 1/22 |

`score=1.5` buys one extra `Ted` and one extra `Hey Ted` but starts waking on
English words that share the phone sequence, so `0.20 / 1.0` shipped. The single
`0.20 / 1.0` false positive is `"Hey, Ted said hello to her."`, a sentence that
really contains the wake word.

The same model detects `6/8` bundled real-human wavs on their expected keywords
(`LIGHT UP`, `LOVELY CHILD`, 文森特卡索/法国, 蒋友伯/女儿, 周望军/落实,
朱丽楠/见面会) and `10/10` real keyword instances in its own `test_wavs`,
which is why the TTS recall number understates real-microphone behaviour: TTS
fixtures are out of distribution.

## Implementation

- `backend/claude_hub/services/voice/kws.py` (new): `WakeKeywordSpotter`
  (`accept(samples) -> [wake word]`, drains `is_ready` per frame and resets the
  decoder stream after every hit so one utterance wakes once),
  `create_spotter(...)` with a graceful `_MissingSpotter` when the model or an
  encoding is missing, `build_keywords_file(...)` that encodes English through
  the model's `en.phone` CMU lexicon and Mandarin through `pypinyin`
  (initials + tone finals), and a stable `keywords-<sha1>.txt` cache path.
- `engine.py`: `SpeechEngine.keyword_spotter(wake_words)` caches spotters per
  word set and returns `None` when voice is disabled or no words are configured;
  the segmenter now uses `settings.vad_min_speech_seconds`.
- `session.py` / the wake mixin: standby builds the spotter lazily (60 s retry
  throttle, one warning), feeds every frame to it on a worker thread, turns a
  hit into `_wake_keyword_pending`, enters `awake` with `reason="keyword"`
  *before* ASR, and drops the wake-only utterance that follows. `set_muted(True)`
  clears the pending keyword. `_wake_gate_needed(...)` keeps the new "even
  filler noise reaches the gate" rule bounded: filler utterances are matched only
  in standby and only when they are short (`<= 1.2 s` or unknown duration), so
  long ambient speech is not re-admitted to the fuzzy matcher.
- `wake.py`: `notify_wake_heard(...)` (throttled `wake_heard` frames + INFO
  logs), `looks_like_wake_only_transcript(...)`, the `wake_word_unconfirmed`
  guard for short text-only matches while the spotter is loaded, and the
  `teddy` alias narrowing.
- Frontend: `wake_heard` in `voiceProtocol.ts`, `wakeHeard` in
  `useVoiceSession.ts` (4 s auto-clear), the `Heard "…"` notice and the
  microphone auto-start in `ChatVoicePanel.vue`, and the standby hint now
  suggests the longest configured wake word.
- `services/voice/service.py`: `HybridSpeechEngine.keyword_spotter(...)` delegates
  to the CPU engine, because keyword spotting stays local while ASR/TTS may be
  served by the GPU voice service.
- `scripts/voice-models.sh` provisions the KWS model; `pypinyin>=0.53` joins the
  `voice` extra (`uv.lock` regenerated).

Two heuristics were tried and rejected: a `SequenceMatcher >= 0.5` strip of a
garbled leading wake phrase (it removed real first words, turning "open the
settings panel" into "settings panel"), and `score=1.5` (false positives above).
A mis-decoded wake prefix therefore stays in the delivered command
(`"Fy, what is the weather today?"`), which the agent still understands.

## Verification

- Real chain, `VoiceSession.accept_audio` with the production engine
  (`/tmp/wake-lab/e2e_session.py`): **17/18** cases behaved as expected. `Hey
  Ted`/`Fairy` wake with `reason=keyword`; `"Hey Ted, help me with the report."`
  delivers `help me with the report`; `"你好泰德，帮我看看今天的报告。"` delivers
  `帮我看看今天的报告`; five English/Mandarin ambient sentences wake zero times
  and emit `wake_heard matched=false`; `"Teddy bear is on the sofa."` no longer
  wakes. The single miss is one `Hey Ted` TTS clip that the spotter missed and
  that ASR rendered as `黑蛋。`; bare `Ted` is best effort (`0/3` on TTS) and
  documented as such.
- `backend/tests/test_voice_wake_kws.py` (new): 10 passed, including the
  Mandarin encoding case (`pypinyin` installed).
- `backend/tests/test_voice_handoff_context_wake.py`: 58 passed (46 before this
  change), covering the keyword-first wake, the wake-only drop, the trailing
  command, the `wake_word_unconfirmed` rejection, the retrieval fallback when the
  spotter is missing, the `teddy` alias narrowing, the standby diagnostics and
  the `_wake_gate_needed` scope.
- `frontend` Node unit tests: protocol `wake_heard` reducer test and two
  composable tests (`wakeHeard` notice lifecycle, `reason=keyword` transitions);
  1733 Node tests pass in `./scripts/verify.sh all`.
- `browser_chat_voice.py` passes in an owned Vite + Chromium
  `./scripts/verify.sh browser-mocks` run (21/26 runners pass; the five failures
  are unrelated panels that need live Hub data).

## Review round 1 (independent blind review)

Three blocking findings, all re-measured on the real chain before changing code:

1. **Short greeted/Mandarin wake words rejected** — confirmed at the code level:
   `match_wake_utterance` already matched `泰德`, `你好 Ted`, `Hi Ted`,
   `Hey Fairy` (canonical/alias/greeting surfaces) but the sub-0.9 s guard
   compared the transcript to the raw configured strings, so all of them fell
   into `wake_word_unconfirmed`. Fixed by matching in `strict` mode (canonical
   words, greeting forms and the alias table stay; only the Mandarin homophone
   skeleton is disabled, so "态得" is still rejected). The spotter now also gets
   the stem and the transliterations, which is what actually makes `泰德` and
   `菲莉` wake: measured before/after on the same fixtures, `泰德` 0 -> hit,
   `菲莉` 0 -> hit, `你好泰德` 0 -> hit; mixed "你好 Ted" and "Hi Ted" still miss
   on the TTS fixtures (ASR "你好的。"/"佢以且。") but wake from a correct
   transcript, covered by tests.
2. **Mid-sentence / prefix-collision leak** — reproduced for real:
   "Did you ask Fairy about the meeting?" fires the spotter 1.62 s in and
   "Let me ask Ted about that tomorrow." 1.62 s in, both then delivered the whole
   sentence as a chat turn. Fixed with a `wake_word_ambient` guard: a hit that
   lands later than `WAKE_KICKOFF_MAX_SECONDS` (0.9 s) into the phrase, or whose
   transcript merely extends a wake word ("Teddy" for "Ted"), reverts to
   `standby` and drops the utterance. E2E: both sentences now end in `standby`
   with zero turns, while "Hey Ted, help me with the report." and the garbled
   "Fy, what is the weather today?" (hit at the phrase start) still deliver.
   "Teddy bear is on the sofa." never fires the spotter at all; the guard is the
   second line of defence there.
3. **Cached failures and a shared decoder stream** — confirmed by reading
   `engine.py` (a `_MissingSpotter` was stored under the word key, so the 60 s
   retry could never rebuild) and by construction (`keyword_spotter` returned the
   same wrapper, hence the same `_stream`, to every session). Fixed: only usable
   spotters are cached and each caller gets `WakeKeywordSpotter.duplicate()` with
   its own stream, stream state is reset on `_enter_awake`, `_enter_standby`,
   wake-policy changes and session `close()`. The reviewer also spotted a stray
   `/tmp` symlink my earlier lab run left in `~/.cache/claude-hub/voice-models/`;
   it is now a real model directory.
4. **P2 notice ordering** — `matched` frames are no longer throttled, the
   state-changing rejections (`wake_word_unconfirmed`, `wake_word_ambient`) force
   their notice, and the frontend no longer raises "Background noise ignored" for
   standby rejections.

Re-validation after the rework: 74 focused wake/KWS tests, 382 voice tests, the
extended real-chain E2E at 22/25 (the three misses are the same TTS fixtures:
`Hey Ted` sid=50, `Hi Ted` sid=1, `你好 Ted` sid=50 — ASR/KWS quality on
synthetic clips, not the state machine).

## Risks and follow-ups

- The KWS model is an extra download (~`3 MB`) and one streaming decode per
  audio frame on a worker thread; without it Standby degrades to the old text
  path (measured 13% recall on isolated words).
- Single-syllable wake words remain unreliable; multi-syllable phrases are
  recommended and the panel hint now suggests the longest configured word.
- Ambient speech that *starts* with a wake word but is not addressed to the
  assistant ("Ted, my brother, called yesterday ...") is still delivered; only
  mid-sentence hits and prefix collisions are filtered.
- A mis-decoded wake prefix at the start of a real command ("Fy, what is the
  weather today?") keeps the garbled word in the prompt instead of stripping it;
  stripping was measured to eat real first words ("open the settings panel" ->
  "settings panel").
- The worktree `frontend/node_modules` was symlinked to the primary checkout for
  test runs; it is gitignored and must not be committed.
