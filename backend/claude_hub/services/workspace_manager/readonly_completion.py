"""Read-only / no-code-change auto-completion and bulk historical review cleanup."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, NamedTuple, Sequence

from claude_hub.models import (
    AgentReport,
    AgentReportState,
    AutonomousRunPhase,
    ExecutionTarget,
    GoalPacketStatus,
    ManagedSessionStatus,
    SessionKind,
    Workspace,
    WorkspaceSessionRole,
    WorkspaceTask,
    WorkspaceTaskMode,
    WorkspaceTaskRecipe,
    WorkspaceTaskStatus,
)
from claude_hub.models.schemas import TaskProgressState
from claude_hub.services.task_transitions import apply_task_update
from claude_hub.services.ttyd_manager import ttyd_manager

logger = logging.getLogger(__name__)

_READONLY_INTENT_RE = re.compile(
    r"(?:\bread[- ]?only\b|\btriage\b|\bdiagnos|\bresearch\b|\baudit\b|\binvestigat|"
    r"只读|调研|排查|分析|解读|精读|审计|考据|复盘|拆解|查找|深度审查|撰写.*文档|总结文档|飞书文档)",
    re.IGNORECASE,
)
_CODE_MUTATION_INTENT_RE = re.compile(
    r"(?:\bfix\b|\bimplement\b|\brefactor\b|\bmerge\b|\brebase\b|修复|实现|重构|合入|修改.*代码|开发)",
    re.IGNORECASE,
)
_NON_CODE_EXTENSIONS = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".html",
        ".htm",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".svg",
        ".pdf",
        ".csv",
    }
)
_BASE_BRANCH_REFS = ("main", "master", "origin/main", "origin/master")


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _changed_files_contain_code(changed_files: Sequence[str]) -> bool:
    for raw in changed_files:
        text = str(raw or "").strip()
        if not text:
            continue
        suffix = Path(text).suffix.lower()
        if suffix not in _NON_CODE_EXTENSIONS:
            return True
    return False


def has_readonly_task_intent(task: WorkspaceTask) -> bool:
    """True when task recipe, mode, or title/goal explicitly denotes a read-only/research/doc task."""
    if task.recipe in {
        WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        WorkspaceTaskRecipe.EVAL_AND_REPORT,
    }:
        return True
    if task.task_mode == WorkspaceTaskMode.SUBAGENT:
        return True
    title_and_goal = f"{task.title or ''}\n{task.goal or ''}\n{task.agent_tag or ''}"
    if _READONLY_INTENT_RE.search(title_and_goal):
        if _CODE_MUTATION_INTENT_RE.search(title_and_goal) and task.worktree_branch:
            return False
        return True
    return False


async def _git_cmd(cwd: str, *args: str) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            cwd,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return 127, ""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, ""
    return proc.returncode or 0, out.decode(errors="replace").strip()


async def git_checkout_has_no_code_changes(
    cwd: str | None,
    *,
    include_untracked: bool = True,
) -> tuple[bool, bool]:
    """Return ``(is_git_repo, has_no_code_diff_or_unmerged_branch)`` for ``cwd``.

    On dedicated task worktrees (``include_untracked=True``), untracked files are
    expanded with ``-uall`` so doc-only directories are not misclassified as code.
    On shared primary checkouts (``include_untracked=False``), pre-existing
    untracked entries are ignored via ``-uno`` so workspace scratch folders do not
    falsely block read-only task auto-completion.
    """
    if not cwd or not Path(cwd).is_dir():
        return False, True
    rc_top, _ = await _git_cmd(cwd, "rev-parse", "--is-inside-work-tree")
    if rc_top != 0:
        return False, True

    status_flag = "-uall" if include_untracked else "-uno"
    rc_st, status_out = await _git_cmd(cwd, "status", "--porcelain", status_flag)
    if rc_st != 0:
        return True, False
    dirty_paths = [
        line[3:].strip().split(" -> ")[-1] for line in status_out.splitlines() if len(line) > 3
    ]
    if _changed_files_contain_code(dirty_paths):
        return True, False

    rc_diff, diff_stat = await _git_cmd(cwd, "diff", "HEAD", "--name-only")
    if rc_diff != 0 or _changed_files_contain_code(diff_stat.splitlines()):
        return True, False

    rc_br, branch = await _git_cmd(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    if rc_br == 0 and branch and branch not in {"main", "master", "develop", "HEAD"}:
        for base_ref in _BASE_BRANCH_REFS:
            rc_ahead, ahead_out = await _git_cmd(cwd, "rev-list", "--count", f"{base_ref}..HEAD")
            if rc_ahead == 0 and ahead_out.isdigit():
                if int(ahead_out) > 0:
                    rc_files, committed_files = await _git_cmd(
                        cwd, "diff", "--name-only", f"{base_ref}..HEAD"
                    )
                    if rc_files != 0 or _changed_files_contain_code(committed_files.splitlines()):
                        return True, False
                break
    return True, True


_GIT_CONCURRENCY_LIMIT = 8

# The value each Workspace pointer holds once ``_clear_retired_session_pointers`` cleared it. A
# failed batch commit restores a pointer only while it still holds that value, so a concurrent
# change of the same field is never overwritten with the batch's stale pre-image.
_RETIRED_POINTER_SENTINEL: dict[str, Any] = {
    "dispatcher_session_id": None,
    "resident_agent_session_id": None,
    "resident_agent_last_run_at": None,
    "resident_agent_enabled": False,
}


async def git_branch_is_merged(repo_path: str | None, branch: str | None) -> bool:
    """True when ``branch`` has no unmerged commits relative to ``main``/``master``."""
    if not repo_path or not branch or not Path(repo_path).is_dir():
        return False
    if branch in {"main", "master", "develop", "HEAD"}:
        return False
    rc_ref, _ = await _git_cmd(repo_path, "rev-parse", "--verify", branch)
    if rc_ref != 0:
        return False
    for base_ref in _BASE_BRANCH_REFS:
        rc_base, _ = await _git_cmd(repo_path, "rev-parse", "--verify", base_ref)
        if rc_base != 0:
            continue
        rc_anc, _ = await _git_cmd(repo_path, "merge-base", "--is-ancestor", branch, base_ref)
        if rc_anc == 0:
            return True
    return False


def _resolve_existing_repo_path(*candidates: str | None) -> str | None:
    """Pick the first existing directory path, falling back to the first non-empty string."""
    fallback: str | None = None
    for raw in candidates:
        if not raw:
            continue
        if fallback is None:
            fallback = raw
        if Path(raw).is_dir():
            return raw
    return fallback


async def _resolve_default_branch_ref(
    git_dir: str,
    default_branch: str | None = None,
) -> str | None:
    """Resolve the local default branch ref first, falling back to origin/<branch>."""
    local_candidates: list[str] = []
    cleaned_default = (default_branch or "").strip()
    for candidate in (cleaned_default, "main", "master"):
        if candidate and candidate not in local_candidates:
            local_candidates.append(candidate)
    for branch in local_candidates:
        ref = f"refs/heads/{branch}"
        rc, _ = await _git_cmd(git_dir, "rev-parse", "--verify", "--quiet", ref)
        if rc == 0:
            return ref
    for branch in local_candidates:
        ref = f"refs/remotes/origin/{branch}"
        rc, _ = await _git_cmd(git_dir, "rev-parse", "--verify", "--quiet", ref)
        if rc == 0:
            return ref
    return None


async def worktree_has_unmerged_commits(
    workspace: Workspace,
    task: WorkspaceTask,
) -> tuple[bool, str]:
    """Return ``(has_unmerged_or_dirty, reason)`` for a task with a provisioned git worktree.

    When ``task.worktree_path`` is set, fails closed if the worktree has uncommitted
    changes, local commits ahead of the workspace's local default branch, or cannot
    be verified via git. Tasks without ``task.worktree_path`` return ``(False, "")``.
    """
    if not task.worktree_path:
        return False, ""
    if workspace.target == ExecutionTarget.REMOTE:
        return True, "remote_worktree_unverified"

    wt_path = task.worktree_path
    if Path(wt_path).is_dir():
        rc_top, _ = await _git_cmd(wt_path, "rev-parse", "--is-inside-work-tree")
        if rc_top != 0:
            return True, "worktree_git_check_failed"
        rc_st, status_out = await _git_cmd(wt_path, "status", "--porcelain", "-uall")
        if rc_st != 0:
            return True, "worktree_git_check_failed"
        if status_out.strip():
            return True, "uncommitted_worktree_changes"
        base_ref = await _resolve_default_branch_ref(wt_path, workspace.default_branch)
        if base_ref is None:
            return True, "worktree_base_branch_unknown"
        rc_ahead, ahead_out = await _git_cmd(wt_path, "rev-list", "--count", f"{base_ref}..HEAD")
        if rc_ahead != 0 or not ahead_out.isdigit():
            return True, "worktree_git_check_failed"
        if int(ahead_out) > 0:
            return True, "unmerged_worktree_commits"
        return False, ""

    # Worktree directory was already removed; check whether its branch still has unmerged commits.
    if task.worktree_branch and workspace.path and Path(workspace.path).is_dir():
        branch_ref = f"refs/heads/{task.worktree_branch}"
        rc_ref, _ = await _git_cmd(workspace.path, "rev-parse", "--verify", "--quiet", branch_ref)
        if rc_ref != 0:
            return False, ""
        base_ref = await _resolve_default_branch_ref(workspace.path, workspace.default_branch)
        if base_ref is None:
            return True, "worktree_base_branch_unknown"
        rc_ahead, ahead_out = await _git_cmd(
            workspace.path, "rev-list", "--count", f"{base_ref}..{branch_ref}"
        )
        if rc_ahead != 0 or not ahead_out.isdigit():
            return True, "worktree_git_check_failed"
        if int(ahead_out) > 0:
            return True, "unmerged_worktree_commits"
    return False, ""


def _has_open_question_or_approval_card(manager: Any, task: WorkspaceTask) -> bool:
    """Return True when the task's worker, reviewer, or subagent has an open question/approval card."""
    session_ids: set[str] = set()
    tab_ids: set[str] = set()
    sessions_map = getattr(manager, "sessions", None)
    if isinstance(sessions_map, dict):
        for sid in (task.session_id, task.review_session_id):
            if not sid:
                continue
            sess = sessions_map.get(sid)
            if sess is None:
                continue
            session_ids.add(sess.id)
            if sess.tab_id:
                tab_ids.add(sess.tab_id)
            if (
                sess.status == ManagedSessionStatus.NEEDS_INPUT
                and (sess.current_task_id or sess.task_id) == task.id
            ):
                return True
            if sess.session_kind == SessionKind.CHAT:
                try:
                    from claude_hub.services import managed_chat

                    if managed_chat.has_pending_question(sess):
                        return True
                except Exception:
                    pass

    if task.subagent_id:
        try:
            from claude_hub.services import subagents as subagents_mod

            sub_service = getattr(subagents_mod, "_service", None)
            rec = (
                getattr(sub_service, "_subagents", {}).get(task.subagent_id)
                if sub_service is not None
                else None
            )
            if rec is not None and rec.tab_id:
                tab_ids.add(rec.tab_id)
                tab_sid = f"terminal-tab-{rec.tab_id}"
                session_ids.add(tab_sid)
                from claude_hub.api import agent_stream as stream_mod

                tab_tm = getattr(stream_mod, "_tab_tailer_manager", None)
                if tab_tm is not None:
                    tailer = tab_tm.get_tailer(tab_sid)
                    if tailer is not None and tailer.has_pending_question():
                        return True
        except Exception:
            pass

    if session_ids or tab_ids:
        try:
            from claude_hub.api.routes.agent_stream import messages as messages_mod

            inbox = getattr(messages_mod, "_inbox", None)
            if inbox is not None:
                for q in inbox.questions.values():
                    if q.state in {"open", "claimed", "uncertain"} and (
                        q.session_id in session_ids or q.tab_id in tab_ids
                    ):
                        return True
        except Exception:
            pass
    return False


