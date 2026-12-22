"""Efficiency snapshot models, 4-state main-chat banner, and event hydration.

Kept separate from ``efficiency_tracker.py`` to maintain clean module sizes and
an acyclic import graph: ``model_context_profiles`` -> ``efficiency_hydration``
-> ``efficiency_tracker``.
"""

from __future__ import annotations

import statistics
import time
from collections import deque
from dataclasses import dataclass
from typing import (
    Any,
    Deque,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from ..models.agent_stream import (
    AgentStreamEvent,
    AgentStreamEventType,
    normalize_provider_usage,
)
from .model_context_profiles import (
    DEFAULT_CACHE_TTL_SECONDS,
    ModelContextProfile,
    resolve_model_context_profile,
)

EfficiencyState = Literal[
    "healthy",
    "exact_repeat",
    "ping_pong",
    "error_loop",
    "read_stall",
    "polling_blocked",
]
NudgeCategory = Literal[
    "serial_readonly_chain",
    "redundant_file_read",
    "large_tool_output",
]
BannerReason = Literal[
    "idle_cache_cold",
    "compaction_drift",
    "price_cliff_crossed",
    "context_heavy_slow",
]

# Main-window 32px banner trigger thresholds (conservative defaults).
BANNER_HEAVY_CONTEXT_TOKENS = 140_000
BANNER_IDLE_SECONDS = 20 * 60.0
BANNER_IDLE_CONTEXT_TOKENS = 100_000
BANNER_COMPACTION_COUNT_THRESHOLD = 2
BANNER_SLOW_STEP_ABS_MS = 15_000.0
BANNER_SLOW_STEP_MIN_MS = 10_000.0
BANNER_SLOW_STEP_RATIO = 2.0
BANNER_LOW_CACHE_HIT_RATIO = 0.60
BANNER_HEALTHY_CACHE_HIT_RATIO = 0.85

# Compaction drop detection when a provider does not emit an explicit status event.
COMPACTION_DROP_RATIO = 0.30
COMPACTION_DROP_MIN_TOKENS = 25_000
# Effective drop required to confirm an optimistic MASO `context_condensed` event.
EXPLICIT_COMPACTION_CONFIRM_RATIO = 0.15
EXPLICIT_COMPACTION_CONFIRM_MIN_TOKENS = 15_000
COMPACTION_DEDUPE_SECONDS = 20.0

_WAIT_STATUS_KINDS = frozenset({"queued", "retrying", "queue/status", "provider/reconnecting"})
_AUTHORITATIVE_COMPACTION_STATUSES = frozenset(
    {"context_compacted", "compact_boundary", "compacted"}
)


def compute_median_ms(values: Sequence[float]) -> Optional[float]:
    """Return the median of positive latency samples, or ``None`` when empty."""
    if not values:
        return None
    return float(statistics.median(values))


def _is_step_slow_for_banner(
    median_ms: Optional[float],
    baseline_ms: Optional[float],
    *,
    sample_count: Optional[int],
    consecutive_slow_turns: int,
) -> bool:
    if median_ms is None:
        return False
    if median_ms >= BANNER_SLOW_STEP_ABS_MS:
        return True
    if (
        baseline_ms is not None
        and baseline_ms > 0
        and median_ms >= BANNER_SLOW_STEP_MIN_MS
        and median_ms >= baseline_ms * BANNER_SLOW_STEP_RATIO
    ):
        # Require >=3 step samples in the median window OR 2 consecutive slow
        # turns for low-tool sessions so a single 1-step outlier never alarms.
        if sample_count is None or sample_count >= 3 or consecutive_slow_turns >= 2:
            return True
    return False


@dataclass(frozen=True)
class EfficiencyNudge:
    """One in-flight efficiency coaching hint emitted at most once per category per turn."""

    category: NudgeCategory
    message: str


@dataclass(frozen=True)
class MainChatBannerState:
    """UI presentation contract for the 32px main-chat efficiency strip."""

    should_show: bool = False
    reason: Optional[BannerReason] = None
    reasons: Tuple[BannerReason, ...] = ()
    severity: Literal["none", "warning", "high"] = "none"
    headline: str = ""
    detail: str = ""
    cta_label: str = "一键带摘要开新窗"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "should_show": self.should_show,
            "reason": self.reason,
            "reasons": list(self.reasons),
            "severity": self.severity,
            "headline": self.headline,
            "detail": self.detail,
            "cta_label": self.cta_label,
        }


