"""Tests for heterogeneous cross-reviewer routing and temporary reviewer lifecycle."""

from __future__ import annotations

from datetime import datetime
from importlib import import_module
from pathlib import Path
from typing import Dict, Optional

import pytest
from pytest import MonkeyPatch

from claude_hub.models import (
    AgentReportCreate,
    AgentReportState,
    AgentRuntimeStatus,
    AgentType,
    EnsureWorkspaceAgentRequest,
    ExecutionTarget,
    ManagedSessionStatus,
    ReviewDecision,
    SessionKind,
    StartTaskRequest,
    StreamModelOption,
    StreamReasoningEffortOption,
    TerminalTab,
    WorkspaceCreate,
    WorkspaceSessionRole,
    WorkspaceTaskCreate,
    WorkspaceTaskMode,
    WorkspaceTaskRecipe,
    WorkspaceTaskStatus,
)
from claude_hub.services import cross_reviewer, managed_chat
from claude_hub.services.agent_stream.maso_http import MasoServiceUnavailable
from claude_hub.services.cross_reviewer import (
    are_candidates_distinct_families,
    canonical_model_family,
    is_heterogeneous_reviewer,
    maso_model_family,
    resolve_agent_model_family,
    resolve_cross_reviewer_target,
    resolve_cross_reviewer_targets,
    select_cross_reviewer_candidates,
)
from claude_hub.services.workspace_manager import WorkspaceManager

_wm = import_module("claude_hub.services.workspace_manager")


DEFAULT_ARGON_REVIEW_MODEL = "gemini-example_reasoning_high"
DEFAULT_ASTRA_REVIEW_MODEL = "astra-example_reasoning_high"


def _maso_catalog(
    *,
    include_argon: bool = True,
    include_astra: bool = True,
    include_deepseek: bool = False,
) -> list[StreamModelOption]:
    models: list[StreamModelOption] = []
    if include_argon:
        models.append(
            StreamModelOption(
                id="gemini-example",
                label="gemini-example",
                provider_model_id="gemini-example",
                supported_reasoning_efforts=[
                    StreamReasoningEffortOption(
                        id="high",
                        label="High",
                        provider_model_id="gemini-example_reasoning_high",
                    )
                ],
            )
        )
    if include_astra:
        models.append(
            StreamModelOption(
                id="astra-example",
                label="astra-example",
                provider_model_id="astra-example",
                supported_reasoning_efforts=[
                    StreamReasoningEffortOption(
                        id="high",
                        label="High",
                        provider_model_id="astra-example_reasoning_high",
                    )
                ],
            )
        )
    if include_deepseek:
        models.append(
            StreamModelOption(
                id="deepseek-example",
                label="deepseek-example",
                provider_model_id="deepseek-example",
                supported_reasoning_efforts=[
                    StreamReasoningEffortOption(
                        id="high",
                        label="High",
                        provider_model_id="deepseek-example-reasoning-high",
                    )
                ],
            )
        )
    return models


def test_heterogeneity_matrix() -> None:
    assert maso_model_family({"MASO_MODEL": "gemini-example_reasoning_high"}) == "argon"
    assert maso_model_family({"MASO_MODEL": "astra-example_reasoning_high"}) == "astra"
    assert maso_model_family({"MASO_MODEL": "deepseek-example-reasoning"}) == "deepseek"
    assert maso_model_family({"MASO_MODEL": "seed-example-reasoning-high"}) == "seed"
    assert maso_model_family({}) == ""

    # Different agent_type -> True
    assert is_heterogeneous_reviewer(
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "claude-opus-4-6"},
        AgentType.MASO,
        {"MASO_MODEL": DEFAULT_ARGON_REVIEW_MODEL},
    )
    assert is_heterogeneous_reviewer(
        AgentType.CODEX,
        {},
        AgentType.CLAUDE,
        {},
    )

    # Both MASO with different model families -> True
    assert is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-example_reasoning_high"},
        AgentType.MASO,
        {"MASO_MODEL": "astra-example_reasoning_high"},
    )
    assert is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "astra-example"},
        AgentType.MASO,
        {"MASO_MODEL": "gemini-example_reasoning_medium"},
    )

    # Same normalized model code (including across providers / effort suffixes) -> False
    assert not is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-example"},
        AgentType.MASO,
        {"MASO_MODEL": "gemini-example_reasoning_high"},
    )
    assert not is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "astra-example"},
        AgentType.MASO,
        {"MASO_MODEL": "astra-example_reasoning_xhigh"},
    )
    assert not is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        AgentType.CURSOR,
        {"CURSOR_MODEL": "gemini-4-argon-high"},
    )
    assert not is_heterogeneous_reviewer(
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "claude-opus-4-6"},
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "claude-opus-4-6-high"},
    )
    assert not is_heterogeneous_reviewer(
        AgentType.CODEX,
        {},
        AgentType.CODEX,
        {},
    )

    # Distinct normalized model codes (e.g. argon vs neon vs carbon, sonnet vs opus) -> True
    assert canonical_model_family("gemini-4-argon_reasoning_high") == "gemini-4-argon"
    assert canonical_model_family("cursor/gemini-4-argon-high") == "gemini-4-argon"
    assert canonical_model_family("gemini-4-neon-xhigh") == "gemini-4-neon"
    assert canonical_model_family("gemini-4-carbon-high") == "gemini-4-carbon"
    assert canonical_model_family("gemini-4-carbon_reasoning_high") == "gemini-4-carbon"
    assert canonical_model_family("auto") == ""
    assert canonical_model_family("default") == ""
    assert resolve_agent_model_family(AgentType.CLAUDE, {}) == "claude"
    assert resolve_agent_model_family(AgentType.CODEX, {}) == "gpt"
    assert is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        AgentType.CURSOR,
        {"CURSOR_MODEL": "gemini-4-neon-xhigh"},
    )
    assert is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        AgentType.CURSOR,
        {"CURSOR_MODEL": "gemini-4-carbon-high"},
    )
    assert is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-carbon_reasoning_high"},
    )
    assert is_heterogeneous_reviewer(
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "sonnet"},
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "opus"},
    )
    assert are_candidates_distinct_families(
        cross_reviewer.CrossReviewCandidate("maso", model="gemini-4-argon_reasoning_high"),
        cross_reviewer.CrossReviewCandidate("cursor", model="gemini-4-neon-xhigh"),
    )
    assert not are_candidates_distinct_families(
        cross_reviewer.CrossReviewCandidate("maso", model="gemini-4-argon_reasoning_high"),
        cross_reviewer.CrossReviewCandidate("cursor", model="gemini-4-argon-high"),
    )


