# Chat Conversation Open: Tail-First Hydration and Tab-List Scans

Date: 2026-12-11

## Problem Summary

Opening a long Chat conversation was slow even though every byte of it was already indexed in SQLite.

1. **Cold open walked the transcript forward.** `useAgentStream` hydrated with
   `GET .../stream/events?view=conversation&since_sequence=-1&limit=5000&compact=true` and repeated
   that request until `has_more` was false, setting `historyReady` only after the last page. Nothing
   painted in the meantime, so the reader watched "Loading conversation…" for the whole walk.
   Measured on the production state (`storage.sqlite3`: 2,592 streams, 4.9M `stream_events`, 3.0 GB)
   the largest conversation needed **35 round trips, 4.4 s of server time and 96.7 MB** of raw
   projection before the first turn appeared.
2. **No way to ask for the newest events.** `ConversationHistoryIndex.conversation_page` only scanned
   ascending, so "the tail of the conversation" was reachable only by walking everything before it.
3. **Tab list scanned quadratically.** `TTYDManager.list_tabs` tested every runtime record against the
   saved `_tab_order` **list** (`process.tab_id not in self._tab_order`). With 2,600 tabs that is ~6.7M
   string comparisons per call on the endpoint the sidebar polls (31 ms of pure scan for a 137-tab
   response).
4. **Sidebar pin filtering materialised every tab schema.** `_valid_pinnable_tab_ids` built two full
   `TerminalTab` lists (2,600 models, including all 2,463 archived tabs) to read four identity fields,
   on `GET /api/tabs/sidebar-preferences`, which answers with a 137-byte payload.

## Changes

### 1. Backward (tail-first) conversation paging

- **`backend/claude_hub/services/agent_stream/history.py`**: `ConversationHistoryIndex` now has one
  `_conversation_slice` implementation with an explicit direction.
  - `conversation_page(path, since, limit)` keeps the forward contract byte-for-byte (same
    visibility/replay projection, same `tool_call_completed` → `tool_call_started` lookup, same
    `history_details` bound of `next_sequence`).
  - `conversation_tail_page(path, before, limit)` walks `ORDER BY sequence DESC` from the tail (or from
    `before`), collecting visible events and then reversing into transcript order. It keeps consuming
    the oldest turn it touched so a page never ends mid-turn, bounded by `limit * 2` so one pathological
    turn cannot turn a bounded request into a whole-transcript response.
  - Descriptors for a backward page aggregate to the stream tail, so a turn split across two pages keeps
    one stable descriptor instead of retiring and refetching its folded detail.
- **`backend/claude_hub/services/agent_stream/store.py`**: `read_conversation_tail` (asyncio-guarded,
  off-loop via `_complete_io`, compact folding extracted into `_compact_page` and shared with the
  forward read). A legacy JSONL that never imported is the one case where an empty projection is not the
  truth, so the read runs the one-time import first when the logical file exists.
- **`backend/claude_hub/models/agent_stream.py`**: `AgentStreamEventPage` gains additive
  `has_older: bool = False` and `previous_sequence: int = -1`. On a backward page `events` stay
  ascending, `next_sequence` is the stream tail (a safe live resume cursor) and `previous_sequence` is
  the exclusive `before_sequence` for the next older page.
- **`backend/claude_hub/api/routes/agent_stream/{observation,bindings}.py`,
  `backend/claude_hub/api/agent_stream.py`**: `direction=forward|backward` and `before_sequence` query
  parameters on both `/tabs/{id}/stream/events` and `/sessions/{id}/stream/events`. Backward requires
  `view=conversation` (HTTP 400 otherwise) and reads durable history without probing capabilities or
  starting a tailer, so opening an archived or not-yet-started conversation does not depend on a provider.

### 2. Tab list and sidebar pins

- **`backend/claude_hub/services/terminal_runtime/manager/tabs.py`**: `list_tabs` builds the membership
  set once instead of probing the saved-order list per record. Output order and content are unchanged.
- **`backend/claude_hub/api/tabs.py`**: `_valid_pinnable_tab_ids` reads the runtime process records
  (four fields) instead of materialising `TerminalTab` schemas for every live and archived tab.

### 3. Measurement harnesses

