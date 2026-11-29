"""Read-only token-usage aggregation endpoint across Chats, Tasks, models, child agents, and daily windows."""

from typing import Optional

from fastapi import APIRouter, Depends, Query

from ..auth.dependencies import get_current_user
from ..models import TokenUsageResponse, User
from ..services.token_usage import read_token_usage

router = APIRouter(prefix="/api/token-usage", tags=["token-usage"])


@router.get("", response_model=TokenUsageResponse)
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
) -> TokenUsageResponse:
    """Return token usage aggregated by Chat, Task, model, child-agent work, and daily time series."""
    selected_range = time_range or range_alias
    return await read_token_usage(
        workspace_id=workspace_id,
        chat_id=chat_id,
        task_id=task_id,
        include_archived=include_archived,
        time_range=selected_range,
        tz=tz,
        utc_offset_minutes=utc_offset_minutes,
        as_of_date=as_of_date,
    )
