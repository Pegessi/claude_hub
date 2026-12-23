"""Optional ``env_preset`` on the Background/Realtime (Feishu WebSocket) triage surface.

Regression coverage for the freshly added optional launch-env preset setting:
settings storage and runtime resolution (including the env override and legacy
on-disk documents), the settings API contract, and the launch env that the
realtime agent actually receives.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from claude_hub.api.routes.feishu_bot import realtime
from claude_hub.models import AgentType
from claude_hub.services import env_preset_resolver as resolver_module
from claude_hub.services import feishu_realtime_agent as realtime_agent_module
from claude_hub.services.env_presets import EnvPresetManager
from claude_hub.services.feishu_realtime_agent import resolve_realtime_agent
from claude_hub.services.feishu_realtime_matching import FeishuRealtimeEventConfig
from claude_hub.services.feishu_realtime_settings import (
    SETTINGS_FILE,
    write_realtime_settings,
)

ROUTE = "/api/feishu/bot/realtime-events"
BUILT_IN_PROXY_PRESET = "local-proxy-7890"
BUILT_IN_PROXY_DISPLAY_NAME = "Local proxy :7890"
CUSTOM_PRESET_NAME = "Realtime Debug Env"
CUSTOM_PRESET_ID = "custom-realtime-debug"
UNKNOWN_PRESET = "no-such-realtime-preset"


@pytest.fixture(autouse=True)
def isolated_realtime_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Confine settings, presets and launch-env resolution to ``tmp_path``.

    Nothing here may read or write the real ``~/.claude_hub``; ambient switches
    must also not decide what the assertions observe.
    """
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_HUB_FEISHU_REALTIME_ENV_PRESET", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_FEISHU_REALTIME_EVENTS_ENABLED", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_FEISHU_REALTIME_PROVIDER", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_FEISHU_REALTIME_MODEL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_FEISHU_REALTIME_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_FEISHU_REALTIME_WORKSPACE_ID", raising=False)
    monkeypatch.delenv("enabled", raising=False)
    manager = EnvPresetManager(path=tmp_path / "env_presets.json")
    manager.create_preset(
        name=CUSTOM_PRESET_NAME,
        text="CUDA_LAUNCH_BLOCKING=1\nTRACE_LEVEL=verbose",
        preset_id=CUSTOM_PRESET_ID,
    )
    monkeypatch.setattr(resolver_module, "env_preset_manager", manager)
    return tmp_path


def _settings_path(home: Path) -> Path:
    return home / SETTINGS_FILE


