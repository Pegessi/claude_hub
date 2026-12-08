# Cross-Provider Chat & Goal Steer Subagent Preservation and Readiness Convergence (2026-12-08)

## Context & Problem Statement

Following the MASO Active/Strict Goal Steer fix (`5f3389a87`), we audited all
providers (`MASO`, `Codex`, `Claude`, `Cursor`, `TraeX`, `Antigravity`) across
ordinary Chat Steer (`delivery="steer"`), Hub-managed Active/Strict Goal Steer
(`GoalRunController.steer`), and `provider_native` Goal Steer
(`NativeGoalCoordinator.mutate(..., "steer")`) for their impact on both
**Provider-native Subagents** and **Hub `claude-hub agent run --background`
Subagents**.

The audit identified four concrete gaps:

1. **Fragmented In-Place Steer Readiness Probing**:
   - `api/goal_runs.py:_can_steer_goal_turn_in_place` inspected `MasoHttpSession`
     private attributes (`_delivery_uncertain`, `_needs_abort`,
     `_stream_failed_generation`, `_pending_confirmations`,
     `_has_active_subagents`) via cross-layer `getattr`, while
     `runtime/input.py:send_message` and `api/routes/agent_stream/dispatch.py`
     only checked static `supports_active_steering`.
   - When `CodexProtocolSession` had an open `_pending_questions` prompt (or no
     `_provider_turn_id`) or `ClaudeSession` lacked a reusable persistent
     `stream-json` process, `input.py` and `goal_runs.py` assumed in-place
     steering would succeed, emitted a premature
     `TURN_COMPLETED(status="cancelled", steered=True)` edge, migrated turn
     state, and only then fell back to `cancel_active_turn()`.
2. **Codex `provider_native` Goal Steer Unconditionally Interrupting Active Turns**:
   - `NativeGoalCoordinator.mutate(..., "steer")` (`services/goal_run/native.py`)
     and `resolve_goal_provider` (`api/routes/goal_provider.py`) unconditionally
     called `set_goal({"status": "paused"})` + `stop_turn()` (`turn/interrupt`)
     followed by `send_input(..., delivery="normal")`, killing running Codex
     native `spawnAgent` subagents instead of steering in place via `turn/steer`
     (`delivery="steer"`).
3. **Hub `agent run --background` Subagent Results Parked During Active Goal Continuations**:
   - While a Goal is `active`, `api/routes/agent_stream/messages.py:_submit`
     parks incoming `subagent_result` envelopes in `ChatMessageInbox` with
     `409 Waiting for Goal ownership to be released in Web Chat`.
   - However, `api/routes/agent_stream/dispatch.py:send_to_native` only called
     `peek_subagent_context_for_steer` / `complete_steered_subagent_notifications`
     when `payload.delivery == "steer"`. When a Hub background subagent finished
     during a Goal turn and the Goal advanced via automatic continuation
     (`delivery="normal"`, `turn_metadata.origin == "goal"`), the queued
     `subagent_result` remained trapped in `waiting` state instead of being
     folded into the next Goal turn.
4. **Cross-Provider Subagent Lifecycle & Frontend Dock/Pill State Convergence**:
   - On `Claude`, when a native `Agent` tool call started in `turn-1`, was
     steered in-place into `turn-2`, continued streaming child events in
     `turn-2`, and then completed (`TOOL_CALL_COMPLETED` attributed back to
     `turn-1` by `watchdog.py`), `frontend/src/features/chat/timeline/reducer.ts`
     only updated `turn-1`'s subthread entry, leaving `turn-2`'s subthread entry
     stuck in `lifecycleStatus = 'active'` (`running` blue dot in
     `nativeSubagentRows`).
   - On `Cursor` ACP (and any non-steered cancelled turn), `reducer.ts` flipped
     all `turn.tools` with `status === 'running'` to `'completed'` before
     `closeTurnSubthreads` ran, causing standalone `subagent` tool cards in a
     cancelled turn to settle as `completed` instead of `cancelled`; additionally,
     `CursorCliTranscriptAdapter` did not retire `subagent_spawned` child
     session IDs on `clear_turn_state`, allowing late trailing `session/update`
     notifications from a cancelled turn's subagent to leak into the next turn.

## Full Provider Matrix

