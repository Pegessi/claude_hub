"""End-to-end tests for unified Subagent execution + on-demand WorkspaceTask lifecycle."""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from click.testing import CliRunner
from fastapi import FastAPI

from claude_hub.api import subagents as subagents_api
from claude_hub.auth.dependencies import get_current_user
from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubClient
from claude_hub.cli.main import cli
from claude_hub.models import (
    AgentReport,
    AgentReportState,
    AgentType,
    ExecutionTarget,
    ManualTaskControlRequest,
    SessionKind,
    TerminalTab,
    User,
    Workspace,
    WorkspaceTask,
    WorkspaceTaskCreate,
    WorkspaceTaskMode,
    WorkspaceTaskStatus,
    WorkspaceTaskUpdate,
)
from claude_hub.models.schema_domains.execution import TaskSourceReference
from claude_hub.models.schema_domains.lifecycle import TaskPhase
from claude_hub.models.subagent import Subagent, SubagentCreate, SubagentTurn, SubagentTurnStatus
from claude_hub.services import subagent_task_lifecycle as lifecycle_mod
from claude_hub.services import subagents as subagents_mod
from claude_hub.services.cross_reviewer import CrossReviewCandidate
from claude_hub.services.subagents import SubagentError, SubagentRuntime, SubagentService
from claude_hub.services.terminal_runtime.retirement_listeners import notify_tab_retired
from claude_hub.services.workspace_manager import WorkspaceManager
from claude_hub.services.workspace_manager import subagent_review as subagent_review_mod


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


class FakeLifecycleChats:
    """Deterministic fake Chat runtime wired to real retirement listeners and parent wakeups."""

    def __init__(self, workspace_id: str, workspace_name: str) -> None:
        self.workspace_id = workspace_id
        self.workspace_name = workspace_name
        self.tabs: Dict[str, TerminalTab] = {}
        self.create_calls: List[Dict[str, Any]] = []
        self.sent_turns: List[Dict[str, Any]] = []
        self.notifications: List[Dict[str, Any]] = []
        self.cancelled_turns: List[str] = []
        self.counter = 0
        self.create_hook: Optional[Callable[[Dict[str, Any]], Any]] = None
        self.turn_handler: Optional[Callable[[str, str, str, str], Any]] = None

    def add_tab(
        self, tab_id: str, *, cwd: str, archived: bool = False, **extra: Any
    ) -> TerminalTab:
        tab = TerminalTab(
            id=tab_id,
            name=extra.pop("name", tab_id),
            cwd=cwd,
            port=0,
            created_at=datetime.now(timezone.utc),
            is_active=not archived,
            agent_type=extra.pop("agent_type", AgentType.CLAUDE),
            session_kind=extra.pop("session_kind", SessionKind.CHAT),
            archived=archived,
            workspace_id=extra.pop("workspace_id", self.workspace_id),
            workspace_name=extra.pop("workspace_name", self.workspace_name),
            **extra,
        )
        self.tabs[tab_id] = tab
        return tab

    async def create_tab(self, **kwargs: Any) -> TerminalTab:
        self.create_calls.append(kwargs)
        if self.create_hook is not None:
            res = self.create_hook(kwargs)
            if asyncio.iscoroutine(res):
                await res
        self.counter += 1
        tab_id = f"sub-tab-{self.counter}"
        return self.add_tab(
            tab_id,
            cwd=kwargs["cwd"],
            name=kwargs.get("name") or tab_id,
            solo_mode=kwargs["solo_mode"],
            parent_tab_id=kwargs.get("parent_tab_id"),
            subagent_id=kwargs.get("subagent_id"),
            workspace_id=kwargs.get("workspace_id"),
            workspace_name=kwargs.get("workspace_name"),
        )

    async def archive_tab(self, tab_id: str) -> None:
        tab = self.tabs.get(tab_id)
        if tab is None:
            return
        self.tabs[tab_id] = tab.model_copy(update={"archived": True, "is_active": False})
        notify_tab_retired(tab_id)

    def unarchive_tab(self, tab_id: str) -> None:
        tab = self.tabs[tab_id]
        self.tabs[tab_id] = tab.model_copy(update={"archived": False, "is_active": True})

    async def run_turn(
        self,
        tab_id: str,
        text: str,
        turn_id: str,
        visible_text: str,
        timeout_seconds: float,
        *,
        deadline_controller: Any = None,
    ) -> str:
        self.sent_turns.append(
            {
                "tab_id": tab_id,
                "text": text,
                "turn_id": turn_id,
                "visible_text": visible_text,
            }
        )
        try:
            if self.turn_handler is not None:
                res = self.turn_handler(tab_id, text, turn_id, visible_text)
                if asyncio.iscoroutine(res):
                    return str(await res)
                return str(res)
            return f"done:{turn_id}"
        except asyncio.CancelledError:
            self.cancelled_turns.append(turn_id)
            raise

    async def notify_parent_tab(self, parent_tab_id: str, **kwargs: Any) -> str:
        parent = self.tabs.get(parent_tab_id)
        if parent is None:
            raise SubagentError(404, "Parent Chat no longer exists")
        if parent.archived:
            raise SubagentError(409, "Parent Chat is archived")
        msg_id = f"msg-{len(self.notifications) + 1}"
        self.notifications.append({"parent_tab_id": parent_tab_id, "message_id": msg_id, **kwargs})
        return msg_id

    def resolve_workspace(
        self, parent: Optional[TerminalTab], cwd: str
    ) -> Optional[Tuple[str, str]]:
        return (self.workspace_id, self.workspace_name)

    def runtime(self) -> SubagentRuntime:
        return SubagentRuntime(
            create_tab=self.create_tab,
            run_turn=self.run_turn,
            archive_tab=self.archive_tab,
            get_tab=self.tabs.get,
            list_tabs=lambda: list(self.tabs.values()),
            resolve_env=lambda preset, env: dict(env),
            resolve_workspace=self.resolve_workspace,
            notify_parent_tab=self.notify_parent_tab,
        )


def _make_api_client(service: SubagentService) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(subagents_api.router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="ou-1", email="tester@example.com", name="Tester"
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for condition")
        await asyncio.sleep(0.01)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Dict[str, Any]]:
    repo_dir = tmp_path / "demo_repo"
    _init_git_repo(repo_dir)
    storage_dir = tmp_path / "hub_state"
    storage_dir.mkdir(parents=True, exist_ok=True)
    import importlib

    wm_pkg = importlib.import_module("claude_hub.services.workspace_manager")
    index_file = storage_dir / "index.json"
    monkeypatch.setattr(wm_pkg, "STATE_ROOT", storage_dir)
    monkeypatch.setattr(wm_pkg, "INDEX_FILE", index_file)
    monkeypatch.setattr(wm_pkg._persistence, "INDEX_FILE", index_file)
    monkeypatch.setattr(wm_pkg._state, "INDEX_FILE", index_file)
    monkeypatch.setattr(wm_pkg._constants, "STATE_ROOT", storage_dir)
    monkeypatch.setattr(wm_pkg._constants, "INDEX_FILE", index_file)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(storage_dir))
    wm = WorkspaceManager()
    now = datetime.now(timezone.utc)
    ws = Workspace(
        id="ws-demo",
        name="demo_repo",
        path=str(repo_dir),
        session_prefix="demo",
        target=ExecutionTarget.LOCAL,
        default_branch="main",
        created_at=now,
        updated_at=now,
    )
    wm.workspaces[ws.id] = ws
    wm._save_state()
    setattr(wm, "_subagent_task_review_enabled", True)

    chats = FakeLifecycleChats(ws.id, ws.name)
    chats.add_tab("parent-1", cwd=str(repo_dir))

    service = SubagentService(
        storage_dir / "subagents.json",
        chats.runtime(),
        archive_grace_seconds=0.0,
        notify_grace_seconds=0.0,
    )

    monkeypatch.setattr(
        subagent_review_mod,
        "select_cross_reviewer_candidates",
        lambda *args, **kwargs: [CrossReviewCandidate(provider="codex", model="gpt-5.4")],
    )
    monkeypatch.setattr(wm, "_after_review_passed_effects", AsyncMock())
    monkeypatch.setattr(
        "claude_hub.services.dot.context.recall_worker_preferences",
        lambda *args, **kwargs: "",
    )
    monkeypatch.setattr(
        "claude_hub.services.cross_reviewer.read_cached_quota_map",
        AsyncMock(return_value={}),
    )

    lifecycle_mod.set_workspace_manager_override(wm)
    lifecycle_mod.reset_convergence_dedupe()
    subagents_mod.set_subagent_service(service)

    try:
        yield {
            "tmp_path": tmp_path,
            "repo_dir": repo_dir,
            "storage_dir": storage_dir,
            "wm": wm,
            "ws": ws,
            "chats": chats,
            "service": service,
        }
    finally:
        lifecycle_mod.set_workspace_manager_override(None)
        lifecycle_mod.reset_convergence_dedupe()
        subagents_mod.set_subagent_service(None)


# ── 1. Ordinary agent run vs task-linked creation & API projection ───────────


@pytest.mark.asyncio
async def test_plain_subagent_creates_no_task_and_closes_on_parent_archive(
    env: Dict[str, Any],
) -> None:
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    gate = asyncio.Event()

    async def hold(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        await gate.wait()
        return "readonly answer"

    chats.turn_handler = hold
    await service.start()
    try:
        record, turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Just inspect README.md",
                parent_tab_id="parent-1",
            )
        )
        assert record.task_id is None
        assert len(wm.tasks) == 0

        async with _make_api_client(service) as client:
            resp = await client.get("/api/subagents")
            assert resp.status_code == 200
            rows = resp.json()
            assert len(rows) == 1
            assert rows[0]["task_id"] is None
            assert rows[0]["task_status"] is None
            assert rows[0]["pending_approval"] is False

        # Archiving parent immediately retires a plain subagent.
        await chats.archive_tab("parent-1")
        await _wait_until(lambda: record.closed)
        assert record.close_reason == "parent tab archived or deleted"
        assert turn.turn_id in chats.cancelled_turns
    finally:
        gate.set()
        await service.stop()


@pytest.mark.asyncio
async def test_create_task_with_worktree_and_existing_task_binding_project_summary(
    env: Dict[str, Any],
) -> None:
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    gate = asyncio.Event()

    async def hold(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        await gate.wait()
        return "implemented"

    chats.turn_handler = hold
    await service.start()
    try:
        # 1) create_task=True + task_worktree=True creates real isolated git worktree & task.
        record, _turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Implement unified lifecycle",
                parent_tab_id="parent-1",
                create_task=True,
                task_title="Ship unified lifecycle",
                task_goal="Unify subagent and task lifecycle",
                task_worktree=True,
                task_mode="reviewed",
            )
        )
        assert record.task_id is not None
        assert record.worktree_path is not None
        assert record.worktree_branch is not None
        assert record.cwd == record.worktree_path
        assert Path(record.worktree_path).is_dir()
        assert record.worktree_branch.startswith("feat/ship-unified-lifecycle-")

        task = wm.tasks[record.task_id]
        assert task.subagent_id == record.id
        assert task.status == WorkspaceTaskStatus.WORKING
        assert task.task_mode == WorkspaceTaskMode.REVIEWED
        assert task.worktree_path == record.worktree_path
        assert task.worktree_branch == record.worktree_branch
        assert task.source is not None and task.source.tab_id == "parent-1"

        # TaskLifecycle & Liveness must treat subagent-backed WORKING task as RUNNING/active.
        lc = wm.task_lifecycles([task])[task.id]
        assert lc.phase == TaskPhase.RUNNING
        assert lc.reason == "agent_working"
        facts = await wm._liveness_facts(task)
        assert facts.active is True
        assert facts.dead is False

        async with _make_api_client(service) as client:
            resp = await client.get("/api/subagents")
            assert resp.status_code == 200
            row = next(r for r in resp.json() if r["id"] == record.id)
            assert row["task_id"] == task.id
            assert row["workspace_id"] == "ws-demo"
            assert row["workspace_name"] == "demo_repo"
            assert row["worktree_path"] == record.worktree_path
            assert row["worktree_branch"] == record.worktree_branch
            assert row["task_status"] == "working"
            assert row["pending_approval"] is False

        # 2) Binding an existing TODO WorkspaceTask establishes bidirectional mapping.
        existing = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Existing task",
                prompt="Do existing work",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        assert existing.status == WorkspaceTaskStatus.TODO
        bound_rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Execute existing task",
                parent_tab_id="parent-1",
                task_id=existing.id,
            )
        )
        assert bound_rec.task_id == existing.id
        assert wm.tasks[existing.id].subagent_id == bound_rec.id
        assert wm.tasks[existing.id].status == WorkspaceTaskStatus.WORKING

        # 3) Rollback: failed create_tab must not leak a newly created task.
        before_count = len(wm.tasks)

        def fail_create(_kwargs: Dict[str, Any]) -> None:
            raise SubagentError(503, "tab boom")

        chats.create_hook = fail_create
        with pytest.raises(SubagentError):
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Will fail tab creation",
                    parent_tab_id="parent-1",
                    create_task=True,
                )
            )
        chats.create_hook = None
        assert len(wm.tasks) == before_count
    finally:
        gate.set()
        await service.stop()


@pytest.mark.asyncio
async def test_task_binding_persists_priority_env_preset(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resolved priority preset must be persisted on created and rebound Tasks."""
    from claude_hub.models.goal_run import SubagentModelPreference
    from claude_hub.services import cross_review_settings as settings_module
    from claude_hub.services import env_preset_resolver as resolver_module
    from claude_hub.services.cross_review_settings import SubagentPrioritySettings
    from claude_hub.services.env_presets import EnvPresetManager

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    manager = EnvPresetManager(path=env["storage_dir"] / "env_presets.json")
    preset = manager.create_preset(
        name="task preset",
        preset_id="custom-task-preset",
        text="ANTHROPIC_BASE_URL=https://task-preset.example/anthropic\nANTHROPIC_MODEL=task-model",
    )
    monkeypatch.setattr(resolver_module, "env_preset_manager", manager)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                SubagentModelPreference(provider="claude", model=None, env_preset=preset.id)
            ]
        )
    )
    await service.start()
    try:
        created, _turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Bound with a preset",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        assert created.task_id is not None
        assert created.env_preset == preset.id
        created_task = wm.tasks[created.task_id]
        assert created_task.env_preset == preset.id
        assert chats.create_calls[-1]["env"]["ANTHROPIC_BASE_URL"] == (
            "https://task-preset.example/anthropic"
        )

        existing = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Existing preset task",
                prompt="Do existing work",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        assert existing.env_preset is None
        rebound, _turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Rebind with a preset",
                parent_tab_id="parent-1",
                task_id=existing.id,
            )
        )
        assert rebound.env_preset == preset.id
        assert wm.tasks[existing.id].env_preset == preset.id
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_existing_task_binding_keeps_live_env_preset_when_caller_omits(
    env: Dict[str, Any],
) -> None:
    """Binding without a newly resolved preset must not clear a stored preset."""
    from claude_hub.services.subagent_task_lifecycle.binding import prepare_task_for_subagent

    wm: WorkspaceManager = env["wm"]
    existing = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Legacy preset task",
            prompt="Do existing work",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.DIRECT,
            env_preset="legacy-preset",
        ),
    )
    prepared = await prepare_task_for_subagent(
        SubagentCreate(
            agent_type=AgentType.CLAUDE,
            prompt="Bind without a new preset",
            task_id=existing.id,
        ),
        subagent_id="sub-fallback",
        parent=None,
        cwd=str(env["repo_dir"]),
        agent_type=AgentType.CLAUDE,
        model="claude-opus-4",
        effort=None,
        fast=None,
        attribution=None,
        error_cls=SubagentError,
    )
    assert prepared is not None
    assert wm.tasks[existing.id].env_preset == "legacy-preset"


# ── 2. Hook 1: Detach-on-Parent-Archive (all three paths) ────────────────────


@pytest.mark.asyncio
async def test_detach_on_parent_archive_realtime_and_blind_review_completes(
    env: Dict[str, Any],
) -> None:
    """Path 1 (_on_tab_retired): parent archives mid-turn; task-linked subagent survives."""
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    worker_gate = asyncio.Event()

    async def handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            return '<task-review>{"verdict":"review_passed","summary":"LGTM","findings":[]}</task-review>'
        await worker_gate.wait()
        return "Finished feature after parent archived"

    chats.turn_handler = handler
    await service.start()
    try:
        record, turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Long coding task",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        assert record.task_id is not None

        # Archive parent tab while subagent turn is actively running.
        await chats.archive_tab("parent-1")
        await asyncio.sleep(0.05)

        # Must NOT be closed or cancelled.
        assert record.closed is False
        assert turn.turn_id not in chats.cancelled_turns

        # Release worker turn -> blind review runs -> Task enters Pending Approvals.
        task_id = record.task_id
        assert task_id is not None
        worker_gate.set()
        await _wait_until(lambda: wm.tasks[task_id].human_acceptance_requested_at is not None)
        task = wm.tasks[task_id]
        assert task.status == WorkspaceTaskStatus.REVIEW
        assert lifecycle_mod.is_task_pending_approval(task) is True
        assert record.closed is False
        # Notification gracefully skipped since parent remains archived.
        assert turn.parent_notify_status == "skipped"
        assert len(chats.notifications) == 0
    finally:
        worker_gate.set()
        await service.stop()


@pytest.mark.asyncio
async def test_detach_on_parent_archive_startup_reconciliation(env: Dict[str, Any]) -> None:
    """Path 2 (start() reconciliation): task-linked subagent survives archived parent; plain closes."""
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    active_task = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Surviving task",
            prompt="Work",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
        ),
    )
    wm.tasks[active_task.id] = active_task.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "human_acceptance_requested_at": datetime.now(timezone.utc),
            "subagent_id": "sa-linked",
        }
    )

    # Parent tab is archived while backend was down.
    chats.add_tab("parent-archived", cwd=str(repo_dir), archived=True)
    chats.add_tab(
        "tab-linked", cwd=str(repo_dir), subagent_id="sa-linked", parent_tab_id="parent-archived"
    )
    chats.add_tab(
        "tab-plain", cwd=str(repo_dir), subagent_id="sa-plain", parent_tab_id="parent-archived"
    )

    now = datetime.now(timezone.utc)
    linked = Subagent(
        id="sa-linked",
        tab_id="tab-linked",
        parent_tab_id="parent-archived",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo_dir),
        name="Linked subagent",
        keep=False,
        created_at=now,
        task_id=active_task.id,
        turns=[
            SubagentTurn(
                turn_id="t-linked",
                status=SubagentTurnStatus.COMPLETED,
                final_text="ready",
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
                parent_notify_status="pending",
            )
        ],
    )
    plain = Subagent(
        id="sa-plain",
        tab_id="tab-plain",
        parent_tab_id="parent-archived",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo_dir),
        name="Plain subagent",
        keep=False,
        created_at=now,
        turns=[
            SubagentTurn(
                turn_id="t-plain",
                status=SubagentTurnStatus.COMPLETED,
                final_text="done",
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
            )
        ],
    )
    service._subagents = {"sa-linked": linked, "sa-plain": plain}
    await service._save()
    service._subagents.clear()

    await service.start()
    try:
        assert service.get("sa-linked").closed is False
        assert service.get("sa-linked").turns[0].parent_notify_status == "skipped"
        assert service.get("sa-plain").closed is True
        assert service.get("sa-plain").close_reason == "parent tab archived or deleted"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_detach_on_parent_archive_during_create_race_and_restored_parent_delivery(
    env: Dict[str, Any],
) -> None:
    """Path 3 (_create_locked post-spawn race): parent archives during create_tab, later restores."""
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    worker_gate = asyncio.Event()

    async def archive_during_create(kwargs: Dict[str, Any]) -> None:
        if kwargs.get("parent_tab_id") == "parent-1":
            await chats.archive_tab("parent-1")

    async def handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        await worker_gate.wait()
        return "Direct delivery completed"

    chats.create_hook = archive_during_create
    chats.turn_handler = handler
    await service.start()
    try:
        record, turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Direct task surviving create race",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        chats.create_hook = None
        await asyncio.sleep(0.05)
        # Survived parent archive during create_tab / post-spawn!
        assert record.closed is False

        # Restore parent tab before the turn finishes -> wakeup delivers normally!
        task_id = record.task_id
        assert task_id is not None
        chats.unarchive_tab("parent-1")
        worker_gate.set()
        await _wait_until(lambda: len(chats.notifications) == 1)
        assert turn.parent_notify_status == "queued"
        assert task_id in chats.notifications[0]["message"]
        assert "Review: skipped" in chats.notifications[0]["message"]
        assert lifecycle_mod.is_task_pending_approval(wm.tasks[task_id]) is True
    finally:
        worker_gate.set()
        await service.stop()


# ── 3. Hook 2: Blind Review Gating, Rework Loop & Convergence Wakeup ─────────


@pytest.mark.asyncio
async def test_reviewed_task_defers_wakeup_until_blind_review_passes(env: Dict[str, Any]) -> None:
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    review_gate = asyncio.Event()
    review_started = asyncio.Event()

    async def handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            review_started.set()
            await review_gate.wait()
            return '<task-review>{"verdict":"review_passed","summary":"All acceptance checks verified","findings":[]}</task-review>'
        return "Implemented feature and ran unit tests."

    chats.turn_handler = handler
    await service.start()
    try:
        record, turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Implement endpoint",
                parent_tab_id="parent-1",
                create_task=True,
                task_title="Add endpoint",
                task_worktree=True,
                task_mode="reviewed",
            )
        )
        assert record.task_id is not None

        # Wait until blind review has actually started.
        await asyncio.wait_for(review_started.wait(), timeout=5.0)
        assert turn.status == SubagentTurnStatus.COMPLETED
        # CRITICAL: parent MUST NOT be woken before blind review converges!
        assert len(chats.notifications) == 0
        assert wm.tasks[record.task_id].status == WorkspaceTaskStatus.REVIEW
        assert lifecycle_mod.is_task_pending_approval(wm.tasks[record.task_id]) is False
        assert record.closed is False

        # Release blind review pass -> exact single wakeup with Task/Branch/Review/Approval.
        review_gate.set()
        await _wait_until(lambda: len(chats.notifications) == 1)
        await asyncio.sleep(0.05)
        assert len(chats.notifications) == 1

        note = chats.notifications[0]
        assert note["parent_tab_id"] == "parent-1"
        assert f"Task: {record.task_id}" in note["message"]
        assert f"Branch: {record.worktree_branch}" in note["message"]
        assert "Review: passed" in note["message"]
        assert "pending_approval" in note["message"]
        assert "All acceptance checks verified" in note["message"]

        # GET /api/subagents reflects pending_approval=True and task_status="review".
        async with _make_api_client(service) as client:
            resp = await client.get("/api/subagents")
            row = next(r for r in resp.json() if r["id"] == record.id)
            assert row["task_status"] == "review"
            assert row["pending_approval"] is True
    finally:
        review_gate.set()
        await service.stop()


@pytest.mark.asyncio
async def test_reviewed_task_rework_loop_stays_silent_until_second_review_passes(
    env: Dict[str, Any],
) -> None:
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    review_calls = 0
    worker_turns: List[str] = []

    async def handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        nonlocal review_calls
        if "<task-review>" in text:
            review_calls += 1
            if review_calls == 1:
                return (
                    '<task-review>{"verdict":"review_failed","summary":"Missing null check",'
                    '"findings":[{"severity":"P1","file":"foo.py:12","summary":"NPE",'
                    '"fix":"Check None"}]}</task-review>'
                )
            return '<task-review>{"verdict":"review_passed","summary":"Fixed cleanly","findings":[]}</task-review>'
        worker_turns.append(visible)
        return f"worker pass #{len(worker_turns)}"

    chats.turn_handler = handler
    await service.start()
    try:
        record, _turn1 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Write foo.py",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        assert record.task_id is not None

        await _wait_until(lambda: len(chats.notifications) == 1)
        await asyncio.sleep(0.05)

        # Two worker turns in the SAME subagent, two reviews, ONLY ONE parent wakeup!
        assert len(worker_turns) == 2
        assert "Missing null check" in worker_turns[1]
        assert review_calls == 2
        assert len(chats.notifications) == 1
        assert len(record.turns) == 2
        assert record.turns[0].parent_notify_status == "skipped"
        assert record.turns[1].parent_notify_status == "queued"
        assert wm.tasks[record.task_id].review_cycle == 2
        assert lifecycle_mod.is_task_pending_approval(wm.tasks[record.task_id]) is True
        assert "Review: passed" in chats.notifications[0]["message"]
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_reviewed_task_blocked_verdict_and_turn_failure_wake_parent_once(
    env: Dict[str, Any],
) -> None:
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    async def handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            return '<task-review>{"verdict":"review_needs_input","summary":"Need product decision","findings":[]}</task-review>'
        if "explode" in visible:
            raise RuntimeError("compiler crashed")
        return "draft complete"

    chats.turn_handler = handler
    await service.start()
    try:
        # 1) Blind review returns review_needs_input -> Review: blocked wakeup once.
        rec1, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Ambiguous spec",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        await _wait_until(lambda: len(chats.notifications) == 1)
        assert f"Task: {rec1.task_id}" in chats.notifications[0]["message"]
        assert "Review: blocked" in chats.notifications[0]["message"]

        # 2) Subagent execution failure -> Task marked FAILED + Review: blocked wakeup once.
        rec2, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Please explode now",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        await _wait_until(lambda: len(chats.notifications) == 2)
        assert rec2.task_id is not None
        assert wm.tasks[rec2.task_id].status == WorkspaceTaskStatus.FAILED
        assert "compiler crashed" in (wm.tasks[rec2.task_id].failure_reason or "")
        assert "Review: blocked" in chats.notifications[1]["message"]
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_standalone_task_with_source_tab_wakes_once_idempotently(
    env: Dict[str, Any],
) -> None:
    """Non-subagent WorkspaceTask carrying source.tab_id wakes source Chat once per cycle."""
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    async def handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        return '<task-review>{"verdict":"review_passed","summary":"Standalone review ok","findings":[]}</task-review>'

    chats.turn_handler = handler
    await service.start()
    try:
        task = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Standalone source task",
                prompt="Run standalone",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.REVIEWED,
                source=TaskSourceReference(kind="chat", tab_id="parent-1"),
            ),
        )
        now = datetime.now(timezone.utc)
        wm.tasks[task.id] = task.model_copy(
            update={
                "status": WorkspaceTaskStatus.REVIEW,
                "review_requested_at": now,
                "review_attempts": 1,
                "review_cycle": 1,
            }
        )
        trigger = AgentReport(
            id="rep-standalone",
            workspace_id="ws-demo",
            task_id=task.id,
            session_id="worker-sess",
            state=AgentReportState.COMPLETED,
            message="Standalone done",
            review_cycle=1,
            created_at=now,
        )
        await wm._execute_subagent_task_review(env["ws"], wm.tasks[task.id], trigger, [])
        assert len(chats.notifications) == 1
        assert chats.notifications[0]["parent_tab_id"] == "parent-1"
        assert f"Task: {task.id}" in chats.notifications[0]["message"]
        assert "Review: passed" in chats.notifications[0]["message"]

        # Replaying convergence for the same (task.id, review_cycle, "passed") is a strict no-op.
        await lifecycle_mod.on_task_review_converged(
            wm.tasks[task.id], verdict="passed", summary="duplicate"
        )
        assert len(chats.notifications) == 1
    finally:
        await service.stop()


# ── 4. Hook 3: Bidirectional Acceptance, Abort & Close Sync ──────────────────


@pytest.mark.asyncio
async def test_accept_task_endpoint_and_direct_done_close_linked_subagent(
    env: Dict[str, Any],
) -> None:
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    chats.turn_handler = lambda tab_id, text, turn_id, visible: "Ready for approval"
    await service.start()
    try:
        # A) Accept via POST /api/subagents/{id}/accept-task
        rec1, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Direct delivery 1",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        rec1_task_id = rec1.task_id
        assert rec1_task_id is not None
        await _wait_until(lambda: lifecycle_mod.is_task_pending_approval(wm.tasks[rec1_task_id]))
        assert rec1.closed is False

        async with _make_api_client(service) as client:
            resp = await client.post(f"/api/subagents/{rec1.id}/accept-task")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["closed"] is True
            assert body["close_reason"] == "linked task accepted"
            assert body["task_status"] == "done"
            assert body["pending_approval"] is False

        assert wm.tasks[rec1_task_id].status == WorkspaceTaskStatus.DONE
        assert wm.tasks[rec1_task_id].closed_reason == "accepted"
        assert service.get(rec1.id).closed is True

        # B) Accept directly via WorkspaceManager.update_task(..., status=DONE)
        rec2, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Direct delivery 2",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        rec2_task_id = rec2.task_id
        assert rec2_task_id is not None
        await _wait_until(lambda: lifecycle_mod.is_task_pending_approval(wm.tasks[rec2_task_id]))
        await wm.update_task(rec2_task_id, WorkspaceTaskUpdate(status=WorkspaceTaskStatus.DONE))
        assert service.get(rec2.id).closed is True
        assert service.get(rec2.id).close_reason == "linked task accepted"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_task_abort_and_subagent_close_sync_bidirectionally(env: Dict[str, Any]) -> None:
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    gate = asyncio.Event()
    started_turns: List[str] = []

    async def hold(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "instant" in visible:
            return "delivered"
        started_turns.append(turn_id)
        await gate.wait()
        return "never"

    chats.turn_handler = hold
    await service.start()
    try:
        # 1) Task abort cancels & closes running Subagent.
        rec1, turn1 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Long task to abort",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        task1_id = rec1.task_id
        assert task1_id is not None
        await _wait_until(lambda: turn1.turn_id in started_turns)
        await wm.abort_task(task1_id, ManualTaskControlRequest(reason="superseded"))
        assert service.get(rec1.id).closed is True
        assert "linked task aborted" in (service.get(rec1.id).close_reason or "")
        assert turn1.turn_id in chats.cancelled_turns
        assert turn1.status == SubagentTurnStatus.CANCELLED
        assert wm.tasks[task1_id].status == WorkspaceTaskStatus.TODO
        assert wm.tasks[task1_id].subagent_id is None

        # 2) Explicit subagent.close() while WORKING fails the Task (no zombie WORKING).
        rec2, turn2 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Long task closed via subagent",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        task2_id = rec2.task_id
        assert task2_id is not None
        await _wait_until(lambda: turn2.turn_id in started_turns)
        await service.close(rec2.id)
        assert service.get(rec2.id).closed is True
        assert turn2.turn_id in chats.cancelled_turns
        assert wm.tasks[task2_id].status == WorkspaceTaskStatus.FAILED
        assert "before delivery" in (wm.tasks[task2_id].failure_reason or "")

        # 2b) Explicit subagent.close() while blind review is still pending (idle subagent) fails task.
        review_gate = asyncio.Event()
        review_started = asyncio.Event()

        async def hold_review(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "<task-review>" in text:
                review_started.set()
                await review_gate.wait()
                return '<task-review>{"verdict":"review_passed","summary":"ok","findings":[]}</task-review>'
            if "instant" in visible:
                return "delivered"
            return "worker done"

        chats.turn_handler = hold_review
        rec2b, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Close during blind review",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        task2b_id = rec2b.task_id
        assert task2b_id is not None
        await asyncio.wait_for(review_started.wait(), timeout=5.0)
        await service.close(rec2b.id)
        assert wm.tasks[task2b_id].status == WorkspaceTaskStatus.FAILED
        assert "closed before delivery" in (wm.tasks[task2b_id].failure_reason or "")
        review_gate.set()

        # 3) Explicit subagent.close() AFTER pending_approval must preserve the completed delivery.
        rec3, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="instant direct task",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        task3_id = rec3.task_id
        assert task3_id is not None
        await _wait_until(lambda: lifecycle_mod.is_task_pending_approval(wm.tasks[task3_id]))
        await service.close(rec3.id)
        assert wm.tasks[task3_id].status == WorkspaceTaskStatus.REVIEW
        assert lifecycle_mod.is_task_pending_approval(wm.tasks[task3_id]) is True
    finally:
        gate.set()
        await service.stop()


# ── 5. CLI flags for claude-hub agent run ────────────────────────────────────


def test_cli_agent_run_task_and_worktree_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/subagents":
            body = json.loads(request.content)
            captured.append(body)
            return httpx.Response(
                201,
                json={
                    "subagent_id": "sa-cli-1",
                    "tab_id": "tab-cli-1",
                    "turn_id": "turn-cli-1",
                    "status": "running",
                    "started_at": "2026-12-22T00:00:00Z",
                    "keep": False,
                    "closed": False,
                    "task_id": body.get("task_id") or "task-created-1",
                    "worktree_branch": "feat/demo-1234" if body.get("task_worktree") else None,
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        cli_main,
        "get_client",
        lambda ctx: HubClient(base_url="http://testserver", transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("CLAUDE_HUB_TAB_ID", "parent-tab")
    monkeypatch.delenv("CLAUDE_HUB_SUBAGENT_ID", raising=False)
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    res1 = runner.invoke(
        cli,
        [
            "agent",
            "run",
            "--background",
            "--create-task",
            "--worktree",
            "--task-title",
            "Build lifecycle",
            "--task-goal",
            "Deliver end-to-end hooks",
            "--task-mode",
            "reviewed",
            "--prompt",
            "Implement feature",
        ],
    )
    assert res1.exit_code == 0, res1.output
    assert captured[0]["create_task"] is True
    assert captured[0]["task_worktree"] is True
    assert captured[0]["task_title"] == "Build lifecycle"
    assert captured[0]["task_goal"] == "Deliver end-to-end hooks"
    assert captured[0]["task_mode"] == "reviewed"

    res2 = runner.invoke(
        cli,
        [
            "agent",
            "run",
            "--background",
            "--task-id",
            "task-existing-9",
            "--worktree",
            "--prompt",
            "Finish task",
        ],
    )
    assert res2.exit_code == 0, res2.output
    assert captured[1]["task_id"] == "task-existing-9"
    assert captured[1]["task_worktree"] is True
    assert "create_task" not in captured[1]

    # Mutual exclusivity & worktree precondition checks.
    bad1 = runner.invoke(
        cli,
        ["agent", "run", "--task-id", "t1", "--create-task", "--prompt", "x"],
    )
    assert bad1.exit_code != 0
    assert "only one of --task-id and --create-task" in bad1.output

    bad2 = runner.invoke(
        cli,
        ["agent", "run", "--worktree", "--prompt", "x"],
    )
    assert bad2.exit_code != 0
    assert "--worktree requires --create-task or --task-id" in bad2.output

    help_res = runner.invoke(cli, ["agent", "run", "--help"])
    assert help_res.exit_code == 0
    for flag in ("--task-id", "--create-task", "--task-title", "--worktree", "--task-mode"):
        assert flag in help_res.output


# ── 6. Red-team concurrency, ownership fencing & edge-case regressions ───────


@pytest.mark.asyncio
async def test_concurrent_binding_and_abort_during_create_and_cas_rollback(
    env: Dict[str, Any],
) -> None:
    """Fixes P1 #1, #5, #6: exclusive reservation, pre-spawn revalidation, CAS rollback."""
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    todo_task = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Exclusive task",
            prompt="Run once",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.DIRECT,
        ),
    )

    tab_entered = asyncio.Event()
    tab_release = asyncio.Event()

    async def slow_first_tab(kwargs: Dict[str, Any]) -> None:
        tab_entered.set()
        await tab_release.wait()

    chats.create_hook = slow_first_tab
    chats.turn_handler = lambda tab_id, text, turn_id, visible: "ok"
    await service.start()
    try:
        # 1) Competing concurrent bind while first create_tab awaits must be rejected 409.
        first = asyncio.create_task(
            service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Worker A",
                    parent_tab_id="parent-1",
                    task_id=todo_task.id,
                    call_id="bind-a",
                )
            )
        )
        await asyncio.wait_for(tab_entered.wait(), timeout=5.0)
        with pytest.raises(SubagentError) as exc_info:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Worker B",
                    parent_tab_id="parent-1",
                    task_id=todo_task.id,
                    call_id="bind-b",
                )
            )
        assert exc_info.value.status == 409

        # 2) Abort the Task while Worker A's create_tab is still suspended -> Worker A MUST NOT spawn!
        await wm.abort_task(todo_task.id, ManualTaskControlRequest(reason="cancelled mid-spawn"))
        tab_release.set()
        with pytest.raises(SubagentError) as aborted_exc:
            await first
        assert aborted_exc.value.status == 409
        assert wm.tasks[todo_task.id].status == WorkspaceTaskStatus.TODO
        assert wm.tasks[todo_task.id].subagent_id is None
        assert len(chats.sent_turns) == 0

        # 3) CAS rollback must NOT resurrect a task deleted while create_tab failed.
        task_to_delete = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Delete mid-create",
                prompt="Will be deleted",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )

        async def delete_then_fail(_kwargs: Dict[str, Any]) -> None:
            wm.tasks.pop(task_to_delete.id, None)
            raise SubagentError(503, "create failed after delete")

        chats.create_hook = delete_then_fail
        with pytest.raises(SubagentError):
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Worker C",
                    parent_tab_id="parent-1",
                    task_id=task_to_delete.id,
                )
            )
        chats.create_hook = None
        assert task_to_delete.id not in wm.tasks
    finally:
        tab_release.set()
        chats.create_hook = None
        await service.stop()


