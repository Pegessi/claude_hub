"""Read-only / no-code-change auto-completion and bulk historical review cleanup."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from claude_hub.models import (
    AgentReport,
    AgentReportState,
    ExecutionTarget,
    GoalPacketStatus,
    SessionKind,
    Workspace,
    WorkspaceSessionRole,
    WorkspaceTask,
    WorkspaceTaskMode,
    WorkspaceTaskRecipe,
    WorkspaceTaskStatus,
)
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


async def should_auto_complete_readonly_task(
    workspace: Workspace,
    task: WorkspaceTask,
    reports: Sequence[AgentReport],
    review_report: AgentReport,
    *,
    checkout_cwd: str | None,
) -> bool:
    """Decide whether a review-passed task is read-only / no-code-change and can auto-close."""
    if task.status != WorkspaceTaskStatus.REVIEW:
        return False
    if task.goal_packet is not None and task.goal_packet.status == GoalPacketStatus.PENDING_REVIEW:
        return False
    if review_report.state != AgentReportState.REVIEW_PASSED:
        return False
    if review_report.requires_human_judgment:
        return False
    if task.remote_pushed_ref:
        return False

    worker_completion_reports = [
        rep
        for rep in reports
        if rep.state in {AgentReportState.COMPLETED, AgentReportState.READY_FOR_REVIEW}
    ]
    if any(rep.requires_human_judgment for rep in worker_completion_reports):
        return False
    if any(_changed_files_contain_code(rep.changed_files) for rep in worker_completion_reports):
        return False
    if _changed_files_contain_code(review_report.changed_files):
        return False

    if not has_readonly_task_intent(task):
        return False

    if workspace.target == ExecutionTarget.LOCAL and checkout_cwd:
        _, no_code_diff = await git_checkout_has_no_code_changes(
            checkout_cwd,
            include_untracked=bool(task.worktree_path),
        )
        if not no_code_diff:
            return False

    return True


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
) -> bool:
    """Transition a ``review`` task to ``done`` matching ``_task_updates.py`` slot/record cleanup."""
    worker_incarnation: tuple[str, str, datetime] | None = None
    reviewer_incarnation: tuple[str, str, datetime] | None = None
    reviewer_tabs: list[str] = []

    async with manager.workspace_mutation_lock(workspace_id):
        live = manager.tasks.get(task_id)
        if live is None or live.status != WorkspaceTaskStatus.REVIEW:
            return False
        if expected_review_cycle is not None and (
            live.review_cycle != expected_review_cycle or live.reviewed_cycle < live.review_cycle
        ):
            return False
        workspace = manager.workspaces.get(workspace_id)
        if workspace is None:
            return False

        now = manager._runtime_now()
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

        if manager._workspace_owns_task(current):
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
                    and not any(
                        other.id != current.id
                        and other.session_id == w_sess.id
                        and other.status != WorkspaceTaskStatus.DONE
                        and other.manual_aborted_at is None
                        for other in manager.tasks.values()
                    )
                ):
                    worker_incarnation = (w_sess.id, w_sess.tab_id, w_sess.created_at)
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
                    reviewer_incarnation = (r_sess.id, r_sess.tab_id, r_sess.created_at)
            manager._release_task_session(current)
            reviewer_tabs = await manager._cleanup_reviewer_for_terminal_task(
                current, updated_at=now, delete_tabs=False
            )

        manager._save_workspace_state(workspace_id)

    latest = manager.tasks.get(task_id)
    if latest is not None and manager._workspace_owns_task(latest):
        try:
            manager._write_task_record(latest)
        finally:
            for tab_id in reviewer_tabs:
                try:
                    await ttyd_manager.delete_tab(tab_id)
                except Exception:
                    logger.exception(
                        "Failed to delete temporary reviewer tab tab_id=%s",
                        tab_id,
                    )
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
        if worker_incarnation is not None:
            w_id, w_tab, w_created = worker_incarnation

            def _worker_still_idle_for_retirement() -> bool:
                ws = manager.workspaces.get(workspace_id)
                return (
                    ws is not None
                    and (cur := manager.sessions.get(w_id)) is not None
                    and cur.tab_id == w_tab
                    and cur.created_at == w_created
                    and ws.resident_agent_session_id != w_id
                    and not any(
                        other.id != latest.id
                        and other.session_id == w_id
                        and other.status != WorkspaceTaskStatus.DONE
                        and other.manual_aborted_at is None
                        for other in manager.tasks.values()
                    )
                    and cur.task_id in {None, latest.id}
                    and cur.current_task_id in {None, latest.id}
                )

            cur_worker = manager.sessions.get(w_id)
            if cur_worker is not None and cur_worker.session_kind == SessionKind.CHAT:
                try:
                    await manager.archive_session(
                        workspace_id,
                        w_id,
                        before_archive=_worker_still_idle_for_retirement,
                    )
                except Exception:
                    logger.exception(
                        "Best-effort archive of completed task Chat session %s failed",
                        w_id,
                    )
            else:
                await manager._best_effort_delete_session(
                    w_id,
                    before_delete=_worker_still_idle_for_retirement,
                )
        if reviewer_incarnation is not None:
            r_id, r_tab, r_created = reviewer_incarnation
            await manager._best_effort_delete_session(
                r_id,
                before_delete=lambda: (
                    (cur := manager.sessions.get(r_id)) is not None
                    and cur.tab_id == r_tab
                    and cur.created_at == r_created
                    and cur.task_id in {None, latest.id}
                    and cur.current_task_id in {None, latest.id}
                ),
            )
        manager._notify_dot_task_committed(manager.tasks.get(task_id))
        if dispatch_after:
            await manager.dispatch_workspace(workspace_id)
    elif latest is not None:
        manager._notify_dot_task_committed(latest)
    return True


async def auto_complete_readonly_task_if_eligible(
    manager: Any,
    task_id: str,
    review_report: AgentReport,
) -> bool:
    """Auto-transition an eligible review-passed read-only task to DONE and free its session slot."""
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
    reports = [
        rep
        for rep in manager.reports.values()
        if rep.task_id == task.id and rep.workspace_id == task.workspace_id
    ]
    if not await should_auto_complete_readonly_task(
        workspace,
        task,
        reports,
        review_report,
        checkout_cwd=checkout_cwd,
    ):
        return False

    return await _transition_review_task_to_done(
        manager,
        task_id,
        workspace_id=workspace.id,
        closed_reason="completed",
        cause="readonly_auto_done",
        human_accepted=False,
        expected_review_cycle=task.review_cycle,
        dispatch_after=True,
    )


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

    candidates: list[tuple[WorkspaceTask, str]] = []
    for task in list(manager.tasks.values()):
        if task.status != WorkspaceTaskStatus.REVIEW:
            continue
        if workspace_id and task.workspace_id != workspace_id:
            continue
        if task.system_internal and task.internal_kind == "feedback_reaper":
            continue

        reason: str | None = None
        if explicit_ids:
            if task.id not in explicit_ids:
                continue
            reason = "selected"
        else:
            ws = manager.workspaces.get(task.workspace_id)
            reps = [
                r
                for r in manager.reports.values()
                if r.task_id == task.id and r.workspace_id == task.workspace_id
            ]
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
                reason = "readonly_no_code_change"
            elif (
                include_merged
                and ws is not None
                and ws.target == ExecutionTarget.LOCAL
                and task.worktree_branch
                and await git_branch_is_merged(
                    task.worktree_path or task.cwd or ws.path, task.worktree_branch
                )
            ):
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

    items: list[dict[str, Any]] = []
    closed_count = 0
    touched_workspaces: set[str] = set()

    for task, reason in candidates:
        items.append(
            {
                "id": task.id,
                "workspace_id": task.workspace_id,
                "title": task.title,
                "reason": reason,
            }
        )
        if dry_run:
            continue
        ws_id = task.workspace_id
        if ws_id not in manager.workspaces:
            continue
        closed_reason = "mr_merged" if reason == "mr_merged" else "accepted"
        closed = await _transition_review_task_to_done(
            manager,
            task.id,
            workspace_id=ws_id,
            closed_reason=closed_reason,
            cause="bulk_review_cleanup",
            human_accepted=True,
            dispatch_after=False,
        )
        if closed:
            touched_workspaces.add(ws_id)
            closed_count += 1

    if not dry_run:
        for ws_id in touched_workspaces:
            await manager.dispatch_workspace(ws_id)

    return {
        "dry_run": dry_run,
        "matched_count": len(items),
        "closed_count": closed_count,
        "items": items,
    }
