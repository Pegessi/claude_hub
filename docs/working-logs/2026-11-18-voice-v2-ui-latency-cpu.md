# Voice Mode v2: UI Optimization, Low-Latency Pipeline, Turn-Taking Accuracy, and High-Efficiency CPU Support (2026-11-18)

## Context and goal

`codex/chat-voice-mode` (`9a3ad72`) provided initial per-Chat `Direct` and `Companion` voice modes, GPU Qwen3-ASR/Qwen3-TTS integration, and designed cloned voice profiles (`fairy_c`, `fairy_d`), but sat 422 commits behind `main` (`85df097`) and had clear UX, latency, accuracy, and CPU-deployment gaps:

1. **UI ergonomics**: flat ungrouped transcript lines, 4 ESLint warnings, no live microphone input level feedback, no push-to-talk (`Hold to talk`) for noisy environments or zero-wait endpointing, no way to edit a held `Not sent` speech candidate before sending, and no per-session `Engine` (`Auto` / `CPU`) or `Speed` (`1×` / `1.15×` / `1.3×`) controls.
2. **Latency bottlenecks**:
   - `_speech_chunks(limit=240)` synthesized up to 240 characters (~48 s of audio) in one blocking call before sending frame #1, resulting in a **5.40 s** CPU Time-To-First-Audio (TTFA) on a ~110-character Chinese reply.
   - `VoiceCompanion.respond()` ran `await self.compact()` synchronously before streaming a reply, stalling spoken responses whenever conversation history crossed `compact_after_chars`.
   - `VoiceSession._recognize_pending()` never emitted `state("transcribing")` when starting ASR, and `AudioWorklet` buffered 4096 samples (~85 ms at 48 kHz).
   - Repeated short phrases (`"嗯，我看一下。"`, stop/delivery confirmations) re-ran full neural TTS every time (`620 ms` per call on CPU).
3. **Stream-store & turn-taking accuracy**:
   - `main` migrated `AgentStreamStore` from JSONL to SQLite (`agent_streams.sqlite3`); `HubChatBridge.snapshot()` previously read only legacy `.jsonl` files, missing new SQLite Chat events.
   - Speakerphone playback echoes containing one ASR homophone (e.g. `用例` heard as `用力`) bypassed exact-substring echo suppression and popped up as false `Not sent` candidates.
   - Wake-word homophones (`入授` / `住手` for `助手`), mixed Latin+CJK short overlapping decodes (`Ting停ingt.` for `停停停`), and `够累` for `够了` missed expected barge-in intent.
   - `speech_text.py` left bare `"commit"` or dangling `"Commit:."` on SHAs, ate trailing Chinese clauses after URLs (`https?://\S+`), deleted `>` from `>=` (`x >= 10` -> `"x = 10"`), fused pipe alternations (`auto|cuda|cpu`), and left `%` / `ms` / `m` / `s` unexpanded.
4. **CPU operation**:
   - `SherpaSpeechEngine` defaulted to 4 threads regardless of host core count.
   - `scripts/voice-service.sh` exited when no NVIDIA GPU was present, and `scripts/voice_service/server.py` lacked an ONNX CPU mode, CPU thread/ISA tuning, HTTP/1.1 keep-alive, and OpenAI-compatible `POST /v1/audio/speech`.

## Changes by ownership boundary

- **UI & Browser Gate (`frontend/src/features/chat/voice/*`, `frontend/tests/*`, `docs/UI_ACCEPTANCE.md`)**:
  - Redesigned `ChatVoicePanel.vue` with Hub theme tokens, live RMS microphone meter bar, `GPU`/`CPU` active backend badge, `Engine` (`Auto`/`CPU`) and `Speed` (`1×`/`1.15×`/`1.3×`) selectors (disabling GPU cloned `Voice` profiles with an explanatory tooltip when `Engine` is `CPU`), `Compact`/`Expand` transcript toggle, `Hold to talk` button (pointer + keyboard Space/Enter with immediate `flush` on release), and `Edit` (`aria-label="Edit candidate"`) on held candidates.
  - Lowered `VoiceCapture` worklet chunk size from `4096` to `1536` (~32 ms at 48 kHz) and cached per-tab status capabilities (30 s TTL) so same-tab mode switches skip redundant `/api/voice/status` round-trips.
  - Cleared all ESLint warnings (`--max-warnings=0`) and extended `browser_chat_voice.py` across `1280`, `720`, `390`, and `320` px viewports.
