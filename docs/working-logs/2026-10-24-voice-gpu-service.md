# 2026-10-24 Optional GPU voice service with CPU fallback

## Goal

Users found Kokoro's speech and SenseVoice's recognition not good enough. Some
Hub hosts have GPUs and others do not. Voice must keep working on CPU, and use
better models when a GPU is available.

## Design

- The Hub keeps the sherpa-onnx CPU models in process for VAD and as a fallback.
- `scripts/voice_service/server.py` is a standalone stdlib HTTP server in its own
  venv. It runs torch, Qwen3-ASR and Qwen3-TTS on one GPU, serves `/health`,
  `/tts` and `/asr` on localhost, and serializes inference per model.
- `services/voice/service.py` adds `HybridSpeechEngine`. Each capability uses
  the service while it is healthy (health is cached for 15 s), and a failure
  falls back to CPU in the same request with a 30 s back-off.
  `CLAUDE_HUB_VOICE_BACKEND=cpu|service` forces either side. The service client
  bypasses proxies.
- `scripts/voice-service.sh setup|start|stop` exits cleanly without an NVIDIA
  GPU. qwen-asr pins transformers 4.57.6 and qwen-tts pins 4.57.3; qwen-asr
  runs on 4.57.3, so it is installed with `--no-deps`.
- Qwen3-ASR sometimes answers in Traditional script. The service converts to
  Simplified (zhconv) because stop/echo rules are written in Simplified Chinese.

## Measurements (H20, bf16, sdpa)

Recognition used the same 304 clips as the
[quality evaluation](2026-10-23-voice-quality-evaluation.md):

| Model | CER / key terms | Per utterance |
| --- | --- | --- |
| SenseVoice-small (CPU, current) | 0.177 / 0.61 | ~0.1 s |
| Qwen3-ASR-1.7B | 0.136 / 0.72 | 0.32 s |
| Qwen3-ASR-1.7B + term context | 0.109 / 0.78 | 0.31 s |

Through the live service, steady-state recognition of a 5.6 s human clip took
0.82 s. SenseVoice heard 开放 as 开饭; Qwen3-ASR heard it correctly.

Qwen3-TTS-0.6B-CustomVoice took 7.6–14 s to generate 5.4–7.7 s sentences
(RTF 1.3–1.9). A batch of four reached an effective RTF of 0.66, but first audio
came after 17 s. GPU utilization was 15–20%: decoding is bound by Python per
token, and the package does not stream. TTS is therefore off by default.
Faster options are an optimized serving stack (e.g. vLLM-Omni for Qwen3-TTS) or
a streaming model such as CosyVoice 2.

## Downloads

Hugging Face and ModelScope each gave about 1 MB/s per connection through the
proxy; 16 parallel ranged requests gave 12.6 MB/s. The setup script uses
`hf_transfer` for the same reason.

## Follow-up: Qwen3-TTS through vLLM-Omni

The user chose Qwen3-TTS-1.7B-CustomVoice with the Serena voice. vLLM-Omni 0.30
serves Qwen3-TTS as a two-stage pipeline (talker → code2wav) with shared-memory
chunk streaming and CUDA graphs, through an OpenAI-compatible API.

- **Versions:** vLLM-Omni must match vLLM's major/minor release. 0.30.0 with
  vLLM 0.31 fails to import, so the install pins `vllm==0.30.*`. It needs
  transformers 5.14, so it has its own venv, separate from qwen-asr.
- **Runner:** the packaged recipe defaults to the experimental Model Runner V2,
  which failed on H20 with `assert isinstance(model, SupportsMRoPE)`. The
  documented opt-out is `model_runner: v1` via `--omni --deploy-config`.
- **First start:** it took about 400 s, compiling CUDA graphs.
- **Measured, streamed PCM:** RTF 0.09; first audio 0.03 s when warm and 0.59 s
  on the first request. A Qwen3-ASR round trip transcribed five test sentences
  (zh/en) exactly.
- **Hub:** `OpenAISpeechClient` takes TTS precedence over the Hub voice service
  and falls back to it and then to Kokoro.
- **Setup script:** verified start → TTS 200 in 0.73 s → stop on spare GPUs,
  which freed all GPU memory.

A test Chat whose companion model (`ark/seed-evolving`, about 10 s to first
token) had over 24 k characters of companion history spent each turn waiting on
compaction before answering. Compaction should not block a spoken reply. That is
a separate follow-up, not part of this TTS change.

## Follow-up: designed and cloned voices (2026-11-11)

The user wanted a voice in the style of a game character. Collecting that
character's voice-actor audio for cloning was declined. Instead, Qwen3-TTS
VoiceDesign generated five original voices from written style descriptions,
and the user kept two (C, D). Each got a 10 s designed reference clip. All six
takes were checked word for word by Qwen3-ASR. Qwen3-TTS Base (vLLM-Omni, about
0.5 s per sentence) speaks new text in those voices.

D's Chinese-only reference drifted on English, which the user reported by ear.
A 3D-Speaker embedding scored it 0.04 against about 0.9 for Chinese. Changing
the language parameter, x-vector-only mode and a bilingual reference did not
fix the occasional drift (over 5 runs, minimums 0.13–0.52). Per-sentence check
and regenerate did: 4/20 to 0/20 drifted on D English, with no retries on C or
on Chinese. Through the Hub engine, 5 drifts were caught and regenerated in a
20-sentence run. The browser selector was verified in Chromium: three options,
selection sent over the WebSocket, and persistence across reload.