@dataclass(frozen=True)
class EfficiencySnapshot:
    """Immutable O(1) snapshot of a session's live efficiency state."""

    efficiency_state: EfficiencyState = "healthy"
    advisory_reason: Optional[str] = None
    last_call_input_tokens: Optional[int] = None
    first_call_input_tokens: Optional[int] = None
    peak_call_input_tokens: Optional[int] = None
    last_call_cache_hit_ratio: Optional[float] = None
    compaction_count: int = 0
    novel_progress_count: int = 0
    tool_calls_total: int = 0
    unique_call_ratio: float = 1.0
    err_streak: int = 0
    read_stall_streak: int = 0
    poll_blocked_seconds: float = 0.0
    poll_time_ratio: float = 0.0
    avg_recent_step_llm_ms: Optional[float] = None
    baseline_step_llm_ms: Optional[float] = None
    idle_seconds: float = 0.0
    turn_in_flight: bool = False
    recent_steps_brief: Tuple[str, ...] = ()
    last_activity_wall_at: Optional[float] = None
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS
    metering_unavailable: bool = False
    step_latency_sample_count: Optional[int] = None
    consecutive_slow_turns: int = 0
    model: Optional[str] = None
    context_window: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "efficiency_state": self.efficiency_state,
            "advisory_reason": self.advisory_reason,
            "last_call_input_tokens": self.last_call_input_tokens,
            "first_call_input_tokens": self.first_call_input_tokens,
            "peak_call_input_tokens": self.peak_call_input_tokens,
            "last_call_cache_hit_ratio": self.last_call_cache_hit_ratio,
            "compaction_count": self.compaction_count,
            "novel_progress_count": self.novel_progress_count,
            "tool_calls_total": self.tool_calls_total,
            "unique_call_ratio": round(self.unique_call_ratio, 3),
            "err_streak": self.err_streak,
            "read_stall_streak": self.read_stall_streak,
            "poll_blocked_seconds": round(self.poll_blocked_seconds, 1),
            "poll_time_ratio": round(self.poll_time_ratio, 3),
            "avg_recent_step_llm_ms": (
                round(self.avg_recent_step_llm_ms, 1)
                if self.avg_recent_step_llm_ms is not None
                else None
            ),
            "baseline_step_llm_ms": (
                round(self.baseline_step_llm_ms, 1)
                if self.baseline_step_llm_ms is not None
                else None
            ),
            "idle_seconds": round(self.idle_seconds, 1),
            "turn_in_flight": self.turn_in_flight,
            "recent_steps_brief": list(self.recent_steps_brief),
            "last_activity_wall_at": (
                round(self.last_activity_wall_at, 3)
                if self.last_activity_wall_at is not None
                else None
            ),
            "cache_ttl_seconds": round(self.cache_ttl_seconds, 1),
            "metering_unavailable": self.metering_unavailable,
            "model": self.model,
            "context_window": self.context_window,
        }


