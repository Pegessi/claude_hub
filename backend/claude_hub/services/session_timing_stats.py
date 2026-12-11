"""Statistical rigor, Pareto quality guardrails, and paired replay evaluation.

Implements non-CLT, heavy-tail-safe inference grounded in agent-evaluation
statistics (Evan Miller 2024, Bowyer et al. 2025, LinkedIn JSM 2018, CLEAR/HAL):
- Session-clustered bootstrap 95% CIs (preventing intra-session correlation from
  underestimating SEs on heavy-tailed agent turns).
- Provider mix-shift confounding detection via Total Variation Distance (TVD).
- Real quality guardrails pulled from Claude Hub's SQLite Goal strict-review
  history (`PASS`/`BLOCK`) and Workspace Task review events (`review_passed`/
  `review_failed`) so speed improvements never silently regress quality.
- Paired same-task replay evaluator (`evaluate_paired_replay`) computing exact
  unbiased `pass@k` & `pass^k`, Exact McNemar / task-clustered paired bootstrap
  non-inferiority gates, paired Wilcoxon signed-rank + Hodges-Lehmann log-latency
  ratios, and Cost-Per-Success (CPS) Pareto verdicts.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import sqlite3
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..models.schema_domains import session_timing as _st
from .session_timing import analyze_session_timing_sync, analyze_timing_overview_sync
from .session_timing_diagnosis import format_duration_ms
from .session_timing_markdown import (
    _render_detail_sections,
    _render_forensic_kpi_markdown,
    _render_provider_split,
    _render_recency_markdown,
)
from .session_timing_parser import _active_ws_doc_prefix, _load_hub_meta, _open_db, _parse_iso_dt
from .token_usage import resolve_usage_timezone


@dataclass(frozen=True)
class ClusteredObservation:
    """One turn/event observation grouped under an independent cluster (e.g. session_id)."""

    cluster_id: str
    value: float
    weight: float = 1.0


@dataclass(frozen=True)
class BootstrapResult:
    """Two-sample session-clustered bootstrap summary."""

    before_est: Optional[float]
    after_est: Optional[float]
    delta: Optional[float]
    pct_change: Optional[float]
    ci_low: Optional[float]
    ci_high: Optional[float]
    p_value: Optional[float]
    before_clusters: int
    after_clusters: int


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, int(math.ceil(pos)))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _cluster_weighted_mean(
    clusters: Sequence[Tuple[float, float]],
    indices: Sequence[int],
) -> Optional[float]:
    num = 0.0
    den = 0.0
    for idx in indices:
        s, w = clusters[idx]
        num += s
        den += w
    if den <= 0.0:
        return None
    return num / den


def _group_clusters(
    obs: Sequence[ClusteredObservation],
    *,
    log_transform: bool = False,
) -> List[Tuple[float, float]]:
    """Aggregate observations into (weighted_sum, total_weight) per independent cluster."""
    by_cluster: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0.0])
    for item in obs:
        if item.weight <= 0.0:
            continue
        val = math.log(max(1e-3, item.value)) if log_transform else item.value
        slot = by_cluster[item.cluster_id]
        slot[0] += val * item.weight
        slot[1] += item.weight
    return [(s, w) for s, w in by_cluster.values() if w > 0.0]


def clustered_bootstrap_compare(
    before_obs: Sequence[ClusteredObservation],
    after_obs: Sequence[ClusteredObservation],
    *,
    log_transform: bool = False,
    n_resamples: int = 1000,
    seed: int = 42,
) -> BootstrapResult:
    """Compare two independent windows with session-clustered bootstrap 95% CI.

    When `log_transform=True`, estimates geometric means `exp(mean(log(x)))` and
    reports the relative change `exp(diff) - 1` along with its 95% CI.
    When `log_transform=False`, estimates weighted means and reports the absolute
    difference `(after - before)` along with its 95% CI.
    """
    b_clusters = _group_clusters(before_obs, log_transform=log_transform)
    a_clusters = _group_clusters(after_obs, log_transform=log_transform)
    nb, na = len(b_clusters), len(a_clusters)
    if nb == 0 or na == 0:
        return BootstrapResult(None, None, None, None, None, None, None, nb, na)

    b_raw = _cluster_weighted_mean(b_clusters, range(nb))
    a_raw = _cluster_weighted_mean(a_clusters, range(na))
    if b_raw is None or a_raw is None:
        return BootstrapResult(None, None, None, None, None, None, None, nb, na)

    pct_change: Optional[float]
    if log_transform:
        b_est = math.exp(b_raw)
        a_est = math.exp(a_raw)
        delta = a_est - b_est
        pct_change = math.exp(a_raw - b_raw) - 1.0
    else:
        b_est = b_raw
        a_est = a_raw
        delta = a_est - b_est
        pct_change = (delta / b_est) if b_est > 0.0 else (0.0 if a_est == 0.0 else None)

    if nb < 2 or na < 2:
        return BootstrapResult(b_est, a_est, delta, pct_change, None, None, None, nb, na)

    rng = random.Random(seed)
    diffs: List[float] = []
    for _ in range(n_resamples):
        b_idx = [rng.randrange(nb) for _ in range(nb)]
        a_idx = [rng.randrange(na) for _ in range(na)]
        bm = _cluster_weighted_mean(b_clusters, b_idx)
        am = _cluster_weighted_mean(a_clusters, a_idx)
        if bm is None or am is None:
            continue
        if log_transform:
            diffs.append(math.exp(am - bm) - 1.0)
        else:
            diffs.append(am - bm)

    if len(diffs) < 20:
        return BootstrapResult(b_est, a_est, delta, pct_change, None, None, None, nb, na)

    diffs.sort()
    ci_low = _quantile(diffs, 0.025)
    ci_high = _quantile(diffs, 0.975)
    # Two-sided bootstrap p-value around null effect 0.0
    le_zero = sum(1 for d in diffs if d <= 0.0) / len(diffs)
    ge_zero = sum(1 for d in diffs if d >= 0.0) / len(diffs)
    p_val = min(1.0, 2.0 * min(le_zero, ge_zero))
    return BootstrapResult(b_est, a_est, delta, pct_change, ci_low, ci_high, p_val, nb, na)


def compute_provider_tvd(
    before_shares: Dict[str, float],
    after_shares: Dict[str, float],
) -> float:
    """Total Variation Distance (0..1) between before/after provider turn mixes."""
    keys = set(before_shares) | set(after_shares)
    if not keys:
        return 0.0
    return round(
        0.5 * sum(abs(before_shares.get(k, 0.0) - after_shares.get(k, 0.0)) for k in keys),
        4,
    )


def wilson_interval(successes: int, total: int, z: float = 1.959964) -> Tuple[float, float]:
    """Wilson score 95% confidence interval for a binomial proportion (small-N safe)."""
    if total <= 0:
        return (0.0, 1.0)
    p = successes / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def two_proportion_rate_delta(
    *,
    key: str,
    label: str,
    before_pass: int,
    before_total: int,
    after_pass: int,
    after_total: int,
    min_events: int = 10,
    n_resamples: int = 1000,
    seed: int = 42,
) -> _st.TimingMetricDelta:
    """Compare two quality pass rates with non-CLT bootstrap 95% CI."""
    b_rate = (before_pass / before_total) if before_total > 0 else None
    a_rate = (after_pass / after_total) if after_total > 0 else None
    if b_rate is None or a_rate is None:
        return _st.TimingMetricDelta(
            key=key,
            label=label,
            unit="pct",
            higher_is_better=True,
            before=b_rate,
            after=a_rate,
            stat_method="bootstrap_rate",
            verdict="insufficient_data",
        )

    delta = round(a_rate - b_rate, 4)
    pct = round((a_rate - b_rate) / b_rate, 4) if b_rate > 0 else (0.0 if a_rate == 0 else None)

    rng = random.Random(seed)
    diffs: List[float] = []
    for _ in range(n_resamples):
        b_sim = sum(1 for _ in range(before_total) if rng.random() < b_rate) / before_total
        a_sim = sum(1 for _ in range(after_total) if rng.random() < a_rate) / after_total
        diffs.append(a_sim - b_sim)
    diffs.sort()
    ci_low = round(_quantile(diffs, 0.025), 4)
    ci_high = round(_quantile(diffs, 0.975), 4)
    le_zero = sum(1 for d in diffs if d <= 0.0) / len(diffs)
    ge_zero = sum(1 for d in diffs if d >= 0.0) / len(diffs)
    p_val = round(min(1.0, 2.0 * min(le_zero, ge_zero)), 4)

    if before_total < min_events or after_total < min_events:
        verdict: _st.ComparisonVerdict = "insufficient_data"
    elif ci_low > 0.0 and p_val < 0.05:
        verdict = "improved"
    elif ci_high < 0.0 and p_val < 0.05:
        verdict = "regressed"
    else:
        verdict = "neutral"

    return _st.TimingMetricDelta(
        key=key,
        label=label,
        unit="pct",
        higher_is_better=True,
        before=round(b_rate, 4),
        after=round(a_rate, 4),
        delta=delta,
        pct_change=pct,
        ci_low=ci_low,
        ci_high=ci_high,
        p_value=p_val,
        stat_method="bootstrap_rate",
        verdict=verdict,
    )


def _decode_doc_body(raw: Any) -> Any:
    if isinstance(raw, bytes):
        if raw.startswith((b"x\x9c", b"x\xda", b"x\x01")):
            raw = zlib.decompress(raw)
        raw = raw.decode("utf-8", "ignore")
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _in_date_window(
    ts_raw: Any,
    start_d: Optional[date],
    end_d: Optional[date],
    target_tz: Any,
) -> bool:
    if start_d is None and end_d is None:
        return True
    dt = _parse_iso_dt(ts_raw)
    if dt is None:
        return False
    local_d = dt.astimezone(target_tz).date()
    if start_d is not None and local_d < start_d:
        return False
    if end_d is not None and local_d > end_d:
        return False
    return True


def load_window_quality_guardrails(
    *,
    start_d: Optional[date],
    end_d: Optional[date],
    target_tz: Any,
    provider: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> _st.WindowQualitySummary:
    """Extract real Goal strict-review & Workspace Task review outcomes from SQLite."""
    goal_pass = 0
    goal_block = 0
    task_pass = 0
    task_fail = 0
    prov_norm = provider.strip().lower() if provider else ""

    with _open_db(db_path) as (db, _):
        if db is None:
            return _st.WindowQualitySummary()
        meta = _load_hub_meta(db, explicit_db_path=db_path is not None) if prov_norm else None
        try:
            g_rows = db.execute(
                "SELECT body FROM document_rows WHERE name='goal_runs.json' AND key LIKE '[\"goals\"%'"
            ).fetchall()
        except sqlite3.Error:
            g_rows = []

        for r in g_rows:
            try:
                obj = _decode_doc_body(r[0])
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if prov_norm and meta is not None:
                gtab = meta.tabs.get(str(obj.get("tab_id") or "")) or {}
                gprov = str(obj.get("agent_type") or gtab.get("agent_type") or "").lower()
                if gprov != prov_norm:
                    continue
            fallback_ts = obj.get("updated_at") or obj.get("created_at")
            for rv in obj.get("strict_review_history") or []:
                if not isinstance(rv, dict):
                    continue
                rv_ts = (
                    rv.get("reviewed_at")
                    or rv.get("created_at")
                    or rv.get("timestamp")
                    or fallback_ts
                )
                if not _in_date_window(rv_ts, start_d, end_d, target_tz):
                    continue
                verdict = str(rv.get("verdict") or rv.get("decision") or "").upper()
                if verdict == "PASS":
                    goal_pass += 1
                elif verdict in ("BLOCK", "FAIL", "REJECT"):
                    goal_block += 1

        ws_prefix = "" if db_path is not None else _active_ws_doc_prefix()
        try:
            te_rows = db.execute(
                "SELECT name, body FROM document_rows "
                "WHERE name LIKE '%/state.json' AND key LIKE '[\"task_events\"%'"
            ).fetchall()
        except sqlite3.Error:
            te_rows = []

        for doc_name_raw, body_raw in te_rows:
            if ws_prefix and not str(doc_name_raw).startswith(ws_prefix):
                continue
            try:
                obj = _decode_doc_body(body_raw)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            ev_type = str(obj.get("event_type") or obj.get("type") or "")
            if ev_type not in ("review_passed", "review_failed"):
                continue
            if prov_norm and meta is not None:
                tid = str(obj.get("task_id") or "")
                trec = meta.tasks_by_id.get(tid) or {}
                sess = meta.sessions_by_id.get(str(trec.get("assigned_session_id") or "")) or {}
                tprov = str(
                    obj.get("agent_type") or trec.get("agent_type") or sess.get("agent_type") or ""
                ).lower()
                if tprov != prov_norm:
                    continue
            ev_ts = obj.get("created_at") or obj.get("timestamp")
            if not _in_date_window(ev_ts, start_d, end_d, target_tz):
                continue
            if ev_type == "review_passed":
                task_pass += 1
            else:
                task_fail += 1

    g_tot = goal_pass + goal_block
    t_tot = task_pass + task_fail
    return _st.WindowQualitySummary(
        goal_review_pass=goal_pass,
        goal_review_block=goal_block,
        goal_review_pass_rate=round(goal_pass / g_tot, 4) if g_tot > 0 else None,
        task_review_pass=task_pass,
        task_review_fail=task_fail,
        task_review_pass_rate=round(task_pass / t_tot, 4) if t_tot > 0 else None,
    )


@dataclass
class WindowTurnSamples:
    """Session-clustered per-turn observations for non-CLT online window comparison."""

    per_step_active_ms: List[ClusteredObservation]
    tools_per_step: List[ClusteredObservation]
    tool_failure_rate: List[ClusteredObservation]
    rework_rate: List[ClusteredObservation]
    cache_hit_rate: List[ClusteredObservation]
    provider_counts: Dict[str, int]
    session_ids: set[str]


def collect_window_turn_samples(
    *,
    overview: _st.TimingOverviewReport,
    start_d: date,
    end_d: date,
    target_tz: Any,
    db_path: Optional[Path] = None,
) -> WindowTurnSamples:
    """Collect session-clustered turn observations for clustered bootstrap CIs."""
    per_step: List[ClusteredObservation] = []
    tps: List[ClusteredObservation] = []
    tool_fail: List[ClusteredObservation] = []
    rework: List[ClusteredObservation] = []
    cache: List[ClusteredObservation] = []
    prov_counts: Dict[str, int] = defaultdict(int)
    sids: set[str] = set()

    for p in overview.by_provider:
        if p.turns > 0:
            prov_counts[p.provider] += p.turns

    in_memory_turns: Optional[List[_st.TurnTimingRecord]] = getattr(
        overview, "_matched_turns", None
    )
    if isinstance(in_memory_turns, list):
        turn_iter = in_memory_turns
    else:
        turn_iter = []
        for s in overview.top_sessions:
            rep = analyze_session_timing_sync(s.session_id, include_children=False, db_path=db_path)
            if rep is not None:
                turn_iter.extend(rep.turns)

    for t in turn_iter:
        if t.phases.agent_active_ms <= 0:
            continue
        if not _in_date_window(t.started_at, start_d, end_d, target_tz):
            continue
        cid = t.session_id
        sids.add(cid)
        steps = max(1, t.llm_steps)
        per_step.append(ClusteredObservation(cid, t.phases.agent_active_ms / steps, 1.0))
        tps.append(ClusteredObservation(cid, t.tool_calls / steps, 1.0))
        if t.tool_calls > 0:
            tool_fail.append(
                ClusteredObservation(cid, t.tool_failed_calls / t.tool_calls, float(t.tool_calls))
            )
        rework.append(
            ClusteredObservation(
                cid,
                1.0 if t.phases.rework_agent_ms > 0 else 0.0,
                float(t.phases.agent_active_ms),
            )
        )
        if t.cache_hit_rate is not None:
            cache.append(ClusteredObservation(cid, float(t.cache_hit_rate), 1.0))

    return WindowTurnSamples(
        per_step_active_ms=per_step,
        tools_per_step=tps,
        tool_failure_rate=tool_fail,
        rework_rate=rework,
        cache_hit_rate=cache,
        provider_counts=dict(prov_counts),
        session_ids=sids,
    )


def build_clustered_metric_delta(
    *,
    key: str,
    label: str,
    unit: str,
    higher_is_better: bool,
    before_obs: Sequence[ClusteredObservation],
    after_obs: Sequence[ClusteredObservation],
    sample_sufficient: bool,
    confounded: bool,
    log_transform: bool = False,
    min_practical_pct: float = 0.05,
    n_resamples: int = 1000,
) -> _st.TimingMetricDelta:
    """Compute a session-clustered bootstrap metric delta with strict statistical gating."""
    res = clustered_bootstrap_compare(
        before_obs,
        after_obs,
        log_transform=log_transform,
        n_resamples=n_resamples,
    )
    method = "session_clustered_log_bootstrap" if log_transform else "session_clustered_bootstrap"
    if res.before_est is None or res.after_est is None:
        return _st.TimingMetricDelta(
            key=key,
            label=label,
            unit=unit,
            higher_is_better=higher_is_better,
            stat_method=method,
            verdict="insufficient_data",
        )

    ci_excludes_zero = (
        res.ci_low is not None
        and res.ci_high is not None
        and (res.ci_low > 0.0 or res.ci_high < 0.0)
    )
    sig = ci_excludes_zero and (res.p_value is not None and res.p_value < 0.05)
    practical = res.pct_change is None or abs(res.pct_change) >= min_practical_pct

    if not sample_sufficient:
        verdict: _st.ComparisonVerdict = "insufficient_data"
    elif confounded:
        verdict = "confounded"
    elif not sig or not practical or res.delta is None or res.delta == 0:
        verdict = "neutral"
    else:
        is_better = (res.delta > 0) if higher_is_better else (res.delta < 0)
        verdict = "improved" if is_better else "regressed"

    return _st.TimingMetricDelta(
        key=key,
        label=label,
        unit=unit,
        higher_is_better=higher_is_better,
        before=round(res.before_est, 4),
        after=round(res.after_est, 4),
        delta=round(res.delta, 4) if res.delta is not None else None,
        pct_change=round(res.pct_change, 4) if res.pct_change is not None else None,
        ci_low=round(res.ci_low, 4) if res.ci_low is not None else None,
        ci_high=round(res.ci_high, 4) if res.ci_high is not None else None,
        p_value=round(res.p_value, 4) if res.p_value is not None else None,
        stat_method=method,
        verdict=verdict,
    )


# ---------------------------------------------------------------------------
# Paired Same-Task Offline Replay Statistical Engine (Stage 1 Golden Suite)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrialOutcome:
    """Single isolated trial outcome on a frozen benchmark task."""

    passed: bool
    duration_ms: int
    cost_usd: float = 0.0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    llm_steps: int = 0
    tool_calls: int = 0
    tool_failed_calls: int = 0


@dataclass(frozen=True)
class PairedTaskTrials:
    """Matched baseline vs candidate trials run on the exact same frozen task."""

    task_id: str
    category: str
    baseline: Sequence[TrialOutcome]
    candidate: Sequence[TrialOutcome]


def unbiased_pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased pass@k estimator (Chen et al. 2021): prob >=1 of k trials succeeds."""
    if n <= 0 or k <= 0:
        return 0.0
    k_eff = min(k, n)
    if n - c < k_eff:
        return 1.0
    return 1.0 - (math.comb(n - c, k_eff) / math.comb(n, k_eff))


