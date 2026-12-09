"""Read-only token-usage aggregation endpoint across Chats, Tasks, models, child agents, and daily windows."""

import asyncio
import os
import time
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic.fields import FieldInfo

from ..auth.dependencies import get_current_user
from ..models import TokenUsageResponse, User
from ..services.runtime_isolation import resolve_runtime_home, resolve_state_root
from ..services.session_timing_worker import (
    IsolatedWorkerError,
    run_isolated_analytics_job,
)
from ..services.token_usage import read_token_usage

router = APIRouter(prefix="/api/token-usage", tags=["token-usage"])
_INFLIGHT_REQUESTS: Dict[Tuple[Any, ...], asyncio.Task[TokenUsageResponse]] = {}
_SERIALIZED_TTL_S = 120.0
_SERIALIZED_CACHE: Dict[Tuple[Any, ...], Tuple[float, bytes, Optional[TokenUsageResponse]]] = {}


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
    refresh: bool = Query(False, description="Bypass short-lived serialized snapshot cache."),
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
    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    force_worker = os.environ.get("CLAUDE_HUB_FORCE_ISOLATED_WORKER") == "1"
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
    if not refresh and (not in_pytest or force_worker) and as_of_date is None:
        cached_hit = _SERIALIZED_CACHE.get(key)
        if cached_hit is not None and (time.monotonic() - cached_hit[0]) < _SERIALIZED_TTL_S:
            if fast_json is True:
                return _PreSerializedJSONResponse(cached_hit[1])
            if cached_hit[2] is not None:
                return cached_hit[2]
            return TokenUsageResponse.model_validate_json(cached_hit[1])

    # Production (or explicit isolated-worker mode): always run in nice -n 19 subprocess (0% uvicorn GIL)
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
        parsed_model = (
            None if fast_json is True else TokenUsageResponse.model_validate_json(body_out)
        )
        if as_of_date is None:
            if len(_SERIALIZED_CACHE) >= 16:
                oldest = min(_SERIALIZED_CACHE, key=lambda k: _SERIALIZED_CACHE[k][0])
                _SERIALIZED_CACHE.pop(oldest, None)
            _SERIALIZED_CACHE[key] = (time.monotonic(), body_out, parsed_model)
        return _PreSerializedJSONResponse(body_out) if fast_json is True else parsed_model

    # In-process fallback ONLY for pytest suites using monkeypatch.setattr on token_usage internals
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