@pytest.mark.asyncio
async def test_resolve_cross_reviewer_target_pairing_and_fallbacks(
    monkeypatch: MonkeyPatch,
) -> None:
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(native, "native_provider_binary_available", lambda provider: False)
    # By default in pytest without custom probe or env flag, live network probing is disabled.
    monkeypatch.delenv("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS", raising=False)
    assert await resolve_cross_reviewer_target(AgentType.CLAUDE, {}) is None

    async def fake_probe(env: dict[str, str]):
        return ("http://127.0.0.1:11004", _maso_catalog(), "gemini-example")

    # 1. MASO Argon worker -> paired with MASO Astra
    target_for_argon = await resolve_cross_reviewer_target(
        AgentType.MASO,
        {
            "MASO_BASE_URL": "http://127.0.0.1:11004",
            "MASO_MODEL": "gemini-example_reasoning_high",
        },
        maso_probe=fake_probe,
    )
    assert target_for_argon is not None
    assert target_for_argon.agent_type == AgentType.MASO
    assert target_for_argon.session_kind == SessionKind.CHAT
    assert target_for_argon.env == {
        "MASO_BASE_URL": "http://127.0.0.1:11004",
        "MASO_MODEL": DEFAULT_ASTRA_REVIEW_MODEL,
    }

    # 2. MASO Astra worker -> paired with MASO Argon
    target_for_astra = await resolve_cross_reviewer_target(
        AgentType.MASO,
        {
            "MASO_BASE_URL": "http://127.0.0.1:11004",
            "MASO_MODEL": "astra-example_reasoning_high",
        },
        maso_probe=fake_probe,
    )
    assert target_for_astra is not None
    assert target_for_astra.env["MASO_MODEL"] == DEFAULT_ARGON_REVIEW_MODEL

    # 3. Claude / Codex / pinned Cursor / Traex workers -> paired with MASO Argon without leaking worker secrets
    for provider, extra_env in (
        (AgentType.CLAUDE, {}),
        (AgentType.CODEX, {}),
        (AgentType.CURSOR, {"CURSOR_MODEL": "claude-4.6-sonnet"}),
        (AgentType.TRAEX, {}),
    ):
        target = await resolve_cross_reviewer_target(
            provider,
            {
                "ANTHROPIC_API_KEY": "secret-do-not-leak",
                "OPENAI_API_KEY": "secret-2",
                **extra_env,
            },
            maso_probe=fake_probe,
        )
        assert target is not None
        assert target.agent_type == AgentType.MASO
        assert target.env == {
            "MASO_BASE_URL": "http://127.0.0.1:11004",
            "MASO_MODEL": DEFAULT_ARGON_REVIEW_MODEL,
        }
        assert "ANTHROPIC_API_KEY" not in target.env
        assert "OPENAI_API_KEY" not in target.env
        assert "CURSOR_MODEL" not in target.env

    # Unpinned Cursor worker fails closed instead of assuming heterogeneity
    assert await resolve_cross_reviewer_target(AgentType.CURSOR, {}, maso_probe=fake_probe) is None

    # 4. Fallback when Argon is absent from catalog -> picks Astra for Claude worker
    async def astra_only_probe(_env: dict[str, str]):
        return (
            "http://127.0.0.1:11004",
            _maso_catalog(include_argon=False, include_astra=True),
            "astra-example",
        )

    fallback_target = await resolve_cross_reviewer_target(
        AgentType.CLAUDE,
        {},
        maso_probe=astra_only_probe,
    )
    assert fallback_target is not None
    assert fallback_target.env["MASO_MODEL"] == DEFAULT_ASTRA_REVIEW_MODEL

    # 5. Fallback when Astra is absent for Argon worker -> picks DeepSeek reasoning
    async def argon_and_deepseek_probe(_env: dict[str, str]):
        return (
            "http://127.0.0.1:11004",
            _maso_catalog(include_argon=True, include_astra=False, include_deepseek=True),
            "gemini-example",
        )

    alt_target = await resolve_cross_reviewer_target(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-example_reasoning_high"},
        maso_probe=argon_and_deepseek_probe,
    )
    assert alt_target is not None
    assert alt_target.env["MASO_MODEL"] == "deepseek-example-reasoning-high"

    # 6. Offline / unavailable MASO -> returns None gracefully when no non-MASO preference is saved
    async def failing_probe(_env: dict[str, str]):
        raise MasoServiceUnavailable("no local maso")

    assert (
        await resolve_cross_reviewer_target(AgentType.CLAUDE, {}, maso_probe=failing_probe) is None
    )

    # 7. Shared non-MASO preference (e.g., Claude/opus for a Codex worker) is honored by
    # resolve_cross_reviewer_target even when MASO probe succeeds or fails (F4).
    from claude_hub.models.goal_run import SubagentModelPreference
    from claude_hub.services import cross_review_settings

    monkeypatch.setattr(
        cross_review_settings,
        "resolve_runtime_home",
        lambda: Path("/tmp/nonexistent-test-home"),
    )
    saved_settings = cross_review_settings.SubagentPrioritySettings(
        preferred_candidates=[
            SubagentModelPreference(provider="claude", model="opus"),
        ]
    )
    monkeypatch.setattr(cross_review_settings, "read_subagent_settings", lambda: saved_settings)
    monkeypatch.setattr(native, "native_provider_binary_available", lambda provider: True)

    pref_target_with_maso = await resolve_cross_reviewer_target(
        AgentType.CODEX,
        {},
        maso_probe=fake_probe,
    )
    assert pref_target_with_maso is not None
    assert pref_target_with_maso.agent_type == AgentType.CLAUDE
    assert pref_target_with_maso.env == {"ANTHROPIC_MODEL": "opus"}

    pref_target_without_maso = await resolve_cross_reviewer_target(
        AgentType.CODEX,
        {},
        maso_probe=failing_probe,
    )
    assert pref_target_without_maso is not None
    assert pref_target_without_maso.agent_type == AgentType.CLAUDE
    assert pref_target_without_maso.env == {"ANTHROPIC_MODEL": "opus"}

    # 8. When Worker is maso/gemini-4-argon_reasoning_high, preferred_candidates skips
    # same-code gemini-4-argon (maso and cursor) and promotes gemini-4-neon (xhigh)
    # and gemini-4-carbon (high) ahead of built-in gpt-6-astra.
    argon_worker_prefs = cross_review_settings.SubagentPrioritySettings(
        preferred_candidates=[
            SubagentModelPreference(provider="maso", model="gemini-4-argon", effort="high"),
            SubagentModelPreference(provider="cursor", model="gemini-4-argon", effort="high"),
            SubagentModelPreference(provider="cursor", model="gemini-4-neon", effort="xhigh"),
            SubagentModelPreference(provider="cursor", model="gemini-4-carbon", effort="high"),
        ]
    )
    monkeypatch.setattr(cross_review_settings, "read_subagent_settings", lambda: argon_worker_prefs)

    async def argon_astra_probe(_env: dict[str, str]):
        return (
            "http://127.0.0.1:11004",
            [
                StreamModelOption(
                    id="gemini-4-argon",
                    label="gemini-4-argon",
                    provider_model_id="gemini-4-argon",
                    supported_reasoning_efforts=[
                        StreamReasoningEffortOption(
                            id="high",
                            label="High",
                            provider_model_id="gemini-4-argon_reasoning_high",
                        )
                    ],
                ),
                StreamModelOption(
                    id="gpt-6-astra",
                    label="gpt-6-astra",
                    provider_model_id="gpt-6-astra",
                    supported_reasoning_efforts=[
                        StreamReasoningEffortOption(
                            id="high",
                            label="High",
                            provider_model_id="gpt-6-astra_reasoning_high",
                        )
                    ],
                ),
            ],
            "gemini-4-argon_reasoning_high",
        )

    async def cursor_catalog(_provider: str) -> list[StreamModelOption]:
        return [
            StreamModelOption(
                id="gemini-4-argon",
                label="gemini-4-argon",
                provider_model_id="gemini-4-argon",
                supported_reasoning_efforts=[
                    StreamReasoningEffortOption(
                        id="high",
                        label="High",
                        provider_model_id="gemini-4-argon-high",
                    )
                ],
            ),
            StreamModelOption(
                id="gemini-4-neon",
                label="gemini-4-neon",
                provider_model_id="gemini-4-neon",
                supported_reasoning_efforts=[
                    StreamReasoningEffortOption(
                        id="xhigh",
                        label="Extra High",
                        provider_model_id="gemini-4-neon-xhigh",
                    )
                ],
            ),
            StreamModelOption(
                id="gemini-4-carbon",
                label="gemini-4-carbon",
                provider_model_id="gemini-4-carbon",
                supported_reasoning_efforts=[
                    StreamReasoningEffortOption(
                        id="high",
                        label="High",
                        provider_model_id="gemini-4-carbon-high",
                    )
                ],
            ),
        ]

    monkeypatch.setattr(native, "available_models_for", cursor_catalog)

    ordered_candidates = select_cross_reviewer_candidates(
        AgentType.MASO,
        {
            "MASO_BASE_URL": "http://127.0.0.1:11004",
            "MASO_MODEL": "gemini-4-argon_reasoning_high",
        },
        maso_base_url="http://127.0.0.1:11004",
        maso_models=(await argon_astra_probe({}))[1],
        default_maso_model="gemini-4-argon_reasoning_high",
        allow_same_model_fallback=False,
        preferred_candidates=argon_worker_prefs.preferred_candidates,
        cursor_models=await cursor_catalog("cursor"),
    )
    assert [(c.provider, c.model) for c in ordered_candidates[:3]] == [
        ("cursor", "gemini-4-neon-xhigh"),
        ("cursor", "gemini-4-carbon-high"),
        ("maso", "gpt-6-astra_reasoning_high"),
    ]

    # Non-empty cursor_models that does NOT advertise the requested effort must NOT be
    # overridden by offline variant synthesis: unadvertised effort is skipped.
    unadvertised_effort_candidates = select_cross_reviewer_candidates(
        AgentType.MASO,
        {
            "MASO_BASE_URL": "http://127.0.0.1:11004",
            "MASO_MODEL": "gemini-4-argon_reasoning_high",
        },
        maso_base_url="http://127.0.0.1:11004",
        maso_models=(await argon_astra_probe({}))[1],
        default_maso_model="gemini-4-argon_reasoning_high",
        allow_same_model_fallback=False,
        preferred_candidates=[
            SubagentModelPreference(provider="cursor", model="gemini-4-neon", effort="ultra"),
            SubagentModelPreference(provider="cursor", model="gemini-4-carbon", effort="high"),
        ],
        cursor_models=await cursor_catalog("cursor"),
    )
    assert [(c.provider, c.model) for c in unadvertised_effort_candidates[:2]] == [
        ("cursor", "gemini-4-carbon-high"),
        ("maso", "gpt-6-astra_reasoning_high"),
    ]

    ordered_targets = await resolve_cross_reviewer_targets(
        AgentType.MASO,
        {
            "MASO_BASE_URL": "http://127.0.0.1:11004",
            "MASO_MODEL": "gemini-4-argon_reasoning_high",
        },
        maso_probe=argon_astra_probe,
    )
    assert [
        (t.agent_type, t.env.get("CURSOR_MODEL") or t.env.get("MASO_MODEL"))
        for t in ordered_targets[:3]
    ] == [
        (AgentType.CURSOR, "gemini-4-neon-xhigh"),
        (AgentType.CURSOR, "gemini-4-carbon-high"),
        (AgentType.MASO, "gpt-6-astra_reasoning_high"),
    ]


