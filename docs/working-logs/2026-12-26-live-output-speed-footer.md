# Working Log: Live Writing Speed in the Chat Footer

Date: 2026-12-26
Branch: `feat/events-so-far-tok-s-93e03615`
Base: `d2ebaed48` (`main`)

## Goal

The live footer of a Chat turn already reported what the agent is doing
(`Working · Thinking 0:12`) and how much it has done
(`2 commands · 1 failed · 23 events so far`). The user asked for the model's
current writing speed right after `so far`, so a long Thinking or streaming reply
shows whether the model is producing 5 or 50 tokens per second.

## Where the number can come from

Checked every producer before choosing a method:

- **Frontend events.** `AgentStreamEvent` (`frontend/src/types/agentSessions.ts`)
  carries `stream_sequence`, `turn_id`, `type`, `payload` and `created_at`. Only
  `text_delta` and `thinking_delta` carry generated text (`payload.text`); the
  reducer appends both (`frontend/src/features/chat/timeline/reducer.ts`).
- **Providers.** Claude, Codex, Cursor, TraeX, MASO and Antigravity all emit those
  two delta types (normalizers under `backend/claude_hub/services/agent_stream/`),
  and the backend coalesces them within a 60ms window before fan-out
  (`coalescer.py`), so the browser sees a bounded arrival rate.
- **Token counters.** `payload["usage"]` is stamped only on `turn_completed`
  (`services/agent_stream/runtime/native_consumer.py`), and the timing/usage
  reports are computed after the fact. There is no real-time `output_tokens`
  delta on any of the six providers, so a live figure has to be estimated from
  the arrived text — which is why the footer prints `~48 tok/s` and explains
  itself in a hover tooltip.

## Method

`frontend/src/features/chat/worklog/outputRate.ts`:

- **Estimate.** One token per CJK character (`0x1100`–`0x3ffff` blocks, fullwidth
  forms included) and one token per four other characters. The result stays
  fractional: rounding every 1–2 character delta up would quadruple a
  character-by-character provider. Reference checks in the tests keep English
  prose, a Chinese sentence and a line of code within a tokenizer's range.
- **Window.** `OUTPUT_RATE_WINDOW_MS = 4000` of *provider* time, with samples
  stamped from `event.created_at` and never from the moment the browser received
  them. This is the guard the task asked for: a hydration replay, a refresh or a
  tab switch back-fills a whole turn at one instant, and arrival-time stamping
  would print that batch as a burst of thousands of tokens per second.
- **Deltas older than the window are dropped on arrival**, so a replayed minute
  cannot grow the tracker and a refreshed page showing a finished turn prints
  nothing.
- **Samples closer than 120ms share one entry.** Comparing against the sample's
  own start (not the previous delta's time) is what keeps the folding from
  swallowing an unbroken stream: the first implementation advanced the merged
  timestamp and would have folded every delta of a turn into a single sample.
- **Averaging span** is `clamp(now - runStart, 1500ms, 4000ms)`: the floor stops
  a first burst from printing an impossible number and the cap stops a long
  silence from dividing a slow model into a wrong answer. A run restarts only
  when the window is *empty* — the first delta, or the first delta after a gap
  that trimmed everything — never merely because time passed (see the rework
  note below).
- **Hide rules.** Nothing when no sample is inside the window, when fewer than
  1 token/s would be shown (never `~0 tok/s`), when the clock or a timestamp is
  unusable, or when the span is not finite. Future-stamped samples (a server
  clock ahead of the browser) are clamped to "now" so the reading stays finite.

## Wiring

- `useChatTimeline.accountObservedTurnEvents` (renamed from
  `countObservedTurnEvents`) keeps the existing per-turn `stream_sequence`
  de-dup mark and now also folds the delta text into an `OutputRateTracker`
  stored beside the count. Only the newest turn produces samples, a child
  thread's deltas are skipped (another model's pace), and the previous turn's
  samples are reset when the live turn changes. No new watcher and no second
  pass over `deps.events`.
- `turnOutputRate(turn, nowMs)` is the reader the footer receives through the
  pane owner. It returns `null` for a turn without a `turn_id` (the same
  limitation the event count has) and for a tracker with no windowed samples.
- `ChatTurnWorking.vue` computes the phrase from `turns` + `now`, so the
  existing one-second timer is what silences a quiet turn; the memoized turn
  list above is still never re-rendered for the tick. The phrase is hidden when
  `currentStep` reports a blocked turn (waiting for an answer or on a child
  thread), because a blocked turn is not writing.
- `parseServerTimestampMs` moved into `frontend/src/utils/duration.ts` and is
  shared with the polled runtime status: a serialized datetime without an offset
  must be read as UTC, or a fresh delta looks hours old.

## Rework round 1: two rate-calculation defects

The first independent review found two real defects in `outputRate.ts`. Both were
confirmed against the code before fixing, and each now has a regression test that
fails on the old implementation.

1. **P0, the four-second sawtooth.** `record()` reset `runStartMs` whenever a
   delta arrived more than `OUTPUT_RATE_WINDOW_MS` after the run started — which
   every continuous stream satisfies. `rate()` then divided the four seconds of
   tokens still retained by the 1.5s floor, so a steady 50 tok/s stream read
   **136.7 tok/s** at `+4200ms` (2.73x), decayed back to 50 over the next 2.5s,
   and spiked again at the next window boundary. The earlier tests read at
   exactly `+4000ms` — just before the first reset — and so never saw it.
   Fix: the run restarts only when the trim leaves no sample inside the window
   (a genuine gap) or when an out-of-order delta lands before the run start.
   `frontend/tests/outputRate.test.mjs` now reads a ten-second steady stream at
   `+4200`, `+5000`, `+8200` and `+10000ms` and requires ~50 tok/s at each.
2. **P1, compacted history counted as one instant.** Server-side
   `compact_history_events` (`services/agent_stream/store.py`) folds adjacent
   text/thinking deltas into one payload, concatenating `text` and bumping
   `_history_chunk_count`, and keeps the *first* event's `created_at`. Hydration
   with `compact=true`, tab catch-up and `loadHistoryDetail` therefore deliver a
   whole run of writing stamped at a single instant: a spike while that stamp is
   fresh, a cliff once it ages out 200ms later. The reducer already special-cases
   `_history_chunk_count > 1` (`timeline/reducer.ts`), so the rate now excludes
   those records too (`outputRateText`), with unit coverage in
   `frontend/tests/outputRate.test.mjs` and a pane-level assertion in
   `frontend/tests/chatFeatureLifecycle.test.mjs` that an 800-character compacted
   record does not move the reading.

## Verification

`frontend-lint`, `frontend-types`, `frontend-tests` (1814 passing, zero skipped)
and `frontend-build` are green. The new coverage lives in
`frontend/tests/outputRate.test.mjs`, `frontend/tests/chatTurnWorkingRate.test.mjs`
and the pane-level case in `frontend/tests/chatFeatureLifecycle.test.mjs`.
`docs` and `checkout-safety` also run green.

## Known limits

- The figure is an estimate: a provider whose tokenizer disagrees with "1 CJK
  character / 4 other characters" will read a few percent off, which is why the
  tilde and the tooltip are always present.
- Tabs whose stream arrives without `turn_id` (legacy provider records) show no
  speed, exactly as they show no event count.
- Browser-mock scenarios were updated for the new owner member but are explicit
  only (`verify.sh browser-mocks`), so they were not executed here.
