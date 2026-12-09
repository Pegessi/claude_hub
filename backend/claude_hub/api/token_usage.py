"""Read-only token-usage aggregation endpoint across Chats, Tasks, models, child agents, and daily windows."""

import asyncio
import os
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic.fields import FieldInfo

from ..auth.dependencies import get_current_user
from ..models import TokenUsageResponse, User
from ..services.analytics_swr_cache import (
    TOKEN_USAGE_TTL_S,
    get_or_compute_swr,
    run_standard_token_usage_compute,
    swr_cache_enabled,
    token_usage_group_key,
    token_usage_key_for_range,
)
from ..services.runtime_isolation import resolve_runtime_home, resolve_state_root
from ..services.session_timing_worker import (
    IsolatedWorkerError,
    run_isolated_analytics_job,
)
from ..services.token_usage import read_token_usage
from ..services.token_usage_helpers import (
    normalize_time_range,
    resolve_reference_today,
    resolve_usage_timezone,
)

router = APIRouter(prefix="/api/token-usage", tags=["token-usage"])
_INFLIGHT_REQUESTS: Dict[Tuple[Any, ...], asyncio.Task[TokenUsageResponse]] = {}


def _unwrap_param(value: Any) -> Any:
    return value.default if isinstance(value, FieldInfo) else value


class _PreSerializedJSONResponse(JSONResponse):
    def __init__(self, body: bytes, **kwargs: Any) -> None:
        self._raw_body = body
        super().__init__(content=None, **kwargs)

    def render(self, content: Any) -> bytes:
        return self._raw_body


@router.get(
    "",
    response_model=TokenUsageResponse,
)
async def get_token_usage(
    workspace_id: Optional[str] = Query(None, description="Filter by Workspace ID."),
    chat_id: Optional[str] = Query(None, description="Filter by Chat tab ID."),
    task_id: Optional[str] = Query(None, description="Filter by Workspace Task ID."),
    include_archived: bool = Query(True, description="Include archived Chats and sessions."),
    time_range: Optional[str] = Query(
        None, description="Time range filter: today, 7d, 30d, or all."
    ),
    range_alias: Optional[str] = Query(
        None, alias="range", description="Alias for time_range (today, 7d, 30d, all)."
    ),
    tz: Optional[str] = Query(
        None, description="IANA timezone name (e.g. Asia/Shanghai) for day boundaries."
    ),
    utc_offset_minutes: Optional[int] = Query(
        None, description="Client UTC offset in minutes east of UTC (e.g. 480 for UTC+8)."
    ),
    as_of_date: Optional[str] = Query(
        None, description="Optional YYYY-MM-DD reference date override."
    ),
    refresh: bool = Query(
        False, description="Force blocking recomputation bypassing SWR snapshot."
    ),
    current_user: User = Depends(get_current_user),
    fast_json: bool = Depends(lambda: True),
) -> Any:
    """Return token usage aggregated by Chat, Task, model, child-agent work, and daily time series."""
    _ = current_user
    workspace_id = _unwrap_param(workspace_id)
    chat_id = _unwrap_param(chat_id)
    task_id = _unwrap_param(task_id)
    include_archived = bool(_unwrap_param(include_archived))
    time_range = _unwrap_param(time_range)
    range_alias = _unwrap_param(range_alias)
    tz = _unwrap_param(tz)
    utc_offset_minutes = _unwrap_param(utc_offset_minutes)
    as_of_date = _unwrap_param(as_of_date)
    refresh = bool(_unwrap_param(refresh))

    selected_range = time_range or range_alias
    norm_range = normalize_time_range(selected_range)
    target_tz, tz_label = resolve_usage_timezone(tz, utc_offset_minutes)
    today_iso = resolve_reference_today(target_tz, as_of_date).isoformat()

    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    force_worker = os.environ.get("CLAUDE_HUB_FORCE_ISOLATED_WORKER") == "1"
    use_swr = swr_cache_enabled(as_of_date=as_of_date)

    if use_swr:
        c_key = token_usage_key_for_range(
            norm_range=norm_range,
            workspace_id=workspace_id,
            chat_id=chat_id,
            task_id=task_id,
            include_archived=include_archived,
            tz_label=tz_label,
        )
        g_key = token_usage_group_key(
            workspace_id=workspace_id,
            chat_id=chat_id,
            task_id=task_id,
            include_archived=include_archived,
            tz_label=tz_label,
        )
        try:
            body_out = await get_or_compute_swr(
                cache_key=c_key,
                group_key=g_key,
                ttl_s=TOKEN_USAGE_TTL_S,
                local_date=today_iso,
                refresh=refresh,
                compute_fn=lambda force: run_standard_token_usage_compute(
                    norm_range=norm_range,
                    workspace_id=workspace_id,
                    chat_id=chat_id,
                    task_id=task_id,
                    include_archived=include_archived,
                    tz=tz,
                    utc_offset_minutes=utc_offset_minutes,
                    tz_label=tz_label,
                    force_refresh=force,
                ),
            )
        except IsolatedWorkerError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if fast_json is True:
            return _PreSerializedJSONResponse(body_out)
        return TokenUsageResponse.model_validate_json(body_out)

    # Explicit as_of_date queries in production or explicit isolated-worker mode
    if not in_pytest or force_worker:
        try:
            body_out = await run_isolated_analytics_job(
                "token_usage",
                {
                    "workspace_id": workspace_id,
                    "chat_id": chat_id,
                    "task_id": task_id,
                    "include_archived": include_archived,
                    "time_range": selected_range,
                    "tz": tz,
                    "utc_offset_minutes": utc_offset_minutes,
                    "as_of_date": as_of_date,
                },
                domain="token_usage",
                coalesce=not refresh,
                timeout_s=60.0,
            )
        except IsolatedWorkerError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if fast_json is True:
            return _PreSerializedJSONResponse(body_out)
        return TokenUsageResponse.model_validate_json(body_out)

    # In-process fallback ONLY for pytest suites using monkeypatch.setattr on token_usage internals
    key = (
        str(resolve_runtime_home()),
        str(resolve_state_root()),
        workspace_id,
        chat_id,
        task_id,
        include_archived,
        selected_range,
        tz,
        utc_offset_minutes,
        as_of_date,
    )
    inflight = _INFLIGHT_REQUESTS.get(key)
    if inflight is not None and not inflight.done():
        result = await asyncio.shield(inflight)
    else:
        task = asyncio.create_task(
            read_token_usage(
                workspace_id=workspace_id,
                chat_id=chat_id,
                task_id=task_id,
                include_archived=include_archived,
                time_range=selected_range,
                tz=tz,
                utc_offset_minutes=utc_offset_minutes,
                as_of_date=as_of_date,
            )
        )
        _INFLIGHT_REQUESTS[key] = task
        try:
            result = await asyncio.shield(task)
        finally:
            if _INFLIGHT_REQUESTS.get(key) is task:
                _INFLIGHT_REQUESTS.pop(key, None)
    if fast_json is True:
        cached_body = getattr(result, "_serialized_json_bytes", None)
        if isinstance(cached_body, bytes):
            body: bytes = cached_body
        else:
            body = str(result.model_dump_json()).encode("utf-8")
        return _PreSerializedJSONResponse(body)
    return result