@pytest.mark.asyncio
async def test_workspace_manager_prefers_heterogeneous_reviewer_and_cleans_up_ephemeral_on_pass(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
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
    monkeypatch.setattr(tabs, "_get_next_port", lambda: 24000 + len(tabs.processes))

    deleted_tabs: list[str] = []
    orig_delete_tab = tabs.delete_tab

    async def tracking_delete_tab(tab_id: str) -> bool:
        deleted_tabs.append(tab_id)
        return bool(await orig_delete_tab(tab_id))

    monkeypatch.setattr(tabs, "delete_tab", tracking_delete_tab)

    async def fake_discover_maso(_env: dict[str, str]):
        return ("http://127.0.0.1:11004", _maso_catalog(), "gemini-example")

    from claude_hub.services import maso_discovery

    monkeypatch.setattr(maso_discovery, "discover_maso_service", fake_discover_maso)
    monkeypatch.setattr(cross_reviewer, "discover_maso_service", fake_discover_maso)

    sent_calls: list[tuple[str, str]] = []

    async def fake_send(session, text, attachments, call_id):
        sent_calls.append((session.id, call_id))

    monkeypatch.setattr(managed_chat, "send_message", fake_send)
    monkeypatch.setattr(managed_chat, "delivery_state", lambda _s, _cid: "accepted")
    monkeypatch.setattr(managed_chat, "is_turn_running", lambda _s: False)
    monkeypatch.setattr(managed_chat, "runtime_status", lambda _s: AgentRuntimeStatus.IDLE)

    manager = WorkspaceManager()
    monkeypatch.setattr(manager, "_build_session_bootstrap_prompt", lambda *_a, **_k: "")

    workspace = manager.create_workspace(
        WorkspaceCreate(name="Cross Review Repo", path=str(repo), target=ExecutionTarget.LOCAL)
    )

    # Create a MASO Argon worker session
    worker = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.ORCHESTRATOR,
            cwd=str(repo),
            env={
                "MASO_BASE_URL": "http://127.0.0.1:11004",
                "MASO_MODEL": "gemini-example_reasoning_high",
            },
            reuse_existing=False,
        ),
    )

    # Create two idle reviewers: one same-model (Argon) created earlier, and one heterogeneous (Astra)
    same_model_reviewer = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.REVIEWER,
            cwd=str(repo),
            env={
                "MASO_BASE_URL": "http://127.0.0.1:11004",
                "MASO_MODEL": "gemini-example_reasoning_high",
            },
            reuse_existing=False,
        ),
    )
    hetero_reviewer = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.REVIEWER,
            cwd=str(repo),
            env={
                "MASO_BASE_URL": "http://127.0.0.1:11004",
                "MASO_MODEL": "astra-example_reasoning_high",
            },
            reuse_existing=False,
        ),
    )

    for s_id in (worker.id, same_model_reviewer.id, hetero_reviewer.id):
        manager.sessions[s_id] = manager.sessions[s_id].model_copy(
            update={
                "status": ManagedSessionStatus.IDLE,
                "runtime_status": AgentRuntimeStatus.IDLE,
            }
        )

    task1 = manager.create_task(
        workspace.id,
        WorkspaceTaskCreate(
            title="Task preferring idle heterogeneous reviewer",
            prompt="Implement feature A",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            recipe=WorkspaceTaskRecipe.SPEC_IMPLEMENT_REVIEW,
            auto_worktree=False,
            auto_push_remote=False,
            auto_accept_on_pass=False,
        ),
    )
    manager.tasks[task1.id] = task1.model_copy(update={"session_id": worker.id})
    selected = await manager._select_or_create_reviewer(
        workspace,
        manager.tasks[task1.id],
    )
    assert selected.id == hetero_reviewer.id
    manager.tasks[task1.id] = task1

    # Now remove idle reviewers and verify auto-spawned temporary cross-reviewer uses Astra
    manager.sessions.pop(same_model_reviewer.id, None)
    manager.sessions.pop(hetero_reviewer.id, None)

    started = await manager.start_task(task1.id, StartTaskRequest(target_session_id=worker.id))
    assert started.status == WorkspaceTaskStatus.WORKING

    await manager.create_report(
        worker.id,
        AgentReportCreate(
            task_id=task1.id,
            state=AgentReportState.COMPLETED,
            call_id="worker-complete-1",
            message="Completed feature A",
            changed_files=["a.py"],
            validation="pytest -q",
            risks="none",
            review_decision=ReviewDecision.REQUEST,
        ),
    )

    in_review = manager.tasks[task1.id]
    assert in_review.status == WorkspaceTaskStatus.REVIEW
    spawned_reviewer_id = in_review.review_session_id
    assert spawned_reviewer_id is not None
    spawned_reviewer = manager.sessions[spawned_reviewer_id]
    assert spawned_reviewer.agent_type == AgentType.MASO
    assert spawned_reviewer.session_kind == SessionKind.CHAT
    assert spawned_reviewer.env["MASO_MODEL"] == DEFAULT_ASTRA_REVIEW_MODEL
    assert spawned_reviewer.ephemeral is True
    assert spawned_reviewer.caller_owned_ephemeral is False

    # When the temporary cross-reviewer posts REVIEW_PASSED, it is auto-deleted
    # while task.review_session_id remains recorded for audit.
    await manager.create_report(
        spawned_reviewer.id,
        AgentReportCreate(
            task_id=task1.id,
            state=AgentReportState.REVIEW_PASSED,
            call_id="reviewer-pass-1",
            message="LGTM, verified heterogeneously.",
        ),
    )

    after_pass = manager.tasks[task1.id]
    assert after_pass.status == WorkspaceTaskStatus.REVIEW
    assert after_pass.human_acceptance_requested_at is not None
    assert after_pass.review_session_id == spawned_reviewer_id
    assert spawned_reviewer_id not in manager.sessions
    assert spawned_reviewer.tab_id in deleted_tabs


