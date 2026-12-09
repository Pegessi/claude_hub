"""Bottleneck diagnosis, verifiable optimization recommendations, and report renderers.

All diagnosis rules are transparent, threshold-driven, and strictly grounded in
measured trace metrics. Recommendations always carry ``requires_human_confirmation=True``
and an explicit ``verification_metric`` so optimization remains human-in-the-loop.
"""

from __future__ import annotations

import html
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..models.schema_domains import session_timing as _st

_PHASE_KEYS: Tuple[str, ...] = (
    "llm_wait_ms",
    "llm_thinking_ms",
    "llm_output_ms",
    "tool_shell_ms",
    "tool_file_ms",
    "tool_external_ms",
    "subagent_wait_ms",
    "context_condense_ms",
    "retry_reconnect_ms",
    "unattributed_overhead_ms",
)

_PHASE_LABELS: Dict[str, Tuple[str, str]] = {
    "llm_wait_ms": ("LLM Wait / TTFT", "#3b82f6"),
    "llm_thinking_ms": ("LLM Thinking", "#6366f1"),
    "llm_output_ms": ("LLM Output", "#0ea5e9"),
    "tool_shell_ms": ("Tools: Shell / Exec", "#f59e0b"),
    "tool_file_ms": ("Tools: File / Search", "#10b981"),
    "tool_external_ms": ("Tools: External / Wait", "#14b8a6"),
    "subagent_wait_ms": ("Subagent Wait", "#a855f7"),
    "context_condense_ms": ("Context Condense", "#ec4899"),
    "retry_reconnect_ms": ("Retry / Reconnect", "#ef4444"),
    "unattributed_overhead_ms": ("Unattributed Overhead", "#94a3b8"),
}


def compute_latency_stats(samples: Sequence[int]) -> _st.LatencyStatsMs:
    """Compute count/total/avg/p50/p90/max over non-negative millisecond samples."""
    clean = sorted(max(0, int(v)) for v in samples)
    if not clean:
        return _st.LatencyStatsMs()
    n = len(clean)
    total = sum(clean)

    def _pct(p: float) -> int:
        if n == 1:
            return clean[0]
        idx = min(n - 1, max(0, int(math.ceil(p * n)) - 1))
        return clean[idx]

    return _st.LatencyStatsMs(
        count=n,
        total_ms=total,
        avg_ms=int(round(total / n)),
        p50_ms=_pct(0.50),
        p90_ms=_pct(0.90),
        max_ms=clean[-1],
    )


def compute_phase_shares(phases: _st.PhaseBreakdownMs) -> Dict[str, float]:
    """Return each phase's fraction of ``agent_active_ms`` (rounded to 4 decimals)."""
    denom = phases.agent_active_ms
    if denom <= 0:
        return {k: 0.0 for k in _PHASE_KEYS}
    return {k: round(getattr(phases, k) / denom, 4) for k in _PHASE_KEYS}


def compute_cache_correlation(
    turns: Sequence[_st.TurnTimingRecord],
    *,
    threshold_rate: float = 0.5,
) -> _st.CacheLatencyCorrelation:
    """Compare average LLM step wait latency across low vs high prompt cache hit turns."""
    metered = [t for t in turns if t.input_tokens > 0 and t.llm_steps > 0]
    if not metered:
        return _st.CacheLatencyCorrelation(threshold_rate=threshold_rate)

    total_inp = sum(t.input_tokens for t in metered)
    total_cached = sum(t.cached_tokens for t in metered)
    overall_rate = round(total_cached / total_inp, 4) if total_inp > 0 else None

    low_waits: List[int] = []
    high_waits: List[int] = []
    for t in metered:
        rate = t.cache_hit_rate if t.cache_hit_rate is not None else 0.0
        if rate < threshold_rate:
            low_waits.append(t.avg_step_wait_ms)
        else:
            high_waits.append(t.avg_step_wait_ms)

    low_avg = int(round(sum(low_waits) / len(low_waits))) if low_waits else None
    high_avg = int(round(sum(high_waits) / len(high_waits))) if high_waits else None
    ratio: Optional[float] = None
    if low_avg is not None and high_avg is not None and high_avg > 0:
        ratio = round(low_avg / high_avg, 2)

    return _st.CacheLatencyCorrelation(
        metered_turns=len(metered),
        overall_cache_hit_rate=overall_rate,
        low_cache_turns=len(low_waits),
        high_cache_turns=len(high_waits),
        low_cache_avg_step_wait_ms=low_avg,
        high_cache_avg_step_wait_ms=high_avg,
        low_to_high_ratio=ratio,
        threshold_rate=threshold_rate,
    )


