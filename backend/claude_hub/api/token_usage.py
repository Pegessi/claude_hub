"""Read-only token-usage aggregation endpoint across Chats, Tasks, models, child agents, and daily windows."""

import asyncio
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from ..auth.dependencies import get_current_user
from ..models import TokenUsageResponse, User
from ..services.token_usage import read_token_usage

router = APIRouter(prefix="/api/token-usage", tags=["token-usage"])
_INFLIGHT_REQUESTS: Dict[Tuple[Any, ...], asyncio.Task[TokenUsageResponse]] = {}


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
    current_user: User = Depends(get_current_user),
    fast_json: bool = Depends(lambda: True),
) -> Any:
    """Return token usage aggregated by Chat, Task, model, child-agent work, and daily time series."""
    selected_range = time_range or range_alias
    key = (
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
            body = await asyncio.to_thread(lambda: str(result.model_dump_json()).encode("utf-8"))
            try:
                object.__setattr__(result, "_serialized_json_bytes", body)
            except Exception:
                pass
        return _PreSerializedJSONResponse(body)
    return result