- **`backend/scripts/profile_conversation_load.py`**: profiles a real `storage.sqlite3` strictly through
  a `mode=ro` URI (the projection's connection factory is redirected to the read-only handle) and reports
  the legacy forward walk against one backward tail page. `--export DIR` writes the exact JSON pages both
  client strategies request, plus each page's server time, into a temporary directory for the frontend
  benchmark. No transcript data is committed.
- **`frontend/scripts/bench_chat_hydration.mjs`**: replays those pages through both client strategies
  (serial request waterfall, JSON parse, array append) and through the real
  `IncrementalTimelineReducer` + `selectTimelineWindow`, reporting time-to-first-paint and render cost.

## Measurements

Production state, largest conversation (255,334 durable rows, 170,232 visible events):

| | legacy forward walk | tail-first page |
|---|---|---|
| round trips | 35 | 1 |
| server time | 4,415 ms | 19 ms |
| payload (raw projection) | 96.72 MB | 0.73 MB |
| events returned | 170,232 | 848 |

Client-side replay of the same payloads (`frontend/scripts/bench_chat_hydration.mjs`, compacted pages as
the client requests them):

| | legacy | tail-first |
|---|---|---|
| round trips | 35 | 1 |
| payload | 12.87 MB | 0.24 MB |
| JSON parse | 29 ms | 0 ms |
| time to first paint (server + parse) | 3,786 ms | 24 ms |
| turns produced / rendered | 876 / 40 | 14 / 14 |
| timeline reduce | 9.1 ms | 0.1 ms |

Aggregate over the four conversations with the most visible events:

| durable rows | legacy cold open | tail page | speed-up |
|---|---|---|---|
| 255,334 | 4,292 ms, 35 trips, 96.72 MB | 20 ms, 0.73 MB | 219x |
| 95,690 | 1,617 ms, 6 trips, 21.90 MB | 42 ms, 0.74 MB | 38.6x |
| 47,281 | 1,303 ms, 6 trips, 14.91 MB | 35 ms, 0.53 MB | 37.6x |
| 36,064 | 718 ms, 5 trips, 11.94 MB | 48 ms, 0.70 MB | 15.0x |

Tab list (`GET /api/tabs`, 137 live tabs, `_tab_order` holding 2,600 ids): `list_tabs` 31.0 ms → 1.6 ms
with identical output order and content. `GET /api/tabs/sidebar-preferences` no longer builds 2,600
`TerminalTab` models (2,463-tab archived projection measured at 19.7 ms per call) and now reads four
fields per runtime record.

## Validation

- `backend/.venv/bin/python -m pytest tests/test_agent_stream_history.py tests/test_tabs.py -q` pass.
- New tests: backward page is transcript-ordered and keeps the oldest turn whole; walking backward
  partitions the same visible events as walking forward (no duplicate, no hole); an empty stream reports
  `-1`; compact folding matches the forward read; the HTTP contract for `direction=backward` returns
  `has_older`/`previous_sequence`/`next_sequence` and does not start a provider; `direction=backward`
  without the conversation view is a 400.
- `./scripts/verify.sh backend-format`, `backend-types` clean.
- Independent read-only review of the backend diff (see the task report for findings and fixes).

## Review findings and fixes

An independent read-only review of the backend diff found one blocking defect and one bounded-work defect in
the first version of the backward scan. Both are fixed and covered by regression tests that fail when the fix is
reverted:

1. **Order-dependent visibility memo (blocking).** The `(turn_id, tool_call_id)` memos that let a
   `tool_call_completed` reuse a `tool_call_started` row's verdict are only sound on an ascending scan. Walking
   descending, a later start that reuses an id answered for an earlier completion, which leaked a hidden process
   completion into the transcript (`[0,1,2,3]` instead of `[0,2,3]`) or dropped a visible one. A backward slice
   now always resolves the start through the `stream_identity` index.
2. **Unbounded bookkeeping on hidden-heavy tails.** The per-page turn and attribution caps were gated on
   `len(events) >= limit`, so a stretch of invisible rows never tripped them and the scan reached the beginning of
   the stream. Both caps now apply in the backward direction too.
3. `before_sequence` without `direction=backward` is rejected with HTTP 400 instead of being silently ignored,
   and the new query parameters use plain Python defaults so direct handler calls (tests, internal callers) see
   real values rather than FastAPI `Query` objects.

A second independent review of the client half found six issues, all fixed:

1. **`Fork from here` forked the wrong turn (blocking).** `ordinal` is the index inside the loaded slice, which only
   equals the conversation-wide ordinal once the whole transcript is hydrated. The button now sends the provider
   `turn_id` and the Hub resolves it against the durable stream (`ForkTabRequest.turn_id`); a turn without an id
   only offers the action once older history is fully loaded.
2. **Older pages could interleave with an expanded turn detail (blocking).** A detail read owns a whole
   `first_sequence..last_sequence` range, including rows below the backward cursor. Older pages now skip sequences
   inside a loaded range and the merged transcript is ordered as a whole instead of by batch.
3. **An empty newest page opened an empty chat.** A turn dense with hidden rows can fill a whole page. Cold start
   now walks back a bounded number of times (as `loadOlderHistory` already did) before declaring the chat empty.
4. **`Latest` could be clobbered by an in-flight older page.** `loadEarlierTurns` now yields when the reader
   re-armed the tail while the page was loading.
5. **SSE reconnect could storm.** A greeting from a connection that died immediately refreshed the backoff budget,
   so a restarting server was retried every second forever. The budget now refreshes only after a connection has
   actually stayed up (10 s).
6. **An unhydrated surface was cached as empty history.** `stop()` caches only when history was hydrated, so a tab
   switch during a cold fetch no longer makes the next visit flash an empty transcript.

A review of the reworked branch found two further data-loss paths and two smaller costs, all fixed with regression
tests that fail when the fix is reverted:

1. **Cold-start recovery could skip live events (blocking).** A bounded backward page reports the stream tail at *its*
   read time, which can sit above events appended since the first tail page. The recovery loop adopted that value as
   the live cursor (through `applyCompactedHistoryPage` and `since = latest.next_sequence`), so `/wait` and SSE would
   never deliver those events. Only the unbounded tail page now supplies the cursor; recovery pages contribute their
   events, descriptors and attribution without touching it.
2. **Interleaved turns were dropped when filtering an expanded detail (blocking).** A detail read returns only rows of
   the turn it names, yet the older-page filter excluded every sequence in `first_sequence..last_sequence`. Rows of
   other turns, and turn-less rows, inside that span are now kept (`turn_id` is part of the range).
3. **`_read_conversation_tail_page` probed before reading**, opening a second connection on every backward page of a
   stream that retains its legacy JSONL. It now reads first and imports only when the projection is empty.
4. The profiling harness docstring no longer names a machine-specific home directory.

A third review round found one more consequence of the descriptor bound, fixed the same way it was found — with a
regression test proven to fail on the old code:

- **A bounded page could widen a descriptor above the scanned cursor (blocking).** The server bounds every backward
  turn descriptor by the stream tail at *its own* read time (measured: cursor 13 while the bounded page reported
  `last_sequence` 15 after two live appends). Recording that verbatim made `loadHistoryDetail` fetch and insert
  sequences `/wait` was about to deliver — duplicating text, errors and statuses — and retired an already loaded live
  turn back into a lazy fold. Bounded pages now go through `recordBackwardHistoryDetails(details, scannedCursor)`,
  which clamps a newly discovered turn to the cursor (skipping it entirely when it starts above it) and leaves an
  already known turn untouched. Widening a known turn was tried and is wrong: rewriting its descriptor invalidates an
  in-flight `loadHistoryDetail` read, whose completion guards then bail out while the request is already deleted, so the
  entry stays at `status: 'loading'` for good and the folded process can never be opened again. Nothing is lost by
  leaving it alone — the descriptor already carries the turn's true first sequence, and the live suffix above the
  cursor arrives with its own events. A late round also aligned `ManagerHost.fork_tab` with the mixin that implements
  it by declaring the optional `turn_id`.

## Known follow-ups

- `GET /api/workspaces` takes ~1.0 s for an 8.6 KB payload and `GET /api/workspaces/sessions` returns
  5.3 MB (capped at 1,000 rows of 6,768 sessions). Both live in `services/workspace_manager/`, which is
  owned by another task in this round, so they are intentionally untouched here.
- `GET /api/tabs/archived` still ships 2.6 MB (2,463 tabs with full `env`). The archived panel is not on
  the conversation-open path; trimming it needs a projection contract for its consumers.
- `tests/test_ci_health.py` fails in this session only because ambient `FORCE_COLOR=3` colorises the
  inner pytest run; it reproduces identically at base `eaa8f6c73` and passes with `NO_COLOR=1`.