def diagnose_bottlenecks_and_recommendations(
    *,
    phases: _st.PhaseBreakdownMs,
    turns: Sequence[_st.TurnTimingRecord],
    top_tools: Sequence[_st.ToolTimingSummary],
    cache_correlation: _st.CacheLatencyCorrelation,
    total_llm_steps: int,
    total_tool_calls: int,
    total_tool_failed_calls: int,
    total_condense_count: int,
    total_reconnect_attempts: int,
    total_error_count: int,
    human_acceptance_wait_ms: Optional[int] = None,
    review_cycle: int = 0,
) -> Tuple[List[_st.TimingBottleneck], List[_st.OptimizationSuggestion]]:
    """Identify primary Agent & system bottlenecks and propose verifiable options."""
    bottlenecks: List[_st.TimingBottleneck] = []
    recommendations: List[_st.OptimizationSuggestion] = []

    active_ms = phases.agent_active_ms
    if active_ms <= 0 and phases.human_approval_wait_ms <= 0:
        return bottlenecks, recommendations

    def _share(ms: int) -> float:
        return round(ms / active_ms, 4) if active_ms > 0 else 0.0

    def _sev(share: float, high_t: float, med_t: float) -> _st.TimingSeverity:
        if share >= high_t:
            return "high"
        if share >= med_t:
            return "medium"
        return "low"

    # 1. LLM step wait / TTFT & serial round-trip amplification
    llm_wait_share = _share(phases.llm_wait_ms)
    tools_per_step = (total_tool_calls / total_llm_steps) if total_llm_steps > 0 else 0.0
    avg_step_wait_ms = (
        int(round(phases.llm_wait_ms / total_llm_steps)) if total_llm_steps > 0 else 0
    )
    if phases.llm_wait_ms >= 5_000 and llm_wait_share >= 0.25:
        sev = _sev(llm_wait_share, 0.45, 0.30)
        bottlenecks.append(
            _st.TimingBottleneck(
                code="llm_step_wait_dominant",
                category="llm_latency",
                severity=sev,
                title="LLM step wait / prefill latency dominates active execution",
                impact_ms=phases.llm_wait_ms,
                impact_share=llm_wait_share,
                summary=(
                    f"LLM pre-response wait accounts for {llm_wait_share * 100:.1f}% "
                    f"({format_duration_ms(phases.llm_wait_ms)}) across {total_llm_steps} steps "
                    f"(avg {format_duration_ms(avg_step_wait_ms)}/step)."
                ),
                evidence={
                    "llm_wait_ms": phases.llm_wait_ms,
                    "llm_steps": total_llm_steps,
                    "avg_step_wait_ms": avg_step_wait_ms,
                    "tools_per_llm_step": round(tools_per_step, 2),
                    "overall_cache_hit_rate": cache_correlation.overall_cache_hit_rate,
                },
            )
        )
        if total_llm_steps >= 8 and tools_per_step < 1.35 and total_tool_calls >= 6:
            recommendations.append(
                _st.OptimizationSuggestion(
                    id="batch-independent-tool-calls",
                    title="Batch independent reads/checks to cut LLM round-trip count",
                    category="llm_latency",
                    priority=sev,
                    hypothesis=(
                        f"Agent averaged only {tools_per_step:.2f} tool calls per LLM step across "
                        f"{total_llm_steps} steps, paying {format_duration_ms(avg_step_wait_ms)} "
                        "of prefill/TTFT wait repeatedly."
                    ),
                    suggested_action=(
                        "Guide prompts/skills to batch independent file reads, greps, and checks "
                        "into single parallel tool turns or compound scripts instead of serial 1-call steps."
                    ),
                    expected_impact=(
                        "Reducing LLM steps by 30–40% directly saves proportional step-wait latency "
                        f"(~{format_duration_ms(int(phases.llm_wait_ms * 0.35))} on comparable workload)."
                    ),
                    verification_metric=(
                        "Compare llm_steps per turn, avg_tools_per_llm_step (>1.8), and "
                        "phases.llm_wait_ms on a matched task replay."
                    ),
                    evidence_refs=["bottleneck:llm_step_wait_dominant"],
                    requires_human_confirmation=True,
                )
            )
        if (
            cache_correlation.low_cache_turns >= 2
            and cache_correlation.overall_cache_hit_rate is not None
            and cache_correlation.overall_cache_hit_rate < 0.6
        ):
            recommendations.append(
                _st.OptimizationSuggestion(
                    id="improve-prompt-cache-stability",
                    title="Stabilize prompt prefix & reduce cache-busting context churn",
                    category="context_management",
                    priority="medium",
                    hypothesis=(
                        f"Overall prompt cache hit rate is {cache_correlation.overall_cache_hit_rate * 100:.1f}% "
                        f"({cache_correlation.low_cache_turns} low-cache turns), increasing prefill latency."
                    ),
                    suggested_action=(
                        "Keep system/repo instructions stable across turns, avoid frequent mid-session "
                        "model/mode switches or volatile timestamp injections at prompt head, and prefer "
                        "append-only context."
                    ),
                    expected_impact="Higher prompt cache hit rate (>75%) reduces per-step TTFT/prefill time.",
                    verification_metric=(
                        "Track cache_correlation.overall_cache_hit_rate and "
                        "llm_step_wait.p50_ms before/after prompt stabilization."
                    ),
                    evidence_refs=["bottleneck:llm_step_wait_dominant", "cache_correlation"],
                    requires_human_confirmation=True,
                )
            )

    # 2. LLM thinking/reasoning dominance
    thinking_share = _share(phases.llm_thinking_ms)
    if phases.llm_thinking_ms >= 10_000 and thinking_share >= 0.30:
        sev = _sev(thinking_share, 0.50, 0.35)
        bottlenecks.append(
            _st.TimingBottleneck(
                code="llm_thinking_dominant",
                category="llm_latency",
                severity=sev,
                title="Extended reasoning / thinking consumes a large share of Agent time",
                impact_ms=phases.llm_thinking_ms,
                impact_share=thinking_share,
                summary=(
                    f"Model thinking/reasoning took {thinking_share * 100:.1f}% "
                    f"({format_duration_ms(phases.llm_thinking_ms)}) of active Agent time."
                ),
                evidence={
                    "llm_thinking_ms": phases.llm_thinking_ms,
                    "llm_output_ms": phases.llm_output_ms,
                    "llm_steps": total_llm_steps,
                },
            )
        )
        recommendations.append(
            _st.OptimizationSuggestion(
                id="tier-reasoning-effort-by-step",
                title="Match model reasoning effort to task complexity",
                category="llm_latency",
                priority=sev,
                hypothesis=(
                    f"High reasoning budget spent {format_duration_ms(phases.llm_thinking_ms)} "
                    f"({thinking_share * 100:.1f}%) in thinking streams, including routine lookups/edits."
                ),
                suggested_action=(
                    "Use medium/low reasoning effort or faster subagents for mechanical exploration, "
                    "formatting, and log slicing; reserve high/xhigh reasoning for design and root-cause steps."
                ),
                expected_impact="Cuts wall-clock latency on routine turns without sacrificing hard-step quality.",
                verification_metric="Track phases.llm_thinking_ms share and turn_duration.p50_ms per model/effort.",
                evidence_refs=["bottleneck:llm_thinking_dominant"],
                requires_human_confirmation=True,
            )
        )

    # 3. Tool execution bottleneck (shell / external / dominant single tool)
    tool_share = _share(phases.tool_total_ms)
    if phases.tool_total_ms >= 5_000 and tool_share >= 0.25:
        sev = _sev(tool_share, 0.45, 0.30)
        top_tool = top_tools[0] if top_tools else None
        top_tool_desc = (
            f" Top tool: {top_tool.name} ({top_tool.calls} calls, {format_duration_ms(top_tool.total_ms)}, "
            f"p90 {format_duration_ms(top_tool.p90_ms)})."
            if top_tool is not None
            else ""
        )
        bottlenecks.append(
            _st.TimingBottleneck(
                code="tool_execution_dominant",
                category="tool_execution",
                severity=sev,
                title="Tool execution is a primary wall-clock bottleneck",
                impact_ms=phases.tool_total_ms,
                impact_share=tool_share,
                summary=(
                    f"Tool execution took {tool_share * 100:.1f}% ({format_duration_ms(phases.tool_total_ms)}: "
                    f"shell {format_duration_ms(phases.tool_shell_ms)}, "
                    f"file {format_duration_ms(phases.tool_file_ms)}, "
                    f"external {format_duration_ms(phases.tool_external_ms)}).{top_tool_desc}"
                ),
                evidence={
                    "tool_total_ms": phases.tool_total_ms,
                    "tool_shell_ms": phases.tool_shell_ms,
                    "tool_file_ms": phases.tool_file_ms,
                    "tool_external_ms": phases.tool_external_ms,
                    "top_tool": top_tool.name if top_tool else None,
                    "top_tool_ms": top_tool.total_ms if top_tool else 0,
                    "top_tool_p90_ms": top_tool.p90_ms if top_tool else 0,
                },
            )
        )
        recommendations.append(
            _st.OptimizationSuggestion(
                id="accelerate-top-slow-tools",
                title="Optimize or narrow the slowest tool commands (targeted tests / caching / parallelism)",
                category="tool_execution",
                priority=sev,
                hypothesis=(
                    f"Shell/external tool execution consumed {tool_share * 100:.1f}% of Agent wall-clock."
                    + (
                        f" '{top_tool.name}' alone accounted for {format_duration_ms(top_tool.total_ms)}."
                        if top_tool
                        else ""
                    )
                ),
                suggested_action=(
                    "Use focused test/build targets during iteration before full-suite verification, "
                    "reuse warm worktree venvs/caches, and parallelize independent shell/read operations."
                ),
                expected_impact="Directly reduces tool_shell_ms and p90 tool call latency.",
                verification_metric="Track phases.tool_shell_ms, top_tools[0].p90_ms, and tool_parallelism.",
                evidence_refs=["bottleneck:tool_execution_dominant"],
                requires_human_confirmation=True,
            )
        )

    # 4. Tool failure churn
    tool_fail_rate = (total_tool_failed_calls / total_tool_calls) if total_tool_calls > 0 else 0.0
    if total_tool_failed_calls >= 3 and (tool_fail_rate >= 0.12 or phases.tool_failed_ms >= 10_000):
        fail_share = _share(phases.tool_failed_ms)
        sev = "high" if (tool_fail_rate >= 0.25 or fail_share >= 0.15) else "medium"
        failed_tools = [t for t in top_tools if t.failed_calls > 0][:3]
        bottlenecks.append(
            _st.TimingBottleneck(
                code="tool_failure_churn",
                category="tool_execution",
                severity=sev,
                title="Repeated failed tool calls cause execution churn",
                impact_ms=phases.tool_failed_ms,
                impact_share=fail_share,
                summary=(
                    f"{total_tool_failed_calls}/{total_tool_calls} tool calls failed "
                    f"({tool_fail_rate * 100:.1f}%), directly burning "
                    f"{format_duration_ms(phases.tool_failed_ms)} plus extra recovery LLM steps."
                ),
                evidence={
                    "tool_failed_calls": total_tool_failed_calls,
                    "tool_calls": total_tool_calls,
                    "tool_failure_rate": round(tool_fail_rate, 4),
                    "tool_failed_ms": phases.tool_failed_ms,
                    "failing_tools": [
                        {"name": t.name, "failed": t.failed_calls, "total": t.calls}
                        for t in failed_tools
                    ],
                },
            )
        )
        recommendations.append(
            _st.OptimizationSuggestion(
                id="reduce-tool-failure-churn",
                title="Eliminate recurring tool call failures via preflight checks or safer command wrappers",
                category="tool_execution",
                priority=sev,
                hypothesis=(
                    f"{tool_fail_rate * 100:.1f}% tool failure rate triggers extra LLM correction cycles."
                ),
                suggested_action=(
                    "Inspect the top failing tool commands (missing paths, quote escaping, env setup, "
                    "or flaky external dependencies) and capture reusable lessons/preflight scripts."
                ),
                expected_impact="Cuts both wasted tool_failed_ms and downstream retry LLM round-trips.",
                verification_metric="Track total_tool_failed_calls / total_tool_calls (<5%) and tool_failed_ms.",
                evidence_refs=["bottleneck:tool_failure_churn"],
                requires_human_confirmation=True,
            )
        )

    # 5. Subagent blocking wait
    subagent_share = _share(phases.subagent_wait_ms)
    if phases.subagent_wait_ms >= 10_000 and subagent_share >= 0.15:
        sev = _sev(subagent_share, 0.35, 0.20)
        bottlenecks.append(
            _st.TimingBottleneck(
                code="subagent_blocking_wait",
                category="subagent_orchestration",
                severity=sev,
                title="Main agent spends significant wall-clock blocked on subagents",
                impact_ms=phases.subagent_wait_ms,
                impact_share=subagent_share,
                summary=(
                    f"Subagent delegation/wait consumed {subagent_share * 100:.1f}% "
                    f"({format_duration_ms(phases.subagent_wait_ms)}) of main-thread active time."
                ),
                evidence={"subagent_wait_ms": phases.subagent_wait_ms},
            )
        )
        recommendations.append(
            _st.OptimizationSuggestion(
                id="tighten-subagent-scope-and-overlap",
                title="Overlap independent local work with subagents and bound delegated briefs",
                category="subagent_orchestration",
                priority=sev,
                hypothesis=(
                    f"Main thread waited {format_duration_ms(phases.subagent_wait_ms)} synchronously for child agents."
                ),
                suggested_action=(
                    "Dispatch independent subagents in one parallel batch, keep local non-dependent work "
                    "moving before waiting, and pick faster models for mechanical exploration subagents."
                ),
                expected_impact="Reduces critical-path subagent_wait_ms on multi-agent turns.",
                verification_metric="Track phases.subagent_wait_ms share and slowest child subagent duration.",
                evidence_refs=["bottleneck:subagent_blocking_wait"],
                requires_human_confirmation=True,
            )
        )

    # 6. Context condensing overhead (only when compaction pause is material or frequent with cache impact)
    condense_share = _share(phases.context_condense_ms)
    if (phases.context_condense_ms >= 5_000 and condense_share >= 0.03) or (
        total_condense_count >= 5
        and (
            cache_correlation.overall_cache_hit_rate is None
            or cache_correlation.overall_cache_hit_rate < 0.85
        )
    ):
        sev = "high" if condense_share >= 0.15 else ("medium" if condense_share >= 0.07 else "low")
        bottlenecks.append(
            _st.TimingBottleneck(
                code="context_condensation_overhead",
                category="context_management",
                severity=sev,
                title="Frequent or slow context condensation interrupts execution",
                impact_ms=phases.context_condense_ms,
                impact_share=condense_share,
                summary=(
                    f"Context condensation ran {total_condense_count} time(s), taking "
                    f"{format_duration_ms(phases.context_condense_ms)} ({condense_share * 100:.1f}%)."
                ),
                evidence={
                    "condense_count": total_condense_count,
                    "context_condense_ms": phases.context_condense_ms,
                },
            )
        )
        recommendations.append(
            _st.OptimizationSuggestion(
                id="bound-tool-output-to-delay-compaction",
                title="Bound bulky tool output and split long multi-topic threads earlier",
                category="context_management",
                priority=sev,
                hypothesis=(
                    f"Context hit compaction {total_condense_count} times, adding pause time and resetting cache."
                ),
                suggested_action=(
                    "Filter/slice verbose logs and command output before returning to model context, and "
                    "start a fresh scoped session when switching to an unrelated task."
                ),
                expected_impact="Reduces compaction frequency and preserves prompt-cache hit rates.",
                verification_metric="Track total_condense_count and cache_correlation.overall_cache_hit_rate.",
                evidence_refs=["bottleneck:context_condensation_overhead"],
                requires_human_confirmation=True,
            )
        )

    # 7. Provider instability / reconnects / errors
    retry_share = _share(phases.retry_reconnect_ms)
    if total_reconnect_attempts >= 2 or total_error_count >= 2 or retry_share >= 0.05:
        sev = "high" if (total_error_count >= 5 or retry_share >= 0.15) else "medium"
        sample_errs: List[str] = []
        for t in turns:
            for e in t.error_samples:
                if e not in sample_errs and len(sample_errs) < 3:
                    sample_errs.append(e)
        bottlenecks.append(
            _st.TimingBottleneck(
                code="provider_reliability_overhead",
                category="provider_reliability",
                severity=sev,
                title="Provider errors, rate limits, or stream reconnects degrade throughput",
                impact_ms=phases.retry_reconnect_ms,
                impact_share=retry_share,
                summary=(
                    f"Observed {total_error_count} error event(s) and {total_reconnect_attempts} "
                    f"reconnect attempt(s) ({format_duration_ms(phases.retry_reconnect_ms)} explicit overhead)."
                ),
                evidence={
                    "error_count": total_error_count,
                    "reconnect_attempts": total_reconnect_attempts,
                    "retry_reconnect_ms": phases.retry_reconnect_ms,
                    "error_samples": sample_errs,
                },
            )
        )
        recommendations.append(
            _st.OptimizationSuggestion(
                id="mitigate-provider-errors-and-disconnects",
                title="Review error-prone provider/model routes and fallback quota policy",
                category="provider_reliability",
                priority=sev,
                hypothesis=(
                    f"{total_error_count} provider/transport errors and {total_reconnect_attempts} "
                    "reconnects caused turn interruptions and recovery retries."
                ),
                suggested_action=(
                    "Compare provider reliability in timing overview (by_provider); shift heavy workloads "
                    "away from rate-limited/flaky endpoints or adjust proxy/keepalive settings after review."
                ),
                expected_impact="Reduces failed/interrupted turns and reconnect stalls.",
                verification_metric="Track total_error_count, failed_turns rate, and retry_reconnect_ms.",
                evidence_refs=["bottleneck:provider_reliability_overhead"],
                requires_human_confirmation=True,
            )
        )

    # 8. Turn-level rework / cancelled / steered / failed turns (orthogonal to completed-turn tool failures)
    rework_share = _share(phases.rework_agent_ms)
    rework_turns_list = [t for t in turns if t.phases.rework_agent_ms > 0]
    if rework_turns_list and phases.rework_agent_ms >= 5_000 and rework_share >= 0.12:
        sev = _sev(rework_share, 0.30, 0.18)
        reason_counts: Dict[str, int] = {}
        for t in rework_turns_list:
            for r in t.rework_reasons:
                reason_counts[r] = reason_counts.get(r, 0) + 1
        bottlenecks.append(
            _st.TimingBottleneck(
                code="turn_rework_waste",
                category="rework_and_steering",
                severity=sev,
                title="Significant Agent time is sunk into cancelled, failed, or steered rework",
                impact_ms=phases.rework_agent_ms,
                impact_share=rework_share,
                summary=(
                    f"Rework/failed work accounts for {rework_share * 100:.1f}% "
                    f"({format_duration_ms(phases.rework_agent_ms)}) across {len(rework_turns_list)} "
                    f"flagged turn(s)."
                ),
                evidence={
                    "rework_agent_ms": phases.rework_agent_ms,
                    "rework_turns": len(rework_turns_list),
                    "reason_counts": reason_counts,
                    "review_cycle": review_cycle,
                },
            )
        )
        recommendations.append(
            _st.OptimizationSuggestion(
                id="align-plan-before-long-execution",
                title="Use short plan-alignment checkpoints before long multi-step turns",
                category="rework_and_steering",
                priority=sev,
                hypothesis=(
                    f"{rework_share * 100:.1f}% of Agent active time was spent in cancelled, steered, "
                    "or failed turns."
                ),
                suggested_action=(
                    "For ambiguous or multi-file tasks, align scope/approach in a short initial turn "
                    "(or plan mode) before triggering long autonomous execution so mid-flight cancels drop."
                ),
                expected_impact="Lowers cancelled/steered turn ratio and wasted compute.",
                verification_metric="Track rework_rate (rework_agent_ms / agent_active_ms) across 7d windows.",
                evidence_refs=["bottleneck:turn_rework_waste"],
                requires_human_confirmation=True,
            )
        )

    # 9. Explicit external approval / task acceptance pauses (objective boundaries only)
    if phases.human_approval_wait_ms >= 60_000:
        approval_share_wall = (
            round(phases.human_approval_wait_ms / phases.turn_wall_ms, 4)
            if phases.turn_wall_ms > 0
            else 0.0
        )
        if approval_share_wall >= 0.20:
            bottlenecks.append(
                _st.TimingBottleneck(
                    code="in_turn_approval_pause",
                    category="external_pause",
                    severity="medium" if approval_share_wall >= 0.40 else "low",
                    title="In-turn approval/question pauses hold turns open (excluded from Agent active time)",
                    impact_ms=phases.human_approval_wait_ms,
                    impact_share=approval_share_wall,
                    summary=(
                        f"Explicit approval/AskUserQuestion pauses totaled "
                        f"{format_duration_ms(phases.human_approval_wait_ms)} "
                        f"({approval_share_wall * 100:.1f}% of raw turn wall-clock; "
                        "already excluded from Agent active time)."
                    ),
                    evidence={"human_approval_wait_ms": phases.human_approval_wait_ms},
                )
            )
    if human_acceptance_wait_ms is not None and human_acceptance_wait_ms >= 300_000:
        bottlenecks.append(
            _st.TimingBottleneck(
                code="task_acceptance_pause",
                category="external_pause",
                severity="low",
                title="Task lifecycle includes extended external acceptance wait",
                impact_ms=human_acceptance_wait_ms,
                impact_share=0.0,
                summary=(
                    f"Time from human acceptance request to acceptance was "
                    f"{format_duration_ms(human_acceptance_wait_ms)} (tracked separately from Agent execution)."
                ),
                evidence={"human_acceptance_wait_ms": human_acceptance_wait_ms},
            )
        )

    bottlenecks.sort(key=lambda b: (-b.impact_ms, b.code))
    return bottlenecks, recommendations


