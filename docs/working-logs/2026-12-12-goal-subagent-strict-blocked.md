# Goal blocked reasons, Strict Review gating, and background sub-agent delivery

Date: 2026-12-12
Task: `804a9268-c77e-4e3a-af14-317472361c91`
Base: `main@3de19a8a2c`
Branch: `feat/goal-sub-agent-strict-blocked-804a9268`

## Problem

When a Hub-managed Chat Goal had `strict_review=True` enabled, any transition into
`GoalRunStatus.BLOCKED` was treated by `api/routes/agent_stream/messages.py`
(`_background_result_goal_block`) as waiting on a strict cross-review decision:

```python
if goal.strict_review:
    return (409, "Waiting for the Goal's review decision")
```

Because `GoalRun` did not record *why* a Goal entered `blocked`, a worker turn
that launched background Hub sub-agents (`claude-hub agent run --background`) and
yielded `<goal-status state="blocked">...</goal-status>` while waiting for them
was indistinguishable from a Goal paused after a strict cross-review round or a
branch-push failure.

Two user-visible failures followed directly from that missing distinction:

1. **Backend delivery deadlock (409 loop)**: When the background sub-agents
   finished, `ChatMessageInbox` tried to deliver the coalesced `subagent_result`
   envelope, received `409 Waiting for the Goal's review decision`, and parked
   indefinitely until a user manually steered or resumed the Goal.
2. **Contradictory frontend status indicators**: `ChatSubagentWaitingFooter.vue`
   read only `subagentDock` (`parentNotifyStatus in {"pending", "queued"}`) and
   unconditionally displayed `"Sub-agent result ready · delivering to this chat…"`,
   while `ChatMessageInbox.vue` independently polled the inbox and displayed
   `"Waiting · Waiting for the Goal's review decision"` alongside `GoalStatusBar`
   showing `"Blocked"`.

## Read-only production evidence

Production state (`<runtime home>/storage.sqlite3`, 181 Goals, 6,675 chat
messages including 208 `subagent_result` envelopes, 514 sub-agents) was queried
strictly read-only (`file:...?mode=ro`), paired with `stream_events`
`turn_started` timestamps to measure actual queue wait time
(`turn_started - envelope.created_at`) separately from parent turn runtime:

- **Tab `a5a117e0` (`oncall (copy)`) / Goal `81df1005` / inbox `8f36f0f1` — confirmed deadlock**:
  - `strict_review=True`, `strict_review_rounds=0`, `strict_review_history=[]`
    (no strict cross-review round had ever started).
  - Three background sub-agents launched at `04:37:06Z`–`04:37:10Z`:
    - `sa-1ce99110f9e9` (`impl-backend-B-spawner-scripts`, `completed` at `04:58:31Z`)
    - `sa-a28866253ec9` (`impl-backend-A-api`, `timeout` at `05:07:08Z`)
    - `sa-5f18da03d355` (`impl-backend-C-conductor`, `timeout` at `05:07:14Z`)
  - All three coalesced into `msg 8f36f0f1` (`created=04:58:31Z`), hit the
    `goal.strict_review` 409 gate with `attempts=0`, and remained parked for
    **6,504 seconds (1h48m24s)** until manual intervention at `06:46:56Z` absorbed
    them during steer/resume.
- **Tab `9e5ae9b5` (`serving (copy)`) / inbox `f82ce5b6` — no Goal conflict**:
  - `goals=[]`; two timed-out sub-agents (`sa-ea6fa5a279be`, `sa-d766a52dc262`)
    coalesced at `04:26:23Z` and started a parent turn **2 seconds later**. The
    2,288 s `updated_at - created_at` span was the parent turn's own execution
    duration, not delivery parking.
- **Tab `15309668` (`Tab 51`, `6c1fb4d4` / `274c502b` / `77848217`) and Tab `a4206dba` (`Tab 51 (fork)`, `a047f0d8`) — normal direct collection**:
  - Each parent turn explicitly collected child output via `claude-hub agent result`,
    retiring the unsent inbox notification (`state=cancelled`, `notify_status=skipped`,
    `attempts=0`). Not a Goal deadlock.

## Audit of all `GoalRunStatus.BLOCKED` write sites

