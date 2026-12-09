"""Read-only Agent execution timing and system bottleneck analytics endpoints.

All computations execute out-of-process in a ``nice -n 19`` child Python worker
(``session_timing_worker``) with single-flight coalescing, ``Semaphore(1)``
concurrency cap, and owner-scoped ``proc.kill()`` on client disconnect so
``uvicorn``'s Global Interpreter Lock (GIL) and interactive Chat streams are
never contended.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional, Tuple, Type

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel
from pydantic.fields import FieldInfo

from ..auth.dependencies import get_current_user
from ..models import (
    SessionTimingReport,
    TaskTimingReport,
    TimingComparisonReport,
    TimingInsightsReport,
    TimingOverviewReport,
    User,
)
from ..services.runtime_isolation import resolve_runtime_home, resolve_state_root
from ..services.session_timing_worker import (
    IsolatedWorkerError,
    run_isolated_analytics_job,
)

router = APIRouter(prefix="/api/timing", tags=["timing"])

_CACHE_TTL_S = 180.0
_MAX_CACHE_ENTRIES = 48
_TIMING_BYTES_CACHE: Dict[Tuple[Any, ...], Tuple[float, bytes]] = {}


def _unwrap_param(value: Any) -> Any:
    return value.default if isinstance(value, FieldInfo) else value


class _PreSerializedJSONResponse(JSONResponse):
    def __init__(self, body: bytes, **kwargs: Any) -> None:
        self._raw_body = body
        super().__init__(content=None, **kwargs)

    def render(self, content: Any) -> bytes:
        return self._raw_body


def _cache_scope() -> Tuple[str, str]:
    return (str(resolve_runtime_home()), str(resolve_state_root()))


def _cache_get(key: Tuple[Any, ...], *, refresh: bool) -> Optional[bytes]:
    if refresh or os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    hit = _TIMING_BYTES_CACHE.get(key)
    if hit is not None and (time.monotonic() - hit[0]) < _CACHE_TTL_S:
        return hit[1]
    return None


def _cache_put(key: Tuple[Any, ...], body: bytes) -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if len(_TIMING_BYTES_CACHE) >= _MAX_CACHE_ENTRIES:
        oldest_key = min(_TIMING_BYTES_CACHE, key=lambda k: _TIMING_BYTES_CACHE[k][0])
        _TIMING_BYTES_CACHE.pop(oldest_key, None)
    _TIMING_BYTES_CACHE[key] = (time.monotonic(), body)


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
    cache_key: Optional[Tuple[Any, ...]] = None,
    refresh: bool = False,
    output_format: str = "json",
    fast_json: bool = True,
) -> Any:
    if cache_key is not None:
        hit = _cache_get(cache_key, refresh=refresh)
        if hit is not None:
            return _format_worker_output(
                hit, output_format=output_format, fast_json=fast_json, model_cls=model_cls
            )

    worker_params = dict(params)
    worker_params["output_format"] = output_format
    try:
        body = await run_isolated_analytics_job(
            op,
            worker_params,
            domain="timing",
            coalesce=not refresh,
            timeout_s=60.0,
        )
    except IsolatedWorkerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    if cache_key is not None:
        _cache_put(cache_key, body)

    return _format_worker_output(
        body, output_format=output_format, fast_json=fast_json, model_cls=model_cls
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
    refresh: bool = Query(False, description="Bypass short-lived read cache."),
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
    cache_key = (
        "overview",
        *_cache_scope(),
        output_format,
        eff_range,
        workspace_id,
        provider,
        origin,
        include_archived,
        include_automated,
        idle_threshold_seconds,
        max_sessions,
        tz,
        utc_offset_minutes,
        as_of_date,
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
        cache_key=cache_key,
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
    refresh: bool = Query(False, description="Bypass short-lived read cache."),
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
    cache_key = (
        "insights",
        *_cache_scope(),
        output_format,
        eff_range,
        provider,
        include_automated,
        tz,
        utc_offset_minutes,
        as_of_date,
        start_date,
        end_date,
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
        cache_key=cache_key,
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
    refresh: bool = Query(False, description="Bypass short-lived read cache."),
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

    cache_key = (
        "compare",
        *_cache_scope(),
        output_format,
        days,
        before_start,
        before_end,
        after_start,
        after_end,
        provider,
        include_automated,
        tz,
        utc_offset_minutes,
        as_of_date,
        min_turns_guardrail,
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
        cache_key=cache_key,
        refresh=refresh,
        output_format=output_format,
        fast_json=fast_json is True,
    )