@pytest.mark.asyncio
async def test_reviewer_selection_reuses_independent_same_model_reviewer_and_falls_back_cleanly(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(native, "native_provider_binary_available", lambda provider: False)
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
    monkeypatch.setattr(tabs, "_get_next_port", lambda: 24500 + len(tabs.processes))

    async def fake_discover_maso(_env: dict[str, str]):
        return (
            "http://127.0.0.1:11004",
            _maso_catalog(),
            "gemini-example_reasoning_high",
        )

    from claude_hub.services import maso_discovery

    monkeypatch.setattr(maso_discovery, "discover_maso_service", fake_discover_maso)
    monkeypatch.setattr(cross_reviewer, "discover_maso_service", fake_discover_maso)
    monkeypatch.setattr(managed_chat, "send_message", lambda *_a, **_k: None)
    monkeypatch.setattr(managed_chat, "delivery_state", lambda _s, _cid: "accepted")
    monkeypatch.setattr(managed_chat, "is_turn_running", lambda _s: False)
    monkeypatch.setattr(managed_chat, "runtime_status", lambda _s: AgentRuntimeStatus.IDLE)

    # 1. Direct unit test: MASO worker with MASO_MODEL unset uses discovered default_model
    resolved = await resolve_cross_reviewer_target(
        AgentType.MASO,
        {"MASO_BASE_URL": "http://127.0.0.1:11004"},
    )
    assert resolved is not None
    assert resolved.env["MASO_MODEL"] == DEFAULT_ASTRA_REVIEW_MODEL
    assert resolved.default_maso_model == "gemini-example_reasoning_high"

    manager = WorkspaceManager()
    monkeypatch.setattr(manager, "_build_session_bootstrap_prompt", lambda *_a, **_k: "")
    workspace = manager.create_workspace(
        WorkspaceCreate(name="Implicit Default MASO", path=str(repo), target=ExecutionTarget.LOCAL)
    )

    # Create a MASO worker without explicit MASO_MODEL in env (uses service default Argon)
    worker = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.ORCHESTRATOR,
            cwd=str(repo),
            env={
                "MASO_BASE_URL": "http://127.0.0.1:11004",
                "CLAUDE_HUB_TAB_ID": "worker-tab-do-not-leak",
            },
            reuse_existing=False,
        ),
    )
    # Create an idle persistent Argon reviewer (same model family, independent REVIEWER session)
    idle_argon_reviewer = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.REVIEWER,
            cwd=str(repo),
            env={
                "MASO_BASE_URL": "http://127.0.0.1:11004",
                "MASO_MODEL": "gemini-example_reasoning_high",
            },
            reuse_existing=False,
        ),
    )
    for s_id in (worker.id, idle_argon_reviewer.id):
        manager.sessions[s_id] = manager.sessions[s_id].model_copy(
            update={
                "status": ManagedSessionStatus.IDLE,
                "runtime_status": AgentRuntimeStatus.IDLE,
            }
        )

    task = manager.create_task(
        workspace.id,
        WorkspaceTaskCreate(
            title="Implicit default MASO task",
            prompt="Check independent reviewer selection",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            auto_worktree=False,
            auto_push_remote=False,
        ),
    )
    # 2. Existing explicit REVIEWER session on the checkout is reused even when it runs
    # the same model family, while AUTOMATIC selection skips same-family idle reviewers
    # and spawns the heterogeneous Astra cross-reviewer instead.
    manager.tasks[task.id] = task.model_copy(
        update={"session_id": worker.id, "review_session_id": idle_argon_reviewer.id}
    )
    reused_explicit = await manager._select_or_create_reviewer(workspace, manager.tasks[task.id])
    assert reused_explicit.id == idle_argon_reviewer.id

    manager.tasks[task.id] = task.model_copy(update={"session_id": worker.id})
    spawned_over_same_idle = await manager._select_or_create_reviewer(
        workspace, manager.tasks[task.id]
    )
    assert spawned_over_same_idle.id != idle_argon_reviewer.id
    assert spawned_over_same_idle.id != worker.id
    assert spawned_over_same_idle.role == WorkspaceSessionRole.REVIEWER
    assert spawned_over_same_idle.ephemeral is True
    assert spawned_over_same_idle.env["MASO_MODEL"] == DEFAULT_ASTRA_REVIEW_MODEL
    manager.sessions.pop(spawned_over_same_idle.id, None)

    # 3. When a heterogeneous idle reviewer exists on the checkout, automatic selection
    # reuses it cleanly.
    idle_astra_reviewer = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.REVIEWER,
            cwd=str(repo),
            env={
                "MASO_BASE_URL": "http://127.0.0.1:11004",
                "MASO_MODEL": DEFAULT_ASTRA_REVIEW_MODEL,
            },
            reuse_existing=False,
        ),
    )
    manager.sessions[idle_astra_reviewer.id] = manager.sessions[idle_astra_reviewer.id].model_copy(
        update={
            "status": ManagedSessionStatus.IDLE,
            "runtime_status": AgentRuntimeStatus.IDLE,
        }
    )
    reused_hetero_idle = await manager._select_or_create_reviewer(workspace, manager.tasks[task.id])
    assert reused_hetero_idle.id == idle_astra_reviewer.id
    manager.sessions.pop(idle_astra_reviewer.id, None)
    manager.sessions.pop(idle_argon_reviewer.id, None)

    # 4. When heterogeneous models are unavailable (e.g., MASO catalog only serves Argon
    # and no CLI providers exist), automatic selection raises CrossReviewerUnavailableError
    # rather than silently downgrading to a same-family reviewer.
    async def argon_only_discover(_env: dict[str, str]):
        return (
            "http://127.0.0.1:11004",
            _maso_catalog(include_argon=True, include_astra=False),
            "gemini-example_reasoning_high",
        )

    monkeypatch.setattr(maso_discovery, "discover_maso_service", argon_only_discover)
    monkeypatch.setattr(cross_reviewer, "discover_maso_service", argon_only_discover)

    with pytest.raises(cross_reviewer.CrossReviewerUnavailableError):
        await manager._select_or_create_reviewer(workspace, manager.tasks[task.id])


