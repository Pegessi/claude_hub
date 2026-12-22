# Working Log: Batched Review Cleanup, Batched Tab Archive, and Honest Pending-Approval State

Date: 2026-12-22
Branch: `feat/agent-a710e174`
Base: `e79a53d7a0f1974ecf4001462ecf6e0f77540091`

## Symptom

In the Claude Hub sidebar, clicking `待拍板 (34)` → `清理历史` showed `清理中…` for about a minute,
then settled back onto the same `待拍板 (34)` strip with the notice
「暂无可自动清理的超期 / 已合入 / 只读评审单」. Nothing had actually been reported as cleaned, and the
counter never moved until a full page reload.

Two independent defects produced exactly that experience:

1. **Backend:** `POST /api/workspaces/tasks/bulk-cleanup-review` did per-task, full-state work on the
   uvicorn event loop, so 34 tasks exceeded the 60 s gateway timeout and the reply was a 504.
2. **Frontend:** `bulkCleanupWorkspace` returned `null` for any non-200 or thrown request and only
   refreshed the shared card cache when `closed_count > 0`. Both surfaces then rendered the `null`
   branch as the "nothing to clean" info toast, and the module-level `pendingCards` cache stayed stale
   because `ChatSidebar` only fetched it once in `onMounted`.

## Measured baseline (this machine, read-only)

| Artifact | Size |
| --- | --- |
| `~/.claude_hub/workspaces/*/state.json` (all workspaces) | 23 MB total (`79f6acfd…` = 7.8 MB, `9b6725ac…` = 13 MB) |
| `~/.claude_hub/workspaces/*/snapshot.md` (derived) | 104 KB total |
| `~/.claude_hub/tabs.json` | 444 KB today (2.35 MB / 3870 lines during the incident) |

## Root cause

Before the fix, one task transition called `manager._save_workspace_state(workspace_id)` and then
`manager.archive_session` → `_archive_session_locked`, which calls the workspace manager's
`_save_state()`: that rewrites **every** workspace plus its derived `snapshot.md`. On top of that,
`ttyd_manager.archive_tab` inside the same path rewrites `tabs.json` / `tab_order.json` per tab. With
34 matched tasks the same 23 MB of indented JSON was serialized and flushed roughly 34 times (~780 MB
of CPU-bound `json.dumps` on the event loop), inside a `workspace_mutation_lock`, which is why the
request outlived the gateway timeout rather than merely being slow.

Candidate matching was also serial: every task ran `git_branch_is_merged` (up to nine `git`
subprocesses) before any staleness comparison, and nothing deduplicated repeated
`(repo, branch)` pairs.

## Changes

### Backend

1. **One transition per workspace instead of one per task** (`services/workspace_manager/readonly_completion.py`).
   `_transition_review_task_to_done` is now a thin wrapper over `_transition_review_tasks_batch_to_done`,
   which:
   - takes `manager.workspace_mutation_lock(workspace_id)` **once**, captures one
     `_snapshot_report_intake_workspace(workspace_id)` rollback snapshot, stages every eligible task with
     `apply_task_update`, releases worker/reviewer sessions and reviewer tabs, then commits with a single
     `_save_workspace_state(workspace_id)`. The `try` starts immediately after the snapshot so it covers
     **both** staging loops as well as the commit: a failure half-way through can no longer leave earlier
     tasks `done` in memory while SQLite still records them as `review`;
   - archives worker `CHAT` sessions with `persist_state=False` inside `ttyd_manager.defer_state_save()`
     and flushes them in one follow-up `_save_workspace_state` (or `_save_state` when a Workspace index
     row changed). So one workspace pays at most **two** saves — one for the task/session transitions and
     one for the archived Chat sessions — instead of two per task;
   - captures each rollback image **at the transition**: `_archive_session_locked` takes an optional
     `on_archived(previous, archived, cleared)` hook and calls it synchronously right after
     `self.sessions[id]` flips to `archived=True`, while the workspace and pump locks are still held. The
     lifecycle task is shielded (`_await_lifecycle_cleanup`), so a caller cancelled while waiting for it
     still reaches that transition; sampling before and after the `await` (the previous approach) could
     therefore miss the only session that changed and let the deferred `tabs.json` flush land without any
     `state.json` write. Recording inside the lock also means an archive that a concurrent actor had
     already completed is a no-op and is never recorded;
   - commits that flush in a `finally` around the archive loop, through a shielded task, so a cancellation
     mid-batch (even one that arrives while the workspace lock is being re-acquired) still commits the
     `archived` flags that `tabs.json` has already received instead of leaving memory and disk split;
   - on a failed commit, restores only the sessions still carrying the `archived_at` marker this batch
     wrote, quarantines **only those restored ids**, and puts back only the Workspace pointers this batch
     cleared (`dispatcher_session_id`, `resident_agent_*`) while they still hold their cleared value. The
     previous version quarantined every sampled id and reassigned the whole pre-loop row, so a session a
     concurrent actor had just unarchived could be paused, and an unrelated concurrent field edit on the
     Workspace row was overwritten;
   - writes task records, records lesson successes and emits Dot `task_committed` events only after the
     durable commit, and dispatches each touched workspace once.
