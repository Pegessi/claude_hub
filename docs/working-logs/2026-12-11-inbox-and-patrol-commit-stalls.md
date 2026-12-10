# Inbox and patrol commits: why one state touch cost a whole-document rewrite

Date: 2026-12-11
Task: 274c7b20-6cf8-4973-88f0-c4972d13e5e8

## Problem

On the primary Hub (:8173), `/health` took 9.8 s and the session list more than
16 s at 02:00 while the Python main thread held 100% of one CPU core. Eight
stack samples split between two writers:

1. `ChatMessageInbox._save()` – called from `_change()` on every inbox state
   touch, including pump retries that re-reported an unchanged waiting reason.
2. Workspace background patrol – `workspaces/*/state.json` persistence for two
   boards of 8,533 and 8,958 rows.

Both wrote the same way: build the entire document in memory, serialize it,
parse it back, and diff every row against SQLite.

## Measurement before the change

Reproduced on an isolated copy of `/home/tiger/.claude_hub/storage.sqlite3`
(opened read-only, exported into `/tmp`), with the production row shapes
(5,867 inbox envelopes, 16.4 MB of row JSON; workspace board of 8,533 rows):

| operation | cost |
| --- | --- |
| `ChatMessageInbox.__init__` (cold restore) | 698 ms |
| inbox `_save()` | 265 ms (`_dump()` 138 + `json.loads` 67 + `write_document` 56) |
| inbox `_change()` on an unchanged waiting retry | 273 ms |
| workspace `_save_workspace_state` (one board) | ~630 ms |
| patrol tick as the monitor ran it | 2.1 s of unbroken event-loop time (six inbox rewrites + one board rewrite) |

Live churn sampled read-only over 60 s: `chat_messages.json` changed four rows
every five seconds even while the board was otherwise idle, i.e. one full-inbox
rewrite per retry, per parked tab.

## Design decisions

- **Row-scoped commits live in storage, not in the callers.** `local_storage`
  gained `write_document_slice(replace, items, append)`. It opens one
  `BEGIN IMMEDIATE` transaction, re-uses the stored layout for untouched fields,
  addresses list/dict records by the identity a full write would have used
  (`id` when present, else position), appends new records, drops stale rows of
  replaced fields, and skips rows whose bytes already match their stored digest.
  Any shape it cannot express raises `DocumentNotSliceable`, and the caller
  falls back to the authoritative `write_document`; that includes replacing a
  field while also merging rows into it, and appending onto a list whose stored
  length moved since the caller probed it. One field may be updated in place
  *and* appended to in the same merge — those rows are disjoint by construction,
  so an admission that flushes a parked retry stays a two-row write. Rollback
  semantics are unchanged: the transaction either commits the whole intent or
  leaves the previous document intact.
- **The full write remains the contract for shared containers.** Callers that
  mutate `inbox.questions`, callback replay state or a workspace index still use
  `write_document`; `ChatMessageInbox._save()` without `dirty` keeps that path,
  so `question_answers.py` and other external callers needed no change.
- **An unchanged parking reason is not new durable state.** `_change` skips the
  write only for a `waiting` re-probe with the same reason, and only while no
  shared container moved: a conversation pin that `_target` just changed marks
  the inbox dirty, so a retry can never hide it. Skipping keeps `updated_at`
  (timeouts must keep measuring real progress) and records the envelope in
  `_pending` so an in-place counter the caller just adjusted is flushed by the
  next material commit instead of being lost. Every other transition — including
  a terminal one that follows a question-state change made outside the inbox —
  still commits.
- **Terminal receipts stay, their payload does not.** A tombstone is what stops
  an old `call_id` from being replayed, so rows are never deleted; an expiring
  receipt is compacted in the same pass that expires it and keeps only its
  replay-guard identity. Coalesced `subagent_result` envelopes keep their nested
  `(call_id, fingerprint)` pairs, because those secondary ids are what
  `enqueue_subagent_result` compares against; their result bodies and labels go.
  Compaction stops after `RETENTION_ROWS_PER_PASS` rows so the first pass over a
  historical inbox cannot stall the loop, and retention reuses one clock snapshot
  per pass instead of calling `utc_now()` per envelope. A receipt that just
  expired is committed even when it had nothing left to compact, otherwise the
  expiry and its PII clearing would live only in memory and return after a
  restart.
- **Patrol saves become record saves.** Session status refresh, Task liveness
  claims, lifecycle marks, attention notices and report reconciliation each know
  the records they touched. `monitoring/slices.save_workspace_rows` writes those
  rows and appends mailbox events that were created with `persist=False`;
  waiters are woken only after the commit. The derived Markdown snapshot is
  rebuilt by the first patrol write after the cache aged past 60 s, which also
  re-syncs any record a row write could not express; a workspace that never
  writes never renders, and a failed rebuild backs off for 60 s instead of
  retrying on every row (an unwritable cache would otherwise turn each row write
  into a whole-state commit).