def evaluate_main_chat_banner(
    snap: EfficiencySnapshot,
    *,
    profile: Optional[ModelContextProfile] = None,
) -> MainChatBannerState:
    """Evaluate the 4-state model- and cache-aware main-window banner contract.

    Returns ``should_show=False`` during normal healthy sessions so the UI
    stays completely uncluttered. Accepts ``profile=None`` for backwards
    compatibility, falling back to conservative defaults.
    """
    resolved = profile or resolve_model_context_profile(
        model=snap.model,
        detected_context_window=snap.context_window,
        detected_cache_ttl_seconds=snap.cache_ttl_seconds,
    )
    reasons: List[BannerReason] = []
    tokens = snap.last_call_input_tokens or 0
    tokens_k = max(1, round(tokens / 1000))
    effective_cap = resolved.effective_cap_tokens
    cache_ratio = snap.last_call_cache_hit_ratio

    # 1. Idle >= model cache TTL AND context >= min(100K, 50% effective cap).
    idle_token_floor = min(BANNER_IDLE_CONTEXT_TOKENS, int(0.5 * effective_cap))
    if (
        not snap.turn_in_flight
        and snap.idle_seconds >= resolved.cache_ttl_seconds
        and tokens >= idle_token_floor
    ):
        reasons.append("idle_cache_cold")

    # 2. Effective automatic compaction count >= 2.
    if snap.compaction_count >= BANNER_COMPACTION_COUNT_THRESHOLD:
        reasons.append("compaction_drift")

    # 3. Truly heavy AND slow (or poor cache hit <60%).
    heavy_token_floor = max(BANNER_HEAVY_CONTEXT_TOKENS, int(0.65 * effective_cap))
    step_slow = _is_step_slow_for_banner(
        snap.avg_recent_step_llm_ms,
        snap.baseline_step_llm_ms,
        sample_count=snap.step_latency_sample_count,
        consecutive_slow_turns=snap.consecutive_slow_turns,
    )
    cache_poor = cache_ratio is not None and cache_ratio < BANNER_LOW_CACHE_HIT_RATIO
    if tokens >= heavy_token_floor and (step_slow or cache_poor):
        reasons.append("context_heavy_slow")

    # 4. Crossed model pricing tier cliff (e.g. Gemini 200K / Codex 272K)
    #    with healthy prompt cache hit (>=85% or unknown).
    cliff = resolved.price_cliff_tokens
    if (
        cliff is not None
        and cliff > 0
        and tokens > cliff
        and (cache_ratio is None or cache_ratio >= BANNER_HEALTHY_CACHE_HIT_RATIO)
    ):
        reasons.append("price_cliff_crossed")

    if not reasons:
        return MainChatBannerState(should_show=False)

    primary = reasons[0]
    severity: Literal["none", "warning", "high"]
    if primary == "idle_cache_cold":
        severity = "high"
    elif primary == "compaction_drift":
        severity = "high" if snap.compaction_count >= 3 else "warning"
    elif primary == "price_cliff_crossed":
        severity = "warning"
    else:
        high_heavy_floor = max(180_000, int(0.85 * effective_cap))
        is_very_slow = (
            snap.avg_recent_step_llm_ms is not None and snap.avg_recent_step_llm_ms >= 25_000.0
        )
        severity = (
            "high" if (tokens >= high_heavy_floor or is_very_slow or cache_poor) else "warning"
        )

    if primary == "idle_cache_cold":
        idle_mins = max(1, int(snap.idle_seconds // 60))
        headline = f"会话已空闲 {idle_mins} 分钟，继续发送将全价重算约 {tokens_k}K 上下文"
        detail = "前缀缓存大概率已过期，此时开新窗接力无缓存损失且更省费"
        cta = "开新窗接力"
    elif primary == "compaction_drift":
        headline = f"本会话已有效压缩 {snap.compaction_count} 次，早期细节可能衰减"
        detail = (
            f"当前单次上下文约 {tokens_k}K，建议带会话深链开新窗口以保持精准度"
            if tokens > 0
            else "建议带会话深链开新窗口以保持精准度"
        )
        cta = "开新窗接力"
    elif primary == "price_cliff_crossed":
        cliff_k = max(1, round((cliff or 200_000) / 1000))
        if cache_ratio is not None:
            cache_pct = min(100, max(0, round(cache_ratio * 100)))
            headline = (
                f"单次上下文 {tokens_k}K 已跨过 {cliff_k}K 阶梯计价线"
                f"（缓存命中 {cache_pct}% · 首响正常）"
            )
        else:
            headline = f"单次上下文 {tokens_k}K 已跨过 {cliff_k}K 阶梯计价线（首响正常）"
        detail = "当前缓存命中健康，若后续轮次较多建议适时开新窗接力以降低阶梯计费"
        cta = "开新窗接力"
    else:
        if step_slow and snap.avg_recent_step_llm_ms is not None:
            med_sec = max(1, round(snap.avg_recent_step_llm_ms / 1000.0))
            headline = f"单次上下文已达 {tokens_k}K，近期中位首响 {med_sec}s"
            detail = "上下文偏重且响应变慢，可一键带会话深链在新窗口无缝接力"
        else:
            cache_pct = min(100, max(0, round((cache_ratio or 0.0) * 100)))
            headline = f"单次上下文已达 {tokens_k}K，缓存命中率偏低（{cache_pct}%）"
            detail = "大上下文下前缀缓存命中偏低，可一键带会话深链在新窗口无缝接力"
        cta = "开新窗接力"

    return MainChatBannerState(
        should_show=True,
        reason=primary,
        reasons=tuple(reasons),
        severity=severity,
        headline=headline,
        detail=detail,
        cta_label=cta,
    )


def hydrate_snapshot_from_events(
    events: Iterable[AgentStreamEvent],
    *,
    now_wall: Optional[float] = None,
    tool_starts_by_turn: Optional[Mapping[str, int]] = None,
    agent_type: Optional[str] = None,
) -> EfficiencySnapshot:
    """Reconstruct a lightweight session efficiency snapshot from persisted events.

    Consumes indexed efficiency projections (``store.read_efficiency_projection``)
    so ``GET /api/tabs/{tab_id}/efficiency`` and tailer prewarming accurately
    restore single-call watermarks, effective compaction counts, median step
    TTFT, and idle cold-cache state without cold-starting the provider runtime.
    """
    wall = time.time() if now_wall is None else now_wall
    effective_agent = (agent_type or "").strip().lower()
    compactions = 0
    last_tokens: Optional[int] = None
    last_cache_ratio: Optional[float] = None
    last_completed_wall: Optional[float] = None
    last_event_wall: Optional[float] = None
    last_model: Optional[str] = None
    detected_cache_ttl: Optional[float] = None
    detected_context_window: Optional[int] = None
    persisted_recent_ttft_ms: Optional[float] = None
    persisted_baseline_ttft_ms: Optional[float] = None

    turn_started_ts: Optional[float] = None
    turn_interrupted_by_wait = False
    recent_step_ms: Deque[float] = deque(maxlen=6)
    baseline_samples: List[float] = []
    turn_step_ms: List[float] = []
    consecutive_slow_turns = 0
    turn_in_flight = False
    open_tool_ids: Set[str] = set()
    open_tools_unnamed = 0
    turn_llm_steps = 1
    turn_tools_seen = 0
    last_tool_done_ts: Optional[float] = None
    last_step_key: Optional[str] = None
    saw_explicit_compaction_since_usage = False
    pending_maso_condense_baseline: Optional[int] = None
    pending_maso_condense_turns_left = 0

    def _record_hydrated_step(ts: float, step_key: Optional[str]) -> None:
        nonlocal last_tool_done_ts, last_step_key
        if last_tool_done_ts is None:
            return
        if step_key and step_key == last_step_key:
            last_tool_done_ts = None
            return
        delta_ms = max(0.0, (ts - last_tool_done_ts) * 1000.0)
        last_tool_done_ts = None
        if step_key:
            last_step_key = step_key
        if 0.0 < delta_ms < 600_000.0:
            recent_step_ms.append(delta_ms)
            turn_step_ms.append(delta_ms)
            if len(baseline_samples) < 4:
                baseline_samples.append(delta_ms)

    for event in events:
        payload = event.payload if isinstance(event.payload, Mapping) else {}
        if payload.get("subagent_thread"):
            continue
        if not effective_agent and event.agent_type is not None:
            effective_agent = event.agent_type.value.lower()
        ts = event.created_at.timestamp() if event.created_at is not None else wall
        last_event_wall = ts

        if event.type == AgentStreamEventType.TURN_STARTED:
            turn_in_flight = True
            turn_started_ts = ts
            turn_interrupted_by_wait = False
            last_tool_done_ts = ts
            open_tool_ids.clear()
            open_tools_unnamed = 0
            turn_llm_steps = 1
            turn_tools_seen = 0
            last_step_key = None
            turn_step_ms = []
        elif event.type == AgentStreamEventType.STATUS:
            pstatus = str(payload.get("provider_status") or "").strip().lower()
            status_text = str(payload.get("text") or "").strip().lower()
            if pstatus == "context_condensed":
                if not payload.get("error") and "failed" not in status_text:
                    if pending_maso_condense_baseline is None and last_tokens is not None:
                        pending_maso_condense_baseline = last_tokens
                        pending_maso_condense_turns_left = 2
            elif pstatus in _AUTHORITATIVE_COMPACTION_STATUSES:
                if not payload.get("error") and "failed" not in status_text:
                    compactions += 1
                    saw_explicit_compaction_since_usage = True
            elif pstatus in _WAIT_STATUS_KINDS:
                last_tool_done_ts = None
                turn_interrupted_by_wait = True
        elif event.type == AgentStreamEventType.APPROVAL_REQUIRED:
            last_tool_done_ts = None
            turn_interrupted_by_wait = True
        elif event.type == AgentStreamEventType.APPROVAL_RESOLVED:
            cid = str(event.call_id or payload.get("tool_call_id") or "")
            if cid and cid in open_tool_ids:
                open_tool_ids.discard(cid)
            if not open_tool_ids and open_tools_unnamed == 0 and turn_in_flight:
                last_tool_done_ts = ts
        elif event.type in (
            AgentStreamEventType.THINKING_DELTA,
            AgentStreamEventType.TEXT_DELTA,
        ):
            _record_hydrated_step(ts, event.message_id)
        elif event.type == AgentStreamEventType.TOOL_CALL_STARTED:
            turn_tools_seen += 1
            cid = str(event.call_id or payload.get("tool_call_id") or "")
            raw_step_id = payload.get("step_id")
            step_key = event.message_id or (str(raw_step_id) if raw_step_id is not None else None)
            if not open_tool_ids and open_tools_unnamed == 0:
                turn_llm_steps += 1
                _record_hydrated_step(ts, step_key)
            if cid:
                open_tool_ids.add(cid)
            else:
                open_tools_unnamed += 1
        elif event.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
            cid = str(event.call_id or payload.get("tool_call_id") or "")
            if cid and cid in open_tool_ids:
                open_tool_ids.discard(cid)
            elif open_tools_unnamed > 0:
                open_tools_unnamed -= 1
            elif open_tool_ids:
                open_tool_ids.pop()
            if not open_tool_ids and open_tools_unnamed == 0:
                last_tool_done_ts = ts
        elif event.type == AgentStreamEventType.TURN_COMPLETED:
            turn_in_flight = False
            last_completed_wall = ts
            open_tool_ids.clear()
            open_tools_unnamed = 0
            last_tool_done_ts = None

            payload_model = payload.get("model")
            if isinstance(payload_model, str) and payload_model.strip():
                last_model = payload_model.strip()

            usage = payload.get("usage")
            usage_map: Optional[Mapping[str, Any]] = usage if isinstance(usage, Mapping) else None
            if usage_map is not None:
                u_model = usage_map.get("model")
                if isinstance(u_model, str) and u_model.strip():
                    last_model = u_model.strip()
                raw_recent = usage_map.get("recent_step_ttft_ms")
                if (
                    isinstance(raw_recent, (int, float))
                    and not isinstance(raw_recent, bool)
                    and raw_recent > 0
                ):
                    persisted_recent_ttft_ms = float(raw_recent)
                raw_base = usage_map.get("baseline_step_ttft_ms")
                if (
                    isinstance(raw_base, (int, float))
                    and not isinstance(raw_base, bool)
                    and raw_base > 0
                ):
                    persisted_baseline_ttft_ms = float(raw_base)
                raw_ttl = usage_map.get("detected_cache_ttl_seconds")
                if (
                    isinstance(raw_ttl, (int, float))
                    and not isinstance(raw_ttl, bool)
                    and raw_ttl > 0
                ):
                    detected_cache_ttl = float(raw_ttl)
                raw_win = usage_map.get("context_window")
                if isinstance(raw_win, int) and not isinstance(raw_win, bool) and raw_win > 0:
                    detected_context_window = raw_win

            indexed_tool_count = (
                tool_starts_by_turn.get(event.turn_id)
                if tool_starts_by_turn is not None and event.turn_id is not None
                else None
            )
            effective_tool_count = max(
                turn_tools_seen,
                indexed_tool_count if indexed_tool_count is not None else 0,
            )

            # Never freeze a multi-step turn's total wall-clock duration as a single
            # LLM step wait. Only fall back to turn duration for genuinely 0-tool turns.
            if (
                persisted_recent_ttft_ms is None
                and turn_started_ts is not None
                and not recent_step_ms
                and effective_tool_count == 0
                and not turn_interrupted_by_wait
            ):
                delta_ms = max(0.0, (ts - turn_started_ts) * 1000.0)
                if 0.0 < delta_ms < 600_000.0:
                    recent_step_ms.append(delta_ms)
                    turn_step_ms.append(delta_ms)
                    if len(baseline_samples) < 4:
                        baseline_samples.append(delta_ms)

            # Track consecutive slow turns for low-tool sessions.
            turn_med = compute_median_ms(turn_step_ms) if turn_step_ms else persisted_recent_ttft_ms
            base_ref = (
                persisted_baseline_ttft_ms
                if persisted_baseline_ttft_ms is not None
                else compute_median_ms(baseline_samples)
            )
            if turn_med is not None:
                turn_is_slow = turn_med >= BANNER_SLOW_STEP_ABS_MS or (
                    base_ref is not None
                    and base_ref > 0
                    and turn_med >= BANNER_SLOW_STEP_MIN_MS
                    and turn_med >= base_ref * BANNER_SLOW_STEP_RATIO
                )
                consecutive_slow_turns = (consecutive_slow_turns + 1) if turn_is_slow else 0

            if usage_map is not None:
                raw_last = usage_map.get("last_call_input_tokens")
                candidate_single: Optional[int] = None
                if isinstance(raw_last, int) and not isinstance(raw_last, bool) and raw_last > 0:
                    candidate_single = raw_last
                elif effective_agent != "cursor" and not (
                    "children" in usage_map and "main" not in usage_map
                ):
                    inp = usage_map.get("input") or usage_map.get("input_tokens")
                    if isinstance(inp, int) and not isinstance(inp, bool) and inp > 0:
                        estimated_steps = max(
                            turn_llm_steps,
                            (indexed_tool_count + 1) if indexed_tool_count is not None else 1,
                        )
                        candidate_single = inp // max(1, estimated_steps)

                raw_eff_comp = usage_map.get("effective_compaction_count")
                if (
                    isinstance(raw_eff_comp, int)
                    and not isinstance(raw_eff_comp, bool)
                    and raw_eff_comp >= 0
                ):
                    compactions = raw_eff_comp
                    pending_maso_condense_baseline = None
                    pending_maso_condense_turns_left = 0
                    saw_explicit_compaction_since_usage = False
                elif candidate_single is not None:
                    if pending_maso_condense_baseline is not None:
                        base = pending_maso_condense_baseline
                        drop = base - candidate_single
                        if (
                            base > 0
                            and drop >= EXPLICIT_COMPACTION_CONFIRM_MIN_TOKENS
                            and (drop / base) >= EXPLICIT_COMPACTION_CONFIRM_RATIO
                        ):
                            compactions += 1
                        pending_maso_condense_baseline = None
                        pending_maso_condense_turns_left = 0
                    elif last_tokens is not None and last_tokens >= COMPACTION_DROP_MIN_TOKENS:
                        drop = last_tokens - candidate_single
                        if (
                            drop >= COMPACTION_DROP_MIN_TOKENS
                            and (drop / last_tokens) >= COMPACTION_DROP_RATIO
                        ):
                            if saw_explicit_compaction_since_usage:
                                saw_explicit_compaction_since_usage = False
                            else:
                                compactions += 1
                        elif candidate_single > last_tokens:
                            saw_explicit_compaction_since_usage = False

                if candidate_single is not None:
                    last_tokens = candidate_single

                raw_ratio = usage_map.get("last_call_cache_hit_ratio")
                if (
                    isinstance(raw_ratio, (int, float))
                    and not isinstance(raw_ratio, bool)
                    and 0.0 <= float(raw_ratio) <= 1.0
                ):
                    last_cache_ratio = float(raw_ratio)
                else:
                    cached = usage_map.get("cached") or usage_map.get("cache_read_input_tokens")
                    total_in_raw = usage_map.get("input") or usage_map.get("input_tokens")
                    if (
                        isinstance(cached, int)
                        and not isinstance(cached, bool)
                        and cached >= 0
                        and isinstance(total_in_raw, int)
                        and not isinstance(total_in_raw, bool)
                        and total_in_raw > 0
                    ):
                        last_cache_ratio = min(1.0, max(0.0, cached / total_in_raw))

            if pending_maso_condense_baseline is not None:
                pending_maso_condense_turns_left -= 1
                if pending_maso_condense_turns_left <= 0:
                    pending_maso_condense_baseline = None

    idle_ref = last_completed_wall if last_completed_wall is not None else last_event_wall
    idle_s = (
        0.0
        if turn_in_flight or last_completed_wall is None
        else max(0.0, wall - last_completed_wall)
    )
    median_ms = (
        persisted_recent_ttft_ms
        if persisted_recent_ttft_ms is not None
        else compute_median_ms(recent_step_ms)
    )
    baseline_ms = (
        persisted_baseline_ttft_ms
        if persisted_baseline_ttft_ms is not None
        else compute_median_ms(baseline_samples)
    )
    sample_count = (
        None
        if persisted_recent_ttft_ms is not None
        else (len(recent_step_ms) if recent_step_ms else None)
    )
    metering_unavailable = (
        effective_agent == "cursor" and last_tokens is None and last_completed_wall is not None
    )
    return EfficiencySnapshot(
        efficiency_state="healthy",
        last_call_input_tokens=last_tokens,
        last_call_cache_hit_ratio=last_cache_ratio,
        compaction_count=compactions,
        avg_recent_step_llm_ms=median_ms,
        baseline_step_llm_ms=baseline_ms,
        idle_seconds=idle_s,
        turn_in_flight=turn_in_flight,
        last_activity_wall_at=idle_ref,
        cache_ttl_seconds=(
            detected_cache_ttl if detected_cache_ttl is not None else DEFAULT_CACHE_TTL_SECONDS
        ),
        metering_unavailable=metering_unavailable,
        step_latency_sample_count=sample_count,
        consecutive_slow_turns=consecutive_slow_turns,
        model=last_model,
        context_window=detected_context_window,
    )


@dataclass(frozen=True)
class SingleCallMetadata:
    """Extracted single-call prompt telemetry and provider hints from one raw record."""

    input_tokens: Optional[int] = None
    cache_hit_ratio: Optional[float] = None
    is_compaction: bool = False
    is_pending_compaction: bool = False
    native_ttft_ms: Optional[float] = None
    detected_cache_ttl_seconds: Optional[float] = None
    detected_context_window: Optional[int] = None
    model: Optional[str] = None


def _clean_positive_int_field(mapping: Mapping[str, Any], *keys: str) -> Optional[int]:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return None


def _detect_claude_cache_ttl(raw_usage: Mapping[str, Any]) -> Optional[float]:
    cache_creation = raw_usage.get("cache_creation")
    if isinstance(cache_creation, Mapping):
        eph_1h = cache_creation.get("ephemeral_1h_input_tokens")
        if isinstance(eph_1h, int) and not isinstance(eph_1h, bool) and eph_1h > 0:
            return 3600.0
    return None


def extract_single_call_metadata(
    record: Mapping[str, Any],
    agent_type: str,
    *,
    main_thread_id: Optional[str] = None,
) -> SingleCallMetadata:
    """Extract single-call usage, compaction signals, native TTFT, and model hints."""
    agent = agent_type.lower()
    is_compaction = False
    is_pending_compaction = False
    native_ttft_ms: Optional[float] = None
    detected_ttl: Optional[float] = None
    detected_window: Optional[int] = None
    detected_model: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None

    if agent == "maso":
        kind = record.get("type")
        data = record.get("data")
        if not isinstance(data, Mapping):
            return SingleCallMetadata()
        root = record.get("root_agent_id")
        agent_id = data.get("agent_id", root)
        if isinstance(root, str) and isinstance(agent_id, str) and agent_id != root:
            return SingleCallMetadata()
        if kind == "context_condensed" and not data.get("error"):
            is_pending_compaction = True
        if kind in {"post_llm_response", "turn_end"} and data.get("dropped") is not True:
            if "usage" in data or "input_tokens" in data or "prompt_tokens" in data:
                usage = normalize_provider_usage(dict(data), "maso")
            raw_model = data.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                detected_model = raw_model.strip()
            if kind == "post_llm_response":
                raw_ttft = data.get("ttft_ms")
                if raw_ttft is None and isinstance(data.get("usage"), Mapping):
                    raw_ttft = data["usage"].get("ttft_ms")
                if (
                    isinstance(raw_ttft, (int, float))
                    and not isinstance(raw_ttft, bool)
                    and 0.0 < float(raw_ttft) < 600_000.0
                ):
                    native_ttft_ms = float(raw_ttft)

    elif agent == "claude":
        if record.get("parent_tool_use_id"):
            return SingleCallMetadata()
        rtype = record.get("type")
        if rtype == "assistant":
            msg = record.get("message")
            if isinstance(msg, Mapping):
                raw_m = msg.get("model")
                if isinstance(raw_m, str) and raw_m.strip():
                    detected_model = raw_m.strip()
                raw_u = msg.get("usage")
                if isinstance(raw_u, Mapping):
                    detected_ttl = _detect_claude_cache_ttl(raw_u)
                    usage = normalize_provider_usage(dict(raw_u), "claude")
        elif rtype == "stream_event":
            ev = record.get("event")
            if isinstance(ev, Mapping) and ev.get("type") == "message_start":
                msg = ev.get("message")
                if isinstance(msg, Mapping):
                    raw_m = msg.get("model")
                    if isinstance(raw_m, str) and raw_m.strip():
                        detected_model = raw_m.strip()
                    raw_u = msg.get("usage")
                    if isinstance(raw_u, Mapping):
                        detected_ttl = _detect_claude_cache_ttl(raw_u)
                        usage = normalize_provider_usage(dict(raw_u), "claude")
        elif rtype == "system" and record.get("subtype") in {"compact_boundary", "compacted"}:
            is_compaction = True

    elif agent in {"codex", "traex"}:
        method = str(record.get("method") or "")
        raw_params = record.get("params")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}
        event_payload: Optional[Mapping[str, Any]] = None
        payload_type = str(record.get("type") or "")
        if (
            not method
            and payload_type == "event_msg"
            and isinstance(record.get("payload"), Mapping)
        ):
            event_payload = record["payload"]
            payload_type = str(event_payload.get("type") or "")

        thread_id = (
            params.get("threadId")
            or params.get("thread_id")
            or (
                event_payload.get("thread_id") or event_payload.get("threadId")
                if event_payload is not None
                else None
            )
            or record.get("threadId")
            or record.get("thread_id")
        )
        if (
            main_thread_id
            and isinstance(thread_id, str)
            and thread_id
            and thread_id != main_thread_id
        ):
            return SingleCallMetadata()

        if method == "thread/tokenUsage/updated" or payload_type == "token_count":
            raw_payload = (
                dict(params)
                if params
                else (dict(event_payload) if event_payload is not None else dict(record))
            )
            token_usage = raw_payload.get("tokenUsage")
            info = raw_payload.get("info")
            if isinstance(token_usage, Mapping):
                detected_window = _clean_positive_int_field(
                    token_usage, "modelContextWindow", "model_context_window"
                )
            if detected_window is None and isinstance(info, Mapping):
                detected_window = _clean_positive_int_field(
                    info, "model_context_window", "modelContextWindow"
                )
            if detected_window is None:
                detected_window = _clean_positive_int_field(
                    raw_payload, "modelContextWindow", "model_context_window"
                )
            # Only accept single-call (`last` / `last_token_usage`) counters; never
            # fall back to cumulative `total` counters which span multiple steps.
            has_single_call = (
                (isinstance(token_usage, Mapping) and isinstance(token_usage.get("last"), Mapping))
                or (isinstance(info, Mapping) and isinstance(info.get("last_token_usage"), Mapping))
                or isinstance(raw_payload.get("last_token_usage"), Mapping)
                or isinstance(raw_payload.get("lastTokenUsage"), Mapping)
            )
            if has_single_call:
                usage = normalize_provider_usage(raw_payload, "codex", prefer_cumulative=False)
        elif method in {"thread/compacted", "context/compacted"} or payload_type in {
            "context_compacted",
            "thread_compacted",
        }:
            is_compaction = True
        elif method == "item/completed":
            item = params.get("item")
            if isinstance(item, Mapping) and item.get("type") in {
                "contextCompaction",
                "context_compaction",
            }:
                is_compaction = True
        elif payload_type == "item_completed" and event_payload is not None:
            item = event_payload.get("item")
            if isinstance(item, Mapping) and item.get("type") in {
                "contextCompaction",
                "context_compaction",
            }:
                is_compaction = True

    elif agent == "antigravity":
        if record.get("event") == "step_update":
            step = record.get("step_update") or record.get("step")
            if (
                isinstance(step, Mapping)
                and not step.get("subagent_id")
                and str(step.get("step_type") or "").strip().lower() != "subagent"
            ):
                step_state = str(step.get("state") or record.get("state") or "").strip().upper()
                if step_state == "ACTIVE":
                    return SingleCallMetadata()
                step_type_l = str(step.get("step_type") or "").strip().lower()
                if step_type_l in {"checkpoint", "compaction", "context_compaction"}:
                    is_compaction = True
                raw_usage = step.get("usage")
                if isinstance(raw_usage, Mapping):
                    inp = raw_usage.get("input_tokens")
                    cached = raw_usage.get("cache_read_tokens", 0)
                    raw_cache_write = raw_usage.get("cache_creation_tokens", 0)
                    cache_write = (
                        raw_cache_write
                        if isinstance(raw_cache_write, int)
                        and not isinstance(raw_cache_write, bool)
                        and raw_cache_write >= 0
                        else 0
                    )
                    if (
                        isinstance(inp, int)
                        and not isinstance(inp, bool)
                        and isinstance(cached, int)
                        and not isinstance(cached, bool)
                        and inp >= 0
                        and cached >= 0
                    ):
                        total_in = inp + cached + cache_write
                        ratio = (cached / total_in) if total_in > 0 else 0.0
                        return SingleCallMetadata(
                            input_tokens=total_in if total_in > 0 else None,
                            cache_hit_ratio=ratio if total_in > 0 else None,
                            is_compaction=is_compaction,
                        )

    elif agent == "cursor":
        rtype = record.get("type")
        if rtype == "usage" and record.get("subtype") == "model_call":
            raw_u = record.get("usage")
            candidate_u = dict(raw_u) if isinstance(raw_u, Mapping) else dict(record)
            usage = normalize_provider_usage(candidate_u, "cursor")
        elif rtype in {"assistant", "message"}:
            raw_u = record.get("usage")
            if isinstance(raw_u, Mapping):
                usage = normalize_provider_usage(dict(raw_u), "cursor")

    if usage is None:
        return SingleCallMetadata(
            is_compaction=is_compaction,
            is_pending_compaction=is_pending_compaction,
            native_ttft_ms=native_ttft_ms,
            detected_cache_ttl_seconds=detected_ttl,
            detected_context_window=detected_window,
            model=detected_model,
        )
    if detected_model is None and isinstance(usage.get("model"), str) and usage["model"].strip():
        detected_model = usage["model"].strip()
    inp_val = usage.get("input")
    if not isinstance(inp_val, int) or isinstance(inp_val, bool) or inp_val <= 0:
        return SingleCallMetadata(
            is_compaction=is_compaction,
            is_pending_compaction=is_pending_compaction,
            native_ttft_ms=native_ttft_ms,
            detected_cache_ttl_seconds=detected_ttl,
            detected_context_window=detected_window,
            model=detected_model,
        )
    cached_val = usage.get("cached", 0)
    cached_int = (
        cached_val if isinstance(cached_val, int) and not isinstance(cached_val, bool) else 0
    )
    cache_ratio = min(1.0, max(0.0, cached_int / inp_val)) if inp_val > 0 else 0.0
    return SingleCallMetadata(
        input_tokens=inp_val,
        cache_hit_ratio=cache_ratio,
        is_compaction=is_compaction,
        is_pending_compaction=is_pending_compaction,
        native_ttft_ms=native_ttft_ms,
        detected_cache_ttl_seconds=detected_ttl,
        detected_context_window=detected_window,
        model=detected_model,
    )


def _extract_single_call_usage(
    record: Mapping[str, Any],
    agent_type: str,
    *,
    main_thread_id: Optional[str] = None,
) -> Tuple[Optional[int], Optional[float], bool]:
    """Extract ``(input_tokens, cache_hit_ratio, is_compaction)`` for a single LLM API call."""
    meta = extract_single_call_metadata(record, agent_type, main_thread_id=main_thread_id)
    return (
        meta.input_tokens,
        meta.cache_hit_ratio,
        meta.is_compaction or meta.is_pending_compaction,
    )
