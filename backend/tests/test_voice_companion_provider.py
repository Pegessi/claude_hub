"""Tests for companion provider/model preferences, low-latency thinking disable, and live switching."""

from __future__ import annotations

import json
import stat
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from claude_hub.api import voice as voice_api
from claude_hub.models import User
from claude_hub.services import env_preset_resolver
from claude_hub.services.env_presets import EnvPresetManager
from claude_hub.services.voice import (
    SUPER_RELAY_FAST_MODEL,
    ActivitySnapshot,
    CompanionLLMSelection,
    LLMEndpoint,
    VoiceLLMError,
    VoicePreferencesStore,
    VoiceSettings,
    list_companion_providers,
    normalize_model_name,
    resolve_endpoint,
    stream_reply,
)
from tests.test_voice_mode import FakeBridge, FakeEngine, _has, _receive_until, _ticket


def _write_launch_env(home: Path, tab_id: str, env: dict[str, str]) -> None:
    (home / "launch_env").mkdir(parents=True, exist_ok=True)
    (home / "launch_env" / f"{tab_id}.settings.json").write_text(
        json.dumps({"env": env}), encoding="utf-8"
    )


def _sse(*items: dict) -> str:
    return "".join(f"data: {json.dumps(item)}\n\n" for item in items) + "data: [DONE]\n\n"


def _anthropic_ok_sse(text: str = "收到。") -> str:
    return _sse(
        {"type": "message_start"},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"},
    )


def _openai_ok_sse(text: str = "ok") -> str:
    return _sse({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]})


def _install_presets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> EnvPresetManager:
    manager = EnvPresetManager(path=tmp_path / "env_presets.json")
    manager.create_preset(
        name="day1",
        text="\n".join(
            [
                "export ANTHROPIC_BASE_URL=https://relay.example.invalid",
                "export ANTHROPIC_AUTH_TOKEN=sr-secret-token-xyz",
                "export ANTHROPIC_MODEL=ark/seed-evolving",
            ]
        ),
        preset_id="custom-day1",
    )
    manager.create_preset(
        name="dpsk",
        text="\n".join(
            [
                "OPENAI_BASE_URL=https://api.deepseek.com/v1",
                "OPENAI_API_KEY=dpsk-secret-key-abc",
                "OPENAI_MODEL=deepseek-chat",
            ]
        ),
        preset_id="custom-dpsk",
    )
    manager.create_preset(
        name="relay-nomodel",
        text="\n".join(
            [
                "ANTHROPIC_BASE_URL=https://relay.example.invalid",
                "ANTHROPIC_AUTH_TOKEN=sr-nomodel-secret",
            ]
        ),
        preset_id="custom-relay-nomodel",
    )
    manager.create_preset(
        name="proxy-only",
        text="HTTPS_PROXY=http://127.0.0.1:7890",
        preset_id="custom-proxy-only",
    )
    monkeypatch.setattr(env_preset_resolver, "env_preset_manager", manager)
    return manager


# ---- preferences store & model validation -----------------------------------


def test_preferences_store_atomic_permissions_and_bounded_tabs(tmp_path: Path) -> None:
    store = VoicePreferencesStore(tmp_path)
    assert store.load().default_companion is None

    default_sel = CompanionLLMSelection(
        source="preset", preset="day1", model=SUPER_RELAY_FAST_MODEL
    )
    store.update(default_sel, set_default=True)
    assert store.path.exists()
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert not list(store.root.glob("*.tmp"))

    for idx in range(270):
        store.update(
            CompanionLLMSelection(source="preset", preset="dpsk", model=f"m-{idx}"),
            tab_id=f"tab-{idx}",
        )

    reloaded = VoicePreferencesStore(tmp_path).load()
    assert reloaded.default_companion == default_sel
    assert len(reloaded.tab_companion) == 256
    assert "tab-0" not in reloaded.tab_companion
    assert reloaded.tab_companion["tab-269"].model == "m-269"

    # Clearing tab override falls back to global default.
    store.update(CompanionLLMSelection(source="default"), tab_id="tab-269")
    after_clear = store.load()
    assert "tab-269" not in after_clear.tab_companion
    assert after_clear.selection_with_scope("tab-269") == (default_sel, "default")


@pytest.mark.parametrize(
    "bad_model",
    [
        "has space",
        "bad\nline",
        "bad\x00null",
        "bad\x7fdel",
        "x" * 161,
    ],
)
def test_model_validation_rejects_whitespace_control_and_overlong_names(bad_model: str) -> None:
    with pytest.raises(ValueError, match="printable non-whitespace"):
        normalize_model_name(bad_model)
    with pytest.raises(ValueError):
        CompanionLLMSelection(source="tab", model=bad_model)