@pytest.mark.asyncio
async def test_stale_acceptance_blocked_approval_and_binding_admission(
    env: Dict[str, Any],
) -> None:
    """Fixes P1 #2, #3, #4, #9: reciprocal acceptance, blocked!=pending_approval, deps/session."""
    from claude_hub.models import ManagedSession, ManagedSessionStatus, WorkspaceSessionRole
    from claude_hub.models.schema_domains.execution import TaskExecutionControl

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    gate = asyncio.Event()

    async def handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            return (
                '<task-review>{"verdict":"review_needs_input","summary":"Need human decision",'
                '"findings":[]}</task-review>'
            )
        if "hold-b" in visible:
            await gate.wait()
        return "done"

    chats.turn_handler = handler
    await service.start()
    try:
        # A) Blocked review verdict must have pending_approval=False and reject accept-task.
        rec_blocked, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Produces blocked review",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        blocked_task_id = rec_blocked.task_id
        assert blocked_task_id is not None
        await _wait_until(lambda: wm.tasks[blocked_task_id].review_completed_at is not None)
        assert lifecycle_mod.is_task_pending_approval(wm.tasks[blocked_task_id]) is False
        async with _make_api_client(service) as client:
            summary_row = next(
                r for r in (await client.get("/api/subagents")).json() if r["id"] == rec_blocked.id
            )
            assert summary_row["pending_approval"] is False
            acc_resp = await client.post(f"/api/subagents/{rec_blocked.id}/accept-task")
            assert acc_resp.status_code == 409

        # B) Stale subagent A cannot accept Task after Task is rebound to replacement subagent B.
        rec_a, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Worker A",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        shared_task_id = rec_a.task_id
        assert shared_task_id is not None
        await _wait_until(lambda: lifecycle_mod.is_task_pending_approval(wm.tasks[shared_task_id]))
        await service.close(rec_a.id)
        rec_b, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="hold-b replacement worker",
                parent_tab_id="parent-1",
                task_id=shared_task_id,
            )
        )
        assert wm.tasks[shared_task_id].subagent_id == rec_b.id
        with pytest.raises(SubagentError) as stale_exc:
            await service.accept_task(rec_a.id)
        assert stale_exc.value.status == 409
        assert wm.tasks[shared_task_id].status == WorkspaceTaskStatus.WORKING
        assert rec_b.closed is False

        # C) Dependency-blocked TODO task and initiator task rejected on bind;
        #    idle/stopped preselected session_id cleared on bind.
        prereq = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Prereq",
                prompt="First",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
            ),
        )
        dep_task = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Dependent",
                prompt="Second",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                depends_on_task_ids=[prereq.id],
            ),
        )
        with pytest.raises(SubagentError) as dep_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Try dep",
                    parent_tab_id="parent-1",
                    task_id=dep_task.id,
                )
            )
        assert dep_exc.value.status == 409

        init_task = prereq.model_copy(
            update={"id": "task-init-1", "execution_control": TaskExecutionControl.INITIATOR}
        )
        wm.tasks[init_task.id] = init_task
        with pytest.raises(SubagentError) as init_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Try initiator",
                    parent_tab_id="parent-1",
                    task_id=init_task.id,
                )
            )
        assert init_exc.value.status == 409

        now = datetime.now(timezone.utc)
        stopped_sess = ManagedSession(
            id="sess-stopped-1",
            workspace_id="ws-demo",
            tab_id="tab-stopped-1",
            role=WorkspaceSessionRole.ORCHESTRATOR,
            agent_type=AgentType.CLAUDE,
            status=ManagedSessionStatus.STOPPED,
            title="Old",
            workspace_path=str(env["repo_dir"]),
            tmux_session="",
            created_at=now,
            updated_at=now,
        )
        wm.sessions[stopped_sess.id] = stopped_sess
        wm.tasks[prereq.id] = prereq.model_copy(
            update={"status": WorkspaceTaskStatus.FAILED, "session_id": stopped_sess.id}
        )
        rebound, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Take over failed task",
                parent_tab_id="parent-1",
                task_id=prereq.id,
            )
        )
        assert wm.tasks[prereq.id].session_id is None
        assert wm.tasks[prereq.id].subagent_id == rebound.id
    finally:
        gate.set()
        await service.stop()


