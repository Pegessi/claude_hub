# Working Log: Unified Attention Graph, Feedback/Tidy Isolation, Evo Topic Snapshot, and Sleep Evolution Card Loop

Date: 2026-12-21
Branch: `feat/attention-topic-sleep-20261221`
Base: `df2f0e75211a2b5c734157cfddf1bd8a9be1c636`

## Summary

Implemented four coordinated Hub-side closed-loop capabilities on top of `df2f0e752`:

1. **Unified Attention Graph & Action-Level Reminder Backoff** (`backend/claude_hub/services/dot/runtime/obligations.py`, `services/dot/storage/memory.py`, `services/dot/storage/repository.py`, `services/dot/context.py`, `services/dot/runtime/session.py`, `services/dot/prompts.py`):
   - Added `build_unified_attention_snapshot(...)` combining:
     - 48h active manual mainline Chats clustered by workspace/project (reusing `read_stream_summaries_batch_sync`, `tab_stream_identity`, `feishu_triage_cleanup`, and `find_workspace_for_local_path`, while excluding archived, Dot self, subagent, managed role, `system_internal`, and completed Feishu triage tabs);
     - Real user-decision obligations (`awaiting_acceptance`, `needs_input`, `failed`, active Focus actions) with zombie `todo` tasks filtered out;
     - Active research topic summaries with dirty-branch hints from `evo_topic.py list-active --offline --json` (`<= 1.5s` timeout, silent fallback when absent/slow).
   - Enforced `mask_secrets` across all snapshot fields and TurnPack assembly within `TURN_PACK_CHARS` / `TURN_PACK_MAX_BYTES`.
   - Added durable per-action reminder state (`attention_reminders.json`) so concrete Focus steps and task actions independently auto-park at `remind_count >= 2`, stay quiet during Mon–Thu morning patrols, surface once in Friday weekly cleanup for keep/drop review, and reset on user interaction or state advance.

2. **Foreground/Background Feedback & Dot Tidy Isolation** (`backend/claude_hub/services/workspace_manager/_feedback.py`, `services/dot/tidy.py`, `services/dot/runtime/work.py`, `services/workspace_manager/scheduling/dispatcher.py`):
   - Removed global `_feedback_chat_busy()` and foreground session locks from `_feedback_foreground_busy()` so foreground Chat activity no longer starves workspace feedback distillation; kept re-entrant reaper locking (with inside-lock re-check for legacy tasks) and capped incremental auto batches at 5 records per tick.
   - Intercepted Dot's `tidy_schedule_id` in `_fire_scheduled_task` to launch `DotService.start_isolated_tidy_background(...)` (non-blocking tracked task cancelled on service shutdown) executing in a disposable one-shot ephemeral worker session (`services/dot/tidy.py`), leaving the resident Dot Chat tab timeline, conversation ID, and KV-Cache snapshot untouched without blocking the 60s scheduler monitor loop.

3. **`evo_workspace` Turn-1 Topic Snapshot Auto-Injection** (`backend/claude_hub/services/evo_topic.py`, `services/agent_stream/providers/session.py`, `services/workspace_manager/prompts/assignment.py`, `services/workspace_manager/dispatching/delivery.py`, `services/workspace_manager/dispatching/queue.py`):
   - Added `fetch_evo_topic_snapshot(...)` (`<= 1.5s` timeout, zero overhead when script is missing or cwd is outside `evo_workspace` / `member_paths` / `repos/*` / linked Git worktrees, probing `git_repo_identity` at most once per non-evo path, masked via `mask_secrets`, and aligned with the live `evo_topic.py` JSON schema).
   - Injected once at Turn-1 session guidance or task startup assignment (with marker deduplication and `asyncio.to_thread` offloading on async paths), never rewriting fixed system prompt prefixes on subsequent turns.

4. **Sleep Evolution Feishu Interactive Card & Idempotent Callback Loop** (`backend/claude_hub/services/sleep_evolution.py`, `api/routes/feishu_bot/card_actions.py`):
   - Added Schema 2.0 `update_multi: True` card builder (`build_sleep_evolution_digest_card` / `build_sleep_evolution_digest_card_by_id`) with ANSI/fence-safe Markdown escaping, `<= 28KB` hard payload budget, candidate title, evidence summary, change stats, status badge, and `[合并生效]` / `[看 diff]` / `[驳回]` callback buttons carrying `{kind: "sleep_evolution", digest_id, item_id, decision}`.
   - Registered authenticated operator-verified `sleep_evolution` routing in `card_actions.py` backed by `SleepEvolutionCoordinator` with bounded LRU state (`512` entries), shutdown cleanup, in-process single-flight `(digest_id, item_id, decision)` + per-item mutating lock held through card patch + terminal-state idempotency (in-memory and persisted digest JSON), asynchronous execution of `sleep_evolution.py apply-decision`, isolated card patch-back and reply error handling, and secret-masked/truncated diff + MR link replies.

## Review & Verification

- Independent read-only contract/security review identified 1 P0 (synchronous tidy await inside 60s monitor loop), 7 P1s (live `evo_topic.py` schema alignment, card Markdown escaping and lock release timing, `focus.json` `remind_count` reset, Focus `steps` secret masking, `asyncio.to_thread` offloading, single-git-probe `path_belongs_to_evo_workspace`, and local-date weekly stamp consistency), and 4 P2s; all resolved and regression-tested.
- Live smoke test against local `~/evo_workspace/tools/evo_topic.py` verified real `list-active --offline --json` parsing (`5` active topics in ~271ms) and fast non-evo rejection (`9.8ms`).
- Formatting & static typing (`black`, `isort`, `mypy --python-version 3.12`) passed on all 20 touched/added Python files.
- Backend pytest regression suites passed (`33 passed` in new + feedback automation suites; `294 passed` across new + feedback + native provider suites; `651 passed` across 27 targeted backend suites).
- `scripts/verify.sh docs` and `scripts/verify.sh check-staged` passed; `AGENTS.md` and `CLAUDE.md` remain byte-identical.
