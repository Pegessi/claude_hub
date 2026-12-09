# Agent Execution Timing & System Bottleneck Analytics Design

> Status: Phase 1 implemented (read-only analysis over existing Hub traces).
> Scope focus: **Agent execution timing and system bottlenecks** (with objective
> external pauses separated cleanly; no speculative estimation of human typing/reading).

## 1. Existing Trace Inventory & Gap Assessment

Evaluated directly against production `~/.claude_hub/storage.sqlite3` (2,648 streams,
4.58M `stream_events`, 17,262 `turn_started`, 17,276 `turn_completed`, 562K tool call pairs,
280K `status` events, 889 `error` events, plus `tabs.json`, `subagents.json`,
`goal_runs.json`, `chat_messages.json`, `workspaces/*/state.json`).

### 1.1 Directly Supported Today (Zero Schema Migration)

| Dimension | Existing Source | Coverage |
| --- | --- | --- |
| Turn wall-clock & origin (`web`, `feishu`, `voice_companion`, `goal`, `workspace`, `scheduled_task`, `restart_continuation`, `question_answer`) | `turn_started` + `turn_completed` (`created_at`, `payload.metadata`, `payload.status`) | Exact |
| LLM total time & per-step latency (`llm_steps`, `ttft_ms`, `avg_step_wait_ms`) | Raw uncompacted `thinking_delta`, `text_delta`, `tool_call_started`, `status(Thinking…/Done thinking)` (coalescer uses 60ms trailing window with immediate leading-edge flush) | Exact total; split partial on chunked providers |
| Tool execution wall-clock, cumulative duration, parallelism, failure rate & latency distribution (`p50`/`p90`/`max`) | `tool_call_started` / `tool_call_completed` paired by `call_id` / `payload.tool_call_id` | Exact |
| Subagent wait & child rollups | Subagent tools (`Task`, `Fork`, `spawnAgent`, `QueryAgent`, `sendInput`), `status(MASO sub-agent active/completed)`, `payload.subagent_thread`, and `subagents.json` (`parent_tab_id` + `archived_lineage`) | Exact (main wait + per-turn subthread + child tabs) |
| Context condensation pauses | `status(Condensing context… -> Context condensed)` (MASO) | Partial (provider-dependent) |
| Transport / provider instability & reconnects | `status(Cursor reconnecting -> connection restored)`, `error` events (429/503/capacity/silent stream/runtime_interrupted), `delivery_rejected`/`delivery_uncertain` | Partial |
| Turn-level rework / steering / review cycles | `turn_completed.status in (cancelled, failed)`, `payload.steered=true`, quick cancel+follow-up (`<=15s`), `goal_runs.json` (`strict_review_rounds`, `review_steer_turn_ids`), `workspaces/*/state.json` (`review_cycle`) | Exact / Inferred |
| Objective external pauses | `approval_required -> approval_resolved`, `AskUserQuestion` / `AskQuestion` tool calls, Workspace Task `human_accepted_at - human_acceptance_requested_at` | Exact |
| Prompt cache hit rate vs LLM step latency | `turn_completed.payload.usage` (`input`, `cached`, `output`, `reasoning`) joined with `avg_step_wait_ms` | Partial (metered turns; Cursor ACP often omits usage) |

### 1.2 Confirmed Observability Gaps

1. **Provider-internal LLM sub-phases**: Hub observes network arrival timestamps, not
   provider-side queue vs prefill vs decode. MASO/Antigravity emit reasoning in periodic
   blocks, folding part of reasoning into `llm_wait_ms` (hence `llm_total_ms` is the
   primary cross-provider comparison metric).
2. **Edit-and-resend history loss**: `EditResendMixin` truncates superseded turns from
   `stream_events` without appending a lightweight tombstone record, so edited-away
   agent work is currently invisible.
3. **Explicit `delivery="steer"` on `turn_started`**: `turn_started.metadata` does not
   record whether the user sent a normal message vs a mid-turn steer (`steered=True`
   appears only on some cancelled `turn_completed` events).
4. **Non-MASO compaction markers & Voice timestamps**: Claude/Codex/Cursor compaction
   durations are not uniformly normalized into `status` events; `~/.claude_hub/voice/conversations.sqlite3`
   `journal` rows currently lack a `created_at` column.
5. **Human client-side telemetry**: Browser focus, typing start, and reading time are
   not recorded (and multi-tab multiplexing makes inter-turn gaps noisy), so Phase 1
   intentionally focuses on Agent execution and system bottlenecks rather than
   estimating human typing/reading time.

## 2. Phase Model & Accounting Invariants (MECE)

