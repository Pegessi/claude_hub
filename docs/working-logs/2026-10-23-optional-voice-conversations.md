# 2026-10-23 Optional voice conversations

## Accepted behavior

Dot receives original speech/text in its existing native conversation. Ordinary
Chats default to direct mode and can opt into a separate companion. Opening the
panel, enabling the microphone and enabling playback are independent actions.
Companion text interaction works without audio; closing releases its runtime while
retaining its journal. No companion is started for every Chat.

## Implementation

- Reuse the ordinary Chat inbox for both direct input and companion relays. Dot's
  system turn yields only after durable enqueue. Queued, waiting and completed
  remain distinct; approval/Steer/Goal controls stay in Chat.
- Keep companion dialogue, structured relay receipts and the worker cursor in a
  private SQLite journal. Persist catch-up pages before advancing their cursor;
  recent snapshots cannot skip intervening events. Stable prompts and incremental
  updates avoid rebuilding context. Threshold compaction preserves original rows,
  with one bounded lookup when the model needs omitted details.
- A transcript is display text, not an acceptance receipt. Clear drafts only after
  inbox/journal persistence. Preserve unconfirmed input without automatic replay.
- Stream sentences independently from native TTS. Model truncation cannot execute
  relay, TTS failure cannot suppress delivery, and failed/uncertain replay receipts
  cannot become successful delivery claims.
- Native speech inference has an asynchronous gate and cancellation joins its
  thread. Cancelled waiters never start native work. ASGI disconnect cleanup is
  shielded until owned tasks release resources.
- Playback interruption increments an epoch. Check it under the PCM send lock,
  and bind every sentence of a direct answer to its original epoch. The resulting
  ordered stop acknowledgment allows subsequent filler/waiting feedback to play.
- Frontend lifecycle uses generation checks, one audio owner across split panes,
  bounded audio queues and explicit media-track cleanup. A recent self-initiated
  reconnect retries a busy connection slot for at most 30 seconds while the old
  native operation finishes; it never resends user input.
- Edit-resend can reuse event numbers and rewrite an inode before its size grows
  beyond the old file. Validate raw event fingerprints around each read, persist
  cursor and fingerprint atomically, and discard stale read offsets on mismatch.
  Rebuild worker context with explicit invalidation of old worker claims. Direct
  mode deduplicates retained answers while reading new replacement answers.
  Relay validation covers the actual tail evidence used during generation.

## Review and evidence

An independent reviewer performed multiple iterations and reproduced delivery,
context and cancellation races with isolated probes. The fixes have focused
behavior tests, including actual ASGI WebSocket shutdown with blocked ASR/TTS
threads and deterministic send-lock/interrupt interleavings.

Validation artifacts are retained in the task worktrees under `.artifacts`:

- `voice-v2/verify-all.log`: standard repository checks, backend/frontend suites.
- `voice-v2/verify-final-all.log`: repeat with the exact declared tool versions.
- `voice-v2/verify-delivery-all.log`: final strict full run on source candidate
  `6c011727d7c56816f198bf71bac6d0f9c08e3a9e`. All standard checks passed:
  backend **5,250 passed, 11 skipped**, frontend **1,153 passed**; formatting,
  types and production build passed. The independent reviewer approved that
  exact source candidate and independently passed all five real-store rewrite
  tests. Feature base: `3e8e343`.
- `voice-v2/rewrite-focused-final.log`: focused history, delivery and lifecycle
  checks, including history edits during companion generation.
- `voice-v2/live-report.json`: seven direct native-provider turns; companion closed
  through six subsequent worker turns, then reopened and recalled the original
  release name, port and no-restart constraint. Reopening took 2.45 seconds for
  that small conversation; this is not a guarantee for arbitrary history sizes.
- `voice-v2/audio-report.json`: real local synthesis → PCM → VAD/ASR → real model
  → TTS, with a recognized question and the correct spoken release name.
- The UI worker's real-browser report covers durable acknowledgment, real
  AudioWorklet PCM transport using a silent fake microphone, track shutdown,
  history reopening and desktop/mobile layouts. The mocked browser gate also
  covers permission rejection, split panes, rapid reconnect and playback ACKs.
- The memory worker seeded 14 dialogue rounds plus six worker updates, then made
  two successful real model calls for compression and recovery. Context fell
  from 32,921 to 10,388 characters; the recovered answer retained the initial four
  constraints and original journal row. Compression took 11.79 seconds and the
  recovery answer 4.06 seconds. This was seeded-history validation, not fourteen
  interactive model turns. An earlier request failed and retained its source.

The all-browser run passed 15 of 16 scenarios. The unrelated image-quality
scenario timed out opening an external HTML-preview link at
`browser_chat_image_quality.py:895`; an unchanged pre-revision frontend reproduced
that exact failure with the same toolchain. No unrelated image code was changed.

One additional native-provider response remained accepted beyond a 90-second
browser deadline. Its receipt was retained and the request was not replayed.
Real phone microphones, echo cancellation and Safari remain device-acceptance
work. First attachment to a very long Chat can still require multiple summary
calls; persisted memory avoids repeating that entire catch-up on every reopening.

The shared Hub and main branch were not restarted or modified. Isolated test
services and browsers were stopped; ports 18473, 15474, 5298 and 5299 were checked
closed, and the task's dedicated tmux server was stopped. The local source
branch has no existing remote PR; its base contains unpublished integration
commits, so delivery identifies the feature base and candidate explicitly.
