# 2026-11-28 — Unified Cross-Provider Subagent Wakeup, Runtime Guardrails & Waiting Footer

## Background & Root Cause

In Claude Hub Web Chat, non-MASO providers (observed on Cursor + Gemini 4 Carbon)
could finish a parent turn while background `claude-hub agent run` subagents were
still running. Three separate gaps combined to leave the parent Chat silently
stalled:

1. **No parent-Chat wakeup on Hub subagent completion**: `SubagentService` wrote
   child results to `subagents.json` and auto-closed non-kept children after 3s,
   but had no callback into `ChatMessageInbox` to resume the parent Chat once a
   background/uncollected child completed.
2. **Provider-asymmetric runtime protection**: Only MASO set
   `keep_alive_when_idle = True` and deferred idle settlement across active
   subagent trees. Non-MASO providers were still subject to the 300s idle transport
   reap (`IDLE_TTL_S`) even while background Hub/native subagents were running,
   and `watchdog.py`'s `_waiting_for_external_activity()` did not recognize active
   native subagent threads (risking false 600s inactivity timeouts).
3. **Invisible cross-turn waiting state in the Chat timeline**: Once the parent
   turn ended, running Hub subagents only appeared in the top-right `Agents` dock
   pill (`• N done` / `• N active`). The main timeline showed no waiting indicator
   or manual recovery control if delivery failed, and `ChatMessageInbox.vue`
   rendered generic `Hub message <id>` labels.

## Design Summary

Implemented uniformly in the shared framework layer (no provider-specific hacks):

- **Backend Subagent Wakeup (`Slice A`)**:
  - Added `notify_parent: "auto" | "always" | "never"` and durable delivery fields
    (`caller_collected_at`, `parent_notify_status`, `parent_notify_message_id`,
    `parent_notify_error`, `parent_notified_at`) on subagent models/records.
  - Extended `ChatMessageInbox` with `kind="subagent_result"`, optional
    `receipt.label`, FIFO queuing, and terminal observer callbacks into
    `SubagentService.observe_parent_notification_terminal()`.
  - Added `auto` 2s grace logic (skips only when synchronously collected while the
    parent turn is still busy; wakes otherwise), `always` immediate delivery
    (default for `claude-hub agent run --background`), `never` opt-out (used by
    Goal strict review and workspace review subagents), startup reconciliation of
    stale `pending` notifications to `failed`, and manual retry endpoint
    `POST /api/subagents/{subagent_id}/notify-parent`.
- **Agent-Stream Runtime Guardrails (`Slice B`)**:
  - Added `SessionCore.has_pending_background_work()` hook (default `False`).
  - Added side-effect-free `has_running_hub_subagents(tab_id)` lookup.
  - Tracked `_active_subagent_threads` from `provider_status == "subagent_lifecycle"`
    events, exempted active subagent threads from 600s inactivity timeouts (while
    keeping hard ceilings intact), and unified idle-reap protection via
    `_native_idle_protected()` with double-checking under `_send_lock`.
- **Frontend Waiting Footer & Inbox Labels (`Slice C`)**:
  - Added `ChatSubagentWaitingFooter.vue` inside `ChatTimeline.vue` for idle
    non-managed parent Chats when subagents are running, awaiting auto-delivery,
    or failed delivery (with adaptive 2s/5s polling and zero idle timers).
  - Exposed delivery metadata and one-click `Deliver to chat` retry in both the
    timeline footer and `ChatNativeSubagentOverlay.vue`.
  - Updated `ChatMessageInbox.vue` to render `receipt.label` when provided.

## Verification

- `./scripts/verify.sh all`: 9/9 standard targets PASS (`docs`, `checkout-safety`,
  `backend-format`, `backend-types` 733 files, `backend-tests` 8,066 passed / 85%
  coverage, `frontend-lint`, `frontend-types`, `frontend-tests` 1,595 passed,
  `frontend-build`).
- `browser-mocks` (Node `v24.21.0` + Playwright Chromium): 23/25 PASS including
  all subagent/inbox/timeline suites (`browser_subagent_jump_card.py`,
  `browser_chat_subagent_region.py`, `browser_native_subagent_dock.py`,
  `browser_agent_inbox.py`, `browser_chat_queue_activation.py`, etc.); the 2
  failures (`browser_agent_workspace_task_create.py`, `browser_workspace_detail.py`)
  are pre-existing on `main` (`d23c8abc`) and touch untouched workspace routes.
