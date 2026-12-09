# Unified Cross-Provider Timing Attribution & Closed-Loop Optimization Architecture

## 1. Design Goals & Non-Negotiables

Phase 1 (`session_timing.py`, `session_timing_forensics.py`) proved that read-only trace analysis
can localize real multi-hour bottlenecks across Claude Hub's existing SQLite streams. To scale this
into a **cross-provider, cross-model attribution and continuous optimization closed loop**, the
system must satisfy four invariants:

1. **Decouple model speed from Hub/tool/network latency**: never misattribute slow shell polling,
   broken prompt caches, or Hub delivery retries to "the model is slow", and never hide slow
   prefill/thinking behind "tool overhead".
2. **Provider-honest normalization**: every metric carries an explicit observability confidence
   tier (`exact` / `derived` / `unavailable`) per provider (`maso`, `cursor`, `codex`, `claude`,
   `antigravity`) rather than fabricating precision that a provider does not emit.
3. **Human-gated rollout & verifiable proof**: automated diagnosis generates scoped proposals with
   explicit patch artifacts, baseline snapshots, and rollback recipes; no rule/config/transport
   mutation executes without explicit human confirmation or scoped canary gating, and every
   change is judged by matched before/after metrics (never inference).
4. **Zero-intrusion read path**: telemetry extraction stays append-only and read-mostly; analytics
   and verification jobs run out-of-band without blocking active Chat/Goal/Task streaming.

---

## 2. Canonical 6-Layer Cross-Provider Event & Phase Taxonomy (`v2`)

Every turn across every provider maps onto a single MECE 6-layer span tree plus orthogonal waste
overlays:

```
Turn Wall Clock (turn_started -> turn_completed)
├── Layer 1: User Boundary (excluded from Agent Active denominator)
│   ├── human_approval_wait      (approval_required -> approval_resolved; AskUserQuestion/AskQuestion)
│   └── human_acceptance_wait    (Workspace Task acceptance pause)
└── Agent Active Execution (100% denominator)
    ├── Layer 2: Hub Orchestration Overhead
    │   ├── hub_queue_wait       (task/schedule enqueue -> turn_started)
    │   ├── context_seed_ms      (rotated conversation seeding / first-turn prefix build)
    │   └── watchdog_delay_ms    (silent-stream detection latency before abort/retry)
    ├── Layer 3: Provider Delivery & Transport
    │   ├── session_handshake_ms (session create/resume / model catalog / PATCH model)
    │   ├── upload_ms            (image chunk upload / attachment staging)
    │   ├── post_ack_ms          (POST /messages -> message_injected / stream ack)
    │   └── transport_recovery_ms(SSE reconnects, HTTP/2 keepalive drops, delivery backoff)
    ├── Layer 4: Model Inference (Normalized for Context Size & Cache Hit)
    │   ├── model_prefill_wait   (input/tool-result -> first thinking/text/tool token)
    │   ├── model_thinking       (streaming reasoning span)
    │   └── model_output_decode  (visible response + tool-call JSON generation; eff. tok/s)
    ├── Layer 5: Tool & Child Execution
    │   ├── tool_shell_active    (productive shell/build/test execution)
    │   ├── tool_sync_polling    (sleep/while/--wait/long yield_time_ms anti-pattern)
    │   ├── tool_file_search     (Read/Edit/Grep/Glob, flagging 25s search timeouts)
    │   ├── tool_external_io     (network/API/MCP/CLI calls)
    │   └── subagent_wait        (blocking parent wait on child Task/subagent)
    └── Layer 6: Unattributed Residual (must stay < 2%; alerts if instrumentation drifts)

Orthogonal Overlays (NEVER double-counted into Turn Wall Clock):
  - rework_sunk_ms: cancelled / failed / steered / review-rejected turns
  - retry_churn_ms: failed tool calls + MASO JS SyntaxError retries + env/path blind-tries
  - serial_amplification_ms: inter-step model wait burned by consecutive atomic 1-tool chains
  - cache_miss_penalty_ms: excess step wait attributable to <50% prompt cache hit rate
```

