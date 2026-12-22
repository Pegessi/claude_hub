"""Optional env preset on Subagent Priority entries: storage, API and routing."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from claude_hub.auth.dependencies import get_current_user
from claude_hub.main import app as goal_app
from claude_hub.models import AgentType, ProviderQuota, QuotaLimit, User
from claude_hub.models.goal_run import SubagentModelPreference
from claude_hub.models.subagent import SubagentCreate
from claude_hub.services import cross_review_settings as settings_module
from claude_hub.services import cross_reviewer as routing
from claude_hub.services import env_preset_resolver as resolver_module
from claude_hub.services.agent_stream import native
from claude_hub.services.cross_review_settings import (
    SubagentPrioritySettings,
    SubagentPrioritySettingsPatch,
)
from claude_hub.services.env_preset_resolver import (
    PRIORITY_ENV_PRESET_KEY,
    EnvPresetNotFoundError,
    split_priority_env,
)
from claude_hub.services.env_presets import EnvPresetManager
from claude_hub.services.subagents import SubagentService
from claude_hub.services.terminal_runtime.defaults import DEFAULT_CLAUDE_LAUNCH_ENV
from tests.test_subagents import FakeChats

PRESET_NAME = "deepseek-v4.1-flash-1214"
PRESET_MODEL = "deepseek-v4.1-flash-1214"
PRESET_ENDPOINT = "https://third-party.example/anthropic"
OTHER_ENDPOINT = "https://alt-gateway.example/anthropic"
DEFAULT_CLAUDE_ENDPOINT = DEFAULT_CLAUDE_LAUNCH_ENV["ANTHROPIC_BASE_URL"]


@pytest.fixture(autouse=True)
def isolated_priority_runtime(monkeypatch, tmp_path):
    """Keep settings files in the owned test runtime and never probe real providers."""
    monkeypatch.setattr(settings_module, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda provider: provider is AgentType.CLAUDE,
    )

    async def no_quota():
        return {}

    monkeypatch.setattr(routing, "read_cached_quota_map", no_quota)


@pytest.fixture
def presets(monkeypatch, tmp_path):
    manager = EnvPresetManager(path=tmp_path / "env_presets.json")
    first = manager.create_preset(
        name=PRESET_NAME,
        preset_id="custom-priority-test",
        text=(
            f"ANTHROPIC_BASE_URL={PRESET_ENDPOINT}\n"
            "ANTHROPIC_AUTH_TOKEN=token-first\n"
            f"ANTHROPIC_MODEL={PRESET_MODEL}"
        ),
    )
    second = manager.create_preset(
        name="alt-gateway",
        preset_id="custom-alt-gateway",
        text=f"ANTHROPIC_BASE_URL={OTHER_ENDPOINT}\nANTHROPIC_MODEL=alt-model",
    )
    monkeypatch.setattr(resolver_module, "env_preset_manager", manager)
    import claude_hub.api.env_presets as env_presets_api

    monkeypatch.setattr(env_presets_api, "env_preset_manager", manager)
    return SimpleNamespace(first_id=first.id, second_id=second.id)


def claude_pref(
    model: str | None = "claude-opus-4",
    env_preset: str | None = None,
) -> SubagentModelPreference:
    return SubagentModelPreference(provider="claude", model=model, env_preset=env_preset)


def exhausted_claude_quota(*, remaining: int = 0, state: str = "over") -> ProviderQuota:
    return ProviderQuota(
        provider="claude",
        available=True,
        state=state,
        enforcing=True,
        limits=[
            QuotaLimit(
                scope="weekly",
                label="Weekly",
                state=state,
                used_percent=100 - remaining,
                remaining_percent=remaining,
            )
        ],
    )


def test_preferences_accept_optional_env_preset_and_keep_legacy_payloads() -> None:
    legacy = SubagentModelPreference.model_validate({"provider": "claude", "model": "opus"})
    assert legacy.env_preset is None
    assert "env_preset" not in legacy.model_dump()

    with_preset = SubagentModelPreference.model_validate(
        {"provider": "claude", "model": "opus", "env_preset": "  custom-test-id  "}
    )
    assert with_preset.env_preset == "custom-test-id"
    assert with_preset.model_dump()["env_preset"] == "custom-test-id"

    blank = SubagentModelPreference.model_validate(
        {"provider": "claude", "model": "opus", "env_preset": "   "}
    )
    assert blank.env_preset is None

    with pytest.raises(ValidationError):
        SubagentModelPreference.model_validate(
            {"provider": "claude", "model": "opus", "env_preset": "x" * 201}
        )


def test_priority_settings_round_trip_presets_on_both_tiers(tmp_path) -> None:
    settings = SubagentPrioritySettings(
        preferred_candidates=[
            claude_pref("opus", None),
        ],
        lightweight_candidates=[
            claude_pref("opus", "custom-light"),
        ],
    )
    # Two entries with the same provider/model but different presets are distinct.
    settings.preferred_candidates.append(claude_pref("opus", "custom-primary"))
    settings_module.write_subagent_settings(settings)
    loaded = settings_module.read_subagent_settings()
    assert [pref.env_preset for pref in loaded.preferred_candidates] == [None, "custom-primary"]
    assert [pref.env_preset for pref in loaded.lightweight_candidates] == ["custom-light"]
    assert len(loaded.preferred_candidates) == 2


def test_settings_api_round_trips_env_preset_and_rejects_unknown(presets) -> None:
    goal_app.dependency_overrides[get_current_user] = lambda: User(
        open_id="local", name="Local", email="local@example.test"
    )
    try:
        _assert_settings_api_round_trip(presets)
    finally:
        goal_app.dependency_overrides.pop(get_current_user, None)


def _assert_settings_api_round_trip(presets) -> None:
    from claude_hub.api.goal_runs import _validate_priority_env_presets

    client = TestClient(goal_app)
    candidates = [
        {"provider": "claude", "model": "opus", "env_preset": presets.first_id},
        {"provider": "claude", "model": "opus"},
    ]
    put = client.put("/api/subagents/settings", json={"preferred_candidates": candidates})
    assert put.status_code == 200, put.text
    saved = client.get("/api/subagents/settings").json()["settings"]
    assert [
        (item["provider"], item["model"], item.get("env_preset"))
        for item in saved["preferred_candidates"]
    ] == [
        ("claude", "opus", presets.first_id),
        ("claude", "opus", None),
    ]

    patch = client.patch(
        "/api/subagents/settings",
        json={
            "lightweight_candidates": [
                {"provider": "claude", "model": "opus", "env_preset": presets.second_id}
            ]
        },
    )
    assert patch.status_code == 200, patch.text
    lightweight = client.get("/api/subagents/settings").json()["settings"]["lightweight_candidates"]
    assert [(item["provider"], item.get("env_preset")) for item in lightweight] == [
        ("claude", presets.second_id)
    ]

    with pytest.raises(HTTPException) as exc:
        _validate_priority_env_presets([claude_pref("opus", "missing-preset")])
    assert exc.value.status_code == 400
    assert "missing-preset" in str(exc.value.detail)

    unknown = client.put(
        "/api/subagents/settings",
        json={"preferred_candidates": [{"provider": "claude", "env_preset": "missing-preset"}]},
    )
    assert unknown.status_code == 400, unknown.text
    unknown_patch = client.patch(
        "/api/subagents/settings",
        json={"preferred_candidates": [{"provider": "claude", "env_preset": "missing-preset"}]},
    )
    assert unknown_patch.status_code == 400, unknown_patch.text


def test_patch_without_candidates_keeps_a_stale_saved_preset_usable() -> None:
    stale = SubagentPrioritySettings(preferred_candidates=[claude_pref("opus", "deleted-preset")])
    settings_module.write_subagent_settings(stale)
    assert settings_module.read_subagent_settings().preferred_candidates[0].env_preset == (
        "deleted-preset"
    )
    settings_module.patch_subagent_settings(SubagentPrioritySettingsPatch(quota_reserve_percent=20))
    assert settings_module.read_subagent_settings().quota_reserve_percent == 20
    # Reading stays tolerant; deleting a stale preset never fails unrelated patches.
    assert settings_module.read_subagent_settings().preferred_candidates[0].env_preset == (
        "deleted-preset"
    )


def test_split_priority_env_explicit_preset_replaces_entry_preset(presets) -> None:
    from claude_hub.services.env_preset_resolver import merge_priority_env

    routed = merge_priority_env(presets.first_id)
    cleaned, preset = split_priority_env(routed)
    assert cleaned == {
        "ANTHROPIC_BASE_URL": PRESET_ENDPOINT,
        "ANTHROPIC_AUTH_TOKEN": "token-first",
        "ANTHROPIC_MODEL": PRESET_MODEL,
    }
    assert preset == presets.first_id

    # Re-asserting the same preset keeps its variables.
    same_cleaned, same_preset = split_priority_env(routed, presets.first_id)
    assert same_cleaned["ANTHROPIC_BASE_URL"] == PRESET_ENDPOINT
    assert same_preset == presets.first_id

    # A different explicit preset drops every variable contributed by the entry preset.
    other_cleaned, other_preset = split_priority_env(routed, presets.second_id)
    assert "ANTHROPIC_AUTH_TOKEN" not in other_cleaned
    assert PRESET_ENDPOINT not in other_cleaned.values()
    assert other_preset == presets.second_id


@pytest.mark.asyncio
async def test_priority_target_launches_with_entry_preset_env(presets) -> None:
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[claude_pref("opus", presets.first_id)])
    )
    target = await routing.resolve_priority_target("primary", quota_by_provider={})
    assert target is not None
    agent_type, model, _effort, launch_env = target
    assert agent_type is AgentType.CLAUDE
    assert model == "opus"
    assert launch_env["ANTHROPIC_BASE_URL"] == PRESET_ENDPOINT
    assert launch_env["ANTHROPIC_AUTH_TOKEN"] == "token-first"
    launch_env, preset = split_priority_env(launch_env)
    assert preset == presets.first_id
    assert PRIORITY_ENV_PRESET_KEY not in launch_env


@pytest.mark.asyncio
async def test_stale_entry_preset_is_skipped_without_breaking_routing() -> None:
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[claude_pref("opus", "deleted-preset")])
    )
    target = await routing.resolve_priority_target("primary", quota_by_provider={})
    assert target is not None
    _agent, _model, _effort, launch_env = target
    _env, preset = split_priority_env(launch_env)
    assert preset is None


@pytest.mark.asyncio
async def test_same_model_entries_with_different_presets_both_remain_candidates(presets) -> None:
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                claude_pref("opus", presets.first_id),
                claude_pref("opus", presets.second_id),
            ]
        )
    )
    candidates = routing.select_cross_reviewer_candidates(
        AgentType.MASO,
        {"MASO_MODEL": "model-alpha"},
        preferred_candidates=settings_module.read_subagent_settings().preferred_candidates,
        quota_by_provider={},
    )
    configured = [
        candidate
        for candidate in candidates
        if candidate.provider == "claude" and candidate.env_preset
    ]
    assert {candidate.env_preset for candidate in configured} == {
        presets.first_id,
        presets.second_id,
    }
    endpoints = {(candidate.env or {}).get("ANTHROPIC_BASE_URL") for candidate in configured}
    assert endpoints == {PRESET_ENDPOINT, OTHER_ENDPOINT}


@pytest.mark.asyncio
async def test_cross_review_targets_carry_preset_and_launch_env(presets) -> None:
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[claude_pref("opus", presets.first_id)])
    )
    targets = await routing.resolve_cross_reviewer_targets(
        AgentType.MASO, {"MASO_MODEL": "model-alpha"}, quota_by_provider={}
    )
    claude_targets = [target for target in targets if target.agent_type is AgentType.CLAUDE]
    assert claude_targets, targets
    target = claude_targets[0]
    assert target.env_preset == presets.first_id
    assert target.env["ANTHROPIC_BASE_URL"] == PRESET_ENDPOINT
    assert target.env["ANTHROPIC_MODEL"] == "opus"
    assert PRIORITY_ENV_PRESET_KEY not in target.env


def test_custom_endpoint_preset_exempts_provider_quota_guard() -> None:
    quota = {"claude": exhausted_claude_quota()}
    plain = routing.CrossReviewCandidate("claude", "opus")
    preset = routing.CrossReviewCandidate(
        "claude",
        "opus",
        env={"ANTHROPIC_BASE_URL": PRESET_ENDPOINT},
        env_preset="custom-test",
    )
    assert routing.is_candidate_quota_exhausted(plain, quota) is True
    assert routing.is_candidate_quota_exhausted(preset, quota) is False

    below = {"claude": exhausted_claude_quota(remaining=5, state="within")}
    assert routing.is_candidate_below_reserve(plain, below, 15) is True
    assert routing.is_candidate_below_reserve(preset, below, 15) is False
    assert routing.is_candidate_ineligible(preset, quota) is False

    # A preset that keeps the provider's own endpoint stays under the guard.
    own_endpoint = routing.CrossReviewCandidate(
        "claude",
        "opus",
        env={"ANTHROPIC_BASE_URL": DEFAULT_CLAUDE_ENDPOINT},
        env_preset="custom-test",
    )
    assert routing.is_candidate_quota_exhausted(own_endpoint, quota) is True


def test_custom_preset_model_counts_as_heterogeneous_reviewer(presets) -> None:
    from claude_hub.services.cross_reviewer_models import is_heterogeneous_reviewer

    worker_env = {"ANTHROPIC_MODEL": "claude-opus-4"}
    preset_env = {
        "ANTHROPIC_BASE_URL": PRESET_ENDPOINT,
        "ANTHROPIC_MODEL": PRESET_MODEL,
    }
    assert (
        is_heterogeneous_reviewer(
            AgentType.CLAUDE,
            worker_env,
            AgentType.CLAUDE,
            preset_env,
            reviewer_model=None,
        )
        is True
    )
    same = is_heterogeneous_reviewer(
        AgentType.CLAUDE,
        worker_env,
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "claude-opus-4"},
        reviewer_model="claude-opus-4",
    )
    assert same is False


@pytest.mark.asyncio
async def test_explicit_request_preset_beats_the_entry_preset(presets) -> None:
    from claude_hub.services.subagent_defaults import resolve_subagent_target_defaults

    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[claude_pref("opus", presets.first_id)])
    )

    def resolve_env(preset, env):
        from claude_hub.services.env_preset_resolver import merge_env_with_preset

        return merge_env_with_preset(preset=preset, explicit_env=env)

    req = SubagentCreate(agent_type=AgentType.CLAUDE, prompt="x", env_preset=presets.second_id)
    _agent, model, _effort, env = await resolve_subagent_target_defaults(
        req, resolve_env=resolve_env, error_cls=ValueError
    )
    # The explicit preset owns endpoint, credentials and its own model pin.
    assert model == "alt-model"
    assert env["ANTHROPIC_BASE_URL"] == OTHER_ENDPOINT
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert PRIORITY_ENV_PRESET_KEY not in env


@pytest.mark.asyncio
async def test_agent_type_none_with_explicit_preset_does_not_mix_entry_credentials(
    presets,
) -> None:
    from claude_hub.services.subagent_defaults import resolve_subagent_target_defaults

    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[claude_pref("opus", presets.first_id)])
    )

    def resolve_env(preset, env):
        from claude_hub.services.env_preset_resolver import merge_env_with_preset

        return merge_env_with_preset(preset=preset, explicit_env=env)

    req = SubagentCreate(prompt="x", env_preset=presets.second_id)
    _agent, _model, _effort, env = await resolve_subagent_target_defaults(
        req, resolve_env=resolve_env, error_cls=ValueError
    )
    assert env["ANTHROPIC_BASE_URL"] == OTHER_ENDPOINT
    assert "ANTHROPIC_AUTH_TOKEN" not in env


@pytest.mark.asyncio
async def test_subagent_create_records_and_launches_with_entry_preset(
    presets, tmp_path, monkeypatch
) -> None:
    from claude_hub.services.env_preset_resolver import merge_env_with_preset

    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path), solo_mode=True)
    runtime = dataclasses.replace(
        chats.runtime(),
        resolve_env=lambda preset, env: merge_env_with_preset(preset=preset, explicit_env=env),
    )
    service = SubagentService(
        tmp_path / "subagents.json",
        runtime,
        archive_grace_seconds=0,
        timeout_retention_seconds=0,
    )
    await service.start()
    try:
        settings_module.write_subagent_settings(
            SubagentPrioritySettings(preferred_candidates=[claude_pref(None, presets.first_id)])
        )
        record, _turn = await service.create(
            SubagentCreate(agent_type=AgentType.CLAUDE, prompt="hello", parent_tab_id="parent")
        )
        await asyncio.sleep(0)
        assert record.env_preset == presets.first_id
        assert record.model == PRESET_MODEL
        launch_env = chats.create_calls[-1]["env"]
        assert launch_env["ANTHROPIC_BASE_URL"] == PRESET_ENDPOINT
        assert launch_env["ANTHROPIC_AUTH_TOKEN"] == "token-first"
        assert launch_env["ANTHROPIC_MODEL"] == PRESET_MODEL
        assert PRIORITY_ENV_PRESET_KEY not in launch_env
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_subagent_create_entry_preset_skips_exhausted_native_quota(
    presets, tmp_path, monkeypatch
) -> None:
    async def exhausted_quota():
        return {"claude": exhausted_claude_quota()}

    monkeypatch.setattr(routing, "read_cached_quota_map", exhausted_quota)
    from claude_hub.services.env_preset_resolver import merge_env_with_preset

    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path), solo_mode=True)
    runtime = dataclasses.replace(
        chats.runtime(),
        resolve_env=lambda preset, env: merge_env_with_preset(preset=preset, explicit_env=env),
    )
    service = SubagentService(
        tmp_path / "subagents.json",
        runtime,
        archive_grace_seconds=0,
        timeout_retention_seconds=0,
    )
    await service.start()
    try:
        settings_module.write_subagent_settings(
            SubagentPrioritySettings(preferred_candidates=[claude_pref(None, presets.first_id)])
        )
        # The native Claude quota window is exhausted, but the stored preset
        # redirects the endpoint to a third-party gateway with its own budget.
        record, _turn = await service.create(
            SubagentCreate(agent_type=AgentType.CLAUDE, prompt="hello", parent_tab_id="parent")
        )
        await asyncio.sleep(0)
        assert record.env_preset == presets.first_id
        assert record.model == PRESET_MODEL
        assert chats.create_calls[-1]["env"]["ANTHROPIC_BASE_URL"] == PRESET_ENDPOINT
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_subagent_create_explicit_preset_skips_exhausted_native_quota(
    presets, tmp_path, monkeypatch
) -> None:
    async def exhausted_quota():
        return {"claude": exhausted_claude_quota()}

    monkeypatch.setattr(routing, "read_cached_quota_map", exhausted_quota)
    from claude_hub.services.env_preset_resolver import merge_env_with_preset

    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path), solo_mode=True)
    runtime = dataclasses.replace(
        chats.runtime(),
        resolve_env=lambda preset, env: merge_env_with_preset(preset=preset, explicit_env=env),
    )
    service = SubagentService(
        tmp_path / "subagents.json",
        runtime,
        archive_grace_seconds=0,
        timeout_retention_seconds=0,
    )
    await service.start()
    try:
        # The saved preference has no preset; the explicit request preset must
        # still mark the quota candidate as a custom endpoint.
        settings_module.write_subagent_settings(
            SubagentPrioritySettings(preferred_candidates=[claude_pref("opus")])
        )
        record, _turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CLAUDE,
                prompt="hello",
                parent_tab_id="parent",
                env_preset=presets.second_id,
            )
        )
        await asyncio.sleep(0)
        assert record.env_preset == presets.second_id
        assert chats.create_calls[-1]["env"]["ANTHROPIC_BASE_URL"] == OTHER_ENDPOINT
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_dot_default_delegate_target_returns_entry_preset_env(presets) -> None:
    from claude_hub.services.dot.runtime.priority_target import (
        _resolve_default_delegate_target,
    )

    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[claude_pref("opus", presets.first_id)])
    )
    target = await _resolve_default_delegate_target(readonly=False)
    assert target[0] == "claude"
    priority_env = target[4]
    assert priority_env["ANTHROPIC_BASE_URL"] == PRESET_ENDPOINT
    _env, preset = split_priority_env(priority_env)
    assert preset == presets.first_id


def test_merge_priority_env_without_preset_is_empty() -> None:
    from claude_hub.services.env_preset_resolver import merge_priority_env

    assert merge_priority_env(None) == {}
    assert merge_priority_env("  ") == {}
    with pytest.raises(EnvPresetNotFoundError):
        merge_priority_env("missing-preset")