def unbiased_pass_pow_k(n: int, c: int, k: int) -> float:
    """Unbiased pass^k estimator (Yao et al. 2024 / Anthropic 2026): prob ALL k trials succeed."""
    if n <= 0 or k <= 0:
        return 0.0
    k_eff = min(k, n)
    if c < k_eff:
        return 0.0
    return math.comb(c, k_eff) / math.comb(n, k_eff)


def exact_mcnemar_p_value(b_only: int, c_only: int) -> float:
    """Exact two-sided McNemar binomial p-value for discordant pairs (small-N safe)."""
    n = b_only + c_only
    if n == 0:
        return 1.0
    lo = min(b_only, c_only)
    tail = sum(math.comb(n, i) for i in range(lo + 1)) * (0.5**n)
    return min(1.0, 2.0 * tail)


def wilcoxon_signed_rank_p_value(diffs: Sequence[float]) -> Optional[float]:
    """Two-sided Wilcoxon signed-rank p-value (exact for n<=15, continuity-corrected normal >15)."""
    nz = [d for d in diffs if abs(d) > 1e-12]
    n = len(nz)
    if n == 0:
        return 1.0
    ranked = sorted(enumerate(nz), key=lambda kv: abs(kv[1]))
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and abs(abs(ranked[j + 1][1]) - abs(ranked[i][1])) <= 1e-12:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        for idx in range(i, j + 1):
            ranks[ranked[idx][0]] = avg_rank
        i = j + 1

    w_pos = sum(r for d, r in zip(nz, ranks) if d > 0)
    w_neg = sum(r for d, r in zip(nz, ranks) if d < 0)
    w_stat = min(w_pos, w_neg)

    if n <= 15:
        # Exact enumeration over 2^n sign assignments (at most 32,768 states)
        total_states = 1 << n
        extreme = 0
        for mask in range(total_states):
            s = 0.0
            for bit in range(n):
                if mask & (1 << bit):
                    s += ranks[bit]
            if s <= w_stat + 1e-12:
                extreme += 1
        return min(1.0, 2.0 * extreme / total_states)

    mean_w = n * (n + 1) / 4.0
    var_w = n * (n + 1) * (2 * n + 1) / 24.0
    if var_w <= 0:
        return 1.0
    z = (abs(w_stat - mean_w) - 0.5) / math.sqrt(var_w)
    # Normal two-sided p-value via erfc
    return min(1.0, math.erfc(max(0.0, z) / math.sqrt(2.0)))


