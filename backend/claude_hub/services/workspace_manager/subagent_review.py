"""Independent, short-lived Chat reviewers for workspace task results."""

import asyncio
import json
import os
import re
import uuid

from claude_hub.models import StreamModelOption
from claude_hub.models.subagent import SubagentCreate, SubagentTurnStatus
from claude_hub.services import maso_discovery
from claude_hub.services import subagents as subagents_mod
from claude_hub.services.cross_review_settings import read_cross_review_settings
from claude_hub.services.cross_reviewer import (
    _ORIGINAL_DISCOVER_MASO_SERVICE,
    read_cached_quota_map,
    resolve_active_maso_tab_model,
    select_cross_reviewer_candidates,
)
from claude_hub.services.maso_discovery import discover_maso_service
from claude_hub.services.task_transitions import apply_task_update

from ._constants import *  # noqa: F401,F403
from ._task_execution import TaskExecutionConflict
from .prompts.review import BLIND_REVIEW_RULES

_CHAT_SUBAGENT_PROVIDERS = frozenset(
    {
        AgentType.CLAUDE,
        AgentType.CODEX,
        AgentType.CURSOR,
        AgentType.MASO,
        AgentType.ANTIGRAVITY,
    }
)


class _SubagentTaskReviewMixin:
    def _subagent_review_is_active(self: Any, task: WorkspaceTask) -> bool:
        review = getattr(self, "_subagent_review_tasks", {}).get(task.id)
        return bool(task.review_session_id is None and review and not review.done())

    def _get_live_subagent_service(self: Any) -> Any:
        service = subagents_mod.get_subagent_service()
        if getattr(self, "_subagent_task_review_enabled", False) or getattr(
            service, "_started", False
        ):
            return service
        return None

    def _should_use_subagent_task_review(
        self: Any,
        workspace: Workspace,
        task: WorkspaceTask,
        trigger_report: AgentReport,
    ) -> bool:
        reviewer = self.sessions.get(task.review_session_id) if task.review_session_id else None
        return bool(
            workspace.target == ExecutionTarget.LOCAL
            and not self._is_goal_packet_approval_review(task, trigger_report)
            and not (
                reviewer
                and reviewer.role == WorkspaceSessionRole.REVIEWER
                and not reviewer.ephemeral
                and not reviewer.archived
                and reviewer.status != ManagedSessionStatus.STOPPED
            )
            and self._get_live_subagent_service()
        )

    def _start_subagent_task_review(
        self: Any,
        workspace: Workspace,
        task: WorkspaceTask,
        trigger_report: AgentReport,
    ) -> None:
        if not self._liveness_review_claim_valid(task):
            return
        now = self._runtime_now()
        lessons = self._lesson_context_payload(
            workspace, f"{task.title}\n{task.prompt}\n{trigger_report.message}"
        )
        lesson_ids = self._record_inlined_lesson_hits(task, lessons, now=now)
        run = task.autonomous_run
        if task.task_mode == WorkspaceTaskMode.AUTONOMOUS:
            run = run or self._default_autonomous_run(
                task.id,
                task.autonomy_policy.max_iterations if task.autonomy_policy else 3,
            )
            phase = AutonomousRunPhase.EVALUATING
            run = run.model_copy(
                update={
                    "phase": phase,
                    "status_summary": self._autonomous_phase_label(phase),
                    "next_action": self._autonomous_next_action(phase),
                }
            )
        self.tasks[task.id] = apply_task_update(
            task,
            {
                "status": WorkspaceTaskStatus.REVIEW,
                "review_session_id": None,
                "review_attempts": task.review_attempts + 1,
                "review_requested_at": now,
                "review_completed_at": None,
                "review_skipped_at": None,
                "review_skip_reason": None,
                "completed_at": None,
                "human_acceptance_requested_at": None,
                "human_accepted_at": None,
                "autonomous_run": run,
                "feedback_lesson_ids": list(
                    dict.fromkeys([*task.feedback_lesson_ids, *lesson_ids])
                ),
                "updated_at": now,
            },
            cause="review_request",
        )
        self._save_state()
        tasks: dict[str, asyncio.Task[None]] | None = getattr(self, "_subagent_review_tasks", None)
        if tasks is None:
            tasks = {}
            self._subagent_review_tasks = tasks
        review = asyncio.create_task(
            self._execute_subagent_task_review(
                workspace, self.tasks[task.id], trigger_report, lessons
            )
        )
        tasks[task.id] = review
        review.add_done_callback(
            lambda done: tasks.pop(task.id, None) if tasks.get(task.id) is done else None
        )

    async def _execute_subagent_task_review(
        self: Any,
        workspace: Workspace,
        task: WorkspaceTask,
        trigger_report: AgentReport,
        lessons: list[dict[str, Any]],
    ) -> None:
        worker = self.sessions.get(task.session_id) if task.session_id else None
        cwd = task.worktree_path or (worker.workspace_path if worker else None) or workspace.path
        marker = "subagent-reviewer:error"
        state = AgentReportState.REVIEW_NEEDS_INPUT
        message = "Blind review failed to run; human intervention is required."
        validation = risks = None
        try:

            async def git_rc(*args: str) -> tuple[int, str]:
                proc = await asyncio.create_subprocess_exec(
                    "git",
                    "-C",
                    cwd,
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    out, _ = await asyncio.wait_for(proc.communicate(), 10)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    return 124, "Git command timed out"
                return proc.returncode or 0, out.decode(errors="replace")[:30000]

            _, branch = await git_rc("rev-parse", "--abbrev-ref", "HEAD")
            _, head_sha = await git_rc("rev-parse", "HEAD")
            branch = branch.strip()
            head_sha = head_sha.strip()
            _, status = await git_rc("status", "--short")
            _, wt_diff_stat = await git_rc("diff", "HEAD", "--stat")
            _, wt_diff_patch = await git_rc("diff", "HEAD")

            committed_diff_stat = ""
            committed_diff_patch = ""
            base_commit = ""
            if head_sha:
                if branch and branch not in {"main", "master", "develop", "HEAD"}:
                    for base_ref in ("main", "master", "origin/main", "origin/master"):
                        rc_mb, mb_out = await git_rc("merge-base", "HEAD", base_ref)
                        candidate_mb = mb_out.strip()
                        if rc_mb == 0 and candidate_mb and candidate_mb != head_sha:
                            base_commit = candidate_mb
                            break
                if not base_commit and task.started_at is not None:
                    rc_log, log_out = await git_rc(
                        "log",
                        f"--since={task.started_at.isoformat()}",
                        "--format=%H",
                    )
                    commits = [line.strip() for line in log_out.splitlines() if line.strip()]
                    if rc_log == 0 and commits:
                        oldest = commits[-1]
                        rc_parent, parent_out = await git_rc("rev-parse", f"{oldest}^")
                        if rc_parent == 0 and parent_out.strip():
                            base_commit = parent_out.strip()
                if base_commit:
                    _, committed_diff_stat = await git_rc("diff", "--stat", f"{base_commit}..HEAD")
                    _, committed_diff_patch = await git_rc("diff", f"{base_commit}..HEAD")
                elif not wt_diff_patch.strip():
                    # Fallback on single-commit or direct-branch repos so a clean
                    # committed worktree still exposes the latest commit diff.
                    _, committed_diff_stat = await git_rc(
                        "show", "--stat", "--format=oneline", "HEAD"
                    )
                    _, committed_diff_patch = await git_rc("show", "--format=medium", "HEAD")

            diff_stat_parts = [p for p in (committed_diff_stat.strip(), wt_diff_stat.strip()) if p]
            diff_patch_parts = [
                p for p in (committed_diff_patch.strip(), wt_diff_patch.strip()) if p
            ]
            diff_stat = "\n".join(diff_stat_parts)
            diff_patch = "\n\n".join(diff_patch_parts)
            guidance = self._review_guidance_block(workspace, trigger_report)
            from claude_hub.services.dot.context import recall_worker_preferences

            reviewer_prefs = recall_worker_preferences(
                workspace.id,
                workspace.name,
                f"{task.title}\n{task.prompt}\n{trigger_report.message}",
                writable=False,
            )
            failures = [
                r
                for r in self.reports.values()
                if r.task_id == task.id
                and r.state == AgentReportState.REVIEW_FAILED
                and r.review_cycle < task.review_cycle
            ]
            previous = max(failures, key=lambda r: r.created_at).message if failures else ""
            contract_goal = task.goal or (
                task.goal_packet.objective if task.goal_packet else task.title
            )
            contract_done_when = task.done_when or (
                task.goal_packet.acceptance_criteria if task.goal_packet else []
            )
            contract_out_of_scope = task.out_of_scope or (
                task.goal_packet.out_of_scope if task.goal_packet else []
            )
            prompt = (
                f"Independently review the implementation in {cwd}. Inspect the actual diff and code.\n"
                f"Task: {task.title}\n"
                f"Goal: {contract_goal}\n"
                f"Done when: {contract_done_when}\n"
                f"Out of scope: {contract_out_of_scope}\n"
                f"Brief:\n{task.prompt}\n"
                f"Goal packet: {task.goal_packet}\n"
                f"{guidance}{reviewer_prefs}\nWorkspace lessons: {lessons}\n"
                f"Git status:\n{status}\nGit diff summary:\n{diff_stat}\n"
                f"Git diff excerpt (inspect files in {cwd} directly if truncated):\n{diff_patch[:20000]}\n"
                f"Changed files: {trigger_report.changed_files}\nValidation: {trigger_report.validation}\n"
                f"Previous blocking review: {previous[:8000]}\nWorker response: {trigger_report.message if previous else ''}\n"
                f'{BLIND_REVIEW_RULES}\nEnd with <task-review>{{"verdict":"review_passed|review_failed|review_needs_input","summary":"...","validation":"...","risks":"...","findings":[{{"severity":"P0|P1|P2","file":"path:line","summary":"...","fix":"..."}}]}}</task-review>'
            )
            worker_agent_type = worker.agent_type if worker else task.agent_type
            worker_env = dict(worker.env or {}) if worker else {}
            if worker and worker.tab_id:
                spec_key = (
                    "MASO_MODEL"
                    if worker_agent_type == AgentType.MASO
                    else ("CURSOR_MODEL" if worker_agent_type == AgentType.CURSOR else "")
                )
                if spec_key and (
                    not worker_env.get(spec_key)
                    or worker_env.get(spec_key, "").strip().lower()
                    in {"auto", "default", "recommended"}
                ):
                    active_model = resolve_active_maso_tab_model(worker.tab_id)
                    if active_model:
                        worker_env[spec_key] = active_model
            maso_url: str | None = None
            maso_model_options: list[str | StreamModelOption] = []
            default_maso_model: str | None = None
            should_probe_maso = not (
                os.environ.get("PYTEST_CURRENT_TEST")
                and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
                and discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
                and maso_discovery.discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
            )
            if should_probe_maso:
                probe = (
                    discover_maso_service
                    if discover_maso_service is not _ORIGINAL_DISCOVER_MASO_SERVICE
                    else maso_discovery.discover_maso_service
                )
                try:
                    discovered_url, discovered_models, discovered_default = await probe(worker_env)
                    maso_url = discovered_url
                    maso_model_options = list(discovered_models)
                    default_maso_model = discovered_default
                except Exception:
                    maso_url = None
            quota_map = await read_cached_quota_map()
            settings = await asyncio.to_thread(read_cross_review_settings)
            cursor_models: list[Any] = []
            if any(
                p.provider == "cursor" and p.effort for p in (settings.preferred_candidates or ())
            ):
                from ..agent_stream.native import available_models_for

                try:
                    cursor_models = list(await available_models_for("cursor"))
                except Exception:
                    cursor_models = []
            candidates = list(
                select_cross_reviewer_candidates(
                    worker_agent_type,
                    worker_env,
                    maso_base_url=maso_url,
                    maso_models=maso_model_options,
                    default_maso_model=default_maso_model,
                    cursor_models=cursor_models,
                    quota_by_provider=quota_map,
                    allow_same_model_fallback=False,
                    preferred_candidates=settings.preferred_candidates,
                    quota_reserve_percent=getattr(settings, "quota_reserve_percent", 15),
                )
            )
            errors = []
            service = self._get_live_subagent_service()
            for index, candidate in enumerate(candidates):
                record_id = None
                try:
                    record, turn = await service.create(
                        SubagentCreate(
                            agent_type=AgentType(candidate.provider),
                            model=candidate.model,
                            effort=candidate.effort,
                            env=dict(candidate.env or {}),
                            parent_tab_id=None,
                            caller_tab_id=None,
                            caller_subagent_id=None,
                            cwd=cwd,
                            prompt=prompt,
                            keep=False,
                            solo_mode=True,
                            call_id=f"task-review:{task.id}:{task.review_cycle}:{task.review_attempts}:{index}",
                        )
                    )
                    record_id = record.id
                    while turn.status == SubagentTurnStatus.RUNNING:
                        record, turn = await service.wait_turn(
                            record.id, turn.turn_id, wait_seconds=30.0
                        )
                    if turn.status != SubagentTurnStatus.COMPLETED or not turn.final_text:
                        raise ValueError(str(turn.error or turn.status))
                    match = re.search(
                        r"<task-review>\s*(.*?)\s*</task-review>",
                        turn.final_text,
                        re.DOTALL,
                    )
                    if not match:
                        raise ValueError("missing task-review JSON")
                    data = json.loads(match.group(1))
                    findings = data.get("findings", [])
                    if not isinstance(findings, list) or any(
                        not isinstance(f, dict) for f in findings
                    ):
                        raise ValueError("invalid findings")
                    state = AgentReportState(data["verdict"])
                    if state not in {
                        AgentReportState.REVIEW_PASSED,
                        AgentReportState.REVIEW_FAILED,
                        AgentReportState.REVIEW_NEEDS_INPUT,
                    }:
                        raise ValueError("invalid verdict")
                    if state == AgentReportState.REVIEW_FAILED and not any(
                        str(f.get("severity", "")).upper() in {"P0", "P1"} for f in findings
                    ):
                        state = AgentReportState.REVIEW_PASSED
                    message = (
                        str(data.get("summary", ""))
                        + "\n"
                        + "\n".join(
                            f"{f.get('severity', '')} {f.get('file', '')}: {f.get('summary', '')} Fix: {f.get('fix', '')}"
                            for f in findings
                        )
                    )
                    validation = str(data.get("validation") or "")
                    risks = str(data.get("risks") or "")
                    marker = f"subagent-reviewer:{record.id}"
                    break
                except asyncio.CancelledError:
                    if record_id:
                        await asyncio.shield(
                            service.close(record_id, reason="task review cancelled")
                        )
                    raise
                except Exception as exc:
                    errors.append(f"{candidate.provider}: {exc}")
            else:
                message += " " + ("; ".join(errors) or "No reviewer candidate available.")
        except Exception as exc:
            logger.exception("Subagent task review failed task_id=%s", task.id)
            message += f" {exc}"
        now = self._runtime_now()
        try:
            async with self._workspace_execution_operation(task):
                async with self.workspace_mutation_lock(task.workspace_id):
                    live = self.tasks.get(task.id)
                    if (
                        not live
                        or live.status != WorkspaceTaskStatus.REVIEW
                        or live.review_cycle != task.review_cycle
                        or live.review_attempts != task.review_attempts
                        or live.review_completed_at is not None
                    ):
                        return
                    reviewer = ManagedSession(
                        id=marker,
                        workspace_id=workspace.id,
                        tab_id=marker,
                        role=WorkspaceSessionRole.REVIEWER,
                        agent_type=worker.agent_type if worker else task.agent_type,
                        status=ManagedSessionStatus.IDLE,
                        title="Subagent reviewer",
                        workspace_path=cwd,
                        tmux_session="",
                        created_at=now,
                        updated_at=now,
                    )
                    report = AgentReport(
                        id=str(uuid.uuid4()),
                        workspace_id=workspace.id,
                        task_id=task.id,
                        session_id=marker,
                        state=state,
                        message=message,
                        validation=validation,
                        risks=risks,
                        review_cycle=live.review_cycle,
                        created_at=now,
                    )
                    update = state_policy.compute_reviewer_verdict_task_update(
                        report_state=state,
                        reviewer_session_id=marker,
                        now=now,
                        report_review_cycle=report.review_cycle,
                        existing_review_completed_at=live.review_completed_at,
                        existing_reviewed_at=live.reviewed_at,
                        existing_human_acceptance_requested_at=live.human_acceptance_requested_at,
                        preserve_existing_review_completed_at=True,
                        preserve_existing_reviewed_at=False,
                        preserve_existing_human_acceptance_requested_at=True,
                        human_acceptance_for_passed=True,
                    )
                    phase = None
                    if live.task_mode == WorkspaceTaskMode.AUTONOMOUS:
                        run, phase = self._autonomous_run_after_evaluation(
                            live, reviewer, report, now=now
                        )
                        update["autonomous_run"] = run
                        update["human_acceptance_requested_at"] = (
                            now if phase == AutonomousRunPhase.PASSED else None
                        )
                    self.reports[report.id] = report
                    self.tasks[live.id] = apply_task_update(live, update, cause="review_verdict")
                    wake_targets: set[tuple[str, str]] = set()
                    bridge_wake = self._bridge_report_to_agent_event(report, reviewer)
                    if bridge_wake is not None:
                        wake_targets.add(bridge_wake)
                    self._save_workspace_state(workspace.id)
                    if wake_targets:
                        self._wake_report_intake_runs(wake_targets)
                await self._handle_review_report(
                    self.tasks[live.id],
                    reviewer,
                    report,
                    autonomous_next_phase_override=phase,
                )
                self._notify_dot_task_committed(self.tasks.get(live.id))
        except (KeyError, TaskExecutionConflict):
            # Ownership or the task itself changed while the reviewer was running.
            return
