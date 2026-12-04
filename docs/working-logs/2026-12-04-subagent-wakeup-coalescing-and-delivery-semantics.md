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
     and provide a `Dismiss` action on failed delivery notices.