- **The background monitor keeps its isolation contract.** `_refresh_one_session_status`
  persists its own observation row and returns `False` (nothing left to save),
  so the monitor loop's `phase=save_state` step no longer rewrites a board for a
  status sample. `True` now means the observation could not be committed (the
  session's workspace is not owned by this manager), which is the only case the
  caller still has to save.

## Measurement after the change

Same fixtures, same harness, three runs per mode on one event loop with a 5 ms
heartbeat and wall-clock HTTP clients. The 130 s run (26 ticks) models what the
patrol actually did: four real terminal sessions observed, four parked Chat
retries and one real envelope transition per tick, so both modes cross the 60 s
snapshot cadence instead of hiding it.

| metric | before | after |
| --- | --- | --- |
| one patrol tick (p50) | 2,112 ms | 30.5 ms |
| one patrol tick (p99) | 2,538 ms | 696 ms (one cadence commit per 60 s) |
| event-loop stall (max) | 2,538 ms | 692 ms at the cadence commit, ~1 ms otherwise |
| `/health` p99 / max | 2,070 / 2,495 ms | 1.43 / 594 ms |
| session-list p99 / max | 2,065 / 2,501 ms | 1.50 / 599 ms |
| inbox waiting retry | 273 ms | 0 ms (no write) |
| inbox real transition | 273 ms | ~5 ms |
| inbox appended envelope | 265 ms | 17 ms |
| inbox authoritative full commit | 265 ms | 89 ms |
| inbox cold restore | 698 ms | 370 ms |

Per-tick steady state now alternates between ~29 ms (four session rows and the
parked retries) and ~88 ms (the tick that also carries the envelope transition);
the only tick above 100 ms is the 60 s whole-state commit. Before the change
every one of those ticks paid six whole-inbox rewrites plus a whole-board commit,
which is why a single tick blocked the loop for two seconds.

The "before" inbox rows come from the first export of the store (5,867
envelopes); the patrol rows come from the matched 26-tick runs on the refreshed
export (5,903 envelopes, 8,533-row board). The absolute full-commit cost varies
with how many rows the diff decides to rewrite (90–265 ms); what does not vary
is that it re-serializes and re-parses every envelope, which the row commit never
does.

## Verification

- `./scripts/verify.sh all` (9/9 gates) plus focused suites for the inbox,
  storage, liveness, lifecycle notices, monitor isolation and workspace slices.
- New regression tests assert the properties that matter rather than timings:
  an unchanged retry writes nothing and keeps `updated_at`; one transition
  changes exactly one stored row; the serialization counter for one row commit
  stays under ten calls while a full dump exceeds the record count; a failed
  slice rolls memory back and fails closed; a row merge that cannot be expressed
  (including a replaced field that is also merged, a moved tail, a removed
  envelope or an unlisted append) falls back to the full write, while an
  in-place update plus an append of one field stays row-scoped; workspace row commits leave
  other records byte-identical, append only the uncommitted mailbox tail and do
  not rewrite a board for an empty step; expired receipts compact in the expiry
  pass, keep the coalesced `subagent_result` replay guard, and never rewrite more
  than `RETENTION_ROWS_PER_PASS` rows per pass; a receipt that just expired is
  persisted even when it had nothing to compact and stays expired after a
  restart; a failed snapshot rebuild backs off instead of repeating.
- The live `storage.sqlite3` was only ever opened with `mode=ro`; every write in
  this work ran against `/tmp` copies.

## Residual risks

- A row commit reads and re-packs the document layout each time (35 KB for the
  inbox, 110 KB per board). That is the remaining per-commit cost (~1–2 ms) and
  the price of not re-serializing the rows.
- A status round commits one row per changed session rather than one batch per
  workspace. At the measured ~1.5 ms per row commit that is well inside the
  patrol budget, but batching would still cut a 40-session round by ~50 ms.
- `updated_at` on a parked intent no longer advances with each retry. Timeout
  fences therefore measure the last material change; the same-shaped
  `attempts` counter is preserved through `_pending`.
- The derived workspace snapshot only refreshes on patrol writes. It is a cache
  (its header carries the source hash and a freshness note) and a cold start
  rebuilds it from the stored state; a quiet workspace keeps its last snapshot.
- `callback_receipts` and `questions` are still rewritten whole on every commit.
  They are one row each today; pruning their expired entries is follow-up work.
- The monitor loop's own `phase=save_state` remains in `_workspaces.py`; it now
  only fires when an observation could not be committed. Moving the remaining
  `_persistence.py` whole-state builders to row scope is follow-up work outside
  this task's scope.
