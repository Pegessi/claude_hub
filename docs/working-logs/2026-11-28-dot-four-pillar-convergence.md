# 2026-11-28 — Unified HubEventStream, Two-Tier Model Priority, On-Demand Preferences, and Frontend Model Selector

## Context & Root Causes

Prior to this convergence, autonomous work orchestration and model selection across Claude Hub and Dot suffered from four structural splits:

1. **Fragmented Model Routing & Quota Blindness**: `135f603b` introduced `preferred_candidates` for Subagents and Cross-Review, but `dot delegate`, Workspace task creation, Feishu realtime triage, demand patrol/digest, scouting, and feedback reaping still relied on separate defaults or hardcoded provider assumptions, and `/api/subagents/settings` reported `supports_effort: false` for variant/suffix providers (`maso`, `cursor`). Automatic routing also lacked a reserve threshold, allowing background/delegated runs to drain a provider down to 0% before falling back.
2. **Duplicated Frontend Pickers**: Model, reasoning-effort, and preset controls were re-implemented separately across `SubagentSettingsDialog`, `CodexModelSelector`, `ChatModelPicker`, `FeishuRealtimeAgentSettings`, and launch dialogs, leaving non-Codex providers without unified model + effort + quota-state selection.
3. **Unbounded Static Memory vs. Blind Workers**: `build_session_pack` injected every `user`/`concept` card into Dot's static prompt while `dot/index.py` (`tokenize='trigram'`) dropped 2-character Chinese terms and 2-letter technical acronyms (`CI`, `MR`, `PD`, `KV`) whenever any `>=3`-char ASCII token appeared in the same query, mixed `w-result-*` episodic task cards into preference recall, and passed zero user engineering guardrails to delegated Workers or Blind Reviewers.
4. **Five Overlapping Notification Pipes & Hanging Read-Only Reviews**: Settled task transitions were suppressed in `api/task_notifications.py` (`_WATCHER_COVERED_REASONS`) so a separate polling loop in `dot/runtime/work.py` could re-scan and diff task reports into `dot/inbox.json`, alongside `index.sqlite.events` and `[Dot ` string-prefix wake detection in `session.py`. Meanwhile, read-only diagnostic tasks lingered in `review` awaiting manual acceptance.

## Converged Architecture

### 1. Two-Tier Quota-Aware Priority & Enriched Catalog (`cross_reviewer.py`, `goal_runs.py`)
- Extended `SubagentPrioritySettings` with `preferred_candidates` (Primary tier), `lightweight_candidates` (Lightweight tier), and `quota_reserve_percent` (default `15%`).
- Added `is_candidate_below_reserve` and `resolve_priority_target(tier)` so automatic routing skips providers/endpoints below the reserve guard when healthy alternatives exist, while explicit `--provider`/`--model` choices remain honored unless authoritatively exhausted.
- Exposed `GET /api/models/catalog` and enriched `/api/subagents/settings` with full `StreamModelOption` metadata (`supported_reasoning_efforts`, `default_reasoning_effort`, `effort_mode`, `model_env_key`, `effort_env_key`, and normalized `quota_summary`).

### 2. Unified Frontend Model & Configuration Selector (`modelCatalog.ts`, `UnifiedModelSelector.vue`)
- Centralized provider metadata, variant/suffix/env-key effort resolution, per-model/per-provider quota badge computation, and non-destructive `envText` updates in `frontend/src/utils/modelCatalog.ts` + `useModelCatalog.ts`.
- Built keyboard-accessible `UnifiedModelSelector.vue` and upgraded `SubagentSettingsDialog.vue` to manage Primary + Lightweight priority queues and the Quota Reserve Guard with live auto-skip pills, converging `AgentConfigFields`, `SessionCreator`, `TaskCreateDialog`, `DotExecutionEditor`, `FeishuRealtimeAgentSettings`, and `ChatModelPicker`.

### 3. Scalable On-Demand Preference & Memory Engine (`dot/index.py`, `dot/context.py`)
- Added `scope` (`always` | `contextual` | `workspace:<id>`), `shared_with_workers`, and `superseded_by` to Dot cards, plus near-duplicate detection and `--supersedes` atomic archival on `dot remember`.
- Replaced `trigram` FTS5 with pre-tokenized `unicode61` indexing `>=2`-char ASCII identifiers and overlapping 2-char CJK bigrams, isolating `w-result-*` episodic cards by default and enforcing a BM25 floor so unrelated turns inject zero noise.
- Deterministically attach `always + shared_with_workers` engineering guardrails plus top contextual matches (`recall_worker_preferences`) to writable Workers and Reviewers.

### 4. Unified `HubEventStream`, Subtractive Cleanup & Proactive Handoff (`hub_events.py`, `task_notifications.py`, `work.py`)
- Preserved `TaskMailbox` (transactional workspace rollback invariant) and `ChatMessageInbox` (per-tab turn serialization), while consolidating cross-workspace/Dot/external/patrol notifications into `storage.sqlite3` (`hub_events` + `hub_event_cursors`).
- Removed `_WATCHER_COVERED_REASONS`, `inbox.json`, `index.sqlite.events`, `work.py`'s report-diffing poll loop, and `[Dot ` string-prefix wake parsing; wake turns now carry structured `turn_metadata` (`origin="event_wake"`, `target_seq`) and advance `ack_seq` only on uninterrupted turn completion, with `23:30–09:00` `deliver_after` deferral for non-urgent events.
- Added clean read-only task auto-acceptance after completion notice recording, zero-shadow-table obligation scanning (`collect_pending_obligations` over live `WorkspaceTask` + `Focus.waiting_on/steps/remind_count`), 3-line delegation/continuation receipts, and `AgentReport.summary_zh`.