def _latest_cycle_review_report(
    task: WorkspaceTask,
    reports: Sequence[AgentReport],
) -> AgentReport | None:
    """Return the most recent reviewer verdict report for ``task.review_cycle``."""
    verdict_states = {
        AgentReportState.REVIEW_PASSED,
        AgentReportState.REVIEW_FAILED,
        AgentReportState.REVIEW_NEEDS_INPUT,
    }
    cycle_verdicts = [
        rep
        for rep in reports
        if rep.state in verdict_states and rep.review_cycle == task.review_cycle
    ]
    if not cycle_verdicts and (
        task.review_completed_at is not None or task.reviewed_cycle >= task.review_cycle
    ):
        cycle_verdicts = [
            rep for rep in reports if rep.state in verdict_states and rep.review_cycle == 0
        ]
    if not cycle_verdicts:
        return None
    cycle_verdicts.sort(key=lambda r: r.created_at, reverse=True)
    return cycle_verdicts[0]


class _AutoAcceptEvalSnapshot(NamedTuple):
    execution_epoch: int
    review_cycle: int
    reviewed_cycle: int
    dispatch_attempt: int
    updated_at: datetime
    auto_accept_on_pass: bool | None
    worktree_path: str | None
    worktree_branch: str | None
    human_acceptance_requested_at: datetime | None
    review_completed_at: datetime | None
    review_skipped_at: datetime | None
    progress_revision: int
    report_ids: frozenset[str]


