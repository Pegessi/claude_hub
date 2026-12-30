"""Regression tests for multi-repo identity, 9->3 merge, Feishu sweep, Cmd+K search, readonly auto-done, bg dispatch, and sub-repo verifier."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from claude_hub.main import app
from claude_hub.models import (
    AgentReport,
    AgentReportCreate,
    AgentReportState,
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    WorkspaceCreate,
    WorkspaceSessionRole,
    WorkspaceTask,
    WorkspaceTaskMode,
    WorkspaceTaskRecipe,
    WorkspaceTaskStatus,
)
from claude_hub.services import chat_sidebar_preferences, ttyd_manager, workspace_manager
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.feishu_triage_cleanup import sweep_idle_feishu_triage_tabs
from claude_hub.services.task_verifier import resolve_profile, verify_plan
from claude_hub.services.workspace_identity import (
    InvalidLocalAgentCwdError,
    discover_workspace_member_paths,
    is_broad_parent_workspace_path,
    validate_local_agent_cwd_for_workspace,
)
from claude_hub.services.workspace_manager.readonly_completion import bulk_cleanup_review_tasks


def _git_env() -> dict[str, str]:
    return {
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
    }


def _init_git_repo(path: Path, filename: str = "README.md", content: str = "hello\n") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    (path / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=path,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    return path


def _isolate_hub_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import importlib

    ws_mod = importlib.import_module("claude_hub.services.workspace_manager")
    ws_const = importlib.import_module("claude_hub.services.workspace_manager._constants")
    ws_persist = importlib.import_module("claude_hub.services.workspace_manager._persistence")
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
    ttyd_manager.processes.clear()
    ttyd_manager._tab_order.clear()
    return home


@pytest.fixture(autouse=True)
def _cleanup_isolated_hub_runtime() -> Iterator[None]:
    """Ensure mock tabs/sessions inserted by this module never leak into subsequent modules."""
    yield
    workspace_manager.workspaces.clear()
    workspace_manager.tasks.clear()
    workspace_manager.sessions.clear()
    workspace_manager.reports.clear()
    workspace_manager.task_mailbox._events.clear()
    workspace_manager.task_mailbox._call_index.clear()
    workspace_manager.task_mailbox._next_seq.clear()
    ttyd_manager.processes.clear()
    ttyd_manager._tab_order.clear()


def _add_mock_tab(
    *,
    tab_id: str,
    name: str,
    cwd: str,
    created_at: datetime,
    last_viewed_at: datetime | None = None,
    archived: bool = False,
    workspace_id: str | None = None,
    workspace_name: str | None = None,
    workspace_role: WorkspaceSessionRole | None = None,
    managed_session_id: str | None = None,
    parent_tab_id: str | None = None,
    subagent_id: str | None = None,
) -> object:
    from claude_hub.services.ttyd_manager import TTYDProcess

    proc = TTYDProcess(
        tab_id=tab_id,
        name=name,
        port=19000 + len(ttyd_manager.processes),
        cwd=cwd,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        workspace_id=workspace_id,
        workspace_name=workspace_name,
        workspace_role=workspace_role,
        managed_session_id=managed_session_id,
        parent_tab_id=parent_tab_id,
        subagent_id=subagent_id,
    )
    proc.created_at = created_at
    proc.last_viewed_at = last_viewed_at
    proc.archived = archived
    proc.archived_at = created_at if archived else None
    ttyd_manager.processes[tab_id] = proc
    ttyd_manager._tab_order.append(tab_id)
    return proc


# ---------------------------------------------------------------------------
# Module 2: multi-repo workspace identity, repos/* symlinks, parent-dir fix, 9->3 merge
# ---------------------------------------------------------------------------


def test_multi_repo_member_paths_and_repos_symlink_discovery(tmp_path: Path) -> None:
    umbrella_root = _init_git_repo(tmp_path / "umbrella_ws")
    alpha_main = _init_git_repo(tmp_path / "opt_repo_alpha")
    alpha_wt = tmp_path / "repo_alpha_wt"
    subprocess.run(
        ["git", "worktree", "add", str(alpha_wt), "-b", "feat/alpha"],
        cwd=alpha_main,
        check=True,
        capture_output=True,
    )
    beta_explicit = _init_git_repo(tmp_path / "opt_repo_beta")
    unrelated = _init_git_repo(tmp_path / "unrelated_repo")

    (umbrella_root / "repos").mkdir()
    (umbrella_root / "repos" / "repo_alpha").symlink_to(alpha_main, target_is_directory=True)

    discovered = discover_workspace_member_paths(umbrella_root, [str(beta_explicit)])
    assert alpha_main.resolve() in discovered
    assert beta_explicit.resolve() in discovered

    # Linked worktree of symlinked repos/repo_alpha is accepted and keeps its exact cwd.
    assert validate_local_agent_cwd_for_workspace(
        umbrella_root, alpha_wt, member_paths=[str(beta_explicit)]
    ) == str(alpha_wt.resolve())
    assert validate_local_agent_cwd_for_workspace(
        umbrella_root, beta_explicit, member_paths=[str(beta_explicit)]
    ) == str(beta_explicit.resolve())
    with pytest.raises(InvalidLocalAgentCwdError, match="different Git repository"):
        validate_local_agent_cwd_for_workspace(
            umbrella_root, unrelated, member_paths=[str(beta_explicit)]
        )


def test_broad_parent_home_workspace_does_not_absorb_subdirectories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    child_dir = fake_home / "claude_hub_workspace"
    child_dir.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    assert is_broad_parent_workspace_path(fake_home) is True
    ws_feishu = workspace_manager.create_workspace(
        WorkspaceCreate(name="Feishu /ai", path=str(fake_home))
    )
    # Exact home path matches, but child directory must NOT be swallowed.
    assert workspace_manager.find_workspace_for_local_path(fake_home) == ws_feishu
    assert workspace_manager.find_workspace_for_local_path(child_dir) is None
    with pytest.raises(InvalidLocalAgentCwdError, match="broad parent"):
        validate_local_agent_cwd_for_workspace(fake_home, child_dir)


@pytest.mark.asyncio
async def test_workspace_merge_dry_run_and_apply_preserves_cwds_and_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    umbrella_dir = _init_git_repo(tmp_path / "umbrella_ws")
    alpha_dir = _init_git_repo(tmp_path / "repo_alpha")
    beta_dir = _init_git_repo(tmp_path / "repo_beta")

    ws_target = workspace_manager.create_workspace(
        WorkspaceCreate(name="umbrella_ws", path=str(umbrella_dir))
    )
    ws_alpha = workspace_manager.create_workspace(
        WorkspaceCreate(name="repo_alpha", path=str(alpha_dir))
    )
    ws_beta = workspace_manager.create_workspace(
        WorkspaceCreate(name="repo_beta", path=str(beta_dir))
    )

    now = datetime.now(timezone.utc)
    task_alpha = WorkspaceTask(
        id="task-alpha-1",
        workspace_id=ws_alpha.id,
        title="Optimize kernel",
        prompt="profile",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.DONE,
        cwd=None,
        created_at=now,
        updated_at=now,
    )
    task_beta = WorkspaceTask(
        id="task-beta-1",
        workspace_id=ws_beta.id,
        title="Fix scheduler",
        prompt="fix",
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        cwd=str(beta_dir),
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[task_alpha.id] = task_alpha
    workspace_manager.tasks[task_beta.id] = task_beta

    sess_alpha = ManagedSession(
        id="alpha-agent-1",
        workspace_id=ws_alpha.id,
        tab_id="tab-alpha-1",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="alpha runner",
        workspace_path=str(alpha_dir),
        tmux_session="",
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[sess_alpha.id] = sess_alpha
    _add_mock_tab(
        tab_id="tab-alpha-1",
        name="alpha runner",
        cwd=str(alpha_dir),
        created_at=now,
        workspace_id=ws_alpha.id,
        workspace_name=ws_alpha.name,
        workspace_role=WorkspaceSessionRole.ORCHESTRATOR,
        managed_session_id=sess_alpha.id,
    )
    src_store = AgentStreamStore(ws_alpha.id, sess_alpha.id)
    await src_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            created_at=now,
            type=AgentStreamEventType.TURN_STARTED,
            session_id=sess_alpha.id,
            tab_id="tab-alpha-1",
            agent_type=AgentType.CLAUDE,
            turn_id="t1",
            payload={"summary": "kernel benchmark"},
        )
    )
    workspace_manager._save_state()

    # Dry run does not mutate anything.
    dry = await workspace_manager.merge_workspaces(
        [ws_alpha.id, ws_beta.id], ws_target.id, dry_run=True
    )
    assert dry.dry_run is True
    assert dry.applied is False
    assert dry.total_tasks == 2
    assert dry.total_sessions == 1
    assert dry.total_streams == 1
    assert ws_alpha.id in workspace_manager.workspaces
    assert ws_beta.id in workspace_manager.workspaces

    # Apply merges cleanly while keeping per-repo cwd isolation and stream history.
    applied = await workspace_manager.merge_workspaces(
        [ws_alpha.id, ws_beta.id], ws_target.id, dry_run=False
    )
    assert applied.applied is True
    assert ws_alpha.id not in workspace_manager.workspaces
    assert ws_beta.id not in workspace_manager.workspaces
    merged_target = workspace_manager.workspaces[ws_target.id]
    assert str(alpha_dir.resolve()) in merged_target.member_paths
    assert str(beta_dir.resolve()) in merged_target.member_paths

    # Task that originally had cwd=None inherits source repo path (not target path).
    assert workspace_manager.tasks[task_alpha.id].workspace_id == ws_target.id
    assert workspace_manager.tasks[task_alpha.id].cwd == str(alpha_dir.resolve())
    assert workspace_manager.tasks[task_beta.id].cwd == str(beta_dir.resolve())
    assert workspace_manager.sessions[sess_alpha.id].workspace_id == ws_target.id
    assert workspace_manager.sessions[sess_alpha.id].workspace_path == str(alpha_dir.resolve())
    assert ttyd_manager.processes["tab-alpha-1"].workspace_id == ws_target.id

    # Stream history is readable under target workspace namespace.
    dst_store = AgentStreamStore(ws_target.id, sess_alpha.id)
    page = await dst_store.read_conversation_tail(limit=10)
    assert any(ev.payload.get("summary") == "kernel benchmark" for ev in page.events)
    assert workspace_manager.find_workspace_for_local_path(alpha_dir) == merged_target


# ---------------------------------------------------------------------------
# Module 1: Feishu /ai 2h auto-archive + display attribution + bulk archive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feishu_triage_auto_archive_respects_2h_threshold_and_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    now = datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc)
    cwd = str(tmp_path)

    _add_mock_tab(
        tab_id="feishu-old",
        name="Feishu /ai · abc123",
        cwd=cwd,
        created_at=now - timedelta(hours=3),
        last_viewed_at=now - timedelta(hours=3),
    )
    _add_mock_tab(
        tab_id="feishu-pinned",
        name="Feishu /ai · pinned",
        cwd=cwd,
        created_at=now - timedelta(hours=5),
        last_viewed_at=now - timedelta(hours=5),
    )
    _add_mock_tab(
        tab_id="feishu-fresh",
        name="Feishu realtime triage: 99999",
        cwd=cwd,
        created_at=now - timedelta(minutes=30),
        last_viewed_at=now - timedelta(minutes=30),
    )
    _add_mock_tab(
        tab_id="manual-old",
        name="Manual chat",
        cwd=cwd,
        created_at=now - timedelta(hours=6),
    )
    chat_sidebar_preferences.get_store().set_pinned("local", "feishu-pinned", True)

    async def fake_archive(tab_id: str) -> object:
        proc = ttyd_manager.processes[tab_id]
        proc.archived = True
        proc.archived_at = now
        return proc.to_schema()

    monkeypatch.setattr(ttyd_manager, "archive_tab", fake_archive)

    res = await sweep_idle_feishu_triage_tabs(now=now, idle_hours=2.0, dry_run=False)
    assert res["tab_ids"] == ["feishu-old"]
    assert res["archived_count"] == 1
    assert ttyd_manager.processes["feishu-old"].archived is True
    assert ttyd_manager.processes["feishu-pinned"].archived is False
    assert ttyd_manager.processes["feishu-fresh"].archived is False
    assert ttyd_manager.processes["manual-old"].archived is False


# ---------------------------------------------------------------------------
# Module 3: Cmd+K global search API over storage.sqlite3
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_k_search_returns_active_dormant_archived_chats_tasks_and_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "umbrella_ws")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="umbrella_ws", path=str(repo)))
    now = datetime.now(timezone.utc)

    _add_mock_tab(
        tab_id="chat-hot",
        name="release-101 mix hybrid",
        cwd=str(repo),
        created_at=now - timedelta(hours=2),
        last_viewed_at=now - timedelta(hours=1),
    )
    _add_mock_tab(
        tab_id="chat-dormant",
        name="release-101 old investigation",
        cwd=str(repo),
        created_at=now - timedelta(hours=96),
        last_viewed_at=now - timedelta(hours=80),
    )
    _add_mock_tab(
        tab_id="chat-archived",
        name="release-101 archived session",
        cwd=str(repo),
        created_at=now - timedelta(days=10),
        archived=True,
    )
    _add_mock_tab(
        tab_id="chat-orch",
        name="查找基准验证任务 1042",
        cwd=str(repo),
        created_at=now - timedelta(hours=1),
        workspace_id=ws.id,
        workspace_name=ws.name,
        workspace_role=WorkspaceSessionRole.ORCHESTRATOR,
        managed_session_id="umbrella-agent-9",
    )

    task = WorkspaceTask(
        id="task-rel-101-mr",
        workspace_id=ws.id,
        title="release-101 hybrid MR fix",
        prompt="check https://git.example.com/team/repo-beta/merge_requests/4552",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        worktree_branch="feat/release-101-hybrid",
        review_completed_at=now,
        human_acceptance_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[task.id] = task

    client = TestClient(app)
    r = client.get("/api/search", params={"q": "release-101", "include_archived": "true"})
    assert r.status_code == 200
    results = r.json()["results"]
    by_id = {item["id"]: item for item in results}
    assert by_id["chat-hot"]["status"] == "active"
    assert by_id["chat-hot"]["workspace_name"] == "umbrella_ws"
    assert by_id["chat-dormant"]["status"] == "dormant"
    assert by_id["chat-archived"]["status"] == "archived"
    assert by_id["task-rel-101-mr"]["status"] == "pending_approval"
    assert any(item["kind"] == "link" and "4552" in item["url"] for item in results)

    # Managed orchestrator chat is also searchable.
    r2 = client.get("/api/search", params={"q": "基准验证"})
    assert r2.status_code == 200
    assert any(item["id"] == "chat-orch" for item in r2.json()["results"])

    # GET /api/tabs attaches display_workspace_id without hijacking workspace_id.
    tabs_resp = client.get(
        "/api/tabs", params={"include_internal": "false", "include_subagents": "false"}
    )
    assert tabs_resp.status_code == 200
    manual_tabs = tabs_resp.json()
    assert all(t["workspace_id"] is None and t["workspace_role"] is None for t in manual_tabs)
    hot_tab = next(t for t in manual_tabs if t["id"] == "chat-hot")
    assert hot_tab["display_workspace_id"] == ws.id
    assert hot_tab["display_workspace_name"] == "umbrella_ws"


# ---------------------------------------------------------------------------
# Module 4: Readonly auto-done, bulk cleanup, in-chat background dispatch, sub-repo verifier
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_readonly_task_auto_completes_on_review_passed_while_code_task_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    now = workspace_manager._runtime_now()

    # Readonly task with zero code changes -> auto-transitions to DONE on REVIEW_PASSED!
    ro_task = WorkspaceTask(
        id="task-ro-1",
        workspace_id=ws.id,
        title="只读调研 EVO 架构并交付飞书文档",
        prompt="inspect only",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        recipe=WorkspaceTaskRecipe.STANDARD,
        status=WorkspaceTaskStatus.REVIEW,
        review_cycle=1,
        review_attempts=1,
        review_session_id="repo-reviewer-1",
        review_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    reviewer = ManagedSession(
        id="repo-reviewer-1",
        workspace_id=ws.id,
        tab_id="tab-rev-1",
        role=WorkspaceSessionRole.REVIEWER,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="reviewer",
        workspace_path=str(repo),
        tmux_session="",
        ephemeral=False,
        task_id=ro_task.id,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[ro_task.id] = ro_task
    workspace_manager.sessions[reviewer.id] = reviewer
    workspace_manager._save_state()

    await workspace_manager.create_report(
        reviewer.id,
        AgentReportCreate(
            task_id=ro_task.id,
            state=AgentReportState.REVIEW_PASSED,
            message="All doc checks passed.",
            call_id="ro-review-pass-1",
        ),
    )
    assert workspace_manager.tasks[ro_task.id].status == WorkspaceTaskStatus.DONE
    assert workspace_manager.tasks[ro_task.id].closed_reason == "auto_accepted_on_review_pass"
    assert workspace_manager.tasks[ro_task.id].human_acceptance_requested_at is None

    # Code-change task with an unmerged feature worktree -> MUST stay in REVIEW awaiting human acceptance!
    code_wt = tmp_path / "wt-code-1"
    subprocess.run(
        ["git", "worktree", "add", str(code_wt), "-b", "feat/code-1", "main"],
        cwd=repo,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    (code_wt / "scheduler.py").write_text("FIXED = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "scheduler.py"], cwd=code_wt, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "fix: scheduler"],
        cwd=code_wt,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    code_task = WorkspaceTask(
        id="task-code-1",
        workspace_id=ws.id,
        title="只读排查并修复 scheduler bug",
        prompt="fix bug",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        auto_worktree=True,
        worktree_path=str(code_wt),
        worktree_branch="feat/code-1",
        status=WorkspaceTaskStatus.REVIEW,
        review_cycle=1,
        review_attempts=1,
        review_session_id=reviewer.id,
        review_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    reviewer.task_id = code_task.id
    workspace_manager.tasks[code_task.id] = code_task
    workspace_manager.reports["worker-rep-code"] = AgentReport(
        id="worker-rep-code",
        workspace_id=ws.id,
        task_id=code_task.id,
        session_id="worker-1",
        state=AgentReportState.COMPLETED,
        message="Fixed bug",
        changed_files=["backend/scheduler.py"],
        review_cycle=1,
        created_at=now,
    )
    workspace_manager._save_state()

    await workspace_manager.create_report(
        reviewer.id,
        AgentReportCreate(
            task_id=code_task.id,
            state=AgentReportState.REVIEW_PASSED,
            message="Code looks good.",
            call_id="code-review-pass-1",
        ),
    )
    assert workspace_manager.tasks[code_task.id].status == WorkspaceTaskStatus.REVIEW
    assert workspace_manager.tasks[code_task.id].human_acceptance_requested_at is not None


@pytest.mark.asyncio
async def test_bulk_cleanup_review_and_in_chat_background_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="repo", path=str(repo)))
    now = workspace_manager._runtime_now()

    stale_task = WorkspaceTask(
        id="task-stale",
        workspace_id=ws.id,
        title="Old code change",
        prompt="old",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        review_completed_at=now - timedelta(hours=100),
        created_at=now - timedelta(hours=120),
        updated_at=now - timedelta(hours=100),
    )
    fresh_code = WorkspaceTask(
        id="task-fresh",
        workspace_id=ws.id,
        title="Implement new feature",
        prompt="new",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        review_completed_at=now - timedelta(hours=2),
        created_at=now - timedelta(hours=3),
        updated_at=now - timedelta(hours=2),
    )
    workspace_manager.tasks[stale_task.id] = stale_task
    workspace_manager.tasks[fresh_code.id] = fresh_code
    workspace_manager.reports["r-fresh"] = AgentReport(
        id="r-fresh",
        workspace_id=ws.id,
        task_id=fresh_code.id,
        session_id="w1",
        state=AgentReportState.COMPLETED,
        message="done",
        changed_files=["src/main.py"],
        created_at=now - timedelta(hours=2),
    )

    dry = await bulk_cleanup_review_tasks(workspace_manager, workspace_id=ws.id, dry_run=True)
    assert dry["matched_count"] == 1
    assert dry["closed_count"] == 0
    assert dry["items"][0]["id"] == "task-stale"

    applied = await bulk_cleanup_review_tasks(workspace_manager, workspace_id=ws.id, dry_run=False)
    assert applied["closed_count"] == 1
    assert workspace_manager.tasks["task-stale"].status == WorkspaceTaskStatus.DONE
    assert workspace_manager.tasks["task-fresh"].status == WorkspaceTaskStatus.REVIEW

    # In-chat one-click dispatch carries chat context and cwd cleanly.
    _add_mock_tab(
        tab_id="chat-bg-1",
        name="Investigate latency",
        cwd=str(repo),
        created_at=now,
    )
    tab_store = AgentStreamStore("terminal-tabs", "terminal-tab-chat-bg-1")
    await tab_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            created_at=now,
            type=AgentStreamEventType.TURN_STARTED,
            session_id="terminal-tab-chat-bg-1",
            tab_id="chat-bg-1",
            agent_type=AgentType.CLAUDE,
            turn_id="u1",
            payload={"summary": "Please inspect p99 spike"},
        )
    )
    client = TestClient(app)
    resp = client.post(
        "/api/tabs/chat-bg-1/dispatch-background",
        json={"prompt": "Run full profiling in background"},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["workspace_id"] == ws.id
    assert "p99 spike" in body["task"]["prompt"]
    assert body["task"]["source"] == {"kind": "chat", "tab_id": "chat-bg-1", "agent_id": None}

    bg_list = client.get("/api/tabs/chat-bg-1/background-tasks")
    assert bg_list.status_code == 200
    assert len(bg_list.json()) == 1
    assert bg_list.json()[0]["id"] == body["task"]["id"]
    assert bg_list.json()[0]["execution_control"] == "workspace"
    assert bg_list.json()[0]["pending_approval"] is False


@pytest.mark.asyncio
async def test_subrepo_task_verifier_prefers_worktree_primary_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_root = _init_git_repo(tmp_path / "umbrella_ws")
    sub_repo = _init_git_repo(tmp_path / "repo_alpha")
    sub_wt = tmp_path / "repo_alpha_wt"
    subprocess.run(
        ["git", "worktree", "add", str(sub_wt), "-b", "feat/check"],
        cwd=sub_repo,
        check=True,
        capture_output=True,
    )
    profiles = {
        str(ws_root.resolve()): {"default": {"L0": {"argv": ["false"]}}},
        str(sub_repo.resolve()): {
            "default": {
                "L0": {"argv": ["python3", "-c", "print('subrepo-l0-ok')"]},
                "L1": {"argv": ["python3", "-c", "print('subrepo-l1-ok')"]},
            }
        },
    }
    monkeypatch.setenv("CLAUDE_HUB_VERIFIER_PROFILES", json.dumps(profiles))

    plan = resolve_profile(str(ws_root), str(sub_wt))
    assert plan is not None
    results = await verify_plan(plan, str(sub_wt))
    assert len(results) == 2
    assert all(item.passed for item in results)
    assert "subrepo-l0-ok" in results[0].output
    assert results[0].cwd == str(sub_wt)


@pytest.mark.asyncio
async def test_merge_rejects_working_sessions_detaches_tailers_migrates_cursors_and_ensure_reuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.models import ScheduledTask, ScheduledTaskKind, WorkspaceEnsure
    from claude_hub.services.agent_stream.tailer import (
        _DELETION_FENCED_SESSION_IDS,
        _TAILER_MANAGERS,
    )
    from claude_hub.services.local_storage import read_document, write_document

    _isolate_hub_runtime(tmp_path, monkeypatch)
    umbrella_dir = tmp_path / "umbrella_ws"
    umbrella_dir.mkdir()
    alpha_dir = _init_git_repo(tmp_path / "repo_alpha")

    ws_target = workspace_manager.create_workspace(
        WorkspaceCreate(name="umbrella_ws", path=str(umbrella_dir))
    )
    ws_alpha = workspace_manager.create_workspace(
        WorkspaceCreate(name="repo_alpha", path=str(alpha_dir))
    )
    now = datetime.now(timezone.utc)
    sess = ManagedSession(
        id="alpha-live-1",
        workspace_id=ws_alpha.id,
        tab_id="tab-alpha-live-1",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        title="active alpha",
        workspace_path=str(alpha_dir),
        tmux_session="",
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[sess.id] = sess
    workspace_manager._save_state()

    # 1) Reject merge --apply while a source session is actively working.
    with pytest.raises(ValueError, match="actively working"):
        await workspace_manager.merge_workspaces([ws_alpha.id], ws_target.id, dry_run=False)
    assert ws_alpha.id in workspace_manager.workspaces

    # 2) Once idle, attach a live TailerManager stub, SQLite cursor doc, disk sidecar, and scheduled task.
    workspace_manager.sessions[sess.id] = sess.model_copy(
        update={"status": ManagedSessionStatus.IDLE}
    )
    forgotten: list[str] = []

    class _FakeTailerManager:
        def get_tailer(self, _sid: str) -> Any:
            return None

        async def forget_session(self, sid: str) -> bool:
            forgotten.append(sid)
            return True

    fake_mgr = _FakeTailerManager()
    _TAILER_MANAGERS.add(fake_mgr)  # type: ignore[arg-type]
    try:
        src_store = AgentStreamStore(ws_alpha.id, sess.id)
        write_document(src_store.cursor_path, {"offset": 42, "inode": 99})
        src_sidecar = src_store.path.with_suffix(".maso-delivery.json")
        src_sidecar.parent.mkdir(parents=True, exist_ok=True)
        src_sidecar.write_text('{"call_id":"c1"}', encoding="utf-8")

        sched = ScheduledTask(
            id="sched-alpha-1",
            name="nightly bench",
            kind=ScheduledTaskKind.HUB_TASK,
            interval_seconds=3600,
            workspace_id=ws_alpha.id,
            message="run bench",
            created_at=now,
            updated_at=now,
        )
        workspace_manager.scheduled_tasks[sched.id] = sched
        workspace_manager._save_state()

        applied = await workspace_manager.merge_workspaces(
            [ws_alpha.id], ws_target.id, dry_run=False
        )
        assert applied.applied is True
        assert sess.id in forgotten
        assert sess.id not in _DELETION_FENCED_SESSION_IDS

        # Cursor document & on-disk delivery sidecar survived retire_namespace under target workspace.
        dst_store = AgentStreamStore(ws_target.id, sess.id)
        assert read_document(dst_store.cursor_path) == {"offset": 42, "inode": 99}
        dst_sidecar = dst_store.path.with_suffix(".maso-delivery.json")
        assert dst_sidecar.exists()
        assert json.loads(dst_sidecar.read_text(encoding="utf-8")) == {"call_id": "c1"}
        assert workspace_manager.scheduled_tasks[sched.id].workspace_id == ws_target.id

        # ensure_workspace on the merged sub-repo (and a linked worktree) reuses ws_target without re-creating.
        ensured = workspace_manager.ensure_workspace(
            WorkspaceEnsure(path=str(alpha_dir), create_if_missing=True)
        )
        assert ensured.id == ws_target.id
        assert len(workspace_manager.workspaces) == 1
    finally:
        _TAILER_MANAGERS.discard(fake_mgr)  # type: ignore[arg-type]


def test_cli_resolve_workspace_id_ranks_primary_above_repos_symlink(tmp_path: Path) -> None:
    import click

    from claude_hub.cli.commands.common import resolve_workspace_id

    umbrella_dir = tmp_path / "umbrella_ws"
    (umbrella_dir / "repos").mkdir(parents=True)
    alpha_dir = _init_git_repo(tmp_path / "repo_alpha")
    (umbrella_dir / "repos" / "repo_alpha").symlink_to(alpha_dir)

    class _FakeClient:
        def __init__(self, items: list[dict[str, Any]]) -> None:
            self._items = items

        def list_workspaces(self) -> list[dict[str, Any]]:
            return list(self._items)

    # Before merge: both standalone repo_alpha (primary rank 0) and umbrella_ws (repos/* rank 2) match;
    # primary standalone workspace wins deterministically without raising Ambiguous error.
    pre_merge = _FakeClient(
        [
            {
                "id": "ws-umbrella",
                "name": "umbrella_ws",
                "path": str(umbrella_dir),
                "target": "local",
            },
            {"id": "ws-alpha", "name": "repo_alpha", "path": str(alpha_dir), "target": "local"},
        ]
    )
    assert resolve_workspace_id(pre_merge, None, cwd=str(alpha_dir)) == "ws-alpha"

    # After merge: only umbrella_ws remains (with member_paths / repos/*) -> resolves to ws-umbrella.
    post_merge = _FakeClient(
        [
            {
                "id": "ws-umbrella",
                "name": "umbrella_ws",
                "path": str(umbrella_dir),
                "member_paths": [str(alpha_dir)],
                "target": "local",
            }
        ]
    )
    assert resolve_workspace_id(post_merge, None, cwd=str(alpha_dir)) == "ws-umbrella"

    # Equal-rank primary tie (e.g. local + remote for same repo) still fails closed.
    tied = _FakeClient(
        [
            {"id": "ws-local", "name": "alpha", "path": str(alpha_dir), "target": "local"},
            {"id": "ws-remote", "name": "alpha-r", "path": str(alpha_dir), "target": "remote"},
        ]
    )
    with pytest.raises(click.ClickException, match="Multiple Hub Workspaces match"):
        resolve_workspace_id(tied, None, cwd=str(alpha_dir))


@pytest.mark.asyncio
async def test_readonly_auto_complete_ignores_shared_untracked_releases_slot_and_bulk_skips_unreviewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "shared_evo")
    # Pre-existing untracked scratch directory with extensionless file inside shared primary checkout.
    scratch = repo / ".agent_tmp"
    scratch.mkdir()
    (scratch / "scratch_blob").write_text("temp", encoding="utf-8")

    ws = workspace_manager.create_workspace(WorkspaceCreate(name="shared_evo", path=str(repo)))
    now = workspace_manager._runtime_now()

    worker = ManagedSession(
        id="shared-worker-1",
        workspace_id=ws.id,
        tab_id="tab-worker-1",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        title="persistent worker",
        workspace_path=str(repo),
        tmux_session="",
        ephemeral=False,
        task_id="task-ro-shared",
        current_task_id="task-ro-shared",
        created_at=now,
        updated_at=now,
    )
    reviewer = ManagedSession(
        id="shared-reviewer-1",
        workspace_id=ws.id,
        tab_id="tab-reviewer-1",
        role=WorkspaceSessionRole.REVIEWER,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="reviewer",
        workspace_path=str(repo),
        tmux_session="",
        ephemeral=False,
        task_id="task-ro-shared",
        created_at=now,
        updated_at=now,
    )
    ro_task = WorkspaceTask(
        id="task-ro-shared",
        workspace_id=ws.id,
        title="只读调研并输出排查结论",
        prompt="investigate",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        session_id=worker.id,
        review_session_id=reviewer.id,
        review_cycle=1,
        review_attempts=1,
        review_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.sessions[worker.id] = worker
    workspace_manager.sessions[reviewer.id] = reviewer
    workspace_manager.tasks[ro_task.id] = ro_task
    workspace_manager._save_state()

    dispatched: list[str] = []

    async def fake_dispatch(ws_id: str) -> None:
        dispatched.append(ws_id)

    monkeypatch.setattr(workspace_manager, "dispatch_workspace", fake_dispatch)

    await workspace_manager.create_report(
        reviewer.id,
        AgentReportCreate(
            task_id=ro_task.id,
            state=AgentReportState.REVIEW_PASSED,
            message="Readonly investigation verified.",
            call_id="ro-shared-pass-1",
        ),
    )
    assert workspace_manager.tasks[ro_task.id].status == WorkspaceTaskStatus.DONE
    # Non-ephemeral busy worker slot was properly released and workspace dispatch was kicked.
    assert workspace_manager.sessions[worker.id].current_task_id is None
    assert workspace_manager.sessions[worker.id].status == ManagedSessionStatus.IDLE
    assert ws.id in dispatched
    # Archived task record written on disk.
    records = list(workspace_manager._workspace_task_records_dir(ws.id).glob(f"*{ro_task.id}.json"))
    assert len(records) == 1

    # Bulk cleanup must NOT close an in-flight unreviewed read-only task (review_completed_at=None).
    unreviewed_ro = WorkspaceTask(
        id="task-ro-inflight",
        workspace_id=ws.id,
        title="只读排查正在盲审中",
        prompt="in flight",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        review_requested_at=now,
        review_completed_at=None,
        review_skipped_at=None,
        created_at=now,
        updated_at=now,
    )
    reviewed_ro = WorkspaceTask(
        id="task-ro-reviewed",
        workspace_id=ws.id,
        title="只读调研已过审",
        prompt="reviewed",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        review_completed_at=now,
        created_at=now,
        updated_at=now,
    )
    workspace_manager.tasks[unreviewed_ro.id] = unreviewed_ro
    workspace_manager.tasks[reviewed_ro.id] = reviewed_ro

    res = await bulk_cleanup_review_tasks(workspace_manager, workspace_id=ws.id, dry_run=False)
    assert [item["id"] for item in res["items"]] == ["task-ro-reviewed"]
    assert workspace_manager.tasks["task-ro-inflight"].status == WorkspaceTaskStatus.REVIEW
    assert workspace_manager.tasks["task-ro-reviewed"].status == WorkspaceTaskStatus.DONE


@pytest.mark.asyncio
async def test_workspace_merge_clears_auto_worktree_when_backfilling_cwd_and_preserves_same_root_and_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.models import StartTaskRequest, WorkspaceTaskUpdate

    _isolate_hub_runtime(tmp_path, monkeypatch)
    umbrella_dir = _init_git_repo(tmp_path / "umbrella_ws")
    alpha_dir = _init_git_repo(tmp_path / "repo_alpha")
    alpha_wt = tmp_path / "repo_alpha_wt"
    subprocess.run(
        ["git", "worktree", "add", str(alpha_wt), "-b", "feat/merge-wt"],
        cwd=alpha_dir,
        check=True,
        capture_output=True,
    )

    ws_target = workspace_manager.create_workspace(
        WorkspaceCreate(name="umbrella_ws", path=str(umbrella_dir))
    )
    ws_alpha = workspace_manager.create_workspace(
        WorkspaceCreate(name="repo_alpha", path=str(alpha_dir))
    )
    ws_dup_same = workspace_manager.create_workspace(
        WorkspaceCreate(name="umbrella_dup", path=str(umbrella_dir), allow_duplicate=True)
    )
    now = workspace_manager._runtime_now()

    # Unstarted task with auto_worktree=True and empty cwd/worktree_path from distinct repo.
    t_auto = WorkspaceTask(
        id="task-auto-backfill",
        workspace_id=ws_alpha.id,
        title="Unstarted auto worktree task",
        prompt="implement feature",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.TODO,
        cwd=None,
        worktree_path=None,
        auto_worktree=True,
        created_at=now,
        updated_at=now,
    )
    # Task already owning an auto-provisioned worktree keeps worktree_path and auto_worktree=True.
    t_with_wt = WorkspaceTask(
        id="task-existing-wt",
        workspace_id=ws_alpha.id,
        title="Task with existing worktree",
        prompt="continue in worktree",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.TODO,
        cwd=None,
        worktree_path=str(alpha_wt),
        auto_worktree=True,
        created_at=now,
        updated_at=now,
    )
    # Task with worktree_path but auto_worktree=False preserves worktree_path as explicit cwd.
    t_wt_no_auto = WorkspaceTask(
        id="task-wt-manual",
        workspace_id=ws_alpha.id,
        title="Task with manual worktree",
        prompt="continue manually",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.TODO,
        cwd=None,
        worktree_path=str(alpha_wt),
        auto_worktree=False,
        created_at=now,
        updated_at=now,
    )
    # Task from duplicate workspace with identical root keeps cwd=None and auto_worktree=True.
    t_same_root = WorkspaceTask(
        id="task-same-root",
        workspace_id=ws_dup_same.id,
        title="Duplicate same-root task",
        prompt="keep auto worktree",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.TODO,
        cwd=None,
        worktree_path=None,
        auto_worktree=True,
        created_at=now,
        updated_at=now,
    )
    for task_item in (t_auto, t_with_wt, t_wt_no_auto, t_same_root):
        workspace_manager.tasks[task_item.id] = task_item
    workspace_manager._save_state()

    applied = await workspace_manager.merge_workspaces(
        [ws_alpha.id, ws_dup_same.id], ws_target.id, dry_run=False
    )
    assert applied.applied is True
    merged_target = workspace_manager.workspaces[ws_target.id]

    migrated_auto = workspace_manager.tasks[t_auto.id]
    assert migrated_auto.workspace_id == ws_target.id
    assert migrated_auto.cwd == str(alpha_dir.resolve())
    assert migrated_auto.auto_worktree is False
    # Neither update_task nor start_task admission fails with cwd + auto_worktree conflict.
    updated = await workspace_manager.update_task(
        t_auto.id, WorkspaceTaskUpdate(title="Refined task title")
    )
    assert updated.title == "Refined task title"
    workspace_manager._validate_start_admission_inputs(
        merged_target, workspace_manager.tasks[t_auto.id], StartTaskRequest()
    )

    migrated_wt = workspace_manager.tasks[t_with_wt.id]
    assert migrated_wt.cwd is None
    assert migrated_wt.worktree_path == str(alpha_wt)
    assert migrated_wt.auto_worktree is True
    workspace_manager._validate_start_admission_inputs(
        merged_target, migrated_wt, StartTaskRequest()
    )

    migrated_wt_manual = workspace_manager.tasks[t_wt_no_auto.id]
    assert migrated_wt_manual.cwd == str(alpha_wt)
    assert migrated_wt_manual.auto_worktree is False
    workspace_manager._validate_start_admission_inputs(
        merged_target, migrated_wt_manual, StartTaskRequest()
    )

    migrated_same = workspace_manager.tasks[t_same_root.id]
    assert migrated_same.cwd is None
    assert migrated_same.auto_worktree is True
    workspace_manager._validate_start_admission_inputs(
        merged_target, migrated_same, StartTaskRequest()
    )


@pytest.mark.asyncio
async def test_workspace_merge_broad_parent_fails_closed_on_start_and_preserves_feedback_scan_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.models import FeedbackSummaryMode, StartTaskRequest, WorkspaceTaskUpdate
    from claude_hub.services.feedback_automation import (
        ChatCorrection,
        FeedbackAutomationState,
        FeedbackAutomationStore,
    )

    _isolate_hub_runtime(tmp_path, monkeypatch)
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    assert is_broad_parent_workspace_path(fake_home) is True

    umbrella_dir = _init_git_repo(fake_home / "umbrella_ws")
    ws_target = workspace_manager.create_workspace(
        WorkspaceCreate(name="umbrella_ws", path=str(umbrella_dir))
    )
    ws_broad = workspace_manager.create_workspace(
        WorkspaceCreate(name="Home Triage", path=str(fake_home))
    )
    now = workspace_manager._runtime_now()

    todo_broad = WorkspaceTask(
        id="task-broad-todo",
        workspace_id=ws_broad.id,
        title="Broad home todo task",
        prompt="investigate",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.TODO,
        cwd=None,
        worktree_path=None,
        auto_worktree=True,
        created_at=now,
        updated_at=now,
    )
    review_broad = WorkspaceTask(
        id="task-broad-review",
        workspace_id=ws_broad.id,
        title="Broad home review task",
        prompt="review",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        cwd=None,
        worktree_path=None,
        auto_worktree=False,
        created_at=now,
        updated_at=now,
    )
    done_broad = WorkspaceTask(
        id="task-broad-done",
        workspace_id=ws_broad.id,
        title="Broad home done task",
        prompt="done",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.DONE,
        cwd=None,
        worktree_path=None,
        auto_worktree=False,
        created_at=now,
        updated_at=now,
    )
    for task_item in (todo_broad, review_broad, done_broad):
        workspace_manager.tasks[task_item.id] = task_item
    workspace_manager._save_state()

    # Seed FeedbackAutomationStore state on target, plus source task_record and chat-correction.
    feedback_store = workspace_manager._feedback_store()
    state_root = feedback_store.state_root
    controls = FeedbackAutomationStore(state_root)
    target_records_dir = state_root / ws_target.id / "task_records"
    target_records_dir.mkdir(parents=True, exist_ok=True)
    target_record_path = target_records_dir / "2026-12-17T00-00-00-target-done.json"
    target_record_path.write_text(
        json.dumps(
            {
                "workspace_id": ws_target.id,
                "archived_at": now.isoformat(),
                "task": {"id": "target-done", "workspace_id": ws_target.id, "title": "Target task"},
                "reports": [{"state": "review_failed", "message": "failed once"}],
            }
        ),
        encoding="utf-8",
    )
    controls.save(
        ws_target.id,
        FeedbackAutomationState(
            initialized_at=now - timedelta(hours=1),
            scan_cursor=str(target_record_path),
        ),
    )

    src_records_dir = state_root / ws_broad.id / "task_records"
    src_records_dir.mkdir(parents=True, exist_ok=True)
    (src_records_dir / "2026-12-17T00-01-00-broad-done.json").write_text(
        json.dumps(
            {
                "workspace_id": ws_broad.id,
                "archived_at": now.isoformat(),
                "task": {"id": done_broad.id, "workspace_id": ws_broad.id, "title": "Broad done"},
                "reports": [{"state": "review_failed", "message": "old source failure"}],
            }
        ),
        encoding="utf-8",
    )

    corr_id = "chat-" + ("a" * 24)
    src_corr_dir = state_root / ws_broad.id / "feedback" / "chat-corrections"
    src_corr_dir.mkdir(parents=True, exist_ok=True)
    (src_corr_dir / f"{corr_id}.json").write_text(
        ChatCorrection(
            id=corr_id,
            workspace_id=ws_broad.id,
            tab_id="tab-1",
            turn_id="turn-1",
            message_id="turn-1:user",
            stream_sequence=3,
            quote="Always run verification first",
            source_sha256="0" * 64,
            created_at=now - timedelta(hours=2),
        ).model_dump_json(),
        encoding="utf-8",
    )

    # Dry-run warns about broad parent omission and fail-closed cwd preservation.
    dry = await workspace_manager.merge_workspaces([ws_broad.id], ws_target.id, dry_run=True)
    assert any("broad parent path" in w and "fail closed" in w for w in dry.warnings)

    applied = await workspace_manager.merge_workspaces([ws_broad.id], ws_target.id, dry_run=False)
    assert applied.applied is True
    merged_target = workspace_manager.workspaces[ws_target.id]
    assert str(fake_home.resolve()) not in merged_target.member_paths

    # Every migrated broad-parent task preserves fake_home cwd and auto_worktree=False.
    for tid in (todo_broad.id, review_broad.id, done_broad.id):
        migrated = workspace_manager.tasks[tid]
        assert migrated.workspace_id == ws_target.id
        assert migrated.cwd == str(fake_home.resolve())
        assert migrated.auto_worktree is False

    # Starting without explicit repo cwd FAILS CLOSED instead of silently executing in target.path.
    with pytest.raises(ValueError, match="different Git repository|workspace Git repository"):
        workspace_manager._validate_start_admission_inputs(
            merged_target, workspace_manager.tasks[todo_broad.id], StartTaskRequest()
        )
    # Explicitly overriding cwd to a valid repo under target succeeds.
    workspace_manager._validate_start_admission_inputs(
        merged_target,
        workspace_manager.tasks[todo_broad.id],
        StartTaskRequest(cwd=str(umbrella_dir)),
    )
    # Historical REVIEW tasks can still be accepted/closed cleanly without cwd validation error.
    closed = await workspace_manager.update_task(
        review_broad.id, WorkspaceTaskUpdate(status=WorkspaceTaskStatus.DONE)
    )
    assert closed.status == WorkspaceTaskStatus.DONE

    # FeedbackAutomationStore: migrated chat-correction is valid under target, target's valid
    # scan_cursor stays intact, and prepare_summary_input runs cleanly without re-summarizing
    # historical source task_records.
    migrated_corr = controls.correction(ws_target.id, corr_id)
    assert migrated_corr.workspace_id == ws_target.id
    auto_state = controls.state(ws_target.id, now)
    assert auto_state.scan_cursor == str(target_record_path)
    summary = feedback_store.prepare_summary_input(
        ws_target.id,
        target_records_dir,
        mode=FeedbackSummaryMode.INCREMENTAL,
        limit=5,
        force=False,
        now=now,
        automatic_since=auto_state.initialized_at,
        automatic_cursor=auto_state.scan_cursor,
    )
    assert done_broad.id not in summary["input_record_ids"]
    assert summary["_scan_cursor"].startswith(str(state_root / ws_target.id))

    # If target's scan_cursor ever referenced a retired source workspace path, merge resets it.
    ws_other = workspace_manager.create_workspace(
        WorkspaceCreate(name="repo_other", path=str(_init_git_repo(tmp_path / "repo_other")))
    )
    controls.save(
        ws_target.id,
        FeedbackAutomationState(
            initialized_at=now - timedelta(hours=1),
            scan_cursor=str(state_root / ws_other.id / "task_records" / "stale.json"),
        ),
    )
    await workspace_manager.merge_workspaces([ws_other.id], ws_target.id, dry_run=False)
    assert controls.state(ws_target.id, now).scan_cursor == ""


@pytest.mark.asyncio
async def test_bulk_cleanup_review_batches_persistence_and_isolates_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """30+ review tasks should batch task/session/tab saves without rewriting other workspaces."""
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo_target = _init_git_repo(tmp_path / "repo_target")
    repo_other = _init_git_repo(tmp_path / "repo_other")

    # Create a merged feature branch and then remove its worktree directory to verify
    # _resolve_existing_repo_path falls back to ws.path when task.worktree_path is gone.
    subprocess.run(
        ["git", "checkout", "-b", "feat/merged-branch"],
        cwd=repo_target,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    (repo_target / "merged.txt").write_text("merged\n", encoding="utf-8")
    subprocess.run(["git", "add", "merged.txt"], cwd=repo_target, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: merged"],
        cwd=repo_target,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        ["git", "checkout", "main"],
        cwd=repo_target,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        ["git", "merge", "--no-ff", "feat/merged-branch", "-m", "Merge feat/merged-branch"],
        cwd=repo_target,
        check=True,
        capture_output=True,
        env=_git_env(),
    )

    ws_target = workspace_manager.create_workspace(
        WorkspaceCreate(name="target", path=str(repo_target))
    )
    ws_other = workspace_manager.create_workspace(
        WorkspaceCreate(name="other", path=str(repo_other))
    )
    now = workspace_manager._runtime_now()

    total_tasks = 32
    for idx in range(total_tasks):
        tid = f"task-batch-{idx:02d}"
        sid = f"sess-batch-{idx:02d}"
        tab_id = f"tab-batch-{idx:02d}"
        _add_mock_tab(
            tab_id=tab_id,
            name=f"Worker {idx}",
            cwd=str(repo_target),
            created_at=now - timedelta(hours=100),
            workspace_id=ws_target.id,
            workspace_name=ws_target.name,
            workspace_role=WorkspaceSessionRole.WORKER,
            managed_session_id=sid,
        )
        workspace_manager.sessions[sid] = ManagedSession(
            id=sid,
            workspace_id=ws_target.id,
            title=f"Worker {idx}",
            role=WorkspaceSessionRole.WORKER,
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            tab_id=tab_id,
            tmux_session=f"tmux-{tab_id}",
            workspace_path=str(repo_target),
            ephemeral=True,
            current_task_id=tid,
            status=ManagedSessionStatus.IDLE,
            created_at=now - timedelta(hours=100),
            updated_at=now - timedelta(hours=100),
        )
        is_merged_case = idx < 6
        is_readonly_case = 6 <= idx < 16
        workspace_manager.tasks[tid] = WorkspaceTask(
            id=tid,
            workspace_id=ws_target.id,
            title=f"Readonly audit {idx}" if is_readonly_case else f"Review task {idx}",
            prompt="test",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            status=WorkspaceTaskStatus.REVIEW,
            session_id=sid,
            worktree_branch=(
                "feat/merged-branch"
                if is_merged_case
                else (None if is_readonly_case else f"feat/unmerged-{idx}")
            ),
            worktree_path=str(tmp_path / f"deleted_wt_{idx}") if is_merged_case else None,
            review_completed_at=(
                now - timedelta(hours=4)
                if (is_merged_case or is_readonly_case)
                else now - timedelta(hours=96)
            ),
            created_at=now - timedelta(hours=100),
            updated_at=now - timedelta(hours=96),
        )
        workspace_manager.reports[f"rep-{idx:02d}"] = AgentReport(
            id=f"rep-{idx:02d}",
            workspace_id=ws_target.id,
            task_id=tid,
            session_id=sid,
            state=AgentReportState.COMPLETED,
            message="done",
            changed_files=[] if is_readonly_case else ["src/app.py"],
            created_at=now - timedelta(hours=96),
        )

    workspace_manager._save_state()

    full_save_calls = 0
    ws_save_calls: list[str] = []
    tab_save_calls = 0
    orig_full_save = workspace_manager._save_state
    orig_ws_save = workspace_manager._save_workspace_state
    orig_tab_save = ttyd_manager._save_state

    def _spy_full_save() -> None:
        nonlocal full_save_calls
        full_save_calls += 1
        orig_full_save()

    def _spy_ws_save(wid: str) -> None:
        ws_save_calls.append(wid)
        orig_ws_save(wid)

    def _spy_tab_save() -> None:
        nonlocal tab_save_calls
        tab_save_calls += 1
        orig_tab_save()

    monkeypatch.setattr(workspace_manager, "_save_state", _spy_full_save)
    monkeypatch.setattr(workspace_manager, "_save_workspace_state", _spy_ws_save)
    monkeypatch.setattr(ttyd_manager, "_save_state", _spy_tab_save)

    res = await bulk_cleanup_review_tasks(
        workspace_manager,
        workspace_id=ws_target.id,
        older_than_hours=72.0,
        dry_run=False,
    )
    assert res["matched_count"] == total_tasks
    assert res["closed_count"] == total_tasks
    assert full_save_calls == 0
    assert ws_other.id not in ws_save_calls
    assert len(ws_save_calls) <= 2
    assert set(ws_save_calls) == {ws_target.id}
    assert tab_save_calls == 1

    for idx in range(total_tasks):
        task_after = workspace_manager.tasks[f"task-batch-{idx:02d}"]
        sess_after = workspace_manager.sessions[f"sess-batch-{idx:02d}"]
        assert task_after.status == WorkspaceTaskStatus.DONE
        assert task_after.closed_reason == ("mr_merged" if idx < 6 else "accepted")
        assert sess_after.archived is True
        assert sess_after.current_task_id is None
        assert ttyd_manager.processes[f"tab-batch-{idx:02d}"].archived is True


@pytest.mark.asyncio
async def test_bulk_cleanup_session_archive_save_failure_quarantines_sessions_without_reverting_done_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.models import AgentRuntimeStatus

    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo_rollback")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="rollback", path=str(repo)))
    now = workspace_manager._runtime_now()

    _add_mock_tab(
        tab_id="tab-rb-1",
        name="Worker RB",
        cwd=str(repo),
        created_at=now - timedelta(hours=100),
        workspace_id=ws.id,
        workspace_name=ws.name,
        workspace_role=WorkspaceSessionRole.WORKER,
        managed_session_id="sess-rb-1",
    )
    workspace_manager.sessions["sess-rb-1"] = ManagedSession(
        id="sess-rb-1",
        workspace_id=ws.id,
        title="Worker RB",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        tab_id="tab-rb-1",
        tmux_session="tmux-tab-rb-1",
        workspace_path=str(repo),
        ephemeral=True,
        current_task_id="task-rb-1",
        status=ManagedSessionStatus.IDLE,
        created_at=now - timedelta(hours=100),
        updated_at=now - timedelta(hours=100),
    )
    workspace_manager.tasks["task-rb-1"] = WorkspaceTask(
        id="task-rb-1",
        workspace_id=ws.id,
        title="Readonly task",
        prompt="readonly",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        session_id="sess-rb-1",
        review_completed_at=now - timedelta(hours=5),
        created_at=now - timedelta(hours=10),
        updated_at=now - timedelta(hours=5),
    )
    workspace_manager.reports["rep-rb-1"] = AgentReport(
        id="rep-rb-1",
        workspace_id=ws.id,
        task_id="task-rb-1",
        session_id="sess-rb-1",
        state=AgentReportState.COMPLETED,
        message="done",
        changed_files=[],
        created_at=now - timedelta(hours=5),
    )
    workspace_manager._save_state()

    orig_ws_save = workspace_manager._save_workspace_state
    save_count = 0

    def _fail_on_second_save(wid: str) -> None:
        nonlocal save_count
        save_count += 1
        if save_count == 2:
            raise OSError("simulated disk failure during batch session archive save")
        orig_ws_save(wid)

    monkeypatch.setattr(workspace_manager, "_save_workspace_state", _fail_on_second_save)

    res = await bulk_cleanup_review_tasks(workspace_manager, workspace_id=ws.id, dry_run=False)
    assert res["closed_count"] == 1
    assert workspace_manager.tasks["task-rb-1"].status == WorkspaceTaskStatus.DONE
    sess = workspace_manager.sessions["sess-rb-1"]
    assert sess.archived is False
    assert sess.runtime_status == AgentRuntimeStatus.ATTENTION
    assert sess.chat_paused is True


def _add_readonly_review_task(repo: Path, ws: Any, *, idx: str) -> tuple[str, str]:
    """Stage one read-only review task with its Chat worker session, tab and report."""
    now = workspace_manager._runtime_now()
    tid = f"task-ro-{idx}"
    sid = f"sess-ro-{idx}"
    tab_id = f"tab-ro-{idx}"
    _add_mock_tab(
        tab_id=tab_id,
        name=f"Worker {idx}",
        cwd=str(repo),
        created_at=now - timedelta(hours=100),
        workspace_id=ws.id,
        workspace_name=ws.name,
        workspace_role=WorkspaceSessionRole.WORKER,
        managed_session_id=sid,
    )
    workspace_manager.sessions[sid] = ManagedSession(
        id=sid,
        workspace_id=ws.id,
        title=f"Worker {idx}",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        tab_id=tab_id,
        tmux_session=f"tmux-{tab_id}",
        workspace_path=str(repo),
        ephemeral=True,
        current_task_id=tid,
        status=ManagedSessionStatus.IDLE,
        created_at=now - timedelta(hours=100),
        updated_at=now - timedelta(hours=100),
    )
    workspace_manager.tasks[tid] = WorkspaceTask(
        id=tid,
        workspace_id=ws.id,
        title=f"Readonly audit {idx}",
        prompt="test",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=WorkspaceTaskStatus.REVIEW,
        session_id=sid,
        review_completed_at=now - timedelta(hours=5),
        created_at=now - timedelta(hours=10),
        updated_at=now - timedelta(hours=5),
    )
    workspace_manager.reports[f"rep-ro-{idx}"] = AgentReport(
        id=f"rep-ro-{idx}",
        workspace_id=ws.id,
        task_id=tid,
        session_id=sid,
        state=AgentReportState.COMPLETED,
        message="done",
        changed_files=[],
        created_at=now - timedelta(hours=5),
    )
    return tid, sid


@pytest.mark.asyncio
async def test_archive_session_reports_the_transition_and_cleared_pointers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch hook must fire inside the lock, once, and only for a real transition."""
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo_record")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="record", path=str(repo)))
    now = workspace_manager._runtime_now()

    _add_mock_tab(
        tab_id="tab-rec",
        name="Worker REC",
        cwd=str(repo),
        created_at=now - timedelta(hours=100),
        workspace_id=ws.id,
        workspace_name=ws.name,
        workspace_role=WorkspaceSessionRole.WORKER,
        managed_session_id="sess-rec",
    )
    workspace_manager.sessions["sess-rec"] = ManagedSession(
        id="sess-rec",
        workspace_id=ws.id,
        title="Worker REC",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        tab_id="tab-rec",
        tmux_session="tmux-tab-rec",
        workspace_path=str(repo),
        ephemeral=True,
        status=ManagedSessionStatus.IDLE,
        created_at=now - timedelta(hours=100),
        updated_at=now - timedelta(hours=100),
    )
    workspace_manager.workspaces[ws.id].dispatcher_session_id = "sess-rec"

    records: list[tuple[bool, bool, datetime | None, dict[str, Any]]] = []

    def _record(previous: Any, archived: Any, cleared: dict[str, Any]) -> None:
        records.append((previous.archived, archived.archived, archived.archived_at, dict(cleared)))

    await workspace_manager.archive_session(
        ws.id, "sess-rec", persist_state=False, on_archived=_record
    )
    assert len(records) == 1
    assert records[0][0] is False, "the pre-archive image must still say unarchived"
    assert records[0][1] is True
    assert records[0][2] is not None
    assert records[0][3] == {"dispatcher_session_id": "sess-rec"}
    assert workspace_manager.workspaces[ws.id].dispatcher_session_id is None

    # A second archive of an already archived session is a no-op and must not be recorded:
    # otherwise a failed batch save would roll back and quarantine someone else's archive.
    await workspace_manager.archive_session(
        ws.id, "sess-rec", persist_state=False, on_archived=_record
    )
    assert len(records) == 1


