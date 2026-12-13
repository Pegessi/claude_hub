# Chat voice mode

Open the voice panel from a Chat composer. Opening it enables text interaction;
microphone capture and speech playback require explicit controls. Closing it,
switching away from its pane, or losing the connection releases its resources.
The normal Chat conversation continues independently.

## Choose who you talk to

| Mode | Conversation | When it runs |
| --- | --- | --- |
| Direct (default) | Original text or transcription goes to this Chat's existing agent (**Dot** on the Dot Chat, **This Chat** on ordinary Chats). | The panel observes new replies; the existing agent receives messages through its normal inbox. |
| Companion (optional) | A separate model discusses progress and relays explicit decisions to the working agent (ordinary Chats and Dot). | Only while the panel is connected; no companion process, polling or model calls remain after closing. |

Direct mode requires no companion model or credentials. Dot keeps its native
conversation and coordination tools. Both direct messages and companion-relayed
instructions yield Dot's own system turn after the message is durably queued.

Companion mode supports text with the microphone off. Mode selection is remembered
while that Chat's pane remains mounted, and recent status capabilities are cached
per Chat so mode switches reconnect in one ticket request. Reopening restores its
durable conversation, regardless of whether audio is enabled. Each Chat can pick
its own **Companion provider** (any configured Hub env preset with LLM credentials,
such as a low-latency gateway like Super Relay, or the Chat's own launch env) and
**Companion model** (curated fast models or a custom model ID), or save a global
default used automatically by newly opened Companion sessions in
`voice/preferences.json` (`PUT /api/voice/companion-llm` and live WebSocket
`companion_llm` updates switch models in place without clearing conversation
history). Voice LLM requests disable reasoning/thinking tokens by default (with
automatic retry fallback if an upstream rejects the parameter) so reasoning-capable
endpoints answer with sub-second time-to-first-token while the main Chat keeps its
heavier coding model. A page reload never starts capture automatically.

## Context and delivery

Companion conversations live in `voice/conversations.sqlite3` under the isolated
Hub runtime home. The journal keeps original dialogue and actual relay receipts,
separately from a derived summary. The Chat creation identity isolates its memory.
No SQLite connection or helper agent stays open while the panel is closed.

At each turn the companion reads missed worker events in bounded pages from a
persisted cursor (supporting both SQLite stream stores and legacy JSONL streams).
Each page and its cursor commit together; a recent activity snapshot cannot skip
unread events. A stable system prompt and appended updates avoid rebuilding a
changing prompt on every question. At roughly 24,000 characters, older context is
compacted **non-blockingly in the background** while the active turn streams from
a bounded prompt window, so summary generation never stalls a spoken reply. Failed
or cancelled compaction preserves all original journal rows. The model can request
one keyword or exact `seq:N` lookup when details are missing. Summary quality
depends on the model; derived memory is not validation evidence.

The cursor also records the event's content fingerprint. Editing and resending an
older Chat message invalidates the old worker context and rebuilds it from the
current history, while retaining the companion discussion. Direct mode skips
previously seen answers and reads the replacement answer even when its event
number is lower. If history changes while a companion prepares an instruction,
the relay fails explicitly and asks for a new confirmation; it is not retried.

An explicit decision produces one trailing `[[RELAY]]` instruction. The backend
queues it only after normal model completion, through the durable
[Chat message inbox](CHAT_MESSAGES.md). Spoken companion turns attach the same
homophone-context note as direct spoken messages while keeping the panel display
clean. A truncated response or abnormal stream ending cannot execute a partial
instruction. The model's request and actual queue receipt are recorded separately.
Speech synthesis failure does not prevent delivery. New work finishing while
companion mode is open can trigger a short progress update.

Direct mode also uses inbox receipts. Queued means accepted by Hub, not executed
by the provider. Busy turns and active/blocked Goals may delay delivery; the panel
shows the waiting reason and enabled audio reports the wait. Steer, approval and
Goal controls remain in Chat. Voice recognition does not implicitly approve a
prompt or interrupt the working agent. Unconfirmed input stays visible as a draft
after disconnection and is never automatically resent.

## Panel controls and audio pipeline

Opening voice mode morphs the Chat composer in place: a single header strip
shows **This Chat / Companion** routing (**Dot / Companion** on the Dot Chat),
live input waveform metering, status, active `GPU` / `CPU` engine badge,
**History (N)** transcript toggle, playback mute, **Voice settings** popover,
and close. Inside **Voice settings**, each session configures **Voice**
(`Fairy · Lite (CPU)` and `Kokoro · Xiaoxiao (CPU)` on CPU when `kokoro-fairy-v1_0`
is installed — falling back to `Built-in · Kokoro (CPU)` — or GPU / cloned profiles
when **Engine** is `Auto`), **Speed** (`1×` / `1.15×` / `1.3×`), **Engine** (`Auto`
/ `CPU`), **Companion provider / model** (with global **Set default**), and
**Interrupt by voice**, and optional **Wake word (Standby / Follow-up)** (`Ted`,
`Hey Ted`, `Fairy` by default, with configurable wake words, awake window, and
post-TTS follow-up window persisted in `voice/preferences.json`). Companion mode
displays the latest Q&A round by default and expands earlier rounds on demand;
closing voice mode restores any unsent Chat draft. Engine, voice, speed, and
wake-word choices are remembered per browser and synced with the Hub.

The device captures and plays audio; the Hub host runs recognition and synthesis:

1. An authenticated `POST /api/voice/tabs/{tab_id}/ticket` selects `direct` or
   `companion`, triggers non-blocking model warm-up when needed, and issues a
   60-second, single-use ticket bound to that Chat's execution configuration.
   The WebSocket uses the ticket; model credentials never enter the URL.
   Archived, managed and non-native Chats are rejected before model use.
2. A browser AudioWorklet streams 16 kHz PCM16 over the WebSocket in ~32 ms
   capture chunks, driving the live input meter with echo cancellation and
   downsampling. Silero VAD segments speech (`0.45 s` default pause) and
   immediately transitions the session state to `transcribing`. **Hold to talk**
   captures while held and sends `flush` on release so recognition begins at
   once without waiting for trailing silence. Muting stops media tracks and
   resets the VAD.
3. Both Companion replies and Direct-mode primary Chat turns stream speech
   progressively overlapped with text generation: Direct mode (`0.15 s` stream
   poll) feeds primary `text_delta` events through `DirectStreamNarrator`
   (skipping fenced code, GFM tables and `<goal-checkpoint>` / `<goal-status>`
   blocks, then flushing only unspoken remainder on `turn_completed`), while
   `_speak_pending` synthesizes queued sentences across item boundaries without
   waiting for browser playback drain between clauses. Against OpenAI-compatible
   speech servers (`vLLM-Omni`), `CLAUDE_HUB_VOICE_TTS_STREAM=true` streams
   `speech.audio.delta` SSE PCM chunks (~240 ms first audio). Short recurring
   phrases (acknowledgments, stop notices, delivery updates) are served from a
   bounded in-memory LRU PCM cache. Tool chatter, thinking and subagent output
   are excluded from direct narration. The browser acknowledges each one-second
   frame only after natural playback finishes; at most four frames remain in
   flight. A stalled client stops playback after 30 seconds without progress
   while text remains usable.
4. Native ASR/TTS work is serialized without queuing blocked threads. Cancellation
   discards stale audio, cancels any prefetched TTS task, and joins in-flight
   native inference. Input and playback queues are bounded; rejected inputs have
   an explicit error.

In-process CPU models run through [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)
with auto-tuned intra-op thread counts and without adding `torch` to the Hub
backend. Only one microphone owner is allowed across panes in a browser page.

### Turn-taking and environmental sound

VAD only marks a possible utterance; it no longer stops playback. Recognition
runs independently of companion generation so an explicit stop does not wait
for the model to finish. SenseVoice non-speech event labels are filtered, while
speech mixed with noise remains eligible.

With **Interrupt by voice** enabled, overlapping speech runs through a two-stage
barge-in intent engine:

1. **Deterministic fast gate (`0 ms`)**: filters non-speech tags, ASR silence
   hallucinations (`谢谢观看`, `字幕`, etc.), listener backchannels (`嗯`, `啊`,
   `um`, `uh`), attenuated distant room voices, and exact/homophone playback
   echoes; routes pure stop/enough phrases ("停一下", "行了别说了", "please stop
   speaking") to audio-only stop; and actively interrupts + sends clear
   wake-word addresses ("助手…", "Fairy…"), stop-and-redirect compounds
   ("停一下，先看报错日志"), and direct task questions/commands ("帮我…", "为什么…",
   "换成…").
2. **Bounded semantic classifier (`<= 0.6 s`, zero-thinking)**: when an LLM
   endpoint is available, ambiguous overlapping speech is classified against the
   currently spoken text into `INTERRUPT` (interrupt & send), `STOP` (stop audio
   only), `IGNORE` (room side-talk, delivery/food chatter, background TV), or
   `CONFIRM` (uncertain fragment, also used on timeout/error).

Uncertain speech (`CONFIRM`) is shown as **Not sent**, with **Send this**,
**Edit** (loads the candidate into the text field for quick correction) and
**Dismiss** controls. Manual stop, mute, sound-off or typed input invalidates
earlier ASR results. With **Interrupt by voice** disabled, microphone streaming
pauses during playback.

### Optional Wake-Word and Continuous Follow-Up Mode

When **Wake word (Standby / Follow-up)** is enabled (`PUT /api/voice/wake-policy`,
WebSocket `wake_policy`, or `CLAUDE_HUB_VOICE_WAKE_WORD_ENABLED=true`), the
session runs a three-state state machine (`standby` -> `awake` -> `follow_up`):

1. **Standby (`standby`)**: while the microphone is live, ambient speech without a
   configured wake word (`Ted`, `Hey Ted`, `Fairy`, or custom words, with
   case/punctuation insensitivity and Mandarin/English ASR homophone tolerance
   such as `泰德`, `太德`, `菲莉`, `费莉`) is silently ignored and never sent to
   the LLM or allowed to duck/interrupt playback.
2. **One-shot wake + command or Awake window (`awake`)**: speaking a wake word
   and instruction together (`"Hey Ted, 帮我看一下日志"`) automatically strips the
   wake prefix and delivers the instruction directly; speaking only the wake word
   (`"Hey Ted"` or `"你好菲莉"`) opens the configurable **Awake window** (`8 s`
   default, `2..60 s`) and returns to `standby` on silent timeout.
3. **Post-TTS Follow-up window (`follow_up`)**: after TTS playback (or a muted
   turn) finishes, the session stays open in `follow_up` (`10 s` default,
   `2..60 s`) so multi-turn follow-up questions do not require repeating the wake
   word; each reply renews the follow-up window, and speaking a dismiss phrase
   (`"没事了"`, `"退下吧"`, `"不用了谢谢"`, `"that's all"`, `"never mind"`) or
   silent timeout returns immediately to `standby`. **Hold to talk** and typed
   text bypass the wake-word requirement automatically.

Standby detection runs a streaming keyword spotter first (`sherpa-onnx`
bilingual Zipformer KWS, provisioned by `scripts/voice-models.sh`) and only
falls back to VAD + SenseVoice text matching when the spotter model is absent.
The spotter catches short wake words that ASR alone renders as filler
(`"Fairy"` -> `Fy.`, `"Hey Ted"` -> `黑蛋。`) and costs a single lightweight
streaming decode per audio frame; the original word list, awake window and
follow-up window are unchanged. Because the text fallback is unreliable below
one second, a short text-only match is rejected with
`wake_word_unconfirmed` when the spotter is loaded and the transcript is not a
real wake phrase — canonical words, greeting forms (`"Hi Ted"`, `"你好 Ted"`)
and the built-in alias table still pass, so a correctly transcribed short wake
word is never discarded just for being short. An isolated wake word that the
intent layer would have discarded as filler noise also reaches the wake gate.
Multi-syllable phrases such as `Hey Ted` are the most reliable choice; a lone
syllable (`Ted`) is best effort, and the standby hint suggests the longest
configured word for that reason.

The spotter is armed for the configured words plus their Mandarin
transliterations (`Ted` -> `泰德`, `Fairy` -> `菲莉`) and can encode mixed
phrases ("你好 Ted" -> pinyin + `en.phone` tokens), matching the bilingual
model's own keyword format. A hit is only accepted if the keyword was *said to
the assistant*: when the spotter fires but the ASR transcript neither begins
with a wake word nor is a short isolated phrase — "I talked to Ted yesterday
about the project.", "Did you ask Fairy about the meeting?", or a prefix
collision such as "Teddy bear is on the sofa." — the session reports
`wake_word_ambient`, returns to `standby` and drops the utterance instead of
sending ambient speech as a chat turn. The model is cached once per word set
while every session gets its own decoder stream, and a missing model is retried
every 60 s rather than cached forever.

Standby is diagnostic, not silent: every recognized utterance emits a
`wake_heard` frame (`text`, `matched`, `source` = `kws` or `asr`, plus a
`reason` such as `wake_word_standby`, `wake_word_unconfirmed` or
`wake_word_ambient`) and the panel shows `Heard "…"` for unmatched speech, so a
user can tell whether the microphone, ASR or the wake word was at fault. Matched
frames are never throttled, and state-changing rejections bypass the throttle,
so a later ambient notice can never mask the wake confirmation. Standby
rejections do not raise the "Background noise ignored" interruption notice. Turning on **Wake word** starts
the microphone if it was off, since a standby session without live audio can
never wake.

Stop phrases tolerate filler words, repetition and particle variants ("嗯，停一下",
"停停停", "你先别说了", "OK stop", "够勒"). "Enough" phrases such as 够了, 好了好了,
可以了 or "that's enough" stop only while the assistant is speaking; when idle
they are ordinary input. Short overlapping Mandarin utterances whose auto-detected
decode returns empty or non-CJK noise are retried once in `ASR_FALLBACK_LANGUAGE`
(`zh` by default), improving reliability on two-syllable stops such as "够了".
During playback, browser ducking waits `180 ms` of sustained speech onset so
brief clicks or coughs do not dip volume, ducks to 25% for real speech, and
restores 100% volume immediately when background noise is ignored or `1.5 s`
after speech ends.

Recognized speech delivered in direct or companion relay mode carries a one-line
note telling the working agent that technical terms may be homophone errors.
One-word answers (是, 好, yes, no, A, 2) are delivered; lone filler words such
as 嗯 or "The" are ignored. Spoken answers pass through a speech normalizer:
code blocks and GFM tables become short "see chat" notes; non-table pipe
alternations (`auto|cuda|cpu`) read as "or"/"或"; API routes read as words;
paths collapse to file names; URLs, commits/SHAs and UUIDs become concise spoken
labels without swallowing trailing Chinese clauses; percentages, durations (`ms`,
`s`, `m`), version numbers, CLI flags, comparison symbols (`>=`, `<=`, `!=`) and
`snake_case` identifiers are expanded into natural spoken words.
`scripts/voice_scenarios.py` replays 35 synthetic speech, noise and playback-echo
scenarios through a real session.

## CPU and GPU backends

Voice works out of the box on any machine with the in-process CPU models (Silero
VAD, SenseVoice-small int8, Kokoro multi-lang v1.0). `scripts/voice-service.sh`
and `scripts/voice_service/server.py` also run as an isolated local or remote
voice service on **either NVIDIA GPUs or CPU-only hosts**, keeping the Hub
backend free of `torch`:

| Capability | In-process CPU (`BACKEND=cpu` or UI `Engine: CPU`) | Standalone CPU service (`VOICE_DEVICE=cpu`) | Standalone GPU service (`VOICE_DEVICE=cuda`) |
| --- | --- | --- | --- |
| Speech detection (VAD) | Silero (local) | Silero (local in Hub) | Silero (local in Hub) |
| Recognition | SenseVoice-small int8 | ONNX SenseVoice int8 (`--engine onnx`) or Qwen3-ASR (`--engine qwen`) | Qwen3-ASR-1.7B with coding context (`:18490`) |
| Speech synthesis | Distilled `Fairy · Lite` (`kokoro-fairy-v1_0`, default when installed) + `Kokoro v1.0`, clause-streamed with C++ early abort & 64-entry LRU | ONNX `Fairy · Lite` / Kokoro (`--engine onnx`) or Qwen3-TTS (`--engine qwen`) via `/tts` & `/v1/audio/speech` | Qwen3-TTS-1.7B (Serena / SFT) via vLLM-Omni (`:18491` / `:18494`) |

With `CLAUDE_HUB_VOICE_BACKEND=auto` (default), each capability uses its
configured service while healthy and falls back to in-process CPU per request on
failure (skipping a failed service for 30 s). Choosing **Engine: CPU** in the
voice panel forces in-process CPU recognition and synthesis for that session
without restarting the Hub. `cpu` ignores external services globally, and
`service` requires one. `GET /api/voice/status` reports the active backend per
capability, e.g. `{"asr": "service:Qwen3-ASR-1.7B", "tts": "service:qwen3-tts"}`
for GPU services or `"service-cpu:<model>"` for standalone CPU services.
`scripts/voice_service/server.py` uses HTTP/1.1 keep-alive connections and exposes
`/health`, `/asr`, `/tts`, and OpenAI-compatible `POST /v1/audio/speech` (`pcm`
or `wav`); in PyTorch CPU mode (`--engine qwen --device cpu`), it auto-detects
AMX/AVX-512 BF16 support (falling back to FP32 and optional `--int8` dynamic
quantization) and tunes thread counts.

Measured on this host (Xeon Platinum 8457C + H20 GPUs):

- **In-process CPU (`SherpaSpeechEngine`)**: auto-tuned threads cut 4.35 s ASR
  latency from `165 ms` to `82 ms` and Kokoro RTF from `0.27` to `0.16–0.18`;
  distilled `kokoro-fairy-v1_0` (`sid=54`, 82M ONNX) provides Fairy's persona
  voice natively on CPU (`~9.5×` faster than 1.7B CPU inference) alongside classic
  Mandarin (`sid=50`); prosodic sub-clause streaming cuts multi-clause CPU TTFA
  by `~3×`, native C++ `callback` early abort halts synthesis within `< 50 ms` on
  barge-in, developer acronym/compound expansion eliminates English OOV word
  drops, and 64-entry clause LRU cache hits take `< 0.02 ms`.
- **Standalone CPU ONNX service (`server.py --engine onnx --device cpu`)**:
  HTTP/1.1 keep-alive ASR median `55 ms`, uncached short TTS `386 ms`, cached
  TTS `0.52 ms`.
- **GPU service**: Qwen3-ASR-1.7B cuts coding-command CER from `0.177` to `0.109`
  (`0.3–0.8 s` per utterance); Qwen3-TTS through vLLM-Omni runs at RTF `~0.09`
  (`0.2–0.4 s` per sentence from Hub).

### Cloned voices

A third GPU server (Qwen3-TTS Base via vLLM-Omni, `:18493`) speaks in fixed
cloned voices. Each voice is a profile in `~/.cache/claude-hub/voice-profiles/<id>/`
(`profile.json` with `label`, `ref_text`, optional display `order`, and optional
post-filter `fx` such as `fairy_comms` for crisp digital-terminal presence, plus
a mono PCM16 `ref.wav` of about 10 s). `scripts/voice-profile.py` creates one:
from a built-in AI persona preset (`--preset zzz-fairy` / `zzz-fairy-wit`), from
a written description through a VoiceDesign server (`--description`), or from a
recording you are entitled to use (`--from-wav`). Do not clone real people
without their consent.

The voice panel enables its **Voice** selector when the clone server is healthy
and **Engine** is `Auto`: the default voice plus each profile. After each
sentence, a 3D-Speaker ERes2Net embedding check (with float32 resampling on CPU)
regenerates sentences below similarity `0.45` up to twice, keeping the closest
attempt. If the clone server fails, speech continues in the default voice.

```bash
# Auto-detects NVIDIA GPU (cuda) or sets up standalone CPU service (VOICE_DEVICE=cpu)
scripts/voice-service.sh setup
scripts/voice-service.sh start   # prints CLAUDE_HUB_VOICE_*_URL for Hub
# Force standalone CPU service explicitly (ONNX fast path by default, or VOICE_CPU_ENGINE=qwen):
VOICE_DEVICE=cpu scripts/voice-service.sh setup
VOICE_DEVICE=cpu scripts/voice-service.sh start
```

## Setup & deployment tiers

Default voice works on **CPU-only hosts with zero GPU** (`sherpa-onnx` running
Silero VAD + SenseVoice-small int8 + Kokoro multi-lang v1.0). Because external
speech services speak plain HTTP, a CPU-only Hub host can also point at a
shared remote GPU voice host to unlock `Qwen3-ASR-1.7B` and `Qwen3-TTS` cloned /
SFT character voices (`Fairy`, etc.) while keeping local CPU as an automatic
per-request fallback:

| Deployment tier | Host requirement | Commands / env on Hub host | Active capabilities |
| --- | --- | --- | --- |
| **A. Built-in CPU only** | Any Linux/macOS CPU host (`~1.5 GB` disk, no `torch` / GPU) | `cd backend && uv sync --extra voice && ../scripts/voice-models.sh` | Local Silero VAD + SenseVoice int8 ASR (`~82 ms`) + **Kokoro v1.0** default Mandarin/English voice (`RTF ~0.17`). Cloned `Qwen3-TTS` voices are unavailable on CPU. |
| **B. CPU Hub + remote GPU voice pool (recommended for CPU VMs)** | CPU-only Hub host with HTTP reachability to a GPU voice host | Run Tier A for local VAD + fallback, then set `CLAUDE_HUB_VOICE_BACKEND=auto`, `CLAUDE_HUB_VOICE_SERVICE_URL=http://<gpu-host>:18490`, `CLAUDE_HUB_VOICE_TTS_SERVICE_URL=http://<gpu-host>:18491`, `CLAUDE_HUB_VOICE_CLONE_SERVICE_URL=http://<gpu-host>:18493` | Full GPU `Qwen3-ASR-1.7B`, streaming `Qwen3-TTS`, and cloned / SFT voices (`Fairy`, etc.); seamless fallback to local CPU Kokoro if the GPU host restarts. |
| **C. All-in-one GPU host** | Host with NVIDIA GPU(s) | Run Tier A + `scripts/voice-service.sh setup && scripts/voice-service.sh start` | Same as Tier B over `127.0.0.1:18490/18491/18493`. |

Models in `~/.cache/claude-hub/voice-models` use about `1.5 GB` (`~1.85 GB`
when the optional distilled `kokoro-fairy-v1_0` CPU voice overlay is installed).
Because binary model weights (`~338 MB` for `model.onnx` + `voices.bin`) live
outside Git, install or atomically upgrade `kokoro-fairy-v1_0` from a local/shared
directory, `.tar.gz` archive, or release asset URL with
`CLAUDE_HUB_FAIRY_CPU_MODEL_SRC=<dir|archive|https-url> ./scripts/voice-models.sh`.
Missing speech
packages/models disable audio controls while text interaction remains available.
`GET /api/voice/status?tab_id=…` reports availability, supported modes, active
backends, selectable voices and the optional companion model without exposing
credentials. Microphone access needs HTTPS or localhost and a browser permission
grant.

## Configuration (`CLAUDE_HUB_VOICE_*`)

Read from the process environment and `backend/.env` (shared with core Hub
`Settings`; process environment variables take precedence).

| Variable | Default | Meaning |
| --- | --- | --- |
| `ENABLED` | `true` | Enable the optional panel |
| `MODELS_DIR` | `~/.cache/claude-hub/voice-models` | Speech models |
| `PROVIDER` / `NUM_THREADS` | `cpu` / auto-tuned (`2..12`) | sherpa-onnx execution provider and intra-op threads |
| `TTS_SPEAKER_ID` / `TTS_SPEED` | `54` (`kokoro-fairy-v1_0`) or `50` (`kokoro-multi-lang-v1_0`) / `1.1` | Default CPU voice and baseline speed (overridable per session via UI **Voice** & **Speed**) |
| `TTS_PHRASE_CACHE_SIZE` | `64` | Bounded LRU cache entries for short synthesized clauses (`<= 64` chars) |
| `VAD_MIN_SILENCE_SECONDS` | `0.45` | Pause that ends an utterance (`Hold to talk` flushes immediately on release) |
| `BACKEND` | `auto` | `auto` (allows per-session UI `Auto`/`CPU` toggle), `cpu` or `service` |
| `SERVICE_URL` | unset | Voice service URL (GPU or standalone CPU), e.g. `http://127.0.0.1:18490` |
| `SERVICE_SPEAKER` / `SERVICE_ASR_CONTEXT` | `Serena` / coding terms | Default service voice; recognition hint |
| `TTS_SERVICE_URL` / `TTS_SERVICE_MODEL` / `TTS_STREAM` | unset / `qwen3-tts` / `true` | OpenAI-compatible speech server, model name and SSE audio delta streaming |
| `CLONE_SERVICE_URL` / `CLONE_SERVICE_MODEL` | unset / `qwen3-tts-clone` | Voice clone server for profiles |
| `DEFAULT_VOICE` | unset (`SERVICE_SPEAKER`) | Optional profile ID (e.g. `zzz_fairy`) used as the default GPU voice when healthy |
| `VOICE_PROFILES_DIR` | `~/.cache/claude-hub/voice-profiles` | Cloned voice profiles |
| `SPEAKER_GUARD_THRESHOLD` / `SPEAKER_GUARD_RETRIES` | `0.45` / `2` | Drift check for cloned voices |
| `ASR_FALLBACK_LANGUAGE` | `zh` | Re-decode language for implausible script or short overlapping utterances; empty disables |
| `LLM_MODEL` | tab's `ANTHROPIC_DEFAULT_HAIKU_MODEL` | Companion model |
| `LLM_ENV_PRESET` | unset | Companion Anthropic credentials from an env preset |
| `LLM_PROTOCOL` / `LLM_BASE_URL` / `LLM_API_KEY` | unset | Companion endpoint; `openai` supports a local compatible server |
| `LLM_PROMPT_CACHE` | `false` | Opt in to Anthropic automatic prompt caching when the endpoint supports it |
| `ANNOUNCE_TURNS` | `true` | Companion reports new worker completions |

Without explicit companion settings, credentials come from the Chat's Claude
launch environment, then the backend process environment. Other providers can
select an env preset or explicit endpoint. These settings do not change the
existing agent used by direct mode. Model HTTP connections are reused while the
companion panel is open; closing releases them.

Real phone microphones, echo cancellation and Safari require device acceptance;
browser automation and local audio loopback do not establish their behavior.