Every code path in `backend/claude_hub/services/goal_run/` that writes
`GoalRunStatus.BLOCKED` was audited and classified:

| Write site | Trigger | `GoalBlockedReason` | Must block `subagent_result`? |
| --- | --- | --- | --- |
| `controller.py` (`on_turn_completed`) | `planning_turn or planned_now` | `plan_approval` | Yes (`Waiting for the Goal's plan approval`) |
| `controller.py` (`on_turn_completed`) | `signal == "needs_input"` (non-plan) | `needs_input` | No (delivers as standalone background turn; Goal stays blocked) |
| `controller.py` (`on_turn_completed`) | `signal == "blocked"` with running/undelivered auto-notifying sub-agents | `waiting_subagents` | No (auto-resumes Goal continuation via `resume_for_subagent`, folding result into continuation prompt) |
| `controller.py` (`on_turn_completed`) | `signal == "blocked"` with no pending sub-agents | `worker` | No (delivers as standalone background turn; Goal stays blocked) |
| `controller.py` (`on_turn_completed`) | `signal == "complete"` with `next_round > effective_limit` | `strict_review` | Yes (`Waiting for the Goal's review decision`) |
| `controller.py` (`_recover_missing_signal_locked`) | signal-recovery retry exhausted | `signal_recovery` | No (delivers as standalone background turn; Goal stays blocked) |
| `review_execution.py` (`_run_strict_review_task`) | reviewer runtime error / impasse / max rounds | `strict_review` | Yes (`Waiting for the Goal's review decision`) |
| `review_context.py` (`block_unverifiable_push`, 4 callers) | branch push cannot be verified or push retries exhausted | `strict_review_push` | Yes (`Waiting for the Goal's branch push decision`) |
| `native.py` (`_apply_native_state`) | provider-native status sync | `None` (provider owns blocking) | Yes (`Waiting for the provider Goal to release ownership`) |

Leaving `GoalRunStatus.BLOCKED` via `GoalRunStore.put()` unconditionally resets
`goal.blocked_reason = None` so stale reasons can never leak across transitions.

## Complete Goal state x Sub-agent delivery conflict matrix

| Goal state | Previous behavior | New behavior |
| --- | --- | --- |
| Hub `active`, live continuation, injectable | Joins active continuation in place | Unchanged |
| Hub `active`, `strict_review_in_progress=True` | `409` park | Unchanged (review sub-agent finishes -> `on_tab_ready` immediately wakes inbox) |
| Hub `active`, `dispatch_state != idle` or `resume_after_turn=True`, no live turn | `409` park until continuation dispatches | Unchanged (continuation prompt folds parked result) |
| Hub `active`, `plan_only` or `signal_recovery` turn | Not injectable; parks until next normal continuation | Unchanged (protocol quarantine preserved) |
| Hub `blocked`, `blocked_reason=plan_approval` (or legacy `plan_first` unanswered plan) | `409` park | Unchanged (`Waiting for the Goal's plan approval`) |
| Hub `blocked`, `blocked_reason=strict_review` (or legacy strict-review message / exhausted rounds) | `409` park | Unchanged (`Waiting for the Goal's review decision`) |
| Hub `blocked`, `blocked_reason=strict_review_push` (or legacy unverifiable-push message / push limit) | `409` park | Explicit `409 Waiting for the Goal's branch push decision` |
| Hub `blocked`, `blocked_reason=waiting_subagents` (regardless of `strict_review` toggle) | `409` deadlock forever when `strict_review=True`; standalone turn when `strict_review=False` | Automatically resumes Goal via `resume_for_subagent`, preserving `strict_review_cycle` and `strict_review_rounds`, folding the dispatching envelope (and any sibling queued results) into the continuation prompt |
| Hub `blocked`, `blocked_reason in {worker, needs_input, signal_recovery}` with `strict_review=True` | `409` deadlock forever (`Waiting for the Goal's review decision`) | Delivered as standalone background turn; Goal stays blocked without being resumed or answered |
| Legacy persisted `blocked` snapshot (`blocked_reason=None`, `strict_review=True`, `rounds=0`, non-review message, e.g. `81df1005`) | `409` deadlock forever | Unblocked immediately without DB migration (`policy.goal_blocks_for_review_decision` falls back to explicit review evidence only) |
| Hub `paused` / `complete` / `failed` / `cancelled` (with `dispatch_state=idle`) | Delivered after up to 3 s inbox poll | Delivered immediately via `on_tab_ready` callback to `ChatMessageInbox.note_runtime_ready(tab_id)` |
| Hub `paused` with `dispatch_state=uncertain` | `409` park until reconciled | Unchanged |
| Provider-native `active` | Joins live turn or runs own background turn | Unchanged |
| Provider-native `blocked` or `provider_stop_pending` | `409` park until provider releases ownership | Unchanged (releasing ownership triggers `on_tab_ready`) |