def test_reviewer_keeps_high_variant_advertised_under_duplicate_default_mode() -> None:
    from claude_hub.services.agent_stream.maso_http import _model_options
    from claude_hub.services.cross_reviewer import _pick_family_model

    models = _model_options(
        [
            {
                "key": "gemini-example",
                "selector_variants": [
                    {"mode": "default", "key": "gemini-example"},
                    {"mode": "default", "key": "gemini-example_reasoning_high"},
                ],
            }
        ]
    )
    assert (
        _pick_family_model(
            models, preferred_full_id="", base_prefix="gemini", target_family="argon"
        )
        == "gemini-example_reasoning_high"
    )


def test_reviewer_uses_configured_fallback_when_catalog_unavailable(
    monkeypatch,
) -> None:
    from claude_hub.services import cross_reviewer

    monkeypatch.setattr(cross_reviewer, "DEFAULT_ARGON_REVIEW_MODEL", "fixture-reasoning-high")
    monkeypatch.setattr(cross_reviewer, "DEFAULT_ASTRA_REVIEW_MODEL", "")
    candidates = cross_reviewer.select_cross_reviewer_candidates(
        AgentType.CODEX, maso_base_url="http://127.0.0.1:11004", maso_models=[]
    )
    assert any(candidate.model == "fixture-reasoning-high" for candidate in candidates)


