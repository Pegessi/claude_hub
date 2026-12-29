"""What one Chat dispatched: its child work, and how it changes while it runs.

This is the parent-Chat side of Task dispatch. Every dispatch surface
(``task create``/``task run``, ``task start``, the in-chat one-click dispatch)
records the calling Chat in ``WorkspaceTask.source.tab_id``; these endpoints
read that field back for the dock that renders the Chat's child work next to
its Hub subagents.

They live beside ``api/tabs.py`` rather than inside it because that module is
already at the repository's file-size ceiling, and because the query and its
live revision stream are one mechanism: a row snapshot plus "it changed".
"""

from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from ..auth.dependencies import get_current_user
from ..models import User
from ..models.schemas import TaskExecutionControl
from ..services import ttyd_manager, workspace_manager

router = APIRouter(prefix="/api/tabs", tags=["tabs"])

# A Chat's dock is a glance surface, not a board page.
_MAX_CHILD_ROWS = 8


@router.get("/{tab_id}/background-tasks")
async def list_tab_background_tasks(
    tab_id: str,
    current_user: User = Depends(get_current_user),
) -> List[Dict[str, Any]]:
    """List the workspace Tasks dispatched from ``tab_id``.

    One row per child Task, carrying both the coarse board status and the live
    lifecycle phase: the parent Chat dock renders from this single payload
    instead of re-deriving state per row.
    """
    if ttyd_manager.get_tab(tab_id) is None:
        raise HTTPException(status_code=404, detail="Tab not found")
    from ..services.subagent_task_lifecycle.predicates import is_task_pending_approval

    linked = [
        task
        for task in workspace_manager.tasks.values()
        if task.source is not None
        and task.source.tab_id == tab_id
        and task.execution_control != TaskExecutionControl.INITIATOR
    ]
    linked.sort(key=lambda t: t.updated_at, reverse=True)
    lifecycles = workspace_manager.task_lifecycles(linked) if linked else {}
    result: List[Dict[str, Any]] = []
    for task in linked[:_MAX_CHILD_ROWS]:
        ws = workspace_manager.workspaces.get(task.workspace_id)
        lifecycle = lifecycles.get(task.id)
        reports = [
            rep
            for rep in workspace_manager.reports.values()
            if rep.task_id == task.id and rep.workspace_id == task.workspace_id
        ]
        latest = max(reports, key=lambda r: r.created_at) if reports else None
        summary = (
            (task.latest_progress.summary if task.latest_progress else None)
            or (latest.summary_zh or latest.message_zh or latest.message if latest else None)
            or ""
        )
        worker = workspace_manager.sessions.get(task.session_id) if task.session_id else None
        result.append(
            {
                "id": task.id,
                "workspace_id": task.workspace_id,
                "workspace_name": ws.name if ws is not None else None,
                "title": task.title,
                "status": task.status.value,
                # Live lifecycle phase: working / reviewing / needs_user /
                # awaiting_acceptance / done / failed / orphaned / queued / draft.
                "phase": lifecycle.phase.value if lifecycle is not None else None,
                "phase_reason": lifecycle.reason if lifecycle is not None else None,
                "phase_reason_text": lifecycle.reason_text if lifecycle is not None else None,
                "lifecycle_attention": (
                    bool(lifecycle.attention) if lifecycle is not None else False
                ),
                "phase_since": lifecycle.since.isoformat() if lifecycle is not None else None,
                "task_mode": task.task_mode.value,
                "recipe": task.recipe.value,
                "review_cycle": task.review_cycle,
                "execution_control": task.execution_control.value,
                "subagent_id": task.subagent_id,
                "session_id": task.session_id,
                "session_status": worker.status.value if worker is not None else None,
                "pending_approval": is_task_pending_approval(task),
                "worktree_branch": task.worktree_branch,
                "cwd": task.worktree_path or task.cwd,
                "summary": " ".join(summary.split())[:220],
                "updated_at": task.updated_at.isoformat(),
            }
        )
    return result


@router.get("/{tab_id}/child-work/events")
async def stream_tab_child_work_events(
    tab_id: str,
    after_revision: int = Query(default=0, ge=0),
    heartbeat: float = Query(default=20.0, ge=0.05, le=60.0),
    lifetime: float = Query(default=600.0, ge=0.05, le=900.0),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """Live child-work revisions for ``tab_id`` (SSE).

    Each frame says "the child work of this Chat changed, re-query the snapshot
    above with its new revision". Polling that snapshot stays the fallback; this
    stream removes the poll latency for a Chat watching work it dispatched.
    """
    if ttyd_manager.get_tab(tab_id) is None:
        raise HTTPException(status_code=404, detail="Tab not found")
    from ..services import child_work_events

    return StreamingResponse(
        child_work_events.stream(
            tab_id,
            after_revision=after_revision,
            heartbeat=heartbeat,
            lifetime=lifetime,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Proxies must not buffer frames behind their own flush interval.
            "X-Accel-Buffering": "no",
        },
    )
