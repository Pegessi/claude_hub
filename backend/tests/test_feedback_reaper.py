"""Unified priority routing for automatic feedback turns."""

from unittest.mock import AsyncMock

import pytest

from claude_hub.models import AgentType, StreamModelOption
from claude_hub.services import cross_reviewer, local_runtime_settings, maso_discovery
from claude_hub.services.feedback import reaper


async def test_reaper_defaults_to_shared_lightweight_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = {"CODEX_MODEL": "gpt-5.4", "CODEX_REASONING_EFFORT": "high"}
    resolver = AsyncMock(return_value=(AgentType.CODEX, "gpt-5.4", "high", env))
    monkeypatch.setattr(cross_reviewer, "resolve_priority_target", resolver)
    monkeypatch.setattr(local_runtime_settings, "local_setting", lambda _name, default="": default)
    assert await reaper.resolve_reaper_provider() == (AgentType.CODEX, env)
    resolver.assert_awaited_once_with("lightweight")


async def test_reaper_explicit_model_remains_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = AsyncMock()
    monkeypatch.setattr(cross_reviewer, "resolve_priority_target", resolver)
    monkeypatch.setattr(
        local_runtime_settings, "local_setting", lambda _name, _default="": "model-alpha"
    )
    monkeypatch.setattr(
        maso_discovery,
        "discover_maso_service",
        AsyncMock(
            return_value=(
                "http://localhost:9000",
                [StreamModelOption(id="model-alpha", label="Alpha")],
                None,
            )
        ),
    )
    assert await reaper.resolve_reaper_provider() == (
        AgentType.MASO,
        {"MASO_BASE_URL": "http://localhost:9000", "MASO_MODEL": "model-alpha"},
    )
    resolver.assert_not_awaited()


async def test_reaper_no_eligible_provider_does_not_launch_exhausted_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cross_reviewer, "resolve_priority_target", AsyncMock(return_value=None))
    monkeypatch.setattr(local_runtime_settings, "local_setting", lambda _name, default="": default)
    with pytest.raises(RuntimeError, match="No supported model provider"):
        await reaper.resolve_reaper_provider()