def test_reviewer_retains_sorted_fallback_for_configured_preference() -> None:
    from claude_hub.services.cross_reviewer import _pick_family_model

    assert (
        _pick_family_model(
            ["gemini-z_reasoning_high", "gemini-a"],
            preferred_full_id="gemini-preferred_reasoning_high",
            base_prefix="gemini",
            target_family="argon",
        )
        == "gemini-a"
    )


@pytest.mark.asyncio
async def test_antigravity_default_family_and_priority_ranked_idle_reviewer_reuse(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    from claude_hub.models.goal_run import SubagentModelPreference
    from claude_hub.models.subagent import Subagent, SubagentTurn, SubagentTurnStatus
    from claude_hub.services import cross_review_settings, subagents
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(native, "_models_cache", {})
    # 1. Unpinned Antigravity derives its default family from the Antigravity catalog
    #    (gemini-4-neon), so it does NOT falsely exclude maso:gemini-4-argon.
    agy_default_family = resolve_agent_model_family(AgentType.ANTIGRAVITY, {})
    assert agy_default_family == "gemini-4-neon"
    assert is_heterogeneous_reviewer(
        AgentType.ANTIGRAVITY,
        {},
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
    )
    assert is_heterogeneous_reviewer(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        AgentType.ANTIGRAVITY,
        {},
    )
    assert not is_heterogeneous_reviewer(
        AgentType.ANTIGRAVITY,
        {},
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-neon_reasoning_xhigh"},
    )

    # 2. Legacy _select_or_create_reviewer respects cross_targets priority ranking over a
    #    lower-ranked idle reviewer session on the same checkout, while reusing an idle
    #    session that matches the top-ranked candidate.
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
    monkeypatch.setattr(tabs, "_get_next_port", lambda: 25000 + len(tabs.processes))
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda p: p in {AgentType.ANTIGRAVITY, AgentType.CLAUDE, AgentType.CODEX},
    )

    async def fake_discover_maso(_env: dict[str, str]):
        return (
            "http://127.0.0.1:11004",
            _maso_catalog(include_argon=True, include_astra=True, include_deepseek=True),
            "gemini-example_reasoning_high",
        )

    from claude_hub.services import maso_discovery

    monkeypatch.setattr(maso_discovery, "discover_maso_service", fake_discover_maso)
    monkeypatch.setattr(cross_reviewer, "discover_maso_service", fake_discover_maso)
    monkeypatch.setattr(managed_chat, "send_message", lambda *_a, **_k: None)
    monkeypatch.setattr(managed_chat, "delivery_state", lambda _s, _cid: "accepted")
    monkeypatch.setattr(managed_chat, "is_turn_running", lambda _s: False)
    monkeypatch.setattr(managed_chat, "runtime_status", lambda _s: AgentRuntimeStatus.IDLE)

    saved = cross_review_settings.SubagentPrioritySettings(
        preferred_candidates=[
            SubagentModelPreference(provider="antigravity", model="gemini-4-carbon-high"),
            SubagentModelPreference(provider="maso", model="deepseek-example-reasoning-high"),
        ]
    )
    monkeypatch.setattr(cross_review_settings, "read_subagent_settings", lambda: saved)

    manager = WorkspaceManager()
    monkeypatch.setattr(manager, "_build_session_bootstrap_prompt", lambda *_a, **_k: "")
    workspace = manager.create_workspace(
        WorkspaceCreate(name="Priority Reuse Repo", path=str(repo), target=ExecutionTarget.LOCAL)
    )
    worker = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.CODEX,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.ORCHESTRATOR,
            cwd=str(repo),
            env={"CODEX_MODEL": "gpt-5.4"},
            reuse_existing=False,
        ),
    )
    low_ranked_idle = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.REVIEWER,
            cwd=str(repo),
            env={
                "MASO_BASE_URL": "http://127.0.0.1:11004",
                "MASO_MODEL": "deepseek-example-reasoning-high",
            },
            reuse_existing=False,
        ),
    )
    for sid in (worker.id, low_ranked_idle.id):
        manager.sessions[sid] = manager.sessions[sid].model_copy(
            update={
                "status": ManagedSessionStatus.IDLE,
                "runtime_status": AgentRuntimeStatus.IDLE,
            }
        )

    task = manager.create_task(
        workspace.id,
        WorkspaceTaskCreate(
            title="Priority rank over low idle reviewer",
            prompt="Verify #1 antigravity spawns over #2 idle deepseek",
            agent_type=AgentType.CODEX,
            session_kind=SessionKind.CHAT,
            auto_worktree=False,
            auto_push_remote=False,
        ),
    )
    manager.tasks[task.id] = task.model_copy(update={"session_id": worker.id})
    selected = await manager._select_or_create_reviewer(workspace, manager.tasks[task.id])
    assert selected.id != low_ranked_idle.id
    assert selected.agent_type == AgentType.ANTIGRAVITY
    assert selected.env.get("ANTIGRAVITY_MODEL") == "gemini-4-carbon-high"

    # Once the #1 antigravity reviewer is idle on the checkout, it IS reused on the next selection.
    manager.sessions[selected.id] = selected.model_copy(
        update={
            "status": ManagedSessionStatus.IDLE,
            "runtime_status": AgentRuntimeStatus.IDLE,
        }
    )
    reused_top = await manager._select_or_create_reviewer(workspace, manager.tasks[task.id])
    assert reused_top.id == selected.id

    # 3. Verified subagent review reuse writes ANTHROPIC_MODEL (not CLAUDE_MODEL) for Claude
    #    and resolves active tab model via spec_key for Antigravity/Claude/Codex workers.
    claude_worker = await manager.ensure_workspace_agent(
        workspace.id,
        EnsureWorkspaceAgentRequest(
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            role=WorkspaceSessionRole.ORCHESTRATOR,
            cwd=str(repo),
            env={},
            reuse_existing=False,
        ),
    )
    monkeypatch.setattr(
        cross_reviewer,
        "resolve_active_maso_tab_model",
        lambda tab_id: "claude-opus-4-8" if tab_id == claude_worker.tab_id else None,
    )
    from claude_hub.services.workspace_manager import subagent_review as sr_mod

    monkeypatch.setattr(
        sr_mod,
        "resolve_active_maso_tab_model",
        lambda tab_id: "claude-opus-4-8" if tab_id == claude_worker.tab_id else None,
    )
    claude_task = manager.create_task(
        workspace.id,
        WorkspaceTaskCreate(
            title="Claude opus worker reviewed by Claude sonnet subagent",
            prompt="Check ANTHROPIC_MODEL heterogeneity",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            task_mode=WorkspaceTaskMode.REVIEWED,
            auto_worktree=False,
            auto_push_remote=False,
        ),
    )
    manager.tasks[claude_task.id] = claude_task.model_copy(
        update={"session_id": claude_worker.id, "status": WorkspaceTaskStatus.WORKING}
    )
    now_utc = manager._runtime_now()
    sa_id = "sa-112233445566"
    same_id = "sa-998877665544"
    fake_sa_record = Subagent(
        id=sa_id,
        tab_id="sub-tab-claude",
        parent_tab_id=claude_worker.tab_id,
        agent_type=AgentType.CLAUDE,
        model="claude-sonnet-4-6",
        cwd=str(repo),
        name="Claude Sonnet Reviewer",
        created_at=now_utc,
        turns=[
            SubagentTurn(
                turn_id="t-1",
                status=SubagentTurnStatus.COMPLETED,
                final_text='<task-review>{"verdict":"review_passed","summary":"Clean.","findings":[]}</task-review>',
                started_at=now_utc,
                completed_at=now_utc,
                timeout_seconds=600.0,
            )
        ],
    )
    same_sa_record = fake_sa_record.model_copy(
        update={"id": same_id, "model": "claude-opus-4-8", "name": "Same Opus Reviewer"}
    )
    fake_service = type(
        "FakeSubagentSvc",
        (),
        {
            "_subagents": {sa_id: fake_sa_record, same_id: same_sa_record},
            "runtime": None,
        },
    )()
    monkeypatch.setattr(subagents, "get_subagent_service", lambda: fake_service)

    from typing import Any

    bridged_reviewers: list[Any] = []
    orig_bridge = manager._bridge_report_to_agent_event

    def _capture_bridge(rep: Any, rev: Any) -> tuple[str, str] | None:
        bridged_reviewers.append(rev)
        return orig_bridge(rep, rev)

    monkeypatch.setattr(manager, "_bridge_report_to_agent_event", _capture_bridge)

    same_trigger = _wm.AgentReport(
        id="rep-trigger-claude-same",
        workspace_id=workspace.id,
        task_id=claude_task.id,
        session_id=claude_worker.id,
        state=AgentReportState.COMPLETED,
        message="Done",
        verified_review_subagent_id=same_id,
        review_cycle=1,
        created_at=now_utc,
    )
    assert (
        await manager._try_reuse_verified_subagent_review(
            workspace, manager.tasks[claude_task.id], same_trigger
        )
        is False
    )

    trigger = _wm.AgentReport(
        id="rep-trigger-claude",
        workspace_id=workspace.id,
        task_id=claude_task.id,
        session_id=claude_worker.id,
        state=AgentReportState.COMPLETED,
        message="Done",
        verified_review_subagent_id=sa_id,
        review_cycle=1,
        created_at=now_utc,
    )
    reused = await manager._try_reuse_verified_subagent_review(
        workspace, manager.tasks[claude_task.id], trigger
    )
    assert reused is True
    assert manager.tasks[claude_task.id].review_session_id == f"subagent-reviewer:{sa_id}"
    assert len(bridged_reviewers) == 1
    assert bridged_reviewers[0].env.get("ANTHROPIC_MODEL") == "claude-sonnet-4-6"
    assert "CLAUDE_MODEL" not in bridged_reviewers[0].env


