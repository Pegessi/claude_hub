"""Shared state, dataclasses, and transactional persistence helpers for Subagent-Task lifecycle."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Literal, NoReturn, Optional, Tuple, cast

from ...models import (
    AgentReport,
    AgentType,
    ManagedSession,
    ManagedSessionStatus,
    Workspace,
    WorkspaceSessionRole,
    WorkspaceTask,
    WorkspaceTaskStatus,
)
from ...models.subagent import (
    Subagent,
    SubagentTurnStatus,
    utc_now,
)
from ..task_transitions import apply_task_update

logger = logging.getLogger("claude_hub.services.subagent_task_lifecycle")

_CONVERGENCE_DEDUPE_MAX = 2048
# Cycle-scoped delivery claims: (task_id, review_cycle) -> ("in_flight"|"delivered", monotonic_ts)
_convergence_claims: Dict[Tuple[str, int], Tuple[str, float]] = {}
# Atomic in-flight creation/binding reservations: task_id -> subagent_id
_pending_task_reservations: Dict[str, str] = {}
# Reservation-only follow-up transitions awaiting turn persistence: task_id -> (subagent_id, next_cycle)
_pending_followup_reservations: Dict[str, Tuple[str, int]] = {}
# Committed TaskMailbox follow-ups deferred while an independent blind review is in flight:
# task_id -> list[(wm, task_id, message, call_id)]
_pending_post_review_followups: Dict[str, List[Tuple[Any, str, str, Optional[str]]]] = {}
# Restart-recovered blind reviews whose original worker record was lost:
# (task_id, review_cycle, execution_epoch, subagent_id)
_recovered_review_source_fallbacks: set[Tuple[str, int, int, str]] = set()
_workspace_manager_override: Any = None

_TERMINAL_TASK_STATUSES = frozenset({WorkspaceTaskStatus.DONE, WorkspaceTaskStatus.FAILED})
_ACTIVE_DELIVERY_TASK_STATUSES = frozenset(
    {WorkspaceTaskStatus.QUEUED, WorkspaceTaskStatus.WORKING}
)
_SUPPORTED_TASK_CHAT_AGENTS = frozenset(
    {
        AgentType.CLAUDE,
        AgentType.CODEX,
        AgentType.CURSOR,
        AgentType.MASO,
        AgentType.ANTIGRAVITY,
    }
)
_MAX_AUTO_REWORK_ROUNDS = 3


def _pkg_attr(name: str, default: Any) -> Any:
    """Resolve patchable package-level symbols so monkeypatches on the facade take effect."""
    pkg = sys.modules.get("claude_hub.services.subagent_task_lifecycle")
    return getattr(pkg, name, default) if pkg is not None else default


@dataclass(frozen=True)
class PreparedSubagentTask:
    """Task and worktree binding prepared before spawning a subagent tab."""

    task_id: str
    workspace_id: str
    workspace_name: str
    effective_cwd: str
    reserved_execution_epoch: int
    reserved_review_cycle: int
    reserved_updated_at: datetime
    worktree_path: Optional[str] = None
    worktree_branch: Optional[str] = None
    created_new: bool = False
    previous_task: Optional[WorkspaceTask] = None
    previous_session: Optional[ManagedSession] = None
    post_release_session_updated_at: Optional[datetime] = None
    reserved_task: Optional[WorkspaceTask] = None


@dataclass(frozen=True)
class ReplacementTaskFence:
    """CAS precondition carried from closed-worker continuation into replacement binding."""

    expected_subagent_id: Optional[str]
    expected_execution_epoch: int
    expected_review_cycle: int
    expected_status: WorkspaceTaskStatus
    reservation_token: str


@dataclass
class PreparedTaskFollowup:
    """Reservation-only follow-up handle committed atomically after turn persistence."""

    task_id: str
    workspace_id: str
    subagent_id: str
    active_cycle: int
    expected_prior_cycle: int
    expected_prior_status: WorkspaceTaskStatus
    reserved_execution_epoch: int
    followup_prompt: str = ""
    committed: bool = False
    reopened: bool = False
    retired_prior_notify: bool = False
    reserved_updated_at: Optional[datetime] = None
    previous_task: Optional[WorkspaceTask] = None
    committed_task: Optional[WorkspaceTask] = None
    created_report_id: Optional[str] = None


@dataclass(frozen=True)
class GitDeliverySnapshot:
    """Bounded git diff/commit summary collected after a subagent turn."""

    branch: Optional[str] = None
    head_sha: Optional[str] = None
    dirty_count: int = 0
    changed_files: List[str] = field(default_factory=list)
    diff_stat: str = ""


@dataclass(frozen=True)
class TaskWakeupContext:
    """Structured task metadata rendered into parent Chat wakeup envelopes."""

    task_id: str
    task_title: Optional[str] = None
    task_status: Optional[str] = None
    worktree_branch: Optional[str] = None
    review_outcome: Optional[str] = None
    pending_approval: bool = False
    subagent_id: Optional[str] = None
    approval_hint: Optional[str] = None


def get_workspace_manager() -> Any:
    if _workspace_manager_override is not None:
        return _workspace_manager_override
    from ..workspace_manager import workspace_manager

    return workspace_manager


def set_workspace_manager_override(manager: Any) -> None:
    """Test seam: point lifecycle hooks at an isolated WorkspaceManager."""
    global _workspace_manager_override
    _workspace_manager_override = manager


def reset_convergence_dedupe() -> None:
    """Clear in-memory convergence deduplication and reservation state (for tests)."""
    _convergence_claims.clear()
    _pending_task_reservations.clear()
    _pending_followup_reservations.clear()
    _pending_post_review_followups.clear()
    _recovered_review_source_fallbacks.clear()


def _release_followup_reservation(task_id: str, subagent_id: str) -> None:
    current = _pending_followup_reservations.get(task_id)
    if current is not None and current[0] == subagent_id:
        _pending_followup_reservations.pop(task_id, None)


def _release_task_reservation(task_id: str, subagent_id: str) -> None:
    """Synchronously release a task reservation owned by ``subagent_id`` (cancellation-safe)."""
    if _pending_task_reservations.get(task_id) == subagent_id:
        _pending_task_reservations.pop(task_id, None)


def _raise_task_conflict(detail: str, cause: Optional[BaseException] = None) -> NoReturn:
    from ..workspace_manager._task_execution import TaskExecutionConflict

    if cause is not None:
        raise TaskExecutionConflict(detail) from cause
    raise TaskExecutionConflict(detail)


def _is_task_conflict_exception(exc: BaseException) -> bool:
    return getattr(exc, "status", None) == 409 or getattr(exc, "status_code", None) == 409


def _has_mailbox_events_for_task(wm: Any, workspace_id: str, task_id: str) -> bool:
    mailbox = getattr(wm, "task_mailbox", None)
    if mailbox is None:
        return False
    events = getattr(mailbox, "_events", None)
    if isinstance(events, dict):
        return any(getattr(ev, "task_id", None) == task_id for ev in events.get(workspace_id, ()))
    return False


def _has_other_active_review(wm: Any, task: WorkspaceTask) -> bool:
    """Return True if another coroutine (not the current automatic-rework caller) is reviewing."""
    if task.status != WorkspaceTaskStatus.REVIEW:
        return False
    if task.human_acceptance_requested_at is not None or task.review_skipped_at is not None:
        return False
    review_tasks = getattr(wm, "_subagent_review_tasks", None)
    if isinstance(review_tasks, dict):
        cur_review = review_tasks.get(task.id)
        if cur_review is not None and not cur_review.done():
            try:
                running_task = asyncio.current_task()
            except RuntimeError:
                running_task = None
            if cur_review is not running_task:
                return True
    return task.review_requested_at is not None and task.review_completed_at is None


def is_task_reserved_by_subagent(task_id: str) -> bool:
    """Return True when a subagent creation/binding holds an active reservation on ``task_id``."""
    return task_id in _pending_task_reservations


_convergence_claim_seq = itertools.count(1)


def _claim_convergence_cycle(task_id: str, review_cycle: int) -> Optional[float]:
    """Atomically claim one parent wakeup for ``(task_id, review_cycle)``."""
    key = (task_id, int(review_cycle))
    if key in _convergence_claims:
        return None
    if len(_convergence_claims) >= _CONVERGENCE_DEDUPE_MAX:
        oldest = sorted(_convergence_claims.items(), key=lambda kv: kv[1][1])[:512]
        for old_key, _ in oldest:
            _convergence_claims.pop(old_key, None)
    token = float(next(_convergence_claim_seq))
    _convergence_claims[key] = ("in_flight", token)
    return token


def _mark_convergence_delivered(task_id: str, review_cycle: int) -> None:
    _convergence_claims[(task_id, int(review_cycle))] = (
        "delivered",
        float(next(_convergence_claim_seq)),
    )


def _release_convergence_claim(
    task_id: str, review_cycle: int, claim_token: Optional[float] = None
) -> None:
    key = (task_id, int(review_cycle))
    current = _convergence_claims.get(key)
    if (
        current is not None
        and current[0] == "in_flight"
        and (claim_token is None or current[1] == claim_token)
    ):
        _convergence_claims.pop(key, None)


def _lookup_task(
    task_id: Optional[str],
    task_lookup: Optional[Callable[[str], Optional[WorkspaceTask]]] = None,
) -> Optional[WorkspaceTask]:
    if not task_id:
        return None
    if task_lookup is not None:
        return task_lookup(task_id)
    try:
        wm = get_workspace_manager()
        tasks = getattr(wm, "tasks", None)
        if isinstance(tasks, dict):
            return tasks.get(task_id)
    except Exception:
        return None
    return None


def _lookup_subagent_service() -> Any:
    from .. import subagents as subagents_mod

    return subagents_mod._service


def _bridge_subagent_report_event(
    wm: Any,
    report: AgentReport,
    *,
    subagent_id: str,
    agent_type: AgentType,
    tab_id: Optional[str],
    cwd: str,
    now: datetime,
) -> Optional[Tuple[str, str]]:
    """Publish a TaskMailbox event for a subagent worker report under the outer lock."""
    bridge = getattr(wm, "_bridge_report_to_agent_event", None)
    if not callable(bridge):
        return None
    worker_stub = ManagedSession(
        id=f"subagent:{subagent_id}",
        workspace_id=report.workspace_id,
        tab_id=tab_id or f"subagent:{subagent_id}",
        role=WorkspaceSessionRole.WORKER,
        agent_type=agent_type,
        status=ManagedSessionStatus.WORKING,
        title=f"Subagent {subagent_id}",
        workspace_path=cwd,
        tmux_session="",
        created_at=now,
        updated_at=now,
    )
    return cast(Optional[Tuple[str, str]], bridge(report, worker_stub))


class WorkspaceSavePostCommitError(OSError):
    """Raised when ``_save_workspace_state`` threw AFTER SQLite commit succeeded."""

    def __init__(self, original_error: BaseException) -> None:
        super().__init__(str(original_error))
        self.original_error = original_error


@dataclass(frozen=True)
class _WorkspaceTxnSnapshot:
    """In-memory rollback state paired with durable pre-write bytes for readback classification."""

    state_snapshot: Optional[Dict[str, Any]]
    before_bytes: Optional[bytes]
    readback_supported: bool
    before_read_failed: bool = False


def _read_workspace_state_bytes(wm: Any, workspace_id: str) -> Optional[bytes]:
    reader = getattr(wm, "_read_task_edit_state", None)
    if callable(reader):
        return cast(Optional[bytes], reader(workspace_id))
    return None


def _serialize_workspace_state_bytes(wm: Any, workspace_id: str) -> Optional[bytes]:
    payload_fn = getattr(wm, "_workspace_state_payload", None)
    if callable(payload_fn):
        return json.dumps(payload_fn(workspace_id), indent=2).encode("utf-8")
    return None


def _snapshot_workspace(wm: Any, workspace_id: str) -> Optional[_WorkspaceTxnSnapshot]:
    snap_fn = getattr(wm, "_snapshot_report_intake_workspace", None)
    state_snapshot = cast(Dict[str, Any], snap_fn(workspace_id)) if callable(snap_fn) else None
    readback_supported = callable(getattr(wm, "_read_task_edit_state", None)) and callable(
        getattr(wm, "_workspace_state_payload", None)
    )
    before_bytes: Optional[bytes] = None
    before_read_failed = False
    if readback_supported:
        try:
            before_bytes = _read_workspace_state_bytes(wm, workspace_id)
        except Exception:
            logger.exception(
                "Pre-write workspace readback failed for workspace_id=%s; "
                "save errors will not assume uncommitted state",
                workspace_id,
            )
            before_read_failed = True
    if state_snapshot is None and not readback_supported:
        return None
    return _WorkspaceTxnSnapshot(
        state_snapshot=state_snapshot,
        before_bytes=before_bytes,
        readback_supported=readback_supported,
        before_read_failed=before_read_failed,
    )


def _classify_workspace_save_failure(
    wm: Any,
    workspace_id: str,
    snapshot: Optional[_WorkspaceTxnSnapshot],
    expected_bytes: Optional[bytes],
) -> Literal["committed", "uncommitted", "unknown"]:
    if snapshot is None or not snapshot.readback_supported:
        return "uncommitted"
    if expected_bytes is None:
        return "unknown"
    try:
        actual = _read_workspace_state_bytes(wm, workspace_id)
    except BaseException:
        logger.exception(
            "Workspace save readback failed for workspace_id=%s; treating commit outcome as unknown",
            workspace_id,
        )
        return "unknown"
    if actual == expected_bytes:
        return "committed"
    if not snapshot.before_read_failed and actual == snapshot.before_bytes:
        return "uncommitted"
    return "unknown"


def _remove_bridged_report_and_event(
    wm: Any,
    workspace_id: str,
    report_id: Optional[str],
) -> None:
    """Surgically remove a compensated report and its exact bridged TaskMailbox event."""
    if not report_id:
        return
    reports = getattr(wm, "reports", None)
    if isinstance(reports, dict):
        reports.pop(report_id, None)
    mailbox = getattr(wm, "task_mailbox", None)
    if mailbox is None:
        return
    bridge_call_id = f"report:{report_id}"
    events = getattr(mailbox, "_events", None)
    if isinstance(events, dict) and workspace_id in events:
        events[workspace_id] = [
            ev
            for ev in events[workspace_id]
            if getattr(ev, "report_id", None) != report_id
            and getattr(ev, "call_id", None) != bridge_call_id
        ]
    call_index = getattr(mailbox, "_call_index", None)
    if isinstance(call_index, dict) and workspace_id in call_index:
        call_index[workspace_id].pop(bridge_call_id, None)


def _save_workspace_or_restore(
    wm: Any,
    workspace_id: str,
    snapshot: Optional[_WorkspaceTxnSnapshot],
) -> None:
    expected_bytes = (
        _serialize_workspace_state_bytes(wm, workspace_id)
        if snapshot is not None and snapshot.readback_supported
        else None
    )
    try:
        wm._save_workspace_state(workspace_id)
    except BaseException as exc:
        outcome = _classify_workspace_save_failure(wm, workspace_id, snapshot, expected_bytes)
        if outcome == "committed":
            logger.error(
                "Workspace %s save raised %s AFTER SQLite commit succeeded; retaining memory state "
                "for durable compensation",
                workspace_id,
                type(exc).__name__,
            )
            if isinstance(exc, Exception):
                raise WorkspaceSavePostCommitError(exc) from exc
            raise
        if outcome == "unknown":
            logger.error(
                "Workspace %s save commit outcome is unknown after %s; retaining candidate memory",
                workspace_id,
                type(exc).__name__,
            )
            raise
        restore_fn = getattr(wm, "_restore_report_intake_workspace", None)
        if snapshot is not None and snapshot.state_snapshot is not None and callable(restore_fn):
            try:
                restore_fn(workspace_id, snapshot.state_snapshot)
            except Exception:
                logger.exception(
                    "Failed to restore workspace %s snapshot after save error", workspace_id
                )
        raise


def _wake_report_consumers(wm: Any, wake_targets: set[Tuple[str, str]]) -> None:
    if not wake_targets:
        return
    wake = getattr(wm, "_wake_report_intake_runs", None)
    if callable(wake):
        try:
            wake(wake_targets)
        except Exception:
            logger.debug("Failed to wake TaskMailbox consumers", exc_info=True)


def _now_for_manager(wm: Any) -> datetime:
    fn = getattr(wm, "_runtime_now", None)
    if callable(fn):
        return cast(datetime, fn())
    return utc_now()


def _retire_pending_notifications_on_record(record: Subagent) -> bool:
    changed = False
    for turn in record.turns:
        if turn.parent_notify_status == "pending":
            turn.parent_notify_status = "skipped"
            turn.parent_notify_error = None
            changed = True
    return changed


def _has_active_running_turn(service: Any, record: Subagent) -> bool:
    running_tasks = getattr(service, "_tasks", {})
    return any(
        t.status == SubagentTurnStatus.RUNNING and t.turn_id in running_tasks for t in record.turns
    )


def _handle_failed_review_start(
    wm: Any,
    workspace: Workspace,
    live_task: WorkspaceTask,
    trigger_report: AgentReport,
    ws_snapshot: Optional[_WorkspaceTxnSnapshot],
    *,
    error: BaseException,
) -> Tuple[bool, Optional[WorkspaceTask]]:
    """Classify and recover a failure raised by ``_start_subagent_task_review``.

    Returns ``(resumed_active_review, blocked_task)``:
    - ``(True, None)`` when the REVIEW transition committed and the blind reviewer
      coroutine is now actively scheduled.
    - ``(False, blocked_task)`` when the REVIEW transition committed, rescheduling
      also failed, and the Task was transitioned cleanly to a blocked REVIEW state.
    - ``(False, None)`` when the save did not commit (snapshot restored; caller re-raises).
    """
    expected_rev = (
        _serialize_workspace_state_bytes(wm, live_task.workspace_id)
        if ws_snapshot is not None and ws_snapshot.readback_supported
        else None
    )
    outcome = _classify_workspace_save_failure(
        wm, live_task.workspace_id, ws_snapshot, expected_rev
    )
    if outcome == "uncommitted":
        restore_fn = getattr(wm, "_restore_report_intake_workspace", None)
        if (
            ws_snapshot is not None
            and ws_snapshot.state_snapshot is not None
            and callable(restore_fn)
        ):
            restore_fn(live_task.workspace_id, ws_snapshot.state_snapshot)
        return False, None

    current = wm.tasks.get(live_task.id)
    if current is None:
        return False, None
    review_active_fn = getattr(wm, "_subagent_review_is_active", lambda _t: False)
    if review_active_fn(current):
        return True, None
    if (
        current.status == WorkspaceTaskStatus.REVIEW
        and current.review_requested_at is not None
        and current.review_completed_at is None
        and current.review_session_id is None
    ):
        try:
            lessons = wm._lesson_context_payload(
                workspace, f"{current.title}\n{current.prompt}\n{trigger_report.message}"
            )
            wm._schedule_blind_review(
                workspace,
                current,
                trigger_report,
                lessons,
                restart_id=f"postsave-{uuid.uuid4().hex[:12]}",
            )
            return True, None
        except Exception as sched_exc:
            logger.exception(
                "Post-commit blind review scheduling failed for task %s after %s",
                current.id,
                error,
            )
            now = _now_for_manager(wm)
            block_snap = _snapshot_workspace(wm, current.workspace_id)
            reason = (
                f"Blind review could not be scheduled after persisting review state: {sched_exc}"
            )
            wm.tasks[current.id] = apply_task_update(
                current,
                {
                    "review_requested_at": None,
                    "review_completed_at": now,
                    "human_acceptance_requested_at": None,
                    "failure_reason": reason[:2000],
                    "updated_at": now,
                },
                cause="review_request",
            )
            try:
                _save_workspace_or_restore(wm, current.workspace_id, block_snap)
            except WorkspaceSavePostCommitError:
                pass
            except Exception:
                logger.exception(
                    "Failed to persist blocked review fallback for task %s", current.id
                )
            return False, cast(WorkspaceTask, wm.tasks[current.id])
    return False, None
