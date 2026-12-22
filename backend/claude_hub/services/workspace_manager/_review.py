"""Reviewer selection and review-report handling."""

import re

from claude_hub.services.task_transitions import apply_task_update

from ._base import _WorkspaceManagerBase
from ._constants import *  # noqa: F401,F403

_REVIEWED_GIT_VALIDATION_RE = re.compile(r"\bgit branch=([^\s]+)\s+head=([0-9a-fA-F]{7,40}|n/a)\b")


class _ReviewMixin(_WorkspaceManagerBase):
    def _review_failure_cap_reached(self, task: WorkspaceTask) -> bool:
        return (
            self._sealed_cycle_verdict_state(task.id, task.review_cycle)
            == AgentReportState.REVIEW_FAILED
            and self._implementation_review_failure_count(task.id) >= 3
        )

    def _implementation_review_failure_count(self, task_id: str) -> int:
        """Count failed implementation rounds once, excluding explicit plan-gate cycles."""
        task = self.tasks[task_id]
        reports = [r for r in self.reports_for_workspace(task.workspace_id) if r.task_id == task_id]
        # An implementation review cycle always has a worker COMPLETED or
        # READY_FOR_REVIEW gate report in that cycle. A pre-implementation Goal
        # Packet plan gate is the only case where a cycle enters review from a
        # worker WORKING report with zero completion-family reports in that cycle.
        completion_cycles = {
            r.review_cycle
            for r in reports
            if r.session_id == task.session_id
            and r.state in {AgentReportState.COMPLETED, AgentReportState.READY_FOR_REVIEW}
        }
        working_only_cycles = {
            r.review_cycle
            for r in reports
            if r.session_id == task.session_id
            and r.state == AgentReportState.WORKING
            and r.review_cycle not in completion_cycles
        }
        plan_cycles = (
            working_only_cycles
            if (task.task_mode == WorkspaceTaskMode.REVIEWED and task.goal_packet is not None)
            else set()
        )

        return len(
            {
                r.review_cycle
                for r in reports
                if r.state == AgentReportState.REVIEW_FAILED and r.review_cycle not in plan_cycles
            }
        )

    def _reviewer_is_busy_with_other_task(
        self, reviewer: "ManagedSession", current_task_id: str
    ) -> bool:
        """Return True when the reviewer session is actively working on a
        review for a task other than ``current_task_id``. Used to decide
        whether we can reuse the task's previously-assigned reviewer or
        must fall through to an available one.

        A reviewer is considered busy when:
        - its session still carries another task's id (task_id / current_task_id)
          AND that task is still in a working or review state with an active
          review in flight.
        - OR another task in the workspace lists this reviewer as its
          review_session_id and has an active (non-completed) review.
        """
        # Session-level check: the terminal session itself is bound to
        # another task and is not idle.
        other_id = reviewer.task_id or reviewer.current_task_id
        if other_id and other_id != current_task_id:
            other_task = self.tasks.get(other_id)
            if (
                other_task
                and other_task.status
                in {
                    WorkspaceTaskStatus.WORKING,
                    WorkspaceTaskStatus.REVIEW,
                }
                and state_policy.review_in_flight(
                    other_task.review_requested_at, other_task.review_completed_at
                )
            ):
                return True

        # Task-level check: any other task in the workspace claims this
        # reviewer as its review_session_id with a review in flight.
        for task in self.tasks.values():
            if task.id == current_task_id:
                continue
            if task.review_session_id != reviewer.id:
                continue
            if task.workspace_id != reviewer.workspace_id:
                continue
            if task.status not in {
                WorkspaceTaskStatus.WORKING,
                WorkspaceTaskStatus.REVIEW,
            }:
                continue
            if state_policy.review_in_flight(task.review_requested_at, task.review_completed_at):
                return True

        return False

    async def _select_or_create_reviewer(
        self,
        workspace: Workspace,
        task: WorkspaceTask,
    ) -> ManagedSession:
        from claude_hub.services.agent_stream.providers.spec import get_spec
        from claude_hub.services.cross_review_settings import read_subagent_settings
        from claude_hub.services.cross_reviewer import (
            _PROVIDER_MODEL_ENV_KEYS,
            CrossReviewCandidate,
            CrossReviewerTarget,
            CrossReviewerUnavailableError,
            discover_priority_maso,
            is_candidate_below_reserve,
            is_candidate_ineligible,
            is_heterogeneous_reviewer,
            read_cached_quota_map,
            resolve_active_maso_tab_model,
            resolve_cross_reviewer_targets,
            sanitize_reviewer_env,
        )

        def _env_model_for(
            agent_type: AgentType,
            env: dict[str, str] | None,
            *,
            fallback_maso_model: str | None = None,
        ) -> str | None:
            if env:
                for key in _PROVIDER_MODEL_ENV_KEYS.get(agent_type, ()):
                    val = str(env.get(key) or "").strip()
                    if val:
                        return val
            if agent_type == AgentType.MASO and fallback_maso_model:
                return fallback_maso_model
            return None

        task = self._require_workspace_execution(task)
        placement = self._reviewer_placement(workspace, task)
        worker = self.sessions.get(task.session_id) if task.session_id else None
        expected_kind = worker.session_kind if worker is not None else task.session_kind
        worker_agent_type = worker.agent_type if worker is not None else task.agent_type
        worker_env = sanitize_reviewer_env(worker.env) if worker is not None else {}
        if worker is not None and worker.tab_id:
            spec_key = get_spec(worker.agent_type).model_env_key or ""
            if spec_key and (
                not worker_env.get(spec_key)
                or worker_env.get(spec_key, "").strip().lower()
                in {"auto", "default", "recommended"}
            ):
                active_model = resolve_active_maso_tab_model(worker.tab_id)
                if active_model:
                    worker_env[spec_key] = active_model
        is_local_chat = (
            placement["target"] == ExecutionTarget.LOCAL and expected_kind == SessionKind.CHAT
        )
        prio_settings = None
        quota_map: dict[str, Any] = {}
        cross_targets: list[CrossReviewerTarget] = []
        default_maso_model: str | None = None
        if is_local_chat:
            prio_settings = await asyncio.to_thread(read_subagent_settings)
            quota_map = dict(await read_cached_quota_map())
            cross_targets = await resolve_cross_reviewer_targets(
                worker_agent_type,
                worker_env,
                quota_by_provider=quota_map,
            )
            default_maso_model = cross_targets[0].default_maso_model if cross_targets else None
            if default_maso_model is None:
                _, _, default_maso_model = await discover_priority_maso(env=worker_env)

        if task.review_session_id:
            reviewer = self.sessions.get(task.review_session_id)
            retained_ok = bool(
                reviewer
                and reviewer.workspace_id == workspace.id
                and reviewer.role == WorkspaceSessionRole.REVIEWER
                and reviewer.status != ManagedSessionStatus.STOPPED
                and not reviewer.chat_paused
                and not self._reviewer_is_busy_with_other_task(reviewer, task.id)
                and self._reviewer_matches_placement(reviewer, workspace, task)
            )
            if (
                retained_ok
                and reviewer is not None
                and reviewer.ephemeral
                and is_local_chat
                and prio_settings is not None
            ):
                ret_env = dict(reviewer.env or {})
                ret_model = _env_model_for(
                    reviewer.agent_type,
                    ret_env,
                    fallback_maso_model=default_maso_model,
                )
                ret_cand = CrossReviewCandidate(
                    provider=reviewer.agent_type.value,
                    model=ret_model,
                    env=ret_env or None,
                    env_preset=reviewer.env_preset,
                )
                if not is_heterogeneous_reviewer(
                    worker_agent_type,
                    worker_env,
                    reviewer.agent_type,
                    ret_env,
                    default_maso_model=default_maso_model,
                    reviewer_model=ret_model,
                ) or is_candidate_ineligible(ret_cand, quota_map):
                    retained_ok = False
                elif is_candidate_below_reserve(
                    ret_cand, quota_map, prio_settings.quota_reserve_percent
                ):
                    has_healthy_alt = (
                        self._first_available_reviewer(
                            workspace.id,
                            target=placement["target"],
                            cwd=placement["cwd"],
                            remote_profile_id=placement["remote_profile_id"],
                            remote_cwd=placement["remote_cwd"],
                            session_kind=expected_kind,
                            worker_agent_type=worker_agent_type,
                            worker_env=worker_env,
                            default_maso_model=default_maso_model,
                            require_heterogeneous=True,
                            quota_by_provider=dict(quota_map),
                            quota_reserve_percent=prio_settings.quota_reserve_percent,
                            exclude_below_reserve=True,
                        )
                        is not None
                    ) or any(
                        not is_candidate_below_reserve(
                            CrossReviewCandidate(
                                provider=t.agent_type.value,
                                model=_env_model_for(
                                    t.agent_type,
                                    dict(t.env),
                                    fallback_maso_model=default_maso_model,
                                ),
                                env=dict(t.env) or None,
                                env_preset=t.env_preset,
                            ),
                            quota_map,
                            prio_settings.quota_reserve_percent,
                        )
                        for t in cross_targets
                    )
                    if has_healthy_alt:
                        retained_ok = False
            if retained_ok and reviewer is not None:
                return reviewer
            if reviewer and reviewer.status != ManagedSessionStatus.STOPPED:
                logger.info(
                    "Reviewer %s is unavailable or on a different checkout; "
                    "trying an available reviewer for task_id=%s",
                    reviewer.id,
                    task.id,
                )

        if is_local_chat and prio_settings is not None:

            def _target_is_below_reserve(target: CrossReviewerTarget) -> bool:
                model_val = _env_model_for(
                    target.agent_type,
                    dict(target.env),
                    fallback_maso_model=default_maso_model,
                )
                return is_candidate_below_reserve(
                    CrossReviewCandidate(
                        provider=target.agent_type.value,
                        model=model_val,
                        env=dict(target.env) or None,
                        env_preset=target.env_preset,
                    ),
                    quota_map,
                    prio_settings.quota_reserve_percent,
                )

            def _find_idle_matching_target(
                candidate_target: CrossReviewerTarget,
                *,
                exclude_below_reserve: bool,
            ) -> ManagedSession | None:
                wanted_model = _env_model_for(
                    candidate_target.agent_type,
                    dict(candidate_target.env),
                    fallback_maso_model=default_maso_model,
                )
                matches: list[ManagedSession] = []
                for session in self._sessions_for_workspace_raw(workspace.id):
                    if (
                        session.role != WorkspaceSessionRole.REVIEWER
                        or session.agent_type != candidate_target.agent_type
                        or (session.env_preset or None) != (candidate_target.env_preset or None)
                        or session.archived
                        or session.chat_paused
                        or session.status == ManagedSessionStatus.STOPPED
                        or session.runtime_status != AgentRuntimeStatus.IDLE
                        or session.task_id
                        or session.current_task_id
                        or self._reviewer_has_active_task_binding(session)
                        or not self._reviewer_matches_placement(session, workspace, task)
                    ):
                        continue
                    sess_env = dict(session.env or {})
                    sess_model = _env_model_for(
                        session.agent_type,
                        sess_env,
                        fallback_maso_model=default_maso_model,
                    )
                    if wanted_model and (
                        (sess_model or "").strip().lower() != wanted_model.strip().lower()
                    ):
                        continue
                    sess_cand = CrossReviewCandidate(
                        provider=session.agent_type.value,
                        model=sess_model,
                        env=sess_env or None,
                        env_preset=session.env_preset,
                    )
                    if not is_heterogeneous_reviewer(
                        worker_agent_type,
                        worker_env,
                        session.agent_type,
                        sess_env,
                        default_maso_model=default_maso_model,
                        reviewer_model=sess_model,
                    ) or is_candidate_ineligible(sess_cand, quota_map):
                        continue
                    if exclude_below_reserve and is_candidate_below_reserve(
                        sess_cand, quota_map, prio_settings.quota_reserve_percent
                    ):
                        continue
                    matches.append(session)
                if not matches:
                    return None
                matches.sort(key=lambda s: (s.ephemeral, s.created_at))
                return matches[0]

            healthy_targets = [t for t in cross_targets if not _target_is_below_reserve(t)]
            below_reserve_targets = [t for t in cross_targets if _target_is_below_reserve(t)]

            spawn_errors: list[str] = []

            async def _try_reuse_or_spawn_targets(
                targets_to_try: list[CrossReviewerTarget],
                *,
                exclude_below_reserve: bool,
            ) -> ManagedSession | None:
                for candidate_target in targets_to_try:
                    idle_match = _find_idle_matching_target(
                        candidate_target, exclude_below_reserve=exclude_below_reserve
                    )
                    if idle_match is not None:
                        return idle_match
                    try:
                        return await self.ensure_workspace_agent(
                            workspace.id,
                            EnsureWorkspaceAgentRequest(
                                agent_type=candidate_target.agent_type,
                                session_kind=candidate_target.session_kind,
                                env=dict(candidate_target.env),
                                title=f"{workspace.name} Temporary Reviewer",
                                role=WorkspaceSessionRole.REVIEWER,
                                reuse_existing=False,
                                cwd=placement["cwd"],
                                target=placement["target"],
                                remote_profile_id=placement["remote_profile_id"],
                                remote_cwd=placement["remote_cwd"],
                                remote_reconnect=None,
                                ephemeral=True,
                                caller_owned_ephemeral=False,
                                env_preset=candidate_target.env_preset,
                            ),
                        )
                    except Exception as exc:
                        spawn_errors.append(f"{candidate_target.agent_type.value}: {exc}")
                        logger.warning(
                            "Failed to spawn heterogeneous cross-reviewer (%s) for task_id=%s; "
                            "trying next heterogeneous candidate",
                            candidate_target.agent_type.value,
                            task.id,
                            exc_info=True,
                        )
                return None

            selected_healthy = await _try_reuse_or_spawn_targets(
                healthy_targets, exclude_below_reserve=True
            )
            if selected_healthy is not None:
                return selected_healthy

            healthy_idle = self._first_available_reviewer(
                workspace.id,
                target=placement["target"],
                cwd=placement["cwd"],
                remote_profile_id=placement["remote_profile_id"],
                remote_cwd=placement["remote_cwd"],
                session_kind=expected_kind,
                worker_agent_type=worker_agent_type,
                worker_env=worker_env,
                default_maso_model=default_maso_model,
                require_heterogeneous=True,
                quota_by_provider=dict(quota_map),
                quota_reserve_percent=prio_settings.quota_reserve_percent,
                exclude_below_reserve=True,
            )
            if healthy_idle is not None:
                return healthy_idle

            selected_below_reserve = await _try_reuse_or_spawn_targets(
                below_reserve_targets, exclude_below_reserve=False
            )
            if selected_below_reserve is not None:
                return selected_below_reserve

            any_idle = self._first_available_reviewer(
                workspace.id,
                target=placement["target"],
                cwd=placement["cwd"],
                remote_profile_id=placement["remote_profile_id"],
                remote_cwd=placement["remote_cwd"],
                session_kind=expected_kind,
                worker_agent_type=worker_agent_type,
                worker_env=worker_env,
                default_maso_model=default_maso_model,
                require_heterogeneous=True,
                quota_by_provider=dict(quota_map),
                quota_reserve_percent=prio_settings.quota_reserve_percent,
                exclude_below_reserve=False,
            )
            if any_idle is not None:
                return any_idle

            detail = (
                "; ".join(spawn_errors)
                if spawn_errors
                else "no eligible different-family reviewer provider/model is available"
            )
            raise CrossReviewerUnavailableError(
                f"No heterogeneous reviewer available for task {task.id} "
                f"(worker={worker_agent_type.value}): {detail}"
            )

        reviewer = self._first_available_reviewer(
            workspace.id,
            target=placement["target"],
            cwd=placement["cwd"],
            remote_profile_id=placement["remote_profile_id"],
            remote_cwd=placement["remote_cwd"],
            session_kind=expected_kind,
        )
        if reviewer:
            return reviewer

        # Inherit the worker's env preset on Terminal / Remote fallback so an
        # auto-created terminal reviewer launches with working credentials.
        worker = self.sessions.get(task.session_id) if task.session_id else None
        worker_env_preset = worker.env_preset if worker is not None else None
        fallback_session_env = (
            dict(worker_env)
            if worker is not None and worker.session_kind == SessionKind.CHAT
            else {}
        )
        return await self.ensure_workspace_agent(
            workspace.id,
            EnsureWorkspaceAgentRequest(
                agent_type=(
                    worker.agent_type
                    if worker is not None and worker.session_kind == SessionKind.CHAT
                    else task.agent_type
                ),
                session_kind=expected_kind,
                env=fallback_session_env,
                title=f"{workspace.name} Temporary Reviewer",
                role=WorkspaceSessionRole.REVIEWER,
                reuse_existing=False,
                cwd=placement["cwd"],
                target=placement["target"],
                remote_profile_id=placement["remote_profile_id"],
                remote_cwd=placement["remote_cwd"],
                remote_reconnect=(
                    None if expected_kind == SessionKind.CHAT else placement["remote_reconnect"]
                ),
                ephemeral=True,
                caller_owned_ephemeral=False,
                env_preset=worker_env_preset,
            ),
        )

    def _reviewer_placement(
        self,
        workspace: Workspace,
        task: WorkspaceTask,
    ) -> dict[str, Any]:
        """Place a new reviewer on the worker's execution target when known.

        Workspace.target is only the workspace default. A local workspace can
        still host a remote worker; auto-review must follow that worker, not
        silently spawn a local reviewer (or vice versa).
        """
        worker = self.sessions.get(task.session_id) if task.session_id else None
        if worker is not None:
            target = worker.target
            if target == ExecutionTarget.REMOTE:
                return {
                    "target": ExecutionTarget.REMOTE,
                    "cwd": workspace.path,
                    "remote_profile_id": worker.remote_profile_id or workspace.remote_profile_id,
                    "remote_cwd": worker.remote_cwd or workspace.remote_cwd,
                    "remote_reconnect": worker.remote_reconnect,
                }
            return {
                "target": ExecutionTarget.LOCAL,
                "cwd": worker.workspace_path or workspace.path,
                "remote_profile_id": None,
                "remote_cwd": None,
                "remote_reconnect": workspace.remote_reconnect,
            }
        return {
            "target": workspace.target,
            "cwd": workspace.path,
            "remote_profile_id": workspace.remote_profile_id,
            "remote_cwd": workspace.remote_cwd,
            "remote_reconnect": workspace.remote_reconnect,
        }

    def _reviewer_matches_placement(
        self,
        reviewer: ManagedSession,
        workspace: Workspace,
        task: WorkspaceTask,
    ) -> bool:
        placement = self._reviewer_placement(workspace, task)
        worker = self.sessions.get(task.session_id) if task.session_id else None
        expected_kind = worker.session_kind if worker is not None else task.session_kind
        if reviewer.session_kind != expected_kind:
            return False
        if reviewer.target != placement["target"]:
            return False
        from ..workspace_identity import normalize_remote_cwd, resolve_path

        if placement["target"] != ExecutionTarget.REMOTE:
            return resolve_path(reviewer.workspace_path or workspace.path) == resolve_path(
                placement["cwd"]
            )

        reviewer_profile = reviewer.remote_profile_id or workspace.remote_profile_id
        wanted_profile = placement["remote_profile_id"]
        if reviewer_profile != wanted_profile:
            return False
        return normalize_remote_cwd(reviewer.remote_cwd) == normalize_remote_cwd(
            placement["remote_cwd"]
        )

    async def _handle_review_report(
        self,
        task: WorkspaceTask,
        reviewer: ManagedSession,
        report: AgentReport,
        *,
        autonomous_next_phase_override: AutonomousRunPhase | None = None,
    ) -> None:
        if report.state == AgentReportState.REVIEW_STARTED:
            return
        if report.state not in {
            AgentReportState.REVIEW_PASSED,
            AgentReportState.REVIEW_FAILED,
            AgentReportState.REVIEW_NEEDS_INPUT,
        }:
            return
        # Route to goal-packet review handler when this report corresponds
        # to a goal packet review decision — regardless of whether the packet
        # is still in PENDING_REVIEW (pre-create_report fast-path) or was
        # already transitioned to APPROVED / REJECTED by the create_report
        # fast-path single-save write.
        #
        # The second (APPROVED/REJECTED) branch is an idempotency path for
        # when the fast-path already transitioned the packet. To avoid
        # mis-routing implementation-phase reviews (where the packet was
        # approved in a *prior* review cycle and review_completed_at gets
        # rewritten by the implementation review's own fast-path), we also
        # require that goal_packet.updated_at be at or after the report
        # timestamp — meaning the packet itself was touched by this review
        # cycle, which only happens for goal packet reviews.
        packet = task.goal_packet
        packet_status = packet.status if packet else None
        is_goal_packet_review = task.task_mode == WorkspaceTaskMode.REVIEWED and (
            packet_status == GoalPacketStatus.PENDING_REVIEW
            or (
                packet_status in {GoalPacketStatus.APPROVED, GoalPacketStatus.REJECTED}
                and packet is not None
                and packet.updated_at is not None
                and packet.updated_at >= report.created_at
                and task.review_session_id == reviewer.id
                and task.review_completed_at is not None
                and task.review_completed_at >= report.created_at
            )
        )
        if is_goal_packet_review:
            await self._handle_goal_packet_review_report(task, reviewer, report)
            return

        # ------------------------------------------------------------------
        # Stale / duplicate reviewer verdict guard (implementation phase).
        #
        # If no review is in flight for this task (review_requested_at is
        # cleared and there is no recorded verdict at/after this report), the
        # report is a stale or duplicate reviewer message — typically a second
        # goal-packet review_passed that arrives after continue_task already
        # reopened the task for implementation. Recording it as an
        # implementation verdict here would write a phantom
        # review_completed_at / status=REVIEW before implementation is done,
        # which the monitor reopen heuristic and late-report suppression then
        # turn into a permanently-stuck WORKING task. Ignore it.
        # ------------------------------------------------------------------
        # ------------------------------------------------------------------
        # Stale / duplicate reviewer verdict guard (implementation phase),
        # cycle-based.
        #
        # A reviewer verdict applies only to the round it was stamped for.
        # Once a reopen (continue_task after a prior failed verdict, or a goal
        # packet approval that dispatched the implementation phase) has bumped
        # ``task.review_cycle`` past the report's ``review_cycle``, this report
        # is a stale echo from a closed round. Recording it as a verdict here
        # would re-run continue_task / re-dispatch against an already-moved-on
        # task and strand it. Ignore it.
        #
        # NOTE: we compare against ``task.review_cycle`` (not
        # ``reviewed_cycle``) on purpose. The create_report fast-path already
        # applied this round's verdict and advanced ``reviewed_cycle`` to the
        # report's cycle *before* this handler runs, so a same-round verdict
        # has ``report.review_cycle == task.reviewed_cycle`` — using the
        # opens-round predicate here would wrongly drop the legitimate
        # REVIEW_FAILED re-dispatch below. Same-round duplicates are handled
        # idempotently by ``already_applied``.
        # ------------------------------------------------------------------
        if report.review_cycle < task.review_cycle:
            logger.info(
                "Ignoring stale reviewer verdict from closed round in _handle_review_report "
                "workspace_id=%s task_id=%s reviewer=%s decision=%s "
                "report_cycle=%s task_review_cycle=%s reviewed_cycle=%s",
                task.workspace_id,
                task.id,
                reviewer.id,
                report.state.value,
                report.review_cycle,
                task.review_cycle,
                task.reviewed_cycle,
            )
            return

        # ------------------------------------------------------------------
        # Same-cycle duplicate echo guard (no review in flight).
        #
        # A reviewer report is stamped with the task's *current* review_cycle
        # at intake, not the round it judged. So a duplicate / stale reviewer
        # message that arrives after continue_task already reopened the round
        # (e.g. a second goal-packet review_passed echo, once the task was
        # handed back to the worker for implementation) carries the new,
        # higher review_cycle and would spuriously satisfy
        # ``report_opens_review_round`` below — applying a phantom verdict and
        # stranding the task. continue_task clears review_requested_at, so no
        # review is in flight for this report; require one. (When the
        # create_report fast-path legitimately applied this round's verdict it
        # advanced reviewed_cycle to the report's cycle, so
        # ``report_opens_review_round`` is already False here and this guard is
        # skipped, leaving the idempotent / REVIEW_FAILED re-dispatch path
        # below intact.)
        # ------------------------------------------------------------------
        if state_policy.report_opens_review_round(
            report.review_cycle, task.reviewed_cycle
        ) and not state_policy.review_in_flight(task.review_requested_at, task.review_completed_at):
            logger.info(
                "Ignoring duplicate reviewer verdict with no review in flight "
                "in _handle_review_report workspace_id=%s task_id=%s reviewer=%s "
                "decision=%s report_cycle=%s review_cycle=%s reviewed_cycle=%s",
                task.workspace_id,
                task.id,
                reviewer.id,
                report.state.value,
                report.review_cycle,
                task.review_cycle,
                task.reviewed_cycle,
            )
            return

        now = self._runtime_now()
        # ------------------------------------------------------------------
        # Idempotency guard (cycle-based): terminal review flags are written
        # synchronously in create_report() before the first save, which also
        # advances ``reviewed_cycle`` to this report's cycle. If this round's
        # verdict is already applied (``reviewed_cycle >= report.review_cycle``)
        # the persistent state is correct; re-run continue_task() for
        # REVIEW_FAILED but do not re-save the task or re-release the reviewer
        # (a no-op at best, and risks clobbering newer state).
        # ------------------------------------------------------------------
        already_applied = not state_policy.report_opens_review_round(
            report.review_cycle, task.reviewed_cycle
        )
        autonomous_next_phase: AutonomousRunPhase | None = None
        if not already_applied:
            task_update = state_policy.compute_reviewer_verdict_task_update(
                report_state=report.state,
                reviewer_session_id=reviewer.id,
                now=now,
                report_review_cycle=report.review_cycle,
                existing_review_completed_at=task.review_completed_at,
                existing_reviewed_at=task.reviewed_at,
                existing_human_acceptance_requested_at=task.human_acceptance_requested_at,
                preserve_existing_review_completed_at=False,
                preserve_existing_reviewed_at=True,
                preserve_existing_human_acceptance_requested_at=False,
            )
            if task.task_mode == WorkspaceTaskMode.AUTONOMOUS:
                autonomous_run, autonomous_next_phase = self._autonomous_run_after_evaluation(
                    task, reviewer, report, now=now
                )
                if autonomous_run is not None:
                    task_update["autonomous_run"] = autonomous_run
                    task_update["human_acceptance_requested_at"] = (
                        now if autonomous_next_phase == AutonomousRunPhase.PASSED else None
                    )
            self.tasks[task.id] = apply_task_update(task, task_update, cause="review_verdict")
            self._save_state()
            logger.info(
                "Reviewer terminal decision applied in _handle_review_report "
                "workspace_id=%s task_id=%s reviewer=%s decision=%s "
                "review_completed_at=%s",
                task.workspace_id,
                task.id,
                reviewer.id,
                report.state.value,
                now,
            )
        else:
            # Fields were already written by create_report fast-path; just
            # derive autonomous_next_phase so the REVIEW_FAILED re-dispatch
            # guard still works correctly for autonomous tasks.
            if task.task_mode == WorkspaceTaskMode.AUTONOMOUS:
                if autonomous_next_phase_override is not None:
                    autonomous_next_phase = autonomous_next_phase_override
                else:
                    _run, autonomous_next_phase = self._autonomous_run_after_evaluation(
                        task, reviewer, report, now=now
                    )
            logger.info(
                "Reviewer terminal decision already applied; _handle_review_report "
                "skipping writes workspace_id=%s task_id=%s reviewer=%s decision=%s",
                task.workspace_id,
                task.id,
                reviewer.id,
                report.state.value,
            )

        if report.state != AgentReportState.REVIEW_FAILED:
            origin_cycle = report.review_cycle or task.review_cycle
            origin_epoch = task.execution_epoch
            from claude_hub.services.subagent_task_lifecycle import (
                cancel_active_task_review,
                on_task_closed,
                on_task_review_converged,
            )

            try:
                if report.state == AgentReportState.REVIEW_PASSED:
                    await self._after_review_passed_effects(
                        task.id,
                        reviewer.id,
                        report,
                        expected_tab_id=reviewer.tab_id,
                        expected_created_at=reviewer.created_at,
                    )
                converged_task = self.tasks.get(task.id)
                if converged_task is not None:
                    await on_task_review_converged(
                        converged_task,
                        verdict=(
                            "passed"
                            if report.state == AgentReportState.REVIEW_PASSED
                            else "blocked"
                        ),
                        summary=report.message,
                        expected_review_cycle=origin_cycle,
                        expected_execution_epoch=origin_epoch,
                    )
            finally:
                latest_task = self.tasks.get(task.id)
                if (
                    latest_task is not None
                    and latest_task.status == WorkspaceTaskStatus.DONE
                    and latest_task.review_cycle == origin_cycle
                    and latest_task.execution_epoch == origin_epoch
                ):
                    cancel_active_task_review(self, latest_task.id)
                    if latest_task.subagent_id:
                        try:
                            await asyncio.shield(
                                on_task_closed(
                                    latest_task,
                                    reason=(
                                        latest_task.closed_reason or "linked task auto-completed"
                                    ),
                                )
                            )
                        except Exception:
                            logger.exception(
                                "Failed to close linked subagent after auto-completed review "
                                "task_id=%s",
                                latest_task.id,
                            )
            return
        updated_task = self.tasks[task.id]
        origin_cycle = report.review_cycle or updated_task.review_cycle
        origin_epoch = updated_task.execution_epoch
        failure_count = self._implementation_review_failure_count(updated_task.id)
        if failure_count >= 3:
            from claude_hub.services.subagent_task_lifecycle import on_task_review_converged

            await on_task_review_converged(
                updated_task,
                verdict="blocked",
                summary=report.message,
                expected_review_cycle=origin_cycle,
                expected_execution_epoch=origin_epoch,
            )
            return
        if updated_task.task_mode == WorkspaceTaskMode.AUTONOMOUS:
            if autonomous_next_phase != AutonomousRunPhase.REVISING:
                from claude_hub.services.subagent_task_lifecycle import on_task_review_converged

                await on_task_review_converged(
                    updated_task,
                    verdict="blocked",
                    summary=report.message,
                    expected_review_cycle=origin_cycle,
                    expected_execution_epoch=origin_epoch,
                )
                return
        feedback = (
            "Autonomous evaluator requested changes.\n\n"
            if updated_task.task_mode == WorkspaceTaskMode.AUTONOMOUS
            else "Reviewer requested changes.\n\n"
        )
        feedback += (
            f"Reviewer session: {reviewer.id}\n"
            f"Review attempt: {updated_task.review_attempts}\n\n"
            f"{report.message}\n\n"
            f"Rework round {failure_count} of at most 2. The independent blind reviewer "
            "did not see your context; check every blocking finding against the current code.\n"
            "1. For a real defect, fix it, rerun validation, and report completed.\n"
            "2. For a false positive or an established architectural tradeoff, do not add "
            "defensive code merely to appease the reviewer. Preserve the design and rebut it "
            "in the report message with concrete path:line and factual evidence.\n"
            "3. If every blocking finding is false and no code change is needed, report "
            'state="needs_input" with path:line rebuttal evidence for human decision; '
            "do not resubmit for another review."
        )
        try:
            await self.continue_task(updated_task.id, ContinueTaskRequest(message=feedback))
        except Exception as exc:
            logger.exception(
                "Failed to continue task after reviewer failure verdict "
                "task_id=%s reviewer_id=%s",
                updated_task.id,
                reviewer.id,
            )
            worker_session_id = updated_task.session_id
            if not worker_session_id or worker_session_id not in self.sessions:
                # Subagent-backed or sessionless task: notify parent of blocked rework.
                from claude_hub.services.subagent_task_lifecycle import on_task_review_converged

                latest_task = self.tasks.get(updated_task.id) or updated_task
                if latest_task.review_cycle in {origin_cycle, origin_cycle + 1}:
                    await on_task_review_converged(
                        latest_task,
                        verdict="blocked",
                        summary=f"Rework dispatch failed ({exc}).\n{report.message}",
                        expected_review_cycle=latest_task.review_cycle,
                        expected_execution_epoch=origin_epoch,
                        allow_dispatch_failure_fallback=True,
                    )
                return
            self._record_dispatch_failure(
                task_id=updated_task.id,
                session_id=worker_session_id,
                message=(
                    "Continue prompt after reviewer-requested changes could not be submitted; "
                    f"auto-recovery will nudge the worker. Error: {exc}"
                ),
                message_zh=(
                    "评审要求修改后的 continue prompt 未能提交；自动恢复将提示 worker。"
                    f"错误：{exc}"
                ),
                report_state=AgentReportState.NEEDS_INPUT,
                sampled_at=self._runtime_now(),
            )

    async def _handle_goal_packet_review_report(
        self,
        task: WorkspaceTask,
        reviewer: ManagedSession,
        report: AgentReport,
    ) -> None:
        now = self._runtime_now()
        # ------------------------------------------------------------------
        # Idempotency guard: the create_report() fast-path already writes
        # review_completed_at and transitions the Goal Packet to
        # APPROVED / REJECTED. If those fields are in place, skip the task
        # rewrite and just dispatch continue_task feedback.
        # ------------------------------------------------------------------
        packet_current = task.goal_packet.status if task.goal_packet else None
        already_terminal_packet = packet_current in {
            GoalPacketStatus.APPROVED,
            GoalPacketStatus.REJECTED,
        }
        already_applied = (
            not state_policy.report_opens_review_round(report.review_cycle, task.reviewed_cycle)
            and already_terminal_packet
        )

        if not already_applied:
            packet_status = GoalPacketStatus.PENDING_REVIEW
            if report.state == AgentReportState.REVIEW_PASSED:
                packet_status = GoalPacketStatus.APPROVED
            elif report.state == AgentReportState.REVIEW_FAILED:
                packet_status = GoalPacketStatus.REJECTED
            # This handler only runs for goal-packet review reports, so the
            # task always carries a goal packet here; assert for mypy.
            assert task.goal_packet is not None
            goal_packet = task.goal_packet.model_copy(
                update={
                    "status": packet_status,
                    "updated_at": now,
                }
            )
            task_update = state_policy.compute_reviewer_verdict_task_update(
                report_state=report.state,
                reviewer_session_id=reviewer.id,
                now=now,
                report_review_cycle=report.review_cycle,
                existing_review_completed_at=task.review_completed_at,
                existing_reviewed_at=task.reviewed_at,
                existing_human_acceptance_requested_at=task.human_acceptance_requested_at,
                preserve_existing_review_completed_at=False,
                preserve_existing_reviewed_at=True,
                preserve_existing_human_acceptance_requested_at=False,
                human_acceptance_for_passed=False,
            )
            self.tasks[task.id] = apply_task_update(
                task, {**task_update, "goal_packet": goal_packet}, cause="review_verdict"
            )
            self._save_state()
            logger.info(
                "Goal packet reviewer decision applied in _handle_goal_packet_review_report "
                "workspace_id=%s task_id=%s reviewer=%s decision=%s packet=%s",
                task.workspace_id,
                task.id,
                reviewer.id,
                report.state.value,
                packet_status.value,
            )
        else:
            # If the fast-path has already written the verdict it may (on older
            # code paths) have left a stray human_acceptance_requested_at on a
            # GP verdict. GP verdicts auto-continue; clear it so recovery
            # predicates do not mistake this for a parked post-impl approval.
            if task.human_acceptance_requested_at is not None:
                self.tasks[task.id] = task.model_copy(
                    update={
                        "human_acceptance_requested_at": None,
                        "updated_at": now,
                    }
                )
                self._save_state()
            logger.info(
                "Goal packet reviewer decision already applied; "
                "_handle_goal_packet_review_report skipping writes "
                "workspace_id=%s task_id=%s reviewer=%s decision=%s",
                task.workspace_id,
                task.id,
                reviewer.id,
                report.state.value,
            )

        if report.state == AgentReportState.REVIEW_PASSED:
            feedback = (
                "Goal Packet approved.\n\n"
                f"Reviewer session: {reviewer.id}\n"
                f"Review attempt: {self.tasks[task.id].review_attempts}\n\n"
                f"{report.message}\n\n"
                "The task is back in working state. Begin implementation now, stay within the "
                "approved Goal Packet boundaries, run the validation plan, and map final "
                "acceptance_check evidence to the approved criteria before requesting final review."
            )
            await self._safe_continue_worker(
                task.id, feedback, reviewer.id, verdict="goal_packet_approved"
            )
            return
        if report.state == AgentReportState.REVIEW_FAILED:
            feedback = (
                "Goal Packet reviewer requested changes.\n\n"
                f"Reviewer session: {reviewer.id}\n"
                f"Review attempt: {self.tasks[task.id].review_attempts}\n\n"
                f"{report.message}\n\n"
                "Revise the Goal Packet and POST a new working report with goal_packet. "
                "Do not start implementation until a revised Goal Packet receives review_passed."
            )
            await self._safe_continue_worker(
                task.id, feedback, reviewer.id, verdict="goal_packet_rejected"
            )

    async def _safe_continue_worker(
        self,
        task_id: str,
        feedback: str,
        reviewer_id: str,
        *,
        verdict: str,
    ) -> None:
        """Dispatch continue_task to the worker, marking prompt-dispatch stalled
        (rather than letting RuntimeError escape to HTTP) when the worker session
        is STOPPED or otherwise unable to receive the prompt.

        Without this guard, an uncaught RuntimeError from continue_task's
        precondition checks propagates past _after_report_recorded while the
        create_report fast-path has already sealed the review round
        (reviewed_cycle advanced, goal_packet transitioned), leaving the task
        permanently stranded in status=REVIEW with no recovery path.
        """
        try:
            await self.continue_task(task_id, ContinueTaskRequest(message=feedback))
        except Exception as exc:
            logger.exception(
                "Failed to continue worker after reviewer verdict task_id=%s "
                "reviewer_id=%s verdict=%s",
                task_id,
                reviewer_id,
                verdict,
            )
            task = self.tasks.get(task_id)
            worker_session_id = task.session_id if task else None
            if not worker_session_id or worker_session_id not in self.sessions:
                return
            self._record_dispatch_failure(
                task_id=task_id,
                session_id=worker_session_id,
                message=(
                    f"Continue prompt after {verdict} could not be submitted to the worker; "
                    f"auto-recovery will nudge the worker when it returns to idle. Error: {exc}"
                ),
                message_zh=(
                    f"{verdict} 后未能向 worker 提交 continue prompt；"
                    f"worker 回到空闲后自动恢复将重试。错误：{exc}"
                ),
                report_state=AgentReportState.NEEDS_INPUT,
                sampled_at=self._runtime_now(),
            )

    async def _after_review_passed_effects(
        self,
        task_id: str,
        reviewer_id: str,
        report: AgentReport,
        *,
        expected_tab_id: str | None = None,
        expected_created_at: datetime | None = None,
    ) -> None:
        """Execute post-REVIEW_PASSED pipeline actions: remote push, InfoWall sync, and ephemeral reviewer teardown."""
        from claude_hub.services.cross_reviewer import is_heterogeneous_reviewer
        from claude_hub.services.work_pipeline import (
            push_task_feature_branch,
            sync_task_progress_to_infowall,
        )

        task = self.tasks.get(task_id)
        if task is None or not self._workspace_owns_task(task):
            return
        workspace = self.workspaces.get(task.workspace_id)
        if workspace is None:
            return
        initial_reviewer = self.sessions.get(reviewer_id)
        if expected_tab_id is None and initial_reviewer is not None:
            expected_tab_id = initial_reviewer.tab_id
        if expected_created_at is None and initial_reviewer is not None:
            expected_created_at = initial_reviewer.created_at

        approved_cycle = int(report.review_cycle or task.review_cycle)
        if task.auto_push_remote:
            worker = self.sessions.get(task.session_id) if task.session_id else None
            target_cwd = (
                task.worktree_path
                or (worker.workspace_path if worker and worker.workspace_path else None)
                or task.cwd
                or workspace.path
            )
            expected_branch: str | None = None
            expected_head_sha: str | None = None
            cycle_worker_reports = sorted(
                (
                    r
                    for r in self.reports.values()
                    if r.task_id == task.id
                    and r.review_cycle == approved_cycle
                    and r.state in {AgentReportState.COMPLETED, AgentReportState.READY_FOR_REVIEW}
                ),
                key=lambda r: r.created_at,
                reverse=True,
            )
            validation_sources: list[str] = [
                r.validation for r in cycle_worker_reports if r.validation
            ]
            if (
                not validation_sources
                and task.latest_progress is not None
                and task.latest_progress.execution_epoch == task.execution_epoch
                and task.review_cycle == approved_cycle
                and task.latest_progress.validation
            ):
                validation_sources.append(task.latest_progress.validation)
            for source_val in validation_sources:
                m_git = _REVIEWED_GIT_VALIDATION_RE.search(source_val)
                if m_git:
                    cand_branch, cand_head = m_git.group(1), m_git.group(2)
                    if cand_branch not in {"n/a", "HEAD"}:
                        expected_branch = cand_branch
                    if cand_head.lower() != "n/a":
                        expected_head_sha = cand_head.lower()
                    break
            if expected_branch is None and task.worktree_branch and task.worktree_branch != "HEAD":
                expected_branch = task.worktree_branch

            def _still_approved_for_cycle() -> bool:
                cur = self.tasks.get(task_id)
                return (
                    cur is not None
                    and self._workspace_owns_task(cur)
                    and cur.status in {WorkspaceTaskStatus.REVIEW, WorkspaceTaskStatus.DONE}
                    and cur.review_cycle == approved_cycle
                    and cur.reviewed_cycle >= approved_cycle
                )

            if _still_approved_for_cycle():
                pushed_ref, push_error = await push_task_feature_branch(
                    workspace,
                    task,
                    cwd=target_cwd,
                    before_push=_still_approved_for_cycle,
                    expected_branch=expected_branch,
                    expected_head_sha=expected_head_sha,
                )
                live_after_push = self.tasks.get(task_id)
                if (
                    live_after_push is not None
                    and live_after_push.review_cycle == approved_cycle
                    and (
                        pushed_ref != live_after_push.remote_pushed_ref
                        or push_error != live_after_push.remote_push_error
                    )
                ):
                    now = self._runtime_now()
                    task = live_after_push.model_copy(
                        update={
                            "remote_pushed_ref": pushed_ref,
                            "remote_push_error": push_error,
                            "updated_at": now,
                        }
                    )
                    self.tasks[task_id] = task
                    self._save_state()

        task = self.tasks.get(task_id)
        if task is not None and task.infowall_demand_id:
            extra_links = list(report.artifact_refs or [])
            synced = await sync_task_progress_to_infowall(
                task,
                milestone="review_passed",
                summary=report.message,
                links=extra_links,
            )
            if synced and task_id in self.tasks:
                now = self._runtime_now()
                self.tasks[task_id] = self.tasks[task_id].model_copy(
                    update={"infowall_synced_at": now, "updated_at": now}
                )
                self._save_state()

        from claude_hub.services.workspace_manager.readonly_completion import (
            auto_complete_readonly_task_if_eligible,
        )

        await auto_complete_readonly_task_if_eligible(self, task_id, report)

        task = self.tasks.get(task_id)
        reviewer = self.sessions.get(reviewer_id)
        if task is None or reviewer is None:
            return
        if (
            reviewer.role != WorkspaceSessionRole.REVIEWER
            or not reviewer.ephemeral
            or reviewer.caller_owned_ephemeral
            or (expected_tab_id is not None and reviewer.tab_id != expected_tab_id)
            or (expected_created_at is not None and reviewer.created_at != expected_created_at)
            or (
                task.review_completed_at is not None
                and reviewer.created_at > task.review_completed_at
            )
            or self._reviewer_is_busy_with_other_task(reviewer, task.id)
        ):
            return

        worker = self.sessions.get(task.session_id) if task.session_id else None
        worker_agent_type = worker.agent_type if worker is not None else task.agent_type
        worker_env = dict(worker.env) if worker is not None else {}
        heterogeneous = is_heterogeneous_reviewer(
            worker_agent_type,
            worker_env,
            reviewer.agent_type,
            reviewer.env,
        )
        # Preserve legacy terminal-reviewer assertions on STANDARD tasks while
        # retiring temporary Chat / heterogeneous / recipe reviewers under the
        # canonical delete_session lock and fence checks.
        if (
            reviewer.session_kind == SessionKind.CHAT
            or task.recipe != WorkspaceTaskRecipe.STANDARD
            or heterogeneous
        ):
            target_tab_id = reviewer.tab_id
            target_created_at = reviewer.created_at
            try:
                await self.delete_session(
                    reviewer.id,
                    before_delete=lambda: (
                        (cur := self.sessions.get(reviewer.id)) is not None
                        and cur.tab_id == target_tab_id
                        and cur.created_at == target_created_at
                        and cur.task_id in {None, task.id}
                        and cur.current_task_id in {None, task.id}
                    ),
                    allow_completed_review_for_task_id=task.id,
                )
            except Exception:
                logger.exception(
                    "Failed to delete temporary reviewer session after review_passed "
                    "session_id=%s task_id=%s",
                    reviewer.id,
                    task.id,
                )