### Provider Normalization & Confidence Matrix

| Layer / Signal | MASO HTTP | Cursor | Codex | Claude | Antigravity |
| --- | --- | --- | --- | --- | --- |
| Turn boundary & status | `exact` | `exact` | `exact` | `exact` | `exact` |
| Hub delivery & rejection reason | `exact` (after `input.py` patch) | `derived` | `derived` | `derived` | `derived` |
| Model total latency (`prefill+think+decode`) | `exact` | `exact` | `exact` | `exact` | `exact` |
| Prefill vs Thinking split | `derived` (chunked thinking) | `exact` | `derived` (status markers) | `exact` | `derived` |
| Prompt cache hit rate & tokens | `exact` (on metered turns) | `partial` | `exact` | `exact` | `partial` |
| Tool duration, args & failure reason | `exact` (`exec` wraps inner batch) | `exact` | `exact` | `exact` | `exact` |
| Context compaction | `exact` (`Condensing context…`) | `unavailable` (needs unify) | `unavailable` (needs unify) | `unavailable` (needs unify) | `unavailable` |

**Cross-Provider Fairness Rules**:
- Never compare raw `llm_wait_ms` between MASO (chunked thinking) and Claude/Cursor; compare
  `llm_total_ms` and `cache_adjusted_step_wait_ms` (bucketed by `<32k / 32k-128k / >128k` input
  tokens and `<50% vs >=50%` cache hit rate).
- Exclude MASO Code Mode `exec` from "atomic 1-tool serial step" counts (because one `exec`
  batches multiple inner tools via `Promise.all`), while tracking its inner JS syntax retries
  explicitly.

---

## 3. Multi-Dimensional Aggregation Cube

Metrics (`p50`, `p90`, `p99`, `total_ms`, `share`, `failure_rate`, `rework_rate`,
`tools_per_step`, `cache_hit_rate`, `effective_output_tps`, plus the 7 forensic KPIs) are
aggregated across six orthogonal dimensions:

1. **`provider`** (`maso`, `cursor`, `codex`, `claude`, `antigravity`)
2. **`model`** (normalized canonical model ID + reasoning effort tier)
3. **`task_type`** (lightweight rule classifier over prompt/title/tools: `bugfix`, `feature`,
   `code_review`, `perf_benchmark`, `ops_deploy`, `research_qa`)
4. **`repo / workspace`** (derived from `tab.cwd` / `workspace_id` / git root)
5. **`tool`** (canonical tool category + raw tool name + command sub-category)
6. **`origin`** (`web`, `feishu`, `voice_companion`, `goal`, `workspace`, `scheduled_task`)

Pre-aggregated daily rollups (`timing_daily_rollups` SQLite table in Phase 2) eliminate full
4.5M-event rescans for 30d/90d dashboards while keeping raw turn drill-down exact.

---

## 4. Closed-Loop Auto-Diagnosis → Verification → Rollback Engine

```
  [1. Telemetry & Forensic Mining]     (session_timing.py + session_timing_forensics.py)
                 │
                 ▼
  [2. Automated Diagnosis Rules]       Deterministic threshold + trend detectors per layer
                 │                     (e.g., search_timeout >= 3, serial_ratio > 0.65,
                 │                      delivery_reject_burst >= 5, cache_ratio > 2.0x)
                 ▼
  [3. OptimizationProposal Registry]   Stores: proposal_id, target_scope (repo/provider/hub),
                 │                     risk_tier (L0 config / L1 prompt / L2 hub code),
                 │                     exact patch diff, baseline snapshot, success & rollback KPIs
                 ▼
  [4. Human Confirmation & Canary]     L0/L1/L2 ALL require explicit approval initially.
                 │                     Canary applies to 1 repo / 1 workspace / 1 feature flag.
                 ▼
  [5. Matched Before/After Verifier]   `claude-hub timing compare` (stratified by provider/repo)
                 │                     Guardrails: N >= 20 turns/window, neutral band ±5%,
                 │                     secondary guardrails: task success rate & review cycles
                 ▼
  [6. Promote or Auto-Rollback]        - Verified green -> promote scope & archive evidence
                                       - Regression on failure_rate/rework_rate -> revert patch
                                         automatically (or flag rollback) + capture Hub Lesson
```

