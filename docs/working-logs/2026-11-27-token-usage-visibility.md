# Token Usage Visibility Across Chats, Tasks, Models, and Child Agents

## Context & Goal

Users need practical token-usage visibility inside Claude Hub across Chats, Workspace Tasks, models, and child-agent work (covering total input, uncached input, cache read hits, cache writes, output, reasoning, and effective non-cached totals) without inventing a separate billing database or double-counting repeated/cumulative provider events.

## Single Accounting Source of Truth

1. **Stream Event Normalization (`models/agent_stream.py` & stream adapters)**:
   - Reused `normalize_provider_usage(raw, source)` and added `accumulate_provider_usage`, `diff_provider_usage`, and `combine_turn_usage_breakdown`.
   - Top-level `turn_completed.payload["usage"]` keeps the main thread's counters (`input`, `cached`, `cache_write`, `output`, `reasoning`, `total`, `model`) for backward compatibility with Goal budget checks and existing sub-thread attribution tests, while attaching `main`, `children` (with `by_thread`), and `by_model` breakdowns when child threads or multi-model calls participate in a turn.
   - **Claude Code (`claude_jsonl.py`)**: Anthropic `input_tokens` reports only uncached tokens after the cache breakpoint. `normalize_provider_usage` now sums `input_tokens + cache_read_input_tokens + cache_creation_input_tokens` as total `input`, keeps `cache_read_input_tokens` in `cached` and `cache_creation_input_tokens` in `cache_write`, and computes `total = (input - cached) + output`. Sub-agent assistant messages (`parent_tool_use_id`) and `result.modelUsage` are attributed without double-counting replayed message IDs.
   - **MASO (`maso_events.py`)**: Deduplicates `post_llm_response` events by `(agent_id, call_id/msg_index)`, separating root-agent calls (`main`) from child sub-agent calls (`children.by_thread[agent_id]`) and accumulating `by_model` before emitting `TURN_COMPLETED` on `hub_tree_settled`.
   - **Codex / TraeX (`transcripts/codex.py`, `codex_items.py`, `codex_ownership.py`)**: Tracks per-thread cumulative baselines (`total`) and step deltas (`last`) across multi-step turns and child sub-threads for both app-server JSON-RPC (`thread/tokenUsage/updated`) and rollout JSONL (`event_msg.token_count` and `turn_context.model`).

2. **Aggregation Service (`services/token_usage.py` & `api/token_usage.py`)**:
   - Reads `turn_completed` events directly from SQLite `stream_events` using indexed correlated `max(sequence)` lookups and selective `document_rows` unpacking (`sessions`, `tasks`, `[]`), running SQLite/CPU work off the event loop via `asyncio.to_thread` with a runtime-digest-invalidated response snapshot cache.
   - Enforces the per-record invariant `input >= cached` on both live and historical Claude `turn_completed` events (where `input` stored uncached `input_tokens` separately from `cached`/`cache_write`), and sums `uncached_input` and `total` additively across records and providers so no provider can ever subtract from another.
   - Supplements historical MASO sessions via MASO `/api/token-usage` (top-level `by_session`) and `/api/sessions` model lookup, deduplicating shadow tabs (`managed_session_id`) against Workspace `ManagedSession` entries and adding only the positive delta above already-metered stream turns.
   - Reconciles dict-keyed and list-formatted `subagents.json["subagents"]` (supporting `agent_type` and `provider`), resolves Workspace names from `workspaces/index.json` / `state.json` / `tabs.json` / session paths, and converts naive local-time task windows in `state.json` to UTC before matching shared worker and reviewer turns.
   - Prevents double-counting between parent Chats/Tasks and Hub subagent Chat tabs: global totals sum each session's own main + native sub-thread usage once, while `by_chat` and `by_task` roll up child subagents (`hub_subagent`, `native_subthread`, `task_reviewer`) into `child_usage`.
   - Enforces strict `by_task` and `by_chat` accounting invariants:
     - Session-level MASO backfill (`supplemented_maso`) is attributed to a Task only when a dedicated Workspace worker/reviewer session (`surface == "workspace_session"`) is exclusively bound to that single task (`shared_count == 1`). Shared resident sessions and multi-turn initiator Chat tabs (`execution_ref.session_id`) never clone un-windowed session-level backfill across multiple tasks; tasks without metered per-turn records on a shared session report `unavailable` with an explicit `coverage_note`.
     - Non-active tasks (`review`, `done`, `failed`) bound `end_dt` using `completed_at`, `human_acceptance_requested_at`, `review_completed_at`, `reviewed_at`, `review_skipped_at`, `failed_at`, `manual_aborted_at`, or `updated_at`, and cap shared-session task windows at the next task's `started_at` on the same session.
     - `by_chat` unions parent->child links from both `subagents.json` and `tabs.json` (`parent_tab_id`), preserves 0-direct-turn parent chats that have nonzero attached children, and emits orphan child sessions whose parent chat was deleted so `sum(c.usage.total for c in by_chat) == totals.total` when unfiltered.
   - Reports explicit coverage states (`complete`, `partial`, `unavailable`, `no_turns`) so unmetered turns (such as Cursor ACP turns without token counters) are visibly flagged rather than fabricated as zero.

3. **Compact Hub UI**:
   - `TokenUsageMenu.vue` in `AppExtensionActions.vue`: compact summary button and modal dialog with `By Chat`, `By Task`, `By Model`, and `Child Agents` tabs plus provider coverage semantics.
   - `ChatTurn.vue` & timeline reducer: per-turn usage pill with detailed hover tooltip on completed Chat turns.
   - `TaskOverview.vue`: collapsible Token Usage breakdown card inside the Workspace Task detail view.