def test_preset_source_requires_preset_and_corrupt_file_degrades_safely(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Preset is required"):
        CompanionLLMSelection(source="preset", preset="   ")

    store = VoicePreferencesStore(tmp_path)
    store.root.mkdir(parents=True)
    store.path.write_text("{not-json", encoding="utf-8")
    loaded = store.load()
    assert loaded.default_companion is None and loaded.tab_companion == {}


# ---- stream_reply disable_thinking & HTTP 400 retry -------------------------


async def test_stream_reply_anthropic_disables_thinking_and_retries_once_on_400() -> None:
    requests_seen: list[dict] = []

    def strict_gateway(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests_seen.append(body)
        if "thinking" in body:
            return httpx.Response(400, json={"error": {"message": "Unknown parameter: 'thinking'"}})
        return httpx.Response(200, text=_anthropic_ok_sse("低延迟回复。"))

    endpoint = LLMEndpoint(
        "anthropic",
        "https://relay.example.invalid",
        "tok",
        SUPER_RELAY_FAST_MODEL,
        "preset:custom-day1",
        bearer=True,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(strict_gateway)) as client:
        chunks = [
            chunk
            async for chunk in stream_reply(
                endpoint,
                "sys",
                [{"role": "user", "content": "你好"}],
                max_tokens=128,
                timeout=5,
                client=client,
            )
        ]
    assert chunks == ["低延迟回复。"]
    assert len(requests_seen) == 2
    assert requests_seen[0]["thinking"] == {"type": "disabled"}
    assert requests_seen[0]["reasoning_effort"] == "none"
    assert "thinking" not in requests_seen[1]
    assert "reasoning_effort" not in requests_seen[1]


async def test_stream_reply_disable_thinking_false_omits_parameter() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, text=_anthropic_ok_sse("ok"))

    endpoint = LLMEndpoint("anthropic", "https://relay.example.invalid", "tok", "fast", "test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chunks = [
            chunk
            async for chunk in stream_reply(
                endpoint,
                "sys",
                [{"role": "user", "content": "hi"}],
                max_tokens=64,
                timeout=5,
                client=client,
                disable_thinking=False,
            )
        ]
    assert chunks == ["ok"]
    assert len(seen) == 1 and "thinking" not in seen[0]


async def test_stream_reply_openai_sets_reasoning_effort_on_reasoning_models_and_retries_400() -> (
    None
):
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        if body["model"] == "deepseek-reasoner" and "reasoning_effort" in body:
            return httpx.Response(
                400, text='{"error":{"message":"Unrecognized request argument: reasoning_effort"}}'
            )
        return httpx.Response(200, text=_openai_ok_sse("done"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        seed_ep = LLMEndpoint(
            "openai", "https://relay.example.invalid/v1", "k", SUPER_RELAY_FAST_MODEL, "test"
        )
        assert [
            c
            async for c in stream_reply(
                seed_ep,
                "sys",
                [{"role": "user", "content": "hi"}],
                max_tokens=64,
                timeout=5,
                client=client,
            )
        ] == ["done"]
        assert calls[-1]["reasoning_effort"] == "none"

        plain_ep = LLMEndpoint("openai", "https://api.openai.com/v1", "k", "gpt-4o-mini", "test")
        assert [
            c
            async for c in stream_reply(
                plain_ep,
                "sys",
                [{"role": "user", "content": "hi"}],
                max_tokens=64,
                timeout=5,
                client=client,
            )
        ] == ["done"]
        assert "reasoning_effort" not in calls[-1]

        strict_ep = LLMEndpoint(
            "openai", "https://api.deepseek.com/v1", "k", "deepseek-reasoner", "test"
        )
        before = len(calls)
        assert [
            c
            async for c in stream_reply(
                strict_ep,
                "sys",
                [{"role": "user", "content": "hi"}],
                max_tokens=64,
                timeout=5,
                client=client,
            )
        ] == ["done"]
        assert len(calls) - before == 2
        assert calls[-2]["reasoning_effort"] == "none"
        assert "reasoning_effort" not in calls[-1]


async def test_stream_reply_does_not_retry_unrelated_400_or_auth_errors() -> None:
    attempts = 0

    def bad_context(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(400, text='{"error":{"message":"context_length_exceeded"}}')

    endpoint = LLMEndpoint("anthropic", "https://relay.example.invalid", "k", "fast", "test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_context)) as client:
        with pytest.raises(VoiceLLMError, match="HTTP 400"):
            _ = [
                c
                async for c in stream_reply(
                    endpoint,
                    "sys",
                    [{"role": "user", "content": "hi"}],
                    max_tokens=64,
                    timeout=5,
                    client=client,
                )
            ]
    assert attempts == 1


# ---- endpoint precedence & provider catalog ---------------------------------


def test_resolve_endpoint_precedence_and_provider_catalog_hides_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    _install_presets(tmp_path, monkeypatch)
    _write_launch_env(
        tmp_path,
        "tab-1",
        {
            "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
            "ANTHROPIC_AUTH_TOKEN": "tab-secret-token-999",
            "ANTHROPIC_MODEL": "claude-sonnet-4-5",
        },
    )
    settings = VoiceSettings(_env_file=None)

    # 1. No saved preference -> falls back to tab launch env
    initial = resolve_endpoint(settings, tmp_path, "tab-1")
    assert (initial.protocol, initial.model, initial.source) == (
        "anthropic",
        "claude-sonnet-4-5",
        "Chat launch env",
    )

    # 2. Global default preset (Super Relay without model defaults to SUPER_RELAY_FAST_MODEL)
    store = VoicePreferencesStore(tmp_path)
    store.update(
        CompanionLLMSelection(source="preset", preset="relay-nomodel"),
        set_default=True,
    )
    from_default = resolve_endpoint(settings, tmp_path, "tab-1")
    assert (
        from_default.protocol,
        from_default.model,
        from_default.source,
        from_default.bearer,
    ) == (
        "anthropic",
        SUPER_RELAY_FAST_MODEL,
        "preset:custom-relay-nomodel",
        True,
    )

    # 3. Per-tab override (OpenAI-compatible DeepSeek preset + custom fast model) beats global default
    store.update(
        CompanionLLMSelection(source="preset", preset="dpsk", model="deepseek-flash"),
        tab_id="tab-1",
    )
    from_tab_override = resolve_endpoint(settings, tmp_path, "tab-1")
    assert (
        from_tab_override.protocol,
        from_tab_override.model,
        from_tab_override.source,
    ) == ("openai", "deepseek-flash", "preset:custom-dpsk")
    # Another tab still gets global default!
    other_tab = resolve_endpoint(settings, tmp_path, "tab-2")
    assert other_tab.model == SUPER_RELAY_FAST_MODEL

    # 4. Explicit selection argument overrides stored preferences
    explicit = resolve_endpoint(
        settings,
        tmp_path,
        "tab-1",
        CompanionLLMSelection(source="tab", model="claude-haiku-4-5"),
    )
    assert (explicit.source, explicit.model) == ("Chat launch env", "claude-haiku-4-5")

    # 5. Provider catalog lists usable sources with curated fast models and ZERO secrets
    providers = list_companion_providers(settings, tmp_path, "tab-1")
    by_id = {p["id"]: p for p in providers}
    assert "tab" in by_id
    assert "preset:custom-day1" in by_id
    assert "preset:custom-dpsk" in by_id
    assert "preset:custom-proxy-only" not in by_id

    day1_models = [m["id"] for m in by_id["preset:custom-day1"]["suggested_models"]]
    assert day1_models[:3] == [
        SUPER_RELAY_FAST_MODEL,
        "openai/qwen3.8-27b",
        "ark/seed-evolving",
    ]
    assert "Fast" in by_id["preset:custom-day1"]["suggested_models"][0]["label"]

    dpsk_models = [m["id"] for m in by_id["preset:custom-dpsk"]["suggested_models"]]
    assert dpsk_models[:2] == ["deepseek-flash", "deepseek-chat"]

    anth_models = [m["id"] for m in by_id["tab"]["suggested_models"]]
    assert anth_models[0] == "claude-haiku-4-5"
    assert "claude-sonnet-4-5" in anth_models

    serialized = json.dumps(providers)
    for secret in (
        "sr-secret-token-xyz",
        "dpsk-secret-key-abc",
        "sr-nomodel-secret",
        "tab-secret-token-999",
    ):
        assert secret not in serialized


# ---- REST + live WebSocket switching ----------------------------------------


@pytest.fixture
def companion_provider_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    _install_presets(tmp_path, monkeypatch)
    _write_launch_env(
        tmp_path,
        "tab",
        {
            "ANTHROPIC_BASE_URL": "https://relay.example.invalid",
            "ANTHROPIC_AUTH_TOKEN": "tab-launch-secret",
            "ANTHROPIC_MODEL": "ark/seed-evolving",
        },
    )
    _write_launch_env(
        tmp_path,
        "t2",
        {
            "ANTHROPIC_BASE_URL": "https://relay.example.invalid",
            "ANTHROPIC_AUTH_TOKEN": "t2-launch-secret",
            "ANTHROPIC_MODEL": "ark/seed-evolving",
        },
    )
    engine = FakeEngine()
    bridge = FakeBridge()
    bridge.snapshots = [ActivitySnapshot("Worker idle", running=False)]
    used_endpoints: list[LLMEndpoint] = []

    monkeypatch.setattr(voice_api, "get_speech_engine", lambda settings: engine)
    monkeypatch.setattr(voice_api, "get_voice_settings", lambda: VoiceSettings(_env_file=None))
    monkeypatch.setattr(voice_api, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(voice_api, "_is_dot", lambda tab_id: tab_id == "dot")
    monkeypatch.setattr(voice_api, "_tickets", {})
    monkeypatch.setattr(voice_api, "_connections", {})
    monkeypatch.setattr(voice_api, "_companion_endpoints", {})
    monkeypatch.setattr(voice_api, "HubChatBridge", lambda user: bridge)
    monkeypatch.setattr(
        voice_api.ttyd_manager,
        "get_tab",
        lambda tab_id: SimpleNamespace(created_at=datetime(2026, 12, 3, tzinfo=timezone.utc)),
    )

    def require_tab(tab_id: str) -> str:
        if tab_id not in {"tab", "t2", "dot"}:
            raise HTTPException(404, "Chat tab not found")
        return f"incarnation-{tab_id}"

    monkeypatch.setattr(voice_api, "_require_tab", require_tab)

    async def fake_stream_reply(endpoint: LLMEndpoint, system: str, messages: list[dict], **kwargs):
        used_endpoints.append(endpoint)
        yield f"来自 {endpoint.model} 的回复。"

    monkeypatch.setattr(voice_api, "stream_reply", fake_stream_reply)

    app = FastAPI()
    app.include_router(voice_api.router)
    app.dependency_overrides[voice_api.get_current_user] = lambda: User(
        open_id="local", name="Local", email="l@x"
    )
    with TestClient(app) as client:
        yield client, used_endpoints


def test_rest_status_and_put_companion_llm_manage_global_and_tab_scope(
    companion_provider_app,
) -> None:
    client, _ = companion_provider_app

    status = client.get("/api/voice/status", params={"tab_id": "tab"}).json()
    assert status["companion_llm"]["scope"] == "env"
    assert status["companion_llm"]["resolved"] == {
        "protocol": "anthropic",
        "model": "ark/seed-evolving",
        "source": "Chat launch env",
    }
    assert any(p["id"] == "preset:custom-day1" for p in status["companion_llm"]["providers"])
    assert "sr-secret-token-xyz" not in json.dumps(status)

    # Set global default via PUT
    put_default = client.put(
        "/api/voice/companion-llm",
        json={
            "tab_id": "tab",
            "source": "preset",
            "preset": "day1",
            "model": SUPER_RELAY_FAST_MODEL,
            "set_default": True,
            "clear_tab_override": True,
        },
    )
    assert put_default.status_code == 200
    body = put_default.json()
    assert body["llm"]["model"] == SUPER_RELAY_FAST_MODEL
    assert body["companion_llm"]["scope"] == "default"
    assert body["companion_llm"]["default_selection"] == {
        "source": "preset",
        "preset": "day1",
        "model": SUPER_RELAY_FAST_MODEL,
    }

    # New Chat tab inherits global default automatically
    t2_status = client.get("/api/voice/status", params={"tab_id": "t2"}).json()
    assert t2_status["llm"]["model"] == SUPER_RELAY_FAST_MODEL
    assert t2_status["companion_llm"]["scope"] == "default"

    # Per-tab override on t2 leaves tab on global default
    put_t2 = client.put(
        "/api/voice/companion-llm",
        json={
            "tab_id": "t2",
            "source": "preset",
            "preset": "dpsk",
            "model": "deepseek-flash",
        },
    )
    assert put_t2.status_code == 200
    assert put_t2.json()["companion_llm"]["scope"] == "tab"
    assert put_t2.json()["llm"] == {
        "protocol": "openai",
        "model": "deepseek-flash",
        "source": "preset:custom-dpsk",
    }
    assert client.get("/api/voice/status", params={"tab_id": "tab"}).json()["llm"]["model"] == (
        SUPER_RELAY_FAST_MODEL
    )

    # Reset t2 override back to global default
    reset_t2 = client.put(
        "/api/voice/companion-llm",
        json={"tab_id": "t2", "source": "default", "clear_tab_override": True},
    )
    assert reset_t2.status_code == 200
    assert reset_t2.json()["companion_llm"]["scope"] == "default"
    assert reset_t2.json()["llm"]["model"] == SUPER_RELAY_FAST_MODEL

    # Dot tab also supports Companion status and per-tab/global LLM selection
    dot_status = client.get("/api/voice/status", params={"tab_id": "dot"}).json()
    assert dot_status["is_dot"] is True
    assert dot_status["modes"] == ["direct", "companion"]
    assert dot_status["llm"]["model"] == SUPER_RELAY_FAST_MODEL
    assert dot_status["companion_llm"]["scope"] == "default"

    put_dot = client.put(
        "/api/voice/companion-llm",
        json={"tab_id": "dot", "source": "preset", "preset": "dpsk", "model": "deepseek-flash"},
    )
    assert put_dot.status_code == 200
    assert put_dot.json()["companion_llm"]["scope"] == "tab"
    assert put_dot.json()["llm"] == {
        "protocol": "openai",
        "model": "deepseek-flash",
        "source": "preset:custom-dpsk",
    }

    # Rejects unusable preset and invalid custom model
    assert (
        client.put(
            "/api/voice/companion-llm",
            json={"tab_id": "tab", "source": "preset", "preset": "custom-proxy-only"},
        ).status_code
        == 400
    )
    assert (
        client.put(
            "/api/voice/companion-llm",
            json={"tab_id": "tab", "source": "tab", "model": "invalid model name"},
        ).status_code
        == 400
    )


def test_websocket_switches_companion_llm_in_place_without_losing_history(
    companion_provider_app,
) -> None:
    client, used_endpoints = companion_provider_app

    with client.websocket_connect(
        f"/api/voice/tabs/tab/ws?ticket={_ticket(client, mode='companion')}"
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["llm"]["model"] == "ark/seed-evolving"
        assert ready["companion_llm"]["scope"] == "env"
        assert ws.receive_json() == {"type": "history", "lines": []}

        # First turn uses initial model
        ws.send_json({"type": "text", "text": "记住暗号是海豚", "call_id": "turn-1"})
        first_seen = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "reply"
        )
        assert _has(first_seen, "reply", text="来自 ark/seed-evolving 的回复。")
        _receive_until(
            ws,
            lambda item: isinstance(item, dict)
            and item.get("type") == "state"
            and item.get("state") == "listening",
        )

        # Invalid switch emits non-fatal error without dropping the socket
        ws.send_json({"type": "companion_llm", "source": "preset", "preset": "custom-proxy-only"})
        err_seen = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "error"
        )
        assert not err_seen[-1].get("fatal")

        # Live switch to Super Relay fast model + set as global default
        ws.send_json(
            {
                "type": "companion_llm",
                "source": "preset",
                "preset": "custom-day1",
                "model": SUPER_RELAY_FAST_MODEL,
                "set_default": True,
                "clear_tab_override": True,
            }
        )
        switched = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "companion_llm"
        )[-1]
        assert switched["llm"] == {
            "protocol": "anthropic",
            "model": SUPER_RELAY_FAST_MODEL,
            "source": "preset:custom-day1",
        }
        assert switched["companion_llm"]["scope"] == "default"

        # Second turn on the SAME WebSocket immediately uses the new model
        ws.send_json({"type": "text", "text": "刚才的暗号是什么？", "call_id": "turn-2"})
        second_seen = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "reply"
        )
        second_reply = next(
            item["text"]
            for item in second_seen
            if isinstance(item, dict) and item.get("type") == "reply"
        )
        assert "fast-reasoning" in second_reply
        _receive_until(
            ws,
            lambda item: isinstance(item, dict)
            and item.get("type") == "state"
            and item.get("state") == "listening",
        )

    assert [ep.model for ep in used_endpoints] == ["ark/seed-evolving", SUPER_RELAY_FAST_MODEL]

    # Reopening Companion confirms both history and switched default persisted
    with client.websocket_connect(
        f"/api/voice/tabs/tab/ws?ticket={_ticket(client, mode='companion')}"
    ) as ws:
        ready_again = ws.receive_json()
        assert ready_again["llm"]["model"] == SUPER_RELAY_FAST_MODEL
        history = ws.receive_json()
        assert {"role": "user", "text": "记住暗号是海豚"} in history["lines"]
        assert {"role": "user", "text": "刚才的暗号是什么？"} in history["lines"]

    # Dot tab can also open Companion WebSocket and switch companion_llm live
    with client.websocket_connect(
        f"/api/voice/tabs/dot/ws?ticket={_ticket(client, 'dot', mode='companion')}"
    ) as ws:
        ready_dot = ws.receive_json()
        assert ready_dot["mode"] == "companion"
        assert ready_dot["llm"]["model"] == SUPER_RELAY_FAST_MODEL
        assert ws.receive_json() == {"type": "history", "lines": []}
        ws.send_json(
            {
                "type": "companion_llm",
                "source": "preset",
                "preset": "custom-dpsk",
                "model": "deepseek-flash",
            }
        )
        switched_dot = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "companion_llm"
        )[-1]
        assert switched_dot["llm"] == {
            "protocol": "openai",
            "model": "deepseek-flash",
            "source": "preset:custom-dpsk",
        }
        assert switched_dot["companion_llm"]["scope"] == "tab"


async def test_stream_reply_fast_retries_pre_token_read_timeout_on_fresh_connection() -> None:
    calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.headers))
        if len(calls) == 1:
            raise httpx.ReadTimeout("upstream blackhole before headers")
        sse = (
            'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"晚上好！"}}\n\n'
            'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
            'data: {"type":"message_stop"}\n\n'
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse.encode()
        )

    ep = LLMEndpoint(
        "anthropic",
        "https://relay.example.invalid",
        "secret",
        SUPER_RELAY_FAST_MODEL,
        "preset:day1",
        bearer=True,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        chunks = [
            c
            async for c in stream_reply(
                ep,
                "sys",
                [{"role": "user", "content": "晚上好呀。"}],
                max_tokens=100,
                timeout=45.0,
                client=http,
            )
        ]
    assert "".join(chunks) == "晚上好！"
    assert len(calls) == 2
    assert calls[1].get("connection") == "close"


async def test_compaction_stream_reply_uses_non_aggressive_read_timeout_without_retry_storm(
    companion_provider_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.voice.companion import COMPACTION_PROMPT

    read_timeouts: list[float] = []
    attempts = 0

    def slow_prefill_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        read_timeouts.append(float(request.extensions["timeout"]["read"]))
        body = json.loads(request.content)
        assert body["thinking"] == {"type": "disabled"}
        return httpx.Response(200, text=_anthropic_ok_sse("Compacted summary."))

    ep = LLMEndpoint(
        "anthropic",
        "https://relay.example.invalid",
        "secret",
        SUPER_RELAY_FAST_MODEL,
        "preset:day1",
        bearer=True,
    )
    large_payload = [{"role": "user", "content": "journal entry " * 2000}]
    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_prefill_handler)) as http:
        chunks = [
            c
            async for c in stream_reply(
                ep,
                COMPACTION_PROMPT,
                large_payload,
                max_tokens=2048,
                timeout=30.0,
                client=http,
                interactive=False,
            )
        ]
    assert "".join(chunks) == "Compacted summary."
    assert attempts == 1
    assert read_timeouts == [30.0]

    # When a non-interactive compaction call times out, it fails once instead of 4x retry storm.
    timeout_attempts = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_attempts
        timeout_attempts += 1
        raise httpx.ReadTimeout("24KB prefill timed out")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as http:
        with pytest.raises(VoiceLLMError, match="ReadTimeout"):
            _ = [
                c
                async for c in stream_reply(
                    ep,
                    COMPACTION_PROMPT,
                    large_payload,
                    max_tokens=2048,
                    timeout=30.0,
                    client=http,
                    interactive=False,
                )
            ]
    assert timeout_attempts == 1

    # Verify voice_websocket passes interactive=False and >=30s timeout to summarize.
    client, _ = companion_provider_app
    seen_summarize_kwargs: list[dict] = []
    original_companion = voice_api.VoiceCompanion

    def seeded_companion(*args, **kwargs):
        comp = original_companion(*args, **kwargs, compact_after_chars=600)
        for index in range(10):
            comp.history.append("user", f"history {index}: " + ("x" * 80))
        return comp

    async def spy_stream_reply(endpoint: LLMEndpoint, system: str, messages: list[dict], **kwargs):
        if system == COMPACTION_PROMPT:
            seen_summarize_kwargs.append(kwargs)
            yield "Compacted memory."
        else:
            yield "Live reply."

    monkeypatch.setattr(voice_api, "VoiceCompanion", seeded_companion)
    monkeypatch.setattr(voice_api, "stream_reply", spy_stream_reply)

    with client.websocket_connect(
        f"/api/voice/tabs/tab/ws?ticket={_ticket(client, mode='companion')}"
    ) as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "text", "text": "晚上好", "call_id": "comp-check"})
        _receive_until(ws, lambda item: isinstance(item, dict) and item.get("type") == "reply")
        _receive_until(
            ws,
            lambda item: isinstance(item, dict)
            and item.get("type") == "state"
            and item.get("state") == "listening",
        )
    assert len(seen_summarize_kwargs) >= 1
    assert all(kw.get("interactive") is False for kw in seen_summarize_kwargs)
    assert all(kw.get("timeout", 0) >= 30.0 for kw in seen_summarize_kwargs)
    assert all(kw.get("max_tokens", 0) >= 2048 for kw in seen_summarize_kwargs)