def _task_reports_for(manager: Any, task: WorkspaceTask) -> list[AgentReport]:
    reports_map = getattr(manager, "reports", None)
    if not isinstance(reports_map, dict):
        return []
    return [
        rep
        for rep in reports_map.values()
        if rep.task_id == task.id and rep.workspace_id == task.workspace_id
    ]


def _capture_auto_accept_snapshot(
    task: WorkspaceTask,
    reports: Sequence[AgentReport],
) -> _AutoAcceptEvalSnapshot:
    return _AutoAcceptEvalSnapshot(
        execution_epoch=task.execution_epoch,
        review_cycle=task.review_cycle,
        reviewed_cycle=task.reviewed_cycle,
        dispatch_attempt=task.dispatch_attempt,
        updated_at=task.updated_at,
        auto_accept_on_pass=task.auto_accept_on_pass,
        worktree_path=task.worktree_path,
        worktree_branch=task.worktree_branch,
        human_acceptance_requested_at=task.human_acceptance_requested_at,
        review_completed_at=task.review_completed_at,
        review_skipped_at=task.review_skipped_at,
        progress_revision=task.progress_revision,
        report_ids=frozenset(rep.id for rep in reports),
    )


def _evaluate_auto_accept_in_memory(
    task: WorkspaceTask,
    reports: Sequence[AgentReport],
    review_report: AgentReport | None,
    *,
    manager: Any = None,
) -> tuple[bool | None, str]:
    """Synchronously evaluate all non-git gates for blind-review auto-acceptance.

    Returns ``(True, reason)`` when immediately eligible without a git check,
    ``(False, reason)`` when held for human review, or ``(None, "needs_worktree_check")``
    when the task has a ``worktree_path`` that requires an async git check.
    """
    if task.status != WorkspaceTaskStatus.REVIEW:
        return False, f"status_{task.status.value}"
    if task.manual_aborted_at is not None:
        return False, "task_aborted"
    if task.goal_packet is not None and task.goal_packet.status == GoalPacketStatus.PENDING_REVIEW:
        return False, "goal_packet_pending_review"
    if task.review_requested_at is not None and task.review_completed_at is None:
        return False, "review_in_flight"
    if task.auto_accept_on_pass is False:
        return False, "require_acceptance_flag"

    if (
        task.task_mode == WorkspaceTaskMode.AUTONOMOUS
        and task.autonomous_run is not None
        and task.autonomous_run.phase != AutonomousRunPhase.PASSED
    ):
        return False, f"autonomous_{task.autonomous_run.phase.value}"

    is_triage_completed = (
        task.recipe == WorkspaceTaskRecipe.TRIAGE_DIAGNOSE
        and review_report is None
        and task.human_acceptance_requested_at is not None
        and task.review_requested_at is None
    )
    if not is_triage_completed:
        if review_report is None:
            if task.review_skipped_at is not None:
                return False, "review_skipped_no_blind_review"
            return False, "missing_review_verdict"
        if review_report.state != AgentReportState.REVIEW_PASSED:
            return False, f"verdict_{review_report.state.value}"
        if task.human_acceptance_requested_at is None:
            return False, "not_awaiting_acceptance"

    if review_report is not None and (
        review_report.requires_human_decision
        or review_report.requires_human_judgment
        or (
            review_report.evaluation_report is not None
            and review_report.evaluation_report.requires_human_judgment
        )
    ):
        return False, "reviewer_requires_human_decision"

    same_cycle_reports = [rep for rep in reports if rep.review_cycle == task.review_cycle]
    cycle_reports = same_cycle_reports if same_cycle_reports else list(reports)
    worker_reports = sorted(
        (
            rep
            for rep in cycle_reports
            if not rep.state.value.startswith("review_") and rep.risk_level != "system_audit"
        ),
        key=lambda r: r.created_at,
    )
    if worker_reports:
        latest_worker = worker_reports[-1]
        if latest_worker.state in {
            AgentReportState.NEEDS_INPUT,
            AgentReportState.BLOCKED,
            AgentReportState.FAILED,
        }:
            return False, f"worker_{latest_worker.state.value}"
        if latest_worker.requires_human_decision or latest_worker.requires_human_judgment:
            return False, "worker_requires_human_decision"
    worker_completion_reports = [
        rep
        for rep in worker_reports
        if rep.state in {AgentReportState.COMPLETED, AgentReportState.READY_FOR_REVIEW}
    ]
    if any(
        rep.requires_human_decision or rep.requires_human_judgment
        for rep in worker_completion_reports
    ):
        return False, "worker_requires_human_decision"

    if (
        task.latest_progress is not None
        and task.latest_progress.execution_epoch == task.execution_epoch
        and task.latest_progress.state
        in {
            TaskProgressState.NEEDS_INPUT,
            TaskProgressState.BLOCKED,
            TaskProgressState.FAILED,
        }
    ):
        return False, f"progress_{task.latest_progress.state.value}"

    if (
        task.liveness is not None
        and task.liveness.escalated_at is not None
        and task.liveness.generation == f"{task.execution_epoch}:{task.review_cycle}"
    ):
        return False, "liveness_attention"

    if manager is not None and _has_open_question_or_approval_card(manager, task):
        return False, "open_question_or_approval_card"

    if task.auto_accept_on_pass is True:
        return True, "explicit_auto_accept"

    if task.recipe == WorkspaceTaskRecipe.TRIAGE_DIAGNOSE:
        return True, "triage_diagnose_auto_accept"

    if task.worktree_path:
        return None, "needs_worktree_check"

    return True, "no_worktree_review_passed"


