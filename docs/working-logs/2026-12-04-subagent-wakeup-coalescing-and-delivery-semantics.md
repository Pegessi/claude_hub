# 2026-12-04 — Sub-agent Wakeup Coalescing, Collected-Notification Retirement & Delivery Failure Semantics

## Background & Root Cause Diagnosis

Read-only inspection of source code (`subagents.py`, `subagent_parent_notify.py`,
`chat_message_inbox.py`, `messages.py`, `subagentJump.ts`,
`ChatSubagentWaitingFooter.vue`, `ChatNativeSubagentOverlay.vue`) and runtime
records in `~/.claude_hub/storage.sqlite3` identified the root causes behind two
recurring multi-agent collaboration issues:

### 1. Serial Notification Backlog & Long-Term State Drift in the Parent Chat

- **Already-collected results were never retired from `ChatMessageInbox`**:
  `claude-hub agent run --background` defaults to `notify_parent="always"`, which
  immediately enqueues a `ChatMessageEnvelope(kind="subagent_result")` into
  `ChatMessageInbox` as soon as the subagent turn terminates. When the parent
  Chat was still in an active turn (or Goal review), the parent agent frequently
  collected the finished subagent result directly via `claude-hub agent result`
  (`GET /api/subagents/{id}/turns/...` -> `wait_turn(..., collect=True)`),
  setting `turn.caller_collected_at`. However, `wait_turn` never retired the
  unsent notification from `ChatMessageInbox` or updated
  `turn.parent_notify_status` to `"skipped"`.
  - **Runtime evidence (`e348ba19-5b7c-46eb-aae8-83c1a892d7eb`)**: 3 MASO
    subagents (`sa-db1ed5e70e06`, `sa-f7fa6be81e89`, `sa-f9e56dd06755`) failed
    with daily quota exhaustion at `09:58:40Z`–`10:01:26Z` and 1 Cursor subagent
    (`sa-f404e9e938f4`) completed at `10:30:48Z`. The parent turn (`03442e87`)
    collected all 4 results directly via `claude-hub agent result` between
    `09:59:15Z` and `10:30:49Z`. Yet all 4 `subagent_result` envelopes
    (`4ca8c298`, `26496d5c`, `a4db19d5`, `6e8bc662`) remained queued in
    `ChatMessageInbox` and fired 4 obsolete turns 48 minutes later
    (`10:47:44Z`–`10:48:09Z`).
  - **Runtime evidence (`7afbf890-7709-4256-b363-179d2e9f394c`)**: Subagent
    `sa-44d5a4a90e83` completed at `10:32:35Z` (`e569ce7b` queued) and was
    collected by the parent at `10:40:24Z`, but `e569ce7b` sat queued for 2 hours
    until `12:41:34Z`, injecting an outdated review from 3 commits earlier.
- **No coalescing of pending `subagent_result` envelopes in `ChatMessageInbox`**:
  Every finishing subagent created a separate `ChatMessageEnvelope`, and
  `ChatMessageInbox.pump()` dispatched `active[0]` strictly one message per full
  parent LLM turn, causing $N$ sequential turns when $N$ subagents finished
  while the parent was busy.
- **No live sibling subagent status snapshot in wakeup messages**:
  `format_parent_wakeup_message()` only included the single triggering subagent
  turn without summarizing sibling subagents for the same `parent_tab_id` that
  were still `running` or awaiting delivery.

### 2. Sticky `failed deliver` After Sub-agent API Crashes or Cancelled Parent Turns

- **Cancelled or steered parent wakeup turns were mapped to `parent_notify_status = "failed"`**:
  In `SubagentService.observe_parent_notification_terminal()`,
  `state == "cancelled"` mapped to `turn.parent_notify_status = "failed"` with
  `turn.parent_notify_error = "Parent notification cancelled"`. In `e348ba19`,
  `7afbf890`, and `5825312d` (`sa-0c86a70b7410`), the wakeup message had already
  been delivered into the parent Chat (`TURN_STARTED` persisted,
  `submission_started = True`), and the user subsequently stopped or steered that
  parent turn. Marking `parent_notify_status = "failed"` caused
  `ChatSubagentWaitingFooter.vue` to permanently display
  `⚠ Could not deliver <name> result · Parent notification cancelled` whenever
  the parent Chat was idle.
