"""Regression tests for the optional ``env_preset`` on the Feishu ``/ai`` config surface.

The ``/ai`` configuration gained a persisted launch env preset: it is validated on
write, survives unrelated partial PATCHes, degrades to "no preset" when a stored
preset no longer resolves, and is layered *under* an existing session env and the
provider model/effort env keys at launch time.

Every test keeps its state inside ``tmp_path``: the module-level
``env_preset_manager`` singleton is replaced with an empty manager so nothing
reads or writes the real ``~/.claude_hub/env_presets.json``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from claude_hub.api.routes.feishu_bot.ai_command import register_ai_command_routes
from claude_hub.services import env_preset_resolver as resolver_module
from claude_hub.services.env_preset_resolver import validate_env_preset_name
from claude_hub.services.env_presets import EnvPresetManager
from claude_hub.services.feishu_ai_command import FeishuAiCommandService
from claude_hub.services.feishu_ai_command_models import (
    FeishuAiCommandConfig,
    parse_ai_command,
    resolve_ai_command_agent_env,
)
from claude_hub.services.feishu_ai_poller import FeishuAiPoller
from claude_hub.services.feishu_bot import FeishuMessageDedupStore
from claude_hub.services.feishu_user_token_store import FeishuUserTokenStore
from claude_hub.services.local_storage import read_document, write_document

LOCAL_PROXY_ID = "local-proxy-7890"
LOCAL_PROXY_DISPLAY_NAME = "Local proxy :7890"
LOCAL_PROXY_HTTP_PROXY = "http://127.0.0.1:7890"
CUSTOM_PRESET_NAME = "regression-custom-preset"
CUSTOM_PRESET_ID = "custom-regression-preset"
UNKNOWN_PRESET = "missing-preset"


@pytest.fixture(autouse=True)
def env_presets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> EnvPresetManager:
    """Isolate the preset store and the preflight import probe from real state."""
    monkeypatch.setenv("CLAUDE_HUB_PATROL_MR_HOSTS", "git.example.invalid")
    manager = EnvPresetManager(path=tmp_path / "env_presets.json")
    monkeypatch.setattr(resolver_module, "env_preset_manager", manager)
    return manager


def _service(tmp_path: Path, *, state_path: Path | None = None) -> FeishuAiCommandService:
    """Build a ``/ai`` service whose every durable file lives under ``tmp_path``."""
    token_store = FeishuUserTokenStore(
        path=tmp_path / "secrets" / "feishu_user_tokens.json",
        key_path=tmp_path / "secrets" / "feishu_user_tokens.key",
    )
    token_store.save_oauth_token(
        open_id="ou_env_preset_owner",
        user_name="Env Preset Owner",
        app_id="cli_env_preset_app",
        access_token="u-env-preset-token",
        scope="im:message im:message.send_as_user",
    )
    return FeishuAiCommandService(
        state_path=state_path if state_path is not None else tmp_path / "ai_command.json",
        token_store=token_store,
        dedup_store=FeishuMessageDedupStore(tmp_path / "feishu_dedup.json"),
    )


def _state_document(tmp_path: Path) -> dict[str, Any]:
    document = read_document(tmp_path / "ai_command.json")
    assert isinstance(document, dict), "the /ai state document must be a JSON object"
    return document


def test_update_config_persists_env_preset_and_normalizes_display_name(tmp_path: Path) -> None:
    service = _service(tmp_path)

    saved = service.update_config({"env_preset": LOCAL_PROXY_ID})
    assert saved.env_preset == LOCAL_PROXY_ID, "update_config must return the saved preset id"
    assert saved.to_dict()["env_preset"] == LOCAL_PROXY_ID, "to_dict must expose the saved preset"

    reloaded = _service(tmp_path).get_config(auto_import_lark_cli=False)
    assert reloaded.env_preset == LOCAL_PROXY_ID, (
        "a fresh service must read the persisted env_preset from the state document, "
        f"got {reloaded.env_preset!r}"
    )
    assert reloaded.to_dict()["env_preset"] == LOCAL_PROXY_ID

    # A built-in display name is normalized to its stable id before persisting.
    renamed = service.update_config({"env_preset": LOCAL_PROXY_DISPLAY_NAME})
    assert renamed.env_preset == LOCAL_PROXY_ID, (
        "saving a built-in display name must normalize to its stable preset id, "
        f"got {renamed.env_preset!r}"
    )
    again = _service(tmp_path).get_config(auto_import_lark_cli=False)
    assert again.env_preset == LOCAL_PROXY_ID, "the normalized id must be what lands on disk"


def test_unknown_env_preset_is_rejected_and_previous_value_survives(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.update_config({"env_preset": LOCAL_PROXY_ID})

    with pytest.raises(ValueError) as excinfo:
        service.update_config({"env_preset": UNKNOWN_PRESET})
    assert "Invalid env_preset" in str(
        excinfo.value
    ), f"the rejection must name the offending field, got: {excinfo.value}"

    assert (
        service.get_config(auto_import_lark_cli=False).env_preset == LOCAL_PROXY_ID
    ), "a rejected write must not clear the in-memory view of the config"
    assert (
        _service(tmp_path).get_config(auto_import_lark_cli=False).env_preset == LOCAL_PROXY_ID
    ), "a rejected write must not touch the persisted env_preset"
    assert _state_document(tmp_path)["config"]["env_preset"] == LOCAL_PROXY_ID


def test_legacy_state_document_without_env_preset_key_loads_as_empty(tmp_path: Path) -> None:
    # Pre-feature on-disk shape: a JSON state document whose config has no
    # ``env_preset`` key at all.
    state_path = tmp_path / "ai_command.json"
    state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "config": {"enabled": True, "footer": "legacy /ai footer"},
                "watermarks": {},
                "recent_runs": [],
            }
        ),
        encoding="utf-8",
    )

    cfg = _service(tmp_path, state_path=state_path).get_config(auto_import_lark_cli=False)

    assert cfg.enabled is True, "the legacy document itself must still load"
    assert cfg.footer == "legacy /ai footer", "legacy config fields must be preserved"
    assert (
        cfg.env_preset == ""
    ), f"a config saved before env_preset existed must read as no preset, got {cfg.env_preset!r}"
    assert "env_preset" in cfg.to_dict(), "to_dict must expose env_preset for legacy documents"
    assert cfg.to_dict()["env_preset"] == ""


@pytest.mark.parametrize("partial_patch", [{"enabled": True}, {"footer": "patched footer"}])
def test_partial_patch_without_env_preset_keeps_saved_preset(
    tmp_path: Path, partial_patch: dict
) -> None:
    service = _service(tmp_path)
    service.update_config({"env_preset": LOCAL_PROXY_ID})

    updated = service.update_config(partial_patch)

    for key, value in partial_patch.items():
        assert getattr(updated, key) == value, f"the partial patch must still apply {key}"
    assert updated.env_preset == LOCAL_PROXY_ID, (
        f"patching {sorted(partial_patch)} must not drop the saved env_preset, "
        f"got {updated.env_preset!r}"
    )
    stored = _state_document(tmp_path)["config"]
    assert stored["env_preset"] == LOCAL_PROXY_ID, "the state document must keep the preset"
    for key, value in partial_patch.items():
        assert stored[key] == value


def test_unresolvable_stored_env_preset_degrades_to_empty(tmp_path: Path) -> None:
    # A preset deleted *after* it was saved must not break every config read.
    write_document(
        tmp_path / "ai_command.json",
        {
            "version": 1,
            "config": {"enabled": False, "footer": "kept footer", "env_preset": UNKNOWN_PRESET},
            "watermarks": {},
        },
    )

    cfg = _service(tmp_path).get_config(auto_import_lark_cli=False)

    assert (
        cfg.env_preset == ""
    ), f"an unresolvable stored preset must degrade to '', got {cfg.env_preset!r}"
    assert cfg.footer == "kept footer", "the rest of the stored config must still load"
    assert (
        FeishuAiCommandConfig.from_mapping(
            {"footer": "kept footer", "env_preset": UNKNOWN_PRESET}
        ).env_preset
        == ""
    )


def test_resolve_ai_command_agent_env_layers_preset_under_explicit_env(
    env_presets: EnvPresetManager,
) -> None:
    env_presets.create_preset(
        name=CUSTOM_PRESET_NAME,
        preset_id=CUSTOM_PRESET_ID,
        text="\n".join(
            ["HTTP_PROXY=http://preset-proxy:8080", "ANTHROPIC_MODEL=stale-preset-model"]
        ),
    )

    without_preset = resolve_ai_command_agent_env("claude", "claude-sonnet-4-5", "")
    assert (
        "HTTP_PROXY" not in without_preset
    ), "without env_preset the built-in preset variables must not appear"

    with_builtin = resolve_ai_command_agent_env(
        "claude", "claude-sonnet-4-5", "", env_preset=LOCAL_PROXY_ID
    )
    assert (
        with_builtin["HTTP_PROXY"] == LOCAL_PROXY_HTTP_PROXY
    ), f"{LOCAL_PROXY_ID} must contribute HTTP_PROXY, got {with_builtin.get('HTTP_PROXY')!r}"
    assert with_builtin["ANTHROPIC_MODEL"] == "claude-sonnet-4-5", (
        "the provider model env key must stay the requested model, "
        f"got {with_builtin.get('ANTHROPIC_MODEL')!r}"
    )

    # base_env (an existing session env) wins over the preset layer.
    layered_base = resolve_ai_command_agent_env(
        "claude",
        "claude-sonnet-4-5",
        "",
        base_env={"HTTPS_PROXY": "http://explicit-proxy:3128", "ONLY_IN_BASE": "1"},
        env_preset=LOCAL_PROXY_ID,
    )
    assert (
        layered_base["HTTPS_PROXY"] == "http://explicit-proxy:3128"
    ), f"an explicit base_env override must win over the preset, got {layered_base.get('HTTPS_PROXY')!r}"
    assert (
        layered_base["HTTP_PROXY"] == LOCAL_PROXY_HTTP_PROXY
    ), "non-overridden preset keys must survive the base_env layer"
    assert layered_base["ONLY_IN_BASE"] == "1"
    assert layered_base["ANTHROPIC_MODEL"] == "claude-sonnet-4-5"

    # A custom preset named by its display name is resolved too, and the
    # provider model key still wins over the stale preset value.
    layered_custom = resolve_ai_command_agent_env(
        "claude",
        "claude-opus-4",
        "",
        base_env={"HTTP_PROXY": "http://explicit-proxy:3128"},
        env_preset=CUSTOM_PRESET_NAME,
    )
    assert layered_custom["HTTP_PROXY"] == "http://explicit-proxy:3128", (
        "base_env must win over a custom preset value, " f"got {layered_custom.get('HTTP_PROXY')!r}"
    )
    assert layered_custom["ANTHROPIC_MODEL"] == "claude-opus-4", (
        "the requested model must override a preset-supplied ANTHROPIC_MODEL, "
        f"got {layered_custom.get('ANTHROPIC_MODEL')!r}"
    )


def test_parse_ai_command_carries_default_env_preset_into_effective_env() -> None:
    parsed = parse_ai_command(
        "/ai --provider claude --model claude-sonnet-4-5 review the diff",
        default_env_preset=LOCAL_PROXY_ID,
    )
    assert parsed is not None, "a well-formed /ai command must parse"
    assert (
        parsed.env_preset == LOCAL_PROXY_ID
    ), f"ParsedAiCommand.env_preset must carry the config default, got {parsed.env_preset!r}"
    assert parsed.effective_env["HTTP_PROXY"] == LOCAL_PROXY_HTTP_PROXY, (
        "effective_env must include the preset variables, " f"got {sorted(parsed.effective_env)}"
    )
    assert parsed.effective_env["ANTHROPIC_MODEL"] == "claude-sonnet-4-5"

    # A stored built-in display name is normalized while parsing.
    from_display_name = parse_ai_command("/ai review", default_env_preset=LOCAL_PROXY_DISPLAY_NAME)
    assert from_display_name is not None
    assert from_display_name.env_preset == LOCAL_PROXY_ID, (
        "a stored built-in display name must normalize to its stable id, "
        f"got {from_display_name.env_preset!r}"
    )

    without_preset = parse_ai_command("/ai review")
    assert without_preset is not None
    assert without_preset.env_preset == "", "an unset config must parse as no preset"
    assert (
        "HTTP_PROXY" not in without_preset.effective_env
    ), "no preset means no preset variables in effective_env"


def test_ai_command_route_accepts_and_rejects_env_preset(tmp_path: Path) -> None:
    service = _service(tmp_path)
    poller = FeishuAiPoller(service)
    app = FastAPI()
    router = APIRouter(prefix="/api/feishu/bot")
    register_ai_command_routes(
        router,
        require_hub_user=lambda: object(),
        service_getter=lambda: service,
        poller_getter=lambda: poller,
    )
    app.include_router(router)
    client = TestClient(app)

    saved = client.put("/api/feishu/bot/ai-command", json={"env_preset": LOCAL_PROXY_ID})
    assert saved.status_code == 200, f"a known preset must be accepted: {saved.text}"
    assert (
        saved.json()["config"]["env_preset"] == LOCAL_PROXY_ID
    ), f"the PUT response must echo the preset, got {saved.json()['config'].get('env_preset')!r}"
    reloaded = client.get("/api/feishu/bot/ai-command")
    assert reloaded.status_code == 200
    assert (
        reloaded.json()["config"]["env_preset"] == LOCAL_PROXY_ID
    ), "GET must report the persisted preset"

    rejected = client.patch("/api/feishu/bot/ai-command", json={"env_preset": UNKNOWN_PRESET})
    assert (
        rejected.status_code == 400
    ), f"an unknown preset must be rejected with 400, got {rejected.status_code}: {rejected.text}"
    detail = rejected.json()["detail"]
    assert (
        detail["code"] == "invalid_ai_command_config"
    ), f"the 400 must carry the ai-command config error code, got {detail!r}"
    assert (
        "env_preset" in detail["message"]
    ), f"the 400 message must name env_preset, got {detail['message']!r}"
    assert (
        client.get("/api/feishu/bot/ai-command").json()["config"]["env_preset"] == LOCAL_PROXY_ID
    ), "a rejected write must leave the stored preset untouched"


def test_validate_env_preset_name_contract() -> None:
    assert validate_env_preset_name("") == "", "blank clears the selection"
    assert validate_env_preset_name("   ") == "", "whitespace-only clears the selection"
    assert validate_env_preset_name(None) == "", "None clears the selection"
    assert validate_env_preset_name(LOCAL_PROXY_ID) == LOCAL_PROXY_ID
    assert (
        validate_env_preset_name(f"  {LOCAL_PROXY_DISPLAY_NAME}  ") == LOCAL_PROXY_ID
    ), "surrounding whitespace and a display name must still resolve to the stable id"
    with pytest.raises(ValueError):
        validate_env_preset_name(UNKNOWN_PRESET)


def test_dry_run_never_exposes_preset_values_and_survives_a_deleted_preset(
    tmp_path: Path, env_presets: EnvPresetManager
) -> None:
    """A dry run must name the preset and its keys, never print its values.

    ``effective_env`` holds the resolved preset variables, which may be
    credentials. Serializing it verbatim leaked them to the API caller, and
    re-resolving the preset there crashed once the preset was deleted.
    """
    secret_value = "sk-dry-run-must-not-leak-this"
    preset_id = "secret-endpoint-preset"
    env_presets.create_preset(
        name="Secret endpoint",
        text=f"ANTHROPIC_AUTH_TOKEN={secret_value}\nANTHROPIC_BASE_URL=https://secret.example/v1",
        preset_id=preset_id,
    )
    service = _service(tmp_path)
    service.update_config({"enabled": True, "env_preset": preset_id})
    poller = FeishuAiPoller(service)
    app = FastAPI()
    router = APIRouter(prefix="/api/feishu/bot")
    register_ai_command_routes(
        router,
        require_hub_user=lambda: object(),
        service_getter=lambda: service,
        poller_getter=lambda: poller,
    )
    app.include_router(router)
    client = TestClient(app)

    response = client.post("/api/feishu/bot/ai-command/dry-run", json={"text": "/ai say hi"})
    assert response.status_code == 200, response.text
    assert secret_value not in response.text, "the dry run must not print preset values"
    assert "secret.example" not in response.text, "the dry run must not print preset endpoints"
    dry_run = response.json()["dry_run"]
    assert dry_run["env_preset"] == preset_id
    assert "ANTHROPIC_AUTH_TOKEN" in dry_run["effective_env_keys"]
    assert "effective_env" not in dry_run, "only key names may be serialized"

    # The preset disappears between the turn and its recorded result: serializing
    # must still work instead of raising EnvPresetNotFoundError.
    env_presets.delete_preset(preset_id)
    assert env_presets.get_preset(preset_id) is None
    second = client.post("/api/feishu/bot/ai-command/dry-run", json={"text": "/ai say hi"})
    assert second.status_code == 200, second.text
    assert secret_value not in second.text