def _build_auto_accept_commit_precondition(
    manager: Any,
    snapshots_by_id: dict[str, _AutoAcceptEvalSnapshot],
    *,
    explicit_review_reports: dict[str, AgentReport] | None = None,
) -> Callable[[WorkspaceTask], tuple[bool, str]]:
    """Build a synchronous commit-lock guard that re-checks policy, reports, and generation."""

    def _precondition(live: WorkspaceTask) -> tuple[bool, str]:
        if hasattr(manager, "_workspace_owns_task") and not manager._workspace_owns_task(live):
            return False, "initiator_controlled"
        live_reports = _task_reports_for(manager, live)
        live_review = _latest_cycle_review_report(live, live_reports)
        if live_review is None and explicit_review_reports is not None:
            candidate_review = explicit_review_reports.get(live.id)
            if (
                candidate_review is not None
                and candidate_review.task_id == live.id
                and candidate_review.review_cycle in {live.review_cycle, 0}
            ):
                live_review = candidate_review

        decision, reason = _evaluate_auto_accept_in_memory(
            live,
            live_reports,
            live_review,
            manager=manager,
        )
        if decision is False:
            return False, reason

        snap = snapshots_by_id.get(live.id)
        if snap is None:
            return False, "missing_eval_snapshot"

        live_snap = _capture_auto_accept_snapshot(live, live_reports)
        if live_snap != snap:
            return False, "task_changed_during_evaluation"
        return True, reason

    return _precondition


async def evaluate_auto_accept_reviewed_task(
    workspace: Workspace,
    task: WorkspaceTask,
    reports: Sequence[AgentReport],
    review_report: AgentReport | None,
    *,
    checkout_cwd: str | None = None,
    manager: Any = None,
) -> tuple[bool, str]:
    """Evaluate whether a reviewed task should auto-accept and close.

    Returns ``(eligible, reason)``. Shared by live blind-review completion,
    notification auto-accept, and ``claude-hub task sweep-acceptance`` so all
    paths enforce identical rules.
    """
    _ = checkout_cwd
    decision, reason = _evaluate_auto_accept_in_memory(
        task,
        reports,
        review_report,
        manager=manager,
    )
    if decision is not None:
        return decision, reason

    has_unmerged, wt_reason = await worktree_has_unmerged_commits(workspace, task)
    if has_unmerged:
        return False, wt_reason
    return True, "worktree_merged_or_clean"


async def should_auto_accept_reviewed_task(
    workspace: Workspace,
    task: WorkspaceTask,
    reports: Sequence[AgentReport],
    review_report: AgentReport | None,
    *,
    checkout_cwd: str | None = None,
    manager: Any = None,
) -> bool:
    """Return True when ``task`` passes the safe blind-review auto-acceptance predicate."""
    eligible, _ = await evaluate_auto_accept_reviewed_task(
        workspace,
        task,
        reports,
        review_report,
        checkout_cwd=checkout_cwd,
        manager=manager,
    )
    return eligible


async def should_auto_complete_readonly_task(
    workspace: Workspace,
    task: WorkspaceTask,
    reports: Sequence[AgentReport],
    review_report: AgentReport,
    *,
    checkout_cwd: str | None,
) -> bool:
    """Compatibility alias delegating to :func:`should_auto_accept_reviewed_task`."""
    return await should_auto_accept_reviewed_task(
        workspace,
        task,
        reports,
        review_report,
        checkout_cwd=checkout_cwd,
    )