@pytest.mark.asyncio
async def test_bulk_cleanup_commits_archived_sessions_cancelled_after_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation after the in-memory archive must still write state.json, not only tabs.json."""
    import asyncio

    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo_cancel")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="cancel", path=str(repo)))
    task_id, session_id = _add_readonly_review_task(repo, ws, idx="cancel")
    workspace_manager._save_state()

    ws_saves: list[str] = []
    orig_ws_save = workspace_manager._save_workspace_state
    orig_archive = workspace_manager.archive_session

    def _spy_ws_save(wid: str) -> None:
        ws_saves.append(wid)
        orig_ws_save(wid)

    async def _archive_then_cancel(workspace_id: str, sid: str, **kwargs: Any) -> Any:
        await orig_archive(workspace_id, sid, **kwargs)
        raise asyncio.CancelledError()

    monkeypatch.setattr(workspace_manager, "_save_workspace_state", _spy_ws_save)
    monkeypatch.setattr(workspace_manager, "archive_session", _archive_then_cancel)

    with pytest.raises(asyncio.CancelledError):
        await bulk_cleanup_review_tasks(workspace_manager, workspace_id=ws.id, dry_run=False)

    assert workspace_manager.sessions[session_id].archived is True
    # One save commits the task transitions, the second is the shielded archive commit that runs
    # even though the batch was cancelled while awaiting the archive call.
    assert ws_saves == [ws.id, ws.id]


@pytest.mark.asyncio
async def test_bulk_cleanup_failure_quarantines_only_restored_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session a concurrent actor unarchived must not be rolled back or quarantined."""
    from claude_hub.models import AgentRuntimeStatus

    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo_quarantine")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="quarantine", path=str(repo)))
    _add_readonly_review_task(repo, ws, idx="q1")
    _add_readonly_review_task(repo, ws, idx="q2")
    workspace_manager._save_state()

    orig_ws_save = workspace_manager._save_workspace_state
    save_count = 0

    def _fail_on_second_save(wid: str) -> None:
        nonlocal save_count
        save_count += 1
        if save_count == 2:
            # Simulate a concurrent unarchive of sess-ro-q2 and an unrelated edit of the row
            # while the batch was between its two lock phases.
            workspace_manager.sessions["sess-ro-q2"] = workspace_manager.sessions[
                "sess-ro-q2"
            ].model_copy(
                update={
                    "archived": False,
                    "archived_at": None,
                    "status": ManagedSessionStatus.IDLE,
                    "runtime_status": AgentRuntimeStatus.IDLE,
                    "chat_paused": False,
                }
            )
            workspace_manager.workspaces[ws.id] = workspace_manager.workspaces[ws.id].model_copy(
                update={"name": "renamed-concurrently"}
            )
            raise OSError("simulated disk failure during batch session archive save")
        orig_ws_save(wid)

    monkeypatch.setattr(workspace_manager, "_save_workspace_state", _fail_on_second_save)

    res = await bulk_cleanup_review_tasks(workspace_manager, workspace_id=ws.id, dry_run=False)
    assert res["closed_count"] == 2

    quarantined = workspace_manager.sessions["sess-ro-q1"]
    untouched = workspace_manager.sessions["sess-ro-q2"]
    assert quarantined.archived is False
    assert quarantined.runtime_status == AgentRuntimeStatus.ATTENTION
    assert quarantined.chat_paused is True
    assert untouched.archived is False
    assert untouched.runtime_status == AgentRuntimeStatus.IDLE
    assert untouched.chat_paused is False
    assert workspace_manager.workspaces[ws.id].name == "renamed-concurrently"