def test_cross_architecture_priority_avoids_same_vendor_argon_for_gemini_worker() -> None:
    from claude_hub.services import cross_reviewer

    catalog = _maso_catalog(include_argon=True, include_astra=True, include_deepseek=True)
    for worker_type, worker_env in (
        (AgentType.ANTIGRAVITY, {"ANTIGRAVITY_MODEL": "gemini-4-carbon"}),
        (AgentType.MASO, {"MASO_MODEL": "gemini-4-carbon_reasoning_high"}),
        (AgentType.CURSOR, {"CURSOR_MODEL": "gemini-4-neon-xhigh"}),
    ):
        candidates = cross_reviewer.select_cross_reviewer_candidates(
            worker_type,
            worker_env,
            maso_base_url="http://127.0.0.1:11004",
            maso_models=catalog,
        )
        # Cross-architecture (gpt/astra, codex, claude, deepseek) must rank ahead of same-vendor gemini-4-argon.
        first_argon_idx = next(
            (i for i, c in enumerate(candidates) if "argon" in (c.model or "")),
            len(candidates),
        )
        first_astra_idx = next(
            (i for i, c in enumerate(candidates) if "astra" in (c.model or "")),
            -1,
        )
        assert 0 <= first_astra_idx < first_argon_idx


def test_lightweight_and_fast_models_excluded_from_auto_fallback_pool() -> None:
    from claude_hub.models.goal_run import SubagentModelPreference
    from claude_hub.services import cross_reviewer

    noisy_maso_catalog = [
        StreamModelOption(
            id="qwen-example-27b-superfast",
            label="qwen-example-27b-superfast",
            provider_model_id="qwen-example-27b-superfast",
        ),
        StreamModelOption(
            id="deepseek-example-flash",
            label="deepseek-example-flash",
            provider_model_id="deepseek-example-flash",
        ),
        StreamModelOption(
            id="gpt-5-mini",
            label="gpt-5-mini",
            provider_model_id="gpt-5-mini",
        ),
        *_maso_catalog(include_argon=False, include_astra=True),
    ]
    candidates = cross_reviewer.select_cross_reviewer_candidates(
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "claude-opus-4-6"},
        maso_base_url="http://127.0.0.1:11004",
        maso_models=noisy_maso_catalog,
    )
    auto_models = [c.model or "" for c in candidates]
    assert not any("superfast" in m for m in auto_models)
    assert not any("flash" in m for m in auto_models)
    assert not any("mini" in m for m in auto_models)

    # An explicit user-configured preference is still respected in Tier 1.
    explicit = cross_reviewer.select_cross_reviewer_candidates(
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "claude-opus-4-6"},
        maso_base_url="http://127.0.0.1:11004",
        maso_models=noisy_maso_catalog,
        preferred_candidates=[
            SubagentModelPreference(provider="maso", model="deepseek-example-flash"),
        ],
    )
    assert explicit[0].model == "deepseek-example-flash"


