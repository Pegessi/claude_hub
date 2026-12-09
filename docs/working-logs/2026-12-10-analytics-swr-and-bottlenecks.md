# Persistent SWR Analytics Snapshots, Single-Pass Timing Bundle, and Top Bottlenecks Fixes

Date: 2026-12-10

## Problem Summary

1. **Repeated Cold Recomputes and 3-Way Subprocess Queuing on Analytics Panels**:
   - `GET /api/token-usage` (120s in-memory TTL) and `GET /api/timing/{overview,insights,compare}` (180s in-memory TTL) held no persistent snapshots across TTL expiry or backend restarts.
   - Opening or switching windows (`today`, `7d`, `30d`, `all`) in `TimingEfficiencyPanel.vue` issued three concurrent HTTP requests (`/overview`, `/insights`, `/compare`) that queued serially behind `Semaphore(1)` in `session_timing_worker.py` and re-scanned the After window multiple times.
2. **Execution Efficiency Top Bottlenecks (#1 / #2 / #3 / #4 / #6)**:
   - **#1 Synchronous polling & `--delay` gap**: Agents ran long synchronous `sleep` / `while` polling loops or blocked on `agent result`; meanwhile the panel's recommended `claude-hub schedule create ... --delay 5m` flag was not implemented in the CLI, and submitting timezone-aware ISO `run_at` strings (such as `+08:00` or `Z`) caused a naive-vs-aware `datetime` comparison `TypeError` (HTTP `500`) in `WorkspaceManager`.
   - **#2 Serial single-tool turns**: Independent read-only file lookups and verification checks were issued one tool per turn instead of batched in parallel.
   - **#3 Long synchronous subagent streams**: `>15m` monolithic synchronous native Subagent `Task` streams risked mid-flight stream drops without intermediate disk checkpoints.
   - **#4 Transient MASO probe drops**: Idempotent `GET` catalog, status, pending-message, and quota probes against MASO failed immediately on transient `httpx.RemoteProtocolError` or `httpx.ReadError`.
   - **#6 Inline backtick syntax errors in MASO `exec`**: Passing multiline shell/Python snippets or backticks inline in JavaScript literals triggered `SyntaxError` failures instead of using `data: [{name, content}]` (`DATA[name]`).

## Changes

### 1. Persistent SWR Snapshot Store, Single-Pass `/api/timing/bundle`, and Low-Priority Prewarm

- **`backend/claude_hub/services/analytics_swr_cache.py`**:
  - Persists zlib-compressed pre-serialized JSON frames under `<runtime_home>/cache/analytics_swr/*.swr` using atomic `tmp -> os.replace` writes and a bounded L1 in-memory LRU cache.
  - Non-`refresh=true` requests return immediately whenever a snapshot exists (including after process restart). When an entry exceeds its TTL (`120s` for token usage, `180s` for timing) or crosses a local calendar-day boundary, the cached snapshot is returned immediately and a single-flight background worker job updates the snapshot asynchronously.
  - Explicit `refresh=true` requests perform a synchronous blocking recomputation and increment per-group/per-key write generations so older in-flight background tasks cannot overwrite fresher results.
  - Projects all four standard range snapshots (`today`, `7d`, `30d`, `all`) from a single `TokenUsageResponse` pass, and projects `bundle`, `overview`, `insights`, and `compare` snapshots from a single `TimingBundleReport` pass.
  - Schedules sequential low-priority (`nice -n 19` worker) prewarming across `7d`, `today`, `30d`, and `all` on startup (`main.py`, skipped in `safe_preview`) with clean cancellation on shutdown (`shutdown_analytics_swr`).
  - Preserves existing per-file `(mtime_ns, size, crc)` incremental caches, `(thread_id, message_id)` deduplication, and per-message local dates in `token_usage_enrichment.py` and `token_usage_local_stores.py`.
- **`backend/claude_hub/services/session_timing_bundle.py`, `session_timing_rollup.py`, `session_timing_stats.py`, `api/timing.py`, `frontend/src/components/TimingEfficiencyPanel.vue`**:
  - Adds `analyze_timing_bundle_sync` and `GET /api/timing/bundle`, sharing one `load_stream_index_fast` pass via `bundle_stream_index_scope()` and reusing `(overview, insights)` as `precomputed_after` inside `compare_timing_windows_sync`.
  - Updates `TimingEfficiencyPanel.vue` to fetch `/api/timing/bundle?range=<range>` (`&refresh=true` on manual Refresh) with automatic fallback if a legacy mock returns non-bundle payloads.

### 2. `claude-hub schedule create/update --delay` and Timezone-Aware `run_at` Normalization

- **`backend/claude_hub/cli/commands/schedule.py`**:
  - Adds `parse_delay_duration` and `resolve_delay_run_at` supporting positive `s` / `m` / `h` / `d` durations (including compound durations such as `1h30m`), enforcing mutual exclusivity with `--run-at`, `--cron`, and `--interval`, and auto-filling `--name followup-<delay>` when `--name` is omitted with `--delay`.
- **`backend/claude_hub/models/schema_domains/schedules.py` & `services/workspace_manager/scheduling/{registry,dispatcher}.py`, `_workspaces.py`**:
  - Normalizes timezone-aware `datetime` values (`dt.astimezone().replace(tzinfo=None)`) across `ScheduledTask`, `ScheduledTaskCreate`, `ScheduledTaskUpdate`, `ScheduledTaskRun`, `ScheduledTaskView`, and scheduler comparisons.

### 3. Lightweight Runtime Execution Discipline and MASO Idempotent `GET` Retry

- **`backend/claude_hub/services/agent_stream/providers/guidance.py`, `dot/prompts.py`, `goal_run/prompts.py`**:
  - Adds concise prompt guidance covering all four execution bottlenecks without introducing tool-interception layers or breaking subagent prompt invariants (`"agent run"` excluded from `SUBAGENT_HUB_RUNTIME_GUIDANCE`, `"Never poll"` excluded from `TURN_RULES`, all 26 `context_budget.json` byte ceilings respected).
- **`backend/claude_hub/services/agent_stream/maso_http.py` & `services/provider_quota.py`**:
  - Adds `request_idempotent_with_retry` (`GET` / `HEAD` only, bounded `(0.1s, 0.3s)` backoff on `httpx.RemoteProtocolError` and `httpx.ReadError`) across catalog, endpoint-label, quota, status, runtime-options, and pending-message absence probes while keeping `POST` / `PATCH` / `DELETE` requests non-retried so ambiguous message deliveries still enter quarantine without duplicate replay.

## Isolated Benchmark Results

Measured in an isolated temporary runtime (`40` sessions, `240` turns, `960` `stream_events` in SQLite; live service untouched):

| Scenario | Latency (ms) | Notes |
| --- | ---: | --- |
| Legacy 3-endpoint cold (`/overview` + `/insights` + `/compare`) | 645.93 | 3 serial worker runs queued behind `Semaphore(1)` |
| Single-pass cold `GET /api/timing/bundle?range=7d` | 127.56 | 1 worker run, shared stream index + `precomputed_after` (5.06x faster) |
| Cold `GET /api/token-usage?range=7d` | 572.78 | Projects `today`, `7d`, `30d`, and `all` snapshots |
| Post-restart disk SWR hit `GET /api/token-usage?range=7d` | 4.29 | L1 memory cleared; served from `.swr` file |
| Post-restart disk SWR hit `GET /api/timing/bundle` (`today` / `7d` / `30d` / `all`) | 3.24 / 2.89 / 2.99 / 2.70 | L1 memory cleared; 0 worker invocations |
| Warm L1 memory SWR hit `GET /api/token-usage?range=7d` | 3.83 | Direct pre-serialized byte response |
| Warm L1 memory SWR hit `GET /api/timing/bundle` (`today` / `7d` / `30d` / `all`) | 2.27 / 2.31 / 2.57 / 2.44 | Instant window switching |
| Expired-TTL SWR stale hit `GET /api/timing/bundle?range=7d` | 3.12 | Non-blocking response + single-flight background refresh |
| Explicit `GET /api/timing/bundle?range=7d&refresh=true` | 103.58 | Synchronous blocking recompute |
