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
| patrol tick as the monitor ran it | 1,594 ms of unbroken event-loop time |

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
  falls back to the authoritative `write_document`. Rollback semantics are
  unchanged: the transaction either commits the whole intent or leaves the
  previous document intact.
- **The full write remains the contract for shared containers.** Callers that
  mutate `inbox.questions`, callback replay state or a workspace index still use
  `write_document`; `ChatMessageInbox._save()` without `dirty` keeps that path,
  so `question_answers.py` and other external callers needed no change.
- **An unchanged parking reason is not new durable state.** `_change` compares
  the material fields before writing. A re-probe of the same waiting reason
  keeps `updated_at` (timeouts must keep measuring real progress) and records
  the envelope in `_pending` so an in-place counter the caller just adjusted is
  flushed by the next material commit instead of being lost.
- **Terminal receipts stay, their payload does not.** A tombstone is what stops
  an old `call_id` from being replayed, so rows are never deleted; expired
  receipts drop `turn_metadata`, `status_url`, `label` and `error` and keep only
  the replay-guard identity. Retention also reuses one clock snapshot per pass
  instead of calling `utc_now()` per envelope.
- **Patrol saves become record saves.** Session status refresh, Task liveness
  claims, lifecycle marks, attention notices and report reconciliation each know
  the records they touched. `monitoring/slices.save_workspace_rows` writes those
  rows and appends mailbox events that were created with `persist=False`;
  waiters are woken only after the commit. The derived Markdown snapshot is
  rebuilt by a whole-state commit at least every 60 s, which also re-syncs any
  record a row write could not express.
- **The background monitor keeps its isolation contract.** `_refresh_one_session_status`
  persists its own observation row and returns `False` (nothing left to save),
  so the monitor loop's `phase=save_state` step no longer rewrites a board for a
  status sample. `True` is still reserved for a whole-state fallback.

## Measurement after the change

Same fixtures, same harness, three runs per mode on one event loop with a 5 ms
heartbeat and wall-clock HTTP clients:

| metric | before | after |
| --- | --- | --- |
| one patrol tick (p50) | 1,594 ms | 6.9 ms |
| one patrol tick (max) | 1,634 ms | 630 ms (one cadence commit per 60 s) |
| event-loop stall (max) | 1,630 ms | 7 ms steady, 630 ms at the cadence commit |
| `/health` p99 | 1,509 ms | 0.74 ms |
| session-list p99 | 1,514 ms | 0.73 ms |
| inbox waiting retry | 273 ms | 0 ms (no write) |
| inbox real transition | 273 ms | ~5 ms |
| inbox appended envelope | 265 ms | 17 ms |
| inbox authoritative full commit | 265 ms | 85 ms |
| inbox cold restore | 698 ms | 364 ms |

An 80-second after-run (16 ticks) shows the shape of the steady state: thirteen
ticks at 6.3–7.0 ms, two at ~64 ms (first-call and GC outliers) and one 630 ms
whole-state commit when the derived snapshot aged past 60 s — about 1% of one
core instead of roughly a third.

## Verification

- `./scripts/verify.sh all` (9/9 gates) plus focused suites for the inbox,
  storage, liveness, lifecycle notices, monitor isolation and workspace slices.
- New regression tests assert the properties that matter rather than timings:
  an unchanged retry writes nothing and keeps `updated_at`; one transition
  changes exactly one stored row; the serialization counter for one row commit
  stays under ten calls while a full dump exceeds the record count; expired
  tombstones compact; a failed slice rolls memory back and fails closed; a row
  merge that cannot be expressed falls back to the full write; workspace row
  commits leave other records byte-identical and append only the uncommitted
  mailbox tail.
- The live `storage.sqlite3` was only ever opened with `mode=ro`; every write in
  this work ran against `/tmp` copies.

## Residual risks

- A row commit reads and re-packs the document layout each time (35 KB for the
  inbox, 110 KB per board). That is the remaining per-commit cost (~1–2 ms) and
  the price of not re-serializing the rows.
- `updated_at` on a parked intent no longer advances with each retry. Timeout
  fences therefore measure the last material change; the same-shaped
  `attempts` counter is preserved through `_pending`.
- The derived workspace snapshot can lag up to 60 s behind a row commit. It is a
  cache (its header carries the source hash and a freshness note) and the next
  whole-state commit rewrites it.
- The monitor loop's own `phase=save_state` remains in `_workspaces.py`; it now
  only fires on the rare whole-state fallback. Moving the remaining
  `_persistence.py` whole-state builders to row scope is follow-up work outside
  this task's scope.