- Independent read-only cross-provider review via Claude (`sa-c711def7c09e`):
  0 P0 / 0 P1 findings; applied P2 hardening (`self._shutting_down = False` on
  `SubagentService.start()`, short-circuiting `_native_idle_expired()` before
  `_native_idle_protected()` in `native_consumer.py`).

## 2026-11-30 — Rebase & Integration with `main` (`3622fdc5`) Refactors

Rebased onto `main` (`3622fdc5`) and integrated our subagent guardrails with
`main`'s newly landed architecture refactors:

- **Persistent Claude `stream-json` idle process reaping (`9e814e4d` / `786e4518`)**:
  - Extended `ClaudeSession.reap_idle_process_if_expired()` to defer tearing down
    the warm persistent `claude` subprocess while `has_pending_background_work()`
    or running Hub subagents for `self.session.tab_id` exist (preserving
    `_idle_since` so idle reaping completes once subagents finish if no wakeup
    arrives, while subagent wakeups reuse the warm `stdin` directly).
  - Guarded `native_consumer.py`'s `reap_idle_process_if_expired()` polling path
    with `not self._native_idle_protected(transport)` (outside and inside
    `_send_lock`).
- **Active-turn EOF auto-recovery (`78763968`) & native active steering**:
  - Added `and not self._active_subagent_threads` to `native_consumer.py`'s
    `recover_active_turn_after_eof()` check so turns with already-running native
    subagent threads are never blindly replayed on EOF.
  - Verified native active steering (`input.py`) preserves
    `_active_subagent_threads` alongside `_active_tool_call_origins`, while
    steering fallback (`cancel_active_turn`) clears it via
    `_reset_turn_watchdog_state()`.
- **Context budget & file-size guardrails**:
  - Verified `backend/tests/test_context_budget.py` passes with our
    `providers/guidance.py` updates and `backend/claude_hub/services/subagents.py`
    remains under the 1,500-line ceiling (1,464 lines).
- Added dedicated regression tests in
  `backend/tests/test_subagent_runtime_guardrails.py` covering persistent Claude
  idle-reap deferral, active-EOF subagent protection, and native active steering
  preservation/fallback clearing.
- Re-verified on `3622fdc5`:
  - `./scripts/verify.sh all` (with `CLAUDE_HUB_VERIFY_SHARDS=4`): 9/9 PASS
    (`docs`, `checkout-safety`, `backend-format`, `backend-types`, `backend-tests`
    8,194 passed / 85% coverage, `frontend-lint`, `frontend-types`,
    `frontend-tests` 1,615 passed, `frontend-build`).
  - Independent read-only cross-provider review via Codex (`sa-e9921ef0d4fe`):
    0 P0 / 0 P1; fixed P2 in `subagent_review.py:_get_live_subagent_service` so
    `service._shutting_down is True` returns `None` even when
    `_subagent_task_review_enabled` is enabled.
  - Added `/api/token-usage` mock stub to touched `browser_subagent_jump_card.py`
    (introduced on `main` by `2e01e5bd`); verified `browser_subagent_jump_card.py`
    passes cleanly under Playwright Chromium.
- Cross-Review & Slim refinement pass:
  - **Correctness**: isolated `ChatMessageInbox.on_terminal` observer failures
    inside `_change()` so observer exceptions cannot abort state transitions or
    `scheduled_changed`; fixed missing `_active_tool_call_origins.clear()` on
    fatal persistent EOF by unifying all 8 turn-boundary clears behind
    `WatchdogMixin._clear_turn_tracking_state()`; removed misleading stale
    `delivered` button state in `ChatNativeSubagentOverlay.vue` and keyed
    `deliveryError` reset on `row?.key`.
  - **Restraint / Slimming**: consolidated duplicated Hub subagent lookup into a
    single `subagent_parent_notify.has_running_hub_subagents()` (removing the
    duplicate `_has_running_hub_subagents()` in `providers/claude.py` and dead
    `list_subagents` fallback in `tailer.py`); extracted
    `_resolve_notify_parent()` in `cli/commands/subagents.py`.
  - **Performance**: added O(1) lock-free `ClaudeSession.idle_process_reap_due()`
    pre-check so `native_consumer.py` skips `_send_lock` and subagent checks on
    every 200ms idle tick until the 240s TTL actually expires; added O(1)
    `if not self._tasks: return False` fast-path to
    `SubagentService.has_running_for_parent()` without allocating a full
    `list(self._subagents.values())` copy.

