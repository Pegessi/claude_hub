# Execution Efficiency panel: the misses it had, and what it measures now

Date: 2026-12-11
Task: 9d785c0c-edfe-4f36-bc54-49de3f63c141

## Problem

The Execution Efficiency panel (Chat header → `TimingEfficiencyPanel.vue`, data from
`claude-hub timing insights`) reported a mostly healthy 7-day window while MASO sessions
were stalling for hours. Five classes of loss were invisible:

1. **MASO Code Mode `exec` work was not measured at all.** Every `exec` call counted as one
   opaque tool call, so twenty sequential `await tools.x()` round-trips looked the same as
   one batched call.
2. **Turns that never closed had no cost.** A turn whose provider runtime went away and
   whose stream was dropped produced neither `turn_completed` nor an error, so its wall
   clock vanished from every existing metric.
3. **Waiting had no owner.** Inbox envelopes stuck in `uncertain`/`waiting`, and Hub turns
   sitting in a silent provider `retrying` state, only appeared as "errors" — never as sunk
   time, and never attributed to the queue that caused them.
4. **Fixed first-turn injection and context growth were unmeasured.** Sessions repeat a
   constant multi-kilobyte prompt and then accumulate condensing events, with no detector
   on either.
5. **Ranking hid fresh failures.** Playbooks were ordered by whole-window impact, so a
   defect fixed a week ago kept its rank and a failure that started two hours ago sat
   underneath it.

## What the engine now derives

`session_timing_forensics.py` walks the distilled per-stream turn payloads (the existing
`stream_forensic_cache`, keyed by `FORENSIC_DISTILL_VERSION`) and adds:

| detector | source signal |
| --- | --- |
| `maso_exec_single_call_steps`, `maso_exec_unbatched_inner_calls` | `exec` args `code` parsed for `tools.*` calls, `Promise.all`, `sleep`/`while`/`setTimeout`; a `wait(cell_id=...)` poll is explicitly not counted as a container |
| `maso_exec_polling_calls/ms` | `wait` payloads and `exec` scripts carrying `yield_time_ms`/`cell_id` or an internal sleep loop |
| `maso_exec_payload_errors` | `status == "failed"` on `exec`/`wait`, classified from the error tail **plus** the last 400 chars of the raw payload (`err_ctx`), with Python-specific evidence only (`file "<string>"`, `Traceback`, `python -c`) so JavaScript/JSON parse errors are not misfiled |
| `interrupted_turn_count/sunk_ms` | turns with no completion whose tab saw a restart/`interrupted_turn_id`, plus system-cause status text, including provider stream loss (`MASO event stream disconnected; remote execution was not stopped`); each record carries `started_at`/`last_at` |
| `provider_retry_stall_ms` | sum of **contiguous** `retrying` spans inside a turn, closed by the first event that shows progress |
| `queue_stall_count/ms`, `queue_waiting_count/ms` | `chat_messages.json` envelopes in `uncertain`/`waiting`; released fences are skipped, and an envelope whose `updated_at` never advanced is timed to the window end instead of being dropped |
| `liveness_attention_events` + `liveness_attention[]` | `hub_events` `task_stalled`/`task_attention` rows plus long-lived `running` tasks, bounded to the analysed window; every alert keeps its clock and task id instead of only a count |
| `first_turn_prompt_chars_p90/max` | the largest repeated `turn_started` summary per `tab:provider` |
| `context_condensing_events`, `context_bloat_turns` | condensing **start** markers only (the paired completion is not a second event), and turns that re-sent more than `2,000,000` input tokens |

The last KPI is deliberately about re-sent tokens, not about "prompt size": the provider
reports one cumulative `usage.input` per turn, so a single request's prompt is not
observable. Comparing that cumulative number with a 200k single-request ceiling flagged 785
of 950 turns, which is a measurement bug, not a finding.

Every detector feeds a playbook, and every playbook carries `active_24h_occurrences`,
`active_24h_impact_ms`, `last_seen_at`, `provider_occurrences` and `active_24h_by_provider`.
Ranking is active-first, and `recency.active_playbooks` / `stale_playbooks` name the split.
The recency anchor is clamped to "now", so a window ending today is a real sliding 24h
instead of collapsing to midnight.

## Measured before and after

Read-only against `~/.claude_hub/storage.sqlite3`
(`--db-path ... --range 7d --provider maso --tz Asia/Shanghai`), 53 sessions / 948–950 turns,
same window:

| metric | before | after |
| --- | --- | --- |
| `serial_single_steps` | 35 | 3,113 |
| `serial_inter_step_wait_ms` | 508,032 | 61,737,402 |
| `maso_exec_calls` | — | 8,611 |
| `maso_exec_single_call_steps` | — | 4,256 |
| `maso_exec_polling_calls` / `ms` | — | 441 / 17,761,814 |
| `maso_exec_payload_errors` | — | 40 |
| `interrupted_turn_count` / `sunk_ms` | — | 21 / 32,065,231 |
| `noncompleted_turn_sunk_ms` | — | 96,996,970 |
| `provider_retry_stall_ms` | — | 83,346,799 |
| `queue_stall_count` / `ms` | — | 8 / 307,196 |
| `queue_waiting_count` / `ms` | — | 2 / 725,298,245 |
| `liveness_attention_events` | — | 10 |
| `first_turn_prompt_chars_p90` / `max` | — | 5,887 / 12,522 |
| `context_condensing_events` / `context_bloat_turns` | — | 129 / 304 |
| `active_24h_sunk_ms` / `active_24h_single_steps` | — | 30,733,745 / 467 |
| playbooks emitted | 4 | 9 |
| `total_estimated_save_ms` | 54,213,647 | 99,839,366 |

Ranking change on the same data: the old panel led with `replace-sync-polling-with-async`
(473 occurrences, mostly historical). The new ranking leads with
`surface-provider-retry-stalls` (107 fresh hits in the last 24h) and
`batch-maso-exec-single-calls` (737 fresh hits) — the defect actually costing time this week.

Two numbers are deliberately excluded from `total_estimated_save_ms`:

- `queue_waiting_ms` (725M ms over two envelopes). A waiting envelope is blocked time, not
  recoverable work; adding it would swamp every other finding.
- Code Mode steps are counted once. `batch-serial-tool-steps` prices the 299 serial steps
  that are *not* single-call `exec` (2.8k of them are, and `batch-maso-exec-single-calls`
  prices those). MASO `exec`/`wait` calls still appear in `slow_commands` — that list is a
  tool-call inventory, and the isolation test asserts it — but they are filed under the
  category `maso code mode (exec/wait)` instead of `polling / sleep / wait`, so Code Mode
  polling is not counted in both `sync_polling_ms` and `maso_exec_polling_ms`.

## Design decisions

- **The upgrade is additive, so `schema_version` stays `1.0`.** Recomputing is forced by
  `FORENSIC_DISTILL_VERSION` in the rollup cache key instead of a schema bump, and the
  analytics SWR keys include the same version so a widened payload never serves a cached
  snapshot from the previous shape.
- **New fields are optional in the schema**, so an older server and a newer frontend can
  disagree without a migration.
- **Recency is a filter on reporting, not on collection.** `active_24h_*` counts only
  observations at or after `window_end - 24h`; window totals keep their full basis.
- **Four modules instead of one.** `session_timing_forensics.py` had grown past the
  1,500-line backend ceiling with no exemption possible (`LEGACY_LINE_BUDGETS` is
  deliberately empty). It is now the analyzer (about 1,265 lines) plus
  `session_timing_detectors.py` (constants and pure helpers),
  `session_timing_playbooks.py` (`PlaybookInputs`, the declarative threshold chain and the
  active-first ranking) and `session_timing_markdown.py`; `session_timing_stats.py` dropped
  1,661 → 1,456 lines. All are under the ceiling with no budget entry.

## Defects found while building and reviewing the detectors

- The analyzer's turn-error branch used `dur_ms`, which is only bound in the
  tool-completion branch, so a turn that errored before any tool completed raised
  `UnboundLocalError`; production only survived by reusing a stale value from the previous
  turn. Fixed with a per-turn `turn_delivery_seen` flag and elapsed-since-start impact.
- The payload playbook indexed `js_cl["examples"]` on a `None` lookup and crashed whenever a
  window had `exec` payload errors but no JS syntax cluster. Replaced by
  `exec_payload_examples` merged from all four failure clusters.
- `_extract_error_tail` returns one line, so an embedded `python -c` failure (`SyntaxError`
  with the traceback on the next line) was classified as a JS syntax error. The distiller
  now stores `err_ctx` and the classifier reads tail plus context.
- `stream_forensic_cache` was written with the bare stream fingerprint while the reader
  compared `"{version}:{fingerprint}"`, so the forensic cache never hit and every run
  rescanned every stream. The write now stores the versioned key, and the regression test
  runs the full miss → write → hit loop.
- Provider retry stalls were measured as `max(retry_at) - min(retry_at)` per turn, which
  counted normal execution between two sporadic retries as silence (158.1M ms) and reported
  a single retry as 0 ms. Now the contiguous silent spans are summed (83.3M ms).
- `context_condensing`/`context_condensed` were both counted, doubling every condensing
  event (264 → 129 real ones).
- The injection activity used the character delta as both impact and occurrence count, so a
  12k-char prompt looked like 12,000 occurrences; the playbook then sized the saving in
  seconds instead of milliseconds (1000x too small).
