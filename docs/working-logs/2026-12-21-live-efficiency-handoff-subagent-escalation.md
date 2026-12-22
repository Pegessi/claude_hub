# Working Log: LiveEfficiencyTracker, Copy-Link Clean-Tab Handoff & Compact History Digest, and Subagent Tiered Escalation

Date: 2026-12-21
Branch: `feat/live-efficiency-20261221`
Base: `49fdd6394632dd67e55253ad0b92d8f09152703a`

## Summary

Implemented four coordinated efficiency, handoff, compact-history, and subagent anti-bloat capabilities on top of `49fdd6394`:

1. **Zero-Allocation `LiveEfficiencyTracker` & Subagent Tiered Escalation** (`backend/claude_hub/services/efficiency_tracker.py`, `services/agent_stream/runtime/native_consumer.py`, `services/agent_stream/providers/session.py`, `services/subagent_timeout.py`):
   - Added O(1) in-memory `LiveEfficiencyTracker` wired into `NativeChatTransport` (and persisted-stream hydration fallback in `hydrate_snapshot_from_events`) tracking single-call `last_call_input_tokens` (using non-cumulative `last.input_tokens` on Codex/MASO so multi-step turns never inflate context size), `avg_recent_step_llm_ms` over the last 3 LLM steps, `compaction_count`, `consecutive_read_search_streak`, `same_file_reread_counts`, `same_cmd_failure_counts`, and `idle_seconds`.
   - Enforced strict main-window vs. subagent separation: main manual Chat tabs never receive mid-session message injections (preventing prompt-cache invalidation), while subagent sessions use tiered two-stage escalation (`Stage 1` single non-repeating `subagent_advisory` message at `120K` context / `>=8` pure read-search streak / `>=3` same-file re-reads / `>=3` identical command failures, and `Stage 2` auto-stop at `160K` context or unrecovered streak continuation via `SubagentTimeoutService` with structured partial evidence handoff to the parent tab).

2. **Compact Multi-Turn History Digest API & CLI (`claude-hub tab history`)** (`backend/claude_hub/services/context_handoff.py`, `api/tabs.py`, `api/routes/agent_stream/observation.py`, `cli/client.py`, `cli/commands/rest.py`):
   - Added `build_tab_history_digest(...)`, `GET /api/tabs/{tab_id}/history`, `GET /api/workspaces/tabs/{tab_id}/stream/digest`, and `claude-hub tab history <tab_id> [--turn <N>] [--search <keyword>]`.
   - Resolved stream namespaces through `tab_stream_identity(tab.id, tab.workspace_id, tab.managed_session_id)` so both standalone Chat tabs (`terminal-tabs` / `terminal-tab-<id>`) and workspace-managed Chat sessions (`<workspace_id>` / `<managed_session_id>`) work seamlessly.
   - Default overview mode (`mode="overview"`) queries SQLite `stream_kind` index directly to extract the latest context compaction summary, every turn's `turn_started` prompt summary and `turn_completed` `assistant_text` conclusion (stripping megabytes of intermediate tool call outputs), and recently edited files, scrubbed with `mask_secrets` and bounded to `<= 12 KiB` (`cli/output.py` further bounds default CLI stdout to 8 KiB head+tail).
   - Added on-demand `--turn <N>` (`?turn=<N>`, returning full Q&A and redacted per-tool call/result summaries for turn `N`) and `--search <keyword>` (`?search=<keyword>`, case-insensitive filtering across all turns while preserving original turn numbers).

3. **Unified `Copy Link` (`deepLink.ts`) & `<0.2s` Zero-LLM One-Click Clean-Tab Handoff** (`frontend/src/utils/deepLink.ts`, `backend/claude_hub/services/context_handoff.py`, `api/tabs.py`, `frontend/src/features/chat/components/ChatEfficiencyBanner.vue`, `frontend/src/features/chat/StructuredPane.vue`, `frontend/src/stores/terminal/index.ts`):
   - Removed all external lightweight-model HTTP summarization logic (`CLAUDE_HUB_HANDOFF_SUMMARY_URL`, `_default_lightweight_summarizer`, `LightweightSummarizer`, `use_lightweight_summary`) for zero extra LLM calls and `<0.2s` deterministic execution.
   - Upgraded `buildTabShareText(tabId)` in `frontend/src/utils/deepLink.ts` (and backend `build_tab_share_text`) to keep the clean browser deep link on line 1 while recommending `claude-hub tab history <tabId>` (`--turn` / `--search`) and `/api/workspaces/tabs/<id>/stream/digest` first, retaining `/stream/events?since_sequence=-1&limit=5000` as the paged JSON fallback.
   - Updated the 32px `ChatEfficiencyBanner.vue` (`开新窗接力`) and `POST /api/tabs/{tab_id}/handoff-new-tab` to create a fresh Chat tab in the same workspace, `cwd`, and provider/model in `<0.2s` and pre-fill the composer draft with the upgraded `Copy Link` header + `<0.2s` live snapshot (Turn 1 goal, last 2–3 turns, lock-free `git --no-optional-locks` branch/dirty files/`diff --stat`, active child subagents) + closing instruction (`请先运行 \`claude-hub tab history <source_tab_id>\` 熟悉原会话完整脉络（如需细节可用 \`--search\` / \`--turn\`），再接着往下推进：`), focusing the composer with the cursor at the end without auto-sending.

4. **Task & Subagent Spawn Pre-Check & Context Budget Propagation** (`backend/claude_hub/services/subagents.py`, `api/subagents.py`, `cli/commands/subagents.py`):
   - Added `warn_Narrow` / `split_required` task-scope pre-check (`evaluate_spawn_scope`) and `context_budget_tokens` propagation on subagent creation, with `--ack-broad-scope` override support.

## Verification

- Backend unit & integration tests: `uv run --directory backend pytest tests/test_live_efficiency_and_handoff.py` (`21 passed`).
- Formatting & static typing: `black --check`, `isort --check-only`, `mypy --follow-imports=silent`, `scripts/check_checkout_safety.py --commit HEAD`, and `scripts/verify.sh docs`.
- Frontend unit tests & build: `node --test frontend/tests/deepLink.test.mjs`, `node --test frontend/tests/chatEfficiencyBanner.test.mjs`, and `pnpm --dir frontend build`.