2. **Bounded candidate discovery.** `readonly_no_code_change` is decided purely in memory. Tasks that
   still carry a `worktree_branch` on a local-target workspace go through `git_branch_is_merged`:
   duplicates are collapsed by `(repo, branch)` and the checks run through an `asyncio.Semaphore(8)`
   instead of one serial chain per task. `_resolve_existing_repo_path` falls back to the workspace path
   when a task's deleted worktree directory no longer exists. A task is reported as `mr_merged` when its
   branch is merged and only otherwise as `stale_over_<N>h`, so a merged *and* stale task keeps the more
   specific audit reason. `dry_run` returns before any transition work.
3. **Coalescible tab-state flushes** (`services/terminal_runtime/manager/state.py`,
   `manager/host.py`, `manager/retirement.py`). New `defer_state_save()` / `_request_state_save()` pair:
   `archive_tab` requests a save instead of forcing one, so a batch of N archives rewrites `tabs.json` /
   `tab_order.json` once. Live scopes are tracked as a **set of tokens**, not a depth counter: callers
   hold the scope across `await`, so two batches can overlap and exit in any order, and restoring an
   entry-time depth would strand the counter above zero the moment the inner scope finished first —
   silently disabling every later write. Whichever scope removes the last token flushes the pending write,
   including when it exits through an exception. `delete_tab` deliberately keeps its immediate
   `_persist_state()` because its crash contract requires the `_pending_stream_cleanup` reservation to
   reach disk before artifacts are discarded.
4. **Bulk archive endpoint** (`api/tabs.py`). Eligibility is decided up front, candidates are archived
   concurrently (semaphore 8) inside one `defer_state_save()` scope, and the response preserves the
   caller's original id ordering for both `archived_ids` and `skipped_ids`.
5. **Narrow single-workspace writes on session hot paths** (`sessions/lifecycle.py`,
   `sessions/cleanup.py`, `_chat.py`). `_archive_session_locked`, `_unarchive_session_locked`,
   `_delete_session_locked`, `_quarantine_failed_session_deletion`, the Chat pause/resume path and the
   agent-session-id path call `_save_workspace_state(workspace_id)` rather than `_save_state()`. Because
   `_persistence.py:123-133` states that the Workspace row lives only in the index, the new
   `_save_session_mutation` helper takes a `workspace_row_changed` flag: `_clear_retired_session_pointers`
   now reports whether it actually rewrote the row, and only that case falls back to the full save.
   Rollback snapshots in these paths restore both `sessions[...]` and (where relevant)
   `workspaces[...]`, so a narrow save can never leave the index describing a row that memory reverted.
   Two bounds on that narrowing: quarantining a session after a *failed* write keeps the full
   `_save_state()` (the index and the workspace state may already disagree there, and batched callers opt
   out with `persist=False` to re-commit once), and `_archive_session_locked(persist_state=False)` skips
   building the rollback deep copy that it would immediately discard.
6. **MASO archive sync was already detached.** `maso_session_archives.schedule()` creates a separate
   task and `_sync` bounds the HTTP call with `asyncio.timeout(2.0)`; the
   `MASO archive sync failed (TimeoutError)` lines in `backend.log` are those background warnings and do
   not add latency to the request. Batching reduces the number of `committed()` edges from one per task to
   one per affected workspace.

### Frontend