@pytest.mark.asyncio
async def test_bulk_cleanup_failure_restores_the_cleared_pointer_it_owns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed commit puts back the cleared Workspace pointer without replacing the whole row."""
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo_pointer")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="pointer", path=str(repo)))
    task_id, session_id = _add_readonly_review_task(repo, ws, idx="ptr")
    workspace_manager.workspaces[ws.id].dispatcher_session_id = session_id
    workspace_manager._save_state()

    orig_full_save = workspace_manager._save_state
    full_saves = 0

    def _fail_first_full_save() -> None:
        nonlocal full_saves
        full_saves += 1
        if full_saves == 1:
            workspace_manager.workspaces[ws.id] = workspace_manager.workspaces[ws.id].model_copy(
                update={"name": "renamed-concurrently"}
            )
            raise OSError("simulated disk failure during batch session archive save")
        orig_full_save()

    monkeypatch.setattr(workspace_manager, "_save_state", _fail_first_full_save)

    res = await bulk_cleanup_review_tasks(workspace_manager, workspace_id=ws.id, dry_run=False)
    assert res["closed_count"] == 1

    row = workspace_manager.workspaces[ws.id]
    assert row.dispatcher_session_id == session_id
    assert row.name == "renamed-concurrently"
    assert workspace_manager.sessions[session_id].archived is False
    assert full_saves >= 2, "the rollback re-commits index and workspace state once"


@pytest.mark.asyncio
async def test_bulk_cleanup_staging_failure_rolls_back_already_staged_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rollback try must cover the staging loop, not only the commit that follows it."""
    import importlib

    readonly_completion = importlib.import_module(
        "claude_hub.services.workspace_manager.readonly_completion"
    )

    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo_staging")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="staging", path=str(repo)))
    _add_readonly_review_task(repo, ws, idx="st1")
    _add_readonly_review_task(repo, ws, idx="st2")
    workspace_manager._save_state()

    orig_apply = readonly_completion.apply_task_update
    calls = {"n": 0}

    def _fail_on_second_apply(live: Any, update: dict[str, Any], *, cause: str) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated staging failure")
        return orig_apply(live, update, cause=cause)

    monkeypatch.setattr(readonly_completion, "apply_task_update", _fail_on_second_apply)

    with pytest.raises(RuntimeError, match="simulated staging failure"):
        await bulk_cleanup_review_tasks(workspace_manager, workspace_id=ws.id, dry_run=False)

    for idx in ("st1", "st2"):
        assert workspace_manager.tasks[f"task-ro-{idx}"].status == WorkspaceTaskStatus.REVIEW