- `wait(cell_id=...)` was counted as a single-call `exec` container, inflating
  `maso_exec_calls` and the Code Mode round-trip estimate.
- The interrupted-turn playbook claimed the residual non-completed time was "human cancel",
  but `noncompleted_sunk_ms` already contains the interrupted and failed turns.
- The Markdown table rendered `system_caused` under a `Sunk (24h)` header.
- The first cut of the polling dedupe removed MASO `exec`/`wait` from `slow_commands`
  altogether, which broke a documented contract pinned by
  `test_session_timing_isolation.py`; reclassifying the category keeps the inventory and
  still keeps the generic polling total clean.

## Live specimen: the 2026-12-11 MASO restarts

The `:11004` runtime restarted twice that afternoon (15:01 and 15:51 local). Read back from the
live store after the fix, the 15:51 restart is visible as three interactive turns that all stop at
the restart second, plus the task-stall alerts that followed:

| session | provider | status | sunk | window (Asia/Shanghai) | cause |
| --- | --- | --- | --- | --- | --- |
| `session-a` (backpressure-mr) | maso | failed | 5m32.6s | 15:45 -> 15:51 | MASO event stream disconnected; remote execution was not stopped |
| `session-b` (assistant) | maso | failed | 3m09.8s | 15:47 -> 15:51 | same |
| `session-c` (oncall-copy) | maso | failed | 36.1s | 15:50 -> 15:51 | same |

`liveness_attention` lists the `task_stalled` alerts at 14:55:38/39 and 15:54:47/48 with their task
ids, which is what makes the restart window and its victims correlatable. The 15:01 restart cost a
*scheduled* turn instead (`failed to deliver turn to provider: MASO GET request failed
(ConnectError)` at 14:59:02), which is reported through `provider_delivery_failures` and automated
turns stay excluded from the default window.

Building this specimen exposed two real gaps, both now fixed:

- The system-cause matcher only knew Hub-runtime wording. The provider-side message
  `MASO event stream disconnected; remote execution was not stopped` (18 occurrences that day)
  matched nothing, so a provider restart looked like a human cancellation and its sunk time stayed
  out of `interrupted_turn_sunk_ms`. The matcher now covers event-stream loss explicitly.
- `data` entries in `exec` payloads are **not** one shape: the live store holds 767
  `{name, content}` entries and 107 `{key, value}` entries, and mixing them fails with
  `each data entry must have a non-empty string key and string value`. `_scan_exec_script` counts
  either key and the failure classifier files that message under `maso_exec_data_schema` (3 such
  failures that day), so the `{key, value}` shape is measured rather than silently dropped.

## Review round 1: seven findings, all real

An independent re-review of `4452e856f` against the same store found one P0 and six smaller
defects. Each was reproduced before being fixed; none needed a rebuttal.

| finding | reproduction | fix |
| --- | --- | --- |
| inbox fences used the display timezone, `updated_at` as resolution, and ignored `blocks_queue` | `--tz UTC` turned 307,196 ms into 19,530,804,274 ms (39 rows, 226 days) | parse with host-local TZ, time a live fence to the window end, separate blocking from parked, order blocking first |
| `batch-serial-tool-steps` deducted Code Mode steps from the saving but not from impact/occurrences | `occurrence_count` 299 vs `active_24h_occurrences` 439; `provider_occurrences` 3,113 | price only residual steps, and only turns that emit an entry (268 / 4.5M ms) |
| the payload playbook told the reader to send `{name, content}` and absorbed non-MASO CLI typos | 767 `{name, content}` vs 107 `{key, value}` entries in the store | prescribe `{key, value}`/`DATA[key]`, name the old shape as the failure, scope to the three MASO clusters |
| bare `interrupted`, `409`/`410` disconnects and turns with no terminal event were invisible | 8 Antigravity `interrupted`, 13 unclosed turns aged ~45 h | extend the matcher, add an orphan cause with a 30-minute grace (28 turns / 38.3M ms) |
| `act_injection` counted once per growing prompt and only read the visible text | 24h > 7d occurrence counts; human Chats with 2-char prompts prefilled 189k uncached tokens | one entry per session at full size, plus Turn-1 `usage.input`/`cached` per LLM step (5 sessions, 350,745 max per step) |
| `act_serial_exec.add(..., occurrences=0)` on fully batched turns | `{provider: 0}` split entries, `last_seen_at` advancing on clean turns | guard on `single_call > 0` |
| `timing_compare_key` omitted the forensic payload version, and the 421 new panel lines were untested | — | include `_forensic_payload_version()`; add a rendering test for the recency strip, badges, chips, queue rows and fold |

