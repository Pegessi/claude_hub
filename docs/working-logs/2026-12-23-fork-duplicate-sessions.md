# Working Log: Duplicate Sessions from One "Fork from here" Click

Date: 2026-12-23
Branch: `feat/fork-2-3-bug-319d972c`
Base: `f5c2b2635` (`main`)

## Goal

One "Fork from here" click must create exactly one session, and the sidebar must
list that session once. Users reported that a single click occasionally produced
two or three `… (fork)` sessions, and sometimes two rows for what was clearly one
session.

## Where a fork comes from (audited entry points)

- `frontend/src/features/chat/components/ChatTurn.vue` renders the only Fork
  button (`@click="forkFromTurn(ordinal, turn.turnId)"`); it is hidden for managed
  Chat and for turns whose provider `turn_id` is unknown while older history exists.
- `frontend/src/features/chat/controllers/useChatActions.ts::forkFromTurn` is the
  only caller of `frontend/src/stores/terminal/index.ts::forkTab`, which is the
  only caller of `POST /api/tabs/{tab_id}/fork`.
- The sidebar row menu and `TabActionsMenu.vue` offer **Duplicate** (a different
  endpoint, `POST /api/tabs/{id}/duplicate`), and the edit/resend editor
  (`ChatUserMessage.vue` → `utils/chatEditResend.ts` → `POST /stream/edit-resend`)
  rewrites history instead of forking. Both share the same "insert a session
  returned by the API" step, so the list fix below applies to them too.
- There is no `tab_created` push event in this codebase. The second delivery path
  is the periodic full snapshot (`GET /api/tabs` via `fetchTabs`, started by the
  status poll every 5 s and by mounted status panels), which can resolve while a
  fork request is in flight.

## Root causes

1. **No request identity on the endpoint.** `POST /api/tabs/{id}/fork` created a
   tab per delivery. The per-source `_fork_lock` in
   `services/terminal_runtime/manager/create.py` only serialized the fork cap
   check and creation, so two deliveries each produced a real session (two
   sessions, or three after two retries).
2. **The client lock lived in component state.** `forkingOrdinal` is a `ref`
   inside each pane's `useChatActions`. `TerminalPane.vue` keeps one
   `StructuredPane` per Chat tab in `KeepAlive :max="8"`; activating a ninth tab
   evicts the instance. A pane remounted while its fork was running started with
   `forkingOrdinal = null`, so its Fork button was enabled and a click sent a
   second POST for the same action.
3. **A client-side timeout does not stop the server.** `forkTab` aborts after
   `FORK_TIMEOUT_MS = 30000` and tells the user to try again, while the Hub
   continues building the tab (a fresh ttyd seat, a copied event store of the
   whole prefix, a provider seed sidecar). The retry created a second session
   next to the one the first attempt finished.
4. **The list insert was not idempotent.** `tabs.value.unshift(newTab)` ran after
   a full snapshot could already have been applied with the same session in it
   (the poll-started `GET /api/tabs` resolves while the fork request is in flight
   and is only discarded when the *fork* response bumps the generation). The
   result was two array entries with one tab id — two sidebar rows, a Vue key
   collision, and a duplicate summary persisted to
   `claude_hub_cached_manual_tabs_v1`.
5. **The turn memo watched the wrong dependency.** `ChatTimeline.vue` memoized
   turns on `forkingOrdinal === ordinal` only, while the button disabled on the
   global `forkingOrdinal !== null`. Turns other than the clicked one therefore
   kept their pre-fork enabled DOM for the whole fork, so the UI said "click me"
   while the controller silently rejected the click.

## Contract (what a fork now guarantees)

- `ForkTabRequest.request_id` (optional, ≤128 chars) is forwarded to
  `ttyd_manager.fork_tab(tab_id, ordinal, turn_id, request_id)`.
- The manager keeps `(source tab, request_id)` records: an `inflight` task and a
  `completed` `(fork tab id, expires_at)`. A replay returns
  `process.to_schema()` of the tab the first delivery created; a duplicate that
  arrives while the first attempt runs joins it through `asyncio.shield`.
- The attempt runs in its own task, so a cancelled request (client timeout, reload,
  disconnect) no longer cancels the fork halfway: the tab is finished and the
  record lets the retry answer with it.
- A record never answers when its tab was deleted, archived, or its
  `settings.fork_idempotency_ttl_seconds` (default 900) expired; a fresh fork is
  then honest and the stale record is dropped.
- A fork without `request_id` behaves exactly as before, per call. Intentional
  repeated forks of the same turn keep working within `max_forks_per_tab`, so
  idempotency is keyed by the client action, not by the fork point.
- One logical fork point (`tab_id`, `ordinal`, `turn_id`) can only be in flight
  once in the store; a second delivery joins the running promise. A retry after a
  client-side timeout reuses the generated key for 15 minutes. A confirmed fork
  consumes its key, so the next click is a new action.
- Sessions returned by create/duplicate/fork/handoff are inserted by tab id
  (`upsertTabAtTop`): one row per id, existing order preserved.
- The Chat UI derives one `forkBusy` from the pane ordinal and the store registry,
  memoizes it in the turn list, and uses it for `disabled` plus an explanatory
  title.

## Verification

- `frontend/tests/forkFromTurn.test.mjs` — 5 new cases (duplicate delivery sends
  one POST, the request carries a key and the turn id, a retry replays the key,
  a confirmed fork is not replayed, a snapshot-listed fork keeps one row). Against
  the pre-fix store 5/8 fail (`fail 5`), after the fix 8/8 pass.
- `frontend/tests/chatForkGate.test.mjs` — gate rules, the memo dependency list,
  and the button binding.
- `backend/tests/test_ttyd_manager.py` — replay, concurrent duplicate, distinct
  keys, missing key, TTL expiry, archived replay target, retryable failure.
- `backend/tests/test_tabs.py` — the route forwards `request_id` and accepts a
  body without it.
- `./scripts/verify.sh frontend-tests`, `backend-tests -- tests/test_ttyd_manager.py
  tests/test_tabs.py tests/test_chat_fork_seed_history.py`, `frontend-build`,
  `frontend-types`.

## Known limits

- The idempotency records live in the process, so a Hub restart forgets them. A
  retry that spans a restart creates a new session; the client also reloads and
  loses its in-flight lock, which is the same pre-existing exposure for any
  write endpoint here.
- The record window is a setting, not a durable table. It bounds memory (one
  small tuple per fork request) and matches the client's 15-minute retry window.
- The store dedupe fixes the *list*; a genuine second physical session (two
  intentional forks) still appears as two sessions, which is correct.