def format_duration_ms(ms: Optional[int]) -> str:
    """Format integer milliseconds into compact human-readable duration."""
    if ms is None:
        return "-"
    ms_int = max(0, int(ms))
    if ms_int < 1000:
        return f"{ms_int}ms"
    tenths = int(round(ms_int / 100.0))
    if tenths < 600:
        return f"{tenths / 10.0:.1f}s"
    mins, rem_tenths = divmod(tenths, 600)
    if mins < 60:
        return f"{mins}m{rem_tenths / 10.0:04.1f}s"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h{rem_m:02d}m"


def _fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "-"
    return f"{val * 100:.1f}%"


def _phase_rows_markdown(phases: _st.PhaseBreakdownMs, shares: Dict[str, float]) -> List[str]:
    lines = [
        "| Phase | Duration | Share of Agent Active |",
        "| --- | ---: | ---: |",
    ]
    for key in _PHASE_KEYS:
        ms = int(getattr(phases, key))
        if ms <= 0 and key in (
            "context_condense_ms",
            "retry_reconnect_ms",
            "unattributed_overhead_ms",
        ):
            continue
        label = _PHASE_LABELS[key][0]
        lines.append(f"| {label} | {format_duration_ms(ms)} | {_fmt_pct(shares.get(key, 0.0))} |")
    lines.append(
        f"| **Agent Active Total (MECE)** | **{format_duration_ms(phases.agent_active_ms)}** | **100.0%** |"
    )
    if phases.human_approval_wait_ms > 0:
        lines.append(
            f"| *In-Turn Approval / Question Pause (excluded)* | *{format_duration_ms(phases.human_approval_wait_ms)}* | *-* |"
        )
    if phases.rework_agent_ms > 0:
        rework_share = (
            phases.rework_agent_ms / phases.agent_active_ms if phases.agent_active_ms > 0 else 0.0
        )
        lines.append(
            f"| *Cross-Cutting: Rework / Failed / Cancelled* | *{format_duration_ms(phases.rework_agent_ms)}* | *{_fmt_pct(rework_share)}* |"
        )
    return lines


