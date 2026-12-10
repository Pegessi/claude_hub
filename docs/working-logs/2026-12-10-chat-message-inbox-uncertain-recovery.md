# Chat inbox: an ambiguous receipt no longer owns its tab's queue

## Symptom

One Hub message to an otherwise healthy native Chat tab stayed `uncertain`
while three later Hub messages stayed `queued` for more than an hour. The tab
had no turn in flight: two unrelated turns had already started and finished
after the stuck receipt, one of them running for 40 minutes. Nothing drained
until the receipts were dismissed by hand.

The user-visible effect is a silent queue: the composer shows one warning card
("Delivery uncertain") and three "Queued" cards that never advance, while the
Chat itself answers new turns normally.

## Durable evidence (read-only)

Collected from the live Hub storage opened strictly read-only:

- The ambiguous intent was enqueued, waited for the previous turn, then wrote a
  `turn_started` at +320 s. One second later the stream recorded
  `error: "failed to deliver turn to provider: HTTP GET request failed
  (protocol error)"` and a `turn_completed` with `status=failed`,
  `delivery_rejected=true` and **no** `delivery_uncertain`.
- 45 minutes later an unrelated web-origin turn started and completed 40
  minutes after that; a second one started and was cancelled 15 s later. The
  three queued intents were still `queued` when the tab went idle.
- Producer semantics (`runtime/input.py`, `maso_http.py`): the runtime publishes
  `delivery_rejected` without `delivery_uncertain` only when the submit failed
  **before** the prompt was posted (for example a session probe GET failing),
  and adds `delivery_uncertain` only when the transport already observed a
  provider-owned turn. Other consumers (`interrupted_turn.py`,
  `maso_http._recover_legacy_quarantined_turn_id`,
  `workspace_manager/messaging/reconciliation.py`) read the same split the same
  way.

## Root cause: three coupled defects

1. `inspect_chat_delivery` mapped **every** `delivery_rejected` completion to
   `started`, to avoid replaying a delivery that might have reached the
   provider. That conflated "provably not delivered" with "the provider may own
   this turn".
2. `reconcile()` had no exit for a **direct** `uncertain` receipt. Only
   scheduled intents were reconciled out of an unprovable submission; a direct
   receipt could stay `uncertain` forever.
3. `ChatMessageEnvelope.blocks_queue` is true for `uncertain`, and `pump()` returns
   while any active item is `dispatching` or `uncertain`, so the sink was also a
   permanent FIFO fence. `observe_completion` skipped `delivery_rejected`
   completions, so no other path could release it.

## Fix

**Evidence** (`backend/claude_hub/services/chat_delivery_evidence.py`) is a
separate module shared by the inbox reconcile loop and the HTTP status route:

| Durable timeline | Evidence | Why |
| --- | --- | --- |
| `turn_completed` `delivery_rejected`, no `delivery_uncertain` | `rejected` | The submit failed before the transport confirmed a provider write |
| `turn_completed` `delivery_rejected` + `delivery_uncertain` | `started` | The provider may own a turn whose response was lost |
| `turn_completed` completed / failed / cancelled / steered | terminal | Unchanged |
| rejection tombstone followed by a real terminal edge | terminal | The later edge still wins |

`rejected` is **not** a licence to resend. On MASO the rejection precedes the
POST, but the Codex, Antigravity, Cursor and Claude transports can fail after
the prompt was written to stdin and still publish a bare `delivery_rejected`
without `delivery_uncertain`. Treating that tombstone as "never delivered"
would double-deliver. So the inbox never replays automatically; it only stops
the receipt from owning the queue.

**Releasing the queue fence** (`ChatMessageInbox.reconcile` + `pump`), direct
receipts:

| Current | Evidence | Next |
| --- | --- | --- |
| any non-terminal | terminal | that terminal state (unchanged) |
| `uncertain` | `live` | stays `uncertain`; the fence holds, even past the window, and `completed()` settles it |
| `uncertain` | `rejected` | stays `uncertain`, `queue_released=True` |
| `uncertain` | idle + a strictly newer real turn | stays `uncertain`, `queue_released=True` |
| `uncertain` | unprovable, older than 10 minutes | stays `uncertain`, `queue_released=True` |
| `accepted` | not live for 60 s | `uncertain` (unchanged) |