def hodges_lehmann_median(values: Sequence[float]) -> Optional[float]:
    """Hodges-Lehmann pseudo-median (median of pairwise Walsh averages)."""
    n = len(values)
    if n == 0:
        return None
    walsh: List[float] = []
    for i in range(n):
        for j in range(i, n):
            walsh.append(0.5 * (values[i] + values[j]))
    walsh.sort()
    return _quantile(walsh, 0.5)


def evaluate_paired_replay(
    tasks: Sequence[PairedTaskTrials],
    *,
    k_consistency: int = 3,
    non_inferiority_margin: float = 0.03,
    min_tasks: int = 6,
    n_resamples: int = 4000,
    seed: int = 42,
) -> Dict[str, Any]:
    """Evaluate paired baseline vs candidate runs on frozen identical tasks.

    Aggregates strictly at the task level before bootstrapping/testing (never
    pooling K repeats as i.i.d. observations, per Evan Miller 2024). Enforces
    Pareto gating: candidate wins ONLY if quality non-inferiority holds AND
    efficiency (paired log-latency or time/cost per success) improves with 95% CI
    excluding zero.
    """
    valid = [t for t in tasks if t.baseline and t.candidate]
    n_tasks = len(valid)
    if n_tasks == 0:
        return {
            "verdict": "insufficient_data",
            "tasks_evaluated": 0,
            "summary": "No matched baseline/candidate task trials provided.",
        }

    min_k = min(min(len(t.baseline), len(t.candidate)) for t in valid)
    k_eff = max(1, min(k_consistency, min_k))

    b_p1: List[float] = []
    c_p1: List[float] = []
    b_pk: List[float] = []
    c_pk: List[float] = []
    b_patk: List[float] = []
    c_patk: List[float] = []
    log_dur_diffs: List[float] = []
    b_durs: List[float] = []
    c_durs: List[float] = []
    b_costs: List[float] = []
    c_costs: List[float] = []
    b_only_discordant = 0
    c_only_discordant = 0

    for t in valid:
        nb, cb = len(t.baseline), sum(1 for x in t.baseline if x.passed)
        nc, cc = len(t.candidate), sum(1 for x in t.candidate if x.passed)
        p1_b = unbiased_pass_pow_k(nb, cb, 1)
        p1_c = unbiased_pass_pow_k(nc, cc, 1)
        b_p1.append(p1_b)
        c_p1.append(p1_c)
        b_pk.append(unbiased_pass_pow_k(nb, cb, k_eff))
        c_pk.append(unbiased_pass_pow_k(nc, cc, k_eff))
        b_patk.append(unbiased_pass_at_k(nb, cb, k_eff))
        c_patk.append(unbiased_pass_at_k(nc, cc, k_eff))
        if p1_b > p1_c:
            b_only_discordant += 1
        elif p1_c > p1_b:
            c_only_discordant += 1

        bd = sum(max(1, x.duration_ms) for x in t.baseline) / nb
        cd = sum(max(1, x.duration_ms) for x in t.candidate) / nc
        b_durs.append(bd)
        c_durs.append(cd)
        log_dur_diffs.append(math.log(cd) - math.log(bd))
        b_costs.append(sum(max(0.0, x.cost_usd) for x in t.baseline) / nb)
        c_costs.append(sum(max(0.0, x.cost_usd) for x in t.candidate) / nc)

    mean_b_p1 = sum(b_p1) / n_tasks
    mean_c_p1 = sum(c_p1) / n_tasks
    mean_b_pk = sum(b_pk) / n_tasks
    mean_c_pk = sum(c_pk) / n_tasks
    mean_b_patk = sum(b_patk) / n_tasks
    mean_c_patk = sum(c_patk) / n_tasks

    hl_log_diff = hodges_lehmann_median(log_dur_diffs) or 0.0
    hl_ratio_change = math.exp(hl_log_diff) - 1.0
    wilcoxon_p = wilcoxon_signed_rank_p_value(log_dur_diffs)

    # Task-level paired bootstrap (resampling whole tasks to preserve pairing & trial clustering)
    rng = random.Random(seed)
    boot_dp1: List[float] = []
    boot_dpk: List[float] = []
    boot_dur_pct: List[float] = []
    boot_tps_pct: List[float] = []

    for _ in range(n_resamples):
        idxs = [rng.randrange(n_tasks) for _ in range(n_tasks)]
        dp1 = sum(c_p1[i] - b_p1[i] for i in idxs) / n_tasks
        dpk = sum(c_pk[i] - b_pk[i] for i in idxs) / n_tasks
        ld = sum(log_dur_diffs[i] for i in idxs) / n_tasks
        boot_dp1.append(dp1)
        boot_dpk.append(dpk)
        boot_dur_pct.append(math.exp(ld) - 1.0)
        b_succ = sum(b_p1[i] for i in idxs)
        c_succ = sum(c_p1[i] for i in idxs)
        if b_succ > 0 and c_succ > 0:
            b_tps = sum(b_durs[i] for i in idxs) / b_succ
            c_tps = sum(c_durs[i] for i in idxs) / c_succ
            if b_tps > 0:
                boot_tps_pct.append((c_tps - b_tps) / b_tps)

    boot_dp1.sort()
    boot_dpk.sort()
    boot_dur_pct.sort()
    boot_tps_pct.sort()

    dp1_ci = (_quantile(boot_dp1, 0.025), _quantile(boot_dp1, 0.975))
    dpk_ci = (_quantile(boot_dpk, 0.025), _quantile(boot_dpk, 0.975))
    dur_ci = (_quantile(boot_dur_pct, 0.025), _quantile(boot_dur_pct, 0.975))
    tps_ci = (
        (_quantile(boot_tps_pct, 0.025), _quantile(boot_tps_pct, 0.975))
        if len(boot_tps_pct) >= 20
        else (None, None)
    )

    mcnemar_p = exact_mcnemar_p_value(b_only_discordant, c_only_discordant)
    b_total_succ = sum(b_p1)
    c_total_succ = sum(c_p1)
    b_tps_val = (sum(b_durs) / b_total_succ) if b_total_succ > 0 else None
    c_tps_val = (sum(c_durs) / c_total_succ) if c_total_succ > 0 else None
    tps_pct = (
        ((c_tps_val - b_tps_val) / b_tps_val) if (b_tps_val and c_tps_val is not None) else None
    )

    b_cps = (sum(b_costs) / b_total_succ) if (b_total_succ > 0 and sum(b_costs) > 0) else None
    c_cps = (sum(c_costs) / c_total_succ) if (c_total_succ > 0 and sum(c_costs) > 0) else None

    # Pareto verdict logic
    quality_regressed = (
        dp1_ci[1] < 0.0
        or dp1_ci[0] < -non_inferiority_margin
        and (mean_c_p1 - mean_b_p1) < -non_inferiority_margin
        or (k_eff > 1 and dpk_ci[1] < 0.0)
    )
    quality_non_inferior = (dp1_ci[0] >= -non_inferiority_margin) and (
        k_eff == 1 or dpk_ci[0] >= -non_inferiority_margin * 1.5
    )
    speed_improved = dur_ci[1] < 0.0 and (wilcoxon_p is not None and wilcoxon_p < 0.05)
    speed_regressed = dur_ci[0] > 0.0 and (wilcoxon_p is not None and wilcoxon_p < 0.05)

    if n_tasks < min_tasks:
        verdict: _st.ParetoVerdict = "insufficient_data"
        summary = f"Need >= {min_tasks} paired tasks for Pareto decision (got {n_tasks})."
    elif quality_regressed:
        verdict = "quality_regressed"
        summary = (
            f"BLOCKED: quality regressed (pass^1 {mean_b_p1 * 100:.1f}% -> {mean_c_p1 * 100:.1f}%, "
            f"95% CI [{dp1_ci[0] * 100:+.1f}pp, {dp1_ci[1] * 100:+.1f}pp])."
        )
    elif speed_regressed:
        verdict = "efficiency_regressed"
        summary = (
            f"REGRESSED: paired latency slowed {hl_ratio_change * 100:+.1f}% "
            f"(95% CI [{dur_ci[0] * 100:+.1f}%, {dur_ci[1] * 100:+.1f}%], Wilcoxon p={wilcoxon_p:.4f})."
        )
    elif quality_non_inferior and speed_improved:
        verdict = "pareto_win"
        summary = (
            f"PARETO WIN: paired latency {hl_ratio_change * 100:+.1f}% "
            f"(95% CI [{dur_ci[0] * 100:+.1f}%, {dur_ci[1] * 100:+.1f}%], Wilcoxon p={wilcoxon_p:.4f}) "
            f"with quality non-inferior (pass^1 {mean_b_p1 * 100:.1f}% -> {mean_c_p1 * 100:.1f}%)."
        )
    else:
        verdict = "neutral"
        summary = (
            f"NEUTRAL: paired latency {hl_ratio_change * 100:+.1f}% "
            f"(95% CI [{dur_ci[0] * 100:+.1f}%, {dur_ci[1] * 100:+.1f}%]), "
            f"pass^1 {mean_b_p1 * 100:.1f}% -> {mean_c_p1 * 100:.1f}%."
        )

    return {
        "verdict": verdict,
        "summary": summary,
        "tasks_evaluated": n_tasks,
        "k_consistency": k_eff,
        "non_inferiority_margin": non_inferiority_margin,
        "quality": {
            "baseline_pass_1": round(mean_b_p1, 4),
            "candidate_pass_1": round(mean_c_p1, 4),
            "delta_pass_1": round(mean_c_p1 - mean_b_p1, 4),
            "delta_pass_1_ci95": [round(dp1_ci[0], 4), round(dp1_ci[1], 4)],
            "baseline_pass_pow_k": round(mean_b_pk, 4),
            "candidate_pass_pow_k": round(mean_c_pk, 4),
            "delta_pass_pow_k_ci95": [round(dpk_ci[0], 4), round(dpk_ci[1], 4)],
            "baseline_pass_at_k": round(mean_b_patk, 4),
            "candidate_pass_at_k": round(mean_c_patk, 4),
            "discordant_tasks": {
                "baseline_only": b_only_discordant,
                "candidate_only": c_only_discordant,
            },
            "mcnemar_exact_p": round(mcnemar_p, 4),
            "non_inferior": quality_non_inferior,
        },
        "efficiency": {
            "hodges_lehmann_duration_pct": round(hl_ratio_change, 4),
            "paired_duration_pct_ci95": [round(dur_ci[0], 4), round(dur_ci[1], 4)],
            "wilcoxon_p": round(wilcoxon_p, 4) if wilcoxon_p is not None else None,
            "baseline_time_per_success_ms": round(b_tps_val, 1) if b_tps_val is not None else None,
            "candidate_time_per_success_ms": round(c_tps_val, 1) if c_tps_val is not None else None,
            "time_per_success_pct": round(tps_pct, 4) if tps_pct is not None else None,
            "time_per_success_pct_ci95": (
                [round(tps_ci[0], 4), round(tps_ci[1], 4)] if tps_ci[0] is not None else None
            ),
            "baseline_cost_per_success_usd": round(b_cps, 4) if b_cps is not None else None,
            "candidate_cost_per_success_usd": round(c_cps, 4) if c_cps is not None else None,
        },
    }