def render_session_markdown(report: _st.SessionTimingReport) -> str:
    """Render a concise human-readable Markdown report for one session."""
    lines: List[str] = [
        f"# Session Timing & Bottleneck Report: {report.title}",
        "",
        f"- **Session**: `{report.session_id}` (tab: `{report.tab_id or '-'}`)",
        f"- **Provider / Models**: `{report.provider}` / `{', '.join(report.models) or '-'}`",
        f"- **Turns**: {report.turns_total} total ({report.completed_turns} completed, "
        f"{report.cancelled_turns} cancelled, {report.failed_turns} failed, "
        f"{report.rework_turns} rework-flagged)",
        f"- **Agent Active Time**: **{format_duration_ms(report.phases.agent_active_ms)}** "
        f"(raw turn wall-clock: {format_duration_ms(report.phases.turn_wall_ms)}, "
        f"in-turn approval pause: {format_duration_ms(report.phases.human_approval_wait_ms)})",
        f"- **Latency Percentiles**: TTFT p50={format_duration_ms(report.ttft.p50_ms)} / "
        f"p90={format_duration_ms(report.ttft.p90_ms)} | "
        f"Turn p50={format_duration_ms(report.turn_duration.p50_ms)} / "
        f"p90={format_duration_ms(report.turn_duration.p90_ms)} | "
        f"Step Wait p50={format_duration_ms(report.llm_step_wait.p50_ms)}",
        f"- **Execution Efficiency**: {report.total_llm_steps} LLM steps, "
        f"{report.total_tool_calls} tool calls ({report.total_tool_failed_calls} failed), "
        f"{report.avg_tools_per_llm_step:.2f} tools/step, "
        f"tool parallelism {report.tool_parallelism:.2f}x, "
        f"rework share {_fmt_pct(report.rework_rate)}",
    ]
    if report.cache_correlation.metered_turns > 0:
        lines.append(
            f"- **Prompt Cache**: overall hit rate {_fmt_pct(report.cache_correlation.overall_cache_hit_rate)} "
            f"across {report.cache_correlation.metered_turns} metered turn(s)"
        )

    lines.extend(["", "## Agent Active Time Breakdown (MECE)", ""])
    lines.extend(_phase_rows_markdown(report.phases, report.phase_shares))

    if report.bottlenecks:
        lines.extend(["", "## Detected Bottlenecks", ""])
        for b in report.bottlenecks:
            lines.append(
                f"- **[{b.severity.upper()}] {b.title}** (`{b.code}`, "
                f"impact={format_duration_ms(b.impact_ms)} / {_fmt_pct(b.impact_share)}): {b.summary}"
            )

    if report.recommendations:
        lines.extend(["", "## Verifiable Optimization Options (Human Confirmation Required)", ""])
        for rec in report.recommendations:
            lines.append(f"- **[{rec.priority.upper()}] {rec.title}** (`{rec.id}`)")
            lines.append(f"  - Hypothesis: {rec.hypothesis}")
            lines.append(f"  - Action: {rec.suggested_action}")
            lines.append(f"  - Verify via: {rec.verification_metric}")

    if report.top_tools:
        lines.extend(
            [
                "",
                "## Top Tools",
                "",
                "| Tool | Category | Calls | Failed | Total | p50 | p90 | Max |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for t in report.top_tools[:10]:
            lines.append(
                f"| `{t.name}` | {t.category} | {t.calls} | {t.failed_calls} | "
                f"{format_duration_ms(t.total_ms)} | {format_duration_ms(t.p50_ms)} | "
                f"{format_duration_ms(t.p90_ms)} | {format_duration_ms(t.max_ms)} |"
            )

    if report.turns:
        lines.extend(
            [
                "",
                "## Per-Turn Breakdown (Slowest 12 by Agent Active Time)",
                "",
                "| Turn | Origin | Status | Active | LLM | Tools | Subagent | TTFT | Steps | Tools# | Flags |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        slowest = sorted(report.turns, key=lambda x: -x.phases.agent_active_ms)[:12]
        for tr in slowest:
            flags = ",".join(tr.rework_reasons) if tr.rework_reasons else "-"
            lines.append(
                f"| `{tr.turn_id[:16]}` | {tr.origin} | {tr.status} | "
                f"{format_duration_ms(tr.phases.agent_active_ms)} | "
                f"{format_duration_ms(tr.phases.llm_total_ms)} | "
                f"{format_duration_ms(tr.phases.tool_total_ms)} | "
                f"{format_duration_ms(tr.phases.subagent_wait_ms)} | "
                f"{format_duration_ms(tr.ttft_ms)} | {tr.llm_steps} | {tr.tool_calls} | {flags} |"
            )

    if report.child_subagents:
        lines.extend(
            [
                "",
                f"## Child Subagents ({len(report.child_subagents)}, total {format_duration_ms(report.child_subagent_total_ms)})",
                "",
                "| Subagent | Kind | Provider | Turns | Agent Active | LLM | Tools | Errors |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for c in report.child_subagents[:10]:
            lines.append(
                f"| {c.label[:40]} | {c.kind} | {c.provider} | {c.turns} | "
                f"{format_duration_ms(c.agent_active_ms)} | {format_duration_ms(c.llm_total_ms)} | "
                f"{format_duration_ms(c.tool_total_ms)} | {c.error_count} |"
            )

    if report.data_quality.provider_notes or report.data_quality.known_gaps:
        lines.extend(["", "## Data Quality & Observability Notes", ""])
        for note in report.data_quality.provider_notes:
            lines.append(f"- {note}")
        if report.data_quality.non_monotonic_timestamps_clamped:
            lines.append(
                f"- Clamped {report.data_quality.non_monotonic_timestamps_clamped} non-monotonic event timestamp(s)."
            )
        if report.data_quality.unmatched_tool_completions:
            lines.append(
                f"- Skipped {report.data_quality.unmatched_tool_completions} unmatched tool completion event(s)."
            )
    return "\n".join(lines) + "\n"


def render_overview_markdown(report: _st.TimingOverviewReport) -> str:
    """Render a concise human-readable Markdown summary for a multi-session overview."""
    lines: List[str] = [
        f"# Claude Hub Agent Timing & System Bottleneck Overview ({report.time_range})",
        "",
        f"- **Window**: `{report.start_date or 'all'}` .. `{report.end_date or 'now'}` ({report.timezone}) | "
        f"include_automated=`{report.include_automated}`",
        f"- **Scope**: {report.sessions_analyzed} session(s) analyzed "
        f"(of {report.sessions_total_matched} matched), {report.turns_total} turn(s) "
        f"({report.completed_turns} completed, {report.cancelled_turns} cancelled, {report.failed_turns} failed)",
        f"- **Total Agent Active Time**: **{format_duration_ms(report.phases.agent_active_ms)}** "
        f"| Rework share: **{_fmt_pct(report.rework_rate)}** "
        f"({format_duration_ms(report.phases.rework_agent_ms)})",
        f"- **Latency Percentiles**: TTFT p50={format_duration_ms(report.ttft.p50_ms)} / "
        f"p90={format_duration_ms(report.ttft.p90_ms)} | "
        f"Turn p50={format_duration_ms(report.turn_duration.p50_ms)} / "
        f"p90={format_duration_ms(report.turn_duration.p90_ms)} | "
        f"Step Wait p50={format_duration_ms(report.llm_step_wait.p50_ms)} / "
        f"p90={format_duration_ms(report.llm_step_wait.p90_ms)}",
        f"- **Execution**: {report.total_llm_steps} LLM steps, {report.total_tool_calls} tool calls "
        f"({report.total_tool_failed_calls} failed), {report.avg_tools_per_llm_step:.2f} tools/step, "
        f"{report.total_condense_count} compactions, {report.total_reconnect_attempts} reconnects, "
        f"{report.total_error_count} errors",
    ]
    if report.cache_correlation.metered_turns > 0:
        cc = report.cache_correlation
        lines.append(
            f"- **Prompt Cache vs Step Wait**: hit rate {_fmt_pct(cc.overall_cache_hit_rate)} "
            f"({cc.metered_turns} metered turns); low-cache avg step wait={format_duration_ms(cc.low_cache_avg_step_wait_ms)} "
            f"vs high-cache={format_duration_ms(cc.high_cache_avg_step_wait_ms)}"
            + (f" ({cc.low_to_high_ratio}x)" if cc.low_to_high_ratio is not None else "")
        )

    lines.extend(["", "## Agent Active Time Breakdown (MECE)", ""])
    lines.extend(_phase_rows_markdown(report.phases, report.phase_shares))

    if report.bottlenecks:
        lines.extend(["", "## Top System & Agent Bottlenecks", ""])
        for b in report.bottlenecks:
            lines.append(
                f"- **[{b.severity.upper()}] {b.title}** (`{b.code}`, "
                f"impact={format_duration_ms(b.impact_ms)} / {_fmt_pct(b.impact_share)}): {b.summary}"
            )

    if report.recommendations:
        lines.extend(["", "## Verifiable Optimization Options (Human Confirmation Required)", ""])
        for rec in report.recommendations:
            lines.append(f"- **[{rec.priority.upper()}] {rec.title}** (`{rec.id}`)")
            lines.append(f"  - Action: {rec.suggested_action}")
            lines.append(f"  - Verify via: {rec.verification_metric}")

    if report.by_provider:
        lines.extend(
            [
                "",
                "## By Provider",
                "",
                "| Provider | Sessions | Turns | Active Time | LLM % | Tool % | Rework % | TTFT p50 | Errors |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for p in report.by_provider:
            act = p.phases.agent_active_ms
            llm_s = p.phases.llm_total_ms / act if act > 0 else 0.0
            tool_s = p.phases.tool_total_ms / act if act > 0 else 0.0
            lines.append(
                f"| `{p.provider}` | {p.sessions} | {p.turns} | {format_duration_ms(act)} | "
                f"{_fmt_pct(llm_s)} | {_fmt_pct(tool_s)} | {_fmt_pct(p.rework_rate)} | "
                f"{format_duration_ms(p.ttft.p50_ms)} | {p.error_count} |"
            )

    if report.top_tools:
        lines.extend(
            [
                "",
                "## Top Tools by Cumulative Wall Time",
                "",
                "| Tool | Category | Calls | Failed | Total | p50 | p90 | Max |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for t in report.top_tools[:10]:
            lines.append(
                f"| `{t.name}` | {t.category} | {t.calls} | {t.failed_calls} | "
                f"{format_duration_ms(t.total_ms)} | {format_duration_ms(t.p50_ms)} | "
                f"{format_duration_ms(t.p90_ms)} | {format_duration_ms(t.max_ms)} |"
            )

    if report.top_sessions:
        lines.extend(
            [
                "",
                "## Top Sessions by Agent Active Time",
                "",
                "| Session / Tab | Provider | Turns | Active Time | LLM % | Tool % | Rework % | Top Bottleneck |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for s in report.top_sessions[:12]:
            label = f"{s.title[:36]} (`{(s.tab_id or s.session_id)[:8]}`)"
            lines.append(
                f"| {label} | {s.provider} | {s.turns} | {format_duration_ms(s.agent_active_ms)} | "
                f"{_fmt_pct(s.llm_share)} | {_fmt_pct(s.tool_share)} | {_fmt_pct(s.rework_share)} | "
                f"{s.top_bottleneck or '-'} |"
            )

    return "\n".join(lines) + "\n"


def render_task_markdown(report: _st.TaskTimingReport) -> str:
    """Render a concise Markdown report for one Workspace Task."""
    lines = [
        f"# Workspace Task Timing Report: {report.title}",
        "",
        f"- **Task ID**: `{report.task_id}` (workspace: `{report.workspace_name}`, status: `{report.status}`)",
        f"- **Control / Mode**: `{report.execution_control}` / `{report.task_mode}` | review cycles: {report.review_cycle}",
        f"- **Lifecycle Wall**: {format_duration_ms(report.wall_lifecycle_ms)} | "
        f"Queue wait: {format_duration_ms(report.queue_wait_ms)} | "
        f"Review wait: {format_duration_ms(report.review_wait_ms)} | "
        f"External acceptance pause: {format_duration_ms(report.human_acceptance_wait_ms)}",
        f"- **Agent Active Time**: **{format_duration_ms(report.combined_phases.agent_active_ms)}** "
        f"(worker: {format_duration_ms(report.worker_phases.agent_active_ms)} across {report.worker_turns} turns; "
        f"reviewer: {format_duration_ms(report.reviewer_phases.agent_active_ms)} across {report.reviewer_turns} turns)",
    ]
    if report.coverage_note:
        lines.append(f"- **Coverage Note**: {report.coverage_note}")
    lines.extend(["", "## Combined Agent Breakdown (MECE)", ""])
    lines.extend(
        _phase_rows_markdown(report.combined_phases, compute_phase_shares(report.combined_phases))
    )
    if report.bottlenecks:
        lines.extend(["", "## Detected Bottlenecks", ""])
        for b in report.bottlenecks:
            lines.append(f"- **[{b.severity.upper()}] {b.title}**: {b.summary}")
    return "\n".join(lines) + "\n"


def _stacked_bar_html(phases: _st.PhaseBreakdownMs) -> str:
    total = phases.agent_active_ms
    if total <= 0:
        return '<div class="bar-empty">No active Agent time recorded</div>'
    segs: List[str] = []
    for key in _PHASE_KEYS:
        ms = int(getattr(phases, key))
        if ms <= 0:
            continue
        pct = (ms / total) * 100.0
        label, color = _PHASE_LABELS[key]
        title = html.escape(f"{label}: {format_duration_ms(ms)} ({pct:.1f}%)")
        segs.append(
            f'<div class="bar-seg" style="width:{pct:.3f}%;background:{color}" title="{title}"></div>'
        )
    legend_items = []
    for key in _PHASE_KEYS:
        ms = int(getattr(phases, key))
        if ms <= 0:
            continue
        pct = (ms / total) * 100.0
        label, color = _PHASE_LABELS[key]
        legend_items.append(
            f'<span class="leg-item"><i style="background:{color}"></i>'
            f"{html.escape(label)}: <b>{html.escape(format_duration_ms(ms))}</b> ({pct:.1f}%)</span>"
        )
    return (
        '<div class="stacked-bar">'
        + "".join(segs)
        + '</div><div class="legend">'
        + "".join(legend_items)
        + "</div>"
    )


def _html_shell(title: str, subtitle: str, body_html: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html.escape(title)}</title>
<style>
:root {{
  --bg: #0f172a; --card: #1e293b; --muted: #94a3b8; --text: #f1f5f9;
  --border: #334155; --accent: #38bdf8; --high: #ef4444; --med: #f59e0b; --low: #22c55e;
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.5; padding: 24px; }}
.wrap {{ max-width: 1180px; margin: 0 auto; }}
h1 {{ margin: 0 0 4px; font-size: 22px; }}
.sub {{ color: var(--muted); font-size: 13px; margin-bottom: 20px; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 18px; }}
.card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; margin-bottom: 16px; }}
.kpi-label {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }}
.kpi-val {{ font-size: 22px; font-weight: 700; margin-top: 4px; }}
.kpi-sub {{ color: var(--muted); font-size: 12px; margin-top: 2px; }}
.stacked-bar {{ display: flex; height: 22px; border-radius: 6px; overflow: hidden; background: #0b1220; margin: 8px 0 10px; }}
.bar-seg {{ height: 100%; min-width: 2px; }}
.legend {{ display: flex; flex-wrap: wrap; gap: 10px 16px; font-size: 12px; color: var(--muted); }}
.leg-item i {{ display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 5px; vertical-align: -1px; }}
.leg-item b {{ color: var(--text); }}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
th, td {{ padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; }}
th {{ color: var(--muted); font-weight: 600; font-size: 12px; }}
td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
.badge {{ display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 700; text-transform: uppercase; }}
.sev-high {{ background: rgba(239,68,68,.18); color: #fca5a5; }}
.sev-medium {{ background: rgba(245,158,11,.18); color: #fcd34d; }}
.sev-low {{ background: rgba(34,197,94,.18); color: #86efac; }}
.wf-bar {{ display: flex; height: 12px; width: 220px; background: #0b1220; border-radius: 4px; overflow: hidden; }}
h2 {{ margin: 0 0 10px; font-size: 16px; }}
code {{ background: #0b1220; padding: 1px 5px; border-radius: 4px; font-size: 12px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{html.escape(title)}</h1>
  <div class="sub">{html.escape(subtitle)}</div>
  {body_html}
</div>
</body>
</html>
"""


def _bottlenecks_and_recs_html(
    bottlenecks: Sequence[_st.TimingBottleneck],
    recommendations: Sequence[_st.OptimizationSuggestion],
) -> str:
    b_rows = "".join(
        f'<tr><td><span class="badge sev-{b.severity}">{b.severity}</span></td>'
        f"<td><b>{html.escape(b.title)}</b><div class='kpi-sub'>{html.escape(b.summary)}</div></td>"
        f'<td class="num">{html.escape(format_duration_ms(b.impact_ms))}</td>'
        f'<td class="num">{_fmt_pct(b.impact_share)}</td></tr>'
        for b in bottlenecks
    )
    r_rows = "".join(
        f'<tr><td><span class="badge sev-{r.priority}">{r.priority}</span></td>'
        f"<td><b>{html.escape(r.title)}</b><div class='kpi-sub'>{html.escape(r.suggested_action)}</div></td>"
        f"<td>{html.escape(r.verification_metric)}</td></tr>"
        for r in recommendations
    )
    parts = []
    if b_rows:
        parts.append(
            '<div class="card"><h2>System &amp; Agent Bottlenecks</h2>'
            "<table><thead><tr><th>Severity</th><th>Bottleneck</th><th class='num'>Impact</th><th class='num'>Share</th></tr></thead>"
            f"<tbody>{b_rows}</tbody></table></div>"
        )
    if r_rows:
        parts.append(
            '<div class="card"><h2>Verifiable Optimization Options (Human Confirmation Required)</h2>'
            "<table><thead><tr><th>Priority</th><th>Option</th><th>Verification Metric</th></tr></thead>"
            f"<tbody>{r_rows}</tbody></table></div>"
        )
    return "".join(parts)


def render_session_html(report: _st.SessionTimingReport) -> str:
    """Render a self-contained offline HTML timing dashboard for one session."""
    kpis = f"""
    <div class="grid">
      <div class="card"><div class="kpi-label">Agent Active Time</div><div class="kpi-val">{html.escape(format_duration_ms(report.phases.agent_active_ms))}</div><div class="kpi-sub">Wall {html.escape(format_duration_ms(report.phases.turn_wall_ms))} (approval pause {html.escape(format_duration_ms(report.phases.human_approval_wait_ms))})</div></div>
      <div class="card"><div class="kpi-label">Turns</div><div class="kpi-val">{report.turns_total}</div><div class="kpi-sub">{report.completed_turns} ok / {report.cancelled_turns} cancel / {report.failed_turns} fail</div></div>
      <div class="card"><div class="kpi-label">TTFT p50 / p90</div><div class="kpi-val">{html.escape(format_duration_ms(report.ttft.p50_ms))}</div><div class="kpi-sub">p90 {html.escape(format_duration_ms(report.ttft.p90_ms))} | step wait p50 {html.escape(format_duration_ms(report.llm_step_wait.p50_ms))}</div></div>
      <div class="card"><div class="kpi-label">Tools / LLM Step</div><div class="kpi-val">{report.avg_tools_per_llm_step:.2f}</div><div class="kpi-sub">{report.total_tool_calls} calls ({report.total_tool_failed_calls} fail), {report.tool_parallelism:.2f}x parallel</div></div>
      <div class="card"><div class="kpi-label">Rework Share</div><div class="kpi-val">{_fmt_pct(report.rework_rate)}</div><div class="kpi-sub">{html.escape(format_duration_ms(report.phases.rework_agent_ms))} across {report.rework_turns} turn(s)</div></div>
    </div>
    <div class="card"><h2>Agent Active Time Breakdown (MECE 100%)</h2>{_stacked_bar_html(report.phases)}</div>
    """
    max_turn = max((t.phases.agent_active_ms for t in report.turns), default=1) or 1
    turn_rows = []
    for t in report.turns[:80]:
        act = t.phases.agent_active_ms
        scale = act / max_turn if max_turn > 0 else 0.0
        segs = []
        if act > 0:
            for key in _PHASE_KEYS:
                ms = int(getattr(t.phases, key))
                if ms > 0:
                    w = (ms / act) * scale * 100.0
                    segs.append(
                        f'<div style="width:{w:.2f}%;background:{_PHASE_LABELS[key][1]}"></div>'
                    )
        flags = ", ".join(t.rework_reasons) if t.rework_reasons else "-"
        turn_rows.append(
            f"<tr><td><code>{html.escape(t.turn_id[:16])}</code></td>"
            f"<td>{html.escape(t.origin)}</td><td>{html.escape(t.status)}</td>"
            f'<td class="num">{html.escape(format_duration_ms(act))}</td>'
            f'<td><div class="wf-bar">{"".join(segs)}</div></td>'
            f'<td class="num">{html.escape(format_duration_ms(t.ttft_ms))}</td>'
            f'<td class="num">{t.llm_steps}</td><td class="num">{t.tool_calls}</td>'
            f"<td>{html.escape(flags)}</td></tr>"
        )
    turns_card = (
        '<div class="card"><h2>Turn Waterfall</h2>'
        "<table><thead><tr><th>Turn</th><th>Origin</th><th>Status</th><th class='num'>Active</th>"
        "<th>Phase Split</th><th class='num'>TTFT</th><th class='num'>Steps</th><th class='num'>Tools</th><th>Flags</th></tr></thead>"
        f"<tbody>{''.join(turn_rows)}</tbody></table></div>"
    )
    tool_rows = "".join(
        f"<tr><td><code>{html.escape(t.name)}</code></td><td>{t.category}</td>"
        f'<td class="num">{t.calls}</td><td class="num">{t.failed_calls}</td>'
        f'<td class="num">{html.escape(format_duration_ms(t.total_ms))}</td>'
        f'<td class="num">{html.escape(format_duration_ms(t.p50_ms))}</td>'
        f'<td class="num">{html.escape(format_duration_ms(t.p90_ms))}</td></tr>'
        for t in report.top_tools[:15]
    )
    tools_card = (
        '<div class="card"><h2>Top Tools</h2>'
        "<table><thead><tr><th>Tool</th><th>Category</th><th class='num'>Calls</th><th class='num'>Fail</th>"
        "<th class='num'>Total</th><th class='num'>p50</th><th class='num'>p90</th></tr></thead>"
        f"<tbody>{tool_rows}</tbody></table></div>"
        if tool_rows
        else ""
    )
    body = (
        kpis
        + _bottlenecks_and_recs_html(report.bottlenecks, report.recommendations)
        + tools_card
        + turns_card
    )
    return _html_shell(
        f"Session Timing: {report.title}",
        f"{report.session_id} | provider={report.provider} | models={', '.join(report.models) or '-'} | generated={report.generated_at}",
        body,
    )


def render_overview_html(report: _st.TimingOverviewReport) -> str:
    """Render a self-contained offline HTML timing overview dashboard."""
    kpis = f"""
    <div class="grid">
      <div class="card"><div class="kpi-label">Agent Active Time</div><div class="kpi-val">{html.escape(format_duration_ms(report.phases.agent_active_ms))}</div><div class="kpi-sub">{report.sessions_analyzed} sessions, {report.turns_total} turns</div></div>
      <div class="card"><div class="kpi-label">TTFT p50 / p90</div><div class="kpi-val">{html.escape(format_duration_ms(report.ttft.p50_ms))}</div><div class="kpi-sub">p90 {html.escape(format_duration_ms(report.ttft.p90_ms))} | step wait p50 {html.escape(format_duration_ms(report.llm_step_wait.p50_ms))}</div></div>
      <div class="card"><div class="kpi-label">Tools / LLM Step</div><div class="kpi-val">{report.avg_tools_per_llm_step:.2f}</div><div class="kpi-sub">{report.total_tool_calls} calls ({report.total_tool_failed_calls} fail), {report.tool_parallelism:.2f}x parallel</div></div>
      <div class="card"><div class="kpi-label">Rework Share</div><div class="kpi-val">{_fmt_pct(report.rework_rate)}</div><div class="kpi-sub">{html.escape(format_duration_ms(report.phases.rework_agent_ms))} | {report.total_error_count} errors</div></div>
      <div class="card"><div class="kpi-label">Prompt Cache Hit</div><div class="kpi-val">{_fmt_pct(report.cache_correlation.overall_cache_hit_rate)}</div><div class="kpi-sub">{report.cache_correlation.metered_turns} metered turns</div></div>
    </div>
    <div class="card"><h2>Agent Active Time Breakdown (MECE 100%)</h2>{_stacked_bar_html(report.phases)}</div>
    """
    prov_rows = "".join(
        f"<tr><td><code>{html.escape(p.provider)}</code></td><td class='num'>{p.sessions}</td>"
        f"<td class='num'>{p.turns}</td><td class='num'>{html.escape(format_duration_ms(p.phases.agent_active_ms))}</td>"
        f"<td class='num'>{_fmt_pct(p.phases.llm_total_ms / p.phases.agent_active_ms if p.phases.agent_active_ms else 0.0)}</td>"
        f"<td class='num'>{_fmt_pct(p.phases.tool_total_ms / p.phases.agent_active_ms if p.phases.agent_active_ms else 0.0)}</td>"
        f"<td class='num'>{_fmt_pct(p.rework_rate)}</td><td class='num'>{html.escape(format_duration_ms(p.ttft.p50_ms))}</td>"
        f"<td class='num'>{p.error_count}</td></tr>"
        for p in report.by_provider
    )
    prov_card = (
        '<div class="card"><h2>By Provider</h2>'
        "<table><thead><tr><th>Provider</th><th class='num'>Sessions</th><th class='num'>Turns</th>"
        "<th class='num'>Active</th><th class='num'>LLM %</th><th class='num'>Tool %</th>"
        "<th class='num'>Rework %</th><th class='num'>TTFT p50</th><th class='num'>Errors</th></tr></thead>"
        f"<tbody>{prov_rows}</tbody></table></div>"
        if prov_rows
        else ""
    )
    sess_rows = "".join(
        f"<tr><td>{html.escape(s.title[:48])} <code>{html.escape((s.tab_id or s.session_id)[:8])}</code></td>"
        f"<td>{html.escape(s.provider)}</td><td class='num'>{s.turns}</td>"
        f"<td class='num'>{html.escape(format_duration_ms(s.agent_active_ms))}</td>"
        f"<td class='num'>{_fmt_pct(s.llm_share)}</td><td class='num'>{_fmt_pct(s.tool_share)}</td>"
        f"<td class='num'>{_fmt_pct(s.rework_share)}</td><td>{html.escape(s.top_bottleneck or '-')}</td></tr>"
        for s in report.top_sessions[:25]
    )
    sess_card = (
        '<div class="card"><h2>Top Sessions</h2>'
        "<table><thead><tr><th>Session</th><th>Provider</th><th class='num'>Turns</th>"
        "<th class='num'>Active</th><th class='num'>LLM %</th><th class='num'>Tool %</th>"
        "<th class='num'>Rework %</th><th>Top Bottleneck</th></tr></thead>"
        f"<tbody>{sess_rows}</tbody></table></div>"
        if sess_rows
        else ""
    )
    body = (
        kpis
        + _bottlenecks_and_recs_html(report.bottlenecks, report.recommendations)
        + prov_card
        + sess_card
    )
    return _html_shell(
        f"Claude Hub Agent Timing Overview ({report.time_range})",
        f"{report.start_date or 'all'} .. {report.end_date or 'now'} ({report.timezone}) | include_automated={report.include_automated} | generated={report.generated_at}",
        body,
    )