## Design details and invariants

1. **Single policy source of truth**: `backend/claude_hub/services/goal_run/policy.py`
   defines `goal_blocks_for_plan_approval`, `goal_blocks_for_review_decision`,
   `goal_review_decision_wait_reason`, and `goal_waits_for_subagents`.
   `frontend/src/utils/chatGoalPolicy.ts` (`goalSubagentDeliveryHoldReason`)
   mirrors the exact same hold matrix so frontend hints never diverge from backend
   admission rules.
2. **Legacy snapshot safety**: When `blocked_reason is None` on pre-upgrade
   persisted Goals, `goal_blocks_for_review_decision` only blocks when concrete
   review evidence exists (`status_message` matches strict-review / unverifiable-push
   prefixes, or review rounds / push attempts reached their ceiling). Existing
   deadlocked Goals like `81df1005` unlock on restart without touching
   `storage.sqlite3`.
3. **Sub-agent auto-resume & fail-closed rollback**:
   - `subagent_parent_notify.has_pending_notifying_subagents(tab_id)` checks both
     `ChatMessageInbox` unsent `subagent_result` envelopes and live
     auto-notifying `SubagentService` turns.
   - `messages._submit` holds `get_goal_admission_lock(tab_id)` and invokes
     `GoalRunController.resume_for_subagent`, passing a `ContextVar`-scoped
     `SubagentGoalHandoff` (`message_id`, `label`, `before_send`, `before_delivery`).
   - `api/routes/agent_stream/dispatch.py` folds the handed-off `"dispatching"`
     envelope (via `peek_subagent_context_for_steer(..., include_dispatching_message_id=...)`)
     along with any queued sibling results into the continuation prompt and marks
     them `completed` after `manager.send_message` succeeds.
   - Lock ordering remains acyclic: `get_goal_admission_lock(tab_id)` ->
     `_mutation_lock_for(goal_id)` -> `_lock_for(goal_id)` -> `_dispatch_goal_turn`
     -> `manager.send_message` -> `inbox._lock`.
   - Any pre-write rejection (before `before_delivery`, `unaccepted=True`, or
     `authoritative_unaccepted=True`) rolls the Goal cleanly back to
     `BLOCKED(WAITING_SUBAGENTS)` + `IDLE` without marking `dispatch_state=UNCERTAIN`
     or starting a duplicate turn; any post-write ambiguity fails closed as
     `PAUSED(UNCERTAIN)`.
4. **Immediate inbox wakeups**: `GoalRunController.set_on_tab_ready_callback` is
   wired in `configure_goal_dispatch` to `ChatMessageInbox.note_runtime_ready` and
   fires outside Goal locks whenever `pause`, `complete`, `clear`,
   `on_turn_completed`, `refresh_current`, or strict-review settlement releases
   or transitions a Goal out of a holding state.
5. **Single frontend source of truth for delivery state**:
   - `StructuredPane.vue` provides a shared `chatInboxKey` (`owners.ts`) holding
     the reactive `inboxReceipts` list updated by `ChatMessageInbox.vue` (zero
     duplicate polling).
   - `subagentWaitingNotice` (`presentation/subagentJump.ts`) suppresses
     `ChatSubagentWaitingFooter`'s `"Sub-agent result ready · delivering to this chat…"`
     pill whenever `ChatMessageInbox` already owns a `subagent_result` receipt for
     the tab, and surfaces `goalSubagentDeliveryHoldReason(goal)` during polling
     windows or while sub-agents are still running (`"Waiting · <reason>"` /
     `"Results will wait · <reason>"`).
   - `GoalStatusBar.vue` displays `"Waiting on sub-agents"` when
     `status === 'blocked' && blocked_reason === 'waiting_subagents'`.