1. `usePendingApprovals.bulkCleanupWorkspace` now returns `BulkCleanupReviewResult`
   (`ok`, `dry_run`, `matched_count`, `closed_count`, `items`, `status`, `errorReason`,
   `errorMessage`) instead of `null`, aborts via `AbortController` after `BULK_CLEANUP_TIMEOUT_MS`
   (30 s), coalesces concurrent identical calls in `inflightCleanupByWorkspace`, and in `finally`
   starts a cache refresh for non-dry runs — without awaiting it, so a hung overview request cannot keep
   the button spinner and the toast waiting past the timeout already spent on the cleanup itself.
   A 504, a client abort, or a second click that legitimately returns `closed_count === 0` all realign
   the sidebar.
2. `buildBulkCleanupNotification` is the single mapping from result to toast, used by both
   `WorkspacePendingApprovals.vue` and `WorkspaceHeader.vue`:
   - timeout → `warning`「清理请求超时，后台可能仍在处理，已刷新待拍板列表」
   - other failure → `error`「清理历史评审单失败（<detail>），已刷新待拍板列表」
   - `closed_count > 0` → `success`「已清理 N 单…」（sidebar）/「已归档 N 单…」（header）
   - genuine zero match → `info`「暂无可自动清理的超期 / 已合入 / 只读评审单」
   Both surfaces then reset the active workspace board when a run closed at least one task **or** failed,
   so the workspace page and the sidebar cannot disagree; a genuine zero-match success leaves the board
   untouched. The sidebar only refreshes the board it actually owns (the active workspace), and
   `fetchBoard` rejections are swallowed after their own error toast so the cleanup notification stays
   authoritative.
3. Cache freshness: `lastFetchedAt` plus `refreshPendingApprovalsIfStale(maxAgeMs = 30_000)`, wired to
   `window.focus`, `document.visibilitychange`, `activeTabId` changes and `mode` switches in
   `ChatSidebar.vue` (listeners are removed on unmount; the sidebar stays mounted behind `v-show`, so a
   mode switch is the only signal that Workspace-mode actions changed the counter). A `fetchGeneration`
   counter prevents a slower, superseded overview response from overwriting a newer one, the overview
   request is bounded by its own `PENDING_APPROVALS_TIMEOUT_MS` (15 s) so a hung gateway cannot pin
   `overviewLoading`, `inflightFetch` is cleared against the promise it actually stores (the previous
   comparison could never match, which pinned a failed first fetch forever), and the stale refresh joins
   an in-flight request instead of issuing a second one when `focus` and `visibilitychange` fire together.
4. `ChatSidebar.archiveDormantTabs` takes the group key, disables the button and shows `归档中…` while a
   bulk archive is in flight, so repeated clicks cannot stack requests.

## Verification

- `./scripts/verify.sh backend-format` → PASS (873 files) after applying `black`/`isort` to the touched
  files. It also required a one-line import-group fix in
  `backend/tests/test_attention_topic_sleep_evolution.py`, which came in with `e79a53d7a` and already
  failed this gate on the base commit; the fix is whitespace only.
- `./scripts/verify.sh backend-types` → no error remains in any changed file. The 10 remaining errors are
  all `numpy` import/`Any` errors from `services/voice/**` and the `test_voice_*` modules, because this
  environment's `backend/.venv` does not have the optional `voice` extra installed (`numpy>=1.26` is
  declared in `backend/pyproject.toml`).
- `pytest tests -q` with the six `numpy`-broken `test_voice_*` files ignored (the remaining voice tests
  still run) reports `15 failed, 8872 passed, 29 skipped, 26 errors` in 563 s on an otherwise idle machine,
  with the same 15 failures as the pre-rework run. None of those come from this change:
  - the 26 errors are `tests/test_terminal_replay.py` setup failures
    (`playwright._impl._errors.Error: BrowserType.launch: Executable doesn't exist` — no browser binary is
    installed on this machine);
  - 14 of the 15 failures reproduce on the pristine base commit: `git archive e79a53d7a backend` into a
    scratch directory and running the same node ids there fails the same 14 tests
    (`test_ci_health.py` ×6 subprocess-diagnostics cases, `test_task_storage_contract.py` ×4,
    `test_filesystem.py::test_list_defaults_to_home_when_no_path`,
    `test_feishu_channel_dispatch.py::test_scheduled_inbox_defers_while_feishu_batch_active_and_wakes_on_promotion`,
    `test_antigravity_native.py::test_persistent_tailer_recovers_mid_turn_transient_404_with_conversation_continuation`,
    `test_agent_stream_native.py::test_claude_timeout_fallback_keeps_explicitly_disabled_proxies_disabled`);
  - the fifteenth, `tests/test_workspaces.py::test_monitor_surfaces_worker_prompt_stuck_in_input`, passes
    when run alone on this branch and only fails in the full-run order.
