"""Scheduled-task implementation split from the compatibility mixin."""

from typing import Callable

from claude_hub.models.schema_domains.schedules import normalize_schedule_local_naive
from claude_hub.services.task_transitions import apply_task_update

from ...task_dependencies import require_task_dependencies
from .._constants import *  # noqa: F401,F403
from ._contract import _SchedulingHost
from .probe import (
    evaluate_probe,
    execute_probe,
    format_probe_triggered_prefix,
    format_wait_for_timeout_message,
)


def _dot_schedule_target_recovering(tab_id: str) -> bool:
    from ...dot import get_dot_service
    from ...dot.execution import execution_pending_for

    service = get_dot_service()
    return execution_pending_for(service, tab_id) or (
        service.is_dot_tab(tab_id) and ttyd_manager.get_tab(tab_id) is None
    )


def _is_dot_tidy_schedule(schedule_id: str) -> bool:
    try:
        from ...dot import get_dot_service

        return bool(get_dot_service().is_tidy_schedule(schedule_id))
    except Exception:
        return False


class _ScheduleDispatcherMixin(_SchedulingHost):
    _FIRE_COOLDOWN = timedelta(seconds=1)

    async def _tick_scheduled_tasks(self) -> None:
        if self._scheduled_chat_recovery_pending:
            await self._recover_scheduled_chat_runs()
            self._scheduled_chat_recovery_pending = False
        now = normalize_schedule_local_naive(self._runtime_now()) or self._runtime_now()
        self._disable_deleted_chat_targets(now)
        await self._reap_stale_scheduled_chat_runs(now)
        for task_id in list(self.scheduled_tasks.keys()):
            task = self.scheduled_tasks.get(task_id)
            if task is None or not task.enabled:
                continue
            expires = normalize_schedule_local_naive(task.expires_at)
            expired = expires is not None and expires <= now
            nxt = normalize_schedule_local_naive(task.next_run_at)
            if not expired and (nxt is None or nxt > now):
                continue
            try:
                await self._fire_scheduled_task(task, now)
            except Exception:
                logger.exception("Scheduled task tick failed for task_id=%s", task_id)
        await self._drain_scheduled_chat_runs()

    def _disable_deleted_chat_targets(self, now: datetime) -> None:
        changed = False
        for task in self.scheduled_tasks.values():
            if (
                task.kind != ScheduledTaskKind.CHAT_TURN
                or not task.enabled
                or not task.tab_id
                or ttyd_manager.get_tab(task.tab_id) is not None
                or _dot_schedule_target_recovering(task.tab_id)
            ):
                continue
            task.enabled = False
            task.last_status = ScheduledTaskRunStatus.SKIPPED.value
            task.last_error = "target Chat was deleted"
            task.updated_at = now
            changed = True
        if changed:
            self._save_scheduled_tasks()

    def _resolve_probe_cwd(self, task: ScheduledTask) -> Optional[str]:
        """Resolve working directory for ``probe_cmd`` (explicit > tab > workspace)."""
        if task.probe_cwd:
            return task.probe_cwd
        if task.tab_id:
            tab = ttyd_manager.get_tab(task.tab_id)
            tab_cwd = getattr(tab, "cwd", None) if tab is not None else None
            if isinstance(tab_cwd, str) and tab_cwd.strip():
                return tab_cwd.strip()
        if task.workspace_id:
            ws = self.workspaces.get(task.workspace_id)
            if ws is not None and getattr(ws, "path", None):
                return str(ws.path)
        return None

    async def _fire_scheduled_task(
        self, task: ScheduledTask, now: datetime, *, manual: bool = False
    ) -> Optional[ScheduledTaskRun]:
        lock = self._sched_fire_locks.setdefault(task.id, asyncio.Lock())
        if not manual and getattr(task, "probe_command", None) and lock.locked():
            # A previous tick/probe for this task is still running; skip to avoid pileup.
            return None
        async with lock:
            # Updates replace schedule objects while this caller waits.
            current = self.scheduled_tasks.get(task.id)
            if current is None:
                if manual:
                    raise KeyError(task.id)
                return None
            task = current

            # Re-check eligibility under the lock: a concurrent fire (the 5s
            # tick vs a manual run-now, or two run-now clicks) may have already
            # stamped this task. Without this re-check a one-shot could fire
            # twice and run_count could double-increment.
            #
            # The cooldown below is what prevents a *recurring* task from
            # double-firing on concurrent manual run-now calls: such a task
            # stays enabled after firing, so the ``enabled`` re-check does not
            # catch the second call, and the ``next_run_at`` re-check is
            # tick-only (it does not apply to the manual path).
            now = normalize_schedule_local_naive(now) or now
            last_run = normalize_schedule_local_naive(task.last_run_at)
            if last_run is not None and (now - last_run) < self._FIRE_COOLDOWN:
                # A concurrent fire advanced this task within the cooldown
                # window while we waited for the lock. Join it: don't re-fire.
                return (
                    self.scheduled_task_runs.get(task.last_run_id)
                    if task.kind == ScheduledTaskKind.CHAT_TURN and task.last_run_id
                    else None
                )
            if not task.enabled:
                if manual:
                    raise ValueError(f"Scheduled task '{task.id}' is disabled")
                return None
            expires_at = normalize_schedule_local_naive(task.expires_at)
            expired = expires_at is not None and expires_at <= now
            nxt_run = normalize_schedule_local_naive(task.next_run_at)
            if not manual and not expired and (nxt_run is None or nxt_run > now):
                # Already advanced by a concurrent manual fire.
                return None

            if task.kind == ScheduledTaskKind.CHAT_TURN and task.tab_id:
                # Dot still owns a deleted tab before setup/recovery starts,
                # and after rollback clears its pending marker. Do not consume
                # schedules until a usable Dot target is committed.
                # This check and stamping are synchronous on the same loop as
                # Dot's pending marker and target migration.
                if _dot_schedule_target_recovering(task.tab_id):
                    if manual:
                        raise RuntimeError("Dot tab replacement is pending; retry after recovery")
                    return None

            effective_message: Optional[str] = task.message
            should_auto_delete = False
            effective_now = now
            if task.probe_cmd:
                executed_probe_cmd = task.probe_cmd
                executed_trigger_on = task.probe_trigger_on
                probe_cwd = self._resolve_probe_cwd(task)
                probe_result = await execute_probe(
                    executed_probe_cmd,
                    cwd=probe_cwd,
                    timeout_seconds=task.probe_timeout_seconds,
                )
                # Re-fetch after awaiting probe in case the schedule was edited or deleted.
                refreshed = self.scheduled_tasks.get(task.id)
                if (
                    refreshed is None
                    or not refreshed.enabled
                    or refreshed.probe_cmd != executed_probe_cmd
                    or refreshed.probe_trigger_on != executed_trigger_on
                ):
                    return None
                task = refreshed
                done_now = normalize_schedule_local_naive(self._runtime_now()) or now
                effective_now = max(now, done_now)
                evaluation = evaluate_probe(
                    probe_result,
                    trigger_on=task.probe_trigger_on,
                    previous_stdout_hash=task.last_probe_stdout_hash,
                    consecutive_errors=task.consecutive_probe_errors,
                )
                task.last_probe_at = effective_now
                task.last_probe_exit_code = probe_result.exit_code
                task.last_probe_stdout_hash = evaluation.next_stdout_hash
                task.consecutive_probe_errors = evaluation.next_consecutive_errors
                if evaluation.should_trigger:
                    effective_message = format_probe_triggered_prefix(
                        task,
                        probe_result,
                        malfunction_reason=evaluation.malfunction_reason,
                    ) + (task.message or "")
                    should_auto_delete = task.auto_delete_after_trigger
                elif expired:
                    # Final probe at expiration did not match: emit timeout notice and clean up.
                    task.probe_skip_count += 1
                    effective_message = format_wait_for_timeout_message(task)
                    should_auto_delete = True
                else:
                    task.probe_skip_count += 1
                    task.last_status = ScheduledTaskRunStatus.PROBE_SKIPPED.value
                    task.last_error = None
                    task.updated_at = effective_now
                    skip_scheduled_for = (
                        effective_now if manual else (task.next_run_at or effective_now)
                    )
                    if task.run_at is not None:
                        task.enabled = False
                        task.next_run_at = None
                    else:
                        task.next_run_at = self._compute_next_run(task, effective_now)
                    skip_run: Optional[ScheduledTaskRun] = None
                    if task.kind == ScheduledTaskKind.CHAT_TURN and task.tab_id is not None:
                        skip_id = str(uuid.uuid4())
                        skip_run = ScheduledTaskRun(
                            id=skip_id,
                            scheduled_task_id=task.id,
                            tab_id=task.tab_id,
                            client_turn_id=f"probe-skip-{skip_id}",
                            message=task.message or "",
                            status=ScheduledTaskRunStatus.PROBE_SKIPPED,
                            scheduled_for=skip_scheduled_for,
                            queued_at=effective_now,
                            completed_at=effective_now,
                        )
                        self.scheduled_task_runs[skip_run.id] = skip_run
                        task.last_run_id = skip_run.id
                    self._save_scheduled_tasks()
                    return skip_run
            elif expired:
                effective_message = format_wait_for_timeout_message(task)
                should_auto_delete = True

            scheduled_for = effective_now if manual else (task.next_run_at or effective_now)
            # Stamp BEFORE the side effect (crash-idempotent, same pattern as
            # resident agents): persist last_run_at / run_count / next_run_at
            # first so a crash does not re-fire or respawn. One-shot and
            # triggered auto-delete / expired watches disable future ticks.
            task.last_run_at = effective_now
            task.run_count += 1
            task.updated_at = effective_now
            if task.run_at is not None or should_auto_delete:
                task.enabled = False
                task.next_run_at = None
            else:
                task.next_run_at = self._compute_next_run(task, effective_now)
            is_dot_tidy = task.kind == ScheduledTaskKind.CHAT_TURN and _is_dot_tidy_schedule(
                task.id
            )
            chat_run: Optional[ScheduledTaskRun] = None
            if task.kind == ScheduledTaskKind.CHAT_TURN and not is_dot_tidy:
                chat_run = self._queue_scheduled_chat_run(
                    task, scheduled_for, effective_now, message_override=effective_message
                )
            self._save_scheduled_tasks()

            try:
                if is_dot_tidy:
                    from ...dot import get_dot_service

                    task_id = task.id

                    def _record_tidy_result(
                        result: Optional[dict[str, Any]],
                        exc: Optional[Exception],
                    ) -> None:
                        live_task = self.scheduled_tasks.get(task_id)
                        if live_task is None:
                            return
                        if exc is not None:
                            live_task.last_status = "error"
                            live_task.last_error = str(exc) or type(exc).__name__
                        elif result and result.get("ok"):
                            live_task.last_status = "ok"
                            live_task.last_error = None
                        else:
                            live_task.last_status = "error"
                            live_task.last_error = str(
                                (result or {}).get("error") or "Dot isolated tidy failed"
                            )
                        live_task.updated_at = self._runtime_now()
                        self._save_scheduled_tasks()

                    get_dot_service().start_isolated_tidy_background(
                        message=effective_message,
                        on_complete=_record_tidy_result,
                    )
                    task.last_status = "running"
                    task.last_error = None
                elif task.kind == ScheduledTaskKind.CHAT_TURN:
                    assert chat_run is not None
                    await self._drain_scheduled_chat_runs(task.tab_id)
                elif task.kind == ScheduledTaskKind.TAB_MESSAGE:
                    await self._send_tab_message(task.tab_id, effective_message)
                elif task.kind == ScheduledTaskKind.NEW_SESSION:
                    await self._fire_new_session(task, message_override=effective_message)
                elif task.kind == ScheduledTaskKind.HUB_TASK:
                    await self._fire_hub_task(task, message_override=effective_message)
                if task.kind != ScheduledTaskKind.CHAT_TURN:
                    task.last_status = "ok"
                    task.last_error = None
            except Exception as exc:
                logger.exception("Scheduled task %s failed to fire", task.id)
                task.last_status = "error"
                task.last_error = str(exc)

            if should_auto_delete:
                if task.kind == ScheduledTaskKind.CHAT_TURN:
                    if chat_run is not None and chat_run.status in {
                        ScheduledTaskRunStatus.RUNNING,
                        ScheduledTaskRunStatus.COMPLETED,
                    }:
                        self.scheduled_tasks.pop(task.id, None)
                elif task.last_status == "ok":
                    self.scheduled_tasks.pop(task.id, None)

            task.updated_at = self._runtime_now()
            self._save_scheduled_tasks()
            return chat_run

    async def _send_tab_message(self, tab_id: Optional[str], message: Optional[str]) -> None:
        """Type ``message`` into a terminal tab's pane and submit it (Enter).

        Used by the ``tab_message`` scheduled-task kind. Every tab (plain
        terminal or managed agent) owns a tmux session named
        ``claude-hub-<tab_id[:8]>``, so the same tmux paste path that
        delivers managed-session messages can target any tab.

        The fields are ``Optional`` because the durable schema allows nulls;
        create/update validation guarantees they are set for this kind, and
        the guards below re-check defensively.

        Delivery is best-effort: the message is pasted and submitted, but
        there is no worker-ACK state machine (unlike
        ``send_session_message``). A tab whose tmux session is gone raises,
        which the fire path records as ``last_status=error``.
        """
        from ...ttyd_manager import _tmux_session_name

        if not tab_id:
            raise ValueError("tab_id is required")
        if not message:
            raise ValueError("message is required")
        if ttyd_manager.get_tab(tab_id) is None:
            raise ValueError(f"Terminal tab '{tab_id}' not found")
        await self._send_tmux_message(_tmux_session_name(tab_id), message)

    async def _best_effort_delete_session(
        self, session_id: str | None, *, before_delete: Callable[[], bool] | None = None
    ) -> None:
        """Best-effort teardown of an ephemeral session; never raises."""
        if not session_id:
            return
        try:
            if before_delete is None:
                await self.delete_session(session_id)
            else:
                await self.delete_session(session_id, before_delete=before_delete)
        except Exception:
            logger.exception("Best-effort delete of scheduled-task session %s failed", session_id)

    def _resolve_fire_env_preset(self, task: ScheduledTask) -> Optional[str]:
        """Return the task's env preset, re-validating at fire time.

        The preset was resolved when the schedule was created or edited, but a
        custom preset can be deleted or corrupted afterwards. Fail the fire
        with a message that names the schedule and preset so ``last_error``
        explains why no worker was spawned.
        """
        if not task.env_preset:
            return task.env_preset
        from ...env_preset_resolver import (
            EnvPresetNotFoundError,
            EnvPresetParseError,
            resolve_env_preset,
        )

        try:
            resolve_env_preset(task.env_preset)
        except (EnvPresetNotFoundError, EnvPresetParseError) as exc:
            raise ValueError(
                f"scheduled task {task.name!r} references env preset "
                f"{task.env_preset!r} that is no longer available; edit the schedule "
                f"to choose a valid preset ({exc})"
            ) from None
        return task.env_preset

    @staticmethod
    def _scheduled_session_kind(agent_type: AgentType) -> SessionKind:
        """Select Chat for Chat-only workspace providers; keep Terminal default."""
        from claude_hub.services.agent_stream.providers.spec import Surface, get_spec

        spec = get_spec(agent_type)
        if spec.runs_on(Surface.MANAGED_CHAT) and not spec.runs_on(Surface.MANAGED_TERMINAL):
            return SessionKind.CHAT
        return SessionKind.TERMINAL

    async def _fire_new_session(
        self, task: ScheduledTask, *, message_override: Optional[str] = None
    ) -> None:
        """Create a new session in the workspace and send it the message."""
        env_preset = self._resolve_fire_env_preset(task)
        assert task.workspace_id is not None
        effective_message = message_override if message_override is not None else task.message
        assert effective_message is not None
        session_kind = self._scheduled_session_kind(task.agent_type)
        session = await self.ensure_workspace_agent(
            task.workspace_id,
            EnsureWorkspaceAgentRequest(
                agent_type=task.agent_type,
                session_kind=session_kind,
                ephemeral=True,
                caller_owned_ephemeral=True,
                role=WorkspaceSessionRole.ORCHESTRATOR,
                reuse_existing=False,
                env_preset=env_preset,
            ),
        )
        try:
            await self.send_session_message(session.id, effective_message)
        except Exception:
            # The send failed; tear down the just-created ephemeral session so
            # a fire failure does not strand an idle orchestrator.
            await self._best_effort_delete_session(session.id)
            raise

    async def _fire_hub_task(
        self, task: ScheduledTask, *, message_override: Optional[str] = None
    ) -> None:
        """Publish a system-internal task on a caller-owned ephemeral orchestrator.

        The task runs through the normal reviewed-task flow; when the worker
        reports completion, ``_handle_internal_task_report`` marks it DONE
        (skipping human review) and the auto-cleanup hook deletes the ephemeral
        session so no agent / reviewer resources are held.
        """
        now = self._runtime_now()
        env_preset = self._resolve_fire_env_preset(task)
        # Validation at create/update time guarantees task_title and message are
        # set for hub_task; assert so the type checker sees non-Optional str.
        assert task.workspace_id is not None
        assert task.task_title is not None
        effective_message = message_override if message_override is not None else task.message
        assert effective_message is not None
        session_kind = self._scheduled_session_kind(task.agent_type)
        internal_task = self._create_task(
            task.workspace_id,
            WorkspaceTaskCreate(
                title=task.task_title,
                prompt=effective_message,
                task_mode=WorkspaceTaskMode.REVIEWED,
                execution_complexity=WorkspaceTaskExecutionComplexity.AUTO,
                agent_type=task.agent_type,
                session_kind=session_kind,
            ),
            system_internal=True,
            internal_kind="scheduled",
        )
        session = await self.ensure_workspace_agent(
            task.workspace_id,
            EnsureWorkspaceAgentRequest(
                agent_type=task.agent_type,
                session_kind=session_kind,
                ephemeral=True,
                caller_owned_ephemeral=True,
                role=WorkspaceSessionRole.ORCHESTRATOR,
                reuse_existing=False,
                env_preset=env_preset,
            ),
        )
        try:
            # Agent creation yields while the task is still editable. Validate
            # and transition the current contract, never the pre-await copy.
            internal_task = self.tasks[internal_task.id]
            if internal_task.status != WorkspaceTaskStatus.TODO:
                raise RuntimeError("Scheduled task changed while its worker was being created")
            require_task_dependencies(self.tasks, internal_task)
            internal_task = apply_task_update(
                internal_task,
                {
                    "status": WorkspaceTaskStatus.QUEUED,
                    "queued_at": now,
                    "dispatch_attempt": internal_task.dispatch_attempt + 1,
                    "dispatch_reason": "scheduled",
                    "updated_at": now,
                },
                cause="scheduled",
            )
            self.tasks[internal_task.id] = internal_task
            await self._dispatch_task_to_session(internal_task, session)
        except Exception as exc:
            # Preserve edits made during async preparation/dispatch, including
            # dependencies. A concurrent terminal report or reassignment wins.
            try:
                current = self.tasks.get(internal_task.id)
                if (
                    current is not None
                    and current.status in (WorkspaceTaskStatus.TODO, WorkspaceTaskStatus.QUEUED)
                    and current.session_id in (None, session.id)
                ):
                    self.tasks[current.id] = apply_task_update(
                        current,
                        {
                            "status": WorkspaceTaskStatus.FAILED,
                            "failure_reason": str(exc),
                            "failed_at": self._runtime_now(),
                            "updated_at": self._runtime_now(),
                        },
                        cause="scheduled",
                    )
                    self._save_state()
            finally:
                # Persistence failure must not skip cleanup. delete_session's
                # non-terminal-reference guard protects a reassigned worker.
                await self._best_effort_delete_session(session.id)
            raise
