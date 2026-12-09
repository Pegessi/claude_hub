# Subagent Priority Quota Freshness, Tier Fallback, and `agent run --tier` Guidance (2026-12-09)

## Context & Root Causes

An end-to-end audit of global Subagent Priority routing and subagent delegation across Workspace tasks, `dot delegate`, `claude-hub agent run`, and Cross-Review uncovered two classes of issues:

1. **Backend Quota & Priority Routing Gaps**:
   - **30-second soft-TTL stale quota blind spot**: `provider_quota._QUOTA_CACHE_TTL` was 30 seconds, and `read_provider_quota_best_effort` returned soft-expired cache entries marked `stale=True` while refreshing asynchronously. Because `cross_reviewer.is_candidate_quota_exhausted` and `is_candidate_below_reserve` treated any `quota.stale == True` as non-authoritative (`False`), both exhaustion (`state="over"`, `0%`) and `quota_reserve_percent` protection became inactive during routine routing calls (>30s after the previous probe). In addition, a single elapsed window in `read_codex_quota` or `read_antigravity_quota` marked the entire `ProviderQuota` `stale=True` even when sibling windows remained active.
   - **Lightweight tier fallback order and preference protection**: `resolve_priority_target("lightweight")` inserted unconfigured `_live_maso_candidates(lightweight=True)` ahead of `preferred_candidates` (Primary Tier), contradicting the UI contract (*"Falls back to the Primary tier when empty"*), and sorted configured preferences together with unconfigured `no_limit` catalog endpoints on `below_reserve`.
   - **Antigravity adaptation, `fast` passthrough, and reviewer selection**:
     - `SubagentService._create_locked` and `cli/commands/subagents.py` forced `solo_mode=False` whenever `agent_type == AgentType.ANTIGRAVITY`, breaking headless subagent tool execution unless `--solo` was passed explicitly.
     - `resolve_agent_model_family` hardcoded unpinned `AgentType.ANTIGRAVITY` to `"argon"`, causing cross-review heterogeneity checks to falsely reject `maso:gemini-4-argon` reviewers.
     - `api/workspaces.py` and `dot/runtime/work.py` discarded `launch_env` fast flags from `resolve_priority_target`; `dot delegate --model` without `--agent` hardcoded `"codex"` without consulting configured preferences or provider catalogs.
     - `workspace_manager/subagent_review.py` and `_review.py` checked `"CLAUDE_MODEL"` instead of `"ANTHROPIC_MODEL"`, only resolved active tab models (`spec_key`) for MASO/Cursor, and `_select_or_create_reviewer` reused any idle heterogeneous reviewer session before checking higher-ranked `cross_targets`.

2. **Subagent Delegation CLI & Prompt Guidance**:
   - `claude-hub agent run` lacked a `--tier primary|lightweight` flag to select Lightweight Priority without hardcoding `--provider`.
   - `EXECUTION_POLICY`, `_AGENT_RUN_GUIDANCE`, `goal_run/prompts.py`, `dot/prompts.py`, and `LIFECYCLE_RECIPE` either encouraged provider-native subagents for general subtasks or used `--provider codex` as the default CLI example.

## Design & Changes

1. **Per-Window Staleness Isolation & Window-Aware Soft-TTL Quota Trust**:
   - Added `QuotaLimit.stale: bool = False` (omitted from JSON dumps when `False` to preserve non-stale catalog schema compatibility) in `models/schema_domains/quota.py` and updated `provider_quota.py` (`_QUOTA_CACHE_TTL = 120.0`, `_QUOTA_HARD_STALE_TTL = 900.0`) so `ProviderQuota.stale` is only set from window rollovers when *all* parsed windows on that provider have expired, while `read_provider_quota_best_effort` also awaits fast refreshes up to `timeout` when a cached entry exceeds the 15-minute hard-stale threshold.
   - Extracted quota eligibility helpers into `cross_reviewer_quota.py` (re-exported from `cross_reviewer.py`) with `_is_quota_reading_usable` (`as_of <= 15 min` when `quota.stale` is `True`) and `_is_limit_window_usable` (`resets_at > now`) so un-reset windows remain enforced across soft-TTL cache refreshes and automatically release once `resets_at <= now`.

2. **Lightweight Fallback Order & Configured Preference Protection**:
   - Updated `resolve_priority_target` in `cross_reviewer.py` to evaluate configured tiers (`lightweight_candidates -> preferred_candidates` for `"lightweight"`, `preferred_candidates` for `"primary"`) ahead of the unconfigured discovery/CLI fallback pool (`_live_maso_candidates(lightweight=True) -> _live_maso_candidates() -> _available_cli_candidates`), applying `quota_reserve_percent` partitioning within each pool.

3. **Antigravity, `fast` Passthrough, Model-Only `dot delegate`, and Ranked Reviewer Reuse**:
   - Removed the `AgentType.ANTIGRAVITY` `solo_mode=False` override in `services/subagents.py` and `cli/commands/subagents.py` so Antigravity subagents inherit `parent.solo_mode` (or default to `True` without a parent) like every other headless Chat provider.
   - Derived unpinned `AgentType.ANTIGRAVITY` model family from `cached_model_catalog_for("antigravity")` in `resolve_agent_model_family`, stopped passing MASO `model_seq` to non-MASO/non-Cursor candidates in `select_cross_reviewer_candidates`, and updated `_STATIC_MODELS` / `_static_options` in `native.py` with `gemini-4-neon*` and `gemini-4-carbon*` fallback slugs.
   - Added `extract_resolved_fast` and propagated `fast` across `api/workspaces.py`, `dot/runtime/work.py`, and `services/subagents.py`; added `_infer_delegate_agent_from_model` in `dot/runtime/work.py`.
   - Unified `model_env_key` / `_PROVIDER_MODEL_ENV_KEYS` lookups (`ANTHROPIC_MODEL`, `ANTIGRAVITY_MODEL`, `CODEX_MODEL`, `CURSOR_MODEL`, `MASO_MODEL`) in `subagent_review.py` and `_review.py`, and updated `_select_or_create_reviewer` to match idle reviewer sessions in `cross_targets` priority order before spawning or falling back.

4. **`claude-hub agent run --tier` & Lightweight Prompt Alignment**:
   - Added `tier: Literal["primary", "lightweight"] = "primary"` to `SubagentCreate` / `Subagent`, `--tier primary|lightweight` to `claude-hub agent run`, and tier-aware candidate resolution in `services/subagent_defaults.py` (`SubagentService._resolve_subagent_defaults`, both when `--provider` is omitted and when `--provider` is given without `--model`).
   - Updated `agent_execution_policy.py` (`EXECUTION_POLICY` and `SUBAGENT_EXECUTION_POLICY`), `guidance.py` (`_AGENT_RUN_GUIDANCE`), `goal_run/prompts.py`, `dot/prompts.py`, and `cli/commands/common.py` within existing UTF-8 context byte budgets: reserving direct tools and native subagents for short local read-only lookups (explicitly preserving short exploratory fan-out inside subagents) while routing substantive coding, deep parallel research, benchmarks, and long background subtasks to `claude-hub agent run` without `--provider`.

## Validation

- Full verification suite `./scripts/verify.sh all` passed 9/9 targets (`docs`, `checkout-safety`, `backend-format`, `backend-types`, `backend-tests` 8,923 collected tests, `frontend-lint`, `frontend-types`, `frontend-tests` 1,681 tests, `frontend-build`).