| Provider | Transport & Steer Mechanism | Chat Steer × Native Subagent | Hub Active/Strict Goal Steer × Native Subagent | `provider_native` Goal Steer × Native Subagent | Chat & Goal Steer × Hub `agent run --background` Subagent |
| --- | --- | --- | --- | --- | --- |
| **MASO** (`maso_http`) | HTTP SSE + `POST /messages` (`send_timing="next_turn"`). `supports_active_steering=True`. | **Safe**: `can_steer_in_place()` returns `True` both while root turn runs and during `_watch_settlement` while waiting for `Task`/`Fork` `SendMessage` reports. Preserves `_active_subagent_threads` and migrates token usage. | **Safe** (`5f3389a87` + unified `can_steer_in_place()`): skips `cancel_turn()` (`abort`+`exit`) when steerable in place; root-only confirmation with no active subagents falls back to pre-cancel. | N/A (`NativeGoals.HUB`). | **Safe & Fixed**: Hub subagents run in isolated child tabs; `_native_idle_protected` prevents idle reap; `dispatch.py` folds waiting `subagent_result` items on both `delivery="steer"` and automatic Goal continuation turns (`origin="goal"`). |
| **Codex** (`codex-native`) | Persistent `codex app-server` JSON-RPC (`turn/steer`). `supports_active_steering=True`. | **Safe & Fixed**: `CodexProtocolSession.can_steer_in_place()` verifies live process, `_thread_id`, `_provider_turn_id`, and `not _pending_questions`. Steers in place via `turn/steer` without `turn/interrupt`, preserving `spawnAgent` child threads and migrating `CodexOwnership` usage scope. When blocked by `_pending_questions`, cancels cleanly without emitting a false `steered=True` edge. | **Safe & Fixed**: `_can_steer_goal_turn_in_place` delegates to `can_steer_in_place()`, skipping `cancel_turn()` (`turn/interrupt`) when ready and falling back to pre-cancel when `_pending_questions` blocks `turn/steer`. | **Fixed**: `NativeGoalCoordinator.mutate(..., "steer")` checks `connection.can_steer_in_place(active_target)`; when `True`, sends `delivery="steer"` (`turn/steer`) in place without `set_goal(paused)` or `stop_turn()` (`turn/interrupt`), keeping `spawnAgent` subagents alive. | **Safe & Fixed**: Hub background subagents are unaffected by `turn/steer` or `turn/interrupt`; `_native_idle_protected` prevents parent tailer idle reap; waiting `subagent_result` items are absorbed on both Chat/Goal steer and Goal continuation turns. |
| **Claude** (`claude-native`) | Persistent `claude --input-format stream-json` stdin (`SDKUserMessage`). `supports_active_steering=True`. | **Safe & Fixed**: `ClaudeSession.can_steer_in_place()` checks `_persistent_process_Reusable()` (or active `_eof_recovery_task`). Appends `SDKUserMessage` to stdin in place without `SIGTERM`, preserving running `Agent` tool calls and migrating `_ClaudeTurnUsage`. Frontend `reducer.ts` & `subthreads.ts` sync `launchTool` and terminal `lifecycleStatus` across all turns in the steered chain. | **Safe & Fixed**: `_can_steer_goal_turn_in_place` delegates to `ClaudeSession.can_steer_in_place()`, keeping the persistent `claude` process and running `Agent` subagents alive across Active/Strict Goal steers. | N/A (`NativeGoals.HUB`). | **Safe & Fixed**: `reap_idle_process_if_expired` and `_native_idle_protected` defer 240s warm-process and tailer idle reaping while `has_running_hub_subagents(tab_id)` is `True`; `dispatch.py` absorbs waiting `subagent_result` envelopes across both steers and Goal continuations. |
| **Cursor** (`cursor-native`) | Persistent `agent acp` stdio JSON-RPC. **External CLI protocol limit**: ACP `2026.11.11` has no `session/steer` RPC (`supports_active_steering=False`); steers use `session/cancel` + `session/prompt`. | **Fixed (Convergence & Continuation)**: `can_steer_in_place()` returns `False`. `session/cancel` aborts the ACP prompt; unpersisted turn context is carried via `<<<INTERRUPTED_TURN_CONTEXT_V1>>>`. `CursorCliTranscriptAdapter._clear_turn_state` retires `acp_subagent_ids` so late trailing child chunks cannot leak into the next turn, and `reducer.ts` settles both ACP and standalone `Task` cards to `cancelled` (no ghost `running` blue dot). | **Fixed (Convergence & Continuation)**: Pre-cancels via `session/cancel`, converges all Cursor subagent rows to `cancelled`, and carries unpersisted context into the steered Goal turn. | N/A (`NativeGoals.HUB`). | **Safe & Fixed**: Hub `agent run --background` subagents run in server-owned asyncio tasks on isolated child tabs and are 100% unaffected by `session/cancel`; `active_turn_will_cancel=True` re-absorbs any interrupted in-flight `subagent_result` wakeup turn plus waiting results into the steered turn. |
| **TraeX** (`traex-native`) | Persistent `traex app-server` JSON-RPC. **External CLI protocol limit**: TraeX `0.205.1` does not support `turn/steer` (`supports_active_steering=False`); steers use `turn/interrupt` + `turn/start`. | **Fixed (Convergence & Isolation)**: `can_steer_in_place()` returns `False`. `TraexSession.cancel_active_turn()` records `initial_turn_id` in `_discarded_provider_turn_ids` and delegates `accepts_notification` to `CodexProtocolSession` so `thread/goal/*` notifications are preserved and discarded turn IDs across multiple steers never leak; `CodexOwnership._clear_turn_state` clears `_inflight_reasoning`. | **Fixed**: Pre-cancels via `turn/interrupt` and converges subthreads to `cancelled`. | **Safe & Fixed**: `can_steer_in_place()` is `False`, so `NativeGoalCoordinator.mutate(..., "steer")` pauses, calls `stop_turn()`, dispatches with `delivery="steer"` (absorbing any Hub subagent context), and resumes `active`. | **Safe & Fixed**: Hub `agent run --background` subagents survive `turn/interrupt`; `_native_idle_protected` prevents idle reap; `dispatch.py` absorbs waiting and interrupted in-flight `subagent_result` envelopes on Chat/Goal steer and Goal continuations. |
| **Antigravity** (`antigravity-native`) | Persistent `agyx` stream-json CLI. **External CLI protocol limit**: no native subagents and no mid-turn steer (`supports_active_steering=False`); `cancel_active_turn` uses `restart_for_recovery()`. | N/A (no provider-native subagents). | N/A (no provider-native subagents). | N/A (`NativeGoals.HUB`). | **Safe & Fixed**: Hub `agent run --background` subagents run in isolated child tabs and survive `agyx` `restart_for_recovery()`; `_native_idle_protected` prevents parent tailer idle reap; waiting and interrupted in-flight `subagent_result` envelopes are absorbed across Chat/Goal steer and Goal continuations. |