One consequence needed a design decision rather than a patch: once a live fence is timed to the
window end, a nine-day-old envelope reported nine days of "recoverable" latency and outranked
every real bottleneck. Exposure stays truthful in `queue_stall_ms`, but the playbook now prices at
most one hour per envelope (2 blocking fences: 7.2M ms priced against 752M ms of exposure), on the
same principle that already excluded `queue_waiting_ms` from the saving total.

## Review round 2: the reviewed commit was three behind HEAD

The third review packet examined `11319acd9`, which is the traceability follow-up and predates
`aa0b2f1b4`. Five of its six blocking items were already fixed in `aa0b2f1b4`; three narrower
defects were still real and are fixed here.

| finding | status at `aa0b2f1b4` |
| --- | --- |
| P0 inbox fence clock, `updated_at`, `blocks_queue` | fixed: `session_timing_detectors.py:463-520` parses host-local, times to `window_end`, splits `blocks_queue`, orders blocking first; `--tz UTC` 723.7M vs Asia/Shanghai 752.5M (was 19.5G) |
| P1 serial double accounting and inverted ranking | fixed: `session_timing_forensics.py:771-812` prices residual steps only; `session_timing_playbooks.py:154` gates on residual wait; serial is rank 6 (1.56M est. save) behind Code Mode (22.99M) |
| P1 payload playbook `{name, content}` and non-MASO contamination | fixed: `session_timing_playbooks.py:449-455` prescribes `{key, value}`/`DATA[key]`; `session_timing_forensics.py:571-579` scopes `act_exec_payload`; `maso_exec_payload_errors` sums only the three MASO clusters |
| P1 `runtime_dropped`, bare `interrupted`, 409/410, unclosed turns | partly fixed: matcher and orphan rule landed in `aa0b2f1b4` (28 turns / 38.3M ms), but `event stream disconnected` was still filed as `other_provider_error` — **fixed here** |
| P1 injection double count / no human detection | fixed: `session_timing_forensics.py:1057-1090` prices once per session and reads Turn-1 usage (5 sessions, 350,745/step) |
| P2 zero-count `act_serial_exec`, fixed-offset labels, compare key, panel test | `act_serial_exec` guard and `timing_compare_key` version are fixed; **fixed-offset labels were still real** — `report.timezone` can be `UTC+08:00` when the client sends only `utc_offset_minutes`, and `ZoneInfo` raised, so every stamp rendered in UTC |

Fixed in this round:

- `session_timing_forensics.py:623-630`: a MASO "event stream disconnected" error is a lost
  runtime, not an unattributed provider error. `provider_delivery_failures` on the real 7d window
  goes 20 → 27 and the `runtime_dropped` cluster holds 23 MASO entries with no
  `other_provider_error` left.
- `session_timing_detectors.py:359-366`: `maso_exec_data_schema` requires the `data` entry
  contract (`data entry must have`, `non-empty string key`, or `data` + `string value`), so a bare
  `TypeError: expected string value` from an embedded script no longer lands in the payload
  playbook.
- `session_timing_markdown.py:18-36`: `_report_tz` parses fixed offsets (`UTC+08:00`, `+0530`,
  `UTC-05:00`) before falling back to `ZoneInfo`, so the `utc_offset_minutes` path renders the
  right hour instead of silently using UTC.

## Validation

- `backend/tests/test_session_timing.py` + `test_session_timing_isolation.py` +
  `test_session_timing_forensics_recent.py`: 30 passed (18 forensic cases, including the queue
  clock, residual serial, payload-schema, bare-interrupt/orphan, once-per-session injection,
  one-hour fence cap, stream-disconnect delivery bucket, data-schema context and fixed-offset
  timezone regressions).
- `frontend/tests/tokenUsageMenu.test.mjs`: 11 passed, including a new render-level test for the
  recency strip, Active-24h/stale badges, provider chips, parked-vs-blocking queue rows and the
  forensic KPI fold.
- `env -u FORCE_COLOR -u COLORTERM -u CLICOLOR_FORCE -u PY_COLORS ./scripts/verify.sh all`:
  9/9 PASS.
- Real-data parity after the module split: identical playbook ids, order and ranks; the only
  KPI deltas are the events appended between the two runs.
- Round 2 re-run (7d MASO): `provider_delivery_failures` 20 → 27 with `runtime_dropped` at 23
  MASO entries and no `other_provider_error`, `maso_exec_payload_errors` unchanged at 40 (nothing
  was misfiled in this window), and `UTC+08:00` stamping identical to `Asia/Shanghai`.
- Re-run after the review fixes (7d MASO): 10 playbooks, `total_estimated_save_ms` 109.9M,
  `interrupted_turn_count` 28 / 38.3M ms, `first_turn_token_sessions` 5, every playbook with
  `sum(provider_occurrences) == occurrence_count` and `active_24h_occurrences <= occurrence_count`,
  and `--tz UTC` within 4% of `--tz Asia/Shanghai` instead of 63,000x apart.
