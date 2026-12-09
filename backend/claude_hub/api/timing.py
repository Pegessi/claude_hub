"""Read-only Agent execution timing and system bottleneck analytics endpoints.

All computations execute out-of-process in a ``nice -n 19`` child Python worker
(``session_timing_worker``) backed by persistent Stale-While-Revalidate (SWR)
disk snapshots, single-pass ``/api/timing/bundle`` coalescing, ``Semaphore(1)``
concurrency cap, and owner-scoped ``proc.kill()`` on client disconnect so
``uvicorn``'s Global Interpreter Lock (GIL) and interactive Chat streams are
never contended.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Type

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel
from pydantic.fields import FieldInfo

from ..auth.dependencies import get_current_user
from ..models import (
    SessionTimingReport,
    TaskTimingReport,
    TimingBundleReport,
    TimingComparisonReport,
    TimingInsightsReport,
    TimingOverviewReport,
    User,
)
from ..services.analytics_swr_cache import (
    TIMING_TTL_S,
    get_or_compute_swr,
    run_standard_timing_bundle_compute,
    swr_cache_enabled,
    timing_bundle_key,
    timing_compare_key,
    timing_insights_key,
    timing_overview_key,
)
from ..services.session_timing_bundle import range_for_compare_days
from ..services.session_timing_worker import (
    IsolatedWorkerError,
    run_isolated_analytics_job,
)
from ..services.token_usage_helpers import (
    normalize_time_range,
    resolve_reference_today,
    resolve_usage_timezone,
)

router = APIRouter(prefix="/api/timing", tags=["timing"])


def _unwrap_param(value: Any) -> Any:
    return value.default if isinstance(value, FieldInfo) else value


def _norm_opt_lower(val: Optional[str]) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip().lower()
    return s or None


class _PreSerializedJSONResponse(JSONResponse):
    def __init__(self, body: bytes, **kwargs: Any) -> None:
        self._raw_body = body
        super().__init__(content=None, **kwargs)

    def render(self, content: Any) -> bytes:
        return self._raw_body


def _format_worker_output(
    body: bytes,
    *,
    output_format: str,
    fast_json: bool,
    model_cls: Type[BaseModel],
) -> Any:
    if output_format == "markdown":
        return PlainTextResponse(body.decode("utf-8"), media_type="text/markdown")
    if fast_json is True:
        return _PreSerializedJSONResponse(body)
    return model_cls.model_validate_json(body)


async def _dispatch_timing_worker(
    op: str,
    params: Dict[str, Any],
    *,
    model_cls: Type[BaseModel],
    swr_key: Optional[str] = None,
    swr_group_key: Optional[str] = None,
    swr_local_date: Optional[str] = None,
    swr_compute_fn: Optional[Callable[[bool], Any]] = None,
    as_of_date: Optional[str] = None,
    refresh: bool = False,
    output_format: str = "json",
    fast_json: bool = True,
    timeout_s: float = 60.0,
) -> Any:
    worker_params = dict(params)
    worker_params["output_format"] = output_format

    if (
        swr_key is not None
        and swr_local_date is not None
        and swr_cache_enabled(as_of_date=as_of_date)
    ):
        grp = swr_group_key or swr_key

        async def _default_compute(force: bool) -> Dict[str, bytes]:
            raw = await run_isolated_analytics_job(
                op,
                worker_params,
                domain="timing",
                coalesce=not force,
                timeout_s=timeout_s,
            )
            return {swr_key: raw}

        try:
            body = await get_or_compute_swr(
                cache_key=swr_key,
                group_key=grp,
                ttl_s=TIMING_TTL_S,
                local_date=swr_local_date,
                refresh=refresh,
                compute_fn=swr_compute_fn or _default_compute,
            )
        except IsolatedWorkerError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        return _format_worker_output(
            body, output_format=output_format, fast_json=fast_json, model_cls=model_cls
        )

    try:
        body = await run_isolated_analytics_job(
            op,
            worker_params,
            domain="timing",
            coalesce=not refresh,
            timeout_s=timeout_s,
        )
    except IsolatedWorkerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    return _format_worker_output(
        body, output_format=output_format, fast_json=fast_json, model_cls=model_cls
    )


@router.get("/bundle", response_model=TimingBundleReport)
async def get_timing_bundle(
    time_range: Optional[str] = Query(
        "7d", description="Time range filter: today, 7d, 30d, or all."
    ),
    range_alias: Optional[str] = Query(
        None, alias="range", description="Alias for time_range (today, 7d, 30d, all)."
    ),
    workspace_id: Optional[str] = Query(None, description="Filter by Workspace ID."),
    provider: Optional[str] = Query(
        None, description="Filter by provider (maso, codex, cursor, claude, antigravity)."
    ),
    origin: Optional[str] = Query(
        None, description="Filter by turn origin (web, feishu, goal, ...)."
    ),
    include_archived: bool = Query(True, description="Include archived Chats."),
    include_automated: bool = Query(
        False, description="Include automated/scheduled/goal/workspace-triggered turns."
    ),
    idle_threshold_seconds: int = Query(1800, ge=60, le=86400),
    max_sessions: int = Query(200, ge=1, le=1000),
    min_turns_guardrail: int = Query(20, ge=1, le=500),
    include_compare: bool = Query(True, description="Include matched comparison report."),
    tz: Optional[str] = Query(None, description="IANA timezone name (e.g. Asia/Shanghai)."),
    utc_offset_minutes: Optional[int] = Query(None, description="Client UTC offset in minutes."),
    as_of_date: Optional[str] = Query(None, description="Optional YYYY-MM-DD reference date."),
    refresh: bool = Query(
        False, description="Force blocking recomputation bypassing SWR snapshot."
    ),
    output_format: str = Query("json", alias="format", pattern="^(json|markdown)$"),
    current_user: User = Depends(get_current_user),
    fast_json: bool = Depends(lambda: True),
) -> Any:
    """Return single-pass overview, forensic insights, and comparison bundle for the UI panel."""
    _ = current_user
    time_range = _unwrap_param(time_range)
    range_alias = _unwrap_param(range_alias)
    workspace_id = _unwrap_param(workspace_id)
    provider = _unwrap_param(provider)
    origin = _unwrap_param(origin)
    include_archived = bool(_unwrap_param(include_archived))
    include_automated = bool(_unwrap_param(include_automated))
    idle_threshold_seconds = int(_unwrap_param(idle_threshold_seconds))
    max_sessions = int(_unwrap_param(max_sessions))
    min_turns_guardrail = int(_unwrap_param(min_turns_guardrail))
    include_compare = bool(_unwrap_param(include_compare))
    tz = _unwrap_param(tz)
    utc_offset_minutes = _unwrap_param(utc_offset_minutes)
    as_of_date = _unwrap_param(as_of_date)
    refresh = bool(_unwrap_param(refresh))
    output_format = str(_unwrap_param(output_format))

    eff_range = range_alias or time_range
    norm_range = normalize_time_range(eff_range or "7d")
    prov_norm = _norm_opt_lower(provider)
    orig_norm = _norm_opt_lower(origin)
    target_tz, tz_label = resolve_usage_timezone(tz, utc_offset_minutes)
    today_iso = resolve_reference_today(target_tz, as_of_date).isoformat()

    is_standard = (
        output_format == "json"
        and workspace_id is None
        and orig_norm is None
        and include_archived is True
        and idle_threshold_seconds == 1800
        and max_sessions == 200
        and min_turns_guardrail == 20
        and include_compare is True
    )
    b_key = (
        timing_bundle_key(
            norm_range=norm_range,
            provider_norm=prov_norm,
            include_automated=include_automated,
            tz_label=tz_label,
        )
        if is_standard
        else None
    )
    return await _dispatch_timing_worker(
        "timing_bundle",
        {
            "time_range": norm_range,
            "workspace_id": workspace_id,
            "provider": provider,
            "origin": origin,
            "include_archived": include_archived,
            "include_automated": include_automated,
            "idle_threshold_seconds": idle_threshold_seconds,
            "max_sessions": max_sessions,
            "min_turns_guardrail": min_turns_guardrail,
            "include_compare": include_compare,
            "tz": tz,
            "utc_offset_minutes": utc_offset_minutes,
            "as_of_date": as_of_date,
        },
        model_cls=TimingBundleReport,
        swr_key=b_key,
        swr_group_key=b_key,
        swr_local_date=today_iso,
        swr_compute_fn=(
            (
                lambda force: run_standard_timing_bundle_compute(
                    norm_range=norm_range,
                    provider=provider,
                    provider_norm=prov_norm,
                    include_automated=include_automated,
                    tz=tz,
                    utc_offset_minutes=utc_offset_minutes,
                    tz_label=tz_label,
                    force_refresh=force,
                )
            )
            if is_standard
            else None
        ),
        as_of_date=as_of_date,
        refresh=refresh,
        output_format=output_format,
        fast_json=fast_json is True,
        timeout_s=90.0,
    )


@router.get("/overview", response_model=TimingOverviewReport)
async def get_timing_overview(
    time_range: Optional[str] = Query(
        "7d", description="Time range filter: today, 7d, 30d, or all."
    ),
    range_alias: Optional[str] = Query(
        None, alias="range", description="Alias for time_range (today, 7d, 30d, all)."
    ),
    workspace_id: Optional[str] = Query(None, description="Filter by Workspace ID."),
    provider: Optional[str] = Query(
        None, description="Filter by provider (maso, codex, cursor, claude, antigravity)."
    ),
    origin: Optional[str] = Query(
        None, description="Filter by turn origin (web, feishu, goal, ...)."
    ),
    include_archived: bool = Query(True, description="Include archived Chats."),
    include_automated: bool = Query(
        False, description="Include automated/scheduled/goal/workspace-triggered turns."
    ),
    idle_threshold_seconds: int = Query(
        1800,
        ge=60,
        le=86400,
        description="Inter-turn gap threshold separating active vs idle boundaries.",
    ),
    max_sessions: int = Query(
        200, ge=1, le=1000, description="Maximum recent sessions to analyze."
    ),
    tz: Optional[str] = Query(None, description="IANA timezone name (e.g. Asia/Shanghai)."),
    utc_offset_minutes: Optional[int] = Query(None, description="Client UTC offset in minutes."),
    as_of_date: Optional[str] = Query(None, description="Optional YYYY-MM-DD reference date."),
    refresh: bool = Query(
        False, description="Force blocking recomputation bypassing SWR snapshot."
    ),
    output_format: str = Query("json", alias="format", pattern="^(json|markdown)$"),
    current_user: User = Depends(get_current_user),
    fast_json: bool = Depends(lambda: True),
) -> Any:
    """Return aggregated Agent execution timing and system bottleneck analysis."""
    _ = current_user
    time_range = _unwrap_param(time_range)
    range_alias = _unwrap_param(range_alias)
    workspace_id = _unwrap_param(workspace_id)
    provider = _unwrap_param(provider)
    origin = _unwrap_param(origin)
    include_archived = bool(_unwrap_param(include_archived))
    include_automated = bool(_unwrap_param(include_automated))
    idle_threshold_seconds = int(_unwrap_param(idle_threshold_seconds))
    max_sessions = int(_unwrap_param(max_sessions))
    tz = _unwrap_param(tz)
    utc_offset_minutes = _unwrap_param(utc_offset_minutes)
    as_of_date = _unwrap_param(as_of_date)
    refresh = bool(_unwrap_param(refresh))
    output_format = str(_unwrap_param(output_format))

    eff_range = range_alias or time_range
    norm_range = normalize_time_range(eff_range or "7d")
    prov_norm = _norm_opt_lower(provider)
    orig_norm = _norm_opt_lower(origin)
    target_tz, tz_label = resolve_usage_timezone(tz, utc_offset_minutes)
    today_iso = resolve_reference_today(target_tz, as_of_date).isoformat()

    ov_key = timing_overview_key(
        output_format=output_format,
        norm_range=norm_range,
        workspace_id=workspace_id,
        provider_norm=prov_norm,
        origin_norm=orig_norm,
        include_archived=include_archived,
        include_automated=include_automated,
        idle_threshold_seconds=idle_threshold_seconds,
        max_sessions=max_sessions,
        tz_label=tz_label,
    )
    share_bundle = (
        output_format == "json"
        and workspace_id is None
        and orig_norm is None
        and include_archived is True
        and idle_threshold_seconds == 1800
        and max_sessions == 200
    )
    b_grp = (
        timing_bundle_key(
            norm_range=norm_range,
            provider_norm=prov_norm,
            include_automated=include_automated,
            tz_label=tz_label,
        )
        if share_bundle
        else ov_key
    )
    return await _dispatch_timing_worker(
        "timing_overview",
        {
            "time_range": eff_range,
            "workspace_id": workspace_id,
            "provider": provider,
            "origin": origin,
            "include_archived": include_archived,
            "include_automated": include_automated,
            "idle_threshold_seconds": idle_threshold_seconds,
            "max_sessions": max_sessions,
            "tz": tz,
            "utc_offset_minutes": utc_offset_minutes,
            "as_of_date": as_of_date,
        },
        model_cls=TimingOverviewReport,
        swr_key=ov_key,
        swr_group_key=b_grp,
        swr_local_date=today_iso,
        swr_compute_fn=(
            (
                lambda force: run_standard_timing_bundle_compute(
                    norm_range=norm_range,
                    provider=provider,
                    provider_norm=prov_norm,
                    include_automated=include_automated,
                    tz=tz,
                    utc_offset_minutes=utc_offset_minutes,
                    tz_label=tz_label,
                    force_refresh=force,
                )
            )
            if share_bundle
            else None
        ),
        as_of_date=as_of_date,
        refresh=refresh,
        output_format=output_format,
        fast_json=fast_json is True,
    )


@router.get("/sessions/{session_or_tab_id}", response_model=SessionTimingReport)
async def get_session_timing(
    session_or_tab_id: str,
    idle_threshold_seconds: int = Query(1800, ge=60, le=86400),
    include_children: bool = Query(True, description="Include linked Hub child subagent rollups."),
    output_format: str = Query("json", alias="format", pattern="^(json|markdown)$"),
    current_user: User = Depends(get_current_user),
    fast_json: bool = Depends(lambda: True),
) -> Any:
    """Return full timing and bottleneck analysis for one Chat tab or ManagedSession."""
    _ = current_user
    idle_threshold_seconds = int(_unwrap_param(idle_threshold_seconds))
    include_children = bool(_unwrap_param(include_children))
    output_format = str(_unwrap_param(output_format))
    return await _dispatch_timing_worker(
        "timing_session",
        {
            "session_or_tab_id": session_or_tab_id,
            "idle_threshold_seconds": idle_threshold_seconds,
            "include_children": include_children,
        },
        model_cls=SessionTimingReport,
        output_format=output_format,
        fast_json=fast_json is True,
    )


@router.get("/tasks/{task_id}", response_model=TaskTimingReport)
async def get_task_timing(
    task_id: str,
    idle_threshold_seconds: int = Query(1800, ge=60, le=86400),
    output_format: str = Query("json", alias="format", pattern="^(json|markdown)$"),
    current_user: User = Depends(get_current_user),
    fast_json: bool = Depends(lambda: True),
) -> Any:
    """Return timing and bottleneck analysis for one Workspace Task."""
    _ = current_user
    idle_threshold_seconds = int(_unwrap_param(idle_threshold_seconds))
    output_format = str(_unwrap_param(output_format))
    return await _dispatch_timing_worker(
        "timing_task",
        {
            "task_id": task_id,
            "idle_threshold_seconds": idle_threshold_seconds,
        },
        model_cls=TaskTimingReport,
        output_format=output_format,
        fast_json=fast_json is True,
    )


@router.get("/insights", response_model=TimingInsightsReport)
async def get_timing_insights(
    time_range: Optional[str] = Query("7d", description="Time range: today, 7d, 30d, or all."),
    range_alias: Optional[str] = Query(None, alias="range"),
    provider: Optional[str] = Query(None),
    include_automated: bool = Query(False),
    tz: Optional[str] = Query(None),
    utc_offset_minutes: Optional[int] = Query(None),
    as_of_date: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    refresh: bool = Query(
        False, description="Force blocking recomputation bypassing SWR snapshot."
    ),
    output_format: str = Query("json", alias="format", pattern="^(json|markdown)$"),
    current_user: User = Depends(get_current_user),
    fast_json: bool = Depends(lambda: True),
) -> Any:
    """Return payload-level forensic root causes and concrete optimization playbooks."""
    _ = current_user
    time_range = _unwrap_param(time_range)
    range_alias = _unwrap_param(range_alias)
    provider = _unwrap_param(provider)
    include_automated = bool(_unwrap_param(include_automated))
    tz = _unwrap_param(tz)
    utc_offset_minutes = _unwrap_param(utc_offset_minutes)
    as_of_date = _unwrap_param(as_of_date)
    start_date = _unwrap_param(start_date)
    end_date = _unwrap_param(end_date)
    refresh = bool(_unwrap_param(refresh))
    output_format = str(_unwrap_param(output_format))

    eff_range = range_alias or time_range
    norm_range = normalize_time_range(eff_range or "7d")
    prov_norm = _norm_opt_lower(provider)
    target_tz, tz_label = resolve_usage_timezone(tz, utc_offset_minutes)
    today_iso = resolve_reference_today(target_tz, as_of_date).isoformat()

    ins_key = timing_insights_key(
        output_format=output_format,
        norm_range=norm_range,
        provider_norm=prov_norm,
        include_automated=include_automated,
        tz_label=tz_label,
        start_date=start_date,
        end_date=end_date,
    )
    share_bundle = output_format == "json" and start_date is None and end_date is None
    b_grp = (
        timing_bundle_key(
            norm_range=norm_range,
            provider_norm=prov_norm,
            include_automated=include_automated,
            tz_label=tz_label,
        )
        if share_bundle
        else ins_key
    )
    return await _dispatch_timing_worker(
        "timing_insights",
        {
            "time_range": eff_range,
            "provider": provider,
            "include_automated": include_automated,
            "tz": tz,
            "utc_offset_minutes": utc_offset_minutes,
            "as_of_date": as_of_date,
            "start_date": start_date,
            "end_date": end_date,
        },
        model_cls=TimingInsightsReport,
        swr_key=ins_key,
        swr_group_key=b_grp,
        swr_local_date=today_iso,
        swr_compute_fn=(
            (
                lambda force: run_standard_timing_bundle_compute(
                    norm_range=norm_range,
                    provider=provider,
                    provider_norm=prov_norm,
                    include_automated=include_automated,
                    tz=tz,
                    utc_offset_minutes=utc_offset_minutes,
                    tz_label=tz_label,
                    force_refresh=force,
                )
            )
            if share_bundle
            else None
        ),
        as_of_date=as_of_date,
        refresh=refresh,
        output_format=output_format,
        fast_json=fast_json is True,
    )


@router.get("/compare", response_model=TimingComparisonReport)
async def get_timing_compare(
    days: int = Query(7, ge=1, le=90, description="Window size in days when dates are omitted."),
    before_start: Optional[str] = Query(None, description="Before start YYYY-MM-DD."),
    before_end: Optional[str] = Query(None, description="Before end YYYY-MM-DD."),
    after_start: Optional[str] = Query(None, description="After start YYYY-MM-DD."),
    after_end: Optional[str] = Query(None, description="After end YYYY-MM-DD."),
    provider: Optional[str] = Query(None),
    include_automated: bool = Query(False),
    tz: Optional[str] = Query(None),
    utc_offset_minutes: Optional[int] = Query(None),
    as_of_date: Optional[str] = Query(None),
    min_turns_guardrail: int = Query(20, ge=1, le=500),
    refresh: bool = Query(
        False, description="Force blocking recomputation bypassing SWR snapshot."
    ),
    output_format: str = Query("json", alias="format", pattern="^(json|markdown)$"),
    current_user: User = Depends(get_current_user),
    fast_json: bool = Depends(lambda: True),
) -> Any:
    """Compare Before vs After windows across macro timing and quick-win forensic KPIs."""
    _ = current_user
    days = int(_unwrap_param(days))
    before_start = _unwrap_param(before_start)
    before_end = _unwrap_param(before_end)
    after_start = _unwrap_param(after_start)
    after_end = _unwrap_param(after_end)
    provider = _unwrap_param(provider)
    include_automated = bool(_unwrap_param(include_automated))
    tz = _unwrap_param(tz)
    utc_offset_minutes = _unwrap_param(utc_offset_minutes)
    as_of_date = _unwrap_param(as_of_date)
    min_turns_guardrail = int(_unwrap_param(min_turns_guardrail))
    refresh = bool(_unwrap_param(refresh))
    output_format = str(_unwrap_param(output_format))

    prov_norm = _norm_opt_lower(provider)
    target_tz, tz_label = resolve_usage_timezone(tz, utc_offset_minutes)
    today_iso = resolve_reference_today(target_tz, as_of_date).isoformat()

    cmp_key = timing_compare_key(
        output_format=output_format,
        days=days,
        before_start=before_start,
        before_end=before_end,
        after_start=after_start,
        after_end=after_end,
        provider_norm=prov_norm,
        include_automated=include_automated,
        tz_label=tz_label,
        min_turns_guardrail=min_turns_guardrail,
    )
    matched_range = range_for_compare_days(days)
    share_bundle = (
        output_format == "json"
        and matched_range is not None
        and before_start is None
        and before_end is None
        and after_start is None
        and after_end is None
        and min_turns_guardrail == 20
    )
    b_grp = (
        timing_bundle_key(
            norm_range=matched_range,
            provider_norm=prov_norm,
            include_automated=include_automated,
            tz_label=tz_label,
        )
        if (share_bundle and matched_range is not None)
        else cmp_key
    )
    return await _dispatch_timing_worker(
        "timing_compare",
        {
            "days": days,
            "before_start": before_start,
            "before_end": before_end,
            "after_start": after_start,
            "after_end": after_end,
            "provider": provider,
            "include_automated": include_automated,
            "tz": tz,
            "utc_offset_minutes": utc_offset_minutes,
            "as_of_date": as_of_date,
            "min_turns_guardrail": min_turns_guardrail,
        },
        model_cls=TimingComparisonReport,
        swr_key=cmp_key,
        swr_group_key=b_grp,
        swr_local_date=today_iso,
        swr_compute_fn=(
            (
                lambda force: run_standard_timing_bundle_compute(
                    norm_range=matched_range,
                    provider=provider,
                    provider_norm=prov_norm,
                    include_automated=include_automated,
                    tz=tz,
                    utc_offset_minutes=utc_offset_minutes,
                    tz_label=tz_label,
                    force_refresh=force,
                )
            )
            if (share_bundle and matched_range is not None)
            else None
        ),
        as_of_date=as_of_date,
        refresh=refresh,
        output_format=output_format,
        fast_json=fast_json is True,
    )