A receipt recovered as `dispatching` or `accepted` (a restart, or a tombstone
that arrived while `pump()` was still unwinding) is first normalized to
`uncertain`: leaving it in either state would hide the card and keep the tab
blocked even after the queue was released. Leaving `uncertain` for any other
state clears `queue_released`, so a retried or settled receipt fences normally.

`pump()` skips a `queue_released` receipt when it decides whether an ambiguous
submission still owns the tab, so the following intents dispatch in FIFO order.
The receipt keeps its turn id, its `submission_started` fence and its card, so a
late real completion still settles it. "Newer turn" is read from the durable
stream sequence, requires an idle timeline and ignores rejection tombstones,
`delivery_uncertain` traffic and steered boundaries; wall-clock order is never
used. The bounded window is the failsafe for timelines that never show either
edge.

**API and UI**:

- `POST /api/workspaces/tabs/{tab_id}/messages/{message_id}/dismiss` acknowledges
  an `uncertain` receipt (`cancelled`) after checking it is not live; scheduled
  runs stay under the scheduler's own cancellation.
- `POST .../retry` reopens a `failed`, `cancelled` or `uncertain` direct intent
  under a fresh `hub-message-<message_id>-r<n>` turn id; the old attempt's
  terminal edge stays in the timeline. Both actions read the durable turn
  first: a live turn is refused with "the provider is still running this
  message", and a delivery that already finished is refused instead of being
  cancelled or resent behind the user's back.
- Question answers are settled by their question card and background child
  results are owned by the sub-agent; neither exposes receipt actions, because
  the receipt API cannot settle them without orphaning that ownership.
- Bare `DELETE` remains unsent-only (`queued`/`waiting`), so the scheduler
  contract in `test_shared_pump_cancel_modes_do_not_broaden_public_cancel` holds.
- `ChatMessageInbox.vue` shows compact "Dismiss uncertainty" / "Cancel message"
  and "Retry delivery" buttons in the expanded card, with a bounded action error
  instead of a silent failure, and reports "later messages continue" once the
  card no longer owns the queue.

## Reproduction replay (isolated)

The live receipts were dismissed by hand after the incident, so the replay feeds
the recorded incident snapshot (one `uncertain` head plus three `queued`
followers) into an isolated temp Home and State root, together with a copy of
the tab's native stream. The live database is only ever read.

| Variant | The ambiguous head | The three followers | Deliveries |
| --- | --- | --- | --- |
| Pre-fix equivalent (every rejection read as `started`, no release path) | `uncertain` | stay `queued` | none |
| Fixed evidence + queue release | `uncertain`, `queue_released=True`, same turn id | delivered in FIFO order | 3 |

## Validation

- `backend/tests/test_chat_message_inbox.py`: rejection releases without
  replay, no automatic resend over repeated passes, live keeps the fence,
  idle/newer-turn and stale release, busy provider keeps blocking, dismiss and
  cancel contracts, a live dismiss is refused, evidence split, sequence-based
  tab turn activity.
- `backend/tests/test_chat_message_routes.py`: dismiss and retry routes, the
  public cancel staying unsent-only, and the updated evidence contract.
- `frontend/tests/chatHubMessage.test.mjs`: action predicates (including the
  question-answer and child-result exclusions), the released-card wording, POST
  `/dismiss` for an ambiguous card, DELETE only for a queued one, and the
  server's refusal reason rendered on the card.
- An independent review of the first commit found three gaps that are now
  regression-tested: a live turn released by the bounded window, a rejection
  seen on a recovered `dispatching`/`accepted` receipt, and actions allowed on a
  live or already-finished turn.
- Full gate set: `./scripts/verify.sh all` (9/9), `./scripts/verify.sh
  check-staged`, and the private-pattern history audit: no added, deleted, path
  or metadata match, and the same 33 inherited blob matches as the base commit,
  none of them in a changed file.

The gate must run without a forced-color environment: `FORCE_COLOR` colours the
`ERROR:` diagnostic that `tests/test_ci_health.py` parses, and a stray empty
`/tmp/.git` makes the non-Git workspace fallback fail closed. Both are
environment artifacts, not code paths this change touches.

## Non-goals

- No automatic replay of an ambiguous submission: a receipt read as `started`
  is never resent without an explicit user action.
- No new persisted schema version: `retry_count` and `queue_released` are
  additive fields with defaults, so existing documents restore unchanged.