- Two extra failures appeared in two earlier full runs that overlapped with other pytest and gate
  processes: `test_shell_signal_guard.py::test_direct_run_keeps_extra_out_of_the_name_slot` and
  `::test_exec_fallback_keeps_the_callers_blocked_signals`. Both failed with `143` on a plain `printf`
  child, i.e. the guarded child received `SIGTERM` from outside rather than the guard mis-handling a
  signal; `guard.run` blocks `SIGTERM` in the parent and forwards the signal it absorbs to the child group,
  so any process-wide `SIGTERM` lands only on that child. Both pass in isolation (68 passed) and together
  with their alphabetical neighbours (102 passed), and the idle re-run above (same command, no concurrent
  work) reproduces none of them. This file and the `agent_stream` provider package it imports are
  untouched by the diff.
- Targeted backend suites covering every touched module
  (`test_workspace_consolidation_and_search.py`, `test_tabs.py`, `test_workspace_sessions.py`,
  `test_cli_reuse_lifecycle.py`, `test_maso_session_archive.py`, `test_ttyd_manager.py`,
  `test_demand_patrol_triage.py`, `test_workspaces.py`) → 580 passed. That includes:
  - `test_bulk_cleanup_review_batches_persistence_and_isolates_workspaces`: 32 review tasks (merged /
    read-only / stale mix, one worktree path that no longer exists) assert `full_save_calls == 0`,
    `ws_save_calls <= 2`, only the target workspace is saved and `tab_save_calls == 1`;
  - `test_bulk_archive_tabs_coalesces_state_save_and_preserves_order`;
  - `test_defer_state_save_coalesces_batch_saves_and_flushes_after_failure`, which also covers an aborted
    scope and empty scopes;
  - `test_defer_state_save_survives_out_of_order_overlapping_scopes`, which interleaves two scopes across
    `await` so the *outer* one exits first and asserts the pending write still flushes and the next
    request writes immediately;
  - `test_archive_session_reports_the_transition_and_cleared_pointers`: the hook fires once, hands back the
    pre-archive image and the cleared `dispatcher_session_id`, and does not fire for an already-archived
    no-op;
  - `test_bulk_cleanup_commits_archived_sessions_cancelled_after_transition`: the archive call is cancelled
    after the in-memory transition and the workspace is still saved, so `tabs.json` cannot move alone;
  - `test_bulk_cleanup_failure_quarantines_only_restored_sessions`: a session a concurrent actor
    unarchived keeps its own state while only the restored session is quarantined, and an unrelated
    concurrent rename of the Workspace row survives the rollback;
  - `test_bulk_cleanup_failure_restores_the_cleared_pointer_it_owns`: the cleared
    `dispatcher_session_id` comes back while the concurrent rename stays;
  - `test_bulk_cleanup_staging_failure_rolls_back_already_staged_tasks`: a failure in the *first* staging
    loop leaves every earlier task at `review`.
- `./scripts/verify.sh frontend-types`, `frontend-lint`, `frontend-tests`, `frontend-build`, `docs` → PASS.
- `node --test tests/pendingApprovals.test.mjs` → 3 passed (success / zero / timeout / HTTP failure
  mapping, concurrent-call coalescing versus a dry run, stale-TTL refresh and in-flight joining, and a
  504 component test that asserts a warning toast, refreshed cards and one board reset).
- `./scripts/verify.sh check-staged` → PASS for the staged change set.

## Independent cross review

Three read-only reviewers audited the branch before commit: A (locking and persistence contracts),
B (performance and event-loop blocking), C (frontend state machine, UX and repository conventions). Each
reported `VERDICT: fix-required`; the actionable findings were fixed and are covered by the tests above:

- `defer_state_save()` could strand its depth counter above zero when two batches overlapped and the inner
  scope exited first, which would have silently disabled every later `tabs.json` write until restart
  (A/B/C). Replaced the counter with a set of live scope tokens.
- Cancellation mid-batch left `tabs.json` saying `archived` while the workspace state never committed, and
  the rollback quarantined sessions before restoring them (A/B). The flush now runs in a `finally`,
  restores every session first, quarantines with `persist=False`, re-commits once, and re-raises
  `CancelledError` instead of swallowing it.
- The batch staging loop was outside the rollback `try` (A). Failures there now restore the snapshot.
- Quarantine had lost the index rewrite that made memory and disk agree after a failed save (A). It keeps
  the full save, with `persist=False` for batched callers.