def _fmt_metric_val(val: Optional[float], unit: str) -> str:
    if val is None:
        return "-"
    if unit == "ms":
        return format_duration_ms(int(round(val)))
    if unit == "pct":
        return f"{val * 100:.1f}%"
    if unit == "count":
        return str(int(round(val)))
    return f"{val:.2f}"


def render_insights_markdown(report: _st.TimingInsightsReport) -> str:
    lines = [
        f"# Claude Hub Forensic Optimization Playbooks ({report.window})",
        "",
        f"- **Window**: `{report.start_date or 'all'}` .. `{report.end_date or 'now'}` ({report.timezone}) | provider=`{report.provider or 'all'}`",
        f"- **Scanned**: {report.sessions_scanned} session(s), {report.turns_scanned} turn(s) | Estimated recoverable sum: **{format_duration_ms(report.total_estimated_save_ms)}**",
    ]
    if report.providers_scanned:
        lines.append(f"- **Providers in window**: {', '.join(report.providers_scanned)}")
    lines.append("")

    if report.recency.window_end or report.recency.active_24h_turns:
        lines += _render_recency_markdown(report)

    if not report.playbooks:
        lines.append("No major optimization playbooks triggered in this window.")
        lines += _render_forensic_kpi_markdown(report)
        lines += _render_detail_sections(report)
        return "\n".join(lines) + "\n"

    for pb in report.playbooks:
        active_tag = ""
        if pb.active_24h_occurrences:
            active_tag = (
                f" | **Active 24h**: {pb.active_24h_occurrences} hit(s)"
                f" / {format_duration_ms(pb.active_24h_impact_ms)}"
            )
        lines.extend(
            [
                f"## #{pb.rank} [{pb.priority.upper()}] {pb.title} (`{pb.category}`)",
                f"- **Measured Impact**: {format_duration_ms(pb.impact_ms)} | **Est. Save**: ~{format_duration_ms(pb.estimated_save_ms)} | **Hits**: {pb.occurrence_count}{active_tag}",
            ]
        )
        split = _render_provider_split(pb)
        if split:
            lines.append(f"- **By provider**: {split}")
        if pb.last_seen_at:
            lines.append(f"- **Last seen**: `{pb.last_seen_at}`")
        lines.extend(
            [
                f"- **Why**: {pb.why}",
                f"- **Fix**: {pb.concrete_fix}",
                f"- **Verify**: {pb.verification}",
            ]
        )
        for ev in pb.evidence[:3]:
            lines.append(
                f"  - Evidence: `{ev.session_title[:30]}` ({ev.provider}, `{ev.tab_id[:8]}`) — **{ev.metric}** :: `{ev.snippet[:100]}`"
            )
        lines.append("")

    lines += _render_forensic_kpi_markdown(report)
    lines += _render_detail_sections(report)
    return "\n".join(lines) + "\n"


