"""Single-pass Execution Efficiency bundle combining overview, forensic insights, and comparison.

Eliminates the 3-way ``Semaphore(1)`` subprocess queue and duplicate After-window scans
when opening or switching windows (``today`` / ``7d`` / ``30d`` / ``all``) in the
Execution Efficiency panel.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from ..models.schema_domains import session_timing as _st
from .session_timing import analyze_timing_overview_sync
from .session_timing_diagnosis import render_overview_markdown
from .session_timing_forensics import (
    analyze_forensic_insights_sync,
    compare_timing_windows_sync,
    render_comparison_markdown,
    render_insights_markdown,
)
from .session_timing_rollup import bundle_stream_index_scope
from .token_usage_helpers import normalize_time_range

_RANGE_TO_COMPARE_DAYS = {
    "today": 1,
    "7d": 7,
    "30d": 30,
}

_COMPARE_DAYS_TO_RANGE: dict[int, _st.TimingTimeRange] = {
    1: "today",
    7: "7d",
    30: "30d",
}


def compare_days_for_range(time_range: Optional[str]) -> Optional[int]:
    """Return the matched comparison span in days for a standard time range, or None for 'all'."""
    norm = normalize_time_range(time_range or "7d")
    return _RANGE_TO_COMPARE_DAYS.get(norm)


def range_for_compare_days(days: int) -> Optional[_st.TimingTimeRange]:
    """Map standard comparison window days (1, 7, 30) back to a standard time range."""
    return _COMPARE_DAYS_TO_RANGE.get(days)


def analyze_timing_bundle_sync(
    *,
    time_range: Optional[str] = "7d",
    workspace_id: Optional[str] = None,
    provider: Optional[str] = None,
    origin: Optional[str] = None,
    include_archived: bool = True,
    include_automated: bool = False,
    idle_threshold_seconds: int = 1800,
    max_sessions: int = 200,
    min_turns_guardrail: int = 20,
    include_compare: bool = True,
    tz: Optional[str] = None,
    utc_offset_minutes: Optional[int] = None,
    as_of_date: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> _st.TimingBundleReport:
    """Compute overview, forensic insights, and before/after comparison in a single worker pass."""
    norm_range = normalize_time_range(time_range or "7d")
    cmp_days = compare_days_for_range(norm_range) if include_compare else None

    with bundle_stream_index_scope():
        overview = analyze_timing_overview_sync(
            time_range=norm_range,
            workspace_id=workspace_id,
            provider=provider,
            origin=origin,
            include_archived=include_archived,
            include_automated=include_automated,
            idle_threshold_seconds=idle_threshold_seconds,
            max_sessions=max_sessions,
            tz=tz,
            utc_offset_minutes=utc_offset_minutes,
            as_of_date=as_of_date,
            db_path=db_path,
        )
        insights = analyze_forensic_insights_sync(
            time_range=norm_range,
            provider=provider,
            include_automated=include_automated,
            tz=tz,
            utc_offset_minutes=utc_offset_minutes,
            as_of_date=as_of_date,
            max_sessions=max_sessions,
            db_path=db_path,
        )
        compare: Optional[_st.TimingComparisonReport] = None
        if cmp_days is not None:
            can_reuse_after = (
                workspace_id is None
                and origin is None
                and include_archived is True
                and idle_threshold_seconds == 1800
                and max_sessions == 200
            )
            compare = compare_timing_windows_sync(
                days=cmp_days,
                provider=provider,
                include_automated=include_automated,
                tz=tz,
                utc_offset_minutes=utc_offset_minutes,
                as_of_date=as_of_date,
                min_turns_guardrail=min_turns_guardrail,
                db_path=db_path,
                precomputed_after=(overview, insights) if can_reuse_after else None,
            )

    return _st.TimingBundleReport(
        generated_at=overview.generated_at,
        time_range=norm_range,
        overview=overview,
        insights=insights,
        compare=compare,
    )


def render_bundle_markdown(bundle: _st.TimingBundleReport) -> str:
    """Render a combined markdown report for CLI or diagnostic export."""
    parts = [
        render_overview_markdown(bundle.overview),
        render_insights_markdown(bundle.insights),
    ]
    if bundle.compare is not None:
        parts.append(render_comparison_markdown(bundle.compare))
    return "\n---\n\n".join(parts)
