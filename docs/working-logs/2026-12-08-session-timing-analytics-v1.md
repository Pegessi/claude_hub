# Working Log: Agent Execution Timing, Statistical Guardrails & Low-Bandwidth Efficiency Loop

- **Date**: 2026-12-08 .. 2026-12-09
- **Branch**: `feat/session-timing-analytics` (worktree `~/claude_hub_worktree/session-timing-analytics`)
- **Base SHA**: `5e947fc17` (`main`)

## Scope & Alignment

Designed and landed a read-only Agent execution timing, forensic root-cause mining,
statistical Before/After comparison, offline paired replay benchmark, and native
Claude Hub UI (`TokenUsageMenu` -> `Efficiency & Bottlenecks`) strictly reusing
existing SQLite `storage.sqlite3` traces (`stream_events` + durable Hub documents).
Following user direction:
1. Scoped attribution to **Agent execution breakdown and system bottlenecks** (excluding speculative human reading/typing estimation while separating objective `human_approval_wait_ms` and Task `human_acceptance_wait_ms`).
2. Replaced naive calendar `±5%` window diffs (empirically shown to false-positive on 12/13 metrics across 3 weeks of natural A/A drift) with session-clustered Bootstrap 95% CIs, provider-mix TVD confounding suppression, SQLite Goal/Task review quality guardrails, and a 20-task frozen paired replay suite.
3. Integrated a low-bandwidth 30-second decision view directly into `TokenUsageMenu.vue` as a second tab (`Token Usage` | `Efficiency & Bottlenecks`) and exposed `claude-hub timing` in Dot's `TOOL_GUIDE` for silent daily `[quiet]` patrols.

## Implementation Summary

- **Schemas** (`backend/claude_hub/models/schema_domains/session_timing.py`, re-exported via `schemas.py` and `models/__init__.py`): typed Pydantic v2 models (`schema_version="1.0"`) for MECE phase breakdown, per-turn timing, forensic playbooks, statistical comparison deltas (`ci_low`, `ci_high`, `p_value`, `stat_method`), `WindowQualitySummary`, and `ParetoVerdict`.
- **MECE Timing & Parser Engine** (`backend/claude_hub/services/session_timing.py`, `session_timing_parser.py`, `session_timing_diagnosis.py`): read-only SQLite + legacy JSONL loader (`local_storage.connection` or strict `mode=ro` `--db-path`), `stream_kind` indexed pruning, boundary-run delta skipping, per-turn native subthread rollup, and `subagent-reviewer:<id>` task reviewer resolution.
- **Forensic Playbooks & Statistical Ruler** (`backend/claude_hub/services/session_timing_forensics.py`, `session_timing_stats.py`):
  - `analyze_forensic_insights_sync`: mines Top-7 waste playbooks using `stream_kind` indexed `turn_started` pre-pruning and bounded `max_sessions=200` scanning (skipping `thinking_delta`/`text_delta` zlib blobs).
  - `compare_timing_windows_sync`: reuses in-memory `_matched_turns` (eliminating 200x N+1 SQLite re-opens), computes per-step geometric-mean ratios, session-clustered Bootstrap 95% CIs, provider-mix TVD (`> 0.15 -> confounded`), and loads Goal `strict_review_history` + Task `review_passed`/`review_failed` Wilson CIs.
- **20-Task Offline Paired Replay Suite** (`backend/evals/harness_efficiency_golden_v1.json`, `backend/scripts/harness_paired_eval.py`): 20 deterministic tasks (`G01`..`G20`) across 4 categories with isolated git worktree replay, alternating `AB`/`BA` order, `pass^1`/`pass^k`, Exact McNemar, Wilcoxon signed-rank, and Hodges-Lehmann shift.
- **API, CLI & Dot Guide** (`backend/claude_hub/api/timing.py`, `api/token_usage.py`, `cli/commands/timing.py`, `services/dot/prompts.py`): `GET /api/timing/{overview,sessions/{id},tasks/{id},insights,compare}`, short-TTL pre-serialized caches (`refresh=true` bypass, disabled in `pytest`), `claude-hub timing`, and compact Dot `TOOL_GUIDE` reference (`1,092` chars / `1,095` bytes).
- **Frontend UI & Latency Optimization** (`frontend/src/components/TokenUsageMenu.vue`, `TimingEfficiencyPanel.vue`, `utils/timingEfficiencyDisplay.ts`, `types/sessionTiming.ts`, `vite.config.ts`):
  - Top-level `Token Usage | Efficiency & Bottlenecks` switcher sharing `Today`/`7d`/`30d`/`All` range controls.
  - 4-state noise-filtered verdict strip (`Steady`, `Actionable Waste`, `Regression`, `Mix Shifted`), 3 Pareto KPI cards (`Step Wait & Active Split`, `Quality Guardrail`, `Cache & Cost Leverage`), Top-3 playbook cap, and collapsed `<details>` folds.
  - Module-shared deduplicating caches + `shallowRef` + 80-row pagination cap (`Show more`) + lazy modal-open fetching (removing eager mount-time `GET /api/token-usage` storms) cutting modal open to `~165ms` and tab/range switches to `84–141ms` in headless Chromium over real production data (`2.8 GB` SQLite).

## Cold-Restart Process Isolation & Incremental Sidecar Rollups

- **Root Cause**: Running cold `/api/timing/*` and `/api/token-usage` scans via `asyncio.to_thread` inside `uvicorn` contended on CPython's GIL (`279.7ms` max 10ms-tick event-loop lag on the `2.8 GB` production `storage.sqlite3`), starving `/stream/events` history loads after cold restarts.
- **Process-Level GIL Isolation (`backend/claude_hub/services/session_timing_worker.py`)**: Moves `/api/timing/*` and production `/api/token-usage` execution into a lazily spawned `nice -n 19` child Python worker with per-domain `asyncio.Semaphore(1)`, single-flight request coalescing, pre-serialized JSON byte responses, and immediate `proc.kill()` on client disconnect/timeout or backend shutdown.
- **Collision-Proof Sidecar Rollup Cache (`backend/claude_hub/services/session_timing_rollup.py`)**: Opens `storage.sqlite3` strictly in `mode=ro` (`PRAGMA query_only=ON`) and persists per-stream turn-start indices, parsed turn summaries, and slimmed forensic digests in `<runtime_home>/cache/timing_rollups_v1_<digest>.sqlite3` keyed by `blake2s(stream_id, generation, max_seq, blake2s(zdict), last_body)`.
- **Verified 2.8 GB Production Cold-Storm Gate**: Under a 10x concurrent cold-cache storm (`3x insights`, `2x overview`, `2x compare`, `3x token-usage`), parent event-loop 10ms-tick jitter measured `p50 = 0.074ms`, `p99 = 0.126ms`, `MAX = 2.660ms` (`0` ticks `>30ms`); warm-rollup cold-process latency dropped from `55.05s -> 1.77s` (`overview 7d`), `30.79s -> 1.79s` (`insights 7d`), and `68.25s -> 6.93s` (`compare 7d`).