@pytest.mark.asyncio
async def test_session_lifecycle_narrows_save_unless_workspace_row_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archiving/unarchiving a worker session saves only its workspace; retiring resident saves index."""
    _isolate_hub_runtime(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / "repo_save_narrow")
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="narrow", path=str(repo)))
    now = workspace_manager._runtime_now()

    for sid, tab_id, role in (
        ("sess-worker", "tab-worker", WorkspaceSessionRole.WORKER),
        ("sess-resident", "tab-resident", WorkspaceSessionRole.RESIDENT),
    ):
        _add_mock_tab(
            tab_id=tab_id,
            name=sid,
            cwd=str(repo),
            created_at=now,
            workspace_id=ws.id,
            workspace_name=ws.name,
            workspace_role=role,
            managed_session_id=sid,
        )
        workspace_manager.sessions[sid] = ManagedSession(
            id=sid,
            workspace_id=ws.id,
            title=sid,
            role=role,
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            tab_id=tab_id,
            tmux_session=f"tmux-{tab_id}",
            workspace_path=str(repo),
            ephemeral=(role == WorkspaceSessionRole.WORKER),
            status=ManagedSessionStatus.IDLE,
            created_at=now,
            updated_at=now,
        )

    workspace_manager.workspaces[ws.id].resident_agent_session_id = "sess-resident"
    workspace_manager._save_state()

    full_saves = 0
    ws_saves: list[str] = []
    orig_full = workspace_manager._save_state
    orig_ws = workspace_manager._save_workspace_state

    def _spy_full() -> None:
        nonlocal full_saves
        full_saves += 1
        orig_full()

    def _spy_ws(wid: str) -> None:
        ws_saves.append(wid)
        orig_ws(wid)

    monkeypatch.setattr(workspace_manager, "_save_state", _spy_full)
    monkeypatch.setattr(workspace_manager, "_save_workspace_state", _spy_ws)

    await workspace_manager.archive_session(ws.id, "sess-worker")
    assert full_saves == 0
    assert ws_saves == [ws.id]

    await workspace_manager.unarchive_session(ws.id, "sess-worker")
    assert full_saves == 0
    assert ws_saves == [ws.id, ws.id]

    # Archiving the resident session clears ws.resident_agent_session_id on the Workspace row,
    # which must persist INDEX_FILE via _save_state().
    await workspace_manager.archive_session(ws.id, "sess-resident")
    assert workspace_manager.workspaces[ws.id].resident_agent_session_id is None
    assert full_saves == 1