IPV6_NO_PROXY = "localhost,127.0.0.1,::1,fe80::/10,fd00::/8"
TEST_PROXY_URL = "http://127.0.0.1:9"


def _apply_ipv6_no_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "http_proxy",
        "HTTP_PROXY",
        "https_proxy",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
        "no_proxy",
        "NO_PROXY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("http_proxy", TEST_PROXY_URL)
    monkeypatch.setenv("https_proxy", TEST_PROXY_URL)
    monkeypatch.setenv("no_proxy", IPV6_NO_PROXY)


def test_websocket_direct_and_companion_open_and_switch_endpoints_under_ipv6_no_proxy(
    companion_provider_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services import proxy_rules
    from tests.test_proxy_rules import resolved_proxy

    _apply_ipv6_no_proxy_env(monkeypatch)
    with pytest.raises(httpx.InvalidURL, match="Invalid port: ':'"):
        httpx.AsyncClient()

    client, _ = companion_provider_app
    created_clients: list[tuple[str, httpx.AsyncClient]] = []
    real_factory = proxy_rules.create_async_client

    def recording_factory(api_base_url: str, **kwargs):
        built = real_factory(api_base_url, **kwargs)
        created_clients.append((api_base_url, built))
        return built

    monkeypatch.setattr(voice_api, "create_async_client", recording_factory)

    observed_calls: list[tuple[str, str | None, bool]] = []

    async def inspect_stream_reply(
        endpoint: LLMEndpoint, system: str, messages: list[dict], **kwargs
    ):
        http_client = kwargs.get("client")
        assert isinstance(http_client, httpx.AsyncClient)
        observed_calls.append(
            (
                endpoint.base_url,
                resolved_proxy(http_client, endpoint.base_url),
                bool(http_client.trust_env),
            )
        )
        yield f"来自 {endpoint.base_url} 的回复。"

    monkeypatch.setattr(voice_api, "stream_reply", inspect_stream_reply)

    # (a.1) Direct mode WebSocket opens and emits ready under IPv6 NO_PROXY.
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={_ticket(client)}") as ws:
        ready_direct = ws.receive_json()
        assert ready_direct["type"] == "ready"
        assert ready_direct["mode"] == "direct"

    # (a.2) Companion mode WebSocket opens, emits ready, and switches active_endpoint[0]
    # mid-session between external HTTPS (proxied + SSL_CERT_FILE trust_env) and local
    # loopback IPv4/IPv6 URLs (direct, proxy bypassed).
    with client.websocket_connect(
        f"/api/voice/tabs/tab/ws?ticket={_ticket(client, mode='companion')}"
    ) as ws:
        ready_comp = ws.receive_json()
        assert ready_comp["type"] == "ready"
        assert ready_comp["mode"] == "companion"
        assert ws.receive_json() == {"type": "history", "lines": []}

        # Initial endpoint is https://relay.example.invalid (external HTTPS -> proxied).
        ws.send_json({"type": "text", "text": "第一轮外网", "call_id": "turn-ext-1"})
        _receive_until(ws, lambda item: isinstance(item, dict) and item.get("type") == "reply")
        _receive_until(
            ws,
            lambda item: isinstance(item, dict)
            and item.get("type") == "state"
            and item.get("state") == "listening",
        )

        # Switch active_endpoint[0] mid-session to local MASO IPv4 loopback (direct).
        voice_api._companion_endpoints["tab"][0] = LLMEndpoint(
            "openai",
            "http://127.0.0.1:11004/v1",
            "local-key",
            "maso-local",
            "local-maso-v4",
            bearer=True,
        )
        ws.send_json({"type": "text", "text": "第二轮本地v4", "call_id": "turn-v4"})
        _receive_until(ws, lambda item: isinstance(item, dict) and item.get("type") == "reply")
        _receive_until(
            ws,
            lambda item: isinstance(item, dict)
            and item.get("type") == "state"
            and item.get("state") == "listening",
        )

        # Switch active_endpoint[0] mid-session to local IPv6 loopback (direct).
        voice_api._companion_endpoints["tab"][0] = LLMEndpoint(
            "openai",
            "http://[::1]:11004/v1",
            "local-key",
            "maso-local-v6",
            "local-maso-v6",
            bearer=True,
        )
        ws.send_json({"type": "text", "text": "第三轮本地v6", "call_id": "turn-v6"})
        _receive_until(ws, lambda item: isinstance(item, dict) and item.get("type") == "reply")
        _receive_until(
            ws,
            lambda item: isinstance(item, dict)
            and item.get("type") == "state"
            and item.get("state") == "listening",
        )

        # Switch back to external HTTPS endpoint via WebSocket companion_llm frame (proxied).
        ws.send_json(
            {
                "type": "companion_llm",
                "source": "preset",
                "preset": "custom-day1",
                "model": SUPER_RELAY_FAST_MODEL,
            }
        )
        _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "companion_llm"
        )
        ws.send_json({"type": "text", "text": "第四轮切回外网", "call_id": "turn-ext-2"})
        _receive_until(ws, lambda item: isinstance(item, dict) and item.get("type") == "reply")
        _receive_until(
            ws,
            lambda item: isinstance(item, dict)
            and item.get("type") == "state"
            and item.get("state") == "listening",
        )

    assert observed_calls == [
        ("https://relay.example.invalid", TEST_PROXY_URL, True),
        ("http://127.0.0.1:11004/v1", None, True),
        ("http://[::1]:11004/v1", None, True),
        ("https://relay.example.invalid", TEST_PROXY_URL, True),
    ]
    assert [url for url, _ in created_clients] == [
        "https://relay.example.invalid",
        "http://127.0.0.1:11004/v1",
        "http://[::1]:11004/v1",
    ]
    assert all(c.is_closed for _, c in created_clients)