def render_comparison_markdown(report: _st.TimingComparisonReport) -> str:
    lines = [
        "# Claude Hub Timing Before vs After Verification Report",
        "",
        f"- **Before**: `{report.before.start_date}` .. `{report.before.end_date}` ({report.before.sessions} sessions, {report.before.turns} turns, {format_duration_ms(report.before.agent_active_ms)})",
        f"- **After**: `{report.after.start_date}` .. `{report.after.end_date}` ({report.after.sessions} sessions, {report.after.turns} turns, {format_duration_ms(report.after.agent_active_ms)})",
        f"- **Verdict**: **{report.overall_verdict.upper()}** — {report.summary}",
        f"- **Provider Mix TVD**: `{report.provider_mix_tvd * 100:.1f}pp` (confounded=`{report.confounded}`)",
    ]
    for warn in report.confounding_warnings:
        lines.append(f"- **Warning**: {warn}")
    lines.extend(
        [
            "",
            "## Macro Timing KPIs (Session-Clustered 95% CI)",
            "",
            "| Metric | Before | After | Change | 95% CI | p-val | Verdict |",
            "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for d in report.macro_deltas:
        pct_s = f"{d.pct_change * 100:+.1f}%" if d.pct_change is not None else "-"
        if d.ci_low is not None and d.ci_high is not None:
            if d.stat_method == "session_clustered_log_bootstrap":
                ci_s = f"[{d.ci_low * 100:+.1f}%, {d.ci_high * 100:+.1f}%]"
            elif d.unit == "pct":
                ci_s = f"[{d.ci_low * 100:+.1f}pp, {d.ci_high * 100:+.1f}pp]"
            else:
                ci_s = f"[{d.ci_low:+.2f}, {d.ci_high:+.2f}]"
        else:
            ci_s = "-"
        p_s = f"{d.p_value:.3f}" if d.p_value is not None else "-"
        lines.append(
            f"| {d.label} | {_fmt_metric_val(d.before, d.unit)} | {_fmt_metric_val(d.after, d.unit)} | {pct_s} | {ci_s} | {p_s} | `{d.verdict}` |"
        )
    if report.quality_deltas:
        lines.extend(
            [
                "",
                "## Pareto Quality Guardrails (SQLite Review Outcomes)",
                "",
                "| Metric | Before | After | Delta | 95% CI | Verdict |",
                "| --- | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for d in report.quality_deltas:
            dl_s = f"{d.delta * 100:+.1f}pp" if d.delta is not None else "-"
            ci_s = (
                f"[{d.ci_low * 100:+.1f}pp, {d.ci_high * 100:+.1f}pp]"
                if d.ci_low is not None and d.ci_high is not None
                else "-"
            )
            lines.append(
                f"| {d.label} | {_fmt_metric_val(d.before, d.unit)} | {_fmt_metric_val(d.after, d.unit)} | {dl_s} | {ci_s} | `{d.verdict}` |"
            )
    lines.extend(
        [
            "",
            "## Quick-Win Forensic KPIs",
            "",
            "| Metric | Before | After | Change | Verdict |",
            "| --- | ---: | ---: | ---: | --- |",
        ]
    )
    for d in report.forensic_deltas:
        pct_s = f"{d.pct_change * 100:+.1f}%" if d.pct_change is not None else "-"
        lines.append(
            f"| {d.label} | {_fmt_metric_val(d.before, d.unit)} | {_fmt_metric_val(d.after, d.unit)} | {pct_s} | `{d.verdict}` |"
        )
    return "\n".join(lines) + "\n"


def _compute_delta(
    *,
    key: str,
    label: str,
    unit: str,
    higher_is_better: bool,
    before: Optional[float],
    after: Optional[float],
    sample_sufficient: bool,
    confounded: bool = False,
    neutral_pct_band: float = 0.15,
    min_abs_delta: float = 0.0,
) -> _st.TimingMetricDelta:
    if before is None or after is None:
        return _st.TimingMetricDelta(
            key=key,
            label=label,
            unit=unit,
            higher_is_better=higher_is_better,
            before=before,
            after=after,
            verdict="insufficient_data",
        )
    delta = round(after - before, 4)
    pct = round((after - before) / before, 4) if before > 0 else (0.0 if after == 0 else None)
    if not sample_sufficient:
        verdict: _st.ComparisonVerdict = "insufficient_data"
    elif confounded:
        verdict = "confounded"
    elif (
        delta == 0
        or abs(delta) < min_abs_delta
        or (pct is not None and abs(pct) < neutral_pct_band)
    ):
        verdict = "neutral"
    else:
        is_better = (delta > 0) if higher_is_better else (delta < 0)
        verdict = "improved" if is_better else "regressed"
    return _st.TimingMetricDelta(
        key=key,
        label=label,
        unit=unit,
        higher_is_better=higher_is_better,
        before=round(before, 4),
        after=round(after, 4),
        delta=delta,
        pct_change=pct,
        stat_method="point_diff_guardrailed",
        verdict=verdict,
    )


def compare_timing_windows_sync(
    *,
    days: int = 7,
    before_start: Optional[str] = None,
    before_end: Optional[str] = None,
    after_start: Optional[str] = None,
    after_end: Optional[str] = None,
    provider: Optional[str] = None,
    include_automated: bool = False,
    tz: Optional[str] = None,
    utc_offset_minutes: Optional[int] = None,
    as_of_date: Optional[str] = None,
    min_turns_guardrail: int = 20,
    min_sessions_guardrail: int = 10,
    max_provider_mix_tvd: float = 0.15,
    db_path: Optional[Path] = None,
    precomputed_after: Optional[Tuple[_st.TimingOverviewReport, _st.TimingInsightsReport]] = None,
) -> _st.TimingComparisonReport:
    """Compare two date windows (Before vs After) across macro timing & quick-win forensic KPIs."""
    from .session_timing_forensics import analyze_forensic_insights_sync

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    target_tz, tz_label = resolve_usage_timezone(tz, utc_offset_minutes)
    ref_day = date.fromisoformat(as_of_date) if as_of_date else datetime.now(target_tz).date()
    span = max(1, days)

    a_end = date.fromisoformat(after_end) if after_end else ref_day
    a_start = date.fromisoformat(after_start) if after_start else (a_end - timedelta(days=span - 1))
    b_end = date.fromisoformat(before_end) if before_end else (a_start - timedelta(days=1))
    b_start = (
        date.fromisoformat(before_start) if before_start else (b_end - timedelta(days=span - 1))
    )
    if b_start > b_end:
        raise ValueError(f"before_start ({b_start}) must not be after before_end ({b_end})")
    if a_start > a_end:
        raise ValueError(f"after_start ({a_start}) must not be after after_end ({a_end})")

    ov_before = analyze_timing_overview_sync(
        time_range="all",
        provider=provider,
        include_automated=include_automated,
        tz=tz,
        utc_offset_minutes=utc_offset_minutes,
        start_date=b_start.isoformat(),
        end_date=b_end.isoformat(),
        db_path=db_path,
    )
    ins_before = analyze_forensic_insights_sync(
        time_range="all",
        provider=provider,
        include_automated=include_automated,
        tz=tz,
        utc_offset_minutes=utc_offset_minutes,
        start_date=b_start.isoformat(),
        end_date=b_end.isoformat(),
        db_path=db_path,
    )
    if (
        precomputed_after is not None
        and precomputed_after[0].start_date == a_start.isoformat()
        and precomputed_after[0].end_date == a_end.isoformat()
        and precomputed_after[1].start_date == a_start.isoformat()
        and precomputed_after[1].end_date == a_end.isoformat()
    ):
        ov_after, ins_after = precomputed_after
    else:
        ov_after = analyze_timing_overview_sync(
            time_range="all",
            provider=provider,
            include_automated=include_automated,
            tz=tz,
            utc_offset_minutes=utc_offset_minutes,
            start_date=a_start.isoformat(),
            end_date=a_end.isoformat(),
            db_path=db_path,
        )
        ins_after = analyze_forensic_insights_sync(
            time_range="all",
            provider=provider,
            include_automated=include_automated,
            tz=tz,
            utc_offset_minutes=utc_offset_minutes,
            start_date=a_start.isoformat(),
            end_date=a_end.isoformat(),
            db_path=db_path,
        )

    b_samples = collect_window_turn_samples(
        overview=ov_before,
        start_d=b_start,
        end_d=b_end,
        target_tz=target_tz,
        db_path=db_path,
    )
    a_samples = collect_window_turn_samples(
        overview=ov_after,
        start_d=a_start,
        end_d=a_end,
        target_tz=target_tz,
        db_path=db_path,
    )
    b_tot_p = sum(b_samples.provider_counts.values())
    a_tot_p = sum(a_samples.provider_counts.values())
    b_shares = (
        {k: round(v / b_tot_p, 4) for k, v in b_samples.provider_counts.items()} if b_tot_p else {}
    )
    a_shares = (
        {k: round(v / a_tot_p, 4) for k, v in a_samples.provider_counts.items()} if a_tot_p else {}
    )
    mix_tvd = compute_provider_tvd(b_shares, a_shares)
    confounding_warnings: List[str] = []
    if (
        ov_before.sessions_analyzed < min_sessions_guardrail
        or ov_after.sessions_analyzed < min_sessions_guardrail
    ):
        confounding_warnings.append(
            f"Independent session count below guardrail (min {min_sessions_guardrail}/window): "
            f"before={ov_before.sessions_analyzed}, after={ov_after.sessions_analyzed}."
        )
    confounded = False
    if not provider and mix_tvd > max_provider_mix_tvd:
        confounded = True
        confounding_warnings.append(
            f"Provider mix shifted by TVD={mix_tvd * 100:.1f}pp (> {max_provider_mix_tvd * 100:.0f}pp); "
            "stratify with --provider or use paired offline replay for causal attribution."
        )

    sufficient = (
        ov_before.turns_total >= min_turns_guardrail
        and ov_after.turns_total >= min_turns_guardrail
        and ov_before.sessions_analyzed >= min_sessions_guardrail
        and ov_after.sessions_analyzed >= min_sessions_guardrail
    )

    q_before = load_window_quality_guardrails(
        start_d=b_start, end_d=b_end, target_tz=target_tz, provider=provider, db_path=db_path
    )
    q_after = load_window_quality_guardrails(
        start_d=a_start, end_d=a_end, target_tz=target_tz, provider=provider, db_path=db_path
    )

    macro_deltas = [
        build_clustered_metric_delta(
            key="per_step_active_ms_geom",
            label="Per-Step Active Time (GeoMean)",
            unit="ms",
            higher_is_better=False,
            before_obs=b_samples.per_step_active_ms,
            after_obs=a_samples.per_step_active_ms,
            sample_sufficient=sufficient,
            confounded=confounded,
            log_transform=True,
        ),
        build_clustered_metric_delta(
            key="avg_tools_per_llm_step",
            label="Tools / LLM Step",
            unit="ratio",
            higher_is_better=True,
            before_obs=b_samples.tools_per_step,
            after_obs=a_samples.tools_per_step,
            sample_sufficient=sufficient,
            confounded=confounded,
            log_transform=False,
        ),
        build_clustered_metric_delta(
            key="tool_failure_rate",
            label="Tool Failure Rate",
            unit="pct",
            higher_is_better=False,
            before_obs=b_samples.tool_failure_rate,
            after_obs=a_samples.tool_failure_rate,
            sample_sufficient=sufficient,
            confounded=confounded,
            log_transform=False,
        ),
        build_clustered_metric_delta(
            key="rework_rate",
            label="Turn Rework Share",
            unit="pct",
            higher_is_better=False,
            before_obs=b_samples.rework_rate,
            after_obs=a_samples.rework_rate,
            sample_sufficient=sufficient,
            confounded=confounded,
            log_transform=False,
        ),
        build_clustered_metric_delta(
            key="cache_hit_rate",
            label="Prompt Cache Hit Rate",
            unit="pct",
            higher_is_better=True,
            before_obs=b_samples.cache_hit_rate,
            after_obs=a_samples.cache_hit_rate,
            sample_sufficient=sufficient,
            confounded=confounded,
            log_transform=False,
        ),
    ]

    quality_deltas = [
        two_proportion_rate_delta(
            key="goal_strict_review_pass_rate",
            label="Goal Strict-Review Pass Rate",
            before_pass=q_before.goal_review_pass,
            before_total=q_before.goal_review_pass + q_before.goal_review_block,
            after_pass=q_after.goal_review_pass,
            after_total=q_after.goal_review_pass + q_after.goal_review_block,
        ),
        two_proportion_rate_delta(
            key="task_review_pass_rate",
            label="Workspace Task Review Pass Rate",
            before_pass=q_before.task_review_pass,
            before_total=q_before.task_review_pass + q_before.task_review_fail,
            after_pass=q_after.task_review_pass,
            after_total=q_after.task_review_pass + q_after.task_review_fail,
        ),
    ]

    # Normalize forensic counts per 100 scanned turns where appropriate so different
    # workloads remain comparable across windows.
    b_scale = 100.0 / ins_before.turns_scanned if ins_before.turns_scanned > 0 else 0.0
    a_scale = 100.0 / ins_after.turns_scanned if ins_after.turns_scanned > 0 else 0.0
    forensic_deltas = [
        _compute_delta(
            key="serial_steps_per_100_turns",
            label="[#1] Serial 1-Tool Steps / 100 turns",
            unit="steps/100t",
            higher_is_better=False,
            before=ins_before.kpis.serial_single_steps * b_scale if b_scale else None,
            after=ins_after.kpis.serial_single_steps * a_scale if a_scale else None,
            sample_sufficient=sufficient,
            confounded=confounded,
        ),
        _compute_delta(
            key="sync_polling_ms_per_turn",
            label="[#2] Sync Polling Wait / turn",
            unit="ms",
            higher_is_better=False,
            before=(
                ins_before.kpis.sync_polling_ms / ins_before.turns_scanned
                if ins_before.turns_scanned > 0
                else None
            ),
            after=(
                ins_after.kpis.sync_polling_ms / ins_after.turns_scanned
                if ins_after.turns_scanned > 0
                else None
            ),
            sample_sufficient=sufficient,
            confounded=confounded,
        ),
        _compute_delta(
            key="subagent_task_sunk_ms",
            label="[#3] Monolithic Task Sunk Time",
            unit="ms",
            higher_is_better=False,
            before=float(ins_before.kpis.subagent_task_sunk_ms),
            after=float(ins_after.kpis.subagent_task_sunk_ms),
            sample_sufficient=sufficient,
            confounded=confounded,
        ),
        _compute_delta(
            key="provider_delivery_failures_per_100_turns",
            label="[#4] Provider Delivery/Drop Errors / 100 turns",
            unit="errs/100t",
            higher_is_better=False,
            before=ins_before.kpis.provider_delivery_failures * b_scale if b_scale else None,
            after=ins_after.kpis.provider_delivery_failures * a_scale if a_scale else None,
            sample_sufficient=sufficient,
            confounded=confounded,
        ),
        _compute_delta(
            key="env_path_errors_per_100_turns",
            label="[#5] Env / Path Errors / 100 turns",
            unit="errs/100t",
            higher_is_better=False,
            before=ins_before.kpis.env_path_errors * b_scale if b_scale else None,
            after=ins_after.kpis.env_path_errors * a_scale if a_scale else None,
            sample_sufficient=sufficient,
            confounded=confounded,
            min_abs_delta=1.5,
        ),
        _compute_delta(
            key="search_timeouts",
            label="[#6] Glob/Grep 25s Timeouts",
            unit="count",
            higher_is_better=False,
            before=float(ins_before.kpis.search_timeouts),
            after=float(ins_after.kpis.search_timeouts),
            sample_sufficient=sufficient,
            confounded=confounded,
        ),
        _compute_delta(
            key="maso_js_syntax_errors_per_100_turns",
            label="[#7] MASO JS SyntaxErrors / 100 turns",
            unit="errs/100t",
            higher_is_better=False,
            before=ins_before.kpis.maso_js_syntax_errors * b_scale if b_scale else None,
            after=ins_after.kpis.maso_js_syntax_errors * a_scale if a_scale else None,
            sample_sufficient=sufficient,
            confounded=confounded,
        ),
    ]

    qual_reg = sum(1 for d in quality_deltas if d.verdict == "regressed")
    macro_imp = sum(1 for d in macro_deltas if d.verdict == "improved")
    macro_reg = sum(1 for d in macro_deltas if d.verdict == "regressed")
    if not sufficient:
        overall: _st.ComparisonVerdict = "insufficient_data"
        summary = (
            f"Sample guardrail triggered (min {min_sessions_guardrail} sessions & "
            f"{min_turns_guardrail} turns/window): "
            f"before={ov_before.sessions_analyzed}s/{ov_before.turns_total}t, "
            f"after={ov_after.sessions_analyzed}s/{ov_after.turns_total}t."
        )
    elif confounded:
        overall = "confounded"
        summary = (
            f"Confounded by provider mix shift (TVD={mix_tvd * 100:.1f}pp > "
            f"{max_provider_mix_tvd * 100:.0f}pp). Re-run stratified by --provider or use paired replay."
        )
    elif qual_reg > 0:
        overall = "regressed"
        summary = f"Pareto quality guardrail tripped: {qual_reg} quality metric(s) regressed (95% CI < 0)."
    elif macro_imp > 0 and macro_reg == 0:
        overall = "improved"
        summary = (
            f"Statistically significant improvement on {macro_imp} session-clustered KPI(s) "
            "(95% CI excludes 0, quality non-inferior)."
        )
    elif macro_reg > 0:
        overall = "regressed"
        summary = (
            f"Statistically significant regression on {macro_reg} session-clustered KPI(s) "
            f"({macro_imp} improved)."
        )
    else:
        overall = "neutral"
        summary = "No statistically significant shift (95% session-clustered CI spans 0)."

    return _st.TimingComparisonReport(
        generated_at=now_iso,
        timezone=tz_label,
        provider=provider,
        include_automated=include_automated,
        min_turns_guardrail=min_turns_guardrail,
        min_sessions_guardrail=min_sessions_guardrail,
        sample_sufficient=sufficient,
        provider_mix_tvd=mix_tvd,
        confounded=confounded,
        confounding_warnings=confounding_warnings,
        overall_verdict=overall,
        summary=summary,
        before=_st.TimingComparisonWindowMeta(
            label="Before",
            start_date=b_start.isoformat(),
            end_date=b_end.isoformat(),
            sessions=ov_before.sessions_analyzed,
            turns=ov_before.turns_total,
            agent_active_ms=ov_before.phases.agent_active_ms,
            provider_shares=b_shares,
            quality=q_before,
        ),
        after=_st.TimingComparisonWindowMeta(
            label="After",
            start_date=a_start.isoformat(),
            end_date=a_end.isoformat(),
            sessions=ov_after.sessions_analyzed,
            turns=ov_after.turns_total,
            agent_active_ms=ov_after.phases.agent_active_ms,
            provider_shares=a_shares,
            quality=q_after,
        ),
        macro_deltas=macro_deltas,
        quality_deltas=quality_deltas,
        forensic_deltas=forensic_deltas,
    )


async def read_timing_comparison(**kwargs: Any) -> _st.TimingComparisonReport:
    """Async wrapper for FastAPI routes."""
    return await asyncio.to_thread(compare_timing_windows_sync, **kwargs)
