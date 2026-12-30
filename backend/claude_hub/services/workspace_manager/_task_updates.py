"""Task updates and task-record writing."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from claude_hub.models import GoalPacket
from claude_hub.models.schemas import validate_workspace_session_surface
from claude_hub.services import workspace_identity
from claude_hub.services.subagent_task_lifecycle import (
    active_subagent_blocking_reason,
    cancel_active_task_review,
    on_task_closed,
)
from claude_hub.services.task_transitions import apply_task_update

from ..local_storage import read_document
from ..task_dependencies import require_task_dependencies, validate_task_dependencies
from ..task_graph import reparent_task
from ._attachments import _PreparedWorkspaceAttachment
from ._constants import *  # noqa: F401,F403


@dataclass(frozen=True)
class _TaskEditPlan:
    update: dict[str, Any]
    descendants: dict[str, dict[str, Any]]
    prepared_attachments: list[_PreparedWorkspaceAttachment]
    removed_attachments: list[WorkspaceAttachment]


from ._base import _WorkspaceManagerBase


class _TaskUpdatesMixin(_WorkspaceManagerBase):
    async def update_task_status(
        self,
        task_id: str,
        status: WorkspaceTaskStatus,
    ) -> WorkspaceTask:
        return await self.update_task(task_id, WorkspaceTaskUpdate(status=status))

    def _prepare_task_edit(
        self, task: WorkspaceTask, payload: WorkspaceTaskUpdate, now: datetime
    ) -> _TaskEditPlan:
        update: dict[str, Any] = {"updated_at": now}
        if not self._workspace_owns_task(task):
            update["progress_revision"] = task.progress_revision + 1

        # Determine which fields require todo status
        has_todo_only_fields = any(
            [
                payload.title is not None,
                payload.prompt is not None,
                payload.add_attachments is not None,
                payload.removed_attachment_ids is not None,
                payload.related_task_id is not None,
                payload.clear_context is not None,
                payload.session_id is not None,
                payload.session_kind is not None,
                payload.parent_task_id is not None,
                payload.depends_on_task_ids is not None,
                payload.recipe is not None,
                "infowall_demand_id" in payload.model_fields_set,
                payload.auto_worktree is not None,
                payload.auto_push_remote is not None,
                "agent_tag" in payload.model_fields_set,
                payload.agent_type is not None,
                "model" in payload.model_fields_set,
                "effort" in payload.model_fields_set,
                "fast" in payload.model_fields_set,
                "env_preset" in payload.model_fields_set,
                "cwd" in payload.model_fields_set,
            ]
        )

        if has_todo_only_fields:
            if task.status != WorkspaceTaskStatus.TODO:
                raise ValueError("Only todo tasks can be edited")

        if payload.depends_on_task_ids is not None:
            update["depends_on_task_ids"] = validate_task_dependencies(
                self.tasks, task.workspace_id, task.id, payload.depends_on_task_ids
            )
        if payload.status in (WorkspaceTaskStatus.QUEUED, WorkspaceTaskStatus.WORKING):
            if task.status != WorkspaceTaskStatus.WORKING:
                require_task_dependencies(self.tasks, task.model_copy(update=update))

        # Compute effective title and prompt
        effective_title = task.title
        effective_prompt = task.prompt
        if payload.title is not None:
            effective_title = payload.title.strip()
            update["title"] = effective_title
        if payload.prompt is not None:
            effective_prompt = payload.prompt.strip()
            update["prompt"] = effective_prompt

        # Title validation
        if payload.title is not None and not effective_title:
            raise ValueError("Task title is required")

        prepared_attachments: list[_PreparedWorkspaceAttachment] = []
        removed_attachments: list[WorkspaceAttachment] = []
        effective_attachments = task.attachments
        if payload.add_attachments is not None or payload.removed_attachment_ids is not None:
            remove_set = set(payload.removed_attachment_ids or [])
            removed_attachments = [a for a in task.attachments if a.id in remove_set]
            effective_attachments = [a for a in task.attachments if a.id not in remove_set]
            prepared_attachments = self._prepare_attachments(
                task.workspace_id, task.id, payload.add_attachments or []
            )
            effective_attachments.extend(item.attachment for item in prepared_attachments)
            update["attachments"] = effective_attachments

        # Combined prompt + attachments validation for todo-only edits
        if has_todo_only_fields and not effective_prompt.strip() and not effective_attachments:
            raise ValueError("Task description is required")

        # Handle related_task_id for todo tasks
        if payload.related_task_id is not None:
            related_id = payload.related_task_id or None
            if related_id and related_id not in self.tasks:
                raise KeyError(related_id)
            if related_id == task.id:
                raise ValueError("A task cannot be related to itself")
            update["related_task_id"] = related_id

        staged_reparent: dict[str, dict[str, Any]] = {}
        if payload.parent_task_id is not None:
            staged_reparent = reparent_task(self.tasks, task, payload.parent_task_id or None)
            update.update(staged_reparent.pop(task.id))

        # Handle clear_context for todo tasks
        if payload.clear_context is not None:
            update["clear_context"] = payload.clear_context

        # Handle session_id (dispatch target hint) for todo tasks
        if payload.session_id is not None:
            if payload.session_id:
                session = self.sessions.get(payload.session_id)
                if not session or session.workspace_id != task.workspace_id:
                    raise KeyError(payload.session_id)
                if session.role not in {
                    WorkspaceSessionRole.ORCHESTRATOR,
                    WorkspaceSessionRole.WORKER,
                }:
                    raise ValueError("Tasks can only be assigned to workspace agents")
                update["session_id"] = payload.session_id
            else:
                update["session_id"] = None
        effective_agent_type = payload.agent_type or task.agent_type
        if payload.agent_type is not None:
            update["agent_type"] = payload.agent_type
        selected_session_id = update.get("session_id", task.session_id)
        selected_session = self.sessions.get(selected_session_id) if selected_session_id else None
        if payload.session_kind is not None:
            update["session_kind"] = payload.session_kind
        elif payload.session_id and selected_session is not None:
            update["session_kind"] = selected_session.session_kind
        elif (
            selected_session is None
            and payload.agent_type is not None
            and effective_agent_type in {AgentType.MASO, AgentType.ANTIGRAVITY}
        ):
            update["session_kind"] = SessionKind.CHAT
        if selected_session is not None and (
            payload.session_kind is not None
            or payload.session_id is not None
            or payload.agent_type is not None
        ):
            if (
                payload.agent_type is not None
                and selected_session.agent_type != effective_agent_type
            ):
                raise ValueError("The selected agent does not match the Task provider")
            if selected_session.session_kind != update.get("session_kind", task.session_kind):
                raise ValueError("The selected agent does not match the Task execution surface")
        if "agent_tag" in payload.model_fields_set:
            update["agent_tag"] = payload.agent_tag
        if "infowall_demand_id" in payload.model_fields_set:
            update["infowall_demand_id"] = (payload.infowall_demand_id or "").strip() or None
        planned_cwd = (
            ((payload.cwd or "").strip() or None) if "cwd" in payload.model_fields_set else task.cwd
        )
        if payload.recipe is not None:
            update["recipe"] = payload.recipe
            if payload.recipe == WorkspaceTaskRecipe.SPEC_IMPLEMENT_REVIEW:
                if payload.auto_worktree is None:
                    update["auto_worktree"] = False if planned_cwd is not None else True
                if payload.auto_push_remote is None:
                    update["auto_push_remote"] = bool(task.auto_push_remote)
            elif payload.recipe == WorkspaceTaskRecipe.TRIAGE_DIAGNOSE:
                if payload.task_mode is None:
                    update["task_mode"] = WorkspaceTaskMode.SUBAGENT
                    update["autonomy_policy"] = None
                    update["autonomous_run"] = None
                if (
                    payload.session_kind is None
                    and not selected_session_id
                    and effective_agent_type
                    in {
                        AgentType.CLAUDE,
                        AgentType.CODEX,
                        AgentType.CURSOR,
                        AgentType.MASO,
                        AgentType.ANTIGRAVITY,
                    }
                ):
                    update["session_kind"] = SessionKind.CHAT
        if (
            payload.agent_type is not None
            or payload.session_kind is not None
            or "session_kind" in update
        ):
            validate_workspace_session_surface(
                effective_agent_type, update.get("session_kind", task.session_kind)
            )
        if payload.auto_worktree is not None:
            update["auto_worktree"] = payload.auto_worktree
        if payload.auto_push_remote is not None:
            update["auto_push_remote"] = payload.auto_push_remote
        if "auto_accept_on_pass" in payload.model_fields_set:
            update["auto_accept_on_pass"] = payload.auto_accept_on_pass
        if "model" in payload.model_fields_set:
            update["model"] = (payload.model or "").strip() or None
        if "effort" in payload.model_fields_set:
            update["effort"] = (payload.effort or "").strip() or None
        if "fast" in payload.model_fields_set:
            update["fast"] = payload.fast
        if "env_preset" in payload.model_fields_set:
            update["env_preset"] = (payload.env_preset or "").strip() or None
        if "cwd" in payload.model_fields_set:
            next_cwd = (payload.cwd or "").strip() or None
            if next_cwd is not None:
                workspace = self.workspaces.get(task.workspace_id)
                if workspace is not None and workspace.target == ExecutionTarget.LOCAL:
                    workspace_identity.reject_relative_local_path(next_cwd, field="cwd")
                    try:
                        workspace_identity.validate_local_agent_cwd_for_workspace(
                            workspace.path,
                            next_cwd,
                            member_paths=workspace.member_paths,
                        )
                    except workspace_identity.InvalidLocalAgentCwdError as exc:
                        raise ValueError(str(exc)) from None
                    next_cwd = str(Path(next_cwd).expanduser().resolve())
            update["cwd"] = next_cwd
        effective_auto_wt = update.get("auto_worktree", task.auto_worktree)
        effective_cwd = update.get("cwd", task.cwd)
        if effective_auto_wt and effective_cwd:
            raise ValueError("Cannot combine auto_worktree=True with an explicit task cwd")
        contract_fields_touched = bool(
            {"goal", "done_when", "out_of_scope"} & payload.model_fields_set
        )
        if contract_fields_touched:
            existing_gp = task.goal_packet
            fallback_goal = (
                task.goal
                if task.goal is not None
                else ((existing_gp.objective or "").strip() or None if existing_gp else None)
            )
            fallback_done_when = (
                list(task.done_when)
                if task.done_when
                else (list(existing_gp.acceptance_criteria) if existing_gp else [])
            )
            fallback_out_of_scope = (
                list(task.out_of_scope)
                if task.out_of_scope
                else (list(existing_gp.out_of_scope) if existing_gp else [])
            )
            next_goal = (
                ((payload.goal or "").strip() or None)
                if "goal" in payload.model_fields_set
                else fallback_goal
            )
            next_done_when = (
                [item.strip() for item in (payload.done_when or []) if item.strip()]
                if "done_when" in payload.model_fields_set
                else fallback_done_when
            )
            next_out_of_scope = (
                [item.strip() for item in (payload.out_of_scope or []) if item.strip()]
                if "out_of_scope" in payload.model_fields_set
                else fallback_out_of_scope
            )
            update["goal"] = next_goal
            update["done_when"] = next_done_when
            update["out_of_scope"] = next_out_of_scope
            if "goal_packet" not in payload.model_fields_set:
                if next_goal or next_done_when or next_out_of_scope:
                    if existing_gp is not None:
                        gp_status = (
                            existing_gp.status
                            if existing_gp.status == GoalPacketStatus.PENDING_REVIEW
                            else GoalPacketStatus.APPROVED
                        )
                        update["goal_packet"] = existing_gp.model_copy(
                            update={
                                "status": gp_status,
                                "objective": next_goal or effective_title,
                                "acceptance_criteria": next_done_when,
                                "out_of_scope": next_out_of_scope,
                                "updated_at": now,
                            }
                        )
                    elif next_goal or next_done_when:
                        update["goal_packet"] = GoalPacket(
                            status=GoalPacketStatus.APPROVED,
                            objective=next_goal or effective_title,
                            acceptance_criteria=next_done_when,
                            out_of_scope=next_out_of_scope,
                            created_at=now,
                            updated_at=now,
                        )
                elif existing_gp is not None:
                    if existing_gp.status == GoalPacketStatus.PENDING_REVIEW:
                        update["goal_packet"] = existing_gp.model_copy(
                            update={
                                "objective": effective_title,
                                "acceptance_criteria": [],
                                "out_of_scope": [],
                                "updated_at": now,
                            }
                        )
                    else:
                        update["goal_packet"] = None
        if payload.goal_packet is not None:
            update["goal_packet"] = payload.goal_packet
        if payload.review_profiles is not None:
            update["review_profiles"] = payload.review_profiles
        if payload.execution_complexity is not None:
            update["execution_complexity"] = payload.execution_complexity
        if payload.task_mode is not None:
            update["task_mode"] = payload.task_mode
            if payload.task_mode == WorkspaceTaskMode.AUTONOMOUS:
                policy = payload.autonomy_policy or task.autonomy_policy or AutonomyPolicy()
                update["autonomy_policy"] = policy
                update["autonomous_run"] = (
                    payload.autonomous_run
                    or task.autonomous_run
                    or self._default_autonomous_run(task.id, policy.max_iterations)
                )
            else:
                update["autonomy_policy"] = None
                update["autonomous_run"] = None
        elif payload.autonomy_policy is not None:
            update["autonomy_policy"] = payload.autonomy_policy
            if task.task_mode == WorkspaceTaskMode.AUTONOMOUS:
                update["autonomous_run"] = task.autonomous_run or self._default_autonomous_run(
                    task.id, payload.autonomy_policy.max_iterations
                )
        elif payload.autonomous_run is not None:
            update["autonomous_run"] = payload.autonomous_run
        status = payload.status
        if status is not None:
            if (
                status != task.status
                and status != WorkspaceTaskStatus.DONE
                and self._workspace_owns_task(task)
            ):
                blocking_reason = active_subagent_blocking_reason(task, wm=self)
                if blocking_reason:
                    raise ValueError(blocking_reason)
            update["status"] = status
            if status == WorkspaceTaskStatus.QUEUED:
                update["queued_at"] = task.queued_at or now
            elif status == WorkspaceTaskStatus.WORKING:
                update["started_at"] = task.started_at or now
                update["human_acceptance_requested_at"] = None
                update["human_accepted_at"] = None
                update["closed_reason"] = None
                update["archive_closure"] = None
            elif status == WorkspaceTaskStatus.REVIEW:
                if task.subagent_id and not task.session_id and self._workspace_owns_task(task):
                    if task.status in {WorkspaceTaskStatus.WORKING, WorkspaceTaskStatus.QUEUED}:
                        raise ValueError(
                            "Cannot manually move an active subagent-backed task to review "
                            "while execution is in progress; wait for completion or cancel "
                            "the subagent first."
                        )
                    update["reviewed_at"] = task.reviewed_at or now
                    if task.task_mode == WorkspaceTaskMode.REVIEWED:
                        # Never grant new approval eligibility via manual PATCH (cross-status
                        # or same-status) without genuine prior approval eligibility.
                        update["human_acceptance_requested_at"] = task.human_acceptance_requested_at
                    else:
                        update["human_acceptance_requested_at"] = (
                            task.human_acceptance_requested_at or now
                        )
                    update["closed_reason"] = None
                    update["archive_closure"] = None
                else:
                    update["reviewed_at"] = now
                    update["human_acceptance_requested_at"] = (
                        task.human_acceptance_requested_at or now
                    )
                    update["closed_reason"] = None
                    update["archive_closure"] = None
            elif status == WorkspaceTaskStatus.DONE:
                # Saving a done task as done again is not a new completion.
                already_done = task.status == WorkspaceTaskStatus.DONE
                update["completed_at"] = (task.completed_at if already_done else None) or now
                update["human_accepted_at"] = now
                update["closed_reason"] = "accepted"
                update["archive_closure"] = None

        return _TaskEditPlan(
            update=update,
            descendants=staged_reparent,
            prepared_attachments=prepared_attachments,
            removed_attachments=removed_attachments,
        )

    def _read_task_edit_state(self, workspace_id: str) -> bytes | None:
        try:
            return json.dumps(
                read_document(self._workspace_state_file(workspace_id)), indent=2
            ).encode()
        except FileNotFoundError:
            return None

    def _save_task_edit_state(
        self, workspace_id: str, before: bytes | None, expected: bytes
    ) -> tuple[Literal["committed", "uncommitted", "unknown"], BaseException | None]:
        try:
            self._save_workspace_state(workspace_id)
        except BaseException as error:
            try:
                actual = self._read_task_edit_state(workspace_id)
            except BaseException as read_error:
                logger.error(
                    "Task edit readback failed workspace_id=%s save_error=%s read_error=%s",
                    workspace_id,
                    type(error).__name__,
                    type(read_error).__name__,
                )
                # Failure classification must not turn an interrupt into an I/O error.
                if not isinstance(error, Exception):
                    return "unknown", error
                return "unknown", read_error
            if actual == expected:
                return "committed", error
            if actual == before:
                return "uncommitted", error
            return "unknown", error
        return "committed", None

    def _cleanup_removed_task_attachments(self, attachments: list[WorkspaceAttachment]) -> None:
        # Another Task or a later edit may still reference a removed path.
        referenced = {
            Path(attachment.path) for task in self.tasks.values() for attachment in task.attachments
        }
        for attachment in attachments:
            path = Path(attachment.path)
            if path in referenced:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to delete removed attachment file: %s", path, exc_info=True)

    async def _update_task_workspace_fields(
        self,
        task_id: str,
        payload: WorkspaceTaskUpdate,
        *,
        precondition: Callable[[WorkspaceTask], bool] | None = None,
    ) -> WorkspaceTask:
        task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        async with self.workspace_mutation_lock(task.workspace_id):
            task = self.tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if precondition is not None and not precondition(task):
                return task
            now = self._runtime_now()
            plan = self._prepare_task_edit(task, payload, now)
            before = self._read_task_edit_state(task.workspace_id)
            snapshot = self._snapshot_report_intake_workspace(task.workspace_id)
            created_paths: list[Path] = []
            reviewer_tabs: list[str] = []
            review_report: AgentReport | None = None
            rename_session_id: str | None = None
            worker_incarnation: tuple[str, str, datetime] | None = None
            reviewer_incarnation: tuple[str, str, datetime] | None = None
            status = payload.status
            outcome: Literal["committed", "uncommitted", "unknown"] = "uncommitted"
            save_error: BaseException | None = None
            staged = False
            was_already_done = task.status == WorkspaceTaskStatus.DONE
            try:
                self._write_prepared_attachments(plan.prepared_attachments, created_paths)
                staged = True
                self.tasks[task.id] = apply_task_update(task, plan.update, cause="manual")
                for descendant_id, fields in plan.descendants.items():
                    self.tasks[descendant_id] = self.tasks[descendant_id].model_copy(update=fields)
                current = self.tasks[task.id]
                if (
                    status == WorkspaceTaskStatus.DONE
                    and not was_already_done
                    and self._workspace_owns_task(current)
                ):
                    if current.session_id:
                        w_sess = self.sessions.get(current.session_id)
                        if (
                            w_sess is not None
                            and w_sess.ephemeral
                            and w_sess.role
                            in {
                                WorkspaceSessionRole.ORCHESTRATOR,
                                WorkspaceSessionRole.WORKER,
                            }
                            and self.workspaces[current.workspace_id].resident_agent_session_id
                            != w_sess.id
                            and not any(
                                other.id != current.id
                                and other.session_id == w_sess.id
                                and other.status != WorkspaceTaskStatus.DONE
                                and other.manual_aborted_at is None
                                for other in self.tasks.values()
                            )
                        ):
                            worker_incarnation = (
                                w_sess.id,
                                w_sess.tab_id,
                                w_sess.created_at,
                            )
                    if current.review_session_id:
                        r_sess = self.sessions.get(current.review_session_id)
                        cutoff_at = (
                            current.review_completed_at
                            or current.review_requested_at
                            or task.completed_at
                            or task.updated_at
                        )
                        if (
                            r_sess is not None
                            and r_sess.ephemeral
                            and not r_sess.caller_owned_ephemeral
                            and r_sess.role == WorkspaceSessionRole.REVIEWER
                            and r_sess.task_id in {None, current.id}
                            and r_sess.current_task_id in {None, current.id}
                            and (cutoff_at is None or r_sess.created_at <= cutoff_at)
                        ):
                            reviewer_incarnation = (
                                r_sess.id,
                                r_sess.tab_id,
                                r_sess.created_at,
                            )
                    self._release_task_session(current)
                    reviewer_tabs = await self._cleanup_reviewer_for_terminal_task(
                        current, updated_at=now, delete_tabs=False
                    )
                elif (
                    status == WorkspaceTaskStatus.WORKING
                    and current.session_id
                    and self._workspace_owns_task(current)
                ):
                    rename_session_id = current.session_id
                    self._assign_current_task(current.session_id, current.id, rename_tab=False)
                elif (
                    status == WorkspaceTaskStatus.REVIEW
                    and current.session_id
                    and self._workspace_owns_task(current)
                    and not self._reviewer_is_active(current)
                ):
                    self._release_stale_reviewer_for_task(current, updated_at=now)
                    review_report = AgentReport(
                        id=str(uuid.uuid4()),
                        workspace_id=task.workspace_id,
                        task_id=task.id,
                        session_id=current.session_id,
                        state=AgentReportState.READY_FOR_REVIEW,
                        message="Task manually moved to review status.",
                        message_en="Task manually moved to review status.",
                        message_zh="任务被手动移至 review 状态。",
                        changed_files=[],
                        validation=None,
                        risks=None,
                        review_decision=ReviewDecision.REQUEST,
                        review_reason="Manual status transition to REVIEW.",
                        risk_level=None,
                        review_cycle=current.review_cycle,
                        created_at=now,
                    )
                    self.reports[review_report.id] = review_report
                expected = json.dumps(
                    self._workspace_state_payload(task.workspace_id), indent=2
                ).encode("utf-8")
                outcome, save_error = self._save_task_edit_state(
                    task.workspace_id, before, expected
                )
                if outcome != "committed":
                    assert save_error is not None
                    raise save_error
            except BaseException:
                if outcome == "unknown":
                    logger.error(
                        "Task edit commit outcome is unknown; candidate memory and old/new "
                        "attachment files retained workspace_id=%s task_id=%s",
                        task.workspace_id,
                        task.id,
                    )
                else:
                    if staged:
                        self._restore_report_intake_workspace(task.workspace_id, snapshot)
                    self._delete_created_attachment_paths(created_paths)
                raise

        try:
            committed_done_task = (
                self.tasks.get(task.id) if status == WorkspaceTaskStatus.DONE else None
            )
            if committed_done_task is not None:
                cancel_active_task_review(self, committed_done_task.id)
                if committed_done_task.subagent_id:
                    close_reason = (
                        "linked task accepted"
                        if committed_done_task.closed_reason in {None, "accepted"}
                        else f"linked task {committed_done_task.closed_reason}"
                    )
                    await asyncio.shield(on_task_closed(committed_done_task, reason=close_reason))
            if save_error is not None:
                if not isinstance(save_error, Exception):
                    raise save_error
                logger.warning(
                    "Task edit was committed despite a save error workspace_id=%s task_id=%s error=%s",
                    task.workspace_id,
                    task.id,
                    type(save_error).__name__,
                )
            current_task = self.tasks.get(task.id)
            if current_task is None:
                raise KeyError(task.id)
            current = current_task
            if status == WorkspaceTaskStatus.DONE and self._workspace_owns_task(current):
                try:
                    self._write_task_record(current)
                finally:
                    for tab_id in reviewer_tabs:
                        try:
                            await ttyd_manager.delete_tab(tab_id)
                        except Exception:
                            logger.exception(
                                "Failed to delete temporary reviewer tab tab_id=%s",
                                tab_id,
                            )
                if task.feedback_lesson_ids:
                    self._feedback_store().record_lesson_success(
                        task.workspace_id,
                        list(task.feedback_lesson_ids),
                        task_id=task.id,
                        now=now,
                    )
                if current.infowall_demand_id:
                    from claude_hub.services.work_pipeline import (
                        sync_task_progress_to_infowall,
                    )

                    summary_text = self._task_record_final_summary(
                        [
                            r
                            for r in self.reports_for_workspace(current.workspace_id)
                            if r.task_id == current.id
                        ]
                    )
                    synced = await sync_task_progress_to_infowall(
                        current,
                        milestone="done",
                        summary=summary_text or f"Task {current.title} accepted and marked done.",
                    )
                    if synced and current.id in self.tasks:
                        self.tasks[current.id] = self.tasks[current.id].model_copy(
                            update={"infowall_synced_at": self._runtime_now()}
                        )
                        self._save_workspace_state(current.workspace_id)
                if worker_incarnation is not None:
                    w_id, w_tab, w_created = worker_incarnation

                    def _worker_still_idle_for_retirement() -> bool:
                        return (
                            (cur := self.sessions.get(w_id)) is not None
                            and cur.tab_id == w_tab
                            and cur.created_at == w_created
                            and self.workspaces[current.workspace_id].resident_agent_session_id
                            != w_id
                            and not any(
                                other.id != current.id
                                and other.session_id == w_id
                                and other.status != WorkspaceTaskStatus.DONE
                                and other.manual_aborted_at is None
                                for other in self.tasks.values()
                            )
                            and cur.task_id in {None, current.id}
                            and cur.current_task_id in {None, current.id}
                        )

                    cur_worker = self.sessions.get(w_id)
                    if cur_worker is not None and cur_worker.session_kind == SessionKind.CHAT:
                        # Archive instead of deleting on DONE so full Chat transcript
                        # and conversation_id remain inspectable and resumable via
                        # Related Task; physical deletion happens only on delete_task
                        # or explicit `task cleanup`.
                        try:
                            await self.archive_session(
                                current.workspace_id,
                                w_id,
                                before_archive=_worker_still_idle_for_retirement,
                            )
                        except Exception:
                            logger.exception(
                                "Best-effort archive of completed task Chat session %s failed",
                                w_id,
                            )
                    else:
                        await self._best_effort_delete_session(
                            w_id,
                            before_delete=_worker_still_idle_for_retirement,
                        )
                if reviewer_incarnation is not None:
                    r_id, r_tab, r_created = reviewer_incarnation
                    await self._best_effort_delete_session(
                        r_id,
                        before_delete=lambda: (
                            (cur := self.sessions.get(r_id)) is not None
                            and cur.tab_id == r_tab
                            and cur.created_at == r_created
                            and cur.task_id in {None, current.id}
                            and cur.current_task_id in {None, current.id}
                        ),
                    )
            elif rename_session_id is not None:
                session = self.sessions.get(rename_session_id)
                if (
                    session is not None
                    and current.status == WorkspaceTaskStatus.WORKING
                    and current.session_id == session.id
                    and task.id in {session.task_id, session.current_task_id}
                ):
                    self._rename_task_assignment_tab(current, session)
            elif review_report is not None:
                if current.status == WorkspaceTaskStatus.REVIEW:
                    await self._request_task_review(current, review_report)
            latest_task = self.tasks.get(task.id)
            if latest_task is not None:
                self._notify_dot_task_committed(latest_task)
            if (
                status is not None
                and latest_task is not None
                and self._workspace_owns_task(latest_task)
            ):
                await self.dispatch_workspace(task.workspace_id)
            return self.tasks[task.id]
        finally:
            self._cleanup_removed_task_attachments(plan.removed_attachments)

    def _write_task_record(self, task: WorkspaceTask) -> None:
        completed_at = task.completed_at or self._runtime_now()
        record_dir = self._workspace_task_records_dir(task.workspace_id)
        record_dir.mkdir(parents=True, exist_ok=True)
        timestamp = completed_at.isoformat(timespec="seconds").replace(":", "-")
        record_path = record_dir / f"{timestamp}-{task.id}.json"
        task_reports = [
            report
            for report in self.reports_for_workspace(task.workspace_id)
            if report.task_id == task.id
        ]
        session = self.sessions.get(task.session_id or "")
        # Archives must not reuse the state codec's private credential metadata.
        public_task = task.model_dump(mode="json")
        if public_task.get("agent_tag") is None:
            public_task.pop("agent_tag", None)
        payload = {
            "schema_version": 1,
            "archived_at": self._runtime_now().isoformat(),
            "workspace_id": task.workspace_id,
            "task": public_task,
            "session": session.model_dump(mode="json") if session else None,
            "reports": [report.model_dump(mode="json") for report in task_reports],
            "timeline": self._build_task_record_timeline(task, task_reports),
            "artifacts": self._build_task_record_artifacts(task_reports),
            "final_summary": self._task_record_final_summary(task_reports),
        }
        record_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _build_task_record_timeline(
        self,
        task: WorkspaceTask,
        reports: list[AgentReport],
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = [
            {
                "_timestamp": task.created_at,
                "at": task.created_at.isoformat(),
                "type": "task_created",
                "title": task.title,
            }
        ]
        for field, event_type in (
            ("queued_at", "task_queued"),
            ("started_at", "task_started"),
            ("reviewed_at", "task_reviewed"),
            ("completed_at", "task_completed"),
        ):
            value = getattr(task, field)
            if value:
                events.append({"_timestamp": value, "at": value.isoformat(), "type": event_type})
        for report in reports:
            events.append(
                {
                    "_timestamp": report.created_at,
                    "at": report.created_at.isoformat(),
                    "type": "agent_report",
                    "state": report.state.value,
                    "session_id": report.session_id,
                    "message": report.message,
                    "review_decision": report.review_decision.value,
                    "review_reason": report.review_reason,
                }
            )
        sorted_events = sorted(events, key=lambda item: item["_timestamp"])
        previous_at: datetime | None = None
        for event in sorted_events:
            timestamp = event.pop("_timestamp")
            elapsed_seconds = max(0, int((timestamp - task.created_at).total_seconds()))
            event["elapsed_seconds"] = elapsed_seconds
            event["elapsed"] = _format_duration(elapsed_seconds)
            since_previous_seconds = (
                0 if previous_at is None else max(0, int((timestamp - previous_at).total_seconds()))
            )
            event["duration_since_previous_seconds"] = since_previous_seconds
            event["duration_since_previous"] = _format_duration(since_previous_seconds)
            previous_at = timestamp
        return sorted_events

    def _build_task_record_artifacts(self, reports: list[AgentReport]) -> dict[str, Any]:
        changed_files: list[str] = []
        validations: list[str] = []
        risks: list[str] = []
        for report in reports:
            for file_path in report.changed_files:
                if file_path not in changed_files:
                    changed_files.append(file_path)
            if report.validation:
                validations.append(report.validation)
            if report.risks:
                risks.append(report.risks)
        return {
            "changed_files": changed_files,
            "commits": [],
            "validation": validations,
            "risks": risks,
        }

    def _task_record_final_summary(self, reports: list[AgentReport]) -> str:
        for report in reversed(reports):
            if report.state in {
                AgentReportState.COMPLETED,
                AgentReportState.READY_FOR_REVIEW,
            }:
                return report.message
        return reports[-1].message if reports else ""

    def reap_task_feedback(
        self,
        task_id: str,
        payload: FeedbackReaperRequest,
    ) -> FeedbackReaperRun:
        task = self.tasks.get(task_id)
        if not task:
            raise KeyError(task_id)
        workspace = self.workspaces.get(task.workspace_id)
        if not workspace:
            raise KeyError(task.workspace_id)
        reports = [
            report
            for report in self.reports_for_workspace(task.workspace_id)
            if report.task_id == task.id
        ]
        return self._feedback_store().reap_task_feedback(workspace, task, reports, payload)

    async def update_task(self, task_id: str, payload: WorkspaceTaskUpdate) -> WorkspaceTask:
        task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        if self._workspace_owns_task(task):
            async with self._workspace_execution_operation(task):
                return await self._update_task_workspace_fields(task_id, payload)
        async with self.workspace_mutation_lock(task.workspace_id):
            allowed = {
                "title",
                "prompt",
                "add_attachments",
                "removed_attachment_ids",
                "parent_task_id",
                "depends_on_task_ids",
                "agent_tag",
            }
            if payload.model_fields_set - allowed:
                from ._task_execution import TaskExecutionConflict

                raise TaskExecutionConflict("initiator_task_requires_progress_endpoint")
            return await self._update_task_workspace_fields(task_id, payload)