def test_configured_unexhausted_preferences_never_jumped_by_unconfigured_fallbacks() -> None:
    from claude_hub.models import ProviderQuota, QuotaLimit
    from claude_hub.models.goal_run import SubagentModelPreference
    from claude_hub.services import cross_reviewer

    low_codex_quota = ProviderQuota(
        provider="codex",
        available=True,
        state="below_reserve",
        enforcing=True,
        limits=[
            QuotaLimit(
                scope="five_hour",
                label="5h",
                state="below_reserve",
                remaining_percent=10,
                used_percent=90,
            )
        ],
    )
    exhausted_claude_quota = ProviderQuota(
        provider="claude",
        available=True,
        state="over",
        enforcing=True,
        limits=[
            QuotaLimit(
                scope="five_hour",
                label="5h",
                state="over",
                remaining_percent=0,
                used_percent=100,
            )
        ],
    )
    candidates = cross_reviewer.select_cross_reviewer_candidates(
        AgentType.ANTIGRAVITY,
        {"ANTIGRAVITY_MODEL": "gemini-4-carbon"},
        maso_base_url="http://127.0.0.1:11004",
        maso_models=_maso_catalog(include_argon=True, include_astra=True),
        preferred_candidates=[
            SubagentModelPreference(provider="claude", model="claude-opus-4-6"),
            SubagentModelPreference(provider="codex", model="gpt-5.4", effort="high"),
        ],
        quota_by_provider={
            "codex": low_codex_quota,
            "claude": exhausted_claude_quota,
        },
        quota_reserve_percent=25,
    )
    # Exhausted claude (0%) is skipped; below-reserve codex (10% > 0%) STILL ranks #1 ahead of unconfigured MASO/Cursor fallbacks.
    assert candidates[0].provider == "codex"
    assert candidates[0].model == "gpt-5.4"
    assert all(c.provider != "claude" for c in candidates)