async def test_stream_reply_without_client_routes_through_proxy_rules_under_ipv6_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.services import proxy_rules
    from claude_hub.services.voice import llm as voice_llm
    from tests.test_proxy_rules import resolved_proxy

    _apply_ipv6_no_proxy_env(monkeypatch)
    with pytest.raises(httpx.InvalidURL, match="Invalid port: ':'"):
        httpx.AsyncClient()

    real_factory = proxy_rules.create_async_client
    recorded_proxies: list[tuple[str, str | None, bool]] = []

    def wrapped_factory(api_base_url: str, **kwargs) -> httpx.AsyncClient:
        built = real_factory(api_base_url, **kwargs)
        recorded_proxies.append(
            (api_base_url, resolved_proxy(built, api_base_url), bool(built.trust_env))
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=_openai_ok_sse("通过代理规则"),
            )

        built._mounts.clear()
        built._transport = httpx.MockTransport(handler)
        return built

    monkeypatch.setattr(voice_llm, "create_async_client", wrapped_factory)

    local_ep = LLMEndpoint("openai", "http://127.0.0.1:11004/v1", "k", "maso-model", "local")
    external_ep = LLMEndpoint("openai", "https://api.openai.com/v1", "k", "gpt-4o-mini", "external")
    local_chunks = [
        c
        async for c in stream_reply(
            local_ep,
            "sys",
            [{"role": "user", "content": "hi"}],
            max_tokens=32,
            timeout=10.0,
        )
    ]
    external_chunks = [
        c
        async for c in stream_reply(
            external_ep,
            "sys",
            [{"role": "user", "content": "hi"}],
            max_tokens=32,
            timeout=10.0,
        )
    ]
    assert "".join(local_chunks) == "通过代理规则"
    assert "".join(external_chunks) == "通过代理规则"
    assert recorded_proxies == [
        ("http://127.0.0.1:11004/v1", None, True),
        ("https://api.openai.com/v1", TEST_PROXY_URL, True),
    ]