- **Session, Companion, Bridge & Intent (`backend/claude_hub/api/voice.py`, `services/voice/{session,companion,intent,speech_text}.py`)**:
  - Progressive `_speech_chunks(first_limit=48, limit=120)` + 1-ahead async TTS prefetch in `_speak_pending` (cancelling and joining prefetched work cleanly on `interrupt()` or WebSocket close) + eager `first_limit=22` clause splitting in `SentenceSplitter`.
  - Non-blocking background history compaction (`schedule_compact()` + `_prompt_messages()` windowing + `aclose()` join before HTTP client teardown), keeping `await companion.compact()` synchronous for direct callers.
  - SQLite `read_stream_summary_sync` + `iter_events` support in `HubChatBridge.snapshot()` with summary caching, `read_conversation` fast path in `completed_turns()`, background `warm_up()` on ticket creation, `0.4 s` Direct-mode poll cadence, and `flush` / `backend` / `speed` WebSocket controls.
  - Sliding-window `SequenceMatcher` (`>= 0.82`) homophone echo suppression, expanded Chinese wake-word homophones and correction openers, overlapping `够累` stop handling, spoken homophone notes on Companion relays, and comprehensive `speech_text.speakable()` fixes.
- **CPU Engine & Standalone CPU Voice Service (`services/voice/{config,engine,service}.py`, `scripts/voice_service/server.py`, `scripts/voice-service.sh`)**:
  - Auto-tuned `default_cpu_threads()` (`2..12`), `0.45 s` `vad_min_silence_seconds`, thread-safe short-phrase LRU PCM caches (`<= 64` chars) in both `SherpaSpeechEngine` and `HybridSpeechEngine`, `prefer_cpu=True` routing, float32 `SpeakerGuard` resampling, and `zh` fallback rescue on short (`<= 2.5 s`) overlapping utterances when `auto` returns empty/non-CJK noise or glued Latin+CJK (`Ting停ingt.`).
  - Added `--engine auto|onnx|qwen`, `--device auto|cuda:0|cpu`, `--sherpa-models-dir`, `--threads`, `--int8`, `POST /v1/audio/speech`, and HTTP/1.1 keep-alive to `scripts/voice_service/server.py`, plus `VOICE_DEVICE=auto|cuda|cpu` and `VOICE_CPU_ENGINE=onnx|qwen` in `scripts/voice-service.sh`.

## Measured before-vs-after results (Xeon Platinum 8457C, real local models)

| Metric | Rebased baseline (`c2d6421`) | Voice v2 (`feat/chat-voice-v2`) | Improvement |
| --- | --- | --- | --- |
| CPU ASR latency (4.35 s clip, default threads) | `165.3 ms` (4 threads) | `81.7 ms` (12 threads) | **2.02× faster** |
| CPU Kokoro TTS (19.7 s audio, single call) | `5.351 s` (`RTF 0.272`) | `3.353 s` (`RTF 0.170`) | **1.60× faster** |
| Direct-mode ~110-char reply CPU TTFA | `5.401 s` | `0.908 s` | **5.95× faster (`-4.49 s`)** |
| Repeated short phrase / filler (`"嗯，我看一下。"`) | `620.42 ms` | `0.01 ms` | **Cached (`< 0.02 ms`)** |
| Companion reply TTFC when compaction triggers | `3.655 s` | `0.053 s` | **Non-blocking (`69.6×` faster)** |
| VAD trailing silence / AudioWorklet chunk | `600 ms` / `85 ms` (`0 ms` flush absent) | `450 ms` / `32 ms` (`0 ms` on `Hold to talk` release) | **`-203 ms` VAD, `-600 ms` PTT** |
| Standalone CPU ONNX `server.py` (`HTTP/1.1`) | Not supported (`voice-service.sh` exited without GPU) | `55.2 ms` ASR, `385.6 ms` uncached TTS, `0.52 ms` cached TTS | **Full CPU service option** |
| Homophone echo (`用力` vs `用例`, `单原` vs `单元`) | `"confirm"` (false candidate banner) | `"ignore"` (suppressed) | **Fixed** |
| Wake homophones (`入授` / `住手`) & `够了` stop | `"confirm"` / `KNOWN` fail (`barge_variant_5`) | `"send"` / `PASS` (`stop_latency=1.08 s`) | **Fixed (6/6 barge variants pass)** |