- `_archive_session_locked` built a whole-workspace rollback deep copy per session even with
  `persist_state=False` (B). Now skipped.
- The reviewer-session loop logged a spurious `KeyError` traceback for sessions that
  `_cleanup_reviewer_for_terminal_task` had already popped (B). Those ids are skipped.
- A hung overview request kept the cleanup spinner, the toast and `overviewLoading` alive past the client
  timeout, and `inflightFetch` was never cleared (C). The overview is now bounded by its own abort timer,
  the refresh is not awaited by the cleanup result, and the in-flight promise is tracked correctly.
- `workspaceStore.fetchBoard` rejections escaped the click handlers (C). Both call sites catch them after
  their own error toast.
- The stale counter could stay stuck after Workspace-mode actions (C). A `mode` watcher now refreshes.
- The dry-run coalescing assertion proved nothing (C). It now runs a dry and a real cleanup concurrently
  and asserts two POSTs.
- Working-log and `CHANGELOG.md` claims that did not match the code were corrected: the staleness check
  runs after the merge check, `_delete_session_locked` is the real method name, a workspace pays up to two
  saves, and the board is only reset when a run closed something or failed.

### Rework after blind review (round 1)

The independent blind reviewer (`sa-844b22fb30cb`) approved the batching, token coalescing, save narrowing
and frontend work but returned two P1 persistence findings and one P2 on the new deferred Chat-commit path.
All three reproduced against the committed code and are fixed:

- **P1: a cancellation could record nothing and then flush `tabs.json` alone.** `_await_lifecycle_cleanup`
  shields the archive task and only re-raises the cancellation *after* the task finishes, so the session
  does reach `archived=True` in memory; the previous code sampled the session with `await
  archive_session(...)` and appended the rollback image afterwards, so the append never ran when the caller
  was cancelled, and `_commit_batch_archived_chat_sessions()` returned early when that was the only
  session. The archive now reports the transition through `on_archived` from inside `_archive_session_locked`
  (synchronous, under the workspace and pump locks), which also makes a concurrent already-archived no-op
  record nothing instead of being rolled back and quarantined.
- **P1: the failure path quarantined unmarked sessions and replaced the whole Workspace row.** The loop
  restored only entries whose `archived_at` still matched the marker, but quarantined *every* sampled id;
  it also reassigned the pre-loop row image, discarding any concurrent edit made while the lock was
  released. Restored ids are now collected and only those are quarantined, and the rollback reassigns only
  the pointer fields `_clear_retired_session_pointers` reported as cleared, and only while they still hold
  their cleared value.
- **P2: the rollback `try` started after the first staging loop**, so a failure there left earlier tasks
  `done` in memory. The `try` now starts immediately after the snapshot.

The batch commit in the `finally` also runs as a shielded task (`_await_lifecycle_cleanup`), so a
cancellation arriving while the workspace lock is being re-acquired cannot skip the write.

Deliberately not changed, recorded as limits instead: the first `tabs.json` write of a `delete_tab` stays
immediate (crash contract), terminal worker sessions still commit once per session, `stale_over_<N>h`
tasks that also carry a branch still cost one deduplicated merge check (so the `mr_merged` reason stays
precise), and two concurrent `POST /api/tabs/bulk-archive` calls can both report the same still-idle tab
id in `archived_ids` because `archive_tab` is idempotent.

## Known limits

- `delete_tab` still performs `_persist_state()` per retired tab because its crash-consistency contract
  requires the pending-cleanup reservation to be durable before artifacts are discarded. Bulk review
  cleanup therefore still pays up to two `tabs.json` writes per deleted non-CHAT reviewer tab; the much
  larger all-workspace rewrite and the serial git phase are gone.
- Non-CHAT (terminal) worker sessions are deleted through `_delete_session_locked`, which commits once per
  session. The reported 34-task scenario is Chat workers, which the batch covers with two saves.
- `_save_workspace_state` still serializes and fsyncs on the event loop. The change removes the repeated
  full rewrites and the serial git phase; moving the remaining single save per workspace off the loop
  would need a separate change to `_persistence.py`.
- MASO archive sync fans out one detached task per committed identity with no semaphore. It does not add
  request latency, but it is still unbounded.
- The 30 s client timeout is shorter than the gateway's 60 s on purpose: the user gets an actionable
  "still working in background" message and a refreshed cache, instead of a spinner.
