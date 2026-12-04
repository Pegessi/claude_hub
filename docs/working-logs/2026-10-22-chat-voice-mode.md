# 2026-10-22 Chat voice mode

## Goal

Add an optional, default-off voice mode to each Chat. The user's device only
captures and plays audio. The Hub host runs local, efficient speech recognition
and synthesis. A voice companion talks with the user about progress, and the
Chat's existing agent keeps doing the work.

## Decisions

- **Speech stack:** sherpa-onnx with Silero VAD, SenseVoice-small int8 and Kokoro
  multi-lang v1.0. It is one pip package with no torch dependency, runs on CPU
  and covers zh/en for both recognition and synthesis. faster-whisper (larger,
  slower for zh) and GPU-only TTS stacks were not needed. On the host, ASR took
  0.17 s for 5.7 s of audio and TTS ran at RTF 0.3–0.35 with 4 threads.
- **Companion:** one streaming LLM call per reply, not a hidden helper Chat tab.
  Hub had no direct LLM client, and a helper tab adds seconds per turn. Credentials
  come from the tab's Claude launch env; the default is the tab's `HAIKU` model.
- **Relay:** a trailing `[[RELAY]]` text directive instead of tool use. This
  keeps one round trip and lets speech stream before the directive. Relays go
  through the Chat message inbox, so delivery waits for an idle agent and reuses
  its durability and receipts.
- **Activity digest:** the companion reads the newest stream JSONL bytes directly,
  about 3 ms per poll, instead of `count()`/full scans. Running state is polled
  every 3 s for turn-completion announcements.
- **Audio transport:** raw PCM16 over WebSocket in both directions. This avoids
  ffmpeg, which the host lacks, and browser codec differences.

## Independent review fixes

- **WebSocket auth:** the terminal-style local-network bypass has no Origin
  check, and the Vite proxy and tunnels make Origin and Host differ, so an
  Origin check was not workable. The WebSocket now requires a single-use ticket
  from an authenticated same-origin POST instead.
- **Session robustness:** cancelling `run()` while a reply is in flight now ends
  it; `asyncio.wait` replaced the swallowed `await`. Failures before the LLM
  call are reported and the session continues.
- **Barge-in:** only speech is cut. The client also cuts locally buffered audio.
- **Bounds:** pending inputs are bounded, oversized frames are dropped, and
  `tab_id` is validated before reading `launch_env`.
- **Splitter:** only `[[RELAY]]` enters control mode; partial markers are held
  back; punctuation-only sentences are skipped. Interrupted replies record
  that nothing was relayed.
- **Frontend start/stop:** races use a generation counter, and each start
  releases only its own resources.

## Verification

- `pytest tests/test_voice_mode.py`: splitting, digest, tail reader, endpoint
  resolution, Anthropic/OpenAI SSE parsing, companion history, session relay,
  barge-in, relay failure, filler and turn announcements, and status/WebSocket
  routes with fakes. It also runs a real-model TTS → VAD → ASR round trip.
- A live isolated backend (`CLAUDE_HUB_HOME`, `tmux -L ch-voice-mode`, port 18473)
  ran a real Claude Chat tab against `claude-haiku-5-5`:
  - spoken question → transcript → accurate progress answer, first audio after 2.7 s;
  - spoken approval → relay queued → delivered to the worker → worker turn;
  - worker turn finished → spontaneous spoken update.
- Chromium with a fake microphone WAV on the worktree dev server (desktop and
  390 px mobile): toggle closed by default, panel transcript/reply, relayed
  message rendered as "Hub message · voice companion", and close removes the panel.

## Residual risks

- Time to first speech is dominated by the remote LLM's time to first token, 2–5 s
  through the provider proxy. A local OpenAI-compatible endpoint is supported but
  was not deployed here.
- Echo cancellation quality depends on the device. Half-duplex is available via
  the "Interrupt by voice" toggle.
- Real phone hardware and Safari were not tested. iOS requires HTTPS and a user
  gesture, and the toggle click satisfies the latter.