6. **Compact structured handoff, multi-result coalescing, and guidance-first boundary**:
   - **Hard Rules vs Guidance-first**: Hard delivery blocks remain strictly
     limited to active protocol turns (`strict_review_in_progress`, `plan_only`,
     `signal_recovery`, or non-steerable live turns) and explicit human-decision
     holds (`plan_approval`, `strict_review`, `strict_review_push`). All other
     states allow asynchronous sub-agent handoffs by default, and Goal / runtime
     prompts (`goal_run/prompts.py`, `agent_stream/providers/guidance.py`) guide
     the parent agent to treat handoffs as async evidence rather than locking
     itself on background work.
   - **Compact structured handoff (`subagent_parent_notify.py`)**: Replaced large
     raw-output dumps (previously up to 12k chars single / 42k coalesced / 60k
     bytes) with a deterministic compact handoff (`1.6k` single / `4.8k`
     coalesced / `16k` UTF-8 hard ceiling) that omits large fenced code/log
     blocks and formats `Error` (on failures), `Conclusion`, `Artifacts /
     evidence` (paths, commits, URLs), `Risks / decisions`, and an on-demand
     `Full output: claude-hub agent result <id> <turn_id>` command. Coalesced
     batches strip repeated per-item envelope headers in favor of single-line
     `--- [i/N] <id> (<name>) | <status> | <provider>/<model> | turn <turn_id> ---`
     separators; `frontend/src/features/chat/timeline/eventValues.ts` strips
     both new and legacy envelope framing.
   - **Stronger multi-result coalescing (`chat_message_inbox.py`)**: Extracted
     shared entry/envelope helpers into `subagent_parent_notify.py`, fixed a
     pre-existing missing nested `fingerprint` on single-entry envelopes, added
     pump-time consolidation of consecutive ready `subagent_result` envelopes
     (with `repoint_subagent_notification` before cancelling absorbed envelopes),
     and added a bounded `0.35s` sibling burst window active only while another
     auto-notifying sibling sub-agent is running or pending (standalone results
     and the last finishing sibling flush immediately with zero extra wait).

7. **Independent blind-review fixes (Rework Round 1)**:
   - **UTF-8 byte-exact coalescing and only-included confirmation (`subagent_parent_notify.py`, `chat_message_inbox.py`)**: Replaced character-floor allocation plus trailing 16 KB truncation with `format_coalesced_subagent_wakeup_bounded` and `can_coalesce_subagent_entries`. Each included entry receives an explicit UTF-8 byte budget preserving its header, structured summary excerpt, and `Full output: claude-hub agent result <id> <turn_id>` pointer, with the closing instruction intact. When pending entries exceed the byte budget, `ChatMessageInbox` splits overflow into subsequent queued envelopes and `peek_subagent_context_for_steer` confirms only the `included_indices` actually written into the prompt while leaving unincluded entries queued.
   - **Explicit `waiting_subagents` worker intent (`goal_signals.py`, `goal_run/controller.py`, `goal_run/prompts.py`)**: Extended `GOAL_STATUS_RE` to accept `<goal-status state="waiting_subagents">` (already matched by `goal_protocol._STRICT_STATUS_OPENER_RE`) and removed the implicit tab-wide `has_pending_notifying_subagents` heuristic from `controller.py`. Ordinary `<goal-status state="blocked">` turns now remain `GoalBlockedReason.WORKER` even if unrelated sub-agents are pending on the same tab; unrelated sub-agent results still deliver asynchronously as standalone turns without deadlocking or falsely auto-resuming an externally blocked Goal.
   - **Pre-write turn ID persistence during auto-resume (`goal_run/controller.py`, `api/routes/agent_stream/messages.py`)**: Added `step_id` to `GoalRunController.resume_for_subagent` and passed `step_id=item.turn_id` from `messages._submit`. Both `GoalRun.pending_step_id` / `current_turn_id` and the inbox envelope persisted in `_before_delivery` now carry the exact provider `client_turn_id` before any write crosses the transport boundary, so recovery after a post-write interruption correlates directly with provider delivery evidence.

