"""Tests for blind-review auto-acceptance, explicit overrides, wakeup/Dot projection, and sweep."""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

import claude_hub.api.workspaces as workspaces_api_mod
import claude_hub.services.managed_chat as managed_chat
import claude_hub.services.subagent_task_lifecycle as lifecycle_mod
import claude_hub.services.subagents as subagents_mod
from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubClient
from claude_hub.cli.main import cli
from claude_hub.main import app
from claude_hub.models import (
    AgentReport,
    AgentReportCreate,
    AgentReportState,
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    WorkspaceCreate,
    WorkspaceSessionRole,
    WorkspaceTask,
    WorkspaceTaskCreate,
    WorkspaceTaskMode,
    WorkspaceTaskRecipe,
    WorkspaceTaskStatus,
)
from claude_hub.models.chat_message import ChatQuestion
from claude_hub.models.schemas import TaskPhase, TaskSourceReference
from claude_hub.services import workspace_manager
from claude_hub.services.dot import DotService, DotStore
from claude_hub.services.dot.runtime.obligations import (
    apply_morning_patrol_scan,
    collect_pending_obligations,
)
from claude_hub.services.workspace_manager.readonly_completion import (
    evaluate_auto_accept_reviewed_task,
    should_auto_accept_reviewed_task,
    sweep_acceptance_tasks,
)


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    (path / "README.md").write_text("# test repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def _add_worktree(repo: Path, wt_path: Path, branch: str) -> Path:
    subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(wt_path), "main"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return wt_path


def _isolate_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    import importlib

    ws_mod = importlib.import_module("claude_hub.services.workspace_manager")
    ws_const = importlib.import_module("claude_hub.services.workspace_manager._constants")
    ws_persist = importlib.import_module("claude_hub.services.workspace_manager._persistence")
    lifecycle_state = importlib.import_module("claude_hub.services.subagent_task_lifecycle._state")
    home = tmp_path / "hub_home"
    state_root = home / "workspaces"
    home.mkdir(parents=True, exist_ok=True)
    state_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setenv("CLAUDE_HUB_SAFE_PREVIEW", "1")
    monkeypatch.setattr(ws_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr(ws_const, "STATE_ROOT", state_root)
    monkeypatch.setattr(ws_const, "INDEX_FILE", state_root / "index.json")
    monkeypatch.setattr(ws_persist, "INDEX_FILE", state_root / "index.json")
    workspace_manager.workspaces.clear()
    workspace_manager.tasks.clear()
    workspace_manager.sessions.clear()
    workspace_manager.reports.clear()
    workspace_manager.task_mailbox._events.clear()
    workspace_manager.task_mailbox._call_index.clear()
    workspace_manager.task_mailbox._next_seq.clear()
    monkeypatch.setattr(lifecycle_state, "_workspace_manager_override", workspace_manager)
    lifecycle_mod.reset_convergence_dedupe()

    archived_tabs: list[str] = []

    async def fake_archive_session(
        workspace_id: str,
        session_id: str,
        *,
        before_archive: Any = None,
        persist_state: bool = True,
        on_archived: Any = None,
    ) -> ManagedSession:
        sess = workspace_manager.sessions[session_id]
        if before_archive is not None and not before_archive():
            return sess
        archived = sess.model_copy(
            update={"archived": True, "archived_at": workspace_manager._runtime_now()}
        )
        workspace_manager.sessions[session_id] = archived
        archived_tabs.append(sess.tab_id)
        if on_archived is not None:
            on_archived(sess, archived, {})
        if persist_state:
            workspace_manager._save_workspace_state(workspace_id)
        return archived

    async def fake_delete_session(session_id: str, **_kwargs: Any) -> None:
        workspace_manager.sessions.pop(session_id, None)

    monkeypatch.setattr(workspace_manager, "archive_session", fake_archive_session)
    monkeypatch.setattr(workspace_manager, "delete_session", fake_delete_session)
    monkeypatch.setattr(workspace_manager, "_best_effort_delete_session", fake_delete_session)
    monkeypatch.setattr(
        workspace_manager,
        "_cleanup_reviewer_for_terminal_task",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(workspace_manager, "dispatch_workspace", AsyncMock())
    monkeypatch.setattr(managed_chat, "has_pending_question", lambda _sess: False)
    return archived_tabs


def _patch_cli_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    def fake_get_client(_ctx: Any) -> HubClient:
        return HubClient(
            base_url="http://hub.local",
            token="test-token",
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(cli_main, "get_client", fake_get_client)


@pytest.mark.asyncio
async def test_non_worktree_review_passed_auto_accepts_releases_session_and_notifies_parent_and_dot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archived_tabs = _isolate_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="ops-repo", path=str(repo)))

    store = DotStore(tmp_path / "dot")
    store.ensure()
    store.update_state(tab_id="dot-tab")
    dot = DotService(store)
    monkeypatch.setattr("claude_hub.services.dot.get_dot_service", lambda: dot)

    parent_notifications: list[dict[str, Any]] = []

    async def fake_notify_parent(tab_id: str, **kwargs: Any) -> str:
        parent_notifications.append({"tab_id": tab_id, **kwargs})
        return "msg-1"

    fake_sub_svc = SimpleNamespace(
        _subagents={},
        runtime=SimpleNamespace(notify_parent_tab=fake_notify_parent, get_tab=lambda _tid: None),
    )
    monkeypatch.setattr(subagents_mod, "_service", fake_sub_svc)

    now = workspace_manager._runtime_now()
    worker = ManagedSession(
        id="ops-worker-1",
        workspace_id=ws.id,
        tab_id="tab-worker-1",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="Worker",
        workspace_path=str(repo),
        tmux_session="",
        ephemeral=True,
        caller_owned_ephemeral=True,
        task_id="task-audit-1",
        current_task_id="task-audit-1",
        created_at=now,
        updated_at=now,
    )
    reviewer = ManagedSession(
        id="ops-reviewer-1",
        workspace_id=ws.id,
        tab_id="tab-rev-1",
        role=WorkspaceSessionRole.REVIEWER,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        title="Reviewer",
        workspace_path=str(repo),
        tmux_session="",
        ephemeral=True,
        caller_owned_ephemeral=False,
        task_id="task-audit-1",
        current_task_id="task-audit-1",
        created_at=now,
        updated_at=now,
    )
    task = WorkspaceTask(
        id="task-audit-1",
        workspace_id=ws.id,
        title="Disk cleanup and Arena metrics audit",
        prompt="Inspect disk usage and Arena eval metrics without editing code",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode.REVIEWED,
        recipe=WorkspaceTaskRecipe.STANDARD,
        status=WorkspaceTaskStatus.REVIEW,
        session_id=worker.id,
        review_session_id=reviewer.id,
        review_cycle=1,
        review_attempts=1,
        review_requested_at=now,
        source=TaskSourceReference(kind="chat", tab_id="parent-chat-1"),
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[worker.id] = worker
    workspace_manager.sessions[reviewer.id] = reviewer
    workspace_manager.tasks[task.id] = task
    workspace_manager.reports["rep-worker-1"] = AgentReport(
        id="rep-worker-1",
        workspace_id=ws.id,
        task_id=task.id,
        session_id=worker.id,
        state=AgentReportState.COMPLETED,
        message="Freed 42 GB of stale checkpoints and verified Arena metrics.",
        review_cycle=1,
        created_at=now - timedelta(seconds=5),
    )
    dot.store.upsert_work(
        task.id,
        workspace_id=ws.id,
        title=task.title,
        status="review",
        watched=False,
    )
    workspace_manager._save_state()

    await workspace_manager.create_report(
        reviewer.id,
        AgentReportCreate(
            task_id=task.id,
            state=AgentReportState.REVIEW_PASSED,
            message="0 P0 / 0 P1. Evidence verified cleanly.",
            call_id="audit-pass-1",
        ),
    )

    finished = workspace_manager.tasks[task.id]
    assert finished.status == WorkspaceTaskStatus.DONE
    assert finished.closed_reason == "auto_accepted_on_review_pass"
    assert finished.human_acceptance_requested_at is None
    assert finished.completed_at is not None

    # Caller-owned ephemeral session was released and archived; temporary reviewer removed
    assert workspace_manager.sessions[worker.id].task_id is None
    assert workspace_manager.sessions[worker.id].current_task_id is None
    assert workspace_manager.sessions[worker.id].archived is True
    assert worker.tab_id in archived_tabs
    assert reviewer.id not in workspace_manager.sessions

    # Parent Chat received the completion summary clearly labeled done (auto-accepted)
    assert len(parent_notifications) == 1
    notif = parent_notifications[0]
    assert notif["tab_id"] == "parent-chat-1"
    assert "Status: done (auto-accepted)" in notif["message"]
    assert "pending_approval" not in notif["message"]
    assert "0 P0 / 0 P1" in notif["message"]

    # Dot received completion summary, closed work record, and never adds to attention_reminders.json
    inbox = dot.store.list_inbox()
    assert len(inbox) == 1
    assert inbox[0]["kind"] == "task_done"
    assert "Status: done (auto-accepted)" in inbox[0]["text"]
    work_item = dot.store.get_work(task.id)
    assert work_item is not None
    assert work_item["closed"] is True
    assert work_item["review_due"] is False

    obligations = collect_pending_obligations(dot.store, workspace_manager)
    assert obligations["total"] == 0
    assert obligations["awaiting_acceptance"] == []
    assert obligations["remindable_actions"] == []

    apply_morning_patrol_scan(
        dot.store,
        workspace_manager,
        stamp="2026-12-30",
        advance_reminders=True,
    )
    assert dot.store.list_action_reminders() == {}


@pytest.mark.asyncio
async def test_unmerged_worktree_stays_awaiting_acceptance_while_merged_worktree_auto_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    ws = workspace_manager.create_workspace(
        WorkspaceCreate(name="code-repo", path=str(repo), default_branch="main")
    )
    now = workspace_manager._runtime_now()

    # Case A: Provisioned worktree with unmerged local commit ahead of main -> stays awaiting_acceptance
    wt_unmerged = _add_worktree(repo, tmp_path / "wt-unmerged", "feat/unmerged-work")
    (wt_unmerged / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "feature.py"], cwd=wt_unmerged, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: add feature"],
        cwd=wt_unmerged,
        check=True,
        capture_output=True,
    )

    reviewer_a = ManagedSession(
        id="code-rev-a",
        workspace_id=ws.id,
        tab_id="tab-rev-a",
        role=WorkspaceSessionRole.REVIEWER,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        title="Reviewer A",
        workspace_path=str(wt_unmerged),
        tmux_session="",
        task_id="task-wt-unmerged",
        current_task_id="task-wt-unmerged",
        created_at=now,
        updated_at=now,
    )
    task_unmerged = WorkspaceTask(
        id="task-wt-unmerged",
        workspace_id=ws.id,
        title="Implement feature in worktree",
        prompt="Add feature.py",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode.REVIEWED,
        status=WorkspaceTaskStatus.REVIEW,
        auto_worktree=True,
        worktree_path=str(wt_unmerged),
        worktree_branch="feat/unmerged-work",
        review_session_id=reviewer_a.id,
        review_cycle=1,
        review_attempts=1,
        review_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[reviewer_a.id] = reviewer_a
    workspace_manager.tasks[task_unmerged.id] = task_unmerged
    workspace_manager._save_state()

    await workspace_manager.create_report(
        reviewer_a.id,
        AgentReportCreate(
            task_id=task_unmerged.id,
            state=AgentReportState.REVIEW_PASSED,
            message="Looks good, 0 P0 / 0 P1.",
            call_id="wt-unmerged-pass",
        ),
    )

    after_unmerged = workspace_manager.tasks[task_unmerged.id]
    assert after_unmerged.status == WorkspaceTaskStatus.REVIEW
    assert after_unmerged.human_acceptance_requested_at is not None
    assert after_unmerged.closed_reason is None
    lc = workspace_manager.task_lifecycles([after_unmerged])[task_unmerged.id]
    assert lc.phase == TaskPhase.AWAITING_ACCEPTANCE

    # Case B: Provisioned worktree whose commits ARE already merged into local main -> auto-accepts
    wt_merged = _add_worktree(repo, tmp_path / "wt-merged", "feat/already-merged")
    (wt_merged / "merged.py").write_text("MERGED = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "merged.py"], cwd=wt_merged, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: merged work"],
        cwd=wt_merged,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "merge", "--ff-only", "feat/already-merged"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    reviewer_b = ManagedSession(
        id="code-rev-b",
        workspace_id=ws.id,
        tab_id="tab-rev-b",
        role=WorkspaceSessionRole.REVIEWER,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        title="Reviewer B",
        workspace_path=str(wt_merged),
        tmux_session="",
        task_id="task-wt-merged",
        current_task_id="task-wt-merged",
        created_at=now,
        updated_at=now,
    )
    task_merged = WorkspaceTask(
        id="task-wt-merged",
        workspace_id=ws.id,
        title="Already merged worktree",
        prompt="Verify merged branch",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode.REVIEWED,
        status=WorkspaceTaskStatus.REVIEW,
        auto_worktree=True,
        worktree_path=str(wt_merged),
        worktree_branch="feat/already-merged",
        review_session_id=reviewer_b.id,
        review_cycle=1,
        review_attempts=1,
        review_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[reviewer_b.id] = reviewer_b
    workspace_manager.tasks[task_merged.id] = task_merged
    workspace_manager._save_state()

    await workspace_manager.create_report(
        reviewer_b.id,
        AgentReportCreate(
            task_id=task_merged.id,
            state=AgentReportState.REVIEW_PASSED,
            message="Passed after merge.",
            call_id="wt-merged-pass",
        ),
    )

    after_merged = workspace_manager.tasks[task_merged.id]
    assert after_merged.status == WorkspaceTaskStatus.DONE
    assert after_merged.closed_reason == "auto_accepted_on_review_pass"


@pytest.mark.asyncio
async def test_blockers_decisions_require_acceptance_and_explicit_auto_accept_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    ws = workspace_manager.create_workspace(
        WorkspaceCreate(name="policy-repo", path=str(repo), default_branch="main")
    )
    now = workspace_manager._runtime_now()

    def _base_task(task_id: str, **overrides: Any) -> WorkspaceTask:
        fields: dict[str, Any] = {
            "id": task_id,
            "workspace_id": ws.id,
            "title": f"Task {task_id}",
            "prompt": "Run checks",
            "agent_type": AgentType.CLAUDE,
            "session_kind": SessionKind.CHAT,
            "task_mode": WorkspaceTaskMode.REVIEWED,
            "status": WorkspaceTaskStatus.REVIEW,
            "review_cycle": 1,
            "reviewed_cycle": 1,
            "review_requested_at": now - timedelta(seconds=10),
            "review_completed_at": now,
            "human_acceptance_requested_at": now,
            "created_at": now - timedelta(minutes=1),
            "updated_at": now,
        }
        fields.update(overrides)
        return WorkspaceTask(**fields)

    pass_report = AgentReport(
        id="r-pass",
        workspace_id=ws.id,
        task_id="t",
        session_id="rev-1",
        state=AgentReportState.REVIEW_PASSED,
        message="Clean pass",
        review_cycle=1,
        created_at=now,
    )

    # 1. review_failed NEVER auto-accepts (even when auto_accept_on_pass=True)
    fail_report = pass_report.model_copy(
        update={"state": AgentReportState.REVIEW_FAILED, "message": "P0 bug found"}
    )
    t_fail = _base_task("t-fail", auto_accept_on_pass=True, human_acceptance_requested_at=None)
    eligible, reason = await evaluate_auto_accept_reviewed_task(
        ws, t_fail, [fail_report], fail_report
    )
    assert eligible is False
    assert reason == "verdict_review_failed"

    # 2. Worker requires_human_decision=True blocks auto-accept (even with auto_accept_on_pass=True)
    t_wdec = _base_task("t-wdec", auto_accept_on_pass=True)
    worker_dec_rep = AgentReport(
        id="r-wdec",
        workspace_id=ws.id,
        task_id=t_wdec.id,
        session_id="w-1",
        state=AgentReportState.COMPLETED,
        message="Completed but architecture option A vs B needs human choice.",
        requires_human_decision=True,
        review_cycle=1,
        created_at=now - timedelta(seconds=20),
    )
    eligible, reason = await evaluate_auto_accept_reviewed_task(
        ws, t_wdec, [worker_dec_rep, pass_report], pass_report
    )
    assert eligible is False
    assert reason == "worker_requires_human_decision"

    # 3. Reviewer requires_human_decision=True blocks auto-accept
    rev_dec_rep = pass_report.model_copy(update={"requires_human_decision": True})
    t_rdec = _base_task("t-rdec")
    eligible, reason = await evaluate_auto_accept_reviewed_task(
        ws, t_rdec, [rev_dec_rep], rev_dec_rep
    )
    assert eligible is False
    assert reason == "reviewer_requires_human_decision"

    # 4. --require-acceptance (auto_accept_on_pass=False) always holds in awaiting_acceptance
    t_req = _base_task("t-req", auto_accept_on_pass=False)
    eligible, reason = await evaluate_auto_accept_reviewed_task(
        ws, t_req, [pass_report], pass_report
    )
    assert eligible is False
    assert reason == "require_acceptance_flag"

    # 5. Open interactive question card blocks auto-accept
    t_q = _base_task("t-q", session_id="sess-q")
    workspace_manager.sessions["sess-q"] = ManagedSession(
        id="sess-q",
        workspace_id=ws.id,
        tab_id="tab-q",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="Worker Q",
        workspace_path=str(repo),
        tmux_session="",
        created_at=now,
        updated_at=now,
    )
    from claude_hub.api.routes.agent_stream import messages as messages_mod

    fake_inbox = SimpleNamespace(
        questions={
            "q1": ChatQuestion(
                question_ref="q1",
                tab_id="tab-q",
                session_id="sess-q",
                incarnation="inc-1",
                owner_created_at=str(now),
                owner_workspace_id=ws.id,
                turn_id="turn-1",
                call_id="call-1",
                run_epoch=1,
                question_id="q-id-1",
                prompt="Deploy to prod?",
                options=["yes", "no"],
                mode="native",
                state="open",
                created_at=now,
                expires_at=now + timedelta(hours=1),
            )
        }
    )
    monkeypatch.setattr(messages_mod, "_inbox", fake_inbox)
    eligible, reason = await evaluate_auto_accept_reviewed_task(
        ws, t_q, [pass_report], pass_report, manager=workspace_manager
    )
    assert eligible is False
    assert reason == "open_question_or_approval_card"
    monkeypatch.setattr(messages_mod, "_inbox", None)

    # 6. --auto-accept (auto_accept_on_pass=True) overrides unmerged worktree gate when clean pass
    wt_optin = _add_worktree(repo, tmp_path / "wt-optin", "feat/optin")
    (wt_optin / "optin.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "optin.py"], cwd=wt_optin, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: optin"], cwd=wt_optin, check=True, capture_output=True
    )
    t_optin = _base_task(
        "t-optin",
        auto_worktree=True,
        worktree_path=str(wt_optin),
        worktree_branch="feat/optin",
        auto_accept_on_pass=True,
    )
    assert (
        await should_auto_accept_reviewed_task(
            ws, t_optin, [pass_report], pass_report, manager=workspace_manager
        )
        is True
    )
    eligible, reason = await evaluate_auto_accept_reviewed_task(
        ws, t_optin, [pass_report], pass_report, manager=workspace_manager
    )
    assert eligible is True
    assert reason == "explicit_auto_accept"

    # 7. triage_diagnose respects --require-acceptance and requires_human_decision=True
    triage_worker = ManagedSession(
        id="triage-w-1",
        workspace_id=ws.id,
        tab_id="tab-triage-1",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        title="Triage",
        workspace_path=str(repo),
        tmux_session="",
        ephemeral=True,
        task_id="t-triage-req",
        current_task_id="t-triage-req",
        created_at=now,
        updated_at=now,
    )
    t_triage_req = WorkspaceTask(
        id="t-triage-req",
        workspace_id=ws.id,
        title="Triage with explicit hold",
        prompt="Investigate",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode.SUBAGENT,
        recipe=WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        auto_accept_on_pass=False,
        status=WorkspaceTaskStatus.WORKING,
        session_id=triage_worker.id,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[triage_worker.id] = triage_worker
    workspace_manager.tasks[t_triage_req.id] = t_triage_req
    workspace_manager._save_state()

    await workspace_manager.create_report(
        triage_worker.id,
        AgentReportCreate(
            task_id=t_triage_req.id,
            state=AgentReportState.COMPLETED,
            message="Diagnosis ready for human review.",
            call_id="triage-hold-1",
        ),
    )
    assert workspace_manager.tasks[t_triage_req.id].status == WorkspaceTaskStatus.REVIEW
    assert workspace_manager.tasks[t_triage_req.id].human_acceptance_requested_at is not None

    # 8. triage_diagnose default auto-accepts and still delivers convergence wakeup to parent Chat
    triage_parent_notices: list[dict[str, Any]] = []

    async def _fake_triage_notify(tab_id: str, **kwargs: Any) -> str:
        triage_parent_notices.append({"tab_id": tab_id, **kwargs})
        return "msg-triage-1"

    triage_fake_svc = SimpleNamespace(
        runtime=SimpleNamespace(
            notify_parent_tab=_fake_triage_notify,
            get_tab=lambda tid: SimpleNamespace(id=tid, archived=False),
        )
    )
    monkeypatch.setattr(subagents_mod, "_service", triage_fake_svc)
    monkeypatch.setattr(subagents_mod, "get_subagent_service", lambda: triage_fake_svc)

    triage_worker_2 = ManagedSession(
        id="triage-w-2",
        workspace_id=ws.id,
        tab_id="tab-triage-2",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        title="Triage Auto",
        workspace_path=str(repo),
        tmux_session="",
        ephemeral=True,
        task_id="t-triage-auto",
        current_task_id="t-triage-auto",
        created_at=now,
        updated_at=now,
    )
    t_triage_auto = WorkspaceTask(
        id="t-triage-auto",
        workspace_id=ws.id,
        title="Triage default auto-accept",
        prompt="Diagnose flaky alert",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode.SUBAGENT,
        recipe=WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        status=WorkspaceTaskStatus.WORKING,
        session_id=triage_worker_2.id,
        source=TaskSourceReference(kind="chat", tab_id="parent-triage-1"),
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[triage_worker_2.id] = triage_worker_2
    workspace_manager.tasks[t_triage_auto.id] = t_triage_auto
    workspace_manager._save_state()

    await workspace_manager.create_report(
        triage_worker_2.id,
        AgentReportCreate(
            task_id=t_triage_auto.id,
            state=AgentReportState.COMPLETED,
            message="Root cause confirmed: stale cache entry.",
            call_id="triage-auto-1",
        ),
    )
    assert workspace_manager.tasks[t_triage_auto.id].status == WorkspaceTaskStatus.DONE
    assert workspace_manager.tasks[t_triage_auto.id].closed_reason == "auto_accepted_on_review_pass"
    assert len(triage_parent_notices) == 1
    assert triage_parent_notices[0]["tab_id"] == "parent-triage-1"
    assert "Task Status: done (auto-accepted)" in triage_parent_notices[0]["message"]
    assert "pending_approval" not in triage_parent_notices[0]["message"]


@pytest.mark.asyncio
async def test_sweep_acceptance_dry_run_apply_and_cli_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    ws1 = workspace_manager.create_workspace(
        WorkspaceCreate(name="ws-one", path=str(repo), default_branch="main")
    )
    repo2 = _init_git_repo(tmp_path / "repo2")
    ws2 = workspace_manager.create_workspace(
        WorkspaceCreate(name="ws-two", path=str(repo2), default_branch="main")
    )
    now = workspace_manager._runtime_now()

    wt_unmerged = _add_worktree(repo, tmp_path / "wt-sweep-unmerged", "feat/sweep-unmerged")
    (wt_unmerged / "mod.py").write_text("A = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "mod.py"], cwd=wt_unmerged, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: unmerged"],
        cwd=wt_unmerged,
        check=True,
        capture_output=True,
    )

    def _seed_review_task(
        task_id: str,
        ws_id: str,
        *,
        verdict: AgentReportState = AgentReportState.REVIEW_PASSED,
        worker_decision: bool = False,
        **task_kwargs: Any,
    ) -> WorkspaceTask:
        task_fields: dict[str, Any] = {
            "id": task_id,
            "workspace_id": ws_id,
            "title": f"Title {task_id}",
            "prompt": "do work",
            "agent_type": AgentType.CLAUDE,
            "session_kind": SessionKind.CHAT,
            "task_mode": WorkspaceTaskMode.REVIEWED,
            "status": WorkspaceTaskStatus.REVIEW,
            "review_cycle": 1,
            "reviewed_cycle": 1,
            "review_requested_at": now - timedelta(minutes=2),
            "review_completed_at": now - timedelta(minutes=1),
            "human_acceptance_requested_at": (
                now - timedelta(minutes=1) if verdict == AgentReportState.REVIEW_PASSED else None
            ),
            "created_at": now - timedelta(minutes=5),
            "updated_at": now - timedelta(minutes=1),
        }
        task_fields.update(task_kwargs)
        task = WorkspaceTask(**task_fields)
        workspace_manager.tasks[task_id] = task
        workspace_manager.reports[f"rep-w-{task_id}"] = AgentReport(
            id=f"rep-w-{task_id}",
            workspace_id=ws_id,
            task_id=task_id,
            session_id="w-1",
            state=AgentReportState.COMPLETED,
            message="done",
            requires_human_decision=worker_decision,
            review_cycle=1,
            created_at=now - timedelta(minutes=3),
        )
        workspace_manager.reports[f"rep-r-{task_id}"] = AgentReport(
            id=f"rep-r-{task_id}",
            workspace_id=ws_id,
            task_id=task_id,
            session_id="r-1",
            state=verdict,
            message=f"verdict {verdict.value}",
            review_cycle=1,
            created_at=now - timedelta(minutes=1),
        )
        return task

    _seed_review_task("t-eligible", ws1.id)
    _seed_review_task(
        "t-unmerged",
        ws1.id,
        auto_worktree=True,
        worktree_path=str(wt_unmerged),
        worktree_branch="feat/sweep-unmerged",
    )
    _seed_review_task("t-decision", ws1.id, worker_decision=True)
    _seed_review_task("t-require", ws1.id, auto_accept_on_pass=False)
    _seed_review_task("t-failed", ws1.id, verdict=AgentReportState.REVIEW_FAILED)
    _seed_review_task("t-other-ws", ws2.id)
    workspace_manager._save_state()

    # 1. Dry-run evaluates ws1 backlog without mutating any task
    dry = await sweep_acceptance_tasks(workspace_manager, workspace_id=ws1.id, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["evaluated_count"] == 5
    assert dry["auto_accept_count"] == 1
    assert dry["keep_for_human_count"] == 4
    assert dry["accepted_count"] == 0
    by_id = {item["id"]: item for item in dry["items"]}
    assert by_id["t-eligible"]["disposition"] == "auto_accept"
    assert by_id["t-unmerged"]["disposition"] == "keep_for_human"
    assert by_id["t-unmerged"]["reason"] == "unmerged_worktree_commits"
    assert by_id["t-decision"]["disposition"] == "keep_for_human"
    assert by_id["t-decision"]["reason"] == "worker_requires_human_decision"
    assert by_id["t-require"]["disposition"] == "keep_for_human"
    assert by_id["t-require"]["reason"] == "require_acceptance_flag"
    assert by_id["t-failed"]["disposition"] == "keep_for_human"
    assert by_id["t-failed"]["reason"] == "verdict_review_failed"
    assert "t-other-ws" not in by_id
    assert workspace_manager.tasks["t-eligible"].status == WorkspaceTaskStatus.REVIEW

    # 2. Apply via FastAPI endpoint accepts ONLY t-eligible in ws1
    monkeypatch.setattr(workspaces_api_mod, "workspace_manager", workspace_manager)
    client = TestClient(app)
    resp = client.post(
        "/api/workspaces/tasks/sweep-acceptance",
        json={"workspace_id": ws1.id, "dry_run": False},
    )
    assert resp.status_code == 200, resp.text
    applied = resp.json()
    assert applied["accepted_count"] == 1
    assert workspace_manager.tasks["t-eligible"].status == WorkspaceTaskStatus.DONE
    assert workspace_manager.tasks["t-eligible"].closed_reason == "auto_accepted_on_review_pass"
    for stayed in ("t-unmerged", "t-decision", "t-require", "t-failed", "t-other-ws"):
        assert workspace_manager.tasks[stayed].status == WorkspaceTaskStatus.REVIEW


def test_cli_flags_for_auto_accept_requires_decision_and_sweep_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLAUDE_HUB_TAB_ID", raising=False)
    captured: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        captured.append({"method": request.method, "path": request.url.path, "body": body})
        if request.url.path == "/api/workspaces/tasks/sweep-acceptance":
            return httpx.Response(
                200,
                json={
                    "dry_run": bool(body and body.get("dry_run")),
                    "evaluated_count": 2,
                    "auto_accept_count": 1,
                    "keep_for_human_count": 1,
                    "accepted_count": 0 if (body and body.get("dry_run")) else 1,
                    "items": [
                        {
                            "id": "t-1",
                            "workspace_id": "ws1",
                            "title": "Routine audit",
                            "disposition": "auto_accept",
                            "reason": "no_worktree_review_passed",
                        },
                        {
                            "id": "t-2",
                            "workspace_id": "ws1",
                            "title": "Feature branch",
                            "disposition": "keep_for_human",
                            "reason": "unmerged_worktree_commits",
                        },
                    ],
                },
            )
        if request.url.path == "/api/workspaces":
            return httpx.Response(200, json=[{"id": "ws1", "name": "demo", "path": "/tmp/demo"}])
        if request.url.path.endswith("/tasks"):
            return httpx.Response(201, json={"id": "task-new", "status": "todo"})
        if request.url.path.endswith("/start"):
            return httpx.Response(200, json={"id": "task-new", "status": "working"})
        if request.url.path == "/api/subagents":
            return httpx.Response(
                201,
                json={
                    "subagent_id": "sa-1",
                    "turn_id": "turn-1",
                    "status": "completed",
                    "agent_type": "claude",
                    "tab_id": "tab-1",
                    "task_id": "task-sa-1",
                    "final_text": "done",
                },
            )
        if request.url.path == "/api/dot/delegate":
            return httpx.Response(
                200,
                json={
                    "held": False,
                    "work": {"task_id": "task-dot-1", "status": "working", "title": "Dot task"},
                },
            )
        return httpx.Response(201, json={"id": "rep-1"})

    _patch_cli_client(monkeypatch, handler)
    runner = CliRunner()

    # 1. task create --require-acceptance
    r1 = runner.invoke(
        cli,
        ["task", "create", "ws1", "--title", "T", "--prompt", "P", "--require-acceptance"],
    )
    assert r1.exit_code == 0, r1.output
    assert captured[-1]["body"]["auto_accept_on_pass"] is False

    # 2. task run --auto-accept
    r2 = runner.invoke(
        cli,
        ["task", "run", "ws1", "--title", "T2", "--prompt", "P2", "--auto-accept"],
    )
    assert r2.exit_code == 0, r2.output
    create_req = next(
        c
        for c in captured
        if c["path"] == "/api/workspaces/ws1/tasks" and c["body"]["title"] == "T2"
    )
    assert create_req["body"]["auto_accept_on_pass"] is True

    # 3. agent run --create-task --require-acceptance
    r3 = runner.invoke(
        cli,
        [
            "agent",
            "run",
            "--background",
            "--create-task",
            "--require-acceptance",
            "--prompt",
            "Ship safely",
        ],
    )
    assert r3.exit_code == 0, r3.output
    sa_req = next(c for c in captured if c["path"] == "/api/subagents")
    assert sa_req["body"]["auto_accept_on_pass"] is False

    # 4. dot delegate --auto-accept
    r4 = runner.invoke(
        cli,
        [
            "dot",
            "delegate",
            "--workspace",
            "ws1",
            "--title",
            "Dot task",
            "--goal",
            "Audit logs",
            "--done-when",
            "Report written",
            "--auto-accept",
        ],
    )
    assert r4.exit_code == 0, r4.output
    dot_req = next(c for c in captured if c["path"] == "/api/dot/delegate")
    assert dot_req["body"]["auto_accept_on_pass"] is True

    # 5. session report --requires-decision
    r5 = runner.invoke(
        cli,
        [
            "session",
            "report",
            "sess-1",
            "--state",
            "completed",
            "--message",
            "Needs trade-off choice",
            "--requires-decision",
        ],
    )
    assert r5.exit_code == 0, r5.output
    rep_req = next(c for c in captured if c["path"] == "/api/workspaces/sessions/sess-1/reports")
    assert rep_req["body"]["requires_human_decision"] is True

    # 6. task sweep-acceptance --dry-run & apply
    r6 = runner.invoke(cli, ["task", "sweep-acceptance", "--workspace-id", "ws1", "--dry-run"])
    assert r6.exit_code == 0, r6.output
    assert "t-1  auto_accept (no_worktree_review_passed)  Routine audit" in r6.output
    assert "t-2  keep_for_human: unmerged_worktree_commits  Feature branch" in r6.output
    assert "(dry-run)" in r6.output

    r7 = runner.invoke(cli, ["task", "sweep-acceptance", "--workspace-id", "ws1"])
    assert r7.exit_code == 0, r7.output
    assert "1 accepted" in r7.output


@pytest.mark.asyncio
async def test_subagent_blind_review_requires_human_decision_and_auto_accept_wakeup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify blind review <task-review> requires_human_decision flag & auto-accept wakeup."""
    import importlib

    subagent_review_mod = importlib.import_module(
        "claude_hub.services.workspace_manager.subagent_review"
    )
    from claude_hub.models.subagent import Subagent, SubagentTurn, SubagentTurnStatus
    from claude_hub.services.cross_reviewer import CrossReviewCandidate

    _isolate_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    ws = workspace_manager.create_workspace(
        WorkspaceCreate(name="sa-repo", path=str(repo), default_branch="main")
    )
    now = workspace_manager._runtime_now()

    parent_notifications: list[dict[str, Any]] = []
    closed_subagents: list[tuple[str, str]] = []
    scripted_replies = [
        '<task-review>{"verdict":"review_passed","summary":"Needs product choice","validation":"ok","risks":"tradeoff","requires_human_decision":true,"findings":[]}</task-review>',
        '<task-review>{"verdict":"review_passed","summary":"Clean non-worktree pass","validation":"ok","risks":"none","findings":[]}</task-review>',
    ]

    class _FakeSubagentService:
        def __init__(self) -> None:
            self._shutting_down = False
            self._started = True
            self._subagents: dict[str, Subagent] = {}
            self._tasks: dict[str, Any] = {}
            self._closing: set[str] = set()
            self._finalizing_turns: dict[str, str] = {}
            self._locks: dict[str, asyncio.Lock] = {}
            self.runtime = SimpleNamespace(
                notify_parent_tab=self._notify_parent,
                get_tab=lambda tid: SimpleNamespace(id=tid, archived=False),
            )

        def _keyed(self, key: str) -> asyncio.Lock:
            return self._locks.setdefault(key, asyncio.Lock())

        def _is_review_gating_parent_notify(self, _record: Any) -> bool:
            return False

        async def _save(self) -> None:
            return None

        async def _notify_parent(self, tab_id: str, **kwargs: Any) -> str:
            parent_notifications.append({"tab_id": tab_id, **kwargs})
            return f"msg-{len(parent_notifications)}"

        async def create(self, req: Any) -> tuple[Subagent, SubagentTurn]:
            reply = scripted_replies.pop(0)
            turn = SubagentTurn(
                turn_id=f"rev-turn-{len(scripted_replies)}",
                status=SubagentTurnStatus.COMPLETED,
                final_text=reply,
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
            )
            rec = Subagent(
                id=f"sa-rev-{len(scripted_replies)}",
                tab_id=f"tab-rev-{len(scripted_replies)}",
                agent_type=AgentType.CODEX,
                cwd=req.cwd or str(repo),
                name="Blind Reviewer",
                created_at=now,
                turns=[turn],
            )
            return rec, turn

        async def close_for_task_sync(self, subagent_id: str, *, reason: str) -> None:
            rec = self._subagents.get(subagent_id)
            if rec is not None:
                rec.closed = True
                rec.close_reason = reason
            closed_subagents.append((subagent_id, reason))

    fake_svc = _FakeSubagentService()
    monkeypatch.setattr(subagents_mod, "_service", fake_svc)
    monkeypatch.setattr(subagents_mod, "get_subagent_service", lambda: fake_svc)
    monkeypatch.setattr(
        subagent_review_mod,
        "select_cross_reviewer_candidates",
        lambda *_a, **_kw: [CrossReviewCandidate(provider="codex", effort="high")],
    )
    monkeypatch.setattr(
        subagent_review_mod,
        "read_cached_quota_map",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        subagent_review_mod,
        "read_cross_review_settings",
        lambda: SimpleNamespace(preferred_candidates=None),
    )

    # Case 1: Blind reviewer flags requires_human_decision=true -> stays in REVIEW (pending_approval)
    t_hold = workspace_manager.create_task(
        ws.id,
        WorkspaceTaskCreate(
            title="Design choice task",
            prompt="Analyze options",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            source=TaskSourceReference(kind="chat", tab_id="parent-1"),
        ),
    )
    sa_hold = Subagent(
        id="sa-worker-hold",
        tab_id="tab-sa-hold",
        parent_tab_id="parent-1",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo),
        name="Worker Hold",
        created_at=now,
        task_id=t_hold.id,
        task_execution_epoch=t_hold.execution_epoch,
        turns=[
            SubagentTurn(
                turn_id="turn-hold-1",
                status=SubagentTurnStatus.COMPLETED,
                final_text="Prepared two architectural options.",
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
                task_review_cycle=1,
            )
        ],
    )
    fake_svc._subagents[sa_hold.id] = sa_hold
    workspace_manager.tasks[t_hold.id] = t_hold.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "subagent_id": sa_hold.id,
            "review_attempts": 1,
            "review_requested_at": now,
        }
    )
    trigger_hold = AgentReport(
        id="trig-hold",
        workspace_id=ws.id,
        task_id=t_hold.id,
        session_id=f"subagent:{sa_hold.id}",
        state=AgentReportState.COMPLETED,
        message="Options ready.",
        review_cycle=1,
        created_at=now,
    )
    workspace_manager.reports[trigger_hold.id] = trigger_hold
    workspace_manager._save_state()

    await workspace_manager._execute_subagent_task_review(
        ws, workspace_manager.tasks[t_hold.id], trigger_hold, []
    )
    assert workspace_manager.tasks[t_hold.id].status == WorkspaceTaskStatus.REVIEW
    assert workspace_manager.tasks[t_hold.id].human_acceptance_requested_at is not None
    assert "pending_approval" in parent_notifications[-1]["message"]
    assert fake_svc._subagents[sa_hold.id].closed is False

    # Case 2: Clean blind review pass on non-worktree subagent task -> auto-accepts & closes subagent
    t_auto = workspace_manager.create_task(
        ws.id,
        WorkspaceTaskCreate(
            title="Routine inspection subagent task",
            prompt="Inspect logs",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            source=TaskSourceReference(kind="chat", tab_id="parent-1"),
        ),
    )
    sa_auto = Subagent(
        id="sa-worker-auto",
        tab_id="tab-sa-auto",
        parent_tab_id="parent-1",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo),
        name="Worker Auto",
        created_at=now,
        task_id=t_auto.id,
        task_execution_epoch=t_auto.execution_epoch,
        turns=[
            SubagentTurn(
                turn_id="turn-auto-1",
                status=SubagentTurnStatus.COMPLETED,
                final_text="Log inspection complete; zero anomalies.",
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
                task_review_cycle=1,
            )
        ],
    )
    fake_svc._subagents[sa_auto.id] = sa_auto
    workspace_manager.tasks[t_auto.id] = t_auto.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "subagent_id": sa_auto.id,
            "review_attempts": 1,
            "review_requested_at": now,
        }
    )
    trigger_auto = AgentReport(
        id="trig-auto",
        workspace_id=ws.id,
        task_id=t_auto.id,
        session_id=f"subagent:{sa_auto.id}",
        state=AgentReportState.COMPLETED,
        message="Log inspection complete.",
        review_cycle=1,
        created_at=now,
    )
    workspace_manager.reports[trigger_auto.id] = trigger_auto
    workspace_manager._save_state()

    await workspace_manager._execute_subagent_task_review(
        ws, workspace_manager.tasks[t_auto.id], trigger_auto, []
    )
    assert workspace_manager.tasks[t_auto.id].status == WorkspaceTaskStatus.DONE
    assert workspace_manager.tasks[t_auto.id].closed_reason == "auto_accepted_on_review_pass"
    assert "Task Status: done (auto-accepted)" in parent_notifications[-1]["message"]
    assert "pending_approval" not in parent_notifications[-1]["message"]
    assert ("sa-worker-auto", "auto_accepted_on_review_pass") in closed_subagents


@pytest.mark.asyncio
async def test_p1_regressions_notice_guard_sweep_commit_recheck_and_remote_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rework round 1 P1 regressions:
    1. deliver_task_notice must never bypass requires_human_decision / open question cards on triage tasks.
    2. sweep_acceptance_tasks re-validates latest policy, reports, and generation inside the commit lock
       and updates skipped item dispositions.
    3. Non-worktree review_passed tasks with remote_pushed_ref auto-accept by default.
    """
    import importlib

    import claude_hub.api.task_notifications as task_notifications_mod
    from claude_hub.api.routes.agent_stream import messages as messages_mod
    from claude_hub.services.task_lifecycle import TaskNotice

    rc_mod = importlib.import_module("claude_hub.services.workspace_manager.readonly_completion")

    _isolate_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    ws = workspace_manager.create_workspace(
        WorkspaceCreate(name="p1-repo", path=str(repo), default_branch="main")
    )
    now = workspace_manager._runtime_now()

    dot = DotService(DotStore(tmp_path / "dot"))
    dot.store.ensure()
    dot.store.update_state(tab_id="dot-tab-p1")
    monkeypatch.setattr("claude_hub.services.dot.get_dot_service", lambda: dot)

    # ── P1 #1a: triage_diagnose with requires_human_decision=True stays REVIEW across review_skipped notice ──
    triage_worker = ManagedSession(
        id="triage-p1-w1",
        workspace_id=ws.id,
        tab_id="tab-triage-p1-w1",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        title="Triage Worker",
        workspace_path=str(repo),
        tmux_session="",
        ephemeral=True,
        task_id="t-triage-decision",
        current_task_id="t-triage-decision",
        created_at=now,
        updated_at=now,
    )
    t_triage_dec = WorkspaceTask(
        id="t-triage-decision",
        workspace_id=ws.id,
        title="Triage needing human decision",
        prompt="Investigate migration options",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode.SUBAGENT,
        recipe=WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        status=WorkspaceTaskStatus.WORKING,
        session_id=triage_worker.id,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[triage_worker.id] = triage_worker
    workspace_manager.tasks[t_triage_dec.id] = t_triage_dec
    workspace_manager._save_state()

    await workspace_manager.create_report(
        triage_worker.id,
        AgentReportCreate(
            task_id=t_triage_dec.id,
            state=AgentReportState.COMPLETED,
            message="Two viable rollback options; please pick A or B.",
            requires_human_decision=True,
            call_id="triage-dec-1",
        ),
    )
    after_report = workspace_manager.tasks[t_triage_dec.id]
    assert after_report.status == WorkspaceTaskStatus.REVIEW
    assert after_report.review_skipped_at is not None
    assert after_report.human_acceptance_requested_at is not None

    outcome = await task_notifications_mod.deliver_task_notice(
        after_report,
        TaskNotice(
            kind="attention",
            title=after_report.title,
            text="Diagnosis finished; waiting for decision.",
            tone="done",
            phase=TaskPhase.AWAITING_ACCEPTANCE.value,
            reason="review_skipped",
        ),
    )
    assert outcome == "sent"
    after_notice = workspace_manager.tasks[t_triage_dec.id]
    assert after_notice.status == WorkspaceTaskStatus.REVIEW
    assert after_notice.closed_reason is None
    assert after_notice.human_accepted_at is None
    obligations = collect_pending_obligations(dot.store, workspace_manager)
    assert [x["task_id"] for x in obligations["awaiting_acceptance"]] == [t_triage_dec.id]

    # ── P1 #1b: triage_diagnose with open question card stays REVIEW across notice ──
    t_triage_q = WorkspaceTask(
        id="t-triage-question",
        workspace_id=ws.id,
        title="Triage with open question",
        prompt="Investigate",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode.SUBAGENT,
        recipe=WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        status=WorkspaceTaskStatus.REVIEW,
        session_id=triage_worker.id,
        review_skipped_at=now,
        human_acceptance_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[t_triage_q.id] = t_triage_q
    fake_inbox = SimpleNamespace(
        questions={
            "q-triage": ChatQuestion(
                question_ref="q-triage",
                tab_id=triage_worker.tab_id,
                session_id=triage_worker.id,
                incarnation="inc-triage",
                owner_created_at=str(now),
                owner_workspace_id=ws.id,
                turn_id="turn-triage-1",
                call_id="call-q-triage",
                run_epoch=1,
                question_id="qid-triage",
                prompt="Confirm cluster?",
                options=["prod", "staging"],
                mode="native",
                state="open",
                created_at=now,
                expires_at=now + timedelta(hours=1),
            )
        }
    )
    monkeypatch.setattr(messages_mod, "_inbox", fake_inbox)
    await task_notifications_mod.deliver_task_notice(
        t_triage_q,
        TaskNotice(
            kind="attention",
            title=t_triage_q.title,
            text="Ready",
            tone="done",
            phase=TaskPhase.AWAITING_ACCEPTANCE.value,
            reason="review_skipped",
        ),
    )
    assert workspace_manager.tasks[t_triage_q.id].status == WorkspaceTaskStatus.REVIEW
    monkeypatch.setattr(messages_mod, "_inbox", None)

    # ── P1 #1c: clean triage_diagnose notice closes via unified flow with auto_accepted_on_review_pass ──
    t_triage_clean = WorkspaceTask(
        id="t-triage-clean",
        workspace_id=ws.id,
        title="Clean triage ready",
        prompt="Inspect metrics",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode.SUBAGENT,
        recipe=WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        status=WorkspaceTaskStatus.REVIEW,
        review_skipped_at=now,
        human_acceptance_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[t_triage_clean.id] = t_triage_clean
    workspace_manager._save_state()
    await task_notifications_mod.deliver_task_notice(
        t_triage_clean,
        TaskNotice(
            kind="attention",
            title=t_triage_clean.title,
            text="Clean diagnosis finished.",
            tone="done",
            phase=TaskPhase.AWAITING_ACCEPTANCE.value,
            reason="review_skipped",
        ),
    )
    assert workspace_manager.tasks[t_triage_clean.id].status == WorkspaceTaskStatus.DONE
    assert (
        workspace_manager.tasks[t_triage_clean.id].closed_reason == "auto_accepted_on_review_pass"
    )
    assert workspace_manager.tasks[t_triage_clean.id].human_accepted_at is None

    # ── P1 #3: non-worktree review_passed task with remote_pushed_ref auto-accepts by default ──
    reviewer = ManagedSession(
        id="rev-draft-1",
        workspace_id=ws.id,
        tab_id="tab-rev-draft-1",
        role=WorkspaceSessionRole.REVIEWER,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        title="Reviewer",
        workspace_path=str(repo),
        tmux_session="",
        ephemeral=True,
        task_id="t-remote-draft",
        current_task_id="t-remote-draft",
        created_at=now,
        updated_at=now,
    )
    t_remote_draft = WorkspaceTask(
        id="t-remote-draft",
        workspace_id=ws.id,
        title="Pushed draft without local worktree",
        prompt="Generate report draft",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode.REVIEWED,
        remote_pushed_ref="origin/draft/report-123",
        status=WorkspaceTaskStatus.REVIEW,
        review_cycle=1,
        review_attempts=1,
        review_session_id=reviewer.id,
        review_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[reviewer.id] = reviewer
    workspace_manager.tasks[t_remote_draft.id] = t_remote_draft
    workspace_manager._save_state()

    await workspace_manager.create_report(
        reviewer.id,
        AgentReportCreate(
            task_id=t_remote_draft.id,
            state=AgentReportState.REVIEW_PASSED,
            message="Draft verified; 0 P0 / 0 P1.",
            call_id="rev-draft-pass-1",
        ),
    )
    assert workspace_manager.tasks[t_remote_draft.id].status == WorkspaceTaskStatus.DONE
    assert (
        workspace_manager.tasks[t_remote_draft.id].closed_reason == "auto_accepted_on_review_pass"
    )

    # ── P1 #2: sweep_acceptance_tasks re-validates policy, reports & generation inside commit lock ──
    wt_clean = _add_worktree(repo, tmp_path / "wt-sweep-clean", "feat/sweep-clean")
    workspace_manager.tasks.clear()
    workspace_manager.reports.clear()

    def _seed_pass(task_id: str, **kwargs: Any) -> WorkspaceTask:
        fields: dict[str, Any] = {
            "id": task_id,
            "workspace_id": ws.id,
            "title": f"Task {task_id}",
            "prompt": "work",
            "agent_type": AgentType.CLAUDE,
            "session_kind": SessionKind.CHAT,
            "task_mode": WorkspaceTaskMode.REVIEWED,
            "status": WorkspaceTaskStatus.REVIEW,
            "review_cycle": 1,
            "reviewed_cycle": 1,
            "review_requested_at": now - timedelta(minutes=2),
            "review_completed_at": now - timedelta(minutes=1),
            "human_acceptance_requested_at": now - timedelta(minutes=1),
            "created_at": now - timedelta(minutes=5),
            "updated_at": now - timedelta(minutes=1),
        }
        fields.update(kwargs)
        t = WorkspaceTask(**fields)
        workspace_manager.tasks[task_id] = t
        workspace_manager.reports[f"rep-pass-{task_id}"] = AgentReport(
            id=f"rep-pass-{task_id}",
            workspace_id=ws.id,
            task_id=task_id,
            session_id="rev-1",
            state=AgentReportState.REVIEW_PASSED,
            message="Pass",
            review_cycle=1,
            created_at=now - timedelta(minutes=1),
        )
        return t

    _seed_pass("t-policy-flip")
    _seed_pass("t-report-flip")
    _seed_pass("t-gen-flip")
    _seed_pass(
        "t-clean-wt",
        auto_worktree=True,
        worktree_path=str(wt_clean),
        worktree_branch="feat/sweep-clean",
    )
    workspace_manager._save_state()

    orig_wt_check = rc_mod.worktree_has_unmerged_commits

    async def _mutating_wt_check(workspace_arg: Any, task_arg: WorkspaceTask) -> tuple[bool, str]:
        has_unmerged, wt_reason = await orig_wt_check(workspace_arg, task_arg)
        # Simulate concurrent mutations arriving while sweep awaits git subprocesses:
        # 1) User flips auto_accept_on_pass=False on t-policy-flip
        workspace_manager.tasks["t-policy-flip"] = workspace_manager.tasks[
            "t-policy-flip"
        ].model_copy(update={"auto_accept_on_pass": False, "updated_at": now})
        # 2) Worker posts requires_human_decision=True on t-report-flip
        workspace_manager.reports["rep-late-dec"] = AgentReport(
            id="rep-late-dec",
            workspace_id=ws.id,
            task_id="t-report-flip",
            session_id="w-1",
            state=AgentReportState.COMPLETED,
            message="Actually needs architecture decision",
            requires_human_decision=True,
            review_cycle=1,
            created_at=now,
        )
        # 3) Generation/dispatch_attempt drifts on t-gen-flip
        workspace_manager.tasks["t-gen-flip"] = workspace_manager.tasks["t-gen-flip"].model_copy(
            update={"dispatch_attempt": 2, "updated_at": now}
        )
        return bool(has_unmerged), str(wt_reason)

    monkeypatch.setattr(rc_mod, "worktree_has_unmerged_commits", _mutating_wt_check)

    sweep_res = await sweep_acceptance_tasks(workspace_manager, workspace_id=ws.id, dry_run=False)
    assert sweep_res["accepted_count"] == 1
    assert sweep_res["auto_accept_count"] == 1
    assert sweep_res["keep_for_human_count"] == 3
    by_id = {item["id"]: item for item in sweep_res["items"]}
    assert by_id["t-clean-wt"]["disposition"] == "auto_accept"
    assert workspace_manager.tasks["t-clean-wt"].status == WorkspaceTaskStatus.DONE
    assert workspace_manager.tasks["t-clean-wt"].closed_reason == "auto_accepted_on_review_pass"

    assert by_id["t-policy-flip"]["disposition"] == "keep_for_human"
    assert by_id["t-policy-flip"]["reason"] == "require_acceptance_flag"
    assert workspace_manager.tasks["t-policy-flip"].status == WorkspaceTaskStatus.REVIEW

    assert by_id["t-report-flip"]["disposition"] == "keep_for_human"
    assert by_id["t-report-flip"]["reason"] == "worker_requires_human_decision"
    assert workspace_manager.tasks["t-report-flip"].status == WorkspaceTaskStatus.REVIEW

    assert by_id["t-gen-flip"]["disposition"] == "keep_for_human"
    assert by_id["t-gen-flip"]["reason"] == "task_changed_during_evaluation"
    assert workspace_manager.tasks["t-gen-flip"].status == WorkspaceTaskStatus.REVIEW