Within every turn, event timestamps are monotonically clamped in integer milliseconds
relative to turn start (`turn_id=None` events are isolated from turn boundaries).
Main-thread intervals partition `turn_wall_ms` into mutually exclusive, collectively
exhaustive (MECE) buckets with zero rounding drift:

```text
turn_wall_ms
├── human_approval_wait_ms        # Objective external pause (approval_required, AskUserQuestion, AskQuestion)
└── agent_active_ms               # 100% denominator for Agent & system bottleneck analysis
    ├── llm_total_ms
    │   ├── llm_wait_ms           # Pre-response / step TTFT wait after turn_started or tool completion
    │   ├── llm_thinking_ms       # Streamed thinking_delta / Codex Thinking… span
    │   └── llm_output_ms         # Streamed text_delta span
    ├── tool_total_ms             # Union wall-clock of main-thread tool execution
    │   ├── tool_shell_ms         # exec, Bash, Shell, exec_command, Terminal
    │   ├── tool_file_ms          # Read, Edit, Write, Grep, Glob, ApplyPatch
    │   └── tool_external_ms      # wait, Await, WebSearch, WebFetch, Skill, MCP
    ├── subagent_wait_ms          # Main thread blocked on Task/Fork/spawnAgent/sub-agent active
    ├── context_condense_ms       # Main-thread context compaction span
    ├── retry_reconnect_ms        # Reconnect attempts and post-error recovery stalls
    └── unattributed_overhead_ms  # Explicit residual (never hidden)
```

**Orthogonal cross-cutting overlays** (never double-counted into `turn_wall_ms`):
- `rework_agent_ms`: Agent active time on wasted/superseded turns (`cancelled`, `failed`, `steered`, `delivery_issue`).
- `tool_failed_ms`: Cumulative duration of failed tool calls (`status in (failed, error, timeout)`).
- `tool_cumulative_ms` & `tool_parallelism = tool_cumulative_ms / tool_total_ms`.
- `cache_correlation`: Average LLM step wait on low-cache (`<50%`) vs high-cache (`>=50%`) metered turns.

## 3. Aggregation Dimensions & Presentation

- **Single Session** (`GET /api/timing/sessions/{id}`, `claude-hub timing session <id>`):
  MECE phase breakdown, TTFT/step/turn/tool percentiles, tool hotspots, slowest turns
  waterfall, native subthreads & Hub child subagents, Goal Run summary, bottlenecks,
  and verifiable recommendations.
- **Cross-Session Overview** (`GET /api/timing/overview`, `claude-hub timing overview`):
  Time-windowed (`today`, `7d`, `30d`, `all`) fleet rollup by provider, model, origin,
  top tools, top sessions, daily series, prompt-cache latency correlation, and fleet
  bottlenecks. Defaults to `include_automated=false` (human-triggered chats) with
  `--include-automated` opt-in for scheduled/goal/workspace runs.
- **Workspace Task** (`GET /api/timing/tasks/{id}`, `claude-hub timing task <id>`):
  Reconciles queue wait, worker execution, reviewer execution (supporting both managed
  reviewer sessions and `subagent-reviewer:<id>`), review cycles, and external acceptance pause.
- **Dual Output**:
  - **Agent-consumable JSON** (`--json` / `format=json`, `schema_version: "1.0"`).
  - **Human-readable Markdown** (default CLI output / `format=markdown`) and
    **self-contained offline HTML dashboard** (`--html <path>`) with stacked MECE bar,
    per-turn waterfall, tool/provider tables, and recommendation cards.

## 4. Phased Roadmap (Human-in-the-Loop First)

- **Phase 1 (Implemented)**: Read-only SQLite/JSONL timing engine, MECE breakdown,
  cache-vs-latency correlation, deterministic bottleneck diagnosis with
  `requires_human_confirmation=true` recommendations, FastAPI endpoints, CLI
  (including strict read-only `--db-path`), and offline HTML/Markdown reports.
- **Phase 2 (Optional — Discuss with User)**:
  - Add lightweight trace-gap instrumentation: `delivery` tag on `turn_started`,
    edit-resend tombstone event, normalized compaction markers across Claude/Codex/Cursor,
    and `created_at` column on Voice `journal`.
  - Mount a compact Timing & Bottleneck modal next to `TokenUsageMenu.vue` in Hub Web UI.
- **Phase 3 (Future — Explicit Opt-In)**:
  - Before/after A/B verification harness (`claude-hub timing compare <windowA> <windowB>`)
    and optional weekly bottleneck digest routed to human review before any prompt/config change.
