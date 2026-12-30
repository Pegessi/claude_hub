"""Regression tests for Cycle 3 independent reviewer findings (P1 #1, #2, #3)."""

from __future__ import annotations

from datetime import datetime
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from claude_hub.api import subagents as subagents_api
from claude_hub.api import workspaces as ws_api
from claude_hub.auth.dependencies import get_current_user
from claude_hub.models.goal_run import (
    GoalRun,
    GoalRunStatus,
    SubagentModelPreference,
)
from claude_hub.models.schemas import (
    AgentReportCreate,
    AgentReportState,
    AgentRuntimeStatus,
    AgentType,
    EnsureWorkspaceAgentRequest,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    ProviderQuota,
    QuotaLimit,
    ReviewDecision,
    SessionKind,
    StreamModelOption,
    TerminalTab,
    User,
    Workspace,
    WorkspaceCreate,
    WorkspaceSessionRole,
    WorkspaceTaskCreate,
    WorkspaceTaskMode,
    WorkspaceTaskStatus,
)
from claude_hub.models.subagent import SubagentCreate
from claude_hub.services import cross_review_settings as settings_module
from claude_hub.services import cross_reviewer, maso_discovery
from claude_hub.services import subagents as subagents_service
from claude_hub.services.cross_review_settings import SubagentPrioritySettings

_wm = import_module("claude_hub.services.workspace_manager")
from claude_hub.services.dot import DotService, DotStore, reset_dot_service
from claude_hub.services.dot.store import Card
from claude_hub.services.goal_run import strict_review as strict_review_mod
from claude_hub.services.subagents import SubagentRuntime, SubagentService
from claude_hub.services.workspace_manager import WorkspaceManager


def _quota(
    provider: str,
    *,
    scope: str = "weekly",
    remaining: int = 80,
    state: str = "within",
    enforcing: bool = True,
) -> ProviderQuota:
    return ProviderQuota(
        provider=provider,
        available=True,
        state=state,  # type: ignore[arg-type]
        enforcing=enforcing,
        limits=[
            QuotaLimit(
                scope=scope,
                label=scope,
                state=state,  # type: ignore[arg-type]
                used_percent=max(0, 100 - remaining),
                remaining_percent=remaining,
            )
        ],
    )


@pytest.mark.asyncio
async def test_ui_default_auto_task_create_and_start_protects_codex_8pct_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #1: Untouched UI task payload (no agent_type) routes via saved priority & protects Codex 8%."""
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(settings_module, "resolve_runtime_home", lambda: tmp_path)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                SubagentModelPreference(provider="codex", model="gpt-5.4", effort="high"),
                SubagentModelPreference(provider="maso", model="model-argon", effort="high"),
            ],
            lightweight_candidates=[],
            quota_reserve_percent=15,
        )
    )

    async def fake_maso_probe(_env=None):
        return (
            "http://127.0.0.1:19004",
            [
                StreamModelOption(
                    id="model-argon",
                    label="Model Argon",
                    supported_reasoning_efforts=[
                        {
                            "id": "high",
                            "label": "High",
                            "provider_model_id": "model-argon_reasoning_high",
                        }
                    ],
                )
            ],
            "model-argon_reasoning_high",
        )

    async def fake_quotas():
        return {
            "codex": _quota("codex", scope="weekly", remaining=8, state="near"),
            "maso": _quota("maso", scope="model-argon", remaining=80, state="within"),
        }

    monkeypatch.setattr(cross_reviewer, "discover_maso_service", fake_maso_probe)
    monkeypatch.setattr(maso_discovery, "discover_maso_service", fake_maso_probe)
    monkeypatch.setattr(cross_reviewer, "read_cached_quota_map", fake_quotas)
    monkeypatch.setattr(native, "native_provider_binary_available", lambda p: p == AgentType.CODEX)

    ws_dir = tmp_path / "repo"
    ws_dir.mkdir()
    now = datetime.now()
    wm = WorkspaceManager.__new__(WorkspaceManager)
    WorkspaceManager.__init__(wm)
    wm._save_state = Mock()  # type: ignore[method-assign]
    wm._save_workspace_state = Mock()  # type: ignore[method-assign]
    wm._refresh_session_statuses = AsyncMock()  # type: ignore[method-assign]
    wm.workspaces["ws-auto"] = Workspace(
        id="ws-auto",
        name="AutoRepo",
        path=str(ws_dir),
        default_branch="main",
        session_prefix="ws-auto",
        created_at=now,
        updated_at=now,
    )

    spawned_requests: list[EnsureWorkspaceAgentRequest] = []

    async def fake_ensure(ws_id: str, req: EnsureWorkspaceAgentRequest) -> ManagedSession:
        spawned_requests.append(req)
        sess = ManagedSession(
            id="sess-auto-maso",
            workspace_id=ws_id,
            tab_id="tab-auto-maso",
            role=req.role,
            agent_type=req.agent_type,
            session_kind=req.session_kind,
            env=dict(req.env or {}),
            status=ManagedSessionStatus.IDLE,
            runtime_status=AgentRuntimeStatus.IDLE,
            title=req.title or "Auto Worker",
            workspace_path=req.cwd or str(ws_dir),
            tmux_session="",
            ephemeral=req.ephemeral,
            caller_owned_ephemeral=req.caller_owned_ephemeral,
            created_at=now,
            updated_at=now,
        )
        wm.sessions[sess.id] = sess
        return sess

    monkeypatch.setattr(wm, "ensure_workspace_agent", fake_ensure)
    monkeypatch.setattr(wm, "_dispatch_task_to_session", AsyncMock())
    monkeypatch.setattr(ws_api, "workspace_manager", wm)

    app = FastAPI()
    app.include_router(ws_api.router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="u-auto", name="Auto", email="auto@example.test"
    )
    with TestClient(app) as client:
        # Exact payload sent by untouched TaskCreateDialog (`routing_mode = 'auto'`)
        create_resp = client.post(
            "/api/workspaces/ws-auto/tasks",
            json={
                "title": "Default web UI task",
                "prompt": "Verify untouched model controls route automatically",
                "session_kind": "chat",
                "task_mode": "reviewed",
                "auto_worktree": False,
                "auto_push_remote": False,
            },
        )
        assert create_resp.status_code in {200, 201}, create_resp.text
        created = create_resp.json()
        # Skips Codex at 8% (<15% reserve) and picks MASO Gemini-4-Argon High!
        assert created["agent_type"] == "maso"
        assert created["model"] == "model-argon_reasoning_high"

        start_resp = client.post(
            f"/api/workspaces/tasks/{created['id']}/start",
            json={},
        )
        assert start_resp.status_code in {200, 201}, start_resp.text
        assert len(spawned_requests) == 1
        assert spawned_requests[0].agent_type == AgentType.MASO
        assert spawned_requests[0].env["MASO_MODEL"] == "model-argon_reasoning_high"


