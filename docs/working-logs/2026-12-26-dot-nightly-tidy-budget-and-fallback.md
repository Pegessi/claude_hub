# Dot nightly tidy: short timeout, unbounded prompt, no provider fallback

## Symptom

Dot's nightly memory tidy failed for several nights without touching the
resident Chat. Three independent faults stacked up:

1. **The turn was killed before a real tidy could finish.** `tidy.py` capped one
   isolated tidy turn at `_TIDY_TURN_TIMEOUT_SECONDS = 300`, while recorded
   tidy turns took 302.5 s to 705.0 s. On 2026-12-25 a pass that had made 78
   tool calls was cancelled at the cap and counted as a failed tidy.
2. **The tidy prompt grew to ~48 KB.** `DotStore.recent_journal(max_entries,
   max_chars)` applied `max_chars` to each entry, so `recent_journal(40, 6000)`
   could quote 40 × 6000 characters of journal history, and the prompt builder
   pasted all of it into one message.
3. **An unauthenticated provider ended the whole pass.** On 2026-12-23 and
   2026-12-24 the preferred executor (Cursor ACP) answered `Authentication
   required` after 10–16 s. `default_tidy_model_caller` resolved exactly one
   Subagent Priority target, so the failure was final instead of moving to the
   next candidate.

## Evidence

- Turn durations for resident tidy passes: 302.5 s–705.0 s, none stuck, one
  cancelled exactly at the 300 s cap while holding 78 tool calls.
- The assembled tidy prompt measured ~48 KB on a journal-heavy store, almost
  all of it journal text; the instructions, isolation contract, tool guide,
  focus and lessons sections together are under 3 KB.
- Both failing nights' provider error text was `Authentication required` (an
  auth/startup refusal arriving in 10–16 s), not a timeout and not a Hub
  refusal, so a different candidate could have served the pass.

## Change

### Time

`_TIDY_TURN_TIMEOUT_SECONDS` is 900 s and remains the default of
`_run_ephemeral_tidy_turn(timeout_seconds=...)`, which covers the longest
recorded pass (705.0 s) with room for a slower night. The timeout still
cancels the turn (`managed_chat.cancel`) rather than leaving a worker running.

### Journal budget

`recent_journal` now treats `max_chars` as the budget for the whole page:

- each entry gets one `max_chars // max_entries` share of the page, so a
  pasted log cannot crowd out the turns before it while the per-entry length
  each caller used to get stays the same;
- entries are read newest first, so the most recent talk keeps its place;
- each line is charged its rendered length (header, body and the joining
  newline) against the budget;
- the page stops when the budget is spent, and an empty or non-positive budget
  returns nothing.

The default becomes 3200 characters with 8 entries — the same 400-character
share and the same ceiling the previous per-entry cap allowed — so the
resident first-turn pack keeps the amount of recent talk it had.
`scouting.py` passed `600` per entry and now passes
`MAX_JOURNAL_CHARS = MAX_JOURNAL_ENTRIES * 600`, which lands on the same
600-character share for 24 entries, so interest profiling reads what it read
before while the store bounds it.

The tidy page is 12 entries within `_TIDY_JOURNAL_CHARS = 6000`, i.e. 500
characters per entry. The entry count dropped from 40 because 40 entries
shared a 6000-character page would be 150 characters each, while a real
journal entry in the live memory home is about 700 characters (median of 214
entries over three days). Twelve entries at 500 characters keep the digest
readable and leave the worker to read the journal files directly (its working
directory is the memory home) when it needs the full tail.

With `_TIDY_JOURNAL_CHARS = 6000`, the journal section of the tidy prompt is
bounded at 6000 characters plus one list marker per quoted line and the
section title, and the whole prompt stays around 9 KB even when the journal
holds 40 × 5000-character entries.

### Provider fallback

`default_tidy_model_caller` now walks the Subagent Priority order:

- `_resolve_tidy_target(excluded)` resolves `lightweight` then `primary` with
  `allowed_agent_types` narrowed to the same pool an unrestricted resolve uses
  (`claude`, `codex`, `cursor`, `maso`, `antigravity`; `traex` stays out), so
  the failed provider is skipped and the next recorded candidate wins.
- `_run_tidy_target(prompt, target)` keeps the old single-target behaviour for
  one candidate: one ephemeral, caller-owned Chat worker session, one tidy
  turn, and the session archived on every path.
- `_is_startup_failure(exc)` decides whether to move on: authentication and
  startup refusals (`authentication required|failed`, `unauthenticated`,
  `unauthorized`, `not logged in`, `please log in|sign in`, `login required`,
  `invalid_grant`, `invalid credentials`, `token expired`, an `http/code/status
  401`) are worth the next candidate. A `TimeoutError` (the 900 s window), an
  approval request and a failed turn status are raised as they were — a second
  900 s window would overrun the night and the other faults are not
  provider-specific.
- At most `_TIDY_MAX_ATTEMPTS = 3` candidates are tried. When they all refuse,
  the raised error names each provider tried and carries the masked original
  message; every log line and error string is passed through `mask_secrets`.

## Tests

`backend/tests/test_dot_tidy.py` covers:

- the 900 s constant, that it exceeds the longest recorded pass, and that it is
  the runner's default;
- `recent_journal` bounding the joined page (40 × 2000-character entries, at
  most 6000 characters returned, newest entry kept, oldest dropped), an
  unshortened short page under the default budget, a 5000-character paste that
  cannot crowd out the seven turns before it, and empty results for a zero
  entry or zero character budget;
- the tidy prompt staying within the journal budget and under 12 KB for a
  40 × 5000-character journal;
- a Cursor ACP `Authentication required` failure falling back to the next
  candidate, with the failed provider removed from the allowed pool;
- the fallback target running in its own ephemeral session, with both attempts
  archived;
- the aggregate error naming every tried provider;
- timeout, approval-request and failed-status faults raised as-is after one
  attempt.

## Verification

- `backend/tests/test_dot_tidy.py` plus the Dot, context-budget, priority-tier
  and journal suites: 375 tests pass.
- `scripts/verify.sh all`: `docs`, `checkout-safety`, `backend-format`,
  `backend-types` (869 files, no issues), `frontend-lint`, `frontend-types`,
  `frontend-tests` and `frontend-build` pass. `backend-tests` reports 9059
  passed, 4 skipped and one failure in
  `tests/test_ci_health.py::test_payload_id_stops_before_execution_with_bounded_diagnostics`,
  a test of the collection plugin that this change does not touch: the same
  test fails on a clean `main` checkout of this repository with the same
  pytest 9.0.2, so the failure predates the change.

## Risks

- The fallback re-resolves Subagent Priority after a failure, so a MASO catalog
  discovery runs again at most twice per failed night. A provider with a
  transient startup fault could be skipped for that one night; the next night
  starts from the top of the order again.
- Excluding a provider after an auth refusal also skips its other configured
  models. Authentication is provider-wide, so this is intended, but a
  per-model fault would be handled coarsely.
- Lowering any caller's explicit `max_chars` now shortens the returned page
  rather than each entry; all three production call sites are audited in this
  change (tidy 6000, scouting 14400, resident pack default 3200).
