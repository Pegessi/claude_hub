"""Read-only token-usage aggregation endpoint across Chats, Tasks, models, and child agents."""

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
    current_user: User = Depends(get_current_user),
) -> TokenUsageResponse:
    """Return token usage aggregated by Chat, Task, model, and child-agent work."""
    return await read_token_usage(
        workspace_id=workspace_id,
        chat_id=chat_id,
        task_id=task_id,
        include_archived=include_archived,
    )