@pytest.mark.asyncio
async def test_managed_reviewer_auto_selection_enforces_heterogeneity_reserve_and_unavailability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #2: _select_or_create_reviewer never reuses/spawns same-family reviewer on automatic local Chat review."""
    from claude_hub.services import managed_chat
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(settings_module, "resolve_runtime_home", lambda: tmp_path)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                SubagentModelPreference(provider="codex", model="gpt-5.4", effort="high"),
                SubagentModelPreference(provider="maso", model="model-astra", effort="high"),
            ],
            lightweight_candidates=[],
            quota_reserve_percent=15,
        )
    )
    monkeypatch.setattr(native, "native_provider_binary_available", lambda p: p == AgentType.CODEX)

    root = tmp_path / "state"
    root.mkdir()
    index = root / "index.json"
    monkeypatch.setattr(_wm, "STATE_ROOT", root)
    monkeypatch.setattr(_wm, "INDEX_FILE", index)
    monkeypatch.setattr(_wm._persistence, "INDEX_FILE", index)
    monkeypatch.setattr(_wm._state, "INDEX_FILE", index)
    repo = tmp_path / "repo"
    repo.mkdir()

    tabs = _wm.ttyd_manager
    monkeypatch.setattr(tabs, "processes", {})
    monkeypatch.setattr(tabs, "_tab_order", [])
    monkeypatch.setattr(tabs, "_status_snapshots", {})
    monkeypatch.setattr(tabs, "_status_cache", {})
    monkeypatch.setattr(tabs, "_start_locks", {})
    monkeypatch.setattr(tabs, "_save_state", lambda: None)
    monkeypatch.setattr(tabs, "_save_order", lambda: None)
    monkeypatch.setattr(tabs, "_get_next_port", lambda: 25500 + len(tabs.processes))
    monkeypatch.setattr(managed_chat, "send_message", lambda *_a, **_k: None)
    monkeypatch.setattr(managed_chat, "delivery_state", lambda _s, _cid: "accepted")
    monkeypatch.setattr(managed_chat, "is_turn_running", lambda _s: False)
    monkeypatch.setattr(managed_chat, "runtime_status", lambda _s: AgentRuntimeStatus.IDLE)

    async def fake_maso_both(_env=None):
        return (
            "http://127.0.0.1:19004",
            [
                StreamModelOption(id="model-argon_reasoning_high", label="Argon High"),
                StreamModelOption(id="model-astra_reasoning_high", label="Astra High"),
            ],
            "model-argon_reasoning_high",
        )

    async def fake_quotas():
        return {
            "codex": _quota("codex", scope="weekly", remaining=8, state="near"),
            "maso": ProviderQuota(
                provider="maso",
                available=True,
                state="within",
                enforcing=True,
                limits=[
                    QuotaLimit(
                        scope="model-argon",
                        label="model-argon",
                        state="within",
                        used_percent=20,
                        remaining_percent=80,
                    ),
                    QuotaLimit(
                        scope="model-astra",
                        label="model-astra",
                        state="within",
                        used_percent=10,
                        remaining_percent=90,
                    ),
                ],
            ),
        }

    monkeypatch.setattr(cross_reviewer, "discover_maso_service", fake_maso_both)
    monkeypatch.setattr(maso_discovery, "discover_maso_service", fake_maso_both)
    monkeypatch.setattr(cross_reviewer, "read_cached_quota_map", fake_quotas)

    manager = WorkspaceManager()
    monkeypatch.setattr(manager, "_build_session_bootstrap_prompt", lambda *_a, **_k: "")
    workspace = manager.create_workspace(
        WorkspaceCreate(name="HeteroReviewWS", path=str(repo), target=ExecutionTarget.LOCAL)
    )

    worker = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.ORCHESTRATOR,
            cwd=str(repo),
            env={
                "MASO_BASE_URL": "http://127.0.0.1:19004",
                "MASO_MODEL": "model-argon_reasoning_high",
            },
            reuse_existing=False,
        ),
    )
    same_family_idle = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.REVIEWER,
            cwd=str(repo),
            env={
                "MASO_BASE_URL": "http://127.0.0.1:19004",
                "MASO_MODEL": "model-argon_reasoning_high",
            },
            reuse_existing=False,
        ),
    )
    for sid in (worker.id, same_family_idle.id):
        manager.sessions[sid] = manager.sessions[sid].model_copy(
            update={
                "status": ManagedSessionStatus.IDLE,
                "runtime_status": AgentRuntimeStatus.IDLE,
            }
        )

    task = manager.create_task(
        workspace.id,
        WorkspaceTaskCreate(
            title="Verify heterogeneous managed reviewer",
            prompt="Check automatic reviewer selection",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            auto_worktree=False,
            auto_push_remote=False,
        ),
    )
    manager.tasks[task.id] = task.model_copy(update={"session_id": worker.id})

    # 1. Even with an idle Gemini reviewer on the checkout and an idle Codex reviewer at 8% (<15% reserve),
    # automatic selection skips both and spawns MASO Astra (heterogeneous + >=15% quota)!
    below_reserve_codex_idle = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.CODEX,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.REVIEWER,
            cwd=str(repo),
            reuse_existing=False,
        ),
    )
    manager.sessions[below_reserve_codex_idle.id] = manager.sessions[
        below_reserve_codex_idle.id
    ].model_copy(
        update={
            "status": ManagedSessionStatus.IDLE,
            "runtime_status": AgentRuntimeStatus.IDLE,
        }
    )
    selected = await manager._select_or_create_reviewer(workspace, manager.tasks[task.id])
    assert selected.id != same_family_idle.id
    assert selected.id != below_reserve_codex_idle.id
    assert selected.agent_type == AgentType.MASO
    assert selected.env["MASO_MODEL"] == "model-astra_reasoning_high"
    assert cross_reviewer.is_heterogeneous_reviewer(
        worker.agent_type,
        worker.env,
        selected.agent_type,
        selected.env,
        default_maso_model="model-argon_reasoning_high",
    )
    assert cross_reviewer.is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        AgentType.CURSOR,
        {"CURSOR_MODEL": "gemini-4-neon-xhigh"},
    )
    assert cross_reviewer.is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        AgentType.CURSOR,
        {"CURSOR_MODEL": "gemini-4-carbon-high"},
    )
    assert not cross_reviewer.is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        AgentType.CURSOR,
        {"CURSOR_MODEL": "gemini-4-argon-high"},
    )
    manager.sessions.pop(selected.id, None)
    manager.sessions.pop(below_reserve_codex_idle.id, None)

    # 2. If spawning the primary Astra candidate fails, _select_or_create_reviewer falls back
    # to the next heterogeneous candidate (Codex) — NEVER cloning the worker's Gemini env!
    real_ensure = manager.ensure_workspace_agent
    attempted_agents: list[AgentType] = []

    async def fail_maso_spawn(ws_id: str, req: EnsureWorkspaceAgentRequest) -> ManagedSession:
        attempted_agents.append(req.agent_type)
        if req.agent_type == AgentType.MASO:
            raise RuntimeError("transient MASO tab creation error")
        return await real_ensure(ws_id, req)

    monkeypatch.setattr(manager, "ensure_workspace_agent", fail_maso_spawn)
    fallback_hetero = await manager._select_or_create_reviewer(workspace, manager.tasks[task.id])
    assert attempted_agents == [AgentType.MASO, AgentType.CODEX]
    assert fallback_hetero.agent_type == AgentType.CODEX
    assert cross_reviewer.is_heterogeneous_reviewer(
        worker.agent_type,
        worker.env,
        fallback_hetero.agent_type,
        fallback_hetero.env,
    )
    manager.sessions.pop(fallback_hetero.id, None)
    monkeypatch.setattr(manager, "ensure_workspace_agent", real_ensure)

    # 3. When NO heterogeneous reviewer exists at all, _request_task_review_workspace_report
    # records REVIEW_NEEDS_INPUT unavailability instead of silently accepting same-family review!
    monkeypatch.setattr(native, "native_provider_binary_available", lambda _p: False)

    async def argon_only(_env=None):
        return (
            "http://127.0.0.1:19004",
            [StreamModelOption(id="model-argon_reasoning_high", label="Argon High")],
            "model-argon_reasoning_high",
        )

    monkeypatch.setattr(cross_reviewer, "discover_maso_service", argon_only)
    monkeypatch.setattr(maso_discovery, "discover_maso_service", argon_only)
    monkeypatch.setattr(manager, "_should_use_subagent_task_review", lambda *_a, **_k: False)

    manager.tasks[task.id] = manager.tasks[task.id].model_copy(
        update={
            "status": WorkspaceTaskStatus.WORKING,
            "session_id": worker.id,
            "started_at": datetime.now(),
        }
    )
    manager.sessions[worker.id] = manager.sessions[worker.id].model_copy(
        update={
            "status": ManagedSessionStatus.WORKING,
            "runtime_status": AgentRuntimeStatus.WORKING,
            "task_id": task.id,
            "current_task_id": task.id,
        }
    )
    await manager.create_report(
        worker.id,
        AgentReportCreate(
            task_id=task.id,
            state=AgentReportState.COMPLETED,
            message="Ready for review",
            review_decision=ReviewDecision.REQUEST,
            call_id="worker-complete-unavail-1",
        ),
    )
    updated_task = manager.tasks[task.id]
    assert updated_task.status == WorkspaceTaskStatus.REVIEW
    assert updated_task.human_acceptance_requested_at is None
    unavail_reports = [
        r
        for r in manager.reports.values()
        if r.task_id == task.id and r.state == AgentReportState.REVIEW_NEEDS_INPUT
    ]
    assert len(unavail_reports) == 1
    assert "heterogeneous reviewer unavailable" in unavail_reports[0].message.lower()


