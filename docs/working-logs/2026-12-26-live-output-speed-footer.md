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
  a first burst from printing an impossible number, the cap stops a long silence
  from dividing a slow model into a wrong answer, and a gap longer than the
  window starts a new run so a resumed burst is measured on its own.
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