### Risk Tiers & Rollout Policy
- **L0 — Environment & Search Hygiene** (`.rgignore`, `.cursorignore`, repo `.venv` docs): lowest
  risk, instant local benchmark proof, 1-command revert (`rm`/git revert).
- **L1 — Prompt / Skill / Orchestration Rules** (`AGENTS.md`, Cursor Rules, Skill templates for
  batching, async `schedule`/`--background`, MASO `data` payload rule): low risk, verified over
  3–7 day matched window via `timing compare` (`avg_tools_per_llm_step`, `sync_polling_ms`,
  `maso_js_syntax_errors`).
- **L2 — Hub Runtime & Transport Code** (`runtime/input.py` delivery-error propagation,
  `maso_http.py` idempotent health probe & bounded backoff, silent-turn early watchdog alert):
  medium risk, requires isolated worktree + full unit/integration tests + canary monitoring before
  global rollout.

---

## 5. Phased Implementation Roadmap & Module Map

| Phase | Scope | New / Modified Modules | Status |
| --- | --- | --- | --- |
| **Phase 1 (Done)** | Read-only MECE timing engine, bottleneck rules, `/api/timing/{overview,sessions,tasks}`, CLI, offline HTML | `models/schema_domains/session_timing.py`, `services/session_timing{,_parser,_diagnosis}.py`, `api/timing.py`, `cli/commands/timing.py` | **Implemented & Verified** |
| **Phase 1.5 (Done — Prototype)** | Payload-level forensic playbooks (`timing insights`) + Before/After statistical comparator (`timing compare`) + live internal interactive dashboard | `services/session_timing_forensics.py`, `/api/timing/{insights,compare}`, `cli/commands/timing.py` | **Prototyped & Verified** |
| **Phase 2 (Next)** | Low-intrusion trace instrumentation + incremental rollup cache | `runtime/input.py` (preserve delivery `error_class`/`error_detail` + `delivery=steer`), `maso_http.py` (pre-send health probe + bounded backoff + handshake timestamps), `services/timing_rollup_store.py` (SQLite incremental per-turn summary table) | Ready for design/patch |
| **Phase 3** | Multi-dimensional cube (`task_type × repo × model`) + Proposal Registry + Canary/Rollback workflow | `services/timing_proposals.py`, `api/timing_proposals.py`, `frontend/src/views/TimingDashboardView.vue`, scheduled weekly digest via `claude-hub schedule` | Planned |

### Best First Prototypes (Why)
1. **Already Prototyped Today**: `session_timing_forensics.py` (`timing insights` + `timing compare`)
   — immediately answers *"how do I optimize?"* with real payload proofs AND objectively gates
   every subsequent fix via before/after window comparison.
2. **Next Best Prototype (Phase 2a)**: `runtime/input.py` delivery-error propagation +
   `maso_http.py` handshake/retry span instrumentation (~60 lines) — directly unlocks Layer 3
   (Provider Delivery vs Model Inference separation) and solves the blind `failed to deliver turn
   to provider` retry storm observed in production.
3. **Next Best Prototype (Phase 2b)**: Incremental per-turn SQLite rollup cache
   (`timing_turn_summaries`) — turns 7d/30d overview + compare queries from ~6s cold scans into
   `<100ms` interactive queries for a native Hub Web UI view.