@pytest.mark.asyncio
async def test_restart_reconciles_interrupted_task_and_notification_retry_and_coalescing(
    env: Dict[str, Any],
) -> None:
    """Fixes P1 #8, #10, #11, #12 and P2 #13, #15, #16, #19."""
    from claude_hub.models.subagent import SubagentTurnCreate
    from claude_hub.services.subagent_parent_notify import format_coalesced_subagent_wakeup

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    # 1) Restart with a persisted RUNNING turn on a WORKING linked Task -> Task becomes FAILED.
    working_task = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Interrupted by restart",
            prompt="Run",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
        ),
    )
    now = datetime.now(timezone.utc)
    wm.tasks[working_task.id] = working_task.model_copy(
        update={
            "status": WorkspaceTaskStatus.WORKING,
            "subagent_id": "sa-interrupted",
            "started_at": now,
        }
    )
    chats.add_tab(
        "tab-int", cwd=str(repo_dir), subagent_id="sa-interrupted", parent_tab_id="parent-1"
    )
    service._subagents["sa-interrupted"] = Subagent(
        id="sa-interrupted",
        tab_id="tab-int",
        parent_tab_id="parent-1",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo_dir),
        name="Interrupted",
        keep=False,
        created_at=now,
        task_id=working_task.id,
        task_execution_epoch=1,
        turns=[
            SubagentTurn(
                turn_id="t-int",
                status=SubagentTurnStatus.RUNNING,
                started_at=now,
                timeout_seconds=60.0,
                task_review_cycle=1,
            )
        ],
    )
    await service._save()
    service._subagents.clear()
    await service.start()
    try:
        assert wm.tasks[working_task.id].status == WorkspaceTaskStatus.FAILED
        assert "restarted" in (wm.tasks[working_task.id].failure_reason or "").lower()

        # 2) Notification deduplication: same cycle cannot fire twice across verdicts,
        #    and a transient failure releases the claim so retry succeeds.
        flaky_fail = True
        orig_notify = chats.notify_parent_tab

        async def flaky_notify(parent_tab_id: str, **kwargs: Any) -> str:
            nonlocal flaky_fail
            if flaky_fail:
                flaky_fail = False
                raise RuntimeError("transient inbox error")
            return await orig_notify(parent_tab_id, **kwargs)

        service.runtime.notify_parent_tab = flaky_notify
        chats.turn_handler = lambda tab_id, text, turn_id, visible: "direct done"
        rec_retry, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Direct with transient notify failure",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        retry_task_id = rec_retry.task_id
        assert retry_task_id is not None
        await _wait_until(lambda: rec_retry.turns[-1].parent_notify_status == "failed")
        assert len(chats.notifications) == 0
        # Claim was released on transient failure -> retry now succeeds!
        outcome = await lifecycle_mod.on_task_review_converged(
            wm.tasks[retry_task_id], verdict="skipped", summary="retry ok"
        )
        assert outcome == "queued"
        assert len(chats.notifications) == 1
        # Different verdict for the SAME cycle is deduplicated (strict no-op).
        dup = await lifecycle_mod.on_task_review_converged(
            wm.tasks[retry_task_id], verdict="passed", summary="different verdict same cycle"
        )
        assert dup is None
        assert len(chats.notifications) == 1
        service.runtime.notify_parent_tab = orig_notify

        # Verify TaskMailbox event was bridged for the completion report (P2 #19).
        events = [
            e
            for e in wm.task_mailbox.to_dict("ws-demo")["task_events"]
            if e.get("task_id") == retry_task_id
        ]
        assert len(events) >= 1

        # 3) Ordinary agent send on linked subagent reopens Task & bumps review_cycle (P1 #12).
        review_gate = asyncio.Event()
        review_started = asyncio.Event()

        async def review_hold(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "<task-review>" in text:
                review_started.set()
                await review_gate.wait()
                return '<task-review>{"verdict":"review_passed","summary":"ok","findings":[]}</task-review>'
            return f"worker:{visible}"

        chats.turn_handler = review_hold
        rec_f, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Cycle 1 work",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        f_task_id = rec_f.task_id
        assert f_task_id is not None
        await asyncio.wait_for(review_started.wait(), timeout=5.0)
        # Manual notify_parent MUST reject with 409 while blind review is pending (P1 #11).
        with pytest.raises(SubagentError) as manual_exc:
            await service.notify_parent(rec_f.id)
        assert manual_exc.value.status == 409

        # Sending follow-up turn via service.send reopens Task into cycle 2 and cancels stale review!
        review_gate.set()
        _, turn2 = await service.send(
            rec_f.id, SubagentTurnCreate(prompt="Cycle 2 refinement", call_id="f-turn-2")
        )
        assert turn2.task_review_cycle == 2
        assert wm.tasks[f_task_id].review_cycle == 2

        # 4) Unstarted-turn cancel() immediately after create finalizes CANCELLED + Task FAILED (P2 #15).
        never_gate = asyncio.Event()

        async def hold_forever(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            await never_gate.wait()
            return "never"

        chats.turn_handler = hold_forever
        rec_u, turn_u = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Cancel before entry",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        u_task_id = rec_u.task_id
        assert u_task_id is not None
        # Cancel synchronously on the next line without yielding first!
        await service.cancel(rec_u.id)
        assert turn_u.status == SubagentTurnStatus.CANCELLED
        assert wm.tasks[u_task_id].status == WorkspaceTaskStatus.FAILED
        never_gate.set()

        # 5) Coalescing preserves Task/Branch/Review/Approval headers (P2 #13).
        msg1 = (
            "[Hub Sub-agent Result]\nSubagent: sa-1\nName: W1\nProvider/model: claude/sonnet\n"
            "Turn: t1\nStatus: completed\nTask: task-111 (Fix A)\nTask Status: review\n"
            "Branch: feat/fix-a\nReview: passed\nApproval: pending_approval\n\nBody A"
        )
        msg2 = (
            "[Hub Sub-agent Result]\nSubagent: sa-2\nName: W2\nProvider/model: codex/gpt\n"
            "Turn: t2\nStatus: completed\nTask: task-222 (Fix B)\nTask Status: review\n"
            "Branch: feat/fix-b\nReview: blocked\nApproval: blocked\n\nBody B"
        )
        combined, _label = format_coalesced_subagent_wakeup(
            [
                {
                    "subagent_id": "sa-1",
                    "subagent_name": "W1",
                    "subagent_turn_id": "t1",
                    "message": msg1,
                },
                {
                    "subagent_id": "sa-2",
                    "subagent_name": "W2",
                    "subagent_turn_id": "t2",
                    "message": msg2,
                },
            ]
        )
        assert "Task: task-111 (Fix A)" in combined
        assert "Branch: feat/fix-a" in combined
        assert "Review: passed" in combined
        assert "Task: task-222 (Fix B)" in combined
        assert "Branch: feat/fix-b" in combined
        assert "Review: blocked" in combined
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_turn_finalization_serializes_send_and_shutdown_reconciles_finalizing_task(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixes P1 #1 and P1 #7: finalization blocks overlapping send() and shutdown/restart reconcile."""
    from claude_hub.models.schema_domains.lifecycle import TaskOwnerState
    from claude_hub.models.subagent import SubagentTurnCreate

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    git_entered = asyncio.Event()
    git_release = asyncio.Event()
    orig_git_snap = lifecycle_mod.collect_git_delivery_snapshot

    async def slow_git_snap(cwd: Optional[str]) -> Any:
        git_entered.set()
        await git_release.wait()
        return await orig_git_snap(cwd)

    monkeypatch.setattr(lifecycle_mod, "collect_git_delivery_snapshot", slow_git_snap)
    chats.turn_handler = lambda tab_id, text, turn_id, visible: "first pass done"

    await service.start()
    try:
        rec, turn1 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Work with slow git finalization",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        task_id = rec.task_id
        assert task_id is not None

        # Wait until turn1 is COMPLETED and inside collect_git_delivery_snapshot.
        await asyncio.wait_for(git_entered.wait(), timeout=5.0)
        assert turn1.status == SubagentTurnStatus.COMPLETED
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.WORKING
        assert (
            lifecycle_mod.subagent_owner_state_for_task(wm.tasks[task_id]) == TaskOwnerState.ACTIVE
        )

        # Overlapping send() MUST reject with 409 while finalization is still in progress.
        with pytest.raises(SubagentError) as exc_info:
            await service.send(rec.id, SubagentTurnCreate(prompt="Too early follow-up"))
        assert exc_info.value.status == 409
        assert "finalizing" in exc_info.value.detail.lower()

        # Shutting down while stuck in git-collection finalization MUST fail the WORKING task.
        await service.stop()
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.FAILED
        assert "shut down" in (wm.tasks[task_id].failure_reason or "").lower()
    finally:
        git_release.set()
        if service._started:
            await service.stop()

    # Restart recovery when turn was already persisted COMPLETED while Task remained WORKING.
    monkeypatch.setattr(lifecycle_mod, "collect_git_delivery_snapshot", orig_git_snap)
    stranded = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Crash mid-finalization",
            prompt="Run",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
        ),
    )
    now = datetime.now(timezone.utc)
    wm.tasks[stranded.id] = stranded.model_copy(
        update={
            "status": WorkspaceTaskStatus.WORKING,
            "subagent_id": "sa-crash-fin",
            "started_at": now,
        }
    )
    chats.add_tab(
        "tab-crash-fin", cwd=str(repo_dir), subagent_id="sa-crash-fin", parent_tab_id="parent-1"
    )
    service._subagents["sa-crash-fin"] = Subagent(
        id="sa-crash-fin",
        tab_id="tab-crash-fin",
        parent_tab_id="parent-1",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo_dir),
        name="CrashFin",
        keep=False,
        created_at=now,
        task_id=stranded.id,
        task_execution_epoch=1,
        turns=[
            SubagentTurn(
                turn_id="t-crash-fin",
                status=SubagentTurnStatus.COMPLETED,
                final_text="finished before crash",
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
                task_review_cycle=1,
            )
        ],
    )
    await service._save()
    service._subagents.clear()
    await service.start()
    try:
        assert wm.tasks[stranded.id].status == WorkspaceTaskStatus.FAILED
        assert "restarted" in (wm.tasks[stranded.id].failure_reason or "").lower()
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_provisioning_cancellation_worktree_fail_closed_and_cas_rollback(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixes P1 #2, P1 #3, and P1 #4."""
    from claude_hub.models.schema_domains.execution import TaskExecutionControl

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    await service.start()
    try:
        # 1) Cancelling create_task=True during provision_task_worktree clears reservation & orphan.
        prov_entered = asyncio.Event()
        prov_hold = asyncio.Event()
        orig_provision = lifecycle_mod.provision_task_worktree

        async def blocking_provision(workspace: Any, task: WorkspaceTask) -> Tuple[str, str]:
            prov_entered.set()
            await prov_hold.wait()
            return await orig_provision(workspace, task)

        monkeypatch.setattr(lifecycle_mod, "provision_task_worktree", blocking_provision)
        before_ids = set(wm.tasks.keys())
        create_task_coro = asyncio.create_task(
            service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Cancel during provisioning",
                    parent_tab_id="parent-1",
                    create_task=True,
                    task_worktree=True,
                )
            )
        )
        await asyncio.wait_for(prov_entered.wait(), timeout=5.0)
        create_task_coro.cancel()
        with pytest.raises(asyncio.CancelledError):
            await create_task_coro
        assert len(lifecycle_mod._pending_task_reservations) == 0
        assert set(wm.tasks.keys()) == before_ids

        # 2) Concurrent execution change during new-task provisioning rejects with 409 (no overwrite).
        async def mutate_during_provision(workspace: Any, task: WorkspaceTask) -> Tuple[str, str]:
            wt_path, wt_branch = await orig_provision(workspace, task)
            # Simulate concurrent handoff to INITIATOR while provisioning ran outside lock.
            wm.tasks[task.id] = wm.tasks[task.id].model_copy(
                update={
                    "execution_control": TaskExecutionControl.INITIATOR,
                    "execution_epoch": task.execution_epoch + 1,
                }
            )
            return wt_path, wt_branch

        monkeypatch.setattr(lifecycle_mod, "provision_task_worktree", mutate_during_provision)
        with pytest.raises(SubagentError) as conflict_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Race new task provisioning",
                    parent_tab_id="parent-1",
                    create_task=True,
                    task_worktree=True,
                )
            )
        assert conflict_exc.value.status == 409
        assert len(lifecycle_mod._pending_task_reservations) == 0

        # 3) Missing previously recorded worktree fails closed (400) if provisioning fails,
        #    never silently falling back to the primary checkout!
        missing_wt_task = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Missing worktree task",
                prompt="Fix bug",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
                auto_worktree=True,
            ),
        )
        wm.tasks[missing_wt_task.id] = missing_wt_task.model_copy(
            update={
                "worktree_path": str(repo_dir / "does-not-exist-wt"),
                "worktree_branch": "feat/deleted-wt",
            }
        )

        async def fail_provision(workspace: Any, task: WorkspaceTask) -> Tuple[str, str]:
            raise RuntimeError("git worktree add failed")

        monkeypatch.setattr(lifecycle_mod, "provision_task_worktree", fail_provision)
        with pytest.raises(SubagentError) as wt_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Bind missing worktree",
                    parent_tab_id="parent-1",
                    task_id=missing_wt_task.id,
                    task_worktree=True,
                )
            )
        assert wt_exc.value.status == 400
        assert len(lifecycle_mod._pending_task_reservations) == 0
        assert wm.tasks[missing_wt_task.id].status == WorkspaceTaskStatus.TODO

        # When provision_task_worktree succeeds, it reprovisions an isolated worktree cleanly.
        monkeypatch.setattr(lifecycle_mod, "provision_task_worktree", orig_provision)
        chats.turn_handler = lambda tab_id, text, turn_id, visible: "reprovisioned ok"
        rec_wt, turn_wt = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Reprovision deleted worktree",
                parent_tab_id="parent-1",
                task_id=missing_wt_task.id,
                task_worktree=True,
            )
        )
        assert rec_wt.worktree_path is not None
        assert Path(rec_wt.worktree_path).is_dir()
        assert Path(rec_wt.worktree_path).resolve() != repo_dir.resolve()
        assert rec_wt.cwd == rec_wt.worktree_path
        await _wait_until(lambda: turn_wt.status == SubagentTurnStatus.COMPLETED)

        # 4) CAS rollback MUST NOT reverse concurrent DONE / REVIEW / FAILED transitions!
        for concurrent_status in (
            WorkspaceTaskStatus.DONE,
            WorkspaceTaskStatus.REVIEW,
            WorkspaceTaskStatus.FAILED,
        ):
            t_rb = wm.create_task(
                "ws-demo",
                WorkspaceTaskCreate(
                    title=f"Rollback {concurrent_status.value}",
                    prompt="Work",
                    agent_type=AgentType.CLAUDE,
                    session_kind=SessionKind.CHAT,
                    task_mode=WorkspaceTaskMode.DIRECT,
                ),
            )
            prepared = await lifecycle_mod.prepare_task_for_subagent(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Work",
                    parent_tab_id="parent-1",
                    task_id=t_rb.id,
                ),
                subagent_id=f"sa-rb-{concurrent_status.value}",
                parent=chats.tabs["parent-1"],
                cwd=str(repo_dir),
                agent_type=AgentType.CLAUDE,
                model=None,
                effort=None,
                fast=None,
                attribution=("ws-demo", "demo"),
                error_cls=SubagentError,
            )
            assert prepared is not None
            # Simulate concurrent terminal/review status edit without bumping execution_epoch.
            wm.tasks[t_rb.id] = wm.tasks[t_rb.id].model_copy(
                update={
                    "status": concurrent_status,
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            await lifecycle_mod.rollback_prepared_task(
                prepared, subagent_id=f"sa-rb-{concurrent_status.value}"
            )
            assert wm.tasks[t_rb.id].status == concurrent_status
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_rebinding_direct_and_failed_tasks_delivers_wakeup_and_guards_manual_notify(
    env: Dict[str, Any],
) -> None:
    """Fixes P1 #5 and P1 #8."""
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    await service.start()
    try:
        # 1) Direct task finishes cycle 1 -> wakeup #1 delivered.
        chats.turn_handler = lambda tab_id, text, turn_id, visible: f"done:{visible}"
        rec1, t1 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Direct round 1",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        task_id = rec1.task_id
        assert task_id is not None
        await _wait_until(lambda: len(chats.notifications) == 1)
        assert wm.tasks[task_id].review_cycle == 1
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW

        # Close rec1 (still in REVIEW) and rebind the SAME direct task to rec2.
        await service.close(rec1.id, reason="retire first worker")
        rec2, t2 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Direct round 2 replacement",
                parent_tab_id="parent-1",
                task_id=task_id,
            )
        )
        assert wm.tasks[task_id].review_cycle == 2
        assert t2.task_review_cycle == 2
        await _wait_until(lambda: len(chats.notifications) == 2)
        assert "Direct round 2 replacement" in chats.notifications[-1]["message"]

        # Manual notify from stale owner rec1 MUST reject with 409.
        with pytest.raises(SubagentError) as stale_owner_exc:
            await service.notify_parent(rec1.id, t1.turn_id)
        assert stale_owner_exc.value.status == 409

        # _turn_for_review_cycle MUST NOT fall back to an unrelated cycle's turn.
        assert lifecycle_mod._turn_for_review_cycle(rec2, 99) is None

        # 2) Failed task rebind bumps cycle and delivers replacement worker's convergence wakeup.
        def fail_once(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "fail-1" in visible:
                raise RuntimeError("boom on round 1")
            return "recovered on round 2"

        chats.turn_handler = fail_once
        rec_f1, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="fail-1",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        f_task_id = rec_f1.task_id
        assert f_task_id is not None
        await _wait_until(lambda: wm.tasks[f_task_id].status == WorkspaceTaskStatus.FAILED)
        await _wait_until(lambda: len(chats.notifications) == 3)

        await service.close(rec_f1.id, reason="retire failed worker")
        rec_f2, t_f2 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="recover-2",
                parent_tab_id="parent-1",
                task_id=f_task_id,
            )
        )
        assert wm.tasks[f_task_id].review_cycle == 2
        assert t_f2.task_review_cycle == 2
        await _wait_until(lambda: len(chats.notifications) == 4)
        assert "recovered on round 2" in chats.notifications[-1]["message"]

        # 3) Manual notify_parent while Task is WORKING on a new cycle MUST reject with 409
        #    and MUST NOT consume the new cycle's convergence claim!
        hold_c2 = asyncio.Event()

        async def hold_second_turn(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "hold-cycle-3" in visible:
                await hold_c2.wait()
            return "cycle 3 delivered"

        chats.turn_handler = hold_second_turn
        from claude_hub.models.subagent import SubagentTurnCreate

        _, t_f3 = await service.send(
            rec_f2.id, SubagentTurnCreate(prompt="hold-cycle-3", call_id="c3-hold")
        )
        assert wm.tasks[f_task_id].status == WorkspaceTaskStatus.WORKING
        assert wm.tasks[f_task_id].review_cycle == 3
        with pytest.raises(SubagentError) as working_notify_exc:
            await service.notify_parent(rec_f2.id, t_f2.turn_id)
        assert working_notify_exc.value.status == 409
        assert (f_task_id, 3) not in lifecycle_mod._convergence_claims
        hold_c2.set()
        await _wait_until(lambda: len(chats.notifications) == 5)
        assert "cycle 3 delivered" in chats.notifications[-1]["message"]
        # Stale turn t_f2 (cycle 2) MUST still reject on converged cycle 3.
        with pytest.raises(SubagentError) as stale_cycle_exc:
            await service.notify_parent(rec_f2.id, t_f2.turn_id)
        assert stale_cycle_exc.value.status == 409
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_followup_save_rollback_fail_closed_notify_sibling_isolation_and_handoff(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixes P1 #6, P1 #9, and P1 #10."""
    from claude_hub.models.schema_domains.execution import (
        TaskExecutionControl,
        TaskExecutionHandoffRequest,
    )
    from claude_hub.models.subagent import SubagentTurnCreate
    from claude_hub.services.subagent_parent_notify import format_sibling_subagent_status

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    await service.start()
    try:
        # 1) Follow-up persistence failure rolls back Task to REVIEW (no stranded WORKING).
        chats.turn_handler = lambda tab_id, text, turn_id, visible: "round 1 ok"
        rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Initial direct delivery",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        task_id = rec.task_id
        assert task_id is not None
        await _wait_until(lambda: wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW)
        prev_cycle = wm.tasks[task_id].review_cycle
        prev_turn_count = len(rec.turns)

        orig_save = service._save

        async def fail_save(*args: Any, **kwargs: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(service, "_save", fail_save)
        with pytest.raises(SubagentError) as save_exc:
            await service.send(rec.id, SubagentTurnCreate(prompt="Should roll back", call_id="rb1"))
        assert save_exc.value.status == 503
        assert len(rec.turns) == prev_turn_count
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[task_id].review_cycle == prev_cycle
        monkeypatch.setattr(service, "_save", orig_save)

        # 2) Lifecycle exception fails CLOSED (never falls through to plain unreviewed wakeup),
        #    reconciles the stranded WORKING task to FAILED + blocked wakeup, and stays silent
        #    (parent_notify_status="failed") when persistence itself fails during reconciliation.
        chats.notifications.clear()
        orig_finished = subagents_mod.on_subagent_turn_finished

        async def broken_finished(*args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("coordinator failure")

        monkeypatch.setattr(subagents_mod, "on_subagent_turn_finished", broken_finished)
        rec_fc, turn_fc = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Fail closed test",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        fc_task_id = rec_fc.task_id
        assert fc_task_id is not None
        await _wait_until(
            lambda: wm.tasks[fc_task_id].status == WorkspaceTaskStatus.FAILED
            and len(chats.notifications) == 1
        )
        assert "Review: blocked" in chats.notifications[0]["message"]
        assert "Task Status: failed" in chats.notifications[0]["message"]
        # When persistence ALSO fails during reconciliation, fail closed with zero wakeup.
        chats.notifications.clear()
        orig_ws_save_fc = wm._save_workspace_state

        def broken_ws_save(workspace_id: str) -> None:
            raise OSError("disk persistently down")

        async def broken_finished_and_disk(*args: Any, **kwargs: Any) -> bool:
            monkeypatch.setattr(wm, "_save_workspace_state", broken_ws_save)
            raise RuntimeError("coordinator failure with broken disk")

        monkeypatch.setattr(subagents_mod, "on_subagent_turn_finished", broken_finished_and_disk)
        rec_fc2, turn_fc2 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Fail closed with broken disk",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        await _wait_until(lambda: turn_fc2.parent_notify_status == "failed")
        assert len(chats.notifications) == 0
        monkeypatch.setattr(wm, "_save_workspace_state", orig_ws_save_fc)
        monkeypatch.setattr(subagents_mod, "on_subagent_turn_finished", orig_finished)

        # 3) Sibling status formatting MUST NOT leak unreviewed linked worker final_text.
        review_started = asyncio.Event()
        review_gate = asyncio.Event()

        async def hold_review(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "<task-review>" in text:
                review_started.set()
                await review_gate.wait()
                return '<task-review>{"verdict":"review_passed","summary":"ok","findings":[]}</task-review>'
            if "sibling-plain" in visible:
                return "sibling plain answer"
            return "SECRET_UNREVIEWED_PAYLOAD_DO_NOT_LEAK"

        chats.turn_handler = hold_review
        rec_gated, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Reviewed linked worker",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        await asyncio.wait_for(review_started.wait(), timeout=5.0)
        sibling_text = format_sibling_subagent_status("parent-1", exclude_subagent_ids=set())
        assert "SECRET_UNREVIEWED_PAYLOAD_DO_NOT_LEAK" not in sibling_text
        assert rec_gated.id in sibling_text
        assert "Still running" in sibling_text
        review_gate.set()
        await _wait_until(
            lambda: wm.tasks[rec_gated.task_id].human_acceptance_requested_at is not None  # type: ignore[index]
        )

        # 4) Execution handoff clears subagent_id and prevents stale subagent interference.
        t_hand = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Handoff task",
                prompt="Run",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        chats.turn_handler = lambda tab_id, text, turn_id, visible: (_ for _ in ()).throw(
            RuntimeError("failed worker")
        )
        rec_h, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Fail then handoff",
                parent_tab_id="parent-1",
                task_id=t_hand.id,
            )
        )
        await _wait_until(lambda: wm.tasks[t_hand.id].status == WorkspaceTaskStatus.FAILED)
        failed_hand = wm.tasks[t_hand.id]
        await wm.handoff_task_execution(
            "ws-demo",
            t_hand.id,
            TaskExecutionHandoffRequest(
                execution_control=TaskExecutionControl.INITIATOR,
                expected_execution_epoch=failed_hand.execution_epoch,
                expected_progress_revision=failed_hand.progress_revision,
                new_reporter_key="rk-secret-reporter-key-0123456789abcdef",
                call_id="handoff-1",
            ),
        )
        assert wm.tasks[t_hand.id].subagent_id is None
        assert wm.tasks[t_hand.id].execution_control == TaskExecutionControl.INITIATOR
        assert not lifecycle_mod.should_exempt_parent_retirement(rec_h)
        with pytest.raises(SubagentError) as handoff_send_exc:
            await service.send(rec_h.id, SubagentTurnCreate(prompt="Stale send after handoff"))
        assert handoff_send_exc.value.status == 409
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_steering_cycle_propagation_followup_outbox_and_cancel_during_review(
    env: Dict[str, Any],
) -> None:
    """Fixes P1 #11, P1 #12, and P2 #13."""
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    await service.start()
    try:
        # 1) Steering restart_with_salvage propagates task_review_cycle & does not fail Task.
        turn1_started = asyncio.Event()
        turn1_hold = asyncio.Event()

        async def steer_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "initial-slow" in visible:
                turn1_started.set()
                await turn1_hold.wait()
                return "first answer"
            return f"steered-final:{visible}"

        chats.turn_handler = steer_handler
        # Disable in-flight nudge so steer exercises restart_with_salvage and queued_boundary.
        service.runtime.nudge_tab = None

        rec_s, t_s1 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="initial-slow",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        s_task_id = rec_s.task_id
        assert s_task_id is not None
        await asyncio.wait_for(turn1_started.wait(), timeout=5.0)
        resp_rs = await service.steer(rec_s.id, "switch to plan B", restart_with_salvage=True)
        assert resp_rs.delivery == "restarted_with_salvage"
        assert len(rec_s.turns) == 2
        assert rec_s.turns[-1].task_review_cycle == t_s1.task_review_cycle == 1
        assert wm.tasks[s_task_id].status in {
            WorkspaceTaskStatus.WORKING,
            WorkspaceTaskStatus.REVIEW,
        }
        await _wait_until(lambda: wm.tasks[s_task_id].status == WorkspaceTaskStatus.REVIEW)
        assert any("steered-final" in n["message"] for n in chats.notifications)

        # 2) TaskMailbox followup with queued_boundary keeps call_id in processing_call_ids
        #    until drain_queued_boundary_steer spawns the boundary turn, and deduplicates retries.
        b_started = asyncio.Event()
        b_release = asyncio.Event()
        steer_calls: List[str] = []

        async def boundary_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "boundary-first" in visible:
                b_started.set()
                await b_release.wait()
                return "boundary first done"
            steer_calls.append(visible)
            return f"boundary second done: {visible}"

        chats.turn_handler = boundary_handler
        rec_b, t_b1 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="boundary-first",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        b_task_id = rec_b.task_id
        assert b_task_id is not None
        await asyncio.wait_for(b_started.wait(), timeout=5.0)

        # Stage and deliver a followup concurrently twice with the same call_id.
        wm.tasks[b_task_id] = wm.tasks[b_task_id].model_copy(
            update={"pending_call_ids": ["fu-boundary-1"]}
        )
        await asyncio.gather(
            lifecycle_mod.deliver_task_followup_to_subagent(
                wm, b_task_id, "please include tests", call_id="fu-boundary-1"
            ),
            lifecycle_mod.deliver_task_followup_to_subagent(
                wm, b_task_id, "please include tests", call_id="fu-boundary-1"
            ),
        )
        # Must only queue once and remain in processing_call_ids (NOT delivered yet!).
        assert len(service._pending_boundary_steers.get(rec_b.id, [])) == 1
        assert "fu-boundary-1" in wm.tasks[b_task_id].processing_call_ids
        assert "fu-boundary-1" not in wm.tasks[b_task_id].delivered_call_ids

        # Releasing turn 1 drains the boundary steer, propagates task_review_cycle, and ACKs call_id.
        b_release.set()
        await _wait_until(lambda: wm.tasks[b_task_id].status == WorkspaceTaskStatus.REVIEW)
        assert len(rec_b.turns) == 2
        assert rec_b.turns[-1].task_review_cycle == t_b1.task_review_cycle == 1
        assert "fu-boundary-1" in wm.tasks[b_task_id].delivered_call_ids
        assert "fu-boundary-1" not in wm.tasks[b_task_id].processing_call_ids
        assert len(steer_calls) == 1

        # 3) Discarded queued_boundary steer on turn failure releases call_id back to pending!
        bf_started = asyncio.Event()
        bf_release = asyncio.Event()

        async def boundary_fail_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            bf_started.set()
            await bf_release.wait()
            raise RuntimeError("worker crashed before boundary")

        chats.turn_handler = boundary_fail_handler
        rec_bf, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="will-fail-with-boundary",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        bf_task_id = rec_bf.task_id
        assert bf_task_id is not None
        await asyncio.wait_for(bf_started.wait(), timeout=5.0)
        wm.tasks[bf_task_id] = wm.tasks[bf_task_id].model_copy(
            update={"pending_call_ids": ["fu-lost-1"]}
        )
        await lifecycle_mod.deliver_task_followup_to_subagent(
            wm, bf_task_id, "lost instruction", call_id="fu-lost-1"
        )
        assert "fu-lost-1" in wm.tasks[bf_task_id].processing_call_ids
        bf_release.set()
        await _wait_until(lambda: wm.tasks[bf_task_id].status == WorkspaceTaskStatus.FAILED)
        assert "fu-lost-1" not in wm.tasks[bf_task_id].delivered_call_ids
        assert "fu-lost-1" not in wm.tasks[bf_task_id].processing_call_ids
        assert "fu-lost-1" in wm.tasks[bf_task_id].pending_call_ids

        # 4) Explicit cancel() during active blind review cancels reviewer, retires notify, fails Task.
        rev_started = asyncio.Event()
        rev_hold = asyncio.Event()

        async def hold_rev(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "<task-review>" in text:
                rev_started.set()
                await rev_hold.wait()
                return '<task-review>{"verdict":"review_passed","summary":"ok","findings":[]}</task-review>'
            return "worker complete"

        chats.turn_handler = hold_rev
        rec_cr, turn_cr = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Cancel while reviewing",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        cr_task_id = rec_cr.task_id
        assert cr_task_id is not None
        await asyncio.wait_for(rev_started.wait(), timeout=5.0)
        assert lifecycle_mod.is_task_review_in_flight(wm, wm.tasks[cr_task_id])
        await service.cancel(rec_cr.id)
        assert wm.tasks[cr_task_id].status == WorkspaceTaskStatus.FAILED
        assert "cancelled" in (wm.tasks[cr_task_id].failure_reason or "").lower()
        assert turn_cr.parent_notify_status == "skipped"
        rev_hold.set()
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_git_porcelain_unstaged_file_reviewer_metadata_and_readonly_auto_done(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixes P2 #14, P2 #15, and P2 #16."""
    from claude_hub.models import (
        AgentReport,
        AgentReportState,
        ManagedSession,
        ManagedSessionStatus,
        WorkspaceSessionRole,
    )

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    # 1) Git porcelain first unstaged file (" M README.md") MUST NOT lose its first character!
    readme = repo_dir / "README.md"
    readme.write_text("# modified unstaged\n", encoding="utf-8")
    (repo_dir / "untracked.txt").write_text("new file\n", encoding="utf-8")
    snap = await lifecycle_mod.collect_git_delivery_snapshot(str(repo_dir))
    assert "README.md" in snap.changed_files
    assert "EADME.md" not in snap.changed_files
    assert "untracked.txt" in snap.changed_files
    assert snap.dirty_count == 2
    # Restore repo clean state
    subprocess.run(["git", "checkout", "--", "README.md"], cwd=repo_dir, check=True)
    (repo_dir / "untracked.txt").unlink()

    await service.start()
    try:
        # 2) Binding an existing CODEX task with a CLAUDE subagent updates task metadata for review.
        existing_task = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Metadata sync task",
                prompt="Check provider independence",
                agent_type=AgentType.CODEX,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        chats.turn_handler = lambda tab_id, text, turn_id, visible: "done"
        rec_meta, turn_meta = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                model="claude-opus-4-6",
                prompt="Execute with claude",
                parent_tab_id="parent-1",
                task_id=existing_task.id,
            )
        )
        await _wait_until(lambda: wm.tasks[existing_task.id].status == WorkspaceTaskStatus.REVIEW)
        await _wait_until(lambda: len(chats.notifications) == 1)
        assert wm.tasks[existing_task.id].agent_type == AgentType.CLAUDE
        assert wm.tasks[existing_task.id].model == "claude-opus-4-6"

        # 3) Read-only auto-completion transitioning Task -> DONE closes linked subagent after wakeup.
        chats.notifications.clear()

        async def auto_complete_effect(
            task_id: str, reviewer_id: str, report: Any, **kwargs: Any
        ) -> None:
            now = datetime.now(timezone.utc)
            wm.tasks[task_id] = wm.tasks[task_id].model_copy(
                update={
                    "status": WorkspaceTaskStatus.DONE,
                    "completed_at": now,
                    "closed_reason": "readonly_auto_completed",
                    "updated_at": now,
                }
            )

        monkeypatch.setattr(wm, "_after_review_passed_effects", auto_complete_effect)
        monkeypatch.setattr(wm, "_start_subagent_task_review", lambda *a, **kw: None)
        rec_ro, turn_ro = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Readonly audit",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        ro_task_id = rec_ro.task_id
        assert ro_task_id is not None

        # Let worker complete; simulate reviewer verdict via _handle_review_report directly.
        await _wait_until(lambda: turn_ro.status == SubagentTurnStatus.COMPLETED)
        now = datetime.now(timezone.utc)
        wm.tasks[ro_task_id] = wm.tasks[ro_task_id].model_copy(
            update={
                "status": WorkspaceTaskStatus.REVIEW,
                "review_requested_at": now,
                "updated_at": now,
            }
        )
        reviewer_sess = ManagedSession(
            id="rev-auto-done",
            workspace_id="ws-demo",
            tab_id="rev-tab",
            role=WorkspaceSessionRole.REVIEWER,
            agent_type=AgentType.CODEX,
            status=ManagedSessionStatus.WORKING,
            title="Reviewer",
            workspace_path=str(repo_dir),
            tmux_session="",
            created_at=now,
            updated_at=now,
        )
        wm.sessions[reviewer_sess.id] = reviewer_sess
        pass_report = AgentReport(
            id="rep-ro-pass",
            workspace_id="ws-demo",
            task_id=ro_task_id,
            session_id=reviewer_sess.id,
            state=AgentReportState.REVIEW_PASSED,
            message="Readonly review passed",
            review_cycle=wm.tasks[ro_task_id].review_cycle,
            created_at=now,
        )
        wm.reports[pass_report.id] = pass_report
        await wm._handle_review_report(wm.tasks[ro_task_id], reviewer_sess, pass_report)

        assert wm.tasks[ro_task_id].status == WorkspaceTaskStatus.DONE
        assert len(chats.notifications) == 1
        assert "Review: passed" in chats.notifications[0]["message"]
        assert service.get(rec_ro.id).closed is True
        assert "auto" in (service.get(rec_ro.id).close_reason or "").lower()
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_r3_timeout_salvage_guard_abort_provisioning_subdir_worktree_and_cas(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R3-01, R3-02, R3-03, R3-06, and R3-16."""
    from claude_hub.models.subagent import SubagentSalvageDigest, SubagentTurnCreate
    from claude_hub.services.work_pipeline import verify_isolated_linked_worktree

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    # R3-03: Primary checkout subdirectory MUST be rejected by verify_isolated_linked_worktree!
    subdir = repo_dir / "nested_subdir"
    subdir.mkdir(exist_ok=True)
    with pytest.raises(RuntimeError, match="subdirectory|primary checkout"):
        await verify_isolated_linked_worktree(str(repo_dir), subdir)

    await service.start()
    try:
        # R3-01: Timeout claims _finalizing_turns BEFORE awaiting collect_salvage so send() gets 409.
        salvage_entered = asyncio.Event()
        salvage_release = asyncio.Event()

        async def slow_salvage(
            record: Subagent, turn: SubagentTurn, ids: Any
        ) -> SubagentSalvageDigest:
            salvage_entered.set()
            await salvage_release.wait()
            return SubagentSalvageDigest(elapsed_seconds=5.0)

        service.runtime.collect_salvage = slow_salvage

        async def timeout_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            raise TimeoutError("timed out")

        chats.turn_handler = timeout_handler
        rec_to, turn_to = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Timeout during salvage",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
                keep=True,
            )
        )
        await asyncio.wait_for(salvage_entered.wait(), timeout=5.0)
        assert turn_to.status == SubagentTurnStatus.TIMEOUT
        with pytest.raises(SubagentError) as send_exc:
            await service.send(rec_to.id, SubagentTurnCreate(prompt="Overlap during salvage"))
        assert send_exc.value.status == 409
        assert "finalizing" in send_exc.value.detail.lower()
        salvage_release.set()
        await _wait_until(lambda: wm.tasks[rec_to.task_id].status == WorkspaceTaskStatus.FAILED)  # type: ignore[index]
        service.runtime.collect_salvage = None

        # R3-02: Manual abort during existing-task provisioning MUST NOT be overwritten by Phase 3!
        t_ab = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Abort during provisioning",
                prompt="Fix",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
                auto_worktree=True,
            ),
        )
        orig_provision = lifecycle_mod.provision_task_worktree

        async def abort_during_provision(workspace: Any, task: WorkspaceTask) -> Tuple[str, str]:
            wt_path, wt_branch = await orig_provision(workspace, task)
            now = datetime.now(timezone.utc)
            wm.tasks[task.id] = wm.tasks[task.id].model_copy(
                update={
                    "manual_aborted_at": now,
                    "manual_abort_reason": "user aborted mid-provision",
                    "updated_at": now,
                }
            )
            return wt_path, wt_branch

        monkeypatch.setattr(lifecycle_mod, "provision_task_worktree", abort_during_provision)
        with pytest.raises(SubagentError) as ab_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Should abort",
                    parent_tab_id="parent-1",
                    task_id=t_ab.id,
                    task_worktree=True,
                )
            )
        assert ab_exc.value.status == 409
        assert wm.tasks[t_ab.id].manual_aborted_at is not None
        assert wm.tasks[t_ab.id].status == WorkspaceTaskStatus.TODO
        monkeypatch.setattr(lifecycle_mod, "provision_task_worktree", orig_provision)

        # R3-06: Workspace persistence error during Phase 3 restores snapshot cleanly.
        t_save = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Save failure rollback",
                prompt="Fix",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        orig_ws_save = wm._save_workspace_state

        def fail_ws_save(workspace_id: str) -> None:
            raise OSError("sqlite locked")

        monkeypatch.setattr(wm, "_save_workspace_state", fail_ws_save)
        with pytest.raises(SubagentError) as ws_save_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Should restore snapshot",
                    parent_tab_id="parent-1",
                    task_id=t_save.id,
                )
            )
        assert ws_save_exc.value.status == 503
        assert "sqlite locked" in ws_save_exc.value.detail
        monkeypatch.setattr(wm, "_save_workspace_state", orig_ws_save)
        assert wm.tasks[t_save.id].status == WorkspaceTaskStatus.TODO
        assert wm.tasks[t_save.id].subagent_id is None
        assert len(lifecycle_mod._pending_task_reservations) == 0

        # R3-16: CAS mismatch makes ZERO mutation (even to subagent_id), and metadata-preserving
        # rollback restores all prior lifecycle fields while keeping concurrent title edit.
        t_cas = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Original title",
                prompt="Work",
                agent_type=AgentType.CODEX,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        now = datetime.now(timezone.utc)
        wm.tasks[t_cas.id] = wm.tasks[t_cas.id].model_copy(
            update={
                "status": WorkspaceTaskStatus.FAILED,
                "failed_at": now,
                "failure_reason": "previous error preserved",
                "updated_at": now,
            }
        )
        prep_cas = await lifecycle_mod.prepare_task_for_subagent(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Retry",
                parent_tab_id="parent-1",
                task_id=t_cas.id,
            ),
            subagent_id="sa-cas-test",
            parent=chats.tabs["parent-1"],
            cwd=str(repo_dir),
            agent_type=AgentType.CLAUDE,
            model="claude-opus-4-6",
            effort=None,
            fast=None,
            attribution=("ws-demo", "demo"),
            error_cls=SubagentError,
        )
        assert prep_cas is not None
        # Concurrent metadata edit while still WORKING on same cycle -> rollback preserves title
        # AND restores prior FAILED status, failure_reason, and CODEX provider!
        wm.tasks[t_cas.id] = wm.tasks[t_cas.id].model_copy(
            update={"title": "Edited title", "updated_at": datetime.now(timezone.utc)}
        )
        await lifecycle_mod.rollback_prepared_task(prep_cas, subagent_id="sa-cas-test")
        restored = wm.tasks[t_cas.id]
        assert restored.title == "Edited title"
        assert restored.status == WorkspaceTaskStatus.FAILED
        assert restored.failure_reason == "previous error preserved"
        assert restored.agent_type == AgentType.CODEX
        assert restored.subagent_id is None

        # CAS mismatch (moved to REVIEW concurrently) MUST NOT mutate even subagent_id!
        prep_mismatch = await lifecycle_mod.prepare_task_for_subagent(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Retry 2",
                parent_tab_id="parent-1",
                task_id=t_cas.id,
            ),
            subagent_id="sa-cas-mismatch",
            parent=chats.tabs["parent-1"],
            cwd=str(repo_dir),
            agent_type=AgentType.CLAUDE,
            model=None,
            effort=None,
            fast=None,
            attribution=("ws-demo", "demo"),
            error_cls=SubagentError,
        )
        assert prep_mismatch is not None
        wm.tasks[t_cas.id] = wm.tasks[t_cas.id].model_copy(
            update={"status": WorkspaceTaskStatus.REVIEW}
        )
        await lifecycle_mod.rollback_prepared_task(prep_mismatch, subagent_id="sa-cas-mismatch")
        assert wm.tasks[t_cas.id].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[t_cas.id].subagent_id == "sa-cas-mismatch"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_r3_followup_preserves_reviewer_on_error_and_cancel_enables_handoff(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R3-04, R3-05, and R3-13."""
    from claude_hub.models.schema_domains.execution import (
        TaskExecutionControl,
        TaskExecutionHandoffRequest,
    )
    from claude_hub.models.subagent import SubagentTurnCreate

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    await service.start()
    try:
        # R3-04: Failed send() persistence MUST NOT cancel active blind review or leave reports!
        rev_started = asyncio.Event()
        rev_hold = asyncio.Event()

        async def hold_rev(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "<task-review>" in text:
                rev_started.set()
                await rev_hold.wait()
                return '<task-review>{"verdict":"review_passed","summary":"ok","findings":[]}</task-review>'
            return "worker complete"

        chats.turn_handler = hold_rev
        rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Reviewed work",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        task_id = rec.task_id
        assert task_id is not None
        await asyncio.wait_for(rev_started.wait(), timeout=5.0)
        review_bg = wm._subagent_review_tasks.get(task_id)
        assert review_bg is not None and not review_bg.done()
        report_count_before = len(wm.reports)
        mailbox_count_before = len(wm.task_mailbox.to_dict("ws-demo")["task_events"])

        orig_save = service._save

        async def fail_save(*args: Any, **kwargs: Any) -> None:
            raise OSError("disk full during followup")

        monkeypatch.setattr(service, "_save", fail_save)
        with pytest.raises(SubagentError) as save_exc:
            await service.send(rec.id, SubagentTurnCreate(prompt="Failing followup", call_id="f1"))
        assert save_exc.value.status == 503
        monkeypatch.setattr(service, "_save", orig_save)

        # Reviewer MUST still be alive (not cancelled), Task still REVIEW, no extra reports/events!
        assert not review_bg.cancelled() and not review_bg.done()
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW
        assert len(wm.reports) == report_count_before
        assert len(wm.task_mailbox.to_dict("ws-demo")["task_events"]) == mailbox_count_before

        # R3-05: Cancelling send() during confirm_task_followup_for_spawn rolls back Task & turn!
        confirm_entered = asyncio.Event()
        confirm_hold = asyncio.Event()
        orig_confirm = subagents_mod.confirm_task_followup_for_spawn

        async def slow_confirm(*args: Any, **kwargs: Any) -> bool:
            confirm_entered.set()
            await confirm_hold.wait()
            return await orig_confirm(*args, **kwargs)

        monkeypatch.setattr(subagents_mod, "confirm_task_followup_for_spawn", slow_confirm)
        send_coro = asyncio.create_task(
            service.send(rec.id, SubagentTurnCreate(prompt="Cancel during confirm", call_id="f2"))
        )
        await asyncio.wait_for(confirm_entered.wait(), timeout=5.0)
        send_coro.cancel()
        with pytest.raises(asyncio.CancelledError):
            await send_coro
        monkeypatch.setattr(subagents_mod, "confirm_task_followup_for_spawn", orig_confirm)
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW
        assert not any(t.call_id == "f2" for t in rec.turns)
        assert not review_bg.cancelled()

        # R3-13: Cancelling active blind review via service.cancel() reconciles review_completed_at
        # and review_session_id so subsequent FAILED task handoff succeeds cleanly!
        await service.cancel(rec.id)
        failed_task = wm.tasks[task_id]
        assert failed_task.status == WorkspaceTaskStatus.FAILED
        assert failed_task.review_completed_at is not None
        assert failed_task.review_session_id is None
        await wm.handoff_task_execution(
            "ws-demo",
            task_id,
            TaskExecutionHandoffRequest(
                execution_control=TaskExecutionControl.INITIATOR,
                expected_execution_epoch=failed_task.execution_epoch,
                expected_progress_revision=failed_task.progress_revision,
                new_reporter_key="rk-quiescent-handoff-key-0123456789abcd",
                call_id="handoff-after-cancel-review",
            ),
        )
        assert wm.tasks[task_id].execution_control == TaskExecutionControl.INITIATOR
        assert wm.tasks[task_id].subagent_id is None
        rev_hold.set()
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_r3_verdict_cycle_fence_reviewed_unavailable_closed_accept_and_surface(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R3-07, R3-11, R3-12, R3-14, and R3-15."""
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    await service.start()
    try:
        # R3-14: Unsupported provider (TRAEX) is rejected explicitly (400), never saved as CODEX.
        with pytest.raises(SubagentError) as traex_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.TRAEX,
                    prompt="Unsupported provider",
                    parent_tab_id="parent-1",
                    create_task=True,
                    task_mode="direct",
                )
            )
        assert traex_exc.value.status == 400

        # Existing TERMINAL-surface task gets normalized to CHAT when bound to a Chat subagent.
        term_task = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Terminal surface task",
                prompt="Run",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.TERMINAL,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        chats.turn_handler = lambda tab_id, text, turn_id, visible: "chat done"
        rec_surf, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CURSOR,
                prompt="Take over terminal task",
                parent_tab_id="parent-1",
                task_id=term_task.id,
            )
        )
        assert wm.tasks[term_task.id].session_kind == SessionKind.CHAT
        assert wm.tasks[term_task.id].agent_type == AgentType.CURSOR
        await _wait_until(lambda: wm.tasks[term_task.id].status == WorkspaceTaskStatus.REVIEW)

        # R3-11: Closed subagent with reciprocal task.subagent_id MUST NOT accept or stay exempt.
        await service.close(rec_surf.id, reason="closed before accept")
        assert not lifecycle_mod.should_exempt_parent_retirement(rec_surf)
        with pytest.raises(SubagentError) as closed_acc:
            await service.accept_task(rec_surf.id)
        assert closed_acc.value.status == 409

        # R3-12: Unavailable blind review on a REVIEWED task MUST NOT grant approval eligibility!
        chats.notifications.clear()
        monkeypatch.setattr(wm, "_get_live_subagent_service", lambda: None)
        rec_unavail, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Reviewed with unavailable review service",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        unavail_task_id = rec_unavail.task_id
        assert unavail_task_id is not None
        await _wait_until(lambda: wm.tasks[unavail_task_id].status == WorkspaceTaskStatus.REVIEW)
        await _wait_until(lambda: len(chats.notifications) == 1)
        unavail_task = wm.tasks[unavail_task_id]
        assert unavail_task.human_acceptance_requested_at is None
        assert unavail_task.review_skipped_at is None
        assert not lifecycle_mod.is_task_pending_approval(unavail_task)
        assert "Review: blocked" in chats.notifications[0]["message"]
        with pytest.raises(SubagentError) as blocked_acc:
            await service.accept_task(rec_unavail.id)
        assert blocked_acc.value.status == 409
        monkeypatch.setattr(wm, "_get_live_subagent_service", lambda: service)

        # R3-07: Old cycle-1 verdict cannot consume cycle-2 convergence claim!
        t_fence = wm.tasks[unavail_task_id]
        wm.tasks[unavail_task_id] = t_fence.model_copy(
            update={
                "review_cycle": 2,
                "status": WorkspaceTaskStatus.REVIEW,
                "human_acceptance_requested_at": datetime.now(timezone.utc),
            }
        )
        stale_out = await lifecycle_mod.on_task_review_converged(
            wm.tasks[unavail_task_id],
            verdict="passed",
            summary="stale cycle 1 verdict",
            expected_review_cycle=1,
            expected_execution_epoch=t_fence.execution_epoch,
        )
        assert stale_out is None
        assert (unavail_task_id, 2) not in lifecycle_mod._convergence_claims

        # R3-15: Manual notification rejects superseded intermediate boundary turn in same cycle!
        service.runtime.nudge_tab = None
        b_started = asyncio.Event()
        b_release = asyncio.Event()

        async def boundary_turns(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "step-1" in visible:
                b_started.set()
                await b_release.wait()
                return "intermediate answer"
            return "final boundary answer"

        chats.turn_handler = boundary_turns
        rec_m, turn_m1 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="step-1",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        await asyncio.wait_for(b_started.wait(), timeout=5.0)
        await service.steer(rec_m.id, "step-2 finish")
        b_release.set()
        await _wait_until(lambda: wm.tasks[rec_m.task_id].status == WorkspaceTaskStatus.REVIEW)  # type: ignore[index]
        assert len(rec_m.turns) == 2
        assert rec_m.turns[0].task_review_cycle == rec_m.turns[1].task_review_cycle == 1
        with pytest.raises(SubagentError) as sup_exc:
            await service.notify_parent(rec_m.id, turn_m1.turn_id)
        assert sup_exc.value.status == 409
        assert "superseded" in sup_exc.value.detail.lower()
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_r3_startup_processing_recovery_atomic_boundary_and_cancel_live_turn(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R3-08, R3-09, R3-10, and R3-17."""
    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    # R3-10: Startup recovers sessionless processing_call_ids from durable turn history.
    rec_task = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Processing recovery task",
            prompt="Run",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.DIRECT,
        ),
    )
    now = datetime.now(timezone.utc)
    wm.tasks[rec_task.id] = rec_task.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "subagent_id": "sa-proc-rec",
            "processing_call_ids": ["cid-persisted", "cid-lost"],
            "human_acceptance_requested_at": now,
            "review_skipped_at": now,
        }
    )
    chats.add_tab(
        "tab-proc-rec", cwd=str(repo_dir), subagent_id="sa-proc-rec", parent_tab_id="parent-1"
    )
    service._subagents["sa-proc-rec"] = Subagent(
        id="sa-proc-rec",
        tab_id="tab-proc-rec",
        parent_tab_id="parent-1",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo_dir),
        name="ProcRec",
        keep=False,
        created_at=now,
        task_id=rec_task.id,
        task_execution_epoch=1,
        turns=[
            SubagentTurn(
                turn_id="t-proc-1",
                call_id="cid-persisted",
                status=SubagentTurnStatus.COMPLETED,
                final_text="persisted turn",
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
                task_review_cycle=1,
            )
        ],
    )
    await service._save()
    service._subagents.clear()
    await service.start()
    try:
        recovered = wm.tasks[rec_task.id]
        assert recovered.processing_call_ids == []
        assert "cid-persisted" in recovered.delivered_call_ids
        assert "cid-lost" in recovered.uncertain_call_ids
        assert "cid-lost" not in recovered.delivered_call_ids

        # R3-09: Atomic boundary registration — if turn fails during steer's _save(),
        # BOTH boundary text AND call_id are released together back to pending_call_ids!
        service.runtime.nudge_tab = None
        f_started = asyncio.Event()
        f_release = asyncio.Event()

        async def fail_on_signal(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            f_started.set()
            await f_release.wait()
            raise RuntimeError("crashed during boundary steer save")

        chats.turn_handler = fail_on_signal
        rec_at, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="atomic boundary",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        at_task_id = rec_at.task_id
        assert at_task_id is not None
        await asyncio.wait_for(f_started.wait(), timeout=5.0)
        wm.tasks[at_task_id] = wm.tasks[at_task_id].model_copy(
            update={"pending_call_ids": ["cid-atomic-race"]}
        )

        orig_save = service._save
        triggered = False

        async def trigger_fail_during_steer_save(*args: Any, **kwargs: Any) -> None:
            nonlocal triggered
            if not triggered and service._pending_boundary_steers.get(rec_at.id):
                triggered = True
                f_release.set()
                await asyncio.sleep(0.05)
            await orig_save(*args, **kwargs)

        monkeypatch.setattr(service, "_save", trigger_fail_during_steer_save)
        await lifecycle_mod.deliver_task_followup_to_subagent(
            wm, at_task_id, "atomic instruction", call_id="cid-atomic-race"
        )
        monkeypatch.setattr(service, "_save", orig_save)
        await _wait_until(lambda: wm.tasks[at_task_id].status == WorkspaceTaskStatus.FAILED)
        assert "cid-atomic-race" not in wm.tasks[at_task_id].processing_call_ids
        assert "cid-atomic-race" not in wm.tasks[at_task_id].delivered_call_ids
        assert "cid-atomic-race" in wm.tasks[at_task_id].pending_call_ids

        # R3-08 & R3-17: _cancel_running never cancels a newly spawned live turn, and
        # restart_with_salvage refuses overlapping spawn if previous turn did not terminate!
        stuck_started = asyncio.Event()
        stuck_release = asyncio.Event()

        async def uninterruptible_turn(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            stuck_started.set()
            while not stuck_release.is_set():
                try:
                    await stuck_release.wait()
                except asyncio.CancelledError:
                    pass
            return "finally done"

        chats.turn_handler = uninterruptible_turn
        monkeypatch.setattr(subagents_mod, "_CANCEL_JOIN_SECONDS", 0.05)
        rec_st, t_st = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="stubborn worker",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        await asyncio.wait_for(stuck_started.wait(), timeout=5.0)
        with pytest.raises(SubagentError) as overlap_exc:
            await service.steer(rec_st.id, "restart now", restart_with_salvage=True)
        assert overlap_exc.value.status == 409
        assert "overlapping" in overlap_exc.value.detail.lower()
        assert len(rec_st.turns) == 1
        assert t_st.status == SubagentTurnStatus.RUNNING
        stuck_release.set()
        await _wait_until(lambda: t_st.status == SubagentTurnStatus.COMPLETED)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_r4_pending_spawn_cancel_threaded_save_cancel_and_grace_close_fence(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R4-01, R4-02, and R4-06."""
    from claude_hub.models.subagent import SubagentTurnCreate

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    await service.start()
    try:
        # R4-01: Concurrent cancel() during send()'s _save() invalidates the pending turn;
        # send() MUST abort with 409 and NEVER call _spawn() on a CANCELLED turn!
        chats.turn_handler = lambda tab_id, text, turn_id, visible: "round 1 ok"
        rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Initial",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
                keep=True,
            )
        )
        task_id = rec.task_id
        assert task_id is not None
        await _wait_until(lambda: wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW)

        save_entered = asyncio.Event()
        save_release = asyncio.Event()
        orig_save = service._save
        spawned_turns: List[SubagentTurn] = []
        orig_spawn = service._spawn

        def spy_spawn(r: Subagent, t: SubagentTurn, text: str, visible: str) -> None:
            spawned_turns.append(t)
            orig_spawn(r, t, text, visible)

        monkeypatch.setattr(service, "_spawn", spy_spawn)

        async def hold_once_save(*args: Any, **kwargs: Any) -> None:
            if not save_entered.is_set() and any(t.call_id == "r4-cancel-race" for t in rec.turns):
                save_entered.set()
                await save_release.wait()
            await orig_save(*args, **kwargs)

        monkeypatch.setattr(service, "_save", hold_once_save)
        send_task = asyncio.create_task(
            service.send(
                rec.id, SubagentTurnCreate(prompt="Will be cancelled", call_id="r4-cancel-race")
            )
        )
        await asyncio.wait_for(save_entered.wait(), timeout=5.0)
        await service.cancel(rec.id)
        save_release.set()
        with pytest.raises(SubagentError) as cancel_send_exc:
            await send_task
        assert cancel_send_exc.value.status == 409
        assert not any(t.call_id == "r4-cancel-race" for t in spawned_turns)
        assert not any(t.call_id == "r4-cancel-race" for t in rec.turns)
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW
        monkeypatch.setattr(service, "_save", orig_save)
        monkeypatch.setattr(service, "_spawn", orig_spawn)

        # R4-02: Cancelling send() while the real threaded write_document is executing
        # MUST run a compensating shielded save so disk contains ZERO phantom RUNNING turns!
        import threading

        write_entered = threading.Event()
        write_release = threading.Event()
        orig_write_doc = subagents_mod.write_document

        def slow_write_document(path: Path, payload: Any) -> None:
            orig_write_doc(path, payload)
            if not write_entered.is_set() and isinstance(payload, dict):
                sub_map = payload.get("subagents", {})
                records = sub_map.values() if isinstance(sub_map, dict) else sub_map
                if any(
                    any(t.get("call_id") == "r4-thread-cancel" for t in s.get("turns", []))
                    for s in records
                    if isinstance(s, dict)
                ):
                    write_entered.set()
                    write_release.wait(timeout=5.0)

        monkeypatch.setattr(subagents_mod, "write_document", slow_write_document)
        send_cancel_task = asyncio.create_task(
            service.send(
                rec.id,
                SubagentTurnCreate(prompt="Thread cancel", call_id="r4-thread-cancel"),
            )
        )
        await _wait_until(lambda: write_entered.is_set())
        send_cancel_task.cancel()
        write_release.set()
        with pytest.raises(asyncio.CancelledError):
            await send_cancel_task
        monkeypatch.setattr(subagents_mod, "write_document", orig_write_doc)
        # Disk state MUST NOT contain the phantom unspawned turn!
        persisted_doc = subagents_mod.read_document(service.path)
        sub_map = persisted_doc["subagents"]
        persisted_rec = (
            sub_map[rec.id]
            if isinstance(sub_map, dict)
            else next(s for s in sub_map if s["id"] == rec.id)
        )
        assert not any(t.get("call_id") == "r4-thread-cancel" for t in persisted_rec["turns"])
        assert not any(t.call_id == "r4-thread-cancel" for t in rec.turns)

        # R4-06: Delayed _close_after_grace after a failed non-kept linked turn MUST NOT
        # close the record or kill a replacement turn launched by continue_subagent_task!
        service.archive_grace_seconds = 0.08
        attempt = 0

        async def fail_then_succeed(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                raise RuntimeError("transient fail on round 1")
            await asyncio.sleep(0.15)
            return "continued turn succeeded after grace window"

        chats.turn_handler = fail_then_succeed
        rec_g, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Non-kept linked worker",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
                keep=False,
            )
        )
        g_task_id = rec_g.task_id
        assert g_task_id is not None
        await _wait_until(lambda: wm.tasks[g_task_id].status == WorkspaceTaskStatus.FAILED)
        # Grace-close timer is now armed (~80ms). Immediately continue the FAILED task!
        await lifecycle_mod.continue_subagent_task(
            wm, wm.tasks[g_task_id], "Please retry now", call_id="r4-grace-cont"
        )
        # Wait past the 80ms grace timer AND the 150ms replacement turn duration.
        await _wait_until(lambda: wm.tasks[g_task_id].status == WorkspaceTaskStatus.REVIEW)
        assert service.get(rec_g.id).closed is False
        assert rec_g.turns[-1].status == SubagentTurnStatus.COMPLETED
        service.archive_grace_seconds = 0.0
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_r4_followup_preserves_reviewer_verdict_continue_cancel_and_finalization_followup(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R4-03, R4-04, and R4-11."""
    from claude_hub.models.subagent import SubagentTurnCreate

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    await service.start()
    try:
        # R4-04: While send() awaits _save(), an in-flight blind reviewer finishes and commits
        # REVIEW_PASSED; send()'s failed _save() MUST preserve the committed REVIEW_PASSED verdict!
        rev_started = asyncio.Event()
        rev_release = asyncio.Event()

        async def review_finish_during_save(
            tab_id: str, text: str, turn_id: str, visible: str
        ) -> str:
            if "<task-review>" in text:
                rev_started.set()
                await rev_release.wait()
                return '<task-review>{"verdict":"review_passed","summary":"passed during save","findings":[]}</task-review>'
            return "worker done"

        chats.turn_handler = review_finish_during_save
        rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Reviewed work R4-04",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        task_id = rec.task_id
        assert task_id is not None
        await asyncio.wait_for(rev_started.wait(), timeout=5.0)
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW

        orig_save = service._save
        triggered_save_fail = False

        async def fail_save_after_review_commits(*args: Any, **kwargs: Any) -> None:
            nonlocal triggered_save_fail
            if not triggered_save_fail and any(t.call_id == "r4-rev-race" for t in rec.turns):
                triggered_save_fail = True
                # Release the blind reviewer so it finishes and commits REVIEW_PASSED
                # BEFORE our turn save fails!
                rev_release.set()
                await _wait_until(
                    lambda: wm.tasks[task_id].human_acceptance_requested_at is not None
                )
                raise OSError("save failed after reviewer committed")
            await orig_save(*args, **kwargs)

        monkeypatch.setattr(service, "_save", fail_save_after_review_commits)
        with pytest.raises(SubagentError) as save_exc:
            await service.send(
                rec.id, SubagentTurnCreate(prompt="Late send", call_id="r4-rev-race")
            )
        assert save_exc.value.status == 503
        monkeypatch.setattr(service, "_save", orig_save)
        # Verdict MUST be preserved (NOT discarded, Task is pending approval!).
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[task_id].human_acceptance_requested_at is not None
        assert lifecycle_mod.is_task_pending_approval(wm.tasks[task_id])

        # R4-03: Cancelling continue_subagent_task during post-commit service._save()
        # MUST release call_id AND reconcile the reserved cycle to FAILED (never strand WORKING)!
        rec.turns[-1].parent_notify_status = "pending"
        wm.tasks[task_id] = wm.tasks[task_id].model_copy(
            update={"pending_call_ids": ["r4-cont-cancel"]}
        )
        cont_save_entered = asyncio.Event()
        cont_save_hold = asyncio.Event()

        async def hold_cont_save(*args: Any, **kwargs: Any) -> None:
            cont_save_entered.set()
            await cont_save_hold.wait()
            await orig_save(*args, **kwargs)

        monkeypatch.setattr(service, "_save", hold_cont_save)
        cont_coro = asyncio.create_task(
            lifecycle_mod.continue_subagent_task(
                wm, wm.tasks[task_id], "Rework message", call_id="r4-cont-cancel"
            )
        )
        await asyncio.wait_for(cont_save_entered.wait(), timeout=5.0)
        cont_coro.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cont_coro
        monkeypatch.setattr(service, "_save", orig_save)
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.FAILED
        assert "r4-cont-cancel" not in wm.tasks[task_id].processing_call_ids
        assert "r4-cont-cancel" in wm.tasks[task_id].pending_call_ids

        # R4-11: Task followup during post-turn finalization MUST NOT raise SubagentError (500);
        # it defers cleanly while keeping call_id in pending_call_ids, then drains after finalization!
        git_entered = asyncio.Event()
        git_release = asyncio.Event()
        orig_git = lifecycle_mod.collect_git_delivery_snapshot

        async def slow_git(cwd: Optional[str]) -> Any:
            if not git_entered.is_set():
                git_entered.set()
                await git_release.wait()
            return await orig_git(cwd)

        monkeypatch.setattr(lifecycle_mod, "collect_git_delivery_snapshot", slow_git)
        chats.turn_handler = lambda tab_id, text, turn_id, visible: f"done:{visible}"
        rec_fin, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Finalizing followup test",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        fin_task_id = rec_fin.task_id
        assert fin_task_id is not None
        await asyncio.wait_for(git_entered.wait(), timeout=5.0)
        # Deliver committed followup while rec_fin is inside _finalizing_turns!
        await wm.followup_task(
            "ws-demo",
            fin_task_id,
            "Follow up right after turn 1",
            call_id="r4-fin-fu-1",
        )
        # Must NOT have raised, and call_id remains pending until finalization drains it!
        assert "r4-fin-fu-1" in wm.tasks[fin_task_id].pending_call_ids
        assert "r4-fin-fu-1" not in wm.tasks[fin_task_id].processing_call_ids
        git_release.set()
        # Once finalization finishes, deferred followup drains and delivers cycle 2!
        await _wait_until(lambda: "r4-fin-fu-1" in wm.tasks[fin_task_id].delivered_call_ids)
        await _wait_until(
            lambda: wm.tasks[fin_task_id].review_cycle == 2
            and wm.tasks[fin_task_id].status == WorkspaceTaskStatus.REVIEW
        )
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_r4_cwd_validation_create_snapshot_empty_tasks_session_cas_and_gitdir(
    env: Dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R4-05, R4-07, R4-08, R4-09, and R4-10."""
    from claude_hub.models import (
        AgentRuntimeStatus,
        ManagedSession,
        ManagedSessionStatus,
        WorkspaceSessionRole,
    )
    from claude_hub.services.work_pipeline import (
        provision_task_worktree,
        verify_isolated_linked_worktree,
    )

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    # R4-10: verify_isolated_linked_worktree validates exact candidate/.git AND reciprocal pointer!
    t_wt = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Gitdir check",
            prompt="Check",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.DIRECT,
            auto_worktree=True,
        ),
    )
    wt_path_str, _ = await provision_task_worktree(wm.workspaces["ws-demo"], t_wt)
    wt_path = Path(wt_path_str)
    # Valid worktree passes
    verified_p, _ = await verify_isolated_linked_worktree(str(repo_dir), wt_path)
    assert Path(verified_p) == wt_path.resolve()
    # Tamper gitdir marker to point to another filename in same candidate dir -> MUST fail!
    dot_git = wt_path / ".git"
    orig_dot_git = dot_git.read_text(encoding="utf-8")
    git_dir_path = Path(orig_dot_git.split("gitdir:", 1)[1].strip())
    if not git_dir_path.is_absolute():
        git_dir_path = (wt_path / git_dir_path).resolve()
    marker_file = git_dir_path / "gitdir"
    orig_marker = marker_file.read_text(encoding="utf-8")
    try:
        marker_file.write_text(str(wt_path / "wrong_filename") + "\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="registration mismatch"):
            await verify_isolated_linked_worktree(str(repo_dir), wt_path)
    finally:
        marker_file.write_text(orig_marker, encoding="utf-8")

    # Separate unrelated repo outside ws-demo
    other_repo = tmp_path / "other_repo"
    other_repo.mkdir()
    chats.add_tab("parent-other", cwd=str(other_repo))

    await service.start()
    try:
        # R4-05: Explicit req.cwd in unrelated repo B rejects with 400; inherited parent cwd
        # aligns both worker and task onto ws-demo's workspace.path!
        t_cwd = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Repo alignment check",
                prompt="Run",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        with pytest.raises(SubagentError) as bad_cwd_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Explicit wrong repo",
                    parent_tab_id="parent-other",
                    cwd=str(other_repo),
                    task_id=t_cwd.id,
                )
            )
        assert bad_cwd_exc.value.status == 400

        chats.turn_handler = lambda tab_id, text, turn_id, visible: "aligned ok"
        rec_al, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Inherited wrong parent cwd",
                parent_tab_id="parent-other",
                task_id=t_cwd.id,
            )
        )
        assert Path(rec_al.cwd).resolve() == repo_dir.resolve()
        assert wm.tasks[t_cwd.id].cwd is not None
        assert Path(wm.tasks[t_cwd.id].cwd).resolve() == repo_dir.resolve()  # type: ignore[arg-type]
        await _wait_until(lambda: wm.tasks[t_cwd.id].status == WorkspaceTaskStatus.REVIEW)

        # R4-07: Storage error during wm.create_task restores snapshot (zero orphan TODO in memory)
        # and returns 503!
        before_task_ids = set(wm.tasks.keys())
        orig_save_ws_state = wm._save_workspace_state

        def fail_save_ws_state(workspace_id: str) -> None:
            raise OSError("disk full on create_task")

        monkeypatch.setattr(wm, "_save_workspace_state", fail_save_ws_state)
        with pytest.raises(SubagentError) as create_fail_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Create fail snapshot",
                    parent_tab_id="parent-1",
                    create_task=True,
                    task_mode="direct",
                )
            )
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws_state)
        assert create_fail_exc.value.status == 503
        assert set(wm.tasks.keys()) == before_task_ids

        # R4-09: Rollback restores FULL prior session state (STOPPED/OFFLINE, not IDLE/IDLE)!
        now = datetime.now(timezone.utc)
        t_sess = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Session rollback task",
                prompt="Work",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        stopped_sess = ManagedSession(
            id="sess-stopped-r4",
            workspace_id="ws-demo",
            tab_id="tab-stopped-r4",
            role=WorkspaceSessionRole.WORKER,
            agent_type=AgentType.CLAUDE,
            status=ManagedSessionStatus.STOPPED,
            runtime_status=AgentRuntimeStatus.OFFLINE,
            task_id=t_sess.id,
            current_task_id=t_sess.id,
            title="Stopped Worker",
            workspace_path=str(repo_dir),
            tmux_session="",
            created_at=now,
            updated_at=now,
        )
        wm.sessions[stopped_sess.id] = stopped_sess
        wm.tasks[t_sess.id] = t_sess.model_copy(
            update={"status": WorkspaceTaskStatus.FAILED, "session_id": stopped_sess.id}
        )
        prep_s = await lifecycle_mod.prepare_task_for_subagent(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Take over then rollback",
                parent_tab_id="parent-1",
                task_id=t_sess.id,
            ),
            subagent_id="sa-sess-rb",
            parent=chats.tabs["parent-1"],
            cwd=str(repo_dir),
            agent_type=AgentType.CLAUDE,
            model=None,
            effort=None,
            fast=None,
            attribution=("ws-demo", "demo"),
            error_cls=SubagentError,
        )
        assert prep_s is not None
        assert wm.sessions[stopped_sess.id].status == ManagedSessionStatus.IDLE
        await lifecycle_mod.rollback_prepared_task(prep_s, subagent_id="sa-sess-rb")
        restored_sess = wm.sessions[stopped_sess.id]
        assert restored_sess.status == ManagedSessionStatus.STOPPED
        assert restored_sess.runtime_status == AgentRuntimeStatus.OFFLINE
        assert restored_sess.task_id == t_sess.id
        assert restored_sess.current_task_id == t_sess.id

        # R4-08: Empty wm.tasks dict MUST NOT trust stale task argument, and mismatched linked
        # task MUST NOT fall through to standalone source notification!
        chats.notifications.clear()
        stale_task = wm.tasks[t_cwd.id].model_copy(deep=True)
        # Mismatched subagent owner on a live linked task -> returns None, no standalone fallback!
        wm.tasks[t_cwd.id] = stale_task.model_copy(update={"subagent_id": "sa-nonexistent"})
        out_mismatch = await lifecycle_mod.on_task_review_converged(
            wm.tasks[t_cwd.id],
            verdict="passed",
            summary="should not fall back",
            expected_review_cycle=stale_task.review_cycle,
            expected_execution_epoch=stale_task.execution_epoch,
        )
        assert out_mismatch is None
        assert len(chats.notifications) == 0

        # Empty wm.tasks (last task deleted) -> returns None, zero notification, zero claim!
        saved_tasks = dict(wm.tasks)
        wm.tasks.clear()
        lifecycle_mod._convergence_claims.clear()
        try:
            out_empty = await lifecycle_mod.on_task_review_converged(
                stale_task,
                verdict="passed",
                summary="deleted last task",
                expected_review_cycle=stale_task.review_cycle,
                expected_execution_epoch=stale_task.execution_epoch,
            )
            assert out_empty is None
            assert len(chats.notifications) == 0
            assert (stale_task.id, stale_task.review_cycle) not in lifecycle_mod._convergence_claims
        finally:
            wm.tasks.update(saved_tasks)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_round5_confirm_followup_cancel_preserves_review_and_continue_isolation(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R5-01 (cancel while waiting on workspace lock preserves active review),
    R5-02 (continue_subagent_task reservation & live-cycle guard), and R5-09 (blank feedback)."""
    from claude_hub.models import ContinueTaskRequest
    from claude_hub.models.subagent import SubagentTurnCreate

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    review_started = asyncio.Event()
    review_release = asyncio.Event()

    async def hold_review_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            review_started.set()
            await review_release.wait()
            return '<task-review>{"verdict":"review_passed","summary":"LGTM","findings":[]}</task-review>'
        return f"worker:{visible}"

    chats.turn_handler = hold_review_handler

    await service.start()
    try:
        rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Initial implementation",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        task_id = rec.task_id
        assert task_id is not None
        await asyncio.wait_for(review_started.wait(), timeout=5.0)
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW

        # R5-01: Hold workspace_mutation_lock when confirm_task_followup_for_spawn enters,
        # invalidate/cancel the pending candidate turn while waiting, and verify the active
        # blind review is NOT cancelled and the Task stays untouched in REVIEW cycle 1!
        confirm_entered = asyncio.Event()
        lock_released = asyncio.Event()
        orig_confirm = lifecycle_mod.confirm_task_followup_for_spawn
        cancel_review_calls: list[str] = []
        orig_cancel_review = lifecycle_mod.cancel_active_task_review

        def spy_cancel_review(wm_arg: Any, tid: str, **kwargs: Any) -> None:
            cancel_review_calls.append(tid)
            orig_cancel_review(wm_arg, tid, **kwargs)

        monkeypatch.setattr(lifecycle_mod, "cancel_active_task_review", spy_cancel_review)

        async def wrapped_confirm(
            svc: Any, r: Subagent, prep: Any, *, candidate_turn: Any = None
        ) -> bool:
            confirm_entered.set()
            return await orig_confirm(svc, r, prep, candidate_turn=candidate_turn)

        monkeypatch.setattr(
            "claude_hub.services.subagents.confirm_task_followup_for_spawn",
            wrapped_confirm,
        )

        async def _hold_ws_lock() -> None:
            async with wm.workspace_mutation_lock("ws-demo"):
                await asyncio.wait_for(confirm_entered.wait(), timeout=5.0)
                # Cancel the queued candidate turn BEFORE confirm acquires the lock!
                pending_turn = rec.turns[-1]
                pending_turn.status = SubagentTurnStatus.CANCELLED
                service._pending_spawn_turns.discard(pending_turn.turn_id)
            lock_released.set()

        # Start send() after prepare acquires/releases lock by triggering lock holder right as
        # service._save() finishes:
        orig_save = service._save
        holder_task: Optional[asyncio.Task[None]] = None

        async def save_and_lock() -> None:
            nonlocal holder_task
            await orig_save()
            if holder_task is None and len(rec.turns) >= 2:
                holder_task = asyncio.create_task(_hold_ws_lock())
                await asyncio.sleep(0)

        monkeypatch.setattr(service, "_save", save_and_lock)
        with pytest.raises(SubagentError) as cancel_exc:
            await service.send(rec.id, SubagentTurnCreate(prompt="Cancelled while confirming"))
        assert cancel_exc.value.status == 409
        if holder_task is not None:
            await holder_task
        await asyncio.wait_for(lock_released.wait(), timeout=5.0)
        monkeypatch.setattr(service, "_save", orig_save)
        monkeypatch.setattr(
            "claude_hub.services.subagents.confirm_task_followup_for_spawn",
            orig_confirm,
        )
        monkeypatch.setattr(lifecycle_mod, "cancel_active_task_review", orig_cancel_review)

        assert cancel_review_calls == []
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[task_id].review_cycle == 1

        # Release the blind review -> passes cleanly and enters pending_approval!
        review_release.set()
        await _wait_until(lambda: wm.tasks[task_id].human_acceptance_requested_at is not None)
        orig_acceptance_at = wm.tasks[task_id].human_acceptance_requested_at

        # R5-09: Whitespace-only continue feedback raises ValueError BEFORE mutating REVIEW Task!
        with pytest.raises(ValueError):
            await wm.continue_task(task_id, ContinueTaskRequest(message="   \n\t  "))
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[task_id].review_cycle == 1
        assert wm.tasks[task_id].human_acceptance_requested_at == orig_acceptance_at

        # R5-02: While continue_subagent_task is dispatching into service.send(), concurrent
        # external send() MUST be rejected with 409 (reservation held across dispatch).
        send_entered = asyncio.Event()
        send_release = asyncio.Event()
        orig_send = service.send

        async def paused_continue_send(sub_id: str, req: Any, **kwargs: Any) -> Any:
            if kwargs.get("_from_task_continue"):
                send_entered.set()
                await send_release.wait()
            return await orig_send(sub_id, req, **kwargs)

        monkeypatch.setattr(service, "send", paused_continue_send)
        continue_task = asyncio.create_task(
            wm.continue_task(task_id, ContinueTaskRequest(message="Apply polish"))
        )
        await asyncio.wait_for(send_entered.wait(), timeout=5.0)
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.WORKING
        assert wm.tasks[task_id].review_cycle == 2

        with pytest.raises(SubagentError) as overlap_exc:
            await orig_send(rec.id, SubagentTurnCreate(prompt="External overlap during continue"))
        assert overlap_exc.value.status == 409
        assert "in progress" in overlap_exc.value.detail.lower()

        send_release.set()
        await continue_task
        monkeypatch.setattr(service, "send", orig_send)
        await _wait_until(
            lambda: wm.tasks[task_id].review_cycle == 2
            and wm.tasks[task_id].human_acceptance_requested_at is not None
        )
    finally:
        review_release.set()
        await service.stop()


@pytest.mark.asyncio
async def test_round5_rework_dispatch_failure_coordination_failure_and_failed_followup(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R5-03 (failed auto-rework still wakes parent), R5-04 (coordination failure
    reconciles WORKING task to FAILED + blocked wakeup), and R5-08 (deferred followup on FAILED)."""
    from claude_hub.models.task_mailbox import TaskActorRole

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    # R5-03: Blind reviewer requests changes -> continue_subagent_task bumps cycle to 2 and
    # fails inside service.send() -> Task is FAILED at cycle 2 with no turn for cycle 2 ->
    # parent-1 MUST STILL receive a blocked convergence wakeup once!
    def reject_review_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            return (
                '<task-review>{"verdict":"review_failed","summary":"P1 defect found",'
                '"findings":[{"severity":"P1","file":"app.py","line":1,"summary":"bug"}]}'
                "</task-review>"
            )
        return "initial worker output"

    chats.turn_handler = reject_review_handler
    orig_send = service.send

    async def fail_rework_send(sub_id: str, req: Any, **kwargs: Any) -> Any:
        if kwargs.get("_from_task_continue"):
            raise RuntimeError("simulated provider outage on rework")
        return await orig_send(sub_id, req, **kwargs)

    await service.start()
    try:
        monkeypatch.setattr(service, "send", fail_rework_send)
        rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Implement with failing rework dispatch",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        task_id = rec.task_id
        assert task_id is not None
        await _wait_until(
            lambda: wm.tasks[task_id].status == WorkspaceTaskStatus.FAILED
            and wm.tasks[task_id].review_cycle == 2
            and len(chats.notifications) == 1
        )
        note = chats.notifications[0]
        assert f"Task: {task_id}" in note["message"]
        assert "Task Status: failed" in note["message"]
        assert "Review: blocked" in note["message"]
        assert "simulated provider outage on rework" in note["message"]
        # Re-calling convergence for the same cycle 2 MUST deduplicate (no second notification).
        dup = await lifecycle_mod.on_task_review_converged(
            wm.tasks[task_id],
            verdict="blocked",
            summary="duplicate",
            expected_review_cycle=2,
            expected_execution_epoch=wm.tasks[task_id].execution_epoch,
            allow_dispatch_failure_fallback=True,
        )
        assert dup is None
        assert len(chats.notifications) == 1
        monkeypatch.setattr(service, "send", orig_send)

        # R5-04: When _start_subagent_task_review raises inside on_subagent_turn_finished,
        # reconcile_task_after_coordination_failure transitions the WORKING task to FAILED
        # and sends a blocked wakeup instead of stranding it in WORKING!
        chats.notifications.clear()
        chats.turn_handler = lambda tab_id, text, turn_id, visible: "worker done"
        orig_start_review = wm._start_subagent_task_review

        def boom_start_review(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("review spawner crashed")

        monkeypatch.setattr(wm, "_start_subagent_task_review", boom_start_review)
        rec_c, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Coordination failure test",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        c_task_id = rec_c.task_id
        assert c_task_id is not None
        await _wait_until(
            lambda: wm.tasks[c_task_id].status == WorkspaceTaskStatus.FAILED
            and len(chats.notifications) == 1
        )
        assert "review spawner crashed" in (wm.tasks[c_task_id].failure_reason or "")
        assert "Review: blocked" in chats.notifications[0]["message"]
        monkeypatch.setattr(wm, "_start_subagent_task_review", orig_start_review)

        # R5-08: Follow-up queued while a failing turn is in _finalizing_turns drains into
        # the FAILED task via continue_task and ACKs call_id into delivered_call_ids!
        fin_entered = asyncio.Event()
        fin_release = asyncio.Event()
        orig_mark_failed = lifecycle_mod._mark_task_failed_from_subagent
        pause_once = True

        async def slow_mark_failed(*args: Any, **kwargs: Any) -> Any:
            nonlocal pause_once
            if pause_once:
                pause_once = False
                fin_entered.set()
                await fin_release.wait()
            return await orig_mark_failed(*args, **kwargs)

        monkeypatch.setattr(lifecycle_mod, "_mark_task_failed_from_subagent", slow_mark_failed)

        turn_count = 0

        def fail_first_then_succeed(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            nonlocal turn_count
            turn_count += 1
            if turn_count == 1:
                raise RuntimeError("turn 1 crashed")
            return f"recovered:{visible}"

        chats.turn_handler = fail_first_then_succeed
        rec_f, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Fail first turn then receive deferred followup",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        f_task_id = rec_f.task_id
        assert f_task_id is not None
        await asyncio.wait_for(fin_entered.wait(), timeout=5.0)
        assert rec_f.id in service._finalizing_turns

        # Send a TaskMailbox follow-up while turn 1 is finalizing its failure!
        await wm.followup_task(
            "ws-demo",
            f_task_id,
            "Please retry with fallback strategy",
            "fu-failed-drain-1",
            actor_role=TaskActorRole.HUMAN,
        )
        assert "fu-failed-drain-1" in wm.tasks[f_task_id].pending_call_ids
        assert rec_f.id in service._pending_post_finalization_followups

        # Release finalization -> Task becomes FAILED, then deferred followup drains and
        # reopens into cycle 2, completes, and ACKs fu-failed-drain-1 into delivered_call_ids!
        fin_release.set()
        await _wait_until(
            lambda: "fu-failed-drain-1" in wm.tasks[f_task_id].delivered_call_ids
            and wm.tasks[f_task_id].status == WorkspaceTaskStatus.REVIEW
            and wm.tasks[f_task_id].review_cycle == 2
        )
        assert "fu-failed-drain-1" not in wm.tasks[f_task_id].pending_call_ids
        assert any(
            t.final_text == "recovered:Please retry with fallback strategy" for t in rec_f.turns
        )
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_round5_cwd_phase3_save_and_symlink_worktree_hardening(
    env: Dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R5-05 (explicit req.cwd validated even when live.cwd set), R5-06 (Phase 3
    OSError mapped to 503 + orphan TODO cleaned up), and R5-07 (symlinked .git rejected)."""
    from claude_hub.services.work_pipeline import (
        provision_task_worktree,
        verify_isolated_linked_worktree,
    )

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    repo_dir: Path = env["repo_dir"]

    # R5-07: Symlinked .git alias pointing to a real linked worktree's .git file MUST fail!
    ws = wm.workspaces["ws-demo"]
    t_wt = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Symlink alias check",
            prompt="Check",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.DIRECT,
            auto_worktree=True,
        ),
    )
    wt_path_str, _ = await provision_task_worktree(ws, t_wt)
    real_wt = Path(wt_path_str)
    fake_wt = tmp_path / "fake_symlink_wt"
    fake_wt.mkdir()
    (fake_wt / ".git").symlink_to(real_wt / ".git")
    with pytest.raises(RuntimeError, match="regular .git file"):
        await verify_isolated_linked_worktree(str(repo_dir), fake_wt)

    other_repo = tmp_path / "outside_repo"
    other_repo.mkdir()

    await service.start()
    try:
        # R5-05: Existing task ALREADY has a valid live.cwd inside workspace.path, yet
        # explicit req.cwd pointing outside workspace.path MUST still be rejected with 400!
        t_existing = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Pre-set valid cwd",
                prompt="Run",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
                cwd=str(repo_dir),
            ),
        )
        with pytest.raises(SubagentError) as cwd_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Bad explicit cwd despite valid task.cwd",
                    parent_tab_id="parent-1",
                    cwd=str(other_repo),
                    task_id=t_existing.id,
                )
            )
        assert cwd_exc.value.status == 400

        # R5-06 (create_task=True Phase 3 OSError): returns 503 AND cleans up orphan TODO task!
        before_ids = set(wm.tasks.keys())
        orig_save_ws = wm._save_workspace_state
        save_calls = 0

        def fail_second_save(workspace_id: str) -> None:
            nonlocal save_calls
            save_calls += 1
            if save_calls == 2:
                raise OSError("transient disk error on Phase 3 dispatch")
            orig_save_ws(workspace_id)

        monkeypatch.setattr(wm, "_save_workspace_state", fail_second_save)
        with pytest.raises(SubagentError) as p3_create_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Fail Phase 3 create_task save",
                    parent_tab_id="parent-1",
                    create_task=True,
                    task_mode="direct",
                )
            )
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws)
        assert p3_create_exc.value.status == 503
        assert set(wm.tasks.keys()) == before_ids

        # R5-06 (existing-task Phase 3 OSError): returns 503 AND restores prior TODO state!
        def fail_all_saves(workspace_id: str) -> None:
            raise OSError("disk error on existing task dispatch")

        monkeypatch.setattr(wm, "_save_workspace_state", fail_all_saves)
        with pytest.raises(SubagentError) as p3_bind_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Fail Phase 3 bind save",
                    parent_tab_id="parent-1",
                    task_id=t_existing.id,
                )
            )
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws)
        assert p3_bind_exc.value.status == 503
        assert wm.tasks[t_existing.id].status == WorkspaceTaskStatus.TODO
        assert wm.tasks[t_existing.id].subagent_id is None
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_round6_manual_review_bypass_partial_close_and_bulk_cleanup(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R6-01 (manual REVIEW bypass + review evidence gate), R6-02 (failed archive in
    _close still reconciles WORKING task), and R6-07 (bulk cleanup closes linked subagent)."""
    from datetime import timedelta
    from unittest.mock import MagicMock

    from claude_hub.api import workspaces as workspaces_api
    from claude_hub.models import WorkspaceTaskUpdate

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    worker_started = asyncio.Event()
    worker_release = asyncio.Event()

    async def gated_worker(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        worker_started.set()
        await worker_release.wait()
        return "work complete"

    chats.turn_handler = gated_worker
    await service.start()
    try:
        # R6-01a: Manual PATCH WORKING -> REVIEW rejected while active subagent executes!
        rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Active reviewed worker",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        task_id = rec.task_id
        assert task_id is not None
        await asyncio.wait_for(worker_started.wait(), timeout=5.0)
        with pytest.raises(
            ValueError,
            match="actively executing under subagent|Cannot manually move an active subagent-backed task",
        ):
            await wm.update_task(task_id, WorkspaceTaskUpdate(status=WorkspaceTaskStatus.REVIEW))
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.WORKING

        # R6-02: Failed archival during _close() still reconciles WORKING task to FAILED
        # while keeping record.closed=False so archival remains retryable!
        orig_archive = service.runtime.archive_tab

        async def fail_archive(tab_id: str) -> None:
            raise RuntimeError("archive endpoint transient error")

        service.runtime.archive_tab = fail_archive
        with pytest.raises(SubagentError) as close_exc:
            await service.close(rec.id)
        assert close_exc.value.status == 503
        assert rec.closed is False
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.FAILED
        assert "cancelled during close" in (wm.tasks[task_id].failure_reason or "").lower()
        service.runtime.archive_tab = orig_archive

        # R6-01b: Moving FAILED reviewed task manually to REVIEW must NOT grant
        # human_acceptance_requested_at or allow accept_task without current-cycle review!
        moved = await wm.update_task(
            task_id, WorkspaceTaskUpdate(status=WorkspaceTaskStatus.REVIEW)
        )
        assert moved.status == WorkspaceTaskStatus.REVIEW
        assert moved.human_acceptance_requested_at is None
        with pytest.raises(SubagentError) as acc_exc:
            await service.accept_task(rec.id)
        assert acc_exc.value.status == 409

        # Even if human_acceptance_requested_at is stamped without reviewed_cycle/review_completed_at,
        # accept_task MUST still reject a REVIEWED task lacking current-cycle review evidence!
        wm.tasks[task_id] = wm.tasks[task_id].model_copy(
            update={"human_acceptance_requested_at": datetime.now(timezone.utc)}
        )
        with pytest.raises(SubagentError) as no_ev_exc:
            await service.accept_task(rec.id)
        assert no_ev_exc.value.status == 409

        # R6-07: Bulk review cleanup closes linked Subagent via api/workspaces.py wrapper!
        stale_ts = wm._runtime_now() - timedelta(hours=96)
        wm.tasks[task_id] = wm.tasks[task_id].model_copy(
            update={
                "status": WorkspaceTaskStatus.REVIEW,
                "reviewed_at": stale_ts,
                "updated_at": stale_ts,
                "human_acceptance_requested_at": stale_ts,
                "review_completed_at": stale_ts,
                "reviewed_cycle": wm.tasks[task_id].review_cycle,
            }
        )
        monkeypatch.setattr(workspaces_api, "workspace_manager", wm)
        cleanup_resp = await workspaces_api.bulk_cleanup_review(
            workspaces_api.BulkCleanupReviewRequest(
                workspace_id="ws-demo",
                older_than_hours=24.0,
                task_ids=[task_id],
                dry_run=False,
            ),
            current_user=MagicMock(),
        )
        assert cleanup_resp["closed_count"] == 1
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.DONE
        assert rec.closed is True
    finally:
        worker_release.set()
        await service.stop()


@pytest.mark.asyncio
async def test_round6_unplanned_restart_review_recovery_and_manual_review_retry(
    env: Dict[str, Any],
) -> None:
    """Covers R6-03: unplanned restart recovers orphaned blind reviews (reschedule when trigger
    report exists, blocked+wakeup when missing), reconciles ghost WORKING tasks with missing
    subagent records, and supports explicit request_task_review for subagent-backed tasks."""
    from claude_hub.models import (
        AgentReport,
        AgentReportState,
        RequestTaskReviewRequest,
        ReviewDecision,
    )

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    now = datetime.now(timezone.utc)

    # 1) Orphaned REVIEW task WITH persisted trigger report -> auto-reschedules blind review on start!
    t_recover = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Recoverable crashed review",
            prompt="Implement feature",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
        ),
    )
    wm.tasks[t_recover.id] = t_recover.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "subagent_id": "sa-rev-rec",
            "review_cycle": 1,
            "review_requested_at": now,
            "review_completed_at": None,
            "review_session_id": None,
        }
    )
    trigger = AgentReport(
        id="rep-trigger-1",
        workspace_id="ws-demo",
        task_id=t_recover.id,
        session_id="subagent:sa-rev-rec",
        state=AgentReportState.COMPLETED,
        message="Implemented cleanly.",
        review_decision=ReviewDecision.REQUEST,
        review_cycle=1,
        created_at=now,
    )
    wm.reports[trigger.id] = trigger
    chats.add_tab(
        "tab-rev-rec", cwd=str(repo_dir), subagent_id="sa-rev-rec", parent_tab_id="parent-1"
    )
    service._subagents["sa-rev-rec"] = Subagent(
        id="sa-rev-rec",
        tab_id="tab-rev-rec",
        parent_tab_id="parent-1",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo_dir),
        name="Review crashed worker",
        keep=False,
        created_at=now,
        task_id=t_recover.id,
        task_execution_epoch=1,
        turns=[
            SubagentTurn(
                turn_id="t-rev-rec-1",
                status=SubagentTurnStatus.COMPLETED,
                final_text="done",
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
                task_review_cycle=1,
                parent_notify_status="pending",
            )
        ],
    )

    # 2) Orphaned REVIEW task WITHOUT trigger report -> transitions to blocked + wakes parent!
    t_missing_rep = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Missing trigger report review",
            prompt="Implement feature B",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
        ),
    )
    wm.tasks[t_missing_rep.id] = t_missing_rep.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "subagent_id": "sa-rev-norep",
            "review_cycle": 1,
            "review_requested_at": now,
            "review_completed_at": None,
            "review_session_id": None,
        }
    )
    chats.add_tab(
        "tab-rev-norep", cwd=str(repo_dir), subagent_id="sa-rev-norep", parent_tab_id="parent-1"
    )
    service._subagents["sa-rev-norep"] = Subagent(
        id="sa-rev-norep",
        tab_id="tab-rev-norep",
        parent_tab_id="parent-1",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo_dir),
        name="No report worker",
        keep=False,
        created_at=now,
        task_id=t_missing_rep.id,
        task_execution_epoch=1,
        turns=[
            SubagentTurn(
                turn_id="t-rev-norep-1",
                status=SubagentTurnStatus.COMPLETED,
                final_text="done B",
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
                task_review_cycle=1,
                parent_notify_status="pending",
            )
        ],
    )

    # 3) Ghost WORKING task pointing to a missing subagent record (not in service._subagents).
    t_ghost = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Ghost working task",
            prompt="Orphaned commit",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.DIRECT,
        ),
    )
    wm.tasks[t_ghost.id] = t_ghost.model_copy(
        update={
            "status": WorkspaceTaskStatus.WORKING,
            "subagent_id": "sa-never-spawned",
            "started_at": now,
        }
    )

    def review_pass_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            return '<task-review>{"verdict":"review_passed","summary":"Recovered pass","findings":[]}</task-review>'
        return "worker reply"

    chats.turn_handler = review_pass_handler
    await service._save()
    service._subagents.clear()

    await service.start()
    try:
        # Ghost WORKING task reconciled to FAILED even without a subagent record!
        assert wm.tasks[t_ghost.id].status == WorkspaceTaskStatus.FAILED
        assert "sa-never-spawned" in (wm.tasks[t_ghost.id].failure_reason or "")

        # Recoverable crashed review auto-resumed, passed, and entered pending approval!
        await _wait_until(
            lambda: wm.tasks[t_recover.id].human_acceptance_requested_at is not None
            and wm.tasks[t_recover.id].reviewed_cycle == 1
        )

        # Missing-report crashed review transitioned to blocked (not stuck in awaiting review)
        # and sent a blocked wakeup!
        assert wm.tasks[t_missing_rep.id].review_requested_at is None
        assert wm.tasks[t_missing_rep.id].review_completed_at is not None
        assert wm.tasks[t_missing_rep.id].human_acceptance_requested_at is None
        assert any(
            f"Task: {t_missing_rep.id}" in n["message"] and "Review: blocked" in n["message"]
            for n in chats.notifications
        )

        # Explicit request_task_review on the blocked sessionless subagent task now succeeds!
        await wm.request_task_review(
            t_missing_rep.id, RequestTaskReviewRequest(message="Retry blind review")
        )
        await _wait_until(
            lambda: wm.tasks[t_missing_rep.id].human_acceptance_requested_at is not None
            and wm.tasks[t_missing_rep.id].reviewed_cycle == 1
        )
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_round6_post_commit_save_compensation_deferred_drain_notify_rollback_and_archived_retry(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R6-04 (post-commit save error readback + durable compensation), R6-05 (deferred
    followups drained on continuation failure), R6-06 (concurrent review notify preserved on
    failed followup save), and R6-08 (archived/closed failed subagent recovered on followup)."""
    from claude_hub.models import ContinueTaskRequest
    from claude_hub.models.subagent import SubagentTurnCreate
    from claude_hub.models.task_mailbox import TaskActorRole

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    await service.start()
    try:
        # R6-04: _save_workspace_state commits to SQLite AND THEN raises OSError ->
        # readback classifies "committed", durable compensation rolls back BOTH memory and SQLite!
        t_post = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Post commit compensation",
                prompt="Work",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        orig_save_ws = wm._save_workspace_state
        raise_after_commit_once = True

        def commit_then_raise(workspace_id: str) -> None:
            nonlocal raise_after_commit_once
            orig_save_ws(workspace_id)
            if raise_after_commit_once:
                raise_after_commit_once = False
                raise OSError("post-commit snapshot refresh failed")

        monkeypatch.setattr(wm, "_save_workspace_state", commit_then_raise)
        with pytest.raises(SubagentError) as pc_exc:
            await service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Post commit fail",
                    parent_tab_id="parent-1",
                    task_id=t_post.id,
                )
            )
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws)
        assert pc_exc.value.status == 503
        # Memory AND durable SQLite document MUST both be reverted back to TODO / subagent_id=None!
        assert wm.tasks[t_post.id].status == WorkspaceTaskStatus.TODO
        assert wm.tasks[t_post.id].subagent_id is None
        disk_bytes = wm._read_task_edit_state("ws-demo")
        assert disk_bytes is not None
        disk_tasks = {t["id"]: t for t in json.loads(disk_bytes.decode("utf-8"))["tasks"]}
        assert disk_tasks[t_post.id]["status"] == "todo"
        assert disk_tasks[t_post.id]["subagent_id"] is None

        # R6-06: Concurrent blind review finishes & delivers "queued" wakeup while follow-up
        # service._save() awaits I/O and then fails -> rollback MUST NOT revert "queued" -> "pending"!
        review_started = asyncio.Event()
        review_release = asyncio.Event()

        async def review_for_r6_06(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "<task-review>" in text:
                review_started.set()
                await review_release.wait()
                return '<task-review>{"verdict":"review_passed","summary":"OK","findings":[]}</task-review>'
            return f"worker:{visible}"

        chats.turn_handler = review_for_r6_06
        chats.notifications.clear()
        rec_n, turn_n1 = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Review notify preservation test",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        n_task_id = rec_n.task_id
        assert n_task_id is not None
        await asyncio.wait_for(review_started.wait(), timeout=5.0)
        assert turn_n1.parent_notify_status == "pending"

        orig_svc_save = service._save
        fail_followup_save_once = True

        async def save_let_review_finish_then_fail() -> None:
            nonlocal fail_followup_save_once
            if fail_followup_save_once and len(rec_n.turns) >= 2:
                fail_followup_save_once = False
                review_release.set()
                # Wait until blind review delivers the wakeup and marks turn_n1 "queued"!
                await _wait_until(lambda: turn_n1.parent_notify_status == "queued")
                raise OSError("disk full during followup save")
            await orig_svc_save()

        monkeypatch.setattr(service, "_save", save_let_review_finish_then_fail)
        with pytest.raises(SubagentError) as fu_save_exc:
            await service.send(rec_n.id, SubagentTurnCreate(prompt="Failing followup"))
        monkeypatch.setattr(service, "_save", orig_svc_save)
        assert fu_save_exc.value.status == 503
        # Concurrently delivered notification MUST stay "queued" with its receipt intact!
        assert turn_n1.parent_notify_status == "queued"
        assert turn_n1.parent_notify_message_id is not None
        assert len(chats.notifications) == 1

        # R6-05: Concurrent mailbox follow-up deferred during continue_subagent_task reservation
        # MUST still drain and execute even when the original continuation dispatch fails!
        chats.turn_handler = lambda tab_id, text, turn_id, visible: f"ok:{visible}"
        rec_d, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Initial direct for R6-05",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        d_task_id = rec_d.task_id
        assert d_task_id is not None
        await _wait_until(lambda: wm.tasks[d_task_id].status == WorkspaceTaskStatus.REVIEW)

        cont_send_entered = asyncio.Event()
        cont_send_release = asyncio.Event()
        orig_send = service.send
        fail_first_continue = True

        async def fail_first_continue_send(sub_id: str, req: Any, **kwargs: Any) -> Any:
            nonlocal fail_first_continue
            if kwargs.get("_from_task_continue") and fail_first_continue:
                fail_first_continue = False
                cont_send_entered.set()
                await cont_send_release.wait()
                raise RuntimeError("transient continue send outage")
            return await orig_send(sub_id, req, **kwargs)

        monkeypatch.setattr(service, "send", fail_first_continue_send)
        failing_cont = asyncio.create_task(
            wm.continue_task(d_task_id, ContinueTaskRequest(message="First continue fails"))
        )
        await asyncio.wait_for(cont_send_entered.wait(), timeout=5.0)
        # Queue a concurrent mailbox followup while the reservation is held!
        await wm.followup_task(
            "ws-demo",
            d_task_id,
            "Deferred followup after continue failure",
            "fu-r6-05-drain",
            actor_role=TaskActorRole.HUMAN,
        )
        assert rec_d.id in service._pending_post_finalization_followups
        cont_send_release.set()
        with pytest.raises(RuntimeError, match="transient continue send outage"):
            await failing_cont
        monkeypatch.setattr(service, "send", orig_send)
        # Deferred followup MUST drain from finally:, recover the FAILED task, and ACK call_id!
        await _wait_until(
            lambda: "fu-r6-05-drain" in wm.tasks[d_task_id].delivered_call_ids
            and wm.tasks[d_task_id].status == WorkspaceTaskStatus.REVIEW
        )
        assert any(
            t.final_text == "ok:Deferred followup after continue failure" for t in rec_d.turns
        )

        # R6-08: Non-kept failed subagent archives/closes -> subsequent followup_task spawns a
        # replacement Subagent bound to the same Task and completes cleanly!
        fail_once = True

        def fail_once_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            nonlocal fail_once
            if fail_once:
                fail_once = False
                raise RuntimeError("worker crashed on attempt 1")
            return f"replacement-ok:{visible}"

        chats.turn_handler = fail_once_handler
        rec_arch, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Crash then archive",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
                keep=False,
            )
        )
        arch_task_id = rec_arch.task_id
        assert arch_task_id is not None
        await _wait_until(lambda: wm.tasks[arch_task_id].status == WorkspaceTaskStatus.FAILED)
        # Simulate automatic archival after grace period closing the non-kept failed subagent.
        await service.close(rec_arch.id)
        assert rec_arch.closed is True
        assert wm.tasks[arch_task_id].status == WorkspaceTaskStatus.FAILED

        await wm.followup_task(
            "ws-demo",
            arch_task_id,
            "Recover with fresh subagent",
            "fu-r6-08-replacement",
            actor_role=TaskActorRole.HUMAN,
        )
        await _wait_until(
            lambda: wm.tasks[arch_task_id].status == WorkspaceTaskStatus.REVIEW
            and "fu-r6-08-replacement" in wm.tasks[arch_task_id].delivered_call_ids
        )
        new_sub_id = wm.tasks[arch_task_id].subagent_id
        assert new_sub_id is not None and new_sub_id != rec_arch.id
        new_rec = service.get(new_sub_id)
        assert new_rec.task_id == arch_task_id
        assert "Recover with fresh subagent" in (new_rec.turns[-1].final_text or "")
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_round7_same_status_patch_blocked_review_replacement_abort_fence_and_close_cancel(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R7-01 (same-status PATCH on REVIEW_NEEDS_INPUT + genuine pass report evidence),
    R7-03 (abort during replacement provider resolution cannot resurrect aborted task),
    and R7-08 (CancelledError during _close _save still reconciles linked Task)."""
    from claude_hub.models import (
        ContinueTaskRequest,
        ManualTaskControlRequest,
        WorkspaceTaskUpdate,
    )

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    # R7-01: Blind reviewer returns REVIEW_NEEDS_INPUT (sets reviewed_cycle=1 & review_completed_at).
    def needs_input_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            return (
                '<task-review>{"verdict":"review_needs_input",'
                '"summary":"Need operator decision","findings":[]}</task-review>'
            )
        return "worker output"

    chats.turn_handler = needs_input_handler
    await service.start()
    try:
        rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Produces needs_input review",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        task_id = rec.task_id
        assert task_id is not None
        await _wait_until(
            lambda: wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW
            and wm.tasks[task_id].review_completed_at is not None
        )
        assert wm.tasks[task_id].reviewed_cycle == 1
        assert wm.tasks[task_id].human_acceptance_requested_at is None

        # Repeating same-status PATCH status=REVIEW MUST NOT stamp human_acceptance_requested_at!
        patched = await wm.update_task(
            task_id, WorkspaceTaskUpdate(status=WorkspaceTaskStatus.REVIEW)
        )
        assert patched.human_acceptance_requested_at is None
        with pytest.raises(SubagentError) as acc1:
            await service.accept_task(rec.id)
        assert acc1.value.status == 409

        # Even if human_acceptance_requested_at were directly stamped, REVIEW_NEEDS_INPUT verdict
        # report still fails has_current_cycle_review_evidence -> accept_task rejects 409!
        wm.tasks[task_id] = wm.tasks[task_id].model_copy(
            update={"human_acceptance_requested_at": wm._runtime_now()}
        )
        assert lifecycle_mod.has_current_cycle_review_evidence(wm.tasks[task_id], wm=wm) is False
        with pytest.raises(SubagentError) as acc2:
            await service.accept_task(rec.id)
        assert acc2.value.status == 409

        # R7-03: Close linked subagent, start replacement continuation, abort task while
        # _resolve_subagent_defaults awaits -> replacement MUST reject and NEVER resurrect!
        await service.close(rec.id)
        assert rec.closed is True
        # Reset task back to REVIEW (closing a terminal blocked REVIEW task preserves REVIEW).
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW

        resolve_entered = asyncio.Event()
        resolve_release = asyncio.Event()
        orig_resolve = service._resolve_subagent_defaults

        async def slow_resolve(req: Any) -> Any:
            resolve_entered.set()
            await resolve_release.wait()
            return await orig_resolve(req)

        monkeypatch.setattr(service, "_resolve_subagent_defaults", slow_resolve)
        cont_fut = asyncio.create_task(
            wm.continue_task(task_id, ContinueTaskRequest(message="Replace closed worker"))
        )
        await asyncio.wait_for(resolve_entered.wait(), timeout=5.0)
        await wm.abort_task(task_id, ManualTaskControlRequest(reason="aborted during replacement"))
        assert wm.tasks[task_id].manual_aborted_at is not None
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.TODO
        resolve_release.set()
        with pytest.raises(RuntimeError, match="changed or was aborted"):
            await cont_fut
        monkeypatch.setattr(service, "_resolve_subagent_defaults", orig_resolve)
        # Task MUST remain safely aborted in TODO with no replacement subagent bound!
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.TODO
        assert wm.tasks[task_id].manual_aborted_at is not None
        assert wm.tasks[task_id].subagent_id is None

        # R7-08: CancelledError during _close()'s _save() AFTER archival MUST still run
        # on_subagent_closed so the linked Task is reconciled to FAILED (never stranded WORKING)!
        worker_started = asyncio.Event()
        worker_release = asyncio.Event()

        async def hold_worker(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            worker_started.set()
            await worker_release.wait()
            return "never"

        chats.turn_handler = hold_worker
        rec_c, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Close save cancel test",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        c_task_id = rec_c.task_id
        assert c_task_id is not None
        await asyncio.wait_for(worker_started.wait(), timeout=5.0)

        orig_svc_save = service._save
        cancel_save_once = True

        async def cancel_on_close_save() -> None:
            nonlocal cancel_save_once
            if cancel_save_once and rec_c.closed:
                cancel_save_once = False
                raise asyncio.CancelledError("caller disconnected during close save")
            await orig_svc_save()

        monkeypatch.setattr(service, "_save", cancel_on_close_save)
        with pytest.raises(asyncio.CancelledError):
            await service.close(rec_c.id)
        monkeypatch.setattr(service, "_save", orig_svc_save)
        assert rec_c.closed is True
        assert wm.tasks[c_task_id].status == WorkspaceTaskStatus.FAILED
        worker_release.set()
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_round7_restart_recovery_fresh_reviewer_id_missing_worker_wakeup_and_post_commit_cleanup(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R7-04 (fresh restart_id avoids interrupted reviewer call_id collision),
    R7-05 (missing worker record still wakes source.tab_id for recovered blocked REVIEW),
    R7-06 (pre-write readback error never falsely classifies as uncommitted),
    R7-02 (continue_subagent_task post-commit save error compensates Task/outbox/report/event),
    and R7-07 (follow-up rollback removes phantom WORKING report & bridged mailbox event)."""
    from claude_hub.models import (
        AgentReport,
        AgentReportState,
        ContinueTaskRequest,
        ReviewDecision,
    )
    from claude_hub.models.schema_domains.execution import TaskSourceReference
    from claude_hub.models.subagent import SubagentTurnCreate

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    now = wm._runtime_now()

    # R7-04: Crashed REVIEW task WITH a pre-existing FAILED reviewer subagent sharing the
    # original un-suffixed call_id `task-review:{tid}:1:1:0`!
    t_dup = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Fresh reviewer recovery",
            prompt="Implement feature",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
        ),
    )
    wm.tasks[t_dup.id] = t_dup.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "subagent_id": "sa-dup-worker",
            "review_cycle": 1,
            "review_attempts": 1,
            "review_requested_at": now,
            "review_completed_at": None,
            "review_session_id": None,
        }
    )
    trigger = AgentReport(
        id="rep-r7-04",
        workspace_id="ws-demo",
        task_id=t_dup.id,
        session_id="subagent:sa-dup-worker",
        state=AgentReportState.COMPLETED,
        message="Done",
        review_decision=ReviewDecision.REQUEST,
        review_cycle=1,
        created_at=now,
    )
    wm.reports[trigger.id] = trigger
    chats.add_tab(
        "tab-dup-w", cwd=str(repo_dir), subagent_id="sa-dup-worker", parent_tab_id="parent-1"
    )
    chats.add_tab("tab-old-rev", cwd=str(repo_dir), subagent_id="sa-old-rev", parent_tab_id=None)
    service._subagents["sa-dup-worker"] = Subagent(
        id="sa-dup-worker",
        tab_id="tab-dup-w",
        parent_tab_id="parent-1",
        agent_type=AgentType.CLAUDE,
        cwd=str(repo_dir),
        name="Worker",
        keep=False,
        created_at=now,
        task_id=t_dup.id,
        task_execution_epoch=1,
        turns=[
            SubagentTurn(
                turn_id="t-dup-1",
                status=SubagentTurnStatus.COMPLETED,
                final_text="done",
                started_at=now,
                completed_at=now,
                timeout_seconds=60.0,
                task_review_cycle=1,
                parent_notify_status="pending",
            )
        ],
    )
    # Pre-existing interrupted reviewer with the exact original call_id (would collide without restart_id!)
    service._subagents["sa-old-rev"] = Subagent(
        id="sa-old-rev",
        tab_id="tab-old-rev",
        parent_tab_id=None,
        agent_type=AgentType.CODEX,
        cwd=str(repo_dir),
        name="Interrupted Reviewer",
        keep=False,
        call_id=f"task-review:{t_dup.id}:1:1:0",
        request_digest="stale-digest",
        created_at=now,
        turns=[
            SubagentTurn(
                turn_id="t-old-rev-1",
                status=SubagentTurnStatus.RUNNING,
                started_at=now,
                timeout_seconds=60.0,
            )
        ],
    )

    # R7-05: Crashed REVIEW task WITHOUT trigger report AND with MISSING worker subagent record,
    # carrying source.tab_id == "parent-1" -> MUST still deliver blocked wakeup!
    t_missing_w = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Missing worker blocked review",
            prompt="Orphaned review",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            source=TaskSourceReference(kind="chat", tab_id="parent-1", agent_id="sa-gone"),
        ),
    )
    wm.tasks[t_missing_w.id] = t_missing_w.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "subagent_id": "sa-gone",
            "review_cycle": 1,
            "review_requested_at": now,
            "review_completed_at": None,
            "review_session_id": None,
        }
    )

    def pass_review_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            return '<task-review>{"verdict":"review_passed","summary":"Fresh reviewer pass","findings":[]}</task-review>'
        return f"worker:{visible}"

    chats.turn_handler = pass_review_handler
    await service._save()
    service._subagents.clear()

    await service.start()
    try:
        # R7-04: Fresh reviewer ran with a distinct recovery restart_id and passed!
        await _wait_until(
            lambda: wm.tasks[t_dup.id].human_acceptance_requested_at is not None
            and wm.tasks[t_dup.id].reviewed_cycle == 1
        )
        assert any(
            (s.call_id or "").startswith(f"task-review:{t_dup.id}:1:1:0:recovery-")
            for s in service._subagents.values()
        )
        # R7-05: Missing-worker blocked REVIEW delivered wakeup to source.tab_id="parent-1"!
        assert wm.tasks[t_missing_w.id].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[t_missing_w.id].review_completed_at is not None
        assert any(
            f"Task: {t_missing_w.id}" in n["message"] and "Review: blocked" in n["message"]
            for n in chats.notifications
        )

        # R7-06: Pre-write readback failure MUST classify subsequent save failure as committed/unknown
        # (never blindly "uncommitted" restoring stale memory)!
        orig_reader = wm._read_task_edit_state
        fail_read_once = True

        def flaky_reader(workspace_id: str) -> Optional[bytes]:
            nonlocal fail_read_once
            if fail_read_once:
                fail_read_once = False
                raise OSError("transient read failure")
            return orig_reader(workspace_id)

        monkeypatch.setattr(wm, "_read_task_edit_state", flaky_reader)
        snap = lifecycle_mod._snapshot_workspace(wm, "ws-demo")
        monkeypatch.setattr(wm, "_read_task_edit_state", orig_reader)
        assert (
            snap is not None and snap.readback_supported is True and snap.before_read_failed is True
        )
        assert (
            lifecycle_mod._classify_workspace_save_failure(wm, "ws-demo", snap, b"other-bytes")
            == "unknown"
        )

        # R7-02: Post-commit save failure in continue_subagent_task compensates Task, outbox
        # processing_call_ids, phantom WORKING report, AND bridged mailbox event!
        rec_c, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Direct for R7-02 and R7-07",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        c_tid = rec_c.task_id
        assert c_tid is not None
        await _wait_until(lambda: wm.tasks[c_tid].status == WorkspaceTaskStatus.REVIEW)
        reports_before_r702 = set(wm.reports.keys())
        events_before_r702 = len(wm.task_mailbox.to_dict("ws-demo")["task_events"])

        orig_save_ws = wm._save_workspace_state
        raise_post_commit = True

        def post_commit_boom(workspace_id: str) -> None:
            nonlocal raise_post_commit
            orig_save_ws(workspace_id)
            if raise_post_commit:
                raise_post_commit = False
                raise OSError("post-commit error during continue")

        # Stage a followup call_id first via followup_task with patched _save_workspace_state
        # firing inside continue_subagent_task!
        wm.tasks[c_tid] = wm.tasks[c_tid].model_copy(
            update={"pending_call_ids": ["fu-r7-02-postcommit"]}
        )
        orig_save_ws("ws-demo")
        monkeypatch.setattr(wm, "_save_workspace_state", post_commit_boom)
        with pytest.raises(RuntimeError, match="post-commit error during continue"):
            await wm.continue_task(
                c_tid,
                ContinueTaskRequest(message="Continue post-commit fail"),
                call_id="fu-r7-02-postcommit",
            )
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws)
        # Task reverted cleanly to REVIEW, call_id NOT stuck in processing_call_ids, and
        # zero phantom WORKING report or bridged mailbox event remains!
        assert wm.tasks[c_tid].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[c_tid].review_cycle == 1
        assert "fu-r7-02-postcommit" not in wm.tasks[c_tid].processing_call_ids
        assert "fu-r7-02-postcommit" in wm.tasks[c_tid].pending_call_ids
        assert set(wm.reports.keys()) == reports_before_r702
        assert len(wm.task_mailbox.to_dict("ws-demo")["task_events"]) == events_before_r702

        # R7-07: Post-commit save failure inside confirm_task_followup_for_spawn rolls back Task
        # AND removes the phantom WORKING report + bridged mailbox event!
        raise_post_commit_fu = True

        def post_commit_boom_fu(workspace_id: str) -> None:
            nonlocal raise_post_commit_fu
            orig_save_ws(workspace_id)
            if raise_post_commit_fu:
                raise_post_commit_fu = False
                raise OSError("post-commit error during followup confirm")

        monkeypatch.setattr(wm, "_save_workspace_state", post_commit_boom_fu)
        with pytest.raises(OSError, match="post-commit error during followup confirm"):
            await service.send(rec_c.id, SubagentTurnCreate(prompt="Followup post-commit fail"))
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws)
        assert wm.tasks[c_tid].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[c_tid].review_cycle == 1
        assert set(wm.reports.keys()) == reports_before_r702
        assert len(wm.task_mailbox.to_dict("ws-demo")["task_events"]) == events_before_r702
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_round8_single_executor_guard_and_continue_http_409(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R8-01 (PATCH TODO, dispatch-decision, and start_task blocked while active
    subagent executes) and R8-06 (continue_task HTTP route maps replacement conflict to 409)."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from claude_hub.api import workspaces as workspaces_api
    from claude_hub.auth.dependencies import get_current_user
    from claude_hub.models import (
        DispatchDecisionRequest,
        ManagedSession,
        ManagedSessionStatus,
        ManualTaskControlRequest,
        WorkspaceSessionRole,
        WorkspaceTaskUpdate,
    )

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    worker_started = asyncio.Event()
    worker_release = asyncio.Event()

    async def gated_worker(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        worker_started.set()
        await worker_release.wait()
        return "done"

    chats.turn_handler = gated_worker
    await service.start()
    try:
        # Create an orchestrator ManagedSession so dispatch-decision has a valid target.
        now = wm._runtime_now()
        orch = ManagedSession(
            id="sess-orch-r8",
            workspace_id="ws-demo",
            tab_id="tab-orch-r8",
            role=WorkspaceSessionRole.ORCHESTRATOR,
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            status=ManagedSessionStatus.IDLE,
            title="Orch",
            workspace_path=str(repo_dir),
            tmux_session="",
            created_at=now,
            updated_at=now,
        )
        wm.sessions[orch.id] = orch

        rec, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Running linked subagent",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        task_id = rec.task_id
        assert task_id is not None
        await asyncio.wait_for(worker_started.wait(), timeout=5.0)

        # R8-01: Cannot manually reset WORKING subagent task to TODO, dispatch-decision it to a
        # ManagedSession, or start_task it while the Subagent is actively running!
        with pytest.raises(ValueError, match="actively executing under subagent"):
            await wm.update_task(task_id, WorkspaceTaskUpdate(status=WorkspaceTaskStatus.TODO))
        with pytest.raises(RuntimeError, match="actively executing under subagent"):
            await wm.apply_dispatch_decision(
                task_id, DispatchDecisionRequest(target_session_id=orch.id)
            )
        with pytest.raises(RuntimeError, match="actively executing under subagent"):
            await wm.start_task(task_id)
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.WORKING
        assert wm.tasks[task_id].subagent_id == rec.id

        # Finish turn, move to REVIEW, and close subagent for R8-06 HTTP 409 check.
        worker_release.set()
        await _wait_until(lambda: wm.tasks[task_id].status == WorkspaceTaskStatus.REVIEW)
        await service.close(rec.id)
        assert rec.closed is True

        # R8-06: POST /api/workspaces/tasks/{task_id}/continue MUST return HTTP 409 when an
        # operator aborts the task during replacement provider resolution!
        resolve_entered = asyncio.Event()
        resolve_release = asyncio.Event()
        orig_resolve = service._resolve_subagent_defaults

        async def slow_resolve(req: Any) -> Any:
            resolve_entered.set()
            await resolve_release.wait()
            return await orig_resolve(req)

        monkeypatch.setattr(service, "_resolve_subagent_defaults", slow_resolve)
        monkeypatch.setattr(workspaces_api, "workspace_manager", wm)
        app = FastAPI()
        app.include_router(workspaces_api.router)
        app.dependency_overrides[get_current_user] = lambda: object()

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            req_task = asyncio.create_task(
                client.post(
                    f"/api/workspaces/tasks/{task_id}/continue",
                    json={"message": "Replace closed worker via HTTP"},
                )
            )
            await asyncio.wait_for(resolve_entered.wait(), timeout=5.0)
            await wm.abort_task(task_id, ManualTaskControlRequest(reason="aborted via operator"))
            resolve_release.set()
            resp = await req_task
            assert resp.status_code == 409, resp.text
        monkeypatch.setattr(service, "_resolve_subagent_defaults", orig_resolve)
        assert wm.tasks[task_id].status == WorkspaceTaskStatus.TODO
        assert wm.tasks[task_id].manual_aborted_at is not None
    finally:
        worker_release.set()
        await service.stop()


@pytest.mark.asyncio
async def test_round8_post_save_review_recovery_missing_worker_wakeup_create_followup_and_isolated_release(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R8-02 (post-commit _save_state failure in _start_subagent_task_review recovers or
    blocks cleanly), R8-03 (startup-recovered blind review with missing worker still wakes
    source.tab_id on pass), R8-04 (TaskMailbox followup during create_tab buffered & drained),
    and R8-05 (failed release during continue error still marks Task FAILED)."""
    from claude_hub.models import (
        AgentReport,
        AgentReportState,
        ContinueTaskRequest,
        ReviewDecision,
    )
    from claude_hub.models.schema_domains.execution import TaskSourceReference
    from claude_hub.models.task_mailbox import TaskActorRole

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    # R8-03: Startup recovers a crashed REVIEW task WITH trigger report and source.tab_id="parent-1"
    # even when the original worker subagent record is MISSING -> review passes AND wakes parent-1!
    now = wm._runtime_now()
    t_rec_mw = wm.create_task(
        "ws-demo",
        WorkspaceTaskCreate(
            title="Recovered review with missing worker",
            prompt="Ship feature",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            source=TaskSourceReference(kind="chat", tab_id="parent-1", agent_id="sa-lost-worker"),
        ),
    )
    wm.tasks[t_rec_mw.id] = t_rec_mw.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "subagent_id": "sa-lost-worker",
            "review_cycle": 1,
            "review_attempts": 1,
            "review_requested_at": now,
            "review_completed_at": None,
            "review_session_id": None,
        }
    )
    wm.reports["rep-r8-03"] = AgentReport(
        id="rep-r8-03",
        workspace_id="ws-demo",
        task_id=t_rec_mw.id,
        session_id="subagent:sa-lost-worker",
        state=AgentReportState.COMPLETED,
        message="Done before crash",
        review_decision=ReviewDecision.REQUEST,
        review_cycle=1,
        created_at=now,
    )

    def review_pass_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
        if "<task-review>" in text:
            return '<task-review>{"verdict":"review_passed","summary":"Recovered pass","findings":[]}</task-review>'
        return f"worker:{visible}"

    chats.turn_handler = review_pass_handler
    await service.start()
    try:
        await _wait_until(
            lambda: wm.tasks[t_rec_mw.id].human_acceptance_requested_at is not None
            and any(
                f"Task: {t_rec_mw.id}" in n["message"] and "Review: passed" in n["message"]
                for n in chats.notifications
            )
        )

        # R8-02a: _save_state commits ws-demo and THEN raises (simulating another workspace save
        # failing) during _start_subagent_task_review -> post-save recovery schedules blind review!
        chats.notifications.clear()
        orig_save_state = wm._save_state
        fail_save_state_once = True

        def commit_ws_then_fail() -> None:
            nonlocal fail_save_state_once
            wm._save_workspace_state("ws-demo")
            if fail_save_state_once:
                fail_save_state_once = False
                raise OSError("unrelated workspace save failed")

        monkeypatch.setattr(wm, "_save_state", commit_ws_then_fail)
        rec_r2, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Review start post-commit save failure",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        r2_tid = rec_r2.task_id
        assert r2_tid is not None
        await _wait_until(
            lambda: wm.tasks[r2_tid].human_acceptance_requested_at is not None
            and any(
                f"Task: {r2_tid}" in n["message"] and "Review: passed" in n["message"]
                for n in chats.notifications
            )
        )
        monkeypatch.setattr(wm, "_save_state", orig_save_state)

        # R8-02b: When BOTH _save_state fails after commit AND rescheduling blind review raises,
        # the Task transitions cleanly to blocked REVIEW + sends blocked wakeup (never stranded)!
        chats.notifications.clear()
        fail_save_state_b = True

        def commit_ws_then_fail_b() -> None:
            nonlocal fail_save_state_b
            wm._save_workspace_state("ws-demo")
            if fail_save_state_b:
                fail_save_state_b = False
                raise OSError("other ws failed B")

        orig_sched = wm._schedule_blind_review

        def fail_sched(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("scheduler down")

        monkeypatch.setattr(wm, "_save_state", commit_ws_then_fail_b)
        monkeypatch.setattr(wm, "_schedule_blind_review", fail_sched)
        rec_r2b, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Review start post-commit + scheduler down",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        r2b_tid = rec_r2b.task_id
        assert r2b_tid is not None
        await _wait_until(
            lambda: wm.tasks[r2b_tid].status == WorkspaceTaskStatus.REVIEW
            and wm.tasks[r2b_tid].review_requested_at is None
            and wm.tasks[r2b_tid].review_completed_at is not None
            and any(
                f"Task: {r2b_tid}" in n["message"] and "Review: blocked" in n["message"]
                for n in chats.notifications
            )
        )
        monkeypatch.setattr(wm, "_save_state", orig_save_state)
        monkeypatch.setattr(wm, "_schedule_blind_review", orig_sched)

        # R8-04: Follow-up arriving during create_tab (Task is WORKING, subagent not yet published)
        # is buffered and drained immediately after publish+spawn!
        t_create_fu = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Create window followup",
                prompt="Initial",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        create_tab_entered = asyncio.Event()
        create_tab_release = asyncio.Event()
        worker_turn_gate = asyncio.Event()

        async def pause_create_tab(kwargs: Dict[str, Any]) -> None:
            if kwargs.get("subagent_id") == wm.tasks[t_create_fu.id].subagent_id:
                create_tab_entered.set()
                await create_tab_release.wait()

        async def steerable_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            await worker_turn_gate.wait()
            return f"done:{visible}"

        chats.create_hook = pause_create_tab
        chats.turn_handler = steerable_handler
        create_fut = asyncio.create_task(
            service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="First turn while followup arrives",
                    parent_tab_id="parent-1",
                    task_id=t_create_fu.id,
                )
            )
        )
        await asyncio.wait_for(create_tab_entered.wait(), timeout=5.0)
        assert wm.tasks[t_create_fu.id].status == WorkspaceTaskStatus.WORKING
        await wm.followup_task(
            "ws-demo",
            t_create_fu.id,
            "Followup during create_tab",
            "fu-r8-04-create",
            actor_role=TaskActorRole.HUMAN,
        )
        create_tab_release.set()
        rec_cf, _ = await create_fut
        chats.create_hook = None
        await _wait_until(
            lambda: "fu-r8-04-create" in wm.tasks[t_create_fu.id].delivered_call_ids
            or bool(service._pending_boundary_steers.get(rec_cf.id))
        )
        worker_turn_gate.set()
        await _wait_until(
            lambda: "fu-r8-04-create" in wm.tasks[t_create_fu.id].delivered_call_ids
            and wm.tasks[t_create_fu.id].status == WorkspaceTaskStatus.REVIEW
        )

        # R8-05: If service.send() fails AND _release_followup_call_id_to_pending raises,
        # _mark_task_failed_from_subagent MUST STILL execute (no stranded WORKING task)!
        orig_send = service.send
        orig_release = lifecycle_mod._release_followup_call_id_to_pending

        async def fail_send_r805(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("send boom r8-05")

        async def fail_release_r805(*args: Any, **kwargs: Any) -> None:
            raise OSError("release save boom r8-05")

        monkeypatch.setattr(service, "send", fail_send_r805)
        monkeypatch.setattr(
            lifecycle_mod, "_release_followup_call_id_to_pending", fail_release_r805
        )
        with pytest.raises(RuntimeError, match="send boom r8-05"):
            await wm.continue_task(
                t_create_fu.id,
                ContinueTaskRequest(message="Trigger send + release error"),
                call_id="fu-r8-05-fail",
            )
        monkeypatch.setattr(service, "send", orig_send)
        monkeypatch.setattr(lifecycle_mod, "_release_followup_call_id_to_pending", orig_release)
        assert wm.tasks[t_create_fu.id].status == WorkspaceTaskStatus.FAILED
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_round9_delivery_race_active_review_continue_rollback_mailbox_done_and_post_commit_verdict(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers R9-01 (delivery.py fenced under workspace_mutation_lock vs subagent binding),
    R9-02 (live continuation rejects overlapping active blind review while preserving auto-rework),
    R9-03 (creation rollback preserves concurrent TaskMailbox followup state),
    R9-04 (DONE closes linked subagent immediately even if _write_task_record fails),
    and R9-05 (post-commit save errors on verdict/direct completion still deliver wakeup)."""
    from claude_hub.models import (
        ContinueTaskRequest,
        ManagedSession,
        ManagedSessionStatus,
        WorkspaceSessionRole,
        WorkspaceTaskUpdate,
    )
    from claude_hub.models.task_mailbox import TaskActorRole
    from claude_hub.services.workspace_manager._task_execution import TaskExecutionConflict

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]
    repo_dir: Path = env["repo_dir"]

    chats.turn_handler = lambda tab_id, text, turn_id, visible: f"ok:{visible}"
    await service.start()
    try:
        # R9-01: Queued task assigned to idle session; while delivery awaits _rename_session_for_task,
        # a Subagent binds and claims the Task -> delivery aborts cleanly without dual execution!
        now = wm._runtime_now()
        idle_sess = ManagedSession(
            id="sess-idle-r9",
            workspace_id="ws-demo",
            tab_id="tab-idle-r9",
            role=WorkspaceSessionRole.WORKER,
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            status=ManagedSessionStatus.IDLE,
            title="Idle Worker",
            workspace_path=str(repo_dir),
            tmux_session="",
            created_at=now,
            updated_at=now,
        )
        wm.sessions[idle_sess.id] = idle_sess
        t_race = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="Dispatch vs subagent race",
                prompt="Work",
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        wm.tasks[t_race.id] = t_race.model_copy(
            update={"status": WorkspaceTaskStatus.QUEUED, "session_id": idle_sess.id}
        )

        rename_entered = asyncio.Event()
        rename_release = asyncio.Event()
        sent_to_session: list[str] = []

        async def paused_rename(sess: Any, task: Any, **kwargs: Any) -> Any:
            rename_entered.set()
            await rename_release.wait()
            return sess

        async def fake_resume(sid: str) -> None:
            return None

        async def spy_send_dispatch(sid: str, cid: str, prompt: str) -> None:
            sent_to_session.append(sid)

        monkeypatch.setattr(wm, "_rename_session_for_task", paused_rename)
        monkeypatch.setattr(wm, "_resume_chat_session", fake_resume)
        monkeypatch.setattr(wm, "_send_dispatch_message", spy_send_dispatch)

        dispatch_fut = asyncio.create_task(
            wm._dispatch_task_to_session(wm.tasks[t_race.id], idle_sess)
        )
        await asyncio.wait_for(rename_entered.wait(), timeout=5.0)

        # Subagent binds & claims t_race while delivery is paused in _rename_session_for_task!
        rec_r1, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Subagent wins race",
                parent_tab_id="parent-1",
                task_id=t_race.id,
            )
        )
        rename_release.set()
        await dispatch_fut
        # Delivery MUST NOT have claimed idle_sess, overwritten subagent_id, or sent a prompt!
        assert sent_to_session == []
        assert wm.sessions[idle_sess.id].task_id is None
        assert wm.tasks[t_race.id].subagent_id == rec_r1.id
        await _wait_until(lambda: wm.tasks[t_race.id].status == WorkspaceTaskStatus.REVIEW)

        # R9-04: Committed DONE closes linked subagent immediately even if _write_task_record fails!
        orig_write_rec = wm._write_task_record

        def boom_write_record(task_arg: Any) -> None:
            raise RuntimeError("disk record render failed")

        monkeypatch.setattr(wm, "_write_task_record", boom_write_record)
        with pytest.raises(RuntimeError, match="disk record render failed"):
            await wm.update_task(t_race.id, WorkspaceTaskUpdate(status=WorkspaceTaskStatus.DONE))
        monkeypatch.setattr(wm, "_write_task_record", orig_write_rec)
        assert wm.tasks[t_race.id].status == WorkspaceTaskStatus.DONE
        assert rec_r1.closed is True

        # R9-02: Live continuation rejects overlapping active blind review with TaskExecutionConflict!
        rev_started = asyncio.Event()
        rev_release = asyncio.Event()

        async def hold_review_r9(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "<task-review>" in text:
                rev_started.set()
                await rev_release.wait()
                return '<task-review>{"verdict":"review_passed","summary":"OK","findings":[]}</task-review>'
            return "worker done"

        chats.turn_handler = hold_review_r9
        rec_r2, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Reviewed for R9-02",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        r2_tid = rec_r2.task_id
        assert r2_tid is not None
        await asyncio.wait_for(rev_started.wait(), timeout=5.0)
        with pytest.raises(TaskExecutionConflict, match="active blind review"):
            await wm.continue_task(r2_tid, ContinueTaskRequest(message="Overlap active review"))
        rev_release.set()
        await _wait_until(lambda: wm.tasks[r2_tid].human_acceptance_requested_at is not None)

        # R9-03: Creation rollback after concurrent TaskMailbox followup preserves the Task +
        # pending_call_ids (does NOT delete the newly created Task or orphan its mailbox event)!
        create_entered = asyncio.Event()
        create_release = asyncio.Event()
        created_tid_holder: list[str] = []

        async def fail_create_after_followup(kwargs: Dict[str, Any]) -> None:
            sub_id = kwargs.get("subagent_id")
            matching = [t.id for t in wm.tasks.values() if t.subagent_id == sub_id]
            if matching:
                created_tid_holder.append(matching[0])
                create_entered.set()
                await create_release.wait()
                raise RuntimeError("tab creation failed after followup")

        chats.create_hook = fail_create_after_followup
        create_fut = asyncio.create_task(
            service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="Create fails after followup",
                    parent_tab_id="parent-1",
                    create_task=True,
                    task_mode="direct",
                )
            )
        )
        await asyncio.wait_for(create_entered.wait(), timeout=5.0)
        new_tid = created_tid_holder[0]
        await wm.followup_task(
            "ws-demo",
            new_tid,
            "Important followup during failed create",
            "fu-r9-03-keep",
            actor_role=TaskActorRole.HUMAN,
        )
        create_release.set()
        with pytest.raises(RuntimeError, match="tab creation failed after followup"):
            await create_fut
        chats.create_hook = None
        # Task MUST be preserved in TODO with subagent_id=None and fu-r9-03-keep intact!
        assert new_tid in wm.tasks
        assert wm.tasks[new_tid].status == WorkspaceTaskStatus.TODO
        assert wm.tasks[new_tid].subagent_id is None
        assert "fu-r9-03-keep" in wm.tasks[new_tid].pending_call_ids

        # R9-05a: Post-commit save error on direct turn completion still delivers parent wakeup!
        chats.notifications.clear()
        chats.turn_handler = lambda tab_id, text, turn_id, visible: "direct finished"
        orig_save_ws = wm._save_workspace_state
        save_count = 0

        def fail_third_ws_save_post_commit(workspace_id: str) -> None:
            nonlocal save_count
            save_count += 1
            orig_save_ws(workspace_id)
            if save_count == 3:
                # 1=create TODO, 2=dispatch WORKING, 3=on_subagent_turn_finished REVIEW!
                raise OSError("post-commit error after direct REVIEW commit")

        monkeypatch.setattr(wm, "_save_workspace_state", fail_third_ws_save_post_commit)
        rec_r5a, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Direct post-commit wakeup test",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
            )
        )
        r5a_tid = rec_r5a.task_id
        assert r5a_tid is not None
        await _wait_until(
            lambda: wm.tasks[r5a_tid].status == WorkspaceTaskStatus.REVIEW
            and any(f"Task: {r5a_tid}" in n["message"] for n in chats.notifications)
        )
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws)

        # R9-05b: Post-commit save error on blind review verdict commit still delivers wakeup!
        chats.notifications.clear()
        chats.turn_handler = lambda tab_id, text, turn_id, visible: (
            '<task-review>{"verdict":"review_passed","summary":"Post-commit verdict pass","findings":[]}</task-review>'
            if "<task-review>" in text
            else "reviewed work done"
        )
        verdict_post_commit_armed = False

        def fail_verdict_save_post_commit(workspace_id: str) -> None:
            nonlocal verdict_post_commit_armed
            orig_save_ws(workspace_id)
            if verdict_post_commit_armed and any(
                r.state == AgentReportState.REVIEW_PASSED and r.task_id == r5b_tid
                for r in wm.reports.values()
            ):
                verdict_post_commit_armed = False
                raise OSError("post-commit error after verdict save")

        from claude_hub.models import AgentReportState

        monkeypatch.setattr(wm, "_save_workspace_state", fail_verdict_save_post_commit)
        rec_r5b, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Reviewed post-commit verdict wakeup test",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        r5b_tid = rec_r5b.task_id
        assert r5b_tid is not None
        verdict_post_commit_armed = True
        await _wait_until(
            lambda: wm.tasks[r5b_tid].human_acceptance_requested_at is not None
            and any(
                f"Task: {r5b_tid}" in n["message"] and "Review: passed" in n["message"]
                for n in chats.notifications
            )
        )
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_round10_dispatch_fence_post_review_followup_push_cas_and_closure_safety(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Covers R10-01 through R10-07."""
    from types import SimpleNamespace

    from claude_hub.api.workspaces import BulkCleanupReviewRequest, bulk_cleanup_review
    from claude_hub.models import (
        AgentReport,
        AgentReportState,
        ManagedSession,
        ManagedSessionStatus,
        ManualTaskControlRequest,
        SessionKind,
        WorkspaceSessionRole,
        WorkspaceTaskCreate,
        WorkspaceTaskMode,
    )
    from claude_hub.models.schemas import TaskProgressSnapshot, TaskProgressState
    from claude_hub.models.task_mailbox import TaskActorRole
    from claude_hub.services.task_transitions import apply_task_update
    from claude_hub.services.work_pipeline import _run_git, push_task_feature_branch
    from claude_hub.services.workspace_manager import readonly_completion as rc_mod

    service: SubagentService = env["service"]
    wm: WorkspaceManager = env["wm"]
    chats: FakeLifecycleChats = env["chats"]

    await service.start()
    try:
        # ── R10-01: Dispatch claim + reciprocal messaging fence prevent stale session delivery ──
        # Part A: Abort + subagent bind during _evo_topic_snapshot_block (before claim lock).
        t_r1 = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="R10-01 race task A",
                prompt="Work A",
                agent_type=AgentType.CLAUDE,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        now = wm._runtime_now()
        sess_r1 = ManagedSession(
            id="sess-r10-01",
            workspace_id="ws-demo",
            tab_id="tab-sess-r10-01",
            role=WorkspaceSessionRole.WORKER,
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            status=ManagedSessionStatus.IDLE,
            title="Worker R10",
            workspace_path=str(env["repo_dir"]),
            tmux_session="",
            created_at=now,
            updated_at=now,
        )
        wm.sessions[sess_r1.id] = sess_r1
        wm._save_state()

        sent_to_session: list[tuple[str, str]] = []

        async def spy_send_session_locked(
            session_id: str,
            message: str,
            attachments: Any = None,
            call_id: str | None = None,
            **kwargs: Any,
        ) -> None:
            sent_to_session.append((session_id, str(call_id or "")))

        monkeypatch.setattr(wm, "_send_session_message_locked", spy_send_session_locked)
        monkeypatch.setattr(wm, "_resume_chat_session", lambda sid: asyncio.sleep(0))
        monkeypatch.setattr(wm, "_rename_session_for_task", lambda s, t: asyncio.sleep(0, result=s))

        # Bind t_r1 to a subagent while _evo_topic_snapshot_block executes on a worker thread.
        loop = asyncio.get_running_loop()
        orig_evo = wm._evo_topic_snapshot_block
        evo_hit = asyncio.Event()
        evo_proceed = asyncio.Event()

        def blocking_evo(ws: Any, task: Any, sess: Any) -> str:
            loop.call_soon_threadsafe(evo_hit.set)
            fut = asyncio.run_coroutine_threadsafe(evo_proceed.wait(), loop)
            fut.result(timeout=5.0)
            return ""

        monkeypatch.setattr(wm, "_evo_topic_snapshot_block", blocking_evo)
        disp_fut = asyncio.create_task(wm._dispatch_task_to_session_workspace(t_r1, sess_r1))
        await asyncio.wait_for(evo_hit.wait(), timeout=5.0)
        rec_r1a, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Take over t_r1",
                parent_tab_id="parent-1",
                task_id=t_r1.id,
            )
        )
        evo_proceed.set()
        await disp_fut
        monkeypatch.setattr(wm, "_evo_topic_snapshot_block", orig_evo)
        assert sent_to_session == []
        assert wm.tasks[t_r1.id].subagent_id == rec_r1a.id
        assert wm.tasks[t_r1.id].session_id is None
        await _wait_until(lambda: wm.tasks[t_r1.id].status == WorkspaceTaskStatus.REVIEW)

        # Part B: Direct reciprocal fence in messaging/delivery.py blocks stale dispatch: call_id
        # even if the task was aborted and rebound to a subagent AFTER claim lock released.
        t_r1b = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="R10-01 race task B",
                prompt="Work B",
                agent_type=AgentType.CLAUDE,
                task_mode=WorkspaceTaskMode.DIRECT,
            ),
        )
        wm.sessions[sess_r1.id] = sess_r1.model_copy(
            update={"task_id": t_r1b.id, "current_task_id": t_r1b.id}
        )
        wm.tasks[t_r1b.id] = apply_task_update(
            t_r1b,
            {"status": WorkspaceTaskStatus.QUEUED, "session_id": sess_r1.id},
            cause="start",
        )
        wm._save_state()
        stale_call_id = f"dispatch:{t_r1b.id}:{t_r1b.dispatch_attempt}"
        # Abort + rebind to a subagent before send_session_message / resume_existing_call runs.
        await wm.abort_task(t_r1b.id, ManualTaskControlRequest(reason="abort before bind"))
        rec_r1b, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Own t_r1b",
                parent_tab_id="parent-1",
                task_id=t_r1b.id,
            )
        )
        assert await wm.resume_existing_call(sess_r1.id, stale_call_id) is False
        await wm.send_session_message(sess_r1.id, "Stale dispatch prompt", call_id=stale_call_id)
        assert sent_to_session == []
        assert wm.tasks[t_r1b.id].subagent_id == rec_r1b.id
        await _wait_until(lambda: wm.tasks[t_r1b.id].status == WorkspaceTaskStatus.REVIEW)

        # ── R10-02: Deferred followup during reviewed finalization survives active blind review ──
        rev2_started = asyncio.Event()
        rev2_release = asyncio.Event()
        worker2_prompts: list[str] = []

        async def r10_02_handler(tab_id: str, text: str, turn_id: str, visible: str) -> str:
            if "<task-review>" in text:
                rev2_started.set()
                await rev2_release.wait()
                return '<task-review>{"verdict":"review_passed","summary":"Round ok","findings":[]}</task-review>'
            worker2_prompts.append(visible)
            return f"worker reply {len(worker2_prompts)}"

        chats.turn_handler = r10_02_handler
        orig_on_finished = subagents_mod.on_subagent_turn_finished
        injected_followup = False

        async def inject_followup_while_finalizing(
            svc: Any, rec: Subagent, turn: SubagentTurn, **kwargs: Any
        ) -> bool:
            nonlocal injected_followup
            if not injected_followup and rec.task_id == r2_tid_box[0]:
                injected_followup = True
                # Task is STILL WORKING while rec.id is in service._finalizing_turns!
                # This defers into service._pending_post_finalization_followups first,
                # then orig_on_finished transitions to REVIEW + launches blind review.
                await wm.followup_task(
                    "ws-demo",
                    rec.task_id,
                    "Please also add edge-case check",
                    "fu-r10-02-post-review",
                    actor_role=TaskActorRole.HUMAN,
                )
            return await orig_on_finished(svc, rec, turn, **kwargs)

        r2_tid_box: list[str] = [""]
        monkeypatch.setattr(
            subagents_mod, "on_subagent_turn_finished", inject_followup_while_finalizing
        )
        rec_r2, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="Initial reviewed task R10-02",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="reviewed",
            )
        )
        assert rec_r2.task_id is not None
        r2_tid = rec_r2.task_id
        r2_tid_box[0] = r2_tid
        await asyncio.wait_for(rev2_started.wait(), timeout=5.0)
        # Allow post-finalization drain to run while blind review is still held open.
        await asyncio.sleep(0.05)
        assert wm.tasks[r2_tid].status == WorkspaceTaskStatus.REVIEW
        assert "fu-r10-02-post-review" in wm.tasks[r2_tid].pending_call_ids
        assert r2_tid in lifecycle_mod._pending_post_review_followups
        # Release blind review: deferred followup MUST automatically drain & run cycle 2!
        rev2_release.set()
        await _wait_until(
            lambda: "fu-r10-02-post-review" in wm.tasks[r2_tid].delivered_call_ids
            and len(worker2_prompts) >= 2
            and any("edge-case check" in p for p in worker2_prompts)
        )
        monkeypatch.setattr(subagents_mod, "on_subagent_turn_finished", orig_on_finished)

        # ── R10-03: auto_push_remote uses task.cwd and refuses drifted branch/HEAD ──
        origin_bare = tmp_path / "r10_03_origin.git"
        work_cwd = tmp_path / "r10_03_linked_wt"
        assert (await _run_git(["init", "--bare", str(origin_bare)], cwd=str(tmp_path)))[0] == 0
        # Configure bare origin on the workspace's repo_dir (which stays on main) and create
        # an explicit linked worktree passed only via task.cwd (worktree_path=None).
        await _run_git(["remote", "remove", "origin"], cwd=str(env["repo_dir"]))
        assert (
            await _run_git(["remote", "add", "origin", str(origin_bare)], cwd=str(env["repo_dir"]))
        )[0] == 0
        assert (
            await _run_git(
                ["worktree", "add", "-b", "feat/r10-03", str(work_cwd)],
                cwd=str(env["repo_dir"]),
            )
        )[0] == 0
        (work_cwd / "feat.txt").write_text("reviewed v1\n")
        assert (await _run_git(["add", "feat.txt"], cwd=str(work_cwd)))[0] == 0
        assert (await _run_git(["commit", "-m", "feat v1"], cwd=str(work_cwd)))[0] == 0
        rc_sha, sha_v1, _ = await _run_git(["rev-parse", "HEAD"], cwd=str(work_cwd))
        assert rc_sha == 0
        sha_v1 = sha_v1.strip()

        t_push = wm.create_task(
            "ws-demo",
            WorkspaceTaskCreate(
                title="R10-03 push task",
                prompt="Push reviewed commit from task.cwd",
                agent_type=AgentType.CLAUDE,
                task_mode=WorkspaceTaskMode.REVIEWED,
                cwd=str(work_cwd),
                auto_push_remote=True,
            ),
        )
        now = wm._runtime_now()
        # Move into reviewed REVIEW state with matching cycle worker report + latest_progress.
        wm.tasks[t_push.id] = apply_task_update(
            t_push,
            {
                "status": WorkspaceTaskStatus.REVIEW,
                "auto_push_remote": True,
                "reviewed_cycle": 1,
                "review_completed_at": now,
                "human_acceptance_requested_at": now,
                "latest_progress": TaskProgressSnapshot(
                    state=TaskProgressState.COMPLETED,
                    summary="done",
                    validation=f"git branch=feat/r10-03 head={sha_v1[:12]} dirty=0",
                    call_id="prog-r10-03",
                    execution_epoch=t_push.execution_epoch,
                    reported_at=now,
                ),
            },
            cause="manual",
        )
        pass_rep = AgentReport(
            id="rep-r10-03-pass",
            workspace_id="ws-demo",
            task_id=t_push.id,
            session_id="subagent-reviewer:r10",
            state=AgentReportState.REVIEW_PASSED,
            message="passed",
            review_cycle=1,
            created_at=now,
        )
        wm.reports[pass_rep.id] = pass_rep
        # Restore real _after_review_passed_effects (the env fixture mocks it out globally).
        monkeypatch.setattr(
            wm,
            "_after_review_passed_effects",
            WorkspaceManager._after_review_passed_effects.__get__(wm, WorkspaceManager),
        )
        await wm._after_review_passed_effects(t_push.id, "subagent-reviewer:r10", pass_rep)
        assert wm.tasks[t_push.id].remote_pushed_ref == f"origin/feat/r10-03@{sha_v1[:7]}"
        assert wm.tasks[t_push.id].remote_push_error is None

        # Drift HEAD with a new unreviewed commit -> MUST refuse push with explicit error!
        (work_cwd / "feat.txt").write_text("unreviewed v2\n")
        assert (await _run_git(["add", "feat.txt"], cwd=str(work_cwd)))[0] == 0
        assert (await _run_git(["commit", "-m", "unreviewed v2"], cwd=str(work_cwd)))[0] == 0
        wm.tasks[t_push.id] = wm.tasks[t_push.id].model_copy(update={"remote_pushed_ref": None})
        await wm._after_review_passed_effects(t_push.id, "subagent-reviewer:r10", pass_rep)
        assert wm.tasks[t_push.id].remote_pushed_ref is None
        assert "drifted HEAD" in (wm.tasks[t_push.id].remote_push_error or "")

        # Drift branch -> push_task_feature_branch MUST refuse with expected branch error!
        assert (await _run_git(["checkout", "-b", "feat/r10-03-other"], cwd=str(work_cwd)))[0] == 0
        ref_b, err_b = await push_task_feature_branch(
            wm.workspaces["ws-demo"],
            wm.tasks[t_push.id],
            cwd=str(work_cwd),
            expected_branch="feat/r10-03",
            expected_head_sha=sha_v1,
        )
        assert ref_b is None
        assert "expected reviewed branch" in (err_b or "")

        # ── R10-04: Continuation & followup compensation use full equality (preserve pending_call_ids) ──
        chats.turn_handler = lambda tab_id, text, turn_id, visible: "r10-04 ok"
        rec_r4, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="R10-04 task",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
                keep=True,
            )
        )
        r4_tid = rec_r4.task_id
        assert r4_tid is not None
        await _wait_until(lambda: wm.tasks[r4_tid].status == WorkspaceTaskStatus.REVIEW)
        orig_save_ws = wm._save_workspace_state
        r4_injected = False

        def post_commit_err_with_concurrent_pending(workspace_id: str) -> None:
            nonlocal r4_injected
            orig_save_ws(workspace_id)
            if not r4_injected and wm.tasks[r4_tid].status == WorkspaceTaskStatus.WORKING:
                r4_injected = True
                # Simulate a concurrent _stage_task_followup_pending that appends to
                # pending_call_ids WITHOUT touching updated_at!
                cur = wm.tasks[r4_tid]
                wm.tasks[r4_tid] = cur.model_copy(
                    update={"pending_call_ids": [*cur.pending_call_ids, "cid-concurrent-r10-04"]}
                )
                raise OSError("post-commit error after continue commit")

        monkeypatch.setattr(wm, "_save_workspace_state", post_commit_err_with_concurrent_pending)
        with pytest.raises(RuntimeError, match="post-commit error after continue commit"):
            await lifecycle_mod.continue_subagent_task(
                wm, wm.tasks[r4_tid], "Rework R10-04", call_id="cid-r10-04-cont"
            )
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws)
        # Task MUST roll back cleanly to REVIEW (cycle 1) AND preserve BOTH call_ids!
        assert wm.tasks[r4_tid].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[r4_tid].review_cycle == 1
        assert "cid-concurrent-r10-04" in wm.tasks[r4_tid].pending_call_ids
        assert "cid-r10-04-cont" in wm.tasks[r4_tid].pending_call_ids
        assert "cid-r10-04-cont" not in wm.tasks[r4_tid].processing_call_ids

        # Also verify rollback_task_followup preserves concurrent pending_call_ids with same updated_at!
        prep_r4 = await lifecycle_mod.prepare_task_for_subagent_followup(
            service,
            rec_r4,
            prompt="Followup R10-04b",
            call_id="cid-r10-04b",
            error_cls=SubagentError,
        )
        assert prep_r4 is not None
        cand_turn = service._new_turn("cid-r10-04b", 60, "digest-r10-04b")
        rec_r4.turns.append(cand_turn)
        service._pending_spawn_turns.add(cand_turn.turn_id)
        try:
            assert (
                await lifecycle_mod.confirm_task_followup_for_spawn(
                    service, rec_r4, prep_r4, candidate_turn=cand_turn
                )
                is True
            )
        finally:
            service._pending_spawn_turns.discard(cand_turn.turn_id)
        # Inject concurrent pending_call_ids without touching updated_at!
        wm.tasks[r4_tid] = wm.tasks[r4_tid].model_copy(
            update={"pending_call_ids": [*wm.tasks[r4_tid].pending_call_ids, "cid-keep-r10-04b"]}
        )
        await lifecycle_mod.rollback_task_followup(prep_r4, subagent_id=rec_r4.id)
        rec_r4.turns.remove(cand_turn)
        assert wm.tasks[r4_tid].status == WorkspaceTaskStatus.REVIEW
        assert wm.tasks[r4_tid].review_cycle == 1
        assert "cid-keep-r10-04b" in wm.tasks[r4_tid].pending_call_ids

        # ── R10-05: Concurrent _save() preserves unpublished pending record on disk ──
        confirm_entered = asyncio.Event()
        confirm_release = asyncio.Event()
        orig_confirm_spawn = subagents_mod.confirm_prepared_task_for_spawn
        pending_sub_holder: list[str] = []

        async def hold_confirm_spawn(prepared: Any, subagent_id: str) -> bool:
            pending_sub_holder.append(subagent_id)
            confirm_entered.set()
            await confirm_release.wait()
            return await orig_confirm_spawn(prepared, subagent_id)

        monkeypatch.setattr(subagents_mod, "confirm_prepared_task_for_spawn", hold_confirm_spawn)
        create_r5 = asyncio.create_task(
            service.create(
                SubagentCreate(
                    agent_type=AgentType.CLAUDE,
                    prompt="R10-05 pending durable test",
                    parent_tab_id="parent-1",
                    create_task=True,
                    task_mode="direct",
                )
            )
        )
        await asyncio.wait_for(confirm_entered.wait(), timeout=5.0)
        pending_sid = pending_sub_holder[0]
        assert pending_sid not in service._subagents
        assert pending_sid in service._pending_durable_records
        # Concurrent _save() from another operation MUST NOT wipe out pending_sid from disk!
        await service._save()
        disk_doc = subagents_mod.read_document(service.path)
        assert pending_sid in disk_doc["subagents"]
        confirm_release.set()
        rec_r5, _ = await create_r5
        monkeypatch.setattr(subagents_mod, "confirm_prepared_task_for_spawn", orig_confirm_spawn)
        assert rec_r5.id == pending_sid
        assert rec_r5.task_id is not None
        r5_tid = rec_r5.task_id
        assert pending_sid not in service._pending_durable_records
        assert pending_sid in service._subagents
        await _wait_until(lambda: wm.tasks[r5_tid].status == WorkspaceTaskStatus.REVIEW)

        # ── R10-06: bulk_cleanup_review & _handle_review_report close subagent in finally on post-DONE error ──
        # Part A: _handle_review_report post-DONE exception inside auto_complete_readonly_task_if_eligible.
        rec_r6a, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="R10-06a task",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
                keep=True,
            )
        )
        r6a_tid = rec_r6a.task_id
        assert r6a_tid is not None
        await _wait_until(lambda: wm.tasks[r6a_tid].status == WorkspaceTaskStatus.REVIEW)
        orig_auto_complete = rc_mod.auto_complete_readonly_task_if_eligible

        async def commit_done_then_raise(mgr: Any, tid: str, report: Any) -> bool:
            if tid == r6a_tid:
                mgr.tasks[tid] = apply_task_update(
                    mgr.tasks[tid],
                    {
                        "status": WorkspaceTaskStatus.DONE,
                        "completed_at": mgr._runtime_now(),
                        "closed_reason": "readonly_auto_done",
                    },
                    cause="readonly_auto_done",
                )
                mgr._save_workspace_state(mgr.tasks[tid].workspace_id)
                raise OSError("post-DONE task record write failed")
            return await orig_auto_complete(mgr, tid, report)

        monkeypatch.setattr(
            rc_mod, "auto_complete_readonly_task_if_eligible", commit_done_then_raise
        )
        now = wm._runtime_now()
        rev_sess_r6 = ManagedSession(
            id="rev-r10-06a",
            workspace_id="ws-demo",
            tab_id="tab-rev-r10-06a",
            role=WorkspaceSessionRole.REVIEWER,
            agent_type=AgentType.CODEX,
            session_kind=SessionKind.CHAT,
            status=ManagedSessionStatus.IDLE,
            title="Reviewer R6",
            workspace_path=str(env["repo_dir"]),
            tmux_session="",
            created_at=now,
            updated_at=now,
        )
        rep_r6a = AgentReport(
            id="rep-r10-06a",
            workspace_id="ws-demo",
            task_id=r6a_tid,
            session_id=rev_sess_r6.id,
            state=AgentReportState.REVIEW_PASSED,
            message="passed",
            review_cycle=wm.tasks[r6a_tid].review_cycle,
            created_at=now,
        )
        wm.tasks[r6a_tid] = wm.tasks[r6a_tid].model_copy(
            update={"review_requested_at": now, "review_completed_at": None, "reviewed_cycle": 0}
        )
        with pytest.raises(OSError, match="post-DONE task record write failed"):
            await wm._handle_review_report(wm.tasks[r6a_tid], rev_sess_r6, rep_r6a)
        monkeypatch.setattr(rc_mod, "auto_complete_readonly_task_if_eligible", orig_auto_complete)
        assert wm.tasks[r6a_tid].status == WorkspaceTaskStatus.DONE
        assert service.get(rec_r6a.id).closed is True

        # Part B: bulk_cleanup_review post-DONE exception still closes linked subagent.
        rec_r6b, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="R10-06b bulk task",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
                keep=True,
            )
        )
        r6b_tid = rec_r6b.task_id
        assert r6b_tid is not None
        await _wait_until(lambda: wm.tasks[r6b_tid].status == WorkspaceTaskStatus.REVIEW)
        import claude_hub.api.workspaces as api_ws_mod

        orig_api_wm = api_ws_mod.workspace_manager
        orig_bulk_cleanup = rc_mod.bulk_cleanup_review_tasks

        async def bulk_commit_then_raise(mgr: Any, **kwargs: Any) -> dict[str, Any]:
            mgr.tasks[r6b_tid] = apply_task_update(
                mgr.tasks[r6b_tid],
                {
                    "status": WorkspaceTaskStatus.DONE,
                    "completed_at": mgr._runtime_now(),
                    "closed_reason": "bulk_review_cleanup",
                },
                cause="bulk_review_cleanup",
            )
            mgr._save_workspace_state(mgr.tasks[r6b_tid].workspace_id)
            raise OSError("post-bulk write_task_record failed")

        monkeypatch.setattr(api_ws_mod, "workspace_manager", wm)
        monkeypatch.setattr(rc_mod, "bulk_cleanup_review_tasks", bulk_commit_then_raise)
        with pytest.raises(OSError, match="post-bulk write_task_record failed"):
            await bulk_cleanup_review(
                BulkCleanupReviewRequest(
                    workspace_id="ws-demo",
                    task_ids=[r6b_tid],
                    dry_run=False,
                ),
                current_user=cast(Any, SimpleNamespace(username="tester")),
            )
        monkeypatch.setattr(rc_mod, "bulk_cleanup_review_tasks", orig_bulk_cleanup)
        monkeypatch.setattr(api_ws_mod, "workspace_manager", orig_api_wm)
        assert wm.tasks[r6b_tid].status == WorkspaceTaskStatus.DONE
        assert service.get(rec_r6b.id).closed is True

        # ── R10-07: board.py _reconcile_natural_done_signals persists BEFORE closing subagent ──
        rec_r7, _ = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="R10-07 mr merged task",
                parent_tab_id="parent-1",
                create_task=True,
                task_mode="direct",
                keep=True,
            )
        )
        r7_tid = rec_r7.task_id
        assert r7_tid is not None
        await _wait_until(lambda: wm.tasks[r7_tid].status == WorkspaceTaskStatus.REVIEW)
        orig_mr_proj = wm._task_delivery_mr_projection

        def fake_mr_merged(task: WorkspaceTask) -> tuple[str | None, Any]:
            if task.id == r7_tid:
                return "merged", None
            return orig_mr_proj(task)

        monkeypatch.setattr(wm, "_task_delivery_mr_projection", fake_mr_merged)

        # Pre-commit save failure: MUST roll back memory to REVIEW and MUST NOT close subagent!
        def fail_pre_commit(workspace_id: str) -> None:
            raise OSError("pre-commit disk full")

        monkeypatch.setattr(wm, "_save_workspace_state", fail_pre_commit)
        with pytest.raises(OSError, match="pre-commit disk full"):
            wm._reconcile_natural_done_signals("ws-demo")
        await asyncio.sleep(0.05)
        assert wm.tasks[r7_tid].status == WorkspaceTaskStatus.REVIEW
        assert service.get(rec_r7.id).closed is False

        # Post-commit save failure: DONE landed on disk, so subagent MUST be closed!
        def fail_post_commit(workspace_id: str) -> None:
            orig_save_ws(workspace_id)
            raise OSError("post-commit metadata write failed")

        monkeypatch.setattr(wm, "_save_workspace_state", fail_post_commit)
        with pytest.raises(lifecycle_mod.WorkspaceSavePostCommitError):
            wm._reconcile_natural_done_signals("ws-demo")
        monkeypatch.setattr(wm, "_save_workspace_state", orig_save_ws)
        monkeypatch.setattr(wm, "_task_delivery_mr_projection", orig_mr_proj)
        assert wm.tasks[r7_tid].status == WorkspaceTaskStatus.DONE
        await _wait_until(lambda: service.get(rec_r7.id).closed is True)
    finally:
        await service.stop()
