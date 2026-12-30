"""Atomic Task creation, binding reservations, spawn confirmation, rollback, and git snapshots."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ...models import (
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    TerminalTab,
    Workspace,
    WorkspaceTask,
    WorkspaceTaskCreate,
    WorkspaceTaskMode,
    WorkspaceTaskStatus,
)
from ...models.schema_domains.execution import validate_workspace_session_surface
from ...models.schemas import (
    TaskExecutionControl,
    TaskSourceReference,
)
from ...models.subagent import (
    Subagent,
    SubagentCreate,
)
from ..task_dependencies import require_task_dependencies
from ..task_transitions import apply_task_update
from ..work_pipeline import _run_git, provision_task_worktree, verify_isolated_linked_worktree
from ._state import (
    _SUPPORTED_TASK_CHAT_AGENTS,
    GitDeliverySnapshot,
    PreparedSubagentTask,
    ReplacementTaskFence,
    _classify_workspace_save_failure,
    _convergence_claims,
    _has_mailbox_events_for_task,
    _now_for_manager,
    _pending_followup_reservations,
    _pending_task_reservations,
    _pkg_attr,
    _release_task_reservation,
    _save_workspace_or_restore,
    _serialize_workspace_state_bytes,
    _snapshot_workspace,
    get_workspace_manager,
    logger,
)
from .predicates import (
    is_task_review_in_flight,
)

_COMPATIBLE_SUBAGENT_TASK_MODES = frozenset(
    {
        WorkspaceTaskMode.REVIEWED,
        WorkspaceTaskMode.DIRECT,
        WorkspaceTaskMode.SUBAGENT,
    }
)


def _resolve_workspace_for_task_create(
    wm: Any,
    *,
    attribution: Optional[Tuple[str, str]],
    cwd: str,
) -> Optional[Workspace]:
    if attribution is not None:
        ws = wm.workspaces.get(attribution[0])
        if isinstance(ws, Workspace):
            return ws
    find_ws = getattr(wm, "find_workspace_for_local_path", None)
    if callable(find_ws):
        ws = find_ws(cwd)
        if isinstance(ws, Workspace):
            return ws
    return None


def _validate_task_agent_type(agent_type: AgentType, error_cls: type[Exception]) -> AgentType:
    """Validate that ``agent_type`` is supported for Chat-surface WorkspaceTask linkage."""
    if agent_type not in _SUPPORTED_TASK_CHAT_AGENTS:
        raise error_cls(
            400,
            f"Agent type '{agent_type.value}' is not supported for WorkspaceTask-linked subagents",
        )
    try:
        validate_workspace_session_surface(agent_type, SessionKind.CHAT)
    except Exception as exc:
        raise error_cls(400, f"Invalid WorkspaceTask agent/surface combination: {exc}") from exc
    return agent_type


def _validate_existing_task_bindable(
    wm: Any,
    live: WorkspaceTask,
    *,
    subagent_id: str,
    active_subagents: Optional[Dict[str, Subagent]],
    error_cls: type[Exception],
) -> None:
    """Validate ownership, control, dependencies, mode, and session eligibility under lock."""
    if live.status == WorkspaceTaskStatus.DONE:
        raise error_cls(409, f"Workspace task {live.id} is already done")
    if live.execution_control != TaskExecutionControl.WORKSPACE:
        raise error_cls(
            409,
            f"Workspace task {live.id} is {live.execution_control.value}-controlled; "
            "hand it off to workspace execution before binding a subagent",
        )
    if live.task_mode not in _COMPATIBLE_SUBAGENT_TASK_MODES:
        raise error_cls(
            409,
            f"Workspace task {live.id} has incompatible mode {live.task_mode.value} "
            "for subagent binding",
        )
    try:
        require_task_dependencies(wm.tasks, live)
    except Exception as exc:
        raise error_cls(
            409, f"Workspace task {live.id} has unsatisfied dependencies: {exc}"
        ) from exc

    if is_task_review_in_flight(wm, live):
        raise error_cls(409, f"Workspace task {live.id} currently has a blind review in progress")

    reserved_by = _pending_task_reservations.get(live.id)
    if reserved_by is not None and reserved_by != subagent_id:
        raise error_cls(
            409,
            f"Workspace task {live.id} is currently being bound by another subagent ({reserved_by})",
        )
    if live.subagent_id and live.subagent_id != subagent_id:
        other = active_subagents.get(live.subagent_id) if active_subagents is not None else None
        if other is not None and not other.closed:
            raise error_cls(
                409,
                f"Workspace task {live.id} is already bound to active subagent {live.subagent_id}",
            )
        if live.status == WorkspaceTaskStatus.WORKING:
            raise error_cls(
                409,
                f"Workspace task {live.id} is already working under subagent {live.subagent_id}",
            )

    if live.session_id:
        sess = wm.sessions.get(live.session_id)
        if (
            sess is not None
            and not sess.archived
            and sess.status != ManagedSessionStatus.STOPPED
            and (
                live.status in {WorkspaceTaskStatus.WORKING, WorkspaceTaskStatus.REVIEW}
                or sess.current_task_id == live.id
                or sess.task_id == live.id
            )
        ):
            raise error_cls(
                409,
                f"Workspace task {live.id} is actively owned by session {live.session_id}",
            )


async def prepare_task_for_subagent(
    req: SubagentCreate,
    *,
    subagent_id: str,
    parent: Optional[TerminalTab],
    cwd: str,
    agent_type: AgentType,
    model: Optional[str],
    effort: Optional[str],
    fast: Optional[bool],
    attribution: Optional[Tuple[str, str]],
    env_preset: Optional[str] = None,
    error_cls: type[Exception],
    active_subagents: Optional[Dict[str, Subagent]] = None,
    replacement_fence: Optional[ReplacementTaskFence] = None,
) -> Optional[PreparedSubagentTask]:
    """Create or atomically bind a delivery WorkspaceTask (and optional isolated worktree)."""
    if not req.task_id and not req.create_task:
        return None
    # A preset resolved by SubagentService wins over the raw request field; the
    # task must persist it so continuation respawns with the same endpoint.
    resolved_env_preset = (env_preset or req.env_preset or "").strip() or None

    wm = get_workspace_manager()
    parent_id = parent.id if parent is not None else None
    source = (
        TaskSourceReference(kind="chat", tab_id=parent_id, agent_id=subagent_id)
        if parent_id
        else TaskSourceReference(kind="agent", agent_id=subagent_id)
    )

    validated_agent_type = _validate_task_agent_type(agent_type, error_cls)

    if req.task_id:
        initial = wm.tasks.get(req.task_id)
        if initial is None:
            raise error_cls(404, f"Workspace task {req.task_id} not found")
        workspace_id = initial.workspace_id
        workspace = wm.workspaces.get(workspace_id)
        if workspace is None:
            raise error_cls(404, f"Workspace {workspace_id} not found")

        # Phase 1: Atomically validate and claim reservation under workspace lock.
        needs_worktree = False
        task_for_worktree: Optional[WorkspaceTask] = None
        phase1_status: WorkspaceTaskStatus
        phase1_epoch: int
        phase1_cycle: int
        phase1_aborted_at: Optional[datetime]
        phase1_subagent_id: Optional[str]
        phase1_session_id: Optional[str]
        phase1_control: TaskExecutionControl
        async with wm.workspace_mutation_lock(workspace_id):
            live = wm.tasks.get(req.task_id)
            if live is None:
                raise error_cls(404, f"Workspace task {req.task_id} not found")
            if replacement_fence is not None:
                if (
                    _pending_followup_reservations.get(live.id)
                    != (
                        replacement_fence.reservation_token,
                        replacement_fence.expected_review_cycle + 1,
                    )
                    or live.manual_aborted_at is not None
                    or live.subagent_id != replacement_fence.expected_subagent_id
                    or live.execution_epoch != replacement_fence.expected_execution_epoch
                    or live.review_cycle != replacement_fence.expected_review_cycle
                    or live.status != replacement_fence.expected_status
                ):
                    raise error_cls(
                        409,
                        f"Workspace task {live.id} changed or was aborted before "
                        "replacement subagent bound",
                    )
            elif _pending_followup_reservations.get(live.id) is not None:
                raise error_cls(
                    409,
                    f"Workspace task {live.id} already has a follow-up transition in progress",
                )
            _validate_existing_task_bindable(
                wm,
                live,
                subagent_id=subagent_id,
                active_subagents=active_subagents,
                error_cls=error_cls,
            )
            if (
                live.task_mode == WorkspaceTaskMode.REVIEWED
                and workspace.target != ExecutionTarget.LOCAL
            ):
                raise error_cls(
                    400,
                    "Reviewed subagent tasks require a local workspace for independent blind review",
                )
            requires_worktree = bool(req.task_worktree or live.auto_worktree or live.worktree_path)
            if req.task_worktree and workspace.target != ExecutionTarget.LOCAL:
                raise error_cls(
                    400,
                    "Isolated git worktree provisioning requires a local workspace",
                )
            _pending_task_reservations[live.id] = subagent_id
            needs_worktree = bool(requires_worktree and workspace.target == ExecutionTarget.LOCAL)
            task_for_worktree = live
            phase1_status = live.status
            phase1_epoch = live.execution_epoch
            phase1_cycle = live.review_cycle
            phase1_aborted_at = live.manual_aborted_at
            phase1_subagent_id = live.subagent_id
            phase1_session_id = live.session_id
            phase1_control = live.execution_control

        # Phase 2: Verify or provision worktree outside lock while holding exclusive reservation.
        provisioned_wt_path: Optional[str] = None
        provisioned_wt_branch: Optional[str] = None
        if needs_worktree and task_for_worktree is not None:
            try:
                wt_path, wt_branch = await _pkg_attr(
                    "provision_task_worktree", provision_task_worktree
                )(workspace, task_for_worktree)
                verified_path, verified_branch = await verify_isolated_linked_worktree(
                    workspace.path, wt_path
                )
                provisioned_wt_path = verified_path
                provisioned_wt_branch = (
                    wt_branch
                    if wt_branch and wt_branch != "HEAD"
                    else (verified_branch if verified_branch != "HEAD" else None)
                )
            except BaseException as exc:
                _release_task_reservation(req.task_id, subagent_id)
                if isinstance(exc, Exception):
                    raise error_cls(400, f"Failed to provision task worktree: {exc}") from exc
                raise

        # Phase 3: Re-validate exact Phase 1 state under lock and commit transactionally.
        prepared_candidate: Optional[PreparedSubagentTask] = None
        try:
            async with wm.workspace_mutation_lock(workspace_id):
                live = wm.tasks.get(req.task_id)
                if live is None:
                    raise error_cls(404, f"Workspace task {req.task_id} not found")
                if _pending_task_reservations.get(live.id) != subagent_id:
                    raise error_cls(409, f"Reservation lost for Workspace task {live.id}")
                if (
                    live.status != phase1_status
                    or live.execution_epoch != phase1_epoch
                    or live.review_cycle != phase1_cycle
                    or live.manual_aborted_at != phase1_aborted_at
                    or live.subagent_id != phase1_subagent_id
                    or live.session_id != phase1_session_id
                    or live.execution_control != phase1_control
                ):
                    raise error_cls(
                        409,
                        f"Workspace task {live.id} changed concurrently before subagent dispatch",
                    )
                _validate_existing_task_bindable(
                    wm,
                    live,
                    subagent_id=subagent_id,
                    active_subagents=active_subagents,
                    error_cls=error_cls,
                )
                requires_worktree_live = bool(
                    req.task_worktree or live.auto_worktree or live.worktree_path
                )
                persisted_task_cwd: Optional[str] = live.cwd
                if requires_worktree_live and workspace.target == ExecutionTarget.LOCAL:
                    if not provisioned_wt_path or not os.path.isdir(provisioned_wt_path):
                        raise error_cls(
                            400,
                            f"Isolated worktree for Workspace task {live.id} could not be verified",
                        )
                    worktree_path = provisioned_wt_path
                    worktree_branch = provisioned_wt_branch or live.worktree_branch
                    effective_cwd = worktree_path
                else:
                    worktree_path = provisioned_wt_path or live.worktree_path
                    worktree_branch = provisioned_wt_branch or live.worktree_branch
                    if workspace.target == ExecutionTarget.LOCAL:
                        from ..workspace_identity import (
                            InvalidLocalAgentCwdError,
                            validate_local_agent_cwd_for_workspace,
                        )

                        member_paths = tuple(getattr(workspace, "member_paths", ()) or ())
                        if req.cwd is not None:
                            try:
                                validate_local_agent_cwd_for_workspace(
                                    workspace.path,
                                    cwd,
                                    member_paths=member_paths,
                                )
                            except InvalidLocalAgentCwdError as exc:
                                raise error_cls(
                                    400,
                                    f"Working directory '{cwd}' is outside bound "
                                    f"workspace '{workspace.name}': {exc}",
                                ) from exc

                        candidate_cwd = live.cwd or cwd
                        try:
                            validate_local_agent_cwd_for_workspace(
                                workspace.path,
                                candidate_cwd,
                                member_paths=member_paths,
                            )
                        except InvalidLocalAgentCwdError as exc:
                            if req.cwd is not None or live.cwd is not None:
                                raise error_cls(
                                    400,
                                    f"Working directory '{candidate_cwd}' is outside bound "
                                    f"workspace '{workspace.name}': {exc}",
                                ) from exc
                            # Caller inherited a parent tab cwd from a different repo; align
                            # both worker and blind reviewer onto the bound workspace root.
                            effective_cwd = workspace.path
                        else:
                            effective_cwd = candidate_cwd
                        if not live.auto_worktree:
                            persisted_task_cwd = effective_cwd
                    else:
                        effective_cwd = live.cwd or cwd

                ws_snapshot = _snapshot_workspace(wm, live.workspace_id)
                previous_snapshot = live.model_copy(deep=True)
                previous_session: Optional[ManagedSession] = None
                post_release_session_updated_at: Optional[datetime] = None
                if live.session_id:
                    existing_sess = wm.sessions.get(live.session_id)
                    if existing_sess is not None:
                        previous_session = existing_sess.model_copy(deep=True)
                    if hasattr(wm, "_release_task_session"):
                        wm._release_task_session(live)
                        after_release = wm.sessions.get(live.session_id)
                        if after_release is not None:
                            post_release_session_updated_at = after_release.updated_at
                now = _now_for_manager(wm)
                prior_round_consumed = (
                    live.status in {WorkspaceTaskStatus.REVIEW, WorkspaceTaskStatus.FAILED}
                    or live.reviewed_cycle >= live.review_cycle
                    or live.review_skipped_at is not None
                    or live.review_completed_at is not None
                    or live.human_acceptance_requested_at is not None
                    or live.failed_at is not None
                    or live.started_at is not None
                    or (live.id, int(live.review_cycle)) in _convergence_claims
                )
                next_cycle = live.review_cycle + 1 if prior_round_consumed else live.review_cycle
                cause = (
                    "continue"
                    if live.status in {WorkspaceTaskStatus.REVIEW, WorkspaceTaskStatus.FAILED}
                    else "dispatch"
                )
                update: Dict[str, Any] = {
                    "status": WorkspaceTaskStatus.WORKING,
                    "subagent_id": subagent_id,
                    "session_id": None,
                    "session_kind": SessionKind.CHAT,
                    "agent_type": validated_agent_type,
                    "model": model,
                    "effort": effort,
                    "fast": fast,
                    "env_preset": resolved_env_preset or live.env_preset,
                    "started_at": live.started_at or now,
                    "review_cycle": next_cycle,
                    "cwd": persisted_task_cwd,
                    "worktree_path": worktree_path,
                    "worktree_branch": worktree_branch,
                    "source": live.source or source,
                    "failure_reason": None,
                    "failed_at": None,
                    "manual_aborted_at": None,
                    "manual_abort_reason": None,
                    "review_requested_at": None,
                    "review_completed_at": None,
                    "review_skipped_at": None,
                    "review_skip_reason": None,
                    "human_acceptance_requested_at": None,
                    "human_accepted_at": None,
                    "updated_at": now,
                }
                committed = apply_task_update(live, update, cause=cause)
                wm.tasks[live.id] = committed
                prepared_candidate = PreparedSubagentTask(
                    task_id=committed.id,
                    workspace_id=workspace.id,
                    workspace_name=workspace.name,
                    effective_cwd=effective_cwd,
                    reserved_execution_epoch=committed.execution_epoch,
                    reserved_review_cycle=committed.review_cycle,
                    reserved_updated_at=committed.updated_at,
                    worktree_path=worktree_path,
                    worktree_branch=worktree_branch,
                    created_new=False,
                    previous_task=previous_snapshot,
                    previous_session=previous_session,
                    post_release_session_updated_at=post_release_session_updated_at,
                    reserved_task=committed.model_copy(deep=True),
                )
                try:
                    _save_workspace_or_restore(wm, live.workspace_id, ws_snapshot)
                except OSError as exc:
                    raise error_cls(
                        503, f"Failed to persist WorkspaceTask dispatch: {exc}"
                    ) from exc
        except BaseException:
            if prepared_candidate is not None:
                live_after = wm.tasks.get(prepared_candidate.task_id)
                if (
                    live_after is not None
                    and live_after.subagent_id == subagent_id
                    and live_after.status == WorkspaceTaskStatus.WORKING
                    and live_after.review_cycle == prepared_candidate.reserved_review_cycle
                ):
                    await asyncio.shield(
                        rollback_prepared_task(prepared_candidate, subagent_id=subagent_id)
                    )
            _release_task_reservation(req.task_id, subagent_id)
            raise

        assert prepared_candidate is not None
        return prepared_candidate

    # create_task=True
    workspace = _resolve_workspace_for_task_create(wm, attribution=attribution, cwd=cwd)
    if workspace is None:
        raise error_cls(
            400,
            f"Cannot create WorkspaceTask: no registered workspace matches cwd {cwd}",
        )
    first_line = req.prompt.strip().splitlines()[0][:120]
    title = (req.task_title or req.name or first_line or "Subagent delivery task").strip()
    mode = WorkspaceTaskMode(req.task_mode or "reviewed")
    if mode == WorkspaceTaskMode.REVIEWED and workspace.target != ExecutionTarget.LOCAL:
        raise error_cls(
            400,
            "Reviewed subagent tasks require a local workspace for independent blind review",
        )
    task_cwd: Optional[str] = None
    effective_cwd = cwd
    if not req.task_worktree and workspace.target == ExecutionTarget.LOCAL:
        from ..workspace_identity import (
            InvalidLocalAgentCwdError,
            validate_local_agent_cwd_for_workspace,
        )

        try:
            validate_local_agent_cwd_for_workspace(
                workspace.path,
                cwd,
                member_paths=tuple(getattr(workspace, "member_paths", ()) or ()),
            )
        except InvalidLocalAgentCwdError as exc:
            if req.cwd is not None:
                raise error_cls(
                    400,
                    f"Working directory '{cwd}' is outside workspace '{workspace.name}': {exc}",
                ) from exc
            task_cwd = workspace.path
            effective_cwd = workspace.path
        else:
            task_cwd = cwd
            effective_cwd = cwd

    create_payload = WorkspaceTaskCreate(
        title=title,
        prompt=req.prompt,
        goal=req.task_goal,
        agent_type=validated_agent_type,
        session_kind=SessionKind.CHAT,
        task_mode=mode,
        execution_control=TaskExecutionControl.WORKSPACE,
        auto_worktree=bool(req.task_worktree),
        auto_accept_on_pass=req.auto_accept_on_pass,
        cwd=task_cwd,
        source=source,
        model=model,
        effort=effort,
        fast=fast,
        env_preset=resolved_env_preset,
    )
    if req.task_worktree and workspace.target != ExecutionTarget.LOCAL:
        raise error_cls(
            400,
            "Isolated git worktree provisioning requires a local workspace",
        )
    async with wm.workspace_mutation_lock(workspace.id):
        before_task_ids = set(wm.tasks.keys())
        create_ws_snapshot = _snapshot_workspace(wm, workspace.id)
        try:
            created_task = wm.create_task(workspace.id, create_payload)
        except BaseException as exc:
            expected_after_create = (
                _serialize_workspace_state_bytes(wm, workspace.id)
                if create_ws_snapshot is not None and create_ws_snapshot.readback_supported
                else None
            )
            create_outcome = _classify_workspace_save_failure(
                wm, workspace.id, create_ws_snapshot, expected_after_create
            )
            if create_outcome == "uncommitted":
                restore_fn = getattr(wm, "_restore_report_intake_workspace", None)
                if (
                    create_ws_snapshot is not None
                    and create_ws_snapshot.state_snapshot is not None
                    and callable(restore_fn)
                ):
                    restore_fn(workspace.id, create_ws_snapshot.state_snapshot)
            else:
                orphan_ids = [
                    tid
                    for tid in (set(wm.tasks.keys()) - before_task_ids)
                    if wm.tasks.get(tid) is not None and wm.tasks[tid].workspace_id == workspace.id
                ]
                if orphan_ids:
                    comp_snap = _snapshot_workspace(wm, workspace.id)
                    for tid in orphan_ids:
                        wm.tasks.pop(tid, None)
                    try:
                        _save_workspace_or_restore(wm, workspace.id, comp_snap)
                    except Exception:
                        logger.error(
                            "Failed to durably compensate post-commit create_task orphan(s) %s",
                            orphan_ids,
                            exc_info=True,
                        )
            if isinstance(exc, OSError):
                raise error_cls(503, f"Failed to persist WorkspaceTask: {exc}") from exc
            if isinstance(exc, Exception):
                raise error_cls(400, f"Failed to create WorkspaceTask: {exc}") from exc
            raise
        _pending_task_reservations[created_task.id] = subagent_id

    async def _cleanup_unstarted_created_task() -> None:
        async with wm.workspace_mutation_lock(workspace.id):
            if wm.tasks.get(created_task.id) == created_task and not _has_mailbox_events_for_task(
                wm, workspace.id, created_task.id
            ):
                ws_snap = _snapshot_workspace(wm, workspace.id)
                wm.tasks.pop(created_task.id, None)
                _save_workspace_or_restore(wm, workspace.id, ws_snap)

    worktree_path = created_task.worktree_path
    worktree_branch = created_task.worktree_branch
    if req.task_worktree:
        try:
            wt_path, wt_branch = await _pkg_attr(
                "provision_task_worktree", provision_task_worktree
            )(workspace, created_task)
            verified_path, verified_branch = await verify_isolated_linked_worktree(
                workspace.path, wt_path
            )
        except BaseException as exc:
            _release_task_reservation(created_task.id, subagent_id)
            try:
                await asyncio.shield(_cleanup_unstarted_created_task())
            except Exception:
                logger.debug(
                    "Failed to clean up newly created task %s after provisioning failure",
                    created_task.id,
                    exc_info=True,
                )
            if isinstance(exc, Exception):
                raise error_cls(400, f"Failed to provision isolated task worktree: {exc}") from exc
            raise
        worktree_path = verified_path
        worktree_branch = (
            wt_branch
            if wt_branch and wt_branch != "HEAD"
            else (verified_branch if verified_branch != "HEAD" else None)
        )
        effective_cwd = verified_path

    prepared_created: Optional[PreparedSubagentTask] = None
    try:
        async with wm.workspace_mutation_lock(workspace.id):
            live = wm.tasks.get(created_task.id)
            if live is None:
                raise error_cls(503, f"Created WorkspaceTask {created_task.id} disappeared")
            if _pending_task_reservations.get(created_task.id) != subagent_id:
                raise error_cls(409, f"Reservation lost for WorkspaceTask {created_task.id}")
            if (
                live.status != WorkspaceTaskStatus.TODO
                or live.execution_epoch != created_task.execution_epoch
                or live.review_cycle != created_task.review_cycle
                or live.execution_control != TaskExecutionControl.WORKSPACE
                or live.session_id is not None
                or live.subagent_id not in (None, subagent_id)
                or live.manual_aborted_at is not None
            ):
                raise error_cls(
                    409,
                    f"Created WorkspaceTask {created_task.id} changed concurrently before "
                    "subagent dispatch",
                )
            _validate_existing_task_bindable(
                wm,
                live,
                subagent_id=subagent_id,
                active_subagents=active_subagents,
                error_cls=error_cls,
            )
            ws_snapshot = _snapshot_workspace(wm, workspace.id)
            now = _now_for_manager(wm)
            committed = apply_task_update(
                live,
                {
                    "status": WorkspaceTaskStatus.WORKING,
                    "subagent_id": subagent_id,
                    "session_id": None,
                    "started_at": now,
                    "worktree_path": worktree_path,
                    "worktree_branch": worktree_branch,
                    "updated_at": now,
                },
                cause="dispatch",
            )
            wm.tasks[live.id] = committed
            prepared_created = PreparedSubagentTask(
                task_id=committed.id,
                workspace_id=workspace.id,
                workspace_name=workspace.name,
                effective_cwd=effective_cwd,
                reserved_execution_epoch=committed.execution_epoch,
                reserved_review_cycle=committed.review_cycle,
                reserved_updated_at=committed.updated_at,
                worktree_path=worktree_path,
                worktree_branch=worktree_branch,
                created_new=True,
                previous_task=None,
                reserved_task=committed.model_copy(deep=True),
            )
            try:
                _save_workspace_or_restore(wm, workspace.id, ws_snapshot)
            except OSError as exc:
                raise error_cls(503, f"Failed to persist WorkspaceTask dispatch: {exc}") from exc
    except BaseException:
        try:
            live_after = wm.tasks.get(created_task.id)
            if (
                prepared_created is not None
                and live_after is not None
                and live_after.subagent_id == subagent_id
                and live_after.status == WorkspaceTaskStatus.WORKING
                and live_after.review_cycle == prepared_created.reserved_review_cycle
            ):
                await asyncio.shield(
                    rollback_prepared_task(prepared_created, subagent_id=subagent_id)
                )
            else:
                await asyncio.shield(_cleanup_unstarted_created_task())
        except Exception:
            logger.debug(
                "Failed to clean up newly created task %s after dispatch failure",
                created_task.id,
                exc_info=True,
            )
        finally:
            _release_task_reservation(created_task.id, subagent_id)
        raise

    assert prepared_created is not None
    return prepared_created


async def confirm_prepared_task_for_spawn(
    prepared: Optional[PreparedSubagentTask],
    subagent_id: str,
) -> bool:
    """Revalidate ownership, epoch, control, cycle, and active status immediately before spawn."""
    if prepared is None:
        return True
    _release_task_reservation(prepared.task_id, subagent_id)
    wm = get_workspace_manager()
    async with wm.workspace_mutation_lock(prepared.workspace_id):
        live = wm.tasks.get(prepared.task_id)
        if (
            live is None
            or live.subagent_id != subagent_id
            or live.execution_control != TaskExecutionControl.WORKSPACE
            or live.session_id is not None
            or live.execution_epoch != prepared.reserved_execution_epoch
            or live.review_cycle != prepared.reserved_review_cycle
            or live.status != WorkspaceTaskStatus.WORKING
            or live.manual_aborted_at is not None
        ):
            return False
        return True


async def rollback_prepared_task(
    prepared: Optional[PreparedSubagentTask],
    *,
    subagent_id: str,
) -> None:
    """Compare-and-set rollback: reverse only WORKING state still owned by ``subagent_id``."""
    if prepared is None:
        return
    _release_task_reservation(prepared.task_id, subagent_id)
    try:
        wm = get_workspace_manager()
        async with wm.workspace_mutation_lock(prepared.workspace_id):
            live = wm.tasks.get(prepared.task_id)
            if live is None:
                # Task was explicitly deleted concurrently; never resurrect it.
                return
            if (
                live.subagent_id != subagent_id
                or live.execution_epoch != prepared.reserved_execution_epoch
                or live.execution_control != TaskExecutionControl.WORKSPACE
                or live.session_id is not None
                or live.manual_aborted_at is not None
            ):
                # Task was aborted, handed off, reassigned, or superseded; never clobber newer state.
                return
            if (
                live.status != WorkspaceTaskStatus.WORKING
                or live.review_cycle != prepared.reserved_review_cycle
            ):
                # Strict CAS mismatch: a concurrent transition already moved the task out of
                # our reserved WORKING cycle; return with zero mutation.
                return

            ws_snapshot = _snapshot_workspace(wm, prepared.workspace_id)
            task_unchanged = (
                live == prepared.reserved_task
                if prepared.reserved_task is not None
                else live.updated_at == prepared.reserved_updated_at
            )
            if prepared.created_new:
                if task_unchanged and not _has_mailbox_events_for_task(
                    wm, prepared.workspace_id, prepared.task_id
                ):
                    wm.tasks.pop(prepared.task_id, None)
                    _save_workspace_or_restore(wm, prepared.workspace_id, ws_snapshot)
                else:
                    # User edited metadata or TaskMailbox committed follow-up state while still in
                    # our reserved WORKING cycle; release subagent binding and preserve the task.
                    now = _now_for_manager(wm)
                    wm.tasks[live.id] = apply_task_update(
                        live,
                        {
                            "status": WorkspaceTaskStatus.TODO,
                            "subagent_id": None,
                            "updated_at": now,
                        },
                        cause="abort",
                    )
                    _save_workspace_or_restore(wm, prepared.workspace_id, ws_snapshot)
                return

            if prepared.previous_task is not None:
                prev = prepared.previous_task
                if task_unchanged:
                    wm.tasks[prepared.task_id] = prev
                else:
                    # Preserve concurrent metadata & TaskMailbox outbox edits while restoring all
                    # owned lifecycle, execution surface, approval/failure, and session fields.
                    now = _now_for_manager(wm)
                    wm.tasks[live.id] = apply_task_update(
                        live,
                        {
                            "status": prev.status,
                            "subagent_id": prev.subagent_id,
                            "session_id": prev.session_id,
                            "session_kind": prev.session_kind,
                            "agent_type": prev.agent_type,
                            "model": prev.model,
                            "effort": prev.effort,
                            "fast": prev.fast,
                            "started_at": prev.started_at,
                            "review_cycle": prev.review_cycle,
                            "cwd": prev.cwd,
                            "worktree_path": prev.worktree_path,
                            "worktree_branch": prev.worktree_branch,
                            "source": prev.source,
                            "failure_reason": prev.failure_reason,
                            "failed_at": prev.failed_at,
                            "manual_aborted_at": prev.manual_aborted_at,
                            "manual_abort_reason": prev.manual_abort_reason,
                            "review_requested_at": prev.review_requested_at,
                            "review_completed_at": prev.review_completed_at,
                            "review_skipped_at": prev.review_skipped_at,
                            "review_skip_reason": prev.review_skip_reason,
                            "human_acceptance_requested_at": prev.human_acceptance_requested_at,
                            "human_accepted_at": prev.human_accepted_at,
                            "updated_at": now,
                        },
                        cause=("abort" if prev.status == WorkspaceTaskStatus.TODO else "manual"),
                    )
                if prepared.previous_session is not None:
                    live_sess = wm.sessions.get(prepared.previous_session.id)
                    if (
                        live_sess is not None
                        and live_sess.current_task_id is None
                        and live_sess.task_id is None
                        and (
                            prepared.post_release_session_updated_at is None
                            or live_sess.updated_at == prepared.post_release_session_updated_at
                        )
                    ):
                        wm.sessions[prepared.previous_session.id] = live_sess.model_copy(
                            update={
                                "task_id": prepared.previous_session.task_id,
                                "current_task_id": prepared.previous_session.current_task_id,
                                "status": prepared.previous_session.status,
                                "runtime_status": prepared.previous_session.runtime_status,
                                "updated_at": prepared.previous_session.updated_at,
                            }
                        )
                _save_workspace_or_restore(wm, prepared.workspace_id, ws_snapshot)
    except Exception:
        logger.exception("Failed to roll back prepared WorkspaceTask %s", prepared.task_id)


async def collect_git_delivery_snapshot(cwd: Optional[str]) -> GitDeliverySnapshot:
    """Best-effort bounded snapshot of git branch, HEAD, and changed files."""
    if not cwd or not os.path.isdir(cwd):
        return GitDeliverySnapshot()
    try:
        rc_inside, inside_out, _ = await _run_git(
            ["rev-parse", "--is-inside-work-tree"], cwd=cwd, timeout=5.0
        )
        if rc_inside != 0 or inside_out.strip().lower() != "true":
            return GitDeliverySnapshot()
        rc_branch, branch_out, _ = await _run_git(
            ["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, timeout=5.0
        )
        rc_sha, sha_out, _ = await _run_git(["rev-parse", "--short", "HEAD"], cwd=cwd, timeout=5.0)
        rc_status, status_out, _ = await _run_git(
            ["status", "--porcelain=v1", "-z"],
            cwd=cwd,
            timeout=5.0,
            strip_output=False,
        )
        branch = branch_out.strip() if rc_branch == 0 and branch_out.strip() else None
        head_sha = sha_out.strip() if rc_sha == 0 and sha_out.strip() else None
        changed: List[str] = []
        dirty_count = 0
        if rc_status == 0 and status_out:
            entries = status_out.split("\x00")
            idx = 0
            while idx < len(entries):
                entry = entries[idx]
                idx += 1
                if not entry:
                    continue
                if len(entry) >= 3 and entry[2] == " ":
                    xy = entry[:2]
                    path_part = entry[3:]
                    dirty_count += 1
                    if ("R" in xy or "C" in xy) and idx < len(entries):
                        # In porcelain=v1 -z, rename/copy emits destination then source path.
                        idx += 1
                    if path_part and path_part not in changed:
                        changed.append(path_part)
        diff_stat = ""
        if branch and branch not in {"main", "master", "develop", "HEAD"}:
            base_commit = ""
            for ref in ("main", "master", "origin/main", "origin/master"):
                rc_mb, mb_out, _ = await _run_git(["merge-base", "HEAD", ref], cwd=cwd, timeout=5.0)
                if rc_mb == 0 and mb_out.strip():
                    base_commit = mb_out.strip()
                    break
            if base_commit:
                rc_names, names_out, _ = await _run_git(
                    ["diff", "--name-only", f"{base_commit}..HEAD"], cwd=cwd, timeout=5.0
                )
                if rc_names == 0 and names_out:
                    for fname in names_out.splitlines():
                        cleaned = fname.strip()
                        if cleaned and cleaned not in changed:
                            changed.append(cleaned)
                rc_stat, stat_out, _ = await _run_git(
                    ["diff", "--stat", f"{base_commit}..HEAD"], cwd=cwd, timeout=5.0
                )
                if rc_stat == 0 and stat_out:
                    diff_stat = stat_out.strip()[:1200]
        return GitDeliverySnapshot(
            branch=branch,
            head_sha=head_sha,
            dirty_count=dirty_count,
            changed_files=changed[:50],
            diff_stat=diff_stat,
        )
    except Exception:
        logger.debug("Git delivery snapshot failed for %s", cwd, exc_info=True)
        return GitDeliverySnapshot()
