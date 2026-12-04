# 2026-10-23 Voice preview: playback and input follow-up

## User reports and acceptance

The independent HTTPS preview reported "Audio playback fell behind" and stopped
halfway through long answers. Incidental sound could also interrupt narration.
The user separately reported poor transcription and unnatural voice quality.

Acceptance for this repair: preserve the entire long answer; raw VAD/noise does
not stop narration; explicit stop remains responsive while the companion is
generating; uncertain overlapping speech is visible but not sent until confirmed.
Model replacement remains a separate quality experiment, not a claimed outcome.

## Causes and changes

- TTS produced audio faster than playback. A 30-second browser queue guard then
  stopped an ordinary long answer. The backend now sends at most four one-second
  PCM frames before waiting for natural playback acknowledgments. Monotonic IDs,
  epoch fences, final-tail timeouts and connection-bound browser callbacks reject
  stale acknowledgments and release interrupted/disconnected playback.
- Direct replies had a 6,000-character cutoff; companion sentence queues could
  overflow. Pure text splitting bounds each native synthesis call to 240
  characters, and pending sentences coalesce in order without losing their tail.
- VAD previously stopped audio before knowing what the sound meant. It now only
  segments capture. An independent bounded ASR task filters non-speech event
  labels and applies conservative echo/stop/address/confirmation rules.
- Echo text follows pending PCM frames, the last completed frame and a one-second
  tail, rather than the latest synthesized text. Capture accumulates that context
  across a segment boundary. Short stop phrases heard in narration are also echo.
- Explicit user controls invalidate earlier capture generations, including
  native recognition that completes after a newer interaction has begun.

## Model quality: evidence and recommended experiment

The current CPU path remains Silero + SenseVoice-small int8 + Kokoro. A direct
ASR probe on silence and random noise produced Korean text with a Speech label.
That probe bypassed VAD; it demonstrates why event metadata alone is insufficient,
not the end-to-end false-trigger rate. No cloud audio was sent and no shared GPU
or larger model deployment was used in this follow-up.

Recommended local A/B candidates:

- [Qwen3-ASR-1.7B](https://github.com/QwenLM/Qwen3-ASR), with 0.6B as a resource
  comparison: multilingual recognition and streaming support. The
  [official report](https://arxiv.org/html/2601.21337v2) describes non-speech
  training, but the model is ASR-only; it does not establish who is addressing Hub.
- [Qwen3-TTS-1.7B-CustomVoice](https://github.com/QwenLM/Qwen3-TTS): preset voices
  with instruction-based speaking-style control. Compare the same Chinese/English
  technical text and default voice against Kokoro in a blinded listening test.
  The 0.6B version is a useful resource comparison without the same style controls.

Published inference/first-packet numbers are not local end-to-end latency. Fix
deployment versions and measure endpoint delay, ASR completion, TTS first audio,
real-time factor and memory separately. Official quick paths use CUDA/vLLM;
CPU real-time performance is not established here. The current
[vLLM-Omni speech API](https://docs.vllm.ai/projects/vllm-omni/en/latest/serving/speech_api/)
documents PCM streaming and incremental-text WebSockets; validate the chosen
version instead of assuming all model runners support them.

Suggested dataset: 100 Mandarin/English clips including project terminology,
paths, ports and self-corrections; 30 minutes of fan/typing/cough/music/other
speakers/echo; 50 interrupted or paused utterances; 30 paired TTS samples.
Track recognition and critical instruction errors, accidental stops/submissions,
turn-end errors, naturalness preference and ten-minute playback stability. These
are proposed acceptance measurements, not completed benchmarks. More accurate
ASR can also transcribe background speech better; keep intent gating independent.

## Validation and delivery

- Strict `verify.sh all` on `dcb3874`: backend **5,298 passed, 11 skipped**;
  frontend **1,159 passed**; docs, checkout safety, formatting, types, lint and
  production build passed. Log: `.artifacts/voice-v2/playback-noise-final-all.log`.
- Final atomic-interruption follow-up `3e2f2a5` changed only session behavior and
  its regression test. Focused backend **106 passed, 1 skipped**; format and
  complete backend types passed again. Independent review approved this exact
  SHA, with **65 passing tests** and a separate 20-second/20-frame/20-ACK probe
  showing that cancelled ASR cannot silently truncate later playback.
- Frontend voice tests: **24 passed**. Dedicated Chromium voice gate passed,
  including real natural-end ACKs, explicit-stop callback suppression, VAD
  non-interruption and candidate Send/Dismiss. APIs/microphone were mocked there.
- Separate real Kokoro → VoiceSession → WebSocket → Chromium WebAudio test:
  **76.14 seconds PCM**, **77 frames/77 natural-end ACKs**, complete PCM byte
  equality, maximum four pending frames, no playback error. Actual playback wall
  time was **82.88 seconds**, including a synthesis gap; this is not a claim of
  seamless audio. The worker bridge provided fixed text and no Hub work was sent.
  Evidence: sibling `chat-voice-ui/.artifacts/voice-long-real-1/report.json`.
- Actual TTS → VAD → ASR round trip recognized "后端测试已经通过。". Silence and
  white-noise probes produced no VAD segments. This small controlled check is
  not a measured real-world environmental-noise rejection rate.
- The preview backend was gracefully replaced on **18473** with `3e2f2a5`;
  the existing HTTPS frontend remains on **15474**. Health, secure context,
  media-device availability and voice model availability passed after restart.
  Primary Hub **5173/8173** was untouched. Preview stays up for the user's test.

`check-staged` passed for the product commits. Browser helper ports 5296, 5297
and 18576 were cleaned up. Physical microphones, room acoustics and Safari remain
device-acceptance work; terminal HMR/replay were not rerun for this voice repair.
