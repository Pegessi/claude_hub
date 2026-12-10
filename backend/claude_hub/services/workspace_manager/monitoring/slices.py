"""Row-scoped workspace-state commits for the monitoring patrol.

A whole-state commit re-serializes every Task, Session, Report and mailbox
event of one workspace (about 9 MB of rows for a busy board) on the event loop.
Patrol steps already know the exact records they touched, so they commit those
rows instead. The stored document stays authoritative in SQLite; only the
derived Markdown snapshot waits for the next whole-state commit, which happens
at most ``SNAPSHOT_REFRESH_SECONDS`` apart.
"""

from __future__ import annotations

import time
from typing import Any, Sequence

from ...local_storage import (
    DocumentNotSliceable,
    document_collection_size,
    write_document_slice,
)

# The derived snapshot is rebuilt only by a whole-state commit. Bounding its
# staleness keeps patrol-only workspaces from rendering an outdated cache, and
# the retry floor stops an unwritable snapshot from forcing a rewrite per row.
SNAPSHOT_REFRESH_SECONDS = 60.0


def _snapshot_attempts(manager: Any) -> dict[str, float]:
    """Per-manager attempt clock, kept on the manager so no hashing is required."""
    attempts = getattr(manager, "_snapshot_attempts", None)
    if isinstance(attempts, dict):
        return attempts
    attempts = {}
    try:
        manager._snapshot_attempts = attempts
    except AttributeError:  # pragma: no cover - a frozen test double
        return {}
    return attempts


def _snapshot_is_stale(manager: Any, workspace_id: str) -> bool:
    now = time.monotonic()
    attempted = _snapshot_attempts(manager).get(workspace_id)
    if attempted is not None and now - attempted < SNAPSHOT_REFRESH_SECONDS:
        return False
    try:
        stamp = float(manager.snapshot_path(workspace_id).stat().st_mtime)
    except OSError:
        return True
    return (time.time() - stamp) >= SNAPSHOT_REFRESH_SECONDS


def _note_snapshot_attempt(manager: Any, workspace_id: str) -> None:
    _snapshot_attempts(manager)[workspace_id] = time.monotonic()


def mailbox_events(manager: Any, workspace_id: str) -> Sequence[Any]:
    """Live append-only event list; only the uncommitted tail is serialized."""
    return getattr(manager.task_mailbox, "_events", {}).get(workspace_id) or ()


def save_workspace_rows(
    manager: Any,
    workspace_id: str,
    *,
    tasks: Sequence[Any] = (),
    sessions: Sequence[Any] = (),
    reports: Sequence[Any] = (),
    task_events: Sequence[Any] | None = None,
) -> bool:
    """Commit only the named records of one workspace's durable state.

    ``task_events`` is the workspace's live mailbox list; everything beyond the
    stored length is appended, so ``persist=False`` callers keep their exact
    contract. Returns ``True`` when a whole-state commit was used instead (the
    snapshot cadence elapsed, or the stored shape could not absorb the rows),
    which is also the signal that the caller need not commit again.
    """
    if workspace_id not in manager.workspaces:
        return False
    state_file = manager._workspace_state_file(workspace_id)
    items: dict[str, dict[str, Any]] = {}
    if tasks:
        items["tasks"] = {task.id: manager._task_dump_for_state(task) for task in tasks}
    if sessions:
        items["sessions"] = {session.id: session.model_dump(mode="json") for session in sessions}
    if reports:
        items["reports"] = {report.id: report.model_dump(mode="json") for report in reports}
    append: dict[str, list[Any]] = {}
    expected: dict[str, int] = {}
    if task_events is not None:
        stored = document_collection_size(state_file, "task_events")
        if stored is None or len(task_events) < stored:
            manager._save_workspace_state(workspace_id)
            return True
        fresh = list(task_events)[stored:]
        if fresh:
            append["task_events"] = [event.model_dump(mode="json") for event in fresh]
            expected["task_events"] = stored
    if not items and not append:
        return False
    if _snapshot_is_stale(manager, workspace_id):
        _note_snapshot_attempt(manager, workspace_id)
        manager._save_workspace_state(workspace_id)
        return True
    try:
        write_document_slice(
            state_file,
            items=items or None,
            append=append or None,
            expected_lengths=expected,
        )
    except DocumentNotSliceable:
        manager._save_workspace_state(workspace_id)
        return True
    manager._loaded_workspace_raw_payloads.pop(workspace_id, None)
    if manager._maso_archive_source is not None:
        manager._maso_archive_source.committed(scope=workspace_id)
    return False


def _task_rows(manager: Any, task_ids: Sequence[str]) -> list[Any]:
    return [
        manager.tasks[task_id] for task_id in dict.fromkeys(task_ids) if task_id in manager.tasks
    ]


def _session_rows(manager: Any, session_ids: Sequence[str]) -> list[Any]:
    return [
        manager.sessions[session_id]
        for session_id in dict.fromkeys(session_ids)
        if session_id in manager.sessions
    ]


def save_task_rows(manager: Any, workspace_id: str, task_ids: Sequence[str]) -> bool:
    """Commit the named Tasks of one workspace without re-serializing the rest."""
    return save_workspace_rows(manager, workspace_id, tasks=_task_rows(manager, task_ids))


def save_tasks_and_mailbox(
    manager: Any, workspace_id: str, task_ids: Sequence[str], *, wake: Sequence[Any] = ()
) -> int:
    """Commit the named Tasks and the uncommitted mailbox tail, then wake waiters.

    The wake stays after the commit: a waiter must never observe an event that
    is not durable yet. Returns the number of Task rows committed.
    """
    tasks = _task_rows(manager, task_ids)
    save_workspace_rows(
        manager,
        workspace_id,
        tasks=tasks,
        task_events=mailbox_events(manager, workspace_id),
    )
    if wake:
        manager.task_mailbox.wake_events(list(wake))
    return len(tasks)


def save_task_session(
    manager: Any, workspace_id: str, task_id: str | None, session_id: str
) -> bool:
    """Commit one Task row (when named) together with one Session row."""
    return save_workspace_rows(
        manager,
        workspace_id,
        tasks=_task_rows(manager, [task_id] if task_id else []),
        sessions=_session_rows(manager, [session_id]),
    )
