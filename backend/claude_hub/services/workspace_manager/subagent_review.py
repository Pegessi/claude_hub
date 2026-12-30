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
    is_heterogeneous_reviewer,
    read_cached_quota_map,
    resolve_active_maso_tab_model,
    select_cross_reviewer_candidates,
)
from claude_hub.services.maso_discovery import discover_maso_service
from claude_hub.services.service_restart import ReviewContinuation
from claude_hub.services.subagent_task_lifecycle import drain_post_review_followups_for_task
from claude_hub.services.task_transitions import apply_task_update
from claude_hub.services.workspace_identity import resolve_path

from ._constants import *  # noqa: F401,F403
from ._task_execution import TaskExecutionConflict
from .prompts.review import BLIND_REVIEW_RULES

_PLANNED_RESTART = "Blind review interrupted by planned restart"

_SUBAGENT_ID_RE = re.compile(r"\bsa-[0-9a-f]{12}\b", re.IGNORECASE)
_BLOCKING_SEVERITY_RE = re.compile(
    r"(?:^|\b)(P0|P1)(?!\s*(?:/\s*(?:P0|P1))?\s*(?:blocking\s+)?(?:defects?|findings?|issues?|blockers?|items?)?\s*(?:[:=—\-]|\bis\b|\bare\b)?\s*(?:none|0|zero|nil|n/a|无|没有)\b)\b",
    re.MULTILINE | re.IGNORECASE,
)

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
        if getattr(service, "_shutting_down", False) is True:
            return None
        if getattr(self, "_subagent_task_review_enabled", False) or getattr(
            service, "_started", False
        ):
            return service
        return None

    def _extract_verified_review_subagent_ids(
        self: Any,
        trigger_report: AgentReport,
    ) -> list[str]:
        candidates: list[str] = []
        for text in (
            trigger_report.verified_review_subagent_id,
            trigger_report.review_reason,
        ):
            if not text:
                continue
            for match in _SUBAGENT_ID_RE.finditer(text):
                found = match.group(0).lower()
                if found not in candidates:
                    candidates.append(found)
        return candidates

    def _parse_verified_subagent_review_pass(
        self: Any,
        final_text: str,
    ) -> tuple[bool, str, str, str]:
        text = (final_text or "").strip()
        if not text:
            return False, "", "", ""
        for tag in ("task-review", "goal-review"):
            match = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", text, re.DOTALL | re.IGNORECASE)
            if not match:
                continue
            try:
                data = json.loads(match.group(1))
            except Exception:
                return False, "", "", ""
            if not isinstance(data, dict):
                return False, "", "", ""
            findings = data.get("findings", [])
            if not isinstance(findings, list) or any(not isinstance(f, dict) for f in findings):
                return False, "", "", ""
            has_blocking = any(
                str(f.get("severity", "")).strip().upper() in {"P0", "P1"}
                or bool(
                    _BLOCKING_SEVERITY_RE.search(
                        f"{f.get('summary') or ''}\n{f.get('fix') or ''}\n{f.get('file') or ''}"
                    )
                )
                for f in findings
            )
            if has_blocking:
                return False, "", "", ""
            combined_json_text = "\n".join(
                str(data.get(k) or "") for k in ("summary", "validation", "risks")
            )
            if _BLOCKING_SEVERITY_RE.search(combined_json_text) or _BLOCKING_SEVERITY_RE.search(
                text[: match.start()] + "\n" + text[match.end() :]
            ):
                return False, "", "", ""
            raw_verdict = str(data.get("verdict") or "").strip().lower()
            if raw_verdict in {"review_needs_input", "needs_input"}:
                return False, "", "", ""
            if raw_verdict not in {"review_passed", "pass", "passed", "review_failed", "block"}:
                return False, "", "", ""
            if raw_verdict in {"review_failed", "block"}:
                has_non_blocking = bool(findings) and all(
                    str(f.get("severity", "")).strip().upper() in {"P2", "P3"} for f in findings
                )
                if not has_non_blocking:
                    return False, "", "", ""
            summary = str(
                data.get("summary") or "Verified heterogeneous subagent blind review passed."
            )
            notes = "\n".join(
                f"{f.get('severity', '')} {f.get('file', '')}: {f.get('summary', '')} Fix: {f.get('fix', '')}".strip()
                for f in findings
            )
            message = f"{summary}\n{notes}".strip() if notes else summary
            return (
                True,
                message,
                str(data.get("validation") or ""),
                str(data.get("risks") or ""),
            )

        if _BLOCKING_SEVERITY_RE.search(text):
            return False, "", "", ""
        lower = text.lower()
        if "review_failed" in lower or "review_needs_input" in lower:
            return False, "", "", ""
        if re.search(r"\bverdict\s*[:=]\s*(?:block|fail|failed|rejected)\b", lower):
            return False, "", "", ""
        has_pass_signal = bool(
            "review_passed" in lower
            or re.search(r"\bverdict\s*[:=]\s*(?:review_passed|pass|passed|approved)\b", lower)
            or re.search(r"(?:^|\n)\s*(?:#+\s*)?verdict\s*[:\-]?\s*pass\b", lower)
            or (
                "pass" in lower
                and (
                    "0 p0" in lower
                    or "zero p0" in lower
                    or "no p0" in lower
                    or "no blocking" in lower
                    or "无阻塞" in lower
                    or "0 项 p0" in lower
                )
            )
        )
        if not has_pass_signal:
            return False, "", "", ""
        summary_lines = [line.strip() for line in text.splitlines() if line.strip()][:6]
        return True, "\n".join(summary_lines)[:1200], "", ""

    async def _try_reuse_verified_subagent_review(
        self: Any,
        workspace: Workspace,
        task: WorkspaceTask,
        trigger_report: AgentReport,
    ) -> bool:
        if (
            workspace.target != ExecutionTarget.LOCAL
            or task.task_mode != WorkspaceTaskMode.REVIEWED
            or self._is_goal_packet_approval_review(task, trigger_report)
            or trigger_report.state
            not in {AgentReportState.COMPLETED, AgentReportState.READY_FOR_REVIEW}
        ):
            return False
        candidate_ids = self._extract_verified_review_subagent_ids(trigger_report)
        if not candidate_ids:
            return False
        service = subagents_mod.get_subagent_service()
        subagents_map = getattr(service, "_subagents", None) or {}
        if not subagents_map:
            return False

        worker = self.sessions.get(task.session_id) if task.session_id else None
        worker_agent_type = worker.agent_type if worker else task.agent_type
        worker_env = dict(worker.env or {}) if worker else {}
        if worker and worker.tab_id:
            from claude_hub.services.agent_stream.providers.spec import get_spec

            spec_key = get_spec(worker_agent_type).model_env_key or ""
            if spec_key and (
                not worker_env.get(spec_key)
                or worker_env.get(spec_key, "").strip().lower()
                in {"auto", "default", "recommended"}
            ):
                active_model = resolve_active_maso_tab_model(worker.tab_id)
                if active_model:
                    worker_env[spec_key] = active_model

        task_cwd = (
            task.worktree_path
            or (worker.workspace_path if worker and worker.workspace_path else None)
            or workspace.path
        )
        allowed_cwds = {resolve_path(task_cwd)} if task_cwd else set()
        task_floor = task.started_at or task.created_at

        for subagent_id in candidate_ids:
            record = subagents_map.get(subagent_id)
            if record is None:
                continue
            belongs_to_worker_tab = bool(
                worker and worker.tab_id and record.parent_tab_id == worker.tab_id
            )
            belongs_to_task_cwd = bool(record.cwd and resolve_path(record.cwd) in allowed_cwds)
            if not belongs_to_task_cwd:
                continue
            if worker and worker.tab_id:
                if not belongs_to_worker_tab:
                    continue
            elif record.parent_tab_id:
                continue

            if task_floor is not None and record.created_at is not None:
                if record.created_at.timestamp() < task_floor.timestamp():
                    continue

            if not record.turns:
                continue
            last_turn = record.turns[-1]
            if last_turn.status != SubagentTurnStatus.COMPLETED or not last_turn.final_text:
                continue

            subagent_env: dict[str, str] = {}
            if record.tab_id and getattr(service, "runtime", None) is not None:
                try:
                    sub_tab = service.runtime.get_tab(record.tab_id)
                    if sub_tab is not None and getattr(sub_tab, "env", None):
                        subagent_env = dict(sub_tab.env)
                except Exception:
                    subagent_env = {}
            if record.model:
                from claude_hub.services.agent_stream.providers.spec import get_spec

                model_key = get_spec(record.agent_type).model_env_key
                if model_key and not subagent_env.get(model_key):
                    subagent_env[model_key] = record.model

            if not is_heterogeneous_reviewer(
                worker_agent_type,
                worker_env,
                record.agent_type,
                subagent_env,
                reviewer_model=record.model,
            ):
                continue

            passed, summary_msg, parsed_val, parsed_risks = (
                self._parse_verified_subagent_review_pass(last_turn.final_text)
            )
            if not passed:
                continue

            verified_requires_decision = False
            for tag in ("task-review", "goal-review"):
                tag_match = re.search(
                    rf"<{tag}>\s*(.*?)\s*</{tag}>",
                    last_turn.final_text,
                    re.DOTALL | re.IGNORECASE,
                )
                if tag_match:
                    try:
                        tag_data = json.loads(tag_match.group(1))
                        if isinstance(tag_data, dict):
                            verified_requires_decision = bool(
                                tag_data.get("requires_human_decision")
                                or tag_data.get("requires_human_judgment")
                            )
                    except Exception:
                        pass
                    break

            now = self._runtime_now()
            marker = f"subagent-reviewer:{record.id}"
            reviewer = ManagedSession(
                id=marker,
                workspace_id=workspace.id,
                tab_id=record.tab_id or marker,
                role=WorkspaceSessionRole.REVIEWER,
                agent_type=record.agent_type,
                status=ManagedSessionStatus.IDLE,
                title="Verified subagent reviewer",
                workspace_path=task_cwd,
                tmux_session="",
                env=subagent_env,
                created_at=now,
                updated_at=now,
            )
            verdict_report = AgentReport(
                id=str(uuid.uuid4()),
                workspace_id=workspace.id,
                task_id=task.id,
                session_id=marker,
                state=AgentReportState.REVIEW_PASSED,
                message=(
                    f"Reused verified heterogeneous subagent review ({record.id}, "
                    f"{record.agent_type.value}:{record.model or 'default'}).\n{summary_msg}"
                ).strip(),
                validation=parsed_val or trigger_report.validation,
                risks=parsed_risks or trigger_report.risks,
                requires_human_decision=verified_requires_decision,
                requires_human_judgment=verified_requires_decision,
                verified_review_subagent_id=record.id,
                review_cycle=task.review_cycle,
                created_at=now,
            )
            lessons = self._lesson_context_payload(
                workspace, f"{task.title}\n{task.prompt}\n{trigger_report.message}"
            )
            lesson_ids = self._record_inlined_lesson_hits(task, lessons, now=now)
            update = state_policy.compute_reviewer_verdict_task_update(
                report_state=AgentReportState.REVIEW_PASSED,
                reviewer_session_id=marker,
                now=now,
                report_review_cycle=verdict_report.review_cycle,
                existing_review_completed_at=None,
                existing_reviewed_at=task.reviewed_at,
                existing_human_acceptance_requested_at=task.human_acceptance_requested_at,
                preserve_existing_review_completed_at=False,
                preserve_existing_reviewed_at=False,
                preserve_existing_human_acceptance_requested_at=True,
                human_acceptance_for_passed=True,
            )
            update.update(
                {
                    "review_attempts": task.review_attempts + 1,
                    "review_requested_at": task.review_requested_at or now,
                    "review_skipped_at": None,
                    "review_skip_reason": None,
                    "feedback_lesson_ids": list(
                        dict.fromkeys([*task.feedback_lesson_ids, *lesson_ids])
                    ),
                }
            )
            self.reports[verdict_report.id] = verdict_report
            self.tasks[task.id] = apply_task_update(task, update, cause="review_verdict")
            wake_targets: set[tuple[str, str]] = set()
            bridge_wake = self._bridge_report_to_agent_event(verdict_report, reviewer)
            if bridge_wake is not None:
                wake_targets.add(bridge_wake)
            self._save_workspace_state(workspace.id)
            if wake_targets:
                self._wake_report_intake_runs(wake_targets)
            origin_cycle = verdict_report.review_cycle or task.review_cycle
            origin_epoch = task.execution_epoch
            from claude_hub.services.subagent_task_lifecycle import (
                cancel_active_task_review,
                on_task_closed,
                on_task_review_converged,
            )

            try:
                await self._after_review_passed_effects(
                    task.id,
                    marker,
                    verdict_report,
                    expected_tab_id=reviewer.tab_id,
                    expected_created_at=reviewer.created_at,
                )
                converged_task = self.tasks.get(task.id)
                self._notify_dot_task_committed(converged_task)
                if converged_task is not None:
                    await on_task_review_converged(
                        converged_task,
                        verdict="passed",
                        summary=verdict_report.message,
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
                                "Failed to close linked subagent after verified review "
                                "auto-completion task_id=%s",
                                latest_task.id,
                            )
            return True
        return False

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
        self._schedule_blind_review(workspace, self.tasks[task.id], trigger_report, lessons)

    def _schedule_blind_review(
        self: Any,
        workspace: Workspace,
        task: WorkspaceTask,
        trigger_report: AgentReport,
        lessons: list[dict[str, Any]],
        *,
        restart_id: str | None = None,
    ) -> None:
        if not hasattr(self, "_blind_review_tickets"):
            self._blind_review_tickets: dict[str, ReviewContinuation] = {}
        if not hasattr(self, "_subagent_review_tasks"):
            self._subagent_review_tasks: dict[str, asyncio.Task[None]] = {}
        tasks = self._subagent_review_tasks
        tickets = self._blind_review_tickets
        tickets[task.id] = ReviewContinuation(
            task_id=task.id,
            trigger_id=trigger_report.id,
            cycle=task.review_cycle,
            attempt=task.review_attempts,
            epoch=task.execution_epoch,
        )
        review = asyncio.create_task(
            self._execute_subagent_task_review(
                workspace,
                task,
                trigger_report,
                lessons,
                restart_id=restart_id,
            )
        )
        tasks[task.id] = review

        def finished(done: asyncio.Task[None]) -> None:
            if tasks.get(task.id) is done:
                tasks.pop(task.id)
                tickets.pop(task.id, None)
                drain_post_review_followups_for_task(task.id)

        review.add_done_callback(finished)

    def interrupted_blind_reviews(self: Any) -> list[ReviewContinuation]:
        return [
            ticket
            for tid, ticket in getattr(self, "_blind_review_tickets", {}).items()
            if tid in self.tasks and self._subagent_review_is_active(self.tasks[tid])
        ]

    def park_blind_reviews(self: Any, tickets: list[ReviewContinuation]) -> None:
        for ticket in tickets:
            self._subagent_review_tasks[ticket.task_id].cancel(_PLANNED_RESTART)

    def resume_blind_review(self: Any, ticket: ReviewContinuation, restart_id: str) -> None:
        task = self.tasks.get(ticket.task_id)
        trigger = self.reports.get(ticket.trigger_id)
        if (
            task is None
            or trigger is None
            or trigger.task_id != task.id
            or trigger.workspace_id != task.workspace_id
            or task.workspace_id not in self.workspaces
            or task.execution_epoch != ticket.epoch
            or task.review_cycle != ticket.cycle
            or task.review_attempts != ticket.attempt
            or task.review_session_id
            or task.status != WorkspaceTaskStatus.REVIEW
            or task.review_completed_at
            or task.execution_released
            or not self._workspace_owns_task(task)
            or task.human_acceptance_requested_at
            or self._subagent_review_is_active(task)
        ):
            return
        workspace = self.workspaces[task.workspace_id]
        lessons = self._lesson_context_payload(
            workspace, f"{task.title}\n{task.prompt}\n{trigger.message}"
        )
        self._schedule_blind_review(workspace, task, trigger, lessons, restart_id=restart_id)

    async def _execute_subagent_task_review(
        self: Any,
        workspace: Workspace,
        task: WorkspaceTask,
        trigger_report: AgentReport,
        lessons: list[dict[str, Any]],
        *,
        restart_id: str | None = None,
    ) -> None:
        worker = self.sessions.get(task.session_id) if task.session_id else None
        cwd = (
            task.worktree_path
            or (worker.workspace_path if worker else None)
            or task.cwd
            or workspace.path
        )
        marker = "subagent-reviewer:error"
        state = AgentReportState.REVIEW_NEEDS_INPUT
        message = "Blind review failed to run; human intervention is required."
        validation = risks = None
        requires_human_decision = False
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
            verifier_section = ""
            from claude_hub.services import task_verifier

            verifier_plan = task_verifier.resolve_profile(workspace.path, cwd)
            if verifier_plan is not None:
                verifier_results = await task_verifier.verify_plan(
                    verifier_plan,
                    cwd,
                    local=(workspace.target == ExecutionTarget.LOCAL),
                )
                verifier_section = task_verifier.format_verifier_prompt(verifier_results)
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
                f"{verifier_section}"
                f"Previous blocking review: {previous[:8000]}\nWorker response: {trigger_report.message if previous else ''}\n"
                f'{BLIND_REVIEW_RULES}\nEnd with <task-review>{{"verdict":"review_passed|review_failed|review_needs_input","summary":"...","validation":"...","risks":"...","findings":[{{"severity":"P0|P1|P2","file":"path:line","summary":"...","fix":"..."}}]}}</task-review>'
            )
            linked_subagent = None
            linked_subagent_tab = None
            if worker is None and task.subagent_id:
                sub_service = self._get_live_subagent_service()
                if sub_service is not None:
                    linked_subagent = getattr(sub_service, "_subagents", {}).get(task.subagent_id)
                    if linked_subagent is not None and linked_subagent.tab_id:
                        get_tab_fn = getattr(getattr(sub_service, "runtime", None), "get_tab", None)
                        if callable(get_tab_fn):
                            linked_subagent_tab = get_tab_fn(linked_subagent.tab_id)

            worker_agent_type = (
                worker.agent_type
                if worker
                else (
                    linked_subagent.agent_type if linked_subagent is not None else task.agent_type
                )
            )
            worker_env = dict(worker.env or {}) if worker else {}
            if worker is None and linked_subagent_tab is not None:
                tab_env = getattr(linked_subagent_tab, "env", None)
                if isinstance(tab_env, dict):
                    worker_env.update(tab_env)
            effective_worker_model = (
                linked_subagent.model
                if linked_subagent is not None and linked_subagent.model
                else task.model
            )
            if worker is None and effective_worker_model:
                from claude_hub.services.agent_stream.providers.spec import get_spec

                spec_key = get_spec(worker_agent_type).model_env_key or ""
                if spec_key and not worker_env.get(spec_key):
                    worker_env[spec_key] = effective_worker_model
            worker_tab_id = (
                worker.tab_id
                if worker
                else (linked_subagent.tab_id if linked_subagent is not None else None)
            )
            if worker_tab_id:
                from claude_hub.services.agent_stream.providers.spec import get_spec

                spec_key = get_spec(worker_agent_type).model_env_key or ""
                if spec_key and (
                    not worker_env.get(spec_key)
                    or worker_env.get(spec_key, "").strip().lower()
                    in {"auto", "default", "recommended"}
                ):
                    active_model = resolve_active_maso_tab_model(worker_tab_id)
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
                p.provider == "cursor" and (p.effort or getattr(p, "fast", False))
                for p in (settings.preferred_candidates or ())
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
                            fast=True if candidate.fast else None,
                            env=dict(candidate.env or {}),
                            env_preset=candidate.env_preset,
                            parent_tab_id=None,
                            caller_tab_id=None,
                            caller_subagent_id=None,
                            cwd=cwd,
                            prompt=prompt,
                            keep=False,
                            solo_mode=True,
                            notify_parent="never",
                            call_id=f"task-review:{task.id}:{task.review_cycle}:{task.review_attempts}:{index}"
                            + (f":{restart_id}" if restart_id else ""),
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
                    requires_human_decision = bool(
                        data.get("requires_human_decision") or data.get("requires_human_judgment")
                    )
                    marker = f"subagent-reviewer:{record.id}"
                    break
                except asyncio.CancelledError as exc:
                    if record_id:
                        reason = (
                            _PLANNED_RESTART
                            if exc.args == (_PLANNED_RESTART,)
                            else "task review cancelled"
                        )
                        try:
                            await asyncio.shield(service.close(record_id, reason=reason))
                        except Exception:
                            logger.exception("Could not retire interrupted review %s", record_id)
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
                        requires_human_decision=requires_human_decision,
                        requires_human_judgment=requires_human_decision,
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
                    ws_snapshot = self._snapshot_report_intake_workspace(workspace.id)
                    readback_supported = callable(
                        getattr(self, "_read_task_edit_state", None)
                    ) and callable(getattr(self, "_workspace_state_payload", None))
                    before_bytes = None
                    before_read_failed = False
                    if readback_supported:
                        try:
                            before_bytes = self._read_task_edit_state(workspace.id)
                        except Exception:
                            before_read_failed = True
                    self.reports[report.id] = report
                    self.tasks[live.id] = apply_task_update(live, update, cause="review_verdict")
                    wake_targets: set[tuple[str, str]] = set()
                    bridge_wake = self._bridge_report_to_agent_event(report, reviewer)
                    if bridge_wake is not None:
                        wake_targets.add(bridge_wake)
                    expected_bytes = (
                        json.dumps(self._workspace_state_payload(workspace.id), indent=2).encode(
                            "utf-8"
                        )
                        if readback_supported
                        else None
                    )
                    try:
                        self._save_workspace_state(workspace.id)
                    except Exception as save_exc:
                        if readback_supported and expected_bytes is not None:
                            try:
                                actual_bytes = self._read_task_edit_state(workspace.id)
                            except BaseException:
                                actual_bytes = None
                            if actual_bytes == expected_bytes:
                                logger.warning(
                                    "Blind review verdict committed despite post-commit save error "
                                    "task_id=%s error=%s",
                                    live.id,
                                    save_exc,
                                )
                            else:
                                if not before_read_failed and actual_bytes == before_bytes:
                                    self._restore_report_intake_workspace(workspace.id, ws_snapshot)
                                raise
                        else:
                            self._restore_report_intake_workspace(workspace.id, ws_snapshot)
                            raise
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