- **Parent-turn execution errors after wakeup acceptance were conflated with notification delivery failure**:
  In `ChatMessageInbox.completed()`, if an already-accepted (`submission_started`)
  `subagent_result` wakeup turn ended with `status="failed"` in the parent Chat,
  the inbox marked the envelope `"failed"`, reporting a delivery failure even
  though the subagent result prompt was already in the parent Chat timeline.
- **Sub-agent execution errors (`turn.error`) were omitted from `SubagentSummary`**:
  `SubagentSummary.of()` computed `last_summary = subagent_summary_text(last.final_text)`,
  which was `None` whenever a subagent failed or timed out (`final_text=None`).
  After the 3s auto-archive grace period (`closed=True`), the dock chip fell
  back to generic `"Subagent closed"` instead of surfacing `turn.error`, and
  `subagentWaitingNotice` did not filter out `last_caller_collected=True` turns
  from `failedDeliveries` / `pendingDeliveries`.

## Solution Summary

1. **Coalesced `subagent_result` Delivery & Live Sibling Status Sync**:
   - `ChatMessageInbox.enqueue_subagent_result()` now folds multiple unsent
     (`state in {"queued", "waiting"}`, `not submission_started`)
     `subagent_result` notifications for the same `(tab_id, incarnation)` into a
     single consolidated wakeup envelope (`turn_metadata["hub_message"]["subagent_results"]`),
     bounded within the 64 KiB envelope limit.
   - `format_parent_wakeup_message()`, `format_coalesced_subagent_wakeup()`, and
     `refresh_subagent_wakeup_message()` attach a live `[Parent Sub-agents Status]`
     snapshot (refreshed at `_submit` dispatch time in `messages.py`) so the
     parent Chat immediately perceives all completed/failed results and any
     still-running sibling subagents in one turn.
   - `apply_parent_notification_terminal()` updates all subagent turns sharing a
     coalesced `parent_notify_message_id`.
2. **Automatic Retirement of Already-Collected Notifications**:
   - When a terminal subagent turn is collected via `wait_turn` (`GET /turns/latest`
     or `GET /turns/{turn_id}` with `wait=0`), `retire_collected_turn_notification()`
     and `ChatMessageInbox.retire_subagent_result()` remove that subagent turn
     from any unsent inbox envelope (or cancel the envelope when empty) and set
     `turn.parent_notify_status = "skipped"`, preventing stale duplicate turns.
3. **Clear Sub-agent Failure vs Notification Delivery Semantics**:
   - `apply_parent_notification_terminal()` maps `"cancelled"` to
     `parent_notify_status = "skipped"` (`parent_notify_error = None`), and
     `SubagentService.start()` heals persisted `"Parent notification cancelled"`
     records to `"skipped"`.
   - `ChatMessageInbox.completed()` treats an already-submitted
     (`submission_started = True`) `subagent_result` wakeup turn that ends with
     a non-cancelled parent turn error as `"completed"` (delivered to the parent
     Chat transcript) rather than a notification delivery failure.
   - `SubagentSummary.of()` populates `last_summary` from `last.final_text or last.error`
     and exposes `last_error`.
   - Frontend `subagentJump.ts`, `hubSubagentThread.ts`,
     `ChatSubagentWaitingFooter.vue`, and `ChatNativeSubagentOverlay.vue`
     preserve failed/timeout status across auto-close, exclude
     `lastCallerCollected` chips from `failedDeliveries` / `pendingDeliveries`,
     include `parentNotifyStatus === 'queued'` in `pendingDeliveries` and active
     2s polling (`useParentSubagents.ts`), and provide a `Dismiss` action on
     failed delivery notices.

### 3. User `steer` Interrupting Parent Chat × Multi-Agent Collaboration (Scenarios A, B, C)

Read-only forensic analysis across all 37 parent tabs with subagents in
`~/.claude_hub/storage.sqlite3` identified 10 parent tabs where user `steer`
interacted with subagents (`5825312d-1ffd-42a7-bcce-6ab4fe1020e2`,
`e348ba19-5b7c-46eb-aae8-83c1a892d7eb`, `7afbf890-7709-4256-b363-179d2e9f394c`,
`1a291503`, `5860990e`, `604b4ad3`, `dd1f7341`, `f10c81d9`, `f5283d3e`,
`f5e8d038`), exposing three failure modes across Scenarios A, B, and C:

- **Scenario A & B — Pre-steer queued `subagent_result` envelopes hijacked the conversation after the steered turn finished (`5825312d`)**:
  In `5825312d`, subagent `sa-0c86a70b7410` timed out at `07:38:16Z` while
  parent turn `6bcdffe2` was running, queueing `57c1e4ad` in `ChatMessageInbox`.
  The user steered `6bcdffe2` at `07:43:27Z` (`fdecb6cf`,
  `"这个agent还没整理出来分支吗。。"`) and steered again at `07:43:34Z`
  (`63e4e05a`, `"我们优先把分支整理出来"`). Because Web/Goal `steer` dispatches
  directly via `send_to_native` without consulting `ChatMessageInbox`, the
  steered parent turns had no visibility into the queued `subagent_result` or
  live subagent states, and as soon as `63e4e05a` stopped at `07:44:52Z`,
  `ChatMessageInbox` pumped the stale pre-steer `57c1e4ad` at `07:44:54Z`
  (`seq=1163`), hijacking the session for 13 minutes until the user steered it
  again at `07:58:14Z` (`seq=1341`).
- **Scenario A & C — Active-steer vs fallback-steer provider lifecycle divergence on in-flight `subagent_result` wakeup turns**:
  - On active-steer providers (`supports_active_steering=True`: MASO
    `send_timing="next_turn"`, Codex `turn/steer`, Claude persistent stdin),
    steering an in-flight `subagent_result` wakeup turn emits
    `TURN_COMPLETED(status="cancelled", steered=True)` while the provider turn
    continues in-place. `observe_completion()` and `inspect_chat_delivery()`
    previously ignored `steered=True`, treating the in-place steered wakeup turn
    as `"cancelled"` (`parent_notify_status="skipped"`) and calling
    `inbox.wake()` mid-steer.
  - On fallback-steer providers (`supports_active_steering=False`, e.g., Cursor,
    or when `steer_active_turn()` returns `False`), `SessionTailer.send_message`
    calls `_cancel_active_turn_locked(await_teardown=True)` before starting the
    replacement turn. During the teardown-to-send gap, `transport.turn_in_flight`
    dropped to `False` (opening a race window for `default_is_tab_busy()` and
    `inbox.pump()`), and an interrupted in-flight `subagent_result` wakeup turn
    lost its context when replaced by the steered turn.

#### Fixes for `steer` × Sub-agent Collaboration & P2 Inbox Edge Cases

- **Steer subagent context absorption (`subagent_parent_notify.py`, `dispatch.py`, `chat_message_inbox.py`)**:
  When a parent Chat turn is dispatched with `delivery="steer"` in
  `send_to_native()`, `peek_subagent_context_for_steer()` collects any unsent
  (`queued` / `waiting`) `subagent_result` envelopes for that tab (plus any
  in-flight `subagent_result` wakeup turn being replaced by a fallback steer)
  together with live `[Parent Sub-agents Status]` for running siblings, and
  appends the bounded context block to the provider-bound prompt while keeping
  `visible_text` equal to the user's clean steering message. Once
  `manager.send_message()` succeeds, `complete_steered_subagent_notifications()`
  marks the absorbed inbox envelopes `"completed"`
  (`parent_notify_status = "delivered"`), preventing stale post-steer wakeup
  replay.
- **Cross-provider steer lifecycle alignment (`messages.py`, `chat_message_inbox.py`, `session_state.py`, `input.py`, `manager.py`)**:
  - `observe_completion()` and `inspect_chat_delivery()` now honor
    `event.payload.get("steered")`: an accepted turn completed with
    `steered=True` is recorded as `"completed"` (`parent_notify_status = "delivered"`)
    and does not trigger a spurious `inbox.wake()` mid-steer.
  - `SessionTailer` tracks `_steer_in_progress` across the fallback-steer
    teardown-to-send transition, and `TailerManager.turn_in_flight()` includes
    `_steer_in_progress` so `default_is_tab_busy()` and `inbox.pump()` never
    observe a false-idle gap during fallback steering.
- **Inbox P2 boundary fixes (`chat_message_inbox.py`)**:
  - In `enqueue_subagent_result()`, `return existing.receipt()` is executed for
    both new and `same_turn` coalesced entries (after `max_pending` / `max_bytes`
    validation) so a crash-recovered re-entry for the same `(subagent_id, turn_id)`
    with a new `call_id` returns the existing receipt idempotently instead of
    falling through to create a duplicate envelope.
  - In `reconcile()`, an accepted (`submission_started=True`) `subagent_result`
    envelope whose parent turn evidence is `proof.state == "failed"` now
    converges to `"completed"` (`parent_notify_status = "delivered"`), matching
    `completed()`.