@pytest.mark.asyncio
async def test_subagent_writable_dispatch_and_goal_strict_review_inject_dot_guardrails_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #3: Writable `agent run` and Chat Goal strict review inject `always+shared_with_workers` at runtime."""
    dot_home = tmp_path / "dot"
    dot = DotService(DotStore(dot_home))
    dot.store.ensure()
    dot.store.save_card(
        Card(
            id="eng-rule-no-ruff",
            kind="user",
            title="Never run ruff in backend",
            summary="Backend formatting uses black and isort only.",
            body="Never run ruff format or ruff check --fix; always run black + isort.",
            scope="always",
            shared_with_workers=True,
        )
    )
    dot.store.save_card(
        Card(
            id="eng-rule-worktree",
            kind="user",
            title="Always isolate feature worktrees",
            summary="Never edit main directly.",
            body="All code changes must happen inside an isolated worktree.",
            scope="always",
            shared_with_workers=True,
        )
    )
    monkeypatch.setenv("CLAUDE_HUB_DOT_HOME", str(dot_home))
    reset_dot_service(dot)

    try:
        sent_turns: list[dict[str, Any]] = []
        tabs: dict[str, TerminalTab] = {
            "parent-tab": TerminalTab(
                id="parent-tab",
                name="Parent",
                port=0,
                cwd=str(tmp_path),
                created_at=datetime.now(),
                is_active=True,
                solo_mode=True,
                agent_type=AgentType.CLAUDE,
                session_kind=SessionKind.CHAT,
            )
        }

        async def create_tab(**kwargs: Any) -> TerminalTab:
            tid = f"child-{len(tabs)}"
            tab = TerminalTab(
                id=tid,
                name=kwargs["name"],
                port=0,
                cwd=kwargs["cwd"],
                created_at=datetime.now(),
                is_active=True,
                solo_mode=kwargs["solo_mode"],
                agent_type=kwargs["agent_type"],
                session_kind=SessionKind.CHAT,
                env=dict(kwargs.get("env") or {}),
                parent_tab_id=kwargs.get("parent_tab_id"),
                subagent_id=kwargs.get("subagent_id"),
                workspace_id=kwargs.get("workspace_id"),
                workspace_name=kwargs.get("workspace_name"),
            )
            tabs[tid] = tab
            return tab

        async def archive_tab(tab_id: str) -> None:
            if tab_id in tabs:
                tabs[tab_id] = tabs[tab_id].model_copy(update={"archived": True})

        async def run_turn(
            tab_id: str,
            text: str,
            turn_id: str,
            visible: str,
            timeout: float,
            *,
            deadline_controller: Any = None,
        ) -> str:
            sent_turns.append(
                {"tab_id": tab_id, "text": text, "turn_id": turn_id, "visible": visible}
            )
            if "<goal-review>" in text:
                return (
                    '<goal-review>{"verdict":"PASS","summary":"Verified with Dot guardrails.",'
                    '"findings":[]}</goal-review>'
                )
            return "Subagent completed cleanly."

        runtime = SubagentRuntime(
            create_tab=create_tab,
            run_turn=run_turn,
            archive_tab=archive_tab,
            get_tab=tabs.get,
            list_tabs=lambda: list(tabs.values()),
            resolve_env=lambda _preset, env: dict(env),
            resolve_workspace=lambda _parent, _cwd: ("ws-1", "claude_hub"),
        )
        service = SubagentService(tmp_path / "subagents.json", runtime, archive_grace_seconds=0)
        await service.start()
        monkeypatch.setattr(subagents_service, "_service", service)

        app = FastAPI()
        app.include_router(subagents_api.router)
        app.dependency_overrides[get_current_user] = lambda: User(
            open_id="u1", name="Local", email="local@example.test"
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # 1. Ordinary writable `agent run` receives standing Dot guardrails in runtime `text`
            # while keeping UI `visible` prompt clean!
            resp = await client.post(
                "/api/subagents",
                json={
                    "agent_type": "codex",
                    "prompt": "Implement parser helper",
                    "parent_tab_id": "parent-tab",
                },
            )
            assert resp.status_code == 201, resp.text
            created = resp.json()
            wait_resp = await client.get(
                f"/api/subagents/{created['subagent_id']}/turns/{created['turn_id']}",
                params={"wait": 5},
            )
            assert wait_resp.status_code == 200
            assert len(sent_turns) == 1
            dispatched_text = sent_turns[0]["text"]
            assert "User & project preferences (from Dot memory):" in dispatched_text
            assert "[eng-rule-no-ruff] Never run ruff in backend" in dispatched_text
            assert "[eng-rule-worktree] Always isolate feature worktrees" in dispatched_text
            assert sent_turns[0]["visible"] == "Implement parser helper"

            # 2. Pre-injected prompt (e.g., from Workspace subagent_review) is NOT duplicated
            already_injected = (
                "Review task.\n"
                "User & project preferences (from Dot memory):\n"
                "- [eng-rule-no-ruff] Never run ruff in backend\n"
            )
            rec2, turn2 = await service.create(
                SubagentCreate(
                    agent_type=AgentType.CODEX,
                    prompt=already_injected,
                    parent_tab_id="parent-tab",
                )
            )
            await service.wait_turn(rec2.id, turn2.turn_id, wait_seconds=5.0)
            assert sent_turns[1]["text"].count("User & project preferences (from Dot memory):") == 1

            # 3. Chat Goal strict review (`run_subagent_strict_review`) injects guardrails with `writable=False`
            # and does NOT double-inject when `service.create` wraps the prompt!
            ttyd_mod = import_module("claude_hub.services.ttyd_manager")
            from claude_hub.services.agent_stream import native

            monkeypatch.setattr(ttyd_mod.ttyd_manager, "get_tab", lambda tid: tabs.get(tid))
            monkeypatch.setattr(
                native, "native_provider_binary_available", lambda p: p == AgentType.CODEX
            )
            goal = GoalRun(
                id="goal-strict-pref",
                tab_id="parent-tab",
                objective="Refactor backend parser without ruff",
                status=GoalRunStatus.ACTIVE,
                strict_review=True,
                completed_turn_ids=["turn-worker-1"],
                created_at=datetime.now(),
                updated_at=datetime.now(),
            )
            outcome = await strict_review_mod.run_subagent_strict_review(
                goal,
                "Implemented parser and ran black + isort.",
                1,
            )
            assert outcome.verdict == "PASS"
            strict_prompt = sent_turns[2]["text"]
            assert strict_prompt.count("User & project preferences (from Dot memory):") == 1
            assert "[eng-rule-no-ruff] Never run ruff in backend" in strict_prompt
            assert "[eng-rule-worktree] Always isolate feature worktrees" in strict_prompt

        await service.stop()
    finally:
        reset_dot_service(None)


@pytest.mark.asyncio
async def test_verified_subagent_review_reuse_and_p0_p1_only_rework_bar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verified Subagent Review Reuse + P0/P1-only rework bar across subagent & managed review."""
    from claude_hub.models.subagent import Subagent, SubagentTurn, SubagentTurnStatus
    from claude_hub.services import managed_chat
    from claude_hub.services.workspace_manager.prompts.review import BLIND_REVIEW_RULES

    assert "P0/P1-only rework bar" in BLIND_REVIEW_RULES
    assert "P2/P3 nits" in BLIND_REVIEW_RULES

    root = tmp_path / "state"
    root.mkdir()
    index = root / "index.json"
    monkeypatch.setattr(_wm, "STATE_ROOT", root)
    monkeypatch.setattr(_wm, "INDEX_FILE", index)
    monkeypatch.setattr(_wm._persistence, "INDEX_FILE", index)
    monkeypatch.setattr(_wm._state, "INDEX_FILE", index)
    repo = tmp_path / "repo"
    repo.mkdir()

    tabs = _wm.ttyd_manager
    monkeypatch.setattr(tabs, "processes", {})
    monkeypatch.setattr(tabs, "_tab_order", [])
    monkeypatch.setattr(tabs, "_status_snapshots", {})
    monkeypatch.setattr(tabs, "_status_cache", {})
    monkeypatch.setattr(tabs, "_start_locks", {})
    monkeypatch.setattr(tabs, "_save_state", lambda: None)
    monkeypatch.setattr(tabs, "_save_order", lambda: None)
    monkeypatch.setattr(tabs, "_get_next_port", lambda: 25600 + len(tabs.processes))
    monkeypatch.setattr(managed_chat, "send_message", lambda *_a, **_k: None)
    monkeypatch.setattr(managed_chat, "delivery_state", lambda _s, _cid: "accepted")
    monkeypatch.setattr(managed_chat, "is_turn_running", lambda _s: False)
    monkeypatch.setattr(managed_chat, "runtime_status", lambda _s: AgentRuntimeStatus.IDLE)

    now = datetime.now()
    fake_service = Mock()
    fake_service._started = True
    fake_service.runtime = Mock()
    fake_service.runtime.get_tab = lambda _tid: None
    fake_service._subagents = {
        "sa-aabbccddeeff": Subagent(
            id="sa-aabbccddeeff",
            tab_id="tab-sa-hetero",
            parent_tab_id="tab-worker-1",
            agent_type=AgentType.MASO,
            model="model-astra_reasoning_high",
            cwd=str(repo),
            name="Heterogeneous Reviewer",
            created_at=now,
            turns=[
                SubagentTurn(
                    turn_id="turn-1",
                    status=SubagentTurnStatus.COMPLETED,
                    final_text=(
                        "Blind review complete.\n"
                        '<task-review>{"verdict":"review_failed","summary":"Passed with 1 P2 nit.",'
                        '"validation":"pytest passed","risks":"none",'
                        '"findings":[{"severity":"P2","file":"a.py:10","summary":"Style nit","fix":"Optional"}]}'
                        "</task-review>"
                    ),
                    started_at=now,
                    completed_at=now,
                    timeout_seconds=600,
                )
            ],
        ),
        "sa-112233445566": Subagent(
            id="sa-112233445566",
            tab_id="tab-sa-same",
            parent_tab_id="tab-worker-1",
            agent_type=AgentType.MASO,
            model="model-argon_reasoning_high",
            cwd=str(repo),
            name="Same Family Reviewer",
            created_at=now,
            turns=[
                SubagentTurn(
                    turn_id="turn-same",
                    status=SubagentTurnStatus.COMPLETED,
                    final_text='<task-review>{"verdict":"review_passed","summary":"OK","findings":[]}</task-review>',
                    started_at=now,
                    completed_at=now,
                    timeout_seconds=600,
                )
            ],
        ),
        "sa-998877665544": Subagent(
            id="sa-998877665544",
            tab_id="tab-sa-p1",
            parent_tab_id="tab-worker-1",
            agent_type=AgentType.MASO,
            model="model-astra_reasoning_high",
            cwd=str(repo),
            name="Blocking P1 Reviewer",
            created_at=now,
            turns=[
                SubagentTurn(
                    turn_id="turn-p1",
                    status=SubagentTurnStatus.COMPLETED,
                    final_text=(
                        '<task-review>{"verdict":"review_failed","summary":"Has P1 blocker",'
                        '"findings":[{"severity":"P1","file":"b.py:20","summary":"Crash","fix":"Guard None"}]}'
                        "</task-review>"
                    ),
                    started_at=now,
                    completed_at=now,
                    timeout_seconds=600,
                )
            ],
        ),
    }
    monkeypatch.setattr(subagents_service, "get_subagent_service", lambda: fake_service)

    manager = WorkspaceManager()
    monkeypatch.setattr(manager, "_build_session_bootstrap_prompt", lambda *_a, **_k: "")
    workspace = manager.create_workspace(
        WorkspaceCreate(name="VerifiedSubagentWS", path=str(repo), target=ExecutionTarget.LOCAL)
    )
    worker = ManagedSession(
        id="sess-worker-1",
        workspace_id=workspace.id,
        tab_id="tab-worker-1",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.MASO,
        session_kind=SessionKind.CHAT,
        env={"MASO_MODEL": "model-argon_reasoning_high"},
        status=ManagedSessionStatus.WORKING,
        runtime_status=AgentRuntimeStatus.WORKING,
        title="Worker",
        workspace_path=str(repo),
        tmux_session="",
        created_at=now,
        updated_at=now,
    )
    manager.sessions[worker.id] = worker

    outer_reviews_started: list[str] = []
    monkeypatch.setattr(
        manager,
        "_start_subagent_task_review",
        lambda _ws, t, _rep: outer_reviews_started.append(t.id),
    )

    # Case 1: Verified heterogeneous subagent review (with only a P2 nit) -> reuses directly
    # and transitions task to review_passed / awaiting human acceptance without outer review!
    task1 = manager.create_task(
        workspace.id,
        WorkspaceTaskCreate(
            title="Task with verified heterogeneous subagent review",
            prompt="Implement feature",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            auto_worktree=False,
            auto_push_remote=False,
            auto_accept_on_pass=False,
        ),
    )
    manager.tasks[task1.id] = task1.model_copy(
        update={
            "status": WorkspaceTaskStatus.WORKING,
            "session_id": worker.id,
            "started_at": now,
        }
    )
    manager.sessions[worker.id] = worker.model_copy(
        update={"task_id": task1.id, "current_task_id": task1.id}
    )
    await manager.create_report(
        worker.id,
        AgentReportCreate(
            task_id=task1.id,
            state=AgentReportState.COMPLETED,
            message="Completed implementation and passed blind review.",
            review_decision=ReviewDecision.REQUEST,
            verified_review_subagent_id="sa-aabbccddeeff",
            call_id="worker-complete-reuse-1",
        ),
    )
    t1_after = manager.tasks[task1.id]
    assert outer_reviews_started == []
    assert t1_after.status == WorkspaceTaskStatus.REVIEW
    assert t1_after.review_session_id == "subagent-reviewer:sa-aabbccddeeff"
    assert t1_after.review_completed_at is not None
    assert t1_after.human_acceptance_requested_at is not None
    assert t1_after.reviewed_cycle == t1_after.review_cycle
    t1_passed = [
        r
        for r in manager.reports.values()
        if r.task_id == task1.id and r.state == AgentReportState.REVIEW_PASSED
    ]
    assert len(t1_passed) == 1
    assert t1_passed[0].verified_review_subagent_id == "sa-aabbccddeeff"
    assert "Reused verified heterogeneous subagent review" in t1_passed[0].message

    # Case 2: Same-family subagent review (`sa-112233445566`) or P1-blocking (`sa-998877665544`)
    # is NOT reused -> falls back to outer blind review as normal!
    for idx, bad_sa_id in enumerate(("sa-112233445566", "sa-998877665544"), start=2):
        task_bad = manager.create_task(
            workspace.id,
            WorkspaceTaskCreate(
                title=f"Task {idx}",
                prompt="Implement feature",
                agent_type=AgentType.MASO,
                session_kind=SessionKind.CHAT,
                task_mode=WorkspaceTaskMode.REVIEWED,
                auto_worktree=False,
                auto_push_remote=False,
            ),
        )
        manager.tasks[task_bad.id] = task_bad.model_copy(
            update={
                "status": WorkspaceTaskStatus.WORKING,
                "session_id": worker.id,
                "started_at": now,
            }
        )
        manager.sessions[worker.id] = worker.model_copy(
            update={
                "status": ManagedSessionStatus.WORKING,
                "runtime_status": AgentRuntimeStatus.WORKING,
                "task_id": task_bad.id,
                "current_task_id": task_bad.id,
            }
        )
        await manager.create_report(
            worker.id,
            AgentReportCreate(
                task_id=task_bad.id,
                state=AgentReportState.COMPLETED,
                message=f"Done with review {bad_sa_id}",
                review_decision=ReviewDecision.REQUEST,
                review_reason=f"Reviewed by {bad_sa_id}",
                call_id=f"worker-complete-bad-{idx}",
            ),
        )
        assert task_bad.id in outer_reviews_started

    # Case 3: Managed reviewer session submitting `review_failed` with ONLY P2/P3 nits
    # is downgraded to `review_passed` (no rework round triggered)!
    reviewer_sess = ManagedSession(
        id="sess-reviewer-p2",
        workspace_id=workspace.id,
        tab_id="tab-reviewer-p2",
        role=WorkspaceSessionRole.REVIEWER,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.WORKING,
        runtime_status=AgentRuntimeStatus.WORKING,
        title="Reviewer",
        workspace_path=str(repo),
        tmux_session="",
        created_at=now,
        updated_at=now,
    )
    task_p2 = manager.create_task(
        workspace.id,
        WorkspaceTaskCreate(
            title="Task with P2-only managed review",
            prompt="Implement feature",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            auto_worktree=False,
            auto_push_remote=False,
            auto_accept_on_pass=False,
        ),
    )
    manager.tasks[task_p2.id] = task_p2.model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "session_id": worker.id,
            "review_session_id": reviewer_sess.id,
            "review_attempts": 1,
            "review_requested_at": now,
            "started_at": now,
        }
    )
    manager.sessions[reviewer_sess.id] = reviewer_sess.model_copy(
        update={"task_id": task_p2.id, "current_task_id": task_p2.id}
    )
    verdict_rep = await manager.create_report(
        reviewer_sess.id,
        AgentReportCreate(
            task_id=task_p2.id,
            state=AgentReportState.REVIEW_FAILED,
            message="P2 src/foo.py:12: minor naming nit. Fix: rename variable.",
            call_id="reviewer-p2-only-1",
        ),
    )
    assert verdict_rep.state == AgentReportState.REVIEW_PASSED
    assert manager.tasks[task_p2.id].status == WorkspaceTaskStatus.REVIEW
    assert manager.tasks[task_p2.id].human_acceptance_requested_at is not None

    # Case 4: Structured blocking_findings MUST veto downgrade even if summary mentions P2,
    # and plaintext 'P0/P1: None\nVERDICT: PASS' is accepted by _parse_verified_subagent_review_pass!
    from claude_hub.models import (
        AcceptanceCheck,
        AcceptanceCheckStatus,
        AgentReport,
        EvaluationDecision,
        EvaluationReport,
        ReviewProfile,
        ReviewProfileResult,
        ReviewProfileResultStatus,
    )

    assert (
        manager._reviewer_report_is_non_blocking_only(
            AgentReportCreate(
                task_id=task_p2.id,
                state=AgentReportState.REVIEW_FAILED,
                message="P2 naming nit; see structured findings for blocking issue.",
                profile_results=[
                    ReviewProfileResult(
                        profile=ReviewProfile.GENERAL,
                        status=ReviewProfileResultStatus.FAILED,
                        blocking_findings=["P1 data loss: deletes persisted task state"],
                    )
                ],
                call_id="structured-blocker-veto-1",
            )
        )
        is False
    )
    passed_plain, _, _, _ = manager._parse_verified_subagent_review_pass(
        "## P0/P1 blocking defects\nNone\n\nP0/P1: None\nVERDICT: PASS"
    )
    assert passed_plain is True
    passed_summary_p1, _, _, _ = manager._parse_verified_subagent_review_pass(
        '<task-review>{"verdict":"review_failed","summary":"P1 src/state.py:22: update deletes persisted state","findings":[]}</task-review>'
    )
    assert passed_summary_p1 is False
    assert (
        manager._reviewer_report_is_non_blocking_only(
            AgentReportCreate(
                task_id=task_p2.id,
                state=AgentReportState.REVIEW_FAILED,
                message="P2 naming nit",
                validation="P1 regression in validation",
                call_id="validation-p1-veto-1",
            )
        )
        is False
    )
    assert (
        manager._reviewer_report_is_non_blocking_only(
            AgentReportCreate(
                task_id=task_p2.id,
                state=AgentReportState.REVIEW_FAILED,
                message="Mixed profile results",
                profile_results=[
                    ReviewProfileResult(
                        profile=ReviewProfile.GENERAL,
                        status=ReviewProfileResultStatus.FAILED,
                        evidence="Demonstrated task-state-loss regression",
                    ),
                    ReviewProfileResult(
                        profile=ReviewProfile.UI,
                        status=ReviewProfileResultStatus.PASSED,
                        non_blocking_findings=["P2 spacing note"],
                    ),
                ],
                call_id="mixed-profile-veto-1",
            )
        )
        is False
    )
    assert (
        manager._reviewer_report_is_non_blocking_only(
            AgentReportCreate(
                task_id=task_p2.id,
                state=AgentReportState.REVIEW_FAILED,
                message="Required browser acceptance was not run. P2: minor spacing nit.",
                acceptance_check=[
                    AcceptanceCheck(
                        criterion="Mandatory browser acceptance",
                        status=AcceptanceCheckStatus.NOT_CHECKED,
                        evidence="Not run.",
                    )
                ],
                call_id="unchecked-acceptance-veto-1",
            )
        )
        is False
    )
    assert (
        manager._reviewer_report_is_non_blocking_only(
            AgentReportCreate(
                task_id=task_p2.id,
                state=AgentReportState.REVIEW_FAILED,
                message="Required UI profile was not run. P2: minor spacing nit.",
                profile_results=[
                    ReviewProfileResult(
                        profile=ReviewProfile.UI,
                        status=ReviewProfileResultStatus.NOT_CHECKED,
                        evidence="Not run.",
                        non_blocking_findings=["P2 minor spacing nit"],
                    )
                ],
                call_id="unchecked-profile-veto-1",
            )
        )
        is False
    )
    assert (
        manager._reviewer_report_is_non_blocking_only(
            AgentReportCreate(
                task_id=task_p2.id,
                state=AgentReportState.REVIEW_FAILED,
                message="Required UI profile in evaluation_report was not run. P2: minor spacing nit.",
                evaluation_report=EvaluationReport(
                    id="eval-unchecked-1",
                    decision=EvaluationDecision.REVISE,
                    profile_results=[
                        ReviewProfileResult(
                            profile=ReviewProfile.UI,
                            status=ReviewProfileResultStatus.NOT_CHECKED,
                            evidence="Not run.",
                            non_blocking_findings=["P2 minor spacing nit"],
                        )
                    ],
                ),
                call_id="unchecked-eval-profile-veto-1",
            )
        )
        is False
    )

    # Case 5: Subagent on a different cwd or primary checkout (when task is in a feature worktree)
    # or only incidentally mentioned in message is NOT reused!
    feat_wt = tmp_path / "feature_wt"
    feat_wt.mkdir()
    fake_service._subagents["sa-eeeebbbbcccc"] = Subagent(
        id="sa-eeeebbbbcccc",
        tab_id="tab-sa-primary",
        parent_tab_id="tab-worker-1",
        agent_type=AgentType.MASO,
        model="model-astra_reasoning_high",
        cwd=str(repo),
        name="Primary Checkout Reviewer",
        created_at=now,
        turns=[
            SubagentTurn(
                turn_id="turn-primary",
                status=SubagentTurnStatus.COMPLETED,
                final_text='<task-review>{"verdict":"review_passed","summary":"OK","findings":[]}</task-review>',
                started_at=now,
                completed_at=now,
                timeout_seconds=600,
            )
        ],
    )
    task_feat = manager.create_task(
        workspace.id,
        WorkspaceTaskCreate(
            title="Feature worktree task",
            prompt="Implement feature",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            auto_worktree=False,
            auto_push_remote=False,
        ),
    )
    manager.tasks[task_feat.id] = task_feat.model_copy(
        update={
            "status": WorkspaceTaskStatus.WORKING,
            "session_id": worker.id,
            "worktree_path": str(feat_wt),
            "started_at": now,
        }
    )
    assert (
        await manager._try_reuse_verified_subagent_review(
            workspace,
            manager.tasks[task_feat.id],
            AgentReport(
                id="rep-feat-mismatch",
                workspace_id=workspace.id,
                session_id=worker.id,
                task_id=task_feat.id,
                state=AgentReportState.COMPLETED,
                message="Done",
                verified_review_subagent_id="sa-eeeebbbbcccc",
                created_at=now,
            ),
        )
        is False
    )
    other_cwd = tmp_path / "other_repo"
    other_cwd.mkdir()
    fake_service._subagents["sa-ddddccccbbaa"] = Subagent(
        id="sa-ddddccccbbaa",
        tab_id="tab-sa-other-cwd",
        parent_tab_id="tab-worker-1",
        agent_type=AgentType.MASO,
        model="model-astra_reasoning_high",
        cwd=str(other_cwd),
        name="Other Repo Reviewer",
        created_at=now,
        turns=[
            SubagentTurn(
                turn_id="turn-other-cwd",
                status=SubagentTurnStatus.COMPLETED,
                final_text='<task-review>{"verdict":"review_passed","summary":"OK","findings":[]}</task-review>',
                started_at=now,
                completed_at=now,
                timeout_seconds=600,
            )
        ],
    )
    assert (
        manager._extract_verified_review_subagent_ids(
            AgentReport(
                id="rep-incidental",
                workspace_id=workspace.id,
                session_id=worker.id,
                task_id=task1.id,
                state=AgentReportState.COMPLETED,
                message="Incidentally mentions sa-aabbccddeeff in prose message only",
                created_at=now,
            )
        )
        == []
    )
    task_wrong_cwd = manager.create_task(
        workspace.id,
        WorkspaceTaskCreate(
            title="Task with wrong-cwd subagent",
            prompt="Implement feature",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            auto_worktree=False,
            auto_push_remote=False,
        ),
    )
    manager.tasks[task_wrong_cwd.id] = task_wrong_cwd.model_copy(
        update={
            "status": WorkspaceTaskStatus.WORKING,
            "session_id": worker.id,
            "started_at": now,
        }
    )
    manager.sessions[worker.id] = worker.model_copy(
        update={
            "status": ManagedSessionStatus.WORKING,
            "runtime_status": AgentRuntimeStatus.WORKING,
            "task_id": task_wrong_cwd.id,
            "current_task_id": task_wrong_cwd.id,
        }
    )
    await manager.create_report(
        worker.id,
        AgentReportCreate(
            task_id=task_wrong_cwd.id,
            state=AgentReportState.COMPLETED,
            message="Done",
            review_decision=ReviewDecision.REQUEST,
            verified_review_subagent_id="sa-ddddccccbbaa",
            call_id="worker-complete-wrong-cwd-1",
        ),
    )
    assert task_wrong_cwd.id in outer_reviews_started