def _read_settings(home: Path) -> dict[str, object]:
    parsed = json.loads(_settings_path(home).read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return parsed


def _realtime_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Route-only app, mirroring how ``api/feishu_bot`` mounts the realtime router."""
    monkeypatch.setattr(
        realtime,
        "get_feishu_ai_poller",
        lambda: SimpleNamespace(realtime_status=lambda: {"effective_enabled": True}),
    )
    app, router = FastAPI(), APIRouter(prefix="/api/feishu/bot")
    realtime.register_realtime_routes(router, require_hub_user=lambda: None)
    app.include_router(router)
    return TestClient(app)


def test_env_preset_round_trips_and_survives_an_unrelated_write(
    isolated_realtime_home: Path,
) -> None:
    """Item 1: the persisted selection is read back and kept by later writes."""
    write_realtime_settings({"env_preset": BUILT_IN_PROXY_PRESET})
    assert FeishuRealtimeEventConfig.from_runtime().env_preset == BUILT_IN_PROXY_PRESET

    write_realtime_settings({"p2p_debounce_seconds": 30})

    config = FeishuRealtimeEventConfig.from_runtime()
    assert config.env_preset == BUILT_IN_PROXY_PRESET
    assert config.p2p_debounce_seconds == 30.0
    saved = _read_settings(isolated_realtime_home)
    assert saved["env_preset"] == BUILT_IN_PROXY_PRESET
    assert saved["p2p_debounce_seconds"] == 30


def test_legacy_settings_without_env_preset_load_as_empty(
    isolated_realtime_home: Path,
) -> None:
    """Item 2: a document written before the feature existed stays readable."""
    document = {
        "enabled": False,
        "provider": "claude",
        "model": "",
        "reasoning_effort": "",
        "workspace_id": "ws-legacy",
    }
    _settings_path(isolated_realtime_home).write_text(
        json.dumps(document, indent=2) + "\n", encoding="utf-8"
    )
    assert "env_preset" not in _read_settings(isolated_realtime_home)

    config = FeishuRealtimeEventConfig.from_runtime()
    assert config.env_preset == ""
    # The rest of the legacy document still loads normally.
    assert config.enabled is False
    assert config.provider == "claude"
    assert config.workspace_id == "ws-legacy"


def test_env_override_sets_env_preset_without_touching_enabled(
    isolated_realtime_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 3: ``CLAUDE_HUB_FEISHU_REALTIME_ENV_PRESET`` wins without side effects."""
    write_realtime_settings({"enabled": False, "env_preset": BUILT_IN_PROXY_PRESET})
    before = _settings_path(isolated_realtime_home).read_text(encoding="utf-8")

    monkeypatch.setenv("CLAUDE_HUB_FEISHU_REALTIME_ENV_PRESET", "socks-proxy-1080")

    config = FeishuRealtimeEventConfig.from_runtime()
    assert config.env_preset == "socks-proxy-1080"
    assert config.enabled is False
    assert _read_settings(isolated_realtime_home)["enabled"] is False
    # Reading settings never rewrites the document.
    assert _settings_path(isolated_realtime_home).read_text(encoding="utf-8") == before

    monkeypatch.delenv("CLAUDE_HUB_FEISHU_REALTIME_ENV_PRESET")
    assert FeishuRealtimeEventConfig.from_runtime().env_preset == BUILT_IN_PROXY_PRESET


def test_patch_env_preset_is_echoed_and_an_unknown_value_is_rejected(
    isolated_realtime_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 4: valid values persist and echo; unknown values fail closed."""
    # Pin a provider/model pair that needs no live MASO discovery, so the
    # settings payload resolves the effective agent without any provider call.
    write_realtime_settings({"provider": "claude", "model": "", "reasoning_effort": ""})
    client = _realtime_client(monkeypatch)

    response = client.patch(ROUTE, json={"env_preset": BUILT_IN_PROXY_PRESET})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["config"]["env_preset"] == BUILT_IN_PROXY_PRESET
    assert set(body["effective_agent"]) == {
        "provider",
        "model",
        "reasoning_effort",
        "env_preset",
    }
    assert body["effective_agent"]["env_preset"] == BUILT_IN_PROXY_PRESET
    assert body["effective_agent"]["provider"] == AgentType.CLAUDE.value
    assert _read_settings(isolated_realtime_home)["env_preset"] == BUILT_IN_PROXY_PRESET

    # A built-in display name is normalized to its stable id before persisting.
    normalized = client.patch(ROUTE, json={"env_preset": BUILT_IN_PROXY_DISPLAY_NAME})
    assert normalized.status_code == 200, normalized.text
    assert normalized.json()["config"]["env_preset"] == BUILT_IN_PROXY_PRESET
    assert _read_settings(isolated_realtime_home)["env_preset"] == BUILT_IN_PROXY_PRESET

    fetched = client.get(ROUTE)
    assert fetched.status_code == 200, fetched.text
    fetched_body = fetched.json()
    assert set(fetched_body) == {"config", "status", "resolution_error", "effective_agent"}
    assert fetched_body["config"]["env_preset"] == BUILT_IN_PROXY_PRESET
    assert fetched_body["effective_agent"]["env_preset"] == BUILT_IN_PROXY_PRESET
    assert fetched_body["status"] == {"effective_enabled": True}
    assert fetched_body["resolution_error"] is None

    before_rejection = _settings_path(isolated_realtime_home).read_text(encoding="utf-8")
    rejected = client.patch(ROUTE, json={"env_preset": UNKNOWN_PRESET})
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"].startswith("Invalid env_preset:")
    assert _settings_path(isolated_realtime_home).read_text(encoding="utf-8") == before_rejection
    assert _read_settings(isolated_realtime_home)["env_preset"] == BUILT_IN_PROXY_PRESET
    assert FeishuRealtimeEventConfig.from_runtime().env_preset == BUILT_IN_PROXY_PRESET


def test_patching_an_unrelated_field_keeps_the_saved_env_preset(
    isolated_realtime_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 5: editing debounce timing must not clear the preset selection."""
    write_realtime_settings(
        {
            "provider": "claude",
            "model": "",
            "reasoning_effort": "",
            "env_preset": BUILT_IN_PROXY_PRESET,
        }
    )
    client = _realtime_client(monkeypatch)

    response = client.patch(ROUTE, json={"p2p_debounce_seconds": 30})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["config"]["env_preset"] == BUILT_IN_PROXY_PRESET
    assert body["config"]["p2p_debounce_seconds"] == 30.0
    saved = _read_settings(isolated_realtime_home)
    assert saved["env_preset"] == BUILT_IN_PROXY_PRESET
    assert saved["p2p_debounce_seconds"] == 30


@pytest.mark.asyncio
async def test_resolve_realtime_agent_injects_the_preset_into_its_env(
    isolated_realtime_home: Path,
) -> None:
    """Item 6: the resolved agent really launches with the preset variables."""
    codex_config = FeishuRealtimeEventConfig(
        provider="codex",
        model="gpt-5.4",
        reasoning_effort="high",
        env_preset=BUILT_IN_PROXY_PRESET,
    )
    codex_agent = await resolve_realtime_agent(codex_config)

    assert codex_agent.provider is AgentType.CODEX
    assert codex_agent.env["CODEX_MODEL"] == "gpt-5.4"
    assert codex_agent.env["CODEX_REASONING_EFFORT"] == "high"
    assert codex_agent.env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert codex_agent.env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert codex_agent.env["ALL_PROXY"] == "socks5://127.0.0.1:7890"
    assert codex_agent.env["NO_PROXY"] == "localhost,127.0.0.1,::1"
    preset_env = dict(codex_agent.env)

    # A built-in display name resolves to the same stable id and same variables.
    by_display_name = await resolve_realtime_agent(
        FeishuRealtimeEventConfig(
            provider="codex",
            model="gpt-5.4",
            reasoning_effort="high",
            env_preset=BUILT_IN_PROXY_DISPLAY_NAME,
        )
    )
    assert by_display_name.env == preset_env

    # Custom presets (by name) contribute their own keys, not another preset's.
    custom_agent = await resolve_realtime_agent(
        FeishuRealtimeEventConfig(
            provider="claude",
            model="claude-sonnet-4-5",
            reasoning_effort="",
            env_preset=CUSTOM_PRESET_NAME,
        )
    )
    assert custom_agent.provider is AgentType.CLAUDE
    assert custom_agent.env["ANTHROPIC_MODEL"] == "claude-sonnet-4-5"
    assert custom_agent.env["CUDA_LAUNCH_BLOCKING"] == "1"
    assert custom_agent.env["TRACE_LEVEL"] == "verbose"
    assert "HTTP_PROXY" not in custom_agent.env

    # Without a preset none of those variables appear (control case).
    plain_agent = await resolve_realtime_agent(
        FeishuRealtimeEventConfig(provider="claude", model="claude-sonnet-4-5", reasoning_effort="")
    )
    assert plain_agent.env["ANTHROPIC_MODEL"] == "claude-sonnet-4-5"
    assert "HTTP_PROXY" not in plain_agent.env
    assert "CUDA_LAUNCH_BLOCKING" not in plain_agent.env


@pytest.mark.asyncio
async def test_priority_routed_realtime_env_keeps_the_preset_underneath(
    isolated_realtime_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The automatic (priority-routed) branch layers the preset under routed env."""
    target = (
        AgentType.CODEX,
        "gpt-5.4",
        "high",
        {
            "CODEX_MODEL": "gpt-5.4",
            "CODEX_REASONING_EFFORT": "high",
            "HTTP_PROXY": "http://priority.example:8080",
        },
    )
    resolve_target = AsyncMock(return_value=target)
    monkeypatch.setattr(realtime_agent_module, "resolve_priority_target", resolve_target)
    monkeypatch.setattr(realtime_agent_module, "local_setting", lambda _name, default="": default)

    agent = await realtime_agent_module.resolve_realtime_agent(
        FeishuRealtimeEventConfig(env_preset=BUILT_IN_PROXY_PRESET)
    )

    assert resolve_target.await_args is not None
    assert resolve_target.await_args.args == ("lightweight",)
    assert agent.provider is AgentType.CODEX
    assert agent.env["CODEX_MODEL"] == "gpt-5.4"
    assert agent.env["CODEX_REASONING_EFFORT"] == "high"
    # The routed priority env wins over the preset for the same key...
    assert agent.env["HTTP_PROXY"] == "http://priority.example:8080"
    # ...while unrelated preset variables still reach the launch env.
    assert agent.env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert agent.env["ALL_PROXY"] == "socks5://127.0.0.1:7890"
    assert agent.env["NO_PROXY"] == "localhost,127.0.0.1,::1"


def test_unrelated_patch_tolerates_a_stored_preset_that_was_deleted(
    isolated_realtime_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrelated edit must not 422 because a stored preset disappeared.

    The route resolves the live agent to validate the config, so it used to raise
    ``EnvPresetNotFoundError`` for a preset the patch never mentioned.
    """
    write_realtime_settings(
        {
            "provider": "claude",
            "model": "claude-sonnet-4-5",
            "reasoning_effort": "",
            "env_preset": CUSTOM_PRESET_ID,
        }
    )
    manager = EnvPresetManager(path=isolated_realtime_home / "env_presets.json")
    assert manager.delete_preset(CUSTOM_PRESET_ID), "the stored preset must exist before deletion"
    monkeypatch.setattr(resolver_module, "env_preset_manager", manager)
    client = _realtime_client(monkeypatch)

    response = client.patch(ROUTE, json={"p2p_debounce_seconds": 30})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["config"]["env_preset"] == "", "the dead preset must degrade, not block the patch"
    assert body["config"]["p2p_debounce_seconds"] == 30.0
    saved = _read_settings(isolated_realtime_home)
    assert saved["env_preset"] == "", "the dangling reference must be cleaned up on write"
    assert saved["p2p_debounce_seconds"] == 30

    # An explicitly supplied unknown preset is still rejected.
    rejected = client.patch(ROUTE, json={"env_preset": UNKNOWN_PRESET})
    assert rejected.status_code == 422
    assert rejected.json()["detail"].startswith("Invalid env_preset:")


@pytest.mark.asyncio
async def test_resolve_realtime_agent_degrades_a_preset_deleted_after_selection(
    isolated_realtime_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runtime resolution must not raise for a preset that disappeared.

    ``resolve_realtime_agent`` also serves the inbound-event path
    (``diagnose_realtime_event``), so a dangling id used to break triage rather than
    fall back to the provider's own settings.
    """
    manager = EnvPresetManager(path=isolated_realtime_home / "env_presets.json")
    assert manager.delete_preset(CUSTOM_PRESET_ID)
    monkeypatch.setattr(resolver_module, "env_preset_manager", manager)

    agent = await resolve_realtime_agent(
        FeishuRealtimeEventConfig(
            provider="claude",
            model="claude-sonnet-4-5",
            reasoning_effort="",
            env_preset=CUSTOM_PRESET_ID,
        )
    )

    assert agent.provider is AgentType.CLAUDE
    assert agent.model == "claude-sonnet-4-5"
    assert agent.env["ANTHROPIC_MODEL"] == "claude-sonnet-4-5"
    assert "CUDA_LAUNCH_BLOCKING" not in agent.env, "a dead preset must contribute nothing"
    assert "TRACE_LEVEL" not in agent.env


def test_realtime_settings_read_degrades_a_deleted_stored_preset(
    isolated_realtime_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read path must echo the degraded id and still resolve the agent.

    Reloading the panel with a dead id used to hand the picker a preset that no
    longer exists, so the next unrelated save was rejected as an unknown value.
    """
    write_realtime_settings(
        {
            "provider": "claude",
            "model": "claude-sonnet-4-5",
            "reasoning_effort": "",
            "env_preset": CUSTOM_PRESET_ID,
        }
    )
    manager = EnvPresetManager(path=isolated_realtime_home / "env_presets.json")
    assert manager.delete_preset(CUSTOM_PRESET_ID), "the stored preset must exist before deletion"
    monkeypatch.setattr(resolver_module, "env_preset_manager", manager)
    client = _realtime_client(monkeypatch)

    response = client.get(ROUTE)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["config"]["env_preset"] == "", "the read path must degrade the dead id"
    assert body["resolution_error"] is None
    assert body["effective_agent"] is not None
    assert body["effective_agent"]["provider"] == "claude"
    assert body["effective_agent"]["model"] == "claude-sonnet-4-5"
    assert body["effective_agent"]["env_preset"] == ""
    # The on-disk document keeps the raw value until a write cleans it up, so the
    # unrelated PATCH path can still remove the dangling reference.
    assert _read_settings(isolated_realtime_home)["env_preset"] == CUSTOM_PRESET_ID


@pytest.mark.asyncio
async def test_explicit_maso_preset_endpoint_is_not_overwritten_by_discovery(
    isolated_realtime_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preset-pinned MASO endpoint wins over the auto-discovered local service."""
    resolver_module.env_preset_manager.create_preset(
        name="Pinned MASO",
        text="MASO_BASE_URL=https://preset.example/v1",
        preset_id="maso-pinned-preset",
    )
    discover = AsyncMock(return_value=("http://discovered.example:8000", [], "flash-model"))
    monkeypatch.setattr(realtime_agent_module, "discover_maso_service", discover)
    monkeypatch.setattr(
        realtime_agent_module, "register_live_maso_model_variants", lambda *a, **k: None
    )
    monkeypatch.setattr(
        realtime_agent_module, "catalog_selection", lambda options, model, effort: (model, effort)
    )

    agent = await realtime_agent_module.resolve_realtime_agent(
        FeishuRealtimeEventConfig(
            provider="maso",
            model="flash-model",
            reasoning_effort="",
            env_preset="maso-pinned-preset",
        )
    )

    assert discover.await_args is not None
    assert (
        discover.await_args.args[0]["MASO_BASE_URL"] == "https://preset.example/v1"
    ), "discovery must see the preset env instead of an empty mapping"
    assert agent.env["MASO_BASE_URL"] == "https://preset.example/v1"
    assert agent.env["MASO_MODEL"] == "flash-model"