8. **Round-3 blind-review P1 fixes and handoff simplification (Cycle 4)**:
   - **Head-of-line Goal-ownership wake bypass (`chat_message_inbox.py`, `messages.py`)**: Shared `GOAL_OWNERSHIP_WAITING_REASON` between `messages._submit` and `ChatMessageInbox.pump`. When the head ordinary message is held strictly by Goal ownership (`GOAL_OWNERSHIP_WAITING_REASON`) and a ready `subagent_result` sits behind it, `pump()` selects the first ready `subagent_result` (and coalesces consecutive sibling results behind it) so it can wake or join the Goal without deadlocking, while preserving `dispatching`/`uncertain` fences, `target.waiting_reason` transport hard gates, and strict FIFO ordering among ordinary messages.
   - **Single-transaction atomic coalescing (`chat_message_inbox_subagents.py`, `chat_message_inbox.py`)**: Extracted sub-agent inbox lifecycle methods into `ChatInboxSubagentsMixin` (keeping `chat_message_inbox.py` at 1,153 lines and the mixin at 502 lines, well inside the 1,500-line ceiling). `_coalesce_ready_subagent_envelopes_locked` snapshots memory, mutates the master and absorbed envelopes together, commits all dirty rows in a single SQLite `BEGIN IMMEDIATE` transaction via `_save(dirty=...)`, rolls back in-memory state on any commit failure, and runs `repoint_subagent_notification` plus `_notify_terminal` only after the commit succeeds.
   - **Pre-dispatch atomic splitting of oversized / legacy envelopes (`chat_message_inbox_subagents.py`, `subagent_parent_notify.py`, `messages.py`)**: Added `_split_oversized_subagent_envelope_locked` in `pump()`, `refresh_subagent_wakeup_message_bounded` and `build_overflow_subagent_envelope` in `subagent_parent_notify.py`, entry-filtered `repoint_subagent_notification(..., entries=...)`, and pre-write `split_unincluded_subagent_entries` in `messages._submit`. Oversized legacy envelopes (e.g. 100 entries) split atomically into a bounded current batch and a durable queued overflow envelope in one transaction, confirming only actually sent entries and draining every entry across turns without loss.
   - **Guidance-first handoff simplification (`guidance.py`, `subagent_parent_notify.py`)**: Added concise handoff guidance (`_SUBAGENT_HANDOFF_GUIDANCE`) to `SUBAGENT_HUB_RUNTIME_GUIDANCE` (4,077 / 4,200 bytes; `HUB_RUNTIME_GUIDANCE` stays 4,418 / 4,500 bytes, verified by `test_context_budget.py`) asking sub-agents to lead with concise conclusions, artifact/evidence paths, and risks/decisions while saving long logs/reports to files. Removed `import re` and all regex heading/bullet/code-fence rewriting from `subagent_parent_notify.py` (1,312 lines), leaving only metadata envelopes, multi-result coalescing, lossless passthrough within budget, and hard character/UTF-8 byte truncation with an intact `Full output: claude-hub agent result <id> <turn_id>` pointer.

## Verification

Executed in `~/claude_hub_worktree/goal-sub-agent-strict-blocked-804a9268`:

- `env -u FORCE_COLOR ./scripts/verify.sh all` — **PASS (exit 0, 9/9 targets, 163.434s wall clock)**:
  - `docs` PASS (3.898s)
  - `checkout-safety` PASS (0.088s)
  - `backend-format` PASS (6.057s)
  - `backend-types` PASS (8.716s — 0 errors in 823 source files)
  - `backend-tests` PASS (163.420s — **9,303 / 9,303 passed**, 85% coverage; includes 35/35 in `tests/test_goal_subagent_result_lifecycle.py` and `test_context_budget.py`)
  - `frontend-lint` PASS (9.525s)
  - `frontend-types` PASS (9.431s)
  - `frontend-tests` PASS (43.683s — **1,730 / 1,730 passed**; includes 69/69 across `chatHubMessage.test.mjs`, `chatGoalPolicy.test.mjs`, `subagentJump.test.mjs`, `chatGoalWiring.test.mjs`)
  - `frontend-build` PASS (13.048s)
