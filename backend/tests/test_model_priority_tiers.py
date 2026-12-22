"""Shared model priorities, variant transport IDs and automatic quota headroom."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from claude_hub.models import AgentType, ProviderQuota, QuotaLimit, StreamModelOption
from claude_hub.models.goal_run import SubagentModelPreference
from claude_hub.models.subagent import SubagentCreate
from claude_hub.services import cross_review_settings as settings_module
from claude_hub.services import cross_reviewer as routing
from claude_hub.services.agent_stream import native
from claude_hub.services.cross_review_settings import (
    SubagentPrioritySettings,
    SubagentPrioritySettingsPatch,
)
from claude_hub.services.subagents import (
    SubagentError,
    SubagentRuntime,
    SubagentService,
)


def preference(
    provider: str = "maso", model: str | None = "model-alpha", effort: str | None = None
):
    return SubagentModelPreference.model_validate(
        dict(provider=provider, model=model, effort=effort)
    )


def quota(provider="maso", model="model-alpha", remaining=10, state="within", **kwargs):
    return ProviderQuota(
        provider=provider,
        available=True,
        state=state,
        enforcing=True,
        limits=[
            QuotaLimit(
                scope=model,
                label=model,
                state=state,
                used_percent=100 - remaining,
                remaining_percent=remaining,
            )
        ],
        **kwargs,
    )


def catalog_option(model: str, variant: str | None = None):
    return StreamModelOption.model_validate(
        {
            "id": model,
            "label": model,
            "supported_reasoning_efforts": [
                {"id": "high", "label": "High", "provider_model_id": variant}
            ],
        }
    )


@pytest.fixture(autouse=True)
def isolated_priorities(monkeypatch, tmp_path):
    monkeypatch.setattr(settings_module, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(native, "native_provider_binary_available", lambda provider: False)

    async def no_quota():
        return {}

    monkeypatch.setattr(routing, "read_cached_quota_map", no_quota)


@pytest.mark.parametrize("provider", ["maso", "cursor", "codex", "traex"])
def test_preferences_accept_base_and_effort(provider):
    assert preference(provider, effort="high").effort == "high"
    if provider in {"maso", "cursor"}:
        with pytest.raises(ValidationError):
            preference(provider, model=None, effort="high")
    else:
        assert preference(provider, model=None, effort="high").model is None


@pytest.mark.parametrize("provider", ["claude", "antigravity"])
def test_unsupported_effort_rejected(provider):
    assert preference(provider).provider == provider
    with pytest.raises(ValidationError):
        preference(provider, effort="high")


def test_two_tier_partial_settings_round_trip():
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[preference()],
            lightweight_candidates=[preference(model="model-flash")],
            quota_reserve_percent=25,
        )
    )
    updated = settings_module.patch_subagent_settings(
        SubagentPrioritySettingsPatch(push_remote_branch=True)
    )
    assert updated.lightweight_candidates == [preference(model="model-flash")]
    assert updated.quota_reserve_percent == 25
    settings_module.patch_subagent_settings(
        SubagentPrioritySettingsPatch(lightweight_candidates=[], quota_reserve_percent=0)
    )
    result = settings_module.read_subagent_settings()
    assert result.preferred_candidates == [preference()]
    assert result.lightweight_candidates == []
    assert result.quota_reserve_percent == 0
    assert result.push_remote_branch
    for payload in [
        {"quota_reserve_percent": -1},
        {"quota_reserve_percent": 51},
        {"lightweight_candidates": [preference()] * 9},
    ]:
        with pytest.raises(ValidationError):
            SubagentPrioritySettings.model_validate(payload)
        with pytest.raises(ValidationError):
            SubagentPrioritySettingsPatch.model_validate(payload)


@pytest.mark.parametrize(
    "remaining,state,stale,enforcing,expected",
    [
        (14, "within", False, True, True),
        (15, "within", False, True, False),
        (70, "near", False, True, False),
        (12, "near", False, True, True),
        (None, "near", False, True, True),
        (0, "over", False, True, True),
        (0, "over", True, True, False),
        (0, "near", False, False, False),
        (0, "no_limit", False, True, False),
        (0, "unknown", False, True, False),
    ],
)
def test_authoritative_reserve_boundary(remaining, state, stale, enforcing, expected):
    if remaining is None:
        reading = ProviderQuota(
            provider="maso",
            available=True,
            state=state,
            stale=stale,
            enforcing=enforcing,
            limits=[QuotaLimit(scope="model-alpha", label="model-alpha", state=state)],
        )
    else:
        reading = quota(remaining=remaining, state=state, stale=stale)
        reading.enforcing = enforcing
    assert (
        routing.is_candidate_below_reserve(
            routing.CrossReviewCandidate("maso", "model-alpha_reasoning_high"),
            {"maso": reading},
        )
        is expected
    )


def test_reserve_is_model_scoped_and_configurable():
    candidate = routing.CrossReviewCandidate("maso", "model-beta")
    assert not routing.is_candidate_below_reserve(candidate, {"maso": quota()})
    reading = quota(model="model-beta", remaining=20)
    assert routing.is_candidate_below_reserve(candidate, {"maso": reading}, 25)
    assert not routing.is_candidate_below_reserve(candidate, {"maso": reading}, 0)
    reading.available = False
    assert not routing.is_candidate_below_reserve(candidate, {"maso": reading}, 25)


def test_reserve_shares_cli_account_but_not_unrelated_model_group():
    assert routing.is_candidate_below_reserve(
        routing.CrossReviewCandidate("traex"), {"codex": quota("codex")}
    )
    reading = quota("antigravity", model="gemini", remaining=1)
    assert not routing.is_candidate_below_reserve(
        routing.CrossReviewCandidate("antigravity", "gpt-5.4"), {"antigravity": reading}
    )
    assert routing.is_candidate_below_reserve(
        routing.CrossReviewCandidate("antigravity"), {"antigravity": reading}
    )
    absent = ProviderQuota(provider="claude", available=False, state="not_configured")
    assert routing.is_candidate_below_reserve(
        routing.CrossReviewCandidate("claude"), {"claude": absent}
    )


@pytest.mark.parametrize(
    "provider,variant",
    [("maso", "model-alpha_reasoning_high"), ("cursor", "model-alpha-high")],
)
def test_variant_resolution_requires_advertised_support(provider, variant):
    candidate = routing.CrossReviewCandidate(provider, "model-alpha", "high")
    assert routing.resolve_candidate_variant(candidate, []) is None
    for catalog in ([variant], [catalog_option("model-alpha")]):
        resolved = routing.resolve_candidate_variant(candidate, catalog)
        assert resolved is not None and resolved.model == variant and resolved.effort is None
    exact = routing.resolve_candidate_variant(
        candidate, [catalog_option("model-alpha", "model-beta")]
    )
    assert exact is not None and exact.model == "model-beta"


async def probe(_env):
    return (
        "http://127.0.0.1:9999",
        [catalog_option("model-alpha"), catalog_option("model-flash")],
        "model-alpha",
    )


async def test_tiers_resolve_saved_effort_to_transport_variant():
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[preference(effort="high")],
            lightweight_candidates=[preference(model="model-flash", effort="high")],
        )
    )
    primary = await routing.resolve_priority_target(maso_probe=probe)
    light = await routing.resolve_priority_target("lightweight", maso_probe=probe)
    assert primary and primary[:3] == (
        AgentType.MASO,
        "model-alpha_reasoning_high",
        None,
    )
    assert light and light[3] == {
        "MASO_BASE_URL": "http://127.0.0.1:9999",
        "MASO_MODEL": "model-flash_reasoning_high",
    }


async def test_lightweight_discovery_then_primary_preference(monkeypatch):
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda provider: provider == AgentType.CLAUDE,
    )
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[preference("claude", "claude-sonnet-4-6")],
        )
    )
    # When Lightweight tier is empty, it falls back to Primary tier before unconfigured MASO pool.
    light = await routing.resolve_priority_target("lightweight", maso_probe=probe)
    assert light and light[0] == AgentType.CLAUDE
    # When Primary tier is exhausted, it then falls back to unconfigured live MASO lightweight models.
    light = await routing.resolve_priority_target(
        "lightweight",
        maso_probe=probe,
        quota_by_provider={"claude": quota("claude", remaining=0, state="over")},
    )
    assert light and light[1] == "model-flash_reasoning_high"


async def test_reserved_preference_yields_to_live_healthy_then_cli(monkeypatch):
    # Configured options take precedence over unconfigured discovery fallbacks even below reserve;
    # within configured options, healthy headroom runs before below-reserve options, and hard
    # exhaustion (over) falls through to unconfigured live MASO and CLI providers.
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[preference(effort="high")])
    )
    resolved = await routing.resolve_priority_target(
        maso_probe=probe, quota_by_provider={"maso": quota()}
    )
    assert resolved and resolved[1] == "model-alpha_reasoning_high"
    resolved_after_over = await routing.resolve_priority_target(
        maso_probe=probe,
        quota_by_provider={"maso": quota(remaining=0, state="over")},
    )
    assert resolved_after_over and resolved_after_over[1] == "model-flash_reasoning_high"
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda provider: provider == AgentType.CODEX,
    )
    reading = quota(remaining=0, state="over")
    reading.limits.extend(quota(model="model-flash", remaining=0, state="over").limits)
    resolved = await routing.resolve_priority_target(
        maso_probe=probe, quota_by_provider={"maso": reading}
    )
    assert resolved and resolved[0] == AgentType.CODEX


async def test_cli_fallback_prefers_confirmed_healthy_over_unknown_or_stale(
    monkeypatch,
):
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda provider: provider in {AgentType.CODEX, AgentType.CLAUDE},
    )
    healthy = quota("claude", remaining=80)
    for stale in (None, quota("codex", remaining=90, stale=True)):
        readings = {"claude": healthy}
        if stale:
            readings["codex"] = stale
        resolved = await routing.resolve_priority_target(quota_by_provider=readings)
        assert resolved and resolved[0] == AgentType.CLAUDE


async def test_reserved_last_resort_but_never_hard_exhausted(monkeypatch):
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda provider: provider == AgentType.CODEX,
    )
    resolved = await routing.resolve_priority_target(quota_by_provider={"codex": quota("codex")})
    assert resolved and resolved[0] == AgentType.CODEX
    resolved = await routing.resolve_priority_target(
        quota_by_provider={"codex": quota("codex", state="over")}
    )
    assert resolved is None


async def test_excluded_worker_and_unavailable_configured_provider(monkeypatch):
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda provider: provider == AgentType.CLAUDE,
    )
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[preference("codex", "gpt-5.4")])
    )
    target = await routing.resolve_priority_target(exclude_worker=(AgentType.CLAUDE, {}))
    assert target is None


async def test_cursor_preference_uses_advertised_provider_model_id(monkeypatch):
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda provider: provider == AgentType.CURSOR,
    )

    async def cursor_models(provider):
        assert provider == "cursor"
        return [catalog_option("model-alpha", "model-alpha-high")]

    monkeypatch.setattr(native, "available_models_for", cursor_models)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[preference("cursor", effort="high")])
    )
    resolved = await routing.resolve_priority_target()
    assert resolved == (
        AgentType.CURSOR,
        "model-alpha-high",
        None,
        {"CURSOR_MODEL": "model-alpha-high"},
    )


def test_cross_review_reserve_moves_preference_after_healthy_provider():
    # Within configured preferred_candidates, a below-reserve option moves after
    # healthy configured preferences, while unconfigured fallback providers
    # never jump ahead of an unexhausted configured preference.
    candidates = routing.select_cross_reviewer_candidates(
        AgentType.CURSOR,
        {"CURSOR_MODEL": "gemini-4-neon-xhigh"},
        preferred_candidates=[
            preference("codex", "gpt-5.4"),
            preference("claude", "claude-sonnet-4-6"),
        ],
        quota_by_provider={"codex": quota("codex", remaining=20)},
        quota_reserve_percent=25,
    )
    assert [c.provider for c in candidates[:2]] == ["claude", "codex"]
    assert candidates[-1].provider == "cursor"

    single_pref = routing.select_cross_reviewer_candidates(
        AgentType.CURSOR,
        {"CURSOR_MODEL": "gemini-4-neon-xhigh"},
        preferred_candidates=[preference("codex", "gpt-5.4")],
        quota_by_provider={"codex": quota("codex", remaining=20)},
        quota_reserve_percent=25,
    )
    assert single_pref[0].provider == "codex"
    assert single_pref[0].model == "gpt-5.4"
    assert single_pref[-1].provider == "cursor"


async def test_subagent_reserve_defaults_explicit_override_and_hard_over(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda provider: provider in {AgentType.CODEX, AgentType.CLAUDE},
    )
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                preference("codex", "gpt-5.4", "high"),
                preference("claude", "claude-sonnet-4-6"),
            ]
        )
    )
    reading = quota("codex")

    async def quotas():
        return {"codex": reading}

    monkeypatch.setattr(routing, "read_cached_quota_map", quotas)
    service = SubagentService(
        tmp_path / "subagents.json",
        cast(SubagentRuntime, SimpleNamespace(resolve_env=lambda preset, env: env)),
    )
    automatic = await service._resolve_subagent_defaults(SubagentCreate(prompt="test"))
    assert automatic[:3] == (AgentType.CLAUDE, "claude-sonnet-4-6", None)
    explicit = await service._resolve_subagent_defaults(
        SubagentCreate(prompt="test", agent_type=AgentType.CODEX, model="model-beta", effort="low")
    )
    assert explicit[:3] == (AgentType.CODEX, "model-beta", "low")
    reading.state = "over"
    with pytest.raises(SubagentError, match="quota-exhausted"):
        await service._resolve_subagent_defaults(
            SubagentCreate(prompt="test", agent_type=AgentType.CODEX)
        )


async def test_subagent_uses_maso_variant_without_separate_effort(monkeypatch, tmp_path):
    monkeypatch.setattr(routing, "discover_maso_service", probe)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[preference(effort="high")])
    )
    service = SubagentService(
        tmp_path / "subagents.json",
        cast(SubagentRuntime, SimpleNamespace(resolve_env=lambda preset, env: env)),
    )
    for provider in (None, AgentType.MASO):
        req = SubagentCreate(prompt="test", agent_type=provider)
        agent_type, model, effort, env = await service._resolve_subagent_defaults(req)
        launch = service._launch_env(
            req, agent_type=agent_type, model=model, effort=effort, base_env=env
        )
        assert launch["MASO_MODEL"] == "model-alpha_reasoning_high"
        assert effort is None


@pytest.mark.parametrize("provider", [AgentType.MASO, AgentType.CURSOR])
@pytest.mark.parametrize("effort", ["high", "low"])
async def test_automatic_subagent_can_override_variant_effort(
    monkeypatch, tmp_path, provider, effort
):
    prefix = "_reasoning_" if provider == AgentType.MASO else "-"
    option = StreamModelOption.model_validate(
        {
            "id": "model-alpha",
            "label": "Alpha",
            "supported_reasoning_efforts": [
                {"id": e, "label": e, "provider_model_id": "model-alpha" + prefix + e}
                for e in ("high", "low")
            ],
        }
    )

    async def models(_provider):
        return [option]

    async def discover(_env):
        return "http://localhost:9999", [option], "model-alpha"

    monkeypatch.setattr(native, "native_provider_binary_available", lambda p: p == provider)
    monkeypatch.setattr(native, "available_models_for", models)
    monkeypatch.setattr(routing, "discover_maso_service", discover)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[preference(provider.value, effort="high")])
    )
    service = SubagentService(
        tmp_path / "subagents.json",
        cast(SubagentRuntime, SimpleNamespace(resolve_env=lambda preset, env: env)),
    )
    result = await service._resolve_subagent_defaults(SubagentCreate(prompt="test", effort=effort))
    assert result[:3] == (provider, "model-alpha" + prefix + effort, None)


async def test_explicit_maso_provider_checks_default_model_quota(monkeypatch, tmp_path):
    monkeypatch.setattr(routing, "discover_maso_service", probe)

    async def quotas():
        return {"maso": quota(state="over")}

    monkeypatch.setattr(routing, "read_cached_quota_map", quotas)
    service = SubagentService(
        tmp_path / "subagents.json",
        cast(SubagentRuntime, SimpleNamespace(resolve_env=lambda preset, env: env)),
    )
    with pytest.raises(SubagentError, match="quota-exhausted"):
        await service._resolve_subagent_defaults(
            SubagentCreate(prompt="test", agent_type=AgentType.MASO)
        )


async def test_reviewer_uses_live_high_reasoning_before_cli(monkeypatch):
    monkeypatch.setattr(native, "native_provider_binary_available", lambda p: p == AgentType.CLAUDE)
    result = await routing.resolve_cross_reviewer_target(AgentType.CODEX, maso_probe=probe)
    assert result and result.agent_type == AgentType.MASO


async def test_reviewer_fallback_includes_available_cursor(monkeypatch):
    monkeypatch.setattr(native, "native_provider_binary_available", lambda p: p == AgentType.CURSOR)

    async def offline(_env):
        raise OSError("offline")

    result = await routing.resolve_cross_reviewer_target(AgentType.CODEX, maso_probe=offline)
    assert result and result.agent_type == AgentType.CURSOR


@pytest.mark.parametrize("effort", ["high", "low"])
async def test_automatic_maso_effort_override_with_flat_catalog(monkeypatch, tmp_path, effort):
    async def discover(_env):
        return (
            "http://localhost:9999",
            [StreamModelOption(id="model-alpha_reasoning_" + e, label=e) for e in ("high", "low")],
            "model-alpha_reasoning_high",
        )

    monkeypatch.setattr(routing, "discover_maso_service", discover)
    service = SubagentService(
        tmp_path / "subagents.json",
        cast(SubagentRuntime, SimpleNamespace(resolve_env=lambda preset, env: env)),
    )
    result = await service._resolve_subagent_defaults(SubagentCreate(prompt="test", effort=effort))
    assert result[:3] == (AgentType.MASO, "model-alpha_reasoning_" + effort, None)


@pytest.mark.parametrize("provider,prefix", [("maso", "_reasoning_"), ("cursor", "-")])
def test_flat_catalog_effort_override_uses_only_advertised_ids(provider, prefix):
    candidate = routing.CrossReviewCandidate(provider, "model-alpha" + prefix + "high", "low")
    assert routing.resolve_candidate_variant(candidate, [candidate.model]) is None
    resolved = routing.resolve_candidate_variant(
        candidate, [candidate.model, "model-alpha" + prefix + "low"]
    )
    assert resolved and resolved.model == "model-alpha" + prefix + "low"


async def test_near_state_respects_measured_reserve_and_terminal_filtering(monkeypatch, tmp_path):
    # Authoritative `near` state with 18% remaining is NOT below a 15% reserve threshold
    codex_near_18 = quota("codex", model="weekly", remaining=18, state="near")
    assert (
        routing.is_candidate_below_reserve(
            routing.CrossReviewCandidate("codex", "gpt-5.4"),
            {"codex": codex_near_18},
            reserve_percent=15,
        )
        is False
    )
    assert (
        routing.is_candidate_below_reserve(
            routing.CrossReviewCandidate("codex", "gpt-5.4"),
            {"codex": codex_near_18},
            reserve_percent=20,
        )
        is True
    )
    # `allowed_agent_types` filters out chat-only MASO when explicit terminal session_kind is requested
    monkeypatch.setattr(routing, "discover_maso_service", probe)
    monkeypatch.setattr(native, "native_provider_binary_available", lambda p: p == AgentType.CODEX)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[preference("maso", "model-alpha", "high")])
    )
    codex_over = quota("codex", model="weekly", remaining=0, state="over")
    resolved_terminal = await routing.resolve_priority_target(
        "primary",
        quota_by_provider={"codex": codex_over},
        allowed_agent_types={AgentType.CLAUDE, AgentType.CODEX, AgentType.CURSOR},
    )
    assert resolved_terminal is None

    # Workspace allowed_agent_types excludes unsupported TraeX even when TraeX is first in preferences
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda p: p in {AgentType.TRAEX, AgentType.CLAUDE},
    )
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                preference("traex", "gpt-5.4", "high"),
                preference("claude", "claude-sonnet-4-6"),
            ]
        )
    )
    resolved_ws = await routing.resolve_priority_target(
        "primary",
        quota_by_provider={},
        allowed_agent_types={
            AgentType.CLAUDE,
            AgentType.CODEX,
            AgentType.CURSOR,
            AgentType.MASO,
            AgentType.ANTIGRAVITY,
        },
    )
    assert resolved_ws is not None
    assert resolved_ws[0] == AgentType.CLAUDE

    # Custom reserve (30%) triggers fallback away from Codex at 25% (`within`) even with empty priority lists
    from claude_hub.services.dot.runtime.work import _resolve_default_delegate_target

    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[],
            lightweight_candidates=[],
            quota_reserve_percent=30,
        )
    )
    codex_within_25 = quota("codex", model="weekly", remaining=25, state="within")

    async def _quotas_25():
        return {"codex": codex_within_25}

    async def _offline_maso(_env=None):
        raise OSError("maso offline")

    monkeypatch.setattr(routing, "discover_maso_service", _offline_maso)
    monkeypatch.setattr(routing, "read_cached_quota_map", _quotas_25)
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda p: p in {AgentType.CODEX, AgentType.CLAUDE},
    )
    delegated_target = await _resolve_default_delegate_target(readonly=False)
    assert delegated_target[0] == "claude"

    # Lightweight routing falls back to healthy Primary live MASO models when no lightweight/CLI models exist
    async def _primary_only_maso(_env=None):
        return (
            "http://localhost:9999",
            [StreamModelOption(id="model-alpha_reasoning_high", label="Alpha High")],
            "model-alpha_reasoning_high",
        )

    monkeypatch.setattr(routing, "discover_maso_service", _primary_only_maso)
    monkeypatch.setattr(native, "native_provider_binary_available", lambda _p: False)
    light_fallback = await routing.resolve_priority_target("lightweight", quota_by_provider={})
    assert light_fallback is not None
    assert light_fallback[0] == AgentType.MASO
    assert light_fallback[1] == "model-alpha_reasoning_high"

    # Provider-default MASO review preference (`model=None`) resolves `default_maso_model` BEFORE reserve ranking
    alpha_low_10 = ProviderQuota(
        provider="maso",
        available=True,
        state="within",
        enforcing=True,
        limits=[
            QuotaLimit(
                scope="model-alpha",
                label="model-alpha",
                state="within",
                used_percent=90,
                remaining_percent=10,
            ),
            QuotaLimit(
                scope="model-beta",
                label="model-beta",
                state="within",
                used_percent=20,
                remaining_percent=80,
            ),
        ],
    )
    rev_cands = routing.select_cross_reviewer_candidates(
        AgentType.CLAUDE,
        {},
        maso_base_url="http://localhost:9999",
        maso_models=[
            StreamModelOption(id="model-alpha", label="Alpha"),
            StreamModelOption(id="model-beta", label="Beta"),
        ],
        default_maso_model="model-alpha",
        quota_by_provider={"maso": alpha_low_10},
        preferred_candidates=[
            preference("maso", None, None),
            preference("maso", "model-beta", None),
        ],
        quota_reserve_percent=15,
    )
    assert rev_cands[0].model == "model-beta"

    # SubagentService._resolve_execution also resolves `maso` default model before reserve ranking / exhaustion
    from claude_hub.models.subagent import SubagentCreate

    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                preference("maso", None, None),
                preference("maso", "model-beta", None),
            ],
            lightweight_candidates=[],
            quota_reserve_percent=15,
        )
    )

    async def _maso_alpha_beta(env=None):
        return (
            "http://localhost:9999",
            [
                StreamModelOption(id="model-alpha", label="Alpha"),
                StreamModelOption(id="model-beta", label="Beta"),
            ],
            "model-alpha",
        )

    async def _quota_alpha_low():
        return {"maso": alpha_low_10}

    monkeypatch.setattr(routing, "discover_maso_service", _maso_alpha_beta)
    monkeypatch.setattr(routing, "read_cached_quota_map", _quota_alpha_low)
    sa_service = SubagentService(
        tmp_path / "subagents-maso-pref.json",
        cast(SubagentRuntime, SimpleNamespace(resolve_env=lambda preset, env: env)),
    )
    sa_agent, sa_model, _sa_eff, _sa_env = await sa_service._resolve_subagent_defaults(
        SubagentCreate(prompt="test", agent_type=AgentType.MASO)
    )
    assert sa_agent == AgentType.MASO
    assert sa_model == "model-beta"

    # Remote workspace automatic delegation filters out Chat-only providers and keeps session_kind=None (Terminal)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                preference("maso", "model-beta", None),
                preference("codex", "model-alpha", "high"),
            ],
            lightweight_candidates=[],
            quota_reserve_percent=15,
        )
    )
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda p: p in {AgentType.CODEX, AgentType.CLAUDE},
    )
    remote_target = await _resolve_default_delegate_target(readonly=True, remote=True)
    assert remote_target[0] == "codex"
    assert remote_target[1] == "model-alpha"

    # Initiator-controlled `task register` succeeds even when all Workspace execution providers are exhausted
    from datetime import datetime
    from unittest.mock import AsyncMock, Mock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from claude_hub.api import workspaces as ws_api
    from claude_hub.auth.dependencies import get_current_user
    from claude_hub.models.schemas import User, Workspace
    from claude_hub.services.workspace_manager import WorkspaceManager

    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[], lightweight_candidates=[])
    )
    codex_exhausted = quota("codex", model="weekly", remaining=0, state="over")

    async def _all_exhausted():
        return {"codex": codex_exhausted}

    monkeypatch.setattr(routing, "discover_maso_service", _offline_maso)
    monkeypatch.setattr(routing, "read_cached_quota_map", _all_exhausted)
    monkeypatch.setattr(native, "native_provider_binary_available", lambda _p: False)

    wm_init = WorkspaceManager.__new__(WorkspaceManager)
    WorkspaceManager.__init__(wm_init)
    wm_init._save_state = Mock()  # type: ignore[method-assign]
    wm_init._refresh_session_statuses = AsyncMock()  # type: ignore[method-assign]
    now_dt = datetime.now()
    ws_dir = tmp_path / "ws_init"
    ws_dir.mkdir()
    wm_init.workspaces["ws-init"] = Workspace(
        id="ws-init",
        name="ws_init",
        path=str(ws_dir),
        default_branch="main",
        session_prefix="ws-init",
        created_at=now_dt,
        updated_at=now_dt,
    )
    monkeypatch.setattr(ws_api, "workspace_manager", wm_init)
    app = FastAPI()
    app.include_router(ws_api.router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="init-u", name="Init", email="init@example.test"
    )
    with TestClient(app) as client:
        resp_init = client.post(
            "/api/workspaces/ws-init/tasks",
            json={
                "title": "Initiator tracked work",
                "prompt": "Track locally",
                "execution_control": "initiator",
                "request_key": "init-reg-1",
                "reporter_key": "rk-" + ("a" * 40),
            },
        )
        assert resp_init.status_code in {200, 201}
        assert resp_init.json()["execution_control"] == "initiator"
        resp_ws = client.post(
            "/api/workspaces/ws-init/tasks",
            json={
                "title": "Workspace work",
                "prompt": "Needs worker",
                "execution_control": "workspace",
            },
        )
        assert resp_ws.status_code == 503

    # `start_task` honors `MASO_BASE_URL` from `env_preset` during effort variant resolution
    from claude_hub.models.schemas import (
        SessionKind,
        StartTaskRequest,
        WorkspaceTaskCreate,
    )
    from claude_hub.services import env_preset_resolver

    seen_probe_urls: list[str | None] = []
    captured_agent_req: list[Any] = []

    async def _probe_preset_maso(env=None):
        seen_probe_urls.append((env or {}).get("MASO_BASE_URL"))
        return (
            (env or {}).get("MASO_BASE_URL") or "http://localhost:1111",
            [StreamModelOption(id="model-custom_reasoning_high", label="Custom High")],
            "model-custom_reasoning_high",
        )

    monkeypatch.setattr(routing, "discover_maso_service", _probe_preset_maso)
    monkeypatch.setattr(
        env_preset_resolver,
        "resolve_env_preset",
        lambda name: (name, {"MASO_BASE_URL": "http://localhost:2222"}),
    )

    async def _fake_ensure_agent(_ws_id: str, req: Any):
        merged = env_preset_resolver.merge_env_with_preset(
            preset=req.env_preset,
            explicit_env=dict(req.env or {}),
        )
        captured_agent_req.append(merged)
        raise RuntimeError("stop_after_ensure_capture")

    wm_init.ensure_workspace_agent = _fake_ensure_agent  # type: ignore[method-assign]
    wm_init._dispatch_task_to_session = AsyncMock()  # type: ignore[method-assign]
    preset_task = wm_init.create_task(
        "ws-init",
        WorkspaceTaskCreate(
            title="Preset MASO effort task",
            prompt="Run with custom MASO endpoint",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            model="model-custom",
            effort="high",
            env_preset="custom-maso-2222",
            auto_worktree=False,
        ),
    )
    with pytest.raises(RuntimeError, match="stop_after_ensure_capture"):
        await wm_init.start_task(preset_task.id, StartTaskRequest())
    assert seen_probe_urls == ["http://localhost:2222"]
    assert captured_agent_req[0]["MASO_BASE_URL"] == "http://localhost:2222"
    assert captured_agent_req[0]["MASO_MODEL"] == "model-custom_reasoning_high"

    # 1) Preset `MASO_MODEL` is honored during effort resolution when task `model` is omitted
    # 2) Automatic `SubagentService._resolve_subagent_defaults` (`agent_type=None`) passes `maso_env` into `resolve_priority_target`
    captured_agent_req.clear()

    async def _probe_dual_endpoints(env=None):
        url = (env or {}).get("MASO_BASE_URL") or "http://localhost:1111"
        if url == "http://localhost:2222":
            return (
                url,
                [
                    StreamModelOption(id="model-alpha_reasoning_high", label="Alpha High"),
                    StreamModelOption(id="model-beta_reasoning_high", label="Beta High"),
                ],
                "model-beta_reasoning_high",
            )
        return (
            url,
            [StreamModelOption(id="model-1111_reasoning_high", label="1111 High")],
            "model-1111_reasoning_high",
        )

    monkeypatch.setattr(routing, "discover_maso_service", _probe_dual_endpoints)
    monkeypatch.setattr(
        env_preset_resolver,
        "resolve_env_preset",
        lambda name: (
            name,
            {"MASO_BASE_URL": "http://localhost:2222", "MASO_MODEL": "model-alpha"},
        ),
    )
    preset_model_task = wm_init.create_task(
        "ws-init",
        WorkspaceTaskCreate(
            title="Preset MASO model + effort task",
            prompt="Run with preset MASO_MODEL",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            effort="high",
            env_preset="custom-maso-alpha",
            auto_worktree=False,
        ),
    )
    with pytest.raises(RuntimeError, match="stop_after_ensure_capture"):
        await wm_init.start_task(preset_model_task.id, StartTaskRequest())
    assert captured_agent_req[0]["MASO_MODEL"] == "model-alpha_reasoning_high"

    async def _empty_quota():
        return {}

    monkeypatch.setattr(routing, "read_cached_quota_map", _empty_quota)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(preferred_candidates=[], lightweight_candidates=[])
    )
    auto_sa = SubagentService(
        tmp_path / "subagents-auto-env.json",
        cast(
            SubagentRuntime,
            SimpleNamespace(
                resolve_env=lambda preset, env: {
                    "MASO_BASE_URL": "http://localhost:2222",
                    **env,
                }
            ),
        ),
    )
    (
        auto_agent,
        auto_model,
        _auto_eff,
        auto_env,
    ) = await auto_sa._resolve_subagent_defaults(
        SubagentCreate(prompt="auto with preset", env_preset="custom-2222")
    )
    assert auto_agent == AgentType.MASO
    assert auto_model in {"model-alpha_reasoning_high", "model-beta_reasoning_high"}
    assert auto_env["MASO_BASE_URL"] == "http://localhost:2222"

    # Automatic `create_task` preserves `env_preset` model/effort over priority defaults
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[preference("codex", "priority-model", "high")],
            lightweight_candidates=[],
        )
    )
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda p: p == AgentType.CODEX,
    )
    monkeypatch.setattr(
        env_preset_resolver,
        "resolve_env_preset",
        lambda name: (
            name,
            {"CODEX_MODEL": "preset-model", "CODEX_REASONING_EFFORT": "low"},
        ),
    )
    with TestClient(app) as client:
        resp_preset_auto = client.post(
            "/api/workspaces/ws-init/tasks",
            json={
                "title": "Auto task with preset model",
                "prompt": "Keep preset model",
                "env_preset": "codex-preset-low",
            },
        )
        assert resp_preset_auto.status_code in {200, 201}
        body_preset = resp_preset_auto.json()
        assert body_preset["agent_type"] == "codex"
        assert body_preset["model"] == "preset-model"
        assert body_preset["effort"] == "low"


def test_cross_reviewer_provider_agnostic_family_heterogeneity_and_intra_tier_reserve() -> None:
    # 1. Cross-provider same normalized model code (e.g. Codex gpt-5.4 vs Cursor gpt-5.4,
    # or MASO gemini-4-argon_reasoning_high vs Cursor gemini-4-argon-high) is NOT heterogeneous,
    # while distinct model codes (e.g. gemini-4-argon vs gemini-4-neon / gemini-4-carbon) ARE heterogeneous.
    assert (
        routing.is_heterogeneous_reviewer(
            AgentType.CODEX,
            {"CODEX_MODEL": "gpt-5.4"},
            AgentType.CURSOR,
            {"CURSOR_MODEL": "gpt-5.4"},
        )
        is False
    )
    assert (
        routing.is_heterogeneous_reviewer(
            AgentType.MASO,
            {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
            AgentType.CURSOR,
            {"CURSOR_MODEL": "gemini-4-argon-high"},
        )
        is False
    )
    assert (
        routing.is_heterogeneous_reviewer(
            AgentType.CLAUDE,
            {"ANTHROPIC_MODEL": "claude-opus-4-6"},
            AgentType.CURSOR,
            {"CURSOR_MODEL": "claude-opus-4-6-high"},
        )
        is False
    )
    assert (
        routing.is_heterogeneous_reviewer(
            AgentType.CLAUDE,
            {"ANTHROPIC_MODEL": "claude-opus-4-6"},
            AgentType.CURSOR,
            {"CURSOR_MODEL": "claude-sonnet-4-5"},
        )
        is True
    )
    assert (
        routing.is_heterogeneous_reviewer(
            AgentType.MASO,
            {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
            AgentType.CURSOR,
            {"CURSOR_MODEL": "gemini-4-neon-xhigh"},
        )
        is True
    )
    assert (
        routing.is_heterogeneous_reviewer(
            AgentType.MASO,
            {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
            AgentType.CURSOR,
            {"CURSOR_MODEL": "gemini-4-carbon-high"},
        )
        is True
    )
    assert (
        routing.is_heterogeneous_reviewer(
            AgentType.MASO,
            {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
            AgentType.MASO,
            {"MASO_MODEL": "gemini-4-carbon_reasoning_high"},
        )
        is True
    )
    assert (
        routing.is_heterogeneous_reviewer(
            AgentType.CODEX,
            {"CODEX_MODEL": "gpt-5.4"},
            AgentType.CURSOR,
            {"CURSOR_MODEL": "gemini-4-neon-xhigh"},
        )
        is True
    )

    cursor_catalog = [
        StreamModelOption.model_validate(
            {
                "id": "gemini-4-argon",
                "label": "Argon",
                "supported_reasoning_efforts": [
                    {"id": "high", "label": "High", "provider_model_id": "gemini-4-argon-high"}
                ],
            }
        ),
        StreamModelOption.model_validate(
            {
                "id": "gemini-4-neon",
                "label": "Neon",
                "supported_reasoning_efforts": [
                    {
                        "id": "xhigh",
                        "label": "Extra High",
                        "provider_model_id": "gemini-4-neon-xhigh",
                    }
                ],
            }
        ),
        StreamModelOption.model_validate(
            {
                "id": "gemini-4-carbon",
                "label": "Carbon",
                "supported_reasoning_efforts": [
                    {"id": "high", "label": "High", "provider_model_id": "gemini-4-carbon-high"}
                ],
            }
        ),
    ]
    priority_for_argon = routing.select_cross_reviewer_candidates(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        maso_base_url="http://127.0.0.1:11004",
        maso_models=[
            StreamModelOption(id="gemini-4-argon_reasoning_high", label="Argon High"),
            StreamModelOption(id="gpt-6-astra_reasoning_high", label="Astra High"),
        ],
        default_maso_model="gemini-4-argon_reasoning_high",
        allow_same_model_fallback=False,
        preferred_candidates=[
            preference("maso", "gemini-4-argon", "high"),
            preference("cursor", "gemini-4-argon", "high"),
            preference("cursor", "gemini-4-neon", "xhigh"),
            preference("cursor", "gemini-4-carbon", "high"),
        ],
        cursor_models=cursor_catalog,
    )
    assert [(c.provider, c.model) for c in priority_for_argon[:3]] == [
        ("cursor", "gemini-4-neon-xhigh"),
        ("cursor", "gemini-4-carbon-high"),
        ("maso", "gpt-6-astra_reasoning_high"),
    ]

    # When a non-empty Cursor catalog does NOT advertise the requested effort (e.g. high on
    # a model that only advertises xhigh), select_cross_reviewer_candidates respects the
    # catalog's negative result and skips that unadvertised variant.
    rejected_unadvertised = routing.select_cross_reviewer_candidates(
        AgentType.MASO,
        {"MASO_MODEL": "gemini-4-argon_reasoning_high"},
        maso_base_url="http://127.0.0.1:11004",
        maso_models=[
            StreamModelOption(id="gemini-4-argon_reasoning_high", label="Argon High"),
            StreamModelOption(id="gpt-6-astra_reasoning_high", label="Astra High"),
        ],
        default_maso_model="gemini-4-argon_reasoning_high",
        allow_same_model_fallback=False,
        preferred_candidates=[
            preference("cursor", "gemini-4-neon", "high"),
            preference("cursor", "gemini-4-carbon", "high"),
        ],
        cursor_models=cursor_catalog,
    )
    assert [(c.provider, c.model) for c in rejected_unadvertised[:2]] == [
        ("cursor", "gemini-4-carbon-high"),
        ("maso", "gpt-6-astra_reasoning_high"),
    ]

    # 2. Global reserve sorting must NEVER promote a same-family candidate above a low-reserve
    # heterogeneous candidate (e.g., Gemini worker @ 80% remaining vs Astra @ 10% remaining).
    maso_models = [
        StreamModelOption(id="gemini-example_reasoning_high", label="Gemini High"),
        StreamModelOption(id="astra-example_reasoning_high", label="Astra High"),
    ]
    maso_quota = ProviderQuota(
        provider="maso",
        available=True,
        state="within",
        enforcing=True,
        limits=[
            QuotaLimit(
                scope="gemini-example",
                label="gemini-example",
                state="within",
                used_percent=20,
                remaining_percent=80,
            ),
            QuotaLimit(
                scope="astra-example",
                label="astra-example",
                state="within",
                used_percent=90,
                remaining_percent=10,
            ),
        ],
    )
    strict_candidates = [
        c
        for c in routing.select_cross_reviewer_candidates(
            AgentType.MASO,
            {"MASO_MODEL": "gemini-example_reasoning_high"},
            maso_base_url="http://127.0.0.1:11004",
            maso_models=maso_models,
            default_maso_model="gemini-example_reasoning_high",
            quota_by_provider={"maso": maso_quota},
            allow_same_model_fallback=False,
            preferred_candidates=[
                preference("maso", "gemini-example_reasoning_high"),
                preference("maso", "astra-example_reasoning_high"),
            ],
            quota_reserve_percent=15,
        )
        if c.provider == "maso"
    ]
    assert [c.model for c in strict_candidates] == ["astra-example_reasoning_high"]

    fallback_candidates = [
        c
        for c in routing.select_cross_reviewer_candidates(
            AgentType.MASO,
            {"MASO_MODEL": "gemini-example_reasoning_high"},
            maso_base_url="http://127.0.0.1:11004",
            maso_models=maso_models,
            default_maso_model="gemini-example_reasoning_high",
            quota_by_provider={"maso": maso_quota},
            allow_same_model_fallback=True,
            preferred_candidates=[
                preference("maso", "gemini-example_reasoning_high"),
                preference("maso", "astra-example_reasoning_high"),
            ],
            quota_reserve_percent=15,
        )
        if c.provider == "maso"
    ]
    assert [c.model for c in fallback_candidates] == [
        "astra-example_reasoning_high",
        "gemini-example_reasoning_high",
    ]


def test_cli_task_create_and_run_route_through_priority_and_reserve_protection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    from datetime import datetime
    from unittest.mock import AsyncMock, Mock

    import httpx
    from click.testing import CliRunner
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from claude_hub.api import workspaces as ws_api
    from claude_hub.auth.dependencies import get_current_user
    from claude_hub.cli import main as cli_main
    from claude_hub.cli.client import HubClient
    from claude_hub.cli.main import cli
    from claude_hub.models.schemas import (
        ManagedSession,
        ManagedSessionStatus,
        User,
        Workspace,
        WorkspaceSessionRole,
    )
    from claude_hub.services.workspace_manager import WorkspaceManager

    monkeypatch.setattr(settings_module, "resolve_runtime_home", lambda: tmp_path)
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                preference("codex", "gpt-5.4", "high"),
                preference("maso", "astra-primary_reasoning_high"),
            ],
            lightweight_candidates=[
                preference("codex", "gpt-5.4-mini", "low"),
                preference("maso", "argon-light_reasoning_low"),
            ],
            quota_reserve_percent=15,
        )
    )

    async def _probe_live(_env=None):
        return (
            "http://127.0.0.1:11004",
            [
                StreamModelOption(id="astra-primary_reasoning_high", label="Astra Primary"),
                StreamModelOption(id="argon-light_reasoning_low", label="Argon Light"),
            ],
            "astra-primary_reasoning_high",
        )

    async def _codex_low_quota():
        return {
            "codex": quota("codex", model="weekly", remaining=8, state="near"),
            "maso": ProviderQuota(
                provider="maso",
                available=True,
                state="within",
                enforcing=True,
                limits=[
                    QuotaLimit(
                        scope="astra-primary",
                        label="astra-primary",
                        state="within",
                        used_percent=10,
                        remaining_percent=90,
                    ),
                    QuotaLimit(
                        scope="argon-light",
                        label="argon-light",
                        state="within",
                        used_percent=20,
                        remaining_percent=80,
                    ),
                ],
            ),
        }

    monkeypatch.setattr(routing, "discover_maso_service", _probe_live)
    monkeypatch.setattr(routing, "read_cached_quota_map", _codex_low_quota)
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda p: p in {AgentType.CODEX, AgentType.CLAUDE},
    )

    wm = WorkspaceManager.__new__(WorkspaceManager)
    WorkspaceManager.__init__(wm)
    wm._save_state = Mock()  # type: ignore[method-assign]
    wm._refresh_session_statuses = AsyncMock()  # type: ignore[method-assign]
    now_dt = datetime.now()
    ws_dir = tmp_path / "ws_cli"
    ws_dir.mkdir()
    wm.workspaces["ws-cli"] = Workspace(
        id="ws-cli",
        name="CLIWS",
        path=str(ws_dir),
        default_branch="main",
        session_prefix="ws-cli",
        created_at=now_dt,
        updated_at=now_dt,
    )
    dispatched_sessions: list[tuple[str, dict[str, str]]] = []

    async def _fake_ensure_agent(_ws_id: str, req: Any):
        dispatched_sessions.append((req.agent_type.value, dict(req.env or {})))
        sess = ManagedSession(
            id=f"sess-{len(dispatched_sessions)}",
            workspace_id="ws-cli",
            title="Test Session",
            role=WorkspaceSessionRole.ORCHESTRATOR,
            agent_type=req.agent_type,
            session_kind=req.session_kind,
            tab_id=f"tab-{len(dispatched_sessions)}",
            tmux_session=f"tmux-{len(dispatched_sessions)}",
            status=ManagedSessionStatus.IDLE,
            env=dict(req.env or {}),
            workspace_path=str(ws_dir),
            branch="main",
            ephemeral=True,
            created_at=now_dt,
            updated_at=now_dt,
        )
        wm.sessions[sess.id] = sess
        return sess

    wm.ensure_workspace_agent = _fake_ensure_agent  # type: ignore[method-assign,assignment]
    wm._dispatch_task_to_session = AsyncMock()  # type: ignore[method-assign]
    monkeypatch.setattr(ws_api, "workspace_manager", wm)

    app = FastAPI()
    app.include_router(ws_api.router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="cli-u", name="CLI", email="cli@example.test"
    )

    with TestClient(app) as api_client:

        def _bridge_transport(request: httpx.Request) -> httpx.Response:
            resp = api_client.request(
                request.method,
                str(request.url.raw_path, "ascii"),
                content=request.content,
                headers=dict(request.headers),
            )
            return httpx.Response(
                resp.status_code, headers=dict(resp.headers), content=resp.content
            )

        def _make_hub_client(_settings: Any) -> HubClient:
            hc = HubClient(base_url="http://testserver")
            hc._client = httpx.Client(
                base_url="http://testserver",
                transport=httpx.MockTransport(_bridge_transport),
            )
            return hc

        monkeypatch.setattr(cli_main, "get_client", _make_hub_client)
        runner = CliRunner()

        # 1. `task run` without `--agent-type` skips Codex (8% < 15% reserve) and uses Primary MASO Astra
        res_primary = runner.invoke(
            cli,
            [
                "--json",
                "task",
                "run",
                "ws-cli",
                "--title",
                "Auto primary task",
                "--prompt",
                "Implement feature",
                "--no-auto-worktree",
            ],
        )
        assert res_primary.exit_code == 0, res_primary.output
        primary_out = json.loads(res_primary.output)
        primary_task = wm.tasks[primary_out["task_id"]]
        assert primary_task.agent_type == AgentType.MASO
        assert primary_task.model == "astra-primary_reasoning_high"
        assert dispatched_sessions[-1][0] == "maso"
        assert dispatched_sessions[-1][1]["MASO_MODEL"] == "astra-primary_reasoning_high"

        # 2. `task run --readonly` without `--agent-type` routes via Lightweight tier to MASO Argon Light
        res_ro = runner.invoke(
            cli,
            [
                "--json",
                "task",
                "run",
                "ws-cli",
                "--readonly",
                "--title",
                "Auto readonly triage",
                "--prompt",
                "Inspect logs",
            ],
        )
        assert res_ro.exit_code == 0, res_ro.output
        ro_out = json.loads(res_ro.output)
        ro_task = wm.tasks[ro_out["task_id"]]
        assert ro_task.agent_type == AgentType.MASO
        assert ro_task.model == "argon-light_reasoning_low"
        assert dispatched_sessions[-1][0] == "maso"
        assert dispatched_sessions[-1][1]["MASO_MODEL"] == "argon-light_reasoning_low"

        # 3. Explicit `--agent-type codex` preserves user-requested provider semantics
        res_explicit = runner.invoke(
            cli,
            [
                "--json",
                "task",
                "create",
                "ws-cli",
                "--agent-type",
                "codex",
                "--title",
                "Explicit codex task",
                "--prompt",
                "Run explicitly on codex",
                "--no-auto-worktree",
            ],
        )
        assert res_explicit.exit_code == 0, res_explicit.output
        explicit_out = json.loads(res_explicit.output)
        assert explicit_out["agent_type"] == "codex"


@pytest.mark.asyncio
async def test_soft_ttl_stale_quota_trusts_unreset_recent_windows_and_releases_elapsed_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from datetime import datetime, timezone

    def _iso(epoch: float) -> str:
        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    now = time.time()
    recent_as_of = _iso(now - 90.0)  # 90s old (past soft TTL, well within 15m)
    ancient_as_of = _iso(now - 20 * 60.0)  # 20m old (>15m trust bound)
    future_reset = _iso(now + 3600.0)
    past_reset = _iso(now - 10.0)

    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda p: p in {AgentType.ANTIGRAVITY, AgentType.CODEX},
    )
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                preference("antigravity", "gemini-4-carbon-high"),
                preference("maso", "gemini-4-neon", "high"),
                preference("codex", "gpt-5.4", "high"),
            ],
            quota_reserve_percent=15,
        )
    )

    async def _maso_probe(_env):
        return (
            "http://127.0.0.1:11004",
            [catalog_option("gemini-4-neon", "gemini-4-neon_reasoning_high")],
            "gemini-4-neon_reasoning_high",
        )

    # 1. Soft-TTL stale=True with recent as_of and future resets_at:
    #    Antigravity exhausted (0%, over) AND MASO neon below reserve (9% < 15%) -> both skipped,
    #    selecting healthy Codex!
    stale_quotas = {
        "antigravity": ProviderQuota(
            provider="antigravity",
            available=True,
            state="over",
            stale=True,
            as_of=recent_as_of,
            limits=[
                QuotaLimit(
                    scope="gemini-5h",
                    label="Gemini Models · 5-hour limit",
                    state="over",
                    used_percent=100,
                    remaining_percent=0,
                    resets_at=future_reset,
                )
            ],
        ),
        "maso": ProviderQuota(
            provider="maso",
            available=True,
            state="near",
            stale=True,
            enforcing=True,
            as_of=recent_as_of,
            limits=[
                QuotaLimit(
                    scope="ep-neon",
                    label="gemini-4-neon",
                    state="near",
                    used_percent=91,
                    remaining_percent=9,
                    resets_at=future_reset,
                )
            ],
        ),
        "codex": ProviderQuota(
            provider="codex",
            available=True,
            state="within",
            stale=True,
            as_of=recent_as_of,
            limits=[
                QuotaLimit(
                    scope="5h",
                    label="5-hour limit",
                    state="within",
                    used_percent=20,
                    remaining_percent=80,
                    resets_at=future_reset,
                )
            ],
        ),
    }
    assert routing.is_candidate_quota_exhausted(
        routing.CrossReviewCandidate("antigravity", "gemini-4-carbon-high"), stale_quotas
    )
    assert routing.is_candidate_below_reserve(
        routing.CrossReviewCandidate("maso", "gemini-4-neon_reasoning_high"),
        stale_quotas,
        15,
    )
    picked = await routing.resolve_priority_target(
        "primary", maso_probe=_maso_probe, quota_by_provider=stale_quotas
    )
    assert picked is not None
    assert picked[0] == AgentType.CODEX

    # 2. Once resets_at <= now, the window has rolled over and is automatically released
    #    (both when stale=True and when stale=False).
    for is_stale in (True, False):
        rolled_over_quotas = {
            "antigravity": ProviderQuota(
                provider="antigravity",
                available=True,
                state="over",
                stale=is_stale,
                as_of=recent_as_of,
                limits=[
                    QuotaLimit(
                        scope="gemini-5h",
                        label="Gemini Models · 5-hour limit",
                        state="over",
                        used_percent=100,
                        remaining_percent=0,
                        resets_at=past_reset,
                    )
                ],
            ),
            "codex": ProviderQuota(
                provider="codex",
                available=True,
                state="over",
                stale=is_stale,
                as_of=recent_as_of,
                limits=[
                    QuotaLimit(
                        scope="5h",
                        label="5-hour limit",
                        state="over",
                        used_percent=100,
                        remaining_percent=0,
                        resets_at=past_reset,
                    )
                ],
            ),
        }
        assert not routing.is_candidate_quota_exhausted(
            routing.CrossReviewCandidate("antigravity", "gemini-4-carbon-high"), rolled_over_quotas
        )
        assert not routing.is_candidate_below_reserve(
            routing.CrossReviewCandidate("antigravity", "gemini-4-carbon-high"),
            rolled_over_quotas,
            15,
        )
        assert not routing.is_candidate_quota_exhausted(
            routing.CrossReviewCandidate("codex", "gpt-5.4"), rolled_over_quotas
        )
        picked_reset = await routing.resolve_priority_target(
            "primary", maso_probe=_maso_probe, quota_by_provider=rolled_over_quotas
        )
        assert picked_reset is not None
        assert picked_reset[0] == AgentType.ANTIGRAVITY

    # 3. Ancient stale reading (>15m old) is not treated as authoritative exhaustion.
    ancient_quotas = {
        "antigravity": stale_quotas["antigravity"].model_copy(update={"as_of": ancient_as_of})
    }
    assert not routing.is_candidate_quota_exhausted(
        routing.CrossReviewCandidate("antigravity", "gemini-4-carbon-high"), ancient_quotas
    )


@pytest.mark.asyncio
async def test_lightweight_order_subagent_tier_fast_passthrough_and_dot_model_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import datetime
    from unittest.mock import AsyncMock, Mock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from claude_hub.api import workspaces as ws_api
    from claude_hub.auth.dependencies import get_current_user
    from claude_hub.models.schemas import User, Workspace
    from claude_hub.services.dot.runtime.work import (
        _infer_delegate_agent_from_model,
        _resolve_default_delegate_target,
    )
    from claude_hub.services.workspace_manager import WorkspaceManager

    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda p: p in {AgentType.CURSOR, AgentType.ANTIGRAVITY, AgentType.CODEX, AgentType.CLAUDE},
    )

    async def _cursor_catalog(_provider: str) -> list[StreamModelOption]:
        return [
            StreamModelOption.model_validate(
                {
                    "id": "gemini-4-neon",
                    "label": "Neon",
                    "supports_fast": True,
                    "supported_reasoning_efforts": [
                        {
                            "id": "xhigh",
                            "label": "Extra High",
                            "provider_model_id": "gemini-4-neon-xhigh",
                            "fast_provider_model_id": "gemini-4-neon-xhigh-fast",
                        }
                    ],
                }
            )
        ]

    async def _maso_with_unconfigured_flash(_env=None):
        return (
            "http://127.0.0.1:11004",
            [
                StreamModelOption(id="gemini-4-argon_reasoning_high", label="Argon High"),
                StreamModelOption(id="unconfigured-flash_reasoning_high", label="Cheap Flash"),
            ],
            "gemini-4-argon_reasoning_high",
        )

    monkeypatch.setattr(native, "available_models_for", _cursor_catalog)
    monkeypatch.setattr(routing, "discover_maso_service", _maso_with_unconfigured_flash)

    # 1. Lightweight below reserve falls back to healthy Primary BEFORE unconfigured MASO flash,
    #    and when Primary is also below reserve (not over), configured options STILL beat unconfigured flash!
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            lightweight_candidates=[preference("antigravity", "gemini-4-neon-xhigh")],
            preferred_candidates=[preference("maso", "gemini-4-argon_reasoning_high")],
            quota_reserve_percent=15,
        )
    )
    agy_low = quota("antigravity", model="gemini-5h", remaining=8, state="near")
    maso_healthy_and_nolimit = ProviderQuota(
        provider="maso",
        available=True,
        state="within",
        enforcing=True,
        limits=[
            QuotaLimit(
                scope="gemini-4-argon",
                label="gemini-4-argon",
                state="within",
                used_percent=20,
                remaining_percent=80,
            ),
            QuotaLimit(
                scope="unconfigured-flash",
                label="unconfigured-flash",
                state="no_limit",
            ),
        ],
    )
    lw_to_primary = await routing.resolve_priority_target(
        "lightweight",
        quota_by_provider={"antigravity": agy_low, "maso": maso_healthy_and_nolimit},
    )
    assert lw_to_primary is not None
    assert lw_to_primary[:2] == (AgentType.MASO, "gemini-4-argon_reasoning_high")

    maso_argon_low = ProviderQuota(
        provider="maso",
        available=True,
        state="near",
        enforcing=True,
        limits=[
            QuotaLimit(
                scope="gemini-4-argon",
                label="gemini-4-argon",
                state="near",
                used_percent=91,
                remaining_percent=9,
            ),
            QuotaLimit(
                scope="unconfigured-flash",
                label="unconfigured-flash",
                state="no_limit",
            ),
        ],
    )
    lw_protects_configured = await routing.resolve_priority_target(
        "lightweight",
        quota_by_provider={"antigravity": agy_low, "maso": maso_argon_low},
    )
    assert lw_protects_configured is not None
    assert lw_protects_configured[:2] == (AgentType.ANTIGRAVITY, "gemini-4-neon-xhigh")

    # 2. SubagentService honors req.tier ("primary" vs "lightweight"), including when agent_type is explicit.
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                SubagentModelPreference(
                    provider="codex", model="gpt-5.4", effort="high", fast=True
                ),
                SubagentModelPreference(provider="cursor", model="gemini-4-neon", effort="xhigh"),
            ],
            lightweight_candidates=[
                SubagentModelPreference(
                    provider="cursor", model="gemini-4-neon", effort="xhigh", fast=True
                ),
            ],
        )
    )
    sa_service = SubagentService(
        tmp_path / "subagents-tier.json",
        cast(SubagentRuntime, SimpleNamespace(resolve_env=lambda preset, env: env)),
    )
    p_res = await sa_service._resolve_subagent_defaults(SubagentCreate(prompt="p", tier="primary"))
    assert p_res[:3] == (AgentType.CODEX, "gpt-5.4", "high")
    assert p_res[3].get("CODEX_FAST") == "1"

    lw_res = await sa_service._resolve_subagent_defaults(
        SubagentCreate(prompt="lw", tier="lightweight")
    )
    assert lw_res[:3] == (AgentType.CURSOR, "gemini-4-neon-xhigh-fast", None)

    lw_explicit_provider = await sa_service._resolve_subagent_defaults(
        SubagentCreate(prompt="lw-cursor", agent_type=AgentType.CURSOR, tier="lightweight")
    )
    assert lw_explicit_provider[:3] == (AgentType.CURSOR, "gemini-4-neon-xhigh-fast", None)

    # 3. Fast passthrough in Workspace task creation and Dot delegate default target resolution.
    dot_target = await _resolve_default_delegate_target(readonly=False)
    assert dot_target[:4] == ("codex", "gpt-5.4", "high", True)

    wm = WorkspaceManager.__new__(WorkspaceManager)
    WorkspaceManager.__init__(wm)
    wm._save_state = Mock()  # type: ignore[method-assign]
    wm._refresh_session_statuses = AsyncMock()  # type: ignore[method-assign]
    now_dt = datetime.now()
    ws_dir = tmp_path / "ws_fast"
    ws_dir.mkdir()
    wm.workspaces["ws-fast"] = Workspace(
        id="ws-fast",
        name="WSFast",
        path=str(ws_dir),
        default_branch="main",
        session_prefix="ws-fast",
        created_at=now_dt,
        updated_at=now_dt,
    )
    monkeypatch.setattr(ws_api, "workspace_manager", wm)
    app = FastAPI()
    app.include_router(ws_api.router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="fast-u", name="Fast", email="fast@example.test"
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/workspaces/ws-fast/tasks",
            json={"title": "Fast task", "prompt": "Check fast passthrough"},
        )
        assert resp.status_code in {200, 201}
        created_json = resp.json()
        assert created_json["agent_type"] == "codex"
        assert created_json["model"] == "gpt-5.4"
        assert created_json["effort"] == "high"
        assert created_json["fast"] is True

    # 4. Dot delegate model-only reverse lookup checks preferences and catalogs before codex fallback.
    settings_module.write_subagent_settings(
        SubagentPrioritySettings(
            preferred_candidates=[
                preference("antigravity", "gemini-4-carbon-high"),
                preference("maso", "gemini-4-argon", "high"),
            ]
        )
    )
    assert await _infer_delegate_agent_from_model("gemini-4-carbon-high") == "antigravity"
    assert await _infer_delegate_agent_from_model("gemini-4-argon_reasoning_high") == "maso"
    assert await _infer_delegate_agent_from_model("claude-sonnet-4-6") == "claude"
    assert await _infer_delegate_agent_from_model("cursor-grok-4.6-high") == "cursor"
    assert await _infer_delegate_agent_from_model("unknown-custom-codex-slug") == "codex"