async def _transition_review_tasks_batch_to_done(
    manager: Any,
    *,
    workspace_id: str,
    task_specs: Sequence[tuple[str, str]],
    cause: str,
    human_accepted: bool,
    expected_review_cycle: int | None = None,
    dispatch_after: bool = True,
    precondition: Callable[[WorkspaceTask], tuple[bool, str]] | None = None,
    transitioned_out: set[str] | None = None,
    skipped_out: dict[str, str] | None = None,
) -> int:
    """Transition one or more ``review`` tasks in ``workspace_id`` to ``done`` with coalesced I/O."""
    if not task_specs:
        return 0

    worker_incarnations: dict[str, tuple[str, str, datetime, str]] = {}
    reviewer_incarnations: dict[str, tuple[str, str, datetime, str]] = {}
    reviewer_tabs: list[str] = []
    transitioned_ids: list[str] = []

    async with manager.workspace_mutation_lock(workspace_id):
        workspace = manager.workspaces.get(workspace_id)
        if workspace is None:
            if skipped_out is not None:
                for task_id, _ in task_specs:
                    skipped_out[task_id] = "workspace_not_found"
            return 0
        snapshot = manager._snapshot_report_intake_workspace(workspace_id)
        now = manager._runtime_now()
        staged: list[tuple[WorkspaceTask, WorkspaceTask]] = []
        try:
            for task_id, closed_reason in task_specs:
                live = manager.tasks.get(task_id)
                if live is None:
                    if skipped_out is not None:
                        skipped_out[task_id] = "task_not_found"
                    continue
                if live.status != WorkspaceTaskStatus.REVIEW:
                    if skipped_out is not None:
                        skipped_out[task_id] = f"status_{live.status.value}"
                    continue
                if live.workspace_id != workspace_id:
                    if skipped_out is not None:
                        skipped_out[task_id] = "workspace_changed"
                    continue
                if expected_review_cycle is not None and (
                    live.review_cycle != expected_review_cycle
                    or live.reviewed_cycle < live.review_cycle
                ):
                    if skipped_out is not None:
                        skipped_out[task_id] = "review_cycle_changed"
                    continue
                if precondition is not None:
                    allowed, skip_reason = precondition(live)
                    if not allowed:
                        if skipped_out is not None:
                            skipped_out[task_id] = skip_reason
                        continue
                update: dict[str, Any] = {
                    "status": WorkspaceTaskStatus.DONE,
                    "closed_reason": closed_reason,
                    "completed_at": now,
                    "human_acceptance_requested_at": None,
                    "archive_closure": None,
                    "updated_at": now,
                }
                if human_accepted:
                    update["human_accepted_at"] = now
                current = apply_task_update(live, update, cause=cause)
                manager.tasks[task_id] = current
                staged.append((live, current))
                transitioned_ids.append(task_id)

            if not staged:
                return 0

            active_worker_session_ids = {
                other.session_id
                for other in manager.tasks.values()
                if other.session_id
                and other.status != WorkspaceTaskStatus.DONE
                and other.manual_aborted_at is None
            }

            for live, current in staged:
                if not manager._workspace_owns_task(current):
                    continue
                if current.session_id:
                    w_sess = manager.sessions.get(current.session_id)
                    if (
                        w_sess is not None
                        and w_sess.ephemeral
                        and w_sess.role
                        in {
                            WorkspaceSessionRole.ORCHESTRATOR,
                            WorkspaceSessionRole.WORKER,
                        }
                        and workspace.resident_agent_session_id != w_sess.id
                        and w_sess.id not in active_worker_session_ids
                    ):
                        worker_incarnations[w_sess.id] = (
                            w_sess.id,
                            w_sess.tab_id,
                            w_sess.created_at,
                            current.id,
                        )
                if current.review_session_id:
                    r_sess = manager.sessions.get(current.review_session_id)
                    cutoff_at = (
                        current.review_completed_at
                        or current.review_requested_at
                        or live.completed_at
                        or live.updated_at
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
                        reviewer_incarnations[r_sess.id] = (
                            r_sess.id,
                            r_sess.tab_id,
                            r_sess.created_at,
                            current.id,
                        )
                manager._release_task_session(current)
                tabs = await manager._cleanup_reviewer_for_terminal_task(
                    current, updated_at=now, delete_tabs=False
                )
                reviewer_tabs.extend(tabs)

            manager._save_workspace_state(workspace_id)
        except BaseException:
            # Covers the staging loop as well as the commit: a failure half-way through must not
            # leave earlier tasks ``done`` in memory while SQLite still records them as ``review``.
            manager._restore_report_intake_workspace(workspace_id, snapshot)
            raise

    if transitioned_out is not None:
        transitioned_out.update(transitioned_ids)

    has_owned_tasks = False
    try:
        for task_id in transitioned_ids:
            latest = manager.tasks.get(task_id)
            if latest is None or not manager._workspace_owns_task(latest):
                continue
            has_owned_tasks = True
            manager._write_task_record(latest)
            if latest.feedback_lesson_ids:
                try:
                    manager._feedback_store().record_lesson_success(
                        workspace_id,
                        list(latest.feedback_lesson_ids),
                        task_id=latest.id,
                        now=now,
                    )
                except Exception:
                    logger.debug(
                        "Best-effort lesson success recording skipped for task %s",
                        task_id,
                        exc_info=True,
                    )
    finally:
        for tab_id in reviewer_tabs:
            try:
                await ttyd_manager.delete_tab(tab_id)
            except Exception:
                logger.exception(
                    "Failed to delete temporary reviewer tab tab_id=%s",
                    tab_id,
                )

    if has_owned_tasks and (worker_incarnations or reviewer_incarnations):
        archived_chat_snapshots: list[tuple[str, Any, datetime | None]] = []
        cleared_workspace_pointers: dict[str, Any] = {}
        workspace_row_changed = False
        archived_row_before = manager.workspaces.get(workspace_id)

        def _record_archived_chat(previous: Any, archived: Any, cleared: dict[str, Any]) -> None:
            """Capture a Chat archive at the transition, not after the awaiting call returns.

            ``archive_session`` runs the change in a shielded task, so a caller cancelled while
            waiting for it still lets memory reach ``archived=True``. Recording inside the lock at
            that moment is what keeps ``tabs.json`` and ``state.json`` from splitting, and it also
            means a concurrent no-op archive (already archived before our lock) records nothing.
            """
            archived_chat_snapshots.append((archived.id, previous, archived.archived_at))
            for field, value in cleared.items():
                cleared_workspace_pointers.setdefault(field, value)

        async def _commit_batch_archived_chat_sessions() -> None:
            """Persist archived Chat sessions, rolling memory back when the write fails."""
            if not archived_chat_snapshots:
                return
            async with manager.workspace_mutation_lock(workspace_id):
                try:
                    if not workspace_row_changed and workspace_id in manager.workspaces:
                        manager._save_workspace_state(workspace_id)
                    else:
                        manager._save_state()
                except BaseException as save_error:
                    # Restore every session before the first quarantine write, so a partial save can
                    # only ever observe the pre-archive image, then re-commit index and state once.
                    restored_ids: list[str] = []
                    for sid, prev_sess, marker in archived_chat_snapshots:
                        current = manager.sessions.get(sid)
                        if current is not None and current.archived_at == marker:
                            manager.sessions[sid] = prev_sess
                            restored_ids.append(sid)
                    # Put back only the Workspace pointers this batch cleared, and only while they are
                    # still cleared: the workspace lock was released between the two phases, so a
                    # concurrent edit of an unrelated field must survive the rollback.
                    current_workspace = manager.workspaces.get(workspace_id)
                    if current_workspace is not None and cleared_workspace_pointers:
                        pointer_update: dict[str, Any] = {}
                        for field, previous in cleared_workspace_pointers.items():
                            sentinel = _RETIRED_POINTER_SENTINEL.get(field)
                            if (
                                getattr(current_workspace, field, None) == sentinel
                                and previous != sentinel
                            ):
                                pointer_update[field] = previous
                        if pointer_update:
                            manager.workspaces[workspace_id] = current_workspace.model_copy(
                                update=pointer_update
                            )
                    for sid in restored_ids:
                        manager._quarantine_failed_session_deletion(sid, persist=False)
                    try:
                        manager._save_state()
                    except Exception:
                        logger.exception(
                            "Failed to persist quarantined Chat sessions for workspace %s",
                            workspace_id,
                        )
                    logger.exception(
                        "Failed to persist batch-archived Chat sessions for workspace %s",
                        workspace_id,
                    )
                    if isinstance(save_error, asyncio.CancelledError):
                        raise

        try:
            with ttyd_manager.defer_state_save():
                for w_id, w_tab, w_created, owner_task_id in worker_incarnations.values():

                    def _worker_still_idle_for_retirement(
                        _wid: str = w_id,
                        _wtab: str = w_tab,
                        _wcreated: datetime = w_created,
                        _tid: str = owner_task_id,
                    ) -> bool:
                        ws = manager.workspaces.get(workspace_id)
                        return (
                            ws is not None
                            and (cur := manager.sessions.get(_wid)) is not None
                            and cur.tab_id == _wtab
                            and cur.created_at == _wcreated
                            and ws.resident_agent_session_id != _wid
                            and not any(
                                other.id != _tid
                                and other.session_id == _wid
                                and other.status != WorkspaceTaskStatus.DONE
                                and other.manual_aborted_at is None
                                for other in manager.tasks.values()
                            )
                            and cur.task_id in {None, _tid}
                            and cur.current_task_id in {None, _tid}
                        )

                    cur_worker = manager.sessions.get(w_id)
                    if cur_worker is not None and cur_worker.session_kind == SessionKind.CHAT:
                        try:
                            await manager.archive_session(
                                workspace_id,
                                w_id,
                                before_archive=_worker_still_idle_for_retirement,
                                persist_state=False,
                                on_archived=_record_archived_chat,
                            )
                        except Exception:
                            logger.exception(
                                "Best-effort archive of completed task Chat session %s failed",
                                w_id,
                            )
                        if manager.workspaces.get(workspace_id) != archived_row_before:
                            workspace_row_changed = True
                    else:
                        await manager._best_effort_delete_session(
                            w_id,
                            before_delete=_worker_still_idle_for_retirement,
                        )
                    await asyncio.sleep(0)

                for r_id, r_tab, r_created, owner_task_id in reviewer_incarnations.values():
                    if r_id not in manager.sessions:
                        # Already removed (with its tab queued for deletion) by
                        # ``_cleanup_reviewer_for_terminal_task`` while staging the batch.
                        continue
                    await manager._best_effort_delete_session(
                        r_id,
                        before_delete=lambda _rid=r_id, _rtab=r_tab, _rcreated=r_created, _tid=owner_task_id: (
                            (cur := manager.sessions.get(_rid)) is not None
                            and cur.tab_id == _rtab
                            and cur.created_at == _rcreated
                            and cur.task_id in {None, _tid}
                            and cur.current_task_id in {None, _tid}
                        ),
                    )
                    await asyncio.sleep(0)
        finally:
            # Also runs when the batch is cancelled: the tab-state scope above already wrote
            # ``archived`` to ``tabs.json``, so the workspace/index commit must never be skipped.
            # The commit is shielded the same way session retirement shields its cleanup, so a
            # cancellation arriving while the workspace lock is held still finishes the write.
            commit_task = asyncio.create_task(
                _commit_batch_archived_chat_sessions(),
                name=f"workspace-batch-archive-commit-{workspace_id}",
            )
            await manager._await_lifecycle_cleanup(commit_task)

    for task_id in transitioned_ids:
        latest = manager.tasks.get(task_id)
        if latest is not None:
            manager._notify_dot_task_committed(latest)

    if has_owned_tasks and dispatch_after:
        await manager.dispatch_workspace(workspace_id)

    return len(transitioned_ids)


async def _transition_review_task_to_done(
    manager: Any,
    task_id: str,
    *,
    workspace_id: str,
    closed_reason: str,
    cause: str,
    human_accepted: bool,
    expected_review_cycle: int | None = None,
    dispatch_after: bool = True,
    precondition: Callable[[WorkspaceTask], tuple[bool, str]] | None = None,
) -> bool:
    """Transition a ``review`` task to ``done`` matching ``_task_updates.py`` slot/record cleanup."""
    closed = await _transition_review_tasks_batch_to_done(
        manager,
        workspace_id=workspace_id,
        task_specs=[(task_id, closed_reason)],
        cause=cause,
        human_accepted=human_accepted,
        expected_review_cycle=expected_review_cycle,
        dispatch_after=dispatch_after,
        precondition=precondition,
    )
    return closed > 0


async def auto_accept_reviewed_task_if_eligible(
    manager: Any,
    task_id: str,
    review_report: AgentReport,
) -> bool:
    """Auto-accept and close an eligible review-passed task, freeing its ephemeral session."""
    task = manager.tasks.get(task_id)
    if task is None or not manager._workspace_owns_task(task):
        return False
    workspace = manager.workspaces.get(task.workspace_id)
    if workspace is None:
        return False
    worker = manager.sessions.get(task.session_id) if task.session_id else None
    checkout_cwd = (
        task.worktree_path
        or task.cwd
        or (worker.workspace_path if worker and worker.workspace_path else None)
        or workspace.path
    )
    reports = _task_reports_for(manager, task)
    eval_snapshot = _capture_auto_accept_snapshot(task, reports)
    if not await should_auto_accept_reviewed_task(
        workspace,
        task,
        reports,
        review_report,
        checkout_cwd=checkout_cwd,
        manager=manager,
    ):
        return False

    precondition = _build_auto_accept_commit_precondition(
        manager,
        {task.id: eval_snapshot},
        explicit_review_reports={task.id: review_report},
    )
    return await _transition_review_task_to_done(
        manager,
        task_id,
        workspace_id=workspace.id,
        closed_reason="auto_accepted_on_review_pass",
        cause="auto_accept_review_pass",
        human_accepted=False,
        expected_review_cycle=task.review_cycle,
        dispatch_after=True,
        precondition=precondition,
    )


async def auto_complete_readonly_task_if_eligible(
    manager: Any,
    task_id: str,
    review_report: AgentReport,
) -> bool:
    """Entry point invoked on REVIEW_PASSED; delegates to :func:`auto_accept_reviewed_task_if_eligible`."""
    return await auto_accept_reviewed_task_if_eligible(manager, task_id, review_report)


async def sweep_acceptance_tasks(
    manager: Any,
    *,
    workspace_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Evaluate existing ``status == review`` tasks with the canonical auto-accept predicate."""
    review_tasks: list[WorkspaceTask] = []
    for task in list(manager.tasks.values()):
        if task.status != WorkspaceTaskStatus.REVIEW:
            continue
        if workspace_id and task.workspace_id != workspace_id:
            continue
        if task.system_internal and task.internal_kind == "feedback_reaper":
            continue
        review_tasks.append(task)

    review_tasks.sort(key=lambda t: (t.workspace_id, t.created_at, t.id))

    sem = asyncio.Semaphore(_GIT_CONCURRENCY_LIMIT)

    async def _evaluate_one(
        task: WorkspaceTask,
    ) -> tuple[WorkspaceTask, _AutoAcceptEvalSnapshot | None, bool, str]:
        async with sem:
            current = manager.tasks.get(task.id)
            if current is None:
                return task, None, False, "task_not_found"
            ws = manager.workspaces.get(current.workspace_id)
            if ws is None:
                return current, None, False, "workspace_not_found"
            if not manager._workspace_owns_task(current):
                return current, None, False, "initiator_controlled"
            reps = _task_reports_for(manager, current)
            eval_snap = _capture_auto_accept_snapshot(current, reps)
            review_report = _latest_cycle_review_report(current, reps)
            eligible, reason = await evaluate_auto_accept_reviewed_task(
                ws,
                current,
                reps,
                review_report,
                manager=manager,
            )
            return current, eval_snap, eligible, reason

    evaluations = (
        await asyncio.gather(*(_evaluate_one(task) for task in review_tasks))
        if review_tasks
        else []
    )
    items: list[dict[str, Any]] = []
    eligible_by_ws: dict[str, list[tuple[str, str]]] = {}
    snapshots_by_ws: dict[str, dict[str, _AutoAcceptEvalSnapshot]] = {}
    for task, eval_snap, eligible, reason in evaluations:
        disposition = "auto_accept" if eligible else "keep_for_human"
        items.append(
            {
                "id": task.id,
                "workspace_id": task.workspace_id,
                "title": task.title,
                "disposition": disposition,
                "reason": reason,
            }
        )
        if eligible and eval_snap is not None:
            eligible_by_ws.setdefault(task.workspace_id, []).append(
                (task.id, "auto_accepted_on_review_pass")
            )
            snapshots_by_ws.setdefault(task.workspace_id, {})[task.id] = eval_snap

    auto_accept_count = sum(1 for item in items if item["disposition"] == "auto_accept")
    keep_for_human_count = len(items) - auto_accept_count
    if dry_run or not eligible_by_ws:
        return {
            "dry_run": dry_run,
            "evaluated_count": len(items),
            "auto_accept_count": auto_accept_count,
            "keep_for_human_count": keep_for_human_count,
            "accepted_count": 0,
            "items": items,
        }

    accepted_ids: set[str] = set()
    skipped_reasons: dict[str, str] = {}
    touched_workspaces: list[str] = []
    for ws_id, task_specs in eligible_by_ws.items():
        ws_precondition = _build_auto_accept_commit_precondition(
            manager,
            snapshots_by_ws.get(ws_id, {}),
        )
        closed_in_ws = await _transition_review_tasks_batch_to_done(
            manager,
            workspace_id=ws_id,
            task_specs=task_specs,
            cause="sweep_acceptance",
            human_accepted=False,
            dispatch_after=False,
            precondition=ws_precondition,
            transitioned_out=accepted_ids,
            skipped_out=skipped_reasons,
        )
        if closed_in_ws > 0:
            touched_workspaces.append(ws_id)

    for item in items:
        if item["disposition"] == "auto_accept" and item["id"] not in accepted_ids:
            item["disposition"] = "keep_for_human"
            item["reason"] = skipped_reasons.get(item["id"], "task_changed_during_evaluation")

    auto_accept_count = sum(1 for item in items if item["disposition"] == "auto_accept")
    keep_for_human_count = len(items) - auto_accept_count

    for ws_id in touched_workspaces:
        await manager.dispatch_workspace(ws_id)

    return {
        "dry_run": dry_run,
        "evaluated_count": len(items),
        "auto_accept_count": auto_accept_count,
        "keep_for_human_count": keep_for_human_count,
        "accepted_count": len(accepted_ids),
        "items": items,
    }


async def bulk_cleanup_review_tasks(
    manager: Any,
    *,
    workspace_id: str | None = None,
    older_than_hours: float = 72.0,
    include_readonly: bool = True,
    include_merged: bool = True,
    task_ids: Sequence[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Archive/close stale, merged, or read-only tasks stuck in ``review``."""
    now = _as_utc(manager._runtime_now()) or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max(0.0, float(older_than_hours)))
    explicit_ids = {str(tid).strip() for tid in (task_ids or []) if str(tid).strip()}

    review_tasks: list[WorkspaceTask] = []
    for task in list(manager.tasks.values()):
        if task.status != WorkspaceTaskStatus.REVIEW:
            continue
        if workspace_id and task.workspace_id != workspace_id:
            continue
        if task.system_internal and task.internal_kind == "feedback_reaper":
            continue
        review_tasks.append(task)

    reports_by_task: dict[tuple[str, str], list[AgentReport]] = {}
    if not explicit_ids and include_readonly and review_tasks:
        target_keys = {(t.workspace_id, t.id) for t in review_tasks}
        for rep in manager.reports.values():
            key = (rep.workspace_id, rep.task_id)
            if key in target_keys:
                reports_by_task.setdefault(key, []).append(rep)

    # First pass: evaluate in-memory criteria and collect deduplicated git merge checks.
    preliminary_reasons: dict[str, str] = {}
    pending_git_checks: dict[str, tuple[str | None, str]] = {}
    unique_git_pairs: set[tuple[str | None, str]] = set()

    for task in review_tasks:
        if explicit_ids:
            if task.id in explicit_ids:
                preliminary_reasons[task.id] = "selected"
            continue

        ws = manager.workspaces.get(task.workspace_id)
        reps = reports_by_task.get((task.workspace_id, task.id), ())
        worker_cf = [
            f
            for r in reps
            if r.state in {AgentReportState.COMPLETED, AgentReportState.READY_FOR_REVIEW}
            for f in r.changed_files
        ]
        if (
            include_readonly
            and (task.review_completed_at is not None or task.review_skipped_at is not None)
            and has_readonly_task_intent(task)
            and not _changed_files_contain_code(worker_cf)
            and not task.remote_pushed_ref
        ):
            preliminary_reasons[task.id] = "readonly_no_code_change"
            continue

        if (
            include_merged
            and ws is not None
            and ws.target == ExecutionTarget.LOCAL
            and task.worktree_branch
        ):
            repo_path = _resolve_existing_repo_path(task.worktree_path, task.cwd, ws.path)
            pair = (repo_path, task.worktree_branch)
            pending_git_checks[task.id] = pair
            unique_git_pairs.add(pair)

    merged_by_pair: dict[tuple[str | None, str], bool] = {}
    if unique_git_pairs:
        sem = asyncio.Semaphore(_GIT_CONCURRENCY_LIMIT)

        async def _check_pair(pair: tuple[str | None, str]) -> tuple[tuple[str | None, str], bool]:
            async with sem:
                return pair, await git_branch_is_merged(pair[0], pair[1])

        pair_results = await asyncio.gather(*(_check_pair(p) for p in unique_git_pairs))
        merged_by_pair = dict(pair_results)

    candidates: list[tuple[WorkspaceTask, str]] = []
    for task in review_tasks:
        reason = preliminary_reasons.get(task.id)
        if reason is None and not explicit_ids:
            git_pair = pending_git_checks.get(task.id)
            if git_pair is not None and merged_by_pair.get(git_pair, False):
                reason = "mr_merged"
            else:
                ref_ts = _as_utc(
                    task.review_completed_at
                    or task.human_acceptance_requested_at
                    or task.reviewed_at
                    or task.updated_at
                )
                if ref_ts is not None and ref_ts <= cutoff:
                    reason = f"stale_over_{int(older_than_hours)}h"
        if reason is not None:
            candidates.append((task, reason))

    items: list[dict[str, Any]] = [
        {
            "id": task.id,
            "workspace_id": task.workspace_id,
            "title": task.title,
            "reason": reason,
        }
        for task, reason in candidates
    ]
    if dry_run or not candidates:
        return {
            "dry_run": dry_run,
            "matched_count": len(items),
            "closed_count": 0,
            "items": items,
        }

    specs_by_workspace: dict[str, list[tuple[str, str]]] = {}
    for task, reason in candidates:
        ws_id = task.workspace_id
        if ws_id not in manager.workspaces:
            continue
        closed_reason = "mr_merged" if reason == "mr_merged" else "accepted"
        specs_by_workspace.setdefault(ws_id, []).append((task.id, closed_reason))

    closed_count = 0
    touched_workspaces: list[str] = []
    for ws_id, task_specs in specs_by_workspace.items():
        closed_in_ws = await _transition_review_tasks_batch_to_done(
            manager,
            workspace_id=ws_id,
            task_specs=task_specs,
            cause="bulk_review_cleanup",
            human_accepted=True,
            dispatch_after=False,
        )
        if closed_in_ws > 0:
            closed_count += closed_in_ws
            touched_workspaces.append(ws_id)

    for ws_id in touched_workspaces:
        await manager.dispatch_workspace(ws_id)

    return {
        "dry_run": dry_run,
        "matched_count": len(items),
        "closed_count": closed_count,
        "items": items,
    }
