"""Unit tests for unified model Fast mode across providers, runtime, APIs, and CLI."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, cast

import httpx
import pytest
from click.testing import CliRunner
from fastapi import FastAPI

from claude_hub.api import goal_runs as goal_runs_api
from claude_hub.api.dot import DelegateRequest
from claude_hub.auth.dependencies import get_current_user
from claude_hub.cli.main import cli as hub_cli
from claude_hub.models import (
    AgentType,
    ExecutionTarget,
    SessionKind,
    StartTaskRequest,
    StreamModelOption,
    StreamReasoningEffortOption,
    TerminalTab,
    User,
    WorkspaceTaskCreate,
)
from claude_hub.models.goal_run import SubagentModelPreference
from claude_hub.models.subagent import SubagentCreate
from claude_hub.services.agent_stream import native
from claude_hub.services.agent_stream.providers import (
    cursor_helpers,
    model_options,
)
from claude_hub.services.agent_stream.providers.spec import get_spec
from claude_hub.services.cross_reviewer import (
    CrossReviewCandidate,
    canonical_model_family,
    resolve_candidate_variant,
    resolve_cursor_fast_model,
    select_cross_reviewer_candidates,
)
from claude_hub.services.terminal_runtime.process.environment import (
    ProcessEnvironmentMixin,
)


def _make_tab(
    agent_type: AgentType,
    *,
    env: Dict[str, str] | None = None,
    tab_id: str = "tab-fast-test",
) -> Any:
    return SimpleNamespace(
        id=tab_id,
        tab_id=tab_id,
        name="Fast Test",
        workspace_path="/tmp",
        cwd="/tmp",
        solo_mode=False,
        agent_type=agent_type,
        session_kind=SessionKind.CHAT,
        agent_session_id=None,
        managed_session_id=None,
        cursor_transport="acp",
        env=dict(env or {}),
    )


def test_codex_model_options_parse_service_tiers_and_speed_tiers() -> None:
    cache_payload = {
        "models": [
            {
                "slug": "gpt-5.4",
                "display_name": "gpt-5.4",
                "visibility": "list",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                "additional_speed_tiers": ["fast"],
            },
            {
                "slug": "gpt-5.4-mini",
                "display_name": "gpt-5.4-mini",
                "visibility": "list",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [{"effort": "medium"}],
            },
            {
                "slug": "gpt-5.4-tier",
                "display_name": "gpt-5.4-tier",
                "visibility": "list",
                "service_tiers": [{"id": "priority", "name": "Fast"}],
            },
        ]
    }
    cached = model_options.parse_codex_models(
        model_options.codex_cache_rows(cache_payload),
        reasoning_efforts=native._REASONING_EFFORTS,
        reasoning_labels=native._REASONING_LABELS,
    )
    by_id = {item.id: item for item in cached}
    assert by_id["gpt-5.4"].supports_fast is True
    assert by_id["gpt-5.4-mini"].supports_fast is False
    assert by_id["gpt-5.4-tier"].supports_fast is True

    rpc_options = model_options.parse_codex_models(
        [
            {
                "model": "gpt-5.4",
                "displayName": "gpt-5.4",
                "serviceTiers": [{"id": "priority", "name": "Fast"}],
                "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
            },
            {
                "model": "gpt-5.4-mini",
                "displayName": "gpt-5.4-mini",
                "serviceTiers": [{"id": "standard", "name": "Standard"}],
                "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
            },
        ],
        reasoning_efforts=native._REASONING_EFFORTS,
        reasoning_labels=native._REASONING_LABELS,
    )
    rpc_by_id = {item.id: item for item in rpc_options}
    assert rpc_by_id["gpt-5.4"].supports_fast is True
    assert rpc_by_id["gpt-5.4-mini"].supports_fast is False


def test_claude_model_supports_fast_rules() -> None:
    assert model_options.claude_model_supports_fast(None, {}) is True
    assert model_options.claude_model_supports_fast("default", {}) is True
    assert model_options.claude_model_supports_fast("opus", {}) is True
    assert model_options.claude_model_supports_fast("claude-opus-4-8", {}) is True
    assert model_options.claude_model_supports_fast("claude-opus-5-0", {}) is True
    assert model_options.claude_model_supports_fast("claude-sonnet-4-6", {}) is False
    assert model_options.claude_model_supports_fast("claude-haiku-4-5", {}) is False
    assert (
        model_options.claude_model_supports_fast(
            "claude-opus-4-8",
            {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
        )
        is True
    )
    assert (
        model_options.claude_model_supports_fast(
            "claude-opus-4-8",
            {"ANTHROPIC_BASE_URL": "https://proxy.example.invalid/v1"},
        )
        is False
    )


def test_cursor_grouping_collapses_effort_and_standalone_fast_pairs() -> None:
    raw = (
        "composer-2.5 - \u200bComposer 2.5 (default)\n"
        "composer-2.5-fast - \u200bComposer 2.5 Fast\n"
        "grok-4.7-low - Grok 4.7 Low\n"
        "grok-4.7-low-fast - Grok 4.7 Low Fast\n"
        "grok-4.7-high - Grok 4.7 High\n"
        "grok-4.7-high-fast - Grok 4.7 High Fast\n"
        "only-fast-solo-fast - Only Fast Solo Fast\n"
        "plain-model - Plain Model\n"
    )
    parsed = native._parse_list_models(raw)
    grouped = native._group_cursor_model_options(parsed)
    ids = [item.id for item in grouped]
    assert ids == ["composer-2.5", "grok-4.7", "only-fast-solo-fast", "plain-model"]

    composer = grouped[0]
    assert composer.label == "Composer 2.5"
    assert composer.supports_fast is True
    assert composer.provider_model_id == "composer-2.5"
    assert composer.fast_provider_model_id == "composer-2.5-fast"

    grok = grouped[1]
    assert grok.supports_fast is True
    assert grok.provider_model_id == "grok-4.7-high"
    assert grok.fast_provider_model_id == "grok-4.7-high-fast"
    assert [
        (e.id, e.provider_model_id, e.fast_provider_model_id)
        for e in grok.supported_reasoning_efforts
    ] == [
        ("low", "grok-4.7-low", "grok-4.7-low-fast"),
        ("high", "grok-4.7-high", "grok-4.7-high-fast"),
    ]

    assert grouped[3].supports_fast is False
    assert grouped[3].fast_provider_model_id is None


def test_cursor_model_spec_does_not_mark_composer_2_5_as_fast_by_default() -> None:
    available = {"composer-2", "composer-2.5", "grok-4.7"}
    base_25, params_25 = cursor_helpers._parse_cursor_model_spec("composer-2.5", available)
    assert base_25 == "composer-2.5"
    assert params_25["_fast_default"] == "false"

    base_25_fast, params_25_fast = cursor_helpers._parse_cursor_model_spec(
        "composer-2.5-fast", available
    )
    assert base_25_fast == "composer-2.5"
    assert params_25_fast["fast"] == "true"

    base_2, params_2 = cursor_helpers._parse_cursor_model_spec("composer-2", available)
    assert base_2 == "composer-2"
    assert params_2["_fast_default"] == "true"

    tab_fast = _make_tab(AgentType.CURSOR, env={"CURSOR_MODEL": "grok-4.7-high-fast"})
    assert native.CursorNativeSession(tab_fast).current_fast() is True
    tab_normal = _make_tab(AgentType.CURSOR, env={"CURSOR_MODEL": "composer-2.5"})
    assert native.CursorNativeSession(tab_normal).current_fast() is False


@pytest.mark.asyncio
async def test_codex_session_fast_protocol_and_hot_toggle_reset() -> None:
    models = [
        StreamModelOption(
            id="gpt-5.4",
            label="gpt-5.4",
            provider_model_id="gpt-5.4",
            supports_fast=True,
        ),
        StreamModelOption(
            id="gpt-5.4-mini",
            label="gpt-5.4-mini",
            provider_model_id="gpt-5.4-mini",
            supports_fast=False,
        ),
    ]
    tab = _make_tab(AgentType.CODEX, env={"CODEX_MODEL": "gpt-5.4", "CODEX_FAST": "1"})
    transport = native.CodexNativeSession(tab)
    transport._available_models = list(models)
    transport._provider_model_options = list(models)

    assert transport.current_fast() is True
    assert transport._turn_config()["serviceTier"] == "fast"
    assert transport.capabilities().current_fast is True

    # Hot-toggle Fast off: next turn must explicitly send serviceTier="default".
    transport.update_env({"CODEX_MODEL": "gpt-5.4"})
    assert transport.current_fast() is False
    reset_cfg = transport._turn_config()
    assert reset_cfg["serviceTier"] == "default"
    # Subsequent turns without Fast don't keep resending serviceTier="default".
    assert "serviceTier" not in transport._turn_config()

    # Thread settings notification reflects server-reported serviceTier when env doesn't override.
    transport.update_env({"CODEX_MODEL": "gpt-5.4"})
    await transport._handle_notification(
        {
            "method": "thread/settings/updated",
            "params": {"threadSettings": {"serviceTier": "fast"}},
        }
    )
    assert transport.current_fast() is True

    # Unsupported model suppresses serviceTier="fast" even if CODEX_FAST=1 is set.
    transport.update_env({"CODEX_MODEL": "gpt-5.4-mini", "CODEX_FAST": "1"})
    assert transport._selected_fast_mode() is False
    assert transport.current_fast() is False
    assert transport._turn_config().get("serviceTier") != "fast"


def test_claude_session_fast_mode_settings_and_fingerprint() -> None:
    tab_opus = _make_tab(
        AgentType.CLAUDE,
        env={"ANTHROPIC_MODEL": "claude-opus-4-8", "CLAUDE_FAST_MODE": "1"},
    )
    session_opus = native.ClaudeNativeSession(tab_opus)
    session_opus._validated_claude_launch_env = {}
    assert session_opus.current_fast() is True
    cmd_opus = session_opus._build_command()
    assert "--settings" in cmd_opus
    settings_payload = json.loads(cmd_opus[cmd_opus.index("--settings") + 1])
    assert settings_payload["fastMode"] is True

    fp_fast = session_opus._configuration_fingerprint({})
    tab_opus.env = {"ANTHROPIC_MODEL": "claude-opus-4-8"}
    fp_normal = session_opus._configuration_fingerprint({})
    assert fp_fast != fp_normal
    assert "--settings" not in session_opus._build_command()

    # Unsupported Sonnet model ignores CLAUDE_FAST_MODE=1.
    tab_sonnet = _make_tab(
        AgentType.CLAUDE,
        env={"ANTHROPIC_MODEL": "claude-sonnet-4-6", "CLAUDE_FAST_MODE": "1"},
    )
    session_sonnet = native.ClaudeNativeSession(tab_sonnet)
    session_sonnet._validated_claude_launch_env = {}
    assert session_sonnet.current_fast() is False
    assert "--settings" not in session_sonnet._build_command()

    # Custom non-Anthropic endpoint suppresses fastMode even for Opus.
    tab_proxy = _make_tab(
        AgentType.CLAUDE,
        env={
            "ANTHROPIC_MODEL": "claude-opus-4-8",
            "ANTHROPIC_BASE_URL": "https://proxy.example.invalid/v1",
            "CLAUDE_FAST_MODE": "1",
        },
    )
    session_proxy = native.ClaudeNativeSession(tab_proxy)
    session_proxy._validated_claude_launch_env = {}
    assert session_proxy.current_fast() is False
    assert "--settings" not in session_proxy._build_command()


def test_terminal_launch_fast_args_respect_model_support(monkeypatch, tmp_path: Path) -> None:
    catalog = [
        StreamModelOption(
            id="gpt-5.4",
            label="gpt-5.4",
            provider_model_id="gpt-5.4",
            supports_fast=True,
        ),
        StreamModelOption(
            id="gpt-5.4-mini",
            label="gpt-5.4-mini",
            provider_model_id="gpt-5.4-mini",
            supports_fast=False,
        ),
    ]
    monkeypatch.setattr(native, "_codex_model_options", lambda _env=None: catalog)

    assert (
        ProcessEnvironmentMixin._codex_fast_arg(
            cast(
                Any,
                SimpleNamespace(
                    agent_type=AgentType.CODEX,
                    env={"CODEX_MODEL": "gpt-5.4", "CODEX_FAST": "1"},
                ),
            )
        )
        == " -c 'service_tier=\"fast\"'"
    )
    assert (
        ProcessEnvironmentMixin._codex_fast_arg(
            cast(
                Any,
                SimpleNamespace(
                    agent_type=AgentType.CODEX,
                    env={"CODEX_MODEL": "gpt-5.4-mini", "CODEX_FAST": "1"},
                ),
            )
        )
        == ""
    )
    assert (
        ProcessEnvironmentMixin._codex_fast_arg(
            cast(
                Any,
                SimpleNamespace(agent_type=AgentType.CODEX, env={"CODEX_MODEL": "gpt-5.4"}),
            )
        )
        == ""
    )

    # Claude terminal settings file writes fastMode=True only when supported.
    written: Dict[Path, str] = {}
    runtime_stub = SimpleNamespace(
        LAUNCH_ENV_DIR=tmp_path,
        _write_private_launch_file=lambda p, content: written.__setitem__(p, content),
    )
    opus_stub = cast(
        Any,
        SimpleNamespace(
            agent_type=AgentType.CLAUDE,
            target=ExecutionTarget.LOCAL,
            tab_id="tab-opus",
            env={"ANTHROPIC_MODEL": "claude-opus-4-8", "CLAUDE_FAST_MODE": "1"},
            _runtime=runtime_stub,
            _child_env=lambda: {"ANTHROPIC_MODEL": "claude-opus-4-8", "CLAUDE_FAST_MODE": "1"},
        ),
    )
    opus_path = ProcessEnvironmentMixin._write_launch_settings_file(opus_stub)
    assert opus_path is not None
    assert json.loads(written[opus_path])["fastMode"] is True

    sonnet_stub = cast(
        Any,
        SimpleNamespace(
            agent_type=AgentType.CLAUDE,
            target=ExecutionTarget.LOCAL,
            tab_id="tab-sonnet",
            env={"ANTHROPIC_MODEL": "claude-sonnet-4-6", "CLAUDE_FAST_MODE": "1"},
            _runtime=runtime_stub,
            _child_env=lambda: {"ANTHROPIC_MODEL": "claude-sonnet-4-6", "CLAUDE_FAST_MODE": "1"},
        ),
    )
    sonnet_path = ProcessEnvironmentMixin._write_launch_settings_file(sonnet_stub)
    assert sonnet_path is not None
    assert "fastMode" not in json.loads(written[sonnet_path])


def test_subagent_preference_and_cross_reviewer_fast_propagation() -> None:
    # False fast is omitted on serialization for backwards-compatible payloads.
    pref_normal = SubagentModelPreference(provider="codex", model="gpt-5.4", effort="high")
    assert pref_normal.model_dump() == {
        "provider": "codex",
        "model": "gpt-5.4",
        "effort": "high",
    }

    pref_fast = SubagentModelPreference(provider="codex", model="gpt-5.4", effort="high", fast=True)
    assert pref_fast.model_dump() == {
        "provider": "codex",
        "model": "gpt-5.4",
        "effort": "high",
        "fast": True,
    }

    cursor_catalog = [
        StreamModelOption(
            id="grok-4.7",
            label="Grok 4.7",
            provider_model_id="grok-4.7-high",
            supports_fast=True,
            fast_provider_model_id="grok-4.7-high-fast",
            supported_reasoning_efforts=[
                StreamReasoningEffortOption(
                    id="high",
                    label="High",
                    provider_model_id="grok-4.7-high",
                    fast_provider_model_id="grok-4.7-high-fast",
                ),
                StreamReasoningEffortOption(
                    id="xhigh",
                    label="Extra High",
                    provider_model_id="grok-4.7-xhigh",
                    fast_provider_model_id=None,
                ),
            ],
        )
    ]
    assert resolve_cursor_fast_model("grok-4.7-high", cursor_catalog) == "grok-4.7-high-fast"
    # Never fabricate an unadvertised -fast slug for xhigh.
    assert resolve_cursor_fast_model("grok-4.7-xhigh", cursor_catalog) == "grok-4.7-xhigh"
    assert canonical_model_family("grok-4.7-high-fast") == canonical_model_family("grok-4.7-high")

    cand = CrossReviewCandidate("cursor", "grok-4.7", "high", fast=True)
    resolved = resolve_candidate_variant(cand, cursor_catalog)
    assert resolved is not None
    assert resolved.model == "grok-4.7-high"
    assert resolved.fast is True

    selected = select_cross_reviewer_candidates(
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "claude-sonnet-4-6"},
        cursor_models=cursor_catalog,
        preferred_candidates=[
            SubagentModelPreference(provider="cursor", model="grok-4.7", effort="high", fast=True),
            SubagentModelPreference(provider="codex", model="gpt-5.4", effort="high", fast=True),
        ],
    )
    cursor_match = next(c for c in selected if c.provider == "cursor")
    assert cursor_match.model == "grok-4.7-high-fast"
    assert cursor_match.fast is True
    codex_match = next(c for c in selected if c.provider == "codex")
    assert codex_match.fast is True


@pytest.mark.asyncio
async def test_models_catalog_api_exposes_fast_metadata(monkeypatch) -> None:
    async def _fake_catalog(provider: str) -> tuple[list[StreamModelOption], str | None]:
        if provider == "codex":
            return (
                [
                    StreamModelOption(
                        id="gpt-5.4",
                        label="gpt-5.4",
                        provider_model_id="gpt-5.4",
                        supports_fast=True,
                    )
                ],
                "gpt-5.4",
            )
        if provider == "cursor":
            return (
                [
                    StreamModelOption(
                        id="composer-2.5",
                        label="Composer 2.5",
                        provider_model_id="composer-2.5",
                        supports_fast=True,
                        fast_provider_model_id="composer-2.5-fast",
                    )
                ],
                "composer-2.5",
            )
        if provider == "claude":
            return (native._static_options("claude"), "default")
        return ([], None)

    monkeypatch.setattr(goal_runs_api, "_catalog_model_options", _fake_catalog)

    async def _async_empty_quota() -> dict[str, Any]:
        return {}

    monkeypatch.setattr(goal_runs_api, "read_cached_quota_map", _async_empty_quota)

    app = FastAPI()
    app.include_router(goal_runs_api.router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="u1",
        name="Tester",
        email="tester@example.com",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/models/catalog")
    assert resp.status_code == 200
    payload = resp.json()
    by_provider = {entry["provider"]: entry for entry in payload["providers"]}
    assert by_provider["codex"]["supports_fast"] is True
    assert by_provider["codex"]["fast_env_key"] == "CODEX_FAST"
    assert by_provider["codex"]["model_options"][0]["supports_fast"] is True
    assert by_provider["claude"]["supports_fast"] is True
    assert by_provider["claude"]["fast_env_key"] == "CLAUDE_FAST_MODE"
    assert by_provider["cursor"]["supports_fast"] is True
    assert by_provider["cursor"]["fast_env_key"] is None
    assert (
        by_provider["cursor"]["model_options"][0]["fast_provider_model_id"] == "composer-2.5-fast"
    )
    assert by_provider["maso"]["supports_fast"] is False
    assert by_provider["maso"]["fast_env_key"] is None


def test_schemas_and_cli_accept_fast_flag() -> None:
    assert get_spec(AgentType.CODEX).fast_env_key == "CODEX_FAST"
    assert get_spec(AgentType.CLAUDE).fast_env_key == "CLAUDE_FAST_MODE"
    assert get_spec(AgentType.CURSOR).fast_env_key is None
    assert get_spec(AgentType.MASO).fast_env_key is None

    assert (
        SubagentCreate(prompt="check", agent_type=AgentType.CODEX, model="gpt-5.4", fast=True).fast
        is True
    )
    assert WorkspaceTaskCreate(title="T", prompt="P", fast=True).fast is True
    assert StartTaskRequest(fast=True).fast is True
    assert (
        DelegateRequest(workspace_id="ws", title="T", goal="G", done_when=["ok"], fast=True).fast
        is True
    )

    runner = CliRunner()
    for args in (
        ["agent", "run", "--help"],
        ["task", "create", "--help"],
        ["task", "start", "--help"],
        ["dot", "delegate", "--help"],
    ):
        result = runner.invoke(hub_cli, args)
        assert result.exit_code == 0, result.output
        assert "--fast / --no-fast" in result.output


def test_task_edit_rejects_fast_change_on_non_todo_task() -> None:
    from claude_hub.models import WorkspaceTask, WorkspaceTaskStatus, WorkspaceTaskUpdate
    from claude_hub.services.workspace_manager._task_updates import _TaskUpdatesMixin

    mgr = cast(
        Any,
        SimpleNamespace(
            tasks={},
            sessions={},
            workspaces={},
            _workspace_owns_task=lambda _task: True,
        ),
    )
    now = datetime.now(timezone.utc)
    todo_task = WorkspaceTask(
        id="t-todo",
        workspace_id="ws-1",
        title="Todo task",
        prompt="Prompt",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.TODO,
        created_at=now,
        updated_at=now,
    )
    plan = _TaskUpdatesMixin._prepare_task_edit(mgr, todo_task, WorkspaceTaskUpdate(fast=True), now)
    assert plan.update["fast"] is True

    working_task = todo_task.model_copy(update={"status": WorkspaceTaskStatus.WORKING})
    with pytest.raises(ValueError, match="Only todo tasks can be edited"):
        _TaskUpdatesMixin._prepare_task_edit(mgr, working_task, WorkspaceTaskUpdate(fast=True), now)
